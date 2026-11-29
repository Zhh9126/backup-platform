# -*- coding: utf-8 -*-
"""卷级持续保护（core/volume_cdp.py）单元回归。

锁住四条容易静默退化的行为：
1. 参数夹取：周期下限 5s、保留点下限 2（`0 or 48` 曾把 0 当"未填"）。
2. 变化块口径：取 diff_manifests 的 only_in_b；首点=整卷。
3. 卷正在被写入时**必须退化**为稳定副本入库（否则挂载中的镜像永远抓不到点）。
4. 同卷捕获串行（后台线程与手动抓点并发会算出同一个 seq）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import volume_cdp  # noqa: E402


@pytest.fixture()
def vol(tmp_path, monkeypatch):
    monkeypatch.setenv("META_DB_PATH", str(tmp_path / "meta.db"))
    from core import db as _db
    _db.init_schema()
    volume_cdp._ensure_table()
    img = tmp_path / "v.img"
    img.write_bytes(b"A" * 4096)
    v = volume_cdp.register("t", str(img), interval_sec=5, keep_points=3,
                            store_root=str(tmp_path / "store"))
    yield v, tmp_path
    volume_cdp.stop_all()
    for row in volume_cdp.list_volumes():
        volume_cdp.delete_volume(int(row["id"]))


def test_register_clamps_interval_and_keep(vol):
    _v, tmp = vol
    img = tmp / "v.img"
    v = volume_cdp.register("c", str(img), interval_sec=0, keep_points=0,
                            store_root=str(tmp / "store"))
    assert int(v["interval_sec"]) == volume_cdp.MIN_INTERVAL
    assert int(v["keep_points"]) == volume_cdp.MIN_KEEP


def test_register_rejects_non_volume(tmp_path):
    with pytest.raises(ValueError):
        volume_cdp.register("x", str(tmp_path / "missing.img"))
    with pytest.raises(ValueError):
        volume_cdp.register("x", str(tmp_path))


def test_changed_blocks_uses_only_in_b(vol):
    v, _tmp = vol
    vid = int(v["id"])
    p1 = volume_cdp.capture_once(vid)
    assert p1["changed_blocks"] == p1["new_blocks"] > 0     # 首点 = 整卷
    p2 = volume_cdp.capture_once(vid)                        # 内容未变
    assert p2["changed_blocks"] == 0
    assert p2["reused_blocks"] > 0                           # 内容寻址复用


def test_busy_volume_falls_back_to_stable_copy(vol, monkeypatch):
    """卷在写入时 chunk_store 会拒绝发布清单；必须回退稳定副本而不是失败。"""
    v, _tmp = vol
    vid = int(v["id"])
    real = volume_cdp.chunk_store.store_file
    calls = {"n": 0}

    def flaky(path, store_root="", **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("入库期间源文件发生变化，清单未发布")
        return real(path, store_root=store_root, **kw)

    monkeypatch.setattr(volume_cdp.chunk_store, "store_file", flaky)
    res = volume_cdp.capture_once(vid)
    assert res["ok"] is True
    assert "稳定副本" in (res["note"] or "")
    assert calls["n"] == 2
    pt = volume_cdp.list_points(vid)[0]
    assert "稳定副本" in (pt.get("message") or "")


def test_capture_is_serial_per_volume(vol, monkeypatch):
    v, _tmp = vol
    vid = int(v["id"])
    monkeypatch.setattr(volume_cdp, "CAP_LOCK_TIMEOUT", 0)
    lock = volume_cdp._cap_lock(vid)
    assert lock.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError):
            volume_cdp.capture_once(vid)
    finally:
        lock.release()
    # 释放后必须能正常捕获（不能留下永久占用）
    assert volume_cdp.capture_once(vid)["ok"] is True


def test_restore_time_semantics(vol):
    v, tmp = vol
    vid = int(v["id"])
    p1 = volume_cdp.capture_once(vid)
    p2 = volume_cdp.capture_once(vid)
    out = tmp / "restore.img"
    r = volume_cdp.restore_point(vid, point_id=p1["point_id"], target_path=str(out))
    assert r["sha256_match"] is True and r["seq"] == p1["seq"]
    # 早于所有恢复点 → 回退最早一个（而不是报错）
    r = volume_cdp.restore_point(vid, at="2000-01-01 00:00:00", target_path=str(out))
    assert r["seq"] == 1
    # 默认取最新
    assert volume_cdp.restore_point(vid, target_path=str(out))["seq"] == p2["seq"]


def test_restore_raises_for_missing_point(vol):
    v, _tmp = vol
    with pytest.raises(ValueError):
        volume_cdp.restore_point(int(v["id"]))       # 还没抓过点


def test_resume_all_restarts_running_volumes(vol, monkeypatch):
    v, _tmp = vol
    vid = int(v["id"])
    from core import db as _db
    _db.execute("UPDATE volume_cdp_volumes SET status='running' WHERE id=?", (vid,))
    started = []
    monkeypatch.setattr(volume_cdp, "start",
                        lambda x: started.append(int(x)) or {"ok": True})
    out = volume_cdp.resume_all()
    assert int(vid) in out["resumed"] and int(vid) in started
