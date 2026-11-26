# -*- coding: utf-8 -*-
"""克隆执行通道与预检判定单测（2026-11-26 Agent 通道 + 预检执行侧修复）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import clone_preflight as cp          # noqa: E402
from core import restore_extras_clone as rc     # noqa: E402


REC_ORACLE = {"id": 1, "task_id": 99, "db_type": "oracle", "status": "success",
              "backup_path": "/tmp/no-such.dmp", "checksum": ""}


def test_exec_side_classification():
    assert cp._CLONE_EXEC_SIDE["oracle"] == "channel"
    assert cp._CLONE_EXEC_SIDE["dameng"] == "channel"
    assert cp._CLONE_EXEC_SIDE["mysql"] == "local"
    assert cp._CLONE_EXEC_SIDE["postgresql"] == "local"


def test_preflight_passes_with_agent_channel(monkeypatch):
    """Agent 通道在 → target_tools pass，不要求平台侧 impdp。"""
    monkeypatch.setattr(cp, "_exec_channel", lambda rec: {
        "transport": "agent", "hostname": "192.168.163.195", "port": 8466})
    out = cp.preflight(dict(REC_ORACLE), target_host="127.0.0.1")
    item = [c for c in out["checks"] if c["item"] == "target_tools"][0]
    assert item["level"] == "pass", item
    assert "Agent" in item["message"], item
    # 不再因平台侧缺 impdp 而 fail
    assert not any("impdp" in e for e in out["errors"]), out["errors"]


def test_preflight_passes_with_ssh_channel(monkeypatch):
    monkeypatch.setattr(cp, "_exec_channel", lambda rec: {
        "transport": "ssh", "hostname": "192.168.163.195", "port": 22})
    out = cp.preflight(dict(REC_ORACLE), target_host="127.0.0.1")
    item = [c for c in out["checks"] if c["item"] == "target_tools"][0]
    assert item["level"] == "pass", item
    assert "SSH" in item["message"], item


def test_preflight_local_without_channel_checks_platform_tools(monkeypatch):
    """无通道（平台本机执行）→ 平台侧工具检查 + 三种处置文案。"""
    monkeypatch.setattr(cp, "_exec_channel", lambda rec: None)
    monkeypatch.setattr(cp, "local_tool_available", lambda name: "")
    out = cp.preflight(dict(REC_ORACLE), target_host="127.0.0.1")
    item = [c for c in out["checks"] if c["item"] == "target_tools"][0]
    assert item["level"] == "fail", item
    assert "三种处置" in item["message"], item
    assert "Agent" in item["message"], item


def test_oracle_schema_clone_uses_unified_channel(monkeypatch):
    """oracle_schema_clone 必须走 remote_dump 统一通道（Agent/SSH 双模），
    不得硬编码 paramiko 直连（Agent 通道会把 token 当 SSH 密码）。"""
    calls = []

    def fake_exec(ssh_host, cmd, timeout=None):
        calls.append(cmd)
        if "expdp" in cmd:
            return {"returncode": 0, "stdout": "UDI-00000: successfully completed",
                    "stderr": ""}
        return {"returncode": 0, "stdout": "Job completed", "stderr": ""}

    import core.remote_dump as rd
    monkeypatch.setattr(rd, "remote_exec_capture", fake_exec)
    monkeypatch.setattr(rd, "resolve_db_os_user",
                        lambda *a, **k: "oracle")
    out = rc.oracle_schema_clone("SRC", "CLONE_1", host="10.0.0.1", port=1521,
                                 service="ORCL", user="system", password="pw",
                                 ssh_host={"hostname": "10.0.0.1",
                                           "transport": "agent",
                                           "agent_token": "tk"})
    assert out["ok"], out
    assert any("expdp" in c for c in calls), calls
    assert any("impdp" in c and "REMAP_SCHEMA=SRC:CLONE_1" in c for c in calls), calls
    assert all("paramiko" not in c for c in calls)
    # 失败分支：缺通道时文案引导 SSH/Agent
    out2 = rc.oracle_schema_clone("SRC", "CLONE_2", host="10.0.0.1")
    assert not out2["ok"] and ("Agent" in out2["message"]), out2
