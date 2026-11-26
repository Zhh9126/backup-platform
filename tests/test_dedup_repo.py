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
