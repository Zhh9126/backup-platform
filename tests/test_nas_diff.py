# -*- coding: utf-8 -*-
"""NAS 快照差量（通用快照目录通道）回归。

背景：此前 `core/nas_diff.py` 只有"探测 + NotImplementedError"，变更清单完全
没有实现（厂商私有 API 需真机）。新增的通用通道用**两棵快照目录的大小+mtime
清单**算出 added/modified/deleted——不读文件内容、不依赖厂商 API。

本文件锁住：
1. 差量语义（新增/修改/删除/未变）与排序稳定；
2. 参数校验（模板必须含 {snap}、快照名必填、目录不存在明确报错）；
3. 厂商分发（snapshot_dir 走新通道；netapp 等仍诚实抛 NotImplementedError）；
4. API 契约（501 = 需厂商真机；400 = 参数问题）。
"""
import os
import sys
import tempfile

os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
_TMP = tempfile.mkdtemp(prefix="nasdiff_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["SCHEDULER_ENABLED"] = "0"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core import nas_diff  # noqa: E402


def _mk_tree(base: str, files: dict):
    for rel, size in files.items():
        p = os.path.join(base, rel)
        os.makedirs(os.path.dirname(p) or base, exist_ok=True)
        with open(p, "wb") as f:
            f.write(b"x" * size)


@pytest.fixture()
def snaps(tmp_path):
    """两棵模拟快照树：A 旧、B 新。"""
    a = str(tmp_path / "snapA")
    b = str(tmp_path / "snapB")
    _mk_tree(a, {"keep.txt": 5, "grow.txt": 3, "gone.txt": 2,
                 "sub/deep.txt": 4})
    _mk_tree(b, {"keep.txt": 5, "grow.txt": 9, "new.txt": 1,
                 "sub/deep.txt": 4})
    # keep.txt 与 sub/deep.txt 保持相同大小与 mtime → 未变
    for src, dst in (("keep.txt", "keep.txt"), ("sub/deep.txt", "sub/deep.txt")):
        st = os.stat(os.path.join(a, src))
        os.utime(os.path.join(b, dst), (st.st_atime, st.st_mtime))
    return a, b


def test_diff_manifests_semantics():
    a = {"keep": (10, 100.0), "grow": (3, 100.0), "gone": (1, 100.0)}
    b = {"keep": (10, 100.0), "grow": (9, 100.0), "new": (2, 100.0),
         "touch": (10, 200.0)}
    a["touch"] = (10, 100.0)
    r = nas_diff.diff_manifests(a, b)
    assert r["added"] == ["new"]
    assert r["deleted"] == ["gone"]
    assert r["modified"] == ["grow", "touch"]      # 大小变 / mtime 变 都算修改
    assert r["counts"]["added"] == 1
    assert r["counts"]["modified"] == 2
    assert r["counts"]["deleted"] == 1


def test_local_snapshot_dir_diff(snaps, tmp_path):
    a, b = snaps
    r = nas_diff.list_snapshot_changes_by_dir(
        "", str(tmp_path / "{snap}"), "snapA", "snapB")
    assert r["method"] == "snapshot_dir"
    assert r["added"] == ["new.txt"]
    assert r["deleted"] == ["gone.txt"]
    assert r["modified"] == ["grow.txt"]
    assert r["counts"]["unchanged"] == 2           # keep.txt / sub/deep.txt
    assert r["roots"]["a"].endswith("/snapA")
    assert "只读元数据" in r["note"]


def test_diff_via_vendor_dispatch(snaps, tmp_path):
    a, b = snaps
    r = nas_diff.list_snapshot_changes(
        "snapshot_dir", snapshot_root_tpl=str(tmp_path / "{snap}"),
        snap_a="snapA", snap_b="snapB")
    assert r["vendor"] == "snapshot_dir"
    assert r["counts"]["added"] == 1


def test_sub_path_limits_scope(snaps, tmp_path):
    a, b = snaps
    r = nas_diff.list_snapshot_changes_by_dir(
        "", str(tmp_path / "{snap}"), "snapA", "snapB", sub_path="sub")
    assert r["added"] == [] and r["deleted"] == []
    assert r["counts"]["unchanged"] == 1           # 只比 sub/deep.txt


def test_validation_errors(tmp_path):
    with pytest.raises(ValueError):
        nas_diff.list_snapshot_changes_by_dir("", str(tmp_path / "{x}"),
                                              "a", "b")
    with pytest.raises(ValueError):
        nas_diff.list_snapshot_changes_by_dir("", str(tmp_path / "{snap}"),
                                              "", "b")
    with pytest.raises(ValueError):
        nas_diff.list_snapshot_changes_by_dir(
            "", str(tmp_path / "{snap}"), "nope-a", "nope-b")


def test_vendor_api_still_honest():
    """厂商私有 API 未实现时必须明确抛错，绝不能返回空清单冒充"无变化"。"""
    with pytest.raises(NotImplementedError) as ei:
        nas_diff.list_snapshot_changes("netapp")
    assert "SnapDiff" in str(ei.value)
    assert nas_diff.vendors()["snapshot_dir"]["diff_implemented"] is True


@pytest.fixture(scope="module")
def app():
    from app import create_app
    application = create_app()
    application.config.update(TESTING=True)
    return application


@pytest.fixture()
def client(app):
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["user"] = {"username": "admin", "role": "admin"}
        yield c


def test_api_diff(client, snaps, tmp_path):
    a, b = snaps
    r = client.post("/api/nas/diff", json={
        "vendor": "snapshot_dir",
        "snapshot_root_tpl": str(tmp_path / "{snap}"),
        "snap_a": "snapA", "snap_b": "snapB"})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["ok"] is True and body["added"] == ["new.txt"]


def test_api_vendor_needs_device(client):
    r = client.post("/api/nas/diff", json={"vendor": "isilon"})
    assert r.status_code == 501
    assert "vendor_api_required" in r.get_json()


def test_api_bad_params(client):
    r = client.post("/api/nas/diff", json={"snapshot_root_tpl": "/x"})
    assert r.status_code == 400


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
