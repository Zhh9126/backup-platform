# -*- coding: utf-8 -*-
"""Oracle PITR 入口与 RMAN 增量层级语义单测（2026-11-28 P0-1/P0-3）。

不触网：参数校验在建立 SSH 之前返回；层级语义通过替换 _run 捕获生成的
RMAN 脚本内容来断言。
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
_TMP = tempfile.mkdtemp(prefix="ora_pitr_test_")
atexit.register(shutil.rmtree, _TMP, True)
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, _BASE)

from core import db  # noqa: E402

db.init_schema()

from core.engines import get_engine  # noqa: E402
from core.engines.base import BackupType  # noqa: E402


def _task():
    return {
        "id": 9001, "name": "ut-oracle", "db_type": "oracle",
        "host": "127.0.0.1", "port": 1521, "username": "system",
        "password": "x", "db_name": "orcl", "backup_mode": "physical",
        "backup_type": "full", "extra_options": json.dumps({}),
    }


class PitrArgsTest(unittest.TestCase):
    def setUp(self):
        self.eng = get_engine("oracle", _task(), _TMP)

    def test_requires_time_or_scn(self):
        r = self.eng.rman_pitr_remote(confirm=True)
        self.assertFalse(r.success)
        self.assertIn("target_time", r.message)

    def test_bad_scn(self):
        r = self.eng.rman_pitr_remote(until_scn=-5, confirm=True)
        self.assertFalse(r.success)
        self.assertIn("SCN", r.message)
        r2 = self.eng.rman_pitr_remote(until_scn="abc", confirm=True)
        self.assertFalse(r2.success)

    def test_destructive_requires_confirm(self):
        r = self.eng.rman_pitr_remote(target_time="2026-11-28 10:00:00")
        self.assertFalse(r.success)
        self.assertIn("confirm", r.message)

    def test_dry_run_skips_confirm(self):
        # dry_run 不是破坏性操作：不应因为缺 confirm 被拦，而应继续往下
        # （本用例只断言"没有 confirm 报错"，不连网）
        r = self.eng.rman_pitr_remote(target_time="2026-11-28 10:00:00",
                                     dry_run=True)
        self.assertNotIn("confirm=true", r.message or "")

    def test_bad_time_format(self):
        r = self.eng.rman_pitr_remote(target_time="2026/11/28 10:00",
                                     confirm=True)
        self.assertFalse(r.success)
        self.assertIn("格式", r.message)


class LiveRecoveryGateTest(unittest.TestCase):
    """P1-1：Live Recovery 的安全门（未做真机，必须先拦住误操作）。"""

    def setUp(self):
        self.eng = get_engine("oracle", _task(), _TMP)

    def test_requires_confirm(self):
        r = self.eng.live_recovery()
        self.assertFalse(r.success)
        self.assertIn("confirm", r.message)

    def test_requires_allow_flag(self):
        r = self.eng.live_recovery(confirm=True)
        self.assertFalse(r.success)
        self.assertIn("allow_live_recovery", r.message)

    def test_latest_pitr_arg_accepted(self):
        """latest=True 用于回迁：不应再报「必须提供 target_time」。"""
        r = self.eng.rman_pitr_remote(latest=True, confirm=True)
        self.assertNotIn("必须提供 target_time", r.message or "")


class RmanLevelTest(unittest.TestCase):
    """增量 = L1（有 L0 时）；无 L0 时先建 L0；差异恒 L1。"""

    def setUp(self):
        self.out = os.path.join(_TMP, "out")
        os.makedirs(self.out, exist_ok=True)
        self.task = _task()
        self.eng = get_engine("oracle", self.task, _TMP)
        self.scripts = []
        # 替换：rman 存在性 + 真实执行
        import core.engines.oracle as ora
        self._old_which = ora.shutil.which
        ora.shutil.which = lambda n: "/usr/bin/rman" if n == "rman" else None
        self.eng._run = self._fake_run

    def tearDown(self):
        import core.engines.oracle as ora
        ora.shutil.which = self._old_which
        # 产物目录是引擎自己的 _output_dir（不是 self.out）：不清理会让
        # 「无 L0」用例看到上一条用例留下的 l0 文件而误判为 L1。
        d = self.eng._output_dir()
        for f in (os.listdir(d) if os.path.isdir(d) else []):
            try:
                os.unlink(os.path.join(d, f))
            except OSError:
                pass

    def _fake_run(self, cmd, timeout=0, env=None):
        for a in cmd:
            if str(a).startswith("@"):
                p = str(a)[1:]
                if os.path.isfile(p):
                    with open(p, encoding="utf-8") as f:
                        self.scripts.append(f.read())
        return {"returncode": 0, "stdout": "ok", "stderr": ""}

    def _last_level(self):
        self.assertTrue(self.scripts, "未捕获到 RMAN 脚本")
        txt = self.scripts[-1]
        if "INCREMENTAL LEVEL 1" in txt:
            return 1
        if "INCREMENTAL LEVEL 0" in txt:
            return 0
        return None

    def test_incremental_without_base_builds_l0(self):
        r = self.eng._backup_physical(BackupType.INCREMENTAL)
        self.assertTrue(r.success, r.message)
        self.assertEqual(self._last_level(), 0)
        self.assertIn("L0", r.message)

    def test_incremental_with_base_is_l1(self):
        # 先造一个 L0 产物（文件名带 l0），再跑增量 → 必须是 L1
        l0 = os.path.join(self.eng._output_dir(), "ora_bkp_t9001_l0_abc_1.bkp")
        os.makedirs(os.path.dirname(l0), exist_ok=True)
        with open(l0, "wb") as f:
            f.write(b"x" * 128)
        r = self.eng._backup_physical(BackupType.INCREMENTAL)
        self.assertTrue(r.success, r.message)
        self.assertEqual(self._last_level(), 1)

    def test_differential_always_l1(self):
        r = self.eng._backup_physical(BackupType.DIFFERENTIAL)
        self.assertTrue(r.success, r.message)
        self.assertEqual(self._last_level(), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
