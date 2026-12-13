# -*- coding: utf-8 -*-
"""块级备份编排层（内容定义分块 CDC + 去重 + 增量），服务文件 / OS / 虚拟机三类负载。

为什么单独一层：
- 文件备份（`core/engines/file.py`）是 tar 流式归档：整包重传、无法增量、
  恢复只能整包解压；
- OS 备份（`core/os_backup.py`）同样是 tar；
- 虚拟机备份由虚拟化平台导出整盘。

三者本质都是「一堆要保护的字节」，块级化后共享同一套能力：
    分块（FastCDC，按内容切）→ 内容寻址存储（同块只存一份）→
    清单（manifest）→ 按清单精确恢复 + 逐块/整体 sha256 校验。

本模块**不重复实现分块与存储**：分块、压缩、去重、恢复原语都在
``core.chunk_store``（已有真机验证与单测）。这里只做：
    1. 源展开（目录递归 / 块设备 / 虚拟磁盘，带排除规则）；
    2. 任务级清单（一个备份作业 = 多个成员 manifest 的聚合）；
    3. 增量（与上一作业比对：未变成员直接复用清单，变更成员只写新块）；
    4. 恢复与校验（逐成员 restore + sha256）；
    5. 作业台账（block_jobs 表），供 API/页面列出与恢复。

块设备说明：``chunk_store.store_file`` 依赖 ``os.path.getsize`` 与入库期间的
stat 一致性校验，对块设备（st_size=0）不适用。这里先把设备按大小顺序读入
临时 raw 文件（保留完整字节流，不做任何转换），再走同一套分块入库；临时
文件在入库后立即删除。超过 ``device_max_bytes`` 的设备直接拒绝并提示改用
镜像文件模式，避免把备份盘写爆。
"""
import fnmatch
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import time
from typing import Any, Dict, List, Optional

import config
from core import db
from core import chunk_store

logger = logging.getLogger(__name__)

SCOPES = ("file", "os", "vm")

#: 目录展开时跳过的运行时伪文件系统（读它们没有意义且可能阻塞）
SKIP_DIRS = {"/proc", "/sys", "/dev", "/run", "/tmp", "/var/tmp",
             "/var/lib/docker/overlay2"}

#: 块设备直读的默认上限（超过请用镜像文件模式，避免临时空间写爆）
DEVICE_MAX_BYTES = int(os.environ.get("BLOCK_DEVICE_MAX_BYTES", 8 * 1024 ** 3))


# --------------------------------------------------------------------------- 台账
def _ensure_table() -> None:
    # 用 db.execute：内部已带写锁 + commit + 关连接（与 os_backup/其它台账一致），
    # 避免直接拿裸连接漏 commit 导致下次查询看不到表。
    db.execute("""CREATE TABLE IF NOT EXISTS block_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL,
        name TEXT,
        level TEXT DEFAULT 'full',
        parent_id INTEGER,
        store_root TEXT,
        member_count INTEGER DEFAULT 0,
        total_bytes INTEGER DEFAULT 0,
        comp_bytes INTEGER DEFAULT 0,
        new_blocks INTEGER DEFAULT 0,
        reused_blocks INTEGER DEFAULT 0,
        reused_members INTEGER DEFAULT 0,
        source_digest TEXT,
        manifest_json TEXT,
        status TEXT DEFAULT 'running',
        message TEXT,
        created_at TEXT,
        started_at TEXT,
        finished_at TEXT,
        duration_sec REAL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_block_jobs_scope "
               "ON block_jobs(scope, id)")
    # 2026-12-02 现场：整机块级备份跑几十 GB 时作业表一直显示
    # 「running / 0 成员 / 0 B」，进程被杀后 running 永不结束、也看不到原因。
    # 补三类列：可见进度、心跳（判定僵尸）、操作日志路径与失败原因。
    for col, typ in (
            ("progress_members", "INTEGER DEFAULT 0"),
            ("progress_bytes", "INTEGER DEFAULT 0"),
            ("current_member", "TEXT DEFAULT ''"),
            ("heartbeat_at", "INTEGER DEFAULT 0"),
            ("host_key", "TEXT DEFAULT ''"),
            ("log_path", "TEXT DEFAULT ''"),
            ("error_detail", "TEXT DEFAULT ''")):
        try:
            db.execute("ALTER TABLE block_jobs ADD COLUMN %s %s" % (col, typ))
        except Exception:                   # noqa: BLE001 - 列已存在
            pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _write_progress(job_id: int, done: int = 0, nbytes: int = 0,
                    current: str = "", message: str = "",
                    force: bool = False) -> None:
    """把进度与心跳写进 block_jobs（前端据此显示"动起来"，并判定僵尸）。

    节流 2 秒：整机备份每 32MB 回调一次，不节流会给元数据库带来大量 UPDATE。
    """
    now = time.time()
    last = _LAST_HB.get(int(job_id), 0.0)
    if not force and not message and (now - last) < 2.0:
        return
    _LAST_HB[int(job_id)] = now
    sets = ["progress_members=?", "progress_bytes=?", "current_member=?",
            "heartbeat_at=?"]
    args = [int(done or 0), int(nbytes or 0), str(current or "")[:400],
            int(now)]
    if message:
        sets.append("message=?")
        args.append(str(message)[:300])
    args.append(int(job_id))
    try:
        db.execute("UPDATE block_jobs SET %s WHERE id=?" % ",".join(sets),
                   tuple(args))
    except Exception as exc:                # noqa: BLE001
        logger.debug("[block] 进度落库失败 job=%s: %s", job_id, exc)


#: job_id → 上次心跳时间（进程内节流，不落库）
_LAST_HB: Dict[int, float] = {}


def reap_stale_running(timeout_sec: int = 900) -> int:
    """把「没有心跳」的 running 作业修正为 failed（进程被杀/OOM/服务重启）。

    只动 ``heartbeat_at`` 明确过期的行：真实的长时间备份每 2 秒都会刷新心跳，
    不会被误杀；老版本留下的 ``heartbeat_at=0`` 交给启动时的 sweep 处理。
    """
    _ensure_table()
    cutoff = int(time.time()) - max(60, int(timeout_sec))
    try:
        rows = db.query("SELECT id FROM block_jobs WHERE status='running' "
                        "AND heartbeat_at>0 AND heartbeat_at<?", (cutoff,)) or []
    except Exception:                       # noqa: BLE001
        return 0
    for r in rows:
        mins = max(1, int(timeout_sec / 60))
        msg = ("块级作业已中断：超过 %d 分钟没有进度心跳"
               "（执行线程被杀/服务重启/OOM）。可删除该作业后重跑。" % mins)
        db.execute("UPDATE block_jobs SET status='failed',message=?,"
                   "error_detail=?,finished_at=?,heartbeat_at=? WHERE id=?",
                   (msg[:300], msg, _now(), int(time.time()), int(r["id"])))
        try:
            db.add_log("ERROR", "block_backup", msg, detail="job_id=%s" % r["id"])
        except Exception:                   # noqa: BLE001
            pass
    return len(rows)


def delete_job(job_id: int, force: bool = False) -> dict:
    """删除一条块级作业台账（running 需 force）。

    只删清单与记录，**不删已入库的块**：块按内容寻址被多个作业共享，
    回收交给 chunk_store 的 gc（删单个作业的块会打断其它恢复链）。
    """
    job = get_job(job_id)
    if not job:
        raise ValueError("块级作业不存在: %s" % job_id)
    if str(job.get("status") or "") == "running" and not force:
        raise ValueError("作业正在执行中：请等结束，或勾选强制删除（会中断记录跟踪）")
    db.execute("DELETE FROM block_jobs WHERE id=?", (int(job_id),))
    return {"deleted": int(job_id), "name": job.get("name"),
            "status": job.get("status")}


def get_job(job_id: int) -> Optional[dict]:
    _ensure_table()
    row = db.query_one("SELECT * FROM block_jobs WHERE id=?", (int(job_id),))
    if not row:
        return None
    data = dict(row)
    try:
        data["members"] = json.loads(data.get("manifest_json") or "[]")
    except Exception:                      # noqa: BLE001
        data["members"] = []
    return data


def list_jobs(scope: str = "", limit: int = 50) -> List[dict]:
    _ensure_table()
    cols = ("id, scope, name, level, parent_id, member_count, total_bytes, "
            "comp_bytes, new_blocks, reused_blocks, status, message, created_at, "
            "started_at, finished_at, duration_sec, progress_members, "
            "progress_bytes, current_member, heartbeat_at, host_key, log_path, "
            "error_detail")
    if scope:
        rows = db.query("SELECT %s FROM block_jobs WHERE scope=? "
                        "ORDER BY id DESC LIMIT ?" % cols,
                        (scope, int(limit)))
    else:
        rows = db.query("SELECT %s FROM block_jobs ORDER BY id DESC LIMIT ?" % cols,
                        (int(limit),))
    return [dict(r) for r in rows]


def last_job(scope: str, name: str = "") -> Optional[dict]:
    """同一 scope（+同名列）下最近一次成功作业，用于增量基线。"""
    _ensure_table()
    if name:
        row = db.query_one(
            "SELECT * FROM block_jobs WHERE scope=? AND name=? AND status='success' "
            "ORDER BY id DESC LIMIT 1", (scope, name))
    else:
        row = db.query_one(
            "SELECT * FROM block_jobs WHERE scope=? AND status='success' "
            "ORDER BY id DESC LIMIT 1", (scope,))
    if not row:
        return None
    data = dict(row)
    try:
        data["members"] = json.loads(data.get("manifest_json") or "[]")
    except Exception:                      # noqa: BLE001
        data["members"] = []
    return data


# --------------------------------------------------------------------------- 源展开
def _is_block_device(path: str) -> bool:
    try:
        return stat.S_ISBLK(os.stat(path).st_mode)
    except OSError:
        return False


def _device_size(path: str) -> int:
    """块设备字节数（BLKGETSIZE64；不支持时退回 lseek）。"""
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            import fcntl
            import struct
            buf = fcntl.ioctl(fd, 0x80081272, b"\x00" * 8)   # BLKGETSIZE64
            return int(struct.unpack("Q", buf)[0])
        except Exception:                  # noqa: BLE001
            return int(os.lseek(fd, 0, os.SEEK_END))
    finally:
        os.close(fd)


def _glob_match(pattern: str, text: str) -> bool:
    """通配符匹配，但 ``*`` **不跨目录**。

    ``fnmatch`` 的 ``*`` 会匹配 ``/``：默认排除里的 ``/tmp/*`` 曾把
    ``/tmp/xxx/src/a.txt`` 整棵树排除掉（真机：OS 块级备份「展开后没有成员」）。
    """
    import re as _re
    rx = "^" + _re.escape(pattern).replace(r"\*", "[^/]*").replace(r"\?", "[^/]") + "$"
    try:
        return _re.match(rx, text) is not None
    except Exception:                      # noqa: BLE001
        return False


def _match_any(patterns: List[str], path: str, rel: str) -> bool:
    for pat in patterns or []:
        if not pat:
            continue
        pat = str(pat)
        # 目录（不带通配符）：命中该目录及其全部子路径
        if not any(ch in pat for ch in "*?["):
            if path == pat or path.startswith(pat.rstrip("/") + "/") \
                    or rel == pat or rel.startswith(pat.rstrip("/") + "/"):
                return True
            continue
        if _glob_match(pat, path) or _glob_match(pat, rel):
            return True
        # 目录型通配（如 */__pycache__、/var/cache/*）：命中目录即连带其子文件，
        # 逐级裁剪尾部再试（* 不跨目录，直接匹配只能命中目录本身）
        for cand in (str(path), str(rel)):
            cur = cand.rstrip("/")
            while cur and cur not in ("/", "."):
                if _glob_match(pat, cur):
                    return True
                nxt = cur.rsplit("/", 1)[0]
                if nxt == cur:
                    break
                cur = nxt
    return False


def iter_members(sources: List[str], excludes: List[str] = None,
                 skip_dirs: set = None) -> List[dict]:
    """展开备份源为成员列表：[{path, rel, mode, size}]。

    目录递归跳过伪文件系统与非常规文件（socket/fifo/设备节点，块设备单独处理）；
    排除规则同时匹配绝对路径与相对路径（支持通配符与子串）。
    """
    skip = set(SKIP_DIRS) | set(skip_dirs or ())
    out: List[dict] = []
    for src in sources or []:
        src = os.path.abspath(os.path.expanduser(str(src)))
        if not os.path.exists(src):
            raise ValueError("备份源不存在: %s" % src)
        # 显式指定的源优先于默认排除：整机插件默认排除 /tmp，但用户把源
        # 指到 /tmp/xxx 时不能把自己排掉（真机：OS 块级「没有可备份成员」）
        eff_excludes = [x for x in (excludes or [])
                        if not _match_any([x], src, os.path.basename(src))]
        if _is_block_device(src):
            out.append({"path": src, "rel": os.path.basename(src) or "device",
                        "mode": "device", "size": _device_size(src)})
            continue
        if os.path.isfile(src):
            rel = os.path.basename(src)
            if _match_any(excludes, src, rel):
                continue
            out.append({"path": src, "rel": rel, "mode": "file",
                        "size": os.path.getsize(src)})
            continue
        # 目录：显式栈遍历（避免深目录递归爆栈）
        # 相对根取「源目录本身」：备份 /data/app 时成员是 a.txt、sub/b.txt，
        # 而不是 data/app/a.txt —— 恢复时才能直接还原到目标目录。
        base = src.rstrip("/") or "/"
        stack = [src]
        while stack:
            cur = stack.pop()
            if cur in skip:
                continue
            try:
                entries = list(os.scandir(cur))
            except OSError as exc:
                logger.warning("[block] 跳过不可读目录 %s: %s", cur, exc)
                continue
            for e in entries:
                try:
                    if e.is_symlink():
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if e.path not in skip:
                            stack.append(e.path)
                        continue
                    if not e.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                rel = os.path.relpath(e.path, base)
                if _match_any(eff_excludes, e.path, rel):
                    continue
                try:
                    size = e.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
                out.append({"path": e.path, "rel": rel, "mode": "file",
                            "size": size})
    out.sort(key=lambda m: m["rel"])
    if not out:
        raise ValueError("展开后没有可备份的成员（检查源路径与排除规则）")
    return out


# --------------------------------------------------------------------------- 入库
def _stage_device(path: str, size: int, tmpdir: str) -> str:
    """把块设备顺序读成临时 raw 文件（保留完整字节流）。"""
    fd, tmp = tempfile.mkstemp(prefix="blkdev_", suffix=".raw", dir=tmpdir)
    os.close(fd)
    written = 0
    with open(path, "rb", buffering=0) as src, open(tmp, "wb") as dst:
        while written < size:
            buf = src.read(min(4 << 20, size - written))
            if not buf:
                break
            dst.write(buf)
            written += len(buf)
    if written != size:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise RuntimeError("块设备读取不完整（期望 %d 字节，实际 %d）" % (size, written))
    return tmp


def run(scope: str, sources: List[str], store_root: str = "",
        excludes: List[str] = None, name: str = "",
        parent_id: Optional[int] = None, chunk_opts: dict = None,
        device_max_bytes: int = DEVICE_MAX_BYTES,
        progress_cb=None) -> dict:
    """执行一次块级备份。

    parent_id 指定增量基线：成员大小/修改时间与基线一致时**直接复用清单**
    （不重新读源、不重新分块），只有变更成员才真正入库，且其内部未变块
    由内容寻址自动复用 —— 这是「块级增量」的实质。

    ``progress_cb(done_members, done_bytes, rel, total_members)``：每完成一个
    成员回调一次，大文件内部每 32MB 再回调（整机备份可能跑数小时，没有
    进度用户只会看到"一直在跑、0 个文件"）。
    """
    _tick = progress_cb

    scope = str(scope or "").lower()
    if scope not in SCOPES:
        raise ValueError("scope 必须是 %s 之一" % (SCOPES,))
    _ensure_table()
    t0 = time.time()
    started = _now()
    store_root = store_root or os.path.join(config.BACKUP_ROOT, "blockstore")
    os.makedirs(store_root, exist_ok=True)
    tmpdir = os.path.join(store_root, "tmp")
    os.makedirs(tmpdir, exist_ok=True)

    baseline = get_job(parent_id) if parent_id else None
    base_map = {m.get("rel"): m for m in (baseline or {}).get("members", [])}

    # **先建作业行再展开源**：整机 `/` 的目录遍历可能要几分钟，旧实现是遍历
    # 完才 INSERT，用户在作业表里根本看不到这一趟（"点了没反应"）。
    # db.execute 直接返回 lastrowid（不是 cursor）
    job_id = int(db.execute(
        "INSERT INTO block_jobs(scope,name,level,parent_id,store_root,status,"
        "created_at,started_at,heartbeat_at,message) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (scope, name or (os.path.basename(str(sources[0])) if sources else scope),
         "incremental" if baseline else "full", int(parent_id or 0) or None,
         store_root, "running", started, started, int(time.time()),
         "正在展开备份源（目录遍历，整机可能要几分钟）…")) or 0)

    def _progress(done, nbytes, rel, total):
        """回传给调用方 + 落库（节流 2s），让页面能看到成员数与已处理字节。"""
        if _tick is not None:
            try:
                _tick(done, nbytes, rel, total)
            except Exception:              # noqa: BLE001
                pass
        _write_progress(job_id, done, nbytes, rel,
                        "块级入库中：%d/%d 个成员 · %s · 当前 %s"
                        % (int(done or 0), int(total or 0),
                           db.human_size(int(nbytes or 0)), (rel or "-")[:120]))

    try:
        members = iter_members(sources, excludes)
    except Exception as exc:               # noqa: BLE001
        msg = (str(exc) or type(exc).__name__)[:400]
        db.execute("UPDATE block_jobs SET status='failed',message=?,"
                   "error_detail=?,finished_at=?,duration_sec=?,heartbeat_at=? "
                   "WHERE id=?",
                   (("展开备份源失败：" + msg)[:300], msg, _now(),
                    round(time.time() - t0, 2), int(time.time()), job_id))
        raise

    done: List[dict] = []
    total_bytes = comp_bytes = 0
    new_blocks = reused_blocks = reused_members = 0
    errors: List[str] = []
    n_members = len(members)
    _write_progress(job_id, 0, 0, "",
                    "已展开 %d 个成员，开始分块入库" % n_members, force=True)
    _progress(0, 0, "", n_members)
    for idx, m in enumerate(members, 1):
        rel = m["rel"]
        prev = base_map.get(rel)
        try:
            # 未变成员：直接复用上一作业的清单（真增量，零读盘）
            if prev and prev.get("mode") == m["mode"] and \
                    int(prev.get("size") or -1) == int(m["size"]) and \
                    int(prev.get("mtime_ns") or 0) == int(
                        os.stat(m["path"]).st_mtime_ns if m["mode"] == "file" else 0):
                done.append(dict(prev))
                total_bytes += int(prev.get("size") or 0)
                comp_bytes += int(prev.get("comp_bytes") or 0)
                reused_members += 1
                _progress(idx, total_bytes, rel, n_members)
                continue

            tmp = None
            target_path = m["path"]
            if m["mode"] == "device":
                if m["size"] > int(device_max_bytes):
                    raise RuntimeError(
                        "块设备 %s 大小 %.1fGB 超过直读上限 %.1fGB，请改用镜像文件模式"
                        % (m["path"], m["size"] / 1024 ** 3,
                           device_max_bytes / 1024 ** 3))
                tmp = _stage_device(m["path"], m["size"], tmpdir)
                target_path = tmp
            _base_bytes = total_bytes

            def _file_tick(written, _b=_base_bytes, _r=rel, _i=idx):
                _progress(_i - 1, _b + int(written or 0), _r, n_members)

            res = chunk_store.store_file(target_path, store_root=store_root,
                                         chunk_opts=chunk_opts,
                                         progress_cb=_file_tick)
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                tmp = None
            item = {
                "rel": rel, "path": m["path"], "mode": m["mode"],
                "size": int(m["size"]),
                "mtime_ns": (os.stat(m["path"]).st_mtime_ns
                             if m["mode"] == "file" else 0),
                "manifest_id": res["manifest_id"],
                "sha256": chunk_store.load_manifest(
                    res["manifest_id"], store_root)["source_sha256"],
                "chunks": int(res.get("chunks") or 0),
                "comp_bytes": int(res.get("comp_bytes") or 0),
            }
            done.append(item)
            total_bytes += item["size"]
            comp_bytes += item["comp_bytes"]
            new_blocks += int(res.get("new_blocks") or 0)
            reused_blocks += int(res.get("reused_blocks") or 0)
            _progress(idx, total_bytes, rel, n_members)
        except Exception as exc:           # noqa: BLE001
            msg = "%s: %s" % (rel, str(exc)[:200])
            errors.append(msg)
            logger.warning("[block] 成员入库失败 %s", msg)
            _progress(idx, total_bytes, rel, n_members)

    digest = hashlib.sha256()
    for item in done:
        digest.update(("%s:%s;" % (item["rel"], item.get("sha256"))).encode("utf-8"))

    status = "success" if done and not errors else (
        "partial" if done else "failed")
    message = ("块级备份完成：%d 个成员，%d 字节，去重后 %d 字节"
               % (len(done), total_bytes, comp_bytes))
    if errors:
        message += "；失败 %d 个（%s）" % (len(errors), errors[0])
    finish = _now()
    db.execute(
        "UPDATE block_jobs SET member_count=?,total_bytes=?,comp_bytes=?,"
        "new_blocks=?,reused_blocks=?,reused_members=?,source_digest=?,"
        "manifest_json=?,status=?,message=?,error_detail=?,finished_at=?,"
        "duration_sec=?,progress_members=?,progress_bytes=?,current_member='',"
        "heartbeat_at=? WHERE id=?",
        (len(done), total_bytes, comp_bytes, new_blocks, reused_blocks,
         reused_members, digest.hexdigest(),
         json.dumps(done, ensure_ascii=False), status, message,
         ("；".join(errors[:20]))[:4000], finish,
         round(time.time() - t0, 2), n_members, total_bytes, int(time.time()),
         job_id))
    return {"ok": status == "success", "job_id": job_id, "status": status,
            "level": "incremental" if baseline else "full",
            "parent_id": int(parent_id or 0) or None,
            "members": len(done), "errors": errors,
            "total_bytes": total_bytes, "comp_bytes": comp_bytes,
            "new_blocks": new_blocks, "reused_blocks": reused_blocks,
            "reused_members": reused_members,
            "store_root": store_root, "duration_sec": round(time.time() - t0, 2),
            "message": message}


# --------------------------------------------------------------------------- 流式（远端）入库
def run_stream(scope: str, stream, name: str = "stream", store_root: str = "",
               source: str = "", host_key: str = "", parent_id: Optional[int] = None,
               chunk_opts: dict = None, size_hint: int = 0,
               progress_cb=None) -> dict:
    """把一条**字节流**（远端 tar 的 stdout）按块入库，形成一次块级作业。

    与 :func:`run` 的区别：源不在平台本机，字节流由调用方从 SSH/Agent 通道
    喂进来。被保护主机上不落临时产物、平台也不留整份归档——收到多少切多少，
    块按内容寻址天然复用（同一台机第二次备份未变化的部分零新增块）。

    恢复：清单里的 ``mode=stream`` 成员是一条 tar 流，恢复到目标目录时先
    重组出 tar 再解包（见 :func:`restore`）。
    """
    scope = str(scope or "").lower()
    if scope not in SCOPES:
        raise ValueError("scope 必须是 %s 之一" % (SCOPES,))
    _ensure_table()
    t0 = time.time()
    started = _now()
    store_root = store_root or os.path.join(config.BACKUP_ROOT, "blockstore")
    os.makedirs(store_root, exist_ok=True)
    job_id = int(db.execute(
        "INSERT INTO block_jobs(scope,name,level,parent_id,store_root,status,"
        "created_at,started_at,heartbeat_at,host_key,message) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (scope, name or "stream", "full", int(parent_id or 0) or None,
         store_root, "running", started, started, int(time.time()),
         str(host_key or ""),
         "已连接远端，正在流式接收并分块入库…")) or 0)

    def _tick(written):
        if progress_cb is not None:
            try:
                progress_cb(0, int(written or 0), name or "stream", 1)
            except Exception:              # noqa: BLE001
                pass
        _write_progress(job_id, 0, int(written or 0), name or "stream",
                        "流式入库中：已接收 %s" % db.human_size(int(written or 0)))

    try:
        res = chunk_store.store_stream(stream, source_name=(name or "stream"),
                                       store_root=store_root, chunk_opts=chunk_opts,
                                       size_hint=size_hint,
                                       progress_cb=_tick)
    except Exception as exc:               # noqa: BLE001
        msg = ("流式块级入库失败：%s" % (str(exc) or type(exc).__name__))[:300]
        db.execute("UPDATE block_jobs SET status='failed',message=?,error_detail=?,"
                   "finished_at=?,duration_sec=?,heartbeat_at=? WHERE id=?",
                   (msg, msg, _now(), round(time.time() - t0, 2),
                    int(time.time()), job_id))
        raise

    item = {
        "rel": name or "stream", "path": str(source or ""), "mode": "stream",
        "size": int(res.get("raw_bytes") or 0), "mtime_ns": 0,
        "manifest_id": res["manifest_id"],
        "sha256": res.get("source_sha256") or
                  chunk_store.load_manifest(res["manifest_id"], store_root)["source_sha256"],
        "chunks": int(res.get("chunks") or 0),
        "comp_bytes": int(res.get("comp_bytes") or 0),
        "host_key": str(host_key or ""),
    }
    total_bytes = item["size"]
    comp_bytes = item["comp_bytes"]
    if total_bytes <= 0:
        msg = "流式块级入库为空（源端未输出任何数据）"
        db.execute("UPDATE block_jobs SET status='failed',message=?,error_detail=?,"
                   "finished_at=?,duration_sec=?,heartbeat_at=? WHERE id=?",
                   (msg, msg, _now(), round(time.time() - t0, 2),
                    int(time.time()), job_id))
        raise RuntimeError(msg)
    digest = hashlib.sha256(("%s:%s;" % (item["rel"], item["sha256"])).encode("utf-8"))
    message = ("块级流式备份完成：%s，%d 字节，去重后 %d 字节（新增块 %d / 复用块 %d）"
               % (item["rel"], total_bytes, comp_bytes,
                  int(res.get("new_blocks") or 0), int(res.get("reused_blocks") or 0)))
    finish = _now()
    db.execute(
        "UPDATE block_jobs SET member_count=1,total_bytes=?,comp_bytes=?,"
        "new_blocks=?,reused_blocks=?,reused_members=0,source_digest=?,"
        "manifest_json=?,status='success',message=?,finished_at=?,duration_sec=?,"
        "progress_members=1,progress_bytes=?,current_member='',host_key=?,"
        "heartbeat_at=? WHERE id=?",
        (total_bytes, comp_bytes, int(res.get("new_blocks") or 0),
         int(res.get("reused_blocks") or 0), digest.hexdigest(),
         json.dumps([item], ensure_ascii=False), message, finish,
         round(time.time() - t0, 2), total_bytes, str(host_key or ""),
         int(time.time()), job_id))
    return {"ok": True, "job_id": job_id, "status": "success", "level": "full",
            "parent_id": None, "members": 1, "errors": [],
            "total_bytes": total_bytes, "comp_bytes": comp_bytes,
            "new_blocks": int(res.get("new_blocks") or 0),
            "reused_blocks": int(res.get("reused_blocks") or 0),
            "reused_members": 0, "store_root": store_root,
            "duration_sec": round(time.time() - t0, 2), "message": message,
            "sha256": item["sha256"], "host_key": item.get("host_key") or ""}


# --------------------------------------------------------------------------- 恢复
def materialize_member(m: dict, out_path: str, store_root: str = "",
                       verify: bool = True) -> dict:
    """把单个成员（尤其 ``mode=stream`` 的 tar 流）重组为一个本地文件。

    供「远端整机块级恢复」使用：平台先重组出 tar，再推到目标机解包。
    """
    size = int((m or {}).get("size") or 0)
    parent = os.path.dirname(os.path.abspath(out_path)) or "."
    os.makedirs(parent, exist_ok=True)
    if size:
        import shutil as _sh
        free = _sh.disk_usage(parent).free
        if free < size + (64 << 20):
            raise RuntimeError(
                "重组归档需要约 %.2f GB 临时空间，当前可用 %.2f GB；"
                "请清理平台磁盘后重试（或先扩容）"
                % (size / 1024 ** 3, free / 1024 ** 3))
    res = chunk_store.restore_file(m["manifest_id"], out_path,
                                   store_root=store_root, verify=verify)
    if not res.get("ok"):
        raise RuntimeError(
            "归档重组失败（bytes=%s/%s, sha_match=%s, missing=%s）"
            % (res.get("bytes"), res.get("expected_bytes"),
               res.get("sha256_match"), (res.get("missing_blocks") or [])[:2]))
    return res


def _restore_stream_member(m: dict, target_root: str, store_root: str,
                           verify: bool = True) -> dict:
    """把 ``mode=stream`` 成员（远端 tar 流）重组并解包到目标目录。"""
    import shutil
    import tarfile
    import uuid as _uuid
    size = int(m.get("size") or 0)
    base = os.path.abspath(target_root or os.path.join(config.BACKUP_ROOT, "restore"))
    os.makedirs(base, exist_ok=True)
    if size:
        free = shutil.disk_usage(base).free
        if free < size + (64 << 20):
            raise RuntimeError(
                "目标目录空间不足：重组该归档需要约 %.2f GB 临时空间，可用 %.2f GB；"
                "请把恢复目标改到空间充足的位置" % (size / 1024 ** 3, free / 1024 ** 3))
    tmpdir = os.path.join(store_root or config.BACKUP_ROOT, "tmp")
    os.makedirs(tmpdir, exist_ok=True)
    tmp = os.path.join(tmpdir, "block_stream_%s.tar" % _uuid.uuid4().hex[:8])
    try:
        res = chunk_store.restore_file(m["manifest_id"], tmp,
                                       store_root=store_root, verify=verify)
        if not res.get("ok"):
            raise RuntimeError(
                "归档重组失败（bytes=%s/%s, sha_match=%s, missing=%s）"
                % (res.get("bytes"), res.get("expected_bytes"),
                   res.get("sha256_match"), (res.get("missing_blocks") or [])[:2]))
        files = 0
        with tarfile.open(tmp, "r:*") as tf:
            members = tf.getmembers()
            for x in members:
                target = os.path.normpath(os.path.join(base, x.name))
                if target != base and not target.startswith(base.rstrip("/") + "/"):
                    raise RuntimeError("归档成员越界（已拒绝解包）: %s" % x.name)
                if x.isfile():
                    files += 1
            # 只拦"成员路径穿越"，**不拦符号链接目标**：
            # 整机备份里绝对软链极常见（如 /usr/share/doc/x -> /usr/share/vim/...），
            # 用 Python 3.12 的 filter="data" 会把它们全部拒掉，整批恢复 restored=0
            # （2026-12-04 真机验证发现）。恢复到新系统时软链本就应保持绝对路径。
            def _member_filter(m, dest_path=None):   # tarfile 回调签名是 (member, dest)
                n = str(m.name or "").replace("\\", "/")
                if os.path.isabs(n) or ".." in n.split("/"):
                    raise RuntimeError("归档成员越界（已拒绝解包）: %s" % m.name)
                return m

            if hasattr(tarfile, "data_filter"):          # Py3.11.4+/3.12 支持 filter
                tf.extractall(base, filter=_member_filter)
            else:
                tf.extractall(base)
        return {"ok": True, "files": files, "target": base}
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def restore(job_id: int, target_root: str = "", verify: bool = True,
            allow_device_write: bool = False) -> dict:
    """按块级清单恢复。目录源恢复到 target_root（保持相对路径）；

    块设备成员默认恢复到 ``target_root/<name>.img``（绝不在未显式允许时写设备）。
    """
    job = get_job(job_id)
    if not job:
        raise ValueError("块级备份作业不存在: %s" % job_id)
    if job.get("status") not in ("success", "partial"):
        raise ValueError("作业状态为 %s，拒绝恢复" % job.get("status"))
    store_root = job.get("store_root") or ""
    t0 = time.time()
    restored, failed = [], []
    for m in job.get("members", []):
        rel = m.get("rel") or m.get("path") or "member"
        if m.get("mode") == "stream":
            # 远端流式块级作业：成员是一条 tar 流，重组后解包到目标目录
            try:
                res = _restore_stream_member(m, target_root, store_root, verify)
                restored.append({"rel": rel, "target": target_root or "",
                                 "bytes": int(m.get("size") or 0),
                                 "sha256": m.get("sha256"),
                                 "files": int(res.get("files") or 0),
                                 "sha256_match": True})
            except Exception as exc:       # noqa: BLE001
                failed.append("%s: %s" % (rel, str(exc)[:200]))
            continue
        if m.get("mode") == "device":
            if allow_device_write and rel.startswith("/dev/"):
                out = rel
            else:
                base = target_root or os.path.join(config.BACKUP_ROOT, "restore")
                os.makedirs(base, exist_ok=True)
                out = os.path.join(base, os.path.basename(rel) + ".img")
        else:
            base = target_root or os.path.join(config.BACKUP_ROOT, "restore")
            out = os.path.join(base, rel)
            os.makedirs(os.path.dirname(out) or base, exist_ok=True)
        try:
            res = chunk_store.restore_file(m["manifest_id"], out,
                                           store_root=store_root, verify=verify)
            # restore_manifest 内部已按块校验 + 整体 sha256 比对（sha256_match）
            if not res.get("ok"):
                raise RuntimeError(
                    "恢复校验失败（bytes=%s/%s, sha_match=%s, missing=%s）"
                    % (res.get("bytes"), res.get("expected_bytes"),
                       res.get("sha256_match"),
                       (res.get("missing_blocks") or [])[:2]))
            if verify and not res.get("sha256_match"):
                raise RuntimeError("恢复后整体摘要不一致")
            restored.append({"rel": rel, "target": out,
                             "bytes": int(m.get("size") or 0),
                             "sha256": m.get("sha256"),
                             "sha256_match": bool(res.get("sha256_match"))})
        except Exception as exc:           # noqa: BLE001
            failed.append("%s: %s" % (rel, str(exc)[:200]))
    status = "success" if restored and not failed else (
        "partial" if restored else "failed")
    return {"ok": status == "success", "job_id": int(job_id), "status": status,
            "restored": len(restored), "failed": failed, "files": restored,
            "duration_sec": round(time.time() - t0, 2),
            "message": ("块级恢复完成：%d 个成员" % len(restored)
                        if not failed else
                        "块级恢复部分失败：成功 %d / 失败 %d（%s）"
                        % (len(restored), len(failed), failed[0]))}


# --------------------------------------------------------------------------- 增量分析
def diff(job_a: int, job_b: int) -> dict:
    """比较两个块级作业：新增/变更/删除成员，以及块级复用情况。"""
    a, b = get_job(job_a), get_job(job_b)
    if not a or not b:
        raise ValueError("作业不存在")
    ma = {m.get("rel"): m for m in a.get("members", [])}
    mb = {m.get("rel"): m for m in b.get("members", [])}
    added = [k for k in mb if k not in ma]
    removed = [k for k in ma if k not in mb]
    changed = [k for k in mb if k in ma and ma[k].get("sha256") != mb[k].get("sha256")]
    same = [k for k in mb if k in ma and ma[k].get("sha256") == mb[k].get("sha256")]
    saved = sum(int(mb[k].get("comp_bytes") or 0) for k in same)
    return {"job_a": int(job_a), "job_b": int(job_b),
            "added": added, "removed": removed, "changed": changed,
            "unchanged": len(same),
            "delta_members": len(added) + len(changed),
            "reused_bytes": saved,
            "b_total_bytes": int(b.get("total_bytes") or 0),
            "b_comp_bytes": int(b.get("comp_bytes") or 0)}


def stats(store_root: str = "") -> dict:
    """块级仓库与作业统计（页面展示用）。"""
    _ensure_table()
    store = chunk_store.stats(store_root) if store_root else chunk_store.stats()
    rows = db.query(
        "SELECT scope, COUNT(*) AS n, SUM(total_bytes) AS raw, "
        "SUM(comp_bytes) AS comp FROM block_jobs WHERE status='success' "
        "GROUP BY scope")
    by_scope = {r["scope"]: {"jobs": int(r["n"] or 0),
                             "raw_bytes": int(r["raw"] or 0),
                             "comp_bytes": int(r["comp"] or 0)} for r in rows}
    return {"store": store, "by_scope": by_scope,
            "jobs": sum(v["jobs"] for v in by_scope.values())}
