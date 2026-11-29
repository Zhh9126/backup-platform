# -*- coding: utf-8 -*-
"""原生 Python 驱动直连层（Native Direct Connect）。

通过纯 Python / wheel 分发的 DB-API 驱动直连数据库，**完全不依赖 Java/JVM**，
用于连接测试、拉取库列表与数据对比/同步等直连数据通道：

- mysql / mariadb  → pymysql（纯 Python，无编译依赖）
- postgresql       → psycopg2（官方 wheel）
- kingbase         → psycopg2（KingbaseES 兼容 PG 协议，实测可用）
- oracle           → oracledb 瘦客户端（纯 Python，免装 Instant Client；
                     12c+ 可直连，11g 服务端不支持瘦模式，自动回退 JDBC/报明确提示）
- dameng           → dmPython（随达梦客户端提供，非 PyPI；缺失时给出安装指引）

与 core/jdbc.py 的关系：
- 直连是首选通道（无 Java 依赖，Docker/离线镜像默认即用）；
- jdbc.py 在原生驱动缺失或服务端不支持（如 Oracle 11g 瘦模式）时
  作为可选兜底（需本机 JRE + drivers/ 驱动 jar）。

接口与 core/jdbc.py 对齐：test_connection / list_databases / build_url 语义一致，
调用方（api/jdbc.py、core/data_compare.py）可透明切换。
"""

from __future__ import annotations

import os
import time
from typing import Tuple

# ---------------------------------------------------------------------------
# 驱动注册表（与 core/jdbc.py 的探活/拉库 SQL 保持一致）
# ---------------------------------------------------------------------------

DEFAULT_PORTS = {
    "mysql": 3306,
    "mariadb": 3306,
    "postgresql": 5432,
    "kingbase": 54321,
    "opengauss": 26000,
    "panwei": 12800,
    "oracle": 1521,
    "dameng": 5236,
    # 协议兼容族（2026-11-27 并入直连）：按各家官方默认端口，任务里填了端口以任务为准
    "highgo": 5866,
    "uxdb": 5432,
    "tidb": 4000,
    "oceanbase": 2881,
}

# db_type -> (探活 SQL, 拉库 SQL, 需过滤的系统库, 直连时默认连接的库名)
NATIVE_CONFIG = {
    "mysql": {
        "probe": "SELECT 1",
        "list_sql": "SHOW DATABASES",
        "filter": ("information_schema", "performance_schema", "mysql", "sys"),
        "default_db": None,
    },
    "mariadb": {
        "probe": "SELECT 1",
        "list_sql": "SHOW DATABASES",
        "filter": ("information_schema", "performance_schema", "mysql", "sys"),
        "default_db": None,
    },
    "postgresql": {
        "probe": "SELECT 1",
        "list_sql": "SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY 1",
        "filter": (),
        "default_db": "postgres",
    },
    "kingbase": {
        "probe": "SELECT 1",
        "list_sql": ("SELECT datname FROM sys_database WHERE datistemplate = false ORDER BY 1"),
        "filter": (),
        "default_db": "test",
    },
    "opengauss": {
        "probe": "SELECT 1",
        "list_sql": "SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY 1",
        "filter": (),
        "default_db": "postgres",
    },
    "panwei": {
        "probe": "SELECT 1",
        "list_sql": "SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY 1",
        "filter": (),
        "default_db": "postgres",
    },
    "oracle": {
        "probe": "SELECT 1 FROM DUAL",
        # list_sql 可以是候选序列：逐条尝试，前一条语法不可用则降级下一条。
        # ALL_USERS.ORACLE_MAINTAINED 是 12c 才引入的列，11g/10g 直接报
        # ORA-00904（2026-11-20 133 Oracle 11g 实测：拉库列表整体失败）——
        # 12c+ 用它最准，老版本退回全量 all_users + 平台侧内置 schema 名单过滤。
        "list_sql": (
            "SELECT username FROM all_users WHERE oracle_maintained = 'N' ORDER BY 1",
            "SELECT username FROM all_users ORDER BY 1",
        ),
        "filter": (),          # 实际过滤用 ORACLE_SYSTEM_SCHEMAS（见 list_databases）
        "default_db": None,
    },
    "dameng": {
        # DM7 / 老 build 对无 FROM 的 SELECT 1 兼容性不一：逐条尝试，
        # 任一成功即视为连通；全部失败才保留真实错误。
        "probe": ("SELECT 1", "SELECT 1 FROM DUAL"),
        "list_sql": ("SELECT username FROM all_users ORDER BY 1",),
        # 达梦的 SYSDBA 既是管理员又常被用作业务 schema，不能排除
        "filter": ("SYS", "SYSAUDITOR", "SYSSSO", "SYSDBAOPER", "CTISYS", "CJISYS"),
        "default_db": None,
    },
}

# Oracle 内置 schema（11g/12c/19c 常见）：
# 12c+ 有 ORACLE_MAINTAINED='Y' 可直接排除；11g 没有该列，只能按名单剔除，
# 否则「拉取库列表」会把 SYS/SYSTEM/MDSYS 等几十个内置用户全列出来。
# ⚠ 不要按 C## 前缀一刀切——CDB 根容器下的业务用户也是 C## 开头（如 C##E2E17）。
ORACLE_SYSTEM_SCHEMAS = (
    "SYS", "SYSTEM", "OUTLN", "DIP", "ORACLE_OCM", "DBSNMP", "APPQOSSYS",
    "WMSYS", "EXFSYS", "CTXSYS", "XDB", "ANONYMOUS", "XS$NULL", "ORDSYS",
    "ORDDATA", "ORDPLUGINS", "SI_INFORMTN_SCHEMA", "MDSYS", "OLAPSYS",
    "MDDATA", "SPATIAL_WFS_ADMIN_USR", "SPATIAL_CSW_ADMIN_USR", "SYSMAN",
    "MGMT_VIEW", "FLOWS_FILES", "OJVMSYS", "LBACSYS", "GSMADMIN_INTERNAL",
    "DVSYS", "DVF", "AUDSYS", "GSMCATUSER", "GSMUSER", "GSMROOTUSER",
    "REMOTE_SCHEDULER_AGENT", "SYSBACKUP", "SYSDG", "SYSKM", "SYSRAC",
    "SYS$UMF", "DBSFWUSER", "GGSYS", "TSMSYS", "ODM", "ODM_MTR",
    "WK_TEST", "WKPROXY", "WKSYS", "XDBADMIN", "XDBMETADATA", "XDBPM",
    "XDBWEB", "ORDPLUGINS", "RDSADMIN", "PUBLIC",
)

# Oracle 自带组件 schema 的**前缀**族（数量随版本/选项变化，名单列不完）：
# APEX_030200 / APEX_PUBLIC_USER（11g 自带 APEX）、OWBSYS / OWBSYS_AUDIT（OWB）、
# ORADICT_T（数据字典构建）。业务 schema 极少用这些前缀。
ORACLE_SYSTEM_SCHEMA_PREFIXES = ("APEX_", "OWBSYS", "ORADICT_")


def oracle_system_schema(name: str) -> bool:
    """判断 Oracle schema 是否为内置/组件自带（11g 无 ORACLE_MAINTAINED 时的兜底）。"""
    n = str(name or "").strip().upper()
    if not n:
        return True
    if n in ORACLE_SYSTEM_SCHEMAS:
        return True
    return any(n.startswith(p) for p in ORACLE_SYSTEM_SCHEMA_PREFIXES)

# ---- 协议兼容家族（2026-11-27）----
# 信创库/分布式库大多与四大方言同协议。把它们并入原生直连，才能走
# 「平台侧零安装客户端」通道；此前只认主库型，用户选 highgo/tidb 时
# 数据对比/同步会直接报「暂不支持直连类型」，功能等于没做。
_PG_PROTOCOL = ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb")
_MYSQL_PROTOCOL = ("mysql", "mariadb", "tidb", "oceanbase")

for _t in ("highgo", "uxdb"):
    NATIVE_CONFIG.setdefault(_t, dict(NATIVE_CONFIG["postgresql"]))
for _t in ("tidb", "oceanbase"):
    NATIVE_CONFIG.setdefault(_t, dict(NATIVE_CONFIG["mysql"]))

NATIVE_DB_TYPES = tuple(NATIVE_CONFIG.keys())


class DriverUnavailable(ConnectionError):
    """原生驱动缺失/无法加载（区别于连接失败：调用方可据此走 JDBC 兜底）。

    也用于「通道不适用」：例如 python-oracledb 的 thin 模式不支持 Oracle
    11.2 及更早版本（DPY-3010）。这类错误不是账号/网络问题，必须让调用方
    切到 JDBC / sqlplus 通道，而不是把它当成连接失败报给用户。
    """


# python-oracledb thin 模式的服务端版本上限报错标识
_THIN_BLOCK_TOKENS = ("DPY-3010", "DPY-3019",
                      "not supported by python-oracledb in thin mode")


def thin_version_blocked(msg) -> bool:
    """判断报错是否为「thin 模式不支持该服务端版本」（Oracle 11.x 及更早）。

    与真实连接失败（ORA-01017 密码错、ORA-12514 服务名错等）区分开：
    前者应切换通道，后者的报错才是用户要看的真原因。
    """
    text = str(msg or "")
    low = text.lower()
    return any(tok.lower() in low for tok in _THIN_BLOCK_TOKENS)


def oracle_thin_unsupported_hint() -> str:
    """11g 直连受限时的统一中文提示（各功能 catch 处复用）。"""
    return ("Oracle 11.2 及更早版本不支持 python-oracledb thin 模式（DPY-3010）："
            "该功能需要 Oracle 12.1+ 直连；备份/恢复不受影响（平台经 SSH 调用"
            "数据库自带的 expdp/impdp/rman 执行），「测试连接」会自动改走 "
            "JDBC 通道")


def compat_error(db_type, exc) -> str:
    """把「通道不适用」类异常翻译成可操作提示，其余原样返回。

    供数据对比/克隆/迁移/同步等直连功能复用，避免用户只看到裸 DPY-3010
    而误以为平台不支持该数据库。
    """
    if (db_type or "").lower() == "oracle" and thin_version_blocked(exc):
        return oracle_thin_unsupported_hint()
    msg = str(exc).strip()
    return msg or type(exc).__name__


def _norm_port(db_type, port):
    if port in (None, "", 0):
        return DEFAULT_PORTS.get(db_type, 0)
    return int(port)


# ---------------------------------------------------------------------------
# 驱动就绪状态（自检面板用）
# ---------------------------------------------------------------------------

def driver_status() -> dict:
    """返回各 db_type 原生驱动的可用性（不真正连接）。"""
    result = {}
    for db_type in NATIVE_DB_TYPES:
        available, driver, reason = _probe_driver(db_type)
        result[db_type] = {
            "available": available,
            "driver": driver,
            "reason": reason,
        }
    return result


def _probe_driver(db_type: str) -> Tuple[bool, str, str]:
    """探测某类型原生驱动是否可导入。返回 (available, driver_name, reason)。"""
    try:
        mod = _import_driver(db_type)
        return True, getattr(mod, "__name__", "?"), ""
    except Exception as e:  # ImportError 或达梦动态库缺失等
        return False, "", str(e)


def _import_driver(db_type: str):
    """按 db_type 惰性导入原生驱动模块。"""
    if db_type in _MYSQL_PROTOCOL:
        # MySQL 协议：MySQL/MariaDB/TiDB/OceanBase(MySQL 租户)
        import pymysql
        return pymysql
    if db_type in ("postgresql", "highgo", "uxdb"):
        import psycopg2
        return psycopg2
    if db_type == "kingbase":
        # 金仓协议兼容 PG；优先 ksycopg2，回退 psycopg2
        try:
            import ksycopg2  # type: ignore
            return ksycopg2
        except ImportError:
            import psycopg2
            return psycopg2
    if db_type in ("opengauss", "panwei"):
        # openGauss/磐维协议兼容 PG，psycopg2 直连（部分版本服务端需关闭 SSL 强制）
        import psycopg2
        return psycopg2
    if db_type == "oracle":
        errs = []
        for name in ("oracledb", "cx_Oracle"):
            try:
                return __import__(name)
            except ImportError as e:
                errs.append(str(e))
        raise ImportError("; ".join(errs))
    if db_type == "dameng":
        import dmPython  # type: ignore
        return dmPython
    raise ValueError(f"暂不支持直连类型: {db_type}（支持: {', '.join(NATIVE_DB_TYPES)}）")


# ---------------------------------------------------------------------------
# 连接
# ---------------------------------------------------------------------------

def connect(db_type, host, port, db, user, password, timeout=10):
    """建立原生直连并返回 DB-API connection（调用方负责 close）。

    Raises:
        ConnectionError: 驱动缺失或连接失败（信息含安装指引）。
    """
    db_type = (db_type or "").lower()
    if db_type not in NATIVE_CONFIG:
        raise ValueError(f"暂不支持直连类型: {db_type}（支持: {', '.join(NATIVE_DB_TYPES)}）")
    port = _norm_port(db_type, port)
    last_err = None

    try:
        mod = _import_driver(db_type)
    except Exception as e:
        raise DriverUnavailable(
            f"{db_type} 原生驱动不可用: {_driver_hint(db_type, e)}") from e

    if db_type in _MYSQL_PROTOCOL:
        try:
            return mod.connect(
                host=host, port=port or 3306, user=user or "", password=password or "",
                database=db or None, charset="utf8mb4",
                connect_timeout=timeout, read_timeout=120, write_timeout=120)
        except Exception as e:
            last_err = e

    elif db_type in _PG_PROTOCOL:
        dbname = db or NATIVE_CONFIG[db_type]["default_db"] or "postgres"
        try:
            conn = mod.connect(
                host=host, port=port or 5432, user=user or "", password=password or "",
                dbname=dbname, connect_timeout=timeout)
            conn.autocommit = True
            return conn
        except Exception as e:
            last_err = e

    elif db_type == "oracle":
        service = db or "ORCL"
        dsn = mod.makedsn(host, port or 1521, service_name=service)
        # 跨虚拟机 1521 偶发被网络重置（DPY-6005/12514，实测 129 环境）：
        # 服务器侧实例正常时重试即可恢复 → 自动重试 3 次
        last_exc = None
        for attempt in range(3):
            try:
                return mod.connect(user=user or "", password=password or "",
                                   dsn=dsn)
            except Exception as e:
                last_exc = e
                msg = str(e)
                # 通道不适用 ≠ 连接失败：thin 模式连 11.2 及更早版本会直接报
                # DPY-3010。按 DriverUnavailable 抛出，上层才会自动改用 JDBC
                # 通道；否则这个「不支持」会掩盖 JDBC 的真实报错（历史缺陷：
                # 11g 密码填错时界面显示「不支持 11g」，用户误判平台无能力）。
                if thin_version_blocked(msg):
                    raise DriverUnavailable(
                        "python-oracledb thin 模式不支持 Oracle 11.2 及更早版本"
                        "（DPY-3010），平台将自动改用 JDBC 通道；原始报错："
                        + msg) from e
                if not any(k in msg for k in ("DPY-6005", "DPY-4011",
                                              "12514", "12518", "12170")):
                    break
                time.sleep(2 * (attempt + 1))
        last_err = last_exc

    elif db_type == "dameng":
        # DM7 / 旧版 dmPython 的 connect() 只认位置参数，新版 DM8 才支持
        # server/port/user/password 关键字。签名不符时按旧式签名重试一次，
        # 避免把驱动兼容问题误报成「Invalid username or password」。
        try:
            return mod.connect(
                server=host, port=port or 5236, user=user or "", password=password or "")
        except TypeError:
            try:
                return mod.connect(
                    user or "", password or "", f"{host}:{port or 5236}")
            except Exception as e:
                last_err = e
        except Exception as e:
            last_err = e

    raise ConnectionError(f"{db_type} 直连 {host}:{port}/{db or ''} 失败: {last_err}")


# ---------------------------------------------------------------------------
# 流式读取（导出 / 比对 / 同步取数用）
# ---------------------------------------------------------------------------
# 为什么必须有这一层：直连通道此前只有「整结果 fetchall」的用法，遇到大表
# （百万行 / LOB）会把整个结果集读进平台内存，OOM 与「备份先落盘再搬」是
# 同一类问题。这里统一改成「服务端游标 + fetchmany 分批」，内存占用只与
# batch_size 有关，与结果集大小无关：
#   - PG 族（postgresql/kingbase/opengauss/panwei/highgo/uxdb）→ 命名游标
#     （DECLARE CURSOR，服务端持有结果，客户端按需拉）；
#   - MySQL 族（mysql/mariadb/tidb/oceanbase）→ SSCursor（unbuffered，逐批读网络）；
#   - Oracle / 达梦 → 普通游标 + arraysize 预取（驱动本身即分批传输）。
# 驱动不支持服务端游标时**如实降级**为普通游标（仍按 fetchmany 分批，
# 只是结果已在客户端内存），不伪装成流式。

class StreamQuery:
    """流式结果集：用 ``for rows in sq.batches()`` 分批取行。

    ``rows`` 是 tuple 列表，``columns`` 为列名。实例可直接用作上下文管理器，
    退出时释放游标/连接（PG 会 rollback 释放服务端游标）。
    """

    def __init__(self, conn, cur, columns, batch_size, db_type, server_side,
                 first_batch=None):
        self._conn = conn
        self._cur = cur
        self.columns = list(columns or [])
        self.batch_size = max(1, int(batch_size or 1000))
        self.db_type = db_type
        # 是否真的走了服务端游标（False = 驱动不支持，已降级为客户端游标）
        self.server_side = bool(server_side)
        self.rows_read = 0
        self._closed = False
        # psycopg2 命名游标在首次 fetch 前不解析结果元数据（description 为 None），
        # 所以在 stream_query 里预取了一批用于拿列名——这一批必须原样先吐回去。
        self._first_batch = first_batch or None

    def batches(self):
        """逐批产出 list[tuple]；读完或不产出空批即结束。"""
        if self._first_batch:
            first, self._first_batch = self._first_batch, None
            self.rows_read += len(first)
            yield first
        while not self._closed:
            rows = self._cur.fetchmany(self.batch_size)
            if not rows:
                break
            self.rows_read += len(rows)
            yield rows

    def rows(self):
        """逐行产出 tuple（不需要自己切批时用）。"""
        for batch in self.batches():
            for row in batch:
                yield row

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.db_type in _PG_PROTOCOL:
            # 命名游标把结果挂在事务里，必须 rollback 才会释放服务端资源
            try:
                self._conn.rollback()
            except Exception:
                pass
            try:
                self._cur.close()
            except Exception:
                pass
        else:
            # MySQL 的 SSCursor 未读完时 close() 会把剩余结果读干净（大表直接卡住），
            # 所以非 PG 族不主动 close 游标，只断连接。但驱动析构器（SSCursor.__del__
            # / MySQLResult.__del__）在连接关闭后仍会尝试读完剩余结果，去读已关闭的
            # socket 抛 AttributeError（只刷 "Exception ignored" 噪音，不致命）——
            # 先把结果标记为结束、解绑驱动内部引用，再断连接。
            try:
                res = getattr(self._cur, "_result", None)
                if res is not None:
                    res.unbuffered_active = False
                    res.connection = None
                self._cur._result = None
                self._cur.connection = None
            except Exception:
                pass
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _open_pg_stream_cursor(conn, sql, params, batch_size):
    """PG 族：优先命名游标（服务端游标），失败降级普通游标。"""
    # psycopg2 的命名游标必须在事务内，autocommit=True 时直接报
    # "can't use a named cursor outside of transactions"
    if getattr(conn, "autocommit", False):
        try:
            conn.autocommit = False
        except Exception:
            pass
    cur = None
    try:
        cur = conn.cursor(name="aidbm_stream_%d" % os.getpid())
        try:
            cur.itersize = max(1, int(batch_size or 1000))
        except Exception:
            pass
    except Exception:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        cur = None
    server_side = cur is not None
    if cur is None:
        cur = conn.cursor()
    _exec(cur, sql, params)
    return cur, server_side


def _open_mysql_stream_cursor(conn, sql, params, batch_size):
    """MySQL 族：优先 SSCursor（unbuffered），失败降级普通游标。"""
    cur = None
    try:
        import pymysql  # 本函数只在 MySQL 协议族被调用，驱动已由 connect() 校验
        sscursor = getattr(getattr(pymysql, "cursors", None), "SSCursor", None)
        if sscursor is not None:
            cur = conn.cursor(sscursor)
    except Exception:
        cur = None
    server_side = cur is not None
    if cur is None:
        cur = conn.cursor()
    _exec(cur, sql, params)
    return cur, server_side


def _open_generic_stream_cursor(conn, sql, params, batch_size):
    """Oracle / 达梦：普通游标 + arraysize 预取（驱动按批拉取）。"""
    cur = conn.cursor()
    try:
        cur.arraysize = max(1, int(batch_size or 1000))
    except Exception:
        pass
    if hasattr(cur, "prefetchrows"):
        # oracledb: 默认只预取 2 行，大表会变成「一行一次往返」
        try:
            cur.prefetchrows = max(1, int(batch_size or 1000))
        except Exception:
            pass
    _exec(cur, sql, params)
    return cur, False


def _exec(cur, sql, params):
    if params:
        cur.execute(sql, params)
    else:
        cur.execute(sql)


def stream_query(db_type, host, port, db, user, password, sql,
                 batch_size=1000, params=None, timeout=10):
    """建立直连并执行 SQL，返回可分批迭代的 :class:`StreamQuery`。

    Raises:
        DriverUnavailable: 驱动缺失或通道不适用（调用方应切 JDBC/sqlplus）。
        ConnectionError: 连接失败。
        ValueError: 库型不支持或 SQL 为空。

    ``timeout`` 只作用于建立连接；读取超时由各驱动默认值控制。
    """
    db_type = (db_type or "").lower()
    if db_type not in NATIVE_CONFIG:
        raise ValueError(f"暂不支持直连类型: {db_type}（支持: {', '.join(NATIVE_DB_TYPES)}）")
    if not str(sql or "").strip():
        raise ValueError("流式查询需要非空 SQL")

    conn = connect(db_type, host, port, db, user, password, timeout=timeout)
    cur = None
    try:
        if db_type in _PG_PROTOCOL:
            cur, server_side = _open_pg_stream_cursor(conn, sql, params, batch_size)
        elif db_type in _MYSQL_PROTOCOL:
            cur, server_side = _open_mysql_stream_cursor(conn, sql, params, batch_size)
        else:
            cur, server_side = _open_generic_stream_cursor(conn, sql, params, batch_size)
        columns = [d[0] for d in (getattr(cur, "description", None) or [])]
        first_batch = None
        if not columns:
            # PG 命名游标：description 要等第一次 fetch 才解析。预取一批拿列名，
            # 这一批交给 StreamQuery 先吐出去，不丢数据也不多读。
            try:
                first_batch = cur.fetchmany(max(1, int(batch_size or 1000)))
            except Exception:
                # 无结果集的语句（DDL/UPDATE 等）没有可 fetch 的行
                first_batch = None
            columns = [d[0] for d in (getattr(cur, "description", None) or [])]
        return StreamQuery(conn, cur, columns, batch_size, db_type, server_side,
                           first_batch=first_batch)
    except Exception:
        try:
            if cur is not None:
                cur.close()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
        raise


def _driver_hint(db_type: str, exc: Exception) -> str:
    """驱动缺失/加载失败时的安装指引。"""
    hint = {
        "mysql": "pip install pymysql",
        "mariadb": "pip install pymysql",
        "postgresql": "pip install psycopg2-binary",
        "kingbase": "pip install psycopg2-binary（金仓协议兼容 PG）",
        "oracle": "pip install oracledb（瘦客户端，免装 Instant Client）",
        "dameng": ("dmPython 随达梦客户端 drivers/python 目录提供："
                   "cd <DM_HOME>/drivers/python/dmPython && python setup.py install；"
                   "缺失时也可（装 Java 后）走 JDBC 兜底通道"),
    }.get(db_type, "")
    return f"{exc}。{hint}" if hint else str(exc)


def _probe_sqls(db_type: str) -> tuple:
    """探活 SQL 候选序列：老版本实例可能不支持无 FROM 的 SELECT 1。"""
    raw = NATIVE_CONFIG.get((db_type or "").lower(), {}).get("probe", "SELECT 1")
    if isinstance(raw, str):
        return (raw,)
    return tuple(x for x in raw if x)


# ---------------------------------------------------------------------------
# 连接测试 / 拉库列表（与 core/jdbc.py 接口对齐）
# ---------------------------------------------------------------------------

def test_connection(db_type, host, port, db, user, password, timeout=15):
    """测试原生直连，返回 (ok, message, info)。

    驱动缺失时抛 :class:`DriverUnavailable`（调用方如 jdbc.test_connection
    可据此走 JDBC 兜底）；驱动存在但连接失败时返回 (False, 原因, None)。
    """
    t0 = time.monotonic()
    # 端口预检：TCP 不通时给出明确提示（与 jdbc.test_connection 行为一致）
    try:
        import socket
        with socket.create_connection((host, int(_norm_port(db_type, port))), timeout=4):
            pass
    except Exception as e:
        return False, (
            f"目标 {host}:{port} 端口不可达（{type(e).__name__}）——"
            "请确认数据库实例已启动、监听端口填写正确，且防火墙已放行该端口"), None
    try:
        conn = connect(db_type, host, port, db, user, password, timeout=timeout)
        try:
            cur = conn.cursor()
            row = None
            probe_err = None
            try:
                for sql in _probe_sqls(db_type):
                    try:
                        cur.execute(sql)
                        row = cur.fetchone()
                        probe_err = None
                        break
                    except Exception as e:
                        probe_err = e
                if probe_err is not None:
                    raise probe_err
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
        finally:
            conn.close()
        ms = int((time.monotonic() - t0) * 1000)
        driver_name = getattr(_import_driver(db_type), "__name__", "?")
        info = {
            "db_type": db_type,
            "host": host,
            "port": _norm_port(db_type, port),
            "db": db,
            "user": user,
            "mode": "native",
            "driver": driver_name,
            "latency_ms": ms,
            "probe_result": str(row[0]) if row and row[0] is not None else "",
        }
        return True, f"直连成功（{ms} ms），驱动: {driver_name}", info
    except DriverUnavailable:
        raise
    except Exception as e:
        ms = int((time.monotonic() - t0) * 1000)
        return False, f"直连失败（{ms} ms）: {e}", None


def list_databases(db_type, host, port, db, user, password, timeout=30):
    """通过原生直连拉取数据库/schema 列表。

    list_sql 可以是**候选序列**：逐条尝试，前一条因版本/权限不可用
    （如 Oracle 11g 没有 ALL_USERS.ORACLE_MAINTAINED）时自动降级下一条，
    全部失败才抛出最后一条的真实错误。
    """
    db_type = (db_type or "").lower()
    cfg = NATIVE_CONFIG.get(db_type)
    if not cfg:
        raise ValueError(f"暂不支持直连类型: {db_type}")
    sqls = cfg["list_sql"]
    if isinstance(sqls, str):
        sqls = (sqls,)
    conn = connect(db_type, host, port, db, user, password, timeout=timeout)
    rows, last_exc = None, None
    try:
        for sql in sqls:
            cur = None
            try:
                cur = conn.cursor()
                cur.execute(sql)
                rows = [str(r[0]) for r in cur.fetchall()]
                break
            except Exception as e:      # 上一条 SQL 不适用 → 尝试下一条
                last_exc = e
            finally:
                if cur is not None:
                    try:
                        cur.close()
                    except Exception:
                        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if rows is None:
        raise last_exc
    filters = list(cfg.get("filter") or ())
    if db_type == "oracle":
        # 11g 走的是不带 ORACLE_MAINTAINED 的回退 SQL，必须按名单/前缀剔内置用户
        rows = [r for r in rows if not oracle_system_schema(r)]
    if filters:
        _fs = set(filters)
        rows = [r for r in rows if r not in _fs]
    return rows
