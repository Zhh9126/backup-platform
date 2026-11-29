# -*- coding: utf-8 -*-
"""站内通知中心（铃铛）：备份/恢复结果、告警与系统事件的统一收件箱。

设计要点：

* **所有功能共用一张表**：``category`` 区分来源（backup / restore / alert /
  system / cdp …），``level`` 表示结果（success / failure / warning / info）。
  这样顶部一个铃铛就能覆盖"所有功能的通知"，不必每个模块自己做一套红点。
* **已读语义**：``read_at`` 为空即未读；未读数 = ``COUNT(*) WHERE read_at IS NULL``。
  支持单条已读、批量已读、全部已读，也支持重新置为未读（误点可撤回）。
* **去重**：``dedupe_key`` 唯一。同一条备份记录重跑收尾逻辑不会刷出两条通知
  （Webhook 重试、恢复重入等场景会重复触发收尾）。
* **不阻塞主链路**：任何异常只记日志，绝不影响备份/恢复结果。
"""
from __future__ import annotations

import logging
import time
from typing import Iterable, List, Optional

import core.db as db

logger = logging.getLogger(__name__)

CATEGORIES = ("backup", "restore", "alert", "system", "cdp", "other")
LEVELS = ("success", "failure", "warning", "info")
DEFAULT_KEEP = 2000


def _ensure_table() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        category TEXT DEFAULT 'other',
        level TEXT DEFAULT 'info',
        title TEXT NOT NULL,
        body TEXT,
        ref_type TEXT DEFAULT '',
        ref_id INTEGER,
        link TEXT DEFAULT '',
        actor TEXT DEFAULT '',
        dedupe_key TEXT,
        created_at TEXT,
        read_at TEXT,
        read_by TEXT DEFAULT ''
    )""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_notif_dedupe "
               "ON notifications(dedupe_key)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_notif_unread "
               "ON notifications(read_at, id)")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def create(category: str = "other", level: str = "info", title: str = "",
           body: str = "", ref_type: str = "", ref_id: Optional[int] = None,
           link: str = "", actor: str = "", dedupe_key: str = "") -> int:
    """写一条通知，返回 id（去重命中时返回 0）。异常不外溢。"""
    try:
        _ensure_table()
        cat = (category or "other").strip().lower()
        if cat not in CATEGORIES:
            cat = "other"
        lv = (level or "info").strip().lower()
        if lv not in LEVELS:
            lv = "info"
        title = (title or "").strip() or "（无标题）"
        # execute() 返回 lastrowid，无法区分"去重命中"，这里用 rowcount 判定，
        # 再按 dedupe_key 反查 id（dedupe_key 为空时取最新一条）。
        n = db.execute_rowcount(
            "INSERT OR IGNORE INTO notifications(category, level, title, body,"
            " ref_type, ref_id, link, actor, dedupe_key, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cat, lv, title[:300], (body or "")[:4000], ref_type or "",
             int(ref_id) if ref_id else None, link or "", actor or "",
             dedupe_key or None, _now()))
        if not n:
            return 0                      # 去重命中：已有同一事件的通知
        row = db.query_one(
            "SELECT id FROM notifications WHERE dedupe_key IS ? "
            "ORDER BY id DESC LIMIT 1", (dedupe_key or None,))
        return int((row or {}).get("id") or 0)
    except Exception as exc:      # noqa: BLE001 - 通知失败绝不影响主流程
        logger.warning("[notifications] 写入失败（忽略）: %s", str(exc)[:200])
        return 0


def notify_backup(task: dict, record_id: int, success: bool, message: str = "",
                  size_bytes: int = 0) -> int:
    """备份结果通知（调度与手动触发共用）。"""
    task = task or {}
    name = task.get("name") or ("任务 %s" % task.get("id"))
    return create(
        category="backup",
        level="success" if success else "failure",
        title=("备份成功：%s" if success else "备份失败：%s") % name,
        body=(message or "")[:1000],
        ref_type="backup_record", ref_id=int(record_id) if record_id else None,
        link="/records?record_id=%s" % record_id if record_id else "/records",
        dedupe_key="backup:%s" % record_id if record_id else "")


def notify_restore(record: dict, task: dict, restore_id: int, success: bool,
                   message: str = "") -> int:
    """恢复结果通知。"""
    task = task or {}
    name = task.get("name") or ("任务 %s" % (task.get("id") or ""))
    return create(
        category="restore",
        level="success" if success else "failure",
        title=("恢复成功：%s" if success else "恢复失败：%s") % name,
        body=(message or "")[:1000],
        ref_type="restore_record", ref_id=int(restore_id) if restore_id else None,
        link="/restore-records" if restore_id else "/restore",
        dedupe_key="restore:%s" % restore_id if restore_id else "")


def list_notifications(status: str = "all", category: str = "",
                       limit: int = 50, offset: int = 0) -> List[dict]:
    _ensure_table()
    where, params = [], []
    st = (status or "all").strip().lower()
    if st == "unread":
        where.append("read_at IS NULL")
    elif st == "read":
        where.append("read_at IS NOT NULL")
    if category:
        where.append("category=?")
        params.append(category.strip().lower())
    sql = "SELECT * FROM notifications"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params += [max(1, min(int(limit or 50), 500)), max(0, int(offset or 0))]
    rows = [dict(r) for r in db.query(sql, tuple(params))]
    for r in rows:
        r["unread"] = not r.get("read_at")
    return rows


def unread_count(category: str = "") -> int:
    _ensure_table()
    if category:
        row = db.query_one(
            "SELECT COUNT(*) n FROM notifications WHERE read_at IS NULL "
            "AND category=?", (category.strip().lower(),))
    else:
        row = db.query_one(
            "SELECT COUNT(*) n FROM notifications WHERE read_at IS NULL")
    return int((row or {}).get("n") or 0)


def summary() -> dict:
    """铃铛角标所需的最小信息（未读总数 + 分类未读）。"""
    _ensure_table()
    rows = db.query(
        "SELECT category, COUNT(*) n FROM notifications WHERE read_at IS NULL "
        "GROUP BY category")
    by_cat = {r["category"]: int(r["n"] or 0) for r in rows}
    return {"unread": sum(by_cat.values()), "by_category": by_cat}


def mark_read(ids: Optional[Iterable[int]] = None, all_unread: bool = False,
              reader: str = "") -> int:
    """标记已读：``all_unread=True`` 时全部已读，否则按 id 列表。返回影响行数。"""
    _ensure_table()
    now = _now()
    if all_unread:
        return int(db.execute_rowcount(
            "UPDATE notifications SET read_at=?, read_by=? "
            "WHERE read_at IS NULL", (now, reader or "")) or 0)
    ids = [int(i) for i in (ids or []) if str(i).strip().isdigit()]
    if not ids:
        return 0
    n = 0
    for i in ids:
        n += int(db.execute_rowcount(
            "UPDATE notifications SET read_at=?, read_by=? "
            "WHERE id=? AND read_at IS NULL", (now, reader or "", i)) or 0)
    return n


def mark_unread(ids: Optional[Iterable[int]] = None) -> int:
    """重新置为未读（误点撤回）。"""
    _ensure_table()
    ids = [int(i) for i in (ids or []) if str(i).strip().isdigit()]
    n = 0
    for i in ids:
        n += int(db.execute_rowcount(
            "UPDATE notifications SET read_at=NULL, read_by='' "
            "WHERE id=? AND read_at IS NOT NULL", (i,)) or 0)
    return n


def delete(ids: Optional[Iterable[int]] = None, all_items: bool = False) -> int:
    _ensure_table()
    if all_items:
        return int(db.execute_rowcount("DELETE FROM notifications") or 0)
    ids = [int(i) for i in (ids or []) if str(i).strip().isdigit()]
    n = 0
    for i in ids:
        n += int(db.execute_rowcount(
            "DELETE FROM notifications WHERE id=?", (i,)) or 0)
    return n


def prune(keep: int = DEFAULT_KEEP) -> int:
    """只保留最近 keep 条（防止无限增长）。"""
    _ensure_table()
    row = db.query_one("SELECT COUNT(*) n FROM notifications")
    total = int((row or {}).get("n") or 0)
    keep = max(100, int(keep or DEFAULT_KEEP))
    if total <= keep:
        return 0
    excess = total - keep
    return int(db.execute_rowcount(
        "DELETE FROM notifications WHERE id IN (SELECT id FROM notifications "
        "ORDER BY id ASC LIMIT ?)", (excess,)) or 0)
