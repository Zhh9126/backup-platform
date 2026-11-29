# -*- coding: utf-8 -*-
"""同步 / 迁移的数据通道：统一走 JDBC（平台内置驱动 jar，零客户端安装）。

为什么要有这一层：
1. 现场最大的落地阻力不是功能，而是**目标端装驱动**。原生驱动（pymysql/
   psycopg2/oracledb/dmPython…）要按库型分别装 wheel，信创环境经常装不上；
   平台已随离线包交付 18 个 JDBC 驱动，走 JDBC 才能真正"开箱即用"。
2. 一处实现、全库型复用：新增库型只要在 core/jdbc.py 注册驱动配置即可。

设计要点（与原生驱动保持同一套 SQL 语义）：
- **占位符**：插件里的 SQL 全用 DB-API 的 ``%s``，这里统一转成 JDBC 的 ``?``，
  插件代码零改动；
- **事务**：显式关闭 autoCommit，否则引擎的 rollback（失败整批回滚）形同虚设；
- **游标语义**：透传 description / fetchone / fetchmany / fetchall / rowcount，
  让插件的 read_batch / write_batch 不必区分驱动；
- **可回退**：``SYNC_DB_TRANSPORT=native`` 或任务级 ``flink_config.db_transport``
  可切回原生驱动（binlog CDC 必须原生，见下）。

不支持 JDBC 的场景（如实说明，不假装支持）：
- MySQL/MariaDB **binlog 实时同步**（engine=flink）需要协议级复制流，
  pymysqlreplication 只能走原生连接，这条链路固定用原生驱动。
"""
import logging
from typing import Any, Iterable, List, Optional

import config

logger = logging.getLogger(__name__)

_PLACEHOLDER_REPLACED = ("%s", "?")


def enabled(cfg: Any = None) -> bool:
    """是否使用 JDBC 数据通道（任务级 > 全局配置，默认 jdbc）。"""
    try:
        conf = getattr(cfg, "flink_config", None) or {}
        v = str(conf.get("db_transport") or "").strip().lower()
        if v in ("jdbc", "native"):
            return v == "jdbc"
    except Exception:                      # noqa: BLE001
        pass
    mode = str(getattr(config, "SYNC_DB_TRANSPORT", "jdbc") or "jdbc").strip().lower()
    return mode != "native"


def _side(cfg: Any, side: str) -> dict:
    """从 SyncConfig 取某一端的连接参数。"""
    if side == "src":
        return {
            "db_type": getattr(cfg, "src_db_type", ""),
            "host": getattr(cfg, "src_host", ""),
            "port": getattr(cfg, "src_port", 0),
            "db": getattr(cfg, "src_db_name", "") or getattr(cfg, "src_schema", ""),
            "user": getattr(cfg, "src_username", ""),
            "password": getattr(cfg, "src_password", ""),
        }
    return {
        "db_type": getattr(cfg, "tgt_db_type", ""),
        "host": getattr(cfg, "tgt_host", ""),
        "port": getattr(cfg, "tgt_port", 0),
        "db": getattr(cfg, "tgt_db_name", "") or getattr(cfg, "tgt_schema", ""),
        "user": getattr(cfg, "tgt_username", ""),
        "password": getattr(cfg, "tgt_password", ""),
    }


def _to_jdbc_sql(sql: str) -> str:
    return sql.replace(*_PLACEHOLDER_REPLACED)



def _to_python(value: Any) -> Any:
    """把 jpype 包装的 Java 对象转成 Python 原生类型。

    jaydebeapi 1.2.x 只把字符串转成 str，数值/金额/布尔仍然是 JObject：
    直接写进目标端会被驱动当成非预期类型（PG 报 column is of type integer
    but expression is of type character varying），金额还会有精度风险。
    """
    if value is None:
        return None
    try:
        import jpype
    except Exception:                      # noqa: BLE001
        return value
    if not jpype.isJVMStarted() or not isinstance(value, jpype.JObject):
        return value
    try:
        name = str(value.getClass().getName())
    except Exception:                      # noqa: BLE001
        return value
    try:
        if name in ("java.lang.Integer", "java.lang.Long", "java.lang.Short",
                    "java.lang.Byte", "java.math.BigInteger"):
            return int(value)
        if name == "java.math.BigDecimal":
            from decimal import Decimal
            return Decimal(str(value))
        if name in ("java.lang.Double", "java.lang.Float"):
            return float(value)
        if name in ("java.lang.Boolean",):
            return bool(value)
        if name in ("java.sql.Timestamp", "java.sql.Date", "java.sql.Time"):
            return str(value)
        if name == "[B":                   # byte[]
            return bytes(value)
        return value
    except Exception:                      # noqa: BLE001
        return value


def _rows_to_py(rows):
    return [tuple(_to_python(v) for v in row) for row in rows]


def _bind_param(value: Any) -> Any:
    """把 Python 时间/金额对象转成 java.sql.* / java.math.BigDecimal。

    jaydebeapi 直接 setObject(int, datetime) 会因驱动无此重载而报
    "No matching overloads found"；Decimal 同理（PG 认 BigDecimal）。
    """
    if value is None:
        return None
    try:
        import jpype
        from datetime import date, datetime, time
        from decimal import Decimal as _Dec
        if not jpype.isJVMStarted():
            return value
        if isinstance(value, datetime):
            TS = jpype.JClass("java.sql.Timestamp")
            return TS(int(value.year) - 1900, int(value.month) - 1, int(value.day),
                      int(value.hour), int(value.minute), int(value.second),
                      int(value.microsecond) * 1000)
        if isinstance(value, date):
            D = jpype.JClass("java.sql.Date")
            return D(int(value.year) - 1900, int(value.month) - 1, int(value.day))
        if isinstance(value, time):
            T = jpype.JClass("java.sql.Time")
            return T(int(value.hour), int(value.minute), int(value.second))
        if isinstance(value, _Dec):
            BD = jpype.JClass("java.math.BigDecimal")
            return BD(str(value))
    except Exception:                      # noqa: BLE001 - 转换失败保持原值
        return value
    return value


def _bind_params(params):
    return [_bind_param(v) for v in params]


class JdbcCursor:
    """把 DB-API 风格的游标代理到 jaydebeapi 游标（自动转换占位符）。"""

    def __init__(self, raw):
        self._raw = raw

    # ---- 执行 ----
    def execute(self, sql: str, params: Optional[Iterable] = None):
        sql = _to_jdbc_sql(str(sql))
        if params is None:
            return self._raw.execute(sql)
        return self._raw.execute(sql, _bind_params(params))

    def executemany(self, sql: str, seq):
        sql = _to_jdbc_sql(str(sql))
        rows = [_bind_params(p) for p in seq]
        return self._raw.executemany(sql, rows)

    # ---- 结果 ----
    @property
    def description(self):
        return getattr(self._raw, "description", None)

    @property
    def rowcount(self):
        return getattr(self._raw, "rowcount", -1)

    def fetchone(self):
        row = self._raw.fetchone()
        if row is None:
            return None
        return tuple(_to_python(v) for v in row)

    def fetchmany(self, size: Optional[int] = None):
        rows = self._raw.fetchmany(size) if size is not None else self._raw.fetchmany()
        return _rows_to_py(rows or [])

    def fetchall(self):
        return _rows_to_py(self._raw.fetchall() or [])

    def close(self):
        try:
            self._raw.close()
        except Exception:                  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class JdbcConnection:
    """连接代理：显式关闭 autoCommit（否则 rollback 无效）。"""

    def __init__(self, raw, label: str = ""):
        self._raw = raw
        self.label = label
        try:
            self._raw.jconn.setAutoCommit(False)
        except Exception:                  # noqa: BLE001 - 某些驱动不支持，退化为自动提交
            logger.debug("[jdbc%s] 关闭 autoCommit 失败（该驱动不支持）", label)

    def cursor(self, *args, **kwargs):
        return JdbcCursor(self._raw.cursor())

    def commit(self):
        self._raw.commit()

    def rollback(self):
        try:
            self._raw.rollback()
        except Exception:                  # noqa: BLE001
            pass

    def close(self):
        try:
            self._raw.close()
        except Exception:                  # noqa: BLE001
            pass

    @property
    def raw(self):
        return self._raw


def connect(cfg: Any, side: str, timeout: Optional[int] = None) -> JdbcConnection:
    """按 SyncConfig 的某一端建立 JDBC 连接（异常信息可读）。"""
    import core.jdbc as jdbc

    p = _side(cfg, side)
    db_type = (p["db_type"] or "").lower()
    if not db_type:
        raise ValueError("JDBC 通道缺少库类型（db_type）")
    try:
        raw = jdbc.connect(db_type, p["host"], p["port"], p["db"],
                           p["user"], p["password"], timeout=timeout)
    except Exception as exc:               # noqa: BLE001
        raise RuntimeError(
            "JDBC 连接失败（%s %s:%s/%s）：%s"
            % (db_type, p["host"], p["port"], p["db"], str(exc)[:300])) from exc
    return JdbcConnection(raw, label="-%s" % side)


_TS_PREFIXES = ("TIMESTAMP", "DATETIME", "DATE", "TIME", "SMALLDATETIME",
                "DATETIME2", "TIMESTAMPTZ")
_NUM_PREFIXES = ("DECIMAL", "NUMERIC", "NUMBER", "MONEY")


def coerce_for_column(value: Any, ctype: str) -> Any:
    """按列类型把值规整成驱动可以正确绑定的 Python 类型。

    两个真机踩到的点：
    1. jaydebeapi 把 java.sql.Timestamp ``str()`` 成文本 → 驱动按字符串绑定，
       PG 报 "column \"ts\" is of type timestamp ... but expression is of type
       character varying"；必须解析回 datetime。
    2. DECIMAL/NUMERIC 经 JDBC 读出来是 float（JDouble 是 float 子类），
       金额再落库会有浮点误差；按列类型转回 Decimal 保精度。
    """
    t = (ctype or "").upper()
    if isinstance(value, str) and t.startswith(_TS_PREFIXES):
        raw = value.strip().replace("T", " ")
        if raw:
            from datetime import datetime
            for fmt, ln in (("%Y-%m-%d %H:%M:%S.%f", 26), ("%Y-%m-%d %H:%M:%S", 19),
                            ("%Y-%m-%d", 10), ("%H:%M:%S", 8)):
                try:
                    parsed = datetime.strptime(raw[:ln], fmt)
                except Exception:          # noqa: BLE001
                    continue
                if t.startswith("DATE") and not t.startswith(("DATETIME", "DATEADD")):
                    return parsed.date()
                if t.startswith("TIME") and not t.startswith("TIMESTAMP"):
                    return parsed.time()
                return parsed
        return value
    if isinstance(value, float) and not isinstance(value, bool) and t.startswith(_NUM_PREFIXES):
        from decimal import Decimal
        return Decimal(str(value))
    return value


def is_jdbc_cursor(cur: Any) -> bool:
    """判断游标是否由本模块的 JDBC 代理提供（含原生 jaydebeapi 游标）。"""
    if isinstance(cur, JdbcCursor):
        return True
    return type(cur).__module__.startswith("jaydebeapi")


def connect_raw(db_type: str, host: str, port, db: str, user: str,
                password: str, timeout: int = 8) -> JdbcConnection:
    """按裸连接参数建 JDBC 连接（迁移/校验/对账等非 SyncConfig 场景用）。"""
    import core.jdbc as jdbc

    try:
        raw = jdbc.connect(db_type, host, port, db or "", user or "",
                           password or "", timeout=timeout)
    except Exception as exc:               # noqa: BLE001
        raise RuntimeError(
            "JDBC 连接失败（%s %s:%s/%s）：%s"
            % ((db_type or "").lower(), host, port, db, str(exc)[:300])) from exc
    return JdbcConnection(raw, label="-raw")


def transport_label(cfg: Any = None) -> str:
    """给页面/日志用的通道标识。"""
    return "JDBC" if enabled(cfg) else "原生驱动"
