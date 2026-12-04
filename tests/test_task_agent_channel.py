# -*- coding: utf-8 -*-
"""备份任务「连接方式 = Agent 代理」的通道解析回归。

表单选 Agent 后写入 extra_options.agent_host_id，通道解析必须**以该 Agent 为准**：
不再按数据库地址去猜 Agent/SSH，也不允许静默回退 SSH（否则用户明明选了 Agent
却被要求填 SSH 密码）。记录不存在/已停用必须给出可执行的中文原因。
"""
import json

import pytest

import core.db as db
from core import remote_dump


def _task(extra):
    return {"id": 1, "db_type": "mysql", "host": "10.0.0.9", "port": 3306,
            "extra_options": json.dumps(extra, ensure_ascii=False)}


@pytest.fixture
def agent_row(monkeypatch):
    row = {"id": 7, "name": "db-agent", "hostname": "10.0.0.9",
           "port": 8466, "host_key": "agent@10.0.0.9:8466",
           "transport": "agent", "enabled": 1,
           "token": db.encrypt_secret("abcdefghijklmnop")}
    monkeypatch.setattr("core.agent_hosts.get_by_id",
                        lambda aid: dict(row) if int(aid) == 7 else {})
    return row


def test_agent_host_id_resolves_agent_channel(agent_row):
    h = remote_dump.resolve_ssh_host(_task({"agent_host_id": 7}))
    assert h["transport"] == "agent"
    assert h["hostname"] == "10.0.0.9"
    assert h["port"] == 8466
    assert h["agent_token"] == "abcdefghijklmnop"
    assert "Agent" in (h.get("remark") or "")


def test_agent_host_id_wins_over_ssh_cred(agent_row):
    """显式选 Agent 时不得被任务内 SSH 凭据抢走（切换连接方式后残留的旧配置）。"""
    t = _task({"agent_host_id": 7,
               "ssh_cred": {"host": "10.0.0.9", "username": "root",
                            "password": ""}})
    assert remote_dump.resolve_ssh_host(t)["transport"] == "agent"


def test_unknown_agent_id_is_actionable(monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id", lambda aid: {})
    with pytest.raises(ValueError) as ei:
        remote_dump.resolve_ssh_host(_task({"agent_host_id": 999}))
    assert "不存在" in str(ei.value)


def test_disabled_agent_is_rejected(agent_row, monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id",
                        lambda aid: dict(agent_row, enabled=0))
    with pytest.raises(ValueError) as ei:
        remote_dump.resolve_ssh_host(_task({"agent_host_id": 7}))
    assert "已停用" in str(ei.value)


def test_agent_without_hostname_is_rejected(agent_row, monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id",
                        lambda aid: dict(agent_row, hostname=""))
    with pytest.raises(ValueError) as ei:
        remote_dump.resolve_ssh_host(_task({"agent_host_id": 7}))
    assert "未登记主机地址" in str(ei.value)
