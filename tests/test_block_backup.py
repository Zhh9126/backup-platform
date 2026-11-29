# -*- coding: utf-8 -*-
"""块级备份（core.block_backup / core.block_plugins）单测。

真机 E2E 已覆盖完整链路（含 /dev/loop0 设备直读、恢复 sha256 校验）；
这里锁住最容易回归的几处语义：
- 排除规则：目录语义、``*`` 不跨目录、**不能把显式指定的源排掉**；
- 增量：未变成员零读盘复用；
- 恢复：按清单重建并校验；
- 插件：注册、启停、按任务推导源。
"""
import json
import os
import shutil

import pytest

from core import block_backup, block_plugins


@pytest.fixture()
def workspace(tmp_path):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.bin").write_bytes(os.urandom(256 * 1024))
    (src / "sub" / "b.txt").write_text("块级测试" * 100, encoding="utf-8")
    (src / "sub" / "__pycache__").mkdir()
    (src / "sub" / "__pycache__" / "x.pyc").write_bytes(b"pyc")
    store = str(tmp_path / "store")
    yield str(src), store
    shutil.rmtree(str(tmp_path), ignore_errors=True)


# ---------------------------------------------------------------- 排除语义
def test_glob_star_does_not_cross_directories():
    """* 不跨目录：/data/*.log 不应命中 /data/sub/a.log。"""
    assert block_backup._match_any(["/data/*.log"], "/data/a.log", "a.log") is True
    assert block_backup._match_any(["/data/*.log"], "/data/sub/a.log", "sub/a.log") is False


def test_directory_pattern_excludes_whole_subtree():
    assert block_backup._match_any(["/proc"], "/proc/1/status", "proc/1/status") is True
    assert block_backup._match_any(["/proc"], "/data/proc/x", "data/proc/x") is False


def test_exclude_never_removes_explicit_source(workspace):
    """OS 插件默认排除 /tmp，但源就在 /tmp 下时不能把自己排掉。"""
    src, _ = workspace
    members = block_backup.iter_members([src], ["/tmp", "/proc"])
    assert members, "显式指定的源被默认排除规则吃掉了"


def test_pycache_excluded_but_other_files_kept(workspace):
    src, _ = workspace
    members = block_backup.iter_members([src], ["*/__pycache__"])
    rels = {m["rel"] for m in members}
    assert "sub/__pycache__/x.pyc" not in rels
    assert "a.bin" in rels and "sub/b.txt" in rels


def test_missing_source_raises():
    with pytest.raises(ValueError):
        block_backup.iter_members(["/no/such/path_xyz"])


# ---------------------------------------------------------------- 增量
def test_incremental_reuses_unchanged_members(workspace):
    src, store = workspace
    j1 = block_backup.run("file", [src], store_root=store, name="ut")
    assert j1["ok"] and j1["members"] >= 2

    # 未改任何文件 → 全部成员复用，零新块
    j2 = block_backup.run("file", [src], store_root=store, name="ut",
                          parent_id=j1["job_id"])
    assert j2["level"] == "incremental"
    assert j2["reused_members"] == j1["members"]
    assert j2["new_blocks"] == 0

    # 改一个文件 → 只有它重新入库
    with open(os.path.join(src, "a.bin"), "r+b") as f:
        f.seek(1024)
        f.write(os.urandom(2048))
    j3 = block_backup.run("file", [src], store_root=store, name="ut",
                          parent_id=j2["job_id"])
    assert j3["reused_members"] == j1["members"] - 1
    assert 0 < j3["new_blocks"] <= j1["new_blocks"]


def test_diff_reports_changed_members(workspace):
    src, store = workspace
    j1 = block_backup.run("file", [src], store_root=store, name="ut")
    (open(os.path.join(src, "sub", "b.txt"), "a", encoding="utf-8")).write("x")
    j2 = block_backup.run("file", [src], store_root=store, name="ut",
                          parent_id=j1["job_id"])
    d = block_backup.diff(j1["job_id"], j2["job_id"])
    assert d["changed"] == ["sub/b.txt"]
    assert d["added"] == [] and d["removed"] == []


# ---------------------------------------------------------------- 恢复
def test_restore_rebuilds_files_and_verifies(workspace, tmp_path):
    src, store = workspace
    j = block_backup.run("file", [src], store_root=store, name="ut")
    target = str(tmp_path / "restore")
    res = block_backup.restore(j["job_id"], target_root=target, verify=True)
    assert res["ok"], res
    a = os.path.join(target, "a.bin")
    b = os.path.join(target, "sub", "b.txt")
    assert os.path.isfile(a) and os.path.isfile(b)
    assert open(a, "rb").read() == open(os.path.join(src, "a.bin"), "rb").read()
    assert open(b, "rb").read() == open(os.path.join(src, "sub", "b.txt"),
                                       "rb").read()


# ---------------------------------------------------------------- 插件
def test_plugins_registered_and_scoped():
    cat = {p["id"]: p for p in block_plugins.catalog()}
    assert set(cat) == {"block_file", "block_os", "block_vm"}
    assert cat["block_file"]["scope"] == "file"
    assert cat["block_os"]["scope"] == "os"
    assert cat["block_vm"]["scope"] == "vm"
    assert block_plugins.for_scope("vm").id == "block_vm"


def test_uses_block_engine_switch():
    """只有显式开启才切块级，默认保持既有 tar/导出行为。"""
    assert block_plugins.uses_block_engine(
        {"db_type": "file", "extra_options": json.dumps({"backup_engine": "block"})})
    assert not block_plugins.uses_block_engine(
        {"db_type": "file", "extra_options": json.dumps({"backup_engine": "tar"})})
    assert not block_plugins.uses_block_engine(
        {"db_type": "mysql", "extra_options": "{}"})


def test_os_plugin_sources_and_excludes():
    p = block_plugins.get("block_os")
    assert p.sources({"extra_options": "{}"}) == ["/"]
    ex = p.excludes({"extra_options": "{}"})
    assert "/proc" in ex and "/sys" in ex
    # 目录语义（不带通配），避免 * 跨目录误伤
    assert all("*" not in x for x in ex if x.startswith("/"))


def test_vm_plugin_requires_disk_paths():
    p = block_plugins.get("block_vm")
    assert p.sources({"extra_options": "{}"}) == []
    assert p.sources({"extra_options": json.dumps({"disk_paths": ["/d/1.raw"]})}) \
        == ["/d/1.raw"]
