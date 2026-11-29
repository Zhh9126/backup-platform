# -*- coding: utf-8 -*-
"""平台侧 SQL 导出器（native SQL exporter）。

为什么需要
----------
数据对比、数据挖掘、迁移取证、单表核查都需要「把一段 SQL 的结果落成文件」。
在此之前各调用方各写一份「fetchall 后拼字符串」，两个硬伤：

1. **整结果集进内存**：百万行表直接 OOM（与「备份先落完整产物再搬」是同类问题）；
2. **转义各写一套**：中文/引号/换行/二进制/日期在 CSV 与 INSERT 里反复出错。

本模块把两件事收敛成一层：取数走 :func:`core.native_conn.stream_query`
（服务端游标 + fetchmany 分批，内存只与 batch_size 有关），落盘只做
「逐行序列化 + 写出」，因此：

- 支持任意库型的直连导出（含信创/分布式库的协议兼容族）；
- 内存占用恒定，可导出远超内存的结果集；
- CSV/TSV/SQL 三种格式的字面量规则集中在这里，按方言区分；
- 输出可 gzip 压缩（``out_path`` 以 ``.gz`` 结尾即自动压缩）。

明确边界（诚实说明）
--------------------
- **只导数据，不导表结构**：DDL 因库型/版本差异极大（约束、索引、分区、
  自增、默认值表达式），本模块不做「伪 DDL 拼装」；需要完整可回放产物时
  仍用各库原生工具（mysqldump / pg_dump / expdp / dexp）或引擎通道。
- SQL 模式产出**单行 VALUES 的 INSERT**（Oracle 不支持多行 VALUES），
  适合人工审阅与按表重放，不适合当高速加载器。
- ``where`` / ``order_by`` 由调用方拼好后传入，本模块不做条件解析。
"""

from __future__ import annotations

import csv
import datetime
import decimal
import gzip
import json
import os
import re
import time

from core import native_conn

# 协议族：决定标识符引用与字面量转义规则
_PG_FAMILY = ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb")
_MYSQL_FAMILY = ("mysql", "mariadb", "tidb", "oceanbase")

EXPORT_FORMATS = ("csv", "tsv", "sql")


def _family(db_type: str) -> str:
    t = (db_type or "").lower()
    if t in _PG_FAMILY:
        return "pg"
    if t in _MYSQL_FAMILY:
        return "mysql"
    if t in ("oracle", "dameng"):
        return t
    return t


# ---------------------------------------------------------------------------
# 标识符引用
# ---------------------------------------------------------------------------

def quote_ident(db_type, name) -> str:
    """按方言引用标识符（表名/列名/schema 名）。

    - MySQL 族：反引号；
    - PG 族：双引号（服务端把未引用标识符折叠为小写，大写名必须引用）；
    - Oracle / 达梦：合法未引用标识符按服务端规则转大写且不加引号
      （加了引号反而区分大小写，历史上正是这里把 "id" 引用成 ORA-00904）。
    """
    n = str(name if name is not None else "")
    fam = _family(db_type)
    if fam == "mysql":
        return "`" + n.replace("`", "``") + "`"
    if fam == "pg":
        return '"' + n.replace('"', '""') + '"'
    plain = n.replace("_", "").replace("$", "").replace("#", "")
    if plain and plain.isalnum() and not n[0].isdigit():
        return n.upper()
    return '"' + n.replace('"', '""') + '"'


def select_sql(db_type, table, columns=None, schema=None, where=None,
               order_by=None) -> str:
    """拼一条按方言引用的 ``SELECT``（调用方仍需自行保证 where 的安全）。"""
    ref = quote_ident(db_type, table)
    if schema:
        ref = quote_ident(db_type, schema) + "." + ref
    cols = "*"
    if columns:
        cols = ", ".join(quote_ident(db_type, c) for c in columns)
    sql = "SELECT %s FROM %s" % (cols, ref)
    if where:
        sql += " WHERE " + str(where)
    if order_by:
        sql += " ORDER BY " + str(order_by)
    return sql


# ---------------------------------------------------------------------------
# 字面量 / 单元格序列化
# ---------------------------------------------------------------------------

def sql_literal(value, db_type) -> str:
    """把 Python 值转成目标方言的 SQL 字面量（用于 INSERT 模式）。"""
    fam = _family(db_type)
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        # MySQL/达梦/Oracle 数值方言；PG 原生 TRUE/FALSE
        if fam == "pg":
            return "TRUE" if value else "FALSE"
        return "1" if value else "0"
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    if isinstance(value, float):
        # NaN / Inf 不是合法 SQL 字面量，按 NULL 落（CSV 模式仍保留原值文本）
        if value != value or value in (float("inf"), float("-inf")):
            return "NULL"
        return repr(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        hx = bytes(value).hex()
        if fam == "mysql":
            return "X'" + hx + "'"
        if fam in ("oracle", "dameng"):
            return "HEXTORAW('" + hx + "')"
        return "'\\x" + hx + "'::bytea"
    if isinstance(value, datetime.datetime):
        return _datetime_literal(value.strftime("%Y-%m-%d %H:%M:%S"), fam)
    if isinstance(value, datetime.date):
        return _datetime_literal(value.strftime("%Y-%m-%d"), fam)
    if isinstance(value, datetime.time):
        return _datetime_literal(value.strftime("%H:%M:%S"), fam, date_time=True)
    if isinstance(value, (dict, list, tuple)):
        # JSON/数组列：驱动返回原生对象时按 JSON 文本落
        return sql_literal(json.dumps(value, ensure_ascii=False, default=str), db_type)
    return _quote_text(str(value), fam)


def _datetime_literal(text, fam, date_time=False):
    """日期/时间字面量。

    Oracle / 达梦：会话 NLS 决定 'YYYY-MM-DD' 的解析，回放时容易报
    ORA-01861，明确用 TO_DATE/TO_TIMESTAMP 包一层才可靠。
    """
    if fam in ("oracle", "dameng"):
        if date_time:
            return "TO_DATE('" + text + "', 'HH24:MI:SS')"
        return "TO_DATE('" + text + "', 'YYYY-MM-DD HH24:MI:SS')"
    return "'" + text + "'"


def _quote_text(text, fam) -> str:
    if fam == "mysql":
        # MySQL 默认会话里反斜杠是转义符，单引号双写不够
        out = (text.replace("\\", "\\\\")
                   .replace("'", "\\'")
                   .replace("\x00", "\\0")
                   .replace("\n", "\\n")
                   .replace("\r", "\\r")
                   .replace("\x1a", "\\Z"))
        return "'" + out + "'"
    if fam == "pg":
        # PG 标准字符串里换行可以直接存在，但那样一条 INSERT 会被拆成多行，
        # 任何按行回放的工具都会断句 → 含控制字符时用 E'' 转义形式，保证单行。
        if any(c in text for c in "\n\r\t\\"):
            esc = (text.replace("\\", "\\\\")
                       .replace("'", "''")
                       .replace("\n", "\\n")
                       .replace("\r", "\\r")
                       .replace("\t", "\\t"))
            return "E'" + esc + "'"
        return "'" + text.replace("'", "''") + "'"
    # Oracle / 达梦没有反斜杠转义，控制字符只能用 CHR() 拼接（同样保持单行）
    if any(c in text for c in "\r\n"):
        pieces = []
        for seg in re.split(r"(\r\n|\r|\n)", text):
            if not seg:
                continue
            if seg == "\r\n":
                pieces.append("CHR(13)||CHR(10)")
            elif seg == "\r":
                pieces.append("CHR(13)")
            elif seg == "\n":
                pieces.append("CHR(10)")
            else:
                pieces.append("'" + seg.replace("'", "''") + "'")
        return "(" + "||".join(pieces) + ")"
    return "'" + text.replace("'", "''") + "'"


def csv_cell(value) -> str:
    """CSV/TSV 单元格文本（None 为空串，二进制转 hex，时间用可读格式）。"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "0x" + bytes(value).hex()
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, datetime.date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, datetime.time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, decimal.Decimal):
        return format(value, "f")
    return str(value)


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------

def export_query(db_type, host, port, db, user, password, sql, out_path,
                 fmt="csv", batch_size=1000, compress=None, max_rows=0,
                 table=None, timeout=15) -> dict:
    """执行 SQL 并把结果流式导出到文件。

    Args:
        fmt: ``csv`` / ``tsv`` / ``sql``。``sql`` 模式需给 ``table``
             （生成 ``INSERT INTO <table> (<cols>) VALUES (...);``）。
        compress: ``None`` 表示按 out_path 后缀自动判断（``.gz`` 即压缩）。
        max_rows: >0 时最多导出行数（截断，结果里 ``truncated=True``）。

    Returns:
        dict: path/fmt/rows/bytes/columns/elapsed_sec/compressed/
              server_side/truncated

    Raises:
        ValueError: 库型不支持 / SQL 为空 / 格式非法 / sql 模式缺 table
        DriverUnavailable / ConnectionError: 由 native_conn 透出
    """
    fmt = (fmt or "csv").lower()
    if fmt not in EXPORT_FORMATS:
        raise ValueError("不支持的导出格式: %s（支持 %s）" % (fmt, "/".join(EXPORT_FORMATS)))
    if fmt == "sql" and not table:
        raise ValueError("sql 格式导出需要指定表名（table）")
    db_type = (db_type or "").lower()
    out_path = str(out_path)
    out_dir = os.path.dirname(os.path.abspath(out_path))
    if out_dir and not os.path.isdir(out_dir):
        os.makedirs(out_dir, exist_ok=True)
    if compress is None:
        compress = out_path.lower().endswith(".gz")

    started = time.time()
    rows = 0
    truncated = False
    columns = []
    server_side = False
    batch_count = 0

    opener = gzip.open if compress else open
    kwargs = {"encoding": "utf-8", "newline": ""}
    with opener(out_path, "wt", **kwargs) as fh:
        fh.write(_header_comment(db_type, fmt, sql, started))
        with native_conn.stream_query(
                db_type, host, port, db, user, password, sql,
                batch_size=batch_size, timeout=timeout) as sq:
            columns = list(sq.columns)
            server_side = sq.server_side
            writer = None
            insert_head = None
            if fmt in ("csv", "tsv"):
                writer = csv.writer(
                    fh, delimiter=("\t" if fmt == "tsv" else ","),
                    quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
                writer.writerow(columns)
            else:
                cols_sql = ", ".join(quote_ident(db_type, c) for c in columns)
                insert_head = "INSERT INTO %s (%s) VALUES " % (
                    quote_ident(db_type, table), cols_sql)

            for batch in sq.batches():
                batch_count += 1
                if writer is not None:
                    for row in batch:
                        writer.writerow([csv_cell(v) for v in row])
                        rows += 1
                        if max_rows and rows >= max_rows:
                            truncated = True
                            break
                else:
                    for row in batch:
                        fh.write(insert_head + "(" + ", ".join(
                            sql_literal(v, db_type) for v in row) + ");\n")
                        rows += 1
                        if max_rows and rows >= max_rows:
                            truncated = True
                            break
                if truncated:
                    break
        fh.write(_footer_comment(fmt, rows, truncated))

    size = os.path.getsize(out_path)
    return {
        "ok": True,
        "path": out_path,
        "fmt": fmt,
        "db_type": db_type,
        "rows": rows,
        "bytes": size,
        "columns": columns,
        "batch_size": int(batch_size or 1000),
        "batches": batch_count,
        "elapsed_sec": round(time.time() - started, 3),
        "compressed": bool(compress),
        "server_side": bool(server_side),
        "truncated": bool(truncated),
    }


def export_table(db_type, host, port, db, user, password, table, out_path,
                 columns=None, schema=None, where=None, order_by=None,
                 fmt="sql", batch_size=1000, compress=None, max_rows=0,
                 timeout=15) -> dict:
    """按表名导出（内部走 :func:`export_query`，统一分批与转义）。"""
    sql = select_sql(db_type, table, columns=columns, schema=schema,
                     where=where, order_by=order_by)
    return export_query(db_type, host, port, db, user, password, sql, out_path,
                        fmt=fmt, batch_size=batch_size, compress=compress,
                        max_rows=max_rows, table=table, timeout=timeout)


def _header_comment(db_type, fmt, sql, started) -> str:
    # SQL 用 -- 注释；CSV/TSV 用 # 前缀（多数导入工具/编辑器都能识别）
    lines = [
        "AIDBM 数据导出 | db_type=%s fmt=%s at=%s" % (
            db_type, fmt, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started))),
        "SQL: " + " ".join(str(sql or "").split())[:500],
    ]
    if fmt == "sql":
        return "".join("-- " + ln + "\n" for ln in lines)
    return "".join("# " + ln + "\n" for ln in lines)


def _footer_comment(fmt, rows, truncated) -> str:
    text = "AIDBM 导出结束 | 行数=%d%s" % (rows, "（已按 max_rows 截断）" if truncated else "")
    if fmt == "sql":
        return "-- " + text + "\n"
    return "# " + text + "\n"
