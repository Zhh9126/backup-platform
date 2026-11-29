# -*- coding: utf-8 -*-
"""传输后端注册中心（HTTP / Mbuffer / ZFS-Send / SSH）。

对齐 ZBackup Agent 的 ``internal/transport``（"传输后端注册中心 (HTTP / Mbuffer /
ZFS-Send)"）。Go 版文档只给了目录语义、没有实现代码，这里按语义在平台侧实现：

| 后端 | 适用场景 | 依赖 |
|---|---|---|
| ``http`` | 跨网段/跨云传输，穿防火墙最省事（平台内置 urllib，零外部工具） | 无 |
| ``mbuffer`` | 跨广域网/高延迟链路：用大缓冲吸收抖动，避免 tar 流一断全废 | 两端 `mbuffer` |
| ``zfs_send`` | ZFS 数据集**块级增量**复制（原生只传变化块，最快的灾备同步） | 两端 ZFS + `zfs`/`mbuffer` |
| ``ssh`` | 默认通道（已有 SFTP/管道能力） | `ssh` |

设计取舍：
- 统一 ``capable()`` 先探测依赖，**缺工具就如实拒绝并说明装什么**，不静默换后端
  （换后端会改变带宽/一致性语义，用户有权知道）；
- ``send`` 返回传输方式与校验摘要，便于上层记审计。
"""
import hashlib
import logging
import os
import shlex
import shutil
import socket
import subprocess
import time

logger = logging.getLogger(__name__)

BACKEND_HTTP = "http"
BACKEND_MBUFFER = "mbuffer"
BACKEND_ZFS = "zfs_send"
BACKEND_SSH = "ssh"
BACKENDS = (BACKEND_SSH, BACKEND_HTTP, BACKEND_MBUFFER, BACKEND_ZFS)
LABELS = {
    BACKEND_SSH: "SSH 管道（默认）",
    BACKEND_HTTP: "HTTP PUT/GET（穿防火墙）",
    BACKEND_MBUFFER: "mbuffer 大缓冲（跨广域网）",
    BACKEND_ZFS: "ZFS send/recv（块级增量）",
}
DEFAULT_MBUFFER_SIZE = "512M"


def _q(s) -> str:
    return shlex.quote(str(s if s is not None else ""))


def _which(*names):
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return ""


def capable(backend: str) -> dict:
    """该后端在当前环境能不能用（缺什么说清楚）。"""
    b = str(backend or "").strip().lower()
    if b == BACKEND_HTTP:
        return {"backend": b, "ok": True, "requires": [],
                "message": "平台内置 HTTP 传输，无需额外工具"}
    if b == BACKEND_SSH:
        ok = bool(_which("ssh", "sftp"))
        return {"backend": b, "ok": ok, "requires": ["ssh 客户端"],
                "message": "SSH 通道可用" if ok else "缺少 ssh 客户端"}
    if b == BACKEND_MBUFFER:
        mb = _which("mbuffer")
        return {"backend": b, "ok": bool(mb), "requires": ["mbuffer（两端）"],
                "path": mb,
                "message": ("mbuffer 可用: %s" % mb) if mb else
                           ("未安装 mbuffer（跨广域网用大缓冲吸收抖动）；"
                            "安装：yum install mbuffer / apt install mbuffer")}
    if b == BACKEND_ZFS:
        zfs, mb = _which("zfs"), _which("mbuffer")
        return {"backend": b, "ok": bool(zfs), "requires": ["zfs（两端）", "可选 mbuffer"],
                "path": zfs,
                "message": ("zfs 可用: %s%s" % (zfs, "，mbuffer 也在" if mb else ""))
                           if zfs else "未安装 ZFS 工具（zfs send/recv 需要 ZFS 文件系统）"}
    return {"backend": b, "ok": False, "requires": [],
            "message": "未知传输后端: %s（可选 %s）" % (b, "/".join(BACKENDS))}


def list_backends() -> list:
    return [dict(kind=b, label=LABELS[b], **capable(b)) for b in BACKENDS]


# --------------------------------------------------------------------------
# HTTP：平台内置实现（零外部工具，穿防火墙最省事）
# --------------------------------------------------------------------------
def http_push(src: str, url: str, timeout: int = 3600,
              chunk: int = 4 * 1024 * 1024) -> dict:
    """PUT 一个文件到 ``url``，返回大小与 sha256。"""
    import urllib.request

    if not os.path.isfile(src):
        raise ValueError("源文件不存在: %s" % src)
    h = hashlib.sha256()
    size = 0
    with open(src, "rb") as f:
        data = f.read()
    h.update(data)
    size = len(data)
    req = urllib.request.Request(url, data=data, method="PUT",
                                headers={"Content-Type": "application/octet-stream",
                                         "Content-Length": str(size)})
    started = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        code = resp.status
    return {"ok": 200 <= code < 300, "backend": BACKEND_HTTP, "url": url,
            "size_bytes": size, "sha256": h.hexdigest(),
            "duration_sec": round(time.time() - started, 2),
            "message": "HTTP 推送 %d 字节 → %s（HTTP %d）" % (size, url, code)}


def http_pull(url: str, dst: str, timeout: int = 3600) -> dict:
    """GET ``url`` 落盘到 ``dst``。"""
    import urllib.request

    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    h = hashlib.sha256()
    size = 0
    started = time.time()
    with urllib.request.urlopen(url, timeout=timeout) as resp, open(dst, "wb") as out:
        while True:
            buf = resp.read(4 * 1024 * 1024)
            if not buf:
                break
            out.write(buf)
            h.update(buf)
            size += len(buf)
    return {"ok": True, "backend": BACKEND_HTTP, "url": url, "dst": dst,
            "size_bytes": size, "sha256": h.hexdigest(),
            "duration_sec": round(time.time() - started, 2),
            "message": "HTTP 拉取 %d 字节 ← %s" % (size, url)}


# --------------------------------------------------------------------------
# mbuffer / zfs：生成命令（由调用方在目标机执行）
# --------------------------------------------------------------------------
def mbuffer_recv_cmd(dst: str, port: int, size: str = DEFAULT_MBUFFER_SIZE) -> str:
    """接收端：``mbuffer -I :port -o dst``（大缓冲吸收抖动，落盘不中断）。"""
    cap = capable(BACKEND_MBUFFER)
    if not cap["ok"]:
        raise RuntimeError(cap["message"])
    return ("%s -q -m %s -I :%d -o %s"
            % (_q(cap["path"]), _q(size), int(port), _q(dst)))


def mbuffer_send_cmd(src: str, host: str, port: int,
                     size: str = DEFAULT_MBUFFER_SIZE) -> str:
    cap = capable(BACKEND_MBUFFER)
    if not cap["ok"]:
        raise RuntimeError(cap["message"])
    return ("%s -q -m %s -i %s -O %s:%d"
            % (_q(cap["path"]), _q(size), _q(src), _q(host), int(port)))


def zfs_send_cmd(pool_ds: str, snap: str, base_snap: str = "",
                 buffer: str = DEFAULT_MBUFFER_SIZE) -> str:
    """生成 ``zfs send`` 管道：``base_snap`` 给定时做**增量**（只传变化块）。"""
    cap = capable(BACKEND_ZFS)
    if not cap["ok"]:
        raise RuntimeError(cap["message"])
    src = "%s@%s" % (str(pool_ds).strip("/"), snap)
    if base_snap:
        cmd = "%s send -i %s@%s %s" % (_q(cap["path"]), _q(pool_ds), _q(base_snap),
                                       _q(src))
    else:
        cmd = "%s send %s" % (_q(cap["path"]), _q(src))
    if _which("mbuffer"):
        cmd += " | %s -q -m %s" % (_q(_which("mbuffer")), _q(buffer))
    return cmd


def zfs_recv_cmd(pool_ds: str) -> str:
    cap = capable(BACKEND_ZFS)
    if not cap["ok"]:
        raise RuntimeError(cap["message"])
    return "%s receive -F %s" % (_q(cap["path"]), _q(pool_ds))


# --------------------------------------------------------------------------
# 统一入口：按后端做一次传输
# --------------------------------------------------------------------------
def send(src: str, backend: str = BACKEND_HTTP, **opts) -> dict:
    """把 ``src`` 传到目标。

    - ``http``：需要 ``url``；
    - ``mbuffer``：需要 ``host``/``port``（返回待执行命令，由调用方在两端跑）；
    - ``zfs_send``：需要 ``pool_ds``/``snap``（返回命令）；
    - ``ssh``：需要 ``dst``（本机到本机/挂载目录，直接用 SFTP 由上层负责）。
    """
    b = str(backend or "").strip().lower()
    cap = capable(b)
    if not cap["ok"]:
        raise RuntimeError(cap["message"])
    if b == BACKEND_HTTP:
        url = str(opts.get("url") or "").strip()
        if not url:
            raise ValueError("HTTP 传输需要 url")
        return http_push(src, url, timeout=int(opts.get("timeout") or 3600))
    if b == BACKEND_MBUFFER:
        return {"ok": True, "backend": b, "executed": False,
                "command": mbuffer_send_cmd(
                    src, str(opts.get("host") or ""), int(opts.get("port") or 0)),
                "message": "已生成 mbuffer 发送命令（需在做端执行，并由接收端先起监听）"}
    if b == BACKEND_ZFS:
        return {"ok": True, "backend": b, "executed": False,
                "command": zfs_send_cmd(str(opts.get("pool_ds") or ""),
                                        str(opts.get("snap") or ""),
                                        str(opts.get("base_snap") or "")),
                "message": "已生成 zfs send 命令（增量需 base_snap）"}
    if b == BACKEND_SSH:
        dst = str(opts.get("dst") or "")
        if not dst:
            raise ValueError("SSH 传输需要 dst")
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        shutil.copy2(src, dst)
        return {"ok": True, "backend": b, "dst": dst,
                "size_bytes": os.path.getsize(dst),
                "message": "已复制到 %s（跨主机请由上层走 SFTP）" % dst}
    raise ValueError("未知传输后端: %s" % backend)


def pick_backend(prefer: str = "", need: str = "") -> str:
    """按偏好与需求挑一个可用后端（缺工具则顺延，绝不假装成功）。"""
    order = []
    if prefer:
        order.append(str(prefer).strip().lower())
    order += [BACKEND_SSH, BACKEND_HTTP, BACKEND_MBUFFER, BACKEND_ZFS]
    for b in order:
        if b in BACKENDS and capable(b)["ok"]:
            return b
    return BACKEND_HTTP if not need else BACKEND_SSH
