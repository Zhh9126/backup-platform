# -*- coding: utf-8 -*-
"""文件备份的 Agent 通道（免 SSH）回归。

前端在文件任务的「远程主机」下拉里用 ``agent:<id>`` 表示 Agent 通道；
后端 file 引擎按前缀解析成 Agent 客户端（paramiko 兼容），预检也必须按同一
规则探测通道，而不是拿 ``agent:13`` 当主机名去找纳管 SSH 主机。
"""
import pytest

import core.db as db
from core import backup_precheck
from core.engines import file as file_engine


def test_is_agent_ref_boundaries():
    assert file_engine.is_agent_ref("agent:12")
    assert file_engine.is_agent_ref("AGENT:3")
    assert not file_engine.is_agent_ref("root@10.0.0.1:22")
    assert not file_engine.is_agent_ref("10.0.0.1")
    assert not file_engine.is_agent_ref("")


@pytest.fixture
def agent_row(monkeypatch):
    row = {"id": 12, "name": "file-agent", "hostname": "10.0.0.9",
           "port": 8466, "enabled": 1,
           "token": db.encrypt_secret("abcdefghijklmnop")}
    monkeypatch.setattr("core.agent_hosts.get_by_id",
                        lambda aid: dict(row) if int(aid) == 12 else {})
    return row


def test_agent_channel_client_uses_record(agent_row, monkeypatch):
    calls = {}

    def _fake_connect(host, port, token, timeout=30):
        calls.update({"host": host, "port": port, "token": token})
        return object()

    monkeypatch.setattr("core.agent_client.connect_agent", _fake_connect)
    assert file_engine._agent_channel_client("agent:12") is not None
    assert calls == {"host": "10.0.0.9", "port": 8466,
                     "token": "abcdefghijklmnop"}


def test_unknown_agent_is_actionable(monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id", lambda aid: {})
    with pytest.raises(ValueError) as ei:
        file_engine._agent_channel_client("agent:99")
    assert "不存在" in str(ei.value)


def test_disabled_agent_is_rejected(agent_row, monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id",
                        lambda aid: dict(agent_row, enabled=0))
    with pytest.raises(ValueError) as ei:
        file_engine._agent_channel_client("agent:12")
    assert "已停用" in str(ei.value)


def test_bad_ref_format(monkeypatch):
    with pytest.raises(ValueError) as ei:
        file_engine._agent_channel_client("agent:abc")
    assert "agent:<id>" in str(ei.value)


def test_precheck_file_agent_channel_passes(agent_row, monkeypatch):
    """预检对 file 任务走 Agent 引用：连通即 pass，文案写明 Agent 通道。"""
    monkeypatch.setattr("core.engines.file._get_ssh_client", lambda ref, **kw: object())
    level, msg = backup_precheck._file_channel_probe("agent:12")
    assert level == "pass"
    assert "Agent 通道连通" in msg and "10.0.0.9" in msg


def test_precheck_file_channel_failure_is_explicit(monkeypatch):
    def _boom(ref, **kw):
        raise RuntimeError("No route to host")

    monkeypatch.setattr("core.engines.file._get_ssh_client", _boom)
    level, msg = backup_precheck._file_channel_probe("agent:12")
    assert level == "fail"
    assert "Agent 通道不可达" in msg and "No route to host" in msg


def test_precheck_file_ssh_channel_still_named_ssh(monkeypatch):
    monkeypatch.setattr("core.engines.file._get_ssh_client", lambda ref, **kw: object())
    level, msg = backup_precheck._file_channel_probe("root@10.0.0.9:22")
    assert level == "pass" and "SSH 通道连通" in msg
