# -*- coding: utf-8 -*-
"""FastCDC 切块「实现层加速」等价性保护。

2026-11-27 把 ``cut_points`` 从「while + 逐字节下标 + 64 位累加器」改为
「bytes 切片 + 小整数截断累加器」后，实测吞吐 4.2 → 7.9 MB/s（~1.9x）。
加速的前提是**块边界一个字节都不能变**——否则历史快照引用的块序列失效、
跨轮去重率下降。本文件用旧的 64 位实现作 oracle 逐块比对。
"""
import hashlib
import os
import random

import pytest

from core.fastcdc import GEAR, MASK64, cut_points, _mask_for, iter_file_chunks


def _reference_cut_points(data, min_size, avg_size, max_size):
    """改造前的实现（64 位累加器 + 逐字节下标），作为等价性 oracle。"""
    n = len(data)
    if n <= 0:
        return []
    min_size = max(64, int(min_size))
    avg_size = max(min_size, int(avg_size))
    max_size = max(avg_size, int(max_size))
    if n <= min_size:
        return [(0, n)]

    mask_s = _mask_for(avg_size, 2)
    mask_l = _mask_for(avg_size, 0)
    normal = min(avg_size, max_size)

    out = []
    pos = 0
    while pos < n:
        remain = n - pos
        if remain <= min_size:
            out.append((pos, remain))
            break
        end = min(pos + max_size, n)
        mid = min(pos + normal, end)
        cut = end
        h = 0
        i = pos + min_size
        while i < mid:
            h = ((h << 1) + GEAR[data[i]]) & MASK64
            if (h & mask_s) == 0:
                cut = i + 1
                break
            i += 1
        if cut == end:
            while i < end:
                h = ((h << 1) + GEAR[data[i]]) & MASK64
                if (h & mask_l) == 0:
                    cut = i + 1
                    break
                i += 1
        out.append((pos, cut - pos))
        pos = cut
    return out


def _samples():
    rnd = random.Random(20261127)
    cases = {
        "empty": b"",
        "one_byte": b"A",
        "tiny": b"abc" * 100,
        "zeros_1mb": b"\x00" * (1024 * 1024),
        "text_3mb": (b"INSERT INTO t VALUES (1,'x');\n" * 120000)[: 3 * 1024 * 1024],
        "random_2mb": bytes(rnd.getrandbits(8) for _ in range(2 * 1024 * 1024)),
        "utf8_1mb": ("中文内容-订单-甲\n" * 80000).encode("utf-8")[: 1024 * 1024],
    }
    return cases


PARAM_SETS = [
    (256 * 1024, 512 * 1024, 2 * 1024 * 1024),        # 去重仓库实际参数
    (64 * 1024, 128 * 1024, 512 * 1024),              # 小产物
    (2 * 1024 * 1024, 8 * 1024 * 1024, 32 * 1024 * 1024),  # 默认大参数
    (64, 128, 512),                                   # 极小参数（边界压力）
    (4096, 4096, 4096),                               # min == avg == max
]


@pytest.mark.parametrize("name", list(_samples().keys()))
@pytest.mark.parametrize("params", PARAM_SETS)
def test_boundaries_identical_to_reference(name, params):
    data = _samples()[name]
    got = cut_points(data, *params)
    want = _reference_cut_points(data, *params)
    assert got == want, "%s %s 边界漂移：%r != %r" % (name, params, got[:5], want[:5])
    # 切块必须完整覆盖输入且首尾相接
    assert sum(ln for _, ln in got) == len(data)
    pos = 0
    for off, ln in got:
        assert off == pos
        assert ln > 0
        pos += ln


def test_real_dump_boundaries_stable(tmp_path):
    """真实 mysqldump 产物：新实现与 oracle 逐块一致，且块指纹集合不变。"""
    src = "/root/e2e/dedupopt/real_v2.sql"
    if not os.path.isfile(src):
        pytest.skip("真实产物样本不存在（仅开发机 E2E 现场有）")
    data = open(src, "rb").read()
    params = (256 * 1024, 512 * 1024, 2 * 1024 * 1024)
    got = cut_points(data, *params)
    assert got == _reference_cut_points(data, *params)
    assert len(got) >= 2
    fps = {hashlib.sha256(data[o:o + ln]).hexdigest() for o, ln in got}
    assert len(fps) == len(got)


def test_stream_chunks_match_in_memory():
    """流式分块（iter_file_chunks）与内存分块边界一致（不受加速影响）。"""
    data = (b"row-%d;payload-payload-payload\n" % 1) * 0
    buf = bytearray()
    for i in range(60000):
        buf += b"row-%d;payload-payload-payload\n" % i
    data = bytes(buf)
    params = dict(min_size=64 * 1024, avg_size=128 * 1024, max_size=512 * 1024)
    import io
    stream = [(off, blk) for off, blk in iter_file_chunks(io.BytesIO(data), **params)]
    mem = cut_points(data, params["min_size"], params["avg_size"], params["max_size"])
    assert [(o, len(b)) for o, b in stream] == mem
    assert b"".join(b for _, b in stream) == data
