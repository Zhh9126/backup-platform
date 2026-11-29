# -*- coding: utf-8 -*-
"""SQL 导出 API 的单测（护栏部分，不连库）。

覆盖：
  - 只读护栏：SELECT/WITH 放行；DML/DDL、多语句、注释绕过全部拒绝
  - 文件名护栏：越界路径与非法扩展名拒绝
  - 产物命名：格式/压缩后缀正确
"""
import os

import pytest

from api import sql_export as api_se


@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "select * from t where id > 0;",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "/* hint */ SELECT id FROM t",
    "SHOW TABLES",
    "EXPLAIN SELECT 1",
    "  describe t",
])
def test_readonly_allows_select_like(sql):
    assert api_se._ensure_readonly(sql)


@pytest.mark.parametrize("sql", [
    "DELETE FROM t",
    "update t set a=1",
    "DROP TABLE t",
    "/*x*/ DELETE FROM t",
    "-- note\nDELETE FROM t",
    "SELECT 1; DROP TABLE t",
    "SELECT * INTO OUTFILE '/tmp/x' FROM t",
    "INSERT INTO t VALUES (1)",
    "   ",
])
def test_readonly_rejects_writes(sql):
    with pytest.raises(ValueError):
        api_se._ensure_readonly(sql)


def test_readonly_strips_trailing_semicolon():
    assert api_se._ensure_readonly("SELECT 1 ; ") == "SELECT 1"


def test_safe_path_rejects_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(api_se, "_export_root", lambda: str(tmp_path))
    ok = tmp_path / "20261127_x_abc123.csv"
    ok.write_text("a,b\n1,2\n", encoding="utf-8")
    assert api_se._safe_path("20261127_x_abc123.csv") == str(ok)
    for bad in ("../etc/passwd", "a/b.csv", "x.exe", "x.csv/../../y.csv", ""):
        with pytest.raises(ValueError):
            api_se._safe_path(bad)


def test_new_name_shape():
    n = api_se._new_name("mysql", "csv", False, "t_order")
    assert n.endswith(".csv") and "t_order" in n
    n2 = api_se._new_name("postgresql", "sql", True, "")
    assert n2.endswith(".sql.gz") and "postgresql" in n2
    # 表名里的路径/空格被清洗，不会逃出目录
    n3 = api_se._new_name("mysql", "tsv", False, "../../etc/passwd")
    assert "/" not in n3 and n3.endswith(".tsv")
