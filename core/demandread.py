# -*- coding: utf-8 -*-
"""按需读（Demand Read）：分段磁盘缓存 + Singleflight + Unix Domain Socket 代理。

移植自 ZBackup Agent 的 ``internal/agent/demandread``（Go），按 AIDBM 的形态改写：
- Go 版跑在**客户端**（Agent 驻留），供 FUSE/即时恢复按需拉块；
- AIDBM 是零 Agent，这里跑在**平台侧**，给「挂载式即时恢复 / 按需取块」用：
  业务只需读文件中某个偏移，不必把整卷/整包还原出来。

核心机制（与 Go 版一一对应）：
| 机制 | 作用 |
|---|---|
| 按段缓存（默认 32MB 段） | 只缓存被读到的段，容量按 LRU 上限 |
| **Singleflight** | 同一段被多个请求同时需要时只下载一次 |
| sha256 校验 | 下载后校验段指纹，不符即丢弃（防脏数据进缓存） |
| 原子 rename | 先写 `.tmp` 再改名，避免读到半截文件 |
| **refCount 保护** | 正在被读的段不淘汰，避免读到一半文件被删 |
| 缓存目录 0700 + flock | 防其它用户读写、防多进程同时用同一缓存目录 |
| **SO_PEERCRED 校验** | UDS 只接受**同 UID** 的对端，防止别的账号借道读备份数据 |

诚实边界：本模块提供「按需读」的**机制**；把它接到 FUSE 挂载点需要额外实现
FUSE 回调（`fuse-python` 或内核 NBD），本轮只到「按 offset 读 + UDS 服务」这一层。
"""
import errno
import hashlib
import json
import logging
import os
import socket
import struct
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_MAX_CACHE_BYTES = 2 * 1024 ** 3
DEFAULT_SEGMENT_SIZE = 32 * 1024 ** 2
DEFAULT_SUB_BLOCK = 256 * 1024
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_DOWNLOAD_TTL = 45
DEFAULT_MIN_FREE_BYTES = 512 * 1024 ** 2


class DemandReadError(RuntimeError):
    pass


class _Inflight:
    __slots__ = ("event", "err")

    def __init__(self):
        self.event = threading.Event()
        self.err = None


class SegmentCache:
    """分段磁盘缓存（LRU + refCount + singleflight + sha256 校验）。"""

    def __init__(self, directory: str, max_bytes: int = 0,
                 max_concurrent: int = DEFAULT_MAX_CONCURRENT,
                 min_free_bytes: int = DEFAULT_MIN_FREE_BYTES):
        self.dir = os.path.abspath(directory)
        self.max_bytes = int(max_bytes or DEFAULT_MAX_CACHE_BYTES)
        self.min_free_bytes = int(min_free_bytes)
        self._sem = threading.BoundedSemaphore(max(1, int(max_concurrent)))
        # 必须是可重入锁：_download 持锁后调用 _evict，而 _evict 内部又要加锁
        # （Go 版用 Mutex 但 _evict 是无锁实现；Python 这里用 RLock 更稳，
        #  2026-11-29 自测时因 Lock 不可重入直接死锁，把备份线程卡死 600s）
        self._lock = threading.RLock()
        self._entries = {}        # hash -> {path,size,ref_count,last_used}
        self._inflight = {}       # hash -> _Inflight
        self._seq = 0
        self._used = 0
        self._lockfile = None
        self._prepare()

    # ------------------------------------------------------------ 初始化
    def _prepare(self):
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        # 目录独占锁（flock 非阻塞）：防多个进程共用同一缓存目录互相踩
        import fcntl
        lock_path = os.path.join(self.dir, "lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            raise DemandReadError("缓存目录已被占用: %s（%s）" % (self.dir, e))
        self._lockfile = fd

    def close(self):
        if self._lockfile is not None:
            try:
                os.close(self._lockfile)
            except OSError:
                pass
            self._lockfile = None

    # ------------------------------------------------------------ 容量
    def _free_bytes(self) -> int:
        try:
            st = os.statvfs(self.dir)
            return st.f_bavail * st.f_frsize
        except OSError:
            return self.max_bytes

    def _evict(self, incoming: int):
        """按 LRU 淘汰（只淘汰 ref_count==0 的段）。"""
        while self._used + incoming > self.max_bytes:
            victim = None
            with self._lock:
                for h, ent in self._entries.items():
                    if ent["ref_count"] > 0:
                        continue
                    if victim is None or ent["last_used"] < victim[1]["last_used"]:
                        victim = (h, ent)
                if victim is None:
                    return
                h, ent = victim
                self._entries.pop(h, None)
                self._used -= ent["size"]
            try:
                os.unlink(ent["path"])
            except OSError:
                pass
            logger.info("[demandread] LRU 淘汰 %s（%d 字节）", h[:12], ent["size"])

    # ------------------------------------------------------------ 取段
    def acquire(self, seg_hash: str, fetch, ttl: int = DEFAULT_DOWNLOAD_TTL,
                expect: str = ""):
        """取一段（返回 ``(path, release)``）；并发同段只下载一次。

        ``seg_hash`` 是**缓存键**；``expect`` 是期望的内容 sha256（有 manifest
        指纹时传它，没有就留空）。二者分开很重要——把缓存键当内容哈希校验，
        裸文件按需读会必然失败（自测时就踩到了）。
        """
        seg_hash = str(seg_hash or "").strip()
        if not seg_hash:
            raise DemandReadError("段指纹不能为空")
        while True:
            with self._lock:
                ent = self._entries.get(seg_hash)
                if ent:
                    ent["ref_count"] += 1
                    self._seq += 1
                    ent["last_used"] = self._seq
                    return ent["path"], self._releaser(seg_hash)
                call = self._inflight.get(seg_hash)
                if call is None:
                    call = _Inflight()
                    self._inflight[seg_hash] = call
                    owner = True
                else:
                    owner = False
            if not owner:
                call.event.wait(timeout=max(5, int(ttl) + 5))
                if call.err:
                    raise DemandReadError(str(call.err))
                continue
            # 我是 owner：下载
            try:
                self._download(seg_hash, fetch, ttl, expect)
                with self._lock:
                    call.err = None
            except Exception as e:  # noqa: BLE001
                with self._lock:
                    call.err = e
                raise
            finally:
                with self._lock:
                    self._inflight.pop(seg_hash, None)
                call.event.set()

    def _releaser(self, seg_hash: str):
        def _release():
            with self._lock:
                ent = self._entries.get(seg_hash)
                if ent and ent["ref_count"] > 0:
                    ent["ref_count"] -= 1
        return _release

    def _download(self, seg_hash: str, fetch: Callable, ttl: int,
                  expect: str = ""):
        tmp = os.path.join(self.dir, seg_hash + ".tmp")
        final = os.path.join(self.dir, seg_hash)
        if self._free_bytes() < self.min_free_bytes:
            raise DemandReadError("缓存盘可用空间低于下限（%d 字节），拒绝按需读"
                                  % self.min_free_bytes)
        with self._sem:
            digest = hashlib.sha256()
            size = 0
            fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "wb") as out:
                    def _write(chunk: bytes):
                        nonlocal size
                        out.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                    fetch(_write)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            got = digest.hexdigest()
            if expect and got != str(expect).strip().lower():
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise DemandReadError(
                    "段 sha256 不符（期望 %s… 实际 %s…），已丢弃"
                    % (str(expect)[:12], got[:12]))
            os.replace(tmp, final)
        with self._lock:
            self._evict(size)
            self._seq += 1
            self._entries[seg_hash] = {"path": final, "size": size,
                                       "ref_count": 0, "last_used": self._seq}
            self._used += size

    def stats(self) -> dict:
        with self._lock:
            return {"dir": self.dir, "segments": len(self._entries),
                    "used_bytes": self._used, "max_bytes": self.max_bytes,
                    "free_bytes": self._free_bytes(),
                    "inflight": len(self._inflight)}


class SegmentedReader:
    """按偏移读一个大对象：落到哪个段就拉哪个段（其余不拉）。"""

    def __init__(self, total_size: int, fetch_range,
                 segment_size: int = DEFAULT_SEGMENT_SIZE,
                 cache: SegmentCache = None,
                 seg_sha256: dict = None):
        self.total = int(total_size)
        self.seg_size = max(1024, int(segment_size))
        self._fetch_range = fetch_range      # (offset, length, write_fn)
        # 可选：{段序号: 内容 sha256}（来自 manifest 时能校验，没有就不校验）
        self._seg_sha = dict(seg_sha256 or {})
        self.cache = cache or SegmentCache(
            os.path.join(os.path.expanduser("~"), ".aidbm_demandread"))

    def seg_hash(self, index: int) -> str:
        """段指纹：由「对象偏移」派生（同一段的多次读共用一次下载）。"""
        return hashlib.sha256(("seg:%d:%d" % (index, self.seg_size))
                              .encode()).hexdigest()

    def read(self, offset: int, length: int) -> bytes:
        off = max(0, int(offset))
        ln = int(length)
        if off >= self.total:
            return b""
        ln = min(ln, self.total - off)
        out = bytearray()
        cur = off
        end = off + ln
        while cur < end:
            idx = cur // self.seg_size
            within = cur - idx * self.seg_size
            want = min(self.seg_size - within, end - cur)

            def _fetch(write, _idx=idx):
                self._fetch_range(_idx * self.seg_size,
                                  min(self.seg_size, self.total - _idx * self.seg_size),
                                  write)

            path, release = self.cache.acquire(
                self.seg_hash(idx), _fetch,
                expect=self._seg_sha.get(idx, ""))
            try:
                with open(path, "rb") as f:
                    f.seek(within)
                    out.extend(f.read(want))
            finally:
                release()
            cur += want
        return bytes(out)


# --------------------------------------------------------------------------
# UDS 代理（供本机进程按需读，别的 UID 一律拒绝）
# --------------------------------------------------------------------------
_MAGIC = b"DRQ1"


def peer_allowed(conn) -> bool:
    """只允许同 UID 的对端（SO_PEERCRED）。"""
    try:
        creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                struct.calcsize("3i"))
        pid, uid, gid = struct.unpack("3i", creds)
        return int(uid) == os.geteuid()
    except OSError:
        return False


def serve_uds(socket_path: str, reader: SegmentedReader,
              max_bytes: int = 64 * 1024 ** 2, stop_event=None):
    """启动 UDS 服务：请求 ``DRQ1 + <offset:u64> + <length:u32>`` → 回 ``<data>``。

    ``max_bytes`` 限制单次响应体大小（防一次要几个 GB）。
    """
    if os.path.exists(socket_path):
        try:
            os.unlink(socket_path)
        except OSError:
            pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(socket_path)
    try:
        os.chmod(socket_path, 0o600)
    except OSError:
        pass
    srv.listen(16)
    stop_event = stop_event or threading.Event()

    def _handle(conn):
        try:
            if not peer_allowed(conn):
                logger.warning("[demandread] 拒绝非本用户连接")
                return
            while not stop_event.is_set():
                hdr = _recv_exact(conn, 16)   # 4B MAGIC + 8B offset + 4B length
                if not hdr:
                    return
                if not hdr.startswith(_MAGIC):
                    return
                off, ln = struct.unpack(">QI", hdr[4:])
                ln = min(int(ln), max_bytes)
                data = reader.read(int(off), ln)
                conn.sendall(struct.pack(">I", len(data)) + data)
        except Exception as e:  # noqa: BLE001
            logger.info("[demandread] 连接结束: %s", str(e)[:120])
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _loop():
        while not stop_event.is_set():
            try:
                srv.settimeout(0.5)
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=_handle, args=(conn,), daemon=True).start()

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return {"socket": socket_path, "thread": t, "server": srv,
            "stop": stop_event}


def _recv_exact(conn, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        try:
            chunk = conn.recv(n - len(buf))
        except OSError:
            return b""
        if not chunk:
            return b""
        buf += chunk
    return buf


def uds_read(socket_path: str, offset: int, length: int, timeout: float = 30) -> bytes:
    """客户端：按偏移读一段。"""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(socket_path)
        s.sendall(_MAGIC + struct.pack(">QI", int(offset), int(length)))
        hdr = _recv_exact(s, 4)
        if len(hdr) < 4:
            return b""
        n = struct.unpack(">I", hdr)[0]
        return _recv_exact(s, n) if n else b""
