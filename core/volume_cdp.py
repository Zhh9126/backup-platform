# -*- coding: utf-8 -*-
"""卷级持续数据保护（Volume-level CDP，对标鼎甲 4.2「卷级持续保护」）。

能力：对**整卷**（块设备 /dev/loopN、/dev/sdX 或磁盘镜像文件）持续捕获，
按固定周期生成恢复点，可恢复到**任意恢复点时间**。

实现方式（诚实说明，不冒充 IO 拦截式 CDP）：
- 真正的「IO 拦截式 CDP」需要内核过滤驱动（鼎甲在客户端装 minifilter/DM 驱动），
  在写 IO 落盘前旁路一份日志，能做到秒级甚至 IO 级 RPO；
- 本模块走**CDC 差分快照式**：每周期读一遍卷，按内容定义分块比对上一恢复点，
  只把变化块写入内容寻址库（复用 ``core.chunk_store``），恢复点 = 该周期的
  完整块清单。RPO = 捕获周期（默认 60s，最小 5s），存储放大 = 变化块。
- 因此：能力对用户等价（卷级 + 持续 + 任意恢复点 + 空间只存增量），
  但 RPO 与"能否捕获周期内被覆盖的历史"不同 —— 这一点在页面/接口里明确标注。

为什么不做 IO 拦截：需要内核态驱动 + 与具体 OS/文件系统绑定，无法在
Python 层"严谨实现并验证"；用差分快照能真实验证（本机 loop 设备/镜像文件）。
"""
import json
import logging
import os
import shlex
import threading
import time
from typing import Dict, List, Optional

import config
from core import block_backup, chunk_store, db

logger = logging.getLogger(__name__)

MIN_INTERVAL = 5
DEFAULT_INTERVAL = 60
MIN_KEEP = 2
DEFAULT_KEEP = 48
# 同卷捕获互斥：**默认不等待**。
# 现场（2026-12-03）：周期线程正在跑整卷捕获（大卷几十分钟），用户点「立即抓点」
# 走异步线程去抢同一把锁，白等 600s 后抛「该卷正在捕获中」判失败——纯属自找失败。
# 现在撞锁立即返回「跳过」，由调用方按跳过处理（不记失败、不把状态刷成 error）。
CAP_LOCK_TIMEOUT = 600          # 历史常量，保留兼容
DEFAULT_LOCK_WAIT = 0.0         # 默认不等待


class CaptureBusy(RuntimeError):
    """同一卷已有捕获在跑（周期任务或手动抓点）。"""

    def __init__(self, vid, info: dict = None):
        self.vid = int(vid)
        self.info = dict(info or {})
        self.hint = self.info.get("hint") or "上一轮尚未结束"
        super().__init__("该卷正在捕获中（同卷串行）：%s" % self.hint)


#: 当前持有捕获锁的卷 → {started_at, at(最后进度时间), where}
_CAP_STATE: Dict[int, dict] = {}
#: IO 级模式的兜底 chunk（正常取 thin 池实测值）
DEFAULT_CHUNK_IO = 65536

_WORKERS: Dict[int, threading.Event] = {}
_LOCK = threading.Lock()
# 同一卷的捕获必须串行：后台线程与「立即抓一个恢复点」并发时，两者会读到同一个
# 上一恢复点、算出同一个 seq，落库后时间轴出现重复编号 / 丢中间点。
_CAP_LOCKS: Dict[int, threading.Lock] = {}


def _cap_lock(vid: int) -> threading.Lock:
    with _LOCK:
        lk = _CAP_LOCKS.get(int(vid))
        if lk is None:
            lk = threading.Lock()
            _CAP_LOCKS[int(vid)] = lk
        return lk


# --------------------------------------------------------------------------- 台账
def _ensure_table() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS volume_cdp_volumes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        source TEXT NOT NULL,
        interval_sec INTEGER DEFAULT 60,
        keep_points INTEGER DEFAULT 48,
        store_root TEXT,
        status TEXT DEFAULT 'stopped',
        last_point_at TEXT,
        last_message TEXT,
        total_bytes INTEGER DEFAULT 0,
        created_at TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS volume_cdp_points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        volume_id INTEGER NOT NULL,
        seq INTEGER DEFAULT 0,
        manifest_id TEXT,
        size_bytes INTEGER DEFAULT 0,
        changed_blocks INTEGER DEFAULT 0,
        new_blocks INTEGER DEFAULT 0,
        reused_blocks INTEGER DEFAULT 0,
        captured_at TEXT,
        elapsed_sec REAL,
        message TEXT
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_vcdp_point_vol "
               "ON volume_cdp_points(volume_id, id)")
    # 2026-11-28：卷级保护此前只能保护**平台本机**的卷（source 走 abspath +
    # os.path.exists），无法保护其他机器的卷。新增 host 列：
    #   host = ''            → 平台本机卷（旧行为，零回归）
    #   host = 'user@ip:22'  → 纳管主机的远端卷（SSH 零 Agent 读取）
    try:
        db.execute("ALTER TABLE volume_cdp_volumes ADD COLUMN host TEXT DEFAULT ''")
    except Exception:  # noqa: BLE001 - 列已存在
        pass
    try:
        db.execute("ALTER TABLE volume_cdp_volumes ADD COLUMN snapshot_mode "
                   "TEXT DEFAULT 'auto'")
    except Exception:  # noqa: BLE001 - 列已存在
        pass
    # 2026-11-29：新增捕获模式
    #   cdc     = 周期整卷读取 + 内容分块去重（默认，零内核依赖）
    #   io_thin = dm-thin 快照 + thin_delta 块差异（秒级 RPO，需 thin LV + Agent）
    try:
        db.execute("ALTER TABLE volume_cdp_volumes ADD COLUMN capture_mode "
                   "TEXT DEFAULT 'cdc'")
    except Exception:  # noqa: BLE001 - 列已存在
        pass
    try:
        db.execute("ALTER TABLE volume_cdp_volumes ADD COLUMN io_pool "
                   "TEXT DEFAULT ''")
    except Exception:  # noqa: BLE001 - 列已存在
        pass
    # 2026-12-02：捕获失败原因单独留存（last_message 会被下一次成功覆盖，
    # 用户反馈"报错了但看不到详细日志"）。
    try:
        db.execute("ALTER TABLE volume_cdp_volumes ADD COLUMN last_error "
                   "TEXT DEFAULT ''")
    except Exception:  # noqa: BLE001 - 列已存在
        pass
    # 2026-12-02：本次捕获的操作日志文件（页面「日志」按钮直接读它）
    try:
        db.execute("ALTER TABLE volume_cdp_volumes ADD COLUMN log_path "
                   "TEXT DEFAULT ''")
    except Exception:  # noqa: BLE001 - 列已存在
        pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _is_block_device(path: str) -> bool:
    import stat as _stat
    try:
        return _stat.S_ISBLK(os.stat(path).st_mode)
    except OSError:
        return False


# --------------------------------------------------------------------------- 卷注册
def _store_root(volume: dict) -> str:
    return (volume.get("store_root")
            or os.path.join(config.BACKUP_ROOT, "cdpstore"))


def _probe_remote_volume(host: str, path: str) -> tuple:
    """远端卷校验：返回 (路径, 是否块设备)。

    零安装：只用目标机自带的 `stat`，不装任何客户端/Agent。
    注意**不能**用 os.path.* —— 那是平台本机的视角，远端路径必须在目标机校验。
    """
    from core.engines.file import _get_ssh_client
    p = str(path or "").strip()
    if not p:
        raise ValueError("远端卷路径不能为空")
    client = _get_ssh_client_like(host)[0]
    try:
        # LC_ALL=C：中文 locale 下 `stat -c %F` 会输出「普通文件/块特殊文件」，
        # 英文判断会漏（2026-11-28 真机命中），这里强制英文并对中文兜底。
        # 2026-12-02：统一走 _remote_run —— Agent 通道的客户端没有
        # exec_command，直接调会在"Agent 已安装"的主机上必失败。
        _rc, out, err = _remote_run(
            client,
            "if [ -e {0} ]; then LC_ALL=C stat -Lc '%F|%s' {0}; "
            "else echo MISSING; fi".format(shlex.quote(p)), timeout=30)
        txt = (out + err).strip()
    except Exception as ex:  # noqa: BLE001
        raise ValueError("连接目标主机 %s 失败: %s" % (host, str(ex)[:150]))
    # 注意：这里**不能** close —— client 来自进程级连接池（共享），
    # 关掉会让其它线程随后的 exec_command 报 'NoneType' ... 'open_session'。
    if "MISSING" in txt:
        raise ValueError("目标主机 %s 上不存在该路径: %s" % (host, p))
    kind = (txt.split("|")[0] or "").strip()
    # 英文（LC_ALL=C）与中文 locale 双兜底
    if ("block special file" in kind) or ("块" in kind):
        return p, True
    if ("regular" in kind) or ("普通文件" in kind) or ("常规" in kind):
        return p, False
    raise ValueError("目标主机 %s 上 %s 不是块设备/镜像文件（%s）"
                     % (host, p, kind[:40]))


def register(name: str, source: str, interval_sec: int = DEFAULT_INTERVAL,
             keep_points: int = 48, store_root: str = "",
             host: str = "", snapshot_mode: str = "auto",
             capture_mode: str = "cdc") -> dict:
    """登记要保护的卷。

    host 为空 = 平台本机卷（旧行为）；host 非空 = 纳管主机的远端卷（SSH 零
    Agent 读取，支持块设备与镜像文件）。远端卷此前完全不支持，只能保护平台
    自己的盘（2026-11-28 用户指出的缺陷）。
    """
    _ensure_table()
    host = str(host or "").strip()
    raw_src = str(source or "").strip()
    if host:
        src, _is_blk = _probe_remote_volume(host, raw_src)
    else:
        src = os.path.abspath(os.path.expanduser(raw_src))
        if not src or not os.path.exists(src):
            raise ValueError("卷不存在: %s" % (raw_src or "(空)"))
        if not (_is_block_device(src) or os.path.isfile(src)):
            raise ValueError("只支持块设备或磁盘镜像文件: %s" % src)
    # 注意：不能用 `or DEFAULT` 兜底 —— 0 是合法输入（要显式夹到下限），
    # `0 or 48` 会把它当"未填"放过，与「下限夹取」的语义冲突。
    # IO 级模式（dm-thin 快照 + thin_delta）周期可到 1 秒；CDC 模式最小 5 秒
    _mode = str(capture_mode or "cdc").strip().lower()
    if _mode not in ("cdc", "io_thin"):
        raise ValueError("capture_mode 只能是 cdc / io_thin")
    _min_iv = 1 if _mode == "io_thin" else MIN_INTERVAL
    try:
        iv = max(_min_iv, int(interval_sec))
    except (TypeError, ValueError):
        iv = (1 if _mode == "io_thin" else DEFAULT_INTERVAL)
    try:
        keep = max(MIN_KEEP, int(keep_points))
    except (TypeError, ValueError):
        keep = DEFAULT_KEEP
    vm = str(name or "").strip() or os.path.basename(src)
    root = store_root or os.path.join(config.BACKUP_ROOT, "cdpstore")
    os.makedirs(root, exist_ok=True)
    # 注册即预检：把「快照方案 + 首轮传输量」算清楚，返回给前端提示
    _pf = {}
    try:
        _pf = preflight(host, src, snapshot_mode)
    except Exception:  # noqa: BLE001 - 预检失败不影响注册
        _pf = {}
    _io_pool = ""
    if _mode == "io_thin":
        # 注册时就把 thin 条件查清楚：不满足直接拒绝，避免"开了保护却从不产生恢复点"
        from core import volume_cdp_io as _io
        _p = _io.probe_thin(host, src)
        if not _p.get("ok"):
            raise ValueError("IO 级 CDP 不可用：%s" % (_p.get("reason") or "未知原因"))
        _io_pool = _p.get("pool") or ""
        _pf = dict(_pf or {})
        _pf.update({"effective_mode": "io_thin", "io_thin": _p,
                    "plan": "IO 级：%s" % _p.get("reason", "")})
    vid = db.execute(
        "INSERT INTO volume_cdp_volumes(name,source,host,snapshot_mode,"
        "capture_mode,io_pool,interval_sec,keep_points,store_root,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (vm, src, host, str(snapshot_mode or "auto"), _mode, _io_pool, iv, keep,
         root, "stopped", _now()))
    _vol = get_volume(int(vid)) or {}
    if _pf:
        # 把预检结论随注册结果返回，前端可直接提示「快照方案 / 首轮传输量」
        _vol["preflight"] = _pf
        _vol["snapshot_effective"] = _pf.get("effective_mode")
    return _vol


def get_volume(vid: int) -> Optional[dict]:
    _ensure_table()
    row = db.query_one("SELECT * FROM volume_cdp_volumes WHERE id=?", (int(vid),))
    return dict(row) if row else None


def list_volumes() -> List[dict]:
    _ensure_table()
    rows = [dict(r) for r in db.query(
        "SELECT * FROM volume_cdp_volumes ORDER BY id DESC")]
    for r in rows:
        r["points"] = int((db.query_one(
            "SELECT COUNT(*) n FROM volume_cdp_points WHERE volume_id=?",
            (int(r["id"]),)) or {}).get("n") or 0)
        r["running"] = int(r["id"]) in _WORKERS
        r["capturing"] = is_capturing(int(r["id"]))
    return rows


def delete_volume(vid: int) -> dict:
    _ensure_table()
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    stop(vid)
    db.execute("DELETE FROM volume_cdp_points WHERE volume_id=?", (int(vid),))
    db.execute("DELETE FROM volume_cdp_volumes WHERE id=?", (int(vid),))
    return {"deleted": int(vid), "name": vol.get("name")}


# --------------------------------------------------------------------------- 捕获
def capture_once(vid: int, progress_cb=None, wait: float = None,
                 where: str = "") -> dict:
    """捕获一个恢复点：按 CDC 分块入库，并与上一恢复点比对出变化块。

    同一卷的捕获串行执行（后台周期线程与「立即抓一个恢复点」并发时，
    两者会算出同一个 seq，时间轴出现重复编号）。
    """
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    if str(vol.get("capture_mode") or "cdc") == "io_thin":
        # IO 级：thin 快照本身保证一致性，无需 CDC 的整卷读取与并发锁
        return _capture_io_thin(vol)
    lock = _cap_lock(int(vid))
    if wait is None:
        wait = float(getattr(config, "VCDP_LOCK_WAIT_SEC", DEFAULT_LOCK_WAIT) or 0)
    if not lock.acquire(timeout=max(0.0, float(wait))):
        with _LOCK:
            st = dict(_CAP_STATE.get(int(vid)) or {})
        hint = "上一轮尚未结束"
        if st.get("started_at"):
            hint = "上一轮已运行 %d 分钟（%s），本轮直接跳过，等它跑完下一轮自然会补上" % (
                max(1, int((time.time() - st["started_at"]) / 60)),
                st.get("where") or "周期/手动捕获")
        raise CaptureBusy(vid, {"hint": hint, "started_at": st.get("started_at")})

    def _track(n):
        with _LOCK:
            s = _CAP_STATE.get(int(vid))
            if s is not None:
                s["at"] = time.time()
        if progress_cb:
            progress_cb(n)

    try:
        with _LOCK:
            _CAP_STATE[int(vid)] = {"started_at": time.time(), "at": time.time(),
                                    "where": where or "捕获"}
        return _capture_locked(vol, progress_cb=_track)
    finally:
        with _LOCK:
            _CAP_STATE.pop(int(vid), None)
        lock.release()


#: 正在后台捕获的卷（前端据此显示「捕获中」，不再靠请求挂住等结果）
_CAPTURING: Dict[int, int] = {}


def is_capturing(vid: int) -> bool:
    with _LOCK:
        return int(vid) in _CAPTURING


def capture_async(vid: int) -> dict:
    """**后台**抓一个恢复点，立即返回。

    2026-12-02 现场根因：`POST /capture` 同步执行整卷读取+分块入库，几百 GB
    的卷要跑几小时，浏览器/反向代理早就超时——用户看到的是「点了没反应，
    最后报错，也没有详细日志」。改为：立刻返回「已开始」，把整趟执行放进
    后台线程，进度写进卷记录（页面轮询可见），失败原因写 last_error + 系统日志。
    """
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    with _LOCK:
        if int(vid) in _CAPTURING:
            return {"accepted": False,
                    "message": "该卷正在捕获中（上一轮尚未结束），完成后再试"}
        _CAPTURING[int(vid)] = int(time.time())

    name = vol.get("name") or vid
    total = int(vol.get("total_bytes") or 0) or probe_size_hint(vol)
    last = {"at": 0.0}

    def _progress(written):
        # 节流：整卷读取每 32MB 回调一次，写库降到每 2 秒最多一次
        now = time.time()
        if now - last["at"] < 2.0:
            return
        last["at"] = now
        pct = ("（%.0f%%）" % (100.0 * written / total)) if total else ""
        try:
            db.execute("UPDATE volume_cdp_volumes SET last_message=? WHERE id=?",
                       ("捕获中：已读取 %s%s" % (_human(int(written)), pct), int(vid)))
        except Exception:                   # noqa: BLE001
            pass
        # 操作日志每 30s 打一行进度：失败时能看到"卡在读到多少字节"
        try:
            from core import oplog
            op = oplog.current()
            if op and now - last.get("log_at", 0.0) >= 30:
                last["log_at"] = now
                op.info("进度：已读取 %s%s", _human(int(written)), pct)
        except Exception:                   # noqa: BLE001
            pass

    def _work():
        from core import oplog
        t0 = time.time()
        op = oplog.OperationLog(kind="vcdp", task_name=str(name),
                                record_id=int(vid))
        log_path = str(op.path)
        try:
            # 日志路径立刻落库：哪怕线程被杀，页面也能找到日志文件
            db.execute("UPDATE volume_cdp_volumes SET log_path=? WHERE id=?",
                       (log_path, int(vid)))
        except Exception:                   # noqa: BLE001
            pass
        token = oplog.attach(op)
        try:
            op.context({"卷": name, "源": vol.get("source"),
                        "保护主机": vol.get("host") or "平台本机",
                        "捕获模式": vol.get("capture_mode") or "cdc",
                        "快照模式": vol.get("snapshot_mode") or "auto",
                        "存储目录": _store_root(vol),
                        "保留恢复点": vol.get("keep_points")})
            op.info("开始捕获：整卷读取 + 内容分块去重入库（大卷耗时较长，进度见卷列表）")
            with op.step("抓取恢复点"):
                res = capture_once(vid, progress_cb=_progress, where="手动抓点")
            db.execute("UPDATE volume_cdp_volumes SET last_error='' WHERE id=?",
                       (int(vid),))
            logger.info("[vcdp] 卷 %s 捕获成功：序号 %s，变化块 %s，耗时 %.1fs",
                        name, res.get("seq"), res.get("changed_blocks"),
                        time.time() - t0)
            op.info("恢复点序号 %s；变化块 %s；新增/复用见恢复点清单；耗时 %.1fs",
                    res.get("seq"), res.get("changed_blocks"), time.time() - t0)
            op.close(status="success",
                     message="恢复点 序号 %s" % res.get("seq"))
            db.add_log("INFO", "volume_cdp",
                       "卷级持续保护：卷 %s 已生成恢复点 序号 %s（变化块 %s，耗时 %.1fs）"
                       % (name, res.get("seq"), res.get("changed_blocks"),
                          time.time() - t0),
                       detail="详细日志: %s" % log_path, log_path=log_path)
        except CaptureBusy as exc:
            # 上一轮（周期捕获/另一次抓点）还没跑完：本轮**跳过**，不算失败，
            # 更不能把卷状态刷成 error（现场就是这样看到"异常"的）。
            logger.info("[vcdp] 卷 %s 手动抓点跳过：%s", name, exc)
            try:
                op.info("本轮已跳过：%s", exc)
                op.close(status="skipped", message=str(exc)[:300])
            except Exception:               # noqa: BLE001
                pass
            try:
                db.execute("UPDATE volume_cdp_volumes SET last_message=? WHERE id=?",
                           ("本轮已跳过：上一轮仍在捕获（%s）" % exc.hint, int(vid)))
            except Exception:               # noqa: BLE001
                pass
        except Exception as exc:            # noqa: BLE001
            msg = (str(exc) or type(exc).__name__)
            logger.error("[vcdp] 卷 %s 手动捕获失败：%s", name, msg, exc_info=True)
            try:
                op.fail("卷级捕获失败：" + msg[:300], exc)
            except Exception:               # noqa: BLE001
                pass
            try:
                db.execute("UPDATE volume_cdp_volumes SET last_message=?, "
                           "last_error=? WHERE id=?",
                           ("捕获失败：%s" % msg[:200], msg[:4000], int(vid)))
            except Exception:               # noqa: BLE001
                pass
            db.add_log("ERROR", "volume_cdp",
                       "卷级持续保护：卷 %s 捕获失败：%s" % (name, msg[:300]),
                       detail=("%s\n\n详细日志: %s" % (msg, log_path))[:4000],
                       log_path=log_path)
        finally:
            try:
                oplog.detach(token)
            except Exception:               # noqa: BLE001
                pass
            with _LOCK:
                _CAPTURING.pop(int(vid), None)

    threading.Thread(target=_work, daemon=True, name="vcdp-capture-%s" % vid).start()
    return {"accepted": True,
            "message": "已开始捕获（后台执行）；完成后恢复点会出现在下方列表"}


def probe_size_hint(vol: dict) -> int:
    """卷大小提示（用于进度百分比）：探不到就返回 0（只显示已读字节）。"""
    try:
        src = str(vol.get("source") or "")
        if vol.get("host"):
            return 0
        if _is_block_device(src):
            return int(block_backup._device_size(src) or 0)
        return int(os.path.getsize(src) or 0)
    except Exception:                       # noqa: BLE001
        return 0


def _ingest_volume(src: str, root: str, progress_cb=None) -> tuple:
    """把卷内容入库，返回 (store_file 结果, manifest, 备注)。

    块设备：先落到稳定临时 raw（同块级备份策略）再分块。
    镜像文件：直接读；若读取期间文件被改写（chunk_store 会校验 size+mtime+inode），
    **退化为「先落稳定副本再入库」**并如实记录备注 —— 否则挂载中的镜像卷
    在有写入时永远抓不到恢复点（旧实现就是直接失败）。
    两种方式拿到的都是「近似时点」快照，不是原子的文件系统冻结，页面已注明。
    """
    tmp = None
    try:
        if _is_block_device(src):
            size = block_backup._device_size(src)
            tmpdir = os.path.join(root, "tmp")
            tmp = block_backup._stage_device(
                src, size, tmpdir if os.path.isdir(tmpdir) else root)
            res = chunk_store.store_file(tmp, store_root=root, progress_cb=progress_cb)
            return res, chunk_store.load_manifest(res["manifest_id"], root), ""
        try:
            res = chunk_store.store_file(src, store_root=root,
                                         progress_cb=progress_cb)
            return res, chunk_store.load_manifest(res["manifest_id"], root), ""
        except ValueError as exc:
            if "发生变化" not in str(exc):
                raise
            # 卷正在被写入：改读一份稳定副本（只有这种情况下才有 2x IO 代价）
            size = os.path.getsize(src)
            tmpdir = os.path.join(root, "tmp")
            tmp = block_backup._stage_device(
                src, size, tmpdir if os.path.isdir(tmpdir) else root)
            res = chunk_store.store_file(tmp, store_root=root,
                                         progress_cb=progress_cb)
            return (res, chunk_store.load_manifest(res["manifest_id"], root),
                    "捕获期间卷有写入，已改用稳定副本入库（快照非原子）")
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ------------------------------------------------------------- 远端卷采集（SSH）
def _host_ip(host_key: str) -> str:
    """从 ``user@ip:port`` / ``ip`` 里取出 IP（CDP 的 host 字段两种形态都可能）。"""
    key = str(host_key or "").strip()
    if "@" in key:
        key = key.rsplit("@", 1)[-1]
    if key.startswith("["):                 # [::1]:22
        return key[1:].split("]", 1)[0]
    return key.split(":", 1)[0].strip()


def _resolve_channel(host: str) -> dict:
    """把 CDP 的 host 字段解析成通道描述符：**Agent 在线优先，其次纳管 SSH**。

    现场 2026-12-02：主机上已装 Agent（不开 SSH），卷级持续保护仍按 SSH 建连
    直接失败；块级整机备份同样被"仅支持本机/代理直连"挡住。这里统一走
    ``agent_hosts`` + ``remote_dump.resolve_ssh_host``，两条通道都能采集。
    """
    from core import remote_dump, agent_hosts
    ip = _host_ip(host)
    if not ip:
        raise ValueError("目标主机为空")
    # 1) Agent：同 IP 的任意库型纳管记录，探活通过即用（CDP 不区库型）
    desc = agent_hosts.best_channel(ip)
    if desc:
        return desc
    # 2) 纳管 SSH 主机（按 IP / host_key 匹配，库型不限）
    try:
        desc = remote_dump.resolve_ssh_host({"host": ip, "db_type": ""})
    except Exception:                       # noqa: BLE001
        desc = None
    if desc:
        return desc
    raise ValueError(
        "目标主机 %s 既没有在线的 Agent，也没有纳管的 SSH 主机。两种处置："
        "①在「Agent 管理」安装并纳管 Agent（免 SSH）；②在「主机管理」纳管 SSH"
        "（root@%s:22）。" % (ip, ip))


#: host → 已建立的通道客户端（CDP 采集会反复用同一条，避免每 60s 重连）
_CLIENTS: Dict[str, object] = {}
_CLIENTS_LOCK = threading.Lock()


def _get_ssh_client_like(host: str):
    """返回 ``(client, close)``；host 为空表示**平台本机**（client=None）。

    兼容三种通道：Agent（无 exec_command，只支持 open_session 流式）、
    纳管 SSH、平台本机。客户端按 host 缓存复用（CDP 每 60s 采一次，
    每次新建连接既慢又会被目标机 sshd 的 MaxStartups 限速拒绝）。

    **close 必须是空操作**：客户端被多个采集/巡检线程共享，提前 close 会让
    其它线程报 ``'NoneType' object has no attribute 'open_session'``
    （现场 2026-12-01 恢复点为 0 的根因）。
    """
    host = str(host or "").strip()
    if not host:
        return None, (lambda: None)
    with _CLIENTS_LOCK:
        c = _CLIENTS.get(host)
        if c is not None:
            try:
                tr = c.get_transport() if hasattr(c, "get_transport") else None
                if tr is not None and not tr.is_active():
                    c = None
            except Exception:               # noqa: BLE001
                c = None
        if c is None:
            desc = _resolve_channel(host)
            from core import remote_dump
            c = remote_dump._connect(desc)
            _CLIENTS[host] = c
        return c, (lambda: None)


def _remote_run(client, cmd: str, timeout: int = 60) -> tuple:
    if client is None:                      # 平台本机卷
        import subprocess as _sp
        try:
            pr = _sp.run(["bash", "-lc", cmd], stdout=_sp.PIPE,
                         stderr=_sp.PIPE, timeout=timeout)
            return (pr.returncode,
                    pr.stdout.decode("utf-8", "replace"),
                    pr.stderr.decode("utf-8", "replace"))
        except _sp.TimeoutExpired:
            return 124, "", "命令超时（%ss）" % timeout
    # 鸭子类型客户端（测试桩/本地适配器）：只有 exec_command，没有 transport
    if not hasattr(client, "get_transport") and hasattr(client, "exec_command"):
        _i, o, e = client.exec_command(cmd, timeout=timeout)
        out = o.read() if hasattr(o, "read") else o
        err = e.read() if hasattr(e, "read") else e
        try:
            rc = o.channel.recv_exit_status()
        except Exception:                   # noqa: BLE001
            rc = 0
        _conv = lambda v: v.decode("utf-8", "replace") \
            if isinstance(v, (bytes, bytearray)) else str(v or "")
        return int(rc or 0), _conv(out), _conv(err)
    # 统一走 file 引擎的流式执行器：它用 get_transport().open_session()，
    # SSH 与 Agent 两种客户端都支持（AgentSSHClient 没有 exec_command）。
    from core.engines.file import _ssh_exec_pipe
    try:
        out, err, rc = _ssh_exec_pipe(client, cmd, timeout=timeout)
    except Exception as exc:                # noqa: BLE001
        raise RuntimeError("命令执行通道失败：%s" % (str(exc) or type(exc).__name__))

    def _txt(v):
        # Agent 通道返回的已经是 str，SSH 通道是 bytes——两种都要能吃
        return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) \
            else str(v or "")

    return int(rc or 0), _txt(out), _txt(err)


# ---------------------------------------------------------------------------
# 远端卷能力探测 + 注册预检（2026-11-28）
#
# 解决"点了开始保护才发现快照建不了/空间不够"：注册前把该问的都问清楚——
# 卷多大、是什么文件系统、能不能做一致性快照、VG/ZFS 空间够不够、
# 首轮要传多少字节。
# ---------------------------------------------------------------------------

_SNAP_OVERHEAD = 0.12      # 普通 LVM 快照建议预留：卷大小的 12%


def _human(n: int) -> str:
    v = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return "%.1f %s" % (v, unit) if unit != "B" else "%d B" % int(v)
        v /= 1024.0
    return "%d B" % int(n or 0)


def probe_volume(host: str, path: str) -> dict:
    """探测远端卷能力（只读，不建快照、不落库）。

    探测项：类型（块设备/镜像文件）、大小、文件系统、LVM（含 dm-thin）、
    ZFS（zvol/数据集）、btrfs，以及**能否创建一致性快照**与其空间需求。
    """
    from core.engines.file import _get_ssh_client

    host = str(host or "").strip()
    path = str(path or "").strip()
    out = {"host": host or "(平台本机)", "path": path, "exists": False,
           "kind": "", "size_bytes": 0, "size_human": "-", "fs_type": "",
           "lvm": {}, "zfs": {}, "btrfs": False,
           "snapshot": {"method": "none", "ok": False, "need_mb": 0,
                        "free_mb": 0, "reason": ""},
           "first_push_bytes": 0, "warnings": []}
    if not path:
        out["warnings"].append("卷路径为空")
        return out
    client = _get_ssh_client(host) if host else None
    try:
        def run(cmd: str, timeout: int = 30) -> tuple:
            if client is None:                     # 平台本机卷
                import subprocess
                p = subprocess.run(["bash", "-lc", cmd], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, timeout=timeout)
                return (p.returncode, p.stdout.decode("utf-8", "replace"),
                        p.stderr.decode("utf-8", "replace"))
            return _remote_run(client, cmd, timeout=timeout)

        q = shlex.quote(path)
        # 1) 存在性 / 类型 / 大小（LC_ALL=C 防中文 locale）
        # 必须 `stat -L`：/dev/mapper/<vg>-<lv> 是符号链接，不解引用会得到
        # "symbolic link|7"（7 = 链接本身长度），把块设备误判成 7 字节文件
        # （2026-11-28 真机踩到）。
        rc, so, _e = run("if [ -e {0} ]; then LC_ALL=C stat -Lc '%F|%s' {0}; "
                         "else echo MISSING; fi".format(q))
        txt = (so or "").strip()
        if "MISSING" in txt or rc != 0:
            out["warnings"].append("目标机上不存在该路径")
            return out
        kind_raw, _, size_s = txt.partition("|")
        out["exists"] = True
        is_blk = ("block special" in kind_raw.lower()) or ("块" in kind_raw)
        out["kind"] = "block" if is_blk else "file"
        try:
            out["size_bytes"] = int((size_s or "0").strip().split()[0])
        except (TypeError, ValueError):
            out["size_bytes"] = 0
        if is_blk and out["size_bytes"] <= 0:
            # 块设备的 `stat -c %s` 恒为 0（不是容量），必须问 blockdev/lsblk
            rc, so, _e = run("blockdev --getsize64 {0} 2>/dev/null || "
                             "lsblk -bno SIZE {0} 2>/dev/null | head -1"
                             .format(q))
            try:
                out["size_bytes"] = int((so or "0").strip().split()[0])
            except (TypeError, ValueError):
                out["size_bytes"] = 0
        # 块设备解析成 /dev/mapper/<name>：/dev/dm-N 与符号链接都能落到 LVM
        dev_path = path
        if is_blk:
            rc, so, _e = run("readlink -f {0} 2>/dev/null".format(q))
            real = (so or "").strip() or path
            rc2, so2, _e = run(
                "dmsetup info -c --noheadings -o name {0} 2>/dev/null | head -1"
                .format(shlex.quote(real)))
            dm_name = (so2 or "").strip()
            if dm_name:
                dev_path = "/dev/mapper/" + dm_name
        out["size_human"] = _human(out["size_bytes"])
        out["first_push_bytes"] = out["size_bytes"]

        # 2) 文件系统（对镜像文件取所在 fs；对块设备取设备 fs）
        rc, so, _e = run("blkid -o value -s TYPE {0} 2>/dev/null | head -1"
                         .format(q))
        out["fs_type"] = (so or "").strip() or ""
        if not out["fs_type"]:
            rc, so, _e = run("LC_ALL=C findmnt -no FSTYPE -T {0} 2>/dev/null "
                             "| head -1".format(q))
            out["fs_type"] = (so or "").strip() or ""

        # 3) LVM（含 dm-thin 判定：segtype=thin 的快照不占空间）
        if is_blk:
            rc, so, _e = run("lvs --noheadings -o vg_name,lv_name,segtype "
                             "--units m {0} 2>/dev/null | head -1"
                             .format(shlex.quote(dev_path)))
            if rc != 0 or not (so or "").strip():
                # 再兜一次：按 dm 名反查 VG/LV（某些发行版路径解析更绕）
                rc, so, _e = run(
                    "lvs --noheadings -o vg_name,lv_name,segtype --units m "
                    "{0} 2>/dev/null | head -1".format(shlex.quote(dev_path)))
            parts = (so or "").split()
            if rc == 0 and len(parts) >= 3:
                vg, lv, seg = parts[0], parts[1], parts[2]
                out["lvm"] = {"vg": vg, "lv": lv, "segtype": seg}
                rc2, so2, _e = run(
                    "vgs --noheadings -o vg_free,vg_size --units m {0} "
                    "2>/dev/null | head -1".format(shlex.quote(vg)))
                p2 = (so2 or "").replace("<", "").split()
                free_mb = size_mb = 0
                if len(p2) >= 2:
                    free_mb = int(float(p2[0].replace("m", "")))
                    size_mb = int(float(p2[1].replace("m", "")))
                need_mb = 0 if "thin" in seg.lower() else int(
                    out["size_bytes"] * _SNAP_OVERHEAD / 1024 / 1024)
                ok = "thin" in seg.lower() or free_mb >= need_mb
                out["snapshot"] = {
                    "method": "thin" if "thin" in seg.lower() else "lvm",
                    "ok": ok, "need_mb": need_mb, "free_mb": free_mb,
                    "reason": ("" if ok else
                               "VG %s 空闲 %d MB < 需要的 %d MB（建议 ≥ 卷的 %d%%）"
                               % (vg, free_mb, need_mb, int(_SNAP_OVERHEAD * 100))),
                    "vg_size_mb": size_mb,
                }
                if "thin" in seg.lower():
                    out["snapshot"]["reason"] = "dm-thin 卷，快照零空间占用"

        # 4) ZFS（zvol：可直接 zfs snapshot；数据集上的文件：不可用）
        if not out["snapshot"]["ok"]:
            rc, so, _e = run("zfs list -H -o name,type -t volume,filesystem "
                             "2>/dev/null | head -30")
            zlines = [l.split() for l in (so or "").splitlines() if l.strip()]
            if zlines:
                if is_blk:
                    # 块设备路径 /dev/zvol/<pool>/<vol>
                    for name, typ in zlines:
                        if typ == "volume" and path.rstrip("/").endswith(
                                "/zvol/" + name):
                            out["zfs"] = {"dataset": name, "type": typ}
                            out["snapshot"] = {
                                "method": "zfs", "ok": True, "need_mb": 0,
                                "free_mb": 0,
                                "reason": "ZFS zvol 快照（写时复制，零预分配）"}
                            break
                else:
                    for name, typ in zlines:
                        if typ == "filesystem" and path.startswith("/" ) \
                                and os.path.dirname(name) != "":
                            rc2, so2, _e = run(
                                "zfs list -H -o mountpoint {0} 2>/dev/null"
                                .format(shlex.quote(name)))
                            mp = (so2 or "").strip()
                            if mp and mp != "-" and path.startswith(mp + "/"):
                                out["zfs"] = {"dataset": name, "type": typ}
                                out["snapshot"] = {
                                    "method": "zfs_coW", "ok": True,
                                    "need_mb": 0, "free_mb": 0,
                                    "reason": "ZFS 文件系统上的镜像，用快照 + "
                                              "reflink 拷贝（写时复制）"}
                                break

        # 5) btrfs：镜像文件所在 fs 是 btrfs → 可用 reflink 拷贝（写时复制）
        if not out["snapshot"]["ok"] and out["kind"] == "file":
            rc, so, _e = run("LC_ALL=C findmnt -no FSTYPE -T {0} 2>/dev/null "
                             "| head -1".format(q))
            if "btrfs" in (so or "").lower():
                out["btrfs"] = True
                out["snapshot"] = {
                    "method": "btrfs_reflink", "ok": True, "need_mb": 0,
                    "free_mb": 0,
                    "reason": "btrfs 上的镜像，用 `cp --reflink=always` 做"
                              "写时复制快照（秒级、几乎零空间）"}

        if not out["snapshot"]["reason"]:
            if out["snapshot"]["method"] == "none":
                out["snapshot"]["reason"] = (
                    "无法创建一致性快照（非 LVM/thin/ZFS-vzol/btrfs），"
                    "将直读原设备——写入期间可能读到撕裂状态")
        if not out["snapshot"]["ok"] and out["snapshot"]["method"] != "none":
            out["warnings"].append(out["snapshot"]["reason"])
        return out
    finally:
        # 连接来自进程级连接池，**不要 close**（见 _get_ssh_client_like 说明）
        pass


def preflight(host: str, source: str, snapshot_mode: str = "auto",
              capture_mode: str = "cdc") -> dict:
    """注册预检：返回可直接展示给用户的结论（不落库、不建快照）。

    ``capture_mode=io_thin`` 时额外探测 dm-thin 条件（thin LV / chunk /
    thin_delta 是否可用），把「IO 级能不能开」在注册前就说清楚。
    """
    probe = probe_volume(host, source)
    _mode_in = str(capture_mode or "cdc").strip().lower()
    io_blocked, io_reason = False, ""
    if _mode_in == "io_thin":
        from core import volume_cdp_io as _io
        io_probe = _io.probe_thin(host, source)
        probe["io_thin"] = io_probe
        probe["snapshot"] = ({"method": "io_thin", "ok": io_probe.get("ok"),
                              "need_mb": 0, "free_mb": io_probe.get("free_mb") or 0,
                              "reason": io_probe.get("reason") or ""})
        if not io_probe.get("ok"):
            io_blocked = True
            io_reason = io_probe.get("reason") or "未知原因"
            probe.setdefault("warnings", []).append(
                "IO 级模式不可用：%s" % io_reason)
    mode = str(snapshot_mode or "auto").strip().lower()
    snap = probe.get("snapshot") or {}
    if io_blocked:
        # IO 级是**硬要求**，不是「可以降级跑」——以前这里写成「降级直读」，
        # 用户以为能开、点提交才报错（2026-12-01 现场反馈），改为直接判不通过。
        plan = "IO 级不可用：%s" % io_reason
        effective = "none"
    elif mode == "none":
        plan = "不建快照（按用户选择直读原设备）"
        effective = "none"
    elif not probe.get("exists"):
        plan = "无法预检（路径不存在）"
        effective = "none"
    elif snap.get("ok"):
        plan = "%s：%s" % (snap.get("method"), snap.get("reason") or "可用")
        effective = snap.get("method")
    else:
        plan = "降级直读：%s" % (snap.get("reason") or "快照不可用")
        effective = "none"
    gb = (probe.get("size_bytes") or 0) / 1024.0 / 1024 / 1024
    warnings = list(probe.get("warnings") or [])
    if io_blocked:
        warnings.append("改用「周期快照（CDC）」即可保护该卷：不要求 dm-thin，"
                        "按周期建一致性快照并传变化块。")
    return {
        "ok": bool(probe.get("exists")) and not io_blocked,
        "blocked": io_blocked,
        "blocking_reason": io_reason if io_blocked else "",
        "capture_mode": _mode_in,
        "probe": probe,
        "effective_mode": effective,
        "plan": plan,
        "first_push_human": _human(probe.get("first_push_bytes") or 0),
        "summary": (
            "卷 %s（%s，%s）· 快照方案：%s · 首轮需传输 %s"
            "（之后仅传变化块）"
            % (probe.get("path") or "-", probe.get("kind") or "-",
               probe.get("size_human") or "-", plan,
               _human(probe.get("first_push_bytes") or 0))),
        "warnings": warnings,
        "big_volume": gb >= 50,
    }


def _remote_snapshot(client, dev: str, probe: dict = None) -> tuple:
    """按探测结果创建一致性快照，返回 (可读路径, 说明, 方法)。

    支持四种后端（都要求目标机已装对应工具，未装则如实降级）：
      - dm-thin：`lvcreate -s -n x -p r vg/lv`（**不加 -L**，快照零预分配）
      - LVM 普通：`lvcreate -s -n x -L <12%>M -p r`（COW 区，需 VG 空闲）
      - ZFS zvol：`zfs snapshot pool/vol@snap` → 读 `/dev/zvol/pool/vol@snap`
      - btrfs 镜像：`cp --reflink=always` 出写时复制副本
    失败一律返回 ("", 原因, method)，由调用方降级直读并在恢复点 note 里写明。
    """
    p = probe or {}
    method = ((p.get("snapshot") or {}).get("method") or "").strip()
    if not method or method == "none":
        return "", "无可用的快照后端，直读原设备", "none"
    name = "aidbm_vcdp_%d" % (int(time.time() * 1000) % 1000000)
    if method in ("thin", "lvm"):
        lv = p.get("lvm") or {}
        vg = lv.get("vg") or ""
        if not vg:
            return "", "缺少 VG 信息，直读原设备", "none"
        if method == "thin":
            cmd = "lvcreate -s -n %s -p r %s 2>&1" % (
                shlex.quote(name), shlex.quote("%s/%s" % (vg, lv.get("lv"))))
        else:
            need = int((p.get("size_bytes") or 0) * _SNAP_OVERHEAD / 1024 / 1024)
            need = max(need, 64)
            cmd = "lvcreate -s -n %s -L %dM -p r %s 2>&1" % (
                shlex.quote(name), need, shlex.quote(dev))
        rc, so, se = _remote_run(client, cmd, timeout=300)
        if rc != 0:
            return "", ("%s 快照创建失败（%s），直读原设备"
                        % (method, (se or so or "").strip()[:120])), "none"
        return "/dev/%s/%s" % (vg, name), "已用 %s 只读快照（一致性视图）" % method, method
    if method == "zfs":
        ds = (p.get("zfs") or {}).get("dataset") or ""
        if not ds:
            return "", "缺少 ZFS 数据集信息，直读原设备", "none"
        rc, so, se = _remote_run(
            client, "zfs snapshot %s 2>&1" % shlex.quote("%s@%s" % (ds, name)),
            timeout=300)
        if rc != 0:
            return "", ("ZFS 快照失败（%s），直读原设备"
                        % (so or se or "").strip()[:120]), "none"
        return ("/dev/zvol/%s@%s" % (ds, name),
                "已用 ZFS zvol 快照（写时复制）", "zfs")
    if method == "btrfs_reflink":
        dst = "/var/tmp/aidbm_vcdp_%s.img" % name
        rc, so, se = _remote_run(
            client, "mkdir -p /var/tmp && cp --reflink=always %s %s 2>&1"
                    % (shlex.quote(dev), shlex.quote(dst)), timeout=1800)
        if rc != 0:
            return "", ("btrfs reflink 失败（%s），直读原设备"
                        % (so or se or "").strip()[:120]), "none"
        return dst, "已用 btrfs reflink 写时复制副本", "btrfs_reflink"
    return "", "未支持的快照后端，直读原设备", "none"


def _remote_drop_snapshot(client, snap: str, method: str = "") -> None:
    """按后端类型清理快照（失败不阻断采集）。"""
    if not snap:
        return
    try:
        if method in ("thin", "lvm"):
            _remote_run(client, "lvremove -f %s >/dev/null 2>&1"
                        % shlex.quote(snap), timeout=120)
        elif method == "zfs":
            base = snap.split("/zvol/")[-1]
            ds, _, tag = base.partition("@")
            if ds and tag:
                _remote_run(client, "zfs destroy %s >/dev/null 2>&1"
                            % shlex.quote("%s@%s" % (ds, tag)), timeout=120)
        elif method == "btrfs_reflink":
            _remote_run(client, "rm -f " + shlex.quote(snap), timeout=120)
    except Exception:  # noqa: BLE001 - 清理失败不阻断采集
        pass


def _remote_pull_to_file(client, dev: str, local: str,
                        timeout: int = 7200) -> int:
    """把远端设备/文件按流拉到本地文件（`dd` 直出，内存恒定）。返回字节数。

    2026-12-02：改走 ``_ssh_exec_pipe_to_file``（SSH 与 Agent 通道通用）。
    旧实现直接 ``client.exec_command`` —— Agent 客户端没有该方法，装了 Agent
    的主机在这种长读通道上必然失败；另外 ``read(8MB)`` 对 paramiko 是"最多
    读 8MB"，大卷读取合批效率低，流式执行器按块落盘更稳。
    """
    from core.engines.file import _ssh_exec_pipe_to_file
    cmd = "dd if=%s bs=8M 2>/dev/null" % shlex.quote(dev)
    res = _ssh_exec_pipe_to_file(client, cmd, local, timeout=timeout,
                                 resume=False, label="CDP 卷读取")
    rc = int(res.get("rc") or 0)
    n = int(res.get("written") or 0)
    if rc not in (0,) and n <= 0:
        raise RuntimeError("远端读取失败（rc=%s）：%s"
                           % (rc, (res.get("err") or "")[:300]))
    return n


def _ingest_remote_volume(vol: dict, root: str, progress_cb=None) -> tuple:
    """远端卷入库：快照 → dd 拉取 → 分块入库。返回 (res, manifest, note)。"""
    from core import oplog
    host = str(vol.get("host") or "").strip()
    src = str(vol.get("source") or "")
    client = _get_ssh_client_like(host)[0]
    op = oplog.current()
    if op:
        op.context({"通道": host, "远端卷": src,
                    "快照模式": str(vol.get("snapshot_mode") or "auto")})
    tmpdir = os.path.join(root, "tmp")
    os.makedirs(tmpdir, exist_ok=True)
    tmp = os.path.join(tmpdir, "vcdp_remote_%s_%s.raw"
                       % (vol.get("id"), int(time.time())))
    snap, notes, method = "", [], "none"
    try:
        mode = str(vol.get("snapshot_mode") or "auto")
        _probe = {}
        if mode != "none":
            # 按探测结果选后端（LVM / dm-thin / ZFS zvol / btrfs reflink）
            try:
                _probe = probe_volume(host, src)
            except Exception as _pe:  # noqa: BLE001 - 探测失败按直读处理
                notes.append("预检失败（%s），直读原设备" % str(_pe)[:80])
            snap, why, method = _remote_snapshot(client, src, _probe)
            notes.append(why)
        if not snap:
            notes.append("直接读原设备（写入期间可能非原子）")
        n = _remote_pull_to_file(client, snap or src, tmp)
        if n <= 0:
            raise RuntimeError("远端卷读取为空（%s）" % (snap or src))
        res = chunk_store.store_file(tmp, store_root=root,
                                     progress_cb=progress_cb)
        return (res, chunk_store.load_manifest(res["manifest_id"], root),
                "；".join(notes))
    finally:
        _remote_drop_snapshot(client, snap, method)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        # 连接来自进程级连接池，**不要 close**（关闭会打断并发使用者）


# ---------------------------------------------------------------------------
# IO 级 CDP（dm-thin 快照 + thin_delta 块差异）—— 秒级 RPO
#
# 与上面 CDC 路径的区别：不读整卷，每个周期只建一个 thin 快照（毫秒级元数据
# 操作）并用 thin_delta 精确取出「两快照之间变化的块」，只传这些块。
# 详细设计见 core/volume_cdp_io.py 头部说明。
# ---------------------------------------------------------------------------
def _io_dir(vol: dict) -> str:
    root = _store_root(vol)
    d = os.path.join(root, "io_%d" % int(vol["id"]))
    os.makedirs(d, exist_ok=True)
    return d


def _capture_io_thin(vol: dict) -> dict:
    """IO 级捕获：thin 快照 → thin_delta → 只读变化块入库。"""
    import math

    from core import volume_cdp_io as io

    io._ensure_table()
    vid = int(vol["id"])
    host = str(vol.get("host") or "")
    src = str(vol.get("source") or "")
    t0 = time.time()
    probe = io.probe_thin(host, src)
    if not probe.get("ok"):
        raise RuntimeError("IO 级 CDP 不可用：%s" % (probe.get("reason") or "未知原因"))
    vg = probe["vg"]
    lv = probe["lv"]
    pool = probe["pool"] or vol.get("io_pool") or ""
    chunk = max(4096, int(probe.get("chunk_kb") or 64) * 1024)

    last = db.query_one(
        "SELECT * FROM volume_cdp_io_points WHERE volume_id=? ORDER BY id DESC LIMIT 1",
        (vid,))
    seq = int((last or {}).get("seq") or 0) + 1
    cur_lv, err = io.create_snapshot(host, vg, lv, vid, seq)
    if err:
        raise RuntimeError("创建 thin 快照失败：%s" % err)
    cur_short = cur_lv.split("/")[-1]
    cur_tid = io.thin_id(host, vg, cur_short)
    outdir = _io_dir(vol)
    size = int(probe.get("size_bytes") or 0)

    if not last:
        total_blocks = max(1, int(math.ceil(size / float(chunk)))) if size else 0
        path = os.path.join(outdir, "base_%d.raw" % seq)
        blocks, nbytes = io.read_blocks(
            host, "/dev/" + cur_lv, chunk,
            [(0, total_blocks)] if total_blocks else [], path)
        kind = "base"
        message = "基线（整卷 %d 块 / %s）" % (blocks, _human(nbytes))
    else:
        prev_tid = int(last.get("thin_id") or 0)
        if not prev_tid:
            prev_short = str(last.get("snap_lv") or "").split("/")[-1]
            prev_tid = io.thin_id(host, vg, prev_short)
        ranges, why = io.delta_ranges(host, vg, pool, prev_tid, cur_tid)
        if why:
            io.drop_snapshot(host, vg, cur_short)
            raise RuntimeError("thin_delta 求解差异失败：%s" % why)
        path = os.path.join(outdir, "d%d.blocks" % seq)
        if not ranges:
            open(path, "wb").close()      # 两快照完全一致：变化 0 块，点仍成立
            blocks, nbytes = 0, 0
        else:
            blocks, nbytes = io.read_blocks(host, "/dev/" + cur_lv, chunk,
                                            ranges, path)
        kind = "delta"
        message = "增量：%d 段 / %d 块 / %s" % (len(ranges), blocks, _human(nbytes))

    pid = db.execute(
        "INSERT INTO volume_cdp_io_points(volume_id,seq,kind,file,snap_lv,thin_id,"
        "blocks,bytes,source_size,chunk_bytes,captured_at,elapsed_sec,message) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (vid, seq, kind, path, cur_short, cur_tid, blocks, nbytes, size, chunk,
         _now(), round(time.time() - t0, 3), message))
    db.execute("UPDATE volume_cdp_volumes SET last_point_at=?, total_bytes=?, "
               "last_message=? WHERE id=?",
               (_now(), size, "IO 恢复点 序号 %d（%s）" % (seq, message), vid))
    _prune_io(vid, int(vol.get("keep_points") or DEFAULT_KEEP), host, vg)
    return {"ok": True, "volume_id": vid, "point_id": int(pid), "seq": seq,
            "kind": kind, "changed_blocks": blocks, "bytes": nbytes,
            "elapsed_sec": round(time.time() - t0, 3),
            "size_bytes": size, "note": message,
            "message": "IO 恢复点 序号 %d 已生成（%s，耗时 %.2fs）"
                       % (seq, message, time.time() - t0)}


def _prune_io(vid: int, keep: int, host: str, vg: str) -> None:
    """只保留最近 keep 个 IO 点；**基线点永不删除**（删了整条链就断了）。"""
    from core import volume_cdp_io as io

    rows = db.query("SELECT * FROM volume_cdp_io_points WHERE volume_id=? "
                    "ORDER BY id DESC", (int(vid),))
    if len(rows) <= keep:
        return
    for r in rows[keep:]:
        if (r.get("kind") or "") == "base":
            continue
        try:
            if r.get("file") and os.path.isfile(r["file"]):
                os.unlink(r["file"])
        except OSError:
            pass
        if r.get("snap_lv"):
            io.drop_snapshot(host, vg, str(r["snap_lv"]).split("/")[-1])
        db.execute("DELETE FROM volume_cdp_io_points WHERE id=?", (int(r["id"]),))


def _restore_io(vol: dict, row: dict, target: str, verify: bool) -> dict:
    """IO 级恢复：基线 + 顺序回放增量块 → 目标镜像。"""
    from core import volume_cdp_io as io

    io._ensure_table()
    vid = int(vol["id"])
    base = db.query_one(
        "SELECT * FROM volume_cdp_io_points WHERE volume_id=? AND kind='base' "
        "AND seq<=? ORDER BY seq DESC LIMIT 1", (vid, int(row["seq"])))
    if not base:
        raise RuntimeError("找不到该恢复点的基线（首个 IO 点必须为 base）")
    deltas = db.query(
        "SELECT * FROM volume_cdp_io_points WHERE volume_id=? AND kind='delta' "
        "AND seq>? AND seq<=? ORDER BY seq ASC",
        (vid, int(base["seq"]), int(row["seq"])))
    files = [str(d["file"]) for d in deltas if d.get("file")]
    chunk = int(row.get("chunk_bytes") or base.get("chunk_bytes") or DEFAULT_CHUNK_IO)
    applied, err = io.apply_deltas(str(base["file"]), files, target, chunk)
    if err:
        raise RuntimeError("IO 级恢复失败：%s" % err)
    out = {"ok": True, "volume_id": vid, "point_id": int(row["id"]),
           "seq": int(row["seq"]), "captured_at": row["captured_at"],
           "target": target, "bytes": os.path.getsize(target),
           "applied_blocks": applied, "mode": "io_thin"}
    if verify:
        out["sha256"] = db.sha256_file(target)
    out["message"] = ("已按 IO 级链路恢复：基线序号 %s + %d 个增量（%d 块）→ %s"
                      % (base["seq"], len(files), applied, target))
    return out


def _capture_locked(vol: dict, progress_cb=None) -> dict:
    from core import oplog
    vid = int(vol["id"])
    root = _store_root(vol)
    os.makedirs(root, exist_ok=True)
    t0 = time.time()
    op = oplog.current()
    if op:
        op.info("卷 %s（%s）：源 %s，主机 %s，存储 %s",
                vid, vol.get("name"), vol.get("source"),
                vol.get("host") or "平台本机", root)
    # 远端卷（host 非空）走 Agent/SSH 采集；本机卷保持原路径（零回归）
    if str(vol.get("host") or "").strip():
        res, man, note = _ingest_remote_volume(vol, root, progress_cb=progress_cb)
    else:
        res, man, note = _ingest_volume(vol["source"], root, progress_cb=progress_cb)
    if op:
        op.info("入库完成：数据块 %s（新增 %s / 复用 %s），耗时 %.1fs%s",
                res.get("chunks"), res.get("new_blocks"), res.get("reused_blocks"),
                time.time() - t0, ("；备注：" + note) if note else "")

    prev = db.query_one(
        "SELECT * FROM volume_cdp_points WHERE volume_id=? ORDER BY id DESC LIMIT 1",
        (vid,))
    total_chunks = int(res.get("chunks") or 0)
    changed = total_chunks          # 首点位没有基线 = 整卷入库
    if prev and prev.get("manifest_id"):
        try:
            d = chunk_store.diff_manifests(prev["manifest_id"], res["manifest_id"], root)
            # diff_manifests 的契约键是 only_in_b（本点新出现的内容块）；
            # 变化块数 = 相对上一点新增的块，不能拿不存在的 added/changed_blocks。
            changed = int(d.get("only_in_b") or 0)
        except Exception as exc:                # noqa: BLE001
            logger.warning("[vcdp] 与上一恢复点比对失败（按整卷计）: %s", exc)
            changed = total_chunks
    seq = int((prev or {}).get("seq") or 0) + 1
    size_bytes = int(man.get("source_size") or 0)
    pid = db.execute(
        "INSERT INTO volume_cdp_points(volume_id,seq,manifest_id,size_bytes,"
        "changed_blocks,new_blocks,reused_blocks,captured_at,elapsed_sec,message) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (vid, seq, res["manifest_id"], size_bytes, changed,
         int(res.get("new_blocks") or 0), int(res.get("reused_blocks") or 0),
         _now(), round(time.time() - t0, 2), note))
    db.execute("UPDATE volume_cdp_volumes SET last_point_at=?, total_bytes=?, "
               "last_message=? WHERE id=?",
               (_now(), size_bytes,
                "恢复点 序号 %d：变化块 %d / 总块 %d%s"
                % (seq, changed, total_chunks, ("；" + note) if note else ""), vid))
    _prune(vid, int(vol.get("keep_points") or DEFAULT_KEEP))
    return {"ok": True, "volume_id": vid, "point_id": int(pid), "seq": seq,
            "manifest_id": res["manifest_id"], "changed_blocks": changed,
            "new_blocks": int(res.get("new_blocks") or 0),
            "reused_blocks": int(res.get("reused_blocks") or 0),
            "size_bytes": size_bytes,
            "elapsed_sec": round(time.time() - t0, 2),
            "note": note,
            "message": "恢复点 序号 %d 已生成（变化块 %d）%s"
                       % (seq, changed, ("；" + note) if note else "")}


def _prune(vid: int, keep: int) -> None:
    """只保留最近 keep 个恢复点（老点位的清单删除，块由 chunk gc 回收）。"""
    rows = db.query("SELECT id FROM volume_cdp_points WHERE volume_id=? "
                    "ORDER BY id DESC", (int(vid),))
    if len(rows) <= keep:
        return
    drop = [int(r["id"]) for r in rows[keep:]]
    for pid in drop:
        db.execute("DELETE FROM volume_cdp_points WHERE id=?", (pid,))


# --------------------------------------------------------------------------- 服务
def _loop(vid: int, stop_evt: threading.Event) -> None:
    vol = get_volume(vid) or {}
    interval = max(MIN_INTERVAL, int(vol.get("interval_sec") or DEFAULT_INTERVAL))
    db.execute("UPDATE volume_cdp_volumes SET status='running' WHERE id=?", (int(vid),))
    logger.info("[vcdp] 卷 %s 开始持续捕获，周期 %ss", vol.get("name"), interval)
    fails = 0
    try:
        while not stop_evt.is_set():
            try:
                # 登记"周期任务正在捕获"：让「立即抓点」立刻知道有活，不要起线程撞锁。
                with _LOCK:
                    _CAPTURING.setdefault(int(vid), int(time.time()))
                try:
                    capture_once(vid, where="周期捕获")
                finally:
                    with _LOCK:
                        _CAPTURING.pop(int(vid), None)
                if fails:
                    # 自愈：恢复成功后状态与计数一起复位，界面不能再显示「异常」
                    fails = 0
                    db.execute("UPDATE volume_cdp_volumes SET status='running' WHERE id=?",
                               (int(vid),))
            except CaptureBusy as exc:
                # 上一轮（手动抓点）还没跑完：本轮跳过，不计失败、不刷 error
                logger.info("[vcdp] 卷 %s 周期捕获跳过：%s", vol.get("name"), exc)
                try:
                    db.execute("UPDATE volume_cdp_volumes SET last_message=? WHERE id=?",
                               ("本轮已跳过：%s" % exc.hint, int(vid)))
                except Exception:               # noqa: BLE001
                    pass
            except Exception as exc:            # noqa: BLE001
                fails += 1
                msg = (str(exc) or type(exc).__name__)[:200]
                logger.warning("[vcdp] 卷 %s 捕获失败（连续 %d 次）: %s",
                               vol.get("name"), fails, msg)
                # 连续失败 ≥3 次即如实把状态标成 error（此前一直显示「持续捕获中」，
                # 用户看到 0 个恢复点却以为在跑 —— 2026-12-01 现场反馈）。
                status = "error" if fails >= 3 else "running"
                db.execute("UPDATE volume_cdp_volumes SET status=?, last_message=?, "
                           "last_error=? WHERE id=?",
                           (status, "捕获失败（连续 %d 次）：%s" % (fails, msg),
                            str(exc)[:4000] or msg, int(vid)))
                if fails == 1 or fails >= 3:
                    # 首次失败与"判定异常"两次写系统日志：用户不用守着页面等
                    db.add_log("ERROR", "volume_cdp",
                               "卷级持续保护：卷 %s 捕获失败（连续 %d 次）：%s"
                               % (vol.get("name"), fails, msg),
                               detail=str(exc)[:4000])
            if stop_evt.wait(interval):
                break
    finally:
        db.execute("UPDATE volume_cdp_volumes SET status='stopped' WHERE id=?",
                   (int(vid),))
        with _LOCK:
            _WORKERS.pop(int(vid), None)
        logger.info("[vcdp] 卷 %s 已停止", vol.get("name"))


# ---------------------------------------------------------------------------
# 元数据位图（快速任意时间点恢复）
# ---------------------------------------------------------------------------
BITMAP_SUFFIX = ".bitmap.json"


def _point_row(vid: int, point_id: int = 0, at: str = ""):
    """定位恢复点（与 restore_point 同口径，抽出来复用）。"""
    if point_id:
        return db.query_one(
            "SELECT * FROM volume_cdp_points WHERE id=? AND volume_id=?",
            (int(point_id), int(vid)))
    if at:
        row = db.query_one(
            "SELECT * FROM volume_cdp_points WHERE volume_id=? AND captured_at<=? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1", (int(vid), str(at)))
        if row:
            return row
    return db.query_one(
        "SELECT * FROM volume_cdp_points WHERE volume_id=? ORDER BY id DESC LIMIT 1",
        (int(vid),))


def build_point_bitmap(vid: int, point_id: int = 0, at: str = "") -> dict:
    """构建恢复点的**块位图**并落盘，返回统计。

    位图内容（JSON，块级定长记录）：
        {"volume_id", "point_id", "seq", "block_size",
         "blocks": [[idx, fp, size], ...], "total", "unique_fp", "reuse_pct"}
    与 manifest 的区别：manifest 面向「文件语义」（含路径/哈希/时间），位图只留
    恢复必需的三元组，体积小、可顺序读，恢复时不需要构造完整 dict。
    """
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    row = _point_row(vid, point_id, at)
    if not row:
        raise ValueError("没有可用恢复点")
    root = _store_root(vol)
    man = chunk_store.load_manifest(row["manifest_id"], root) or {}
    # chunk_store 的清单键是 `chunks`：每项 {fp, offset, raw_size, ...}，
    # 块大小取 raw_size（变长块时 block_size 记首块、并在 need 字段里标 variable）。
    chunks = man.get("chunks") or []
    out = []
    fps = set()
    first_size = int(chunks[0].get("raw_size") or 0) if chunks else 0
    variable = any(int(c.get("raw_size") or 0) != first_size for c in chunks)
    for i, b in enumerate(chunks):
        fp = str(b.get("fp") or "")
        size = int(b.get("raw_size") or 0)
        out.append([i, fp, size])
        if fp:
            fps.add(fp)
    out.sort(key=lambda x: x[0])
    path = "%s%s" % (row["manifest_id"], BITMAP_SUFFIX)
    try:
        bpath = os.path.join(root, path)
        os.makedirs(os.path.dirname(bpath) or ".", exist_ok=True)
        payload = {
            "volume_id": int(vid), "point_id": int(row["id"]),
            "seq": int(row["seq"]), "captured_at": row["captured_at"],
            "block_size": 0 if variable else first_size,
            "variable_blocks": bool(variable),
            "source_size": int(man.get("source_size") or 0),
            "source_sha256": str(man.get("source_sha256") or ""),
            "blocks": out, "total": len(out), "unique_fp": len(fps),
            "reuse_pct": round((1 - len(fps) / len(out)) * 100, 1) if out else 0.0,
        }
        with open(bpath, "w", encoding="utf-8") as f:
            json.dump(payload, f, separators=(",", ":"))
        size_bytes = os.path.getsize(bpath)
    except Exception as e:  # noqa: BLE001 - 位图落盘失败不影响恢复能力
        return {"ok": False, "message": "位图落盘失败: %s" % str(e)[:200],
                "point_id": int(row["id"])}
    return {"ok": True, "volume_id": int(vid), "point_id": int(row["id"]),
            "seq": int(row["seq"]), "path": bpath, "blocks": len(out),
            "unique_fp": len(fps), "bitmap_bytes": size_bytes,
            "reuse_pct": payload["reuse_pct"],
            "message": ("恢复点 序号 %s 位图已生成：%d 块（去重指纹 %d，复用率 %.1f%%），"
                        "索引 %d 字节" % (row["seq"], len(out), len(fps),
                                          payload["reuse_pct"], size_bytes))}


def read_point_bitmap(vid: int, point_id: int = 0, at: str = "") -> dict:
    """读取（或按需生成）恢复点位图。"""
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    row = _point_row(vid, point_id, at)
    if not row:
        raise ValueError("没有可用恢复点")
    bpath = os.path.join(_store_root(vol), row["manifest_id"] + BITMAP_SUFFIX)
    if not os.path.isfile(bpath):
        build_point_bitmap(vid, point_id=int(row["id"]))
    with open(bpath, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# 挂载式即时恢复（RTO）
# ---------------------------------------------------------------------------
def _run_local(cmd: str, timeout: int = 300) -> tuple:
    import subprocess
    p_ = subprocess.run(["bash", "-lc", cmd], stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, timeout=timeout)
    return p_.returncode, p_.stdout.decode("utf-8", "replace")


def mount_point(vid: int, point_id: int = 0, at: str = "",
                mount_dir: str = "", readonly: bool = True,
                restore_to: str = "") -> dict:
    """挂载式即时恢复：还原点 → raw 镜像 → losetup → mount。

    返回 ``{ok, mount_dir, loop_dev, image, readonly, message}``。
    调用方用完必须调 :func:`unmount_point`（或自行 umount + losetup -d）。
    """
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    row = _point_row(vid, point_id, at)
    if not row:
        raise ValueError("没有可用恢复点（先启动持续保护）")
    if not mount_dir:
        mount_dir = os.path.join(config.BACKUP_ROOT, "cdp_mount",
                                 "%s_p%s" % (vol["id"], row["seq"]))
    os.makedirs(mount_dir, exist_ok=True)
    img = restore_to or os.path.join(config.BACKUP_ROOT, "cdp_mount",
                                     "%s_p%s.img" % (vol["id"], row["seq"]))
    os.makedirs(os.path.dirname(img) or ".", exist_ok=True)
    # 1) 还原出可挂载的 raw 镜像（只做一次；已存在则复用）
    if not (os.path.isfile(img) and os.path.getsize(img) > 0):
        res = restore_point(vid, point_id=int(row["id"]), target_path=img,
                            verify=True)
        if not res.get("ok"):
            raise RuntimeError("还原镜像失败: %s" % res.get("message"))
    # 2) losetup + mount
    rc, out = _run_local("losetup -f --show %s" % shlex.quote(img), timeout=120)
    if rc != 0 or not out.strip():
        return {"ok": False, "message": "losetup 失败（需要 root 与 loop 设备）: %s"
                % out.strip()[:200], "image": img}
    loop_dev = out.strip().splitlines()[-1].strip()
    opts = "-o ro" if readonly else ""
    rc2, out2 = _run_local("mount %s %s %s 2>&1" % (opts, shlex.quote(loop_dev),
                                                    shlex.quote(mount_dir)),
                           timeout=180)
    if rc2 != 0:
        _run_local("losetup -d %s" % shlex.quote(loop_dev), timeout=60)
        return {"ok": False, "image": img,
                "message": ("mount 失败（镜像内文件系统需被内核识别，"
                            "如 ext4/xfs）：%s" % out2.strip()[:200])}
    return {"ok": True, "volume_id": int(vid), "point_id": int(row["id"]),
            "seq": int(row["seq"]), "captured_at": row["captured_at"],
            "mount_dir": mount_dir, "loop_dev": loop_dev, "image": img,
            "readonly": bool(readonly),
            "message": ("恢复点 序号 %s 已挂载到 %s（%s，loop=%s）——"
                        "可直接浏览/拷贝文件，用完请卸载"
                        % (row["seq"], mount_dir,
                           "只读" if readonly else "读写", loop_dev))}


def unmount_point(mount_dir: str, loop_dev: str = "") -> dict:
    """卸载挂载式恢复（不传 loop_dev 时按 mount_dir 反查）。"""
    out = []
    if not loop_dev:
        rc, txt = _run_local("findmnt -no SOURCE %s 2>/dev/null" % shlex.quote(mount_dir))
        loop_dev = (txt or "").strip().splitlines()[0] if rc == 0 and txt.strip() else ""
    rc, txt = _run_local("umount %s 2>&1" % shlex.quote(mount_dir), timeout=120)
    out.append(txt.strip()[:120])
    if rc != 0:
        _run_local("umount -l %s" % shlex.quote(mount_dir), timeout=120)
    if loop_dev:
        rc2, txt2 = _run_local("losetup -d %s 2>&1" % shlex.quote(loop_dev), timeout=60)
        out.append(txt2.strip()[:120])
    return {"ok": True, "mount_dir": mount_dir, "loop_dev": loop_dev,
            "message": "已卸载 %s%s" % (mount_dir,
                                     ("，释放 " + loop_dev) if loop_dev else "")}


def start(vid: int) -> dict:
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    with _LOCK:
        if int(vid) in _WORKERS:
            return {"ok": True, "running": True, "message": "已在持续捕获中"}
        evt = threading.Event()
        _WORKERS[int(vid)] = evt
    th = threading.Thread(target=_loop, args=(int(vid), evt), daemon=True)
    th.start()
    return {"ok": True, "running": True,
            "message": "已启动持续保护（周期 %ss）" % vol.get("interval_sec")}


def stop(vid: int) -> dict:
    with _LOCK:
        evt = _WORKERS.pop(int(vid), None)
    if evt:
        evt.set()
    db.execute("UPDATE volume_cdp_volumes SET status='stopped' WHERE id=?", (int(vid),))
    return {"ok": True, "running": False, "message": "已停止持续保护"}


def stop_all() -> None:
    for vid in list(_WORKERS.keys()):
        stop(vid)


def resume_all() -> dict:
    """进程重启后恢复「上次处于运行中」的卷。

    台账 status=running 但本进程没有线程 = 重启后丢失采集（状态会显示「未在运行」）。
    这里按台账拉起，避免用户以为一直在保护、实际没有恢复点。
    """
    _ensure_table()
    rows = db.query("SELECT id, name FROM volume_cdp_volumes WHERE status='running'")
    resumed, failed = [], []
    for r in rows:
        vid = int(r["id"])
        if vid in _WORKERS:
            continue
        try:
            start(vid)
            resumed.append(vid)
        except Exception as exc:                # noqa: BLE001
            failed.append({"id": vid, "error": (str(exc) or type(exc).__name__)[:120]})
            db.execute("UPDATE volume_cdp_volumes SET status='stopped', "
                       "last_message=? WHERE id=?", ("恢复持续捕获失败：" +
                                                     (str(exc) or type(exc).__name__), vid))
    if resumed:
        logger.info("[vcdp] 已恢复持续捕获的卷: %s", resumed)
    return {"resumed": resumed, "failed": failed}


def status() -> dict:
    vols = list_volumes()
    return {"volumes": len(vols),
            "running": sum(1 for v in vols if v["running"]),
            "points": sum(v["points"] for v in vols),
            "items": vols}


# --------------------------------------------------------------------------- 恢复点
def list_points(vid: int, limit: int = 100) -> List[dict]:
    _ensure_table()
    vol = get_volume(vid) or {}
    if str(vol.get("capture_mode") or "cdc") == "io_thin":
        from core import volume_cdp_io as _io
        _io._ensure_table()
        rows = db.query(
            "SELECT id, volume_id, seq, kind, blocks AS changed_blocks, blocks, "
            "bytes, source_size AS size_bytes, chunk_bytes, captured_at, "
            "elapsed_sec, message, snap_lv FROM volume_cdp_io_points "
            "WHERE volume_id=? ORDER BY id DESC LIMIT ?",
            (int(vid), int(limit)))
        return [dict(r) for r in rows]
    rows = db.query(
        "SELECT id, volume_id, seq, manifest_id, size_bytes, changed_blocks, "
        "new_blocks, reused_blocks, captured_at, elapsed_sec, message "
        "FROM volume_cdp_points WHERE volume_id=? ORDER BY id DESC LIMIT ?",
        (int(vid), int(limit)))
    return [dict(r) for r in rows]


def restore_point(vid: int, at: str = "", point_id: int = 0,
                  target_path: str = "", verify: bool = True) -> dict:
    """恢复到指定时间点（at 为 "YYYY-MM-DD HH:MM:SS"，取该时刻或之前最近的点）。"""
    vol = get_volume(vid)
    if not vol:
        raise ValueError("卷不存在: %s" % vid)
    # IO 级模式的恢复点在 volume_cdp_io_points（语义不同：base/delta 链），
    # 这里必须先分流，否则会去 CDC 点表里找不到点（报"没有可用恢复点"）。
    if str(vol.get("capture_mode") or "cdc") == "io_thin":
        from core import volume_cdp_io as _io
        _io._ensure_table()
        if point_id:
            _row = db.query_one(
                "SELECT * FROM volume_cdp_io_points WHERE id=? AND volume_id=?",
                (int(point_id), int(vid)))
        elif at:
            _row = db.query_one(
                "SELECT * FROM volume_cdp_io_points WHERE volume_id=? AND "
                "captured_at<=? ORDER BY captured_at DESC, id DESC LIMIT 1",
                (int(vid), str(at)))
        else:
            _row = db.query_one(
                "SELECT * FROM volume_cdp_io_points WHERE volume_id=? "
                "ORDER BY id DESC LIMIT 1", (int(vid),))
        if not _row:
            raise ValueError("没有可用恢复点（先启动持续保护）")
        target = target_path or os.path.join(
            config.BACKUP_ROOT, "cdp_restore",
            "%s_%s.img" % (os.path.basename(vol["source"]), _row["seq"]))
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        return _restore_io(vol, dict(_row), target, verify)
    row = None
    if point_id:
        row = db.query_one("SELECT * FROM volume_cdp_points WHERE id=? AND volume_id=?",
                           (int(point_id), int(vid)))
    elif at:
        row = db.query_one(
            "SELECT * FROM volume_cdp_points WHERE volume_id=? AND captured_at<=? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1", (int(vid), str(at)))
        if not row:
            row = db.query_one(
                "SELECT * FROM volume_cdp_points WHERE volume_id=? ORDER BY id ASC LIMIT 1",
                (int(vid),))
    else:
        row = db.query_one("SELECT * FROM volume_cdp_points WHERE volume_id=? "
                           "ORDER BY id DESC LIMIT 1", (int(vid),))
    if not row:
        raise ValueError("没有可用恢复点（先启动持续保护）")
    out = target_path or os.path.join(
        config.BACKUP_ROOT, "cdp_restore",
        "%s_%s.img" % (os.path.basename(vol["source"]), row["seq"]))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    if str(vol.get("capture_mode") or "cdc") == "io_thin":
        return _restore_io(vol, row, out, verify)
    res = chunk_store.restore_file(row["manifest_id"], out,
                                   store_root=_store_root(vol), verify=verify)
    if not res.get("ok"):
        raise RuntimeError("恢复失败：bytes=%s/%s sha_match=%s"
                           % (res.get("bytes"), res.get("expected_bytes"),
                              res.get("sha256_match")))
    return {"ok": True, "volume_id": int(vid), "point_id": int(row["id"]),
            "seq": int(row["seq"]), "captured_at": row["captured_at"],
            "target": out, "bytes": int(res.get("bytes") or 0),
            "sha256_match": bool(res.get("sha256_match")),
            "message": "已恢复到恢复点 序号 %s（%s）" % (row["seq"], row["captured_at"])}
