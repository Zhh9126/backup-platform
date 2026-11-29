"""迁移/同步前预校验（对标阿里 DTS 预检查、AWS DMS 迁移前评估）。

检查项：
1. 源/目标连通性
2. 源表存在性 / 目标表存在性（overwrite 模式目标表可不存在，将自动重建）
3. 列兼容性（列数、列名匹配、类型兼容矩阵）——核心检查
4. 主键检查（upsert / realtime 需要）
5. 增量列检查（incremental / realtime 需要）

结论：任一 fail → 拒绝启动迁移；warn 允许继续但提示风险。
"""
import config
from typing import Any, Dict, List

# ---------------------------------------------------------------------------
# 类型兼容矩阵（跨库通用：按"类别"归一）
# ---------------------------------------------------------------------------
_NUMERIC = {
    "int", "integer", "smallint", "bigint", "tinyint", "mediumint",
    "number", "decimal", "numeric", "float", "double", "real",
    "double precision", "bit", "money", "serial", "bigserial",
}
_CHAR = {
    "varchar", "varchar2", "char", "nchar", "nvarchar", "nvarchar2",
    "character varying", "character", "string", "text", "clob", "nclob",
    "longtext", "mediumtext", "tinytext", "longvarchar",
}
_DATE = {"date", "datetime", "timestamp", "timestamptz", "time",
         "time with time zone", "year", "interval"}
_BINARY = {"blob", "bytea", "binary", "varbinary", "image", "raw",
           "long raw", "bfile", "longblob", "mediumblob", "tinyblob"}

# 类别间兼容级别：ok / warn（有损或需隐式转换）/ fail
_COMPAT = {
    ("num", "num"): "ok",
    ("char", "char"): "ok",
    ("date", "date"): "ok",
    ("bin", "bin"): "ok",
    ("num", "char"): "warn",    # 数值→字符：隐式转换
    ("date", "char"): "warn",   # 日期→字符：格式化
    ("bin", "char"): "warn",
    ("char", "bin"): "warn",
    ("char", "num"): "fail",    # 字符→数值：数据可能非法
    ("date", "num"): "fail",
    ("bin", "num"): "fail",
    ("char", "date"): "warn",   # 取决于数据格式
    ("num", "date"): "fail",
    ("bin", "date"): "fail",
    ("date", "bin"): "fail",
    ("num", "bin"): "fail",
}


def _norm_type(t) -> str:
    """类型归一：去精度括号/unsigned/字符集修饰。"""
    if t is not None and not isinstance(t, str):
        t = str(t)  # JDBC 通道返回 java.lang.String
    t = (t or "").lower().strip()
    for sep in ("(", " "):
        if sep in t:
            t = t.split(sep, 1)[0]
    t = t.replace("unsigned", "").replace("signed", "").strip()
    return t or "unknown"


_SAFE_IDENT = None  # 延迟初始化（复用 data_compare 的白名单）


def _get_cols_typed(conn, db_type: str, database: str, schema: str,
                    table: str) -> List[tuple]:
    """取列 (名称, 完整类型字符串) 列表（预校验专用，跨库型）。

    类型含精度/unsigned 修饰（如 'bigint unsigned'、'decimal(20,4)'），
    否则映射引擎无法判定升位/精度风险。
    """
    from core.data_compare import _user_of
    cur = conn.cursor()
    db_type = (db_type or "").lower()
    try:
        if db_type in ("mysql", "mariadb"):
            # COLUMN_TYPE 含精度与 unsigned（'bigint unsigned'/'decimal(20,4)'）
            cur.execute(
                "SELECT column_name, column_type FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s "
                "ORDER BY ordinal_position", (database, table))
        elif db_type in ("postgresql", "kingbase"):
            # 不在 SQL 里拼类型串：金仓 V9R1 无 concat()，V9R3 又把 || 解析成
            # 逻辑 OR（CASE types boolean and text cannot be matched）。
            # 只取原始元数据列，类型修饰在 Python 侧拼，PG/金仓各版本通用。
            cur.execute(
                "SELECT column_name, data_type, character_maximum_length, "
                "numeric_precision, numeric_scale "
                "FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s "
                "ORDER BY ordinal_position", (schema or "public", table))
            raw = cur.fetchall()
            cols = []
            for r in raw:
                name, dtype = str(r[0]), str(r[1])
                clen, nprec, nscale = r[2], r[3], r[4]
                low = dtype.lower()
                if low in ("character varying", "char", "character") and clen is not None:
                    dtype = "%s(%s)" % (dtype, clen)
                elif low in ("numeric", "decimal") and nprec is not None:
                    dtype = "%s(%s,%s)" % (
                        dtype, nprec, nscale if nscale is not None else 0)
                cols.append((name, dtype))
            return cols
        elif db_type in ("oracle", "dameng"):
            owner = (schema or _user_of(conn) or "").upper()
            cur.execute(
                "SELECT column_name, CASE "
                "WHEN data_type IN ('VARCHAR2','NVARCHAR2','CHAR','NCHAR','RAW') "
                "  AND char_length > 0 THEN data_type || '(' || char_length || ')' "
                "WHEN data_type = 'NUMBER' AND data_precision IS NOT NULL "
                "  THEN 'NUMBER(' || data_precision || "
                "       CASE WHEN data_scale IS NOT NULL AND data_scale > 0 "
                "            THEN ',' || data_scale ELSE '' END || ')' "
                "WHEN data_type = 'TIMESTAMP' AND data_precision IS NOT NULL "
                "  THEN 'TIMESTAMP(' || data_precision || ')' "
                "ELSE data_type END "
                f"FROM all_tab_columns WHERE owner = '{owner}' "
                f"AND table_name = '{table}' ORDER BY column_id")
        else:
            raise ValueError(f"暂不支持 {db_type} 取列类型")
        return [(str(r[0]), str(r[1])) for r in cur.fetchall()]
    finally:
        try:
            cur.close()
        except Exception:
            pass


def _category(t: str) -> str:
    t = _norm_type(t)
    if t in _NUMERIC:
        return "num"
    if t in _CHAR:
        return "char"
    if t in _DATE:
        return "date"
    if t in _BINARY:
        return "bin"
    return "char"          # 未识别类型按字符宽容处理


def _compat_level(src_t: str, dst_t: str) -> str:
    return _COMPAT.get((_category(src_t), _category(dst_t)), "warn")


def _norm_name(name, ide: str = "origin") -> str:
    if name is not None and not isinstance(name, str):
        name = str(name)  # JDBC 通道返回 java.lang.String
    name = name or ""
    if ide == "upper":
        return name.upper()
    if ide == "lower":
        return name.lower()
    return name


def _add(items: List[dict], check: str, status: str,
         message: str = "", detail: List[dict] = None):
    items.append({"check": check, "status": status,
                  "message": message, "detail": detail or []})


def _target_db_missing_hint(cfg, err) -> str:
    """目标库不存在的识别与整改提示（非 MySQL 目标不自动建库）。"""
    text = str(err).lower()
    db = cfg.tgt_db_name or "?"
    if (cfg.tgt_db_type or "").lower() in ("mysql", "mariadb"):
        if "1049" in text or "unknown database" in text:
            return (f"目标库 {db} 不存在且自动建库未生效："
                    "请确认目标账号具备 CREATE 权限")
        return ""
    if "does not exist" in text or "unknown database" in text:
        return (f"目标库 {db} 不存在：{cfg.tgt_db_type} 目标不自动建库，"
                "请先在目标实例创建该库后重跑预检")
    return ""


def _ensure_target_db(cfg, items: List[dict]) -> None:
    """目标库预检/自动建库（必须早于连通性与表存在性检查）。

    MySQL/MariaDB 目标库不存在时自动建库——否则下游 writer.connect() 会以
    "目标库连接失败(1049 Unknown database)" 提前判失败，与「数据迁移」页
    （自动建库）行为不一致。
    """
    from .engine import _ensure_target_database
    try:
        r = _ensure_target_database(cfg)
    except Exception as e:  # noqa: BLE001
        _add(items, "target_database", "warn", f"目标库预检异常: {e}")
        return
    msg = r.get("message") or ""
    if r.get("created"):
        _add(items, "target_database", "pass", msg)
    elif (cfg.tgt_db_type or "").lower() in ("mysql", "mariadb") \
            and msg and "已存在" not in msg:
        _add(items, "target_database", "warn", msg)


def run_precheck(cfg) -> Dict[str, Any]:
    """执行预校验。返回 {passed, fail, warn, items:[...]}。"""
    from core.data_compare import _get_columns, _get_pk_column, _table_ref
    from core.sync.plugins import registry
    items: List[dict] = []

    # ---- -1) 目标库预检/自动建库（必须先于连通性检查）----
    _ensure_target_db(cfg, items)

    tables = list(cfg.source_tables_list or []) or (
        [cfg.source_table] if cfg.source_table else [])
    # 全库迁移模式：表清单在源连接建立后自动枚举（无单表清单是正常的）
    if not tables and not cfg.full_db_migrate:
        _add(items, "table_list", "fail", "未指定要同步的表")
        return _summary(items)

    # ---- 0) 概念区分（业界定义：迁移=一次性 / 同步=持续性）----
    kind = "migration" if cfg.sync_mode == "full" else "sync"
    if kind == "migration":
        _add(items, "task_kind", "pass",
             "任务性质：数据迁移（一次性任务，完成后即结束，支持覆盖写入）")
    else:
        if cfg.save_mode == "overwrite":
            _add(items, "task_kind", "fail",
                 "概念冲突：同步是持续性任务（保持两端一致），不支持覆盖写入"
                 "（overwrite 仅适用于一次性数据迁移）。请改用 upsert/append，"
                 "或将任务类型改为数据迁移（full）")
        else:
            _add(items, "task_kind", "pass",
                 "任务性质：数据同步（持续性任务，常驻运行保持两端一致）")

    reader = registry.create_reader(cfg.src_db_type, cfg)
    writer = registry.create_writer(cfg.tgt_db_type, cfg)

    # ---- 1) 连通性 ----
    src_conn = tgt_conn = None
    try:
        src_conn = reader.connect()
        _add(items, "source_connectivity", "pass",
             f"源 {cfg.src_db_type} {cfg.src_host}:{cfg.src_port} 连接正常")
    except Exception as e:
        _add(items, "source_connectivity", "fail", f"源库连接失败: {e}")
        return _summary(items)

    # 全库迁移：枚举源库全部表
    if not tables and cfg.full_db_migrate:
        try:
            from core.data_compare import _list_tables as _lt
            tables = _lt(src_conn, cfg.src_db_type, cfg.src_db_name,
                         cfg.src_schema)
            _add(items, "table_list", "pass",
                 f"全库迁移：源库共 {len(tables)} 张表")
        except Exception as e:
            _add(items, "table_list", "fail", f"枚举源库表失败: {e}")
            return _summary(items)
    try:
        tgt_conn = writer.connect()
        _add(items, "target_connectivity", "pass",
             f"目标 {cfg.tgt_db_type} {cfg.tgt_host}:{cfg.tgt_port} 连接正常")
    except Exception as e:
        hint = _target_db_missing_hint(cfg, e)
        _add(items, "target_connectivity", "fail",
             f"目标库连接失败: {e}" + (f"（{hint}）" if hint else ""))
        return _summary(items)

    # ---- 1.5) 异构兼容性暗坑探测（不阻断，warn/info 级）----
    # 达梦：大小写敏感 / VARCHAR 按字节计长 / COMPATIBLE_MODE / 字符集 / 保留字
    # Oracle：VARCHAR2 字节语义 / 空串=NULL / 30 字节标识符
    # PG/MySQL：server 编码 / 零日期 / sql_mode
    try:
        from .compat_advisor import run_compat_advisory
        for f in run_compat_advisory(cfg, tgt_conn, tables):
            _add(items, f.get("code", "compat"), f.get("level", "info"),
                 f.get("message", ""))
    except Exception as e:  # noqa: BLE001 - 顾问绝不阻断迁移
        _add(items, "compat_advisor", "info", f"兼容性探测跳过: {e}")

    # 达梦目标：源端「列名」× 保留字交叉比对（表名已由顾问覆盖）。
    # 命中列的 DDL 引擎会双引号引用、可正常建表，但应用 SQL 引用该列必须
    # 带双引号——迁移不报错、上线随机炸的典型（达梦保留字远多于 MySQL，
    # 且版本升级还会新增）。
    if (cfg.tgt_db_type or "").lower() == "dameng":
        try:
            from .compat_advisor import dm_reserved_word_hits
            _col_hits = set()
            for _t in tables[:30]:
                try:
                    _cols = _get_columns(src_conn, cfg.src_db_type,
                                         cfg.src_db_name, cfg.src_schema, _t)
                except Exception:  # noqa: BLE001 - 单表取列失败不阻断
                    continue
                _col_hits |= dm_reserved_word_hits(tgt_conn, _cols)
            if _col_hits:
                _add(items, "dm_reserved_columns", "warn",
                     f"以下源端列名命中达梦保留字（建表正常，但应用 SQL 引用"
                     f"该列必须带双引号，或迁移前改名）："
                     f"{', '.join(sorted(_col_hits))}")
        except Exception as e:  # noqa: BLE001 - 列级检查绝不阻断
            _add(items, "dm_reserved_columns", "info",
                 f"列级保留字检查跳过: {e}")

    overwrite = cfg.save_mode == "overwrite"
    create_if_ne = cfg.save_mode == "create_if_not_exists"

    def _tgt_table(t: str) -> str:
        return cfg.target_table if (len(tables) == 1 and cfg.target_table) else t

    # ---- 2) 表存在性 ----
    missing_src = []
    for t in tables:
        try:
            _table_ref(cfg.src_db_type, cfg.src_db_name, cfg.src_schema, t)
            if not _get_columns(src_conn, cfg.src_db_type, cfg.src_db_name,
                                cfg.src_schema, t):
                missing_src.append({"table": t, "error": "无列元数据"})
        except Exception as e:
            missing_src.append({"table": t, "error": str(e)})
    if missing_src:
        _add(items, "source_table_exists", "fail",
             "源表不存在或不可读", missing_src)
        return _summary(items)
    _add(items, "source_table_exists", "pass", f"{len(tables)} 张源表均可读")

    tgt_missing = []
    for t in tables:
        tt = _tgt_table(t)
        try:
            _table_ref(cfg.tgt_db_type, cfg.tgt_db_name, cfg.tgt_schema, tt)
            if not _get_columns(tgt_conn, cfg.tgt_db_type, cfg.tgt_db_name,
                                cfg.tgt_schema, tt):
                tgt_missing.append(tt)
        except Exception:
            tgt_missing.append(tt)
    if tgt_missing and not (overwrite or create_if_ne):
        _add(items, "target_table_exists", "fail",
             f"目标表不存在（当前模式 {cfg.save_mode} 要求目标表已存在，"
             f"或改用 overwrite 自动建表）", tgt_missing)
        return _summary(items)
    if tgt_missing:
        _add(items, "target_table_exists", "warn",
             f"{len(tgt_missing)} 张目标表不存在，overwrite 模式将自动建表")
    else:
        _add(items, "target_table_exists", "pass", "目标表均存在")

    # ---- 3) 列兼容性（核心）----
    # overwrite / create_if_not_exists（迁移自动建表）时输出映射建议——
    # 对标 DTS 结构初始化：自动建表按映射引擎的建议类型建列，风险需人工确认。
    auto_create = overwrite or create_if_ne
    col_detail = []
    col_fail = col_warn = 0
    if True:
        for t in tables:
            tt = _tgt_table(t)
            tgt_cols = []
            try:
                src_cols = _get_cols_typed(src_conn, cfg.src_db_type,
                                           cfg.src_db_name, cfg.src_schema, t)
                # 自动建表时目标表可能不存在（tgt_cols 为空 → 建表建议）
                if not (auto_create and tt in tgt_missing):
                    tgt_cols = _get_cols_typed(tgt_conn, cfg.tgt_db_type,
                                               cfg.tgt_db_name, cfg.tgt_schema, tt)
            except Exception as e:
                col_detail.append({"table": t, "status": "fail",
                                   "message": f"读取列元数据失败: {e}"})
                col_fail += 1
                continue
            tgt_map = {_norm_name(c[0], cfg.field_ide).upper(): c
                       for c in tgt_cols}
            src_map = set()
            from core.sync.type_matrix import map_type
            for c in src_cols:
                name, stype = c
                key = _norm_name(name, cfg.field_ide).upper()
                src_map.add(key)
                tc = tgt_map.get(key)
                if tc is None:
                    if auto_create:
                        continue  # 自动建表场景无目标列可缺（建表建议见下）
                    col_detail.append({"table": t, "column": name,
                                       "status": "fail",
                                       "message": "目标表缺少该列"})
                    col_fail += 1
                    continue
                # 类型映射引擎（对标 DTS 映射手册）：unsigned 升位/精度降级/
                # 特殊类型不支持等异构风险逐列判定
                m = map_type(cfg.src_db_type, cfg.tgt_db_type, stype)
                if m["level"] == "fail":
                    col_detail.append({
                        "table": t, "column": name, "status": "fail",
                        "message": f"类型不支持: 源 {stype} → 目标 {cfg.tgt_db_type}"
                                   f"（{m['reason']}）"})
                    col_fail += 1
                elif m["level"] == "warn":
                    col_detail.append({
                        "table": t, "column": name, "status": "warn",
                        "message": f"源 {stype} → 建议 {m['target_type'] or '人工确认'}"
                                   f"（实际目标 {tc[1]}）: {m['reason']}"})
                    col_warn += 1
            # 目标多列（源没有的）
            for c in tgt_cols:
                if _norm_name(c[0], cfg.field_ide).upper() not in src_map:
                    col_detail.append({
                        "table": t, "column": str(c[0]), "status": "warn",
                        "message": "目标列源端不存在（取默认值/空）"})
                    col_warn += 1
            # 自动建表：逐列输出建表类型建议（对标 DTS 结构初始化）
            if auto_create and tt in tgt_missing:
                from core.sync.type_matrix import map_type as _mt
                for c in src_cols:
                    m = _mt(cfg.src_db_type, cfg.tgt_db_type, c[1])
                    if m["level"] == "ok" and not m["reason"]:
                        continue          # 无风险类型不刷屏
                    lvl = "warn"          # 建议仅提示，不拦截（建表已按建议类型规避）
                    col_warn += 1
                    col_detail.append({
                        "table": t, "column": str(c[0]),
                        "status": lvl,
                        "message": (f"建表建议: {c[1]} → {m['target_type'] or '人工确认'}"
                                    + (f"（{m['reason']}）" if m["reason"] else ""))})
    if col_fail:
        _add(items, "column_compat", "fail",
             f"{col_fail} 列不兼容（字段类型/缺失），请先修正表结构",
             col_detail)
    elif col_warn:
        _add(items, "column_compat", "warn",
             f"{col_warn} 列需隐式转换（可能截断/精度损失）", col_detail)
    else:
        _add(items, "column_compat", "pass", "列名与类型全部兼容")

    # ---- 4) 主键（upsert / realtime 需要定位行）----
    # 无主键表不是绝对不可同步：binlog 全列匹配可以定位，代价是「同值多行会被
    # 一并影响」。默认仍拒绝（安全），但允许 flink_config.allow_no_pk=true 显式放开。
    _allow_no_pk = bool((cfg.flink_config or {}).get("allow_no_pk", False))
    if cfg.save_mode == "upsert" or cfg.sync_mode == "realtime":
        pk_detail = []
        for t in tables:
            tt = _tgt_table(t)
            try:
                pk = _get_pk_column(tgt_conn, cfg.tgt_db_type,
                                    cfg.tgt_db_name, cfg.tgt_schema, tt)
            except Exception:
                pk = None
            if not pk:
                pk_detail.append({
                    "table": tt,
                    "message": "目标表无单列主键，upsert/实时无法定位行"})
        if pk_detail and _allow_no_pk:
            _add(items, "primary_key", "warn",
                 "目标表无主键（已按 allow_no_pk 放开）：删除/更新依赖全列匹配，"
                 "完全相同的多行会被一并影响，建议尽快补主键", pk_detail)
        elif pk_detail:
            _add(items, "primary_key", "fail",
                 "upsert/实时同步要求目标表有单列主键（确需同步无主键表请设 "
                 "flink_config.allow_no_pk=true，并知悉全列匹配的风险）", pk_detail)
        else:
            _add(items, "primary_key", "pass", "目标表主键满足")

    # ---- 5) 增量列 ----
    # binlog 轨道按位点回放，根本不需要「增量列」；旧实现一律强制要求，
    # 导致 binlog 实时任务被迫填一个用不到的列（无 id 列的表直接建不起来）。
    _use_binlog = ((cfg.flink_config or {}).get("engine") == "flink"
                   and (cfg.src_db_type or "").lower() in ("mysql", "mariadb"))
    if cfg.sync_mode in ("incremental", "realtime"):
        if _use_binlog:
            _add(items, "incremental_column", "pass",
                 "binlog 轨道：按位点回放，无需增量列")
        elif not cfg.incremental_column:
            _add(items, "incremental_column", "fail",
                 "增量/实时同步未指定增量列")
        else:
            try:
                src_cols = _get_columns(src_conn, cfg.src_db_type,
                                        cfg.src_db_name, cfg.src_schema,
                                        tables[0])
            except Exception:           # noqa: BLE001 - 取列失败按未知处理
                src_cols = []
            if src_cols and cfg.incremental_column.lower() not in \
                    [str(c).lower() for c in src_cols]:
                _add(items, "incremental_column", "fail",
                     f"增量列 {cfg.incremental_column} 不存在于源表")
            else:
                # 类型判定必须用 information_schema 的 data_type——
                # 修复：此前把列名（hit[0]）当类型传给 _category，
                # 任何列名都不是数值/时间类型 → 所有 incremental/realtime
                # 同步任务被预检查阻断（129/137 实测暴露）。
                dtype = ""
                try:
                    cur = src_conn.cursor()
                    if cfg.src_db_type in ("mysql", "mariadb"):
                        cur.execute(
                            "SELECT data_type FROM information_schema.columns "
                            "WHERE table_schema=%s AND table_name=%s "
                            "AND lower(column_name)=%s",
                            (cfg.src_db_name, tables[0],
                             cfg.incremental_column.lower()))
                        _row = cur.fetchone()
                        dtype = (_row[0] if _row else "") or ""
                    elif cfg.src_db_type in ("postgresql", "kingbase",
                                             "opengauss", "panwei"):
                        cur.execute(
                            "SELECT data_type FROM information_schema.columns "
                            "WHERE table_schema=%s AND table_name=%s "
                            "AND lower(column_name)=%s",
                            (cfg.src_schema or "public", tables[0],
                             cfg.incremental_column.lower()))
                        _row = cur.fetchone()
                        dtype = (_row[0] if _row else "") or ""
                except Exception:       # noqa: BLE001 - 探测失败按数值处理
                    dtype = ""
                cat = _category(dtype) if dtype else "num"
                if dtype and cat not in ("num", "date"):
                    _add(items, "incremental_column", "fail",
                         f"增量列 {cfg.incremental_column} 类型 "
                         f"{dtype} 不是数值/时间类型")
                else:
                    _add(items, "incremental_column", "pass",
                         f"增量列 {cfg.incremental_column} ({dtype or '按数值处理'})")

    # ---- 6) 数据级试写 / 容量预估 / 字符集 / 外键完整性 ----
    from core.sync import precheck_data as _pd
    sample_n = int(getattr(cfg, "precheck_sample_rows", config.SYNC_PRECHECK_SAMPLE_ROWS) or 0)
    if sample_n > 0:
        for t in tables[:config.SYNC_PRECHECK_MAX_TABLES]:                 # 最多试写 5 张表（控制预检耗时）
            try:
                r = _pd.check_data_sample(cfg, src_conn, tgt_conn, t, sample_n)
            except Exception as e:
                r = {"status": "warn", "message": f"数据级试写异常（跳过）: {e}",
                     "detail": []}
            if r:
                if r.get("status") == "fail":
                    # 试写按「映射建议」建临时表，而正式迁移按源端实际列元数据
                    # 经插件 _map_to_xxx_type 建表——两条路径口径不同。实测多起
                    # 试写失败（JSON 单引号、无精度 DECIMAL、达梦行长）但正式
                    # 迁移完全成功，试写 fail 会拦死本可成功的迁移。
                    # 降级为 warn 如实提示风险；真实结论由迁移结果 + verify 给出。
                    r = dict(r)
                    r["message"] = ("试写提示（不阻断，正式迁移按实际列元数据建表）: "
                                    + str(r.get("message") or ""))
                    r["status"] = "warn"
                _add(items, f"data_sample[{t}]", r["status"],
                     r["message"], r.get("detail"))
    try:
        r = _pd.check_capacity(cfg, src_conn, tables)
        _add(items, "capacity", r["status"], r["message"], r.get("detail"))
    except Exception as e:
        _add(items, "capacity", "warn", f"容量预估不可用: {e}")
    try:
        r = _pd.check_charset(cfg, src_conn, tgt_conn)
        _add(items, "charset", r["status"], r["message"], r.get("detail"))
    except Exception as e:
        _add(items, "charset", "warn", f"字符集探测不可用: {e}")
    if len(tables) >= 2:
        r = _pd.check_fk_parents(cfg, src_conn, tables)
        if r:
            _add(items, "fk_integrity", r["status"], r["message"], r.get("detail"))

    return _summary(items)


def _summary(items: List[dict]) -> Dict[str, Any]:
    fail = sum(1 for i in items if i["status"] == "fail")
    warn = sum(1 for i in items if i["status"] == "warn")
    return {"passed": fail == 0, "fail": fail, "warn": warn, "items": items}
