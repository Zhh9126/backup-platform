# -*- coding: utf-8 -*-
"""克隆三处现场问题回归（2026-12-04）。

1. Oracle 整库备份改名克隆报「REMAP_SCHEMA 需要源 schema」（等 1 分多钟才失败）；
2. 目标主机要手打 IP、还要再填一遍密码（平台已纳管，应自动带出）；
3. 点「立即克隆」很久才响应（提交时把预检又跑了一遍）。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import api.clone as clone_api
from core import clone_preflight as cpf


# ---------------------------------------------------------------- 1. Oracle schema
def _task_stub(monkeypatch, task):
    import core.models as models
    monkeypatch.setattr(models, "get_task",
                        lambda tid, include_secret=False: task)


def test_schema_from_task_extra(monkeypatch):
    _task_stub(monkeypatch, {"id": 6, "username": "system",
                             "extra_options": '{"schemas": "scott,hr"}'})
    assert cpf.oracle_source_schemas({"task_id": 6}) == ["SCOTT", "HR"]


def test_schema_from_tables_prefix(monkeypatch):
    _task_stub(monkeypatch, {"id": 6, "username": "system",
                             "extra_options": '{"tables": "scott.emp,scott.dept"}'})
    assert cpf.oracle_source_schemas({"task_id": 6}) == ["SCOTT"]


def test_schema_from_backup_log(monkeypatch):
    _task_stub(monkeypatch, {"id": 6, "username": "system", "extra_options": "{}"})
    rec = {"task_id": 6, "detail_log": "expdp ... SCHEMAS=SCOTT,HR ..."}
    assert cpf.oracle_source_schemas(rec) == ["SCOTT", "HR"]


def test_schema_falls_back_to_business_user(monkeypatch):
    """整库备份（无 schemas/tables/日志）：业务用户即 schema，自动推断。"""
    _task_stub(monkeypatch, {"id": 6, "username": "appuser", "extra_options": "{}"})
    assert cpf.oracle_source_schemas({"task_id": 6}) == ["APPUSER"]


def test_system_user_is_not_guessed(monkeypatch):
    """SYS/SYSTEM 备份整库时不能瞎猜（否则 REMAP_SCHEMA=SYSTEM:xxx 必错）。"""
    _task_stub(monkeypatch, {"id": 6, "username": "SYSTEM", "extra_options": "{}"})
    assert cpf.oracle_source_schemas({"task_id": 6}) == []


def test_preflight_blocks_oracle_without_schema(monkeypatch, tmp_path):
    """推不出源 schema 时，预检阶段就要拦下并给出可执行提示。"""
    rec_file = tmp_path / "a.bkp"
    rec_file.write_bytes(b"x" * 64)
    rec = {"id": 267, "task_id": 6, "db_type": "oracle", "status": "success",
           "backup_path": str(rec_file), "checksum": ""}
    _task_stub(monkeypatch, {"id": 6, "username": "SYSTEM", "extra_options": "{}"})
    out = cpf.preflight(rec, target_host="127.0.0.1", clone_mode="logical")
    assert out["ok"] is False
    item = [c for c in out["checks"] if c["item"] == "oracle_source_schema"]
    assert item and item[0]["level"] == "fail"
    assert "schemas" in item[0]["message"]


# ---------------------------------------------------------------- 2/3. 主机与预检票据
def test_preflight_token_roundtrip():
    tok = clone_api._preflight_token(266, "192.168.163.18", "logical", None,
                                     int(time.time() // 300))
    data = {"preflight_token": tok, "target_host": "192.168.163.18",
            "clone_mode": "logical"}
    assert clone_api._token_fresh(data, 266) is True


def test_preflight_token_rejects_other_host():
    tok = clone_api._preflight_token(266, "192.168.163.18", "logical", None,
                                     int(time.time() // 300))
    data = {"preflight_token": tok, "target_host": "10.0.0.9", "clone_mode": "logical"}
    assert clone_api._token_fresh(data, 266) is False


def test_preflight_token_absent():
    assert clone_api._token_fresh({}, 266) is False
    assert clone_api._token_fresh({"preflight_token": "deadbeef"}, None) is False


def test_clone_service_accepts_host_id_and_skip():
    """服务层签名支持纳管主机 id 与跳过复检（前端据此免填密码、免二次预检）。"""
    import inspect
    from core.clone_service import CloneService
    params = inspect.signature(CloneService.request_clone).parameters
    assert "target_host_id" in params
    assert "skip_preflight" in params


def test_frontend_auto_host_and_token():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(root, "static/js/app.js"), encoding="utf-8").read()
    assert "target_host_id" in js, "提交时未带纳管主机 id"
    assert "preflight_token" in js, "提交时未带预检票据"
    assert "syncCloneHostCred" in js, "未实现密码框随纳管主机自动禁用"
    assert "使用纳管主机" in js
