# -*- coding: utf-8 -*-
"""silog 对接 API（日志分析系统，现场 192.168.220.133:9993）。

- GET  /api/silog/config        对接配置（endpoint / 索引前缀 / 外送开关 / 间隔）
- POST /api/silog/config        保存配置
- POST /api/silog/probe         连通自检
- POST /api/silog/ship          立即外送一批（增量，按 watermark）
- POST /api/silog/backfill      历史回补
- GET  /api/silog/stats         分析结果（级别 / 来源 / 趋势 / 最近日志）
- GET  /api/silog/collector     下载 silog 侧采集器脚本
- GET  /api/silog/pull-audit    谁在拉 AIDBM 日志（Token 维度审计）
- GET  /api/silog/tasks         silog 侧采集任务（代理 9993，便于页面巡检）
"""
from flask import Response, jsonify, request

from auth import current_operator, login_required, permission_required
from core import silog
from . import api_bp

# silog 服务端（FastAPI，9993）；AIDBM 侧只做只读巡检与配置下发
SILOG_BASE = "http://192.168.220.133:9993"


@api_bp.route("/silog/config", methods=["GET"])
@login_required
def silog_config_get():
    return jsonify({"ok": True, **silog.config_get(),
                    "watermark": silog.watermark()})


@api_bp.route("/silog/config", methods=["POST"])
@login_required
@permission_required("system.settings")
def silog_config_set():
    body = request.get_json(silent=True) or {}
    try:
        cfg = silog.config_set(
            enabled=body.get("enabled"), endpoint=body.get("endpoint"),
            index_prefix=body.get("index_prefix"),
            interval_min=body.get("interval_min"), batch=body.get("batch"),
            username=body.get("username"), password=body.get("password"),
            timeout=body.get("timeout"))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, **cfg, "watermark": silog.watermark()})


@api_bp.route("/silog/probe", methods=["POST"])
@login_required
def silog_probe():
    res = silog.probe()
    return jsonify(res), (200 if res.get("ok") else 400)


@api_bp.route("/silog/ship", methods=["POST"])
@login_required
@permission_required("system.settings")
def silog_ship():
    body = request.get_json(silent=True) or {}
    res = silog.ship_once(batch=body.get("batch"))
    return jsonify(res), (200 if res.get("ok") else 400)


@api_bp.route("/silog/backfill", methods=["POST"])
@login_required
@permission_required("system.settings")
def silog_backfill():
    body = request.get_json(silent=True) or {}
    res = silog.backfill(max_batches=body.get("batches") or 5)
    return jsonify(res), (200 if res.get("ok") else 400)


@api_bp.route("/silog/stats", methods=["GET"])
@login_required
def silog_stats():
    hours = request.args.get("hours", type=int) or 24
    res = silog.stats(hours=hours)
    return jsonify(res), (200 if res.get("ok") else 400)


@api_bp.route("/silog/collector", methods=["GET"])
@login_required
def silog_collector():
    """下载采集器脚本：silog 侧用它 HTTP 拉 AIDBM 日志并写入分析存储。

    给脚本而不是让 AIDBM 去 silog 主机装服务：silog 主机通常归日志团队管理，
    AIDBM 不应假设自己有权限。脚本无第三方依赖（仅标准库）。
    """
    platform = request.args.get("platform_url") or request.host_url.rstrip("/")
    script = silog.collector_script(platform_url=platform)
    return Response(script, mimetype="text/x-python",
                    headers={"Content-Disposition":
                             "attachment; filename=silog_collector.py"})


@api_bp.route("/silog/pull-audit", methods=["GET"])
@login_required
def silog_pull_audit():
    limit = min(request.args.get("limit", type=int) or 50, 500)
    return jsonify({"ok": True, "summary": silog.pull_summary(),
                    "items": silog.pull_audit(limit)})


@api_bp.route("/silog/tasks", methods=["GET"])
@login_required
def silog_tasks():
    """silog 侧采集任务巡检（只读）：确认「AIDBM 日志」任务在拉且成功。

    通过 silog 的登录接口拿 JWT 后读 /api/collect/task/list；账号取环境变量
    SILOG_USER / SILOG_PASSWORD（默认 admin / 111111，现场可改）。
    """
    import json
    import os
    import urllib.request

    base = os.environ.get("SILOG_BASE", SILOG_BASE).rstrip("/")
    user = os.environ.get("SILOG_USER", "admin")
    pwd = os.environ.get("SILOG_PASSWORD", "111111")

    def _post(path, body, token=""):
        req = urllib.request.Request(
            base + path, data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     **({"Authorization": "Bearer " + token} if token else {})})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")

    try:
        tok = _post("/api/auth/login", {"username": user, "password": pwd}
                    ).get("access_token") or ""
        if not tok:
            return jsonify({"ok": False, "error": "silog 登录失败（检查账号）"}), 400
        req = urllib.request.Request(base + "/api/collect/task/list",
                                     headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception as e:      # noqa: BLE001
        return jsonify({"ok": False,
                        "error": "连接 silog %s 失败：%s" % (base, str(e)[:200])}), 400
    items = data.get("data") or data.get("items") or data
    if isinstance(items, dict):
        items = items.get("list") or []
    http_tasks = [t for t in items if str(t.get("source_type")) == "http"]
    return jsonify({"ok": True, "base": base, "total": len(items),
                    "http_tasks": http_tasks[:20],
                    "aidbm_tasks": [t for t in http_tasks
                                    if "aidbm" in str(t.get("http_url") or "").lower()]})
