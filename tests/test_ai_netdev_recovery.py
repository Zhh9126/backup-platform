# -*- coding: utf-8 -*-
"""AI 大模型恢复 / 网络设备恢复 数据源与安全守卫（2026-11-28）。

此前恢复中心这两类是空列表：
- AI 只有保护计划表和 last_result（下次运行就覆盖），没有「组恢复点」记录；
- 网络设备配置备份在 netdev_backups，未接入 recovery_catalog。

本轮补：ai_backup_records 表 + run_plan 落库 + catalog 分支 + 恢复接口；
netdev 接 catalog + 导出恢复 + **完整性守卫**（原文件不可达时拒绝，而不是
导出一份截断的预览冒充成功）。
"""
import json
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="ai_netdev_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import ai_protection, recovery_catalog  # noqa: E402
import core.netdev as netdev  # noqa: E402


def _group_report(ok=True, path="", size=0):
    return {"ok": ok, "drift_ok": True, "epoch": "2026-11-28T10:00:00",
            "consistency": "跨层一致" if ok else "存在失败成员",
            "drift_sec": 3,
            "members": [{"task_id": 1, "layer": "weights", "status": "success",
                         "record_id": None, "artifact_path": path,
                         "size_bytes": size}]}


def test_group_record_persisted_and_listed():
    ai_protection.init_schema()
    gid = ai_protection._persist_group_record(
        {"id": 7, "name": "计划A"}, _group_report(), "ut")
    rec = ai_protection.get_group_record(gid)
    assert rec and rec["plan_name"] == "计划A"
    assert os.path.exists(rec["artifact_path"]), "清单 JSON 必须落盘"
    listed = ai_protection.list_group_records(plan_id=7)
    assert any(r["id"] == gid for r in listed)


def test_failed_group_excluded_from_catalog():
    bad = ai_protection._persist_group_record(
        {"id": 8, "name": "计划B"}, _group_report(ok=False), "ut")
    rec = ai_protection.get_group_record(bad)
    assert rec["status"] == "failed"
    items = recovery_catalog.catalog("ai", size=50)["items"]
    assert all(str(i["source_id"]) != str(bad) for i in items)


def test_restore_group_unpacks_zst(tmp_path=None):
    """成员产物是 .tar.gz.zst 时必须解包，而不是把压缩包当产物拷过去。"""
    import tarfile

    import zstandard as zstd
    src = os.path.join(_TMP, "weights")
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "model.bin"), "wb") as f:
        f.write(b"W" * 100)
    plain = os.path.join(_TMP, "pkg.tar.gz")
    with tarfile.open(plain, "w:gz") as tar:
        tar.add(src, arcname="weights")
    zst_path = plain + ".zst"
    with open(plain, "rb") as fi, open(zst_path, "wb") as fo:
        zstd.ZstdCompressor().copy_stream(fi, fo)
    os.unlink(plain)

    gid = ai_protection._persist_group_record(
        {"id": 9, "name": "计划C"}, _group_report(path=zst_path, size=123), "ut")
    out = os.path.join(_TMP, "restored")
    res = ai_protection.restore_group(gid, target_dir=out)
    assert res["restored"], res
    hit = os.path.join(out, "weights", "weights", "model.bin")
    alt = os.path.join(out, "weights", "model.bin")
    assert os.path.exists(hit) or os.path.exists(alt), "zst 未被解包"


def _insert_netdev(size=100, preview_len=40, loc=""):
    db.execute("""CREATE TABLE IF NOT EXISTS netdev_backups (
        id INTEGER PRIMARY KEY AUTOINCREMENT, device_id INTEGER, device_name TEXT,
        device_ip TEXT, device_type TEXT, vendor TEXT, target_type TEXT,
        target_location TEXT, file_name TEXT, file_size INTEGER, sha256 TEXT,
        status TEXT, error_message TEXT, duration_sec REAL, commands_run TEXT,
        content_preview TEXT, created_by TEXT, created_at TEXT)""")
    return db.execute(
        "INSERT INTO netdev_backups(device_id,device_name,device_ip,device_type,"
        "vendor,target_type,target_location,file_name,file_size,sha256,status,"
        "error_message,duration_sec,commands_run,content_preview,created_by,"
        "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (1, "sw-ut", "10.0.0.1", "switch", "hw", "local", loc, "sw-ut.cfg",
         size, "x", "success", "", 0.1, "display cur", "P" * preview_len,
         "ut", db.now_iso()))


def test_netdev_catalog_lists_backup():
    bid = _insert_netdev()
    items = recovery_catalog.catalog("netdev", size=20)["items"]
    hit = [i for i in items if str(i["source_id"]) == str(bid)]
    assert hit, "网络设备配置备份必须出现在恢复目录"
    assert hit[0]["db_type"] == "netdev"


def test_netdev_content_incomplete_is_flagged():
    """原文件不可达 → 必须标 complete=False（不能静默当完整配置）。"""
    bid = _insert_netdev(size=8845, preview_len=4000,
                         loc="/nonexistent/win/path/sw-ut.cfg")
    info = netdev.get_backup_content_info(bid)
    assert info["complete"] is False
    assert info["source"] == "preview"
    assert "不可达" in info["reason"]


def test_netdev_content_complete_when_file_exists():
    p = os.path.join(_TMP, "sw-full.cfg")
    with open(p, "w", encoding="utf-8") as f:
        f.write("hostname sw-full\n")
    bid = _insert_netdev(size=18, loc=p)
    info = netdev.get_backup_content_info(bid)
    assert info["complete"] is True
    assert "sw-full" in info["content"]
