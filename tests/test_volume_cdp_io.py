# -*- coding: utf-8 -*-
"""IO 级卷级 CDP（dm-thin 快照 + thin_delta）回归。

真机链路由 /root/e2e/stageI_io_cdp.py 覆盖（需 root + LVM），本文件锁住
不依赖真机的部分，避免回归：

* `thin_delta` 的真实输出是 **XML**（`<different begin= length=/>`），
  解析必须能合并相邻区间，也要兼容旧版文本行；
* 增量块文件是「8 字节大端块号 + chunk 数据」，回放顺序必须严格按块号写入，
  且缺文件时要如实报错（不能静默丢块）；
* `probe_thin` 对不可用路径必须给出可执行的原因，而不是抛异常。
"""
import os
import struct
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from core import volume_cdp_io as io  # noqa: E402

CHUNK = 64


def _write_delta(path, items):
    """items: [(block_no, bytes)]"""
    with open(path, "wb") as f:
        for no, data in items:
            f.write(struct.pack(">Q", no))
            f.write(data)


def test_parse_delta_xml_merges_adjacent_ranges():
    xml = ('<superblock uuid="" time="4" transaction="6">'
           '<diff left="3" right="4">'
           '<different begin="16" length="2"/>'
           '<different begin="18" length="1"/>'
           '<different begin="40" length="1"/>'
           '</diff></superblock>')
    assert io.parse_delta_xml(xml) == [(16, 19), (40, 41)]


def test_parse_delta_xml_accepts_legacy_text():
    text = "16 18 changed\n20 21 changed\n18 20 same\n"
    assert io.parse_delta_xml(text) == [(16, 18), (20, 21)]


def test_parse_delta_xml_empty():
    assert io.parse_delta_xml("") == []
    assert io.parse_delta_xml("<superblock><diff left=\"1\" right=\"2\"/>"
                              "</superblock>") == []


def test_apply_deltas_replays_blocks(tmp_path):
    base = str(tmp_path / "base.raw")
    data = bytearray(b"\x00" * (CHUNK * 4))
    with open(base, "wb") as f:
        f.write(data)
    d1 = str(tmp_path / "d1.blocks")
    d2 = str(tmp_path / "d2.blocks")
    _write_delta(d1, [(1, b"A" * CHUNK)])
    _write_delta(d2, [(1, b"B" * CHUNK), (3, b"C" * CHUNK)])
    target = str(tmp_path / "out.raw")
    applied, err = io.apply_deltas(base, [d1, d2], target, CHUNK)
    assert err == ""
    assert applied == 3
    with open(target, "rb") as f:
        got = f.read()
    assert got[0:CHUNK] == b"\x00" * CHUNK          # 未改动块保持基线
    assert got[CHUNK:2 * CHUNK] == b"B" * CHUNK     # 后写的增量覆盖先写的
    assert got[3 * CHUNK:4 * CHUNK] == b"C" * CHUNK


def test_apply_deltas_missing_file_is_reported(tmp_path):
    base = str(tmp_path / "base.raw")
    with open(base, "wb") as f:
        f.write(b"\x00" * CHUNK)
    target = str(tmp_path / "out.raw")
    applied, err = io.apply_deltas(base, [str(tmp_path / "nope.blocks")],
                                   target, CHUNK)
    assert applied == 0
    assert "增量文件缺失" in err


def test_probe_thin_reports_reason_for_unusable_path():
    p = io.probe_thin("", "/dev/does-not-exist-aidbm")
    assert p["ok"] is False
    assert p["reason"]


def test_register_rejects_bad_capture_mode(tmp_path):
    from core import volume_cdp
    img = tmp_path / "vol.img"
    img.write_bytes(b"\x00" * 4096)
    volume_cdp._ensure_table()
    with pytest.raises(ValueError):
        volume_cdp.register("bad-mode", str(img), capture_mode="bogus")


def test_io_interval_min_is_one():
    """IO 级模式周期下限必须是 1s（CDC 是 5s）。"""
    assert io.MIN_INTERVAL == 1
    from core import volume_cdp
    assert volume_cdp.MIN_INTERVAL == 5


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
