# -*- coding: utf-8 -*-
"""Agent 通道 binlog 采集回归（不依赖真实 Agent / 数据库）。

覆盖：
- 通道探测失败时的可用性判定（不静默降级）；
- 首轮拉取落盘 + 位点 = 本地已落盘字节；
- 源端轮转后：旧段可封存、正在写的 tail **绝不封存**；
- 位点文件被源库清理时的缺口如实记录；
- 增量拉取只追加新字节（不重传、不截断）。
"""
import os
import types

import pytest

from core.cdc.agent_mysql_binlog import AgentMySQLBinlogDaemon
from core.rt_backup.repo import LogRepository
from core.rt_backup.types import KIND_DB_LOG


class FakeTransport:
    """模拟 AgentTransport：exec 走 SQL/命令文本，file_get_range 按偏移取字节。"""

    def __init__(self, files: dict, datadir: str = "/tmp/fakedata"):
        self.files = files
        self.datadir = datadir
        self.calls = []
        self.closed = False

    def exec(self, cmd, timeout=30):
        self.calls.append(cmd)
        out = ""
        if "datadir" in cmd:
            out = "datadir\t%s\n" % self.datadir
        elif "SHOW BINARY LOGS" in cmd:
            out = "".join("Log_name\tFile_size\tEncrypted\n")
            out = "".join("%s\t%d\tNo\n" % (n, len(d)) for n, d in self.files.items())
        elif "SHOW MASTER STATUS" in cmd:
            names = sorted(self.files)
            out = "%s\t%d\t\t\t\t\n" % (names[-1], len(self.files[names[-1]]))
        elif "command -v" in cmd or "ls -1" in cmd:
            out = "/usr/bin/mysql\n"
        elif "FLUSH BINARY LOGS" in cmd:
            out = ""
        return {"rc": 0, "out": out.encode(), "err": b""}

    def fs(self, op, path, to="", mode=""):
        name = os.path.basename(path)
        if name not in self.files:
            return {"exists": False}
        return {"exists": True, "size": len(self.files[name])}

    def file_get_range(self, remote_path, local_path, offset=0,
                       limit=0, timeout=600):
        name = os.path.basename(remote_path)
        data = self.files.get(name)
        if data is None:
            raise AssertionError("拉取了不存在的段 %s" % name)
        take = data[offset:offset + limit if limit else None]
        with open(local_path, "ab") as fh:
            fh.write(take)
        return len(take)

    def close(self):
        self.closed = True


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    repo = LogRepository(4242, capture_kind=KIND_DB_LOG, root=str(tmp_path))
    task = {"id": 4242, "name": "ut-agent-cdc", "db_type": "mysql",
            "host": "10.0.0.9", "port": 3306, "username": "root",
            "password": "pw", "db_name": "app"}
    rt = types.SimpleNamespace(consistency="crash", log_retention_days=7,
                               mode="auto", engine="mysql",
                               capture_kind=KIND_DB_LOG)
    d = AgentMySQLBinlogDaemon(task, rt, repo)
    fake = FakeTransport({"mysql-bin.000001": b"A" * 300})

    monkeypatch.setattr(AgentMySQLBinlogDaemon, "channel",
                        staticmethod(lambda task: {"hostname": "10.0.0.9",
                                                   "port": 8466,
                                                   "transport": "agent",
                                                   "agent_token": "t"}))
    import core.agent_client as ac
    monkeypatch.setattr(ac, "AgentTransport", lambda *a, **kw: fake)
    d._fake = fake
    return d


@pytest.fixture
def repo_of(daemon):
    return daemon.repo


def test_channel_unavailable_is_reported(monkeypatch):
    monkeypatch.setattr(AgentMySQLBinlogDaemon, "channel", staticmethod(lambda t: None))
    ok, reason = AgentMySQLBinlogDaemon.is_available({"host": "1.2.3.4"})
    assert ok is False
    assert "Agent" in reason


def test_start_and_first_pull(daemon, repo_of):
    assert daemon.start() is True
    live = os.listdir(repo_of.live_dir())
    assert live == ["mysql-bin.000001"]
    assert os.path.getsize(os.path.join(repo_of.live_dir(), live[0])) == 300
    assert daemon.position["binlog_file"] == "mysql-bin.000001"
    assert daemon.position["binlog_pos"] == 300


def test_incremental_pull_appends_only_new_bytes(daemon, repo_of):
    daemon.start()
    path = os.path.join(repo_of.live_dir(), "mysql-bin.000001")
    daemon._fake.files["mysql-bin.000001"] += b"B" * 120
    daemon.tick()
    with open(path, "rb") as fh:
        data = fh.read()
    assert len(data) == 420
    assert data[:300] == b"A" * 300 and data[300:] == b"B" * 120


def test_rotation_seals_old_segment_but_never_tail(daemon, repo_of):
    daemon.start()
    daemon._fake.files["mysql-bin.000002"] = b"C" * 64      # 源端已轮转
    daemon.tick()
    sealed = []
    for day in os.listdir(os.path.join(repo_of.base, "sealed")):
        sealed += os.listdir(os.path.join(repo_of.base, "sealed", day))
    assert sealed == ["mysql-bin.000001"]
    assert os.listdir(repo_of.live_dir()) == ["mysql-bin.000002"]
    # tail 仍在 live 且未封存
    assert daemon._tail == "mysql-bin.000002"


def test_purged_position_is_reported_as_gap(daemon, repo_of):
    daemon.start()
    # 源端把 000001 清掉，只剩 000003（位点文件消失）
    daemon._fake.files = {"mysql-bin.000003": b"D" * 32}
    daemon.position["binlog_file"] = "mysql-bin.000001"
    daemon.tick()
    assert "已被源库清理" in daemon.degrade_reason


def test_stop_does_not_force_seal_tail(daemon, repo_of):
    daemon.start()
    daemon.stop()
    live = os.listdir(repo_of.live_dir())
    assert live == ["mysql-bin.000001"]
    assert daemon._fake.closed is True
