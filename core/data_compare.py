# -*- coding: utf-8 -*-
"""数据对比引擎：验证恢复后的备份数据与原生产库的一致性。

对比策略（逐表三级递进）：
1. 表清单比对：任务指定表清单，或默认取两端共有的基础表；
2. 行数比对：SELECT COUNT(*)；
3. 校验和比对（可选，enable_checksum）：对全表所有列做聚合哈希
   （MySQL=CRC32 / PostgreSQL=hashtext / Oracle=ORA_HASH，跨版本通用语法）；
4. 抽样行比对：按第一列排序取前 N 行，逐行逐列比对。

连接方式（与平台约束一致）：
- 优先原生直连（core/native_conn.py：pymysql/psycopg2/oracledb/dmPython，无 Java 依赖）；
- 原生驱动缺失时回退 JDBC 桥接（core/jdbc.py，可选：需本机 JRE 与 drivers/ 驱动）；
- 均不可用时任务失败并在报告中给出原因。

设计约束：
- 不做全表内存载入（区别于 sync/schema_compare.CrossDBVerifier），一切比对下推为 SQL；
- Oracle 兼容 11g：采样用 ROWNUM 子查询，不使用 12c+ 的 FETCH FIRST；
- 单表失败不中断整体，逐表落盘到报告。
"""
import re
import time
import logging
from typing import Optional

from core import db
from core import models

logger = logging.getLogger(__name__)

_SAFE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#]*$")

# 行值归一化时 None 的占位符（避免与空串混淆）
_NULL_MARK = "~N"

# ---- 库型家族 ----
# 2026-11-27：此前每个分支只判断 postgresql/kingbase、mysql/mariadb，
# 导致同协议的信创库（openGauss/磐维/瀚高/优炫、TiDB/OceanBase）走 else
# 直接抛「暂不支持」——引擎明明支持备份恢复，对比却做不了。
# 下面按"SQL 方言家族"归一，新增同族库只改这里一处。
_PG_FAMILY = ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb")
_MYSQL_FAMILY = ("mysql", "mariadb", "tidb", "oceanbase")
_ORACLE_FAMILY = ("oracle", "dameng")
_MSSQL_FAMILY = ("sqlserver", "mssql")


# ---------------------------------------------------------------------------
# 连接适配层
# ---------------------------------------------------------------------------
def _open_conn(cfg: dict):
    """按端配置打开数据库连接（DB-API），调用方负责 close。

    顺序：原生直连（core/native_conn.py，无 Java 依赖）→ JDBC 兜底。
    """
    db_type = (cfg.get("db_type") or "").lower()
    host = cfg.get("host") or ""
    port = int(cfg.get("port") or 0)
    user = cfg.get("username") or ""
    pwd = cfg.get("password") or ""
    database = cfg.get("database") or ""
    last_err = None

    # 原生直连优先（pymysql / psycopg2 / oracledb / dmPython）
    from core import native_conn
    try:
        return native_conn.connect(db_type, host, port, database, user, pwd)
    except native_conn.DriverUnavailable as e:
        last_err = e
    except Exception as e:
        raise ConnectionError(
            f"无法建立 {db_type} 连接 {host}:{port}/{database}: {e}") from e

    # JDBC 兜底（mysql/pg/oracle/kingbase/dameng，需本机 JRE + drivers/ jar）
    try:
        from core import jdbc
        return jdbc.connect(db_type, host, port, database, user, pwd)
    except Exception as e:
        last_err = last_err or e

    raise ConnectionError(
        f"无法建立 {db_type} 连接 {host}:{port}/{database}: {last_err}")


def _side_cfg(task: dict, side: str) -> dict:
    """从任务行提取某一端的连接配置。"""
    return {
        "db_type": task.get(side + "_db_type"),
        "host": task.get(side + "_host"),
        "port": task.get(side + "_port"),
        "username": task.get(side + "_username"),
        "password": task.get(side + "_password"),
        "database": task.get(side + "_database"),
        "schema": task.get(side + "_schema"),
    }


# ---------------------------------------------------------------------------
# 方言辅助（标识符 / 元数据 / 聚合 SQL）
# ---------------------------------------------------------------------------
def _qident(db_type: str, *parts: str) -> str:
    """生成带引用的限定表名。输入均来自库内元数据或白名单校验。"""
    db_type = (db_type or "").lower()
    # JDBC 通道标识符可能为 java.lang.String，统一归一为 python str
    parts = [str(p) for p in parts if p]
    if db_type in _MYSQL_FAMILY:
        return ".".join("`" + p.replace("`", "``") + "`" for p in parts)
    if db_type in _MSSQL_FAMILY:
        # SQL Server 标识符用方括号；] 需转义为 ]]
        return ".".join("[" + p.replace("]", "]]") + "]" for p in parts)
    if db_type in _ORACLE_FAMILY:
        # Oracle/DM 标识符未加引号时不区分大小写（自动解析为大写）。来自源端
        # 清单的小写名（如 mysql 的 id/name）若带引号引用会保留小写 →
        # ORA-00904/00942。安全字符集内一律不带引号并统一大写；其余回退带引号。
        out = []
        for p in parts:
            if _SAFE_IDENT.match(p):
                out.append(p.upper())
            else:
                out.append('"' + p.replace('"', '""') + '"')
        return ".".join(out)
    return ".".join('"' + p.replace('"', '""') + '"' for p in parts)


def _lit_ident(db_type: str, ident: str) -> str:
    """拼接进 SQL 字面量的标识符（仅允许出现在 Oracle 无绑定场景）。"""
    if not _SAFE_IDENT.match(ident or ""):
        raise ValueError(f"非法标识符: {ident!r}")
    return ident


def _list_tables(conn, db_type: str, database: str, schema: str) -> list:
    """列出库/模式下的基础表名（大写不敏感归一）。"""
    cur = conn.cursor()
    db_type = (db_type or "").lower()
    try:
        if db_type in _MYSQL_FAMILY:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=%s AND table_type='BASE TABLE' "
                "ORDER BY table_name", (database,))
        elif db_type in _PG_FAMILY:
            # schema 名来自用户配置，白名单校验后内联（避免 psycopg2 LIKE 字面量 % 转义问题）
            sch = schema or "public"
            if not _SAFE_IDENT.match(sch):
                raise ValueError(f"非法 schema: {sch!r}")
            try:
                # 分区表感知：父表（relkind='p'）保留，分区子表（relkind='r'
                # 且 relispartition=true）排除——否则父表+子表会被重复对比。
                # 金仓 V9/PG10+ 均有 relispartition 列。
                cur.execute(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    f"WHERE n.nspname = '{sch}' "
                    "AND c.relkind IN ('r','p') "
                    "AND c.relispartition = false "
                    "AND c.relname NOT LIKE 'pg\\_%' "
                    "AND c.relname NOT LIKE 'xx\\_%' "
                    "ORDER BY c.relname")
            except Exception:
                # 旧版本无 relispartition 列时回退 pg_tables（分区子表会列出）
                cur.execute(
                    "SELECT tablename FROM pg_tables "
                    f"WHERE schemaname = '{sch}' "
                    "AND tablename NOT LIKE 'pg\\_%' "
                    "AND tablename NOT LIKE 'xx\\_%' "
                    "ORDER BY tablename")
        elif db_type in _MSSQL_FAMILY:
            # SQL Server（JDBC 通道）：sys.tables 列当前库基础表，
            # 排除 ms_shipped 系统对象；schema 默认 dbo，白名单校验后内联
            sch = schema or "dbo"
            if not _SAFE_IDENT.match(sch):
                raise ValueError(f"非法 schema: {sch!r}")
            cur.execute(
                "SELECT t.name FROM sys.tables t "
                "JOIN sys.schemas s ON s.schema_id = t.schema_id "
                f"WHERE s.name = '{sch}' AND t.is_ms_shipped = 0 "
                "ORDER BY t.name")
        elif db_type in _ORACLE_FAMILY:
            owner = (schema or _user_of(conn) or "").upper()
            if not owner:
                return []
            if owner in ("SYS", "SYSTEM", "SYSMAN", "DBSNMP", "SYSAUDITOR",
                         "SYSSSO", "CTISYS") and not schema:
                return []
            cur.execute(
                "SELECT table_name FROM all_tables "
                f"WHERE owner = '{_lit_ident(db_type, owner)}' "
                "ORDER BY table_name")
        else:
            raise ValueError(f"暂不支持列出 {db_type} 的表清单")
        names = [str(r[0]) for r in cur.fetchall()]
        # ## 前缀是达梦会话级临时/内部表（如 ##HISTOGRAMS_TABLE），
        # 不可读（"非法标识符"）也不可迁移，统一剔除
        names = [n for n in names if not n.startswith("##")]
    finally:
        try:
            cur.close()
        except Exception:
            pass
    return names


def _user_of(conn) -> str:
    """Oracle 当前用户。"""
    cur = conn.cursor()
    try:
        cur.execute("SELECT USER FROM DUAL")
        return str(cur.fetchone()[0])   # JDBC 通道 java.lang.String 归一
    except Exception:
        return ""
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _table_ref(db_type: str, database: str, schema: str, table: str) -> str:
    db_type = (db_type or "").lower()
    if db_type in _MYSQL_FAMILY:
        return _qident(db_type, database, table)
    if db_type in _PG_FAMILY:
        return _qident(db_type, schema or "public", table)
    if db_type in _ORACLE_FAMILY:
        owner = (schema or "").upper()
        return (_lit_ident(db_type, owner) + "." + _lit_ident(db_type, table)
                if owner else _lit_ident(db_type, table))
    if db_type in _MSSQL_FAMILY:
        # 连接已指定库，这里只需 [schema].[table]（默认 dbo）
        return _qident(db_type, schema or "dbo", table)
    raise ValueError(f"暂不支持 {db_type}（支持: MySQL/PG/Oracle/SQLServer 四大方言家族）")


def _get_columns(conn, db_type: str, database: str, schema: str, table: str) -> list:
    """取表的列名（有序）。"""
    cur = conn.cursor()
    db_type = (db_type or "").lower()
    try:
        if db_type in _MYSQL_FAMILY:
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (database, table))
        elif db_type in _PG_FAMILY:
            cur.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (schema or "public", table))
        elif db_type in _MSSQL_FAMILY:
            # SQL Server 同样有 INFORMATION_SCHEMA.COLUMNS（大小写不敏感）
            cur.execute(
                "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
                (schema or "dbo", table))
        elif db_type in _ORACLE_FAMILY:
            owner = (schema or _user_of(conn) or "").upper()
            cur.execute(
                "SELECT column_name FROM all_tab_columns "
                f"WHERE owner = '{_lit_ident(db_type, owner)}' "
                f"AND table_name = '{_lit_ident(db_type, table)}' "
                "ORDER BY column_id")
        else:
            raise ValueError(f"暂不支持 {db_type} 取列")
        return [str(r[0]) for r in cur.fetchall()]   # JDBC java String 归一
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _row_count_sql(db_type: str, ref: str) -> str:
    return f"SELECT COUNT(*) FROM {ref}"


def _checksum_sql(db_type: str, ref: str, cols: list):
    """全表聚合校验和 SQL：返回 (sql, 结果列序 (count, checksum))。

    - MySQL: SUM(CRC32(CONCAT_WS('#', IFNULL(col,'~N'), ...)))
    - PostgreSQL: SUM(hashtext(...)::bigint)
    - Oracle: SUM(ORA_HASH(...))（ORA_HASH 10g+ 可用）
    """
    db_type = (db_type or "").lower()
    if db_type in _MYSQL_FAMILY:
        expr_cols = ", ".join(
            "IFNULL(`" + c.replace("`", "``") + "`,'" + _NULL_MARK + "')" for c in cols)
        sql = ("SELECT COUNT(*), COALESCE(SUM(CRC32(CONCAT_WS('#', {e}))), 0) "
               "FROM {r}").format(e=expr_cols, r=ref)
    elif db_type in _PG_FAMILY:
        expr_cols = " || '##' || ".join(
            'COALESCE("' + c.replace('"', '""') + '"::text,\'{}\')'.format(_NULL_MARK)
            for c in cols)
        sql = ("SELECT COUNT(*), COALESCE(SUM(hashtext({e})::bigint), 0) "
               "FROM {r}").format(e=expr_cols, r=ref)
    elif db_type == "oracle":
        # Oracle：ORA_HASH(拼接表达式)，NVL 处理 NULL；TO_CHAR 统一转文本
        def nvl(col: str) -> str:
            return "NVL(TO_CHAR(\"{}\"), '{}')".format(
                col.replace('"', '""'), _NULL_MARK)
        expr = " || '#' || ".join(nvl(c) for c in cols)
        sql = ("SELECT COUNT(*), COALESCE(SUM(ORA_HASH({e})), 0) "
               "FROM {r}").format(e=expr, r=ref)
    elif db_type == "dameng":
        # 达梦：MD5 前 8 位转数值求和——修复：ORA_HASH 在达梦
        # （COMPATIBLE_MODE 非 Oracle 实例，137 实测 CODE:-2207
        # Member access [ORA_HASH] unresolved）不可用，曾导致
        # 达梦表 checksum 对比直接 failed。
        def nvl_dm(col: str) -> str:
            return "NVL(TO_CHAR(\"{}\"), '{}')".format(
                col.replace('"', '""'), _NULL_MARK)
        expr = " || '#' || ".join(nvl_dm(c) for c in cols)
        sql = ("SELECT COUNT(*), COALESCE(SUM(CAST(SUBSTR(MD5({e}), 1, 8) "
               "AS BIGINT)), 0) FROM {r}").format(e=expr, r=ref)
    elif db_type in _MSSQL_FAMILY:
        # SQL Server：CHECKSUM_AGG(BINARY_CHECKSUM(*)) 原生聚合
        sql = ("SELECT COUNT(*), COALESCE(CHECKSUM_AGG(BINARY_CHECKSUM(*)), 0) "
               "FROM {r}").format(r=ref)
    else:
        raise ValueError(f"暂不支持 {db_type} 校验和")
    return sql


def _sample_sql(db_type: str, ref: str, order_col: str, n: int) -> str:
    """按第一列排序取前 n 行。Oracle 用 ROWNUM 子查询（兼容 11g）。"""
    db_type = (db_type or "").lower()
    order = _qident(db_type, order_col) if db_type not in ("oracle", "dameng") \
        else '"' + order_col.replace('"', '""') + '"'
    if db_type in _MSSQL_FAMILY:
        # SQL Server 不支持 LIMIT，用 TOP（11g 时代语法也兼容 SQL Server 2005+）
        return "SELECT TOP {n} * FROM {r} ORDER BY {o}".format(
            r=ref, o=order, n=int(n))
    if db_type in ("oracle", "dameng"):
        # 达梦 DM8 同样支持 ROWNUM；用 LIMIT 在部分兼容模式/版本上不成立
        return ("SELECT * FROM (SELECT * FROM {r} ORDER BY {o}) WHERE ROWNUM <= {n}"
                ).format(r=ref, o=order, n=int(n))
    return "SELECT * FROM {r} ORDER BY {o} LIMIT {n}".format(r=ref, o=order, n=int(n))


# ---------------------------------------------------------------------------
# 结构/元数据校验（对标银行校验体系三「库表结构与元数据校验」、DTS 结构校验）：
# 列名集合、列序、类型（同族归一）、可空、主键——恢复后结构偏差会直接导致
# 业务报错，是数据比对的前置核验环节。
# ---------------------------------------------------------------------------
_TYPE_FAMILIES = (
    # (家族, 匹配正则)——跨库型同义类型归一（oracle number ↔ mysql decimal 等）
    ("int", r"^(tinyint|smallint|mediumint|int|integer|bigint|binary_integer|pls_integer|number)"),
    ("decimal", r"^(decimal|numeric|number)"),
    ("float", r"^(float|double|real|binary_double|binary_float)"),
    ("varchar", r"^(varchar|varchar2|nvarchar|character varying|varying character|text|clob|longtext|mediumtext|tinytext|nclob)"),
    ("char", r"^(char|nchar|character)"),
    ("datetime", r"^(datetime|timestamp|date|time)"),
    ("blob", r"^(blob|bytea|raw|long raw|image|varbinary|binary)"),
    ("bool", r"^(boolean|bool|bit)"),
)


def _type_family(t: str) -> str:
    t = (t or "").lower().strip()
    for fam, pat in _TYPE_FAMILIES:
        if re.match(pat, t):
            return fam
    return t.split("(")[0] or "unknown"


def _fetch_column_meta(conn, db_type: str, database: str, schema: str,
                       table: str) -> list:
    """取列元数据 [(name, type, nullable, is_pk)]。异构库型各自 information_schema。"""
    db_type = (db_type or "").lower()
    cur = conn.cursor()
    try:
        if db_type in _MYSQL_FAMILY:
            cur.execute(
                "SELECT column_name, column_type, CASE WHEN is_nullable='NO' "
                "THEN 1 ELSE 0 END, IFNULL(CASE WHEN column_key='PRI' THEN 1 "
                "ELSE 0 END,0) FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (database, table))
            return [(str(r[0]), str(r[1]), int(r[2]), int(r[3]))
                    for r in cur.fetchall()]
        elif db_type in _PG_FAMILY:
            cur.execute(
                "SELECT column_name, CASE WHEN character_maximum_length IS NOT NULL "
                "AND data_type LIKE 'character%' THEN data_type||'('||"
                "character_maximum_length||')' ELSE data_type END, "
                "CASE WHEN is_nullable='NO' THEN 1 ELSE 0 END, 0 "
                "FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (schema or "public", table))
            rows = [list(r) for r in cur.fetchall()]
            cur.execute(
                "SELECT a.attname FROM pg_index i "
                "JOIN pg_attribute a ON a.attrelid=i.indrelid "
                "AND a.attnum=ANY(i.indkey) "
                "WHERE i.indrelid=%s::regclass AND i.indisprimary",
                (f"{schema or 'public'}.{table}",))
            pks = {str(r[0]).lower() for r in cur.fetchall()}
            for r in rows:
                if str(r[0]).lower() in pks:
                    r[3] = 1
            return [(str(r[0]), str(r[1]), int(r[2]), int(r[3])) for r in rows]
        elif db_type in _MSSQL_FAMILY:
            # SQL Server：INFORMATION_SCHEMA 列元数据 + 主键约束两段查询
            sch = schema or "dbo"
            cur.execute(
                "SELECT COLUMN_NAME, DATA_TYPE + CASE WHEN CHARACTER_MAXIMUM_LENGTH "
                "IS NOT NULL AND DATA_TYPE LIKE 'char%' THEN "
                "'('+CAST(CHARACTER_MAXIMUM_LENGTH AS VARCHAR(10))+')' ELSE '' END, "
                "CASE WHEN IS_NULLABLE='NO' THEN 1 ELSE 0 END, 0 "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
                (sch, table))
            rows = [list(r) for r in cur.fetchall()]
            cur.execute(
                "SELECT kcu.COLUMN_NAME FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
                "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
                "  ON kcu.CONSTRAINT_NAME=tc.CONSTRAINT_NAME "
                " AND kcu.TABLE_SCHEMA=tc.TABLE_SCHEMA "
                " AND kcu.TABLE_NAME=tc.TABLE_NAME "
                "WHERE tc.CONSTRAINT_TYPE='PRIMARY KEY' "
                "AND tc.TABLE_SCHEMA=%s AND tc.TABLE_NAME=%s", (sch, table))
            pks = {str(r[0]).lower() for r in cur.fetchall()}
            for r in rows:
                if str(r[0]).lower() in pks:
                    r[3] = 1
            return [(str(r[0]), str(r[1]), int(r[2]), int(r[3])) for r in rows]
        elif db_type in _ORACLE_FAMILY:
            owner = (schema or _user_of(conn) or "").upper()
            cur.execute(
                "SELECT column_name, data_type || CASE WHEN data_precision IS NOT NULL "
                "AND data_type IN ('NUMBER','DECIMAL','NUMERIC') THEN '('||"
                "data_precision||CASE WHEN data_scale>0 THEN ','||data_scale ELSE '' END||')' "
                "WHEN char_length>0 AND data_type LIKE '%CHAR%' THEN '('||char_length||')' "
                "ELSE '' END, CASE WHEN nullable='N' THEN 1 ELSE 0 END, 0 "
                "FROM all_tab_columns "
                f"WHERE owner = '{_lit_ident(db_type, owner)}' "
                f"AND table_name = '{_lit_ident(db_type, table)}' "
                "ORDER BY column_id")
            rows = [list(r) for r in cur.fetchall()]
            cur.execute(
                "SELECT cols.column_name FROM all_constraints c "
                "JOIN all_cons_columns cols ON c.owner=cols.owner "
                "AND c.constraint_name=cols.constraint_name "
                f"WHERE c.owner = '{_lit_ident(db_type, owner)}' "
                f"AND c.table_name = '{_lit_ident(db_type, table)}' "
                "AND c.constraint_type='P'")
            pks = {str(r[0]).lower() for r in cur.fetchall()}
            for r in rows:
                if str(r[0]).lower() in pks:
                    r[3] = 1
            return [(str(r[0]), str(r[1]), int(r[2]), int(r[3])) for r in rows]
        else:
            return []
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _schema_compare(src, dst, src_type: str, dst_type: str, task: dict,
                    table: str, dst_table: str) -> dict:
    """双侧列元数据比对。返回 {schema_match, schema_diffs: [..]}（空元数据=unknown）。"""
    src_db = task.get("source_database") or ""
    src_schema = task.get("source_schema") or ""
    dst_db = task.get("target_database") or ""
    dst_schema = task.get("target_schema") or ""
    try:
        cs = _fetch_column_meta(src, src_type, src_db, src_schema, table)
        cd = _fetch_column_meta(dst, dst_type, dst_db, dst_schema, dst_table)
    except Exception as e:
        return {"schema_match": None, "schema_diffs": [],
                "schema_note": "结构元数据获取失败（不影响数据比对）: %s" % str(e)[:100]}
    if not cs or not cd:
        return {"schema_match": None, "schema_diffs": [],
                "schema_note": "结构元数据不可得（该库型不支持元数据探测）"}
    diffs = []
    names_s = [c[0].lower() for c in cs]
    names_d = [c[0].lower() for c in cd]
    for c in cs:
        if c[0].lower() not in names_d:
            diffs.append("目标侧缺少列 %s" % c[0])
    for c in cd:
        if c[0].lower() not in names_s:
            diffs.append("目标侧多出列 %s" % c[0])
    dmap = {c[0].lower(): c for c in cd}
    for c in cs:
        d = dmap.get(c[0].lower())
        if not d:
            continue
        if _type_family(c[1]) != _type_family(d[1]):
            diffs.append("列 %s 类型不一致: %s vs %s" % (c[0], c[1], d[1]))
        if bool(c[2]) != bool(d[2]):
            diffs.append("列 %s 可空性不一致: %s vs %s"
                         % (c[0], "NOT NULL" if c[2] else "NULL",
                            "NOT NULL" if d[2] else "NULL"))
        if bool(c[3]) != bool(d[3]):
            diffs.append("列 %s 主键属性不一致: %s"
                         % (c[0], "仅源侧为主键" if c[3] else "仅目标侧为主键"))
    return {"schema_match": not diffs, "schema_diffs": diffs[:20],
            "schema_note": "结构比对：%d 列（类型按同族归一）" % len(cs)}


# ---------------------------------------------------------------------------
# 随机抽样核验（对标银行校验体系四「数据行数与字段抽样核验」：总量统计 +
# 随机抽样，按 PK 定位双侧行逐字段比对——避免固定头部样本只覆盖老数据，
# 也避免两侧行序错位造成的假差异）。
# ---------------------------------------------------------------------------
def _random_sample_sql(db_type: str, ref: str, n: int) -> str:
    db_type = (db_type or "").lower()
    if db_type == "oracle":
        # 11g 兼容：dbms_random.value 排序 + ROWNUM（无 TABLESAMPLE）
        return ("SELECT * FROM (SELECT * FROM {r} ORDER BY dbms_random.value) "
                "WHERE ROWNUM <= {n}").format(r=ref, n=int(n))
    if db_type == "dameng":
        # 达梦同为 Oracle 兼容方言，dbms_random 未必可用 → 用 RAND()（DM 支持）
        return "SELECT TOP {n} * FROM {r} ORDER BY RAND()".format(r=ref, n=int(n))
    if db_type in _MSSQL_FAMILY:
        # SQL Server 用 NEWID() 打乱（ORDER BY RAND() 每行同值、等价于不随机）
        return "SELECT TOP {n} * FROM {r} ORDER BY NEWID()".format(r=ref, n=int(n))
    if db_type in _PG_FAMILY:
        return "SELECT * FROM {r} ORDER BY random() LIMIT {n}".format(r=ref, n=int(n))
    # MySQL/MariaDB/TiDB/OceanBase(MySQL 租户)
    return "SELECT * FROM {r} ORDER BY RAND() LIMIT {n}".format(r=ref, n=int(n))


def _random_sample_compare(src, dst, src_type: str, dst_type: str,
                           ref_s: str, ref_d: str, pk: str,
                           sample_n: int, out: dict, dst_table: str = None):
    """源侧随机抽 N 行 → 按 PK 到目标侧精确定位 → 逐行比对。
    差异语义：missing（目标缺行）/ changed（字段值不一致）。"""
    cur_s = src.cursor()
    cur_d = dst.cursor()
    try:
        cur_s.execute(_random_sample_sql(src_type, ref_s, sample_n))
        cols_s = [d[0] for d in (cur_s.description or [])]
        rows_s = cur_s.fetchall()
        pk_idx = next((i for i, c in enumerate(cols_s)
                       if c.lower() == pk.lower()), 0)
        out["sample_mode"] = "random_pk"
        missing, changed = [], []
        for r in rows_s:
            pkv = r[pk_idx]
            lit = _sql_lit(pkv)
            q = f"SELECT * FROM {ref_d} WHERE {_qident(dst_type, pk)} = {lit}"
            cur_d.execute(q)
            row_d = cur_d.fetchone()
            if row_d is None:
                missing.append({pk: str(pkv)})
            else:
                rd = _norm_row(row_d)
                rs = _norm_row(r)
                if rd != rs:
                    diff = {pk: str(pkv)}
                    for i, cn in enumerate(cols_s):
                        if i < len(rs) and i < len(rd) and rs[i] != rd[i]:
                            diff[cn] = "%s -> %s" % (rs[i], rd[i])
                    changed.append(diff)
            if len(missing) + len(changed) >= 20:
                break
        out["sample_diff_count"] = len(missing) + len(changed)
        out["sample_diffs"] = ([{"diff": "missing", **m} for m in missing]
                               + [{"diff": "changed", **c} for c in changed])[:20]
        out["sampled_rows"] = len(rows_s)
    finally:
        try:
            cur_s.close()
        except Exception:
            pass
        try:
            cur_d.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 行值归一化与比对
# ---------------------------------------------------------------------------
def _norm_val(v) -> str:
    """将 DB-API 返回值归一化为可比对字符串。"""
    if v is None:
        return _NULL_MARK
    # psycopg2 读 bytea 返回 memoryview；str() 得到 '<memory at 0x…>'，与
    # MySQL 侧 bytes→hex 永不相等 → bytea 列 100% 抽样误报差异。
    if isinstance(v, memoryview):
        v = v.tobytes()
    # JSON/JSONB：不同驱动返回形态不同（MySQL 给 JSON 文本 str，psycopg2
    # 给 dict/list）。此前 dict 走 str(v) 产出单引号字面量，与 JSON 文本
    # 永不相等 → 含 jsonb 列的表 100% 抽样误报差异。统一解析后按规范 JSON
    # 序列化（键排序、无多余空白）再比对。
    import json as _json
    if isinstance(v, (dict, list)):
        return _json.dumps(v, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), default=str)
    if isinstance(v, (bytes, bytearray)):
        b = bytes(v)
        return "0x" + b[:32].hex() + ("…" if len(b) > 32 else "")
    from datetime import time as _time, timedelta as _td
    # MySQL TIME 驱动返回 timedelta（str 是 'H:MM:SS' 不补零），PG TIME 返回
    # datetime.time。两者必须归一到同一个 'HH:MM:SS'；此前 time 落到下面的
    # datetime 分支被套上 '1900-01-01 ' 日期前缀，含 TIME 列的表抽样 100% 误报。
    if isinstance(v, _td):
        total = int(v.total_seconds())
        sign = "-" if total < 0 else ""
        total = abs(total)
        return "%s%02d:%02d:%02d" % (sign, total // 3600, (total % 3600) // 60, total % 60)
    if isinstance(v, _time) and not hasattr(v, "year"):
        return "%02d:%02d:%02d" % (v.hour, v.minute, v.second)
    if hasattr(v, "isoformat"):           # datetime.date / datetime
        # datetime 统一为 "YYYY-MM-DD HH:MM:SS[.ffffff]"（空格分隔）——
        # 修复：此前 isoformat(sep="T")，与部分驱动/表结构返回的字符串
        # 形式（空格分隔）不一致，异构对比（MySQL↔金仓/达梦）时间列
        # 全部误报差异（实测 sample_diffs 源 'T' 目标 ' '）。
        if hasattr(v, "hour"):
            s = v.strftime("%Y-%m-%d %H:%M:%S")
            if getattr(v, "microsecond", 0):
                s += ".%06d" % v.microsecond
            return s
        return v.isoformat()
    if isinstance(v, float):
        return repr(round(v, 6))
    if isinstance(v, str):
        # JSON 文本 → 规范 JSON（与 dict/list 侧同口径）
        s = v.strip()
        if len(s) >= 2 and s[0] in "{[" and s[-1] in "}]":
            try:
                return _json.dumps(_json.loads(s), ensure_ascii=False,
                                   sort_keys=True, separators=(",", ":"))
            except Exception:
                pass
        # 字符串形式的时间戳统一 T→空格（两侧驱动行为不一致时防误报）
        if len(v) == 19 and v[10] == "T" and v[4] == "-" and v[13] == ":":
            return v[:10] + " " + v[11:]
        return v
    return str(v)


def _norm_row(row) -> list:
    return [_norm_val(v) for v in row]


# ---------------------------------------------------------------------------
# 主键查询（分块对比依赖）
# ---------------------------------------------------------------------------
def _get_pk_column(conn, db_type: str, database: str, schema: str,
                   table: str) -> str:
    """返回表的单列主键列名（无主键/复合主键返回 None，退回抽样对比）。"""
    cur = conn.cursor()
    db_type = (db_type or "").lower()
    try:
        if db_type in _MYSQL_FAMILY:
            cur.execute(
                "SELECT column_name FROM information_schema.key_column_usage "
                "WHERE table_schema=%s AND table_name=%s "
                "AND constraint_name='PRIMARY' ORDER BY ordinal_position",
                (database, table))
        elif db_type in _PG_FAMILY:
            cur.execute(
                "SELECT a.attname FROM pg_index i "
                "JOIN pg_attribute a ON a.attrelid=i.indrelid "
                "AND a.attnum=ANY(i.indkey) "
                "WHERE i.indrelid=%s::regclass AND i.indisprimary",
                (f"{schema or 'public'}.{table}",))
        elif db_type in _MSSQL_FAMILY:
            cur.execute(
                "SELECT kcu.COLUMN_NAME FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
                "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
                "  ON kcu.CONSTRAINT_NAME=tc.CONSTRAINT_NAME "
                " AND kcu.TABLE_SCHEMA=tc.TABLE_SCHEMA "
                " AND kcu.TABLE_NAME=tc.TABLE_NAME "
                "WHERE tc.CONSTRAINT_TYPE='PRIMARY KEY' "
                "AND tc.TABLE_SCHEMA=%s AND tc.TABLE_NAME=%s "
                "ORDER BY kcu.ORDINAL_POSITION", (schema or "dbo", table))
        elif db_type in _ORACLE_FAMILY:
            owner = (schema or _user_of(conn) or "").upper()
            cur.execute(
                "SELECT cols.column_name FROM all_constraints c "
                "JOIN all_cons_columns cols ON c.owner=cols.owner "
                "AND c.constraint_name=cols.constraint_name "
                f"WHERE c.owner = '{_lit_ident(db_type, owner)}' "
                f"AND c.table_name = '{_lit_ident(db_type, table)}' "
                "AND c.constraint_type='P' ORDER BY cols.position")
        else:
            return None
        pks = [str(r[0]) for r in cur.fetchall()]
        return pks[0] if len(pks) == 1 else None
    except Exception:
        return None
    finally:
        try:
            cur.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 分块对比（对标 pt-table-checksum：主键有序分块 + 归并差异定位）
# ---------------------------------------------------------------------------
def _pk_of(cols: list) -> list:
    """取主键列名列表（按列序）。"""
    return [c.name for c in cols if getattr(c, "is_primary", False)]


def _page_sql(db_type: str, ref: str, pk: str, last, chunk: int) -> str:
    """keyset 分页 SQL：WHERE pk > last ORDER BY pk LIMIT chunk。"""
    where = f" WHERE {pk} > " + (
        str(int(last)) if str(last).lstrip('-').isdigit()
        else "'" + str(last).replace("'", "''") + "'") if last is not None else ""
    _dt = (db_type or "").lower()
    if _dt == "oracle":
        sql = (f"SELECT * FROM (SELECT * FROM {ref}{where} ORDER BY {pk}) "
               f"WHERE ROWNUM <= {chunk}")
    elif _dt in _MSSQL_FAMILY:
        # SQL Server 无 LIMIT，用 TOP（keyset 分页语义一致）
        sql = f"SELECT TOP {chunk} * FROM {ref}{where} ORDER BY {pk}"
    else:
        sql = f"SELECT * FROM {ref}{where} ORDER BY {pk} LIMIT {chunk}"
    return sql


def _sql_lit(v) -> str:
    """值 → SQL 字面量（修复 SQL 生成用）。"""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    s = str(v)
    # ISO 时间戳/数值串可作裸值处理由目标库隐式转换，其余加引号转义
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        return s
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?.*", s):
        return "'" + s.replace("T", " ") + "'"
    return "'" + s.replace("'", "''") + "'"


def _pk_chunk_compare(src, dst, src_type: str, dst_type: str, task: dict,
                      table: str, ref_s: str, ref_d: str,
                      pk: str, pk_idx: int, pk_idx_d: int, out: dict,
                      dst_table: str = None,
                      max_diffs: int = 20) -> dict:
    """主键 keyset 双指针归并对比（对标 pt-table-checksum 差异定位）。

    两侧按主键序流式拉取（keyset 分页，每页 chunk 行），逐行归并：
    - 仅源有   → missing_in_target（目标缺行，修复=INSERT）
    - 仅目标有 → extra_in_target（目标多行，修复=DELETE）
    - 双侧都有但值不同 → changed（修复=UPDATE）
    内存占用 O(单页)，可对比千万级行；差异行携带行级明细与修复 SQL。
    """
    chunk = int(task.get("chunk_rows") or 5000)
    # 修复 SQL 需要 列名 → 两侧取列清单（失败则退化为注释提示）
    try:
        cols_s = (_get_columns(src, src_type, task.get("source_database") or "",
                               task.get("source_schema") or "", table) or [])
        cols_d = (_get_columns(dst, dst_type, task.get("target_database") or "",
                               task.get("target_schema") or "",
                               dst_table or table) or cols_s)
    except Exception:
        cols_s, cols_d = [], []

    def _iter_side(cur, db_type, ref, idx):
        """按主键 keyset 流式产出原始行（pk 取第 idx 列）。"""
        last = None
        while True:
            cur.execute(_page_sql(db_type, ref, pk, last, chunk))
            rows = cur.fetchall()
            if not rows:
                return
            for r in rows:
                yield r
            last = _norm_val(rows[-1][idx])

    it_s = _iter_side(cur_s := src.cursor(), src_type, ref_s, pk_idx)
    it_d = _iter_side(cur_d := dst.cursor(), dst_type, ref_d, pk_idx_d)
    diffs = []
    compared = 0
    rs, rd = next(it_s, None), next(it_d, None)
    try:
        while rs is not None or rd is not None:
            compared += 1
            ks = _norm_val(rs[0]) if rs else None
            kd = _norm_val(rd[0]) if rd else None
            if rd is None or (rs is not None and ks < kd):
                if len(diffs) < max_diffs:
                    nr = _norm_row(rs)
                    ins = ("INSERT INTO {t} ({cols}) VALUES ({vals});".format(
                        t=ref_d, cols=", ".join(cols_d),
                        vals=", ".join(_sql_lit(v) for v in nr))
                        if cols_d and nr else
                        f"-- 目标缺行：请从源库补插该行（pk={ks}）")
                    diffs.append({
                        "op": "missing_in_target", "pk": ks,
                        "source": nr, "repair": ins})
                rs = next(it_s, None)
            elif rs is None or kd < ks:
                if len(diffs) < max_diffs:
                    diffs.append({
                        "op": "extra_in_target", "pk": kd,
                        "target": _norm_row(rd),
                        "repair": f"DELETE FROM {ref_d} WHERE {pk} = {kd if str(kd).lstrip('-').isdigit() else chr(39)+str(kd).replace(chr(39), chr(39)*2)+chr(39)};"})
                rd = next(it_d, None)
            else:
                ns, nd = _norm_row(rs), _norm_row(rd)
                if ns != nd and len(diffs) < max_diffs:
                    if cols_d and cols_s and len(ns) == len(cols_s):
                        sets = ", ".join(
                            f"{c} = {_sql_lit(v)}" for c, v in zip(cols_d, ns)
                            if c.lower() != pk.lower())
                        upd = (f"UPDATE {ref_d} SET {sets} WHERE {pk} = "
                               f"{_sql_lit(ks)};")
                    else:
                        upd = (f"-- 请按源库该行内容更新目标行（pk={ks}）")
                    diffs.append({"op": "changed", "pk": ks,
                                  "source": ns, "target": nd,
                                  "repair": upd})
                rs = next(it_s, None)
                rd = next(it_d, None)
        out["compared_rows"] = compared
        out["diff_count"] = len(diffs)
        out["diffs"] = diffs
        return out
    finally:
        try:
            cur_s.close()
        except Exception:
            pass
        try:
            cur_d.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 逐表比对
# ---------------------------------------------------------------------------
def _compare_table(src, dst, src_type: str, dst_type: str, task: dict,
                   table: str, target_table: str = None) -> dict:
    """对比单张表，返回结果 dict（永抛不异常，失败记 status=failed）。"""
    src_db = task.get("source_database") or ""
    src_schema = task.get("source_schema") or ""
    dst_db = task.get("target_database") or ""
    dst_schema = task.get("target_schema") or ""
    # 跨名对比：目标侧独立表名（src_table 仍用于源端，不能覆盖共享变量
    # ——此前 table=target_table 导致源侧也查目标表，永远"一致"）
    dst_table = target_table or table
    sample_n = int(task.get("sample_rows") or 100)
    enable_checksum = bool(task.get("enable_checksum"))
    # 分层校验级别（对标银行校验体系六「分层校验流程」）：
    #   quick=行数+结构（秒级粗检）；standard=行数+结构+校验和+随机抽样（默认）；
    #   deep=行数+结构+主键全量归并（行级精确）。旧字段（enable_checksum/
    #   force_pk_compare）向下兼容：级别缺省时按旧字段行为。
    level = (task.get("compare_level") or "").lower() or ""
    if level not in ("quick", "standard", "deep"):
        level = ""

    out = {
        "table": table,
        "status": "failed",
        "source_rows": None,
        "target_rows": None,
        "rows_match": None,
        "source_checksum": None,
        "target_checksum": None,
        "checksum_match": None,
        "sample_diff_count": 0,
        "sample_diffs": [],
        "message": "",
    }
    cur_s = src.cursor()
    cur_d = dst.cursor()
    try:
        # 行数
        ref_s = _table_ref(src_type, src_db, src_schema, table)
        ref_d = _table_ref(dst_type, dst_db, dst_schema, dst_table)
        cur_s.execute(_row_count_sql(src_type, ref_s))
        out["source_rows"] = int(cur_s.fetchone()[0])
        cur_d.execute(_row_count_sql(dst_type, ref_d))
        out["target_rows"] = int(cur_d.fetchone()[0])
        out["rows_match"] = out["source_rows"] == out["target_rows"]

        # 结构/元数据比对（每级别都做：information_schema 查询开销秒级）
        pk = _get_pk_column(src, src_type, src_db, src_schema, table)
        sch = _schema_compare(src, dst, src_type, dst_type, task,
                              table, dst_table)
        out.update(sch)
        if sch.get("schema_match") is False:
            out["status"] = "mismatch"
            out["message"] = ("结构不一致（%s）；%s"
                              % ("; ".join(sch.get("schema_diffs")[:3]),
                                 sch.get("schema_note") or ""))
            return out

        # 行数不一致不短路——继续主键归并/抽样定位具体差异行
        # （对标 DTS：行数差异只是表象，用户需要知道缺了哪些行、
        #   哪些行被改过，才能直接生成修复清单）
        row_pre = (f"行数不一致({out['source_rows']}≠{out['target_rows']})；"
                   if not out["rows_match"] else "")

        # quick：行数+结构即止（秒级粗检，不逐行）
        if level == "quick":
            out["mode"] = "quick"
            out["status"] = "match" if out["rows_match"] else "mismatch"
            out["message"] = (row_pre + "quick 级：行数+结构一致"
                              if out["rows_match"]
                              else row_pre + "quick 级：行数不一致")
            return out

        # ---- 分块对比（对标 pt-table-checksum）：大表或有主键时走
        #      keyset 归并，精确输出差异行（missing/extra/changed）；
        #      行数少且无主键时退回抽样比对。deep 级强制走归并。
        threshold = int(task.get("chunk_threshold") or 20000)
        if pk and (level == "deep"
                   or out["source_rows"] > threshold
                   or str(task.get("force_pk_compare") or "") == "1"
                   or not out["rows_match"]):
            cols_s = _get_columns(src, src_type, src_db, src_schema, table)
            cols_d = _get_columns(dst, dst_type, dst_db, dst_schema, dst_table)
            pk_idx = next((i for i, c in enumerate(cols_s)
                           if c.lower() == pk.lower()), 0)
            pk_idx_d = next((i for i, c in enumerate(cols_d)
                             if c.lower() == pk.lower()), 0)
            # 归一化列序：按源列序对齐（源/目标列数一致前提下）
            out["mode"] = "pk_chunk"
            out["pk"] = pk
            _pk_chunk_compare(src, dst, src_type, dst_type, task, table,
                              ref_s, ref_d, pk, pk_idx, pk_idx_d, out,
                              dst_table=dst_table)
            if out.get("diff_count"):
                out["status"] = "mismatch"
                out["message"] = (row_pre + f"主键归并发现 {out['diff_count']} 处差异"
                                  f"（共比对 {out.get('compared_rows')} 行）")
            else:
                out["status"] = "match" if out["rows_match"] else "mismatch"
                out["message"] = (row_pre + f"主键归并比对 {out.get('compared_rows')} 行一致"
                                  if not out["rows_match"]
                                  else f"主键归并比对 {out.get('compared_rows')} 行一致")
            return out
        out["mode"] = "checksum_sample"

        # 校验和（可选）——仅同库型比较：各库型哈希算法不同
        # （CRC32/hashtext/ORA_HASH/MD5），异构直接比数值必然不等，
        # 异构一致性由行数 + 抽样/主键归并判定。
        if enable_checksum and src_type == dst_type:
            cols_s = _get_columns(src, src_type, src_db, src_schema, table)
            if not cols_s:
                out["message"] = "源表无列可校验"
                out["status"] = "mismatch"
                return out
            cur_s.execute(_checksum_sql(src_type, ref_s, cols_s))
            row_s = cur_s.fetchone()
            cols_d = _get_columns(dst, dst_type, dst_db, dst_schema, dst_table)
            cur_d.execute(_checksum_sql(dst_type, ref_d, cols_d))
            row_d = cur_d.fetchone()
            out["source_checksum"] = str(row_s[1])
            out["target_checksum"] = str(row_d[1])
            out["checksum_match"] = str(row_s[1]) == str(row_d[1])
            if not out["checksum_match"]:
                out["status"] = "mismatch"
                out["message"] = row_pre + "全表校验和不一致"
                return out

        # 抽样比对：有单列主键时优先随机抽样 + PK 定位（对标银行校验体系四
        # 「随机抽取样本逐条比对」，且避免两侧行序错位造成假差异）；
        # 无主键表回退顺序抽样（如实标注 sample_mode=head）。
        if pk and sample_n > 0:
            try:
                _random_sample_compare(src, dst, src_type, dst_type,
                                       ref_s, ref_d, pk, sample_n, out,
                                       dst_table=dst_table)
                if out.get("sample_diff_count"):
                    out["status"] = "mismatch"
                    out["message"] = (row_pre + "随机抽样发现 %d 处差异（抽样 %d 行）"
                                      % (out["sample_diff_count"],
                                         out.get("sampled_rows") or 0))
                    return out
            except Exception as e:
                # 随机抽样失败（如排序内存限制）回退顺序抽样，如实记录
                out["sample_mode"] = "random_fallback_head"
                out["sample_note"] = "随机抽样失败回退顺序抽样: %s" % str(e)[:100]
        order_col = None
        cols = _get_columns(src, src_type, src_db, src_schema, table)
        if cols:
            order_col = cols[0]
        if order_col and sample_n > 0 and out.get("sample_mode") != "random_pk":
            out.setdefault("sample_mode", "head")
            cur_s.execute(_sample_sql(src_type, ref_s, order_col, sample_n))
            rows_s = [_norm_row(r) for r in cur_s.fetchall()]
            cur_d.execute(_sample_sql(dst_type, ref_d, order_col, sample_n))
            rows_d = [_norm_row(r) for r in cur_d.fetchall()]
            diffs = []
            for i in range(max(len(rows_s), len(rows_d))):
                rs = rows_s[i] if i < len(rows_s) else None
                rd = rows_d[i] if i < len(rows_d) else None
                if rs != rd:
                    diffs.append({"source": rs, "target": rd})
                if len(diffs) >= 20:
                    break
            out["sample_diff_count"] = len(diffs)
            out["sample_diffs"] = diffs
            if diffs:
                out["status"] = "mismatch"
                out["message"] = row_pre + f"抽样比对发现 {len(diffs)}+ 处差异"
                return out

        out["status"] = "match" if out["rows_match"] else "mismatch"
        out["message"] = row_pre + "一致" if not out["rows_match"] else "一致"
        return out
    except Exception as e:
        import traceback as _tb
        out["message"] = f"{type(e).__name__}: {e}\n{_tb.format_exc()[-600:]}"
        out["status"] = "failed"
        return out
    finally:
        try:
            cur_s.close()
        except Exception:
            pass
        try:
            cur_d.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 任务执行入口
# ---------------------------------------------------------------------------
def run_data_compare_task(task_id: int) -> dict:
    """执行一次数据对比任务，生成报告。

    可由 API（手动）或调度器触发。返回 {report_id, success, message}。
    """
    task = models.get_data_compare_task(task_id, include_secret=True)
    if not task:
        raise ValueError(f"数据对比任务不存在: {task_id}")

    report_id = models.create_data_compare_report({
        "task_id": task_id,
        "status": "running",
        "message": "开始数据对比",
    })
    models.set_data_compare_status(task_id, db.now_iso(), "running", report_id)

    started = time.monotonic()
    src = dst = None
    try:
        src_cfg = _side_cfg(task, "source")
        dst_cfg = _side_cfg(task, "target")
        src_type = (src_cfg.get("db_type") or "").lower()
        dst_type = (dst_cfg.get("db_type") or "").lower()

        src = _open_conn(src_cfg)
        dst = _open_conn(dst_cfg)

        # 表清单：任务指定 → 否则两端交集（大小写不敏感）
        wanted = task.get("tables") or []
        table_pairs = []   # (源表名, 目标表名)：元素可为 "T1" 或
                           # {"source": "T1", "target": "T1_CMP"}（跨名对比）
        for t in wanted:
            if isinstance(t, dict) and t.get("source"):
                table_pairs.append((str(t["source"]),
                                    str(t.get("target") or t["source"])))
            elif isinstance(t, str) and t:
                table_pairs.append((t, t))
        if not table_pairs:
            # 未指定表清单：两端交集（同名表对比）
            src_tables = _list_tables(src, src_type, src_cfg.get("database"),
                                      src_cfg.get("schema"))
            dst_tables = _list_tables(dst, dst_type, dst_cfg.get("database"),
                                      dst_cfg.get("schema"))
            lower = {t.lower(): t for t in src_tables}
            table_pairs = [(lower[t.lower()], t) for t in dst_tables
                           if t.lower() in lower]
        if not table_pairs:
            raise ValueError("没有可对比的表（任务未指定且两端无共有表）")

        results = []
        for src_t, dst_t in table_pairs:
            r = _compare_table(src, dst, src_type, dst_type, task, src_t,
                               target_table=dst_t)
            results.append(r)
            logger.info("[data_compare] task=%s table=%s -> %s",
                        task_id, src_t, r["status"])

        duration = round(time.monotonic() - started, 3)
        matched = sum(1 for r in results if r["status"] == "match")
        mismatched = sum(1 for r in results if r["status"] == "mismatch")
        failed = sum(1 for r in results if r["status"] == "failed")
        summary = {
            "tables_total": len(results),
            "tables_matched": matched,
            "tables_mismatched": mismatched,
            "tables_failed": failed,
            "duration_sec": duration,
        }
        # 状态语义：failed 仅表示对比执行异常；发现差异是正常业务结果
        # （status=mismatch），不应与执行失败混为一谈
        if failed:
            status = "failed"
            message = ("差异表 {m} / 失败表 {f}（共 {n} 张）".format(
                m=mismatched, f=failed, n=len(results)))
        elif mismatched:
            status = "mismatch"
            message = "发现差异表 {m}（共 {n} 张，一致 {ok} 张）".format(
                m=mismatched, n=len(results), ok=matched)
        else:
            status = "success"
            message = "全部 {n} 张表比对一致".format(n=len(results))

        models.update_data_compare_report(report_id, {
            "status": status,
            "duration_sec": duration,
            "summary_json": _dumps(summary),
            "tables_json": _dumps(results),
            "message": message,
            "finished_at": db.now_iso(),
        })
        models.set_data_compare_status(task_id, db.now_iso(), status, report_id)
        return {"report_id": report_id, "success": not failed,
                "message": message,
                "summary": summary}
    except Exception as e:
        duration = round(time.monotonic() - started, 3)
        msg = f"数据对比异常: {e}"
        logger.exception("数据对比失败 task_id=%s", task_id)
        models.update_data_compare_report(report_id, {
            "status": "failed",
            "duration_sec": duration,
            "message": msg,
            "finished_at": db.now_iso(),
        })
        models.set_data_compare_status(task_id, db.now_iso(), "failed", report_id)
        return {"report_id": report_id, "success": False, "message": msg}
    finally:
        for c in (src, dst):
            if c:
                try:
                    c.close()
                except Exception:
                    pass


def _dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, default=str)
