# -*- coding: utf-8 -*-
"""Agent 文件事件流（inotify）回归测试。

背景：文件"实时同步"若只靠平台定时扫指纹，扫描间隔内的多次改写只保留最后
状态（此前文档已如实标注该边界）。Agent 侧用 inotify 记录每一次事件，平台
按 seq 续拉做真 CDC。这里直接测 _InotifyWatcher（不启 HTTP，跑得快）。
"""
import importlib.util
import os
import shutil
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_agent_module():
    path = os.path.join(ROOT, "agent", "backup_agent.py")
    spec = importlib.util.spec_from_file_location("aidbm_backup_agent", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def agent_mod():
    return _load_agent_module()


@pytest.fixture
def watch_dir():
    d = tempfile.mkdtemp(prefix="fsw_")
    os.makedirs(os.path.join(d, "sub", "deep"), exist_ok=True)
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_inotify_supported_on_linux(agent_mod):
    """Linux 必须有 inotify；不支持要如实自报 False（平台据此降级）。"""
    w = agent_mod._InotifyWatcher()
    st = w.status()
    assert st["supported"] is True, "Linux 环境应支持 inotify"


def test_watch_records_create_modify_delete(agent_mod, watch_dir):
    w = agent_mod._InotifyWatcher()
    try:
        st = w.start([watch_dir])
        assert st["running"] is True
        assert st["watched_dirs"] >= 3, "应递归监听 sub/deep"

        target = os.path.join(watch_dir, "a.txt")
        with open(target, "w") as f:
            f.write("v1")
        time.sleep(0.5)
        os.remove(target)
        time.sleep(0.6)

        ev = w.events(since=0, limit=1000)
        items = ev["events"]
        assert items, "必须产生事件"
        assert any(e["path"].endswith("/a.txt") for e in items)
        kinds = {e["ev"] for e in items if e["path"].endswith("/a.txt")}
        assert "create" in kinds or "close_write" in kinds
        assert "delete" in kinds
    finally:
        w.stop()


def test_watch_catches_new_subdir_files(agent_mod, watch_dir):
    """新建目录必须自动补挂，否则目录内后续变化全部漏掉。"""
    w = agent_mod._InotifyWatcher()
    try:
        w.start([watch_dir])
        newdir = os.path.join(watch_dir, "created_later")
        os.makedirs(newdir, exist_ok=True)
        time.sleep(0.6)
        with open(os.path.join(newdir, "n.txt"), "w") as f:
            f.write("nested")
        time.sleep(0.8)
        paths = [e["path"] for e in w.events(since=0)["events"]]
        assert any(p.endswith("/created_later/n.txt") for p in paths), paths
    finally:
        w.stop()


def test_events_since_is_incremental(agent_mod, watch_dir):
    """since 续拉：不重复、不漏。"""
    w = agent_mod._InotifyWatcher()
    try:
        w.start([watch_dir])
        with open(os.path.join(watch_dir, "one.txt"), "w") as f:
            f.write("1")
        time.sleep(0.6)
        first = w.events(since=0)
        nxt = first["next"]
        assert nxt > 0

        with open(os.path.join(watch_dir, "two.txt"), "w") as f:
            f.write("2")
        time.sleep(0.6)
        second = w.events(since=nxt)
        seqs2 = [e["seq"] for e in second["events"]]
        assert seqs2 and all(s > nxt for s in seqs2)
        assert not (set(seqs2) & {e["seq"] for e in first["events"]})
        assert any(e["path"].endswith("/two.txt") for e in second["events"])
    finally:
        w.stop()


def test_stop_marks_not_running(agent_mod, watch_dir):
    w = agent_mod._InotifyWatcher()
    w.start([watch_dir])
    assert w.status()["running"] is True
    out = w.stop()
    assert out["running"] is False
    assert w.status()["running"] is False


def test_start_merges_paths_idempotently(agent_mod, watch_dir):
    """重复 start 不重置 seq（否则平台已消费位点会错乱）。"""
    w = agent_mod._InotifyWatcher()
    try:
        w.start([watch_dir])
        with open(os.path.join(watch_dir, "x.txt"), "w") as f:
            f.write("x")
        time.sleep(0.5)
        seq_before = w.events(since=0)["seq"]
        st = w.start([watch_dir])
        assert st["seq"] == seq_before
        assert st["running"] is True
    finally:
        w.stop()
