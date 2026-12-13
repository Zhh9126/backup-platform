# -*- coding: utf-8 -*-
"""Windows Agent 二进制包（.exe）分发链路（2026-12-01 用户诉求）。

用户口径：「Windows 的也需要开发」。Windows 目标机同样只收**二进制单文件**
（aidbm-agent.exe，MZ 头），目标机零 Python、零源码。

PyInstaller 不能交叉编译，所以 exe 必须在 Windows 构建机上生成
（`python scripts\\build_agent.py --os windows`），平台只负责分发。
本文件锁定平台侧分发链路（用临时目录里的假 exe 验证，仓库不塞假二进制）。
"""
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="agent_win_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

from core import agent_distribution as AD  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _write_windows_pkg(base: str, arch="x86_64", version="1.5.0"):
    d = Path(base) / "dist" / "agents" / ("windows-" + arch)
    d.mkdir(parents=True, exist_ok=True)
    exe = d / "aidbm-agent.exe"
    # MZ 头 + 伪内容（真实 exe 由 Windows 构建机产出）
    exe.write_bytes(b"MZ" + b"\x00" * 200000)
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    (d / "manifest.json").write_text(json.dumps({
        "version": version, "os": "windows", "arch": arch,
        "sha256": digest, "size": exe.stat().st_size,
        "format": "EXE-onefile", "glibc": "any"}), encoding="utf-8")
    return exe, digest


def test_windows_artifact_loads_and_validates(tmp_path, monkeypatch):
    exe, digest = _write_windows_pkg(str(tmp_path))
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    path, meta = AD.artifact("x86_64", "windows")
    assert path == exe
    assert meta["sha256"] == digest and meta["os"] == "windows"
    assert meta["format"] == "EXE-onefile"
    got, gmeta = AD.windows_artifact_meta()
    assert got == exe and gmeta["version"] == "1.5.0"


def test_windows_artifact_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    path, meta = AD.windows_artifact_meta()
    assert path is None and meta == {}
    assert AD.windows_artifact() is None


def test_windows_artifact_rejects_tampered_exe(tmp_path, monkeypatch):
    exe, _ = _write_windows_pkg(str(tmp_path))
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    exe.write_bytes(b"MZ" + b"\x01" * 200000)          # 改字节 → 摘要不符
    try:
        AD.artifact("x86_64", "windows")
        raise AssertionError("摘要不符必须拒绝")
    except ValueError as exc:
        assert "摘要或大小不一致" in str(exc)


def test_windows_manifest_is_exe_mode(tmp_path, monkeypatch):
    _write_windows_pkg(str(tmp_path))
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    man = AD.agent_manifest("x86_64", "windows")
    assert man["os"] == "windows" and man["mode"] == "exe"
    assert man["format"] == "EXE-onefile"
    assert man["download_path"].endswith("/download")


def test_linux_manifest_unchanged(tmp_path, monkeypatch):
    """Linux 清单保持 mode=elf（向后兼容）。"""
    d = Path(tmp_path) / "dist" / "agents" / "linux-x86_64"
    d.mkdir(parents=True, exist_ok=True)
    exe = d / "aidbm-agent"
    exe.write_bytes(b"\x7fELF" + b"\x00" * 200000)
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    (d / "manifest.json").write_text(json.dumps({
        "version": "1.5.0", "os": "linux", "arch": "x86_64",
        "sha256": digest, "size": exe.stat().st_size,
        "format": "ELF-onefile", "glibc": "2.17"}), encoding="utf-8")
    monkeypatch.setattr(AD.config, "BASE_DIR", str(tmp_path))
    assert AD.agent_manifest("x86_64")["mode"] == "elf"


def test_installer_script_is_binary_flow():
    """Windows 安装脚本必须是二进制流程：下载 os=windows、校验 SHA256、无 Python。"""
    ps1 = (ROOT / "dist" / "agents" / "installers"
           / "install_agent_windows.ps1")
    assert ps1.is_file(), "发布物目录缺少 Windows 安装脚本"
    text = ps1.read_text(encoding="utf-8")
    assert "download?os=windows" in text
    assert "aidbm-agent.exe" in text
    assert "X-Artifact-SHA256" in text
    assert "Get-FileHash" in text
    # 不再要求目标机装 Python
    assert "PythonExe" not in text
    assert "tarfile" not in text
    # 托管方式：计划任务以 SYSTEM 身份开机自启
    assert "schtasks" in text and "ONSTART" in text
    # 便携包（zip）形态：本地包直装 + 解压展开（2026-12-01 平台机可自构建）
    assert "-PackagePath" in text
    assert "Expand-Archive" in text
    assert "agent.pyc" in text
    # ps1 必须带 UTF-8 BOM（PS 5.1 无 BOM 按 ANSI 解析中文会乱码）
    assert ps1.read_bytes()[:3] == b"\xef\xbb\xbf"


def test_api_passes_os_parameter():
    """下载 / 清单接口必须支持 os 参数（Windows Agent 自更新走同一批端点）。"""
    src = (ROOT / "api" / "agents.py").read_text(encoding="utf-8")
    assert 'request.args.get("os")' in src
    assert "windows_artifact_meta" in src
    assert 'download_name=name' in src
    # SSH 连接失败必须有结构化中文提示（此前用户只看到裸 Errno 110）
    assert "_ssh_connect_hint" in src


def test_build_script_supports_windows():
    src = (ROOT / "scripts" / "build_agent.py").read_text(encoding="utf-8")
    assert '"--os"' in src and "windows" in src
    assert "aidbm-agent.exe" in src
    assert "不支持交叉编译" in src


def test_bundle_build_script_exists():
    """平台机自构建 Windows 便携包的脚本必须存在且产出 zip 清单。"""
    src = (ROOT / "scripts" / "build_agent_windows.py").read_text(encoding="utf-8")
    assert "WIN-portable-bundle" in src
    assert "embed-amd64.zip" in src
    assert "py_compile" in src
    assert "aidbm-agent-windows-{arch}.zip" in src or "aidbm-agent-windows-%s.zip" in src \
        or "aidbm-agent-windows-" in src


def test_installer_no_native_stderr_termination():
    """PS5.1 在 EAP=Stop 下会把 native stderr 转终止性错误（首次安装必踩真机坑）——
    schtasks 必须全部经 Invoke-Schtasks 封装，禁止裸调用与裸 stderr 重定向。"""
    ps1 = (ROOT / "dist" / "agents" / "installers" / "install_agent_windows.ps1")
    text = ps1.read_text(encoding="utf-8-sig")
    assert "function Invoke-Schtasks" in text
    assert text.count("Invoke-Schtasks ") >= 5, "schtasks 调用必须全部走封装"
    assert "schtasks /Query /TN $TaskName *>" not in text
    # Expand-Archive 按扩展名识别格式：临时包必须 .zip（真机 .pkg/.bin 被拒）
    assert 'aidbm-agent-pkg-{0}.zip' in text
    # 运行期输出统一 UTF-8（平台远程安装读到可读诊断）
    assert "OutputEncoding" in text
