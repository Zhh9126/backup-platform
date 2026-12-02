# -*- coding: utf-8 -*-
"""
调度与执行核心。

- run_task_now / run_restore_now：单次执行入口（供 API"立即备份/恢复"与调度触发共用）
- start_scheduler / reload_scheduler / stop_scheduler：基于 APScheduler 的后台调度

文件类型任务(db_type=file)的立即执行会放入后台线程，API 立即返回 202，
前端通过轮询 /api/tasks/<id> 获取最新状态。

并发模型（v2.3.7）
------------------
- run_task_now() 保持同步语义，兼容既有调用方（调度器、E2E、单任务 API）。
- submit_task_now() 是统一异步入口：所有库型均可提交到有界线程池，支持
  多个任务同时排队执行；实际并行度仍由 max_concurrent_backups 信号量控制。
- _RUNNING_TASKS 为进程内提交去重集合，防止同一任务被重复投递。
"""
import os
import time
import binascii
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional

import config
import core.db as db
import core.sync
from core import models, storage, notifier

_logger = db.get_logger("scheduler")
_scheduler = None


# ------------------------- Phase 1：并发 / 流量控制 / 避峰 -------------------------

class _ConcurrencyController:
    """全局并发控制器：限制同时执行的备份数量。

    上限优先级：环境变量 AIDBM_MAX_CONCURRENT_BACKUPS（运维覆盖）>
    system_config.max_concurrent_backups（界面可改）> 缺省 2。
    使用共享活动许可集合控制并发，配置热更新时保留正在执行的任务计数。
    上限下降时等待活动任务完成，上限上升时唤醒等待任务。
    """

    _CONFIG_TTL = 1.0  # 配置读取节流：高并发提交时避免每次 acquire 都查 SQLite

    def __init__(self):
        self._limit = None
        self._checked = 0.0
        self._permits = set()
        # 按「客户端主机」的第二道闸：同一台被备份主机同时只允许 N 个备份
        # （默认 1）。客户现场 ENOSPC 最典型的触发方式就是同一台小磁盘主机上
        # 两个整库备份并发，各自往暂存目录写一份完整产物。
        self._permit_host = {}
        self._host_active = {}
        self._host_limit = None
        self._host_checked = 0.0
        self._condition = threading.Condition()

    def limit(self) -> int:
        # config 在启动时统一解析环境变量（非法值已回落 0），此处只读一次
        env_limit = int(getattr(config, "MAX_CONCURRENT_BACKUPS", 0) or 0)
        if env_limit > 0:
            base = max(1, min(env_limit, 64))
        else:
            try:
                limit = int(db.get_system_config("max_concurrent_backups") or 2)
            except Exception:
                limit = 2
            base = max(1, min(limit, 64))
        # 源端 CPU 处于 50~70% 时临时把并行度压到 2（5 分钟后自动恢复），
        # 不改用户持久化的 max_concurrent_backups 配置。
        try:
            from core import source_guard
            return source_guard.current_parallel_cap(base)
        except Exception:
            return base

    def _ensure(self):
        now = time.monotonic()
        if self._limit is None or now - self._checked >= self._CONFIG_TTL:
            self._limit = self.limit()
            self._checked = now

    def host_limit(self) -> int:
        """同一客户端主机同时允许的备份数（0 = 不限）。

        优先级：环境变量 AIDBM_MAX_CONCURRENT_PER_HOST > system_config
        ``max_concurrent_per_host`` > 缺省 1。
        """
        try:
            env_limit = int(os.environ.get("AIDBM_MAX_CONCURRENT_PER_HOST") or 0)
        except Exception:
            env_limit = 0
        if env_limit > 0:
            return max(1, min(env_limit, 32))
        try:
            raw = db.get_system_config("max_concurrent_per_host")
        except Exception:
            raw = None
        # 注意不能写 `int(raw or 1)`：0 是合法值（= 关闭每主机限制），
        # 会被 `or` 吞成 1，导致想关的人关不掉。
        if raw is None or str(raw).strip() == "":
            val = 1
        else:
            try:
                val = int(raw)
            except Exception:
                val = 1
        return max(0, min(val, 32))

    def _ensure_host(self):
        now = time.monotonic()
        if self._host_limit is None or now - self._host_checked >= self._CONFIG_TTL:
            self._host_limit = self.host_limit()
            self._host_checked = now

    def acquire(self, host_key: str = ""):
        # 共用活动许可集合，热更新不会生成第二套并发预算。
        host_key = (host_key or "").strip()
        with self._condition:
            while True:
                self._ensure()
                self._ensure_host()
                if len(self._permits) >= self._limit:
                    self._condition.wait(timeout=self._CONFIG_TTL)
                    continue
                if (host_key and self._host_limit
                        and self._host_active.get(host_key, 0) >= self._host_limit):
                    self._condition.wait(timeout=self._CONFIG_TTL)
                    continue
                permit = object()
                self._permits.add(permit)
                if host_key:
                    self._permit_host[permit] = host_key
                    self._host_active[host_key] = self._host_active.get(host_key, 0) + 1
                return permit

    def release(self, sem=None):
        with self._condition:
            if sem in self._permits:
                self._permits.remove(sem)
                hk = self._permit_host.pop(sem, "")
                if hk:
                    left = self._host_active.get(hk, 0) - 1
                    if left > 0:
                        self._host_active[hk] = left
                    else:
                        self._host_active.pop(hk, None)
                self._condition.notify_all()

    def snapshot(self) -> dict:
        """可观测快照（管理接口/排障用）。"""
        with self._condition:
            return {"limit": self._limit, "active": len(self._permits),
                    "host_limit": self._host_limit,
                    "hosts": dict(self._host_active)}

    def invalidate(self):
        """配置变化后唤醒等待者，按新上限重新检查活动数量。"""
        with self._condition:
            self._checked = 0.0
            self._host_checked = 0.0
            self._condition.notify_all()


class _BandwidthGovernor:
    """全局带宽令牌桶：传输前按令牌节流。

    cap_mbps=0 表示不限速（缺省）。令牌按真实时间补充，传输前按字节消耗，
    不足时 sleep 模拟节流；并记录简单 metrics 供可观测。
    """

    def __init__(self):
        self._cap = None
        self._rate = 0.0
        self._lock = threading.Lock()
        self._bucket = 0.0
        self._last = 0.0
        self.metrics = {"throttled_bytes": 0, "sleep_sec": 0.0}

    def _ensure(self):
        try:
            cap = float(db.get_system_config("bandwidth_cap_mbps") or 0.0)
        except Exception:
            cap = 0.0
        if self._cap != cap:
            self._cap = cap
            self._rate = cap * 1024 * 1024 if cap > 0 else 0.0
            self._bucket = self._rate  # 允许突发 1 秒
            self._last = time.time()

    def throttle(self, bytes_count: int):
        self._ensure()
        if not self._rate or bytes_count <= 0:
            return
        with self._lock:
            now = time.time()
            delta = now - self._last
            self._last = now
            self._bucket = min(self._rate, self._bucket + delta * self._rate)
            if self._bucket >= bytes_count:
                self._bucket -= bytes_count
                return
            deficit = bytes_count - self._bucket
            self._bucket = 0.0
        sleep_sec = min(deficit / self._rate, 5.0)  # 上限 5s，避免极端长眠
        if sleep_sec > 0:
            time.sleep(sleep_sec)
            self.metrics["sleep_sec"] += sleep_sec
            self.metrics["throttled_bytes"] += bytes_count


def _parse_hhmm(s: str):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _in_peak_window(now=None) -> bool:
    """判断当前是否处于避峰窗口（system_config.peak_hours，形如 09:00-18:00）。"""
    raw = db.get_system_config("peak_hours") or ""
    if not raw or "-" not in raw:
        return False
    try:
        start_s, end_s = [p.strip() for p in raw.split("-")]
        start = _parse_hhmm(start_s)
        end = _parse_hhmm(end_s)
    except Exception:
        return False
    cur = (now or datetime.now()).hour * 60 + (now or datetime.now()).minute
    if start <= end:
        return start <= cur <= end
    return cur >= start or cur <= end  # 跨午夜窗口


def _peak_govern(task: dict, size_bytes: int) -> None:
    """避峰窗口：峰期内对非紧急（一般级）任务降速；核心/重要任务照常。"""
    if not _in_peak_window():
        return
    level = (task.get("protection_level") or "general")
    if level in ("core", "important"):
        return  # 紧急任务峰期照常
    _logger.info("[peak] 命中避峰窗口，一般任务 %s 降速传输", task.get("name"))
    _BANDWIDTH.throttle(size_bytes)


_CONCURRENCY = _ConcurrencyController()
_BANDWIDTH = _BandwidthGovernor()

# ---- 并行执行器（多任务同时发起） ----
_EXECUTOR_LOCK = threading.Lock()
_BACKUP_EXECUTOR: Optional[ThreadPoolExecutor] = None
_RUNNING_LOCK = threading.Lock()
_RUNNING_TASKS: set = set()          # 已提交但尚未结束的 task_id（进程内去重）
_RUNNING_IDS: dict = {}              # task_id -> 提交时间（可观测）
_WAIT_LOCAL = threading.local()      # 每线程的排队等待秒数（drift 归因，见 _execute_backup）


def _host_group_key(task: dict) -> str:
    """按「同一台被备份客户端」分组，用于 per-host 并发限制。

    - 纳管主机：用 ``ssh_host_id``（同一台机器上的多个库实例共享配额）；
    - 未纳管但有 SSH 凭据：用凭据里的 host；
    - 平台本机（host 为空/回环）：返回空串 —— 不参与限制，平台自身资源由
      全局并发与资源预算管控，本机多实例串行化会明显降低吞吐。
    """
    # AIDBM_MAX_CONCURRENT_PER_HOST=0 显式关闭「每主机串行」
    if str(os.environ.get("AIDBM_MAX_CONCURRENT_PER_HOST") or "").strip() == "0":
        return ""
    sid = str(task.get("ssh_host_id") or "").strip()
    extra = {}
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        extra = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            import json as _json
            obj = _json.loads(raw)
            extra = obj if isinstance(obj, dict) else {}
        except Exception:                            # noqa: BLE001
            extra = {}
    # ssh_host_id 存在 extra_options 里（任务表单下拉框写入），不是任务表字段
    sid = str(extra.get("ssh_host_id") or sid or "").strip()
    if sid:
        return "ssh:%s" % sid
    cred = extra.get("ssh_cred") if isinstance(extra, dict) else None
    if isinstance(cred, dict) and (cred.get("hostname") or cred.get("host")):
        return "cred:%s" % (cred.get("hostname") or cred.get("host"))
    h = str(task.get("host") or "").strip().lower()
    if not h or h in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        return ""
    return "host:%s" % h


def _task_lease_name(task_id: int) -> str:
    return "backup-task:%s" % int(task_id)


def _acquire_task_lease(task_id: int):
    """跨进程任务租约，防止多实例重复执行同一备份。"""
    from core import lease as lease_mod
    owner = lease_mod.owner_id()
    result = lease_mod.acquire(name=_task_lease_name(task_id), owner=owner, ttl=86400)
    return owner if result.get("acquired") else None


def _release_task_lease(task_id: int, owner: str) -> None:
    if owner:
        try:
            from core import lease as lease_mod
            lease_mod.release(name=_task_lease_name(task_id), owner=owner)
        except Exception:
            _logger.warning("任务租约释放失败 task=%s", task_id, exc_info=True)

_QUEUE_THREAD = None
_QUEUE_LOCK = threading.Lock()

def _queue_loop():
    from core import task_queue
    while True:
        row = task_queue.claim()
        if not row:
            task_queue.wait(2); continue
        task = models.get_task(int(row["task_id"]), include_secret=True)
        if not task:
            task_queue.complete(row["id"], False, "任务不存在"); continue
        try:
            _backup_executor().submit(_bg_execute_backup, task, row.get("backup_type"), row.get("operator"), True, None, int(row["id"]))
        except Exception as exc:
            task_queue.complete(row["id"], False, str(exc)); _logger.exception("队列任务提交失败")

def _ensure_queue_worker():
    global _QUEUE_THREAD
    with _QUEUE_LOCK:
        if _QUEUE_THREAD and _QUEUE_THREAD.is_alive(): return
        _QUEUE_THREAD=threading.Thread(target=_queue_loop, name="aidbm-task-queue", daemon=True)
        _QUEUE_THREAD.start()


def _backup_executor() -> ThreadPoolExecutor:
    """懒创建有界线程池：提交不阻塞，真实并行度由 _CONCURRENCY 信号量控制。"""
    global _BACKUP_EXECUTOR
    if _BACKUP_EXECUTOR is None:
        with _EXECUTOR_LOCK:
            if _BACKUP_EXECUTOR is None:
                workers = int(getattr(config, "BACKUP_WORKERS", 0) or 0)
                if workers <= 0:
                    workers = max(8, _CONCURRENCY.limit() * 2)
                _BACKUP_EXECUTOR = ThreadPoolExecutor(
                    max_workers=min(64, workers),
                    thread_name_prefix="aidbm-backup")
                _logger.info("[concurrency] 备份线程池已创建 workers=%s limit=%s",
                             min(64, workers), _CONCURRENCY.limit())
    return _BACKUP_EXECUTOR


def set_concurrency_limit(limit: int) -> dict:
    """持久化并发上限并让下一次 acquire 立即生效（无需重启服务）。"""
    n = max(1, min(int(limit), 64))
    db.set_system_config("max_concurrent_backups", n)
    _CONCURRENCY.invalidate()
    return concurrency_stats()


def is_task_submitted(task_id: int) -> bool:
    """该任务当前是否已投递到并行队列（供同步入口防重复触发）。"""
    try:
        key = int(task_id)
    except (TypeError, ValueError):
        return False
    with _RUNNING_LOCK:
        return key in _RUNNING_TASKS


def concurrency_stats() -> dict:
    """并发状态快照（供系统设置页/任务监控展示）。"""
    with _RUNNING_LOCK:
        running = sorted(_RUNNING_TASKS)
        pending = dict(_RUNNING_IDS)
    return {
        "max_concurrent_backups": _CONCURRENCY.limit(),
        "submitted": len(running),
        "running_task_ids": running,
        "submitted_at": {str(k): v for k, v in pending.items()},
        "executor_workers": (getattr(_BACKUP_EXECUTOR, "_max_workers", 0)
                             if _BACKUP_EXECUTOR is not None else 0),
    }


def _duration_sec(start_iso: str, end_iso: str) -> float:
    try:
        s = datetime.strptime(start_iso, "%Y-%m-%dT%H:%M:%S%z")
        e = datetime.strptime(end_iso, "%Y-%m-%dT%H:%M:%S%z")
        return round((e - s).total_seconds(), 2)
    except Exception:
        return 0.0


def _t0_monotonic() -> float:
    """备份起始单调时间戳（毫秒精度，用于亚秒级备份时长）。"""
    import time as _t
    return _t.monotonic()


def _elapsed_sec(t0: float) -> float:
    """自 t0 起已经过的秒数（毫秒精度），用于亚秒级备份时长补偿。"""
    import time as _t
    return round(_t.monotonic() - t0, 3)


# 校验和补算的文件大小上限（MB）：超过则跳过，避免大文件全量哈希拖慢备份流程
CHECKSUM_MAX_FILE_MB = 2048


def _compute_checksum(path: str, max_file_mb: int = CHECKSUM_MAX_FILE_MB) -> str:
    """安全计算备份产物的 sha256；任何异常都返回空串，绝不影响备份主流程。

    Args:
        path: 备份产物路径（文件；目录型产物直接跳过）。
        max_file_mb: 文件大小上限（MB），超限跳过以免拖慢调度。

    Returns:
        小写十六进制 sha256 摘要；无法计算时返回空字符串。
    """
    import os
    if not path:
        return ""
    try:
        if not os.path.isfile(path):
            # 目录型产物（如 mongodump 输出目录）无法直接哈希
            return ""
        size_mb = os.path.getsize(path) / (1024.0 * 1024.0)
        if max_file_mb > 0 and size_mb > max_file_mb:
            _logger.info("[checksum] 文件超过 %s MB，跳过 sha256 计算: %s",
                         max_file_mb, path)
            return ""
        return db.sha256_file(path)
    except Exception as e:
        _logger.warning("[checksum] 计算失败（不影响备份）: %s -> %s", path, e)
        return ""


def _previous_checksum(task_id: int, exclude_record_id: int = None) -> str:
    """取同任务上一条成功备份记录的 checksum，用于"源未变更"判定。

    Args:
        task_id: 备份任务 ID。
        exclude_record_id: 需要排除的记录 ID（通常是当前这次）。

    Returns:
        上一条记录的 checksum；不存在或异常时返回空字符串。
    """
    try:
        rows = db.query(
            "SELECT id, checksum FROM backup_records "
            "WHERE task_id=? AND status='success' AND checksum IS NOT NULL "
            "AND checksum!='' ORDER BY id DESC LIMIT 5",
            (task_id,))
    except Exception as e:
        _logger.debug("[checksum] 查询历史 checksum 失败: %s", e)
        return ""
    for row in rows or []:
        rid = row["id"] if not isinstance(row, dict) else row.get("id")
        if exclude_record_id is not None and rid == exclude_record_id:
            continue
        val = row["checksum"] if not isinstance(row, dict) else row.get("checksum")
        return (val or "").strip()
    return ""


def _auto_discover_for_task(task: dict, operator: str = None) -> None:
    """新建库自动纳管（对标 AXUS「备新建库」）：失败绝不阻断本次备份。"""
    task_id = task.get("id")
    try:
        _eo = task.get("extra_options") or {}
        if isinstance(_eo, str):
            import json as _json
            try:
                _eo = _json.loads(_eo)
            except Exception:
                _eo = {}
        if _eo.get("auto_discover_new_dbs"):
            from core import auto_discover
            dr = auto_discover.discover_for_task(task_id, operator=operator or "")
            if dr.get("discovered"):
                _logger.info("[auto_discover] 任务 %s: %s", task_id,
                             dr.get("message", ""))
    except Exception as _dexc:  # noqa: BLE001
        _logger.warning("[auto_discover] 任务 %s 发现失败(不阻断): %s",
                        task_id, _dexc)


def _record_admission_block(task: dict, budget: dict) -> dict:
    """准入拦截统一落痕迹（同步/异步两条通道共用）。

    资源保护（磁盘/内存不足）是**保护性拦截**，但用户必须能看到「本次没跑、
    为什么没跑」：留一条 failed 记录 + 任务状态置 failed。否则异步队列会显示
    done、error 为空、记录页空白，用户以为平台吞了请求（2026-11-27 实测）。
    """
    reason = budget.get("reason") or "资源不足，已阻断本次备份"
    rec = {"success": False, "status": "blocked", "message": reason,
           "error": reason, "code": "AIDBM-9000",
           "details": {"budget": budget}}
    try:
        bt = _normalize_backup_type(task.get("backup_type") or "full")
        _ts = db.now_iso()
        rec_id = models.create_record({
            "task_id": task["id"], "db_type": task.get("db_type"),
            "backup_type": bt.value,
            "backup_mode": models.effective_backup_mode(task),
            "started_at": _ts, "status": "running",
        })
        db.execute(
            "UPDATE backup_records SET finished_at=?, duration_sec=0, "
            "status='failed', size_bytes=0, is_simulated=0, message=? "
            "WHERE id=?", (_ts, "[准入拦截] " + reason, rec_id))
        models.set_task_status(task["id"], _ts, "failed")
        rec.update({"id": rec_id, "record_id": rec_id})
    except Exception as exc:  # noqa: BLE001
        _logger.warning("[resource_budget] 拦截记录落库失败: %s", exc)
    return rec


def submit_task_now(task_id: int, backup_type: str = None, operator: str = None) -> dict:
    """Persist an execution request and let any service instance claim it."""
    task=models.get_task(task_id, include_secret=True)
    if not task: return {"accepted":False,"task_id":task_id,"error":"任务不存在"}
    # 入队前准入：磁盘/内存不足时直接拒绝，不入队也不返回 accepted。
    # 否则前端看到「已提交执行队列」，后台却被拦（用户视角=点了没反应）。
    try:
        from core import resource_budget as _rb
        _budget = _rb.check(task)
        if not _budget.get("ok"):
            _logger.warning("[resource_budget] 任务 %s 入队前被阻断: %s",
                            task_id, _budget.get("reason"))
            _blocked = _record_admission_block(task, _budget)
            _blocked.update({"accepted": False, "task_id": int(task_id)})
            return _blocked
    except Exception as _bge:  # noqa: BLE001
        _logger.debug("[resource_budget] 入队前检查跳过: %s", _bge)
    from core import task_queue
    # 入队本身可能失败（DB 锁竞争 / 磁盘满 / 队列表损坏）。以前异常会直接冒到
    # 调用方（前端 500、API 返回 HTML 错误页），且任务去重标记可能残留成
    # 「僵尸 running」——这里兜住并如实返回 accepted=False（2026-11-29 测试抓到）。
    _bt = backup_type or task.get("backup_type") or "full"
    try:
        qid, duplicate = task_queue.enqueue(int(task_id), _bt, operator or "")
    except Exception as _qe:      # noqa: BLE001
        _logger.warning("[queue] 任务 %s 入队失败: %s", task_id, _qe)
        try:
            _RUNNING_TASKS.discard(int(task_id))
        except Exception:      # noqa: BLE001
            pass
        return {"accepted": False, "task_id": int(task_id),
                "error": "入队失败：%s" % (str(_qe)[:200] or type(_qe).__name__)}
    _ensure_queue_worker()
    if duplicate:
        return {"accepted":False,"duplicate":True,"task_id":int(task_id),"status":"running","queue_id":qid,"message":"任务已在持久化队列中"}
    return {"accepted":True,"task_id":int(task_id),"queue_id":qid,"status":"queued","async":True,"message":"已进入持久化多实例执行队列"}

def _should_use_parallel_queue(task: dict) -> bool:
    """文件级备份是否走异步并行队列。

    文件 / NAS / 容器 / K8s / LAN-Free 都可能非常耗时（大目录 SSH 传输、
    容器导出、磁带回写），塞进同步通道会让「立即备份」HTTP 请求一直挂到
    传输完成甚至超时。类型清单统一取 config.FILE_LEVEL_BACKUP_TYPES，
    新增负载类型自动生效（旧实现只认 db_type == "file"）。
    """
    allowed = getattr(config, "FILE_LEVEL_BACKUP_TYPES", ("file",))
    return (task.get("db_type") or "") in allowed


def run_task_now(task_id: int, backup_type: str = None,
                 operator: str = None) -> Optional[dict]:
    """立即执行一次备份（API 手动触发或调度触发）。返回生成的备份记录。

    文件级备份（file/NAS/容器/K8s/LAN-Free）走异步队列，API 立即返回
    {"accepted": True}；
    其他类型保持同步执行并返回完整 record（兼容既有 E2E/调度/API 契约）。
    需要并行发起多个任务请改用 submit_task_now() / 一键备份接口。
    """
    task = models.get_task(task_id, include_secret=True)
    if not task:
        _logger.warning("任务不存在: %s", task_id)
        return None

    # 插件策略（2026-11-14）：use_plugin=off 或 auto 无插件时，物理备份在**执行入口**
    # 就降级为逻辑备份（不再"策略说不行、引擎照跑物理"）；require 缺插件则跳过本次。
    try:
        from core import plugin_policy as _pp
        task = _pp.effective_task(task)
        if task.get("_plugin_downgraded"):
            _logger.warning("任务 %s 按插件策略降级为逻辑备份：%s",
                            task_id, task["_plugin_downgraded"])
    except Exception as exc:                                    # noqa: BLE001
        _logger.warning("任务 %s 插件策略未满足，本次不执行：%s", task_id, exc)
        return None

    # 文件级备份统一走并行队列（判断见 _should_use_parallel_queue）
    if _should_use_parallel_queue(task):
        return submit_task_now(task_id, backup_type=backup_type,
                                operator=operator)

    # 同步通道同样需要进程内互斥：手动连点「立即备份」、或手动与调度触发
    # 撞车时，两次执行会同时读写同一产物目录（同秒产物同名互相覆盖），
    # 此前只有异步队列去重，同步路径完全没有保护。
    tid = None
    try:
        tid = int(task["id"])
    except (KeyError, TypeError, ValueError):
        tid = None
    if tid is not None:
        with _RUNNING_LOCK:
            if tid in _RUNNING_TASKS:
                _logger.warning("[concurrency] 任务 %s 正在执行，拒绝重复触发", tid)
                return {"accepted": False, "duplicate": True, "task_id": tid,
                        "status": "running",
                        "message": "任务正在执行中，请等待本次完成后再试"}
            _RUNNING_TASKS.add(tid)
            _RUNNING_IDS[tid] = db.now_iso()
    try:
        _auto_discover_for_task(task, operator)
        return _execute_backup(task, backup_type, operator)
    finally:
        if tid is not None:
            with _RUNNING_LOCK:
                _RUNNING_TASKS.discard(tid)
                _RUNNING_IDS.pop(tid, None)


def _bg_execute_backup(task: dict, backup_type: str = None,
                       operator: str = None,
                       do_discover: bool = False,
                       lease_owner: str = None, queue_id: int = None) -> None:
    """并行队列 worker：捕获所有异常，并在 finally 释放去重标记。"""
    tid = task.get("id")
    blocked_msg = ""
    try:
        if do_discover:
            _auto_discover_for_task(task, operator)
        _res = _execute_backup(task, backup_type, operator)
        # 准入拦截（磁盘/内存不足）不是「执行成功」：队列必须如实标 failed，
        # 否则列表显示 done + error 空，用户无从得知本次根本没跑（2026-11-27）。
        if isinstance(_res, dict) and str(_res.get("status")) == "blocked":
            blocked_msg = _res.get("message") or "资源保护拦截，本次未执行"
    except Exception:
        _logger.exception("[concurrency] 后台任务 %s 执行异常", tid)
    finally:
        if tid is not None:
            try:
                key = int(tid)
            except (TypeError, ValueError):
                key = tid
            with _RUNNING_LOCK:
                _RUNNING_TASKS.discard(key)
                _RUNNING_IDS.pop(key, None)
            _release_task_lease(key, lease_owner)
            if queue_id:
                try:
                    from core import task_queue
                    task_queue.complete(queue_id, not blocked_msg, blocked_msg)
                except Exception: pass


def _normalize_backup_type(value):
    """backup_type 容错归一：非法值/模式值（logical/physical）回落 full。

    任务字段错配（backup_type 填成了 backup_mode 的 'logical'/'physical'）
    时 BackupType() 会抛 ValueError → POST /tasks/<id>/run 500；这里归一为
    可执行的 full，不再让枚举异常打断运行入口。
    """
    from core.engines.base import BackupType
    s = str(value or "full").strip().lower()
    if s in ("logical", "physical"):  # 模式值误填进类型字段
        return BackupType.FULL
    try:
        return BackupType(s)
    except ValueError:
        return BackupType.FULL


def _execute_backup(task: dict, backup_type: str = None,
                    operator: str = None) -> dict:
    from core.engines.base import BackupType, BackupResult
    bt = _normalize_backup_type(backup_type or task.get("backup_type") or "full")
    # 三层 CPU 保护的执行端：cron 调度、手动触发、异步队列统一经过这里。
    # 决策失败/模块缺失一律放行（fail-open），不因探测问题阻断正常备份。
    try:
        from core import source_guard
        guard = source_guard.guard_before_backup(task, operator=operator)
        if guard.get("blocked"):
            return guard["record"]
        if guard.get("throttle_kbps"):
            task = dict(task)
            task["bandwidth_limit"] = guard["throttle_kbps"]
            _logger.info("[source_guard] 任务 %s 降级执行: %s",
                         task.get("id"), guard["verdict"].get("message"))
    except Exception as _ge:  # noqa: BLE001
        _logger.debug("[source_guard] 决策跳过（不阻断备份）: %s", _ge)
    from core import resource_budget
    budget = resource_budget.check(task)
    if not budget.get("ok"):
        # 资源保护阻断是**保护性拦截**（磁盘不足/配额超限），不是平台故障：
        # 记 warning 而非 error——否则每次调度触发都会往 error.log 灌一条
        # ERROR，把真正的错误淹没（实测出现过 0GB 可用时连续刷屏）。
        _logger.warning("[resource_budget] 任务 %s 被阻断: %s",
                        task.get("id"), budget.get("reason"))
        # 拦截必须留下可追溯痕迹（见 _record_admission_block 说明）。
        return _record_admission_block(task, budget)

    # 全局并发控制：限制同时执行的备份数量（缺省保守，不破坏旧串行行为）。
    # release 必须作用于 acquire 时拿到的那个信号量，配置热变更重建不串味。
    # 排队等待时长单独计时：平台并发上限配小时批量/组合任务的成员会在这里
    # 排队，排队时间正是 drift（完成时间偏离计划）的主因，必须可观测。
    _wait_t0 = time.time()
    sem = _CONCURRENCY.acquire(_host_group_key(task))
    # 排队时长存线程局部（不改变 _execute_backup_core 的签名，避免破坏
    # 既有替身/调用方的契约），供记录消息与操作日志归因 drift。
    _WAIT_LOCAL.queue_wait = round(time.time() - _wait_t0, 3)
    try:
        return _execute_backup_core(task, bt, operator)
    finally:
        _WAIT_LOCAL.queue_wait = 0.0
        _CONCURRENCY.release(sem)


def _execute_backup_core(task: dict, bt, operator: str = None) -> dict:
    from core.engines.base import BackupResult, BackupStatus
    # 排队等待时长（_execute_backup 在 acquire 后写入线程局部）
    queue_wait_sec = float(getattr(_WAIT_LOCAL, "queue_wait", 0.0) or 0.0)
    # 解析保护策略：取该任务的并行度/备份策略（供调度与并发控制参考）
    parallel = 1
    try:
        from core.policy import policy_service
        pol = policy_service.resolve(task)
        parallel = int((pol.get("backup_strategy") or {}).get("parallel", 1) or 1)
        _logger.info("任务 %s 生效保护策略(level=%s, parallel=%s)",
                     task.get("id"), pol.get("level"), parallel)
    except Exception as e:
        _logger.debug("保护策略解析失败（不影响备份）: %s", e)
    # 并行口径（可观测）：平台并发上限 + 本次单任务引擎并行度。
    # 平台并发被压小时，成员任务的 drift 主要来自排队——把等待时长与
    # 实际并行模式写进记录，报告可据此归因而非猜测。
    try:
        from core import parallel_plan as _pp
        _plan = _pp.resolve(task)
        _plan_label = _plan.get("label") or ""
        _plim = int(_plan.get("platform_limit") or 0)
    except Exception as e:  # noqa: BLE001
        _plan_label, _plim = "", 0
        _logger.debug("并行口径解析失败（不影响备份）: %s", e)
    started = db.now_iso()
    t0 = _t0_monotonic()
    # 启动时立即把任务状态置为 running，让 UI 不再停留在上一次的"失败"
    models.set_task_status(task["id"], started, "running")
    rec_id = models.create_record({
        "task_id": task["id"], "db_type": task["db_type"],
        "backup_type": bt.value,
        # 备份方式落库（物理/逻辑/自定义/热备/文件…）：记录页按它展示，
        # 避免用户只能看到库类型、分不清这条是物理备份还是逻辑备份。
        "backup_mode": models.effective_backup_mode(task),
        "started_at": started, "status": "running",
    })
    # 注册协作式取消键（用户「停止」运行中任务）：绑定到当前执行上下文，
    # 传输类长循环在块边界检查（FIX-2026-001 反馈：运行中不可见不可停）
    from core import cancel as _cancel_mod
    _cancel_key = f"t{task['id']}:r{rec_id}"
    _cancel_mod.register(_cancel_key)
    _cancel_token = _cancel_mod.attach(_cancel_key)
    _logger.info("开始备份 task=%s(%s) type=%s", task["id"], task["name"], bt.value)

    # ---- 操作日志：本次备份的完整现场（上下文/阶段耗时/命令/退出码/输出） ----
    from core import oplog as _oplog
    op = _oplog.OperationLog(kind="backup", task=task, record_id=rec_id,
                             operator=operator or "")
    _op_token = _oplog.attach(op)
    # 日志文件路径立即落记录：运行中任务的「实时日志」查看依赖它
    try:
        db.execute("UPDATE backup_records SET log_path=? WHERE id=?",
                   (str(op.path), rec_id))
    except Exception:
        pass
    op.context({
        "任务ID": task["id"],
        "任务名": task.get("name"),
        "数据库类型": task.get("db_type"),
        "备份类型": bt.value,
        "目标实例": "%s:%s" % (task.get("host") or "-", task.get("port") or "-"),
        "目标库": task.get("db_name") or "(全部实例)",
        "备份模式": task.get("backup_mode") or "default",
        "触发方式": "手动触发" if operator else "调度执行",
        "操作人": operator or "-",
        "产物根目录": config.BACKUP_ROOT,
        "并行模式": _plan_label or "-",
        "排队等待": ("%.1fs" % queue_wait_sec) if queue_wait_sec else "0s",
    }, title="备份任务上下文")

    result = BackupResult(success=False, message="未执行")
    try:
        from core.engines import get_engine
        engine = get_engine(task["db_type"], task, config.BACKUP_ROOT, _logger)
        op.info("备份引擎: %s", engine.__class__.__name__)
        # 备份前置检查：物理备份必须有真实客户端；逻辑备份允许仿真兜底
        with op.step("备份前置检查"):
            pre_ok, pre_detail = engine.preflight()
            op.info("前置检查结论: ok=%s | %s", pre_ok, pre_detail)
        if not pre_ok:
            result = BackupResult(success=False, status=BackupStatus.FAILED, message=pre_detail)
            _logger.warning("备份前置检查失败 task=%s: %s", task["id"], pre_detail)
            op.error("前置检查未通过，备份终止：%s", pre_detail)
        else:
            if pre_detail and pre_detail != "ok":
                _logger.info("备份前置提示 task=%s: %s", task["id"], pre_detail)
            # 任务级自定义环境变量：注入本机执行与所有远程 SSH 命令
            from core import remote_dump as _rd
            _env_token = _rd.set_task_env_export(
                _rd.task_env_export(task),
                remote_nice=_rd.remote_nice_from_task(task))
            # 客户端资源上限（CPU/内存/IO/并发）：全局默认 + 任务 extra 覆盖，
            # 由 remote_dump 的命令前缀统一施加（2026-11-28）。
            from core import client_guard as _cg
            _cg_token = _cg.set_context(_cg.get_config(task))
            try:
                with op.step("执行备份"):
                    result = engine.run_backup(bt)
                op.info("引擎返回: success=%s, status=%s, 大小=%s, 产物=%s",
                        getattr(result, "success", None),
                        getattr(result, "status", "-"),
                        db.human_size(int(getattr(result, "size_bytes", 0) or 0)),
                        getattr(result, "backup_path", "-"))
                for _extra in ("detail_log", "message"):
                    _v = getattr(result, _extra, "")
                    if _v:
                        op.info("引擎 %s:\n%s", _extra, _v)
            finally:
                _rd.reset_task_env_export(_env_token)
                _cg.reset_context(_cg_token)
    except Exception as e:
        from core import cancel as _cancel
        if isinstance(e, _cancel.CancelledError):
            # 用户手动停止：记录标记 cancelled（传输断点保留，重跑可续传）
            result = BackupResult(success=False, status=BackupStatus.CANCELLED,
                                  message="任务已被用户手动停止"
                                          "（传输断点已保留，重新发起将从断点续传）")
            _logger.info("备份被用户停止 task=%s record=%s", task["id"], rec_id)
            op.error("[用户停止] %s", result.message)
        else:
            result = BackupResult(success=False, status=BackupStatus.FAILED,
                                  message=f"执行异常: {e}")
            _logger.exception("备份异常 task=%s", task["id"])
            op.exception(e, note="[备份流程异常]")

    finished = db.now_iso()
    status = result.status if hasattr(result, "status") else (
        "success" if result.success else "failed")
    # 引擎层会把 CancelledError 包成普通失败（BackupResult）——按停止标记
    # 还原为 cancelled，避免「用户手动停止」显示成失败
    if str(getattr(status, "value", status)) == "failed" and \
            "手动停止" in (getattr(result, "message", "") or ""):
        from core.engines.base import BackupStatus as _BS
        status = _BS.CANCELLED
    size = int(getattr(result, "size_bytes", 0) or 0)
    path = getattr(result, "backup_path", None)
    checksum = getattr(result, "checksum", "")
    is_sim = 1 if getattr(result, "simulated", False) else 0
    msg = getattr(result, "message", "")
    # 并行归因后缀：排队等待（drift 主因）+ 本次并行模式（引擎已标注则不重复）
    try:
        _tags = []
        if queue_wait_sec and queue_wait_sec >= 0.5:
            _tags.append("排队等待 %.1fs（平台并发上限 %s 路）"
                         % (queue_wait_sec, _plim or "?"))
        if _plan_label and "引擎并行" in _plan_label and "引擎并行" not in msg:
            # 引擎消息里已标注 = 该通道确实按此并行执行；否则这是预算口径
            # （单流工具无并行能力），加前缀避免误读为"已经并行跑了 N 路"。
            _tags.append("并行预算：" + _plan_label)
        if _tags:
            msg = (msg + " " if msg else "") + "[" + " · ".join(_tags) + "]"
    except Exception:  # noqa: BLE001 —— 归因文案失败不得影响备份结论
        pass

    # 压缩率统计：原始数据量 / 压缩后大小
    original = int(getattr(result, "original_size_bytes", 0) or 0)
    algo = getattr(result, "compress_algo", "") or ""
    ratio = float(getattr(result, "compress_ratio", 0.0) or 0.0)
    if original and size and ratio <= 0:
        ratio = round(size / original, 6)
    if original and size and not algo:
        algo = "gzip"

    # 校验和兜底：部分引擎（mongodb / 物理备份 / 目录型产物）不落 checksum，
    # 而 AI 告警的 L1 完整性校验依赖它作为基准，此处统一补算一次 sha256。
    if not checksum and not is_sim and path:
        checksum = _compute_checksum(path)
        if checksum:
            try:
                result.checksum = checksum
            except (AttributeError, TypeError):
                pass  # 只读结果对象，不影响落库

    db.execute(
        "UPDATE backup_records SET finished_at=?, duration_sec=?, status=?, "
        "size_bytes=?, backup_path=?, checksum=?, is_simulated=?, message=?, "
        "original_size_bytes=?, compress_algo=?, compress_ratio=? WHERE id=?",
        (finished, _elapsed_sec(t0), status, size, path,
         checksum, is_sim, msg, original, algo, ratio, rec_id))

    # 流式直采登记（2026-11-27）：产物在传输过程中已块级写入去重池 →
    # 写进 remote_copies（source=stream_direct）。作用有三：
    #   1) 三级复制跳过该池，不再"备份完再整份搬运一遍"；
    #   2) 本地产物被清理/磁盘损坏时，恢复入口自动从池回取（既有机制）；
    #   3) 页面可显示"副本在哪"。
    try:
        _pc = getattr(result, "pool_copy", None)
        if result.success and not is_sim and _pc and _pc.get("object_key"):
            from core import tier_replication as _tier
            _tier._flush_remote_copies(rec_id, [dict(
                _pc, source="stream_direct",
                created_at=db.now_iso())])
    except Exception as e:  # noqa: BLE001
        _logger.warning("[stream-pool] 记录 %s 直采副本登记失败: %s", rec_id, e)

    # CDC 基线捕获（MySQL binlog / PG WAL）
    if result.success and not is_sim:
        try:
            from core import restore_extras
            pwd = db.decrypt_secret(task.get("password") or "")
            if task["db_type"] == "mysql":
                cdc = restore_extras.capture_mysql_cdc(task, pwd)
                if cdc:
                    models.update_record_cdc(rec_id, binlog_file=cdc.get("file"),
                                              binlog_pos=cdc.get("pos"))
            elif task["db_type"] == "postgresql":
                cdc = restore_extras.capture_pg_cdc(task, pwd)
                if cdc:
                    models.update_record_cdc(rec_id, wal_lsn=cdc.get("lsn"))
        except Exception as e:
            _logger.warning("[cdc] capture failed: %s", e)

    # 自动校验（verify）：成功备份后做文件级完整性/可用性探测
    if result.success and not is_sim and path:
        try:
            verify_ok, verify_msg = _verify_backup(task, path, checksum=checksum,
                                                   record_id=rec_id)
            models.mark_record_verified(rec_id, verify_ok, verify_msg)
        except Exception as e:
            models.mark_record_verified(rec_id, False, f"verify exception: {e}")

    # 防勒索闭环 ①：备份成功即做启发式安全检测并落库。
    # suspect 自动隔离 + 取证锁定 + 告警；检测失败绝不把备份判成失败。
    if result.success and not is_sim and path:
        try:
            from core import ransomware_guard
            ransomware_guard.after_backup(rec_id, task,
                                          operator=operator or "")
        except Exception as e:  # noqa: BLE001
            _logger.warning("[ransomware_guard] 自动安全检测异常 record=%s: %s",
                            rec_id, e)

    # 自动保留锁定（G13 不可变备份）：任务 extra_options.retention_lock_days
    # > 0 时备份成功即上锁（备份即上锁的防勒索默认姿势）
    if result.success and not is_sim and path:
        try:
            from core.immutability import maybe_autolock
            maybe_autolock(task, rec_id)
        except Exception as e:
            _logger.warning("[immutability] 自动锁定失败 record=%s: %s",
                            rec_id, e)

    # 分块存储转存（可选）：任务开启 extra_options.chunk_store_enabled 时，
    # 备份成功后在后台把产物块化入库，供"产物被清理后回填"使用。
    # 绝不阻塞/影响备份结果——失败只写 WARNING。
    if result.success and not is_sim and path:
        _maybe_chunk_store(task, rec_id, path,
                           int(getattr(result, "size_bytes", 0) or 0))

    models.set_task_status(task["id"], finished, status)

    if result.success and path:
        # 流量控制 + 避峰：传输前按令牌节流（bandwidth_cap_mbps=0 表示不限速）
        _peak_govern(task, int(getattr(result, "size_bytes", 0) or 0))
        _BANDWIDTH.throttle(int(getattr(result, "size_bytes", 0) or 0))
        sm = storage.StorageManager(task, _logger)
        sm.upload_to_remote(path)
        sm.apply_retention()

    # 三级存储复制：备份成功后自动级联到 L2(MinIO) / L3(S3)
    if result.success and path:
        try:
            from core import tier_replication
            # 异步执行，不阻塞通知和返回；已流式直采的池不再整文件复制
            _pc = getattr(result, "pool_copy", None) or {}
            tier_replication.replicate_async(
                path, task, rec_id, _logger,
                skip_target_ids=[_pc.get("target_id")] if _pc.get("target_id") else None)
        except Exception as e:
            _logger.warning("[tier] 三级复制启动失败（不影响备份结果）: %s", e)
        # 池复制两地三中心（P1-3）：按「站点链」编排，与层级复制并行互不影响
        try:
            from core import pool_replication
            pool_replication.replicate_record_async(rec_id, path)
        except Exception as e:
            _logger.warning("[pool] 池复制启动失败（不影响备份结果）: %s", e)

    # 备份完 PURGE 已覆盖 binlog（P0-4，对标"备份完删除已备份日志"）：
    # extra.purge_binlog_after_backup=true 且 purge_binlog_keep_files=N 时，
    # 清理保留窗口之外的 binlog。失败不影响备份结果。
    if result.success and (task.get("db_type") or "").lower() in ("mysql", "mariadb"):
        try:
            import json as _json
            _eo = task.get("extra_options") or {}
            if isinstance(_eo, str):
                _eo = _json.loads(_eo)
            if isinstance(_eo, dict) and _eo.get("purge_binlog_after_backup"):
                keep = int(_eo.get("purge_binlog_keep_files") or 0)
                if keep > 0:
                    from core.engines.mysql import MySQLEngine
                    _pmsg = MySQLEngine.purge_binlogs_after_backup(task, keep)
                    _logger.info("[binlog-purge] task=%s %s", task.get("id"), _pmsg)
        except Exception as e:
            _logger.warning("[binlog-purge] task=%s 失败（不影响备份结果）: %s",
                            task.get("id"), e)

    title = (f"[{'已停止' if status == 'cancelled' else ('成功' if result.success else '失败')}]"
             f" 备份任务 {task['name']}")
    text = (f"数据库类型: {task['db_type']}\n目标: {task.get('host')}:"
            f"{task.get('port')}/{task.get('db_name')}\n类型: {bt.value}\n"
            f"状态: {status}\n耗时: {_elapsed_sec(t0)}s\n"
            f"大小: {db.human_size(size)}\n备注: {msg}")
    # 渲染 HTML 邮件（卡片样式）
    try:
        from core.email_template import render_backup_result
        html = render_backup_result({
            "name": task.get("name"),
            "db_type": task.get("db_type"),
            "host": task.get("host"),
            "port": task.get("port"),
            "db_name": task.get("db_name"),
            "backup_type": bt.value,
        }, {
            "status": status,
            "size_bytes": size,
            "duration_sec": _duration_sec(started, finished),
            "message": msg,
            "backup_path": path,
        }, trigger_label=("手动触发" if operator else "调度执行"))
    except Exception as e:
        _logger.warning("render_backup_result 失败，回退为纯文本: %s", e)
        html = None
    notifier.Notifier(task, _logger).notify_async(
        "success" if result.success else "failure", title, text=text, html=html)
    # 站内通知中心（2026-11-29）：备份成功/失败都进铃铛，可按已读/未读管理
    try:
        from core import notifications as _notif
        _notif.notify_backup(task, rec_id, bool(result.success),
                             msg or status, size)
    except Exception as _ne:      # noqa: BLE001 - 通知失败不影响备份结论
        _logger.warning("[notify] 站内通知写入失败: %s", str(_ne)[:160])
    db.add_log("INFO" if result.success else "ERROR", "scheduler",
               f"task={task['id']} {task['name']} -> {status} ({db.human_size(size)})",
               task_id=task["id"], record_id=rec_id,
               detail=(msg or "")[:4000], log_path=str(op.path))

    # 收尾：写入失败结论并保留详细日志文件路径（排查入口）
    try:
        _final = "success" if result.success else "failed"
        op.close(status=_final, message=msg or status)
        if not result.success:
            _logger.error("备份失败 task=%s 详细日志: %s", task["id"], op.path)
    finally:
        _oplog.detach(_op_token)

    # M2 对象目录：备份成功后异步扫描产物内对象清单（表级恢复的基础）
    if result.success:
        try:
            from core import object_catalog
            object_catalog.scan_async(rec_id, path, task.get("db_type"), _logger)
        except Exception as e:
            _logger.warning("[catalog] 对象清单扫描启动失败: %s", e)

    # M5 Webhooks 事件中心：备份结果事件推送（异步，失败不影响备份结果）
    try:
        from core import webhooks
        webhooks.emit_async("backup." + ("success" if result.success else "failure"), {
            "task_id": task["id"], "task_name": task.get("name"),
            "db_type": task.get("db_type"), "record_id": rec_id,
            "status": status, "size_bytes": size, "backup_path": path,
        })
    except Exception as e:
        _logger.warning("[webhooks] 事件推送失败: %s", e)
    # 取消键收尾（停止后重跑会注册新键）
    try:
        _cancel_mod.finish(_cancel_key)
        _cancel_mod.detach(_cancel_token)
    except Exception:
        pass
    return models.get_record(rec_id)


# 对象存储恢复的可选参数白名单（由「数据恢复 → 对象存储恢复」表单提交）。
# 走白名单而不是整体 **kwargs 展开，避免把对象存储专有参数误传给其它引擎。
# 恢复参数白名单：对象存储（桶/前缀）+ 容器化负载（容器名/命名空间）
_OBJ_RESTORE_KEYS = ("target_bucket", "target_prefix", "overwrite",
                     "apply_deleted", "restore_keys", "create_bucket", "target_task_id",
                     "restore_to_nas", "target_nas_path",
                     # Docker 容器恢复：目标容器名 / 是否覆盖同名容器
                     "target_container", "container_name",
                     # Kubernetes 恢复：目标命名空间 / 是否回灌 PVC 数据
                     "target_namespace", "pvc_data",
                     # 对象存储「恢复到非对象存储环境」：Linux/Unix 文件系统 / HDFS
                     "restore_to_fs", "restore_to_hdfs",
                     # 文件/NAS 按路径选择恢复（保留原多级目录层级）
                     "only_paths")


class RestorePrecheckBlocked(ValueError):
    """恢复前自动预检拦截（P0-3：预检通过才允许恢复，所有库型统一）。

    携带完整预检报告（backup_precheck.precheck_restore 的返回结构），
    API 层转 400 并透出给前端弹窗展示。"""

    def __init__(self, message: str, report: dict):
        super().__init__(message)
        self.report = report or {}


def _restore_precheck_enabled() -> bool:
    """恢复前自动校验开关：system_config restore_auto_precheck，默认开。

    用户口径：预检没问题再恢复；提供关闭出口（设置页「恢复前自动校验」）
    以免预检通道自身故障时阻断紧急恢复。"""
    try:
        return str(db.get_system_config("restore_auto_precheck") or "1") \
            .strip().lower() not in ("0", "false", "off", "no")
    except Exception:
        return True


def _maybe_chunk_store(task: dict, rec_id: int, path: str, size: int,
                       sync: bool = False):
    """备份成功后把产物转存进块存储（任务级开关，默认关闭）。

    开关：``extra_options.chunk_store_enabled``（1/true）；
    模式：``chunk_store_mode`` = container（默认，64MB 封箱）| blob；
    阈值：``chunk_store_max_mb``（默认 512，超过跳过——纯 Python 吞吐有限）。

    转存成功后回写 ``backup_records.chunk_manifest_id``，产物被保留策略清理后
    恢复入口可自动回填。整个过程后台执行，失败只写 WARNING。
    """
    try:
        eo = task.get("extra_options") or {}
        if isinstance(eo, str):
            import json as _json
            eo = _json.loads(eo) if eo.strip() else {}
        if not eo.get("chunk_store_enabled"):
            return None
        try:
            _raw_max = eo.get("chunk_store_max_mb")
            # 0 表示「不限制」（配置项存在但为 0 不能被 `or 512` 吞掉）
            limit_mb = 512 if _raw_max in (None, "") else int(_raw_max)
        except (TypeError, ValueError):
            limit_mb = 512
        if limit_mb and size and size > limit_mb * 1024 * 1024:
            _logger.info("[chunk_store] 产物 %.1fMB 超过阈值 %dMB，跳过转存 record=%s",
                         size / 1048576.0, limit_mb, rec_id)
            return None
        mode = str(eo.get("chunk_store_mode") or "container").lower()

        def _run():
            try:
                if mode == "blob":
                    from core import chunk_store as cs
                    rep = cs.store_file(path)
                else:
                    from core import container_store as cst
                    rep = cst.store_file(path)
                db.execute("UPDATE backup_records SET chunk_manifest_id=? WHERE id=?",
                           (rep["manifest_id"], rec_id))
                _logger.info(
                    "[chunk_store] 记录 %s 已转存（%s）：%s 块，%.1fMB → %.1fMB",
                    rec_id, mode, rep["chunks"],
                    rep["raw_bytes"] / 1048576.0, rep["comp_bytes"] / 1048576.0)
            except Exception as exc:  # noqa: BLE001
                _logger.warning("[chunk_store] 转存失败 record=%s: %s", rec_id, exc)

        if sync:
            _run()
            return None
        th = threading.Thread(target=_run, name="chunk-store-%s" % rec_id, daemon=True)
        th.start()
        return th
    except Exception as exc:  # noqa: BLE001
        _logger.warning("[chunk_store] 转存调度异常 record=%s: %s", rec_id, exc)
        return None


def _materialize_from_chunk_store(rec: dict) -> dict:
    """产物缺失但存在分块存储清单时，回填还原到本地缓存。

    对标 PB 级方案「块级可重组」：原产物被保留策略清理后，只要块存储里还有
    清单与块，恢复/校验链路就能无损继续（引擎侧完全无感——它只看到一个
    存在的文件路径）。失败时如实写日志并返回原记录，由后续逻辑报"产物不存在"。
    """
    try:
        mid = (rec or {}).get("chunk_manifest_id")
        if not mid:
            return rec
        p = rec.get("backup_path") or ""
        if p and os.path.isfile(p):
            return rec
        from core import chunk_store
        cache_dir = os.path.join(getattr(config, "BACKUP_ROOT", "") or "",
                                 "chunk_store", "restored")
        out = os.path.join(cache_dir, "%s_%s" % (rec.get("id"),
                                                 os.path.basename(p or "artifact")))
        # 两种存储模式必须分别还原：blob 模式一块一个文件；container 模式块在
        # 64MB 容器里（manifest 的 chunk 带 container 字段）。此前恒走 blob
        # 分支，导致"容器模式转存的产物回填必然缺块"（2026-11-20 真机实测暴露）。
        man = chunk_store.load_manifest(mid)
        _chunks = man.get("chunks") or []
        _is_container = (str(man.get("storage_mode") or "").startswith("container")
                         or any(c.get("container") for c in _chunks))
        if _is_container:
            from core import container_store
            res = container_store.restore_file(mid, out)
        else:
            res = chunk_store.restore_file(mid, out)
        if not res.get("ok"):
            _logger.warning("[chunk_store] 记录 %s 由块存储回填失败（缺块/损坏）: %s",
                            rec.get("id"), res)
            return rec
        _logger.info("[chunk_store] 记录 %s 已由块存储回填: %s", rec.get("id"), out)
        rec = dict(rec)
        rec["backup_path"] = out
        rec["chunk_restored"] = True
        return rec
    except Exception as exc:  # noqa: BLE001 - 回填失败不阻断后续如实报错
        _logger.warning("[chunk_store] 回填异常 record=%s: %s", (rec or {}).get("id"), exc)
        return rec


def _materialize_from_remote_storage(rec: dict) -> dict:
    """本地产物缺失时，从远端存储副本（remote_copies）回取到本地缓存。

    存储管理的价值闭环：产物上传到 MinIO/S3/SFTP/dedup 等目标后，本地若被
    保留策略清理或磁盘损坏，恢复入口应能自动把对象取回并校验 sha256，再
    交给引擎恢复——否则「备份到对象存储」只是留了个副本，灾难时用不上。
    失败时如实返回原记录（不抛异常），由后续逻辑报「产物不存在」。
    """
    try:
        p = (rec or {}).get("backup_path") or ""
        if p and os.path.exists(p):
            return rec
        raw = (rec or {}).get("remote_copies")
        if not raw:
            return rec
        import json as _json
        copies = _json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(copies, list) or not copies:
            return rec
        from core.storage_backends import get_backend
        cache_dir = os.path.join(getattr(config, "BACKUP_ROOT", "") or "", "fetched")
        os.makedirs(cache_dir, exist_ok=True)
        name = os.path.basename(p or "") or ("artifact_%s" % rec.get("id"))
        dest = os.path.join(cache_dir, "%s_%s" % (rec.get("id"), name))
        last_err = ""
        for c in copies:
            tid = c.get("target_id")
            trow = db.query_one("SELECT * FROM storage_targets WHERE id=?", (tid,))
            if not trow:
                last_err = "存储目标 %s 已删除" % tid
                continue
            target = dict(trow)
            if target.get("secret_key"):
                target["secret_key"] = db.decrypt_secret(target["secret_key"])
            try:
                backend = get_backend(target["type"], target, _logger)
                got = backend.get_file(c.get("object_key"), dest_path=dest)
                if not got or not os.path.isfile(dest):
                    last_err = "%s 取回失败（对象不存在或下载中断）" % target.get("name")
                    continue
                want = (rec.get("checksum") or "").strip()
                if want:
                    got_sum = db.sha256_file(dest)
                    if got_sum != want:
                        last_err = ("%s 取回的产物校验不一致（期望 %s…，实得 %s…）"
                                    % (target.get("name"), want[:12],
                                       (got_sum or "")[:12]))
                        continue
                _logger.info("[remote-fetch] 记录 %s 已从 %s 回取: %s",
                             rec.get("id"), target.get("name"), dest)
                rec = dict(rec)
                rec["backup_path"] = dest
                rec["remote_restored"] = True
                rec["remote_source"] = "%s(%s)" % (target.get("name"), target.get("type"))
                return rec
            except Exception as exc:  # noqa: BLE001 - 换下一个副本继续尝试
                last_err = "%s: %s" % (target.get("name"), exc)
                continue
        _logger.warning("[remote-fetch] 记录 %s 无法从远端取回（%s）",
                        rec.get("id"), last_err or "无可用副本")
        return rec
    except Exception as exc:  # noqa: BLE001
        _logger.warning("[remote-fetch] 回取异常（不阻断后续如实报错）: %s", exc)
        return rec


def run_restore_now(record_id: int, target_host: str = None,
                    target_host_id: int = None, target_db: str = None,
                    target_port: int = None,
                    operator: str = None,
                    target_host_user: str = None,
                    target_host_password: str = None,
                    target_time: str = None,
                    pitr_restore_dir: str = None,
                    tables: list = None,
                    table_renames: dict = None,
                    skip_existing_tables: bool = False,
                    target_schema: str = None,
                    restore_options: dict = None,
                    force_unsafe_restore: bool = False,
                    drill_mode: bool = False,
                    confirm_same_db: bool = False) -> Optional[dict]:
    """立即执行一次恢复。

    ``restore_options`` 是**对象存储恢复**的专有参数（目标桶 / 前缀 / 覆盖
    策略 / 是否应用删除 / 颗粒级 key 清单）。对象存储没有"主机 + 目录"概念，
    恢复目标就是另一个桶（或同桶的前缀），因此不能复用数据库/文件恢复的
    target_host/target_db 字段，需单独透传给 ObjectStorageEngine.restore。
    """
    rec = models.get_record(record_id)
    if not rec:
        return None
    # 分块压缩存储回填：产物已被清理但块清单仍在 → 先还原到缓存再走正常恢复
    rec = _materialize_from_chunk_store(rec)
    # 远端副本回取：本地产物被清理/磁盘损坏时，从对象存储/NAS/去重仓库取回
    # （与上面块存储回填同一语义，引擎侧只看到一个存在的文件路径）。
    rec = _materialize_from_remote_storage(rec)
    # 防勒索闭环 ②：恢复统一安全门（覆盖 API / 调度 / 演练 / CLI 全部入口）。
    # 可疑/漂移/隔离产物默认拒绝；RansomwareBlocked 是 ValueError 子类，
    # 既有调用方的业务异常捕获仍生效，但会带结构化原因。
    from core import ransomware_guard
    verdict = ransomware_guard.assert_restorable(
        rec, force=bool(force_unsafe_restore), operator=operator or "")
    task = models.get_task(rec["task_id"], include_secret=True)
    from core.engines.base import BackupResult, BackupStatus
    started = db.now_iso()
    # 解析目标主机：优先 target_host_id（纳管主机），其次直接输入
    target_host_info = None
    target_host_label = target_host or ""
    detail_log_lines = [f"[开始] 恢复任务: task={task['id']} {task['name']}",
                        f"[开始] 备份记录 ID: {record_id}, 路径: {rec.get('backup_path')}",
                        f"[开始] 目标库: {target_db or '-'}",
                        f"[开始] 操作人: {operator or '-'}",
                        f"[开始] 启动时间: {started}"]
    if verdict.get("forced"):
        detail_log_lines.append(
            "[安全门] 人工强制恢复高风险产物：" +
            "；".join(verdict.get("reasons") or []))
    elif verdict.get("level"):
        detail_log_lines.append(f"[安全门] 已核验：{verdict['level']}")
    if target_host_id:
        from core import ssh_hosts as ssh_mod
        target_host_info = ssh_mod.get_host(target_host_id, include_secret=True)
        if not target_host_info:
            return None
        # P0-2 资源受保护标记：受保护主机禁止作为恢复/演练目标（覆盖全部恢复入口）
        if target_host_info.get("protected"):
            raise ValueError(
                f"目标主机「{target_host_info.get('name')}」"
                f"({target_host_info.get('host_key')}) 已被标记为受保护资源，"
                f"禁止作为恢复目标；如确需恢复，请先在纳管主机页解除保护标记")
        target_host_label = f"{target_host_info.get('hostname')}:{target_host_info.get('port',22)} (跨主机)"
        detail_log_lines.append(f"[目标主机] 纳管主机 ID={target_host_id}, {target_host_label}")
        # 同机判定（2026-11-13 170 真机实测缺陷）：目标主机与数据库主机是同一台
        # 时若仍走「跨主机恢复」通道，该通道是面向异机的简化脚本——会绕过引擎
        # 的目标库/目标 schema 语义（达梦 SCHEMAS 过滤后 rc=0 却什么都没导入，
        # 平台报成功；PG/金仓目标库不自动创建），因此同机必须交回引擎处理。
        # 文件/对象存储类恢复的目标是「路径/桶」，跨主机通道是正常路径，不参与判定。
        _dbt = (rec.get("db_type") or (task or {}).get("db_type") or "")
        if _dbt not in ("file", "object_storage"):
            _th = (target_host_info.get("hostname") or "").strip()
            _dh = ((task or {}).get("host") or "").strip()
            if _th and _dh and _th == _dh:
                detail_log_lines.append(
                    f"[目标主机] {_th} 与数据库主机相同 → 按同机恢复处理")
                target_host_info = None
                target_host_label = f"{_th} (同机)"
    elif target_host and (target_host_user or target_host_password):
        # 直接输入模式：从 target_host 字符串 "user@host:port" 解析，密码独立传入
        import re
        m = re.match(r'^(?:(\S+)@)?([^:]+)(?::(\d+))?$', target_host)
        if m:
            target_host_info = {
                "hostname": m.group(2),
                "port": int(m.group(3)) if m.group(3) else 22,
                "username": target_host_user or m.group(1) or "root",
                "password": target_host_password or "",
            }
            # host_key 必填：remote_dump._connect / 恢复预检 / 跨主机通道都用它
            # 建连（2026-11-27 实测缺陷：直接输入主机时缺这个键 → 预检报
            # 「恢复目标 SSH 主机不可达: 'host_key'」，用户完全无法排查）
            target_host_info["host_key"] = "%s@%s:%s" % (
                target_host_info["username"], target_host_info["hostname"],
                target_host_info["port"])
            target_host_label = f"{target_host_info['hostname']}:{target_host_info['port']} (直接输入)"
        else:
            target_host_label = target_host
        detail_log_lines.append(f"[目标主机] 直接输入: {target_host_label}")

    # 「目标库留空 = 按源库名原位覆盖」必须显式确认（API / 调度 / CLI 统一收口）。
    # 放在反勒索安全门与受保护主机校验之后：安全类拒绝优先于参数提示。
    if not (target_db or target_schema or tables or restore_options):
        _db_type = rec.get("db_type") or (task or {}).get("db_type")
        # 2026-11-27：Redis / 虚拟机 / NAS 等**没有"库名"概念**，恢复目标是
        # 「实例/目录/新虚拟机」而不是"覆盖同名库"，一律要求 target_db 会让
        # 这些库型根本走不通恢复（实测 Redis 恢复被这条拦成 400，用户只能
        # 传 confirm_same_db 才能过，语义完全错的）。
        # 容器化负载（docker/k8s）同样没有"库名"语义：恢复目标是容器名/命名空间
        _no_dbname = {"file", "object_storage", "redis", "vm", "synology",
                      "docker", "k8s"}
        if _db_type not in _no_dbname and not confirm_same_db:
            raise ValueError(
                "未指定目标库：本次恢复会按源库名原位覆盖（%s），现有数据将被"
                "覆盖且不可撤销。异名恢复请指定 target_db / target_schema；"
                "确需原地覆盖请传 confirm_same_db=True。"
                % ((task or {}).get("db_name") or "源库"))

    # 恢复前自动校验（P0-3：所有库型统一，预检通过才允许恢复）。
    # 检测项：产物存在/非空、sha256 基线、结构嗅探、恢复目标通道、恢复工具
    # 就绪、解包空间。fail 级拦截（抛 RestorePrecheckBlocked，API 转 400 并
    # 透出报告），warn 放行但写入操作日志。放在 confirm_same_db 之后：
    # 参数类拒绝优先于环境类预检。所有恢复入口（API/演练/恢复校验策略）
    # 都走本函数，自动继承。
    if _restore_precheck_enabled():
        from core import backup_precheck as _bpc
        try:
            _pf = _bpc.precheck_restore(rec, target_host_info, target_db)
        except Exception as _pe:  # noqa: BLE001 - 预检自身故障不放大为业务中断
            _pf = None
            _logger.warning("恢复前预检执行异常（放行并记录，record=%s）: %s",
                            record_id, _pe)
        if _pf:
            _warns = [it.get("message", "") for it in _pf.get("items", [])
                      if it.get("level") == "warn"]
            if _warns:
                detail_log_lines.append(
                    "[恢复前预检] %d 项风险提醒: %s"
                    % (len(_warns), "；".join(_warns)[:300]))
            if not _pf.get("ok"):
                _fails = [it.get("message", "") for it in _pf.get("items", [])
                          if it.get("level") == "fail"]
                raise RestorePrecheckBlocked(
                    "恢复预检未通过，已拦截本次恢复（预检通过后才会执行恢复）: "
                    + "；".join(_fails)[:400], _pf)
            detail_log_lines.append("[恢复前预检] 通过（%d 项检测）"
                                    % len(_pf.get("items", [])))

    rid = models.create_restore({
        "task_id": rec["task_id"], "record_id": record_id,
        "target_host": target_host_label, "target_db": target_db,
        "started_at": started, "status": "running", "operator": operator,
    })
    # ---- 操作日志：本次恢复的完整现场 ----
    from core import oplog as _oplog
    op = _oplog.OperationLog(kind="restore", task=task, record_id=record_id,
                             operator=operator or "")
    _op_token = _oplog.attach(op)
    op.context({
        "任务ID": task["id"],
        "任务名": task.get("name"),
        "数据库类型": task.get("db_type"),
        "备份记录ID": record_id,
        "备份产物": rec.get("backup_path"),
        "源实例": "%s:%s" % (task.get("host") or "-", task.get("port") or "-"),
        "恢复目标主机": target_host_label or "-",
        "恢复目标库": target_db or "(原库)",
        "目标端口": target_port or "-",
        "恢复时间点(PITR)": target_time or "-",
        "指定表": ",".join(tables) if tables else "(全部)",
        "表改名": ",".join(f"{k}→{v}" for k, v in (table_renames or {}).items())
                 or "(无)",
        "目标Schema": target_schema or "(原schema)",
        "操作人": operator or "-",
    }, title="恢复任务上下文")

    result = BackupResult(success=False, message="未执行")
    try:
        from core.engines import get_engine
        if not task.get("db_type"):
            raise ValueError(
                f"备份记录 {record_id} 所属任务 {rec.get('task_id')} 缺少数据库类型"
                "（任务数据异常或已被异常修改），无法恢复")
        task = dict(task)
        if rec.get("backup_mode") in ("physical", "logical", "hot_copy"):
            # The artifact's recorded mode takes precedence over a task edited after backup.
            task["backup_mode"] = rec["backup_mode"]
        engine = get_engine(task["db_type"], task, config.BACKUP_ROOT, _logger)
        op.info("恢复引擎: %s", engine.__class__.__name__)
        # 任务级自定义环境变量：注入本机执行与所有远程 SSH 命令
        from core import remote_dump as _rd
        _env_token = _rd.set_task_env_export(
            _rd.task_env_export(task),
            remote_nice=_rd.remote_nice_from_task(task))
        # 客户端资源上限：恢复同样不能把目标机 CPU/内存吃满（2026-11-28）
        from core import client_guard as _cg2
        _cg_token2 = _cg2.set_context(_cg2.get_config(task))
        try:
            with op.step("执行恢复"):
                # 对象存储恢复参数白名单透传（见 _OBJ_RESTORE_KEYS 注释）
                _obj_kw = {k: v for k, v in (restore_options or {}).items()
                           if k in _OBJ_RESTORE_KEYS and v not in (None, "", [])}
                if _obj_kw:
                    op.info("对象存储恢复参数: %s", _obj_kw)
                result = engine.run_restore(rec["backup_path"], target_host=target_host,
                                        target_host_info=target_host_info,
                                        target_db=target_db,
                                        target_port=target_port,
                                        target_time=target_time,
                                        pitr_restore_dir=pitr_restore_dir,
                                        tables=tables,
                                        table_renames=table_renames,
                                        skip_existing_tables=skip_existing_tables,
                                        oplog_replay=bool((restore_options or {}).get("oplog_replay")),
                                        oplog_limit=str((restore_options or {}).get("oplog_limit") or ""),
                                        # PG 系「仅还原日志文件（只下载不应用）」
                                        logs_only=bool((restore_options or {}).get("logs_only")),
                                        wal_target_dir=str((restore_options or {}).get("wal_target_dir") or ""),
                                        target_schema=target_schema,
                                        # 演练模式：禁止引擎做任何"清 binlog /
                                        # 重置 GTID"之类污染生产实例的动作
                                        drill_mode=bool(drill_mode),
                                        **_obj_kw)
        finally:
            _rd.reset_task_env_export(_env_token)
            _cg2.reset_context(_cg_token2)
        detail_log_lines.append(f"[引擎结果] success={result.success}, status={getattr(result, 'status', '-')}")
        detail_log_lines.append(f"[引擎结果] message={getattr(result, 'message', '')}")
        if getattr(result, "stdout", None):
            detail_log_lines.append(f"[引擎 stdout]\n{result.stdout}")
        if getattr(result, "stderr", None):
            detail_log_lines.append(f"[引擎 stderr]\n{result.stderr}")
        op.info("引擎返回: success=%s, status=%s, message=%s",
                result.success, getattr(result, "status", "-"),
                getattr(result, "message", ""))
    except Exception as e:
        result = BackupResult(success=False, status=BackupStatus.FAILED, message=f"恢复异常: {e}")
        _logger.exception("恢复异常 record=%s", record_id)
        detail_log_lines.append(f"[异常] {e}")
        op.exception(e, note="[恢复流程异常]")
    # 恢复后实测目标库数据量（表数 / 行数 / 占用体积）：只对数据库类恢复采集；
    # 采集不到就如实留空并记录原因，绝不猜数，也不影响恢复主流程结论。
    restored = {"tables": None, "rows": None, "size_bytes": None, "note": ""}
    _mtype = (task.get("db_type") or "").lower()
    if result.success and not drill_mode and _mtype not in ("file", "object_storage"):
        try:
            from core import restore_metrics as _rm
            _m = _rm.measure_from_task(
                task=task, target_host=target_host,
                target_host_info=target_host_info, target_db=target_db,
                target_port=target_port, target_schema=target_schema)
            restored = _m
            if _m.get("ok"):
                detail_log_lines.append(
                    "[恢复后实测] 表数=%s 行数=%s 体积=%s 字节（通道=%s；%s）"
                    % (_m.get("tables"), _m.get("rows"), _m.get("size_bytes"),
                       _m.get("mode"), _m.get("note") or ""))
            else:
                restored["note"] = _m.get("note") or "未采集"
                detail_log_lines.append("[恢复后实测] 未采集：%s" % restored["note"])
        except Exception as _me:  # noqa: BLE001 - 采集失败不放大为恢复失败
            restored = {"tables": None, "rows": None, "size_bytes": None,
                        "note": "采集异常：%s" % str(_me)[:160]}
            detail_log_lines.append(
                "[恢复后实测] 采集异常（不影响恢复结论）：%s" % _me)
    elif _mtype in ("file", "object_storage"):
        restored["note"] = "非数据库类型，无库级数据量口径"
    finished = db.now_iso()
    detail_log_lines.append(f"[结束] 完成时间: {finished}")
    detail_log = "\n".join(detail_log_lines)
    # 合并引擎自身可能已生成的 detail_log
    engine_detail = getattr(result, "detail_log", "")
    if engine_detail:
        detail_log = engine_detail + "\n" + detail_log
    status = result.status if hasattr(result, "status") else (
        "success" if result.success else "failed")
    # 收尾操作日志（详细命令/输出已落盘）
    try:
        op.info("恢复结果汇总:\n%s", detail_log)
        op.close(status="success" if result.success else "failed",
                 message=getattr(result, "message", "") or status)
        if not result.success:
            _logger.error("恢复失败 record=%s 详细日志: %s", record_id, op.path)
    finally:
        _oplog.detach(_op_token)
    db.execute(
        "UPDATE restore_records SET finished_at=?, status=?, message=?, detail_log=?, "
        "log_path=?, restored_tables=?, restored_rows=?, restored_size_bytes=?, "
        "restored_measured_at=?, restored_measure_note=? WHERE id=?",
        (finished, status, getattr(result, "message", ""), detail_log,
         str(op.path), restored.get("tables"), restored.get("rows"),
         restored.get("size_bytes"),
         db.now_iso() if restored.get("ok") else None,
         restored.get("note") or None, rid))
    # 站内通知中心：恢复成功/失败同样进铃铛
    try:
        from core import notifications as _notif
        _notif.notify_restore(rec or {}, task or {}, rid,
                              bool(result.success),
                              getattr(result, "message", "") or status)
    except Exception as _ne:      # noqa: BLE001
        _logger.warning("[notify] 恢复站内通知写入失败: %s", str(_ne)[:160])
    if task.get("db_type") == "object_storage" and restore_options:
        destination = restore_options.get("target_bucket") or ""
        prefix = restore_options.get("target_prefix") or ""
        db.execute("UPDATE restore_records SET target_db=? WHERE id=?",
                   (destination + ("/" + prefix.lstrip("/") if prefix else ""), rid))
    db.add_log("INFO" if result.success else "ERROR", "scheduler",
               f"restore record={record_id} -> {status}",
               task_id=rec["task_id"], record_id=record_id,
               detail=detail_log[:4000], log_path=str(op.path))
    # M5 Webhooks：恢复结果事件
    try:
        from core import webhooks
        webhooks.emit_restore(record_id, task["name"], task.get("db_type"),
                              target_db or "", result.success)
    except Exception as e:
        _logger.warning("[webhooks] 恢复事件推送失败: %s", e)
    return models.list_restores(limit=1)[0]


# ------------------------- 调度器 -------------------------
# 组合调度「按天选择」：用户侧 0=周一,...,6=周日 → APScheduler day_of_week 名字
_DOW_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _parse_schedule_days(value) -> str:
    """将 '0,1,2'（0=周一）解析为 APScheduler 的 day_of_week 表达式（mon,tue,wed）。

    空 / 非法 → 返回空串（表示不限制星期，沿用 cron 表达式自身的 dow 位）。
    """
    if not value:
        return ""
    parts = []
    for tok in str(value).split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            idx = int(tok)
        except ValueError:
            continue
        if 0 <= idx <= 6:
            parts.append(_DOW_NAMES[idx])
    return ",".join(parts)


def jitter_config() -> dict:
    """读取调度抖动配置 ``{"enabled": bool, "slots": int}``。

    任务列表逐个算「下次备份时间」时会调用 ``_schedule_jitter_minutes``，
    若每条都查一次 system_config，60 个任务 = 60 次 SQL（实测占 /api/tasks
    单次耗时的 83%）。列表接口先调用本函数预取一次，再透传给每条任务。

    不做进程内缓存：配置保存后必须立即生效（测试与运维都依赖该语义）。
    """
    out = {"enabled": False, "slots": 0}
    try:
        flag = db.get_system_config("schedule_jitter_enabled")
        if str(flag).strip().lower() not in ("1", "true", "on", "yes"):
            return out
        win = int(db.get_system_config("schedule_jitter_seconds") or 0)
    except Exception:
        return out
    if win > 0:
        out["enabled"] = True
        out["slots"] = max(1, win // 60)
    return out


def _schedule_jitter_minutes(task: dict, cfg: dict = None) -> int:
    """确定性调度抖动偏移（分钟），把同一时刻的备份洪峰摊平。

    对标 PB 级方案 §5.1「分层时间轮与确定性抖动」：
    偏移 = CRC32(任务资产标识) % 窗口，**确定性**——任务重启后仍落同一槽位，
    运维可预期（随机抖动会让「下次备份时间」每次都变）。

    默认关闭（system_config ``schedule_jitter_enabled``），窗口取
    ``schedule_jitter_seconds``（默认 300s → 5 个分钟槽）。关闭/配置非法返回 0。
    ``cfg`` 可传入 ``jitter_config()`` 的预取结果，避免逐个任务查库。
    """
    cfg = cfg if isinstance(cfg, dict) else jitter_config()
    if not cfg.get("enabled") or not cfg.get("slots"):
        return 0
    slots = int(cfg["slots"])
    key = "%s|%s" % (task.get("id") or "", task.get("name") or "")
    return binascii.crc32(key.encode("utf-8")) % (slots + 1)


def _apply_jitter_to_cron(expr: str, jitter_minutes: int) -> str:
    """给 cron 的分钟位加确定性偏移。

    仅在分钟位是**单一数字**（如 ``0 2 * * *``）时生效：通配（``*/5``）、
    列表（``0,30``）、范围（``0-10``）保持原样——那些是用户显式的多触发语义，
    加了偏移会改变触发次数。跨小时（minute+offset > 59）同样保持原样，
    避免把 02:58 的备份挤到 03 点。
    """
    if not jitter_minutes:
        return expr
    try:
        parts = str(expr).split()
        if len(parts) not in (5, 6):
            return expr
        m_idx = 1 if len(parts) == 6 else 0  # 6 段时首段是秒
        if not parts[m_idx].isdigit():
            return expr
        new_min = int(parts[m_idx]) + int(jitter_minutes)
        if new_min > 59:
            return expr
        parts[m_idx] = str(new_min)
        return " ".join(parts)
    except Exception:
        return expr


def _make_trigger(task: dict, st_key: str = "schedule_type", expr_key: str = "cron_expr",
                  minutes_key: str = "interval_minutes", days_key: str = None,
                  jitter_minutes: int = 0):
    st = task.get(st_key)
    if st == "cron" and task.get(expr_key):
        from apscheduler.triggers.cron import CronTrigger
        expr = _apply_jitter_to_cron(task[expr_key], jitter_minutes)
        dow = _parse_schedule_days(task.get(days_key)) if days_key else ""
        if dow:
            # 用户指定了运行星期：覆盖 cron 表达式自身的「周几」位，
            # 仅在其列出的星期触发（如全量=周一、增量=周二~周日）。
            try:
                minute, hour, day, month, _ = str(expr).split()
                return CronTrigger(minute=minute, hour=hour, day=day, month=month,
                                   day_of_week=dow)
            except ValueError:
                # cron 表达式不是标准 5 段，回退到原样
                return CronTrigger.from_crontab(expr)
        return CronTrigger.from_crontab(expr)
    if st == "interval" and task.get(minutes_key):
        from apscheduler.triggers.interval import IntervalTrigger
        return IntervalTrigger(minutes=int(task[minutes_key]))
    return None


def _next_fire_naive(task: dict, st_key: str, expr_key: str, minutes_key: str,
                     days_key, last_run, jitter_cfg=None):
    """单个子调度的下次触发时间（归一为本地 naive datetime；不可算返回 None）。

    与真实调度注册同语义（复用 _make_trigger），任何解析失败静默返回 None，
    绝不影响任务列表。
    """
    import datetime as _dt
    try:
        trig = _make_trigger(task, st_key=st_key, expr_key=expr_key,
                             minutes_key=minutes_key, days_key=days_key,
                             jitter_minutes=_schedule_jitter_minutes(
                                 task, cfg=jitter_cfg))
        if not trig:
            return None
        tz = getattr(trig, "timezone", None)
        now = _dt.datetime.now(tz) if tz is not None else _dt.datetime.now()
        prev = None
        if last_run:
            raw = str(last_run)[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                try:
                    _prev = _dt.datetime.strptime(raw, fmt)
                except ValueError:
                    continue
                # APScheduler 的 get_next_fire_time 会比较 now(aware) 与
                # previous_fire_time：后者若少 tzinfo 会抛 TypeError，被下面的
                # except 吞掉 → 任何跑过一次的 cron 任务"下次备份时间"恒为空。
                prev = _prev.replace(tzinfo=tz) if tz is not None else _prev
                break
        nft = trig.get_next_fire_time(prev, now)
        if nft is None:
            return None
        if nft.tzinfo is not None:
            nft = nft.astimezone().replace(tzinfo=None)
        return nft
    except Exception:
        return None


def next_run_display(task: dict, jitter_cfg=None) -> str:
    """任务的下次备份时间（尽早的子调度），返回 'MM-DD HH:MM'；不可算返回空串。

    覆盖：主调度（cron/interval）；组合任务取 全量/增量 两个子调度中最早者。
    ``jitter_cfg`` 为 ``jitter_config()`` 的预取结果（列表场景避免逐任务查库）。
    """
    import datetime as _dt
    if task.get("mixed_backup"):
        candidates = [
            ("full_schedule_type", "full_schedule_expr", "full_schedule_expr",
             "full_schedule_days"),
            ("incremental_schedule_type", "incremental_schedule_expr",
             "incremental_schedule_expr", "incremental_schedule_days"),
        ]
    else:
        candidates = [("schedule_type", "cron_expr", "interval_minutes", None)]
    best = None
    for st, ex, mi, dk in candidates:
        nft = _next_fire_naive(task, st, ex, mi, dk, task.get("last_run_at"),
                               jitter_cfg=jitter_cfg)
        if nft is not None and (best is None or nft < best):
            best = nft
    if best is None:
        return ""
    return best.strftime("%m-%d %H:%M")


# 物理备份的标志文件：出现其一即证明产物是"数据库可识别的物理备份"，
# 而不是碰巧非空的普通目录。
_PHYS_MARKERS = (
    "xtrabackup_checkpoints", "mariabackup_checkpoints", "xtrabackup_info",
    "backup-my.cnf", "backup_label", "PG_VERSION", "xtrabackup_binlog_info",
)


def _dir_digest(backup_path: str) -> tuple:
    """递归统计目录产物的 文件数 / 总字节 / 命中的物理标志文件。"""
    import os as _os
    files = 0
    size = 0
    markers = []
    for root, _dirs, fnames in _os.walk(backup_path):
        for fn in fnames:
            files += 1
            try:
                size += _os.path.getsize(_os.path.join(root, fn))
            except OSError:
                pass
            if fn in _PHYS_MARKERS and fn not in markers:
                markers.append(fn)
    return files, size, markers


def _verify_backup_dir(task: dict, backup_path: str, checksum: str = None,
                       record_id: int = None) -> tuple:
    """目录形态备份产物的校验（物理备份未打包时的默认形态）。

    与文件形态的差异：
    - 空目录 / 零字节目录直接判失败，绝不谎报通过；
    - 以物理备份标志文件（*checkpoints / backup-my.cnf / backup_label 等）
      作为"数据库可识别的可恢复产物"证据；一个都没有时如实说明按规模校验；
    - 目录无法算内容 sha256（开销与语义都不合适），指纹信息（文件数 / 总字节 /
      标志文件）写入 verify_msg，checksum 沿用引擎写入值。
    """
    import os as _os
    if not _os.path.isdir(backup_path):
        return False, f"备份产物不存在: {backup_path}"

    files, size, markers = _dir_digest(backup_path)
    if files == 0:
        return False, f"备份目录为空: {backup_path}"
    if size == 0:
        return False, f"备份目录内所有文件总字节为 0: {backup_path}"

    # ---- L1：校验和落库与历史比对（目录形态沿用引擎写入的指纹）----
    digest = (checksum or "").strip()
    suffix = ""
    if digest:
        if record_id is not None:
            try:
                db.execute(
                    "UPDATE backup_records SET checksum=? "
                    "WHERE id=? AND (checksum IS NULL OR checksum='')",
                    (digest, record_id))
            except Exception as e:
                _logger.warning("[verify] 目录备份 checksum 落库失败: %s", e)
        prev = _previous_checksum(task.get("id"), exclude_record_id=record_id)
        if prev and prev == digest:
            suffix = "；与上次一致（疑似源未变更）"
        else:
            suffix = f"；指纹={digest[:12]}"

    if markers:
        return True, (f"通过（目录产物 {files} 个文件 / {size} bytes；"
                      f"物理标志 {','.join(markers[:3])}）{suffix}")
    return True, (f"通过（目录产物 {files} 个文件 / {size} bytes；"
                  f"未发现标准物理标志文件，按产物规模校验）{suffix}")


def _verify_backup(task: dict, backup_path: str, checksum: str = None,
                   record_id: int = None) -> tuple:
    """备份后自动校验：文件存在 + 可读 + 数据库客户端可识别 + 校验和落库。

    在原有"文件级可用性"校验基础上，补充 sha256 校验和的计算与比对：
    - checksum 为空时按需补算一次（供 AI 告警 L1 完整性校验作基准）；
    - 与同任务上一条成功记录的 checksum 相同时，在校验信息中标注
      "与上次一致（疑似源未变更）"，供运维识别"备份跑了但数据没变"的场景。

    Args:
        task: 备份任务字典，至少包含 id / db_type。
        backup_path: 备份产物路径。
        checksum: 引擎或调度已算出的 sha256；为空则本函数尝试补算。
        record_id: 当前备份记录 ID，用于在历史比对时排除自身。

    Returns:
        (ok, msg) 二元组；ok 为 bool，msg 为中文校验说明。
    """
    import os
    if not os.path.exists(backup_path):
        return False, f"备份产物不存在: {backup_path}"

    # 目录形态产物：物理备份（xtrabackup / mariabackup / pg_basebackup）未打包时
    # 产物本身是备份目录。目录不能按"文件"判存在，否则未压缩的物理备份会被误判
    # 为"文件不存在"（实测 MariaDB / MySQL 物理全量、增量均命中），改走目录级校验。
    if os.path.isdir(backup_path):
        return _verify_backup_dir(task, backup_path,
                                  checksum=checksum, record_id=record_id)

    size = os.path.getsize(backup_path)
    if size == 0:
        return False, "备份文件大小为 0"

    # ---- L1：校验和计算与落库（失败不阻断可用性校验） ----
    digest = (checksum or "").strip()
    if not digest:
        digest = _compute_checksum(backup_path)
    suffix = ""
    if digest:
        if record_id is not None:
            try:
                db.execute(
                    "UPDATE backup_records SET checksum=? "
                    "WHERE id=? AND (checksum IS NULL OR checksum='')",
                    (digest, record_id))
            except Exception as e:
                _logger.warning("[verify] checksum 落库失败（不影响校验）: %s", e)
        prev = _previous_checksum(task.get("id"), exclude_record_id=record_id)
        if prev and prev == digest:
            suffix = "；与上次一致（疑似源未变更）"
        else:
            suffix = f"；sha256={digest[:12]}"

    # ---- L2：类型特定的可用性探测 ----
    db_type = task.get("db_type")
    if db_type == "mysql":
        # 简单 grep 关键标记
        try:
            with open(backup_path, "rb") as f:
                head = f.read(8192)
            # gz 头 / 或 SQL 标记
            if head[:2] == b"\x1f\x8b":
                return True, f"通过（gzip 头, {size} bytes）{suffix}"
            if b"CREATE" in head.upper() or b"INSERT" in head.upper() or b"-- MySQL dump" in head:
                return True, f"通过（SQL dump, {size} bytes）{suffix}"
        except Exception:
            pass
        return True, f"通过（{size} bytes, 头检测失败但文件可读）{suffix}"
    if db_type == "postgresql":
        try:
            with open(backup_path, "rb") as f:
                head = f.read(8192)
            if head[:2] == b"\x1f\x8b":
                return True, f"通过（gzip 头, {size} bytes）{suffix}"
            if b"PostgreSQL" in head or b"pg_dump" in head or b"CREATE TABLE" in head.upper():
                return True, f"通过（pg_dump, {size} bytes）{suffix}"
        except Exception:
            pass
        return True, f"通过（{size} bytes）{suffix}"
    # 其他类型：仅检查文件可读
    return True, f"通过（{size} bytes）{suffix}"


def _job_wrapper(task_id: int, backup_type: str = None):
    try:
        run_task_now(task_id, backup_type=backup_type)
    except Exception:
        _logger.exception("调度任务执行异常 task=%s backup_type=%s", task_id, backup_type)


def _inspection_job_wrapper():
    """调度触发的巡检：调用 inspection.run_inspection 并标记 triggered_by=schedule。"""
    try:
        from core import inspection as inspection_engine
        summary = inspection_engine.run_inspection(triggered_by="schedule")
        _logger.info("[inspection] 调度巡检完成: total=%s pass=%s warn=%s fail=%s",
                     summary.get("total"), summary.get("pass"),
                     summary.get("warn"), summary.get("fail"))
    except Exception:
        _logger.exception("调度巡检异常")


def _make_inspection_trigger(cron_expr: str):
    """根据 cron 表达式构造触发器；空或非法返回 None。"""
    from apscheduler.triggers.cron import CronTrigger
    try:
        return CronTrigger.from_crontab(cron_expr)
    except Exception:
        return None


def _runtime_heartbeat_job():
    """多 worker 存活心跳：让其他进程的「启动自愈」放过本进程在途任务。"""
    try:
        from core import runtime_registry
        runtime_registry.heartbeat()
    except Exception:  # noqa: BLE001
        _logger.debug("[runtime] 心跳写入失败", exc_info=True)


def _register_runtime_heartbeat(sched):
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.add_job(_runtime_heartbeat_job, IntervalTrigger(seconds=20),
                      id="runtime_heartbeat", replace_existing=True,
                      max_instances=1, coalesce=True)
    except Exception:  # noqa: BLE001
        _logger.debug("[runtime] 心跳任务注册失败", exc_info=True)


def _register_inspection(sched):
    """根据 system_config 中的 inspection_schedule 注册巡检 job。

    inspection_schedule 形如：
        {"enabled": true, "cron": "0 9 * * *"}
    无配置 / enabled=false / cron 非法 → 跳过。
    """
    raw = db.get_system_config("inspection_schedule")
    if not raw:
        return
    try:
        import json
        cfg = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return
    if not cfg.get("enabled"):
        return
    cron = (cfg.get("cron") or "").strip()
    if not cron:
        return
    trig = _make_inspection_trigger(cron)
    if not trig:
        _logger.warning("[inspection] cron 表达式非法: %r", cron)
        return
    # 移除旧的，再添加新的（reload 时保证幂等）
    try:
        sched.remove_job("inspection_global")
    except Exception:
        pass
    sched.add_job(_inspection_job_wrapper, trig, id="inspection_global",
                  replace_existing=True, misfire_grace_time=3600)
    _logger.info("[inspection] 巡检已注册 cron=%s", cron)


def _lifecycle_job_wrapper():
    """调度触发的生命周期流转：运行 LifecycleEngine.run_once()。"""
    try:
        from core import lifecycle as lifecycle_engine
        summary = lifecycle_engine.LifecycleEngine().run_once()
        _logger.info("[lifecycle] 调度流转完成: %s", summary)
    except Exception:
        _logger.exception("[lifecycle] 调度流转异常")


def _register_lifecycle(sched):
    """根据 system_config 中的 lifecycle_interval_hours 注册生命周期周期 job。

    缺省每天一次；间隔 <=0 时跳过。reload 时保证幂等（replace_existing）。
    """
    raw = db.get_system_config("lifecycle_interval_hours")
    try:
        hours = int(raw) if raw else 24
    except Exception:
        hours = 24
    if hours <= 0:
        return
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("lifecycle_engine")
    except Exception:
        pass
    sched.add_job(_lifecycle_job_wrapper, IntervalTrigger(hours=hours),
                  id="lifecycle_engine", replace_existing=True,
                  misfire_grace_time=3600)
    _logger.info("[lifecycle] 已注册周期任务，间隔 %d 小时", hours)


def _clone_expire_job_wrapper():
    """调度触发的克隆到期自动销毁：运行 CloneService.expire_due_clones()。"""
    try:
        from core import clone_service
        clone_service.clone_service.expire_due_clones()
    except Exception:
        _logger.exception("[clone] 到期销毁调度异常")


def _register_clone_expire(sched):
    """根据 system_config 中的 clone_expire_interval_hours 注册克隆到期销毁周期 job。

    缺省每天一次；间隔 <=0 时跳过。reload 时保证幂等（replace_existing）。
    """
    raw = db.get_system_config("clone_expire_interval_hours")
    try:
        hours = int(raw) if raw else 24
    except Exception:
        hours = 24
    if hours <= 0:
        return
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("clone_expire")
    except Exception:
        pass
    sched.add_job(_clone_expire_job_wrapper, IntervalTrigger(hours=hours),
                  id="clone_expire", replace_existing=True,
                  misfire_grace_time=3600)
    _logger.info("[clone] 已注册到期销毁周期任务，间隔 %d 小时", hours)


def _ai_alert_job_wrapper():
    """调度触发的 AI 预测分析：运行 AIPredictor.run_all_checks()。"""
    try:
        from core import ai_alert as ai_alert_engine
        summary = ai_alert_engine.AIPredictor().run_all_checks()
        _logger.info("[ai_alert] 周期分析完成: recorded=%s critical=%s",
                     summary.get("recorded"), summary.get("critical_fired"))
    except Exception:
        _logger.exception("[ai_alert] 周期分析异常")


def _register_ai_alert(sched):
    """根据 AIPredictor 配置的 ai_alert_interval_hours 注册 AI 分析周期 job。

    缺省每 6 小时一次；间隔 <=0 时跳过。reload 时保证幂等（replace_existing）。
    """
    hours = 6
    try:
        from core import ai_alert as ai_alert_engine
        hours = int(ai_alert_engine.AIPredictor().get_config()
                    .get("ai_alert_interval_hours") or 6)
    except Exception:
        hours = 6
    if hours <= 0:
        return
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("ai_alert_engine")
    except Exception:
        pass
    sched.add_job(_ai_alert_job_wrapper, IntervalTrigger(hours=hours),
                  id="ai_alert_engine", replace_existing=True,
                  misfire_grace_time=3600)
    _logger.info("[ai_alert] 已注册周期分析任务，间隔 %d 小时", hours)


def _stage_janitor_job_wrapper():
    """周期清理客户机暂存残留（默认 off，auto 才动手）。"""
    try:
        from core import stage_janitor as _sj
        r = _sj.auto_tick()
        if r.get("skipped"):
            _logger.debug("[stage-janitor] 跳过：%s", r.get("reason"))
        else:
            _logger.info("[stage-janitor] %s", (r.get("result") or {}).get("removed"))
    except Exception:
        _logger.exception("[stage-janitor] 周期清理异常")


def _register_stage_janitor(sched):
    """注册暂存残留清理周期任务（间隔取配置，幂等）。"""
    from apscheduler.triggers.interval import IntervalTrigger
    raw = db.get_system_config("stage_janitor_interval_hours")
    try:
        hours = int(raw) if raw else 12
    except Exception:
        hours = 12
    if hours <= 0:
        return
    try:
        sched.remove_job("stage_janitor")
    except Exception:
        pass
    sched.add_job(_stage_janitor_job_wrapper, IntervalTrigger(hours=hours),
                  id="stage_janitor", replace_existing=True,
                  misfire_grace_time=3600)
    _logger.info("[stage-janitor] 已注册暂存残留清理周期任务，间隔 %d 小时", hours)


def _silog_job_wrapper():
    """周期外送：把平台日志增量推送到 silog（未开启时自动跳过）。"""
    try:
        from core import silog as _silog
        r = _silog.auto_tick()
        if r.get("skipped"):
            _logger.debug("[silog] 跳过：%s", r.get("reason"))
        elif r.get("shipped"):
            _logger.info("[silog] %s", r.get("message"))
        elif not r.get("ok"):
            _logger.warning("[silog] 外送失败：%s", r.get("error"))
    except Exception:
        _logger.exception("[silog] 周期外送异常")


def _register_silog(sched):
    """注册 silog 外送周期任务（间隔取配置 interval_min，幂等）。"""
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        from core import silog as _silog
        minutes = int(_silog.config_get().get("interval_min") or 5)
    except Exception:
        minutes = 5
    try:
        sched.remove_job("silog_ship")
    except Exception:
        pass
    sched.add_job(_silog_job_wrapper, IntervalTrigger(minutes=max(1, minutes)),
                  id="silog_ship", replace_existing=True,
                  misfire_grace_time=600)
    _logger.info("[silog] 已注册日志外送周期任务，间隔 %d 分钟", minutes)


def _agent_upgrade_job_wrapper():
    """周期检查 Agent 版本：auto 模式且处于维护窗口时自动升级（每批 N 台）。"""
    try:
        from core import agent_upgrade as _au
        res = _au.auto_tick()
        if res.get("skipped"):
            _logger.debug("[agent-upgrade] 跳过：%s", res.get("reason"))
        else:
            _logger.info("[agent-upgrade] 自动升级结果: %s",
                         (res.get("result") or {}).get("message"))
    except Exception:
        _logger.exception("[agent-upgrade] 周期任务异常")


def _register_agent_upgrade(sched):
    """注册 Agent 版本检查/自动升级周期任务（默认每 30 分钟，幂等）。"""
    from apscheduler.triggers.interval import IntervalTrigger
    raw = db.get_system_config("agent_upgrade_check_minutes")
    try:
        minutes = int(raw) if raw else 30
    except Exception:
        minutes = 30
    if minutes <= 0:
        return
    try:
        sched.remove_job("agent_upgrade")
    except Exception:
        pass
    sched.add_job(_agent_upgrade_job_wrapper, IntervalTrigger(minutes=minutes),
                  id="agent_upgrade", replace_existing=True,
                  misfire_grace_time=1800)
    _logger.info("[agent-upgrade] 已注册 Agent 升级检查周期任务，间隔 %d 分钟",
                 minutes)


def _synthesize_job_wrapper():
    """调度触发的自动合成全量：运行 core.synthesize.run_auto_synthesis()。"""
    try:
        from core import synthesize as syn
        result = syn.run_auto_synthesis()
        _logger.info("[synthesize] 调度完成: %s", result)
    except Exception:
        _logger.exception("[synthesize] 自动合成调度异常")


def _register_synthesize(sched):
    """注册自动合成全量周期任务（默认每周日 03:00）。

    落实 CDM "系统内自动合成全量"：永远增量 → 定期合成全量，
    中间增量副本由 lifecycle 按 chain_status='merged' 回收。
    可通过 system_config.synthesize_config 调整（cron 表达式）。
    """
    from apscheduler.triggers.cron import CronTrigger
    cron = "0 3 * * 0"  # 每周日 03:00
    try:
        from core import synthesize as syn
        cfg = syn._load_config()
        if cfg.get("cron"):
            cron = cfg["cron"]
    except Exception:
        pass
    try:
        trig = CronTrigger.from_crontab(cron)
    except Exception as e:
        _logger.warning("[synthesize] cron 非法(%s)，回退默认", e)
        trig = CronTrigger.from_crontab("0 3 * * 0")
    try:
        sched.remove_job("synthesize_full")
    except Exception:
        pass
    sched.add_job(_synthesize_job_wrapper, trig, id="synthesize_full",
                  replace_existing=True, misfire_grace_time=86400)
    _logger.info("[synthesize] 已注册自动合成全量任务，cron=%s", cron)


def _gfs_job_wrapper():
    """调度触发的 GFS 保留清理：运行 core.retention_gfs.apply_gfs()。"""
    try:
        from core import retention_gfs
        report = retention_gfs.apply_gfs()
        if report:
            _logger.info("[gfs] 调度完成: %s", report)
    except Exception:
        _logger.exception("[gfs] GFS 清理调度异常")


def _register_gfs(sched):
    """注册 GFS 保留清理周期任务（默认每日 02:30）。"""
    from apscheduler.triggers.cron import CronTrigger
    cron = db.get_system_config("gfs_cron") or "30 2 * * *"
    try:
        trig = CronTrigger.from_crontab(cron)
    except Exception as e:
        _logger.warning("[gfs] cron 非法(%s)，回退默认", e)
        trig = CronTrigger.from_crontab("30 2 * * *")
    try:
        sched.remove_job("gfs_cleanup")
    except Exception:
        pass
    sched.add_job(_gfs_job_wrapper, trig, id="gfs_cleanup",
                  replace_existing=True, misfire_grace_time=86400)
    _logger.info("[gfs] 已注册 GFS 保留清理任务，cron=%s", cron)


def _ferry_job_wrapper():
    """调度触发的摆渡收件箱扫描：运行 core.ferry_inbox.ingest_all()。"""
    try:
        from core import ferry_inbox
        stat = ferry_inbox.ingest_all()
        if stat.get("ingested") or stat.get("failed"):
            _logger.info("[ferry] 调度完成: %s", stat)
    except Exception:
        _logger.exception("[ferry] 摆渡收件箱扫描异常")


def _register_ferry(sched):
    """注册摆渡收件箱周期扫描（默认每 10 分钟）。"""
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("ferry_inbox")
    except Exception:
        pass
    sched.add_job(_ferry_job_wrapper, IntervalTrigger(minutes=10),
                  id="ferry_inbox", replace_existing=True,
                  misfire_grace_time=3600)
    _logger.info("[ferry] 已注册摆渡收件箱扫描任务（10 分钟）")


# ------------------------- 异地容灾：出站拉取 -------------------------
def _remote_pull_job_wrapper():
    """调度触发的异地容灾出站拉取（各来源自带 interval 节流）。"""
    try:
        from core import remote_pull
        stat = remote_pull.run_due_sources()
        if stat.get("checked"):
            _logger.info("[remote-pull] 本轮出站拉取: %s", stat)
    except Exception:
        _logger.exception("[remote-pull] 出站拉取异常")


def _register_remote_pull(sched):
    """注册出站拉取周期任务（默认每 10 分钟一轮，start 与 reload 都要注册）。"""
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("remote_pull_tick")
    except Exception:
        pass
    sched.add_job(_remote_pull_job_wrapper, IntervalTrigger(minutes=10),
                  id="remote_pull_tick", replace_existing=True,
                  misfire_grace_time=3600)
    _logger.info("[remote-pull] 已注册出站拉取周期任务（10 分钟）")


# ------------------------- 备份产物保留策略定期清理 -------------------------
def _cleanup_job_wrapper():
    """调度触发的备份保留清理：运行 core.backup_cleanup.run_cleanup()。

    是否真正清理由 cleanup_enabled 开关 + 每个任务的 retention_days /
    retention_count 决定；keep_min 兜底保证每任务至少留住最近 N 份成功备份。
    """
    try:
        from core import backup_cleanup
        if not backup_cleanup.get_config().get("enabled", True):
            _logger.debug("[cleanup] 定期清理已关闭，跳过本次执行")
            return
        report = backup_cleanup.run_cleanup()
        _logger.info("[cleanup] 定期清理: 任务 %s / 记录 %s / 删文件 %s / 释放 %.1f MB",
                     report.get("tasks"), report.get("records"),
                     report.get("deleted_files"),
                     (report.get("freed_bytes") or 0) / 1048576.0)
    except Exception:
        _logger.exception("[cleanup] 定期清理异常")


def _register_dr_monitor(sched):
    """容灾自动切换监控（P1-1）：每 30s 一轮，按链路自身策略节流探测。"""
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("dr_auto_monitor")
    except Exception:
        pass
    sched.add_job(_dr_monitor_job_wrapper, IntervalTrigger(seconds=30),
                  id="dr_auto_monitor", replace_existing=True,
                  max_instances=1, coalesce=True, misfire_grace_time=60)


def _register_dr_inspection(sched):
    """容灾巡检（2026-11-18）：按 system_config dr_inspection_cron 定时自动巡检。"""
    from apscheduler.triggers.cron import CronTrigger
    try:
        sched.remove_job("dr_inspection")
    except Exception:
        pass
    enabled = str(db.get_system_config("dr_inspection_enabled", "1")) not in ("0", "false", "off")
    if not enabled:
        return
    cron_expr = (db.get_system_config("dr_inspection_cron", "0 8 * * *")
                 or "0 8 * * *").split()
    try:
        minute, hour, day, month, day_of_week = cron_expr[:5]
        trigger = CronTrigger(minute=minute, hour=hour, day=day,
                              month=month, day_of_week=day_of_week)
    except Exception as e:
        _logger.error("容灾巡检 cron 表达式非法(%s): %s",
                      db.get_system_config("dr_inspection_cron"), e)
        return
    sched.add_job(_dr_inspection_job_wrapper, trigger,
                  id="dr_inspection", replace_existing=True,
                  max_instances=1, coalesce=True, misfire_grace_time=300)


def _dr_inspection_job_wrapper():
    try:
        from core import dr_inspection
        dr_inspection.run_inspection(triggered_by="schedule")
    except Exception as e:
        _logger.error("调度容灾巡检异常: %s", e)


def _dr_monitor_job_wrapper():
    try:
        from core import dr_monitor
        dr_monitor.check_once()
    except Exception as e:
        _logger.error("调度容灾自动监控异常: %s", e)


def _register_file_sync(sched):
    """文件推送式实时同步 tick（P1-4）：30s 一轮，任务各自 interval 节流。"""
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("file_sync_tick")
    except Exception:
        pass
    sched.add_job(_file_sync_job_wrapper, IntervalTrigger(seconds=30),
                  id="file_sync_tick", replace_existing=True,
                  max_instances=1, coalesce=True, misfire_grace_time=60)


def _file_sync_job_wrapper():
    try:
        from core import file_sync
        file_sync.tick()
    except Exception as e:
        _logger.error("调度文件实时同步异常: %s", e)


def _register_integration(sched):
    """接口对接中心：每个任务一个 job（cron / interval），逐个注册。

    任务改动后 API 会调 reload_scheduler，这里必须可重入（replace_existing）。
    """
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger
    from core import integration
    try:
        tasks = integration.list_tasks(enabled_only=True)
    except Exception as exc:  # noqa: BLE001
        _logger.warning("[integration] 读取对接任务失败（忽略）：%s", exc)
        return
    for job in list(sched.get_jobs()):
        if job.id.startswith("integration_"):
            try:
                sched.remove_job(job.id)
            except Exception:
                pass
    registered = 0
    for t in tasks:
        stype = (t.get("schedule_type") or "cron").lower()
        try:
            if stype == "manual":
                continue
            if stype == "interval":
                minutes = int(t.get("interval_minutes") or 0)
                if minutes <= 0:
                    continue
                trig = IntervalTrigger(minutes=minutes)
            else:
                trig = CronTrigger.from_crontab((t.get("cron") or "*/5 * * * *").strip())
        except Exception as exc:  # noqa: BLE001
            _logger.warning("[integration] 任务 %s 调度表达式非法（%s）：%s",
                            t.get("id"), t.get("cron"), exc)
            continue
        sched.add_job(integration.run_job_wrapper, trig, args=[int(t["id"])],
                      id="integration_%d" % int(t["id"]), replace_existing=True,
                      max_instances=1, coalesce=True, misfire_grace_time=120)
        registered += 1
    if registered:
        _logger.info("[integration] 已注册 %d 个接口对接定时任务", registered)




def _register_cleanup(sched):
    """注册备份保留策略定期清理任务（默认每日 03:10）。"""
    from apscheduler.triggers.cron import CronTrigger
    from core import backup_cleanup
    cron = db.get_system_config("cleanup_cron") or backup_cleanup.DEFAULT_CRON
    try:
        trig = CronTrigger.from_crontab(cron)
    except Exception as e:
        _logger.warning("[cleanup] cron 非法(%s)，回退默认", e)
        trig = CronTrigger.from_crontab(backup_cleanup.DEFAULT_CRON)
    try:
        sched.remove_job("backup_cleanup")
    except Exception:
        pass
    sched.add_job(_cleanup_job_wrapper, trig, id="backup_cleanup",
                  replace_existing=True, misfire_grace_time=86400)
    _logger.info("[cleanup] 已注册备份保留清理任务，cron=%s", cron)


def _integrity_check_job_wrapper():
    """调度触发的不可变备份完整性复检：运行 core.immutability.recheck_all()。

    对全部保留锁保护期内的备份重算 sha256 与基线比对，漂移即 ERROR 日志
    （抗勒索：篡改/位 rot 早期发现）。
    """
    try:
        from core import immutability
        report = immutability.recheck_all()
        _logger.info("[immutability] 完整性复检: 检查 %s / 一致 %s / 漂移 %s / "
                     "丢失 %s", report.get("total"), report.get("match"),
                     report.get("drift"), report.get("missing"))
    except Exception:
        _logger.exception("[immutability] 完整性复检异常")


def _chunk_store_gc_job_wrapper():
    """块存储孤儿块回收（blob 模式 + 容器索引）。"""
    try:
        from core import chunk_store, container_store
        r1 = chunk_store.gc(dry_run=False, min_age_hours=168)
        r2 = container_store.gc(dry_run=False)
        if r1.get("blocked") or r2.get("blocked"):
            _logger.warning("块存储回收已阻止：清单损坏 blob=%s container=%s，数据已保留",
                            r1.get("bad_manifests"), r2.get("bad_manifests"))
            return
        _logger.info(
            "块存储回收完成：blob 删除 %s 块（回收 %s B）；容器索引清理 %s 条",
            r1.get("deleted_blocks"), r1.get("reclaimed_bytes", 0),
            r2.get("deleted_entries"))
    except Exception:  # noqa: BLE001
        _logger.exception("块存储回收异常")


def _register_chunk_store_gc(sched):
    """每日回收无引用的块（默认 04:20，system_config chunk_store_gc_cron 可覆盖）。

    带 7 天宽限期：只回收"早于 168 小时未被引用"的块，避免删到正在写、
    清单尚未落盘的块。start 与 reload 两条路径都要注册。
    """
    from apscheduler.triggers.cron import CronTrigger
    cron = db.get_system_config("chunk_store_gc_cron") or "20 4 * * *"
    try:
        trig = CronTrigger.from_crontab(cron)
    except Exception as e:  # noqa: BLE001
        _logger.warning("chunk_store_gc cron 非法(%s): %s", cron, e)
        return
    sched.add_job(_chunk_store_gc_job_wrapper, trig, id="chunk_store_gc",
                  replace_existing=True, max_instances=1,
                  coalesce=True, misfire_grace_time=3600)
    _logger.info("块存储回收已注册（cron=%s，宽限期 7 天）", cron)


def _register_immutable_check(sched):
    """注册不可变备份完整性复检任务（默认每日 04:40，system_config
    integrity_check_cron 可覆盖；start 与 reload 两条路径都要注册）。"""
    from apscheduler.triggers.cron import CronTrigger
    cron = db.get_system_config("integrity_check_cron") or "40 4 * * *"
    try:
        trig = CronTrigger.from_crontab(cron)
    except Exception as e:
        _logger.warning("[immutability] cron 非法(%s)，回退默认", e)
        trig = CronTrigger.from_crontab("40 4 * * *")
    try:
        sched.remove_job("backup_integrity_check")
    except Exception:
        pass
    sched.add_job(_integrity_check_job_wrapper, trig, id="backup_integrity_check",
                  replace_existing=True, misfire_grace_time=86400)
    _logger.info("[immutability] 已注册完整性复检任务，cron=%s", cron)


# ------------------------- Phase 4：季度演练排程 -------------------------
def _drill_schedule_job_wrapper():
    """调度触发的季度演练：运行 DrillEngine.run_scheduled_drill()。

    真正是否执行由 drill_schedule 的 enabled / next_run 控制（run_scheduled_drill 内部判定）。
    """
    try:
        from core import drill as drill_engine
        summary = drill_engine.run_scheduled_drill()
        _logger.info("[drill] 周期检查: ran=%s next_run=%s",
                     summary.get("count"), summary.get("next_run"))
    except Exception:
        _logger.exception("[drill] 周期检查异常")


def _register_drill_schedule(sched):
    """注册季度演练排程周期检查 job（每 24h 检查一次是否到期）。

    无论是否启用都注册，启用且到期后由 run_scheduled_drill 自动触发。
    reload 时保证幂等（replace_existing）。
    """
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("drill_schedule")
    except Exception:
        pass
    sched.add_job(_drill_schedule_job_wrapper, IntervalTrigger(hours=24),
                  id="drill_schedule", replace_existing=True,
                  misfire_grace_time=3600)
    _logger.info("[drill] 已注册季度演练排程周期检查（每 24h）")


# ------------------------- 恢复校验调度 -------------------------
def _restore_verify_job_wrapper(policy_id: int):
    """调度触发的恢复校验：调用 restore_verify.run_restore_verify_policy。"""
    try:
        from core import restore_verify as rv
        result = rv.run_restore_verify_policy(policy_id)
        _logger.info("[restore_verify] 策略 %s 执行完成: status=%s level=%s",
                     policy_id, result.get("status"), result.get("verification_level"))
    except Exception:
        _logger.exception("[restore_verify] 策略 %s 调度执行异常", policy_id)


def _register_restore_verify(sched):
    """注册所有启用的恢复校验策略为独立的周期 job。

    - 按策略的 schedule_type(cron/interval) 构造触发器；
    - 注册到 APScheduler，job id = rv_policy_<id>，reload 时幂等复用；
    - 调度类型非 cron/interval（如 manual）或触发器非法时跳过（仍保留立即触发入口）。
    """
    try:
        policies = models.list_restore_verify_policies(enabled_only=True)
    except Exception as e:
        _logger.warning("[restore_verify] 读取策略失败: %s", e)
        return
    for p in policies or []:
        st = p.get("schedule_type")
        trig = None
        if st == "cron" and p.get("cron_expr"):
            from apscheduler.triggers.cron import CronTrigger
            try:
                trig = CronTrigger.from_crontab(p["cron_expr"])
            except Exception as e:
                _logger.warning("[restore_verify] 策略 %s cron 非法: %s", p.get("id"), e)
        elif st == "interval" and p.get("interval_minutes"):
            from apscheduler.triggers.interval import IntervalTrigger
            trig = IntervalTrigger(minutes=int(p["interval_minutes"]))
        if not trig:
            continue
        job_id = "rv_policy_" + str(p["id"])
        try:
            sched.remove_job(job_id)
        except Exception:
            pass
        sched.add_job(_restore_verify_job_wrapper, trig, id=job_id,
                      replace_existing=True, args=[p["id"]],
                      misfire_grace_time=3600)
        _logger.info("[restore_verify] 策略 %s 已注册调度(%s)", p.get("id"), st)


# ------------------------- 数据对比调度 -------------------------
def _data_compare_job_wrapper(task_id: int):
    """调度触发的数据对比：调用 data_compare.run_data_compare_task。"""
    try:
        from core import data_compare as dc
        result = dc.run_data_compare_task(task_id)
        _logger.info("[data_compare] 任务 %s 执行完成: success=%s",
                     task_id, result.get("success"))
    except Exception:
        _logger.exception("[data_compare] 任务 %s 调度执行异常", task_id)


def _register_data_compare(sched):
    """注册所有启用的数据对比任务为独立的周期 job（模式同恢复校验）。"""
    try:
        tasks = models.list_data_compare_tasks(enabled_only=True)
    except Exception as e:
        _logger.warning("[data_compare] 读取任务失败: %s", e)
        return
    for t in tasks or []:
        st = t.get("schedule_type")
        trig = None
        if st == "cron" and t.get("cron_expr"):
            from apscheduler.triggers.cron import CronTrigger
            try:
                trig = CronTrigger.from_crontab(t["cron_expr"])
            except Exception as e:
                _logger.warning("[data_compare] 任务 %s cron 非法: %s", t.get("id"), e)
        elif st == "interval" and t.get("interval_minutes"):
            from apscheduler.triggers.interval import IntervalTrigger
            trig = IntervalTrigger(minutes=int(t["interval_minutes"]))
        if not trig:
            continue
        job_id = "dc_task_" + str(t["id"])
        try:
            sched.remove_job(job_id)
        except Exception:
            pass
        sched.add_job(_data_compare_job_wrapper, trig, id=job_id,
                      replace_existing=True, args=[t["id"]],
                      misfire_grace_time=3600)
        _logger.info("[data_compare] 任务 %s 已注册调度(%s)", t.get("id"), st)


# ------------------------- AI 保护计划调度 -------------------------
def _ai_plan_job_wrapper(plan_id: int):
    """调度触发的 AI 保护计划（与手动运行同一路径 run_plan）。"""
    try:
        from core import ai_protection as aip
        report = aip.run_plan(plan_id, operator="scheduler")
        _logger.info("[ai_plan] 计划 %s 执行完成：%s（drift=%ss, mode=%s）",
                     plan_id, report.get("consistency"), report.get("drift_sec"),
                     report.get("mode"))
    except Exception:
        _logger.exception("[ai_plan] 计划 %s 调度执行异常", plan_id)


def _register_ai_plans(sched):
    """注册已启用且配置了周期的 AI 保护计划（cron 为空 = 仅手动运行）。

    此前计划的 cron 字段只存不用——界面上能填「0 3 * * *」但永远不执行
    （2026-11-14 核对发现），这里补上调度注册，start/reload 双路径都调用。
    """
    try:
        from core import ai_protection as aip
        plans = aip.list_enabled_plans()
    except Exception as e:  # noqa: BLE001
        _logger.warning("[ai_plan] 读取保护计划失败: %s", e)
        return
    for p in plans or []:
        cron = (p.get("cron") or "").strip()
        if not cron:
            continue
        job_id = "ai_plan_" + str(p["id"])
        try:
            sched.remove_job(job_id)
        except Exception:
            pass
        try:
            from apscheduler.triggers.cron import CronTrigger
            trig = CronTrigger.from_crontab(cron)
        except Exception as e:  # noqa: BLE001
            _logger.warning("[ai_plan] 计划 %s cron 非法（%s）: %s", p.get("id"), cron, e)
            continue
        sched.add_job(_ai_plan_job_wrapper, trig, id=job_id,
                      replace_existing=True, args=[p["id"]],
                      misfire_grace_time=3600)
        _logger.info("[ai_plan] 计划 %s 已注册调度(cron=%s)", p.get("id"), cron)


def _register(sched, task: dict, prefix: str = "task"):
    wrapper = _job_wrapper if prefix == "task" else _job_wrapper_sync
    jit = _schedule_jitter_minutes(task)
    if prefix != "task":
        trig = _make_trigger(task, jitter_minutes=jit)
        if not trig:
            return
        sched.add_job(wrapper, trig, id=f"{prefix}_{task['id']}",
                      replace_existing=True, args=[task["id"]],
                      misfire_grace_time=3600)
        return

    # 普通任务：单一调度
    if not task.get("mixed_backup"):
        trig = _make_trigger(task, jitter_minutes=jit)
        if not trig:
            return
        sched.add_job(wrapper, trig, id=f"task_{task['id']}",
                      replace_existing=True, args=[task["id"], None],
                      misfire_grace_time=3600)
        return

    # 混合备份（全量 + 增量）：分别注册两个子调度
    base_args = [task["id"]]
    full_trig = _make_trigger(
        task, st_key="full_schedule_type", expr_key="full_schedule_expr",
        minutes_key="full_schedule_expr",
        days_key="full_schedule_days",  # interval 时复用 expr 存分钟数
        jitter_minutes=jit)
    if full_trig:
        sched.add_job(wrapper, full_trig, id=f"task_{task['id']}_full",
                      replace_existing=True, args=base_args + ["full"],
                      misfire_grace_time=3600)
        _logger.info("任务 %s 已注册全量调度", task["id"])

    # 增量调度：优先使用增量专属字段，未设置则回退到任务主调度
    inc_trig = _make_trigger(
        task, st_key="incremental_schedule_type", expr_key="incremental_schedule_expr",
        minutes_key="incremental_schedule_expr",
        days_key="incremental_schedule_days",
        jitter_minutes=jit)
    if not inc_trig and task.get("schedule_type") and (task.get("cron_expr") or task.get("interval_minutes")):
        inc_trig = _make_trigger(task, jitter_minutes=jit)
    if inc_trig:
        sched.add_job(wrapper, inc_trig, id=f"task_{task['id']}_incremental",
                      replace_existing=True, args=base_args + ["incremental"],
                      misfire_grace_time=3600)
        _logger.info("任务 %s 已注册增量调度", task["id"])


def _job_wrapper_sync(sync_id: int):
    try:
        core.sync.run_sync(sync_id)
    except Exception:
        _logger.exception("调度同步异常 sync=%s", sync_id)


# ------------------------- RT 实时备份：调度生命周期集成 -------------------------
# T03-S3：调度器拉起 RtSupervisor，并注册 3 个强制单实例的周期任务。
# Supervisor 主循环在共享 APScheduler 上的 job id 固定为 rt_supervisor_tick，
# reload 时据此跳过，做到「重载不重启守护」。
_RT_SUPERVISOR_TICK_ID = "rt_supervisor_tick"


def _rt_health_job_wrapper():
    """周期健康扫描：产出 RPO 超标 / 守护失败 / 磁盘配额告警（带抑制窗口）。"""
    try:
        from core.rt_backup import health as rt_health_mod
        alerts = rt_health_mod.check_alerts(emit=True)
        if alerts:
            _logger.info("[rt.health] 周期扫描发现 %d 条告警", len(alerts))
    except Exception:
        _logger.exception("[rt.health] 周期扫描异常")


def _rt_prune_job_wrapper():
    """周期清理：按保留天数删除过期的 sealed / inc 段（base / bundles 不动）。

    遍历所有开启过实时保护的任务（含已停用的），分别清理文件仓库与 DB 日志仓库；
    prune 内部已跳过仍被 recovery_journal 引用的活跃段，绝不误删恢复链。
    """
    import time
    try:
        from core.rt_backup.repo import KIND_DB_LOG, KIND_FILE, LogRepository
        now = time.time()
        file_ret = max(1, int(config.RT_FILE_RETENTION_DAYS))
        db_ret = max(1, int(config.RT_DB_LOG_RETENTION_DAYS))
        try:
            tasks = models.list_rt_tasks(only_enabled=False)
        except Exception as exc:
            _logger.warning("[rt.prune] 读取实时任务失败: %s", exc)
            return
        removed = 0
        for task in tasks:
            tid = int(task.get("id") or 0)
            if tid <= 0:
                continue
            try:
                removed += LogRepository(tid, KIND_FILE).prune(now - file_ret * 86400)
                removed += LogRepository(tid, KIND_DB_LOG).prune(now - db_ret * 86400)
            except Exception as exc:
                _logger.warning("[rt.prune] task=%s 清理异常: %s", tid, exc)
        if removed:
            _logger.info("[rt.prune] 清理过期日志 %d 个文件", removed)
    except Exception:
        _logger.exception("[rt.prune] 周期清理异常")


def _rt_watchdog_job_wrapper():
    """看门狗：Supervisor 未运行时尝试自愈接管，运行中则做安全网对账。

    自愈是必须的：``RtSupervisor.start()`` 只在服务启动时调用一次，
    一旦这次抢锁失败（陈旧锁 / 启动期多进程竞争），此进程永远不再重试，
    实时保护会静默停摆直到人工重启。2026-11-14 实测：锁文件里是被 kill
    掉的旧进程 PID，112 个已启用任务全部停止捕获，而 /api/rt/status 只显示
    running=false，UI 上没有任何异常提示。
    """
    try:
        from core import rt_backup
        sup = rt_backup.get_supervisor()
        if not sup.is_running():
            if not getattr(config, "RT_BACKUP_ENABLED", False):
                return
            if sup.start(None):
                _logger.warning("[rt.watchdog] 守护此前未运行，已自愈接管并开始对账")
                db.add_log("warning", "rt.supervisor",
                           "实时备份守护自愈：此前未运行（陈旧锁/启动竞争），已由看门狗接管")
            return
        sup.reconcile()
    except Exception:
        _logger.exception("[rt.watchdog] 看门狗异常")


def _register_rt_periodic_jobs(sched) -> None:
    """注册 3 个强制单实例的 RT 周期任务（幂等，reload 时复用）。

    三个 job 均 ``max_instances=1 + coalesce=True``，杜绝并发 / tick 堆积撕裂状态机。
    """
    from apscheduler.triggers.interval import IntervalTrigger
    plan = [
        ("rt_health", _rt_health_job_wrapper, IntervalTrigger(minutes=1), 300),
        ("rt_prune", _rt_prune_job_wrapper, IntervalTrigger(hours=1), 3600),
        ("rt_watchdog", _rt_watchdog_job_wrapper, IntervalTrigger(minutes=5), 600),
    ]
    for job_id, fn, trig, grace in plan:
        try:
            sched.remove_job(job_id)
        except Exception:
            pass
        sched.add_job(fn, trig, id=job_id, replace_existing=True,
                      max_instances=1, coalesce=True, misfire_grace_time=grace)
    _logger.info("[rt] 已注册周期任务 rt_health / rt_prune / rt_watchdog")


def _register_rt_backup(sched) -> None:
    """调度生命周期集成：由调度器拉起 RtSupervisor 并注册 3 个周期任务。

    - RT 总开关关闭时直接跳过（不抢锁、不注册任何 job）；
    - 把外部 APScheduler 实例传给 ``RtSupervisor.start()``，复用同一调度器驱动
      主循环，避免多 worker（gunicorn -w N）部署时每进程各起一个 BackgroundScheduler；
    - 三个周期任务均 ``max_instances=1 + coalesce=True``，绝不并发执行。
    """
    if not config.RT_BACKUP_ENABLED:
        _logger.info("[rt] 实时备份总开关关闭 (RT_BACKUP_ENABLED=false)，跳过调度集成")
        return
    try:
        from core import rt_backup
        ok = rt_backup.start(sched)
        if not ok:
            # 注意：这里**不能 return**。早期实现抢锁失败就直接返回、连周期任务
            # 都不注册，导致看门狗不存在 → 陈旧锁一旦卡住，实时保护永久停摆，
            # 只能人工重启（2026-11-14 实测 112 个任务全停且 UI 无提示）。
            # 现在照常注册周期任务，由 rt_watchdog 周期重试接管。
            _logger.warning("[rt] RtSupervisor 未在本进程启动（总开关关闭或未抢到锁），"
                            "已注册看门狗，后续每 5 分钟尝试自愈接管")
    except Exception:
        _logger.exception("[rt] 调度集成 RtSupervisor 异常")
    finally:
        # 周期任务（看门狗/对账/健康检查）**必须**无条件注册：
        # 2026-11-26 用户 Windows 平台实测——Supervisor 启动阶段抛异常时
        # 原实现直接跳过注册 → 看门狗缺失 → 实时保护永久停摆且 UI 无提示。
        try:
            _register_rt_periodic_jobs(sched)
        except Exception:
            _logger.exception("[rt] 注册实时备份周期任务异常")


# ------------------------- 网络设备自动备份调度 -------------------------
def _netdev_backup_job_wrapper():
    """周期性网络设备自动备份检查与触发。"""
    try:
        from core import netdev
        netdev.run_scheduled_backups()
    except Exception:
        _logger.exception("网络设备自动备份执行异常")


def _register_netdev_backup(sched):
    """注册网络设备自动备份检查 job（每分钟轮询排程）。"""
    from apscheduler.triggers.interval import IntervalTrigger
    try:
        sched.remove_job("netdev_auto_backup")
    except Exception:
        pass
    sched.add_job(_netdev_backup_job_wrapper, IntervalTrigger(minutes=1),
                  id="netdev_auto_backup", replace_existing=True,
                  misfire_grace_time=300)
    _logger.info("[netdev] 已注册网络设备自动备份周期任务（每分钟轮询）")


def _start_lease_heartbeat(sched, owner: str):
    """leader 心跳：周期续租；续不上就暂停全部定时任务（防双活重复备份）。"""
    from core import lease as lease_mod

    def _beat():
        while True:
            time.sleep(lease_mod.RENEW_INTERVAL)
            try:
                r = lease_mod.renew(owner=owner)
            except Exception as exc:  # noqa: BLE001
                _logger.warning("调度器租约续租异常: %s", exc)
                continue
            if not r.get("ok"):
                _logger.error(
                    "调度器租约已被接管（%s，当前持有者 %s）——暂停本实例全部定时任务，"
                    "避免两个实例同时备份", r.get("reason"), r.get("holder"))
                try:
                    sched.pause()
                except Exception:  # noqa: BLE001
                    pass
                return

    t = threading.Thread(target=_beat, name="sched-lease-beat", daemon=True)
    t.start()


def _start_lease_standby(interval: int = 30):
    """standby：周期尝试抢占租约，成功后重新注册全部定时任务。"""
    from core import lease as lease_mod

    def _watch():
        while True:
            time.sleep(interval)
            try:
                r = lease_mod.acquire()
            except Exception:  # noqa: BLE001
                continue
            if not r.get("acquired"):
                continue
            _logger.warning("本实例接管调度租约（%s），开始注册定时任务", r.get("reason"))
            try:
                # 接管即成为唯一写者：僵尸 running 清道只能在这里做
                # （此前只在首次抢到租约的分支跑，重启后若先进入 standby，
                # 接管成功也不清道，OS 记录会永远停在"已处理 0 个文件"）。
                _startup_cleanup()
            except Exception:  # noqa: BLE001
                _logger.exception("接管租约后启动清道失败（不影响调度）")
            try:
                reload_scheduler()
                from core import lease as _lm
                _start_lease_heartbeat(_scheduler, _lm.owner_id())
            except Exception:  # noqa: BLE001
                _logger.exception("接管租约后重新注册定时任务失败")
            return

    t = threading.Thread(target=_watch, name="sched-lease-standby", daemon=True)
    t.start()


def _startup_cleanup():
    """启动清道（**只在拿到单实例租约后调用**）。

    服务被 kill/OOM/重启后，任务表与 OS 备份记录可能僵尸停在 running（执行
    上下文已不存在）——前端会一直显示"执行中"，OS 记录还会停在"已处理 0 个文件"，
    看起来就是卡死。必须由当前持租约的实例清，standby 实例不能动（另一个活着的
    实例可能正在真跑备份）。
    """
    try:
        _stale = db.query(
            "SELECT id FROM backup_tasks WHERE last_status='running' "
            "AND id NOT IN (SELECT DISTINCT task_id FROM backup_records "
            "WHERE status='running')") or []
        if _stale:
            db.execute(
                "UPDATE backup_tasks SET last_status='failed' "
                "WHERE last_status='running' AND id NOT IN "
                "(SELECT DISTINCT task_id FROM backup_records WHERE status='running')")
            _logger.warning("启动清道：修正 %s 个任务的僵尸 running 状态（%s）",
                            len(_stale), [r["id"] for r in _stale][:20])
    except Exception as _exc:              # noqa: BLE001
        _logger.warning("启动清道：备份任务僵尸状态修正失败（不影响调度）: %s", _exc)
    try:
        from core import os_backup as _osb
        _swept = _osb.sweep_stale_running()
        if _swept.get("records") or _swept.get("block_jobs"):
            _logger.warning(
                "启动清道：修正 %s 条 OS 备份记录 / %s 个块级作业的僵尸 running",
                _swept.get("records"), _swept.get("block_jobs"))
    except Exception as _exc:              # noqa: BLE001
        _logger.warning("启动清道：OS 备份僵尸记录清理失败（不影响调度）: %s", _exc)


def start_scheduler():
    global _scheduler
    if _scheduler is not None:
        # 已有实例：若是 standby（未 start），租约一旦空闲就顺手接管启动，
        # 避免 standby 线程异常退出后永久不接管（定时任务全部静默停摆）。
        if not _scheduler.running:
            try:
                from core import lease as _lease_mod
                _r = _lease_mod.acquire(owner=_lease_mod.owner_id())
                if _r.get("acquired"):
                    _start_lease_heartbeat(_scheduler, _lease_mod.owner_id())
                    _startup_cleanup()
                    _reload_scheduler_locked()
                    _logger.warning("调度器 standby → 已接管租约并启动"
                                    "（%s）", _r.get("reason"))
            except Exception:  # noqa: BLE001
                pass
        return _scheduler
    if not config.SCHEDULER_ENABLED:
        _logger.info("调度器已禁用 (SCHEDULER_ENABLED=false)")
        return None
    from apscheduler.schedulers.background import BackgroundScheduler
    _scheduler = BackgroundScheduler()
    # ---- 单实例租约（对标 PB 级方案 §1 Etcd 选主）----
    # 同一元数据库被两个进程接上（容器滚动更新重叠 / systemd 与手工各起一个 /
    # 主备机挂同一个库）时，两边都会注册同一批定时任务 → 同一时刻重复备份。
    # 只有抢到租约的实例才注册任务；单实例场景总是抢到，零行为变化。
    from core import lease as _lease_mod
    _lease_owner = _lease_mod.owner_id()
    try:
        _lk = _lease_mod.acquire(owner=_lease_owner)
    except Exception as _exc:  # noqa: BLE001
        _lk = {"acquired": True,
               "reason": "租约模块不可用，按原样启动: %s" % _exc}
    if not _lk.get("acquired"):
        _logger.warning(
            "调度器进入 standby：%s（持有者 %s，剩余 %ss）；本实例不注册定时任务，"
            "每 30s 重试接管", _lk.get("reason"), _lk.get("holder"),
            _lk.get("expires_in"))
        _start_lease_standby()
        return _scheduler
    _logger.info("调度器已获取单实例租约（%s）", _lk.get("reason"))
    _start_lease_heartbeat(_scheduler, _lease_owner)
    _startup_cleanup()
    for task in models.list_tasks(enabled=True):
        _register(_scheduler, task)
    for st in models.list_sync_tasks(enabled=True):
        # 实时同步（Flink CDC）不通过 APScheduler 批跑，由外部 Flink 集群执行
        if st.get("sync_mode") == "realtime":
            continue
        _register(_scheduler, st, prefix="sync")
    _register_runtime_heartbeat(_scheduler)
    _register_inspection(_scheduler)
    _register_lifecycle(_scheduler)
    _register_clone_expire(_scheduler)
    _register_ai_alert(_scheduler)
    _register_agent_upgrade(_scheduler)
    _register_silog(_scheduler)
    _register_stage_janitor(_scheduler)
    _register_drill_schedule(_scheduler)
    _register_restore_verify(_scheduler)
    _register_data_compare(_scheduler)
    _register_synthesize(_scheduler)
    _register_gfs(_scheduler)
    _register_ferry(_scheduler)
    _register_remote_pull(_scheduler)
    _register_cleanup(_scheduler)
    _register_immutable_check(_scheduler)
    _register_chunk_store_gc(_scheduler)
    _register_rt_backup(_scheduler)
    _register_dr_monitor(_scheduler)
    _register_dr_inspection(_scheduler)
    _register_file_sync(_scheduler)
    _register_netdev_backup(_scheduler)
    _register_ai_plans(_scheduler)
    _register_integration(_scheduler)
    _scheduler.start()
    _ensure_queue_worker()
    # 实时同步任务自动恢复（重启前处于 running 的实时任务重新拉起）
    _resume_realtime_sync_tasks()
    _logger.info("调度器已启动，已注册 %d 个任务", len(_scheduler.get_jobs()))
    return _scheduler


# reload 并发保护：批量建任务/批量删除时，每个请求都会触发一次 reload。
# 原始实现「遍历 job 快照 → 逐个 remove」在并发下必然撞车（另一线程已删掉同一 job
# → JobLookupError → HTTP 500）。这里用「序号 + 执行锁」做请求合并：真正执行一次
# 全量重建即可满足排队中的其它请求，既消除竞态，又避免 N 次全量重建的开销。
_reload_lock = threading.Lock()
_reload_exec_lock = threading.Lock()
_reload_seq = 0
_reload_done = 0


def reload_scheduler():
    global _scheduler, _reload_seq, _reload_done
    if _scheduler is None:
        return start_scheduler()
    with _reload_lock:
        _reload_seq += 1
        mine = _reload_seq
    with _reload_exec_lock:
        with _reload_lock:
            if mine <= _reload_done:
                return _scheduler   # 排队期间已被他人重建，且那次重建已覆盖我的变更
            seq_at_start = _reload_seq
        try:
            _reload_scheduler_locked()
        finally:
            with _reload_lock:
                _reload_done = max(_reload_done, seq_at_start)
        return _scheduler


def _reload_scheduler_locked():
    global _scheduler
    for j in list(_scheduler.get_jobs()):
        # 不重启 Supervisor：保留其主循环 tick job，仅重载常规与 3 个 RT 周期任务
        if j.id == _RT_SUPERVISOR_TICK_ID:
            continue
        try:
            _scheduler.remove_job(j.id)
        except Exception:
            pass  # 并发下可能已被其它 reload 删除，忽略即可
    for task in models.list_tasks(enabled=True):
        _register(_scheduler, task)
    for st in models.list_sync_tasks(enabled=True):
        # 实时同步（Flink CDC）不通过 APScheduler 批跑，由外部 Flink 集群执行
        if st.get("sync_mode") == "realtime":
            continue
        _register(_scheduler, st, prefix="sync")
    _register_runtime_heartbeat(_scheduler)
    _register_inspection(_scheduler)
    _register_lifecycle(_scheduler)
    _register_clone_expire(_scheduler)
    _register_ai_alert(_scheduler)
    _register_agent_upgrade(_scheduler)
    _register_silog(_scheduler)
    _register_stage_janitor(_scheduler)
    _register_drill_schedule(_scheduler)
    _register_restore_verify(_scheduler)
    _register_data_compare(_scheduler)
    _register_synthesize(_scheduler)
    # gfs / 摆渡 / 保留清理此前只在首次启动时注册，重载后会被静默丢弃——
    # 这里补齐，保证 reload_scheduler 后各周期 job 依然存在。
    _register_gfs(_scheduler)
    _register_ferry(_scheduler)
    _register_remote_pull(_scheduler)
    _register_cleanup(_scheduler)
    _register_immutable_check(_scheduler)
    _register_chunk_store_gc(_scheduler)
    _register_dr_monitor(_scheduler)
    _register_dr_inspection(_scheduler)
    _register_file_sync(_scheduler)
    _register_netdev_backup(_scheduler)
    _register_ai_plans(_scheduler)
    _register_integration(_scheduler)
    # RT 周期任务幂等重注册；Supervisor 主循环 tick 已保留，不重启守护
    if config.RT_BACKUP_ENABLED:
        _register_rt_periodic_jobs(_scheduler)
    # standby 实例（租约被别的实例持有）创建的 scheduler 从未 start()：
    # 接管租约后重新注册 job 时必须一并启动，否则 job 停在 pending、
    # 所有定时备份永远不触发（且 pending job 无 next_run_time）。
    if not _scheduler.running:
        _scheduler.start()
        _logger.warning("调度器此前处于 standby（未启动），本次重载已接管并启动")
    _logger.info("调度器已重载，当前 %d 个任务", len(_scheduler.get_jobs()))


def _resume_realtime_sync_tasks() -> None:
    """自动恢复实时同步任务（2026-11-04 用户反馈：实时同步应常驻运行）。

    实时任务不进 APScheduler（见上方 skip），进程内 runner 注册表随服务
    重启丢失——重启后任务永远停在"已停止"，必须手动点运行。这里按
    last_status=="running"（服务停止时仍在运行的标记）自动恢复线程；
    手动停止的任务已标记 stopped，不会被误恢复。
    """
    try:
        from core.sync.realtime_runners import is_running, start_runner
        from core.sync.engine import run_sync_task
    except Exception:
        return
    resumed = []
    for st in models.list_sync_tasks(enabled=True):
        if st.get("sync_mode") != "realtime":
            continue
        if st.get("last_status") != "running":
            continue
        tid = st["id"]
        if is_running(tid):
            continue
        if start_runner(tid, run_sync_task, tid):
            models.update_sync_task(tid, {
                "message": "服务重启后自动恢复实时同步",
                "updated_at": db.now_iso(),
            })
            resumed.append(tid)
    if resumed:
        _logger.info("实时同步任务已自动恢复: %s", resumed)


def stop_scheduler():
    global _scheduler
    if _scheduler:
        try:
            from core import rt_backup
            rt_backup.stop()
        except Exception:
            _logger.warning("[rt] 停止 RtSupervisor 异常（忽略）")
        _scheduler.shutdown(wait=False)
        _scheduler = None
    # 主动释放租约：让备实例/重启后的新进程立即可接管，不必等 TTL 过期
    try:
        from core import lease as _lease_mod
        _lease_mod.release(owner=_lease_mod.owner_id())
    except Exception:  # noqa: BLE001
        pass


def scheduler_status() -> dict:
    if _scheduler is None:
        return {"running": False, "jobs": [], "standby": False}
    jobs = []
    for j in _scheduler.get_jobs():
        # APScheduler 3.11：调度器未 start 时（standby 实例）pending job 没有
        # next_run_time 属性（只在 __slots__ 里声明，未赋值），直接取会抛
        # AttributeError 让 /api/scheduler 500。
        nxt_dt = getattr(j, "next_run_time", None)
        nxt = nxt_dt.isoformat() if nxt_dt else None
        jobs.append({"id": j.id, "next_run": nxt})
    out = {"running": _scheduler.running, "jobs": jobs,
           "standby": not _scheduler.running}
    # 透出租约持有者，便于识别「多实例时谁在跑定时任务」
    try:
        from core import lease as _lease_mod
        st = _lease_mod.status() if hasattr(_lease_mod, "status") else {}
        if isinstance(st, dict) and st:
            out["lease"] = {"owner": st.get("owner"),
                            "self": st.get("self"),
                            "active": st.get("active"),
                            "expires_in": st.get("expires_in")}
    except Exception:  # noqa: BLE001
        pass
    return out
