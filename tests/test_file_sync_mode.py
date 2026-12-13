# -*- coding: utf-8 -*-
"""文件同步「捕获方式」（poll / event）契约回归。

要点：
1. mode 只接受 poll / event，其他值报错（不静默落成 poll）
2. 切换捕获方式时重置事件位点（watch_seq/watch_epoch），避免用旧 seq 误判
3. 没有 Agent 时 event_capability 必须如实返回 supported=False + 具体原因，
   且不能抛异常（前端据此提示会回退轮询）
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="fs_mode_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["LOG_DIR"] = os.path.join(_TMP, "logs")
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ["AIDBM_TESTING"] = "1"

import pytest


@pytest.fixture(scope="module", autouse=True)
def _schema():
    from core import db
    db.init_schema()
    yield


def _mk_host():
    from core import ssh_hosts
    return ssh_hosts.create_host({
        "name": "模式测试机", "host_key": "root@10.9.9.9:22",
        "hostname": "10.9.9.9", "port": 22, "username": "root",
        "os_type": "linux", "auth_type": "key", "db_type": "",
    })


def _create(mode=None, host_id=None):
    from core import file_sync
    data = {"name": "模式测试", "ssh_host_id": host_id,
            "src_paths": ["/data/x"], "enabled": 1}
    if mode is not None:
        data["mode"] = mode
    return file_sync.create_task(data)


def test_default_mode_is_poll():
    from core import file_sync
    tid = _create()
    assert file_sync.get_task(tid)["mode"] == "poll"


def test_event_mode_accepted():
    from core import file_sync
    tid = _create(mode="event")
    assert file_sync.get_task(tid)["mode"] == "event"


def test_invalid_mode_rejected():
    from core import file_sync
    with pytest.raises(file_sync.FileSyncError):
        _create(mode="inotify")


def test_switch_mode_resets_watch_state():
    from core import db, file_sync
    tid = _create(mode="event")
    db.execute("UPDATE file_sync_tasks SET watch_seq=123, watch_epoch=456 WHERE id=?",
               (tid,))
    file_sync.update_task(tid, {"mode": "poll"})
    row = db.query_one(
        "SELECT mode, watch_seq, watch_epoch FROM file_sync_tasks WHERE id=?", (tid,))
    assert row["mode"] == "poll"
    assert int(row["watch_seq"]) == 0 and int(row["watch_epoch"]) == 0


def test_capability_without_agent_is_honest():
    """未注册 Agent 的机器：必须说清原因，且不抛异常。"""
    from core import file_sync
    hid = _mk_host()
    tid = _create(mode="event", host_id=hid)
    cap = file_sync.event_capability(file_sync.get_task(tid))
    assert cap["supported"] is False
    assert "Agent" in (cap["reason"] or ""), cap


def test_capability_without_host_is_honest():
    """本机任务（未指定纳管主机）：事件模式用不了，原因要明确。"""
    from core import file_sync
    tid = _create(mode="event")
    cap = file_sync.event_capability(file_sync.get_task(tid))
    assert cap["supported"] is False
    assert cap["reason"]


def test_partial_pull_failure_preserves_baseline_and_retries(monkeypatch, tmp_path):
    import hashlib
    import shutil
    import config
    from core import dedup_source, file_sync
    monkeypatch.setattr(config, "BACKUP_ROOT", str(tmp_path / "backups"))
    source = tmp_path / "source"
    source.mkdir()
    for name in ("a.txt", "b.txt"):
        (source / name).write_text(name)
    manifest = {"sources": [{"src_path": str(source), "files": {
        p.name: {"sha": hashlib.sha256(p.read_bytes()).hexdigest(), "size": p.stat().st_size}
        for p in source.iterdir()
    }}]}
    fail = [True]

    class Client:
        def open_sftp(self):
            return self

        def get(self, src, dst):
            if fail[0] and src.endswith("b.txt"):
                raise OSError("injected transfer failure")
            shutil.copyfile(src, dst)

        def close(self):
            pass

    monkeypatch.setattr(file_sync, "_ssh_client", lambda *a, **kw: Client())
    monkeypatch.setattr(dedup_source, "remote_file_manifest", lambda *a: manifest)
    tid = file_sync.create_task({"name": "failure retry", "src_paths": [str(source)]})
    first = file_sync.sync_once(tid)
    assert first["status"] == "failed"
    assert first["failed"] == 1
    assert not file_sync.get_task(tid)["manifest"]
    fail[0] = False
    second = file_sync.sync_once(tid)
    assert second["status"] == "synced"
    assert second["new"] == 2
    assert first["version_dir"] != second["version_dir"]
    assert file_sync.sync_once(tid)["status"] == "no_change"


def test_manual_and_scheduled_runs_share_guard(monkeypatch):
    from core import file_sync
    tid = _create()
    calls = []

    def run(task_id, force=False):
        with pytest.raises(file_sync.FileSyncError, match="正在同步"):
            file_sync.sync_once(task_id)
        calls.append(task_id)
        return {"status": "no_change"}

    monkeypatch.setattr(file_sync, "_sync_once", run)
    file_sync.sync_once(tid)
    assert calls == [tid]
    assert str(tid) not in file_sync._RUNNING
