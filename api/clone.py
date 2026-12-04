# -*- coding: utf-8 -*-
"""
克隆服务 API：克隆申请 / 审批 / 驳回 / 销毁 / 到期，以及查询。

路由前缀: /api/clone（通过共享 api_bp 注册）
- POST /api/clone                      申请克隆
- GET  /api/clone                      列表
- GET  /api/clone/<id>                详情
- POST /api/clone/<id>/approve        审批通过（拉起 VDB）
- POST /api/clone/<id>/reject         驳回
- POST /api/clone/<id>/destroy        手动销毁
- POST /api/clone/<id>/expire         到期自动销毁（scheduler 调用）
"""
import time
import threading

from flask import request, jsonify

import core.db as db
import core.clone_service as clone_mod
from auth import login_required, permission_required, verify_code_gate, current_operator
from . import api_bp

_service = clone_mod.clone_service


@api_bp.route("/clone", methods=["GET"])
@login_required
def api_list_clones():
    return jsonify(_service.list_clones())


def _preflight_token(rid, host, mode, port, bucket) -> str:
    """预检票据（无状态）：同一份参数在 ~10 分钟内可复用，提交时不再复检。"""
    import hashlib
    raw = "|".join([str(rid), str(host or ""), str(mode or ""), str(port or ""), str(bucket)])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@api_bp.route("/clone/preflight", methods=["POST"])
@login_required
def api_clone_preflight():
    """只读克隆预检：不创建申请、不拉起 VDB，返回逐项检查结论。

    供页面在提交克隆前展示「源产物 / 目标端口 / 磁盘余量 / 凭据 /
    安全隔离态」检查结果，避免拉起半成品 VDB 后才发现失败。
    """
    from core import models
    from core.clone_preflight import preflight
    data = request.get_json(silent=True) or {}
    rid = data.get("source_record_id")
    if not rid:
        return jsonify({"ok": False, "error": "source_record_id 必填"}), 400
    try:
        rec = models.get_record(int(rid))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "source_record_id 非法"}), 400
    if not rec:
        return jsonify({"ok": False, "error": "源备份记录不存在"}), 404
    host = data.get("target_host") or "127.0.0.1"
    mode = data.get("clone_mode") or "logical"
    port = data.get("target_port") or None
    out = preflight(rec, target_host=host, target_port=port,
                    target_password=data.get("target_password") or "",
                    note=data.get("note") or "", clone_mode=mode)
    # 回一个短票据：前端提交克隆时带上，后端据此跳过重复预检（省几十秒等待）
    bucket = int(time.time() // 300)
    out["preflight_token"] = _preflight_token(rid, host, mode, port, bucket)
    return jsonify(out)


def _token_fresh(data: dict, rid) -> bool:
    """前端带来的预检票据是否仍然有效（当前或上一个 5 分钟窗口）。"""
    token = str(data.get("preflight_token") or "").strip()
    if not token or not rid:
        return False
    host = data.get("target_host") or "127.0.0.1"
    mode = data.get("clone_mode") or "logical"
    port = data.get("target_port") or None
    now = int(time.time() // 300)
    for b in (now, now - 1):
        if _preflight_token(rid, host, mode, port, b) == token:
            return True
    return False


@api_bp.route("/clone", methods=["POST"])
@login_required
def api_request_clone():
    data = request.get_json(silent=True) or {}
    source_record_id = data.get("source_record_id")
    task_id = data.get("task_id")
    target_env = data.get("target_env")
    # 申请人默认取当前登录用户（此前一律落 anonymous，事后无法追溯）
    requested_by = data.get("requested_by") or current_operator()
    if not source_record_id and not task_id:
        return jsonify({"error": "请指定克隆来源：备份记录（source_record_id）"
                                 "或数据库任务（task_id，直连克隆）"}), 400
    if not target_env:
        return jsonify({"error": "target_env 必填"}), 400
    try:
        req = _service.request_clone(
            (int(source_record_id) if source_record_id else None),
            target_env, requested_by,
            note=data.get("note", ""), itsm_system=data.get("itsm_system"),
            target_host=data.get("target_host") or "127.0.0.1",
            target_password=data.get("target_password") or "",
            clone_mode=data.get("clone_mode") or "logical",
            live_source_db=data.get("live_source_db") or "",
            purpose=data.get("purpose") or "test",
            # 整实例克隆的库白名单（留空=归档内全部库；库多时强烈建议指定）
            databases=data.get("databases") or None,
            # 直连克隆：源=数据库任务，平台先做即时快照再拉起 VDB
            task_id=(int(task_id) if task_id else None),
            # 纳管主机直选：主机名/密码都由平台解析，前端不用手打也不用填密码
            target_host_id=(int(data["target_host_id"])
                            if data.get("target_host_id") else None),
            # 页面刚做过预检 → 提交时跳过复检（否则按钮要干等几十秒）
            skip_preflight=_token_fresh(data, source_record_id))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "id": req["id"], "request": req}), 201


@api_bp.route("/clone/<int:request_id>", methods=["GET"])
@login_required
def api_get_clone(request_id):
    req = _service.get_clone(request_id)
    if not req:
        return jsonify({"error": "克隆请求不存在"}), 404
    return jsonify(req)


@api_bp.route("/clone/<int:request_id>/log", methods=["GET"])
@login_required
def api_clone_log(request_id):
    """克隆执行日志：逐步动作（申请 → 即时快照 → 拉起 → 就绪/失败）。

    日志落盘在 ``BACKUP_ROOT/clone_logs/<id>.log``，进程重启不丢；
    老请求没有文件时回退到 note（响应里的 source 字段标明来源）。
    """
    from core import clone_service as _cs
    from core import models as _models
    req = _models.get_clone_request(request_id, include_secret=False)
    if not req:
        return jsonify({"error": "克隆请求不存在: %s" % request_id}), 404
    try:
        data = _cs.read_clone_log(request_id)
    except Exception as e:                      # noqa: BLE001
        return jsonify({"error": "读取克隆日志失败: %s" % str(e)[:200]}), 500
    data.update({
        "status": req.get("status"),
        "target_host": req.get("target_host"),
        "target_env": req.get("target_env"),
        "source_record_id": req.get("source_record_id"),
        "note": req.get("note") or "",
    })
    return jsonify(data)


@api_bp.route("/clone/<int:request_id>/diagnose", methods=["GET"])
@login_required
def api_clone_diagnose(request_id):
    """克隆失败诊断：失败原因 + 平台日志 + 处置建议（**逐条可查，不再只有一句徽章**）。

    现场反馈（2026-12-01）：「克隆服务拉起失败，而且没有日志，不能详细分析问题」。
    这里把三处证据一次给全：
      1. ``reason``：落库的失败原因（克隆请求 note 里最后一条「拉起失败: ...」）；
      2. ``logs``：system_logs 里与该请求相关的平台日志（source=clone 等）；
      3. ``hints``：按失败原因匹配的可执行处置建议（零安装/端口/产物/权限）。
    """
    import core.db as _db
    from core import models as _models
    req = _models.get_clone_request(request_id, include_secret=False)
    if not req:
        return jsonify({"error": "克隆请求不存在"}), 404
    note = str(req.get("note") or "")
    reason = ""
    for line in [x.strip() for x in note.splitlines() if x.strip()]:
        if "拉起失败" in line or "失败" in line:
            reason = line
    logs = []
    try:
        for r in _db.query(
                "SELECT ts, level, source, message FROM system_logs "
                "WHERE (source IN ('clone','engine.oracle','engine.mysql',"
                "'engine.postgresql','engine.dameng','engine.kingbase') "
                "AND message LIKE ?) OR message LIKE ? "
                "ORDER BY id DESC LIMIT 60",
                ("%请求 %s%%" % request_id, "%clone%s%" % request_id)):
            logs.append({"ts": r.get("ts"), "level": r.get("level"),
                         "source": r.get("source"), "message": r.get("message")})
    except Exception as exc:  # noqa: BLE001
        logs = [{"ts": "", "level": "WARN", "source": "diagnose",
                 "message": "日志查询失败：%s" % str(exc)[:200]}]
    text = (reason + " " + note).lower()
    hints = []
    if "客户端不可用" in reason or "不可用，无法执行" in reason:
        hints.append("该库型的客户端只在数据库服务器上（平台零安装）："
                     "把「目标主机」改成数据库服务器地址走 SSH 通道，"
                     "平台会用服务器自带的 impdp/mysqldump 等工具执行。")
    if "拒绝" in text or "refused" in text or "1045" in text or "ora-01017" in text:
        hints.append("目标实例拒绝连接：核对目标主机/端口、服务名（Oracle 是 service，"
                     "MySQL 是库名）与口令；目标库口令留空会沿用源任务口令。")
    if "物理" in reason or "tar" in text:
        hints.append("物理备份归档不支持逻辑克隆：改用「数据恢复」的物理恢复通道，"
                     "或对同库的逻辑备份记录发起克隆。")
    if "不支持" in reason and "克隆" in reason:
        hints.append("该克隆模式与库型组合未实现：Oracle 用 schema 模式、"
                     "MySQL 用 snapshot、PostgreSQL 用 template，其余库型走逻辑导入。")
    if "产物" in reason or "不存在" in reason:
        hints.append("备份产物被清理或迁移：到「备份记录」确认产物仍在，"
                     "或重新执行一次备份后再克隆。")
    if not hints:
        hints.append("按下方平台日志定位：优先看最后一条 ERROR 的库型与工具名，"
                     "再核对目标主机通道（SSH/Agent）与目标实例连通性。")
    return jsonify({
        "id": request_id,
        "status": req.get("status"),
        "source_record_id": req.get("source_record_id"),
        "source_db_type": req.get("source_db_type"),
        "target_host": req.get("target_host"),
        "target_env": req.get("target_env"),
        "reason": reason or note or "无失败记录（可能仍在拉起中）",
        "note": note,
        "logs": logs,
        "hints": hints,
        "log_paths": {"operations": "/logs?source=clone", "system": "/logs"},
    })


@api_bp.route("/clone/<int:request_id>/approve", methods=["POST"])
@login_required
def api_approve_clone(request_id):
    body = request.get_json(silent=True) or {}
    try:
        req = _service.approve_clone(request_id, approved_by=body.get("approved_by") or "admin")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        # 克隆失败是**业务结果**（不支持的库型/拉起失败），不是服务器故障：
        # 此前冒泡成 500「未处理异常」，现场只看到一坨堆栈，看不出真实原因。
        msg = str(e) or type(e).__name__
        try:
            import core.db as _db
            _db.add_log("WARNING", "clone",
                        "克隆审批执行失败 request=%s: %s" % (request_id, msg))
        except Exception:
            pass
        return jsonify({"error": msg, "error_type": type(e).__name__,
                        "hint": "克隆拉起失败原因见 error 字段（详见克隆详情备注）"}), 400
    return jsonify({"ok": True, "request": req})


@api_bp.route("/clone/<int:request_id>/reject", methods=["POST"])
@login_required
def api_reject_clone(request_id):
    body = request.get_json(silent=True) or {}
    try:
        req = _service.reject_clone(request_id, by=body.get("by") or "admin")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        msg = str(e) or type(e).__name__
        return jsonify({"error": msg, "error_type": type(e).__name__}), 400
    return jsonify({"ok": True, "request": req})


@api_bp.route("/clone/<int:request_id>/restore-to-host", methods=["POST"])
@login_required
@permission_required("restore.run")
def api_clone_restore_to_host(request_id):
    """把克隆对应的备份数据恢复到目标主机（支持异机）。

    Body::

        {
          "target_host_id": 2,              // 纳管主机（与 target_host 二选一）
          "target_host": "192.168.220.171", // 手工填写异机地址
          "target_port": 3306,
          "target_host_user": "root",
          "target_host_password": "...",
          "target_db": "orders_restore",    // 留空=原位覆盖源库，需 confirm_same_db
          "tables": ["t1","t2"],            // 可选：仅部分表
          "overwrite": "always"             // 可选（if_newer/always/never）
        }

    为什么要走克隆页：用户在这里已经"看得到数据和连接"，决定把它转成正式库
    或落到另一台机器时，不应再去恢复页重新找一遍备份记录。
    """
    req = _service.get_clone(request_id)
    if not req:
        return jsonify({"error": "克隆请求不存在"}), 404
    if str(req.get("status")) != "ready":
        return jsonify({"error": "克隆当前状态为 %s，只有就绪（ready）的克隆才能"
                                 "恢复到目标主机" % req.get("status")}), 400
    record_id = req.get("source_record_id")
    if not record_id:
        return jsonify({"error": "该克隆没有关联的备份记录，无法恢复"}), 400

    data = request.get_json(force=True, silent=True) or {}
    target_host_id = data.get("target_host_id")
    target_host = (data.get("target_host") or "").strip()
    if not target_host_id and not target_host:
        return jsonify({"error": "请指定目标主机：target_host_id（纳管主机）"
                                 "或 target_host（手工填写异机地址）"}), 400
    target_db = (data.get("target_db") or "").strip()
    confirm_same_db = str(data.get("confirm_same_db") or "").lower() in (
        "1", "true", "yes", "on")
    if not target_db and not confirm_same_db:
        return jsonify({
            "error": "目标库不能为空。留空表示原位覆盖源库，需显式确认"
                     "（confirm_same_db=true）",
            "same_db_requires_confirm": True}), 400

    restore_options = {}
    if data.get("overwrite"):
        restore_options["overwrite"] = str(data["overwrite"]).strip()
    tables = data.get("tables")
    if isinstance(tables, str):
        tables = [t.strip() for t in tables.replace("\n", ",").split(",") if t.strip()]

    payload = {
        "clone_id": int(request_id),
        "record_id": int(record_id),
        "target_host_id": target_host_id,
        "target_host": target_host or None,
        "target_port": data.get("target_port"),
        "target_db": target_db or None,
        "target_host_user": (data.get("target_host_user") or "").strip() or None,
        "target_host_password": data.get("target_host_password") or None,
        "tables": tables or None,
        "operator": current_operator(),
        "confirm_same_db": confirm_same_db,
        "restore_options": restore_options or None,
    }
    try:
        from core import scheduler as _sched
        res = _sched.run_restore_now(
            payload["record_id"],
            target_host_id=payload.get("target_host_id"),
            target_host=payload.get("target_host"),
            target_db=payload.get("target_db"),
            target_port=payload.get("target_port"),
            target_host_user=payload.get("target_host_user"),
            target_host_password=payload.get("target_host_password"),
            tables=payload.get("tables"),
            operator=payload.get("operator"),
            confirm_same_db=bool(payload.get("confirm_same_db")),
            restore_options=payload.get("restore_options") or None,
        )
    except Exception as exc:      # noqa: BLE001
        # 预检拦截/勒索门/业务校验：把结构化原因原样透出，前端提示可操作
        report = getattr(exc, "report", None)
        db.add_log("ERROR", "clone",
                   "克隆 %s 异机恢复失败: %s"
                   % (request_id, (str(exc) or type(exc).__name__)[:300]))
        body = {"ok": False, "error": str(exc) or type(exc).__name__,
                "clone_id": int(request_id)}
        if report:
            body["precheck"] = report
        return jsonify(body), 400
    if not res:
        return jsonify({"ok": False, "error": "备份记录不存在"}), 404
    db.add_log("INFO", "clone",
               "克隆 %s 异机恢复完成：记录 %s → %s/%s（记录 %s）"
               % (request_id, record_id,
                  target_host or ("host_id=%s" % target_host_id),
                  target_db or "(原位覆盖)", res.get("id")))
    return jsonify({
        "ok": True, "clone_id": int(request_id),
        "record_id": int(record_id),
        "restore": res,
        "message": res.get("message") or "恢复到目标主机完成",
        "restore_url": "/restore-records",
    }), 201


@api_bp.route("/clone/<int:request_id>/destroy", methods=["POST"])
@login_required
def api_destroy_clone(request_id):
    try:
        req = _service.destroy_clone(request_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "request": req})


@api_bp.route("/clone/<int:request_id>/takeover-check", methods=["POST"])
@login_required
def api_clone_takeover_check(request_id):
    """应急接管就绪检查（B3）：验证 ready 克隆库可否临时承载业务。"""
    from flask import session as _sess
    operator = ( (_sess.get("user") or {}).get("username") or "unknown")
    try:
        res = _service.takeover_check(request_id, operator=operator)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": res.get("ok"), **res})


@api_bp.route("/clone/<int:request_id>/measure", methods=["POST"])
@login_required
def api_clone_measure(request_id):
    """实测克隆件（目标库）数据量并回写。

    对标国际先进克隆服务的克隆件容量视图：交付后随时能回答
    「这个克隆件到底多大、数据在哪个口径下量出来的」。
    """
    try:
        row = _service.measure_clone_size(request_id)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": "实测失败: %s" % str(e)[:200]}), 500
    return jsonify({"ok": True, "clone": row,
                    "message": "已实测：%s" % (row.get("data_size_human") or "-")})


@api_bp.route("/clone/<int:request_id>/verify", methods=["POST"])
@login_required
def api_verify_clone(request_id):
    """就绪克隆连接校验：探活 + 统计表数量。"""
    try:
        res = _service.verify_clone(request_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(res)


@api_bp.route("/clone/<int:request_id>/expire", methods=["POST"])
@login_required
def api_expire_clone(request_id):
    try:
        req = _service.expire_clone(request_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "request": req})


# ------------------------- VDB 快照（时间点 / 回滚 / 再克隆） -------------------------
@api_bp.route("/clone/<int:request_id>/snapshots", methods=["GET"])
@login_required
def api_list_vdb_snapshots(request_id):
    if not _service.get_clone(request_id):
        return jsonify({"error": "克隆请求不存在"}), 404
    return jsonify(_service.list_snapshots(request_id))


@api_bp.route("/clone/<int:request_id>/snapshots", methods=["POST"])
@login_required
def api_create_vdb_snapshot(request_id):
    """创建 VDB 快照。

    body.kind：``auto``（默认，优先原生产物）/ ``native``（标准备份产物，
    含 DDL）/ ``logical``（数据级 JSON）。
    """
    body = request.get_json(silent=True) or {}
    try:
        snap = _service.create_snapshot(
            request_id, name=body.get("name") or "",
            created_by=body.get("created_by") or "",
            kind=body.get("kind") or "auto")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "snapshot": snap}), 201


@api_bp.route("/clone/<int:request_id>/snapshots/purge", methods=["POST"])
@login_required
def api_purge_vdb_snapshot_files(request_id):
    """清理该克隆下**已删除/已过期**快照遗留的产物文件（磁盘治理）。"""
    body = request.get_json(silent=True) or {}
    try:
        res = _service.purge_orphan_snapshots(dry_run=bool(body.get("dry_run")))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(res)


@api_bp.route("/clone/<int:request_id>/snapshots/<int:snapshot_id>/rollback",
              methods=["POST"])
@login_required
def api_rollback_vdb_snapshot(request_id, snapshot_id):
    body = request.get_json(silent=True) or {}
    gate = verify_code_gate(body)
    if gate:
        return jsonify(gate[0]), gate[1]
    try:
        res = _service.rollback_snapshot(
            request_id, snapshot_id,
            drop_new_tables=bool(body.get("drop_new_tables", True)),
            operator=body.get("operator") or "")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, **res})


@api_bp.route("/clone/<int:request_id>/snapshots/<int:snapshot_id>/reclone",
              methods=["POST"])
@login_required
def api_reclone_vdb_snapshot(request_id, snapshot_id):
    body = request.get_json(silent=True) or {}
    try:
        res = _service.reclone_snapshot(
            request_id, snapshot_id,
            target_env=body.get("target_env") or "",
            requested_by=body.get("requested_by") or "",
            operator=body.get("operator") or "")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(res), 201


@api_bp.route("/clone/<int:request_id>/snapshots/<int:snapshot_id>",
              methods=["DELETE"])
@login_required
def api_delete_vdb_snapshot(request_id, snapshot_id):
    """删除快照。``purge=true`` 时连同产物文件物理清理（默认仅软删）。"""
    body = request.get_json(silent=True) or {}
    try:
        res = _service.delete_snapshot(
            request_id, snapshot_id, operator=body.get("operator") or "",
            purge=bool(body.get("purge")))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(res)


@api_bp.get("/clone/capabilities")
@login_required
def api_clone_capabilities():
    from core.clone_backends import capabilities
    return jsonify({"items": capabilities()})
