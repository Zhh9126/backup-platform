#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 Windows 版 Agent 发布包（便携包形态），并生成 dist/agents/windows-<arch>/ 清单。

背景（2026-12-01 用户诉求「可以自己在本地打包后自己上传内置的啊」）：
PyInstaller 不能交叉编译，Windows 单文件 exe 必须在 Windows 构建机上产出；
但平台机是 Linux。本脚本在 Linux 构建机直接产出**可内置的 Windows 发布包**：

    dist/agents/windows-x86_64/aidbm-agent-windows-x86_64.zip
        ├── python.exe / python311.dll / python311.zip ...   ← embeddable Python（官方发行版，目标机零安装）
        ├── agent.pyc / plugins.pyc / iso9660.pyc / selfupdate.pyc   ← 编译后字节码（**零源码落盘**）
        ├── run_agent.cmd                                    ← 启动脚本模板（安装时重写）
        └── install_agent_windows.ps1                        ← 安装器（手工/远程安装共用）
    dist/agents/windows-x86_64/manifest.json                 ← 平台分发清单（artifact() 校验）

语义与用户口径一致：目标机**不装任何东西**（embeddable Python 随包自带）、
**不落任何源码**（只有 .pyc 字节码）；能力与 Linux 版一致（exec/文件/续传/sha256），
Windows 无 inotify 的边界由 Agent 如实自报。

用法：
    python scripts/build_agent_windows.py                 # 产出 + 打印清单 JSON
    python scripts/build_agent_windows.py --embed-url ... # 自定义 embeddable 下载地址
需要网络下载 embeddable 包（python.org）；已缓存（dist/agents/.downloads/）时离线可构建。
"""
import argparse
import base64
import hashlib
import json
import os
import py_compile
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT_DIR = ROOT / "agent"
DEFAULT_OUT = ROOT / "dist" / "agents"
DOWNLOAD_CACHE = DEFAULT_OUT / ".downloads"

# embeddable 版本必须与编译用 CPython **同主次版本**（.pyc magic 才一致）
EMBED_VERSION = "%d.%d.%d" % sys.version_info[:3]
EMBED_URL_TEMPLATE = ("https://www.python.org/ftp/python/{ver}/"
                      "python-{ver}-embed-amd64.zip")

# 与 PyInstaller 打包同一组模块（scripts/build_agent.py 的 hidden-import 集合）
AGENT_MODULES = ("backup_agent", "plugins", "iso9660", "selfupdate")
ENTRY_NAME = "agent.pyc"          # run_agent.cmd 的启动入口（= backup_agent.pyc）
_ZPTH = "python311._pth"


def agent_version() -> str:
    text = (AGENT_DIR / "backup_agent.py").read_text(encoding="utf-8")
    m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', text, re.M)
    return m.group(1) if m else "0.0.0"


def _arch() -> str:
    raw = (os.environ.get("AIDBM_WIN_ARCH") or "x86_64").strip().lower()
    if raw not in ("x86_64", "aarch64"):
        raise SystemExit("不支持的目标架构: %s（embeddable Python 仅提供 amd64/x86_64）" % raw)
    return raw


def ensure_embeddable(version: str, url: str) -> Path:
    """取得 embeddable zip（优先本地缓存；缺失才下载）。返回缓存路径。"""
    DOWNLOAD_CACHE.mkdir(parents=True, exist_ok=True)
    cache = DOWNLOAD_CACHE / ("python-%s-embed-amd64.zip" % version)
    if cache.is_file() and cache.stat().st_size > 1_000_000:
        zipfile.ZipFile(cache).close()          # 完整性自检
        return cache
    tmp = cache.with_suffix(".part")
    print("[build] 下载 embeddable Python %s：%s" % (version, url))
    import urllib.request
    with urllib.request.urlopen(url, timeout=120) as resp, tmp.open("wb") as fp:
        shutil.copyfileobj(resp, fp, 1 << 20)
    zipfile.ZipFile(tmp).close()                 # 校验 zip 完整再落名
    os.replace(tmp, cache)
    return cache


def compile_agent(staging: Path) -> None:
    """把 agent 源码编译成 .pyc 放进包根（源码绝不进包）。"""
    if "%d.%d" % sys.version_info[:2] != "3.11":
        raise SystemExit("构建机 Python 必须是 3.11.x（.pyc magic 需与 embeddable 一致），"
                         "当前 %s" % sys.version)
    for name in AGENT_MODULES:
        src = AGENT_DIR / (name + ".py")
        cfile = staging / (ENTRY_NAME if name == "backup_agent" else name + ".pyc")
        py_compile.compile(str(src), cfile=str(cfile), doraise=True)


def _write_run_cmd(staging: Path) -> None:
    body = (
        "@echo off\r\n"
        "cd /d \"%~dp0\"\r\n"
        "rem AIDBM Agent launcher template (installer rewrites token/port)\r\n"
        "set AIDBM_AGENT_TOKEN=CHANGE_ME\r\n"
        "set AIDBM_AGENT_SELFUPDATE=0\r\n"
        "set PYTHONIOENCODING=utf-8\r\n"
        "\"%~dp0python.exe\" %~dp0" + ENTRY_NAME + " --port 8466 %*\r\n"
    )
    (staging / "run_agent.cmd").write_bytes(body.encode("ascii"))


def build(arch: str, out_root: Path, embed_url: str) -> dict:
    version = agent_version()
    embed = ensure_embeddable(EMBED_VERSION, embed_url)

    target = out_root / ("windows-" + arch)
    target.mkdir(parents=True, exist_ok=True)
    zip_path = target / ("aidbm-agent-windows-%s.zip" % arch)
    manifest = target / "manifest.json"
    if manifest.exists():
        manifest.unlink()                        # 失败不留旧清单误导 artifact()

    staging = Path(tempfile.mkdtemp(prefix="aidbm-win-agent-"))
    try:
        with zipfile.ZipFile(embed) as zf:
            zf.extractall(staging)               # python.exe / python311.zip / _pth / dll
        compile_agent(staging)
        _write_run_cmd(staging)
        # ._pth 确认包含 "."（包根）——.pyc 模块 import 依赖它；缺失则补
        pth = staging / _ZPTH
        if pth.is_file():
            lines = pth.read_text(encoding="utf-8").splitlines()
            if not any(l.strip() == "." for l in lines if l.strip() and not l.strip().startswith("#")):
                lines.append(".")
            pth.write_text("\n".join(lines) + "\n", encoding="utf-8")
        installer = AGENT_DIR / "install_agent_windows.ps1"
        if installer.is_file():
            shutil.copy2(installer, staging / "install_agent_windows.ps1")

        with zip_path.open("wb") as raw:
            with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in sorted(staging.iterdir()):
                    if f.is_file():
                        zf.write(f, arcname=f.name)
        digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        metadata = {
            "version": version, "os": "windows", "arch": arch,
            "sha256": digest, "size": zip_path.stat().st_size,
            "format": "WIN-portable-bundle", "glibc": "any",
            "file": zip_path.name,
            "entry": ENTRY_NAME,
            "python": EMBED_VERSION,
            "source_sha256": hashlib.sha256(
                (AGENT_DIR / "backup_agent.py").read_bytes()).hexdigest(),
            "note": ("便携包：embeddable Python + 编译字节码，目标机零安装零源码；"
                     "PyInstaller exe 可后续在 Windows 构建机替换"),
        }
        tmp = manifest.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        os.replace(tmp, manifest)
        print(json.dumps(metadata, ensure_ascii=False))
        return metadata
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--embed-url", default=EMBED_URL_TEMPLATE.format(ver=EMBED_VERSION))
    ap.add_argument("--arch", default="", help="默认 x86_64（embeddable 仅 amd64）")
    args = ap.parse_args()
    arch = args.arch or _arch()
    build(arch, args.output.resolve(), args.embed_url)


if __name__ == "__main__":
    main()
