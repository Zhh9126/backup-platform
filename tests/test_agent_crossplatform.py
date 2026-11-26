# -*- coding: utf-8 -*-
"""Agent 跨平台（Windows / Linux）适配回归（2026-11-27）。

此前 Agent 只考虑 Linux，Windows 服务器上实际跑不起来：
1. 硬编码 ``["bash", "-lc", cmd]`` —— Windows 无 bash，Popen 直接抛异常，
   整个执行通道（备份/恢复/巡检都走它）不可用；
2. ``_kill_proc_group`` 用 ``os.killpg`` —— Windows 不存在该函数，
   超时/取消时杀不掉子进程，留下孤儿继续写文件；
3. 默认白名单全是 ``/tmp``、``/data`` 这类 Linux 路径 —— Windows 上所有
   文件操作都被判「路径不在白名单」；
4. 应用整机快照插件 ``_appdr_supported`` 无条件返回 True，但内部依赖
   ``/bin/bash`` 与 systemctl —— 一调就崩。

本测试锁住这些点（用模块级平台开关模拟，不依赖真实 Windows 机器）。
"""
import importlib.util
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_agent():
    path = os.path.join(ROOT, "agent", "backup_agent.py")
    spec = importlib.util.spec_from_file_location("aidbm_agent_xp", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def agent():
    return _load_agent()


def test_shell_argv_posix(agent, monkeypatch):
    monkeypatch.setattr(agent, "_IS_WIN", False)
    assert agent._shell_argv("ls -l") == ["bash", "-lc", "ls -l"]


def test_shell_argv_windows(agent, monkeypatch):
    """Windows 必须用 cmd.exe /c，否则没有 bash 直接崩。"""
    monkeypatch.setattr(agent, "_IS_WIN", True)
    assert agent._shell_argv("dir") == ["cmd.exe", "/c", "dir"]


def test_no_hardcoded_bash_left():
    src = open(os.path.join(ROOT, "agent", "backup_agent.py"),
               encoding="utf-8").read()
    # 除 _shell_argv 里的返回值外，不应再有直接写死 bash 的 Popen
    assert not re.search(r'Popen\(\[\s*"bash"', src), "仍有硬编码 bash 调用"


def test_default_allow_posix(agent):
    allow = agent._default_allow(is_windows=False)
    assert "/tmp" in allow and "/data" in allow


def test_default_allow_windows(agent):
    """Windows 白名单必须是盘符路径，且不能混入 Linux 目录。"""
    allow = agent._default_allow(is_windows=True)
    assert allow, "Windows 白名单不能为空"
    for p in allow:
        assert not p.startswith("/tmp"), p
        assert re.match(r"^[A-Za-z]:[\\/]", p), "缺少盘符: %s" % p
    joined = " ".join(allow).lower()
    assert "programdata" in joined
    assert "temp" in joined


def test_kill_proc_group_windows_uses_taskkill(agent, monkeypatch):
    calls = []

    class _P:
        pid = 4321

    monkeypatch.setattr(agent, "_IS_WIN", True)
    monkeypatch.setattr(agent.subprocess, "run",
                        lambda *a, **k: calls.append(a) or None)
    agent._kill_proc_group(_P())
    assert calls, "Windows 下必须调用 taskkill 终止进程树"
    argv = calls[0][0]
    assert "taskkill" in argv and "/T" in argv and "4321" in argv


def test_arch_has_platform_fallback(agent):
    assert isinstance(agent._arch(), str) and agent._arch()


def test_appdr_rejected_on_windows():
    """应用整机快照依赖 /bin/bash 与 systemctl，Windows 必须如实拒绝。"""
    src = open(os.path.join(ROOT, "agent", "plugins.py"),
               encoding="utf-8").read()
    seg = src[src.index("def _appdr_supported"):]
    seg = seg[:seg.index("def ", 10)]
    assert 'os.name != "posix"' in seg, "app-dr 缺少平台判定"
    assert "False" in seg


def test_windows_installer_shipped_in_bundle():
    """Windows 安装脚本必须随 Agent 包分发，否则目标机拿不到。"""
    from core.agent_distribution import AGENT_SOURCE_FILES
    assert "install_agent_windows.ps1" in AGENT_SOURCE_FILES


def test_windows_installer_registers_autostart():
    p = os.path.join(ROOT, "agent", "install_agent_windows.ps1")
    assert os.path.isfile(p), "缺少 Windows 安装脚本"
    src = open(p, encoding="utf-8").read()
    assert "schtasks" in src and "/SC ONSTART" in src.replace("/sc ONSTART", "/SC ONSTART")
    assert "/health" in src, "安装后必须探活"
    assert "New-NetFirewallRule" in src
