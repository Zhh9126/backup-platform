# -*- coding: utf-8 -*-
"""平台侧 SQL 导出 API（core/sql_export.py 的 HTTP 入口）。

能力
----
- ``POST /api/sql-export``：用原生直连（服务端游标 + 分批）把一段 SELECT 或
  一张表导出为 CSV / TSV / SQL 文件，返回行数、体积、列名与下载地址。
  取数走 :func:`core.native_conn.stream_query`，内存只与 batch_size 相关。
- ``GET  /api/sql-export/download/<name>``：下载导出产物。
- ``GET  /api/sql-export/list``：最近导出产物（扫目录，重启不丢）。
- ``DELETE /api/sql-export/<name>``：删除导出产物。

安全边界
--------
1. **只读**：只接受 ``SELECT`` / ``WITH`` / ``SHOW`` / ``DESCRIBE`` / ``EXPLAIN``
   开头的单条语句，拒绝多语句与任何 DDL/DML（导出是取数工具，不是执行器）。
2. 文件名由服务端生成（时间戳 + 随机后缀 + 白名单扩展名），下载与删除都做
   realpath 越界校验，不接受客户端传入路径。
3. 连接凭据只在本次请求内使用、不落库；也可传 ``task_id`` 复用任务连接配置
   （include_secret 取密码，与预检/对比同一条通道）。
"""
import os
import re
import secrets
import time

from flask import request, jsonify, send_file

import config
from auth import login_required
from core import models, sql_export as exporter, native_conn, db as core_db
from . import api_bp

DEFAULT_BATCH_ROWS = 1000
MAX_BATCH_ROWS = 20000
DEFAULT_MAX_ROWS = 0          # 0 = 不限制
MAX_ALLOWED_ROWS = 50000000   # 5000 万行兜底，防误操作导出整库

_READONLY_RE = re.compile(r"^\s*(select|with|show|describe|desc|explain)\b", re.I)
_FORBIDDEN_RE = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|"
    r"call|execute|exec|copy|load|into\s+outfile|into\s+dumpfile|replace)\b", re.I)
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_EXPORT_EXTS = (".csv", ".tsv", ".sql", ".csv.gz", ".tsv.gz", ".sql.gz")


def _export_root() -> str:
    root = os.path.join(config.BACKUP_ROOT, "exports", "sql")
    os.makedirs(root, exist_ok=True)
    return root


def _ensure_readonly(sql: str) -> str:
    """只读护栏：返回规范化 SQL，不合法抛 ValueError（调用方转 400）。"""
    text = str(sql or "").strip()
    if not text:
        raise ValueError("SQL 不能为空")
    # 先剥注释再判断，避免 /*x*/ DELETE 这类绕过
    probe = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    probe = re.sub(r"--[^\n]*", " ", probe).strip()
    body = probe.rstrip(";").strip()
    if ";" in body:
        raise ValueError("只支持单条语句：请去掉分号后的其它语句")
    if not _READONLY_RE.match(body):
        raise ValueError("只支持只读查询（SELECT / WITH / SHOW / DESCRIBE / EXPLAIN）")
    if _FORBIDDEN_RE.search(body):
        raise ValueError("检测到写操作关键字：导出通道只允许只读查询")
    return body


def _conn_from_request(data: dict) -> dict:
    """连接参数：task_id 优先（复用任务已存凭据），否则取请求体。"""
    task_id = data.get("task_id")
    if task_id:
        task = models.get_task(int(task_id), include_secret=True)
        if not task:
            raise ValueError("任务不存在: %s" % task_id)
        return {
            "db_type": (task.get("db_type") or "").lower(),
            "host": task.get("host"),
            "port": task.get("port"),
            "db": task.get("db_name"),
            "user": task.get("username"),
            "password": task.get("password"),
            "task_name": task.get("name") or "",
        }
    db_type = (data.get("db_type") or "").lower()
    if not db_type:
        raise ValueError("db_type 必填（或传 task_id 复用任务连接）")
    return {
        "db_type": db_type,
        "host": data.get("host"),
        "port": data.get("port"),
        "db": data.get("db") or data.get("database") or "",
        "user": data.get("username") or data.get("user") or "",
        "password": data.get("password") or "",
        "task_name": "",
    }


def _new_name(db_type: str, fmt: str, compress: bool, table: str = "") -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", (table or db_type or "query"))[:40]
    ext = {"csv": ".csv", "tsv": ".tsv", "sql": ".sql"}.get(fmt, ".out")
    if compress:
        ext += ".gz"
    return "%s_%s_%s%s" % (stamp, tag, secrets.token_hex(3), ext)


def _safe_path(name: str) -> str:
    """把客户端给的文件名映射到导出目录内的真实路径（越界直接拒绝）。"""
    if not name or not _SAFE_NAME_RE.match(name):
        raise ValueError("非法文件名")
    if not name.endswith(_EXPORT_EXTS):
        raise ValueError("不支持的文件类型")
    root = os.path.realpath(_export_root())
    path = os.path.realpath(os.path.join(root, name))
    if not path.startswith(root + os.sep):
        raise ValueError("非法路径")
    return path


@api_bp.route("/sql-export", methods=["POST"])
@login_required
def api_sql_export_run():
    """执行导出：返回产物信息与下载地址（201）。"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        conn = _conn_from_request(data)
        db_type = conn["db_type"]
        if db_type not in native_conn.NATIVE_DB_TYPES:
            raise ValueError(
                "该库型不支持原生直连导出: %s（支持 %s）；"
                "SQL Server 等无原生驱动的库型请用备份/对比通道"
                % (db_type, ", ".join(native_conn.NATIVE_DB_TYPES)))

        fmt = (data.get("fmt") or "csv").lower()
        compress = data.get("compress")
        compress = None if compress is None else bool(compress)
        batch = max(1, min(int(data.get("batch_size") or DEFAULT_BATCH_ROWS),
                           MAX_BATCH_ROWS))
        max_rows = int(data.get("max_rows") or DEFAULT_MAX_ROWS)
        if max_rows < 0:
            max_rows = 0
        if max_rows > MAX_ALLOWED_ROWS:
            raise ValueError("max_rows 过大（上限 %d）" % MAX_ALLOWED_ROWS)

        mode = (data.get("mode") or "sql").lower()
        table = str(data.get("table") or "").strip()
        # SQL 格式产物是 INSERT 语句，必须有目标表名；此前用 "query" 兜底会生成
        # `INSERT INTO "query"` 这种无法回放的产物（用户拿到手才发现），改为前置 400。
        if fmt == "sql" and not table:
            raise ValueError("SQL 格式（INSERT 语句）必须指定目标表名：请填写 table")
        name = _new_name(db_type, fmt, bool(compress), table)
        out_path = os.path.join(_export_root(), name)

        if mode == "table":
            if not table:
                raise ValueError("整表导出需要指定 table")
            res = exporter.export_table(
                db_type, conn["host"], conn["port"], conn["db"],
                conn["user"], conn["password"], table, out_path,
                columns=data.get("columns") or None,
                schema=(data.get("schema") or None),
                where=(data.get("where") or None),
                order_by=(data.get("order_by") or None),
                fmt=fmt, batch_size=batch, compress=compress,
                max_rows=max_rows)
        else:
            sql = _ensure_readonly(data.get("sql"))
            res = exporter.export_query(
                db_type, conn["host"], conn["port"], conn["db"],
                conn["user"], conn["password"], sql, out_path,
                fmt=fmt, batch_size=batch, compress=compress,
                max_rows=max_rows, table=table)

        res.update({
            "name": name,
            "download_url": "/api/sql-export/download/" + name,
            "size_human": core_db.human_size(res.get("bytes") or 0),
            "task_id": data.get("task_id"),
            "task_name": conn.get("task_name") or "",
            "mode": mode,
            "table": table,
            "where": data.get("where") or "",
            "sql": (data.get("sql") or "")[:500],
        })
        return jsonify(res), 201
    except native_conn.DriverUnavailable as e:
        return jsonify({"error": str(e), "driver_unavailable": True}), 400
    except (ValueError, ConnectionError) as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001  失败要带真实原因，不吞
        return jsonify({"error": "导出失败: %s" % (e or type(e).__name__)}), 500


@api_bp.route("/sql-export/list", methods=["GET"])
@login_required
def api_sql_export_list():
    """最近导出产物（扫目录；只读元信息）。"""
    limit = min(int(request.args.get("limit") or 30), 200)
    root = _export_root()
    items = []
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if not os.path.isfile(path) or not name.endswith(_EXPORT_EXTS):
            continue
        st = os.stat(path)
        items.append({
            "name": name,
            "bytes": st.st_size,
            "size_human": core_db.human_size(st.st_size),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            "download_url": "/api/sql-export/download/" + name,
        })
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return jsonify({"items": items[:limit], "total": len(items),
                    "root": root})


@api_bp.route("/sql-export/download/<name>", methods=["GET"])
@login_required
def api_sql_export_download(name):
    try:
        path = _safe_path(name)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not os.path.isfile(path):
        return jsonify({"error": "导出文件不存在（可能已被清理）"}), 404
    return send_file(path, as_attachment=True, download_name=name)


@api_bp.route("/sql-export/<name>", methods=["DELETE"])
@login_required
def api_sql_export_delete(name):
    try:
        path = _safe_path(name)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not os.path.isfile(path):
        return jsonify({"error": "导出文件不存在"}), 404
    try:
        os.remove(path)
    except OSError as e:
        return jsonify({"error": "删除失败: %s" % e}), 500
    return jsonify({"ok": True, "name": name})
