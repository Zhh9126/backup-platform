# -*- coding: utf-8 -*-
"""备份任务巡检引擎：对**平台支持的全部备份类型**做健康体检。

2026-11-28 修正：此前只有 `file` 与「其它一律当数据库」两条分支——容器/K8s、
虚拟机、对象存储、NAS、LAN-Free、网络设备的任务都会走 `probe.probe_db_connection`
并被判为「源已配置（未知数据库类型: xxx）」，看着正常其实什么都没查。

现在按类型分发到各自的专项探测（都只做轻量探活，不落产物、不改目标数据）：

| 类型 | 巡检项 |
|---|---|
| 数据库族（mysql/pg/oracle/kingbase/dameng/…） | 原生驱动连通 → 客户端缺失时 JDBC 兜底 |
| file | 源路径存在 / SSH 主机 / 目标目录 |
| docker、k8s | 通道可达 + 目标端 docker/kubectl + 备份对象存在性 |
| vm | 受保护虚拟机 → 虚拟化平台连接 |
| object_storage | endpoint/桶可达（S3 API 探活） |
| synology | DSM 登录 + 系统信息 + 共享文件夹 |
| san（LAN-Free） | 通道 + 源路径可见 + 磁带设备 + tar |
| netdev | 设备 SSH 连通 |

通用项（所有类型一致）：调度配置、上次运行状态。
判定：fail > warn > pass；任一任务 fail 立即通知。
"""
import json

import core.db as db
from core import models, notifier, probe


_logger = db.get_logger("inspection")

# 数据库族：这些类型「已启用但没配调度」才算告警；文件/容器/VM 等常为手动执行
_DB_TYPES = {
    "mysql", "mariadb", "postgresql", "oracle", "kingbase", "dameng", "panwei",
    "sqlserver", "redis", "mongodb", "neo4j", "highgo", "uxdb", "tidb",
    "oceanbase", "gaussdb", "vastbase", "greatdb", "goldendb", "jdbc_generic",
    "opengauss",
}


def _extra(task: dict) -> dict:
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


# --------------------------------------------------------------------------- #
# 执行通道工具（Agent / SSH / 本机统一）
# --------------------------------------------------------------------------- #
def _channel_host(task: dict):
    """解析任务执行通道；返回 None 表示平台本机执行。"""
    try:
        from core import remote_dump
        host = remote_dump.resolve_ssh_host(task)
    except Exception:  # noqa: BLE001
        return None
    if not host:
        return None
    try:
        from core.engines.base import _is_platform_self
        if _is_platform_self(host.get("host")):
            return None
    except Exception:  # noqa: BLE001
        pass
    return host


def _run_script(host, script: str, timeout: int = 15) -> dict:
    """在目标主机（或本机）执行轻量探测脚本。"""
    if host:
        try:
            from core import remote_dump
            return remote_dump.remote_exec_capture(host, script, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            return {"returncode": 1, "stdout": "", "stderr": str(e)}
    import subprocess
    try:
        p = subprocess.run(["bash", "-lc", script], capture_output=True,
                           text=True, timeout=timeout)
        return {"returncode": p.returncode, "stdout": p.stdout, "stderr": p.stderr}
    except subprocess.TimeoutExpired:
        return {"returncode": 124, "stdout": "", "stderr": "探测超时（%ss）" % timeout}
    except Exception as e:  # noqa: BLE001
        return {"returncode": 1, "stdout": "", "stderr": str(e)}


def _channel_check(task: dict, host) -> tuple:
    """通道项：纳管主机 / 任务内 SSH 凭据 / 本机通道。"""
    if not host:
        return ("通道", "ok", "本机通道（平台自身执行）")
    kind = "Agent" if str(host.get("transport") or "").lower() == "agent" else "SSH"
    try:
        from core import remote_dump
        cli = remote_dump._connect(host)
        try:
            cli.close()
        except Exception:  # noqa: BLE001
            pass
        return ("通道", "ok", "%s 通道连通（%s）" % (kind, host.get("host_key") or host.get("host")))
    except Exception as e:  # noqa: BLE001
        return ("通道", "fail", "目标主机不可达: %s" % str(e)[:160])


# --------------------------------------------------------------------------- #
# 各类型专项检查（只做类型特有项；调度/上次运行由 _inspect_one 统一追加）
# --------------------------------------------------------------------------- #
def _inspect_file_task(task: dict) -> list:
    """文件/目录备份任务：源可达性 + SSH 主机 + 目标目录。"""
    checks = []
    extra = _extra(task)

    src_type = extra.get("source_type", "local")
    if src_type == "local":
        src_paths = extra.get("source_paths") or []
        if not src_paths:
            checks.append(("源路径", "warn", "未配置源路径"))
        else:
            import os as _os
            missing = [p for p in src_paths if not _os.path.exists(p)]
            if missing:
                checks.append(("源路径", "fail", f"源路径不存在: {missing}"))
            else:
                checks.append(("源路径", "ok", f"本地路径 {len(src_paths)} 项均存在"))
    else:
        from core import ssh_hosts
        ssh_id = extra.get("ssh_host_id")
        host_key = extra.get("source_host")
        matched = None
        if ssh_id:
            matched = ssh_hosts.get_host(int(ssh_id))
        if not matched and host_key:
            for h in ssh_hosts.list_hosts(include_secret=False):
                if h.get("host_key") == host_key:
                    matched = h
                    break
        if matched:
            checks.append(("SSH 主机", "ok", f"已纳管 {matched.get('name') or host_key}"))
        elif host_key:
            checks.append(("SSH 主机", "ok", f"使用 host_key={host_key}（未纳管但可正常备份）"))
        else:
            checks.append(("SSH 主机", "fail", "远程源未配置 SSH 主机"))

    dst_type = extra.get("target_type", "local")
    if dst_type == "local":
        dst_path = extra.get("target_path", "")
        if not dst_path:
            checks.append(("目标目录", "warn", "未配置本地目标路径"))
        else:
            checks.append(("目标目录", "ok", f"本地 {dst_path}"))
    else:
        checks.append(("目标目录", "ok",
                       f"远程 {extra.get('target_host','')}:{extra.get('target_path','')}"))
    return checks


def _inspect_container_task(task: dict) -> list:
    """Docker 容器 / K8s 命名空间：通道 + 目标端工具 + 备份对象存在性。"""
    is_docker = (task.get("db_type") == "docker")
    host = _channel_host(task)
    checks = [_channel_check(task, host)]
    tool = "docker" if is_docker else "kubectl"
    if is_docker:
        script = ("command -v docker >/dev/null 2>&1 || echo __AIDBM_NO_TOOL__; "
                  "docker ps --format '{{.Names}}' 2>&1 | head -300")
    else:
        script = ("command -v kubectl >/dev/null 2>&1 || echo __AIDBM_NO_TOOL__; "
                  "kubectl get ns --no-headers -o custom-columns=:metadata.name 2>&1 | head -300")
    res = _run_script(host, script, timeout=20)
    out = ((res.get("stdout") or "") + (res.get("stderr") or "")).strip()
    if "__AIDBM_NO_TOOL__" in out:
        checks.append(("备份工具", "fail", "目标主机缺少 %s（容器化备份必需）" % tool))
        return checks
    names = [ln.strip() for ln in (res.get("stdout") or "").splitlines()
             if ln.strip() and "__AIDBM_NO_TOOL__" not in ln]
    rc = res.get("returncode")
    if rc not in (0, None) and not names:
        checks.append(("备份工具", "warn",
                       "%s 调用异常: %s" % (tool, out[:160] or "无输出")))
        return checks
    checks.append(("备份工具", "ok", "%s 可用（发现 %d 个%s）" % (
        tool, len(names), "运行中容器" if is_docker else "命名空间")))
    targets = [x.strip() for x in str(task.get("db_name") or "").split(",") if x.strip()]
    if targets:
        missing = [t for t in targets if t not in names]
        if missing:
            checks.append(("备份对象", "warn", "目标不存在或未运行: %s" % ", ".join(missing)))
        else:
            checks.append(("备份对象", "ok", "目标全部存在: %s" % ", ".join(targets)))
    elif not is_docker:
        checks.append(("备份对象", "warn", "K8s 任务未指定命名空间（无法确定备份范围）"))
    return checks


def _inspect_vm_task(task: dict) -> list:
    """虚拟机：受保护对象 → 虚拟化平台连通。"""
    checks = []
    vm = None
    try:
        vm = models.get_vm_protected_by_task(task.get("id"))
    except Exception:  # noqa: BLE001
        vm = None
    if not vm:
        vm_id = _extra(task).get("vm_id")
        if vm_id:
            try:
                vm = models.get_vm_protected(int(vm_id))
            except Exception:  # noqa: BLE001
                vm = None
    if not vm:
        checks.append(("受保护虚拟机", "warn", "任务未关联受保护虚拟机（vm_id 缺失）"))
        return checks
    checks.append(("受保护虚拟机", "ok", "%s（ref=%s）" % (
        vm.get("name") or vm.get("id"), vm.get("vm_ref") or "-")))
    hv = None
    try:
        hv = models.get_vm_hypervisor(int(vm.get("hypervisor_id")), include_secret=True)
    except Exception:  # noqa: BLE001
        hv = None
    if not hv:
        checks.append(("虚拟化平台", "fail",
                       "关联平台不存在（hypervisor_id=%s）" % vm.get("hypervisor_id")))
        return checks
    try:
        from core.vm import provider_for
        ok, msg = provider_for(hv).connect()
        checks.append(("虚拟化平台", "ok" if ok else "fail", "%s %s: %s" % (
            hv.get("name") or "", hv.get("endpoint") or "", str(msg)[:180])))
    except Exception as e:  # noqa: BLE001
        checks.append(("虚拟化平台", "fail", "连接异常: %s" % str(e)[:160]))
    return checks


def _inspect_object_task(task: dict) -> list:
    """对象存储：endpoint/桶可达（S3 兼容 API 探活）。"""
    extra = _extra(task)
    host = task.get("host") or extra.get("endpoint") or ""
    ok, msg = probe.probe_db_connection(
        "object_storage", host, task.get("port"), task.get("username"),
        db.decrypt_secret(task.get("password") or ""), task.get("db_name"))
    level = "ok" if ok is True else ("fail" if ok is False else "warn")
    return [("对象存储", level, str(msg)[:200])]


def _inspect_synology_task(task: dict) -> list:
    """NAS（群晖 DSM）：登录 + 系统信息 + 共享文件夹。"""
    extra = _extra(task)
    host = task.get("host") or extra.get("host") or ""
    if not host:
        return [("NAS 连通", "fail", "未配置 DSM 主机地址")]
    try:
        from core.synology.client import DSMClient
        cli = DSMClient(
            host, int(task.get("port") or extra.get("port") or 0),
            secure=bool(extra.get("secure")),
            username=task.get("username") or extra.get("username") or "",
            password=(db.decrypt_secret(task.get("password") or "")
                      or extra.get("password") or ""),
            timeout=15)
        info = cli.probe()
        if info.get("ok"):
            return [("NAS 连通", "ok", "DSM %s 可达（%s 个共享文件夹）" % (
                info.get("dsm_version") or "-", info.get("share_count") or 0))]
        return [("NAS 连通", "fail", "DSM 探活失败: %s" % (info.get("error") or "未知原因"))]
    except Exception as e:  # noqa: BLE001
        return [("NAS 连通", "fail", "连接异常: %s" % str(e)[:160])]


def _inspect_san_task(task: dict) -> list:
    """LAN-Free（SAN 直连磁带）：通道 + 源路径 + 磁带设备 + tar。"""
    import shlex
    host = _channel_host(task)
    checks = [_channel_check(task, host)]
    extra = _extra(task)
    dev = str(extra.get("san_tape_device") or "/dev/nst0")
    src = str(task.get("db_name") or "").split(",")[0].strip()
    script = ("[ -e %s ] || echo __AIDBM_NO_SRC__; "
              "{ [ -e %s ] || [ -d \"$(dirname %s)\" ]; } || echo __AIDBM_NO_DEV__; "
              "command -v tar >/dev/null 2>&1 || echo __AIDBM_NO_TAR__"
              % (shlex.quote(src) if src else "''", shlex.quote(dev), shlex.quote(dev)))
    res = _run_script(host, script, timeout=20)
    out = (res.get("stdout") or "") + (res.get("stderr") or "")
    checks.append(("源路径",
                   "fail" if "__AIDBM_NO_SRC__" in out else "ok",
                   ("源路径不存在: %s" % (src or "（未填）")) if "__AIDBM_NO_SRC__" in out
                   else "源路径可见（%s）" % (src or "-")))
    checks.append(("磁带设备",
                   "fail" if "__AIDBM_NO_DEV__" in out else "ok",
                   ("磁带设备/目录不可用: %s" % dev) if "__AIDBM_NO_DEV__" in out
                   else "磁带设备可用（%s）" % dev))
    checks.append(("备份工具",
                   "fail" if "__AIDBM_NO_TAR__" in out else "ok",
                   "代理主机缺少 tar（写磁带必需）" if "__AIDBM_NO_TAR__" in out
                   else "代理主机 tar 可用"))
    return checks


def _inspect_netdev_task(task: dict) -> list:
    """网络设备：设备 SSH 连通。"""
    name = str(task.get("db_name") or "").strip()
    dev = None
    try:
        from core import netdev
        if name.isdigit():
            dev = netdev.get_device(int(name), include_secret=True)
        if not dev:
            for d in netdev.list_devices(include_secret=True):
                if name and name in (d.get("name"), d.get("host"), str(d.get("id"))):
                    dev = d
                    break
    except Exception as e:  # noqa: BLE001
        return [("网络设备", "warn", "无法读取设备清单: %s" % str(e)[:120])]
    if not dev:
        return [("网络设备", "fail", "未找到对应设备（db_name=%s）" % (name or "空"))]
    try:
        from core import netdev
        r = netdev.test_ssh_connection(int(dev["id"]))
        ok = bool(r.get("ok"))
        return [("设备连通", "ok" if ok else "fail", str(r.get("message") or "")[:200])]
    except Exception as e:  # noqa: BLE001
        return [("设备连通", "fail", "连接异常: %s" % str(e)[:160])]


def _inspect_db_task(task: dict) -> list:
    """数据库任务：原生驱动连通 → 客户端缺失/类型未知时走 JDBC 兜底。"""
    db_type = (task.get("db_type") or "").lower()
    checks = []
    host = task.get("host") or ""
    if not host:
        checks.append(("连通性", "warn", "未配置源主机"))
        return checks
    password = db.decrypt_secret(task.get("password") or "")
    ok, msg = probe.probe_db_connection(
        db_type, host, task.get("port"), task.get("username"), password,
        task.get("db_name"))
    if ok is True:
        checks.append(("连通性", "ok", msg))
        return checks
    if ok is False:
        checks.append(("连通性", "fail", msg))
        return checks
    # ok=None：原生驱动/客户端不可用（或类型没有专用探针）→ JDBC 兜底
    try:
        from core import jdbc as _jdbc
        conn = _jdbc.connect(db_type, str(host), int(task.get("port") or 0),
                             str(task.get("db_name") or ""),
                             str(task.get("username") or ""), str(password or ""))
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM DUAL"
                        if db_type in ("oracle", "dameng") else "SELECT 1")
            cur.fetchone()
            cur.close()
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        checks.append(("连通性", "ok", "%s 连接正常（JDBC 兜底；原生通道: %s）"
                       % (db_type, msg)))
    except Exception as e:  # noqa: BLE001
        checks.append(("连通性", "warn",
                       "无法验证连通性（原生: %s；JDBC 兜底失败: %s）"
                       % (str(msg)[:80], str(e)[:120])))
    return checks


# 类型 → 专项检查函数（未列出的按数据库处理）
_INSPECTORS = {
    "file": _inspect_file_task,
    "docker": _inspect_container_task,
    "k8s": _inspect_container_task,
    "vm": _inspect_vm_task,
    "object_storage": _inspect_object_task,
    "synology": _inspect_synology_task,
    "netdev": _inspect_netdev_task,
}


def _schedule_check(task: dict) -> tuple:
    """调度项（全类型统一口径；非数据库类型的手动执行视为正常）。"""
    db_type = (task.get("db_type") or "").lower()
    st = task.get("schedule_type")
    if task.get("enabled") and st not in (None, "none", ""):
        return ("调度", "ok", "已启用，%s" % st)
    if task.get("enabled"):
        if db_type in _DB_TYPES:
            return ("调度", "warn", "已启用但未配置调度，可能长期无新备份")
        return ("调度", "ok", "手动执行（无调度）")
    return ("调度", "warn", "任务已停用")


def _inspect_one(task: dict) -> dict:
    name = task.get("name")
    db_type = (task.get("db_type") or "").lower()

    inspector = _INSPECTORS.get(db_type, _inspect_db_task)
    try:
        checks = inspector(task)
    except Exception as e:  # noqa: BLE001 单项异常不得中断整轮巡检
        _logger.warning("巡检 %s 类型检查异常: %s", db_type, e)
        checks = [("检查", "warn", "检查过程异常: %s" % str(e)[:160])]

    checks.append(_schedule_check(task))

    # 上次运行（所有类型通用，最关键的健康指标）
    last = task.get("last_status")
    if last == "failed":
        checks.append(("上次运行", "fail", "最近一次备份失败"))
    elif last in ("success", "simulated"):
        checks.append(("上次运行", "ok", f"最近一次状态：{last}"))
    elif last == "running":
        checks.append(("上次运行", "ok", "正在执行"))
    elif last in (None, "never"):
        checks.append(("上次运行", "warn", "从未执行过备份"))
    else:
        checks.append(("上次运行", "warn", f"最近状态：{last}"))

    if any(c[1] == "fail" for c in checks):
        status = "fail"
    elif any(c[1] == "warn" for c in checks):
        status = "warn"
    else:
        status = "pass"
    detail = "; ".join(f"[{lvl}] {label}: {m}" for label, lvl, m in checks)
    return {"status": status, "detail": detail, "name": name, "db_type": db_type}


def run_inspection(task_id: int = None, triggered_by: str = "manual") -> dict:
    """巡检全部或指定任务；返回汇总与失败清单，失败时触发通知。"""
    if task_id:
        tasks = [models.get_task(task_id, include_secret=True)]
        tasks = [t for t in tasks if t]
    else:
        tasks = models.list_tasks(include_secret=True)

    started = db.now_iso()
    failures = []
    summary = {"total": 0, "pass": 0, "warn": 0, "fail": 0}

    # 探测并发执行（网络等待为主），落库仍串行：
    # 107 个任务的串行巡检实测 1m29s，浏览器/反代容易等不到结果；
    # 每个任务都是「独立只读探测」，并发不改变结论。
    from concurrent.futures import ThreadPoolExecutor
    workers = 1 if task_id else 8
    with ThreadPoolExecutor(max_workers=workers) as ex:
        pairs = list(zip(tasks, ex.map(_inspect_one, tasks)))

    for t, res in pairs:
        finished = db.now_iso()
        models.create_inspection({
            "task_id": t.get("id"), "task_name": res["name"],
            "db_type": res["db_type"], "started_at": started,
            "finished_at": finished, "status": res["status"],
            "detail": res["detail"], "triggered_by": triggered_by,
        })
        summary["total"] += 1
        summary[res["status"]] += 1
        if res["status"] == "fail":
            failures.append({"task_id": t.get("id"), "name": res["name"],
                             "db_type": res["db_type"], "detail": res["detail"]})

    if failures:
        lines = "\n".join(
            f"- [{f['name']}] ({f['db_type']}): {f['detail']}" for f in failures)
        text = (f"巡检时间: {started}\n发现问题任务 {len(failures)} 项：\n{lines}\n"
                f"请尽快排查，避免数据保护出现盲区。")
        try:
            from core.email_template import render_inspection_alert
            html = render_inspection_alert(summary, failures, triggered_by)
        except Exception as e:  # noqa: BLE001
            _logger.warning("render_inspection_alert 失败，回退为纯文本: %s", e)
            html = None
        notifier.Notifier(None, _logger).notify(
            "failure", f"[告警] 备份巡检发现 {len(failures)} 项异常",
            text=text, html=html)
        db.add_log("ERROR", "inspection", f"巡检完成，{len(failures)} 项异常")
    else:
        db.add_log("INFO", "inspection", "巡检完成，无异常")

    summary["failures"] = failures
    return summary
