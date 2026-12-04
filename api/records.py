# -*- coding: utf-8 -*-
"""备份记录与下载 API。"""
import os
import json
from collections import Counter
from flask import request, jsonify, send_file, Response

import config
from auth import login_required, permission_required
from core import models, db, reports, records_union
from . import api_bp, contract, safe_download_path


# 超长 / 超频 默认阈值（秒 / 分钟），可由 query string 覆盖
DEFAULT_LONG_DURATION_SEC = 1800      # 30 分钟
DEFAULT_FREQ_WINDOW_MIN   = 5         # 5 分钟窗口
DEFAULT_FREQ_THRESHOLD    = 3         # 窗口内 >= 3 次视为超频

# 备份质量阈值配置 key
QUALITY_THRESHOLDS_KEY = "backup_quality_thresholds"

# 默认按"速度"判定超长时的预期备份吞吐：500 GB/h（≈ 138 MB/s）
DEFAULT_EXPECTED_SPEED_GB_PER_HOUR = 500.0
# 浮动容忍度：20%（允许突发 / 抖动 / 压缩等）
DEFAULT_SPEED_TOLERANCE_PCT = 20.0


def _default_thresholds() -> dict:
    return {
        "long_minutes": 30,                # 固定超长阈值（分钟）
        "expected_speed_gb_per_hour": DEFAULT_EXPECTED_SPEED_GB_PER_HOUR,
        "speed_tolerance_pct": DEFAULT_SPEED_TOLERANCE_PCT,
        "freq_window_minutes": 5,          # 超频窗口（分钟）
        "freq_threshold": 3,               # 窗口内次数阈值
        "long_rule": "speed",              # long_rule: fixed | speed | both
    }


def get_quality_thresholds() -> dict:
    """读取备份质量阈值（缺省返回默认值）。"""
    raw = db.get_system_config(QUALITY_THRESHOLDS_KEY)
    base = _default_thresholds()
    if raw:
        try:
            user = json.loads(raw)
            if isinstance(user, dict):
                # 容错：用户可能只填了部分字段
                for k, v in user.items():
                    if k in base:
                        base[k] = v
        except Exception:
            pass
    return base


def save_quality_thresholds(cfg: dict) -> dict:
    """保存备份质量阈值，返回合并后的配置。"""
    base = _default_thresholds()
    # 类型校验
    try:
        long_min = int(cfg.get("long_minutes", base["long_minutes"]))
        long_min = max(1, min(long_min, 24 * 60))  # 1min ~ 24h
        speed = float(cfg.get("expected_speed_gb_per_hour", base["expected_speed_gb_per_hour"]))
        speed = max(0.1, min(speed, 100000.0))      # 0.1 ~ 100k GB/h
        tol = float(cfg.get("speed_tolerance_pct", base["speed_tolerance_pct"]))
        tol = max(0.0, min(tol, 100.0))              # 0% ~ 100%
        fmin = int(cfg.get("freq_window_minutes", base["freq_window_minutes"]))
        fmin = max(1, min(fmin, 24 * 60))
        fthr = int(cfg.get("freq_threshold", base["freq_threshold"]))
        fthr = max(2, min(fthr, 100))
        rule = (cfg.get("long_rule") or base["long_rule"]).lower()
        if rule not in ("fixed", "speed", "both"):
            rule = base["long_rule"]
    except Exception as e:
        raise ValueError(f"配置参数无效: {e}")
    merged = {
        "long_minutes": long_min,
        "expected_speed_gb_per_hour": speed,
        "speed_tolerance_pct": tol,
        "freq_window_minutes": fmin,
        "freq_threshold": fthr,
        "long_rule": rule,
    }
    db.set_system_config(QUALITY_THRESHOLDS_KEY, json.dumps(merged, ensure_ascii=False))
    return merged


def compute_expected_duration_sec(size_bytes: int, expected_gb_per_hour: float) -> float:
    """根据数据量和预期速度（GB/h）计算"应在多长时间内完成"（秒）。"""
    if size_bytes <= 0 or expected_gb_per_hour <= 0:
        return 0.0
    gb = size_bytes / (1024 ** 3)
    return gb / expected_gb_per_hour * 3600.0  # GB ÷ (GB/h) × 3600s/h = s


@api_bp.route("/records", methods=["GET"])
@login_required
def list_records():
    task_id = request.args.get("task_id", type=int)
    policy_id = request.args.get("policy_id", type=int)
    keyword = request.args.get("keyword", type=str)
    # db_type 过滤：专页（如对象存储备份页）只关心自己这一类记录，
    # 避免前端拉全量再逐条过滤（历史上前后端都存在这种低效写法）。
    db_type = (request.args.get("db_type") or "").strip() or None
    # 统一分页（规范 page/size，兼容 limit/offset，上限 2000——
    # 报表中心备份明细一次拉最近 2000 条做前端分页，其余调用方不受影响）；
    # v1 默认 100/页，兼容路径沿用历史默认 500 以免影响已有前端。
    default_size = 100 if request.path.startswith(contract.V1_PREFIX) else 500
    _page, size, offset = contract.pagination_args(default_size=default_size,
                                                   max_size=2000)
    # 统一记录目录（2026-12-04 用户要求）：操作系统 / 虚机平台 / 网络设备 / AI 模型
    # 这四类各自有独立记录表，历史实现只查 backup_records，导致「备份记录」页选中这些
    # 类型永远为空（下拉是假入口）。source=all 时与 backup_records 合并按时间倒序返回，
    # 异源行带 is_unified=True / uid / src_url，前端据此降级渲染（不能拿它们的主键调
    # backup_records 的接口——那是另一张表的 id）。
    source = (request.args.get("source") or "").strip().lower()
    union_types = ("os", "vm", "netdev", "ai")
    want_union = source in ("all",) + union_types or (db_type or "").lower() in union_types
    if want_union:
        rows = records_union.list_union(
            task_id=task_id, keyword=keyword, policy_id=policy_id, db_type=db_type,
            sources=None if source in ("", "all") else [source], limit=size)
        for r in rows:
            r["size_human"] = db.human_size(r.get("size_bytes") or 0)
        return contract.list_response(rows, total=len(rows),
                                      sources=records_union.source_counts())
    rows = models.list_records(task_id=task_id, keyword=keyword, policy_id=policy_id,
                               db_type=db_type, limit=size, offset=offset)
    for r in rows:
        r["size_human"] = db.human_size(r.get("size_bytes") or 0)
    total = models.count_records(task_id=task_id, keyword=keyword,
                                 policy_id=policy_id, db_type=db_type)
    return contract.list_response(rows, total=total)


@api_bp.route("/records/source-counts", methods=["GET"])
@login_required
def record_source_counts():
    """统一记录目录各来源的真实条数。

    给「备份记录」页的类型下拉显示「操作系统(6)」这类计数——否则用户选了类型看到空表
    会以为功能没做（历史上 os/vm/netdev/ai 就是这么被漏掉的）。
    """
    try:
        return jsonify(records_union.source_counts())
    except Exception as e:                       # noqa: BLE001
        return jsonify({"error": "统计失败: %s" % e}), 500


@api_bp.route("/records/<int:record_id>", methods=["GET"])
@login_required
def get_record(record_id):
    rec = models.get_record(record_id)
    if not rec:
        return jsonify({"error": "记录不存在"}), 404
    rec["size_human"] = db.human_size(rec.get("size_bytes") or 0)
    rec["db_type_display"] = models._db_type_display(rec.get("db_type"))
    rec["backup_type_display"] = models._backup_type_display(rec.get("backup_type"))
    return jsonify(rec)


@api_bp.route("/records/<int:record_id>/download", methods=["GET"])
@login_required
def download_record(record_id):
    rec = models.get_record(record_id)
    if not rec or not rec.get("backup_path"):
        return jsonify({"error": "无备份文件可下载"}), 404
    # 防勒索：被隔离的可疑产物禁止下载（防止把疑似加密/篡改产物扩散出去）
    if rec.get("quarantined"):
        return jsonify({"error": "该备份产物已被防勒索隔离，禁止下载；"
                                 "请先排查，再由管理员在防勒索页解除隔离"}), 403
    # 安全整改：仅允许下载备份根目录内的文件，防路径穿越/任意文件读取
    safe_path = safe_download_path(rec["backup_path"])
    if safe_path is None:
        return jsonify({"error": "下载路径不合法或文件不存在"}), 400
    return send_file(safe_path, as_attachment=True)


# ---- 归档内单文件浏览 / 下载 / 校验（对照容灾一体机需求「文件数据验证」）----
def _archive_record(record_id):
    """取记录并校验：存在、有产物、非隔离、路径合法。返回 (rec, path) 或 (None, response)。"""
    rec = models.get_record(record_id)
    if not rec or not rec.get("backup_path"):
        return None, (jsonify({"error": "无备份文件可浏览"}), 404)
    if rec.get("quarantined"):
        return None, (jsonify({"error": "该备份产物已被防勒索隔离，禁止浏览/下载"}), 403)
    safe_path = safe_download_path(rec["backup_path"])
    if safe_path is None:
        return None, (jsonify({"error": "备份路径不合法或文件不存在"}), 400)
    return rec, safe_path


@api_bp.route("/records/<int:record_id>/archive/files", methods=["GET"])
@login_required
def archive_list_files(record_id):
    """列出备份归档内的文件成员（仅文件备份 tar.gz 产物支持）。"""
    from core import archive_browser
    _rec, path = _archive_record(record_id)
    if _rec is None:
        return path
    try:
        files = archive_browser.list_files(
            path, prefix=request.args.get("prefix", ""),
            limit=min(int(request.args.get("limit", 2000)), 5000))
        return jsonify({"success": True, "record_id": record_id, "files": files,
                        "total": len(files)})
    except archive_browser.ArchiveBrowserError as e:
        return jsonify({"error": str(e)}), 400


@api_bp.route("/records/<int:record_id>/archive/file", methods=["GET"])
@login_required
def archive_read_file(record_id):
    """读取归档内单个文件内容（预览；二进制以 base64 返回）。"""
    import base64
    from core import archive_browser
    _rec, path = _archive_record(record_id)
    if _rec is None:
        return path
    member = request.args.get("path", "")
    try:
        result = archive_browser.read_file(path, member)
    except archive_browser.ArchiveBrowserError as e:
        return jsonify({"error": str(e)}), 400
    content = result.pop("content")
    result["encoding"] = "base64"
    result["content_b64"] = base64.b64encode(content).decode("ascii")
    result["success"] = True
    return jsonify(result)


@api_bp.route("/records/<int:record_id>/archive/download", methods=["GET"])
@login_required
def archive_download_file(record_id):
    """下载归档内单个文件（流式，无预览大小上限）。"""
    import io
    from core import archive_browser
    _rec, path = _archive_record(record_id)
    if _rec is None:
        return path
    member = request.args.get("path", "")
    try:
        # 下载走整文件读取：受归档总量约束但不受 UI 预览上限约束
        result = archive_browser.read_file(path, member,
                                           max_bytes=1024 * 1024 * 1024)
    except archive_browser.ArchiveBrowserError as e:
        return jsonify({"error": str(e)}), 400
    if result["truncated"]:
        return jsonify({"error": "单文件超过 1GB 下载上限"}), 400
    return send_file(io.BytesIO(result["content"]), as_attachment=True,
                     download_name=os.path.basename(member) or "file")


@api_bp.route("/records/<int:record_id>/archive/verify", methods=["GET"])
@login_required
def archive_verify_file(record_id):
    """校验归档内单个文件的 SHA256（?sha256=期望值可选，传入则比对）。"""
    from core import archive_browser
    _rec, path = _archive_record(record_id)
    if _rec is None:
        return path
    member = request.args.get("path", "")
    expect = request.args.get("sha256", "")
    try:
        result = archive_browser.verify_file(path, member, expect)
    except archive_browser.ArchiveBrowserError as e:
        return jsonify({"error": str(e)}), 400
    result["success"] = True
    return jsonify(result)


@api_bp.route("/records/export", methods=["GET"])
@login_required
def export_records():
    """导出备份记录。支持 csv / docx / pdf 三种格式（?format=xxx）。"""
    fmt = (request.args.get("format") or "csv").lower()
    rows = models.list_records(limit=5000)
    # 导出报表保留「备份方式」并新增「业务系统」（设计 D4 §4.6）——与前端展示层不同：
    # 展示层删备份方式，导出层两者并存。headers 与 table 行必须同序位插入（第 3 位）。
    headers = ["ID", "任务ID", "业务系统", "类型", "备份方式", "开始时间", "完成时间",
               "耗时(s)", "状态", "大小", "路径", "校验和", "备注"]
    table = [[r.get("id"), r.get("task_id"), r.get("biz_label"),
              r.get("db_type"), r.get("backup_type"),
              r.get("started_at"), r.get("finished_at"), r.get("duration_sec"),
              r.get("status"), db.human_size(r.get("size_bytes", 0) or 0),
              r.get("backup_path"), (r.get("checksum") or "")[:16],
              r.get("message", "")]
             for r in rows]
    # 汇总
    status_count = Counter((r.get("status") or "") for r in rows)
    total_size = sum((r.get("size_bytes") or 0) for r in rows)
    summary = {
        "报告类型": "备份记录报告",
        "记录总数": len(rows),
        "成功 (success)": status_count.get("success", 0),
        "失败 (failed)": status_count.get("failed", 0),
        "仿真 (simulated)": status_count.get("simulated", 0),
        "累计备份体积": db.human_size(total_size),
        "导出范围": f"最近 {len(rows)} 条记录",
    }
    try:
        mime, ext, content = reports.build_report(
            fmt, "备份记录报告", summary, headers, table)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    fname = f"backup_records_report.{ext}"
    return Response(
        content,
        mimetype=mime,
        headers={"Content-Disposition": f"attachment; filename={fname}"})


@api_bp.route("/records/overrun-stats", methods=["GET"])
@login_required
def records_overrun_stats():
    """备份质量统计：超长备份 + 超频备份。

    阈值来源：system_config.backup_quality_thresholds（用户在仪表盘设置）。

    返回：
        {
          "thresholds": {
              "long_minutes": 30,
              "expected_speed_gb_per_hour": 500,
              "speed_tolerance_pct": 20,
              "freq_window_minutes": 5,
              "freq_threshold": 3,
              "long_rule": "speed"   # fixed | speed | both
          },
          "long_running": {
            "count": N,
            "items": [{id, task_id, db_type, backup_type, started_at,
                       finished_at, duration_sec, size_human,
                       expected_sec, reason, status, message}, ...]
          },
          "frequency": {
            "count": M,
            "items": [{task_id, db_type, count, window_start, window_end,
                       record_ids: [...]}]
          },
          "totals": { "records": ..., "long_count": ..., "freq_task_count": ... }
        }

    超长判定规则（long_rule）：
      - fixed: 仅按"耗时 >= long_minutes"判定。
      - speed: 仅按"实际耗时 > 预期耗时 × (1 + tolerance)"判定，
              预期耗时 = size_bytes / expected_speed_gb_per_hour × 3600。
              例：500GB 数据，预期 500 GB/h → 预期 1h；tolerance 20% → 超过 1h12min 视为超长。
      - both:  满足任一规则即视为超长。
    """
    thr = get_quality_thresholds()
    long_rule = (thr.get("long_rule") or "speed").lower()
    long_min = int(thr.get("long_minutes") or 30)
    long_fixed_sec = long_min * 60
    expected_speed = float(thr.get("expected_speed_gb_per_hour") or DEFAULT_EXPECTED_SPEED_GB_PER_HOUR)
    tolerance = float(thr.get("speed_tolerance_pct") or 0.0) / 100.0
    freq_min = int(thr.get("freq_window_minutes") or 5)
    freq_cnt = int(thr.get("freq_threshold") or 3)

    rows = models.list_records(limit=5000)

    # ---- 1) 超长备份 ----
    long_items = []
    for r in rows:
        d = float(r.get("duration_sec") or 0)
        size_bytes = int(r.get("size_bytes") or 0)
        expected_sec = compute_expected_duration_sec(size_bytes, expected_speed)
        reasons = []
        if long_rule in ("fixed", "both") and d >= long_fixed_sec:
            reasons.append(f"耗时 {d/60:.1f}min ≥ 阈值 {long_min}min")
        if long_rule in ("speed", "both") and expected_sec > 0:
            allowed = expected_sec * (1.0 + tolerance)
            if d > allowed:
                reasons.append(
                    f"耗时 {d/60:.1f}min 超出 {size_bytes/(1024**3):.1f}GB 的"
                    f"预期 {expected_sec/60:.1f}min（容差 +{tolerance*100:.0f}%）"
                )
        if reasons:
            rec = dict(r)
            rec["size_human"] = db.human_size(size_bytes)
            rec["expected_sec"] = round(expected_sec, 1)
            rec["reason"] = " · ".join(reasons)
            long_items.append(rec)
    long_items.sort(key=lambda r: r.get("duration_sec") or 0, reverse=True)
    long_items = long_items[:50]

    # ---- 2) 超频备份：按 task_id 在 freq_window 窗口内出现 >= freq_threshold 次 ----
    by_task = {}
    for r in rows:
        ts = r.get("started_at") or ""
        if not ts:
            continue
        by_task.setdefault(r.get("task_id"), []).append((ts, r))
    freq_items = []
    window_sec = freq_min * 60
    for tid, items in by_task.items():
        items.sort(key=lambda x: x[0])
        # 双指针扫描：同任务滑动窗口
        n = len(items)
        for i in range(n):
            j = i
            while j + 1 < n and (
                _ts_diff_sec(items[j + 1][0], items[i][0]) < window_sec
            ):
                j += 1
            cnt = j - i + 1
            if cnt >= freq_cnt:
                db_type = items[i][1].get("db_type") or ""
                ids = [items[k][1].get("id") for k in range(i, j + 1)]
                freq_items.append({
                    "task_id": tid,
                    "db_type": db_type,
                    "count": cnt,
                    "window_start": items[i][0],
                    "window_end": items[j][0],
                    "record_ids": ids,
                })
                # 跳过这一组以避免重复计数
                break
    freq_items.sort(key=lambda x: x["count"], reverse=True)
    freq_items = freq_items[:50]

    return jsonify({
        "thresholds": {
            "long_minutes": long_min,
            "long_sec": long_fixed_sec,
            "expected_speed_gb_per_hour": expected_speed,
            "speed_tolerance_pct": tolerance * 100,
            "freq_window_minutes": freq_min,
            "freq_threshold": freq_cnt,
            "long_rule": long_rule,
        },
        "long_running": {"count": len(long_items), "items": long_items},
        "frequency":    {"count": len(freq_items), "items": freq_items},
        "totals": {
            "records": len(rows),
            "long_count": len(long_items),
            "freq_task_count": len(freq_items),
        },
    })


# ----------------------------------------------------------------------------
# 备份质量阈值配置 API
# ----------------------------------------------------------------------------
@api_bp.route("/settings/backup-quality-thresholds", methods=["GET"])
@login_required
def get_quality_thresholds_api():
    """读取当前备份质量阈值（用户在仪表盘 / 设置页配置）。"""
    return jsonify(get_quality_thresholds())


@api_bp.route("/settings/backup-quality-thresholds", methods=["POST", "PUT"])
@login_required
def save_quality_thresholds_api():
    """保存备份质量阈值。

    Body (JSON)：
      {
        "long_minutes": 30,                 # 固定超长阈值
        "expected_speed_gb_per_hour": 500,  # 预期备份速度
        "speed_tolerance_pct": 20,          # 浮动容忍度 (%)
        "freq_window_minutes": 5,           # 超频窗口
        "freq_threshold": 3,                # 窗口内次数
        "long_rule": "speed"                # fixed | speed | both
      }
    """
    body = request.get_json(silent=True) or {}
    try:
        merged = save_quality_thresholds(body)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "thresholds": merged})


def _ts_diff_sec(ts1: str, ts2: str) -> int:
    """计算两个 ISO 字符串的时间差（秒）。失败时返回极大值。"""
    from datetime import datetime
    try:
        t1 = datetime.fromisoformat(ts1.replace("Z", "+00:00"))
        t2 = datetime.fromisoformat(ts2.replace("Z", "+00:00"))
        return int(abs((t1 - t2).total_seconds()))
    except Exception:
        return 10 ** 9


# ====================== 不可变备份 / 保留锁定（G13） ======================

def _operator_name() -> str:
    from auth import _current_user_dict
    u = _current_user_dict()
    return u.get("username") or u.get("display_name") or "unknown"


@api_bp.route("/records/<int:record_id>/lock", methods=["POST"])
@login_required
def api_lock_record(record_id):
    """施加保留锁定（WORM）。body: {days: int(0=永久), reason?: str}"""
    from core import immutability
    body = request.get_json(silent=True) or {}
    try:
        res = immutability.lock_record(
            record_id, days=body.get("days") or 0,
            operator=_operator_name(), reason=body.get("reason") or "")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"锁定失败: {e}"}), 500
    return jsonify({"ok": True, **res})


@api_bp.route("/records/<int:record_id>/unlock", methods=["POST"])
@login_required
@permission_required("security.manage")
def api_unlock_record(record_id):
    """解除保留锁定。body: {reason: str 必填}（解锁强制审计 + 安全权限）。"""
    from core import immutability
    body = request.get_json(silent=True) or {}
    try:
        res = immutability.unlock_record(
            record_id, operator=_operator_name(),
            reason=body.get("reason") or "")
        # 防勒索：解锁是抗勒索体系最关键的绕过点，独立留 critical 审计 + 告警
        from core import ransomware_guard
        rec = models.get_record(record_id) or {}
        ransomware_guard.audit(
            "unlock", "critical",
            f"解除保留锁定：{body.get('reason') or ''}；"
            f"原到期 {rec.get('retention_until') or '永久'}",
            record_id, rec.get("task_id"), _operator_name())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"解锁失败: {e}"}), 500
    return jsonify({"ok": True, **res})


@api_bp.route("/records/<int:record_id>/verify-integrity", methods=["POST"])
@login_required
def api_verify_record_integrity(record_id):
    """完整性复检：重算产物 sha256 与基线比对（篡改/损坏早期发现）。"""
    from core import immutability
    try:
        res = immutability.verify_integrity(record_id)
        if res.get("status") == "drift":
            # 手工复检发现漂移同样进入防勒索响应链（隔离 + 告警 + 拦截恢复）
            from core import ransomware_guard
            ransomware_guard.on_integrity_drift(
                record_id, res.get("checksum") or "",
                operator=_operator_name())
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": f"复检失败: {e}"}), 500
    return jsonify(res)


@api_bp.route("/records/<int:record_id>/restore-precheck", methods=["POST"])
@login_required
def api_restore_precheck(record_id):
    """恢复预检：先探测该记录能否成功恢复（产物/完整性/结构/目标端/工具/空间）。

    可选 JSON：target_host_id（恢复目标纳管主机）、target_db（目标库名）。
    预检只探测不写数据。
    """
    from core import backup_precheck
    data = request.get_json(silent=True) or {}
    try:
        res = backup_precheck.precheck_restore_by_id(
            record_id,
            target_host_id=data.get("target_host_id"),
            target_db=(data.get("target_db") or "").strip() or None)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": "恢复预检失败: %s" % e}), 500
    return jsonify(res)


@api_bp.route("/records/<int:record_id>/security-check", methods=["POST"])
@login_required
def api_security_check_record(record_id):
    """恢复点安全检测（启发式：体积突变/熵值/结构嗅探）+ 结论落库。

    离线无病毒库，不做病毒查杀。suspect 会按配置自动隔离（禁止恢复/下载）
    并触发告警；返回结构保持 {level, checks} 兼容既有前端。
    """
    from core import ransomware_guard
    try:
        res = ransomware_guard.scan_record(
            record_id, operator=_operator_name())
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": f"检测失败: {e}"}), 500
    return jsonify(res)


@api_bp.route("/records/<int:record_id>/remote-copies", methods=["GET"])
@login_required
def api_record_remote_copies(record_id):
    """列出该记录在远端存储上的副本（含目标是否仍存在、本地产物是否还在）。

    存储管理「配了要能看见」：此前只有 storage_tier 一个名字（如 minio+s3），
    用户无法知道对象键、也不知道本地删了以后还能不能恢复。
    """
    rec = models.get_record(record_id)
    if not rec:
        return jsonify({"error": "记录不存在"}), 404
    raw = rec.get("remote_copies")
    copies = []
    if raw:
        try:
            copies = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            copies = []
    if not isinstance(copies, list):
        copies = []
    # 补目标在线状态（目标被删了要如实标出来，避免给用户"副本还在"的错觉）
    targets = {}
    for t in db.query("SELECT id,name,type,enabled FROM storage_targets") or []:
        targets[t["id"]] = dict(t)
    for c in copies:
        t = targets.get(c.get("target_id"))
        c["target_exists"] = bool(t)
        c["target_enabled"] = bool(t and t.get("enabled"))
        c["target_name"] = (t or {}).get("name") or c.get("target_name")
    local_path = rec.get("backup_path") or ""
    return jsonify({
        "record_id": record_id,
        "local_path": local_path,
        "local_exists": bool(local_path and os.path.exists(local_path)),
        "checksum": rec.get("checksum") or "",
        "copies": copies,
    })


@api_bp.route("/records/<int:record_id>/fetch-from-storage", methods=["POST"])
@login_required
def api_record_fetch_from_storage(record_id):
    """从远端存储副本取回产物到本地（校验 sha256）。

    body: {"target_id": 可选，缺省按副本清单顺序逐个尝试}
    取回后落在 BACKUP_ROOT/fetched/ 下，返回本地路径供恢复/下载使用。
    这是「备份到对象存储」真正能用的前提：本地磁盘坏了也能拉回来恢复。
    """
    rec = models.get_record(record_id)
    if not rec:
        return jsonify({"error": "记录不存在"}), 404
    data = request.get_json(silent=True) or {}
    want_tid = data.get("target_id")
    raw = rec.get("remote_copies")
    copies = []
    if raw:
        try:
            copies = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            copies = []
    if not isinstance(copies, list) or not copies:
        return jsonify({"error": "该记录没有远端副本（备份时未配置启用的存储目标，"
                                 "或复制失败）。请在存储管理中启用目标后重新备份。"}), 400
    if want_tid:
        try:
            want_tid = int(want_tid)
        except (TypeError, ValueError):
            return jsonify({"error": "target_id 必须是整数"}), 400
        copies = [c for c in copies if c.get("target_id") == want_tid]
        if not copies:
            return jsonify({"error": "该记录在指定目标上没有副本"}), 404

    from core.storage_backends import get_backend
    cache_dir = os.path.join(getattr(config, "BACKUP_ROOT", "") or "", "fetched")
    os.makedirs(cache_dir, exist_ok=True)
    src_name = os.path.basename(rec.get("backup_path") or "") or ("artifact_%s" % record_id)
    dest = os.path.join(cache_dir, "%s_%s" % (record_id, src_name))
    errors = []
    for c in copies:
        trow = db.query_one("SELECT * FROM storage_targets WHERE id=?",
                            (c.get("target_id"),))
        if not trow:
            errors.append("目标 %s 已删除" % c.get("target_id"))
            continue
        target = dict(trow)
        if target.get("secret_key"):
            target["secret_key"] = db.decrypt_secret(target["secret_key"])
        try:
            backend = get_backend(target["type"], target)
            got = backend.get_file(c.get("object_key"), dest_path=dest)
            if not got or not os.path.isfile(dest):
                errors.append("%s: 对象不存在或下载失败" % target.get("name"))
                continue
            checksum_match = None
            want_sum = (rec.get("checksum") or "").strip()
            if want_sum:
                got_sum = db.sha256_file(dest)
                checksum_match = (got_sum == want_sum)
                if not checksum_match:
                    errors.append("%s: 校验不一致（期望 %s…，实得 %s…）"
                                  % (target.get("name"), want_sum[:12],
                                     (got_sum or "")[:12]))
                    continue
            db.add_log("info", "storage",
                       "记录 %s 已从 %s 取回: %s" % (record_id, target.get("name"), dest),
                       record_id=record_id)
            return jsonify({
                "ok": True,
                "record_id": record_id,
                "target_id": target.get("id"),
                "target_name": target.get("name"),
                "path": dest,
                "size": os.path.getsize(dest),
                "checksum_match": checksum_match,
                "message": "已取回并校验通过" if checksum_match
                           else "已取回（记录无校验基线，未比对）",
            })
        except Exception as exc:  # noqa: BLE001 - 换下一个副本
            errors.append("%s: %s" % (target.get("name"), exc))
    return jsonify({"error": "所有副本均取回失败", "details": errors}), 502


@api_bp.route("/records/locked", methods=["GET"])
@login_required
def api_list_locked_records():
    """当前处于保留锁保护期的备份记录清单。"""
    rows = db.query(
        "SELECT id, task_id, db_type, backup_type, finished_at, size_bytes, "
        "status, locked, locked_at, retention_until, write_protected, "
        "checksum_ok, checksum_verified_at, lock_note, backup_path "
        "FROM backup_records WHERE locked=1 ORDER BY id DESC")
    from core.immutability import is_active
    out = []
    for r in rows:
        r = dict(r)
        r["lock_active"] = is_active(r)
        out.append(r)
    return jsonify(out)
