# -*- coding: utf-8 -*-
"""备份任务相关 API：增删改查、立即执行、模板下载、批量导入。"""
import csv
import io
import os
from flask import request, jsonify, make_response

from auth import login_required, verify_code_gate
from core import models, scheduler, db
from core.engines import supported_types, get_engine
from . import api_bp, contract

# 各类型拉库时过滤的系统库/模板库
# 注意：是否出现在本字典里 = 该库型「支持拉取列表」。Oracle/达梦 在 Oracle
# 语境下列的是 **schema（用户）**，系统 schema 由数据层 filter 剔除（见
# core/native_conn.ORACLE_SYSTEM_SCHEMAS），这里给空集即可。
_LIST_DB_SKIP = {
    "mysql": {"information_schema", "performance_schema", "mysql", "sys"},
    "mariadb": {"information_schema", "performance_schema", "mysql", "sys"},
    "postgresql": {"template0", "template1"},
    "kingbase": {"template0", "template1"},
    "sqlserver": {"master", "tempdb", "model", "msdb"},
    # Neo4j：system 为系统库（不可 dump），引擎经 cypher-shell SHOW DATABASES 拉取
    "neo4j": {"system"},
    # Oracle / 达梦：拉的是 schema 列表（12c+ 用 ORACLE_MAINTAINED，11g 回退名单过滤）
    "oracle": set(),
    "dameng": set(),
}

# 列表语义为 schema（用户）而非 database 的库型：前端提示文案用
_SCHEMA_LIST_TYPES = {"postgresql", "kingbase", "oracle", "dameng"}


def _secure_ssh_cred(extra_options):
    """extra_options.ssh_cred.password 加密保存（免纳管 SSH 执行通道）。

    - 前端传明文密码（无 _enc 标记）→ 加密后落库；
    - 前端未改密码（带 _enc=1，密文原样传回）→ 原样保留；
    - 解析失败时不修改原值（不影响任务其它字段保存）。
    """
    if not extra_options:
        return extra_options
    try:
        import json as _json
        eo = (_json.loads(extra_options) if isinstance(extra_options, str)
              else dict(extra_options))
        if not isinstance(eo, dict):
            return extra_options
        cred = eo.get("ssh_cred")
        if isinstance(cred, dict) and cred.get("password"):
            if not cred.get("_enc"):
                cred["password"] = db.encrypt_secret(str(cred["password"]))
                cred["_enc"] = 1
            eo["ssh_cred"] = cred
            return _json.dumps(eo, ensure_ascii=False)
    except Exception:
        pass
    return extra_options


def _fetch_db_list(db_type: str, task: dict):
    """拉取库列表：优先原有连接方式（SSH/本机客户端），失败或为空时回退 JDBC 通道。

    返回 (databases, via_jdbc, error)。databases 为空且 error 非空表示整体失败。
    """
    original_err = ""
    try:
        eng = get_engine(db_type, task, "", None)
        dbs = eng.list_databases()
        if dbs:
            return dbs, False, None
        original_err = "原有连接方式（SSH/本机客户端）未返回库列表"
    except Exception as e:
        original_err = f"{e}"
    try:
        from core import jdbc
        # 无 JDBC/原生直连通道的类型（如 Neo4j，只能靠 cypher-shell）不该被判成故障：
        # 引擎侧拿不到列表时返回空集，由前端提示「请手工填写库名」。
        if db_type not in jdbc.JDBC_DB_TYPES:
            return [], False, None
        dbs = jdbc.list_databases(
            db_type,
            task.get("host") or "127.0.0.1",
            int(task.get("port") or 0) or None,
            task.get("db_name") or "",
            task.get("username") or "",
            db.decrypt_secret(task.get("password") or ""),
        )
        return dbs, True, None
    except Exception as e2:
        return None, True, f"原有连接方式失败: {original_err}；JDBC 兜底失败: {e2}"

# 业务系统字段长度上限（字符数，中文按 1 计；设计 §10 A2）
BIZ_SYSTEM_MAX_LEN = 64


def _validate_biz_system(value, required: bool = True):
    """校验业务系统字段。返回错误提示字符串；通过时返回 None。

    Args:
        value: 请求体中的 biz_system 原始值（可能为 None / 非字符串）。
        required: True 表示空值判为错误（新建通道）；False 仅在非空时校验长度。

    Returns:
        错误信息字符串，或 None（校验通过）。
    """
    s = ("" if value is None else str(value)).strip()
    if not s:
        return "业务系统为必填" if required else None
    if len(s) > BIZ_SYSTEM_MAX_LEN:
        return f"业务系统长度不能超过 {BIZ_SYSTEM_MAX_LEN} 字符"
    return None


@api_bp.route("/tasks/<int:task_id>/stop", methods=["POST"])
@login_required
def api_task_stop(task_id):
    """停止运行中的备份任务（协作式取消，断点保留可续传）。"""
    row = db.query_one(
        "SELECT id FROM backup_records WHERE task_id=? AND status='running' "
        "ORDER BY id DESC LIMIT 1", (task_id,))
    if not row:
        # 僵尸状态自愈：任务 last_status 停在 running 但已无执行中记录
        # （进程中断/服务重启未回写终态）——顺手修正，前端刷新后按钮即恢复
        db.execute(
            "UPDATE backup_tasks SET last_status='failed' "
            "WHERE id=? AND last_status='running'", (task_id,))
        return jsonify({"error": "当前没有运行中的备份任务"
                                  "（任务状态缓存已自动修正，请刷新列表）"}), 400
    from core import cancel as cancel_mod
    if not cancel_mod.cancel(f"t{task_id}:r{row['id']}"):
        return jsonify({"error": "停止失败：该记录的执行上下文未注册"
                                  "（可能刚刚结束，请刷新确认）"}), 409
    return jsonify({"ok": True, "record_id": row["id"],
                    "message": "停止指令已发出，将在传输块边界生效"
                               "（断点已保留，重新发起将从断点续传）"})


@api_bp.route("/tasks/<int:task_id>/live-log", methods=["GET"])
@login_required
def api_task_live_log(task_id):
    """运行中/最近一次备份的实时操作日志尾部（前端轮询展示）。"""
    rec = db.query_one(
        "SELECT id, status, started_at, log_path, message FROM backup_records "
        "WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,))
    if not rec:
        return jsonify({"error": "任务还没有任何执行记录"}), 404
    tail, src, truncated = "", rec.get("log_path") or "", False
    if not src or not os.path.isfile(src):
        # 兜底：按任务号在操作日志目录找最新的现场文件
        # （尊重 LOG_DIR 环境变量——容器部署常把日志挂到 /data/logs）
        import glob
        from config import LOG_DIR as _log_dir
        cands = glob.glob(os.path.join(
            str(_log_dir), "operations", "*", f"backup_t{task_id}_*.log"))
        if cands:
            src = max(cands, key=os.path.getmtime)
    if src and os.path.isfile(src):
        try:
            size = os.path.getsize(src)
            with open(src, "rb") as f:
                if size > 16 * 1024:
                    f.seek(size - 16 * 1024)
                    truncated = True
                tail = f.read().decode("utf-8", "replace")
            if truncated:
                tail = "……（仅显示最后 16KB，完整日志见下载）……\n" + tail
        except OSError as e:
            tail = f"日志文件读取失败: {e}"
    elif rec["status"] == "running":
        tail = "（操作日志文件尚未生成，稍后自动刷新…）"
    progress, stage = 100, ""
    if rec["status"] == "running":
        from core.oplog import OperationLog
        progress, stage = OperationLog.progress_from_tail(tail)
    return jsonify({"record_id": rec["id"], "status": rec["status"],
                    "started_at": rec["started_at"], "log_path": src,
                    "log_tail": tail, "progress": progress, "stage": stage})


@api_bp.route("/tasks/<int:task_id>/precheck", methods=["POST"])
@login_required
def api_task_precheck(task_id):
    """备份预检：先探测该任务能否成功备份（配置/通道/源库/工具/空间）。

    预检是探测不是演练：不落盘产物、不改数据。ok=False 表示存在阻断项。
    """
    from core import backup_precheck
    try:
        res = backup_precheck.precheck_backup_by_id(task_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": "预检失败: %s" % e}), 500
    return jsonify(res)


@api_bp.route("/tasks/<int:task_id>/badblock-check", methods=["POST"])
@login_required
def api_task_badblock_check(task_id):
    """备份前坏块检测（A7 对标 DSG/鼎甲）。

    mode=fast（默认，SQL 视图级/CHECK QUICK）| full（Oracle RMAN VALIDATE
    CHECK LOGICAL，读全库耗时长）。只读不改数据。
    """
    from core import models, badblock_check
    task = models.get_task(task_id, include_secret=True)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    mode = (request.get_json(silent=True) or {}).get("mode") or "fast"
    try:
        res = badblock_check.check_bad_blocks(task, mode=mode)
    except Exception as e:
        return jsonify({"error": "坏块检测失败: %s" % e}), 500
    return jsonify(res)


def _db_list_payload(task: dict):
    """生成库列表响应体，返回 (payload, error)；error 非空时调用方返回 500。

    MySQL/MariaDB: SHOW DATABASES；PG/金仓: pg_database；
    Oracle/达梦: 引擎返回空时经 JDBC 拉取 schema；不支持的类型返回空列表。
    原有连接方式失败时自动回退 JDBC 通道（core/jdbc.py）。
    """
    db_type = (task.get("db_type") or "").lower()
    if db_type not in _LIST_DB_SKIP:
        return {"databases": [], "type": "none"}, None
    dbs, via_jdbc, err = _fetch_db_list(db_type, task)
    if err and not dbs:
        return {"databases": []}, f"拉取失败: {err}"
    skip = _LIST_DB_SKIP[db_type]
    dbs = [d for d in (dbs or []) if d not in skip]
    return {
        "databases": dbs,
        "type": "schemas" if db_type in _SCHEMA_LIST_TYPES else "databases",
        "via_jdbc": via_jdbc,
    }, None


@api_bp.route("/tasks/<int:task_id>/list-databases", methods=["GET"])
@login_required
def list_task_databases(task_id):
    """获取已保存任务的库列表（编辑态，保留兼容其它调用方）。"""
    task = models.get_task(task_id, include_secret=True)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    payload, err = _db_list_payload(task)
    if err:
        return jsonify({"error": err, "databases": []}), 500
    return jsonify(payload)


def _task_from_form(body: dict):
    """把任务向导表单参数转成一次性探测用 task dict（不落库）。

    返回 (task, error)；error 非空时调用方按 400 返回。编辑态传 task_id
    且密码留空时沿用库中已加密凭据，其余留空字段同样回填任务值。
    """
    db_type = str(body.get("db_type") or "").strip().lower()
    host = str(body.get("host") or "").strip()
    port = body.get("port")
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    db_name = str(body.get("db_name") or "").strip()
    if not db_type:
        return None, "请先选择数据库类型"
    if not host:
        return None, "请先填写主机地址"

    stored, tid = None, 0
    raw_id = body.get("task_id")
    if raw_id not in (None, "", 0, "0"):
        try:
            tid = int(raw_id)
            stored = models.get_task(tid, include_secret=True)
        except (TypeError, ValueError):
            stored, tid = None, 0

    # 引擎 / JDBC / native_conn 都按「已加密密文」读取并自行 decrypt_secret；
    # 表单传来的是明文需先加密，编辑态留空则直接复用库中密文。
    if stored and not password:
        pw_cipher = stored.get("password") or ""
    elif password.startswith(("sm4v1:", "enc:")):
        pw_cipher = password
    else:
        pw_cipher = db.encrypt_secret(password)

    if stored:
        port = port or stored.get("port")
        username = username or (stored.get("username") or "")
        db_name = db_name or (stored.get("db_name") or "")

    return {
        "id": tid,
        "name": "表单探测",
        "db_type": db_type,
        "host": host,
        "port": port,
        "username": username,
        "password": pw_cipher,
        "db_name": db_name,
        "extra_options": "{}",
    }, None


@api_bp.route("/tasks/list-databases", methods=["POST"])
@login_required
def list_form_databases():
    """按任务向导当前表单参数拉取库列表：不落库、不需要先保存任务。

    body: {db_type, host, port, username, password, db_name, task_id?}
    响应结构与 GET /tasks/<id>/list-databases 完全一致。
    """
    body = request.get_json(silent=True) or {}
    task, error = _task_from_form(body)
    if error:
        return jsonify({"error": error, "databases": []}), 400
    payload, err = _db_list_payload(task)
    if err:
        return jsonify({"error": err, "databases": []}), 500
    return jsonify(payload)


@api_bp.route("/custom-script/template", methods=["GET"])
@api_bp.route("/custom-scripts/template", methods=["GET"])
@login_required
def custom_script_template():
    """按数据库类型 + 备份范围返回自定义备份/恢复脚本模板。

    query: db_type（mysql/postgresql/oracle/dameng/sqlserver/mongodb/...）、
           scope（full_instance | full_database | single_table）
    返回的脚本可直接执行，界面一键填充后按需微调即可（全库/单表均支持）。
    """
    from core import custom_scripts
    db_type = (request.args.get("db_type") or "mysql").strip()
    scope = (request.args.get("scope") or custom_scripts.SCOPE_DATABASE).strip()
    tpl = custom_scripts.template(db_type, scope)
    tpl["scopes"] = [{"value": s, "label": custom_scripts.SCOPE_LABELS[s]}
                     for s in custom_scripts.SCOPES]
    return jsonify(tpl)


def _tables_payload(task: dict, database: str, schema: str):
    """直连优先（core/native_conn），失败回退 JDBC；返回 (payload, status)。"""
    db_type = (task.get("db_type") or "").lower()
    pw_plain = db.decrypt_secret(task.get("password") or "")
    conn, err = None, ""
    try:
        from core import native_conn
        conn = native_conn.connect(
            db_type, task.get("host"), task.get("port"), database,
            task.get("username"), pw_plain)
    except Exception as e:
        err = str(e)
    if conn is None:
        try:
            from core import jdbc
            conn = jdbc.connect(
                db_type, task.get("host"), task.get("port"), database,
                task.get("username"), pw_plain)
        except Exception as e:
            # 连不上/库不存在属于任务配置或目标环境问题，返回 400 而非 500
            return {"error": f"连接失败: {err or e}", "tables": []}, 400
    try:
        from core.data_compare import _list_tables
        tables = _list_tables(conn, db_type, database, schema)
    except Exception as e:
        return {"error": f"拉取表清单失败: {e}", "tables": []}, 400
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return {"tables": tables, "db": database, "count": len(tables)}, 200


@api_bp.route("/tasks/<int:task_id>/list-tables", methods=["GET"])
@login_required
def list_task_tables(task_id):
    """列出已保存任务库中的基础表（编辑态，保留兼容其它调用方）。"""
    task = models.get_task(task_id, include_secret=True)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    database = request.args.get("db") or task.get("db_name") or ""
    schema = request.args.get("schema") or ""
    payload, status = _tables_payload(task, database, schema)
    return jsonify(payload), status


@api_bp.route("/tasks/list-tables", methods=["POST"])
@login_required
def list_form_tables():
    """按任务向导当前表单参数拉取表清单：不落库、不需要先保存任务。

    body: 同 /tasks/list-databases，另可带 db / schema 覆盖库与模式。
    """
    body = request.get_json(silent=True) or {}
    task, error = _task_from_form(body)
    if error:
        return jsonify({"error": error, "tables": []}), 400
    database = str(body.get("db") or task.get("db_name") or "").strip()
    schema = str(body.get("schema") or "").strip()
    payload, status = _tables_payload(task, database, schema)
    return jsonify(payload), status


@api_bp.route("/tasks", methods=["GET"])
@login_required
def list_tasks():
    """列出备份任务（分页见 docs/api_conventions.md §2）。"""
    db_type = request.args.get("db_type")
    db_type_exclude = request.args.get("db_type_exclude")
    tasks = models.list_tasks(include_secret=False, db_type=db_type,
                              db_type_exclude=db_type_exclude)
    # 标签筛选（对标鼎甲「标签管理」）：?tag=核心生产 只返回打了该标签的任务
    _tag = (request.args.get("tag") or "").strip()
    if _tag:
        from core import tags as _tags
        _ids = set(_tags.entity_ids("task", _tag))
        tasks = [t for t in tasks if int(t.get("id") or 0) in _ids]
    # 列表直接带标签（前端徽章展示；一次查询避免 N+1）
    try:
        from core import tags as _tags2
        tasks = _tags2.annotate("task", tasks)
    except Exception:                          # noqa: BLE001 - 标签异常不影响任务列表
        pass
    # 注入真实运行状态：last_status 是任务表缓存，进程中断/服务重启后可能
    # 陈旧地停在 running（僵尸态）——停止按钮必须以 backup_records 的真实
    # running 记录为准，否则点了「停止」后端却报「当前没有运行中的备份任务」。
    running_ids = {int(r["task_id"]) for r in db.query(
        "SELECT DISTINCT task_id FROM backup_records WHERE status='running'")}
    # 运行中任务的实时进度：读最近 running 记录的日志尾解析阶段进度
    #（running 通常只有个位数，逐个读 16KB tail 成本可忽略）
    from core.oplog import OperationLog as _OpLog
    _recs = {int(r["task_id"]): r for r in db.query(
        "SELECT task_id, log_path FROM backup_records WHERE status='running' "
        "ORDER BY id DESC")}
    for t in tasks:
        tid = int(t.get("id") or 0)
        t["_running"] = tid in running_ids
        t["_progress"], t["_stage"] = (None, "")
        if t["_running"]:
            _src = (_recs.get(tid) or {}).get("log_path") or ""
            try:
                _tail = ""
                if _src and os.path.isfile(_src):
                    with open(_src, "rb") as _f:
                        _sz = _f.seek(0, 2)
                        _f.seek(max(0, _sz - 16 * 1024))
                        _tail = _f.read().decode("utf-8", "replace")
                t["_progress"], t["_stage"] = _OpLog.progress_from_tail(_tail)
            except Exception:
                t["_progress"], t["_stage"] = 5, "初始化"
    # 对标英方列表列：下次备份时间 + 上次成功执行（一次分组 SQL，随列表批量注入）
    _succ = {}
    try:
        _succ = {int(r["task_id"]): str(r["ls"] or "")[:19] for r in db.query(
            "SELECT task_id, MAX(started_at) AS ls FROM backup_records "
            "WHERE status='success' GROUP BY task_id")}
    except Exception:
        _succ = {}
    # 抖动配置在此预取一次并复用：逐个任务查库会让 60 个任务的列表执行
    # 60+ 次 SQL（实测占单次请求耗时 83%，并发下被放大成秒级排队）。
    try:
        _jit = scheduler.jitter_config()
    except Exception:  # noqa: BLE001
        _jit = {"enabled": False, "slots": 0}
    for t in tasks:
        try:
            t["next_run_at"] = scheduler.next_run_display(t, jitter_cfg=_jit) or ""
        except Exception:
            t["next_run_at"] = ""
        t["last_success_at"] = _succ.get(int(t.get("id") or 0), "")
    # 统一分页：v1 默认 100/页；兼容路径默认返回全量（历史行为不变）
    default_size = 100 if request.path.startswith(contract.V1_PREFIX) else len(tasks) or 1
    _page, size, offset = contract.pagination_args(default_size=default_size,
                                                   max_size=1000)
    return contract.list_response(tasks[offset:offset + size], total=len(tasks),
                                  legacy=tasks)


@api_bp.route("/tasks", methods=["POST"])
@login_required
def create_task():
    data = request.get_json(force=True, silent=True) or {}
    if data.get("db_type") not in supported_types():
        return jsonify({"error": f"不支持的数据库类型: {data.get('db_type')}"}), 400
    if not data.get("name"):
        return jsonify({"error": "任务名称为必填"}), 400
    # backup_type 校验：必须是备份类型（full/incremental/differential/snapshot）。
    # 用户常把备份模式（logical/physical）误填进此字段——错误前置给出明确提示，
    # 而不是等运行时 BackupType() 枚举异常 500。
    _bt = (data.get("backup_type") or "full").strip().lower()
    if _bt in ("logical", "physical"):
        return jsonify({"error": "backup_type 应为备份类型（full/incremental/"
                                 "differential/snapshot），"
                                 f"不能填备份模式 '{_bt}'（logical/physical 应填"
                                 " backup_mode 字段）"}), 400
    if _bt not in ("full", "incremental", "differential", "snapshot"):
        return jsonify({"error": f"不支持的备份类型: {_bt}（可选 full/"
                                 "incremental/differential/snapshot）"}), 400
    data["backup_type"] = _bt
    # 容器化负载没有「逻辑/物理」之分：backup_mode 归一为 db_type 本身，
    # 记录页「备份方式」才能如实显示「容器备份（Docker/Kubernetes）」。
    # 容器化/存储直连没有「逻辑/物理」之分：backup_mode 归一为 db_type 本身，
    # 备份通道（与库型正交）：只接受 auto / lan / lanfree，避免脏值静默生效
    _tp = str(data.get("backup_transport") or "").strip().lower()
    if _tp and _tp not in ("auto", "lan", "lanfree"):
        return jsonify({"error": "backup_transport 只能是 auto / lan / lanfree"}), 400
    if _tp:
        data["backup_transport"] = _tp
    # 记录页「备份方式」才能如实显示。
    if data.get("db_type") in ("docker", "k8s"):
        data["backup_mode"] = data["db_type"]
    # 新建通道强校验（设计 §4.2.1 / §8.6）
    err = _validate_biz_system(data.get("biz_system"), required=True)
    if err:
        return jsonify({"error": err}), 400
    if data.get("extra_options"):
        data["extra_options"] = _secure_ssh_cred(data["extra_options"])
    from core import license as license_mod
    try:
        tid = models.create_task(data)
    except license_mod.QuotaExceededError as qe:
        return jsonify({"error": str(qe), "quota_exceeded": True}), 403
    except ValueError as ve:
        # 统一粒度字段非法（如 scope=table 未给 tables）前置报 400，
        # 不再让静默丢弃或 500 掩盖配置错误。
        return jsonify({"error": str(ve)}), 400
    scheduler.reload_scheduler()
    return jsonify({"id": tid, "ok": True}), 201


@api_bp.route("/tasks/<int:task_id>", methods=["GET"])
@login_required
def get_task(task_id):
    task = models.get_task(task_id, include_secret=False)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    # 与列表端点保持同一份派生字段：详情接口此前缺 next_run_at / last_success_at，
    # 任何按详情页展示"下次备份时间"的调用方都会拿到 undefined（表现为空）。
    try:
        task["next_run_at"] = scheduler.next_run_display(task) or ""
    except Exception:
        task["next_run_at"] = ""
    try:
        _row = db.query_one(
            "SELECT MAX(started_at) AS ls FROM backup_records "
            "WHERE status='success' AND task_id=?", (task_id,))
        task["last_success_at"] = str((_row or {}).get("ls") or "")[:19]
    except Exception:
        task["last_success_at"] = ""
    return jsonify(task)


@api_bp.route("/tasks/<int:task_id>", methods=["PUT"])
@login_required
def update_task(task_id):
    data = request.get_json(force=True, silent=True) or {}
    if not models.get_task(task_id):
        return jsonify({"error": "任务不存在"}), 404
    # 编辑通道「存在才校验」（设计 §4.2.2）：键缺失 → 跳过（保留部分更新语义）；
    # 键存在但为空/纯空白 → 400，防止已填值被清空。
    if "biz_system" in data:
        s = ("" if data.get("biz_system") is None else str(data["biz_system"])).strip()
        if not s:
            return jsonify({"error": "业务系统不能为空"}), 400
        err = _validate_biz_system(s, required=True)
        if err:
            return jsonify({"error": err}), 400
    if data.get("extra_options"):
        # ssh_cred 保护：局部更新（如只改 enabled/备注/环境变量）时若请求未携带
        # ssh_cred，自动保留任务原有凭据——防止整列覆盖导致远程执行通道静默丢失
        try:
            import json as _json
            new_eo = (_json.loads(data["extra_options"])
                      if isinstance(data["extra_options"], str)
                      else dict(data["extra_options"]))
            if isinstance(new_eo, dict) and "ssh_cred" not in new_eo:
                old = models.get_task(task_id, include_secret=True) or {}
                old_eo = old.get("extra_options")
                old_eo = (_json.loads(old_eo) if isinstance(old_eo, str) else old_eo) or {}
                if isinstance(old_eo, dict) and old_eo.get("ssh_cred"):
                    new_eo["ssh_cred"] = old_eo["ssh_cred"]
                    data["extra_options"] = _json.dumps(new_eo, ensure_ascii=False)
        except Exception:
            pass
        data["extra_options"] = _secure_ssh_cred(data["extra_options"])
    # 容器化负载的 backup_mode 恒等于 db_type（与创建通道同一口径）
    _cur_task = models.get_task(task_id) or {}
    _eff_dt = data.get("db_type") or _cur_task.get("db_type")
    if _eff_dt in ("docker", "k8s"):
        data["backup_mode"] = _eff_dt
    # 2026-11-29 真机暴露：此处的「更新 + 返回」段曾被一次局部编辑误删，
    # 函数直接落到结尾返回 None → PUT /api/v1/tasks/<id> 恒 500，且**什么都没保存**
    # （前端编辑任务看起来失败，用户无法修改任何任务配置）。恢复该逻辑。
    try:
        models.update_task(task_id, data)
    except ValueError as ve:
        return jsonify({"error": str(ve)}), 400
    scheduler.reload_scheduler()
    # 语义明确化：实时保护依赖任务启用。任务停用（enabled=0）时实时捕获
    # 不会被守护接管（重启后也不会自动拉起），必须提示，避免保护盲区
    warnings = []
    try:
        merged = models.get_task(task_id) or {}
        if int(merged.get("rt_enabled") or 0) == 1 and not merged.get("enabled"):
            warnings.append(
                "任务已停用但开启了实时备份保护：停用状态下实时捕获不会被守护接管"
                "（重启平台后也不会自动拉起），存在保护盲区；如需实时保护请同时启用任务")
    except Exception:
        pass
    return jsonify({"ok": True, "warnings": warnings})


@api_bp.route("/tasks/<int:task_id>", methods=["DELETE"])
@login_required
def delete_task(task_id):
    # P0-2：删除任务（连带全部备份记录）属高危操作，开关开启时需验证码
    gate = verify_code_gate(request.get_json(silent=True) or {})
    if gate:
        return jsonify(gate[0]), gate[1]
    # 不存在的任务必须如实 404，否则前端会提示「删除成功」但实际什么都没删
    if not db.query_one("SELECT id FROM backup_tasks WHERE id=?", (task_id,)):
        return jsonify({"error": "任务不存在"}), 404
    # 运行中任务：先发停止指令再删（前后端一致——删除按钮始终可见）
    row = db.query_one(
        "SELECT id FROM backup_records WHERE task_id=? AND status='running' "
        "ORDER BY id DESC LIMIT 1", (task_id,))
    if row:
        from core import cancel as cancel_mod
        cancel_mod.cancel(f"t{task_id}:r{row['id']}")
    # 保留锁守卫（防勒索/不可变）会抛 ValueError：这是业务拒绝，必须 400 +
    # 可读原因。此前未捕获 → 前端只看到「服务器内部错误」，用户不知道
    # 是因为有锁定记录挡着（2026-11-14 防勒索深度测试实测）。
    try:
        models.delete_task(task_id)
    except ValueError as exc:
        return jsonify({
            "error": str(exc),
            "locked_records": True,
            "hint": "在「防勒索保护 / 备份记录」里解锁（需填原因）或等待保留锁到期后重试",
        }), 400
    scheduler.reload_scheduler()
    return jsonify({"ok": True, "stopped_running": bool(row)})


@api_bp.route("/tasks/<int:task_id>/run", methods=["POST"])
@login_required
def run_task(task_id):
    data = request.get_json(force=True, silent=True) or {}
    backup_type = data.get("backup_type")
    # 任务级「是否使用备份插件」：require 模式且插件缺失时直接阻止（错误前置，
    # 避免跑一半才失败；auto/off 不影响）。
    try:
        from core import plugin_policy
        _task = models.get_task(task_id, include_secret=True) or {}
        _pol = plugin_policy.assert_task(_task)
        if not _pol.get("ok"):
            return jsonify({"error": _pol.get("message") or "插件策略未满足",
                            "plugin_policy": _pol}), 400
    except Exception:
        pass
    # 三层 CPU 保护的 API 端实时复查：>70% 直接拒绝，不进入执行队列。
    # 探测失败/模块异常一律 fail-open，不因保护逻辑阻断正常备份。
    try:
        from core import source_guard
        gate = source_guard.check_api_guard(task_id)
        if gate.get("blocked"):
            return jsonify({
                "error": gate.get("message") or "源端 CPU 负载过高，已拒绝本次备份",
                "source_guard": gate,
            }), 429
    except Exception:
        pass
    # 显式异步：所有库型统一投递并行队列，多个任务的「立即备份」可同时发起。
    # 不传 async 时保持原有同步语义（兼容 E2E / 调度 / 存量调用方）。
    if data.get("async") or data.get("run_async"):
        rec = scheduler.submit_task_now(task_id, backup_type=backup_type,
                                        operator="run-async")
        if not rec.get("accepted"):
            if rec.get("duplicate"):
                return jsonify(rec), 409
            # 准入拦截（磁盘/内存不足）不是「任务不存在」，按 507 返回，
            # 否则前端拿到 404 会提示成任务已被删除（2026-11-27 实测）。
            if str(rec.get("status")) == "blocked":
                return jsonify(rec), 507
            return jsonify(rec), 404
        return jsonify(rec), 202
    if scheduler.is_task_submitted(task_id):
        return jsonify({"error": "该任务已在并行执行队列中，请等待本次完成"}), 409
    record = scheduler.run_task_now(task_id, backup_type=backup_type)
    if not record:
        return jsonify({"error": "任务不存在"}), 404
    # 同步通道并发去重：上一次仍在执行时如实返回 409（此前会并发跑两次，
    # 同一任务目录下同秒产物同名，后跑的覆盖先跑的）
    if record.get("duplicate"):
        return jsonify(record), 409
    # 文件备份异步执行时返回 202 + accepted
    if record.get("accepted"):
        return jsonify(record), 202
    # 准入拦截（磁盘/内存不足）：此前以 200 返回，调用方（外部集成、
    # 一键备份、脚本）会把 success=false 的 body 当成功，误判「备份已完成」。
    # 507 Insufficient Storage 语义最贴合，前端按 error 字段展示原因。
    if str(record.get("status")) == "blocked":
        return jsonify(record), 507
    return jsonify(record)


@api_bp.route("/tasks/<int:task_id>/retry", methods=["POST"])
@login_required
def retry_task(task_id):
    """任务中心：重跑该任务最近一条失败记录（取消/重试/删除闭环）。"""
    row = db.query_one(
        "SELECT id, backup_type FROM backup_records WHERE task_id=? "
        "AND status='failed' ORDER BY id DESC LIMIT 1", (task_id,))
    if not row:
        return jsonify({"error": "该任务没有可重试的失败记录"}), 404
    if scheduler.is_task_submitted(task_id):
        return jsonify({"error": "该任务已在并行执行队列中，请等待本次完成"}), 409
    record = scheduler.run_task_now(task_id, backup_type=row["backup_type"],
                                    operator="retry")
    if not record:
        return jsonify({"error": "任务不存在"}), 404
    if record.get("duplicate"):
        return jsonify(record), 409
    return jsonify(record), (202 if record.get("accepted") else 200)


@api_bp.route("/tasks/quick-backup", methods=["POST"])
@login_required
def quick_backup():
    """一键备份（对标中科热备"一键备份"）：批量立即执行备份。

    body: {"task_ids": [..]} 可选——缺省对**全部启用任务**触发；给了则按
    勾选清单触发。每个任务跑一次 full，统一投递并行队列同时发起（真实并行度
    由 max_concurrent_backups 控制），逐任务独立，失败互不影响。
    返回触发计数与逐任务受理结果，前端 toast 汇报即可。
    """
    data = request.get_json(force=True, silent=True) or {}
    ids = data.get("task_ids") or []
    if ids and not isinstance(ids, (list, tuple)):
        return jsonify({"error": "task_ids 必须是整数列表"}), 400
    try:
        wanted = set(int(i) for i in ids)
    except (TypeError, ValueError):
        return jsonify({"error": "task_ids 必须是整数列表"}), 400
    tasks = models.list_tasks(include_secret=False) or []
    enabled = [t for t in tasks if t.get("enabled")]
    targets = ([t for t in enabled if int(t.get("id")) in wanted]
               if wanted else enabled)
    if not targets:
        return jsonify({"error": "没有可备份的启用任务"}), 400
    results = []
    for t in targets:
        tid = int(t["id"])
        try:
            # 并行提交：此处只做投递（毫秒级），不再同步等待整个备份跑完，
            # 因此 N 个任务可在同一批里同时发起。
            rec = scheduler.submit_task_now(tid, backup_type="full",
                                            operator="quick-backup")
            results.append({"task_id": tid, "task_name": t.get("name"),
                            "ok": bool(rec.get("accepted")),
                            "duplicate": bool(rec.get("duplicate")),
                            "message": (rec.get("message") or rec.get("error")
                                        or "")[:120]})
        except Exception as exc:  # 单任务失败不影响其余
            results.append({"task_id": tid, "task_name": t.get("name"),
                            "ok": False, "message": str(exc)[:120]})
    triggered = sum(1 for r in results if r["ok"])
    try:
        stats = scheduler.concurrency_stats()
    except Exception:
        stats = {}
    return jsonify({"ok": True, "triggered": triggered,
                    "total": len(targets), "results": results,
                    "parallel": True, "concurrency": stats,
                    "message": f"已并行提交 {triggered}/{len(targets)} 个备份任务"})


@api_bp.route("/tasks/<int:task_id>/discover", methods=["POST"])
@login_required
def discover_task_databases(task_id):
    """新建库自动发现（对标 AXUS「备新建库」）：手动触发一次源实例新库扫描。"""
    from core import auto_discover
    data = request.get_json(force=True, silent=True) or {}
    r = auto_discover.discover_for_task(task_id, operator=data.get("operator") or "")
    return jsonify(r), (200 if r.get("ok") else 400)


# ------------------------- 模板下载 -------------------------
@api_bp.route("/tasks/template", methods=["GET"])
@login_required
def download_template():
    t = request.args.get("type", "db")
    buf = io.StringIO()
    w = csv.writer(buf)
    # biz_system 紧随 name 之后；批量通道不强制必填（设计 §4.2.3 / §8.6），
    # 缺列或留空时落 NULL，由 R2 回退到任务名展示。
    w.writerow(["name", "biz_system", "db_type", "host", "port", "username", "password", "db_name",
                "backup_type", "backup_mode", "schedule_type", "cron_expr", "interval_minutes",
                "enabled", "retention_days", "extra_options", "备注说明"])
    if t == "db":
        w.writerow(["示例-mysql库备份", "OA 办公系统", "mysql", "192.168.1.1", "3306", "root", "yourpassword",
                    "mydb", "full", "logical", "cron", "0 2 * * *", "", "1", "30", "", "每天凌晨2点全量逻辑备份"])
        w.writerow(["示例-pg逻辑备份", "核心交易库", "postgresql", "192.168.1.2", "5432", "postgres", "pass",
                    "mydb", "full", "logical", "none", "", "", "1", "30", "", "手动执行"])
    else:
        w.writerow(["示例-本地文件", "影像归档系统", "file", "", "", "", "", "",
                    "full", "logical", "none", "", "", "1", "30",
                    '{"source_type":"local","source_paths":["C:/data"],"target_type":"local","target_path":"D:/backup"}',
                    "本地文件全量备份"])
        w.writerow(["示例-远程文件", "日志采集平台", "file", "", "", "", "", "",
                    "full", "logical", "none", "", "", "1", "30",
                    '{"source_type":"remote","source_paths":["/opt"],"source_host":"root@192.168.1.100:22","target_type":"local","target_path":"E:/backup"}',
                    "远程文件无Agent备份"])
    resp = make_response(buf.getvalue().encode("utf-8-sig"))
    resp.headers["Content-Type"] = "text/csv; charset=utf-8-sig"
    resp.headers["Content-Disposition"] = "attachment; filename=backup_task_template.csv"
    return resp


# ------------------------- 批量导入 -------------------------
@api_bp.route("/tasks/import", methods=["POST"])
@login_required
def import_tasks():
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "请上传 CSV 文件"}), 400
    try:
        content = f.read().decode("utf-8-sig")
    except Exception:
        return jsonify({"error": "无法读取文件，请确认是 UTF-8 编码的 CSV"}), 400
    reader = csv.DictReader(io.StringIO(content))
    from core import license as license_mod  # 配额异常在下方 except 中使用
    created, skipped = 0, 0
    errors = []
    for i, row in enumerate(reader, start=2):
        name = (row.get("name") or "").strip()
        db_type = (row.get("db_type") or "").strip().lower()
        if not name or not db_type:
            skipped += 1; continue
        if name.startswith("示例-"):
            skipped += 1; continue
        if db_type not in supported_types():
            errors.append(f"第{i}行: 不支持的数据库类型 '{db_type}'"); continue
        data = {
            "name": name, "db_type": db_type,
            # 批量导入不强制必填：缺列/空值落 NULL，展示走 R2 回退（设计 §4.2.3）
            "biz_system": (row.get("biz_system") or "").strip() or None,
            "host": (row.get("host") or "").strip(),
            "port": int(row["port"]) if row.get("port") else None,
            "username": (row.get("username") or "").strip(),
            "password": (row.get("password") or "").strip(),
            "db_name": (row.get("db_name") or "").strip(),
            "backup_type": (row.get("backup_type") or "full").strip(),
            "backup_mode": (row.get("backup_mode") or "logical").strip(),
            "schedule_type": (row.get("schedule_type") or "none").strip(),
            "cron_expr": (row.get("cron_expr") or "").strip() or None,
            "interval_minutes": int(row["interval_minutes"]) if row.get("interval_minutes") else None,
            "enabled": int(row.get("enabled", "0") or 0),
            "retention_days": int(row.get("retention_days", "30") or 30),
            "extra_options": (row.get("extra_options") or "").strip(),
            "demo_only": 0,
        }
        try:
            models.create_task(data)
            created += 1
        except license_mod.QuotaExceededError as qe:
            errors.append(f"【社区版配额达到上限】第{i}行({name})未能导入并终止后续导入: {qe}")
            break
        except Exception as e:
            errors.append(f"第{i}行({name}): {e}")
    scheduler.reload_scheduler()
    return jsonify({"created": created, "skipped": skipped, "errors": errors})

# ---------------- 测试连接（任务表单，全数据库类型通用） ----------------

# 协议兼容库型 → 复用基础探测实现（与引擎注册同族映射）
_TEST_CONN_FAMILY = {
    "mariadb": "mysql",
    "highgo": "postgresql",
    "uxdb": "postgresql",
    "opengauss": "postgresql",
    "panwei": "postgresql",
    "tidb": "mysql",
    "oceanbase": "mysql",
}


@api_bp.route("/tasks/test-connection", methods=["POST"])
@login_required
def test_task_connection():
    """按表单当前参数探测数据库连通性（不落库、纯探测）。

    body: {db_type, host, port, username, password, db_name, task_id?}
    - password 为空且提供 task_id（编辑态未改密码）→ 用任务已存密码探测；
    - 平台内置探测未覆盖的库型（sqlserver 等）自动走 JDBC 兜底。
    """
    body = request.get_json(silent=True) or {}
    db_type = (body.get("db_type") or "").strip()
    host = (body.get("host") or "").strip()
    port = body.get("port")
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    db_name = (body.get("db_name") or "").strip()

    if not db_type:
        return jsonify({"ok": False, "message": "请先选择数据库类型"}), 400
    if not host:
        return jsonify({"ok": False, "message": "请填写主机地址"}), 400

    # 编辑态密码留空 → 复用任务已存密码；其余留空字段同样回填任务值
    task_id = body.get("task_id")
    if task_id:
        try:
            t = models.get_task(int(task_id), include_secret=True)
            if t:
                if not password:
                    password = t.get("password") or ""
                if not host:
                    host = t.get("host") or ""
                if not port:
                    port = t.get("port")
                if not username:
                    username = t.get("username") or ""
                if not db_name:
                    db_name = t.get("db_name") or ""
        except (TypeError, ValueError):
            pass

    from core import probe
    probe_type = _TEST_CONN_FAMILY.get(db_type, db_type)
    ok, message = probe.probe_db_connection(
        probe_type, host, port, username, password, db_name, timeout=8)

    # 内置探测未覆盖（ok=None 且类型未知）→ JDBC 兜底（驱动随平台内置，零安装）
    if ok is None and "未知数据库类型" in str(message):
        ok, message = probe._probe_via_jdbc(db_type, host, port, username,
                                            password, 8, db_name)

    result = {"ok": bool(ok) if ok is not None else False,
              "known": ok is not None,
              "db_type": db_type, "host": host, "port": port,
              "message": message or ("连接正常" if ok else "连接失败")}
    if ok is True:
        result["detail"] = "连接成功"
    elif ok is False:
        result["detail"] = "连接失败，请核对地址/端口/账号密码"
    else:
        result["detail"] = "无法确认（平台侧驱动/客户端缺失），可保存后用预检进一步验证"
    return jsonify(result)

@api_bp.route("/tasks/<int:task_id>/clone", methods=["POST"])
@login_required
def clone_task(task_id):
    """克隆任务（对标英方「克隆」）：复制全部配置，名称加「-克隆」后缀，默认停用。

    克隆体 enabled=0：避免与源任务双跑同一目标；用户核对配置后再手动启用。
    """
    src = models.get_task(task_id, include_secret=True)
    if not src:
        return jsonify({"error": f"任务不存在: {task_id}"}), 404
    from core.models import TASK_FIELDS
    data = {}
    for k in TASK_FIELDS:
        if k in ("id", "enabled", "demo_only"):
            continue
        v = src.get(k)
        if v is not None:
            data[k] = v
    data["name"] = f"{src.get('name') or '任务'}-克隆"
    data["enabled"] = 0
    try:
        new_id = models.create_task(data)
    except Exception as e:
        # 配额超限等业务性失败给出可读原因（与批量导入同口径）
        msg = str(e)
        if "Quota" in msg or "配额" in msg:
            return jsonify({"error": f"克隆失败（社区版配额限制）: {msg}"}), 400
        return jsonify({"error": f"克隆失败: {msg}"}), 400
    warning = ""
    try:
        scheduler.reload_scheduler()
    except Exception as e:  # noqa: BLE001
        # 不能静默吞掉：调度没重载时任务启用后不会执行，且排查无日志线索
        warning = "调度重载失败: %s" % (str(e) or type(e).__name__)
        try:
            import core.db as _db
            _db.get_logger("tasks").warning(
                "克隆任务 %s 后调度重载失败: %s", new_id, e)
        except Exception:
            pass
    return jsonify({"ok": True, "id": new_id, "warning": warning,
                    "message": f"已克隆为任务 {new_id}（默认停用，请核对后启用）"})
