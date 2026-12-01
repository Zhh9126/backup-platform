#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AIDBM 备份恢复 Agent（自研，零第三方依赖：仅 Python3 标准库）。

定位：与平台 SSH 通道并列的**代理执行通道**。数据库服务器上运行本 Agent
后，平台侧备份/恢复/文件传输全部经 Agent 完成，数据库服务器无需开放 SSH。

能力（对应平台 remote 执行器抽象）：
  1. 执行命令        POST /exec       {cmd, timeout} → {rc, out, err}
  2. 命令数据流      POST /exec-stream {cmd} → chunked stdout 流（备份大产物）
  3. 文件发送/接收   PUT /file / GET /file（分块 + 断点续传 + sha256 对账）
  4. 压缩            GET /file?gz=1（gzip 传输）；命令层平台自行组合 gzip/zstd
  5. 加密（合规）    payload AES-256-GCM（cryptography 可用时自动启用；
                     缺失降级 HMAC-SHA256 认证+完整性，能力自报 enc=false）

安全模型：
  - 每请求校验 X-AIDBM-Token（通道令牌，注册时生成）；
  - 启用加密时请求/响应体为 {"enc":1,"n":nonce,"ct":...} AES-GCM 信封，
    密钥 = HKDF-SHA256(token)；GCM 自带完整性（防篡改/防重放内容）；
  - 文件操作白名单目录（--allow-dirs，默认 /tmp /data /opt /home /var/tmp）；
  - exec 超时与输出上限保护；监听地址默认 0.0.0.0:8466，可用 --bind 收紧。

用法：
  python3 backup_agent.py --token <TOKEN> [--port 8466] [--bind 0.0.0.0]
  （生产用 scripts/install_agent.sh 部署为 systemd 服务）
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler

try:
    from http.server import ThreadingHTTPServer  # py3.7+
except ImportError:  # py3.6（CentOS7 等老系统）：线程化 HTTPServer 手工合成
    import socketserver
    from http.server import HTTPServer

    class ThreadingHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
        daemon_threads = True

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _HAS_AES = True
except Exception:
    _HAS_AES = False

VERSION = "1.5.0"  # 1.5.0: 新增 fs-watch（inotify 文件事件流，支撑文件 CDC）

# 运行形态自报：PyInstaller 冻结 / 便携包字节码（agent.pyc）/ 源码直跑
_argv0 = (sys.argv[0] if sys.argv else "") or ""
_DISTRIBUTION = ("single-executable" if getattr(sys, "frozen", False)
                 else ("bytecode-bundle" if _argv0.endswith(".pyc") else "source"))

# 统一插件集（与 backup_agent.py 一起打成单文件；离线可用、零外部依赖）
try:
    from plugins import describe as _plugin_describe, invoke as _plugin_invoke
    _HAS_PLUGINS = True
except Exception:
    _HAS_PLUGINS = False
    _plugin_describe = lambda state=None: []
    def _plugin_invoke(name, action, params, state=None):
        return {"ok": False, "error": "插件模块未随 Agent 打包"}


MAX_BODY = 16 * 1024 * 1024      # 请求体上限（JSON/分块上传均远小于此）
MAX_SYNC_OUT = 16 * 1024 * 1024          # /exec 同步输出上限（超出建议 exec-stream）
CHUNK = 512 * 1024                        # 流式块大小
# 平台标识：Windows 与 Linux/macOS 的 shell、进程树终止、路径白名单都不同
_IS_WIN = (os.name == "nt")

def _default_allow(is_windows: bool = None) -> list:
    """平台默认的文件操作白名单目录。

    Windows 给系统临时目录 + ProgramData（备份产物常用落点）；真实部署请用
    ``--allow-dirs`` 指定业务数据盘（如 D:\\data），否则文件类操作会因
    「路径不在白名单」被拒——这是刻意的最小权限默认值。
    注意：``os.path.join("C:", "\\\\", "x")`` 会把盘符丢掉（第二段是绝对
    路径），必须先拼成 ``C:\\`` 再 join，否则白名单变成 ``\\Windows\\Temp``
    永远匹配不到。
    """
    if (os.name == "nt") if is_windows is None else is_windows:
        drive = (os.environ.get("SystemDrive") or "C:").rstrip("\\")
        root = drive + (os.sep if os.sep in ("/", "\\") else "\\")
        return [
            os.path.join(root, "Windows", "Temp"),
            os.path.join(root, "ProgramData"),
            os.environ.get("TEMP") or os.path.join(root, "Temp"),
            os.path.join(root, "aidbm"),
        ]
    return ["/tmp", "/data", "/opt", "/home", "/var/tmp", "/backup",
            "/u01", "/pgdb", "/app"]


DEFAULT_ALLOW = _default_allow()


def _arch() -> str:
    """CPU 架构（Windows 无 os.uname，改用 platform.machine）。"""
    try:
        if hasattr(os, "uname"):
            return os.uname().machine
        import platform as _pl
        return _pl.machine() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _shell_argv(cmd: str) -> list:
    """按平台选择 shell 解释命令。

    此前硬编码 ``["bash", "-lc", cmd]``：Windows 上没有 bash，``Popen`` 直接
    抛 FileNotFoundError——整个执行通道（备份/恢复/巡检都走它）在 Windows
    上完全不可用。Windows 用 ``cmd.exe /c``（与平台侧 win_file 引擎生成的
    命令语法一致）。
    """
    if _IS_WIN:
        return ["cmd.exe", "/c", cmd]
    return ["bash", "-lc", cmd]


def derive_key(token: str) -> bytes:
    salt = b"aidbm-agent-salt-v1"
    prk = hmac.new(salt, token.encode("utf-8"), hashlib.sha256).digest()
    okm = b""
    t = b""
    i = 1
    while len(okm) < 32:
        t = hmac.new(prk, t + b"aidbm-agent-v1" + bytes([i]), hashlib.sha256).digest()
        okm += t
        i += 1
    return okm[:32]


class AgentState:
    token = ""
    key = None
    allow_dirs = DEFAULT_ALLOW
    # 活动流式子进程注册表 pid → Popen（exec-stream 断连即杀）
    active_procs = {}
    # 文件事件监听单例（inotify；平台按 seq 拉增量做文件 CDC）
    watcher = None

    @classmethod
    def path_allowed(cls, path: str) -> bool:
        rp = os.path.realpath(path)
        return any(rp == d or rp.startswith(d.rstrip("/") + "/")
                   for d in cls.allow_dirs)


# ---------------------------------------------------------------- 文件事件监听 #
# 为什么需要：文件"实时同步"若只靠平台定时扫描指纹，扫描间隔内的多次改写只能
# 留下最后状态，且大目录每轮全量哈希开销高。Agent 侧用 Linux inotify 记录
# **每一次**文件事件，平台按序拉增量即可做真正的持续保护（CDC 语义）。
# 无 Agent 的 SSH 通道继续走指纹轮询，两条路径并存、各自如实标注能力。
_IN_EVENTS = (
    (0x00000002, "modify"), (0x00000004, "attrib"), (0x00000008, "close_write"),
    (0x00000040, "moved_from"), (0x00000080, "moved_to"), (0x00000100, "create"),
    (0x00000200, "delete"), (0x00000400, "delete_self"),
    (0x00000800, "move_self"), (0x00008000, "ignored"),
)
_IN_WATCH_MASK = (0x00000002 | 0x00000004 | 0x00000008 | 0x00000040 |
                  0x00000080 | 0x00000100 | 0x00000200)
_IN_ISDIR = 0x40000000
_IN_Q_OVERFLOW = 0x00004000
_IN_CLOEXEC = 0x00080000
_IN_NONBLOCK = 0x00000800

_LIBC_CACHE = []


def _load_libc():
    """加载 libc 的 inotify 符号（失败返回 None → 平台侧降级轮询）。"""
    if _LIBC_CACHE:
        return _LIBC_CACHE[0]
    lib = None
    try:
        import ctypes
        import ctypes.util
        lib = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6",
                          use_errno=True)
        lib.inotify_init1.argtypes = [ctypes.c_int]
        lib.inotify_init1.restype = ctypes.c_int
        lib.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p,
                                          ctypes.c_uint32]
        lib.inotify_add_watch.restype = ctypes.c_int
        lib.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.inotify_rm_watch.restype = ctypes.c_int
        if lib.inotify_init1(0) < 0:
            lib = None
    except Exception:
        lib = None
    _LIBC_CACHE.append(lib)
    return lib


class _InotifyWatcher:
    """最小化 inotify 封装（ctypes 调 libc，零第三方依赖，离线可用）。

    Agent 只负责「记录发生了什么」（seq/时间/路径/事件类型），不做业务判断；
    平台拉增量后决定拉哪些文件、何时形成版本目录、如何对账。
    事件按 seq 单调递增，平台用 since 续拉（进程重启后 epoch 变化，平台据此
    做一次全量兜底，绝不假设"没拉到就等于没变化"）。
    """

    MAX_EVENTS = 50000          # ring buffer 上限，超出丢最旧并计入 dropped

    def __init__(self):
        self._lock = threading.Lock()
        self._events = []
        self._seq = 0
        self._dropped = 0
        self._fd = None
        self._thread = None
        self._running = False
        self._wd_path = {}
        self._roots = []
        self._epoch = 0
        self._last_error = ""

    # ---- 内部 ----
    def _add_tree(self, root):
        lib = _load_libc()
        if lib is None or self._fd is None:
            return 0
        added = 0
        stack = [root]
        while stack:
            p = stack.pop()
            if not os.path.isdir(p):
                continue
            wd = lib.inotify_add_watch(self._fd, p.encode("utf-8"), _IN_WATCH_MASK)
            if wd >= 0:
                self._wd_path[wd] = p
                added += 1
            try:
                for name in os.listdir(p):
                    fp = os.path.join(p, name)
                    if os.path.isdir(fp) and not os.path.islink(fp):
                        stack.append(fp)
            except OSError:
                continue
        return added

    def _on_event(self, wd, mask, name_bytes):
        if mask & _IN_Q_OVERFLOW:
            with self._lock:
                self._dropped += 1
            return
        base = self._wd_path.get(wd)
        if base is None:
            return
        if mask & 0x00008000:                        # IN_IGNORED：watch 被移除
            self._wd_path.pop(wd, None)
            return
        name = name_bytes.decode("utf-8", "replace")
        path = os.path.join(base, name) if name else base
        isdir = bool(mask & _IN_ISDIR)
        # 新目录要补挂，否则其内部后续变化看不到（递归监听的必备动作）
        if isdir and (mask & (0x00000100 | 0x00000080)):
            with self._lock:
                if self._running:
                    self._add_tree(path)
        for bit, label in _IN_EVENTS:
            if mask & bit and label != "ignored":
                self._append(path, label, isdir)

    def _append(self, path, label, isdir):
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "ts": time.time(),
                                 "path": path, "ev": label,
                                 "isdir": bool(isdir)})
            if len(self._events) > self.MAX_EVENTS:
                drop = len(self._events) - self.MAX_EVENTS
                del self._events[:drop]
                self._dropped += drop

    def _run(self, fd):
        import select
        import struct
        while self._running:
            try:
                r, _, _ = select.select([fd], [], [], 0.5)
            except Exception:
                break
            if not r:
                continue
            try:
                data = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not data:
                break
            off, total = 0, len(data)
            while off + 16 <= total and self._running:
                wd, mask, _cookie, ln = struct.unpack_from("iIII", data, off)
                off += 16
                name_bytes = data[off:off + ln].rstrip(b"\x00")
                off += ln
                self._on_event(wd, mask, name_bytes)

    # ---- 对外 ----
    def start(self, paths, epoch=None):
        with self._lock:
            if self._running:
                added = 0
                for p in paths or []:
                    if p not in self._roots:
                        self._roots.append(p)
                        added += self._add_tree(p)
                return {"running": True, "epoch": self._epoch,
                        "roots": list(self._roots), "seq": self._seq,
                        "watched_dirs": len(self._wd_path), "added": added}
            roots = [p for p in (paths or []) if os.path.isdir(p)]
            missing = [p for p in (paths or []) if p not in roots]
        if not roots:
            raise RuntimeError("没有可监听的目录（路径不存在或不是目录）: %s"
                               % ", ".join(missing or ["<empty>"]))
        lib = _load_libc()
        if lib is None:
            raise RuntimeError("当前系统不支持 inotify（非 Linux 或无 libc）")
        fd = lib.inotify_init1(_IN_CLOEXEC | _IN_NONBLOCK)
        if fd < 0:
            raise RuntimeError("inotify_init1 失败：无法创建 inotify 实例"
                               "（可能触达 fs.inotify.max_user_instances 上限）")
        with self._lock:
            self._fd = fd
            self._roots = list(roots)
            self._epoch = int(epoch or time.time())
            self._running = True
        n = self._add_tree(roots[0])
        for p in roots[1:]:
            n += self._add_tree(p)
        self._thread = threading.Thread(target=self._run, args=(fd,),
                                        name="fs-watch", daemon=True)
        self._thread.start()
        return {"running": True, "epoch": self._epoch, "roots": list(self._roots),
                "seq": self._seq, "watched_dirs": n, "missing": missing}

    def events(self, since=0, limit=2000):
        since = int(since or 0)
        limit = max(1, min(int(limit or 2000), 20000))
        with self._lock:
            # seq 单调递增且缓冲按序保存：按首条 seq 直接算偏移，避免大缓冲全遍历
            if self._events:
                first = self._events[0]["seq"]
                start = max(0, since - first + 1)
                out = self._events[start:start + limit]
            else:
                out = []
            next_seq = out[-1]["seq"] if out else since
            return {"epoch": self._epoch, "events": list(out), "next": next_seq,
                    "seq": self._seq, "dropped": self._dropped,
                    "buffered": len(self._events), "running": self._running,
                    "roots": list(self._roots)}

    def stop(self):
        with self._lock:
            self._running = False
            fd = self._fd
            self._fd = None
            self._wd_path = {}
        try:
            if fd is not None:
                os.close(fd)
        except OSError:
            pass
        t = self._thread
        if t is not None:
            t.join(timeout=2)
        self._thread = None
        return {"running": False, "seq": self._seq, "roots": []}

    def status(self):
        with self._lock:
            return {"running": self._running, "epoch": self._epoch,
                    "roots": list(self._roots), "seq": self._seq,
                    "dropped": self._dropped, "buffered": len(self._events),
                    "watched_dirs": len(self._wd_path),
                    "error": self._last_error,
                    "supported": _load_libc() is not None}


# 类定义后再绑定（AgentState 在 _InotifyWatcher 之前定义，无法前向引用）
AgentState.watcher = _InotifyWatcher()


def _kill_proc_group(p) -> None:
    """终止子进程及其整个进程组（rman/xtrabackup 等孙进程一并杀，不留孤儿）。

    Windows 没有进程组 kill（``os.killpg`` 不存在），改用 ``taskkill /T``
    递归终止进程树，否则超时/取消时会留下孤儿进程继续写备份文件。
    """
    try:
        if _IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15)
            return
        os.killpg(p.pid, 9)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def _capture_command(cmd, timeout):
    """持续排空输出但只保留有界前缀，超时回收整个进程组。"""
    process = subprocess.Popen(_shell_argv(cmd), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                               start_new_session=True)
    output, errors = bytearray(), bytearray()
    def drain(stream, buffer, maximum):
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                room = max(0, maximum - len(buffer))
                buffer.extend(chunk[:room])
        finally:
            stream.close()
    readers = [threading.Thread(target=drain, args=(process.stdout, output, MAX_SYNC_OUT), daemon=True),
               threading.Thread(target=drain, args=(process.stderr, errors, 256 * 1024), daemon=True)]
    for reader in readers:
        reader.start()
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_proc_group(process)
        process.wait()
        code = 124
    for reader in readers:
        reader.join(1)
    if any(reader.is_alive() for reader in readers):
        _kill_proc_group(process)
        for reader in readers:
            reader.join(1)
    if code == 124:
        errors.extend("\n[agent] 命令超时".encode())
    return code, bytes(output), bytes(errors[:256 * 1024])


def _seal(key: bytes, plaintext: bytes) -> bytes:
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, None)
    return json.dumps({"enc": 1, "n": base64.b64encode(nonce).decode(),
                       "ct": base64.b64encode(ct).decode()}).encode()


def _open_envelope(key: bytes, body: bytes):
    """解析请求体：enc 信封 → 明文 obj；明文必须携带 HMAC sig（强制）。

    安全约定（2026-11-02 安全评审）：HMAC 完整性是**必选项**——不带 sig 的
    明文请求一律 403（攻击者构造无 sig JSON 绕过完整性校验的路径已封死）。
    平台 SDK 在 AES 与明文降级两种模式下都签名。
    """
    try:
        obj = json.loads(body.decode("utf-8"))
    except Exception:
        raise ValueError("请求体不是合法 JSON")
    if isinstance(obj, dict) and obj.get("enc") == 1:
        if not _HAS_AES:
            raise PermissionError("agent 未启用 AES（cryptography 缺失）")
        pt = AESGCM(key).decrypt(base64.b64decode(obj["n"]),
                                 base64.b64decode(obj["ct"]), None)
        return json.loads(pt.decode("utf-8"))
    sig = None
    if isinstance(obj, dict) and "sig" in obj:
        sig = obj.pop("sig")
    if sig is None:
        raise PermissionError("缺少 HMAC 签名（明文请求必须携带 sig）")
    mac = hmac.new(key, json.dumps(obj, sort_keys=True).encode(),
                   hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mac, sig):
        raise PermissionError("HMAC 校验失败")
    return obj


class PayloadTooLarge(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AIDBM-Agent/" + VERSION

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):  # 静默默认访问日志（走自写审计）
        pass

    def _audit(self, msg):
        sys.stdout.write("[agent] %s %s\n" % (self.address_string(), msg))
        sys.stdout.flush()

    def _respond(self, code: int, obj, raw: bytes = None):
        """加密响应（AES 可用时），文件流走 raw 直发。

        加密封装失败时**不再静默裸奔**：降级明文但强制携带响应 HMAC
        （body 内嵌 sig），完整性与 token 鉴权永不缺位（安全评审 2026-11-02）。
        """
        if raw is not None:
            self.send_response(code)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        if _HAS_AES and AgentState.key:
            try:
                body = _seal(AgentState.key, body)
            except Exception:
                body = json.dumps(
                    {**obj, "sig": hmac.new(
                        AgentState.key,
                        json.dumps(obj, sort_keys=True).encode(),
                        hashlib.sha256).hexdigest()},
                    ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self) -> bool:
        tok = self.headers.get("X-AIDBM-Token", "")
        return bool(tok) and hmac.compare_digest(tok, AgentState.token)

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return b""
        # 请求体上限：/file 上传走分块（512KB/块）、JSON 请求都很小，
        # 无上限会把内存交给客户端（安全评审：OOM 风险）→ 超限 413。
        # 超限时先排空（上限 64MB）再响应，客户端才能收到完整 413
        # 而不是发送中途 EPIPE。
        if n > MAX_BODY:
            drained = 0
            while drained < n and drained < 64 * 1024 * 1024:
                blk = self.rfile.read(min(256 * 1024, n - drained))
                if not blk:
                    break
                drained += len(blk)
            raise PayloadTooLarge("请求体 %d 字节超过上限 %d" % (n, MAX_BODY))
        return self.rfile.read(n)

    # ---------- 路由 ----------
    def do_GET(self):
        try:
            if not self._auth():
                self._respond(401, {"error": "token 无效"})
                return
            path = self.path.split("?")[0]
            qs = {}
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        qs[k] = v
            if path in ("/health", "/capabilities"):
                caps = {
                    "version": VERSION, "hmac": "required", "enc": bool(_HAS_AES),
                    "algo": "AES-256-GCM" if _HAS_AES else "HMAC-SHA256",
                    "uptime_seconds": int(time.monotonic() - getattr(self.server, "started", time.monotonic())),
                    "distribution": _DISTRIBUTION,
                    "max_connections": getattr(self.server, "max_connections", 32),
                    "chunk": CHUNK, "python": sys.version.split()[0],
                    # 能力自报：平台据此做架构/压缩协商，不虚报未实现的特性
                    "os": sys.platform,
                    "arch": _arch(),
                    "allow_dirs": AgentState.allow_dirs,
                    "compress": ["gzip"],
                    # 下载侧文件指纹：平台据此做端到端 sha256 对账，
                    # 老版本插件不自报该特性时平台自动降级为大小校验。
                    "integrity": ["sha256"],
                    "features": ["exec", "exec-stream", "file-put", "file-get",
                                 "file-range", "cancel", "resume", "fs",
                                 "fs-digest", "plugin", "self-update",
                                 "fs-watch"],
                    # 统一插件能力自报：一个 Agent 支撑多块能力（块级 CDP /
                    # BMR / 应用整机），每项带 supported 与原因，不虚报
                    "plugins": _plugin_describe(AgentState) if _HAS_PLUGINS else [],
                    "plugin_api": "1.0" if _HAS_PLUGINS else "",
                }
                self._respond(200, caps)
                return
            if path == "/file":
                self._file_get(qs)
                return
            self._respond(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            try:
                self._respond(500, {"error": str(e)[:300]})
            except Exception:
                pass

    def do_POST(self):
        try:
            if not self._auth():
                self._respond(401, {"error": "token 无效"})
                return
            path = self.path.split("?")[0]
            if path == "/exec":
                self._exec()
            elif path == "/exec-stream":
                self._exec_stream()
            elif path == "/fs":
                self._fs()
            elif path == "/watch":
                self._watch()
            elif path == "/plugin":
                self._plugin_invoke()
            else:
                self._respond(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except PayloadTooLarge as e:
            self._respond(413, {"error": str(e)[:200]})
        except PermissionError as e:
            self._respond(403, {"error": str(e)})
        except Exception as e:
            try:
                self._respond(500, {"error": str(e)[:300]})
            except Exception:
                pass

    def do_PUT(self):
        try:
            if not self._auth():
                self._respond(401, {"error": "token 无效"})
                return
            if self.path.split("?")[0] == "/file":
                self._file_put()
            else:
                self._respond(404, {"error": "not found"})
        except PayloadTooLarge as e:
            self._respond(413, {"error": str(e)[:200]})
        except PermissionError as e:
            self._respond(403, {"error": str(e)})
        except Exception as e:
            try:
                self._respond(500, {"error": str(e)[:300]})
            except Exception:
                pass

    # ---------- 1) 执行命令 ----------
    def _exec(self):
        req = _open_envelope(AgentState.key, self._read_body())
        cmd = str(req.get("cmd") or "")
        timeout = min(int(req.get("timeout") or 600), 86400)
        if not cmd:
            self._respond(400, {"error": "cmd 必填"})
            return
        self._audit("exec command_sha256=%s" % hashlib.sha256(cmd.encode()).hexdigest())
        # py3.6 兼容：capture_output 是 3.7+ 特性（140 实测），用 PIPE
        rc, out, err = _capture_command(cmd, max(1, timeout))
        self._respond(200, {
            "rc": rc,
            "out": base64.b64encode(out).decode(),
            "err": base64.b64encode(err).decode(),
        })

    # ---------- 2) 命令数据流（大产物：stdout chunked 流出） ----------
    def _exec_stream(self):
        req = _open_envelope(AgentState.key, self._read_body())
        cmd = str(req.get("cmd") or "")
        timeout = min(int(req.get("timeout") or 0), 86400 * 2)
        if not cmd:
            self._respond(400, {"error": "cmd 必填"})
            return
        self._audit("exec-stream command_sha256=%s" % hashlib.sha256(cmd.encode()).hexdigest())
        # start_new_session：子进程独立进程组 —— 断连/取消/超时时 killpg
        # 把 rman/xtrabackup/mysqldump 等孙进程一并终止，不留孤儿（插件
        # 工程化第五关：协作式取消的服务端兜底，平台停止任务 → 关流 → 杀进程）
        p = subprocess.Popen(_shell_argv(cmd),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        AgentState.active_procs[str(p.pid)] = p
        sock = self.connection  # BaseHTTPRequestHandler 的原始 socket
        import select as _select
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError):
            AgentState.active_procs.pop(str(p.pid), None)
            _kill_proc_group(p)
            return

        def send_chunk(data: bytes):
            if not data:
                return
            self.wfile.write(("%x\r\n" % len(data)).encode() + data + b"\r\n")

        start = time.time()
        tail_err = b""
        # stderr 后台读线程：主循环只读 stdout；若 stderr 写满管道缓冲
        # 而无人消费，子进程写 stderr 会阻塞 → 整个命令死锁（安全评审）
        err_buf = []

        def _drain_stderr():
            try:
                while True:
                    b = p.stderr.read(64 * 1024)
                    if not b:
                        return
                    if sum(len(x) for x in err_buf) < 256 * 1024:
                        err_buf.append(b)
            except Exception:
                return

        err_th = threading.Thread(target=_drain_stderr, daemon=True)
        err_th.start()
        gone = False
        fd = p.stdout.fileno()
        while True:
            if gone:
                _kill_proc_group(p)
                self._audit("exec-stream: 客户端断开，已终止进程组 pid=%s (%s)"
                            % (p.pid, cmd[:80]))
                break
            if timeout and time.time() - start > timeout:
                _kill_proc_group(p)
                tail_err += "\n[agent] 流式执行超时".encode()
                break
            # select 同时监视子进程 stdout 与客户端 socket：客户端断开
            # （FIN/RST）时 socket 变为可读——即使子进程长时间无 stdout
            # 输出（RMAN 本地备份），也能秒级发现断连并终止，不让远端
            # 大备份在无人接收的情况下空跑占满磁盘
            try:
                r, _, _ = _select.select([fd, sock], [], [], 1.0)
            except (OSError, ValueError):
                gone = True
                continue
            if sock in r:
                # 平台不向本请求发送任何数据，socket 可读即对端断开
                try:
                    if not sock.recv(1, socket.MSG_PEEK):
                        gone = True
                except (ConnectionResetError, OSError):
                    gone = True
                if gone:
                    continue
            if fd in r:
                try:
                    chunk = os.read(fd, CHUNK)
                except OSError:
                    chunk = b""
                if chunk:
                    try:
                        send_chunk(chunk)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        gone = True
                else:
                    break  # stdout EOF：命令结束
            elif p.poll() is not None:
                break
        try:
            AgentState.active_procs.pop(str(p.pid), None)
        except Exception:
            pass
        if gone:
            return
        # 排空剩余输出
        try:
            while True:
                rest = os.read(fd, CHUNK)
                if not rest:
                    break
                send_chunk(rest)
        except (BrokenPipeError, ConnectionResetError, OSError):
            AgentState.active_procs.pop(str(p.pid), None)
            _kill_proc_group(p)
            return
        err_th.join(timeout=30)
        try:
            tail_err += b"".join(err_buf)[:128 * 1024]
        except Exception:
            pass
        rc = p.wait()
        tail = json.dumps({"__done": True, "rc": rc,
                           "err": base64.b64encode(tail_err).decode()}
                          ).encode("utf-8")
        try:
            send_chunk(tail)
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    # ---------- 3) 文件接收（PUT /file?path=&offset=&truncate=） ----------
    def _file_put(self):
        qs = {}
        if "?" in self.path:
            for kv in self.path.split("?", 1)[1].split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    qs[k] = v
        import urllib.parse
        path = urllib.parse.unquote(qs.get("path", ""))
        offset = int(qs.get("offset", "0") or 0)
        truncate = qs.get("truncate", "1") == "1"
        sha = qs.get("sha256", "")
        if not path or not AgentState.path_allowed(path):
            raise PermissionError("路径不在白名单: %s" % path)
        body = self._read_body()
        os.makedirs(os.path.dirname(path) or "/", exist_ok=True)
        mode = "r+b" if offset and os.path.exists(path) else (
            "wb" if truncate else "ab")
        if offset == 0 and truncate:
            mode = "wb"
        with open(path, mode if "b" in mode else "wb") as f:
            if offset:
                f.seek(offset)
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        size = os.path.getsize(path)
        ok = True
        if sha:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for blk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                    h.update(blk)
            ok = (h.hexdigest() == sha)
        self._audit("file-put: %s +%dB → %s%s" % (
            path, len(body), size, "" if ok else " [SHA不符]"))
        self._respond(200, {"size": size, "sha_ok": ok})

    # ---------- 4) 文件发送（GET /file?path=&offset=&gz=） ----------
    def _file_get(self, qs):
        import urllib.parse
        path = urllib.parse.unquote(qs.get("path", ""))
        offset = int(qs.get("offset", "0") or 0)
        use_gz = qs.get("gz", "0") == "1"
        # limit：只发「从 offset 起的最多 N 字节」。CDC 增量拉取要用它读
        # **正在被数据库追加写**的 binlog/WAL 文件：不带 limit 会一路读到
        # EOF，客户端看到的大小与 stat 快照不一致（文件在长），只能整段重传。
        # limit 与 gz 互斥（压缩流无法按原始字节偏移对齐），同时给出时忽略 gz。
        try:
            limit = int(qs.get("limit", "0") or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit > 0:
            use_gz = False
        if not path or not AgentState.path_allowed(path):
            raise PermissionError("路径不在白名单: %s" % path)
        if not os.path.isfile(path):
            self._respond(404, {"error": "文件不存在"})
            return
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-File-Size", str(size))
        if use_gz:
            self.send_header("X-Content-Gzip", "1")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self._audit("file-get: %s offset=%d gz=%s limit=%d"
                    % (path, offset, use_gz, limit))
        sent = 0
        remaining = limit if limit > 0 else -1
        if use_gz:
            import gzip as _gzip
            gzbuf = b""
            with open(path, "rb") as f:
                if offset:
                    f.seek(offset)
                gz_sink = _gzip.GzipFile(mode="wb", fileobj=_ChunkedSink(self), mtime=0)
                while True:
                    blk = f.read(4 * 1024 * 1024)
                    if not blk:
                        break
                    gz_sink.write(blk)
                    sent += len(blk)
                gz_sink.close()
        else:
            with open(path, "rb") as f:
                if offset:
                    f.seek(offset)
                while True:
                    want = CHUNK if remaining < 0 else min(CHUNK, remaining)
                    if want <= 0:
                        break
                    blk = f.read(want)
                    if not blk:
                        break
                    self._send_chunk(blk)
                    sent += len(blk)
                    if remaining > 0:
                        remaining -= len(blk)
        self._send_chunk(b"")
        self.wfile.flush()

    def _send_chunk(self, data: bytes):
        if data:
            self.wfile.write(("%x\r\n" % len(data)).encode() + data + b"\r\n")
        else:
            self.wfile.write(b"0\r\n\r\n")

    # ---------- 4.5) 统一插件路由（一个 Agent 多能力） ----------
    def _plugin_invoke(self):
        """POST /plugin {plugin, action, params} → 插件结果。

        与 exec/fs 共用 token+envelope 认证；插件内部按路径白名单约束，
        不支持的能力如实返回 unsupported，绝不伪装成功。
        """
        req = _open_envelope(AgentState.key, self._read_body())
        name = str(req.get("plugin") or "")
        action = str(req.get("action") or "")
        params = req.get("params") or {}
        if not name or not action:
            self._respond(400, {"ok": False, "error": "plugin/action 必填"})
            return
        # 插件可能操作路径：统一做白名单前置校验（若带 path/out/device 等）
        for k in ("path", "out", "device", "target_device"):
            v = params.get(k)
            if isinstance(v, str) and v and not v.startswith("/dev/"):
                if not AgentState.path_allowed(v):
                    raise PermissionError("插件参数 %s 路径不在白名单: %s" % (k, v))
        result = _plugin_invoke(name, action, params, AgentState)
        self._respond(200 if result.get("ok") else 400, result)

    # ---------- 5) 文件系统操作（remove/rename/mkdir） ----------
    def _fs(self):
        req = _open_envelope(AgentState.key, self._read_body())
        op = req.get("op")
        path = req.get("path", "")
        if not path or not AgentState.path_allowed(path):
            raise PermissionError("路径不在白名单: %s" % path)
        if op == "remove":
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            elif os.path.exists(path):
                os.remove(path)
            self._respond(200, {"ok": True})
        elif op == "rename":
            to = req.get("to", "")
            if not to or not AgentState.path_allowed(to):
                raise PermissionError("目标路径不在白名单")
            os.replace(path, to)
            self._respond(200, {"ok": True})
        elif op == "mkdir":
            os.makedirs(path, exist_ok=True)
            self._respond(200, {"ok": True})
        elif op == "stat":
            if os.path.exists(path):
                self._respond(200, {"exists": True,
                                    "size": os.path.getsize(path),
                                    "isdir": os.path.isdir(path)})
            else:
                self._respond(200, {"exists": False})
        elif op == "digest":
            # 下载侧端到端完整性：平台拉回产物后核对 sha256，防止断点续传 /
            # gzip 流中断后「字节少了但仍判成功」。超过 max_bytes 的大文件
            # 如实返回 sha256=None（平台降级为大小校验），绝不虚报。
            if not os.path.isfile(path):
                self._respond(200, {"exists": False})
                return
            size = os.path.getsize(path)
            max_bytes = int(req.get("max_bytes") or 0)
            if max_bytes and size > max_bytes:
                self._respond(200, {"exists": True, "size": size,
                                    "sha256": None, "skipped": "over_limit"})
                return
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for blk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                    h.update(blk)
            self._respond(200, {"exists": True, "size": size,
                                "sha256": h.hexdigest()})
        elif op == "chmod":
            os.chmod(path, int(req.get("mode", "644"), 8))
            self._respond(200, {"ok": True})
        elif op == "list":
            if not os.path.isdir(path):
                self._respond(200, {"entries": []})
                return
            entries = []
            for name in sorted(os.listdir(path)):
                fp = os.path.join(path, name)
                try:
                    st = os.stat(fp)
                    entries.append({"name": name, "size": st.st_size,
                                    "isdir": os.path.isdir(fp)})
                except OSError:
                    continue
            self._respond(200, {"entries": entries})
        else:
            self._respond(400, {"error": "未知 op"})


    def _watch(self):
        """文件事件监听（inotify）：start / events / stop / status。

        平台用法：开始持续保护时 start(paths)，之后按固定节奏 events(since)
        拉增量；since 由平台保存（重启后续拉不丢），epoch 用于识别 Agent 重启
        （epoch 变了说明缓冲已重置，平台必须做一次全量兜底）。
        """
        req = _open_envelope(AgentState.key, self._read_body())
        op = (req.get("op") or "events").strip()
        w = AgentState.watcher
        if w is None:
            self._respond(500, {"error": "监听器未初始化"})
            return
        if op == "start":
            paths = req.get("paths") or []
            if not isinstance(paths, list):
                self._respond(400, {"error": "paths 必须是目录列表"})
                return
            for p in paths:
                if not AgentState.path_allowed(p):
                    raise PermissionError("路径不在白名单: %s" % p)
            self._respond(200, w.start(paths, req.get("epoch")))
        elif op == "events":
            self._respond(200, w.events(req.get("since"), req.get("limit")))
        elif op == "stop":
            self._respond(200, w.stop())
        elif op == "status":
            self._respond(200, w.status())
        else:
            self._respond(400, {"error": "未知 op: %s" % op})


class _ChunkedSink:
    """gzip → chunked 输出适配。"""

    def __init__(self, handler):
        self.h = handler

    def write(self, data: bytes):
        if data:
            self.h.wfile.write(("%x\r\n" % len(data)).encode() + data + b"\r\n")


class BoundedHTTPServer(ThreadingHTTPServer):
    """连接线程受限，闲置连接不会无限占用线程和文件描述符。"""
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, handler, max_connections=32):
        self.max_connections = max_connections
        self.started = time.monotonic()
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(30)
        return connection, address

    def process_request(self, request, address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self._slots.release()


def main():
    ap = argparse.ArgumentParser(description="AIDBM 备份恢复 Agent")
    ap.add_argument("--version", action="version", version=VERSION)
    ap.add_argument("--token", default=os.environ.get("AIDBM_AGENT_TOKEN", ""),
                    help="通道令牌，也可通过 AIDBM_AGENT_TOKEN 提供")
    ap.add_argument("--max-connections", type=int, default=32)
    ap.add_argument("--port", type=int, default=8466)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--allow-dirs", default=",".join(DEFAULT_ALLOW),
                    help="文件操作白名单目录（逗号分隔）")
    args = ap.parse_args()
    if not args.token:
        ap.error("需设置 AIDBM_AGENT_TOKEN 或 --token")
    if not 1 <= args.port <= 65535 or not 1 <= args.max_connections <= 256:
        ap.error("port 需在 1..65535，max-connections 需在 1..256")
    AgentState.token = args.token
    AgentState.allow_dirs = [d.strip() for d in args.allow_dirs.split(",") if d.strip()]
    if _HAS_AES:
        AgentState.key = derive_key(args.token)
    else:
        AgentState.key = derive_key(args.token)  # HMAC 模式复用同一派生密钥
    srv = BoundedHTTPServer((args.bind, args.port), Handler, args.max_connections)
    srv.daemon_threads = True
    enc = "AES-256-GCM" if _HAS_AES else "HMAC-SHA256(降级)"
    print("[agent] AIDBM Agent %s listening on %s:%d enc=%s allow=%s" % (
        VERSION, args.bind, args.port, enc, AgentState.allow_dirs), flush=True)
    # 自更新线程（装一次即可长期跟随平台版本；未配置平台地址时静默不启用）
    try:
        from selfupdate import start_from_env as _start_selfupdate
        _start_selfupdate()
    except Exception as exc:  # noqa: BLE001
        print("[agent] 自更新未启动: %s" % exc, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
