# -*- coding: utf-8 -*-
"""Agent 发布形态 / 一键安装单元 / 诊断分层。

**口径（2026-12-01 用户拍板，覆盖 11-25 的"源码统一包"策略）**：
Agent 下发到客户端只有**二进制（ELF 单文件）**一种形态，目标机不落任何源码；
源码打包只保留研发调试入口（``AIDBM_AGENT_ALLOW_SOURCE=1`` 才放开）。

本文件锁定：
1. 默认一定是 ELF；缺包时报**可执行**的错误（指明架构与发布物路径），
   绝不因为"目标机有 python3"就改发源码；
2. ``prefer=python`` 与 ``source_bundle()`` 默认被拒绝；
3. 发布包 API 只列二进制，``arch=source`` 直接 404；
4. Windows 没有 exe 二进制时不再下发"需要目标机装 Python"的源码脚本。

历史回归（保留）：
- 探活超时（防火墙）曾被误报成「服务没起来」→ 现在区分「本地端口没起来」与
  「本地起来了但平台不可达」，并自动放行防火墙端口。
"""
import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="agent_modes_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
# 源码形态默认关闭：确保本文件不会因为研发机残留环境变量而误判
os.environ.pop("AIDBM_AGENT_ALLOW_SOURCE", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hashlib  # noqa: E402

import pytest  # noqa: E402

from core import db as _db  # noqa: E402

_db.init_schema()

from core import agent_distribution as AD  # noqa: E402


class _Chan:
    def recv_exit_status(self):
        return 0


class _Stream:
    def __init__(self, data=b""):
        self._data = data
        # _command() 会用 stdout.channel.recv_exit_status() 取退出码
        self.channel = _Chan()

    def read(self):
        return self._data


class FakeClient:
    """按命令内容返回预置输出，记录所有命令。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def exec_command(self, command, timeout=None):
        self.calls.append(command)
        out = self.handler(command)
        return _Stream(), _Stream(str(out or "").encode()), _Stream(b"")


def _facts(**kw):
    base = {"UID": "0", "OS": "Linux", "ARCH": "aarch64", "GLIBC": "2.28",
            "PY": "3.7", "SYSTEMD": "yes", "SYSTEMCTL": "yes",
            "FIREWALLD": "yes", "UFW": "no", "IPTABLES": "yes",
            "RESTORECON": "yes", "SELINUX": "Disabled",
            "MACHINEID": "0123456789abcdef0123456789abcdef"}
    base.update(kw)
    return "\n".join("%s=%s" % (k, v) for k, v in base.items())


def _write_fake_package(base_dir, arch="x86_64", glibc="2.17", version="9.9.9"):
    """在 ``<base>/dist/agents/linux-<arch>`` 放一个假二进制 + 清单。"""
    directory = os.path.join(base_dir, "dist", "agents", "linux-" + arch)
    os.makedirs(directory, exist_ok=True)
    binary = os.path.join(directory, "aidbm-agent")
    with open(binary, "wb") as fp:
        fp.write(b"\x7fELF" + b"\x00" * 60)
    digest = hashlib.sha256(open(binary, "rb").read()).hexdigest()
    with open(os.path.join(directory, "manifest.json"), "w") as fp:
        json.dump({"version": version, "os": "linux", "arch": arch,
                   "sha256": digest, "size": os.path.getsize(binary),
                   "glibc": glibc, "format": "ELF-onefile"}, fp)
    return directory


@pytest.fixture()
def pkg_root(tmp_path, monkeypatch):
    """平台侧已有 x86_64 二进制发布包的环境。"""
    _write_fake_package(str(tmp_path))
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    return str(tmp_path)


@pytest.fixture()
def empty_root(tmp_path, monkeypatch):
    """平台侧没有任何发布包的环境（官方镜像缺包 / 非 x86 架构场景）。"""
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    return str(tmp_path)


# --------------------------------------------------------------------------- #
# 架构别名
# --------------------------------------------------------------------------- #
def test_arch_aliases():
    assert AD.normalize_arch("AMD64") == "x86_64"
    assert AD.normalize_arch("arm64") == "aarch64"
    assert AD.normalize_arch("loong64") == "loongarch64"
    assert AD.normalize_arch("sw64") == "sw_64"


# --------------------------------------------------------------------------- #
# 发布形态：只发二进制
# --------------------------------------------------------------------------- #
def test_default_mode_is_elf_even_when_target_has_python(pkg_root):
    """目标机有 python3 也不改发源码——下发物只有二进制。"""
    package = AD.resolve_package("x86_64", "2.35", "3.9")
    assert package["mode"] == "elf"
    assert package["metadata"]["format"] == "ELF-onefile"
    assert "源码" not in package["note"] or "零源码" in package["note"]
    assert package["unified"] is False


def test_source_prefer_is_rejected_by_default(pkg_root):
    """显式要源码也不行（默认关）：客户端不该收到源码。"""
    with pytest.raises(ValueError) as exc:
        AD.resolve_package("x86_64", "2.35", "3.9", prefer="python")
    text = str(exc.value)
    assert "源码下发已停用" in text
    assert "二进制" in text and "dist/agents" in text


def test_source_bundle_requires_explicit_dev_gate(pkg_root):
    with pytest.raises(ValueError) as exc:
        AD.source_bundle()
    assert "源码下发已停用" in str(exc.value)
    assert AD.source_mode_allowed() is False


def test_source_bundle_works_with_dev_gate(monkeypatch):
    """研发开关打开后仍可打包（构建/调试自测用），摘要稳定可复现。"""
    monkeypatch.setenv("AIDBM_AGENT_ALLOW_SOURCE", "1")
    assert AD.source_mode_allowed() is True
    bundle = AD.source_bundle()
    meta = bundle["metadata"]
    assert meta["format"] == "python-source"
    assert "backup_agent.py" in meta["files"]
    assert AD.source_bundle()["metadata"]["sha256"] == meta["sha256"]


def test_missing_package_message_is_actionable(empty_root):
    """缺包：报架构 + 发布物路径（不是"目标机装 python"这种误导）。"""
    with pytest.raises(ValueError) as exc:
        AD.resolve_package("mips64", "2.28", "none")
    text = str(exc.value)
    assert "mips64" in text
    assert "dist/agents" in text or "发布包" in text
    assert "build_agent.py" in text
    # 不再拿源码/local python 当兜底
    assert "源码" not in text or "停用" in text


def test_glibc_too_low_is_reported_honestly(pkg_root):
    """目标 glibc 低于包要求 → 如实报不兼容，不偷偷换源码。"""
    with pytest.raises(ValueError) as exc:
        AD.resolve_package("x86_64", "2.6", "3.9")
    assert "glibc" in str(exc.value)


def test_availability_snapshot_never_raises(empty_root):
    snap = AD.availability()
    assert snap["available"] is False
    assert snap["reason"]
    assert snap["packages"] == []


def test_availability_lists_elf_packages(pkg_root):
    snap = AD.availability()
    assert snap["available"] is True
    assert snap["packages"][0]["mode"] == "elf"
    assert snap["sha256"]


def test_agent_manifest_exposes_update_pointer(pkg_root):
    """自更新清单：版本 + 摘要 + 下载路径（二进制，不列源码文件）。"""
    manifest = AD.agent_manifest("x86_64")
    assert manifest["version"] == "9.9.9"
    assert manifest["sha256"] and manifest["mode"] == "elf"
    assert manifest["download_path"].endswith("/download")
    assert manifest["manifest_path"].endswith("/manifest")
    assert "files" not in manifest


def test_agent_manifest_missing_package_raises(empty_root):
    with pytest.raises(ValueError):
        AD.agent_manifest("aarch64")


# --------------------------------------------------------------------------- #
# systemd 单元
# --------------------------------------------------------------------------- #
def test_unit_text_modes():
    elf = AD.unit_text(8466, "elf")
    assert "ExecStart=/opt/aidbm-agent/aidbm-agent --port 8466" in elf
    assert "PYTHONUNBUFFERED" not in elf
    # CentOS7 systemd 219 不认识 [Unit] 段的 StartLimit*，会刷 "Unknown lvalue"
    assert "StartLimitIntervalSec" not in elf
    py = AD.unit_text(9000, "python")
    assert "--port 9000" in py
    assert "PYTHONUNBUFFERED=1" in py and "PYTHONDONTWRITEBYTECODE=1" in py
    assert "Restart=on-failure" in py and "EnvironmentFile=/etc/aidbm-agent/agent.env" in py


def test_binary_install_cleans_legacy_source_files():
    """二进制安装必须把旧源码安装遗留的 .py 全部清掉（客户端不落源码）。

    现场 12-01 实测：从源码模式升级到二进制后 /opt/aidbm-agent 仍留着
    plugins.py / selfupdate.py / iso9660.py / install_agent_windows.ps1。
    """
    names = AD.obsolete_files("elf")
    for filename in AD.AGENT_SOURCE_FILES:
        assert filename in names, filename
    assert ".selfupdate.json" in names
    assert "agent_payload.enc" in names
    # 研发调试的源码模式不能把自己正在运行的文件删掉
    py = AD.obsolete_files("python")
    assert "backup_agent.py" not in py
    assert "plugins.py" not in py


def test_launcher_uses_target_python():
    assert AD.LAUNCHER.startswith("#!/bin/sh")
    assert "backup_agent.py" in AD.LAUNCHER and "python3" in AD.LAUNCHER


# --------------------------------------------------------------------------- #
# 预检 / 诊断
# --------------------------------------------------------------------------- #
def test_precheck_uses_elf_and_reports_facts(pkg_root):
    # df -Pk /opt | tail -1 的真实输出只有一行：precheck 取第 4 列（Available KB）
    df = "/dev/vda1 51200000 1000 1024000 1% /opt"
    client = FakeClient(lambda cmd: _facts(ARCH="x86_64", GLIBC="2.17")
                        if "uname" in cmd else df)
    package, facts = AD.precheck(client)
    assert package["mode"] == "elf"
    # facts 中探针字段保持大写入参原样（后续 _open_firewall 等按 "FIREWALLD" 取值）
    assert facts["ARCH"] == "x86_64" and facts["mode"] == "elf"
    assert facts["machine_id"] == "0123456789abcdef0123456789abcdef"


def test_precheck_rejects_arch_without_package(empty_root):
    """目标架构没有发布包：预检即失败并给出发布物处置，不做源码兜底。"""
    df = "/dev/vda1 51200000 1000 1024000 1% /opt"
    client = FakeClient(lambda cmd: _facts() if "uname" in cmd else df)
    with pytest.raises(ValueError) as exc:
        AD.precheck(client)
    assert "aarch64" in str(exc.value)


def test_precheck_rejects_non_root_and_no_systemd():
    client = FakeClient(lambda cmd: _facts(UID="1000"))
    try:
        AD.precheck(client)
        raise AssertionError("非 root 应拒绝")
    except ValueError as exc:
        assert "root" in str(exc)
    client = FakeClient(lambda cmd: _facts(SYSTEMD="no"))
    try:
        AD.precheck(client)
        raise AssertionError("无 systemd 应拒绝")
    except ValueError as exc:
        assert "systemd" in str(exc)


def test_probe_message_distinguishes_firewall_from_service_down():
    firewall = AD._probe_message(
        {"ok": False, "error": "timed out", "local_listen": True}, 8466)
    assert "已监听" in firewall and "防火墙" in firewall
    down = AD._probe_message(
        {"ok": False, "error": "connection refused", "local_listen": False}, 8466)
    assert "未监听" in down
    mismatch = AD._probe_message(
        {"ok": False, "error": "Agent 版本/运行形态不匹配", "local_listen": True}, 8466)
    assert "身份校验未通过" in mismatch


def test_open_firewall_skips_when_no_active_firewall():
    def handler(cmd):
        if "iptables -S INPUT 2>/dev/null | head -1" in cmd:
            return "-P INPUT ACCEPT"
        if "grep -cE" in cmd:
            return "0"
        return ""

    client = FakeClient(handler)
    facts = {"FIREWALLD": "no", "UFW": "no", "IPTABLES": "yes"}
    result = AD._open_firewall(client, 8466, facts)
    assert result["ok"] is True
    assert "无需放行" in result["actions"][0]
    assert not any("--add-port" in c or "-I INPUT" in c for c in client.calls)


def test_open_firewall_adds_firewalld_rule():
    def handler(cmd):
        if "is-active firewalld" in cmd:
            return "active"
        return ""

    client = FakeClient(handler)
    result = AD._open_firewall(client, 8466, {"FIREWALLD": "yes"})
    assert result["ok"] is True and "firewalld" in result["actions"][0]
    joined = "\n".join(client.calls)
    assert "--add-port=8466/tcp" in joined and "--reload" in joined


def test_open_firewall_failure_never_blocks_install():
    def handler(cmd):
        raise RuntimeError("boom")

    client = FakeClient(handler)
    result = AD._open_firewall(client, 8466, {"FIREWALLD": "yes"})
    assert result["warnings"], "取消防火墙异常必须如实记录"


# --------------------------------------------------------------------------- #
# 发布包 API（用真实仓库发布物，不 patch BASE_DIR：模板/静态资源依赖它）
# --------------------------------------------------------------------------- #
def _authed_client():
    import app as app_module
    client = app_module.create_app().test_client()
    with client.session_transaction() as sess:
        sess["user"] = {"id": 1, "username": "admin", "role": "admin"}
        sess["username"] = "admin"
    return client


def test_packages_api_offers_binary_only():
    client = _authed_client()
    r = client.get("/api/v1/agents/packages")
    assert r.status_code == 200
    body = r.get_json()
    modes = {p["mode"] for p in body["packages"]}
    # 统一发布物：Linux ELF + Windows 便携包（2026-12-01 起平台内置）
    assert "elf" in modes and "bundle" in modes, body
    assert body["default_mode"] == "elf"
    # 源码包下载入口必须 404（口径：不再下发源码）
    r = client.get("/api/v1/agents/package?arch=source")
    assert r.status_code == 404
    assert "源码下发已停用" in r.get_json()["error"]


def test_windows_install_cmd_returns_bundle_script(monkeypatch):
    """平台已内置 Windows 便携包：install-cmd 直接返回可执行 PowerShell 安装脚本。"""
    client = _authed_client()
    agent_id = _ensure_agent()
    r = client.get("/api/v1/agents/%d/install-cmd?os=windows" % agent_id)
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["mode"] == "windows"
    assert body["language"] == "powershell"
    assert "schtasks" in body["script"]
    assert body["package"]["mode"] == "binary"


def test_windows_install_cmd_refuses_without_package(monkeypatch):
    """没有 Windows 发布物时给出平台机可执行的构建指引（不再回退源码）。"""
    from core import agent_distribution as _AD
    monkeypatch.setattr(_AD, "windows_artifact_meta", lambda: (None, {}))
    client = _authed_client()
    agent_id = _ensure_agent()
    r = client.get("/api/v1/agents/%d/install-cmd?os=windows" % agent_id)
    assert r.status_code == 400
    text = r.get_json()["error"]
    assert "build_agent_windows.py" in text
    assert "windows-" in text


def _ensure_agent():
    from core import agent_hosts
    hosts = [h for h in agent_hosts.list_hosts() if h.get("hostname") == "unit-test-host"]
    if hosts:
        return int(hosts[0]["id"])
    return int(agent_hosts.create_host({"hostname": "unit-test-host", "port": 8466,
                                        "transport": "auto", "enabled": 0}))
