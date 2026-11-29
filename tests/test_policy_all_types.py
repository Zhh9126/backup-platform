# -*- coding: utf-8 -*-
"""保护策略覆盖「平台全部备份类型」（2026-11-28）。

用户反馈：策略绑定只看到数据库任务，文件/对象存储等其它备份也要支持。
事实：`/api/tasks` 本来就返回全部类型；真正的缺陷是**策略下发会把
backup_mode=logical/physical 写到没有该语义的任务上**（文件/对象存储/容器/
虚拟机/OS），污染引擎行为。本测试锁住：
1. 调度与保留对六种类型全部生效；
2. backup_mode 只下发给有该能力的库型（且 models 与 sync 共用同一判断）；
3. 绑定弹窗具备类型筛选与分组（不再是裸 db_type）。
"""
import ast
import json
import os
import shutil
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="policy_all_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import models, policy_schedule  # noqa: E402

_TASKS = [("mysql", "logical"), ("file", "logical"),
          ("object_storage", "logical"), ("docker", "docker"),
          ("vm", "vm"), ("os", "os")]


def _setup():
    tids = {}
    for dt, mode in _TASKS:
        tids[dt] = models.create_task({
            "name": "UT-" + dt, "db_type": dt, "host": "127.0.0.1",
            "backup_mode": mode, "backup_type": "full", "enabled": 1,
            "schedule_type": "cron", "cron_expr": "0 3 * * *",
            "retention_days": 0, "extra_options": json.dumps({}),
        })
    pid = models.create_protection_policy({
        "name": "UT-全类型", "level": "core", "rpo_target_min": 30,
        "rto_target_min": 60,
        "backup_strategy": json.dumps({
            "enabled": True, "type": "interval", "interval_minutes": 30,
            "full_mode": "full_only", "backup_mode": "physical"}),
        "retention": json.dumps({"days": 7}),
    })
    models.bind_policy_to_tasks(pid, list(tids.values()))
    return pid, tids


def test_schedule_applies_to_all_types():
    pid, tids = _setup()
    res = policy_schedule.sync_bound_tasks(pid)
    assert res["updated"] == len(_TASKS)
    for dt, _m in _TASKS:
        t = models.get_task(tids[dt])
        assert int(t["interval_minutes"]) == 30, dt
        assert str(t["schedule_type"]) == "interval", dt
        assert int(t["retention_days"]) == 7, dt


def test_backup_mode_not_applied_to_non_db_types():
    pid, tids = _setup()
    res = policy_schedule.sync_bound_tasks(pid)
    for dt, mode in _TASKS:
        got = str(models.get_task(tids[dt]).get("backup_mode") or "")
        if dt in ("file", "object_storage", "docker", "vm", "os"):
            assert got == mode, "%s 被污染成 %s" % (dt, got)
        else:
            assert got == "physical"
    skipped = {x["db_type"] for x in res["mode_skipped"]}
    assert {"file", "object_storage", "docker", "vm", "os"} <= skipped


def test_models_and_sync_share_the_same_filter():
    """两处必须共用 filter_fields_for_task（否则一边剔除一边补回来）。"""
    src_models = open(os.path.join(_ROOT, "core/models.py"),
                      encoding="utf-8").read()
    assert "filter_fields_for_task" in src_models
    src_ps = open(os.path.join(_ROOT, "core/policy_schedule.py"),
                  encoding="utf-8").read()
    assert src_ps.count("filter_fields_for_task") >= 2


def test_bind_modal_has_type_filter_and_groups():
    js = open(os.path.join(_ROOT, "static/js/app.js"), encoding="utf-8").read()
    assert "bindTypeFilter" in js and "BIND_CATEGORIES" in js
    assert "renderBindList" in js
    # 勾选状态必须用集合维护（筛选后 DOM 里只剩部分行，不能靠 DOM 读）
    assert "bindChecked" in js
    html = open(os.path.join(_ROOT, "templates/protection.html"),
                encoding="utf-8").read()
    assert 'id="bindTypeFilter"' in html
    assert "全部备份类型" in html


def teardown_module(module):
    shutil.rmtree(_TMP, ignore_errors=True)
