# -*- coding: utf-8 -*-
"""新建库自动发现：能力判定改为「引擎是否覆盖 list_databases」。

历史缺陷：白名单硬编码 11 个库型，漏掉 TiDB/OceanBase/瀚高/优炫/MogDB/
AntDB/GaussDB 等协议兼容引擎（它们继承 MySQL/PG 的列库实现），
导致这些库型「自动纳管」直接回「该引擎未实现列库通道」——功能形同虚设。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)

from core.auto_discover import discover_capability  # noqa: E402


def test_protocol_compat_engines_inherit_discovery():
    """继承同族引擎的库型必须自动获得列库能力（无需逐个登记）。"""
    for db_type in ("mysql", "mariadb", "postgresql", "kingbase", "dameng",
                    "oracle", "sqlserver", "mongodb", "redis",
                    "tidb", "oceanbase", "highgo", "uxdb", "mogdb",
                    "antdb", "fusiondb", "gaussdb", "vastbase", "polardb_pg"):
        ok, why = discover_capability(db_type)
        assert ok is True, "%s 应支持自动发现，实际: %s" % (db_type, why)


def test_engine_without_override_is_reported_honestly():
    """没有列库实现的引擎必须明确说「没有列库通道」，不能沉默。"""
    ok, why = discover_capability("db2")
    assert ok is False
    assert "列库通道" in why or "list_databases" in why


def test_unknown_type_reports_not_registered():
    ok, why = discover_capability("no_such_db")
    assert ok is False
    assert "未注册" in why


def test_discover_for_unknown_task_is_safe():
    """任务不存在/库型不支持时返回结构化失败，绝不抛异常。"""
    from core.auto_discover import discover_for_task
    res = discover_for_task(999999)
    assert res["ok"] is False
