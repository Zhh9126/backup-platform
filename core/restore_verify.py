# -*- coding: utf-8 -*-
"""恢复验证：文件/工具检查为部分通过，隔离恢复副本查询成功才为通过。"""
import inspect
import json
import logging
import time

import config
from core import db, models
from core.engines import get_engine
from core.recovery_evidence import check_artifact, prove_clone

logger = logging.getLogger(__name__)


def _latest_success_record(task_id):
    return db.query_one(
        "SELECT * FROM backup_records WHERE task_id=? AND status='success' ORDER BY id DESC LIMIT 1",
        (task_id,))


_TERMINAL_CLONE_STATUS = ("ready", "failed", "error", "rejected", "expired", "cancelled")


def _auto_restore_test(record, task, policy, ensure_owned=None):
    """自动恢复测试：没有就绪副本时，自动拉起一个演练副本 → 校验 → 清理。

    为什么需要这一步：现场"恢复校验"只做了产物检查，报告是"部分通过"——
    因为平台要求已存在就绪隔离副本才做实启验证，而副本要人工去克隆页申请。
    本函数把这段自动化：申请 → 等待就绪 → 实启查询 → 销毁演练副本，
    每一步都写进 evidence，失败时给出根因（绝不假成功）。

    返回 (evidence, ok, reason)。
    """
    from core.clone_service import clone_service as _cs

    timeout_min = int(policy.get("auto_test_timeout_min") or 30)
    deadline = time.monotonic() + timeout_min * 60
    ev = {"enabled": True, "created": False, "request_id": None, "waited_sec": 0.0,
          "verified": False, "cleaned": False, "status": "", "reason": ""}

    try:
        req = _cs.request_clone(
            source_record_id=int(record["id"]),
            target_env="verify",
            requested_by="restore-verify",
            note="[auto-restore-test] 恢复校验自动演练副本（校验完成后自动删除）",
            purpose="test",
            clone_mode="logical",
        )
    except Exception as exc:                            # noqa: BLE001
        ev["reason"] = "自动演练副本创建失败: %s" % str(exc)[:300]
        return ev, False, ev["reason"]

    rid = req.get("id") or req.get("request_id") or (req.get("request") or {}).get("id")
    ev["created"] = bool(rid)
    ev["request_id"] = rid
    if not rid:
        ev["reason"] = "自动演练副本创建失败（无返回 ID）: %s" % str(req)[:200]
        return ev, False, ev["reason"]

    row = {}
    t0 = time.monotonic()
    status = ""
    try:
        while time.monotonic() < deadline:
            row = models.get_clone_request(int(rid)) or {}
            status = (row.get("status") or "").lower()
            ev["status"] = status
            if status in _TERMINAL_CLONE_STATUS:
                break
            if ensure_owned is not None:
                ensure_owned()          # 长任务持续续租，避免被判死锁
            time.sleep(5)
        ev["waited_sec"] = round(time.monotonic() - t0, 1)

        if status != "ready":
            ev["reason"] = ("自动演练副本未就绪（等待 %ss，状态=%s）%s" % (
                ev["waited_sec"], status or "unknown",
                ("：" + str(row.get("message"))[:200]) if row.get("message") else ""))
            return ev, False, ev["reason"]

        # 真实启动校验：连克隆库探活 + 统计表数量
        runtime = prove_clone(record, task, int(rid))
        ev["verified"] = bool(runtime.get("runtime_verified"))
        if not ev["verified"]:
            ev["reason"] = "自动演练副本实启校验未通过: %s" % str(runtime.get("reason"))[:300]
            return ev, False, ev["reason"]
        # 实启证据全量留档（不同引擎字段名不同，别只挑固定几个键）
        ev["probe"] = {k: v for k, v in runtime.items() if k != "reason"}
        return ev, True, ""
    except Exception as exc:                            # noqa: BLE001
        ev["reason"] = "自动恢复测试异常: %s" % str(exc)[:300]
        return ev, False, ev["reason"]
    finally:
        # 演练副本一律销毁（成功留证据、失败也不留垃圾）
        try:
            _cs.destroy_clone(int(rid))
            ev["cleaned"] = True
        except Exception as exc:                        # noqa: BLE001
            logger.warning("自动演练副本清理失败 request=%s: %s", rid, exc)


def run_restore_verify_policy(policy_id, clone_request_id=None):
    policy = models.get_restore_verify_policy(policy_id)
    if not policy:
        raise ValueError(f"恢复校验策略不存在: {policy_id}")
    task = models.get_task(policy["task_id"], include_secret=True)
    if not task:
        raise ValueError(f"策略关联的任务不存在: {policy['task_id']}")
    # A lease covers a policy regardless of whether the caller is cron or HTTP.
    from core.operation_lease import operation_lease
    with operation_lease("restore-verify:%s" % policy_id) as ensure_owned:
        record = _latest_success_record(policy["task_id"])
        report_id = models.create_restore_test_report({
            "policy_id": policy_id, "task_id": policy["task_id"],
            "record_id": record["id"] if record else None, "db_type": task.get("db_type"),
            "status": "running", "message": "开始恢复校验", "cleaned": 0,
            "verification_level": "unknown", "evidence_json": "{}",
        })
        started = time.monotonic()
        evidence, status, level = {}, "failed", "failed"
        try:
            if not record:
                raise ValueError("没有可用的真实成功备份记录")
            evidence = check_artifact(record)
            engine = get_engine(task.get("db_type"), task, config.BACKUP_ROOT, logger)
            options = {"recovery_pool": policy.get("recovery_pool") or ""}
            parameters = inspect.signature(engine.verify_record).parameters
            result = (engine.verify_record(dict(record), options=options)
                      if "options" in parameters else engine.verify_record(dict(record)))
            if not result.success or result.simulated:
                raise ValueError(result.message or "备份产物校验失败")
            status, level = "partial", "artifact"
            evidence["engine_check_passed"] = True
            try:
                runtime = prove_clone(record, task, clone_request_id)
            except Exception as exc:
                if clone_request_id is not None:
                    raise
                runtime = {"runtime_verified": False, "reason": str(exc)[:300]}
            # 没有现成就绪副本：按策略自动跑一次「恢复测试」——自己拉起演练副本、
            # 实启校验、再销毁，让定时校验也能拿到实启级结论。
            # 注意：prove_clone 对"没有副本"是**返回原因**（非抛异常），异常路径也要覆盖。
            _no_ready = "没有该备份的就绪隔离副本" in str(runtime.get("reason") or "")
            if (clone_request_id is None and not runtime.get("runtime_verified") and _no_ready
                    and int(policy.get("auto_restore_test") or 0) == 1):
                ev, auto_ok, reason = _auto_restore_test(record, task, policy, ensure_owned)
                evidence["auto_restore_test"] = ev
                if not auto_ok:
                    raise ValueError("自动恢复测试未通过：%s" % reason)
                # 键名不能叫 auto_restore_test：那是 evidence 里的明细字典，
                # 同名会把明细覆盖成布尔值（曾导致报告渲染 AttributeError）。
                runtime = {"runtime_verified": True,
                           "auto_restore_test_passed": True,
                           "reason": "自动演练副本实启校验通过（已自动清理）"}
            evidence.update(runtime)
            ensure_owned()
            if evidence.get("runtime_verified"):
                status, level = "success", "runtime"
                _auto = evidence.get("auto_restore_test") or {}
                if _auto.get("verified"):
                    message = ("自动恢复测试通过：已用最新备份拉起演练副本并实启查询成功"
                               "（等待 %ss%s）" % (
                                   _auto.get("waited_sec"),
                                   "，已自动清理" if _auto.get("cleaned") else ""))
                else:
                    message = "隔离恢复副本查询通过"
            else:
                message = "部分通过：%s；%s" % (result.message or "备份产物检查通过",
                                              runtime.get("reason") or "尚未完成隔离恢复查询验证")
        except Exception as exc:
            status, level = "failed", "failed"
            message = "恢复校验失败: %s" % exc
            logger.warning("恢复校验 policy=%s: %s", policy_id, message)
        duration = round(time.monotonic() - started, 3)
        models.update_restore_test_report(report_id, {
            "status": status, "duration_sec": duration, "message": message,
            "verification_level": level, "evidence_json": json.dumps(evidence, ensure_ascii=False),
            "cleaned": 1 if (evidence.get("auto_restore_test") or {}).get("cleaned") else 0,
            "finished_at": db.now_iso(),
        })
        models.set_restore_verify_status(policy_id, db.now_iso(), status, report_id)
        return {"report_id": report_id, "success": status == "success", "status": status,
                "verification_level": level, "evidence": evidence, "message": message,
                "duration_sec": duration}
