# -*- coding: utf-8 -*-
"""数据恢复 API。"""
from flask import request, jsonify

import core.db as db
from auth import login_required, verify_code_gate, permission_required
from core import models, scheduler
from core.ransomware_guard import RansomwareBlocked
from . import api_bp


@api_bp.route("/restores", methods=["GET"])
@login_required
def list_restores():
    keyword = request.args.get("keyword", type=str)
    category = (request.args.get("category") or "").strip().lower()
    db_types = None
    if category:
        from core import recovery_catalog
        db_types = recovery_catalog.types_for_category(category)
        if not db_types:
            return jsonify([])
    rows = models.list_restores(limit=200, keyword=keyword, db_types=db_types)
    # 统一恢复记录目录（2026-12-04 用户要求）：操作系统备份页的记录表已收敛到
    # 「备份记录」页，其恢复作业（os_backup_records.kind='restore'）不写 restore_records，
    # 若不并进来这些恢复轨迹就再也查不到。异源行带 is_unified/source，前端降级渲染。
    source = (request.args.get("source") or "").strip().lower()
    if source in ("", "all", "os") and not category:
        from core import records_union
        rows = rows + records_union.list_os_restores(keyword=keyword)
        rows.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    return jsonify(rows)


@api_bp.route("/records/enriched", methods=["GET"])
@login_required
def list_records_enriched():
    """返回带任务/主机信息的备份记录（供恢复页面下拉使用）。"""
    rows = models.list_records(limit=500)
    enriched = []
    for r in rows:
        enriched.append({
                "id": r["id"],
                "task_id": r["task_id"],
                "task_name": r.get("task_name", "-"),
                # 展示用业务系统标签（R2 已在 models 层计算），前端只读它
                "biz_label": r.get("biz_label", "-"),
                "host_ip": r.get("host_ip", "-"),
                "db_type": r.get("db_type"),
                "db_type_display": r.get("db_type_display"),
                "backup_type": r.get("backup_type"),
                "backup_type_display": r.get("backup_type_display"),
                "source_host": r.get("host_ip", ""),
                "source_port": "",
                "source_db": "",
                "status": r.get("status"),
                "started_at": r.get("started_at"),
                "size_bytes": r.get("size_bytes", 0),
                "backup_path": r.get("backup_path"),
                "binlog_file": r.get("binlog_file"),
                "binlog_pos": r.get("binlog_pos"),
                "wal_lsn": r.get("wal_lsn"),
                "verified": r.get("verified"),
                "verify_msg": r.get("verify_msg"),
            })
    return jsonify(enriched)


@api_bp.route("/restores", methods=["POST"])
@login_required
def create_restore():
    data = request.get_json(force=True, silent=True) or {}
    gate = verify_code_gate(data)
    if gate:
        return jsonify(gate[0]), gate[1]
    record_id = data.get("record_id")
    if not record_id:
        return jsonify({"error": "record_id 必填"}), 400
    # 对象存储恢复：目标是「桶 + 前缀」，不是主机/目录，走独立参数组。
    # 支持颗粒级恢复（restore_keys 只回放指定对象）与删除应用（apply_deleted）。
    restore_options = {}
    if data.get("target_bucket"):
        restore_options["target_bucket"] = str(data["target_bucket"]).strip()
    if data.get("target_prefix") is not None:
        restore_options["target_prefix"] = str(data["target_prefix"]).strip()
    if data.get("overwrite"):
        restore_options["overwrite"] = str(data["overwrite"]).strip()
    if data.get("apply_deleted") is not None:
        restore_options["apply_deleted"] = bool(data["apply_deleted"])
    if data.get("target_task_id") is not None:
        try:
            target_task_id = int(data["target_task_id"])
        except (TypeError, ValueError):
            return jsonify({"error": "目标存储连接无效"}), 400
        target_task = models.get_task(target_task_id)
        if not target_task or target_task.get("db_type") != "object_storage":
            return jsonify({"error": "目标连接必须是对象存储备份任务"}), 400
        restore_options["target_task_id"] = target_task_id
    for option in ("create_bucket", "restore_to_nas"):
        if option in data:
            restore_options[option] = data[option] is True or str(data[option]).lower() in ("1", "true", "yes")
    # MongoDB oplog 时点恢复（需求恢复选项细化）：需备份时开启 --oplog
    if data.get("oplog_replay") is not None:
        restore_options["oplog_replay"] = (data["oplog_replay"] is True
            or str(data["oplog_replay"]).lower() in ("1", "true", "yes"))
    if data.get("oplog_limit") is not None:
        restore_options["oplog_limit"] = str(data["oplog_limit"]).strip()
    if data.get("target_nas_path"):
        restore_options["target_nas_path"] = str(data["target_nas_path"]).strip()
    # PG 系「仅还原日志文件（只下载不应用）」：把 WAL/归档取到目标机指定目录，
    # 不做 promote、不启动实例，交给 DBA 手工接续（对齐鼎甲同名选项）。
    if data.get("logs_only") is not None:
        restore_options["logs_only"] = (data["logs_only"] is True
            or str(data["logs_only"]).lower() in ("1", "true", "yes"))
    # 对象存储「恢复到非对象存储环境」（对标鼎甲）：Linux/Unix 文件系统 / HDFS
    if data.get("restore_to_fs"):
        restore_options["restore_to_fs"] = str(data["restore_to_fs"]).strip()
    if data.get("restore_to_hdfs") is not None:
        # 语义修正（2026-11-29 真机发现）：HDFS 引擎把 restore_to_hdfs 当**目标路径**
        # 用（_restore_hdfs: target_root = opts["restore_to_hdfs"]），而这里曾按
        # bool 处理 → 平台恢复 HDFS 会写到名为 "True" 的路径。现在两种形态都支持：
        #   {"restore_to_hdfs": "/restore/20261129"}         ← 直接给路径（推荐）
        #   {"restore_to_hdfs": true, "hdfs_target_path": "/restore/x"}  ← 旧客户端形态
        _hdfs_v = data.get("restore_to_hdfs")
        if isinstance(_hdfs_v, str) and _hdfs_v.strip():
            restore_options["restore_to_hdfs"] = _hdfs_v.strip()
        elif _hdfs_v:
            _hp = str(data.get("hdfs_target_path")
                      or data.get("restore_to_hdfs_path") or "").strip()
            if not _hp:
                return jsonify({
                    "error": "恢复到 HDFS 需要目标路径：请把路径直接传给 "
                             "restore_to_hdfs（如 /restore/20261129），"
                             "或同时传 hdfs_target_path",
                    "hdfs_target_required": True}), 400
            restore_options["restore_to_hdfs"] = _hp
    if data.get("wal_target_dir"):
        restore_options["wal_target_dir"] = str(data["wal_target_dir"]).strip()
    # 按路径选择恢复（文件/NAS 通道）：支持精确文件、目录前缀、glob 三种写法，
    # 恢复时**保留归档内原有层级**（多级目录场景最常用）。
    _only = data.get("only_paths") or data.get("restore_paths")
    if _only:
        if isinstance(_only, str):
            _only = [x.strip() for x in
                     _only.replace("\n", ",").replace(";", ",").split(",")
                     if x.strip()]
        restore_options["only_paths"] = [str(x).strip() for x in _only
                                         if str(x).strip()]
    keys = data.get("restore_keys")
    if keys:
        restore_options["restore_keys"] = (
            [k.strip() for k in str(keys).replace("\n", ",").split(",")
             if k.strip()] if isinstance(keys, str) else list(keys))

    # 「目标库留空 = 原位覆盖源库」的确认在 scheduler.run_restore_now 里统一
    # 校验（放在反勒索安全门之后：安全拒绝优先于参数提示）。
    try:
        result = scheduler.run_restore_now(
            record_id,
            target_host_id=data.get("target_host_id"),
            target_host=data.get("target_host"),
            target_db=data.get("target_db"),
            target_port=data.get("target_port"),
            operator=data.get("operator"),
            target_host_user=data.get("target_host_user"),
            target_host_password=data.get("target_host_password"),
            target_time=data.get("target_time"),
            pitr_restore_dir=data.get("pitr_restore_dir"),
            tables=data.get("tables"),
            table_renames=data.get("table_renames"),
            skip_existing_tables=bool(data.get("skip_existing_tables")),
            target_schema=data.get("target_schema"),
            restore_options=restore_options or None,
            # 目标库留空 = 原位覆盖源库，必须显式确认（见 run_restore_now）
            confirm_same_db=str(data.get("confirm_same_db") or "").lower()
            in ("1", "true", "yes", "on"),
            # 强制恢复必须同时带显式确认，避免误点绕过安全门
            force_unsafe_restore=bool(data.get("force_unsafe_restore"))
            and str(data.get("confirm_unsafe") or "").lower()
            in ("1", "true", "yes", "on"),
        )
    except RansomwareBlocked as e:
        return jsonify({
            "error": str(e), "security_blocked": True,
            "record_id": e.record_id, "reasons": e.reasons,
            "hint": "如确需恢复，请勾选「已知风险，强制恢复」并重试（将留 critical 审计）",
        }), 403
    except ValueError as e:
        # 恢复前自动预检拦截（P0-3）：透出完整预检报告供前端弹窗展示
        report = getattr(e, "report", None)
        if report:
            return jsonify({"error": str(e), "precheck": report}), 400
        # 受保护主机 / 其他业务前置校验拒绝（P0-2）
        return jsonify({"error": str(e), "protected_target": "受保护" in str(e)}), 400
    if not result:
        return jsonify({"error": "备份记录不存在"}), 404
    return jsonify(result), 201


@api_bp.route("/records/<int:record_id>/objects", methods=["GET"])
@login_required
def api_record_objects(record_id):
    """备份产物对象清单（表级恢复向导数据源）。"""
    from core import object_catalog
    return jsonify(object_catalog.list_objects(record_id))


@api_bp.route("/records/<int:record_id>/tables", methods=["GET"])
@login_required
def api_record_tables(record_id):
    """表级恢复：产物内表清单（P0-1）。

    目录为空或只有占位条目时，同步扫描一次产物（tar/单库 dump）后返回。
    """
    from core import object_catalog
    rec = models.get_record(record_id)
    if not rec:
        return jsonify({"error": "备份记录不存在"}), 404
    rows = object_catalog.list_objects(record_id)
    scan_failed = None
    if not rows or (len(rows) == 1 and rows[0].get("obj_type") == "DATABASE"):
        db_type = rec.get("db_type")
        if not db_type:
            t = models.get_task(rec.get("task_id")) or {}
            db_type = t.get("db_type")
        try:
            object_catalog.scan(record_id, rec.get("backup_path"), db_type)
        except Exception as exc:  # noqa: BLE001
            # 扫描失败回落到现有清单，不阻断向导——但必须显式告知"这是缓存清单"
            scan_failed = str(exc)[:200]
        rows = object_catalog.list_objects(record_id)
    resp = jsonify(rows)
    if scan_failed is not None:
        resp.headers["X-Catalog-Scan-Failed"] = "1"
        resp.headers["X-Catalog-Scan-Error"] = scan_failed[:120]
    return resp


@api_bp.route("/webhooks", methods=["GET", "POST"])
@login_required
@permission_required("security.manage")
def api_webhooks():
    """Webhooks 事件中心配置：urls（逗号/换行分隔）+ secret（HMAC 签名）。"""
    from core import webhooks as wh
    if request.method == "GET":
        urls, secret = wh._urls_and_secret()
        # 安全整改：HMAC 密钥不回显，避免低权限用户读取后伪造平台事件
        return jsonify({"urls": ",".join(urls), "has_secret": bool(secret)})
    data = request.get_json(silent=True) or {}
    from core import net_guard
    urls_raw = data.get("urls", "")
    bad = []
    for u in str(urls_raw).replace("\n", ",").split(","):
        u = u.strip()
        if not u:
            continue
        ok, reason = net_guard.validate_url(u)
        if not ok:
            bad.append("%s（%s）" % (u[:80], reason))
    if bad:
        return jsonify({"ok": False,
                        "error": "Webhook 地址被拒绝: " + "; ".join(bad[:5])}), 400
    db.set_system_config("webhook_urls", urls_raw)
    # 留空表示保持原密钥不变（GET 已不再回显明文）
    secret = (data.get("secret") or "").strip()
    if secret:
        db.set_system_config("webhook_secret", secret)
    test = data.get("test")
    if test:
        sent = wh.emit("webhook.test", {"message": "hello from backup-platform"})
        return jsonify({"ok": True, "delivered": sent})
    return jsonify({"ok": True})
