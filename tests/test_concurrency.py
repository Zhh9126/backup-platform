# -*- coding: utf-8 -*-
"""并发能力回归：多任务同时发起 / 并发上限 / 队列去重 / 配置热更新。

覆盖 v2.3.7 的：
- core/scheduler.py submit_task_now + _BACKUP_EXECUTOR + _RUNNING_TASKS
- _ConcurrencyController 的 permit 释放修复与配置热变更
- api/tasks.py quick-backup 并行投递、/tasks/<id>/run 的 async 模式
- api/system.py /system/concurrency 读写端点
"""
import threading
import time

import pytest

import config
import core.scheduler as scheduler


# --------------------------------------------------------------------------
# 并发控制器
# --------------------------------------------------------------------------

def test_limit_sources_and_clamp(monkeypatch):
    c = scheduler._ConcurrencyController()
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 0)
    monkeypatch.setattr(scheduler.db, "get_system_config", lambda k, d=None: "7")
    assert c.limit() == 7
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 3)
    assert c.limit() == 3                       # env 覆盖 system_config
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 999)
    assert c.limit() == 64                      # 上限钳制
    monkeypatch.setattr(scheduler.db, "get_system_config",
                        lambda k, d=None: (_ for _ in ()).throw(ValueError("db down")))
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 0)
    assert c.limit() == 2                       # 读配置异常回落缺省 2


def test_limit_change_preserves_active_permits(monkeypatch):
    c = scheduler._ConcurrencyController()
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 2)
    first = c.acquire()
    second = c.acquire()
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 1)
    c.invalidate()
    acquired = threading.Event()
    def wait_for_permit():
        permit = c.acquire()
        acquired.set()
        c.release(permit)
    worker = threading.Thread(target=wait_for_permit)
    worker.start()
    try:
        assert not acquired.wait(0.05)
        c.release(first)
        assert not acquired.wait(0.05)
        c.release(second)
        assert acquired.wait(2)
    finally:
        c.release(first)
        c.release(second)
        worker.join(3)


def test_increased_limit_keeps_existing_tasks_in_budget(monkeypatch):
    c = scheduler._ConcurrencyController()
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 1)
    first = c.acquire()
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 2)
    c.invalidate()
    second = c.acquire()
    assert len(c._permits) == 2
    c.release(first)
    c.release(first)
    assert len(c._permits) == 1
    c.release(second)


# --------------------------------------------------------------------------
# 并行执行器：真实并行 + 去重 + 异常回滚
# --------------------------------------------------------------------------

def _fake_task(tid):
    return {"id": tid, "name": f"task-{tid}", "db_type": "mysql",
            "extra_options": {}, "backup_type": "full"}


def _wait_idle(tids, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if not any(scheduler.is_task_submitted(t) for t in tids):
            return True
        time.sleep(0.02)
    return False


def test_parallel_submit_respects_limit(monkeypatch):
    """4 个备份并发进入执行闸，真实并行度必须等于 max_concurrent_backups=2。

    2026-11-28 修正：
    1) 原用例经持久化队列（submit_task_now + 后台 worker），单测进程里 worker
       生命周期不可控（全量跑时被前序用例影响而不消费，done 恒为空）；
    2) 并发上限由 core/scheduler._ConcurrencyController 决定，优先级是
       env AIDBM_MAX_CONCURRENT_BACKUPS > system_config > 默认 2，
       monkeypatch config.MAX_CONCURRENT_BACKUPS 对它无效。
    这里直接并发调用 _execute_backup（并发闸的真实位置）并设环境变量后失效缓存。
    """
    import concurrent.futures as cf
    import core.resource_budget as _rb
    monkeypatch.setattr(_rb, "check", lambda task=None: {
        "ok": True, "free_memory_mb": 99999, "free_disk_gb": 999})
    monkeypatch.setenv("AIDBM_MAX_CONCURRENT_BACKUPS", "2")
    scheduler._CONCURRENCY.invalidate()
    monkeypatch.setattr(scheduler.models, "get_task",
                        lambda tid, include_secret=False: _fake_task(tid))
    try:
        from core import source_guard
        monkeypatch.setattr(source_guard, "guard_before_backup",
                            lambda task, operator=None: {"blocked": False})
    except Exception:  # noqa: BLE001 —— 旧版本无此钩子时不影响并发断言
        pass

    lock = threading.Lock()
    state = {"active": 0, "peak": 0, "done": []}

    def fake_core(task, bt, operator=None):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.12)                        # 制造重叠窗口
        with lock:
            state["active"] -= 1
            state["done"].append(task["id"])
        return {"status": "success"}

    monkeypatch.setattr(scheduler, "_execute_backup_core", fake_core)
    ids = [9101, 9102, 9103, 9104]
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(lambda t: scheduler._execute_backup(_fake_task(t), "full"), ids))
    assert sorted(state["done"]) == sorted(ids)
    assert state["peak"] == 2, f"真实并行度应等于上限 2，实际 {state['peak']}"


def test_duplicate_submit_rejected(monkeypatch):
    """同一任务重复投递必须被去重（不看 worker 是否消费）。"""
    import core.resource_budget as _rb
    monkeypatch.setattr(_rb, "check", lambda task=None: {
        "ok": True, "free_memory_mb": 99999, "free_disk_gb": 999})
    monkeypatch.setattr(scheduler.models, "get_task",
                        lambda tid, include_secret=False: _fake_task(tid))
    from core import task_queue
    monkeypatch.setattr(task_queue, "enqueue", lambda tid, bt, op: (1, False))
    monkeypatch.setattr(scheduler, "_ensure_queue_worker", lambda: None)
    first = scheduler.submit_task_now(9201)
    assert first.get("accepted")
    monkeypatch.setattr(task_queue, "enqueue", lambda tid, bt, op: (1, True))
    second = scheduler.submit_task_now(9201)
    assert second.get("accepted") is False and second.get("duplicate") is True


def test_submit_failure_rolls_back_dedup(monkeypatch):
    monkeypatch.setattr(scheduler.models, "get_task",
                        lambda tid, include_secret=False: _fake_task(tid))

    # 提交已改为「持久化队列（task_queue.enqueue）」，不再用线程池 executor：
    # 这里模拟入队本身抛错，验证去重标记会被释放（不允许出现僵尸 running）。
    from core import task_queue

    class BrokenQueue:
        @staticmethod
        def enqueue(*args, **kwargs):
            raise RuntimeError("queue full")

    monkeypatch.setattr(task_queue, "enqueue", BrokenQueue.enqueue)
    res = scheduler.submit_task_now(9301)
    assert res.get("accepted") is False
    assert scheduler.is_task_submitted(9301) is False, "提交失败必须释放去重标记"
    # 修复后可再次提交（不残留僵尸 running）
    monkeypatch.setattr(scheduler.models, "get_task",
                        lambda tid, include_secret=False: None)
    assert scheduler.submit_task_now(9301).get("accepted") is False


# --------------------------------------------------------------------------
# API 契约
# --------------------------------------------------------------------------

@pytest.fixture()
def client():
    from app import create_app
    app = create_app()
    app.config["TESTING"] = True
    with app.test_client() as c:
        with c.session_transaction() as s:
            s["user"] = {"id": 1, "username": "admin",
                         "display_name": "admin", "role": "admin"}
        yield c


def test_concurrency_config_api(client, monkeypatch):
    # 隔离 system_config 读写，避免测试把并发上限写进真实运行元库
    store = {"max_concurrent_backups": "2"}
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", 0)
    monkeypatch.setattr(scheduler.db, "get_system_config",
                        lambda k, d=None: store.get(k, d))
    monkeypatch.setattr(scheduler.db, "set_system_config",
                        lambda k, v: store.__setitem__(k, str(v)))
    r = client.get("/api/system/concurrency")
    assert r.status_code == 200
    body = r.get_json()
    assert 1 <= body["max_concurrent_backups"] <= 64
    assert "stats" in body and "submitted" in body["stats"]
    r2 = client.put("/api/system/concurrency", json={"max_concurrent_backups": 4})
    assert r2.status_code == 200, r2.get_data(as_text=True)
    assert r2.get_json()["effective"] == 4
    assert client.get("/api/system/concurrency").get_json()["max_concurrent_backups"] == 4
    assert client.put("/api/system/concurrency",
                      json={"max_concurrent_backups": 0}).status_code == 400
    assert store["max_concurrent_backups"] == "4"


def test_quick_backup_uses_parallel_submit(client, monkeypatch):
    calls = []

    def fake_submit(tid, backup_type=None, operator=None):
        calls.append((tid, backup_type, operator))
        return {"accepted": True, "task_id": tid, "status": "running",
                "message": "已提交并行执行队列"}

    monkeypatch.setattr(scheduler, "submit_task_now", fake_submit)
    monkeypatch.setattr(scheduler, "concurrency_stats", lambda: {"submitted": 2})
    monkeypatch.setattr("api.tasks.models.list_tasks",
                        lambda include_secret=False: [
                            {"id": 1, "name": "a", "enabled": 1},
                            {"id": 2, "name": "b", "enabled": 1},
                            {"id": 3, "name": "c", "enabled": 0},
                        ])
    r = client.post("/api/tasks/quick-backup", json={"task_ids": [1, 2]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["triggered"] == 2 and body["total"] == 2 and body["parallel"] is True
    assert [c[0] for c in calls] == [1, 2]
    assert all(c[1] == "full" and c[2] == "quick-backup" for c in calls)


def test_quick_backup_rejects_bad_task_ids(client):
    """用户可控的 task_ids 不能把接口打成 500。"""
    for payload in ({"task_ids": "1,2"}, {"task_ids": ["abc"]},
                    {"task_ids": [None]}, {"task_ids": {"a": 1}}):
        r = client.post("/api/tasks/quick-backup", json=payload)
        assert r.status_code == 400, (payload, r.status_code)


def test_run_task_async_mode(client, monkeypatch):
    monkeypatch.setattr(scheduler, "submit_task_now",
                        lambda tid, backup_type=None, operator=None: {
                            "accepted": True, "task_id": tid, "status": "running"})
    monkeypatch.setattr(scheduler, "is_task_submitted", lambda tid: False)
    r = client.post("/api/tasks/44/run", json={"async": True})
    assert r.status_code == 202
    assert r.get_json()["accepted"] is True
    monkeypatch.setattr(scheduler, "submit_task_now",
                        lambda tid, backup_type=None, operator=None: {
                            "accepted": False, "duplicate": True})
    assert client.post("/api/tasks/44/run",
                       json={"async": True}).status_code == 409


def test_quick_backup_defaults_to_all_enabled_tasks(client, monkeypatch):
    """不传 task_ids 时一键备份全部启用任务，停用任务不触发。"""
    calls = []

    def fake_submit(tid, backup_type=None, operator=None):
        calls.append((tid, backup_type, operator))
        return {"accepted": True, "task_id": tid}

    monkeypatch.setattr(scheduler, "submit_task_now", fake_submit)
    monkeypatch.setattr(scheduler, "concurrency_stats",
                        lambda: {"submitted": len(calls)})
    monkeypatch.setattr("api.tasks.models.list_tasks",
                        lambda include_secret=False: [
                            {"id": 11, "name": "a", "enabled": 1},
                            {"id": 12, "name": "b", "enabled": 1},
                            {"id": 13, "name": "off", "enabled": 0},
                        ])
    r = client.post("/api/tasks/quick-backup", json={})
    assert r.status_code == 200
    body = r.get_json()
    assert body["triggered"] == 2 and body["total"] == 2
    assert body["parallel"] is True
    assert [c[0] for c in calls] == [11, 12]
    assert all(c[1] == "full" and c[2] == "quick-backup" for c in calls)


def test_quick_backup_isolates_single_task_failure(client, monkeypatch):
    """单任务投递失败不影响同批其它任务，逐任务结果如实返回。"""
    def fake_submit(tid, backup_type=None, operator=None):
        if tid == 2:
            raise RuntimeError("目标主机不可达")
        return {"accepted": True, "task_id": tid}

    monkeypatch.setattr(scheduler, "submit_task_now", fake_submit)
    monkeypatch.setattr(scheduler, "concurrency_stats", lambda: {})
    monkeypatch.setattr("api.tasks.models.list_tasks",
                        lambda include_secret=False: [
                            {"id": 1, "name": "a", "enabled": 1},
                            {"id": 2, "name": "b", "enabled": 1},
                            {"id": 3, "name": "c", "enabled": 1},
                        ])
    r = client.post("/api/tasks/quick-backup", json={"task_ids": [1, 2, 3]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 3 and body["triggered"] == 2
    bad = next(x for x in body["results"] if x["task_id"] == 2)
    assert bad["ok"] is False and "目标主机不可达" in bad["message"]


def test_quick_backup_rejects_when_no_enabled_task(client, monkeypatch):
    monkeypatch.setattr("api.tasks.models.list_tasks",
                        lambda include_secret=False: [
                            {"id": 1, "name": "off", "enabled": 0}])
    r = client.post("/api/tasks/quick-backup", json={})
    assert r.status_code == 400
    assert "没有可备份的启用任务" in r.get_json()["error"]
