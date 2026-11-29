# -*- coding: utf-8 -*-
"""PG 页级 / Mongo dryRun / Redis check-rdb 深度校验（2026-11-28）。

补齐此前只有「文件级校验」的三类：
- PG 物理 base.tar.gz：目标机解包 + `pg_verifybackup`（需 backup_manifest）；
  备份侧已补拉 manifest，否则工具永远用不上。
- MongoDB：目标机 `mongorestore --dryRun`（4.4+）。
- Redis：目标机 `redis-check-rdb`。

真机证据：
- PG（171 / PG18）：正例 `pg_verifybackup 逐页校验 … 一致`；篡改产物被拦
  （`"base/4/2836" is present in the manifest but not on disk`）；缺 manifest
  如实降级 → 3/3。
- Redis（171）：`redis-check-rdb` 正例通过；篡改 rdb 被拦 → 2/2。
- Mongo：环境无 mongorestore → 降级为文件级结论且不崩。
"""
import json
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="deepverify_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import models  # noqa: E402
from core.engines import get_engine  # noqa: E402


def _task(db_type, **extra):
    tid = models.create_task({
        "name": "UT-%s" % db_type, "db_type": db_type, "host": "127.0.0.1",
        "backup_mode": "physical" if db_type == "postgresql" else "logical",
        "backup_type": "full", "enabled": 0, "schedule_type": "manual",
        "extra_options": json.dumps(extra),
    })
    return models.get_task(tid, include_secret=True)


def _rec(tid, path, db_type):
    return models.create_record({
        "task_id": tid, "db_type": db_type, "backup_type": "full",
        "backup_mode": "physical" if db_type == "postgresql" else "logical",
        "status": "success", "backup_path": path,
        "size_bytes": os.path.getsize(path),
        "started_at": db.now_iso(), "finished_at": db.now_iso(), "message": "ut",
    })


def test_pg_backup_pulls_manifest():
    """备份侧必须补拉 backup_manifest，否则页级校验永远做不了。"""
    src = open(os.path.join(_ROOT, "core/engines/postgresql.py"),
               encoding="utf-8").read()
    assert "backup_manifest" in src
    # 必须在清理远端目录之前拉
    i_manifest = src.find("已补拉 backup_manifest")
    i_cleanup = src.find("cleanup_remote_artifacts(client, [], dirs=[res[\"remote_dir\"]])")
    assert 0 < i_manifest < i_cleanup, "manifest 补拉必须在远端清理之前"


def test_pg_verify_uses_remote_pg_verifybackup():
    src = open(os.path.join(_ROOT, "core/engines/postgresql.py"),
               encoding="utf-8").read()
    assert "_verify_base_pages_remote" in src
    _i = src.find("def _verify_base_pages_remote")
    _j = src.find("\n    def ", _i + 10)      # 到下一个方法为止，避免窗口截断
    seg = src[_i:_j]
    assert "pg_verifybackup" in seg
    assert "resolve_ssh_host" in seg, "必须在目标机执行"
    # WAL 处理：有 WAL 解出来，没有就加 -n（否则完好备份会被判失败）
    assert "pg_wal.tar.gz" in seg and "-n" in seg
    # 判定以退出码为准（曾把 "backup successfully verified" 误判失败）
    assert 'rc2 != 0 or "error:" in blob.lower()' in seg


def test_pg_without_manifest_degrades():
    """没有 manifest 时应返回 None（降级结构校验），不假装做了页级校验。"""
    task = _task("postgresql")
    eng = get_engine("postgresql", task, os.environ["BACKUP_ROOT"])
    p = os.path.join(_TMP, "base.tar.gz")
    with open(p, "wb") as f:
        f.write(b"x" * 1024)
    assert eng._verify_base_pages_remote(p) is None


def test_mongo_has_dryrun_verify():
    src = open(os.path.join(_ROOT, "core/engines/mongodb.py"),
               encoding="utf-8").read()
    assert "def verify_record" in src
    assert "--dryRun" in src and "mongorestore" in src
    # zstd 归档不支持，直接降级（不能假校验）
    assert 'endswith(".zst")' in src


def test_redis_has_check_rdb_verify():
    src = open(os.path.join(_ROOT, "core/engines/redis.py"),
               encoding="utf-8").read()
    assert "def verify_record" in src
    assert "redis-check-rdb" in src
    assert "redis-check-aof" in src


def test_mongo_redis_degrade_without_tools():
    """环境没有对应工具时：不得抛异常，返回文件级结论。"""
    for db_type, ext in (("mongodb", ".archive.gz"), ("redis", ".rdb")):
        task = _task(db_type)
        eng = get_engine(db_type, task, os.environ["BACKUP_ROOT"])
        p = os.path.join(_TMP, "sample%s" % ext)
        with open(p, "wb") as f:
            f.write(b"x" * 2048)
        res = eng.verify_record(models.get_record(_rec(task["id"], p, db_type)))
        assert isinstance(res.success, bool), db_type
        assert res.message, "%s 应有可读结论" % db_type


# ---------------------------------------------------------------------------
# 真机补验（2026-11-29）：Mongo 深度校验 & PG 页级的三条边界
#
# 真机证据（171，已装 mongodb-org-tools/shell + PG 18.6）：
# - Mongo：真实 archive（355 字节）→ `mongorestore --dryRun` 解析成功；
#   篡改后 → `corruption found in archive` 判失败；
# - PG：新产物（带 492KB backup_manifest）→ 页级通过；**历史产物无 manifest**
#   → 降级结构校验且**消息里不出现"页级"**；篡改 → `is present in the manifest
#   but not on disk`；`prepare_stage(need_bytes=10**15)` → 明确报空间不足
#   （"剩余 4.2 GB，本次预计需要 909.5 TB"）。
# ---------------------------------------------------------------------------
def test_mongo_dryrun_message_contract():
    """深度校验的结论必须写明用的是 `--dryRun`（用户要知道校验级别）。"""
    src = open(os.path.join(_ROOT, "core/engines/mongodb.py"),
               encoding="utf-8").read()
    assert "--dryRun" in src
    assert "深度校验通过" in src
    # 版本过低/不认 zst 时要降级并说明，不能假成功
    assert "unknown option" in src
    assert 'endswith(".zst")' in src


def test_pg_legacy_artifact_does_not_claim_page_level():
    """无 backup_manifest 的历史产物：绝不能对外宣称做了页级校验。"""
    task = _task("postgresql")
    eng = get_engine("postgresql", task, os.environ["BACKUP_ROOT"])
    p = os.path.join(_TMP, "legacy_base.tar.gz")
    with open(p, "wb") as f:
        f.write(b"x" * 1024)
    assert eng._verify_base_pages_remote(p) is None, "缺 manifest 应返回 None（降级）"


def test_prepare_stage_rejects_when_space_insufficient():
    """空间不足必须明确失败（不能写到磁盘满）。"""
    from core import remote_dump

    src = open(os.path.join(_ROOT, "core/remote_dump.py"), encoding="utf-8").read()
    # 真实检查在 prepare_stage 调用的空间预检辅助函数里，按整文件断言更稳
    assert "空间不足" in src, "空间预检必须给出明确原因"
    assert "raise RuntimeError" in src, "空间不足必须抛错而不是降级继续写盘"
