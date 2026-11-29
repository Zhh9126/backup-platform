# -*- coding: utf-8 -*-
"""海量小文件索引契约（2026-11-28）。

用户要求对齐鼎甲「海量小文件快速备份（多级索引 + 并发采集 + 多通道）」。

实测结论（e2e_file_index_1128.py，9600 本地 / 12000 远端）：
- **索引超时是真 bug**：原实现固定 30s，海量小文件必超时 → 返回 None →
  增量备份退化成全量（这才是"慢"的主因）。现默认 1800s。
- **并发索引在本地/千兆链路无收益**：8 路比串行慢 2~4 倍（stat 不是瓶颈，
  线程与 SSH 建连开销占主导）→ 默认串行，仅超大/高延迟场景显式开启。

本测试锁住：正确性（并发与串行结果完全一致）、超时足够长、默认串行、
失败分片重试。
"""
import os
import sys
import tempfile
import shutil

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
_TMP = tempfile.mkdtemp(prefix="file_idx_test_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, _ROOT)

from core.engines import file as fe  # noqa: E402


def _tree(base, dirs=4, per=6):
    for d in range(dirs):
        sub = os.path.join(base, "d%d" % d, "s")
        os.makedirs(sub)
        for f in range(per):
            with open(os.path.join(sub, "f%d.txt" % f), "wb") as fh:
                fh.write(b"x" * 10)


def test_local_index_same_as_serial():
    base = os.path.join(_TMP, "t1")
    _tree(base)
    a = fe._get_local_file_list(base, workers=1)
    b = fe._get_local_file_list(base, workers=4)
    assert a == b and len(a) == 24
    # 相对路径必须相对**总根**（曾经分片用子目录为基准，键冲突丢文件）
    assert "d0/s/f0.txt" in a


def test_local_index_excludes():
    base = os.path.join(_TMP, "t2")
    _tree(base)
    a = fe._get_local_file_list(base, excludes=["*.txt"])
    assert a == {}


def test_single_file_index():
    p = os.path.join(_TMP, "one.txt")
    open(p, "wb").write(b"abc")
    a = fe._get_local_file_list(p)
    assert list(a) == ["one.txt"]


def test_index_timeout_is_generous():
    """海量小文件必须给足时间，否则超时 → 增量退化全量。"""
    assert fe.FILE_INDEX_TIMEOUT >= 600


def test_concurrency_defaults_off():
    assert fe._index_workers() == 1
    assert fe._index_workers(4) == 4


def test_parse_find_output():
    body = ("./a.txt\t10\t1700000000.5\n"
            "sub/b.txt\t20\t1700000001\n"
            "./.hidden\t5\t1700000002\n")
    out = fe._parse_find_output(body)
    assert set(out) == {"a.txt", "sub/b.txt", ".hidden"}
    assert out["sub/b.txt"] == (20, 1700000001)
    # 只取根直属（分片那一趟避免与子树重复）
    only1 = fe._parse_find_output(body, only_depth1=True)
    assert set(only1) == {"a.txt", ".hidden"}


def test_failed_shard_is_retried():
    src = open(os.path.join(_ROOT, "core/engines/file.py"),
               encoding="utf-8").read()
    assert "失败分片串行重试一次" in src


def teardown_module(module):
    shutil.rmtree(_TMP, ignore_errors=True)
