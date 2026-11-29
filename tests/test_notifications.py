# -*- coding: utf-8 -*-
"""站内通知中心（右上角铃铛）回归。

要求（用户口径）：所有备份成功/失败都要通知；可点击阅读，读后未读数减少；
支持已读/未读切换。本文件锁住：

1. 写入与去重（同一备份记录重复收尾不会刷两条）；
2. 未读数 = read_at IS NULL 的条数，已读后立即减少；
3. 单条/批量/全部已读、置回未读、删除；
4. 备份/恢复通知的字段与跳转链接；
5. API 契约（列表/角标/已读/删除）。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="notif_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["SCHEDULER_ENABLED"] = "0"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core import notifications as notif  # noqa: E402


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


@pytest.fixture(autouse=True)
def _clean():
    notif._ensure_table()
    notif.delete(all_items=True)
    yield


def test_create_and_unread_count():
    assert notif.unread_count() == 0
    nid = notif.create("backup", "success", "备份成功：t1", "msg")
    assert nid > 0
    assert notif.unread_count() == 1
    assert notif.summary()["unread"] == 1
    assert notif.summary()["by_category"].get("backup") == 1


def test_dedupe_by_key():
    k = "backup:123"
    a = notif.create("backup", "success", "备份成功：x", dedupe_key=k)
    b = notif.create("backup", "success", "备份成功：x", dedupe_key=k)
    assert a > 0 and b == 0, "同一 dedupe_key 不应重复入库"
    assert notif.unread_count() == 1


def test_mark_read_reduces_unread():
    a = notif.create("backup", "failure", "备份失败：a")
    b = notif.create("backup", "success", "备份成功：b")
    assert notif.unread_count() == 2
    assert notif.mark_read(ids=[a], reader="admin") == 1
    assert notif.unread_count() == 1
    # 重复标记不重复计数
    assert notif.mark_read(ids=[a], reader="admin") == 0
    assert notif.mark_read(all_unread=True, reader="admin") == 1
    assert notif.unread_count() == 0
    items = notif.list_notifications(status="read", limit=10)
    assert len(items) == 2
    assert all(i["unread"] is False for i in items)


def test_mark_unread_roundtrip():
    a = notif.create("restore", "success", "恢复成功：x")
    notif.mark_read(ids=[a])
    assert notif.unread_count() == 0
    assert notif.mark_unread(ids=[a]) == 1
    assert notif.unread_count() == 1


def test_list_filters_by_status_and_category():
    notif.create("backup", "success", "备份成功：1")
    notif.create("restore", "failure", "恢复失败：2")
    assert len(notif.list_notifications(status="unread")) == 2
    assert len(notif.list_notifications(category="backup")) == 1
    assert notif.list_notifications(category="alert") == []


def test_delete_and_prune():
    ids = [notif.create("system", "info", "事件 %d" % i) for i in range(3)]
    assert notif.delete(ids=[ids[0]]) == 1
    assert len(notif.list_notifications(limit=10)) == 2
    assert notif.delete(all_items=True) == 2


def test_backup_and_restore_notification_shape():
    task = {"id": 7, "name": "1129-通知测试"}
    nid = notif.notify_backup(task, 88, False, "磁盘不足", 0)
    row = [n for n in notif.list_notifications(limit=5) if n["id"] == nid][0]
    assert row["level"] == "failure"
    assert "1129-通知测试" in row["title"]
    assert row["link"].startswith("/records")
    assert row["ref_type"] == "backup_record" and row["ref_id"] == 88

    rid = notif.notify_restore({"db_type": "mysql"}, task, 99, True, "ok")
    row2 = [n for n in notif.list_notifications(limit=5) if n["id"] == rid][0]
    assert row2["category"] == "restore" and row2["level"] == "success"
    assert row2["ref_id"] == 99


def test_api_flow(client):
    a = notif.create("backup", "success", "备份成功：api")
    notif.create("backup", "failure", "备份失败：api")

    r = client.get("/api/notifications/count")
    assert r.status_code == 200
    assert r.get_json()["unread"] == 2

    r = client.get("/api/notifications?status=unread")
    body = r.get_json()
    assert r.status_code == 200 and len(body["items"]) == 2
    assert body["summary"]["unread"] == 2

    r = client.post("/api/notifications/read", json={"ids": [a]})
    assert r.status_code == 200 and r.get_json()["unread"] == 1

    r = client.post("/api/notifications/read", json={"all": True})
    assert r.get_json()["unread"] == 0

    r = client.post("/api/notifications/unread", json={"ids": [a]})
    assert r.get_json()["unread"] == 1

    r = client.delete("/api/notifications", json={"ids": [a]})
    assert r.status_code == 200 and notif.unread_count() == 0


def test_api_rejects_empty_payload(client):
    assert client.post("/api/notifications/read", json={}).status_code == 400
    assert client.post("/api/notifications/unread", json={}).status_code == 400
    assert client.delete("/api/notifications", json={}).status_code == 400


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
