# -*- coding: utf-8 -*-
"""与 silog 日志分析系统对接。

现场 silog 部署在 192.168.220.133（FastAPI 服务，端口 9993，代码 /log/ailog），
它是日志分析系统：**通过 HTTP 拉取 AIDBM 的日志**（`GET /api/v1/logs`，
Bearer Token + 水位续传）后做检索/统计/告警。

本模块提供 AIDBM 侧的三件事：

1. **被拉取（pull）**：`GET /api/v1/logs` 已支持 Token 级水位自动续传；
   这里补「拉取审计」——谁在拉、拉了多少、最后一次何时。
2. **外送（push，兜底通道）**：把平台 `system_logs` 增量按 watermark 批量写入
   分析侧（ES）。silog 采集器未部署/临时故障时，分析视图仍有数据。
3. **分析查询（stats）**：从分析侧聚合级别分布、Top 来源、小时趋势与最近日志，
   供 AIDBM 页面展示。

另提供 `collector_script()`：生成可在 silog 侧部署的采集器脚本
（HTTP 拉 AIDBM 日志 → 写 ES），无第三方依赖。

诚实边界：
* 外送/查询直连分析侧 HTTP（silog 的 ES 存储或 silog 自身网关）；
* 外送以 `system_logs.id` 为水位，文档 id = `aidbm:<id>`，天然幂等。
"""
import base64
import json
import time
from typing import Optional

from core import db

CFG_KEY = "silog_config"
WM_KEY = "silog_watermark"
_AUDIT_TABLE = "log_pull_audit"

#: SILOG 本体（日志分析系统）默认地址：现场 133:9993
if "SILOG_DEFAULT_BASE" not in globals():
    SILOG_DEFAULT_BASE = "http://192.168.220.133:9993"

DEFAULTS = {
    # 外送兜底开关（正常链路是 SILOG 拉 AIDBM，本项可不启用）
    "enabled": False,
    # SILOG 本体（FastAPI，9993）：读采集任务 + 读分析结果，这是主通道
    "base_url": SILOG_DEFAULT_BASE,
    # 可选：SILOG 背后的 Elasticsearch（AIDBM 主动外送兜底用，留空=不外送）
    "es_endpoint": "",
    "index_prefix": "aidbm-logs",
    "interval_min": 5,
    "batch": 2000,
    "username": "",
    "password": "",
    "verify_tls": False,
    "timeout": 10,
}


# --------------------------------------------------------------------- 配置
def config_get() -> dict:
    raw = db.get_system_config(CFG_KEY)
    cfg = dict(DEFAULTS)
    legacy = ""
    if raw:
        try:
            loaded = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(loaded, dict):
                # `endpoint` 已不在 DEFAULTS 里，必须先在合并前取出，
                # 否则旧配置会被直接丢掉（迁移逻辑拿不到值）。
                legacy = str(loaded.pop("endpoint", "") or "").strip()
                cfg.update({k: v for k, v in loaded.items() if k in DEFAULTS})
        except Exception:      # noqa: BLE001
            pass
    try:
        cfg["interval_min"] = max(1, min(int(cfg["interval_min"] or 5), 1440))
        cfg["batch"] = max(1, min(int(cfg["batch"] or 2000), 10000))
        cfg["timeout"] = max(3, min(int(cfg["timeout"] or 10), 60))
    except (TypeError, ValueError):
        cfg["interval_min"], cfg["batch"], cfg["timeout"] = 5, 2000, 10
    # 旧键迁移：`endpoint` 按端口归属（9200/9300=ES 存储，其余=SILOG 本体）。
    # 现场曾把它填成 9200，页面于是去连 ES —— 语义错位，这里自动纠正。
    if legacy:
        if any(p in legacy for p in (":9200", ":9300")):
            cfg["es_endpoint"] = cfg.get("es_endpoint") or legacy
        else:
            cfg["base_url"] = legacy
    cfg["base_url"] = str(cfg["base_url"] or "").rstrip("/")
    cfg["es_endpoint"] = str(cfg["es_endpoint"] or "").rstrip("/")
    cfg["index_prefix"] = str(cfg["index_prefix"] or "aidbm-logs").strip() or "aidbm-logs"
    cfg["enabled"] = bool(cfg.get("enabled"))
    # 兼容：老调用方/老前端仍读 endpoint（等同于 SILOG 本体地址）
    cfg["endpoint"] = cfg["base_url"]
    return cfg


def config_set(**kw) -> dict:
    cfg = config_get()
    for k in DEFAULTS:
        if k in kw and kw[k] is not None:
            cfg[k] = kw[k]
    cfg["enabled"] = bool(cfg.get("enabled"))
    for key, label in (("base_url", "SILOG 地址"), ("es_endpoint", "外送存储地址")):
        v = str(cfg.get(key) or "").strip()
        if v and not v.startswith(("http://", "https://")):
            raise ValueError("%s需以 http:// 或 https:// 开头" % label)
    # 只持久化 DEFAULTS 里的键：`endpoint` 仅是给老调用方的**只读**兼容字段，
    # 一旦写盘，下一轮 config_get 的迁移逻辑会把它当成旧配置覆盖 base_url
    # （self-poisoning，实测踩到）。
    db.set_system_config(CFG_KEY,
                         json.dumps({k: cfg[k] for k in DEFAULTS},
                                    ensure_ascii=False))
    return config_get()


def watermark() -> int:
    try:
        return int(db.get_system_config(WM_KEY) or 0)
    except (TypeError, ValueError):
        return 0


def _set_watermark(value: int) -> None:
    db.set_system_config(WM_KEY, str(int(value)))


# --------------------------------------------------------------------- HTTP
def _headers(cfg: dict) -> dict:
    h = {"Content-Type": "application/json"}
    if cfg.get("username"):
        token = base64.b64encode(
            ("%s:%s" % (cfg["username"], cfg.get("password") or "")).encode()
        ).decode()
        h["Authorization"] = "Basic " + token
    return h


def _request(cfg: dict, method: str, path: str, body=None, ndjson: str = ""):
    """向分析侧发一次请求；返回 (status, parsed_or_text)。"""
    import ssl
    import urllib.error
    import urllib.request

    url = cfg["endpoint"].rstrip("/") + path
    data = None
    if ndjson:
        data = ndjson.encode("utf-8")
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method.upper(),
                                 headers=_headers(cfg))
    if ndjson:
        req.add_header("Content-Type", "application/x-ndjson")
    ctx = None
    if url.startswith("https") and not cfg.get("verify_tls"):
        ctx = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"], context=ctx) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw) if raw else {}
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:      # noqa: BLE001
            raw = ""
        return e.code, raw[:500]
    except Exception as e:      # noqa: BLE001
        return -1, "%s: %s" % (type(e).__name__, str(e)[:200])


def _silog_login(base: str, user: str = "", password: str = "",
                 timeout: int = 10):
    """登录 SILOG，返回 (token, error)。账号默认取环境变量或 admin/111111。"""
    import os
    import urllib.request

    u = os.environ.get("SILOG_USER", "admin")
    p = os.environ.get("SILOG_PASSWORD", "111111")
    body = json.dumps({"username": u, "password": p}).encode()
    req = urllib.request.Request(
        base.rstrip("/") + "/api/auth/login", data=body, method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
        tok = data.get("access_token") or ""
        return tok, ("" if tok else "登录响应里没有 access_token")
    except Exception as e:      # noqa: BLE001
        return "", "%s: %s" % (type(e).__name__, str(e)[:160])


def _silog_get(base: str, path: str, token: str, timeout: int = 10):
    import urllib.request

    req = urllib.request.Request(base.rstrip("/") + path,
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "{}")


def probe(cfg: dict = None) -> dict:
    """对接自检：优先探 **SILOG 本体**（9993），可选附带外送存储信息。

    返回里的 ``silog`` 段说明 SILOG 侧是否已在拉 AIDBM 日志（最关键的对接证据），
    ``es`` 段仅在配置了外送存储时出现。
    """
    cfg = cfg or config_get()
    base = cfg.get("base_url") or ""
    if not base:
        return {"ok": False, "error": "未配置 SILOG 地址（形如 http://IP:9993）"}
    out = {"ok": False, "base_url": base, "es_endpoint": cfg.get("es_endpoint") or ""}
    tok, err = _silog_login(base, timeout=cfg["timeout"])
    if not tok:
        out["error"] = "连接 SILOG 失败：%s" % err
        out["hint"] = ("确认 SILOG 服务已启动且端口正确（现场 133:9993），"
                       "并检查 start.py 监听地址是否为 0.0.0.0")
        return out
    silog_info = {"logged_in": True}
    try:
        tasks = _silog_get(base, "/api/collect/task/list", tok,
                           timeout=cfg["timeout"])
        items = tasks.get("data") or tasks.get("items") or tasks
        if isinstance(items, dict):
            items = items.get("list") or []
        http_tasks = [x for x in items if str(x.get("source_type")) == "http"]
        mine = [x for x in http_tasks
                if "/api/v1/logs" in str(x.get("http_url") or "")]
        silog_info["task_total"] = len(items)
        silog_info["aidbm_tasks"] = [
            {"id": x.get("id"), "task_name": x.get("task_name"),
             "http_url": x.get("http_url"), "json_path": x.get("http_json_path"),
             "cron": x.get("cron_expr"), "enable": x.get("enable"),
             "collected": x.get("total_collect_lines")}
            for x in mine]
        silog_info["aidbm_collected"] = sum(
            int(x.get("total_collect_lines") or 0) for x in mine)
        silog_info["pulling"] = any(x.get("enable") for x in mine)
    except Exception as e:      # noqa: BLE001
        silog_info["task_error"] = str(e)[:160]
    out["silog"] = silog_info
    out["ok"] = True
    out["version"] = "SILOG(9993)"
    out["cluster"] = "SILOG 日志分析系统"
    # 外送存储（可选）
    es = cfg.get("es_endpoint") or ""
    if es:
        st, info = _request(dict(cfg, endpoint=es), "GET", "/")
        if st == 200 and isinstance(info, dict):
            out["es"] = {"ok": True,
                         "version": ((info.get("version") or {}).get("number") or ""),
                         "cluster": info.get("cluster_name") or ""}
            st2, idx = _request(
                dict(cfg, endpoint=es), "GET",
                "/_cat/indices/%s-*?format=json&h=index,docs.count,store.size"
                % cfg["index_prefix"])
            docs = 0
            if st2 == 200 and isinstance(idx, list):
                for row in idx:
                    try:
                        docs += int(row.get("docs.count") or 0)
                    except (TypeError, ValueError):
                        pass
            out["es"]["docs"] = docs
        else:
            out["es"] = {"ok": False, "error": str(info)[:160]}
    out["watermark"] = watermark()
    return out

def _ensure_template(cfg: dict) -> None:
    """建索引模板：`ts` 为 date（兼容 `YYYY-MM-DD HH:MM:SS` 与 ISO8601），
    `level`/`source` 为 keyword（否则动态映射成 text，聚合/range 查询全失效——
    实测外送成功但 stats 返回 0：ts 映射成 text、range 被忽略）。
    """
    body = {
        "index_patterns": [cfg["index_prefix"] + "-*"],
        "settings": {"number_of_shards": 1, "number_of_replicas": 0},
        "mappings": {"properties": {
            "id": {"type": "long"},
            "ts": {"type": "date",
                   "format": "strict_date_optional_time||yyyy-MM-dd HH:mm:ss"},
            "level": {"type": "keyword"},
            "source": {"type": "keyword"},
            "origin": {"type": "keyword"},
            "message": {"type": "text"},
        }},
    }
    st, res = _request(cfg, "PUT", "/_template/%s" % cfg["index_prefix"], body=body)
    if st not in (200, 201):
        db.add_log("WARNING", "silog",
                   "创建索引模板失败（HTTP %s）：%s" % (st, str(res)[:200]))


def _iso(ts: str) -> str:
    """`2026-11-29 14:35:00` → `2026-11-29T14:35:00`（ES date 常见格式）。"""
    s = str(ts or "").strip()
    if len(s) >= 19 and s[10] == " ":
        return s[:10] + "T" + s[11:]
    return s


def _doc_id(log: dict) -> str:
    return "aidbm:%s" % log.get("id")


# --------------------------------------------------------------------- 外送
def ship_once(cfg: dict = None, batch: int = None) -> dict:
    """把 `system_logs` 增量批量写入分析侧（bulk），推进水位。"""
    cfg = cfg or config_get()
    es = cfg.get("es_endpoint") or ""
    if not es:
        return {"ok": False, "shipped": 0,
                "error": ("未配置外送存储（可选）：正常链路是 SILOG 通过 HTTP "
                          "拉取本平台 /api/v1/logs，不需要 AIDBM 反向写库；"
                          "如需兜底外送，请填写 SILOG 背后的 Elasticsearch 地址")}
    cfg = dict(cfg, endpoint=es)
    limit = int(batch or cfg["batch"])
    since = watermark()
    if not since:
        # 冷启动：只补**最近一批**（system_logs 可能有数万条历史，从最早推会让
        # 页面上的「近 24h 分析」长时间看不到数据）。历史回补用 backfill()。
        head = db.query_one("SELECT MAX(id) AS m FROM system_logs") or {}
        max_id = int(head.get("m") or 0)
        if max_id:
            since = max(0, max_id - limit)
    rows = db.query(
        "SELECT id, ts, level, source, message FROM system_logs "
        "WHERE id > ? ORDER BY id LIMIT ?", (since, limit))
    if not rows:
        return {"ok": True, "shipped": 0, "since": since, "last_id": since,
                "message": "没有新日志"}
    if not watermark():
        _ensure_template(cfg)
    day = time.strftime("%Y.%m.%d")
    index = "%s-%s" % (cfg["index_prefix"], day)
    lines = []
    last_id = since
    for r in rows:
        rid = int(r["id"])
        doc = {"id": rid, "ts": _iso(r["ts"]), "level": (r["level"] or "").upper(),
               "source": r["source"] or "", "message": r["message"] or "",
               "origin": "aidbm"}
        lines.append(json.dumps({"index": {"_index": index, "_id": _doc_id(doc)}},
                                ensure_ascii=False))
        lines.append(json.dumps(doc, ensure_ascii=False))
        if rid > last_id:
            last_id = rid
    st, res = _request(cfg, "POST", "/_bulk?refresh=false",
                       ndjson="\n".join(lines) + "\n")
    if st not in (200, 201) or not isinstance(res, dict):
        return {"ok": False,
                "error": "写入 silog 失败（HTTP %s）：%s" % (st, str(res)[:300]),
                "shipped": 0, "since": since}
    errors = bool(res.get("errors"))
    items = res.get("items") or []
    failed = 0
    for it in items:
        node = (it or {}).get("index") or {}
        if node.get("error"):
            failed += 1
    ok_n = len(items) - failed
    if not errors:
        _set_watermark(last_id)
    else:
        db.add_log("WARNING", "silog",
                   "外送 silog 部分失败：成功 %d / 失败 %d（水位未推进，下次重试）"
                   % (ok_n, failed))
    return {"ok": not errors, "shipped": ok_n, "failed": failed, "index": index,
            "since": since, "last_id": last_id,
            "message": "已外送 %d 条到 %s" % (ok_n, index)}


def backfill(max_batches: int = 10, cfg: dict = None) -> dict:
    """历史回补：从当前水位开始连续推 max_batches 批。"""
    cfg = cfg or config_get()
    _ensure_template(cfg)
    total = 0
    for _ in range(max(1, min(int(max_batches or 10), 200))):
        r = ship_once(cfg)
        if not r.get("ok"):
            return {"ok": False, "shipped": total,
                    "message": r.get("error") or "失败"}
        if not r.get("shipped"):
            break
        total += int(r["shipped"])
    return {"ok": True, "shipped": total, "watermark": watermark(),
            "message": "历史回补 %d 条（当前水位 %d）" % (total, watermark())}


# --------------------------------------------------------------------- 分析
def stats(hours: int = 24, cfg: dict = None) -> dict:
    """分析结果：优先从 **SILOG 本体**读它入库的 AIDBM 日志做聚合。

    这是「SILOG 拉取后分析」的真实结果展示（不是 AIDBM 自己算的）。
    未配置 SILOG 地址时退回外送存储（若有）。
    """
    cfg = cfg or config_get()
    base = cfg.get("base_url") or ""
    try:
        hours = max(1, min(int(hours or 24), 24 * 30))
    except (TypeError, ValueError):
        hours = 24
    if base:
        tok, err = _silog_login(base, timeout=cfg["timeout"])
        if not tok:
            return {"ok": False, "source": "silog", "error": "连接 SILOG 失败：%s" % err}
        try:
            tasks = _silog_get(base, "/api/collect/task/list", tok,
                               timeout=cfg["timeout"])
            items = tasks.get("data") or tasks.get("items") or tasks
            if isinstance(items, dict):
                items = items.get("list") or []
            mine = [x for x in items
                    if str(x.get("source_type")) == "http"
                    and "/api/v1/logs" in str(x.get("http_url") or "")]
            if not mine:
                return {"ok": True, "source": "silog", "total": 0, "levels": [],
                        "sources": [], "trend": [], "recent": [],
                        "error": "SILOG 里还没有指向本平台的 HTTP 采集任务"}
            t0 = mine[0]
            q = "/api/log/list?task_id=%s&page=1&page_size=200" % t0.get("id")
            data = _silog_get(base, q, tok, timeout=cfg["timeout"]).get("data") or {}
            rows = data.get("list") or []
            levels, sources, buckets = {}, {}, {}
            for r in rows:
                content = str(r.get("content") or "")
                parts = [x.strip() for x in content.split("|")]
                lvl = parts[1] if len(parts) > 1 else (r.get("level") or "UNKNOWN")
                src = parts[2] if len(parts) > 2 else "-"
                levels[lvl] = levels.get(lvl, 0) + 1
                sources[src] = sources.get(src, 0) + 1
                ts = str(r.get("collect_time") or "")[:13]
                if ts:
                    buckets[ts] = buckets.get(ts, 0) + 1
            return {
                "ok": True, "source": "silog", "base_url": base,
                "task": {"id": t0.get("id"), "task_name": t0.get("task_name"),
                         "http_url": t0.get("http_url"),
                         "cron": t0.get("cron_expr"),
                         "collected": t0.get("total_collect_lines")},
                "total": int(data.get("total") or 0),
                "levels": [{"level": k, "count": v} for k, v in
                           sorted(levels.items(), key=lambda kv: -kv[1])],
                "sources": [{"source": k, "count": v} for k, v in
                            sorted(sources.items(), key=lambda kv: -kv[1])[:10]],
                "trend": [{"ts": k, "count": v} for k, v in sorted(buckets.items())],
                "recent": [{"ts": r.get("collect_time"),
                            "level": (str(r.get("content") or "").split("|")[1].strip()
                                      if "|" in str(r.get("content") or "") else ""),
                            "message": str(r.get("content") or "")[:300]}
                           for r in rows[:20]],
            }
        except Exception as e:      # noqa: BLE001
            return {"ok": False, "source": "silog",
                    "error": "读取 SILOG 分析数据失败：%s" % str(e)[:200]}
    # 后备：外送存储
    es = cfg.get("es_endpoint") or ""
    if not es:
        return {"ok": False, "error": "未配置 SILOG 地址（9993）或外送存储"}
    cfg_es = dict(cfg, endpoint=es)
    idxname = cfg["index_prefix"] + "-*"
    query = {"size": 0,
             "query": {"range": {"ts": {"gte": "now-%dh" % hours}}},
             "aggs": {"levels": {"terms": {"field": "level", "size": 10}},
                      "sources": {"terms": {"field": "source", "size": 10}},
                      "trend": {"date_histogram": {"field": "ts",
                                                   "fixed_interval": "1h",
                                                   "min_doc_count": 0}}}}
    st, res = _request(cfg_es, "POST",
                       "/%s/_search?ignore_unavailable=true" % idxname, body=query)
    if st != 200 or not isinstance(res, dict):
        return {"ok": False, "source": "es", "status": st,
                "error": str(res)[:300]}
    aggs = res.get("aggregations") or {}
    total = ((res.get("hits") or {}).get("total") or {})
    return {
        "ok": True, "source": "es", "es_endpoint": es, "hours": hours,
        "total": (total.get("value") if isinstance(total, dict) else total) or 0,
        "levels": [{"level": b.get("key"), "count": b.get("doc_count")}
                   for b in (aggs.get("levels") or {}).get("buckets") or []],
        "sources": [{"source": b.get("key"), "count": b.get("doc_count")}
                    for b in (aggs.get("sources") or {}).get("buckets") or []],
        "trend": [{"ts": b.get("key_as_string"), "count": b.get("doc_count")}
                  for b in (aggs.get("trend") or {}).get("buckets") or []],
        "recent": [],
    }

# --------------------------------------------------------------------- 采集器
COLLECTOR_TEMPLATE = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""silog 侧采集器：HTTP 拉取 AIDBM 日志 → 写入 Elasticsearch。

用法（在 silog 主机上）：
  export AIDBM_URL={platform_url}
  export AIDBM_TOKEN=<AIDBM「接口对接中心 → 日志接入」里的令牌>
  export ES_URL={es_url}
  export INDEX_PREFIX={index_prefix}
  export INTERVAL={interval}
  python3 silog_collector.py            # 前台；建议用 systemd 托管

要点：
* AIDBM 的 `GET /api/v1/logs` 支持 **Token 级水位自动续传**（零参数即可）；
* 写入 ES 的文档 id = aidbm:<日志id>，天然幂等（重复拉取不重复入库）；
* 拉取失败不丢数据：AIDBM 侧水位只在响应成功后才推进。
"""
import json
import os
import time
import urllib.request

AIDBM_URL = os.environ.get("AIDBM_URL", "{platform_url}").rstrip("/")
TOKEN = os.environ.get("AIDBM_TOKEN", "")
ES_URL = os.environ.get("ES_URL", "{es_url}").rstrip("/")
INDEX_PREFIX = os.environ.get("INDEX_PREFIX", "{index_prefix}")
INTERVAL = int(os.environ.get("INTERVAL", "{interval}"))
BATCH = int(os.environ.get("BATCH", "500"))


def _get_logs():
    url = "%s/api/v1/logs?limit=%d" % (AIDBM_URL, BATCH)
    req = urllib.request.Request(url, headers={{"Authorization": "Bearer " + TOKEN}})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8", "replace") or "{{}}")
    data = body.get("data") or body or {{}}
    return data.get("logs") or [], data.get("next_since") or ""


def _push_es(logs):
    if not logs:
        return 0
    index = "%s-%s" % (INDEX_PREFIX, time.strftime("%Y.%m.%d"))
    lines = []
    for lg in logs:
        doc = {{"id": lg.get("id"), "ts": lg.get("ts"),
               "level": (lg.get("level") or "").upper(),
               "source": lg.get("source") or "",
               "message": lg.get("message") or "", "origin": "aidbm"}}
        lines.append(json.dumps({{"index": {{"_index": index,
                                             "_id": "aidbm:%s" % doc["id"]}}}},
                                ensure_ascii=False))
        lines.append(json.dumps(doc, ensure_ascii=False))
    req = urllib.request.Request(
        ES_URL + "/_bulk", data=("\\n".join(lines) + "\\n").encode("utf-8"),
        headers={{"Content-Type": "application/x-ndjson"}}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as resp:
        resp.read()
    return len(logs)


def main():
    if not TOKEN:
        raise SystemExit("请设置 AIDBM_TOKEN")
    print("silog 采集器启动：%s → %s（%d 秒/轮）" % (AIDBM_URL, ES_URL, INTERVAL))
    while True:
        try:
            logs, nxt = _get_logs()
            n = _push_es(logs)
            print(time.strftime("%H:%M:%S"),
                  "拉取 %d 条，写入 %d 条，next_since=%s" % (len(logs), n, nxt))
        except Exception as e:      # noqa: BLE001
            print(time.strftime("%H:%M:%S"), "本轮失败（下轮重试）:", e)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
'''


def collector_script(platform_url: str = "http://127.0.0.1:8080") -> str:
    """生成 silog 侧可部署的采集器脚本（HTTP 拉 AIDBM 日志 → ES）。"""
    cfg = config_get()
    try:
        from urllib.parse import urlparse
        u = urlparse(platform_url)
        host = u.hostname or "127.0.0.1"
        port = str(u.port or 8080)
    except Exception:      # noqa: BLE001
        host, port = "127.0.0.1", "8080"
    return COLLECTOR_TEMPLATE.format(
        platform_url=platform_url.rstrip("/"), platform_host=host,
        platform_port=port, es_url=cfg.get("es_endpoint") or "",
        index_prefix=cfg["index_prefix"],
        interval=max(30, cfg["interval_min"] * 60))


# --------------------------------------------------------------------- 拉取审计
def _ensure_audit_table() -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS %s ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " token_id INTEGER, token_name TEXT, count INTEGER,"
        " since TEXT, next_since TEXT, client TEXT, created_at TEXT)"
        % _AUDIT_TABLE)
    db.execute("CREATE INDEX IF NOT EXISTS idx_logpull_token ON %s(token_id, id)"
               % _AUDIT_TABLE)


def audit_pull(token_row: dict, count: int, since: str = "",
               next_since: str = "", client: str = "") -> None:
    """记录一次「外部系统拉取日志」（silog / 另一台 AIDBM / 自研脚本）。"""
    try:
        _ensure_audit_table()
        db.execute(
            "INSERT INTO %s(token_id, token_name, count, since, next_since,"
            " client, created_at) VALUES(?,?,?,?,?,?,?)" % _AUDIT_TABLE,
            (int((token_row or {}).get("id") or 0),
             (token_row or {}).get("name") or "", int(count or 0),
             str(since or ""), str(next_since or ""), str(client or "")[:200],
             time.strftime("%Y-%m-%dT%H:%M:%S%z")))
    except Exception:      # noqa: BLE001 —— 审计失败绝不能影响日志拉取
        pass


def pull_audit(limit: int = 50) -> list:
    try:
        _ensure_audit_table()
        rows = db.query("SELECT * FROM %s ORDER BY id DESC LIMIT ?" % _AUDIT_TABLE,
                        (int(limit),))
        return [dict(r) for r in rows]
    except Exception:      # noqa: BLE001
        return []


def pull_summary() -> dict:
    """拉取总览：谁在拉、共拉多少、最后一次何时（页面「被拉取监控」用）。"""
    try:
        _ensure_audit_table()
        rows = db.query(
            "SELECT token_id, token_name, COUNT(*) pulls, SUM(count) total,"
            " MAX(created_at) last_at FROM %s GROUP BY token_id, token_name"
            " ORDER BY last_at DESC LIMIT 20" % _AUDIT_TABLE)
        return {"items": [dict(r) for r in rows],
                "total_pulls": sum(int(r["pulls"] or 0) for r in rows)}
    except Exception:      # noqa: BLE001
        return {"items": [], "total_pulls": 0}


# --------------------------------------------------------------------- 自动外送
def auto_tick() -> dict:
    """周期任务：enabled 时把增量日志外送到 silog。"""
    cfg = config_get()
    if not cfg["enabled"]:
        return {"skipped": True, "reason": "未开启外送"}
    return ship_once(cfg)
