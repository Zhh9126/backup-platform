# -*- coding: utf-8 -*-
"""恢复校验「自动恢复测试」回归（2026-12-04 现场诉求）。

诉求：恢复校验不能只查产物/等人工建好副本，要能**自动跑一次恢复测试**：
无就绪副本时自动拉起演练副本 → 实启校验 → 自动清理，并把结论写进报告。

锁定行为：
1. 策略开启且无就绪副本 → 自动创建/等待/校验/销毁，报告升级为 success(runtime)；
2. 策略关闭 → 保持 partial（不再自动拉起，尊重用户意图）；
3. 演练副本起不来 / 校验失败 → 报告 failed 且**副本仍被清理**（不留垃圾、不假成功）；
4. 有现成就绪副本时走原路径（不重复拉起演练副本）。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import core.restore_verify as rv


class _Result:
    success = True
    simulated = False
    message = "备份产物检查通过"


class _Engine:
    def verify_record(self, record, **kw):
        return _Result()


class _Lease:
    def __enter__(self):
        return lambda: None

    def __exit__(self, *a):
        return False


@pytest.fixture
def env(monkeypatch):
    """把外部依赖全部替换成可控假件，聚焦编排逻辑。"""
    state = {"created": [], "destroyed": [], "report": {}, "policy": {}, "status_seq": []}

    monkeypatch.setattr(rv, "check_artifact", lambda rec: {"artifact_ok": True})
    monkeypatch.setattr(rv, "get_engine", lambda *a, **k: _Engine())
    monkeypatch.setattr(rv, "models", _Models(state))
    monkeypatch.setattr(rv, "db", type("D", (), {
        "now_iso": staticmethod(lambda: "2026-12-04T10:00:00+08:00"),
        "query_one": staticmethod(lambda *a, **k: {"id": 7, "status": "success"}),
    }))
    monkeypatch.setattr(rv.time, "sleep", lambda *_a: None)

    class _OpLease:
        def __call__(self, *a, **k):
            return _Lease()

    monkeypatch.setattr("core.operation_lease.operation_lease", _OpLease())
    return state


class _Models:
    """只实现 run_restore_verify_policy 用到的几个 models 函数。"""

    def __init__(self, state):
        self.s = state

    def get_restore_verify_policy(self, pid):
        return {"id": pid, "task_id": 3, "recovery_pool": "",
                "auto_restore_test": self.s["policy"].get("auto_restore_test", 1),
                "auto_test_timeout_min": 1,
                "clone_retention_min": 30}

    def get_task(self, tid, include_secret=False):
        return {"id": tid, "db_type": "mysql", "db_name": "prod", "name": "订单库"}

    def create_restore_test_report(self, data):
        self.s["report"] = dict(data)
        return 11

    def update_restore_test_report(self, rid, data):
        self.s["report"].update(data)

    def set_restore_verify_status(self, *a, **k):
        return None

    def get_clone_request(self, rid, include_secret=False):
        seq = self.s["status_seq"]
        st = seq.pop(0) if seq else "ready"
        return {"id": rid, "status": st, "message": "创建中" if st != "ready" else "就绪"}


@pytest.fixture
def clone(monkeypatch, env):
    class _CS:
        def request_clone(self, **kw):
            env["created"].append(kw)
            return {"id": 42, "status": "pending"}

        def destroy_clone(self, rid):
            env["destroyed"].append(rid)
            return {"ok": True}

    import core.clone_service as cs_mod
    monkeypatch.setattr(cs_mod, "clone_service", _CS())
    return env


def _patch_prove(monkeypatch, fn):
    monkeypatch.setattr(rv, "prove_clone", fn)


def test_auto_restore_test_runs_and_passes(monkeypatch, clone):
    """无就绪副本 + 策略开启 → 自动拉起演练副本、校验通过、销毁、报告 runtime 通过。"""
    def _no_ready(record, task, clone_request_id=None):
        if clone_request_id is None:
            raise ValueError("没有该备份的就绪隔离副本")
        return {"runtime_verified": True, "tables": 23, "probe_ms": 88, "database": "clone_1"}

    _patch_prove(monkeypatch, _no_ready)
    clone["status_seq"] = ["pending", "creating", "ready"]

    res = rv.run_restore_verify_policy(1)

    assert res["status"] == "success" and res["verification_level"] == "runtime"
    assert len(clone["created"]) == 1
    kw = clone["created"][0]
    assert kw["source_record_id"] == 7 and kw["purpose"] == "test" and kw["clone_mode"] == "logical"
    assert clone["destroyed"] == [42], "演练副本必须销毁"
    ev = json.loads(clone["report"]["evidence_json"])["auto_restore_test"]
    assert ev["verified"] is True and ev["cleaned"] is True and ev["request_id"] == 42
    assert clone["report"]["cleaned"] == 1
    assert "自动恢复测试通过" in clone["report"]["message"]


def test_auto_restore_test_disabled_stays_partial(monkeypatch, clone):
    """策略关闭时不自动拉起，保持 partial（不擅自创建克隆库）。"""
    clone["policy"]["auto_restore_test"] = 0

    def _no_ready(record, task, clone_request_id=None):
        raise ValueError("没有该备份的就绪隔离副本")

    _patch_prove(monkeypatch, _no_ready)

    res = rv.run_restore_verify_policy(1)

    assert res["status"] == "partial" and res["verification_level"] == "artifact"
    assert clone["created"] == [], "策略关闭时不得自动创建演练副本"


def test_auto_restore_test_clone_failed_cleans_and_reports(monkeypatch, clone):
    """演练副本起不来 → 报告 failed、副本被销毁、给出根因（绝不假成功）。"""
    def _no_ready(record, task, clone_request_id=None):
        raise ValueError("没有该备份的就绪隔离副本")

    _patch_prove(monkeypatch, _no_ready)
    clone["status_seq"] = ["pending", "failed"]

    res = rv.run_restore_verify_policy(1)

    assert res["status"] == "failed"
    assert "自动恢复测试未通过" in res["message"]
    assert clone["destroyed"] == [42]
    ev = json.loads(clone["report"]["evidence_json"])["auto_restore_test"]
    assert ev["verified"] is False and ev["created"] is True and ev["cleaned"] is True


def test_ready_clone_skips_auto_drill(monkeypatch, clone):
    """已有就绪副本时走原路径，不重复拉起演练副本。"""
    _patch_prove(monkeypatch, lambda record, task, clone_request_id=None: {
        "runtime_verified": True, "tables": 23})

    res = rv.run_restore_verify_policy(1)

    assert res["status"] == "success"
    assert clone["created"] == [], "已有就绪副本不应再创建演练副本"


def test_policy_fields_normalized():
    """策略字段归一：默认开启自动恢复测试，等待上限默认 30 分钟。"""
    from core.models import _RESTORE_VERIFY_POLICY_FIELDS
    assert "auto_restore_test" in _RESTORE_VERIFY_POLICY_FIELDS
    assert "auto_test_timeout_min" in _RESTORE_VERIFY_POLICY_FIELDS
