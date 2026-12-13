# -*- coding: utf-8 -*-
"""Windows 客户端防护的 Agent 通道（免 SSH）回归。

背景（2026-12-04）：此前下发只走 paramiko SSH，只装 Agent、未开 SSH 的 Windows
主机无法加固。本次给 `win_protect` 增加 Agent 分支：
  - 主机引用统一为 ``s:<id>``（ssh_hosts）/ ``a:<id>``（agent_hosts），
    纯数字按 SSH 处理（向后兼容）；
  - Agent 分支用 AgentTransport.exec 执行
    ``powershell -NoProfile -NonInteractive -EncodedCommand <b64>``
    （Windows Agent 的执行器用 cmd.exe /c 跑命令，可直接执行）。

诚实边界：本文件用注入/模拟验证平台侧逻辑，**不是 Windows 真机验证**
（192.168.1.24 当前网络不可达）。
"""
import base64
import json

import pytest

import core.db as db
from core import win_protect as wp


# ---------------------------------------------------------------- 引用解析
@pytest.mark.parametrize("ref,expect", [
    ("s:3", ("ssh", 3)),
    ("a:11", ("agent", 11)),
    ("S:7", ("ssh", 7)),
    ("A:9", ("agent", 9)),
    ("12", ("ssh", 12)),          # 向后兼容：旧前端只传 host_id
    (12, ("ssh", 12)),
])
def test_parse_host_ref(ref, expect):
    assert wp.parse_host_ref(ref) == expect


@pytest.mark.parametrize("bad", ["", None, "x:1", "a:abc", "s:"])
def test_parse_host_ref_rejects_bad(bad):
    with pytest.raises(wp.WinProtectError):
        wp.parse_host_ref(bad)


# ---------------------------------------------------------------- Agent 主机解析
def _agent_rec(**kw):
    rec = {"id": 11, "name": "win-laptop", "hostname": "192.168.1.24",
           "port": 8466, "enabled": 1,
           "token": db.encrypt_secret("abcdefghijklmnop"),
           "capabilities": json.dumps({"total": 14, "ok": 12, "os": "win32"})}
    rec.update(kw)
    return rec


def test_agent_host_descriptor_has_token(monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id", lambda aid: _agent_rec())
    h = wp._host("a:11")
    assert h["kind"] == "agent" and h["host_ref"] == "a:11"
    assert h["hostname"] == "192.168.1.24" and h["port"] == 8466
    assert h["token"] == "abcdefghijklmnop"
    assert h["os_type"] == "windows"


def test_agent_host_linux_is_rejected(monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id",
                        lambda aid: _agent_rec(capabilities=json.dumps({"os": "linux"})))
    with pytest.raises(wp.WinProtectError) as ei:
        wp._host("a:11")
    assert "不是 Windows" in str(ei.value)


def test_agent_host_missing_and_disabled(monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id", lambda aid: {})
    with pytest.raises(wp.WinProtectError) as ei:
        wp._host("a:99")
    assert "不存在" in str(ei.value)

    monkeypatch.setattr("core.agent_hosts.get_by_id",
                        lambda aid: _agent_rec(enabled=0))
    with pytest.raises(wp.WinProtectError) as ei:
        wp._host("a:11")
    assert "已停用" in str(ei.value)


# ---------------------------------------------------------------- Agent 下发
class _FakeTransport:
    """模拟 AgentTransport：记录命令并回放预设结果。"""

    last = {}

    def __init__(self, host, port, token, timeout=15):
        _FakeTransport.last = {"host": host, "port": port, "token": token,
                               "cmd": "", "reset": False}

    def exec(self, cmd, timeout=600):
        _FakeTransport.last["cmd"] = cmd
        return {"rc": 0, "out": "OK\n".encode(), "err": b""}

    def _reset(self):
        _FakeTransport.last["reset"] = True


def test_exec_windows_via_agent_encodes_powershell(monkeypatch):
    monkeypatch.setattr("core.agent_client.AgentTransport", _FakeTransport)
    out = wp._exec_windows({"kind": "agent", "hostname": "192.168.1.24",
                            "port": 8466, "token": "t"}, "Write-Output 'OK'")
    assert out.startswith("OK")
    cmd = _FakeTransport.last["cmd"]
    assert cmd.startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
    b64 = cmd.rsplit(" ", 1)[-1]
    assert base64.b64decode(b64).decode("utf-16le") == "Write-Output 'OK'"
    assert _FakeTransport.last["reset"] is True     # 用完即断（不留长连接）


def test_exec_windows_agent_failure_is_explicit(monkeypatch):
    class _Bad(_FakeTransport):
        def exec(self, cmd, timeout=600):
            return {"rc": 1, "out": b"", "err": "拒绝访问".encode("gbk")}

    monkeypatch.setattr("core.agent_client.AgentTransport", _Bad)
    with pytest.raises(wp.WinProtectError) as ei:
        wp._exec_windows({"kind": "agent", "hostname": "h", "port": 8466,
                          "token": "t"}, "x")
    assert "rc=1" in str(ei.value) and "拒绝访问" in str(ei.value)


def test_apply_via_agent_records_host_kind(monkeypatch):
    monkeypatch.setattr("core.agent_hosts.get_by_id", lambda aid: _agent_rec())
    monkeypatch.setattr("core.agent_client.AgentTransport", _FakeTransport)
    monkeypatch.setattr(wp, "init_table", lambda: None)
    calls = []
    monkeypatch.setattr(wp.db, "execute",
                        lambda sql, params=(): (calls.append((sql, params)) or 1))
    monkeypatch.setattr(wp.db, "add_log", lambda *a, **k: None)

    r = wp.apply("a:11", ["D:\\data"], "cfa")
    assert r["ok"] is True and r["channel"] == "agent"
    assert r["host_ref"] == "a:11"
    # 状态回写必须带 host_kind，避免与同 id 的 SSH 规则串号
    assert "host_kind=?" in calls[-1][0]
    assert calls[-1][1][1:3] == (11, "agent")


def test_rules_store_agent_kind(monkeypatch):
    monkeypatch.setattr(wp, "init_table", lambda: None)
    calls = []
    monkeypatch.setattr(wp.db, "execute",
                        lambda sql, params=(): (calls.append((sql, params)) or 5))
    assert wp.add_rule("a:11", "E:/备份", "both", []) == 5
    assert calls[0][1][0] == 11 and calls[0][1][1] == "agent"


def test_hosts_api_lists_both_channels(monkeypatch):
    """主机清单必须同时列出 SSH 与 Agent 两条通道，并区分引用前缀。"""
    from flask import Flask
    from api import api_bp, win_protect as wp_api   # noqa: F401

    monkeypatch.setattr(wp_api.ssh_hosts, "list_hosts", lambda *a, **k: [
        {"id": 3, "name": "win-ssh", "hostname": "192.168.1.24",
         "port": 22, "os_type": "windows", "last_status": "ok"},
        {"id": 4, "name": "linux-box", "hostname": "10.0.0.1",
         "port": 22, "os_type": "linux"},
    ])
    monkeypatch.setattr("core.agent_hosts.list_hosts", lambda *a, **k: [
        {"id": 11, "name": "win-agent", "hostname": "192.168.1.24",
         "port": 8466, "enabled": 1, "last_status": "online",
         "capabilities": json.dumps({"os": "win32"})},
        {"id": 1, "name": "linux-agent", "hostname": "10.0.0.2",
         "port": 8466, "enabled": 1,
         "capabilities": json.dumps({"os": "linux"})},
    ])
    app = Flask(__name__)
    app.secret_key = "test"
    app.register_blueprint(api_bp)
    client = app.test_client()
    with client.session_transaction() as sess:      # login_required 检查 session["user"]
        sess["user"] = {"username": "tester", "role": "admin"}
    resp = client.get("/api/win-protect/hosts")
    assert resp.status_code == 200
    data = resp.get_json()
    refs = sorted(i["ref"] for i in data["items"])
    assert refs == ["a:11", "s:3"]                 # 非 Windows 的两台被过滤
