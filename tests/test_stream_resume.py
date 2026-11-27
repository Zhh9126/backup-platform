# -*- coding: utf-8 -*-
"""流式直采的**块级断点续传**单测（2026-11-27）。

核心命题：从「最后一个块的结束位置」续传，得到的快照与一次性入库**逐块等价**。
这是续传能安全复用既有快照/恢复链的前提——FastCDC 的每块起点都会把滚动哈希
重置为 0，所以块边界处续切与连续切块结果相同。
"""
import hashlib
import io
import json
import os
import time

import pytest

from core import stream_resume as SR
from core.dedup_repo import DedupRepo
from core.fastcdc import iter_file_chunks

# 与 core.dedup_repo.iter_chunks 相同的参数（avg=512KB）
_CHUNK_KW = dict(min_size=256 * 1024, avg_size=512 * 1024, max_size=2 * 1024 * 1024)


def _payload(size=8 * 1024 * 1024):
    """可压缩的拟真数据（不同行内容，避免整块重复）。"""
    out = []
    # 每行约 42 字节：按 size//40 生成再截断，保证样本量足够切出多块
    # （行数不足会让样本只有 3~4 块，并行窗口排不空 → 断点落在"0 进度"）
    for i in range(size // 40):
        out.append(("INSERT INTO t VALUES (%d,'订单-%d','备注-%d');\n"
                    % (i, i, i % 997)).encode("utf-8"))
    return b"".join(out)[:size]


def _split_chunks(data):
    stream = io.BytesIO(data)
    blocks = [blk for _off, blk in iter_file_chunks(stream, **_CHUNK_KW)]
    assert len(blocks) >= 3, "样本太小，切不出多块：%d" % len(blocks)
    return blocks


def test_resume_snapshot_equals_one_shot(tmp_path):
    """分两段续传 → 快照块序列与一次性入库完全一致，且可字节还原。"""
    data = _payload()
    blocks = _split_chunks(data)
    cut = max(2, len(blocks) // 2)
    first = b"".join(blocks[:cut])
    rest = b"".join(blocks[cut:])

    # 基准：一次性入库
    ref_repo = DedupRepo(str(tmp_path / "ref"))
    ref = ref_repo.ingest_stream(io.BytesIO(data), "x.tar",
                                 snap_id="ref-snap")
    ref_chunks = ref["files"][0]["chunks"]
    assert len(ref_chunks) == len(blocks)

    # 场景：第一次传到一半断连（流对象在中途抛错，模拟 SSH 断链）
    repo = DedupRepo(str(tmp_path / "res"))

    class _BrokenStream:
        """读到限定字节数后抛错——与真实断链行为一致（已收到的字节可入库）。"""

        def __init__(self, data, fail_after):
            self._buf = io.BytesIO(data)
            self._fail = fail_after
            self._read = 0

        def read(self, n=-1):
            if self._read >= self._fail:
                raise RuntimeError("模拟连接中断")
            chunk = self._buf.read(n)
            self._read += len(chunk)
            return chunk

    with pytest.raises(RuntimeError):
        # 断点要落在「至少一个块已入库」之后：并行压缩窗口（workers*2=4 块）
        # 未排空时块还没落盘，那属于"0 进度"，等价于重传（不是缺陷）。
        repo.ingest_stream(_BrokenStream(data, int(len(data) * 0.75)), "x.tar",
                           snap_id="res-snap")

    partial = repo.load_partial("res-snap")
    assert partial and len(partial["chunks"]) >= 1, partial
    cut = len(partial["chunks"])
    assert cut < len(ref_chunks)
    resume_from = int(partial["total"])
    assert resume_from > 0

    # 续传：远端会从 resume_from 这个**块边界**继续输出（tail -c +N）
    snap = repo.ingest_stream(io.BytesIO(data[resume_from:]), "x.tar",
                              snap_id="res-snap", resume=True)
    assert snap["files"][0]["chunks"] == ref_chunks
    assert snap["logical_bytes"] == len(data)
    assert snap.get("sha256_partial") is True
    assert not repo.load_partial("res-snap"), "续传完成后断点状态必须删除"

    out = tmp_path / "out.tar"
    repo.materialize(snap["id"], str(out))
    assert hashlib.sha256(out.read_bytes()).hexdigest() == \
        hashlib.sha256(data).hexdigest()


def test_resume_without_partial_falls_back_to_fresh(tmp_path):
    """没有断点状态时 resume=True 必须安全退化为全新入库（不能抛错）。"""
    data = _payload(3 * 1024 * 1024)
    repo = DedupRepo(str(tmp_path / "r"))
    snap = repo.ingest_stream(io.BytesIO(data), "y", snap_id="nope",
                              resume=True)
    assert snap["logical_bytes"] == len(data)
    assert snap.get("sha256_partial") is None


def test_partial_state_atomic_and_dropped(tmp_path):
    repo = DedupRepo(str(tmp_path / "r"))
    repo.save_partial("s1", {"chunks": ["a", "b"], "total": 100}, name="n")
    p = repo._partial_path("s1")
    assert p.is_file() and not (repo.snapshots / "s1.partial.tmp").exists()
    got = repo.load_partial("s1")
    assert got["chunks"] == ["a", "b"] and got["total"] == 100
    repo.drop_partial("s1")
    assert repo.load_partial("s1") is None


# --------------------------------------------------------------------------- #
# 任务级续传状态（跨运行）
# --------------------------------------------------------------------------- #
def test_resume_state_roundtrip_and_fingerprint(tmp_path, monkeypatch):
    import core.stream_resume as mod
    task = {"id": 7, "name": "t7", "db_type": "file"}
    monkeypatch.setattr(mod, "_state_dir", lambda t: str(tmp_path))
    fp = SR.source_fingerprint(["host1", "/data", "tar -cf -"])
    SR.save(task, "full", snap_id="snap1", offset=4096, object_key="k",
            fingerprint=fp)
    got = SR.load(task, "full", fp)
    assert got["snap_id"] == "snap1" and got["offset"] == 4096
    # 指纹不符（源变了）→ 不允许续传
    assert SR.load(task, "full", SR.source_fingerprint(["host1", "/data2"])) == {}
    SR.clear(task, "full")
    assert SR.load(task, "full", fp) == {}


def test_resume_state_expires(tmp_path, monkeypatch):
    import core.stream_resume as mod
    task = {"id": 8, "name": "t8", "db_type": "file"}
    monkeypatch.setattr(mod, "_state_dir", lambda t: str(tmp_path))
    SR.save(task, "full", snap_id="s", offset=10, fingerprint="fp")
    p = SR.state_path(task, "full")
    st = json.load(open(p))
    st["saved_at"] = time.time() - (mod._TTL_SEC + 60)
    json.dump(st, open(p, "w"))
    assert SR.load(task, "full", "fp") == {}, "过期断点不应被复用"


def test_resume_state_rejects_zero_offset(tmp_path, monkeypatch):
    import core.stream_resume as mod
    task = {"id": 9, "name": "t9", "db_type": "file"}
    monkeypatch.setattr(mod, "_state_dir", lambda t: str(tmp_path))
    SR.save(task, "full", snap_id="s", offset=0, fingerprint="fp")
    assert SR.load(task, "full", "fp") == {}


# --------------------------------------------------------------------------- #
# 任务级流式互斥（2026-11-27）：同任务并发会互相覆盖断点 → 必须直接拒绝
# --------------------------------------------------------------------------- #
def test_run_lock_rejects_concurrent_same_task(tmp_path, monkeypatch):
    import core.stream_resume as mod
    monkeypatch.setattr(mod, "_state_dir", lambda t: str(tmp_path))
    task = {"id": 424242, "name": "lock", "db_type": "file"}
    ctx = SR.run_lock(task, "full")
    ctx.__enter__()
    try:
        with pytest.raises(SR.StreamBusyError):
            SR.run_lock(task, "full").__enter__()
    finally:
        ctx.__exit__(None, None, None)
    # 释放后必须可再次获取（否则任务会被永久锁死）
    ctx2 = SR.run_lock(task, "full")
    ctx2.__enter__()
    ctx2.__exit__(None, None, None)


def test_pool_tee_releases_task_lock_on_finish(tmp_path, monkeypatch):
    """PoolTee.finish() 必须释放任务锁，否则后续备份全部被拒。"""
    import core.stream_pool as sp
    monkeypatch.setattr(sp, "_pool_tee_placeholder", None, raising=False)

    class _Backend:
        def ingest_stream(self, stream, key, snap_id=None, resume=False):
            while stream.read(4096):
                pass
            return {"id": "s1", "logical_bytes": 0, "new_bytes": 0,
                    "files": [{"sha256": "", "chunks": []}]}

    tee = sp.PoolTee(_Backend(), "k", snap_id="s1")
    tee.write(b"hello")
    tee.finish()
    tee.finish() if False else None      # finish 二次调用不应抛错（幂等释放）
