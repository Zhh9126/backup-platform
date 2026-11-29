# -*- coding: utf-8 -*-
"""恢复校验「工具级深度校验」契约（2026-11-28）。

真机暴露的两个问题：
1. 达梦 dmrman CHECK BACKUPSET 报 SBT[-101]/RMAN[-8273]：
   - 校验目录用了隐藏名 `/.aidbm_dm_verify_*`（dmrman 解析异常）
   - tar 打包丢了备份集目录层 → 扁平文件，目录名≠备份集名
2. PG 系逻辑备份只看了 PGDMP 文件头，没有工具级校验。

本测试锁住修复点，防止回归。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)


def _src(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_dameng_verify_dir_not_hidden():
    """校验目录不能以点开头（dmrman 对隐藏目录解析异常）。"""
    src = _src("core/engines/dameng.py")
    assert '"/home/{0}/dm_verify_{1}"' in src
    assert "/home/{0}/.aidbm_dm_verify" not in src
    # 必须写明原因（防后人又改回隐藏目录）
    assert "不能以点开头" in src or "隐藏目录" in src


def test_dameng_bset_structure_normalized():
    """扁平产物要归位到 <名>/ 子目录（目录名==备份集名）后校验。"""
    src = _src("core/engines/dameng.py")
    assert "bset_dir = f\"{_meta_dir}/{_base}\"" in src
    assert "BSET_OK" in src
    assert "目录名 == 备份集名" in src


def test_dameng_backup_tar_keeps_dir_level():
    """备份侧 tar 必须保留目录层（否则解包即扁平）。"""
    src = _src("core/engines/dameng.py")
    assert "tar -czf - -C {0} {1}" in src
    # 不能再是 `-C <dir> .`
    assert '"tar -czf - -C {shlex.quote(remote_dir)} ."' not in src


def test_pg_deep_verify_present():
    """PG 系逻辑 dump 必须有工具级校验（pg_restore --list）。"""
    src = _src("core/engines/postgresql.py")
    assert "_pg_deep_verify_dump" in src
    assert "--list" in src
    # 空库 dump 只有 TOC Entries 注释头，不能只数对象行
    assert "TOC Entries" in src
    # 深度校验不可用时回退结构校验并如实标注
    assert "未做 TOC 深度校验" in src


def test_pg_deep_verify_used_by_verify_record():
    src = _src("core/engines/postgresql.py")
    i = src.find("def verify_record")
    seg = src[i:i + 12000]
    assert "_pg_deep_verify_dump(" in seg
