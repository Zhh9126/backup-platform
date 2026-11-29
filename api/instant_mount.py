# -*- coding: utf-8 -*-
"""副本即时挂载 API（CDM 即时恢复）。

- POST /api/instant-mount            挂载副本（{job_id|record_id|source, read_only}）
- GET  /api/instant-mount            挂载列表 / 状态
- GET  /api/instant-mount/<id>/browse 浏览挂载目录（页面用）
- DELETE /api/instant-mount/<id>     卸载（purge 默认 true，丢弃挂载期写入）
"""
import os

from flask import jsonify, request

from auth import permission_required
from core import instant_mount
from . import api_bp


def _fail(msg, code=400):
    return jsonify({"ok": False, "error": str(msg)}), code


@api_bp.route("/instant-mount", methods=["GET"])
@permission_required("backup.task.view")
def instant_mount_list():
    return jsonify({"ok": True, **instant_mount.status()})


@api_bp.route("/instant-mount", methods=["POST"])
@permission_required("restore.run")
def instant_mount_create():
    body = request.get_json(silent=True) or {}
    try:
        res = instant_mount.mount(
            source=str(body.get("source") or ""),
            job_id=int(body.get("job_id") or 0),
            record_id=int(body.get("record_id") or 0),
            read_only=bool(body.get("read_only", False)))
    except ValueError as exc:
        return _fail(str(exc))
    except PermissionError as exc:
        return _fail("挂载需要 root 权限运行平台服务：%s" % exc, 403)
    except Exception as exc:                    # noqa: BLE001
        return _fail("挂载失败: %s" % (str(exc) or type(exc).__name__), 500)
    return jsonify({"ok": True, "result": res, "message": res.get("message")}), 201


@api_bp.route("/instant-mount/<mount_id>", methods=["DELETE"])
@permission_required("restore.run")
def instant_mount_remove(mount_id: str):
    purge = request.args.get("purge", "1") not in ("0", "false", "no")
    try:
        res = instant_mount.unmount(mount_id, purge=purge)
    except ValueError as exc:
        return _fail(str(exc), 404)
    except Exception as exc:                    # noqa: BLE001
        return _fail("卸载失败: %s" % (str(exc) or type(exc).__name__), 500)
    return jsonify({"ok": True, "result": res, "message": res.get("message")})


@api_bp.route("/instant-mount/<mount_id>/browse", methods=["GET"])
@permission_required("backup.task.view")
def instant_mount_browse(mount_id: str):
    rows = instant_mount.list_mounts()
    row = next((m for m in rows if m.get("mount_id") == mount_id), None)
    if not row:
        return _fail("挂载不存在", 404)
    sub = str(request.args.get("path") or "").strip().lstrip("/")
    root = row["mountpoint"]
    target = os.path.abspath(os.path.join(root, sub))
    if not (target == os.path.abspath(root) or
            target.startswith(os.path.abspath(root) + os.sep)):
        return _fail("路径越界")
    if not os.path.isdir(target):
        return _fail("目录不存在或挂载已失效: %s" % target, 404)
    items = []
    try:
        for e in sorted(os.scandir(target), key=lambda x: (not x.is_dir(), x.name)):
            try:
                st = e.stat(follow_symlinks=False)
                items.append({"name": e.name, "dir": e.is_dir(follow_symlinks=False),
                              "size": int(st.st_size), "mtime": int(st.st_mtime)})
            except OSError:
                continue
    except OSError as exc:
        return _fail("读取目录失败: %s" % exc, 500)
    return jsonify({"ok": True, "mount_id": mount_id, "path": sub,
                    "root": root, "items": items[:500]})
