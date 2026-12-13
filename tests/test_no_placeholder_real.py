# -*- coding: utf-8 -*-
"""占位清除回归（2026-12-01 用户口径：不需要占位，都需要实现）。

锁四处"占位→真实化/如实失败"的改造，防止回退：
1. 脱敏导出（data_mining）：必须真实取数（指定表 + native 直连），
   无表拒绝、源库失败如实报错，绝不返回 data_source=simulated；
2. 异构转换（hetero_convert）：真实环境工具缺失 = job failed（可执行指引），
   不再产出 loadable=True 的假 manifest；
3. AI 告警外部 ML 骨架（ai_alert.predict_with_model）：拒绝产出假"0 分低风险"；
4. L3 可恢复性（ai_alert._sample_restore_drill）：以真实恢复校验报告为证据，
   开启且无报告时 uncovered=failed>0，绝不用 checked=0 冒充全通过。
"""
import io
import json
import os
import sys
import types

_TMP = os.path.join("/tmp/no_placeholder_test", str(os.getpid()))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
os.makedirs(_TMP, exist_ok=True)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

import core.data_mining as DM  # noqa: E402
import core.hetero_convert as HC  # noqa: E402
import core.ai_alert as IA  # noqa: E402
import config  # noqa: E402


# ---------------------------------------------------------------- 脱敏导出
def test_export_requires_table_and_never_simulated(tmp_path, monkeypatch):
    from core import models
    task_id = models.create_task({"name": "np-task", "db_type": "mysql",
                                  "host": "127.0.0.1", "port": 3307,
                                  "db_name": "npdb", "username": "root",
                                  "password": "x", "enabled": 0})
    rec_id = models.create_record({"task_id": task_id, "db_type": "mysql",
                                   "status": "success", "backup_path": "/tmp/x.sql",
                                   "size_bytes": 10})
    miner = DM.DataMiner()
    # 无 table：拒绝并指明必须真实取数
    try:
        miner.export_anonymized(rec_id, columns=["id", "name"], row_count=5)
        raise AssertionError("缺 table 必须拒绝")
    except ValueError as exc:
        assert "真实" in str(exc) or "目标表" in str(exc)

    # 有 table：走 native stream_query 真实取数 → 脱敏 → CSV，data_source=real
    class _FakeStream:
        def __iter__(self):
            return iter([
                [{"id": 1, "name": "张三", "phone": "13812345678"},
                 {"id": 2, "name": "李四", "phone": "13987654321"}]
            ])

    calls = {}

    def fake_stream_query(db_type, host, port, db, user, password, sql,
                          batch_size=1000, params=None, timeout=10):
        calls["sql"] = sql
        assert "LIMIT 5" in sql and "`npdb`" not in sql
        return _FakeStream()

    monkeypatch.setattr(DM.native_conn, "stream_query", fake_stream_query)
    result = miner.export_anonymized(rec_id, columns=["id", "name", "phone"],
                                     row_count=5, table="t_user")
    assert result["data_source"] == "real"
    assert result["table"] == "t_user"
    assert result["row_count"] == 2
    body = open(result["file_path"], encoding="utf-8-sig").read()
    assert "138" in body and "13812345678" not in body      # phone 已打码


def test_export_reports_source_failure_honestly(tmp_path, monkeypatch):
    from core import models
    task_id = models.create_task({"name": "np-task2", "db_type": "mysql",
                                  "host": "10.255.255.1", "port": 1,
                                  "db_name": "npdb", "username": "root",
                                  "password": "x", "enabled": 0})
    rec_id = models.create_record({"task_id": task_id, "db_type": "mysql",
                                   "status": "success", "backup_path": "/tmp/y.sql",
                                   "size_bytes": 10})

    def boom(*a, **kw):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(DM.native_conn, "stream_query", boom)
    try:
        DM.DataMiner().export_anonymized(rec_id, columns=["id"], row_count=5,
                                         table="t")
        raise AssertionError("源库不可达必须如实失败")
    except ValueError as exc:
        assert "真实取数失败" in str(exc)
    # 失败不得落库导出记录
    assert all(e.get("source_record_id") != rec_id
               for e in models.list_anonymized_exports(limit=50))


# ---------------------------------------------------------------- 异构转换
def test_hetero_real_env_tool_missing_fails_honestly(tmp_path, monkeypatch):
    hc = HC.HeteroConvert()
    monkeypatch.setattr(HC.config, "DEMO_MODE", "off")
    monkeypatch.setattr(hc, "_resolve_tool", lambda s, d: "")
    try:
        hc._run(1, "oracle", "kingbase", 123)
        raise AssertionError("工具缺失必须如实失败")
    except ValueError as exc:
        assert "转换工具未部署" in str(exc)


def test_hetero_no_fake_manifest_in_real_env(tmp_path, monkeypatch):
    """真实环境不再产出 loadable=True 的假清单（哪怕工具存在但未接入）。"""
    hc = HC.HeteroConvert()
    monkeypatch.setattr(HC.config, "DEMO_MODE", "off")
    monkeypatch.setattr(hc, "_resolve_tool", lambda s, d: "ora2pg")
    try:
        hc._run(2, "oracle", "kingbase", 123)
        raise AssertionError("执行通道未接入必须如实失败")
    except ValueError as exc:
        assert "尚未接入" in str(exc)
    out = tmp_path / "hetero"
    assert not (out / "hetero_2_oracle_to_kingbase.manifest.json").exists()


# ---------------------------------------------------------------- AI 告警
def test_predict_with_model_refuses_fake_low_risk():
    eng = IA.AIPredictor()
    try:
        eng.predict_with_model("disk_usage", {}, model_uri="http://ml:9")
        raise AssertionError("外部 ML 骨架不得返回假 0 分结论")
    except ValueError as exc:
        assert "外部 ML" in str(exc) and "如实失败" in str(exc)


def test_l3_drill_uses_real_verify_reports():
    cfg = {"l3_enabled": True, "stale_days": 7}
    sample = [{"id": 1, "task_id": 999}, {"id": 2, "task_id": 998}]
    out = IA.AIDBMAlerts._sample_restore_drill(cfg, sample) \
        if hasattr(IA, "AIDBMAlerts") else None
    if out is None:
        # 兜底：从模块定位持有该静态方法的类
        holder = [getattr(IA, n) for n in dir(IA)
                  if hasattr(getattr(IA, n), "_sample_restore_drill")]
        out = holder[0]._sample_restore_drill(cfg, sample)
    assert out["enabled"] is True
    assert out["failed"] == 2 and out["uncovered"] == 2, out
    assert out["uncovered_detail"], "未覆盖明细必须给出可执行指引"


# ---------------------------------------------------------------- 源码契约
def test_restore_catalog_marks_scan_failure():
    src = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "api", "restore.py"),
        encoding="utf-8").read()
    assert "X-Catalog-Scan-Failed" in src, "扫描失败必须显式标注缓存清单"
