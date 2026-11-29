# -*- coding: utf-8 -*-
"""平台侧 SQL 导出器单测（core/sql_export.py）。

全部用假流式结果集，不连数据库：
  - 方言标识符引用 / 字面量转义（中文、引号、换行、二进制、日期）
  - CSV/TSV/SQL 三种格式落盘、gzip 自动压缩、max_rows 截断
  - 非法入参如实报错
"""
import datetime
import decimal
import gzip
import os

import pytest

from core import native_conn, sql_export


class FakeStreamQuery:
    def __init__(self, columns, rows, batch_size=2, server_side=True):
        self.columns = list(columns)
        self._rows = list(rows)
        self.batch_size = batch_size
        self.server_side = server_side
        self.rows_read = 0
        self.closed = False

    def batches(self):
        bs = max(1, self.batch_size)
        for i in range(0, len(self._rows), bs):
            batch = self._rows[i:i + bs]
            self.rows_read += len(batch)
            yield batch

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.closed = True
        return False


@pytest.fixture()
def fake_stream(monkeypatch):
    state = {"sq": None, "sql": None, "batch_size": None}

    def _factory(db_type, host, port, db, user, password, sql, **kw):
        state["sql"] = sql
        state["batch_size"] = kw.get("batch_size")
        sq = FakeStreamQuery(["id", "name", "amount"],
                             [(1, "订单-甲", decimal.Decimal("11.50")),
                              (2, "O'Brien", decimal.Decimal("0.10")),
                              (3, "换行\n值\\反斜杠", None),
                              (4, "四", decimal.Decimal("9.99"))],
                             batch_size=kw.get("batch_size") or 2)
        state["sq"] = sq
        return sq

    monkeypatch.setattr(native_conn, "stream_query", _factory)
    return state


def test_quote_ident_dialects():
    assert sql_export.quote_ident("mysql", "t_order") == "`t_order`"
    assert sql_export.quote_ident("postgresql", "t_order") == '"t_order"'
    assert sql_export.quote_ident("kingbase", "T1") == '"T1"'
    # Oracle/达梦：合法名按服务端规则转大写、不加引号（加引号会区分大小写）
    assert sql_export.quote_ident("oracle", "t1") == "T1"
    assert sql_export.quote_ident("dameng", "e2e_ms25") == "E2E_MS25"
    # 含特殊字符才引用
    assert sql_export.quote_ident("oracle", "my table") == '"my table"'
    assert sql_export.quote_ident("mysql", "a`b") == "`a``b`"


def test_select_sql():
    sql = sql_export.select_sql("oracle", "t1", columns=["id", "name"],
                                schema="C##E2E", where="id > 0", order_by="id")
    assert sql == "SELECT ID, NAME FROM C##E2E.T1 WHERE id > 0 ORDER BY id"
    sql2 = sql_export.select_sql("mysql", "t", where="1=1")
    assert sql2 == "SELECT * FROM `t` WHERE 1=1"


def test_sql_literal_values():
    lit = sql_export.sql_literal
    assert lit(None, "mysql") == "NULL"
    assert lit(True, "mysql") == "1"
    assert lit(False, "postgresql") == "FALSE"
    assert lit(12, "postgresql") == "12"
    assert lit(decimal.Decimal("11.500"), "mysql") == "11.500"
    assert lit(float("nan"), "mysql") == "NULL"
    # 中文与引号：MySQL 走反斜杠，PG/Oracle 走单引号双写
    assert lit("订单'甲", "mysql") == "'订单\\'甲'"
    assert lit("订单'甲", "postgresql") == "'订单''甲'"
    assert lit("a\nb", "mysql") == "'a\\nb'"
    # PG 含控制字符走 E''，Oracle/达梦走 CHR() 拼接 —— 都是「一条 INSERT 一行」
    assert lit("a\nb", "postgresql") == "E'a\\nb'"
    assert "\n" not in lit("a\nb", "oracle")
    assert lit("a\nb", "oracle") == "('a'||CHR(10)||'b')"
    assert lit("a\r\nb", "dameng") == "('a'||CHR(13)||CHR(10)||'b')"
    # 二进制按方言
    assert lit(b"\x01\x02", "mysql") == "X'0102'"
    assert lit(b"\x01\x02", "postgresql") == "'\\x0102'::bytea"
    assert lit(b"\x01\x02", "oracle") == "HEXTORAW('0102')"
    # 日期：Oracle/达梦必须 TO_DATE，否则回放受会话 NLS 影响
    d = datetime.datetime(2026, 11, 27, 8, 30, 0)
    assert lit(d, "mysql") == "'2026-11-27 08:30:00'"
    assert lit(d, "oracle") == "TO_DATE('2026-11-27 08:30:00', 'YYYY-MM-DD HH24:MI:SS')"
    assert lit(datetime.date(2026, 1, 2), "dameng").startswith("TO_DATE('2026-01-02'")


def test_csv_cell():
    assert sql_export.csv_cell(None) == ""
    assert sql_export.csv_cell(b"\xab") == "0xab"
    assert sql_export.csv_cell(datetime.datetime(2026, 1, 1, 2, 3, 4)) == "2026-01-01 02:03:04"
    assert sql_export.csv_cell(decimal.Decimal("1.20")) == "1.20"
    assert sql_export.csv_cell({"a": 1}) == '{"a": 1}'


def test_export_csv(fake_stream, tmp_path):
    out = tmp_path / "t.csv"
    res = sql_export.export_query("mysql", "h", 3306, "db", "u", "p",
                                  "SELECT 1", str(out), fmt="csv", batch_size=2)
    assert res["rows"] == 4 and res["batches"] == 2
    assert res["columns"] == ["id", "name", "amount"]
    assert res["server_side"] is True
    assert fake_stream["batch_size"] == 2 and fake_stream["sq"].closed is True
    text = out.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert lines[0] == "id,name,amount"
    assert lines[1] == "1,订单-甲,11.50"
    # 单引号在 CSV 里无需包裹（不是分隔符）；含逗号/换行的才加引号且可逆
    assert "2,O'Brien,0.10" in text
    assert '"换行\n值\\反斜杠"' in text
    assert res["bytes"] == os.path.getsize(str(out))


def test_export_tsv_and_gzip(fake_stream, tmp_path):
    out = tmp_path / "t.tsv.gz"
    res = sql_export.export_query("postgresql", "h", 5432, "db", "u", "p",
                                  "SELECT 1", str(out), fmt="tsv")
    assert res["compressed"] is True
    text = gzip.open(str(out), "rt", encoding="utf-8").read()
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert lines[0] == "id\tname\tamount"
    assert lines[1] == "1\t订单-甲\t11.50"


def test_export_sql_mode(fake_stream, tmp_path):
    out = tmp_path / "t.sql"
    res = sql_export.export_query("postgresql", "h", 5432, "db", "u", "p",
                                  "SELECT 1", str(out), fmt="sql", table="t_order")
    assert res["rows"] == 4
    text = out.read_text(encoding="utf-8")
    assert 'INSERT INTO "t_order" ("id", "name", "amount") VALUES (1, \'订单-甲\', 11.50);' in text
    # PG 方言：控制字符/反斜杠走 E'' 转义，语句仍在同一行内
    assert "(3, E'换行\\n值\\\\反斜杠', NULL);" in text
    assert text.rstrip().endswith("行数=4")


def test_export_max_rows(fake_stream, tmp_path):
    out = tmp_path / "t.csv"
    res = sql_export.export_query("mysql", "h", 3306, "db", "u", "p",
                                  "SELECT 1", str(out), fmt="csv", max_rows=3)
    assert res["rows"] == 3 and res["truncated"] is True
    assert "已按 max_rows 截断" in out.read_text(encoding="utf-8")


def test_export_table_builds_select(fake_stream, tmp_path):
    out = tmp_path / "t.sql"
    sql_export.export_table("oracle", "h", 1521, "orcl", "u", "p", "t1",
                            str(out), columns=["id"], schema="c##e2e",
                            where="id > 5", fmt="sql")
    assert fake_stream["sql"] == "SELECT ID FROM C##E2E.T1 WHERE id > 5"


def test_export_rejects_bad_args(fake_stream, tmp_path):
    with pytest.raises(ValueError):
        sql_export.export_query("mysql", "h", 3306, "db", "u", "p", "SELECT 1",
                                str(tmp_path / "x.csv"), fmt="xml")
    with pytest.raises(ValueError):
        sql_export.export_query("mysql", "h", 3306, "db", "u", "p", "SELECT 1",
                                str(tmp_path / "x.sql"), fmt="sql")
