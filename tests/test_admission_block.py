# -*- coding: utf-8 -*-
"""准入拦截（磁盘/内存不足）回归测试。

背景（2026-11-27 实测缺陷）：资源保护拦截此前直接 return 一个裸 dict——
异步队列拿到后无条件 complete(ok=True) → 队列显示 done、error 为空、
backup_records 无记录、last_status 停在 never；用户点「立即备份」看到
「已进入执行队列」，后台什么都没发生，完全静默。

本测试锁定修复后的契约：
1. 同步通道 blocked → HTTP 507（不再 200）
2. 异步通道 blocked → HTTP 507（不再 202 accepted / 404）
3. 拦截必须落一条 failed 备份记录，message 带原因
4. 任务 last_status 置 failed（不再停 never）
5. 入队前拦截：不产生队列记录
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="adm_block_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["LOG_DIR"] = os.path.join(_TMP, "logs")
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ["AIDBM_TESTING"] = "1"

import pytest

_BUDGET = {"ok": False, "reason": "备份盘可用空间 1GB 低于保护阈值 5GB"}


@pytest.fixture(scope="module")
def app():
    from app import create_app
    application = create_app()
    application.config.update(TESTING=True)
    return application


@pytest.fixture
def client(app):
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["user"] = {"username": "admin", "role": "admin",
                            "display_name": "admin", "id": 1}
        yield c


@pytest.fixture
def blocked(monkeypatch):
    """把资源预算判定强制为「不足」，模拟磁盘/内存低于保护阈值。"""
    from core import resource_budget
    monkeypatch.setattr(resource_budget, "check",
                        lambda task=None: dict(_BUDGET))


@pytest.fixture
def task_id(app):
    import core.db as db
    return db.execute(
        "INSERT INTO backup_tasks (name, db_type, host, port, username,"
        " db_name, backup_mode, backup_type, enabled, biz_system)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("准入拦截测试", "mysql", "127.0.0.1", 3307, "root", "x",
         "logical", "full", 1, "测试"))


def test_sync_channel_returns_507(client, blocked, task_id):
    r = client.post("/api/tasks/%s/run" % task_id, json={})
    assert r.status_code == 507, r.status_code
    body = r.get_json() or {}
    assert "低于保护阈值" in str(body.get("error") or body.get("message"))
    assert body.get("status") == "blocked"


def test_async_channel_returns_507(client, blocked, task_id):
    r = client.post("/api/tasks/%s/run" % task_id, json={"async": True})
    assert r.status_code == 507, r.status_code
    # 不能退化成「任务不存在」404，也不能假装已受理
    assert r.status_code not in (404, 202)
    assert r.get_json().get("accepted") is False


def test_blocked_leaves_failed_record(client, blocked, task_id):
    import core.db as db
    client.post("/api/tasks/%s/run" % task_id, json={})
    recs = db.query(
        "SELECT status, message FROM backup_records WHERE task_id=?"
        " ORDER BY id DESC", (task_id,))
    assert recs, "拦截后必须留痕，否则用户无从得知本次没跑"
    assert recs[0]["status"] == "failed"
    assert "准入拦截" in (recs[0]["message"] or "")


def test_task_status_marked_failed(client, blocked, task_id):
    import core.db as db
    client.post("/api/tasks/%s/run" % task_id, json={})
    row = db.query_one("SELECT last_status FROM backup_tasks WHERE id=?",
                       (task_id,))
    assert row and row["last_status"] == "failed"


def test_not_enqueued_when_blocked(client, blocked, task_id):
    import core.db as db
    client.post("/api/tasks/%s/run" % task_id, json={"async": True})
    try:
        rows = db.query("SELECT id FROM task_execution_queue WHERE task_id=?",
                        (task_id,))
    except Exception:
        rows = []          # 隔离库未建队列表 = 必然未入队
    assert not rows


def test_normal_path_unaffected(client, monkeypatch, task_id):
    """预算充足时不得误伤：仍返回非 507（引擎失败属另一种语义）。"""
    from core import resource_budget
    monkeypatch.setattr(resource_budget, "check",
                        lambda task=None: {"ok": True, "free_disk_gb": 100,
                                           "free_memory_mb": 8000})
    r = client.post("/api/tasks/%s/run" % task_id, json={})
    assert r.status_code != 507
