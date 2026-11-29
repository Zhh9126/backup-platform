# -*- coding: utf-8 -*-
"""备份通道（LAN / LAN-Free）语义单测。

行业语义（与爱数/鼎甲等一致）：
- **LAN-Free**：备份数据流经目标主机上的 Agent（不经业务 LAN 直连数据库）
- **LAN**     ：TCP/IP 直连（SSH / 原生协议），**不使用 Agent**

真机 E2E（/root/e2e/e2e_lanfree_1128.py）已用 192.168.220.171 验证：
lanfree 走 `agent@host:8466` 执行 mysqldump，lan 走 `root@host:22`。这里锁住
"通道是任务级属性、与库型正交、lanfree 不回退"三条硬约束。
"""
import json

import pytest

import config
from core import remote_dump


def _agent_rec(**kw):
    base = {"name": "a1", "host_key": "agent@10.0.0.9:8466",
            "hostname": "10.0.0.9", "port": 8466, "transport": "agent",
            "agent_token": "t", "os_type": "linux"}
    base.update(kw)
    return base


@pytest.fixture()
def fake_agent(monkeypatch):
    """让 resolve_ssh_host 命中一台"在线"Agent。"""
    from core import agent_hosts as ah

    def _get_by_host(host, db_type=""):
        return _agent_rec() if host == "10.0.0.9" else None

    monkeypatch.setattr(ah, "get_by_host", _get_by_host, raising=True)
    monkeypatch.setattr(ah, "get_token", lambda rec: "t", raising=True)

    class _Transport:
        def __init__(self, *a, **kw):
            pass

        def health(self):
            return {"ok": True}

    monkeypatch.setattr("core.agent_client.AgentTransport", _Transport, raising=True)
    return _agent_rec()


def _task(tp, **kw):
    t = {"host": "10.0.0.9", "db_type": "mysql",
         "backup_transport": tp, "extra_options": "{}"}
    t.update(kw)
    return t


def test_transport_enum_declared():
    assert config.BACKUP_TRANSPORTS == ("auto", "lan", "lanfree")
    assert set(config.BACKUP_TRANSPORT_NAMES) == {"auto", "lan", "lanfree"}


def test_lan_never_uses_agent(fake_agent):
    """lan = 纯 TCP/IP 直连：即使主机装了 Agent 也不能用。"""
    h = remote_dump.resolve_ssh_host(_task("lan"))
    assert h is None or "agent_token" not in h
    assert (h or {}).get("transport") != "agent"


def test_lanfree_returns_agent(fake_agent):
    h = remote_dump.resolve_ssh_host(_task("lanfree"))
    assert h and h.get("transport") == "agent"
    assert h.get("port") == 8466


def test_auto_prefers_agent_when_online(fake_agent):
    h = remote_dump.resolve_ssh_host(_task("auto"))
    assert h and h.get("transport") == "agent"


def test_lanfree_without_agent_raises(fake_agent):
    with pytest.raises(ValueError) as ei:
        remote_dump.resolve_ssh_host(_task("lanfree", host="10.0.0.99"))
    assert "LAN-Free" in str(ei.value)


def test_lanfree_on_loopback_raises():
    with pytest.raises(ValueError) as ei:
        remote_dump.resolve_ssh_host(_task("lanfree", host="127.0.0.1"))
    assert "LAN-Free" in str(ei.value)


def test_transport_field_is_task_level_and_overrides_extra(fake_agent):
    """任务列优先于 extra_options.transport（后者是历史兼容入口）。"""
    t = _task("lan")
    t["extra_options"] = json.dumps({"transport": "lanfree"})
    h = remote_dump.resolve_ssh_host(t)
    assert h is None or h.get("transport") != "agent"


def test_san_is_not_a_database_type():
    """LAN-Free 是通道，不是一个数据库类型（历史设计已被纠正）。"""
    from core.engines import ENGINE_REGISTRY
    from core.sync.plugins import registry as sync_registry
    assert "san" not in ENGINE_REGISTRY
    assert "san" not in sync_registry.available()
    # 2026-11-29：LAN-Free(san)/NDMP 已作为「文件/NAS 级通道」登记（走并行队列），
    # 因此不再断言它不在 FILE_LEVEL_BACKUP_TYPES —— 关键是它不能出现在
    # 「数据库」类型集合里（数据库类型下拉/同步插件/迁移适配）。
    assert "san" in config.FILE_LEVEL_BACKUP_TYPES
    assert "san" not in getattr(config, "DATABASE_TYPES", ())


def test_backup_transport_column_exists():
    from core import db
    cols = {r["name"] for r in db.query("PRAGMA table_info(backup_tasks)")}
    assert "backup_transport" in cols
