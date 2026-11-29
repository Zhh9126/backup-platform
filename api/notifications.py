# -*- coding: utf-8 -*-
"""站内通知中心 API（右上角铃铛）。

路由：
- ``GET  /api/notifications``            列表（?status=all|unread|read&category=&limit=&offset=）
- ``GET  /api/notifications/count``      未读数（角标轮询）
- ``POST /api/notifications/read``       标记已读（{ids:[...]} 或 {all:true}）
- ``POST /api/notifications/unread``     置为未读（误点撤回）
- ``DELETE /api/notifications``          删除（{ids} 或 {all:true}）

权限：``login_required``（通知是个人收件箱语义，登录即可读；不额外要管理权限，
否则一线值班账号看不到自己触发的失败告警）。
"""
from flask import jsonify, request

from auth import current_operator, login_required
from core import notifications as notif
from . import api_bp


def _payload():
    return request.get_json(force=True, silent=True) or {}


@api_bp.route("/notifications", methods=["GET"])
@login_required
def api_notifications_list():
    status = (request.args.get("status") or "all").strip().lower()
    category = (request.args.get("category") or "").strip().lower()
    limit = request.args.get("limit", type=int) or 50
    offset = request.args.get("offset", type=int) or 0
    items = notif.list_notifications(status=status, category=category,
                                     limit=limit, offset=offset)
    return jsonify({"ok": True, "items": items, "total": len(items),
                    "summary": notif.summary()})


@api_bp.route("/notifications/count", methods=["GET"])
@login_required
def api_notifications_count():
    return jsonify({"ok": True, **notif.summary()})


@api_bp.route("/notifications/read", methods=["POST"])
@login_required
def api_notifications_read():
    d = _payload()
    ids = d.get("ids") or []
    all_unread = bool(d.get("all"))
    if not ids and not all_unread:
        return jsonify({"ok": False, "error": "缺少 ids 或 all=true"}), 400
    n = notif.mark_read(ids=ids, all_unread=all_unread,
                        reader=current_operator())
    return jsonify({"ok": True, "affected": n, **notif.summary()})


@api_bp.route("/notifications/unread", methods=["POST"])
@login_required
def api_notifications_unread():
    d = _payload()
    ids = d.get("ids") or []
    if not ids:
        return jsonify({"ok": False, "error": "缺少 ids"}), 400
    n = notif.mark_unread(ids=ids)
    return jsonify({"ok": True, "affected": n, **notif.summary()})


@api_bp.route("/notifications", methods=["DELETE"])
@login_required
def api_notifications_delete():
    d = _payload()
    ids = d.get("ids") or []
    all_items = bool(d.get("all"))
    if not ids and not all_items:
        return jsonify({"ok": False, "error": "缺少 ids 或 all=true"}), 400
    n = notif.delete(ids=ids, all_items=all_items)
    return jsonify({"ok": True, "affected": n, **notif.summary()})
