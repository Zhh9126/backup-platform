# -*- coding: utf-8 -*-
"""块级作业的可观测性 / 僵尸自愈 / 删除（2026-12-02 现场修复的回归）。

现场问题：整机块级备份跑几十 GB 时，作业表一直显示
「running / 0 成员 / 0 B」，进程被杀后 running 永不结束；用户看不到任何
进度与失败原因，也没有日志入口。这里锁住四条语义：

1. 作业行**先建后扫**，并把进度（成员数/字节/当前成员）与心跳落库；
2. 无心跳的 running 作业被判 failed 并给出可执行原因；
3. running 作业删除需要 force（避免把真的在跑的任务记录误删）；
4. 操作日志只能读 operations 目录内的文件（防路径穿越）。
"""
import os
import time

import pytest

from core import block_backup, db, oplog


@pytest.fixture()
def workspace(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.bin").write_bytes(os.urandom(300 * 1024))
    (src / "中文.txt").write_text("块级作业进度回归" * 50, encoding="utf-8")
    return str(src), str(tmp_path / "store")


def test_run_writes_progress_and_heartbeat(workspace):
    src, store = workspace
    job = block_backup.run("os", [src], name="pytest-block-progress",
                           store_root=store)
    assert job["ok"] is True
    listed = [j for j in block_backup.list_jobs("os", limit=20)
              if int(j["id"]) == int(job["job_id"])]
    assert listed, "作业未出现在 list_jobs"
    row = listed[0]
    assert int(row["progress_members"] or 0) >= 1
    assert int(row["member_count"] or 0) >= 1
    assert int(row["heartbeat_at"] or 0) > 0
    assert int(row["progress_bytes"] or 0) > 0
    block_backup.delete_job(int(job["job_id"]), force=True)


def test_reap_stale_running_marks_failed_with_reason(workspace):
    _src, store = workspace
    job_id = int(db.execute(
        "INSERT INTO block_jobs(scope,name,level,store_root,status,created_at,"
        "started_at,heartbeat_at,progress_members,message) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("os", "pytest-stale", "full", store, "running", db.now_iso(),
         db.now_iso(), int(time.time()) - 7200, 5, "卡住的旧作业")) or 0)
    n = block_backup.reap_stale_running(timeout_sec=900)
    row = block_backup.get_job(job_id)
    assert n >= 1
    assert row["status"] == "failed"
    assert "心跳" in (row["message"] or "")
    block_backup.delete_job(job_id, force=True)


def test_delete_running_job_requires_force(workspace):
    _src, store = workspace
    job_id = int(db.execute(
        "INSERT INTO block_jobs(scope,name,level,store_root,status,created_at,"
        "started_at,heartbeat_at) VALUES(?,?,?,?,?,?,?,?)",
        ("os", "pytest-running", "full", store, "running", db.now_iso(),
         db.now_iso(), int(time.time()))) or 0)
    with pytest.raises(ValueError):
        block_backup.delete_job(job_id)
    assert block_backup.delete_job(job_id, force=True)["deleted"] == job_id
    assert block_backup.get_job(job_id) is None


def test_oplog_read_path_stays_inside_operations_root(tmp_path):
    root = oplog.operations_root()
    root.mkdir(parents=True, exist_ok=True)
    inside = root / "pytest_read_path.log"
    inside.write_text("第一行\n第二行\n", encoding="utf-8")
    try:
        text = oplog.read_path(str(inside))
        assert "第二行" in text
    finally:
        try:
            inside.unlink()
        except OSError:
            pass
    outside = tmp_path / "secret.log"
    outside.write_text("不应被读到", encoding="utf-8")
    assert oplog.read_path(str(outside)) == ""


def test_os_record_log_path_columns_present():
    """记录列表必须带日志路径与心跳字段，前端「日志」按钮才有数据源。"""
    from core import os_backup
    db.init_schema()
    conn = db.get_conn()
    try:
        os_backup.init_schema(conn)
    finally:
        try:
            conn.close()
        except Exception:                   # noqa: BLE001
            pass
    rows = os_backup.list_records(1)
    if rows:
        assert "log_path" in dict(rows[0])
        assert "heartbeat_at" in dict(rows[0])
