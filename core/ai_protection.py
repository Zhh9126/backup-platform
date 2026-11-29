# -*- coding: utf-8 -*-
"""AI 工作负载保护计划（跨层一致性组）。

对标「AI 备份七层状态模型」：一个能运行的大模型服务协调着多层相互依赖的
持久化状态——模型权重/检查点、训练数据集、向量索引、关系型元数据与对象存储、
编排配置、版本指针与血缘、Agent 状态。任何一层单独恢复而其他层不同步，
系统都可能"看似启动、实则输出错误"。

核心能力：把多层资产编入**同一个保护计划**，一次运行按序驱动组内各成员
（复用既有备份任务：文件任务保权重/数据集、向量库任务保索引、数据库任务保
元数据、对象存储任务保原始文档），产出**组恢复点报告**：

    epoch = 组内所有成员最近成功备份时间的最小值（跨层一致的公共恢复点）
    drift = 成员备份时间最大偏差

drift 超过阈值（max_drift_sec，默认 300s）→ 如实告警：该恢复点上各层状态
可能不一致（例如向量索引快照在前、关系库在后，外键/grounding 可能断裂）。

诚实边界：
  - 本编排提供"同窗口协调 + 公共恢复点识别"，不承诺存储层原子快照
    （那需要文件系统/存储控制器级一致性组能力，离线零 agent 架构不做）；
  - 时间偏差小于阈值不等于业务级一致（如向导索引与关系库的写入顺序），
    关键场景应配合停写窗口。
"""
import json
import os
import time
from typing import Optional

import core.db as db

PLAN_TABLE = """CREATE TABLE IF NOT EXISTS ai_protection_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    members TEXT DEFAULT '[]',
    max_drift_sec INTEGER DEFAULT 300,
    cron TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    last_result TEXT DEFAULT '',
    remark TEXT DEFAULT '',
    created_at TEXT,
    updated_at TEXT
)"""

GROUP_TABLE = """CREATE TABLE IF NOT EXISTS ai_backup_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER,
    plan_name TEXT DEFAULT '',
    epoch TEXT DEFAULT '',
    consistency TEXT DEFAULT '',
    drift_sec INTEGER DEFAULT 0,
    ok INTEGER DEFAULT 0,
    members TEXT DEFAULT '[]',
    artifact_path TEXT DEFAULT '',
    layer_count INTEGER DEFAULT 0,
    total_bytes INTEGER DEFAULT 0,
    status TEXT DEFAULT 'success',
    message TEXT DEFAULT '',
    created_at TEXT,
    created_by TEXT DEFAULT ''
)"""

# 七层状态模型（前端展示/成员分层用）
LAYERS = [
    ("weights", "模型权重与检查点"),
    ("dataset", "训练与微调数据集"),
    ("vector_index", "向量索引"),
    ("rdb_metadata", "关系型元数据与对象存储"),
    ("orchestration", "编排与运行时配置"),
    ("lineage", "版本指针与数据血缘"),
    ("agent_state", "Agent 执行状态与工具配置"),
]
_LAYER_CN = dict(LAYERS)
_VALID_LAYERS = set(_LAYER_CN)


class PlanError(ValueError):
    pass


def _now():
    return db.now_iso()


def init_schema():
    db.execute(PLAN_TABLE)
    try:
        db.execute("ALTER TABLE ai_protection_plans ADD COLUMN cron TEXT DEFAULT ''")
    except Exception:
        pass
    # 组恢复点（AI 大模型恢复的数据源，供恢复中心列出/选取）
    db.execute(GROUP_TABLE)
    try:
        db.execute("CREATE INDEX IF NOT EXISTS idx_ai_group_plan "
                   "ON ai_backup_records(plan_id, id DESC)")
    except Exception:
        pass


def _normalize_members(members) -> list:
    if isinstance(members, str):
        try:
            members = json.loads(members or "[]")
        except Exception:
            raise PlanError("members 不是合法 JSON")
    if not isinstance(members, list) or not members:
        raise PlanError("保护计划至少需要一个成员资产")
    out = []
    seen = set()
    for i, m in enumerate(members, 1):
        if not isinstance(m, dict) or not m.get("task_id"):
            raise PlanError(f"成员 {i} 缺少 task_id")
        tid = int(m["task_id"])
        if tid in seen:
            continue
        seen.add(tid)
        row = db.query_one(
            "SELECT id, name, db_type FROM backup_tasks WHERE id=?", (tid,))
        if not row:
            raise PlanError(f"成员 {i} 的任务不存在: {tid}")
        layer = m.get("layer") if m.get("layer") in _VALID_LAYERS else "rdb_metadata"
        out.append({"task_id": tid, "layer": layer,
                    "task_name": row["name"], "db_type": row["db_type"]})
    return out


def list_plans() -> list:
    rows = db.query("SELECT * FROM ai_protection_plans ORDER BY id DESC") or []
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["members"] = json.loads(d.get("members") or "[]")
        except Exception:
            d["members"] = []
        try:
            d["last_result"] = json.loads(d.get("last_result") or "") if d.get("last_result") else None
        except Exception:
            d["last_result"] = None
        out.append(d)
    return out


def get_plan(plan_id: int) -> Optional[dict]:
    for p in list_plans():
        if p["id"] == plan_id:
            return p
    return None


def create_plan(data: dict) -> int:
    name = (data.get("name") or "").strip()
    if not name:
        raise PlanError("计划名称必填")
    members = _normalize_members(data.get("members"))
    try:
        drift = int(data.get("max_drift_sec") or 300)
    except (TypeError, ValueError):
        drift = 300
    now = _now()
    return db.execute(
        "INSERT INTO ai_protection_plans(name, members, max_drift_sec, cron, "
        "enabled, remark, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (name, json.dumps(members, ensure_ascii=False),
         max(30, drift), (data.get("cron") or "").strip(),
         1 if data.get("enabled", True) else 0,
         data.get("remark") or "", now, now))


def update_plan(plan_id: int, data: dict) -> bool:
    if not get_plan(plan_id):
        raise PlanError(f"保护计划不存在: {plan_id}")
    sets, params = [], []
    if (data.get("name") or "").strip():
        sets.append("name=?"); params.append(data["name"].strip())
    if "members" in data:
        sets.append("members=?")
        params.append(json.dumps(_normalize_members(data["members"]),
                                 ensure_ascii=False))
    if "max_drift_sec" in data:
        try:
            sets.append("max_drift_sec=?")
            params.append(max(30, int(data["max_drift_sec"] or 300)))
        except (TypeError, ValueError):
            pass
    if "cron" in data:
        sets.append("cron=?"); params.append((data.get("cron") or "").strip())
    if "enabled" in data:
        sets.append("enabled=?")
        params.append(1 if data.get("enabled") else 0)
    if "remark" in data:
        sets.append("remark=?"); params.append(data.get("remark") or "")
    if not sets:
        return False
    sets.append("updated_at=?"); params.append(_now())
    params.append(plan_id)
    db.execute("UPDATE ai_protection_plans SET " + ",".join(sets) + " WHERE id=?",
               params)
    return True


def delete_plan(plan_id: int) -> bool:
    if not get_plan(plan_id):
        return False
    db.execute("DELETE FROM ai_protection_plans WHERE id=?", (plan_id,))
    return True


def _member_record_at(task_id: int) -> tuple:
    """成员最近一条成功记录：(record_id, 完成时间 ISO)。无则 (None, None)。"""
    row = db.query_one(
        "SELECT id, started_at, backup_path FROM backup_records "
        "WHERE task_id=? AND status='success' ORDER BY id DESC LIMIT 1",
        (task_id,))
    if not row:
        return None, None
    return row["id"], row["started_at"]


def run_plan(plan_id: int, operator: str = "") -> dict:
    """运行保护计划：按序驱动成员任务备份 → 汇总组恢复点报告。

    成员任务执行复用 run_task_now（同步等待，保证组内备份窗口受控）；
    单个成员失败不中断后续（报告如实标注），但组恢复点 epoch 以成功成员计，
    失败成员会导致 ok=False。
    """
    plan = get_plan(plan_id)
    if not plan:
        raise PlanError(f"保护计划不存在: {plan_id}")
    from concurrent.futures import ThreadPoolExecutor

    from core import scheduler as sched
    started = time.time()

    def _run_member(m: dict) -> dict:
        tid = m["task_id"]
        rec_id, at, status, msg = None, None, "failed", ""
        try:
            rec = sched.run_task_now(tid, operator=operator or "ai-plan")
            rec_id = rec.get("id") if isinstance(rec, dict) else None
            status = rec.get("status") if isinstance(rec, dict) else "failed"
            at = rec.get("started_at") if isinstance(rec, dict) else None
            msg = rec.get("message", "") if isinstance(rec, dict) else ""
            # run_task_now 可能异步返回（多实例持久化队列返回 **queued**，
            # 不是 accepted）——必须等终态，否则刚入队就判失败
            # （2026-11-28 实测：成员实际备份成功，组恢复点却记成 failed）。
            if isinstance(rec, dict) and status in (
                    "queued", "running", "accepted", "pending", "retrying"):
                rec_id, status, at, msg = _wait_record(tid, rec_id)
            # 状态兜底：取该任务最近记录
            if not rec_id:
                rec_id, at = _member_record_at(tid)
        except Exception as e:  # noqa: BLE001 - 单成员失败不阻断组
            rec_id, at = _member_record_at(tid)
            status, msg = "error", str(e)[:200]
        return {"task_id": tid, "task_name": m.get("task_name"),
                "layer": m.get("layer"), "layer_cn": _LAYER_CN.get(m.get("layer"), ""),
                "record_id": rec_id, "status": status,
                "at": at, "message": (msg or "")[:200]}

    # 成员并发驱动：串行会让后跑成员的备份时间比前面的晚几分钟，
    # 组恢复点的层间偏差（drift）必然超阈值，与"一致性组"语义相悖。
    members = plan["members"]
    workers = min(4, max(1, len(members)))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(_run_member, members))
    else:
        results = [_run_member(m) for m in members]
    mode = "parallel" if workers > 1 else "serial"

    ats = sorted([r["at"] for r in results if r["at"]])
    epoch = ats[0] if ats else None
    drift = 0
    if len(ats) > 1:
        try:
            from datetime import datetime
            times = [datetime.fromisoformat(a.replace("Z", "").split(".")[0])
                     for a in ats]
            drift = int((max(times) - min(times)).total_seconds())
        except Exception:
            drift = -1
    max_drift = int(plan.get("max_drift_sec") or 300)
    ok = all(r["status"] == "success" for r in results) and len(results) > 0
    drift_ok = drift <= max_drift
    report = {
        "ok": ok, "epoch": epoch, "drift_sec": drift, "drift_ok": drift_ok,
        "max_drift_sec": max_drift,
        "consistency": ("跨层一致" if (ok and drift_ok)
                        else ("偏差超阈值" if ok else "存在失败成员")),
        "members": results,
        "mode": mode,
        "duration_sec": round(time.time() - started, 1),
        "run_at": _now(),
    }
    db.execute("UPDATE ai_protection_plans SET last_result=?, updated_at=? WHERE id=?",
               (json.dumps(report, ensure_ascii=False), _now(), plan_id))
    # 固化「组恢复点」：计划下次运行会覆盖 last_result，历史恢复点必须独立落库，
    # 否则恢复中心无从列出（AI 大模型恢复此前是空列表的根因）。
    try:
        report["group_record_id"] = _persist_group_record(plan, report, operator)
    except Exception as e:  # noqa: BLE001 - 落库失败不影响本次备份
        import logging as _lg
        import traceback as _tb
        _lg.getLogger(__name__).error(
            "AI 组恢复点落库失败（计划 %s）: %s\n%s", plan_id, e, _tb.format_exc())
        db.add_log("warning", "ai_plan",
                   f"AI 组恢复点落库失败（计划 {plan_id}）: {e}")
    db.add_log("warning" if not (ok and drift_ok) else "info", "ai_plan",
               f"AI 保护计划「{plan['name']}」运行完成：{report['consistency']}"
               f"（epoch={epoch or '-'}，偏差 {drift}s / 阈值 {max_drift}s）")
    return report


def _member_artifact(record_id) -> tuple:
    """成员产物路径与大小（来自 backup_records）。"""
    if not record_id:
        return "", 0
    try:
        row = db.query_one(
            "SELECT backup_path, size_bytes FROM backup_records WHERE id=?",
            (int(record_id),))
    except Exception:  # noqa: BLE001
        return "", 0
    if not row:
        return "", 0
    return str(row["backup_path"] or ""), int(row["size_bytes"] or 0)


def _persist_group_record(plan: dict, report: dict, operator: str = "") -> int:
    """把本次运行固化成一条「组恢复点」记录，并落盘清单 JSON。

    为什么落清单：恢复时要按层定位各成员产物（权重/数据集/索引/元数据…），
    而任务的下次备份会改变「最新产物」；清单把这一次的产物路径钉住，
    才能做到「恢复到这个组恢复点」而不是「恢复到现在」。
    """
    import config as _cfg
    init_schema()          # 幂等建表（老库首次运行时 ai_backup_records 还不存在）
    members, total = [], 0
    for m in (report.get("members") or []):
        path, size = _member_artifact(m.get("record_id"))
        # 优先用成员自带的产物路径（调用方已知）；反查记录只是兜底。
        # 这样即使成员记录后来被保留策略清掉，组恢复点仍能定位产物。
        if not path:
            path = str(m.get("artifact_path") or "")
        if not size:
            size = int(m.get("size_bytes") or 0)
        total += size
        item = dict(m)
        item["artifact_path"] = path
        item["size_bytes"] = size
        members.append(item)
    store = os.path.join(_cfg.BACKUP_ROOT or "backups", "ai_group",
                         str(int(plan.get("id") or 0)))
    os.makedirs(store, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    manifest = os.path.join(store, "ai_group_%s_%s.json"
                            % (int(plan.get("id") or 0), ts))
    payload = {"plan_id": plan.get("id"), "plan_name": plan.get("name"),
               "epoch": report.get("epoch"),
               "consistency": report.get("consistency"),
               "drift_sec": report.get("drift_sec"), "members": members}
    with open(manifest, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    status = "success" if (report.get("ok") and report.get("drift_ok")) else "failed"
    return db.execute(
        "INSERT INTO ai_backup_records(plan_id,plan_name,epoch,consistency,"
        "drift_sec,ok,members,artifact_path,layer_count,total_bytes,status,"
        "message,created_at,created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (int(plan.get("id") or 0), plan.get("name") or "",
         report.get("epoch") or "", report.get("consistency") or "",
         int(report.get("drift_sec") or 0), 1 if report.get("ok") else 0,
         json.dumps(members, ensure_ascii=False), manifest,
         len({m.get("layer") for m in members if m.get("layer")}),
         total, status,
         "跨层一致" if status == "success" else (report.get("consistency") or ""),
         _now(), operator or "ai-plan"))


def list_group_records(plan_id: Optional[int] = None, limit: int = 100,
                       only_success: bool = True) -> list:
    init_schema()
    sql = "SELECT * FROM ai_backup_records WHERE 1=1"
    args = []
    if plan_id:
        sql += " AND plan_id=?"
        args.append(int(plan_id))
    if only_success:
        sql += " AND status='success'"
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit or 100), 500)))
    out = []
    for r in db.query(sql, tuple(args)):
        row = dict(r)
        try:
            row["members"] = json.loads(row.get("members") or "[]")
        except Exception:  # noqa: BLE001
            row["members"] = []
        out.append(row)
    return out


def get_group_record(gid: int) -> Optional[dict]:
    init_schema()
    row = db.query_one("SELECT * FROM ai_backup_records WHERE id=?", (int(gid),))
    if not row:
        return None
    out = dict(row)
    try:
        out["members"] = json.loads(out.get("members") or "[]")
    except Exception:  # noqa: BLE001
        out["members"] = []
    return out


def restore_group(gid: int, target_dir: str = "", layers=None,
                  operator: str = "") -> dict:
    """按组恢复点恢复 AI 大模型各层产物。

    范围（本轮实现）：**文件类层**（权重/数据集/索引/对象原始文件等）——
    按清单里各成员的产物路径解包/拷贝到目标目录；数据库类成员不在本函数内
    重放（那需要用到各自的恢复通道，交给「数据库恢复」按记录恢复）。
    返回 {restored:[...], skipped:[...], message}。
    """
    import shutil

    from core.engines import file as file_engine

    rec = get_group_record(gid)
    if not rec:
        raise ValueError("组恢复点不存在: %s" % gid)
    want = set(layers or [])
    if not target_dir:
        raise ValueError("必须指定恢复目标目录")
    os.makedirs(target_dir, exist_ok=True)
    restored, skipped = [], []
    for m in rec.get("members") or []:
        layer = m.get("layer") or ""
        if want and layer not in want:
            continue
        path = m.get("artifact_path") or ""
        if not path or not os.path.exists(path):
            skipped.append({"layer": layer, "task_id": m.get("task_id"),
                            "reason": "产物不存在或为数据库类成员（请用数据库恢复）",
                            "artifact_path": path})
            continue
        dst = os.path.join(target_dir, layer or ("task_%s" % m.get("task_id")))
        os.makedirs(dst, exist_ok=True)
        if os.path.isdir(path):
            for name in os.listdir(path):
                src = os.path.join(path, name)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(dst, name), dirs_exist_ok=True)
                else:
                    shutil.copy2(src, os.path.join(dst, name))
        else:
            name = os.path.basename(path)
            # 归档格式按**魔数**判断（移植 rawfmt）：zstd 需要先解一层，
            # 后缀判断会把 `.tar.gz.zst` 漏成"直接拷贝压缩包"（此前实测踩到）。
            from core import rawfmt as _rf

            fmt = _rf.detect(path)
            if fmt == "zstd":
                # `.tar.gz.zst`：外层 zstd、内层还是 tar.gz。looks_like_tar 只能看
                # 明文头，对 zstd 恒为 False → 以前会「把压缩包当产物拷过去」，
                # 恢复出来的是 .zst 而不是模型文件（2026-11-29 测试抓到）。
                # `_untar_to_dir` 内部按魔数先解 zstd 再解 tar，直接交给它；
                # 内层不是 tar（纯 zstd 单文件）时回退拷贝并去掉 .zst 后缀。
                try:
                    file_engine.FileBackupEngine._untar_to_dir(path, dst)
                except Exception:      # noqa: BLE001 —— 非 tar 内容回退为明文拷贝
                    raw = _rf.ensure_raw(path)
                    try:
                        shutil.copy2(raw, os.path.join(
                            dst, name[:-4] if name.lower().endswith(".zst") else name))
                    finally:
                        _rf.cleanup_raw(path, raw)
            elif fmt in ("gzip", "bzip2", "xz", "tar"):
                if _rf.looks_like_tar(path):
                    file_engine.FileBackupEngine._untar_to_dir(path, dst)
                else:
                    shutil.copy2(path, os.path.join(dst, name))
            else:
                shutil.copy2(path, os.path.join(dst, name))
        restored.append({"layer": layer, "task_id": m.get("task_id"),
                         "target": dst, "size_bytes": m.get("size_bytes")})
    return {"restored": restored, "skipped": skipped,
            "message": ("AI 组恢复点 %s：恢复 %d 层到 %s（跳过 %d 层）"
                        % (gid, len(restored), target_dir, len(skipped)))}


def _wait_record(task_id: int, record_id, timeout: int = 1800,
                 poll: int = 3) -> tuple:
    """轮询记录至终态（run_task_now 异步 accepted 场景）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        row = db.query_one(
            "SELECT id, status, started_at, message FROM backup_records "
            "WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,))
        if row and row["status"] not in ("running",):
            return row["id"], row["status"], row["started_at"], row["message"] or ""
        time.sleep(poll)
    return record_id, "timeout", None, "等待成员任务终态超时"


def list_enabled_plans() -> list:
    return [p for p in list_plans() if p.get("enabled")]
