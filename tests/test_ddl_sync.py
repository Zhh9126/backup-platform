# -*- coding: utf-8 -*-
"""源端 DDL 捕获与目标端跟随（core/sync/ddl_sync）离线单测。

配合真机 E2E：MySQL→PG 实时同步中 ALTER ADD COLUMN，目标端出现新列且
后续行事件带新列值（/root/e2e/e2e_migsync_v2_1128.py T3）。
"""
from types import SimpleNamespace

from core.sync import ddl_sync
from core.sync.plugins.base import ColumnMeta
from core.sync.plugins.postgresql import PostgreSQLPlugin, PostgreSQLSinkWriter


def _cfg(src="mysql", tgt="postgresql", flink=None, tables=None):
    return SimpleNamespace(src_db_type=src, tgt_db_type=tgt,
                           flink_config=flink or {},
                           target_table="t1", source_table="t1",
                           source_tables_list=tables or ["t1"],
                           tgt_schema="public", field_ide="origin",
                           column_mapping=[], type_mapping={},
                           tgt_db_name="db", save_mode="upsert")


class _Cur:
    def __init__(self, sink):
        self.sink = sink

    def execute(self, sql, params=None):
        self.sink.append((str(sql).strip(), params))

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self):
        self.sql = []
        self.committed = 0

    def cursor(self, *a, **kw):
        return _Cur(self.sql)

    def commit(self):
        self.committed += 1

    def rollback(self):
        pass


def _pg_writer():
    return PostgreSQLSinkWriter(_cfg(), PostgreSQLPlugin())


# ---------------------------------------------------------------- 解析
def test_parse_add_drop_modify_rename():
    d = ddl_sync.parse_ddl("ALTER TABLE `db1`.`t1` ADD COLUMN `c2` INT NULL")
    assert d["kind"] == "add_column" and d["table"] == "t1" and d["column"] == "c2"

    d = ddl_sync.parse_ddl("ALTER TABLE t1 DROP COLUMN c3")
    assert d["kind"] == "drop_column" and d["column"] == "c3"

    d = ddl_sync.parse_ddl("ALTER TABLE t1 MODIFY COLUMN c1 BIGINT")
    assert d["kind"] == "modify_column"

    d = ddl_sync.parse_ddl("RENAME TABLE `a` TO `b`")
    assert d["kind"] == "rename_table" and d["table"] == "a" and d["to"] == "b"


def test_parse_destructive_and_ignored():
    assert ddl_sync.parse_ddl("DROP TABLE t1")["kind"] == "drop_table"
    assert ddl_sync.parse_ddl("TRUNCATE TABLE t1")["kind"] == "truncate_table"
    # 索引不是列：必须归为 alter_other（跨库型不自动执行）
    assert ddl_sync.parse_ddl("ALTER TABLE t1 ADD INDEX ix (c1)")["kind"] == "alter_other"
    # 非 DDL 一律忽略
    assert ddl_sync.parse_ddl("BEGIN") is None
    assert ddl_sync.parse_ddl("INSERT INTO t VALUES (1)") is None
    assert ddl_sync.parse_ddl("") is None


# ---------------------------------------------------------------- 执行
def test_same_family_passthrough():
    cfg = _cfg(src="mysql", tgt="mysql")
    conn = _Conn()
    res = ddl_sync.apply_ddl(cfg, {"kind": "modify_column", "table": "t1",
                                   "sql": "ALTER TABLE t1 MODIFY c1 BIGINT"}, None, conn)
    assert res["applied"] is True
    assert conn.sql and "MODIFY c1 BIGINT" in conn.sql[0][0]


def test_destructive_blocked_by_default():
    cfg = _cfg()
    conn = _Conn()
    res = ddl_sync.apply_ddl(cfg, {"kind": "truncate_table", "table": "t1",
                                   "sql": "TRUNCATE TABLE t1"}, _pg_writer(), conn)
    assert res["applied"] is False
    assert "ddl_allow_destructive" in res["message"]
    assert not conn.sql


def test_cross_family_add_column_uses_target_type(monkeypatch):
    cfg = _cfg()
    writer = _pg_writer()
    conn = _Conn()

    class _Reader:
        def connect(self):
            return object()

        def list_columns(self, table):
            return [ColumnMeta(name="a", type="INT"),
                    ColumnMeta(name="c_new", type="VARCHAR", max_length=16)]

        def close(self, cursor=None, conn=None):
            pass

    monkeypatch.setattr("core.sync.registry.create_reader", lambda *a, **kw: _Reader())
    res = ddl_sync.apply_ddl(cfg, {"kind": "add_column", "table": "t1",
                                   "column": "c_new", "sql": "ALTER TABLE t1 ADD COLUMN c_new VARCHAR(16)"},
                             writer, conn)
    assert res["applied"] is True, res
    sql = conn.sql[0][0]
    assert "ALTER TABLE" in sql and "ADD COLUMN" in sql
    assert "VARCHAR(16)" in sql


def test_cross_family_modify_column_not_applied():
    cfg = _cfg()
    conn = _Conn()
    res = ddl_sync.apply_ddl(cfg, {"kind": "modify_column", "table": "t1",
                                   "sql": "ALTER TABLE t1 MODIFY c1 BIGINT"},
                             _pg_writer(), conn)
    assert res["applied"] is False
    assert "人工评估" in res["message"]
