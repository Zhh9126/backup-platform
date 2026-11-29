# -*- coding: utf-8 -*-
"""平台侧 SFTP 递归打包（L3）契约回归

核心契约：**归档布局必须与远端 `tar -czf -` 严格一致**，否则快照键、
增量基准、恢复路径会全部错位。这里用内存假 SFTP 固化该布局。
"""
import io
import os
import stat
import sys
import tarfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.sftp_tree_tar import (  # noqa: E402
    SRC_KIND_DIR, SRC_KIND_FILE, is_excluded, sftp_tree_to_tar)


class _Attr:
    def __init__(self, name, mode, size=0, mtime=1700000000):
        self.filename = name
        self.st_mode = mode
        self.st_size = size
        self.st_mtime = mtime


class _Fh:
    def __init__(self, data):
        self._data = data
        self._pos = 0

    def read(self, n=-1):
        if n is None or n < 0:
            n = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def prefetch(self, *a):
        pass

    def set_pipelined(self, *a):
        pass

    def close(self):
        pass


class _FakeSftp:
    """内存文件树：{绝对路径: (kind, content|None, link)}"""

    def __init__(self, tree):
        self.tree = tree

    def get_channel(self):
        class _Ch:
            def settimeout(self, *a):
                pass
        return _Ch()

    def listdir_attr(self, path):
        path = path.rstrip("/") or "/"
        out = []
        for p, (kind, content, link) in self.tree.items():
            if os.path.dirname(p) != path:
                continue
            name = os.path.basename(p)
            if kind == "dir":
                out.append(_Attr(name, stat.S_IFDIR | 0o755))
            elif kind == "link":
                out.append(_Attr(name, stat.S_IFLNK | 0o777))
            else:
                out.append(_Attr(name, stat.S_IFREG | 0o644, len(content or b"")))
        return out

    def stat(self, path):
        item = self.tree.get(path.rstrip("/"))
        if item is None:
            raise IOError("no such file: %s" % path)
        kind, content, link = item
        if kind == "dir":
            return _Attr(os.path.basename(path), stat.S_IFDIR | 0o755)
        return _Attr(os.path.basename(path), stat.S_IFREG | 0o644,
                     len(content or b""))

    def open(self, path, mode="rb"):
        item = self.tree.get(path.rstrip("/"))
        if item is None:
            raise IOError("no such file: %s" % path)
        return _Fh(item[1] or b"")

    def readlink(self, path):
        return self.tree[path.rstrip("/")][2]

    def close(self):
        pass


class _Client:
    def __init__(self, sftp):
        self._sftp = sftp

    def open_sftp(self):
        return self._sftp


def _tree():
    return {
        "/src": ("dir", None, None),
        "/src/a.txt": ("file", b"hello", None),
        "/src/empty.dat": ("file", b"", None),
        "/src/sub": ("dir", None, None),
        "/src/sub/b.bin": ("file", b"\x00\x01\x02" * 1000, None),
        "/src/sub/skip.log": ("file", b"nope", None),
        "/src/link": ("link", None, "/etc/hostname"),
    }


def _build(entries, excludes=None, compress=True):
    buf = io.BytesIO()
    st = sftp_tree_to_tar(_Client(_FakeSftp(_tree())), entries,
                          sink=buf, excludes=excludes, compress=compress)
    return buf.getvalue(), st


def test_single_source_layout_matches_remote_tar():
    """单源目录：成员名与 `tar -C <dir> .` 一致（``./rel``）。"""
    data, st = _build([{"path": "/src", "kind": SRC_KIND_DIR, "prefix": ""}],
                      excludes=["*.log"])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        names = sorted(tf.getnames())
    assert "." in names
    assert "./a.txt" in names
    assert "./empty.dat" in names
    assert "./sub" in names or "./sub/" in names
    assert "./sub/b.bin" in names
    assert "./link" in names
    assert not any(n.endswith("skip.log") for n in names), "排除规则未生效"
    assert st["files"] == 3 and st["symlinks"] == 1 and st["skipped"] >= 1


def test_multi_source_layout_uses_absolute_prefix():
    """多源：`tar -C / <prefix>`，成员名带去掉首个 / 的前缀，互不覆盖。"""
    tree = _tree()
    tree["/other"] = ("dir", None, None)
    tree["/other/x.txt"] = ("file", b"x", None)
    buf = io.BytesIO()
    sftp_tree_to_tar(_Client(_FakeSftp(tree)),
                     [{"path": "/src", "kind": SRC_KIND_DIR, "prefix": "src"},
                      {"path": "/other", "kind": SRC_KIND_DIR, "prefix": "other"}],
                     sink=buf, compress=False)
    with tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r:*") as tf:
        names = sorted(tf.getnames())
    assert "src/a.txt" in names
    assert "other/x.txt" in names


def test_single_file_source_member_is_basename():
    """单源文件：`tar -C <parent> <name>`，成员名就是文件名本身。"""
    data, st = _build([{"path": "/src/a.txt", "kind": SRC_KIND_FILE,
                        "prefix": ""}], compress=False)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        names = tf.getnames()
        assert names == ["a.txt"]
        assert tf.extractfile("a.txt").read() == b"hello"
    assert st["files"] == 1 and st["bytes"] == 5


def test_content_roundtrip_binary_and_empty():
    """二进制内容逐字节一致；空文件 size=0 也能正确入归档。"""
    data, _st = _build([{"path": "/src", "kind": SRC_KIND_DIR, "prefix": ""}],
                       compress=False)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        assert tf.extractfile("./sub/b.bin").read() == b"\x00\x01\x02" * 1000
        assert tf.extractfile("./empty.dat").read() == b""


def test_symlink_stored_as_link_not_content():
    data, _st = _build([{"path": "/src", "kind": SRC_KIND_DIR, "prefix": ""}])
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        ti = tf.getmember("./link")
    assert ti.issym() and ti.linkname == "/etc/hostname"


@pytest.mark.parametrize("pattern,rel,arcname,expected", [
    ("proc", "proc/1/stat", "./proc/1/stat", True),
    ("./proc", "proc/1/stat", "./proc/1/stat", True),
    ("*.log", "a/b.log", "./a/b.log", True),
    ("*.log", "a/b.txt", "./a/b.txt", False),
    ("node_modules", "x/node_modules/y.js", "./x/node_modules/y.js", True),
    ("/var/tmp", "var/tmp/x", "./var/tmp/x", True),
    ("", "a.txt", "./a.txt", False),
])
def test_is_excluded(pattern, rel, arcname, expected):
    assert is_excluded(rel, arcname, [pattern] if pattern else []) is expected


def test_gzip_vs_plain_by_flag():
    """compress=False 产出裸 tar；True 产出 gzip 流（与后缀约定一致）。"""
    plain, _ = _build([{"path": "/src", "kind": SRC_KIND_DIR, "prefix": ""}],
                      compress=False)
    gz, _ = _build([{"path": "/src", "kind": SRC_KIND_DIR, "prefix": ""}],
                   compress=True)
    assert not plain.startswith(b"\x1f\x8b")
    assert gz.startswith(b"\x1f\x8b")
    with tarfile.open(fileobj=io.BytesIO(gz), mode="r:*") as tf:
        assert "./a.txt" in tf.getnames()
