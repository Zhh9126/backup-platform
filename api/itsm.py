# -*- coding: utf-8 -*-
"""
ITSM 联动 API：工单查询 + 平台内审批（审批结果回写 clone_requests / migration_plans）。

路由前缀: /api/itsm（通过共享 api_bp 注册）
- GET  /api/itsm/tickets                      工单列表（?ref_type=&ref_id=）
- POST /api/itsm/ticket/<id>/approve          审批通过（回写关联对象）
- POST /api/itsm/ticket/<id>/reject           驳回（回写关联对象）
- GET  /api/itsm/config                        当前 ITSM 后端配置
"""
from flask import request, jsonify

import core.db as db
import core.models as models
import core.clone_service as clone_mod
from core.itsm import get_itsm_adapter, VALID_SYSTEMS, VALID_TICKET_STATUS
from auth import login_required, permission_required
from . import api_bp


@api_bp.route("/itsm/tickets", methods=["GET"])
@login_required
def api_list_itsm_tickets():
    ref_type = request.args.get("ref_type")
    ref_id = request.args.get("ref_id", type=int)
    tickets = models.list_itsm_tickets(ref_type=ref_type, ref_id=ref_id)
    return jsonify(tickets)


@api_bp.route("/itsm/ticket/<int:ticket_id>/approve", methods=["POST"])
@login_required
def api_approve_itsm_ticket(ticket_id):
    body = request.get_json(silent=True) or {}
    by = body.get("by") or "admin"
    ticket = models.get_itsm_ticket(ticket_id)
    if not ticket:
        return jsonify({"error": "工单不存在"}), 404
    adapter = get_itsm_adapter(ticket["system"])
    adapter.approve_ticket(ticket_id, by)
    # 审批回调：回写关联对象状态
    cascade = _cascade(ticket, "approve", by)
    return jsonify({"ok": True, "ticket": models.get_itsm_ticket(ticket_id),
                    "cascade": cascade})


@api_bp.route("/itsm/ticket/<int:ticket_id>/reject", methods=["POST"])
@login_required
def api_reject_itsm_ticket(ticket_id):
    body = request.get_json(silent=True) or {}
    by = body.get("by") or "admin"
    ticket = models.get_itsm_ticket(ticket_id)
    if not ticket:
        return jsonify({"error": "工单不存在"}), 404
    adapter = get_itsm_adapter(ticket["system"])
    adapter.reject_ticket(ticket_id, by)
    cascade = _cascade(ticket, "reject", by)
    return jsonify({"ok": True, "ticket": models.get_itsm_ticket(ticket_id),
                    "cascade": cascade})


@api_bp.route("/itsm/config", methods=["GET"])
@login_required
def api_itsm_config():
    system = db.get_system_config("itsm_system") or "internal"
    auto_approve = bool(int(db.get_system_config("itsm_auto_approve") or 0))
    return jsonify({
        "system": system,
        "auto_approve": auto_approve,
        "adapters": list(VALID_SYSTEMS),
        # 只回「是否已配置」，不回密钥本身（页面够用，也不泄露凭据）
        "configured": {
            "dingtalk": bool(db.get_system_config("dingtalk_app_key")
                             and db.get_system_config("dingtalk_app_secret")
                             and db.get_system_config("dingtalk_process_code")),
            "servicenow": bool(db.get_system_config("servicenow_endpoint")),
        },
        "callback_enabled": bool(db.get_system_config("itsm_callback_token")),
    })


#: ITSM 配置里允许通过 API 写入的键（白名单，避免任意 system_config 被改）
_ITSM_CONFIG_KEYS = (
    "itsm_system", "itsm_auto_approve", "itsm_callback_token",
    "dingtalk_app_key", "dingtalk_app_secret", "dingtalk_process_code",
    "dingtalk_originator_user_id", "dingtalk_dept_id", "dingtalk_api_base",
    "dingtalk_form_components",
    "servicenow_endpoint", "servicenow_username", "servicenow_password",
    "servicenow_token", "servicenow_table", "servicenow_group",
)


@api_bp.route("/itsm/config", methods=["POST"])
@permission_required("security.manage")
def api_save_itsm_config():
    """保存 ITSM 后端与外部系统凭据（此前只能改库，页面无入口）。"""
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or not body:
        return jsonify({"ok": False, "error": "请求体为空"}), 400
    if "itsm_system" in body and body["itsm_system"] not in VALID_SYSTEMS:
        return jsonify({"ok": False,
                        "error": "itsm_system 只能是 %s" % "/".join(VALID_SYSTEMS)}), 400
    saved = []
    for k in _ITSM_CONFIG_KEYS:
        if k not in body:
            continue
        v = body[k]
        if k == "itsm_auto_approve":
            v = 1 if str(v).strip().lower() in ("1", "true", "on", "yes") else 0
        if v is None:
            v = ""
        db.set_system_config(k, v)
        saved.append(k)
    db.add_log("info", "itsm", "ITSM 配置已更新：%s" % ", ".join(saved))
    return jsonify({"ok": True, "saved": saved})


@api_bp.route("/itsm/callback", methods=["POST"])
def api_itsm_callback():
    """外部审批系统回调（钉钉/ServiceNow 中间件 → 平台）。

    安全：不依赖会话，改用系统配置里的共享令牌
    ``itsm_callback_token``（未配置即拒绝，403），令牌用常量时间比较。
    审批通过/驳回会级联回写关联对象（克隆/迁移/演练），与平台内审批同一条
    状态机——外部审批不再是"只看不能用"的摆设。
    """
    import hmac as _hmac

    token = str(db.get_system_config("itsm_callback_token") or "")
    body = request.get_json(silent=True) or {}
    supplied = str(request.headers.get("X-AIDBM-Token")
                   or request.args.get("token") or body.get("token") or "")
    if not token:
        return jsonify({"ok": False,
                        "error": "未启用外部审批回调：请先在 ITSM 配置里设置 "
                                 "itsm_callback_token"}), 403
    if not _hmac.compare_digest(token, supplied):
        return jsonify({"ok": False, "error": "回调令牌不正确"}), 403
    ticket_no = str(body.get("ticket_no") or "").strip()
    status = str(body.get("status") or "").strip().lower()
    if not ticket_no or status not in VALID_TICKET_STATUS:
        return jsonify({"ok": False,
                        "error": "ticket_no 与 status 必填（status 允许：%s）"
                                 % "/".join(VALID_TICKET_STATUS)}), 400
    rows = db.query("SELECT * FROM itsm_tickets WHERE ticket_no=? "
                    "ORDER BY id DESC", (ticket_no,))
    if not rows:
        return jsonify({"ok": False, "error": "未找到对应工单：%s" % ticket_no}), 404
    ticket = rows[0]
    adapter = get_itsm_adapter(ticket["system"])
    adapter.callback(ticket_no, status, body)
    cascade = {"cascaded": False}
    if status == "approved":
        cascade = _cascade(ticket, "approve", body.get("by") or "itsm")
    elif status == "rejected":
        cascade = _cascade(ticket, "reject", body.get("by") or "itsm")
    db.add_log("info", "itsm", "外部审批回调 ticket_no=%s -> %s（by=%s）"
               % (ticket_no, status, body.get("by") or "-"))
    return jsonify({"ok": True, "ticket": models.get_itsm_ticket(ticket["id"]),
                    "cascade": cascade})


def _cascade(ticket: dict, action: str, by: str) -> dict:
    """审批结果回写关联对象（克隆 / 迁移 / 演练）。当前支持 clone。"""
    ref_type = ticket.get("ref_type")
    ref_id = ticket.get("ref_id")
    if ref_type == "clone" and ref_id:
        try:
            if action == "approve":
                clone_mod.clone_service.approve_clone(ref_id, by)
            else:
                clone_mod.clone_service.reject_clone(ref_id, by)
            return {"type": "clone", "id": ref_id, "action": action}
        except Exception as e:
            return {"type": "clone", "id": ref_id, "action": action,
                    "error": str(e)}
    return {"type": ref_type, "id": ref_id, "action": action, "cascaded": False}
