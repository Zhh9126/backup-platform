# -*- coding: utf-8 -*-
"""silog（133:9993 日志分析系统）对接回归。

覆盖三件事：
1. **被拉取**：`GET /api/v1/logs` 的 `format=lines` 输出（silog 用 jsonpath_ng
   解析 `data.logs[*]`，元素必须是「一行一条」的字符串，否则整包只入库 1 条）；
2. **拉取审计**：谁在拉、拉了多少（Token 维度）；
3. **外送兜底**：bulk 请求体结构正确、水位推进、失败不推进水位。
"""
import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="silog_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["SCHEDULER_ENABLED"] = "0"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core import db, silog  # noqa: E402


@pytest.fixture(autouse=True)
def _db():
    db.init_schema()
    # 新语义（2026-11-29 现场纠正）：
    #   base_url    = SILOG 本体（9993，采集任务/分析数据来源，主通道）
    #   es_endpoint = 可选外送存储（AIDBM 反写兜底，留空也能工作）
    db.set_system_config(silog.CFG_KEY, json.dumps({
        "enabled": True,
        "base_url": "http://127.0.0.1:9993",
        "es_endpoint": "http://127.0.0.1:9200",
        "index_prefix": "ut-logs", "batch": 10, "interval_min": 5}))
    db.set_system_config(silog.WM_KEY, "0")
    db.execute("DELETE FROM system_logs")      # 每个用例独立，避免条数串味
    yield


def test_iso_and_doc_id():
    assert silog._iso("2026-11-29 14:35:00") == "2026-11-29T14:35:00"
    assert silog._iso("2026-11-29T14:35:00+08:00") == "2026-11-29T14:35:00+08:00"
    assert silog._iso("") == ""
    assert silog._doc_id({"id": 7}) == "aidbm:7"


def test_config_validation():
    cfg = silog.config_set(base_url="http://1.2.3.4:9993",
                           es_endpoint="http://1.2.3.4:9200", batch=99)
    assert cfg["base_url"] == "http://1.2.3.4:9993"
    assert cfg["es_endpoint"] == "http://1.2.3.4:9200"
    assert cfg["endpoint"] == cfg["base_url"]      # 兼容旧字段
    assert cfg["batch"] == 99
    with pytest.raises(ValueError):
        silog.config_set(base_url="1.2.3.4:9993")  # 必须带协议


def test_legacy_endpoint_migrates_by_port():
    """旧配置把 silog 地址填成 ES 的 9200 → 自动归到外送存储，本体仍是 9993。"""
    db.set_system_config(silog.CFG_KEY, json.dumps(
        {"enabled": False, "endpoint": "http://9.9.9.9:9200"}))
    cfg = silog.config_get()
    assert cfg["es_endpoint"] == "http://9.9.9.9:9200"
    assert cfg["base_url"] == silog.DEFAULTS["base_url"]
    # 非 9200/9300 端口 → 视为 SILOG 本体
    db.set_system_config(silog.CFG_KEY, json.dumps(
        {"enabled": False, "endpoint": "http://9.9.9.9:9993"}))
    cfg2 = silog.config_get()
    assert cfg2["base_url"] == "http://9.9.9.9:9993"


def test_ship_requires_es_endpoint():
    """外送是可选兜底：没配外送存储时明确说明，而不是静默失败。"""
    silog.config_set(es_endpoint="")
    r = silog.ship_once()
    assert r["ok"] is False and "未配置外送存储" in r["error"]


def test_log_source_lines_format():
    """format=lines：每条日志压成一行（silog 侧才可能逐条入库）。"""
    from core import integration
    db.execute("INSERT INTO system_logs(ts, level, source, message) VALUES(?,?,?,?)",
               ("2026-11-29 10:00:00", "error", "scheduler", "备份失败：连接超时"))
    data = integration.log_source(limit=5, fmt="lines")
    assert data["format"] == "lines"
    line = data["logs"][-1]
    assert isinstance(line, str) and "|" in line
    assert "ERROR" in line and "scheduler" in line and "连接超时" in line
    # 默认（不给 fmt）仍返回结构化对象，旧调用方不受影响
    data2 = integration.log_source(limit=5)
    assert isinstance(data2["logs"][-1], dict)


def test_audit_pull_and_summary():
    silog.audit_pull({"id": 5, "name": "silog-133"}, 120, since="0",
                     next_since="120", client="python-httpx/0.28.1")
    silog.audit_pull({"id": 5, "name": "silog-133"}, 80, since="120",
                     next_since="200", client="python-httpx/0.28.1")
    items = silog.pull_audit(10)
    assert len(items) >= 2
    summary = silog.pull_summary()
    row = [x for x in summary["items"] if x["token_id"] == 5][0]
    assert row["pulls"] >= 2 and row["total"] >= 200
    assert summary["total_pulls"] >= 2


def test_ship_once_bulk_body_and_watermark(monkeypatch):
    """bulk 请求体：_id 幂等键 + ts 已转 ISO；成功后水位推进到最后一条 id。"""
    for i in range(3):
        db.execute("INSERT INTO system_logs(ts, level, source, message) "
                   "VALUES(?,?,?,?)",
                   ("2026-11-29 1%d:00:00" % i, "info", "ut", "msg-%d" % i))
    captured = {}

    def _fake_request(cfg, method, path, body=None, ndjson=""):
        if method == "PUT":                       # 建索引模板
            return 200, {"acknowledged": True}
        captured["path"] = path
        captured["ndjson"] = ndjson
        lines = [x for x in ndjson.splitlines() if x.strip()]
        n = len(lines) // 2
        return 200, {"errors": False,
                     "items": [{"index": {"_id": "x"}}] * n}

    monkeypatch.setattr(silog, "_request", _fake_request)
    # 冷启动：水位取「最近一批」的起点，避免从最早追几万条
    res = silog.ship_once(batch=10)
    assert res["ok"] is True and res["shipped"] == 3
    assert "_bulk" in captured["path"]
    assert '"ts": "2026-11-29T1' in captured["ndjson"]
    assert '"level": "INFO"' in captured["ndjson"]
    assert '"_id": "aidbm:' in captured["ndjson"]
    max_id = int(db.query_one("SELECT MAX(id) m FROM system_logs")["m"])
    assert silog.watermark() == max_id


def test_ship_failure_keeps_watermark(monkeypatch):
    db.execute("INSERT INTO system_logs(ts, level, source, message) "
               "VALUES(?,?,?,?)", ("2026-11-29 10:00:00", "info", "ut", "x"))
    monkeypatch.setattr(silog, "_request",
                        lambda *a, **k: (500, "boom"))
    before = silog.watermark()
    res = silog.ship_once(batch=10)
    assert res["ok"] is False and "boom" in res["error"]
    assert silog.watermark() == before, "写入失败绝不能推进水位"


def test_auto_tick_respects_switch(monkeypatch):
    silog.config_set(enabled=False)
    r = silog.auto_tick()
    assert r["skipped"] is True
    silog.config_set(enabled=True)
    monkeypatch.setattr(silog, "ship_once", lambda cfg=None: {"ok": True, "shipped": 1})
    assert silog.auto_tick().get("ok") is True


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
