# -*- coding: utf-8 -*-
"""防勒索「平台级」契约（2026-11-28）。

用户反馈：它是保护**整个平台备份数据**的能力，不该是一个独立菜单功能。
本测试锁住两件事：
1. 入口：主导航不再有独立项，改为系统设置子项（可跳转到完整面板）；
2. 生效范围：默认全开、挂在调度器（备份后/恢复前）、清理侧有 locked+trusted 护栏。
"""
import inspect
import os
import shutil
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="rw_global_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import ransomware_guard as rg  # noqa: E402


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_default_gates_all_on_except_immutable():
    """默认开启：备份后检测 / 恢复门 / 自动隔离 / 保留可信点 / 告警。"""
    cfg = rg.DEFAULTS
    assert cfg["ransomware_auto_scan"] == 1
    assert cfg["ransomware_block_suspect_restore"] == 1
    assert cfg["ransomware_auto_quarantine"] == 1
    assert cfg["ransomware_keep_last_clean"] == 1
    # 不可变需要 CAP_LINUX_IMMUTABLE，默认关但可显式开
    assert cfg["ransomware_fs_immutable"] == 0


def test_mounted_on_scheduler():
    """备份后自动检测、恢复统一安全门都挂在调度器上（覆盖全平台）。"""
    src = _read("core/scheduler.py")
    assert "ransomware_guard.after_backup(" in src
    assert "ransomware_guard.assert_restorable(" in src


def test_cleanup_guards_locked_and_trusted():
    """清理侧护栏：保留锁 + 每任务最后一个可信恢复点都不能被删。"""
    src = _read("core/backup_cleanup.py")
    assert 'if r.get("locked")' in src
    assert "trusted" in src and "task_trusted" in src


def test_coverage_reports_gates():
    cov = rg.coverage()
    assert "gates" in cov and "coverage_pct" in cov
    g = cov["gates"]
    assert g["restore_gate"] is True and g["backup_auto_scan"] is True


def test_menu_moved_into_settings():
    """主导航不再有独立防勒索项；系统设置子菜单里有它。"""
    base = _read("templates/base.html")
    assert 'href="/ransomware" title="防勒索保护' not in base   # 旧独立项
    assert "数据安全" in base
    # 归属系统设置父菜单的 page 列表
    idx = base.find("sysNavParent")
    assert idx > 0
    seg = base[max(0, idx - 400): idx + 400]
    assert "ransomware" in seg


def test_settings_page_links_to_panel():
    html = _read("templates/settings.html")
    assert 'href="/ransomware"' in html
    assert "secSummary" in html


def test_summary_exposes_coverage():
    s = rg.summary()
    assert "coverage" in s and isinstance(s["coverage"], dict)
    assert "gates" in s["coverage"]


def teardown_module(module):
    shutil.rmtree(_TMP, ignore_errors=True)
