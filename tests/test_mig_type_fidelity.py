# -*- coding: utf-8 -*-
"""迁移类型保真 & 目标表重建（离线单测，配合 2026-11-28 真机 E2E）。

覆盖三个真机暴露过的缺陷：
1. MySQL 目标 overwrite 必须 DROP+CREATE（旧实现只 TRUNCATE，结构不更新）；
2. MySQL AUTO_INCREMENT → PG 必须生成 SERIAL/BIGSERIAL（旧实现只认 nextval）；
3. PG 自增列灌完数据后要 setval 归位（否则应用下次 INSERT 主键冲突）。
"""
from types import SimpleNamespace

from core.sync.plugins.base import ColumnMeta
from core.sync.plugins.mysql import MySQLPlugin, MySQLSinkWriter
from core.sync.plugins.postgresql import PostgreSQLPlugin, PostgreSQLSinkWriter


def _cfg(**kw):
    base = dict(target_table="t", source_table="t", tgt_schema="public",
                tgt_db_name="db", save_mode="overwrite", field_ide="origin",
                column_mapping=[], type_mapping={})
    base.update(kw)
    return SimpleNamespace(**base)


class _FakeCursor:
    def __init__(self, sink, exists=True):
        self.sink = sink
        self._rows = [(1,)] if exists else []

    def execute(self, sql, params=None):
        self.sink.append(str(sql).strip())

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, exists=True):
        self.sql = []
        self._exists = exists

    def cursor(self, *a, **kw):
        return _FakeCursor(self.sql, self._exists)

    def commit(self):
        pass

    def rollback(self):
        pass


# ----------------------------------------------------------------- MySQL 目标
def test_mysql_overwrite_drops_and_recreates_existing_table():
    """目标表已存在时必须重建：DROP + CREATE，而不是只 TRUNCATE。"""
    cols = [ColumnMeta(name="id", type="INT", nullable=False, is_primary=True,
                       auto_increment=True),
            ColumnMeta(name="code", type="VARCHAR", max_length=32, nullable=False,
                       default="X")]
    w = MySQLSinkWriter(_cfg(), MySQLPlugin())
    conn = _FakeConn(exists=True)
    w.prepare_table(conn, cols)
    joined = " | ".join(conn.sql)
    assert "DROP TABLE IF EXISTS" in joined, joined
    assert "CREATE TABLE IF NOT EXISTS" in joined, joined
    assert "TRUNCATE" not in joined, joined
    # 结构必须是新的：包含 code 列与 AUTO_INCREMENT
    assert "`code`" in joined and "AUTO_INCREMENT" in joined, joined


def test_mysql_overwrite_creates_when_missing():
    cols = [ColumnMeta(name="id", type="INT", nullable=False, is_primary=True)]
    w = MySQLSinkWriter(_cfg(), MySQLPlugin())
    conn = _FakeConn(exists=False)
    w.prepare_table(conn, cols)
    joined = " | ".join(conn.sql)
    assert "CREATE TABLE IF NOT EXISTS" in joined
    assert "`id`" in joined


# ----------------------------------------------------------------- PG 目标
def test_pg_auto_increment_becomes_serial():
    """MySQL AUTO_INCREMENT（default=None, auto_increment=True）→ SERIAL。"""
    cols = [ColumnMeta(name="id", type="INT", nullable=False, is_primary=True,
                       auto_increment=True),
            ColumnMeta(name="name", type="VARCHAR", max_length=64, nullable=False)]
    w = PostgreSQLSinkWriter(_cfg(tgt_schema="public"), PostgreSQLPlugin())
    ddl = w._create_table_sql("t_user", cols)
    assert '"id" SERIAL' in ddl, ddl
    assert "DEFAULT" not in ddl.split("PRIMARY KEY")[0].split('"name"')[0], ddl


def test_pg_bigint_auto_increment_becomes_bigserial():
    cols = [ColumnMeta(name="id", type="BIGINT", nullable=False, is_primary=True,
                       auto_increment=True)]
    w = PostgreSQLSinkWriter(_cfg(), PostgreSQLPlugin())
    ddl = w._create_table_sql("t", cols)
    assert '"id" BIGSERIAL' in ddl, ddl


def test_pg_nextval_default_still_serial():
    cols = [ColumnMeta(name="id", type="INTEGER", nullable=False, is_primary=True,
                       default="nextval('s'::regclass)")]
    w = PostgreSQLSinkWriter(_cfg(), PostgreSQLPlugin())
    ddl = w._create_table_sql("t", cols)
    assert '"id" SERIAL' in ddl, ddl
    assert "nextval" not in ddl, ddl       # 不能把源序列名下传


def test_pg_finalize_sets_sequence():
    """finalize_table 必须对自增列执行 setval（MAX+1）。"""
    cols = [ColumnMeta(name="id", type="INT", nullable=False, is_primary=True,
                       auto_increment=True)]
    w = PostgreSQLSinkWriter(_cfg(tgt_schema="public"), PostgreSQLPlugin())
    conn = _FakeConn()
    w.finalize_table(conn, cols)
    joined = " | ".join(conn.sql)
    assert "setval" in joined and "pg_get_serial_sequence" in joined, joined
    assert 'MAX("id")' in joined, joined


def test_defaults_of_sink_writer_finalize_is_noop():
    """基类默认空实现：非 PG 目标不需要序列归位，也不能因此报错。"""
    from core.sync.plugins.base import SinkWriter

    class _W(SinkWriter):
        def connect(self, *a, **kw):
            return None

        def prepare_table(self, conn, columns):
            return None

        def write_batch(self, conn, records, columns):
            return 0

    assert _W(_cfg(), object()).finalize_table(None, []) is None
