# -*- coding: utf-8 -*-
"""P1-3：SQL Server Always On 感知（角色判定 + 辅助副本强制 COPY_ONLY）。

无在线 SQL Server 环境，故验证「角色解析」与「备份语句/消息契约」；
真机行为待有 AG 环境时按 README 的验证口径补测。
"""
import inspect
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ.setdefault("META_DB_PATH", "/tmp/ag_test_meta.db")
os.environ.setdefault("BACKUP_ROOT", "/tmp/ag_test_root")
sys.path.insert(0, _ROOT)

from core.engines.sqlserver import SQLServerEngine  # noqa: E402


def _engine(out_text="", rc=0):
    eng = SQLServerEngine.__new__(SQLServerEngine)
    eng.task = {"id": 1, "db_type": "sqlserver", "host": "10.0.0.1",
                "db_name": "erp", "username": "sa", "password": "x",
                "extra_options": json.dumps({})}
    eng._exec_tsql = lambda tsql, ssh_host=None, timeout=0, col_sep=None: (
        rc, out_text, "")
    return eng


def test_ag_role_primary_and_secondary():
    assert _engine("PRIMARY\n")._ag_role() == "PRIMARY"
    assert _engine("SECONDARY\n")._ag_role() == "SECONDARY"
    assert _engine("RESOLVING\n")._ag_role() == "RESOLVING"


def test_ag_role_non_ag_or_error():
    # 未启用 AG：查询返回空集
    assert _engine("")._ag_role() == ""
    # 查询失败（老版本无 DMV / 无权限）如实返回空，不影响备份主流程
    assert _engine("", rc=1)._ag_role() == ""


def test_ag_primary_name_parse():
    out = "sqlnode2\n(1 rows affected)\n"
    assert _engine(out)._ag_primary_name() == "sqlnode2"
    assert _engine("")._ag_primary_name() == ""


def test_backup_tsql_contract():
    """备份语句必须带 copy_only 占位，且消息附 AG 说明（源码级契约）。"""
    src = inspect.getsource(SQLServerEngine._backup_remote)
    assert "COPY_ONLY" in src
    assert "{copy_only}" in src
    assert "_ag_role(" in src and "_ag_primary_name(" in src
    assert "ag_note" in src
    # 辅助副本：明确提示改连监听器/主副本
    assert "辅助副本" in src and "AG 监听器" in src
    # 主副本 / 故障转移中都要有可见提示
    assert "Always On 主副本" in src
    assert "RESOLVING" in src
