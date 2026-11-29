# -*- coding: utf-8 -*-
"""文件多级目录：按路径选择恢复（保留原层级）回归。

背景（用户诉求）：源只填 1 级目录，下面多级子目录才是数据文件；除整份恢复
外还要能只恢复某个子目录/某类文件，且**必须还原出原目录层级**（不能拍平）。

本文件锁住：
1. 匹配规则：精确文件 / 目录前缀 / glob；`./` 前缀归一；前缀相似不误选
   （`l1/l2/l3` 不能命中 `l1/l2/l30/...`）；
2. 真实 tar 的按路径提取：只解出命中成员且目录层级与归档一致；
3. 命中为空时明确报错（绝不静默整份恢复）。
"""
import os
import sys
import tarfile

os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core.engines.file import FileBackupEngine  # noqa: E402


def test_member_selected_exact_prefix_glob():
    sel = FileBackupEngine._member_selected
    assert sel("./l1/l2/l3/deep.txt", ["l1/l2/l3/deep.txt"]) is True
    assert sel("./l1/l2/l3/deep.txt", ["l1/l2/l3"]) is True          # 目录前缀
    # fnmatch 的 * 可跨 "/"（这是 glob 语义），因此该模式也会命中；
    # 现场应按需写更深层模式（如 l1/l2/l3/*）
    assert sel("./l1/l2/l3/l4/x.bin", ["l1/*/l3/*"]) is True
    assert sel("./l1/l2/l3/l4/x.bin", ["l1/l2/l3/l4/*.bin"]) is True  # glob
    assert sel("./订单/2026/11月/统计.txt", ["订单/*/11月"]) is True


def test_member_selected_no_false_prefix():
    """前缀相似不能被误选（否则会多恢复别的目录）。"""
    sel = FileBackupEngine._member_selected
    assert sel("./l1/l2/l30/a.txt", ["l1/l2/l3"]) is False
    assert sel("./l1/l2/l3-other/a.txt", ["l1/l2/l3"]) is False


def test_member_selected_nested_under_prefix():
    sel = FileBackupEngine._member_selected
    assert sel("./l1/l2/l3/l4/l5/x.bin", ["l1/l2/l3"]) is True


@pytest.fixture()
def engine(tmp_path):
    eng = object.__new__(FileBackupEngine)      # 只测纯方法，不跑完整初始化
    eng.task = {"id": 1, "name": "ut", "db_type": "file"}
    eng.storage_root = str(tmp_path)
    eng.logger = __import__("logging").getLogger("ut")
    return eng


def _make_archive(tmp_path):
    """造一个多级目录归档（成员名带 ./ 前缀，与单源备份一致）。"""
    src = tmp_path / "src"
    files = {
        "l1/l2/l3/deep.txt": "deep",
        "l1/l2/l3/l4/deeper.txt": "deeper",
        "l1/l2/l3/l4/l5/x.bin": "bin",
        "l1/top.txt": "top",
        "订单/2026/11月/统计.txt": "cn",
    }
    for rel, content in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    arc = tmp_path / "full.tar.gz"
    with tarfile.open(arc, "w:gz") as tf:
        for name in ["./"] + ["./" + d for d in
                              ("l1", "l1/l2", "l1/l2/l3", "l1/l2/l3/l4",
                               "l1/l2/l3/l4/l5", "订单", "订单/2026",
                               "订单/2026/11月")]:
            ti = tarfile.TarInfo(name.rstrip("/") or ".")
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            tf.addfile(ti)
        for rel in files:
            tf.add(str(src / rel), arcname="./" + rel)
    return str(arc)


def test_select_members_returns_precise_names(engine, tmp_path):
    arc = _make_archive(tmp_path)
    sel = engine._select_members(arc, ["l1/l2/l3"])
    assert "./l1/l2/l3/deep.txt" in sel
    assert "./l1/l2/l3/l4/deeper.txt" in sel
    assert "./l1/top.txt" not in sel              # 不在该子树
    assert any(x.endswith("/") for x in sel)      # 目录成员带尾斜杠


def test_extract_selected_keeps_hierarchy(engine, tmp_path):
    arc = _make_archive(tmp_path)
    dest = str(tmp_path / "out")
    n = engine._extract_selected(arc, dest, ["l1/l2/l3"])
    assert n >= 3
    got = []
    for root, _d, files in os.walk(dest):
        for f in files:
            got.append(os.path.relpath(os.path.join(root, f), dest))
    assert sorted(got) == ["l1/l2/l3/deep.txt", "l1/l2/l3/l4/deeper.txt",
                           "l1/l2/l3/l4/l5/x.bin"]
    # 内容也要对（原层级 + 原内容）
    assert open(os.path.join(dest, "l1/l2/l3/l4/deeper.txt"),
                encoding="utf-8").read() == "deeper"


def test_extract_selected_cn_glob(engine, tmp_path):
    arc = _make_archive(tmp_path)
    dest = str(tmp_path / "out2")
    engine._extract_selected(arc, dest, ["订单/*/11月"])
    assert os.path.isfile(os.path.join(dest, "订单/2026/11月/统计.txt"))


def test_extract_selected_empty_raises(engine, tmp_path):
    arc = _make_archive(tmp_path)
    with pytest.raises(RuntimeError) as ei:
        engine._extract_selected(arc, str(tmp_path / "out3"), ["不存在的目录"])
    assert "没有匹配的条目" in str(ei.value)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
