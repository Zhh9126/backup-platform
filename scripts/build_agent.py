#!/usr/bin/env python3
"""生成单文件 Agent 与平台侧发布清单（Linux ELF / Windows EXE）。

用法：
    # 在 Linux 构建机（产出 dist/agents/linux-x86_64/aidbm-agent）
    python scripts/build_agent.py

    # 在 Windows 构建机（产出 dist/agents/windows-x86_64/aidbm-agent.exe）
    python scripts\\build_agent.py --os windows

口径（2026-12-01）：Agent 只以**二进制单文件**下发，目标机零 Python、零源码；
因此 Windows 包必须在 Windows 上构建（PyInstaller 不支持交叉编译）。
"""
import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_ARCH = {"amd64": "x86_64", "x64": "x86_64", "x86_64": "x86_64",
         "arm64": "aarch64", "aarch64": "aarch64"}


def _arch() -> str:
    raw = (platform.machine() or "").strip().lower()
    return _ARCH.get(raw, raw)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "agents")
    parser.add_argument("--os", dest="os_name", choices=["linux", "windows"],
                        default=None, help="目标操作系统；缺省按当前构建机")
    args = parser.parse_args()

    target_os = args.os_name or ("windows" if sys.platform.startswith("win") else "linux")
    if target_os == "linux" and not sys.platform.startswith("linux"):
        parser.error("Linux 客户端须在 Linux 上构建")
    if target_os == "windows" and not sys.platform.startswith("win"):
        parser.error("Windows 客户端须在 Windows 上构建（PyInstaller 不支持交叉编译）")

    arch = _arch()
    if arch not in ("x86_64", "aarch64"):
        parser.error("不支持的目标架构: %s" % arch)

    target = args.output.resolve() / ("%s-%s" % (target_os, arch))
    target.mkdir(parents=True, exist_ok=True)
    source = ROOT / "agent" / "backup_agent.py"

    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
           "--name", "aidbm-agent",
           "--hidden-import", "plugins",      # 统一插件集随单文件打包
           "--hidden-import", "iso9660",      # BMR 内置 ISO9660 生成器
           "--hidden-import", "selfupdate",   # 自更新（装一次即可跟随平台版本）
           "--distpath", str(target),
           "--workpath", str(ROOT / "build" / "agent"),
           "--specpath", str(ROOT / "build" / "agent"),
           str(source)]
    if target_os == "linux":
        cmd[cmd.index("--onefile") + 1:cmd.index("--onefile") + 1] = ["--strip"]
    subprocess.run(cmd, cwd=ROOT, check=True)

    binary = target / ("aidbm-agent.exe" if target_os == "windows" else "aidbm-agent")
    if not binary.is_file():
        parser.error("构建产物缺失: %s" % binary)
    version = subprocess.check_output([str(binary), "--version"], text=True).strip()
    with binary.open("rb") as fp:
        digest = hashlib.file_digest(fp, "sha256").hexdigest()

    metadata = {"version": version, "os": target_os, "arch": arch,
                "sha256": digest, "size": binary.stat().st_size,
                "format": "EXE-onefile" if target_os == "windows" else "ELF-onefile",
                "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    # glibc 只对 Linux 有意义；Windows 没有该概念，写 any 供清单展示
    metadata["glibc"] = (platform.libc_ver()[1] or "") if target_os == "linux" else "any"

    temporary = target / "manifest.json.tmp"
    temporary.write_text(json.dumps(metadata, indent=2) + "\n")
    os.replace(temporary, target / "manifest.json")

    # 安装脚本（Windows PowerShell）作为发布物一起分发：平台运行时不再依赖 agent/
    # 源码目录，官方镜像只带二进制 + 安装器。
    installer = ROOT / "agent" / "install_agent_windows.ps1"
    if installer.is_file():
        out = args.output.resolve() / "installers"
        out.mkdir(parents=True, exist_ok=True)
        shutil.copy2(installer, out / "install_agent_windows.ps1")
    print(json.dumps(metadata))


if __name__ == "__main__":
    main()
