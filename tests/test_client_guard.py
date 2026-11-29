# -*- coding: utf-8 -*-
"""客户端（受保护主机）资源上限契约（2026-11-28）。

用户要求：备份插件不能把客户端 CPU/内存吃满。本模块负责生成「限制 shell
及其子进程」的命令前缀，并给出插件线程/并发上限。

真机已验证（171/170）：
    bash -lc "<prefix> echo NI=$(ps -o ni= -p $$) VSZ=$(ulimit -v)"
    → NI=19  VSZ_KB=262144（限制真实生效，对照为 NI 空 / unlimited）
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
_TMP = os.path.join(_ROOT, "build", "test-client-guard")
os.makedirs(_TMP, exist_ok=True)
os.environ.setdefault("META_DB_PATH", os.path.join(_TMP, "meta.db"))
os.environ.setdefault("BACKUP_ROOT", _TMP)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import client_guard as cg  # noqa: E402


def test_defaults_are_safe():
    """默认不设硬限（内存/CPU 由现场按实例规模开），优先级限制永远生效。"""
    cfg = cg.get_config({})
    assert cfg["mem_limit_mb"] == 0 and cfg["cpu_quota_pct"] == 0
    assert cfg["nice"] == 19 and cfg["io_class"] == "idle"
    assert cfg["max_parallel"] >= 1 and cfg["compress_threads"] >= 1


def test_prefix_contains_mem_and_priority():
    p = cg.build_prefix({"mem_limit_mb": 256, "cpu_quota_pct": 30,
                         "io_class": "idle", "nice": 19,
                         "max_parallel": 2, "compress_threads": 2})
    assert "ulimit -v 262144" in p
    assert "cpulimit -l 30" in p
    assert "ionice -c 3" in p and "renice 19" in p
    # 必须作用于 $$（shell 自身），子进程继承；不能用 nice cmd 前缀
    assert "-p $$" in p


def test_prefix_empty_when_only_disabled():
    """io_class=none 且无 CPU/内存上限时，仍要有 renice（兜底降优先级）。"""
    p = cg.build_prefix({"mem_limit_mb": 0, "cpu_quota_pct": 0,
                         "io_class": "none", "nice": 10,
                         "max_parallel": 2, "compress_threads": 2})
    assert "renice 10" in p
    assert "ulimit" not in p and "cpulimit" not in p and "ionice" not in p


def test_task_extra_overrides_global():
    db.set_system_config("client_mem_limit_mb", "512")
    db.set_system_config("client_compress_threads", "4")
    task = {"extra_options": '{"client_mem_limit_mb": 128, "client_max_parallel": 1}'}
    cfg = cg.get_config(task)
    assert cfg["mem_limit_mb"] == 128          # 任务覆盖全局
    assert cfg["compress_threads"] == 4        # 未覆盖则用全局
    assert cfg["max_parallel"] == 1


def test_bad_values_clamped():
    cfg = cg.get_config({"extra_options": '{"client_cpu_quota_pct": 500, '
                                          '"client_nice": 99, '
                                          '"client_io_class": "bogus", '
                                          '"client_max_parallel": 0}'})
    assert cfg["cpu_quota_pct"] <= 100
    assert cfg["nice"] <= 19
    assert cfg["io_class"] == "idle"
    assert cfg["max_parallel"] >= 1


def test_remote_dump_uses_client_guard():
    """唯一收口：remote_dump._remote_nice_prefix 必须走 client_guard。"""
    src = open(os.path.join(_ROOT, "core/remote_dump.py"), encoding="utf-8").read()
    i = src.find("def _remote_nice_prefix")
    seg = src[i:i + 1400]
    assert "client_guard" in seg and "build_prefix" in seg


def test_plugin_threads_and_parallel_capped():
    """xtrabackup 压缩线程与引擎并行度必须受客户端上限约束。"""
    src = open(os.path.join(_ROOT, "core/engines/mysql.py"), encoding="utf-8").read()
    assert "client_guard" in src
    assert 'compress-threads=4' not in src      # 不能再写死 4
    assert 'f"--compress-threads={max(1, min(_cth, 16))}"' in src
    assert "cap = int(_cgp.current()" in src


def test_api_route_exists():
    src = open(os.path.join(_ROOT, "api/source_guard.py"), encoding="utf-8").read()
    assert "/client-guard/config" in src
