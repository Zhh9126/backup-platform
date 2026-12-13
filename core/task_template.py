# -*- coding: utf-8 -*-
"""批量导入模板（Excel）构建：数据库备份任务 / 文件备份任务。

为什么要有这个模块（而不是在路由里拼 CSV）：
  * 现场是「几十台库、几十台文件机」批量录入，CSV 里出现一个中文逗号或
    多一个空格就整行静默失败，用户看不出错在哪 —— 模板必须是带说明、
    带下拉、带示例行的 Excel；
  * Agent 通道上线后，导入必须能表达「走 Agent / 走 SSH / 自动」以及
    Agent 主机编号、SSH 凭据，老模板没法表达这些，只能建完再逐个点开改；
  * 表头用中文（与「网络设备批量导入模板」一致的风格），但导入端同时
    接受英文机器表头，程序化调用与历史模板不受影响。

模板结构（每个工作簿 3 个 sheet）：
  1. 填写说明 —— 通用规则 + 逐字段说明（必填 / 取值 / 示例）
  2. 备份任务清单 —— 表头 + 示例行 + 下拉校验 + 冻结首行（导入只读这张表）
  3. 取值参考 —— 库型默认端口、枚举中文对照、常用高级选项键

生成用 openpyxl（平台已依赖，用于报表/对比导出），不引入新包。
"""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

import config

# 表头样式：与产品主色一致（teal），白字加粗
HEAD_FILL = PatternFill("solid", fgColor="0F766E")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=10)
REQ_FILL = PatternFill("solid", fgColor="134E4A")
TITLE_FONT = Font(bold=True, size=13, color="0F172A")
NOTE_FONT = Font(size=9, color="475569")
THIN = Side(style="thin", color="CBD5E1")
CELL_BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP = Alignment(wrap_text=True, vertical="top")

# 非数据库负载：不出现在「数据库备份任务」模板的库型下拉里
NON_DB_TYPES = {
    "file", "vm", "object_storage", "synology", "ndmp", "san", "netdev",
    "os", "container", "docker", "k8s", "ai", "ai_backup", "rag",
    "rag_backup", "tape", "hdfs",
}

# 下拉首选顺序（主流 + 信创）；Excel 的 list 校验有 255 字符上限，
# 所以下拉只放这一批，全量库型在「取值参考」sheet 里列全。
DROPDOWN_DB_TYPES = [
    "mysql", "mariadb", "postgresql", "oracle", "kingbase", "opengauss",
    "dameng", "sqlserver", "redis", "mongodb",
]


def db_type_choices():
    """数据库类库型键全量列表（按可读顺序；用于取值参考 sheet 与校验）。"""
    ordered = ["mysql", "mariadb", "postgresql", "oracle", "kingbase",
               "opengauss", "dameng", "sqlserver", "panwei", "highgo",
               "uxdb", "tidb", "oceanbase", "redis", "mongodb", "neo4j",
               "elasticsearch", "opensearch", "gaussdb", "shentong", "db2",
               "informix", "sap_hana", "tdengine", "clickhouse"]
    try:
        from core.engines import supported_types
        avail = set(supported_types())
    except Exception:
        avail = set(ordered)
    out = [t for t in ordered if t in avail]
    # 引擎新增但未登记顺序的库型追加在后面，保证模板跟着引擎演进
    out += [t for t in sorted(avail) if t not in out and t not in NON_DB_TYPES]
    return out


# --------------------------------------------------------------------------
# 列定义
#   key       : 导入端规范化后的字段名
#   title     : 表格表头（中文；必填列带 *）
#   required  : 是否必填
#   values    : 下拉可选项（同时用于校验，None 表示自由填写）
#   example   : 示例行取值
#   note      : 字段说明（填在「填写说明」sheet）
# --------------------------------------------------------------------------
def _col(key, title, required=False, values=None, example="", note="", width=18):
    return {"key": key, "title": title + ("*" if required else ""),
            "required": required, "values": values, "example": example,
            "note": note, "width": width}


COMMON_TAIL = [
    _col("schedule_type", "调度类型", values=["cron", "interval", "none"],
         example="cron", width=14,
         note="cron=定时（填 Cron 表达式）；interval=按间隔（填间隔分钟）；none=手动"),
    _col("cron_expr", "Cron表达式", example="0 2 * * *", width=16,
         note="5 段：分 时 日 月 周。例：0 2 * * * = 每天 02:00；0 3 * * 0 = 每周日 03:00"),
    _col("interval_minutes", "间隔分钟", example="", width=12,
         note="调度类型=interval 时必填，最小 1 分钟"),
    _col("enabled", "启用", values=["1", "0"], example="1", width=10,
         note="1=启用（按调度自动跑）；0=停用；留空=停用。建议先导入停用，核对后再批量启用"),
    _col("retention_days", "保留天数", example="30", width=12,
         note="自动清理依据：超过 N 天的备份产物可被「定期清理」回收，留空=30"),
    _col("extra_options", "高级选项(JSON)", example="", width=34,
         note="可留空。常用键见「取值参考」sheet；JSON 写错会在导入时报行号+原因"),
    _col("remark", "备注", example="", width=22,
         note="仅备注用，不写入任务字段（示例行请保留「示例-」前缀，导入时自动跳过）"),
]


def db_columns():
    """数据库备份任务模板列（顺序即表格列顺序）。"""
    return [
        _col("name", "任务名称", True, example="OA-MySQL-生产", width=22,
             note="任务唯一展示名，建议「业务-库型-环境」。名称以「示例-」开头的行会被跳过"),
        _col("biz_system", "业务系统", example="OA 办公系统", width=16,
             note="归属业务系统（用于统计与看板分组），可留空"),
        _col("db_type", "数据库类型", True, values=DROPDOWN_DB_TYPES,
             example="mysql", width=14,
             note="填库型键或中文名（mysql / MySQL / 达梦 / 金仓…），默认端口见「取值参考」"),
        _col("host", "主机IP", True, example="192.168.1.21", width=16,
             note="数据库服务器地址。执行通道=Agent 代理时可留空（用 Agent 主机地址）"),
        _col("port", "端口", example="3306", width=10,
             note="留空取该库型默认端口"),
        _col("username", "数据库用户", example="root", width=14,
             note="备份用的数据库账号（逻辑备份需要导出权限；物理备份需要系统级权限）"),
        _col("password", "数据库密码", example="YourPwd@123", width=16,
             note="明文写在模板里，导入后平台加密存储；建议导入完成后删除本文件"),
        _col("db_name", "数据库名/服务名", example="oa_db", width=18,
             note="MySQL/PG 填库名；Oracle 填服务名；达梦填实例名。做全实例备份可留空"),
        _col("scope", "备份粒度", values=["全实例", "单库", "单表"], example="单库", width=12,
             note="全实例=整实例所有业务库；单库=只备「数据库名/服务名」；单表=备「表清单」里的表"),
        _col("schema", "模式名(Schema)", example="", width=16,
             note="Oracle/达梦的「库」是 schema，单库/单表时必须填（如 OAUSER）"),
        _col("tables", "表清单", example="", width=22,
             note="备份粒度=单表时填，多个用竖线分隔：t_order|t_user"),
        _col("backup_type", "备份类型",
             values=["full", "incremental", "differential"],
             example="full", width=14,
             note="full 全量 / incremental 增量（依赖上次备份链）/ differential 差异。"
                  "组合备份（全量+增量双调度）请先用页面创建"),
        _col("backup_mode", "备份方式", values=["logical", "physical"],
             example="logical", width=14,
             note="logical 逻辑（导出 SQL/dmp，跨版本恢复灵活）/ physical 物理（数据文件级，快）。"
                  "自定义脚本方式请用页面创建"),
        _col("dump_format", "备份格式", example="", width=14,
             note="可留空。MySQL: single/multi-db-tar；PG: custom/plain/directory"),
        _col("backup_transport", "执行通道", values=["auto", "lanfree", "lan"],
             example="auto", width=14,
             note="auto=有在线 Agent 优先走 Agent；lanfree=强制 Agent 代理（目标机免 SSH）；"
                  "lan=强制直连 SSH。Agent 主机需先在「Agent 管理」安装并在线"),
        _col("agent_host_id", "Agent主机编号", example="", width=14,
             note="执行通道=lanfree 时填；编号见「Agent 管理」列表"),
        _col("ssh_host", "SSH地址", example="", width=16,
             note="免纳管直连用：不填=与「主机IP」相同；已在「主机纳管」登记的主机可用「纳管主机ID」代替"),
        _col("ssh_port", "SSH端口", example="", width=10, note="留空=22"),
        _col("ssh_user", "SSH用户", example="", width=14, note="留空=root"),
        _col("ssh_password", "SSH密码", example="", width=16,
             note="免纳管 SSH 密码（平台加密存储）；用密钥认证的主机请走「主机纳管」"),
        _col("ssh_host_id", "纳管主机ID", example="", width=12,
             note="「主机纳管」里已登记的主机编号，填了就不必再写 SSH 地址/密码"),
    ] + COMMON_TAIL


def file_columns():
    """文件/目录备份任务模板列。"""
    return [
        _col("name", "任务名称", True, example="影像归档-本地目录", width=24,
             note="任务唯一展示名；名称以「示例-」开头的行会被跳过"),
        _col("biz_system", "业务系统", example="影像归档系统", width=16, note="归属业务系统，可留空"),
        _col("source_type", "源类型", True, values=["local", "remote"],
             example="local", width=12,
             note="local=平台本机目录；remote=远程主机目录（需填「源主机」）"),
        _col("source_paths", "源路径", True,
             example="/data/imaging|/data/imaging_idx", width=40,
             note="目录或文件绝对路径，多个用竖线分隔。Windows 写 D:/data（正斜杠）"),
        _col("source_host", "源主机", example="root@192.168.1.31:22", width=26,
             note="远程源必填：user@主机:端口。已有 Agent 的主机可直接写 agent:编号（免 SSH）"),
        _col("target_type", "目标类型", values=["local", "remote"], example="local", width=12,
             note="local=进平台统一备份存储（推荐，留空默认）；remote=回写到「目标主机」"),
        _col("target_host", "目标主机", example="", width=24,
             note="目标类型=remote 时必填，格式同「源主机」，支持 agent:编号"),
        _col("target_path", "目标路径", example="", width=20,
             note="目标类型=remote 时必填；local 留空=平台备份存储"),
        _col("exclude_patterns", "排除规则", example="*.tmp|/data/cache", width=26,
             note="多个用竖线分隔，支持通配符；不要在源路径内含的临时目录上做备份"),
        _col("backup_type", "备份类型", values=["full", "incremental"],
             example="full", width=14,
             note="full 全量 / incremental 增量（按文件指纹只传变化）。组合备份请用页面创建"),
        _col("backup_transport", "执行通道", values=["auto", "lanfree", "lan"],
             example="auto", width=14,
             note="auto=有在线 Agent 优先；lanfree=强制 Agent 代理（目标机免 SSH）；lan=强制 SSH 直连"),
        _col("file_mirror", "镜像备份", values=["1", "0"], example="0", width=12,
             note="1=产物同时展开为镜像目录树（可快速取单文件）"),
        _col("source_dedup", "源端去重", values=["1", "0"], example="0", width=12,
             note="1=只拉取变化文件（需源端可 SSH/Agent 取指纹），带宽敏感场景开启"),
        _col("stream_to_pool", "流式直采入去重池", values=["1", "0"], example="0", width=16,
             note="1=边传边切块写去重池（既不落完整中间产物，又能块级去重）"),
        _col("pool_target_id", "去重池ID", example="", width=12,
             note="流式直采/去重落池时填；留空=平台所有可用去重池"),
        _col("bandwidth_limit", "带宽限制(KB/s)", example="0", width=16,
             note="0=不限速；跨网闸/摆渡场景建议限速"),
        _col("compress_level", "压缩级别", example="0", width=12,
             note="0=平台默认（zstd level 3）；1-19 越大压缩越高、CPU 越重"),
    ] + COMMON_TAIL


# --------------------------------------------------------------------------
# 常用高级选项（写进「取值参考」sheet，避免用户猜 JSON 键名）
# --------------------------------------------------------------------------
DB_EXTRA_NOTES = [
    ("dump_format", "备份格式", "single / multi-db-tar / custom / plain / directory（按库型支持情况）"),
    ("tool_path", "工具路径", "数据库客户端未在 PATH 时指定 bin 目录，如 /opt/mysql840b/bin"),
    ("db_os_user", "数据库OS用户", "远端执行所用的系统账号（达梦 dmdba / 金仓 kingbase / Oracle oracle）"),
    ("retention_lock_days", "保留锁定天数", "备份成功后自动上锁，锁定期内禁止清理/删除（防勒索/合规）"),
    ("bad_block_check", "备份前坏块检测", "1=开启；值为 oracle/MySQL 系检测，发现坏块直接拦截备份"),
    ("auto_discover_new_dbs", "新建库自动纳管", "1=每次备份前扫描源实例新库并自动克隆同配置任务"),
    ("stream_to_pool", "流式直采入池", "1=备份流边收边切块入去重池（客户端不落整份中间产物）"),
    ("purge_binlog_after_backup", "备份后清理binlog", "1=备份成功后 PURGE 已备份的 binlog（MySQL 系）"),
    ("rman_channels", "RMAN通道数", "1-8，Oracle 物理备份并行通道"),
    ("include_system_dbs", "包含系统库", "1=全实例备份时把系统库一并纳入（默认排除）"),
    ("custom_script / custom_restore_script", "自定义脚本", "backup_mode=custom 时使用，需在页面创建后编辑"),
]

FILE_EXTRA_NOTES = [
    ("win_hash_verify", "Windows哈希校验", "1=Windows 通道拉回后逐文件校验 SHA256（默认开）"),
    ("win_max_files", "Windows文件数上限", "默认 50000，超过会提示改用目录分批"),
    ("staged_pull", "远端暂存后拉取", "1=远端先打包成整份再拉（可断点续传）；0=边打边传（默认）"),
    ("mirror_full_tree", "镜像保留全树", "1=镜像目录保留完整层级（默认按源根目录裁剪）"),
    ("dedup_scope", "去重范围", "global（跨任务共享）/ task（任务内共享）"),
    ("source_read_mode", "源读取模式", "普通 / 直读（用于特殊文件系统）"),
]


def _sheet_title(ws, text):
    ws["A1"] = text
    ws["A1"].font = TITLE_FONT


def _build_guide(ws, kind, columns):
    """填写说明 sheet：通用规则 + 逐字段说明表。"""
    _sheet_title(ws, "AIDBM %s批量导入模板 · 填写说明"
                 % ("数据库备份任务" if kind == "db" else "文件（目录）备份任务"))
    rules = [
        "1. 只填写「备份任务清单」这张表；表头不要改、不要删列，用不到的列留空即可（可整列删除）。",
        "2. 一行 = 一个备份任务。必填列在表头带 *。示例行（名称以「示例-」开头）导入时自动跳过。",
        "3. 文件名与扩展名不限，保存为 UTF-8 的 .xlsx 或 .csv 都能导入；请不要合并单元格。",
        "4. Agent 通道：先在「Agent 管理」把执行器装到目标机并保持在线，"
        "执行通道填 lanfree 并填 Agent主机编号即可免 SSH；填 auto 则由平台自动优选。",
        "5. 导入后任务默认按「启用」列执行；建议先全部导入为停用（填 0），核对无误再批量启用。",
        "6. 导入结果会逐行报错（第几行、哪个字段、为什么），不会因为一行失败而中断其余行"
        "（社区版任务配额达上限时除外）。",
        "7. 模板里的密码是明文：导入完成后请删除本文件，平台内已加密存储。",
    ]
    r = 3
    for line in rules:
        ws.cell(row=r, column=1, value=line).font = NOTE_FONT
        ws.cell(row=r, column=1).alignment = Alignment(wrap_text=False, vertical="center")
        r += 1

    r += 1
    ws.cell(row=r, column=1, value="字段说明").font = TITLE_FONT
    r += 1
    headers = ["列名", "必填", "取值", "说明", "示例"]
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row=r, column=i, value=h)
        c.fill, c.font, c.border = HEAD_FILL, HEAD_FONT, CELL_BORDER
        c.alignment = Alignment(horizontal="center", vertical="center")
    r += 1
    for col in columns:
        vals = "、".join(col["values"]) if col["values"] else "自由填写"
        ws.cell(row=r, column=1, value=col["title"]).font = Font(bold=True, size=9)
        ws.cell(row=r, column=2, value="必填" if col["required"] else "选填").font = NOTE_FONT
        ws.cell(row=r, column=3, value=vals).font = NOTE_FONT
        ws.cell(row=r, column=4, value=col["note"]).font = NOTE_FONT
        ws.cell(row=r, column=5, value=col["example"] or "").font = NOTE_FONT
        for i in range(1, 6):
            ws.cell(row=r, column=i).border = CELL_BORDER
            ws.cell(row=r, column=i).alignment = WRAP
        r += 1

    ws.column_dimensions["A"].width = 22
    ws.column_dimensions["B"].width = 8
    ws.column_dimensions["C"].width = 46
    ws.column_dimensions["D"].width = 76
    ws.column_dimensions["E"].width = 26


def _build_data(ws, columns, examples):
    """备份任务清单 sheet：表头 + 示例行 + 下拉校验 + 冻结。"""
    for i, col in enumerate(columns, start=1):
        c = ws.cell(row=1, column=i, value=col["title"])
        c.fill = REQ_FILL if col["required"] else HEAD_FILL
        c.font, c.border = HEAD_FONT, CELL_BORDER
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = col["width"]
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "A2"

    for row_idx, ex in enumerate(examples, start=2):
        for i, col in enumerate(columns, start=1):
            v = ex.get(col["key"], "")
            c = ws.cell(row=row_idx, column=i, value=v if v != "" else None)
            c.border = CELL_BORDER
            c.alignment = Alignment(vertical="center")

    # 下拉：只对枚举列，作用到 500 行（够批量导入；再多的可粘贴覆盖）
    for i, col in enumerate(columns, start=1):
        if not col["values"]:
            continue
        formula = '"%s"' % ",".join(col["values"])
        if len(formula) > 255:  # Excel 的 list 校验有 255 字符上限
            continue
        dv = DataValidation(type="list", formula1=formula, allow_blank=True,
                            showErrorMessage=True, errorStyle="warning",
                            errorTitle="取值不在模板建议范围",
                            error="建议使用下拉里的值；自定义值仍可保存，导入时会做校验。")
        ws.add_data_validation(dv)
        letter = get_column_letter(i)
        dv.add("%s2:%s500" % (letter, letter))
    ws.auto_filter.ref = "A1:%s1" % get_column_letter(len(columns))


def _build_reference(ws, kind):
    """取值参考 sheet：库型/端口、枚举中文对照、常用高级选项。"""
    title = ("数据库类型与默认端口" if kind == "db" else "源/目标类型说明")
    _sheet_title(ws, title)
    r = 3
    if kind == "db":
        heads = ["库型键", "显示名", "默认端口", "说明"]
        for i, h in enumerate(heads, start=1):
            c = ws.cell(row=r, column=i, value=h)
            c.fill, c.font, c.border = HEAD_FILL, HEAD_FONT, CELL_BORDER
        r += 1
        notes = {
            "mysql": "逻辑 mysqldump / 物理 xtrabackup（平台推送，目标机免安装）",
            "mariadb": "逻辑 / 物理 mariabackup",
            "postgresql": "逻辑 pg_dump / 物理 pg_basebackup",
            "oracle": "逻辑 expdp / 物理 RMAN；备份粒度用 Schema",
            "kingbase": "金仓 V8/V9，逻辑 sys_dump / 物理 sys_basebackup",
            "opengauss": "openGauss / GaussDB，逻辑 gs_dump / 物理 gs_basebackup",
            "dameng": "达梦 DM8，逻辑 dexp / 物理联机备份；备份粒度用 Schema",
            "sqlserver": "物理 BACKUP DATABASE（需 SSH）/ 逻辑 JDBC 通道（免 SSH）",
            "redis": "RDB 快照；恢复需在纳管主机上执行",
            "mongodb": "mongodump 归档",
            "neo4j": "图库 dump",
            "elasticsearch": "索引快照",
        }
        for t in db_type_choices():
            ws.cell(row=r, column=1, value=t).font = Font(bold=True, size=9)
            ws.cell(row=r, column=2, value=config.DB_DISPLAY_NAMES.get(t, t)).font = NOTE_FONT
            ws.cell(row=r, column=3, value=config.DEFAULT_PORTS.get(t, "")).font = NOTE_FONT
            ws.cell(row=r, column=4, value=notes.get(t, "")).font = NOTE_FONT
            for i in range(1, 5):
                ws.cell(row=r, column=i).border = CELL_BORDER
                ws.cell(row=r, column=i).alignment = WRAP
            r += 1
    else:
        heads = ["列", "取值", "含义"]
        for i, h in enumerate(heads, start=1):
            c = ws.cell(row=r, column=i, value=h)
            c.fill, c.font, c.border = HEAD_FILL, HEAD_FONT, CELL_BORDER
        r += 1
        rows = [
            ("源类型", "local", "平台本机目录（平台服务器上的路径）"),
            ("源类型", "remote", "远程主机目录（必须填源主机：user@ip:port 或 agent:编号）"),
            ("目标类型", "local", "产物进平台统一备份存储（推荐；只需填源信息）"),
            ("目标类型", "remote", "产物回写到目标主机（需填目标主机 + 目标路径）"),
            ("执行通道", "auto", "有在线 Agent 优先走 Agent，否则 SSH 直连"),
            ("执行通道", "lanfree", "强制 Agent 代理：被备份主机不开 SSH，数据经 Agent 转发"),
            ("执行通道", "lan", "强制 SSH 直连：需要 SSH 凭据或已纳管主机"),
        ]
        for a, b, c in rows:
            ws.cell(row=r, column=1, value=a).font = Font(bold=True, size=9)
            ws.cell(row=r, column=2, value=b).font = NOTE_FONT
            ws.cell(row=r, column=3, value=c).font = NOTE_FONT
            for i in range(1, 4):
                ws.cell(row=r, column=i).border = CELL_BORDER
                ws.cell(row=r, column=i).alignment = WRAP
            r += 1

    # 枚举中文对照
    r += 2
    ws.cell(row=r, column=1, value="中文写法也能识别（导入时自动归一）").font = TITLE_FONT
    r += 1
    pairs = [
        ("备份类型", "全量→full、增量→incremental、差异→differential"),
        ("备份方式", "逻辑→logical、物理→physical"),
        ("执行通道", "自动→auto、Agent代理→lanfree、直连/SSH→lan"),
        ("调度类型", "定时→cron、间隔→interval、手动→none"),
        ("备份粒度", "全实例→full_instance、单库→database、单表→table"),
        ("布尔列", "是/启用/1→开启；否/停用/0/留空→关闭"),
    ]
    for a, b in pairs:
        ws.cell(row=r, column=1, value=a).font = Font(bold=True, size=9)
        ws.cell(row=r, column=2, value=b).font = NOTE_FONT
        r += 1

    # 常用高级选项
    r += 2
    ws.cell(row=r, column=1, value="常用高级选项（写进「高级选项(JSON)」列）").font = TITLE_FONT
    r += 1
    heads = ["键", "名称", "说明"]
    for i, h in enumerate(heads, start=1):
        c = ws.cell(row=r, column=i, value=h)
        c.fill, c.font, c.border = HEAD_FILL, HEAD_FONT, CELL_BORDER
    r += 1
    for key, name, note in (DB_EXTRA_NOTES if kind == "db" else FILE_EXTRA_NOTES):
        ws.cell(row=r, column=1, value=key).font = Font(bold=True, size=9)
        ws.cell(row=r, column=2, value=name).font = NOTE_FONT
        ws.cell(row=r, column=3, value=note).font = NOTE_FONT
        for i in range(1, 4):
            ws.cell(row=r, column=i).border = CELL_BORDER
            ws.cell(row=r, column=i).alignment = WRAP
        r += 1
    ws.cell(row=r + 1, column=1,
            value='示例：{"retention_lock_days":7,"bad_block_check":1,"stream_to_pool":1}').font = Font(
        size=9, italic=True, color="0F766E")

    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 72
    ws.column_dimensions["D"].width = 46


DB_EXAMPLES = [
    {"name": "示例-MySQL单库逻辑备份", "biz_system": "OA 办公系统", "db_type": "mysql",
     "host": "192.168.1.21", "port": "3306", "username": "root",
     "password": "YourPwd@123", "db_name": "oa_db", "scope": "单库",
     "backup_type": "full", "backup_mode": "logical", "backup_transport": "auto",
     "schedule_type": "cron", "cron_expr": "0 2 * * *", "enabled": "1",
     "retention_days": "30", "remark": "每天 02:00 全量逻辑备份"},
    {"name": "示例-PG全实例Agent代理", "biz_system": "核心交易库", "db_type": "postgresql",
     "host": "", "port": "5432", "username": "postgres", "password": "YourPwd@123",
     "scope": "全实例", "backup_type": "full", "backup_mode": "physical",
     "backup_transport": "lanfree", "agent_host_id": "3", "schedule_type": "cron",
     "cron_expr": "0 3 * * *", "enabled": "0", "retention_days": "14",
     "extra_options": '{"retention_lock_days":7}', "remark": "走 Agent 免 SSH；先导入停用"},
    {"name": "示例-Oracle单Schema逻辑备份", "biz_system": "财务系统", "db_type": "oracle",
     "host": "192.168.1.25", "port": "1521", "username": "system",
     "password": "YourPwd@123", "db_name": "ORCL", "scope": "单库",
     "schema": "FIN", "backup_type": "full", "backup_mode": "logical",
     "backup_transport": "auto", "schedule_type": "none", "enabled": "1",
     "retention_days": "30", "remark": "Schema=FIN；手动执行"},
]

FILE_EXAMPLES = [
    {"name": "示例-本地目录全量", "biz_system": "影像归档系统", "source_type": "local",
     "source_paths": "/data/imaging|/data/imaging_idx", "target_type": "local",
     "backup_type": "full", "backup_transport": "auto", "schedule_type": "cron",
     "cron_expr": "30 1 * * *", "enabled": "1", "retention_days": "30",
     "remark": "平台本机目录，每天 01:30 全量"},
    {"name": "示例-远程目录Agent代理", "biz_system": "日志采集平台", "source_type": "remote",
     "source_paths": "/opt/app/logs", "source_host": "agent:3", "target_type": "local",
     "backup_type": "incremental", "backup_transport": "lanfree",
     "exclude_patterns": "*.tmp|*/cache/*", "stream_to_pool": "1",
     "schedule_type": "interval", "interval_minutes": "60", "enabled": "0",
     "retention_days": "7", "remark": "经 Agent 取数（免 SSH），每小时增量"},
    {"name": "示例-Windows远程目录", "biz_system": "报表工作站", "source_type": "remote",
     "source_paths": "D:/report|D:/report_tpl", "source_host": "zhouhuanhuan@192.168.1.24:22",
     "target_type": "local", "backup_type": "full", "backup_transport": "lan",
     "schedule_type": "cron", "cron_expr": "0 23 * * *", "enabled": "0",
     "retention_days": "14", "remark": "Windows 主机走 SSH；路径用正斜杠"},
]


def build_workbook(kind="db"):
    """返回 xlsx 字节流。kind: db | file"""
    kind = "file" if str(kind).lower() in ("file", "files") else "db"
    columns = db_columns() if kind == "db" else file_columns()
    examples = DB_EXAMPLES if kind == "db" else FILE_EXAMPLES
    wb = Workbook()
    ws_guide = wb.active
    ws_guide.title = "填写说明"
    _build_guide(ws_guide, kind, columns)

    ws_data = wb.create_sheet("备份任务清单")
    _build_data(ws_data, columns, examples)

    ws_ref = wb.create_sheet("取值参考")
    _build_reference(ws_ref, kind)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_csv(kind="db"):
    """兼容：`?format=csv` 仍返回 CSV（表头与 Excel 数据表一致）。"""
    import csv as _csv
    kind = "file" if str(kind).lower() in ("file", "files") else "db"
    columns = db_columns() if kind == "db" else file_columns()
    examples = DB_EXAMPLES if kind == "db" else FILE_EXAMPLES
    buf = io.StringIO()
    w = _csv.writer(buf)
    w.writerow([c["title"] for c in columns])
    for ex in examples:
        w.writerow([ex.get(c["key"], "") for c in columns])
    return buf.getvalue()


def template_filename(kind="db"):
    kind = "file" if str(kind).lower() in ("file", "files") else "db"
    zh = "数据库备份任务" if kind == "db" else "文件备份任务"
    return "AIDBM_%s导入模板.xlsx" % zh
