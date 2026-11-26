# -*- coding: utf-8 -*-
"""元数据库 SQLite→MySQL/PG 的 DDL 方言转换回归（2026-11-27）。

背景：SQLite 元数据库要能「无缝迁移」到 MySQL/PG。真机迁移时依次暴露了
7 类方言坑，每一类都会让整个迁移失败（不是性能问题，是根本建不出来/搬不过去）：

1. INTEGER PRIMARY KEY AUTOINCREMENT → 方言不支持
2. TEXT 带字面量默认值 → MySQL 1101
3. TEXT 带 CURRENT_TIMESTAMP 默认值 → MySQL 1067
4. TEXT 列参与主键/唯一索引 → MySQL 1170（缺索引长度）
5. CREATE [UNIQUE] INDEX IF NOT EXISTS → MySQL 1064
6. 列名撞保留字（schema / databases / source）→ MySQL 1064
7. SQLite INTEGER 是 64 位、TEXT 几乎无上限 → MySQL INT（32 位）溢出 1067、
   TEXT（64KB）截断 1406

本测试锁住这些转换，避免以后改动回退成「迁移又跑不通」。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("SCHEDULER_ENABLED", "0")
os.environ.setdefault("AIDBM_TESTING", "1")
os.environ.setdefault("META_DB_PATH", "/tmp/_meta_ddl_test.db")
os.environ.setdefault("CODEBUDDY_SAFE_DELETE_ENABLED", "0")

from core import db, meta_migrate  # noqa: E402


def T(sql, backend="mysql"):
    return db._translate_schema_ddl(sql, backend)


def test_autoincrement_dialects():
    sql = "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)"
    assert "AUTO_INCREMENT" in T(sql, "mysql")
    assert "SERIAL PRIMARY KEY" in T(sql, "postgresql")


def test_mysql_integer_becomes_bigint():
    """SQLite INTEGER 是 64 位；MySQL INT 放不下字节数类默认值。"""
    out = T("CREATE TABLE t (quota_bytes INTEGER DEFAULT 214748364800)")
    assert "BIGINT" in out and "quota_bytes INTEGER" not in out


def test_text_literal_default():
    # 枚举型短默认值：降 VARCHAR 保留默认
    out = T("CREATE TABLE t (auth_mode TEXT DEFAULT 'password')")
    assert "VARCHAR(255)" in out and "DEFAULT 'password'" in out
    # 长文本（JSON）：必须保持大文本，不能被 VARCHAR 截断
    out2 = T("CREATE TABLE t (precheck TEXT DEFAULT '{}')")
    assert "VARCHAR" not in out2


def test_text_current_timestamp_default():
    """TEXT 不能用 CURRENT_TIMESTAMP 默认；也不能转 DATETIME（源是 ISO 字符串）。"""
    out = T("CREATE TABLE t (created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    assert "DATETIME" not in out
    assert "CURRENT_TIMESTAMP" not in out


def test_text_in_index_gets_prefix():
    # 行内 UNIQUE
    assert "VARCHAR(191)" in T("CREATE TABLE t (username TEXT NOT NULL UNIQUE)")
    # 行内主键
    assert "VARCHAR(191)" in T("CREATE TABLE t (host_key TEXT PRIMARY KEY)")
    # 表级约束
    out = T("CREATE TABLE t (hostname TEXT NOT NULL, port INTEGER, UNIQUE(hostname, port))")
    assert "VARCHAR(191)" in out


def test_create_index_if_not_exists_removed():
    out = T("CREATE INDEX IF NOT EXISTS idx_a ON t(a)")
    assert "IF NOT EXISTS" not in out
    out2 = T("CREATE UNIQUE INDEX IF NOT EXISTS idx_b ON t(b)")
    assert "IF NOT EXISTS" not in out2 and "UNIQUE" in out2


def test_index_columns_quoted():
    """索引列撞保留字（databases）会让整条语句 1064。"""
    out = T("CREATE INDEX idx_x ON t(databases, data_size_bytes)")
    assert "`databases`" in out


def test_reserved_word_columns_quoted():
    out = T("CREATE TABLE backup_objects (schema TEXT, name TEXT)")
    assert "`schema`" in out


def test_text_upgraded_to_longtext():
    """MySQL TEXT 上限 64KB，源库 JSON 列可能更大 → LONGTEXT。"""
    out = T("CREATE TABLE t (detail TEXT, note TEXT)")
    assert "LONGTEXT" in out


def test_quote_ident_mysql_always_quotes():
    """迁移搬运时列名必须全部引用，否则 INSERT 撞保留字。"""
    assert meta_migrate._quote_ident("mysql", "databases") == "`databases`"
    assert meta_migrate._quote_ident("mysql", "id") == "`id`"
    assert meta_migrate._quote_ident("postgresql", "id") == "id"


def test_clone_schema_helper_exists():
    assert hasattr(db, "clone_schema_from_sqlite")
    assert hasattr(db, "_fix_index_prefix_cursor")
    assert hasattr(db, "_is_create_index")


def test_sqlite_path_untouched():
    """SQLite 侧不做任何翻译（主路径零风险）。"""
    sql = "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT)"
    assert T(sql, "sqlite") == sql
