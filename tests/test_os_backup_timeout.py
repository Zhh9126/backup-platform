# -*- coding: utf-8 -*-
"""整机备份超时策略回归（现场：7200s 硬超时把「已收 7.9GB 仍在跑」的备份砍掉）。

要点：
1. `_ssh_exec_pipe_to_file` 必须把 timeout / idle_timeout / progress_cb 透传给底层流；
2. OS 备份读 config 的总时长与停滞阈值（默认总时长不限、停滞 900s）；
3. 超时/停滞的失败消息要带「已保存断点，重试从断点继续」的可执行指引。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import core.engines.file as fe
import core.os_backup as ob


def test_pipe_to_file_passes_idle_and_progress(monkeypatch, tmp_path):
    """落盘通道透传 idle_timeout / progress_cb / timeout（缺一不可）。"""
    captured = {}

    def fake_stream(client, cmd, **kw):
        captured.update(kw)
        return {"written": 12, "offset": 0, "rc": 0, "err": "", "cost": 0.1,
                "sha256": "", "speed_mbps": 1.0}

    monkeypatch.setattr(fe, "_ssh_exec_stream", fake_stream)
    cb = lambda *a: None                                    # noqa: E731
    fe._ssh_exec_pipe_to_file(None, "tar -cf - /", str(tmp_path / "a.tar"),
                              timeout=0, idle_timeout=901,
                              progress_cb=cb, progress_every=20.0)
    assert captured["timeout"] == 0
    assert captured["idle_timeout"] == 901
    assert captured["progress_cb"] is cb
    assert captured["progress_every"] == 20.0


def test_os_backup_timeout_defaults(monkeypatch):
    """默认不限总时长、停滞 900s（可被环境变量覆盖）。"""
    assert isinstance(config.OS_BACKUP_TIMEOUT_SEC, int)
    assert config.OS_BACKUP_TIMEOUT_SEC == 0
    assert config.OS_BACKUP_IDLE_TIMEOUT_SEC >= 300


def test_remote_backup_uses_config_timeouts(monkeypatch):
    """create_remote_backup 不再写死 7200，而是用配置值 + 进度回调。"""
    monkeypatch.setattr(config, "OS_BACKUP_TIMEOUT_SEC", 0, raising=False)
    monkeypatch.setattr(config, "OS_BACKUP_IDLE_TIMEOUT_SEC", 777, raising=False)
    got = {}

    class _Cli:
        def close(self):
            pass

    import core.remote_dump as rd
    import core.stream_pool as sp
    import core.stream_resume as sres
    monkeypatch.setattr(rd, "_connect", lambda host: _Cli())
    monkeypatch.setattr(rd, "remote_exec_capture",
                        lambda *a, **k: {"returncode": 0, "stdout": "DIR"})
    monkeypatch.setattr(ob, "remote_dump", rd, raising=False)

    def fake_pipe(client, cmd, out_path, **kw):
        got.update(kw)
        raise ValueError("SSH 命令超时（7200s，已收 7.9 GB）")

    monkeypatch.setattr(fe, "_ssh_exec_pipe_to_file", fake_pipe)
    monkeypatch.setattr(ob, "_build_remote_tar_args", lambda *a, **k: "tar -cf - /")
    monkeypatch.setattr(ob, "_merged_excludes", lambda *a, **k: [])
    monkeypatch.setattr(ob, "_probe_tar_flavor", lambda *a, **k: "gnu")
    import pathlib
    import tempfile
    monkeypatch.setattr(ob, "_root", lambda: pathlib.Path(tempfile.mkdtemp(prefix="osbk_")))
    monkeypatch.setattr(sp, "pool_tee_for_task", lambda *a, **k: (None, None))
    monkeypatch.setattr(sres, "load", lambda *a, **k: None)
    monkeypatch.setattr(sres, "source_fingerprint", lambda *a, **k: "fp")
    monkeypatch.setattr(ob, "db", type("D", (), {
        "execute": staticmethod(lambda *a, **k: None),
    }))
    monkeypatch.setattr(ob, "time", type("T", (), {
        "time": staticmethod(lambda: 0.0), "sleep": staticmethod(lambda *a: None),
    }))

    outer_calls = []

    def outer_cb(written, speed, elapsed):
        outer_calls.append((written, speed))

    host = {"hostname": "10.0.0.9", "port": 22, "username": "root",
            "host_key": "root@10.0.0.9:22"}
    try:
        ob.create_remote_backup(host, "/", label="整机", excludes=["/proc"],
                                record_id=None, progress_cb=outer_cb)
    except ValueError as exc:                               # 期望：被转成带指引的失败
        msg = str(exc)
        assert "断点" in msg and "重试" in msg, msg
    else:
        raise AssertionError("应当抛出带指引的错误")

    # 外部进度回调在 _report 里被转发（不能因内部上报而丢失）
    got["progress_cb"](1024, 2.5, 3.0)
    assert outer_calls == [(1024, 2.5)], outer_calls

    assert got["timeout"] == 0, got
    assert got["idle_timeout"] == 777, got
    assert callable(got.get("progress_cb")), got
