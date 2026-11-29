# -*- coding: utf-8 -*-
"""按「客户端主机」的并发限制（2026-11-27 客户端资源紧张优化）。

背景：全局并发上限（缺省 2）只保证平台不同时跑太多备份，但**同一台小磁盘
客户机**上仍会同时跑 2 个整库备份，各自往暂存目录写一份完整产物——这是
客户现场 ENOSPC / 生产被拖垮的实际触发方式。

覆盖：
- 同 host_key 串行（默认每主机 1 个）；
- 不同 host_key 可并行；
- 平台本机（无 host_key）不受此限制；
- ``_host_group_key`` 的分组口径（纳管主机 / 任务级 SSH 凭据 / 本机）。
"""
import json
import threading
import time

import config
import core.scheduler as scheduler


def _ctrl(monkeypatch, global_limit=4, host_limit=1):
    monkeypatch.setattr(config, "MAX_CONCURRENT_BACKUPS", global_limit)
    monkeypatch.setattr(scheduler.db, "get_system_config",
                        lambda k, d=None: host_limit if k == "max_concurrent_per_host" else d)
    return scheduler._ConcurrencyController()


def test_same_host_is_serialised(monkeypatch):
    c = _ctrl(monkeypatch, global_limit=4, host_limit=1)
    first = c.acquire("ssh:7")
    got = threading.Event()

    def worker():
        permit = c.acquire("ssh:7")
        got.set()
        c.release(permit)

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert not got.wait(0.15), "同主机第二个备份必须等待"
        c.release(first)
        assert got.wait(2), "释放后应立刻放行"
    finally:
        c.release(first)
        t.join(3)


def test_different_hosts_run_in_parallel(monkeypatch):
    c = _ctrl(monkeypatch, global_limit=4, host_limit=1)
    a = c.acquire("ssh:1")
    b = c.acquire("ssh:2")            # 不同主机：不阻塞
    assert len(c._permits) == 2
    c.release(a)
    c.release(b)
    assert c.snapshot()["hosts"] == {}


def test_local_tasks_are_not_host_limited(monkeypatch):
    c = _ctrl(monkeypatch, global_limit=4, host_limit=1)
    a = c.acquire("")                  # 平台本机：不参与 per-host 限制
    b = c.acquire("")
    assert len(c._permits) == 2
    c.release(a)
    c.release(b)


def test_host_limit_zero_disables_gate(monkeypatch):
    c = _ctrl(monkeypatch, global_limit=4, host_limit=0)
    a = c.acquire("ssh:9")
    b = c.acquire("ssh:9")
    assert len(c._permits) == 2
    c.release(a)
    c.release(b)


def test_global_limit_still_applies(monkeypatch):
    c = _ctrl(monkeypatch, global_limit=1, host_limit=4)
    first = c.acquire("ssh:1")
    got = threading.Event()

    def worker():
        permit = c.acquire("ssh:2")
        got.set()
        c.release(permit)

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert not got.wait(0.15), "全局上限 1 时不同主机也要排队"
        c.release(first)
        assert got.wait(2)
    finally:
        c.release(first)
        t.join(3)


def test_host_group_key_variants():
    assert scheduler._host_group_key({"ssh_host_id": 7}) == "ssh:7"
    cred = json.dumps({"ssh_cred": {"hostname": "10.0.0.9"}})
    assert scheduler._host_group_key({"extra_options": cred}) == "cred:10.0.0.9"
    assert scheduler._host_group_key({"host": "10.0.0.8"}) == "host:10.0.0.8"
    # 平台本机不分组（避免同机多实例被串行化）
    for task in ({"host": "127.0.0.1"}, {"host": "localhost"}, {}, {"host": ""}):
        assert scheduler._host_group_key(task) == ""


def test_acquire_is_released_on_exception_paths(monkeypatch):
    """release 必须能清掉主机计数，否则该主机永久排队（死锁）。"""
    c = _ctrl(monkeypatch, global_limit=4, host_limit=1)
    permit = c.acquire("ssh:3")
    c.release(permit)
    c.release(permit)                  # 重复释放不能把计数减成负数
    assert c.snapshot()["hosts"] == {}
    again = c.acquire("ssh:3")
    assert again is not None
    c.release(again)
    time.sleep(0)
