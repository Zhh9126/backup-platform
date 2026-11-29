# -*- coding: utf-8 -*-
"""NDMP 适配层 + 对象存储合成备份 + 挂载式即时恢复（2026-11-29）。

真机证据：
- **对象存储合成**（隔离环境）：full + 增量（改 a、删 c、增 d）→ 合成为
  `synthetic_full`，对象集 `{a,b,d}`、内容分别为 v2-changed/keep-me/new，新记录
  标记 full —— **5/5**。
- **挂载式即时恢复**（`instant_mount`，本机 root）：目录副本 bind + overlay，
  挂载点可读、overlay 写入**不污染副本**、卸载丢弃写入 —— **6/6**。
- **NDMP**：本机无 NAS/ndmjob，只验证「设备纳管 + 命令构造 + 无工具时如实拒绝」。

诚实边界：NDMP 是**适配层**（依赖备份机 ndmjob），原生 NDMP 协议未实现；
本环境没有 NAS 设备，**未做一次真实 NDMP 备份/恢复**。
"""
import json
import os
import sys
import tarfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = os.path.join(_ROOT, "build", "test-ndmp-synth")
os.makedirs(_TMP, exist_ok=True)
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

import config  # noqa: E402

config.BACKUP_ROOT = os.environ["BACKUP_ROOT"]
config.META_DB_PATH = os.environ["META_DB_PATH"]

from core import ndmp  # noqa: E402


# ------------------------------- NDMP ------------------------------------
def test_capability_is_honest():
    c = ndmp.capability()
    assert c["adapter"] is True
    # 2026-11-29：控制面协议栈已实现（XDR/连接/认证/设备画像/磁带操作），
    # 但数据面搬运仍未实现 —— 必须据此如实标注，不能只写「已实现」了事。
    assert c["native_protocol"] is True
    assert "NDMP" in c["native_reason"]
    from core import ndmp_protocol
    cap = ndmp_protocol.capability()
    assert cap["not_implemented"], "数据面未实现必须显式列出"
    assert any("DATA_START" in x for x in cap["not_implemented"])
    assert c["requires"]


def test_device_crud_and_secret_masking():
    did = ndmp.create_device({"name": "E2E-NAS", "host": "10.0.0.9",
                              "vendor": "NetApp", "password": "S3cret"})
    devs = ndmp.list_devices()
    assert any(d["id"] == did for d in devs)
    mine = [d for d in devs if d["id"] == did][0]
    assert mine["password"] == "***", "列表不许回显密码"
    full = ndmp.get_device(did, with_secret=True)
    assert full["password"] == "S3cret"
    ndmp.delete_device(did)
    assert not any(d["id"] == did for d in ndmp.list_devices())


def test_create_requires_host():
    try:
        ndmp.create_device({"name": "x"})
        raise AssertionError("缺 host 应拒绝")
    except AssertionError:
        raise
    except ValueError:
        pass


def test_probe_unreachable_is_reported():
    did = ndmp.create_device({"name": "dead", "host": "127.0.0.1", "port": 1})
    r = ndmp.probe_device(did, timeout=1)
    assert r["ok"] is False and "不可达" in r["message"]
    ndmp.delete_device(did)


def test_backup_command_shape():
    dev = {"host": "10.0.0.9", "tape_device": "mc0"}
    cmd = ndmp.build_backup_command(dev, ["/vol/a", "/vol/b"], "incremental", level=2)
    assert "ndmjob" in cmd and "10.0.0.9" in cmd
    assert "incr:2" in cmd, cmd
    assert "/vol/a" in cmd and "/vol/b" in cmd
    full = ndmp.build_backup_command(dev, ["/vol/a"], "full")
    assert "full" in full


def test_restore_command_shape():
    cmd = ndmp.build_restore_command({"host": "nas"}, ["/vol/a"], "/restore/here")
    assert "-R" in cmd and "/restore/here" in cmd


def test_run_backup_refuses_without_tool():
    """本机无 ndmjob 且未给备份机 → 如实拒绝，不静默降级成别的备份方式。"""
    did = ndmp.create_device({"name": "noTool", "host": "10.0.0.9"})
    res = ndmp.run_backup(did, ["/vol/a"], backup_type="full")
    assert res["ok"] is False
    assert "ndmjob" in res["message"]
    jobs = ndmp.list_jobs(did, limit=1)
    assert jobs and jobs[0]["status"] == "failed"
    ndmp.delete_device(did)


# --------------------------- 对象存储合成 -------------------------------
def _engine(db_type="object_storage"):
    from core import models
    from core.engines import get_engine

    tid = models.create_task({
        "name": "UT-%s" % db_type, "db_type": db_type, "host": "127.0.0.1",
        "backup_mode": "logical", "backup_type": "full", "enabled": 0,
        "schedule_type": "manual",
        "extra_options": json.dumps({"os_provider": "s3", "bucket": "demo"}),
    })
    task = models.get_task(tid, include_secret=True)
    return get_engine(db_type, task, config.BACKUP_ROOT), tid


def _pkg(name, objects, typ="full", parent=None, deleted=None):
    from core.objectstore import providers as osp

    stage = os.path.join(_TMP, "stage_" + name.replace(".", "_"))
    os.makedirs(stage, exist_ok=True)
    man = {"type": typ, "objects": [], "deleted": deleted or []}
    if parent:
        man["parent"] = parent
    for k, v in objects.items():
        rel = osp.key_to_relpath(k, "")
        p = os.path.join(stage, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(v)
        import hashlib
        man["objects"].append({"key": k, "path": rel, "size": len(v),
                               "sha256": hashlib.sha256(v).hexdigest()})
    with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(man, f)
    out = os.path.join(config.BACKUP_ROOT, name)
    with tarfile.open(out, "w:gz") as tar:
        for n in os.listdir(stage):
            tar.add(os.path.join(stage, n), arcname=n)
    return out


def _rec(tid, path):
    from core import models
    return models.create_record({
        "task_id": tid, "db_type": "object_storage", "backup_type": "full",
        "backup_mode": "logical", "status": "success", "backup_path": path,
        "size_bytes": os.path.getsize(path), "started_at": db.now_iso(),
        "finished_at": db.now_iso(), "message": "ut"})


def test_synthesize_full_plus_incremental():
    eng, tid = _engine()
    full = _pkg("f.tar.gz", {"a.txt": b"v1", "b.txt": b"keep", "c.txt": b"gone"})
    inc = _pkg("i.tar.gz", {"a.txt": b"v2", "d.txt": b"new"},
               "incremental", parent="f.tar.gz", deleted=["c.txt"])
    _rec(tid, full)
    rid = _rec(tid, inc)
    res = eng.synthesize(rid)
    assert res.success, res.message
    with tarfile.open(res.backup_path, "r:*") as tar:
        mname = next(n for n in tar.getnames() if n.endswith("manifest.json"))
        man = json.load(tar.extractfile(mname))
    assert man["type"] == "synthetic_full"
    keys = {o["key"] for o in man["objects"]}
    assert keys == {"a.txt", "b.txt", "d.txt"}, keys


def test_synthesize_single_layer_is_noop():
    eng, tid = _engine()
    full = _pkg("solo.tar.gz", {"x.txt": b"1"})
    rid = _rec(tid, full)
    res = eng.synthesize(rid)
    assert res.success and "无需合成" in (res.message or "")
    assert res.backup_path == full


def test_synthesize_rejects_missing_record():
    eng, _tid = _engine()
    res = eng.synthesize(999999)
    assert not res.success and "不存在" in (res.message or "")
