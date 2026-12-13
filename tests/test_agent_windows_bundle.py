# -*- coding: utf-8 -*-
"""Windows Agent 便携包分发与远程安装通道（2026-12-01）。

用户口径：「可以自己在本地打包后自己上传内置的啊」——平台机（Linux）必须能
自构建 Windows 发布包并一键远程安装，不能只支持"Windows 构建机产 exe"一条路。

本文件锁定：
1. 便携包 artifact（PK 魔数 zip + manifest，零源码 .pyc）分发链路；
2. Windows 目标机识别（Linux 事实失败 → PowerShell EncodedCommand 探测）；
3. 远程部署三阶段（precheck/stage/install）与失败保留现场语义；
4. Agent 自报形态新增 bytecode-bundle。
"""
import base64
import hashlib
import io
import json
import os
import sys
import zipfile
from pathlib import Path

_TMP = os.path.join(os.environ.get("CODEBUDDY_TMP_ROOT",
                                    "/tmp/agent_win_bundle_test"), str(os.getpid()))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
os.makedirs(_TMP, exist_ok=True)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

from core import agent_distribution as AD  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _write_bundle_pkg(base, arch="x86_64", version="1.5.0"):
    """构造便携包发布物：真 zip（PK 头）+ manifest（agent 源码绝不入包）。"""
    d = Path(base) / "dist" / "agents" / ("windows-" + arch)
    d.mkdir(parents=True, exist_ok=True)
    zpath = d / ("aidbm-agent-windows-%s.zip" % arch)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("python.exe", b"MZ" + b"\x00" * 100)
        zf.writestr("python311.zip", b"PK\x05\x06")
        zf.writestr("agent.pyc", b"\x6f\x0d\x0d\x0a" + b"\x00" * 5000)
        zf.writestr("plugins.pyc", b"\x6f\x0d\x0d\x0a" + b"\x00" * 5000)
    zpath.write_bytes(buf.getvalue())
    digest = hashlib.sha256(zpath.read_bytes()).hexdigest()
    (d / "manifest.json").write_text(json.dumps({
        "version": version, "os": "windows", "arch": arch,
        "sha256": digest, "size": zpath.stat().st_size,
        "format": "WIN-portable-bundle", "glibc": "any",
        "file": zpath.name, "entry": "agent.pyc"}), encoding="utf-8")
    return zpath, digest


# ---------------------------------------------------------------- artifact
def test_bundle_artifact_loads_and_validates(tmp_path, monkeypatch):
    zpath, digest = _write_bundle_pkg(str(tmp_path))
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    path, meta = AD.artifact("x86_64", "windows")
    assert path == zpath
    assert meta["format"] == "WIN-portable-bundle"
    assert meta["sha256"] == digest
    assert meta["entry"] == "agent.pyc"


def test_bundle_artifact_rejects_tampered_zip(tmp_path, monkeypatch):
    _write_bundle_pkg(str(tmp_path))
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    zpath = (Path(tmp_path) / "dist" / "agents" / "windows-x86_64"
             / "aidbm-agent-windows-x86_64.zip")
    zpath.write_bytes(b"PK\x03\x04" + b"\x01" * 200000)   # 改字节 → 摘要不符
    try:
        AD.artifact("x86_64", "windows")
        raise AssertionError("摘要不符必须拒绝")
    except ValueError as exc:
        assert "摘要或大小不一致" in str(exc)


def test_bundle_manifest_mode_is_bundle(tmp_path, monkeypatch):
    _write_bundle_pkg(str(tmp_path))
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    man = AD.agent_manifest("x86_64", "windows")
    assert man["mode"] == "bundle"
    assert man["os"] == "windows"
    assert man["format"] == "WIN-portable-bundle"


def test_real_bundle_artifact_available_on_platform():
    """平台已内置的便携包（构建产物）必须通过 artifact 校验（真包回归）。"""
    real = ROOT / "dist" / "agents" / "windows-x86_64" / "manifest.json"
    if not real.is_file():
        return  # 构建产物未生成的环境跳过
    path, meta = AD.artifact("x86_64", "windows")
    assert meta["format"] == "WIN-portable-bundle"
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        assert "python.exe" in names and "agent.pyc" in names
        assert not any(n.endswith(".py") for n in names), "包内不得有源码 .py"


# ---------------------------------------------------------------- 目标机识别
class _FakeClient:
    """按命令关键字返回预设输出的最小 paramiko 替身。"""

    def __init__(self, handler):
        self._handler = handler

    def exec_command(self, command, timeout=None):
        out, rc = self._handler(command)
        buf = io.BytesIO(out.encode("utf-8"))
        chan = type("Chan", (), {"recv_exit_status": lambda s: rc})()
        return None, type("S", (), {"read": lambda s: buf.read(),
                                    "channel": chan})(), io.BytesIO(b"")


def _facts(**kw):
    lines = ["ARCH=%s" % kw.get("ARCH", "x86_64"), "OS=Linux",
             "GLIBC=2.17", "KERNEL=%s" % kw.get("KERNEL", "5.4"),
             "UID=%s" % kw.get("UID", "0"), "SYSTEMD=%s" % kw.get("SYSTEMD", "yes")]
    return "\n".join(lines) + "\n", 0


def test_detect_target_os_linux(monkeypatch):
    monkeypatch.setattr(AD, "_command",
                        lambda client, cmd, timeout=60: _facts()[0])
    os_name, facts = AD._detect_target_os(None)
    assert os_name == "linux" and facts["OS"] == "Linux"


def test_detect_target_os_windows(monkeypatch):
    win_facts = {"arch": "AMD64", "machine": "WIN-LAB", "osver": "10.0.19045",
                 "admin": True, "freeC": 50000000000}
    b64 = base64.b64encode(json.dumps(win_facts).encode("utf-8")).decode()
    # Windows 主机上 Linux 事实采集必然失败（无 uname/$(...) 不展开）→ 走 PowerShell 探测
    monkeypatch.setattr(AD, "_command", lambda client, cmd, timeout=60: b64)
    os_name, facts = AD._detect_target_os(None)
    assert os_name == "windows"
    assert AD._WIN_ARCH_MAP[facts["arch"]] == "x86_64"
    assert facts["admin"] is True


def test_detect_target_os_unknown(monkeypatch):
    monkeypatch.setattr(AD, "_command", lambda client, cmd, timeout=60: "garbage\n", )
    monkeypatch.setattr(AD, "_windows_facts", lambda client: {"arch": "x86"})
    os_name, facts = AD._detect_target_os(None)
    assert os_name == "unknown" and "linux" in facts


def test_deploy_routes_windows(monkeypatch):
    captured = {}

    def fake_detect(client):
        return "windows", {"arch": "AMD64", "machine": "WIN", "admin": True}

    monkeypatch.setattr(AD, "_detect_target_os", fake_detect)
    monkeypatch.setattr(AD, "_deploy_windows",
                        lambda c, h, p, ph, url, facts: captured.update(
                            phase=ph, host=h) or {"ok": True, "os": "windows"})
    result = AD.deploy(_FakeClient(lambda cmd: ("", 0)), "win-host", 8466, "precheck")
    assert result["os"] == "windows" and captured["phase"] == "precheck"


# ---------------------------------------------------------------- Agent 自报
def test_agent_reports_bytecode_bundle_form():
    src = (ROOT / "agent" / "backup_agent.py").read_text(encoding="utf-8")
    assert '"bytecode-bundle"' in src
    assert "_DISTRIBUTION" in src


def test_deploy_windows_precheck_requires_admin(monkeypatch):
    from pathlib import Path as _P
    monkeypatch.setattr(AD, "artifact", lambda a, o: (_P("/tmp/x.zip"), {
        "version": "1.5.0", "format": "WIN-portable-bundle"}))
    try:
        AD._deploy_windows(None, "win", 8466, "precheck", "", {
            "arch": "AMD64", "admin": False, "machine": "WIN", "osver": "10"})
        raise AssertionError("非管理员必须拒绝")
    except ValueError as exc:
        assert "管理员" in str(exc)
