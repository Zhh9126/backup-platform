# -*- coding: utf-8 -*-
"""客户端（受保护主机）资源上限 —— 防止备份插件把生产机 CPU / 内存吃满。

背景（2026-11-28 用户反馈）：备份时客户端 CPU<5%、内存<5% 是正常态，
但插件（xtrabackup / pg_dump / tar / dexp / RMAN 等）在数据量大、压缩线程
多、并发高时可能吃满 CPU/内存，把生产业务拖垮。只靠 nice/ionice 是
「降优先级」，不是「设上限」——业务空闲时备份照样能占满；必须有硬上限。

三条独立手段，按客户端实际可用性自动降级（都用目标机自带能力，零安装）：

  a) **内存硬上限**：`ulimit -v <KB>`（对 shell 及子进程生效，插件无法突破）；
  b) **CPU 上限**：`cpulimit -l N -p $$`（若目标机装了 cpulimit）；
  c) **优先级下限**：`ionice -c 3` + `renice 19`（兜底，永远可用）。

配置（系统设置全局值 + 任务 extra_options 同名键覆盖）：
  client_cpu_quota_pct   0=不限（仅降优先级），>0 需要 cpulimit
  client_mem_limit_mb    0=不限；建议给「实例 RSS × 2~3」，太小会让插件 OOM
  client_io_class        idle（默认）/ best-effort / none
  client_nice            CPU 优先级（0-19，默认 19）
  client_max_parallel    引擎并行度上限（xtrabackup --parallel 等）
  client_compress_threads 压缩线程上限（默认 2，原实现写死 4）

诚实边界：
- `ulimit -v` 限制的是**虚拟地址空间**，对预留大地址空间的运行时（JVM 等）
  可能过早 OOM，所以默认 0（不限），由现场按实例规模给值；
- `cpulimit` 不是所有发行版自带，缺失时 CPU 只有优先级保护（如实标注）；
- 这些限制作用于**我们发起的备份/恢复命令及其子进程**，不影响业务进程。
"""
import contextvars
import logging
import os

import core.db as db

logger = logging.getLogger(__name__)

# 当前任务生效的配置（scheduler 在备份/恢复前设置，命令前缀读取它）。
_CFG_CV = contextvars.ContextVar("client_guard_cfg", default=None)


def set_context(cfg: dict):
    return _CFG_CV.set(dict(cfg or {}))


def reset_context(token) -> None:
    try:
        _CFG_CV.reset(token)
    except Exception:  # noqa: BLE001
        pass


def current() -> dict:
    """当前上下文配置；未设置则现读全局（不含任务覆盖）。"""
    cfg = _CFG_CV.get()
    return cfg if cfg else get_config()

DEFAULTS = {
    "client_cpu_quota_pct": 0,
    "client_mem_limit_mb": 0,
    "client_io_class": "idle",
    "client_nice": 19,
    "client_max_parallel": 2,
    "client_compress_threads": 2,
}

_TRUE = ("1", "true", "yes", "on")


def _as_int(value, default=0, lo=0, hi=1 << 30) -> int:
    try:
        n = int(float(str(value).strip() or default))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _task_extra(task) -> dict:
    extra = (task or {}).get("extra_options") or {}
    if isinstance(extra, str):
        try:
            import json
            extra = json.loads(extra)
        except Exception:  # noqa: BLE001
            extra = {}
    return extra if isinstance(extra, dict) else {}


def get_config(task=None) -> dict:
    """全局默认 → 任务覆盖。

    只读取 system_config 里存在的键；读失败按默认值（不影响备份）。
    """
    out = {}
    for key, default in DEFAULTS.items():
        raw = None
        try:
            raw = db.get_system_config(key)
        except Exception:  # noqa: BLE001
            raw = None
        out[key] = default if raw in (None, "") else raw
    extra = _task_extra(task)
    for key in DEFAULTS:
        if key in extra and str(extra.get(key) or "").strip() != "":
            out[key] = extra.get(key)
    cfg = {
        "cpu_quota_pct": _as_int(out.get("client_cpu_quota_pct"), 0, 0, 100),
        "mem_limit_mb": _as_int(out.get("client_mem_limit_mb"), 0, 0, 1 << 20),
        "io_class": str(out.get("client_io_class") or "idle").strip().lower(),
        "nice": _as_int(out.get("client_nice"), 19, 0, 19),
        "max_parallel": _as_int(out.get("client_max_parallel"), 2, 1, 32),
        "compress_threads": _as_int(out.get("client_compress_threads"), 2, 1, 32),
    }
    if cfg["io_class"] not in ("idle", "best-effort", "none"):
        cfg["io_class"] = "idle"
    return cfg


def set_config(data: dict) -> dict:
    """保存全局配置（越界值在 get_config 里夹取，这里只做类型收敛）。"""
    for key in DEFAULTS:
        if key not in (data or {}):
            continue
        val = data.get(key)
        if isinstance(val, bool):
            val = 1 if val else 0
        db.set_system_config(key, str(val if val is not None else "").strip())
    return get_config()


_IO_CLASS_ARG = {"idle": "3", "best-effort": "2"}


def build_prefix(cfg: dict = None) -> str:
    """生成「限制当前 shell 及其子进程」的 shell 前缀（可安全拼接在命令前）。

    为什么对 `$$` 而非 `nice cmd`（沿用 2026-11-27 教训）：远端 shell 常以
    `set -o pipefail; export ...; cmd` 开头，拼 `nice` 会变成 `nice set ...`
    直接报错。对 shell 自身设限制后，子进程**继承**优先级与 rlimit。
    """
    c = cfg or current()
    parts = []
    # a) 内存硬上限（ulimit 被子进程继承，插件无法突破）
    if c.get("mem_limit_mb"):
        kb = int(c["mem_limit_mb"]) * 1024
        parts.append("ulimit -v %d >/dev/null 2>&1" % kb)
    # b) CPU 上限（cpulimit 缺失时静默跳过，仅保留优先级）
    if c.get("cpu_quota_pct"):
        q = int(c["cpu_quota_pct"])
        parts.append(
            "if command -v cpulimit >/dev/null 2>&1; then "
            "cpulimit -l %d -p $$ -b >/dev/null 2>&1 || true; fi" % q)
    # c) 优先级（永远执行；离子进程继承）
    io = _IO_CLASS_ARG.get(str(c.get("io_class") or "idle"))
    if io:
        parts.append("command -v ionice >/dev/null 2>&1 && "
                     "ionice -c %s -p $$ >/dev/null 2>&1 || true" % io)
    parts.append("renice %d -p $$ >/dev/null 2>&1 || true"
                 % int(c.get("nice", 19)))
    return "{ " + "; ".join(parts) + "; } 2>/dev/null; " if parts else ""


def describe(cfg: dict = None) -> str:
    """人话摘要，用于备份消息里如实告知客户端的限制情况。"""
    c = cfg or current()
    bits = []
    if c.get("mem_limit_mb"):
        bits.append("内存上限 %d MB" % c["mem_limit_mb"])
    if c.get("cpu_quota_pct"):
        bits.append("CPU 上限 %d%%（需 cpulimit）" % c["cpu_quota_pct"])
    if str(c.get("io_class")) != "none":
        bits.append("IO 优先级 %s" % c["io_class"])
    bits.append("CPU nice %d" % int(c.get("nice", 19)))
    return "、".join(bits)
