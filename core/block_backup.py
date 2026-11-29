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


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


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
    if scope:
        rows = db.query("SELECT id, scope, name, level, parent_id, member_count, "
                        "total_bytes, comp_bytes, new_blocks, reused_blocks, "
                        "status, message, created_at, duration_sec "
                        "FROM block_jobs WHERE scope=? ORDER BY id DESC LIMIT ?",
                        (scope, int(limit)))
    else:
        rows = db.query("SELECT id, scope, name, level, parent_id, member_count, "
                        "total_bytes, comp_bytes, new_blocks, reused_blocks, "
                        "status, message, created_at, duration_sec "
                        "FROM block_jobs ORDER BY id DESC LIMIT ?", (int(limit),))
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
        device_max_bytes: int = DEVICE_MAX_BYTES) -> dict:
    """执行一次块级备份。

    parent_id 指定增量基线：成员大小/修改时间与基线一致时**直接复用清单**
    （不重新读源、不重新分块），只有变更成员才真正入库，且其内部未变块
    由内容寻址自动复用 —— 这是「块级增量」的实质。
    """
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

    members = iter_members(sources, excludes)
    baseline = get_job(parent_id) if parent_id else None
    base_map = {m.get("rel"): m for m in (baseline or {}).get("members", [])}

    # db.execute 直接返回 lastrowid（不是 cursor）
    job_id = int(db.execute(
        "INSERT INTO block_jobs(scope,name,level,parent_id,store_root,status,"
        "created_at,started_at) VALUES(?,?,?,?,?,?,?,?)",
        (scope, name or (os.path.basename(str(sources[0])) if sources else scope),
         "incremental" if baseline else "full", int(parent_id or 0) or None,
         store_root, "running", started, started)) or 0)

    done: List[dict] = []
    total_bytes = comp_bytes = 0
    new_blocks = reused_blocks = reused_members = 0
    errors: List[str] = []
    for m in members:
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
            res = chunk_store.store_file(target_path, store_root=store_root,
                                         chunk_opts=chunk_opts)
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
        except Exception as exc:           # noqa: BLE001
            msg = "%s: %s" % (rel, str(exc)[:200])
            errors.append(msg)
            logger.warning("[block] 成员入库失败 %s", msg)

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
        "manifest_json=?,status=?,message=?,finished_at=?,duration_sec=? WHERE id=?",
        (len(done), total_bytes, comp_bytes, new_blocks, reused_blocks,
         reused_members, digest.hexdigest(),
         json.dumps(done, ensure_ascii=False), status, message,
         finish, round(time.time() - t0, 2), job_id))
    return {"ok": status == "success", "job_id": job_id, "status": status,
            "level": "incremental" if baseline else "full",
            "parent_id": int(parent_id or 0) or None,
            "members": len(done), "errors": errors,
            "total_bytes": total_bytes, "comp_bytes": comp_bytes,
            "new_blocks": new_blocks, "reused_blocks": reused_blocks,
            "reused_members": reused_members,
            "store_root": store_root, "duration_sec": round(time.time() - t0, 2),
            "message": message}


# --------------------------------------------------------------------------- 恢复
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
