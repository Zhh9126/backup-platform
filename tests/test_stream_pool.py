# -*- coding: utf-8 -*-
"""流式直采（备份过程中块级入去重池）单测，2026-11-27。

背景：用户反馈「备份不能先落完整产物再拉取，客户端磁盘会被撑爆」。
改造后数据流是：远端命令 stdout ──SSH──► 平台 ──FastCDC──► 去重仓库 bundle，
不再有完整中间文件，备份与入库是同一趟。本文件验证三块地基：
1. ``DedupRepo.ingest_stream`` 与 ``ingest_file`` 结果**逐块一致**（快照可互通）；
2. ``_StreamBridge`` 的背压/中止语义（消费端出问题必须让传输失败，不能静默）；
3. ``_PoolTee`` 把传输字节一分不差地喂给后端。
"""
import hashlib
import io
import os
import threading

import pytest

from core.dedup_repo import DedupRepo
from core.engines.file import _PoolTee, _StreamBridge


def _payload(size=3 * 1024 * 1024):
    """可压缩的拟真数据（mysqldump 风格的重复行 + 少量随机行）。"""
    lines = []
    for i in range(size // 64):
        lines.append(("INSERT INTO t VALUES (%d,'order-%d','备注-%d');\n"
                      % (i, i, i % 997)).encode("utf-8"))
    return b"".join(lines)[:size]


def test_ingest_stream_identical_to_ingest_file(tmp_path):
    data = _payload()
    src = tmp_path / "src.sql"
    src.write_bytes(data)

    snap_file = DedupRepo(str(tmp_path / "by_file")).ingest_file(str(src), "src.sql")
    snap_stream = DedupRepo(str(tmp_path / "by_stream")).ingest_stream(
        io.BytesIO(data), "src.sql")

    assert snap_stream["logical_bytes"] == snap_file["logical_bytes"] == len(data)
    assert snap_stream["files"][0]["chunks"] == snap_file["files"][0]["chunks"]
    assert snap_stream["files"][0]["sha256"] == snap_file["files"][0]["sha256"]
    assert snap_stream["new_bytes"] == snap_file["new_bytes"]


def test_ingest_stream_roundtrip_bytes(tmp_path):
    data = _payload(2 * 1024 * 1024)
    repo = DedupRepo(str(tmp_path / "repo"))
    snap = repo.ingest_stream(io.BytesIO(data), "dump.sql")
    out = tmp_path / "restored.sql"
    repo.materialize(snap["id"], str(out))
    assert hashlib.sha256(out.read_bytes()).hexdigest() == \
        hashlib.sha256(data).hexdigest()


def test_ingest_stream_dedupes_against_existing_blocks(tmp_path):
    """第二轮（只多几行）应命中原有块 → 新块字节远小于逻辑大小。

    注意样本要大于 max_size（2MB），否则整体只切出一块，追加一行会让唯一
    的块变化、去重率归零——那是分块参数的正常表现，不是去重失效。
    """
    base = _payload(6 * 1024 * 1024)
    repo = DedupRepo(str(tmp_path / "repo"))
    repo.ingest_stream(io.BytesIO(base), "v1.sql")
    snap2 = repo.ingest_stream(io.BytesIO(base + b"INSERT INTO t VALUES (1,'x');\n"),
                               "v2.sql")
    assert snap2["logical_bytes"] > snap2["new_bytes"]
    assert snap2["new_bytes"] < snap2["logical_bytes"] * 0.9


def test_stream_bridge_blocks_until_consumed():
    """队列满时 write 必须阻塞（形成背压），消费后放行。"""
    bridge = _StreamBridge(max_chunks=2)
    done = []

    def _writer():
        for i in range(6):
            bridge.write(b"x" * 1024)
        bridge.close()
        done.append(True)

    th = threading.Thread(target=_writer, daemon=True)
    th.start()
    th.join(0.3)
    assert not done, "队列未消费时 write 不应全部完成（背压失效）"

    got = 0
    while True:
        d = bridge.read(1024)
        if not d:
            break
        got += len(d)
    th.join(2)
    assert done and got == 6 * 1024


def test_stream_bridge_propagates_consumer_error():
    """消费端失败必须让读取方拿到异常（不能把半截数据当成功）。"""
    bridge = _StreamBridge(max_chunks=2)
    bridge.write(b"abc")
    bridge.abort(RuntimeError("池写满了"))
    with pytest.raises(RuntimeError):
        while bridge.read(3):
            pass


class _FakeBackend:
    """记录 ingest_stream 收到的全部字节。"""

    def __init__(self):
        self.buf = b""
        self.keys = []

    def ingest_stream(self, stream, key, snap_id=None, resume=False):
        parts = []
        while True:
            d = stream.read(32 * 1024)
            if not d:
                break
            parts.append(d)
        self.buf = b"".join(parts)
        self.keys.append(key)
        return {"id": "s1", "logical_bytes": len(self.buf),
                "new_bytes": len(self.buf),
                "files": [{"sha256": hashlib.sha256(self.buf).hexdigest(),
                           "chunks": ["c"]}]}


def test_pool_tee_feeds_every_byte():
    backend = _FakeBackend()
    tee = _PoolTee(backend, "dir/file.tar.gz")
    payload = [b"a" * 1000, b"b" * 40000, b"c" * 7]
    for part in payload:
        tee.write(part)
    snap = tee.finish()
    assert backend.buf == b"".join(payload)
    assert backend.keys == ["dir/file.tar.gz"]
    assert snap["logical_bytes"] == sum(len(p) for p in payload)


def test_pool_tee_finish_raises_on_backend_error():
    class _Bad:
        def ingest_stream(self, stream, key, snap_id=None, resume=False):
            raise OSError("No space left on device")

    tee = _PoolTee(_Bad(), "k")
    try:
        tee.write(b"x" * 10)
    except OSError:
        pass
    with pytest.raises(OSError):
        tee.finish()
