# -*- coding: utf-8 -*-
"""存储介质与「存储管理」二级菜单回归（2026-11-13）。

覆盖：
1. 新增后端 mount（外挂/NFS 挂载点）与 ftp（标准库 ftplib）可用；
2. 类型注册表/元信息/依赖清单包含新介质；
3. 侧边栏「存储管理」为折叠组，子项是介质类（总览 / 存储池 / 磁带库 / FTP / NFS / 外挂）；
   对象存储备份与 NAS 存储属于「备份管理」组；
4. 「数据库备份」任务表单的类型下拉不含 NAS / 对象存储 / 虚拟机 / 文件。
"""
import os
import re
from pathlib import Path

import pytest

from core.storage_backends import (
    BACKEND_REGISTRY, TYPE_META, get_backend, list_supported_types, check_dependencies,
)
from core.storage_backends.ftp import FTPStorageBackend
from core.storage_backends.mount import MountStorageBackend

ROOT = Path(__file__).resolve().parent.parent
BASE_HTML = ROOT / "templates" / "base.html"


def test_new_media_types_registered(monkeypatch):
    """外挂介质常驻；FTP 是明文协议，默认不注册/不展示，显式开启后才可用。"""
    assert "mount" in BACKEND_REGISTRY
    types = {t["type"] for t in list_supported_types()}
    assert "mount" in types
    assert TYPE_META["mount"]["name"]
    assert check_dependencies().get("mount") is True
    # 默认隐藏 FTP（安全门控）；显式开启后出现在可用类型里
    assert "ftp" not in types
    monkeypatch.setenv("AIDBM_ENABLE_INSECURE_FTP", "true")
    types_on = {t["type"] for t in list_supported_types()}
    assert "ftp" in types_on
    assert TYPE_META["ftp"]["name"]
    assert check_dependencies().get("ftp") is True


def test_mount_backend_roundtrip(tmp_path):
    be = get_backend("mount", {"endpoint": str(tmp_path)})
    assert isinstance(be, MountStorageBackend)
    src = tmp_path / "artifact.bin"
    src.write_bytes(b"hello-mount" * 100)
    assert be.save_file(str(src), "a/b/artifact.bin") is True
    assert be.file_exists("a/b/artifact.bin") is True
    dest = tmp_path / "out" / "copy.bin"
    assert be.get_file("a/b/artifact.bin", str(dest)) is True
    assert dest.read_bytes() == src.read_bytes()
    ok, msg = be.test_connection()
    assert ok, msg
    assert "挂载点" in msg or "普通目录" in msg
    assert be.delete_file("a/b/artifact.bin") is True


def test_mount_rejects_path_traversal(tmp_path):
    """路径穿越必须被拒绝（本地后端内部捕获异常并返回 False，不落盘）。"""
    be = get_backend("mount", {"endpoint": str(tmp_path)})
    assert be.save_file(__file__, "../escape.bin") is False
    assert not (tmp_path.parent / "escape.bin").exists()


def test_ftp_key_path_and_conn_guard():
    be = FTPStorageBackend({"host": "", "remote_path": "backup/aidbm"})
    assert be._key_path("x/y.zip") == "/backup/aidbm/x/y.zip"
    with pytest.raises(ValueError):
        be._key_path("../etc/passwd")
    ok, msg = be.test_connection()
    assert ok is False and "主机" in msg


def test_menu_has_storage_group():
    html = BASE_HTML.read_text(encoding="utf-8")
    assert 'id="storageNavParent"' in html, "缺少「存储管理」折叠组"
    assert 'id="storageNavSub"' in html, "缺少二级菜单容器"
    assert 'href="/storage"' in html
    assert 'href="/object_storage"' in html
    assert 'href="/tape"' in html
    assert 'href="/synology"' in html
    # 2026-12-01 菜单去重：FTP/NFS/外挂原本是 /storage 的三种筛选视图，
    # 与「存储池配置」重合，已合并为「存储设备纳管」一页 + 页内类型筛选。
    for dup in ('href="/storage?kind=ftp"', 'href="/storage?kind=nfs"',
                'href="/storage?kind=mount"'):
        assert dup not in html, "重复的存储入口应已合并: %s" % dup
    # 存储管理二级菜单 = 介质与落点（3 项）：介质总览 / 存储设备 / 磁带管理
    # （2026-12-04 全四字菜单优化：原「存储介质总览 / 存储设备纳管 / 磁带库」）
    sub = html.split('id="storageNavSub"', 1)[1].split("</div>", 1)[0]
    assert len(re.findall(r'class="nav-link', sub)) == 3
    for label in ("介质总览", "存储设备", "磁带管理"):
        assert label in sub, "存储管理子菜单缺少: %s" % label
    # 常见存储类型仍在同一页可筛（本地/对象/文件/FTP/磁带/去重池）
    page = (BASE_HTML.parent / "storage.html").read_text(encoding="utf-8")
    assert 'id="storageTypeChips"' in page
    for kind in ("object", "file", "ftp", "local", "tape", "dedup"):
        assert "/storage?kind=%s" % kind in page, "存储类型筛选缺少: %s" % kind
    # 备份对象入口必须留在「备份管理」组里（用户口径：NAS/对象存储属于备份，
    # 不属于"存储介质"配置），且不能重复出现在存储管理子菜单里。
    # 用入口而非文案判定（存储设备纳管的 title 里会提到"对象存储"字样）
    assert 'href="/object_storage"' not in sub, "对象存储入口不应在存储管理子菜单"
    assert 'href="/synology"' not in sub, "NAS（网络存储）入口不应在存储管理子菜单"
    backup_group = html.split("备份管理", 1)[1].split('id="storageNavParent"', 1)[0]
    # 2026-12-04 全四字菜单：对象存储备份→对象存储，NAS备份→网络存储
    assert 'href="/object_storage"' in backup_group, "「备份管理」组必须含对象存储入口"
    assert 'href="/synology"' in backup_group, "「备份管理」组必须含 NAS（网络存储）入口"
    assert "对象存储" in backup_group and "网络存储" in backup_group


def test_task_form_db_type_excludes_non_database():
    """「数据库备份」任务类型下拉不能出现 NAS / 对象存储 / 虚拟机 / 文件。"""
    app_js = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert 'fillDbTypeSelect(dbTypeSel, ["file", "vm", "object_storage", "synology"])' in app_js, \
        "任务表单数据库类型下拉未排除非数据库类型"
    # 任务列表（数据库备份视图）同样要排除，避免列表里冒出 NAS/对象存储任务
    assert "file,vm,object_storage,synology" in app_js, "数据库备份列表未排除非数据库任务"
