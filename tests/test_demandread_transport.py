# -*- coding: utf-8 -*-
"""按需读（demandread）+ 传输后端（transport）（2026-11-29）。

移植自 ZBackup Agent 的 `internal/agent/demandread`（分段缓存 + Singleflight +
UDS 代理）与 `internal/transport`（HTTP / Mbuffer / ZFS-Send）。

真机（`e2e_demandread_transport_1129.py`）**10/10**：按偏移读只拉 1 段、跨段正确、
4 线程并发只下载 1 次、指纹不符被拒、LRU 淘汰、UDS 读一致、HTTP 往返 sha256 一致、
mbuffer/zfs 缺工具如实拒绝。

过程中修的两个真 bug（都写进断言）：
1. `threading.Lock` 不可重入 → `_download` 持锁调 `_evict` 死锁 600s → 改 `RLock`；
2. UDS 协议头长度算错（4+12 读成 13）→ 客户端永远收到 0 字节。
"""
import hashlib
import os
import sys
import tempfile
import threading

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="dr_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ.setdefault("META_DB_PATH", os.path.join(_TMP, "meta.db"))
sys.path.insert(0, _ROOT)

from core import demandread as dr  # noqa: E402
from core import transport as tp  # noqa: E402


def _cache(name, **kw):
    kw.setdefault("min_free_bytes", 1024)
    return dr.SegmentCache(os.path.join(_TMP, "cache", name), **kw)


def test_read_only_fetches_needed_segment():
    src = os.path.join(_TMP, "obj.bin")
    payload = os.urandom(4 * 1024 * 1024)
    with open(src, "wb") as f:
        f.write(payload)
    seg = 1024 * 1024
    calls = []

    def fetch(off, ln, write):
        calls.append(off)
        with open(src, "rb") as f:
            f.seek(off)
            write(f.read(ln))

    cache = _cache("a")
    reader = dr.SegmentedReader(len(payload), fetch, segment_size=seg, cache=cache)
    got = reader.read(2 * 1024 * 1024 + 1024, 4096)
    assert got == payload[2 * 1024 * 1024 + 1024: 2 * 1024 * 1024 + 1024 + 4096]
    assert len(calls) == 1, "只应下载被读到的 1 段，实际 %s" % calls
    cache.close()


def test_singleflight_merges_concurrent_reads():
    src = os.path.join(_TMP, "obj2.bin")
    with open(src, "wb") as f:
        f.write(os.urandom(2 * 1024 * 1024))
    calls = []

    def fetch(off, ln, write):
        import time as _t
        _t.sleep(0.1)
        calls.append(off)
        with open(src, "rb") as f:
            f.seek(off)
            write(f.read(ln))

    cache = _cache("b")
    reader = dr.SegmentedReader(2 * 1024 * 1024, fetch, segment_size=1024 * 1024,
                                cache=cache)
    out = []

    def w():
        out.append(reader.read(0, 512))

    ts = [threading.Thread(target=w) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(out) == 4 and len(calls) == 1, "并发同段应只下载一次（实际 %d）" % len(calls)
    cache.close()


def test_segment_hash_mismatch_rejected():
    cache = _cache("c")

    def fetch(off, ln, write):
        write(b"Z" * 1024)

    reader = dr.SegmentedReader(2048, fetch, segment_size=1024, cache=cache,
                                seg_sha256={0: "0" * 64})
    try:
        reader.read(0, 1024)
        raise AssertionError("内容不符必须拒绝")
    except AssertionError:
        raise
    except Exception as e:  # noqa: BLE001
        assert "sha256" in str(e)
    cache.close()


def test_cache_uses_rlock_not_deadlock():
    """回归：`_download` 持锁后调 `_evict`，用普通 Lock 会死锁（曾卡 600s）。"""
    src = open(os.path.join(_ROOT, "core/demandread.py"), encoding="utf-8").read()
    assert "threading.RLock()" in src


def test_uds_header_is_16_bytes():
    """回归：4B MAGIC + 8B offset + 4B length = 16，读 13 会让客户端收到 0 字节。"""
    src = open(os.path.join(_ROOT, "core/demandread.py"), encoding="utf-8").read()
    assert "_recv_exact(conn, 16)" in src


def test_uds_roundtrip():
    payload = os.urandom(1024 * 1024)
    cache = _cache("d")
    reader = dr.SegmentedReader(
        len(payload), lambda o, l, w: w(payload[o:o + l]),
        segment_size=256 * 1024, cache=cache)
    sock = os.path.join(_TMP, "dr.sock")
    srv = dr.serve_uds(sock, reader)
    try:
        got = dr.uds_read(sock, 512 * 1024, 128 * 1024)
        assert got == payload[512 * 1024: 512 * 1024 + 128 * 1024]
    finally:
        srv["stop"].set()
        try:
            srv["server"].close()
        except OSError:
            pass
        cache.close()


def test_transport_capability_is_honest():
    items = {i["kind"]: i for i in tp.list_backends()}
    assert items["http"]["ok"] is True and items["ssh"]["ok"] is True
    for b in ("mbuffer", "zfs_send"):
        cap = tp.capable(b)
        assert "requires" in cap
        assert ("未安装" in cap["message"]) or cap["ok"]


def test_transport_refuses_when_tool_missing():
    for b in (tp.BACKEND_MBUFFER, tp.BACKEND_ZFS):
        if tp.capable(b)["ok"]:
            continue
        try:
            tp.send("/tmp/x", backend=b, host="h", port=1, pool_ds="p/d", snap="s")
            raise AssertionError("缺工具应拒绝: %s" % b)
        except AssertionError:
            raise
        except RuntimeError:
            pass


def test_http_push_pull_roundtrip():
    import http.server

    blobs = {}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_PUT(self):
            n = int(self.headers.get("Content-Length") or 0)
            blobs[self.path] = self.rfile.read(n)
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            data = blobs.get(self.path, b"")
            self.send_response(200 if data else 404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        src = os.path.join(_TMP, "up.bin")
        data = os.urandom(256 * 1024)
        with open(src, "wb") as f:
            f.write(data)
        url = "http://127.0.0.1:%d/b/x.bin" % port
        up = tp.http_push(src, url)
        back = os.path.join(_TMP, "down.bin")
        down = tp.http_pull(url, back)
        assert up["sha256"] == down["sha256"] == hashlib.sha256(data).hexdigest()
        assert os.path.getsize(back) == len(data)
    finally:
        srv.shutdown()


def test_pick_backend_returns_available():
    assert tp.pick_backend() in tp.BACKENDS
    assert tp.capable(tp.pick_backend())["ok"] is True
