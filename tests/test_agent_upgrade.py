# -*- coding: utf-8 -*-
"""Agent 自动升级：版本比对 / 维护窗口 / 策略 / 计划 / 执行边界。

背景：此前 Agent 只有"一键安装"，没有版本计划与批量升级入口，多台主机无法
运维。本模块把升级做成"计划 → 一键/窗口自动 → 历史"，并复用幂等部署
（失败自动回滚）。本文件锁住纯逻辑部分（真机升级由 e2e 脚本覆盖）。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="agent_up_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["SCHEDULER_ENABLED"] = "0"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core import agent_upgrade as au  # noqa: E402


@pytest.fixture(autouse=True)
def _db():
    import core.db as db
    db.init_schema()
    db.set_system_config(au.CFG_AUTO, "off")
    db.set_system_config(au.CFG_WINDOW, "02:00-05:00")
    db.set_system_config(au.CFG_BATCH, "3")
    yield


def test_version_compare():
    assert au._vt("1.2.10") > au._vt("1.2.9")      # 数字比较，不是字符串
    assert au._vt("v1.5.0") == au._vt("1.5.0")
    assert au._vt("") == (0, 0, 0)
    assert au._vt("1.5") < au._vt("1.5.1")


def test_window_parse_and_cross_midnight():
    assert au._parse_window("02:00-05:00") == (120, 300)
    assert au._parse_window("23:00-02:00") == (1380, 120)
    assert au._parse_window("bad") is None
    assert au._parse_window("25:00-01:00") is None


def test_in_window_normal_and_cross_day():
    import time
    import core.db as db

    def ts(h, m):
        lt = time.localtime()
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))

    db.set_system_config(au.CFG_WINDOW, "02:00-05:00")
    assert au.in_window(ts(3, 0)) is True
    assert au.in_window(ts(1, 0)) is False
    assert au.in_window(ts(5, 0)) is False          # 右开区间
    db.set_system_config(au.CFG_WINDOW, "23:00-02:00")
    assert au.in_window(ts(23, 30)) is True
    assert au.in_window(ts(1, 0)) is True
    assert au.in_window(ts(12, 0)) is False


def test_config_validation():
    cfg = au.config_set(mode="auto", window="01:30-04:30", batch=5, operator="ut")
    assert cfg == {"mode": "auto", "window": "01:30-04:30", "batch": 5}
    with pytest.raises(ValueError):
        au.config_set(mode="always")
    with pytest.raises(ValueError):
        au.config_set(window="25:99-26:00")
    with pytest.raises(ValueError):
        au.config_set(batch="abc")


def test_plan_shape(monkeypatch):
    from core import agent_hosts
    monkeypatch.setattr(agent_hosts, "list_hosts", lambda *a, **k: [
        {"id": 7, "name": "a171", "hostname": "192.168.220.171",
         "port": 8466, "agent_version": "1.4.0", "enabled": 1},
        {"id": 8, "name": "a170", "hostname": "192.168.220.170",
         "port": 8466, "agent_version": "1.5.0", "enabled": 1},
    ])
    monkeypatch.setattr(au, "latest", lambda: {"ok": True, "version": "1.5.0"})
    monkeypatch.setattr(au, "_ssh_host_for_agent",
                        lambda a: {"id": 2} if a["id"] == 7 else None)
    p = au.plan()
    assert p["ok"] is True
    a171 = [x for x in p["items"] if x["agent_id"] == 7][0]
    a170 = [x for x in p["items"] if x["agent_id"] == 8][0]
    assert a171["need_upgrade"] is True and a171["upgradable"] is True
    assert a170["need_upgrade"] is False
    # 缺 SSH 通道的主机：需升级但不可升级，并给出原因
    assert a170["upgradable"] is False
    assert "SSH" in a170["reason"]


def test_upgrade_one_without_ssh_raises(monkeypatch):
    from core import agent_hosts
    monkeypatch.setattr(agent_hosts, "get_by_id", lambda i: {
        "id": 9, "name": "nope", "hostname": "10.0.0.9", "port": 8466})
    monkeypatch.setattr(au, "_ssh_host_for_agent", lambda a: None)
    with pytest.raises(ValueError) as ei:
        au.upgrade_one(9)
    assert "SSH" in str(ei.value)


def test_auto_tick_skips_when_not_auto():
    au.config_set(mode="off")
    r = au.auto_tick()
    assert r["skipped"] is True and "off" in r["reason"]


def test_auto_tick_skips_outside_window(monkeypatch):
    import core.db as db
    au.config_set(mode="auto", window="02:00-05:00")
    monkeypatch.setattr(au, "in_window", lambda now=None: False)
    r = au.auto_tick()
    assert r["skipped"] is True and "维护窗口" in r["reason"]


def test_auto_tick_upgrades_only_pending(monkeypatch):
    au.config_set(mode="auto", window="00:00-23:59", batch=2)
    monkeypatch.setattr(au, "in_window", lambda now=None: True)
    monkeypatch.setattr(au, "plan", lambda: {
        "ok": True, "latest": {"version": "1.5.0"}, "pending": 3,
        "items": [
            {"agent_id": 1, "need_upgrade": True, "upgradable": True},
            {"agent_id": 2, "need_upgrade": True, "upgradable": True},
            {"agent_id": 3, "need_upgrade": True, "upgradable": True},
            {"agent_id": 4, "need_upgrade": False, "upgradable": True},
        ]})
    called = {}

    def _fake(agent_ids=None, all_pending=False, operator="", platform_url=""):
        called["ids"] = agent_ids
        return {"ok": True, "message": "ok"}

    monkeypatch.setattr(au, "upgrade_many", _fake)
    r = au.auto_tick()
    assert r["skipped"] is False
    assert called["ids"] == [1, 2]          # 只取每批台数（batch=2）


def test_history_table_and_write():
    au._ensure_log_table()
    rows = au.history(10)
    assert isinstance(rows, list)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
