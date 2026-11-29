# -*- coding: utf-8 -*-
"""Windows → Linux 跨 OS 恢复（信创迁移，2026-11-28）。

真机验证：用平台里**真实的 Windows 备份集**（`os_backup_records#28`，
源 `C:\\Windows\\System32\\drivers\\etc`，6 个文件）：
- 本机（平台是 Linux）：6 个文件落到目标目录，映射 `./hosts → hosts`；
- 远端 Linux（171）：`engine=win2linux(remote)`，6 个文件 / 24339 字节落到
  `/tmp/w2l_171`，`hosts` 仍是 CRLF（内容不改，只改路径）。

本测试锁四类硬差异：盘符、反斜杠、Windows 非法字符、大小写撞名；以及
目录穿越防护与非普通文件跳过。
"""
import io
import json
import os
import sys
import tarfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = os.path.join(_ROOT, "build", "test-win2linux")
os.makedirs(_TMP, exist_ok=True)
sys.path.insert(0, _ROOT)
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ.setdefault("META_DB_PATH", os.path.join(_TMP, "meta.db"))
os.environ.setdefault("BACKUP_ROOT", _TMP)

from core import win2linux as w  # noqa: E402


def test_drive_and_backslash():
    assert w.sanitize_relpath("C:\\Windows\\System32\\drivers\\etc\\hosts") == \
        "C/Windows/System32/drivers/etc/hosts"
    assert w.sanitize_relpath("/C:/Users/张三/x.txt") == "C/Users/张三/x.txt"
    assert w.sanitize_relpath("C:\\x\\y", {"strip_drive": True}) == "x/y"


def test_illegal_chars_replaced():
    # Windows 允许、Linux 麻烦的字符必须替换，否则跨平台工具链接连踩坑
    assert w.sanitize_relpath("D:\\data\\a:b?.log") == "D/data/a_b_.log"
    assert w.sanitize_relpath("D:\\x\\a*b\"c<d>e|f.txt") == "D/x/a_b_c_d_e_f.txt"


def test_trailing_space_and_dot_and_dotdot():
    assert w.sanitize_relpath("C:\\a \\b.") == "C/a/b"
    # 目录穿越必须被清掉（映射后再由 realpath 兜底）
    assert ".." not in w.sanitize_relpath("C:\\..\\..\\etc\\passwd").split("/")


def test_case_conflict_gets_suffix():
    """大小写撞名（Windows 不区分、Linux 区分）不能静默覆盖。"""
    used = {}
    a, r1 = w._unique(_TMP, "C/dup/README.TXT", used)
    b, r2 = w._unique(_TMP, "C/dup/readme.txt", used)
    assert a == "C/dup/README.TXT" and r1 is False
    assert b != a and r2 is True and "~1" in b, b


def _make_win_tar(path):
    """造一个含 Windows 风格成员的 tar。"""
    with tarfile.open(path, "w") as tar:
        def add(name, data=b"x"):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
        add("C:\\data\\a.txt", b"aaa")
        add("C:\\data\\sub\\b.txt", b"bbb")
        add("C:\\data\\a:b?.log", b"log")
        add("C:\\DUP\\README.TXT", b"upper")
        add("C:\\DUP\\readme.txt", b"lower")


def test_extract_cross_os_end_to_end():
    pkg = os.path.join(_TMP, "win.tar")
    _make_win_tar(pkg)
    dest = os.path.join(_TMP, "out")
    res = w.extract_cross_os(pkg, dest)
    assert res["ok"], res
    got = sorted(os.path.relpath(os.path.join(r, f), dest)
                 for r, _d, fs in os.walk(dest) for f in fs)
    assert "C/data/a.txt" in got
    assert "C/data/sub/b.txt" in got
    assert "C/data/a_b_.log" in got, got          # 非法字符已替换
    assert res["files"] == 5
    # 大小写撞名：两个都在，其中一个被加了 ~1
    dup = [g for g in got if g.lower().startswith("c/dup/")]
    assert len(dup) == 2, dup
    assert any("~1" in d for d in dup), dup
    assert res["renamed"] >= 1
    assert res["mappings"], "应记录路径改写样例"


def test_extract_skips_symlinks():
    pkg = os.path.join(_TMP, "win2.tar")
    with tarfile.open(pkg, "w") as tar:
        ti = tarfile.TarInfo("C:\\link")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "C:\\target"
        tar.addfile(ti)
        ti2 = tarfile.TarInfo("C:\\real.txt")
        ti2.size = 2
        tar.addfile(ti2, io.BytesIO(b"ok"))
    dest = os.path.join(_TMP, "out2")
    res = w.extract_cross_os(pkg, dest)
    assert res["files"] == 1 and res["skipped"] >= 1


def test_normalize_manifest_and_cross_os_flag():
    man = {"source_root": "C:\\Windows\\System32\\drivers\\etc",
           "platform": "windows",
           "files": [{"path": "C:\\Windows\\System32\\drivers\\etc\\hosts",
                      "size_bytes": 10}]}
    out = w.normalize_manifest(man)
    assert out["linux_root"] == "C/Windows/System32/drivers/etc"
    assert out["files"][0]["rel"] == "C/Windows/System32/drivers/etc/hosts"
    assert w.is_cross_os("windows", "linux") is True
    assert w.is_cross_os("windows", "windows") is False
    assert w.is_cross_os("linux", "linux") is False


def test_os_backup_cross_os_entry_local():
    """os_backup.restore_win_to_linux 本机通道（不碰 SSH）。"""
    from core import os_backup
    pkg = os.path.join(_TMP, "win3.tar")
    _make_win_tar(pkg)
    dest = os.path.join(_TMP, "out3")
    res = os_backup.restore_win_to_linux(pkg, dest)
    assert res["status"] == "success" and res["engine"] == "win2linux"
    assert res["file_count"] == 5
    assert res["platform"] == "windows→linux"
