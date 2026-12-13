# -*- coding: utf-8 -*-
"""流式传输「尾部数据丢失」回归（2026-12-04 真机踩到）。

真机现象（192.168.220.171，/etc 归档）：
* 远端 tar rc=0，`written == 本地文件大小`，但 22MB 的归档只落了 19.2MB，
  tarfile 报 `unexpected end of data`；
* 根因在 `_ssh_exec_stream` 的收尾判据：
  `if sess.exit_status_ready() and not sess.recv_ready(): break`
  —— SSH 的 exit-status 请求很可能**先于** stdout 尾部数据到达
  （paramiko 缓冲区/内核缓冲/网络在途），此时 `recv_ready()` 为 False，
  循环直接退出，最后一块数据（实测 4.4MB，约一个网络窗口）被静默丢弃，
  而上层看到的是 rc=0 + 完整字节数，于是一个坏备份被当成成功。

本测试用可控的假 session 锁定"退出码先到、数据后到"这一顺序：
旧实现会写出 0 字节，新实现必须读到 EOF 才收尾。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CODEBUDDY_SAFE_DELETE_ENABLED", "0")

from core.engines import file as fe  # noqa: E402


class _FakeSession:
    """recv_ready 恒 False、exit_status_ready 恒 True 的"退出码先到"场景。"""

    def __init__(self, chunks, rc=0):
        self.chunks = list(chunks)
        self.rc = rc
        self.closed = False
        self.timeout = None

    def exec_command(self, cmd):
        pass

    def settimeout(self, t):
        self.timeout = t

    def recv_ready(self):
        return False          # 关键：缓冲区"看起来"空了（数据其实在途）

    def recv_stderr_ready(self):
        return False

    def recv_stderr(self, n):
        return b""

    def exit_status_ready(self):
        return True

    def recv(self, n):
        # paramiko 语义：读到 EOF 返回 b""
        return self.chunks.pop(0) if self.chunks else b""

    def recv_exit_status(self):
        return self.rc

    def close(self):
        self.closed = True


class _FakeTransport:
    def __init__(self, sess):
        self.sess = sess

    def is_active(self):
        return True

    def open_session(self):
        return self.sess


class _FakeClient:
    def __init__(self, sess):
        self.sess = sess

    def get_transport(self):
        return _FakeTransport(self.sess)

    def close(self):
        pass


@pytest.fixture()
def quiet(monkeypatch):
    """剥掉传输调优与操作日志依赖，聚焦收尾逻辑。"""
    monkeypatch.setattr(fe, "_tune_ssh_transport", lambda client: None, raising=False)
    monkeypatch.setattr(fe, "_remote_log_start",
                        lambda *a, **k: 0.0, raising=False)
    monkeypatch.setattr(fe, "_remote_log_end",
                        lambda *a, **k: None, raising=False)


def test_tail_bytes_are_not_dropped_when_exit_status_arrives_first(tmp_path, quiet):
    payload = [b"A" * 1024, b"B" * 2048, b"C" * 512]
    sess = _FakeSession(payload)
    out = tmp_path / "dump.bin"
    with open(out, "wb") as f:
        r = fe._ssh_exec_stream(_FakeClient(sess), "tar -cf - /etc",
                                out_file=f, timeout=0, idle_timeout=60)
    data = out.read_bytes()
    assert len(data) == 1024 + 2048 + 512, "尾部数据被丢弃"
    assert data == b"A" * 1024 + b"B" * 2048 + b"C" * 512
    assert r["written"] == len(data)
    assert r["rc"] == 0


def test_tail_drain_also_updates_digest(tmp_path, quiet):
    payload = [b"x" * 100, b"y" * 200]
    sess = _FakeSession(payload)
    out = tmp_path / "d.bin"
    with open(out, "wb") as f:
        r = fe._ssh_exec_stream(_FakeClient(sess), "cat big",
                                out_file=f, timeout=0, want_digest=True)
    import hashlib
    assert r["sha256"] == hashlib.sha256(b"x" * 100 + b"y" * 200).hexdigest()


def test_no_output_still_returns_empty(tmp_path, quiet):
    sess = _FakeSession([])
    out = tmp_path / "e.bin"
    with open(out, "wb") as f:
        r = fe._ssh_exec_stream(_FakeClient(sess), "true", out_file=f, timeout=0)
    assert r["written"] == 0 and os.path.getsize(out) == 0
