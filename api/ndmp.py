# -*- coding: utf-8 -*-
"""NDMP 适配层 API：设备纳管 / 端口探测 / 备份 / 恢复 / 能力自述。

- GET    /api/ndmp/capability          能做什么、不能做什么（如实）
- GET    /api/ndmp/devices             设备列表（密码打码）
- POST   /api/ndmp/devices             新建设备
- DELETE /api/ndmp/devices/<id>        删除设备
- POST   /api/ndmp/devices/<id>/probe  探测 NDMP 端口
- POST   /api/ndmp/backup              执行一次 NDMP 备份
- POST   /api/ndmp/restore             执行一次 NDMP 恢复
- GET    /api/ndmp/jobs                作业历史
"""
from flask import jsonify, request

from auth import login_required, permission_required

from . import api_bp


@api_bp.route("/ndmp/capability", methods=["GET"])
@login_required
def ndmp_capability():
    from core import ndmp
    return jsonify({"ok": True, **ndmp.capability()})


@api_bp.route("/ndmp/devices", methods=["GET"])
@login_required
def ndmp_devices():
    from core import ndmp
    return jsonify({"ok": True, "items": ndmp.list_devices(),
                    "tool_present": bool(ndmp.find_tool())})


@api_bp.route("/ndmp/devices", methods=["POST"])
@login_required
@permission_required("system.settings")
def ndmp_device_create():
    from core import ndmp
    d = request.get_json(force=True, silent=True) or {}
    try:
        did = ndmp.create_device(d)
        return jsonify({"ok": True, "id": did, "device": ndmp.get_device(did)})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/ndmp/devices/<int:did>", methods=["DELETE"])
@login_required
@permission_required("system.settings")
def ndmp_device_delete(did):
    from core import ndmp
    ndmp.delete_device(did)
    return jsonify({"ok": True, "deleted": int(did)})


@api_bp.route("/ndmp/devices/<int:did>/probe", methods=["POST"])
@login_required
def ndmp_device_probe(did):
    from core import ndmp
    try:
        return jsonify(ndmp.probe_device(did))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/ndmp/backup", methods=["POST"])
@login_required
@permission_required("backup.task.run")
def ndmp_backup():
    from core import ndmp
    d = request.get_json(force=True, silent=True) or {}
    try:
        res = ndmp.run_backup(
            int(d.get("device_id") or 0),
            [str(x).strip() for x in (d.get("paths") or []) if str(x).strip()],
            backup_type=str(d.get("backup_type") or "full"),
            ssh_host=d.get("ssh_host") or None,
            level=d.get("level"))
        return jsonify(res)
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/ndmp/restore", methods=["POST"])
@login_required
@permission_required("restore.run")
def ndmp_restore():
    from core import ndmp
    d = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(ndmp.run_restore(
            int(d.get("device_id") or 0),
            [str(x).strip() for x in (d.get("paths") or []) if str(x).strip()],
            target=str(d.get("restore_to") or ""),
            ssh_host=d.get("ssh_host") or None))
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/ndmp/jobs", methods=["GET"])
@login_required
def ndmp_jobs():
    from core import ndmp
    did = request.args.get("device_id", type=int)
    return jsonify({"ok": True, "items": ndmp.list_jobs(did)})
