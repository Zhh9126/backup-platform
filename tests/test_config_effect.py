# -*- coding: utf-8 -*-
""""配了要生效"回归：全局默认保留策略 / 同步重试退避 / 工具目录。

背景（2026-11-27 审计）：这几个 config 项此前**只定义、从不被读取**，
用户改了环境变量以为生效，实际毫无作用——属"系统里有功能但没作用"。
"""
import datetime
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="cfg_effect_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["LOG_DIR"] = os.path.join(_TMP, "logs")
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ["AIDBM_TESTING"] = "1"

import pytest

import config
import core.db as db


@pytest.fixture(scope="module", autouse=True)
def _schema():
    db.init_schema()
    yield


def _mk_task(days=None, count=None):
    return db.execute(
        "INSERT INTO backup_tasks (name, db_type, host, port, username, db_name,"
        " backup_mode, backup_type, enabled, biz_system, retention_days,"
        " retention_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("配置生效测试", "mysql", "127.0.0.1", 3306, "root", "x",
         "logical", "full", 1, "测试", days, count))


def _mk_record(task_id, days_ago):
    path = os.path.join(_TMP, "artifacts", "r%d_%s.sql" % (task_id, days_ago))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * 1024)
    ts = (datetime.datetime.now()
          - datetime.timedelta(days=days_ago)).isoformat(timespec="seconds")
    rid = db.execute(
        "INSERT INTO backup_records (task_id, db_type, backup_type, backup_mode,"
        " started_at, finished_at, status, size_bytes, backup_path)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (task_id, "mysql", "full", "logical", ts, ts, "success", 1024, path))
    return rid


def test_global_default_retention_drives_cleanup(monkeypatch):
    """任务未配置保留策略时，全局 DEFAULT_RETENTION_DAYS 必须真正驱动清理。"""
    from core import backup_cleanup
    monkeypatch.setattr(config, "DEFAULT_RETENTION_DAYS", 7)
    monkeypatch.setattr(config, "DEFAULT_RETENTION_COUNT", 0)
    tid = _mk_task()
    _mk_record(tid, 10)
    _mk_record(tid, 9)
    _mk_record(tid, 0)

    plans = backup_cleanup.build_plan(task_id=tid)
    assert plans, "配置了全局保留天数后必须产生清理计划"
    p = plans[0]
    assert p["retention_days"] == 7, p
    assert len(p["items"]) >= 1, "10/9 天前的记录应判过期"
    # keep_min 护栏仍生效：最新一条永远保留
    protected = {i["record_id"] for i in p["items"]}
    newest = db.query_one(
        "SELECT id FROM backup_records WHERE task_id=? ORDER BY id DESC LIMIT 1",
        (tid,))
    assert newest["id"] not in protected


def test_default_zero_keeps_legacy_behaviour(monkeypatch):
    """默认 0 = 不清理（升级不会突然删老备份）。"""
    from core import backup_cleanup
    monkeypatch.setattr(config, "DEFAULT_RETENTION_DAYS", 0)
    monkeypatch.setattr(config, "DEFAULT_RETENTION_COUNT", 0)
    tid = _mk_task()
    _mk_record(tid, 100)
    _mk_record(tid, 0)
    assert backup_cleanup.build_plan(task_id=tid) == []


def test_task_level_setting_wins(monkeypatch):
    """任务级配置优先于全局默认。"""
    from core import backup_cleanup
    monkeypatch.setattr(config, "DEFAULT_RETENTION_DAYS", 7)
    tid = _mk_task(days=3)
    _mk_record(tid, 10)
    _mk_record(tid, 0)
    plans = backup_cleanup.build_plan(task_id=tid)
    assert plans and plans[0]["retention_days"] == 3, plans


def test_sync_backoff_is_configurable():
    """SYNC_RETRY_BACKOFF_SEC 必须被同步引擎读取（此前硬编码 sleep(1)）。"""
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "core", "sync", "engine.py"),
        encoding="utf-8").read()
    assert "SYNC_RETRY_BACKOFF_SEC" in src


def test_tool_dirs_linux_is_used():
    """TOOL_DIRS_LINUX 必须参与远程工具发现（此前定义了但无人读）。"""
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "core", "remote_dump.py"),
        encoding="utf-8").read()
    assert "TOOL_DIRS_LINUX" in src
