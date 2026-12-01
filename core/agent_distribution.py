"""统一 Agent 发布与一键部署。

二进制下发（2026-12-01 起，覆盖 11-26 的源码包策略）
---------------------------------------------------
用户口径：「**不应该有源代码，Agent 下发到客户端就是以二进制文件的形式**」。
因此：

1. **唯一发布物 = ELF 单文件二进制**：``dist/agents/linux-<arch>/aidbm-agent``
   （PyInstaller 产物，目标机零 Python 依赖、零源码落盘）；
2. 平台**不再内置 agent/ 源码目录**，官方镜像只带 x86_64 二进制；
   其它架构在同架构 Linux 构建机运行 ``scripts/build_agent.py`` 生成；
3. 缺包时 :func:`availability` 返回结构化原因，API 不再抛 500 堆栈，
   页面只提示一次可执行的处置方式。

安装过程保持：内容寻址暂存 → SHA256 校验 → systemd 单元原子替换 → 探活 →
失败回滚。2026-11-25 另修三处现场问题：

- **防火墙**：目标机 firewalld/ufw 在跑时自动放行 Agent 端口（原来端口不通
  会被误报成「服务没起来」）；
- **诊断分层**：探活失败时先做目标机**本地**端口自查，区分「服务没起来」与
  「服务起来了但平台到目标机的网络/防火墙不通」，并保留现场（不再删掉
  systemd 单元导致 ``systemctl status aidbm-agent`` 报 unit not found）；
- **保留现场**：全新安装失败时保留已装文件与单元（仅不 enable），并把
  journalctl 输出落盘到 ``/var/log/aidbm-agent-install.log``，便于离线排障。

2026-11-26 追加：**装完自动保持最新**——安装时把平台地址写入
``/etc/aidbm-agent/agent.env``，Agent 端的 ``agent/selfupdate.py`` 线程
定期比对平台清单，版本变化即下载替换并重启（见 :func:`agent_manifest`）。
"""
import base64
import gzip
import hashlib
import json
import os
import platform
import re
import shlex
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

import config
from core import agent_hosts, lease, db

BINARY = "/opt/aidbm-agent/aidbm-agent"
UNIT = "/etc/systemd/system/aidbm-agent.service"
ENVIRONMENT = "/etc/aidbm-agent/agent.env"
LEGACY_FILES = ("backup_agent.py", "agent_loader.py", "agent_payload.enc")
DIAG_LOG = "/var/log/aidbm-agent-install.log"
# 自更新状态（记录当前已安装的源码包摘要/版本，供 Agent 端比对，避免重复下载）
STATE_FILE = "/opt/aidbm-agent/.selfupdate.json"

AGENT_SOURCE_FILES = ("backup_agent.py", "plugins.py", "iso9660.py",
                      "selfupdate.py", "install_agent_windows.ps1")
ARCH_ALIASES = {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64",
                "armv8l": "aarch64", "loongarch64": "loongarch64",
                "loong64": "loongarch64", "mips64": "mips64",
                "mips64el": "mips64", "sw_64": "sw_64", "sw64": "sw_64"}

# 源码包缓存（按源码指纹失效）：Agent 自更新会周期拉清单，避免重复打包
_BUNDLE_CACHE = {}


def _source_fingerprint(source: Path) -> str:
    """源码指纹（文件名 + 大小 + mtime）：变了就重新打包。"""
    parts = []
    for name in AGENT_SOURCE_FILES:
        f = source / name
        try:
            st = f.stat()
            parts.append("%s:%d:%d" % (name, st.st_size, st.st_mtime_ns))
        except OSError:
            parts.append("%s:missing" % name)
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def normalize_arch(arch: str) -> str:
    arch = (arch or "").strip().lower()
    return ARCH_ALIASES.get(arch, arch)


def source_mode_allowed() -> bool:
    """源码下发是否被我方**刻意放开**（默认关闭）。

    产品口径：Agent 下发到客户端只有二进制一种形态。源码包仅用于研发调试
    （同架构构建机上跑 pypi 依赖、或临时验证 agent/ 改动），必须显式设置
    ``AIDBM_AGENT_ALLOW_SOURCE=1`` 才可用；官方镜像与离线包都不设该变量。
    """
    return str(os.environ.get("AIDBM_AGENT_ALLOW_SOURCE") or "").strip().lower() in (
        "1", "true", "yes", "on")


# --------------------------------------------------------------------------- #
# 发布包解析
# --------------------------------------------------------------------------- #
# 发布物布局：Linux = ELF 单文件；Windows 支持两种形态——
#   exe 单文件（Windows 构建机 PyInstaller 产出）与
#   便携包 zip（平台机 scripts/build_agent_windows.py 产出：
#   embeddable Python + 编译字节码，目标机零安装零源码）。
_ARTIFACT_LAYOUT = {
    "linux": {"dir": "linux-{arch}", "file": "aidbm-agent",
              "magics": (b"\x7fELF",), "format": "ELF-onefile",
              "hint": ("官方镜像已内置 x86_64 包；其它架构请在同架构 Linux 构建机运行 "
                       "scripts/build_agent.py 后重启平台。")},
    "windows": {"dir": "windows-{arch}",
                "files": ("aidbm-agent.exe", "aidbm-agent-windows-{arch}.zip"),
                "hint": ("平台未内置 Windows 发布包。在平台机直接构建便携包："
                         "python scripts/build_agent_windows.py（首次联网取 embeddable "
                         "Python，之后离线可重建）；或在 Windows 构建机运行 "
                         "scripts\\build_agent.py --os windows 产出 exe 后拷入并重启平台。")},
}


def artifact(arch="x86_64", os_name="linux"):
    """取发布包（linux=ELF 单文件 / windows=exe 单文件或便携包 zip），不存在则 ValueError。"""
    arch = normalize_arch(arch)
    os_name = (os_name or "linux").strip().lower()
    layout = _ARTIFACT_LAYOUT.get(os_name) or _ARTIFACT_LAYOUT["linux"]
    directory = (Path(config.BASE_DIR) / "dist" / "agents"
                 / layout["dir"].format(arch=arch))
    candidates = tuple(layout.get("files") or (layout.get("file"),))
    try:
        metadata = json.loads((directory / "manifest.json").read_text())
        # 清单声明了具体文件名时优先（同目录允许 exe / 便携包共存）
        names = []
        declared = metadata.get("file")
        if declared:
            names.append(declared)
        for c in candidates:
            n = c.format(arch=arch) if c else None
            if n and n not in names:
                names.append(n)
        path = None
        for name in names:
            p = directory / name
            if p.is_file():
                path = p
                break
        if path is None:
            raise ValueError(
                "平台未预置 %s %s 架构的 Agent 发布包（dist/agents/%s）。%s"
                % (os_name, arch, layout["dir"].format(arch=arch), layout["hint"]))
        with path.open("rb") as fp:
            head = fp.read(4)
            lower = path.name.lower()
            magics = ((b"PK\x03\x04",) if lower.endswith(".zip")
                      else (b"MZ",) if lower.endswith(".exe")
                      else tuple(layout.get("magics") or ()))
            if not any(head.startswith(m) for m in magics):
                raise ValueError("Agent 发布包格式不符（%s）" % path.name)
            fp.seek(0)
            digest = hashlib.sha256()
            for chunk in iter(lambda: fp.read(1 << 20), b""):
                digest.update(chunk)
        if metadata.get("sha256") != digest.hexdigest() or metadata.get("size") != path.stat().st_size:
            raise ValueError("Agent 发布包摘要或大小不一致，请重新构建")
        if metadata.get("os") != os_name or metadata.get("arch") != arch:
            raise ValueError("Agent 发布清单的平台不匹配")
        return path, metadata
    except (OSError, KeyError, json.JSONDecodeError) as exc:
        raise ValueError(
            "平台未预置 %s %s 架构的 Agent 发布包（dist/agents/%s）。%s"
            % (os_name, arch, layout["dir"].format(arch=arch), layout["hint"])) from exc


def available_arches():
    """已预置 ELF 发布包的架构清单（只读扫描，缺包不报错）。"""
    found = []
    for arch in ("x86_64", "aarch64", "loongarch64", "mips64", "sw_64"):
        try:
            _, metadata = artifact(arch)
            found.append(dict(metadata, mode="elf"))
        except ValueError:
            continue
    return found


def availability():
    """分发可用性快照：供 API / 页面展示，**任何情况下都不抛异常**。

    返回 ``{"available": bool, "reason": str, "packages": [...]}``——缺包时
    页面据此展示一次明确提示，而不是每次都刷一条 500 堆栈。
    """
    local_arch = normalize_arch(platform.machine().lower())
    packages = available_arches()
    if packages:
        primary = next((p for p in packages if p.get("arch") == local_arch), packages[0])
        return {"available": True, "reason": "", "packages": packages,
                "arch": primary.get("arch"), "version": primary.get("version"),
                "sha256": primary.get("sha256"), "size": primary.get("size")}
    try:
        artifact(local_arch)
        reason = ""
    except ValueError as exc:
        reason = str(exc)
    return {"available": False, "reason": reason, "packages": [],
            "arch": local_arch, "version": "", "sha256": "", "size": 0}


def agent_source_dir() -> Path:
    """定位 agent 源码目录（源码运行 / PyInstaller 冻结 / 安装目录三种形态）。"""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "agent")
    candidates.append(Path(config.BASE_DIR) / "agent")
    candidates.append(Path(__file__).resolve().parents[1] / "agent")
    for c in candidates:
        if (c / "backup_agent.py").is_file():
            return c
    raise ValueError("平台未内置 Agent 源码目录（二进制下发模式不带源码）。"
                     "该入口仅供研发调试：如需源码形态请设置 "
                     "AIDBM_AGENT_ALLOW_SOURCE=1；正式安装请用二进制发布包 "
                     "dist/agents/linux-<arch>/aidbm-agent")


def windows_artifact_meta(arch="x86_64"):
    """Windows 单文件 Agent（aidbm-agent.exe）的 (path, metadata)；缺失返回 (None, {})。

    只认**预编译二进制**，绝不回退源码（客户端不落 Python 源码）。
    """
    for a in ([normalize_arch(arch)] if arch else []):
        try:
            path, meta = artifact(a, "windows")
            return path, meta
        except ValueError:
            continue
    # 未指定架构时，扫描已预置的 Windows 包
    root = Path(config.BASE_DIR) / "dist" / "agents"
    if root.is_dir():
        for d in sorted(root.glob("windows-*")):
            arch_name = d.name.split("-", 1)[-1]
            try:
                return artifact(arch_name, "windows")
            except ValueError:
                continue
    return None, {}


def windows_artifact() -> Optional[Path]:
    """Windows 单文件 Agent 路径（缺失返回 None），供 API 判断是否可下发。"""
    path, _meta = windows_artifact_meta()
    return path


def windows_installer() -> Optional[Path]:
    """Windows 安装脚本（PowerShell）位置：优先随发布物分发，其次研发目录。

    2026-12-01 起官方镜像不带 ``agent/`` 源码，安装脚本作为**安装器**随
    ``dist/agents/installers/`` 分发（它不是 Agent 源码，不需要在目标机运行
    Python），因此 Windows 手工安装不依赖平台是否带源码。
    """
    for c in (Path(config.BASE_DIR) / "dist" / "agents" / "installers"
              / "install_agent_windows.ps1",
              Path(config.BASE_DIR) / "agent" / "install_agent_windows.ps1"):
        if c.is_file():
            return c
    return None


def _source_version(source: Path) -> str:
    try:
        text = (source / "backup_agent.py").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "0.0.0"
    m = re.search(r'^VERSION\s*=\s*["\']([^"\']+)["\']', text, re.M)
    return m.group(1) if m else "0.0.0"


def source_bundle() -> dict:
    """把 agent 源码打成 tar.gz（内存临时文件），返回包描述。

    **默认拒绝**（2026-12-01 产品口径：客户端只收二进制）。仅当显式设置
    ``AIDBM_AGENT_ALLOW_SOURCE=1``（研发调试）才允许打包，避免任何入口
    在没有二进制包时"悄悄"把源码推到客户端。

    打包结果按源码指纹缓存：Agent 自更新会周期性地拉清单（每台 Agent 一次），
    不缓存的话每次请求都要重新 tar+gzip 一遍源码，纯属浪费。
    """
    if not source_mode_allowed():
        raise ValueError(
            "源码下发已停用：Agent 只以二进制（ELF 单文件）下发，目标机不落源码。"
            "研发调试如需源码形态，请设置 AIDBM_AGENT_ALLOW_SOURCE=1 后重试")
    source = agent_source_dir()
    fingerprint = _source_fingerprint(source)
    cached = _BUNDLE_CACHE.get("bundle")
    if cached and _BUNDLE_CACHE.get("fingerprint") == fingerprint:
        try:
            if os.path.isfile(cached["path"]):
                return cached
        except Exception:
            pass
    buffer_path = Path(tempfile.mkdtemp(prefix="aidbm-agent-pkg-")) / "agent.tar.gz"
    # 摘要用于目标机内容寻址暂存（staging/<sha256> 已存在就不重传），
    # 因此打包必须**可复现**：gzip 头与 tar 成员的 mtime/属主全部归零、
    # 不写文件名，否则同一份源码每次打包摘要都变（gzip 头默认带当前时间），
    # 暂存缓存永远命中不了。
    with buffer_path.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", mtime=0, fileobj=raw) as gz:
            with tarfile.open(fileobj=gz, mode="w") as tar:
                for name in AGENT_SOURCE_FILES:
                    f = source / name
                    if not f.is_file():
                        continue
                    info = tar.gettarinfo(str(f), arcname=name)
                    info.mtime = 0
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    with f.open("rb") as fp:
                        tar.addfile(info, fp)
    digest = hashlib.sha256()
    with buffer_path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            digest.update(chunk)
    metadata = {
        # 源码包跨平台（Python 纯标准库）：Windows 目标机也下这个包，
        # 标成 linux 会让「发布物清单」误导演示成仅 Linux 可用。
        "version": _source_version(source), "os": "any", "arch": "any",
        "sha256": digest.hexdigest(), "size": buffer_path.stat().st_size,
        "glibc": "any", "format": "python-source", "mode": "python",
        "files": [n for n in AGENT_SOURCE_FILES if (source / n).is_file()],
    }
    bundle = {"mode": "python", "path": buffer_path, "metadata": metadata}
    _BUNDLE_CACHE["fingerprint"] = fingerprint
    _BUNDLE_CACHE["bundle"] = bundle
    return bundle


def resolve_package(arch: str, glibc: str, python_ver: str, prefer: str = "elf") -> dict:
    """选择发布物：**Agent 只以二进制（ELF 单文件）下发**。

    用户口径（2026-12-01，覆盖 11-26 的源码包策略）：「不应该有源代码，
    Agent 下发到客户端就是以二进制文件的形式」。因此：

    - **默认 ``elf``**：直接下发 ``dist/agents/linux-<arch>/aidbm-agent``
      （PyInstaller 单文件，目标机零依赖、零源码落盘）；
    - ``python`` 只在运维显式指定时可用（且平台需带 ``agent/`` 源码，官方
      镜像**不含**源码，因此该形态默认不可用——仅作研发环境调试入口）；
    - ``auto`` 视为 ``elf``，不再静默改发源码包。

    返回字段：``mode``、``path``、``metadata``、``note``。
    """
    arch = normalize_arch(arch)
    prefer = (prefer or "elf").strip().lower()
    if prefer in ("auto", "unified", ""):
        prefer = "elf"
    if prefer == "python":
        # 用户口径（2026-12-01）：Agent 只以二进制下发，源码形态对客户端不再开放。
        # 研发调试需要时用环境变量显式放开（官方镜像不设该变量）。
        if not source_mode_allowed():
            raise ValueError(
                "源码下发已停用：Agent 只以二进制（ELF 单文件）下发，"
                "目标机不落任何源码。请使用默认的二进制安装"
                "（dist/agents/linux-%s/aidbm-agent）" % arch)
        python_ok = (bool(python_ver) and python_ver != "none"
                     and _version_tuple(python_ver) >= (3, 6))
        if not python_ok:
            raise ValueError("目标机没有 python3（≥3.6），无法使用源码发布物")
    elf_path, elf_meta, elf_error = None, {}, ""
    try:
        elf_path, elf_meta = artifact(arch)
        if not glibc:
            # 没有 getconf glibc 版本：大概率是 musl（Alpine）或精简系统，
            # PyInstaller 单文件是 glibc 链接的，直接用会 "not found"。
            elf_error = "目标机未检测到 glibc（可能为 musl），二进制包不适用"
        else:
            have = _version_tuple(glibc)
            need = _version_tuple(elf_meta.get("glibc") or "")
            if have and need and have < need:
                elf_error = ("目标机 glibc %s 低于二进制包要求 %s"
                             % (glibc, elf_meta["glibc"]))
    except ValueError as exc:
        elf_error = str(exc)

    if prefer == "python":
        # 仅研发调试（AIDBM_AGENT_ALLOW_SOURCE=1）才会走到这里
        bundle = source_bundle()
        bundle["note"] = "源码包（仅研发调试；客户端不落源码）"
        bundle["unified"] = True
        bundle["elf_available"] = bool(elf_path and not elf_error)
        bundle["fallback_reason"] = "研发调试：AIDBM_AGENT_ALLOW_SOURCE=1"
        return bundle

    # 默认：二进制
    if elf_path and not elf_error:
        return {"mode": "elf", "path": elf_path, "metadata": elf_meta,
                "note": "二进制单文件 ELF（目标机零依赖、零源码落盘）",
                "unified": False, "elf_available": True,
                "fallback_reason": "二进制下发策略"}
    raise ValueError(
        "无法安装 Agent（%s 架构）：%s 处理方式：在同架构 Linux 构建机执行 "
        "scripts/build_agent.py 生成发布包后重启平台；官方镜像已内置 x86_64 包。"
        % (arch, elf_error or "平台无该架构发布包。"))


def _version_tuple(text: str):
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:3]) if nums else ()


# --------------------------------------------------------------------------- #
# 自更新清单（Agent 端定期比对，装一次即可长期跟随平台版本）
# --------------------------------------------------------------------------- #
def agent_manifest(arch: str = "", os_name: str = "") -> dict:
    """返回 Agent 自更新清单（平台侧）。

    Agent 端 ``agent/selfupdate.py`` 定期拉取本清单：版本或 sha256 与本地
    记录不一致即下载新二进制、校验、原子替换并重启服务——用户**只装一次**，
    平台后续升级的 Agent 能力自动到位。

    **不再依赖 agent/ 源码目录**：清单直接来自
    ``dist/agents/<os>-<arch>/`` 的预置二进制（linux=/aidbm-agent、
    windows=/aidbm-agent.exe）；缺包时抛 ValueError（由 API 转成结构化提示，
    不产生 500）。
    """
    os_name = (os_name or "linux").strip().lower()
    arch = normalize_arch(arch or platform.machine().lower())
    _, meta = artifact(arch, os_name)
    return {
        "available": True,
        "version": meta["version"],
        "sha256": meta["sha256"],
        "size": meta["size"],
        "format": meta.get("format", "ELF-onefile"),
        "mode": (("bundle" if "bundle" in meta.get("format", "") else "exe")
                 if os_name == "windows" else "elf"),
        "os": os_name,
        "arch": arch,
        "glibc": meta.get("glibc", ""),
        "platform_version": getattr(config, "PLATFORM_VERSION", ""),
        "updated_at": db.now_iso(),
        "download_path": "/api/v1/agents/download",
        "manifest_path": "/api/v1/agents/manifest",
    }


# --------------------------------------------------------------------------- #
# Windows 目标机（SSH=Windows OpenSSH；托管=计划任务 SYSTEM，与 ps1 安装器一致）
# --------------------------------------------------------------------------- #
_WIN_ARCH_MAP = {"AMD64": "x86_64", "ARM64": "aarch64"}
_WIN_INSTALL_DIR = "C:/ProgramData/aidbm-agent"


def _ps_run(client, script, timeout=90):
    """PowerShell -EncodedCommand 执行（UTF-16LE base64，免疫 cmd/PS 引号与编码地狱）。"""
    from core.win_protect import encode_ps
    cmd = "powershell -NoProfile -NonInteractive -EncodedCommand " + encode_ps(script)
    return _command(client, cmd, timeout=timeout)


def _facts_windows_command():
    return (
        "$o = [ordered]@{ arch = $env:PROCESSOR_ARCHITECTURE;"
        " machine = $env:COMPUTERNAME;"
        " osver = [Environment]::OSVersion.VersionString;"
        " admin = ([Security.Principal.WindowsPrincipal]"
        "[Security.Principal.WindowsIdentity]::GetCurrent())"
        ".IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator);"
        " freeC = [long](Get-PSDrive -Name C).Free };"
        "$json = $o | ConvertTo-Json -Compress;"
        "[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))"
    )


def _windows_facts(client):
    raw = _ps_run(client, _facts_windows_command(), timeout=60).strip()
    b64 = raw.splitlines()[-1].strip() if raw else ""
    return json.loads(base64.b64decode(b64).decode("utf-8"))


def _detect_target_os(client):
    """目标机平台识别：先 Linux 事实；非 Linux 再探测 Windows PowerShell。"""
    linux = {}
    try:
        linux = _parse_facts(_command(client, _facts_command(), timeout=90))
    except Exception:  # noqa: BLE001
        linux = {}
    if linux.get("OS") == "Linux":
        return "linux", linux
    try:
        win = _windows_facts(client)
    except Exception:  # noqa: BLE001
        win = {}
    if isinstance(win, dict) and win.get("arch") in _WIN_ARCH_MAP:
        return "windows", win
    return "unknown", {"linux": linux, "windows": win}


def _probe_windows_port(client, port):
    """目标机本地端口自查（区分服务没起来 vs 网络/防火墙拦截）。"""
    script = ('$c = New-Object Net.Sockets.TcpClient;'
              'try { $c.Connect("127.0.0.1", %d);'
              'if ($c.Connected) { "LISTEN" } else { "NOLISTEN" } }'
              'catch { "NOLISTEN" }; $c.Close()' % int(port))
    try:
        return "LISTEN" in _ps_run(client, script, timeout=30)
    except Exception:  # noqa: BLE001
        return None


def _collect_windows_diagnostics(client, port):
    """Windows 安装失败现场采集：计划任务状态 / Agent 日志尾 / 端口自查。"""
    parts = []
    scripts = (
        ("schtasks", 'schtasks /Query /TN "AIDBM Agent" /V /FO LIST 2>&1 | '
                     'Select-Object -First 40'),
        ("agent.out.log",
         'if (Test-Path "C:\\ProgramData\\aidbm-agent\\agent.out.log") '
         '{ Get-Content "C:\\ProgramData\\aidbm-agent\\agent.out.log" -Tail 40 } '
         'else { "log-missing" }'),
    )
    for label, script in scripts:
        try:
            out = _ps_run(client, script, timeout=30)
            parts.append("$ %s\n%s" % (label, out))
        except Exception as exc:  # noqa: BLE001
            parts.append("$ %s\n(执行失败: %s)" % (label, str(exc)[:120]))
    parts.append("$ port\n%s" % (_probe_windows_port(client, port) or "unknown"))
    return "\n\n".join(parts)[-8000:]


def _probe_message_windows(probe, port):
    error = probe.get("error") or ""
    if "不匹配" in error:
        return "Agent 已监听但身份校验未通过：%s" % error
    if probe.get("local_listen") is True:
        return ("目标机上 %d 端口已监听，但平台侧连不上：多为 Windows 防火墙/网络策略"
                "拦截（平台→目标机方向）%s" % (port, error))
    if probe.get("local_listen") is False:
        return ("目标机上 %d 端口未监听：计划任务可能没跑起来。"
                "查看目标机日志 C:\\ProgramData\\aidbm-agent\\agent.out.log 与计划任务 "
                '"AIDBM Agent"（schtasks /Query /TN "AIDBM Agent" /V /FO LIST）' % port)
    return "探活失败：%s" % (error or "未知原因")


def _deploy_windows(client, hostname, port, phase, platform_url, facts):
    """Windows 目标机部署：SFTP 推发布物 + ps1 安装器（计划任务托管）。"""
    arch = _WIN_ARCH_MAP.get((facts.get("arch") or "").upper())
    if not arch:
        raise ValueError("无法识别 Windows 目标机架构（PROCESSOR_ARCHITECTURE=%s）"
                         % (facts.get("arch") or ""))
    if not facts.get("admin"):
        raise ValueError("Windows 目标机需要管理员权限的 SSH 账号"
                         "（注册计划任务/放行防火墙都需要）："
                         "请确认纳管账号属于 Administrators 组")
    path, meta = artifact(arch, "windows")
    is_bundle = "bundle" in (meta.get("format") or "")
    result = {"ok": True, "phase": phase, "os": "windows", "package": meta,
              "mode": "bundle" if is_bundle else "exe",
              "mode_note": ("便携包：embeddable Python + 编译字节码（目标机零安装、零源码落盘）"
                            if is_bundle else "PyInstaller 单文件 exe（目标机零 Python、零源码）"),
              "platform_url": platform_url, "target": facts,
              "install": {"ok": False}, "probe": {"ok": False}}
    if phase == "precheck":
        result["hint"] = ("预检通过：Windows %s（%s，管理员=%s），将安装%s到 "
                          "C:\\ProgramData\\aidbm-agent 并以计划任务（SYSTEM）开机自启"
                          % (facts.get("osver"), facts.get("machine"), facts.get("admin"),
                             ("便携包" if is_bundle else "exe 单文件")))
        return result
    name = "agent-deploy:win-" + hashlib.sha256(
        ((facts.get("machine") or hostname) + "|" + arch).encode("utf-8")).hexdigest()[:32]
    owner = uuid.uuid4().hex
    if not lease.acquire(name=name, owner=owner, ttl=900)["acquired"]:
        raise ValueError("该主机已有部署正在执行，请等待完成")
    try:
        staging = _WIN_INSTALL_DIR + "/staging"
        _ps_run(client, "New-Item -ItemType Directory -Force -Path "
                        "'C:\\ProgramData\\aidbm-agent\\staging' | Out-Null", timeout=30)
        pkg_remote = staging + "/" + meta["sha256"] + ".pkg"
        ps1_remote = staging + "/install_agent_windows.ps1"
        installer = windows_installer()
        sftp = client.open_sftp()
        try:
            sftp.put(str(path), pkg_remote)
            if installer:
                sftp.put(str(installer), ps1_remote)
        finally:
            sftp.close()
        result["stage"] = {"ok": True, "sha256": meta["sha256"]}
        if phase == "stage":
            return result
        if not lease.renew(name=name, owner=owner, ttl=900)["ok"]:
            raise ValueError("部署锁已过期，请重试部署")
        return _install_windows(client, hostname, port, pkg_remote, ps1_remote,
                                meta, facts, result, platform_url)
    finally:
        lease.release(name=name, owner=owner)


def _decode_ps_output(raw: bytes) -> str:
    """PowerShell 输出解码：脚本运行期输出为 UTF-8（ps1 已设 Console UTF8），
    解析期错误发生在编码设置之前，仍随 GBK 控制台——utf-8 出现替换符时回退 GBK。"""
    try:
        text = raw.decode("utf-8")
        if text.count("\ufffd") > len(text) * 0.05:      # 替换符过多 → 实际是 GBK
            raise UnicodeDecodeError("utf-8", raw, 0, 1, "mojibake")
        return text
    except UnicodeDecodeError:
        try:
            return raw.decode("gbk", "replace")
        except Exception:  # noqa: BLE001
            return raw.decode("utf-8", "replace")


def _install_windows(client, hostname, port, pkg_remote, ps1_remote, meta,
                     facts, result, platform_url=""):
    """Windows 安装执行：注册/复用 Agent 记录 → 跑安装脚本 → 平台侧探活。"""
    previous = db.query_one("SELECT * FROM agent_hosts WHERE hostname=? ORDER BY id LIMIT 1",
                            (hostname,))
    created = previous is None
    agent_id = None
    try:
        if previous:
            agent_id = int(previous["id"])
            token = agent_hosts.get_token(previous)
        else:
            agent_id = agent_hosts.create_host({"hostname": hostname, "port": port,
                                                "transport": "auto", "enabled": 0})
            token = agent_hosts.get_token(agent_hosts.get_by_id(agent_id))
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token):
            raise ValueError("已有注册令牌格式无效")
        ps1_win = (ps1_remote or _WIN_INSTALL_DIR + "/staging/"
                   "install_agent_windows.ps1").replace("/", "\\")
        args = ('-PackagePath "%s" -ExpectedSha "%s" -Token "%s" -Port %d'
                % (pkg_remote.replace("/", "\\"), meta["sha256"], token, int(port)))
        if platform_url:
            args += ' -PlatformUrl "%s"' % platform_url.rstrip("/")
        cmd = 'powershell -NoProfile -ExecutionPolicy Bypass -File "%s" %s' % (ps1_win, args)
        _, stdout, stderr = client.exec_command(cmd, timeout=420)
        out = _decode_ps_output(stdout.read())
        err = _decode_ps_output(stderr.read())
        rc = stdout.channel.recv_exit_status()
        result["install"]["output_tail"] = (out or err)[-2000:]
        if rc != 0:
            raise ValueError("Windows 安装脚本执行失败（rc=%d）：%s"
                             % (rc, (err or out or "无输出")[-400:]))
        # 平台侧探活（与 Linux 通道同语义：版本/形态自报校验）
        probe = None
        from core.agent_client import AgentTransport
        for attempt in range(15):
            transport = AgentTransport(hostname, port, token, timeout=5)
            try:
                caps = transport.capabilities(refresh=True)
                if (caps.get("version") != meta["version"] or
                        caps.get("distribution") not in
                        ("single-executable", "source", "bytecode-bundle")):
                    raise ValueError(
                        "Agent 版本/运行形态不匹配（期望 %s，实际 %s/%s）" % (
                            meta["version"], caps.get("version"), caps.get("distribution")))
                probe = {"ok": True, "caps": caps}
                if not caps.get("enc"):
                    probe["warning"] = ("目标机缺 cryptography：Agent 通道降级为 "
                                        "HMAC-SHA256 认证（可用，但传输体不加密）。")
                break
            except Exception as exc:  # noqa: BLE001
                probe = {"ok": False, "error": str(exc)[:150],
                         "local_listen": _probe_windows_port(client, port)}
                if attempt == 14:
                    break
                time.sleep(1)
            finally:
                transport._reset()
        result["probe"] = probe
        if not probe or not probe.get("ok"):
            diagnostics = _collect_windows_diagnostics(client, port)
            result["install"]["diagnostics"] = diagnostics
            raise AgentProbeError(_probe_message_windows(probe or {}, port), probe or {})
        agent_hosts.update_host(agent_id, {"port": port, "enabled": 1})
        agent_hosts.probe(agent_id)
        try:
            # 部署成功清理暂存（保留现场不需要时）
            _ps_run(client, "Remove-Item -Force -ErrorAction SilentlyContinue '%s'"
                            % pkg_remote.replace("/", "\\"), timeout=30)
        except Exception:  # noqa: BLE001
            pass
        result.update(ok=True, agent_id=agent_id, probe=probe,
                      warning=probe.get("warning", ""),
                      install={"ok": True, "version": meta["version"],
                               "format": meta.get("format", ""),
                               "mode": "bundle" if "bundle" in meta.get("format", "") else "exe",
                               "path": "C:\\ProgramData\\aidbm-agent",
                               "sha256": meta["sha256"]})
        return result
    except Exception as exc:  # noqa: BLE001
        # Windows：保留安装现场（安装目录与计划任务不动），日志在 agent.out.log
        result["diagnostics_path"] = "C:\\ProgramData\\aidbm-agent\\agent.out.log"
        if result.get("install", {}).get("output_tail"):
            result["install"]["diagnostics"] = result["install"].get("diagnostics", "")
        if agent_id:
            if created:
                try:
                    agent_hosts.delete_host(agent_id)
                except Exception:  # noqa: BLE001
                    pass
            else:
                try:
                    agent_hosts.update_host(agent_id, {"port": previous["port"],
                                                       "enabled": previous["enabled"]})
                except Exception:  # noqa: BLE001
                    pass
        result.update(ok=False, agent_id=agent_id, error=str(exc)[:300],
                      retained=True,
                      rolled_back="安装失败：已保留 Windows 安装现场（安装目录与计划任务保留），"
                                  "便于在目标机排查 agent.out.log",
                      hint=("Windows 排障：查看 C:\\ProgramData\\aidbm-agent\\agent.out.log；"
                            "常见原因：SSH 账号非管理员、计划任务被组策略限制、"
                            "杀毒软件拦截未签名程序、8466 端口被占用。"))
        return result


# --------------------------------------------------------------------------- #
# 远端命令
# --------------------------------------------------------------------------- #
def _command(client, command, timeout=60):
    _, stdout, stderr = client.exec_command(command, timeout=timeout)
    output = stdout.read().decode("utf-8", "replace").strip()
    error = stderr.read().decode("utf-8", "replace").strip()
    if stdout.channel.recv_exit_status() != 0:
        raise ValueError(error[-500:] or output[-500:] or "远端操作失败")
    return output


def _facts_command():
    """一次往返取全目标机事实（避免多次握手抖动）。"""
    return r"""echo "UID=$(id -u)"
echo "OS=$(uname -s)"
echo "ARCH=$(uname -m)"
echo "KERNEL=$(uname -r)"
echo "GLIBC=$(getconf GNU_LIBC_VERSION 2>/dev/null | awk '{print $2}')"
echo "PY=$(python3 -c 'import sys;print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo none)"
echo "SYSTEMD=$(test -d /run/systemd/system && echo yes || echo no)"
echo "SYSTEMCTL=$(command -v systemctl >/dev/null 2>&1 && echo yes || echo no)"
echo "FIREWALLD=$(command -v firewall-cmd >/dev/null 2>&1 && echo yes || echo no)"
echo "UFW=$(command -v ufw >/dev/null 2>&1 && echo yes || echo no)"
echo "IPTABLES=$(command -v iptables >/dev/null 2>&1 && echo yes || echo no)"
echo "RESTORECON=$(command -v restorecon >/dev/null 2>&1 && echo yes || echo no)"
echo "SELINUX=$(getenforce 2>/dev/null || echo none)"
echo "MACHINEID=$(cat /etc/machine-id 2>/dev/null)"
"""


def _parse_facts(output: str) -> dict:
    facts = {}
    for line in (output or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            facts[k.strip()] = v.strip()
    return facts


def precheck(client, prefer="elf", facts=None):
    """Linux 目标机安装预检（facts 可传入已采集的目标机事实，避免二次往返）。"""
    if facts is None:
        raw = _command(client, _facts_command(), timeout=90)
        facts = _parse_facts(raw)
    if facts.get("UID") != "0":
        raise ValueError("单文件安装需要 root SSH 账号（当前 uid=%s）" % facts.get("UID"))
    if facts.get("OS") != "Linux":
        raise ValueError("Linux 一键安装仅支持 Linux 目标机（当前 %s）" % facts.get("OS"))
    if facts.get("SYSTEMD") != "yes" or facts.get("SYSTEMCTL") != "yes":
        raise ValueError("目标机没有运行中的 systemd，无法托管 Agent 服务；"
                         "请改用 SSH 通道备份（无需 Agent）")
    package = resolve_package(facts.get("ARCH"), facts.get("GLIBC"), facts.get("PY"),
                               prefer=prefer)
    space = _command(client, "df -Pk /opt | tail -1")
    need = max(int(package["metadata"]["size"]) * 3, 8 * 1024 * 1024)
    if int(space.split()[3]) * 1024 < need:
        raise ValueError("目标 /opt 分区空间不足（暂存+回滚需要约 %d MB）" % (need // (1024 * 1024)))
    identity = (facts.get("MACHINEID") or "").strip()
    if not re.fullmatch(r"[a-fA-F0-9]{32}", identity):
        raise ValueError("目标 systemd 主机身份无效（/etc/machine-id 缺失或格式不对）")
    facts["machine_id"] = identity.lower()
    facts["mode"] = package["mode"]
    facts["package"] = package["metadata"]
    return package, facts


def obsolete_files(mode: str = "elf"):
    """安装成功后应清理的旧文件清单。

    - ``python``（研发调试）：backup_agent.py / plugins.py 等就是**当前运行文件**，
      只能清旧版遗留（agent_loader.py / agent_payload.enc）；
    - ``elf``（正式下发）：**所有**源码安装遗留的 .py 与自更新状态都要清掉——
      客户端不该有任何源码。现场 12-01 实测：从源码模式升级到二进制后，
      ``/opt/aidbm-agent`` 仍留着 plugins.py / selfupdate.py / iso9660.py。
    """
    if mode == "python":
        return tuple(f for f in LEGACY_FILES if f not in AGENT_SOURCE_FILES)
    return tuple(dict.fromkeys(tuple(LEGACY_FILES) + tuple(AGENT_SOURCE_FILES)
                               + (os.path.basename(STATE_FILE),)))


def unit_text(port, mode="elf"):
    env_lines = ""
    if mode == "python":
        # PYTHONDONTWRITEBYTECODE：避免在 /opt/aidbm-agent 留 __pycache__（安装目录洁净校验）
        env_lines = ("Environment=PYTHONUNBUFFERED=1\n"
                     "Environment=PYTHONIOENCODING=utf-8\n"
                     "Environment=PYTHONDONTWRITEBYTECODE=1\n")
    # 注意：不写 StartLimitIntervalSec/StartLimitBurst —— CentOS7 的 systemd 219
    # 在 [Unit] 段不认识这两项，会在 journalctl 里刷 "Unknown lvalue" 噪音，
    # 干扰现场排障。Restart=on-failure + RestartSec 已足够。
    return (
        "[Unit]\nDescription=AIDBM Backup Agent\nAfter=network.target\n\n"
        "[Service]\nType=simple\nEnvironmentFile=" + ENVIRONMENT + "\n"
        + env_lines +
        f"ExecStart={BINARY} --port {int(port)}\n"
        "Restart=on-failure\nRestartSec=3\nKillMode=control-group\n"
        "TimeoutStopSec=30\nUMask=0077\nLimitNOFILE=65536\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )


LAUNCHER = (
    "#!/bin/sh\n"
    "# AIDBM Agent launcher（Python 源码模式：使用目标机自带 python3）\n"
    'PY="${AIDBM_PYTHON:-python3}"\n'
    'exec "$PY" -u /opt/aidbm-agent/backup_agent.py "$@"\n'
)


def _write(client, path, text, mode):
    sftp = client.open_sftp()
    try:
        with sftp.open(path, "w") as fp:
            fp.write(text)
        sftp.chmod(path, mode)
    finally:
        sftp.close()


def _open_firewall(client, port, facts):
    """放行 Agent 端口（firewalld / ufw / iptables 依次尝试，best-effort）。

    现场最常见失败原因就是目标机防火墙挡了 8466，平台侧探活表现为 timed out，
    被误判成「服务没起来」。这里主动放行并把结果如实回报。
    """
    result = {"ok": False, "port": int(port), "actions": [], "warnings": []}
    try:
        if facts.get("FIREWALLD") == "yes":
            active = _command(client, "systemctl is-active firewalld 2>/dev/null || true")
            if active == "active":
                _command(client, f"firewall-cmd --permanent --add-port={int(port)}/tcp", timeout=40)
                _command(client, "firewall-cmd --reload", timeout=40)
                result["actions"].append("firewalld 已放行 %d/tcp 并重载" % int(port))
                result["ok"] = True
                return result
        if facts.get("UFW") == "yes":
            status = _command(client, "ufw status 2>/dev/null | head -1 || true")
            if "active" in status:
                _command(client, f"ufw allow {int(port)}/tcp", timeout=40)
                result["actions"].append("ufw 已放行 %d/tcp" % int(port))
                result["ok"] = True
                return result
        if facts.get("IPTABLES") == "yes":
            # 只有真的在拦才插规则：INPUT 默认 ACCEPT 且无 DROP/REJECT 规则时无需动
            policy = _command(client, "iptables -S INPUT 2>/dev/null | head -1 || true")
            drops = _command(client, "iptables -S INPUT 2>/dev/null | grep -cE -- '-j (DROP|REJECT)' || true")
            if "ACCEPT" in policy and (drops or "0").strip() in ("0", ""):
                result["actions"].append("未检测到生效中的防火墙（INPUT 默认放行），无需放行端口")
                result["ok"] = True
                return result
            check = _command(
                client,
                "iptables -C INPUT -p tcp --dport %d -j ACCEPT 2>/dev/null && echo present || echo absent"
                % int(port))
            if check != "present":
                _command(client, "iptables -I INPUT -p tcp --dport %d -j ACCEPT" % int(port),
                         timeout=40)
                result["actions"].append("iptables 已插入放行规则 %d/tcp（重启后失效，"
                                         "建议改用 firewalld/ufw 持久化）" % int(port))
                result["ok"] = True
                return result
            result["actions"].append("iptables 已有 %d/tcp 放行规则" % int(port))
            result["ok"] = True
            return result
        result["actions"].append("未检测到 firewalld / ufw / iptables，跳过防火墙配置")
        result["ok"] = True
    except Exception as exc:  # noqa: BLE001
        result["warnings"].append("防火墙配置失败（不阻断安装）：%s" % str(exc)[:200])
    return result


def _local_listen(client, port):
    """目标机本地端口自查：区分「服务没起来」与「平台到目标机不通」。"""
    cmd = (
        "if command -v python3 >/dev/null 2>&1; then "
        "python3 -c \"import socket;s=socket.socket();s.settimeout(1);"
        "print('LISTEN' if s.connect_ex(('127.0.0.1',%d))==0 else 'NOLISTEN')\"; "
        "else timeout 1 bash -c 'cat < /dev/null > /dev/tcp/127.0.0.1/%d' "
        "&& echo LISTEN || echo NOLISTEN; fi" % (int(port), int(port)))
    try:
        return "LISTEN" in _command(client, cmd, timeout=20)
    except Exception:  # noqa: BLE001
        return None


def deploy(client, hostname, port=8466, phase="install", platform_url="",
           prefer="elf"):
    if phase not in ("precheck", "stage", "install"):
        raise ValueError("phase 仅支持 precheck、stage、install")
    if not 1 <= port <= 65535:
        raise ValueError("Agent 端口需在 1..65535")
    # 平台识别：Linux（systemd 托管）与 Windows（计划任务托管）走各自通道
    target_os, facts = _detect_target_os(client)
    if target_os == "windows":
        return _deploy_windows(client, hostname, port, phase, platform_url, facts)
    if target_os == "unknown":
        raise ValueError(
            "无法识别目标机平台：Linux 事实采集（uname 等）与 Windows PowerShell 探测均失败；"
            "请确认纳管账号可登录且 SSH 通道正常")
    package, facts = precheck(client, prefer=prefer, facts=facts)
    metadata = package["metadata"]
    result = {"ok": True, "phase": phase, "package": metadata,
              "mode": package["mode"], "mode_note": package.get("note", ""),
              "platform_url": platform_url,
              "target": facts, "install": {"ok": False}, "probe": {"ok": False}}
    if phase == "precheck":
        result["hint"] = ("预检通过：目标 %s，glibc %s，python %s，将使用%s"
                          % (facts.get("ARCH"), facts.get("GLIBC") or "-",
                             facts.get("PY"), package.get("note") or package["mode"]))
        return result
    name = "agent-deploy:" + facts["machine_id"]
    owner = uuid.uuid4().hex
    if not lease.acquire(name=name, owner=owner, ttl=600)["acquired"]:
        raise ValueError("该主机已有部署正在执行，请等待完成")
    try:
        stage = "/var/lib/aidbm-agent/staging/" + metadata["sha256"]
        _command(client, "install -d -m 700 /var/lib/aidbm-agent/staging")
        # 暂存文件按内容寻址。仅复用摘要正确的完整包。
        existing_digest = _command(client,
            f"if test -f {stage}; then sha256sum {stage}; else echo missing; fi").split()[0]
        if existing_digest != metadata["sha256"]:
            sftp = client.open_sftp()
            temporary = stage + "." + owner
            try:
                sftp.put(str(package["path"]), temporary)
                sftp.chmod(temporary, 0o600)
                _command(client, "test \"$(sha256sum " + temporary + " | cut -d' ' -f1)\" = "
                         + shlex.quote(metadata["sha256"]) + " && mv -f " + temporary + " " + stage)
            finally:
                sftp.close()
        result["stage"] = {"ok": True, "sha256": metadata["sha256"]}
        if phase == "stage":
            return result
        if not lease.renew(name=name, owner=owner, ttl=600)["ok"]:
            raise ValueError("部署锁已过期，请重试部署")
        return _install(client, hostname, port, stage, package, facts, result, owner,
                        platform_url=platform_url)
    finally:
        lease.release(name=name, owner=owner)


def _install(client, hostname, port, stage, package, facts, result, owner,
            platform_url=""):
    metadata = package["metadata"]
    mode = package["mode"]
    # 不能经 enabled-only 查询，否则失败后重装会产生重复注册。
    previous = db.query_one("SELECT * FROM agent_hosts WHERE hostname=? ORDER BY id LIMIT 1",
                            (hostname,))
    created = previous is None
    agent_id = None
    rollback = "/var/lib/aidbm-agent/rollback/" + owner
    paths = {"binary": BINARY, "unit": UNIT, "environment": ENVIRONMENT}
    if mode == "python":
        for name in AGENT_SOURCE_FILES:
            paths["src_" + name] = "/opt/aidbm-agent/" + name
        paths["state"] = STATE_FILE
    snapshots = {}
    for key, path in paths.items():
        snapshots[key] = _command(client, f"if test -f {path}; then echo yes; else echo no; fi") == "yes"
    enabled_before = _command(client, "systemctl is-enabled aidbm-agent 2>/dev/null || true") == "enabled"
    active_before = _command(client, "systemctl is-active aidbm-agent 2>/dev/null || true") == "active"
    _command(client, f"install -d -m 700 {rollback}")
    for key, path in paths.items():
        if snapshots[key]:
            _command(client, f"cp -p {path} {rollback}/{key}")
    try:
        if previous:
            agent_id = int(previous["id"])
            token = agent_hosts.get_token(previous)
        else:
            agent_id = agent_hosts.create_host({"hostname": hostname, "port": port,
                                                "transport": "auto", "enabled": 0})
            token = agent_hosts.get_token(agent_hosts.get_by_id(agent_id))
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token):
            raise ValueError("已有注册令牌格式无效")
        _command(client, "install -d -m 750 /opt/aidbm-agent; install -d -m 700 /etc/aidbm-agent")
        env_content = "AIDBM_AGENT_TOKEN=" + token + "\n"
        if platform_url and mode == "python":
            # 平台地址写入 env：Agent 端自更新线程据此拉取新版本（装一次即可长期跟随）
            env_content += "AIDBM_PLATFORM_URL=" + platform_url.rstrip("/") + "\n"
            env_content += "AIDBM_AGENT_SELFUPDATE=1\n"
        else:
            # ELF 兜底包是构建时快照，没有源码可替换，关闭自更新（如实不假装）
            env_content += "AIDBM_AGENT_SELFUPDATE=0\n"
        _write(client, ENVIRONMENT + ".new", env_content, 0o600)
        _write(client, UNIT + ".new", unit_text(port, mode), 0o600)
        if mode == "python":
            _deploy_python_files(client, stage, rollback)   # 源码 + 启动器 BINARY.new
            install_step = f"chmod 700 {BINARY}.new && "
        else:
            install_step = f"cp {stage} {BINARY}.new && chmod 700 {BINARY}.new && "
        _command(client, install_step +
                 f"mv -f {BINARY}.new {BINARY} && mv -f {ENVIRONMENT}.new {ENVIRONMENT} && "
                 f"mv -f {UNIT}.new {UNIT} && systemctl daemon-reload && "
                 "systemctl restart aidbm-agent && systemctl is-active --quiet aidbm-agent")
        if facts.get("RESTORECON") == "yes":
            try:
                _command(client, "restorecon -R /opt/aidbm-agent 2>/dev/null || true")
            except Exception:  # noqa: BLE001
                pass
        result["firewall"] = _open_firewall(client, port, facts)
        probe = None
        from core.agent_client import AgentTransport
        for attempt in range(15):
            transport = AgentTransport(hostname, port, token, timeout=5)
            try:
                caps = transport.capabilities(refresh=True)
                if (caps.get("version") != metadata["version"] or
                        caps.get("distribution") not in ("single-executable", "source")):
                    raise ValueError(
                        "Agent 版本/运行形态不匹配（期望 %s%s，实际 %s/%s）" % (
                            metadata["version"],
                            "single-executable" if mode == "elf" else "source",
                            caps.get("version"), caps.get("distribution")))
                probe = {"ok": True, "caps": caps}
                if not caps.get("enc") and mode == "python":
                    # 目标机 python3 缺 cryptography：降级为 HMAC-SHA256 认证 + 完整性
                    # （平台侧 AgentTransport 已按 enc=false 走签名模式，功能不受影响，
                    # 只是传输不加密）。如实告知，不假装加密可用。
                    probe["warning"] = (
                        "目标机 python3 缺少 cryptography 模块：Agent 通道降级为 "
                        "HMAC-SHA256 认证（可用，但传输体不加密）。"
                        "如需加密传输，在目标机安装 python3-cryptography 后重新安装。")
                break
            except Exception as exc:
                local = _local_listen(client, port)
                probe = {"ok": False, "error": str(exc)[:150], "local_listen": local}
                if attempt == 14:
                    break
                time.sleep(1)
            finally:
                transport._reset()
        result["probe"] = probe
        if not probe["ok"]:
            raise AgentProbeError(_probe_message(probe, port), probe)
        _command(client, "systemctl enable aidbm-agent")
        agent_hosts.update_host(agent_id, {"port": port, "enabled": 1})
        agent_hosts.probe(agent_id)
        if mode == "python":
            # 记录已安装的源码包摘要/版本：Agent 端自更新线程据此判断是否需要更新
            state = json.dumps({"sha256": metadata["sha256"],
                                "version": metadata.get("version", ""),
                                "installed_at": db.now_iso(),
                                "platform_url": platform_url or ""},
                               ensure_ascii=False)
            _write(client, STATE_FILE, state + "\n", 0o600)
        # 版本切换已提交，清理故障单独报告，避免删除旧文件后再回滚到旧启动器。
        warnings = []
        obsolete = obsolete_files(mode)
        for filename in obsolete:
            try:
                _command(client, "rm -f -- /opt/aidbm-agent/" + filename)
            except Exception as exc:
                warnings.append(str(exc))
        if mode != "python":
            try:
                # 源码模式运行过的字节码缓存目录也一并清掉
                _command(client, "rm -rf -- /opt/aidbm-agent/__pycache__")
            except Exception as exc:
                warnings.append(str(exc))
        try:
            _command(client, "rm -f -- " + stage)
            _command(client, "rm -f -- " + " ".join(f"{rollback}/{key}" for key in paths))
            _command(client, "rmdir -- " + rollback)
        except Exception as exc:
            warnings.append(str(exc))
        try:
            contents = _command(client, "find /opt/aidbm-agent -mindepth 1 -maxdepth 1 -printf '%f\\n'").splitlines()
            expected = ["aidbm-agent"]
            if mode == "python":
                expected += list(AGENT_SOURCE_FILES) + [os.path.basename(STATE_FILE)]
            # __pycache__ 是历史运行痕迹（本版本已用 PYTHONDONTWRITEBYTECODE 规避）
            extra = [c for c in contents if c not in expected and c != "__pycache__"]
            if extra:
                warnings.append("安装目录仍有额外文件，请核对旧安装遗留内容：%s" % ", ".join(extra))
        except Exception as exc:
            warnings.append(str(exc))
        result["cleanup"] = {"ok": not warnings, "warnings": warnings}
        result.update(agent_id=agent_id, probe=probe, ok=True,
                      warning=probe.get("warning", ""),
                      install={"ok": True, "version": metadata["version"],
                               "format": metadata.get("format", "single-executable"),
                               "mode": mode, "path": BINARY,
                               "sha256": metadata["sha256"]})
        return result
    except Exception as exc:
        probe = result.get("probe") or {}
        diagnostics = _collect_diagnostics(client, port)
        result["install"]["diagnostics"] = diagnostics
        result["diagnostics_path"] = DIAG_LOG
        try:
            _write(client, DIAG_LOG, "AIDBM Agent 安装失败诊断 %s\n\n%s\n"
                   % (db.now_iso(), diagnostics), 0o600)
        except Exception:
            pass
        errors = []
        retain = (not snapshots["binary"])     # 全新安装：保留现场便于排障
        for key, path in paths.items():
            try:
                if retain and key != "unit":
                    continue
                if snapshots[key]:
                    _command(client, f"cp -p {rollback}/{key} {path}.rollback && "
                             f"mv -f {path}.rollback {path}")
                else:
                    _command(client, f"rm -f -- {path}")
            except Exception as rollback_exc:
                errors.append(str(rollback_exc))
        try:
            _command(client, "systemctl daemon-reload")
            if retain:
                _command(client, "systemctl stop aidbm-agent 2>/dev/null || true")
                _command(client, "systemctl disable aidbm-agent 2>/dev/null || true")
            elif snapshots["unit"]:
                _command(client, "systemctl " + ("enable" if enabled_before else "disable") + " aidbm-agent")
                _command(client, "systemctl " + ("restart" if active_before else "stop") + " aidbm-agent")
            else:
                _command(client, "systemctl stop aidbm-agent 2>/dev/null || true")
        except Exception as rollback_exc:
            errors.append(str(rollback_exc))
        if agent_id:
            if created:
                agent_hosts.delete_host(agent_id)
            else:
                agent_hosts.update_host(agent_id, {"port": previous["port"], "enabled": previous["enabled"]})
        result.update(ok=False, agent_id=agent_id, error=str(exc)[:300],
                      mode=mode, retained=retain,
                      rolled_back=("安装失败：已保留安装现场（服务单元与文件保留，仅停用），"
                                   "便于在目标机直接排查" if retain
                                   else "部署失败，已尝试恢复原二进制、服务与注册状态"),
                      rollback_errors=errors,
                      hint=_failure_hint(probe, result.get("firewall") or {}, retain))
        return result


class AgentProbeError(Exception):
    def __init__(self, message, probe):
        super().__init__(message)
        self.probe = probe


def _probe_message(probe, port):
    error = probe.get("error") or ""
    if "不匹配" in error:
        # 服务起来了、端口通，但回包身份/版本不对（常见：旧版本 Agent 还在跑）
        return "Agent 已监听但身份校验未通过：%s" % error
    if probe.get("local_listen") is True:
        return ("目标机上 %d 端口已监听，但平台侧连不上：多为防火墙/SELinux/网络策略"
                "拦截（平台→目标机方向）%s" % (port, probe.get("error") or ""))
    if probe.get("local_listen") is False:
        return ("目标机上 %d 端口未监听：Agent 服务没起来（看诊断里的 journalctl 日志）%s"
                % (port, probe.get("error") or ""))
    return "探活失败：%s" % (probe.get("error") or "未知原因")


def _collect_diagnostics(client, port):
    parts = []
    for cmd in ("systemctl status aidbm-agent --no-pager -l 2>&1 | tail -30",
                "journalctl -u aidbm-agent -n 60 --no-pager 2>&1 | tail -60",
                "ls -l /opt/aidbm-agent 2>&1",
                "ss -ltnp 2>/dev/null | grep -E ':%d\\b' || netstat -ltnp 2>/dev/null | grep -E ':%d\\b' || true"
                % (int(port), int(port)),
                "getenforce 2>/dev/null; systemctl is-active firewalld 2>/dev/null || true"):
        try:
            out = _command(client, cmd, timeout=20)
            if out:
                parts.append("$ " + cmd.split("|")[0].strip() + "\n" + out)
        except Exception as exc:  # noqa: BLE001
            parts.append("$ %s\n(执行失败: %s)" % (cmd.split("|")[0].strip(), str(exc)[:120]))
    return "\n\n".join(parts)[-8000:]


def _failure_hint(probe, firewall, retain):
    if probe.get("local_listen") is True:
        return ("服务已在目标机监听，但平台侧不可达：确认目标机防火墙放行该端口"
                "（已尝试自动放行：%s），以及平台到目标机的网络策略。"
                % ("；".join(firewall.get("actions") or []) or "无"))
    if probe.get("local_listen") is False:
        return ("Agent 服务启动后端口没起来：诊断里的 journalctl 会有真实原因。"
                "常见：目标机缺 libc 兼容库（改用 Python 源码模式已自动规避）、"
                "端口被占用、SELinux 拒绝执行。")
    return "查看返回的 diagnostics（journalctl / 端口 / SELinux）定位。"


def _deploy_python_files(client, stage, rollback):
    """解包源码到安装目录（先解到临时目录，再逐个 install 覆盖，原子性更好）。"""
    tmp = "/var/lib/aidbm-agent/unpack/" + os.path.basename(stage)
    _command(client, f"rm -rf {tmp} && mkdir -p {tmp} && tar -xzf {stage} -C {tmp}")
    for name in AGENT_SOURCE_FILES:
        _command(client, f"if test -f {tmp}/{name}; then install -m 600 {tmp}/{name} "
                         f"/opt/aidbm-agent/{name}; fi")
    _command(client, f"rm -rf {tmp}")
    # 启动器：systemd 的 ExecStart 始终指向 /opt/aidbm-agent/aidbm-agent
    _write(client, BINARY + ".new", LAUNCHER, 0o755)
