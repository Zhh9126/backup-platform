# -*- coding: utf-8 -*-
"""网络设备备份三处现场问题回归。

1. 编辑设备时密码留空点「测试 SSH 连接」被误报「认证失败」——
   必须回退使用库里已保存的凭据；
2. 华为/H3C 的 `---- More ----` 分页未处理，抓到的配置只到第一屏（产物与下载同样被截断）；
3. 配置弹窗「复制到剪贴板」在 HTTP 环境直接崩（navigator.clipboard 为 undefined）。
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from core import netdev


# --------------------------------------------------------------------------
# 1. 测试连接回退已保存凭据
# --------------------------------------------------------------------------
class _FakeClient:
    def __init__(self):
        self.closed = False

    def get_transport(self):
        class _T:
            @staticmethod
            def get_banner():
                return "Huawei Versatile Routing Platform"
        return _T()

    def close(self):
        self.closed = True


def test_test_ssh_falls_back_to_saved_password(monkeypatch):
    """表单密码留空（编辑态）时必须用库里保存的密码，而不是空密码。"""
    monkeypatch.setattr(netdev, "get_device",
                        lambda did, include_secret=False: {
                            "id": did, "username": "backup-ro",
                            "password": "SavedPwd@123", "auth_mode": "password",
                            "private_key": "", "enable_password": "En@123",
                            "token_id": None,
                        })
    monkeypatch.setattr(netdev.db, "execute", lambda *a, **k: None)
    captured = {}

    def _fake_connect(**kwargs):
        captured.update(kwargs)
        return _FakeClient()

    monkeypatch.setattr(netdev, "_connect_ssh_client", _fake_connect)

    res = netdev.test_ssh_connection({
        "device_id": 7, "host": "172.21.6.16", "port": 22,
        "username": "backup-ro", "password": "", "auth_mode": "password",
        "private_key": "",
    })
    assert res["ok"] is True, res
    assert captured["password"] == "SavedPwd@123"
    assert "保存的凭据" in res["message"]


def test_test_ssh_form_password_wins(monkeypatch):
    """表单里重新填了密码时以表单为准（不被库里的覆盖）。"""
    monkeypatch.setattr(netdev, "get_device",
                        lambda did, include_secret=False: {
                            "id": did, "username": "u", "password": "Old@123",
                            "auth_mode": "password", "private_key": "",
                            "enable_password": "", "token_id": None,
                        })
    monkeypatch.setattr(netdev.db, "execute", lambda *a, **k: None)
    captured = {}

    def _fake_connect(**kwargs):
        captured.update(kwargs)
        return _FakeClient()

    monkeypatch.setattr(netdev, "_connect_ssh_client", _fake_connect)

    res = netdev.test_ssh_connection({
        "device_id": 7, "host": "10.0.0.1", "username": "u",
        "password": "New@456", "auth_mode": "password",
    })
    assert res["ok"] is True
    assert captured["password"] == "New@456"


# --------------------------------------------------------------------------
# 2. 分页（---- More ----）自动翻页，不截断
# --------------------------------------------------------------------------
class _FakeChan:
    def __init__(self, planner):
        self.planner = planner          # callable(sent_text) -> response or ""
        self.buf = ""
        self.sent = []

    def settimeout(self, _t):
        pass

    def send(self, text):
        self.sent.append(text)
        resp = self.planner(text) or ""
        self.buf += resp

    def recv_ready(self):
        return bool(self.buf)

    def recv(self, _n):
        out, self.buf = self.buf, ""
        return out.encode("utf-8", "replace")

    def close(self):
        pass


class _FakeShellClient:
    def __init__(self, chan):
        self.chan = chan

    def invoke_shell(self, **_kw):
        return self.chan


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(netdev.time, "sleep", lambda *_a, **_k: None)


def test_collect_handles_more_paging(monkeypatch):
    """遇到 `---- More ----` 要送空格继续，最终拿到完整配置且产物里不留提示符。"""

    def planner(text):
        if text.startswith("screen-length"):
            return ""
        if text.startswith("display current-configuration"):
            return ("display current-configuration\n"
                    "sysname CORE-1\n"
                    "---- More ----")
        if text == " ":
            return ("interface GE1/0/1\n"
                    " port link-type trunk\n"
                    "---- More ----")
        if text == " ":
            return "return\n<CORE-1>"
        return ""

    calls = {"space": 0}

    def planner2(text):
        if text == " ":
            calls["space"] += 1
            if calls["space"] == 1:
                return ("interface GE1/0/1\n port link-type trunk\n---- More ----")
            if calls["space"] == 2:
                return "return\n<CORE-1>"
            return ""
        return planner(text)

    chan = _FakeChan(planner2)
    out = netdev._collect_device_config(
        client=_FakeShellClient(chan),
        init_commands="screen-length 0 temporary",
        backup_commands="display current-configuration",
        enable_password="",
        vendor="huawei",
    )
    assert "sysname CORE-1" in out
    assert "port link-type trunk" in out
    assert "More" not in out                 # 分页提示不得残留在产物里
    assert "screen-length 0 temporary" in chan.sent[0]
    # 回显的命令行只应在 "# ===== Command:" 头部出现一次
    assert out.count("display current-configuration") == 1


def test_collect_falls_back_to_vendor_preset(monkeypatch):
    """设备未配 init_commands 时按厂商预设兜底关分页（否则必然只抓到第一屏）。"""
    chan = _FakeChan(lambda text: "sysname X\n<X>" if text.startswith("display") else "")
    netdev._collect_device_config(
        client=_FakeShellClient(chan),
        init_commands="",
        backup_commands="display current-configuration",
        enable_password="",
        vendor="huawei",
    )
    assert any("screen-length 0 temporary" in s for s in chan.sent)


def test_collect_marks_truncation(monkeypatch):
    """分页永远翻不完时，产物里必须明确标注可能不完整（不静默截断）。"""
    monkeypatch.setattr(netdev, "_MAX_PAGE_TURNS", 5)

    def planner(text):
        if text.startswith("display"):
            return "line-1\n---- More ----"
        if text == " ":
            return "line-2\n---- More ----"
        return ""

    chan = _FakeChan(planner)
    out = netdev._collect_device_config(
        client=_FakeShellClient(chan),
        init_commands="",
        backup_commands="display current-configuration",
        enable_password="",
        vendor="huawei",
    )
    assert "[警告]" in out and "不完整" in out


# --------------------------------------------------------------------------
# 3. 前端：测试连接带 device_id、复制走 copyText 回退
# --------------------------------------------------------------------------
def _read_tpl():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "templates", "netdev.html"), "r", encoding="utf-8") as f:
        return f.read()


def test_template_sends_device_id_on_test():
    tpl = _read_tpl()
    m = re.search(r"async function testModalSsh\(\).*?\n  \}", tpl, re.S)
    assert m, "testModalSsh 未找到"
    assert "device_id:" in m.group(0)
    assert 'dev_id' in m.group(0)


def test_template_copy_uses_copytext_fallback():
    tpl = _read_tpl()
    m = re.search(r"function copyConfigContent\(\).*?\n  \}", tpl, re.S)
    assert m, "copyConfigContent 未找到"
    body = m.group(0)
    assert "window.copyText" in body
    assert "execCommand" in body
