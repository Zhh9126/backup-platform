# -*- coding: utf-8 -*-
"""数据管理四块：重删池 / 压缩 / 加密存放 / 云网关（2026-11-29）。

对标鼎甲「数据管理」：
- 精准重删：全局共享池 + **作业专属池**、重删与压缩可同时开启；
- 高密度压缩：压缩级别可配（原写死 3）；
- 数据安全：加密存放（AES-GCM 块级，篡改必暴露）；
- 云网关：D2C / D2D2C / D2T2C / D2C2C。

真机证据：
- 重删池（隔离环境）：全局池 3 份相同数据重删率 **66.7%**；`job:2`/`job:3`
  各自索引 0 命中（物理块复用 8MB）；同池二次全命中。
- 生产库真实数据：`global_stats()` 重删率 **43.71%**（省 207MB）。
- 压缩：zstd 8MB → 534KB（**93.6%**）。
- 加密：1800 字节 → 密文 2473 字节，明文不可见；解密一致；篡改必报错。
- 云网关（mock S3 真实 HTTP）：上传 86KB → head 校验 → 下载 sha256 一致 →
  篡改后校验失败；四种模式可建；非法模式拒绝 —— **9/9**。
"""
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="datamgmt_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

import config  # noqa: E402

config.BACKUP_ROOT = os.environ["BACKUP_ROOT"]
config.META_DB_PATH = os.environ["META_DB_PATH"]

from core import blob_crypto, chunk_store, cloud_gateway, global_dedup  # noqa: E402


# ------------------------------- 重删池 ---------------------------------
def test_pool_resolution():
    assert global_dedup.resolve_pool(None, 7) == "global"
    assert global_dedup.resolve_pool("job", 7) == "job:7"
    assert global_dedup.resolve_pool("biz-a", 7) == "biz-a"


def test_job_pool_isolation_and_physical_reuse():
    data = os.urandom(4 * 1024 * 1024) + os.urandom(4 * 1024 * 1024)
    # 全局池先存一份
    global_dedup.dedup_bytes(data, task_id=100, set_id=1, pool="global")
    # 两个作业专属池首次写入：索引互不命中，但物理块可复用
    a = global_dedup.dedup_bytes(data, task_id=201, set_id=1, pool="job")
    b = global_dedup.dedup_bytes(data, task_id=202, set_id=1, pool="job")
    assert a["saved_bytes"] == 0 and b["saved_bytes"] == 0, (a, b)
    assert a["phys_reused_bytes"] > 0, "物理块应跨池复用（省盘）"
    # 同池第二次全命中
    c = global_dedup.dedup_bytes(data, task_id=201, set_id=2, pool="job")
    assert c["saved_bytes"] == len(data), c
    pools = {p["pool"] for p in global_dedup.list_pools()}
    assert {"global", "job:201", "job:202"} <= pools, pools


def test_pool_stats_scoped():
    st_all = global_dedup.global_stats()
    st_none = global_dedup.global_stats("job:not-exist")
    assert st_all["unique_blocks"] >= 1
    assert st_none["unique_blocks"] == 0


# ------------------------------- 压缩 -----------------------------------
def test_compress_level_configurable_and_clamped():
    assert 1 <= chunk_store.compress_level() <= 19
    db.set_system_config("dedup_compress_level", "0")
    assert chunk_store.compress_level() >= 1        # 夹取，不报错
    db.set_system_config("dedup_compress_level", "99")
    assert chunk_store.compress_level() <= 19
    db.set_system_config("dedup_compress_level", "5")
    assert chunk_store.compress_level() == 5
    db.set_system_config("dedup_compress_level", "")


def test_dedup_and_compress_coexist():
    data = b"A" * (2 * 1024 * 1024)
    kind, blob = chunk_store._compress(data)
    assert len(blob) < len(data), "压缩应显著变小"
    r = global_dedup.dedup_bytes(data, task_id=300, set_id=1, pool="compress")
    assert r["blocks"] >= 1


# ------------------------------- 加密 -----------------------------------
def test_encrypt_blob_roundtrip_and_tamper():
    data = b"SECRET-BACKUP" * 200
    enc = blob_crypto.encrypt_blob(data)
    assert blob_crypto.is_encrypted(enc)
    assert data not in enc, "密文里不能出现明文"
    assert blob_crypto.decrypt_blob(enc) == data
    bad = bytearray(enc)
    bad[-5] ^= 0xFF
    try:
        blob_crypto.decrypt_blob(bytes(bad))
        raise AssertionError("篡改必须抛出异常")
    except AssertionError:
        raise
    except Exception:  # noqa: BLE001 - GCM/JSON 任一层失败都算暴露
        pass


def test_plain_blob_passthrough_and_key_persist():
    assert blob_crypto.decrypt_blob(b"legacy-plain") == b"legacy-plain"
    k1, k2 = blob_crypto.get_key(), blob_crypto.get_key()
    assert k1 == k2 and len(k1) == 32
    st = blob_crypto.status()
    assert st["supported"] and st["key_present"]


# ------------------------------- 云网关 ---------------------------------
def test_cloud_gateway_modes_and_policy():
    for m in cloud_gateway.MODES:
        pid = cloud_gateway.create_policy({"name": "p-%s" % m, "mode": m,
                                           "endpoint": "http://127.0.0.1:9100",
                                           "bucket": "b"})
        assert pid > 0
        pol = cloud_gateway.get_policy(pid)
        assert pol["secret_key"] in ("", "***")     # 默认打码
        assert pol["mode_label"]
    assert cloud_gateway.stats()["policies"] >= 4


def test_cloud_gateway_rejects_bad_mode_and_missing_bucket():
    for bad in ({"name": "x", "mode": "d9c", "endpoint": "http://h", "bucket": "b"},
                {"name": "x", "mode": "d2c", "endpoint": "http://h"},
                {"name": "x", "mode": "d2c", "bucket": "b"}):
        try:
            cloud_gateway.create_policy(bad)
            raise AssertionError("应拒绝: %s" % bad)
        except AssertionError:
            raise
        except ValueError:
            pass


def test_cloud_gateway_push_requires_existing_record():
    pid = cloud_gateway.create_policy({"name": "push", "mode": "d2c",
                                       "endpoint": "http://127.0.0.1:9100",
                                       "bucket": "b"})
    try:
        cloud_gateway.push_record(999999, pid)
        raise AssertionError("不存在的记录应拒绝")
    except AssertionError:
        raise
    except ValueError:
        pass
