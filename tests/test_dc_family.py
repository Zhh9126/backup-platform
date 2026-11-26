# -*- coding: utf-8 -*-
"""数据对比「协议家族」覆盖回归（2026-11-27）。

修复前：data_compare 与 native_conn 只认 mysql/mariadb、postgresql/kingbase、
oracle/dameng，信创与分布式库（openGauss/磐维/瀚高/优炫、TiDB/OceanBase）
以及 SQL Server 直接报「暂不支持」，功能页面能选却做不了——属"有功能没作用"。

本测试锁住：
1. 四大方言家族的常量覆盖
2. 各家生成正确的引用/抽样/分页 SQL（SQL Server 不能用 LIMIT）
3. 原生直连支持全部家族成员（零安装客户端）
4. 前端下拉能选到全部库型（否则后端支持也没用）
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import data_compare as dc


def test_family_membership():
    for t in ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb"):
        assert t in dc._PG_FAMILY
    for t in ("mysql", "mariadb", "tidb", "oceanbase"):
        assert t in dc._MYSQL_FAMILY
    for t in ("oracle", "dameng"):
        assert t in dc._ORACLE_FAMILY
    for t in ("sqlserver", "mssql"):
        assert t in dc._MSSQL_FAMILY


def test_table_ref_per_family():
    assert dc._table_ref("mysql", "db1", "", "t") == "`db1`.`t`"
    assert dc._table_ref("tidb", "db1", "", "t") == "`db1`.`t`"
    assert dc._table_ref("highgo", "db1", "public", "t") == '"public"."t"'
    assert dc._table_ref("kingbase", "db1", "s1", "t") == '"s1"."t"'
    assert dc._table_ref("sqlserver", "db1", "dbo", "t") == "[dbo].[t]"
    assert dc._table_ref("dameng", "db1", "SYSDBA", "T") == "SYSDBA.T"


def test_sqlserver_uses_top_not_limit():
    """SQL Server 不支持 LIMIT，抽样/分页必须用 TOP。"""
    s = dc._sample_sql("sqlserver", "[dbo].[t]", "id", 10)
    assert "TOP 10" in s and "LIMIT" not in s
    p = dc._page_sql("sqlserver", "[dbo].[t]", "id", 5, 100)
    assert "TOP 100" in p and "LIMIT" not in p
    r = dc._random_sample_sql("sqlserver", "[dbo].[t]", 5)
    assert "NEWID()" in r and "TOP 5" in r


def test_checksum_by_family():
    sql, = [dc._checksum_sql("tidb", "`d`.`t`", ["a"])]
    assert "CRC32" in sql
    sql = dc._checksum_sql("highgo", '"public"."t"', ["a"])
    assert "hashtext" in sql
    sql = dc._checksum_sql("sqlserver", "[dbo].[t]", ["a"])
    assert "CHECKSUM_AGG" in sql
    sql = dc._checksum_sql("dameng", "SYSDBA.T", ["a"])
    assert "MD5" in sql


def test_native_conn_supports_all_families():
    from core import native_conn
    types = set(native_conn.NATIVE_DB_TYPES)
    for t in ("highgo", "uxdb", "tidb", "oceanbase", "opengauss", "panwei"):
        assert t in types, "%s 未纳入原生直连" % t


def test_frontend_dropdown_lists_all_types():
    """前端下拉必须与后端支持的库型对齐，否则用户选不到 = 功能不存在。"""
    p = os.path.join(ROOT, "static", "js", "data_compare_preact.js")
    with open(p, encoding="utf-8") as f:
        src = f.read()
    for t in ("mysql", "mariadb", "tidb", "oceanbase", "postgresql", "kingbase",
              "opengauss", "panwei", "highgo", "uxdb", "oracle", "dameng",
              "sqlserver"):
        assert 'value="%s"' % t in src, "下拉缺少库型 %s" % t
