# -*- coding: utf-8 -*-
"""类型静默降级必须进报告（离线单测，配合 E2E T4：GEOMETRY → TEXT）。"""
from types import SimpleNamespace

from core.sync.plugins.base import ColumnMeta
from core.sync.plugins.mysql import MySQLPlugin, MySQLSinkWriter
from core.sync.plugins.postgresql import PostgreSQLPlugin, PostgreSQLSinkWriter


def _cfg(**kw):
    base = dict(src_db_type="mysql", tgt_db_type="postgresql",
                target_table="t", source_table="t", tgt_schema="public",
                tgt_db_name="db", save_mode="overwrite", field_ide="origin",
                column_mapping=[], type_mapping={})
    base.update(kw)
    return SimpleNamespace(**base)


def test_pg_spatial_type_records_lossy_warning():
    """GEOMETRY 有已知映射（TEXT）但丢空间语义 —— 必须留告警。"""
    w = PostgreSQLSinkWriter(_cfg(), PostgreSQLPlugin())
    w._type_warnings = []
    ddl = w._create_table_sql("t_geo", [
        ColumnMeta(name="id", type="INT", is_primary=True, nullable=False),
        ColumnMeta(name="g", type="GEOMETRY", nullable=True),
    ])
    assert "TEXT" in ddl
    cols = [x["column"] for x in w._type_warnings]
    assert cols == ["g"], w._type_warnings
    assert "空间" in w._type_warnings[0]["reason"]


def test_pg_varchar_without_length_warns():
    w = PostgreSQLSinkWriter(_cfg(), PostgreSQLPlugin())
    w._type_warnings = []
    w._create_table_sql("t", [ColumnMeta(name="c", type="VARCHAR", max_length=None)])
    assert any(x["column"] == "c" and "255" in x["target_type"]
               for x in w._type_warnings), w._type_warnings


def test_mysql_unknown_type_warns_and_falls_back():
    w = MySQLSinkWriter(_cfg(tgt_db_type="mysql"), MySQLPlugin())
    w._type_warnings = []
    ddl = w._create_table_sql("t", [
        ColumnMeta(name="c", type="WEIRD_CUSTOM_TYPE", max_length=None)])
    assert "VARCHAR(255)" in ddl
    cols = [x["column"] for x in w._type_warnings]
    assert "c" in cols, w._type_warnings


def test_known_fidelity_type_no_warning():
    """有损以外的情况不应产生噪音告警（否则报告里全是假警报）。"""
    w = PostgreSQLSinkWriter(_cfg(), PostgreSQLPlugin())
    w._type_warnings = []
    w._create_table_sql("t", [
        ColumnMeta(name="id", type="BIGINT", is_primary=True, nullable=False),
        ColumnMeta(name="name", type="VARCHAR", max_length=64, nullable=False),
        ColumnMeta(name="amt", type="DECIMAL", numeric_precision=12, numeric_scale=3),
    ])
    assert w._type_warnings == [], w._type_warnings
