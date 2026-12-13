# -*- coding: utf-8 -*-
"""文件推送式实时同步（P1-4，零 Agent，对标 DSG 文件级容灾）：

原理：源端**零安装零进程**——平台经 SSH 周期做只读指纹扫描
（core/dedup_source.remote_file_manifest：find+sha256sum+stat），
与上轮清单比对识别 新增/变更/删除，仅拉取变更文件到本地版本目录：

    BACKUP_ROOT/file_sync/<task_id>/<YYYYmmdd_HHMMSS>/<相对结构>

- 首轮 = 全量基线（version_1）
- 后续每轮只拉变更/新增文件；删除文件记入该版本 .deleted.txt
  （与文件备份引擎镜像语义对齐，恢复时可应用删除）
- 指纹 = sha256+size+mtime，固定块移位免疫
- 调度：统一 file_sync_tick 作业（30s）+ 每任务 interval 节流 + running 护栏

诚实边界：轮询间隔内源端同文件多次改写只留最后态（非 inotify 逐事件）；
文件级粒度（不拆文件内部 delta——rsync delta 留作后续加速口）。
"""
import errno
import tempfile
import json
import os
import shutil
import threading
import time
from typing import Optional

import core.db as db
import config

_RUNNING = set()          # 任务并发护栏（进程内）
_running_lock = threading.Lock()
_TICK_LOCK = threading.Lock()


class FileSyncError(ValueError):
    """文件同步错误（消息可直接透出）。"""


class FileSyncBusyError(FileSyncError):
    """任务已被另一次手工或调度执行占用。"""


# ---------------------------------------------------------------- 任务 CRUD #

def _normalize_mode(v) -> str:
    """捕获方式归一：poll（指纹轮询）/ event（Agent 事件流）。"""
    m = (v or "poll").strip().lower() if isinstance(v, str) else "poll"
    if m not in ("poll", "event"):
        raise FileSyncError("捕获方式只能是 poll（指纹轮询）或 event（Agent 事件流）")
    return m


def _parse_json_list(v, default=None):
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        try:
            out = json.loads(v or "[]")
            return out if isinstance(out, list) else default
        except Exception:
            return default
    return default


def create_task(data: dict) -> int:
    name = (data.get("name") or "").strip()
    if not name:
        raise FileSyncError("任务名称必填")
    src_paths = [p.strip() for p in _parse_json_list(data.get("src_paths")) or []
                 if str(p).strip()]
    if not src_paths:
        raise FileSyncError("至少配置一个同步源路径")
    for p in src_paths:
        if not p.startswith("/"):
            raise FileSyncError(
                f"源路径必须为绝对路径（SFTP 语义需要）: {p}")
    host_id = data.get("ssh_host_id")
    if host_id:
        from core import ssh_hosts
        if not ssh_hosts.get_host(int(host_id)):
            raise FileSyncError(f"纳管主机不存在: {host_id}")
    now = db.now_iso()
    mode = _normalize_mode(data.get("mode"))
    return db.execute(
        "INSERT INTO file_sync_tasks(name, ssh_host_id, src_paths, excludes, "
        "interval_sec, keep_versions, enabled, mode, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (name, int(host_id) if host_id else None,
         json.dumps(src_paths, ensure_ascii=False),
         json.dumps(_parse_json_list(data.get("excludes")) or [], ensure_ascii=False),
         max(30, int(data.get("interval_sec") or 60)),
         max(1, int(data.get("keep_versions") or 10)),
         1 if data.get("enabled", False) else 0, mode, now, now))


def update_task(task_id: int, data: dict) -> bool:
    row = db.query_one("SELECT * FROM file_sync_tasks WHERE id=?", (task_id,))
    if not row:
        raise FileSyncError(f"同步任务不存在: {task_id}")
    sets, params = [], []
    if (data.get("name") or "").strip():
        sets.append("name=?"); params.append(data["name"].strip())
    if "src_paths" in data:
        src_paths = [p.strip() for p in _parse_json_list(data.get("src_paths")) or []
                     if str(p).strip()]
        if not src_paths:
            raise FileSyncError("至少配置一个同步源路径")
        sets.append("src_paths=?"); params.append(json.dumps(src_paths, ensure_ascii=False))
    if "excludes" in data:
        sets.append("excludes=?")
        params.append(json.dumps(_parse_json_list(data.get("excludes")) or [],
                                 ensure_ascii=False))
    if "ssh_host_id" in data:
        sets.append("ssh_host_id=?")
        params.append(int(data["ssh_host_id"]) if data["ssh_host_id"] else None)
    if data.get("interval_sec"):
        sets.append("interval_sec=?")
        params.append(max(30, int(data["interval_sec"])))
    if data.get("keep_versions"):
        sets.append("keep_versions=?")
        params.append(max(1, int(data["keep_versions"])))
    if "enabled" in data:
        sets.append("enabled=?"); params.append(1 if data["enabled"] else 0)
    if "mode" in data:
        mode = _normalize_mode(data.get("mode"))
        sets.append("mode=?"); params.append(mode)
        if mode != (row.get("mode") or "poll"):
            # 切换捕获方式：重置事件位点，避免用旧的 seq/epoch 误判
            sets.append("watch_seq=?"); params.append(0)
            sets.append("watch_epoch=?"); params.append(0)
    if not sets:
        return False
    sets.append("updated_at=?"); params.append(db.now_iso())
    params.append(task_id)
    db.execute("UPDATE file_sync_tasks SET {} WHERE id=?".format(",".join(sets)),
               tuple(params))
    return True


def delete_task(task_id: int) -> None:
    db.execute("DELETE FROM file_sync_tasks WHERE id=?", (task_id,))


def get_task(task_id: int) -> Optional:
    row = db.query_one("SELECT * FROM file_sync_tasks WHERE id=?", (task_id,))
    return _decorate(dict(row)) if row else None


def list_tasks() -> list:
    return [_decorate(dict(r))
            for r in db.query("SELECT * FROM file_sync_tasks ORDER BY id DESC") or []]


def _decorate(row: dict) -> dict:
    row["src_paths"] = _parse_json_list(row.get("src_paths")) or []
    row["excludes"] = _parse_json_list(row.get("excludes")) or []
    try:
        row["last_summary"] = json.loads(row.get("last_summary") or "null")
    except Exception:
        row["last_summary"] = None
    try:
        row["manifest"] = json.loads(row.get("manifest") or "null")
    except Exception:
        row["manifest"] = None
    return row


# ---------------------------------------------------------------- 同步执行 #

def _ssh_client(task: dict, transport=None):
    """传输通道：Agent（优先，装了就不用开 SSH）/ SSH / 本机。

    ``transport`` 传入时直接用 Agent 兼容客户端（事件模式已建立 Agent 连接，
    文件拉取复用同一通道，数据库服务器无需开放 SSH）。
    """
    if transport is not None:
        from core.agent_client import AgentSSHClient
        return AgentSSHClient(transport)
    import paramiko
    if task.get("ssh_host_id"):
        from core import ssh_hosts
        from core import remote_dump
        host = ssh_hosts.get_host(int(task["ssh_host_id"]), include_secret=True)
        if not host:
            raise FileSyncError(f"纳管主机不存在: {task['ssh_host_id']}")
        client = remote_dump._connect(host)
        return client
    # 本机：SSH 127.0.0.1 密钥认证（root）
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect("127.0.0.1", port=22, username="root",
                   key_filename=os.path.expanduser("~/.ssh/id_ed25519"),
                   timeout=10, allow_agent=False, look_for_keys=False)
    return client


def _excluded(rel_path: str, excludes: list) -> bool:
    """glob 排除（basename 或全路径匹配，与文件备份引擎语义一致）。"""
    import fnmatch
    base = os.path.basename(rel_path)
    for ex in excludes or []:
        ex = (ex or "").strip()
        if not ex:
            continue
        if fnmatch.fnmatch(base, ex) or fnmatch.fnmatch(rel_path, ex):
            return True
    return False


def _flatten_manifest(manifest: dict, excludes: list = None) -> dict:
    """多源清单摊平：{绝对路径: {sha,size,mtime,local_rel}}。

    local_rel = 「源 basename + 源内相对路径」（版本目录布局，如
    src_data/a.txt）；多源 basename 冲突时该源回退全路径展开。
    应用 glob 排除。"""
    out = {}
    # 先扫一遍各源 basename，检测冲突
    basenames = [(src.get("src_path") or "").rstrip("/") for src in
                 (manifest.get("sources") or [])]
    for idx, src in enumerate(manifest.get("sources") or []):
        prefix = (src.get("src_path") or "").rstrip("/")
        bn = os.path.basename(prefix) or "root"
        clash = bn in [os.path.basename(b) for i, b in enumerate(basenames)
                       if i != idx] or not bn
        root_rel = prefix.lstrip("/") if clash else bn
        for rel, meta in (src.get("files") or {}).items():
            # 只剥一次 './' 前缀：lstrip('./') 会把隐藏文件的前导点吃掉
            key = rel[2:] if rel.startswith("./") else rel
            path = f"{prefix}/{key}"
            if _excluded(path, excludes):
                continue
            m = dict(meta)
            m["local_rel"] = f"{root_rel}/{key}"
            out[path] = m
    return out


def _diff(old: dict, new: dict) -> tuple:
    """指纹 diff → (new_or_changed{path:meta}, deleted{path:meta})。"""
    changed = {}
    for path, meta in new.items():
        oldm = old.get(path)
        if not oldm or oldm.get("sha") != meta.get("sha") \
                or int(oldm.get("size") or 0) != int(meta.get("size") or 0):
            changed[path] = meta
    deleted = {p: m for p, m in old.items() if p not in new}
    return changed, deleted


def _agent_transport(task: dict):
    """按纳管主机 IP 匹配在线 Agent（需 1.5.0+ 的 fs-watch 能力）。

    返回 (transport, 原因)。取不到时 reason 说明具体缺什么（主机未装 Agent /
    版本过低 / 不可达），平台据此如实回退轮询，不静默假装有事件流。
    """
    hid = task.get("ssh_host_id")
    if not hid:
        return None, "本机任务未指定纳管主机（事件模式需要目标机安装 Agent）"
    from core import ssh_hosts as _sh
    h = _sh.get_host(int(hid), include_secret=True)
    if not h:
        return None, "纳管主机不存在"
    ip = (h.get("hostname") or "").strip()
    if not ip:
        return None, "纳管主机缺少地址"
    from core import agent_hosts as _ah
    rec = _ah.get_by_host(ip, "")
    if not rec:
        return None, ("该主机未注册 Agent（在「Agent 管理」安装后即可启用事件模式；"
                      "未安装时请用指纹轮询）")
    try:
        from core.agent_client import AgentTransport
        t = AgentTransport(rec["hostname"], int(rec.get("port") or 8466),
                           _ah.get_token(rec), timeout=10)
        caps = t.capabilities() or {}       # 不可达会在此抛错，与能力不足区分开
        if "fs-watch" not in (caps.get("features") or []):
            return None, ("Agent 版本过低（当前 %s），不支持文件事件流"
                          "（需 1.5.0+，请在「Agent 管理」升级后重试）"
                          % (caps.get("version") or "未知"))
        return t, ""
    except Exception as exc:  # noqa: BLE001
        return None, "Agent 不可达: %s" % str(exc)[:160]


def event_capability(task: dict) -> dict:
    """事件模式可用性探测（前端提示/任务详情用）：如实返回可用或缺失原因。"""
    t, why = _agent_transport(task)
    out = {"supported": t is not None, "reason": why}
    if t is not None:
        try:
            out["watch"] = t.fs_watch("status")
        except Exception as exc:  # noqa: BLE001
            out["supported"] = False
            out["reason"] = "Agent 事件接口异常: %s" % str(exc)[:160]
    return out


def _save_watch_state(task_id: int, seq: int, epoch: int) -> None:
    db.execute("UPDATE file_sync_tasks SET watch_seq=?, watch_epoch=? WHERE id=?",
               (int(seq), int(epoch), task_id))


def _sync_event_once(task_id: int, task: dict) -> dict:
    """事件驱动的一轮同步（Agent inotify）。

    与轮询的本质差异：只处理「本轮真的发生过事件的文件」，不再对整棵目录做
    哈希扫描——因此扫描间隔内的多次改写都能逐次留痕（真 CDC 语义）。
    Agent 重启（epoch 变）或首次订阅时做一次全量基线兜底，之后按 seq 续拉。
    """
    transport, why = _agent_transport(task)
    if transport is None:
        raise FileSyncError("事件模式不可用：%s" % why)
    started = time.time()
    src_paths = task.get("src_paths") or []
    excludes = task.get("excludes") or []
    st = transport.fs_watch("start", paths=src_paths)
    epoch = int(st.get("epoch") or 0)
    prev_epoch = int(task.get("watch_epoch") or 0)
    # 首次订阅 / Agent 重启：缓冲已重置，必须全量兜底（绝不假设没事件=没变化）
    if prev_epoch != epoch:
        res = _sync_poll_once(task_id, task)
        if res.get("status") != "failed":
            _save_watch_state(task_id, 0, epoch)
        if isinstance(res, dict):
            res["mode_actual"] = "poll_baseline"
            res["note"] = ("首次订阅或 Agent 重启：已做一次全量基线，"
                           "后续按事件增量同步")
        return res

    since = int(task.get("watch_seq") or 0)
    ev = transport.fs_watch("events", since=since, limit=20000)
    events = ev.get("events") or []
    next_seq = int(ev.get("next") or since)
    dropped = int(ev.get("dropped") or 0)
    if dropped:
        res = _sync_poll_once(task_id, task)
        if res.get("status") != "failed":
            _save_watch_state(task_id, next_seq, epoch)
        return {**res, "mode_actual": "poll_reconcile", "dropped": dropped}
    if not events:
        _save_state(task_id, "no_change", {
            "new": 0, "changed": 0, "deleted": 0, "bytes": 0,
            "total_files": len(_flatten_manifest(task.get("manifest") or {})
                               or {})},
            task.get("manifest"), round(time.time() - started, 2))
        _save_watch_state(task_id, next_seq, epoch)
        return {"status": "no_change", "events": 0, "mode_actual": "event"}

    # 事件 → 受影响路径（同文件多次事件合并，保留是否已删除）
    touched, deleted_hint = {}, set()
    for e in events:
        if e.get("isdir"):
            continue
        p = e.get("path") or ""
        if not p or _excluded(p, excludes):
            continue
        touched[p] = e.get("ev")
        if e.get("ev") in ("delete", "moved_from"):
            deleted_hint.add(p)
        else:
            deleted_hint.discard(p)

    client = _ssh_client(task, transport=transport)
    version_dir = None
    try:
        sftp = client.open_sftp()
        root = os.path.join(config.BACKUP_ROOT, "file_sync", str(task_id))
        os.makedirs(root, exist_ok=True)
        version_dir = tempfile.mkdtemp(
            prefix=time.strftime("%Y%m%d_%H%M%S") + "_%09d_" %
            (time.time_ns() % 1000000000), dir=root)

        manifest = task.get("manifest") or {}
        flat_old = _flatten_manifest(manifest, excludes)
        flat_new = dict(flat_old)
        prefix_bn = {}
        for src in (manifest.get("sources") or []):
            sp = (src.get("src_path") or "").rstrip("/")
            prefix_bn[sp] = os.path.basename(sp) or "root"

        pulled, failed, total_bytes, deleted = 0, 0, 0, []
        for path in sorted(touched):
            rel = None
            for sp, bn in prefix_bn.items():
                if path.startswith(sp + "/"):
                    rel = bn + "/" + path[len(sp) + 1:]
                    break
            if rel is None:
                rel = os.path.basename(path)
            local_path = os.path.join(version_dir, rel)
            try:
                rstat = sftp.stat(path)
            except OSError as exc:
                if exc.errno != errno.ENOENT:
                    failed += 1
                    continue
                # 已不存在（删除/改名走掉）→ 记删除
                if path in flat_new:
                    flat_new.pop(path, None)
                deleted.append(path)
                continue
            try:
                os.makedirs(os.path.dirname(local_path), exist_ok=True)
                sftp.get(path, local_path)
                local_sha = _sha256(local_path)
                flat_new[path] = {"sha": local_sha,
                                  "size": os.path.getsize(local_path),
                                  "local_rel": rel}
                pulled += 1
                total_bytes += os.path.getsize(local_path)
            except Exception as e:  # noqa: BLE001
                failed += 1
                db.get_logger("file_sync").warning(
                    "[fsync] task=%s 事件拉取失败 %s: %s", task_id, path, e)

        if deleted:
            with open(os.path.join(version_dir, ".deleted.txt"), "w",
                      encoding="utf-8") as f:
                for p in sorted(deleted):
                    f.write(p + "\n")

        # 基线：按本轮变更增量更新（保留未涉及的旧项，便于回退轮询）
        new_manifest = {"sources": manifest.get("sources") or [], "files": {}}
        grouped = {}
        for path, meta in flat_new.items():
            for sp in prefix_bn:
                if path.startswith(sp + "/"):
                    grouped.setdefault(sp, {})[path[len(sp) + 1:]] = {
                        "sha": meta.get("sha"), "size": meta.get("size"),
                        "mtime": meta.get("mtime")}
                    break
        new_manifest["sources"] = [
            {"src_path": sp, "files": grouped.get(sp, {})}
            for sp in (prefix_bn or {})] or (manifest.get("sources") or [])

        summary = {"new": pulled, "changed": pulled, "deleted": len(deleted),
                   "bytes": total_bytes, "failed": failed,
                   "events": len(events), "dropped": dropped,
                   "total_files": len(flat_new)}
        status = "failed" if failed else "synced"
        _save_state(task_id, status, summary,
                    manifest if failed else new_manifest, round(time.time() - started, 2))
        if not failed:
            _save_watch_state(task_id, next_seq, epoch)
        if not failed:
            _apply_retention(root, int(task.get("keep_versions") or 10))
        out = {"status": status, "version_dir": version_dir, "mode_actual": "event",
               **summary}
        if dropped:
            out["warning"] = ("Agent 事件缓冲已丢弃 %d 条（超出上限），"
                              "建议缩短同步间隔" % dropped)
        return out
    finally:
        try:
            client.close()
        except Exception:
            pass


def sync_once(task_id: int, force: bool = False) -> dict:
    key = str(task_id)
    with _running_lock:
        if key in _RUNNING:
            raise FileSyncBusyError("该任务正在同步，请稍后再试")
        _RUNNING.add(key)
    try:
        return _sync_once(task_id, force)
    except Exception as exc:
        db.execute("UPDATE file_sync_tasks SET last_status='failed', last_error=? WHERE id=?",
                   (str(exc)[:300], task_id))
        raise
    finally:
        with _running_lock:
            _RUNNING.discard(key)


def _sync_once(task_id: int, force: bool = False) -> dict:
    """执行一轮同步（可被调度 tick 或手动触发调用）。

    ``mode=poll``：平台扫指纹 diff——无需 Agent，但扫描间隔内的多次改写只
    保留最后状态；``mode=event``：Agent inotify 事件流，逐事件捕获（真 CDC
    语义），Agent 不可用时如实回退轮询并把原因写进 last_error。
    """
    row = db.query_one("SELECT * FROM file_sync_tasks WHERE id=?", (task_id,))
    if not row:
        raise FileSyncError(f"同步任务不存在: {task_id}")
    task = _decorate(dict(row))
    if (task.get("mode") or "poll") == "event":
        try:
            return _sync_event_once(task_id, task)
        except FileSyncError as exc:
            db.get_logger("file_sync").warning(
                "[fsync] task=%s 事件模式不可用，本轮回退指纹轮询: %s", task_id, exc)
            res = _sync_poll_once(task_id, task)
            if isinstance(res, dict):
                res["mode_fallback"] = str(exc)[:300]
                res["mode_actual"] = "poll"
            return res
    return _sync_poll_once(task_id, task)


def _sync_poll_once(task_id: int, task: dict) -> dict:
    """指纹轮询实现（原 sync_once 主体，无 Agent 也能用的基线通道）。"""
    from core.dedup_source import remote_file_manifest as _rfm
    started = time.time()
    # Windows 主机：指纹扫描用的是 find+sha256sum+stat（Linux 语法），cmd /
    # PowerShell 不认 —— 此前会一路跑到命令执行才报奇怪错误。如实拒绝并指路：
    # 「文件备份」通道已支持 Windows（core/engines/win_file.py 的 PowerShell
    # 指纹清单 + 增量）。
    if task.get("ssh_host_id"):
        from core import ssh_hosts as _sh
        _h = _sh.get_host(int(task["ssh_host_id"]))
        if _h and _sh._canon_os(_h.get("os_type")) == "windows":
            raise FileSyncError(
                "文件实时同步当前只支持 Linux/Unix 主机（指纹扫描用 "
                "find+sha256sum+stat，Windows 的 cmd/PowerShell 不支持）。"
                "Windows 主机请改用「文件备份」通道（已支持 Windows：PowerShell "
                "指纹清单 + 全量/增量）；或把该主机的「操作系统」登记为实际类型"
                "后重试。")
    client = _ssh_client(task)
    version_dir = None
    try:
        sftp = client.open_sftp()
        # 只读指纹扫描（零临时文件）
        def exec_fn(cmd):
            stdin, stdout, stderr = client.exec_command(cmd, timeout=120)
            o = stdout.read().decode("utf-8", "replace")
            e = stderr.read().decode("utf-8", "replace")
            rc = stdout.channel.recv_exit_status()
            return o, e, rc
        manifest = _rfm(exec_fn, task["src_paths"])
        flat = _flatten_manifest(manifest, task.get("excludes"))
        old_flat = _flatten_manifest(task.get("manifest") or {},
                                     task.get("excludes"))
        changed, deleted = _diff(old_flat, flat)

        if not old_flat:
            # 首轮（无基线清单）：全量基线
            changed = flat
            deleted = {}
        if not changed and not deleted:
            # 无变化：只更新基线（mtime 变化 sha 未变时刷新）
            _save_state(task_id, "no_change", {
                "new": 0, "changed": 0, "deleted": 0, "bytes": 0,
                "total_files": len(flat)},
                manifest, round(time.time() - started, 2))
            return {"status": "no_change", "total_files": len(flat)}

        # 版本目录
        root = os.path.join(config.BACKUP_ROOT, "file_sync", str(task_id))
        os.makedirs(root, exist_ok=True)
        version_dir = tempfile.mkdtemp(
            prefix=time.strftime("%Y%m%d_%H%M%S") + "_%09d_" %
            (time.time_ns() % 1000000000), dir=root)

        # 拉取变更文件（SFTP 逐文件，目录结构保持）
        pulled, failed, total_bytes = 0, 0, 0
        for path, meta in sorted(changed.items()):
            remote_path = path  # 摊平 key = 源路径原样（SFTP 可直接定位）
            local_path = os.path.join(
                version_dir, (meta.get("local_rel") or path.lstrip("/")))
            try:
                os.makedirs(os.path.dirname(local_path), exist_ok=True)
                try:
                    sftp.get(remote_path, local_path)
                except FileNotFoundError:
                    # 扫描到拉取间隙被删：如实计入失败（下一轮 diff 会再判）
                    failed += 1
                    continue
                # 完整性对账
                local_sha = _sha256(local_path)
                if local_sha and meta.get("sha") and local_sha != meta["sha"]:
                    failed += 1
                    continue
                pulled += 1
                total_bytes += os.path.getsize(local_path)
            except Exception as e:
                failed += 1
                db.get_logger("file_sync").warning(
                    "[fsync] task=%s 拉取失败 %s: %s", task_id, path, e)
        if deleted:
            with open(os.path.join(version_dir, ".deleted.txt"), "w",
                      encoding="utf-8") as f:
                for p in sorted(deleted):
                    f.write(p + "\n")

        summary = {"new": pulled, "changed": pulled, "deleted": len(deleted),
                   "bytes": total_bytes, "failed": failed,
                   "total_files": len(flat)}
        status = "failed" if failed else "synced"
        # 失败时保留已确认基线，重试仍能发现未完整落盘的数据。
        _save_state(task_id, status, summary,
                    (task.get("manifest") or {}) if failed else manifest,
                    round(time.time() - started, 2))
        # 版本保留策略
        if not failed:
            _apply_retention(root, int(task.get("keep_versions") or 10))
        return {"status": status, "version_dir": version_dir, **summary}
    finally:
        try:
            client.close()
        except Exception:
            pass


def _sha256(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def _save_state(task_id: int, status: str, summary: dict,
                manifest: dict, duration: float) -> None:
    db.execute(
        "UPDATE file_sync_tasks SET last_run_at=?, last_status=?, "
        "last_summary=?, manifest=?, last_error=? WHERE id=?",
        (db.now_iso(), status, json.dumps(summary, ensure_ascii=False),
         json.dumps(manifest, ensure_ascii=False),
         ("部分文件传输或校验失败，请重试" if status == "failed" else ""), task_id))


def _apply_retention(root: str, keep_versions: int) -> None:
    """版本保留：只留最近 N 个版本目录。"""
    try:
        versions = sorted(
            d for d in os.listdir(root)
            if os.path.isdir(os.path.join(root, d)) and len(d) == 15)
        for d in versions[:-keep_versions] if keep_versions > 0 else []:
            shutil.rmtree(os.path.join(root, d), ignore_errors=True)
    except Exception as e:
        db.get_logger("file_sync").warning("[fsync] 版本保留清理失败: %s", e)


def versions_of(task_id: int) -> list:
    """版本目录列表（新→旧）。"""
    root = os.path.join(config.BACKUP_ROOT, "file_sync", str(task_id))
    if not os.path.isdir(root):
        return []
    out = []
    for d in sorted(os.listdir(root), reverse=True):
        p = os.path.join(root, d)
        if not os.path.isdir(p):
            continue
        n_files = sum(len(fs) for _, _, fs in os.walk(p))
        out.append({"version": d, "path": p, "files": n_files,
                    "size_bytes": sum(
                        os.path.getsize(os.path.join(dp, f))
                        for dp, _, fs in os.walk(p) for f in fs)})
    return out


# ---------------------------------------------------------------- 调度 tick #

def tick() -> int:
    """调度作业入口：对到期任务执行同步（每任务串行，护栏防重入）。

    返回本轮实际执行的任务数。
    """
    with _TICK_LOCK:
        now = time.time()
        ran = 0
        for row in db.query(
                "SELECT id, interval_sec, last_run_at FROM file_sync_tasks "
                "WHERE enabled=1 ORDER BY id") or []:
            tid = row["id"]
            key = str(tid)
            with _running_lock:
                if key in _RUNNING:
                    continue
            # interval 节流
            if row.get("last_run_at"):
                try:
                    last = time.mktime(time.strptime(
                        row["last_run_at"][:19], "%Y-%m-%dT%H:%M:%S"))
                except Exception:
                    last = 0
                if now - last < int(row.get("interval_sec") or 60):
                    continue
            try:
                sync_once(tid)
                ran += 1
            except FileSyncBusyError:
                continue
            except Exception as e:
                db.execute(
                    "UPDATE file_sync_tasks SET last_status='failed', "
                    "last_error=? WHERE id=?", (str(e)[:300], tid))
                db.get_logger("file_sync").warning(
                    "[fsync] task=%s 同步失败: %s", tid, e)
        return ran
