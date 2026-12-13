# -*- coding: utf-8 -*-
"""特殊恢复：无备份目录时的底层文件系统扫描恢复（纯 SSH 只读，零安装）。

对标 zBackup 的 scan_fs「裸盘 / 文件系统级找回」，但如实说明差异：

* zBackup 的 scan_fs 是**外部二进制**（`scan_fs_v3/v4.*_linux`），用户提供的
  4 个可执行文件里并不包含它，无法移植其内部实现；
* 本模块只通过 **SSH + paramiko 执行远端系统自带的只读命令**
  （`lsblk` / `blkid` / `find` / `stat` / `ps` / `du`），不在被管服务器安装
  任何工具，不读裸块设备、不做块级数据雕刻；
* 产出「可恢复对象清单 + 恢复单元（实例 / 数据目录）」，再按清单经 SFTP
  逐文件拉回、或按目录 `tar -cf -` 流式打包拉回，交给人工或既有工具装载。

因此本能力覆盖「备份目录丢失但仍能从文件系统 / 数据文件层找回数据」，
不承诺「已覆盖磁盘块的扇区级雕刻恢复」。

------------------------------------------------------------------
2026-12-04 深度优化（真实主机 192.168.220.170 实测驱动）

1. **实例数据目录自动纳入扫描**：旧实现只扫 DEFAULT_ROOTS 里猜的路径。
   170 实测：MySQL（/data/mysql3306、/data/mysql3316）、金仓（/data/kingbase）、
   达梦（/data/dm/DAMENG、/data/dm2/DAMENG）、MongoDB（/var/lib/mongodb）
   五个实例的真实数据目录一个都不在默认清单里 —— 扫描"成功返回 691 个文件"，
   但这四类库一个文件都没扫到。现在先发现实例，再把每个实例的 datadir
   补进扫描根（roots_auto），并按实例聚合出「恢复单元」。

2. **配额不再静默截断**：旧实现给每个根目录 `max_files / 根目录数` 的配额。
   170 实测 /data/kingbase 19129 个文件只取到 500、/data/postgresql 19601 个
   只取到 500，而 `truncated` 只看总量（1959 < 5000）报 False —— 用户会以为
   已扫全。现在按根目录单独统计真实文件总数与字节数，逐根目录上报
   `truncated`，并把「关键文件（数据文件 / 日志 / 控制文件 / 配置）」单独
   配额优先入库，避免普通文件挤掉数据文件。

3. **重叠根目录去重**：根目录互相包含时（UI 默认清单里同时有 `/data` 与
   `/dm/data`）同一文件会被列两次、计数虚高。现在用 `find ! -path` 排除子目录，
   清单与计数都只算一次。

4. **海量小文件的库型（PG / 金仓 上万文件）**：逐文件 SFTP 拉回不现实，
   新增 `pull_tree()`：远端 `tar -cf -` 流式打包整目录，平台落一个 tar，
   保留相对路径 —— 这才是这类库真实可用的找回方式。

5. **拉回断点续传**：旧实现只在"拉成功"后才写 sidecar，首次中断根本没有
   sidecar（meta 为空），续传条件永远不成立。现在传输前先写 in-progress
   sidecar（远端 path/size/mtime），中断后同路径重跑即从已传字节继续。

6. **安全与审计**：dest_dir 必须落在平台备份根目录之下；敏感文件
   （/etc/shadow、SSH 私钥等）不进入拉回范围；扫描与拉回都写操作审计日志。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time

from core import remote_dump

ORACLE_DATA_RE = re.compile(
    r"(?i)(^|/)(spfile[^/]*|control[^/]*|\w+\.dbf|\w+\.arc|"
    r"archivelog/|flash_recovery_area/|fast_recovery_area/)")
ORACLE_SUFFIX_RE = re.compile(r"(?i)\.(dbf|arc|log|ctl|ora)$")

# 扫描根目录默认值：覆盖主流数据库的常见数据目录（按库型分组，缺目录自动跳过）。
# 注意：这只是"猜"的兜底，真正可靠的是扫描前发现的实例数据目录（roots_auto）。
DEFAULT_ROOTS = (
    # Oracle
    "/u01", "/opt/oracle", "/oradata",
    # MySQL / MariaDB
    "/var/lib/mysql", "/data/mysql", "/usr/local/mysql/data",
    # PostgreSQL / 金仓 / openGauss
    "/data/postgresql", "/var/lib/postgresql", "/pgdb/data",
    "/opt/Kingbase", "/kes/data", "/data/gaussdb5",
    # 达梦
    "/dm/data", "/dm8/data",
    # SQL Server
    "/var/opt/mssql",
    # Redis / MongoDB
    "/var/lib/redis", "/var/lib/mongo",
)

# 库型探测顺序：(db_type, 路径/文件名正则)。注意 Oracle 与达梦都用 .dbf，
# 因此带 .dbf 的情况先看路径上下文（见 _db_type 内的专门分支）。
_DB_PATH_RULES = (
    ("dameng", r"(?i)/dameng|/dm/data|/dm8/|/dm/"),
    ("oracle", r"(?i)/oradata|/u01/app/oracle|/opt/oracle|/orcl|"
               r"/flash_recovery_area|/fast_recovery_area"),
    ("mysql", r"(?i)/var/lib/mysql|/data/mysql|/usr/local/mysql/data|/mysql/"),
    ("postgresql", r"(?i)/data/postgresql|/var/lib/postgres|/pgdb/data|/pgsql/data"),
    ("kingbase", r"(?i)/kingbase|/kes/"),
    ("opengauss", r"(?i)/gaussdb|/opengauss"),
    ("mssql", r"(?i)/var/opt/mssql|\.mdf$|\.ndf$|\.ldf$"),
    ("redis", r"(?i)/var/lib/redis|/redis/data|/redis/"),
    ("mongodb", r"(?i)/var/lib/mongo|/data/db/|/mongodb/"),
)

DB_TYPE_LABELS = {
    "oracle": "Oracle", "mysql": "MySQL / MariaDB", "mariadb": "MariaDB",
    "postgresql": "PostgreSQL", "kingbase": "金仓 Kingbase",
    "opengauss": "openGauss / GaussDB", "dameng": "达梦 DM",
    "mssql": "SQL Server", "redis": "Redis", "mongodb": "MongoDB",
    "sqlite": "SQLite", "unknown": "通用文件",
}

# 实例清单的候选数据目录（进程探测不到时按目录兜底）
_CANDIDATE_DIRS = (
    ("mysql", ("/var/lib/mysql", "/data/mysql", "/usr/local/mysql/data")),
    ("postgresql", ("/data/postgresql", "/var/lib/postgresql", "/pgdb/data")),
    ("kingbase", ("/opt/Kingbase/ES/V9/data", "/kes/data", "/data/kingbase")),
    ("dameng", ("/dm/data/DAMENG", "/dm8/data/DAMENG", "/data/dm/DAMENG")),
    ("opengauss", ("/data/gaussdb5/data/db1",)),
    ("mssql", ("/var/opt/mssql/data",)),
    ("redis", ("/var/lib/redis", "/data/redis")),
    ("mongodb", ("/var/lib/mongo", "/var/lib/mongodb", "/data/mongo")),
)

_PS_CMD = (
    "ps -eo args= 2>/dev/null | grep -Ei "
    "'mysqld|mariadbd|postgres|kingbase|gaussdb|dmserver|redis-server|mongod|sqlservr' "
    "| grep -v grep || true")

# 关键文件（数据 / 日志 / 控制 / 配置）：单独配额，避免被普通文件挤掉
KEY_FIND_EXPR = (
    "\\( -name '*.dbf' -o -name '*.ibd' -o -name '*.frm' -o -name '*.myd' "
    "-o -name '*.myi' -o -name 'ibdata*' -o -name 'ib_buffer_pool' "
    "-o -name '*.mdf' -o -name '*.ndf' -o -name '*.ldf' "
    "-o -name '*.wal' -o -name '*.arc' -o -name '*.trn' "
    "-o -name 'mysql-bin.*' -o -name 'mariadb-bin.*' -o -name '*.ib_logfile*' "
    "-o -name '*.aof' -o -name 'dump.rdb' -o -name '*.wt' "
    "-o -name 'PG_VERSION' -o -name 'pg_control' -o -name 'postgresql.conf' "
    "-o -name 'kingbase.conf' -o -name 'dm.ini' -o -name 'dm.ctl' "
    "-o -name 'spfile*' -o -name 'control*.ctl' -o -name 'undo_*' "
    "-o -name '*.dmp' -o -name '*.sql.gz' -o -name '*.tar.gz' \\)")

# 拉回禁区：凭据类文件不进入特殊恢复的拉回范围（避免变成凭据外带通道）
_SENSITIVE_RE = re.compile(
    r"(?i)(^/etc/(shadow|gshadow|sudoers|security/opasswd)"
    r"|^/root/\.ssh/|^/home/[^/]+/\.ssh/"
    r"|/\.ssh/id_[a-z0-9]+$|/id_(rsa|dsa|ecdsa|ed25519)$"
    r"|\.pem$|\.p12$|\.pfx$|/\.git-credentials$"
    r"|^/etc/ssh/ssh_host_[^/]*_key$)")

# 目录打包拉回的禁区：只允许"具体的库数据目录"，不允许顶级系统目录
_TREE_BLOCK_EXACT = frozenset({
    "/", "/proc", "/sys", "/dev", "/boot", "/run", "/etc", "/root",
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/var", "/opt", "/tmp",
})

# 恢复单元的类型提示（告诉用户"这类库要拉什么、怎么装载"）
_UNIT_HINTS = {
    "mysql": "需 ibdata1 + 各库 *.ibd + mysql-bin.* 才能一致恢复；先整目录打包再离线起实例",
    "mariadb": "同 MySQL：ibdata1 + *.ibd + binlog 一起才有意义",
    "postgresql": "整目录打包（含 base / global / pg_wal / PG_VERSION），用 WAL 回放到一致点",
    "kingbase": "整目录打包（含 base / global / sys_wal / PG_VERSION），用 WAL 回放到一致点",
    "opengauss": "整目录打包（含 base / global / pg_wal），用 WAL 回放到一致点",
    "oracle": "数据文件在 oradata 与 FRA 目录；ORACLE_HOME 下多为安装文件，无需拉回",
    "dameng": "需 dm.ctl + 全部 *.DBF + 归档日志，用 dmrman 恢复",
    "mssql": "*.mdf / *.ldf 必须停机后拷贝，或用事务日志前滚",
    "redis": "dump.rdb 或 appendonly 目录直接替换即可",
    "mongodb": "整目录打包（含 WiredTiger 文件与 journal），停机状态下才一致",
    "sqlite": "单文件数据库，拉回即可直接用",
    "unknown": "",
}

MAX_ROOTS = 32
MAX_FILES_CAP = 50000
PULL_MAX_FILES = 500


class ScanFSError(ValueError):
    """扫描 / 拉回失败（SSH 不可达 / 参数非法），消息可直接透出。"""


# ---------------------------------------------------------------- 通用工具

def _q(s: str) -> str:
    """单引号包裹的 shell 字面量。"""
    return "'" + str(s).replace("'", "'\\''") + "'"


def _as_glob(path: str) -> str:
    """把目录路径转成 find -path 用的 glob（转义通配符，末尾加 /*）。"""
    out = []
    for ch in str(path):
        if ch in "\\*?[]":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out).rstrip("/") + "/*"


def _valid_root(r) -> bool:
    """扫描根目录 / 打包目录的安全校验：绝对路径、禁 .. 与 shell 元字符。"""
    if not isinstance(r, str):
        return False
    r = r.strip()
    if not r.startswith("/") or r == "/":
        return False
    if ".." in r:
        return False
    if re.search(r"[;&|`$<>\n\r\"'\\]", r):
        return False
    return True


def _norm_root(r) -> str:
    try:
        p = os.path.normpath(str(r).strip())
    except Exception:
        return ""
    return p.rstrip("/") or "/"


def _under(path: str, root: str) -> bool:
    if not root:
        return False
    root = root.rstrip("/")
    return path == root or path.startswith(root + "/")


def _nested_of(root: str, roots) -> list:
    """返回所有比 root 更深的扫描根（用于 find ! -path 排除，避免重复统计）。"""
    base = root.rstrip("/")
    return [x for x in roots if x != root and x.startswith(base + "/")]


def _dedupe_roots(roots) -> list:
    """去掉重复与"被其他根目录包含"的根目录（保留更靠上层的那个）。"""
    out = []
    for r in roots:
        if any(r == x or r.startswith(x.rstrip("/") + "/") for x in out):
            continue
        out = [x for x in out if not x.startswith(r + "/")]
        out.append(r)
    return out


def _root_of(path: str, roots) -> str:
    best = ""
    for r in roots or ():
        if _under(path, r) and len(r) > len(best):
            best = r
    return best


def _backup_root() -> str:
    try:
        import config
        return os.path.realpath(str(config.get_backup_root()))
    except Exception:
        return os.path.realpath(os.environ.get("BACKUP_ROOT") or "/tmp")


def _resolve_dest(dest_dir: str, host_tag: str = "host") -> str:
    """目标目录必须落在平台备份根目录之下（防止任意目录写入）。"""
    base = _backup_root()
    if dest_dir:
        cand = os.path.realpath(str(dest_dir))
        if cand != base and not cand.startswith(base + os.sep):
            raise ScanFSError(
                "dest_dir 必须位于平台备份根目录 %s 之下（收到 %s）；"
                "请留空使用默认暂存目录" % (base, dest_dir))
        return cand
    return os.path.join(base, "scan_fs_restore",
                        re.sub(r"[^A-Za-z0-9_.-]", "_", host_tag)[:64] or "host")


def _host_tag(task: dict) -> str:
    return str((task or {}).get("host") or
               (task or {}).get("hostname") or "host")


def _audit(msg: str, detail: str = "", level: str = "INFO") -> None:
    """写一条操作审计日志（失败不影响主流程）。"""
    try:
        import core.db as db
        db.add_log(level, "scan_fs", str(msg)[:900], detail=str(detail)[:1500])
    except Exception:
        pass


def _human(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "-"


# ---------------------------------------------------------------- SSH 通道

def _client(task: dict):
    ssh = remote_dump.resolve_ssh_host(dict(task or {}))
    if ssh is None:
        raise ScanFSError("未找到可用的 SSH 主机；请纳管主机或在任务高级选项配置 SSH 凭据")
    try:
        return remote_dump._connect_isolated(ssh)
    except Exception as e:
        raise ScanFSError("SSH 连接失败: %s" % (str(e) or type(e).__name__))


def _exec(cli, cmd: str, timeout: int = 60) -> str:
    try:
        _, out, err = cli.exec_command(cmd, timeout=timeout)
        text = out.read().decode("utf-8", "replace")
        rc = out.channel.recv_exit_status()
        err_text = err.read().decode("utf-8", "replace")
    except Exception as e:
        raise ScanFSError("远端命令执行失败: %s" % (str(e) or type(e).__name__))
    if rc not in (0, 1):  # find/grep 对不存在路径返回 1 属正常
        raise ScanFSError("远端命令 rc=%s: %s" % (rc, err_text.strip()[:300]))
    if rc == 1 and err_text.strip():
        # rc=1 只在"路径不存在 / 无匹配"时才算正常，而这些场景我们都已 2>/dev/null；
        # 还有 stderr 就说明是命令本身写错了（例如引号/括号不配对），不能静默返回空。
        raise ScanFSError("远端命令 rc=1 且报错: %s" % err_text.strip()[:300])
    return text


# ---------------------------------------------------------------- 只读探测

def _volumes(cli) -> list:
    text = _exec(cli, "lsblk -J -o NAME,TYPE,SIZE,FSTYPE,MOUNTPOINT 2>/dev/null || true")
    try:
        data = json.loads(text)
        out = []
        for dev in data.get("blockdevices", []):
            out.append({
                "name": dev.get("name"), "type": dev.get("type"),
                "size": dev.get("size"), "fstype": dev.get("fstype"),
                "mountpoint": dev.get("mountpoint"),
            })
            for child in dev.get("children") or []:
                out.append({
                    "name": child.get("name"), "type": child.get("type"),
                    "size": child.get("size"), "fstype": child.get("fstype"),
                    "mountpoint": child.get("mountpoint"),
                })
        return out
    except Exception:
        # 老系统无 lsblk -J：回退 blkid 纯文本
        return [{"name": line.split(":", 1)[0], "raw": line[:200]}
                for line in _exec(cli, "blkid 2>/dev/null || true").splitlines()
                if ":" in line]


def _db_type(path: str) -> str:
    """按路径 + 文件名特征推断该文件属于哪个数据库（未知返回 unknown）。

    目标不是精确到实例，而是让「特殊恢复」清单能按库型归类、逐库拉回：
    文件名强特征优先（.ibd/.mdf/dump.rdb/PG_VERSION），其次路径上下文。
    """
    low = path.lower()
    name = low.rsplit("/", 1)[-1]

    # ---- 文件名强特征 ----
    if name in ("pg_version", "postmaster.pid", "postgresql.conf", "pg_hba.conf"):
        if "kingbase" in low or "/kes/" in low or name.startswith("sys_"):
            return "kingbase"
        if "gauss" in low:
            return "opengauss"
        return "postgresql"
    if name in ("sys_hba.conf", "sys_ident.conf", "kingbase.conf"):
        return "kingbase"
    if name.startswith(("ibdata", "ib_logfile", "undo_00", "undo_01")):
        return "mysql"
    if name.endswith((".ibd", ".frm", ".myd", ".myi", ".ib_logfile")):
        return "mysql"
    if name.startswith(("mysql-bin.", "relay-bin.", "binlog.", "mariadb-bin.")):
        return "mysql"
    if name.endswith((".mdf", ".ndf", ".ldf")):
        return "mssql"
    if name in ("dump.rdb", "appendonly.aof") or name.endswith(".aof"):
        return "redis"
    if name.endswith(".wt") or name in ("wiredtiger", "wiredtiger.turtle",
                                       "storage.bson", "mongod.lock"):
        return "mongodb"
    if name.startswith("spfile") or (name.startswith("control") and name.endswith(".ctl")):
        return "oracle"
    if name.endswith(".sqlite") or name.endswith(".sqlite3"):
        return "sqlite"
    if name.endswith(".dbf"):
        # Oracle 与达梦都用 .dbf：先看路径上下文，再回落 Oracle（最常见）
        if re.search(r"(?i)/dameng|/dm/data|/dm8/|/dm/", low):
            return "dameng"
        return "oracle"
    if name in ("dm.ctl", "dm.ini", "dmwatcher.ini", "dmmal.ini"):
        return "dameng"

    # ---- 路径上下文 ----
    for db_type, pat in _DB_PATH_RULES:
        if re.search(pat, low):
            return db_type
    if name.endswith(".db"):
        return "sqlite"
    return "unknown"


def _kind(path: str, db_type: str = "") -> str:
    """对象类型：db_data / db_log / db_control / db_config / backup_artifact / file。"""
    low = path.lower()
    name = low.rsplit("/", 1)[-1]
    # 日志类（redo / 归档 / binlog / WAL / AOF）
    if re.search(r"(?i)(binlog|relay-bin|mysql-bin\.|\.wal$|redo|archivelog|"
                 r"/pg_wal/|/sys_wal/|\.arc$|/appendonlydir/|\.aof$|"
                 r"/arch/|\.trn$|/\d{6}\.log$)", low):
        return "db_log"
    if name.endswith(".ctl") or "/control" in low:
        return "db_control"
    if name.endswith((".cnf", ".conf", ".ini", ".ora", ".hba")) or name == "my.cnf":
        return "db_config"
    if name.endswith((".dmp", ".bak", ".sql", ".tar", ".gz", ".zst", ".bz2", ".xz")):
        return "backup_artifact"
    if (name.endswith((".dbf", ".ibd", ".mdf", ".ndf", ".ldf", ".frm", ".myd",
                       ".myi", ".wt", ".rdb", ".sqlite", ".sqlite3", ".dmp"))
            or name in ("pg_version", "ibdata1", "storage.bson")
            or re.search(r"(?i)/(base|global|pg_xact|sys_xact)/", low)):
        return "db_data"
    if db_type and db_type != "unknown":
        return "db_data"
    return "file"


def _conf_value(cli, path: str, key: str) -> str:
    """从配置文件读单值：兼容 ini/cnf（key=）、yaml（key:）、redis.conf（key ）三种写法。"""
    if not re.match(r"^/[\w./+-]+$", path or ""):
        return ""
    try:
        out = _exec(cli, "cat %s 2>/dev/null | head -400" % _q(path), timeout=20)
    except ScanFSError:
        return ""
    m = re.search(r"(?m)^\s*%s\s*[=:\s]\s*(\S+)" % re.escape(key), out)
    return m.group(1).strip("\"'") if m else ""


def _cnf_datadir(cli, cnf: str) -> str:
    return _conf_value(cli, cnf, "datadir")


def _instances(cli) -> tuple:
    """发现本机数据库实例（进程参数 + /etc/oratab + 候选目录，全部只读）。

    2026-12-04：端口不再写死默认值 —— mysqld / dmserver / postgres / kingbase
    的端口优先从进程参数取，其次从各自配置文件取（170 实测两个 mysqld
    都被报成 3306、两个 dmserver 都被报成 5236，据此无法区分实例）。
    """
    found = {}

    def add(db_type: str, name: str, datadir: str, port: str = "", source: str = ""):
        # port 参与去重：同机多实例（如 redis 6379/6389）不能因为进程名相同被合并
        key = (db_type, datadir or name, port)
        if key in found:
            return
        found[key] = {"db_type": db_type,
                      "db_label": DB_TYPE_LABELS.get(db_type, db_type),
                      "name": name, "datadir": datadir, "port": port,
                      "source": source}

    # 1) 运行中进程（最准确：能拿到真实 --datadir/-D/--dbpath）
    try:
        text = _exec(cli, _PS_CMD, timeout=25)
    except ScanFSError:
        text = ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # 跳过 PG / 金仓的子进程（"postgres: checkpointer"、"kingbase: logger"），
        # 它们只是同一实例的后台 worker，重复计入会让清单里出现一堆空目录条目
        if re.match(r"^\S+:", line):
            continue
        exe = os.path.basename(line.split()[0]).lower()
        datadir, port, db_type, name = "", "", "", ""

        def _arg(*flags):
            for f in flags:
                m = re.search(r"(?:^|\s)" + f + r"[= ]+(\S+)", line)
                if m:
                    return m.group(1).strip("'\"")
            return ""

        if "mysqld" in exe or "mariadbd" in exe:
            db_type = "mysql"
            datadir = _arg("--datadir")
            port = _arg("--port")
            name = "mysqld" if "mysqld" in exe else "mariadbd"
            cnf = _arg("--defaults-file") or "/etc/my.cnf"
            # mysqld 常用 --defaults-file 启动（datadir / port 写在 cnf 里）：
            # 不补这一步，清单里 MySQL 实例的数据目录会是空的、端口一律 3306
            if not datadir:
                datadir = _cnf_datadir(cli, cnf)
            if not port:
                port = _conf_value(cli, cnf, "port")
            port = port or "3306"
        elif exe.startswith("postgres"):
            db_type = "postgresql"
            datadir = _arg("-D", "--pgdata")
            port = _arg("-p", "--port")
            name = "postgres"
            if datadir and not port:
                port = _conf_value(cli, os.path.join(datadir, "postgresql.conf"), "port")
            port = port or "5432"
        elif exe.startswith("kingbase"):
            db_type = "kingbase"
            datadir = _arg("-D")
            port = _arg("-p")
            name = "kingbase"
            if datadir and not port:
                port = _conf_value(cli, os.path.join(datadir, "kingbase.conf"), "port")
            port = port or "54321"
        elif "gaussdb" in exe:
            db_type = "opengauss"
            datadir = _arg("-D")
            port = _arg("-p")
            name = "gaussdb"
            if datadir and not port:
                port = _conf_value(cli, os.path.join(datadir, "postgresql.conf"), "port")
            port = port or "26000"
        elif "dmserver" in exe:
            db_type = "dameng"
            # 两种启动形态：`dmserver /data/dm/DAMENG/dm.ini mount` 与
            # `dmserver path=/data/dm2/DAMENG/dm.ini -noconsole`（后者要去掉 path= 前缀）
            m = re.search(r"(\S*/dm\.ini)", line)
            if m:
                ini = m.group(1).split("=")[-1]
                datadir = os.path.dirname(ini)
                # 达梦端口在 dm.ini 的 PORT_NUM（170 上 5236 / 5237 两个实例）
                port = _conf_value(cli, ini, "PORT_NUM")
            port = port or "5236"
            name = "dmserver"
        elif exe.startswith("redis-server"):
            db_type = "redis"
            m = re.search(r"\*?:(\d{2,5})\s", line + " ")
            port = m.group(1) if m else "6379"
            datadir = _arg("--dir")
            name = "redis-server"
            if not datadir:
                datadir = _conf_value(cli, _arg("-c") or "/etc/redis.conf", "dir")
        elif exe.startswith("mongod"):
            db_type = "mongodb"
            datadir = _arg("--dbpath")
            port = _arg("--port") or "27017"
            name = "mongod"
            if not datadir:
                datadir = _conf_value(cli, _arg("--config") or "/etc/mongod.conf", "dbPath")
        elif "sqlservr" in exe:
            db_type = "mssql"
            datadir = "/var/opt/mssql/data"
            port = "1433"
            name = "sqlservr"
        if db_type:
            add(db_type, name, datadir, port, "process")

    # 2) Oracle /etc/oratab（SID + ORACLE_HOME）
    oracle_homes = []
    try:
        oratab = _exec(cli, "cat /etc/oratab 2>/dev/null || true", timeout=15)
    except ScanFSError:
        oratab = ""
    for line in oratab.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        cols = line.split(":")
        if len(cols) >= 2 and cols[1].startswith("/"):
            oracle_homes.append({"sid": cols[0], "home": cols[1]})
            add("oracle", cols[0], cols[1], "1521", "oratab")

    # 3) 候选目录兜底（进程已退出但数据目录还在）
    probes = []
    for db_type, dirs in _CANDIDATE_DIRS:
        for d in dirs:
            probes.append((db_type, d))
    if probes:
        cmd = ("for p in %s; do [ -d \"$p\" ] && echo \"$p\"; done"
               % " ".join(_q(p) for _, p in probes))
        try:
            present = set(x.strip() for x in _exec(cli, cmd, timeout=25).splitlines() if x.strip())
        except ScanFSError:
            present = set()
        for db_type, d in probes:
            if d not in present:
                continue
            same = [x for x in found.values() if x["db_type"] == db_type]
            if not same:
                # 该库型没有任何运行实例：目录即线索（进程已退出的场景）
                add(db_type, "default", d, "", "dir")
            elif any(not x["datadir"] for x in same):
                # 有实例但拿不到数据目录（如 redis 自定义配置/多实例）：用目录补齐，
                # 而不是新增重复条目；同库型的缺目录实例一起补
                for x in same:
                    if not x["datadir"]:
                        x["datadir"] = d
            # 已有带目录的运行实例：跳过，避免同一实例出现两条

    return sorted(found.values(), key=lambda x: (x["db_type"], x["name"])), oracle_homes


def _find_flavor(cli) -> str:
    """远端 find 是否 GNU 实现（busybox / BSD 不支持 -printf）。"""
    try:
        out = _exec(cli, "find --version 2>/dev/null | head -1", timeout=15)
    except ScanFSError:
        return "other"
    return "gnu" if "gnu find" in (out or "").lower() else "other"


def _count_cmd(r: str, roots) -> str:
    """单个根目录的"总数统计"远端命令（抽出来便于用 bash -n 做语法回归）。"""
    excl = " ".join("! -path %s" % _q(_as_glob(s)) for s in _nested_of(r, roots))
    return ("echo \"@@%s@@"
            "$(find %s -xdev -type f %s 2>/dev/null | wc -l) "
            "$(du -sb --apparent-size %s 2>/dev/null | awk '{print $1}')\""
            % (r, _q(r), excl, _q(r)))


def _find_cmd(r: str, roots, quota: int, key_expr: str = "",
              flavor: str = "gnu") -> str:
    """单个根目录的"文件清单"远端命令（同样抽出便于 bash -n 语法回归）。"""
    per = max(100, quota // max(len(roots), 1))
    if flavor == "gnu":
        tail = " -printf '%p\\t%s\\t%T@\\n'"
    else:
        # busybox / BSD：回退 stat -c（GNU coreutils 与 busybox 都支持）
        tail = " -exec stat -c '%n\\t%s\\t%Y' {} +"
    excl = " ".join("! -path %s" % _q(_as_glob(s)) for s in _nested_of(r, roots))
    return ("find " + _q(r) + " -xdev -type f " + key_expr + " " + excl +
            tail + " 2>/dev/null | head -n " + str(per))


def _count_roots(cli, roots, timeout: int = 180) -> dict:
    """逐根目录统计真实文件总数与字节数（用于如实上报"采样了多少 / 共多少"）。

    返回 {root: {total_files, total_bytes, count_failed}}；统计失败置 None，
    绝不拿"采样数"冒充"总数"。
    """
    stats = {}
    if not roots:
        return stats
    cmds = [_count_cmd(r, roots) for r in roots]
    try:
        text = _exec(cli, "; ".join(cmds), timeout=timeout)
    except ScanFSError as e:
        for r in roots:
            stats[r] = {"total_files": None, "total_bytes": None,
                        "count_failed": (str(e) or "统计失败")[:200]}
        return stats
    for line in (text or "").splitlines():
        m = re.match(r"^@@(.*?)@@\s*(\S+)\s*(\S*)$", line)
        if not m:
            continue
        root, n, size = m.group(1), m.group(2), m.group(3)
        try:
            total = int(n)
        except ValueError:
            total = None
        try:
            bytes_total = int(size)
        except (TypeError, ValueError):
            bytes_total = None
        stats[root] = {"total_files": total, "total_bytes": bytes_total,
                       "count_failed": ""}
    for r in roots:
        stats.setdefault(r, {"total_files": None, "total_bytes": None,
                             "count_failed": "未返回统计结果"})
    return stats


def _find_pass(cli, roots, quota: int, timeout: int, key_expr: str = "",
               flavor: str = "gnu") -> list:
    """单个方向的清单扫描：每个根目录独立配额，避免前面的目录吃满总配额。"""
    if not roots or quota <= 0:
        return []
    cmds = [_find_cmd(r, roots, quota, key_expr, flavor) for r in roots]
    text = _exec(cli, "; ".join(cmds), timeout=timeout)
    rows = []
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        try:
            size = int(parts[1])
            mtime = float(parts[2])
        except ValueError:
            continue
        if not parts[0].startswith("/"):
            continue
        rows.append({"path": parts[0], "size": size, "mtime": mtime})
    return rows


def _scan_roots(requested, instances, include_instance_dirs: bool = True) -> tuple:
    """合成实际扫描根目录：请求的根 + 实例真实数据目录（去重、去嵌套）。"""
    roots = _dedupe_roots([_norm_root(r) for r in requested if _valid_root(r)])
    auto, warnings = [], []
    if include_instance_dirs:
        for it in instances or ():
            d = it.get("datadir") or ""
            if not _valid_root(d):
                continue
            nd = _norm_root(d)
            if nd in roots or nd in auto:
                continue
            auto.append(nd)
    if len(roots) + len(auto) > MAX_ROOTS:
        keep = max(0, MAX_ROOTS - len(roots))
        dropped = auto[keep:]
        auto = auto[:keep]
        if dropped:
            warnings.append(
                "实例数据目录超过上限 %d，未纳入：%s%s"
                % (MAX_ROOTS, "、".join(dropped[:5]),
                   " 等 %d 个" % len(dropped) if len(dropped) > 5 else ""))
    return roots + auto, auto, warnings


def _units(instances, per_root: dict, files: list, roots: list) -> list:
    """把「实例 / 数据目录」聚合成恢复单元：这才是用户实际要操作的对象。"""
    units, seen = [], set()
    for it in instances or ():
        dd = _norm_root(it.get("datadir")) if _valid_root(it.get("datadir")) else ""
        st = per_root.get(dd) or {}
        sampled = sum(1 for f in files if dd and _under(f["path"], dd))
        keys = [f["path"] for f in files
                if dd and f.get("key") and _under(f["path"], dd)][:15]
        db_type = it.get("db_type") or ""
        units.append({
            "db_type": db_type,
            "db_label": it.get("db_label") or DB_TYPE_LABELS.get(db_type, db_type),
            "name": it.get("name") or "",
            "datadir": dd,
            "port": it.get("port") or "",
            "source": it.get("source") or "",
            "files_total": st.get("total_files"),
            "bytes_total": st.get("total_bytes"),
            "sampled": sampled,
            "key_files": keys,
            "pullable": bool(dd),
            "hint": _UNIT_HINTS.get(db_type, ""),
        })
        if dd:
            seen.add(dd)
    # 有库文件但没有运行实例的残留目录（进程已退出 / 实例已卸载）
    for r in roots:
        if r in seen:
            continue
        db_files = [f for f in files if _under(f["path"], r) and f["db_type"] != "unknown"]
        if not db_files:
            continue
        st = per_root.get(r) or {}
        db_type = db_files[0]["db_type"]
        units.append({
            "db_type": db_type,
            "db_label": DB_TYPE_LABELS.get(db_type, db_type),
            "name": "",
            "datadir": r,
            "port": "",
            "source": "scan",
            "files_total": st.get("total_files"),
            "bytes_total": st.get("total_bytes"),
            "sampled": sum(1 for f in files if _under(f["path"], r)),
            "key_files": [f["path"] for f in db_files if f.get("key")][:15],
            "pullable": True,
            "hint": _UNIT_HINTS.get(db_type, ""),
        })
        seen.add(r)
    units.sort(key=lambda u: (u.get("db_type") or "", u.get("datadir") or ""))
    return units


def scan_host(task: dict, roots: list = None, max_files: int = 5000,
              timeout: int = 90, include_instance_dirs: bool = True) -> dict:
    """只读扫描远端文件系统，返回可恢复对象清单 + 恢复单元 + 覆盖诚实性指标。"""
    t0 = time.time()
    requested = [str(r).strip() for r in (roots or DEFAULT_ROOTS) if str(r).strip()]
    if not requested:
        raise ScanFSError("roots 不能为空")
    bad = [r for r in requested if not _valid_root(r)]
    if bad:
        raise ScanFSError(
            "扫描根目录必须是安全的绝对路径（禁止 .. 与 shell 元字符）: %s" % bad[0])
    max_files = max(1, min(int(max_files or 5000), MAX_FILES_CAP))
    warnings = []
    cli = _client(task)
    try:
        volumes = _volumes(cli)
        # 实例探测失败不阻断文件清单，但要如实告知（否则"扫不到库"无法归因）
        try:
            instances, oracle_homes = _instances(cli)
        except Exception as e:  # noqa: BLE001
            instances, oracle_homes = [], []
            warnings.append("实例探测失败（仅按目录扫描）：%s"
                            % (str(e) or type(e).__name__))
        roots_used, roots_auto, root_warnings = _scan_roots(
            requested, instances, include_instance_dirs)
        warnings.extend(root_warnings)

        flavor = _find_flavor(cli)
        if flavor != "gnu":
            warnings.append("远端 find 非 GNU 实现（busybox / BSD）：已回退 stat 列举，"
                            "文件总数统计可能不可用，请以恢复单元为准")
        # 1) 逐根目录真实总量（诚实上报"采样 / 总量"）
        per_root = _count_roots(cli, roots_used)
        # 2) 关键文件优先（独立配额），3) 普通文件补齐
        key_rows = _find_pass(cli, roots_used, max(400, max_files // 2 + 200),
                              timeout, KEY_FIND_EXPR, flavor)
        gen_rows = _find_pass(cli, roots_used, max_files, timeout, "", flavor)
        key_paths = set(r["path"] for r in key_rows)
        merged, seen = [], set()
        for row in key_rows + gen_rows:
            p = row["path"]
            if p in seen:
                continue
            seen.add(p)
            dbt = _db_type(p)
            row.update({"db_type": dbt,
                        "db_label": DB_TYPE_LABELS.get(dbt, dbt),
                        "kind": _kind(p, dbt),
                        "key": p in key_paths,
                        "root": _root_of(p, roots_used)})
            merged.append(row)
        files = merged[:max_files]

        # 覆盖情况：按根目录对比"真实总量"与"本次采样"
        per_root_list = []
        sampled_by_root = {}
        for f in files:
            sampled_by_root[f["root"]] = sampled_by_root.get(f["root"], 0) + 1
        truncated_roots = []
        for r in roots_used:
            st = per_root.get(r) or {}
            total = st.get("total_files")
            got = sampled_by_root.get(r, 0)
            truncated = (total is not None and got < total) or (total is None and got > 0)
            if truncated and total:
                truncated_roots.append(r)
            per_root_list.append({
                "root": r,
                "auto": r in roots_auto,
                "total_files": total,
                "total_bytes": st.get("total_bytes"),
                "sampled": got,
                "truncated": bool(truncated),
                "count_failed": st.get("count_failed") or "",
            })
        for item in per_root_list:
            if item["count_failed"]:
                warnings.append("根目录 %s 的文件总数统计失败（%s），无法判断是否被截断"
                                % (item["root"], item["count_failed"]))
        if truncated_roots:
            warnings.append(
                "以下根目录因单次配额被截断（采样数 < 总量），清单不完整，"
                "请对该目录用「目录整体拉回」或单独提高最大文件数后重扫：%s"
                % "、".join(truncated_roots[:6]))

        by_type = {}
        for f in files:
            if f["db_type"] != "unknown":
                by_type[f["db_type"]] = by_type.get(f["db_type"], 0) + 1
        units = _units(instances, per_root, files, roots_used)
        instances_types = sorted({i["db_type"] for i in instances})
        missing_types = [t for t in instances_types if t not in by_type]
        if missing_types:
            warnings.append(
                "实例探测到 %s 但本次文件清单里没有其数据文件（多为配额被截断或"
                "数据目录为空），请用恢复单元按目录整体拉回"
                % "、".join(DB_TYPE_LABELS.get(t, t) for t in missing_types))
        return {
            "ok": True,
            "host": str((task or {}).get("host") or ""),
            "roots": roots_used,
            "roots_requested": [_norm_root(r) for r in requested],
            "roots_auto": roots_auto,
            "volumes": volumes,
            "files": files,
            "file_count": len(files),
            "instances": instances,
            "instance_count": len(instances),
            "units": units,
            "per_root": per_root_list,
            "db_types": by_type,
            "db_types_declared": instances_types,
            "candidates": [f for f in files if f["db_type"] != "unknown"][:500],
            "oracle_homes": oracle_homes,
            "oracle_candidates": [f for f in files if f["db_type"] == "oracle"][:200],
            "truncated": bool(truncated_roots) or len(files) >= max_files,
            "truncated_roots": truncated_roots,
            "max_files": max_files,
            "warnings": warnings,
            "scan_seconds": round(time.time() - t0, 2),
            "find_flavor": flavor,
            "method": ("SSH 只读 ps / oratab / 目录探测发现实例 → 以其真实数据目录"
                       " + 默认目录为扫描根 → find -xdev 只读列举；零安装、不读裸块、"
                       "不做扇区雕刻"),
        }
    finally:
        try:
            cli.close()
        except Exception:
            pass


def scan_instances(task: dict) -> dict:
    """只做实例发现（不扫文件），供页面「实例清单」按钮快速查询。

    覆盖 Oracle / MySQL / PostgreSQL / 金仓 / openGauss / 达梦 / SQL Server /
    Redis / MongoDB：先读运行中进程的真实数据目录与端口参数，再以常见目录兜底。
    """
    cli = _client(task)
    try:
        instances, oracle_homes = _instances(cli)
        return {
            "ok": True,
            "host": str((task or {}).get("host") or ""),
            "instances": instances,
            "instance_count": len(instances),
            "db_types": sorted({i["db_type"] for i in instances}),
            "oracle_homes": oracle_homes,
            "method": "SSH 只读 ps / 配置文件取端口 / /etc/oratab / 目录探测；零安装、零写入",
        }
    finally:
        try:
            cli.close()
        except Exception:
            pass


# ---------------------------------------------------------------- 拉回

def _check_sources(paths) -> list:
    """源路径结构校验：必须全部是绝对路径、不含 ..（不静默丢弃）。"""
    out = []
    for p in paths or ():
        s = str(p)
        if not s.startswith("/"):
            raise ScanFSError("paths 必须全部是绝对路径（收到 %s）" % s)
        if ".." in s.split("/") or "/./" in s:
            raise ScanFSError("paths 不允许包含 .. 路径段（收到 %s）" % s)
        out.append(s)
    return out


def pull_objects(task: dict, paths: list, dest_dir: str = "",
                 max_bytes: int = 2 * 1024 ** 3,
                 resume: bool = True, stable_root: bool = True,
                 operator: str = "") -> dict:
    """按扫描清单经 SFTP 拉回平台暂存目录，逐文件 sha256 + 断点续传。

    * 超过 ``PULL_MAX_FILES`` 直接报错（不静默截断）；
    * 断点续传：固定目标路径 ``scan_fs_restore/<host>/<hash>__<name>.part``，
      **传输前先写 in-progress sidecar**（远端 size/mtime），中断后同路径
      重跑从已传字节继续（旧实现只在成功后写 sidecar，首断永远续不上）；
    * ``ok`` 反映真实结果（全部失败 = False），不恒 True；
    * 敏感文件（/etc/shadow、SSH 私钥等）进入 failures 并说明原因；
    * ``dest_dir`` 必须位于平台备份根目录之下。
    """
    import hashlib as _hashlib
    import json as _json

    paths = _check_sources(paths)
    if not paths:
        raise ScanFSError("paths 不能为空且必须是绝对路径")
    if len(paths) > PULL_MAX_FILES:
        raise ScanFSError(
            "本次选择 %d 个文件，超过单次上限 %d——请分批拉回，"
            "或改用「目录整体拉回」" % (len(paths), PULL_MAX_FILES))

    if stable_root:
        root = _resolve_dest(dest_dir, _host_tag(task))
    else:
        base = _backup_root()
        root = _resolve_dest(dest_dir, "") if dest_dir else os.path.join(
            base, "scan_fs_restore")
    os.makedirs(root, exist_ok=True)
    free = 0
    try:
        free = shutil.disk_usage(root).free
    except Exception:
        free = 0

    cli = _client(task)
    pulled, failures, total, resumed_count, cached_count = [], [], 0, 0, 0
    sftp = None
    try:
        sftp = cli.open_sftp()
        for src in paths:
            if _SENSITIVE_RE.search(src):
                failures.append({
                    "path": src,
                    "error": "敏感文件（凭据 / 私钥）不在特殊恢复的拉回范围内"})
                continue
            base_name = os.path.basename(src.rstrip("/")) or "object"
            digest_name = _hashlib.sha256(src.encode("utf-8")).hexdigest()[:16]
            stem = "%s__%s" % (digest_name, base_name)
            final = os.path.join(root, stem)
            part = final + ".part"
            meta_path = final + ".meta.json"
            try:
                st = sftp.stat(src)
                size_remote = st.st_size or 0
                if total + size_remote > max_bytes:
                    failures.append({
                        "path": src,
                        "error": "超过本次拉取字节上限 %d（本文件 %d B），"
                                 "请调大 max_bytes 或分批" % (max_bytes, size_remote)})
                    continue
                if free and size_remote and size_remote > free - total:
                    failures.append({
                        "path": src,
                        "error": "平台暂存空间不足：本文件 %d B，剩余 %d B"
                                 % (size_remote, max(0, free - total))})
                    continue
                meta = {}
                if os.path.isfile(meta_path):
                    try:
                        with open(meta_path, "r", encoding="utf-8") as mf:
                            meta = _json.load(mf)
                    except Exception:
                        meta = {}
                same_remote = (meta.get("remote") == src
                               and meta.get("size") == size_remote
                               and abs((meta.get("mtime") or 0) - (st.st_mtime or 0)) < 2)
                # 源未变且已完整落盘 → 直接复用（sha256 在 sidecar 里）
                if same_remote and meta.get("sha256") and os.path.isfile(final):
                    size = os.path.getsize(final)
                    total += size
                    cached_count += 1
                    pulled.append({"source": src, "local": final, "size": size,
                                   "sha256": meta["sha256"], "cached": True})
                    continue
                offset = 0
                if resume and same_remote and os.path.isfile(part):
                    offset = min(os.path.getsize(part), size_remote)
                    resumed_count += 1
                elif os.path.isfile(part):
                    # 远端文件变了 / 没有可信 sidecar：旧 .part 不能再用
                    try:
                        os.remove(part)
                    except OSError:
                        pass
                # **传输前**写 in-progress sidecar —— 首次中断也能续传
                try:
                    with open(meta_path, "w", encoding="utf-8") as mf:
                        _json.dump({"remote": src, "size": size_remote,
                                    "mtime": st.st_mtime or 0, "sha256": None,
                                    "state": "transferring",
                                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                                   mf, ensure_ascii=False)
                except Exception:
                    pass

                mode = "ab" if offset else "wb"
                with open(part, mode) as fo:
                    with sftp.open(src, "rb") as fi:
                        if offset:
                            fi.seek(offset)
                        while True:
                            chunk = fi.read(1024 * 1024)
                            if not chunk:
                                break
                            fo.write(chunk)
                os.replace(part, final)
                size = os.path.getsize(final)
                if size != size_remote:
                    failures.append({
                        "path": src,
                        "error": "拉回大小不符: 本地 %d B / 远端 %d B" % (size, size_remote)})
                    continue
                h = _hashlib.sha256()
                with open(final, "rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                total += size
                sha = h.hexdigest()
                with open(meta_path, "w", encoding="utf-8") as mf:
                    _json.dump({"remote": src, "size": size,
                                "mtime": st.st_mtime or 0, "sha256": sha,
                                "state": "done",
                                "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S")},
                               mf, ensure_ascii=False)
                pulled.append({"source": src, "local": final, "size": size,
                               "sha256": sha, "cached": False,
                               "resumed_from": offset if offset else None})
            except Exception as e:
                failures.append({"path": src,
                                 "error": (str(e) or type(e).__name__)[:200]})
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass
        try:
            cli.close()
        except Exception:
            pass
    result = {
        "ok": bool(pulled) and not failures,
        "dest": root, "pulled": pulled,
        "pulled_count": len(pulled), "failed_count": len(failures),
        "resumed_count": resumed_count, "cached_count": cached_count,
        "bytes": total, "failures": failures,
    }
    _audit("特殊恢复拉回文件：%s 成功 %d 个 / 失败 %d 个 / 共 %s"
           % (_host_tag(task), len(pulled), len(failures), _human(total)),
           detail=json.dumps({"operator": operator, "dest": root,
                              "sources": paths[:50], "failures": failures[:20]},
                             ensure_ascii=False))
    return result


def _remote_du(cli, path: str, timeout: int = 300):
    """远端目录字节数（du -sb，失败返回 None）。"""
    try:
        out = _exec(cli, "du -sb --apparent-size %s 2>/dev/null | awk '{print $1}'"
                    % _q(path), timeout=timeout)
    except ScanFSError:
        return None
    m = re.match(r"^(\d+)$", (out or "").strip())
    return int(m.group(1)) if m else None


def _tar_members(path: str) -> int:
    """本地 tar 完整性检查：能完整遍历成员即结构可用，返回成员数。"""
    import tarfile
    try:
        with tarfile.open(path, "r:") as tf:
            n = 0
            for _ in tf:
                n += 1
            return n
    except Exception:
        return -1


def pull_tree(task: dict, dirs: list, dest_dir: str = "",
              max_bytes: int = 20 * 1024 ** 3, timeout: int = 7200,
              idle_timeout: int = 600, operator: str = "") -> dict:
    """按目录整体打包拉回（远端 ``tar -cf -`` 流式落盘，保留相对路径）。

    为什么需要它：PG / 金仓的数据目录有上万个文件（170 实测 19601 / 19129），
    逐文件 SFTP 拉回既慢又必然被单次 500 个上限卡住；这类库的真实找回方式是
    「整个数据目录打一个 tar 拉回」，再在别处解开用 WAL 回放。
    """
    import hashlib as _hashlib

    dirs = [str(d).strip() for d in (dirs or []) if str(d).strip()]
    if not dirs:
        raise ScanFSError("dirs 不能为空")
    norm = []
    for d in dirs:
        if not _valid_root(d):
            raise ScanFSError("打包目录必须是安全的绝对路径（禁止 .. 与 shell 元字符）: %s" % d)
        nd = _norm_root(d)
        if nd in _TREE_BLOCK_EXACT or nd.count("/") < 2:
            raise ScanFSError(
                "请指定具体的数据库数据目录（至少两级，如 /data/postgresql），"
                "不允许打包 %s 这类顶级目录" % nd)
        norm.append(nd)

    root = _resolve_dest(dest_dir, _host_tag(task))
    trees_dir = os.path.join(root, "trees")
    os.makedirs(trees_dir, exist_ok=True)
    try:
        from core.engines.file import _ssh_exec_pipe_to_file
    except Exception as e:  # noqa: BLE001
        raise ScanFSError("流式拉取通道不可用: %s" % (str(e) or type(e).__name__))

    cli = _client(task)
    trees, failures = [], []
    try:
        for nd in norm:
            parent, base_name = os.path.split(nd)
            if not base_name:
                failures.append({"dir": nd, "error": "无法解析目录名"})
                continue
            size = _remote_du(cli, nd)
            if size is not None and size > max_bytes:
                failures.append({
                    "dir": nd,
                    "error": "目录 %s 超过单次打包上限 %d B，请改用子目录分批"
                             % (_human(size), max_bytes)})
                continue
            try:
                free = shutil.disk_usage(trees_dir).free
            except Exception:
                free = 0
            if size and free and size > free:
                failures.append({
                    "dir": nd,
                    "error": "平台暂存空间不足：需要 %s，剩余 %s"
                             % (_human(size), _human(free))})
                continue
            tag = re.sub(r"[^A-Za-z0-9_.-]", "_", base_name)[:40] or "tree"
            dgst = _hashlib.sha256(nd.encode("utf-8")).hexdigest()[:10]
            stamp = time.strftime("%Y%m%d_%H%M%S")
            final = os.path.join(trees_dir, "%s__%s__%s.tar" % (tag, dgst, stamp))
            part = final + ".part"
            cmd = "tar -cf - -C %s %s" % (_q(parent), _q(base_name))
            try:
                r = _ssh_exec_pipe_to_file(cli, cmd, part, timeout=timeout,
                                           idle_timeout=idle_timeout, resume=False,
                                           label="特殊恢复目录打包")
            except Exception as e:  # noqa: BLE001
                failures.append({"dir": nd,
                                 "error": "流式打包失败: %s"
                                          % (str(e) or type(e).__name__)[:200]})
                continue
            rc = r.get("rc")
            if rc not in (0, 1):
                failures.append({
                    "dir": nd,
                    "error": "远端 tar rc=%s: %s" % (rc, (r.get("err") or "")[:200])})
                continue
            local_size = os.path.getsize(part) if os.path.isfile(part) else 0
            if not local_size:
                failures.append({"dir": nd, "error": "打包产物为空（远端 tar 无输出）"})
                continue
            members = _tar_members(part)
            if members < 0:
                failures.append({"dir": nd,
                                 "error": "打包产物不是完整 tar（结构校验失败），已丢弃"})
                try:
                    os.remove(part)
                except OSError:
                    pass
                continue
            os.replace(part, final)
            sha = ""
            if local_size <= 8 * 1024 ** 3:
                h = _hashlib.sha256()
                with open(final, "rb") as f:
                    for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                        h.update(chunk)
                sha = h.hexdigest()
            trees.append({"dir": nd, "local": final, "bytes": local_size,
                          "remote_bytes": size, "members": members,
                          "sha256": sha,
                          "note": "" if sha else "超过 8GB 未计算 sha256"})
    finally:
        try:
            cli.close()
        except Exception:
            pass
    result = {"ok": bool(trees) and not failures, "dest": trees_dir,
              "trees": trees, "tree_count": len(trees),
              "failed_count": len(failures), "failures": failures}
    _audit("特殊恢复目录打包：%s 成功 %d 个 / 失败 %d 个"
           % (_host_tag(task), len(trees), len(failures)),
           detail=json.dumps({"operator": operator, "dirs": norm,
                              "trees": [{"dir": t["dir"], "local": t["local"],
                                         "bytes": t["bytes"]} for t in trees],
                              "failures": failures[:20]}, ensure_ascii=False))
    return result
