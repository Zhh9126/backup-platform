# -*- coding: utf-8 -*-
"""客户机暂存目录残留清理（remote stage janitor）。

为什么需要它
------------
产物已经从客户机 `/tmp` 收敛到**任务暂存目录**（`prepare_stage` / `script_dir`），
但以下场景必然留下残留，而 `core/backup_cleanup.py` 只管**平台侧** managed
roots，客户机上的这些没人管，几 GB 级残件会长期占盘：

* 拉回中断时 `keep_remote=True` 保留的整包（供断点续传），续传成功才被清；
* 失败运行留下的 `.part`、`staging/`、临时实例目录；
* 恢复链路推上去的临时包（`.tar.gz` / `custom_rst_*.dump` / `.dmp`）；
* 历史上散在 `/tmp` 的 `bk_*`、`platform_*` 老残留（治理前的遗留）。

安全边界（宁可不删，不能误删）
------------------------------
1. **只在任务暂存目录内部**操作，暂存根自身永不递归删除；
2. 只匹配白名单后缀/目录名（见 ``PATTERNS``）；
3. 仅处理 mtime 超过 ``older_than_hours`` 的条目（默认 24h，避开正在跑的任务）；
4. ``dry_run`` 默认 True：先出清单让人确认，再显式清理。
"""
import os
import time
from typing import List, Optional

from core import db

#: 允许清理的条目（文件名/目录名模式，绝对路径里必须出现在暂存目录之后）
PATTERNS = (
    # 备份产物类（可能 GB 级）
    "*.tar.gz", "*.tar", "*.part", "*.dmp", "*.dump", "*.bak", "*.archive",
    "*.xbstream", "*.tar.gz.part",
    # 控制文件类
    "*.sql", "*.rman", "*.sh", "*.cnf", "*.conf", "*.cmd", "*.list",
    "*.log", "*.err", "*.pid", "*.sock", "*.py",
    # 目录类
    "staging", "scripts", "xb_verify_*", "hotcopy_*", "platform_restore_test",
    "fixed", "aidbm_cdc", "aidbm_plugin",
)

#: 历史遗留（治理前写在 /tmp 的），一并清理
LEGACY_PATTERNS = (
    "/tmp/bk_stage", "/tmp/aidbm_*", "/tmp/platform_*", "/tmp/hc_*",
    "/tmp/xb_*", "/tmp/bbc_*", "/tmp/pitr_*", "/tmp/atrigger_*",
    "/tmp/dm_online_bkp_*", "/tmp/bp_*", "/tmp/neo4j_bk_stage",
)

DEFAULT_AGE_HOURS = 24


def _client_for(task: dict):
    """按任务解析 **SSH** 主机并建连（无 SSH 主机返回 None）。

    坑：``resolve_ssh_host`` 可能返回 **Agent 通道**记录（host_key 形如
    ``agent@1.2.3.4:8466``）——拿它当 SSH 目标会连到 Agent 端口，
    报 "Error reading SSH protocol banner"。这里按 hostname 回落到真正的
    SSH 纳管主机（端口 22）。
    """
    from core import remote_dump
    host = remote_dump.resolve_ssh_host(task)
    if not host:
        return None, None
    key = str(host.get("host_key") or "")
    is_agent = key.startswith("agent@") or int(host.get("port") or 0) == 8466
    if is_agent:
        from core import ssh_hosts
        name = str(host.get("hostname") or "")
        for h in ssh_hosts.list_hosts() or []:
            if str(h.get("hostname") or "") == name:
                host = h
                key = str(h.get("host_key") or "")
                is_agent = False
                break
        if is_agent:
            key = "root@%s:22" % name
    if not key:
        key = "root@%s:22" % (host.get("hostname") or "")
    from core.engines.file import _get_ssh_client
    return _get_ssh_client(key), host


def _stage_of(client, task: dict) -> str:
    from core import remote_dump
    try:
        return remote_dump.resolve_stage_dir(client, task).rstrip("/")
    except Exception:      # noqa: BLE001
        return remote_dump.task_stage_dir(task).rstrip("/")


def _list_entries(client, stage: str, age_hours: int) -> List[dict]:
    """列出暂存目录内「超过 age_hours」的可清理条目（不递归太深）。"""
    import shlex
    from core.engines.file import _ssh_exec_pipe

    mins = max(1, int(age_hours) * 60)
    expr = " -o ".join("-name %s" % shlex.quote(p) for p in PATTERNS)
    # -maxdepth 2：暂存目录下最多两层（fixed/、staging/、任务子目录）
    cmd = ("find %s -maxdepth 2 -mindepth 1 -mmin +%d \\( %s \\) "
           "-printf '%%p\\t%%s\\t%%T@\\n' 2>/dev/null | head -400"
           % (shlex.quote(stage), mins, expr))
    out, _e, _rc = _ssh_exec_pipe(client, cmd, timeout=120)
    txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
    items = []
    for line in txt.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        path = parts[0].strip()
        if not path or path.rstrip("/") == stage:
            continue                       # 暂存根自身永不入选
        try:
            size = int(parts[1])
        except (TypeError, ValueError):
            size = 0
        items.append({"path": path, "size": size,
                      "mtime": parts[2].strip() if len(parts) > 2 else ""})
    return items


def _list_legacy(client, age_hours: int) -> List[dict]:
    """历史遗留 /tmp 落点（治理前的产物），同样按 mtime 过滤。"""
    import shlex
    from core.engines.file import _ssh_exec_pipe

    mins = max(1, int(age_hours) * 60)
    parts = []
    for pat in LEGACY_PATTERNS:
        parts.append("-path %s" % shlex.quote(pat))
    cmd = ("find /tmp -maxdepth 1 -mmin +%d \\( %s \\) "
           "-printf '%%p\\t%%s\\t%%T@\\n' 2>/dev/null | head -200"
           % (mins, " -o ".join(parts)))
    out, _e, _rc = _ssh_exec_pipe(client, cmd, timeout=120)
    txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
    items = []
    for line in txt.splitlines():
        parts2 = line.split("\t")
        if len(parts2) < 2:
            continue
        try:
            size = int(parts2[1])
        except (TypeError, ValueError):
            size = 0
        items.append({"path": parts2[0].strip(), "size": size,
                      "mtime": parts2[2].strip() if len(parts2) > 2 else "",
                      "legacy": True})
    return items


def scan(task_id: Optional[int] = None,
         age_hours: int = DEFAULT_AGE_HOURS,
         include_legacy: bool = True) -> dict:
    """扫描残留：按任务列出可清理条目与占用空间（只读，不动文件）。"""
    rows = _tasks(task_id)
    out = []
    total = 0
    for t in rows:
        client, host = _client_for(t)
        if client is None:
            continue
        try:
            stage = _stage_of(client, t)
            items = _list_entries(client, stage, age_hours)
            if include_legacy:
                items += _list_legacy(client, age_hours)
            size = sum(i["size"] for i in items)
            total += size
            out.append({"task_id": t.get("id"), "task_name": t.get("name"),
                        "host": (host or {}).get("host_key") or "",
                        "stage": stage, "count": len(items),
                        "size": size, "items": items[:60]})
        except Exception as e:      # noqa: BLE001
            out.append({"task_id": t.get("id"), "task_name": t.get("name"),
                        "host": (host or {}).get("host_key") or "",
                        "error": str(e)[:200], "count": 0, "size": 0, "items": []})
        finally:
            try:
                client.close()
            except Exception:      # noqa: BLE001
                pass
    return {"ok": True, "age_hours": age_hours, "total_bytes": total,
            "total_human": db.human_size(total),
            "tasks": out, "scanned_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def clean(task_id: Optional[int] = None, age_hours: int = DEFAULT_AGE_HOURS,
          dry_run: bool = True, include_legacy: bool = True,
          operator: str = "") -> dict:
    """清理残留（默认 dry_run：只返回清单）。"""
    plan = scan(task_id=task_id, age_hours=age_hours,
                include_legacy=include_legacy)
    if dry_run:
        plan["dry_run"] = True
        return plan

    import shlex
    from core.engines.file import _ssh_exec_pipe

    removed = failed = 0
    freed = 0
    details = []
    for t in plan["tasks"]:
        tid = t.get("task_id")
        if not t.get("items"):
            continue
        task = {"id": tid}
        client, _host = _client_for(_task_row(tid) or task)
        if client is None:
            continue
        try:
            stage = _stage_of(client, task)
            victims = []
            for it in t["items"]:
                p = it["path"]
                # 双保险：暂存目录内的路径必须在 stage 之下；遗留项必须在 /tmp 下
                if it.get("legacy"):
                    if not p.startswith("/tmp/"):
                        continue
                else:
                    if p.rstrip("/") == stage or not p.startswith(stage + "/"):
                        continue
                victims.append(p)
            for chunk in _chunks(victims, 50):
                cmd = "rm -rf " + " ".join(shlex.quote(p) for p in chunk)
                _o, _e, rc = _ssh_exec_pipe(client, cmd, timeout=300)
                if rc == 0:
                    removed += len(chunk)
                    freed += sum(i["size"] for i in t["items"]
                                 if i["path"] in chunk)
                else:
                    failed += len(chunk)
            details.append({"task_id": tid, "removed": len(victims),
                            "stage": stage})
        except Exception as e:      # noqa: BLE001
            failed += 1
            details.append({"task_id": tid, "error": str(e)[:200]})
        finally:
            try:
                client.close()
            except Exception:      # noqa: BLE001
                pass
    db.add_log("INFO" if not failed else "WARNING", "stage-janitor",
               "%s 清理客户机暂存残留：删除 %d 项、释放 %s、失败 %d"
               % (operator or "-", removed, db.human_size(freed), failed))
    return {"ok": failed == 0, "dry_run": False, "removed": removed,
            "failed": failed, "freed_bytes": freed,
            "freed_human": db.human_size(freed), "details": details}


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _tasks(task_id: Optional[int]) -> List[dict]:
    if task_id:
        row = _task_row(task_id)
        return [row] if row else []
    rows = db.query(
        "SELECT id, name, db_type, host, extra_options FROM backup_tasks "
        "WHERE enabled=1 ORDER BY db_type, id")
    return [dict(r) for r in rows]


def _task_row(task_id) -> Optional[dict]:
    try:
        row = db.query_one(
            "SELECT id, name, db_type, host, extra_options FROM backup_tasks "
            "WHERE id=?", (int(task_id),))
        return dict(row) if row else None
    except Exception:      # noqa: BLE001
        return None


def auto_tick(operator: str = "auto") -> dict:
    """周期任务：按配置自动清理（默认关闭，避免误删正在续传的产物）。"""
    mode = str(db.get_system_config("stage_janitor_mode") or "off").lower()
    if mode != "auto":
        return {"skipped": True, "reason": "策略为 %s（非 auto）" % mode}
    try:
        hours = int(db.get_system_config("stage_janitor_age_hours") or 24)
    except (TypeError, ValueError):
        hours = 24
    res = clean(age_hours=hours, dry_run=False, operator=operator)
    return {"skipped": False, "result": res}
