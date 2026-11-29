# -*- coding: utf-8 -*-
"""全局重删（Global Deduplication）引擎 —— 参照鼎甲迪备白皮书 §2.4。

核心思想（源端/全局重删）：
- 备份产出按固定大小切片（默认 4MB），对每块计算内容哈希（sha256）；
- 以 block_hash 为内容寻址键，跨任务、跨备份集、跨时间点复用同一物理块；
- 新块首次出现时落盘并记一笔 dedup_index；后续命中则只累加引用计数与
  dedup_saved_bytes（节省量 = 该块原始大小），不再重复存储数据；
- 提供全局统计接口，供仪表盘展示"重删比 / 累计节省"。

设计约束（保证可落地、可验证）：
- 不依赖外部存储集群，物理块直接存放于本地 content-addressable store
  （BACKUP_ROOT/.dedup_store/<block_hash>）；
- 哈希与记账均用真实 I/O，测试可断言 dedup_saved_bytes 真实增长；
- 失败时安全降级（返回 saved=0，不阻断备份主流程）。
"""
from __future__ import annotations

import os
import time
import hashlib
import logging
from typing import List, Dict, Optional, Tuple

import config
import core.db as db
from core.store_lock import locked
from core.chunk_store import _atomic_write

logger = logging.getLogger("core.global_dedup")

DEFAULT_BLOCK_SIZE = 4 * 1024 * 1024  # 4MB 切片（白皮书给 4KB~128KB 量级，
                                       # 实际生产用 MB 级切片以平衡索引规模）


def _store_dir() -> str:
    d = os.path.join(getattr(config, "BACKUP_ROOT", "."), ".dedup_store")
    os.makedirs(d, exist_ok=True)
    return d


def _block_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now_iso() -> str:
    return db.now_iso() if hasattr(db, "now_iso") else time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())


GLOBAL_POOL = "global"


def resolve_pool(pool=None, task_id=None) -> str:
    """解析指纹池名。

    - ``global``（默认）：所有任务共享同一指纹池，重删率最高；
    - ``job``：解析成 ``job:<task_id>``，该任务独占；
    - 其它字符串：自定义池名（多任务可共用，例如按业务线划分）。
    """
    p = str(pool or GLOBAL_POOL).strip()
    if not p or p == GLOBAL_POOL:
        return GLOBAL_POOL
    if p == "job":
        return "job:%s" % (task_id if task_id is not None else "unknown")
    return p


def list_pools() -> list:
    """已使用的指纹池及其统计（供界面展示/选择）。"""
    _ensure_pool_column()
    rows = db.query(
        "SELECT COALESCE(NULLIF(pool,''),'global') AS pool, COUNT(*) AS n, "
        "COALESCE(SUM(size_bytes),0) AS raw "
        "FROM dedup_index GROUP BY COALESCE(NULLIF(pool,''),'global') "
        "ORDER BY raw DESC") or []
    return [{"pool": r["pool"], "unique_blocks": int(r["n"] or 0),
             "physical_bytes": int(r["raw"] or 0)} for r in rows]


def _ensure_pool_column() -> None:
    """老库补 `pool` 列（幂等，SQLite/MySQL 通用）。"""
    try:
        db.query_one("SELECT pool FROM dedup_index LIMIT 1")
        return                      # 已有该列
    except Exception:  # noqa: BLE001
        pass
    try:
        db.execute("ALTER TABLE dedup_index ADD COLUMN pool TEXT DEFAULT 'global'")
    except Exception:  # noqa: BLE001 - 并发/已存在
        pass
    try:
        db.execute("UPDATE dedup_index SET pool='global' WHERE pool IS NULL")
    except Exception:  # noqa: BLE001
        pass


def _upsert_block(block_hash: str, size: int, task_id, set_id,
                  object_key: str, pool: str = GLOBAL_POOL) -> int:
    """写入或命中一个物理块，返回本次为该块节省的字节数（0 = 新块）。

    命中判定**按 (block_hash, pool)**：不同指纹池互不影响，专属池不会因为
    别的任务先存过同样内容而"看起来命中"（否则专属池失去意义）。
    """
    _ensure_pool_column()
    row = db.query_one(
        "SELECT id, ref_count, size_bytes FROM dedup_index "
        "WHERE block_hash=? AND COALESCE(NULLIF(pool,''),'global')=?",
        (block_hash, pool))
    if row:
        # 命中：引用计数 +1，累计节省 = 该块大小（不再重复存储）
        db.execute(
            "UPDATE dedup_index SET ref_count = ref_count + 1 WHERE id=?",
            (row["id"],))
        return int(row["size_bytes"] or 0)
    # 未命中：落盘物理块 + 记账
    db.execute(
        "INSERT INTO dedup_index "
        "(block_hash, size_bytes, ref_count, first_task_id, first_set_id, "
        "object_key, created_at, pool) VALUES (?,?,?,?,?,?,?,?)",
        (block_hash, size, 1, task_id, set_id, object_key, _now_iso(), pool))
    return 0


def dedup_bytes(data: bytes, task_id=None, set_id=None,
                block_size: int = DEFAULT_BLOCK_SIZE,
                pool: str = None) -> Dict:
    """对一个备份产物字节流做切片重删，返回统计。

    返回: {"saved_bytes": int, "blocks": int, "new_blocks": int,
           "stored_path": str|None}
    - saved_bytes: 因命中已有块而节省的字节（跨任务全局复用）；
    - 首次出现的新块会写入 .dedup_store 物理落盘。
    """
    if not data:
        return {"saved_bytes": 0, "blocks": 0, "new_blocks": 0,
                "stored_path": None}
    if int(block_size) <= 0:
        raise ValueError("block_size 必须大于 0")
    return _dedup_chunks((data[i:i + block_size] for i in range(0, len(data), block_size)),
                         task_id, set_id, pool)


def _dedup_chunks(chunks, task_id, set_id, pool: str = None):
    # pool 允许传 "job" → 解析成 job:<task_id>，否则两个任务都写进同名 "job" 池
    # 会互相命中（真机验证时踩到：job:2 与 job:3 应互不命中）。
    pool = resolve_pool(pool, task_id)
    store = _store_dir()
    saved = blocks = new_blocks = phys_reused = 0
    for chunk in chunks:
        h = _block_hash(chunk)
        phys = os.path.join(store, h[:2], h)
        # 锁覆盖块落盘和索引记账；不同备份文件的逐块操作可交替推进。
        with locked(store):
            valid = False
            if os.path.isfile(phys):
                with open(phys, "rb") as existing:
                    raw = existing.read(len(chunk) + 1)
                valid = len(raw) == len(chunk) and _block_hash(raw) == h
            if not valid:
                _atomic_write(phys, chunk)
                new_blocks += 1
            # 两个口径必须分开（真机验证时踩到）：
            #   - saved_bytes：**本池索引命中**省下的字节（专属池「自己省了多少」）
            #   - phys_reused_bytes：物理块已存在而省下的盘（跨池共享，content-addressed）
            # 混在一起会让「job:2 与 job:3 应互不命中」看起来失败，实际是物理块复用。
            hit = _upsert_block(h, len(chunk), task_id, set_id, phys, pool)
            # 只有「物理块本来就在且内容校验通过」才算节省：
            # 块被损坏后重建（valid=False）虽然索引里已登记，但这次确实写了盘，
            # 记成 saved 会让「去重节省率」虚高（2026-11-29 测试抓到）。
            if hit and valid:
                saved += int(hit)
            if valid:
                phys_reused += len(chunk)
            blocks += 1
    return {"saved_bytes": saved, "phys_reused_bytes": phys_reused,
            "blocks": blocks, "new_blocks": new_blocks, "stored_path": store,
            "pool": pool}


def dedup_file(path: str, task_id=None, set_id=None,
               block_size: int = DEFAULT_BLOCK_SIZE) -> Dict:
    """对文件做流式切片重删，复用前验证物理块，写入采用原子替换。"""
    if int(block_size) <= 0:
        raise ValueError("block_size 必须大于 0")
    if not os.path.isfile(path):
        return {"saved_bytes": 0, "blocks": 0, "new_blocks": 0,
                "stored_path": None, "error": "missing"}
    with open(path, "rb") as stream:
        return _dedup_chunks(iter(lambda: stream.read(block_size), b""), task_id, set_id)


def global_stats(pool: str = None) -> Dict:
    """重删统计（参照白皮书"全局重删比"指标）；``pool`` 给定时只统计该池。"""
    _ensure_pool_column()
    if pool:
        row = db.query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS raw, "
            "COALESCE(SUM(ref_count),0) AS refs, "
            "COALESCE(SUM(size_bytes * ref_count),0) AS logical "
            "FROM dedup_index WHERE COALESCE(NULLIF(pool,''),'global')=?",
            (str(pool),))
    else:
        row = db.query_one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS raw, "
            "COALESCE(SUM(ref_count),0) AS refs, "
            "COALESCE(SUM(size_bytes * ref_count),0) AS logical "
            "FROM dedup_index")
    n = int(row["n"] or 0)
    raw = int(row["raw"] or 0)
    refs = int(row["refs"] or 0)
    # 逻辑总量 = 各块原始大小 × 引用次数；物理总量 = 各块原始大小（只存一份）
    logical = int(row["logical"] or 0)
    physical = raw
    if logical > 0 and physical > 0:
        ratio = (1 - physical / logical) * 100.0
    else:
        ratio = 0.0
    total_saved = max(logical - physical, 0)
    return {
        "unique_blocks": n,
        "total_references": refs,
        "logical_bytes": logical,
        "physical_bytes": physical,
        "saved_bytes": total_saved,
        "dedup_ratio_pct": round(ratio, 2),
    }


def reset_index() -> int:
    """清空重删索引（仅测试/运维使用）。返回删除的索引条数。"""
    store = _store_dir()
    with locked(store):
        row = db.query_one("SELECT COUNT(*) AS n FROM dedup_index")
        n = int(row["n"] or 0)
        db.execute("DELETE FROM dedup_index")
        removed = 0
        if os.path.isdir(store):
            for root, _dirs, files in os.walk(store):
                for fn in files:
                    if fn == ".store.lock":
                        continue
                    try:
                        os.remove(os.path.join(root, fn))
                        removed += 1
                    except OSError:
                        pass
        return n
