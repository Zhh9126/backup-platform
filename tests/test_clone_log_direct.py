# -*- coding: utf-8 -*-
"""克隆服务：执行日志持久化 + 直连克隆（源=数据库任务，2026-12-02）。

用户诉求：「克隆服务也需要添加日志的按钮，需要查看详细的日志」「直接把数据库
进行克隆，不是克隆备份任务的」。

锁定：
1. record_step 落盘（进程重启不丢），read_clone_log 读文件、无文件回退 note；
2. update_clone_request 允许回填 source_record_id（缺了会被白名单静默丢弃，
   表现为「开始克隆：备份记录 None、产物 -」）；
3. request_clone 支持 task_id（不要求先有备份），note 带 [source=task:N]；
4. 既无记录也无任务时给中文可执行报错。
"""
import os
import sys
import tempfile
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="clone_log_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

config.META_DB_PATH = os.environ["META_DB_PATH"]
config.BACKUP_ROOT = os.environ["BACKUP_ROOT"]

from core import db as _db  # noqa: E402

_db.init_schema()

from core import clone_service, models  # noqa: E402


def _mk_task(db_type="mysql", host="127.0.0.1", port=3307):
    return int(_db.execute(
        "INSERT INTO backup_tasks(name, db_type, host, port, username, password,"
        " db_name, backup_mode, enabled, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("ut-clone-%s" % db_type, db_type, host, port, "root", "", "e2e_x",
         "logical", 0, _db.now_iso())))


def _mk_request(note=""):
    return models.create_clone_request({
        "source_record_id": None, "target_env": "ut-env",
        "target_host": "127.0.0.1", "target_password": "", "status": "pending",
        "purpose": "test", "requested_by": "tester", "note": note, "databases": ""})


# --------------------------------------------------------------------------- #
# 1. 日志持久化
# --------------------------------------------------------------------------- #
def test_record_step_writes_file_and_reads_back():
    rid = 990001
    clone_service.record_step(rid, "第一步：创建申请")
    clone_service.record_step(rid, "第二步：即时快照")
    data = clone_service.read_clone_log(rid)
    assert data["source"] == "file"
    assert data["log_path"].endswith("990001.log")
    assert any("第一步" in x for x in data["lines"])
    assert any("第二步" in x for x in data["lines"])


def test_read_clone_log_falls_back_to_note():
    rid = _mk_request(note="[clone_mode=logical]\n历史请求没有日志文件")
    # 该请求从未调用 record_step → 无日志文件
    path = clone_service.clone_log_path(rid)
    if path and os.path.isfile(path):
        os.remove(path)
    data = clone_service.read_clone_log(rid)
    assert data["source"] == "note"
    assert any("历史请求没有日志文件" in x for x in data["lines"])


def test_log_file_survives_new_service_instance():
    """日志在磁盘，换进程/换实例仍可读（内存 buffer 会丢，文件不会）。"""
    rid = 990002
    clone_service.record_step(rid, "进程 A 写入的步骤")
    clone_service._STEPS.clear()          # 模拟进程重启（内存丢失）
    data = clone_service.read_clone_log(rid)
    assert data["source"] == "file"
    assert any("进程 A 写入的步骤" in x for x in data["lines"])


# --------------------------------------------------------------------------- #
# 2. 白名单：直连克隆快照完成后回填 source_record_id
# --------------------------------------------------------------------------- #
def test_update_clone_request_allows_source_record_id():
    rid = _mk_request()
    models.update_clone_request(rid, {"source_record_id": 12345})
    assert models.get_clone_request(rid)["source_record_id"] == 12345


# --------------------------------------------------------------------------- #
# 3. 直连克隆：源可以是数据库任务
# --------------------------------------------------------------------------- #
def test_request_clone_accepts_task_id_without_record():
    svc = clone_service.CloneService()
    tid = _mk_task("mysql")
    with mock.patch.object(clone_service.config, "CLONE_AUTO_APPROVE", True), \
            mock.patch.object(clone_service.CloneService, "_provision_async",
                              lambda self, rid: None):
        req = svc.request_clone(None, "ut-direct", "tester",
                                target_host="127.0.0.1", task_id=tid)
    assert "[source=task:%d]" % tid in (req.get("note") or "")
    assert svc._task_id_of(req) == tid
    assert not req.get("source_record_id")


def test_request_clone_requires_some_source():
    svc = clone_service.CloneService()
    try:
        svc.request_clone(None, "ut-env", "tester", target_host="127.0.0.1")
    except ValueError as e:
        assert "克隆来源" in str(e)
    else:
        raise AssertionError("既无记录也无任务时必须拒绝")


def test_request_clone_rejects_missing_task():
    svc = clone_service.CloneService()
    try:
        svc.request_clone(None, "ut-env", "tester",
                          target_host="127.0.0.1", task_id=999999)
    except ValueError as e:
        assert "源数据库任务不存在" in str(e)
    else:
        raise AssertionError("任务不存在时必须拒绝")


# --------------------------------------------------------------------------- #
# 4. 列表要能看出直连克隆的源任务
# --------------------------------------------------------------------------- #
def test_list_clones_exposes_source_task():
    svc = clone_service.CloneService()
    tid = _mk_task("postgresql", port=5785)
    rid = _mk_request(note="[clone_mode=logical][source=task:%d]" % tid)
    rows = [r for r in svc.list_clones() if r.get("id") == rid]
    assert rows, "列表应包含该请求"
    assert rows[0].get("source_task_id") == tid
