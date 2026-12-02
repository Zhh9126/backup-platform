# -*- coding: utf-8 -*-
"""卷级持续保护：手动抓点改后台执行（2026-12-02 现场问题）。

现场：点「立即抓一个恢复点」没反应，最后报错，也没有详细日志。
根因：整卷读取+分块在 HTTP 请求里同步跑，几百 GB 必然超时；失败原因只落在
响应体里一闪而过。修复后：立即返回 accepted、后台线程执行、进度写
last_message、失败写 last_error + 系统日志。
"""
import os
import sys
import tempfile
import time

import pytest

_TMP = tempfile.mkdtemp(prefix="aidbm_vcdp_async_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
os.environ["SCHEDULER_ENABLED"] = "0"

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config                                     # noqa: E402

config.META_DB_PATH = os.environ["META_DB_PATH"]
config.BACKUP_ROOT = os.environ["BACKUP_ROOT"]

from core import db, volume_cdp                   # noqa: E402


@pytest.fixture(autouse=True)
def _isolate():
    config.META_DB_PATH = os.environ["META_DB_PATH"]
    config.BACKUP_ROOT = os.environ["BACKUP_ROOT"]
    volume_cdp._ensure_table()
    db.execute("DELETE FROM volume_cdp_points")
    db.execute("DELETE FROM volume_cdp_volumes")
    volume_cdp._CAPTURING.clear()
    yield
    volume_cdp._CAPTURING.clear()


def _volume(vid_name="测试卷", source="/nonexistent.img"):
    return int(db.execute(
        "INSERT INTO volume_cdp_volumes(name,source,interval_sec,keep_points,"
        "store_root,status,created_at) VALUES(?,?,?,?,?,?,?)",
        (vid_name, source, 60, 10, os.path.join(os.environ["BACKUP_ROOT"], "cdp"),
         "stopped", db.now_iso())) or 0)


def _wait_done(vid, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if not volume_cdp.is_capturing(vid):
            return True
        time.sleep(0.2)
    return False


def test_capture_async_returns_immediately_and_logs_failure():
    vid = _volume(source="/definitely/not/here.img")
    t0 = time.time()
    res = volume_cdp.capture_async(vid)
    assert res["accepted"] is True
    assert time.time() - t0 < 2.0                 # 立即返回，不等整卷读完
    assert volume_cdp.is_capturing(vid) or True   # 可能已结束（源不存在，失败很快）
    assert _wait_done(vid)
    vol = volume_cdp.get_volume(vid)
    assert vol["last_error"], "失败原因必须留在卷记录上（现场：没详细日志）"
    assert "捕获失败" in (vol["last_message"] or "")
    log = db.query_one("SELECT * FROM system_logs WHERE source='volume_cdp' "
                       "ORDER BY id DESC LIMIT 1")
    assert log and "捕获失败" in (log.get("message") or "")


def test_capture_async_rejects_when_busy():
    vid = _volume()
    with volume_cdp._LOCK:
        volume_cdp._CAPTURING[int(vid)] = int(time.time())
    res = volume_cdp.capture_async(vid)
    assert res["accepted"] is False
    assert "捕获中" in res["message"]


def test_capture_success_clears_last_error(tmp_path):
    img = tmp_path / "vol.img"
    img.write_bytes(os.urandom(256 * 1024))
    vid = _volume(source=str(img))
    db.execute("UPDATE volume_cdp_volumes SET last_error='旧错误' WHERE id=?", (vid,))
    res = volume_cdp.capture_async(vid)
    assert res["accepted"] is True
    assert _wait_done(vid, timeout=60)
    vol = volume_cdp.get_volume(vid)
    assert not vol["last_error"]
    pts = volume_cdp.list_points(vid, limit=10)
    assert len(pts) == 1 and pts[0]["size_bytes"] == 256 * 1024
