# -*- coding: utf-8 -*-
"""对象存储传输层回归：重试语义 / 分块大小 / 续传状态。

背景（2026-11-27 实测暴露）：
1. 下载用 response.read() 整包进内存 → 大视频恢复必 OOM；
2. 上传失败整包重传 → 1TB 传了 90% 断一次回到 0；
3. 无重试 → 网络抖动一次判失败。
本文件只测不依赖真实 S3 的纯逻辑（真实链路由 E2E 覆盖）。
"""
import json
import os
import tempfile

import pytest

from core.storage_backends import transfer


def test_retryable_classification():
    assert transfer.is_retryable(ConnectionError("Connection reset by peer"))
    assert transfer.is_retryable(TimeoutError("read timed out"))
    assert transfer.is_retryable(Exception("SlowDown"))
    assert transfer.is_retryable(Exception("HTTP 503 Service Unavailable"))
    # 认证/对象不存在重试无意义，必须立即失败
    assert not transfer.is_retryable(Exception("Access Denied 403"))
    assert not transfer.is_retryable(Exception("NoSuchKey"))
    assert not transfer.is_retryable(Exception("InvalidAccessKeyId"))
    assert not transfer.is_retryable(Exception("NoSuchBucket"))


def test_retry_policy_eventual_success():
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TimeoutError("timed out")
        return "ok"

    out = transfer.RetryPolicy(attempts=5, base_delay=0.01).run(fn, what="t")
    assert out == "ok" and calls["n"] == 3


def test_retry_policy_stops_on_fatal():
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise Exception("Access Denied 403")

    with pytest.raises(Exception):
        transfer.RetryPolicy(attempts=5, base_delay=0.01).run(fn, what="t")
    assert calls["n"] == 1, "认证错误不应重试"


def test_retry_policy_gives_up_after_attempts():
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise TimeoutError("timed out")

    with pytest.raises(TimeoutError):
        transfer.RetryPolicy(attempts=3, base_delay=0.01).run(fn, what="t")
    assert calls["n"] == 3


def test_part_size_adapts_to_huge_objects():
    """块大小要保证分块数不超 S3 上限 10000。"""
    tiny = transfer.pick_part_size(1024)
    assert tiny >= transfer.MIN_PART_SIZE
    assert tiny == transfer.DEFAULT_PART_SIZE

    huge = 200 * 1024 * 1024 * 1024      # 200GB
    psize = transfer.pick_part_size(huge)
    assert huge / psize <= transfer.MAX_PARTS
    assert psize <= transfer.MAX_PART_SIZE


def test_state_roundtrip_and_corruption_tolerance(monkeypatch):
    d = tempfile.mkdtemp(prefix="txstate_")
    monkeypatch.setattr(transfer, "_state_dir", lambda: d)
    p = os.path.join(d, "up_test.json")
    st = {"upload_id": "uid-1", "size": 100, "mtime": 1, "parts": {"1": "etag1"}}
    transfer._save_state(p, st)
    assert transfer._load_state(p)["upload_id"] == "uid-1"

    # 损坏的状态文件：必须返回 None（重新开始），不能把坏状态当续传依据
    with open(p, "w", encoding="utf-8") as f:
        f.write("{not-json")
    assert transfer._load_state(p) is None

    # 缺 upload_id 也不算有效会话
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"size": 1}, f)
    assert transfer._load_state(p) is None


def test_pending_uploads_lists_sessions(monkeypatch):
    d = tempfile.mkdtemp(prefix="txstate2_")
    monkeypatch.setattr(transfer, "_state_dir", lambda: d)
    p = os.path.join(d, "up_x.json")
    transfer._save_state(p, {"upload_id": "u1", "size": 10, "parts": {"1": "e"}})
    rows = transfer.pending_uploads()
    assert rows and rows[0]["upload_id"] == "u1"
    assert rows[0]["parts_done"] == 1
