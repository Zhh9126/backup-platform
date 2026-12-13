# -*- coding: utf-8 -*-
"""PITR 异名恢复安全门必须在任何写操作之前生效。

回归背景（2026-12-04 真机实测）：
    安全门原本位于「CREATE DATABASE + 全量导入」之后，异名请求会先把 dump 灌进去；
    而单库 dump 内含 `CREATE DATABASE 源库` 与 `USE 源库`，导入时 USE 生效，
    DROP/CREATE/INSERT 全部落回**源库**，等安全门返回"不支持"时源库已被覆盖
    （实测源库 7 行被改写成 3 行）。

本测试固化两点：
    1) 异名 + 有日志段 → 直接拒绝，且**不发生任何子进程写操作**；
    2) 异名 + 无日志段（纯全量）→ 导入前已把库名改写到目标库。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import restore_extras as rx  # noqa: E402


DUMP = """-- MySQL dump 10.13
-- Host: 127.0.0.1    Database: src_db
CREATE DATABASE /*!32312 IF NOT EXISTS*/ `src_db` /*!40100 DEFAULT CHARACTER SET utf8mb4 */;
USE `src_db`;
DROP TABLE IF EXISTS `t`;
CREATE TABLE `t` (`id` int PRIMARY KEY);
INSERT INTO `t` VALUES (1),(2),(3);
"""


def _make(tmp_path):
    dump = tmp_path / "backup.sql"
    dump.write_text(DUMP, encoding="utf-8")
    seg = tmp_path / "mysql-bin.000001"
    seg.write_bytes(b"\x00" * 128)
    return str(dump), str(seg)


def test_rename_target_with_segments_is_rejected_before_any_write(tmp_path, monkeypatch):
    dump, seg = _make(tmp_path)
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd)
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    monkeypatch.setattr(rx.subprocess, "run", fake_run)

    res = rx.mysql_pitr_restore(
        dump,
        "2026-12-04 19:07:41",
        {"host": "127.0.0.1", "port": 3309, "user": "root", "password": "",
         "db": "other_db", "segments": [{"path": seg, "start_pos": 4, "stop_pos": None}]},
    )

    assert res["ok"] is False
    assert "异名恢复不受支持" in res["message"]
    assert "源库未做任何改动" in res["message"]
    # 关键断言：一次写操作都不能发生（解压也不走 mysql）
    assert calls == [], "安全门被绕过：拒绝之前已执行子进程 %r" % (calls,)


def test_full_only_rename_rewrites_before_import(tmp_path, monkeypatch):
    dump, _ = _make(tmp_path)
    seen = []

    def fake_run(cmd, *a, **kw):
        seen.append((cmd, kw.get("stdin")))

        class R:
            returncode = 0
            stdout = "gtid_mode\tOFF\n"
            stderr = ""
        return R()

    monkeypatch.setattr(rx.subprocess, "run", fake_run)
    monkeypatch.setattr(rx, "_probe_target_gtid",
                        lambda t: {"ok": True, "gtid_mode": "OFF", "gtid_executed": ""})

    res = rx.mysql_pitr_restore(
        dump, "",
        {"host": "127.0.0.1", "port": 3309, "user": "root", "password": "",
         "db": "other_db", "segments": []},
    )

    assert res["ok"] is True
    # 导入命令的目标库参数必须是目标库名
    joined = [" ".join(c) for c, _ in seen]
    assert any("other_db" in j for j in joined), joined


def test_same_db_target_is_allowed(tmp_path, monkeypatch):
    dump, seg = _make(tmp_path)
    calls = []

    def fake_run(cmd, *a, **kw):
        calls.append(cmd)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    monkeypatch.setattr(rx.subprocess, "run", fake_run)
    monkeypatch.setattr(rx, "_probe_target_gtid",
                        lambda t: {"ok": True, "gtid_mode": "OFF", "gtid_executed": ""})

    res = rx.mysql_pitr_restore(
        dump, "2026-12-04 19:07:41",
        {"host": "127.0.0.1", "port": 3309, "user": "root", "password": "",
         "db": "src_db", "segments": [{"path": seg, "start_pos": 4, "stop_pos": None}]},
    )

    # 同名库不被安全门拦截（走正常导入 + 回放路径）
    assert res.get("ok") is True, res
    assert any("mysql" in c[0] for c in calls)
