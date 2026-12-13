# -*- coding: utf-8 -*-
"""VDB 克隆预检（对标 zBackup `clonePreflight` / `oracleRenamePreflight`）。

只读检查，不创建任何资源、不改动源库；失败抛给调用方由
`api/clone.py` 的 `ValueError → 400` 统一透出，避免拉起半成品 VDB
后再失败（此前失败原因只能写在 note 里）。
"""
from __future__ import annotations

import os
import shutil
import socket

import config


def _check(checks, item, ok, message, hard=True):
    checks.append({"item": item, "level": "pass" if ok else
                   ("fail" if hard else "warn"), "message": message})
    return ok


#: 各库型克隆所需的目标端客户端工具（**平台本机**克隆时必须在平台侧就绪）
#: 远端克隆走 SSH 通道，由平台在目标机上自动解析，目标机零安装。
_LOCAL_TOOL_NEEDS = {
    "oracle": ("impdp", "imp"),
    "mysql": ("mysql",),
    "mariadb": ("mysql",),
    "postgresql": ("psql", "pg_restore"),
    "kingbase": ("ksql", "psql"),
    "dameng": ("dimp",),
    "opengauss": ("gsql", "gs_restore"),
}

#: 各库型克隆的导入执行侧（2026-11-26）：
#:   channel = 在执行通道（源任务解析的 Agent 代理/SSH，即数据库服务器）执行，
#:             用服务器自带工具——通道在即就绪，平台侧零要求；
#:   local   = 平台进程内 subprocess（客户端直连目标实例），平台侧必须有客户端。
_CLONE_EXEC_SIDE = {
    "oracle": "channel",        # oracle_schema_clone：通道上 expdp/impdp
    "dameng": "channel",        # 引擎恢复通道（远端优先，本机兜底）
    "kingbase": "channel",
    "opengauss": "channel",
    "mysql": "local",           # mysql_clone_to_test：平台 mysql 客户端直连
    "mariadb": "local",
    "postgresql": "local",      # pg_clone_to_test：平台 psql/pg_restore 直连
}


def _exec_channel(rec: dict):
    """解析克隆的真实执行通道（源任务 → resolve_ssh_host：Agent 优先/SSH）。

    返回通道描述 dict（transport/hostname/...）；无通道（本机任务或未纳管）
    返回 None——克隆将在平台本机执行。
    """
    try:
        from core import models
        from core import remote_dump
        tid = rec.get("task_id")
        if not tid:
            return None
        task = models.get_task(tid, include_secret=True)
        if not task:
            return None
        return remote_dump.resolve_ssh_host(task)
    except Exception:
        return None

#: 与引擎 _resolve_local_tool 同源的常见安装目录（预检独立进程运行，不引引擎）
_COMMON_TOOL_DIRS = (
    "/pgdb/pgsql/bin", "/usr/pgsql-*/bin", "/usr/local/pgsql/bin",
    "/usr/local/mysql*/bin", "/opt/mysql*/bin", "/opt/pgsql*/bin",
    "/usr/local/mariadb*/bin", "/opt/mariadb*/bin",
    "/dm8/bin", "/dm*/bin", "/opt/dmdbms/bin", "/opt/dm*/bin",
    "/home/dmdba/dmdbms/bin",
)


def local_tool_available(name: str) -> str:
    """本机工具解析：PATH → 常见安装目录。返回可执行路径，找不到返回空串。"""
    hit = shutil.which(name)
    if hit:
        return hit
    import glob as _glob
    for d in _COMMON_TOOL_DIRS:
        for p in sorted(_glob.glob(os.path.join(d, name))):
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return ""


def _is_local_target(target_host: str) -> bool:
    return str(target_host or "127.0.0.1") in ("127.0.0.1", "localhost", "::1", "")


_ORA_SYS_USERS = {"SYS", "SYSTEM", "SYSDBA", "SYSOPER", "DBSNMP", "SYSMAN",
                  "OUTLN", "DIP", "ORACLE_OCM", "XS$NULL", "ANONYMOUS"}


def oracle_source_schemas(rec: dict) -> list:
    """推断 Oracle 备份的源 schema 列表（REMAP_SCHEMA 必需）。

    现场（2026-12-04）：整库备份 + 克隆改名 → 引擎报「REMAP_SCHEMA 需要源 schema」，
    用户要等到拉起阶段（1 分多钟）才看到失败。这里一次性把能自动推断的都推断出来：
      1) 任务高级选项 schemas / schema / owner；
      2) 表模式备份的 tables 前缀（SCOTT.EMP → SCOTT）；
      3) 备份日志里的 expdp 参数（SCHEMAS=A,B）；
      4) 兜底：任务登录用户本身就是业务 schema（Oracle 里 schema≈用户），
         system/sys 等管理用户排除，避免误映射系统对象。
    """
    from core import models
    schemas = []
    task = {}
    try:
        if rec.get("task_id"):
            task = models.get_task(int(rec["task_id"]), include_secret=True) or {}
    except (TypeError, ValueError):
        task = {}
    extra = task.get("extra_options")
    if isinstance(extra, str) and extra.strip():
        try:
            import json as _json
            extra = _json.loads(extra)
        except Exception:                              # noqa: BLE001
            extra = {}
    if not isinstance(extra, dict):
        extra = {}

    def _split(v):
        if isinstance(v, (list, tuple)):
            items = v
        else:
            items = str(v or "").replace(";", ",").split(",")
        return [str(x).strip().strip('"').upper() for x in items if str(x).strip()]

    for key in ("schemas", "schema", "owner"):
        schemas += _split(extra.get(key) or task.get(key))
    if not schemas:
        tables = extra.get("tables") or task.get("tables") or ""
        if isinstance(tables, (list, tuple)):
            tables = tables[0] if tables else ""
        first = str(tables).split(",")[0].strip()
        if "." in first:
            schemas.append(first.split(".")[0].strip().upper())
    if not schemas:
        import re as _re
        log = str(rec.get("detail_log") or "") + " " + str(rec.get("message") or "")
        for m in _re.finditer(r"SCHEMAS\s*=\s*([A-Za-z0-9_$,'\"]+)", log, _re.I):
            schemas += _split(m.group(1))
    if not schemas:
        user = str(task.get("username") or "").strip().upper()
        if user and user.split("@")[0] not in _ORA_SYS_USERS:
            schemas.append(user)
    # 去重保序
    seen, out = set(), []
    for s in schemas:
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def preflight(rec: dict, target_host: str = "127.0.0.1",
              target_port=None, target_password: str = None,
              note: str = "", clone_mode: str = "logical") -> dict:
    """返回 {ok, errors, warnings, checks}；ok=False 时调用方应拒绝克隆。"""
    errors, warnings, checks = [], [], []
    rec = rec or {}

    from core.clone_backends import ENGINE_TYPES
    from core import clone_runtime
    supported = ENGINE_TYPES | clone_runtime.KINDS | {"mysql", "mariadb", "postgresql", "kingbase", "dameng", "oracle"}
    kind = rec.get("db_type") or ""
    allowed_modes = {"logical"}
    if kind == "postgresql":
        allowed_modes.add("template")
    if kind in ("mysql", "mariadb"):
        allowed_modes.add("snapshot")
    if kind == "oracle":
        allowed_modes.add("schema")
    if kind and kind not in supported:
        errors.append(f"{kind} 需要专用隔离实例和克隆生命周期适配器")
    if kind and clone_mode not in allowed_modes:
        errors.append(f"{kind} 不支持克隆模式 {clone_mode}")

    if kind in clone_runtime.KINDS:
        try:
            message = clone_runtime.preflight(rec, target_host)
            _check(checks, "isolated_runtime", True, message)
        except Exception as exc:
            errors.append(str(exc))
            _check(checks, "isolated_runtime", False, str(exc))

    # 1) 源记录状态：失败/隔离产物不允许作为克隆源
    status = str(rec.get("status") or "").lower()
    if status and status != "success":
        errors.append(f"源备份记录状态为 {status}，不是成功记录")
        _check(checks, "source_status", False, f"源记录状态 {status} 不可用")
    else:
        _check(checks, "source_status", True, "源记录状态正常")

    # 2) 源产物存在且非空（zBackup: CLONE_FILES_MISSING 前置拦截）。
    #    template/schema/snapshot 属于活库克隆，不依赖备份产物，不能误拦。
    if clone_mode != "logical":
        _check(checks, "source_artifact", True,
               f"克隆模式 {clone_mode} 为活库克隆，跳过产物检查", hard=False)
    else:
        path = str(rec.get("backup_path") or "")
        if not path or not os.path.isfile(path):
            errors.append(f"源备份产物不存在或已被清理: {path or '(空)'}")
            _check(checks, "source_artifact", False, "产物文件缺失")
        else:
            size = os.path.getsize(path)
            if size <= 0:
                errors.append(f"源备份产物为空文件: {path}")
                _check(checks, "source_artifact", False, "产物 0 字节")
            else:
                _check(checks, "source_artifact", True,
                       f"产物 {size} 字节: {os.path.basename(path)}")
                expected = rec.get("checksum") or ""
                if expected:
                    from core import db
                    digest = db.normalize_sha256(expected)
                    if not digest or db.sha256_file(path) != digest:
                        errors.append("源备份产物 SHA256 校验失败，禁止创建克隆")
                        _check(checks, "source_checksum", False, "源产物校验值不匹配")
                    else:
                        _check(checks, "source_checksum", True, "源产物 SHA256 校验通过")
                else:
                    warnings.append("源备份缺少 SHA256 基线，无法证明产物完整性")


    # 2.5) Oracle 改名克隆必须能确定源 schema（REMAP_SCHEMA 的入参）
    if kind == "oracle" and clone_mode in ("logical", "schema"):
        _schemas = oracle_source_schemas(rec)
        if _schemas:
            _check(checks, "oracle_source_schema", True,
                   "源 schema: " + ",".join(_schemas[:5]) +
                   ("…" if len(_schemas) > 5 else ""))
        else:
            msg = ("Oracle 整库备份改名克隆需要源 schema：请在源任务「高级选项」配置 "
                   "schemas（如 SCOTT,HR），或把任务登录用户改为业务 schema（平台会自动"
                   "按用户名推断）。系统用户（SYS/SYSTEM 等）不参与自动推断。")
            errors.append(msg)
            _check(checks, "oracle_source_schema", False, msg)

    # 3) 目标实例端口（显式给出才检查；未给时由 _launch_vdb 自行解析）
    if target_port:
        try:
            port = int(target_port)
            conn = socket.create_connection((target_host or "127.0.0.1", port),
                                            timeout=3)
            if hasattr(conn, "close"):
                conn.close()
            _check(checks, "target_port", True, f"{target_host}:{port} 可连通")
        except (OSError, ValueError) as e:
            errors.append(f"目标实例端口不可达: {target_host}:{target_port} ({e})")
            _check(checks, "target_port", False, "目标端口不可达")
    else:
        _check(checks, "target_port", True, "未指定端口，跳过连通性检查",
               hard=False)

    # 3.5) 数据量与空间需求（对标国际先进克隆服务的「克隆前容量视图」：
    #      提交前就要告诉用户这份克隆有多大、目标端要腾多少空间）
    estimate = estimate_clone_size(rec, clone_mode=clone_mode,
                                   target_host=target_host)
    if estimate.get("source_artifact_bytes"):
        _check(checks, "data_size", True,
               "源产物 %s，克隆件逻辑数据量约 %s，目标端预计占用 %s%s"
               % (estimate.get("source_artifact_human"),
                  estimate.get("estimated_data_human"),
                  estimate.get("estimated_disk_human"),
                  ("；目标端可用 %s" % estimate["target_free_human"])
                  if estimate.get("target_free_human") else
                  "（目标端空间无法探测）"))
        if estimate.get("target_free_bytes") and \
                estimate.get("estimated_disk_bytes") and \
                estimate["target_free_bytes"] < estimate["estimated_disk_bytes"]:
            warnings.append(
                "目标端可用空间 %s 小于克隆预计占用 %s，克隆可能失败"
                % (estimate["target_free_human"], estimate["estimated_disk_human"]))
            _check(checks, "target_space", False,
                   "可用 %s < 预计 %s" % (estimate["target_free_human"],
                                          estimate["estimated_disk_human"]),
                   hard=False)
    else:
        _check(checks, "data_size", True, "活库克隆模式，无备份产物可估算",
               hard=False)

    # 4) 导入工具就绪（克隆失败的头号原因：执行侧没有导入客户端）。
    #    判定对象是**真实执行侧**，不是用户填的「目标环境」名（2026-11-26 修复：
    #    此前拿 target_host 查平台侧工具，而 Oracle 克隆实际在源任务解析的
    #    通道上执行——检查对象错位导致误拦"平台侧缺少 impdp"）：
    #    - channel 型（oracle/dameng/kingbase/opengauss）：导入在执行通道
    #      （Agent 代理免 SSH / SSH，均在数据库服务器侧）执行，用服务器自带
    #      工具——通道在即就绪，平台侧零要求；
    #    - local 型（mysql/mariadb/postgresql）：导入在平台进程内 subprocess
    #      执行（客户端连目标实例），平台侧必须有对应客户端。
    tools = _LOCAL_TOOL_NEEDS.get(kind)
    if tools:
        side = _CLONE_EXEC_SIDE.get(kind, "local")
        channel = _exec_channel(rec) if side == "channel" else None
        if channel is not None:
            is_agent = str(channel.get("transport") or "").lower() == "agent"
            _check(checks, "target_tools", True,
                   "执行通道：%s → %s；导入工具在数据库服务器侧自动解析"
                   "（服务器自带 %s，平台零安装）"
                   % ("Agent 代理（免 SSH）" if is_agent else "SSH",
                      channel.get("hostname"), "、".join(tools)))
        elif side == "channel":
            found = [(t, local_tool_available(t)) for t in tools]
            missing = [t for t, p in found if not p]
            if missing:
                errors.append(
                    "克隆将在平台本机执行（源任务未解析出 Agent/SSH 通道），"
                    "但平台侧缺少 %s 导入客户端（%s）"
                    % (kind or "该库型", "、".join(missing)))
                _check(checks, "target_tools", False,
                       "平台侧缺少 %s。三种处置：① 为数据库服务器启用 "
                       "Agent（推荐：免 SSH，克隆用服务器自带工具）；② 在「纳管主机」"
                       "登记该服务器 SSH；③ 在平台侧安装对应客户端并在「高级选项 → "
                       "工具路径」指定 bin 目录" % "、".join(missing))
            else:
                _check(checks, "target_tools", True,
                       "平台侧客户端就绪: " + "、".join(
                           "%s@%s" % (t, os.path.dirname(p)) for t, p in found if p))
        else:
            found = [(t, local_tool_available(t)) for t in tools]
            missing = [t for t, p in found if not p]
            if missing:
                errors.append(
                    "该库型克隆在平台进程内执行导入，平台侧缺少 %s 客户端（%s）"
                    % (kind or "该库型", "、".join(missing)))
                _check(checks, "target_tools", False,
                       "平台侧缺少 %s。处置：在平台侧安装对应客户端并在「高级选项 → "
                       "工具路径」指定 bin 目录（该库型导入走平台客户端直连目标实例）"
                       % "、".join(missing))
            else:
                _check(checks, "target_tools", True,
                       "平台侧客户端就绪: " + "、".join(
                           "%s@%s" % (t, os.path.dirname(p)) for t, p in found if p))
    else:
        _check(checks, "target_tools", True, "该库型无特定客户端要求", hard=False)

    # 5) 平台暂存盘余量（克隆解包/导入需要落盘）
    try:
        root = str(getattr(config, "BACKUP_ROOT", "/tmp") or "/tmp")
        os.makedirs(root, exist_ok=True)
        free_gb = shutil.disk_usage(root).free / 1024 ** 3
        if free_gb < 1:
            warnings.append(f"平台备份目录剩余空间仅 {free_gb:.2f}GB，克隆可能失败")
            _check(checks, "disk_space", False,
                   f"剩余 {free_gb:.2f}GB", hard=False)
        else:
            _check(checks, "disk_space", True, f"剩余 {free_gb:.2f}GB")
    except Exception as e:
        warnings.append(f"磁盘余量检查失败: {e}")

    # 5) 目标凭据（留空不硬拦，_launch_vdb 可能沿用任务凭据）
    if not target_password:
        warnings.append("未提供目标库口令，将尝试沿用任务已存凭据")
        _check(checks, "target_credential", False,
               "未提供目标口令", hard=False)
    else:
        _check(checks, "target_credential", True, "已提供目标口令")

    # 6) 防勒索隔离态（若有该字段）
    if rec.get("quarantined") or str(rec.get("security_level") or "").lower() in \
            ("suspect", "quarantine", "critical"):
        errors.append("源恢复点已被安全隔离，禁止用于克隆")
        _check(checks, "security", False, "恢复点被隔离")

    return {"ok": not errors, "errors": errors,
            "warnings": warnings, "checks": checks,
            "estimate": estimate,
            "note": str(note or "")[:200]}


def estimate_clone_size(rec: dict, clone_mode: str = "logical",
                        target_host: str = "127.0.0.1") -> dict:
    """估算克隆件的数据量与目标端空间需求。

    口径说明（页面如实展示，不混算）：
    - source_artifact_bytes   源备份产物在磁盘上的占用（压缩后）
    - source_original_bytes   源产物**原始**大小（未压缩），最接近库真实体量
    - estimated_data_bytes    克隆件逻辑数据量估算（= 原始大小）
    - estimated_disk_bytes    克隆件在目标端的磁盘占用估算
                              （逻辑导入按 1.3 倍膨胀估；template/snapshot 活库克隆
                                走 COW，初始占用≈0，增长量取决于写增量）
    - target_free_bytes       目标端可用空间（本机可探测；远端无法探测时为 None）
    """
    out = {"source_artifact_bytes": 0, "source_artifact_human": "-",
           "source_original_bytes": 0, "source_original_human": "-",
           "estimated_data_bytes": 0, "estimated_data_human": "-",
           "estimated_disk_bytes": 0, "estimated_disk_human": "-",
           "target_free_bytes": None, "target_free_human": "",
           "mode": clone_mode or "logical"}
    rec = rec or {}
    try:
        from core import db as _db
        human = _db.human_size
    except Exception:
        human = lambda n: "%d B" % int(n or 0)
    path = str(rec.get("backup_path") or "")
    try:
        if path and os.path.isfile(path):
            out["source_artifact_bytes"] = os.path.getsize(path)
    except Exception:
        pass
    try:
        out["source_original_bytes"] = int(rec.get("original_size_bytes") or 0)
    except Exception:
        out["source_original_bytes"] = 0
    if not out["source_original_bytes"]:
        # 没有原始大小基线时用压缩产物 × 经验膨胀系数估算（压缩比未知，取 3 倍）
        out["source_original_bytes"] = int(out["source_artifact_bytes"] * 3)
    out["source_artifact_human"] = human(out["source_artifact_bytes"])
    out["source_original_human"] = human(out["source_original_bytes"])
    out["estimated_data_bytes"] = out["source_original_bytes"]
    out["estimated_data_human"] = human(out["estimated_data_bytes"])
    if clone_mode in ("template", "snapshot", "schema"):
        # 活库克隆：COW 共享底层数据块，初始占用≈0
        out["estimated_disk_bytes"] = 0
        out["estimated_disk_human"] = "≈0（COW 共享，仅按写增量增长）"
    else:
        out["estimated_disk_bytes"] = int(out["estimated_data_bytes"] * 1.3)
        out["estimated_disk_human"] = human(out["estimated_disk_bytes"])
    # 目标端可用空间：仅本机可探测
    if str(target_host or "") in ("127.0.0.1", "localhost", "::1", ""):
        try:
            root = str(getattr(config, "BACKUP_ROOT", "/tmp") or "/tmp")
            os.makedirs(root, exist_ok=True)
            out["target_free_bytes"] = shutil.disk_usage(root).free
            out["target_free_human"] = human(out["target_free_bytes"])
        except Exception:
            pass
    return out
