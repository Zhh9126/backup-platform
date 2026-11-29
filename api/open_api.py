# -*- coding: utf-8 -*-
"""对外开放能力（Open API）：把**备份与恢复**以最简形式对接出去。

设计原则（对齐"配置不要太复杂"）：

* **一个地址 + 一个请求头**：``Authorization: Bearer <接入密钥>``，
  密钥直接用「接口对接中心 → 一键生成接入密钥」拿到（落 api_tokens 表，
  平台只存哈希），不要求第三方做 HMAC 签名、不需要 AppKey/Secret 对。
* **只有 6 个端点**，字段用最常见的名字（``task_id`` / ``backup_type`` /
  ``target_db``），返回统一 ``{"ok": true, ...}``，错误统一
  ``{"ok": false, "error": "..."}``。
* **能力开关**：备份/恢复分别可关（恢复默认关闭，避免第三方误触发覆盖）；
  关掉时返回 403 并说明是哪个开关。
* **异步触发 + 轮询**：备份走平台既有执行队列（``submit_task_now``，落库由
  任意实例认领，多实例安全）；恢复走后台线程（恢复本身是长任务）。
  两者都立即返回，第三方用 ``poll`` 字段给的地址查进度。

路由（前缀 ``/api``）：

==============================  ======  ==========================
``GET  /open/v1/ping``          连通性 返回平台版本与能力开关
``GET  /open/v1/tasks``         任务   id/名称/库型/模式/上次结果
``POST /open/v1/backup``        触发备份  {task_id | task_name, backup_type}
``GET  /open/v1/records/<id>``  备份状态 status/size/message
``POST /open/v1/restore``       触发恢复  {record_id, target_db, target_host...}
``GET  /open/v1/restores``      恢复状态  ?record_id=
==============================  ======  ==========================
"""
import threading

from flask import g, jsonify, request, session

import core.db as db
import core.models as models
from auth import login_required, permission_required, current_operator
from . import api_bp

PREFIX = "/open/v1"
#: 能力开关（system_config 键）：默认备份开、恢复关
CFG_ENABLED = "open_api_enabled"
CFG_BACKUP = "open_api_allow_backup"
CFG_RESTORE = "open_api_allow_restore"

_BACKUP_TYPES = ("full", "incremental")


def _cfg(key: str, default: str) -> str:
    try:
        v = db.get_system_config(key)
        return default if v in (None, "") else str(v)
    except Exception:      # noqa: BLE001
        return default


def _flags() -> dict:
    return {
        "enabled": _cfg(CFG_ENABLED, "1") == "1",
        "allow_backup": _cfg(CFG_BACKUP, "1") == "1",
        "allow_restore": _cfg(CFG_RESTORE, "0") == "1",
    }


def _err(msg: str, code: int = 400, **extra):
    body = {"ok": False, "error": msg}
    body.update(extra)
    return jsonify(body), code


def _require_token(allow_disabled: bool = False):
    """外部调用必须带接入密钥；也允许登录会话（页面「试一下」）。

    返回 ``(错误响应, None)`` 或 ``(None, 身份名)``。
    """
    ident = ""
    tok = getattr(g, "api_token", None)
    if isinstance(tok, dict) and tok.get("name"):
        ident = "token:%s" % tok["name"]
    elif session.get("user"):
        u = session.get("user")
        ident = "user:%s" % (u.get("username") if isinstance(u, dict) else u)
    if not ident:
        # 安全钩子通常已经拦了，这里兜底（例如直接单测调用）
        return _err("未授权：请在请求头带上 Authorization: Bearer <接入密钥>", 401), None
    if not allow_disabled and not _flags()["enabled"]:
        return _err("对外接口未启用：请在「接口对接中心 → 对外开放能力」中开启", 403), None
    return None, ident


def _task_brief(t: dict) -> dict:
    return {
        "task_id": t.get("id"), "name": t.get("name"),
        "db_type": t.get("db_type"),
        "backup_mode": t.get("backup_mode") or "logical",
        "enabled": bool(t.get("enabled")),
        "last_status": t.get("last_status"),
        "last_backup_at": t.get("last_backup_at"),
        "host": t.get("host"),
    }


def _record_brief(r: dict) -> dict:
    import os
    path = r.get("backup_path") or ""
    return {
        "record_id": r.get("id"), "task_id": r.get("task_id"),
        "task_name": r.get("task_name") or "",
        "db_type": r.get("db_type"),
        "backup_type": r.get("backup_type"),
        "status": r.get("status"),
        "size_bytes": r.get("size_bytes"),
        "started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
        "message": (r.get("message") or "")[:500],
        "download_ready": bool(path and os.path.isfile(path)),
    }


# --------------------------------------------------------------------------- #
# 连通性 / 任务
# --------------------------------------------------------------------------- #
@api_bp.route(PREFIX + "/ping", methods=["GET"])
def open_ping():
    bad, ident = _require_token(allow_disabled=True)
    if bad:
        return bad
    import time
    f = _flags()
    return jsonify({
        "ok": True, "platform": "AIDBM", "caller": ident,
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "capabilities": f,
        "docs": {
            "backup": "POST /api/open/v1/backup",
            "restore": "POST /api/open/v1/restore",
        },
    })


@api_bp.route(PREFIX + "/tasks", methods=["GET"])
def open_tasks():
    bad, _ident = _require_token()
    if bad:
        return bad
    keyword = (request.args.get("keyword") or "").strip()
    limit = min(int(request.args.get("limit") or 100), 500)
    rows = db.query("SELECT * FROM backup_tasks "
                    "ORDER BY id DESC LIMIT ?", (limit * 5,))
    items = [_task_brief(dict(r)) for r in rows]
    if keyword:
        kw = keyword.lower()
        items = [i for i in items if kw in str(i["name"]).lower()
                 or kw in str(i["db_type"]).lower()]
    return jsonify({"ok": True, "total": len(items), "items": items[:limit]})


# --------------------------------------------------------------------------- #
# 触发备份
# --------------------------------------------------------------------------- #
@api_bp.route(PREFIX + "/backup", methods=["POST"])
def open_backup():
    bad, ident = _require_token()
    if bad:
        return bad
    if not _flags()["allow_backup"]:
        return _err("备份能力已关闭：请在「接口对接中心 → 对外开放能力」中开启"
                    "「允许触发备份」", 403)
    body = request.get_json(silent=True) or {}
    task_id = body.get("task_id")
    name = (body.get("task_name") or body.get("name") or "").strip()
    if not task_id and name:
        row = db.query_one("SELECT id FROM backup_tasks WHERE name=? LIMIT 1",
                           (name,))
        task_id = (row or {}).get("id")
        if not task_id:
            return _err("未找到任务：%s" % name, 404)
    try:
        task_id = int(task_id)
    except (TypeError, ValueError):
        return _err("task_id 必填（也可传 task_name）", 400)
    if not models.get_task(task_id):
        return _err("任务不存在：%s" % task_id, 404)
    btype = (body.get("backup_type") or "full").strip().lower()
    if btype not in _BACKUP_TYPES:
        return _err("backup_type 只能是 %s" % " / ".join(_BACKUP_TYPES), 400)

    from core import scheduler
    rec = scheduler.submit_task_now(task_id, backup_type=btype, operator=ident)
    if not rec.get("accepted"):
        if rec.get("duplicate"):
            return _err("该任务已在执行队列中，请等待本次完成", 409,
                        task_id=task_id)
        if str(rec.get("status")) == "blocked":
            return _err("资源准入未通过：%s" % (rec.get("message") or "磁盘/内存不足"),
                        507, task_id=task_id)
        return _err(rec.get("error") or "提交失败", 404, task_id=task_id)
    # 注意：submit_task_now 是「落库队列 + 任意实例认领」，此刻备份记录还没生成
    # （记录在执行时创建），所以只能返回 task_id + 任务维度的轮询地址。
    db.add_log("INFO", "openapi", "%s 触发备份任务 %s（%s）queue=%s"
               % (ident, task_id, btype, rec.get("queue_id")))
    return jsonify({
        "ok": True, "accepted": True, "task_id": task_id,
        "backup_type": btype, "queue_id": rec.get("queue_id"),
        "poll": "/api/open/v1/records?task_id=%s&limit=1" % task_id,
        "message": "已进入执行队列（用 poll 地址查最近一次结果）",
    }), 202


@api_bp.route(PREFIX + "/records", methods=["GET"])
def open_records_by_task():
    """按任务查最近备份记录（备份是异步入队，这里才是正确轮询入口）。"""
    bad, _ident = _require_token()
    if bad:
        return bad
    task_id = request.args.get("task_id", type=int)
    limit = min(int(request.args.get("limit") or 5), 50)
    if not task_id:
        return _err("task_id 必填（也可用 /records/<记录id> 查单条）", 400)
    rows = db.query("SELECT * FROM backup_records WHERE task_id=? "
                    "ORDER BY id DESC LIMIT ?", (task_id, limit))
    items = [_record_brief(dict(r)) for r in rows]
    return jsonify({"ok": True, "task_id": task_id, "total": len(items),
                    "items": items})


@api_bp.route(PREFIX + "/records/<int:record_id>", methods=["GET"])
def open_record(record_id):
    bad, _ident = _require_token()
    if bad:
        return bad
    row = models.get_record(record_id)
    if not row:
        return _err("备份记录不存在：%s" % record_id, 404)
    return jsonify({"ok": True, "record": _record_brief(dict(row))})


# --------------------------------------------------------------------------- #
# 触发恢复
# --------------------------------------------------------------------------- #
def _restore_worker(payload: dict) -> None:
    """后台执行恢复（长任务）。失败原因由 run_restore_now 落到恢复记录里。"""
    try:
        from core import scheduler
        scheduler.run_restore_now(
            payload["record_id"],
            target_host_id=payload.get("target_host_id"),
            target_host=payload.get("target_host"),
            target_db=payload.get("target_db"),
            target_port=payload.get("target_port"),
            tables=payload.get("tables"),
            operator=payload.get("operator"),
            confirm_same_db=bool(payload.get("confirm_same_db")),
            restore_options=payload.get("restore_options") or None,
        )
    except Exception as exc:      # noqa: BLE001 - 线程内不允许冒泡
        db.add_log("ERROR", "openapi",
                   "外部触发的恢复失败 record=%s: %s"
                   % (payload.get("record_id"),
                      (str(exc) or type(exc).__name__)[:300]))


@api_bp.route(PREFIX + "/restore", methods=["POST"])
def open_restore():
    bad, ident = _require_token()
    if bad:
        return bad
    if not _flags()["allow_restore"]:
        return _err("恢复能力已关闭：请在「接口对接中心 → 对外开放能力」中开启"
                    "「允许触发恢复」（默认关闭，避免误覆盖生产库）", 403)
    body = request.get_json(silent=True) or {}
    try:
        record_id = int(body.get("record_id"))
    except (TypeError, ValueError):
        return _err("record_id 必填", 400)
    rec = models.get_record(record_id)
    if not rec:
        return _err("备份记录不存在：%s" % record_id, 404)
    if str(rec.get("status")) != "success":
        return _err("该备份记录状态为 %s，只有成功的记录才能恢复"
                    % rec.get("status"), 400)

    target_db = (body.get("target_db") or "").strip()
    confirm_same_db = str(body.get("confirm_same_db") or "").lower() in (
        "1", "true", "yes", "on")
    if not target_db and not confirm_same_db:
        return _err("target_db 必填；若要原位覆盖源库，请显式传 confirm_same_db=true",
                    400, same_db_requires_confirm=True)
    target_host_id = body.get("target_host_id")
    target_host = (body.get("target_host") or "").strip() or None
    if not target_host_id and not target_host and not confirm_same_db:
        # 不指定目标主机＝恢复到源库所在实例，属于高风险动作
        return _err("请指定 target_host_id（纳管主机）或 target_host，"
                    "或传 confirm_same_db=true 明确同意回到源实例", 400)

    restore_options = {}
    if body.get("overwrite"):
        restore_options["overwrite"] = str(body["overwrite"]).strip()
    tables = body.get("tables")
    if isinstance(tables, str):
        tables = [t.strip() for t in tables.replace("\n", ",").split(",")
                  if t.strip()]

    payload = {
        "record_id": record_id, "target_host_id": target_host_id,
        "target_host": target_host, "target_db": target_db or None,
        "target_port": body.get("target_port"), "tables": tables or None,
        "operator": ident, "confirm_same_db": confirm_same_db,
        "restore_options": restore_options or None,
    }
    threading.Thread(target=_restore_worker, args=(payload,), daemon=True,
                     name="openapi-restore-%s" % record_id).start()
    db.add_log("INFO", "openapi", "%s 触发恢复：记录 %s → %s/%s"
               % (ident, record_id, target_host or ("host_id=%s" % target_host_id),
                  target_db or "(原位覆盖)"))
    return jsonify({
        "ok": True, "accepted": True, "record_id": record_id,
        "target_db": target_db or None,
        "poll": "/api/open/v1/restores?record_id=%s" % record_id,
        "message": "已提交恢复（后台执行）；用 poll 地址查进度",
    }), 202


@api_bp.route(PREFIX + "/restores", methods=["GET"])
def open_restores():
    bad, _ident = _require_token()
    if bad:
        return bad
    record_id = request.args.get("record_id", type=int)
    limit = min(int(request.args.get("limit") or 5), 50)
    if record_id:
        rows = db.query(
            "SELECT * FROM restore_records WHERE record_id=? "
            "ORDER BY id DESC LIMIT ?", (record_id, limit))
    else:
        rows = db.query("SELECT * FROM restore_records ORDER BY id DESC LIMIT ?",
                        (limit,))
    items = [{
        "restore_id": r.get("id"), "record_id": r.get("record_id"),
        "status": r.get("status"), "target_db": r.get("target_db"),
        "target_host": r.get("target_host"),
        "started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
        "message": (r.get("message") or "")[:500],
    } for r in (dict(x) for x in rows)]
    return jsonify({"ok": True, "total": len(items), "items": items})


# --------------------------------------------------------------------------- #
# 页面侧：开关配置（登录态，不走外部令牌）
# --------------------------------------------------------------------------- #
@api_bp.route(PREFIX + "/config", methods=["GET"])
@login_required
def open_config_get():
    f = _flags()
    base = request.host_url.rstrip("/")
    return jsonify({
        "ok": True, **f, "base_url": base,
        "endpoints": [
            {"method": "GET", "path": PREFIX + "/ping", "desc": "连通性测试"},
            {"method": "GET", "path": PREFIX + "/tasks", "desc": "可执行任务列表"},
            {"method": "POST", "path": PREFIX + "/backup",
             "desc": "触发备份 {task_id, backup_type}"},
            {"method": "GET", "path": PREFIX + "/records",
             "desc": "按任务查最近备份结果 ?task_id="},
            {"method": "GET", "path": PREFIX + "/records/{id}",
             "desc": "查询单条备份结果"},
            {"method": "POST", "path": PREFIX + "/restore",
             "desc": "触发恢复 {record_id, target_db, target_host…}"},
            {"method": "GET", "path": PREFIX + "/restores",
             "desc": "查询恢复进度 ?record_id="},
        ],
        "has_token": any(not t.get("revoked") for t in models.list_api_tokens()),
    })


@api_bp.route(PREFIX + "/config", methods=["POST"])
@login_required
@permission_required("security.manage")
def open_config_set():
    body = request.get_json(silent=True) or {}
    keys = {
        CFG_ENABLED: "enabled", CFG_BACKUP: "allow_backup",
        CFG_RESTORE: "allow_restore",
    }
    saved = []
    for cfg_key, field in keys.items():
        if field not in body:
            continue
        v = "1" if str(body[field]).strip().lower() in (
            "1", "true", "on", "yes") else "0"
        db.set_system_config(cfg_key, v)
        saved.append(field)
    db.add_log("INFO", "openapi", "%s 修改对外能力开关：%s"
               % (current_operator(), ", ".join(saved) or "(无)"))
    return jsonify({"ok": True, "saved": saved, **_flags()})
