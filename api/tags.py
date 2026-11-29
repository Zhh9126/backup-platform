# -*- coding: utf-8 -*-
"""标签管理 API（对标鼎甲 DBackup 6.3）。

- GET    /api/tags                     标签列表（含每类型实体数）
- POST   /api/tags                     新建标签 {name,color,note}
- PUT    /api/tags/<id>                改名/改色/备注
- DELETE /api/tags/<id>                删除（连带关联）
- POST   /api/tags/attach              打标签 {entity_type, ids[], tags[], replace?}
- POST   /api/tags/detach              解除标签 {entity_type, ids[], tags[]?}
- GET    /api/tags/entities            按标签取实体 {entity_type, tag}
- GET    /api/tags/stats               统计
"""
from flask import jsonify, request

from auth import permission_required
from core import tags
from . import api_bp


def _fail(msg, code=400):
    return jsonify({"ok": False, "error": str(msg)}), code


@api_bp.route("/tags", methods=["GET"])
@permission_required("backup.task.view")
def tags_list():
    return jsonify({"ok": True, "items": tags.list_tags()})


@api_bp.route("/tags", methods=["POST"])
@permission_required("backup.task.manage")
def tags_create():
    body = request.get_json(silent=True) or {}
    try:
        row = tags.create(body.get("name"), body.get("color") or "",
                          body.get("note") or "")
    except ValueError as exc:
        return _fail(str(exc))
    return jsonify({"ok": True, "tag": row}), 201


@api_bp.route("/tags/<int:tag_id>", methods=["PUT"])
@permission_required("backup.task.manage")
def tags_update(tag_id: int):
    body = request.get_json(silent=True) or {}
    try:
        row = tags.update(tag_id, body.get("name") or "", body.get("color") or "",
                          body.get("note"))
    except ValueError as exc:
        return _fail(str(exc))
    return jsonify({"ok": True, "tag": row})


@api_bp.route("/tags/<int:tag_id>", methods=["DELETE"])
@permission_required("backup.task.manage")
def tags_delete(tag_id: int):
    try:
        res = tags.delete(tag_id)
    except ValueError as exc:
        return _fail(str(exc), 404)
    return jsonify({"ok": True, "result": res})


@api_bp.route("/tags/attach", methods=["POST"])
@permission_required("backup.task.manage")
def tags_attach():
    body = request.get_json(silent=True) or {}
    try:
        res = tags.attach(body.get("entity_type") or "task",
                          body.get("ids") or [], body.get("tags") or [],
                          replace=bool(body.get("replace")))
    except ValueError as exc:
        return _fail(str(exc))
    return jsonify({"ok": True, "result": res, "message": "已打标签"})


@api_bp.route("/tags/detach", methods=["POST"])
@permission_required("backup.task.manage")
def tags_detach():
    body = request.get_json(silent=True) or {}
    try:
        res = tags.detach(body.get("entity_type") or "task",
                          body.get("ids") or [], body.get("tags") or [])
    except ValueError as exc:
        return _fail(str(exc))
    return jsonify({"ok": True, "result": res, "message": "已解除标签"})


@api_bp.route("/tags/entities", methods=["GET"])
@permission_required("backup.task.view")
def tags_entities():
    et = request.args.get("entity_type") or "task"
    name = request.args.get("tag") or ""
    try:
        ids = tags.entity_ids(et, name)
    except ValueError as exc:
        return _fail(str(exc))
    return jsonify({"ok": True, "entity_type": et, "tag": name, "ids": ids})


@api_bp.route("/tags/stats", methods=["GET"])
@permission_required("backup.task.view")
def tags_stats():
    return jsonify({"ok": True, "stats": tags.stats()})
