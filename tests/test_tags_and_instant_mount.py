# -*- coding: utf-8 -*-
"""标签管理 + 副本即时挂载（对标鼎甲 6.3 / CDM 即时恢复）单测。

真挂载需要 root + overlay（E2E 已真机验证：/root/e2e/e2e_instant_mount_1128.py）。
这里锁住纯逻辑与安全约束：标签名规整/重名幂等/关联统计，以及挂载路径越界、
源路径白名单（不允许把 /etc 挂成"备份副本"）。
"""
import pytest

import config
from core import instant_mount, tags


# --------------------------------------------------------------------------- 标签
def test_tag_create_is_idempotent_and_normalizes():
    t1 = tags.create("  核心生产  ")
    t2 = tags.create("核心生产")
    assert t1["id"] == t2["id"] and t1["name"] == "核心生产"
    tags.delete(t1["id"])


def test_tag_name_validation():
    with pytest.raises(ValueError):
        tags.create("   ")
    with pytest.raises(ValueError):
        tags.create("x" * (tags.MAX_NAME_LEN + 1))
    with pytest.raises(ValueError):
        tags.create("ok", color="red")


def test_tag_attach_creates_missing_tags_and_counts():
    res = tags.attach("task", [900001, 900002], ["UT-A", "UT-B"])
    assert set(res["created_tags"]) >= {"UT-A", "UT-B"}
    assert res["linked"] == 4
    rows = tags.annotate("task", [{"id": 900001}, {"id": 900002}])
    assert [len(r["tags"]) for r in rows] == [2, 2]
    st = tags.stats()
    assert st["links"] >= 4 and st["by_entity"].get("task", 0) >= 4
    assert tags.entity_ids("task", "UT-A") == [900001, 900002]
    tags.detach("task", [900001, 900002])


def test_tag_replace_clears_previous():
    tags.attach("task", [900003], ["UT-OLD"])
    tags.attach("task", [900003], ["UT-NEW"], replace=True)
    names = [t["name"] for t in tags.for_entity("task", 900003)]
    assert names == ["UT-NEW"]
    tags.detach("task", [900003])


def test_tag_rename_conflict_and_delete_cascade():
    a = tags.create("UT-D1")
    b = tags.create("UT-D2")
    with pytest.raises(ValueError):
        tags.update(b["id"], name="UT-D1")
    tags.attach("task", [900004], ["UT-D1"])
    tags.delete(a["id"])
    assert tags.for_entity("task", 900004) == []
    tags.delete(b["id"])


def test_invalid_entity_type_rejected():
    with pytest.raises(ValueError):
        tags.attach("nope", [1], ["x"])


# --------------------------------------------------------------------------- 即时挂载
def test_mount_dir_guard_blocks_escape():
    with pytest.raises(ValueError):
        instant_mount._safe_dir("/etc")


def test_mount_source_whitelist_rejects_system_dirs():
    """/etc 不能挂成"备份副本"（否则等于越权浏览系统文件）。"""
    with pytest.raises(ValueError) as ei:
        instant_mount._resolve_source(source="/etc")
    assert "只允许挂载备份产物目录" in str(ei.value)


def test_mount_missing_job_rejected():
    with pytest.raises(ValueError):
        instant_mount._resolve_source(job_id=999999)


def test_mount_source_roots_config_present():
    assert isinstance(config.INSTANT_MOUNT_SOURCE_ROOTS, tuple)
    assert config.INSTANT_MOUNT_SOURCE_ROOTS, "必须有挂载源白名单，否则可挂任意目录"


def test_mount_record_without_artifact_rejected():
    from core import db
    rid = db.execute(
        "INSERT INTO backup_records(task_id,db_type,backup_type,started_at,status,"
        "size_bytes,backup_path) VALUES(?,?,?,?,?,?,?)",
        (0, "file", "full", db.now_iso(), "success", 0, ""))
    try:
        with pytest.raises(ValueError):
            instant_mount._resolve_source(record_id=int(rid))
    finally:
        db.execute("DELETE FROM backup_records WHERE id=?", (int(rid),))
