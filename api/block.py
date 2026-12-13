# -*- coding: utf-8 -*-
"""块级备份 API：插件清单/启停、作业列表、差异对比、恢复、存储统计。

块级能力本身在 ``core.block_backup``（分块/去重/增量/校验）与
``core.block_plugins``（文件 / OS / 虚拟机三类插件）。这里只做 HTTP 编排：
长任务放后台线程，接口立即返回作业 id，前端轮询作业状态。
"""
import threading

from flask import jsonify, request

from auth import permission_required
from core import block_backup, block_plugins
from . import api_bp


def _fail(msg, code=400):
    return jsonify({"ok": False, "error": str(msg)}), code


def _list(value):
    if isinstance(value, list):
        return [str(x) for x in value if str(x).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


# ---------------------------------------------------------------- 插件
@api_bp.route("/block/plugins", methods=["GET"])
@permission_required("backup.task.view")
def block_plugins_list():
    return jsonify({"ok": True, "items": block_plugins.catalog()})


@api_bp.route("/block/plugins/<plugin_id>", methods=["PUT"])
@permission_required("backup.task.manage")
def block_plugin_toggle(plugin_id: str):
    body = request.get_json(silent=True) or {}
    if "enabled" not in body:
        return _fail("缺少 enabled 字段")
    if not block_plugins.get(plugin_id):
        return _fail("插件不存在: %s" % plugin_id, 404)
    res = block_plugins.set_enabled(plugin_id, bool(body.get("enabled")))
    return jsonify({"ok": True, **res})


# ---------------------------------------------------------------- 作业
@api_bp.route("/block/jobs", methods=["GET"])
@permission_required("backup.task.view")
def block_jobs_list():
    scope = str(request.args.get("scope") or "").strip().lower()
    limit = request.args.get("limit", 50, type=int) or 50
    # 僵尸 running 自愈：进程被杀后作业不再有心跳，列表时按心跳判死并给原因
    try:
        block_backup.reap_stale_running()
    except Exception:                       # noqa: BLE001
        pass
    return jsonify({"ok": True, "items": block_backup.list_jobs(scope or None,
                                                               limit=limit)})


@api_bp.route("/block/jobs/<int:job_id>", methods=["DELETE"])
@permission_required("backup.task.manage")
def block_job_delete(job_id: int):
    """删除一条块级作业台账（不删已入库的块，块被多个作业共享）。"""
    force = str(request.args.get("force") or "").lower() in ("1", "true", "yes")
    try:
        return jsonify({"ok": True, **block_backup.delete_job(job_id, force=force)})
    except ValueError as exc:
        return _fail(str(exc))
    except Exception as exc:                # noqa: BLE001
        return _fail("删除失败: %s" % (str(exc) or type(exc).__name__), 500)


@api_bp.route("/block/jobs/<int:job_id>/log", methods=["GET"])
@permission_required("backup.task.view")
def block_job_log(job_id: int):
    """查看块级作业的详细日志（操作日志 + 进度 + 失败原因）。"""
    from core import oplog
    job = block_backup.get_job(job_id)
    if not job:
        return _fail("作业不存在", 404)
    path = str(job.get("log_path") or "")
    text = oplog.read_path(path) if path else ""
    if not text:
        text = ("该作业没有操作日志文件（可能是旧版本创建）。\n"
                "作业现场：状态=%s；消息=%s；失败原因=%s\n"
                "进度：%s/%s 个成员，%s，当前 %s\n"
                % (job.get("status"), job.get("message") or "-",
                   job.get("error_detail") or "-",
                   job.get("progress_members") or 0,
                   job.get("member_count") or 0,
                   job.get("progress_bytes") or 0,
                   job.get("current_member") or "-"))
    return jsonify({"ok": True, "id": job_id, "log_path": path, "text": text,
                    "status": job.get("status"),
                    "message": job.get("message") or "",
                    "error_detail": job.get("error_detail") or "",
                    "progress_members": int(job.get("progress_members") or 0),
                    "member_count": int(job.get("member_count") or 0),
                    "progress_bytes": int(job.get("progress_bytes") or 0)})


@api_bp.route("/block/jobs/<int:job_id>", methods=["GET"])
@permission_required("backup.task.view")
def block_job_detail(job_id: int):
    job = block_backup.get_job(job_id)
    if not job:
        return _fail("作业不存在", 404)
    if request.args.get("include_members") not in ("1", "true", "yes"):
        job.pop("members", None)
    return jsonify({"ok": True, "job": job})


# ---------------------------------------------------------------- 备份
@api_bp.route("/block/backup", methods=["POST"])
@permission_required("backup.task.manage")
def block_backup_run():
    body = request.get_json(silent=True) or {}
    plugin_id = str(body.get("plugin") or "").strip().lower()
    scope = str(body.get("scope") or "").strip().lower()
    plugin = block_plugins.get(plugin_id) if plugin_id else block_plugins.for_scope(scope)
    if not plugin:
        return _fail("必须指定 plugin（block_file/block_os/block_vm）或合法 scope")
    sources = _list(body.get("sources") or body.get("block_sources"))
    if not sources:
        return _fail("缺少备份源 sources")
    missing = [s for s in sources if not __import__("os").path.exists(s)]
    if missing:
        return _fail("备份源不存在: %s" % ", ".join(missing[:3]))
    task = {"name": str(body.get("name") or plugin.scope),
            "db_type": plugin.scope,
            "extra_options": {"block_sources": sources,
                              "block_excludes": _list(body.get("excludes")),
                              "chunk_opts": body.get("chunk_opts") or None}}
    backup_type = str(body.get("backup_type") or "full").strip().lower()
    parent = body.get("parent_id")
    result = {}

    def _worker():
        try:
            result.update(plugin.run(task, backup_type=backup_type,
                                     parent_job=int(parent) if parent else None))
        except Exception as exc:            # noqa: BLE001
            result.update({"ok": False, "status": "failed",
                           "message": "块级备份失败: %s" % (str(exc) or type(exc).__name__)})

    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    th.join(1.0)          # 小数据量常常立即完成，顺手带上结果
    if result:
        return jsonify({"ok": bool(result.get("ok")), "result": result,
                        "message": result.get("message")}), (
            200 if result.get("ok") else 500)
    return jsonify({"ok": True, "status": "running", "plugin": plugin.id,
                    "sources": sources,
                    "message": "块级备份已提交，后台执行中"}), 202


# ---------------------------------------------------------------- 恢复
@api_bp.route("/block/restore", methods=["POST"])
@permission_required("restore.run")
def block_restore_run():
    body = request.get_json(silent=True) or {}
    try:
        job_id = int(body.get("job_id") or 0)
    except (TypeError, ValueError):
        return _fail("job_id 必须是整数")
    if not job_id:
        return _fail("缺少 job_id")
    target = str(body.get("target_root") or "").strip()
    verify = bool(body.get("verify", True))
    try:
        res = block_backup.restore(job_id, target_root=target, verify=verify,
                                   allow_device_write=bool(body.get("allow_device_write")))
    except Exception as exc:                # noqa: BLE001
        return _fail("块级恢复失败: %s" % (str(exc) or type(exc).__name__), 500)
    return jsonify({"ok": bool(res.get("ok")), "result": res,
                    "message": res.get("message")}), (200 if res.get("ok") else 500)


# ---------------------------------------------------------------- 差异 / 统计
@api_bp.route("/block/diff", methods=["GET"])
@permission_required("backup.task.view")
def block_diff():
    try:
        a = int(request.args.get("a") or 0)
        b = int(request.args.get("b") or 0)
    except (TypeError, ValueError):
        return _fail("a / b 必须是作业 id")
    if not a or not b:
        return _fail("缺少 a / b")
    try:
        return jsonify({"ok": True, "diff": block_backup.diff(a, b)})
    except Exception as exc:                # noqa: BLE001
        return _fail(str(exc))


@api_bp.route("/block/stats", methods=["GET"])
@permission_required("backup.task.view")
def block_stats():
    store = str(request.args.get("store_root") or "")
    return jsonify({"ok": True, "stats": block_backup.stats(store)})
