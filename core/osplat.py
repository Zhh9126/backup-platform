# -*- coding: utf-8 -*-
"""操作系统备份的「系统识别 + 归档器适配」层（2026-12-04）。

背景：AIDBM 的操作系统备份走「SSH 只读 + 归档流」通道，此前只有一条
GNU tar 主路（外加 bsdtar / busybox tar 兼容），因此实际覆盖范围被
`tar` 的具体实现绑死：

* Linux 各发行版（含麒麟 / UOS / openEuler / 龙蜥等国产系统）：GNU tar 或
  bsdtar 可用，能备；
* **AIX / Solaris / HP-UX**：自带的是 POSIX/SysV tar，不认识
  `--exclude` / `--xattrs` / `--checkpoint`，也没有 `--transform`，
  旧实现会整趟失败（选项报错）；
* 个别裁剪系统连 tar 都没有，只有 `pax` 或 `cpio`。

本模块把「用哪个归档器、怎么排除、怎么保证是裸流」抽成可测试的纯函数：

* ``detect(host)``：一次 SSH 往返采集 uname / os-release / 归档器可用性，
  归一成 platform fingerprint（family / distro / arch / archiver）；
* ``plan_stream_script()``：对 pax / cpio / 通用 tar 生成远端打包脚本
  （`find ... | grep -v 排除 | pax -w -f -`），排除规则用 find+grep 表达，
  **不依赖 GNU 扩展**，这是 AIX/Solaris/HP-UX 上唯一可靠的做法；
* ``extract_script()``：按归档格式生成解包命令（ustar 用 tar/pax，
  newc 用 cpio），恢复端不再一律假设 GNU tar。

诚实边界：AIX / Solaris / HP-UX 无真机环境，命令按 POSIX 规范构造并用
`bash -n` + 参数级单测锁定；cpio 通道在本机（CentOS 7 + cpio）真实验证。
未验证的组合在 ``SUPPORT_MATRIX`` 里明确标注，不当作"已支持"对外承诺。
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess

FAMILY_LABELS = {
    "linux": "Linux",
    "windows": "Windows",
    "aix": "IBM AIX",
    "solaris": "Oracle Solaris",
    "hpux": "HP-UX",
    "bsd": "BSD",
    "macos": "macOS",
    "unknown": "未知系统",
}

# 发行版归一（ID / ID_LIKE 命中即用；只影响展示与提示，不改变归档逻辑）
DISTRO_LABELS = {
    "kylin": "银河麒麟 Kylin",
    "neokylin": "中标麒麟 NeoKylin",
    "openkylin": "openKylin",
    "uos": "统信 UOS",
    "uniontech": "统信 UOS",
    "deepin": "Deepin",
    "openeuler": "openEuler",
    "anolis": "龙蜥 Anolis OS",
    "opencloudos": "OpenCloudOS",
    "tencentos": "TencentOS",
    "euleros": "EulerOS",
    "bclinux": "BClinux",
    "alios": "AliOS",
    "loongnix": "Loongnix",
    "rocky": "Rocky Linux",
    "almalinux": "AlmaLinux",
    "centos": "CentOS",
    "rhel": "Red Hat Enterprise Linux",
    "ol": "Oracle Linux",
    "oracle": "Oracle Linux",
    "fedora": "Fedora",
    "amzn": "Amazon Linux",
    "ubuntu": "Ubuntu",
    "debian": "Debian",
    "raspbian": "Raspbian",
    "linuxmint": "Linux Mint",
    "sles": "SUSE Linux Enterprise",
    "sle": "SUSE Linux Enterprise",
    "opensuse-leap": "openSUSE Leap",
    "opensuse-tumbleweed": "openSUSE Tumbleweed",
    "arch": "Arch Linux",
    "alpine": "Alpine Linux",
    "gentoo": "Gentoo",
}

# 需要走「POSIX 归档器」的家族（自带 tar 不支持 GNU 扩展）
UNIX_FAMILIES = ("aix", "solaris", "hpux")

# 一次 SSH 往返拿全（顺序敏感：先 family，再发行版，再归档器）
PROBE_SCRIPT = r"""
echo '@@S@@'; uname -s 2>/dev/null
echo '@@R@@'; uname -r 2>/dev/null
echo '@@M@@'; uname -m 2>/dev/null
echo '@@OSREL@@'; cat /etc/os-release 2>/dev/null | head -40
echo '@@LSB@@'; cat /etc/lsb-release 2>/dev/null | head -10
echo '@@REL@@'; cat /etc/kylin-release /etc/system-release /etc/redhat-release 2>/dev/null | head -3
echo '@@TARVER@@'; tar --version 2>&1 | head -2
echo '@@TARPATH@@'; command -v tar 2>/dev/null
echo '@@PAX@@'; command -v pax 2>/dev/null
echo '@@CPIO@@'; command -v cpio 2>/dev/null
echo '@@INIT@@'; ps -p 1 -o comm= 2>/dev/null
echo '@@SELINUX@@'; (command -v getenforce >/dev/null 2>&1 && getenforce 2>/dev/null) || true
echo '@@EGREP@@'; (echo x | grep -E x >/dev/null 2>&1 && echo yes) || echo no
echo '@@XDEV@@'; (find / -maxdepth 0 -xdev -print >/dev/null 2>&1 && echo yes) || echo no
"""

# 归档器选择优先级（Linux/BSD：GNU 生态；UNIX：POSIX 工具）
# UNIX 家族优先 pax（POSIX 标准、AIX/Solaris/HP-UX 都有），其次系统自带 tar
# （只用 POSIX 选项，归档仍是 tar 格式，平台侧可正常解析与校验），
# cpio 仅当两者都不可用时兜底（newc 不是 tar 格式，平台侧无法生成文件清单）。
_LINUX_PREFERENCE = ("gnu", "bsdtar", "busybox", "pax", "cpio")
_UNIX_PREFERENCE = ("pax", "generic", "cpio")

# 各家族「整机元数据（分区表 / 引导 / LVM）」的采集能力
_METADATA_SUPPORT = {
    "linux": True,     # lsblk/findmnt/grub/dracut 完整
    "bsd": False,
    "aix": False,      # 需 lspv/bosboot，当前未适配
    "solaris": False,  # 需 format/zpool，当前未适配
    "hpux": False,     # 需 ioscan/vgdisplay，当前未适配
    "windows": True,   # 走 PowerShell（已有实现）
    "unknown": False,
}


def _section(text: str) -> dict:
    """把 `@@KEY@@` 分隔的探测输出切成字典（同 key 多行用换行拼接）。"""
    out, key = {}, None
    for line in (text or "").splitlines():
        m = re.match(r"^@@([A-Z]+)@@\s*(.*)$", line)
        if m:
            key = m.group(1)
            out[key] = m.group(2).strip()
            continue
        if key:
            prev = out.get(key) or ""
            out[key] = (prev + "\n" + line).strip() if prev else line.strip()
    return out


def _parse_kv(text: str) -> dict:
    """解析 os-release / lsb-release 形式的 KEY=VALUE。"""
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip("\"'")
    return out


def _family(uname_s: str, osrel: dict) -> str:
    s = (uname_s or "").strip().lower()
    if s.startswith("linux"):
        return "linux"
    if s == "aix":
        return "aix"
    if s == "sunos":
        return "solaris"
    if s == "hp-ux":
        return "hpux"
    if "freebsd" in s or "openbsd" in s or "netbsd" in s or "dragonfly" in s:
        return "bsd"
    if s == "darwin":
        return "macos"
    if osrel:
        return "linux"     # 有 os-release 但没有 uname（极少见，按 Linux 处理）
    return "unknown"


def _distro(osrel: dict, lsbrel: dict, rel_text: str) -> tuple:
    """返回 (distro_id, distro_label)。os-release 优先，其次 lsb，最后 /etc/*release。"""
    did = (osrel.get("ID") or lsbrel.get("DISTRIB_ID") or "").strip().lower()
    label = (osrel.get("PRETTY_NAME") or osrel.get("NAME")
             or lsbrel.get("DISTRIB_DESCRIPTION") or "").strip()
    if not did:
        low = (rel_text or "").lower()
        for key in ("kylin", "neokylin", "uos", "openeuler", "anolis", "centos",
                    "red hat", "rocky", "almalinux", "suse", "debian", "ubuntu"):
            if key in low:
                did = "rhel" if key == "red hat" else key.replace(" ", "")
                break
    if did and not label:
        label = DISTRO_LABELS.get(did, did)
    return did, label


def _pick_archiver(family: str, tarver: str, tar_path: str,
                   pax_path: str, cpio_path: str) -> tuple:
    """返回 (archiver, available_list, notes)。"""
    low = (tarver or "").lower()
    available = []
    if tar_path:
        if "gnu tar" in low:
            available.append("gnu")
        elif "libarchive" in low or "bsdtar" in low:
            available.append("bsdtar")
        elif "busybox" in low:
            available.append("busybox")
        else:
            available.append("generic")
    if pax_path:
        available.append("pax")
    if cpio_path:
        available.append("cpio")
    notes = []
    if not available:
        return "none", available, ["目标机没有可用的归档器（tar / pax / cpio 均不可用）"]
    if family in UNIX_FAMILIES:
        label = FAMILY_LABELS.get(family, family)
        for cand in _UNIX_PREFERENCE:
            if cand not in available:
                continue
            if cand == "pax":
                notes.append("%s 自带 tar 不认 GNU 扩展，使用 POSIX pax 打包" % label)
            elif cand == "generic":
                notes.append("%s 未找到 pax，使用系统自带 tar（仅 POSIX 选项，"
                             "排除规则改由 find/grep 表达）" % label)
            else:
                notes.append("%s 未找到 pax / tar，回退 cpio（newc 格式）" % label)
            return cand, available, notes
        return "generic", available, notes
    for cand in _LINUX_PREFERENCE:
        if cand in available:
            return cand, available, notes
    return available[0], available, notes


def classify(probe_text: str) -> dict:
    """把探测输出归一成平台指纹（纯函数，便于单测）。"""
    sec = _section(probe_text)
    osrel = _parse_kv(sec.get("OSREL", ""))
    lsbrel = _parse_kv(sec.get("LSB", ""))
    family = _family(sec.get("S", ""), osrel)
    did, label = _distro(osrel, lsbrel, sec.get("REL", ""))
    archiver, available, notes = _pick_archiver(
        family, sec.get("TARVER", ""), sec.get("TARPATH", ""),
        sec.get("PAX", ""), sec.get("CPIO", ""))
    version = (osrel.get("VERSION_ID") or lsbrel.get("DISTRIB_RELEASE") or "").strip()
    fmt = "newc" if archiver == "cpio" else "ustar"
    return {
        "family": family,
        "family_label": FAMILY_LABELS.get(family, family),
        "distro": did,
        "distro_label": label or (DISTRO_LABELS.get(did) or did),
        "version": version,
        "kernel": sec.get("R", ""),
        "arch": sec.get("M", ""),
        "archiver": archiver,
        "archivers_available": available,
        "archive_format": fmt,
        "init": sec.get("INIT", ""),
        "selinux": sec.get("SELINUX", ""),
        "has_egrep": (sec.get("EGREP", "").strip().lower() == "yes"),
        "find_xdev": (sec.get("XDEV", "").strip().lower() == "yes"),
        "metadata_supported": bool(_METADATA_SUPPORT.get(family)),
        "notes": notes,
    }


def detect(host=None, timeout: int = 45) -> dict:
    """识别目标系统（host=None 为本机）。失败不抛异常，family=unknown。"""
    text = ""
    try:
        if host:
            from core import remote_dump
            r = remote_dump.remote_exec_capture(host, PROBE_SCRIPT, timeout=timeout)
            text = (r.get("stdout") or "") + "\n" + (r.get("stderr") or "")
        else:
            text = subprocess.run(["/bin/sh", "-c", PROBE_SCRIPT],
                                  capture_output=True, text=True,
                                  timeout=timeout).stdout or ""
    except Exception as exc:                      # noqa: BLE001
        return {"family": "unknown", "family_label": "未知系统",
                "archiver": "gnu", "archive_format": "ustar",
                "archivers_available": [], "metadata_supported": False,
                "notes": ["系统探测失败（按默认 GNU tar 尝试）：%s"
                          % (str(exc) or type(exc).__name__)]}
    return classify(text)


# ---------------------------------------------------------------- 命令构造

def _exclude_regex(excludes, base: str) -> str:
    """把排除清单转成「相对成员路径」正则（用于 grep -Ev 过滤 find 输出）。

    base 是 find 的起点（目录场景为 "."，文件场景为空）。只做前缀匹配，
    与 GNU tar 的 --exclude 语义保持一致（排除整棵子树）。
    """
    parts = []
    for item in excludes or ():
        raw = str(item).strip()
        if not raw:
            continue
        raw = raw.lstrip("/").rstrip("/")
        if not raw:
            continue
        if base == ".":
            parts.append(r"\./" + re.escape(raw) + r"(?:/|$)")
        else:
            parts.append(r"(?:^|/)" + re.escape(raw) + r"(?:/|$)")
    if not parts:
        return ""
    return "^(?:" + "|".join(parts) + ")"


def plan_stream_script(archiver: str, source: str, source_is_file: bool,
                       excludes=None) -> dict:
    """构造「输出到 stdout 的裸归档流」远端脚本（pax / cpio / 通用 tar）。

    返回 {"kind","format","script","notes"}；kind 与入参一致。
    为什么要 find+grep 而不是归档器自带排除：AIX/Solaris/HP-UX 的 tar 和
    pax 都没有 --exclude，只有 find 的 -print 输出是我们能完全控制的口径。
    """
    src = str(source or "").strip()
    if not src.startswith("/"):
        raise ValueError("源路径必须是绝对路径: %s" % source)
    parent = os.path.dirname(src) or "/"
    entry = os.path.basename(src) if source_is_file else "."
    base = "." if not source_is_file else ""
    if not source_is_file:
        parent = src
    regex = _exclude_regex(excludes, base)
    notes = []
    # **只列普通文件与符号链接**：这些归档器从 stdin 读路径列表时，遇到目录
    # 成员会自己递归展开（POSIX pax 与 GNU tar -T 都是），而 find 已经把目录
    # 里的文件逐个列出来了 —— 两者叠加会让每个文件被打包 N 次（实测 /etc
    # 558 个文件出 1854 个成员、90MB vs 23MB，恢复时还会因同名成员重复失败）。
    # `\( -type f -o -type l \)` 是 POSIX find 语法，各家实现一致。
    find_expr = "find %s -xdev \\( -type f -o -type l \\) -print 2>/dev/null" % shlex.quote(entry)
    if regex:
        pipe = "%s | grep -Ev %s" % (find_expr, shlex.quote(regex))
    else:
        pipe = find_expr
    notes.append("目录成员不单独归档（避免归档器递归展开造成重复），"
                 "目录权限/时间戳不随归档保留，文件内容与权限完整")
    if archiver == "pax":
        tail = "pax -w -x ustar -f -"
        fmt = "ustar"
    elif archiver == "cpio":
        tail = "cpio -o -H newc 2>/dev/null"
        fmt = "newc"
    else:                        # generic tar：只用 POSIX 选项
        tail = "tar -cf - -T -"
        fmt = "ustar"
        notes.append("使用通用 tar（未知实现）：排除规则由 find/grep 表达，"
                      "不使用 --exclude/--xattrs 等 GNU 扩展")
    script = ("cd %s && %s | %s" % (shlex.quote(parent), pipe, tail))
    if not source_is_file:
        notes.append("归档成员为 ./ 相对路径；恢复时解包到目标目录即可，"
                     "不需要额外前缀变换")
    return {"kind": archiver, "format": fmt, "script": script, "notes": notes}


def extract_script(fmt: str, archive_remote: str, target: str) -> dict:
    """按归档格式生成**远端**解包脚本。

    fmt ∈ tar|ustar|newc|cpio；newc 必须用 cpio，其余优先 tar（POSIX ustar
    是 tar 家族，tar 与 pax 都能解）。
    """
    tar_path = shlex.quote(str(archive_remote))
    tgt = shlex.quote(str(target))
    f = (fmt or "tar").lower()
    if f in ("newc", "cpio"):
        return {"tool": "cpio",
                "script": "mkdir -p %s && cd %s && cpio -idm --quiet < %s"
                          % (tgt, tgt, tar_path)}
    return {"tool": "tar",
            "script": "mkdir -p %s && tar -xf %s -C %s" % (tgt, tar_path, tgt)}


# ------------------------------------------------------- 对外支持矩阵（诚实版）

SUPPORT_MATRIX = [
    {"group": "Linux（RHEL 系）", "items": "RHEL / CentOS / Rocky / AlmaLinux / Oracle Linux / "
                                          "Fedora / openEuler / 龙蜥 Anolis / OpenCloudOS / "
                                          "TencentOS / EulerOS / BCLinux / Amazon Linux",
     "archiver": "GNU tar（主）/ bsdtar（备）", "verified": "本机 CentOS 7 与 170/171 真机实测"},
    {"group": "Linux（DEB 系）", "items": "Ubuntu / Debian / Raspbian / Linux Mint / Deepin",
     "archiver": "GNU tar（主）/ bsdtar（备）", "verified": "GNU tar 路径共用同一实现（命令级单测）"},
    {"group": "Linux（SUSE 系）", "items": "SLES / openSUSE Leap / Tumbleweed",
     "archiver": "GNU tar（主）/ bsdtar（备）", "verified": "GNU tar 路径共用同一实现（命令级单测）"},
    {"group": "国产 Linux", "items": "银河麒麟 Kylin / 中标麒麟 NeoKylin / 统信 UOS / openKylin / "
                                     "Loongnix / AliOS",
     "archiver": "GNU tar 或 bsdtar（自动探测）", "verified": "识别与命令路径单测；未见真机"},
    {"group": "Windows", "items": "Windows Server 2008R2+ / Windows 10+",
     "archiver": "系统自带 tar.exe（bsdtar）", "verified": "192.168.1.24 真机实测（文件+SQL Server）"},
    {"group": "AIX", "items": "AIX 5.3 / 6.1 / 7.1 / 7.2 / 7.3",
     "archiver": "POSIX pax（无 pax 时系统自带 tar，仅 POSIX 选项）", "verified": "未真机验证（无环境，命令按 POSIX 构造 + bash -n 锁定）"},
    {"group": "Solaris", "items": "Solaris 10 / 11（含 Sparc / x86）",
     "archiver": "POSIX pax（无 pax 时系统自带 tar，仅 POSIX 选项）", "verified": "未真机验证（无环境）"},
    {"group": "HP-UX", "items": "HP-UX 11i v1 / v2 / v3",
     "archiver": "POSIX pax（无 pax 时系统自带 tar，仅 POSIX 选项）", "verified": "未真机验证（无环境）"},
    {"group": "BSD", "items": "FreeBSD / OpenBSD / NetBSD",
     "archiver": "bsdtar（系统自带）", "verified": "命令路径单测（未真机）"},
    {"group": "macOS", "items": "macOS 11+（仅文件级，不含整机引导）",
     "archiver": "bsdtar（系统自带）", "verified": "未验证（一般不用作服务器）"},
]


def matrix() -> list:
    return [dict(x) for x in SUPPORT_MATRIX]
