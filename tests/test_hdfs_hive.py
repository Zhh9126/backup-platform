# -*- coding: utf-8 -*-
"""HDFS 分布式文件保护 + Hive 库/表/用户级备份（2026-11-28）。

真机（171 用 stub `hdfs` 命令模拟集群，`e2e_hdfs_1128.py`）**7/7**：
全量 5 文件、快照生效、增量跳过未变化、恢复到 HDFS/远端文件系统、未指定目标
如实拒绝。

本环境**没有真实 Hadoop**，所以这里锁的是可离线验证的契约：
- `-ls -R` 输出解析（含快照目录排除）；
- include/exclude 筛选；
- 清单成员查找（`manifest.json` vs `./manifest.json` —— 曾导致增量基线读不到）；
- 恢复目标分派（HDFS / 对象存储 / 文件系统，缺一即拒）；
- Hive 库/表解析与粒度配置。
"""
import json
import os
import sys
import tarfile
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="hdfshive_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ.setdefault("META_DB_PATH", os.path.join(_TMP, "meta.db"))
os.environ.setdefault("BACKUP_ROOT", os.path.join(_TMP, "backups"))
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core.engines.hdfs import HDFSEngine  # noqa: E402
from core.engines.hive import HiveEngine  # noqa: E402

LS_OUT = """Found 4 items
-rw-r--r--   3 root supergroup  1024 2026-11-28 10:00 /data/a.txt
drwxr-xr-x   - root supergroup     0 2026-11-28 10:00 /data/sub
-rw-r--r--   2 root supergroup  2048 2026-11-28 11:00 /data/sub/b.bin
-rw-r--r--   2 root supergroup  2048 2026-11-28 11:00 /data/.snapshot/s1/a.txt
"""


def _engine(db_type="hdfs", extra=None):
    from core import models
    tid = models.create_task({
        "name": "UT-%s" % db_type, "db_type": db_type, "host": "127.0.0.1",
        "backup_mode": "logical", "backup_type": "full", "enabled": 0,
        "schedule_type": "manual", "extra_options": json.dumps(extra or {}),
    })
    task = models.get_task(tid, include_secret=True)
    from core.engines import get_engine
    return get_engine(db_type, task, os.environ["BACKUP_ROOT"])


# ------------------------------- HDFS -----------------------------------
def test_parse_ls_basic_and_snapshot_excluded():
    files = HDFSEngine.parse_ls(LS_OUT, base="/data")
    assert set(files) == {"a.txt", "sub/b.bin"}, files
    assert files["a.txt"]["size"] == 1024
    assert files["sub/b.bin"]["abs"] == "/data/sub/b.bin"


def test_include_exclude_filters():
    eng = _engine("hdfs", {"include_globs": "docs/**", "exclude_globs": "docs/tmp/*"})
    items = {"docs/a.md": {"size": 1}, "docs/tmp/x": {"size": 1},
             "images/logo.png": {"size": 2}}
    kept = eng._apply_filters(items)
    assert set(kept) == {"docs/a.md"}, kept


def test_restore_requires_target():
    eng = _engine("hdfs")
    # 造一个最小包
    pkg = os.path.join(_TMP, "h.tar.gz")
    with tarfile.open(pkg, "w:gz") as tar:
        man = {"files": [{"rel": "a.txt", "path": "files/a.txt", "size": 1}]}
        p = os.path.join(_TMP, "manifest.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(man, f)
        tar.add(p, arcname="manifest.json")
    res = eng.run_restore(pkg, restore_options={})
    assert not res.success
    assert "必须指定恢复目标" in (res.message or "")


def test_manifest_member_tolerates_dot_prefix():
    """打包用 arcname='.' → 成员是 `./manifest.json`；直接按名取会 KeyError。"""
    pkg = os.path.join(_TMP, "dot.tar.gz")
    stage = os.path.join(_TMP, "stage")
    os.makedirs(stage, exist_ok=True)
    with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"files": []}, f)
    with tarfile.open(pkg, "w:gz") as tar:
        tar.add(stage, arcname=".")
    with tarfile.open(pkg, "r:*") as tar:
        assert "./manifest.json" in tar.getnames()
        member = HDFSEngine._manifest_member(tar)
        assert member, "应能定位到清单成员"
        json.load(tar.extractfile(member))


def test_verify_rejects_package_without_manifest():
    eng = _engine("hdfs")
    pkg = os.path.join(_TMP, "nomani.tar.gz")
    with tarfile.open(pkg, "w:gz") as tar:
        p = os.path.join(_TMP, "other.txt")
        with open(p, "w") as f:
            f.write("x")
        tar.add(p, arcname="other.txt")
    from core import models
    rec = models.create_record({
        "task_id": eng.task_id, "db_type": "hdfs", "backup_type": "full",
        "backup_mode": "logical", "status": "success", "backup_path": pkg,
        "size_bytes": os.path.getsize(pkg), "started_at": db.now_iso(),
        "finished_at": db.now_iso(), "message": "ut"})
    res = eng.verify_record(models.get_record(rec))
    assert not res.success and "manifest" in (res.message or "")


def test_hdfs_channel_requires_ssh_host():
    eng = _engine("hdfs")
    from core.engines.hdfs import HDFSError
    try:
        eng._ssh()
        assert False, "未绑定 SSH 主机时应拒绝"
    except HDFSError as e:
        assert "SSH 主机" in str(e)


def test_target_db_accepts_absolute_path_as_fs_target():
    """通用恢复入口发的是 target_db；HDFS 引擎必须当成「恢复到文件系统」。

    2026-11-29 真机暴露：恢复中心/Open API 统一传 target_db（其它引擎都这么用），
    HDFS 只认 restore_to_fs → 「恢复到本地文件系统」被拒，报"必须指定恢复目标"。
    """
    eng = _engine("hdfs")
    # 不存在的产物 → 会走失败分支，但**不能**是「必须指定恢复目标」
    res = eng.run_restore("/nonexistent/aidbm_hdfs_pkg.tar.gz",
                          target_db="/var/tmp/hdfs_fs_restore",
                          confirm_same_db=True)
    assert not res.success
    assert "必须指定恢复目标" not in (res.message or ""), res.message


def test_no_target_still_rejects():
    """完全没给目标时仍要明确拒绝（不许静默恢复到某个默认目录）。"""
    eng = _engine("hdfs")
    res = eng.run_restore("/nonexistent/aidbm_hdfs_pkg.tar.gz")
    assert not res.success
    assert "必须指定恢复目标" in (res.message or "")


# ------------------------------- Hive -----------------------------------
def test_parse_show_databases_table_borders():
    out = """+--------------------------+
| database_name            |
+--------------------------+
| default                  |
| ods                      |
| dws                      |
+--------------------------+
OK
Time taken: 0.05 seconds"""
    assert HiveEngine.parse_show_databases(out) == ["default", "dws", "ods"]


def test_hive_scope_parsing():
    eng = _engine("hive", {"databases": ["ods", "dws"],
                           "tables": ["ods.orders", "users"],
                           "users": ["etl", "bi"]})
    sc = eng._scope()
    assert sc["databases"] == ["ods", "dws"]
    assert "ods.orders" in sc["tables"] and "users" in sc["tables"]
    assert sc["users"] == ["etl", "bi"]


def test_hive_requires_ssh_and_tool():
    eng = _engine("hive")
    from core.engines.hive import HiveError
    try:
        eng._ssh()
        assert False, "未绑定 SSH 主机时应拒绝"
    except HiveError as e:
        assert "SSH 主机" in str(e)


def test_engines_registered_with_meta():
    from core.engines import ENGINE_REGISTRY, engine_meta_map
    for t in ("hdfs", "hive"):
        assert ENGINE_REGISTRY.get(t) is not None, t
        m = engine_meta_map().get(t) or {}
        assert m.get("description"), "%s 缺能力描述" % t
    n = len(ENGINE_REGISTRY)
    assert n >= 50, "引擎数应 ≥ 50，实际 %d" % n
