# -*- coding: utf-8 -*-
"""
一站式数据迁移计划引擎（对标阿里云 DTS / AWS DMS 迁移链路）。

阶段编排（对齐业界一站式迁移语义）：
1. precheck  预检查：源/目标连通性、目标库可写（MySQL 自动建库）、源对象统计
2. migrate   结构迁移 + 全量迁移：目标端按源端 schema 重建表结构并迁移存量数据
             （复用 core.sync.engine：save_mode=create_if_not_exists + full_db_migrate）
3. verify    数据校验：逐表行数比对（源 vs 目标），给出一致性结论
4. report    迁移报告：各阶段结果、行数、耗时汇总

设计原则：
- 全部阶段真实执行，不做任何模拟；
- 增量/不停机场景由「数据同步」模块的 realtime 模式承接（迁移计划完成后可接续）；
- 密码加密存储；执行在后台线程，状态/阶段实时落库供前端轮询。
"""
import json
import logging
import re
import threading
import time
from typing import Any, Dict, Optional

import config
import core.db as db
import core.models as models

_logger = db.get_logger("db_migrate")

# 计划状态
ST_CREATED = "created"
ST_CHECKING = "checking"
ST_MIGRATING = "migrating"
ST_VERIFYING = "verifying"
ST_COMPLETED = "completed"
ST_FAILED = "failed"

_VALID_TYPES = ("structure", "full", "verify", "incremental")

# 取消请求（进程内）：_run_all 在阶段边界检查，避免中途 DROP/TRUNCATE 被打断
_CANCELLED_PLANS = set()
_CANCEL_LOCK = threading.Lock()


def request_cancel(plan_id: int) -> None:
    with _CANCEL_LOCK:
        _CANCELLED_PLANS.add(int(plan_id))


def is_cancelled(plan_id: int) -> bool:
    with _CANCEL_LOCK:
        return int(plan_id) in _CANCELLED_PLANS


def clear_cancel(plan_id: int) -> None:
    with _CANCEL_LOCK:
        _CANCELLED_PLANS.discard(int(plan_id))


def _sql_quote(v: str) -> str:
    """SQL 字符串字面量（单引号转义，PG/Oracle/达梦/金仓通用）。"""
    return "'" + str(v).replace("'", "''") + "'"


def _enc_secret(v: str) -> str:
    return db.encrypt_secret(v) if v else ""


def _migratable_types() -> list:
    """可迁移的库型清单 = 同步引擎已注册的插件类型。

    迁移阶段复用 core.sync.engine（结构+全量），因此"能迁移的类型"就是
    "同步插件注册表里的类型"，不在别处再维护一份硬编码列表。
    """
    try:
        from core.sync.plugins import registry
        return registry.available()
    except Exception:  # noqa: BLE001 - 注册表异常时退化为空（调用方给明确报错）
        return []


def _scalar(conn, sql: str):
    """执行单值查询（统计用，连接由调用方管理）。"""
    cur = conn.cursor()
    try:
        cur.execute(sql)
        row = cur.fetchone()
        return row[0] if row else 0
    finally:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass


def _stats_connect(db_type: str, host: str, port, db: str, user: str, pwd: str):
    """建立「源对象统计」用的直连：原生驱动优先，SQL Server 走 JDBC 兜底。

    SQL Server 没有原生 Python 驱动（pymssql 不可用），只能走平台自带的
    JDBC 通道；其余类型统一走 core.native_conn，避免每个库型各写一段
    import pymysql / psycopg2（旧实现只覆盖 MySQL 与 PG，Oracle/达梦/
    SQL Server 源在预检查里被统计成 0 张表，直接被判「没有可迁移的业务表」，
    迁移根本进不去）。
    """
    # 统一走 JDBC（与同步/迁移的数据通道一致）：平台随离线包交付驱动 jar，
    # 客户侧不需要再为每种库型装原生驱动（oracledb/dmPython/pymssql 等）。
    # 只有在 JDBC 不可用（无 JRE/驱动缺失）时才回落到原生连接。
    from core.sync.plugins import jdbc_bridge
    if jdbc_bridge.enabled(None):
        try:
            return jdbc_bridge.connect_raw(db_type, host, port, db, user, pwd, timeout=8)
        except Exception as exc:            # noqa: BLE001
            _logger.warning("[db_migrate] JDBC 连接失败，回退原生驱动（%s）: %s",
                            db_type, str(exc)[:200])
    from core import native_conn
    if db_type in native_conn.NATIVE_DB_TYPES:
        return native_conn.connect(db_type, host, port, db, user, pwd, timeout=8)
    from core import jdbc
    return jdbc.connect(db_type, host, port, db, user, pwd, timeout=8)


def _dec_secret(v: str) -> str:
    try:
        return db.decrypt_secret(v or "")
    except Exception:
        return ""


def _row_to_dict(row, hide_secret: bool = False) -> dict:
    d = dict(row)
    if hide_secret:
        d.pop("src_password", None)
        d.pop("tgt_password", None)
    else:
        d["src_password"] = _dec_secret(d.get("src_password"))
        d["tgt_password"] = _dec_secret(d.get("tgt_password"))
    for key in ("migrate_types", "phases_json", "extra_options"):
        if key in d and isinstance(d.get(key), str):
            try:
                d[key] = json.loads(d[key])
            except Exception:
                d[key] = [] if key == "migrate_types" else ({} if key == "extra_options" else None)
    return d


class DbMigrationEngine:
    """一站式数据迁移计划引擎。"""

    def __init__(self, logger: logging.Logger = None):
        self.logger = logger or _logger

    # ------------------------- 计划 CRUD -------------------------
    def create_plan(self, data: dict) -> int:
        """创建迁移计划（创建后不自动执行，调用 run_plan 启动）。"""
        name = (data.get("name") or "").strip()
        if not name:
            raise ValueError("迁移计划名称必填")
        for side in ("src", "tgt"):
            for f in ("db_type", "host", "db_name"):
                if not (data.get(f"{side}_{f}") or "").strip():
                    raise ValueError(f"{side} 端 {f} 缺失（src_db_type/src_host/src_db_name"
                                     "/tgt_db_type/tgt_host/tgt_db_name 必填）")
        # 类型必须在同步引擎已注册的插件里（迁移阶段复用同步引擎执行），
        # 否则会在跑到一半时才失败——这里提前挡掉并列出支持的类型。
        supported = _migratable_types()
        for side in ("src", "tgt"):
            t = (data.get(f"{side}_db_type") or "").strip().lower()
            if supported and t not in supported:
                raise ValueError(
                    f"{side} 端数据库类型 {t} 不支持迁移"
                    f"（已支持: {', '.join(supported)}）")
        types = data.get("migrate_types") or ["structure", "full", "verify"]
        if isinstance(types, str):
            types = [t.strip() for t in types.split(",") if t.strip()]
        bad = [t for t in types if t not in _VALID_TYPES]
        if bad:
            raise ValueError(f"迁移内容非法: {bad}（允许 {list(_VALID_TYPES)}）")
        if not types:
            raise ValueError("至少选择一项迁移内容")
        if ("incremental" in types
                and not ({"structure", "full"} & set(types))):
            raise ValueError("增量追平（incremental）必须与结构迁移或全量迁移同时选择："
                             "它需要先有一次全量基线，再追平其间的新增变更")
        now = db.now_iso()
        extra = data.get("extra_options")
        if not isinstance(extra, dict):
            try:
                extra = json.loads(extra) if extra else {}
            except Exception:
                extra = {}
        pid = db.execute(
            "INSERT INTO db_migration_plans (name, src_db_type, src_host, src_port,"
            " src_username, src_password, src_db_name, src_schema, tgt_db_type, tgt_host,"
            " tgt_port, tgt_username, tgt_password, tgt_db_name, tgt_schema, migrate_types,"
            " extra_options, status, current_phase, note, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, data["src_db_type"].strip(), data["src_host"].strip(),
             int(data.get("src_port") or 0) or None,
             (data.get("src_username") or "").strip(),
             _enc_secret(data.get("src_password") or ""),
             data["src_db_name"].strip(),
             (data.get("src_schema") or "").strip() or None,
             data["tgt_db_type"].strip(), data["tgt_host"].strip(),
             int(data.get("tgt_port") or 0) or None,
             (data.get("tgt_username") or "").strip(),
             _enc_secret(data.get("tgt_password") or ""),
             data["tgt_db_name"].strip(),
             (data.get("tgt_schema") or "").strip() or None,
             json.dumps(types),
             json.dumps(extra, ensure_ascii=False) if extra else None,
             ST_CREATED, None,
             (data.get("note") or "").strip(), now, now))
        return pid

    def list_plans(self, limit: int = config.MIG_LIST_LIMIT) -> list:
        rows = db.query("SELECT * FROM db_migration_plans ORDER BY id DESC LIMIT ?",
                        (int(limit),))
        return [_row_to_dict(r, hide_secret=True) for r in rows]

    def get_plan(self, plan_id: int, hide_secret: bool = True) -> Optional[dict]:
        row = db.query_one("SELECT * FROM db_migration_plans WHERE id=?", (int(plan_id),))
        return _row_to_dict(row, hide_secret=hide_secret) if row else None

    def delete_plan(self, plan_id: int) -> bool:
        cur = db.query_one("SELECT status FROM db_migration_plans WHERE id=?",
                           (int(plan_id),))
        if not cur:
            return False
        if cur["status"] in (ST_CHECKING, ST_MIGRATING, ST_VERIFYING):
            raise ValueError("计划正在执行中，无法删除")
        db.execute("DELETE FROM db_migration_plans WHERE id=?", (int(plan_id),))
        return True

    # ------------------------- 执行 -------------------------
    def run_plan(self, plan_id: int) -> dict:
        """异步执行迁移计划（后台线程），立即返回当前状态。"""
        plan = self.get_plan(plan_id, hide_secret=False)
        if not plan:
            raise ValueError(f"迁移计划不存在: {plan_id}")
        # 原子 CAS 抢占：先写状态再起线程。历史实现「读状态 + 起线程」，
        # 状态直到线程内才置 checking，双请求能同时拉起两份全量迁移。
        affected = db.execute_rowcount(
            "UPDATE db_migration_plans SET status=?, current_phase='precheck', "
            "error_msg=NULL, finished_at=NULL, updated_at=? "
            "WHERE id=? AND status NOT IN (?,?,?)",
            (ST_CHECKING, db.now_iso(), int(plan_id),
             ST_CHECKING, ST_MIGRATING, ST_VERIFYING))
        if not affected:
            return {"ok": False, "message": "计划正在执行中，请勿重复触发"}
        # 失败续跑的 manifest 必须在抢占前取（抢占后 status 已是 checking）
        old_phases = plan.get("phases_json") or {}
        prev_manifest = ((old_phases.get("migrate") or {}).get("manifest")
                         if plan.get("status") == ST_FAILED else None)
        clear_cancel(int(plan_id))
        # self._obj_plan 是实例属性：模块级 engine 单例会让并发计划
        # 互相覆盖目标连接，对象 DDL 打到错误的库。每计划独立实例。
        worker = DbMigrationEngine()
        threading.Thread(target=worker._run_all,
                         args=(plan_id,),
                         kwargs={"prev_manifest": prev_manifest},
                         daemon=True,
                         name=f"db-migrate-{plan_id}").start()
        return {"ok": True, "plan_id": plan_id, "status": ST_CHECKING}

    # ------------------------- 内部：阶段编排 -------------------------
    def _set(self, plan_id: int, **fields) -> None:
        fields["updated_at"] = db.now_iso()
        sets, params = [], []
        for k, v in fields.items():
            sets.append(f"{k}=?")
            params.append(v)
        params.append(plan_id)
        db.execute(f"UPDATE db_migration_plans SET {', '.join(sets)} WHERE id=?",
                   tuple(params))

    def _run_all(self, plan_id: int, prev_manifest=None) -> None:
        plan = self.get_plan(plan_id, hide_secret=False)
        if not plan:
            return
        types = plan.get("migrate_types") or []
        # 每次执行重置阶段结论：重跑不带 verify 时，上一次的
        # verify.ok=False / objects.error 会残留进新报告。
        phases: Dict[str, Any] = (
            {"migrate": {"manifest": prev_manifest}} if prev_manifest else {})
        started = time.monotonic()
        # 内存跟踪当前阶段：异常归因不能用 plan 记录里的 current_phase
        # （那是创建时的旧值，会把 verify 阶段的异常写进 precheck 的结果里）
        _cur_phase = "precheck"
        try:
            if self._check_cancel(plan_id, phases, "precheck"):
                return
            # ---------- 阶段 1：预检查 ----------
            self._set(plan_id, status=ST_CHECKING, current_phase="precheck",
                      error_msg=None)
            pre = self._phase_precheck(plan)
            phases["precheck"] = pre
            self._set(plan_id, phases_json=json.dumps(phases, ensure_ascii=False))
            if not pre["ok"]:
                self._fail(plan_id, phases, "precheck", pre.get("message", "预检查失败"))
                return

            # 交接水位必须在全量快照【开始前】取：快照期间新写入的行若大于
            # 快照后取的 MAX，会被水位越过而永久漏掉（DTS 一体化首要正确性）
            watermarks: Dict[str, str] = {}
            if "incremental" in types:
                watermarks = self._snapshot_watermarks(plan)
                phases["watermarks"] = watermarks
                self._set(plan_id, phases_json=json.dumps(phases, ensure_ascii=False))

            # ---------- 阶段 2：结构迁移 + 全量迁移 ----------
            if self._check_cancel(plan_id, phases, "migrate"):
                return
            needs_full = bool({"structure", "full", "incremental"} & set(types))
            if needs_full:
                _cur_phase = "migrate"
                self._set(plan_id, status=ST_MIGRATING, current_phase="migrate")
                # 断点续跑：上次执行失败且留有 manifest → 只补失败表
                prev_manifest = (phases.get("migrate") or {}).get("manifest") or []
                resume = bool(prev_manifest)
                if resume:
                    self.logger.info("[db_migrate] 计划 %s 断点续跑：上次已成功 %s 张表将跳过",
                                     plan_id,
                                     sum(1 for m in prev_manifest if m.get("status") == "ok"))
                mig = self._phase_migrate(
                    plan, with_structure="structure" in types,
                    prev_manifest=prev_manifest if resume else None)
                phases["migrate"] = mig
                self._set(plan_id, phases_json=json.dumps(phases, ensure_ascii=False))
                if not mig["ok"]:
                    self._fail(plan_id, phases, "migrate", mig.get("message", "迁移失败"))
                    return

            # ---------- 阶段 2.2：增量追平（DTS 不停机迁移：全量 → 增量 → 校验） ----------
            # 激活 db_migration_plans 上原有但从未被读取的 inc_* 字段。
            if "incremental" in types and mig.get("ok"):
                if self._check_cancel(plan_id, phases, "catchup"):
                    return
                _cur_phase = "catchup"
                self._set(plan_id, status=ST_MIGRATING, current_phase="catchup")
                catch = self._phase_catchup(plan, watermarks)
                phases["catchup"] = catch
                self._set(
                    plan_id, phases_json=json.dumps(phases, ensure_ascii=False),
                    inc_enabled=1,
                    inc_events=int(catch.get("total_written", 0)),
                    inc_last_apply_at=db.now_iso(),
                    full_done_at=catch.get("full_done_at") or db.now_iso())
                if not catch["ok"]:
                    self._fail(plan_id, phases, "catchup",
                               catch.get("message", "增量追平失败"))
                    return

            # ---------- 阶段 2.5：非表对象迁移（视图/序列/注释/例程/触发器） ----------
            # 对标 KDTS「迁移对象种类」：表之外还有视图、序列、函数、存储过程、
            # 触发器、注释等。表迁移成功后执行（对象依赖表）。
            # 失败不阻断主迁移结论（逐对象记录，异构不支持的导出源码待人工适配）。
            if ("structure" in types or "full" in types) and mig["ok"]:
                try:
                    obj = self._phase_objects(plan)
                    phases["objects"] = obj
                    self._set(plan_id, phases_json=json.dumps(phases, ensure_ascii=False))
                    # 对象失败是否阻断终态：默认阻断（以前"失败也 completed"，
                    # 用户以为视图/序列都迁过去了）。允许带缺陷完成时显式设
                    # extra_options.objects_required=false，报告里仍记录失败明细。
                    _ex = plan.get("extra_options") or {}
                    if isinstance(_ex, str):
                        try:
                            _ex = json.loads(_ex) if _ex else {}
                        except Exception:      # noqa: BLE001
                            _ex = {}
                    _required = True if not isinstance(_ex, dict) else bool(
                        _ex.get("objects_required", True))
                    _nf = int((obj or {}).get("failed_objects") or 0)
                    if _nf and _required:
                        self._fail(
                            plan_id, phases, "objects",
                            f"对象迁移失败 {_nf} 个（{(obj or {}).get('summary')}）；"
                            "如允许带缺陷完成，请在计划 extra_options 设 "
                            "objects_required=false 后重跑")
                        return
                except Exception as exc:  # noqa: BLE001 - 对象阶段异常同样需要归因
                    self.logger.exception("[db_migrate] 计划 %s 对象迁移异常", plan_id)
                    phases["objects"] = {"executed": False,
                                         "error": f"对象迁移异常: {str(exc)[:200]}"}
                    self._set(plan_id, phases_json=json.dumps(phases, ensure_ascii=False))

            # ---------- 阶段 3：数据校验 ----------
            if self._check_cancel(plan_id, phases, "verify"):
                return
            if "verify" in types:
                _cur_phase = "verify"
                self._set(plan_id, status=ST_VERIFYING, current_phase="verify")
                ver = self._phase_verify(
                    plan, manifest=(phases.get("migrate") or {}).get("manifest"))
                phases["verify"] = ver
                self._set(plan_id, phases_json=json.dumps(phases, ensure_ascii=False))
                if not ver["ok"]:
                    self._fail(plan_id, phases, "verify", ver.get("message", "校验失败"))
                    return

            # ---------- 完成 + 报告 ----------
            duration = round(time.monotonic() - started, 1)
            phases["report"] = {
                "status": "completed",
                "duration_sec": duration,
                "migrate_types": types,
                "precheck": phases.get("precheck", {}),
                "migrate": phases.get("migrate", {}),
                "objects": phases.get("objects", {}),
                "verify": phases.get("verify", {}),
                "generated_at": db.now_iso(),
            }
            self._set(plan_id, status=ST_COMPLETED, current_phase="report",
                      phases_json=json.dumps(phases, ensure_ascii=False),
                      finished_at=db.now_iso())
            db.add_log("INFO", "db_migrate",
                       f"迁移计划 {plan_id} 完成（{plan['src_db_type']}"
                       f"{plan['src_db_name']} → {plan['tgt_db_type']}"
                       f"{plan['tgt_db_name']}，耗时 {duration}s）")
            self.logger.info("[db_migrate] 计划 %s 完成", plan_id)
        except Exception as exc:
            self.logger.exception("[db_migrate] 计划 %s 执行异常", plan_id)
            self._fail(plan_id, phases, _cur_phase,
                       f"执行异常: {exc}")
        finally:
            clear_cancel(plan_id)

    def _fail(self, plan_id: int, phases: dict, phase: str, message: str) -> None:
        phases[phase] = {**(phases.get(phase) or {}), "ok": False, "message": message}
        self._set(plan_id, status=ST_FAILED, current_phase=phase,
                  phases_json=json.dumps(phases, ensure_ascii=False),
                  error_msg=message[:500], finished_at=db.now_iso())
        db.add_log("ERROR", "db_migrate", f"迁移计划 {plan_id} 在 {phase} 阶段失败: {message}")

    def _check_cancel(self, plan_id: int, phases: dict, phase: str) -> bool:
        """阶段边界检查取消请求；取消后写 failed，不残留 checking。"""
        if not is_cancelled(plan_id):
            return False
        self._fail(plan_id, phases, phase, "迁移已被用户取消")
        return True

    # ------------------------- 阶段实现 -------------------------
    def _phase_precheck(self, plan: dict) -> dict:
        """预检查：源/目标连通性、目标库自动创建（MySQL）、源对象统计。"""
        from core import probe
        result: Dict[str, Any] = {"ok": False, "phase": "precheck",
                                  "checks": [], "started_at": db.now_iso()}
        # 源连通性
        ok, msg = probe.probe_db_connection(
            plan["src_db_type"], plan["src_host"], plan["src_port"],
            plan["src_username"], plan["src_password"], plan["src_db_name"])
        result["checks"].append({"item": "源库连通性", "ok": bool(ok), "message": msg})
        if not ok:
            return result
        # 目标连通性（不指定库，仅实例可达性由后续建库探测覆盖；这里按库探测）
        # 达梦/Oracle 的 tgt_db_name 实为 schema：不能按"库名"探测（实测 137
        # 达梦以 SYSDBA 为库名连接失败 → 误判目标不存在 → 误报"不支持自动
        # 建库"）。改为实例连通 + schema 存在性检查 + 自动建 schema。
        if plan["tgt_db_type"] in ("dameng", "oracle"):
            ok2, msg2, target_db_ready = self._check_schema_target(plan)
            result["checks"].append({"item": "目标 schema 检查", "ok": bool(target_db_ready),
                                     "message": msg2})
            if not target_db_ready:
                return result
        else:
            ok2, msg2 = probe.probe_db_connection(
                plan["tgt_db_type"], plan["tgt_host"], plan["tgt_port"],
                plan["tgt_username"], plan["tgt_password"], plan["tgt_db_name"])
            target_db_ready = bool(ok2)
        if not target_db_ready:
            # 目标库不存在 → MySQL 目标自动创建
            created, create_msg = self._ensure_target_db(plan)
            result["checks"].append({"item": "目标库自动创建", "ok": created,
                                     "message": create_msg})
            if created:
                ok3, msg3 = probe.probe_db_connection(
                    plan["tgt_db_type"], plan["tgt_host"], plan["tgt_port"],
                    plan["tgt_username"], plan["tgt_password"], plan["tgt_db_name"])
                result["checks"].append({"item": "目标库连通性(创建后)", "ok": bool(ok3),
                                         "message": msg3})
                target_db_ready = bool(ok3)
        else:
            result["checks"].append({"item": "目标库连通性", "ok": True, "message": msg2})
        if not target_db_ready:
            return result
        # 源对象统计（表数量/行数）
        stats = self._source_stats(plan)
        result["source_tables"] = stats.get("tables", 0)
        result["source_rows"] = stats.get("rows", 0)
        note = stats.get("note") or ""
        if note:
            # 统计不到（驱动缺失/权限不足/连不上）≠ 源库没有表：如实写明原因，
            # 但不阻断——迁移阶段的表清单由同步引擎按源库实时获取，不依赖这里。
            result["checks"].append({
                "item": "源对象统计", "ok": False,
                "message": f"{note}（不阻断：迁移阶段按源库实际表执行）"})
            result["source_stats_note"] = note
            result["ok"] = True
        else:
            result["checks"].append({
                "item": "源对象统计", "ok": result["source_tables"] > 0,
                "message": f"表 {result['source_tables']} 张 / 约 {result['source_rows']} 行"})
            result["ok"] = result["source_tables"] > 0
            if not result["ok"]:
                result["message"] = "源库没有可迁移的业务表"
        result["finished_at"] = db.now_iso()
        return result

    def _check_schema_target(self, plan: dict) -> tuple:
        """schema 语义目标（达梦/Oracle）的存在性检查与自动创建。

        返回 (ok, message, ready)。达梦：默认库连接 + dba_users 查属主，
        schema 缺失时 CREATE SCHEMA AUTHORIZATION <登录用户>；Oracle：缺
        schema（用户）时 CREATE USER + GRANT（resource）。
        """
        dbtype = plan["tgt_db_type"]
        schema_name = (plan["tgt_db_name"] or "").strip()
        host = plan["tgt_host"]
        port = plan["tgt_port"]
        user = plan["tgt_username"]
        pwd = _dec_secret(plan["tgt_password"] or "")

        conn = None
        try:
            if dbtype == "dameng":
                import dmPython
                conn = dmPython.connect(user=user, password=pwd,
                                        server=host, port=config.resolve_port(dbtype, port))
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM dba_users WHERE username=?",
                            (schema_name.upper(),))
                exists = (cur.fetchone() or [0])[0] > 0
                if exists:
                    return True, f"目标 schema {schema_name} 已存在（达梦实例连通）", True
                cur.execute('CREATE SCHEMA "{}" AUTHORIZATION "{}"'.format(
                    schema_name.upper(), (user or "SYSDBA").upper()))
                conn.commit()
                return True, f"目标 schema {schema_name} 不存在，已自动创建（达梦）", True
            else:  # oracle
                import oracledb
                conn = oracledb.connect(user=user, password=pwd,
                                        host=host, port=config.resolve_port(dbtype, port),
                                        service_name=schema_name or "orcl")
                cur = conn.cursor()
                cur.execute("SELECT COUNT(*) FROM all_users WHERE username=:u",
                            u=schema_name.upper())
                exists = (cur.fetchone() or [0])[0] > 0
                if exists:
                    return True, f"目标 schema {schema_name} 已存在（Oracle 实例连通）", True
                cur.execute('CREATE USER "{}" IDENTIFIED BY "{}"'.format(
                    schema_name.upper(), f"Aidbm#{int(time.time())}"))
                cur.execute('GRANT CONNECT, RESOURCE TO "{}"'.format(schema_name.upper()))
                conn.commit()
                return True, f"目标 schema {schema_name} 不存在，已自动创建（Oracle，初始密码见日志）", True
        except Exception as exc:
            from core.native_conn import compat_error
            detail = compat_error("oracle", exc)[:230]
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
            return False, f"{dbtype} 目标 schema 检查失败: {detail}", False
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass

    def _ensure_target_db(self, plan: dict) -> tuple:
        """目标库不存在时自动创建。

        - MySQL/MariaDB：``CREATE DATABASE \```name\`` CHARACTER SET utf8mb4``；
        - PostgreSQL/金仓：连维护库（postgres/test）执行 ``CREATE DATABASE "name"``
          （PG 系建库不能在事务块里，``native_conn`` 已置 autocommit）；
        - Oracle/达梦/SQL Server：库/表空间/文件组语义复杂且属生产敏感操作，
          不擅自创建，如实提示"请先手工创建目标库"。

        真实缺陷背景：原先只有 MySQL/MariaDB 支持自动建库，其它类型一律返回
        "不支持自动建库"→预检查直接不过；而界面上这些类型此前又根本选不到。
        """
        tgt_type = (plan.get("tgt_db_type") or "").lower()
        name = plan.get("tgt_db_name") or ""
        host = plan.get("tgt_host") or ""
        port = int(plan.get("tgt_port") or 0) or None
        user = plan.get("tgt_username") or ""
        pwd = plan.get("tgt_password") or ""

        if tgt_type in ("mysql", "mariadb"):
            try:
                import pymysql
                conn = pymysql.connect(
                    host=host, port=config.resolve_port(tgt_type, port),
                    user=user, password=pwd,
                    connect_timeout=config.SYNC_CONNECT_TIMEOUT, charset="utf8mb4")
            except Exception as e:  # noqa: BLE001
                return False, f"目标实例连接失败: {e}"
            try:
                if not re.match(r"^[A-Za-z0-9_$]+$", name):
                    return False, "目标库名含特殊字符，请手工创建"
                with conn.cursor() as cur:
                    cur.execute("SHOW DATABASES LIKE %s", (name,))
                    if cur.fetchone():
                        return True, "目标库已存在"
                    cur.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
                    conn.commit()
                    return True, f"目标库 {name} 已自动创建"
            except Exception as e:  # noqa: BLE001
                return False, f"自动建库失败: {e}"
            finally:
                conn.close()

        if tgt_type in ("postgresql", "kingbase"):
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_$]*$", name):
                return False, "目标库名含特殊字符，请手工创建"
            from core import native_conn
            # 维护库（连接后执行 CREATE DATABASE 的库）：PG 惯例是 postgres，
            # 金仓/其它 PG 系发行版常用 test 或同名库，甚至只有 template1。
            # 旧实现写死 "postgres"/"test"：金仓没有 test 库时直接报
            # 「目标实例连接失败」，用户完全无从下手。这里按候选逐个试连，
            # 全部失败才报错并列出尝试过的库。
            _cands = ["postgres", "test", "template1"]
            if name not in _cands:
                _cands.append(name)
            conn = None
            _errs = []
            for _maint in _cands:
                try:
                    conn = native_conn.connect(tgt_type, host, port, _maint,
                                               user, pwd, timeout=8)
                    maint = _maint
                    break
                except Exception as e:  # noqa: BLE001
                    _errs.append("%s: %s" % (_maint, str(e)[:80]))
                    conn = None
            if conn is None:
                return False, ("目标实例连接失败（维护库候选均不可用）: "
                               + "；".join(_errs))
            try:
                safe = name.replace("'", "''")
                cur = conn.cursor()
                try:
                    # 金仓不同版本的字典表名不同（pg_database / sys_database），
                    # 逐个探测，避免因版本差异误判"库不存在"而重复建库。
                    for sql in (f"SELECT 1 FROM pg_database WHERE datname='{safe}'",
                                f"SELECT 1 FROM sys_database WHERE datname='{safe}'"):
                        try:
                            cur.execute(sql)
                            if cur.fetchone():
                                return True, "目标库已存在"
                        except Exception:  # noqa: BLE001 - 换下一个字典表
                            continue
                finally:
                    try:
                        cur.close()
                    except Exception:  # noqa: BLE001
                        pass
                cur = conn.cursor()
                try:
                    cur.execute(f'CREATE DATABASE "{name}"')
                finally:
                    try:
                        cur.close()
                    except Exception:  # noqa: BLE001
                        pass
                return True, f"目标库 {name} 已自动创建"
            except Exception as e:  # noqa: BLE001
                return False, f"自动建库失败: {e}"
            finally:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

        return False, (f"目标类型 {plan.get('tgt_db_type')} 不支持自动建库，"
                       "请先手工创建目标库")

    @staticmethod
    def _source_stats(plan: dict) -> dict:
        """源库对象统计：表数量与总行数（覆盖全部已支持库型）。

        返回 ``{"tables": n, "rows": n, "note": "..."}``；``note`` 非空表示
        "统计不到"（驱动缺失/权限不足/连不上），调用方据此**不阻断**迁移。
        行数取自各库的系统统计信息（information_schema.table_rows /
        pg_stat_user_tables / all_tables.num_rows / sys.partitions），是**采样值**，
        只用于预检查展示与迁移前后对照；迁移结果以 verify 阶段逐表实时
        COUNT(*) 为准。
        """
        db_type = (plan.get("src_db_type") or "").lower()
        db_name = (plan.get("src_db_name") or "").strip()
        if not db_type or not db_name:
            return {"tables": 0, "rows": 0, "note": "源类型或库名缺失"}
        host = plan.get("src_host") or ""
        port = int(plan.get("src_port") or 0) or None
        user = (plan.get("src_username") or "").strip()
        pwd = plan.get("src_password") or ""

        def q(v: str) -> str:
            return (v or "").replace("'", "''")

        # Oracle/达梦按"用户 schema"统计，用户名缺省时用库名
        owner = q(user or db_name)
        if db_type in ("mysql", "mariadb"):
            sqls = (
                "SELECT COUNT(*) FROM information_schema.tables"
                f" WHERE table_schema='{q(db_name)}' AND table_type='BASE TABLE'",
                "SELECT IFNULL(SUM(table_rows),0) FROM information_schema.tables"
                f" WHERE table_schema='{q(db_name)}'")
        elif db_type in ("postgresql", "kingbase"):
            # 排除系统 schema，只数真实业务基表
            sqls = (
                "SELECT COUNT(*) FROM information_schema.tables"
                " WHERE table_schema NOT IN ('pg_catalog','information_schema',"
                "'sys_catalog','sys') AND table_type='BASE TABLE'",
                "SELECT COALESCE(SUM(n_live_tup),0) FROM pg_stat_user_tables")
        elif db_type in ("oracle", "dameng"):
            sqls = (
                f"SELECT COUNT(*) FROM all_tables WHERE owner=UPPER('{owner}')",
                f"SELECT NVL(SUM(num_rows),0) FROM all_tables WHERE owner=UPPER('{owner}')")
        elif db_type == "sqlserver":
            sqls = (
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES"
                f" WHERE TABLE_CATALOG='{q(db_name)}' AND TABLE_TYPE='BASE TABLE'",
                "SELECT ISNULL(SUM(p.rows),0) FROM sys.partitions p"
                " JOIN sys.objects o ON o.object_id=p.object_id"
                " WHERE o.type='U' AND p.index_id IN (0,1)")
        else:
            return {"tables": 0, "rows": 0,
                    "note": f"暂不支持统计该源类型（{db_type}）"}

        try:
            conn = _stats_connect(db_type, host, port, db_name, user, pwd)
        except Exception as e:  # noqa: BLE001 - 连接失败不算致命，转成 note
            return {"tables": 0, "rows": 0, "note": f"源库连接失败: {str(e)[:200]}"}
        try:
            tables = int(_scalar(conn, sqls[0]) or 0)
            rows = int(_scalar(conn, sqls[1]) or 0)
            return {"tables": tables, "rows": rows}
        except Exception as e:  # noqa: BLE001 - 统计 SQL 失败同样不阻断
            return {"tables": 0, "rows": 0, "note": f"源对象统计失败: {str(e)[:200]}"}
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _phase_migrate(self, plan: dict, with_structure: bool,
                       prev_manifest: Optional[list] = None) -> dict:
        """结构迁移 + 全量迁移：复用同步引擎（create_if_not_exists + 全库）。

        断点续跑（对标 influxdb2tsfile --resume）：计划失败后重跑时，依据
        上次 manifest 跳过已成功的表，只补做失败/缺失的表；append 模式下
        失败表可能残留部分写入的行，重迁前先清空目标表，保证单元级幂等。
        """
        from core.sync.engine import run_sync_task_with_task
        extra = plan.get("extra_options") or {}
        if not isinstance(extra, dict):
            try:
                extra = json.loads(extra) if extra else {}
            except Exception:
                extra = {}
        exclude_tables = [t.strip() for t in (extra.get("exclude_tables") or [])
                          if isinstance(t, str) and t.strip()]

        def _struct_opt(key: str, default: bool) -> bool:
            """extra.migrate_structure.{indexes,constraints} 逐项开关，缺省回退默认值。"""
            if key in extra:
                return bool(extra.get(key))
            st = extra.get("migrate_structure")
            if isinstance(st, dict) and key in st:
                return bool(st.get(key))
            return default

        skip_tables: list = []
        cleared_tables: list = []
        clear_warnings: list = []
        if prev_manifest:
            for m in prev_manifest:
                if m.get("status") == "ok" and m.get("source_table"):
                    skip_tables.append(m["source_table"])
            if not with_structure:
                # 仅全量（append）模式：失败表目标端可能已有部分行，重迁前清空
                for m in prev_manifest:
                    if m.get("status") != "ok" and m.get("source_table"):
                        ok, msg = self._clear_target_table(plan, m["source_table"])
                        if ok:
                            cleared_tables.append(m["source_table"])
                        else:
                            clear_warnings.append(
                                f"{m['source_table']}: {msg}")
        synthetic_task = {
            "id": -int(plan["id"]),  # 负数 id 避免与真实同步任务混淆（仅日志用）
            "name": f"迁移计划-{plan['name']}",
            "src_db_type": plan["src_db_type"],
            "src_host": plan["src_host"],
            "src_port": plan["src_port"],
            "src_username": plan["src_username"],
            "src_password": plan["src_password"],
            "src_db_name": plan["src_db_name"],
            # schema 透传（Oracle/达梦：schema 即用户，src_db_name 是服务名/实例名）
            "src_schema": plan.get("src_schema") or "",
            "tgt_schema": plan.get("tgt_schema") or "",
            "tgt_db_type": plan["tgt_db_type"],
            "tgt_host": plan["tgt_host"],
            "tgt_port": plan["tgt_port"],
            "tgt_username": plan["tgt_username"],
            "tgt_password": plan["tgt_password"],
            "tgt_db_name": plan["tgt_db_name"],
            "sync_mode": "full",
            # 迁移=一次性任务：结构+全量阶段按当前字段映射重建目标表
            # （DTS 全量迁移语义），保证列名/类型与映射一致且可重复执行
            "save_mode": "overwrite" if with_structure else "append",
            "full_db_migrate": True,
            "validate_before_run": False,
            "verify_after_run": False,
            "skip_tables": skip_tables,
            "exclude_tables": exclude_tables,
            # 自定义类型映射覆盖（对标 KDTS）：extra.type_mapping={"源类型":"目标类型"}
            "type_mapping": extra.get("type_mapping") or {},
            # 多表并行迁移（对标 DTS 并行度）：并行度上限 8
            "parallel_tables": max(1, min(8, int(extra.get("parallel_tables") or 1))),
            # 表级完整性对象（对标 DTS/KDTS）：结构迁移默认补齐索引/唯一/外键/CHECK，
            # 逐项开关由 extra.migrate_structure 控制，绝不写死在引擎里
            "migrate_indexes": bool(_struct_opt("indexes",
                                                 config.MIG_STRUCTURE_INDEXES_DEFAULT)),
            "migrate_constraints": bool(_struct_opt(
                "constraints", config.MIG_STRUCTURE_CONSTRAINTS_DEFAULT)),
        }
        started = time.monotonic()
        res = run_sync_task_with_task(synthetic_task)
        # manifest（对标 influxdb2tsfile manifest.json）：逐表记录状态、行数、
        # 错误明细，作为断点续跑依据与迁移产物追溯凭据
        manifest = []
        for t in res.get("tables", []):
            manifest.append({
                "source_table": t.get("table"),
                "target_table": t.get("table"),
                "status": "ok" if t.get("success") else "failed",
                "rows_read": t.get("total_read", 0),
                "rows_written": t.get("total_write", 0),
                "errors": t.get("errors", 0),
                "error_detail": (t.get("error_details") or [])[:3],
                # 类型降级明细（静默兜底显性化）
                "type_warnings": (t.get("type_warnings") or [])[:20],
            })
        executed = {m["source_table"] for m in manifest}
        for m in (prev_manifest or []):
            if m.get("status") == "ok" and m.get("source_table") not in executed:
                manifest.append({**m, "resumed": True})
        # 达梦目标：迁移完成后逐表收集统计信息（SP_TAB_STAT_INIT），
        # 否则优化器没有统计，执行计划可能严重劣化（信创迁移高频踩坑）
        stats_init = None
        if res.get("success") and (plan.get("tgt_db_type") or "").lower() == "dameng":
            try:
                stats_init = self._collect_dm_table_stats(
                    plan, [m["source_table"] for m in manifest
                           if m.get("status") == "ok"])
            except Exception as e:  # noqa: BLE001 - 统计收集绝不阻断迁移结论
                stats_init = {"executed": False, "reason": str(e)[:200]}
        _tw = []
        for t in res.get("tables", []) or []:
            for w in (t.get("type_warnings") or []):
                _tw.append({"table": t.get("table"), **w})
        result = {
            "ok": bool(res.get("success")),
            "phase": "migrate",
            "type_warnings": _tw[:50],
            "type_degraded": len(_tw),
            # 与 synthetic_task.save_mode 一致：结构迁移走 overwrite（重建表），
            # 只灌数据走 append。旧文案写死 create_if_not_exists，与实际不符。
            "structure": ("overwrite" if with_structure else "跳过"),
            "resume": bool(prev_manifest),
            "skipped_tables": skip_tables,
            "cleared_tables": cleared_tables,
            "stats_init": stats_init,
            "structure_extras": res.get("structure_extras") or [],
            "manifest": manifest,
            "message": res.get("message", ""),
            "total_read": res.get("total_read", 0),
            "total_write": res.get("total_write", 0),
            "tables": res.get("tables", []),
            "duration_sec": round(time.monotonic() - started, 1),
            "started_at": db.now_iso(),
        }
        if clear_warnings:
            result["clear_warnings"] = clear_warnings
        # 引擎预校验未通过时，把明细透出（此前只显示"N 项失败"，看不到哪项）
        if res.get("precheck_failed") and res.get("precheck"):
            result["precheck"] = res["precheck"]
        return result

    # ================= 全量 + 增量追平（DTS 不停机迁移） =================
    def _migrate_synthetic_task(self, plan: dict, inc_col: str = "") -> dict:
        """构造迁移用的 synthetic task（负 id，不落真实 sync_tasks 行）。"""
        extra = plan.get("extra_options") or {}
        if not isinstance(extra, dict):
            try:
                extra = json.loads(extra) if extra else {}
            except Exception:
                extra = {}
        return {
            "id": -int(plan["id"]),
            "name": f"迁移计划-{plan['name']}",
            "src_db_type": plan["src_db_type"], "src_host": plan["src_host"],
            "src_port": plan["src_port"], "src_username": plan["src_username"],
            "src_password": plan["src_password"], "src_db_name": plan["src_db_name"],
            "src_schema": plan.get("src_schema") or "",
            "tgt_db_type": plan["tgt_db_type"], "tgt_host": plan["tgt_host"],
            "tgt_port": plan["tgt_port"], "tgt_username": plan["tgt_username"],
            "tgt_password": plan["tgt_password"], "tgt_db_name": plan["tgt_db_name"],
            "tgt_schema": plan.get("tgt_schema") or "",
            "sync_mode": "full", "save_mode": "upsert",
            "incremental_column": inc_col,
            "type_mapping": extra.get("type_mapping") or {},
            "validate_before_run": False, "verify_after_run": False,
            "skip_precheck": True,
        }

    def _migrate_inc_column(self, plan: dict) -> str:
        extra = plan.get("extra_options") or {}
        if not isinstance(extra, dict):
            try:
                extra = json.loads(extra) if extra else {}
            except Exception:
                extra = {}
        return str(extra.get("incremental_column") or config.SYNC_DEFAULT_INC_COLUMN)

    def _snapshot_watermarks(self, plan: dict) -> Dict[str, str]:
        """全量前逐表取 MAX(incremental_column) 交接水位。

        枚举源表用同步插件 list_tables（与全量阶段口径一致）；排除表按
        extra_options.exclude_tables 过滤。取不到的表留空串（退化为从头
        追平），并在 phases.watermarks 中如实可见，绝不伪造位点。
        """
        from core.sync.engine import _task_to_config
        from core.sync.plugins import registry
        from core.sync.catchup import snapshot_watermark

        inc_col = self._migrate_inc_column(plan)
        cfg = _task_to_config(self._migrate_synthetic_task(plan, inc_col))
        reader = registry.create_reader(cfg.src_db_type, cfg)
        conn = None
        try:
            conn = reader.connect()
            tables = list(reader.list_tables() or [])
        except Exception as e:
            self.logger.warning("[db_migrate] 计划 %s 交接水位表枚举失败: %s",
                                plan["id"], str(e)[:200])
            return {}
        finally:
            reader.close(conn=conn)
        extra = plan.get("extra_options") or {}
        if not isinstance(extra, dict):
            extra = {}
        excluded = {str(t).strip() for t in (extra.get("exclude_tables") or [])
                    if isinstance(t, str)}
        tables = [t for t in tables if str(t) not in excluded]
        schema = cfg.src_schema or cfg.src_db_name
        return {t: snapshot_watermark(cfg, t, schema) for t in tables}

    def _phase_catchup(self, plan: dict, watermarks: Dict[str, str]) -> dict:
        """全量后从交接水位逐表追平到最新（不常驻、不写 sync_tasks 水位）。"""
        from core.sync.engine import _task_to_config
        from core.sync.plugins import registry
        from core.sync.catchup import run_catchup

        inc_col = self._migrate_inc_column(plan)
        cfg = _task_to_config(self._migrate_synthetic_task(plan, inc_col))
        cfg.incremental_column = inc_col
        extra = plan.get("extra_options") or {}
        if not isinstance(extra, dict):
            extra = {}
        max_rounds = int(extra.get("catchup_max_rounds")
                         or config.SYNC_CATCHUP_MAX_ROUNDS)
        max_seconds = int(extra.get("catchup_max_seconds")
                          or config.SYNC_CATCHUP_MAX_SECONDS)
        reader = registry.create_reader(cfg.src_db_type, cfg)
        writer = registry.create_writer(cfg.tgt_db_type, cfg)
        src_conn = tgt_conn = None
        per_table = []
        try:
            src_conn = reader.connect()
            tgt_conn = writer.connect()
            def _persist_wm(_table: str, _wm: str) -> None:
                # 迁移计划的增量追平同样要把位点落库：否则计划重启/再次追平
                # 只能从最开始的水位重放（重复应用，浪费且可能撞唯一键）。
                try:
                    from core.sync.engine import SyncEngine as _SE
                    _SE._save_persisted_watermark(
                        cfg.task_id, cfg.incremental_column, _wm,
                        values={_table: _wm})
                except Exception:  # noqa: BLE001
                    pass

            for table, wm in (watermarks or {}).items():
                res = run_catchup(
                    cfg, reader, writer, src_conn, tgt_conn,
                    wm, table, table,
                    max_rounds=max_rounds, max_seconds=max_seconds,
                    on_watermark=_persist_wm)
                res["table"] = table
                res["start_watermark"] = wm
                per_table.append(res)
                if not res.get("success"):
                    break
        except Exception as e:
            self.logger.exception("[db_migrate] 计划 %s 增量追平异常", plan["id"])
            return {"ok": False, "phase": "catchup", "per_table": per_table,
                    "message": "增量追平异常: %s" % str(e)[:240],
                    "started_at": db.now_iso()}
        finally:
            reader.close(conn=src_conn)
            writer.close(conn=tgt_conn)

        ok = bool(per_table) and all(t.get("success") for t in per_table)
        caught = bool(per_table) and all(t.get("caught_up") for t in per_table)
        total = sum(t.get("rows_written", 0) for t in per_table)
        return {
            "ok": ok, "caught_up": caught, "phase": "catchup",
            "incremental_column": inc_col,
            "per_table": per_table,
            "total_written": total,
            "tables": len(per_table),
            "full_done_at": db.now_iso(),
            "message": ("增量追平完成：%d 张表，写入 %d 行，%s"
                        % (len(per_table), total,
                           "已追平" if caught else "未确认完全追平（见明细）")),
            "started_at": db.now_iso(),
        }

    # ================= 非表对象迁移（对标 KDTS 迁移对象种类） =================
    _PG_FAMILY = ("postgresql", "kingbase", "opengauss", "panwei")
    _MYSQL_FAMILY = ("mysql", "mariadb")
    _OBJECT_LIMIT = config.MIG_OBJECT_LIMIT          # 每类对象提取上限（防超大库拖垮迁移窗口）

    def _obj_conn(self, plan: dict, side: str):
        """对象迁移用原生连接（复用统计连接的建连逻辑）。"""
        return _stats_connect(
            plan[f"{side}_db_type"], plan[f"{side}_host"], plan[f"{side}_port"],
            plan[f"{side}_db_name"], plan[f"{side}_username"],
            _dec_secret(plan.get(f"{side}_password") or ""))

    @staticmethod
    def _obj_family(db_type: str) -> str:
        d = (db_type or "").lower()
        if d in ("postgresql", "kingbase", "opengauss", "panwei"):
            return "pg"
        if d in ("mysql", "mariadb"):
            return "mysql"
        if d in ("oracle", "dameng"):
            return "oracle"
        return d

    def _phase_objects(self, plan: dict) -> dict:
        """非表对象迁移：视图 / 序列 / 注释 / 同义词 / 程序包 / 自定义类型 / 例程 / 触发器。

        extra_options.migrate_objects 控制开关：
          {"views": true, "sequences": true, "comments": true,
           "synonyms": true, "packages": true, "types": true,
           "routines": true, "triggers": true}
        策略（诚实边界）：
          - 同构/同族目标：CREATE OR REPLACE 直通重建，逐对象成败如实记录；
          - 异构目标：视图/序列/注释做基础方言适配后执行，失败逐对象记录；
            例程/触发器/同义词/程序包/自定义类型**跨方言不翻译**——导出源码
            进报告（routines_export / objects_export），标注需人工适配；
          - dblink 同义词不迁移（跨库依赖）；MySQL/PG 系无对应对象时如实 skipped。
        """
        extra = plan.get("extra_options") or {}
        if not isinstance(extra, dict):
            try:
                extra = json.loads(extra) if extra else {}
            except Exception:
                extra = {}
        cfg = extra.get("migrate_objects") or {}
        if not isinstance(cfg, dict) or not any(bool(v) for v in cfg.values()):
            return {"executed": False, "reason": "未启用对象迁移（migrate_objects 未配置）"}

        src_t = plan["src_db_type"].lower()
        tgt_t = plan["tgt_db_type"].lower()
        src_fam, tgt_fam = self._obj_family(src_t), self._obj_family(tgt_t)
        same_family = src_fam == tgt_fam
        src_schema = plan.get("src_db_name") or ""
        tgt_schema = plan.get("tgt_db_name") or ""
        started = time.monotonic()
        self._obj_plan = plan        # 单线程引擎实例内使用（_exec_target 目标执行）

        out = {"executed": True, "same_family": same_family,
               "views": [], "sequences": [], "comments": [],
               "synonyms": [], "packages": [], "types": [],
               "routines": [], "triggers": [], "routines_export": [],
               "objects_export": []}

        src_conn = self._obj_conn(plan, "src")
        try:
            if cfg.get("views"):
                out["views"] = self._mig_views(src_conn, src_t, tgt_t,
                                               src_schema, tgt_schema)
            if cfg.get("sequences"):
                out["sequences"] = self._mig_sequences(src_conn, src_t, tgt_t,
                                                       src_schema, tgt_schema)
            if cfg.get("comments"):
                out["comments"] = self._mig_comments(src_conn, src_t, tgt_t,
                                                     src_schema, tgt_schema,
                                                     exclude=extra.get("exclude_tables"))
            if cfg.get("synonyms"):
                out["synonyms"] = self._mig_synonyms(src_conn, src_t, tgt_t,
                                                     tgt_schema)
            if cfg.get("packages"):
                out["packages"] = self._mig_packages(src_conn, src_t, tgt_t)
            if cfg.get("types"):
                out["types"] = self._mig_types(src_conn, src_t, tgt_t)
            if cfg.get("routines"):
                r = self._mig_routines(src_conn, src_t, src_schema)
                # _mig_routines/_mig_triggers 只生成 DDL 文本、从不执行；
                # 同族也不能标成「已迁移成功」，否则目标库没有对象却显示 ✅。
                out["routines"] = []
                out["routines_export"] = list(r or [])
            if cfg.get("triggers"):
                r = self._mig_triggers(src_conn, src_t, src_schema)
                out["triggers"] = []
                if not isinstance(out.get("routines_export"), list):
                    out["routines_export"] = []
                out["routines_export"] = out["routines_export"] + [
                    {**x, "kind": "trigger"} for x in (r or [])]
        finally:
            try:
                src_conn.close()
            except Exception:
                pass
        out["duration_sec"] = round(time.monotonic() - started, 1)
        out["note"] = ("例程/触发器仅导出 DDL，未在目标端执行；"
                       "请在目标库人工审核后执行（避免方言与依赖顺序误报成功）")
        _secs = ("views", "sequences", "comments", "synonyms", "packages", "types")
        n_ok = sum(1 for sec in _secs
                   for it in out[sec] if it.get("status") == "ok")
        n_fail = sum(1 for sec in _secs
                     for it in out[sec] if it.get("status") == "error")
        # 异构目标导出容器：同义词/程序包/类型 SQL + 例程导出，统一进 objects_export
        out["objects_export"] = [it for it in
                                 (out["synonyms"] + out["packages"] + out["types"])
                                 if it.get("status") == "export"]
        n_export = len(out["objects_export"]) + len(out.get("routines_export") or [])
        # 失败对象数必须结构化暴露：终态是否阻断由调用方按开关决定，
        # 不能只在 summary 字符串里（旧实现失败也照样 completed）。
        out["failed_objects"] = n_fail
        out["ok"] = (n_fail == 0)
        out["summary"] = (f"对象迁移：成功 {n_ok}，失败 {n_fail}"
                          + (f"，导出待人工适配 {n_export} 个" if n_export else ""))
        db.add_log("warning" if n_fail else "info", "db_migrate",
                   f"迁移计划 {plan['id']} 对象迁移：{out['summary']}")
        return out

    def _exec_target(self, plan: dict, sql: str) -> tuple:
        """在目标端执行一条对象 DDL。返回 (ok, error)。"""
        try:
            conn = self._obj_conn(plan, "tgt")
        except Exception as e:
            return False, f"目标连接失败: {str(e)[:150]}"
        try:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()
            return True, ""
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            return False, str(e)[:250]
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _adapt_view_sql(sql: str, src_fam: str, tgt_fam: str,
                        src_schema: str = "") -> str:
        """跨方言视图语句基础净化（失败可接受——逐对象兜底）。"""
        import re
        # 剥源 schema 限定：目标库没有同名 schema，带前缀必炸（实测 MySQL→PG）
        if src_schema:
            for pat in (rf'(?i)"{re.escape(src_schema)}"\.', rf'(?i)`{re.escape(src_schema)}`\.',
                        rf'(?i)\b{re.escape(src_schema)}\.'):
                sql = re.sub(pat, "", sql)
        if tgt_fam == "pg" and src_fam == "mysql":
            # MySQL 反引号 → PG 双引号
            sql = re.sub(r"`([^`]+)`", r'"\1"', sql)
            sql = sql.replace("\\'", "''")
        elif tgt_fam == "mysql" and src_fam == "pg":
            sql = re.sub(r'"([^"]+)"', r"`\1`", sql)
        return sql

    # ---- 视图 ----
    def _mig_views(self, src_conn, src_t: str, tgt_t: str,
                   src_schema: str, tgt_schema: str, tgt_conn=None) -> list:
        src_fam = self._obj_family(src_t)
        tgt_fam = self._obj_family(tgt_t)
        rows = []
        if src_fam == "mysql":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT TABLE_NAME, VIEW_DEFINITION FROM information_schema.VIEWS "
                "WHERE TABLE_SCHEMA=%s LIMIT %s", (src_schema, self._OBJECT_LIMIT))
            rows = [(r[0], r[1] or "") for r in cur.fetchall()]
            cur.close()
        elif src_fam == "pg":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT viewname, definition FROM pg_views "
                "WHERE schemaname=%s LIMIT %s", (src_schema, self._OBJECT_LIMIT))
            rows = [(r[0], "CREATE VIEW " + r[0] + " AS " + (r[1] or "").rstrip().rstrip(";"))
                    for r in cur.fetchall()]
            cur.close()
        elif src_fam == "oracle":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT view_name, DBMS_METADATA.GET_DDL('VIEW', view_name, owner) "
                "FROM all_views WHERE owner=:o AND ROWNUM <= :n",
                {"o": (src_schema or "").upper(), "n": self._OBJECT_LIMIT})
            rows = [(r[0], (r[1].read() if hasattr(r[1], "read") else str(r[1] or "")))
                    for r in cur.fetchall()]
            cur.close()
        out = []
        for name, ddl in rows:
            if not (ddl or "").strip():
                continue
            ddl = ddl.strip().rstrip(";")
            if src_fam != tgt_fam:
                # 剥源方言 CREATE 头：取第一个 SELECT 关键字（列别名里的
                # " as " 会干扰 AS 切分——实测 MySQL→PG 暴露）
                import re as _re
                m = _re.search(r"(?is)\bselect\b", ddl)
                select_part = ddl[m.start():].rstrip(";") if m else ddl
                select_part = self._adapt_view_sql(select_part, src_fam, tgt_fam,
                                                   src_schema)
                if tgt_fam == "mysql":
                    sql = f"CREATE OR REPLACE VIEW `{tgt_schema}`.`{name}` AS {select_part}"
                else:
                    sql = f'CREATE OR REPLACE VIEW "{name}" AS {select_part}'
            else:
                sql = ddl if ddl.lower().lstrip().startswith("create") else \
                    f"CREATE OR REPLACE VIEW {name} AS {ddl}"
            ok, err = self._exec_target(self._obj_plan, sql)
            out.append({"object": name, "kind": "view",
                        "status": "ok" if ok else "error",
                        "error": err})
        return out

    # ---- 序列 ----
    def _mig_sequences(self, src_conn, src_t: str, tgt_t: str,
                       src_schema: str, tgt_schema: str) -> list:
        src_fam = self._obj_family(src_t)
        tgt_fam = self._obj_family(tgt_t)
        out = []
        if src_fam == "mysql":
            return [{"object": "-", "kind": "sequence", "status": "skipped",
                     "error": "MySQL/MariaDB 无序列对象（自增随表迁移）"}]
        if src_fam == "pg":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT sequencename, COALESCE(last_value, 1), increment_by, "
                "COALESCE(min_value, 1), COALESCE(max_value, 9223372036854775807) "
                "FROM pg_sequences WHERE schemaname=%s LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            seqs = cur.fetchall()
            cur.close()
            for name, last, inc, mn, mx in seqs:
                if tgt_fam == "mysql":
                    out.append({"object": name, "kind": "sequence", "status": "skipped",
                                "error": "MySQL 目标无序列对象"})
                    continue
                start = int(last or 1) + 1
                sql = (f'CREATE SEQUENCE IF NOT EXISTS "{name}" '
                       f'INCREMENT {int(inc)} MINVALUE {int(mn)} '
                       f'MAXVALUE {int(mx)} START {start}')
                ok, err = self._exec_target(self._obj_plan, sql)
                out.append({"object": name, "kind": "sequence",
                            "status": "ok" if ok else "error", "error": err})
        elif src_fam == "oracle":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT sequence_name, last_number, increment_by FROM all_sequences "
                "WHERE sequence_owner=:o AND ROWNUM <= :n",
                {"o": (src_schema or "").upper(), "n": self._OBJECT_LIMIT})
            seqs = cur.fetchall()
            cur.close()
            for name, last, inc in seqs:
                if tgt_fam == "mysql":
                    out.append({"object": name, "kind": "sequence", "status": "skipped",
                                "error": "MySQL 目标无序列对象"})
                    continue
                start = int(last or 1)
                sql = (f'CREATE SEQUENCE "{name}" START WITH {start} '
                       f'INCREMENT BY {int(inc)}')
                ok, err = self._exec_target(self._obj_plan, sql)
                out.append({"object": name, "kind": "sequence",
                            "status": "ok" if ok else "error", "error": err})
        return out

    # ---- 注释 ----
    def _mig_comments(self, src_conn, src_t: str, tgt_t: str,
                      src_schema: str, tgt_schema: str,
                      exclude=None) -> list:
        src_fam = self._obj_family(src_t)
        tgt_fam = self._obj_family(tgt_t)
        out = []
        if tgt_fam == "mysql":
            return [{"object": "-", "kind": "comment", "status": "skipped",
                     "error": "MySQL 目标列级注释需重建列定义，仅支持表级（未执行）"}]
        excl = {t.strip() for t in (exclude or []) if isinstance(t, str)}
        tbl, cols = [], []
        if src_fam == "mysql":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=%s AND TABLE_COMMENT<>'' "
                "AND TABLE_TYPE='BASE TABLE' LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            tbl = cur.fetchall()
            cur.execute(
                "SELECT TABLE_NAME, COLUMN_NAME, COLUMN_COMMENT FROM "
                "information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND "
                "COLUMN_COMMENT<>'' LIMIT %s", (src_schema, self._OBJECT_LIMIT))
            cols = cur.fetchall()
            cur.close()
        elif src_fam == "pg":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT c.relname, d.description FROM pg_description d "
                "JOIN pg_class c ON c.oid=d.objoid AND d.objsubid=0 "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=%s AND d.description IS NOT NULL LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            tbl = cur.fetchall()
            cur.execute(
                "SELECT c.relname, a.attname, d.description FROM pg_description d "
                "JOIN pg_class c ON c.oid=d.objoid "
                "JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=d.objsubid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=%s AND d.description IS NOT NULL LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            cols = cur.fetchall()
            cur.close()
        elif src_fam == "oracle":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT table_name, comments FROM all_tab_comments "
                "WHERE owner=:o AND comments IS NOT NULL AND ROWNUM <= :n",
                {"o": (src_schema or "").upper(), "n": self._OBJECT_LIMIT})
            tbl = cur.fetchall()
            cur.execute(
                "SELECT table_name, column_name, comments FROM all_col_comments "
                "WHERE owner=:o AND comments IS NOT NULL AND ROWNUM <= :n",
                {"o": (src_schema or "").upper(), "n": self._OBJECT_LIMIT})
            cols = cur.fetchall()
            cur.close()
        if excl:
            tbl = [(t, c) for t, c in tbl if t not in excl]
            cols = [(t, col, c) for t, col, c in cols if t not in excl]
        for t, c in tbl:
            sql = f'COMMENT ON TABLE "{t}" IS {_sql_quote(str(c or ""))}'
            ok, err = self._exec_target(self._obj_plan, sql)
            out.append({"object": t, "kind": "comment_table",
                        "status": "ok" if ok else "error", "error": err})
        for t, col, c in cols:
            sql = f'COMMENT ON COLUMN "{t}"."{col}" IS {_sql_quote(str(c or ""))}'
            ok, err = self._exec_target(self._obj_plan, sql)
            out.append({"object": f"{t}.{col}", "kind": "comment_column",
                        "status": "ok" if ok else "error", "error": err})
        return out

    # ---- 例程（函数/存储过程）与触发器 ----
    def _mig_routines(self, src_conn, src_t: str, src_schema: str) -> list:
        src_fam = self._obj_family(src_t)
        out = []
        if src_fam == "mysql":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT ROUTINE_NAME, ROUTINE_TYPE, ROUTINE_DEFINITION FROM "
                "information_schema.ROUTINES WHERE ROUTINE_SCHEMA=%s LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            for name, rtype, body in cur.fetchall():
                kw = "FUNCTION" if (rtype or "").upper() == "FUNCTION" else "PROCEDURE"
                out.append({"object": name, "kind": kw.lower(),
                            "sql": f"DROP {kw} IF EXISTS `{name}`;\n"
                                   f"CREATE {kw} `{name}`();\n{body or ''}\n"})
            cur.close()
        elif src_fam == "pg":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid=p.pronamespace "
                "WHERE n.nspname=%s AND p.prokind='f' LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            out = [{"object": r[0], "kind": "function", "sql": r[1]}
                   for r in cur.fetchall()]
            cur.close()
        elif src_fam == "oracle":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT object_name, object_type FROM all_objects WHERE owner=:o "
                "AND object_type IN ('FUNCTION','PROCEDURE') AND ROWNUM <= :n",
                {"o": (src_schema or "").upper(), "n": self._OBJECT_LIMIT})
            objs = cur.fetchall()
            for name, otype in objs:
                cur2 = src_conn.cursor()
                cur2.execute(
                    "SELECT DBMS_METADATA.GET_DDL(:t, :n, :o) FROM dual",
                    {"t": otype, "n": name, "o": (src_schema or "").upper()})
                ddl = cur2.fetchone()[0]
                cur2.close()
                out.append({"object": name,
                            "kind": (otype or "").lower(),
                            "sql": ddl.read() if hasattr(ddl, "read") else str(ddl or "")})
            cur.close()
        return out

    def _mig_triggers(self, src_conn, src_t: str, src_schema: str) -> list:
        src_fam = self._obj_family(src_t)
        out = []
        if src_fam == "mysql":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT TRIGGER_NAME, EVENT_MANIPULATION, EVENT_OBJECT_TABLE, "
                "ACTION_ORIENTATION, ACTION_STATEMENT, ACTION_TIMING FROM "
                "information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            for name, ev, tbl, orient, body, timing in cur.fetchall():
                sql = (f"CREATE TRIGGER `{name}` {timing or 'AFTER'} {ev} "
                       f"ON `{tbl}` FOR EACH {orient or 'ROW'}\n{body or ''}")
                out.append({"object": name, "kind": "trigger", "sql": sql})
            cur.close()
        elif src_fam == "pg":
            cur = src_conn.cursor()
            cur.execute(
                "SELECT tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t "
                "JOIN pg_class c ON c.oid=t.tgrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=%s AND NOT t.tgisinternal LIMIT %s",
                (src_schema, self._OBJECT_LIMIT))
            out = [{"object": r[0], "kind": "trigger", "sql": r[1]}
                   for r in cur.fetchall()]
            cur.close()
        return out

    # ---- 同义词 / 程序包 / 自定义类型（对标 KDTS 对象覆盖第三批） ----
    #
    # 策略与例程/触发器一致（诚实边界）：
    #   - 同族目标（oracle↔dameng 互为目标）直通重建，逐对象成败如实记录；
    #   - 异构目标（MySQL/PG 系无这些对象类型）导出源码进报告待人工适配；
    #   - dblink 同义词、TYPE BODY 等特殊形态跳过并说明原因。

    def _mig_synonyms(self, src_conn, src_t: str, tgt_t: str,
                      tgt_schema: str) -> list:
        src_fam, tgt_fam = self._obj_family(src_t), self._obj_family(tgt_t)
        if src_fam == "mysql":
            return [{"object": "-", "kind": "synonym", "status": "skipped",
                     "error": "MySQL/MariaDB 无同义词对象"}]
        if src_fam == "pg":
            return [{"object": "-", "kind": "synonym", "status": "skipped",
                     "error": "PG 系无同义词对象（跨库访问用 dblink/FDW，不在此范围）"}]
        out = []
        rows = None
        try:
            cur = src_conn.cursor()
            if src_t == "dameng":
                # 达梦 dmPython 用 ? 占位符；此前分支引用了未定义的 sql，
                # 会导致达梦源同义词迁移直接 NameError（被 except 吞成 skipped）。
                sql = ("SELECT synonym_name, table_owner, table_name, db_link "
                       "FROM all_synonyms WHERE owner=? AND ROWNUM <= ?")
                cur.execute(sql, (self._syn_schema(), self._OBJECT_LIMIT))
            else:
                cur.execute(
                    "SELECT synonym_name, table_owner, table_name, db_link "
                    "FROM all_synonyms WHERE owner=:o AND ROWNUM <= :n",
                    {"o": self._syn_schema(), "n": self._OBJECT_LIMIT})
            rows = cur.fetchall()
            cur.close()
        except Exception as e:  # noqa: BLE001
            return [{"object": "-", "kind": "synonym", "status": "skipped",
                     "error": f"同义词清单探测失败（对象类型可能不受支持）：{str(e)[:120]}"}]
        for name, owner, tname, dblink in rows or []:
            if dblink:
                out.append({"object": name, "kind": "synonym", "status": "skipped",
                            "error": f"dblink 同义词（→{dblink}）跨库依赖不迁移"})
                continue
            ddl = f"CREATE OR REPLACE SYNONYM {name} FOR {owner}.{tname}"
            if src_fam == tgt_fam:
                ok, err = self._exec_target(self._obj_plan, ddl)
                out.append({"object": name, "kind": "synonym",
                            "status": "ok" if ok else "error", "error": err})
            else:
                out.append({"object": name, "kind": "synonym", "status": "export",
                            "sql": ddl})
        return out

    def _syn_schema(self) -> str:
        """Oracle 族源对象 owner：src_schema 显式指定 > 连接用户名 > 库名。

        Oracle 的 src_db_name 是服务名（连接语义），不是对象 schema——
        首轮真机实测暴露：把 C##E2E17 填进 db_name 会当成服务名连不上。
        达梦源用户即 schema（SYSDBA），Oracle 源 schema 可与登录用户不同。
        """
        p = self._obj_plan
        return str(p.get("src_schema") or p.get("src_username")
                   or p.get("src_db_name") or "").upper()

    def _mig_packages(self, src_conn, src_t: str, tgt_t: str) -> list:
        src_fam, tgt_fam = self._obj_family(src_t), self._obj_family(tgt_t)
        if src_fam == "mysql":
            return [{"object": "-", "kind": "package", "status": "skipped",
                     "error": "MySQL/MariaDB 无程序包对象"}]
        if src_fam == "pg":
            return [{"object": "-", "kind": "package", "status": "skipped",
                     "error": "PG 系无程序包对象（schema+函数组合承载）"}]
        owner = self._syn_schema()
        out = []
        try:
            cur = src_conn.cursor()
            if src_t == "dameng":
                cur.execute(
                    "SELECT object_name, object_type FROM all_objects "
                    "WHERE owner=? AND object_type IN ('PACKAGE','PACKAGE BODY') "
                    "AND ROWNUM <= ?", (owner, self._OBJECT_LIMIT))
                objs = cur.fetchall()
                ddl_of = self._dm_metadata_ddl
            else:
                cur.execute(
                    "SELECT object_name, object_type FROM all_objects "
                    "WHERE owner=:o AND object_type IN ('PACKAGE','PACKAGE BODY') "
                    "AND ROWNUM <= :n", {"o": owner, "n": self._OBJECT_LIMIT})
                objs = cur.fetchall()
                ddl_of = self._ora_metadata_ddl
            cur.close()
            for name, otype in objs:
                ddl = ddl_of(src_conn, otype, name, owner)
                if not ddl:
                    out.append({"object": name, "kind": "package", "status": "skipped",
                                "error": "DDL 提取失败（DBMS_METADATA 无返回）"})
                    continue
                if src_fam == tgt_fam:
                    ok, err = self._exec_target(self._obj_plan, ddl)
                    out.append({"object": name, "kind": (otype or "").lower(),
                                "status": "ok" if ok else "error", "error": err})
                else:
                    out.append({"object": name, "kind": (otype or "").lower(),
                                "status": "export", "sql": ddl})
        except Exception as e:  # noqa: BLE001
            return [{"object": "-", "kind": "package", "status": "skipped",
                     "error": f"程序包探测失败：{str(e)[:120]}"}]
        return out

    def _mig_types(self, src_conn, src_t: str, tgt_t: str) -> list:
        src_fam, tgt_fam = self._obj_family(src_t), self._obj_family(tgt_t)
        out = []
        if src_fam == "mysql":
            return [{"object": "-", "kind": "type", "status": "skipped",
                     "error": "MySQL/MariaDB 无自定义类型对象（ENUM 随列定义迁移）"}]
        if src_fam == "oracle":
            owner = self._syn_schema()
            ddl_of = self._dm_metadata_ddl if src_t == "dameng" else self._ora_metadata_ddl
            try:
                cur = src_conn.cursor()
                if src_t == "dameng":
                    cur.execute(
                        "SELECT type_name FROM all_types WHERE owner=? "
                        "AND ROWNUM <= ?", (owner, self._OBJECT_LIMIT))
                else:
                    cur.execute(
                        "SELECT type_name FROM all_types WHERE owner=:o "
                        "AND ROWNUM <= :n", {"o": owner, "n": self._OBJECT_LIMIT})
                names = [r[0] for r in cur.fetchall()]
                cur.close()
                for name in names:
                    ddl = ddl_of(src_conn, "TYPE", name, owner)
                    if not ddl:
                        out.append({"object": name, "kind": "type", "status": "skipped",
                                    "error": "DDL 提取失败（DBMS_METADATA 无返回）"})
                        continue
                    if src_fam == tgt_fam:
                        ok, err = self._exec_target(self._obj_plan, ddl)
                        out.append({"object": name, "kind": "type",
                                    "status": "ok" if ok else "error", "error": err})
                    else:
                        out.append({"object": name, "kind": "type",
                                    "status": "export", "sql": ddl})
            except Exception as e:  # noqa: BLE001
                return [{"object": "-", "kind": "type", "status": "skipped",
                         "error": f"自定义类型探测失败：{str(e)[:120]}"}]
        elif src_fam == "pg":
            # 枚举类型：pg_enum 聚合；复合类型：pg_attribute 还原列定义
            schema = self._obj_plan.get("src_db_name") or ""
            try:
                cur = src_conn.cursor()
                cur.execute(
                    "SELECT t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder) "
                    "FROM pg_type t JOIN pg_enum e ON e.enumtypid=t.oid "
                    "JOIN pg_namespace n ON n.oid=t.typnamespace "
                    "WHERE n.nspname=%s GROUP BY t.typname LIMIT %s",
                    (schema, self._OBJECT_LIMIT))
                for name, labels in cur.fetchall():
                    lbl = ",".join(f"'{x}'" for x in (labels or []))
                    ddl = f'CREATE TYPE "{name}" AS ENUM ({lbl})'
                    if tgt_fam == "pg":
                        ok, err = self._exec_target(self._obj_plan, ddl)
                        out.append({"object": name, "kind": "enum_type",
                                    "status": "ok" if ok else "error", "error": err})
                    else:
                        out.append({"object": name, "kind": "enum_type",
                                    "status": "export", "sql": ddl})
                cur.execute(
                    "SELECT t.typname, "
                    "string_agg(a.attname || ' ' || format_type(a.atttypid, a.atttypmod), ', ' "
                    "ORDER BY a.attnum) "
                    "FROM pg_type t JOIN pg_class c ON c.oid=t.typrelid "
                    "JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum > 0 "
                    "AND NOT a.attisdropped "
                    "JOIN pg_namespace n ON n.oid=t.typnamespace "
                    "WHERE n.nspname=%s AND t.typtype='c' AND c.relkind='c' "
                    "GROUP BY t.typname LIMIT %s", (schema, self._OBJECT_LIMIT))
                for name, cols in cur.fetchall():
                    cols = ", ".join(cols) if isinstance(cols, list) else cols
                    ddl = f'CREATE TYPE "{name}" AS ({cols})'
                    if tgt_fam == "pg":
                        ok, err = self._exec_target(self._obj_plan, ddl)
                        out.append({"object": name, "kind": "composite_type",
                                    "status": "ok" if ok else "error", "error": err})
                    else:
                        out.append({"object": name, "kind": "composite_type",
                                    "status": "export", "sql": ddl})
                cur.close()
            except Exception as e:  # noqa: BLE001
                return [{"object": "-", "kind": "type", "status": "skipped",
                         "error": f"自定义类型探测失败：{str(e)[:120]}"}]
        return out

    def _ora_metadata_ddl(self, conn, obj_type: str, name: str, owner: str):
        """Oracle：DBMS_METADATA.GET_DDL 提取对象 DDL（LOB 需 read()）。"""
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT DBMS_METADATA.GET_DDL(:t, :n, :o) FROM dual",
                {"t": obj_type, "n": name, "o": owner})
            ddl = cur.fetchone()[0]
            cur.close()
            return ddl.read() if hasattr(ddl, "read") else (str(ddl or "") or None)
        except Exception:  # noqa: BLE001
            return None

    def _dm_metadata_ddl(self, conn, obj_type: str, name: str, owner: str):
        """达梦：DBMS_METADATA.GET_DDL（占位符 ?，与 dmPython 对齐）。"""
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT DBMS_METADATA.GET_DDL(?, ?, ?) FROM dual",
                (obj_type, name, owner))
            ddl = cur.fetchone()[0]
            cur.close()
            return ddl.read() if hasattr(ddl, "read") else (str(ddl or "") or None)
        except Exception:  # noqa: BLE001
            return None

    def _phase_verify(self, plan: dict, manifest: Optional[list] = None) -> dict:
        """数据校验：逐表行数比对（源 vs 目标）+ manifest 对照。"""
        db_type = plan["src_db_type"].lower()
        tables = []
        if db_type in ("mysql", "mariadb"):
            import pymysql
            conn = pymysql.connect(
                host=plan["src_host"], port=config.resolve_port(db_type, plan.get("src_port")),
                user=plan["src_username"], password=plan["src_password"],
                database=plan["src_db_name"], connect_timeout=config.SYNC_CONNECT_TIMEOUT, charset="utf8mb4")
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT table_name FROM information_schema.tables"
                                " WHERE table_schema=%s AND table_type='BASE TABLE'"
                                " ORDER BY table_name", (plan["src_db_name"],))
                    tables = [r[0] for r in cur.fetchall()]
            finally:
                conn.close()
        elif db_type in ("postgresql", "kingbase", "highgo", "uxdb"):
            import psycopg2
            conn = psycopg2.connect(
                host=plan["src_host"], port=config.resolve_port(db_type, plan.get("src_port")),
                user=plan["src_username"], password=plan["src_password"],
                dbname=plan["src_db_name"], connect_timeout=config.SYNC_CONNECT_TIMEOUT)
            try:
                # schema 必须跟随计划配置：旧实现写死 'public'，源库对象在
                # 其它 schema（如按业务划分的 schema）时表清单为空 → 校验直接
                # 判失败，且用户无法通过任何参数修正。
                _schema = (plan.get("src_schema") or "").strip()
                with conn.cursor() as cur:
                    if _schema:
                        cur.execute(
                            "SELECT table_name FROM information_schema.tables"
                            " WHERE table_schema=%s AND table_type='BASE TABLE'"
                            " ORDER BY table_name", (_schema,))
                    else:
                        # 未指定 schema：枚举全部用户 schema（排除系统 schema），
                        # 只选 public 会静默漏掉其它 schema 的表
                        cur.execute(
                            "SELECT table_name FROM information_schema.tables"
                            " WHERE table_type='BASE TABLE'"
                            " AND table_schema NOT IN ('pg_catalog','information_schema',"
                            "'sys','sysaudit','sysmac','sys_catalog')"
                            " AND table_schema NOT LIKE 'pg_toast%'"
                            " AND table_schema NOT LIKE 'pg_temp%'"
                            " ORDER BY table_schema, table_name")
                    tables = [r[0] for r in cur.fetchall()]
            finally:
                conn.close()
        elif db_type == "sqlserver":
            # SQL Server 源：旧实现没有该分支 → tables=[] → ok=bool([])→False，
            # 只要源是 SQL Server，迁移计划必失败。
            from core import jdbc as _jdbc
            _sch = (plan.get("src_schema") or "dbo").strip() or "dbo"
            conn = _jdbc.connect("sqlserver", plan["src_host"],
                                 int(plan["src_port"] or 0),
                                 plan.get("src_db_name") or "",
                                 plan["src_username"], plan.get("src_password") or "")
            try:
                cur = conn.cursor()
                cur.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
                            "WHERE TABLE_TYPE='BASE TABLE' AND TABLE_SCHEMA=?", (_sch,))
                tables = [str(r[0]) for r in cur.fetchall()]
                cur.close()
            finally:
                conn.close()
        elif db_type in ("dameng", "oracle"):
            # 达梦/Oracle：schema 即用户（src_schema 优先，缺省 src_username/db_name）
            _owner = (plan.get("src_schema") or plan.get("src_username")
                      or plan.get("src_db_name") or "").strip().upper()
            try:
                if db_type == "dameng":
                    import dmPython
                    conn = dmPython.connect(server=plan["src_host"],
                                            port=config.resolve_port(db_type, plan.get("src_port")),
                                            user=plan["src_username"],
                                            password=plan["src_password"] or "")
                else:
                    import oracledb
                    conn = oracledb.connect(user=plan["src_username"],
                                            password=plan["src_password"] or "",
                                            dsn=f"{plan['src_host']}:{config.resolve_port(db_type, plan.get('src_port'))}"
                                                f"/{plan['src_db_name']}")
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT table_name FROM all_tables WHERE owner='%s'"
                                " ORDER BY table_name" % _owner.replace("'", "''"))
                    tables = [str(r[0]) for r in cur.fetchall()]
                finally:
                    conn.close()
                # ## 前缀为达梦会话级内部表（不可读"非法标识符"），剔除
                tables = [t for t in tables if not t.startswith("##")]
            except Exception:  # noqa: BLE001 - 原生驱动缺失时回退 JDBC
                from core import jdbc as _jdbc
                conn = _jdbc.connect(db_type, plan["src_host"],
                                     int(plan["src_port"] or 0),
                                     plan["src_db_name"] or "",
                                     plan["src_username"],
                                     plan["src_password"] or "")
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT table_name FROM all_tables WHERE owner='%s'"
                                " ORDER BY table_name" % _owner.replace("'", "''"))
                    tables = [str(r[0]) for r in cur.fetchall()]
                finally:
                    conn.close()
                tables = [t for t in tables if not t.startswith("##")]

        results = []
        all_match = True
        # 抽样内容比对：行数一致不能证明内容一致（金额截断、状态映射错位、
        # 时区偏移只有内容级校验能发现）。verify_sample_rows=0 可关闭。
        sample_rows = config.MIG_VERIFY_SAMPLE_ROWS if plan.get("verify_sample_rows") is None \
            else int(plan.get("verify_sample_rows") or 0)
        sampled = 0
        content_diffs = 0
        manifest_diffs = 0
        m_rows = self._manifest_rows_map(manifest)
        from core.data_compare import _norm_val
        # 排除表不参与校验（目标端本就没有该表——此前会炸"relation not exist"）
        _extra = plan.get("extra_options") or {}
        if not isinstance(_extra, dict):
            try:
                _extra = json.loads(_extra) if _extra else {}
            except Exception:
                _extra = {}
        _excl = {t.strip() for t in (_extra.get("exclude_tables") or [])
                 if isinstance(t, str)}
        if _excl:
            tables = [t for t in tables if t not in _excl]
        for tb in tables:
            # schema 语义：达梦 src_db_name 即 schema；Oracle src_db_name 是服务名，
            # 前缀必须取 src_schema；金仓/PG/MySQL 库隔离无前缀
            _st = plan["src_db_type"].lower()
            _tt = plan["tgt_db_type"].lower()
            if _st in ("mysql", "mariadb"):
                _src_schema = ""            # 库隔离，无 schema 前缀
            elif _st in ("postgresql", "kingbase", "highgo", "uxdb"):
                _src_schema = (plan.get("src_schema") or "public").strip()
            else:                            # oracle / 达梦：schema 即用户
                _src_schema = (plan.get("src_schema")
                               or (plan["src_db_name"] if _st == "dameng" else "")
                               or "").strip()
            if _tt in ("mysql", "mariadb"):
                _tgt_schema = ""
            elif _tt in ("postgresql", "kingbase", "highgo", "uxdb"):
                _tgt_schema = (plan.get("tgt_schema") or "public").strip()
            else:
                _tgt_schema = (plan.get("tgt_schema")
                               or (plan["tgt_db_name"] if _tt == "dameng" else "")
                               or "").strip()
            src_cnt = self._count_rows(plan["src_db_type"], plan["src_host"],
                                       plan["src_port"], plan["src_username"],
                                       plan["src_password"], plan["src_db_name"], tb,
                                       schema=_src_schema)
            tgt_cnt = self._count_rows(plan["tgt_db_type"], plan["tgt_host"],
                                       plan["tgt_port"], plan["tgt_username"],
                                       plan["tgt_password"], plan["tgt_db_name"], tb,
                                       schema=_tgt_schema)
            match = src_cnt == tgt_cnt
            entry = {"table": tb, "source_rows": src_cnt,
                     "target_rows": tgt_cnt, "match": match}
            # manifest 对照：迁移时每表写入行数 vs 校验时实际行数，不一致说明
            # 迁移后目标端又发生了变化（或存在绕过迁移链路的写入）
            if m_rows:
                mw = m_rows.get(str(tb).lower())
                if mw is not None:
                    entry["manifest_rows"] = mw
                    if mw != tgt_cnt:
                        entry["manifest_diff"] = True
                        manifest_diffs += 1
            if match and sample_rows > 0 and sampled < config.MIG_VERIFY_MAX_TABLES:
                try:
                    src_rows = self._fetch_sample(
                        plan["src_db_type"], plan["src_host"], plan["src_port"],
                        plan["src_username"], plan["src_password"],
                        plan["src_db_name"], tb, sample_rows,
                        schema=_src_schema)
                    tgt_rows = self._fetch_sample(
                        plan["tgt_db_type"], plan["tgt_host"], plan["tgt_port"],
                        plan["tgt_username"], plan["tgt_password"],
                        plan["tgt_db_name"], tb, sample_rows,
                        schema=_tgt_schema)
                    if src_rows is not None and tgt_rows is not None:
                        sampled += 1
                        diff = self._diff_samples(src_rows, tgt_rows)
                        entry["sample_rows"] = min(sample_rows,
                                                   max(len(src_rows), len(tgt_rows)))
                        entry["sample_diff"] = diff
                        if diff:
                            entry["match"] = False
                            entry["content_mismatch"] = True
                            content_diffs += 1
                except Exception as e:  # 抽样失败不阻断行数校验结论
                    entry["sample_error"] = str(e)[:200]
            all_match = all_match and entry["match"]
            results.append(entry)

        ok = bool(results) and all_match
        if content_diffs:
            msg = (f"{content_diffs} 张表抽样内容不一致（可能因源端持续写入，"
                   "或存在字段截断/映射错位），详见明细")
        elif ok:
            msg = (f"全部 {len(results)} 张表行数一致"
                   + (f"，抽样内容比对 {sampled} 张通过" if sampled
                      else "（未做内容抽样：该库型/参数未启用抽样）"))
        else:
            msg = "存在行数或内容不一致的表，详见明细"
        return {
            "ok": ok,
            "phase": "verify",
            # 如实标注校验口径：该库型不支持抽样（或抽样关闭）时，
            # 不能声称做过内容比对（旧实现恒写 sample_compare）。
            "check_type": ("row_count_and_sample_compare" if sampled
                           else "row_count_only"),
            "content_sampled": bool(sampled),
            "tables_total": len(results),
            "tables_matched": sum(1 for r in results if r["match"]),
            "sampled_tables": sampled,
            "content_mismatched": content_diffs,
            "manifest_compared": bool(m_rows),
            "manifest_mismatched": manifest_diffs,
            "tables": results,
            "message": msg,
            "finished_at": db.now_iso(),
        }

    @staticmethod
    def _manifest_rows_map(manifest: Optional[list]) -> dict:
        """manifest → {表名(小写): 迁移时写入行数}（大小写不敏感，兼容达梦/Oracle 大写）。"""
        out = {}
        for m in manifest or []:
            if m.get("status") == "ok" and m.get("source_table"):
                out[str(m["source_table"]).lower()] = int(m.get("rows_written") or 0)
        return out

    @staticmethod
    def _diff_samples(src_rows, tgt_rows) -> int:
        """逐行比对两侧归一化抽样行，返回差异行数。"""
        norm = DbMigrationEngine._norm_sample_rows
        s_rows = norm(src_rows)
        t_rows = norm(tgt_rows)
        diff = 0
        for i in range(max(len(s_rows), len(t_rows))):
            s = s_rows[i] if i < len(s_rows) else None
            t = t_rows[i] if i < len(t_rows) else None
            if s != t:
                diff += 1
        return diff

    @staticmethod
    def _norm_sample_rows(rows):
        """归一化抽样行：bool→0/1（pymysql tinyint(1) 返回 bool，
        与 PG smallint 的 1/0 直比会误报），其余复用数据对比的归一化规则
        （None/bytes/datetime/float 统一成可比对字符串）。"""
        from core.data_compare import _norm_val
        out = []
        for r in rows or []:
            out.append(tuple("1" if v is True else "0" if v is False
                             else _norm_val(v) for v in r))
        return out

    @staticmethod
    def _sample_ref(db_type: str, schema: str, table: str) -> str:
        """抽样/计数查询的表引用（按方言引用标识符）。"""
        t = (db_type or "").lower()
        _s = (schema or "").strip()
        _t = str(table or "").replace('"', "").replace("]", "").replace("`", "")
        if t == "sqlserver":
            return "[%s].[%s]" % ((_s or "dbo").replace("]", ""), _t)
        if t in ("mysql", "mariadb", "tidb", "oceanbase"):
            return "`%s`" % _t          # MySQL 系：双引号在默认 sql_mode 下是字符串
        return ('"%s"."%s"' % (_s.replace('"', ""), _t) if _s else '"%s"' % _t)

    @staticmethod
    def _fetch_sample(db_type, host, port, user, password, database, table, n,
                      schema=None):
        """按第一列排序取前 n 行（内容校验抽样）。不支持的原生库型返回 None。

        schema：PG 系（含金仓/瀚高/优炫）必须带上，否则只能碰 search_path 里的
        public，表在其它 schema 时抽样直接报 relation not exist。
        """
        from core.data_compare import _get_columns, _sample_sql
        db_type = (db_type or "").lower()
        # JDBC 优先（与迁移数据通道一致）
        try:
            from core.sync.plugins import jdbc_bridge as _jb
            if _jb.enabled(None):
                _ref = DbMigrationEngine._sample_ref(db_type, schema or "", table)
                _conn = _jb.connect_raw(db_type, host, port, database or "",
                                        user or "", password or "")
                try:
                    with _conn.cursor() as _cur:
                        _cur.execute("SELECT * FROM %s WHERE 1=0" % _ref)
                        _cols = [d[0] for d in (_cur.description or [])]
                        if not _cols:
                            return None
                        _cur.execute(_sample_sql(db_type, _ref, _cols[0], int(n)))
                        return _cur.fetchall()
                finally:
                    _conn.close()
        except Exception as _exc:           # noqa: BLE001
            logger.debug("[db_migrate] JDBC 抽样失败，回退原生（%s）: %s",
                         db_type, str(_exc)[:150])
        if db_type in ("mysql", "mariadb"):
            import pymysql
            conn = pymysql.connect(host=host, port=config.resolve_port(db_type, port), user=user,
                                   password=password, database=database,
                                   connect_timeout=config.SYNC_CONNECT_TIMEOUT, charset="utf8mb4")
        elif db_type in ("postgresql", "kingbase", "highgo", "uxdb"):
            import psycopg2
            conn = psycopg2.connect(host=host, port=config.resolve_port(db_type, port), user=user,
                                    password=password, dbname=database,
                                    connect_timeout=config.SYNC_CONNECT_TIMEOUT)
        elif db_type in ("dameng", "oracle", "sqlserver"):
            # 这三类走平台内置 JDBC 通道（离线包随附 jar，零客户端安装）。
            # 旧实现直接 return None → 目标为它们时校验永远只比行数，
            # 报告却写着「行数 + 抽样」，属于能力虚报。
            from core import jdbc as _jdbc
            conn = _jdbc.connect(db_type, host, int(port or 0), database or "",
                                 user, password or "")
        else:
            return None
        _is_jdbc = db_type in ("dameng", "oracle", "sqlserver")
        try:
            cur = conn.cursor()
            _sch = (schema or "").strip()
            if _is_jdbc:
                # jaydebeapi 只认 ? 占位符，information_schema 查询不能复用；
                # 用 WHERE 1=0 取列名（无参数，跨方言安全）
                ref0 = DbMigrationEngine._sample_ref(db_type, _sch, table)
                cur.execute("SELECT * FROM %s WHERE 1=0" % ref0)
                cols = [d[0] for d in (cur.description or [])]
            else:
                cols = _get_columns(conn, db_type, database, _sch, table)
            if not cols:
                return None
            if db_type in ("mysql", "mariadb"):
                ref = "`{}`".format(table.replace("`", ""))
            else:
                ref = DbMigrationEngine._sample_ref(db_type, _sch, table)
            cur.execute(_sample_sql(db_type, ref, cols[0], int(n)))
            return cur.fetchall()
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _count_rows(db_type, host, port, user, password, database, table,
                    schema=None) -> int:
        db_type = (db_type or "").lower()
        # JDBC 优先：与迁移数据通道保持一致（客户无需装原生驱动）
        try:
            from core.sync.plugins import jdbc_bridge as _jb
            if _jb.enabled(None):
                _ref = DbMigrationEngine._sample_ref(db_type, schema or "", table)
                _conn = _jb.connect_raw(db_type, host, port, database or "",
                                        user or "", password or "")
                try:
                    with _conn.cursor() as _cur:
                        _cur.execute("SELECT COUNT(*) FROM %s" % _ref)
                        return int(_cur.fetchone()[0])
                finally:
                    _conn.close()
        except Exception as _exc:           # noqa: BLE001
            logger.debug("[db_migrate] JDBC 计数失败，回退原生（%s）: %s",
                         db_type, str(_exc)[:150])
        # 金仓/PG 系：原生直连（database 是库隔离语义，绝不能拼 "库"."表" 前缀
        # ——此前 kingbase 走 JDBC 分支拼前缀，报 relation does not exist）
        if db_type in ("kingbase", "postgresql", "highgo", "uxdb"):
            import psycopg2
            conn = psycopg2.connect(host=host, port=config.resolve_port(db_type, port), user=user,
                                    password=password, dbname=database,
                                    connect_timeout=config.SYNC_CONNECT_TIMEOUT)
            try:
                with conn.cursor() as cur:
                    # schema 前缀：不指定时依赖 search_path（默认 public），
                    # 表在其它 schema 时旧实现报 relation not exist 或计 0
                    _sch = (schema or "").strip()
                    _tbl = table.replace('"', "")
                    ref = ('"{}"."{}"'.format(_sch.replace('"', ""), _tbl)
                           if _sch else '"{}"'.format(_tbl))
                    cur.execute("SELECT COUNT(*) FROM {}".format(ref))
                    return int(cur.fetchone()[0])
            finally:
                conn.close()
        # SQL Server：JDBC 通道（[schema].[table] 引用；旧实现落到 -1 → 全表 mismatch）
        if db_type == "sqlserver":
            from core import jdbc as _jdbc
            conn = _jdbc.connect(db_type, host, int(port or 0), database or "",
                                 user, password or "")
            try:
                with conn.cursor() as cur:
                    ref = DbMigrationEngine._sample_ref(
                        db_type, (schema or "dbo"), table)
                    cur.execute("SELECT COUNT(*) FROM %s" % ref)
                    return int(cur.fetchone()[0])
            finally:
                conn.close()

        # 达梦 / Oracle：JDBC 通道（驱动 jar 随离线包内置，零安装）
        if db_type in ("dameng", "oracle"):
            from core import jdbc as _jdbc
            # 达梦/Oracle 未加引号标识符自动转大写，目标表由 writer
            # 按 _upper 建表 → 查询表名必须大写
            tbl = table.replace('"', "").upper()
            # schema 前缀：达梦 src_db_name 即 schema；Oracle src_db_name 是
            # 服务名，前缀必须用 schema（src_schema > username > db_name）
            _owner = (schema or "").strip()
            q = f'"{tbl}"'
            if _owner:
                q = f'"{_owner.replace(chr(34), "")}".' + q
            sql = f"SELECT COUNT(*) FROM {q}"
            conn = _jdbc.connect(db_type, host, int(port or 0),
                                 database or "", user, password or "")
            try:
                cur = conn.cursor()
                cur.execute(sql)
                return int(cur.fetchone()[0])
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        if db_type in ("mysql", "mariadb"):
            import pymysql
            conn = pymysql.connect(host=host, port=config.resolve_port(db_type, port), user=user,
                                   password=password, database=database,
                                   connect_timeout=config.SYNC_CONNECT_TIMEOUT, charset="utf8mb4")
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) FROM `{}`".format(table.replace("`", "")))
                    return int(cur.fetchone()[0])
            finally:
                conn.close()
        if db_type == "postgresql":
            import psycopg2
            conn = psycopg2.connect(host=host, port=config.resolve_port(db_type, port), user=user,
                                    password=password, dbname=database,
                                    connect_timeout=config.SYNC_CONNECT_TIMEOUT)
            try:
                with conn.cursor() as cur:
                    cur.execute('SELECT COUNT(*) FROM "{}"'.format(table.replace('"', "")))
                    return int(cur.fetchone()[0])
            finally:
                conn.close()
        return -1


    # ------------------------- 预演 / 断点续跑辅助 -------------------------
    def dry_run(self, plan_id: int) -> dict:
        """迁移预演（对标 influxdb2tsfile discover + --dry-run）。

        只读操作：探查源库表清单与行数（系统统计采样值），给出将执行的
        阶段与写入方式，不读取业务数据、不写目标端。结果存入
        phases_json["dry_run"] 供前端/详情查看，不改变计划状态。
        """
        plan = self.get_plan(plan_id, hide_secret=False)
        if not plan:
            raise ValueError(f"迁移计划不存在: {plan_id}")
        if plan["status"] in (ST_CHECKING, ST_MIGRATING, ST_VERIFYING):
            raise ValueError("计划正在执行中，无法预演")
        types = plan.get("migrate_types") or []
        result: Dict[str, Any] = {
            "ok": False, "phase": "dry_run",
            "src": f"{plan['src_db_type']} {plan['src_host']}:{plan.get('src_port') or '-'}/"
                   f"{plan['src_db_name']}",
            "tgt": f"{plan['tgt_db_type']} {plan['tgt_host']}:{plan.get('tgt_port') or '-'}/"
                   f"{plan['tgt_db_name']}",
            "planned_phases": list(types),
            "write_mode": ("overwrite（结构+全量：目标表按源端 schema 重建，可重复执行）"
                           if "structure" in types else "append（仅全量追加，不清空目标表）"),
            "tables": [], "tables_total": 0, "approx_rows_total": 0,
            "note": ("行数取自源库系统统计信息（采样值，仅供预演评估）；"
                     "结构映射由同步引擎按列元数据自动转换（含主键/自增还原与"
                     "异源类型归一化）"),
            "generated_at": db.now_iso(),
        }
        try:
            tables, note = self._list_source_tables(plan)
            if note:
                result["note"] += f"；{note}"
            result["tables"] = tables
            result["tables_total"] = len(tables)
            result["approx_rows_total"] = sum(int(t.get("approx_rows") or 0) for t in tables)
            result["ok"] = True
            result["message"] = (f"预演完成：{len(tables)} 张表，"
                                 f"约 {result['approx_rows_total']} 行待迁移"
                                 if tables else "未获取到表清单（见 note）")
        except Exception as e:  # noqa: BLE001
            result["message"] = f"预演失败: {e}"
        phases = plan.get("phases_json") or {}
        phases["dry_run"] = result
        self._set(plan_id, phases_json=json.dumps(phases, ensure_ascii=False))
        return result

    def _list_source_tables(self, plan: dict) -> tuple:
        """源库表清单（表名 + 统计行数采样值）。返回 ([{name, approx_rows}], note)。"""
        db_type = (plan.get("src_db_type") or "").lower()
        db_name = (plan.get("src_db_name") or "").strip()
        user = (plan.get("src_username") or "").strip()
        owner = (user or db_name).replace("'", "''").upper()
        qname = db_name.replace("'", "''")
        if db_type in ("mysql", "mariadb"):
            sql = ("SELECT table_name, IFNULL(table_rows,0) FROM information_schema.tables"
                   f" WHERE table_schema='{qname}' AND table_type='BASE TABLE'"
                   " ORDER BY table_name")
        elif db_type in ("postgresql", "kingbase"):
            sql = ("SELECT t.table_name, COALESCE(s.n_live_tup, 0)"
                   " FROM information_schema.tables t"
                   " LEFT JOIN pg_stat_user_tables s ON s.relname = t.table_name"
                   " WHERE t.table_schema NOT IN ('pg_catalog','information_schema',"
                   "'sys_catalog','sys') AND t.table_type='BASE TABLE' ORDER BY 1")
        elif db_type in ("oracle", "dameng"):
            sql = (f"SELECT table_name, NVL(num_rows, 0) FROM all_tables"
                   f" WHERE owner = '{owner}' ORDER BY table_name")
        elif db_type == "sqlserver":
            sql = ("SELECT t.TABLE_NAME, ISNULL(SUM(p.rows), 0)"
                   " FROM INFORMATION_SCHEMA.TABLES t"
                   " JOIN sys.objects o ON o.name = t.TABLE_NAME AND o.type='U'"
                   " LEFT JOIN sys.partitions p ON p.object_id = o.object_id"
                   " AND p.index_id IN (0,1)"
                   f" WHERE t.TABLE_CATALOG='{qname}' AND t.TABLE_TYPE='BASE TABLE'"
                   " GROUP BY t.TABLE_NAME ORDER BY 1")
        else:
            return [], f"暂不支持预览该源类型（{db_type}）的表清单"
        conn = _stats_connect(db_type, plan.get("src_host") or "",
                              int(plan.get("src_port") or 0) or None,
                              db_name, user, plan.get("src_password") or "")
        out = []
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql)
                for r in cur.fetchall():
                    out.append({"name": str(r[0]),
                                "approx_rows": int(r[1] or 0)})
            finally:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001
                    pass
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        return out, ""

    def _clear_target_table(self, plan: dict, table: str) -> tuple:
        """清空目标端单表（断点续跑时失败表重迁前的幂等保障）。

        达梦/Oracle 未加引号标识符按大写存储（与 writer 建表一致）。
        返回 (ok, message)；不支持的类型如实返回原因（调用方记 warning，
        绝不静默跳过——留着部分行重迁会制造重复）。
        """
        db_type = (plan.get("tgt_db_type") or "").lower()
        table = (table or "").replace('"', "").replace("`", "")
        if db_type in ("mysql", "mariadb"):
            ref = "`{}`".format(table.replace("`", ""))
        elif db_type in ("postgresql", "kingbase"):
            ref = '"{}"'.format(table)
        elif db_type in ("dameng", "oracle"):
            tbl = table.upper()
            ref = '"{}"'.format(tbl)
            database = (plan.get("tgt_db_name") or "").replace('"', "")
            if database:
                ref = '"{}".'.format(database) + ref
        else:
            return False, f"目标类型 {db_type} 暂不支持自动清表，请手工清空后重试"
        try:
            conn = _stats_connect(db_type, plan.get("tgt_host") or "",
                                  int(plan.get("tgt_port") or 0) or None,
                                  plan.get("tgt_db_name") or "",
                                  plan.get("tgt_username") or "",
                                  plan.get("tgt_password") or "")
        except Exception as e:  # noqa: BLE001
            return False, f"目标库连接失败: {str(e)[:200]}"
        try:
            cur = conn.cursor()
            try:
                cur.execute(f"DELETE FROM {ref}")
                conn.commit()
                return True, "已清空"
            finally:
                try:
                    cur.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            return False, f"清表失败: {str(e)[:200]}"
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _collect_dm_table_stats(self, plan: dict, tables: list) -> dict:
        """达梦目标迁移完成后逐表收集统计信息（CALL SP_TAB_STAT_INIT）。

        best-effort：单表失败记入 failed 列表，不阻断迁移结论（可事后手工
        补执行）；连接失败如实返回原因。
        """
        schema = (plan.get("tgt_username") or plan.get("tgt_db_name") or ""
                  ).strip().upper()
        # 安全整改：CALL 语句是字符串拼接，schema 来自迁移计划，
        # 必须限定为合法标识符，仅剔除引号不足以阻止 SQL 注入。
        import re
        if not re.fullmatch(r"[A-Za-z0-9_$#]+", schema or ""):
            return {"executed": False, "reason": "目标模式名含非法字符，已跳过统计收集"}
        if not schema or not tables:
            return {"executed": False, "reason": "缺少模式名或表清单"}
        try:
            conn = _stats_connect("dameng", plan.get("tgt_host") or "",
                                  int(plan.get("tgt_port") or 0) or None,
                                  plan.get("tgt_db_name") or "",
                                  plan.get("tgt_username") or "",
                                  plan.get("tgt_password") or "")
        except Exception as e:  # noqa: BLE001
            # dmPython 缺失（DriverUnavailable）等 → JDBC 兜底（jar 随离线包内置）
            try:
                from core import jdbc
                conn = jdbc.connect("dameng", plan.get("tgt_host") or "",
                                    int(plan.get("tgt_port") or 0) or None,
                                    plan.get("tgt_db_name") or "",
                                    plan.get("tgt_username") or "",
                                    plan.get("tgt_password") or "")
            except Exception as e2:  # noqa: BLE001
                return {"executed": False,
                        "reason": f"目标达梦连接失败: {str(e2)[:200]}"}
        collected, failed = [], []
        try:
            for t in tables:
                tbl = (t or "").strip().upper()
                # 与 schema 同口径：表名必须是合法标识符，拒绝含引号/SQL
                # 片段的清单项（best-effort，跳过不影响迁移主结论）。
                if not tbl or not re.fullmatch(r"[A-Za-z0-9_$#]+", tbl):
                    continue
                try:
                    cur = conn.cursor()
                    try:
                        cur.execute(f"CALL SP_TAB_STAT_INIT('{schema}', '{tbl}')")
                    finally:
                        try:
                            cur.close()
                        except Exception:  # noqa: BLE001
                            pass
                    collected.append(tbl)
                except Exception as e:  # noqa: BLE001 - 单表失败不阻断
                    failed.append({"table": tbl, "error": str(e)[:150]})
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        return {"executed": True, "schema": schema,
                "collected": collected, "failed": failed}


engine = DbMigrationEngine()
