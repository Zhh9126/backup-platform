# -*- coding: utf-8 -*-
"""克隆执行分步日志（现场：克隆失败只有一句话，无法分析）。

用户口径（2026-12-01）：「克隆服务拉取失败，而且没有日志，不能详细的分析问题」。
修复后：拉起过程的上下文（记录/产物/目标/引擎返回）逐步记录，失败时连同
失败原因一起写进 clone_requests.note 与 system_logs.detail。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="clone_step_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

from core import clone_service as CS  # noqa: E402


def test_record_and_drain_roundtrip():
    CS.record_step(9001, "开始克隆：备份记录 #1")
    CS.record_step(9001, "产物：/data/x.tar.gz")
    steps = CS.drain_steps(9001)
    assert len(steps) == 2
    assert "开始克隆" in steps[0] and "产物" in steps[1]
    # 取一次就清空，避免同一请求的旧步骤混进下一次失败汇总
    assert CS.drain_steps(9001) == []


def test_steps_are_capped():
    for i in range(80):
        CS.record_step(9002, "step-%d" % i)
    steps = CS.drain_steps(9002)
    assert len(steps) == 60
    assert steps[-1].endswith("step-79")


def test_invalid_request_id_is_ignored():
    assert CS.record_step(None, "x") == ""
    assert CS.drain_steps("bad") == []


def test_failure_handlers_persist_reason_and_steps():
    """静态契约：两条拉起失败分支都必须把 drain_steps 的结果落库并写系统日志。"""
    source = open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "core", "clone_service.py"), encoding="utf-8").read()
    assert source.count("drain_steps(request_id)") >= 2
    assert source.count('db.add_log("ERROR", "clone"') >= 2
    assert "执行步骤:" in source
