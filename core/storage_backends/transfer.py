# -*- coding: utf-8 -*-
"""对象存储大数据量传输：流式、分块断点续传、网络重试。

为什么需要（2026-11-27 实测暴露的三个硬伤）：
1. 下载用 ``response.read()`` 把整个对象读进内存——恢复一个 10GB 视频会吃掉
   10GB 内存，等于"大文件根本恢复不了"；
2. 上传失败即整包重传——1TB 传了 90% 断一次，回到 0；
3. 没有任何重试——对象存储/网络抖动一次就判失败。

本模块只依赖 minio SDK（已在 requirements，离线包自带），不引入新依赖：
- 上传：≤ part_size 走单次流式 PUT；更大走 S3 multipart，**每块成功即落状态**，
  中断后按状态 + 服务端 list_parts 双重对账，只补缺失块；
- 下载：Range 续传到 ``.part`` 文件，断点从本地已落盘字节续；
- 重试：可重试错误（超时/连接重置/5xx/SlowDown）指数退避，认证/404 立即失败。

诚实边界：单对象上限受 S3 multipart 约束（10000 × 单块，实际 ≥ 50TB），
超出如实报错；状态文件损坏时自动丢弃并重新开始（不静默续传错内容）。
"""
import hashlib
import json
import math
import os
import random
import time

DEFAULT_PART_SIZE = 32 * 1024 * 1024          # 32MB：内存可控 + 重传损失小
MIN_PART_SIZE = 5 * 1024 * 1024               # S3 非末块最小 5MB
MAX_PART_SIZE = 5 * 1024 * 1024 * 1024        # S3 单块上限 5GB
MAX_PARTS = 10000                             # S3 分块数上限
DOWNLOAD_CHUNK = 8 * 1024 * 1024              # 下载流式缓冲

_RETRYABLE = ("timeout", "timed out", "connection", "reset by peer", "broken pipe",
              "temporarily", "slowdown", "requesttimeout", "internalerror",
              "serviceunavailable", "eof occurred", "max retries", "network",
              "unreachable", " 500", " 502", " 503", " 504", "read error",
              "incompleteread", "protocolerror")
_FATAL = ("access denied", "accessdenied", "invalidaccesskeyid", "signaturedoesnotmatch",
          "nosuchbucket", "nosuchkey", "invalidargument", "forbidden", " 403", " 404")


def is_retryable(exc: Exception) -> bool:
    """可重试判定：网络/5xx 重试，认证/对象不存在立即失败（重试无意义）。"""
    text = ("%s %s" % (type(exc).__name__, exc)).lower()
    if any(f in text for f in _FATAL):
        return False
    return any(r in text for r in _RETRYABLE)


class RetryPolicy:
    """指数退避 + 抖动；只对可重试错误生效，且每次都回调（进度可观测）。"""

    def __init__(self, attempts: int = 5, base_delay: float = 2.0,
                 max_delay: float = 60.0):
        self.attempts = max(1, int(attempts))
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.last_attempts = 0

    def run(self, fn, what: str = "操作", logger=None, on_retry=None):
        last = None
        for i in range(1, self.attempts + 1):
            self.last_attempts = i
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001
                last = exc
                if i >= self.attempts or not is_retryable(exc):
                    raise
                delay = min(self.max_delay,
                            self.base_delay * (2 ** (i - 1)))
                delay += random.uniform(0, delay * 0.2)
                if logger:
                    logger.warning("[transfer] %s 第 %d/%d 次失败，%.1fs 后重试: %s",
                                   what, i, self.attempts, delay,
                                   str(exc)[:160])
                if on_retry:
                    try:
                        on_retry(i, exc, delay)
                    except Exception:  # noqa: BLE001
                        pass
                time.sleep(delay)
        raise last                                    # pragma: no cover


def _state_dir() -> str:
    try:
        import config
        root = getattr(config, "BACKUP_ROOT", "") or "/tmp"
    except Exception:
        root = "/tmp"
    d = os.path.join(root, ".transfer_state")
    os.makedirs(d, exist_ok=True)
    return d


def _state_path(prefix: str, bucket: str, key: str) -> str:
    h = hashlib.sha1(("%s|%s|%s" % (prefix, bucket, key)).encode()).hexdigest()[:24]
    return os.path.join(_state_dir(), "%s_%s.json" % (prefix, h))


def _load_state(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) and st.get("upload_id") else None
    except Exception:
        return None


def _save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def pick_part_size(size: int, part_size: int = None) -> int:
    """按对象大小选块大小：保证分块数不超 S3 上限。"""
    want = int(part_size or DEFAULT_PART_SIZE)
    want = max(MIN_PART_SIZE, min(want, MAX_PART_SIZE))
    if size and size / want > MAX_PARTS:
        want = int(math.ceil(size / float(MAX_PARTS)))
    return max(MIN_PART_SIZE, min(want, MAX_PART_SIZE))


def upload_file(client, bucket: str, key: str, file_path: str,
                part_size: int = None, retry: RetryPolicy = None,
                logger=None, state_dir: str = None,
                metadata: dict = None) -> dict:
    """上传文件（流式 + multipart 断点续传 + 重试）。

    返回 {ok, mode, size, bytes_sent, parts_reused, attempts}。失败抛异常
    （调用方据此返回 False 并保留状态供下一轮续传）。
    """
    from minio.datatypes import Part
    retry = retry or RetryPolicy()
    size = os.path.getsize(file_path)
    psize = pick_part_size(size, part_size)
    meta = metadata if isinstance(metadata, dict) else None

    # 小文件：单次流式 PUT（服务端自动处理，不留状态）
    if size <= psize:
        def _put():
            with open(file_path, "rb") as f:
                client.put_object(bucket, key, f, length=size, part_size=psize,
                                  metadata=meta)
        retry.run(_put, what="上传 %s" % key, logger=logger)
        return {"ok": True, "mode": "single", "size": size,
                "bytes_sent": size, "parts_reused": 0,
                "attempts": retry.last_attempts}

    base_dir = state_dir or _state_dir()
    st_file = _state_path("up", bucket, key)
    mtime = int(os.path.getmtime(file_path))
    state = _load_state(st_file)
    if state and (int(state.get("size") or -1) != size
                  or int(state.get("mtime") or -1) != mtime
                  or int(state.get("part_size") or 0) != psize):
        # 文件变了：上个会话的分块内容已无效，作废重来（不静默续错误内容）
        try:
            client._abort_multipart_upload(bucket, key, state["upload_id"])
        except Exception:  # noqa: BLE001
            pass
        state = None
    if not state:
        _headers = {}
        for k, v in (meta or {}).items():
            _headers["x-amz-meta-%s" % k] = str(v)
        upload_id = retry.run(
            lambda: client._create_multipart_upload(bucket, key, _headers),
            what="初始化分块上传 %s" % key, logger=logger)
        state = {"upload_id": upload_id, "part_size": psize, "size": size,
                 "mtime": mtime, "parts": {}}
        _save_state(st_file, state)
        if logger:
            logger.info("[transfer] %s 开始分块上传：%.1f MB / 块 %.0f MB",
                        key, size / 1048576.0, psize / 1048576.0)

    upload_id = state["upload_id"]
    # 服务端已存在的分块（上次状态没落盘 / 进程被杀时以服务端为准）
    server_parts = {}
    try:
        marker = None
        while True:
            res = client._list_parts(bucket, key, upload_id,
                                     max_parts=1000,
                                     part_number_marker=marker)
            for p in (res.parts or []):
                server_parts[int(p.part_number)] = p.etag
            if not getattr(res, "is_truncated", False):
                break
            marker = getattr(res, "next_part_number_marker", None)
            if not marker:
                break
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.warning("[transfer] 列服务端分块失败（按本地状态续传）: %s", exc)

    total = int(math.ceil(size / float(psize)))
    reused = 0
    sent = 0
    for n in range(1, total + 1):
        if n in server_parts:
            state["parts"][str(n)] = server_parts[n]
            reused += 1
            continue
        offset = (n - 1) * psize
        length = min(psize, size - offset)

        def _part(n=n, offset=offset, length=length):
            with open(file_path, "rb") as f:
                f.seek(offset)
                data = f.read(length)
            return client._upload_part(bucket, key, data, {}, upload_id, n)

        etag = retry.run(_part, what="上传分块 %s 第 %d 块" % (key, n), logger=logger)
        state["parts"][str(n)] = etag
        _save_state(st_file, state)               # 每块落状态 → 崩溃可续
        sent += length

    parts = [Part(part_number=int(n), etag=e)
             for n, e in sorted(state["parts"].items(), key=lambda kv: int(kv[0]))]
    retry.run(lambda: client._complete_multipart_upload(bucket, key, upload_id, parts),
              what="合并分块 %s" % key, logger=logger)
    try:
        os.unlink(st_file)
    except OSError:
        pass
    if logger:
        logger.info("[transfer] %s 分块上传完成：%d 块（复用 %d 块，本次传 %.1f MB）",
                    key, total, reused, sent / 1048576.0)
    return {"ok": True, "mode": "multipart", "size": size, "bytes_sent": sent,
            "parts_reused": reused, "parts": total,
            "attempts": retry.last_attempts}


def download_file(client, bucket: str, key: str, dest_path: str,
                  retry: RetryPolicy = None, logger=None,
                  chunk_size: int = DOWNLOAD_CHUNK) -> dict:
    """下载对象到本地（流式 + Range 断点续传 + 重试）。

    内存占用恒定为 ``chunk_size``，与对象大小无关；中断后从 ``.part``
    已落盘字节续传，不重下已收部分。
    """
    retry = retry or RetryPolicy()
    d = os.path.dirname(dest_path)
    if d:
        os.makedirs(d, exist_ok=True)
    part = dest_path + ".part"

    stat = retry.run(lambda: client.stat_object(bucket, key),
                     what="读取对象信息 %s" % key, logger=logger)
    size = int(getattr(stat, "size", 0) or 0)
    resumed_from = os.path.getsize(part) if os.path.exists(part) else 0
    if resumed_from > size:                     # 本地残片比对象还大：不可信，重下
        os.unlink(part)
        resumed_from = 0

    def _pull():
        offset = os.path.getsize(part) if os.path.exists(part) else 0
        if offset >= size:
            return offset
        resp = client.get_object(bucket, key, offset=offset)
        try:
            with open(part, "ab") as f:
                while True:
                    buf = resp.read(chunk_size)
                    if not buf:
                        break
                    f.write(buf)
                f.flush()
                os.fsync(f.fileno())
        finally:
            try:
                resp.close()
                resp.release_conn()
            except Exception:  # noqa: BLE001
                pass
        return os.path.getsize(part)

    got = retry.run(_pull, what="下载 %s" % key, logger=logger)
    if got != size:
        raise IOError("下载不完整：期望 %d 字节，实得 %d 字节（保留 .part 供续传）"
                      % (size, got))
    os.replace(part, dest_path)
    if logger:
        logger.info("[transfer] %s 下载完成：%.1f MB（续传起点 %d 字节）",
                    key, size / 1048576.0, resumed_from)
    return {"ok": True, "size": size, "resumed_from": resumed_from,
            "attempts": retry.last_attempts}


def pending_uploads(limit: int = 50) -> list:
    """列出未完成的分块上传会话（运维可见"哪些传了一半"）。"""
    out = []
    d = _state_dir()
    for name in sorted(os.listdir(d)):
        if not name.startswith("up_") or not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                st = json.load(f)
            out.append({"state_file": name,
                        "upload_id": st.get("upload_id"),
                        "size": st.get("size"),
                        "parts_done": len(st.get("parts") or {})})
        except Exception:
            continue
        if len(out) >= limit:
            break
    return out
