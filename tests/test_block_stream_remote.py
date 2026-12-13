# -*- coding: utf-8 -*-
"""远端「块级」整机备份 + 记录删除 + 策略启用开关（2026-12-02 现场三项）。

对应真机问题：
  1. 块级整机备份只能本机跑，纳管主机（SSH/Agent）被拒；本机整机又因没有进度
     显示成「一直在 running、0 个文件」。
  2. 卷级持续保护「立即抓一个恢复点」同步执行整卷读取，几百 GB 会跑到浏览器超时
     （点了没反应，最后报错，也没有详细日志）。
  3. 操作系统备份记录没有删除按钮。
  4. 保护策略勾「启用策略」保存后状态仍是「已停用」（enabled 被误搬进调度 JSON）。

本文件覆盖这些路径的**可离线断言**部分：流式入库/重组（tar 流）、远端作业恢复、
进度回调、记录删除、僵尸 running 清道、策略启用开关归一化。
"""
import io
import json
import os
import sys
import tarfile
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="aidbm_block_stream_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
os.environ["SCHEDULER_ENABLED"] = "0"

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config                                     # noqa: E402

config.META_DB_PATH = os.environ["META_DB_PATH"]
config.BACKUP_ROOT = os.environ["BACKUP_ROOT"]

from core import block_backup, chunk_store, db, os_backup   # noqa: E402

_BACKUP_ROOT = os.environ["BACKUP_ROOT"]


@pytest.fixture(autouse=True)
def _isolate():
    config.META_DB_PATH = os.environ["META_DB_PATH"]
    config.BACKUP_ROOT = _BACKUP_ROOT
    db.init_schema()
    for t in ("os_backup_records", "block_jobs"):
        try:
            db.execute("DELETE FROM %s" % t)
        except Exception:                          # noqa: BLE001
            pass
    yield


def _tar_bytes(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# ------------------------------------------------------------------ 流式入库
def test_store_stream_roundtrip_and_dedupe(tmp_path):
    payload = _tar_bytes({"a.txt": "中文内容甲".encode(),
                          "sub/b.bin": os.urandom(1024 * 1024)})
    root = str(tmp_path / "store")
    r1 = chunk_store.store_stream(io.BytesIO(payload), source_name="x.tar",
                                 store_root=root)
    assert r1["ok"] and r1["raw_bytes"] == len(payload)
    assert r1["source_sha256"]

    out = str(tmp_path / "out.tar")
    res = chunk_store.restore_file(r1["manifest_id"], out, store_root=root, verify=True)
    assert res["ok"] and res["sha256_match"]
    assert open(out, "rb").read() == payload

    # 同一份字节流再入库：块全部复用，不重复写盘
    r2 = chunk_store.store_stream(io.BytesIO(payload), source_name="x2.tar",
                                 store_root=root)
    assert r2["new_blocks"] == 0
    assert r2["reused_blocks"] == r1["chunks"]


def test_block_run_stream_job_and_restore(tmp_path):
    payload = _tar_bytes({"root.txt": "根目录内容".encode(), "d/x.txt": b"xx"})
    store = str(tmp_path / "blockstore")
    job = block_backup.run_stream("os", io.BytesIO(payload), name="machine.tar",
                                  store_root=store, source="/",
                                  host_key="root@10.0.0.9:22")
    assert job["ok"] and job["members"] == 1
    saved = block_backup.get_job(job["job_id"])
    m = saved["members"][0]
    assert m["mode"] == "stream" and m["host_key"] == "root@10.0.0.9:22"

    target = str(tmp_path / "restore")
    res = block_backup.restore(job["job_id"], target_root=target)
    assert res["ok"], res["failed"]
    assert open(os.path.join(target, "root.txt"), "rb").read() == "根目录内容".encode()
    assert open(os.path.join(target, "d", "x.txt"), "rb").read() == b"xx"


def test_block_run_stream_rejects_empty(tmp_path):
    job = None
    with pytest.raises(RuntimeError):
        job = block_backup.run_stream("os", io.BytesIO(b""), name="empty.tar",
                                      store_root=str(tmp_path / "s"))
    assert job is None
    rows = db.query("SELECT status FROM block_jobs WHERE name='empty.tar'")
    assert rows and rows[0]["status"] == "failed"


# ------------------------------------------------------------------ 本机进度
def test_block_run_reports_progress(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "one.txt").write_text("1")
    (src / "two.txt").write_text("22")
    seen = []
    res = block_backup.run("os", [str(src)], store_root=str(tmp_path / "bs"),
                           progress_cb=lambda done, nbytes, rel, total:
                           seen.append((done, nbytes, rel, total)))
    assert res["ok"] and res["members"] == 2
    assert seen and seen[0][3] == 2                # 首轮回调带总成员数
    assert seen[-1][0] == 2 and seen[-1][1] == 3   # 末轮：2 个成员 / 3 字节
    assert any(t[2] for t in seen)                 # 回调里带当前成员名


# ------------------------------------------------------------------ 记录删除
def test_delete_record_keeps_archive_by_default(tmp_path):
    arch = os.path.join(_BACKUP_ROOT, "aidbm-os-test.tar")
    with open(arch, "wb") as f:
        f.write(b"x")
    rid = db.execute("INSERT INTO os_backup_records(kind,label,source_root,"
                     "archive_path,status,created_at) VALUES(?,?,?,?,?,?)",
                     ("backup", "t", "/", arch, "success", db.now_iso()))
    res = os_backup.delete_record(rid)
    assert res["record"] == rid and not res["archive"]
    assert os.path.isfile(arch)                    # 默认只删台账
    assert os_backup.get_record(rid) is None


def test_delete_record_purge_removes_block_job(tmp_path):
    job = block_backup.run_stream("os", io.BytesIO(_tar_bytes({"a": b"1"})),
                                  name="m.tar", store_root=str(tmp_path / "s2"))
    rid = db.execute("INSERT INTO os_backup_records(kind,label,source_root,"
                     "archive_path,status,created_at) VALUES(?,?,?,?,?,?)",
                     ("backup", "t", "/", "block://job/%s" % job["job_id"],
                      "success", db.now_iso()))
    res = os_backup.delete_record(rid, purge=True)
    assert res["block_job"] == job["job_id"]
    assert block_backup.get_job(job["job_id"]) is None


def test_delete_record_refuses_running():
    rid = db.execute("INSERT INTO os_backup_records(kind,label,source_root,"
                     "archive_path,status,created_at) VALUES(?,?,?,?,?,?)",
                     ("backup", "run", "/", "", "running", db.now_iso()))
    with pytest.raises(ValueError):
        os_backup.delete_record(rid)


def test_delete_record_purge_refuses_outside_backup_root(tmp_path):
    outside = str(tmp_path / "user-important.tar")
    with open(outside, "wb") as f:
        f.write(b"y")
    rid = db.execute("INSERT INTO os_backup_records(kind,label,source_root,"
                     "archive_path,status,created_at) VALUES(?,?,?,?,?,?)",
                     ("backup", "t", "/", outside, "success", db.now_iso()))
    with pytest.raises(ValueError):
        os_backup.delete_record(rid, purge=True)
    assert os.path.isfile(outside)                 # 护栏：绝不删平台目录外文件


# ------------------------------------------------------------------ 僵尸 running
def test_sweep_stale_running():
    rid = db.execute("INSERT INTO os_backup_records(kind,label,source_root,"
                     "archive_path,status,created_at) VALUES(?,?,?,?,?,?)",
                     ("backup", "僵尸", "/", "", "running", db.now_iso()))
    block_backup._ensure_table()
    jid = db.execute("INSERT INTO block_jobs(scope,name,level,store_root,status,"
                     "created_at) VALUES(?,?,?,?,?,?)",
                     ("os", "j", "full", "/tmp/x", "running", db.now_iso()))
    out = os_backup.sweep_stale_running()
    assert out["records"] >= 1 and out["block_jobs"] >= 1
    assert os_backup.get_record(rid)["status"] == "failed"
    assert block_backup.get_job(jid)["status"] == "failed"


# ------------------------------------------------------------------ 策略启用
def test_policy_enabled_survives_normalize():
    """顶层 enabled（策略开关）不能被搬进 backup_strategy（调度开关）。"""
    from api.policy import _normalize_policy_payload

    data = {"name": "p", "enabled": 1,
            "backup_strategy": {"enabled": True, "type": "interval",
                                "interval_minutes": 1440}}
    _normalize_policy_payload(data)
    assert data.get("enabled") == 1               # 关键：仍然在顶层
    assert data["backup_strategy"]["enabled"] is True

    data2 = {"name": "p2", "type": "interval", "interval_minutes": 60}
    _normalize_policy_payload(data2)
    assert data2["backup_strategy"]["enabled"] is True   # 调度默认下发


def test_policy_update_persists_enabled():
    from core import models
    pid = models.create_protection_policy({"name": "启停", "enabled": 0})
    assert models.get_protection_policy(pid)["enabled"] in (0, False)
    models.update_protection_policy(pid, {"enabled": 1})
    assert bool(models.get_protection_policy(pid)["enabled"]) is True
