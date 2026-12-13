# -*- coding: utf-8 -*-
"""卷级持续保护「同卷串行」回归（2026-12-03 现场）。

现象：周期线程正在跑整卷捕获（大卷几十分钟），用户点「立即抓点」，
异步线程去抢同一把锁，白等 600s 后抛「该卷正在捕获中」→ 整条记录判 **失败**。

修好后语义必须是：
1. 撞锁**立即**返回（不等待、不白等 10 分钟）；
2. 抛专用 CaptureBusy，带"上一轮跑了多久"的可读提示；
3. 周期线程撞锁 → 本轮跳过，不计失败、不把卷状态刷成 error。
"""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import config
import core.volume_cdp as vc


def test_lock_wait_defaults_to_zero():
    """默认不等待：撞锁即跳过。"""
    assert float(config.VCDP_LOCK_WAIT_SEC) == 0.0


def test_capture_once_skips_immediately_when_busy(monkeypatch):
    monkeypatch.setattr(vc, "get_volume", lambda vid: {
        "id": vid, "capture_mode": "cdc", "source": "/dev/vdb", "name": "数据卷"})
    started, release = threading.Event(), threading.Event()

    def _slow(vol, progress_cb=None):
        started.set()
        release.wait(5)
        return {"ok": True, "seq": 1}

    monkeypatch.setattr(vc, "_capture_locked", _slow)
    holder = threading.Thread(target=lambda: vc.capture_once(7, wait=0, where="周期捕获"))
    holder.start()
    try:
        assert started.wait(3), "首轮捕获未启动"
        t0 = time.time()
        with pytest.raises(vc.CaptureBusy) as ei:
            vc.capture_once(7, wait=0, where="手动抓点")
        cost = time.time() - t0
        assert cost < 1.0, "撞锁必须立即返回，不能白等（实测 %.2fs）" % cost
        assert "上一轮" in str(ei.value)
        assert ei.value.hint
    finally:
        release.set()
        holder.join(5)


def test_capture_busy_is_runtime_error():
    """CaptureBusy 仍是 RuntimeError 子类：老代码 except Exception 行为不变。"""
    assert issubclass(vc.CaptureBusy, RuntimeError)


def test_capture_async_rejects_when_cycle_running(monkeypatch):
    """周期线程正在捕获时，「立即抓点」应立即被拒（不起线程去撞锁）。"""
    monkeypatch.setattr(vc, "get_volume", lambda vid: {
        "id": vid, "capture_mode": "cdc", "source": "/dev/vdb", "name": "数据卷"})
    with vc._LOCK:
        vc._CAPTURING[9] = int(time.time())
    try:
        res = vc.capture_async(9)
        assert res.get("accepted") is False
        assert "正在捕获中" in res.get("message", "")
    finally:
        with vc._LOCK:
            vc._CAPTURING.pop(9, None)
