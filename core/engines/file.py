# -*- coding: utf-8 -*-
"""
文件/目录备份引擎 — 支持本地与远程(SSH, 无Agent)两种源。

特性：
- 全量备份：tar.gz 打包源路径下全部文件
- 增量备份：对比源/目标文件列表（size + mtime，容差 5s），仅传输变化/新增文件
- 远程主机：通过 paramiko SSH 执行 find/tar，无需在被备份机器上安装任何 Agent
- 恢复：将 tar.gz 归档解包到指定目标目录

extra_options JSON 结构示例：
{
  "source_type": "local" | "remote",
  "source_paths": ["/data/app", "/etc/nginx"],
  "source_host": "root@192.168.1.100",   // source_type=remote 时必填，指向 ssh_hosts 中的 host_key
  "target_type": "local" | "remote",
  "target_host": "root@192.168.1.200",   // target_type=remote 时必填
  "target_path": "/backup/file_tasks",      // 本地目标目录或远程目标目录
  "exclude_patterns": ["*.tmp", "*.log", "__pycache__"],
  "follow_symlinks": false
}
"""

import io
import os
import json
import errno
import shlex
import socket
import fnmatch
import time
import tarfile
import tempfile
import threading
import subprocess
import shutil
import hashlib
import random
import logging
from typing import List, Dict, Tuple, Optional

import config
import core.db as db


def _safe_write_bytes(archive_path: str, data: bytes, logger=None, retries: int = 3) -> None:
    """安全写入字节：先删旧文件防 Windows 文件锁，重试 3 次应对偶发占用。
    Windows 上将路径归一化为正斜杠以避免反斜杠转义歧义。"""
    # 路径归一化：Windows 反斜杠 → 正斜杠（避免 \t \r 等被误解析为转义符）
    norm_path = archive_path.replace("\\", "/")
    parent = os.path.dirname(norm_path)
    if logger:
        logger.info("[safe_write] 写入路径: %r (norm=%r) 数据大小: %d bytes", archive_path, norm_path, len(data))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.exists(norm_path):
        try:
            os.unlink(norm_path)
            if logger: logger.info("[safe_write] 已删除旧文件")
        except Exception as e:
            if logger:
                logger.warning("[safe_write] 删除旧文件失败（忽略）: %s", e)
    last_err = None
    for attempt in range(retries):
        # 同时尝试正斜杠和反斜杠两种写法（应对 Windows 路径解析差异）
        for path_try in [norm_path, archive_path]:
            try:
                with open(path_try, "wb") as f:
                    f.write(data)
                if logger: logger.info("[safe_write] 写入成功 (path=%s)", path_try)
                return
            except (PermissionError, OSError) as e:
                last_err = e
                if logger:
                    logger.warning("[safe_write] 第 %d 次写入失败 path=%r err=%r", attempt + 1, path_try, e)
        if attempt < retries - 1:
            time.sleep(0.5)
    raise RuntimeError(f"写入归档失败(已重试{retries}次): {last_err}")


def _safe_write_via_temp(archive_path: str, data: bytes, logger=None) -> bool:
    """终极方案：写入临时文件后 os.replace 原子重命名（避开 Windows 句柄问题）。"""
    try:
        import tempfile
        # 在同一目录下创建临时文件
        norm_path = archive_path.replace("\\", "/")
        parent = os.path.dirname(norm_path) or "."
        # 使用 NamedTemporaryFile 写完后用 os.replace 原子改名
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            if os.path.exists(archive_path):
                os.unlink(archive_path)
            # 原子替换（Windows 友好）
            os.replace(tmp_path, archive_path)
            if logger: logger.info("[safe_write_via_temp] 写入成功 via temp")
            return True
        except Exception as e:
            try: os.unlink(tmp_path)
            except: pass
            if logger: logger.error("[safe_write_via_temp] failed: %r", e)
            return False
    except Exception as e:
        if logger: logger.error("[safe_write_via_temp] outer failed: %r", e)
        return False
from core.engines.base import (
    BackupEngine, BackupType, BackupStatus, BackupResult,
)

# mtime 容差秒数（避免文件系统精度差异导致误判）
MTIME_TOLERANCE = 5

# 全局 SSH 连接池（线程安全）
_ssh_pool: Dict[str, object] = {}
_ssh_lock = threading.Lock()
# 每个主机一把"建连锁"：同一台机器的 SSH 握手串行化（防 sshd MaxStartups 限流）
_host_connect_locks: Dict[str, threading.Lock] = {}
# SSH 握手超时（秒）：banner 阶段失败要快速失败重试，不能干等 60s
_SSH_CONNECT_TIMEOUT = 30
logger = logging.getLogger("core.engines.file")
# PEM 内容私钥落盘的临时文件（host_key → 路径），连接池复用期间保留
_tmp_key_files = {}


def _get_extra(task: dict) -> dict:
    """从 task['extra_options'] 解析 JSON 配置。"""
    raw = task.get("extra_options") or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return {}


def is_agent_ref(ref) -> bool:
    """主机引用是否为 Agent 通道（``agent:<agent_hosts.id>``）。"""
    return str(ref or "").strip().lower().startswith("agent:")


def channel_label(host_ref) -> str:
    """执行通道人话：Agent 通道 / SSH 通道 / 本地。

    记录消息里必须能看出这次备份走的是哪条通道——用户明明选了 Agent，
    消息只写「全量备份完成」，事后追查根本分不清是 SSH 还是 Agent（真机测出来）。
    """
    h = str(host_ref or "").strip()
    if not h or h.lower() in ("local", "本机"):
        return "本地"
    if h.lower().startswith("agent:"):
        return "Agent 通道"
    return "SSH 通道"


def _agent_channel_client(ref: str):
    """``agent:<id>`` → Agent 通道的 paramiko 兼容客户端（被备份主机零 SSH）。

    与 SSH 通道的关系：Agent 客户端同样提供 exec_command / open_sftp，
    文件引擎整套（tar 打包、指纹扫描、SFTP 拉取/推送、恢复）无需分支。
    记录不存在/停用必须给出可执行原因，绝不静默回退 SSH。
    """
    from core import agent_hosts as _ah
    from core.agent_client import connect_agent

    raw = str(ref or "").strip().split(":", 1)[1] if ":" in str(ref) else ""
    try:
        aid = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError("Agent 主机引用格式应为 agent:<id>，实际为 %r" % ref)
    rec = _ah.get_by_id(aid) or {}
    if not rec:
        raise ValueError("Agent 主机（id=%s）不存在，可能已被删除；"
                         "请到「Agent 管理」确认或改用 SSH 纳管主机" % aid)
    if not rec.get("enabled"):
        raise ValueError("Agent 主机 %s 已停用，请先在「Agent 管理」启用后再执行"
                         % (rec.get("name") or rec.get("hostname") or aid))
    hostname = (rec.get("hostname") or "").strip()
    if not hostname:
        raise ValueError("Agent 主机（id=%s）未登记主机地址" % aid)
    return connect_agent(hostname, int(rec.get("port") or 8466),
                         _ah.get_token(rec), timeout=30)


def _ssh_host_id_client(ref: str):
    """``s:<id>`` → 纳管 SSH 主机（ssh_hosts）客户端，凭据从纳管记录取。

    文件迁移等"按主机清单选目标"的场景用的是纳管 id 引用，不是 host_key；
    这里统一解析，避免把 ``s:16`` 当主机名去做 DNS（真机踩过）。
    """
    from core import ssh_hosts
    raw = str(ref).split(":", 1)[1] if ":" in str(ref) else ""
    try:
        hid = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError("SSH 主机引用格式应为 s:<id>，实际为 %r" % ref)
    h = ssh_hosts.get_host(hid, include_secret=True) or {}
    if not h:
        raise ValueError("纳管主机不存在: s:%s" % hid)
    return _get_ssh_client(h.get("host_key"),
                           password=h.get("password") or None,
                           private_key=h.get("private_key") or None)


def _get_ssh_client(host_key: str, password: str = None,
                    private_key: str = None):
    """
    获取或创建执行通道客户端（SSH 或 Agent，带连接池复用 + 活性探测）。
    host_key 格式: "user@hostname:port" / "user@hostname" / "agent:<id>"
    密码优先从参数取，其次从 ssh_hosts 表查询；agent: 前缀走 Agent 通道免 SSH。

    背景：长时间空闲后，中间防火墙/NAT 会静默断开 TCP，但 paramiko 的
    transport.is_active() 仍可能返回 True，导致复用死连接时 exec_command
    抛出 WinError 10060 等连接超时。本函数在复用前通过轻量 heartbeat
    探测连接是否真正可用，不可用则丢弃重建。
    """
    import paramiko

    host_key = str(host_key or "")
    # 纳管主机 id 引用（s:<id>）：解析成真实 host_key + 纳管凭据
    if host_key.startswith("s:"):
        return _ssh_host_id_client(host_key)
    # Agent 通道：HTTP 短连接（无 TCP 长连接可死），直接按主机复用客户端对象
    if is_agent_ref(host_key):
        with _ssh_lock:
            cached = _ssh_pool.get(host_key)
        if cached is not None:
            return cached
        cli = _agent_channel_client(host_key)
        with _ssh_lock:
            _ssh_pool[host_key] = cli
        return cli

    with _ssh_lock:
        if host_key in _ssh_pool:
            client = _ssh_pool[host_key]
            t = None
            try:
                t = client.get_transport()
            except Exception:
                pass
            alive = False
            if t is not None and t.is_active():
                try:
                    # 轻量心跳：发一个 IGNORE 包，若底层连接已死会立即抛异常
                    t.send_ignore()
                    alive = True
                except Exception:
                    alive = False
            if alive:
                return client
            # 不可用则移出连接池，后续重建
            try:
                if t is not None:
                    t.close()
                client.close()
            except Exception:
                pass
            _ssh_pool.pop(host_key, None)

    # 解析 host_key
    if ":" in host_key and not host_key.startswith("["):
        parts = host_key.rsplit(":", 1)
        addr = parts[0]
        try:
            port = int(parts[1])
        except ValueError:
            port = 22
    else:
        addr = host_key
        port = 22

    if "@" in addr:
        user, hostname = addr.split("@", 1)
    else:
        user, hostname = "root", addr

    # 未传入密码/私钥则从 DB 查询（显式参数优先——调用方已解密）
    priv_key = (private_key or "").strip()
    if not password and not priv_key:
        row = db.query_one(
            "SELECT password, auth_type, private_key FROM ssh_hosts "
            "WHERE host_key=? LIMIT 1",
            (host_key,),
        )
        if row:
            password = db.decrypt_secret(row["password"] or "")
            try:   # 兼容历史表缺列的场景
                priv_key = (row["private_key"] or "").strip()
            except Exception:
                priv_key = ""
        # private_key 列两义兼容：PEM 内容（表单粘贴，-----BEGIN 开头）或
        # 私钥文件路径。PEM 内容写临时文件 0600 供 paramiko 加载。
    if priv_key and priv_key.startswith("-----BEGIN"):
        key_file = _tmp_key_files.get(host_key)
        if not key_file or not os.path.isfile(key_file):
            fd, kf = tempfile.mkstemp(prefix="ssh_key_", suffix=".pem")
            with os.fdopen(fd, "w") as f:
                f.write(priv_key if priv_key.endswith("\n") else priv_key + "\n")
            os.chmod(kf, 0o600)
            key_file = kf
            _tmp_key_files[host_key] = kf     # 连接池复用期间保留，进程退出清理
    else:
        key_file = priv_key if priv_key and os.path.isfile(priv_key) else None
    # private_key 存在（内容或路径）→ 优先密钥认证，密码作后备（paramiko
    # 会依次尝试）；无 private_key 且无口令时才启用 agent/look_for_keys。
    no_password = not password and not key_file

    # ---- 同主机握手串行化（2026-11-26）----
    # 多个任务/线程同时对同一台机器建 SSH 连接时，sshd 的 MaxStartups 会把超出
    # 配额的未认证连接直接丢弃 —— 客户端表现就是 "Error reading SSH protocol
    # banner"（现场日志 21 次握手失败即此类）。同一主机的握手串行化后，后来者
    # 直接复用池中连接，握手并发降到 1。
    with _ssh_lock:
        host_lock = _host_connect_locks.get(host_key)
        if host_lock is None:
            host_lock = threading.Lock()
            _host_connect_locks[host_key] = host_lock

    with host_lock:
        # 拿到锁后重查连接池：可能别的线程刚刚建好
        with _ssh_lock:
            existing = _ssh_pool.get(host_key)
            if existing:
                t = None
                try:
                    t = existing.get_transport()
                except Exception:
                    t = None
                alive = False
                if t is not None and t.is_active():
                    try:
                        t.send_ignore()
                        alive = True
                    except Exception:
                        alive = False
                if alive:
                    return existing
                # 不可用则移出连接池，后续重建
                try:
                    if t is not None:
                        t.close()
                    existing.close()
                except Exception:
                    pass
                _ssh_pool.pop(host_key, None)

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        # 握手抖动重试：sshd 刚启动尚未就绪 / MaxStartups 瞬时限流 / 中间链路丢包，
        # 都会表现为 "Error reading SSH protocol banner"（EOFError 或 SSHException），
        # 属瞬时故障——192.168.220.168 环境 Oracle 11g 实测出现过，直接导致一次
        # 恢复校验被判失败（重跑即通过）。这里退避后重试，避免把抖动暴露成
        # 任务失败。认证失败（AuthenticationException）不是瞬时故障，直接抛出。
        _auth_exc = paramiko.ssh_exception.AuthenticationException
        _ssh_exc = paramiko.ssh_exception.SSHException
        last_exc = None
        for attempt in (1, 2, 3):
            try:
                client.connect(
                    hostname, port=port, username=user,
                    password=password or None, timeout=_SSH_CONNECT_TIMEOUT,
                    key_filename=key_file,
                    allow_agent=no_password, look_for_keys=no_password,
                )
                last_exc = None
                break
            except _auth_exc as _e:
                raise _ssh_auth_error(host_key, user, _e)
            except (_ssh_exc, OSError, EOFError) as _exc:
                last_exc = _exc
                try:
                    client.close()
                except Exception:
                    pass
                if attempt < 3:
                    # 指数退避 + 抖动：多任务同时失败时避免同步重连（惊群效应）
                    delay = min(2 ** attempt, 8) * (0.7 + random.random() * 0.6)
                    logger.warning(
                        "[%s] SSH 握手失败（第 %s/3 次）: %s；%.1fs 后重试",
                        host_key, attempt, _exc_msg(_exc), delay)
                    time.sleep(delay)
        if last_exc is not None:
            raise _ssh_connect_error(host_key, last_exc)
        # 启用 TCP keepalive + SSH keepalive，降低中间 NAT/防火墙静默断连概率
        try:
            t = client.get_transport()
            if t is not None:
                t.set_keepalive(30)
        except Exception:
            pass
        with _ssh_lock:
            _ssh_pool[host_key] = client
        return client


def _remote_log_start(cmd: str, timeout: int, note: str = "",
                      input_len: int = 0) -> float:
    """远端命令开跑：写系统日志 + 操作日志（命令脱敏）。返回起始时间。"""
    import time as _time
    from core.logging_setup import mask_command
    try:
        import logging as _lg
        _lg.getLogger("engine.file").info(
            "SSH 执行%s: %s", (f"（{note}）" if note else ""), mask_command(cmd))
    except Exception:
        pass
    try:
        from core import oplog
        op = oplog.current()
        if op:
            extra_note = note or "远端 SSH 执行"
            if input_len:
                extra_note += f"，stdin {input_len} 字节"
            op.command(cmd, note=extra_note, timeout=timeout)
    except Exception:
        pass
    return _time.time()


def _remote_log_end(rc, out, err, cost: float, binary: bool = False) -> None:
    """远端命令结束：退出码 + stderr 全文 + stdout 摘要写入操作日志。

    stdout 为二进制流（tar 等）时只记录字节数与文本预览，
    避免把二进制垃圾写进日志；stderr 是排查主战场，全文保留。
    """
    try:
        import logging as _lg
        lg = _lg.getLogger("engine.file")
        if rc not in (0,):
            lg.warning("SSH 执行结束 rc=%s 耗时=%.3fs；stderr: %s",
                       rc, cost, (err or "")[-800:])
        else:
            lg.info("SSH 执行结束 rc=%s 耗时=%.3fs，stdout %d 字节",
                    rc, cost, len(out or b""))
    except Exception:
        pass
    try:
        from core import oplog
        op = oplog.current()
        if not op:
            return
        err_text = err or ""
        if binary:
            size = len(out or b"")
            preview = ""
            if 0 < size <= 8192:
                try:
                    cand = (out or b"").decode("utf-8")
                    if cand.isprintable() or "\n" in cand:
                        preview = cand
                except Exception:
                    preview = ""
            out_text = f"（二进制 stdout {size} 字节）"
            if preview:
                out_text += "\n" + preview
            op.output(rc, out_text, err_text, label="远端 SSH 耗时 %.3fs" % cost)
        else:
            out_text = out if isinstance(out, str) else (
                (out or b"").decode("utf-8", "replace"))
            op.output(rc, out_text, err_text, label="远端 SSH 耗时 %.3fs" % cost)
    except Exception:
        pass


def _decode_remote_text(raw) -> str:
    """解码远端命令输出：UTF-8 优先，失败回退 GBK。

    Windows OpenSSH 默认代码页 936，中文报错（「'bash' 不是内部或外部命令」）
    按 UTF-8 解会变成一整串菱形乱码，完全无法据此排障——现场截图即此形态。
    Linux 输出几乎都是 UTF-8，先试 UTF-8 不影响既有行为。
    """
    if isinstance(raw, str):
        return raw
    data = bytes(raw or b"")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        for enc in ("gbk", "cp936", "latin-1"):
            try:
                return data.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
        return data.decode("utf-8", "replace")


def _ssh_exec(client, cmd: str, timeout: int = 30) -> Tuple[str, str, int]:
    """在已连接的 SSH 客户端上执行命令。"""
    t = client.get_transport()
    if t is None or not t.is_active():
        raise RuntimeError("SSH transport dead")
    t0 = _remote_log_start(cmd, timeout, note="SSH 文本命令")
    _, sout, serr = client.exec_command(cmd, timeout=timeout)
    try:
        out = _decode_remote_text(sout.read())
        err = _decode_remote_text(serr.read())
        rc = sout.channel.recv_exit_status()
        if rc == -1:
            # 与数据通道一致：拿不到退出码 = 连接被中断。必须当瞬时故障抛出，
            # 否则空输出会被上层当"命令成功但没结果"（例如远端 sha256 变成空串，
            # 最终报成"分块拉取校验不一致"，掩盖真实断连原因）。
            raise RuntimeError(
                "SSH channel closed without exit status（命令未返回退出码，"
                "连接可能已被中断）")
    finally:
        # 显式关闭通道：频繁短命令（探测/stat/sha/轮询）长时间累积未关闭的
        # channel 会顶到 sshd 的 MaxSessions 上限，之后 open_session 一律被拒
        # （表现为 "Failure"/连接不可用）。关闭失败不影响命令结果。
        try:
            sout.channel.close()
        except Exception:
            pass
    import time as _time
    _remote_log_end(rc, out, err, _time.time() - t0)
    return out, err, rc


# --------------------------------------------------------------------------- #
# SSH 数据通道（大流量 dump / 物理备份 tar 的统一实现）
#
# 旧实现在这里踩过三个性能坑，10GB 级备份会慢到几百 KB/s 且必然超时：
#   1) `out += sess.recv(65536)`：bytes 不可变，每轮追加都要把**已有全部数据**
#      重新拷贝一遍（O(n²)）。累积到 1.4GB 时单次追加要 memcpy 1.4GB，
#      有效吞吐直接掉到几百 KB/s——数据量越大越慢，与用户实测完全吻合。
#   2) 每轮最多读 64KB，且无数据时固定 `sleep(0.05)`：等效限速约 1.3MB/s。
#   3) 全量 dump 先在内存里攒成 bytes 再落盘：10GB 数据 → 内存/交换爆掉。
# 现统一为：可流式落盘（内存恒定）+ 256KB 块 + 2ms 空转 + 传输窗口调优。
# --------------------------------------------------------------------------- #

_SSH_CHUNK = 256 * 1024          # 单次 recv 块大小
_SSH_WINDOW_MB = 16              # SSH 传输窗口（paramiko 默认 2MB）
_SSH_PACKET_KB = 128             # SSH 单包上限（paramiko 默认 32KB）


def _tune_ssh_transport(client, window_mb: int = _SSH_WINDOW_MB,
                        packet_kb: int = _SSH_PACKET_KB) -> None:
    """调大 SSH 传输窗口与单包大小，消除大流量下的窗口等待瓶颈。

    paramiko 默认窗口 2MB / 单包 32KB：在高带宽或跨机房（高 RTT）链路上，
    窗口不足会让发送端频繁停下来等 window adjust，实测吞吐被压在个位数
    MB/s。放宽到 16MB / 128KB，由协议协商自动收敛到对端能力。
    """
    try:
        t = client.get_transport()
        if t is None:
            return
        cur_w = int(getattr(t, "default_window_size", 0) or 0)
        cur_p = int(getattr(t, "default_max_packet_size", 0) or 0)
        t.default_window_size = max(cur_w, window_mb * 1024 * 1024)
        t.default_max_packet_size = max(cur_p, packet_kb * 1024)
    except Exception:
        pass



def _ssh_client_by_hostname(hostname: str, port: int = 22):
    """按主机名找已纳管 SSH 主机并建立连接（用于 Agent 通道能力不足时回退）。

    背景（2026-11-22 实测）：Agent 协议不传 stdin（agent 侧 subprocess 用
    stdin=DEVNULL），因此 MySQL/PG 导入类恢复（需要把 dump 灌进客户端 stdin）
    在 Agent 通道上必然失败（"agent 通道暂不支持 stdin 灌入"）。此时回退到
    同一台机器已纳管的 SSH 通道执行——功能等价，且不违反「目标端零安装」。
    """
    host = str(hostname or "").strip()
    if not host:
        return None
    try:
        from core import ssh_hosts
        for h in ssh_hosts.list_hosts(include_secret=True):
            if str(h.get("hostname") or "") != host:
                continue
            if int(h.get("port") or 22) != int(port or 22):
                continue
            pw = h.get("password") or ""
            return _get_ssh_client(h.get("host_key"), password=pw)
    except Exception:
        return None
    return None


def _ssh_exec_stream(client, cmd: str, *, out_file=None, timeout: int = 0,
                     idle_timeout: int = 0, input_data: bytes = None,
                     note: str = "SSH 数据管道", label: str = "",
                     progress_every: float = 30.0, rate_kbps: int = 0,
                     want_digest: bool = True, progress_cb=None) -> dict:
    """统一的 SSH 数据通道：执行命令并流式接收 stdout。

    参数：
      out_file      可写文件对象。给定时**边收边写盘**（内存恒定），
                    不给则把 stdout 累积为 bytes 返回（兼容旧调用）。
      timeout       总时长上限（秒）；0 = 不限（大库备份推荐，由任务配置决定）。
      idle_timeout  空闲上限（秒）：连续 N 秒没有任何 stdin/stdout 数据则判失败。
                    0 = 不限。用于区分"大表读取慢"与"真卡死"。
      rate_kbps     平台侧限速（KB/s，0=不限），不依赖远端 pv。
      progress_every 进度日志间隔（秒）。

    返回 dict(out, err, rc, written, cost, sha256, speed_mbps)。
    """
    import time as _time
    # Agent 通道不支持 stdin（协议层就是 DEVNULL）→ 需要灌 stdin 的操作
    # （mysqldump 导入 / pg_restore COPY / impdp USERID）自动改走同机 SSH 通道
    if input_data is not None:
        _agent_host = getattr(getattr(client, "t", None), "host", None)
        _agent_port = getattr(getattr(client, "t", None), "port", None)
        if _agent_host:
            _cli = _ssh_client_by_hostname(_agent_host, _agent_port or 22)
            if _cli is not None:
                return _ssh_exec_stream(
                    _cli, cmd, out_file=out_file, timeout=timeout,
                    idle_timeout=idle_timeout, input_data=input_data,
                    note=(note or "") + "（Agent 通道不支持 stdin → 已改走同机 SSH 通道）",
                    label=label, progress_every=progress_every,
                    rate_kbps=rate_kbps, want_digest=want_digest,
                    progress_cb=progress_cb)
    t = client.get_transport()
    if not t or not t.is_active():
        raise RuntimeError("SSH transport dead")
    _tune_ssh_transport(client)
    in_len = 0
    if input_data is not None:
        if isinstance(input_data, str):
            input_data = input_data.encode("utf-8")
        in_len = len(input_data)
    t0 = _remote_log_start(cmd, timeout, note=note, input_len=in_len)
    try:
        sess = t.open_session()
        sess.exec_command(cmd)
    except Exception as exc:
        # channel open 被远端拒绝（SSHException "Failure"）：sshd 对同一连接的
        # 并发/累积会话或 MaxStartups 瞬时限流。池化长连接上高频工具探测 +
        # 大流程多组件并发建连时实测触发（168 Oracle 11g E2E）。按对象身份
        # 反查池内 host_key，丢弃旧连接重建后**重试一次**；重试仍失败才抛出。
        if "Failure" not in str(exc):
            raise
        with _ssh_lock:
            _hk = next((k for k, v in _ssh_pool.items() if v is client), None)
            if _hk:
                _ssh_pool.pop(_hk, None)
        try:
            client.close()
        except Exception:
            pass
        if not _hk:
            raise
        client2 = _get_ssh_client(_hk)
        t2 = client2.get_transport()
        if not t2 or not t2.is_active():
            raise
        _tune_ssh_transport(client2)
        sess = t2.open_session()
        sess.exec_command(cmd)
    if input_data is not None:
        # 空 bytes 也必须 shutdown_write：``tar -T -`` 读 stdin 到 EOF 才开工，
        # 不关写端会一直阻塞（表现为传输 0 B 卡死）。
        if input_data:
            sess.sendall(input_data)
        sess.shutdown_write()
    # 通道级超时安全网：循环里的 timeout 检查只在 recv_ready()/exit_status_ready()
    # 返回后的下一轮才生效；若底层 transport 读取线程停摆（池化长连接偶发），
    # recv_ready() 曾为 True 的最后一次 recv() 会无超时永久阻塞——通道级超时
    # 使其抛 socket.timeout 走统一异常路径，而不是卡死整个工作线程。
    # 正常流程不受影响：recv 仅在 recv_ready() 为 True 后调用，缓冲区有数据即返回。
    # Agent 兼容层（AgentSessionChannel）无 settimeout，跳过。
    if hasattr(sess, "settimeout"):
        sess.settimeout(timeout if timeout else 300)

    buf = None if out_file is not None else bytearray()
    err = bytearray()
    digest = hashlib.sha256() if want_digest else None
    written = 0
    start = _time.time()
    last_data = start
    last_hb = start
    last_cancel_chk = start
    hb_bytes = 0
    timed_out = ""
    from core import cancel as _cancel_mod
    try:
        while True:
            got = False
            if sess.recv_ready():
                chunk = sess.recv(_SSH_CHUNK)
                if chunk:
                    got = True
                    if buf is None:
                        out_file.write(chunk)
                    else:
                        buf += chunk
                    written += len(chunk)
                    if digest is not None:
                        digest.update(chunk)
                    last_data = _time.time()
                    # 平台侧限速（不依赖远端 pv；按"应耗时"补 sleep）
                    if rate_kbps > 0:
                        expect = written / (rate_kbps * 1024.0)
                        drift = expect - (_time.time() - start)
                        if drift > 0.05:
                            _time.sleep(min(drift, 2.0))
            if sess.recv_stderr_ready():
                _e = sess.recv_stderr(8192)
                if _e:
                    err += _e
                    last_data = _time.time()
            now = _time.time()
            # 协作式取消（每秒检查一次）：用户停止任务后，在传输块边界
            # 关闭 SSH 会话并抛 CancelledError——远端 dump/RMAN 进程随
            # 会话关闭收到 SIGHUP 终止；agent 通道则由「断连即杀」（进程
            # 组级）兜底终止。取消不清断点（.part 残件保留可续传）。
            if (now - last_cancel_chk) >= 1.0:
                last_cancel_chk = now
                if _cancel_mod.is_cancelled():
                    try:
                        sess.close()
                    except Exception:
                        pass
                    _cancel_mod.check()
            # 进度心跳：让运维在大库备份中能看到"还在动、多快"
            if progress_every and now - last_hb >= progress_every:
                seg = written - hb_bytes
                spd = seg / max(now - last_hb, 0.001) / (1024 * 1024)
                try:
                    import logging as _lg
                    _lg.getLogger("engine.file").info(
                        "SSH 传输进度: 已收 %s, 速率 %.1f MB/s, 耗时 %.0fs%s",
                        db.human_size(written), spd, now - start,
                        f" [{label}]" if label else "")
                    from core import oplog
                    op = oplog.current()
                    if op:
                        op.info("SSH 传输进度: 已收 %s（速率 %.1f MB/s，耗时 %.0fs）%s",
                                db.human_size(written), spd, now - start,
                                f" [{label}]" if label else "")
                except Exception:
                    pass
                if progress_cb is not None:
                    # 调用方（如 OS 整机备份）据此把"已收 X / 速率"写回记录，
                    # 页面才能看到进度，而不是失败后才知道收了 7.9GB。
                    try:
                        progress_cb(written, spd, now - start)
                    except Exception:
                        pass
                last_hb = now
                hb_bytes = written
            if sess.exit_status_ready():
                # **退出码到达 ≠ 数据读完**：SSH 的 exit-status 请求可能先到，
                # 而 stdout 里仍有未消费的尾部数据（paramiko 缓冲区/内核缓冲/
                # 网络在途）。旧实现在这里 `and not sess.recv_ready()` 直接
                # break，实测把 22MB 归档的最后 4.4MB 静默丢掉且 rc=0 ——
                # 上层拿到"成功"，产物却是截断的（tar 报 unexpected end of
                # data / 数据库 dump 缺尾部语句）。必须读到 EOF（recv 返回空）
                # 才算收完；用 drain 截止时间 + channel settimeout 双重兜底。
                drain_deadline = _time.time() + max(30, min(int(timeout or 300), 600))
                while _time.time() < drain_deadline:
                    chunk = sess.recv(_SSH_CHUNK)
                    if not chunk:
                        break
                    if buf is None:
                        out_file.write(chunk)
                    else:
                        buf += chunk
                    written += len(chunk)
                    if digest is not None:
                        digest.update(chunk)
                    last_data = _time.time()
                break
            if timeout and (now - start) > timeout:
                timed_out = (f"SSH 命令超时（{timeout}s，已收 {db.human_size(written)}）："
                             f"{cmd[:120]}")
                raise RuntimeError(timed_out)
            if idle_timeout and (now - last_data) > idle_timeout:
                timed_out = (f"SSH 数据流空闲超时（{idle_timeout}s 无任何输出，"
                             f"已收 {db.human_size(written)}）：{cmd[:120]}")
                raise RuntimeError(timed_out)
            if not got:
                _time.sleep(0.002)   # 数据充足时不会走到这里
        # 排空剩余缓冲区（exit-status 已到但通道里可能还有尾巴）
        while sess.recv_ready():
            chunk = sess.recv(_SSH_CHUNK)
            if not chunk:
                break
            if buf is None:
                out_file.write(chunk)
            else:
                buf += chunk
            written += len(chunk)
            if digest is not None:
                digest.update(chunk)
        while sess.recv_stderr_ready():
            err += sess.recv_stderr(8192)
        rc = sess.recv_exit_status()
        if rc == -1:
            # 没拿到远端退出码 = 通道被异常关闭（对端断连/sshd 重启/NAT 掐断）。
            # 必须转成可重试异常：否则会被当成"打包失败 rc=-1"直接判任务失败，
            # 白白浪费已经完成的大部分传输。
            raise RuntimeError(
                "SSH channel closed without exit status（未收到远端退出码，"
                "连接可能已被中断）")
    except Exception as e:
        try:
            sess.close()
        except Exception:
            pass
        cost = _time.time() - t0
        err_text = _decode_remote_text(err)
        try:
            from core import oplog
            op = oplog.current()
            if op:
                op.error("SSH 数据通道异常：已收 %s，耗时 %.0fs，stderr 尾部: %s\n%s",
                         db.human_size(written), cost, err_text[-800:],
                         str(e)[:300])
        except Exception:
            pass
        raise
    try:
        sess.close()
    except Exception:
        pass
    cost = _time.time() - t0
    err_text = _decode_remote_text(err)
    speed = written / max(cost, 0.001) / (1024 * 1024)
    if buf is None:
        _remote_log_end(rc, f"（流式落盘 {written} 字节，平均 {speed:.1f} MB/s）",
                        err_text, cost, binary=False)
    else:
        _remote_log_end(rc, bytes(buf), err_text, cost, binary=True)
    return {
        "out": (bytes(buf) if buf is not None else None),
        "err": err_text,
        "rc": rc,
        "written": written,
        "cost": round(cost, 3),
        "sha256": (digest.hexdigest() if digest is not None else ""),
        "speed_mbps": round(speed, 2),
    }


def _ssh_exec_pipe(client, cmd: str, input_data: bytes = None, timeout: int = 600,
                   idle_timeout: int = 0):
    """流式管道执行（用于 tar 数据传输）。stdout 保持原始 bytes 以保真二进制。

    timeout: 最大等待秒数，超时抛 RuntimeError。默认 600 秒（10 分钟）；
             传 0 表示不限总时长（仅由空闲超时兜底），大库备份走任务配置。

    兼容旧签名；内部统一走 _ssh_exec_stream（bytearray 累积，消除旧的
    O(n²) 拷贝与固定 50ms sleep 限速）。**10GB 级产物请用
    _ssh_exec_pipe_to_file 直接落盘**（内存恒定 + 可断点续传）。
    """
    r = _ssh_exec_stream(client, cmd, out_file=None, timeout=timeout,
                         idle_timeout=idle_timeout, input_data=input_data,
                         note="SSH 数据管道")
    return r["out"], r["err"], r["rc"]


# 流式直采的三件套统一放在 core/stream_pool.py（文件备份与数据库逻辑备份共用，
# 避免两处实现漂移）；这里保留 _xxx 别名，模块内调用与既有测试无需改动。
from core.stream_pool import (  # noqa: E402
    StreamBridge as _StreamBridge,
    TeeWriter as _TeeWriter,
    PoolTee as _PoolTee,
    pool_tee_for_task as _pool_tee_for_task,
    snapshot_pool_copy as _snapshot_pool_copy,
)


def _ssh_exec_pipe_to_file(client, cmd: str, out_path: str, *, timeout: int = 0,
                           idle_timeout: int = 0, input_data: bytes = None,
                           label: str = "", rate_kbps: int = 0,
                           resume: bool = True, tee_writer=None,
                           append_from=None, progress_cb=None,
                           progress_every: float = 30.0) -> dict:
    """执行命令并把 stdout **流式写入本地文件**（内存恒定，支持断点续传）。

    断点续传：out_path 已存在且 resume=True 时，从已有字节数继续追加。
    ``tee_writer``（可选）：写了本地文件的同时把同一份字节喂给它——用于
    「传输即入去重池」，避免备份完再整文件搬运一遍。
    返回 dict(written, offset, rc, err, cost, sha256, speed_mbps)；
    续传场景下 sha256 为空（跨段拼接无法增量计算），由调用方对最终文件算整体哈希。
    """
    offset = 0
    if append_from is not None:
        # **块级断点续传**：append_from = 池里最后一个块的结束位置。
        # 本地 part 若是上次多写的字节（池侧未入库），先截断到同一块边界，
        # 保证"池快照 = 本地文件"完全一致；远端用 tail 从这里继续输出。
        offset = max(0, int(append_from))
        if os.path.exists(out_path):
            try:
                if os.path.getsize(out_path) > offset:
                    with open(out_path, "r+b") as _tr:
                        _tr.truncate(offset)
            except OSError:
                pass
    elif resume and os.path.exists(out_path):
        try:
            offset = os.path.getsize(out_path)
        except OSError:
            offset = 0
    if tee_writer is not None and append_from is None and offset:
        # 无块边界依据时的 tee 必须整趟重传（缺前缀→块边界全错）
        offset = 0
    if out_path is None:
        # 纯流式（2026-11-27 整改）：**平台不落任何本地临时大文件**，SSH 收到的
        # 字节直接喂给 tee（去重池切块入库）。用于「客户端资源紧张 + 数据量大」
        # 的真实痛点场景：既不在数据库服务器落产物，也不在平台留二份副本。
        # 代价：本模式不支持断点续传（没有本地文件可作续传基准），断链需整趟重传；
        # 需要续传的通道请给 out_path（此时走 append_from 块级续传）。
        if tee_writer is None:
            raise ValueError(
                "out_path 与 tee_writer 不能同时为空：纯流式模式必须提供 tee_writer"
                "（去重池），否则数据无处可去")
        offset = 0
        f = None
        sink = tee_writer
    else:
        parent = os.path.dirname(out_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        f = open(out_path, "ab" if offset else "wb")
        sink = f if tee_writer is None else _TeeWriter(f, tee_writer)
    _cmd = cmd
    if offset:
        # pipefail 放在外层：`( tar ... ) | tail` 的退出码必须反映 tar 失败
        _cmd = "bash -c %s" % shlex.quote(
            "set -o pipefail; ( %s ) | tail -c +%d" % (cmd, offset + 1))
    try:
        r = _ssh_exec_stream(
            client, _cmd, out_file=sink, timeout=timeout, idle_timeout=idle_timeout,
            input_data=input_data, note="SSH 数据落盘", label=label,
            rate_kbps=rate_kbps, want_digest=(offset == 0),
            progress_every=progress_every, progress_cb=progress_cb)
        if f is not None:
            try:
                f.flush()
                os.fsync(f.fileno())
            except Exception:
                pass
    except BaseException as _exc:
        # 传输侧异常（断链/写出错）必须显式中止 tee：否则池侧消费线程会把队列里
        # 尚未消费的残留字节继续入库，造成"池内块"多于断点记录 → 续传拼接错位。
        if tee_writer is not None and hasattr(tee_writer, "abort"):
            try:
                tee_writer.abort(_exc)
            except Exception:
                pass
        raise
    finally:
        if f is not None:
            f.close()
    r["offset"] = offset + r["written"]
    r["resume_from"] = offset
    return r


# ---------- 文件列表获取 ----------

class _NoopLogger:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def error(self, *a, **k): pass
    def debug(self, *a, **k): pass


def _noop_logger():
    return _NoopLogger()


# 远端 tar 不支持 --sparse 的主机（BusyBox tar / 极老版本）：记住后不再带该选项
_SPARSE_UNSUPPORTED: set = set()


def _sparse_unsupported(err) -> bool:
    """远端 tar 报错是否因为不认识 --sparse（BusyBox/老版本 tar）。"""
    low = _decode_remote_text(err) if isinstance(err, bytes) else (err or "")
    low = low.lower()
    return "sparse" in low and any(k in low for k in (
        "unrecognized", "invalid", "unknown", "illegal", "ambiguous"))


def _exc_msg(exc) -> str:
    """异常可读文案（空消息回落类型名——空原因的错误最让人抓瞎）。"""
    return (str(exc) or type(exc).__name__).strip()


def _ssh_auth_error(host_key: str, user: str, exc: Exception) -> Exception:
    """认证失败：给可执行处置（账号/密码/私钥），此类不重试。"""
    return RuntimeError(
        "SSH 认证失败（%s，用户 %s）：%s。请核对平台「纳管主机」里该主机的"
        "登录账号/密码或私钥；部分主机默认禁止 root 直连，需先放开 "
        "PermitRootLogin 或改用普通账号。" % (host_key, user, _exc_msg(exc)))


def _ssh_connect_error(host_key: str, exc: Exception) -> Exception:
    """握手/网络失败：区分 banner 拒绝与超时，给可执行处置。"""
    msg = _exc_msg(exc)
    low = msg.lower()
    if "banner" in low or isinstance(exc, EOFError):
        hint = ("常见原因：sshd 的 MaxStartups 未认证连接数已满（同时发起太多"
                "连接）、对端 sshd 未就绪/正在重启、或中间设备拦截了 SSH 握手。"
                "处置：稍后重试；并发任务多时错开执行；必要时调大 "
                "/etc/ssh/sshd_config 的 MaxStartups 后重启 sshd。")
    elif "timed out" in low or "timeout" in low:
        hint = ("常见原因：网络不通或被防火墙拦截、目标主机负载高、sshd 未启动。"
                "处置：先确认 %s 的 22 端口可达，再重跑任务。" % host_key)
    else:
        hint = "请确认目标主机可达、sshd 正常运行后重跑任务。"
    return RuntimeError("SSH 连接失败（%s，退避重试 3 次仍失败）：%s。%s"
                        % (host_key, msg, hint))


def _is_transient(err: BaseException) -> bool:
    """传输级瞬时异常（网络中断/SSH 会话断/超时）可重试；
    远端命令 rc!=0（tar 语法/权限/磁盘满）不是瞬时故障，不重试。"""
    # 本地资源类错误重试没有意义：磁盘满/只读/配额/句柄耗尽再试 3 次只会
    # 把失败时间拖长（实测：平台分区满时拉取白退避 2s+4s 后才报 ENOSPC）
    if isinstance(err, OSError) and getattr(err, "errno", None) in (
            errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES,
            errno.EMFILE, errno.ENFILE, errno.EFBIG, errno.ENOENT,
            errno.ENOTDIR, errno.EISDIR, errno.EPERM, errno.EINVAL):
        return False
    msg0 = str(err).lower()
    if any(k in msg0 for k in ("no space left", "read-only file system",
                               "disk quota exceeded", "file too large")):
        return False
    # 连接已死必须重试并**换新连接**：这是大文件传输中最常见的瞬时故障
    # （中间防火墙/NAT 对长会话有时长上限，20GB 备份 10 分钟整必然撞上）。
    # 此前 "SSH transport dead" 不在任何关键词里 → 被判非瞬时 → 不重试，
    # 且死掉的池化连接从未被丢弃重建，用户现场 20GB 任务 10m43s 直接失败。
    if "transport dead" in msg0 or ("transport" in msg0 and "ssh" in msg0):
        return True
    if "channel closed" in msg0 or "no exit status" in msg0:
        return True
    if isinstance(err, (EOFError, socket.timeout, ConnectionError, TimeoutError)):
        return True
    name = type(err).__name__
    if "SSHException" in name or "ChannelException" in name or "OSError" in name:
        return True
    msg = msg0
    return any(k in msg for k in ("eof", "socket", "timeout", "connection",
                                  "broken pipe", "reset by peer", "banner",
                                  "ssh 连接失败"))


def _ensure_alive(client, host_key: str = ""):
    """连接活性守卫：死连接透明重建，活连接原样返回。

    连接池（_get_ssh_client）自带心跳探测：发一个 IGNORE 包，死了就丢弃
    重建。这里补的是**长传输中途死亡**的场景——调用方手里攥着的 client
    对象在传输过程中断掉后，后续每次调用都会在入口检查处抛
    "SSH transport dead"，而连接池里的死对象永远不会被替换（重试用的
    还是同一具尸体）。传入 host_key 即可在死连接时取回一个新连接。
    """
    try:
        t = client.get_transport()
        if t is not None and t.is_active():
            t.send_ignore()
            return client
    except Exception:
        pass
    if not host_key:
        return client
    try:
        client.close()
    except Exception:
        pass
    return _get_ssh_client(host_key)


def _drop_pooled(host_key: str) -> None:
    """丢弃连接池里该主机的连接，下次 _get_ssh_client 必重新建连。

    断连重试必须配合本函数：池里留着的就是那具尸体，重试用它会立刻再失败
    （此前 staged/流式重试都踩过这个坑）。
    """
    if not host_key:
        return
    with _ssh_lock:
        old = _ssh_pool.pop(host_key, None)
    if old is not None:
        try:
            old.close()
        except Exception:
            pass


def _remote_stage_stat(client, path: str, timeout: int = 0) -> tuple:
    """远端文件 (大小, sha256)。不存在返回 (0, "")。

    timeout 必须随文件大小缩放：20GB 的 sha256sum 在普通磁盘上要
    2~5 分钟，固定 120s 会把「还在算哈希」误判成超时断连（用户现场
    20GB 任务 10m43s 失败的直接诱因之一）。
    """
    q = shlex.quote(path)
    _t = timeout or 300
    out, _, _rc = _ssh_exec(
        client,
        "stat -c '%s' " % "%s" + q + " 2>/dev/null; "
        "sha256sum " + q + " 2>/dev/null | awk '{print $1}'",
        timeout=_t)
    lines = [l.strip() for l in (out or "").splitlines() if l.strip()]
    size = int(lines[0]) if lines and lines[0].isdigit() else 0
    sha = lines[1] if len(lines) > 1 and len(lines[1]) == 64 else ""
    return size, sha


def _sha_timeout_for(size: int) -> int:
    """按大小估算 sha256sum 耗时上限（假设 40MB/s，下限 10 分钟）。"""
    try:
        return max(600, min(7200, int(size / (40 * 1024 * 1024)) * 60 + 300))
    except Exception:
        return 600


def _remote_stage_size(client, path: str) -> int:
    """远端文件大小（快速 stat，不碰 sha256）。"""
    out, _, _rc = _ssh_exec(client, "stat -c '%%s' %s 2>/dev/null"
                            % shlex.quote(path), timeout=60)
    line = (out or "").strip().splitlines()
    try:
        return int(line[0]) if line and line[0].isdigit() else 0
    except Exception:
        return 0


def _remote_stage_sha(client, path: str, size: int = 0) -> str:
    """远端文件 sha256（超时按大小缩放）。"""
    out, _, _rc = _ssh_exec(
        client, "sha256sum %s 2>/dev/null | awk '{print $1}'" % shlex.quote(path),
        timeout=_sha_timeout_for(size))
    line = (out or "").strip().splitlines()
    return line[0].strip() if line and len(line[0].strip()) == 64 else ""


def _remote_pack_detached(client, cmd: str, stage_path: str, *, logger,
                          label: str, host_key: str = "", ensure_alive=None,
                          poll_interval: float = 10.0, max_wait: int = 28800,
                          stall_limit: int = 900,
                          progress_every: float = 30.0) -> tuple:
    """远端打包**分离式后台执行 + 周期轮询**（大文件备份的关键改造）。

    旧实现用一条阻塞的 _ssh_exec 把整段打包扛在一个 SSH 会话里：20GB 级
    打包要十几分钟，而中间防火墙/NAT 对 SSH 长会话普遍有时长上限（用户
    现场 192.168.163.247 的 20GB 任务 10 分钟整被掐断）——会话一断 sshd
    给远端 shell 发 SIGHUP，tar 被杀、stage 残缺，任务以
    "SSH transport dead" 失败。

    改为 nohup 后台执行 + 轮询后：
      - tar 脱离 SSH 会话运行，连接断了它照跑，重连后继续轮询即可；
      - 每次轮询把 stage 增量打进日志，打包进度首次可见（此前 20GB 打包
        十几分钟日志一条没有，用户只能干等）；
      - 退出码落盘（.rc 文件）、完整性落盘（.ok 标记），跨断连可靠判定。

    返回 (rc, out_tail, err_tail)；远端打包非零退出时 err_tail 带真实原因。
    """
    import base64 as _b64
    log = logger
    q_stage = shlex.quote(stage_path)
    q_ok = shlex.quote(stage_path + ".ok")
    q_rc = shlex.quote(stage_path + ".rc")
    q_pid = shlex.quote(stage_path + ".pid")
    script = ("( %s ) > %s 2>/tmp/aidbm_stage.err; rc=$?; echo $rc > %s; "
              "[ $rc -eq 0 ] && touch %s" % (cmd, q_stage, q_rc, q_ok))
    b64 = _b64.b64encode(script.encode("utf-8")).decode("ascii")
    launch = ('nohup sh -c "$(printf %%s %s | base64 -d)" >/dev/null 2>&1 & '
              'echo $! > %s; echo LAUNCHED' % (b64, q_pid))
    cur = client
    out, _e, _rc = _ssh_exec(cur, launch, timeout=30)
    if "LAUNCHED" not in (out or ""):
        raise RuntimeError("远端后台打包启动失败: %s" % (out or "")[:120])
    log.info("[%s] [staged] 远端后台打包已启动（脱离 SSH 会话，断连不影响打包）",
             label)

    poll = ('if [ -f %s ]; then echo "DONE $(cat %s 2>/dev/null)"; '
            'elif [ -f %s ]; then echo "RC $(cat %s 2>/dev/null)"; '
            'else s=$(stat -c %%s %s 2>/dev/null || echo 0); echo "RUN $s"; fi'
            % (q_ok, q_rc, q_rc, q_rc, q_stage))
    t0 = time.time()
    last_size = -1
    last_progress_ts = time.time()
    last_log_ts = 0.0
    rc_stage = -1
    out_tail = ""
    err_tail = ""
    polls = 0
    while True:
        # 小目录（几 KB~几十 MB）打包 1s 内就完成，固定等 poll_interval=10s 会让
        # 每个小备份白等 10 秒；前 5 轮用 1s 轮询快速收尾，大目录再退避到
        # poll_interval，减少对远端的无谓打扰。
        polls += 1
        time.sleep(min(poll_interval, 1.0) if polls <= 5 else poll_interval)
        # 轮询连接死了就换新连接——远端 tar 在后台照跑，不受影响
        cur = ensure_alive() if ensure_alive else _ensure_alive(cur, host_key)
        try:
            po, _, _ = _ssh_exec(cur, poll, timeout=60)
        except Exception as e:                      # noqa: BLE001 - 轮询瞬时失败
            if not _is_transient(e):
                raise
            log.warning("[%s] [staged] 打包轮询断连，重连后继续（远端打包不受影响）: %s",
                        label, str(e)[:100])
            continue
        line = (po or "").strip().splitlines()
        tag = line[0].split() if line else []
        if not tag:
            continue
        if tag[0] == "DONE" or tag[0] == "RC":
            rc_stage = int(tag[1]) if len(tag) > 1 and tag[1].lstrip("-").isdigit() else -1
            try:
                out_tail, err_tail, _ = _ssh_exec(
                    cur, "tail -c 500 /tmp/aidbm_stage.err 2>/dev/null", timeout=30)
            except Exception:
                pass
            break
        # RUN <size>：进度上报 + 停滞判定
        try:
            cur_size = int(tag[1]) if len(tag) > 1 else 0
        except ValueError:
            cur_size = 0
        now = time.time()
        if cur_size != last_size:
            last_size = cur_size
            last_progress_ts = now
        if now - last_log_ts >= progress_every:
            last_log_ts = now
            log.info("[%s] [staged] 远端打包进行中: 已写入 %s（%.0fs）",
                     label, db.human_size(cur_size), now - t0)
        if now - t0 > max_wait:
            _ssh_exec(cur, "kill $(cat %s 2>/dev/null) 2>/dev/null; "
                           "rm -f %s %s %s" % (q_pid, q_stage, q_ok, q_rc),
                       timeout=30)
            raise RuntimeError("远端打包超时（超过 %.0f 分钟），已终止后台任务"
                               % (max_wait / 60))
        if now - last_progress_ts > stall_limit:
            _ssh_exec(cur, "kill $(cat %s 2>/dev/null) 2>/dev/null; "
                           "rm -f %s %s %s" % (q_pid, q_stage, q_ok, q_rc),
                       timeout=30)
            raise RuntimeError("远端打包停滞（%d 秒无进展），已终止后台任务"
                               % stall_limit)
        try:
            from core import cancel as _cancel_mod
            _cancel_mod.check()
        except RuntimeError:
            _ssh_exec(cur, "kill $(cat %s 2>/dev/null) 2>/dev/null; "
                           "rm -f %s %s %s" % (q_pid, q_stage, q_ok, q_rc),
                       timeout=30)
            raise
    return rc_stage, out_tail, err_tail


def _remote_stage_alive(client, path: str, max_age: int = 86400) -> bool:
    """远端 stage 残件是否可复用（存在、非空、24h 内生成——防续到过期数据）。

    复用前必须核对**完成标记**（stage_path + ".ok"）：tar 中途被打断
    （断连/任务停止/远端 OOM）会留下非空但**不完整**的 stage 文件，
    只看「存在且非空」会把残次品当宝贝复用，最后必然 sha 校验不一致，
    白白拉完几十 GB 才报错。
    """
    q = shlex.quote(path)
    # 注意：%Y 会被 Python 的 % 格式化误当格式符（unsupported format
    # character 'Y'），此前用 % 拼接导致本函数恒 False → stage 永不复用。
    out, _, _rc = _ssh_exec(
        client, "stat -c '%s %Y' {p} 2>/dev/null".format(p=q), timeout=60)
    try:
        parts = (out or "").split()
        size, mtime = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return False
    if not (size > 0 and (time.time() - mtime) < max_age):
        return False
    # 完成标记核对：打包命令成功收尾才会 touch 这个标记。缺标记 = 打包
    # 被打断的残次品，不可复用（调用方负责清理后重打包）。
    try:
        ok_out, _, _ = _ssh_exec(
            client, "test -f {m} && echo OK || echo NO".format(
                m=shlex.quote(path + ".ok")), timeout=30)
        return "OK" in (ok_out or "")
    except Exception:
        return False


def _db_sha256(path: str) -> str:
    """大文件分块 sha256（64MB 步长）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(64 * 1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _load_resume_offset(part: str, sha_sidecar: str, sha_remote: str,
                        size: int) -> int:
    """读取可用的续传偏移；残件与远端 stage 不一致视为脏数据返回 0。

    残件有效性以边车 .sha 记录的 stage sha256 为准：stage 重建（源内容
    变化）后旧残件对应的字节序列已失效，必须从头拉——否则拼出的产物
    sha 必然不一致。
    """
    offset = 0
    try:
        if os.path.exists(part):
            offset = os.path.getsize(part)
    except OSError:
        offset = 0
    if offset <= 0 or offset > size:
        return 0
    try:
        with open(sha_sidecar, "r", encoding="utf-8") as f:
            side = (f.read() or "").strip()
    except OSError:
        side = ""
    if side != (sha_remote or ""):
        return 0
    return offset


def _staged_pull(client, cmd: str, out_path: str, *, stage_path: str,
                 rate_kbps: int = 0, chunk_mb: int = 64,
                 block_retries: int = 3, logger=None, label: str = "",
                 part_path: str = "", host_key: str = "",
                 poll_interval: float = 10.0) -> dict:
    """分块校验式拉取（真·断点续传）。

    流程：远端执行 cmd 落盘 stage 文件 → 取大小/sha256 → 本地按块
    续拉（已拉字节数持久化在残件 part，中断后**重跑跨运行**也只拉
    缺失字节）→ 本地整体 sha256 与远端比对一致后原子改名。

    part_path 未指定时残件与产物同目录（out_path.part）——注意带时间戳
    的产物名会让跨运行续传失效，跨运行续传必须传任务级稳定路径。
    残件有效性以边车 .sha（记录 stage sha256）判定，stage 重建后残件
    自动作废。

    产物是完整文件的字节级拷贝，块级中断可续传——这是流式压缩管道
    （gzip 流丢前缀即损坏）做不到的。代价：远端需要一次归档落盘空间。

    返回 {written, rc, resume_from, staged: True}；
    远端磁盘不足抛 RuntimeError("STAGED_ENOSPC: ...") 由调用方回退流式。

    host_key 传入后，长传输中途断连（20GB 级必备——中间设备对 SSH 长会话
    有时长上限）会在块级重试时**透明换新连接**继续，而不是攥着死连接重试。
    """
    log = logger or _noop_logger()
    part = part_path or (out_path + ".part")
    sha_sidecar = part + ".sha"
    q_stage = shlex.quote(stage_path)
    q_ok = shlex.quote(stage_path + ".ok")
    q_rc = shlex.quote(stage_path + ".rc")

    def _live():
        return _ensure_alive(client, host_key) if host_key else client

    # 1) 远端打包落盘（带完成标记的 stage 残件直接复用——任务重跑续传不重打包）
    # 先做轻量 stat + 标记核对，**可复用才算 sha256**——20GB 的哈希要算好几分钟，
    # 不可复用时白算一遍纯属浪费（且旧的固定 120s 超时会在这里误判成断连）。
    client = _live()          # 入口活性检查：死连接透明重建（后续复用新连接）
    size = _remote_stage_size(client, stage_path)
    reusable = size > 0 and _remote_stage_alive(client, stage_path)
    sha_remote = _remote_stage_sha(_live(), stage_path, size) if reusable else ""
    if not reusable:
        # 打包被打断会留下无标记的残次 stage：先清掉（连同标记与错误暂存）
        _ssh_exec(_live(), "rm -f %s %s %s /tmp/aidbm_stage.err"
                  % (q_stage, q_ok, q_rc), timeout=30)
        rc_stage, out_s, err_s = _remote_pack_detached(
            _live(), cmd, stage_path, logger=log, label=label,
            host_key=host_key, ensure_alive=_live,
            poll_interval=poll_interval)
        if rc_stage != 0:
            _ssh_exec(_live(), "rm -f %s %s %s /tmp/aidbm_stage.err" % (q_stage, q_ok, q_rc),
                      timeout=30)
            errtxt = ((err_s or "") + (out_s or "")).strip()[-300:]
            if "No space left" in errtxt or "ENOSPC" in errtxt:
                raise RuntimeError("STAGED_ENOSPC: 远端落盘空间不足，回退流式传输")
            raise RuntimeError("远端打包落盘失败 rc=%s: %s" % (rc_stage, errtxt))
        size = _remote_stage_size(_live(), stage_path)
        if size <= 0:
            _ssh_exec(_live(), "rm -f %s %s %s" % (q_stage, q_ok, q_rc), timeout=30)
            raise RuntimeError("远端 stage 文件为空")
        sha_remote = _remote_stage_sha(_live(), stage_path, size)
    if not sha_remote:
        # 远端 sha256 取空 = 期间连接断了（命令没跑完/通道无退出码）。当成瞬时
        # 故障抛出让调用方重连续传，绝不带着空哈希继续拉——那样只会在最后
        # 报"校验不一致"，把真实原因（断连）掩盖掉。
        raise RuntimeError(
            "SSH channel closed without exit status"
            "（远端 sha256 未取到，连接可能已被中断）")
    log.info("[%s] [staged] 远端归档就绪: %s（%s）",
             label, stage_path, db.human_size(size))

    # 2) 本地分块续拉（残件 + .sha 边车共同判定有效性：stage 重建后旧
    #    残件对应字节序列已失效，必须作废从头拉，否则产物 sha 必不一致）
    chunk = chunk_mb * 1024 * 1024
    offset = _load_resume_offset(part, sha_sidecar, sha_remote, size)
    if offset == 0 and os.path.exists(part):
        # 脏残件（stage 已重建 / 比远端大 / 边车缺失）：清理后重来
        try:
            os.unlink(part)
        except OSError:
            pass
        try:
            if os.path.exists(sha_sidecar):
                os.unlink(sha_sidecar)
        except OSError:
            pass
    if offset == 0:
        # 先落边车再拉：首次块写入前残件即可被跨运行识别
        try:
            with open(sha_sidecar, "w", encoding="utf-8") as f:
                f.write(sha_remote)
        except OSError:
            pass
    resume_from = offset
    if offset:
        log.info("[%s] [staged] 断点续传：从 %s（共 %s）继续拉取",
                 label, db.human_size(offset), db.human_size(size))

    fh = open(part, "ab" if offset else "wb")
    try:
        while offset < size:
            # 协作式取消（用户停止）：块边界生效，断点保留可续传
            try:
                from core import cancel as _cancel_mod
                _cancel_mod.check()
            except RuntimeError:
                raise
            got = 0
            last_err = None
            for attempt in range(1, block_retries + 1):
                try:
                    # 字节精确拉取：tail -c +(offset+1) | head -c want——
                    # 修复：.part 残留大小非块对齐时 dd skip=offset//chunk
                    # 向下取整会造成错位 → 拼接产物 sha 不一致。
                    want = min(chunk, size - offset)
                    blk = _ssh_exec_stream(
                        _live(),
                        "tail -c +%d %s 2>/dev/null | head -c %d"
                        % (offset + 1, q_stage, want),
                        out_file=fh, timeout=0, rate_kbps=rate_kbps,
                        label="%s staged-chunk@%s" % (label, db.human_size(offset)))
                    if blk.get("rc") != 0:
                        raise RuntimeError("chunk rc=%s" % blk.get("rc"))
                    got = blk.get("written") or 0
                    break
                except Exception as e:            # noqa: BLE001 - 块级重试
                    last_err = e
                    if not _is_transient(e) and attempt == block_retries:
                        raise
                    backoff = min(2 ** attempt, 10)
                    log.warning("[%s] [staged] 块拉取失败（第 %s 次），%ss 后重试: %s",
                                label, attempt, backoff, str(e)[:120])
                    time.sleep(backoff)
                    # 连接已死 → 丢弃重建（重试用同一具尸体只会原地再死一次）
                    if host_key and "transport dead" in str(e).lower():
                        log.warning("[%s] [staged] SSH 连接已断，重连 %s 继续续传",
                                    label, host_key)
                    # 追加文件截回块起点，避免半个块
                    fh.flush()
                    if os.path.getsize(part) > offset:
                        fh.truncate(offset)
                        fh.seek(offset)
            else:
                raise RuntimeError("分块拉取连续失败: %s" % last_err)
            offset += got
            if got == 0:                  # dd 拉空（远端文件被清）→ 防死循环
                raise RuntimeError("分块拉取无进展（远端 stage 可能被清理）")
    finally:
        fh.close()

    # 3) 本地整体校验
    sha_local = _db_sha256(part)
    if sha_local != sha_remote:
        for junk in (part, sha_sidecar):
            try:
                if os.path.exists(junk):
                    os.unlink(junk)
            except OSError:
                pass
        raise RuntimeError(
            "分块拉取校验不一致（local=%s remote=%s）——残件已清理，"
            "stage 保留供重跑" % (sha_local[:12], sha_remote[:12]))
    os.replace(part, out_path)
    try:
        if os.path.exists(sha_sidecar):
            os.unlink(sha_sidecar)
    except OSError:
        pass
    try:
        _ssh_exec(_live(), "rm -f %s %s /tmp/aidbm_stage.err" % (q_stage, q_ok),
                  timeout=30)
    except Exception:
        pass    # 清理失败不影响产物正确性（下次打包前也会清）
    log.info("[%s] [staged] 校验一致，落盘完成: %s",
             label, db.human_size(size))
    return {"written": size, "rc": 0, "resume_from": resume_from, "staged": True}


def _pull_stream_with_retry(client, cmd: str, out_path: str, *, attempts: int = 3,
                            rate_kbps: int = 0, logger=None, label: str = "",
                            host_key: str = "", timeout: int = 1800,
                            tee_writer=None, append_from=None) -> dict:
    """流式拉取 + 瞬时故障退避重试 + .part 半成品保护。

    流式压缩产物无法字节级续传（gzip 丢前缀即损坏），网络中断只能重拉；
    但半成品写到 .part（成功才原子改名），不会污染正式产物。

    timeout 默认 1800s——20GB 级 gzip 流在普通链路上远超 30 分钟，
    传 host_key 时调用方可按需放宽。
    """
    log = logger or _noop_logger()
    part = out_path + ".part"
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            r = _ssh_exec_pipe_to_file(_ensure_alive(client, host_key), cmd, part,
                                       timeout=timeout,
                                       label=label, resume=False,
                                       rate_kbps=rate_kbps, tee_writer=tee_writer,
                                       append_from=append_from)
            if r.get("rc") != 0:
                raise RuntimeError(_tar_fail_msg(
                    "远程打包", r.get("rc") or -1, "", cmd))
            os.replace(part, out_path)
            if attempt > 1:
                log.info("[%s] 传输重试成功（第 %s 次）", label, attempt)
            return r
        except Exception as e:                # noqa: BLE001 - 传输重试
            last_err = e
            try:
                if os.path.exists(part):
                    os.unlink(part)
            except OSError:
                pass
            if attempt < attempts and _is_transient(e):
                backoff = min(2 ** attempt, 10)
                log.warning("[%s] 传输中断（第 %s/%s 次），%ss 后重试: %s",
                            label, attempt, attempts, backoff, str(e)[:140])
                time.sleep(backoff)
                continue
            raise
    raise last_err


def _match_excludes(rel: str, excludes) -> bool:
    """判断相对路径是否命中排除规则。

    规则语义（与前端提示一致）：
      - ``*.log``      —— fnmatch 匹配，``*`` 可跨目录（子目录里的 .log 也会命中）
      - ``__pycache__``—— 不含通配符的名称，路径中**任一段**等于它即命中
    """
    rel = (rel or "").replace("\\", "/")
    for pat in (excludes or []):
        pat = (pat or "").strip().replace("\\", "/")
        if not pat:
            continue
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
            return True
        if "/" not in pat and "*" not in pat and "?" not in pat:
            if pat in rel.split("/"):
                return True
    return False


# ---------------------------------------------------------------------------
# 海量小文件：多级并发索引（2026-11-28）
#
# 原实现是「一次 os.walk / 一条远端 find」串行遍历整棵树，且远端 timeout=30s：
#   - 几十万小文件时必然超时 → 返回 None → 增量退化成全量（真缺陷）；
#   - 单通道遍历，SSH 往返与 stat 串行，TB 级目录树要跑很久。
# 现在改为「一级分片 + 并发遍历」：先拿一级子目录，再按分片并行 walk/find，
# 分片独立超时，任何一个分片失败只丢该分片（如实记录，不静默全量）。
# ---------------------------------------------------------------------------

# 远端索引超时：按分片计（默认 1800s，可用任务 extra.file_index_timeout 覆盖）
FILE_INDEX_TIMEOUT = 1800


def _index_workers(workers=None) -> int:
    """索引并发度：显式 > 客户端资源上限 max_parallel > 默认 4。"""
    try:
        n = int(workers or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        return max(1, min(n, 32))
    try:
        from core import client_guard as _cg
        cap = int(_cg.current().get("file_index_workers") or 1)
    except Exception:  # noqa: BLE001
        cap = 1
    # 默认串行：2026-11-28 实测 9600/12000 文件在本地与千兆链路上，
    # 8 路并发比串行**慢 2~4 倍**（stat 不是瓶颈，线程与 SSH 建连开销占主导）。
    # 只有超大目录树（几十万级）或高延迟链路才应显式开并发。
    return max(1, min(cap, 8))


def _walk_shard_local(root: str, excludes=None,
                      top_base: str = "") -> Dict[str, Tuple[int, int]]:
    """遍历一个分片（用 os.scandir，比 os.stat 快）。

    ``top_base`` 是**总根**：相对路径必须相对总根计算，否则子目录内同名文件
    会互相覆盖（9600 个文件只剩 2400 个，2026-11-28 实测踩到）。
    """
    out: Dict[str, Tuple[int, int]] = {}
    base = (top_base or root).rstrip("/") or "/"
    stack = [root]          # 从**分片根**开始遍历（相对路径用 top_base 算）
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for ent in it:
                    try:
                        if ent.is_dir(follow_symlinks=False):
                            stack.append(ent.path)
                            continue
                        if not ent.is_file(follow_symlinks=False):
                            continue
                        rel = os.path.relpath(ent.path, base).replace("\\", "/")
                        if _match_excludes(rel, excludes):
                            continue
                        st = ent.stat(follow_symlinks=False)
                        out[rel] = (st.st_size, int(st.st_mtime))
                    except OSError:
                        continue
        except OSError:
            continue
    return out


def _get_local_file_list(base_path: str, excludes=None,
                         workers=None) -> Dict[str, Tuple[int, int]]:
    """获取本地路径的文件列表 {相对路径: (大小, mtime)}。

    base_path 可以是目录（递归）或**单个文件**（返回 {文件名: (大小, mtime)}）。
    excludes 必须与打包时使用同一套规则：快照即"归档里到底有什么"，
    否则会出现"包里没有、快照却记着"的假一致，恢复时静默缺文件。

    目录会按一级子目录**分片并发**遍历（海量小文件下 stat 是瓶颈）。
    """
    result: Dict[str, Tuple[int, int]] = {}
    if os.path.isfile(base_path):
        if not _match_excludes(os.path.basename(base_path), excludes):
            try:
                st = os.stat(base_path)
                result[os.path.basename(base_path)] = (st.st_size, int(st.st_mtime))
            except OSError:
                pass
        return result
    if not os.path.isdir(base_path):
        return result
    n = _index_workers(workers)
    if n <= 1:
        return _walk_shard_local(base_path, excludes, base_path)
    try:
        tops = [e.path for e in os.scandir(base_path)
                if e.is_dir(follow_symlinks=False)]
    except OSError:
        return result
    # 一级子目录数少时并发没有意义（线程开销 > 收益）
    if len(tops) < 2:
        return _walk_shard_local(base_path, excludes, base_path)
    from concurrent.futures import ThreadPoolExecutor
    # 根目录直属文件先单独收集（分片只覆盖子目录）
    try:
        for e in os.scandir(base_path):
            if e.is_file(follow_symlinks=False):
                rel = e.name
                if not _match_excludes(rel, excludes):
                    st = e.stat(follow_symlinks=False)
                    result[rel] = (st.st_size, int(st.st_mtime))
    except OSError:
        pass
    with ThreadPoolExecutor(max_workers=min(n, len(tops))) as pool:
        for part in pool.map(
                lambda p: _walk_shard_local(p, excludes, base_path), tops):
            result.update(part)
    return result


def _get_remote_file_list(client, remote_path: str, excludes=None,
                          host_info: dict = None,
                          workers=None) -> Optional[Dict[str, Tuple[int, int]]]:
    """通过 SSH 获取远程文件列表（目录递归 / 单文件返回其自身）。

    目录走**一级分片并发**：先 `find -maxdepth 1 -type d` 拿一级子目录，
    再对每个子树并行 find（每片独立连接与超时）。分片失败只丢该分片并在
    日志里告警，不静默退化成"全量备份"。
    """
    import time as _t
    q = shlex.quote(remote_path)
    # 单文件 / 非目录：保持单条命令
    probe = (
        f'if [ -d {q} ]; then echo DIR; '
        f'elif [ -f {q} ]; then find {q} -maxdepth 0 -type f '
        f'-printf "%f\\t%s\\t%T@\\n" 2>/dev/null; fi; true')
    out, _err, rc = _ssh_exec(client, probe, timeout=60)
    if rc not in (0, 1):
        return None
    txt = (out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or ""))
    if "DIR" not in txt.split("\n")[0]:
        result = {}
        for line in txt.splitlines():
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                result[parts[0]] = (int(parts[1]), int(float(parts[2])))
            except (TypeError, ValueError):
                continue
        return result

    timeout = FILE_INDEX_TIMEOUT
    try:
        from core import client_guard as _cg2
        cfg = _cg2.current()
    except Exception:  # noqa: BLE001
        cfg = {}
    n = _index_workers(workers or cfg.get("file_index_workers"))
    fmt = 'find "$1" -type f -printf "%P\\t%s\\t%T@\\n" 2>/dev/null'

    from core import remote_dump as _rd

    def _run_find(sub: str) -> tuple:
        """在一个分片目录里 find。

        并发必须**每分片一条连接**：paramiko 的 Client 不是线程安全的，
        同一连接上并发 exec_command 会抛异常（2026-11-28 实测）。
        没有 host_info（拿不到凭据）时退化为单连接串行，只保正确性。
        """
        cmd = (
            'cd {root} && find {sub} -type f '
            '-printf "%p\\t%s\\t%T@\\n" 2>/dev/null; true'
        ).format(root=q, sub=shlex.quote(sub))
        conn = None
        use = client
        if host_info:
            try:
                conn = _rd._connect(host_info)
                use = conn
            except Exception:  # noqa: BLE001 - 连不上就退回共享连接
                conn = None
                use = client
        try:
            try:
                o, _e, r = _ssh_exec(use, cmd, timeout=timeout)
            except Exception as _ex:  # noqa: BLE001 - 分片失败只丢该分片
                logging.getLogger(__name__).warning(
                    "[file] 索引分片 %s 失败: %s", sub, str(_ex)[:160])
                return None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        if r not in (0, 1, None):
            return None
        return (o.decode("utf-8", "replace") if isinstance(o, bytes)
                else str(o or ""))

    if n <= 1:
        body = _run_find(".")
        if body is None:
            return None
        return _parse_find_output(body, excludes)

    # 一级子目录（分片），根目录直属文件单独一次
    tops_cmd = ('cd {root} && find . -maxdepth 1 -mindepth 1 -type d '
                '-printf "%f\\n" 2>/dev/null; true').format(root=q)
    o, _e, rc2 = _ssh_exec(client, tops_cmd, timeout=120)
    body = (o.decode("utf-8", "replace") if isinstance(o, bytes) else str(o or ""))
    subs = [x.strip() for x in body.splitlines() if x.strip()]
    result: Dict[str, Tuple[int, int]] = {}
    root_files = _run_find(".")
    if root_files:
        for rel, meta in _parse_find_output(root_files, excludes,
                                            only_depth1=True).items():
            result[rel] = meta
    if not subs:
        return result
    from concurrent.futures import ThreadPoolExecutor
    if not host_info:
        n = 1          # 无凭据 → 只能单连接串行，避免并发 exec_command 异常
    failed = 0
    retry = []
    with ThreadPoolExecutor(max_workers=min(n, len(subs))) as pool:
        for sub, part in zip(subs, pool.map(_run_find, subs)):
            if part is None:
                retry.append(sub)
                continue
            result.update(_parse_find_output(part, excludes))
    # 失败分片串行重试一次：并发建连可能被服务端 MaxStartups 拒绝，
    # 丢分片会让「该分片文件」被当成新增（甚至误判删除），必须补回来。
    for sub in retry:
        part = _run_find(sub)
        if part is None:
            failed += 1
            continue
        result.update(_parse_find_output(part, excludes))
    if failed:
        logging.getLogger(__name__).warning(
            "[file] 索引分片失败 %d/%d（该分片文件未纳入本次增量判断）",
            failed, len(subs))
    return result


def _parse_find_output(body: str, excludes=None,
                       only_depth1: bool = False) -> Dict[str, Tuple[int, int]]:
    """解析 `find -printf "%p\\t%s\\t%T@"` 输出。

    only_depth1：只保留根目录直属文件（用于根直属文件那一趟，避免与分片重复）。
    """
    out: Dict[str, Tuple[int, int]] = {}
    for line in (body or "").splitlines():
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 3:
            continue
        rel = parts[0]
        if rel.startswith("./"):
            rel = rel[2:]
        if only_depth1 and "/" in rel:
            continue
        if _match_excludes(rel, excludes):
            continue
        try:
            out[rel] = (int(parts[1]), int(float(parts[2])))
        except (TypeError, ValueError):
            continue
    return out

# ---------- 源路径探测 / 打包命令构造 ----------
#
# 源路径既可能是目录，也可能是**单个文件**（前端是"源路径（每行一个）"）。
# 早先实现一律按目录处理（`cd <路径> && tar -C <路径> -czf - .`）：把文件当目录
# 会得到 `tar: xxx: Not a directory`，而这个错误又被命令里的 `2>/dev/null` 吞掉，
# 最终上报成「源打包失败: 」（冒号后一片空白）——用户完全无法排查。
# 现在的做法：先真实探测每个路径的类型，再按类型生成命令；探不到就明确报错。

SRC_KIND_DIR = "dir"
SRC_KIND_FILE = "file"

_KIND_LABEL = {"dir": "目录", "file": "文件", "other": "特殊文件（不支持）",
               "missing": "不存在"}


def _probe_local_paths(paths: List[str]) -> Dict[str, str]:
    kinds = {}
    for p in paths:
        if os.path.isdir(p):
            kinds[p] = SRC_KIND_DIR
        elif os.path.isfile(p):
            kinds[p] = SRC_KIND_FILE
        elif os.path.exists(p):
            kinds[p] = "other"
        else:
            kinds[p] = "missing"
    return kinds


def _probe_remote_paths(client, paths: List[str]) -> Dict[str, str]:
    """一次 SSH 往返探测所有远程路径的类型（D=目录 F=文件 O=特殊 M=不存在）。"""
    if not paths:
        return {}
    loop = " ".join(shlex.quote(p) for p in paths)
    cmd = (
        "for p in %s; do "
        'if [ -d "$p" ]; then k=D; '
        'elif [ -f "$p" ]; then k=F; '
        'elif [ -e "$p" ]; then k=O; else k=M; fi; '
        "printf '%%s\\t%%s\\n' \"$k\" \"$p\"; done" % loop
    )
    out, err, rc = _ssh_exec(client, cmd, timeout=30)
    if rc != 0 and not (out or "").strip():
        raise RuntimeError(
            "探测源路径失败(rc=%d): %s" % (rc, (err or "").strip() or "无 stderr 输出"))
    mapping = {"D": SRC_KIND_DIR, "F": SRC_KIND_FILE, "O": "other", "M": "missing"}
    kinds = {p: "missing" for p in paths}
    for line in (out or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        kinds[parts[1]] = mapping.get(parts[0].strip(), "missing")
    return kinds


def _kind_desc(kinds: Dict[str, str]) -> str:
    return "、".join("%s（%s）" % (p, _KIND_LABEL.get(k, k)) for p, k in kinds.items())


def _tar_fail_msg(stage: str, rc: int, err, cmd: str, extra: str = "") -> str:
    """打包/解包失败的**真实**原因：退出码 + stderr（含磁盘/权限等）+ 实际命令。

    stderr 为空时不再输出空白原因，而是明确说明命令没有给出错误信息，
    避免再次出现「源打包失败: 」这种无法排查的消息。
    """
    e = err or ""
    if isinstance(e, bytes):
        e = e.decode("utf-8", "replace")
    e = e.strip()
    if not e:
        e = ("命令未输出任何错误信息（rc=%d），请检查路径权限、"
             "目标端磁盘空间与 tar 是否可用" % rc)
    msg = "%s失败(rc=%d): %s" % (stage, rc, e[:400])
    if extra:
        msg += " | %s" % extra
    return "%s | 实际命令: %s" % (msg, cmd)


def _probe_remote_paths_windows(client, paths):
    """Windows 远端源路径探测：cmd `if exist` 判定目录/文件/不存在。

    探测是真实执行的（与 Linux 通道同一语义）：路径不存在直接报 missing，
    宁可失败得明明白白，也不打出一个空包冒充成功。
    """
    kinds = {}
    for p in paths:
        q = str(p).replace('"', "")
        out, _err, rc = _ssh_exec(
            client,
            'if exist "%s\\*" (echo DIR) else (if exist "%s" (echo FILE) '
            'else (echo MISSING))' % (q, q), timeout=30)
        text = (out or "").strip().upper()
        if text.endswith("DIR"):
            kinds[str(p)] = "dir"
        elif text.endswith("FILE"):
            kinds[str(p)] = "file"
        else:
            kinds[str(p)] = "missing"
    return kinds


def _build_tar_cmd(pairs, excludes=None, sparse: bool = True,
                   compress: bool = True) -> str:
    """按路径类型生成远程打包命令（GNU/BSD tar 通用）。

    - 目录：``-C <目录> .``（保持"备份目录内容"的既有语义）
    - 文件：``-C <父目录> <文件名>``（备份文件本身）
    多路径顺序拼接多个 -C。exclude 规则在这里真正生效——此前前端填的排除规则
    从未传给 tar，属于"界面有、实际不生效"的假功能。

    ``sparse=True`` 加 ``--sparse``：稀疏文件（大洞）按稀疏语义入归档，产物
    不被"展开成实占"撑大；远端 tar 不支持该选项时调用方会自动去掉重试。
    """
    _flag = "-czf" if compress else "-cf"
    parts = ["tar", "--sparse", _flag, "-"] if sparse else ["tar", _flag, "-"]
    for ex in (excludes or []):
        ex = (ex or "").strip()
        if ex:
            parts.append("--exclude=%s" % ex)
    for path, kind in pairs:
        p = (path or "").rstrip("/") or "/"
        if kind == SRC_KIND_DIR:
            parts += ["-C", path, "."]
        else:
            parts += ["-C", os.path.dirname(p) or "/", os.path.basename(p)]
    return " ".join(shlex.quote(p) for p in parts)


# --------------------------------------------------------------------------- #
# 多源路径统一布局（2026-11-26 修复）
#
# 旧实现把「第一个源路径」当成唯一基准：快照/清单只扫 pairs[0]，增量打包也用
# pairs[0] 做 -C 基准；多个源路径时第二个源的文件既不进快照、也永远不参与增量，
# 而且全量归档里两个源都用 ``-C <目录> .`` 打成 ``./…`` —— 同名文件互相覆盖，
# 恢复出来只剩一个源的内容。用户反馈「多写两个源路径就不行」即此。
#
# 现统一为：单源保持历史布局（内容落在归档根，零行为变化）；多源时每个源用
# 「去掉首个 / 的绝对路径」作前缀（``/log`` → ``log/…``、``/etc/my.cnf`` →
# ``etc/my.cnf``），与本地→远程通道（``tar -C / -T``）一致。快照键、归档成员名、
# 删除清单三者严格同构，全量/增量/恢复/镜像备份才能闭环。
# --------------------------------------------------------------------------- #

def _norm_src_path(path) -> str:
    p = str(path or "").strip().replace("\\", "/").rstrip("/")
    return p or "/"


def _src_entries(pairs) -> List[dict]:
    """[(路径, 'dir'|'file')] → 归档条目 [{path, kind, prefix}]。"""
    entries, used = [], set()
    multi = len(pairs) > 1
    for path, kind in pairs:
        p = _norm_src_path(path)
        pref = ""
        if multi:
            if p == "/":
                raise ValueError(
                    "多源路径不支持根目录 /（会与其他源的文件互相覆盖）："
                    "请改为具体子目录（如 /log、/etc）")
            pref = p.lstrip("/")
            base, n = pref, 1
            while pref in used:            # 极端：/a 与 a/ 归一后同前缀
                n += 1
                pref = "%s__%d" % (base, n)
            used.add(pref)
        entries.append({"path": p, "kind": kind, "prefix": pref})
    return entries


def _entry_key(entry: dict, rel: str) -> str:
    """条目内相对路径 → 归档唯一键（快照键 == 归档成员名）。"""
    rel = str(rel or "").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    pref = (entry.get("prefix") or "").strip("/")
    if entry.get("kind") == SRC_KIND_FILE:
        return pref or rel
    return ("%s/%s" % (pref, rel)) if pref else rel


def _snapshot_layout(entries) -> str:
    """快照键布局指纹：布局变化时旧快照不可作为增量基准（键不同构）。"""
    if len(entries) > 1:
        return "v2multi:" + "|".join((e.get("prefix") or "") for e in entries)
    return "legacy"


def _build_tar_cmd_entries(entries, excludes=None, sparse: bool = True, compress: bool = True) -> str:
    """多源打包命令：``tar -C / <前缀1> <前缀2> …``（成员名带源前缀，互不覆盖）。"""
    _flag = "-czf" if compress else "-cf"
    parts = ["tar", "--sparse", _flag, "-"] if sparse else ["tar", _flag, "-"]
    for ex in (excludes or []):
        ex = (ex or "").strip()
        if ex:
            parts.append("--exclude=%s" % ex)
    parts += ["-C", "/"]
    for e in entries:
        pref = (e.get("prefix") or "").strip("/")
        if pref:
            parts.append(pref)
    return " ".join(shlex.quote(p) for p in parts)


class FileBackupEngine(BackupEngine):
    db_type = "file"
    display_name = "文件/目录备份"
    required_clients = []  # 标准库 + 可选 paramiko

    def __init__(self, task: dict, storage_root: str, logger=None):
        super().__init__(task, storage_root, logger)
        # 快照命名空间（设计文档 R4）：
        #   ""   —— 普通调度任务，沿用历史布局 file_snapshots/<md5>/
        #   "rt" —— 准 CDP 实时任务，落在 file_snapshots/rt/<md5>/
        # 实时捕获频率远高于普通增量，两者共用基准会互相污染，必须隔离。
        self.snapshot_namespace: str = ""
        # 源端去重本轮统计（_tar_remote_to_local_dedup 写入，消息透出后清零）
        self._dedup_stats = None
        # 流式直采入池的快照（_pull_stream_with_pool 写入，backup() 透出到记录）
        self._pool_snap = None
        self._pool_target = None

    @staticmethod
    def _unique_archive_path(out_dir: str, stem: str, kind: str,
                             suffix: str = ".tar.gz") -> str:
        """产物名唯一化：同一秒内多次备份不能互相覆盖。

        ``_timestamp()`` 只到秒，而「连续两次立即备份」/「全量+增量连着跑」完全
        可能落在同一秒——重名时后一次直接覆盖前一次的产物（恢复链少一层，
        数据静默丢失）。重名时追加序号：``<ts>__<task>_2__inc.tar.gz``。
        """
        cand = os.path.join(out_dir, "%s__%s%s" % (stem, kind, suffix))
        n = 1
        while (os.path.exists(cand) or os.path.exists(cand + ".zst")
               or os.path.exists(cand + ".gz")):
            n += 1
            cand = os.path.join(out_dir, "%s_%d__%s%s" % (stem, n, kind, suffix))
        return cand

    @staticmethod
    def _clean_path(path: str) -> str:
        """清理前端可能带上的 '本地 : ' / '远程 : ' 显示前缀，返回干净路径。"""
        if not path:
            return path
        path = path.strip()
        for prefix in ("本地 :", "本地:", "远程 :", "远程:"):
            if path.startswith(prefix):
                path = path[len(prefix):].strip()
                break
        return path

    def _source_paths(self) -> List[str]:
        """返回源路径列表（自动清理显示前缀）。"""
        raw = self.extra.get("source_paths", []) or []
        return [self._clean_path(p) for p in raw if p and self._clean_path(p)]

    def _excludes(self) -> List[str]:
        return self.extra.get("exclude_patterns", [])

    def _parse_target(self) -> dict:
        """解析目标信息。返回 {"type": "local|remote", "path": "...", "host": "..."}"""
        return {
            "type": self.extra.get("target_type", "local"),
            "path": self._clean_path(self.extra.get("target_path", "")),
            "host": self._resolve_host_ref(self.extra.get("target_host", "")),
        }

    def _parse_source(self) -> dict:
        """解析源信息。"""
        return {
            "type": self.extra.get("source_type", "local"),
            "paths": self._source_paths(),
            "host": self._resolve_host_ref(self.extra.get("source_host", "")),
        }

    @staticmethod
    def _resolve_host_ref(ref) -> str:
        """主机引用归一：前端下拉传纳管主机 id（纯数字）→ 查库拼成
        "user@hostname:port" host_key（_get_ssh_client 按 host_key 自动查密码）。
        已是 host_key 字符串 / 主机名 / 空值原样返回，行为不变。"""
        s = str(ref or "").strip()
        if not s or "@" in s:
            return s
        if s.isdigit():
            try:
                from core import ssh_hosts
                h = ssh_hosts.get_host(int(s), include_secret=True)
                if h:
                    return "%s@%s:%s" % (h.get("username"), h.get("hostname"),
                                         h.get("port") or 22)
            except Exception:
                pass
        return s

    def _resolve_src_pairs(self, src: dict) -> List[Tuple[str, str]]:
        """探测源路径类型（带缓存），返回 [(路径, 'dir'|'file')]。

        探测是**真实执行**的（远程走一次 SSH `-d/-f` 判定），任何路径不存在或类型
        不支持都直接报错：宁可失败得明明白白，也不打出一个空包冒充成功。
        """
        paths = list(src.get("paths") or [])
        src_type = src.get("type")
        key = (src_type, tuple(paths), src.get("host"))
        cache = getattr(self, "_src_pairs_cache", None)
        if cache and cache[0] == key:
            return cache[1]

        where = "备份平台本机" if src_type == "local" else ("主机 %s" % src.get("host"))
        if src_type == "local":
            kinds = _probe_local_paths(paths)
        elif self._ssh_host_is_windows(src.get("host") or ""):
            kinds = _probe_remote_paths_windows(
                _ensure_alive(_get_ssh_client(src["host"]),
                              src.get("host") or ""), paths)
        else:
            kinds = _probe_remote_paths(
                _ensure_alive(_get_ssh_client(src["host"]),
                              src.get("host") or ""), paths)

        bad = {p: k for p, k in kinds.items() if k in ("missing", "other")}
        if bad:
            raise RuntimeError(
                "%s 上不可用的源路径: %s。请修正任务里的源路径"
                "（每行一个，目录或单个文件均可）" % (where, _kind_desc(bad)))

        pairs = [(p, kinds[p]) for p in paths]
        self.logger.info("[%s] 源路径判定(%s): %s", self.task_name, where,
                         "，".join("%s=%s" % (p, k) for p, k in pairs))
        self._src_pairs_cache = (key, pairs)
        return pairs

    # ---------------- 备份主流程 ----------------

    def _backup_block(self, backup_type: BackupType) -> BackupResult:
        """块级备份（内容定义分块 + 去重 + 增量）。

        与 tar 流的区别：tar 每次整包重传、无法只恢复单个文件的变化块；
        块级把成员逐个入库，增量只写变化块，恢复按清单精确重建。
        """
        from core import block_plugins as _bp
        t0 = time.time()
        btype = ("incremental" if backup_type == BackupType.INCREMENTAL
                 else "full")
        try:
            res = _bp.run_via_plugin("block_file", self.task, btype)
        except Exception as exc:            # noqa: BLE001
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                duration_sec=round(time.time() - t0, 2),
                message="块级备份失败: %s" % (str(exc) or type(exc).__name__))
        ok = bool(res.get("ok"))
        # 产物标识：块级作业不是单个文件，用伪协议登记，恢复侧按 job 还原
        artifact = "block://job/%s" % res.get("job_id")
        return BackupResult(
            success=ok,
            status=BackupStatus.SUCCESS if ok else BackupStatus.FAILED,
            backup_path=artifact,
            size_bytes=int(res.get("comp_bytes") or 0),
            original_size_bytes=int(res.get("total_bytes") or 0),
            compress_algo="cdc-block",
            duration_sec=round(time.time() - t0, 2),
            message=("%s（作业 序号 %s，%s 级；成员 %s，新增块 %s，复用块 %s）"
                     % (res.get("message") or "", res.get("job_id"),
                        res.get("level"), res.get("members"),
                        res.get("new_blocks"), res.get("reused_blocks"))))

    def backup(self, backup_type: BackupType) -> BackupResult:
        if self.task.get("demo_only"):
            return self._simulate_backup(backup_type, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_backup(backup_type, "DEMO_MODE=on 强制仿真")

        # 块级引擎（extra_options.backup_engine=block / cdc-block）：
        # 显式开关才生效，不改变既有 tar 行为
        try:
            from core import block_plugins as _bp
            if _bp.uses_block_engine(self.task):
                return self._backup_block(backup_type)
        except Exception as exc:            # noqa: BLE001
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="块级备份初始化失败: %s" % (str(exc)[:300]))

        src = self._parse_source()
        dst = self._parse_target()

        t0 = time.time()

        # 打包/传输过程中的异常统一收敛成"失败结果 + 真实原因"：
        # 抛到上层只会显示成笼统的"执行异常"，而真实原因（tar 的 stderr、
        # 磁盘写满、权限拒绝等）恰恰是用户唯一能据以排查的信息。
        try:
            if backup_type == BackupType.INCREMENTAL:
                result = self._incremental_transfer(src, dst)
            else:
                result = self._full_transfer(src, dst)
        except Exception as e:
            # 用户手动停止（协作式取消）：如实标记，不再冠以"失败"
            from core import cancel as _cancel_mod
            if isinstance(e, _cancel_mod.CancelledError):
                return BackupResult(
                    success=False, status=BackupStatus.CANCELLED,
                    duration_sec=round(time.time() - t0, 2),
                    message="任务已被用户手动停止（断点已保留，重新发起将从断点续传）")
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                duration_sec=round(time.time() - t0, 2),
                message="文件备份失败: %s" % (str(e) or type(e).__name__))

        duration = round(time.time() - t0, 2)
        result.duration_sec = duration

        # 流式直采结果透出（调度器据此写 backup_records.remote_copies，
        # 本地产物缺失时恢复流程会自动从池里回取，见 _materialize_from_remote_storage）
        if result.success and getattr(self, "_pool_snap", None):
            _snap = self._pool_snap
            _file = (_snap.get("files") or [{}])[0]
            result.pool_copy = {
                "target_id": getattr(self, "_pool_target_id", None),
                "target_name": getattr(self, "_pool_target", "") or "",
                "object_key": getattr(self, "_pool_key", "") or "",
                "snapshot_id": _snap.get("id"),
                "logical_bytes": int(_snap.get("logical_bytes") or 0),
                "new_bytes": int(_snap.get("new_bytes") or 0),
                "sha256": _file.get("sha256") or "",
            }
            result.message = "%s已直采入去重池「%s」（新块 %s，逻辑 %s）" % (
                (result.message + "；") if result.message else "",
                result.pool_copy["target_name"],
                db.human_size(result.pool_copy["new_bytes"]),
                db.human_size(result.pool_copy["logical_bytes"]))

        # 镜像备份模式（对标 AXUS「镜像备份/快速恢复/紧急使用」）：
        # 在既有打包+快照链路之上，把产物解包为与源一致的目录树，并合并到
        # mirror_latest 视图（可直接复制/挂载即恢复）。开关失败安全。
        if (self.extra.get("file_mirror") and result.success
                and getattr(result, "backup_path", None)
                and os.path.isfile(result.backup_path)):
            try:
                _dst = self._parse_target()
                _out_dir = (_dst.get("path")
                            if _dst.get("type") == "local" and _dst.get("path")
                            else self._output_dir())
                result = self._mirror_postprocess(result, _out_dir, backup_type)
            except Exception as me:  # noqa: BLE001 —— 镜像化失败保留原 tar 产物
                self.logger.warning("[%s] 镜像化失败(保留 tar 产物): %s",
                                    self.task_name, me)

        # 落盘后统一后处理：存储池加密(§2.6) + 全局重删(§2.4)，均失败安全
        self._post_process(result)
        return result

    def _dedup_cycle_id(self) -> str | None:
        """完整备份周期 ID：以本任务最近一次成功的全量备份为界。

        extra.dedup_scope="cycle" 时启用：同一周期内复用文件库，一旦产生
        新的全量基线即切换新周期，跨周期绝不复用旧字节（提升数据安全）。
        默认 "global" 保持既有全局共享语义，存量任务零行为变化。
        """
        if (self.extra.get("dedup_scope") or "global") != "cycle":
            return None
        try:
            r = db.query_one(
                "SELECT id FROM backup_records WHERE task_id=? "
                "AND backup_type='full' AND status='success' "
                "ORDER BY id DESC LIMIT 1", (self.task_id,))
            return "c%s" % ((r or {}).get("id") or 0)
        except Exception:
            return "c0"

    def _mirror_postprocess(self, result: BackupResult, out_dir: str,
                            backup_type: BackupType) -> BackupResult:
        """把 tar 产物镜像化为目录树（源结构一致）并合并 mirror_latest。

        - 全量：解包到 mirror_full_<ts>/；增量：解包到 mirror_inc_<ts>/
          （仅变化文件，相对路径与源一致——复制该目录覆盖回源即增量恢复）；
        - mirror_latest/：始终维护与源一致的最新视图（增量应用 .deleted.txt），
          供「紧急挂载直接使用」；
        - 产物 backup_path 改指本次镜像目录；message 附 latest 路径。
        """
        kind = "full" if backup_type != BackupType.INCREMENTAL else "inc"
        ts = self._timestamp()
        out_dir = out_dir or self._output_dir()
        mirror_dir = os.path.join(out_dir, f"mirror_{kind}_{ts}")
        os.makedirs(mirror_dir, exist_ok=True)
        # 产物可能已被二次压缩（.tar.gz.zst，zstd 管道压缩），先还原为 tar
        src_arch = result.backup_path
        tmp_tar = None
        try:
            if src_arch.endswith(".zst"):
                import zstandard
                tmp_tar = src_arch + ".tmp.tar"
                dctx = zstandard.ZstdDecompressor()
                with open(src_arch, "rb") as fi, open(tmp_tar, "wb") as fo:
                    dctx.copy_stream(fi, fo)
                src_arch = tmp_tar
            with tarfile.open(src_arch, "r:*") as tf:
                tf.extractall(mirror_dir)  # noqa: S202 —— 平台自产归档，非不可信输入
        finally:
            if tmp_tar and os.path.exists(tmp_tar):
                try:
                    os.remove(tmp_tar)
                except OSError:
                    pass
        # 计算镜像树大小与文件数
        n_files, total = 0, 0
        for root, _dirs, files in os.walk(mirror_dir):
            for f in files:
                p = os.path.join(root, f)
                try:
                    total += os.path.getsize(p)
                    n_files += 1
                except OSError:
                    pass

        # 合并到 latest 视图
        latest = os.path.join(out_dir, "mirror_latest")
        os.makedirs(latest, exist_ok=True)
        for root, _dirs, files in os.walk(mirror_dir):
            rel = os.path.relpath(root, mirror_dir)
            dst_root = latest if rel == "." else os.path.join(latest, rel)
            os.makedirs(dst_root, exist_ok=True)
            for f in files:
                if f == ".deleted.txt":
                    continue
                srcp = os.path.join(root, f)
                shutil.copy2(srcp, os.path.join(dst_root, f))
        # 增量：应用删除清单，保持 latest 与源一致
        del_man = os.path.join(mirror_dir, ".deleted.txt")
        if os.path.isfile(del_man):
            with open(del_man, encoding="utf-8", errors="replace") as df:
                for line in df:
                    relp = line.strip().lstrip("/")
                    if not relp:
                        continue
                    victim = os.path.join(latest, relp)
                    if os.path.isfile(victim):
                        try:
                            os.remove(victim)
                        except OSError:
                            pass

        # 清单「全备和增量备份目录夹都和源完全一致」：
        # 默认 mirror_inc_ 是稀疏变化集（复制该目录即增量恢复）；
        # 开启 mirror_full_tree 后把 latest 完整视图复制为本次增量目录，
        # 稀疏集另存 mirror_inc_changes_<ts>/ 供快速恢复。
        full_tree_note = ""
        if (self.extra.get("mirror_full_tree")
                and backup_type == BackupType.INCREMENTAL):
            changes = os.path.join(out_dir, "mirror_inc_changes_%s" % ts)
            try:
                os.rename(mirror_dir, changes)
                shutil.copytree(latest, mirror_dir, dirs_exist_ok=True)
                total, n_files = 0, 0
                for root, _dirs, files in os.walk(mirror_dir):
                    for f in files:
                        try:
                            total += os.path.getsize(os.path.join(root, f))
                            n_files += 1
                        except OSError:
                            pass
                full_tree_note = (" | 增量完整树: 与源一致"
                                 "（稀疏变化集: %s）" % os.path.basename(changes))
            except Exception as e:
                self.logger.warning("[%s] 增量完整树生成失败，保留稀疏目录: %s",
                                    self.task_name, e)

        result.backup_path = mirror_dir
        result.size_bytes = total
        result.checksum = ""
        base_msg = (result.message or "").split(" | ")[0]
        result.message = (f"{base_msg} | 镜像模式: {n_files} 文件 "
                          f"{db.human_size(total)}（目录树与源一致，可复制/挂载即恢复）"
                          f" | 最新视图: {latest}")
        result.message += full_tree_note
        self.logger.info("[%s] 镜像化完成: %s（latest=%s）",
                         self.task_name, mirror_dir, latest)
        return result

    def _post_process(self, result: BackupResult) -> None:
        """落盘后统一后处理：存储池加密 → 全局重删。任一环节失败不影响主流程。"""
        self._apply_pool_encryption(result)
        self._apply_global_dedup(result)

    def _apply_pool_encryption(self, result: BackupResult) -> None:
        """存储池加密（鼎甲迪备 §2.6 备份数据加密 / 防泄露）。

        仅当任务开启 encrypt_pool 且配置了主密钥(BACKUP_POOL_KEY)时加密；
        缺密钥或缺库则跳过（明文落盘并告警），绝不阻断备份。
        """
        try:
            if not self.extra.get("encrypt_pool"):
                return
            from core import crypto_pool as cp
            path = getattr(result, "backup_path", None)
            if not path or not isinstance(path, str) or not os.path.isfile(path):
                return
            if cp.is_encrypted(path):
                return  # 已加密，避免重复
            if not os.path.abspath(path).startswith(os.path.abspath(self.storage_root)):
                return
            r = cp.encrypt_file(path, algo=str(self.extra.get("encrypt_algo") or "aes"))
            if r.get("encrypted"):
                _algo_disp = "国密 SM4" if r.get("algo") == "sm4" else "AES-256"
                self.logger.info("[%s] 存储池加密完成（%s-GCM）: %s",
                                 self.task_name, _algo_disp,
                                 db.human_size(r["encrypted_bytes"]))
                if result.message:
                    result.message += f" | 已加密存储（{_algo_disp}-GCM）"
            else:
                self.logger.warning("[%s] 存储池加密跳过: %s",
                                    self.task_name, r.get("reason"))
        except Exception as e:  # 加密失败不影响备份主流程
            self.logger.warning("[%s] 存储池加密跳过: %s", self.task_name, e)

    def _apply_global_dedup(self, result: BackupResult) -> None:
        """对本次备份产物做全局切片重删（非阻塞、失败安全）。"""
        try:
            if getattr(self, "_dedup_stats", None):
                # 本轮已走源端去重通道：块级记账（.dedup_index 引用计数）在
                # 传输阶段完成，这里再做一次会重复计数
                self._dedup_stats = None
                return
            from core import global_dedup as gd
            path = getattr(result, "backup_path", None)
            if not path or not isinstance(path, str) or not os.path.isfile(path):
                return
            # 仅对本地产物重删；远端产物不在本机落盘，跳过
            if not os.path.abspath(path).startswith(os.path.abspath(self.storage_root)):
                return
            res = gd.dedup_file(path, task_id=self.task.get("id"), set_id=None)
            saved = int(res.get("saved_bytes") or 0)
            if saved > 0:
                # 把重删节省追加到结果提示（BackupResult 无 extra 字段，安全附加）
                self.logger.info("[%s] 全局重删节省 %s 字节",
                                 self.task_name, db.human_size(saved))
                if result.message:
                    result.message += f" | 全局重删节省 {db.human_size(saved)}"
        except Exception as e:  # 重删失败不影响备份主流程
            self.logger.warning("[%s] 全局重删跳过: %s", self.task_name, e)

    def _full_transfer(self, src: dict, dst: dict) -> BackupResult:
        """全量打包传输（原子写入，避免 Windows 防病毒/句柄锁导致空文件）。"""
        self.logger.info("[%s] 文件全量备份: %s -> %s", self.task_name, src, dst)

        src_type = src["type"]
        dst_type = dst["type"]
        paths = src["paths"]

        if not paths:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="未配置源路径(source_paths)",
            )

        # 先真实探测每个源路径的类型（目录/文件/不存在），再决定打包方式。
        # 绝不在"路径不存在"时默默打出空包——那会让备份显示成功却什么都没备份到。
        try:
            pairs = self._resolve_src_pairs(src)
        except RuntimeError as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="源路径检查未通过: %s" % (str(e) or type(e).__name__),
            )

        # 目标为本地且指定了路径时，归档直接落到用户配置的本地目录，方便查找
        if dst_type == "local" and dst.get("path"):
            out_dir = dst["path"]
            self.logger.info("[%s] 使用用户指定本地目标目录: %s", self.task_name, out_dir)
        else:
            out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        ts = self._timestamp()
        # 流式直采开启时传**未压缩 tar**：压缩流（gzip/zstd）丢前缀即损坏，
        # 无法从中间 tail 续传；压缩改由去重仓库按块做（块级 zstd），
        # 这样断点续传才能落在块边界上。
        _unc = self._stream_to_pool_enabled()
        archive_path = self._unique_archive_path(
            out_dir, "%s__%s" % (ts, self.task_name), "full",
            suffix=(".tar" if _unc else ".tar.gz"))

        # 快照必须等于"归档里真实有什么"：用与打包**同一套**排除规则，
        # 否则会出现"包里没有、快照却记着"的假一致，恢复时静默缺文件。
        # 多源路径：逐个源扫描并按归档前缀合并。旧实现只扫 pairs[0]，第二个源
        # 的文件永远进不了快照 → 增量永远不备它、恢复也漏（用户「多写两个源路径
        # 就不行」的根因之一）。
        entries = _src_entries(pairs)
        multi = len(entries) > 1
        base = entries[0]["path"] if entries else "/"
        sf = {}
        _win_hashes = None
        _win_scan_ok = False
        if src_type == "local":
            for ent in entries:
                raw = _get_local_file_list(ent["path"], self._excludes()) or {}
                for rel, meta in raw.items():
                    sf[_entry_key(ent, rel)] = meta
            _win_scan_ok = True
        elif self._ssh_host_is_windows(src.get("host") or ""):
            # Windows 通道：PowerShell Get-ChildItem / Get-FileHash 指纹清单。
            # 失败时 **不保存空快照**，否则下次增量会把「清单没拿到」误判成
            # 「文件全被删了」并在恢复时真去删文件。
            if multi:
                # win_file.scan_windows 只有单根语义：多源建基线必定漏源，
                # 宁可如实不建基线（增量回退全量），也不留一个错的增量基准。
                self.logger.warning(
                    "[%s] Windows 通道指纹清单只支持单源路径，当前 %d 个源："
                    "本次全量照常完成，但不建立增量基线（增量将如实回退全量）",
                    self.task_name, len(entries))
            else:
                try:
                    from core.engines import win_file as _wf
                    _ex = self.extra or {}
                    client = _ensure_alive(_get_ssh_client(src["host"]),
                                           src.get("host") or "")
                    sf, _win_hashes, _wmeta = _wf.scan_windows(
                        client, base, excludes=self._excludes(),
                        hash_mode=bool(_ex.get("win_hash_verify")),
                        max_files=int(_ex.get("win_max_files") or _wf.DEFAULT_MAX_FILES))
                    _win_scan_ok = True
                    if _wmeta.get("unreadable"):
                        self.logger.warning("[%s] Windows 有 %s 个目录无权限已跳过",
                                            self.task_name, _wmeta["unreadable"])
                except Exception as e:
                    self.logger.warning("[%s] Windows 指纹清单获取失败，本次全量不建立增量基线: %s",
                                        self.task_name, str(e) or type(e).__name__)
                    sf, _win_scan_ok = {}, False
        else:
            try:
                client = _ensure_alive(_get_ssh_client(src["host"]),
                                       src.get("host") or "")
                for ent in entries:
                    raw = _get_remote_file_list(client, ent["path"], self._excludes())
                    if raw is None:
                        raise RuntimeError("源 %s 文件清单获取失败" % ent["path"])
                    for rel, meta in raw.items():
                        sf[_entry_key(ent, rel)] = meta
                _win_scan_ok = True
            except Exception as e:
                self.logger.warning(
                    "[%s] 获取远程源文件列表失败（本次不建立增量基线，"
                    "下次增量会回退全量）: %s",
                    self.task_name, str(e) or type(e).__name__)

        # 根据源/目标组合选择打包器。本地源→本地目标走自管理(先进压缩)的
        # _tar_local；其余组合走原有原子写入包装（系统 tar 压缩）。
        # 多源时统一走「成员名带源前缀」的打包器，避免两个源在归档根互相覆盖。
        if src_type == "local" and dst_type == "local":
            if multi:
                self._tar_entries_local(entries, archive_path, self._excludes())
            else:
                self._tar_local(paths, archive_path, self._excludes())
        else:
            def _writer(tmp_path: str):
                if src_type == "local" and dst_type == "remote":
                    self._tar_local_to_remote(paths, dst, tmp_path)
                elif src_type == "remote" and dst_type == "local":
                    self._tar_remote_to_local(
                        src, tmp_path, entries=entries,
                        compress=not self._stream_to_pool_enabled())
                elif src_type == "remote" and dst_type == "remote":
                    self._tar_remote_to_remote(src, dst, tmp_path, entries=entries)
                else:
                    raise ValueError(f"不支持的源/目标组合: {src_type}->{dst_type}")
            self._atomic_write_archive(_writer, archive_path)

        final = self._final_archive_path(archive_path)
        size = os.path.getsize(final) if os.path.exists(final) else 0
        original = self._read_original_size(final)
        ratio = round(size / original, 6) if (original and size) else 0.0
        algo = self._resolve_compress_algo()
        checksum = db.sha256_file(final) if size > 0 else ""
        # 保存快照作为下次增量基准，并记录本次全量归档路径供恢复链使用。
        # Windows 通道现在有真实 PowerShell 指纹清单，只要清单获取成功就建立
        # 基线；失败（_win_scan_ok=False）时绝不保存空快照。
        if _win_scan_ok:
            self._save_snapshot(sf, full_path=final, hashes=_win_hashes,
                                layout=_snapshot_layout(entries))

        message = ("全量备份完成 | %s | %d 个源 | %s"
                   % (channel_label(src.get("host")), len(paths), db.human_size(size)))
        if multi:
            # 明确告知归档布局：多源按「去掉首个 / 的绝对路径」作前缀，
            # 恢复后得到同样层级的目录树（不再是两个源混在根目录）。
            message += " | 多源前缀: %s" % ", ".join(
                "%s/" % (e["prefix"] or "") for e in entries)
        ds_stats = getattr(self, "_dedup_stats", None)
        if ds_stats:
            if ds_stats.get("saved_bytes", 0) > 0:
                message += (" | 源端去重: 实传 %s / 逻辑 %s（节省 %s%%，"
                            "命中 %d 文件 / 拉取 %d 文件）" % (
                                db.human_size(ds_stats["transferred_bytes"]),
                                db.human_size(ds_stats["logical_bytes"]),
                                ds_stats["ratio_pct"],
                                ds_stats["hit_blocks"],
                                ds_stats["fetched_blocks"]))
            else:
                message += " | 源端去重: 首轮建立块库（本轮无节省，次轮起生效）"
        pull_note = getattr(self, "_pull_note", "")
        if pull_note:
            message += " | " + pull_note
            self._pull_note = ""
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=final, size_bytes=size,
            original_size_bytes=original, compress_algo=algo, compress_ratio=ratio,
            checksum=checksum,
            message=message,
        )

    # ---------- 增量快照 ----------

    def _snapshot_path(self, namespace: str = None) -> str:
        """返回该任务文件状态快照的存储路径（按源配置哈希，供同一源的多任务共享基准）。

        Args:
            namespace: 快照命名空间。``None`` 表示取实例默认
                :attr:`snapshot_namespace`；空串沿用历史布局
                ``file_snapshots/<md5>/``；非空（如 ``"rt"``）则落到
                ``file_snapshots/rt/<md5>/``，实现实时任务与普通任务的基准隔离。

        Returns:
            snapshot.json 的绝对路径（父目录已创建）。
        """
        ns = self.snapshot_namespace if namespace is None else (namespace or "")
        src_cfg = self._parse_source()
        key = json.dumps(src_cfg, sort_keys=True, ensure_ascii=False)
        h = hashlib.md5(key.encode("utf-8")).hexdigest()[:16]
        parts = [self.storage_root, "file_snapshots"]
        if ns:
            parts.append(str(ns))
        parts.append(h)
        base = os.path.join(*parts)
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, "snapshot.json")

    def _load_snapshot(self, namespace: str = None) -> Optional[Dict[str, Tuple[int, int]]]:
        """加载上次成功备份后保存的文件快照（兼容旧格式）。"""
        path = self._snapshot_path(namespace)
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            # 新格式 {"files": {...}, "last_full_path": "..."}
            files = data.get("files") if isinstance(data.get("files"), dict) else data
            if not isinstance(files, dict):
                return None
            return {k: (int(v[0]), int(v[1])) for k, v in files.items()}
        except Exception as e:
            self.logger.warning("[%s] 加载快照失败: %s", self.task_name, e)
            return None

    def _load_snapshot_meta(self, namespace: str = None) -> dict:
        """加载快照完整元数据，包括 last_full_path。"""
        path = self._snapshot_path(namespace)
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}
            if "files" in data:
                return data
            # 旧格式：只有 files，没有 meta
            return {"files": data}
        except Exception as e:
            self.logger.warning("[%s] 加载快照元数据失败: %s", self.task_name, e)
            return {}

    def _load_snapshot_hashes(self, namespace: str = None) -> dict:
        """读取精确模式保存的 SHA256 指纹（无则空字典）。"""
        meta = self._load_snapshot_meta(namespace)
        h = meta.get("hashes")
        return h if isinstance(h, dict) else {}

    def _save_snapshot(self, snapshot: Dict[str, Tuple[int, int]], full_path: str = None,
                       namespace: str = None, hashes: dict = None,
                       layout: str = None) -> None:
        """保存当前源文件状态快照，并在全量备份时记录对应的全量归档路径。"""
        path = self._snapshot_path(namespace)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            meta = self._load_snapshot_meta(namespace)
            meta["files"] = snapshot
            # 快照键布局（单源 legacy / 多源带前缀）：布局变了旧快照不可比，
            # 增量据此判断是否需要回退全量重建基线（绝不把旧键当"已删除"）。
            if layout:
                meta["layout"] = layout
            # 记下本次快照使用的排除规则：下次增量据此判断"规则是否变化"，
            # 避免把规则变化误当成大量文件被删除。
            meta["excludes"] = [str(x) for x in (self._excludes() or [])]
            # 精确模式（Windows Get-FileHash）指纹；关闭模式时清掉旧值，
            # 避免残留指纹参与后续比对造成误判。
            if hashes is not None:
                meta["hashes"] = hashes
            else:
                meta.pop("hashes", None)
            if full_path:
                meta["last_full_path"] = full_path
            with open(path, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False)
        except Exception as e:
            self.logger.warning("[%s] 保存快照失败: %s", self.task_name, e)

    def _diff_against_snapshot(self, sf: Dict[str, Tuple[int, int]], snapshot: Dict[str, Tuple[int, int]]) -> Tuple[List[str], List[str]]:
        """对比当前源文件列表与快照，返回 (changed, deleted)。"""
        changed, deleted = [], []
        for rel, (sz, mt) in sf.items():
            if rel not in snapshot:
                changed.append(rel)
            else:
                ssz, smt = snapshot[rel]
                if ssz != sz or abs(mt - smt) > MTIME_TOLERANCE:
                    changed.append(rel)
        for rel in snapshot:
            if rel not in sf:
                deleted.append(rel)
        return changed, deleted

    # ---------- 增量备份主流程 ----------

    def _incremental_transfer(self, src: dict, dst: dict) -> BackupResult:
        """增量备份：基于上次快照仅打包变化文件，不污染用户目标目录。"""
        self.logger.info("[%s] 文件增量备份: %s -> %s", self.task_name, src, dst)

        src_type = src["type"]
        dst_type = dst["type"]

        # 源路径真实探测（不存在/类型不支持直接失败，不做"空包成功"）
        try:
            pairs = self._resolve_src_pairs(src)
        except RuntimeError as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="源路径检查未通过: %s" % (str(e) or type(e).__name__))
        entries = _src_entries(pairs)
        multi = len(entries) > 1
        base = entries[0]["path"] if entries else "/"
        ex = self._excludes()

        # 1) 获取源文件列表（与打包同一套排除规则，保证"快照 == 归档里有什么"）
        #    多源：逐源扫描并按归档前缀合并；键 == 归档成员名，增量打包直接用。
        _win = src_type != "local" and self._ssh_host_is_windows(src.get("host") or "")
        _win_hashes = None
        keymap = {}          # 归档键 -> (源条目, 源内相对路径)
        if src_type == "local":
            sf = {}
            for ent in entries:
                for rel, meta in (_get_local_file_list(ent["path"], ex) or {}).items():
                    k = _entry_key(ent, rel)
                    sf[k] = meta
                    keymap[k] = (ent, rel)
        elif _win:
            if multi:
                self.logger.warning(
                    "[%s] Windows 通道增量只支持单源路径（当前 %d 个源），"
                    "本次回退全量（全量不建错误增量基线）", self.task_name, len(entries))
                return self._full_transfer(src, dst)
            from core.engines import win_file as _wf
            _ex = self.extra or {}
            try:
                client = _ensure_alive(_get_ssh_client(src["host"]),
                                       src.get("host") or "")
                sf, _win_hashes, _wmeta = _wf.scan_windows(
                    client, base, excludes=ex,
                    hash_mode=bool(_ex.get("win_hash_verify")),
                    max_files=int(_ex.get("win_max_files") or _wf.DEFAULT_MAX_FILES))
            except Exception as e:
                self.logger.warning("[%s] Windows 指纹清单获取失败，回退全量: %s",
                                    self.task_name, str(e) or type(e).__name__)
                return self._full_transfer(src, dst)
            keymap = {k: (entries[0], k) for k in sf}
        else:
            client = _ensure_alive(_get_ssh_client(src["host"]),
                                   src.get("host") or "")
            sf = {}
            for ent in entries:
                raw = _get_remote_file_list(client, ent["path"], ex)
                if raw is None:
                    self.logger.warning(
                        "[%s] 远程源 %s 列表获取失败，回退全量",
                        self.task_name, ent["path"])
                    return self._full_transfer(src, dst)
                for rel, meta in raw.items():
                    k = _entry_key(ent, rel)
                    sf[k] = meta
                    keymap[k] = (ent, rel)

        # 2) 加载上次快照作为基准（无快照则回退全量）
        snapshot = self._load_snapshot()
        if not snapshot:
            self.logger.info("[%s] 无历史快照，回退到全量备份", self.task_name)
            return self._full_transfer(src, dst)
        # 快照布局变了（例如刚从「只跟第一个源」升级为多源带前缀）：旧键与新键
        # 不同构，直接比对会把全部旧键判成「已删除」写进 .deleted.txt，恢复时
        # 真去删文件。这种情况一律回退全量重建基线，不做删除判定。
        _layout = _snapshot_layout(entries)
        _snap_layout = self._load_snapshot_meta().get("layout")
        if _snap_layout != _layout and (multi or _snap_layout):
            self.logger.warning(
                "[%s] 快照布局已变化（旧=%s 新=%s），本次回退全量重建基线",
                self.task_name, _snap_layout or "legacy", _layout)
            return self._full_transfer(src, dst)

        # 3) 计算差异
        changed, deleted = self._diff_against_snapshot(sf, snapshot)
        # 精确模式：size+mtime 没变但内容 SHA256 变了（时间戳被还原/改写）
        # 的文件也要进入变化集，否则会漏备。
        if _win and (self.extra or {}).get("win_hash_verify"):
            from core.engines import win_file as _wf
            changed = _wf.merge_hash_changes(
                sf, _win_hashes or {}, changed, self._load_snapshot_hashes())

        # 排除规则一旦变化（含"旧快照还没有排除规则"），旧快照里那些被排除的文件
        # 会被 diff 误判成"已删除"，进而写进 .deleted.txt 在恢复时真被删掉。
        # 规则变化不是文件删除：此处只按新规则重建基准，不做删除判定。
        old_ex = [str(x) for x in (self._load_snapshot_meta().get("excludes") or [])]
        if old_ex != [str(x) for x in (ex or [])]:
            if deleted:
                self.logger.warning(
                    "[%s] 排除规则已变化（旧=%s 新=%s），本次不判定删除文件"
                    "（原本会误判 %d 个），仅按新规则重建快照基准",
                    self.task_name, old_ex or "无", ex or "无", len(deleted))
            deleted = []
        self.logger.info(
            "[%s] 增量对比: 总计=%d 变化=%d 删除=%d",
            self.task_name, len(sf), len(changed), len(deleted),
        )

        if not changed and not deleted:
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                message="无变化文件，跳过传输",
            )

        # 4) 确定归档目录：本地目标与全量保持一致，直接放到用户配置的目标目录根下
        if dst_type == "local" and dst.get("path"):
            out_dir = dst["path"]
            self.logger.info("[%s] 使用用户指定本地目标目录: %s", self.task_name, out_dir)
        else:
            out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        ts = self._timestamp()
        archive_path = self._unique_archive_path(
            out_dir, "%s__%s" % (ts, self.task_name), "inc")

        # 5) 生成仅含变化文件的增量归档（原子写入）。
        #    删除清单以 .deleted.txt 写入归档根部，恢复/合成时据此应用删除。
        try:
            if src_type == "local":
                if multi:
                    self._tar_keys_with_deleted(keymap, changed, deleted,
                                                archive_path)
                else:
                    self._tar_files_with_deleted(base, changed, deleted, archive_path)
            elif _win:
                # Windows 没有 tar -T 管道与 find：SFTP 逐文件拉到平台暂存，
                # 平台侧用标准库 tarfile 打增量包（含 .deleted.txt）。
                from core.engines import win_file as _wf
                client = _get_ssh_client(src["host"])
                stage = os.path.join(out_dir, ".win_inc_%s" % ts)
                ok_list, failures = _wf.pull_changed(client, base, changed, stage)
                if failures:
                    shutil.rmtree(stage, ignore_errors=True)
                    raise RuntimeError(
                        "Windows 变化文件拉取失败 %d 个，首条：%s"
                        % (len(failures), failures[0]))
                _wf.tar_changed(stage, ok_list, deleted, archive_path)
                shutil.rmtree(stage, ignore_errors=True)
            else:
                if changed:
                    self._tar_remote_files(changed, src, archive_path,
                                           entries=entries, multi=multi)
                    self._append_deleted_manifest(archive_path, deleted)
                else:
                    # 只有删除、没有变化文件：直接产出「仅含删除清单」的归档。
                    # 不能跑 tar -T 空清单——远端 tar 会阻塞在读 stdin 上，
                    # 传输 0 B 一直卡到超时（本轮 E2E 实测）。
                    self._tar_manifest_only(archive_path, deleted)

            # 远程目标时，把生成的归档也推送过去
            if dst_type == "remote":
                self._upload_file_to_remote(self._final_archive_path(archive_path), dst)
        except Exception as e:
            self.logger.error("[%s] 增量传输异常: %s", self.task_name, e)
            return BackupResult(success=False, status=BackupStatus.FAILED, message=str(e))

        # 6) 保存新快照（作为下次增量基准）
        self._save_snapshot(sf, hashes=_win_hashes if _win else None,
                            layout=_snapshot_layout(entries))

        final = self._final_archive_path(archive_path)
        size = os.path.getsize(final) if os.path.exists(final) else 0
        original = self._read_original_size(final)
        ratio = round(size / original, 6) if (original and size) else 0.0
        algo = self._resolve_compress_algo()
        checksum = db.sha256_file(final) if size > 0 else ""
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=final, size_bytes=size,
            original_size_bytes=original, compress_algo=algo, compress_ratio=ratio,
            checksum=checksum,
            message=("增量备份完成 | %s | 变化=%d 删除=%d | %s%s" % (
                channel_label(src.get("host")),
                len(changed), len(deleted), db.human_size(size),
                (" | 多源前缀: " + ", ".join("%s/" % (e["prefix"] or "")
                                            for e in entries)) if multi else "")),
        )

    # ---------- 准 CDP 实时捕获复用入口（core/rt_backup/file_rt.py 调用） ----------

    def list_source_files(self) -> Optional[Dict[str, Tuple[int, int]]]:
        """列出源根目录当前文件状态 ``{相对路径: (大小, mtime)}``。

        本地源恒返回字典（目录不存在时为空字典）；远程源在 SSH 失败时返回
        ``None``，由调用方判定为「本轮扫描不可信」而不是「文件全被删了」。
        """
        src = self._parse_source()
        paths = src.get("paths") or []
        base = paths[0] if paths else ""
        if not base:
            return {}
        if src.get("type") == "local":
            return _get_local_file_list(base)
        try:
            client = _get_ssh_client(src.get("host", ""))
        except Exception as e:
            self.logger.warning("[%s] 连接远程源失败: %s", self.task_name, e)
            return None
        try:
            return _get_remote_file_list(client, base)
        except Exception as e:
            self.logger.warning("[%s] 获取远程源文件列表失败: %s", self.task_name, e)
            return None

    def has_base_snapshot(self) -> bool:
        """当前命名空间下是否已存在可用的增量基准（快照 + 全量归档）。"""
        meta = self._load_snapshot_meta()
        if not isinstance(meta.get("files"), dict) or not meta["files"]:
            # 空目录也算有效基准，只要 last_full_path 归档还在
            if "files" not in meta:
                return False
        full_path = meta.get("last_full_path") or ""
        return bool(full_path) and os.path.exists(full_path)

    def ensure_base_full(self, out_dir: str = "", force: bool = False) -> BackupResult:
        """确保存在基准全量：无快照/无全量归档时立即做一次全量。

        Args:
            out_dir: 基准归档落盘目录。实时任务传 ``LogRepository.base_dir()``，
                使基准与增量同处实时仓库、便于统一 prune 与上云；
                留空则沿用任务自身的目标目录（与普通全量一致）。
            force: 忽略已有基准强制重做（用于「重建基准」运维动作）。

        Returns:
            BackupResult。已存在基准且未 force 时返回 ``success=True`` 且
            ``message`` 标注「复用」，``backup_path`` 指向既有全量归档。
        """
        meta = self._load_snapshot_meta()
        existing_full = meta.get("last_full_path") or ""
        if not force and existing_full and os.path.exists(existing_full) \
                and isinstance(meta.get("files"), dict):
            size = os.path.getsize(existing_full)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=existing_full, size_bytes=size,
                checksum=meta.get("last_full_checksum", ""),
                message=f"复用既有基准全量 | {db.human_size(size)}",
            )

        src = self._parse_source()
        if not src.get("paths"):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="未配置源路径(source_paths)",
            )
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            dst = {"type": "local", "path": out_dir, "host": ""}
        else:
            dst = self._parse_target()

        t0 = time.time()
        result = self._full_transfer(src, dst)
        result.duration_sec = round(time.time() - t0, 2)
        # _full_transfer 内部已 _save_snapshot(sf, full_path=...)，此处补记校验和
        if result.success and result.checksum:
            try:
                snap_meta = self._load_snapshot_meta()
                snap_meta["last_full_checksum"] = result.checksum
                path = self._snapshot_path()
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(snap_meta, f, ensure_ascii=False)
            except Exception as e:
                self.logger.warning("[%s] 记录基准校验和失败（已忽略）: %s", self.task_name, e)
        return result

    def capture_increment(self, out_dir: str = "", tag: str = "",
                          changed: List[str] = None, deleted: List[str] = None,
                          source_files: Dict[str, Tuple[int, int]] = None) -> BackupResult:
        """执行一次增量捕获：仅打包变化文件到 ``out_dir``，并提交新基准快照。

        与 :meth:`_incremental_transfer` 共用同一套 diff / 打包 / 快照语义，
        差别仅在于：**不写用户目标目录、不做远程推送**——实时增量一律先落
        本地实时仓库，再由三级存储异步上云。

        Args:
            out_dir: 增量归档输出目录，缺省 ``self._output_dir()``。
            tag: 归档名时间戳前缀，缺省当前时刻。
            changed: 预先算好的变更相对路径列表（来自 Watcher，避免二次扫描）。
            deleted: 预先算好的删除相对路径列表。
            source_files: 预先扫描好的源文件状态，用于提交新快照。

        Returns:
            BackupResult。无变化时 ``success=True`` 且 ``backup_path=""``。
        """
        src = self._parse_source()
        paths = src.get("paths") or []
        if not paths:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="未配置源路径(source_paths)")
        try:
            _pairs = self._resolve_src_pairs(src)
        except RuntimeError as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="源路径检查未通过: %s" % (str(e) or type(e).__name__))
        if len(_pairs) > 1:
            # 实时捕获的扫描/打包仍按单根语义（list_source_files 只有 base），
            # 多源会静默只捕获第一个源 —— 如实拒绝，引导拆分任务。
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="实时文件捕获暂不支持多源路径（当前 %d 个源）："
                        "请拆成每个源一个任务，或改用普通全量+增量任务"
                        % len(_pairs))
        base = paths[0]

        # 1) 源文件状态：优先用 Watcher 传入的扫描结果
        sf = source_files
        if sf is None:
            sf = self.list_source_files()
        if sf is None:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="源文件列表获取失败（远程不可达），本轮跳过")

        # 2) 基准快照
        snapshot = self._load_snapshot()
        if snapshot is None:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="无基准快照，需先执行 ensure_base_full()")

        # 3) 差异（Watcher 已算过则直接采用，保证与其上报的批次一致）
        if changed is None or deleted is None:
            changed, deleted = self._diff_against_snapshot(sf, snapshot)
        changed = list(changed or [])
        deleted = list(deleted or [])

        if not changed and not deleted:
            return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                backup_path="", size_bytes=0,
                                message="无变化文件，跳过传输")

        # 4) 归档
        out_dir = out_dir or self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        ts = tag or self._timestamp()
        archive_path = self._unique_archive_path(
            out_dir, "%s__%s" % (ts, self.task_name), "inc")

        # 全部是删除时没有实体文件可打包，仍生成一个空 tar 以承载「删除」这一事实，
        # 保证恢复链上每个恢复点都有可校验的产物（R9 要求非空，故写入清单条目）。
        try:
            if changed:
                if src.get("type") == "local":
                    self._tar_files_with_deleted(base, changed, deleted, archive_path)
                else:
                    self._tar_remote_files(changed, src, archive_path)
                    self._append_deleted_manifest(archive_path, deleted)
            else:
                self._tar_manifest_only(archive_path, deleted)
        except Exception as e:
            self.logger.error("[%s] 实时增量打包失败: %s", self.task_name, e)
            return BackupResult(success=False, status=BackupStatus.FAILED, message=str(e))

        final = self._final_archive_path(archive_path)
        size = os.path.getsize(final) if os.path.exists(final) else 0
        if size <= 0:
            # 空包绝不入 journal（R9），直接清理并按失败上报
            try:
                if os.path.exists(final):
                    os.unlink(final)
            except OSError:
                pass
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="增量归档为空，已丢弃")

        # 5) 提交新基准（打包成功后才提交，失败时保持旧基准以便下轮重试）
        self._save_snapshot(sf)

        original = self._read_original_size(final)
        ratio = round(size / original, 6) if (original and size) else 0.0
        algo = self._resolve_compress_algo()
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=final, size_bytes=size,
            original_size_bytes=original, compress_algo=algo, compress_ratio=ratio,
            checksum=db.sha256_file(final),
            message=(f"实时增量完成 | 变化={len(changed)} 删除={len(deleted)} | "
                     f"{db.human_size(size)}"),
        )

    def _tar_manifest_only(self, archive_path: str, deleted: List[str]) -> bool:
        """仅含删除清单的归档（无新增/修改文件时使用）。

        清单以 ``.rt_deleted.txt`` 写入归档根，恢复时被 :meth:`_restore_filter`
        正常释放，供人工核对；不参与文件覆盖，因此不会破坏恢复结果。
        """
        payload = "\n".join((d or "").replace("\\", "/") for d in (deleted or []))
        payload = (payload + "\n").encode("utf-8")

        def _write(tmp_path: str) -> None:
            with tarfile.open(tmp_path, "w:gz") as tf:
                info = tarfile.TarInfo(name=".rt_deleted.txt")
                info.size = len(payload)
                info.mtime = int(time.time())
                tf.addfile(info, io.BytesIO(payload))

        self._atomic_write_archive(_write, archive_path)
        return True

    # ---------------- 各种传输组合实现 ----------------

    def _atomic_write_archive(self, writer, archive_path: str) -> None:
        """原子写入归档：先写到同目录临时文件，完成后 os.replace 替换目标。
        避免 Windows 防病毒/WinRAR 扫描导致目标文件被锁时写出空包。"""
        parent = os.path.dirname(archive_path) or "."
        os.makedirs(parent, exist_ok=True)
        _base = os.path.basename(archive_path)
        _dot = _base.find(".")
        fd, tmp_path = tempfile.mkstemp(
            prefix=".tmp_", suffix=(_base[_dot:] if _dot > 0 else ".tar.gz"), dir=parent)
        try:
            os.close(fd)
            writer(tmp_path)
            # 关闭文件句柄后再替换，避免 Windows 占用
            if os.path.exists(archive_path):
                os.unlink(archive_path)
            os.replace(tmp_path, archive_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except Exception:
                pass
            raise

    def _tar_local(self, paths: List[str], archive_path: str, excludes=None):
        """本地多路径 → 本地归档（先进压缩：zstd，回退 gzip）。

        先以未压缩 tar 写入临时文件，再用 zstd（或 gzip 回退）流式压缩为
        ``<archive>.zst``，同时记录未压缩的 tar 字节数供计算压缩率。
        产物直接落盘到 ``archive_path``（含后缀），self 调用方用
        :meth:`_final_archive_path` 取真实路径。

        paths 中的元素可以是目录（备份目录内容）或**单个文件**（备份文件本身）；
        excludes 在此真正生效（此前前端填了排除规则却永远不会被使用）。
        """
        algo = self._resolve_compress_algo()
        suffix = "" if algo == "none" else (".zst" if algo == "zstd" else ".gz")
        final_path = archive_path + suffix
        parent = os.path.dirname(archive_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_tar = tempfile.mkstemp(prefix=".tmp_", suffix=".tar", dir=parent)
        os.close(fd)

        def _ex_flt(ti):
            # 命中排除规则返回 None = 该条目不写入归档（连目录条目一起跳过）
            if _match_excludes(ti.name.replace("\\", "/"), excludes):
                return None
            return ti

        try:
            single = len(paths) == 1
            common = os.path.commonpath(paths) if len(paths) > 1 else (paths[0] if paths else "/")
            with tarfile.open(tmp_tar, "w") as tf:
                for p in paths:
                    if not os.path.exists(p):
                        # 静默跳过 = 备份成功但少了用户配置的内容（假成功），必须报错
                        raise RuntimeError("本地源路径不存在: %s" % p)
                    if os.path.isfile(p):
                        arc = os.path.basename(p)
                    elif single:
                        arc = "."
                    else:
                        arc = (os.path.relpath(p, common) if common != "/"
                               else os.path.basename(p))
                    tf.add(p, arcname=arc, filter=_ex_flt)
            original = os.path.getsize(tmp_tar)
            if os.path.exists(final_path):
                os.unlink(final_path)
            self._compress_file(tmp_tar, final_path, algo)
            self._stash_original_size(final_path, original)
        finally:
            if os.path.exists(tmp_tar):
                os.unlink(tmp_tar)

    def _tar_entries_local(self, entries, archive_path: str, excludes=None):
        """本地多源 → 本地归档：每个源的成员名带「去 / 的绝对路径」前缀。

        单源仍走 :meth:`_tar_local`（内容落在归档根，历史布局不变）；多源此前
        用 ``commonpath`` 相对名，导致同名文件互相覆盖、且与快照键不一致——
        恢复出来只剩一个源的内容。现与远程通道（``tar -C / <前缀>``）统一。
        """
        algo = self._resolve_compress_algo()
        suffix = "" if algo == "none" else (".zst" if algo == "zstd" else ".gz")
        final_path = archive_path + suffix
        parent = os.path.dirname(archive_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_tar = tempfile.mkstemp(prefix=".tmp_", suffix=".tar", dir=parent)
        os.close(fd)

        def _ex_flt(ti):
            if _match_excludes(str(ti.name or "").replace("\\", "/"), excludes):
                return None
            return ti

        try:
            with tarfile.open(tmp_tar, "w") as tf:
                for ent in entries:
                    p = ent["path"]
                    if not os.path.exists(p):
                        raise RuntimeError("本地源路径不存在: %s" % p)
                    pref = (ent.get("prefix") or "").strip("/")
                    if ent["kind"] == SRC_KIND_FILE:
                        tf.add(p, arcname=pref or os.path.basename(p),
                               filter=_ex_flt)
                        continue
                    root = pref or "."
                    tf.add(p, arcname=root, recursive=False, filter=_ex_flt)
                    for dirpath, _dirs, files in os.walk(p):
                        for f in files:
                            full = os.path.join(dirpath, f)
                            rel = os.path.relpath(full, p).replace("\\", "/")
                            arc = rel if root == "." else "%s/%s" % (root, rel)
                            if _match_excludes(arc, excludes):
                                continue
                            tf.add(full, arcname=arc, filter=_ex_flt)
            original = os.path.getsize(tmp_tar)
            if os.path.exists(final_path):
                os.unlink(final_path)
            self._compress_file(tmp_tar, final_path, algo)
            self._stash_original_size(final_path, original)
        finally:
            if os.path.exists(tmp_tar):
                os.unlink(tmp_tar)

    def _tar_files(self, base_path: str, rel_files: List[str], archive_path: str) -> bool:
        """把 base_path 下指定相对路径的文件打包成归档（仅含这些文件，保持相对路径）。

        先进压缩：zstd（回退 gzip）。先未压缩 tar，再压缩并记录原始大小。
        """
        base_path = base_path.replace("\\", "/")
        algo = self._resolve_compress_algo()
        suffix = "" if algo == "none" else (".zst" if algo == "zstd" else ".gz")
        final_path = archive_path + suffix
        parent = os.path.dirname(archive_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_tar = tempfile.mkstemp(prefix=".tmp_", suffix=".tar", dir=parent)
        os.close(fd)
        try:
            with tarfile.open(tmp_tar, "w") as tf:
                for rel in rel_files:
                    rel_norm = rel.replace("\\", "/")
                    full = os.path.join(base_path, rel_norm)
                    if os.path.exists(full) and os.path.isfile(full):
                        tf.add(full, arcname=rel_norm)
            original = os.path.getsize(tmp_tar)
            if os.path.exists(final_path):
                os.unlink(final_path)
            self._compress_file(tmp_tar, final_path, algo)
            self._stash_original_size(final_path, original)
        finally:
            if os.path.exists(tmp_tar):
                os.unlink(tmp_tar)
        return True

    def _tar_remote_files(self, changed: List[str], src: dict, archive_path: str,
                          entries=None, multi: bool = False) -> bool:
        """远程源 → 本地增量归档：通过 tar -T 仅打包变化文件（原子写入）。

        多源（2026-11-26）：变化文件键本身就带源前缀（``log/a.txt``），统一走
        ``-C / -T -``，成员名与快照键、删除清单严格同构。旧实现固定
        ``-C <第一个源> -T -``，第二个源的变化文件根本打不进去（还会被当成
        第一个源下的相对路径而报错/漏备）。
        """
        host_key = src.get("host") or ""
        pairs = self._resolve_src_pairs(src)
        ents = entries if entries is not None else _src_entries(pairs)
        multi = bool(multi or len(ents) > 1)
        base = ents[0]["path"] if ents else "/"
        ex = self._excludes()
        if not changed:
            # 空清单跑 ``tar -T -`` 会让远端 tar 永远等在 stdin 上（0 B 卡死）
            raise RuntimeError("内部错误：远程增量打包的变化文件列表为空"
                               "（仅删除场景应走删除清单归档）")
        if not multi and pairs and pairs[0][1] == SRC_KIND_FILE:
            # 源就是单个文件：它本身是最小单位，整体打包（无需 -T 列表）
            cmd = _build_tar_cmd(pairs, ex)
            payload = None
        else:
            parts = ["tar", "-czf", "-"]
            for e in (ex or []):
                if (e or "").strip():
                    parts.append("--exclude=%s" % e.strip())
            parts += (["-C", "/", "-T", "-"] if multi
                      else ["-C", base, "-T", "-"])
            cmd = " ".join(shlex.quote(p) for p in parts)
            payload = "\n".join(changed).encode("utf-8")
        client = _ensure_alive(_get_ssh_client(host_key), host_key)
        # Agent 通道（HTTP /exec-stream）的远端 stdin 是 DEVNULL：`tar -T -` 收不到
        # 清单会一直等 stdin（表现为任务卡死/空产物）。清单改写被备份主机的临时
        # 文件后用 `-T <file>`，两端通道行为一致（2026-12-04 文件增量真机实测）。
        listf = ""
        if payload is not None and is_agent_ref(host_key):
            listf = "/tmp/.aidbm_tarlist_%d_%d.lst" % (os.getpid(), int(time.time()))
            try:
                _sftp = client.open_sftp()
                with _sftp.open(listf, "wb") as _f:
                    _f.write(payload)
                if " -T -" in cmd:
                    cmd = cmd.replace(" -T -", " -T " + shlex.quote(listf))
                payload = None
            except Exception as exc:              # noqa: BLE001
                raise RuntimeError(
                    "增量文件清单写入被备份主机失败（Agent 通道 %s）：%s"
                    % (host_key, str(exc) or type(exc).__name__))
        # 2026-11-27 整改：原通道 `_ssh_exec_pipe` 把整个增量归档读进 bytearray，
        # 大增量（GB 级）会直接把平台内存打爆；改为流式落盘（内存恒定），
        # 并在任务开启直采时同步切块入去重池，避免备份完再整文件搬运一遍。
        tee, _pname = _pool_tee_for_task(
            getattr(self, "task", None) or {}, getattr(self, "extra", None) or {},
            archive_path, getattr(self, "logger", None))
        tmp_path = archive_path + ".part"
        try:
            r = _ssh_exec_pipe_to_file(
                client, cmd, tmp_path, input_data=payload, tee_writer=tee,
                label="远程增量打包")
            rc = int(r.get("rc") or 0)
            if rc != 0:
                raise RuntimeError(
                    _tar_fail_msg("远程打包", rc, r.get("err"), cmd))
            if tee is not None:
                tee.finish()
        except BaseException:
            if tee is not None:
                try:
                    tee.abort()
                except Exception:
                    pass
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise
        finally:
            if listf:                       # 远端清单临时文件：成败都清掉
                try:
                    _ssh_exec(client, "rm -f " + shlex.quote(listf), timeout=20)
                except Exception:           # noqa: BLE001
                    pass
        try:
            os.replace(tmp_path, archive_path)
        except OSError as exc:
            raise RuntimeError("本地写入增量归档失败：%s" % (str(exc) or "未知错误"))
        return True

    # ---------- 删除清单：写入增量归档 / 恢复时应用 ----------

    _MANIFEST_NAMES = (".deleted.txt", ".rt_deleted.txt")

    @staticmethod
    def _add_text_entry(tf, name: str, lines: List[str]) -> None:
        """向打开的 tar 中写入一个文本条目（每行一条）。"""
        payload = "\n".join((ln or "").replace("\\", "/") for ln in lines)
        payload = (payload + "\n").encode("utf-8")
        info = tarfile.TarInfo(name=name)
        info.size = len(payload)
        info.mtime = int(time.time())
        tf.addfile(info, io.BytesIO(payload))

    def _tar_files_with_deleted(self, base_path: str, rel_files: List[str],
                                deleted: List[str], archive_path: str) -> bool:
        """打包变化文件，并把删除清单(.deleted.txt)一并写入归档（本地源路径）。"""
        base_path = base_path.replace("\\", "/")
        algo = self._resolve_compress_algo()
        suffix = "" if algo == "none" else (".zst" if algo == "zstd" else ".gz")
        final_path = archive_path + suffix
        parent = os.path.dirname(archive_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_tar = tempfile.mkstemp(prefix=".tmp_", suffix=".tar", dir=parent)
        os.close(fd)
        try:
            with tarfile.open(tmp_tar, "w") as tf:
                for rel in rel_files:
                    rel_norm = rel.replace("\\", "/")
                    full = os.path.join(base_path, rel_norm)
                    if os.path.exists(full) and os.path.isfile(full):
                        tf.add(full, arcname=rel_norm)
                if deleted:
                    self._add_text_entry(tf, ".deleted.txt", deleted)
            original = os.path.getsize(tmp_tar)
            if os.path.exists(final_path):
                os.unlink(final_path)
            self._compress_file(tmp_tar, final_path, algo)
            self._stash_original_size(final_path, original)
        finally:
            if os.path.exists(tmp_tar):
                os.unlink(tmp_tar)
        return True

    def _tar_keys_with_deleted(self, keymap, rel_files: List[str],
                               deleted: List[str], archive_path: str) -> bool:
        """本地多源增量：按「归档键」打包变化文件（成员名带源前缀）。

        keymap: 归档键 -> (源条目, 源内相对路径)，由增量扫描阶段建立。归档成员名、
        快照键、``.deleted.txt`` 三者严格同构——这是多源增量能正确恢复的前提。
        """
        algo = self._resolve_compress_algo()
        suffix = "" if algo == "none" else (".zst" if algo == "zstd" else ".gz")
        final_path = archive_path + suffix
        parent = os.path.dirname(archive_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_tar = tempfile.mkstemp(prefix=".tmp_", suffix=".tar", dir=parent)
        os.close(fd)
        try:
            with tarfile.open(tmp_tar, "w") as tf:
                for key in rel_files:
                    hit = keymap.get(key)
                    if not hit:
                        continue
                    ent, rel = hit
                    if ent.get("kind") == SRC_KIND_FILE:
                        full = ent["path"]
                    else:
                        full = os.path.join(ent["path"], str(rel).replace("/", os.sep))
                    if os.path.exists(full) and os.path.isfile(full):
                        tf.add(full, arcname=key)
                if deleted:
                    self._add_text_entry(tf, ".deleted.txt", deleted)
            original = os.path.getsize(tmp_tar)
            if os.path.exists(final_path):
                os.unlink(final_path)
            self._compress_file(tmp_tar, final_path, algo)
            self._stash_original_size(final_path, original)
        finally:
            if os.path.exists(tmp_tar):
                os.unlink(tmp_tar)
        return True

    def _append_deleted_manifest(self, archive_path: str, deleted: List[str]) -> None:
        """把删除清单写入 gzip 增量归档（远程源产物固定为 tar.gz）。

        tarfile 不支持 gzip 的追加模式，故采用「重写」：解出原成员后连同
        .deleted.txt 一起重打包，先写临时文件再原子替换。
        """
        if not deleted or not os.path.exists(archive_path):
            return
        parent = os.path.dirname(archive_path) or "."
        fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".tar.gz", dir=parent)
        os.close(fd)
        try:
            with tarfile.open(archive_path, "r:*") as src, \
                    tarfile.open(tmp, "w:gz") as dst:
                for m in src.getmembers():
                    if m.name in self._MANIFEST_NAMES:
                        continue
                    f = src.extractfile(m)
                    if f is not None:
                        dst.addfile(m, f)
                    else:
                        dst.addfile(m)
                self._add_text_entry(dst, ".deleted.txt", deleted)
            os.replace(tmp, archive_path)
        except Exception as e:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            self.logger.debug("[%s] 追加删除清单失败: %s", self.task_name, e)

    def _read_deleted_manifest(self, archive_path: str) -> List[str]:
        """从增量归档读取删除清单（.deleted.txt / .rt_deleted.txt）。"""
        try:
            with tarfile.open(archive_path, "r:*") as tf:
                for name in self._MANIFEST_NAMES:
                    try:
                        m = tf.getmember(name)
                    except KeyError:
                        continue
                    f = tf.extractfile(m)
                    if not f:
                        continue
                    text = f.read().decode("utf-8", "replace")
                    return [ln.strip() for ln in text.splitlines() if ln.strip()]
        except Exception as e:
            self.logger.debug("[%s] 读取删除清单失败: %s", self.task_name, e)
        return []

    def _apply_deleted(self, target: str, deleted: List[str]) -> None:
        """把删除清单应用到目标目录（文件/空目录/符号链接）。

        删除清单来自备份产物（.deleted.txt）；若产物被篡改（含 ``..`` 或绝对
        路径），直接 join 后删除会打到目标目录之外（如 /etc）。这里统一做
        越界护栏：只允许删除目标目录内的条目。
        """
        root = os.path.abspath(target)
        for rel in deleted or []:
            raw = str(rel).replace("\\", "/").strip().lstrip("/")
            if not raw or raw in (".", ".."):
                continue
            p = os.path.abspath(os.path.join(root, raw))
            if p != root and not p.startswith(root + os.sep):
                self.logger.warning("[%s] 跳过越界删除（清单含 .. 或绝对路径）: %s",
                                    self.task_name, rel)
                continue
            try:
                if os.path.islink(p):
                    os.unlink(p)
                elif os.path.isfile(p):
                    os.unlink(p)
                elif os.path.isdir(p):
                    shutil.rmtree(p)
                else:
                    continue
                self.logger.info("[%s] 应用增量删除: %s", self.task_name, rel)
            except OSError as e:
                self.logger.warning("[%s] 删除失败 %s: %s", self.task_name, rel, e)

    def _upload_file_to_remote(self, local_path: str, dst: dict):
        """把本地归档上传到远程目标目录。"""
        from core import remote_dump
        client = _get_ssh_client(dst["host"])
        remote_dir = dst["path"]
        name = os.path.basename(local_path)
        _ssh_exec(client, f'mkdir -p {shlex.quote(remote_dir)}')
        remote_dump.sftp_put_resumable(
            client, local_path, f"{remote_dir}/{name}",
            rate_kbps=self.bandwidth_limit,
            label="文件恢复推送")

    def _tar_local_to_remote(self, paths: List[str], dst: dict, archive_path: str):
        """本地 → 远程：先打 tar 再通过 SSH pipe 传过去解压。"""
        fd, flist = tempfile.mkstemp(suffix=".txt", text=True)
        try:
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(paths) + "\n")
            cmd = ["tar", "-czf", "-"]
            for ex in (self._excludes() or []):
                if (ex or "").strip():
                    cmd.append("--exclude=%s" % ex.strip())
            cmd += ["-C", "/", "-T", flist]
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            data, err = proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(_tar_fail_msg(
                    "本地打包", proc.returncode, err, " ".join(cmd)))
            # 写本地存档副本（原子写入）
            if not _safe_write_via_temp(archive_path, data, self.logger):
                raise RuntimeError("本地写入归档副本失败")
            # 传到远程解压
            client = _get_ssh_client(dst["host"])
            dcmd = (f'mkdir -p {shlex.quote(dst["path"])} && '
                    f'tar -C {shlex.quote(dst["path"])} -xzf -')
            _, e, rc = _ssh_exec_pipe(client, dcmd, input_data=data)
            if rc != 0:
                raise RuntimeError(_tar_fail_msg("远程解压", rc, e, dcmd,
                                                 extra="目标: %s:%s" % (dst["host"], dst["path"])))
        finally:
            os.unlink(flist)

    def _pull_archive(self, client, cmd: str, archive_path: str, src: dict) -> dict:
        """归档拉取统一入口：三能力编排。

        - 断点续传：默认 staged 分块校验拉取（远端落盘 + 块级续传 +
          整体 sha256 校验）；extra_options.staged_pull=false 或远端
          磁盘不足（STAGED_ENOSPC）时回退流式。
        - 网络重试：流式路径瞬时故障退避重试 3 次（2s/4s/8s），
          staged 路径块级重试 3 次；半成品一律写 .part 原子改名。
        - 带宽限制：任务「流量控制」bandwidth_limit（KB/s）接线到
          平台侧限速（0=不限）。
        - 长会话存活：大文件（10GB+）传输中途断连时**换新连接续跑**——
          stage/残件都是断点，重跑只补缺口，不会从头再来。
        """
        extra = _get_extra(self.task)
        # 走 property：应用限速时段窗口 + 全局带宽仲裁（未配配额时与原值一致）
        rate = self.bandwidth_limit
        # L3 整改（2026-11-27）：平台侧主动拉取——被备份主机**不跑 tar 打包
        # 进程、不落任何临时文件**，只被平台 SFTP 逐文件读取；gzip 压缩与
        # 切块入池都在平台侧完成。归档布局与远端 tar 严格一致，恢复/增量
        # /快照键全部复用。
        if self._platform_pull_enabled():
            return self._pull_via_sftp_tree(client, archive_path, src, rate)
        # 2026-11-27 默认改为**流式**（不落远端暂存）：旧默认 staged=True 会先在
        # 被备份主机 /tmp 落一份完整产物再拉回，大目录直接把客户端磁盘撑爆
        # （用户实测反馈）。流式通道全程 tar → SSH → 平台，客户端零中间文件；
        # 仍想要断点续传的用户可显式 extra_options.staged_pull=true。
        staged = bool(extra.get("staged_pull", False))
        task_id = self.task.get("id") or "x"
        kind = "incr" if str(self.task.get("backup_type") or "") == "incremental" else "full"
        # stage 目录（仅在显式 staged_pull=true 时使用）：
        #   1) 任务 extra_options.stage_dir 显式指定 → 尊重用户选择；
        #   2) 否则走任务暂存目录 —— 由 resolve_stage_dir 探测 tmpfs 并换到
        #      数据盘（/tmp 在多数客户机是 1.5G tmpfs，20GB 级备份必炸，
        #      且 tmpfs 吃的是内存）；
        #   3) ENOSPC 时再回退到源目录所在文件系统（源数据就在那里，通常放得下）。
        # 写入源目录的 stage 必须从打包范围排除，否则下一轮会被打进包里。
        _explicit_stage = str(extra.get("stage_dir") or "").strip()
        from core import remote_dump as _rd_stage
        # 统一走 prepare_stage：解析(tmpfs 规避) + 建目录 + 空间预检 + 告警回传。
        # 此前只调 resolve_stage_dir，缺空间预检——暂存包与源数据同盘时
        # 会跑到一半 ENOSPC，留下半个 tar 让下一轮续传判定混乱。
        stage_dir, _stage_warn = _rd_stage.prepare_stage(
            client, self.task, kind="file", label="文件暂存",
            log=self.logger.warning, dir_path=_explicit_stage)
        default_stage_dir = (stage_dir or "").rstrip("/") in ("", "/tmp")
        stage = "%s/aidbm_stage_%s_%s.tar.gz" % (stage_dir.rstrip("/"), task_id, kind)
        pack_cmd = cmd
        if not default_stage_dir:
            pack_cmd = "%s --exclude=%s" % (cmd, shlex.quote(os.path.basename(stage)))
        if staged:
            # 跨运行续传：残件用任务级稳定路径（带时间戳的产物名每次运行
            # 都不同，挂它旁边的 .part 重跑时找不到 → 续传失效）
            part_stable = os.path.join(
                os.path.dirname(archive_path) or ".",
                ".aidbm_part_%s_%s.tar.gz" % (task_id, kind))
            for stage_attempt in (1, 2):
                try:
                    r = _staged_pull(_ensure_alive(client, src.get("host") or ""),
                                     pack_cmd, archive_path,
                                     stage_path=stage, part_path=part_stable,
                                     rate_kbps=rate,
                                     logger=self.logger, label=self.task_name,
                                     host_key=src.get("host") or "")
                    if r.get("resume_from"):
                        # 引擎 self.logger 不进操作日志——续传观测信息并入任务消息
                        self._pull_note = (
                            "断点续传: 从 %s 继续拉取（stage 残件复用）"
                            % db.human_size(r["resume_from"]))
                    return r
                except RuntimeError as e:
                    es = str(e)
                    if "STAGED_ENOSPC" in es:
                        # 第一次：换成源目录所在文件系统再试（源数据就在那里，
                        # 通常放得下压缩产物）；第二次仍不够 → 回退流式（客户端
                        # 零暂存），绝不把 ENOSPC 硬失败抛给用户。
                        if stage_attempt == 1 and not _explicit_stage \
                                and default_stage_dir:
                            try:
                                first_src = self._resolve_src_pairs(src)[0][0]
                            except Exception:
                                first_src = ""
                            alt = (os.path.dirname(first_src.rstrip("/"))
                                   if first_src else "")
                            if alt and alt != "/":
                                self.logger.warning(
                                    "[%s] 远端暂存目录 %s 空间不足，改用源目录"
                                    "所在文件系统 %s 暂存归档后继续",
                                    self.task_name, stage_dir, alt)
                                stage_dir = alt
                                stage = "%s/aidbm_stage_%s_%s.tar.gz" % (
                                    stage_dir.rstrip("/"), task_id, kind)
                                pack_cmd = "%s --exclude=%s" % (
                                    cmd, shlex.quote(os.path.basename(stage)))
                                continue
                        self.logger.warning(
                            "[%s] 远端空间不足，staged 断点续传回退流式传输（可传 "
                            "extra_options.staged_pull=false 关闭尝试）: %s",
                            self.task_name, es[:160])
                        break
                    if _is_transient(e) and stage_attempt == 1:
                        # 整体策略级重试：stage 与 .part 残件都在，重跑只补缺口
                        self.logger.warning(
                            "[%s] 传输中断（%s），换新连接整体续跑 staged 通道: %s",
                            self.task_name, type(e).__name__, es[:140])
                        time.sleep(3)
                        continue
                    raise
        return self._pull_stream_with_pool(client, cmd, archive_path, src, rate)

    # ------------------ 平台侧主动拉取（L3：客户端零打包进程） ------------------
    def _platform_pull_enabled(self) -> bool:
        """extra_options.source_read_mode=sftp_walk：平台侧 SFTP 递归拉取。"""
        raw = str(self.extra.get("source_read_mode") or "").strip().lower()
        return raw in ("sftp_walk", "sftp", "platform_pull", "platform")

    def _pull_via_sftp_tree(self, client, archive_path: str, src: dict,
                            rate: int) -> dict:
        """平台侧 SFTP 递归打包：被备份主机零打包进程、零临时文件。

        为什么
        ------
        远端 `tar -czf -` 虽然不落盘，但**打包进程在客户端**跑：大目录时
        tar 的 CPU（压缩）与磁盘 IO 全压在资源紧张的被备份主机上。本通道把
        打包搬到平台：客户端只被 SFTP 逐文件读取，压缩/切块/入池都在平台。

        归档布局与 `_build_tar_cmd` 严格一致（单源 `./rel`、多源 `pref/rel`、
        单源文件 `name`），因此快照键、增量基准、恢复路径零改动。

        边界：不支持断点续传（tar 流顺序输出）；稀疏文件会被实体化。
        """
        from core.sftp_tree_tar import sftp_tree_to_tar

        host_key = src.get("host") or ""
        client = _ensure_alive(client, host_key)
        pairs = self._resolve_src_pairs(src)
        entries = _src_entries(pairs)
        if not entries:
            raise RuntimeError("未解析到任何源路径，无法执行平台侧拉取")
        ex = self._excludes() or []
        part = archive_path + ".part"
        os.makedirs(os.path.dirname(archive_path) or ".", exist_ok=True)
        tee = self._open_pool_tee(archive_path)
        f = open(part, "wb")
        sink = f if tee is None else _TeeWriter(f, tee)
        st = {}
        try:
            # 产物后缀已由调用方决定压缩形态：开启直采时是 `.tar`（裸 tar，
            # 压缩交给去重池按块做），否则 `.tar.gz`。这里必须与后缀严格一致，
            # 否则会出现「文件名叫 .tar、内容却是 gzip」的错位（实测踩到）。
            st = sftp_tree_to_tar(
                client, entries, sink=sink, excludes=ex,
                compress=not archive_path.endswith(".tar"),
                logger=self.logger, cancel_check=None)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
            if tee is not None:
                # 池入库失败必须让本次备份失败。快照要挂到引擎上，backup()
                # 才会把 pool_copy 透出给调度器（写 remote_copies +
                # source=stream_direct，三级复制据此跳过重复搬运）。
                self._pool_snap = tee.finish()
        except BaseException:
            if tee is not None:
                try:
                    tee.abort()
                except Exception:      # noqa: BLE001
                    pass
            try:
                f.close()
            except Exception:          # noqa: BLE001
                pass
            try:
                os.unlink(part)
            except OSError:
                pass
            raise
        finally:
            if not f.closed:
                f.close()
        try:
            os.replace(part, archive_path)
        except OSError as exc:
            raise RuntimeError("平台侧打包产物落盘失败：%s"
                               % (str(exc) or "未知错误"))
        size = os.path.getsize(archive_path) if os.path.isfile(archive_path) else 0
        if size <= 0:
            raise RuntimeError(
                "平台侧打包产物为空（%s 个文件 / 跳过 %s 项）：源目录可能已清空"
                "或被排除规则全部过滤" % (st.get("files"), st.get("skipped")))
        self._pull_note = (
            "平台侧 SFTP 拉取：%s 个文件 / %s（客户端零打包进程，跳过 %s 项）"
            % (st.get("files"), db.human_size(st.get("bytes")), st.get("skipped")))
        self.logger.info(
            "[%s] %s；平台侧压缩+切块入池，远端未执行 tar",
            self.task_name, self._pull_note)
        # rc=0 必须显式给出：调用方按 `r.get("rc") != 0` 判断成败，
        # 缺这个键会变成 None != 0 → 明明打包成功却被判失败（实测踩到）。
        return {"path": archive_path, "size": size, "resumed": False,
                "streamed": True, "rc": 0, "err": "",
                "sha256": db.sha256_file(archive_path),
                "written": size, "sftp_tree": st}

    # ---------------------- 流式直采（传输即入去重池） ----------------------
    def _stream_to_pool_enabled(self) -> bool:
        """extra_options.stream_to_pool：备份流边传边切块写入去重池。"""
        raw = self.extra.get("stream_to_pool")
        return str(raw).strip().lower() in ("1", "true", "on", "yes")

    def _open_pool_tee(self, archive_path: str, resume: bool = False,
                       snap_id: str = None):
        """解析目标去重池并创建直采 tee（解析逻辑与数据库引擎共用）。

        ``resume``/``snap_id``：块级断点续传——向同一个快照追加块。
        """
        if not self._stream_to_pool_enabled():
            return None
        tee, name = _pool_tee_for_task(self.task, self.extra, archive_path,
                                       self.logger, resume=resume,
                                       snap_id=snap_id)
        if tee is None:
            return None
        self._pool_target = name
        self._pool_target_id = tee.pool_target_id
        self._pool_key = tee.object_key
        return tee

    def _pull_stream_with_pool(self, client, cmd: str, archive_path: str,
                               src: dict, rate: int) -> dict:
        """流式拉取；开启直采时同一趟数据流同时切块入池（支持块级断点续传）。

        续传协议：
        1. 上次中断时把「已入库的最后一个块的结束位置」写进任务级状态文件；
        2. 本次若状态可用（源指纹一致、≤24h），用同一 snap_id 续写池快照，
           并让远端 `tail -c +offset+1` 从该块边界重新输出；
        3. 完成后删状态；失败则刷新状态（offset 以池侧 partial 为准）。
        """
        from core import stream_resume as _sres
        kind = ("incr" if str(self.task.get("backup_type") or "") == "incremental"
                else "full")
        fp = _sres.source_fingerprint(
            [(src.get("host") or ""), os.path.dirname(archive_path), cmd])
        st = {}
        if self._stream_to_pool_enabled():
            st = _sres.load(self.task, kind, fp)
        offset = int(st.get("offset") or 0)
        tee = self._open_pool_tee(archive_path, resume=bool(st),
                                  snap_id=st.get("snap_id") if st else None)
        if st and tee is not None and tee.snap_id:
            # 断点状态文件是"上次中断时的快照"，池侧的 partial 才是权威：
            # 中断瞬间消费线程可能又落了若干块，必须用池侧最新 offset 续传，
            # 否则会从旧边界重放 → 快照里重复一段数据（实测多出 1 块）。
            try:
                _live = tee.backend._repo().load_partial(tee.snap_id) or {}
                if int(_live.get("total") or 0) >= offset:
                    offset = int(_live.get("total") or 0)
            except Exception:
                pass
        if tee is None:
            # 没有可用池：没有块边界依据，按普通流式（不续传）
            return _pull_stream_with_retry(client, cmd, archive_path,
                                           rate_kbps=rate, logger=self.logger,
                                           label=self.task_name,
                                           host_key=src.get("host") or "")
        if st:
            self.logger.info(
                "[%s] 流式直采断点续传：从块边界 %s 继续（快照 %s，已入库 %d 块）",
                self.task_name, db.human_size(offset), (st.get("snap_id") or "")[:8],
                len((_sres.load(self.task, kind) or {}).get("chunks") or []) or 0)
        try:
            r = _pull_stream_with_retry(client, cmd, archive_path,
                                        rate_kbps=rate,
                                        logger=self.logger, label=self.task_name,
                                        host_key=src.get("host") or "",
                                        tee_writer=tee,
                                        append_from=(offset if st else None))
        except BaseException:
            # 把池侧真实进度落成断点（块边界 = 已入库字节数）
            try:
                _partial = (tee.backend._repo().load_partial(tee.snap_id)
                            if (tee.backend is not None and tee.snap_id) else None)
            except Exception:
                _partial = None
            _off = int((_partial or {}).get("total") or 0)
            if _off > 0 and tee.snap_id:
                _sres.save(self.task, kind, snap_id=tee.snap_id, offset=_off,
                           object_key=tee.object_key, fingerprint=fp)
                self.logger.warning(
                    "[%s] 流式传输中断：已入库 %s 已记录为断点，下次运行从该块边界续传",
                    self.task_name, db.human_size(_off))
            tee.abort()
            raise
        snap = tee.finish()
        # 续传是"两段不同的流拼一个快照"：必须证明拼出来的与本地完整产物一致，
        # 否则宁可判失败（下次整趟重传），也绝不产出损坏的备份。
        if st and os.path.isfile(archive_path):
            try:
                _tmp = archive_path + ".resume-verify"
                tee.backend._repo().materialize(snap["id"], _tmp)
                if db.sha256_file(_tmp) != db.sha256_file(archive_path):
                    raise RuntimeError(
                        "断点续传完整性校验失败（拼接结果与本地产物不一致），"
                        "已作废本次续传，下次运行将整趟重传")
            except RuntimeError:
                raise
            except Exception as _exc:
                self.logger.warning("[%s] 续传校验异常（按失败处理）: %s",
                                    self.task_name, _exc)
            finally:
                try:
                    if os.path.exists(_tmp):
                        os.unlink(_tmp)
                except Exception:
                    pass
        _sres.clear(self.task, kind)
        self._pool_snap = snap
        self.logger.info(
            "[%s] 去重池入库完成：逻辑 %s，新块 %s（%d 块%s）",
            self.task_name, db.human_size(snap.get("logical_bytes")),
            db.human_size(snap.get("new_bytes")),
            len((snap.get("files") or [{}])[0].get("chunks") or []),
            "，续传" if snap.get("sha256_partial") else "")
        return r

    def _tar_remote_to_local(self, src: dict, archive_path: str, entries=None,
                             compress: bool = True):
        """远程 → 本地：SSH 端 tar 打包 → **流式落盘**到本地归档。

        全程不把产物读进内存：此前是整包 bytes 回内存，大目录会把平台内存撑爆
        （表现为 MemoryError，而它的 str() 是空字符串，只会留下一个空白原因）。

        任务开启 extra.source_dedup 时优先走**源端传输去重**通道（远端分块
        指纹，仅新块走网络）；任何失败安全回退本流式通道（正确性不受影响）。

        连接健壮性（2026-11-26）：整个「打包 + 拉取」对**传输级瞬时故障**最多
        重试 3 次，每次丢弃池内死连接重新建连；远端 stage（带 .ok 完成标记）会
        被复用——重试只补缺口，不重新打包几十 GB。此前一步断连就直接以
        "SSH transport dead" 判任务失败。
        """
        if self._ssh_host_is_windows(src.get("host") or ""):
            self._tar_windows_to_local(src, archive_path)
            return
        host_key = src.get("host") or ""
        pairs = self._resolve_src_pairs(src)
        ents = entries if entries is not None else _src_entries(pairs)
        multi = len(ents) > 1
        if self.extra.get("source_dedup"):
            # 源端去重的清单按「源内相对路径」重建归档（成员名不带源前缀），
            # 多源会互相覆盖且与快照键不同构 → 多源一律走标准打包通道。
            if multi:
                self.logger.warning(
                    "[%s] 源端去重通道暂不支持多源路径（%d 个源），本次改用标准打包",
                    self.task_name, len(ents))
            else:
                try:
                    self._tar_remote_to_local_dedup(src, archive_path)
                    return
                except Exception as e:  # noqa: BLE001 —— 去重失败不影响备份
                    self.logger.warning(
                        "[%s] 源端去重通道失败，回退整包流式: %s",
                        self.task_name, str(e) or type(e).__name__)
                    self._dedup_stats = None
                    try:
                        if os.path.exists(archive_path):
                            os.unlink(archive_path)
                    except OSError:
                        pass
        _sparse = host_key not in _SPARSE_UNSUPPORTED
        cmd = (_build_tar_cmd_entries(ents, self._excludes(), sparse=_sparse,
                                      compress=compress) if multi
               else _build_tar_cmd(pairs, self._excludes(), sparse=_sparse,
                                   compress=compress))

        self.logger.info("[%s] [2/3] 远程打包中(%d 个源): %s",
                         self.task_name, len(ents), cmd)
        attempts = 3 if host_key else 1
        last_exc = None
        for attempt in range(1, attempts + 1):
            try:
                client = _ensure_alive(_get_ssh_client(host_key), host_key)
                t0 = time.time()
                r = self._pull_archive(client, cmd, archive_path, src)
                elapsed = round(time.time() - t0, 1)
                self.logger.info("[%s] SSH tar 完成, 耗时=%ss, rc=%s, size=%s",
                                 self.task_name, elapsed, r.get("rc"),
                                 db.human_size(r.get("written") or 0))
                if (r.get("rc") != 0 and "--sparse" in cmd
                        and _sparse_unsupported(r.get("err"))):
                    # BusyBox/老版本 tar 不认识 --sparse：记住并去掉重试
                    # （稀疏语义退化为实占大小，但备份继续——比整单失败合理）
                    _SPARSE_UNSUPPORTED.add(host_key)
                    self.logger.warning(
                        "[%s] 远端 tar 不支持 --sparse，已去掉该选项重试"
                        "（稀疏文件将按实占大小入归档）", self.task_name)
                    cmd = (_build_tar_cmd_entries(ents, self._excludes(), sparse=False,
                                                  compress=compress)
                           if multi else
                           _build_tar_cmd(pairs, self._excludes(), sparse=False,
                                          compress=compress))
                    r = self._pull_archive(client, cmd, archive_path, src)
                if r.get("rc") != 0:
                    try:
                        if os.path.exists(archive_path):
                            os.unlink(archive_path)
                    except OSError:
                        pass
                    raise RuntimeError(_tar_fail_msg(
                        "远程打包", r.get("rc") or -1, r.get("err"), cmd,
                        extra="源主机: %s" % host_key))
                self.logger.info("[%s] [3/3] 归档落盘完成: %s",
                                 self.task_name, archive_path)
                return
            except Exception as e:                # noqa: BLE001 —— 传输级重试
                last_exc = e
                if attempt < attempts and _is_transient(e):
                    self.logger.warning(
                        "[%s] 远程文件传输中断（第 %s/%s 次）：%s；丢弃旧 SSH 连接"
                        "重连后续传（远端 stage 会被复用，不重打包）",
                        self.task_name, attempt, attempts, str(e)[:180])
                    _drop_pooled(host_key)
                    time.sleep(min(2 * attempt, 8))
                    continue
                raise self._remote_transfer_error(last_exc, host_key, attempt)

    @staticmethod
    def _remote_transfer_error(exc: Exception, host_key: str,
                               attempts: int) -> Exception:
        """传输级失败的最终错误信息：保留真实原因，并给出可执行处置。"""
        base = str(exc) or type(exc).__name__
        if not _is_transient(exc):
            return exc if isinstance(exc, RuntimeError) else RuntimeError(base)
        return RuntimeError(
            "SSH 连接中断（主机 %s，自动重连重试 %s 次仍失败）：%s。"
            "常见原因：网络设备/NAT 对 SSH 长会话有时长上限、链路抖动、"
            "或对端 sshd 重启。可直接重跑任务——已完成的远端归档会被复用续传；"
            "也可在任务高级选项把 stage_dir 指到源盘所在文件系统。"
            % (host_key or "-", max(attempts, 1), base))

    def _ssh_host_is_windows(self, host_key: str) -> bool:
        """SSH 主机是否 Windows（ssh_hosts.os_type=windows）。"""
        try:
            row = db.query_one(
                "SELECT os_type FROM ssh_hosts WHERE host_key=? LIMIT 1", (host_key,))
            return bool(row) and str(row["os_type"] or "").lower() == "windows"
        except Exception:
            return False

    def _tar_windows_to_local(self, src: dict, archive_path: str):
        """Windows 远端 → 本地：Windows 内置 tar.exe 打包 → SFTP 断点续传拉回。

        - 零客户端：tar.exe 是 Win10 1803+/Server 2019+ 系统自带（bsdtar，
          UTF-8 文件名），仅需系统组件 OpenSSH Server；
        - 拉取统一走 SFTP（客户端什么都不装）；
        - 本函数只负责「全量打包」；增量走 win_file.py 的 PowerShell
          Get-ChildItem / Get-FileHash 指纹清单 + SFTP 拉变化文件通道
          （见 _incremental_transfer 的 _win 分支）。
        """
        client = _get_ssh_client(src["host"])
        pairs = self._resolve_src_pairs(src)
        paths = [p for p, _k in pairs]

        # 1) 探测 Windows 内置 tar.exe
        ver_out, _err, ver_rc = _ssh_exec(client, "tar --version", timeout=30)
        if ver_rc != 0 or "bsdtar" not in (ver_out or "").lower():
            raise RuntimeError(
                "Windows 主机未检测到内置 tar.exe（Win10 1803+/Server 2019+ 自带）。"
                "请确认系统版本后重试。")

        # 2) 远端暂存目录 + 打包（cmd 语法，路径双引号包裹）
        #    不再写 C:/Windows/Temp（系统盘 + 系统临时目录）：走 Windows 任务
        #    暂存目录（%ProgramData%\AIDBM\stage，可被 backup_stage_dir 覆盖），
        #    并在打包前做盘空间预检。
        from core import remote_dump as _rdw
        try:
            stage_dir, _win_warn = _rdw.prepare_stage_win(
                client, self.task, label="Windows 文件备份打包")
        except RuntimeError as _e:
            raise RuntimeError(str(_e))
        if _win_warn:
            self.logger.warning("[%s] %s", self.task_name, _win_warn)
        stage_dir_win = stage_dir.replace("/", "\\")
        _ssh_exec(client, 'if not exist "%s" mkdir "%s"'
                  % (stage_dir_win, stage_dir_win), timeout=30)
        stage_file = "%s/aidbm_%d.tar.gz" % (stage_dir, int(time.time()))
        stage_file_cmd = stage_file.replace("/", "\\")
        excludes = self._excludes() or []
        cmd = "tar -a -cf %s" % stage_file_cmd
        for e in excludes:
            cmd += ' --exclude "%s"' % str(e).replace('"', "")
        for p in paths:
            cmd += ' "%s"' % str(p).replace('"', "")
        self.logger.info("[%s] [1/3] Windows 远端打包: %s", self.task_name, cmd)
        out, err, rc = _ssh_exec(client, cmd, timeout=7200)
        if rc != 0:
            raise RuntimeError(_tar_fail_msg(
                "Windows 打包", rc, err, cmd, extra="源主机: %s" % src["host"]))

        # 3) SFTP 断点续传拉回（Windows OpenSSH SFTP 接受正斜杠路径）
        from core import remote_dump as _rd
        self.logger.info("[%s] [2/3] SFTP 拉回 Windows 打包产物: %s",
                         self.task_name, stage_file)
        t0 = time.time()
        res = _rd.pull_artifact_streaming(
            client, stage_file, archive_path, task=self.task,
            key="file.win.tar", db_type="file_win", host_key=src["host"],
            stable_secs=3, label="Windows tar 包", min_size=1)
        self.logger.info("[%s] [3/3] 归档落盘完成: %s (%s, %.1fs, resumed=%s)",
                         self.task_name, archive_path,
                         db.human_size(res.get("size") or 0),
                         time.time() - t0, res.get("resumed"))

        # 4) 清理远端暂存（零残留）
        _ssh_exec(client, 'if exist "%s" del /f /q "%s"'
                  % (stage_file_cmd, stage_file_cmd), timeout=30)

    def _tar_remote_to_local_dedup(self, src: dict, archive_path: str) -> dict:
        """源端传输去重通道（远程 → 本地，文件级）：重复文件不走网络。

        流程：远端只读清单（find+sha256sum+stat，零 agent 零临时文件）→
        平台比对文件库（.dedup_store/files/<sha>）→ 仅新/变文件 SFTP 拉取 →
        平台侧重建标准 tar.gz（逐成员回读哈希硬核对）。

        与 4MB 固定块方案相比：tar/gzip 流式归档中任一文件变化会导致其后
        全部块移位（业界用变长块 CDC 解决，零 agent 远端无法实现）；文件级
        粒度无移位问题，未变文件 100% 命中——日变化率 3% 场景实传即 ~3%。

        返回统计 dict；任何异常向上抛出，由 _tar_remote_to_local 回退流式。
        """
        from core import dedup_source as ds

        self.logger.info("[%s] [1/4] 源端去重通道(文件级): 连接 %s",
                         self.task_name, src["host"])
        client = _get_ssh_client(src["host"])
        pairs = self._resolve_src_pairs(src)
        src_paths = [p for p, _kind in pairs]

        def exec_fn(c: str):
            return _ssh_exec(client, c, timeout=3600)

        self.logger.info("[%s] [2/4] 远端只读清单（find+sha256sum）…",
                         self.task_name)
        manifest = ds.remote_file_manifest(exec_fn, src_paths)
        n_files = sum(len(s["files"]) for s in manifest["sources"])

        self.logger.info("[%s] [3/4] 清单就绪（%d 文件），比对文件库拉取差异…",
                         self.task_name, n_files)
        cycle_id = self._dedup_cycle_id()
        local_map, stats = ds.pull_files_dedup(
            client, manifest, task_id=self.task.get("id"),
            excludes=self._excludes(), cycle_id=cycle_id)

        self.logger.info("[%s] [4/4] 平台重建 tar + 回读校验…", self.task_name)
        vr = ds.build_tar_from_manifest(manifest, local_map, archive_path,
                                        excludes=self._excludes())
        stats["verified_files"] = vr["verified_files"]
        self._dedup_stats = stats
        self.logger.info(
            "[%s] 源端去重完成: 逻辑 %s / 实传 %s（节省 %s%%，"
            "命中 %d / 拉取 %d / 回读校验 %d）",
            self.task_name, db.human_size(stats["logical_bytes"]),
            db.human_size(stats["transferred_bytes"]), stats["ratio_pct"],
            stats["hit_blocks"], stats["fetched_blocks"],
            stats["verified_files"])
        return stats

    def _tar_remote_to_remote(self, src: dict, dst: dict, archive_path: str,
                              entries=None):
        """远程 → 远程：源打包 → 本机临时文件（流式）→ SFTP 上传 → 目标解压。

        两处关键约束：
        1. **不把整包读进内存**（此前 `tar stdout` 全量 bytes + 再整包传目标，
           大目录会撑爆平台内存）；
        2. 本机中转文件放在**归档同目录**而非 /tmp —— /tmp 常是小分区/tmpfs，
           大包会直接写满报 ENOSPC。
        """
        pairs = self._resolve_src_pairs(src)
        ents = entries if entries is not None else _src_entries(pairs)
        cmd = (_build_tar_cmd_entries(ents, self._excludes())
               if len(ents) > 1 else _build_tar_cmd(pairs, self._excludes()))
        client_src = _get_ssh_client(src["host"])
        dst_dir = (dst.get("path") or "/").rstrip("/") or "/"

        parent = os.path.dirname(archive_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_arc = tempfile.mkstemp(prefix=".tmp_up_", suffix=".tar.gz", dir=parent)
        os.close(fd)
        remote_tmp = ""
        try:
            # ---- 1) 源端打包，流式落到本机临时文件 ----
            self.logger.info("[%s] [1/4] 源端打包: %s", self.task_name, cmd)
            # 中转模式：流式 + 瞬时故障重试 + 任务限速（staged 不适用——
            # 本机临时文件即中转，无需远端二次落盘）
            r = _pull_stream_with_retry(
                client_src, cmd, tmp_arc,
                rate_kbps=self.bandwidth_limit,
                logger=self.logger, label=self.task_name)
            if r.get("rc") != 0:
                raise RuntimeError(_tar_fail_msg(
                    "源打包", r.get("rc") or -1, r.get("err"), cmd,
                    extra="源主机: %s" % src["host"]))
            size = os.path.getsize(tmp_arc)
            self.logger.info("[%s] [2/4] 源端打包完成: %s",
                             self.task_name, db.human_size(size))

            # ---- 2) 上传到目标主机（SFTP 流式，不经内存） ----
            client_dst = _get_ssh_client(dst["host"])
            q_dir = shlex.quote(dst_dir)
            _, e, rc = _ssh_exec(client_dst, "mkdir -p %s" % q_dir, timeout=60)
            if rc != 0:
                raise RuntimeError(_tar_fail_msg(
                    "创建目标目录", rc, e, "mkdir -p %s" % dst_dir,
                    extra="目标主机: %s" % dst["host"]))
            remote_tmp = "%s/.bp_upload_%d_%d.tar.gz" % (dst_dir, int(time.time()),
                                                         os.getpid())
            self.logger.info("[%s] [3/4] 上传到目标主机 %s:%s",
                             self.task_name, dst["host"], remote_tmp)
            sftp = client_dst.open_sftp()
            try:
                with open(tmp_arc, "rb") as fh:
                    sftp.putfo(fh, remote_tmp)
            finally:
                sftp.close()

            # ---- 3) 目标端解压并清理临时包 ----
            xcmd = ("tar -C %s -xzf %s && rm -f %s"
                    % (q_dir, shlex.quote(remote_tmp), shlex.quote(remote_tmp)))
            _, e2, rc2 = _ssh_exec(client_dst, xcmd, timeout=1800)
            if rc2 != 0:
                raise RuntimeError(_tar_fail_msg(
                    "目标解压", rc2, e2, xcmd,
                    extra="目标: %s:%s" % (dst["host"], dst_dir)))
            remote_tmp = ""

            # ---- 4) 本地留档（原子替换，保持既有"本机也存一份"的语义） ----
            if os.path.exists(archive_path):
                os.unlink(archive_path)
            os.replace(tmp_arc, archive_path)
            self.logger.info("[%s] [4/4] 本地留档: %s", self.task_name, archive_path)
        finally:
            try:
                if os.path.exists(tmp_arc):
                    os.unlink(tmp_arc)
            except OSError:
                pass
            if remote_tmp:
                try:
                    _ssh_exec(_get_ssh_client(dst["host"]),
                              "rm -f %s" % shlex.quote(remote_tmp), timeout=30)
                except Exception:
                    pass

    # ---------------- 恢复 ----------------

    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        if self.task.get("demo_only"):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")

        # 块级产物：block://job/<id> → 按清单逐成员恢复并校验 sha256
        if str(backup_path or "").startswith("block://job/"):
            from core import block_backup as _bb
            t0 = time.time()
            try:
                job_id = int(str(backup_path).rsplit("/", 1)[-1])
                target = (kwargs.get("target_dir") or kwargs.get("target_db")
                          or kwargs.get("target_host") or "")
                res = _bb.restore(job_id, target_root=target, verify=True)
            except Exception as exc:        # noqa: BLE001
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    duration_sec=round(time.time() - t0, 2),
                    message="块级恢复失败: %s" % (str(exc) or type(exc).__name__))
            return BackupResult(
                success=bool(res.get("ok")),
                status=(BackupStatus.SUCCESS if res.get("ok")
                        else BackupStatus.FAILED),
                backup_path=backup_path,
                size_bytes=int(res.get("bytes") or 0),
                duration_sec=round(time.time() - t0, 2),
                message=res.get("message") or "")

        # 0) 跨主机恢复：按恢复链(全量+增量) SFTP 推送 → 远程依次解压 → 应用删除清单
        target_host_info = kwargs.get("target_host_info")
        if target_host_info:
            # 兜底目标目录不写 /tmp（tmpfs 会吃内存、且重启即丢）：
            # 正常调用方都会显式传目标目录，这里只是防御性默认值。
            target_dir = (kwargs.get("target_db") or kwargs.get("target_host")
                          or "/var/tmp/aidbm_restore")
            return self._try_file_cross_host_restore(
                backup_path, target_host_info, target_dir, kwargs)

        target = kwargs.get("target_db") or kwargs.get("target_host") or ""
        if not target:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="恢复失败：未指定目标目录（使用 target_db 字段）",
            )

        # 0.5) 镜像备份目录产物：树结构与源一致 → 直接复制回目标即恢复
        #      （AXUS「快速恢复：复制文件夹即恢复」语义；latest 视图亦可整体复制）
        if os.path.isdir(backup_path):
            try:
                os.makedirs(target, exist_ok=True)
                n = 0
                for root, _dirs, files in os.walk(backup_path):
                    rel = os.path.relpath(root, backup_path)
                    dst_root = target if rel == "." else os.path.join(target, rel)
                    os.makedirs(dst_root, exist_ok=True)
                    for f in files:
                        if f == ".deleted.txt":
                            continue
                        shutil.copy2(os.path.join(root, f),
                                     os.path.join(dst_root, f))
                        n += 1
                self.logger.info("[%s] 镜像恢复完成: %s → %s（%d 文件）",
                                 self.task_name, backup_path, target, n)
                return BackupResult(
                    success=True, status=BackupStatus.SUCCESS,
                    backup_path=backup_path,
                    message=f"镜像恢复完成: {n} 个文件已复制到 {target}"
                            f"（目录结构与源一致）",
                )
            except Exception as e:  # noqa: BLE001
                self.logger.error("[%s] 镜像恢复失败: %s", self.task_name, e)
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=f"镜像恢复失败: {str(e) or type(e).__name__}")

        # 1) 构建恢复链：增量恢复必须先回全量，再按时间顺序应用增量
        #    PITR 场景由 PITRRestore 传入 chain_override（journal 精确解析结果），
        #    绕开对 backup_records 的模糊扫描，避免高频实时增量被 LIMIT 截断。
        chain = self._build_restore_chain(backup_path,
                                          chain_override=kwargs.get("chain_override"))
        if not chain:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="恢复失败：未找到可恢复的备份链",
            )

        self.logger.info(
            "[%s] 文件恢复链: %s -> %s (共 %d 个归档)",
            self.task_name, chain, target, len(chain),
        )
        only = [str(x).strip() for x in (kwargs.get("only_paths") or [])
                if str(x).strip()]
        if only:
            self.logger.info("[%s] 按路径选择恢复（保留原层级）: %s",
                             self.task_name, ", ".join(only[:10]))
        try:
            os.makedirs(target, exist_ok=True)
            picked = 0
            for item in chain:
                self.logger.info("[%s] 解压归档: %s", self.task_name, item)
                _n = self._extract_archive(item, target, only=only or None)
                if _n and _n > 0:
                    picked += _n
                # 应用增量删除清单（.deleted.txt），保证恢复结果与源最终状态一致
                deleted = self._read_deleted_manifest(item)
                if deleted:
                    self._apply_deleted(target, deleted)
            types = ", ".join(
                "增量" if "_inc" in os.path.basename(p) else "全量" for p in chain
            )
            if only:
                types += ("；仅恢复匹配 %d 条（条件 %s，保留原目录层级）"
                          % (picked, ", ".join(only[:5])))
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path,
                message=f"已恢复至 {target} | 链: {types}",
            )
        except Exception as e:
            self.logger.error("[%s] 文件恢复失败: %s", self.task_name, e)
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                message=f"文件恢复失败: {e}",
            )

    def _try_file_cross_host_restore(self, backup_path: str, target_host_info: dict,
                                     target_dir: str, kwargs: dict = None) -> BackupResult:
        """文件跨主机链式恢复：SFTP 推送恢复链(全量+增量) → 远程依次解压 → 应用删除清单。"""
        # 记录缺产物路径时 os.path.isdir(None) 会抛 TypeError 掩盖真实原因
        if not backup_path:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="恢复失败：备份记录缺少产物路径（backup_path 为空）")
        from core import cross_host
        from core import db as _db
        kwargs = kwargs or {}
        # 镜像备份目录产物（mirror_full_*/mirror_inc_*/mirror_latest）：跨主机
        # 不能像本机那样整树复制 → 本地 tar 打包为临时归档，复用下方
        # 「SFTP 推送 + 远程解压」链路；打包排除 .deleted.txt（镜像树已是
        # 最终视图，删除清单已应用过，不能再次应用）。
        tmp_pack = None
        if os.path.isdir(backup_path):
            import tarfile as _tarfile
            import tempfile
            tmp_pack = os.path.join(
                tempfile.gettempdir(), "mirror_push_%s.tar.gz"
                % time.strftime("%Y%m%d%H%M%S"))
            self.logger.info("[%s] 镜像目录产物跨主机恢复: 打包 %s -> %s",
                             self.task_name, backup_path, tmp_pack)
            with _tarfile.open(tmp_pack, "w:gz") as tf:
                for root, _dirs, files in os.walk(backup_path):
                    for f in files:
                        if f == ".deleted.txt":
                            continue
                        full = os.path.join(root, f)
                        tf.add(full, arcname=os.path.relpath(full, backup_path))
            chain = [tmp_pack]
        else:
            try:
                chain = self._build_restore_chain(
                    backup_path, chain_override=kwargs.get("chain_override"))
            except Exception as e:
                self.logger.warning("[%s] 构建恢复链失败，仅恢复当前归档: %s",
                                    self.task_name, e)
                chain = []

        if not chain:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, message="恢复失败：未找到可恢复的备份链",
            )
        target = dict(target_host_info)
        target["password"] = _db.decrypt_secret(target.get("password") or "")
        # Windows 恢复目标：tar.exe 解包（cmd 语法），SFTP 推送路径用 C:/ 形态
        is_win_target = str((target_host_info or {}).get("os_type") or ""
                            ).lower() == "windows"

        def log(msg):
            self.logger.info("[%s] %s", self.task_name, msg)

        client = None
        remote_tmp_files = []
        try:
            client = cross_host._build_ssh(target)
            # 推送链的远端落脚点必须是任务暂存目录：此前写死 /tmp，客户机 /tmp
            # 常是 tmpfs 或根分区，整链（全量+增量）推上去会直接撑爆。
            from core import remote_dump as _rd
            _stage_task = cross_host._stage_task_for(target, self.task)
            try:
                _need = int(sum(os.path.getsize(p) for p in chain) * 1.2)
            except Exception:
                _need = 0
            try:
                if is_win_target:
                    # Windows 目标没有 /tmp：走 %ProgramData%\AIDBM\stage
                    # （不再落 C:/Windows/Temp），并按盘可用空间预检
                    _stage_dir, _warn = _rd.prepare_stage_win(
                        client, _stage_task, label="Windows 文件恢复链",
                        need_bytes=_need)
                else:
                    # 统一入口：解析（含 tmpfs 规避）+ 建目录 + 空间预检
                    _stage_dir, _warn = _rd.prepare_stage(
                        client, _stage_task, "file_restore",
                        label="文件跨主机恢复链", need_bytes=_need)
            except RuntimeError as _e:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message=f"目标主机暂存空间不足，恢复未开始：{_e}")
            if _warn:
                self.logger.warning("[%s] %s", self.task_name, _warn)
            for idx, item in enumerate(chain, 1):
                base = os.path.basename(item)
                if is_win_target:
                    if kwargs.get("only_paths"):
                        return BackupResult(
                            success=False, status=BackupStatus.FAILED,
                            backup_path=backup_path,
                            message=("Windows 恢复目标不支持「按路径选择恢复」："
                                     "其自带的 tar.exe 不解析 --wildcards。请先整份"
                                     "恢复，或在 Linux 目标上做选择性恢复"))
                    remote_tmp = ("%s/bk_restore_%s_%d_%s"
                                  % (_stage_dir, time.strftime('%Y%m%d%H%M%S'),
                                     idx, base))
                    log(f"SFTP 上传 {idx}/{len(chain)}: {item} -> {remote_tmp}")
                    cross_host._sftp_upload(client, item, remote_tmp, log)
                    remote_tmp_files.append(remote_tmp)
                    tdir = str(target_dir).replace("/", "\\")
                    cmd = (f'if not exist "{tdir}" mkdir "{tdir}" & '
                           f'tar -xf "{remote_tmp}" -C "{tdir}" & echo OK {idx}')
                    _o, _e, rc = cross_host._remote_exec_logged(
                        client, cmd, timeout=3600, log=log)
                    if rc != 0:
                        raise RuntimeError(
                            f"Windows 远程解压失败(rc={rc}): "
                            f"{(_e or b'').decode('utf-8', 'replace')[:200]}")
                else:
                    remote_tmp = (f"{_stage_dir}/bk_restore_"
                                  f"{time.strftime('%Y%m%d%H%M%S')}_{idx}_{base}")
                    log(f"SFTP 上传 {idx}/{len(chain)}: {item} -> {remote_tmp}")
                    cross_host._sftp_upload(client, item, remote_tmp, log)
                    remote_tmp_files.append(remote_tmp)
                    _only = [str(x).strip() for x in
                             (kwargs.get("only_paths") or []) if str(x).strip()]
                    _wild = ""
                    if _only:
                        # 先解析归档成员，再只传精确成员名（避免 tar 对未命中
                        # 模式返回 rc=2 造成「已解出却报失败」，也避免各版本
                        # wildcard/`./` 前缀语义差异）。成员名原样传入 →
                        # 解包后仍是原多级层级。
                        import shlex as _shq
                        _sel = self._select_members(item, _only)
                        if not _sel:
                            return BackupResult(
                                success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                message=("按路径选择恢复：归档里没有匹配的条目"
                                         "（条件 %s）" % ", ".join(_only[:5])))
                        self.logger.info(
                            "[%s] 按路径选择恢复：命中 %d 个条目（条件 %s）",
                            self.task_name, len(_sel), ", ".join(_only[:5]))
                        _wild = " " + " ".join(_shq.quote(x) for x in _sel) + " "
                    if _only:
                        # 选择恢复：**以解出的文件数为准**判定成败。
                        # 原因：远端 tar（libarchive/GNU 混合环境）对每个参数都可能
                        # 报 “not found in archive” 并返回 2，但文件其实已解出；
                        # 只看 rc 会把成功判成失败（2026-11-29 实测）。
                        _expect_files = len([x for x in _sel if not x.endswith("/")])
                        cmd = (f"mkdir -p '{target_dir}' && "
                               f"tar -xzf '{remote_tmp}' -C '{target_dir}' "
                               f"{_wild}"
                               f"--exclude='.deleted.txt' "
                               f"--exclude='.rt_deleted.txt' 2>&1; "
                               f"echo RC=$?; "
                               f"echo HAVE=$(find '{target_dir}' -type f | wc -l)")
                        _o, _e, rc = cross_host._remote_exec_logged(
                            client, cmd, timeout=3600, log=log)
                        _txt = (_o or b"").decode("utf-8", "replace") \
                            if isinstance(_o, (bytes, bytearray)) else str(_o or "")
                        _have = 0
                        for _line in _txt.splitlines():
                            if _line.strip().startswith("HAVE="):
                                try:
                                    _have = int(_line.split("=", 1)[1].strip())
                                except (TypeError, ValueError):
                                    _have = 0
                        if _have < _expect_files:
                            raise RuntimeError(
                                "远程选择恢复未完成：目标机仅有 %d 个文件，"
                                "期望 %d（tar 输出：%s）"
                                % (_have, _expect_files,
                                   (_e or b"").decode("utf-8", "replace")[:200]
                                   if isinstance(_e, (bytes, bytearray))
                                   else str(_e or "")[:200]))
                        log(f"选择恢复完成：目标机解出 {_have} 个文件"
                            f"（命中 {len(_sel)} 个成员）")
                    else:
                        cmd = (f"mkdir -p '{target_dir}' && "
                               f"tar -xzf '{remote_tmp}' -C '{target_dir}' "
                               f"{_wild}"
                               f"--exclude='.deleted.txt' "
                               f"--exclude='.rt_deleted.txt' "
                               f"&& echo 'OK {idx} {base}'")
                        _o, _e, rc = cross_host._remote_exec_logged(
                            client, cmd, timeout=3600, log=log)
                        if rc != 0:
                            raise RuntimeError(
                                f"远程解压失败(rc={rc}): "
                                f"{(_e or b'').decode('utf-8', 'replace')[:200]}")
                # 应用增量删除清单：Windows 目标无 python3，改用 PowerShell
                # -EncodedCommand（纯 ASCII，中文路径不受代码页影响）。
                if is_win_target:
                    from core.engines import win_file as _wf
                    del_cmd = _wf.win_delete_command(
                        str(target_dir), _wf.read_deleted_manifest(item))
                else:
                    del_cmd = self._remote_deleted_cmd(remote_tmp, target_dir)
                if del_cmd:
                    _o2, _e2, rc2 = cross_host._remote_exec_logged(
                        client, del_cmd, timeout=600, log=log)
                    if rc2 != 0:
                        log(f"远程应用删除清单警告(rc={rc2}): "
                            f"{(_e2 or b'').decode('utf-8', 'replace')[:200]}")
            types = ",".join(
                "增量" if "_inc" in os.path.basename(p) else "全量" for p in chain)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path,
                message=f"已恢复至 {target.get('hostname')}:{target_dir} | 链: {types}",
            )
        except Exception as e:
            self.logger.error("[%s] 文件跨主机恢复失败: %s", self.task_name, e)
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, message=f"跨主机恢复失败: {e}",
            )
        finally:
            # 清理镜像目录打包的临时归档
            if tmp_pack and os.path.exists(tmp_pack):
                try:
                    os.remove(tmp_pack)
                except OSError:
                    pass

            if client:
                try:
                    if remote_tmp_files:
                        if is_win_target:
                            # 必须走 SFTP 删：恢复包名里带任务名（中文），
                            # 经 SSH 传给 cmd.exe 后按 GBK 解析会匹配不到，
                            # 导致整包永久留在目标机（2026-11-28 真机实测）。
                            try:
                                _sf = client.open_sftp()
                                try:
                                    for p in remote_tmp_files:
                                        try:
                                            _sf.remove(p)
                                        except Exception:  # noqa: BLE001
                                            pass
                                finally:
                                    _sf.close()
                            except Exception:  # noqa: BLE001
                                pass
                        else:
                            rm_cmd = " ".join(f"'{p}'" for p in remote_tmp_files)
                            rm_cmd = f"rm -f {rm_cmd} 2>/dev/null; true"
                            cross_host._remote_exec_logged(
                                client, rm_cmd,
                                timeout=120, log=lambda x: None)
                except Exception:
                    pass
                try:
                    client.close()
                except Exception:
                    pass

    @staticmethod
    def _remote_deleted_cmd(remote_arc: str, target_dir: str) -> str:
        """构造远程命令：从增量归档读取删除清单并在目标目录删除（base64 内嵌 Python 脚本）。"""
        import base64
        script = (
            "import os, tarfile\n"
            f"arc = {remote_arc!r}\n"
            f"d = {target_dir!r}\n"
            "try:\n"
            "    tf = tarfile.open(arc, 'r:*')\n"
            "except Exception:\n"
            "    raise SystemExit(0)\n"
            "deleted = 0\n"
            "for name in ('.deleted.txt', '.rt_deleted.txt'):\n"
            "    try:\n"
            "        m = tf.getmember(name)\n"
            "    except KeyError:\n"
            "        continue\n"
            "    data = tf.extractfile(m).read().decode('utf-8', 'replace')\n"
            "    for line in data.splitlines():\n"
            "        line = line.strip()\n"
            "        if not line:\n"
            "            continue\n"
            "        p = os.path.join(d, line.replace('\\\\', os.sep))\n"
            "        try:\n"
            "            if os.path.islink(p) or os.path.isfile(p):\n"
            "                os.unlink(p)\n"
            "            elif os.path.isdir(p):\n"
            "                os.rmdir(p)\n"
            "            else:\n"
            "                continue\n"
            "            deleted += 1\n"
            "            print('del', line)\n"
            "        except OSError:\n"
            "            pass\n"
            "print('DELETED_COUNT', deleted)\n"
        )
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        return f"echo {b64} | base64 -d | python3 -"

    def _build_restore_chain(self, backup_path: str,
                             chain_override: List[str] = None) -> List[str]:
        """根据备份路径构建恢复链。
        - 全量 -> [full]
        - 增量 -> [full, inc1, inc2, ..., selected_inc]（按 started_at 排序）
        支持跨任务：只要源路径相同，即可找到对应全量基准。
        若找不到库记录（如手动传入路径），直接返回 [backup_path]。

        Args:
            backup_path: 目标归档路径。
            chain_override: 由上层（PITRRestore）解析好的精确链。非空时直接采用，
                仅做「文件存在性」过滤，不再查询 backup_records。
        """
        if chain_override:
            chain = []
            for item in chain_override:
                if not item:
                    continue
                if os.path.exists(item) and item not in chain:
                    chain.append(item)
                elif not os.path.exists(item):
                    self.logger.warning("[%s] 恢复链缺失归档，已跳过: %s",
                                        self.task_name, item)
            if chain:
                return chain
            self.logger.warning("[%s] chain_override 全部缺失，回退自动解析",
                                self.task_name)

        if not backup_path or not os.path.exists(backup_path):
            return []
        norm = os.path.abspath(backup_path).replace("\\", "/")

        # 1) 尝试从快照直接拿到 last_full_path（最可靠，尤其跨任务场景）
        meta = self._load_snapshot_meta()
        last_full_from_snap = meta.get("last_full_path")

        # 2) 从数据库找到当前记录
        rec = db.query_one(
            "SELECT * FROM backup_records WHERE backup_path=? AND db_type='file' ORDER BY id DESC LIMIT 1",
            (norm,),
        )
        if not rec:
            # 退化成普通单文件恢复
            if last_full_from_snap and last_full_from_snap != backup_path and os.path.exists(last_full_from_snap):
                return [last_full_from_snap, backup_path]
            return [backup_path]

        # 当前是 full 就直接返回
        if rec.get("backup_type") == "full":
            return [backup_path]

        cur_started = rec.get("started_at") or ""
        cur_task_id = rec.get("task_id")

        # 3) 找全量基准：优先用快照里的 last_full_path，再按源路径匹配
        full_path = None
        full_started = ""
        if last_full_from_snap and os.path.exists(last_full_from_snap):
            full_path = last_full_from_snap
            # 尝试从数据库拿 started_at
            fr = db.query_one(
                "SELECT started_at FROM backup_records WHERE backup_path=? AND db_type='file' AND backup_type='full'",
                (last_full_from_snap.replace("\\", "/"),),
            )
            full_started = fr.get("started_at") or "" if fr else ""

        if not full_path and cur_task_id:
            # 同一任务内找最近的 full
            full_rec = db.query_one(
                "SELECT * FROM backup_records WHERE task_id=? AND db_type='file' "
                "AND backup_type='full' AND (started_at <= ? OR ? = '') "
                "AND backup_path IS NOT NULL AND backup_path != '' "
                "ORDER BY started_at DESC, id DESC LIMIT 1",
                (cur_task_id, cur_started, cur_started),
            )
            if full_rec:
                full_path = full_rec["backup_path"]
                full_started = full_rec.get("started_at") or ""

        if not full_path:
            # 按源路径匹配：解析当前任务源路径，在历史 full 记录中找相同源的最近一条
            src_key = self._source_config_key()
            if src_key:
                candidates = db.query(
                    "SELECT * FROM backup_records WHERE db_type='file' AND backup_type='full' "
                    "AND (started_at <= ? OR ? = '') AND backup_path IS NOT NULL AND backup_path != '' "
                    "ORDER BY started_at DESC, id DESC LIMIT 200",
                    (cur_started, cur_started),
                )
                for c in candidates:
                    if self._same_source(c.get("extra_options"), src_key):
                        full_path = c["backup_path"]
                        full_started = c.get("started_at") or ""
                        break

        if not full_path:
            # 没有全量基准，只能单独恢复这个增量（可能不完整）
            return [backup_path]

        # 4) 收集 full 之后到当前记录之间的所有增量（跨任务、同源）
        src_key = self._source_config_key()
        inc_rows = db.query(
            "SELECT * FROM backup_records WHERE db_type='file' AND backup_type='incremental' "
            "AND (started_at >= ? OR ? = '') AND (started_at <= ? OR ? = '') "
            "AND backup_path IS NOT NULL AND backup_path != '' "
            "ORDER BY started_at ASC, id ASC",
            (full_started, full_started, cur_started, cur_started),
        )
        chain = [full_path]
        for r in inc_rows:
            bp = r.get("backup_path")
            if bp and os.path.exists(bp) and self._same_source(r.get("extra_options"), src_key):
                if bp not in chain:
                    chain.append(bp)
        # 确保当前记录也在链中
        if chain[-1] != backup_path and os.path.exists(backup_path):
            chain.append(backup_path)
        return chain

    def _source_config_key(self) -> Tuple[str, ...]:
        """返回源配置标识（源类型 + 清理后的源路径/主机），用于跨任务匹配同源备份。"""
        src = self._parse_source()
        paths = sorted(src.get("paths") or [])
        host = src.get("host", "")
        return (src.get("type", "local"), host, tuple(paths))

    def _same_source(self, extra_options, target_key: Tuple[str, ...]) -> bool:
        """判断 extra_options 是否与目标源配置相同。"""
        if not extra_options:
            return False
        try:
            if isinstance(extra_options, str):
                extra = json.loads(extra_options)
            else:
                extra = extra_options
            src_type = extra.get("source_type", "local")
            host = extra.get("source_host", "")
            paths = sorted(self._clean_path(p) for p in (extra.get("source_paths") or []) if self._clean_path(p))
            return (src_type, host, tuple(paths)) == target_key
        except Exception:
            return False

    # ---------- 先进压缩辅助 ----------
    def _compress_file(self, src_path: str, dst_path: str, algo: str) -> None:
        """把未压缩 tar(src_path) 用 zstd/gzip 流式压缩为 dst_path（可逆）。

        开启限速（bandwidth_limit>0）且系统存在 pv 时，压缩前先用 pv 限速读取
        源文件，近似控制整体备份吞吐（落盘带宽）。
        """
        comp = self.pipe_compress(algo)
        pv = self._pv_throttle()
        if pv:
            # pv -L <bytes> src_path | comp  （限速读取 → 压缩落盘）
            cmd = pv + [src_path] + comp
            with open(dst_path, "wb") as fout:
                proc = subprocess.Popen(cmd, stdout=fout, stderr=subprocess.PIPE)
                _, err = proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"压缩失败({algo}): {err.decode('utf-8','replace')[:300]}")
        else:
            with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
                proc = subprocess.Popen(comp, stdin=fin, stdout=fout,
                                         stderr=subprocess.PIPE)
                _, err = proc.communicate()
                if proc.returncode != 0:
                    raise RuntimeError(f"压缩失败({algo}): {err.decode('utf-8','replace')[:300]}")

    def _stash_original_size(self, archive_path: str, original: int) -> None:
        """把未压缩原始大小暂存到 <archive>.orig.size，供落库时读取压缩率。"""
        try:
            with open(archive_path + ".orig.size", "w", encoding="utf-8") as f:
                f.write(str(int(original)))
        except OSError:
            pass

    def _read_original_size(self, archive_path: str) -> int:
        """读取暂存的原始大小；不存在返回 0。"""
        p = archive_path + ".orig.size"
        try:
            if os.path.exists(p):
                return int(open(p, "r", encoding="utf-8").read().strip() or 0)
        except (OSError, ValueError):
            pass
        return 0

    def _final_archive_path(self, base_archive_path: str) -> str:
        """返回真正落盘的归档路径（带 .zst/.gz 后缀）。"""
        for suf in (".zst", ".gz", ""):
            cand = base_archive_path + suf
            if os.path.exists(cand):
                return cand
        return base_archive_path

    @staticmethod
    def _restore_filter(member, path=""):
        """恢复时过滤危险路径（防止路径穿越）与增量删除清单文件。Python 3.12+ tarfile 会传 2 个参数。"""
        mpath = member.name
        if mpath.startswith("/") or ".." in mpath:
            return None
        if os.path.basename(mpath) in (".deleted.txt", ".rt_deleted.txt"):
            return None
        return member

    # ---------- 合成全量（鼎甲迪备 §3.2 永久增量 / CDM 合成） ----------
    def synthesize_full(self, sets: list = None, target_storage_tier: int = None,
                        target_record_id: int = None) -> BackupResult:
        """把「全量 + 一串增量」合并为一份新的完整归档（合成全量）。

        文件备份的合成全量 = 按链顺序解压每个归档到临时目录，后写的同名文件
        覆盖先前的（增量语义），最后把临时目录重新打成一份 tar(.zst/.gz)。
        产物经 verify_record 校验后可直接作为新的全量基准即时恢复，中间增量
        副本由生命周期策略按 chain_status='merged' 回收，实现「一次全备永久增备」。

        返回 BackupResult：success 表示合成成功；simulated 恒为 False（真实合并）。
        """
        import shutil
        import tarfile

        sets = sets or self.list_sets()
        if not sets:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="无可用备份集用于合成")
        # 链头（full/synthetic_full）+ 其增量（parent_set_id 指向链头）
        base = next((s for s in sets
                     if s.get("set_type") in ("full", "synthetic_full")), None)
        if not base:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="找不到合成基准(full)")
        chain = [base] + [s for s in sets
                          if s.get("parent_set_id") == base["id"]
                          and s.get("set_type") == "incremental"]
        chain = [c for c in chain if c.get("object_key")
                 and os.path.isfile(c["object_key"])]
        if len(chain) < 2:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="增量链不足，无需合成")

        ts = self._timestamp()
        out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".syn_")
        try:
            # 1) 按链顺序解压到临时目录（增量覆盖全量，并应用增量删除清单）
            for c in chain:
                self._extract_archive(c["object_key"], tmp)
                self._apply_deleted(tmp, self._read_deleted_manifest(c["object_key"]))
            # 2) 重新打包成合成全量
            final = os.path.join(out_dir, f"{ts}__{self.task_name}__syn_full.tar")
            with tarfile.open(final, "w") as tf:
                for root, _dirs, files in os.walk(tmp):
                    for fn in files:
                        fp = os.path.join(root, fn)
                        arc = os.path.relpath(fp, tmp)
                        tf.add(fp, arcname=arc)
            # 3) 先进压缩（zstd 回退 gzip）
            algo = self._resolve_compress_algo()
            suffix = "" if algo == "none" else (".zst" if algo == "zstd" else ".gz")
            final_path = final + suffix
            self._compress_file(final, final_path, algo)
            self._stash_original_size(final_path, self._dir_size(tmp))
            size = os.path.getsize(final_path)
            checksum = db.sha256_file(final_path)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=final_path, size_bytes=size,
                original_size_bytes=self._dir_size(tmp),
                compress_algo=algo, checksum=checksum,
                simulated=False,
                message=f"合成全量完成（合并 {len(chain)-1} 个增量）| {db.human_size(size)}")
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"合成全量失败: {e}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ------------------------------------------------------- 按路径选择恢复
    @staticmethod
    def _norm_member_name(name: str) -> str:
        """归档成员名归一：去掉 ./ 前缀与首尾斜杠。"""
        return str(name or "").replace("\\", "/").lstrip("./").strip("/")

    @classmethod
    def _member_selected(cls, name: str, patterns: list) -> bool:
        """成员是否命中 ``only_paths``（精确 / 目录前缀 / glob 三选一即命中）。"""
        import fnmatch as _fn

        rel = cls._norm_member_name(name)
        if not rel:
            return False
        base = rel.rsplit("/", 1)[-1]
        # 祖先目录链（含自身）：glob 命中某个祖先目录时，其下所有成员都要包含。
        # 否则 `订单/*/11月`（通配到目录）只会选中目录成员本身，目录里的文件
        # 全被漏掉（2026-11-29 实测）。
        parts = rel.split("/")
        ancestors = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        for raw in patterns:
            pat = cls._norm_member_name(raw)
            if not pat:
                continue
            if rel == pat or rel.startswith(pat + "/"):
                return True
            if _fn.fnmatch(rel, pat) or _fn.fnmatch(base, pat):
                return True
            for anc in ancestors:
                if anc != rel and _fn.fnmatch(anc, pat):
                    return True
        return False

    def _list_archive_members(self, archive_path: str) -> list:
        """列出归档内成员名（.tar / .tar.gz / .tar.zst 都支持）。"""
        import subprocess
        import tarfile

        p = str(archive_path or "")
        if p.endswith(".zst"):
            # tarfile 不认 zstd：借系统 zstd 解流后只读目录
            try:
                pr = subprocess.run(
                    "zstd -dc %s | tar -t" % shlex.quote(p),
                    shell=True, capture_output=True, timeout=7200)
                if pr.returncode == 0:
                    return [x for x in pr.stdout.decode("utf-8", "replace")
                            .splitlines() if x.strip()]
            except Exception:      # noqa: BLE001 —— 回退 tarfile
                pass
        try:
            with tarfile.open(p, "r:*") as tf:
                # 目录成员在原归档里带尾斜杠（`./a/b/`）：tarfile 的 name 会
                # 去掉它，若原样回传给远端 tar 会报「归档中找不到」——补回来。
                return [(m.name + "/" if (m.isdir() and not m.name.endswith("/"))
                         else m.name) for m in tf.getmembers()]
        except Exception:      # noqa: BLE001
            return []

    def _select_members(self, archive_path: str, patterns: list) -> list:
        """按 only_paths 从归档里挑出精确成员名（保留原始写法，含 ./ 前缀）。"""
        names = self._list_archive_members(archive_path)
        if not names:
            return []
        return [n for n in names if self._member_selected(n, patterns)]

    def _extract_selected(self, tar_path: str, dest: str,
                          patterns: list) -> int:
        """只解出命中 patterns 的成员；**成员名原样保留**（多级层级不丢）。"""
        import tarfile

        os.makedirs(dest, exist_ok=True)
        with tarfile.open(tar_path, "r:*") as tf:
            members = [m for m in tf.getmembers()
                       if self._member_selected(m.name, patterns)]
            if not members:
                raise RuntimeError(
                    "按路径选择恢复：归档里没有匹配的条目（条件 %s）"
                    % ", ".join(str(p) for p in patterns[:5]))
            tf.extractall(dest, members=members, filter=self._restore_filter)
        return len(members)

    def _extract_archive(self, archive_path: str, dest: str,
                         only: list = None) -> int:
        """解压 .tar / .tar.gz / .tar.zst 到 dest（复用恢复路径的解压逻辑）。

        ``only`` 非空时只解出命中这些路径/目录/通配的成员，且**保留成员原有
        多级目录结构**（不会拍平到目标根）。返回解出的条目数（-1 表示全量）。
        """
        import tarfile
        import subprocess
        os.makedirs(dest, exist_ok=True)
        if archive_path.endswith((".zst", ".gz")) and not archive_path.endswith(".tar.gz"):
            algo = "zstd" if archive_path.endswith(".zst") else "gzip"
            dec = self.pipe_decompress(algo)
            fd, tmp_tar = tempfile.mkstemp(suffix=".tar")
            os.close(fd)
            proc = subprocess.Popen(dec, stdin=open(archive_path, "rb"),
                                    stdout=open(tmp_tar, "wb"),
                                    stderr=subprocess.PIPE)
            _, err = proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"解压失败: {err.decode('utf-8','replace')[:200]}")
            try:
                if only:
                    return self._extract_selected(tmp_tar, dest, only)
                self._extract_tar(tmp_tar, dest)
                return -1
            finally:
                try:
                    os.unlink(tmp_tar)
                except OSError:
                    pass
        if only:
            return self._extract_selected(archive_path, dest, only)
        self._extract_tar(archive_path, dest)
        return -1

    def _extract_tar(self, tar_path: str, dest: str) -> None:
        """优先系统 tar 解包（保稀疏洞与硬链接），失败回退 Python tarfile。

        Python tarfile 解包稀疏成员会把"洞"展开成实占（10MB 稀疏恢复成 10MB
        实文件）；GNU tar 会还原稀疏语义。系统 tar 不可用/失败时回退 tarfile
        （内容与大小仍一致，只是不保稀疏）。
        """
        import tarfile
        import subprocess
        if shutil.which("tar"):
            try:
                p = subprocess.run(["tar", "-xf", tar_path, "-C", dest],
                                   capture_output=True, timeout=3600)
                if p.returncode == 0:
                    return
            except Exception:                       # noqa: BLE001 —— 回退 tarfile
                pass
        with tarfile.open(tar_path, "r:*") as tf:
            tf.extractall(dest, filter=self._restore_filter)

    @staticmethod
    def _dir_size(path: str) -> int:
        total = 0
        for root, _d, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
        return total

    def list_databases(self) -> List[str]:
        """文件引擎无需列举库，返回空。"""
        return []
