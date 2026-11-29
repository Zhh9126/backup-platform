# -*- coding: utf-8 -*-
"""流式直采的**块级断点续传**状态（2026-11-27）。

为什么需要
----------
流式直采（远端命令 stdout → 平台 → 切块入池）一旦中途断连，旧实现只能整趟
重传。对几十 GB 的目录备份这意味着几个小时白跑。

续传的正确粒度是**块边界**，不是字节：
- 池里已经落了 N 个块，最后一个块的结束位置 = ``offset``；
- 重放时让远端从 ``offset`` 继续输出（``tail -c +offset+1``）；
- FastCDC 每块起点都会把滚动哈希重置为 0，所以从块边界续切得到的块序列
  与一次性切块**逐块等价**（快照可正常恢复）。

因此流式续传必须传**未压缩的裸流**（tar / pg_dump 原始输出）：gzip/zstd 流
从中间截断即损坏，无法 tail。压缩交给去重仓库按块做。

本模块只负责状态的持久化与校验（跨任务、跨运行、跨进程重启）：
``save/load/clear`` + 源指纹 ``source_fingerprint``。

安全边界（务必保留）
--------------------
续传的前提是"远端重放出的字节流与上次同源"。若源在中断期间被改动，tail 之后
拼接的是另一份内容 → 产物损坏。这里用「远端命令指纹 + 源路径/大小/最新 mtime
指纹 + TTL」三重约束，调用方在续传成功后还应做产物结构校验（tar 可解包）。
"""
import hashlib
import json
import os
import time

import config

try:                      # POSIX 文件锁（Windows 降级为不加跨进程锁）
    import fcntl as _fcntl
except Exception:         # pragma: no cover
    _fcntl = None

_TTL_SEC = 24 * 3600        # 断点状态有效期（超时不再复用，避免陈旧源指纹误导）


def _state_dir(task: dict) -> str:
    root = getattr(config, "BACKUP_ROOT", "") or "/tmp"
    db_type = str((task or {}).get("db_type") or "misc")
    tid = (task or {}).get("id") or 0
    name = str((task or {}).get("name") or "task")[:40]
    name = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in name)
    d = os.path.join(root, db_type, "%s_%s" % (tid, name))
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = os.path.join(root, "stream_resume")
        os.makedirs(d, exist_ok=True)
    return d


def state_path(task: dict, kind: str) -> str:
    return os.path.join(_state_dir(task), ".stream_resume_%s.json" % (kind or "full"))


def source_fingerprint(parts) -> str:
    """源指纹：把「源路径 + 远端命令」拼起来做 sha256，用于判定能否续传。"""
    if isinstance(parts, (list, tuple)):
        raw = "\u0000".join(str(p) for p in parts)
    else:
        raw = str(parts or "")
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]


def load(task: dict, kind: str, fingerprint: str = "") -> dict:
    """读取可用的断点状态；指纹不符 / 过期 / 损坏一律返回 {}。"""
    p = state_path(task, kind)
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        return {}
    if not isinstance(st, dict):
        return {}
    if fingerprint and st.get("fingerprint") and st["fingerprint"] != fingerprint:
        return {}
    age = time.time() - float(st.get("saved_at") or 0)
    if age > _TTL_SEC:
        return {}
    if int(st.get("offset") or 0) <= 0 or not st.get("snap_id"):
        return {}
    return st


def save(task: dict, kind: str, *, snap_id: str, offset: int, object_key: str = "",
         fingerprint: str = "", extra: dict = None) -> str:
    """原子写入断点状态（offset = 已入库的最后一个块的结束位置）。"""
    p = state_path(task, kind)
    payload = {
        "task_id": (task or {}).get("id"),
        "snap_id": snap_id,
        "object_key": object_key,
        "offset": int(offset),
        "fingerprint": fingerprint,
        "saved_at": time.time(),
        "saved_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if extra:
        payload.update(extra)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, p)
    return p


class StreamBusyError(RuntimeError):
    """同一任务的流式传输已在进行中（防止并发运行互相覆盖断点 → 数据错乱）。"""


def run_lock(task: dict, kind: str = "full"):
    """任务级**流式传输互斥**（跨进程 flock，非阻塞）。

    为什么必须要：断点状态按 (task_id, kind) 命名，同任务被连点两次或调度重叠
    时，两个运行会互相读写同一份 offset —— 后启动的一方会拿前者的块边界去续
    传自己的流，拼出来的快照内容错误（静默丢数据）。这里用独占锁让第二个运行
    直接失败并给出可行动提示，而不是默默产出坏备份。
    """
    path = state_path(task, kind).replace(".json", ".lock")

    class _Ctx:
        def __init__(self, p):
            self.p = p
            self.fh = None

        def __enter__(self):
            try:
                self.fh = open(self.p, "a+b")
            except Exception:
                self.fh = None
                return self
            if _fcntl is None:
                return self
            try:
                _fcntl.flock(self.fh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except Exception:
                try:
                    self.fh.close()
                except Exception:
                    pass
                self.fh = None
                raise StreamBusyError(
                    "同一任务已有流式传输在运行（断点状态被占用）。请等待当前"
                    "备份结束，或先「停止」再重新发起，避免并发续传拼出错误数据")
            return self

        def __exit__(self, *exc):
            try:
                if self.fh is not None:
                    if _fcntl is not None:
                        _fcntl.flock(self.fh.fileno(), _fcntl.LOCK_UN)
                    self.fh.close()
            except Exception:
                pass
            return False

    return _Ctx(path)


def clear(task: dict, kind: str) -> None:
    try:
        os.unlink(state_path(task, kind))
    except OSError:
        pass
