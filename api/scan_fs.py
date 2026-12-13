# -*- coding: utf-8 -*-
"""无备份目录扫描恢复（特殊恢复）/ Oracle 实例发现 API。

权限（2026-12-04 收紧）：scan / instances / pull / pull-tree 全部要求
``backup.task.manage``——特殊恢复会用请求里带的任意主机 + SSH 凭据发起连接，
仅"登录"即可调用等于给只读账号一个跳板；此前 scan 在 perm_map 里是豁免项，
只读角色也能对任意主机做 SSH 探测，已移除豁免。

oracle-inventory 为 GET，仅需登录。
"""
import json

from flask import request, jsonify

from auth import current_operator, login_required, permission_required
from . import api_bp
from core import models, oracle_discover, scan_fs



def _task(data: dict) -> dict:
    """支持按 task_id 复用任务凭据，或直接传主机 + SSH 凭据。"""
    import core.db as db
    tid = data.get("task_id")
    if tid:
        try:
            task = models.get_task(int(tid), include_secret=True)
        except (TypeError, ValueError):
            task = None
        if not task:
            raise ValueError("任务不存在")
        return task
    host = str(data.get("host") or "").strip()
    if not host:
        raise ValueError("需要 task_id 或 host")
    cred = {"host": host, "port": int(data.get("ssh_port") or 22),
            "username": str(data.get("ssh_user") or "root")}
    if data.get("ssh_password"):
        cred["password"] = db.encrypt_secret(str(data["ssh_password"]))
    return {"id": 0, "host": host,
            "extra_options": json.dumps({"ssh_cred": cred})}


@api_bp.route("/scan-fs/scan", methods=["POST"])
@login_required
@permission_required("backup.task.manage")
def scan_fs_scan():
    """无备份目录时只读扫描远端文件系统，返回可恢复对象清单 + 恢复单元。"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        task = _task(data)
        roots = data.get("roots")
        # 显式传空列表 = 参数错误（旧实现会静默回落到默认目录，用户以为没生效）
        if roots is not None and not roots:
            raise ValueError("roots 不能为空；不传该字段才会使用默认目录清单")
        return jsonify(scan_fs.scan_host(
            task, roots=roots,
            max_files=int(data.get("max_files") or 5000),
            include_instance_dirs=bool(data.get("include_instance_dirs", True))))
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/scan-fs/instances", methods=["POST"])
@login_required
@permission_required("backup.task.manage")
def scan_fs_instances():
    """发现本机数据库实例清单（全库型：进程 / oratab / 候选目录）。"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        task = _task(data)
        return jsonify(scan_fs.scan_instances(task))
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/scan-fs/pull", methods=["POST"])
@login_required
@permission_required("backup.task.manage")
def scan_fs_pull():
    """按扫描清单把选定对象经 SFTP 拉回平台暂存目录。"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        task = _task(data)
        return jsonify(scan_fs.pull_objects(
            task, paths=data.get("paths") or [],
            dest_dir=str(data.get("dest_dir") or ""),
            max_bytes=int(data.get("max_bytes") or 2 * 1024 ** 3),
            resume=bool(data.get("resume", True)),
            stable_root=bool(data.get("stable_root", True)),
            operator=current_operator()))
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/scan-fs/pull-tree", methods=["POST"])
@login_required
@permission_required("backup.task.manage")
def scan_fs_pull_tree():
    """按目录整体打包拉回（远端 tar 流式），用于 PG / 金仓等海量小文件库型。"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        task = _task(data)
        return jsonify(scan_fs.pull_tree(
            task, dirs=data.get("dirs") or [],
            dest_dir=str(data.get("dest_dir") or ""),
            max_bytes=int(data.get("max_bytes") or 20 * 1024 ** 3),
            operator=current_operator()))
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/tasks/<int:task_id>/oracle-inventory", methods=["GET"])
@login_required
def oracle_inventory(task_id):
    """发现 Oracle 实例 / ORACLE_HOME / PDB 清单（11g 如实标注不支持 PDB）。"""
    task = models.get_task(task_id, include_secret=True)
    if not task:
        return jsonify({"ok": False, "error": "任务不存在"}), 404
    try:
        return jsonify(oracle_discover.discover(task))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
