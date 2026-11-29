# -*- coding: utf-8 -*-
"""客户机暂存目录残留：扫描 / 清理 API。

- GET  /api/stage/residue        扫描（只读）：按任务列出可清理残留与占用
- POST /api/stage/clean         清理（默认 dry_run=true，需显式 false 才真删）
- GET  /api/stage/config        自动清理策略（off/manual/auto + 保留小时数）
- POST /api/stage/config        保存策略
"""
from flask import jsonify, request

from auth import current_operator, login_required, permission_required
from core import db, stage_janitor as sj
from . import api_bp

CFG_MODE = "stage_janitor_mode"
CFG_AGE = "stage_janitor_age_hours"


@api_bp.route("/stage/residue", methods=["GET"])
@login_required
def stage_residue():
    task_id = request.args.get("task_id", type=int)
    age = request.args.get("age_hours", type=int) or sj.DEFAULT_AGE_HOURS
    legacy = (request.args.get("legacy") or "1") not in ("0", "false", "no")
    return jsonify(sj.scan(task_id=task_id, age_hours=age,
                           include_legacy=legacy))


@api_bp.route("/stage/clean", methods=["POST"])
@login_required
@permission_required("backup.task.manage")
def stage_clean():
    body = request.get_json(silent=True) or {}
    task_id = body.get("task_id")
    try:
        age = int(body.get("age_hours") or sj.DEFAULT_AGE_HOURS)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "age_hours 需为整数"}), 400
    dry = body.get("dry_run")
    dry_run = True if dry is None else bool(dry)
    res = sj.clean(task_id=int(task_id) if task_id else None,
                   age_hours=max(1, age), dry_run=dry_run,
                   include_legacy=bool(body.get("legacy", True)),
                   operator=current_operator())
    return jsonify(res), (200 if res.get("ok") else 500)


@api_bp.route("/stage/config", methods=["GET"])
@login_required
def stage_config_get():
    mode = str(db.get_system_config(CFG_MODE) or "off").lower()
    if mode not in ("off", "manual", "auto"):
        mode = "off"
    try:
        age = int(db.get_system_config(CFG_AGE) or sj.DEFAULT_AGE_HOURS)
    except (TypeError, ValueError):
        age = sj.DEFAULT_AGE_HOURS
    return jsonify({"ok": True, "mode": mode, "age_hours": age,
                    "default_age_hours": sj.DEFAULT_AGE_HOURS})


@api_bp.route("/stage/config", methods=["POST"])
@login_required
@permission_required("system.settings")
def stage_config_set():
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    if mode is not None:
        mode = str(mode).strip().lower()
        if mode not in ("off", "manual", "auto"):
            return jsonify({"ok": False,
                            "error": "策略只能是 off / manual / auto"}), 400
        db.set_system_config(CFG_MODE, mode)
    if body.get("age_hours") is not None:
        try:
            age = max(1, min(int(body["age_hours"]), 24 * 90))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "age_hours 需为整数"}), 400
        db.set_system_config(CFG_AGE, str(age))
    cfg = stage_config_get().get_json()
    db.add_log("INFO", "stage-janitor",
               "%s 修改暂存清理策略：mode=%s age=%sh"
               % (current_operator(), cfg.get("mode"), cfg.get("age_hours")))
    return jsonify(cfg)
