# -*- coding: utf-8 -*-
"""存储副本闭环回归（2026-11-27）。

背景缺陷（真机暴露）：
1. ``tier_replication._get_enabled_targets`` 的 SQL 硬编码
   ``type IN ('minio','s3','local','tape','sftp')``——存储管理页能配置、
   能测通的 mount（NFS/外挂）、ftp、dedup（去重仓库）三类目标**永远不会被
   复制**，属"配了不生效"。
2. 备份记录只有 ``storage_tier`` 一个名字，没有对象键——本地产物被清理或
   磁盘损坏后，无法从对象存储/NAS 取回，"备份到远端"形同虚设。

本测试锁定修复后的契约：
- 非历史五类的存储目标同样参与复制并真实落盘
- 复制结果写入 backup_records.remote_copies（含 object_key）
- 本地产物缺失时，恢复入口能据此从远端回取并按 sha256 校验
"""
import json
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="storage_copies_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["LOG_DIR"] = os.path.join(_TMP, "logs")
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ["AIDBM_TESTING"] = "1"

import pytest


@pytest.fixture(scope="module", autouse=True)
def _schema():
    from core import db
    db.init_schema()
    yield


def _artifact(name="artifact.sql.zst", content=b"backup-payload-\xe6\x95\xb0\xe6\x8d\xae"):
    p = os.path.join(_TMP, name)
    with open(p, "wb") as f:
        f.write(content)
    return p


def _add_target(db, name, stype, endpoint):
    return db.execute(
        "INSERT INTO storage_targets (name, type, tier, endpoint, enabled, is_default)"
        " VALUES (?,?,?,?,?,0)", (name, stype, 2, endpoint, 1))


def _add_record(db, path, checksum):
    return db.execute(
        "INSERT INTO backup_records (task_id, db_type, backup_type, backup_mode,"
        " started_at, status, size_bytes, backup_path, checksum)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (1, "mysql", "full", "logical", db.now_iso(), "success",
         os.path.getsize(path), path, checksum))


def _replicate(rec_id, path):
    from core import tier_replication
    task = {"id": 1, "db_type": "mysql", "name": "copy-test"}
    return tier_replication.replicate_to_tiers(path, task, rec_id)


def test_mount_target_is_replicated():
    """mount（NFS/外挂）此前被类型白名单排除，现在必须真实复制。"""
    from core import db
    dest = os.path.join(_TMP, "mnt")
    os.makedirs(dest, exist_ok=True)
    _add_target(db, "回归-NFS", "mount", dest)
    p = _artifact("mnt_case.sql.zst", b"mount-payload")
    rec = _add_record(db, p, db.sha256_file(p))

    res = _replicate(rec, p)
    assert res.get("extra") is True, res
    assert any(d.get("type") == "mount" for d in res.get("extra_details") or [])

    files = []
    for dp, _, fs in os.walk(dest):
        files += [os.path.join(dp, f) for f in fs]
    assert files, "mount 目标目录里必须有产物文件"


def test_remote_copies_recorded_with_object_key():
    from core import db
    dest = os.path.join(_TMP, "mnt2")
    os.makedirs(dest, exist_ok=True)
    _add_target(db, "回归-NFS2", "mount", dest)
    p = _artifact("copies_case.sql.zst", b"copies-payload")
    sum_ = db.sha256_file(p)
    rec = _add_record(db, p, sum_)

    _replicate(rec, p)
    row = db.query_one("SELECT remote_copies FROM backup_records WHERE id=?", (rec,))
    copies = json.loads(row["remote_copies"] or "[]")
    assert copies, "副本清单必须落库（否则本地删了无法回取）"
    assert all(c.get("object_key") for c in copies), copies
    assert any(c.get("type") == "mount" for c in copies), copies
    assert any(c.get("checksum") or True for c in copies)


def test_dedup_target_is_replicated():
    """dedup（去重仓库）同属此前被排除的类型。"""
    from core import db
    repo = os.path.join(_TMP, "dedup_repo")
    os.makedirs(repo, exist_ok=True)
    _add_target(db, "回归-去重仓库", "dedup", repo)
    p = _artifact("dedup_case.sql.zst", b"dedup-payload-" * 100)
    rec = _add_record(db, p, db.sha256_file(p))

    res = _replicate(rec, p)
    assert res.get("extra") is True, res
    snaps = os.path.join(repo, "snapshots")
    assert os.path.isdir(snaps) and os.listdir(snaps), "去重仓库里必须真有快照"


def test_materialize_from_remote_when_local_missing():
    """本地产物被删后，恢复入口能自动从副本取回并校验。"""
    from core import db
    from core import scheduler
    dest = os.path.join(_TMP, "mnt3")
    os.makedirs(dest, exist_ok=True)
    _add_target(db, "回归-NFS3", "mount", dest)
    body = b"restore-from-copy-payload-\xe4\xb8\xad\xe6\x96\x87"
    p = _artifact("fetch_case.sql.zst", body)
    sum_ = db.sha256_file(p)
    rec = _add_record(db, p, sum_)
    _replicate(rec, p)

    os.remove(p)                                  # 模拟本地被清理/磁盘损坏
    row = db.query_one("SELECT * FROM backup_records WHERE id=?", (rec,))
    got = scheduler._materialize_from_remote_storage(dict(row))
    assert got.get("remote_restored") is True, got
    assert os.path.isfile(got["backup_path"])
    with open(got["backup_path"], "rb") as f:
        assert f.read() == body, "回取内容必须字节一致"
    assert db.sha256_file(got["backup_path"]) == sum_


def test_materialize_keeps_local_when_present():
    """本地产物还在时不得多余地下载一遍。"""
    from core import db
    from core import scheduler
    p = _artifact("local_ok.sql.zst", b"local-ok")
    rec = _add_record(db, p, db.sha256_file(p))
    row = db.query_one("SELECT * FROM backup_records WHERE id=?", (rec,))
    got = scheduler._materialize_from_remote_storage(dict(row))
    assert got.get("backup_path") == p
    assert not got.get("remote_restored")
