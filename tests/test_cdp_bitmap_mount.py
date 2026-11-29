# -*- coding: utf-8 -*-
"""CDP 元数据位图 + 挂载式即时恢复（2026-11-29）。

真机（平台本机 root，`e2e_cdp_bitmap_mount_1129.py`）**8/8**：
64MB ext4 镜像 → 捕获点1(v1) → 改成 v2 → 捕获点2 → 位图 2 块/435 字节 →
**挂载点1 读到 v1、挂载点2 读到 v2-changed、只读挂载拒绝写入**。

本测试锁可离线验证的部分：位图结构（从 `chunks[]` 读取）、位图回读与自动生成、
参数校验与失败时的如实回报。
"""
import json
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="cdpbm_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

import config  # noqa: E402

config.BACKUP_ROOT = os.environ["BACKUP_ROOT"]
config.META_DB_PATH = os.environ["META_DB_PATH"]

from core import chunk_store, volume_cdp  # noqa: E402


def _make_cdp_volume(payloads):
    """造一个 CDP 卷 + 若干恢复点（用真实 chunk_store 入库）。"""
    img = os.path.join(_TMP, "vol.img")
    with open(img, "wb") as f:      # register 要求卷路径已存在
        f.write(b"\0" * 512)
    vol = volume_cdp.register("UT-CDP", img, interval_sec=5, keep_points=10)
    vid = vol["id"]
    points = []
    for i, data in enumerate(payloads, 1):
        with open(img, "wb") as f:
            f.write(data)
        res = chunk_store.store_file(img, store_root=volume_cdp._store_root(
            volume_cdp.get_volume(vid)))
        mid = res["manifest_id"]
        db.execute(
            "INSERT INTO volume_cdp_points(volume_id,seq,manifest_id,"
            "captured_at,changed_blocks,new_blocks,reused_blocks,size_bytes)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (vid, i, mid, db.now_iso(), 1, 0, 0, len(data)))
        row = db.query_one(
            "SELECT * FROM volume_cdp_points WHERE volume_id=? AND seq=?",
            (vid, i))
        points.append(dict(row))
    return vid, points


def test_bitmap_reads_chunks_and_reports():
    vid, pts = _make_cdp_volume([b"A" * 8192, b"A" * 4096 + b"B" * 4096])
    res = volume_cdp.build_point_bitmap(vid, point_id=pts[0]["id"])
    assert res["ok"], res
    assert res["blocks"] > 0, "位图块数不能为 0（manifest 键是 chunks[]）"
    assert res["bitmap_bytes"] > 0
    bm = volume_cdp.read_point_bitmap(vid, point_id=pts[0]["id"])
    assert bm["point_id"] == pts[0]["id"]
    assert len(bm["blocks"]) == bm["total"] > 0
    # 每项是 [idx, fp, size] 三元组
    idx, fp, size = bm["blocks"][0]
    assert isinstance(idx, int) and size > 0
    assert bm.get("source_size") == 8192
    volume_cdp.delete_volume(vid)


def test_bitmap_autobuild_on_read():
    vid, pts = _make_cdp_volume([b"C" * 4096])
    bm = volume_cdp.read_point_bitmap(vid, point_id=pts[0]["id"])
    assert bm.get("blocks"), "首次读取应自动生成位图"
    volume_cdp.delete_volume(vid)


def test_bitmap_unknown_point_raises():
    vid, _pts = _make_cdp_volume([b"D" * 4096])
    try:
        volume_cdp.build_point_bitmap(vid, point_id=99999)
        assert False, "不存在的恢复点应报错"
    except ValueError:
        pass
    volume_cdp.delete_volume(vid)


def test_mount_requires_existing_volume():
    try:
        volume_cdp.mount_point(999999, point_id=1)
        assert False
    except ValueError:
        pass


def test_mount_fails_honestly_without_loop():
    """loop 设备不可用时必须如实返回 ok=False，而不是假装挂上。"""
    vid, pts = _make_cdp_volume([b"E" * 4096])
    res = volume_cdp.mount_point(vid, point_id=pts[0]["id"])
    # 本环境（pytest 非 root 或镜像非文件系统）通常失败；成功时只校验结构
    if res.get("ok"):
        assert res.get("mount_dir") and res.get("loop_dev")
        volume_cdp.unmount_point(res["mount_dir"], res.get("loop_dev"))
    else:
        assert res.get("message"), "失败必须给出原因"
        assert ("losetup" in res["message"] or "mount" in res["message"]
                or "还原" in res["message"])
    volume_cdp.delete_volume(vid)


def test_unmount_is_idempotent():
    res = volume_cdp.unmount_point(os.path.join(_TMP, "not_mounted_dir"))
    assert res.get("ok") is True
