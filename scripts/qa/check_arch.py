#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞腾/鲲鹏（aarch64）适配自检：服务端能否在信创 ARM 环境部署。

鼎甲的卖点之一是「CDP 支持在飞腾架构 + 银河麒麟部署服务端，并可保护同架构客户端」。
本脚本检查 AIDBM 的**可移植性阻塞点**：

1. 依赖里有没有 x86 专有的二进制轮子（纯 Python 才能跨架构）；
2. 有没有 bundle 的 .so/.node/二进制只带 x86 版本；
3. 代码里有无 x86 指令集假设（如 `platform.machine() == 'x86_64'` 硬分支）。
"""
import json
import os
import platform
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BIN_EXT = (".so", ".so.1", ".node", ".dll", ".dylib")
X86_HINTS = ("x86_64", "amd64", "i686", "i386")
ARM_HINTS = ("aarch64", "arm64", "armv8", "loongarch64", "sw_64", "mips64")


def scan_binaries() -> list:
    hits = []
    for base in ("drivers", "tools", "static", "packages"):
        d = os.path.join(ROOT, base)
        if not os.path.isdir(d):
            continue
        for r, _dirs, files in os.walk(d):
            for f in files:
                p = os.path.join(r, f)
                low = f.lower()
                if any(low.endswith(e) for e in BIN_EXT) or low.endswith(".elf"):
                    hits.append(os.path.relpath(p, ROOT))
                if any(h in low for h in X86_HINTS):
                    hits.append(os.path.relpath(p, ROOT) + "（文件名含 x86 标识）")
    return hits[:50]


def scan_code_assumptions() -> list:
    import re
    pat = re.compile(r"(platform\.machine\(\)\s*==\s*[\"']x86_64|"
                     r"uname\.machine\(\)\s*==\s*[\"']x86_64)")
    hits = []
    for r, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in
                   (".venv", "node_modules", "__pycache__", ".git", "build")]
        for f in files:
            if not f.endswith(".py") or "scripts/qa/" in p.replace(os.sep, "/"):
                continue
            p = os.path.join(r, f)
            try:
                src = open(p, encoding="utf-8", errors="ignore").read()
            except OSError:
                continue
            for m in pat.finditer(src):
                hits.append("%s: %s" % (os.path.relpath(p, ROOT),
                                        m.group(0)[:60]))
    return hits[:20]


def python_deps() -> dict:
    """列出已装依赖，标出「需要编译」的（跨架构时最可能装不上）。"""
    out = {}
    try:
        from importlib.metadata import distributions
        for d in distributions():
            name = (d.metadata.get("Name") or "").strip()
            if not name:
                continue
            files = d.files or []
            has_ext = any(str(f).endswith(BIN_EXT) for f in files)
            out[name] = "binary" if has_ext else "pure-python"
    except Exception:  # noqa: BLE001
        pass
    return out


def main() -> int:
    mach = platform.machine()
    print("== 当前架构: %s (%s) ==" % (mach, platform.platform()))
    print("   判定: %s" % ("ARM/信创架构" if any(h in mach.lower() for h in ARM_HINTS)
                          else "x86 架构"))
    bins = scan_binaries()
    print("\n== 仓库内二进制/含架构标识文件: %d 个 ==" % len(bins))
    for b in bins[:10]:
        print("   -", b)
    if not bins:
        print("   （无——纯代码分发，可跨架构）")
    assum = scan_code_assumptions()
    print("\n== 代码里的 x86 硬假设: %d 处 ==" % len(assum))
    for a in assum[:8]:
        print("   -", a)
    if not assum:
        print("   （无）")
    deps = python_deps()
    binary = sorted([k for k, v in deps.items() if v == "binary"])
    print("\n== 依赖: %d 个，其中带二进制扩展 %d 个 ==" % (len(deps), len(binary)))
    for b in binary[:12]:
        print("   -", b)
    print("\n== 结论 ==")
    blockers = len([b for b in bins if "x86" in b]) + len(assum)
    if blockers == 0:
        print("   平台本体无架构阻塞点（纯 Python + SSH 驱动），"
              "可在 aarch64/飞腾部署；需在目标机用系统 Python 重装二进制依赖"
              "（wheel 由对应架构提供）。")
    else:
        print("   存在 %d 处架构相关阻塞点，需逐项确认（见上）。" % blockers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
