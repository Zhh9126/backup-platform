# -*- coding: utf-8 -*-
"""备份存储落点安全性评估与「一键迁移」。

## 为什么需要（2026-11-27 现场）

平台跑在 Docker 里、备份目录 ``/data/backups`` 却**没有挂卷**：产物写在容器
可写层，`docker rm` / 重建 / 升级即全部丢失。旧实现只在写日志文件时打一行
warning，用户要翻日志才看得到（现场就是从「备份路径」那行红字才发现）。

本模块把这件事做成**可评估、可告警、可一键修复**：

- :func:`assess`          → 风险等级（critical/warning/ok）+ 现有产物量 + 修复步骤
- :func:`candidates`      → 容器内已挂载且可写的目录（迁移候选）
- :func:`migrate`         → 把备份目录切到候选目录并搬移既有产物
- :func:`startup_check`   → 启动时写进 system_logs（日志中心可见）

判定口径（不做过度推断）：
- 不在容器里 → ``mounted`` 视为 True，只参考 ``config.backup_root_persistence()``；
- 在容器里但路径不在任何 mountinfo 挂载点下 → 未持久化；
- **已有备份产物时升级为 critical**（丢的是真实数据），空目录只是 warning。
"""
import os
import shutil

from core import db, platform_env

# 不允许被设置为备份根目录（与 api/storage.py 的 _SYSTEM_PREFIXES 保持同源）
_SYSTEM_PREFIXES = ("/proc", "/sys", "/dev", "/etc", "/root", "/usr", "/bin",
                    "/sbin", "/boot", "/lib", "/lib64", "/run",
                    "/var/lib/docker", "/var/run")
_STAT_MAX_FILES = 20000          # 统计上限：避免在大库上遍历几十万文件拖慢接口


def human_size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f TB" % n


def _is_under(path: str, prefix: str) -> bool:
    path = os.path.normpath(path or "")
    prefix = os.path.normpath(prefix or "")
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _iter_stats(root: str, max_depth: int = 3):
    """粗略统计产物数量与体积（只下钻 max_depth 层，防大库拖慢）。"""
    count, total, truncated = 0, 0, False
    if not root or not os.path.isdir(root):
        return count, total, truncated
    base = os.path.normpath(root)
    for dirpath, dirnames, filenames in os.walk(base):
        depth = dirpath[len(base):].count(os.sep)
        if depth >= max_depth:
            dirnames[:] = []
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
            count += 1
            if count >= _STAT_MAX_FILES:
                return count, total, True
    return count, total, truncated


def candidates(limit: int = 8) -> list:
    """容器内可作为备份落点的目录（已挂载、可写、非系统目录）。"""
    out = []
    try:
        mounts = platform_env._parse_mountinfo()
    except Exception:                                # noqa: BLE001
        return out
    seen = set()
    for mount_point, source in mounts:
        mp = os.path.normpath(mount_point or "")
        if not mp or mp in seen:
            continue
        if any(_is_under(mp, p) for p in _SYSTEM_PREFIXES):
            continue
        if not os.path.isdir(mp) or not os.access(mp, os.W_OK):
            continue
        try:
            usage = shutil.disk_usage(mp)
        except OSError:
            continue
        seen.add(mp)
        out.append({"path": mp, "source": source or "",
                    "free": usage.free, "free_human": human_size(usage.free),
                    "total_human": human_size(usage.total)})
    out.sort(key=lambda x: x["free"], reverse=True)
    return out[:max(1, int(limit))]


def docker_run_hint(path: str) -> str:
    """给出可直接复制的 docker run 挂载参数。"""
    p = os.path.normpath(str(path or "/data/backups"))
    host = "/opt/aidbm" + (p if p.startswith("/data") else "/data")
    return "-v %s:%s" % (host, p)


def assess(root: str = None) -> dict:
    """评估当前备份落点的持久化安全性。"""
    import config
    path = os.path.abspath(str(root or config.get_backup_root()))
    in_docker = False
    try:
        in_docker = platform_env.in_docker()
    except Exception:                                # noqa: BLE001
        pass
    host_path = None
    if in_docker:
        try:
            host_path = platform_env.host_path_for(path)
        except Exception:                            # noqa: BLE001
            host_path = None
    mounted = (not in_docker) or bool(host_path)
    try:
        persistence = config.backup_root_persistence()
    except Exception:                                # noqa: BLE001
        persistence = {"persistent": None, "level": "info", "message": ""}
    count, total, truncated = _iter_stats(path)
    # 程序安装目录内（非 data/）也属易失落点：重部署/升级会连同备份一起清掉。
    # 这里用 abspath 前缀自己判一次，不依赖 persistence（其 realpath 比对在
    # 某些容器/绑定挂载环境会失效，实测把「程序目录内」误判成 info）。
    base_dir = str(getattr(config, "BASE_DIR", "") or "")
    under_program = bool(base_dir) and os.path.abspath(path).startswith(
        os.path.abspath(base_dir).rstrip("/") + "/")
    under_program_data = under_program and os.path.abspath(path).startswith(
        os.path.join(os.path.abspath(base_dir), "data") + "/")

    severity = "ok"
    if in_docker and not mounted:
        severity = "critical" if count else "warning"
    elif under_program and not under_program_data and count:
        severity = "warning"
    elif persistence.get("level") == "warn" and count:
        severity = "warning"

    if severity == "critical":
        message = ("备份目录 %s 位于容器可写层且**已有 %d 个产物（%s）**："
                   "容器删除/重建后这些备份会全部丢失"
                   % (path, count, human_size(total)))
    elif severity == "warning" and under_program and not under_program_data:
        message = ("备份目录 %s 位于程序安装目录内（已有 %d 个产物 / %s）："
                   "重新部署或升级会连同备份一起清掉"
                   % (path, count, human_size(total)))
    elif severity == "warning" and in_docker and not mounted:
        message = ("备份目录 %s 未挂载持久化卷：容器重建后新产生的备份会丢失"
                   % path)
    elif severity == "warning":
        message = persistence.get("message") or ("备份目录 %s 的持久化状态需要确认"
                                                % path)
    else:
        message = ("备份目录 %s 已持久化（%s）"
                   % (path, host_path or persistence.get("message") or "独立目录"))

    fix_steps = []
    if in_docker and not mounted:
        fix_steps = [
            "方式一（推荐）：重建容器时挂卷 —— docker run %s ...（宿主机目录换成实际路径）"
            % docker_run_hint(path),
            "方式二（不停机）：把备份目录迁到已挂载目录 —— 见本页「迁移到已挂载目录」，"
            "或调用 POST /api/system/storage-safety/migrate",
        ]
    elif under_program and not under_program_data:
        fix_steps = ["在「系统设置 → 备份存储安全」把位置改到独立数据目录"
                     "（如 /data/backups），并勾选「一并搬移现有产物」执行迁移"]

    return {
        "severity": severity,
        "in_docker": in_docker,
        "path": path,
        "host_path": host_path,
        "mounted": mounted,
        "persistence": persistence,
        "artifacts": {"count": count, "bytes": total,
                      "human": human_size(total), "truncated": truncated},
        "candidates": candidates() if (in_docker and not mounted) else [],
        "message": message,
        "fix_steps": fix_steps,
        "docker_flag": docker_run_hint(path) if (in_docker and not mounted) else "",
    }


def migrate(target_root: str, move: bool = True) -> dict:
    """把备份根目录切到 ``target_root``，可选搬移既有产物。

    校验项：非系统目录、可写、与当前目录不同。失败一律抛 ValueError（API 转 400）。
    """
    import config
    target = os.path.abspath(os.path.expanduser(str(target_root or "").strip()))
    old = os.path.abspath(str(config.get_backup_root()))
    if not str(target_root or "").strip():
        raise ValueError("缺少目标目录")
    if target.rstrip("/") in ("", "/") or any(_is_under(target, p)
                                             for p in _SYSTEM_PREFIXES):
        raise ValueError("不允许把备份目录设置为系统目录：%s" % target)
    if os.path.realpath(target) == os.path.realpath(old):
        raise ValueError("目标目录与当前备份目录相同")
    if os.path.isfile(target):
        raise ValueError("该路径已是一个文件，请填写目录：%s" % target)
    try:
        os.makedirs(target, exist_ok=True)
        probe = os.path.join(target, ".aidbm_write_test")
        with open(probe, "wb") as f:
            f.write(b"ok")
        os.remove(probe)
    except Exception as e:                           # noqa: BLE001
        raise ValueError("目录不可写：%s" % e)

    moved, failed = [], []
    if move and os.path.isdir(old) and os.path.realpath(old) != os.path.realpath(target):
        for name in sorted(os.listdir(old)):
            src = os.path.join(old, name)
            dst = os.path.join(target, name)
            if os.path.exists(dst):
                failed.append("%s（目标已存在，已跳过）" % name)
                continue
            try:
                shutil.move(src, dst)
                moved.append(name)
            except Exception as e:                   # noqa: BLE001
                failed.append("%s（%s）" % (name, e))

    try:
        db.set_system_config("backup_root", target)
    except Exception:                                # noqa: BLE001
        pass
    config.set_backup_root(target, origin="ui")
    try:
        db.add_log("INFO", "storage_safety",
                   "备份存储位置迁移：%s → %s（搬移 %d 项，跳过 %d 项）"
                   % (old, target, len(moved), len(failed)),
                   detail="; ".join(failed[:20]))
    except Exception:                                # noqa: BLE001
        pass
    return {"ok": True, "path": target, "old_path": old,
            "moved": moved, "failed": failed,
            "info": assess(target)}


def startup_check() -> dict:
    """启动自检：把存储风险写进系统日志（日志中心可见）。"""
    try:
        info = assess()
    except Exception:                                # noqa: BLE001
        return {}
    sev = info.get("severity")
    try:
        if sev == "critical":
            db.add_log("ERROR", "storage_safety", info["message"],
                       detail="\n".join(info.get("fix_steps") or []))
        elif sev == "warning":
            db.add_log("WARNING", "storage_safety", info["message"],
                       detail="\n".join(info.get("fix_steps") or []))
    except Exception:                                # noqa: BLE001
        pass
    return info
