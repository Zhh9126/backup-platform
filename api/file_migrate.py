# -*- coding: utf-8 -*-
"""文件级数据迁移 API（「数据迁移 → 文件迁移」）。

- GET    /api/file-migrate/jobs            作业列表
- POST   /api/file-migrate/jobs            新建作业
- PUT    /api/file-migrate/jobs/<id>       更新作业
- DELETE /api/file-migrate/jobs/<id>       删除作业（含记录）
- POST   /api/file-migrate/jobs/<id>/run   立即执行（后台线程，返回记录 id 供轮询）
- GET    /api/file-migrate/records         执行记录（?job_id=）
- GET    /api/file-migrate/hosts           可选主机（本机 / SSH 纳管 / Agent）
"""
from __future__ import annotations

import threading

from flask import jsonify, request

from auth import login_required
from core import file_migrate
from . import api_bp

_RUNNING = {}                       # job_id -> thread 存活标记（防同一作业并发跑）
_LOCK = threading.Lock()


@api_bp.route("/file-migrate/hosts", methods=["GET"])
@login_required
def api_fm_hosts():
    """迁移可选主机：本机 + SSH 纳管主机 + Agent 主机（引用带前缀）。"""
    items = [{"ref": "", "kind": "local", "name": "本机（平台服务器）",
              "hostname": "127.0.0.1", "channel": "本地"}]
    try:
        from core import ssh_hosts
        for h in ssh_hosts.list_hosts():
            items.append({"ref": "s:%s" % h.get("id"), "kind": "ssh",
                          "name": h.get("name") or h.get("hostname"),
                          "hostname": h.get("hostname"),
                          "os_type": h.get("os_type") or "linux",
                          "status": h.get("last_status") or "",
                          "channel": "SSH"})
    except Exception:                               # noqa: BLE001
        pass
    try:
        from core import agent_hosts
        for a in agent_hosts.list_hosts():
            if not a.get("enabled", 1):
                continue
            items.append({"ref": "a:%s" % a.get("id"), "kind": "agent",
                          "name": a.get("name") or a.get("hostname"),
                          "hostname": a.get("hostname"),
                          "os_type": "", "status": a.get("last_status") or "",
                          "channel": "Agent"})
    except Exception:                               # noqa: BLE001
        pass
    return jsonify({"ok": True, "items": items, "total": len(items)})


@api_bp.route("/file-migrate/jobs", methods=["GET"])
@login_required
def api_fm_list():
    return jsonify({"ok": True, "items": file_migrate.list_jobs()})


@api_bp.route("/file-migrate/jobs", methods=["POST"])
@login_required
def api_fm_create():
    data = request.get_json(force=True, silent=True) or {}
    try:
        jid = file_migrate.create_job(data)
    except file_migrate.FileMigrateError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "id": jid}), 201


@api_bp.route("/file-migrate/jobs/<int:jid>", methods=["PUT"])
@login_required
def api_fm_update(jid):
    if not file_migrate.get_job(jid):
        return jsonify({"ok": False, "error": "作业不存在"}), 404
    data = request.get_json(force=True, silent=True) or {}
    try:
        file_migrate.update_job(jid, data)
    except file_migrate.FileMigrateError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True})


@api_bp.route("/file-migrate/jobs/<int:jid>", methods=["DELETE"])
@login_required
def api_fm_delete(jid):
    if not file_migrate.get_job(jid):
        return jsonify({"ok": False, "error": "作业不存在"}), 404
    if _RUNNING.get(jid):
        return jsonify({"ok": False,
                        "error": "作业正在执行，请等本轮结束再删除"}), 409
    file_migrate.delete_job(jid)
    return jsonify({"ok": True})


def _run_async(jid: int) -> None:
    try:
        file_migrate.run_job(jid)
    except Exception:                               # noqa: BLE001 失败已落库
        pass
    finally:
        with _LOCK:
            _RUNNING.pop(jid, None)


@api_bp.route("/file-migrate/jobs/<int:jid>/run", methods=["POST"])
@login_required
def api_fm_run(jid):
    job = file_migrate.get_job(jid)
    if not job:
        return jsonify({"ok": False, "error": "作业不存在"}), 404
    with _LOCK:
        if _RUNNING.get(jid):
            return jsonify({"ok": False, "error": "该作业正在执行，请稍后再试"}), 409
        _RUNNING[jid] = True
    t = threading.Thread(target=_run_async, args=(jid,), daemon=True)
    t.start()
    return jsonify({"ok": True, "accepted": True, "job_id": jid,
                    "message": "已提交执行，可在下方记录查看进度与校验结果"}), 202


@api_bp.route("/file-migrate/records", methods=["GET"])
@login_required
def api_fm_records():
    job_id = request.args.get("job_id", type=int) or 0
    limit = min(request.args.get("limit", type=int) or 50, 200)
    return jsonify({"ok": True, "items": file_migrate.list_records(job_id, limit)})
