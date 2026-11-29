# -*- coding: utf-8 -*-
"""源端 DDL 变更同步（binlog QueryEvent → 目标端结构跟随）。

为什么需要它：实时同步只订阅行事件时，源端 `ALTER TABLE` 之后目标端结构不再
匹配，后续行事件的列集与目标表错位 → 每批写入报错，直到错误数累积中止。
本模块把 DDL 解析成结构化意图，并在目标端执行**等价**动作。

安全边界（诚实声明）：
- 同族（MySQL→MySQL 系）：原语句直通执行；
- 跨族：只自动处理可安全推导的 `ADD COLUMN` / `DROP COLUMN` / `RENAME TABLE`；
  `MODIFY/CHANGE COLUMN`（类型变更）与 `CREATE/DROP/TRUNCATE TABLE` 只记录告警，
  不自动执行——类型收窄/删表会造成不可逆的数据损失，必须人工评估；
- 高危语句可通过 `flink_config.ddl_allow_destructive=true` 显式放开。
"""
import logging
import re
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_MYSQL_FAMILY = ("mysql", "mariadb", "tidb", "oceanbase")
_DDL_SKIP_PREFIX = ("BEGIN", "COMMIT", "ROLLBACK", "START TRANSACTION", "SET ",
                    "USE ", "INSERT", "UPDATE", "DELETE", "REPLACE", "SAVEPOINT")

# 表名：支持 `db`.`t` / "schema"."t" / db.t / t 四类写法
_TABLE = (r"((?:[`\"\[]?[A-Za-z0-9_$]+[`\"\]]?\.)*"
          r"[`\"\[]?[A-Za-z0-9_$]+[`\"\]]?)")
_IDENT = r"[`\"\[]?([A-Za-z0-9_$]+)[`\"\]]?"
# ADD 后面这些是索引/约束而非列
_ADD_NON_COLUMN = r"(?!INDEX\b|KEY\b|CONSTRAINT\b|UNIQUE\b|PRIMARY\b|FOREIGN\b|CHECK\b|FULLTEXT\b|SPATIAL\b)"


def _bare(name: str) -> str:
    """去掉库/schema 前缀与引用符，只留表名。"""
    s = str(name or "").strip().strip("`\"[]")
    return s.split(".")[-1].strip("`\"[]")


def parse_ddl(query: str) -> Optional[Dict[str, Any]]:
    """解析单条 DDL 语句；非 DDL/无法识别返回 None。"""
    q = " ".join(str(query or "").split())
    if not q:
        return None
    up = q.upper()
    if up.startswith(_DDL_SKIP_PREFIX):
        return None

    m = re.match(r"ALTER\s+TABLE\s+" + _TABLE + r"\s+(.*)$", q, re.I | re.S)
    if m:
        table = _bare(m.group(1))
        body = m.group(2).strip()
        if re.match(r"ADD\s+(?:COLUMN\s+)?" + _ADD_NON_COLUMN, body, re.I):
            cm = re.match(r"ADD\s+(?:COLUMN\s+)?" + _IDENT, body, re.I)
            return {"kind": "add_column", "table": table,
                    "column": _bare(cm.group(1)) if cm else "", "sql": q}
        if re.match(r"DROP\s+(COLUMN\s+)?", body, re.I):
            cm = re.match(r"DROP\s+(?:COLUMN\s+)?" + _IDENT, body, re.I)
            return {"kind": "drop_column", "table": table,
                    "column": _bare(cm.group(1)) if cm else "", "sql": q}
        if re.match(r"(MODIFY|CHANGE)\s+", body, re.I):
            return {"kind": "modify_column", "table": table, "sql": q}
        if re.match(r"RENAME\s+(TO|AS)\s+", body, re.I):
            nm = re.match(r"RENAME\s+(?:TO|AS)\s+" + _IDENT, body, re.I)
            return {"kind": "rename_table", "table": table,
                    "to": _bare(nm.group(1)) if nm else "", "sql": q}
        return {"kind": "alter_other", "table": table, "sql": q}

    m = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?" + _TABLE, q, re.I)
    if m:
        return {"kind": "create_table", "table": _bare(m.group(1)), "sql": q}

    m = re.match(r"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?" + _TABLE, q, re.I)
    if m:
        return {"kind": "drop_table", "table": _bare(m.group(1)), "sql": q}

    m = re.match(r"TRUNCATE\s+(?:TABLE\s+)?" + _TABLE, q, re.I)
    if m:
        return {"kind": "truncate_table", "table": _bare(m.group(1)), "sql": q}

    m = re.match(r"RENAME\s+TABLE\s+" + _TABLE + r"\s+TO\s+" + _TABLE, q, re.I)
    if m:
        return {"kind": "rename_table", "table": _bare(m.group(1)),
                "to": _bare(m.group(2)), "sql": q}
    return None


def _same_family(src: str, tgt: str) -> bool:
    return (src or "").lower() in _MYSQL_FAMILY and (tgt or "").lower() in _MYSQL_FAMILY


def _target_type(writer: Any, col: Any) -> str:
    """用目标 writer 的类型映射把源列定义翻成目标类型。"""
    for attr in ("_map_to_pg_type", "_map_to_mysql_type", "_map_to_dm_type",
                 "_map_to_oracle_type", "_map_to_mssql_type"):
        fn = getattr(writer, attr, None)
        if callable(fn):
            try:
                return str(fn(col) or "")
            except Exception:       # noqa: BLE001
                return ""
    return ""


def apply_ddl(cfg: Any, ddl: Dict[str, Any], writer: Any, conn: Any) -> Dict[str, Any]:
    """在目标端执行等价 DDL（幂等/保守），返回 {applied, kind, message}。"""
    from . import registry

    kind = str(ddl.get("kind") or "")
    table = str(ddl.get("table") or "")
    conf = getattr(cfg, "flink_config", None) or {}
    allow_destructive = bool(conf.get("ddl_allow_destructive", False))
    src_t = (getattr(cfg, "src_db_type", "") or "").lower()
    tgt_t = (getattr(cfg, "tgt_db_type", "") or "").lower()

    if not table:
        return {"applied": False, "kind": kind, "message": "未能解析表名，已跳过"}
    if kind in ("drop_table", "truncate_table") and not allow_destructive:
        return {"applied": False, "kind": kind,
                "message": "高危 DDL（DROP/TRUNCATE）未执行；"
                           "如需自动执行请设 flink_config.ddl_allow_destructive=true"}

    # 单表任务用 target_table（异名同步），多表任务按同名
    _tbl = cfg.target_table if (getattr(cfg, "target_table", None)
                                and not getattr(cfg, "source_tables_list", None)) else table

    def _exec(sql: str) -> None:
        cur = conn.cursor()
        try:
            cur.execute(sql)
            conn.commit()
        finally:
            try:
                cur.close()
            except Exception:       # noqa: BLE001
                pass

    # ---- 同族：语句直通 ----
    if _same_family(src_t, tgt_t):
        try:
            _exec(ddl["sql"])
            return {"applied": True, "kind": kind,
                    "message": "已同族直通执行: %s" % ddl["sql"][:160]}
        except Exception as exc:    # noqa: BLE001
            try:
                conn.rollback()
            except Exception:       # noqa: BLE001
                pass
            return {"applied": False, "kind": kind,
                    "message": "目标端执行失败: %s" % str(exc)[:200]}

    # ---- 跨族：只做可安全推导的动作 ----
    if kind not in ("add_column", "drop_column", "rename_table"):
        return {"applied": False, "kind": kind,
                "message": "跨库型 DDL 未自动执行（%s 需人工评估）：%s"
                           % (kind, ddl.get("sql", "")[:120])}

    plugin = getattr(writer, "plugin", None)
    table_ref = (writer._table_ref(_tbl) if hasattr(writer, "_table_ref")
                 else _tbl)

    try:
        if kind == "rename_table":
            new_name = str(ddl.get("to") or "")
            if not new_name:
                return {"applied": False, "kind": kind, "message": "未能解析重命名目标表"}
            _exec("ALTER TABLE %s RENAME TO %s" % (
                table_ref, plugin.quote_identifier(new_name) if plugin else new_name))
            return {"applied": True, "kind": kind,
                    "message": "目标表已重命名为 %s" % new_name}

        if kind == "drop_column":
            cname = str(ddl.get("column") or "")
            if not cname:
                return {"applied": False, "kind": kind, "message": "未能解析列名"}
            q = (plugin.normalize_identifier(cname, getattr(cfg, "field_ide", "origin"))
                 if plugin else cname)
            _exec("ALTER TABLE %s DROP COLUMN %s" % (
                table_ref, plugin.quote_identifier(q) if plugin else q))
            return {"applied": True, "kind": kind,
                    "message": "目标表已删除列 %s" % cname}

        # add_column：读源端最新列定义，用目标 writer 的类型映射
        cname = str(ddl.get("column") or "")
        reader = registry.create_reader(cfg.src_db_type, cfg)
        src_conn = reader.connect()
        try:
            cols = reader.list_columns(table)
        finally:
            try:
                reader.close(conn=src_conn)
            except Exception:       # noqa: BLE001
                pass
        col = next((c for c in (cols or [])
                    if str(getattr(c, "name", "")).lower() == cname.lower()), None)
        if col is None:
            return {"applied": False, "kind": kind,
                    "message": "源端未找到新增列 %s 的定义，已跳过" % cname}
        ctype = _target_type(writer, col)
        if not ctype:
            return {"applied": False, "kind": kind,
                    "message": "目标 writer 无类型映射，未执行 ADD COLUMN"}
        q = (plugin.normalize_identifier(col.name, getattr(cfg, "field_ide", "origin"))
             if plugin else col.name)
        qn = plugin.quote_identifier(q) if plugin else q
        _exec("ALTER TABLE %s ADD COLUMN %s %s" % (table_ref, qn, ctype))
        note = ""
        if not getattr(col, "nullable", True):
            # 已有数据行无法满足 NOT NULL（且无默认值）→ 先允许 NULL，避免整表 DDL 失败
            note = "（源列为 NOT NULL，但目标端已有数据，暂建为可空，请人工补约束）"
        return {"applied": True, "kind": kind,
                "message": "目标表已新增列 %s %s%s" % (col.name, ctype, note)}
    except Exception as exc:        # noqa: BLE001
        try:
            conn.rollback()
        except Exception:           # noqa: BLE001
            pass
        return {"applied": False, "kind": kind,
                "message": "目标端 DDL 执行失败: %s" % str(exc)[:200]}
