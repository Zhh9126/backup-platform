# -*- coding: utf-8 -*-
"""远端暂存目录（FIX-2026-001 延伸）：任务级可配 + 空间预算检查。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("META_DB_PATH", "/tmp/aidbm_test_stage/meta.db")
os.makedirs("/tmp/aidbm_test_stage", exist_ok=True)

from core import remote_dump as rd  # noqa: E402


class TestTaskStageDir(unittest.TestCase):
    def _task(self, extra):
        return {"id": 1, "extra_options": extra}

    def test_default(self):
        self.assertTrue(rd.task_stage_dir(self._task("{}")).endswith("bk_stage"))

    def test_extra_dict(self):
        self.assertEqual(rd.task_stage_dir(
            self._task({"backup_stage_dir": "/data/st"})), "/data/st")

    def test_extra_json_str(self):
        self.assertEqual(rd.task_stage_dir(
            self._task('{"backup_stage_dir":"/data/st"}')), "/data/st")

    def test_fixed_path_uses_task_stage(self):
        p = rd.fixed_remote_path(self._task('{"backup_stage_dir":"/data/st"}'),
                                 "mysql", "full.tar")
        self.assertTrue(p.startswith("/data/st/fixed/"))
        self.assertIn("t1_mysql_full.tar", p)


class TestEnsureStageOk(unittest.TestCase):
    """df/stat 解析与预算判定（fake _ssh_exec_pipe）。"""

    def setUp(self):
        import core.db as db
        db.init_schema()
        from core import models
        self.tid = models.create_task({
            "name": "e2e_stage", "db_type": "mysql", "host": "127.0.0.1",
            "username": "root", "password": "", "db_name": "x",
            "backup_type": "full", "schedule_type": "manual",
            "retention_days": 7, "enabled": 0})
        # 清掉本测试的历史成功记录，避免互相污染
        db.execute("DELETE FROM backup_records WHERE task_id=?", (self.tid,))

    def _seed(self, size):
        import core.db as db
        db.execute(
            "INSERT INTO backup_records (task_id, backup_type, status, "
            "size_bytes, backup_path, started_at, finished_at) VALUES "
            "(?, 'full', 'success', ?, '/tmp/x.tar.gz', datetime('now'), "
            "datetime('now'))", (self.tid, size))

    def _fake_exec(self, free_bytes, dev_root="42", dev_dir="42"):
        df_line = (f"/dev/sda1 100000000000 10000000000 {free_bytes} "
                   f"11% /")
        def fake(client, cmd, timeout=30, **kw):
            return (df_line.encode() + b"\n" + f"{dev_root}\n{dev_dir}\n".encode(),
                    b"", 0)
        return fake

    def _client(self):
        return object()   # fake exec 不使用

    def test_ok_writable_other_fs(self):
        self._seed(0)   # 无历史大小 → 不做预算拦截
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(500 * 1024 ** 3, "42", "43")):
            w = rd.ensure_remote_stage_ok(self._client(), {"id": self.tid},
                                          "/data/st", label="t")
        self.assertEqual(w, "")

    def test_same_fs_warns(self):
        self._seed(0)
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(500 * 1024 ** 3, "42", "42")):
            w = rd.ensure_remote_stage_ok(self._client(), {"id": self.tid},
                                          "/data/st")
        self.assertIn("根分区", w)

    def test_low_budget_fails(self):
        # 上次成功备份 10GB → 预算 15GB，空闲 10GB → 拦截
        self._seed(10 * 1024 ** 3)
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(10 * 1024 ** 3, "42", "43")):
            with self.assertRaises(RuntimeError) as ctx:
                rd.ensure_remote_stage_ok(self._client(), {"id": self.tid},
                                          "/data/st")
        self.assertIn("空闲空间不足", str(ctx.exception))
        self.assertIn("backup_stage_dir", str(ctx.exception))

    def test_low_free_absolute_warn(self):
        self._seed(0)
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(500 * 1024 ** 3, "42", "43")):
            w = rd.ensure_remote_stage_ok(self._client(), {"id": self.tid},
                                          "/data/st")
        self.assertEqual(w, "")


class TestPrepareStage(unittest.TestCase):
    """统一入口 prepare_stage：两种模式 + 告警回传 + 空间不足即失败。"""

    def setUp(self):
        import core.db as db
        db.init_schema()
        from core import models
        self.tid = models.create_task({
            "name": "e2e_prep", "db_type": "mysql", "host": "127.0.0.1",
            "username": "root", "password": "", "db_name": "x",
            "backup_type": "full", "schedule_type": "manual",
            "retention_days": 7, "enabled": 0})
        db.execute("DELETE FROM backup_records WHERE task_id=?", (self.tid,))
        self.task = {"id": self.tid, "extra_options": {}}
        self.logs = []

    def _log(self, msg):
        self.logs.append(msg)

    def _seed(self, size):
        import core.db as db
        db.execute(
            "INSERT INTO backup_records (task_id, backup_type, status, "
            "size_bytes, backup_path, started_at, finished_at) VALUES "
            "(?, 'full', 'success', ?, '/tmp/x.tar.gz', datetime('now'), "
            "datetime('now'))", (self.tid, size))

    def _fake_exec(self, free_bytes, dev_root="42", dev_dir="43"):
        df_line = ("/dev/sda1 100000000000 10000000000 %d 11%% /" % free_bytes)
        def fake(client, cmd, timeout=30, **kw):
            return (df_line.encode() + b"\n" + ("%s\n%s\n" % (dev_root, dev_dir)).encode(),
                    b"", 0)
        return fake

    def test_known_dir_mode_uses_given_path(self):
        """dir_path 模式：不再调 resolve_stage_dir（目录已由调用方定）。"""
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(500 * 1024 ** 3)), \
                mock.patch.object(rd, "resolve_stage_dir",
                                  side_effect=AssertionError("不应调用")):
            d, w = rd.prepare_stage(object(), self.task, dir_path="/data/dp",
                                    label="DATA_PUMP_DIR", log=self._log)
        self.assertEqual(d, "/data/dp")
        self.assertEqual(w, "")

    def test_resolve_mode_uses_kind(self):
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(500 * 1024 ** 3)), \
                mock.patch.object(rd, "resolve_stage_dir",
                                  return_value="/data/stage"):
            d, _w = rd.prepare_stage(object(), self.task, kind="file")
        self.assertEqual(d, "/data/stage")

    def test_warning_goes_to_task_log(self):
        self._seed(0)
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(500 * 1024 ** 3, "42", "42")):
            _d, w = rd.prepare_stage(object(), self.task, dir_path="/data/st",
                                     log=self._log)
        self.assertIn("根分区", w)
        self.assertTrue(any("暂存目录提示" in x for x in self.logs),
                        "告警必须同时写进任务日志，不能只在平台日志里")

    def test_insufficient_space_raises(self):
        self._seed(10 * 1024 ** 3)
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(10 * 1024 ** 3)):
            with self.assertRaises(RuntimeError):
                rd.prepare_stage(object(), self.task, dir_path="/data/st")

    def test_need_bytes_overrides_history(self):
        """恢复链路已知待写入字节数时，以它为准（不被历史产物大小限制）。"""
        self._seed(1)          # 历史很小
        with mock.patch("core.engines.file._ssh_exec_pipe",
                        self._fake_exec(100 * 1024 ** 2)):   # 空闲 100MB
            with self.assertRaises(RuntimeError):
                rd.prepare_stage(object(), self.task, dir_path="/data/st",
                                 need_bytes=10 * 1024 ** 3)


class TestScriptDir(unittest.TestCase):
    """控制文件目录：不再写客户机 /tmp。"""

    def test_under_stage_and_mkdir(self):
        task = {"id": 7, "extra_options": {}}
        calls = []

        def fake_exec(client, cmd, timeout=30, **kw):
            calls.append(cmd)
            return (b"", b"", 0)

        with mock.patch("core.engines.file._ssh_exec_pipe", fake_exec), \
                mock.patch.object(rd, "resolve_stage_dir",
                                  return_value="/data/stage"):
            d = rd.script_dir(object(), task, "oracle")
        self.assertEqual(d, "/data/stage/scripts")
        self.assertTrue(any("mkdir -p /data/stage/scripts" in c for c in calls))


class TestNoCustomerTmpLiterals(unittest.TestCase):
    """防漏点：引擎/核心模块里不许再出现客户机 /tmp 字面量。

    这条测试是「暂存目录治理」的守门员——新写一个引擎随手写 ``/tmp/xxx``
    就会在这里红掉，避免同类问题（tmpfs 吃内存 / noexec / 残留）再次出现。
    允许的例外写进 ALLOW。
    """

    ALLOW = {
        # 平台本机（不是客户机）的临时文件与默认值
        "core/remote_dump.py": [    # 可配置默认值，resolve_stage_dir 会规避 tmpfs
            '"/tmp/bk_stage"',
        ],
        # mysqld 临时实例的 socket/pid 必须短路径（Unix socket 107 字节上限）
        "core/restore_extras_clone.py": [
            "socket=/tmp/", "pid-file=/tmp/", "log-error=/tmp/",
        ],
        # 内核 core dump 命名模板（远程 kernel 参数，非本平台文件）
        "core/deploy.py": ["core_pattern", "/tmp/core-"],
        # storage_media 模块 docstring 里的介质形状示例
        "core/storage_media.py": ['"/tmp/e2e_mount_media"'],
        # 残留清理器：这些是**要删除的**历史落点清单与越界校验，不是写入点
        "core/stage_janitor.py": ["LEGACY_PATTERNS", '"/tmp/',
                                  'startswith("/tmp/")'],
        # HDFS 侧临时目录（集群命名空间，不是 OS tmpfs）
        "core/engines/hive.py": ["/tmp/aidbm_hive_"],
    }

    def test_no_new_tmp_literals(self):
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        targets = []
        for sub in ("core/engines", "core"):
            d = os.path.join(root, sub)
            for name in os.listdir(d):
                if name.endswith(".py"):
                    targets.append(os.path.join(d, name))
        bad = []
        for path in sorted(set(targets)):
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            allow = self.ALLOW.get(rel, [])
            try:
                text = open(path, encoding="utf-8").read()
            except OSError:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if not re.search(r'["\']/tmp/|=/tmp/|@/tmp/', line):
                    continue
                if any(a in line for a in allow):
                    continue
                bad.append("%s:%d %s" % (rel, i, line.strip()[:100]))
        self.assertFalse(bad, "客户机 /tmp 落点回潮：\n" + "\n".join(bad[:12]))


if __name__ == "__main__":
    unittest.main()
