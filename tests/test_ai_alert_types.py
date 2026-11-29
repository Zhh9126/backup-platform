# -*- coding: utf-8 -*-
"""智能告警的「全类型」覆盖门禁（2026-11-28）。

背景：告警的建议动作只认数据库类错误关键词（拒绝/权限/磁盘/超时），容器、
虚拟机、对象存储、NAS、LAN-Free、网络设备失败时一律给「检查源库端口可达性」
——对非数据库负载毫无意义；同时 6 个指标里没有「巡检异常」，巡检发现的问题
进不了告警。

本用例覆盖：
  1. 非数据库错误关键词 → 对应通道的排查建议；
  2. 类型兜底建议（关键词无法归类时）；
  3. backup_fail 的按类型归因（type_breakdown）；
  4. 新增 inspection_fail 指标的评分/归因/空记录行为。
"""
import pytest

from core import ai_alert


# --------------------------------------------------------------------------- #
# 建议动作：非数据库关键词必须给出对应通道的排查方向
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("error_text,expect_kw", [
    ("docker: Error response from daemon: No such container: web", "docker"),
    ("error: kubectl not found / kubeconfig invalid", "kubectl"),
    ("ESXi snapshot failed: hypervisor busy", "虚拟化"),
    ("S3 AccessDenied for bucket backups", "对象存储"),
    ("DSM login failed: SYNO.API.Auth error 400", "DSM"),
    ("mt -f /dev/nst0: cannot open tape device", "磁带"),
    ("telnet 10.0.0.1: connection refused (switch)", "设备"),
])
def test_suggestion_covers_non_db_channels(error_text, expect_kw):
    advice = ai_alert.suggest_action(error_text)
    assert expect_kw in advice, "「%s」应给出包含「%s」的建议，实际: %s" % (
        error_text, expect_kw, advice)


def test_type_suggestion_per_type():
    assert "docker" in ai_alert.type_suggestion("docker")
    assert "kubectl" in ai_alert.type_suggestion("k8s")
    assert "虚拟化" in ai_alert.type_suggestion("vm")
    assert "对象存储" in ai_alert.type_suggestion("object_storage")
    assert "DSM" in ai_alert.type_suggestion("synology")
    assert "磁带" in ai_alert.type_suggestion("san")
    assert "SSH" in ai_alert.type_suggestion("netdev")
    # 未删除任务 vs 已删除任务（db_type 为空）
    assert "删除" in ai_alert.type_suggestion("unknown")


def test_type_display_never_leaks_raw_key():
    assert ai_alert._type_display("docker") == "Docker 容器"
    assert ai_alert._type_display("san") == "LAN-Free 磁带（SAN 直连）"
    assert "unknown" not in ai_alert._type_display(None)


# --------------------------------------------------------------------------- #
# backup_fail：按类型归因
# --------------------------------------------------------------------------- #
def _fake_record(rid, task_id, status, days_ago=0, dur=10, size=1000, msg=""):
    from datetime import datetime, timedelta, timezone
    ts = (datetime.now(timezone.utc).astimezone()
          - timedelta(days=days_ago)).isoformat()
    return {"id": rid, "task_id": task_id, "status": status,
            "started_at": ts, "duration_sec": dur, "size_bytes": size,
            "message": msg}


def test_backup_fail_breakdown_by_type(monkeypatch):
    p = ai_alert.AIPredictor()
    records = [
        _fake_record(4, 2, "failed", 0, msg="docker: No such container: web"),
        _fake_record(3, 2, "failed", 1, msg="docker: cannot connect"),
        _fake_record(2, 3, "success", 1),
        _fake_record(1, 1, "failed", 2, msg="Access denied for user"),
    ]
    monkeypatch.setattr(ai_alert.models, "list_records", lambda limit=200: records)
    monkeypatch.setattr(p, "_group_failures_by_task", lambda recs, cfg: (
        [
            {"task_id": 2, "task_name": "容器备份", "db_type": "docker",
             "db_type_display": "Docker 容器", "fail_7d": 2, "fail_30d": 2,
             "last_fail_at": "2026-11-28", "last_error": "docker: No such container",
             "task_risk_score": 80.0, "suggestion": ai_alert.type_suggestion("docker")},
            {"task_id": 1, "task_name": "MySQL 备份", "db_type": "mysql",
             "db_type_display": "MySQL", "fail_7d": 1, "fail_30d": 1,
             "last_fail_at": "2026-11-26", "last_error": "Access denied",
             "task_risk_score": 60.0, "suggestion": "检查备份账号权限"},
        ], {"task_ids": [2, 1], "record_ids": [4, 3, 1]}, []))
    res = p.analyze_backup_failure_risk()
    tb = res["details"].get("type_breakdown") or []
    assert tb, "必须给出按类型归因"
    assert tb[0]["db_type"] == "docker"
    assert tb[0]["db_type_display"] == "Docker 容器"
    assert tb[0]["fail_30d"] == 2
    assert any("失败类型分布" in b for b in res["basis"])


# --------------------------------------------------------------------------- #
# 新增指标：inspection_fail
# --------------------------------------------------------------------------- #
def test_inspection_metric_registered():
    assert "inspection_fail" in ai_alert.DEFAULT_AI_CONFIG
    p = ai_alert.AIPredictor()
    assert hasattr(p, "analyze_inspection_risk")


def test_inspection_empty_is_low(monkeypatch):
    p = ai_alert.AIPredictor()
    import copy
    monkeypatch.setattr(p, "get_config",
                        lambda: copy.deepcopy(ai_alert.DEFAULT_AI_CONFIG))
    monkeypatch.setattr(ai_alert.db, "query", lambda *a, **k: [])
    res = p.analyze_inspection_risk()
    assert res["empty"] is True
    assert res["risk_level"] == "low"
    assert "无巡检记录" in res["details"]["note"]


def test_inspection_fail_scored_and_attributed(monkeypatch):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).astimezone().isoformat()
    rows = [
        {"task_id": 1, "task_name": "容器备份", "db_type": "docker",
         "status": "fail", "detail": "[fail] 备份工具: 目标主机缺少 docker", "started_at": now},
        {"task_id": 2, "task_name": "磁带任务", "db_type": "san",
         "status": "fail", "detail": "[fail] 磁带设备: /dev/nst0 不可用", "started_at": now},
        {"task_id": 3, "task_name": "MySQL 备份", "db_type": "mysql",
         "status": "warn", "detail": "[warn] 调度: 未配置调度", "started_at": now},
        {"task_id": 4, "task_name": "文件备份", "db_type": "file",
         "status": "pass", "detail": "[ok] 源路径均存在", "started_at": now},
    ]
    p = ai_alert.AIPredictor()
    import copy
    monkeypatch.setattr(p, "get_config",
                        lambda: copy.deepcopy(ai_alert.DEFAULT_AI_CONFIG))
    monkeypatch.setattr(ai_alert.db, "query", lambda *a, **k: rows)
    res = p.analyze_inspection_risk()
    assert res["metric"] == "inspection_fail"
    assert res["risk_score"] >= 45
    assert res["details"]["fail"] == 2 and res["details"]["warn"] == 1
    by_type = {x["db_type"]: x for x in res["details"]["by_type"]}
    assert set(by_type) == {"docker", "san"}
    assert by_type["docker"]["db_type_display"] == "Docker 容器"
    # 明细带类型中文名与建议（不是原始 key）
    worst = res["details"]["task_details"]
    assert worst and worst[0]["db_type_display"] in ("Docker 容器", "LAN-Free 磁带（SAN 直连）")
    assert all(t.get("suggestion") for t in worst)


def test_inspection_query_error_is_graceful(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db locked")

    p = ai_alert.AIPredictor()
    import copy
    monkeypatch.setattr(p, "get_config",
                        lambda: copy.deepcopy(ai_alert.DEFAULT_AI_CONFIG))
    monkeypatch.setattr(ai_alert.db, "query", boom)
    res = p.analyze_inspection_risk()
    assert res["empty"] is True
    assert "读取巡检记录失败" in res["details"]["note"]
