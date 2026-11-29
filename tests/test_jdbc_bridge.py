# -*- coding: utf-8 -*-
"""JDBC 数据通道（core/sync/plugins/jdbc_bridge）单测。

真机 E2E 已覆盖 MySQL↔PG 双向迁移/同步；这里锁住最容易回归的协议细节：
- DB-API ``%s`` → JDBC ``?`` 的占位符转换（插件 SQL 零改动的前提）；
- 时间戳/金额按列类型规整（否则驱动报类型错或丢精度）；
- 参数绑定到 java.sql.Timestamp / java.math.BigDecimal；
- 通道开关（全局 SYNC_DB_TRANSPORT 与任务级 flink_config.db_transport）。
"""
from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from core.sync.plugins import jdbc_bridge as B


def _cfg(flink=None):
    return SimpleNamespace(flink_config=flink, src_db_type="mysql", tgt_db_type="postgresql")


# ---------------------------------------------------------------- 开关
def test_enabled_defaults_to_jdbc(monkeypatch):
    monkeypatch.setattr(B.config, "SYNC_DB_TRANSPORT", "jdbc", raising=False)
    assert B.enabled(_cfg()) is True


def test_enabled_task_level_override(monkeypatch):
    monkeypatch.setattr(B.config, "SYNC_DB_TRANSPORT", "jdbc", raising=False)
    assert B.enabled(_cfg({"db_transport": "native"})) is False
    monkeypatch.setattr(B.config, "SYNC_DB_TRANSPORT", "native", raising=False)
    assert B.enabled(_cfg({"db_transport": "jdbc"})) is True


# ---------------------------------------------------------------- 占位符
def test_placeholder_conversion():
    assert B._to_jdbc_sql("SELECT * FROM t WHERE id=%s") == "SELECT * FROM t WHERE id=?"


class _RawCursor:
    def __init__(self):
        self.calls = []
        self.description = [("id", 4, None, None, None, None, None)]
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def executemany(self, sql, rows):
        self.calls.append((sql, rows))

    def fetchone(self):
        return (1,)

    def fetchmany(self, size=None):
        return [(1,)]

    def fetchall(self):
        return [(1,)]

    def close(self):
        pass


def test_cursor_converts_placeholders_and_params():
    raw = _RawCursor()
    cur = B.JdbcCursor(raw)
    cur.execute("INSERT INTO t(a,b) VALUES (%s,%s)", (1, "x"))
    sql, params = raw.calls[0]
    assert sql == "INSERT INTO t(a,b) VALUES (?,?)"
    assert params == [1, "x"]

    cur.executemany("INSERT INTO t(a) VALUES (%s)", [(1,), (2,)])
    sql2, rows = raw.calls[1]
    assert sql2 == "INSERT INTO t(a) VALUES (?)" and len(rows) == 2


# ---------------------------------------------------------------- 类型规整
def test_coerce_timestamp_string_to_datetime():
    v = B.coerce_for_column("2026-01-02 03:04:05", "datetime")
    assert isinstance(v, datetime) and v.year == 2026


def test_coerce_date_and_time():
    assert isinstance(B.coerce_for_column("2026-01-02", "date"), date)
    assert isinstance(B.coerce_for_column("03:04:05", "time"), time)


def test_coerce_decimal_keeps_precision():
    v = B.coerce_for_column(123.456, "decimal(10,3)")
    assert isinstance(v, Decimal) and str(v) == "123.456"


def test_coerce_leaves_plain_values_untouched():
    assert B.coerce_for_column("abc", "varchar(10)") == "abc"
    assert B.coerce_for_column(5, "int") == 5
    assert B.coerce_for_column(None, "int") is None


# ---------------------------------------------------------------- Java 绑定
@pytest.fixture(scope="module")
def jvm():
    import core.jdbc as J
    try:
        J._ensure_jvm()
    except Exception as exc:              # noqa: BLE001
        pytest.skip(f"本机无 JVM/驱动，跳过绑定测试: {exc}")
    return J


def test_bind_datetime_to_java_sql_timestamp(jvm):
    import jpype
    bound = B._bind_param(datetime(2026, 1, 2, 3, 4, 5))
    assert isinstance(bound, jpype.JObject)
    assert str(bound.getClass().getName()) == "java.sql.Timestamp"


def test_bind_date_and_decimal(jvm):
    assert str(B._bind_param(date(2026, 1, 2)).getClass().getName()) == "java.sql.Date"
    bd = B._bind_param(Decimal("123.456"))
    assert str(bd.getClass().getName()) == "java.math.BigDecimal"
    assert str(bd) == "123.456"
