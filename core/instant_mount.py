# -*- coding: utf-8 -*-
"""副本即时挂载（CDM Instant Mount / 即时恢复）。

对标鼎甲 DBackup 的「副本管理 + 即时恢复」：备份完成后不必先把数据整包
还原，而是把副本**挂载**成一个可读目录，业务/测试可直接使用；写入落在
独立的增量层（overlay upper），**不改动备份副本本身**，卸载即丢弃。

实现要点（为什么是 overlay）：
- 副本在 lower 层只读；upper 层承载挂载期间的写入；合并视图为 merged。
- 删除备份/继续备份都不受影响（lower 不被触碰），对应 DBackup 的
  "常规恢复和立即恢复既不修改备份集，也不影响合成备份继续进行"。

两类副本：
1. **目录型副本**（例如块级作业已完成 materialize、或本地目录备份）——
   overlay 直接挂载，**零数据拷贝**；
2. **块级作业（chunk store）**——首次挂载需要按清单物化到 lower（一次性
   解码成本），之后同一点位再次挂载直接复用（记录 materialized 标记）。
   这不是零拷贝，页面上如实标注 `materialized`，不冒充即时恢复。

安全约束：
- 挂载点一律创建在 ``<BACKUP_ROOT>/mounts/<mount_id>/merged`` 下，
  不接受任意路径（避免把系统目录挂成备份视图）；
- 卸载只针对本模块登记的挂载，且先校验 mountpoint 在我们的根内。
"""
import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from typing import Optional

import config
from core import block_backup, db

logger = logging.getLogger(__name__)

MOUNT_ROOT = os.path.join(config.BACKUP_ROOT, "mounts")


# --------------------------------------------------------------------------- 台账
def _ensure_table() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS instant_mounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mount_id TEXT NOT NULL,
        source_kind TEXT,
        source_id INTEGER,
        source_path TEXT,
        mountpoint TEXT,
        lower TEXT,
        upper TEXT,
        work TEXT,
        read_only INTEGER DEFAULT 0,
        materialized INTEGER DEFAULT 0,
        size_bytes INTEGER DEFAULT 0,
        status TEXT DEFAULT 'mounted',
        message TEXT,
        created_at TEXT,
        unmounted_at TEXT
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_instant_mount_status "
               "ON instant_mounts(status)")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _safe_dir(path: str) -> str:
    """把路径限制在 MOUNT_ROOT 内（防 ../ 逃逸）。"""
    root = os.path.abspath(MOUNT_ROOT)
    target = os.path.abspath(path)
    if not (target == root or target.startswith(root + os.sep)):
        raise ValueError("挂载路径越界（必须在 %s 内）" % root)
    return target


def _run(cmd: list, timeout: int = 120) -> dict:
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return {"rc": p.returncode, "out": (p.stdout or "")[:2000],
            "err": (p.stderr or "")[:2000]}


def _is_mounted(path: str) -> bool:
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 1 and os.path.abspath(parts[1]) == os.path.abspath(path):
                    return True
    except OSError:
        return False
    return False


# --------------------------------------------------------------------------- 副本解析
def _materialize_block_job(job_id: int, lower: str) -> dict:
    """把块级作业按清单物化到 lower 目录（一次）。"""
    job = block_backup.get_job(job_id)
    if not job:
        raise ValueError("块级备份作业不存在: %s" % job_id)
    if job.get("status") not in ("success", "partial"):
        raise ValueError("作业状态为 %s，不能挂载" % job.get("status"))
    res = block_backup.restore(job_id, target_root=lower, verify=True)
    if not res.get("ok"):
        raise ValueError("副本物化失败：%s" % (res.get("message") or ""))
    return {"files": res.get("restored") or 0,
            "bytes": sum(int(f.get("bytes") or 0) for f in res.get("files") or [])}


def _resolve_source(source: str = "", job_id: int = 0,
                    record_id: int = 0) -> dict:
    """解析要挂载的副本：目录 / 块级作业 / 备份记录。"""
    if job_id:
        job = block_backup.get_job(int(job_id))
        if not job:
            raise ValueError("块级备份作业不存在: %s" % job_id)
        return {"kind": "block_job", "id": int(job_id),
                "size": int(job.get("total_bytes") or 0),
                "message": "块级作业 序号 %s（%s 级，%s 个成员）"
                           % (job_id, job.get("level"), job.get("member_count"))}
    if record_id:
        rec = db.query_one("SELECT * FROM backup_records WHERE id=?", (int(record_id),))
        if not rec:
            raise ValueError("备份记录不存在: %s" % record_id)
        path = str(rec.get("backup_path") or "")
        if path.startswith("block://job/"):
            jid = int(path.rsplit("/", 1)[-1])
            return _resolve_source(job_id=jid)
        if not path:
            raise ValueError("该记录没有备份产物路径")
        if not os.path.exists(path):
            raise ValueError("备份产物不存在或已被清理: %s" % path)
        if os.path.isdir(path):
            return {"kind": "dir", "id": int(record_id), "path": path,
                    "size": int(rec.get("size_bytes") or 0),
                    "message": "目录副本（零拷贝挂载）"}
        return {"kind": "file", "id": int(record_id), "path": path,
                "size": int(rec.get("size_bytes") or 0),
                "message": "归档文件副本"}
    src = str(source or "").strip()
    if not src:
        raise ValueError("必须指定 source（目录）或 job_id / record_id")
    src = os.path.abspath(os.path.expanduser(src))
    if not os.path.exists(src):
        raise ValueError("源路径不存在: %s" % src)
    if not os.path.isdir(src):
        raise ValueError("即时挂载只支持目录或块级作业；单文件请用恢复")
    # 源路径白名单：避免把 /etc、/root 之类的系统目录挂成"备份副本"被越权浏览
    roots = [os.path.abspath(r) for r in (config.INSTANT_MOUNT_SOURCE_ROOTS or ())]
    if roots and not any(src == r or src.startswith(r + os.sep) for r in roots):
        raise ValueError(
            "只允许挂载备份产物目录（%s）；当前路径 %s 不在允许范围内，"
            "如需放开请配置 config.INSTANT_MOUNT_SOURCE_ROOTS"
            % ("、".join(roots), src))
    return {"kind": "dir", "id": 0, "path": src, "size": 0,
            "message": "目录（零拷贝挂载）"}


# --------------------------------------------------------------------------- 挂载
def mount(source: str = "", job_id: int = 0, record_id: int = 0,
          read_only: bool = False) -> dict:
    """把副本挂载成可读目录，返回挂载信息（含 mountpoint）。"""
    _ensure_table()
    info = _resolve_source(source=source, job_id=job_id, record_id=record_id)
    mount_id = "%s_%s" % (time.strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:8])
    base = _safe_dir(os.path.join(MOUNT_ROOT, mount_id))
    lower = os.path.join(base, "lower")
    upper = os.path.join(base, "upper")
    work = os.path.join(base, "work")
    merged = os.path.join(base, "merged")
    for d in (lower, upper, work, merged):
        os.makedirs(d, exist_ok=True)

    materialized = 0
    size = int(info.get("size") or 0)
    try:
        if info["kind"] == "block_job":
            # 块级副本：按清单物化（一次性）；之后再挂载同一点位可直接复用记录
            _ensure_table()
            prev = db.query_one(
                "SELECT lower FROM instant_mounts WHERE source_kind='block_job' "
                "AND source_id=? AND materialized=1 AND status='unmounted' "
                "ORDER BY id DESC LIMIT 1", (info["id"],))
            if prev and os.path.isdir(prev["lower"]) and os.listdir(prev["lower"]):
                shutil.rmtree(lower, ignore_errors=True)
                lower = prev["lower"]          # 复用已物化的副本（真正零拷贝）
            else:
                mres = _materialize_block_job(info["id"], lower)
                materialized = 1
                size = int(mres.get("bytes") or size)
        elif info["kind"] == "dir":
            # 目录型副本：lower 用 bind 挂载（只读视图），零拷贝
            r = _run(["mount", "--bind", info["path"], lower])
            if r["rc"] != 0:
                raise ValueError("bind 挂载目录失败: %s" % r["err"][:200])
            if not read_only:
                _run(["mount", "-o", "remount,bind,ro", lower])
            materialized = 0
        else:
            raise ValueError("归档文件副本请先用「数据恢复」解包后再挂载")
    except Exception:
        shutil.rmtree(base, ignore_errors=True)
        raise

    # overlay：lower 只读，写入落 upper（不改副本）
    opts = "lowerdir=%s,upperdir=%s,workdir=%s" % (lower, upper, work)
    r = _run(["mount", "-t", "overlay", "overlay", "-o", opts, merged])
    if r["rc"] != 0:
        # 回滚 bind
        _run(["umount", lower])
        shutil.rmtree(base, ignore_errors=True)
        raise ValueError("overlay 挂载失败: %s" % r["err"][:200])
    if read_only:
        _run(["mount", "-o", "remount,ro", merged])

    db.execute(
        "INSERT INTO instant_mounts(mount_id,source_kind,source_id,source_path,"
        "mountpoint,lower,upper,work,read_only,materialized,size_bytes,status,"
        "message,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mount_id, info["kind"], int(info.get("id") or 0),
         info.get("path") or "", merged, lower, upper, work,
         1 if read_only else 0, materialized, size, "mounted",
         info.get("message") or "", _now()))
    msg = ("已挂载，可直接读取（写操作落增量层，不影响备份副本）"
           if not read_only else "已只读挂载")
    if info["kind"] == "block_job" and materialized:
        msg += "；首次挂载已按清单物化（非零拷贝，后续挂载复用该副本）"
    logger.info("[instant_mount] %s -> %s", info.get("message"), merged)
    return {"ok": True, "mount_id": mount_id, "mountpoint": merged,
            "source_kind": info["kind"], "source_id": int(info.get("id") or 0),
            "materialized": bool(materialized), "size_bytes": size,
            "read_only": bool(read_only), "message": msg}


def unmount(mount_id: str, purge: bool = True) -> dict:
    """卸载挂载点；purge=True 时删除 upper（挂载期间的写入）与临时目录。"""
    _ensure_table()
    row = db.query_one("SELECT * FROM instant_mounts WHERE mount_id=? AND status='mounted'",
                       (str(mount_id),))
    if not row:
        raise ValueError("挂载不存在或已卸载: %s" % mount_id)
    merged = _safe_dir(row["mountpoint"])
    lower = _safe_dir(row["lower"])
    errors = []
    if _is_mounted(merged):
        r = _run(["umount", merged])
        if r["rc"] != 0:
            r = _run(["umount", "-l", merged])
            if r["rc"] != 0:
                errors.append("umount %s: %s" % (merged, r["err"][:120]))
    if _is_mounted(lower):
        r = _run(["umount", lower])
        if r["rc"] != 0:
            errors.append("umount lower: %s" % r["err"][:120])
    if purge and not errors:
        # upper/work 一定可删；lower 若是复用的物化副本则保留（供再次挂载）
        base = os.path.dirname(merged)
        for name in ("upper", "work"):
            shutil.rmtree(os.path.join(base, name), ignore_errors=True)
        if not int(row.get("materialized") or 0):
            shutil.rmtree(os.path.join(base, "lower"), ignore_errors=True)
        try:
            os.rmdir(merged)
        except OSError:
            pass
    db.execute("UPDATE instant_mounts SET status=?, unmounted_at=?, message=? "
               "WHERE mount_id=?",
               ("unmounted" if not errors else "error", _now(),
                "；".join(errors)[:300], str(mount_id)))
    if errors:
        raise ValueError("卸载未完成: " + "；".join(errors))
    return {"ok": True, "mount_id": mount_id, "purged": bool(purge),
            "message": "已卸载" + ("（挂载期间的写入已丢弃）" if purge else "")}


def list_mounts(status: str = "") -> list:
    _ensure_table()
    if status:
        rows = db.query("SELECT * FROM instant_mounts WHERE status=? "
                        "ORDER BY id DESC LIMIT 100", (status,))
    else:
        rows = db.query("SELECT * FROM instant_mounts ORDER BY id DESC LIMIT 100")
    out = []
    for r in rows:
        d = dict(r)
        d["alive"] = bool(d.get("status") == "mounted" and _is_mounted(d["mountpoint"]))
        out.append(d)
    return out


def status() -> dict:
    mounts = list_mounts()
    return {"total": len(mounts),
            "mounted": sum(1 for m in mounts if m["alive"]),
            "root": MOUNT_ROOT,
            "mounts": mounts[:50]}
