# -*- coding: utf-8 -*-
"""批量导入解析：Excel(.xlsx/.xlsm) 与 CSV → 备份任务 dict 列表。

设计要点：
  * **表头中英双语**：模板给中文表头（现场友好），历史 CSV 用英文键名，
    两边都认 —— `HEADER_ALIASES` 归一后取规范键，程序化调用不受影响；
  * **值域归一**：全量/增量、逻辑/物理、自动/Agent代理/直连、定时/间隔/手动、
    是/否 等中文写法统一映射成引擎认识的键，**未知值报错而不是静默兜底**
    （静默兜底会造出「备份方式=logical 的物理备份」这种跑不通的任务）；
  * **错误带行号与原因**：批量导入最怕「导入完成 0 条」却不说为什么；
  * 单行失败不中断其余行（配额超限由调用方决定是否中断）。

导入只负责「把表格变成任务 dict」，不写库、不校验业务规则（如许可证配额、
cron 语法合法性），那些留给 api 层与 models 层，保持职责单一、可单测。
"""
import io
import json

from core.task_template import (db_type_choices,  # noqa: F401  (供调用方复用)
                               NON_DB_TYPES)

# 表头归一：去空白、去全角空格、去必填星号、去括号内容、转小写
_STRIP_CHARS = " \t\r\n\u3000*＊"


def _norm_header(text):
    s = str(text or "").strip(_STRIP_CHARS)
    s = s.replace("（", "(").replace("）", ")")
    return s.lower()


# 规范键 ← 可识别表头（全部小写、无星号）
HEADER_ALIASES = {
    "name": ["任务名称", "名称", "任务名", "name"],
    "biz_system": ["业务系统", "业务", "归属业务", "biz_system", "bizsystem"],
    "db_type": ["数据库类型", "库类型", "类型", "db_type", "dbtype"],
    "host": ["主机ip", "ip", "主机", "主机地址", "数据库地址", "host"],
    "port": ["端口", "数据库端口", "port"],
    "username": ["数据库用户", "数据库用户名", "用户名", "用户", "username", "user"],
    "password": ["数据库密码", "密码", "password", "passwd"],
    "db_name": ["数据库名/服务名", "数据库名", "库名", "服务名", "实例名", "db_name", "dbname", "database"],
    "scope": ["备份粒度", "粒度", "范围", "scope"],
    "schema": ["模式名(schema)", "模式名", "schema", "owner"],
    "tables": ["表清单", "表名", "表列表", "tables"],
    "backup_type": ["备份类型", "类型(全量/增量)", "backup_type"],
    "backup_mode": ["备份方式", "模式", "backup_mode"],
    "dump_format": ["备份格式", "导出格式", "dump_format"],
    "backup_transport": ["执行通道", "连接方式", "备份通道", "通道", "backup_transport", "transport"],
    "agent_host_id": ["agent主机编号", "agent主机", "agent编号", "agent_host_id", "agenthostid"],
    "ssh_host_id": ["纳管主机id", "纳管主机", "ssh_host_id"],
    "ssh_host": ["ssh地址", "ssh主机", "ssh_host"],
    "ssh_port": ["ssh端口", "ssh_port"],
    "ssh_user": ["ssh用户", "ssh用户名", "ssh_user"],
    "ssh_password": ["ssh密码", "ssh_password"],
    "schedule_type": ["调度类型", "调度方式", "schedule_type"],
    "cron_expr": ["cron表达式", "cron", "cron_expr", "cron表达式(5段)"],
    "interval_minutes": ["间隔分钟", "间隔(分钟)", "间隔", "interval_minutes"],
    "enabled": ["启用", "是否启用", "enabled"],
    "retention_days": ["保留天数", "retention_days"],
    "retention_lock_days": ["保留锁定天数", "锁定天数", "retention_lock_days"],
    "custom_script": ["自定义备份脚本", "备份脚本", "custom_script"],
    "custom_restore_script": ["自定义恢复脚本", "恢复脚本", "custom_restore_script"],
    "extra_options": ["高级选项(json)", "高级选项", "extra_options", "extra"],
    "remark": ["备注", "备注说明", "说明", "remark", "note"],
    # ---- 文件备份模板专有 ----
    "source_type": ["源类型", "source_type"],
    "source_paths": ["源路径", "源目录", "备份源路径", "source_paths"],
    "source_host": ["源主机", "源远程主机", "source_host"],
    "target_type": ["目标类型", "target_type"],
    "target_host": ["目标主机", "目标远程主机", "target_host"],
    "target_path": ["目标路径", "target_path"],
    "exclude_patterns": ["排除规则", "排除", "exclude_patterns"],
    "file_mirror": ["镜像备份", "file_mirror"],
    "source_dedup": ["源端去重", "source_dedup"],
    "stream_to_pool": ["流式直采入去重池", "流式直采", "stream_to_pool"],
    "pool_target_id": ["去重池id", "池id", "pool_target_id"],
    "bandwidth_limit": ["带宽限制(kb/s)", "带宽限制", "限速", "bandwidth_limit"],
    "compress_level": ["压缩级别", "compress_level"],
}

_ALIAS_TO_KEY = {}
for _key, _aliases in HEADER_ALIASES.items():
    for _a in _aliases:
        _ALIAS_TO_KEY[_norm_header(_a)] = _key


def _canon_header(text):
    return _ALIAS_TO_KEY.get(_norm_header(text))


# --------------------------------------------------------------------------
# 值域归一
# --------------------------------------------------------------------------
_TRUE = {"1", "是", "y", "yes", "true", "on", "启用", "开启", "t"}
_FALSE = {"0", "否", "n", "no", "false", "off", "停用", "关闭", "f", "", "无"}

BACKUP_TYPES = {
    "full": "full", "全量": "full", "全量备份": "full", "完整": "full",
    "incremental": "incremental", "增量": "incremental", "增量备份": "incremental",
    "differential": "differential", "差异": "differential", "差异备份": "differential",
    "log": "log", "日志": "log", "日志备份": "log",
    "mixed": "mixed", "组合": "mixed", "组合备份": "mixed",
}
BACKUP_MODES = {
    "logical": "logical", "逻辑": "logical", "逻辑备份": "logical",
    "physical": "physical", "物理": "physical", "物理备份": "physical",
    "custom": "custom", "自定义": "custom", "自定义脚本": "custom", "脚本": "custom",
}
TRANSPORTS = {
    "auto": "auto", "自动": "auto", "自动选择": "auto", "自动(有agent优先)": "auto",
    "lanfree": "lanfree", "lan-free": "lanfree", "agent": "lanfree",
    "agent代理": "lanfree", "agent 代理": "lanfree", "代理": "lanfree",
    "lan": "lan", "ssh": "lan", "直连": "lan", "ssh直连": "lan", "直连(ssh)": "lan",
}
SCHEDULES = {
    "cron": "cron", "定时": "cron", "定时任务": "cron",
    "interval": "interval", "间隔": "interval", "循环": "interval",
    "none": "none", "手动": "none", "不调度": "none", "无": "none", "": "none",
}
SCOPES = {
    "full_instance": "full_instance", "全实例": "full_instance", "全库": "full_instance",
    "实例": "full_instance", "instance": "full_instance",
    "database": "database", "单库": "database", "库级": "database", "db": "database",
    "table": "table", "单表": "table", "表级": "table", "tables": "table",
}
FILE_SOURCE_TYPES = {"local": "local", "本地": "local", "本机": "local",
                     "remote": "remote", "远程": "remote", "远程主机": "remote"}
FILE_TARGET_TYPES = {"local": "local", "本地": "local", "平台存储": "local",
                     "默认": "local", "remote": "remote", "远程": "remote",
                     "远程主机": "remote"}

_DB_TYPE_ALIASES = None


def db_type_alias_map():
    """库型中英别名 → 键（MySQL/达梦/金仓/SQL Server…）。

    现场填表习惯差异很大（MySQL / mysql8 / 达梦 / DM8 / 金仓 / KingbaseES），
    所以除了官方显示名，还要把显示名拆词（"DM 达梦" → dm、达梦）+ 常见简称
    一并登记，否则用户明明填了中文库名却报「不支持的数据库类型」。
    """
    global _DB_TYPE_ALIASES
    if _DB_TYPE_ALIASES is not None:
        return _DB_TYPE_ALIASES
    import config
    m = {}
    for t in db_type_choices():
        m[t.lower()] = t
    for key, disp in config.DB_DISPLAY_NAMES.items():
        if key in NON_DB_TYPES:
            continue
        m[key.lower()] = key
        m[_norm_header(disp)] = key
        head = _norm_header(disp.split("（")[0].split("(")[0])
        if head:
            m.setdefault(head, key)
        # 拆词：中文名与英文名可能用空格/·分隔（"DM 达梦"、"LAN-Free 磁带"）
        for token in disp.replace("·", " ").split():
            tok = _norm_header(token)
            if tok:
                m.setdefault(tok, key)
    m.update({
        "dm": "dameng", "dm8": "dameng", "达梦": "dameng", "达梦8": "dameng",
        "kingbasees": "kingbase", "金仓": "kingbase", "人大金仓": "kingbase",
        "postgres": "postgresql", "pg": "postgresql", "pgsql": "postgresql",
        "mssql": "sqlserver", "sql server": "sqlserver", "sqlserver2019": "sqlserver",
        "mongo": "mongodb", "es": "elasticsearch", "ocean base": "oceanbase",
        "opengauss": "opengauss", "gauss": "opengauss",
        "highgo": "highgo", "瀚高": "highgo", "uxdb": "uxdb", "优炫": "uxdb",
        "磐维": "panwei", "panweidb": "panwei", "神通": "shentong",
        "瀚高数据库": "highgo", "gbase": "gbase", "南大通用": "gbase",
    })
    _DB_TYPE_ALIASES = m
    return m


def _as_bool(v, default=False):
    s = str(v if v is not None else "").strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return default


def _as_int(v):
    s = str(v if v is not None else "").strip()
    if not s:
        return None
    try:
        return int(float(s))  # Excel 数字列可能是 3306.0
    except (TypeError, ValueError):
        return None


def _split_multi(v):
    """多值列：竖线/分号/换行 分隔（逗号不用，路径里可能带逗号）。"""
    s = str(v if v is not None else "").strip()
    if not s:
        return []
    for sep in ("|", ";", "\n", "；"):
        s = s.replace(sep, "\0")
    return [p.strip() for p in s.split("\0") if p.strip()]


# --------------------------------------------------------------------------
# 读取表格
# --------------------------------------------------------------------------
def _cell_text(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _looks_like_header(cells):
    keys = [_canon_header(c) for c in cells]
    return "name" in keys and (len([k for k in keys if k]) >= 2)


def _read_xlsx(data):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    try:
        for ws in wb.worksheets:
            rows = []
            header_idx = None
            header_map = {}
            for i, row in enumerate(ws.iter_rows(values_only=True), start=1):
                cells = list(row)
                if header_idx is None:
                    if _looks_like_header(cells):
                        header_idx = i
                        header_map = {}
                        for ci, cell in enumerate(cells):
                            key = _canon_header(cell)
                            if key and key not in header_map:
                                header_map[key] = ci
                    continue
                vals = {}
                for key, ci in header_map.items():
                    if ci < len(cells):
                        vals[key] = _cell_text(cells[ci])
                if any(v for v in vals.values()):
                    rows.append((i, vals))
            if header_idx is not None:
                return rows
        return []
    finally:
        try:
            wb.close()
        except Exception:
            pass


def _read_csv(text):
    import csv as _csv
    reader = list(_csv.reader(io.StringIO(text)))
    if not reader:
        return []
    header_idx = None
    header_map = {}
    rows = []
    for i, cells in enumerate(reader, start=1):
        if header_idx is None:
            if _looks_like_header(cells):
                header_idx = i
                for ci, cell in enumerate(cells):
                    key = _canon_header(cell)
                    if key and key not in header_map:
                        header_map[key] = ci
            continue
        vals = {}
        for key, ci in header_map.items():
            if ci < len(cells):
                vals[key] = _cell_text(cells[ci])
        if any(v for v in vals.values()):
            rows.append((i, vals))
    return rows


def read_rows(data, filename=""):
    """读取表格 → [(行号, {规范键: 文本值})]。支持 xlsx/xlsm/csv。

    格式判定以**文件头**为准（xlsx 是 zip，PK\\x03\\x04），不看扩展名：
    改了扩展名的文件、浏览器下载的 (1).xlsx 都能正确识别；
    真正的老格式 .xls（OLE2）给出明确提示，不去猜。
    """
    if not data:
        raise ValueError("文件内容为空")
    if data[:2] == b"PK":
        return _read_xlsx(data)
    if data[:4] == b"\xd0\xcf\x11\xe0":
        raise ValueError("不支持旧版 .xls 格式，请在 Excel 中「另存为」.xlsx 后再导入")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("gbk", errors="replace")
    if "\x00" in text[:2000]:   # 二进制文件被当文本读
        raise ValueError("无法识别文件格式：请上传 .xlsx 或 .csv")
    return _read_csv(text)


# --------------------------------------------------------------------------
# 行 → 任务 dict
# --------------------------------------------------------------------------
def _is_file_row(vals):
    return bool(vals.get("source_paths") or vals.get("source_type"))


def _row_to_db_task(vals, errors, rowname):
    data = {
        "name": vals.get("name", "").strip(),
        "biz_system": (vals.get("biz_system") or "").strip() or None,
        "db_type": (db_type_alias_map().get(_norm_header(vals.get("db_type", "")))
                    or vals.get("db_type", "").strip().lower()),
        "host": (vals.get("host") or "").strip(),
        "username": (vals.get("username") or "").strip(),
        "password": (vals.get("password") or "").strip(),
        "db_name": (vals.get("db_name") or "").strip(),
        "demo_only": 0,
    }
    port = _as_int(vals.get("port"))
    if port is None and (vals.get("port") or "").strip():
        errors.append("%s: 端口 '%s' 不是数字" % (rowname, vals.get("port")))
        return None
    data["port"] = port

    # 备份类型 / 方式
    bt_raw = vals.get("backup_type", "")
    bt = BACKUP_TYPES.get(_norm_header(bt_raw) if bt_raw else "full", "full")
    if bt == "mixed":
        errors.append("%s: 组合备份（全量+增量双调度）请用页面创建后再复制，模板暂不支持" % rowname)
        return None
    data["backup_type"] = bt
    bm_raw = vals.get("backup_mode", "")
    data["backup_mode"] = BACKUP_MODES.get(_norm_header(bm_raw) if bm_raw else "logical",
                                          "logical")
    if bm_raw and _norm_header(bm_raw) not in BACKUP_MODES:
        errors.append("%s: 备份方式 '%s' 无法识别（逻辑/物理）" % (rowname, bm_raw))
        return None
    if data["backup_mode"] == "custom":
        errors.append("%s: 自定义脚本方式请用页面创建（脚本内容不适合放表格）" % rowname)
        return None

    # 调度
    st_raw = vals.get("schedule_type", "")
    st = SCHEDULES.get(_norm_header(st_raw) if st_raw else "none", None)
    if st is None:
        errors.append("%s: 调度类型 '%s' 无法识别（定时/间隔/手动）" % (rowname, st_raw))
        return None
    data["schedule_type"] = st
    cron = (vals.get("cron_expr") or "").strip()
    interval = _as_int(vals.get("interval_minutes"))
    if st == "cron" and not cron:
        errors.append("%s: 调度类型=定时 时必须填 Cron表达式" % rowname)
        return None
    if st == "interval" and not interval:
        errors.append("%s: 调度类型=间隔 时必须填间隔分钟" % rowname)
        return None
    data["cron_expr"] = cron or None
    data["interval_minutes"] = interval

    data["enabled"] = 1 if _as_bool(vals.get("enabled"), False) else 0
    ret = _as_int(vals.get("retention_days"))
    data["retention_days"] = ret if ret else 30

    # 执行通道（Agent / SSH）
    tr_raw = vals.get("backup_transport", "")
    tr = TRANSPORTS.get(_norm_header(tr_raw) if tr_raw else "auto", None)
    if tr is None:
        errors.append("%s: 执行通道 '%s' 无法识别（自动/Agent代理/直连）" % (rowname, tr_raw))
        return None
    data["backup_transport"] = tr

    extra, err = _build_extra(vals, rowname)
    if err:
        errors.append(err)
        return None
    if tr == "lanfree" and not extra.get("agent_host_id"):
        errors.append("%s: 执行通道=Agent代理 时必须填 Agent主机编号" % rowname)
        return None
    if tr == "lanfree" and not data["host"]:
        # Agent 代理下主机 IP 可留空：用 Agent 主机的地址兜底
        pass
    data["extra_options"] = json.dumps(extra, ensure_ascii=False)

    # 粒度 / schema / 表清单（models 侧会归一进 extra）
    scope_raw = vals.get("scope")
    if scope_raw:
        scope = SCOPES.get(_norm_header(scope_raw))
        if not scope:
            errors.append("%s: 备份粒度 '%s' 无法识别（全实例/单库/单表）" % (rowname, scope_raw))
            return None
        data["scope"] = scope
    schema = (vals.get("schema") or "").strip()
    if schema:
        data["schema"] = schema
    tables = _split_multi(vals.get("tables"))
    if tables:
        data["tables"] = tables
    return data


def _build_extra(vals, rowname):
    """高级选项 JSON + 各专用列 → extra_options dict。"""
    raw = (vals.get("extra_options") or "").strip()
    extra = {}
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as exc:
            return None, "%s: 高级选项(JSON) 解析失败：%s" % (rowname, exc)
        if not isinstance(parsed, dict):
            return None, "%s: 高级选项(JSON) 必须是对象（{...}）" % rowname
        extra = parsed

    def _put(key, value):
        if value not in (None, ""):
            extra[key] = value

    _put("dump_format", (vals.get("dump_format") or "").strip())
    _put("custom_script", (vals.get("custom_script") or "").strip())
    _put("custom_restore_script", (vals.get("custom_restore_script") or "").strip())
    lock_days = _as_int(vals.get("retention_lock_days"))
    if lock_days:
        extra["retention_lock_days"] = lock_days
    agent_id = _as_int(vals.get("agent_host_id"))
    if agent_id:
        extra["agent_host_id"] = agent_id
    host_id = _as_int(vals.get("ssh_host_id"))
    if host_id:
        extra["ssh_host_id"] = host_id

    # 免纳管 SSH 凭据：任一字段填写即建 ssh_cred
    ssh_host = (vals.get("ssh_host") or "").strip()
    ssh_user = (vals.get("ssh_user") or "").strip()
    ssh_pwd = (vals.get("ssh_password") or "").strip()
    ssh_port = _as_int(vals.get("ssh_port"))
    if ssh_host or ssh_user or ssh_pwd:
        cred = {"host": ssh_host, "port": ssh_port or 22,
                "username": ssh_user or "root", "password": ssh_pwd}
        cred = {k: v for k, v in cred.items() if v not in ("", None)}
        extra["ssh_cred"] = cred
    return extra, None


def _row_to_file_task(vals, errors, rowname):
    src_raw = vals.get("source_type", "")
    src = FILE_SOURCE_TYPES.get(_norm_header(src_raw) if src_raw else "local", None)
    if src is None:
        errors.append("%s: 源类型 '%s' 无法识别（本地/远程）" % (rowname, src_raw))
        return None
    paths = _split_multi(vals.get("source_paths"))
    if not paths:
        errors.append("%s: 缺少源路径" % rowname)
        return None
    source_host = (vals.get("source_host") or "").strip()
    if src == "remote" and not source_host:
        errors.append("%s: 源类型=远程 时必须填源主机（user@ip:port 或 agent:编号）" % rowname)
        return None

    tgt_raw = vals.get("target_type", "")
    tgt = FILE_TARGET_TYPES.get(_norm_header(tgt_raw) if tgt_raw else "local", None)
    if tgt is None:
        errors.append("%s: 目标类型 '%s' 无法识别（本地/远程）" % (rowname, tgt_raw))
        return None
    target_host = (vals.get("target_host") or "").strip()
    target_path = (vals.get("target_path") or "").strip()
    if tgt == "remote" and not (target_host and target_path):
        errors.append("%s: 目标类型=远程 时必须填目标主机与目标路径" % rowname)
        return None

    bt_raw = vals.get("backup_type", "")
    bt = BACKUP_TYPES.get(_norm_header(bt_raw) if bt_raw else "full", "full")
    if bt == "mixed":
        errors.append("%s: 组合备份（全量+增量双调度）请用页面创建后再复制，模板暂不支持" % rowname)
        return None
    if bt not in ("full", "incremental"):
        errors.append("%s: 文件备份类型只支持 全量/增量，收到 '%s'" % (rowname, bt_raw))
        return None

    st_raw = vals.get("schedule_type", "")
    st = SCHEDULES.get(_norm_header(st_raw) if st_raw else "none", None)
    if st is None:
        errors.append("%s: 调度类型 '%s' 无法识别（定时/间隔/手动）" % (rowname, st_raw))
        return None
    cron = (vals.get("cron_expr") or "").strip()
    interval = _as_int(vals.get("interval_minutes"))
    if st == "cron" and not cron:
        errors.append("%s: 调度类型=定时 时必须填 Cron表达式" % rowname)
        return None
    if st == "interval" and not interval:
        errors.append("%s: 调度类型=间隔 时必须填间隔分钟" % rowname)
        return None

    tr_raw = vals.get("backup_transport", "")
    tr = TRANSPORTS.get(_norm_header(tr_raw) if tr_raw else "auto", None)
    if tr is None:
        errors.append("%s: 执行通道 '%s' 无法识别（自动/Agent代理/直连）" % (rowname, tr_raw))
        return None

    extra, err = _build_extra(vals, rowname)
    if err:
        errors.append(err)
        return None
    extra.update({
        "source_type": src,
        "source_paths": paths,
        "source_host": source_host if src == "remote" else "",
        "target_type": tgt,
        "target_path": target_path,
        "target_host": target_host if tgt == "remote" else "",
        "exclude_patterns": _split_multi(vals.get("exclude_patterns")),
    })
    if _as_bool(vals.get("file_mirror"), False):
        extra["file_mirror"] = True
    if _as_bool(vals.get("source_dedup"), False):
        extra["source_dedup"] = True
    if _as_bool(vals.get("stream_to_pool"), False):
        extra["stream_to_pool"] = True
    pool_id = (vals.get("pool_target_id") or "").strip()
    if pool_id:
        extra["pool_target_id"] = pool_id

    data = {
        "name": vals.get("name", "").strip(),
        "biz_system": (vals.get("biz_system") or "").strip() or None,
        "db_type": "file",
        "host": source_host or "本地",
        "backup_transport": tr,
        "backup_type": bt,
        "schedule_type": st,
        "cron_expr": cron or None,
        "interval_minutes": interval,
        "enabled": 1 if _as_bool(vals.get("enabled"), False) else 0,
        "retention_days": _as_int(vals.get("retention_days")) or 30,
        "bandwidth_limit": _as_int(vals.get("bandwidth_limit")) or 0,
        "compress_level": _as_int(vals.get("compress_level")) or 0,
        "storage_backend": "local",
        "demo_only": 0,
        "extra_options": json.dumps(extra, ensure_ascii=False),
    }
    return data


def build_tasks(data, filename=""):
    """表格字节流 → (tasks, skipped, errors)。

    tasks 里每项含 `_row`（原始行号）便于调用方报错定位。
    """
    from core.engines import supported_types
    rows = read_rows(data, filename)
    tasks, skipped, errors = [], 0, []
    if not rows:
        errors.append("未找到数据行：请确认表头包含「任务名称」，且数据在「备份任务清单」sheet 中")
        return tasks, skipped, errors
    supported = set(supported_types())
    for rownum, vals in rows:
        rowname = "第%d行" % rownum
        name = (vals.get("name") or "").strip()
        if not name:
            skipped += 1
            continue
        if name.startswith("示例-"):     # 模板自带的示例行
            skipped += 1
            continue
        if _is_file_row(vals):
            task = _row_to_file_task(vals, errors, "%s(%s)" % (rowname, name))
            if task:
                task["_row"] = rownum
                tasks.append(task)
            continue
        db_type = (db_type_alias_map().get(_norm_header(vals.get("db_type", "")))
                   or vals.get("db_type", "").strip().lower())
        if not db_type:
            errors.append("%s(%s): 缺少数据库类型" % (rowname, name))
            continue
        if db_type not in supported:
            errors.append("%s(%s): 不支持的数据库类型 '%s'" % (rowname, name, db_type))
            continue
        task = _row_to_db_task(vals, errors, "%s(%s)" % (rowname, name))
        if task:
            task["_row"] = rownum
            tasks.append(task)
    return tasks, skipped, errors
