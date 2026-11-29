# -*- coding: utf-8 -*-
"""备份保留与过期清理契约（2026-11-28）。

用户要求：保留时间要真实生效、过期必须清除、服务端存储有限需要精准设置。

真机 E2E（/root/e2e/e2e_retention_1128.py）11/11：过期产物真删、freed_bytes
与实删字节一致、未过期保留、count/keep_min/locked/越界四道护栏、purge 语义、
定期任务注册。本测试把关键行为锁进 CI（隔离元数据 + 真实文件）。
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="retention_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

import config  # noqa: E402

# 元数据库由 conftest 统一隔离（会话级临时库），这里只需把**产物根目录**指到
# 本次临时目录：backup_cleanup._managed_roots() 运行时读 config.BACKUP_ROOT，
# 不覆盖的话产物会被判"受管目录外"而拒绝删除（2026-11-28 合跑时踩到）。
BACKUP_DIR = os.path.join(_TMP, "backups")
os.makedirs(BACKUP_DIR, exist_ok=True)
db.init_schema()

from core import backup_cleanup, models  # noqa: E402

_SEQ = [0]

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_backup_root(monkeypatch):
    """每个用例都把产物根目录指到本次临时目录。

    不能只在模块顶层设：pytest 会先导入**所有**测试模块，后导入的模块若也改
    config.BACKUP_ROOT，模块级设置就被覆盖 → 产物被判"受管目录外"而拒删
    （2026-11-28 合跑时踩到）。
    """
    monkeypatch.setattr(config, "BACKUP_ROOT", BACKUP_DIR)
    os.makedirs(BACKUP_DIR, exist_ok=True)


def _task(name, days=7, count=0):
    return models.create_task({
        "name": name, "db_type": "file", "host": "127.0.0.1",
        "backup_mode": "file", "backup_type": "full", "enabled": 0,
        "schedule_type": "manual", "retention_days": days,
        "retention_count": count,
        "extra_options": json.dumps({"source_type": "local",
                                     "source_paths": [_TMP]}),
    })


def _rec(tid, days_ago, kb=64, locked=0):
    """产物文件名唯一（同秒循环会互相覆盖，第一版 E2E 踩过）。"""
    _SEQ[0] += 1
    d = datetime.now() - timedelta(days=days_ago)
    sub = os.path.join(BACKUP_DIR, "file", str(tid))
    os.makedirs(sub, exist_ok=True)
    path = os.path.join(sub, "b_%04d.tar.gz" % _SEQ[0])
    with open(path, "wb") as f:
        f.write(b"x" * (kb * 1024))
    rid = models.create_record({
        "task_id": tid, "db_type": "file", "backup_type": "full",
        "backup_mode": "file", "status": "success", "backup_path": path,
        "size_bytes": kb * 1024,
        "started_at": d.isoformat(timespec="seconds"),
        "finished_at": d.isoformat(timespec="seconds"), "message": "ut",
    })
    if locked:
        db.execute("UPDATE backup_records SET locked=1 WHERE id=?", (rid,))
    return rid, path, kb * 1024


def test_expired_artifact_really_deleted_and_space_reported():
    tid = _task("UT-按天", days=7)
    olds = [_rec(tid, 10) for _ in range(2)]
    news = [_rec(tid, 0) for _ in range(2)]
    res = backup_cleanup.run_cleanup(task_id=tid, keep_min=0, purge_records=False)
    assert all(not os.path.exists(p) for _r, p, _s in olds), "过期产物未删除"
    assert all(os.path.exists(p) for _r, p, _s in news), "未过期被误删"
    expect = sum(s for _r, p, s in olds)
    assert int(res["freed_bytes"]) == expect, \
        "freed_bytes(%s) 与实删(%s) 不一致" % (res["freed_bytes"], expect)


def test_unexpired_kept_and_latest_trusted_point_kept():
    """最后一份成功备份是「可信恢复点」，永不被清理。"""
    tid = _task("UT-可信点", days=1)
    only = _rec(tid, 30)
    plan = backup_cleanup.build_plan(task_id=tid, keep_min=0)
    clean = [i["record_id"] for i in ((plan or [{}])[0].get("items") or [])]
    assert str(only[0]) not in [str(x) for x in clean]


def test_count_and_keep_min_guards():
    t1 = _task("UT-份数", days=0, count=2)
    for _ in range(5):
        _rec(t1, 0)
    p1 = backup_cleanup.build_plan(task_id=t1, keep_min=0)
    c1 = [i["record_id"] for i in ((p1 or [{}])[0].get("items") or [])]
    assert 2 <= len(c1) <= 4, "count=2 / 5 份 → 待清 %d" % len(c1)

    t2 = _task("UT-最少", days=1)
    for _ in range(4):
        _rec(t2, 30)
    p2 = backup_cleanup.build_plan(task_id=t2, keep_min=2)
    c2 = [i["record_id"] for i in ((p2 or [{}])[0].get("items") or [])]
    assert len(c2) <= 2, "keep_min=2 应至少留 2 份，实清 %d" % len(c2)


def test_locked_artifact_protected_and_reported():
    tid = _task("UT-锁", days=1)
    lk = _rec(tid, 30, locked=1)
    _rec(tid, 30)
    _rec(tid, 0)
    res = backup_cleanup.run_cleanup(task_id=tid, keep_min=0, purge_records=False)
    assert os.path.exists(lk[1]), "locked 产物被删了"
    assert int(res["skipped_locked"]) >= 1, "报告未统计 skipped_locked"


def test_outside_managed_root_protected():
    tid = _task("UT-越界", days=1)
    out = os.path.join(_TMP, "outside.bin")
    with open(out, "wb") as f:
        f.write(b"o" * 1024)
    d = datetime.now() - timedelta(days=30)
    models.create_record({
        "task_id": tid, "db_type": "file", "backup_type": "full",
        "backup_mode": "file", "status": "success", "backup_path": out,
        "size_bytes": 1024,
        "started_at": d.isoformat(timespec="seconds"),
        "finished_at": d.isoformat(timespec="seconds"), "message": "out",
    })
    _rec(tid, 30)
    _rec(tid, 0)
    res = backup_cleanup.run_cleanup(task_id=tid, keep_min=0, purge_records=False)
    assert os.path.exists(out), "受管目录外文件被删了（危险）"
    assert int(res["skipped_outside"]) >= 1


def test_purge_semantics():
    t1 = _task("UT-purge-off", days=1)
    r1 = _rec(t1, 30)
    _rec(t1, 30)
    _rec(t1, 0)
    backup_cleanup.run_cleanup(task_id=t1, keep_min=0, purge_records=False)
    row = models.get_record(r1[0])
    assert row and str(row["status"]).startswith("expired"), "应标过期但保留记录"

    t2 = _task("UT-purge-on", days=1)
    r2 = _rec(t2, 30)
    _rec(t2, 30)
    _rec(t2, 0)
    backup_cleanup.run_cleanup(task_id=t2, keep_min=0, purge_records=True)
    assert models.get_record(r2[0]) is None, "purge=True 应删除记录"


def test_retention_audit_and_bulk_apply():
    """审计要能指出「没配策略的任务」，批量设置只动这些任务。"""
    t_no = _task("UT-无策略", days=0, count=0)
    t_yes = _task("UT-有策略", days=30, count=5)
    audit = backup_cleanup.retention_audit()
    assert audit["tasks_without_policy"] >= 1
    ids = {int(s["id"]) for s in audit["samples"]}
    assert t_no in ids or audit["tasks_without_policy"] > len(ids)

    dry = backup_cleanup.apply_default_retention(days=30, count=5, dry_run=True)
    assert dry["updated"] >= 1
    # 有策略的任务不应被改
    before = models.get_task(t_yes)["retention_days"]
    backup_cleanup.apply_default_retention(days=7, count=2)
    assert models.get_task(t_yes)["retention_days"] == before, "已有策略被覆盖了"
    assert models.get_task(t_no)["retention_days"] == 7

    # 都填 0 必须拒绝（等于永不清理）
    try:
        backup_cleanup.apply_default_retention(days=0, count=0)
        assert False, "应拒绝全 0"
    except ValueError:
        pass
