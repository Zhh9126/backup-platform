# -*- coding: utf-8 -*-
"""多存储网络 API（对标鼎甲 2.9）。

- GET    /api/storage-networks              列表（?purpose=data&enabled=1）
- POST   /api/storage-networks              新建 {name,address,purposes[],encrypt}
- PUT    /api/storage-networks/<id>         修改
- DELETE /api/storage-networks/<id>         删除
- GET    /api/storage-networks/resolve      解析某 endpoint 在指定网络下的地址
"""
from flask import jsonify, request

from auth import permission_required
from core import storage_networks as sn
from . import api_bp


def _fail(msg, code=400):
    return jsonify({"ok": False, "error": str(msg)}), code


@api_bp.route("/storage-networks", methods=["GET"])
@permission_required("backup.storage.manage")
def storage_networks_list():
    purpose = str(request.args.get("purpose") or "").strip()
    only_enabled = request.args.get("enabled") in ("1", "true", "yes")
    return jsonify({"ok": True,
                    "items": sn.list_networks(purpose, only_enabled),
                    "stats": sn.stats(),
                    "purposes": [{"key": k, "label": v}
                                 for k, v in sn.PURPOSE_LABELS.items()]})


@api_bp.route("/storage-networks", methods=["POST"])
@permission_required("backup.storage.manage")
def storage_networks_create():
    body = request.get_json(silent=True) or {}
    try:
        row = sn.create(body.get("name"), body.get("address"),
                        body.get("purposes") or body.get("purpose") or "data",
                        encrypt=bool(body.get("encrypt")),
                        note=body.get("note") or "",
                        enabled=bool(body.get("enabled", True)))
    except ValueError as exc:
        return _fail(str(exc))
    return jsonify({"ok": True, "network": row}), 201


@api_bp.route("/storage-networks/<int:net_id>", methods=["PUT"])
@permission_required("backup.storage.manage")
def storage_networks_update(net_id: int):
    body = request.get_json(silent=True) or {}
    try:
        row = sn.update(net_id, **body)
    except ValueError as exc:
        return _fail(str(exc))
    return jsonify({"ok": True, "network": row})


@api_bp.route("/storage-networks/<int:net_id>", methods=["DELETE"])
@permission_required("backup.storage.manage")
def storage_networks_delete(net_id: int):
    try:
        res = sn.delete(net_id)
    except ValueError as exc:
        return _fail(str(exc), 404)
    return jsonify({"ok": True, "result": res})


@api_bp.route("/storage-networks/resolve", methods=["GET"])
@permission_required("backup.storage.manage")
def storage_networks_resolve():
    endpoint = str(request.args.get("endpoint") or "")
    network = str(request.args.get("network") or "")
    purpose = str(request.args.get("purpose") or "data")
    if not endpoint:
        return _fail("缺少 endpoint")
    return jsonify({"ok": True,
                    "resolved": sn.resolve_endpoint(endpoint, network, purpose)})
