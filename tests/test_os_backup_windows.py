# -*- coding: utf-8 -*-
"""操作系统备份的 Windows 通道（cmd + 系统自带 tar.exe）回归。

背景（2026-11-27 现场）：Windows Server 已通过 SSH 纳管成功，OS 备份却报
``远程 OS 归档失败: 'bash' ...``（GBK 乱码）。根因是命令按 Linux 组装
（``bash -lc``）而 Windows OpenSSH 的默认 shell 是 cmd.exe；另外产物成员名
是 ``./x`` 而非 ``files/x``，清单/恢复口径不一致。

本文件只测纯函数与归档解析，不需要真实 Windows 主机；真机验证见
/root/e2e/e2e_os_backup_windows_1127.py。
"""
import io
import json
import os
import sys
import tarfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import os_backup  # noqa: E402


# --------------------------------------------------------------------- #
# 主机平台判定 / 路径语义
# --------------------------------------------------------------------- #
def test_host_is_windows_by_os_type():
    assert os_backup._host_is_windows({"os_type": "windows"})
    assert os_backup._host_is_windows({"os_type": "Windows"})
    assert not os_backup._host_is_windows({"os_type": "linux"})


def test_win_source_accepts_drive_and_unc():
    assert os_backup._win_source("C:\\") == "C:\\"
    assert os_backup._win_source("D:/data") == "D:\\data"
    assert os_backup._win_source("\\\\nas\\share") == "\\\\nas\\share"


def test_win_source_rejects_posix_and_relative():
    for bad in ("/", "/var/www", "data", ""):
        try:
            os_backup._win_source(bad)
        except ValueError:
            continue
        raise AssertionError("应拒绝非 Windows 路径: %r" % bad)


def test_win_tar_dir_avoids_trailing_backslash():
    # `-C "C:\"` 会被引号解析吃成 `C:"`，必须补 `.`
    assert os_backup._win_tar_dir("C:\\") == "C:\\."
    assert os_backup._win_tar_dir("D:\\data") == "D:\\data"


def test_win_quote_strips_embedded_quotes():
    assert os_backup._win_quote('C:\\a b') == '"C:\\a b"'
    assert os_backup._win_quote('C:\\a"b') == '"C:\\ab"'


# --------------------------------------------------------------------- #
# 成员名归一（Windows tar.exe 产出 ./x）
# --------------------------------------------------------------------- #
def test_norm_member_strips_dot_prefixes():
    assert os_backup._norm_member("./Windows/System32/drivers/etc/hosts") == \
        "Windows/System32/drivers/etc/hosts"
    assert os_backup._norm_member(".\\a\\b") == "a/b"
    assert os_backup._norm_member("files/a/b") == "files/a/b"


def test_safe_rel_accepts_normalized_windows_members():
    assert os_backup._safe_rel("./Windows/a.txt") == "Windows/a.txt"
    for bad in ("../etc/passwd", "/etc/passwd", "./../x"):
        try:
            os_backup._safe_rel(bad)
        except ValueError:
            continue
        raise AssertionError("应拒绝越界路径: %r" % bad)


def _tar_with_dot_members(path, members):
    with tarfile.open(path, "w") as tf:
        for name, body in members:
            raw = body.encode("utf-8")
            info = tarfile.TarInfo(name=name)
            info.size = len(raw)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(raw))


def test_archive_manifest_reads_windows_member_names(tmp_path):
    """Windows 归档（./ 前缀、无 files/）必须能生成清单。

    Windows 远端归档没有平台自带的 manifest.json，因此同名的用户文件不能被
    当成「平台清单」丢弃（只有带 files/ 前缀的自有格式才跳过它）。
    """
    p = str(tmp_path / "win.tar")
    _tar_with_dot_members(p, [("./Windows/hosts", "127.0.0.1 localhost\n"),
                              ("./MANIFEST.json", json.dumps({"kind": "os"}))])
    man = os_backup._archive_manifest(p)
    assert man["format"].startswith("aidbm-os")
    assert [f["path"] for f in man["files"]] == ["Windows/hosts", "MANIFEST.json"]
    assert man["file_count"] == 2
    assert len(man["files"][0]["sha256"]) == 64


def test_archive_manifest_skips_own_manifest_json(tmp_path):
    """自有格式（files/ 前缀）根上的 manifest.json 是平台元数据，不进清单。"""
    p = str(tmp_path / "own.tar")
    _tar_with_dot_members(p, [("files/etc/hosts", "127.0.0.1 localhost\n"),
                              ("manifest.json", json.dumps({"format": "aidbm-os-v2"}))])
    man = os_backup._archive_manifest(p)
    assert [f["path"] for f in man["files"]] == ["etc/hosts"]


def test_archive_manifest_still_reads_linux_files_prefix(tmp_path):
    p = str(tmp_path / "linux.tar")
    _tar_with_dot_members(p, [("files/etc/hosts", "127.0.0.1 localhost\n")])
    man = os_backup._archive_manifest(p)
    assert [f["path"] for f in man["files"]] == ["etc/hosts"]


# --------------------------------------------------------------------- #
# 恢复通道的入参与平台分支
# --------------------------------------------------------------------- #
def test_restore_to_windows_requires_windows_target(tmp_path):
    p = str(tmp_path / "win.tar")
    _tar_with_dot_members(p, [("./Windows/hosts", "x")])
    host = {"os_type": "windows", "hostname": "192.0.2.10",
            "host_key": "u@192.0.2.10:22"}
    # 目标不是 Windows 路径时应在探测远端之前就报错（不发起任何 SSH）
    try:
        os_backup.restore_to_windows(p, "/tmp/x", host)
    except ValueError as e:
        assert "Windows" in str(e)
        return
    raise AssertionError("应拒绝 POSIX 目标路径")


def test_start_backup_rejects_posix_root_for_windows(tmp_path, monkeypatch):
    """Windows 主机传 / 时必须给出可执行的中文提示，而不是远端 bash 报错。"""
    monkeypatch.setenv("META_DB_PATH", str(tmp_path / "meta.db"))
    host = {"os_type": "windows", "hostname": "192.0.2.10",
            "host_key": "u@192.0.2.10:22"}
    try:
        os_backup.start_backup("/", "win", None, host=host)
    except ValueError as e:
        assert "Windows" in str(e)
        return
    raise AssertionError("Windows 主机不接受 POSIX 根路径")
