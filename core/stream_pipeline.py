# -*- coding: utf-8 -*-
"""统一流式直采管道：远端命令 stdout ──SSH──► 平台切块 ──► 去重池（2026-11-27）

为什么需要这一层
----------------
``core/stream_pool.py`` 解决的是「传输的同时切块入库」，但它仍要求调用方先把
数据落到一个本地文件（``_ssh_exec_pipe_to_file(out_path=...)``）。对
「被备份主机资源紧张 + 数据量大」的现场，这会多占一份平台磁盘；对
「全实例逐库 tar」这类通道，甚至直接把整包读进内存（``_ssh_exec_pipe``）。

本模块把三者收敛成一条通道：

    远端命令 stdout ──SSH──► 平台内存（有界队列） ──FastCDC──► 块仓库

**平台不落任何中间大文件**，被备份主机也不落（由各引擎的命令形态保证：
tar cf - / mysqldump stdout / xtrabackup --stream 等）。

能力边界（必须如实告知调用方）
------------------------------
- 需要任务开启 ``extra_options.stream_to_pool`` 且存在启用中的 dedup 池，
  否则抛 ``StreamUnavailable``，调用方回退到「落本地 + 可选 tee」的旧通道。
- 纯流式模式**不支持断点续传**：没有本地文件就没有续传基准，断链只能整趟
  重传。需要续传的大产物请继续用 ``_ssh_exec_pipe_to_file(out_path=...)``
  （它支持块级 ``append_from`` 续传）。
- 崩溃/断链时 ``PoolTee.abort()`` 会让本次快照作废，绝不产出半份快照。
"""
import logging

from core import stream_pool


class StreamUnavailable(RuntimeError):
    """当前任务/负载不具备「零本地落盘直采」条件（未开启或没有可用去重池）。

    调用方应捕获它并回退到旧通道（落本地文件，必要时 tee 入池），
    而不是把它当作备份失败——这是能力缺失，不是故障。
    """


def stream_available(task: dict, extra: dict):
    """只做配置层判断（不建连、不建池）：返回 ``(ok, reason)``。"""
    if not stream_pool.stream_enabled(extra):
        return False, ("任务未开启「流式直采入去重池」"
                       "（extra_options.stream_to_pool）")
    backend, _name, _tid = stream_pool.resolve_pool_target(
        task, extra, logging.getLogger(__name__))
    if backend is None:
        return False, ("没有可用的去重池（存储管理里需存在启用中的"
                       "「内容寻址去重仓库」目标）")
    return True, ""


def stream_cmd_to_pool(client, cmd: str, *, task: dict, extra: dict,
                       key_hint: str, logger=None, timeout: int = 0,
                       idle_timeout: int = 0, rate_kbps: int = 0,
                       label: str = "", input_data: bytes = None) -> dict:
    """执行远端命令，把 stdout **边收边切块**写入去重池，平台零中间文件。

    参数与 ``_ssh_exec_pipe_to_file`` 对齐（timeout/idle_timeout/rate_kbps/
    input_data/label 语义相同），只是没有 ``out_path``。

    返回 dict：
      ``rc``        远端命令退出码
      ``bytes``     实际接收字节数
      ``cost``      耗时（秒）
      ``sha256``    本次字节流的摘要（用于与池内快照对账；断链重传时为整趟值）
      ``snapshot``  ``DedupRepo`` 提交的快照元信息
      ``pool_copy`` 可直接写进 ``backup_records.remote_copies`` 的条目

    失败语义：
      - 配置不足 → ``StreamUnavailable``（调用方回退旧通道）
      - 远端 rc != 0 / 传输异常 → 先 ``tee.abort()`` 作废快照再抛原异常，
        绝不留下「半份快照被当成备份成功」
    """
    logger = logger or logging.getLogger(__name__)
    ok, reason = stream_available(task, extra)
    if not ok:
        raise StreamUnavailable(reason)

    from core.engines.file import _ssh_exec_pipe_to_file

    tee, pool_name = stream_pool.pool_tee_for_task(
        task, extra, key_hint, logger)
    if tee is None:
        raise StreamUnavailable("去重池初始化失败（详见平台日志）")

    try:
        r = _ssh_exec_pipe_to_file(
            client, cmd, None, timeout=timeout, idle_timeout=idle_timeout,
            input_data=input_data, label=(label or key_hint),
            rate_kbps=rate_kbps, tee_writer=tee)
    except BaseException:
        # _ssh_exec_pipe_to_file 内部已 abort，这里只保证不吞异常
        raise

    rc = int(r.get("rc") or 0)
    if rc != 0:
        try:
            tee.abort(RuntimeError("remote rc=%s" % rc))
        except Exception:
            pass
        raise RuntimeError(
            "%s 远端命令失败(rc=%s)：%s" % (
                label or key_hint, rc,
                str(r.get("err") or "").strip()[-800:]))

    snap = tee.finish()
    copy = stream_pool.snapshot_pool_copy(tee, r.get("sha256") or "")
    logger.info(
        "[stream-pipeline] %s 直采完成：%s → 池「%s」（新块 %s），平台零中间文件",
        label or key_hint,
        _human(r.get("written")), pool_name or "?", _human(
            (copy or {}).get("new_bytes")))
    return {
        "rc": rc,
        "bytes": int(r.get("written") or 0),
        "cost": r.get("cost"),
        "sha256": r.get("sha256") or "",
        "snapshot": snap or {},
        "pool_copy": copy,
    }


def _human(n) -> str:
    try:
        n = int(n or 0)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0
    return "%d B" % n
