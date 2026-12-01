# -*- coding: utf-8 -*-
"""系统/仪表盘/调度/日志/元信息 API。"""
import os
import logging
import threading
import time as _time_mod
from flask import jsonify, request, session
import json

logger = logging.getLogger("api.system")

from auth import login_required, permission_required
from core import models, scheduler, db
from core.engines import supported_types, ENGINE_DISPLAY, engine_meta_map
import config
from . import api_bp


def _sync_types() -> list:
    """同步/迁移插件注册表里的库型（注册即出现，无需改前端）。"""
    try:
        from core.sync.plugins import registry
        return registry.available()
    except Exception:  # noqa: BLE001 - 注册表异常不该让整个 META 挂掉
        return []


def build_meta() -> dict:
    """构建 META 元信息（``GET /api/meta`` 与页面首屏注入共用同一份）。

    抽出来的原因：前端多个页面的「数据库类型下拉」都依赖
    ``BKP.META.db_types``，而它原先只在 ``app.js`` 的 DOMContentLoaded 里
    ``await /api/meta`` 之后才被填充——比它更早执行的页面脚本（sync.js）
    拿到的是空数组，表现为类型下拉一片空白。现在由模板渲染时直接注入
    （见 app.py 的 context_processor + base.html 的 window.__BKP_META__），
    首屏即有数据；接口仍保留给登录后刷新等场景，两边共用本函数避免漂移。
    """
    # 把 config.DEFAULT_PORTS 与适配器声明的 default_port 合并
    default_ports = dict(config.DEFAULT_PORTS or {})
    for t, info in engine_meta_map().items():
        if info.get("default_port") and t not in default_ports:
            default_ports[t] = info["default_port"]
    return {
        "platform": {"name": config.PLATFORM_NAME,
                     "version": config.PLATFORM_VERSION},
        # API 契约信息：规范路径 /api/v1，旧 /api 保留为兼容（弃用）路径
        "api": {"version": "v1",
                "canonical_prefix": "/api/v1",
                "deprecated_prefix": "/api",
                "spec": "/api/v1/openapi.json",
                "docs": "/api/docs",
                "error_contract": ["code", "message", "details"]},
        "db_types": supported_types(),
        # 可迁移/可同步的库型（= 同步插件注册表，供数据迁移页与数据同步页的
        # 类型下拉使用）；与 db_types（备份引擎全集，含 file 等非数据库类型）
        # 区分开，避免下拉里出现选不动的类型或漏掉已支持的类型。
        "sync_types": _sync_types(),
        "display_names": ENGINE_DISPLAY,
        "db_type_meta": engine_meta_map(),
        "default_ports": default_ports,
        "demo_mode": config.DEMO_MODE,
        "scheduler_enabled": config.SCHEDULER_ENABLED,
        "backup_modes": {
            "logical": "逻辑备份（mysqldump / pg_dump / expdp）",
            "physical": "物理备份（XtraBackup / pg_basebackup / RMAN）",
        },
    }


@api_bp.route("/meta", methods=["GET"])
@login_required
def meta():
    return jsonify(build_meta())


@api_bp.route("/system/storage-safety", methods=["GET"])
@login_required
def storage_safety_status():
    """备份落点持久化评估：容器未挂卷（critical/warning）+ 迁移候选目录。

    2026-11-27 现场：备份写在容器可写层，重建容器即全丢，旧实现只在日志文件
    里打一行 warning。这里给出可评估结论 + 可一键迁移的候选目录。
    """
    from core import storage_safety
    try:
        info = storage_safety.assess()
        return jsonify({"success": True, **info})
    except Exception as e:                           # noqa: BLE001
        return jsonify({"success": False, "error": str(e)[:300]}), 500


@api_bp.route("/system/storage-safety/migrate", methods=["POST"])
@permission_required("security.manage")
def storage_safety_migrate():
    """把备份根目录切到已挂载目录，并（默认）搬移既有产物。"""
    from core import storage_safety
    b = request.get_json(silent=True) or {}
    try:
        res = storage_safety.migrate(b.get("target_root"),
                                     move=bool(b.get("move", True)))
        return jsonify({"success": True, **res})
    except (TypeError, ValueError, OSError) as e:
        return jsonify({"success": False, "error": str(e)[:300]}), 400


@api_bp.route("/path-info", methods=["GET"])
@login_required
def path_info():
    """路径透明化：Docker 容器内路径 → 宿主机路径（挂载映射）与丢数据风险提示。

    备份日志弹窗与存储管理页调用，解决「容器里备份成功、宿主机找不到文件」
    的困惑；未挂载卷时给出高优先级警告。
    """
    p = (request.args.get("p") or "").strip()
    from core import platform_env
    info = platform_env.path_transparency(p)
    return jsonify({"success": True, **info})


def _vm_summary() -> dict:
    """虚拟机备份概览（受保护台数 / 恢复点数 / 已纳管平台数）。"""
    try:
        hv = db.query_one("SELECT COUNT(*) AS n FROM vm_hypervisors") or {}
        prot = db.query_one("SELECT COUNT(*) AS n FROM vm_protected") or {}
        rp = db.query_one("SELECT COUNT(*) AS n FROM vm_recovery_points") or {}
        return {"hypervisors": hv.get("n", 0), "protected": prot.get("n", 0),
                "recovery_points": rp.get("n", 0)}
    except Exception:
        return {"hypervisors": 0, "protected": 0, "recovery_points": 0}


def _success_rate_24h(records: list) -> dict:
    """近 24 小时备份成功率（供首页卡片展示与下钻）。

    records 为 list_records 最新在前；按 started_at 解析过滤 24h 窗口。
    """
    from datetime import datetime, timedelta
    cutoff = datetime.now() - timedelta(hours=24)
    total = success = failed = 0
    for r in records:
        raw = r.get("started_at") or ""
        try:
            dt = datetime.fromisoformat(raw)
        except Exception:
            continue
        # started_at 带时区（+08:00），cutoff 为 naive——统一去 tzinfo 再比较
        if dt.tzinfo is not None:
            dt = dt.replace(tzinfo=None)
        if dt < cutoff:
            continue
        total += 1
        st = r.get("status")
        if st == "success":
            success += 1
        elif st in ("failed", "error"):
            failed += 1
    rate = round(success / total * 100, 1) if total else None
    return {"total": total, "success": success, "failed": failed, "rate": rate}


_DASH_CACHE = {"ts": 0.0, "data": None}
_DASH_TTL = 120  # 秒：仪表盘指标进程内缓存。过期后不再同步重算（冷算约 1-3s，
                 # 用户进页面的体感是"转圈等好几秒"），改为 stale-while-revalidate：
                 # 立即返回旧快照 + 后台线程重算刷新（首帧零等待）
_DASH_RECALC = {"running": False}
_DASH_LOCK = threading.Lock()


def _dash_recalc_async():
    """后台重算仪表盘快照（并发去重），完成后更新缓存。"""
    def _job():
        try:
            payload = _dashboard_payload()
            _DASH_CACHE["ts"] = _time_mod.time()
            _DASH_CACHE["data"] = payload
        except Exception:
            logger.debug("仪表盘后台刷新失败", exc_info=True)
        finally:
            _DASH_RECALC["running"] = False
    with _DASH_LOCK:
        if _DASH_RECALC["running"]:
            return
        _DASH_RECALC["running"] = True
    threading.Thread(target=_job, daemon=True).start()


def _with_live(payload: dict) -> dict:
    """把「正在执行 / 即将执行」叠加到缓存快照上。

    这两段是**秒级变化**的：跟着 30s 缓存走会让用户刚点完备份、页面上
    还在显示"暂无正在执行"。所以每次请求都现算（一次 SQL + 少量推算）。
    """
    try:
        data = dict(payload or {})
        data.update(_dashboard_live())
        return data
    except Exception as exc:                                    # noqa: BLE001
        logger.debug("dashboard live 叠加失败: %s", exc)
        return payload


@api_bp.route("/dashboard", methods=["GET"])
@login_required
def dashboard():
    import time as _time
    now = _time.time()
    # ?fresh=1：大屏 5 秒级轮询用，跳过 120s 快照缓存直接重算（一次约 0.15s），
    # 否则"实时刷新"拿到的仍是最多 2 分钟前的聚合数字，属于自欺欺人。
    _fresh = str(request.args.get("fresh") or "").lower() in ("1", "true", "yes", "on")
    if _fresh:
        payload = _dashboard_payload()
        _DASH_CACHE["ts"] = now
        _DASH_CACHE["data"] = payload
        return jsonify(_with_live(payload))
    # 用 .get 而非直接下标：缓存字典被外部清理/重建（测试、未来维护脚本）
    # 时不应把仪表盘打成 500。
    _cached = _DASH_CACHE.get("data")
    _cts = _DASH_CACHE.get("ts") or 0.0
    if _cached is not None and now - _cts < _DASH_TTL:
        return jsonify(_with_live(_cached))
    # 过期：有旧快照立即返回（stale）+ 后台重算（revalidate）——用户永远秒开；
    # 仅服务刚启动无任何快照时才同步算一次
    if _cached is not None:
        _dash_recalc_async()
        return jsonify(_with_live(_cached))
    payload = _dashboard_payload()
    _DASH_CACHE["ts"] = now
    _DASH_CACHE["data"] = payload
    return jsonify(_with_live(payload))


def _dashboard_payload():
    tasks = models.list_tasks(include_secret=False)
    records = models.list_records(limit=500)
    from collections import Counter
    from datetime import datetime
    status_counter = Counter(r["status"] for r in records)
    db_counter = Counter(t["db_type"] for t in tasks)
    total_size = sum((r.get("size_bytes") or 0) for r in records)
    # 口径与授权/配额一致（config.NON_DATABASE_BACKUP_TYPES）：
    # 文件级产物（file/NAS/Docker/K8s/SAN）与对象存储都不属于「数据库备份任务」，
    # 此前只排除 file，导致 NAS/容器/LAN-Free 任务被算进数据库任务卡。
    def _is_db_task(t):
        return (t.get("db_type") or "") not in config.NON_DATABASE_BACKUP_TYPES

    db_task_count = sum(1 for t in tasks if _is_db_task(t))
    # 「文件备份任务」卡点击下钻到 /file_backup（该页只列 db_type=file），
    # 计数必须与目标页一致；其它文件级类型（NAS/容器/LAN-Free）各有独立入口。
    file_task_count = sum(1 for t in tasks if t.get("db_type") == "file")
    total_size_gb = round(total_size / (1024 ** 3), 2)
    # ---- 运营态势指标（保护/RPO/趋势/风险/容量/实时/告警） ----
    insights = _insights(tasks, records, total_size)
    # ---- 综合健康评分 (0~100) ----
    health, health_details = _calc_health(tasks, records, insights)
    # ---- 压缩率统计 ----
    compression_ratio = 0
    try:
        import os
        compressed = sum(1 for r in records if (r.get("backup_path") or "").endswith(".gz"))
        comp_ratio = round(compressed / max(len(records), 1) * 100)
    except Exception:
        comp_ratio = 0
    # ---- 构造任务名/业务系统 索引（recent_records 展示用） ----
    task_name_map = {t["id"]: t.get("name") for t in tasks}
    task_biz_map = {t["id"]: t.get("biz_system") or t.get("name") for t in tasks}
    task_host_map = {t["id"]: t.get("host") for t in tasks}
    task_mode_map = {t["id"]: t.get("backup_mode") for t in tasks}
    # ---- 存储池加密任务数（extra_options.encrypt_pool === true） ----
    encrypt_pool_tasks = 0
    for t in tasks:
        try:
            _eo = json.loads(t.get("extra_options") or "{}")
        except Exception:
            _eo = {}
        if _eo.get("encrypt_pool") is True:
            encrypt_pool_tasks += 1

    def _enrich(r: dict) -> dict:
        """在 record dict 上补仪表盘需要的展示字段（中文 + 关联任务信息）。"""
        tid = r.get("task_id")
        mode = r.get("backup_mode") or task_mode_map.get(tid) or ""
        return {
            "id": r.get("id"),
            "task_id": tid,
            "task_name": task_name_map.get(tid) or "-",
            "biz_system": task_biz_map.get(tid) or "-",
            "host_ip": r.get("host_ip") or task_host_map.get(tid) or "-",
            "db_type": r.get("db_type"),
            "db_type_display": r.get("db_type_display") or config.DB_DISPLAY_NAMES.get(r.get("db_type"), r.get("db_type") or "-"),
            "backup_type": r.get("backup_type"),
            "backup_type_display": r.get("backup_type_display") or config.BACKUP_TYPE_DISPLAY_NAMES.get(r.get("backup_type"), r.get("backup_type") or "-"),
            "backup_mode": mode,
            "backup_mode_display": config.BACKUP_MODE_DISPLAY_NAMES.get(mode, mode or "-"),
            "status": r.get("status"),
            "status_display": config.BACKUP_STATUS_DISPLAY_NAMES.get(r.get("status"), r.get("status") or "-"),
            "duration_sec": r.get("duration_sec"),
            "size_bytes": r.get("size_bytes"),
            "size_human": r.get("size_human") or db.human_size(r.get("size_bytes") or 0),
            "started_at": r.get("started_at"),
        }

    recent = [_enrich(r) for r in records[:10]]

    # ---- 业务系统/主机保护态势（大屏 TOP：按 业务系统+IP 聚合近 500 次作业） ----
    # 大屏要回答"哪个业务哪台机器有没有问题"——只给任务名/次数定位不了，
    # 这里按（业务系统, IP）聚合成功/失败计数，失败>0 的行大屏红色警示。
    biz_top = []
    try:
        _biz_map = {t["id"]: (t.get("biz_system") or "-") for t in tasks}
        _host_map = {t["id"]: (t.get("host") or "-") for t in tasks}
        agg = {}
        for r in records:
            tid = r.get("task_id")
            key = (_biz_map.get(tid) or "-", _host_map.get(tid) or "-")
            a = agg.setdefault(key, {"biz_system": key[0], "host_ip": key[1],
                                     "success": 0, "failed": 0, "last_failed_at": ""})
            st = r.get("status")
            if st == "failed":
                a["failed"] += 1
                if not a["last_failed_at"] or str(r.get("started_at") or "") > a["last_failed_at"]:
                    a["last_failed_at"] = str(r.get("started_at") or "")
            elif st in ("success", "simulated", "running"):
                a["success"] += 1
        biz_top = sorted(agg.values(), key=lambda x: -(x["success"] + x["failed"]))[:8]
        for a in biz_top:
            a["total"] = a["success"] + a["failed"]
            a["has_problem"] = a["failed"] > 0
    except Exception:
        biz_top = []
    payload = {
        "task_count": len(tasks),
        "db_task_count": db_task_count,
        "file_task_count": file_task_count,
        "record_count": len(records),
        # ---- 备份任务成功率（近 24h，页面卡片可下钻到记录明细） ----
        "success_rate_24h": _success_rate_24h(records),
        # ---- 备份对象全景（对象存储 / 虚拟机，卡片可下钻） ----
        "os_task_count": sum(1 for t in tasks if t.get("db_type") == "object_storage"),
        "vm_summary": _vm_summary(),
        "status_counter": {
            k: v for k, v in dict(status_counter).items()
        },
        "status_counter_display": {
            k: config.BACKUP_STATUS_DISPLAY_NAMES.get(k, k)
            for k, v in dict(status_counter).items()
        },
        "db_counter": dict(db_counter),
        "db_counter_display": {
            k: config.DB_DISPLAY_NAMES.get(k, k)
            for k, v in dict(db_counter).items()
        },
        "total_size": total_size,
        "total_size_gb": total_size_gb,
        "total_size_human": db.human_size(total_size),
        "recent_records": recent,
        "recent_tasks": tasks[:5],
        "biz_top": biz_top,
        "health_score": health,
        "health_details": health_details,
        "compression_pct": comp_ratio,
        "encrypt_pool_tasks": encrypt_pool_tasks,
        # ---- 运营态势（保护 / 合规 / 趋势 / 风险 / 容量 / 实时 / 告警） ----
        "protection": insights.get("protection") or {},
        "rpo": insights.get("rpo") or {},
        "trend": insights.get("trend") or [],
        "attention": insights.get("attention") or [],
        "recovery": insights.get("recovery") or {},
        "capacity": insights.get("capacity") or {},
        "rt": insights.get("rt") or {},
        "alerts": insights.get("alerts") or {},
        "next_runs": insights.get("next_runs") or [],
        # ---- 本轮补齐的四项指标 ----
        "drills": insights.get("drills") or {},
        "replication": insights.get("replication") or {},
        "wow": insights.get("wow") or {},
        "objects": insights.get("objects") or {},
    }
    return payload


def _parse_dt(val):
    """把记录时间解析为 aware datetime。

    库里存的是带时区偏移的本地时间（如 2026-09-16T19:40:48+08:00，见 db.now_iso），
    必须用 fromisoformat 保留偏移后再比较；旧实现用 datetime.utcnow() 与之相减，
    东八区会恒定偏差 8 小时，导致"最近备份时效"判定失真。
    """
    if not val:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(val))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        return datetime.strptime(str(val)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _iso(ts) -> str:
    """把各类时间表示统一成可排序的 ISO 字符串（带本地时区）。

    policy_schedule 推算出来的是 ``2026-11-14 10:28``（空格、无时区），
    APScheduler 给的是 ``2026-11-13T22:28:40+08:00``。字符串排序时
    空格(0x20) < 'T'(0x54)，混排会把"明天 10:28"错排到今天之前——
    统一归一后再排序，前端也能直接 new Date() 解析。
    """
    if ts is None or ts == "":
        return ""
    from datetime import datetime
    if hasattr(ts, "isoformat"):
        try:
            return ts.isoformat()
        except Exception:
            return str(ts)
    s = str(ts).strip().replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return s
    if dt.tzinfo is None:
        # 无时区 → 按平台本地偏移补齐，避免与带时区的时间混排错序
        try:
            off = db.now_iso()[-6:]
            if off and off[0] in "+-" and ":" in off:
                return s + off
        except Exception:
            pass
    return s


def _elapsed_sec(val) -> int:
    """已运行秒数（本地时间口径，兼容 ISO 与空格两种写法）。"""
    from datetime import datetime
    s = str(val or "").strip().replace("T", " ")[:19]
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return max(0, int((datetime.now() - datetime.strptime(s, fmt)).total_seconds()))
        except Exception:
            continue
    return None


def _dashboard_live() -> dict:
    """仪表盘「正在执行 / 即将执行」——**不吃缓存**的实时数据。

    背景（2026-11-13）：原「即将执行」只读 APScheduler 的 jobs，而平台里绝大多数
    任务 schedule_type 是 ``manual``/空串（不注册调度器），于是卡片永远显示
    “暂无已排程任务”；同时「正在执行」这一段根本不存在，运维看不到谁在跑。

    这里改为三段合并、全部实算：

    1. **正在执行**：``backup_records.status='running'`` 的作业（含已运行时长）
       + 实时保护守护运行中的数量；
    2. **即将执行**：APScheduler 已注册作业的 ``next_run_time``（最准）∪
       任务自身 ``schedule_type=cron/interval`` 推算 ∪ 绑定策略的
       ``policy_schedule.next_fire_times`` 推算；
    3. 两者都按时间排序、去重、限量返回。

    诚实边界：``manual`` 任务不会被凭空排进"即将执行"——没配调度就是没计划。
    """
    from datetime import datetime, timezone

    out = {"running": [], "next_runs": [], "running_count": 0,
           "rt_running": 0, "generated_at": db.now_iso()}

    # ---- ① 正在执行（备份作业） ----
    try:
        rows = db.query(
            "SELECT r.id, r.task_id, r.backup_type, r.started_at, r.status, "
            "       t.name AS task_name, t.db_type, t.host "
            "FROM backup_records r LEFT JOIN backup_tasks t ON t.id = r.task_id "
            "WHERE r.status='running' ORDER BY r.id DESC LIMIT 20") or []
        for r in rows:
            # 时长按**本地时间**比较：备份记录的 started_at 有两种写法
            # （`2026-11-13T22:16:12+08:00` 与 `2026-11-13 22:29:12`），
            # 用 UTC now 去减本地 naive 时间会算出 -28800 秒这种负时长。
            elapsed = _elapsed_sec(r.get("started_at"))
            out["running"].append({
                "record_id": r.get("id"), "task_id": r.get("task_id"),
                "name": r.get("task_name") or ("task_%s" % r.get("task_id")),
                "db_type": r.get("db_type") or "", "host": r.get("host") or "",
                "backup_type": r.get("backup_type") or "",
                "started_at": r.get("started_at"), "elapsed_sec": elapsed,
                "kind": "backup",
            })
    except Exception as exc:                                    # noqa: BLE001
        logger.debug("dashboard running 计算失败: %s", exc)

    # ---- ② 实时保护守护运行中 ----
    try:
        row = db.query_one(
            "SELECT COUNT(*) AS c FROM backup_tasks "
            "WHERE enabled=1 AND rt_enabled=1")
        out["rt_running"] = int((row or {}).get("c") or 0)
    except Exception:
        out["rt_running"] = 0

    out["running_count"] = len(out["running"])

    # ---- ③ 即将执行（三来源合并） ----
    seen = set()
    items = []

    def _push(task_id, name, next_at, source, extra=None):
        if not next_at:
            return
        key = (task_id, str(next_at)[:16])
        if key in seen:
            return
        seen.add(key)
        it = {"task_id": task_id, "name": name, "next_at": next_at,
              "source": source}
        if extra:
            it.update(extra)
        items.append(it)

    # 3a) APScheduler 已注册作业（最准）——**只保留能映射到真实备份任务的作业**。
    # 调度器里还跑着 runtime_heartbeat / backup_cleanup / gfs_cleanup /
    # netdev_auto_backup / ferry_inbox 等系统维护作业，把它们混进"备份计划"会误导。
    try:
        task_map = {}
        for t in db.query("SELECT id, name, db_type FROM backup_tasks") or []:
            task_map[int(t["id"])] = t
        for j in (scheduler.scheduler_status() or {}).get("jobs") or []:
            jid = str(j.get("id") or "")
            tid = None
            for sep in ("_", "-"):
                tail = jid.rsplit(sep, 1)[-1]
                if tail.isdigit() and int(tail) in task_map:
                    tid = int(tail)
                    break
            if not tid:
                continue                     # 系统维护作业：不进备份计划列表
            _push(tid, task_map[tid].get("name") or jid, _iso(j.get("next_run")),
                  "scheduler", {"db_type": task_map[tid].get("db_type")})
    except Exception as exc:                                    # noqa: BLE001
        logger.debug("dashboard next_runs(scheduler) 失败: %s", exc)

    # 3b) 任务自身调度（cron / interval）→ 用 policy_schedule 统一推算
    try:
        from core import policy_schedule as _ps
        rows = db.query(
            "SELECT id, name, schedule_type, cron_expr, interval_minutes, "
            "       mixed_backup, full_schedule_type, full_schedule_days, "
            "       full_schedule_expr, policy_id "
            "FROM backup_tasks WHERE enabled=1 "
            "AND schedule_type IN ('cron','interval') LIMIT 200") or []
        for t in rows:
            sched = {
                "enabled": True,
                "type": "cron" if str(t.get("schedule_type")) == "cron" else "interval",
                "cron_expr": t.get("cron_expr") or "",
                "interval_minutes": int(t.get("interval_minutes") or 1440),
                "full_mode": "mixed" if t.get("mixed_backup") else "full_only",
                "full_type": "cron" if str(t.get("full_schedule_type")) == "cron" else "week",
                "full_days": [int(x) for x in str(t.get("full_schedule_days") or "").replace(" ", "").split(",")
                              if x.strip().isdigit()],
                "full_cron_expr": t.get("full_schedule_expr") or "",
            }
            for nt in _ps.next_fire_times(sched, 1)[:1]:
                _push(t.get("id"), t.get("name"), _iso(nt),
                      "policy" if t.get("policy_id") else "task",
                      {"db_type": t.get("db_type")})
    except Exception as exc:                                    # noqa: BLE001
        logger.debug("dashboard next_runs(任务调度) 失败: %s", exc)

    # 3c) 绑定策略的任务（策略改了而任务的 schedule_type 尚未落库时兜底）
    try:
        from core import policy_schedule as _ps
        rows = db.query(
            "SELECT id, name, backup_strategy FROM protection_policies "
            "WHERE enabled=1 AND id IN (SELECT DISTINCT policy_id FROM backup_tasks "
            "WHERE enabled=1 AND policy_id IS NOT NULL)") or []
        for pol in rows:
            bs = pol.get("backup_strategy") or {}
            if isinstance(bs, str):
                try:
                    bs = json.loads(bs)
                except Exception:
                    bs = {}
            names = db.query(
                "SELECT id, name FROM backup_tasks WHERE enabled=1 AND policy_id=? "
                "LIMIT 20", (pol.get("id"),)) or []
            nxts = _ps.next_fire_times(bs, 1)
            if not nxts:
                continue
            for t in names:
                _push(t.get("id"), t.get("name"), _iso(nxts[0]), "policy")
    except Exception as exc:                                    # noqa: BLE001
        logger.debug("dashboard next_runs(策略) 失败: %s", exc)

    items.sort(key=lambda x: str(x.get("next_at")))
    out["next_runs"] = items[:6]
    return out


def _insights(tasks, records, total_size):
    """首页"运营态势"指标（对标 Veeam / Commvault / Rubrik 的保护与合规视图）。

    返回保护覆盖、RPO 合规、近 7 天趋势、待处理风险、恢复点窗口、容量预测、
    实时保护状态、告警概览、即将执行任务。全部取真实数据；任一段出错只丢该段，
    不影响仪表盘其余部分。
    """
    from datetime import datetime, timezone, timedelta
    out = {
        "protection": {}, "rpo": {}, "trend": [], "attention": [],
        "recovery": {}, "capacity": {}, "rt": {}, "alerts": {}, "next_runs": [],
        # 补齐此前"明确未实现"的四项首页指标（演练通过率 / 副本复制成功率 /
        # 环比 / 保护对象覆盖率），口径见各自计算段注释。
        "drills": {}, "replication": {}, "wow": {}, "objects": {},
    }
    now = datetime.now().astimezone()

    # ---- 任务索引：IP / 业务系统（大屏与关注列表要能定位到"哪台机器哪个业务"） ----
    tinfo = {}
    for t in tasks:
        try:
            tinfo[t.get("id")] = {
                "host_ip": t.get("host") or "-",
                "biz_system": t.get("biz_system") or "-",
                "name": t.get("name") or "",
            }
        except Exception:
            pass

    def _tmeta(tid):
        info = tinfo.get(tid) or {}
        return info.get("host_ip") or "-", info.get("biz_system") or "-"

    # ---- 每个任务最近的**成功**备份时间 ----
    # 注意：不能用入参 records（只取最近 500 条）来判断"某任务是否被保护过"——
    # 压测/高频任务会挤占样本，导致绝大多数任务被误判为"从未备份"。
    # 这里直接按 task_id 聚合全表，结果才真实。
    last_ok = {}
    try:
        for row in db.query(
                "SELECT task_id, MAX(COALESCE(finished_at, started_at)) AS t "
                "FROM backup_records WHERE status IN ('success','simulated') "
                "GROUP BY task_id"):
            dt = _parse_dt(row.get("t"))
            if dt:
                last_ok[row.get("task_id")] = dt
    except Exception as exc:
        logger.debug("last_ok 聚合失败: %s", exc)

    # 1) 保护态势：启用任务中"已有成功备份"的占比
    try:
        enabled_tasks = [t for t in tasks if t.get("enabled")]
        protected = [t for t in enabled_tasks if last_ok.get(t.get("id"))]
        out["protection"] = {
            "total": len(tasks),
            "enabled": len(enabled_tasks),
            "protected": len(protected),
            "unprotected": len(enabled_tasks) - len(protected),
            "coverage_pct": round(len(protected) / max(len(enabled_tasks), 1) * 100),
        }
    except Exception as exc:
        logger.debug("protection 计算失败: %s", exc)

    # 2) RPO 合规：启用任务最近成功备份是否超出其 RPO 目标（rpo_target_min）
    try:
        items = []
        compliant = 0
        for t in [x for x in tasks if x.get("enabled")]:
            tid = t.get("id")
            try:
                target = int(t.get("rpo_target_min") or 0) or 1440  # 缺省按 24h
            except Exception:
                target = 1440
            dt = last_ok.get(tid)
            if not dt:
                items.append({
                    "task_id": tid, "name": t.get("name") or f"task_{tid}",
                    "last_ok_at": None, "age_min": None,
                    "target_min": target, "overdue_min": None, "never": True,
                })
                continue
            age_min = int((now - dt).total_seconds() // 60)
            overdue = age_min - target
            if overdue <= 0:
                compliant += 1
            items.append({
                "task_id": tid, "name": t.get("name") or f"task_{tid}",
                "last_ok_at": dt.isoformat(), "age_min": age_min,
                "target_min": target, "overdue_min": max(overdue, 0), "never": False,
            })
        enabled_n = max(len([x for x in tasks if x.get("enabled")]), 1)
        out["rpo"] = {
            "enabled": len([x for x in tasks if x.get("enabled")]),
            "compliant": compliant,
            "violated": len(items) - compliant,
            "rate_pct": round(compliant / enabled_n * 100),
            "items": sorted(items, key=lambda x: (-(x["overdue_min"] or 0), x["name"]))[:8],
        }
    except Exception as exc:
        logger.debug("rpo 计算失败: %s", exc)

    # 3) 近 7 天备份趋势（成功 / 失败）——同样走 SQL 全表聚合
    try:
        buckets = []
        for i in range(6, -1, -1):
            day = (now - timedelta(days=i)).date()
            buckets.append({"date": day.isoformat(), "success": 0, "failed": 0, "total": 0})
        idx = {b["date"]: b for b in buckets}
        since = (now - timedelta(days=7)).date().isoformat()
        for row in db.query(
                "SELECT substr(started_at,1,10) AS d, "
                "SUM(CASE WHEN status IN ('success','simulated') THEN 1 ELSE 0 END) AS ok, "
                "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS bad, COUNT(*) AS n "
                "FROM backup_records WHERE substr(started_at,1,10) >= ? GROUP BY d", (since,)):
            b = idx.get(row.get("d"))
            if b:
                b["success"] = row.get("ok") or 0
                b["failed"] = row.get("bad") or 0
                b["total"] = row.get("n") or 0
        out["trend"] = buckets
    except Exception as exc:
        logger.debug("trend 计算失败: %s", exc)

    # 4) 待处理风险（逾期 / 从未备份 / 最近失败 / 实时异常 / 缺调度）
    try:
        att = []
        for it in (out["rpo"].get("items") or []):
            _ip, _biz = _tmeta(it["task_id"])
            if it.get("never"):
                att.append({"kind": "never", "severity": "high", "task_id": it["task_id"],
                            "title": it["name"], "host_ip": _ip, "biz_system": _biz,
                            "detail": f"启用任务从未成功备份（RPO 目标 {it['target_min']} 分钟）"})
            elif (it.get("overdue_min") or 0) > 0:
                hrs = round((it["age_min"] or 0) / 60, 1)
                att.append({"kind": "rpo", "severity": "high", "task_id": it["task_id"],
                            "title": it["name"], "host_ip": _ip, "biz_system": _biz,
                            "detail": f"已 {hrs}h 未成功备份，超出 RPO 目标 {it['target_min']} 分钟"})
        # 「备份失败」只保留**该任务最近一次执行仍失败**的：下次跑成功即视为已恢复，
        # 不应继续挂在关注列表/大屏上（用户口径 2026-12-01）。
        # 注意入参 records 只是最近 500 条的样本，同一任务可能有多条历史失败记录，
        # 直接遍历会把「早已恢复」的任务一直报警。
        latest_rec = {}
        for r in records:
            tid = r.get("task_id")
            if tid is None:
                continue
            cur = latest_rec.get(tid)
            if cur is None:
                latest_rec[tid] = r
                continue
            try:
                a = _parse_dt(r.get("started_at"))
                b = _parse_dt(cur.get("started_at"))
                if a and b and a > b:
                    latest_rec[tid] = r
            except Exception:
                pass
        failed_n = 0
        for tid, r in latest_rec.items():
            if r.get("status") != "failed":
                continue
            if len(att) >= 12 or failed_n >= 4:
                break
            tname = next((t.get("name") for t in tasks if t.get("id") == tid),
                         f"task_{tid}")
            _ip, _biz = _tmeta(tid)
            att.append({"kind": "failed", "severity": "medium", "task_id": tid,
                        "title": tname, "host_ip": _ip, "biz_system": _biz,
                        "detail": f"最近一次备份失败于 {str(r.get('started_at') or '')[:16]}"})
            failed_n += 1
        no_sched = [t for t in tasks if t.get("enabled")
                    and t.get("schedule_type") in (None, "none", "")]
        if no_sched:
            att.append({"kind": "sched", "severity": "low", "task_id": None,
                        "title": f"{len(no_sched)} 个启用任务未配调度",
                        "detail": "不会自动执行备份，需补配调度或停用"})
        # 保护目标缺口（P0-2 目标驱动收口：RPO→CDP / 间隔 / 异地）
        try:
            from core.goals import protection_gaps
            pg = protection_gaps()
            out["protection_gaps"] = {"fail_count": pg["fail_count"],
                                      "warn_count": pg["warn_count"]}
            for g in pg["gaps"]:
                if len(att) >= 12:
                    break
                _ip, _biz = _tmeta(g.get("task_id"))
                att.append({"kind": f"goal_{g['code']}",
                            "task_id": g.get("task_id"),
                            "severity": "high" if g["level"] == "fail" else "medium",
                            "title": g.get("task_name"), "host_ip": _ip,
                            "biz_system": _biz,
                            "detail": g.get("message")})
        except Exception as exc:
            logger.debug("protection gaps 计算失败: %s", exc)
        out["attention"] = att[:12]
    except Exception as exc:
        logger.debug("attention 计算失败: %s", exc)

    # 5) 恢复点窗口：全部成功恢复点覆盖的时间跨度
    try:
        row = db.query_one(
            "SELECT MIN(COALESCE(finished_at, started_at)) AS oldest, "
            "MAX(COALESCE(finished_at, started_at)) AS latest, COUNT(*) AS n "
            "FROM backup_records WHERE status IN ('success','simulated')") or {}
        oldest, latest = _parse_dt(row.get("oldest")), _parse_dt(row.get("latest"))
        out["recovery"] = {
            "points": row.get("n") or 0,
            "latest_at": latest.isoformat() if latest else None,
            "oldest_at": oldest.isoformat() if oldest else None,
            "window_hours": round((latest - oldest).total_seconds() / 3600, 1)
            if (oldest and latest) else 0,
        }
    except Exception as exc:
        logger.debug("recovery 计算失败: %s", exc)

    # 6) 容量与增长预测（备份目录所在磁盘）
    try:
        import shutil
        root = config.BACKUP_ROOT or "/opt/backup-platform"
        usage_root = os.path.abspath(root)
        while usage_root and not os.path.isdir(usage_root):
            parent = os.path.dirname(usage_root)
            if parent == usage_root:
                usage_root = "/"
                break
            usage_root = parent
        usage = shutil.disk_usage(usage_root)
        degraded_capacity = os.path.abspath(usage_root) != os.path.abspath(root)
        since = (now - timedelta(days=7)).date().isoformat()
        growth_bytes = 0
        try:
            grow = db.query_one(
                "SELECT COALESCE(SUM(size_bytes),0) AS s FROM backup_records "
                "WHERE substr(started_at,1,10) >= ?", (since,)) or {}
            growth_bytes = int(grow.get("s") or 0)
        except Exception:
            growth_bytes = 0
        per_day = growth_bytes / 7.0 if growth_bytes else 0
        used_pct = round(usage.used / max(usage.total, 1) * 100)
        out["capacity"] = {
            "used_bytes": usage.used, "total_bytes": usage.total, "free_bytes": usage.free,
            "total_human": db.human_size(usage.total),
            "used_human": db.human_size(usage.used), "free_human": db.human_size(usage.free),
            "backup_bytes": total_size, "backup_human": db.human_size(total_size),
            "growth_7d_bytes": growth_bytes, "growth_7d_human": db.human_size(growth_bytes),
            "growth_per_day_bytes": int(per_day),
            "eta_days": int(usage.free // per_day) if per_day > 0 else None,
            "used_pct": used_pct,
            "used_percent": round(usage.used / usage.total * 100, 1) if usage.total else 0,
            "usage_path": usage_root,
            "degraded": degraded_capacity,
        }
    except Exception as exc:
        logger.debug("capacity 计算失败: %s", exc)

    # 7) 实时保护（CDP / 日志流）运行状态
    # 仪表盘只需要计数 + top5 概览——直接查 rt_capture_state 一张表组装，
    # 不走 monitor.of()（此前对每个 rt 任务逐个查询且各建 SQLite 连接，
    # 79 任务约 0.5s，是仪表盘冷启动 3s+ 的主因之一）
    try:
        rows = models.list_rt_tasks(only_enabled=True)
        state_rows = db.query(
            "SELECT task_id, daemon_status, degrade_reason FROM rt_capture_state")
        state_map = {int(r["task_id"]): r for r in state_rows}
        rt_items, running, degraded = [], 0, 0
        for row in rows:
            tid = int(row.get("id") or 0)
            if tid <= 0:
                continue
            st = ((state_map.get(tid) or {}).get("daemon_status") or "").lower()
            if st == "running":
                running += 1
            else:
                degraded += 1
            _ip, _biz = _tmeta(tid)
            rt_items.append({"task_id": tid, "name": row.get("name") or f"task_{tid}",
                             "host_ip": _ip, "biz_system": _biz,
                             "status": st or "unknown",
                             "reason": ((state_map.get(tid) or {}).get("degrade_reason") or "")[:120]})
        out["rt"] = {"total": len(rt_items), "running": running, "degraded": degraded,
                     "items": rt_items[:5]}
    except Exception as exc:
        logger.debug("rt 计算失败: %s", exc)

    # 8) AI 告警概览
    try:
        from core import ai_alert as ai_engine
        stats = ai_engine.AIPredictor().get_prediction_stats(days=7) or {}
        latest = stats.get("latest") or {}
        lvl = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        metrics = []
        for name, info in latest.items():
            lv = (info or {}).get("risk_level") or ""
            if lv in lvl:
                lvl[lv] += 1
            metrics.append({"metric": name, "risk_level": lv,
                            "risk_score": (info or {}).get("risk_score")})
        out["alerts"] = {"critical": lvl["critical"], "high": lvl["high"],
                         "medium": lvl["medium"], "low": lvl["low"],
                         "total": len(latest), "metrics": metrics}
    except Exception as exc:
        logger.debug("alerts 计算失败: %s", exc)

    # 9) 即将执行的调度任务
    try:
        jobs = []
        for j in (scheduler.scheduler_status() or {}).get("jobs") or []:
            nxt = j.get("next_run")
            jid = str(j.get("id") or "")
            tid = None
            for sep in ("_", "-"):
                if sep in jid and jid.rsplit(sep, 1)[-1].isdigit():
                    tid = int(jid.rsplit(sep, 1)[-1])
                    break
            if tid and nxt:
                jobs.append({"task_id": tid,
                             "name": next((t.get("name") for t in tasks if t.get("id") == tid),
                                          f"task_{tid}"),
                             "next_at": nxt})
        jobs.sort(key=lambda x: x["next_at"])
        out["next_runs"] = jobs[:5]
    except Exception as exc:
        logger.debug("next_runs 计算失败: %s", exc)

    # 10) 恢复演练通过率（drill）——备份"可恢复性"的可信证据。
    # 通过率只按**已出结果**的演练计算（success/failed），pending/running 不计入分母，
    # 否则刚建完未跑的演练会把通过率稀释成假象。
    try:
        cnt = {}
        for row in db.query("SELECT status, COUNT(*) AS n FROM drills GROUP BY status"):
            cnt[str(row.get("status") or "unknown").lower()] = int(row.get("n") or 0)
        passed = cnt.get("success", 0) + cnt.get("passed", 0)
        failed = cnt.get("failed", 0)
        finished = passed + failed
        avg_score = None
        try:
            _s = db.query_one("SELECT AVG(score) AS s FROM drills WHERE score IS NOT NULL") or {}
            avg_score = round(float(_s.get("s")), 1) if _s.get("s") is not None else None
        except Exception:
            avg_score = None
        items = []
        for r in db.query(
                "SELECT id, name, status, score, task_id, finished_at, scheduled_at "
                "FROM drills ORDER BY COALESCE(finished_at, started_at, scheduled_at) DESC "
                "LIMIT 8"):
            items.append({
                "id": r.get("id"), "name": r.get("name"), "status": r.get("status"),
                "score": r.get("score"), "task_id": r.get("task_id"),
                "finished_at": r.get("finished_at") or r.get("scheduled_at"),
            })
        last_dt = _parse_dt(items[0]["finished_at"]) if items else None
        interval_days = 90
        try:
            _cfg = db.query_one(f"SELECT value FROM system_config WHERE {db.qcol('key')}='drill_schedule'")
            if _cfg and _cfg.get("value"):
                interval_days = int((json.loads(_cfg["value"]) or {}).get("interval_days") or 90)
        except Exception:
            interval_days = 90
        overdue_days = int((now - last_dt).days) if last_dt else None
        out["drills"] = {
            "total": sum(cnt.values()), "passed": passed, "failed": failed,
            "finished": finished,
            "pass_rate_pct": round(passed / finished * 100) if finished else None,
            "avg_score": avg_score,
            "last_at": last_dt.isoformat() if last_dt else None,
            "interval_days": interval_days, "overdue_days": overdue_days,
            "is_overdue": (overdue_days is None) or (overdue_days > interval_days),
            "items": items,
        }
    except Exception as exc:
        logger.debug("drills 计算失败: %s", exc)

    # 11) 副本 / 异地复制成功率（L1→L2→L3 与磁带）
    # 口径：近 7 天成功备份中，storage_tier 含远端层级（minio/s3/tape）的比例。
    # 未配置任何远端目标时 rate_pct 返回 None（而不是 0%）——"没配副本"与
    # "配了但全失败"是两件事，混为一谈会误报。
    try:
        days = 7
        since_iso = (now - timedelta(days=days)).isoformat()
        targets = []
        for t in (db.query("SELECT id, name, type, tier, last_error FROM storage_targets "
                           "WHERE enabled=1 ORDER BY tier, id") or []):
            targets.append({"id": t.get("id"), "name": t.get("name"), "type": t.get("type"),
                            "tier": t.get("tier"), "last_error": (t.get("last_error") or "")[:200]})
        remote_types = ("minio", "s3", "tape")
        has_remote = any((t.get("type") in remote_types) for t in targets)
        name_map = {t.get("id"): t.get("name") for t in tasks}
        ok_n = not_n = 0
        unreplicated = []
        for r in db.query(
                "SELECT id, task_id, started_at, size_bytes, storage_tier FROM backup_records "
                "WHERE status IN ('success','simulated') "
                "AND COALESCE(finished_at, started_at) >= ? "
                "ORDER BY COALESCE(finished_at, started_at) DESC", (since_iso,)):
            tier = str(r.get("storage_tier") or "")
            if any(x in tier for x in remote_types):
                ok_n += 1
            else:
                not_n += 1
                if len(unreplicated) < 10:
                    unreplicated.append({
                        "record_id": r.get("id"), "task_id": r.get("task_id"),
                        "task_name": name_map.get(r.get("task_id")) or f"task_{r.get('task_id')}",
                        "storage_tier": tier or "local",
                        "started_at": r.get("started_at"),
                        "size_human": db.human_size(r.get("size_bytes") or 0),
                    })
        total = ok_n + not_n
        out["replication"] = {
            "window_days": days, "targets": targets, "has_remote_target": has_remote,
            "total": total, "replicated": ok_n, "not_replicated": not_n,
            "rate_pct": round(ok_n / total * 100) if (total and has_remote) else None,
            "failed_targets": [t for t in targets if t.get("last_error")],
            "unreplicated_items": unreplicated,
        }
    except Exception as exc:
        logger.debug("replication 计算失败: %s", exc)

    # 12) 环比：本周 vs 上周（两个 7 天窗口口径一致才可比；不足两周数据时 delta 为 None）
    try:
        def _window(d_from, d_to):
            row = db.query_one(
                "SELECT SUM(CASE WHEN status IN ('success','simulated') THEN 1 ELSE 0 END) AS ok, "
                "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS bad, COUNT(*) AS n "
                "FROM backup_records WHERE substr(started_at,1,10) >= ? AND substr(started_at,1,10) < ?",
                (d_from, d_to)) or {}
            ok, bad = int(row.get("ok") or 0), int(row.get("bad") or 0)
            fin = ok + bad
            return {"ok": ok, "bad": bad, "total": int(row.get("n") or 0),
                    "finished": fin, "rate_pct": round(ok / fin * 100) if fin else None}

        today = now.date()
        cur_from = (today - timedelta(days=6)).isoformat()
        cur_to = (today + timedelta(days=1)).isoformat()
        prev_from = (today - timedelta(days=13)).isoformat()
        prev_to = cur_from
        cur, prev = _window(cur_from, cur_to), _window(prev_from, prev_to)
        delta = None
        if cur["rate_pct"] is not None and prev["rate_pct"] is not None:
            delta = cur["rate_pct"] - prev["rate_pct"]
        out["wow"] = {
            "current": cur, "previous": prev, "delta_pp": delta,
            "current_label": f"{cur_from} ~ {today.isoformat()}",
            "previous_label": f"{prev_from} ~ {(today - timedelta(days=7)).isoformat()}",
        }
    except Exception as exc:
        logger.debug("wow 计算失败: %s", exc)

    # 13) 保护对象覆盖率（实例级 / 库级）
    # 任务级覆盖会把"同一库配了 3 个任务"重复计数，掩盖真正的保护缺口，
    # 因此按 (host, db_name) 归并为库级对象、按 host 归并为实例对象。
    try:
        obj, inst = {}, {}
        for t in tasks:
            # 覆盖率只统计「数据库实例/库」对象：非数据库负载（文件/NAS/容器/
            # 对象存储/LAN-Free）没有库名概念，混进来会把桶名、目录路径当成
            # 「库」计入保护对象，虚高覆盖率。
            if (t.get("db_type") or "") in config.NON_DATABASE_BACKUP_TYPES:
                continue
            host = (t.get("host") or "-").strip() or "-"
            dbn = (t.get("db_name") or "-").strip() or "-"
            dt = last_ok.get(t.get("id"))
            o = obj.setdefault((host, dbn), {"host": host, "db_name": dbn, "tasks": 0,
                                             "covered": False, "last_ok_at": None})
            o["tasks"] += 1
            i = inst.setdefault(host, {"host": host, "tasks": 0, "dbs": set(),
                                       "covered": False, "last_ok_at": None})
            i["tasks"] += 1
            i["dbs"].add(dbn)
            if dt:
                iso = dt.isoformat()
                o["covered"] = True
                i["covered"] = True
                if (o["last_ok_at"] is None) or iso > o["last_ok_at"]:
                    o["last_ok_at"] = iso
                if (i["last_ok_at"] is None) or iso > i["last_ok_at"]:
                    i["last_ok_at"] = iso
        db_total = len(obj)
        db_covered = sum(1 for v in obj.values() if v["covered"])
        inst_total = len(inst)
        inst_covered = sum(1 for v in inst.values() if v["covered"])
        out["objects"] = {
            "db": {
                "total": db_total, "covered": db_covered, "uncovered": db_total - db_covered,
                "rate_pct": round(db_covered / db_total * 100) if db_total else None,
                "items": sorted([dict(v) for v in obj.values() if not v["covered"]],
                                key=lambda x: (x["host"], x["db_name"]))[:10],
            },
            "instance": {
                "total": inst_total, "covered": inst_covered,
                "uncovered": inst_total - inst_covered,
                "rate_pct": round(inst_covered / inst_total * 100) if inst_total else None,
                "items": sorted([{"host": v["host"], "tasks": v["tasks"],
                                  "databases": len(v["dbs"]),
                                  "last_ok_at": v["last_ok_at"]}
                                 for v in inst.values() if not v["covered"]],
                                key=lambda x: x["host"])[:10],
            },
        }
    except Exception as exc:
        logger.debug("objects 计算失败: %s", exc)

    return out


def _calc_health(tasks, records, insights=None):
    """综合健康评分（0~100）：保护覆盖 25 + 备份成功率 30 + 调度完备 15 + RPO 合规 20 + 备份时效 10。

    与旧实现的差异（均为真实性修复）：
    - 旧"任务覆盖 30 分"只要存在任务就恒满分，无区分度 → 改为**保护覆盖**
      （启用任务中真正有成功备份的比例）；
    - 新增 **RPO 合规** 维度（业界核心 SLA 指标），逾期任务直接扣分；
    - 旧"同步延迟"用 datetime.utcnow() 与带 +08:00 偏移的本地时间相减，
      恒定偏差 8 小时 → 改为 aware 时间比较。
    """
    from datetime import datetime, timezone
    insights = insights or {}
    details = []
    score = 0

    # 1. 保护覆盖 (max 25)
    prot = insights.get("protection") or {}
    if prot:
        p_total, p_ok = prot.get("enabled") or 0, prot.get("protected") or 0
        p_score = int(25 * (p_ok / max(p_total, 1))) if p_total else 0
    else:
        p_total, p_ok, p_score = len([t for t in tasks if t.get("enabled")]), 0, 0
    score += p_score
    details.append(f"保护覆盖: {p_score}/25 ({p_ok}/{p_total} 个启用任务已有成功备份)")

    # 2. 备份成功率 (max 30)
    if records:
        ok = sum(1 for r in records if r.get("status") in ("success", "simulated"))
        rate = ok / len(records)
        rec_score = int(30 * rate)
        score += rec_score
        details.append(f"备份成功率: {rec_score}/30 ({ok}/{len(records)} 条)")
    else:
        details.append("备份成功率: 0/30 (暂无记录)")

    # 3. 调度完备 (max 15)
    enabled = sum(1 for t in tasks if t.get("enabled"))
    scheduled = sum(1 for t in tasks if t.get("enabled") and t.get("schedule_type") not in (None, "none", ""))
    sched_score = int(15 * (scheduled / max(enabled, 1))) if enabled > 0 else 0
    score += sched_score
    details.append(f"调度完备: {sched_score}/15 ({scheduled}/{max(enabled,1)} 个启用任务已配调度)")

    # 4. RPO 合规 (max 20)
    rpo = insights.get("rpo") or {}
    if rpo and (rpo.get("enabled") or 0) > 0:
        r_score = int(20 * ((rpo.get("compliant") or 0) / rpo["enabled"]))
    else:
        r_score = 0
    score += r_score
    details.append(f"RPO 合规: {r_score}/20 ({rpo.get('compliant', 0)}/{rpo.get('enabled', 0)} 个任务在 RPO 内)")

    # 5. 备份时效 (max 10)：最近一次成功备份距现在多久
    fresh_score, lag_txt = 0, "无成功备份"
    latest_ok = (insights.get("recovery") or {}).get("latest_at")
    dt = _parse_dt(latest_ok)
    if dt:
        from datetime import timezone as _tz
        now = datetime.now().astimezone()
        lag_h = (now - dt).total_seconds() / 3600
        if lag_h < 24:
            fresh_score, lag_txt = 10, f"最近成功备份 {lag_h:.1f}h 前"
        elif lag_h < 72:
            fresh_score, lag_txt = 6, f"最近成功备份 {lag_h:.1f}h 前"
        elif lag_h < 168:
            fresh_score, lag_txt = 3, f"最近成功备份 {lag_h / 24:.1f}d 前"
        else:
            lag_txt = f"最近成功备份 {lag_h / 24:.0f}d 前"
    score += fresh_score
    details.append(f"备份时效: {fresh_score}/10 ({lag_txt})")
    return min(score, 100), details


@api_bp.route("/protection-gaps", methods=["GET"])
@login_required
def protection_gaps():
    """保护目标缺口汇总（P0-2 目标驱动收口）：RPO→CDP / 备份间隔 / 异地副本。"""
    from core.goals import protection_gaps as _gaps
    return jsonify(_gaps())


@api_bp.route("/scheduler", methods=["GET"])
@login_required
def sched_status():
    return jsonify(scheduler.scheduler_status())


@api_bp.route("/scheduler/reload", methods=["POST"])
@login_required
def sched_reload():
    scheduler.reload_scheduler()
    return jsonify(scheduler.scheduler_status())


@api_bp.route("/logs", methods=["GET"])
def logs():
    """日志查询（双模式，2026-11-26 接口简化）。

    - 外部拉取模式（Bearer/X-API-Token）：水位续传契约
      {"success": true, "data": {"logs", "count", "next_since"}}，
      零参数按 Token 水位自动续传（GET /api/v1/logs 即可，无需占位符）。
    - 会话模式：日志页数据源响应不变（鉴权由 API 全局安全钩子兜底，
      钩子已要求已登录或持有效令牌，故不再重复装饰 login_required，
      否则纯 Token 调用会被会话闸误拦）。
    """
    try:
        from auth import _extract_bearer_token
        trow = models.verify_api_token(_extract_bearer_token())
    except Exception:
        trow = None
    if trow:
        from core import integration as _integration
        explicit = str(request.args.get("since") or request.args.get("since_id") or "").strip()
        since = explicit
        try:
            nlimit = int(request.args.get("limit") or 500)
        except (TypeError, ValueError):
            nlimit = 500
        if not since:
            since = str(trow.get("last_since") or "").strip()
        data = _integration.log_source(
            since=since, level=str(request.args.get("level") or "").strip(),
            keyword=str(request.args.get("q") or "").strip(), limit=nlimit,
            fmt=str(request.args.get("format") or request.args.get("fmt") or ""))
        if not explicit:
            # 显式 since 由调用方掌控水位；零参数模式成功后自动推进
            models.update_api_token_watermark(trow["id"], data.get("next_since") or since)
        # 拉取审计（2026-11-29）：silog / 另一台 AIDBM / 自研脚本都在这里留痕，
        # 页面可看到「谁在拉、拉了多少、最后一次何时」。审计失败不影响拉取。
        try:
            from core import silog as _silog
            _silog.audit_pull(trow, len(data.get("logs") or []), since=since,
                              next_since=data.get("next_since") or "",
                              client=request.headers.get("User-Agent") or "")
        except Exception:      # noqa: BLE001
            pass
        return jsonify({"success": True, "data": data})
    limit = min(int(request.args.get("limit", 200)), 1000)
    level = (request.args.get("level") or "").strip().upper()
    source = (request.args.get("source") or "").strip()
    keyword = (request.args.get("q") or request.args.get("keyword") or "").strip()
    since = (request.args.get("since") or "").strip()

    def _int_or_none(name):
        raw = (request.args.get(name) or "").strip()
        try:
            return int(raw) if raw else None
        except ValueError:
            return None

    task_id = _int_or_none("task_id")
    record_id = _int_or_none("record_id")
    with_detail = (request.args.get("with_detail") or "1") not in ("0", "false", "no")
    rows = models.list_logs(limit=limit, level=level, source=source,
                            task_id=task_id, record_id=record_id,
                            keyword=keyword, since=since, with_detail=with_detail)
    sources = models.list_log_sources()
    try:
        from core import logging_setup
        locations = logging_setup.log_locations()
        dup_stats = logging_setup.dup_log_stats()
    except Exception:
        locations = {}
        dup_stats = {}
    return jsonify({
        "ok": True,
        "logs": rows,
        "count": len(rows),
        "sources": sources,
        "log_dir": locations.get("log_dir", ""),
        "log_dir_source": locations.get("log_dir_source", ""),
        "error_log": locations.get("error_log", ""),
        # 重复日志限频统计：抑制了多少条同类错误（排查「日志刷屏」时用）
        "dup_suppress": dup_stats,
    })


@api_bp.route("/logs/clear", methods=["POST"])
@login_required
def clear_logs():
    deleted = models.clear_logs()
    logger.info("system logs cleared by user (%s rows)", deleted)
    return jsonify({"ok": True, "deleted": deleted})


@api_bp.route("/notify-config", methods=["GET"])
@login_required
def get_notify_config():
    import json
    raw = db.get_system_config("notify")
    cfg = json.loads(raw) if raw else dict(config.NOTIFY_DEFAULTS)
    # 不回显密码明文
    channels = []
    for ch in cfg.get("channels", []):
        c = dict(ch)
        if c.get("type") == "email":
            c.pop("smtp_password", None)
        channels.append(c)
    return jsonify({
        "enabled": cfg.get("enabled", config.NOTIFY_DEFAULTS.get("enabled", False)),
        "on_success": cfg.get("on_success", config.NOTIFY_DEFAULTS.get("on_success", False)),
        "on_failure": cfg.get("on_failure", config.NOTIFY_DEFAULTS.get("on_failure", True)),
        "channels": channels,
    })


@api_bp.route("/notify-config", methods=["POST"])
@login_required
def save_notify_config():
    import json
    data = request.get_json(force=True, silent=True) or {}
    # 兼容两种入参：
    #   新格式（前端当前使用）：{enabled, on_success, on_failure, channels: [...]}
    #   旧格式：{notify: "<json string>"}
    if isinstance(data.get("notify"), (str, dict)):
        raw = data["notify"]
        try:
            cfg = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            cfg = {}
    else:
        # 防静默丢字段：识别到平铺 SMTP 字段（契约要求 channels 数组结构）时
        # 直接 400 提示，而不是忽略后返回"保存成功"造成配置丢失假象
        flat_smtp = {"smtp_host", "smtp_port", "smtp_user", "smtp_password",
                     "username", "password", "from_addr", "to_addrs", "to"}
        suspect = sorted(flat_smtp & set(data.keys()))
        if suspect and "channels" not in data:
            return jsonify({"error": (
                "通知配置格式不正确：请使用 {enabled, on_success, on_failure, "
                "channels: [{type:'email', smtp_host, smtp_port, smtp_user, "
                "smtp_password, from_addr, to, use_tls}]} 结构"
                f"（检测到疑似误传的字段: {', '.join(suspect)}）")}), 400
        cfg = {
            "enabled": bool(data.get("enabled", False)),
            "on_success": bool(data.get("on_success", False)),
            "on_failure": bool(data.get("on_failure", True)),
            "channels": data.get("channels", []),
        }
    # 合并旧配置（保留未改动字段，如已存密码）
    old_raw = db.get_system_config("notify")
    old = json.loads(old_raw) if old_raw else {}
    old_channels = {c.get("smtp_host"): c for c in old.get("channels", [])}
    new_channels = []
    for ch in cfg.get("channels", []):
        if ch.get("type") != "email":
            new_channels.append(ch)
            continue
        c = {
            "type": "email",
            "smtp_host": ch.get("smtp_host", ""),
            "smtp_port": int(ch.get("smtp_port", 25)),
            "smtp_user": ch.get("smtp_user", ""),
            "from_addr": ch.get("from_addr", ch.get("smtp_user", "")),
            "to": [x.strip() for x in (ch.get("to", "") or "").split(",") if x.strip()],
            "use_tls": bool(ch.get("use_tls")),
        }
        pw = ch.get("smtp_password")
        if pw:  # 仅在有新密码时覆盖
            c["smtp_password"] = pw
        elif ch.get("smtp_host") in old_channels:
            c["smtp_password"] = old_channels[ch["smtp_host"]].get("smtp_password", "")
        new_channels.append(c)
    cfg = {
        "enabled": bool(cfg.get("enabled")),
        "on_success": bool(cfg.get("on_success")),
        "on_failure": bool(cfg.get("on_failure")),
        "channels": new_channels,
    }
    db.set_system_config("notify", json.dumps(cfg, ensure_ascii=False))
    return jsonify({"ok": True, "channels": len(new_channels), "enabled": cfg["enabled"]})


@api_bp.route("/notify-config/test", methods=["POST"])
@login_required
def test_notify_config():
    """测试已保存的通知渠道（邮件 + 短信），逐渠道返回结果。

    用于在「保存通知配置」后立即验证通道是否通畅：避免配错
    （主机/端口/密码/授权码/网关地址）后还要等下一次失败备份才察觉。
    """
    import json
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.header import Header
    raw = db.get_system_config("notify")
    if not raw:
        return jsonify({"ok": False, "error": "尚未保存通知配置"}), 400
    cfg = json.loads(raw)
    channels = cfg.get("channels", [])
    results = []

    # ---------------- 短信渠道（通用 HTTP 网关） ----------------
    sms_ch = next((c for c in channels if c.get("type") == "sms"), None)
    if sms_ch:
        from core.notifier import Notifier as _N
        ok, detail = _N()._send_sms(sms_ch, "[AIDBM] 通知测试",
                                      f"通知测试（{db.now_iso()}）：邮件/短信通道验证，收到即配置正确。")
        results.append({"type": "sms", "ok": ok, "detail": detail})
        db.add_log("INFO" if ok else "ERROR", "notify", f"test sms -> ok={ok} {detail}")

    # ---------------- 邮件渠道（SMTP） ----------------
    email_ch = next((c for c in channels if c.get("type") == "email"), None)
    if email_ch:
        # 基础字段校验（缺字段不直接 400——短信渠道可能已配好，邮件问题作为结果返回）
        missing = []
        if not email_ch.get("smtp_host"): missing.append("smtp_host")
        if not email_ch.get("smtp_user"): missing.append("smtp_user")
        if not email_ch.get("to"): missing.append("to")
        if missing:
            results.append({"type": "email", "ok": False,
                            "detail": f"字段缺失: {', '.join(missing)}"})
        elif not email_ch.get("smtp_password"):
            results.append({"type": "email", "ok": False,
                            "detail": "SMTP 密码未填写。QQ/163/Gmail 等需要的是「授权码」，不是登录密码。"})
        else:
            # 组装并发送（HTML 卡片样式）
            title = "[AIDBM] 通知测试邮件"
            text = (
                f"发送时间: {db.now_iso()}\n"
                f"发件人: {email_ch.get('from_addr') or email_ch.get('smtp_user')}\n"
                f"收件人: {', '.join(email_ch.get('to', []))}\n"
                f"SMTP 主机: {email_ch.get('smtp_host')}:{email_ch.get('smtp_port', 25)}\n"
                f"使用 TLS: {email_ch.get('use_tls')}\n\n"
                "如果你看到这封邮件，说明通知配置正确，备份告警/巡检异常会通过该渠道送达。\n"
                "若未收到，请检查：(1) 邮箱垃圾箱；(2) QQ/163 需要「授权码」而非登录密码；"
                "(3) QQ 邮箱请使用 smtp.qq.com:465 + SSL。"
            )
            try:
                from core.email_template import render_test_email
                html = render_test_email({
                    "from_addr": email_ch.get("from_addr") or email_ch.get("smtp_user"),
                    "smtp_user": email_ch.get("smtp_user"),
                    "smtp_host": email_ch.get("smtp_host"),
                    "smtp_port": email_ch.get("smtp_port", 25),
                    "use_tls": email_ch.get("use_tls"),
                    "to": email_ch.get("to", []),
                })
            except Exception:
                html = None
            # 多部分邮件：HTML 优先，纯文本兜底
            if html:
                msg = MIMEMultipart("alternative")
                msg.attach(MIMEText(text, "plain", "utf-8"))
                msg.attach(MIMEText(html, "html", "utf-8"))
            else:
                msg = MIMEText(text, "plain", "utf-8")
            msg["Subject"] = Header(title, "utf-8")
            msg["From"] = email_ch.get("from_addr") or email_ch.get("smtp_user")
            msg["To"] = ", ".join(email_ch["to"])
            port = int(email_ch.get("smtp_port", 25))
            host = email_ch["smtp_host"]
            timeout = 15
            try:
                # QQ/Gmail/163 普遍 465 用 SSL；其它 port+use_tls 用 STARTTLS
                if port == 465:
                    with smtplib.SMTP_SSL(host, port, timeout=timeout) as s:
                        s.login(email_ch["smtp_user"], email_ch["smtp_password"])
                        s.sendmail(msg["From"], email_ch["to"], msg.as_string())
                else:
                    with smtplib.SMTP(host, port, timeout=timeout) as s:
                        s.ehlo()
                        if email_ch.get("use_tls"):
                            s.starttls()
                            s.ehlo()
                        if email_ch.get("smtp_user"):
                            s.login(email_ch["smtp_user"], email_ch["smtp_password"])
                        s.sendmail(msg["From"], email_ch["to"], msg.as_string())
                db.add_log("INFO", "notify", f"test email sent to {', '.join(email_ch['to'])}")
                results.append({"type": "email", "ok": True,
                                "detail": "测试邮件发送成功，请检查收件箱（含垃圾邮件）"})
            except smtplib.SMTPAuthenticationError as e:
                results.append({"type": "email", "ok": False,
                                "detail": f"认证失败：账号或密码错误（QQ/163/Gmail 需使用「授权码」）。详情: {e}"})
            except smtplib.SMTPConnectError as e:
                results.append({"type": "email", "ok": False,
                                "detail": f"无法连接 SMTP {host}:{port}。检查主机名/端口/防火墙/SSL。详情: {e}"})
            except Exception as e:
                results.append({"type": "email", "ok": False, "detail": f"发送失败: {e}"})

    if not results:
        return jsonify({"ok": False, "error": "未配置任何通知渠道（邮件/短信）"}), 400
    any_ok = any(r.get("ok") for r in results)
    return jsonify({
        "ok": any_ok,
        "results": results,
        "message": "；".join("%s: %s" % (r["type"], r["detail"]) for r in results)[:400],
    }), (200 if any_ok else 400)


# ------------------------- 存储池加密密钥 (KMS) -------------------------
@api_bp.route("/pool-crypto", methods=["GET"])
@login_required
def get_pool_crypto():
    """返回当前存储池加密密钥配置（不回显密钥明文）。"""
    import json
    raw = db.get_system_config("pool_crypto")
    if not raw:
        return jsonify({
            "ok": True,
            "configured": False,
            "mode": "local",
            "active": bool(os.environ.get("BACKUP_POOL_KEY")),
            "local_key_set": False,
            "kms_provider": "",
            "kms_endpoint": "",
            "kms_key_id": "",
            "kms_access_key": "",
            "kms_configured": False,
        })
    cfg = json.loads(raw)
    mode = cfg.get("mode", "local")
    return jsonify({
        "ok": True,
        "configured": True,
        "mode": mode,
        "active": True,
        "local_key_set": bool(cfg.get("pool_key")),
        "kms_provider": cfg.get("kms_provider", ""),
        "kms_endpoint": cfg.get("kms_endpoint", ""),
        "kms_key_id": cfg.get("kms_key_id", ""),
        "kms_access_key": cfg.get("kms_access_key", ""),
        "kms_configured": bool(cfg.get("kms_endpoint") and cfg.get("kms_key_id")),
    })


@api_bp.route("/pool-crypto", methods=["POST"])
@login_required
@permission_required("security.manage")
def save_pool_crypto():
    """保存存储池加密密钥配置（本地密钥库 / KMS）。

    body: {
      mode: "local" | "kms",
      pool_key: <明文主密钥，仅 local 模式，留空表示不修改>,
      kms_provider, kms_endpoint, kms_key_id, kms_access_key, kms_secret,
      local_fallback_key: <KMS 不可达时的回退主密钥>
    }
    """
    import json
    data = request.get_json(force=True, silent=True) or {}
    mode = data.get("mode", "local")
    cfg = {}
    if mode == "local":
        # 仅当填写了新密钥才更新（避免每次保存把密钥清空）
        new_key = (data.get("pool_key") or "").strip()
        old_raw = db.get_system_config("pool_crypto")
        old_key = ""
        if old_raw:
            try:
                old_key = json.loads(old_raw).get("pool_key", "")
            except Exception:
                old_key = ""
        cfg = {
            "mode": "local",
            "pool_key": new_key or old_key,
        }
        if not cfg["pool_key"]:
            return jsonify({"ok": False, "error": "本地密钥库模式下必须填写主密钥"}), 400
    else:
        # KMS 模式：保存连接参数，主密钥运行时从 KMS 拉取
        cfg = {
            "mode": "kms",
            "kms_provider": data.get("kms_provider", "custom"),
            "kms_endpoint": (data.get("kms_endpoint") or "").strip(),
            "kms_key_id": (data.get("kms_key_id") or "").strip(),
            "kms_access_key": (data.get("kms_access_key") or "").strip(),
            "kms_secret": (data.get("kms_secret") or "").strip(),
            "local_fallback_key": (data.get("local_fallback_key") or "").strip(),
        }
        if not cfg["kms_endpoint"] or not cfg["kms_key_id"]:
            return jsonify({"ok": False, "error": "KMS 模式需填写 endpoint 与 key_id"}), 400
        from core import net_guard
        ok, reason = net_guard.validate_url(cfg["kms_endpoint"])
        if not ok:
            return jsonify({"ok": False,
                            "error": "KMS endpoint 被拒绝: " + reason}), 400
    db.set_system_config("pool_crypto", json.dumps(cfg, ensure_ascii=False))
    # 保存后立即自检：用测试文件加密→解密，验证密钥真实可用
    try:
        from core import crypto_pool as cp
        st = cp.self_test()
        return jsonify({
            "ok": True,
            "self_test": st,
            "message": "存储池加密密钥已保存，自检通过（AES-256-GCM 可用）",
        })
    except Exception as e:
        logger.warning("pool_crypto 自检失败: %s", e)
        return jsonify({
            "ok": True,
            "self_test": {"ok": False, "error": str(e)},
            "message": "配置已保存，但密钥自检失败（加密可能未生效，请检查密钥/环境变量）",
        })


@api_bp.route("/pool-crypto/test", methods=["POST"])
@login_required
def test_pool_crypto():
    """测试 KMS 连通性（仅 KMS 模式有意义）。"""
    import json
    data = request.get_json(force=True, silent=True) or {}
    provider = (data.get("kms_provider") or "custom").lower()
    endpoint = (data.get("kms_endpoint") or "").strip()
    key_id = (data.get("kms_key_id") or "").strip()
    if not endpoint or not key_id:
        return jsonify({"ok": False, "error": "需填写 endpoint 与 key_id"}), 400
    cfg = {
        "mode": "kms",
        "kms_provider": provider,
        "kms_endpoint": endpoint,
        "kms_key_id": key_id,
        "kms_access_key": (data.get("kms_access_key") or "").strip(),
        "kms_secret": (data.get("kms_secret") or "").strip(),
    }
    from core import crypto_pool as cp
    pw = cp._resolve_kms_passphrase(cfg)
    if pw:
        return jsonify({"ok": True, "message": "KMS 连通成功，已取回主密钥明文"})
    return jsonify({
        "ok": False,
        "error": "KMS 不可达或凭证无效（请确认 endpoint/key_id/access_key/secret，或网络是否可达）",
    }), 400


# ======================================================================
# 外部 API 调用令牌管理（页面会话鉴权；供外部系统调用的 Bearer Token）
# ======================================================================
@api_bp.route("/tokens", methods=["GET"])
@login_required
def api_list_tokens():
    return jsonify({"success": True, "data": models.list_api_tokens()})


@api_bp.route("/tokens", methods=["POST"])
@login_required
def api_create_token():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "令牌名称必填"}), 400
    from auth import current_operator
    plain = models.create_api_token(name, created_by=current_operator())
    return jsonify({"success": True, "token": plain,
                    "warning": "令牌明文仅此一次展示，请立即保存；平台仅存哈希"}), 201


@api_bp.route("/tokens/<int:token_id>", methods=["DELETE"])
@login_required
def api_revoke_token(token_id):
    ok = models.revoke_api_token(token_id)
    if not ok:
        return jsonify({"error": "令牌不存在"}), 404
    return jsonify({"success": True, "message": "令牌已吊销"})


# ---------------- 并发配置：多个备份任务同时发起 ----------------

@api_bp.route("/system/concurrency", methods=["GET"])
@login_required
def api_get_concurrency():
    """读取并行备份配置与实时队列状态。"""
    try:
        stats = scheduler.concurrency_stats()
    except Exception as exc:  # noqa: BLE001
        stats = {"error": str(exc)}
    env_override = int(getattr(config, "MAX_CONCURRENT_BACKUPS", 0) or 0) or None
    # 引擎并行预算：平台并发 × 单任务并行 ≈ 总并行（parallel_plan 的实时快照），
    # 让运维在界面上一眼看到"当前并发被压小后单任务会自动开几路"。
    try:
        from core import parallel_plan
        engine_parallel = parallel_plan.refresh_now()
    except Exception as exc:  # noqa: BLE001
        engine_parallel = {"error": str(exc)}
    # 全局带宽配额（PB 级方案 §5.1 Max-Min 仲裁）：0/未配置 = 不启用
    try:
        bw_quota = int(db.get_system_config("global_bandwidth_kbps") or 0)
    except (TypeError, ValueError):
        bw_quota = 0
    try:
        from core import bw_broker as _bw
        bw_state = _bw.snapshot()
    except Exception as exc:  # noqa: BLE001
        bw_state = {"error": str(exc)}
    # 调度器单实例租约状态（多实例部署时用来看谁是 leader）
    try:
        from core import lease as _lease
        lease_state = _lease.status()
    except Exception as exc:  # noqa: BLE001
        lease_state = {"error": str(exc)}
    return jsonify({
        "max_concurrent_backups": stats.get("max_concurrent_backups", 2),
        "env_override": env_override or None,
        "default": 2,
        "range": [1, 64],
        "stats": stats,
        "engine_parallel": engine_parallel,
        "global_bandwidth_kbps": bw_quota,
        "bandwidth": bw_state,
        "scheduler_lease": lease_state,
    })


@api_bp.route("/system/concurrency", methods=["PUT"])
@login_required
@permission_required("system.settings")
def api_set_concurrency():
    """修改并行备份上限（1-64），下一次任务提交即时生效，无需重启。"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        limit = int(data.get("max_concurrent_backups"))
    except (TypeError, ValueError):
        return jsonify({"error": "max_concurrent_backups 必须是 1-64 的整数"}), 400
    if not 1 <= limit <= 64:
        return jsonify({"error": "max_concurrent_backups 必须在 1-64 之间"}), 400
    stats = scheduler.set_concurrency_limit(limit)
    env_override = int(getattr(config, "MAX_CONCURRENT_BACKUPS", 0) or 0)

    # 可选：同请求设置全局带宽配额（KB/s，0=关闭仲裁）
    bw_saved = None
    if "global_bandwidth_kbps" in data:
        try:
            bw = int(data.get("global_bandwidth_kbps") or 0)
        except (TypeError, ValueError):
            return jsonify({"error": "global_bandwidth_kbps 必须是整数（KB/s，0 表示不限）"}), 400
        if bw < 0 or bw > 10485760:      # 上限 10 GB/s，防误填天文数字
            return jsonify({"error": "global_bandwidth_kbps 须在 0-10485760 之间"}), 400
        db.set_system_config("global_bandwidth_kbps", bw)
        bw_saved = bw

    return jsonify({
        "ok": True,
        "max_concurrent_backups": limit,
        "effective": stats.get("max_concurrent_backups", limit),
        "warning": ("环境变量 AIDBM_MAX_CONCURRENT_BACKUPS 优先级更高，"
                    "界面配置当前不会生效") if env_override else None,
        "stats": stats,
        "global_bandwidth_kbps": bw_saved,
    })


@api_bp.route("/system/p1-capabilities", methods=["GET"])
@login_required
def api_p1_capabilities():
    """真实探测 P1 运行时、资源和底层能力，供管理界面阻断不可用操作。"""
    from core.p1_capabilities import snapshot
    return jsonify(snapshot())
