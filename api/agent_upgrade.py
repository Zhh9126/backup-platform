# -*- coding: utf-8 -*-
"""Agent 版本检查与升级 API。

- GET  /api/agents/upgrade/plan     版本计划（当前/最新/是否需升级/能否升级）
- POST /api/agents/upgrade          执行升级（agent_ids 或 all=true）
- GET  /api/agents/upgrade/config   自动升级策略（off/manual/auto + 维护窗口 + 每批台数）
- POST /api/agents/upgrade/config   保存策略
- GET  /api/agents/upgrade/history  升级历史

升级本身复用 `agent_distribution.deploy(install)`：幂等覆盖安装 + 失败自动回滚，
不另造一套安装流程。
"""
from flask import jsonify, request

from auth import current_operator, login_required, permission_required
from core import agent_upgrade as au
from . import api_bp


@api_bp.route("/agents/upgrade/plan", methods=["GET"])
@login_required
def agent_upgrade_plan():
    return jsonify(au.plan())


@api_bp.route("/agents/upgrade", methods=["POST"])
@login_required
@permission_required("backup.task.manage")
def agent_upgrade_run():
    body = request.get_json(silent=True) or {}
    ids = body.get("agent_ids") or []
    if isinstance(ids, (str, int)):
        ids = [ids]
    all_pending = bool(body.get("all"))
    if not ids and not all_pending:
        return jsonify({"ok": False,
                        "error": "请指定 agent_ids 或 all=true"}), 400
    try:
        ids = [int(x) for x in ids]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "agent_ids 需为整数数组"}), 400
    res = au.upgrade_many(agent_ids=ids, all_pending=all_pending,
                          operator=current_operator(),
                          platform_url=body.get("platform_url") or "",
                          with_plugins=bool(body.get("with_plugins")))
    return jsonify(res), (200 if res.get("ok") else 400)


@api_bp.route("/agents/upgrade/config", methods=["GET"])
@login_required
def agent_upgrade_config_get():
    return jsonify({"ok": True, **au.config_get(), "in_window": au.in_window(),
                    "latest": au.latest()})


@api_bp.route("/agents/upgrade/config", methods=["POST"])
@login_required
@permission_required("security.manage")
def agent_upgrade_config_set():
    body = request.get_json(silent=True) or {}
    try:
        cfg = au.config_set(mode=body.get("mode"), window=body.get("window"),
                            batch=body.get("batch"),
                            operator=current_operator())
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, **cfg, "in_window": au.in_window()})


@api_bp.route("/agents/upgrade/history", methods=["GET"])
@login_required
def agent_upgrade_history():
    limit = min(int(request.args.get("limit") or 100), 500)
    return jsonify({"ok": True, "items": au.history(limit)})


@api_bp.route("/agents/upgrade/plugins", methods=["GET"])
@login_required
def agent_plugins_pending():
    """依赖插件（xtrabackup / percona / mariabackup…）缺口清单。"""
    host_id = request.args.get("host_id", type=int)
    return jsonify(au.plugins_pending(host_id=host_id))


@api_bp.route("/agents/upgrade/plugins", methods=["POST"])
@login_required
@permission_required("backup.task.manage")
def agent_plugins_upgrade():
    """把缺口插件装上/升到位（幂等 install）。"""
    body = request.get_json(silent=True) or {}
    host_id = body.get("host_id")
    res = au.upgrade_plugins(host_id=int(host_id) if host_id else None,
                             operator=current_operator())
    return jsonify(res), (200 if res.get("ok") else 400)
