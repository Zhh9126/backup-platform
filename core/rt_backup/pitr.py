# -*- coding: utf-8 -*-
"""PITR（Point-In-Time Recovery）恢复引擎。

职责边界：
  1. **选点**   —— 依据 ``recovery_journal`` 把「恢复到任意时间点」翻译成一条精确的恢复链；
  2. **校验**   —— 判定链完整性（缺口 / 产物缺失 / 校验和不符 / 位点断裂）并给出可读原因；
  3. **执行**   —— 驱动底层引擎真正落地恢复：

     - File : :meth:`core.engines.file.FileBackupEngine.restore` 传入 ``chain_override``，
       按 全量 → 增量(时间升序) 顺序解包 tar 归档；
     - DB   : :func:`core.restore_extras.mysql_pitr_restore` /
       :func:`core.restore_extras.pg_pitr_restore`，并把停止位点
       （binlog file:pos / WAL LSN）一并下传。

设计约束（与 T01/T02/T03 一致）：
  - 只读 ``core.models``，**不自建 sqlite3 连接**；
  - ``DEMO_MODE=on`` 或任务 ``demo_only`` 或链上存在仿真产物时，一律走仿真恢复，
    绝不触碰真实数据库/目标目录；
  - 每次恢复（含仿真、含失败）都落 ``restore_records``，供恢复记录页审计。

典型用法::

    from core import rt_backup

    pitr = rt_backup.get_pitr()
    plan = pitr.build_plan(task_id=7, target_ts="2025-07-31T10:20:00+08:00")
    if plan.complete:
        result = pitr.restore(7, plan.target_ts, target={"target_dir": "/tmp/r"})
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import config
import core.db as db
import core.models as models

from .journal import RecoveryJournal
from .repo import LogRepository
from .types import (
    FILE_DB_TYPE,
    KIND_DB_LOG,
    KIND_FILE,
    RP_DB_FULL,
    RP_DB_LOG,
    RecoveryPoint,
    RestorePlan,
    RtConfig,
    norm_path,
)

# 恢复记录状态（与 restore_records.status 既有取值保持一致）
ST_SUCCESS = "success"
ST_FAILED = "failed"

# MySQL 系列引擎（走 binlog PITR）
_MYSQL_ENGINES = ("mysql", "mariadb")
# PostgreSQL 系列引擎（走 WAL PITR）
# 拍板 Q4：Kingbase 本期**不**并入 _PG_ENGINES —— 虽然协议兼容，
# 但 pg_pitr_restore 依赖 pg_ctl/recovery.signal 的具体路径与文件名，
# 未在真实金仓环境验证前并入会产生「看似能恢复实则失败」的假可用性。
_PG_ENGINES = ("postgresql", "postgres", "pg")
# T06 已具备日志捕获、但尚不支持自动回放的信创引擎（拍板 Q3/Q4）
_T06_CDC_ENGINES = ("oracle", "kingbase", "dameng")

# 用户/前端传入的「无时区」时间点（可选秒）——需补时区后再做字符串比较
_NAIVE_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?$")

# binlog 文件名里的序号（mysql-bin.000007 → 7），用于段排序与"基准之前"判定。
# 直接用字符串比较在序号跨位数（.000009 vs .000010）时恰好成立，但一旦用户
# 自定义了非零填充的 log-bin 前缀就会错，因此按数值比较。
_BINLOG_NUM_RE = re.compile(r"(\d+)$")


def _binlog_sort_key(name: str) -> Tuple[int, str]:
    """binlog 文件排序键：有数字后缀按数字，否则按字符串兜底。"""
    m = _BINLOG_NUM_RE.search(str(name or ""))
    if m:
        return (int(m.group(1)), str(name))
    return (0, str(name))


def normalize_ts(ts: str) -> str:
    """把目标时间点归一成与 recovery_journal.pit_at 相同的格式。

    2026-11-13 真机暴露：journal 里的 pit_at 是
    ``2026-11-13T21:07:16+08:00``，而前端/脚本常传
    ``2026-11-13 21:07:56``（空格分隔、无时区）。SQL 用字符串比较
    ``pit_at <= ?`` 时，``'T'``(0x54) > ``' '``(0x20)，**所有恢复点都被判成
    “晚于目标时间”**，链头 db-full 被整条丢弃 → 报
    “链头缺失基准全量：最早可用点 N 为 db-log，请先做一次全量备份”，
    与真实原因完全不符。这里统一：

    - 空格分隔 → ``T`` 分隔；
    - 无时区 → 按平台本地时区补齐（与 ``db.now_iso()`` 一致）；
    - 空值 → 当前时间（恢复到最新）。
    """
    s = (ts or "").strip()
    if not s:
        return db.now_iso()
    local_zone = datetime.fromisoformat(db.now_iso()).tzinfo
    try:
        value = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=local_zone)
        return value.astimezone(local_zone).isoformat(timespec="seconds")
    except (TypeError, ValueError) as exc:
        raise ValueError("恢复时间点不是有效的 ISO 日期时间") from exc


class PITRRestore:
    """按时间点恢复的服务类。

    **无状态**：不持有任务上下文，所有方法显式接收 ``task_id``，
    因此可以被 :func:`core.rt_backup.get_pitr` 当作单例反复复用。
    """

    def __init__(self, logger=None) -> None:
        self.logger = logger or db.get_logger("rt.pitr")
        self.journal = RecoveryJournal(logger=self.logger)

    # ==================================================================
    # 只读查询
    # ==================================================================
    def points(self, task_id: int, start: str = None, end: str = None,
               kind: str = None, limit: int = 500, offset: int = 0,
               order: str = "desc") -> List[dict]:
        """列出某任务的恢复点（UI 明细表 / 下拉选点用）。"""
        rows = self.journal.list_points(
            int(task_id), start=start, end=end, kind=kind,
            limit=int(limit), offset=int(offset), order=order)
        return [p.to_dict() for p in rows]

    def timeline(self, task_id: int, start: str = None, end: str = None,
                 buckets: int = 200, detail_limit: int = 200) -> dict:
        """时间轴聚合数据（前端 T05 直接消费）。"""
        return self.journal.timeline(int(task_id), start=start, end=end,
                                     buckets=int(buckets),
                                     detail_limit=int(detail_limit))

    def window(self, task_id: int) -> dict:
        """可恢复窗口：``[最早恢复点, 最晚恢复点]`` 及总量统计。"""
        task_id = int(task_id)
        earliest = self.journal.list_points(task_id, limit=1, order="asc")
        latest = self.journal.latest(task_id)
        total = self.journal.count(task_id)
        # Bounded UI scan. Mark truncation explicitly rather than inventing a complete window.
        points = self.journal.list_points(task_id, limit=10000, order="asc")
        coverage = self.journal.coverage_segments(points)
        return {
            "task_id": task_id,
            "earliest": earliest[0].pit_at if earliest else "",
            "latest": latest.pit_at if latest else "",
            "total": total,
            "coverage_segments": coverage["segments"], "coverage_gaps": coverage["gaps"],
            "coverage_truncated": total > len(points), "coverage_validation": "metadata_only",
            "kind": (KIND_DB_LOG
                     if self.journal.count(task_id, kind=RP_DB_LOG) > 0
                     else KIND_FILE),
        }

    # ==================================================================
    # 恢复计划
    # ==================================================================
    def build_plan(self, task_id: int, target_ts: str = "",
                   strict: bool = True) -> RestorePlan:
        """解析恢复到 ``target_ts`` 的完整计划。

        Args:
            task_id: 备份任务 ID。
            target_ts: 目标时间点（ISO8601）；留空表示「恢复到最新」。
            strict: True 时执行完整的产物存在性/校验和校验（慢但可靠）；
                False 时只做链结构判定（供 UI 高频预览）。

        Returns:
            :class:`RestorePlan`。``complete=False`` 时 ``gap_reason`` 说明原因，
            调用方可选择 ``force=True`` 强行恢复（尽力而为）。
        """
        task_id = int(task_id)
        task = models.get_task(task_id) or {}
        if not task:
            return RestorePlan(task_id=task_id, target_ts=target_ts or "",
                               complete=False,
                               gap_reason=f"任务 {task_id} 不存在")

        rt_cfg = RtConfig.from_task(task)
        # Empty means latest captured point, not the current wall clock beyond captured logs.
        if not target_ts:
            latest = self.journal.latest(task_id)
            target_ts = latest.pit_at if latest else ""
        target_ts = normalize_ts(target_ts)

        chain = self.journal.resolve_chain(task_id, target_ts)
        kind = self._infer_kind(chain, rt_cfg)

        if strict:
            ok, reason = self.journal.validate_chain(chain)
        else:
            ok, reason = self._quick_validate(chain)

        if ok and kind == KIND_DB_LOG and chain:
            if datetime.fromisoformat(target_ts) > datetime.fromisoformat(normalize_ts(chain[-1].pit_at)):
                ok, reason = False, "目标时间超出已封存日志覆盖范围，请等待日志捕获或选择较早时间"
        base_point = chain[0] if (chain and chain[0].is_full) else None
        archives: List[str] = [p.object_key for p in chain if p.object_key]
        stop_file, stop_pos, stop_lsn = self._stop_position(chain)

        plan = RestorePlan(
            task_id=task_id,
            kind=kind,
            engine=(task.get("db_type") or FILE_DB_TYPE),
            target_ts=target_ts,
            base_point=base_point,
            chain=chain,
            archives=archives,
            stop_binlog_file=stop_file,
            stop_binlog_pos=stop_pos,
            stop_lsn=stop_lsn,
            complete=bool(ok),
            gap_reason=reason,
            total_bytes=sum(int(p.size_bytes or 0) for p in chain),
        )
        self.logger.info("[rt.pitr] task=%s 计划: %s complete=%s %s",
                         task_id, plan.summary(), plan.complete,
                         plan.gap_reason)
        return plan

    def preview(self, task_id: int, target_ts: str = "") -> dict:
        """UI 二次确认弹窗用的轻量预览（不做校验和计算）。"""
        plan = self.build_plan(int(task_id), target_ts, strict=False)
        data = plan.to_dict()
        # 预览只回传链的头尾与条数，避免上千条增量把响应撑爆
        chain = plan.chain
        data["chain"] = [p.to_dict() for p in (chain[:1] + chain[-5:]
                                               if len(chain) > 6 else chain)]
        data["chain_truncated"] = len(chain) > 6
        data["archives"] = [norm_path(a) for a in plan.archives[:5]]
        return data

    @staticmethod
    def _infer_kind(chain: List[RecoveryPoint], rt_cfg: RtConfig) -> str:
        """根据链内容判定恢复语义；链为空时回落到任务配置。"""
        for point in chain:
            if point.rp_kind in (RP_DB_LOG, RP_DB_FULL):
                return KIND_DB_LOG
        if chain:
            return KIND_FILE
        return rt_cfg.capture_kind

    @staticmethod
    def _quick_validate(chain: List[RecoveryPoint]) -> Tuple[bool, str]:
        """结构级快速校验：只看链头是否为全量、产物路径是否登记。"""
        return RecoveryJournal().validate_chain(chain, check_artifacts=False)

    @staticmethod
    def _stop_position(chain: List[RecoveryPoint]) -> Tuple[str, int, str]:
        """从链尾推导 PITR 停止位点 ``(binlog_file, binlog_pos, wal_lsn)``。"""
        stop_file, stop_pos, stop_lsn = "", 0, ""
        for point in chain:
            if point.binlog_end_file:
                stop_file, stop_pos = point.binlog_end_file, int(point.binlog_end_pos or 0)
            elif point.binlog_file:
                stop_file, stop_pos = point.binlog_file, int(point.binlog_pos or 0)
            if point.wal_end_lsn:
                stop_lsn = point.wal_end_lsn
            elif point.wal_lsn:
                stop_lsn = point.wal_lsn
        return stop_file, stop_pos, stop_lsn


    # ==================================================================
    # 恢复执行
    # ==================================================================
    def restore(self, task_id: int, target_ts: str = "", target: dict = None,
                operator: str = "", dry_run: bool = False,
                force: bool = False, confirm_same_db: bool = False) -> dict:
        """串行执行同一任务的 PITR，避免并发覆盖同一目标库/目录。"""
        from core.operation_lease import operation_lease
        with operation_lease("rt-pitr:%s" % int(task_id), ttl=300) as ensure_owned:
            result = self._restore_locked(task_id, target_ts, target, operator,
                                          dry_run, force, confirm_same_db)
            ensure_owned()
            return result

    def _restore_locked(self, task_id: int, target_ts: str = "", target: dict = None,
                        operator: str = "", dry_run: bool = False,
                        force: bool = False,
                        confirm_same_db: bool = False) -> dict:
        """执行 PITR 恢复。

        Args:
            task_id: 备份任务 ID。
            target_ts: 目标时间点；留空=恢复到最新。
            target: 目标描述。File 用 ``{"target_dir": "/path"}``；
                DB 用 ``{"host","port","user","password","db","data_dir"}``，
                缺省时回落到任务自身连接信息（原地恢复）。
            operator: 操作人（审计用）。
            dry_run: 只出计划不落地。
            force: 链不完整时强行恢复（尽力而为）。

        Returns:
            ``{ok, message, plan, simulated, duration_sec, restore_id}``
        """
        task_id = int(task_id)
        target = dict(target or {})
        started_at = db.now_iso()
        t0 = time.time()

        task = models.get_task(task_id, include_secret=True) or {}
        if not task:
            return {"ok": False, "message": f"任务 {task_id} 不存在",
                    "plan": None, "simulated": False, "duration_sec": 0.0,
                    "restore_id": 0}

        plan = self.build_plan(task_id, target_ts, strict=True)

        if dry_run:
            return {"ok": plan.complete, "message": plan.gap_reason or plan.summary(),
                    "plan": plan.to_dict(), "simulated": False,
                    "dry_run": True, "duration_sec": round(time.time() - t0, 3),
                    "restore_id": 0}

        if not plan.complete and not force:
            message = f"恢复计划不完整，已中止：{plan.gap_reason}"
            restore_id = self._record(task, plan, target, started_at,
                                      ST_FAILED, message, operator)
            self.logger.warning("[rt.pitr] task=%s %s", task_id, message)
            return {"ok": False, "message": message, "plan": plan.to_dict(),
                    "simulated": False,
                    "duration_sec": round(time.time() - t0, 3),
                    "restore_id": restore_id}

        # ---- 安全闸 1：未指定目标 = 原位覆盖，必须显式确认 ----
        # 旧实现缺省把 target 回落到任务自身实例（pitr._target_conn），
        # 客户端只传 task_id 就会**覆盖生产库**且无任何确认，与
        # scheduler.run_restore_now 的同名确认闸口（confirm_same_db）不一致。
        _tgt = target or {}
        _explicit_target = any(str(_tgt.get(k) or "").strip() for k in
                               ("db", "target_db", "target_dir", "host",
                                "target_host"))
        if plan.kind == KIND_DB_LOG and not _explicit_target and not confirm_same_db:
            message = ("未指定恢复目标：本次会按源库名恢复到**源实例**（原位覆盖），"
                       "现有数据将被改写且不可撤销。异名/异实例恢复请传 "
                       "target={host,port,db}；确需原地覆盖请传 confirm_same_db=true。")
            restore_id = self._record(task, plan, target, started_at,
                                      ST_FAILED, message, operator)
            self.logger.warning("[rt.pitr] task=%s %s", task_id, message)
            return {"ok": False, "message": message, "plan": plan.to_dict(),
                    "simulated": False, "need_confirm": True,
                    "duration_sec": round(time.time() - t0, 3),
                    "restore_id": restore_id}

        # ---- 安全闸 2：恢复前自动预检（与常规恢复同一套闸门） ----
        # CDC 恢复此前**完全绕过** backup_precheck（产物/sha256/工具/空间），
        # 是唯一一条没有环境预检的恢复入口。
        sim_reason = self._simulate_reason(task, plan)
        if not sim_reason:
            _pf = self._precheck(plan, _tgt)
            if _pf and not _pf.get("ok"):
                _fails = [it.get("message", "") for it in _pf.get("items", [])
                          if it.get("level") == "fail"]
                message = ("恢复预检未通过，已拦截本次 CDC 恢复: "
                           + "；".join(_fails)[:400])
                restore_id = self._record(task, plan, target, started_at,
                                          ST_FAILED, message, operator)
                self.logger.warning("[rt.pitr] task=%s %s", task_id, message)
                return {"ok": False, "message": message, "plan": plan.to_dict(),
                        "simulated": False, "precheck": _pf,
                        "duration_sec": round(time.time() - t0, 3),
                        "restore_id": restore_id}
            if _pf:
                _warns = [it.get("message", "") for it in _pf.get("items", [])
                          if it.get("level") == "warn"]
                if _warns:
                    self.logger.info("[rt.pitr] task=%s 预检风险提醒: %s",
                                     task_id, "；".join(_warns)[:300])

        try:
            if sim_reason:
                outcome = self._simulate(task, plan, target, sim_reason)
            elif plan.kind == KIND_DB_LOG:
                outcome = self._restore_db(task, plan, target)
            else:
                outcome = self._restore_file(task, plan, target)
        except Exception as exc:  # 恢复失败必须落审计，不能只抛栈
            self.logger.error("[rt.pitr] task=%s 恢复异常: %s", task_id, exc)
            outcome = {"ok": False, "message": f"恢复异常: {exc}",
                       "simulated": False}

        if force and not plan.complete and outcome.get("ok"):
            outcome["partial_recovery"] = True
            outcome["ok"] = False
            outcome["message"] = "已执行尽力恢复，但恢复链不完整，无法确认达到目标时间点"
        duration = round(time.time() - t0, 3)
        status = ST_SUCCESS if outcome.get("ok") else ST_FAILED
        message = outcome.get("message") or ""
        if force and not plan.complete:
            message = f"[强制恢复/链不完整] {message}"

        restore_id = self._record(task, plan, target, started_at, status,
                                  message, operator)
        db.add_log("info" if outcome.get("ok") else "error", "rt.pitr",
                   f"任务 {task_id} PITR 恢复至 {plan.target_ts} "
                   f"{'成功' if outcome.get('ok') else '失败'}：{message}")
        result = {
            "ok": bool(outcome.get("ok")),
            "message": message,
            "plan": plan.to_dict(),
            "simulated": bool(outcome.get("simulated")),
            "duration_sec": duration,
            "restore_id": restore_id,
            "detail": outcome.get("detail") or {},
        }
        # GTID 模式 PITR 语义透出（顶层供 API/UI 直接读取）
        for k in ("gtid_mode", "gtid_preserved"):
            if k in outcome:
                result[k] = outcome[k]
        return result

    # ------------------------------------------------------------------
    # 恢复前预检（复用常规恢复的同一套探测）
    # ------------------------------------------------------------------
    @staticmethod
    def _precheck_enabled() -> bool:
        """开关取自 system_config.restore_auto_precheck（默认开）。"""
        try:
            raw = db.get_system_config("restore_auto_precheck")
        except Exception:                       # noqa: BLE001
            return True
        if raw is None or raw == "":
            return True
        return str(raw).strip().lower() in ("1", "true", "on", "yes")

    def _precheck(self, plan: RestorePlan, target: dict) -> Optional[dict]:
        """对链头全量产物做可恢复性预检；无记录/异常时返回 None（不阻断）。"""
        if not self._precheck_enabled() or not plan.base_point:
            return None
        rec_id = int(getattr(plan.base_point, "record_id", 0) or 0)
        if not rec_id:
            return None
        rec = db.query_one("SELECT * FROM backup_records WHERE id=?", (rec_id,))
        if not rec:
            return None
        host_info = None
        try:
            tid = (target or {}).get("target_host_id")
            if tid:
                from core import ssh_hosts
                host_info = ssh_hosts.get_host(int(tid), include_secret=True)
        except Exception:                       # noqa: BLE001
            host_info = None
        target_db = str((target or {}).get("db")
                        or (target or {}).get("target_db") or "").strip()
        try:
            from core import backup_precheck
            return backup_precheck.precheck_restore(dict(rec), host_info,
                                                    target_db or None)
        except Exception as exc:                # noqa: BLE001
            self.logger.warning("[rt.pitr] 恢复前预检执行异常（放行）: %s", exc)
            return None

    # ------------------------------------------------------------------
    # 具体恢复路径
    # ------------------------------------------------------------------
    @staticmethod
    def _simulate_reason(task: dict, plan: RestorePlan) -> str:
        """返回非空字符串表示应走仿真恢复，内容即原因。"""
        if config.DEMO_MODE == "on":
            return "DEMO_MODE=on 强制仿真"
        if task.get("demo_only"):
            return "任务标记为演示(demo_only)"
        if any(int(p.is_simulated or 0) for p in plan.chain):
            return "恢复链包含仿真产物，无法执行真实恢复"
        return ""

    def _simulate(self, task: dict, plan: RestorePlan, target: dict,
                  reason: str) -> dict:
        """仿真恢复：只校验链可读，不写目标端。"""
        readable = 0
        for point in plan.chain:
            if point.storage_tier == 1 and point.object_key \
                    and os.path.isfile(point.object_key):
                readable += 1
        self.logger.info("[rt.pitr] task=%s 仿真恢复（%s），链长 %d，可读产物 %d",
                         task.get("id"), reason, len(plan.chain), readable)
        return {
            "ok": True,
            "simulated": True,
            "message": (f"[仿真] {plan.summary()}；{reason}；"
                        f"链上 {readable}/{len(plan.chain)} 个产物可读"),
            "detail": {"readable_objects": readable,
                       "chain_length": len(plan.chain), "reason": reason},
        }

    def _restore_file(self, task: dict, plan: RestorePlan,
                      target: dict) -> dict:
        """文件 PITR：把 base-full + 时间升序的 file-inc 依次解包到目标目录。"""
        target_dir = (target.get("target_dir") or target.get("target_db")
                      or target.get("target_host") or "").strip()
        if not target_dir:
            return {"ok": False, "simulated": False,
                    "message": "文件恢复必须指定目标目录（target_dir）"}
        if not plan.archives:
            return {"ok": False, "simulated": False,
                    "message": "恢复链没有任何可用归档产物"}

        from core.engines import get_engine

        engine = get_engine(FILE_DB_TYPE, task, config.BACKUP_ROOT, self.logger)
        result = engine.restore(
            plan.archives[0],
            target_db=target_dir,
            chain_override=list(plan.archives),
        )
        return {
            "ok": bool(result.success),
            "simulated": bool(result.simulated),
            "message": (f"{result.message}（回放 {len(plan.archives)} 个归档，"
                        f"目标 {norm_path(target_dir)}）"),
            "detail": {"target_dir": norm_path(target_dir),
                       "archives": len(plan.archives)},
        }

    def _restore_db(self, task: dict, plan: RestorePlan, target: dict) -> dict:
        """数据库 PITR：全量恢复 + 日志段回放至停止位点。"""
        if not plan.base_point or not plan.base_point.object_key:
            return {"ok": False, "simulated": False,
                    "message": "恢复链缺少全量基准（db-full），无法执行数据库 PITR"}

        full_path = plan.base_point.object_key
        if not os.path.isfile(full_path):
            return {"ok": False, "simulated": False,
                    "message": f"全量产物缺失：{norm_path(full_path)}"}

        conn = self._target_conn(task, target)
        engine_key = (task.get("db_type") or "").lower()
        log_dir = self._log_dir(plan)

        import core.restore_extras as restore_extras

        if engine_key in _MYSQL_ENGINES:
            conn.update({
                "binlog_file": plan.stop_binlog_file,
                "binlog_pos": int(plan.base_point.binlog_pos or 0),
                "binlog_dir": log_dir,
            })
            # 多段逐文件回放：修复旧版只回放单个 binlog 文件的跨段缺口。
            # 段序**必须按 binlog 文件序号**排（而不是入链顺序）：封存时刻
            # 受轮转/手动触发影响，链序可能与真实日志顺序不一致，乱序回放
            # 会把后发生的事务先应用，导致主键冲突/数据错乱。
            log_points = [p for p in plan.chain
                          if p.rp_kind == RP_DB_LOG and p.object_key]
            log_points.sort(key=lambda p: _binlog_sort_key(p.binlog_file))
            base_file = (getattr(plan.base_point, "binlog_file", "") or "")
            segments = []
            for idx, p in enumerate(log_points):
                seg_file = (p.binlog_file or "")
                if base_file and seg_file and _binlog_sort_key(seg_file) < \
                        _binlog_sort_key(base_file):
                    continue  # 基准全量之前的段（内容已含在全量中）
                start = 4
                if base_file and seg_file == base_file \
                        and int(plan.base_point.binlog_pos or 0) > 4:
                    start = int(plan.base_point.binlog_pos)
                stop = None
                is_last = idx == len(log_points) - 1
                if is_last and plan.stop_binlog_file \
                        and seg_file == plan.stop_binlog_file \
                        and int(plan.stop_binlog_pos or 0) > 4:
                    stop = int(plan.stop_binlog_pos)
                segments.append({"path": p.object_key, "start_pos": start,
                                 "stop_pos": stop})
            if segments:
                conn["segments"] = segments
                conn["stop_datetime"] = plan.target_ts
            raw = restore_extras.mysql_pitr_restore(full_path, plan.target_ts, conn)
        elif engine_key in _PG_ENGINES:
            conn.setdefault("data_dir", target.get("data_dir") or "")
            raw = restore_extras.pg_pitr_restore(full_path, plan.target_ts, conn)
        elif engine_key in _T06_CDC_ENGINES:
            # T06 已能持续捕获这三种引擎的逻辑变更段（.jsonl / WAL），
            # 但「段回放」依赖各自的官方工具链（拍板 Q3/Q4：本期不做）。
            # 这里显式告知用户「已捕获、暂不能自动回放」，避免误以为没备份。
            log_segments = [p for p in plan.chain if p.rp_kind == RP_DB_LOG]
            return {"ok": False, "simulated": False,
                    "message": (
                        f"引擎 {engine_key} 的日志段已持续捕获"
                        f"（本次恢复链含 {len(log_segments)} 个段），"
                        f"但自动回放暂不支持，请使用全量产物 "
                        f"{norm_path(full_path)} 配合数据库自带工具"
                        f"（Oracle RMAN / Kingbase sys_rman / 达梦 DMRMAN）"
                        f"手工前滚到 {plan.target_ts}")}
        else:
            return {"ok": False, "simulated": False,
                    "message": (f"引擎 {engine_key or '未知'} 暂不支持 PITR "
                                f"（本期仅覆盖 MySQL/MariaDB/PostgreSQL）")}

        raw = raw or {}
        log_segments = [p for p in plan.chain if p.rp_kind == RP_DB_LOG]
        suffix = (f"；日志段 {len(log_segments)} 个，停止位点 "
                  f"{plan.stop_binlog_file or plan.stop_lsn or '-'}")
        result = {
            "ok": bool(raw.get("ok")),
            "simulated": False,
            "message": f"{raw.get('message') or '恢复完成'}{suffix}",
            "detail": {k: v for k, v in raw.items() if k != "message"},
        }
        # GTID 模式 PITR 语义上提（配合 restore() 顶层透出）
        for k in ("gtid_mode", "gtid_preserved"):
            if k in raw:
                result[k] = raw[k]
        return result

    @staticmethod
    def _target_conn(task: dict, target: dict) -> Dict[str, Any]:
        """组装目标端连接信息：显式 target 优先，缺省回落任务自身（原地恢复）。"""
        return {
            "host": target.get("host") or task.get("host") or "127.0.0.1",
            "port": int(target.get("port") or task.get("port") or 0) or None,
            "user": target.get("user") or task.get("username") or "root",
            "password": target.get("password") or task.get("password") or "",
            "db": target.get("db") or target.get("target_db")
            or task.get("db_name") or "",
        }

    @staticmethod
    def _log_dir(plan: RestorePlan) -> str:
        """日志段所在目录（供 mysqlbinlog 定位归档 binlog）。"""
        for point in plan.chain:
            if point.rp_kind == RP_DB_LOG and point.object_key:
                return os.path.dirname(point.object_key)
        try:
            return LogRepository(plan.task_id, capture_kind=KIND_DB_LOG).sealed_dir()
        except Exception:
            return ""

    # ------------------------------------------------------------------
    # 审计
    # ------------------------------------------------------------------
    def _record(self, task: dict, plan: RestorePlan, target: dict,
                started_at: str, status: str, message: str,
                operator: str) -> int:
        """把本次恢复写入 ``restore_records``。失败只告警，不影响恢复结论。"""
        target_desc = (target.get("target_dir") or target.get("db")
                       or target.get("target_db") or task.get("db_name") or "")
        record_id = None
        if plan.base_point is not None and plan.base_point.record_id:
            record_id = int(plan.base_point.record_id)
        try:
            return int(models.create_restore({
                "task_id": int(task.get("id") or 0),
                "record_id": record_id,
                "target_host": (target.get("host") or task.get("host") or ""),
                "target_db": str(target_desc),
                "started_at": started_at,
                "finished_at": db.now_iso(),
                "status": status,
                "message": f"[PITR@{plan.target_ts}] {message}"[:900],
                "operator": operator or "system",
            }))
        except Exception as exc:  # pragma: no cover —— 审计失败不阻断主流程
            self.logger.warning("[rt.pitr] 写恢复记录失败: %s", exc)
            return 0


# ======================================================================
# 模块级便捷入口
# ======================================================================
def build_plan(task_id: int, target_ts: str = "",
               strict: bool = True) -> RestorePlan:
    """便捷入口：解析恢复计划。"""
    return PITRRestore().build_plan(int(task_id), target_ts, strict=strict)


def restore(task_id: int, target_ts: str = "", target: dict = None,
            operator: str = "", dry_run: bool = False,
            force: bool = False, confirm_same_db: bool = False) -> dict:
    """便捷入口：执行 PITR 恢复。"""
    return PITRRestore().restore(int(task_id), target_ts, target=target,
                                 operator=operator, dry_run=dry_run,
                                 force=force, confirm_same_db=confirm_same_db)


def list_points(task_id: int, start: str = None, end: str = None,
                kind: str = None, limit: int = 500) -> List[dict]:
    """便捷入口：列出恢复点。"""
    return PITRRestore().points(int(task_id), start=start, end=end,
                                kind=kind, limit=limit)
