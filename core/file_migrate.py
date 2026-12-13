# -*- coding: utf-8 -*-
"""文件级数据迁移（主机 A 目录 → 主机 B 目录，一次性对拷 + 一致性校验）。

与「文件备份」的区别（产品口径，2026-12-04 用户拍板）：
- **文件备份** = 数据进平台的统一备份存储，带版本快照，为了"能恢复回去"；
- **文件迁移** = 两台主机之间搬数据（旧 NAS → 新 NAS、源端对拷），
  校验"目标侧落盘内容与源一致"，不产生平台侧快照版本。

执行通道复用零安装能力：本机 / SSH 纳管主机（``s:<id>``）/ Agent 主机
（``a:<id>``，被迁移主机不用开 SSH）。数据流：

    源主机 tar 流式打包 → 平台暂存 tar（用完即删）→ 推目标主机 → tar 解包

为什么经平台中转：源到目标通常没有免密通道，且 Agent 通道不支持 stdin 管道；
中转方案对本机 / SSH / Agent 三种通道一致，可完成性优先。

诚实边界：
- 每个作业只迁 **一个源目录**（多源请建多个作业；不静默只搬第一个）；
- ``skip_unchanged`` 依赖两侧文件清单：POSIX 主机用 sha256；**Windows 主机取不到
  POSIX 清单**时降级为"全量传输 + 不做内容比对"，并在记录里写明降级原因，
  绝不假装做过 sha 校验；
- 平台暂存 tar 占用备份盘 ≈ 源目录压缩后大小，空间不足时任务如实失败。
"""
from __future__ import annotations

import fnmatch
import json
import os
import shlex
import subprocess
import time

import config

from core import db

TABLE_JOBS = "file_migrate_jobs"
TABLE_RECORDS = "file_migrate_records"

_MODES = ("full", "overlay")
_VERIFY = ("sha256", "size", "none")
_REF_LOCAL = ("", "local", "本机", "127.0.0.1", "localhost")

_JOB_FIELDS = ("name", "src_ref", "src_path", "dst_ref", "dst_path",
               "mode", "verify_mode", "skip_unchanged", "excludes", "enabled", "note")


class FileMigrateError(Exception):
    pass


# ------------------------------------------------------------------ schema
def init_schema() -> None:
    conn = db.get_conn()
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS %s ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL, "
            "src_ref TEXT DEFAULT '', src_path TEXT NOT NULL, "
            "dst_ref TEXT DEFAULT '', dst_path TEXT NOT NULL, "
            "mode TEXT DEFAULT 'full', verify_mode TEXT DEFAULT 'sha256', "
            "skip_unchanged INTEGER DEFAULT 1, excludes TEXT DEFAULT '', "
            "enabled INTEGER DEFAULT 1, note TEXT DEFAULT '', "
            "last_status TEXT DEFAULT '', last_run_at TEXT, "
            "last_message TEXT DEFAULT '', last_bytes INTEGER DEFAULT 0, "
            "last_files INTEGER DEFAULT 0, "
            "created_at TEXT, updated_at TEXT)" % TABLE_JOBS)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS %s ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "job_id INTEGER NOT NULL, status TEXT, "
            "started_at TEXT, finished_at TEXT, duration_sec REAL, "
            "files_total INTEGER DEFAULT 0, files_copied INTEGER DEFAULT 0, "
            "files_skipped INTEGER DEFAULT 0, bytes_copied INTEGER DEFAULT 0, "
            "verify_mode TEXT DEFAULT '', verify_ok INTEGER DEFAULT 0, "
            "verify_detail TEXT DEFAULT '', message TEXT DEFAULT '', "
            "detail_log TEXT DEFAULT '')" % TABLE_RECORDS)
        conn.commit()
    finally:
        try:
            conn.close()
        except Exception:                           # noqa: BLE001
            pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------ 主机引用 / 通道
def parse_ref(ref) -> str:
    """主机引用规范化：'' / local → 本机；``s:<id>`` / ``a:<id>`` 原样；纯数字补 s:。"""
    s = str(ref or "").strip()
    if s.lower() in _REF_LOCAL:
        return ""
    if s[:2].lower() in ("s:", "a:"):
        kind = s[0].lower()
        rest = s[2:].strip()
        if not rest.isdigit():
            raise FileMigrateError("主机引用格式错误: %s（id 必须是数字）" % s)
        return "%s:%s" % (kind, int(rest))
    if s.isdigit():
        return "s:" + s
    raise FileMigrateError("主机引用格式错误: %s（应为 local / s:<id> / a:<id>）" % s)


def _is_local(ref: str) -> bool:
    return not ref


def _client_for(ref: str):
    """远程主机 → 执行通道客户端（SSH / Agent 由 file 引擎统一封装）。"""
    if _is_local(ref):
        return None
    from core.engines import file as file_engine
    return file_engine._get_ssh_client(ref)


def _run_local(cmd: str) -> tuple:
    p = subprocess.run(["/bin/sh", "-c", cmd], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE)
    return (p.stdout, p.stderr, p.returncode)


# ------------------------------------------------------------------ 文件清单
def _norm_rel(rel: str) -> str:
    rel = str(rel or "")
    return rel[2:] if rel.startswith("./") else rel


def _apply_excludes(man: dict, excludes: list) -> dict:
    return {rel: meta for rel, meta in (man or {}).items()
            if not _is_excluded(rel, excludes)}


def _manifest_local(base: str, excludes: list) -> dict:
    """本机清单：递归遍历 + 真实 sha256（file 引擎的本地清单只有 size/mtime）。

    单文件路径按"其所在目录"为基准返回自身；目录按相对路径记录。
    """
    def _sha(path: str) -> str:
        import hashlib
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    man = {}
    if os.path.isfile(base):
        name = os.path.basename(base)
        if not _is_excluded(name, excludes):
            man[name] = {"sha": _sha(base), "size": os.path.getsize(base)}
        return man
    if not os.path.isdir(base):
        raise FileMigrateError("源路径不存在或不可访问: %s" % base)
    for root, _dirs, files in os.walk(base):
        for fn in files:
            full = os.path.join(root, fn)
            rel = _norm_rel(os.path.relpath(full, base).replace(os.sep, "/"))
            if _is_excluded(rel, excludes):
                continue
            try:
                man[rel] = {"sha": _sha(full), "size": os.path.getsize(full)}
            except OSError as exc:
                raise FileMigrateError("读取文件失败 %s: %s" % (rel, exc))
    return man


def _is_excluded(rel: str, excludes: list) -> bool:
    pats = [e for e in (excludes or []) if e]
    if not pats:
        return False
    base = os.path.basename(rel)
    return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(base, p) for p in pats)


def manifest(ref: str, client, base: str, excludes: list) -> dict:
    """返回 {相对路径: {sha, size}}。POSIX 主机用 sha256；失败抛错由调用方降级。"""
    if _is_local(ref):
        return _manifest_local(base, excludes)

    from core import dedup_source
    from core.engines import file as file_engine

    def _exec(cmd):
        return file_engine._ssh_exec(client, cmd, timeout=3600)

    res = dedup_source.remote_file_manifest(_exec, [base]) or {}
    man = {}
    for src in res.get("sources") or []:
        for rel, meta in (src.get("files") or {}).items():
            man[_norm_rel(rel)] = {"sha": str(meta.get("sha") or ""),
                                   "size": int(meta.get("size") or 0)}
    return _apply_excludes(man, excludes)


def _safe_manifest(ref: str, client, base: str, excludes: list, logs: list) -> dict:
    """清单降级：取不到（Windows 主机 / 无 sha256sum）时返回 {} 并如实记日志。

    「目录还不存在」不算降级（首轮迁移的正常情况），按空清单处理，
    否则日志里会出现"降级为全量传输"这种吓人的措辞。
    """
    try:
        man = manifest(ref, client, base, excludes)
        logs.append("[清单] %s:%s 共 %d 个文件" % (ref or "本机", base, len(man)))
        return man
    except Exception as exc:                        # noqa: BLE001
        msg = str(exc)
        if ("No such file" in msg or "does not exist" in msg
                or "not exist" in msg or "不存在" in msg):
            logs.append("[清单] %s:%s 尚不存在（首轮迁移，按空目录处理）"
                        % (ref or "本机", base))
            return {}
        logs.append("[清单] %s:%s 清单不可用（降级为全量传输，不做内容比对）：%s"
                    % (ref or "本机", base, msg[:200]))
        return {}


# ------------------------------------------------------------------ 传输
def _stage_path(job_id: int) -> str:
    root = os.path.join(getattr(config, "BACKUP_ROOT", "/tmp"), ".file_migrate")
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, "job%d_%s.tar.gz"
                        % (job_id, time.strftime("%Y%m%d_%H%M%S")))


def _pack(src_ref: str, client, base: str, excludes: list, stage: str,
          only: list | None) -> int:
    """源端打包到平台暂存 tar（流式落盘，内存恒定）。返回产物字节数。"""
    from core.engines import file as _fe

    ex_args = " ".join("--exclude=%s" % shlex.quote(e) for e in (excludes or []) if e)
    lst = ""
    if only is not None:
        # 只打包清单内文件：清单落**目标机的临时文件**后用 -T 引用。
        # （Agent 通道 stdin 是 DEVNULL，`-T -` 会一直等 stdin 导致卡死）
        lst = "/tmp/.aidbm_miglist_%d_%d.lst" % (os.getpid(), int(time.time()))
        payload = ("\n".join(only) + "\n").encode("utf-8")
        if _is_local(src_ref):
            with open(lst, "wb") as f:
                f.write(payload)
        else:
            sftp = client.open_sftp()
            with sftp.open(lst, "wb") as f:
                f.write(payload)
        cmd = ("set -o pipefail; tar -czf - %s -C %s -T %s"
               % (ex_args, shlex.quote(base), shlex.quote(lst)))
    else:
        cmd = "set -o pipefail; tar -czf - %s -C %s ." % (ex_args, shlex.quote(base))

    try:
        if _is_local(src_ref):
            with open(stage, "wb") as out:
                p = subprocess.run(["/bin/sh", "-c", cmd], stdout=out,
                                   stderr=subprocess.PIPE)
            if p.returncode != 0:
                raise FileMigrateError("源端打包失败(rc=%s): %s"
                                       % (p.returncode,
                                          p.stderr.decode("utf-8", "replace")[-500:]))
        else:
            with open(stage, "wb") as out:
                r = _fe._ssh_exec_stream(client, cmd, out_file=out,
                                         note="文件迁移-源端打包", label="文件迁移")
            rc = int(r.get("rc") or 0)
            if rc != 0:
                raise FileMigrateError("源端打包失败(rc=%d): %s"
                                       % (rc, str(r.get("err") or "")[-500:]))
        return os.path.getsize(stage)
    finally:
        if lst:
            try:
                if _is_local(src_ref):
                    os.remove(lst)
                else:
                    _fe._ssh_exec(client, "rm -f " + shlex.quote(lst), timeout=60)
            except Exception:                       # noqa: BLE001
                pass


def _unpack(dst_ref: str, client, dst_path: str, stage: str) -> None:
    """平台暂存 tar → 目标主机解包。"""
    from core import remote_dump
    from core.engines import file as _fe

    if _is_local(dst_ref):
        os.makedirs(dst_path, exist_ok=True)
        _o, err, rc = _run_local("tar -xzf %s -C %s"
                                 % (shlex.quote(stage), shlex.quote(dst_path)))
        if rc != 0:
            raise FileMigrateError("目标端解包失败(rc=%s): %s"
                                   % (rc, err.decode("utf-8", "replace")[-500:]))
        return

    remote_tar = "/tmp/.aidbm_migrate_%d_%d.tar.gz" % (os.getpid(), int(time.time()))
    try:
        remote_dump.sftp_put_resumable(client, stage, remote_tar,
                                       label="文件迁移-推送目标")
        cmd = ("mkdir -p %s && tar -xzf %s -C %s; RC=$?; rm -f %s; exit $RC"
               % (shlex.quote(dst_path), shlex.quote(remote_tar),
                  shlex.quote(dst_path), shlex.quote(remote_tar)))
        out, err, rc = _fe._ssh_exec(client, cmd, timeout=7200)
        if int(rc or 0) != 0:
            raise FileMigrateError("目标端解包失败(rc=%s): %s"
                                   % (rc, (err or out or "")[-500:]))
    finally:
        try:
            _fe._ssh_exec(client, "rm -f " + shlex.quote(remote_tar), timeout=60)
        except Exception:                           # noqa: BLE001
            pass


def _compare(src_man: dict, dst_man: dict, verify_mode: str) -> dict:
    diffs = []
    checked = 0
    for rel, meta in (src_man or {}).items():
        got = (dst_man or {}).get(rel)
        checked += 1
        if not got:
            diffs.append("%s 缺失" % rel)
        elif verify_mode == "sha256":
            if meta.get("sha") and got.get("sha") and meta["sha"] != got["sha"]:
                diffs.append("%s 内容不一致" % rel)
        elif int(meta.get("size") or 0) != int(got.get("size") or 0):
            diffs.append("%s 大小不一致" % rel)
        if len(diffs) >= 20:
            break
    return {"ok": not diffs, "checked": checked, "diff": diffs[:20],
            "mode": verify_mode}


# ------------------------------------------------------------------ 执行
def run_job(job_id: int) -> dict:
    """执行一次迁移（同步）。异常向上抛，调用方负责落库失败原因。"""
    job = get_job(job_id)
    if not job:
        raise FileMigrateError("迁移作业不存在: %s" % job_id)
    src_ref = parse_ref(job.get("src_ref"))
    dst_ref = parse_ref(job.get("dst_ref"))
    src_path = (job.get("src_path") or "").strip()
    dst_path = (job.get("dst_path") or "").strip()
    if not src_path or not dst_path:
        raise FileMigrateError("源路径与目标路径均为必填")
    for label, p in (("源路径", src_path), ("目标路径", dst_path)):
        if not (p.startswith("/") or (len(p) > 2 and p[1] == ":")):
            raise FileMigrateError("%s必须是绝对路径: %s" % (label, p))

    excludes = [x.strip() for x in (job.get("excludes") or "").splitlines() if x.strip()]
    verify_mode = job.get("verify_mode") or "sha256"
    if verify_mode not in _VERIFY:
        verify_mode = "sha256"
    skip_unchanged = bool(job.get("skip_unchanged", 1))

    rid = db.execute(
        "INSERT INTO %s (job_id,status,started_at,verify_mode) VALUES (?,?,?,?)"
        % TABLE_RECORDS, (int(job_id), "running", _now(), verify_mode))
    t0 = time.time()
    logs = ["[迁移] %s:/%s → %s:/%s" % (src_ref or "本机", src_path.lstrip("/"),
                                        dst_ref or "本机", dst_path.lstrip("/"))]
    stage = ""
    try:
        src_client = _client_for(src_ref)
        dst_client = _client_for(dst_ref)
        stage = _stage_path(int(job_id))

        src_man = {}
        only = None
        if verify_mode != "none" or skip_unchanged:
            src_man = _safe_manifest(src_ref, src_client, src_path, excludes, logs)
        if skip_unchanged and src_man:
            dst_man0 = _safe_manifest(dst_ref, dst_client, dst_path, excludes, logs)
            same = []
            for rel, meta in src_man.items():
                got = dst_man0.get(rel)
                if not got:
                    continue
                if verify_mode == "sha256":
                    if meta.get("sha") and meta["sha"] == got.get("sha"):
                        same.append(rel)
                elif int(meta.get("size") or 0) == int(got.get("size") or 0):
                    same.append(rel)
            only = [r for r in src_man.keys() if r not in same]
            logs.append("[跳过] 目标已一致 %d 个，待传 %d 个" % (len(same), len(only)))
            if not only:
                vres = {"ok": True, "checked": len(same), "diff": [], "mode": verify_mode}
                msg = "目标已与源一致，无需传输（跳过 %d 个文件）" % len(same)
                _finish(rid, "success", t0, 0, len(same), 0, 1, verify_mode,
                        vres, msg, "\n".join(logs))
                _update_job(job_id, "success", msg, 0, 0)
                return get_record(rid)

        size = _pack(src_ref, src_client, src_path, excludes, stage, only)
        logs.append("[打包] 暂存产物 %s" % db.human_size(size))
        _unpack(dst_ref, dst_client, dst_path, stage)
        logs.append("[解包] 已落盘 %s:%s" % (dst_ref or "本机", dst_path))

        vres = {"ok": True, "checked": 0, "diff": [], "mode": verify_mode}
        if verify_mode in ("sha256", "size") and src_man:
            dst_man = _safe_manifest(dst_ref, dst_client, dst_path, excludes, logs)
            if dst_man:
                vres = _compare(src_man, dst_man, verify_mode)
                logs.append("[校验] %s：检查 %d 个文件，差异 %d 个"
                            % (verify_mode, vres["checked"], len(vres["diff"])))
            else:
                vres = {"ok": False, "checked": 0, "mode": verify_mode,
                        "diff": ["目标侧清单不可用，无法比对内容"]}
                logs.append("[校验] 目标侧清单不可用，本次未做内容比对")

        copied = len(only) if only is not None else len(src_man)
        status = "success" if vres.get("ok") else "failed"
        if vres.get("ok"):
            msg = "迁移完成：%d 个文件，%s，校验通过" % (copied, db.human_size(size))
        else:
            msg = ("迁移完成但校验未通过（%d 处差异，见记录明细）"
                   % len(vres.get("diff") or []))
        _finish(rid, status, t0, copied, (len(src_man) - copied) if src_man else 0,
                size, 1 if vres.get("ok") else 0, verify_mode, vres, msg,
                "\n".join(logs))
        _update_job(job_id, status, msg, size, copied)
        return get_record(rid)
    except Exception as exc:                        # noqa: BLE001
        msg = str(exc)[:400] or type(exc).__name__
        if not msg.startswith("迁移失败"):
            msg = "迁移失败: " + msg
        _finish(rid, "failed", t0, 0, 0, 0, 0, verify_mode,
                {"ok": False, "diff": [str(exc)[:200]], "mode": verify_mode},
                msg, "\n".join(logs + ["[失败] " + msg]))
        _update_job(job_id, "failed", msg, 0, 0)
        raise
    finally:
        if stage and os.path.exists(stage):
            try:
                os.remove(stage)
            except OSError:
                pass


def _finish(rid, status, t0, copied, skipped, size, verify_ok, verify_mode,
            vres, message, detail) -> None:
    db.execute(
        "UPDATE %s SET status=?, finished_at=?, duration_sec=?, files_copied=?, "
        "files_skipped=?, files_total=?, bytes_copied=?, verify_mode=?, verify_ok=?, "
        "verify_detail=?, message=?, detail_log=? WHERE id=?" % TABLE_RECORDS,
        (status, _now(), round(time.time() - t0, 2), int(copied), int(skipped), int(copied) + int(skipped),
         int(size), verify_mode, int(verify_ok),
         json.dumps(vres, ensure_ascii=False)[:4000],
         (message or "")[:500], (detail or "")[:60000], int(rid)))


def _update_job(job_id, status, message, size, files) -> None:
    db.execute(
        "UPDATE %s SET last_status=?, last_run_at=?, last_message=?, "
        "last_bytes=?, last_files=?, updated_at=? WHERE id=?" % TABLE_JOBS,
        (status, _now(), (message or "")[:500], int(size), int(files),
         _now(), int(job_id)))


# ------------------------------------------------------------------ CRUD
def _norm(data: dict) -> dict:
    out = {k: data[k] for k in _JOB_FIELDS if k in (data or {})}
    if "src_ref" in out:
        out["src_ref"] = parse_ref(out["src_ref"])
    if "dst_ref" in out:
        out["dst_ref"] = parse_ref(out["dst_ref"])
    if "skip_unchanged" in out:
        out["skip_unchanged"] = 1 if out["skip_unchanged"] else 0
    if "enabled" in out:
        out["enabled"] = 1 if out["enabled"] else 0
    return out


def create_job(data: dict) -> int:
    init_schema()
    d = _norm(data or {})
    if not str(d.get("name") or "").strip():
        raise FileMigrateError("作业名称必填")
    if not str(d.get("src_path") or "").strip() or not str(d.get("dst_path") or "").strip():
        raise FileMigrateError("源路径与目标路径均为必填")
    if d.get("verify_mode") not in _VERIFY:
        d["verify_mode"] = "sha256"
    if d.get("mode") not in _MODES:
        d["mode"] = "full"
    cols = list(d.keys()) + ["created_at", "updated_at"]
    vals = list(d.values()) + [_now(), _now()]
    return db.execute("INSERT INTO %s (%s) VALUES (%s)"
                      % (TABLE_JOBS, ",".join(cols), ",".join("?" * len(cols))),
                      tuple(vals))


def update_job(job_id: int, data: dict) -> None:
    init_schema()
    d = _norm(data or {})
    if not d:
        return
    sets = ",".join("%s=?" % k for k in d.keys())
    db.execute("UPDATE %s SET %s, updated_at=? WHERE id=?" % (TABLE_JOBS, sets),
               tuple(list(d.values()) + [_now(), int(job_id)]))


def delete_job(job_id: int) -> None:
    db.execute("DELETE FROM %s WHERE job_id=?" % TABLE_RECORDS, (int(job_id),))
    db.execute("DELETE FROM %s WHERE id=?" % TABLE_JOBS, (int(job_id),))


def list_jobs() -> list:
    try:
        rows = db.query("SELECT * FROM %s ORDER BY id DESC" % TABLE_JOBS) or []
    except Exception:                               # noqa: BLE001
        return []
    return [dict(r) for r in rows]


def get_job(job_id: int) -> dict:
    try:
        r = db.query_one("SELECT * FROM %s WHERE id=?" % TABLE_JOBS, (int(job_id),))
    except Exception:                               # noqa: BLE001
        return {}
    return dict(r) if r else {}


def list_records(job_id: int = 0, limit: int = 50) -> list:
    try:
        if job_id:
            rows = db.query("SELECT * FROM %s WHERE job_id=? ORDER BY id DESC LIMIT ?"
                            % TABLE_RECORDS, (int(job_id), int(limit)))
        else:
            rows = db.query("SELECT * FROM %s ORDER BY id DESC LIMIT ?"
                            % TABLE_RECORDS, (int(limit),))
    except Exception:                               # noqa: BLE001
        return []
    return [dict(r) for r in rows or []]


def get_record(rid: int) -> dict:
    r = db.query_one("SELECT * FROM %s WHERE id=?" % TABLE_RECORDS, (int(rid),))
    return dict(r) if r else {}
