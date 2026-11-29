# -*- coding: utf-8 -*-
"""流式直采：把备份传输流**边收边切块**写入去重仓库（2026-11-27）。

为什么需要
----------
旧链路是"备份完再搬运"：远端先把产物落成完整文件（甚至在自己磁盘上留一份
暂存），平台拉回本地落盘，再由三级复制整文件读一遍推进存储池。大目录/大库
时被备份主机的 /tmp 直接被打满（用户实测反馈），平台也多一轮 IO。

本模块提供「传输即入库」的地基（zbackup 的 `tar c | zbackup backup` 同构）：

    远端命令 stdout ──SSH──► 平台读取 ──FastCDC──► 块仓库 bundle

三个组件：
- ``StreamBridge``：有界队列连接「推模式写」与「拉模式切块」，内存恒定；
- ``TeeWriter``：写本地文件的同时复制一份给池（本地仍留产物时用）；
- ``PoolTee``：消费线程跑 ``backend.ingest_stream``，``finish()`` 失败即抛，
  绝不让"池里没写全"被当成备份成功。

``pool_tee_for_task`` 负责按任务配置解析目标池（extra.pool_target_id →
task.storage_backend → 第一个启用的 dedup 池）。
"""
import os
import queue
import threading
import time


class StreamBridge:
    """SSH 读线程（write）↔ 切块器（read）之间的**背压桥**。

    去重仓库的切块器是拉模式（read），SSH 通道是推模式（write callback）。
    有界队列在两者之间形成背压：队列满时 write 阻塞，内存峰值恒定在
    「队列上限 × 单次块大小」，与产物总大小无关。
    """

    def __init__(self, max_chunks: int = 64):
        self._queue = queue
        self._q = queue.Queue(maxsize=max(2, int(max_chunks)))
        self._buf = b""
        self._eof = threading.Event()
        self._exc = None

    def write(self, data) -> int:
        if not data:
            return 0
        data = bytes(data)
        while True:
            try:
                self._q.put(data, timeout=1.0)
                return len(data)
            except Exception:            # QueueFull / 关闭竞态
                if self._eof.is_set():
                    return 0
                continue

    def close(self):
        self._eof.set()

    def abort(self, exc=None):
        self._exc = exc if isinstance(exc, BaseException) else RuntimeError(str(exc))
        self._eof.set()

    def read(self, n: int = -1) -> bytes:
        if not n or n < 0:
            n = 64 * 1024
        while len(self._buf) < n:
            if self._exc is not None and self._q.empty():
                raise self._exc
            try:
                item = self._q.get(timeout=0.5)
            except self._queue.Empty:
                if self._eof.is_set():
                    if self._q.empty():
                        if self._exc is not None:
                            raise self._exc
                        break
                continue
            if item is None:
                break
            self._buf += item
        out, self._buf = self._buf[:n], self._buf[n:]
        return out


class TeeWriter:
    """写主文件的同时复制一份给副写入器（流式入库用）。"""

    def __init__(self, primary, secondary):
        self.primary = primary
        self.secondary = secondary

    def write(self, data) -> int:
        n = self.primary.write(data)
        if self.secondary is not None:
            self.secondary.write(data)
        return n

    def flush(self):
        try:
            self.primary.flush()
        except Exception:
            pass


class PoolTee:
    """把传输流**同时**喂给去重仓库：边收边切块入库，不留完整中间文件。

    用法：作为 ``tee_writer`` 交给 SSH 落盘函数，传输结束后 ``finish()``
    拿到快照（失败会抛错）。``pool_target_id`` / ``pool_target_name`` 供上层
    写入 backup_records.remote_copies（恢复时据此从池回取）。
    """

    def __init__(self, backend, object_key: str, logger=None,
                 resume: bool = False, snap_id: str = None):
        self.backend = backend
        self.object_key = object_key
        # 任务级流式互斥（由 pool_tee_for_task 注入；finish/abort 释放）
        self._run_lock = None
        # 断点续传：复用同一个 snap_id 并向其追加块（块边界由调用方对齐）
        self.resume = bool(resume)
        self.snap_id = snap_id
        self.bridge = StreamBridge()
        self.snap = None
        self.error = None
        self.pool_target_id = None
        self.pool_target_name = ""
        self._log = logger
        self._th = threading.Thread(target=self._consume, name="pool-ingest", daemon=True)
        self._th.start()

    def _consume(self):
        try:
            self.snap = self.backend.ingest_stream(
                self.bridge, self.object_key, snap_id=self.snap_id,
                resume=self.resume)
        except BaseException as exc:            # noqa: BLE001
            self.error = exc if isinstance(exc, BaseException) else RuntimeError(str(exc))
            try:
                self.bridge.abort(self.error)
            except Exception:
                pass
        finally:
            self.bridge.close()

    def write(self, data) -> int:
        if self.error is not None:
            raise self.error
        return self.bridge.write(data)

    def _release_run_lock(self):
        """释放任务级流式锁（幂等）。"""
        ctx = getattr(self, "_run_lock", None)
        if ctx is not None:
            self._run_lock = None
            try:
                ctx.__exit__(None, None, None)
            except Exception:
                pass

    def finish(self, timeout: float = 1800):
        """停止喂数据、等待入库完成；入库失败则抛出（备份判失败）。"""
        try:
            self.bridge.close()
            self._th.join(timeout)
            if self.error is not None:
                raise self.error
            if self.snap is None:
                raise RuntimeError("去重池入库未完成（超时）")
            return self.snap
        finally:
            self._release_run_lock()

    def abort(self, exc=None, join_timeout: float = 5.0):
        """中止传输并**等消费线程收尾**：否则线程会把队列残留继续入库，
        断点状态在调用方读完之后还会前进 → 续传 offset 与快照不一致（实测重复一块）。"""
        self.bridge.abort(exc or RuntimeError("传输中止"))
        try:
            self._th.join(join_timeout)
        except Exception:
            pass
        self._release_run_lock()


def stream_enabled(extra: dict) -> bool:
    """任务是否开启了流式直采（extra_options.stream_to_pool）。"""
    raw = (extra or {}).get("stream_to_pool")
    return str(raw).strip().lower() in ("1", "true", "on", "yes")


def resolve_pool_target(task: dict, extra: dict, logger=None):
    """解析直采目标池：extra.pool_target_id → task.storage_backend →
    第一个启用的 dedup 池。返回 (backend, name, target_id) 或 (None, "", None)。"""
    try:
        from core import db
        from core.storage_backends import get_backend
        row = None
        tid = (extra or {}).get("pool_target_id")
        if tid not in (None, "", 0, "0"):
            row = db.query_one("SELECT * FROM storage_targets WHERE id=?", (int(tid),))
        if not row:
            sb = str((task or {}).get("storage_backend") or "").strip()
            if sb.isdigit():
                row = db.query_one(
                    "SELECT * FROM storage_targets WHERE id=? AND type='dedup'",
                    (int(sb),))
            elif sb:
                row = db.query_one(
                    "SELECT * FROM storage_targets WHERE type='dedup'"
                    " AND (name=? OR endpoint=?)", (sb, sb))
        if not row:
            row = db.query_one(
                "SELECT * FROM storage_targets WHERE type='dedup' AND enabled=1"
                " ORDER BY id LIMIT 1")
        if not row or (row.get("type") or "") != "dedup":
            return None, "", None
        target = dict(row)
        if target.get("secret_key"):
            target["secret_key"] = db.decrypt_secret(target["secret_key"])
        return (get_backend("dedup", target, logger),
                target.get("name") or "", target.get("id"))
    except Exception as exc:      # noqa: BLE001
        if logger:
            logger.warning("[stream-pool] 解析去重池失败（本次仅落本地）: %s",
                           str(exc) or type(exc).__name__)
        return None, "", None


def build_object_key(task: dict, key_hint: str) -> str:
    """池内对象名：task<id>/<时间戳>_<名字规整>，避免 .tmp_a1b2 这类随机名。"""
    base = os.path.basename(key_hint or "artifact")
    if base.startswith(".tmp_"):
        base = "%s_%s" % (time.strftime("%Y%m%d_%H%M%S"),
                          ((task or {}).get("name") or "artifact")[:24])
    base = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in base)
    return "task%s/%s" % ((task or {}).get("id") or "x", base)


def pool_tee_for_task(task: dict, extra: dict, key_hint: str, logger=None,
                      resume: bool = False, snap_id: str = None):
    """按任务配置创建 PoolTee。未开启/无可用池时返回 (None, "")。"""
    if not stream_enabled(extra):
        return None, ""
    backend, name, tid = resolve_pool_target(task, extra, logger)
    if backend is None:
        if logger:
            logger.warning(
                "[%s] 已开启流式直采，但没有可用的去重池（存储管理里需存在"
                "「内容寻址去重仓库」目标）→ 本次仅落本地产物",
                (task or {}).get("name") or "")
        return None, ""
    key = build_object_key(task, key_hint)
    # 任务级流式互斥：同一任务并发运行会互相覆盖断点状态 → 续传 offset 错乱
    # （表现为"备份成功但数据不对"，属静默数据损坏）。入口统一在这里加锁，
    # 所有流式通道（文件/OS/DB/物理/对象存储）自动受保护。
    _lock_ctx = None
    if (task or {}).get("id") not in (None, 0, "0"):
        try:
            from core import stream_resume as _sres
            _lock_ctx = _sres.run_lock(task, "full")
            _lock_ctx.__enter__()
        except Exception as exc:      # noqa: BLE001
            if logger:
                logger.warning("[stream-pool] 任务流式锁获取失败: %s", exc)
            raise
    try:
        tee = PoolTee(backend, key, logger, resume=resume, snap_id=snap_id)
        tee._run_lock = _lock_ctx
    except Exception as exc:      # noqa: BLE001
        if _lock_ctx is not None:
            try:
                _lock_ctx.__exit__(None, None, None)
            except Exception:
                pass
        if logger:
            logger.warning("[stream-pool] 直采初始化失败，回退仅落本地: %s", exc)
        return None, ""
    tee.pool_target_id = tid
    tee.pool_target_name = name
    if logger:
        logger.info(
            "[%s] 流式直采已启用 → 去重池「%s」：传输同时切块入库，"
            "被备份主机零暂存、平台不留中间大文件",
            (task or {}).get("name") or "", name)
    return tee, name


def snapshot_pool_copy(tee, digest: str = "") -> dict:
    """把 PoolTee 的结果整理成 backup_records.remote_copies 条目。"""
    snap = getattr(tee, "snap", None) or {}
    files = snap.get("files") or [{}]
    return {
        "target_id": getattr(tee, "pool_target_id", None),
        "target_name": getattr(tee, "pool_target_name", "") or "",
        "object_key": getattr(tee, "object_key", "") or "",
        "snapshot_id": snap.get("id"),
        "logical_bytes": int(snap.get("logical_bytes") or 0),
        "new_bytes": int(snap.get("new_bytes") or 0),
        "sha256": files[0].get("sha256") or digest or "",
    }
