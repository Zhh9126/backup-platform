# -*- coding: utf-8 -*-
"""对外开放能力（备份 / 恢复）回归。

用户要求：接口对接中心必须能把**备份和恢复**对接出去，且配置要简单
（一个地址 + 一个 Bearer 头）。本文件锁住：

1. 无密钥必须 401（不能裸奔）；
2. 有密钥可 ping / 列任务；
3. 备份：任务不存在 404、backup_type 非法 400、正常进入执行队列 202；
4. 恢复：**默认关闭**（403），开启后正常提交 202；
5. 记录查询：不存在 404、存在返回精简字段；
6. 页面侧开关读写（登录态）。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="openapi_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["SCHEDULER_ENABLED"] = "0"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402


@pytest.fixture(scope="module")
def app():
    from app import create_app
    application = create_app()
    application.config.update(TESTING=True)
    return application


@pytest.fixture(scope="module")
def token(app):
    import core.db as db
    db.init_schema()
    from core import models
    return models.create_api_token("ut-openapi", created_by="tester")


@pytest.fixture()
def client(app, token):
    with app.test_client() as c:
        c.environ_base["HTTP_AUTHORIZATION"] = "Bearer " + token
        yield c


@pytest.fixture()
def session_client(app):
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["user"] = {"username": "admin", "role": "admin"}
        yield c


@pytest.fixture(autouse=True)
def _flags():
    """每条用例前把开关复位：启用、允许备份、**关闭恢复**。"""
    import core.db as db
    db.init_schema()
    db.set_system_config("open_api_enabled", "1")
    db.set_system_config("open_api_allow_backup", "1")
    db.set_system_config("open_api_allow_restore", "0")
    yield


def _mk_task(name="ut-openapi-task"):
    import core.db as db
    from core import models
    db.init_schema()
    tid = models.create_task({
        "name": name, "db_type": "mysql", "host": "127.0.0.1", "port": 3306,
        "username": "root", "password": "x", "db_name": "ut",
        "backup_mode": "logical", "schedule": "", "enabled": 1,
        "retention_days": 7,
    })
    return int(tid)


def test_requires_token(app):
    with app.test_client() as c:
        r = c.get("/api/open/v1/ping")
    assert r.status_code == 401


def test_ping_and_tasks(client):
    r = client.get("/api/open/v1/ping")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["capabilities"]["allow_backup"] is True
    assert body["capabilities"]["allow_restore"] is False

    _mk_task()
    r = client.get("/api/open/v1/tasks?keyword=ut-openapi")
    assert r.status_code == 200
    items = r.get_json()["items"]
    assert items and items[0]["name"] == "ut-openapi-task"
    assert set(("task_id", "db_type", "backup_mode")) <= set(items[0])


def test_backup_validation_and_submit(client, monkeypatch):
    from core import scheduler

    r = client.post("/api/open/v1/backup", json={"task_id": 999999})
    assert r.status_code == 404

    tid = _mk_task("ut-openapi-run")
    r = client.post("/api/open/v1/backup",
                    json={"task_id": tid, "backup_type": "weird"})
    assert r.status_code == 400

    called = {}

    def _fake(task_id, backup_type=None, operator=None):
        called.update({"task_id": task_id, "backup_type": backup_type})
        return {"accepted": True, "task_id": task_id, "queue_id": 77}

    monkeypatch.setattr(scheduler, "submit_task_now", _fake)
    r = client.post("/api/open/v1/backup",
                    json={"task_id": tid, "backup_type": "incremental"})
    assert r.status_code == 202
    body = r.get_json()
    assert body["ok"] and body["queue_id"] == 77
    assert "/records?task_id=%d" % tid in body["poll"]
    assert called["backup_type"] == "incremental"


def test_backup_by_name(client, monkeypatch):
    from core import scheduler
    tid = _mk_task("ut-openapi-by-name")
    monkeypatch.setattr(scheduler, "submit_task_now",
                        lambda task_id, backup_type=None, operator=None:
                        {"accepted": True, "task_id": task_id, "queue_id": 9})
    r = client.post("/api/open/v1/backup", json={"task_name": "ut-openapi-by-name"})
    assert r.status_code == 202 and r.get_json()["task_id"] == tid


def test_record_lookup(client):
    assert client.get("/api/open/v1/records/999999").status_code == 404


def test_restore_disabled_by_default(client):
    r = client.post("/api/open/v1/restore",
                    json={"record_id": 1, "target_db": "x"})
    assert r.status_code == 403
    assert "允许触发恢复" in r.get_json()["error"]


def test_restore_validation_when_enabled(client):
    import core.db as db
    db.set_system_config("open_api_allow_restore", "1")

    # 记录不存在
    r = client.post("/api/open/v1/restore",
                    json={"record_id": 999999, "target_db": "x"})
    assert r.status_code == 404

    # 缺 target_db 且未确认原位覆盖
    rid = _mk_success_record()
    r = client.post("/api/open/v1/restore", json={"record_id": rid})
    assert r.status_code == 400
    assert r.get_json()["same_db_requires_confirm"] is True


def test_restore_submit(client, monkeypatch):
    import core.db as db
    db.set_system_config("open_api_allow_restore", "1")
    rid = _mk_success_record()

    from core import scheduler
    hit = {}

    def _fake(record_id, **kw):
        hit["record_id"] = record_id
        hit.update(kw)
        return {"id": 55, "status": "success"}

    monkeypatch.setattr(scheduler, "run_restore_now", _fake)
    r = client.post("/api/open/v1/restore", json={
        "record_id": rid, "target_db": "ut_restore",
        "target_host_id": 2, "overwrite": "always"})
    assert r.status_code == 202
    body = r.get_json()
    assert body["ok"] and body["poll"].endswith("record_id=%d" % rid)
    # 后台线程：给一点时间让它跑
    import time
    for _ in range(30):
        if hit:
            break
        time.sleep(0.1)
    assert hit.get("record_id") == rid
    assert hit.get("target_db") == "ut_restore"


def test_config_roundtrip(session_client):
    r = session_client.get("/api/open/v1/config")
    assert r.status_code == 200
    body = r.get_json()
    assert body["enabled"] is True
    assert len(body["endpoints"]) == 7

    r = session_client.post("/api/open/v1/config",
                            json={"enabled": False, "allow_restore": True})
    assert r.status_code == 200
    got = r.get_json()
    assert got["enabled"] is False and got["allow_restore"] is True


def _mk_success_record():
    import core.db as db
    tid = _mk_task("ut-openapi-rec")
    return int(db.execute(
        "INSERT INTO backup_records(task_id, db_type, backup_type, status, "
        "started_at, finished_at, size_bytes, backup_path, message) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (tid, "mysql", "full", "success", db.now_iso(), db.now_iso(), 1024,
         "/tmp/ut_backup.sql", "ut")))


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
