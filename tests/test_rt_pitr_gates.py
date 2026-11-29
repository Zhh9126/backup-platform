# -*- coding: utf-8 -*-
"""CDC（PITR）恢复入口的安全闸回归。

两条闸门：
  1. 未指定 target = 原位覆盖 → 必须显式 confirm_same_db，否则拒绝；
  2. 恢复前自动预检（backup_precheck）fail → 拦截，且不进入恢复执行。
纯单测：build_plan / _record / 预检全部 monkeypatch，不碰真实库与产物。
"""
import core.rt_backup.pitr as pitr_mod
from core.rt_backup.types import KIND_DB_LOG, RP_DB_FULL, RecoveryPoint, RestorePlan


def _plan(record_id: int = 77) -> RestorePlan:
    base = RecoveryPoint(task_id=1, rp_kind=RP_DB_FULL, object_key="/tmp/full.sql.gz",
                         record_id=record_id)
    return RestorePlan(task_id=1, kind=KIND_DB_LOG, engine="mysql",
                       target_ts="2026-11-28T10:00:00+08:00", base_point=base,
                       chain=[base], complete=True)


def _prep(monkeypatch, plan, executed, precheck=None):
    called = {"precheck": 0, "execute": 0}

    def _fake_plan(self, task_id, target_ts="", strict=True):
        return plan

    def _fake_record(*a, **kw):
        return 1

    def _fake_precheck(self, plan, target):
        called["precheck"] += 1
        return precheck

    def _fake_db(self, task, plan, target):
        called["execute"] += 1
        return {"ok": True, "message": "executed", "simulated": False}

    monkeypatch.setattr(pitr_mod.PITRRestore, "build_plan", _fake_plan)
    monkeypatch.setattr(pitr_mod.PITRRestore, "_record", _fake_record)
    monkeypatch.setattr(pitr_mod.PITRRestore, "_precheck", _fake_precheck)
    monkeypatch.setattr(pitr_mod.PITRRestore, "_restore_db", _fake_db)
    monkeypatch.setattr(pitr_mod.models, "get_task",
                        lambda tid, include_secret=False: {"id": tid, "db_type": "mysql"})
    monkeypatch.setattr(pitr_mod.config, "DEMO_MODE", "off", raising=False)
    return called


def test_inplace_restore_requires_confirm(monkeypatch):
    called = _prep(monkeypatch, _plan(), None)
    res = pitr_mod.PITRRestore().restore(1, "2026-11-28T10:00:00+08:00", target={})
    assert res["ok"] is False
    assert res.get("need_confirm") is True
    assert "原位覆盖" in res["message"]
    assert called["execute"] == 0          # 绝不能在未确认时执行
    assert called["precheck"] == 0


def test_inplace_restore_with_confirm_runs(monkeypatch):
    called = _prep(monkeypatch, _plan(), None)
    res = pitr_mod.PITRRestore().restore(1, "2026-11-28T10:00:00+08:00",
                                         target={}, confirm_same_db=True)
    assert res["ok"] is True
    assert called["execute"] == 1


def test_explicit_target_skips_confirm(monkeypatch):
    called = _prep(monkeypatch, _plan(), None)
    res = pitr_mod.PITRRestore().restore(1, "2026-11-28T10:00:00+08:00",
                                         target={"host": "10.0.0.5", "db": "r1"})
    assert res["ok"] is True
    assert called["execute"] == 1


def test_precheck_failure_blocks_restore(monkeypatch):
    bad = {"ok": False, "summary": "fail",
           "items": [{"item": "artifact", "level": "fail", "message": "产物不存在"}]}
    called = _prep(monkeypatch, _plan(), None, precheck=bad)
    res = pitr_mod.PITRRestore().restore(1, "2026-11-28T10:00:00+08:00",
                                         target={"host": "10.0.0.5", "db": "r1"})
    assert res["ok"] is False
    assert res.get("precheck", {}).get("items")
    assert "预检未通过" in res["message"]
    assert called["execute"] == 0


def test_precheck_pass_allows_restore(monkeypatch):
    good = {"ok": True, "items": [{"item": "artifact", "level": "pass", "message": "ok"}]}
    called = _prep(monkeypatch, _plan(), None, precheck=good)
    res = pitr_mod.PITRRestore().restore(1, "2026-11-28T10:00:00+08:00",
                                         target={"host": "10.0.0.5", "db": "r1"})
    assert res["ok"] is True
    assert called["precheck"] == 1 and called["execute"] == 1
