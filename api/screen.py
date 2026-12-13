# -*- coding: utf-8 -*-
"""领导驾驶舱大屏 API：按任务类型统计运行态势。

诚实口径（不虚构数据）：
- running 以 backup_records 中真实 status='running' 的 DISTINCT task_id 判定；
  任务表 last_status 只是缓存，进程中断后会残留 running 僵尸态，不能作为依据。
- failed 以「已启用且 last_status='failed'」的任务判定，另附最近失败作业明细。
- 虚拟机走 vm_protected / vm_jobs 实表，不折算成备份任务。
"""
import re
from datetime import datetime, timedelta

from flask import jsonify

import config
from auth import login_required
from core import db, models
from . import api_bp

# 文件级产物统一取自 config.FILE_LEVEL_BACKUP_TYPES（file/NAS/Docker/K8s/SAN），
# 否则新增负载会被大屏归到「数据库」分组里。
_FILE_TYPES = set(config.FILE_LEVEL_BACKUP_TYPES) | {"file_sync"}
_OBJECT_TYPES = {"object_storage", "object-storage", "objectstorage", "s3", "oss", "cos", "obs"}
_VM_TYPES = {"vm", "virtual", "vsphere", "esxi", "hyperv"}

# 分组元信息（顺序即大屏展示顺序）
GROUP_META = [
    ("db", "数据库", "database"),
    ("file", "文件", "folder2-open"),
    ("object", "对象存储", "cloud"),
    ("vm", "虚拟机", "pc-display"),
]


def _classify(db_type: str) -> str:
    d = (db_type or "").strip().lower()
    if d in _FILE_TYPES:
        return "file"
    if d in _OBJECT_TYPES:
        return "object"
    if d in _VM_TYPES:
        return "vm"
    return "db"


def _safe_int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _short_reason(msg, limit: int = 90) -> str:
    """失败原因单行摘要（大屏表格用）：压掉换行/连续空白，超长截断。"""
    s = re.sub(r"\s+", " ", str(msg or "").replace("\r", " ").replace("\n", " ")).strip()
    if not s:
        return "未返回失败原因（详见记录日志）"
    return s[:limit] + ("…" if len(s) > limit else "")


@api_bp.route("/screen/board", methods=["GET"])
@login_required
def screen_board():
    tasks = models.list_tasks(include_secret=False) or []

    # ---- 真实运行中的任务（按运行记录反查，防 last_status 僵尸态） ----
    running_ids = set()
    try:
        for r in db.query("SELECT DISTINCT task_id FROM backup_records WHERE status='running'"):
            if r.get("task_id") is not None:
                running_ids.add(_safe_int(r["task_id"]))
    except Exception:
        running_ids = set()

    groups = {}
    for key, label, icon in GROUP_META:
        groups[key] = {"key": key, "label": label, "icon": icon,
                       "total": 0, "enabled": 0, "running": 0, "failed": 0}

    for t in tasks:
        key = _classify(t.get("db_type"))
        g = groups[key]
        g["total"] += 1
        if _safe_int(t.get("enabled")) == 1:
            g["enabled"] += 1
        if _safe_int(t.get("id")) in running_ids:
            g["running"] += 1
        # 失败：只看已启用任务，停用任务的历史失败不计入当前风险
        if _safe_int(t.get("enabled")) == 1 and (t.get("last_status") or "") == "failed":
            g["failed"] += 1

    # ---- 虚拟机：受保护台数 + 恢复作业状态（无对应备份任务，单独取实表） ----
    try:
        prot = db.query_one("SELECT COUNT(*) AS n FROM vm_protected") or {}
        groups["vm"]["total"] = _safe_int(prot.get("n"))
        groups["vm"]["enabled"] = groups["vm"]["total"]
        for row in db.query("SELECT status, COUNT(*) AS n FROM vm_jobs GROUP BY status"):
            st = (row.get("status") or "").lower()
            if st == "running":
                groups["vm"]["running"] = _safe_int(row.get("n"))
            elif st == "failed":
                groups["vm"]["failed"] = _safe_int(row.get("n"))
    except Exception:
        pass

    ordered = [groups[k] for k, _l, _i in GROUP_META]

    # ---- 正在运行的作业明细（大屏滚动条用） ----
    name_map = {t["id"]: t.get("name") for t in tasks}
    task_by_id = {t["id"]: t for t in tasks}
    type_map = {t["id"]: _classify(t.get("db_type")) for t in tasks}
    running_jobs = []
    if running_ids:
        try:
            rows = db.query(
                "SELECT id, task_id, started_at, db_type FROM backup_records "
                "WHERE status='running' ORDER BY started_at DESC LIMIT 40")
            for r in rows:
                tid = _safe_int(r.get("task_id"))
                running_jobs.append({
                    "record_id": r.get("id"),
                    "task_id": tid,
                    "task_name": name_map.get(tid) or ("任务 %s" % tid),
                    "group": type_map.get(tid) or _classify(r.get("db_type")),
                    "started_at": r.get("started_at"),
                })
        except Exception:
            running_jobs = []

    # ---- 当前仍未解决的失败作业（按时间倒序，最多 20 条） ----
    # 口径（2026-12-01 现场反馈）：**只展示「该任务最近一次执行仍失败」的作业**。
    # 任务下次跑成功了，旧失败就必须从大屏消失——用 NOT EXISTS 排掉「之后还有
    # 一次执行」的记录，等价于"每个任务只看最后一次执行，且那次失败"。
    failed_jobs = []
    try:
        rows = db.query(
            "SELECT r.id, r.task_id, r.started_at, r.finished_at, r.size_bytes, "
            "r.message, r.db_type, r.quarantined FROM backup_records r "
            "WHERE r.status='failed' AND NOT EXISTS ("
            "  SELECT 1 FROM backup_records s WHERE s.task_id = r.task_id AND ("
            "    s.started_at > r.started_at OR "
            "    (s.started_at = r.started_at AND s.id > r.id))"
            ") ORDER BY r.started_at DESC LIMIT 30")
        for r in rows:
            tid = _safe_int(r.get("task_id"))
            task = task_by_id.get(tid) or {}
            failed_jobs.append({
                "record_id": r.get("id"),
                "task_id": tid,
                "task_name": name_map.get(tid) or ("任务 %s" % tid),
                "group": type_map.get(tid) or _classify(r.get("db_type")),
                "started_at": r.get("started_at"),
                "finished_at": r.get("finished_at"),
                # 地点/范围：备份记录没有主机列，取任务配置的主机
                "host": (task.get("host") or "-"),
                "biz_system": task.get("biz_system") or "-",
                "reason": _short_reason(r.get("message")),
                "quarantined": _safe_int(r.get("quarantined")) == 1,
            })
    except Exception as exc:            # noqa: BLE001
        # 不能静默：查询出错时表格会一直空，看上去像「没有失败」，
        # 实际是 SQL/列名错了（本轮真机就是被这个 except 盖住的）。
        logging.getLogger(__name__).warning(
            "[screen] 失败作业查询异常（表格将为空）: %s", exc)
        failed_jobs = []

    totals = {
        "total": sum(g["total"] for g in ordered),
        "enabled": sum(g["enabled"] for g in ordered),
        "running": sum(g["running"] for g in ordered),
        "failed": sum(g["failed"] for g in ordered),
    }

    # ---------------- 真实统计（全部来自 backup_records / rt_capture_state） ----
    now = datetime.now()
    day_ago = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    today = now.strftime("%Y-%m-%d")

    def _cnt(sql, args=()):
        try:
            row = db.query_one(sql, args) or {}
            return _safe_int(row.get("n"))
        except Exception:
            return 0

    jobs_24h = _cnt("SELECT COUNT(*) AS n FROM backup_records WHERE started_at>=?", (day_ago,))
    ok_24h = _cnt("SELECT COUNT(*) AS n FROM backup_records WHERE started_at>=? "
                  "AND status IN ('success','simulated')", (day_ago,))
    fail_24h = _cnt("SELECT COUNT(*) AS n FROM backup_records WHERE started_at>=? "
                    "AND status='failed'", (day_ago,))
    fail_today = _cnt("SELECT COUNT(*) AS n FROM backup_records WHERE started_at LIKE ? "
                      "AND status='failed'", (today + "%",))
    ok_today = _cnt("SELECT COUNT(*) AS n FROM backup_records WHERE started_at LIKE ? "
                    "AND status IN ('success','simulated')", (today + "%",))
    # 保护覆盖率：启用任务中「近 7 天有过成功作业」的占比
    # 只算「当前启用」的任务：否则停用任务的历史成功会让覆盖率突破 100%
    covered_7d = _cnt("SELECT COUNT(DISTINCT r.task_id) AS n "
                      "FROM backup_records r JOIN backup_tasks t ON t.id=r.task_id "
                      "WHERE r.status IN ('success','simulated') AND r.started_at>=? "
                      "AND COALESCE(t.enabled,0)=1", (week_ago,))
    # RPO 达标：实时保护任务中健康灯为绿的比例（无实时任务时给 None，不编造）
    rt_total = _cnt("SELECT COUNT(*) AS n FROM rt_capture_state")
    rt_green = _cnt("SELECT COUNT(*) AS n FROM rt_capture_state WHERE health='green'")

    def _pct(a, b, digits=1):
        if not b:
            return None
        return round(a * 100.0 / b, digits)

    kpi = {
        "jobs_24h": jobs_24h,
        "success_24h": ok_24h,
        "failed_24h": fail_24h,
        "success_today": ok_today,
        "failed_today": fail_today,
        "success_rate": _pct(ok_24h, jobs_24h),
        "fail_rate": _pct(fail_24h, jobs_24h),
        "protect_rate": _pct(covered_7d, totals["enabled"], 0),
        "rpo_pass_rate": _pct(rt_green, rt_total, 0) if rt_total else None,
        "rt_total": rt_total,
        "covered_tasks": covered_7d,
        # 综合保护指数：成功率 60% + 覆盖率 40%（无 24h 作业时只用覆盖率），
        # 公式写在页面上，避免"看起来是算出来的分"却无从解释
        "index": (round((ok_24h / jobs_24h) * 60 + (covered_7d / totals["enabled"]) * 40)
                  if jobs_24h and totals["enabled"]
                  else (round(covered_7d / totals["enabled"] * 100) if totals["enabled"] else None)),
    }

    # ---------------- 近 7 天失败分布（按备份类型） ----------------
    fail_group = {k: 0 for k, _l, _i in GROUP_META}
    try:
        for r in db.query("SELECT task_id, COUNT(*) AS n FROM backup_records "
                          "WHERE status='failed' AND started_at>=? GROUP BY task_id",
                          (week_ago,)):
            g = type_map.get(_safe_int(r.get("task_id"))) or "db"
            fail_group[g] = fail_group.get(g, 0) + _safe_int(r.get("n"))
    except Exception:
        pass
    fail_by_group = [{"key": k, "label": label, "count": fail_group.get(k, 0)}
                     for k, label, _i in GROUP_META]

    # ---------------- 实时告警（真实派生：失败作业 / 连续失败 / 从未成功） ----
    alerts = []
    for j in failed_jobs[:10]:
        alerts.append({
            "time": j.get("started_at") or "",
            "scope": j.get("biz_system") or "-",
            "location": j.get("host") or "-",
            "type": "备份失败",
            "status": "未恢复",
            "level": "high",
            "detail": j.get("reason") or "",
        })
    last_ok_map = {}
    try:
        for r in db.query("SELECT task_id, MAX(started_at) AS t FROM backup_records "
                          "WHERE status IN ('success','simulated') GROUP BY task_id"):
            last_ok_map[_safe_int(r.get("task_id"))] = r.get("t")
    except Exception:
        last_ok_map = {}
    for t in tasks:
        if _safe_int(t.get("enabled")) != 1:
            continue
        if (t.get("last_status") or "") != "failed":
            continue
        has_ok = bool(last_ok_map.get(_safe_int(t.get("id"))))
        alerts.append({
            "time": t.get("last_run_at") or t.get("updated_at") or "",
            "scope": t.get("biz_system") or "-",
            "location": t.get("host") or "-",
            "type": "连续失败" if has_ok else "从未成功",
            "status": "未恢复",
            "level": "high" if not has_ok else "mid",
            "detail": t.get("name") or "",
        })
    # 时间倒序（空时间排最后），最多 14 条
    alerts.sort(key=lambda a: a.get("time") or "", reverse=True)
    alerts = alerts[:14]

    return jsonify({
        "success": True,
        "data": {
            "groups": ordered,
            "totals": totals,
            "kpi": kpi,
            "fail_by_group": fail_by_group,
            "alerts": alerts,
            "running_jobs": running_jobs,
            "failed_jobs": failed_jobs,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    })
