# -*- coding: utf-8 -*-
"""云网关 API：D2C / D2D2C / D2T2C / D2C2C 策略与副本管理。

- GET    /api/cloud-gateway/policies            策略列表（密钥打码）
- POST   /api/cloud-gateway/policies            新建策略
- DELETE /api/cloud-gateway/policies/<id>       删除策略
- POST   /api/cloud-gateway/policies/<id>/test  连通性测试
- POST   /api/cloud-gateway/push                把某备份记录推到云
- GET    /api/cloud-gateway/copies              副本列表（可按 record_id）
- POST   /api/cloud-gateway/copies/<id>/verify  校验云端副本（可下载比对 sha256）
- GET    /api/cloud-gateway/stats               统计
"""
from flask import jsonify, request

from auth import login_required, permission_required

from . import api_bp


@api_bp.route("/cloud-gateway/policies", methods=["GET"])
@login_required
def cloud_gateway_policies():
    from core import cloud_gateway as gw
    return jsonify({"ok": True, "items": gw.list_policies(),
                    "modes": [{"value": m, "label": gw.MODE_LABELS[m]}
                              for m in gw.MODES]})


@api_bp.route("/cloud-gateway/policies", methods=["POST"])
@login_required
@permission_required("system.settings")
def cloud_gateway_policy_create():
    from core import cloud_gateway as gw
    d = request.get_json(force=True, silent=True) or {}
    try:
        pid = gw.create_policy(d)
        return jsonify({"ok": True, "id": pid,
                        "policy": gw.get_policy(pid)})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/cloud-gateway/policies/<int:pid>", methods=["DELETE"])
@login_required
@permission_required("system.settings")
def cloud_gateway_policy_delete(pid):
    from core import cloud_gateway as gw
    gw.delete_policy(pid)
    return jsonify({"ok": True, "deleted": int(pid)})


@api_bp.route("/cloud-gateway/policies/<int:pid>/test", methods=["POST"])
@login_required
def cloud_gateway_policy_test(pid):
    from core import cloud_gateway as gw
    try:
        return jsonify(gw.test_policy(pid))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/cloud-gateway/push", methods=["POST"])
@login_required
@permission_required("restore.run")
def cloud_gateway_push():
    from core import cloud_gateway as gw
    d = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(gw.push_record(
            int(d.get("record_id") or 0), int(d.get("policy_id") or 0),
            keep_local=d.get("keep_local")))
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/cloud-gateway/copies", methods=["GET"])
@login_required
def cloud_gateway_copies():
    from core import cloud_gateway as gw
    rid = request.args.get("record_id", type=int)
    return jsonify({"ok": True, "items": gw.list_copies(rid)})


@api_bp.route("/cloud-gateway/copies/<int:cid>/verify", methods=["POST"])
@login_required
def cloud_gateway_verify(cid):
    from core import cloud_gateway as gw
    d = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(gw.verify_copy(cid, download=bool(d.get("download"))))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/cloud-gateway/stats", methods=["GET"])
@login_required
def cloud_gateway_stats():
    from core import cloud_gateway as gw
    return jsonify({"ok": True, **gw.stats()})


@api_bp.route("/dedup/pools", methods=["GET"])
@login_required
def dedup_pools():
    """指纹池列表与统计（全局池 + 作业专属池）。"""
    from core import global_dedup as gd
    pools = gd.list_pools()
    return jsonify({"ok": True, "pools": pools, "stats": gd.global_stats()})


@api_bp.route("/blob-crypto/status", methods=["GET"])
@login_required
def blob_crypto_status():
    """加密存放状态（不返回密钥内容）。"""
    from core import blob_crypto
    return jsonify({"ok": True, **blob_crypto.status()})
