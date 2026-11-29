# -*- coding: utf-8 -*-
"""
数据库部署引擎：参考 00-【知识库】下的各数据库单机安装脚本，通过 SSH 在目标主机上
安装 MySQL / PostgreSQL / Oracle / Kingbase / Redis / Dameng。

通用流程：
1. 通过 SFTP 上传安装包到目标主机
2. 生成参数化的安装脚本并上传
3. 通过 SSH 执行脚本，流式捕获输出
4. 更新部署记录的状态和进度
"""
import os
import json
import time
import threading
import socket

import core.db as db
from core import models

_logger = db.get_logger("deploy")

# 各类数据库部署参数模板（键名与前端表单对齐）
DEPLOY_PARAMS = {
    "mysql": {
        "base_dir": "/usr/local/mysql",
        "data_dir": "/data/mysql",
        "port": 3306,
        "password": "123456",
        "version": "9.3.0",
        "glibc_version": "2.17",
    },
    "postgresql": {
        "base_dir": "/usr/local/pgsql",
        "data_dir": "/data/pgsql",
        "port": 5432,
        "password": "postgres123",
    },
    "oracle": {
        "base_dir": "/u01/app/oracle",
        "data_dir": "/u01/oradata",
        "port": 1521,
        "password": "oracle123",
        "sid": "orcl",
    },
    "kingbase": {
        "base_dir": "/opt/Kingbase/ES/V9",
        "data_dir": "/data/kingbase",
        "port": 54321,
        "password": "kingbase123",
    },
    "redis": {
        "base_dir": "/usr/local/redis",
        "data_dir": "/data/redis",
        "port": 6379,
        "password": "redis123",
    },
    "dameng": {
        "base_dir": "/opt/dmdbms",
        "data_dir": "/data/dmdbms",
        "port": 5236,
        # 默认口令必须满足 dminit 的硬校验（8-48 位 + 大写/小写/数字组合），
        # 旧默认值 "dameng123" 缺大写，dminit 会直接 fail to init db。
        "password": "Dameng@123",
    },
    "mongodb": {
        "base_dir": "/usr/local/mongodb",
        "data_dir": "/data/mongodb",
        "port": 27017,
        "password": "mongo123",
    },
    "opengauss": {
        "base_dir": "/opt/gaussdb5",
        "data_dir": "/data/gaussdb5/data/db1",
        "port": 26000,
        "password": "AIDBM@2026",
    },
}

# 安装脚本模板路径（项目根下的 scripts/ 目录）
SCRIPT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts")


def _get_ssh_client(host_id: int):
    """从 ssh_hosts 表获取连接参数并建立 SSH 连接。"""
    from core import ssh_hosts
    h = ssh_hosts.get_host(host_id, include_secret=True)
    if not h:
        raise RuntimeError(f"SSH 主机 {host_id} 不存在")
    import paramiko
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    hostname = h.get("hostname") or h.get("host") or ""
    port = h.get("port") or 22
    user = h.get("username") or "root"
    pw = db.decrypt_secret(h.get("password") or "")
    client.connect(hostname, port=port, username=user, password=pw, timeout=30,
                   allow_agent=False, look_for_keys=False)
    return client, h


def _is_local_target(hostname: str) -> bool:
    """判断部署目标主机是否为平台本机（用于防自毁：同路径跳过上传仅限本机）。"""
    if not hostname:
        return False
    if hostname in ("127.0.0.1", "localhost", "::1"):
        return True
    try:
        local_ips = {"127.0.0.1", "::1"}
        for info in socket.getaddrinfo(socket.gethostname(), None):
            local_ips.add(info[4][0])
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            local_ips.add(s.getsockname()[0])
        except Exception:
            pass
        finally:
            s.close()
        return hostname in local_ips
    except Exception:
        return False


def _get_ssh_client_from_dep(dep: dict):
    """根据部署记录建立 SSH 连接。优先 host_id（纳管主机），否则用 direct_* 字段。"""
    host_id = dep.get("host_id")
    if host_id:
        return _get_ssh_client(host_id)
    # 模式2：直接输入 IP/账号/密码
    # direct_* 可能直接存在 dep，也可能存在 config_json 中
    cfg = {}
    if dep.get("config_json"):
        try: cfg = json.loads(dep["config_json"])
        except Exception: cfg = {}
    direct_host = (dep.get("direct_host") or cfg.get("direct_host") or "").strip()
    if not direct_host:
        raise RuntimeError("目标主机未配置：请选择已纳管主机或直接输入 IP/账号/密码")
    import paramiko
    # 本机目标（127.0.0.1/localhost/本机 IP）无需 SSH——部署脚本在本机
    # 直接执行（dnsmasq 等 DNS 部署典型场景：DNS 就在平台机上）。
    if _is_local_target(direct_host):
        return None, None
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    port = int(dep.get("direct_port") or cfg.get("direct_port") or 22)
    user = (dep.get("direct_user") or cfg.get("direct_user") or "root").strip()
    pw = dep.get("direct_password") or cfg.get("direct_password") or ""
    if not pw:
        raise RuntimeError("SSH 密码未填")
    client.connect(direct_host, port=port, username=user, password=pw, timeout=30,
                   allow_agent=False, look_for_keys=False)
    # 构造一个类似 ssh_hosts 的字典返回
    h = {
        "host": direct_host, "hostname": dep.get("hostname") or direct_host,
        "port": port, "username": user, "password": pw,
        "id": None, "name": f"direct-{direct_host}",
    }
    return client, h


# 同族归一：这些库与已支持类型共用同一套初始化命令，复用部署脚本。
# 注意保留 orig_type，脚本里对少数差异（如 MariaDB 用 mysql_install_db）做分支。
_FAMILY = {
    # MySQL 系
    "mariadb": "mysql", "percona": "mysql", "tdsql_mysql": "mysql",
    "gbase": "mysql", "polardb_mysql": "mysql", "hotdb": "mysql",
    # PostgreSQL 系（含国产 PG 内核）
    "highgo": "postgresql", "vastbase": "postgresql", "uxdb": "postgresql",
    "antdb": "postgresql", "fusiondb": "postgresql", "sgrbdpg": "postgresql",
    "polardb_pg": "postgresql", "tdsql_pg": "postgresql",
    # openGauss 系
    "mogdb": "opengauss",
}


def deployable_types() -> list:
    """当前**真的能部署**的类型（含同族），供界面下拉与校验使用。"""
    base = ["mysql", "postgresql", "oracle", "kingbase", "dameng",
            "redis", "mongodb", "opengauss"]
    return sorted(set(base) | set(_FAMILY))


def _build_install_script(db_type: str, params: dict) -> str:
    """根据 db_type 和完整参数生成安装脚本。所有参数均从 config_json 读取。"""
    base = params.get("base_dir") or "/opt/database"
    data = params.get("data_dir") or "/data/db"
    port = params.get("port") or 3306
    pw = params.get("password") or "Admin123!"
    if not params.get("version"):
        params["version"] = ""
    pkg = params.get("package_path", "")
    version = params.get("version", "")

    # 同族归一（2026-11-29）：MariaDB/Percona/TDSQL-MySQL 走 mysql 脚本，
    # 瀚高/Vastbase/UXDB 等 PG 内核走 postgresql 脚本，MogDB 走 openGauss。
    params = dict(params or {})
    params.setdefault("_orig_type", db_type)
    db_type = _FAMILY.get(str(db_type or "").lower(), db_type)

    if db_type == "mysql":
        charset = params.get("mysql_charset", "utf8mb4")
        maxconn = params.get("mysql_max_conn", "200")
        buffer = params.get("mysql_buffer", "512")
        srv_id = params.get("mysql_server_id", "1")
        binlog = params.get("mysql_binlog", "1")
        # X Protocol 默认关闭（避免连续端口多实例互相抢占主端口段）
        _mx_on = str(params.get("mysqlx", "0")).lower() in ("1", "true", "yes", "on")
        _mx_port = int(port) + 10000
        if _mx_on:
            mx_note = "# X Protocol 端口 %d（主端口+10000）" % _mx_port
            mx_cfg = "mysqlx_port=%d\nmysqlx_socket=%s/mysqlx.sock" % (_mx_port, data)
        else:
            mx_note = "# X Protocol 关闭（需要时任务 config_json 传 mysqlx=1）"
            mx_cfg = "mysqlx=OFF"

        return f"""#!/bin/bash
# MySQL 多版本部署脚本（5.5/5.6/5.7/8.0/8.4/9.x）
# 关键步骤失败时显式 exit 1，让后端能根据返回码判断部署失败。
set +e
echo "[deploy] ====== MySQL {version} 部署开始 ======"
echo "[deploy] BASE={base}  DATA={data}  PORT={port}  CHARSET={charset}"

# ---------- 前置检查：只校验本次的端口与目录 ----------
# 同机已有 MySQL 实例时不再直接拒绝：多实例部署是常见场景（171 实测：
# 旧逻辑一见 mysqld 进程就 exit 1，导致同机第二个实例永远部署不了）。
# 真正的防护点是"目标端口未被占用" + "目标数据目录为空"，这两条足以防误删。
echo "[deploy] 前置环境检查..."
# 内存预检：MySQL 8.0 初始化 + 启动在 <256MB 可用内存下极易被 OOM 杀掉，
# 表现为"部署长时间无输出然后卡死"（171 实测：可用内存 131MB 时解压中途进程消失）
MEM_AVAIL_MB=$(awk '/MemAvailable/{{print int($2/1024)}}' /proc/meminfo 2>/dev/null || echo 0)
MEM_AVAIL_MB=${{MEM_AVAIL_MB:-0}}
echo "[deploy] 目标机可用内存: $MEM_AVAIL_MB MB"
# 需求按实例自身配置估算：buffer_pool + 128MB 余量（initdb/启动峰值）
NEED_MB=$(( {buffer} + 128 ))
if [ "$MEM_AVAIL_MB" -gt 0 ] && [ "$MEM_AVAIL_MB" -lt "$NEED_MB" ]; then
    echo "[deploy] ERROR: 可用内存不足（$MEM_AVAIL_MB MB < 需求 $NEED_MB MB = buffer_pool {buffer}MB + 128MB 余量），"
    echo "[deploy] ERROR: MySQL 初始化/启动大概率被 OOM 杀掉。请释放内存，或把 mysql_buffer 调小（如 64）后重试。"
    exit 1
fi
if [ "$MEM_AVAIL_MB" -gt 0 ] && [ "$MEM_AVAIL_MB" -lt $(( NEED_MB + 256 )) ]; then
    echo "[deploy] 警告: 可用内存 $MEM_AVAIL_MB MB 偏紧（需求 $NEED_MB MB），初始化可能较慢。"
fi
if ss -lnt 2>/dev/null | grep -qE ':{port}[[:space:]]'; then
    echo "[deploy] ERROR: 目标端口 {port} 已被占用，请更换端口后重新部署。"
    ss -lntp 2>/dev/null | grep -E ':{port}[[:space:]]' | head -3
    exit 1
fi
if [ -d "{data}" ] && [ "$(ls -A {data} 2>/dev/null)" ]; then
    echo "[deploy] ERROR: 数据目录 {data} 已存在文件，为避免误删数据，请先手动清理后重新部署。"
    echo "[deploy] ERROR: 清理命令参考：rm -rf {data}/* {base}"
    exit 1
fi
if pgrep -x mysqld >/dev/null 2>&1 || pgrep -x mariadbd >/dev/null 2>&1; then
    echo "[deploy] 提示: 目标机已有 MySQL/MariaDB 实例在运行，本次按多实例隔离部署："
    echo "[deploy]       配置={base}/my.cnf 数据={data} socket={data}/mysql.sock，"
    echo "[deploy]       不改动 /etc/my.cnf 与同机其他实例（端口 {port} 独立）。"
fi

mkdir -p {base} {data} /data/backup/mysql
echo "[deploy] 解压安装包..."
tar -xf {pkg} -C {base} --strip-components=1
id mysql &>/dev/null || useradd -r -s /bin/false mysql

# ---------- 探测版本 ----------
MYSQLD={base}/bin/mysqld
[ ! -x "$MYSQLD" ] && [ -x {base}/bin/mysqld-debug ] && MYSQLD={base}/bin/mysqld-debug
RAW_VER=$($MYSQLD --version 2>/dev/null | grep -oiE '[0-9]+\\.[0-9]+\\.[0-9]+' | head -1)
[ -z "$RAW_VER" ] && RAW_VER=$({base}/bin/mysql --version 2>/dev/null | grep -oiE '[0-9]+\\.[0-9]+\\.[0-9]+' | head -1)
MAJOR=$(echo "$RAW_VER" | cut -d. -f1)
MINOR=$(echo "$RAW_VER" | cut -d. -f2)
echo "[deploy] 探测到 MySQL 版本: $RAW_VER (major=$MAJOR minor=$MINOR)"

# ---------- 初始化数据目录 ----------
MYSQL_INSTALL_DB={base}/bin/mysql_install_db
init_rc=0
if [ -x "$MYSQLD" ] && [ "$MAJOR" -ge 5 ] && ([ "$MINOR" -ge 7 ] || [ "$MAJOR" -ge 8 ]); then
    echo "[deploy] 使用 mysqld --initialize-insecure (MySQL 5.7+ / 8.0+ / 9.x)"
    # --no-defaults 必须是第一个参数：屏蔽 /etc/my.cnf 等外部配置中残留的
    # datadir/log-bin 等设置，避免初始化读到旧实例配置而失败
    $MYSQLD --no-defaults --initialize-insecure --user=mysql --datadir={data} --basedir={base} 2>&1 | head -30
    init_rc=${{PIPESTATUS[0]}}
    if [ $init_rc -ne 0 ]; then
        # 常见原因：datadir 有残留 / libaio 缺失
        echo "[deploy] ERROR: mysqld --initialize-insecure 初始化失败 (rc=$init_rc)。"
        echo "[deploy] ERROR: 请检查数据目录是否为空、是否已安装 libaio/numactl。"
        exit 1
    fi
elif [ -x "$MYSQL_INSTALL_DB" ]; then
    echo "[deploy] 使用 mysql_install_db (MySQL 5.6 及更早)"
    $MYSQL_INSTALL_DB --user=mysql --datadir={data} --basedir={base} 2>&1 | head -30
    init_rc=${{PIPESTATUS[0]}}
    if [ $init_rc -ne 0 ]; then
        echo "[deploy] ERROR: mysql_install_db 初始化失败 (rc=$init_rc)。"
        exit 1
    fi
else
    echo "[deploy] ERROR: 未找到可用的初始化工具，请检查安装包是否完整。"
    ls {base}/bin/ | head -20
    exit 1
fi

# ---------- 写入实例级配置 {base}/my.cnf ----------
# 不再写 /etc/my.cnf：那是全机共享配置，同机已有实例时会被覆盖（重启即
# 指向新 datadir/port，等于把现网实例改坏）。socket/pid/error 也全部落到
# 本实例 data 目录，避免 /tmp/mysql.sock 这类固定路径互相抢占。
echo "[deploy] 写入实例配置 {base}/my.cnf ..."
mkdir -p {data}
# MySQL X Protocol（33060/mysqlx）默认关闭：X plugin 端口取"主端口+1"时，同机
# 连续端口部署多实例会互相抢占（23306 实例的 X=23307 直接把 23307 实例的主端口
# 占了，表现为"23307 部署失败但端口在监听"）。需要 X 时在 config_json 传
# mysqlx=1，端口固定取主端口+10000，避开主端口段。
{mx_note}
cat > {base}/my.cnf << EOF
[mysqld]
basedir={base}
datadir={data}
port={port}
{mx_cfg}
socket={data}/mysql.sock
pid-file={data}/mysqld.pid
log-error={data}/error.log
bind-address=0.0.0.0
character-set-server={charset}
default-storage-engine=InnoDB
max_connections={maxconn}
innodb_buffer_pool_size={buffer}M
server-id={srv_id}
{"log-bin=" + data + "/mysql-bin" if binlog == "1" else "# binlog disabled"}
[mysql]
socket={data}/mysql.sock
default-character-set={charset}
[client]
socket={data}/mysql.sock
EOF
chown -R mysql:mysql {base} {data}

# ---------- 实例级启动脚本（不覆盖系统 /etc/init.d/mysql）----------
echo "[deploy] 生成实例级启动/停止脚本..."
if [ ! -f /etc/init.d/mysql ] && [ -f {base}/support-files/mysql.server ]; then
    # 仅当系统还没有 mysql 服务时才安装全局脚本（首次部署场景）
    cp -f {base}/support-files/mysql.server /etc/init.d/mysql
    chmod +x /etc/init.d/mysql
    chkconfig --add mysql >/dev/null 2>&1 || systemctl enable mysql >/dev/null 2>&1 || true
else
    echo "[deploy] 跳过 /etc/init.d/mysql（已存在其他实例的服务脚本，避免覆盖）"
fi
cat > {base}/start.sh << 'STARTEOF'
#!/bin/bash
# 本实例独立启动脚本（多实例共存时使用，端口/数据目录以 {base}/my.cnf 为准）
{base}/bin/mysqld --defaults-file={base}/my.cnf --user=mysql --daemonize
STARTEOF
cat > {base}/stop.sh << 'STOPEOF'
#!/bin/bash
{base}/bin/mysqladmin --defaults-file={base}/my.cnf -u root -p'{pw}' shutdown
STOPEOF
chmod +x {base}/start.sh {base}/stop.sh

# ---------- 启动 MySQL（优先 mysqld --daemonize：干净后台化，不占 SSH 通道；
#            mysqld_safe 后台方式在远程 SSH 会话下易随通道中断被误杀）----------
echo "[deploy] 启动 MySQL..."
start_rc=0
if [ -x {base}/bin/mysqld ]; then
    echo "[deploy] 使用 mysqld --defaults-file={base}/my.cnf --daemonize 启动 (8.0+，干净后台化)"
    # --defaults-file 必须是第一个参数：否则 mysqld 会读 /etc/my.cnf（同机其他实例
    # 的配置），改用别人的 datadir/port/socket，等于把现网实例接管过来
    nohup {base}/bin/mysqld --defaults-file={base}/my.cnf --user=mysql --daemonize </dev/null >{data}/mysqld.out 2>&1 &
    start_rc=0
elif [ -x {base}/bin/mysqld_safe ]; then
    echo "[deploy] 使用 mysqld_safe 启动 (兼容 5.x)"
    setsid nohup {base}/bin/mysqld_safe --defaults-file={base}/my.cnf --user=mysql </dev/null >{data}/mysqld_safe.out 2>&1 &
    start_rc=0
else
    # 兜底：不带全局服务（多实例场景 /etc/init.d/mysql 属于别的实例）
    echo "[deploy] ERROR: 安装包中既无 mysqld 也无 mysqld_safe，无法启动"
    exit 1
fi

# 循环等待 socket 就绪（mysql 命令加 --connect-timeout，避免半开连接挂起导致无限等待）
# socket 走实例目录：/tmp/mysql.sock 是同机其他实例的固定路径，会连到别人
SOCK={data}/mysql.sock
echo "[deploy] 等待 MySQL socket 就绪 ($SOCK)..."
wait_ok=0
for i in $(seq 1 60); do
    if [ -S "$SOCK" ]; then
        {base}/bin/mysql --defaults-file={base}/my.cnf --connect-timeout=3 -u root -e "SELECT 1;" >/dev/null 2>&1
        if [ $? -eq 0 ]; then
            wait_ok=1
            break
        fi
    fi
    sleep 1
done
if [ $wait_ok -ne 1 ]; then
    echo "[deploy] ERROR: MySQL 启动后 60 秒内 socket 仍未就绪。"
    echo "[deploy] ERROR: 启动日志参考："
    tail -n 30 {data}/error.log 2>/dev/null || tail -n 30 /var/log/mysqld_safe.log 2>/dev/null || true
    exit 1
fi
echo "[deploy] MySQL socket 已就绪"

# ---------- 设置 root 密码 + 开放远程访问 ----------
echo "[deploy] 设置 root 密码..."
# 必须带实例 defaults-file：否则密码/授权语句会打到 /etc/my.cnf 指向的
# 同机其他实例上（实测风险：把现网实例的 root 密码改掉）
MYSQLCLI="{base}/bin/mysql --defaults-file={base}/my.cnf -u root"
# MySQL 8.0+ 默认 caching_sha2_password，老驱动/老客户端可能连不上；
# 显式用 mysql_native_password 以获得最大兼容性。
if [ "$MAJOR" -ge 8 ]; then
    AUTH_PLUGIN="mysql_native_password"
else
    AUTH_PLUGIN=""
fi

# 各版本构造“单条核心语句”（ALTER/CREATE/GRANT），逐条执行，避免一条失败导致整体 rc!=0 误判。
# 注意：8.0.11+ 不允许 GRANT ... WITH GRANT OPTION 组合；GRANT PROXY 在 9.x 会报错，故省略。
build_stmts() {{
    local auth_clause=""
    [ -n "$AUTH_PLUGIN" ] && auth_clause=" IDENTIFIED WITH $AUTH_PLUGIN BY '{pw}'" || auth_clause=" IDENTIFIED BY '{pw}'"
    # 授权顺序关键约束：**先建远程用户、最后才改 root@localhost 密码**——
    # 逐条执行共用同一认证上下文，若先 ALTER 密码，后续 CREATE USER 'root'@'%'
    # 会因认证失效静默失败（单条失败仅告警），部署完的实例只能本机登录、
    # 平台无法远程纳管备份（137 实测暴露）。
    if [ "$MAJOR" -eq 5 ] && [ "$MINOR" -lt 7 ]; then
        # 5.5 / 5.6（无 ALTER USER，用 SET PASSWORD + GRANT 隐式建用户）
        echo "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' IDENTIFIED BY '{pw}' WITH GRANT OPTION;"
        echo "GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' IDENTIFIED BY '{pw}' WITH GRANT OPTION;"
        echo "SET PASSWORD FOR 'root'@'localhost' = PASSWORD('{pw}');"
        echo "FLUSH PRIVILEGES;"
    else
        # 5.7.6+ / 8.x / 9.x
        echo "CREATE USER IF NOT EXISTS 'root'@'%'$auth_clause;"
        echo "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION;"
        echo "ALTER USER 'root'@'localhost' IDENTIFIED BY '{pw}';"
        echo "FLUSH PRIVILEGES;"
    fi
}}

# 逐条执行（用 --connect-expired-password 应对初始空密码 / 过期密码）
echo "[deploy] 逐条执行授权语句..."
build_stmts | while IFS= read -r stmt; do
    [ -z "$stmt" ] && continue
    echo "[deploy]   > $stmt"
    $MYSQLCLI --connect-expired-password -e "$stmt" 2>&1 | head -5
    # 单条失败仅告警，不致命（例如某些 9.x 对 WITH GRANT OPTION 的细微差异）
done

# 以“能否用新密码登录”作为最终成功判据（而非批处理 rc）
echo "[deploy] 使用新密码验证登录..."
LOGIN_OK=0
for i in $(seq 1 10); do
    $MYSQLCLI -p'{pw}' -e "SELECT VERSION();" >/dev/null 2>&1
    if [ $? -eq 0 ]; then
        LOGIN_OK=1
        break
    fi
    sleep 1
done
if [ $LOGIN_OK -ne 1 ]; then
    echo "[deploy] ERROR: 使用 root 密码登录验证失败。"
    exit 1
fi

# ---------- 客户端凭据文件（不覆盖全机 /root/.my.cnf）----------
# /root/.my.cnf 是全机共享的默认凭据，同机其他实例的运维命令都靠它；
# 覆盖会导致那些实例连不上或连错对象。改为写本实例专属文件。
cat > {base}/.my.cnf << 'MYCNF'
[client]
user=root
password={pw}
socket={data}/mysql.sock
MYCNF
chmod 600 {base}/.my.cnf
MYSQLD_CNT=$(pgrep -x mysqld 2>/dev/null | wc -l)
if [ ! -f /root/.my.cnf ] && [ "$MYSQLD_CNT" -le 1 ]; then
    # 只在这台机器上仅有本实例时才写全局默认凭据；多实例时写全局会让
    # 运维的 mysql 命令默认连到本实例（甚至指向已删除的 socket）
    cp -f {base}/.my.cnf /root/.my.cnf
    chmod 600 /root/.my.cnf
    echo "[deploy] 已写入 /root/.my.cnf（此前不存在且本机仅此实例）"
else
    echo "[deploy] 跳过 /root/.my.cnf（多实例或有既有配置）；本实例凭据见 {base}/.my.cnf"
fi
echo "[deploy] 验证 root 密码登录..."
{base}/bin/mysql --defaults-file={base}/my.cnf -e "SELECT VERSION();" 2>&1 | head -3
if [ $? -ne 0 ]; then
    echo "[deploy] ERROR: 使用 root 密码登录验证失败。"
    exit 1
fi

# 验证远程端口监听
ss -lntp 2>/dev/null | grep -E ':{port}\\s' || netstat -lntp 2>/dev/null | grep -E ':{port}\\s' || true

echo "[deploy] 写入实例环境变量文件 {base}/env.sh ..."
cat > {base}/env.sh << 'PROFILEEOF'
export MYSQL_HOME={base}
export PATH=$MYSQL_HOME/bin:$PATH
export MYSQL_DATADIR={data}
PROFILEEOF
# 全局 profile 仅在首次部署（不存在）时写，避免覆盖其他实例的 PATH 指向
if [ ! -f /etc/profile.d/mysql.sh ]; then
    cp -f {base}/env.sh /etc/profile.d/mysql.sh
    chmod 644 /etc/profile.d/mysql.sh
    echo "[deploy] 已写入 /etc/profile.d/mysql.sh（此前不存在）"
else
    echo "[deploy] 保留现有 /etc/profile.d/mysql.sh；本实例环境：source {base}/env.sh"
fi
ldconfig

echo "[deploy] MySQL 部署完成! 版本=$RAW_VER 端口={port}  数据目录={data}"
echo "提示：新开 SSH 终端前请先 source /etc/profile 或重新登录"
echo "DEPLOY_OK"
exit 0

"""
    elif db_type == "postgresql":
        encoding = params.get("pg_encoding", "UTF8")
        pg_maxconn = params.get("pg_max_conn", "100")
        pg_shared = params.get("pg_shared_buf", "128MB")
        pg_wal = params.get("pg_wal", "replica")
        pg_locale = params.get("pg_locale", "zh_CN.UTF-8")

        return f"""#!/bin/bash
set -e
echo "[deploy] ====== PostgreSQL {version} 部署开始 ======"
mkdir -p {base} {data}
tar -xf {pkg} -C {base} --strip-components=1
id postgres &>/dev/null || useradd -r -s /bin/false postgres
chown -R postgres:postgres {base} {data}
# 兼容 PG 14+（pg_createcluster 也可），本脚本采用通用 initdb
INITDB={base}/bin/initdb
# 国产 PG 内核库常给命令加前缀（hg_initdb / vb_initdb / ux_initdb），
# 只认标准名会误判"安装包不完整"（2026-11-29）
if [ ! -x "$INITDB" ]; then
    INITDB=$(ls {base}/bin/*initdb 2>/dev/null | head -1)
fi
if [ ! -x "$INITDB" ]; then
    # PG 14-17 in some distros installs to /usr/lib/postgresql/<ver>/bin/
    INITDB=$(ls -d /usr/lib/postgresql/*/bin/initdb 2>/dev/null | head -1)
    if [ -n "$INITDB" ]; then echo "[deploy] 使用发行版 initdb: $INITDB"; fi
fi
echo "[deploy] 初始化数据库 (encoding={encoding}, locale={pg_locale})..."
su - postgres -c "$INITDB -D {data} --encoding={encoding} --locale={pg_locale}" || \\
su - postgres -c "$INITDB -D {data} --encoding={encoding} --no-locale"
# 配置 pg_hba.conf 允许密码认证（远程连入用）
PG_HBA={data}/pg_hba.conf
cat > $PG_HBA << 'HBAEOF'
local   all             all                                     peer
host    all             all             127.0.0.1/32            md5
host    all             all             ::1/128                 md5
host    all             all             0.0.0.0/0               md5
HBAEOF
chown postgres:postgres $PG_HBA
cat >> {data}/postgresql.conf << 'CONFEOF'
port={port}
listen_addresses='*'
max_connections={pg_maxconn}
shared_buffers={pg_shared}
wal_level={pg_wal}
CONFEOF
echo "[deploy] 启动 PostgreSQL..."
# socket 也放到实例数据目录，避免 /tmp/.s.PGSQL.<port> 与其他实例混在一起
PG_CTL={base}/bin/pg_ctl
if [ ! -x "$PG_CTL" ]; then
    PG_CTL=$(ls {base}/bin/*pg_ctl 2>/dev/null | head -1)
fi
su - postgres -c "$PG_CTL -D {data} -l {data}/pg.log -o '-p {port} -k {data}' start" 2>&1 | head -5
sleep 3
# 设置密码（多种方式都试）
# 必须显式带端口/socket：不带时 psql 连默认 5432，会把 ALTER USER 打到同机
# **已有实例**上（实测：部署 25432 时把现网 5432 的 postgres 口令改了）
su - postgres -c "PGPORT={port} PGHOST={data} {base}/bin/psql -c \\"ALTER USER postgres WITH PASSWORD '{pw}';\\" 2>&1" | head -3
su - postgres -c "PGPORT={port} PGHOST={data} {base}/bin/psql -c 'SELECT version();' 2>&1" | head -3
echo "[deploy] 写入实例环境变量 {base}/env.sh ..."
cat > {base}/env.sh << 'PROFILEEOF'
export PG_HOME={base}
export PGDATA={data}
export PGHOST={data}
export PGPORT={port}
export PATH=$PG_HOME/bin:$PATH
PROFILEEOF
# socket 在实例数据目录，psql 必须靠 PGHOST/PGPORT 定位；全局 profile 仅在
# 首次部署（不存在）时写，避免把同机其他实例的默认连接参数顶掉
if [ ! -f /etc/profile.d/postgres.sh ]; then
    cp -f {base}/env.sh /etc/profile.d/postgres.sh
    chmod 644 /etc/profile.d/postgres.sh
    echo "[deploy] 已写入 /etc/profile.d/postgres.sh（此前不存在）"
else
    echo "[deploy] 保留现有 /etc/profile.d/postgres.sh；本实例环境：source {base}/env.sh"
fi
ldconfig
echo "[deploy] PostgreSQL 部署完成! 端口={port}  数据目录={data}  环境变量: /etc/profile.d/postgres.sh"
echo "提示：新开 SSH 终端前请先 source /etc/profile 或重新登录"
echo "DEPLOY_OK"

"""
    elif db_type == "oracle":
        sid = params.get("ora_sid", "orcl")
        charset = params.get("ora_charset", "AL32UTF8")
        ncharset = params.get("ora_ncharset", "AL16UTF16")
        mem_pct = params.get("ora_mem", "40")
        cdb = params.get("ora_cdb", "1")
        pdb = params.get("ora_pdb", "pdb")
        # 预判 ORACLE_HOME 路径（写入 profile.d 时直接用字面值）
        orcl_home = f"{base}/product/19c/dbhome_1"

        return f"""#!/bin/bash
set -e
echo "[deploy] ====== Oracle {version} 部署开始 ======"
echo "[deploy] SID={sid}  CHARSET={charset}  CDB={cdb}  MEM={mem_pct}%"
echo "[deploy] 安装包: {pkg}"
echo "[deploy] 请确保 /etc/hosts 已正确配置主机名"
echo "[deploy] 安装目录: {base}"
mkdir -p {base} /u01/{sid} /u01/oradata
echo "[deploy] 解压安装包..."
if [[ "{pkg}" == *.zip ]]; then
    unzip -q {pkg} -d {base}/
elif [[ "{pkg}" == *.tar.gz ]]; then
    tar -xzf {pkg} -C {base}/
fi
echo "[deploy] 安装包解压完成"
echo "[deploy] Oracle 安装需在图形环境或静默模式下进行"
# Oracle 11g/12c/19c/21c/26ai 的 ORACLE_HOME 不一样
ORACLE_HOME={base}/product/19c/dbhome_1
if [ -d "{base}/product/19c" ]; then ORACLE_HOME=$(ls -d {base}/product/19c/dbhome_* 2>/dev/null | head -1); fi
if [ -d "{base}/product/21c" ]; then ORACLE_HOME=$(ls -d {base}/product/21c/dbhome_* 2>/dev/null | head -1); fi
if [ -d "{base}/product/12.2.0/dbhome_1" ]; then ORACLE_HOME={base}/product/12.2.0/dbhome_1; fi
if [ -d "{base}/product/11.2.0/dbhome_1" ]; then ORACLE_HOME={base}/product/11.2.0/dbhome_1; fi
echo "[deploy] 写入 /etc/profile.d/oracle.sh (ORACLE_HOME=$ORACLE_HOME)..."
cat > /etc/profile.d/oracle.sh << 'PROFILEEOF'
export ORACLE_BASE={base}
export ORACLE_HOME={orcl_home}
export ORACLE_SID={sid}
export PATH=$ORACLE_HOME/bin:$PATH
export LD_LIBRARY_PATH=$ORACLE_HOME/lib:$LD_LIBRARY_PATH
PROFILEEOF
chmod 644 /etc/profile.d/oracle.sh
echo "[deploy] 字符集: {charset}  国家字符集: {ncharset}  内存占比: {mem_pct}%"
echo "[deploy] ============================================================"
echo "[deploy] 重要（能力边界）：本部署仅完成 Oracle 安装介质解压 + 环境变量配置，"
echo "[deploy]            **不会创建数据库实例**（Oracle 无二进制解压即用形态）。"
echo "[deploy]            建库请执行（需 DBA 权限与/或图形环境）："
echo "[deploy]   1) $ORACLE_HOME/runInstaller -silent -responseFile $ORACLE_HOME/assistants/db_install.rsp"
echo "[deploy]   2) $ORACLE_HOME/bin/dbca -silent -createDatabase -gdbName {sid} \\"
echo "[deploy]        -characterSet {charset} -nationalCharacterSet {ncharset} \\"
echo "[deploy]        -createAsContainerDatabase {'true' if cdb == '1' else 'false'} \\"
echo "[deploy]        -pdbName {pdb} -totalMemory {mem_pct}% -templateName General_Purpose.dbc"
echo "[deploy]   3) $ORACLE_HOME/bin/lsnrctl start && $ORACLE_HOME/bin/sqlplus / as sysdba"
echo "[deploy] 完成上述步骤后，实例才能被平台纳管做备份/恢复。"
echo "[deploy] ============================================================"
echo "[deploy] Oracle 介质与环境准备完成 (SID={sid} 字符集={charset} CDB={cdb} PDB={pdb})"
echo "DEPLOY_OK"

"""
    elif db_type == "kingbase":
        kb_mode = params.get("kb_mode", "pg")
        kb_encoding = params.get("kb_encoding", "UTF8")
        kb_maxconn = params.get("kb_max_conn", "200")
        kb_shared = params.get("kb_shared_buf", "256MB")

        return f"""#!/bin/bash
set -e
echo "[deploy] ====== Kingbase {version} 部署开始 ======"
echo "[deploy] MODE={kb_mode}  ENCODING={kb_encoding}  PORT={port}"
mkdir -p {base} {data}
id kingbase &>/dev/null || useradd -r -s /bin/false kingbase
# 只授权本实例目录：写死 /opt/Kingbase 会把同机已有安装整套 chown（慢且动别人）
chown -R kingbase:kingbase {base} {data}
echo "[deploy] 解压安装包..."
tar -xf {pkg} -C {base} --strip-components=1
chown -R kingbase:kingbase {base}
echo "[deploy] 使用 initdb 初始化（超级用户 SYSTEM）..."
# 金仓 initdb 参数随版本不同：V9R3 是 -m/--dbmode 且仅支持 mysql 兼容模式；
# 旧脚本写死 --mode=pg 会 "unrecognized option '--mode=pg'" 直接失败（171 实测）。
# 策略：pg 模式不传参数（默认即 PG 语义）；其他模式先探测 --dbmode 是否支持。
KB_DBMODE_ARG=""
if [ -n "{kb_mode}" ] && [ "{kb_mode}" != "pg" ]; then
    if {base}/Server/bin/initdb --help 2>&1 | grep -q -- '--dbmode'; then
        KB_DBMODE_ARG="--dbmode={kb_mode}"
    else
        echo "[deploy] WARN: 当前版本 initdb 不支持 --dbmode，按默认(PG 兼容)模式初始化"
    fi
fi
su - kingbase -c "{base}/Server/bin/initdb -D {data} -U SYSTEM --encoding={kb_encoding} $KB_DBMODE_ARG"
cat >> {data}/kingbase.conf << 'EOF'
port={port}
listen_addresses='*'
max_connections={kb_maxconn}
shared_buffers={kb_shared}
EOF
# KingbaseES 启动强依赖授权文件：缺 license.dat 时 postmaster 直接
# "FATAL: license.dat path is dir or file does not exist"（171 实测），
# 提前检查并给明确处置指引，而不是让用户对着 sys_ctl 的"检查日志输出"猜。
KB_LICENSE=$(find {base} -maxdepth 2 -name 'license.dat' 2>/dev/null | head -1)
if [ -z "$KB_LICENSE" ]; then
    echo "[deploy] ERROR: 安装包内未找到 license.dat（KingbaseES 启动必需授权文件）。"
    echo "[deploy] ERROR: 请把 license.dat 放到安装包顶层（与 Server 目录同级）后重新部署。"
    exit 1
fi
echo "[deploy] 授权文件: $KB_LICENSE"
su - kingbase -c "{base}/Server/bin/sys_ctl -D {data} -l {data}/kb.log start" >{data}/kb_start.out 2>&1 || true
tail -n 5 {data}/kb_start.out
sleep 3
# 启动必须真校验：sys_ctl 偶发启动失败时旧脚本仍打印 DEPLOY_OK（假成功）
if ! ss -lnt 2>/dev/null | grep -qE ':{port}[[:space:]]'; then
    echo "[deploy] ERROR: Kingbase 未在端口 {port} 监听，启动失败。日志尾部："
    tail -n 20 {data}/kb.log 2>/dev/null || true
    exit 1
fi
# Kingbase 兼容两种 ALTER USER 语法
# 必须显式 -p {port} + -U SYSTEM：不带端口会连默认 54321（同机已有实例）；
# 不带用户则以 OS 用户 kingbase 连接 → "角色 kingbase 不存在"（171 实测）
if ! su - kingbase -c "{base}/Server/bin/ksql -p {port} -U SYSTEM -d test -c \\"ALTER USER SYSTEM WITH PASSWORD '{pw}';\\"">/dev/null 2>{data}/kb_pw.err; then
    echo "[deploy] WARN: 设置 SYSTEM 口令失败（见下），远程连接可能需要手工处理："
    head -3 {data}/kb_pw.err 2>/dev/null || true
fi
echo "[deploy] 写入实例环境变量 {base}/env.sh ..."
cat > {base}/env.sh << 'PROFILEEOF'
export KB_HOME={base}
export KB_DATA={data}
export PATH=$KB_HOME/Server/bin:$PATH
export LD_LIBRARY_PATH=$KB_HOME/Server/lib:$LD_LIBRARY_PATH
PROFILEEOF
if [ ! -f /etc/profile.d/kingbase.sh ]; then
    cp -f {base}/env.sh /etc/profile.d/kingbase.sh
    chmod 644 /etc/profile.d/kingbase.sh
    echo "[deploy] 已写入 /etc/profile.d/kingbase.sh（此前不存在）"
else
    echo "[deploy] 保留现有 /etc/profile.d/kingbase.sh；本实例环境：source {base}/env.sh"
fi
ldconfig
echo "[deploy] Kingbase 部署完成! 端口={port}  数据目录={data}  环境变量: /etc/profile.d/kingbase.sh"
echo "DEPLOY_OK"

"""
    elif db_type == "dameng":
        dm_instance = params.get("dm_instance") or "DAMENG"
        dm_charset = params.get("dm_charset", "1")
        dm_page = params.get("dm_page", "32")
        dm_case = params.get("dm_case", "1")
        dm_sysdba = params.get("dm_sysdba") or pw

        # 达梦部署支持两种介质形态：
        #   1) 目录包（tar/tar.gz，含 bin/dminit、bin/dmserver、bin/disql）——
        #      解压即用，最贴近离线交付（现场常用 tar 灌装）；
        #   2) ISO / DMInstall.bin —— 需图形或静默安装器，只做介质就位与环境准备。
        # 旧实现两种都没真正跑通：找不到 DMInstall.bin 时仍打印 DEPLOY_OK（假成功）、
        # dminit 后判断 {data}/{INSTANCE} 目录（实际是 {data}/DAMENG）、启动用
        # 非 setsid 的 nohup（SSH 会话断开即被带走）、没有任何启动校验。
        return f"""#!/bin/bash
set +e
echo "[deploy] ====== DM 达梦 {version} 部署开始 ======"
echo "[deploy] INSTANCE={dm_instance}  CHARSET={dm_charset}  PAGE_SIZE={dm_page}  PORT={port}"

# ---------- 前置检查：端口 / 数据目录 / 内存 ----------
MEM_AVAIL_MB=$(awk '/MemAvailable/{{print int($2/1024)}}' /proc/meminfo 2>/dev/null || echo 0)
echo "[deploy] 目标机可用内存: $MEM_AVAIL_MB MB"
# 混合部署机（同机已有 Oracle/PG 等实例）buff/cache 常常占掉大半内存，
# 直接按 available 拒绝会误伤可回收的场景（171 实测 282MB→释放页缓存后 540MB）。
if [ "$MEM_AVAIL_MB" -gt 0 ] && [ "$MEM_AVAIL_MB" -lt 512 ]; then
    sync 2>/dev/null; echo 3 > /proc/sys/vm/drop_caches 2>/dev/null
    sleep 2
    MEM_AVAIL_MB=$(awk '/MemAvailable/{{print int($2/1024)}}' /proc/meminfo 2>/dev/null || echo 0)
    echo "[deploy] 已尝试释放页缓存，可用内存: $MEM_AVAIL_MB MB"
fi
if [ "$MEM_AVAIL_MB" -gt 0 ] && [ "$MEM_AVAIL_MB" -lt 256 ]; then
    echo "[deploy] ERROR: 可用内存仅 $MEM_AVAIL_MB MB（< 256 MB），dmserver 启动必被 OOM 杀掉。"
    echo "[deploy] ERROR: 请释放内存后重试（达梦实例常驻内存约 300-500MB）。"
    exit 1
fi
if [ "$MEM_AVAIL_MB" -gt 0 ] && [ "$MEM_AVAIL_MB" -lt 512 ]; then
    echo "[deploy] 警告: 可用内存 $MEM_AVAIL_MB MB < 512 MB（达梦实例常驻约 300-500MB），继续尝试部署；"
    echo "[deploy] 警告: 若启动失败，请释放内存或调小 dm.ini 的 MEMORY_POOL / BUFFER 后重启实例。"
fi
if ss -lnt 2>/dev/null | grep -qE ':{port}[[:space:]]'; then
    echo "[deploy] ERROR: 目标端口 {port} 已被占用，请更换端口后重新部署。"
    exit 1
fi
INST_DIR="{data}/{dm_instance}"
if [ -d "$INST_DIR" ] && [ -n "$(ls -A "$INST_DIR" 2>/dev/null)" ]; then
    echo "[deploy] ERROR: 实例目录 $INST_DIR 非空（避免覆盖已有数据），请先清理。"
    exit 1
fi
if pgrep -x dmserver >/dev/null 2>&1; then
    echo "[deploy] 提示: 已有 dmserver 在运行，本次按多实例隔离部署（端口 {port} / 数据 {data}）。"
fi

mkdir -p {base} {data}
# 建组与建用户必须分别判断：`useradd -r` 在部分发行版不创建同名组，
# 而"用户已存在但组不存在"时旧逻辑（只判断 id dmdba）会整段跳过，
# 随后 chown dmdba:dmdba 报"无效的组"，dminit 因数据目录属 root 而 create dir failed（171 实测）。
if ! getent group dmdba &>/dev/null; then
    groupadd -f dmdba 2>/dev/null
fi
if ! id dmdba &>/dev/null; then
    useradd -r -g dmdba -s /bin/false dmdba 2>/dev/null || \
        useradd -r -s /bin/false dmdba 2>/dev/null
fi
if ! id dmdba &>/dev/null || ! getent group dmdba &>/dev/null; then
    echo "[deploy] ERROR: dmdba 用户/组准备失败（达梦要求非 root 运行实例）。"
    exit 1
fi

# ---------- 介质解压 ----------
echo "[deploy] 解压安装介质: {pkg}"
case "{pkg}" in
    *.tar.gz|*.tgz)
        tar -xzf {pkg} -C {base} || {{ echo "[deploy] ERROR: 解压失败"; exit 1; }} ;;
    *.tar)
        tar -xf {pkg} -C {base} || {{ echo "[deploy] ERROR: 解压失败"; exit 1; }} ;;
    *.iso)
        mkdir -p /var/tmp/dm_mnt
        mount -o loop,ro {pkg} /var/tmp/dm_mnt 2>/dev/null
        DMINST=$(find /var/tmp/dm_mnt -name DMInstall.bin 2>/dev/null | head -1)
        if [ -n "$DMINST" ]; then
            echo "[deploy] 检测到安装器: $DMINST"
            echo "[deploy] 提示: DM8 安装器需图形或响应文件静默安装，本脚本不代为执行；"
            echo "[deploy] 提示: 如已有安装目录，请改用目录包（tar 含 bin/dminit）部署。"
        fi ;;
    *)
        echo "[deploy] WARN: 未知介质类型，按 tar 尝试解压"; tar -xf {pkg} -C {base} 2>/dev/null ;;
esac

# 目录包归位：允许顶层带 dm8/ 目录，统一收敛到 {base}/bin
if [ ! -x {base}/bin/dminit ]; then
    CAND=$(find {base} -maxdepth 3 -type f -name dminit 2>/dev/null | head -1)
    if [ -n "$CAND" ]; then
        DMDIR=$(dirname "$CAND")
        echo "[deploy] 安装目录归位: $DMDIR -> {base}/bin"
        mkdir -p {base}/bin
        for _f in "$DMDIR"/*; do /usr/bin/cp -f "$_f" {base}/bin/ 2>/dev/null; done
    fi
fi
if [ ! -x {base}/bin/dminit ] || [ ! -x {base}/bin/dmserver ]; then
    echo "[deploy] ERROR: 介质中未找到 dminit/dmserver（需 {base}/bin/dminit）。"
    echo "[deploy] ERROR: 目录包请包含 bin/dminit、bin/dmserver、bin/disql（及依赖 .so）。"
    echo "[deploy] 目录内容：" ; ls {base} 2>/dev/null | head -10
    exit 1
fi
if ! chown -R dmdba:dmdba {base} {data} 2>/tmp/dm_chown.err; then
    echo "[deploy] ERROR: 安装/数据目录授权 dmdba 失败：$(cat /tmp/dm_chown.err 2>/dev/null)"
    exit 1
fi

# ---------- dminit 初始化 ----------
# 达梦 dminit 强校验口令 8-48 位，短口令会 "password must between 8 and 48"
# 直接 fail to init db（171 实测：7 位口令 Dm@2026 被拒）
DMPW='{dm_sysdba}'
if [ ${{#DMPW}} -lt 8 ] || [ ${{#DMPW}} -gt 48 ]; then
    echo "[deploy] ERROR: SYSDBA 口令长度必须 8-48 位（当前 ${{#DMPW}} 位），dminit 会直接拒绝。"
    exit 1
fi
# 新版 dminit（三权分立）强制要求 SYSDBA/SYSAUDITOR/SYSSSO 三个口令同时给出，
# 只传 SYSDBA_PWD 会 "please set [SYSAUDITOR_PWD] value / fail to init db"（171 实测 V8）。
# 口令强度同样是硬校验：必须是"大写+小写+数字"组合。
if ! echo "$DMPW" | grep -q '[A-Z]' || ! echo "$DMPW" | grep -q '[a-z]' || ! echo "$DMPW" | grep -q '[0-9]'; then
    echo "[deploy] 警告: 口令未同时包含大写字母/小写字母/数字，新版 dminit 会直接拒绝初始化。"
fi
echo "[deploy] dminit 初始化（实例目录 $INST_DIR）..."
DMINIT_BASE="LD_LIBRARY_PATH={base}/bin {base}/bin/dminit PATH={data} DB_NAME={dm_instance} INSTANCE_NAME={dm_instance} PORT_NUM={port} CHARSET={dm_charset} PAGE_SIZE={dm_page} CASE_SENSITIVE={dm_case}"
# 非安全版 dminit 也要求 SYSAUDITOR_PWD，但拒绝 SYSSSO_PWD
# （"Current dminit is not a secure version, you can't set [SYSSSO_PWD]"），
# 安全版则要求两者都给。两种版本来回试，第一次失败先清残留目录再重试。
DMINIT_OUT=$(su - dmdba -c "$DMINIT_BASE SYSDBA_PWD=\"$DMPW\" SYSAUDITOR_PWD=\"$DMPW\" SYSSSO_PWD=\"$DMPW\"" 2>&1)
if [ ! -f "$INST_DIR/dm.ini" ]; then
    rm -rf "$INST_DIR"
    DMINIT_OUT2=$(su - dmdba -c "$DMINIT_BASE SYSDBA_PWD=\"$DMPW\" SYSAUDITOR_PWD=\"$DMPW\"" 2>&1)
    if [ -f "$INST_DIR/dm.ini" ]; then
        DMINIT_OUT="$DMINIT_OUT2"
    else
        DMINIT_OUT="$DMINIT_OUT
--- 非安全版（不带 SYSSSO_PWD）重试 ---
$DMINIT_OUT2"
    fi
fi
echo "$DMINIT_OUT" | tail -20
if [ ! -f "$INST_DIR/dm.ini" ]; then
    echo "[deploy] ERROR: dminit 初始化失败（未生成 $INST_DIR/dm.ini）"
    echo "[deploy] 提示: dminit 的实例目录名取自 DB_NAME（即 $INST_DIR），不是固定 DAMENG。"
    exit 1
fi
chown -R dmdba:dmdba {data}

# ---------- 启动（setsid 脱离 SSH 会话，避免登出即被带走）----------
echo "[deploy] 启动 dmserver（端口 {port}）..."
su - dmdba -c "cd $INST_DIR && LD_LIBRARY_PATH={base}/bin setsid nohup {base}/bin/dmserver path=$INST_DIR/dm.ini -noconsole > {data}/dmserver.out 2>&1 &"
LISTEN_OK=0
for i in $(seq 1 30); do
    if ss -lnt 2>/dev/null | grep -qE ':{port}[[:space:]]'; then LISTEN_OK=1; break; fi
    sleep 2
done
if [ "$LISTEN_OK" != "1" ]; then
    echo "[deploy] ERROR: 达梦实例未在端口 {port} 监听，启动失败。日志尾部："
    tail -n 25 {data}/dmserver.out 2>/dev/null; tail -n 10 $INST_DIR/*.log 2>/dev/null
    exit 1
fi
echo "[deploy] 端口 {port} 已监听"

# DmAPService（dmap 辅助进程）：联机物理备份 BACKUP DATABASE 的硬依赖，
# 未启动时备份报 [-7170] Bakres failed to connect DMAP（171 实测）。
if ! pgrep -x dmap >/dev/null 2>&1; then
    su - dmdba -c "LD_LIBRARY_PATH={base}/bin setsid nohup {base}/bin/dmap > {data}/dmap.out 2>&1 &" 2>/dev/null
    sleep 1
    if pgrep -x dmap >/dev/null 2>&1; then
        echo "[deploy] 已启动 dmap（DmAPService，物理备份依赖）"
    else
        echo "[deploy] 警告: dmap 启动失败，联机物理备份将报 -7170，请手动启动 {base}/bin/dmap"
    fi
fi

# ---------- 连通性校验（disql 真实登录）----------
CONN_OK=0
PROBE_FILE="{data}/dm_probe.sql"
# 两个坑（171 实测）：
#   1) 口令常带 @ / # 等字符，登录串里必须用双引号包裹口令，否则
#      "SYSDBA/DmTest@2026@127.0.0.1:5238" 会被解析成 servername=2026@127.0.0.1 → -70028；
#   2) 旧实现用 `-e 'select 1'` + grep 数字，disql 报错时的帮助文本里也有独立数字，
#      会造成"校验通过"的假阳性。改为固定哨兵串 + stdin 重定向（避免 disql 挂住等输入）。
cat > "$PROBE_FILE" <<PROBEEOF
conn SYSDBA/"$DMPW"@127.0.0.1:{port}
select 'DM_DEPLOY_PROBE_OK' as probe;
exit
PROBEEOF
chmod 644 "$PROBE_FILE"
for i in $(seq 1 10); do
    OUT=$(su - dmdba -c "LD_LIBRARY_PATH={base}/bin {base}/bin/disql /nolog" < "$PROBE_FILE" 2>&1)
    echo "$OUT" | grep -q 'DM_DEPLOY_PROBE_OK' && CONN_OK=1 && break
    sleep 2
done
rm -f "$PROBE_FILE"
if [ "$CONN_OK" = "1" ]; then
    echo "[deploy] disql 登录校验通过（SYSDBA 可正常连接）"
else
    echo "[deploy] ERROR: disql 登录校验未通过（端口 {port} 已监听，但 SYSDBA 无法登录）。"
    echo "[deploy] ERROR: 按不假成功原则判定部署失败，请按下列输出排查（口令/许可/初始化参数）："
    echo "$OUT" | tail -12
    exit 1
fi

# ---------- 环境变量（不覆盖其他实例）----------
cat > {base}/env.sh << 'PROFILEEOF'
export DM_HOME={base}
export PATH=$DM_HOME/bin:$PATH
export LD_LIBRARY_PATH=$DM_HOME/bin:$LD_LIBRARY_PATH
PROFILEEOF
if [ ! -f /etc/profile.d/dameng.sh ]; then
    /usr/bin/cp -f {base}/env.sh /etc/profile.d/dameng.sh
    chmod 644 /etc/profile.d/dameng.sh
    echo "[deploy] 已写入 /etc/profile.d/dameng.sh（此前不存在）"
else
    echo "[deploy] 保留现有 /etc/profile.d/dameng.sh；本实例环境：source {base}/env.sh"
fi

echo "[deploy] 达梦部署完成! 实例={dm_instance} 端口={port} 数据目录=$INST_DIR  SYSDBA 口令见部署记录"
echo "DEPLOY_OK"

"""
    elif db_type == "redis":
        redis_maxmem = params.get("redis_maxmem", "1gb")
        redis_evict = params.get("redis_evict", "allkeys-lru")
        redis_aof = params.get("redis_aof", "yes")
        redis_cluster = params.get("redis_cluster", "")
        dep_pkg = params.get("dep_pkg", "")
        if dep_pkg and dep_pkg != "NONE":
            dep_lines = f"""
# ====== 安装依赖包（如 gcc，离线 RPM）======
echo "[deploy] 检测 gcc / 编译工具链..."
if command -v gcc >/dev/null 2>&1; then
    echo "[deploy] gcc 已存在，跳过依赖安装"
else
    echo "[deploy] 未检测到 gcc，开始安装依赖包: {dep_pkg}"
    mkdir -p {data}/dependency
    if [[ "{dep_pkg}" == *.zip ]]; then
        command -v unzip >/dev/null 2>&1 && unzip -o -q {dep_pkg} -d {data}/dependency || (cd {data}/dependency && python3 -c "import zipfile,sys;zipfile.ZipFile('{dep_pkg}').extractall('.')")
    else
        tar -xf {dep_pkg} -C {data}/dependency 2>/dev/null || cp -r {dep_pkg}/* {data}/dependency/ 2>/dev/null
    fi
    RPM_LIST=$(find {data}/dependency -name '*.rpm' 2>/dev/null)
    if [ -n "$RPM_LIST" ]; then
        echo "[deploy] 安装 RPM: $RPM_LIST"
        rpm -Uvh --force --nodeps $RPM_LIST 2>&1 | tail -20 || echo "[deploy] 部分 RPM 安装失败，继续"
    fi
    DEP_INSTALL=$(find {data}/dependency -maxdepth 3 -name 'install.sh' 2>/dev/null | head -1)
    if [ -n "$DEP_INSTALL" ]; then
        echo "[deploy] 执行依赖安装脚本: $DEP_INSTALL"
        bash "$DEP_INSTALL" 2>&1 | tail -20
    fi
    if command -v gcc >/dev/null 2>&1; then
        echo "[deploy] gcc 安装成功"
    else
        echo "[deploy] 警告: gcc 仍未就绪，源码编译可能失败"
    fi
fi
"""
        else:
            dep_lines = """
# 依赖包未提供，直接尝试编译（若无 gcc 会失败）
echo "[deploy] 未提供依赖包，直接尝试编译"
"""

        cluster_cfg = ""
        if redis_cluster:
            cluster_cfg = f"cluster-enabled yes\ncluster-config-file {data}/nodes.conf\ncluster-node-timeout 5000\n"

        return f"""#!/bin/bash
set -e
echo "[deploy] ====== Redis {version} 部署开始 ======"
mkdir -p {data}
{dep_lines}
# 清理可能存在的旧残留目录，避免误用上次失败的源码
echo "[deploy] 清理可能残留的旧安装目录..."
rm -rf {base} {data}/redis_* /var/tmp/redis_build 2>/dev/null || true
mkdir -p {base} {data}
echo "[deploy] 解压 Redis 源码包 -> /var/tmp/redis_build ..."
mkdir -p /var/tmp/redis_build
tar -xf {pkg} -C /var/tmp/redis_build
SRC_DIR=$(find /var/tmp/redis_build -maxdepth 1 -type d -name 'redis-*' 2>/dev/null | head -1)
[ -z "$SRC_DIR" ] && SRC_DIR=/var/tmp/redis_build/redis-6.2.6
echo "[deploy] 源码目录: $SRC_DIR"
cd "$SRC_DIR"
echo "[deploy] 编译 Redis (MALLOC=libc)..."
make MALLOC=libc
echo "[deploy] 安装 Redis..."
# PREFIX 指到本实例目录：默认 make install 会装到 /usr/local/bin，
# 覆盖目标机上已有的 redis-server/redis-cli（多实例部署时污染全局命令）。
make PREFIX={base} install
mkdir -p {base}/bin
cp -f "$SRC_DIR"/src/redis-server {base}/bin/
cp -f "$SRC_DIR"/src/redis-cli {base}/bin/
cp -f "$SRC_DIR"/src/redis-sentinel {base}/bin/ 2>/dev/null || true
cp -f "$SRC_DIR"/src/redis-check-rdb {base}/bin/ 2>/dev/null || true
cp -f "$SRC_DIR"/src/redis-check-aof {base}/bin/ 2>/dev/null || true
cp -f "$SRC_DIR"/src/redis-benchmark {base}/bin/ 2>/dev/null || true
echo "[deploy] Redis 二进制已安装到 {base}/bin"
id redis &>/dev/null || useradd -r -s /bin/false redis
chown -R redis:redis {base} {data}
cat > {base}/redis.conf << EOF
bind 0.0.0.0
port {port}
requirepass {pw}
dir {data}
logfile {data}/redis.log
pidfile {data}/redis.pid
daemonize yes
maxmemory {redis_maxmem}
maxmemory-policy {redis_evict}
appendonly {redis_aof}
tcp-keepalive 60
timeout 300
{cluster_cfg}
EOF
{base}/bin/redis-server {base}/redis.conf --daemonize yes 2>&1 | head -5
# 启动就绪探测：redis-server daemonize 后需要短暂时间完成初始化，
# 固定 sleep 2 后单次 PING 存在时序误报（137 实测：部署成功但告警 PING
# 未返回 PONG）——改为重试 10 次 × 1s，全失败才告警。
REDIS_PING_OK=0
for _i in $(seq 1 10); do
  sleep 1
  # 必须显式 -p {port}：不指定端口时 redis-cli 连的是默认 6379（目标机上
  # 已有别的实例），会拿"AUTH 密码错误/连错实例"当就绪失败——实测在 171
  # 部署 6381 时误报"PING 未返回 PONG"，而实例实际已就绪。
  if REDISCLI_AUTH={pw} {base}/bin/redis-cli -p {port} PING 2>/dev/null | grep -q PONG; then
    REDIS_PING_OK=1
    break
  fi
done
if [ "$REDIS_PING_OK" = "1" ]; then
    echo "[deploy] Redis 启动成功 (PONG)"
else
    echo "[deploy] 警告: PING 未返回 PONG，见上方日志"
fi
# 启动脚本落实例目录：写 /usr/local/bin/redis-start.sh 会覆盖同机其他实例的
# 同款脚本（171 实测：部署 6381 后全局 redis-start.sh 指向了新实例）
cat > {base}/start.sh << 'STARTEOF'
#!/bin/bash
{base}/bin/redis-server {base}/redis.conf --daemonize yes
STARTEOF
chmod +x {base}/start.sh
echo "[deploy] 写入实例环境变量 {base}/env.sh ..."
cat > {base}/env.sh << 'PROFILEEOF'
export REDIS_HOME={base}
export PATH=$REDIS_HOME/bin:$PATH
PROFILEEOF
# 全局 profile 仅在首次部署（不存在）时写，避免覆盖其他实例的 PATH 指向
if [ ! -f /etc/profile.d/redis.sh ]; then
    cp -f {base}/env.sh /etc/profile.d/redis.sh
    chmod 644 /etc/profile.d/redis.sh
    echo "[deploy] 已写入 /etc/profile.d/redis.sh（此前不存在）"
else
    echo "[deploy] 保留现有 /etc/profile.d/redis.sh；本实例环境：source {base}/env.sh"
fi
ldconfig
echo "[deploy] Redis 部署完成! 端口={port}  环境变量: /etc/profile.d/redis.sh"
echo "DEPLOY_OK"

"""
    elif db_type == "mongodb":
        mongo_repl = params.get("mongo_repl", "")
        mongo_cache = params.get("mongo_cache", "1")
        mongo_auth = params.get("mongo_auth", "1")

        repl_cfg = ""
        if mongo_repl:
            repl_cfg = f'replication:\n  replSetName: "{mongo_repl}"\n'

        auth_cfg = 'authorization: enabled' if mongo_auth == "1" else '# authorization: disabled'
        # 认证开启时，需要先以无认证方式启动创建管理员账号，再重启启用认证
        need_auth_user = (mongo_auth == "1")

        return f"""#!/bin/bash
set +e
echo "[deploy] ====== MongoDB {version} 部署开始 ======"
echo "[deploy] BASE={base}  DATA={data}  PORT={port}  AUTH={mongo_auth}  REPL={mongo_repl}"

# ---------- 前置检查（多实例友好：只看端口/数据目录，不看进程）----------
echo "[deploy] 前置环境检查..."
if ss -lnt 2>/dev/null | grep -qE ':{port}[[:space:]]'; then
    echo "[deploy] ERROR: 目标端口 {port} 已被占用，请更换端口后重新部署。"
    exit 1
fi
if [ -d "{data}" ] && [ "$(ls -A {data} 2>/dev/null | grep -vx 'conf' | head -1)" ]; then
    echo "[deploy] ERROR: 数据目录 {data} 非空（避免误删已有数据），请先清理后重新部署。"
    exit 1
fi
if pgrep -x mongod >/dev/null 2>&1; then
    echo "[deploy] 提示: 已有 mongod 在运行，本次按多实例隔离部署（端口 {port} / dbPath {data} / 独立配置 {base}/mongod.conf）。"
fi

# ---------- 解压安装包 ----------
mkdir -p {base} {data}/conf
if [ ! -f "{pkg}" ]; then
    echo "[deploy] ERROR: 安装包不存在: {pkg}"
    exit 1
fi
echo "[deploy] 解压安装包: {pkg} -> {base}"
tar -xf {pkg} -C {base} --strip-components=1
if [ $? -ne 0 ]; then
    echo "[deploy] ERROR: 解压失败，请检查安装包是否完整。"
    exit 1
fi

id mongod &>/dev/null || useradd -r -s /bin/false mongod
chown -R mongod:mongod {base} {data}

MONGOD={base}/bin/mongod
if [ ! -x "$MONGOD" ]; then MONGOD=$(find {base} -name "mongod" -type f -executable 2>/dev/null | head -1); fi
if [ -z "$MONGOD" ]; then echo "[deploy] ERROR: 找不到 mongod 二进制"; exit 1; fi
echo "[deploy] mongod 路径: $MONGOD"

# ---------- 生成配置文件（先写无认证版本，便于初始化账号）----------
cat > {base}/mongod.conf << EOF
systemLog:
  destination: file
  path: {data}/mongod.log
  logAppend: true
storage:
  dbPath: {data}
  wiredTiger:
    engineConfig:
      cacheSizeGB: {mongo_cache}
net:
  port: {port}
  bindIp: 0.0.0.0
{repl_cfg}EOF
if [ "{mongo_auth}" != "1" ]; then
    cat >> {base}/mongod.conf << 'EOF2'
security:
  authorization: disabled
EOF2
fi

# ---------- 启动 mongod（fork 模式）----------
echo "[deploy] 启动 mongod..."
$MONGOD --config {base}/mongod.conf --fork 2>&1 | head -20
start_rc=$?
if [ $start_rc -ne 0 ]; then
    echo "[deploy] ERROR: mongod 启动失败，日志末尾："
    tail -n 30 {data}/mongod.log 2>/dev/null || true
    exit 1
fi

# ---------- 等待端口就绪（用 mongo/mongosh 客户端 ping 探测，最可靠）----------
echo "[deploy] 等待 MongoDB 端口 {port} 就绪..."
CLI={base}/bin/mongosh
[ ! -x "$CLI" ] && CLI=$(which mongosh 2>/dev/null || which mongo 2>/dev/null)
[ ! -x "$CLI" ] && CLI={base}/bin/mongo
ready=0
for i in $(seq 1 60); do
    if [ -x "$CLI" ] && $CLI --port {port} --quiet --eval "db.runCommand({{ping:1}}).ok" 2>/dev/null | grep -q 1; then
        ready=1
        break
    fi
    sleep 1
done
if [ $ready -ne 1 ]; then
    echo "[deploy] ERROR: MongoDB 端口 {port} 在限时内未就绪"
    tail -n 30 {data}/mongod.log 2>/dev/null || true
    exit 1
fi
echo "[deploy] MongoDB 版本: $($CLI --port {port} --quiet --eval "db.version()" 2>&1 | head -1)"
echo "[deploy] mongod 启动完成"

# ---------- 创建管理员账号（认证开启时）----------
if [ "{mongo_auth}" = "1" ]; then
    echo "[deploy] 创建管理员账号 admin / 指定密码..."
    CLI={base}/bin/mongosh
    [ ! -x "$CLI" ] && CLI=$(which mongosh 2>/dev/null || which mongo 2>/dev/null)
    [ ! -x "$CLI" ] && CLI={base}/bin/mongo
    if [ -z "$CLI" ] || [ ! -x "$CLI" ]; then
        echo "[deploy] WARN: 未找到 mongosh/mongo 客户端，跳过账号创建（认证启用后需手动建账号）"
    else
        # 副本集 + 认证必须配置 keyFile，否则 mongod 启动报错
        if [ -n "{mongo_repl}" ]; then
            echo "[deploy] 生成副本集 keyFile..."
            if command -v openssl >/dev/null 2>&1; then
                openssl rand -base64 756 > {base}/keyfile
            else
                head -c 756 /dev/urandom | base64 > {base}/keyfile
            fi
            chmod 600 {base}/keyfile
            chown mongod:mongod {base}/keyfile
        fi
        # 若配置了副本集，需先初始化单节点副本集，否则无法创建用户（not master）
        if [ -n "{mongo_repl}" ]; then
            echo "[deploy] 初始化副本集 {mongo_repl} ..."
            REPL_NAME="{mongo_repl}"
            REPL_PORT={port}
            cat > /var/tmp/rs_init.js << RSEOF
rs.initiate({{
  _id: "{mongo_repl}",
  members: [{{ _id: 0, host: "127.0.0.1:{port}" }}]
}})
RSEOF
            $CLI --port {port} admin --quiet --eval "$(cat /var/tmp/rs_init.js)" 2>&1 | head -5
            echo "[deploy] 等待副本集变为 PRIMARY ..."
            for i in $(seq 1 30); do
                role=$($CLI --port {port} --quiet --eval "rs.status().myState" 2>/dev/null | head -1)
                if [ "$role" = "1" ]; then
                    echo "[deploy] 副本集已为 PRIMARY"
                    break
                fi
                sleep 1
            done
        fi
        echo "[deploy] 创建 admin 账号..."
        $CLI --port {port} admin --quiet --eval '
            db.createUser({{ user: "admin", pwd: "{pw}", roles: [ {{ role: "root", db: "admin" }} ] }})
        ' 2>&1 | head -5
        # 关闭 mongod 并以认证模式重启
        echo "[deploy] 关闭 mongod 并以认证模式重启..."
        $CLI --port {port} admin -u admin -p "{pw}" --authenticationDatabase admin --quiet --eval "db.shutdownServer()" 2>&1 | head -3 || true
        sleep 1
        $CLI --port {port} admin --quiet --eval "db.shutdownServer()" 2>&1 | head -3 || true
        # 等待 mongod 真正退出（端口释放）
        for i in $(seq 1 30); do
            if ! ss -lntp 2>/dev/null | grep -qE ":{port}\\s" && ! netstat -lntp 2>/dev/null | grep -qE ":{port}\\s"; then
                break
            fi
            sleep 1
        done
        # 启用 authorization（追加 security 段到配置文件末尾，避免 sed 转义问题）
        if [ -n "{mongo_repl}" ]; then
            cat >> {base}/mongod.conf << 'SECEOF'

security:
  authorization: enabled
  keyFile: {base}/keyfile
SECEOF
        else
            cat >> {base}/mongod.conf << 'SECEOF'

security:
  authorization: enabled
SECEOF
        fi
        $MONGOD --config {base}/mongod.conf --fork 2>&1 | head -10
        # 用新账号验证登录
        AUTH_OK=0
        for i in $(seq 1 10); do
            if $CLI --port {port} -u admin -p "{pw}" --authenticationDatabase admin --quiet --eval "db.runCommand({{ping:1}})" >/dev/null 2>&1; then
                AUTH_OK=1
                break
            fi
            sleep 1
        done
        if [ $AUTH_OK -ne 1 ]; then
            echo "[deploy] ERROR: 使用 admin 账号认证登录验证失败。"
            exit 1
        fi
        echo "[deploy] 管理员账号认证验证通过"
    fi
fi

echo "[deploy] 写入 /etc/profile.d/mongodb.sh ..."
cat > /etc/profile.d/mongodb.sh << 'PROFILEEOF'
export MONGO_HOME={base}
export PATH=$MONGO_HOME/bin:$PATH
PROFILEEOF
chmod 644 /etc/profile.d/mongodb.sh
ldconfig
echo "[deploy] MongoDB 部署完成! 端口={port}  数据目录={data}  环境变量: /etc/profile.d/mongodb.sh"
echo "提示：新开 SSH 终端前请先 source /etc/profile 或重新登录"
echo "DEPLOY_OK"

"""
    elif db_type == "opengauss":
        og_os_user = params.get("og_os_user", "omm")
        og_app_user = params.get("og_app_user", "gaussadmin")
        og_init_pwd = params.get("og_init_pwd", "Gauss@123")
        og_max_mem = params.get("og_max_mem", "2GB")
        og_shared_buf = params.get("og_shared_buf", "256MB")

        return f"""#!/bin/bash
# AIDBM openGauss 单机自包含部署（多 OS 兼容：openEuler/CentOS/RHEL/Ubuntu/Kylin/UOS）
# 特性：自动适配包管理器、自动处理依赖、修复 libssl 与 core_pattern 兼容问题
set +e
echo "[deploy] ====== openGauss 部署开始 ======"
if [ "$(id -u)" -ne 0 ]; then echo "[deploy] ERROR: 请使用 root 用户部署"; exit 1; fi

INSTALL_DIR="{base}"
DATA_DIR="{data}"
PORT={port}
DB_OS_USER="{og_os_user}"
APP_USER="{og_app_user}"
APP_PWD="{pw}"
INIT_PWD="{og_init_pwd}"
PKG="{pkg}"

echo "[deploy] 1. 识别操作系统与包管理器..."
if command -v dnf >/dev/null 2>&1; then PKG_MGR=dnf
elif command -v yum >/dev/null 2>&1; then PKG_MGR=yum
elif command -v apt-get >/dev/null 2>&1; then PKG_MGR=apt-get
else echo "[deploy] ERROR: 未识别的包管理器，请手动安装依赖"; exit 1; fi
echo "[deploy] 使用包管理器: $PKG_MGR"

echo "[deploy] 2. 检查并安装系统依赖..."
if [ "$PKG_MGR" = "apt-get" ]; then
    apt-get update
    for p in bzip2 libaio1 libreadline-dev flex bison libncurses5-dev libopenblas-dev wget make gcc perl zlib1g-dev; do
        dpkg -s $p >/dev/null 2>&1 || apt-get install -y $p || echo "[deploy] WARN: $p 安装失败"
    done
else
    for p in bzip2 libaio readline flex bison ncurses-devel openblas wget make gcc perl zlib-devel; do
        rpm -q $p >/dev/null 2>&1 || $PKG_MGR install -y $p || echo "[deploy] WARN: $p 安装失败"
    done
fi

echo "[deploy] 3. 修复系统 core dump 路径 (openGauss 强依赖)..."
CORE_PATTERN=$(cat /proc/sys/kernel/core_pattern 2>/dev/null)
if [[ "$CORE_PATTERN" == \\|* ]]; then
    echo "检测到 core_pattern 以管道符开头，修改为普通路径"
    echo "/tmp/core-%e.%p" > /proc/sys/kernel/core_pattern
fi

echo "[deploy] 4. 查找并校验安装包架构..."
TARBALL="$PKG"
if [ -z "$TARBALL" ] || [ ! -f "$TARBALL" ]; then
    TARBALL=$(find /tmp /root -maxdepth 1 -name "*openGauss-Server-*.tar.bz2" 2>/dev/null | head -n 1)
fi
if [ -z "$TARBALL" ]; then echo "[deploy] ERROR: 未找到 openGauss 安装包(*openGauss-Server-*.tar.bz2)"; exit 1; fi
echo "[deploy] 找到安装包: $TARBALL"
PKG_ARCH=$(echo "$TARBALL" | grep -oE 'x86_64|aarch64')
SYS_ARCH=$(uname -m)
if [ -n "$PKG_ARCH" ] && [ "$SYS_ARCH" != "$PKG_ARCH" ]; then
    echo "[deploy] ERROR: 架构不匹配！系统为 $SYS_ARCH，安装包为 $PKG_ARCH"; exit 1
fi
# glibc 预检：openEuler/Ubuntu 高版本构建的包在 CentOS 7 等低 glibc 系统上无法运行。
# GLIBC 版本行属致命（无法像普通 so 那样推补），必须提前失败并给出明确指引。
mkdir -p /var/tmp/aidbm_gauss_probe
if tar -xf "$TARBALL" -C /var/tmp/aidbm_gauss_probe 2>/dev/null; then
    PROBE_BIN=$(find /var/tmp/aidbm_gauss_probe -name gs_ctl -type f 2>/dev/null | head -1)
    if [ -n "$PROBE_BIN" ]; then
        # 用包自带 lib 隔离解析，避免主机上残留的同名旧库（如上次失败部署遗留）污染探测结果
        PROBE_LIB=$(dirname "$(dirname "$PROBE_BIN")")/lib
        MISS=$(LD_LIBRARY_PATH="$PROBE_LIB" ldd "$PROBE_BIN" 2>&1 | grep -E "version .GLIBC_" | head -3)
        if [ -n "$MISS" ]; then
            echo "[deploy] ERROR: 安装包与目标系统 glibc 不兼容（致命，无法通过推补依赖库解决）："
            echo "$MISS"
            echo "[deploy] ERROR: 当前系统 $(cat /etc/os-release 2>/dev/null | grep -oE 'VERSION="[0-9.]+"' | head -1) glibc $(ldd --version | head -1 | grep -oE '[0-9]+\\.[0-9]+$')"
            echo "[deploy] ERROR: 请改用与目标 OS 匹配的 openGauss 安装包（CentOS 7 请用 openGauss CentOS 7 构建版，如 openGauss-Server-6.0.0-CentOS7-x86_64.tar.bz2）。"
            rm -rf /var/tmp/aidbm_gauss_probe
            exit 1
        fi
    fi
fi
rm -rf /var/tmp/aidbm_gauss_probe

echo "[deploy] 5. 清理旧环境残留..."
pkill -9 -f "$INSTALL_DIR/bin/gaussdb" 2>/dev/null
pkill -9 -f "$INSTALL_DIR/bin/gs_ctl" 2>/dev/null
ipcs -m | awk '$2 ~ /^[0-9]+$/ {{print $2}}' | xargs -r ipcrm -m 2>/dev/null
rm -rf "$INSTALL_DIR" "$DATA_DIR" /var/tmp/aidbm_gauss_src
rm -rf "/home/$DB_OS_USER/.bash_profile" 2>/dev/null
# 上次失败部署可能遗留的 ldconfig 指向，会污染后续 glibc 预检与运行时库解析，必须一并清理
rm -f /etc/ld.so.conf.d/gaussdb.conf
ldconfig 2>/dev/null

echo "[deploy] 6. 创建系统用户与组..."
id -u "$DB_OS_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$DB_OS_USER"
groupadd -f dbgroup && usermod -a -G dbgroup "$DB_OS_USER"
# 历史残留用户可能家目录缺失（如被 userdel -r 清理过），必须补建，否则后续写 profile 与 su - 全部静默失败
if [ ! -d "/home/$DB_OS_USER" ]; then
    mkdir -p "/home/$DB_OS_USER"
    cp -a /etc/skel/. "/home/$DB_OS_USER"/ 2>/dev/null
    chown -R "$DB_OS_USER":dbgroup "/home/$DB_OS_USER"
    usermod -d "/home/$DB_OS_USER" "$DB_OS_USER" 2>/dev/null
    echo "[deploy] 已补建家目录 /home/$DB_OS_USER"
fi

echo "[deploy] 7. 解压并部署二进制文件..."
mkdir -p /var/tmp/aidbm_gauss_src
tar -xf "$TARBALL" -C /var/tmp/aidbm_gauss_src || {{ echo "[deploy] ERROR: 解压失败"; exit 1; }}
BIN_GS=$(find /var/tmp/aidbm_gauss_src -maxdepth 4 -type f -name gs_ctl 2>/dev/null | head -1)
if [ -z "$BIN_GS" ]; then echo "[deploy] ERROR: 解压后未找到 gs_ctl"; exit 1; fi
GAUSSHOME=$(dirname "$(dirname "$BIN_GS")")
if [ "$GAUSSHOME" = "/" ]; then GAUSSHOME=$(dirname "$BIN_GS"); fi
echo "[deploy] GAUSSHOME=$GAUSSHOME"
mkdir -p "$INSTALL_DIR"
cp -a "$GAUSSHOME"/* "$INSTALL_DIR"/
chown -R "$DB_OS_USER":dbgroup "$INSTALL_DIR"

echo "[deploy] 8. 处理底层依赖库兼容性..."
for lib in libssl.so.1.1 libcrypto.so.1.1; do
    if [ -f "/var/tmp/aidbm_gauss_src/lib/$lib" ]; then
        cp -a "/var/tmp/aidbm_gauss_src/lib/$lib" "$INSTALL_DIR/lib/"
        echo "[deploy] 已从安装包提取并部署 $lib"
    fi
done
for lib in libopenblas.so.0 libgfortran.so.5 libquadmath.so.0; do
    SYS_LIB=$(ldconfig -p | grep "$lib" | awk '{{print $NF}}' | head -n 1)
    if [ -n "$SYS_LIB" ] && [ ! -e "$INSTALL_DIR/lib/$lib" ]; then
        ln -sf "$SYS_LIB" "$INSTALL_DIR/lib/$lib"
        echo "[deploy] 已链接 $lib -> $SYS_LIB"
    fi
done
echo "$INSTALL_DIR/lib" > /etc/ld.so.conf.d/gaussdb.conf
ldconfig
# 释放磁盘：解压源目录中的 lib 兼容库已复制完毕，删除解压残留（数据目录在本盘空间紧张时必须）
rm -rf /var/tmp/aidbm_gauss_src

echo "[deploy] 9. 配置环境变量..."
cat > "/home/$DB_OS_USER/.bash_profile" <<'PROFILEEOF'
export GAUSSHOME="{base}"
export PATH=$GAUSSHOME/bin:$PATH
export LD_LIBRARY_PATH=$GAUSSHOME/lib:$LD_LIBRARY_PATH
PROFILEEOF
if [ ! -s "/home/$DB_OS_USER/.bash_profile" ]; then
    echo "[deploy] ERROR: 环境变量文件写入失败（/home/$DB_OS_USER/.bash_profile）"; exit 1
fi
chown "$DB_OS_USER":dbgroup "/home/$DB_OS_USER/.bash_profile"

echo "[deploy] 10. 初始化数据库 (gs_initdb)..."
mkdir -p "$DATA_DIR"
chown -R "$DB_OS_USER":dbgroup "$(dirname "$(dirname "$DATA_DIR")")" "$(dirname "$DATA_DIR")"
su - "$DB_OS_USER" -c "ulimit -c unlimited; source ~/.bash_profile; gs_initdb -w $INIT_PWD -D '$DATA_DIR' --nodename single_node"
if [ $? -ne 0 ]; then echo "[deploy] ERROR: gs_initdb 初始化失败，请查看上方日志"; exit 1; fi

echo "[deploy] 11. 修改数据库配置 (监听/端口/md5认证)..."
cat >> "$DATA_DIR/postgresql.conf" <<CONFEOF
listen_addresses = '*'
password_encryption_type = 0
port = {port}
max_process_memory = {og_max_mem}
shared_buffers = {og_shared_buf}
CONFEOF
cat >> "$DATA_DIR/pg_hba.conf" <<HBAEOF
host    all             all             0.0.0.0/0               md5
host    replication     all             0.0.0.0/0               md5
HBAEOF
chown -R "$DB_OS_USER":dbgroup "$DATA_DIR"

echo "[deploy] 11.5 内核共享内存参数检查 (openGauss 需要 SHMMAX >= 1GB)..."
CUR_SHMMAX=$(cat /proc/sys/kernel/shmmax 2>/dev/null || echo 0)
if [ "$CUR_SHMMAX" -lt 1073741824 ]; then
    MEM_BYTES=$(free -b | awk '/Mem:/{{print $2}}')
    sysctl -w kernel.shmmax=1073741824 >/dev/null 2>&1
    sysctl -w kernel.shmall=$((MEM_BYTES / 4096)) >/dev/null 2>&1
    echo "kernel.shmmax = 1073741824" > /etc/sysctl.d/99-aidbm-gaussdb.conf
    echo "kernel.shmall = $((MEM_BYTES / 4096))" >> /etc/sysctl.d/99-aidbm-gaussdb.conf
    echo "[deploy] 已调大 kernel.shmmax -> 1GB (原 $CUR_SHMMAX)"
fi

echo "[deploy] 12. 启动数据库并创建业务账号..."
su - "$DB_OS_USER" -c "source ~/.bash_profile; gs_ctl start -D '$DATA_DIR' -Z single_node -l '$DATA_DIR/start.log'"
sleep 5
cat > /tmp/aidbm_gauss_init.sql <<SQLEOF
CREATE USER {og_app_user} WITH PASSWORD '{pw}';
GRANT ALL PRIVILEGES TO {og_app_user};
SQLEOF
chown "$DB_OS_USER":dbgroup /tmp/aidbm_gauss_init.sql
su - "$DB_OS_USER" -c "source ~/.bash_profile; gsql -d postgres -p {port} -f /tmp/aidbm_gauss_init.sql"
if [ $? -ne 0 ]; then echo "[deploy] WARN: 业务用户创建失败（可能已存在）"; fi
rm -f /tmp/aidbm_gauss_init.sql

echo "[deploy] 13. 防火墙放行端口..."
if systemctl is-active --quiet firewalld 2>/dev/null; then
    firewall-cmd --zone=public --add-port=$PORT/tcp --permanent && firewall-cmd --reload
elif command -v ufw >/dev/null 2>&1; then
    ufw allow $PORT/tcp
fi

echo "[deploy] 14. 安装后自检..."
if ss -tln | grep -q ":$PORT "; then
    echo "[deploy] SUCCESS: openGauss 安装完成并成功启动！"
    echo "[deploy] 端口: $PORT  业务账号: $APP_USER  数据目录: $DATA_DIR"
    echo "DEPLOY_OK"
else
    echo "[deploy] ERROR: 端口 $PORT 未监听，请检查启动日志 $DATA_DIR/start.log"
    tail -n 30 "$DATA_DIR/start.log" 2>/dev/null
    exit 1
fi

"""
    elif db_type == "dnsmasq":
        # DNS 服务器部署（容灾切换的流量牵引底座，对标政务云方案 §4.1.4
        # 「部署 DNS 服务器」：主备中心各一台，业务通过域名访问实现 IP 解耦）
        dns_domain = params.get("dns_domain", "")
        dns_records = params.get("dns_records") or []
        install_mode = params.get("dns_install_mode", "auto")  # auto|yum|docker
        record_lines = "\n".join(
            "address=/%s/%s" % (r.get("domain", dns_domain), r.get("ip", ""))
            for r in dns_records if r.get("domain"))
        return f"""#!/bin/bash
# dnsmasq DNS 服务器部署（容灾切换流量牵引）
set +e
echo "[deploy] ====== dnsmasq DNS 部署开始 ======"
DNS_CONF={base}/dnsmasq.conf
mkdir -p {base}

# 安装方式自动选择：优先 yum（CentOS base 源自带 dnsmasq），无源则 docker
if [ "{install_mode}" = "docker" ] || ! command -v dnsmasq >/dev/null 2>&1 && ! yum install -y dnsmasq >/dev/null 2>&1; then
    if command -v docker >/dev/null 2>&1; then
        echo "[deploy] yum 不可用，改用 docker 方式"
        docker rm -f dnsmasq-dr >/dev/null 2>&1
        mkdir -p {base}
        cat > $DNS_CONF << 'DNSEOF'
# A 记录（容灾切换：域名 → IP）
{record_lines}
DNSEOF
        docker run -d --name dnsmasq-dr --restart unless-stopped \
            -p 53:53/udp -p 53:53/tcp \
            -v $DNS_CONF:/etc/dnsmasq.conf jpillora/dnsmasq >/dev/null
        sleep 2
        if docker ps --format '{{{{.Names}}}}' | grep -q dnsmasq-dr; then
            echo "[deploy] dnsmasq 容器已启动（53 端口）"
        else
            echo "[deploy] ERROR: dnsmasq 容器启动失败"
            exit 1
        fi
        echo "[deploy] DNS 记录:"
        cat $DNS_CONF
        echo "[deploy] 提示：客户端 /etc/resolv.conf 首行添加 nameserver $(hostname -I | awk '{{print $1}}')"
        echo "DEPLOY_OK"
        exit 0
    fi
    echo "[deploy] ERROR: yum 与 docker 均不可用，无法安装 dnsmasq"
    exit 1
fi

# yum 方式（systemd 管理）
mkdir -p {base}
cat > $DNS_CONF << 'DNSEOF'
# A 记录（容灾切换：域名 → IP）
{record_lines}
DNSEOF
cat > /etc/dnsmasq.d/dr.conf << 'DNSEOF2'
{record_lines}
DNSEOF2
systemctl enable dnsmasq >/dev/null 2>&1
systemctl restart dnsmasq
sleep 1
if systemctl is-active dnsmasq >/dev/null 2>&1; then
    echo "[deploy] dnsmasq 服务已启动（53 端口，systemd 管理）"
else
    echo "[deploy] ERROR: dnsmasq 服务启动失败"
    journalctl -u dnsmasq -n 10
    exit 1
fi
ss -uln | grep -q ":53 " && echo "[deploy] 53 端口监听正常"
echo "[deploy] DNS 记录:"
cat /etc/dnsmasq.d/dr.conf 2>/dev/null || cat $DNS_CONF
echo "[deploy] 提示：客户端 /etc/resolv.conf 首行添加 nameserver $(hostname -I | awk '{{print $1}}')"
echo "DEPLOY_OK"

"""
    else:
        raise RuntimeError(f"不支持的数据库类型: {db_type}")


def run_deployment(dep_id: int) -> None:
    """后台线程执行数据库部署。"""
    dep = models.get_deployment(dep_id)
    if not dep:
        _logger.error("[deploy] 部署记录 %s 不存在", dep_id)
        return

    models.update_deployment(dep_id, {"status": "running", "started_at": db.now_iso()})
    _logger.info("[deploy] 开始部署 %s (%s)", dep_id, dep.get("name"))

    log_buf = []
    def log(msg):
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        log_buf.append(line)
        _logger.info("[deploy %s] %s", dep_id, msg)
        # 每写 5 行刷一次 DB（避免过度 I/O）
        if len(log_buf) % 5 == 0:
            models.update_deployment(dep_id, {"log_output": "\n".join(log_buf)})

    try:
        log(f"连接部署目标...")
        client, h = _get_ssh_client_from_dep(dep)
        is_local = client is None
        if is_local:
            log("目标为平台本机，部署脚本将本地直接执行（无 SSH）")
        else:
            log(f"已连接: {h.get('hostname') or h.get('host')}")

        # 上传安装包（如果提供了本地路径）——仅远程目标需要（本机包路径直接使用）
        pkg_path = (dep.get("package_path") or "").strip()
        log(f"部署包路径: {pkg_path}")
        # 本机部署：安装包/依赖包已在目标机（=平台机），直接用平台侧路径，
        # 跳过全部 SFTP 上传；远程部署才走上传流程
        if is_local:
            pkg_path = (dep.get("package_path") or "").strip()
            if pkg_path and not os.path.isfile(pkg_path):
                raise RuntimeError(f"安装包在平台机上不存在: {pkg_path}")
            dep_pkg_remote = (dep.get("dependency_path") or "NONE")
            log(f"本机部署：安装包 {pkg_path} 直接使用，无需上传")
        elif pkg_path:
            if os.path.isfile(pkg_path):
                remote_pkg = "/var/tmp/" + os.path.basename(pkg_path)
                # 本机部署防自毁：仅当目标主机确为平台本机且 remote_pkg 与
                # 源路径相同时才跳过上传（sftp.put 自己到自己会把包截断成 0 字节）；
                # 远程主机即使路径同名也必须真实上传
                target_host = h.get("hostname") or h.get("host") or ""
                if (os.path.abspath(remote_pkg) == os.path.abspath(pkg_path)
                        and _is_local_target(target_host)):
                    log(f"安装包已在目标主机同路径（本机部署），跳过上传: {remote_pkg}")
                else:
                    try:
                        log(f"上传安装包: {pkg_path} -> {remote_pkg}")
                        sftp = client.open_sftp()
                        sftp.put(pkg_path, remote_pkg)
                        sftp.close()
                        log(f"安装包上传完成")
                        # 更新 remote package path
                        models.update_deployment(dep_id, {"package_path": remote_pkg})
                        pkg_path = remote_pkg
                    except Exception as e:
                        log(f"安装包上传失败: {e}")
                        raise
            elif pkg_path.startswith(("/", "~")):
                # 用户填的是远程路径，检查目标主机是否存在
                log(f"检查远程包是否存在: {pkg_path}")
                out, _, rc = _ssh_exec(client, f'test -f "{pkg_path}" && echo "EXISTS" || echo "NOT_FOUND"')
                exists = 'EXISTS' in out
                log(f"远程包 {pkg_path}: {'已存在' if exists else '未找到'}")
                if not exists:
                    raise RuntimeError(f"远程安装包不存在: {pkg_path}")
            else:
                raise RuntimeError(f"安装包路径无效或本平台暂存文件已丢失: {pkg_path}")

        # 上传依赖包（如 gcc RPM 离线包，Redis 编译需要）
        dep_pkg_path = (dep.get("dependency_path") or "").strip()
        dep_pkg_remote = "NONE"
        if dep_pkg_path:
            if os.path.isfile(dep_pkg_path):
                dep_pkg_remote = "/var/tmp/" + os.path.basename(dep_pkg_path)
                try:
                    log(f"上传依赖包: {dep_pkg_path} -> {dep_pkg_remote}")
                    sftp = client.open_sftp()
                    sftp.put(dep_pkg_path, dep_pkg_remote)
                    sftp.close()
                    log(f"依赖包上传完成")
                except Exception as e:
                    log(f"依赖包上传失败: {e}")
                    raise
            elif dep_pkg_path.startswith(("/", "~")):
                log(f"检查远程依赖包: {dep_pkg_path}")
                out, _, _ = _ssh_exec(client, f'test -f "{dep_pkg_path}" && echo "EXISTS" || echo "NOT_FOUND"')
                dep_pkg_remote = dep_pkg_path if 'EXISTS' in out else "NONE"
                log(f"远程依赖包 {dep_pkg_path}: {'已存在' if dep_pkg_remote != 'NONE' else '未找到'}")
            else:
                log(f"依赖包路径无效: {dep_pkg_path}，将跳过依赖安装")
                dep_pkg_remote = "NONE"

        # 构建并写入安装脚本
        params = json.loads(dep.get("config_json") or "{}")
        params["package_path"] = pkg_path
        params["dep_pkg"] = dep_pkg_remote
        params["base_dir"] = dep.get("base_dir") or params.get("base_dir", "")
        params["data_dir"] = dep.get("data_dir") or params.get("data_dir", "")
        params["port"] = dep.get("port") or params.get("port", 0)
        params["password"] = dep.get("password") or params.get("password", "")

        script = _build_install_script(dep.get("db_type"), params)
        # ---- 本机部署分支：目标为平台机自身时无需 SSH，脚本直接本机执行 ----
        if client is None and h is None:
            import subprocess as _sp
            log("目标为平台本机，直接本地执行部署脚本（无 SSH）")
            # 平台本机部署脚本：用系统临时目录（tempfile 会自动避开不可写/
            # 只读的 /tmp 场景，也不与其它实例的部署脚本撞名）
            import tempfile as _tf
            _fd, local_script = _tf.mkstemp(prefix="aidbm_deploy_%d_" % dep_id,
                                            suffix=".sh")
            os.close(_fd)
            with open(local_script, "w", encoding="utf-8") as f:
                f.write(script)
            os.chmod(local_script, 0o755)
            models.update_deployment(dep_id, {"progress_pct": 50})
            proc = _sp.Popen(["bash", local_script], stdout=_sp.PIPE,
                             stderr=_sp.STDOUT, text=True)
            # 本机执行也要有超时：旧实现死等 stdout，脚本卡住时页面永远"运行中"
            import threading as _th
            import queue as _q
            _q_out = _q.Queue()

            def _pump():
                try:
                    for _ln in proc.stdout:
                        _q_out.put(_ln.rstrip("\n"))
                finally:
                    _q_out.put(None)

            _th.Thread(target=_pump, daemon=True).start()
            _exec_timeout = int(params.get("deploy_timeout") or 3600)
            _deadline = time.time() + _exec_timeout
            while True:
                try:
                    line = _q_out.get(timeout=1)
                except _q.Empty:
                    if proc.poll() is not None and _q_out.empty():
                        break
                    if time.time() > _deadline:
                        proc.kill()
                        raise RuntimeError(
                            "本机部署执行超时（>%ds）：可能卡在解压/初始化，"
                            "请检查磁盘与内存" % _exec_timeout)
                    continue
                if line is None:
                    break
                if line.strip():
                    log(line.strip())
            rc = proc.wait()
            os.unlink(local_script)
            finished = db.now_iso()
            if rc == 0:
                models.update_deployment(dep_id, {
                    "status": "success", "progress_pct": 100,
                    "finished_at": finished})
                log("部署完成（本机执行）")
            else:
                models.update_deployment(dep_id, {
                    "status": "failed", "progress_pct": 100,
                    "finished_at": finished})
                log("部署失败（本机执行，rc=%d）" % rc)
            return
        remote_script = "/var/tmp/deploy_install.sh"
        log("上传安装脚本...")
        # 通过 echo 写入脚本到远程（多行处理）
        _ssh_exec(client, f"cat > {remote_script} << 'SCRIPTEOF'\n{script}\nSCRIPTEOF")
        _ssh_exec(client, f"chmod +x {remote_script}")

        models.update_deployment(dep_id, {"progress_pct": 30})

        # 执行脚本
        log(f"开始执行安装脚本...")
        _, _, _ = _ssh_exec(client, f"chmod +x {remote_script}")
        models.update_deployment(dep_id, {"progress_pct": 50})

        # 流式执行并捕获输出
        transport = client.get_transport()
        session = transport.open_session()
        session.exec_command(f"bash {remote_script}")
        # 执行看门狗：远端脚本卡死（解压慢/OOM/等待交互/会话半死）时，旧实现会
        # 永远停在 while 循环里等 exit_status_ready()，页面一直是「运行中」
        # （171 实测卡死 5 分钟以上且无任何输出，最后靠人工介入）。
        _exec_timeout = int(params.get("deploy_timeout") or 3600)
        _idle_limit = int(params.get("deploy_idle_timeout") or 900)
        _deadline = time.time() + _exec_timeout
        _last_out = time.time()
        while not session.exit_status_ready():
            _tr = client.get_transport()
            if _tr is None or not _tr.is_active():
                raise RuntimeError(
                    "SSH 会话中断：部署脚本执行未完成（远端可能仍在运行，请检查 %s）"
                    % remote_script)
            if time.time() > _deadline:
                raise RuntimeError(
                    "部署执行超时（超过 %ds）：可能卡在解压/初始化/等待交互，"
                    "请检查目标机磁盘、内存（是否被 OOM 杀掉）与安装包完整性"
                    % _exec_timeout)
            if time.time() - _last_out > _idle_limit:
                raise RuntimeError(
                    "部署执行 %ds 无任何输出，判定卡死：请检查目标机内存（dmesg | grep -i oom）"
                    "与磁盘空间；远端脚本仍在 %s，必要时手工 kill"
                    % (_idle_limit, remote_script))
            if session.recv_ready():
                chunk = session.recv(4096).decode("utf-8", "replace")
                _last_out = time.time()
                for line in chunk.strip().split("\n"):
                    if line.strip():
                        log(line.strip())
                        if line.strip() == "DEPLOY_OK":
                            pass
            if session.recv_stderr_ready():
                chunk = session.recv_stderr(4096).decode("utf-8", "replace")
                _last_out = time.time()
                for line in chunk.strip().split("\n"):
                    s = line.strip()
                    if not s:
                        continue
                    # 仅在明显是错误时才加 ERR: 标签；MySQL/PG 等会把 info/warning 也写 stderr
                    if _is_real_error(s):
                        log(f"ERR: {s}")
                    else:
                        log(s)
            time.sleep(0.1)
        # drain remaining
        while session.recv_ready():
            chunk = session.recv(4096).decode("utf-8", "replace")
            for line in chunk.strip().split("\n"):
                if line.strip():
                    log(line.strip())
        rc = session.recv_exit_status()

        all_log = "\n".join(log_buf)
        if rc == 0:
            log("部署完成!")
            models.update_deployment(dep_id, {
                "status": "success", "progress_pct": 100,
                "finished_at": db.now_iso(), "log_output": all_log})
            _logger.info("[deploy] %s 部署成功", dep_id)
        else:
            log(f"部署失败 (exit={rc})")
            models.update_deployment(dep_id, {
                "status": "failed", "progress_pct": 50,
                "finished_at": db.now_iso(), "log_output": all_log})
            _logger.error("[deploy] %s 部署失败 rc=%d", dep_id, rc)

    except Exception as e:
        log(f"部署异常: {e}")
        all_log = "\n".join(log_buf)
        models.update_deployment(dep_id, {
            "status": "failed", "progress_pct": 0,
            "finished_at": db.now_iso(), "log_output": all_log})
        _logger.exception("[deploy] %s 部署异常", dep_id)


def _ssh_exec(client, cmd: str, timeout: int = 30):
    """在已连接的 SSH 客户端上执行命令。"""
    _, sout, serr = client.exec_command(cmd, timeout=timeout)
    out = sout.read().decode("utf-8", "replace")
    err = serr.read().decode("utf-8", "replace")
    rc = sout.channel.recv_exit_status()
    return out, err, rc


def _is_real_error(s: str) -> bool:
    """判断 stderr 一行是否真的表示错误（MySQL/PG/Redis 大量 info/warning 写 stderr）。"""
    up = s.upper()
    # 显式错误标记
    if "[ERROR]" in up or up.startswith("ERROR "):
        return True
    if "FATAL" in up and "ERROR" in up:
        return True
    # MySQL 错误格式：2025-... [ERROR] [MY-...] message
    if " [ERROR] " in s and "[MY-" in s:
        return True
    return False


def _write_env_profile(path_dir: str, lines: list) -> str:
    """生成 /etc/profile.d/XXX.sh 内容（用于持久化 PATH 等环境变量）。"""
    body = "\n".join(lines) + "\n"
    return f"""
echo "[deploy] 写入 /etc/profile.d/{os.path.basename(path_dir)}.sh ..."
cat > {path_dir} << 'PROFILEEOF'
{body}
PROFILEEOF
chmod 644 {path_dir}
"""


def run_deployment_async(dep_id: int) -> None:
    """异步执行部署（后台线程）。"""
    t = threading.Thread(target=run_deployment, args=(dep_id,), daemon=True,
                         name=f"deploy-{dep_id}")
    t.start()
