# -*- coding: utf-8 -*-
"""标签管理（对标鼎甲 DBackup「6.3 标签管理」）。

用途：任务/记录/主机等实体统一打标签，用于**分组筛选、批量运维、报表口径**
（例如"核心生产""信创改造""等保三级"）。

设计：
- 标签是独立实体（`tags`），不是任务上的逗号字符串——否则改名/合并/统计都要
  扫全表，也无法知道"某标签下有哪些实体"；
- 关联表 `tag_links` 用 (entity_type, entity_id) 泛化，任务/记录/主机共用一套；
- 打标签时标签不存在则自动创建（现场习惯：随手输入新标签）；
- 删除标签先删关联（不留悬空引用）。
"""
import logging
import re
import time
from typing import Iterable, List, Optional

from core import db

logger = logging.getLogger(__name__)

#: 支持的实体类型（新增类型只需在此登记，API 会做校验）
ENTITY_TYPES = ("task", "record", "host")

MAX_NAME_LEN = 32
_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_CTRL_RE = re.compile(r"[\x00-\x1f]")


# --------------------------------------------------------------------------- 表
def _ensure_table() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS tags (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        color TEXT DEFAULT '#2F7BFF',
        note TEXT,
        created_at TEXT
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS tag_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tag_id INTEGER NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id INTEGER NOT NULL,
        created_at TEXT
    )""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tag_link_unique "
               "ON tag_links(tag_id, entity_type, entity_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_tag_link_entity "
               "ON tag_links(entity_type, entity_id)")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def normalize_name(name: str) -> str:
    """标签名规整：去空白/控制字符，限长 32。"""
    n = _CTRL_RE.sub("", str(name or "")).strip()
    n = re.sub(r"\s{2,}", " ", n)
    if not n:
        raise ValueError("标签名不能为空")
    if len(n) > MAX_NAME_LEN:
        raise ValueError("标签名最长 %d 个字符" % MAX_NAME_LEN)
    return n


def _check_entity(entity_type: str) -> str:
    et = str(entity_type or "").strip().lower()
    if et not in ENTITY_TYPES:
        raise ValueError("entity_type 只能是 %s" % "、".join(ENTITY_TYPES))
    return et


# --------------------------------------------------------------------------- CRUD
def create(name: str, color: str = "", note: str = "") -> dict:
    _ensure_table()
    nm = normalize_name(name)
    if color and not _COLOR_RE.match(color):
        raise ValueError("颜色必须是 #RRGGBB")
    row = db.query_one("SELECT * FROM tags WHERE name=?", (nm,))
    if row:
        return dict(row)
    tid = db.execute("INSERT INTO tags(name,color,note,created_at) VALUES(?,?,?,?)",
                     (nm, color or "#2F7BFF", (note or "")[:200], _now()))
    return dict(db.query_one("SELECT * FROM tags WHERE id=?", (int(tid),)) or {})


def update(tag_id: int, name: str = "", color: str = "", note: str = "") -> dict:
    _ensure_table()
    row = db.query_one("SELECT * FROM tags WHERE id=?", (int(tag_id),))
    if not row:
        raise ValueError("标签不存在: %s" % tag_id)
    sets, params = [], []
    if name:
        nm = normalize_name(name)
        dup = db.query_one("SELECT id FROM tags WHERE name=? AND id<>?", (nm, int(tag_id)))
        if dup:
            raise ValueError("标签名已存在: %s" % nm)
        sets.append("name=?")
        params.append(nm)
    if color:
        if not _COLOR_RE.match(color):
            raise ValueError("颜色必须是 #RRGGBB")
        sets.append("color=?")
        params.append(color)
    if note is not None and note != "":
        sets.append("note=?")
        params.append(note[:200])
    if sets:
        params.append(int(tag_id))
        db.execute("UPDATE tags SET %s WHERE id=?" % ",".join(sets), tuple(params))
    return dict(db.query_one("SELECT * FROM tags WHERE id=?", (int(tag_id),)) or {})


def delete(tag_id: int) -> dict:
    _ensure_table()
    row = db.query_one("SELECT * FROM tags WHERE id=?", (int(tag_id),))
    if not row:
        raise ValueError("标签不存在: %s" % tag_id)
    db.execute("DELETE FROM tag_links WHERE tag_id=?", (int(tag_id),))
    db.execute("DELETE FROM tags WHERE id=?", (int(tag_id),))
    return {"deleted": int(tag_id), "name": row.get("name")}


def list_tags(with_count: bool = True) -> List[dict]:
    _ensure_table()
    rows = [dict(r) for r in db.query("SELECT * FROM tags ORDER BY name")]
    if with_count:
        cnt = {}
        for r in db.query("SELECT tag_id, entity_type, COUNT(*) AS n FROM tag_links "
                          "GROUP BY tag_id, entity_type"):
            cnt.setdefault(int(r["tag_id"]), {})[r["entity_type"]] = int(r["n"])
        for t in rows:
            per = cnt.get(int(t["id"]), {})
            t["counts"] = per
            t["total"] = sum(per.values())
    return rows


def get_by_name(name: str) -> Optional[dict]:
    _ensure_table()
    try:
        nm = normalize_name(name)
    except ValueError:
        return None
    row = db.query_one("SELECT * FROM tags WHERE name=?", (nm,))
    return dict(row) if row else None


# --------------------------------------------------------------------------- 关联
def attach(entity_type: str, ids: Iterable[int], tags: Iterable[str],
           replace: bool = False) -> dict:
    """给一批实体打标签（标签不存在则创建）。replace=True 时先清空原有标签。"""
    _ensure_table()
    et = _check_entity(entity_type)
    id_list = [int(i) for i in (ids or []) if str(i).strip().isdigit()]
    if not id_list:
        raise ValueError("ids 不能为空")
    names = [normalize_name(t) for t in (tags or []) if str(t).strip()]
    if not names:
        raise ValueError("tags 不能为空")
    created = []
    tag_ids = []
    for nm in names:
        row = get_by_name(nm)
        if row:
            tag_ids.append(int(row["id"]))
        else:
            row = create(nm)
            created.append(nm)
            tag_ids.append(int(row["id"]))
    linked = 0
    now = _now()
    for eid in id_list:
        if replace:
            db.execute("DELETE FROM tag_links WHERE entity_type=? AND entity_id=?",
                       (et, eid))
        for tid in tag_ids:
            exists = db.query_one(
                "SELECT id FROM tag_links WHERE tag_id=? AND entity_type=? AND entity_id=?",
                (tid, et, eid))
            if exists:
                continue
            db.execute("INSERT INTO tag_links(tag_id,entity_type,entity_id,created_at) "
                       "VALUES(?,?,?,?)", (tid, et, eid, now))
            linked += 1
    return {"entity_type": et, "entities": len(id_list), "tags": names,
            "created_tags": created, "linked": linked}


def detach(entity_type: str, ids: Iterable[int], tags: Iterable[str] = None) -> dict:
    """解除标签；tags 为空则清空这些实体的全部标签。"""
    _ensure_table()
    et = _check_entity(entity_type)
    id_list = [int(i) for i in (ids or []) if str(i).strip().isdigit()]
    if not id_list:
        raise ValueError("ids 不能为空")
    removed = 0
    names = [normalize_name(t) for t in (tags or []) if str(t).strip()]
    for eid in id_list:
        if names:
            for nm in names:
                row = get_by_name(nm)
                if not row:
                    continue
                removed += db.execute_rowcount(
                    "DELETE FROM tag_links WHERE tag_id=? AND entity_type=? AND entity_id=?",
                    (int(row["id"]), et, eid))
        else:
            removed += db.execute_rowcount(
                "DELETE FROM tag_links WHERE entity_type=? AND entity_id=?", (et, eid))
    return {"entity_type": et, "entities": len(id_list),
            "detached": removed, "tags": names}


def for_entity(entity_type: str, entity_id: int) -> List[dict]:
    _ensure_table()
    et = _check_entity(entity_type)
    rows = db.query(
        "SELECT t.* FROM tags t JOIN tag_links l ON l.tag_id=t.id "
        "WHERE l.entity_type=? AND l.entity_id=? ORDER BY t.name", (et, int(entity_id)))
    return [dict(r) for r in rows]


def entity_ids(entity_type: str, tag_name: str) -> List[int]:
    """按标签取实体 id（任务列表筛选/批量运维用）。"""
    _ensure_table()
    et = _check_entity(entity_type)
    row = get_by_name(tag_name)
    if not row:
        return []
    rows = db.query("SELECT entity_id FROM tag_links WHERE tag_id=? AND entity_type=? "
                    "ORDER BY entity_id", (int(row["id"]), et))
    return [int(r["entity_id"]) for r in rows]


def annotate(entity_type: str, rows: Iterable[dict], key: str = "id") -> List[dict]:
    """批量给实体行附加 tags 字段（列表页展示用，避免 N+1 查询）。"""
    _ensure_table()
    et = _check_entity(entity_type)
    items = [dict(r) for r in (rows or [])]
    ids = [int(r[key]) for r in items if str(r.get(key) or "").isdigit()]
    if not ids:
        for r in items:
            r["tags"] = []
        return items
    ph = ",".join("?" * len(ids))
    links = db.query(
        "SELECT l.entity_id, t.name, t.color FROM tag_links l JOIN tags t ON t.id=l.tag_id "
        "WHERE l.entity_type=? AND l.entity_id IN (%s) ORDER BY t.name" % ph,
        tuple([et] + ids))
    bucket = {}
    for l in links:
        bucket.setdefault(int(l["entity_id"]), []).append(
            {"name": l["name"], "color": l["color"]})
    for r in items:
        r["tags"] = bucket.get(int(r[key]), [])
    return items


def stats() -> dict:
    _ensure_table()
    tags = list_tags()
    per_type = {}
    for r in db.query("SELECT entity_type, COUNT(*) AS n FROM tag_links "
                      "GROUP BY entity_type"):
        per_type[r["entity_type"]] = int(r["n"])
    return {"tags": len(tags), "links": sum(int(v) for v in per_type.values()),
            "by_entity": per_type,
            "top": sorted(tags, key=lambda t: -int(t.get("total") or 0))[:10]}
