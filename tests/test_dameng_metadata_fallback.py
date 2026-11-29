# -*- coding: utf-8 -*-
"""达梦 JDBC 逻辑通道的元数据降级与「对象可读性预检」（2026-11-27 DM7 现场）。

现场：DM7 上 ``SYSDBA.SYSALERTHISTORIES`` 在 ``all_tables`` 有登记但
``SELECT`` 报 ``Invalid table or view name``；预检全绿、备份才失败。

覆盖：
1. 表清单三级降级：all_tables → SYSOBJECTS → JDBC 元数据；
2. 列元数据三级降级：all_tab_columns → SYSCOLUMNS → JDBC getColumns；
3. SYSCOLUMNS 的可空性 0/1 与 Y/N 归一；
4. 预检新项 object_readability：坏表→warn、全好→pass、元数据失败→fail。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="dm_meta_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.engines.dameng_jdbc import DamengJDBCEngine  # noqa: E402


def _task(**kw):
    task = {"id": 0, "name": "dm7", "db_type": "dameng", "host": "10.2.24.12",
            "port": 5238, "username": "SYSDBA", "password": "pw",
            "db_name": "", "backup_mode": "logical", "extra_options": "{}"}
    task.update(kw)
    return task


class _Cur:
    def __init__(self, box):
        self.box = box

    def execute(self, sql, params=None):
        self.box["sql"].append((sql, params))
        for pat, action in self.box["rules"]:
            if pat in sql:
                if isinstance(action, Exception):
                    raise action
                self.box["rows"] = action
                return
        self.box["rows"] = []

    def fetchall(self):
        return self.box["rows"]

    def fetchone(self):
        return (self.box["rows"] or [None])[0]

    def close(self):
        pass


class _Conn:
    def __init__(self, rules):
        self.box = {"rules": rules, "sql": [], "rows": []}
        self.jconn = None

    def cursor(self):
        return _Cur(self.box)

    def close(self):
        pass


# --------------------------------------------------------------------- #
# 1) 表清单降级
# --------------------------------------------------------------------- #
def test_tables_falls_back_to_sysobjects_when_all_tables_missing():
    conn = _Conn([("all_tables", RuntimeError("Invalid table or view name [ALL_TABLES]")),
                  ("SYSOBJECTS", [("SYSDBA", "T_ORDER"), ("SYSDBA", "T_USER")])])
    eng = DamengJDBCEngine(_task(), _TMP)
    assert eng._tables(conn) == ["SYSDBA.T_ORDER", "SYSDBA.T_USER"]
    assert eng._meta_source == "sysobjects"


def test_tables_falls_back_to_jdbc_metadata_last():
    class _Meta(object):
        def __init__(self):
            self._rows = [("SYSDBA", "T1")]
            self._i = -1

        def next(self):
            self._i += 1
            return self._i < len(self._rows)

        def getString(self, name):
            return self._rows[self._i][0 if name == "TABLE_SCHEM" else 1]

        def close(self):
            pass

    class _Md(object):
        def getTables(self, *a, **k):
            return _Meta()

    class _JConn(object):
        def getMetaData(self):
            return _Md()

    conn = _Conn([("all_tables", RuntimeError("boom")),
                  ("SYSOBJECTS", RuntimeError("boom"))])
    conn.jconn = _JConn()
    eng = DamengJDBCEngine(_task(), _TMP)
    assert eng._tables(conn) == ["SYSDBA.T1"]
    assert eng._meta_source == "jdbc_metadata"


def test_tables_raises_actionable_error_when_all_fail():
    conn = _Conn([("all_tables", RuntimeError("boom1")),
                  ("SYSOBJECTS", RuntimeError("boom2"))])
    eng = DamengJDBCEngine(_task(), _TMP)
    try:
        eng._tables(conn)
    except RuntimeError as e:
        msg = str(e)
        assert "all_tables" in msg and "SYSOBJECTS" in msg
        return
    raise AssertionError("三条元数据链路都失败时必须如实失败")


# --------------------------------------------------------------------- #
# 2) 列元数据降级
# --------------------------------------------------------------------- #
def test_columns_fall_back_to_syscolumns_with_nullable_0_1():
    conn = _Conn([("all_tab_columns", RuntimeError("Invalid table or view name")),
                  ("SYSCOLUMNS", [("ID", "INT", 4, 10, 0, 0),
                                  ("NAME", "VARCHAR", 40, None, None, 1)])])
    eng = DamengJDBCEngine(_task(), _TMP)
    ddl, cols, jtypes = eng._table_meta(conn, "SYSDBA.T_ORDER")
    assert cols == ["ID", "NAME"]
    assert '"ID" INT NOT NULL' in ddl
    assert '"NAME" VARCHAR(40)' in ddl and '"NAME" VARCHAR(40) NOT NULL' not in ddl
    assert eng._col_source == "syscolumns"


def test_columns_fall_back_to_jdbc_getcolumns():
    class _Rs(object):
        def __init__(self):
            self._rows = [("ID", "INT", 4)]
            self._i = -1

        def next(self):
            self._i += 1
            return self._i < len(self._rows)

        def getString(self, n):
            return self._rows[self._i][0] if n == "COLUMN_NAME" else self._rows[self._i][1]

        def getInt(self, n):
            return self._rows[self._i][2]

        def close(self):
            pass

    class _Md(object):
        def getColumns(self, *a, **k):
            return _Rs()

    class _JConn(object):
        def getMetaData(self):
            return _Md()

    conn = _Conn([("all_tab_columns", RuntimeError("boom")),
                  ("SYSCOLUMNS", RuntimeError("boom"))])
    conn.jconn = _JConn()
    eng = DamengJDBCEngine(_task(), _TMP)
    ddl, cols, _jt = eng._table_meta(conn, "T1")
    assert cols == ["ID"] and '"ID" INT' in ddl
    assert eng._col_source == "jdbc_metadata"


# --------------------------------------------------------------------- #
# 3) 预检：对象可读性抽样
# --------------------------------------------------------------------- #
def _patch_engine(monkeypatch, tables, bad=(), meta_error=None):
    from core import backup_precheck

    eng = DamengJDBCEngine(_task(), _TMP)
    conn = _Conn([("WHERE 1=0", RuntimeError("Invalid table or view name"))
                  if False else ("__none__", [])])
    # 重新构造：WHERE 1=0 对 bad 表抛错，其余返回空结果
    rules = []
    for t in tables:
        if t in bad:
            rules.append(("FROM \"%s\"" % t.replace(".", "\".\""),
                          RuntimeError("Invalid table or view name [%s]"
                                       % t.rpartition(".")[2])))
    conn = _Conn(rules)

    class _Eng(object):
        def __init__(self, *a, **k):
            self._meta_source = "all_tables"
            self._col_source = "all_tab_columns"

        def _conn(self, database=None):
            return conn

        def _tables(self, c):
            if meta_error:
                raise RuntimeError(meta_error)
            return list(tables)

        def _qi(self, ident):
            return '"%s"' % str(ident).replace(".", '"."')

    monkeypatch.setattr(
        "core.engines.dameng_jdbc.DamengJDBCEngine", _Eng)
    return backup_precheck


def test_precheck_object_readability_warns_on_unreadable(monkeypatch):
    bp = _patch_engine(monkeypatch, ["SYSDBA.T1", "SYSDBA.SYSALERTHISTORIES"],
                       bad=("SYSDBA.SYSALERTHISTORIES",))
    level, msg = bp._sample_object_readability(_task())
    assert level == "warn" and "SYSALERTHISTORIES" in msg
    assert "将跳过" in msg


def test_precheck_object_readability_pass(monkeypatch):
    bp = _patch_engine(monkeypatch, ["SYSDBA.T1", "SYSDBA.T2"])
    level, msg = bp._sample_object_readability(_task())
    assert level == "pass" and "全部可读" in msg and "元数据来源" in msg


def test_precheck_object_readability_fails_when_metadata_broken(monkeypatch):
    bp = _patch_engine(monkeypatch, [], meta_error="三条链路全失败")
    level, msg = bp._sample_object_readability(_task())
    assert level == "fail" and "元数据不可用" in msg
