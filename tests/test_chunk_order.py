# -*- coding: utf-8 -*-
"""并行入库的**块顺序**回归（2026-11-27）。

缺陷背景：为"重复块跳过压缩"加的快速路径会在遇到重复块时直接 append，
而并行压缩窗口里更早的块还没落盘 → 快照块序列倒置，重组内容与源不一致。
460MB 物理备份（大量全零页 → 大量重复块）必现；小产物恰好不触发，属隐蔽
的顺序性缺陷。这里用"全零页 + 随机页交替"的样本稳定复现。
"""
import hashlib
import io
import random

import core.dedup_repo as dr
from core.dedup_repo import DedupRepo
from core.fastcdc import iter_file_chunks

_CHUNK_KW = dict(min_size=256 * 1024, avg_size=512 * 1024, max_size=2 * 1024 * 1024)


def _rand_page() -> bytes:
    r = random.Random(20261127)
    return bytes(r.getrandbits(8) for _ in range(2 * 1024 * 1024))


def _sample(pages: int = 12) -> bytes:
    """2MB 全零页（同一 sha 的重复块）与 2MB 随机页交替。"""
    rnd = _rand_page()
    parts = []
    for _ in range(pages):
        parts.append(b"\x00" * (2 * 1024 * 1024))
        parts.append(rnd)
        parts.append(b"\x00" * (2 * 1024 * 1024))
    return b"".join(parts) + rnd[::-1]


def test_repeated_chunks_keep_order(tmp_path):
    data = _sample()
    blocks = [b for _o, b in iter_file_chunks(io.BytesIO(data), **_CHUNK_KW)]
    assert len({hashlib.sha256(b).hexdigest() for b in blocks}) < len(blocks), \
        "样本必须包含重复块，否则测不到该缺陷"

    repo = DedupRepo(str(tmp_path / "p"))
    snap = repo.ingest_stream(io.BytesIO(data), "x.tar", snap_id="par")
    out = tmp_path / "o.bin"
    repo.materialize(snap["id"], str(out))
    assert out.read_bytes() == data, "并行入库后重组内容必须与原始流逐字节一致"


def test_parallel_matches_serial_block_sequence(tmp_path, monkeypatch):
    data = _sample(8)
    repo = DedupRepo(str(tmp_path / "par"))
    par = repo.ingest_stream(io.BytesIO(data), "x.tar", snap_id="p")

    monkeypatch.setattr(dr, "_COMPRESS_WORKERS", 1)
    repo2 = DedupRepo(str(tmp_path / "ser"))
    ser = repo2.ingest_stream(io.BytesIO(data), "x.tar", snap_id="s")

    assert par["files"][0]["chunks"] == ser["files"][0]["chunks"]
    assert par["files"][0]["sha256"] == ser["files"][0]["sha256"]
