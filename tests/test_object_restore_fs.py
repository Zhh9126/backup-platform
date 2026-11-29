# -*- coding: utf-8 -*-
"""对象存储对标能力（2026-11-28）：恢复到文件系统 / 备份粒度筛选 / 256 通道。

对标鼎甲「对象存储数据保护」中我方原先缺失的部分：
- 恢复到**非对象存储环境**（Linux/Unix 文件系统、HDFS）；
- 备份粒度：单个目录或文件、筛选或排除；
- 多通道并发（上限 256）。
真机验证见 /root/e2e/e2e_obj_to_fs_1128.py（本机 7/7 + 远端 171 通过）。
"""
import hashlib
import json
import os
import shutil
import sys
import tarfile
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="obj_fs_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import models  # noqa: E402
from core.engines import get_engine  # noqa: E402
from core.objectstore import providers as osp  # noqa: E402

OBJS = {"docs/a.md": b"# a\n", "docs/sub/b.txt": b"beta\n" * 20,
        "images/logo.bin": bytes(range(128))}


def _engine():
    tid = models.create_task({
        "name": "UT-obj-fs", "db_type": "object_storage", "host": "127.0.0.1",
        "backup_mode": "logical", "backup_type": "full", "enabled": 0,
        "schedule_type": "manual",
        "extra_options": json.dumps({"os_provider": "s3", "bucket": "demo"}),
    })
    return get_engine("object_storage",
                      models.get_task(tid, include_secret=True), _TMP)


def _package(path, corrupt=None):
    stage = tempfile.mkdtemp(dir=_TMP)
    man = {"type": "full", "objects": []}
    for key, data in OBJS.items():
        rel = osp.key_to_relpath(key, "")
        dst = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(data)
        man["objects"].append({
            "key": key, "path": rel, "size": len(data),
            "sha256": "0" * 64 if corrupt == key
            else hashlib.sha256(data).hexdigest()})
    with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(man, f)
    with tarfile.open(path, "w:gz") as tar:
        for name in os.listdir(stage):
            tar.add(os.path.join(stage, name), arcname=name)
    shutil.rmtree(stage, ignore_errors=True)


def test_restore_to_fs_layout_and_content():
    eng = _engine()
    pkg = os.path.join(_TMP, "ok.tar.gz")
    _package(pkg)
    out = os.path.join(_TMP, "out")
    res = eng.restore(pkg, restore_to_fs=out)
    assert res.success, res.message
    # 对象 key 原样作为相对路径（不带包内 objects/ 前缀）
    assert os.path.isfile(os.path.join(out, "docs/a.md"))
    assert os.path.isfile(os.path.join(out, "docs/sub/b.txt"))
    assert open(os.path.join(out, "images/logo.bin"), "rb").read() == \
        OBJS["images/logo.bin"]


def test_restore_to_fs_verify_sha256():
    eng = _engine()
    bad = os.path.join(_TMP, "bad.tar.gz")
    _package(bad, corrupt="images/logo.bin")
    res = eng.restore(bad, restore_to_fs=os.path.join(_TMP, "out_bad"))
    assert "校验失败" in res.message
    assert not os.path.exists(os.path.join(_TMP, "out_bad", "images/logo.bin"))


def test_restore_to_fs_selective_keys():
    eng = _engine()
    pkg = os.path.join(_TMP, "sel.tar.gz")
    _package(pkg)
    out = os.path.join(_TMP, "out_sel")
    res = eng.restore(pkg, restore_to_fs=out, restore_keys=["docs/a.md"])
    assert res.success
    n = sum(len(f) for _r, _d, f in os.walk(out))
    assert n == 1


def test_include_exclude_globs():
    eng = _engine()
    eng.cfg = dict(eng.cfg or {})
    eng.cfg["include_globs"] = "docs/**"
    kept = eng._apply_filters({k: {} for k in OBJS})
    assert set(kept) == {"docs/a.md", "docs/sub/b.txt"}
    eng.cfg.pop("include_globs")
    eng.cfg["exclude_globs"] = "images/*"
    kept2 = eng._apply_filters({k: {} for k in OBJS})
    assert "images/logo.bin" not in kept2
    # 版本键（key@versionId）匹配时按 key 处理
    eng.cfg = {"exclude_globs": "docs/*"}
    kept3 = eng._apply_filters({"docs/a.md@v1": {}, "images/logo.bin": {}})
    assert "docs/a.md@v1" not in kept3


def test_channel_limit_256():
    src = open(os.path.join(_ROOT, "core/engines/object_storage.py"),
               encoding="utf-8").read()
    assert "min(256" in src          # 原为 32
    assert "min(32, int(kwargs.get(\"workers\")" not in src


def test_api_whitelist_has_fs_targets():
    src = open(os.path.join(_ROOT, "core/scheduler.py"), encoding="utf-8").read()
    assert "restore_to_fs" in src and "restore_to_hdfs" in src


def teardown_module(module):
    shutil.rmtree(_TMP, ignore_errors=True)
