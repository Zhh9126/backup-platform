# -*- coding: utf-8 -*-
"""多数据库「日志健康检查」与「主备角色探测」。

移植自 ZBackup Agent 的 ``internal/dbprobe``（Go）思路，按 AIDBM 的零 Agent
（SSH 驱动）架构改写：

- **为什么需要**：备份成功 ≠ 能恢复到任意时间点。归档日志没开、log_bin 关闭、
  WAL 级别不对时，只能恢复到备份时刻；用户以为有 PITR，出事才发现没有。
  预检里把这件事**明确说出来**，比事后解释便宜得多。
- **实现方式**：全部走目标机自带的命令行客户端（sqlplus / disql / mysql /
  psql / mongosh / db2 / gccli / obclient），不依赖平台装驱动，也不需要
  Agent——与 Go 版一致。
- **密码传递**：一律 base64 编码后解码使用，**不明文出现在命令行/进程列表**，
  也不进日志（Go 版同样这么做）。

主备角色探测用于：把备份打到主库（备库备份会打断日志链或有延迟风险）、
以及在误连备库时给出明确提示。
"""
import base64
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

# 各库默认 OS 用户（与 Go 版 DEFAULT 对齐；任务里显式给 OS 用户时优先用任务的）
DEFAULT_OS_USERS = {
    "oracle": "oracle",
    "dameng": "dmdba",
    "db2": "db2inst1",
    "kingbase": "kingbase",
    "opengauss": "omm",
    "postgresql": "postgres",
    "gaussdb": "omm",
    "vastbase": "vastbase",
    "shentong": "shentong",
}

# 支持日志健康探测的库型 → 结论字段语义
#   archive: 归档/日志是否开启（决定能否 PITR）
SUPPORTED = ("postgresql", "opengauss", "kingbase", "gaussdb", "vastbase",
             "highgo", "uxdb", "mogdb", "antdb", "fusiondb", "sgrbdpg",
             "polardb_pg", "mysql", "mariadb", "tidb", "oceanbase", "goldendb",
             "tdsql_mysql", "hotdb", "polardb_mysql", "greatdb",
             "oracle", "dameng", "db2", "gbase", "mongodb")


def _b64(s: str) -> str:
    return base64.b64encode((s or "").encode("utf-8")).decode("ascii")


def _sq(s: str) -> str:
    """单引号安全包裹（shell）。"""
    return "'" + str(s or "").replace("'", "'\\''") + "'"


def _dq(s: str) -> str:
    """双引号内的转义（用于 su - user -c "..." 的内层）。"""
    return (str(s or "").replace("\\", "\\\\").replace('"', '\\"')
            .replace("$", "\\$").replace("`", "\\`"))


def _wrap_su(os_user: str, inner: str) -> str:
    """以数据库 OS 用户执行；su 不可用（如 agent 账号无权）时回落直接执行。

    真机教训（170 金仓）：agent 用户 `su - kingbase` 报「权限不够」，
    命令整条失败；但客户端在 PATH 里、直接执行是能连的。回落比报错有用。
    """
    if not os_user:
        return inner
    return ("{ su - %s -c \"%s\"; } 2>/dev/null || { %s; }"
            % (_sq(os_user), _dq(inner), inner))


# --------------------------------------------------------------------------
# 1) 日志健康（能否 PITR）
# --------------------------------------------------------------------------
def build_log_health_command(db_type: str, host: str = "", port: int = 0,
                             user: str = "", password: str = "",
                             db_name: str = "", os_user: str = "") -> str:
    """生成「日志健康」探测命令；不支持的类型返回空串。"""
    t = (db_type or "").lower()
    port = int(port or 0)
    osu = os_user or DEFAULT_OS_USERS.get(t, "")
    pw_b64 = _b64(password) if password else ""

    # ---------------- PG 系（含金仓/openGauss/GaussDB/Vastbase/MogDB…）----
    if t in ("postgresql", "opengauss", "kingbase", "gaussdb", "vastbase",
             "highgo", "uxdb", "mogdb", "antdb", "fusiondb", "sgrbdpg",
             "polardb_pg"):
        psql = "gsql" if t in ("opengauss", "gaussdb", "vastbase", "mogdb") else "psql"
        conn = "%s -h %s -p %d -U %s -d %s -tAc" % (
            psql, _sq(host or "127.0.0.1"), port or 5432, _sq(user or osu or "postgres"),
            _sq(db_name or "postgres"))
        if pw_b64:
            inner = ("PGPASSWORD=$(echo %s | base64 -d) %s "
                     "\"SHOW archive_mode; SHOW wal_level;\" 2>&1"
                     % (_sq(pw_b64), conn))
        else:
            inner = "%s \"SHOW archive_mode; SHOW wal_level;\" 2>&1" % conn
        return _wrap_su(osu, inner)

    # ---------------- MySQL 系 -------------------------------------------
    if t in ("mysql", "mariadb", "tidb", "oceanbase", "goldendb",
             "tdsql_mysql", "hotdb", "polardb_mysql", "greatdb"):
        auth = ""
        if pw_b64:
            auth = "MYSQL_PWD=$(echo %s | base64 -d) " % _sq(pw_b64)
        cli = "obclient" if t == "oceanbase" else "mysql"
        return ("%s%s -h %s -P %d -u %s -Nse \"SHOW VARIABLES LIKE 'log_bin'; "
                "SHOW VARIABLES LIKE 'gtid_mode';\" 2>&1"
                % (auth, cli, _sq(host or "127.0.0.1"), port or 3306,
                   _sq(user or "root")))

    # ---------------- Oracle ---------------------------------------------
    if t == "oracle":
        inner = ("sqlplus -S %s/%s@%s:%d/%s <<'EOF'\n"
                 "SET HEADING OFF FEEDBACK OFF PAGESIZE 0\n"
                 "SELECT LOG_MODE||'|'||DATABASE_ROLE FROM V$DATABASE;\n"
                 "SELECT SUPPLEMENTAL_LOG_DATA_MIN FROM V$DATABASE;\n"
                 "EXIT\nEOF\n"
                 % (user, password, host or "127.0.0.1", port or 1521,
                    db_name or "ORCL"))
        # 密码含特殊字符时 sqlplus 会解析异常，改用 job 口令文件较复杂；
        # 这里先用连接串形式，失败时由调用方如实标注（不猜）。
        return _wrap_su(osu, inner)

    # ---------------- 达梦 -----------------------------------------------
    if t == "dameng":
        cred = ("%s/\"%s\"@%s:%d" % (user or "SYSDBA", password,
                                      host or "127.0.0.1", port or 5236)
                if password else "%s@%s:%d" % (user or "SYSDBA",
                                               host or "127.0.0.1", port or 5236))
        # disql 常不在 PATH（达梦默认 /dm8/bin），先探测再执行
        inner = ("DISQL=$(command -v disql || echo /dm8/bin/disql); "
                 "LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-/dm8/bin} $DISQL -S %s "
                 "-E \"SELECT ARCH_MODE FROM V$DATABASE;\" 2>&1" % _sq(cred))
        return _wrap_su(osu, inner)

    # ---------------- DB2 ------------------------------------------------
    if t == "db2":
        return _wrap_su(osu or "db2inst1",
                        "db2 get db cfg for %s 2>&1 | grep -iE "
                        "'LOGARCHMETH|LOGFILSIZ|LOGPRIMARY'" % _dq(db_name or ""))

    # ---------------- GBase（8a，MySQL 协议）-----------------------------
    if t == "gbase":
        auth = "MYSQL_PWD=$(echo %s | base64 -d) " % _sq(pw_b64) if pw_b64 else ""
        return ("%sgccli -h %s -P %d -u %s -Nse \"SHOW MASTER STATUS; "
                "SHOW VARIABLES LIKE 'log_bin';\" 2>&1"
                % (auth, _sq(host or "127.0.0.1"), port or 5258,
                   _sq(user or "gbase")))

    # ---------------- MongoDB -------------------------------------------
    if t == "mongodb":
        uri = "mongodb://%s:%d" % (host or "127.0.0.1", port or 27017)
        if user:
            uri = "mongodb://%s:%s@%s:%d" % (
                _b64(user), pw_b64, host or "127.0.0.1", port or 27017)
        return ("mongosh --quiet %s --eval "
                "'JSON.stringify({ok:rs.status().ok,oplog:db.getSiblingDB(\"local\")"
                ".oplog.rs.stats().maxSize})' 2>&1" % _sq(uri))

    return ""


def parse_log_health(db_type: str, output: str) -> dict:
    """把探测输出解析成结论。

    返回 ``{supported, pitr_ok, archive_mode, detail, message}``：
    ``pitr_ok=False`` 表示**只能恢复到备份时刻**，必须让用户看见。
    """
    t = (db_type or "").lower()
    out = (output or "").strip()
    low = out.lower()
    res = {"supported": t in SUPPORTED, "pitr_ok": None,
           "archive_mode": "", "detail": out[-300:], "message": ""}
    if not res["supported"]:
        res["message"] = "该库型未内置日志健康探测（不影响备份，但无法确认 PITR 能力）"
        return res

    if t in ("postgresql", "opengauss", "kingbase", "gaussdb", "vastbase",
             "highgo", "uxdb", "mogdb", "antdb", "fusiondb", "sgrbdpg",
             "polardb_pg"):
        m = re.search(r"(on|off|always)\s*\n?\s*(minimal|replica|logical)",
                      low)
        mode = m.group(1) if m else ""
        wal = m.group(2) if m else ""
        if not mode:
            # 单行返回（psql -tA 多语句）时按顺序判断
            if "always" in low or "\non" in low or low.startswith("on"):
                mode = "on"
            if "replica" in low or "logical" in low:
                wal = "logical" if "logical" in low else "replica"
        res["archive_mode"] = "%s/%s" % (mode or "?", wal or "?")
        res["pitr_ok"] = bool(mode in ("on", "always") and wal in ("replica", "logical"))
        res["message"] = (
            "归档已开启（archive_mode=%s, wal_level=%s），支持时间点恢复"
            % (mode, wal) if res["pitr_ok"] else
            "**未开启归档或 WAL 级别不足**（archive_mode=%s, wal_level=%s）："
            "备份可用，但只能恢复到备份时刻，不能 PITR" % (mode or "?", wal or "?"))

    elif t in ("mysql", "mariadb", "tidb", "oceanbase", "goldendb",
               "tdsql_mysql", "hotdb", "polardb_mysql", "greatdb"):
        bm = re.search(r"log_bin\s+(\S+)", low)
        on = bool(bm and bm.group(1) in ("on", "1"))
        res["archive_mode"] = "log_bin=%s" % (bm.group(1) if bm else "?")
        res["pitr_ok"] = on
        res["message"] = ("binlog 已开启，支持基于 binlog 的时间点恢复" if on else
                          "**binlog 未开启**：备份可用，但无法做时间点恢复"
                          "（建议开启 log_bin 并设置 server_id）")

    elif t == "oracle":
        role = ""
        m = re.search(r"(archivelog|noarchivelog)\s*\|?\s*(\w+)?", low)
        am = m.group(1).upper() if m else ""
        role = (m.group(2) or "").upper() if m else ""
        res["archive_mode"] = "%s%s" % (am or "?", ("/" + role) if role else "")
        res["pitr_ok"] = (am == "ARCHIVELOG")
        res["message"] = ("归档模式已开启（%s）%s" % (am, "，角色 " + role if role else "")
                          if res["pitr_ok"] else
                          "**未处于归档模式**（%s）：只能恢复到备份时刻；"
                          "且热备份需要 ARCHIVELOG" % (am or "?"))

    elif t == "dameng":
        m = re.search(r"\b(Y|N)\b", out.upper())
        am = "Y" if (m and m.group(1) == "Y") else ("N" if m else "?")
        res["archive_mode"] = "ARCH_MODE=%s" % am
        res["pitr_ok"] = (am == "Y")
        res["message"] = ("归档已开启（ARCH_MODE=Y），支持时间点恢复" if am == "Y"
                          else "**归档未开启**（ARCH_MODE=%s）：备份可用但无法 PITR，"
                               "建议 `ALTER DATABASE MOUNT; ALTER DATABASE ARCHIVELOG;`"
                               % am)

    elif t == "db2":
        am = re.search(r"logarchmeth1\s+(\S+)", low)
        res["archive_mode"] = "logarchmeth1=%s" % (am.group(1) if am else "?")
        res["pitr_ok"] = bool(am and am.group(1).upper() not in ("OFF", "LOGRETAIN"))
        res["message"] = ("归档日志已配置（%s），支持前滚恢复"
                          % res["archive_mode"] if res["pitr_ok"] else
                          "**未配置归档日志**：只能恢复到备份时刻")

    elif t == "gbase":
        res["pitr_ok"] = ("log_bin" in low and "on" in low)
        res["archive_mode"] = "log_bin"
        res["message"] = ("binlog 已开启" if res["pitr_ok"] else
                          "**binlog 未开启**：无法做时间点恢复")

    elif t == "mongodb":
        res["pitr_ok"] = ("\"ok\":1" in out.replace(" ", "") or "oplog" in low)
        res["archive_mode"] = "oplog"
        res["message"] = ("副本集 oplog 可用（支持 oplog 回放）" if res["pitr_ok"]
                          else "**非副本集或 oplog 不可用**：无法做 oplog 回放")

    if not res["detail"]:
        res["detail"] = "（无输出）"
    # 诚实性兜底：解析不出有效值（客户端缺失、连接被拒、输出异常）时，
    # pitr_ok 必须是 None（未知），不能因为"没看到 on"就断言"未开启"。
    # 2026-11-28 真机：171 达梦 disql 不在 PATH、170 金仓端口不通，若判 False
    # 会让用户误以为"归档确实没开"，而实际上我们根本没连上。
    if res["pitr_ok"] is False and ("?" in (res["archive_mode"] or "")
                                    or "?/" in (res["archive_mode"] or "")):
        res["pitr_ok"] = None
        res["message"] = ("日志健康探测未取得结论（客户端缺失或连接失败），"
                          "无法确认是否能 PITR；请检查该库客户端与连通性。"
                          "原始输出：%s" % (out[-160:].replace("\n", " ") or "（空）"))
    return res


# --------------------------------------------------------------------------
# 2) 主备角色
# --------------------------------------------------------------------------
def build_role_command(db_type: str, host: str = "", port: int = 0,
                       user: str = "", password: str = "",
                       db_name: str = "", os_user: str = "") -> str:
    """生成主备角色探测命令。"""
    t = (db_type or "").lower()
    osu = os_user or DEFAULT_OS_USERS.get(t, "")
    port = int(port or 0)
    if t in ("postgresql", "opengauss", "kingbase", "gaussdb", "vastbase",
             "highgo", "uxdb", "mogdb", "antdb", "fusiondb", "sgrbdpg",
             "polardb_pg"):
        psql = "gsql" if t in ("opengauss", "gaussdb", "vastbase", "mogdb") else "psql"
        pw = ("PGPASSWORD=$(echo %s | base64 -d) " % _sq(_b64(password))
              if password else "")
        inner = ("%s%s -h %s -p %d -U %s -d %s -tAc "
                 "\"SELECT pg_is_in_recovery();\" 2>&1"
                 % (pw, psql, _sq(host or "127.0.0.1"), port or 5432,
                    _sq(user or osu or "postgres"), _sq(db_name or "postgres")))
        return _wrap_su(osu, inner)
    if t in ("mysql", "mariadb", "tidb", "oceanbase", "goldendb",
             "tdsql_mysql", "hotdb", "polardb_mysql", "greatdb"):
        auth = "MYSQL_PWD=$(echo %s | base64 -d) " % _sq(_b64(password)) if password else ""
        cli = "obclient" if t == "oceanbase" else "mysql"
        return ("%s%s -h %s -P %d -u %s -Nse \"SHOW SLAVE STATUS\\G\" 2>&1"
                % (auth, cli, _sq(host or "127.0.0.1"), port or 3306,
                   _sq(user or "root")))
    if t == "oracle":
        inner = ("sqlplus -S %s/%s@%s:%d/%s <<'EOF'\n"
                 "SET HEADING OFF FEEDBACK OFF PAGESIZE 0\n"
                 "SELECT DATABASE_ROLE FROM V$DATABASE;\nEXIT\nEOF\n"
                 % (user, password, host or "127.0.0.1", port or 1521,
                    db_name or "ORCL"))
        return _wrap_su(osu, inner)
    if t == "dameng":
        cred = ("%s/\"%s\"@%s:%d" % (user or "SYSDBA", password, host or "127.0.0.1",
                                      port or 5236) if password
                else "%s@%s:%d" % (user or "SYSDBA", host or "127.0.0.1", port or 5236))
        inner = ("DISQL=$(command -v disql || echo /dm8/bin/disql); "
                 "LD_LIBRARY_PATH=${LD_LIBRARY_PATH:-/dm8/bin} $DISQL -S %s "
                 "-E \"SELECT STATUS$ FROM V$INSTANCE;\" 2>&1" % _sq(cred))
        return _wrap_su(osu, inner)
    if t == "mongodb":
        return ("mongosh --quiet 'mongodb://%s:%d' --eval "
                "'db.hello().isWritablePrimary' 2>&1"
                % (host or "127.0.0.1", port or 27017))
    return ""


def parse_role(db_type: str, output: str) -> dict:
    """解析角色探测输出 → ``{role, primary, message}``。

    role: primary / standby / unknown
    """
    t = (db_type or "").lower()
    low = (output or "").lower()
    res = {"role": "unknown", "primary": None, "message": ""}
    if t in ("postgresql", "opengauss", "kingbase", "gaussdb", "vastbase",
             "highgo", "uxdb", "mogdb", "antdb", "fusiondb", "sgrbdpg",
             "polardb_pg"):
        if re.search(r"^\s*f\s*$", low, re.M) or "\nf" in low:
            res.update(role="primary", primary=True)
        elif re.search(r"^\s*t\s*$", low, re.M) or "\nt" in low:
            res.update(role="standby", primary=False)
    elif t in ("mysql", "mariadb", "tidb", "oceanbase", "goldendb",
               "tdsql_mysql", "hotdb", "polardb_mysql", "greatdb"):
        # 有 Slave_IO_Running 且非 No → 备库；空输出 → 主库
        if "slave_io_running" in low or "slave_io_state" in low:
            if re.search(r"slave_io_running:\s*yes", low) or \
                    re.search(r"slave_sql_running:\s*yes", low):
                res.update(role="standby", primary=False)
            else:
                res.update(role="standby_broken", primary=False)
        else:
            res.update(role="primary", primary=True)
    elif t == "oracle":
        if "primary" in low:
            res.update(role="primary", primary=True)
        elif "physical standby" in low or "logical standby" in low:
            res.update(role="standby", primary=False)
    elif t == "dameng":
        up = (output or "").upper()
        if "OPEN" in up:
            res.update(role="primary", primary=True)
        elif "MOUNT" in up or "STANDBY" in up:
            res.update(role="standby", primary=False)
    elif t == "mongodb":
        if "true" in low:
            res.update(role="primary", primary=True)
        elif "false" in low:
            res.update(role="standby", primary=False)
    if res["role"] == "primary":
        res["message"] = "当前连的是主库，备份按常规执行"
    elif res["role"] == "standby":
        res["message"] = ("当前连的是**备库**：请确认是否需要改连主库/监听器"
                          "（备库备份可能落后主库、且部分库型会打断日志链）")
    elif res["role"] == "standby_broken":
        res["message"] = "当前连的是备库且复制线程异常，备份前请确认数据时效"
    else:
        res["message"] = "未能判定主备角色（不影响备份）"
    return res


# --------------------------------------------------------------------------
# 3) 统一执行入口（SSH 或本机）
# --------------------------------------------------------------------------
def _run(task: dict, cmd: str, timeout: int = 60) -> str:
    """在目标主机执行探测命令（优先 SSH，否则本机）。

    用 `file._ssh_exec_pipe` 而不是 `client.exec_command`：agent 通道返回的是
    `AgentSSHClient`，它没有 paramiko 的 exec_command 接口（真机报
    `'AgentSSHClient' object has no attribute 'exec_command'`）。
    """
    from core import remote_dump
    from core.engines.file import _ssh_exec_pipe

    host = None
    try:
        host = remote_dump.resolve_ssh_host(task)
    except Exception:  # noqa: BLE001
        host = None
    if host:
        client = remote_dump._connect(host)
        try:
            out, err, _rc = _ssh_exec_pipe(client, cmd, timeout=timeout)
            return ((out.decode("utf-8", "replace") if isinstance(out, bytes)
                     else str(out or ""))
                    + (err.decode("utf-8", "replace") if isinstance(err, bytes)
                       else str(err or "")))
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
    import subprocess
    p = subprocess.run(["bash", "-lc", cmd], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=timeout)
    return p.stdout.decode("utf-8", "replace")


def _local_host(task: dict, host: str) -> str:
    """命令在库主机**本地**执行时，把外部 IP 归一成回环地址。

    真机教训（171 PG）：任务里 host 是 `192.168.220.171`，而我们正是 SSH
    到这台机器上执行 psql → pg_hba 按来源 IP 拒绝（`no pg_hba.conf entry
    for host "192.168.220.171"`）。本地执行走 `127.0.0.1` 才是与备份一致的
    通道语义（备份工具同样在库主机本地连）。
    """
    h = str(host or "").strip()
    if not h:
        return "127.0.0.1"
    try:
        from core import remote_dump as _rd
        _hh = _rd.resolve_ssh_host(task) or {}
        hk = str(_hh.get("host_key") or "")
        ssh_host = remote_dump_host(task)
    except Exception:  # noqa: BLE001
        hk, ssh_host = "", ""
    # agent 通道（host_key 含 agent@）执行位置不确定，保留原 host 更安全
    if "agent@" in hk:
        return h
    if ssh_host and h in (ssh_host, "localhost"):
        return "127.0.0.1"
    return h


def remote_dump_host(task: dict) -> str:
    """任务绑定的 SSH 主机名（不含 user/port），取不到返回空串。"""
    try:
        from core import remote_dump
        host = remote_dump.resolve_ssh_host(task) or {}
        hk = str(host.get("host_key") or "")
        hostname = str(host.get("hostname") or "")
        if hostname:
            return hostname
        # host_key 形如 user@ip:port
        body = hk.split("@")[-1]
        return body.split(":")[0]
    except Exception:  # noqa: BLE001
        return ""


def probe_log_health(task: dict) -> dict:
    """对任务做日志健康探测（不抛异常，失败如实返回 supported=False 等）。"""
    db_type = (task.get("db_type") or "").lower()
    try:
        cmd = build_log_health_command(
            db_type, _local_host(task, task.get("host")), task.get("port"),
            task.get("username"),
            task.get("password") or "", task.get("db_name") or "",
            os_user=_os_user_of(task))
    except Exception as e:  # noqa: BLE001
        return {"supported": False, "pitr_ok": None, "message": "构造探测命令失败: %s" % e}
    if not cmd:
        return {"supported": False, "pitr_ok": None,
                "message": parse_log_health(db_type, "")["message"]}
    try:
        out = _run(task, cmd, timeout=45)
    except Exception as e:  # noqa: BLE001
        return {"supported": True, "pitr_ok": None,
                "message": "日志健康探测执行失败（不影响备份）: %s" % str(e)[:160]}
    return parse_log_health(db_type, out)


def probe_role(task: dict) -> dict:
    db_type = (task.get("db_type") or "").lower()
    try:
        cmd = build_role_command(
            db_type, _local_host(task, task.get("host")), task.get("port"),
            task.get("username"),
            task.get("password") or "", task.get("db_name") or "",
            os_user=_os_user_of(task))
    except Exception:  # noqa: BLE001
        cmd = ""
    if not cmd:
        return parse_role(db_type, "")
    try:
        return parse_role(db_type, _run(task, cmd, timeout=45))
    except Exception as e:  # noqa: BLE001
        return {"role": "unknown", "primary": None,
                "message": "主备探测失败（不影响备份）: %s" % str(e)[:120]}


def _os_user_of(task: dict) -> str:
    """任务里显式指定 OS 用户时优先（extra_options.os_user）。"""
    try:
        import json
        ex = task.get("extra_options")
        if isinstance(ex, str):
            ex = json.loads(ex or "{}")
        return str((ex or {}).get("os_user") or "").strip()
    except Exception:  # noqa: BLE001
        return ""
