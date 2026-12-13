# -*- coding: utf-8 -*-
"""大屏/关注列表：已恢复的失败作业不得继续挂在「需要关注」里。

用户口径（2026-12-01）：「大屏的备份失败作业如果在下次执行成功了，告警就不应该
在这里展示了」。原实现遍历最近 500 条记录，只要历史上有一条 failed 就一直展示，
导致早已恢复的任务常年挂着红色告警。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="attention_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

from api import system as S  # noqa: E402


def _task(tid=1):
    return {"id": tid, "name": "任务%d" % tid, "enabled": 1, "db_type": "mysql",
            "schedule_type": "cron", "rpo_target_min": 1440,
            "host": "10.0.0.%d" % tid, "biz_system": "业务%d" % tid}


def _rec(task_id, status, started_at, rid=1):
    return {"id": rid, "task_id": task_id, "status": status,
            "started_at": started_at, "finished_at": started_at,
            "size_bytes": 0, "db_type": "mysql"}


def _failed_kinds(out):
    return [a for a in out["attention"] if a.get("kind") == "failed"]


def test_recovered_failure_is_not_reported():
    """失败之后又跑成功 → 不再出现在关注列表。"""
    records = [_rec(1, "success", "2026-12-01T10:00:00+08:00", 2),
               _rec(1, "failed", "2026-12-01T02:00:00+08:00", 1)]
    out = S._insights([_task(1)], records, 0)
    assert _failed_kinds(out) == []


def test_latest_failure_still_reported():
    """最近一次仍然失败 → 必须继续告警（不能一刀切隐藏）。"""
    records = [_rec(1, "failed", "2026-12-01T10:00:00+08:00", 2),
               _rec(1, "success", "2026-12-01T02:00:00+08:00", 1)]
    out = S._insights([_task(1)], records, 0)
    items = _failed_kinds(out)
    assert len(items) == 1
    assert items[0]["task_id"] == 1
    assert "最近一次备份失败" in items[0]["detail"]


def test_records_order_does_not_matter():
    """记录顺序颠倒（升序输入）也不能误判。"""
    records = [_rec(1, "failed", "2026-12-01T02:00:00+08:00", 1),
               _rec(1, "success", "2026-12-01T10:00:00+08:00", 2)]
    out = S._insights([_task(1)], records, 0)
    assert _failed_kinds(out) == []


def test_multi_task_isolation():
    """甲任务恢复、乙任务仍失败 → 只报乙。"""
    records = [
        _rec(2, "failed", "2026-12-01T11:00:00+08:00", 4),
        _rec(1, "success", "2026-12-01T10:00:00+08:00", 3),
        _rec(1, "failed", "2026-12-01T02:00:00+08:00", 1),
        _rec(2, "success", "2026-12-01T01:00:00+08:00", 2),
    ]
    out = S._insights([_task(1), _task(2)], records, 0)
    items = _failed_kinds(out)
    assert [i["task_id"] for i in items] == [2]
