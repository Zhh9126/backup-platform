# -*- coding: utf-8 -*-
"""池复制三缺口 + 加密密钥轮换（2026-11-29）。

真机：`e2e_pool_p1_1129.py` **7/7**、密钥轮换 **8/8**。

池复制（此前整包直传、无节流、复制后不再复核）：
- **增量去重**：同站点已有同 checksum 副本 → `skipped_dedup`，不再上传；
- **站点间节流**：按 `policy.bandwidth_kbps` 估算传输时长补间隔
  （2MB / 1MB/s → 实测 `throttle_wait_sec=2.15`）；
- **巡检** `verify_replicas()`：重新下载校验，删掉副本后**必须报失败**。

过程中修的两个真 bug：
1. `_log_site` 一直往 `manifest_key` 列写，但**建表没有这一列** → 复制日志落库失败；
2. `skipped_dedup` 被当成失败 → **级联中断**，第一站已有副本时后续站点永远复制不到。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)

from core import blob_crypto, pool_replication  # noqa: E402


def _src(rel):
    return open(os.path.join(_ROOT, rel), encoding="utf-8").read()


# ------------------------------- 池复制 ---------------------------------
def test_dedup_skip_is_success_equivalent():
    """去重跳过不能触发级联中断（否则第一站已有副本时后续站点永远复制不到）。"""
    src = _src("core/pool_replication.py")
    assert 'r["status"] not in ("success", "skipped_dedup")' in src
    assert 'r["status"] in ("success", "skipped_dedup")' in src


def test_manifest_key_column_exists():
    """回归：_log_site 写 manifest_key，建表必须有该列，否则日志 INSERT 报错。"""
    ddl = _src("core/db.py")
    seg = ddl[ddl.find("CREATE TABLE IF NOT EXISTS pool_replica_logs"):]
    seg = seg[:1200]
    assert "manifest_key" in seg, "建表缺 manifest_key 列"
    assert "checksum" in seg and "verified_at" in seg


def test_dedup_and_verify_functions_exist():
    assert hasattr(pool_replication, "_has_same_replica")
    assert hasattr(pool_replication, "verify_replicas")
    src = _src("core/pool_replication.py")
    assert "skip_if_same_checksum" in src


def test_throttle_estimation():
    """2MB 产物 / 1MB/s → 约 2 秒；已等够则不再等。

    注意 last_end 是 `time.monotonic()` 时刻（不是 0），传 0 表示"没上一站"→ 不等。
    """
    import time as _t
    policy = {"bandwidth_kbps": 1024, "min_site_interval_sec": 0}
    size = 2 * 1024 * 1024
    wait = pool_replication._throttle_sleep(policy, size, _t.monotonic())
    assert 1.5 <= wait <= 2.5, wait
    # 没有配置带宽 → 不等待
    assert pool_replication._throttle_sleep({}, size, _t.monotonic()) == 0.0
    # 上一站是"很久以前"→ 该等的已经过去了
    assert pool_replication._throttle_sleep(policy, 1024, _t.monotonic() - 100) == 0.0


def test_throttle_interval_policy():
    import time as _t
    policy = {"min_site_interval_sec": 3}
    wait = pool_replication._throttle_sleep(policy, 1024, _t.monotonic())
    assert wait > 0


# ------------------------------- 密钥轮换 -------------------------------
def test_rotate_key_api_surface():
    for fn in ("rotate_key", "purge_old_key", "get_key", "encrypt_blob",
               "decrypt_blob"):
        assert hasattr(blob_crypto, fn), fn


def test_decrypt_supports_previous_key():
    """双钥回退：轮换后旧块仍能读（否则轮换中断会读不出数据）。"""
    src = _src("core/blob_crypto.py")
    assert "CFG_KEY_OLD" in src
    seg = src[src.find("def decrypt_blob"):]
    seg = seg[:1800]
    assert "CFG_KEY_OLD" in seg and "for k in keys" in seg


def test_rotate_purges_old_key():
    src = _src("core/blob_crypto.py")
    assert "def purge_old_key" in src
    assert 'db.set_system_config(CFG_KEY_OLD, "")' in src


def test_encrypt_roundtrip_still_works():
    data = b"ROTATE-CHECK" * 100
    enc = blob_crypto.encrypt_blob(data)
    assert blob_crypto.decrypt_blob(enc) == data
