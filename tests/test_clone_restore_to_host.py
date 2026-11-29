# -*- coding: utf-8 -*-
"""克隆服务「恢复到异机」入口回归。

背景（用户反馈）：克隆服务页面只有"克隆/校验/接管检查/销毁"，找不到"恢复"，
更没有"恢复到异机"。本接口把克隆**关联的备份记录**恢复到目标主机/目标库，
复用既有恢复通道（安全门、勒索拦截、审计、站内通知一致）。

本文件锁住 API 契约（真实恢复链路由 /root/e2e/clone_restore_only.py 覆盖）：
1. 克隆不存在 → 404；
2. 克隆未就绪（creating/failed/deleted）→ 400 且说明当前状态；
3. 未指定目标主机 → 400；
4. 目标库为空且未确认原位覆盖 → 400（防误覆盖源库）；
5. 正常参数 → 走到恢复通道（这里 monkeypatch，避免真连库）。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="clone_restore_")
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


@pytest.fixture()
def client(app):
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["user"] = {"username": "admin", "role": "admin"}
        yield c


def _mk_clone(status="ready", record_id=42):
    """直接落一条克隆台账（跳过真实拉起）。"""
    import core.db as db
    db.init_schema()          # clone_requests 表由 schema 统一创建
    rid = db.execute(
        "INSERT INTO clone_requests(source_record_id, target_env, target_host,"
        " status, requested_by, created_at) VALUES(?,?,?,?,?,?)",
        (record_id, "ut-env", "127.0.0.1", status, "tester", db.now_iso()))
    return int(rid)


def test_missing_clone_returns_404(client):
    r = client.post("/api/clone/99999/restore-to-host",
                    json={"target_host": "127.0.0.1", "target_db": "x"})
    assert r.status_code == 404


def test_not_ready_clone_is_rejected(client):
    cid = _mk_clone(status="creating")
    r = client.post("/api/clone/%d/restore-to-host" % cid,
                    json={"target_host": "127.0.0.1", "target_db": "x"})
    assert r.status_code == 400
    assert "ready" in (r.get_json().get("error") or "")


def test_target_host_required(client):
    cid = _mk_clone()
    r = client.post("/api/clone/%d/restore-to-host" % cid,
                    json={"target_db": "x"})
    assert r.status_code == 400
    assert "目标主机" in (r.get_json().get("error") or "")


def test_empty_target_db_requires_confirmation(client):
    cid = _mk_clone()
    r = client.post("/api/clone/%d/restore-to-host" % cid,
                    json={"target_host": "127.0.0.1", "target_db": ""})
    assert r.status_code == 400
    body = r.get_json()
    assert body.get("same_db_requires_confirm") is True


def test_restore_invokes_restore_channel(client, monkeypatch):
    """正常参数应进入恢复通道，并把目标主机/库如实透传。"""
    from core import scheduler
    captured = {}

    def _fake(record_id, **kw):
        captured["record_id"] = record_id
        captured.update(kw)
        return {"id": 777, "status": "success", "message": "恢复成功(ut)"}

    monkeypatch.setattr(scheduler, "run_restore_now", _fake)
    cid = _mk_clone(record_id=42)
    r = client.post("/api/clone/%d/restore-to-host" % cid, json={
        "target_host": "192.168.220.171", "target_port": 3306,
        "target_host_user": "root", "target_host_password": "pw",
        "target_db": "orders_restore", "overwrite": "always"})
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["ok"] is True and body["restore"]["id"] == 777
    assert captured["record_id"] == 42
    assert captured["target_host"] == "192.168.220.171"
    assert captured["target_db"] == "orders_restore"
    assert captured["restore_options"]["overwrite"] == "always"


def test_precheck_block_returns_report(client, monkeypatch):
    """预检拦截：400 + 预检报告（前端可直接展示逐项结论）。"""
    from core import scheduler

    class _Blocked(Exception):
        report = {"items": [{"item": "artifact", "level": "fail",
                             "message": "产物不存在"}], "failed": 1}

    def _fake(record_id, **kw):
        raise _Blocked("恢复预检未通过")

    monkeypatch.setattr(scheduler, "run_restore_now", _fake)
    cid = _mk_clone()
    r = client.post("/api/clone/%d/restore-to-host" % cid,
                    json={"target_host": "127.0.0.1", "target_db": "x"})
    assert r.status_code == 400
    body = r.get_json()
    assert body["ok"] is False
    assert body["precheck"]["failed"] == 1


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
