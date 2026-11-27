# -*- coding: utf-8 -*-
"""zBackup 式内容寻址去重仓库单测（core/dedup_repo + storage 后端）。"""
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.dedup_repo import DedupRepo          # noqa: E402
from core.storage_backends import get_backend  # noqa: E402


def _mk_sql(path, n=20000, tail=""):
    with open(path, "w", encoding="utf-8") as f:
        for i in range(n):
            f.write("INSERT INTO t VALUES (%d, '订单-%d', 99.99);\n" % (i, i))
        if tail:
            f.write(tail)


def test_ingest_dedup_and_materialize(tmp_path):
    repo = DedupRepo(tmp_path / "repo")
    src = tmp_path / "a.sql"
    _mk_sql(src)
    s1 = repo.ingest_file(str(src), "v1")
    s2 = repo.ingest_file(str(src), "v1-copy")
    assert s2["new_bytes"] == 0                      # 相同内容全命中
    out = tmp_path / "out1"
    repo.materialize(s1["id"], str(out))
    assert hashlib.sha256(out.read_bytes()).hexdigest() == s1["files"][0]["sha256"]


def test_append_incremental_saves_storage(tmp_path):
    repo = DedupRepo(tmp_path / "repo")
    src = tmp_path / "a.sql"
    _mk_sql(src, n=80000)                                # ~3.8MB ≈ 8 块
    s1 = repo.ingest_file(str(src), "v1")
    _mk_sql(src, n=80000, tail="INSERT INTO t VALUES (999999, '追加', 1.0);\n" * 2000)
    s2 = repo.ingest_file(str(src), "v2")
    # 尾部追加只废最后一块+新增尾块（样本 8 块时占比 <35%；小样本会退化成 50%）
    assert s2["new_bytes"] < s2["logical_bytes"] * 0.35, s2["new_bytes"]
    out = tmp_path / "out2"
    repo.materialize(s2["id"], str(out))
    assert hashlib.sha256(out.read_bytes()).hexdigest() == s2["files"][0]["sha256"]
    st = repo.stats()
    assert st["saved_pct"] > 30
    assert st["dedup_saved_bytes"] > 0
    assert st["logical_bytes"] > st["physical_bytes"]


def test_gc_compact_keeps_referenced(tmp_path):
    repo = DedupRepo(tmp_path / "repo")
    src = tmp_path / "a.sql"
    _mk_sql(src)
    s1 = repo.ingest_file(str(src), "v1")
    repo.map_key("v1", s1["id"])
    _mk_sql(src, tail="INSERT INTO t VALUES (999999, '追加', 1.0);\n" * 500)
    s2 = repo.ingest_file(str(src), "v2")
    repo.map_key("v2", s2["id"])
    repo.delete_key("v2")
    g = repo.gc()
    assert g["compacted"] and g["orphan_chunks"] > 0
    out = tmp_path / "out3"
    repo.materialize(s1["id"], str(out))               # GC 后 v1 仍可完整重组
    assert hashlib.sha256(out.read_bytes()).hexdigest() == s1["files"][0]["sha256"]


def test_storage_backend_roundtrip(tmp_path):
    repo_dir = str(tmp_path / "repo2")
    be = get_backend("dedup", {"id": 0, "name": "t", "type": "dedup", "endpoint": repo_dir})
    src = tmp_path / "b.bin"
    src.write_bytes(os.urandom(256 * 1024))
    assert be.save_file(str(src), "k1")
    assert be.file_exists("k1") and not be.file_exists("k2")
    out = tmp_path / "b.out"
    be.get_file("k1", str(out))
    assert out.read_bytes() == src.read_bytes()
    assert be.delete_file("k1")
    assert not be.file_exists("k1")
    ok, msg = be.test_connection()
    assert ok, msg


def test_chunk_consistency_across_repos(tmp_path):
    """同一输入在两个仓库切块边界一致（fastcdc 内容定义边界稳定）。"""
    src = tmp_path / "c.bin"
    src.write_bytes(b"ABC" * 300000 + os.urandom(1024))
    r1 = DedupRepo(tmp_path / "r1")
    r2 = DedupRepo(tmp_path / "r2")
    s1 = r1.ingest_file(str(src), "x")
    s2 = r2.ingest_file(str(src), "x")
    assert s1["files"][0]["chunks"] == s2["files"][0]["chunks"]


# ---------------------------------------------------------------------------
# 2026-11-27 优化轮：库间块级免传复制 / fsck / 并行压缩入库 / 统计增强
# ---------------------------------------------------------------------------

def test_replicate_to_transfers_only_missing_chunks(tmp_path):
    """块级复制：目标已有块免传，且不做重压缩（zbackup 特性 10）。"""
    src_repo = DedupRepo(tmp_path / "src")
    tgt_repo = DedupRepo(tmp_path / "tgt")
    src = tmp_path / "a.sql"
    _mk_sql(src, n=60000)
    s1 = src_repo.ingest_file(str(src), "v1")
    src_repo.map_key("k1", s1["id"])
    # 目标仓库先放同一份内容：复制应当 0 传输
    tgt_repo.ingest_file(str(src), "pre")
    res = src_repo.replicate_to(tgt_repo, snap_ids=[s1["id"]])
    assert res["recompressed"] is False
    assert res["chunks_transferred"] == 0
    assert res["chunks_skipped"] > 0
    assert res["bytes_transferred"] == 0
    # 尾部追加产生新块后复制：只传新增块
    _mk_sql(src, n=60000, tail="INSERT INTO t VALUES (999999, '追加', 1.0);\n" * 800)
    s2 = src_repo.ingest_file(str(src), "v2")
    res2 = src_repo.replicate_to(tgt_repo, snap_ids=[s2["id"]])
    assert res2["chunks_transferred"] > 0
    assert res2["bytes_transferred"] > 0
    # 目标侧能字节精确重组，且 keymap 随快照同步
    out = tmp_path / "replicated.out"
    tgt_repo.materialize(s2["id"], str(out))
    assert hashlib.sha256(out.read_bytes()).hexdigest() == s2["files"][0]["sha256"]
    assert tgt_repo.verify(deep=True)["ok"] is True


def test_verify_detects_corrupted_chunk(tmp_path):
    """fsck：浅校验只查可达性，深校验能抓出内容损坏。"""
    repo = DedupRepo(tmp_path / "repo")
    src = tmp_path / "a.sql"
    _mk_sql(src, n=40000)
    snap = repo.ingest_file(str(src), "v1")
    assert repo.verify(deep=True)["ok"] is True
    # 篡改活跃 bundle 的中间字节（保持长度不变）
    bnd = sorted((tmp_path / "repo" / "bundles").glob("*.bnd"))[0]
    data = bytearray(bnd.read_bytes())
    data[len(data) // 2] ^= 0xFF
    bnd.write_bytes(bytes(data))
    shallow = repo.verify(deep=False)
    assert shallow["ok"] is True             # 长度未变，浅校验看不出来
    deep = repo.verify(deep=True)
    assert deep["ok"] is False
    assert any(i["type"] in ("corrupt_chunk", "unreadable_chunk") for i in deep["issues"])


def test_parallel_ingest_matches_serial(tmp_path, monkeypatch):
    """并行压缩流水线与串行入库的块序列必须完全一致（快照可互通）。"""
    import core.dedup_repo as dr
    src = tmp_path / "p.bin"
    src.write_bytes(b"".join(os.urandom(4096) for _ in range(400)) + b"XYZ" * 80000)
    monkeypatch.setattr(dr, "_COMPRESS_WORKERS", 1)
    serial = DedupRepo(tmp_path / "serial").ingest_file(str(src), "x")
    monkeypatch.setattr(dr, "_COMPRESS_WORKERS", 4)
    parallel = DedupRepo(tmp_path / "parallel").ingest_file(str(src), "x")
    assert serial["files"][0]["chunks"] == parallel["files"][0]["chunks"]
    assert serial["files"][0]["sha256"] == parallel["files"][0]["sha256"]


def test_stats_extended_metrics(tmp_path):
    """统计增强：平均块大小 / 去重比 / 块尺寸分布 / 活块物理占用。"""
    repo = DedupRepo(tmp_path / "repo")
    src = tmp_path / "a.sql"
    _mk_sql(src, n=50000)
    s1 = repo.ingest_file(str(src), "v1")
    repo.ingest_file(str(src), "v1-copy")
    st = repo.stats()
    assert st["dedup_ratio"] > 1.5                 # 两份相同内容 → 逻辑是唯一块的 2 倍
    assert st["avg_chunk_bytes"] > 0
    assert sum(st["chunk_size_histogram"].values()) == st["referenced_chunks"]
    assert st["physical_live_bytes"] <= st["physical_bytes"]
    assert st["comp_saved_bytes"] >= 0
    out = tmp_path / "o"
    repo.materialize(s1["id"], str(out))
    assert hashlib.sha256(out.read_bytes()).hexdigest() == s1["files"][0]["sha256"]
