# -*- coding: utf-8 -*-
"""
SQLite 元数据库封装：连接、建表、加密与工具函数。

AIDBM 自身元数据（任务、记录、日志）存放在 SQLite，零外部依赖、开箱即用。
真实数据库备份文件存放在 config.BACKUP_ROOT 下的本地或远程存储中。
"""
import sqlite3
import os
import json
import re
import base64
import hashlib
import logging
import tempfile
import threading
import time
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timezone

import config

INSTANCE_DIR = config.INSTANCE_DIR
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
# 日志目录：真实可用位置由 core.logging_setup 解析（配置目录不可写时自动降级），
# 这里仅做惰性兜底，避免只读环境（容器未挂卷 / EXE 放只读目录）启动即崩。
LOG_DIR = config.LOG_DIR
try:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    LOG_DIR = Path(tempfile.gettempdir()) / "aidbm-logs"
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

# 多线程（Flask + APScheduler）访问元数据库，需要加写锁串行化写操作。
# 用 RLock：元数据库切换流程（持锁）内部会再调 init_schema（同线程重入）。
_write_lock = threading.RLock()


# ========================= 可插拔元数据库后端 =========================
# 默认 sqlite（零依赖离线交付）；可在设置页切换为 PostgreSQL / MySQL。
# 切换后：_ACTIVE 保存运行时后端，instance/meta_backend.json 持久化（重启生效）。
# 适配器把 sqlite3 的最小接口（execute/commit/close/executescript/lastrowid/
# Row 字典访问）映射到 psycopg2 / pymysql，业务层 300+ 调用点无需改动。

_ACTIVE = {"backend": (config.META_BACKEND or {}).get("backend", "sqlite"),
           "host": (config.META_BACKEND or {}).get("host", ""),
           "port": (config.META_BACKEND or {}).get("port", ""),
           "user": (config.META_BACKEND or {}).get("user", ""),
           "password": (config.META_BACKEND or {}).get("password", ""),
           "name": (config.META_BACKEND or {}).get("name", "")}

# MySQL 8 保留字（SCHEMA/运行时 SQL 里出现过的才需要引用处理）
_MYSQL_RESERVED = {
    "key", "usage", "order", "group", "condition", "rows", "rank", "groups",
    "system", "default", "values", "option", "interval", "type", "zones",
    # 2026-11-27 迁移实测补入：backup_objects.schema 直接被 MySQL 当关键字，
    # 建表报 1064 语法错误。下面是一批常见的「列名撞保留字」候选。
    "schema", "database", "table", "column", "index", "source", "limit",
    "like", "desc", "asc", "match", "partition", "lock", "mode", "offset",
    "window", "end", "read", "write", "share", "release", "signal",
}


def current_backend() -> str:
    return _ACTIVE["backend"]


def qcol(name: str) -> str:
    """列名按当前后端引用：MySQL 保留字（如 system_config.key）加反引号。"""
    if _ACTIVE["backend"] == "mysql" and name.lower() in _MYSQL_RESERVED:
        return f"`{name}`"
    return name


@lru_cache(maxsize=8192)
def _translate_sql(sql: str) -> str:
    """qmark(?) -> pyformat(%s)，并把 SQL 文本中字面 % 转义为 %%（驱动还原为 %）。"""
    return sql.replace("%", "%%").replace("?", "%s")


def _split_sql(script: str) -> list:
    out = []
    for stmt in script.split(";"):
        s = stmt.strip()
        if s:
            out.append(s)
    return out


def _is_dup_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return ("already exists" in msg or "duplicate" in msg
            or "已存在" in msg)


def _is_create_index(stmt: str) -> bool:
    """语句是否为建索引（MySQL 上这类语句差异多，失败只影响性能）。"""
    return bool(re.search(r"(?is)^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", stmt or ""))


def _fix_index_prefix_cursor(cur, stmt: str, err: Exception) -> bool:
    """MySQL 的 CREATE INDEX 若索引 TEXT 列会报 1170：给该列加前缀长度重试。

    用「报错驱动」而不是静态分析：索引与表定义可能分散在不同 SQL 段落，
    静态分析拿不到完整列类型（实测漏过 category / scanned_at 等多列）。
    """
    try:
        msg = str(err)
        if "used in key specification" not in msg:
            return False
        if not re.search(r"(?is)CREATE\s+(?:UNIQUE\s+)?INDEX", stmt):
            return False
        m = re.search(r"column '([^']+)' used in key", msg)
        if not m:
            return False
        col = m.group(1)
        # 列名可能已被加反引号（`category`），此时 \b 单词边界不成立，
        # 不能再依赖 \b —— 直接匹配可选的成对反引号（2026-11-27 实测漏修）。
        pat = re.compile(r"(?i)(`?%s`?)(\s*(?:ASC|DESC)?)(?=\s*[,)])"
                         % re.escape(col))
        new = pat.sub(lambda mm: mm.group(1) + "(191)" + mm.group(2), stmt, count=1)
        if new == stmt:
            return False
        cur.execute(new)
        conn = getattr(cur, "connection", None)
        if conn is not None:
            conn.commit()
        return True
    except Exception:  # noqa: BLE001
        try:
            conn = getattr(cur, "connection", None)
            if conn is not None:
                conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


# ---- 表名 -> 主键列 映射（解析 SCHEMA，供 PG RETURNING 取自增 id） ----
def _parse_table_pks(schema_sql: str) -> dict:
    pks = {}
    for m in re.finditer(r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*?)\n\s*\);",
                         schema_sql, re.S):
        table, body = m.group(1), m.group(2)
        pk = None
        m2 = re.search(r"^\s*(\w+)\s+INTEGER PRIMARY KEY", body, re.M)
        if m2:
            pk = m2.group(1)
        pks[table] = pk
    return pks


def _insert_pk_of(table: str):
    return (_TABLE_PK or {}).get(table)


class _Row:
    """映射式行对象：兼容 r["col"]、r[0]、dict(r)、迭代解包。"""

    __slots__ = ("_cols", "_vals", "_map")

    def __init__(self, cols, vals):
        self._cols = list(cols)
        self._vals = list(vals)
        self._map = dict(zip(self._cols, self._vals))

    def keys(self):
        return list(self._cols)

    def values(self):
        return list(self._vals)

    def get(self, k, d=None):
        return self._map.get(k, d)

    def __getitem__(self, k):
        if isinstance(k, int):
            return self._vals[k]
        return self._map[k]

    def __contains__(self, k):
        return k in self._map

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)

    def __repr__(self):
        return repr(self._map)


class _MetaCursor:
    """PG/MySQL 游标适配：翻译占位符、PG INSERT 自动 RETURNING 主键、行转 _Row。"""

    def __init__(self, cur, conn):
        self._cur = cur
        self._conn = conn
        self.lastrowid = None
        self.description = cur.description

    def execute(self, sql, params=()):
        args = tuple(params) if params else None
        sql2 = _translate_sql(sql) if args else sql
        # DDL 自动方言翻译：init_schema 中有大量内联 CREATE TABLE（含
        # AUTOINCREMENT），逐处包装易漏，这里按语句前缀统一处理。
        head = sql2.lstrip()[:6].upper()
        is_ddl = head.startswith(("CREATE", "ALTER", "DROP"))
        if (self._conn._backend != "sqlite" and not args and is_ddl):
            sql2 = _translate_schema_ddl(sql2, self._conn._backend)
        returning = False
        if self._conn._backend == "postgresql":
            up = sql2.lstrip().upper()
            if up.startswith("INSERT"):
                pk = _insert_pk_of(self._insert_table(sql2))
                if pk:
                    sql2 = sql2.rstrip().rstrip(";") + f" RETURNING {pk}"
                    returning = True
        try:
            self._cur.execute(sql2, args)
        except Exception as _exc:  # noqa: BLE001
            # DDL 幂等：补丁式 CREATE INDEX / ALTER 重复执行在 MySQL 上会报
            # 1061 "Duplicate key name"、PG 上 42P07；语义上等价于「已就绪」，
            # 不应让启动/迁移失败（此前只有 executescript 路径容忍）。
            if is_ddl and _is_dup_error(_exc):
                # 必须补提交：跳过下面的 is_ddl 提交分支会导致 ALTER 的加列
                # 没落库，后续查询报 "column ... does not exist"（实测回归）
                try:
                    self._conn._raw.commit()
                except Exception:  # noqa: BLE001
                    pass
                return self
            # MySQL：CREATE INDEX 引用 TEXT 列 → 加前缀长度后就地重试；
            # 仍建不起来则跳过该索引（索引只影响查询性能，不应阻断建库/迁移），
            # 但必须留下日志，不能静默丢掉。
            if (is_ddl and self._conn._backend == "mysql"
                    and _is_create_index(sql2)):
                if not _fix_index_prefix_cursor(self._cur, sql2, _exc):
                    logging.getLogger(__name__).warning(
                        "[db] MySQL 索引未建立（已跳过，仅影响性能）: %s",
                        sql2.strip().splitlines()[0][:120])
                try:
                    self._conn._raw.commit()
                except Exception:  # noqa: BLE001
                    pass
                return self
            raise
        if returning:
            row = self._cur.fetchone()
            self.lastrowid = row[0] if row else None
        elif self._conn._backend == "mysql":
            self.lastrowid = self._cur.lastrowid
        if is_ddl:
            # DDL 立即提交：避免后续失败语句的回滚丢弃已成功的建表/补丁
            # （对齐 SQLite 语句级语义；init_schema 末尾仍有总 commit，幂等无害）
            try:
                self._conn._raw.commit()
            except Exception:
                pass
        return self

    @staticmethod
    def _insert_table(sql: str):
        m = re.match(r"\s*INSERT\s+INTO\s+(\w+)", sql, re.I)
        return m.group(1).lower() if m else ""

    def _wrap(self, row):
        if row is None:
            return None
        cols = [d[0] for d in self._cur.description or []]
        return _Row(cols, row)

    def fetchone(self):
        return self._wrap(self._cur.fetchone())

    def fetchall(self):
        return [self._wrap(r) for r in self._cur.fetchall()]

    def fetchmany(self, n):
        return [self._wrap(r) for r in self._cur.fetchmany(n)]

    def close(self):
        try:
            self._cur.close()
        except Exception:
            pass


class _MetaConn:
    """PG/MySQL 连接适配器：对外暴露与 sqlite3.Connection 相同的最小接口。"""

    def __init__(self, raw, backend):
        self._raw = raw
        self._backend = backend

    def cursor(self):
        return _MetaCursor(self._raw.cursor(), self)

    def execute(self, sql, params=()):
        cur = self.cursor()
        try:
            cur.execute(sql, params)
        except Exception:
            # 复刻 SQLite「语句失败不影响后续语句」的语义：PG/MySQL 事务一旦
            # 被 failed statement 中止，必须先回滚才能继续执行后续语句。
            self.rollback()
            raise
        return cur

    def executescript(self, script: str):
        for stmt in _split_sql(script):
            cur = self._raw.cursor()
            try:
                cur.execute(stmt)
                self._raw.commit()
            except Exception as e:
                self._raw.rollback()
                if _is_dup_error(e):
                    continue
                # MySQL 不允许在 TEXT 列上直接建索引（1170）。索引是性能优化，
                # 不能因为一条 CREATE INDEX 让整库建表失败（迁移会直接卡住）。
                # 先尝试给该列加前缀长度重试，仍不行则记日志跳过。
                if _fix_index_prefix_cursor(cur, stmt, e):
                    continue
                if _is_create_index(stmt):
                    logging.getLogger(__name__).warning("[db] MySQL 索引建不起来（已跳过，仅影响性能）: %s",
                                stmt.strip().splitlines()[0][:120])
                    continue
                raise
            finally:
                try:
                    cur.close()
                except Exception:
                    pass

    def commit(self):
        self._raw.commit()

    def rollback(self):
        try:
            self._raw.rollback()
        except Exception:
            pass

    def close(self):
        self._raw.close()


def open_backend_conn(cfg: dict) -> _MetaConn:
    """按配置连接 PG/MySQL 元数据库，返回适配器连接。cfg 的 password 支持 enc: 密文。"""
    backend = cfg.get("backend", "")
    password = cfg.get("password", "")
    if isinstance(password, str) and password.startswith("enc:"):
        password = decrypt_secret(password)
    if backend == "postgresql":
        try:
            import psycopg2
        except ImportError as e:
            raise RuntimeError("未安装 psycopg2，无法使用 PostgreSQL 元数据库：离线包需自带") from e
        raw = psycopg2.connect(
            host=cfg.get("host") or "127.0.0.1",
            port=int(cfg.get("port") or 5432),
            user=cfg.get("user") or "postgres",
            password=password or "",
            dbname=cfg.get("name") or "aidbm",
            connect_timeout=10,
            application_name="aidbm-meta",
        )
        return _MetaConn(raw, "postgresql")
    if backend == "mysql":
        try:
            import pymysql
        except ImportError as e:
            raise RuntimeError("未安装 pymysql，无法使用 MySQL 元数据库：离线包需自带") from e
        raw = pymysql.connect(
            host=cfg.get("host") or "127.0.0.1",
            port=int(cfg.get("port") or 3306),
            user=cfg.get("user") or "root",
            password=password or "",
            database=cfg.get("name") or "aidbm",
            charset="utf8mb4",
            autocommit=False,
            connect_timeout=10,
        )
        return _MetaConn(raw, "mysql")
    raise ValueError(f"不支持的元数据库后端: {backend}")


# MySQL 不允许 TEXT/BLOB 带字面量默认值（Error 1101）。列名含这些语义词的
# 视为长文本：去掉 DEFAULT 与 NOT NULL（严格模式下省略列会报错，改为允许 NULL）；
# 其余短字段转 VARCHAR(255) 保留原默认值语义。
_SHORT_DEFAULT_HINTS = ("mode", "status", "type", "flag", "enabled", "level",
                        "kind", "algo", "policy", "role", "label", "state",
                        "category", "class", "code", "source")
_LONG_TEXT_HINTS = ("msg", "message", "detail", "log", "desc", "content",
                    "data", "sql", "script", "json", "path", "cmd", "out",
                    "err", "body", "text", "note", "hint", "reason", "summary",
                    "manifest", "stack", "trace", "result", "payload")


def _fix_mysql_text_defaults(out: str) -> str:
    """把 ``TEXT DEFAULT 'x'`` 改成 MySQL 合法写法（否则整表建不出来）。"""
    pat = re.compile(r"(?i)\bTEXT((?:\s+NOT\s+NULL)?)\s+DEFAULT\s+'([^']*)'")

    def _repl(m):
        col_part = out[max(0, m.start() - 40):m.start()]
        col_name = ""
        hit = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)`?\s*$", col_part)
        if hit:
            col_name = hit[-1].lower()
        val = m.group(2)
        # 只有「默认值很短 + 列名是枚举/模式词」才敢降级成 VARCHAR（保留默认值）；
        # 其余一律保持 TEXT 去默认 —— 否则 precheck 这种 JSON 长文本会被
        # VARCHAR(255) 截断（2026-11-27 实测 1406 Data too long）。
        enum_like = (len(val) <= 16
                     and any(h in col_name for h in _SHORT_DEFAULT_HINTS))
        if any(h in col_name for h in _LONG_TEXT_HINTS) or not enum_like:
            return "TEXT"
        return "VARCHAR(255)" + m.group(1) + " DEFAULT '" + val + "'"

    out = pat.sub(_repl, out)
    # TEXT 也不能用 CURRENT_TIMESTAMP 作默认值（MySQL 只允许 TIMESTAMP/DATETIME，
    # 否则报 1067 Invalid default value）。时间戳列本就该是 DATETIME。
    pat2 = re.compile(r"(?i)\bTEXT((?:\s+NOT\s+NULL)?)\s+DEFAULT\s+"
                      r"(CURRENT_TIMESTAMP(?:\(\d*\))?)")
    # 不能转成 DATETIME：源库存的是 ISO8601 带时区字符串
    # （2026-11-14T03:08:14+08:00），DATETIME 列会 1292 Incorrect datetime value。
    # 保留为长文本、只去掉 MySQL 不接受的默认值，数据与读取语义完全不变。
    return pat2.sub(lambda m: "LONGTEXT", out)


def _fix_mysql_text_index(out: str) -> str:
    """MySQL 要求索引列有长度：TEXT 列参与主键/唯一约束会报 1170
    "BLOB/TEXT column used in key specification without a key length"。

    三类写法都要覆盖（SQLite 全都允许）：
    1. 行内 ``col TEXT UNIQUE``
    2. 行内 ``col TEXT PRIMARY KEY``
    3. 表级 ``UNIQUE(a, b)`` / ``PRIMARY KEY (a)`` —— 先收集列名再回改列定义
    统一降为 ``VARCHAR(191)``（utf8mb4 下 191*4=764 < 767 字节，兼容 MySQL 5.7
    的旧索引长度限制）。
    """
    col_re = r"\b`?[A-Za-z_][A-Za-z0-9_]*`?\s+"
    # 1、2：行内约束
    inline = re.compile(r"(?i)(%s)TEXT((?:\s+NOT\s+NULL)?)(\s+(?:UNIQUE|PRIMARY\s+KEY)\b)"
                        % col_re)
    out = inline.sub(lambda m: m.group(1) + "VARCHAR(191)" + m.group(2) + m.group(3), out)
    # 3：表级约束里的列名
    idx_cols = set()
    for m in re.finditer(r"(?i)(?:PRIMARY\s+KEY|UNIQUE)\s*\(([^)]*)\)", out):
        for c in m.group(1).split(","):
            c = c.strip().strip("`\"[] ")
            if c and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", c):
                idx_cols.add(c)
    for c in idx_cols:
        out = re.sub(r"(?i)(\b`?%s`?\s+)TEXT\b" % re.escape(c),
                     r"\1VARCHAR(191)", out)
    return out


def _translate_schema_ddl(schema_sql: str, backend: str) -> str:
    """把 SQLite DDL 翻译为目标后端 DDL。同时把新见到的表主键并入 _TABLE_PK
    （init_schema 里有多段内联 DDL，同样要支持 PG RETURNING 取自增 id）。"""
    for t, pk in _parse_table_pks(schema_sql).items():
        _TABLE_PK.setdefault(t, pk)
    if backend == "postgresql":
        return schema_sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT",
                                  "SERIAL PRIMARY KEY")
    if backend == "mysql":
        out = schema_sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT",
                                 "INT PRIMARY KEY AUTO_INCREMENT")
        # MySQL 不支持 CREATE INDEX IF NOT EXISTS：去掉 IF NOT EXISTS，
        # 重复执行由 executescript 的容错（Duplicate key name）兜住。
        # SQLite 的 INTEGER 是 64 位，MySQL 的 INT 只有 32 位：字节数/毫秒时间戳
        # 这类大值列（quota_bytes DEFAULT 214748364800）会直接 1067 建不出来。
        out = re.sub(r"(?i)\bINTEGER\b", "BIGINT", out)
        # 容忍空格差异与 UNIQUE 修饰：MySQL 不支持 CREATE [UNIQUE] INDEX IF NOT EXISTS
        out = re.sub(r"(?i)(CREATE\s+(?:UNIQUE\s+)?INDEX\s+)IF\s+NOT\s+EXISTS\s+",
                     r"\1", out)
        # MySQL 保留字列名加反引号（仅处理行首列定义与索引列引用）
        # MySQL 下给**所有列名**统一加反引号：保留字逐个人工维护永远补不全
        # （实测依次撞上 schema / key / databases），而 MySQL 允许任意列名加
        # 反引号。仅作用于「列名 + 类型」形态，不会误伤 PRIMARY KEY(...) 等约束。
        _col_type = (r"(INTEGER|INT|BIGINT|TEXT|BLOB|REAL|NUMERIC|BOOLEAN|"
                     r"DATETIME|TIMESTAMP|VARCHAR|CHAR|DOUBLE|FLOAT|DECIMAL)")
        # 注意 lookbehind 必须包含 "("：紧跟 CREATE TABLE ( 的**第一列**若撞
        # 保留字（backup_objects.schema），只匹配行首/逗号会漏掉（单测已固化）。
        _col_pat = re.compile(
            r"(?m)((?<=[,(])|^)(\s*)(`?)([A-Za-z_][A-Za-z0-9_]*)"
            r"(`?)(\s+)" + _col_type)

        def _col_repl(m):
            return "%s%s`%s`%s%s" % (m.group(1), m.group(2), m.group(4),
                                     m.group(6), m.group(7))

        out = _col_pat.sub(_col_repl, out)

        # 表级约束 UNIQUE(a,b) / PRIMARY KEY(a) 里的列名同样要加反引号，
        # 否则撞保留字（databases）会 1064 整表建不出来。
        def _constraint_cols(m):
            head, cols = m.group(1), m.group(2)
            parts = []
            for raw_col in cols.split(","):
                t = raw_col.strip()
                mm = re.match(r"(?i)^`?([A-Za-z_][A-Za-z0-9_]*)`?(.*)$", t)
                if mm:
                    parts.append("`%s`%s" % (mm.group(1), mm.group(2)))
                else:
                    parts.append(t)
            return head + "(" + ", ".join(parts) + ")"

        out = re.sub(r"(?is)(\b(?:UNIQUE|PRIMARY\s+KEY)\s*)\(([^)]*)\)",
                     _constraint_cols, out)
        def _idx_cols(m):
            head, cols = m.group(1), m.group(2)
            parts = []
            for raw_col in cols.split(","):
                t = raw_col.strip()
                mm = re.match(r"(?i)^`?([A-Za-z_][A-Za-z0-9_]*)`?(.*)$", t)
                if not mm:
                    parts.append(t)
                    continue
                tail = mm.group(2).strip()
                # 索引列同样统一加反引号（databases/source 等撞保留字会 1064）；
                # 已带前缀长度的 (191) 直接贴紧，ASC/DESC 用空格隔开。
                if tail.startswith("("):
                    parts.append("`%s`%s" % (mm.group(1), tail))
                else:
                    parts.append("`%s`%s" % (mm.group(1),
                                              (" " + tail) if tail else ""))
            return head + "(" + ", ".join(parts) + ")"

        out = re.sub(
            r"(?is)(CREATE\s+(?:UNIQUE\s+)?INDEX\s+\w+\s+ON\s+\w+)\s*\(([^)]*)\)",
            _idx_cols, out)
        # TEXT 带字面量默认值在 MySQL 上直接建表失败（Error 1101），必须改写
        out = _fix_mysql_text_defaults(out)
        # TEXT 列参与行内 UNIQUE 索引时 MySQL 要求长度（Error 1170）
        out = _fix_mysql_text_index(out)
        # 独立 CREATE INDEX 引用 TEXT 列同样报 1170 → 加前缀长度
        out = _fix_mysql_index_statements(out)
        # MySQL 的 TEXT 上限 64KB，而 SQLite 的 TEXT 几乎无上限：预检结果这类
        # JSON 列实测超过 64KB 直接 1406 Data too long（数据搬不过去）。
        # 统一提升为 LONGTEXT（4GB），保证「源库能存的目标库也能存」。
        out = re.sub(r"(?i)\bTEXT\b", "LONGTEXT", out)
        return out
    return schema_sql


def _try_mysql_index_prefix(conn, stmt: str, err: Exception) -> bool:
    """MySQL 的 CREATE INDEX 若索引 TEXT 列会报 1170。

    先给该列加前缀长度重试（时间戳/短字段语义不变）；仍失败则放弃该索引
    并记日志——索引缺失只影响查询性能，不该阻断整个元数据库迁移。
    """
    try:
        if getattr(conn, "_conn", None) is None:
            return False
        if getattr(conn._conn, "_backend", "") != "mysql":
            return False
        msg = str(err)
        if "used in key specification" not in msg:
            return False
        if not stmt.lstrip().upper().startswith("CREATE INDEX"):
            return False
        m = re.search(r"column '([^']+)' used in key", msg)
        if not m:
            return False
        col = m.group(1)
        pat = re.compile(r"(?i)(\b`?%s`?\b)(\s*(?:ASC|DESC)?)(?=\s*[,)])"
                         % re.escape(col))
        new = pat.sub(lambda mm: mm.group(1) + "(191)" + mm.group(2), stmt, count=1)
        if new == stmt:
            return False
        cur = conn._raw.cursor()
        try:
            cur.execute(new)
            conn._raw.commit()
            return True
        except Exception:  # noqa: BLE001
            try:
                conn._raw.rollback()
            except Exception:  # noqa: BLE001
                pass
            return False
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        return False


def _fix_mysql_index_statements(schema: str) -> str:
    """给引用 TEXT 列的 ``CREATE INDEX`` 加前缀长度（MySQL 报 1170）。

    列定义在 CREATE TABLE 里，索引在另一条语句里，靠错误信息逐句修不了——
    这里在**整段 SCHEMA** 上做：某列在 schema 中被定义为 TEXT，则索引中
    该列写作 ``col(191)``。前缀长度只影响索引选择性（性能），不改数据语义；
    对时间戳这类固定短串列完全等价。
    """
    idx = re.compile(
        r"(?is)(\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r"\w+\s+ON\s+\w+\s*)\(([^)]*)\)")

    def _repl(m):
        head, cols = m.group(1), m.group(2)
        out_cols = []
        for raw_col in cols.split(","):
            s = raw_col.strip()
            name = re.sub(r"(?i)\s+(ASC|DESC)$", "", s).strip("`\"[] ")
            is_text = bool(name) and "(" not in s and re.search(
                r"(?i)\b`?%s`?\s+TEXT\b" % re.escape(name), schema)
            if is_text:
                tail = re.sub(r"(?is)^.*?\b%s\b" % re.escape(name), "", s)
                # 列名可能带反引号，替换后残留的 ` 必须去掉，否则拼出
                # "`col`(191)` DESC" 这种非法片段（实测 1064）
                tail = tail.replace("`", "").strip()
                out_cols.append("`%s`(191)%s" % (name, (" " + tail) if tail else ""))
            else:
                out_cols.append(s)
        return head + "(" + ", ".join(out_cols) + ")"

    return idx.sub(_repl, schema)


def _repair_mysql_ddl(ddl: str, err: str) -> tuple:
    """按 MySQL 的报错自动修正 DDL，返回 (新DDL, 是否修正过)。

    为什么用「报错驱动」而不是一次性静态转换：MySQL 的方言限制分散在
    索引长度、默认值合法性、保留字等多处，静态规则永远补不全（实测
    修完 TEXT 默认值又冒出 1170 索引长度、1067 非法默认值）。直接读
    MySQL 的错误信息做定点修正，定点且不会误伤其他语句。
    """
    m = re.search(r"column '([^']+)' used in key specification", err)
    if m:
        col = m.group(1)
        # 同样不做行首锚定：该列可能出现在表级 UNIQUE(...)/PRIMARY KEY(...) 中
        pat = re.compile(r"(?i)(\b`?%s`?\s+)TEXT\b" % re.escape(col))
        new = pat.sub(r"\1VARCHAR(191)", ddl, count=1)
        return new, new != ddl
    m = re.search(r"Invalid default value for '([^']+)'", err)
    if m:
        col = m.group(1)
        pat = re.compile(
            r"(?im)(`?%s`?\s+[A-Za-z]+(?:\(\d+\))?)(?:\s+NOT\s+NULL)?"
            r"\s+DEFAULT\s+[^,\n]+" % re.escape(col))
        new = pat.sub(r"\1", ddl, count=1)
        return new, new != ddl
    return ddl, False


def clone_schema_from_sqlite(src_conn, dst_conn, dst_backend: str) -> tuple:
    """按源 SQLite 的**实际表结构**在目标库建表（幂等）。返回 (created, failed)。

    为什么需要：部分表（runbooks / task_execution_queue / dr_sites /
    dr_inspections / dr_failover_candidates）的建表语句分散在业务模块里，
    模块被导入时才执行；迁移工具只调 init_schema，目标库就会缺这些表，
    切过去后对应功能直接报表不存在（2026-11-27 实测：6 张表缺失，迁移
    校验直接失败）。以源库结构为准补齐，保证「源库有什么表，目标库就有
    什么表」，不依赖各模块的建表时机。
    """
    created, failed = [], []
    # 每条 DDL 独立事务：PG 里某条建表失败后事务会进入 aborted 状态，
    # 后续语句全部报 "current transaction is aborted"，真实原因被掩盖，
    # 且会导致剩余 37 张表连锁失败（2026-11-27 实测）。
    raw_dst = getattr(dst_conn, "_raw", dst_conn)
    try:
        if hasattr(raw_dst, "autocommit"):
            raw_dst.autocommit = True      # 建表阶段保持自动提交，失败不污染后续
    except Exception:  # noqa: BLE001
        pass
    try:
        rows = src_conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'").fetchall()
    except Exception as exc:  # noqa: BLE001
        return created, [("*", "读取源库结构失败: %s" % str(exc)[:100])]
    for row in rows:
        try:
            name, sql = row[0], row[1]
        except Exception:  # noqa: BLE001
            continue
        if not sql:
            continue
        ddl = _translate_schema_ddl(sql, dst_backend)
        ok, last_msg = False, ""
        for _attempt in range(6):
            try:
                dst_conn.execute(ddl)
                dst_conn.commit()
                ok = True
                break
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                low = msg.lower()
                if "already exists" in low or "duplicate" in low:
                    ok = True               # 已存在 = 目标已就绪（幂等）
                    break
                last_msg = msg
                if dst_backend == "mysql":
                    ddl2, fixed = _repair_mysql_ddl(ddl, msg)
                    if fixed:
                        ddl = ddl2          # 按报错定点修正后重试
                        continue
                try:
                    dst_conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                break
        if ok:
            created.append(name)
        else:
            failed.append((name, last_msg[:140]))
    return created, failed


def switch_backend(cfg: dict, persist: bool = True) -> None:
    """切换运行时元数据库后端（热切换），并持久化到 meta_backend.json。"""
    backend = cfg.get("backend")
    if backend not in ("sqlite", "postgresql", "mysql"):
        raise ValueError(f"不支持的元数据库后端: {backend}")
    if backend != "sqlite":
        conn = open_backend_conn(cfg)  # 先验证可连通
        conn.close()
    _ACTIVE.clear()
    _ACTIVE.update({k: cfg.get(k, "") for k in
                    ("backend", "host", "port", "user", "password", "name")})
    if persist:
        import copy
        data = {k: _ACTIVE.get(k, "") for k in
                ("backend", "host", "port", "user", "password", "name")}
        if data["backend"] == "sqlite":
            config.META_BACKEND_FILE.unlink(missing_ok=True)
        else:
            data["password"] = encrypt_secret(data.get("password") or "")
            config.INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
            config.META_BACKEND_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def backend_status() -> dict:
    d = {k: _ACTIVE.get(k, "") for k in
         ("backend", "host", "port", "user", "name")}
    d["config_file"] = str(config.META_BACKEND_FILE) if config.META_BACKEND_FILE.exists() else ""
    return d

SCHEMA = """
CREATE TABLE IF NOT EXISTS backup_tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    biz_system      TEXT,
    db_type         TEXT NOT NULL,
    host            TEXT,
    port            INTEGER,
    username        TEXT,
    password        TEXT,
    db_name         TEXT,
    auth_mode       TEXT DEFAULT 'password',
    backup_type     TEXT DEFAULT 'full',
    backup_mode     TEXT DEFAULT 'logical',
    backup_transport TEXT DEFAULT 'auto',   -- auto|lan|lanfree（与库型正交的传输通道）
    schedule_type   TEXT DEFAULT 'none',
    cron_expr       TEXT,
    interval_minutes INTEGER,
    mixed_backup    INTEGER DEFAULT 0,          -- 0=单类型 1=混合（全量+增量）
    full_schedule_type   TEXT DEFAULT 'none', -- full/incremental 子调度类型
    full_schedule_expr   TEXT,                -- full 子调度表达式
    full_schedule_days   TEXT,                -- full 运行星期，逗号分隔 0(一)~6(日)，空=不限
    incremental_schedule_type TEXT DEFAULT 'none',
    incremental_schedule_expr   TEXT,
    incremental_schedule_days   TEXT,         -- incremental 运行星期，逗号分隔 0(一)~6(日)，空=不限
    bandwidth_limit  INTEGER DEFAULT 0,       -- 限速 KB/s，0=不限
    compress_level   INTEGER DEFAULT 0,       -- 压缩级别，0=跟随默认(_ZSTD_LEVEL)
    enabled         INTEGER DEFAULT 1,
    retention_days  INTEGER DEFAULT 30,
    retention_count INTEGER DEFAULT 50,
    storage_backend TEXT DEFAULT 'local',
    remote_host     TEXT,
    remote_port     INTEGER,
    remote_user     TEXT,
    remote_password TEXT,
    remote_path     TEXT,
    remote_key      TEXT,
    compress        INTEGER DEFAULT 1,
    extra_options   TEXT,
    demo_only       INTEGER DEFAULT 0,
    created_at      TEXT,
    updated_at      TEXT,
    last_run_at     TEXT,
    last_status     TEXT
);

CREATE TABLE IF NOT EXISTS protection_policies (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    level             TEXT NOT NULL DEFAULT 'general',   -- core | important | general
    rpo_target_min    INTEGER DEFAULT 0,                 -- RPO 目标（分钟），0 表示近实时
    rto_target_min    INTEGER DEFAULT 0,                 -- RTO 目标（分钟）
    backup_strategy   TEXT,                              -- JSON: 备份类型/模式/频率/并行度
    link_strategy     TEXT,                              -- JSON: 复制/容灾链路选择
    retention         TEXT,                              -- JSON: 保留/生命周期
    enabled           INTEGER DEFAULT 1,
    created_at        TEXT,
    updated_at        TEXT
);

CREATE TABLE IF NOT EXISTS restore_verify_policies (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id             INTEGER NOT NULL,
    name                TEXT,
    recovery_pool       TEXT DEFAULT '',                  -- 恢复池/恢复目录标识
    schedule_type       TEXT DEFAULT 'manual',            -- none | cron | interval | manual
    cron_expr           TEXT,
    interval_minutes    INTEGER,
    clone_retention_min INTEGER DEFAULT 30,               -- 克隆保留（分钟）
    auto_restore_test   INTEGER DEFAULT 1,                -- 1=无就绪副本时自动拉起一次恢复演练
    auto_test_timeout_min INTEGER DEFAULT 30,             -- 自动演练等待就绪上限（分钟）
    enabled             INTEGER DEFAULT 1,
    last_run_at         TEXT,
    last_status         TEXT,
    last_report_id      INTEGER,
    created_at          TEXT,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS restore_test_reports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    policy_id    INTEGER,
    task_id      INTEGER,
    record_id    INTEGER,                                 -- 基于哪次备份记录
    db_type      TEXT,
    status       TEXT,                                    -- running | success | failed
    duration_sec REAL,
    message      TEXT,
    cleaned      INTEGER DEFAULT 0,                       -- 测试克隆/临时文件是否已清理
    created_at   TEXT,
    finished_at  TEXT
);

CREATE TABLE IF NOT EXISTS db_monitor_metrics (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    db_type         TEXT NOT NULL DEFAULT 'mysql',
    host            TEXT NOT NULL DEFAULT '127.0.0.1',
    port            INTEGER DEFAULT 0,
    db_name         TEXT DEFAULT '',
    username        TEXT DEFAULT '',
    password_enc    TEXT DEFAULT '',                    -- 加密存储
    sql_text        TEXT NOT NULL,                      -- 自定义监控 SQL（第一行第一列为指标值）
    interval_min    INTEGER DEFAULT 5,                  -- 采集间隔（分钟）
    unit            TEXT DEFAULT '',                    -- 单位（连接数/QPS/MB...）
    enabled         INTEGER DEFAULT 1,
    last_run_at     TEXT,
    last_value      TEXT,
    last_error      TEXT,
    created_at      TEXT
);

CREATE TABLE IF NOT EXISTS db_monitor_points (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    metric_id       INTEGER NOT NULL,
    ts              TEXT NOT NULL,
    value_num       REAL,                               -- 数值（可画折线）
    value_text      TEXT                                -- 非数值指标原文
);
CREATE INDEX IF NOT EXISTS idx_dm_points ON db_monitor_points(metric_id, id);

CREATE TABLE IF NOT EXISTS data_compare_tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    source_db_type  TEXT,
    source_host     TEXT,
    source_port     INTEGER,
    source_username TEXT,
    source_password TEXT,                                 -- 加密存储
    source_database TEXT,
    source_schema   TEXT,                                 -- PG schema / Oracle owner
    target_db_type  TEXT,
    target_host     TEXT,
    target_port     INTEGER,
    target_username TEXT,
    target_password TEXT,                                 -- 加密存储
    target_database TEXT,
    target_schema   TEXT,
    tables          TEXT DEFAULT '[]',                    -- JSON 数组；空 = 两端交集
    enable_checksum INTEGER DEFAULT 0,                    -- 全表校验和（大表慎用）
    compare_level   TEXT DEFAULT 'standard',              -- quick | standard | deep（分层校验）
    sample_rows     INTEGER DEFAULT 100,                  -- 抽样行数
    force_pk_compare INTEGER DEFAULT 0,               -- 1=强制 PK 逐行比对数
    chunk_rows      INTEGER DEFAULT 500,                  -- PK 分块行数数
    chunk_threshold INTEGER DEFAULT 5000,                 -- 超过该行数走分块数
    schedule_type   TEXT DEFAULT 'manual',                -- none | cron | interval | manual
    cron_expr       TEXT,
    interval_minutes INTEGER,
    enabled         INTEGER DEFAULT 1,
    last_run_at     TEXT,
    last_status     TEXT,
    last_report_id  INTEGER,
    created_at      TEXT,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS data_compare_reports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER,
    status       TEXT,                                    -- running | success | failed
    duration_sec REAL,
    summary_json TEXT,                                    -- 汇总 KPI JSON
    tables_json  TEXT,                                    -- 逐表明细 JSON
    message      TEXT,
    created_at   TEXT,
    finished_at  TEXT
);

-- 调度器单实例租约（对标 Etcd 选主）：多实例接同一元数据库时只有 leader 注册定时任务
CREATE TABLE IF NOT EXISTS scheduler_leases (
    name          TEXT PRIMARY KEY,
    owner         TEXT,
    acquired_at   REAL,
    heartbeat_at  REAL,
    expires_at    REAL
);

CREATE TABLE IF NOT EXISTS backup_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       INTEGER,
    db_type       TEXT,
    backup_type   TEXT,
    backup_mode   TEXT,                          -- 备份方式：physical/logical/custom/hot_copy/file/object/vm/nas
    started_at    TEXT,
    finished_at   TEXT,
    duration_sec  REAL,
    status        TEXT,
    size_bytes    INTEGER DEFAULT 0,
    backup_path   TEXT,
    checksum      TEXT,
    is_simulated  INTEGER DEFAULT 0,
    message       TEXT,
    binlog_file   TEXT,
    binlog_pos    INTEGER,
    wal_lsn       TEXT,
    verified      INTEGER DEFAULT 0,
    verify_msg    TEXT,
    storage_tier  TEXT DEFAULT 'local',          -- local | minio | s3 | multi
    remote_copies TEXT,                          -- 远端副本清单(JSON)：[{target_id,type,name,object_key,size,checksum,at}]
    locked        INTEGER DEFAULT 0,             -- 保留锁定（不可变备份）
    locked_at     TEXT,
    retention_until TEXT,                        -- 锁到期时间（到期前禁止删除）
    write_protected INTEGER DEFAULT 0,           -- 产物文件 chmod 只读已生效
    checksum_verified_at TEXT,                   -- 最近一次完整性复检时间
    checksum_ok   INTEGER,                       -- 复检结果 1=一致 0=漂移
    lock_note     TEXT,                          -- 锁定/解锁操作者与原因
    security_level TEXT,                         -- 防勒索检测结论 clean/suspect/unknown
    security_checked_at TEXT,                    -- 最近一次安全检测时间
    security_detail TEXT,                        -- 检测逐项结果(JSON)
    quarantined   INTEGER DEFAULT 0,             -- 可疑产物逻辑隔离（禁止恢复/下载）
    fs_immutable  INTEGER DEFAULT 0,             -- 内核级 chattr +i 是否生效
    chunk_manifest_id TEXT                       -- 分块压缩存储清单（产物缺失时可回填）
);

CREATE TABLE IF NOT EXISTS restore_records (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER,
    record_id    INTEGER,
    target_host  TEXT,
    target_db    TEXT,
    started_at   TEXT,
    finished_at  TEXT,
    status       TEXT,
    message      TEXT,
    operator     TEXT,
    detail_log   TEXT,                           -- 恢复过程详细日志（stdout/stderr/各阶段说明）
    restored_tables     INTEGER,                 -- 实测：恢复后目标库表数
    restored_rows       INTEGER,                 -- 实测：恢复后目标库行数（统计估算值）
    restored_size_bytes INTEGER,                 -- 实测：恢复后目标库占用体积（字节）
    restored_measured_at TEXT,                   -- 实测时间
    restored_measure_note TEXT                   -- 实测口径说明 / 未采集原因
);

CREATE TABLE IF NOT EXISTS system_logs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT,
    level     TEXT,
    source    TEXT,
    message   TEXT,
    task_id   INTEGER,                            -- 关联任务（可空）
    record_id INTEGER,                            -- 关联备份记录（可空）
    detail    TEXT,                               -- 详细上下文（堆栈/完整命令/退出码等）
    log_path  TEXT                                -- 该次操作的操作日志文件路径
);

-- 索引放在 init_schema 迁移块中（先 ALTER 加列，再建索引）。
-- 原因：老库若没有 task_id/record_id 列，在 SCHEMA 里建索引会被 SQLite 解析失败，
-- 进而导致整个 executescript(SCHEMA) 抛错，平台启动不了。

CREATE TABLE IF NOT EXISTS ssh_hosts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    host_key    TEXT NOT NULL,
    db_type     TEXT DEFAULT '',          -- 服务的数据库类型（oracle/dameng/...）；空=通用 SSH 备份机
    hostname    TEXT,
    port        INTEGER DEFAULT 22,
    username    TEXT,
    password    TEXT,
    auth_type   TEXT DEFAULT 'password',
    private_key TEXT,
    os_type     TEXT DEFAULT 'linux',
    db_os_user  TEXT,                     -- 数据库软件的 OS 用户（oracle/dmdba/omm/kingbase 等）；空=按库型默认
    protected   INTEGER DEFAULT 0,        -- 受保护资源标记（P0-2）：1=禁止作为恢复/复制目标
    protected_note TEXT,                  -- 保护备注
    remark      TEXT,
    last_status TEXT,
    last_check_at TEXT,
    created_at  TEXT,
    updated_at  TEXT,
    -- 唯一性在「连接 + 数据库类型」粒度（FIX-2026-001 P2）：
    -- 同一 IP 的 Oracle 与达梦等多套数据库实例可各自纳管
    UNIQUE(host_key, db_type)
);

CREATE TABLE IF NOT EXISTS agent_hosts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    host_key    TEXT NOT NULL UNIQUE,      -- "agent@hostname:port"（与 ssh_hosts 主机关联键一致粒度）
    hostname    TEXT NOT NULL,
    port        INTEGER DEFAULT 8466,
    token       TEXT,                      -- 通道令牌（加密存储）
    transport   TEXT DEFAULT 'auto',       -- auto | agent | ssh（执行通道选择）
    db_type     TEXT DEFAULT '',           -- 服务的数据库类型；空=通用
    enabled     INTEGER DEFAULT 1,
    enc_algo    TEXT DEFAULT '',           -- 最近一次能力自报的加密算法
    agent_version TEXT DEFAULT '',
    capabilities TEXT,                     -- 能力矩阵 JSON（平台期望 vs Agent 自报比对结果）
    capabilities_at TEXT,                  -- 能力矩阵采集时间
    last_status TEXT,
    last_check_at TEXT,
    created_at  TEXT,
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS plugin_host_state (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    host_id       INTEGER,                  -- ssh_hosts.id；本机=0
    host_key      TEXT NOT NULL,            -- "user@hostname:port" 或 "local"
    plugin_id     TEXT NOT NULL,
    status        TEXT DEFAULT 'uninstalled', -- uninstalled|installing|installed|failed|manual|success_with_warn
    version       TEXT,                     -- 远端探测到的工具版本
    method        TEXT,                     -- package_manager|fallback_download|manual_only
    extract_dir   TEXT,                     -- 远端解压目录 /opt/backup_plugins/<pid>
    found_paths   TEXT,                     -- JSON {"xtrabackup": "/opt/.../bin/xtrabackup"}
    message       TEXT,
    installed_at  TEXT,
    updated_at    TEXT,
    UNIQUE(host_key, plugin_id)
);

CREATE TABLE IF NOT EXISTS sync_tasks (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT NOT NULL,
    source_type        TEXT DEFAULT 'managed',   -- managed(引用现有备份任务) | manual
    source_task_id     INTEGER,
    src_db_type        TEXT,
    src_host           TEXT,
    src_port           INTEGER,
    src_username       TEXT,
    src_password       TEXT,
    src_db_name        TEXT,
    src_schema         TEXT,                     -- 源 schema/database
    tgt_db_type        TEXT,
    tgt_host           TEXT,
    tgt_port           INTEGER,
    tgt_username       TEXT,
    tgt_password       TEXT,
    tgt_db_name        TEXT,
    tgt_schema         TEXT,                     -- 目标 schema/database
    source_table       TEXT,                     -- 源表名
    target_table       TEXT,                     -- 目标表名
    source_tables_list TEXT,                     -- JSON，多表时选中的表列表
    sync_mode          TEXT DEFAULT 'full',      -- full | incremental | realtime
    save_mode          TEXT DEFAULT 'append',    -- append | overwrite | upsert | create_if_not_exists
    column_mapping     TEXT,                     -- JSON 字段映射 [{source,target,type,expr}]
    field_ide          TEXT DEFAULT 'origin',    -- origin | upper | lower | camel | underscore
    incremental_column TEXT,                     -- 增量列
    incremental_value  TEXT,                     -- 增量起始值
    batch_size         INTEGER DEFAULT 1000,
    source_where       TEXT,                     -- where 过滤条件
    error_threshold    INTEGER DEFAULT 0,        -- 0=不容错，N=允许 N 条错误
    realtime_enabled   INTEGER DEFAULT 0,        -- 实时同步开关（预留 Flink CDC）
    flink_config       TEXT,                     -- JSON Flink CDC 配置
    realtime_watermark TEXT,                     -- 轮询实时同步持久化水位 JSON {"col":..,"value":..}
    type_mapping       TEXT,                     -- JSON 自定义源类型→目标类型（对标 KDTS）
    parallel_tables    INTEGER DEFAULT 1,        -- 多表并行迁移并行度（1=串行，上限 8）
    schedule_type      TEXT DEFAULT 'none',
    cron_expr          TEXT,
    interval_minutes   INTEGER,
    enabled            INTEGER DEFAULT 1,
    status             TEXT DEFAULT 'never',
    last_run_at        TEXT,
    last_status        TEXT,
    message            TEXT,
    created_at         TEXT,
    updated_at         TEXT
);

CREATE TABLE IF NOT EXISTS sync_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_task_id  INTEGER,
    started_at    TEXT,
    finished_at   TEXT,
    status        TEXT,
    rows_synced   INTEGER DEFAULT 0,
    read_rows     INTEGER DEFAULT 0,          -- 源端读取行数
    error_rows    INTEGER DEFAULT 0,          -- 失败/跳过行数
    watermark     TEXT,                       -- 本次运行结束时的水位
    message       TEXT
);

CREATE TABLE IF NOT EXISTS inspection_records (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      INTEGER,
    task_name    TEXT,
    db_type      TEXT,
    started_at   TEXT,
    finished_at  TEXT,
    status       TEXT,        -- pass | warn | fail
    detail       TEXT,
    triggered_by TEXT
);

CREATE TABLE IF NOT EXISTS system_config (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE TABLE IF NOT EXISTS storage_targets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    type            TEXT NOT NULL DEFAULT 'local',   -- local | minio | s3
    tier            INTEGER DEFAULT 1,                -- 1=本地 2=MinIO热数据 3=S3冷数据
    endpoint        TEXT,                             -- MinIO/S3 的 endpoint URL（本地存储时为路径）
    access_key      TEXT,
    secret_key      TEXT,                             -- 加密存储
    bucket          TEXT,
    region          TEXT,
    prefix          TEXT DEFAULT '',
    enabled         INTEGER DEFAULT 1,
    is_default      INTEGER DEFAULT 0,               -- 同 tier 内的默认目标
    last_error      TEXT,
    last_test_at    TEXT,
    extra_options   TEXT,                             -- JSON: skip_tls, path_style 等
    remark          TEXT,
    created_at      TEXT,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS deployments (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    db_type           TEXT NOT NULL,
    host_id           INTEGER,                       -- 纳管主机模式
    direct_host       TEXT,                          -- 直接输入：IP
    direct_port       INTEGER DEFAULT 22,            -- 直接输入：SSH 端口
    direct_user       TEXT DEFAULT 'root',            -- 直接输入：SSH 用户
    direct_password   TEXT,                          -- 直接输入：SSH 密码
    package_path      TEXT,
    base_dir          TEXT,
    data_dir          TEXT,
    port              INTEGER,
    password          TEXT,                          -- 数据库管理员密码
    config_json       TEXT,
    status            TEXT DEFAULT 'pending',
    progress_pct      INTEGER DEFAULT 0,
    log_output        TEXT,
    created_at        TEXT,
    started_at        TEXT,
    finished_at       TEXT
);

CREATE TABLE IF NOT EXISTS vdb_instances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    source_record_id INTEGER,
    task_id         INTEGER,
    db_type         TEXT,
    port            INTEGER,
    host            TEXT,
    database_name   TEXT,
    username        TEXT,
    password        TEXT,
    status          TEXT DEFAULT 'creating',
    created_at      TEXT,
    expires_at      TEXT,
    last_used_at    TEXT,
    note            TEXT
);

CREATE TABLE IF NOT EXISTS vdb_snapshots (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    clone_request_id    INTEGER NOT NULL,
    vdb_instance_id     INTEGER,
    name                TEXT NOT NULL,
    snap_kind           TEXT DEFAULT 'logical',
    parent_snapshot_id  INTEGER,
    backup_path         TEXT,
    size_bytes          INTEGER DEFAULT 0,
    checksum            TEXT,
    table_count         INTEGER DEFAULT 0,
    row_count           INTEGER DEFAULT 0,
    status              TEXT DEFAULT 'creating',
    note                TEXT,
    created_at          TEXT,
    created_by          TEXT,
    deleted_at          TEXT
);

CREATE INDEX IF NOT EXISTS idx_vdb_snapshots_req
    ON vdb_snapshots(clone_request_id);

CREATE TABLE IF NOT EXISTS drills (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    task_id         INTEGER,
    drill_type      TEXT DEFAULT 'full_recovery',
    scenario        TEXT,
    scheduled_at    TEXT,
    started_at      TEXT,
    finished_at     TEXT,
    status          TEXT DEFAULT 'pending',
    rto_actual_sec  REAL,
    rpo_actual_sec  REAL,
    score           INTEGER,
    issues_found    TEXT,
    notes           TEXT,
    report          TEXT,
    triggered_by    TEXT,
    created_at      TEXT,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS backup_sets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER,                         -- 关联备份任务
    record_id       INTEGER,                         -- 关联备份记录
    set_type        TEXT DEFAULT 'full',             -- full | incremental | synthetic_full
    storage_tier    INTEGER DEFAULT 1,               -- 1=L1本地 2=L2热数据 3=L3冷数据
    object_key      TEXT,                            -- 对象键名 / 本地路径
    parent_set_id   INTEGER,                         -- 增量链 / 合成全量链头
    verified        INTEGER DEFAULT 0,
    size_bytes      INTEGER DEFAULT 0,
    dedup_saved_bytes INTEGER DEFAULT 0,             -- 对象级去重累计节省量
    checksum        TEXT,                            -- 去重哈希(sha256)
    created_at      TEXT
);

-- ① PIT 恢复点日志（Recovery Journal）—— 准 CDP 的核心索引
CREATE TABLE IF NOT EXISTS recovery_journal (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id        INTEGER NOT NULL,                  -- → backup_tasks.id
    record_id      INTEGER,                           -- → backup_records.id（可空，日志段默认不建 record）
    set_id         INTEGER,                           -- → backup_sets.id（上云后回填）
    parent_rp_id   INTEGER,                           -- 增量链父节点；NULL = 链头（base-full）
    rp_kind        TEXT NOT NULL DEFAULT 'file-inc',  -- base-full | file-inc | db-log | db-full
    rp_type        TEXT DEFAULT 'incremental',        -- full | incremental | log-segment
    pit_at         TEXT NOT NULL,                     -- 恢复点时刻 ISO8601（db.now_iso()）
    pit_seq        INTEGER DEFAULT 0,                 -- 同秒内序号，与 pit_at 共同唯一定位
    consistency    TEXT DEFAULT 'crash',              -- crash | fs | app
    binlog_file    TEXT,                              -- DB：起始 binlog 文件名
    binlog_pos     INTEGER,                           -- DB：起始位点
    binlog_end_file TEXT,                             -- DB：结束 binlog 文件名（段末）
    binlog_end_pos INTEGER,
    wal_lsn        TEXT,                              -- PG：起始 LSN
    wal_end_lsn    TEXT,                              -- PG：结束 LSN
    file_set_key   TEXT,                              -- File：源配置指纹
    changed_files  INTEGER DEFAULT 0,
    deleted_files  INTEGER DEFAULT 0,
    storage_tier   INTEGER DEFAULT 1,                 -- 1=本地 2=MinIO 3=S3
    object_key     TEXT NOT NULL,                     -- 本地绝对路径 或 对象键
    bundle_key     TEXT,                              -- 聚合上云后所属 bundle 的 object_key
    size_bytes     INTEGER DEFAULT 0,
    checksum       TEXT,                              -- sha256（db.sha256_file）
    verified       INTEGER DEFAULT 0,
    verify_msg     TEXT,
    is_simulated   INTEGER DEFAULT 0,
    message        TEXT,
    expires_at     TEXT,                              -- 保留策略到期时间
    created_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_rj_task_time ON recovery_journal(task_id, pit_at DESC);
CREATE INDEX IF NOT EXISTS idx_rj_kind      ON recovery_journal(task_id, rp_kind, pit_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_rj_obj ON recovery_journal(task_id, object_key);

CREATE TABLE IF NOT EXISTS rt_capture_state (
    task_id            INTEGER PRIMARY KEY,           -- → backup_tasks.id
    capture_kind       TEXT,                          -- db-log | file
    engine             TEXT,                          -- mysql | mariadb | postgresql | file
    daemon_status      TEXT DEFAULT 'stopped',        -- stopped|starting|running|degraded|failed
    degrade_reason     TEXT,
    pid                INTEGER,                       -- DB 守护子进程 pid（file 为 NULL）
    watcher_impl       TEXT,                          -- polling | watchdog（file 专用）
    last_heartbeat_at  TEXT,
    last_capture_at    TEXT,                          -- 最近一次成功捕获
    last_rp_at         TEXT,                          -- 最近一个 journal 恢复点时刻
    last_binlog_file   TEXT,
    last_binlog_pos    INTEGER,
    last_wal_lsn       TEXT,
    source_pos_at      TEXT,                          -- 最近一次探测到的源端位点时刻
    lag_sec            INTEGER DEFAULT 0,             -- 捕获延迟
    rpo_actual_sec     INTEGER DEFAULT 0,             -- now - last_rp_at
    health             TEXT DEFAULT 'unknown',        -- green | yellow | red | unknown
    consecutive_fail   INTEGER DEFAULT 0,
    restart_count      INTEGER DEFAULT 0,
    bytes_today        INTEGER DEFAULT 0,
    rp_count_today     INTEGER DEFAULT 0,
    last_error         TEXT,
    updated_at         TEXT
);

CREATE TABLE IF NOT EXISTS migration_plans (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id                  INTEGER,                 -- 目标备份任务（迁移源端生产库）
    stage                    TEXT DEFAULT 'pre',       -- pre | mid | post
    golden_backup_record_id  INTEGER,                 -- 黄金回退点（pre 阶段的全量备份记录）
    verified                 INTEGER DEFAULT 0,       -- 黄金点恢复校验是否通过
    old_retention_days       INTEGER,                 -- 旧系统备份保留天数（post 阶段设置）
    note                     TEXT,
    status                   TEXT DEFAULT 'created',  -- created | pre | mid | post | done
    created_at               TEXT,
    updated_at               TEXT
);

-- 一站式数据迁移计划（DTS 对标：预检查 → 结构迁移 → 全量迁移 → 数据校验 → 报告）
CREATE TABLE IF NOT EXISTS db_migration_plans (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    src_db_type    TEXT NOT NULL,
    src_host       TEXT NOT NULL,
    src_port       INTEGER,
    src_username   TEXT,
    src_password   TEXT,                     -- 加密存储
    src_db_name    TEXT NOT NULL,
    src_schema     TEXT,                     -- 源 schema（Oracle/达梦：schema 即用户；缺省用 src_username）
    tgt_db_type    TEXT NOT NULL,
    tgt_host       TEXT NOT NULL,
    tgt_port       INTEGER,
    tgt_username   TEXT,
    tgt_password   TEXT,                     -- 加密存储
    tgt_db_name    TEXT NOT NULL,
    tgt_schema     TEXT,                     -- 目标 schema（Oracle/达梦；缺省用 tgt_username）
    -- 迁移内容开关：structure(结构) / full(全量) / verify(校验)，JSON 数组
    migrate_types  TEXT DEFAULT '["structure","full","verify"]',
    status         TEXT DEFAULT 'created',   -- created|checking|migrating|verifying|completed|failed
    current_phase  TEXT,                     -- 当前阶段名
    phases_json    TEXT,                     -- 各阶段结果明细（JSON）
    error_msg      TEXT,                     -- 失败原因
    note           TEXT,
    verify_sample_rows INTEGER DEFAULT 100,  -- 校验阶段抽样内容比对行数（0=关闭）
    created_at     TEXT,
    updated_at     TEXT,
    finished_at    TEXT
);

-- 行级 CDC 捕获流（Debezium/Canal 对标：行级变更捕获底座）
-- 用途：① CDC 实时备份（CDP，任意时间点回滚/重放）② 增量迁移 ③ 实时同步
CREATE TABLE IF NOT EXISTS cdc_streams (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    db_type        TEXT NOT NULL,               -- mysql | mariadb | postgresql
    host           TEXT NOT NULL,
    port           INTEGER,
    username       TEXT,
    password       TEXT,                        -- 加密存储
    db_name        TEXT,
    purpose        TEXT DEFAULT 'cdp',          -- cdp(实时备份) | migration(增量迁移) | sync(实时同步)
    ref_id         INTEGER,                     -- 关联 id（迁移计划 id / 同步任务 id / 备份任务 id）
    include_tables TEXT,                        -- 只包含（逗号分隔，空=全部）
    exclude_tables TEXT,                        -- 排除（逗号分隔）
    position_json  TEXT,                        -- 续传位点 {"file","pos"} / {"lsn"}
    status         TEXT DEFAULT 'stopped',      -- stopped | running | error
    pid            INTEGER,
    events_total   INTEGER DEFAULT 0,
    last_event_at  TEXT,
    last_error     TEXT,
    created_at     TEXT,
    updated_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_cdc_streams_status ON cdc_streams(status);

-- 行级变更事件（前后镜像 + 主键 + 位点）
CREATE TABLE IF NOT EXISTS cdc_events (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_id      INTEGER NOT NULL,
    op             TEXT,                        -- INSERT | UPDATE | DELETE | DDL
    schema_name    TEXT,
    table_name     TEXT,
    event_time     TEXT,                        -- 源端事务时间
    position       TEXT,                        -- binlog file:pos / LSN / SCN
    pk_json        TEXT,                        -- 主键值
    before_json    TEXT,                        -- 前镜像
    after_json     TEXT,                        -- 后镜像
    before_partial INTEGER DEFAULT 0,           -- 前镜像不完整（如 PG 未开 REPLICA IDENTITY FULL）
    sql_text       TEXT,                        -- LogMiner 等 SQL 级事件的原语句（redo）
    sql_undo       TEXT,                        -- SQL 级事件的撤销语句（Oracle/达梦 SQL_UNDO）
    applied        INTEGER DEFAULT 0,           -- 增量同步/迁移是否已投递到目标
    created_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_cdc_events_stream ON cdc_events(stream_id, id);
CREATE INDEX IF NOT EXISTS idx_cdc_events_time   ON cdc_events(stream_id, event_time);

-- 外部 API 调用令牌（Bearer Token，哈希存储，支持吊销）
CREATE TABLE IF NOT EXISTS api_tokens (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    token_hash    TEXT NOT NULL UNIQUE,      -- sha256(明文令牌)，明文只在创建时展示一次
    created_by    TEXT,
    created_at    TEXT,
    last_used_at  TEXT,
    last_since    TEXT DEFAULT '',           -- /api/v1/logs 拉取水位（每 Token 独立，自动续传）
    revoked       INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS clone_requests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source_record_id INTEGER,                         -- 克隆源备份记录
    target_env     TEXT NOT NULL,                    -- 目标环境（test / dev / staging ...）
    target_host    TEXT DEFAULT '127.0.0.1',          -- 目标主机（克隆库拉起位置，可为远程机器 IP）
    target_password TEXT,                            -- 目标实例 root/管理员密码（加密存储，可空=沿用源任务密码）
    status         TEXT DEFAULT 'pending',            -- pending|approved|rejected|creating|ready|expired|deleted
    purpose        TEXT DEFAULT 'test',               -- test|dev|staging|emergency（B3 应急接管）
    databases      TEXT,                              -- 整实例克隆的库白名单（JSON 数组；空=全部库）
    itsm_ticket_id INTEGER,                          -- 关联的 ITSM 工单
    requested_by   TEXT,
    approved_by    TEXT,
    expires_at     TEXT,                             -- 自动销毁到期时间
    vdb_instance_id INTEGER,                         -- 拉起的 VDB 实例 id
    data_size_bytes INTEGER DEFAULT 0,               -- 克隆完成后实测的目标库数据量
    data_tables    INTEGER DEFAULT 0,                -- 实测表数
    data_rows      INTEGER DEFAULT 0,                -- 实测行数
    data_measured_at TEXT,                          -- 数据量实测时间
    data_note      TEXT,                            -- 实测口径/未采到原因
    note           TEXT,
    created_at     TEXT,
    updated_at     TEXT
);

CREATE TABLE IF NOT EXISTS hetero_jobs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    src_db_type    TEXT NOT NULL,                    -- 源库类型（如 oracle）
    dst_db_type    TEXT NOT NULL,                    -- 目标分布式库类型（kingbase/dameng/mysql）
    src_record_id  INTEGER,                          -- 源备份记录
    status         TEXT DEFAULT 'pending',           -- pending | running | done | failed
    result_path    TEXT,                             -- 转换产物路径
    note           TEXT,
    created_at     TEXT,
    updated_at     TEXT
);

CREATE TABLE IF NOT EXISTS backup_objects (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id   INTEGER NOT NULL,                 -- 所属备份记录
    obj_type    TEXT DEFAULT 'TABLE',             -- TABLE | VIEW | DATABASE
    obj_name    TEXT NOT NULL,                    -- 对象名
    schema      TEXT,                             -- 所属 schema/database
    created_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_backup_objects_rec ON backup_objects(record_id);

CREATE TABLE IF NOT EXISTS itsm_tickets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    system      TEXT NOT NULL DEFAULT 'internal',    -- internal | dingtalk | servicenow
    ticket_no   TEXT,                                -- 外部系统工单号
    ref_type    TEXT,                                -- clone | migration | drill
    ref_id      INTEGER,                             -- 关联对象 id
    status      TEXT DEFAULT 'open',                 -- open | approved | rejected | closed
    payload     TEXT,                                -- 审批/工单详情（JSON）
    created_at  TEXT,
    updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS disaster_links (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT NOT NULL,
    primary_site            TEXT,                              -- 主站点（标识/地址）
    dr_site                 TEXT,                              -- 备站点（标识/地址）
    primary_region          TEXT DEFAULT '',                   -- 主站点地域 JSON {"city","lat","lon"}（地图定位）
    dr_region               TEXT DEFAULT '',                   -- 备站点地域 JSON（地图定位）
    status                  TEXT DEFAULT 'standby',           -- active | standby | filling | broken
    route_policy            TEXT,                              -- JSON: 多专线配置 [{provider, endpoint, priority, enabled}]
    last_consistency_check  TEXT,                             -- 最近一次一致性校验时间
    consistency_result      TEXT,                             -- pass | warn | fail | NULL
    note                    TEXT,
    created_at              TEXT,
    updated_at              TEXT,
    enabled                 INTEGER DEFAULT 1,
    source_kind             TEXT DEFAULT 'manual',            -- sync_task | rt_task | manual
    source_id               INTEGER                            -- 源任务 id（manual 时为空）
);

CREATE TABLE IF NOT EXISTS alert_predictions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    metric        TEXT NOT NULL,                        -- backup_fail | storage_full | link_degraded | drill_overdue | rpo_breach
    risk_score    REAL DEFAULT 0,                       -- 0-100
    risk_level    TEXT DEFAULT 'low',                   -- low | medium | high | critical
    predicted_at  TEXT,
    actual_at     TEXT,                                 -- 是否真的发生了
    resolved_at   TEXT,                                 -- 处置完成时间
    details       TEXT,                                 -- JSON: 额外上下文（机器可读原始指标）
    predicted_content TEXT,                             -- 人类可读的预测结论（"预测未来 30 天内 …"）
    basis         TEXT,                                 -- JSON: 人类可读依据因子列表 ["近30天失败率 40%（≥阈值20%）", ...]
    created_at    TEXT
);

CREATE TABLE IF NOT EXISTS anonymized_exports (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    source_record_id  INTEGER NOT NULL,                -- 来源备份记录 id
    columns           TEXT,                            -- JSON: 导出的列名列表
    mask_rules        TEXT,                            -- JSON: 各列脱敏规则 {col: rule}
    file_path         TEXT NOT NULL,                   -- 生成的脱敏文件（CSV）路径
    row_count         INTEGER DEFAULT 0,               -- 导出（脱敏后）行数
    note              TEXT,
    created_at        TEXT
);

-- 敏感数据扫描结果（数据价值挖掘：发现与分级）
-- 设计约束：本表**只存脱敏样例与统计值，绝不落原始敏感值**。
CREATE TABLE IF NOT EXISTS data_scan_results (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER,                            -- → backup_tasks.id（可空）
    record_id       INTEGER,                            -- → backup_records.id（可空）
    path            TEXT,                               -- 被扫描的备份产物路径
    size_bytes      INTEGER DEFAULT 0,
    scanned_chars   INTEGER DEFAULT 0,
    max_level       INTEGER DEFAULT 0,                  -- 1~4（GB/T 43697-2024 分级）
    risk_score      INTEGER DEFAULT 0,                  -- 0~100
    hit_count       INTEGER DEFAULT 0,                  -- 命中的敏感值总数
    findings        TEXT,                               -- JSON: 按类型聚合（仅脱敏样例）
    scannable       INTEGER DEFAULT 1,                  -- 0=不可扫（二进制/文件缺失）
    reason          TEXT,
    scanned_at      TEXT,
    scanned_by      TEXT                                -- 操作人
);
CREATE INDEX IF NOT EXISTS idx_dsr_task ON data_scan_results(task_id, scanned_at DESC);
CREATE INDEX IF NOT EXISTS idx_dsr_record ON data_scan_results(record_id);

-- ========== 准 CDP 实时备份（Phase RT）==========

-- ③ 实时备份任务扩展（与 backup_tasks 1:1 关联）
CREATE TABLE IF NOT EXISTS rt_tasks (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id                 INTEGER NOT NULL UNIQUE,          -- → backup_tasks.id
    rt_mode                 TEXT NOT NULL DEFAULT 'file_polling', -- file_polling | db_cdc | mixed
    capture_interval        INTEGER DEFAULT 180,             -- 秒，文件捕获间隔
    db_log_retention_days   INTEGER DEFAULT 7,
    file_inc_retention_days INTEGER DEFAULT 30,
    db_flush_interval       INTEGER DEFAULT 300,             -- 秒，FLUSH BINARY LOGS 间隔
    is_running              INTEGER DEFAULT 0,               -- 守护进程是否在运行
    last_tick_at            TEXT,
    health_status           TEXT DEFAULT 'unknown',          -- healthy | degraded | stopped | unknown
    rpo_current_seconds     INTEGER DEFAULT -1,              -- -1 表示未测量
    disk_quota_gb           INTEGER DEFAULT 200,
    created_at              TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at              TEXT DEFAULT CURRENT_TIMESTAMP
);

-- ④ 日志仓库目录管理（每任务一行）
CREATE TABLE IF NOT EXISTS log_repository (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL,
    repo_root       TEXT NOT NULL,                          -- 日志仓库根路径
    db_log_dir      TEXT,                                  -- DB 日志子目录
    file_inc_dir    TEXT,                                  -- 文件增量子目录
    current_size_bytes INTEGER DEFAULT 0,
    quota_bytes     INTEGER DEFAULT 214748364800,           -- 200GB
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

-- ========== AI 智能助手会话与消息 ==========
CREATE TABLE IF NOT EXISTS ai_sessions (
    id              TEXT PRIMARY KEY,                       -- UUID
    title           TEXT DEFAULT '新对话',                  -- 首条消息摘要生成
    created_at      TEXT NOT NULL,                          -- ISO 8601
    updated_at      TEXT NOT NULL,
    message_count   INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ai_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      TEXT NOT NULL REFERENCES ai_sessions(id),
    role            TEXT NOT NULL,                          -- user / assistant / tool / system
    content         TEXT,                                   -- 消息文本
    tool_calls      TEXT,                                   -- JSON: [{name, args}]
    tool_name       TEXT,                                   -- 单次工具名（便于查询）
    tool_result     TEXT,                                   -- JSON: 工具返回结果
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ai_messages_session
    ON ai_messages(session_id, created_at);

-- 数据库适配器（可插拔数据库类型）：界面新增一种数据库后即可用于备份/恢复。
-- 适配器用「脚本模板 + 能力声明」描述一种数据库，运行时动态注册为引擎。
-- 内置类型（mysql/oracle/...）不落此表，由代码注册；本表只存用户新增的适配器。
CREATE TABLE IF NOT EXISTS db_adapters (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    db_type                     TEXT NOT NULL UNIQUE,   -- 类型键（任务/同步引用）
    display_name                TEXT NOT NULL,          -- 界面展示名
    category                    TEXT DEFAULT 'custom',  -- relational/nosql/file/custom
    default_port                INTEGER,
    icon                        TEXT DEFAULT 'bi-box-seam',
    description                 TEXT DEFAULT '',
    enabled                     INTEGER DEFAULT 1,
    -- 能力声明（JSON）
    backup_modes                TEXT DEFAULT '["logical"]',
    supports_incremental        INTEGER DEFAULT 0,
    supports_full_instance      INTEGER DEFAULT 0,
    supports_sync               INTEGER DEFAULT 0,
    -- 远端客户端工具（JSON 数组，如 ["dmexp"]）；skip_client_check=1 时仅提示不拦截
    client_tools                TEXT DEFAULT '[]',
    skip_client_check           INTEGER DEFAULT 0,
    -- 脚本模板（bash，在数据库服务器上以 root 执行，注入 PLATFORM_* 环境变量）
    script_backup_full          TEXT DEFAULT '',
    script_backup_incremental   TEXT DEFAULT '',
    script_backup_full_instance TEXT DEFAULT '',
    script_restore              TEXT DEFAULT '',
    script_verify               TEXT DEFAULT '',
    script_list_dbs             TEXT DEFAULT '',
    script_test_conn            TEXT DEFAULT '',
    -- 运行参数
    artifact_dir                TEXT DEFAULT '',        -- 远端产物目录（空=平台默认临时目录）
    timeout_sec                 INTEGER DEFAULT 7200,
    params                      TEXT DEFAULT '{}',      -- JSON：工具路径等，注入 PLATFORM_PARAM_<KEY>
    -- 元信息
    builtin                     INTEGER DEFAULT 0,
    created_by                  TEXT,
    created_at                  TEXT,
    updated_at                  TEXT
);

CREATE INDEX IF NOT EXISTS idx_db_adapters_enabled ON db_adapters(enabled, db_type);

-- ========== 虚拟机备份（core/vm 子系统）==========
-- 设计取向：把「虚拟机」伪装成一种受保护对象，但复用平台的任务调度、
-- 备份记录、备份集链、存储分层、生命周期与告警，不新建平行的调度体系。

-- ① 纳管的虚拟化平台（PVE / vCenter / KVM 宿主机 / ESXi / Hyper-V）
CREATE TABLE IF NOT EXISTS vm_hypervisors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    provider      TEXT NOT NULL,          -- pve | libvirt_ssh | esxi_ssh | hyperv_ssh
    endpoint      TEXT NOT NULL,          -- https://pve01:8006 / root@kvm01 / 10.0.0.5
    username      TEXT,
    password      TEXT,                   -- db.encrypt_secret 加密存储
    token_id      TEXT,                   -- PVE API Token 模式
    token_secret  TEXT,                   -- 加密存储
    verify_ssl    INTEGER DEFAULT 0,
    extra_config  TEXT,                   -- JSON：uri/storage/work_dir/ssh/isolate_network...
    status        TEXT DEFAULT 'unknown', -- online | offline | error | unknown
    version       TEXT,
    last_check_at TEXT,
    created_at    TEXT,
    updated_at    TEXT
);

-- ② 受保护的虚拟机（一台 VM 一行，关联 backup_tasks 复用调度/记录/告警）
CREATE TABLE IF NOT EXISTS vm_protected (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    hypervisor_id    INTEGER NOT NULL,
    task_id          INTEGER,             -- → backup_tasks.id（db_type='vm'）
    vm_ref           TEXT NOT NULL,       -- PVE:vmid / libvirt:UUID / ESXi:vmid / Hyper-V:VMId
    vm_name          TEXT,
    node             TEXT,                -- PVE 节点 / 宿主机
    guest_os         TEXT,
    power_state      TEXT,
    disk_count       INTEGER DEFAULT 0,
    total_size_bytes INTEGER DEFAULT 0,
    enabled          INTEGER DEFAULT 1,
    backup_interval_min INTEGER DEFAULT 1440,  -- 备份间隔（分钟），准 CDP 可设 5~60
    consistency      TEXT DEFAULT 'crash',     -- crash | fs | app
    rpo_target_min   INTEGER DEFAULT 1440,     -- RPO 目标，超限告警（Rubrik SLA 思路）
    retention_days   INTEGER DEFAULT 30,
    retention_count  INTEGER DEFAULT 60,
    last_change_token TEXT,               -- CBT / dirty bitmap / checkpoint 位点
    last_rp_at       TEXT,
    last_status      TEXT,
    last_message     TEXT,
    extra_config     TEXT,                -- JSON
    created_at       TEXT,
    updated_at       TEXT,
    UNIQUE(hypervisor_id, vm_ref)
);

-- ③ 恢复点（PIT）：虚拟机备份的核心资产
CREATE TABLE IF NOT EXISTS vm_recovery_points (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    vm_id         INTEGER NOT NULL,       -- → vm_protected.id
    task_id       INTEGER,                -- → backup_tasks.id
    record_id     INTEGER,                -- → backup_records.id
    set_id        INTEGER,                -- → backup_sets.id
    parent_rp_id  INTEGER,                -- 增量链父节点；NULL 表示全量
    rp_type       TEXT DEFAULT 'full',    -- full | incremental | synthetic_full
    pit_at        TEXT NOT NULL,          -- 恢复点时刻（ISO8601 本地时间）
    consistency   TEXT DEFAULT 'crash',
    change_token  TEXT,                   -- 本次结束后的变更跟踪位点
    parent_token  TEXT,
    artifact_path TEXT,                   -- 平台侧落盘路径
    remote_path   TEXT,                   -- 数据源侧原始路径（排障用）
    size_bytes    INTEGER DEFAULT 0,
    checksum      TEXT,
    duration_sec  REAL DEFAULT 0,
    verified      INTEGER DEFAULT 0,      -- SureBackup 式自动恢复验证结果
    verify_msg    TEXT,
    is_simulated  INTEGER DEFAULT 0,
    expires_at    TEXT,
    created_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_vm_rp_vm_time ON vm_recovery_points(vm_id, pit_at DESC);
CREATE INDEX IF NOT EXISTS idx_vm_rp_task ON vm_recovery_points(task_id);

-- ④ 虚拟机作业（还原 / 克隆 / 自动恢复验证 / 到期销毁）
CREATE TABLE IF NOT EXISTS vm_jobs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    vm_id          INTEGER,               -- → vm_protected.id
    rp_id          INTEGER,               -- → vm_recovery_points.id
    mode           TEXT NOT NULL,         -- restore_in_place | clone | verify | delete
    target_node    TEXT,
    target_name    TEXT,
    target_ref     TEXT,                  -- 新建/操作后的对象标识
    isolate_network INTEGER DEFAULT 1,
    auto_start     INTEGER DEFAULT 1,
    live           INTEGER DEFAULT 0,     -- 即时恢复
    ttl_hours      INTEGER DEFAULT 0,     -- >0：到期自动销毁（演练克隆）
    status         TEXT DEFAULT 'pending',-- pending|running|ready|failed|expired|deleted
    progress       INTEGER DEFAULT 0,
    result_json    TEXT,                  -- JSON：检查结果 / 错误信息 / 新 VM 信息
    message        TEXT,
    operator       TEXT,
    started_at     TEXT,
    finished_at    TEXT,
    expires_at     TEXT,
    created_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_vm_jobs_status ON vm_jobs(status);
CREATE INDEX IF NOT EXISTS idx_vm_jobs_vm ON vm_jobs(vm_id);

-- ========== 网络设备备份（core/netdev 子系统）==========
-- 凭据/令牌管理（交换机、路由器常用账号密码集中统一管理）
CREATE TABLE IF NOT EXISTS netdev_tokens (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,                      -- 令牌名称（如：核心机房华为交换机统一凭据）
    auth_mode           TEXT DEFAULT 'password',            -- password | key
    username            TEXT NOT NULL,
    password            TEXT,                               -- db.encrypt_secret 加密存储
    enable_password     TEXT,                               -- 特权/super 密码，加密存储
    private_key         TEXT,
    remark              TEXT DEFAULT '',
    created_at          TEXT,
    updated_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_netdev_tokens_name ON netdev_tokens(name);

-- 交换机、路由器等网络设备纳管与配置备份（SSH / 远程 FTP）
CREATE TABLE IF NOT EXISTS netdev_devices (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    device_type         TEXT NOT NULL DEFAULT 'switch',     -- switch | router | firewall | other
    vendor              TEXT DEFAULT 'general',             -- huawei | h3c | cisco | ruijie | juniper | linux | custom
    host                TEXT NOT NULL,
    port                INTEGER DEFAULT 22,
    token_id            INTEGER,                            -- 关联的凭据令牌 netdev_tokens.id（可选）
    username            TEXT NOT NULL,
    password            TEXT,                               -- db.encrypt_secret 加密存储
    auth_mode           TEXT DEFAULT 'password',            -- password | key
    private_key         TEXT,
    enable_password     TEXT,                               -- 特权/super 密码，加密存储
    backup_commands     TEXT DEFAULT 'display current-configuration', -- 自定义备份指令（换行分隔）
    init_commands       TEXT DEFAULT 'screen-length 0 temporary',     -- 交互前置指令（如禁用分页）
    target_type         TEXT DEFAULT 'local',               -- local | ftp
    target_path         TEXT DEFAULT '',                    -- 本地备份目标路径
    ftp_host            TEXT DEFAULT '',
    ftp_port            INTEGER DEFAULT 21,
    ftp_user            TEXT DEFAULT '',
    ftp_password        TEXT DEFAULT '',                    -- 加密存储
    ftp_path            TEXT DEFAULT '/',                   -- FTP 远程路径
    status              TEXT DEFAULT 'untested',            -- connected | disconnected | untested
    last_status_msg     TEXT DEFAULT '',
    last_check_at       TEXT,
    last_backup_at      TEXT,
    last_backup_status  TEXT,                               -- success | failed
    schedule_enabled    INTEGER DEFAULT 0,                  -- 定时自动备份开关：0=关闭 1=开启
    schedule_type       TEXT DEFAULT 'none',                -- none | daily | cron | interval
    schedule_expr       TEXT DEFAULT '02:00',               -- 每天指定时间(02:00) 或 cron(0 2 * * *)
    last_scheduled_run  TEXT DEFAULT '',                    -- 上次定时触发时间
    enabled             INTEGER DEFAULT 1,
    remark              TEXT DEFAULT '',
    created_at          TEXT,
    updated_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_netdev_status ON netdev_devices(status);

CREATE TABLE IF NOT EXISTS netdev_backups (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id           INTEGER NOT NULL,
    device_name         TEXT,
    device_ip           TEXT,
    device_type         TEXT,
    vendor              TEXT,
    target_type         TEXT DEFAULT 'local',               -- local | ftp
    target_location     TEXT,                               -- 本地路径或 ftp://...
    file_name           TEXT,
    file_size           INTEGER DEFAULT 0,                  -- 字节
    sha256              TEXT,
    status              TEXT DEFAULT 'success',             -- success | failed
    error_message       TEXT,
    duration_sec        REAL DEFAULT 0,
    commands_run        TEXT,
    content_preview     TEXT,                               -- 配置预览（前部或完整）
    created_by          TEXT,
    created_at          TEXT
);
CREATE INDEX IF NOT EXISTS idx_netdev_backups_dev ON netdev_backups(device_id, created_at DESC);

-- =====================================================================
-- 2026-11-13 补齐：以下 6 张表此前只在各模块的 ensure_schema() 里按需创建，
-- 全新部署（或测试临时库）跑完 init_schema 后**缺表**，一旦调用相关功能就
-- 报 "no such table"（真机验证：fresh 建库 62 张 vs 生产库 68 张）。
-- 统一收口到主 schema，保证"一次 init_schema = 完整可用"。
-- =====================================================================
CREATE TABLE IF NOT EXISTS access_keys (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    access_key  TEXT NOT NULL UNIQUE,
    secret_enc  TEXT NOT NULL,
    enabled     INTEGER DEFAULT 1,
    revoked     INTEGER DEFAULT 0,
    created_by  TEXT,
    created_at  TEXT,
    last_used_at TEXT
);

CREATE TABLE IF NOT EXISTS dr_switch_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    link_id     INTEGER NOT NULL,
    link_name   TEXT DEFAULT '',
    direction   TEXT NOT NULL DEFAULT 'failover',
    mode        TEXT NOT NULL DEFAULT 'execute',
    status      TEXT NOT NULL DEFAULT 'running',
    phase       TEXT DEFAULT '',
    steps       TEXT DEFAULT '[]',
    precheck    TEXT DEFAULT '{}',
    rto_sec     REAL DEFAULT 0,
    message     TEXT DEFAULT '',
    operator    TEXT DEFAULT '',
    started_at  TEXT,
    finished_at TEXT,
    created_at  TEXT
);

CREATE TABLE IF NOT EXISTS ransomware_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, event TEXT, level TEXT,
    record_id INTEGER, task_id INTEGER, operator TEXT, detail TEXT
);

CREATE TABLE IF NOT EXISTS source_load_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, host TEXT, ts TEXT,
    hour INTEGER, cpu_pct REAL, load1 REAL, source TEXT
);
CREATE INDEX IF NOT EXISTS idx_source_load_host_hour ON source_load_samples(host, hour);

CREATE TABLE IF NOT EXISTS tape_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, target_id INTEGER, record_id INTEGER,
    object_key TEXT, media_id INTEGER, media_label TEXT, filemark INTEGER,
    size_bytes INTEGER DEFAULT 0, checksum TEXT, verified INTEGER DEFAULT 0,
    status TEXT DEFAULT 'writing', error TEXT, operator TEXT,
    created_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_tape_jobs_key ON tape_jobs(object_key);

CREATE TABLE IF NOT EXISTS tape_media (
    id INTEGER PRIMARY KEY AUTOINCREMENT, target_id INTEGER, barcode TEXT,
    slot INTEGER, state TEXT DEFAULT 'in_library', drive INTEGER,
    write_protected INTEGER DEFAULT 0, worm INTEGER DEFAULT 0,
    capacity_bytes INTEGER DEFAULT 0, used_bytes INTEGER DEFAULT 0,
    last_written_at TEXT, last_verified_at TEXT, offsite_since TEXT,
    note TEXT, created_at TEXT, updated_at TEXT
);

-- ===================== 接口对接中心（2026-11-25） =====================
-- 定位：平台主动「拉」第三方/其它 AIDBM 的日志，或主动「推」本平台日志到
-- 第三方接口。零外网依赖（标准库 urllib），凭据加密落库。
CREATE TABLE IF NOT EXISTS integration_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT NOT NULL,
    direction         TEXT DEFAULT 'pull',   -- pull 主动拉取 / push 主动推送
    enabled           INTEGER DEFAULT 1,
    endpoint          TEXT DEFAULT '',       -- 接口地址（支持 {{since}} {{limit}}）
    method            TEXT DEFAULT 'GET',
    auth_type         TEXT DEFAULT 'none',   -- none / basic / bearer / header
    auth_user         TEXT DEFAULT '',
    auth_secret_enc   TEXT DEFAULT '',       -- 密码 / Token 密文
    auth_header       TEXT DEFAULT '',       -- auth_type=header 时的请求头名
    headers           TEXT DEFAULT '{}',     -- 额外请求头 JSON
    body              TEXT DEFAULT '',       -- 请求体（{{logs}} {{since}} {{limit}}）
    verify_tls        INTEGER DEFAULT 0,
    timeout_sec       INTEGER DEFAULT 20,
    parse_type        TEXT DEFAULT 'json',   -- json / text（逐行）
    json_path         TEXT DEFAULT '$',      -- JSONPath（$.data.logs[*]）
    field_map         TEXT DEFAULT '',       -- 字段映射 JSON
    include_keywords  TEXT DEFAULT '',
    exclude_keywords  TEXT DEFAULT '',
    alarm_keywords    TEXT DEFAULT '',
    schedule_type     TEXT DEFAULT 'cron',
    cron              TEXT DEFAULT '*/5 * * * *',
    interval_minutes  INTEGER DEFAULT 0,
    max_items         INTEGER DEFAULT 500,
    host_id           INTEGER,
    last_run_at       TEXT,
    last_status       TEXT DEFAULT '',
    last_error        TEXT DEFAULT '',
    last_fetched      INTEGER DEFAULT 0,
    last_accepted     INTEGER DEFAULT 0,
    success_count     INTEGER DEFAULT 0,
    fail_count        INTEGER DEFAULT 0,
    watermark         TEXT DEFAULT '',
    created_at        TEXT,
    updated_at        TEXT
);

CREATE TABLE IF NOT EXISTS integration_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER,
    ts          TEXT,
    level       TEXT DEFAULT 'INFO',
    source      TEXT DEFAULT '',
    message     TEXT,
    raw         TEXT,
    fingerprint TEXT,
    alerted     INTEGER DEFAULT 0,
    created_at  TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_integration_logs_fp
    ON integration_logs(task_id, fingerprint);
CREATE INDEX IF NOT EXISTS idx_integration_logs_task
    ON integration_logs(task_id, id);

CREATE TABLE IF NOT EXISTS integration_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER,
    trigger_by  TEXT DEFAULT 'manual',
    direction   TEXT DEFAULT '',
    started_at  TEXT,
    finished_at TEXT,
    status      TEXT DEFAULT '',
    http_status INTEGER DEFAULT 0,
    fetched     INTEGER DEFAULT 0,
    accepted    INTEGER DEFAULT 0,
    pushed      INTEGER DEFAULT 0,
    duration_ms INTEGER DEFAULT 0,
    message     TEXT DEFAULT '',
    detail      TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_integration_runs_task
    ON integration_runs(task_id, id);
"""

# ------------------------- 连接与执行 -------------------------
# SCHEMA 已定义完毕，解析表名 -> 主键映射（供 PG INSERT ... RETURNING 取自增 id）
_TABLE_PK = _parse_table_pks(SCHEMA)

def open_sqlite_conn() -> sqlite3.Connection:
    # timeout/busy_timeout：多线程（Web 请求 + 调度器 + 备份线程）并发写 SQLite 时
    # 不会立刻抛 "database is locked"，而是等待锁释放（批量任务压测必需）。
    conn = sqlite3.connect(config.META_DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


# ---------------- SQLite 连接复用（2026-11-20 并发压测优化） ----------------
# 背景：原先每次 db.query 都 sqlite3.connect + 4 条 PRAGMA，实测 3.0ms，
# 而真实查询只要 0.01ms——连接开销占单次查询耗时的 97%。建连是纯 CPU
# （打开文件 + PRAGMA 解析），受 GIL 限制在并发下完全串行，导致
# /api/tasks 单请求 0.19s 而 20 并发时 3.8s（近似线性排队）。
# 做法：连接按线程复用，close() 归还而非销毁；归还前回滚未提交事务，
# 与原「每次新连接 = 关闭即隐式回滚」语义一致。
# 回退开关：环境变量 AIDBM_SQLITE_CONN_REUSE=0 恢复旧行为。
_SQLITE_CONN_REUSE = os.environ.get("AIDBM_SQLITE_CONN_REUSE", "1") != "0"
_SQLITE_PRAGMAS = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA busy_timeout=30000;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA foreign_keys=ON;",
)
_conn_tls = threading.local()
# 库文件代际：init_schema（建库/测试重建库/后端切换）后自增，
# 使各线程缓存的旧连接失效，避免读到已被删除/替换的旧 inode。
_conn_gen = [0]


class _ReusableSqliteConn:
    """线程本地 SQLite 连接的租赁包装：``close()`` 归还，不销毁底层连接。"""

    __slots__ = ("_raw", "_closed")

    def __init__(self, raw):
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_closed", False)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_raw"), name)

    def close(self):
        if object.__getattribute__(self, "_closed"):
            return
        object.__setattr__(self, "_closed", True)
        raw = object.__getattribute__(self, "_raw")
        try:
            if raw.in_transaction:      # 丢弃未提交的隐式事务（等价旧行为）
                raw.rollback()
        except Exception:               # noqa: BLE001
            pass


def reset_thread_conn() -> None:
    """丢弃当前线程缓存的 SQLite 连接（库文件被替换/重建后调用）。"""
    raw = getattr(_conn_tls, "conn", None)
    _conn_tls.conn = None
    _conn_tls.path = None
    _conn_tls.gen = None
    if raw is not None:
        try:
            raw.close()
        except Exception:               # noqa: BLE001
            pass


def bump_conn_generation() -> None:
    """使所有线程缓存的连接失效（元数据库被重建/切换后调用）。"""
    _conn_gen[0] += 1


def get_conn():
    # timeout/busy_timeout：多线程（Web 请求 + 调度器 + 备份线程）并发写 SQLite 时
    # 不会立刻抛 "database is locked"，而是等待锁释放（批量任务压测必需）。
    if _ACTIVE["backend"] != "sqlite":
        return open_backend_conn(dict(_ACTIVE))
    path = config.META_DB_PATH
    if not _SQLITE_CONN_REUSE:
        conn = open_sqlite_conn()
        for _p in _SQLITE_PRAGMAS:
            conn.execute(_p)
        return conn
    gen = _conn_gen[0]
    raw = getattr(_conn_tls, "conn", None)
    if raw is None or getattr(_conn_tls, "path", None) != path \
            or getattr(_conn_tls, "gen", None) != gen:
        if raw is not None:
            try:
                raw.close()
            except Exception:           # noqa: BLE001
                pass
        raw = open_sqlite_conn()
        for _p in _SQLITE_PRAGMAS:
            raw.execute(_p)
        _conn_tls.conn = raw
        _conn_tls.path = path
        _conn_tls.gen = gen
    return _ReusableSqliteConn(raw)


def init_schema(conn=None, backend: str = None, close_conn: bool = None) -> None:
    """初始化/补丁元数据库 schema。

    conn/backend 缺省时作用于当前活动后端（并自持连接的开关）；
    迁移工具可显式传入目标库连接与后端，在其上幂等建表——此时默认
    不关闭传入的连接（close_conn=False）。
    """
    backend = backend or _ACTIVE["backend"]
    if close_conn is None:
        close_conn = conn is None
    with _write_lock:
        conn = conn or get_conn()
        try:
            # SQLite 原生 executescript；PG/MySQL 走方言翻译 + 逐句容错
            if backend == "sqlite":
                conn.executescript(SCHEMA)
            else:
                conn.executescript(_translate_schema_ddl(SCHEMA, backend))
            # 迁移（2026-11-14）：cdc_events 增加 sql_undo——Oracle/达梦的
            # LogMiner 段自带 SQL_UNDO，此前丢弃导致这两个库的「行级回滚」
            # 在 SQL 级事件上无法生成撤销语句。
            try:
                conn.execute("ALTER TABLE cdc_events ADD COLUMN sql_undo TEXT")
            except Exception:
                pass  # 列已存在
            # 迁移：确保 backup_mode 列存在（SQLite 不支持 IF NOT EXISTS 的 ALTER TABLE）
            try:
                conn.execute("ALTER TABLE backup_tasks ADD COLUMN backup_mode TEXT DEFAULT 'logical'")
            except Exception:
                pass  # 列已存在，忽略
            # 迁移：ssh_hosts 状态列
            for col, typedef in [("last_status", "TEXT"), ("last_check_at", "TEXT"),
                                 ("db_os_user", "TEXT")]:
                try:
                    conn.execute(f"ALTER TABLE ssh_hosts ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移（Agent 统一发布物）：能力矩阵落库（装一次即可见能力全貌）
            for col, typedef in [("capabilities", "TEXT"), ("capabilities_at", "TEXT")]:
                try:
                    conn.execute(f"ALTER TABLE agent_hosts ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移（FIX-2026-001 P2）：纳管唯一性从「IP/连接」下沉到「连接+库型」——
            # 同一台服务器上的 Oracle 与达梦等多套数据库实例可各自纳管。
            try:
                conn.execute("ALTER TABLE ssh_hosts ADD COLUMN db_type TEXT DEFAULT ''")
            except Exception:
                pass  # 列已存在
            # 迁移（P0-2）：受保护资源标记——受保护主机禁止作为恢复/复制目标
            for col, typedef in [("protected", "INTEGER DEFAULT 0"),
                                 ("protected_note", "TEXT")]:
                try:
                    conn.execute(f"ALTER TABLE ssh_hosts ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在
            # 迁移（D3 存储池类型抽象）：池分类 + 池级策略 JSON
            for col, typedef in [("pool_kind", "TEXT DEFAULT 'local'"),
                                 ("pool_policy", "TEXT")]:
                try:
                    conn.execute(f"ALTER TABLE storage_targets ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在
            # 迁移（B3 应急接管）：克隆用途（emergency=应急接管预案）
            try:
                conn.execute("ALTER TABLE clone_requests ADD COLUMN purpose TEXT DEFAULT 'test'")
            except Exception:
                pass  # 列已存在
            # 迁移（接口对接简化）：Token 级日志拉取水位（GET /api/v1/logs 自动续传）
            try:
                conn.execute("ALTER TABLE api_tokens ADD COLUMN last_since TEXT DEFAULT ''")
            except Exception:
                pass  # 列已存在
            try:
                if backend == "sqlite":
                    # SQLite 无法 DROP 约束 → 检测单列唯一索引并重建表
                    _uhk = False
                    for _ix in conn.execute("PRAGMA index_list(ssh_hosts)").fetchall():
                        try:
                            _cols = [r[2] for r in conn.execute(
                                f"PRAGMA index_info({_ix[1]})").fetchall()]
                        except Exception:
                            continue
                        if _ix[2] and _cols == ["host_key"]:
                            _uhk = True
                            break
                    if _uhk:
                        conn.execute(
                            "CREATE TABLE ssh_hosts_mig ("
                            "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,"
                            "host_key TEXT NOT NULL, db_type TEXT DEFAULT '',"
                            "hostname TEXT, port INTEGER DEFAULT 22, username TEXT,"
                            "password TEXT, auth_type TEXT DEFAULT 'password',"
                            "private_key TEXT, os_type TEXT DEFAULT 'linux',"
                            "db_os_user TEXT, remark TEXT, last_status TEXT,"
                            "last_check_at TEXT, created_at TEXT, updated_at TEXT,"
                            "UNIQUE(host_key, db_type))")
                        conn.execute(
                            "INSERT INTO ssh_hosts_mig SELECT id,name,host_key,"
                            "COALESCE(db_type,''),hostname,port,username,password,"
                            "auth_type,private_key,os_type,db_os_user,remark,"
                            "last_status,last_check_at,created_at,updated_at "
                            "FROM ssh_hosts")
                        conn.execute("DROP TABLE ssh_hosts")
                        conn.execute("ALTER TABLE ssh_hosts_mig RENAME TO ssh_hosts")
                else:
                    # PG/MySQL：按默认命名约定尽力删除旧单列唯一约束（不存在则忽略）
                    try:
                        conn.execute("ALTER TABLE ssh_hosts "
                                     "DROP CONSTRAINT ssh_hosts_host_key_key")
                    except Exception:
                        try:
                            conn.execute("ALTER TABLE ssh_hosts DROP INDEX host_key")
                        except Exception:
                            pass
                    try:
                        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS "
                                     "idx_hosts_key_dbtype ON ssh_hosts(host_key, db_type)")
                    except Exception:
                        pass
            except Exception:
                pass  # 迁移失败不阻塞启动（旧约束仍在，新字段照常工作）
            # 迁移：容灾链路切换配置与切换历史（failover/failback 引擎）
            for col, typedef in [("failover_config", "TEXT"), ("failover_history", "TEXT"),
                                 ("primary_region", "TEXT DEFAULT ''"),
                                 ("dr_region", "TEXT DEFAULT ''")]:
                try:
                    conn.execute(f"ALTER TABLE disaster_links ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移：恢复记录详细日志列
            try:
                conn.execute("ALTER TABLE restore_records ADD COLUMN detail_log TEXT")
            except Exception:
                pass
            # 迁移：恢复后实测数据量列（表数/行数/体积，口径与原因）
            for col, typedef in [("restored_tables", "INTEGER"),
                                 ("restored_rows", "INTEGER"),
                                 ("restored_size_bytes", "INTEGER"),
                                 ("restored_measured_at", "TEXT"),
                                 ("restored_measure_note", "TEXT")]:
                try:
                    conn.execute(f"ALTER TABLE restore_records ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移：操作日志文件路径列（备份/恢复各一份独立详细日志，便于事后回溯）
            for tbl in ("backup_records", "restore_records"):
                try:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN log_path TEXT")
                except Exception:
                    pass
            # 迁移：system_logs 关联与详情列（按任务/记录回溯日志、保留完整上下文）
            for col, typedef in [("task_id", "INTEGER"), ("record_id", "INTEGER"),
                                 ("detail", "TEXT"), ("log_path", "TEXT")]:
                try:
                    conn.execute(f"ALTER TABLE system_logs ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            for idx_sql in (
                "CREATE INDEX IF NOT EXISTS idx_system_logs_task ON system_logs(task_id)",
                "CREATE INDEX IF NOT EXISTS idx_system_logs_record ON system_logs(record_id)",
                # 日志页的「来源」下拉执行 SELECT DISTINCT source（5 万行全表
                # 扫描实测 30~40ms，占 /api/logs 串行耗时的 70%）；since 过滤同理
                "CREATE INDEX IF NOT EXISTS idx_system_logs_source ON system_logs(source)",
                "CREATE INDEX IF NOT EXISTS idx_system_logs_ts ON system_logs(ts)",
            ):
                try:
                    conn.execute(idx_sql)
                except Exception:
                    pass
            # 迁移：backup_records CDC/校验列
            for col, typedef in [("binlog_file", "TEXT"), ("binlog_pos", "INTEGER"),
                                 ("wal_lsn", "TEXT"), ("verified", "INTEGER DEFAULT 0"),
                                 ("verify_msg", "TEXT"),
                                 # 备份方式（物理/逻辑/自定义/文件…）：记录页要能
                                 # 直接看出这条记录是物理备份还是逻辑备份
                                 ("backup_mode", "TEXT")]:
                try:
                    conn.execute(f"ALTER TABLE backup_records ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移：storage_tier 列
            try:
                conn.execute("ALTER TABLE backup_records ADD COLUMN storage_tier TEXT DEFAULT 'local'")
            except Exception:
                pass
            # 迁移：远端副本清单（JSON）。本地产物被清理后，恢复可据此从对象
            # 存储/NAS 回取——此前只记 storage_tier 名字，取不回也追溯不到键名。
            try:
                conn.execute("ALTER TABLE backup_records ADD COLUMN remote_copies TEXT")
            except Exception:
                pass
            # 迁移：分块压缩存储清单（产物被 GC 后可由此回填还原）
            try:
                conn.execute("ALTER TABLE backup_records ADD COLUMN chunk_manifest_id TEXT")
            except Exception:
                pass
            # 迁移：data_compare_tasks 分块/强制 PK 列（models 字段同步）
            for col, typedef in [("force_pk_compare", "INTEGER DEFAULT 0"),
                                 ("chunk_rows", "INTEGER DEFAULT 500"),
                                 ("chunk_threshold", "INTEGER DEFAULT 5000"),
                                 ("compare_level", "TEXT DEFAULT 'standard'")]:
                try:
                    conn.execute(f"ALTER TABLE data_compare_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移：不可变备份/保留锁定（G13：保留锁定+产物写保护+完整性复检）
            for col, typedef in [
                ("locked", "INTEGER DEFAULT 0"),
                ("locked_at", "TEXT"),
                ("retention_until", "TEXT"),
                ("write_protected", "INTEGER DEFAULT 0"),
                ("checksum_verified_at", "TEXT"),
                ("checksum_ok", "INTEGER"),
                ("lock_note", "TEXT"),
                # 防勒索闭环：检测结论 / 隔离 / 内核级不可变
                ("security_level", "TEXT"),
                ("security_checked_at", "TEXT"),
                ("security_detail", "TEXT"),
                ("quarantined", "INTEGER DEFAULT 0"),
                ("fs_immutable", "INTEGER DEFAULT 0"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_records ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移：压缩率统计列（Phase 压缩增强）
            for col, typedef in [
                ("original_size_bytes", "INTEGER DEFAULT 0"),
                ("compress_algo", "TEXT DEFAULT ''"),
                ("compress_ratio", "REAL DEFAULT 0"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_records ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 迁移：保护策略关联列（Phase 0）
            for col, typedef in [
                ("policy_id", "INTEGER"),
                ("protection_level", "TEXT"),
                ("adapter_tier", "TEXT"),
                ("rpo_target_min", "INTEGER"),
                ("rto_target_min", "INTEGER"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略
            # 迁移：组合调度按天选择 / 限速 / 压缩级别（Phase 2）
            for col, typedef in [
                ("full_schedule_days", "TEXT"),
                ("incremental_schedule_days", "TEXT"),
                ("bandwidth_limit", "INTEGER DEFAULT 0"),
                ("compress_level", "INTEGER DEFAULT 0"),
                # 备份通道（LAN-Free 是通道而不是库型，2026-11-28）
                ("backup_transport", "TEXT DEFAULT 'auto'"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略
            # 迁移：备份集表（Phase 1 —— 合成全量 / 去重 / 生命周期）
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS backup_sets ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER, "
                    "record_id INTEGER, set_type TEXT DEFAULT 'full', "
                    "storage_tier INTEGER DEFAULT 1, object_key TEXT, "
                    "parent_set_id INTEGER, verified INTEGER DEFAULT 0, "
                    "size_bytes INTEGER DEFAULT 0, dedup_saved_bytes INTEGER DEFAULT 0, "
                    "checksum TEXT, created_at TEXT, "
                    "chain_id TEXT, chain_status TEXT DEFAULT 'active')")
            except Exception:
                pass
            # 迁移：池复制作业链（P1-3，两地三中心：生产池→同城池→异地池链式编排）
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS pool_chains ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "name TEXT NOT NULL, "
                    "sites TEXT NOT NULL DEFAULT '[]', "   # JSON [{seq,name,site_role,target_id}]
                    "mode TEXT DEFAULT 'serial', "          # serial=逐级 | parallel=扇出
                    "policy TEXT DEFAULT '{}', "            # JSON {max_retries,retry_interval}
                    "enabled INTEGER DEFAULT 1, "
                    "last_run_at TEXT, last_result TEXT, "  # JSON {record_id, ok, sites:[{seq,ok}]}
                    "remark TEXT, created_at TEXT, updated_at TEXT)")
            except Exception:
                pass
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS pool_replica_logs ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "chain_id INTEGER NOT NULL, record_id INTEGER NOT NULL, "
                    "seq INTEGER, target_id INTEGER, target_name TEXT, "
                    "status TEXT DEFAULT 'pending', "       # success | failed | skipped*
                    "object_key TEXT, size_bytes INTEGER DEFAULT 0, "
                    # checksum 用于「增量去重」判定：同站点已有同内容副本就不再传
                    # （跨中心带宽宝贵，2026-11-29）
                    "checksum TEXT DEFAULT '', "
                    # _log_site() 一直在写 manifest_key，但建表缺这一列 →
                    # 复制日志 INSERT 直接报 no such column（2026-11-29 发现）
                    "manifest_key TEXT DEFAULT '', "
                    "error TEXT, duration_sec REAL DEFAULT 0, "
                    # 巡检时间：副本不能只校验一次，之后要能重新确认还在且完整
                    "verified_at TEXT, integrity_status TEXT DEFAULT '', "
                    "created_at TEXT)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pool_logs_record "
                    "ON pool_replica_logs(record_id)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pool_logs_chain "
                    "ON pool_replica_logs(chain_id, record_id)")
            except Exception:
                pass
            # 迁移：文件推送式实时同步（P1-4，零 Agent：指纹轮询替代 inotify）
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS file_sync_tasks ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "name TEXT NOT NULL, "
                    "ssh_host_id INTEGER, "                 # 纳管主机；空=本机
                    "src_paths TEXT NOT NULL DEFAULT '[]', "  # JSON 多源路径
                    "excludes TEXT DEFAULT '[]', "           # JSON glob 排除
                    "interval_sec INTEGER DEFAULT 60, "
                    "keep_versions INTEGER DEFAULT 10, "
                    "enabled INTEGER DEFAULT 0, "
                    "last_run_at TEXT, last_status TEXT, "   # synced | no_change | failed | running
                    "last_summary TEXT, "                    # JSON {new,changed,deleted,bytes}
                    "manifest TEXT, "                        # 上轮指纹清单 JSON（diff 基线）
                    "last_error TEXT, "
                    # 捕获方式：poll=平台定时扫指纹；event=Agent inotify 事件流
                    # （真正的 CDC 语义，间隔内的每次变更都有记录）
                    "mode TEXT DEFAULT 'poll', "
                    "watch_seq INTEGER DEFAULT 0, "          # 事件流已消费位点
                    "watch_epoch INTEGER DEFAULT 0, "        # Agent 监听会话标识（重启即变）
                    "created_at TEXT, updated_at TEXT)")
            except Exception:
                pass
            # 迁移：文件同步捕获方式与事件位点（老库补列）
            for _col, _def in (("mode", "TEXT DEFAULT 'poll'"),
                               ("watch_seq", "INTEGER DEFAULT 0"),
                               ("watch_epoch", "INTEGER DEFAULT 0")):
                try:
                    conn.execute(
                        "ALTER TABLE file_sync_tasks ADD COLUMN %s %s" % (_col, _def))
                except Exception:
                    pass
            # 迁移：AI 工作负载保护计划（跨层一致性组，七层状态模型）
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ai_protection_plans ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "name TEXT NOT NULL, "
                    "members TEXT DEFAULT '[]', "            # JSON [{task_id, layer}]
                    "max_drift_sec INTEGER DEFAULT 300, "    # 组内恢复点偏差阈值
                    "cron TEXT DEFAULT '', "
                    "enabled INTEGER DEFAULT 1, "
                    "last_result TEXT DEFAULT '', "          # 上次组恢复点报告 JSON
                    "remark TEXT DEFAULT '', "
                    "created_at TEXT, updated_at TEXT)")
            except Exception:
                pass
            # RAG 知识库备份单元（embedding 配置指纹 + 检索质量基线）
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS rag_knowledge_bases ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "name TEXT NOT NULL, "
                    "vector_task_id INTEGER, "
                    "doc_task_id INTEGER DEFAULT 0, "
                    "embed_model TEXT DEFAULT '', "
                    "embed_version TEXT DEFAULT '', "
                    "embed_dim INTEGER DEFAULT 0, "
                    "distance_metric TEXT DEFAULT '', "
                    "chunk_size INTEGER DEFAULT 0, "
                    "chunk_overlap INTEGER DEFAULT 0, "
                    "chunk_strategy TEXT DEFAULT '', "
                    "top_k INTEGER DEFAULT 0, "
                    "strict_version INTEGER DEFAULT 1, "
                    "baseline TEXT DEFAULT '', "
                    "last_verify TEXT DEFAULT '', "
                    "enabled INTEGER DEFAULT 1, "
                    "remark TEXT DEFAULT '', "
                    "created_at TEXT, updated_at TEXT)")
            except Exception:
                pass
            for col, typedef in [
                ("set_type", "TEXT DEFAULT 'full'"),
                ("storage_tier", "INTEGER DEFAULT 1"),
                ("object_key", "TEXT"),
                ("parent_set_id", "INTEGER"),
                ("verified", "INTEGER DEFAULT 0"),
                ("size_bytes", "INTEGER DEFAULT 0"),
                ("dedup_saved_bytes", "INTEGER DEFAULT 0"),
                ("checksum", "TEXT"),
                ("chain_id", "TEXT"),
                ("chain_status", "TEXT DEFAULT 'active'"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_sets ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：克隆请求目标主机 / 目标密码列（支持克隆到其他机器）
            for col, typedef in [
                ("target_host", "TEXT DEFAULT '127.0.0.1'"),
                ("target_password", "TEXT"),
                ("databases", "TEXT"),
                # 克隆件数据量（实测目标库口径）+ 实测时间与口径说明
                ("data_size_bytes", "INTEGER DEFAULT 0"),
                ("data_tables", "INTEGER DEFAULT 0"),
                ("data_rows", "INTEGER DEFAULT 0"),
                ("data_measured_at", "TEXT"),
                ("data_note", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE clone_requests ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：VDB 快照表（存量库补建；新库由 SCHEMA 建立）
            conn.execute(
                "CREATE TABLE IF NOT EXISTS vdb_snapshots ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "clone_request_id INTEGER NOT NULL, "
                "vdb_instance_id INTEGER, "
                "name TEXT NOT NULL, "
                "snap_kind TEXT DEFAULT 'logical', "
                "parent_snapshot_id INTEGER, "
                "backup_path TEXT, "
                "size_bytes INTEGER DEFAULT 0, "
                "checksum TEXT, "
                "table_count INTEGER DEFAULT 0, "
                "row_count INTEGER DEFAULT 0, "
                "status TEXT DEFAULT 'creating', "
                "note TEXT, created_at TEXT, created_by TEXT, deleted_at TEXT)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vdb_snapshots_req "
                "ON vdb_snapshots(clone_request_id)")

            # 迁移：VDB 的 Oracle 服务名（clone_service 读取但建表时漏了）
            try:
                conn.execute("ALTER TABLE vdb_instances ADD COLUMN service TEXT")
            except Exception:
                pass

            # 迁移：全局去重索引（参照鼎甲迪备 §2.4 全局重删）
            # 以内容哈希(block_hash)为键，跨任务、跨备份集复用同一物理块，
            # 命中即记账 dedup_saved_bytes，降低存储与网络占用。
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS dedup_index ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "block_hash TEXT NOT NULL, "          # 内容寻址哈希(sha256)
                    "size_bytes INTEGER DEFAULT 0, "      # 该块原始大小
                    "ref_count INTEGER DEFAULT 1, "       # 被引用次数(跨任务/集)
                    "first_task_id INTEGER, "             # 首次写入的任务
                    "first_set_id INTEGER, "              # 首次写入的备份集
                    "object_key TEXT, "                   # 实际物理块存储路径
                    # 指纹池（2026-11-29）：global=全任务共享；job:<id>=作业专属；
                    # 自定义名=按业务线划分。同内容在不同池里是独立条目，
                    # 专属池才不会因为别的任务先存过而"看起来命中"。
                    "pool TEXT DEFAULT 'global', "
                    "created_at TEXT)")
                # 唯一性必须是 (block_hash, pool)：老索引只按 block_hash，
                # 会让「同一内容进不同池」直接冲突（真机验证时踩到）。
                try:
                    conn.execute("DROP INDEX IF EXISTS uq_dedup_block_hash")
                except Exception:
                    pass
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    "uq_dedup_block_hash_pool ON dedup_index(block_hash, pool)")
            except Exception:
                pass

            # Windows 客户端目录防护规则（零安装：仅下发 DSM/Defender 自带策略）
            try:
                from core import win_protect as _wp
                _wp.init_table(conn)
            except Exception:
                pass

            # 群晖 DSM 设备纳管（凭据集中存储，供备份引擎按 device_id 引用）
            try:
                from core.synology import devices as _syndev
                _syndev.init_table(conn)
            except Exception:
                pass

            # 异地容灾：云侧推对象存储 + 平台出站拉取（来源配置 / 拉取日志）
            try:
                from core import remote_pull as _rp
                _rp.init_table(conn)
            except Exception:
                pass

            # 迁移：准 CDP 实时备份（Phase RT）—— backup_tasks 追加 6 列
            for col, typedef in [
                ("rt_enabled", "INTEGER DEFAULT 0"),
                ("rt_mode", "TEXT DEFAULT 'auto'"),
                ("rt_interval_sec", "INTEGER DEFAULT 180"),
                ("rt_consistency", "TEXT DEFAULT 'crash'"),
                ("rt_log_retention_days", "INTEGER DEFAULT 7"),
                ("rt_rpo_target_sec", "INTEGER"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：Phase RT 准 CDP 实时备份 —— backup_tasks 追加 6 列
            for col, typedef in [
                ("rt_enabled", "INTEGER DEFAULT 0"),
                ("rt_mode", "TEXT DEFAULT 'auto'"),
                ("rt_interval_sec", "INTEGER DEFAULT 180"),
                ("rt_consistency", "TEXT DEFAULT 'crash'"),
                ("rt_log_retention_days", "INTEGER DEFAULT 7"),
                ("rt_rpo_target_sec", "INTEGER"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：业务系统字段化（record_display_v2）—— backup_tasks 追加 1 列
            # 允许 NULL、无 DEFAULT、无 UNIQUE、无索引（设计 §3.1 D3）：
            # 存量行为 NULL，由 models.compute_biz_label() 的 R2 规则回退到任务名展示。
            for col, typedef in [
                ("biz_system", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：混合备份（全量+增量组合调度）—— backup_tasks 追加 5 列
            for col, typedef in [
                ("mixed_backup", "INTEGER DEFAULT 0"),
                ("full_schedule_type", "TEXT DEFAULT 'none'"),
                ("full_schedule_expr", "TEXT"),
                ("incremental_schedule_type", "TEXT DEFAULT 'none'"),
                ("incremental_schedule_expr", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE backup_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：recovery_journal 后续新增列的预留位（保持与 SCHEMA 同步）
            for col, typedef in [
                ("bundle_key", "TEXT"),
                ("binlog_end_file", "TEXT"),
                ("binlog_end_pos", "INTEGER"),
                ("wal_end_lsn", "TEXT"),
                ("file_set_key", "TEXT"),
                ("expires_at", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE recovery_journal ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在或表刚建好，忽略

            # 迁移：一站式迁移计划 —— 增量追平（DTS 不停机迁移：全量 → 增量 → 切换）
            for col, typedef in [
                ("inc_enabled", "INTEGER DEFAULT 0"),      # 是否启用增量追平
                ("cdc_stream_id", "INTEGER"),              # 关联的 CDC 捕获流
                ("full_done_at", "TEXT"),                  # 全量迁移完成时刻（增量起点）
                ("inc_events", "INTEGER DEFAULT 0"),       # 已追平的增量事件数
                ("inc_last_apply_at", "TEXT"),             # 最近一次增量投递时刻
                ("verify_sample_rows", "INTEGER DEFAULT 100"),  # 校验抽样行数（0=关闭）
                ("extra_options", "TEXT"),                 # 迁移扩展配置 JSON（对象迁移/排除表等，对标 KDTS）
                ("src_schema", "TEXT"),                    # 源 schema（Oracle/达梦）
                ("tgt_schema", "TEXT"),                    # 目标 schema（Oracle/达梦）
            ]:
                try:
                    conn.execute(f"ALTER TABLE db_migration_plans ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：同步任务 —— 实时同步接入行级 CDC
            for col, typedef in [
                ("cdc_stream_id", "INTEGER"),
                ("cdc_lag_sec", "INTEGER DEFAULT 0"),
                ("cdc_last_apply_at", "TEXT"),
                ("conflict_policy", "TEXT DEFAULT 'overwrite'"),  # overwrite | skip | error
                ("realtime_watermark", "TEXT"),   # 轮询实时同步持久化水位
            ]:
                try:
                    conn.execute(f"ALTER TABLE sync_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：同步记录 —— 读取量/错误量/水位（可观测性与对账）
            for col, typedef in [
                ("read_rows", "INTEGER DEFAULT 0"),
                ("error_rows", "INTEGER DEFAULT 0"),
                ("watermark", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE sync_records ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：AI 预测透明化 —— alert_predictions 追加人类可读预测内容与依据
            for col, typedef in [
                ("predicted_content", "TEXT"),
                ("basis", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE alert_predictions ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略

            # 迁移：Phase 4 默认配置（drill_schedule 季度演练排程）
            # 默认关闭，由用户在「容灾演练」页配置开启；next_run 指向下个季度初。
            try:
                _default_drill_schedule = json.dumps({
                    "enabled": False,
                    "frequency": "quarterly",          # quarterly | monthly | weekly
                    "next_run": _default_next_quarter(),
                    "target_task_ids": [],
                    "auto_score": True,
                }, ensure_ascii=False)
                if backend == "mysql":
                    conn.execute(
                        "INSERT IGNORE INTO system_config(`key`, value) VALUES(?, ?)",
                        ("drill_schedule", _default_drill_schedule))
                else:
                    conn.execute(
                        "INSERT INTO system_config(key, value) VALUES(?, ?) "
                        "ON CONFLICT(key) DO NOTHING",
                        ("drill_schedule", _default_drill_schedule))
            except Exception:
                pass  # 配置已存在或写入失败，忽略

            # 迁移：rt_tasks 表新增列（ALTER 兜底）
            for col, typedef in [
                ("rt_mode", "TEXT NOT NULL DEFAULT 'file_polling'"),
                ("capture_interval", "INTEGER DEFAULT 180"),
                ("db_log_retention_days", "INTEGER DEFAULT 7"),
                ("file_inc_retention_days", "INTEGER DEFAULT 30"),
                ("db_flush_interval", "INTEGER DEFAULT 300"),
                ("is_running", "INTEGER DEFAULT 0"),
                ("last_tick_at", "TEXT"),
                ("health_status", "TEXT DEFAULT 'unknown'"),
                ("rpo_current_seconds", "INTEGER DEFAULT -1"),
                ("disk_quota_gb", "INTEGER DEFAULT 200"),
                ("updated_at", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE rt_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在或表刚建好，忽略

            # 迁移：容灾链路数据源（UX-20260801 模块 D）—— disaster_links 追加 2 列
            # source_kind: sync_task | rt_task | manual；source_id: 源任务主键
            for col, typedef in [
                ("source_kind", "TEXT DEFAULT 'manual'"),
                ("source_id", "INTEGER"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE disaster_links ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在，忽略
            # 存量行回填：老链路一律视为手工模式，避免前端读到 NULL 分支报错
            try:
                conn.execute(
                    "UPDATE disaster_links SET source_kind='manual' "
                    "WHERE source_kind IS NULL OR source_kind=''")
            except Exception:
                pass  # 表刚建好或无存量数据，忽略

            # 迁移：log_repository 表新增列（ALTER 兜底）
            for col, typedef in [
                ("db_log_dir", "TEXT"),
                ("file_inc_dir", "TEXT"),
                ("current_size_bytes", "INTEGER DEFAULT 0"),
                ("quota_bytes", "INTEGER DEFAULT 214748364800"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE log_repository ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在或表刚建好，忽略

            # 迁移：恢复校验策略与测试报告表
            conn.executescript(_translate_schema_ddl("""
                CREATE TABLE IF NOT EXISTS restore_verify_policies (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id             INTEGER NOT NULL,
                    name                TEXT,
                    recovery_pool       TEXT DEFAULT '',
                    schedule_type       TEXT DEFAULT 'manual',
                    cron_expr           TEXT,
                    interval_minutes    INTEGER,
                    clone_retention_min INTEGER DEFAULT 30,
                    auto_restore_test   INTEGER DEFAULT 1,
                    auto_test_timeout_min INTEGER DEFAULT 30,
                    enabled             INTEGER DEFAULT 1,
                    last_run_at         TEXT,
                    last_status         TEXT,
                    last_report_id      INTEGER,
                    created_at          TEXT,
                    updated_at          TEXT
                );
                CREATE TABLE IF NOT EXISTS restore_test_reports (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    policy_id    INTEGER,
                    task_id      INTEGER,
                    record_id    INTEGER,
                    db_type      TEXT,
                    status       TEXT,
                    duration_sec REAL,
                    message      TEXT,
                    cleaned      INTEGER DEFAULT 0,
                    created_at   TEXT,
                    finished_at  TEXT
                );
            """, backend))

            # 迁移：恢复校验策略新增「自动恢复测试」字段（v4.1.5）
            # 现场诉求：校验不能只查产物，要能自动跑一次真实恢复演练。
            for col, typedef in [
                ("auto_restore_test", "INTEGER DEFAULT 1"),
                ("auto_test_timeout_min", "INTEGER DEFAULT 30"),
            ]:
                try:
                    conn.execute(
                        f"ALTER TABLE restore_verify_policies ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在或表刚建好，忽略


            # 迁移：数据对比任务与报告表（幂等，照顾存量库）
            conn.executescript(_translate_schema_ddl("""
                CREATE TABLE IF NOT EXISTS data_compare_tasks (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    name            TEXT NOT NULL,
                    source_db_type  TEXT,
                    source_host     TEXT,
                    source_port     INTEGER,
                    source_username TEXT,
                    source_password TEXT,
                    source_database TEXT,
                    source_schema   TEXT,
                    target_db_type  TEXT,
                    target_host     TEXT,
                    target_port     INTEGER,
                    target_username TEXT,
                    target_password TEXT,
                    target_database TEXT,
                    target_schema   TEXT,
                    tables          TEXT DEFAULT '[]',
                    enable_checksum INTEGER DEFAULT 0,
                    sample_rows     INTEGER DEFAULT 100,
                    force_pk_compare INTEGER DEFAULT 0,
                    chunk_rows      INTEGER DEFAULT 500,
                    chunk_threshold INTEGER DEFAULT 5000,
                    schedule_type   TEXT DEFAULT 'manual',
                    cron_expr       TEXT,
                    interval_minutes INTEGER,
                    enabled         INTEGER DEFAULT 1,
                    last_run_at     TEXT,
                    last_status     TEXT,
                    last_report_id  INTEGER,
                    created_at      TEXT,
                    updated_at      TEXT
                );
                CREATE TABLE IF NOT EXISTS data_compare_reports (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id      INTEGER,
                    status       TEXT,
                    duration_sec REAL,
                    summary_json TEXT,
                    tables_json  TEXT,
                    message      TEXT,
                    created_at   TEXT,
                    finished_at  TEXT
                );
            """, backend))

            # 迁移：deployments 表新增直接输入主机字段
            for col, typedef in [
                ("direct_host", "TEXT"),
                ("direct_port", "INTEGER DEFAULT 22"),
                ("direct_user", "TEXT DEFAULT 'root'"),
                ("direct_password", "TEXT"),
                ("dependency_path", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE deployments ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在或表刚建好，忽略
            for col, typedef in [("name", "TEXT"), ("last_report_id", "INTEGER")]:
                try:
                    conn.execute(f"ALTER TABLE restore_verify_policies ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            for col, typedef in [
                ("finished_at", "TEXT"),
                ("verification_level", "TEXT DEFAULT 'unknown'"),
                ("evidence_json", "TEXT DEFAULT '{}'"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE restore_test_reports ADD COLUMN {col} {typedef}")
                except Exception:
                    pass
            # 历史报告没有实启/查询证据，不继续当成已验证可恢复。
            conn.execute("UPDATE restore_test_reports SET status='partial', "
                         "verification_level='legacy_unverified' "
                         "WHERE status IN ('success','passed','pass') AND "
                         "COALESCE(verification_level,'unknown') IN ('unknown','')")
            for col, typedef in [
                ("checksum", "TEXT"),
                ("verified_at", "TEXT"),
                ("manifest_key", "TEXT"),
                ("integrity_status", "TEXT DEFAULT 'unknown'"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE pool_replica_logs ADD COLUMN {col} {typedef}")
                except Exception:
                    pass

            # 默认配置：自动合成全量（CDM "系统内自动合成全量"）
            try:
                _seed_system_config(conn, "synthesize_config", {
                    "enabled": True, "min_incremental": 2, "cron": "0 3 * * 0"},
                    backend=backend)
            except Exception:
                pass

            # 迁移：数据同步任务表扩展（Reader/Writer + 字段映射 + Flink CDC 预留）
            for col, typedef in [
                ("src_schema", "TEXT"),
                ("tgt_schema", "TEXT"),
                ("source_table", "TEXT"),
                ("target_table", "TEXT"),
                ("source_tables_list", "TEXT"),
                ("sync_mode", "TEXT DEFAULT 'full'"),
                ("save_mode", "TEXT DEFAULT 'append'"),
                ("column_mapping", "TEXT"),
                ("field_ide", "TEXT DEFAULT 'origin'"),
                ("incremental_column", "TEXT"),
                ("incremental_value", "TEXT"),
                ("batch_size", "INTEGER DEFAULT 1000"),
                ("source_where", "TEXT"),
                ("error_threshold", "INTEGER DEFAULT 0"),
                ("realtime_enabled", "INTEGER DEFAULT 0"),
                ("flink_config", "TEXT"),
                ("full_db_migrate", "INTEGER DEFAULT 0"),
                ("validate_before_run", "INTEGER DEFAULT 0"),
                ("verify_after_run", "INTEGER DEFAULT 0"),
                ("precheck_sample_rows", "INTEGER DEFAULT 20"),
                ("exclude_tables", "TEXT"),   # JSON 排除表清单（对标 KDTS「排除指定表」）
                ("type_mapping", "TEXT"),     # JSON 自定义类型映射（此前漏列，API 收了存不进）
                ("parallel_tables", "INTEGER DEFAULT 1"),  # 多表并行迁移并行度
            ]:
                try:
                    conn.execute(f"ALTER TABLE sync_tasks ADD COLUMN {col} {typedef}")
                except Exception:
                    pass  # 列已存在或表刚建好，忽略

            # 迁移：插件主机状态表（插件服务端化）—— 幂等建表，供存量 DB 补齐
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS plugin_host_state ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "host_id INTEGER, "
                    "host_key TEXT NOT NULL, "
                    "plugin_id TEXT NOT NULL, "
                    "status TEXT DEFAULT 'uninstalled', "
                    "version TEXT, "
                    "method TEXT, "
                    "extract_dir TEXT, "
                    "found_paths TEXT, "
                    "message TEXT, "
                    "installed_at TEXT, "
                    "updated_at TEXT, "
                    "UNIQUE(host_key, plugin_id))")
            except Exception:
                pass  # 表已存在，忽略

            # 迁移：数据库适配器表（可插拔数据库类型）—— 幂等建表，供存量 DB 补齐
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS db_adapters ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "db_type TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL, "
                    "category TEXT DEFAULT 'custom', default_port INTEGER, "
                    "icon TEXT DEFAULT 'bi-box-seam', description TEXT DEFAULT '', "
                    "enabled INTEGER DEFAULT 1, "
                    "backup_modes TEXT DEFAULT '[\"logical\"]', "
                    "supports_incremental INTEGER DEFAULT 0, "
                    "supports_full_instance INTEGER DEFAULT 0, "
                    "supports_sync INTEGER DEFAULT 0, "
                    "client_tools TEXT DEFAULT '[]', skip_client_check INTEGER DEFAULT 0, "
                    "script_backup_full TEXT DEFAULT '', "
                    "script_backup_incremental TEXT DEFAULT '', "
                    "script_backup_full_instance TEXT DEFAULT '', "
                    "script_restore TEXT DEFAULT '', script_verify TEXT DEFAULT '', "
                    "script_list_dbs TEXT DEFAULT '', script_test_conn TEXT DEFAULT '', "
                    "artifact_dir TEXT DEFAULT '', timeout_sec INTEGER DEFAULT 7200, "
                    "params TEXT DEFAULT '{}', builtin INTEGER DEFAULT 0, "
                    "created_by TEXT, created_at TEXT, updated_at TEXT)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_db_adapters_enabled "
                             "ON db_adapters(enabled, db_type)")
            except Exception:
                pass  # 表已存在，忽略

            # 迁移：RBAC 用户表（多用户/角色/权限）—— 幂等建表
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS users ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "username TEXT NOT NULL UNIQUE, "
                    "display_name TEXT DEFAULT '', "
                    "email TEXT DEFAULT '', "
                    "password_hash TEXT NOT NULL, "
                    "password_algo TEXT DEFAULT 'pbkdf2_sha256', "
                    "role TEXT NOT NULL DEFAULT 'viewer', "   # admin/operator/viewer
                    "permissions TEXT DEFAULT '', "          # 逗号分隔，附加权限
                    "enabled INTEGER DEFAULT 1, "
                    "must_change_password INTEGER DEFAULT 0, "
                    "failed_count INTEGER DEFAULT 0, "
                    "locked_until TEXT, "
                    "last_login_at TEXT, last_login_ip TEXT, "
                    "created_at TEXT, updated_at TEXT, "
                    "created_by TEXT DEFAULT '')")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_users_role ON users(role, enabled)")
            except Exception:
                pass  # 表已存在，忽略

            # 三员管理配套列（账号级登录锁定）——幂等补齐存量库
            for _col, _def in (("failed_count", "INTEGER DEFAULT 0"),
                               ("locked_until", "TEXT")):
                try:
                    conn.execute(f"ALTER TABLE users ADD COLUMN {_col} {_def}")
                except Exception:
                    pass

            # 迁移：网络设备令牌管理表与自动备份扩展列
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS netdev_tokens ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "name TEXT NOT NULL, "
                    "auth_mode TEXT DEFAULT 'password', "
                    "username TEXT NOT NULL, "
                    "password TEXT, "
                    "enable_password TEXT, "
                    "private_key TEXT, "
                    "remark TEXT DEFAULT '', "
                    "created_at TEXT, updated_at TEXT)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_netdev_tokens_name ON netdev_tokens(name)")
            except Exception:
                pass

            for _col, _def in (
                ("token_id", "INTEGER"),
                ("schedule_enabled", "INTEGER DEFAULT 0"),
                ("schedule_type", "TEXT DEFAULT 'none'"),
                ("schedule_expr", "TEXT DEFAULT '02:00'"),
                ("last_scheduled_run", "TEXT DEFAULT ''"),
            ):
                try:
                    conn.execute(f"ALTER TABLE netdev_devices ADD COLUMN {_col} {_def}")
                except Exception:
                    pass

            from core.test_records import init_schema as init_acceptance_schema
            init_acceptance_schema(conn)
            from core.os_backup import init_schema as init_os_backup_schema
            init_os_backup_schema(conn)

            conn.commit()
        finally:
            if close_conn:
                conn.close()
            if backend == "sqlite" and close_conn:
                # schema 可能刚重建过库文件：让各线程缓存的连接失效，
                # 否则复用连接会读到被替换掉的旧 inode（测试重建库尤甚）。
                bump_conn_generation()
                reset_thread_conn()


def execute(sql: str, params: tuple = ()) -> int:
    with _write_lock:
        conn = get_conn()
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


def execute_rowcount(sql: str, params: tuple = ()) -> int:
    """执行写语句并返回真实影响行数（用于状态机 CAS 抢占）。

    execute() 返回 lastrowid，无法区分「更新了 1 行」与「WHERE 条件未命中」；
    SQLite 的 cursor.rowcount 对 UPDATE/DELETE 即为影响行数。
    """
    with _write_lock:
        conn = get_conn()
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def query(sql: str, params: tuple = ()) -> list[dict]:
    conn = get_conn()
    try:
        cur = conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def query_one(sql: str, params: tuple = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


# ------------------------- 插件主机状态（plugin_host_state） -------------------------
# 插件服务端化：以「主机 × 插件」二维维度持久化安装状态。
# 权威状态落此表；core/plugins/state/*.json 仅承载实时安装进度。
_PLUGIN_STATE_FIELDS = (
    "host_id", "status", "version", "method", "extract_dir",
    "found_paths", "message", "installed_at", "updated_at",
)


def upsert_sql(table: str, cols: list, conflict_cols: list,
               update_cols: list) -> str:
    """按当前后端生成 upsert 语句（占位符统一为 ?，由适配层翻译）。

    sqlite/postgresql: ON CONFLICT(...) DO UPDATE SET c=excluded.c
    mysql:             ON DUPLICATE KEY UPDATE c=VALUES(c)
    """
    if _ACTIVE["backend"] == "mysql":
        sets = ",".join(f"{c}=VALUES({c})" for c in update_cols)
        return (f"INSERT INTO {table} ({','.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))}) "
                f"ON DUPLICATE KEY UPDATE {sets}")
    sets = ",".join(f"{c}=excluded.{c}" for c in update_cols)
    return (f"INSERT INTO {table} ({','.join(cols)}) "
            f"VALUES ({','.join('?' * len(cols))}) "
            f"ON CONFLICT({','.join(conflict_cols)}) DO UPDATE SET {sets}")


def upsert_plugin_host_state(host_key: str, plugin_id: str, fields: dict) -> int:
    """按 (host_key, plugin_id) 幂等 upsert 一条插件主机状态。

    fields 中可含 host_id/status/version/method/extract_dir/found_paths/
    message/installed_at/updated_at；host_key 与 plugin_id 由入参决定。
    返回受影响行的 rowid。
    """
    data = {k: fields.get(k) for k in _PLUGIN_STATE_FIELDS}
    data["host_key"] = host_key
    data["plugin_id"] = plugin_id
    data.setdefault("status", "uninstalled")
    data.setdefault("updated_at", now_iso())
    cols = list(data.keys())
    update_cols = [c for c in cols if c not in ("host_key", "plugin_id")]
    sql = upsert_sql("plugin_host_state", cols, ["host_key", "plugin_id"],
                     update_cols)
    return execute(sql, tuple(data.values()))


def get_plugin_host_state(host_key: str, plugin_id: str) -> dict | None:
    """按 (host_key, plugin_id) 查询单条插件主机状态。"""
    return query_one(
        "SELECT * FROM plugin_host_state WHERE host_key=? AND plugin_id=?",
        (host_key, plugin_id),
    )


def list_plugin_host_state(host_key: str | None = None,
                           plugin_id: str | None = None) -> list[dict]:
    """查询插件主机状态，可按 host_key / plugin_id 过滤。"""
    sql = "SELECT * FROM plugin_host_state WHERE 1=1"
    params: list = []
    if host_key:
        sql += " AND host_key=?"
        params.append(host_key)
    if plugin_id:
        sql += " AND plugin_id=?"
        params.append(plugin_id)
    sql += " ORDER BY updated_at DESC"
    return query(sql, tuple(params))


def delete_plugin_host_state(host_key: str, plugin_id: str) -> None:
    """删除指定 (host_key, plugin_id) 的插件主机状态。"""
    execute(
        "DELETE FROM plugin_host_state WHERE host_key=? AND plugin_id=?",
        (host_key, plugin_id),
    )


# ------------------------- 加密（敏感字段） -------------------------
def _derive_key(key: str) -> bytes:
    return hashlib.sha256(key.encode("utf-8")).digest()


def _sm4_key() -> bytes:
    """凭据加密 SM4 密钥（128 位，派生自 SECRET_KEY）。"""
    return hashlib.sha256(("sm4:" + config.SECRET_KEY).encode("utf-8")).digest()[:16]


def encrypt_secret(plain: str) -> str:
    """敏感字段高强度加密存储：国密 SM4-128-GCM（随机 nonce，AEAD 认证）。

    格式 ``sm4v1:base64(nonce||ciphertext||tag)``。历史 ``enc:`` 前缀
    （轻量混淆）由 decrypt_secret 兼容读取；新写入一律高强度。
    """
    if not plain:
        return ""
    from cryptography.hazmat.primitives.ciphers import (
        Cipher, algorithms, modes)
    key = _sm4_key()
    nonce = os.urandom(12)
    enc = Cipher(algorithms.SM4(key), modes.GCM(nonce)).encryptor()
    body = enc.update(plain.encode("utf-8"))
    enc.finalize()
    ct = body + enc.tag   # GCM tag 在 encryptor.tag 属性
    return "sm4v1:" + base64.b64encode(nonce + ct).decode("ascii")


def _decrypt_sm4v1(token: str) -> str:
    from cryptography.hazmat.primitives.ciphers import (
        Cipher, algorithms, modes)
    data = base64.b64decode(token)
    nonce, ct = data[:12], data[12:]
    if len(ct) < 16:
        raise ValueError("密文过短（缺 GCM tag）")
    tag, body = ct[-16:], ct[:-16]
    dec = Cipher(algorithms.SM4(_sm4_key()),
                 modes.GCM(nonce, tag)).decryptor()
    return (dec.update(body) + dec.finalize()).decode("utf-8", "ignore")


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    if token.startswith("sm4v1:"):
        try:
            return _decrypt_sm4v1(token[6:])
        except Exception:
            # 密钥轮换/记录损坏时返回空（SM4 认证失败绝不静默给错值）
            return ""
    if token.startswith("enc:"):
        token = token[4:]
        data = base64.b64decode(token)
        k = _derive_key(config.SECRET_KEY)
        return bytes(b ^ k[i % len(k)] for i, b in enumerate(data)).decode("utf-8", "ignore")
    return token  # 兼容明文


def mask_secret(token: str) -> str:
    if not token:
        return ""
    return "******" if token else ""


# ------------------------- 工具函数 -------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _default_next_quarter() -> str:
    """返回下一个季度第一天的 ISO 时间（用于 drill_schedule.next_run 默认值）。"""
    now = datetime.now()
    q = (now.month - 1) // 3
    next_q_month = (q + 1) * 3 + 1
    year = now.year + (next_q_month - 1) // 12
    month = (next_q_month - 1) % 12 + 1
    return datetime(year, month, 1).isoformat(timespec="seconds")


def human_size(n: int) -> str:
    if n is None:
        return "0 B"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} EB"


def sha256_stream(fp, chunk_size: int = 1 << 20) -> str:
    """对已打开的文件对象计算 sha256（tar 成员流、网络流等）。

    ``sha256_file`` 只接受路径；磁带/压缩包内的成员只能拿到文件对象，
    此前 tape.py / synology.py 各自又写了一份循环，统一收敛到这里。
    """
    h = hashlib.sha256()
    for chunk in iter(lambda: fp.read(chunk_size), b""):
        h.update(chunk)
    return h.hexdigest()


def normalize_sha256(value) -> str:
    """兼容历史裸 SHA256 与引擎的 sha256: 前缀，未知算法返回空。"""
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest[7:]
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


def sha256_file(path: str) -> str:
    with open(path, "rb") as f:
        return sha256_stream(f, 65536)


def get_logger(name: str = "backup") -> logging.Logger:
    """获取统一 logger。

    统一委托给 core.logging_setup：
      - 目录可写性兜底（配置目录不可写时降级到用户目录/临时目录）
      - 按大小轮转（platform.log / error.log），容器与可执行文件长期运行不撑盘
      - 输出整体脱敏（口令/令牌/连接串不会落盘）
      - 附带崩溃兜底与启动横幅

    保持本函数签名不变，历史上 40+ 处 ``db.get_logger(...)`` 调用无需改动。
    """
    from core import logging_setup
    return logging_setup.get_logger(name)


def add_log(level: str, source: str, message: str, task_id: int = None,
            record_id: int = None, detail: str = "",
            log_path: str = "") -> None:
    """写一条系统日志。

    新增关联字段（task_id / record_id / detail / log_path）用于把日志与
    具体任务、备份记录、操作日志文件串起来，排查时可从任一入口回溯全链路。
    """
    # 日志与明细里经常带完整远端命令（mysqldump -p'xxx' / PGPASSWORD=...
    # / ksql -W ... / sqlcmd -P ...），统一脱敏后再落库，避免口令明文长期
    # 存在 system_logs 与详情弹窗里（redact 内部有零开销快路径）。
    try:
        from core.redact import redact as _redact
        message = _redact(message)
        detail = _redact(detail)
    except Exception:  # noqa: BLE001
        pass
    try:
        execute(
            "INSERT INTO system_logs(ts, level, source, message, task_id, "
            "record_id, detail, log_path) VALUES (?,?,?,?,?,?,?,?)",
            (now_iso(), level, source, message, task_id, record_id, detail, log_path),
        )
    except Exception:
        # 旧库尚未迁移列时退化为四列写入，保证日志不丢
        try:
            execute(
                "INSERT INTO system_logs(ts, level, source, message) VALUES (?,?,?,?)",
                (now_iso(), level, source, str(message)[:4000]),
            )
        except Exception:
            pass


# ------------------------- 系统配置（键值） -------------------------
def get_system_config(key: str, default=None):
    row = query_one(f"SELECT value FROM system_config WHERE {qcol('key')}=?", (key,))
    return row["value"] if row else default


def set_system_config(key: str, value) -> None:
    with _write_lock:
        conn = get_conn()
        try:
            if _ACTIVE["backend"] == "mysql":
                conn.execute(
                    "INSERT INTO system_config(`key`, value) VALUES(?, ?) "
                    "ON DUPLICATE KEY UPDATE value=VALUES(value)",
                    (key, str(value)))
            else:
                conn.execute(
                    "INSERT INTO system_config(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)))
            conn.commit()
        finally:
            conn.close()


def _seed_system_config(conn, key: str, value, backend: str = None) -> None:
    """init_schema 阶段写入默认配置（仅当 key 不存在时），不依赖 _write_lock。"""
    import json
    b = backend or _ACTIVE["backend"]
    k = f"`key`" if b == "mysql" else "key"
    cur = conn.execute(f"SELECT 1 FROM system_config WHERE {k}=?", (key,))
    if cur.fetchone():
        return
    conn.execute(
        f"INSERT INTO system_config({k}, value) VALUES(?, ?)",
        (key, json.dumps(value, ensure_ascii=False)))
