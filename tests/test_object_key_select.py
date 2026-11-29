# -*- coding: utf-8 -*-
"""对象存储颗粒恢复：按 key 前缀 / glob 选择（多级 key 场景）。

之前只支持**精确 key 集合**（`restore_keys` 里必须写全），现场想恢复
"某个目录整棵子树"时只能把每个 key 都列出来。现在与文件通道统一：
精确 / 目录前缀 / glob 三种写法，且命中目录时自动包含其下所有对象。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core.engines.object_storage import ObjectStorageEngine  # noqa: E402

sel = staticmethod(ObjectStorageEngine._key_selected)


def test_exact_and_prefix_and_glob():
    assert sel("a/b/c/d.txt", ["a/b/c/d.txt"]) is True
    assert sel("a/b/c/d.txt", ["a/b"]) is True            # 目录前缀 → 整棵子树
    assert sel("a/b/c/d.txt", ["a/b/c"]) is True
    assert sel("报告/2026/11月/x.txt", ["报告/*/11月"]) is True
    assert sel("报告/2026/11月/x.txt", ["报告/*/11月/*.txt"]) is True
    assert sel("a/b/e.txt", ["a/b/c"]) is False
    assert sel("x/y/z.txt", ["a/b"]) is False


def test_prefix_like_not_selected():
    """前缀相似不能误选（a/b 不能命中 a/bc）。"""
    assert sel("a/bc/d.txt", ["a/b"]) is False
    assert sel("a/b-other/x.txt", ["a/b"]) is False


def test_root_slash_and_spaces_normalized():
    assert sel("/a/b/c.txt", ["a/b"]) is True
    assert sel("a/b/c.txt", [" a/b "]) is True


def test_empty_key_rejected():
    assert sel("", ["a"]) is False
    assert sel("/", ["a"]) is False


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


def test_key_to_fs_path_keeps_cn_layers():
    """恢复到文件树用原始 key：中文与多级层级必须原样保留。"""
    from core.objectstore import providers as osp

    assert osp.key_to_fs_path("报告/2026/11月/x.txt") == "报告/2026/11月/x.txt"
    assert osp.key_to_fs_path("a/b/c/d.txt") == "a/b/c/d.txt"
    # 防穿越
    assert osp.key_to_fs_path("../../etc/passwd") == "etc/passwd"
    assert not osp.key_to_fs_path("/abs/path").startswith("/")
    # 版本对象加后缀，避免同 key 多版本互相覆盖
    assert "@" in osp.key_to_fs_path("a/b.txt", "v123")
