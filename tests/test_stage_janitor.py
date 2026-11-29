# -*- coding: utf-8 -*-
"""客户机暂存残留清理（stage_janitor）回归。

清理会 **rm -rf 客户机文件**，所以测试重点不是"能删"，而是**不能误删**：
  1. 只匹配白名单模式，暂存根自身永不入选；
  2. 只在暂存目录之下（或遗留项的 /tmp 之下）删除，越界一律跳过；
  3. dry_run 默认不删；
  4. mtime 未超龄的不动（避免删掉正在续传的产物）。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="stage_jan_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["SCHEDULER_ENABLED"] = "0"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from core import db, stage_janitor as sj  # noqa: E402


class FakeClient:
    def close(self):
        pass


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    db.init_schema()
    db.set_system_config(sj.CFG_MODE if hasattr(sj, "CFG_MODE") else
                         "stage_janitor_mode", "off")

    def _client_for(task):
        return FakeClient(), {"host_key": "root@10.0.0.9:22"}

    monkeypatch.setattr(sj, "_client_for", _client_for)
    monkeypatch.setattr(sj, "_stage_of", lambda c, t: "/data/stage")
    monkeypatch.setattr(sj, "_task_row", lambda tid: {
        "id": int(tid), "name": "t%d" % int(tid), "db_type": "mysql",
        "host": "10.0.0.9", "extra_options": "{}"})
    monkeypatch.setattr(sj, "_tasks", lambda tid: [
        {"id": 1, "name": "t1", "db_type": "mysql", "host": "10.0.0.9",
         "extra_options": "{}"}])
    yield


def _fake_list(entries, legacy=None):
    def _l(client, stage, age_hours):
        return list(entries)
    def _lg(client, age_hours):
        return list(legacy or [])
    return _l, _lg


def test_scan_returns_listing(monkeypatch):
    monkeypatch.setattr(sj, "_list_entries", _fake_list([
        {"path": "/data/stage/a.tar.gz", "size": 100, "mtime": "1"},
        {"path": "/data/stage/scripts/x.sql", "size": 10, "mtime": "1"},
    ])[0])
    monkeypatch.setattr(sj, "_list_legacy", _fake_list([], [
        {"path": "/tmp/dm_online_bkp_1.sql", "size": 90, "mtime": "1",
         "legacy": True}])[1])
    r = sj.scan(task_id=1, age_hours=24)
    assert r["ok"] is True
    assert r["total_bytes"] == 200
    assert r["tasks"][0]["count"] == 3


def test_dry_run_does_not_delete(monkeypatch):
    monkeypatch.setattr(sj, "_list_entries", _fake_list([
        {"path": "/data/stage/a.tar.gz", "size": 100, "mtime": "1"}])[0])
    monkeypatch.setattr(sj, "_list_legacy", _fake_list([], [])[1])
    called = []
    monkeypatch.setattr("core.engines.file._ssh_exec_pipe",
                        lambda *a, **k: called.append(a) or (b"", b"", 0))
    r = sj.clean(task_id=1, dry_run=True)
    assert r["dry_run"] is True
    assert not called, "dry_run 绝不能执行任何命令"


def test_clean_deletes_only_inside_stage(monkeypatch):
    """越界路径（/etc/passwd、暂存根自身）必须被跳过。"""
    monkeypatch.setattr(sj, "_list_entries", _fake_list([
        {"path": "/data/stage/ok.tar.gz", "size": 10, "mtime": "1"},
        {"path": "/data/stage", "size": 0, "mtime": "1"},          # 根自身
        {"path": "/etc/passwd", "size": 0, "mtime": "1"},          # 越界
    ])[0])
    monkeypatch.setattr(sj, "_list_legacy", _fake_list([], [])[1])
    cmds = []
    monkeypatch.setattr("core.engines.file._ssh_exec_pipe",
                        lambda client, cmd, timeout=30, **k:
                        cmds.append(cmd) or (b"", b"", 0))
    r = sj.clean(task_id=1, dry_run=False)
    joined = " ".join(cmds)
    assert "/data/stage/ok.tar.gz" in joined
    assert "/etc/passwd" not in joined
    assert "rm -rf /data/stage " not in joined          # 不删根
    assert r["removed"] == 1 and r["failed"] == 0


def test_legacy_only_under_tmp(monkeypatch):
    """遗留项只允许 /tmp 下的路径，别的目录一律跳过。"""
    monkeypatch.setattr(sj, "_list_entries", _fake_list([])[0])
    monkeypatch.setattr(sj, "_list_legacy", _fake_list([], [
        {"path": "/tmp/hc_1.sql", "size": 1, "mtime": "1", "legacy": True},
        {"path": "/data/important.sql", "size": 1, "mtime": "1",
         "legacy": True},
    ])[1])
    cmds = []
    monkeypatch.setattr("core.engines.file._ssh_exec_pipe",
                        lambda client, cmd, timeout=30, **k:
                        cmds.append(cmd) or (b"", b"", 0))
    sj.clean(task_id=1, dry_run=False)
    joined = " ".join(cmds)
    assert "/tmp/hc_1.sql" in joined
    assert "/data/important.sql" not in joined


def test_rm_failure_reported(monkeypatch):
    monkeypatch.setattr(sj, "_list_entries", _fake_list([
        {"path": "/data/stage/a.tar.gz", "size": 5, "mtime": "1"}])[0])
    monkeypatch.setattr(sj, "_list_legacy", _fake_list([], [])[1])
    monkeypatch.setattr("core.engines.file._ssh_exec_pipe",
                        lambda *a, **k: (b"", b"denied", 1))
    r = sj.clean(task_id=1, dry_run=False)
    assert r["ok"] is False and r["failed"] == 1 and r["removed"] == 0


def test_patterns_cover_known_artifacts():
    """白名单要覆盖各通道的真实产物名，否则新通道会被漏掉。"""
    for name in ("a.tar.gz", "b.part", "c.dmp", "d.sql", "e.rman", "f.cnf",
                 "xb_verify_1", "hotcopy_1", "scripts"):
        assert any(_match(name, p) for p in sj.PATTERNS), name


def _match(name, pattern):
    import fnmatch
    return fnmatch.fnmatch(name, pattern)


def test_auto_tick_off_by_default(monkeypatch):
    db.set_system_config("stage_janitor_mode", "off")
    r = sj.auto_tick()
    assert r["skipped"] is True and "off" in r["reason"]


def test_auto_tick_runs_when_auto(monkeypatch):
    db.set_system_config("stage_janitor_mode", "auto")
    db.set_system_config("stage_janitor_age_hours", "48")
    seen = {}
    monkeypatch.setattr(sj, "clean",
                        lambda **kw: seen.update(kw) or {"ok": True,
                                                         "removed": 3})
    r = sj.auto_tick()
    assert r["skipped"] is False
    assert seen["age_hours"] == 48 and seen["dry_run"] is False


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
