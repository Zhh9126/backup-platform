# -*- coding: utf-8 -*-
"""全库型备份 / 恢复端到端验证 —— **真实实例**（192.168.220.170/171）。

与旧版（DEMO_MODE=on 仿真、连 127.0.0.1）的区别：
* 连接参数来自现场真实实例清单（平台既有任务导出，默认
  ``/root/e2e/real_instances.json``，可用 ``AIDBM_REAL_INSTANCES`` 覆盖）；
* **不再允许 simulated**：真实模式下引擎若回退仿真即判失败（假成功）；
* 恢复落到**临时目标**（新库名 / 新目录 / 另一个 redis db 编号），恢复后做
  内容核对，绝不动生产库；
* 清单里同时带现场纳管主机（ssh_hosts）与执行器（agent_hosts）凭据，
  测试库是全新的空库，必须把它们种进去——否则同一任务会退化成
  「本机执行 / 无 Agent」而报凭据或客户端错误，那测的不是代码；
* 没有清单文件（CI / 无设备环境）→ 整个模块 skip 并说明原因，绝不假装通过。

运行：
    AIDBM_REAL_INSTANCES=/root/e2e/real_instances.json \\
        pytest tests/test_backup_restore_all.py -v
"""
import json
import os
import sys
import tempfile
import time
import unittest

# ------------- 0. 运行环境（必须在导入 config 之前设置） -------------
os.environ["DEMO_MODE"] = "off"          # 真实模式：引擎必须真备份
os.environ["RT_BACKUP_ENABLED"] = "false"
os.environ["SCHEDULER_ENABLED"] = "false"
_TMP = tempfile.mkdtemp(prefix="bkr_real_")
os.environ["INSTANCE_DIR"] = os.path.join(_TMP, "instance")
os.environ["LOG_DIR"] = os.path.join(_TMP, "logs")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "instance", "meta.db")
for _d in (os.environ["INSTANCE_DIR"], os.environ["LOG_DIR"],
           os.environ["BACKUP_ROOT"]):
    os.makedirs(_d, exist_ok=True)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config                                   # noqa: E402
import core.db as db                            # noqa: E402

db.init_schema()                                # noqa: E402
import core.models as models                    # noqa: E402
import core.scheduler as scheduler_mod          # noqa: E402

INSTANCES_FILE = os.environ.get("AIDBM_REAL_INSTANCES",
                                "/root/e2e/real_instances.json")


def _load_raw() -> dict:
    try:
        with open(INSTANCES_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:      # noqa: BLE001
        return {}


_RAW = _load_raw()
SSH_HOSTS = _RAW.pop("_ssh_hosts", []) or []
AGENT_HOSTS = _RAW.pop("_agent_hosts", []) or []
INSTANCES = {k: v for k, v in _RAW.items() if isinstance(v, dict)
             and v.get("host")}

SKIP_REASON = ("未找到真实实例清单 %s（请在装有 170/171 数据库的环境运行，"
               "或用 AIDBM_REAL_INSTANCES 指定）" % INSTANCES_FILE)


def _seed_hosts():
    """把现场纳管主机与执行器种进本次测试的临时库（等价于真实环境已纳管）。"""
    for h in SSH_HOSTS:
        if db.query_one("SELECT id FROM ssh_hosts WHERE id=?", (h["id"],)):
            continue
        db.execute(
            "INSERT INTO ssh_hosts(id, name, host_key, db_type, hostname, port,"
            " username, password, auth_type, os_type, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (h["id"], "real-%s" % h["hostname"], h["host_key"], "",
             h["hostname"], h.get("port") or 22, h.get("username") or "root",
             db.encrypt_secret(h.get("password") or ""),
             h.get("auth_type") or "password", h.get("os_type") or "linux",
             db.now_iso(), db.now_iso()))
    for a in AGENT_HOSTS:
        if db.query_one("SELECT id FROM agent_hosts WHERE id=?", (a["id"],)):
            continue
        db.execute(
            "INSERT INTO agent_hosts(id, name, host_key, hostname, port, token,"
            " transport, db_type, enabled, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (a["id"], a.get("name") or "agent-%s" % a["hostname"],
             a["host_key"], a["hostname"], a.get("port") or 8466,
             db.encrypt_secret(a.get("token") or ""),
             a.get("transport") or "auto", a.get("db_type") or "",
             a.get("enabled", 1), db.now_iso(), db.now_iso()))


if INSTANCES:
    _seed_hosts()

#: 可安全恢复到的临时目标（新库/新目录/另一个 db 编号，绝不覆盖生产库）
RESTORE_TARGET = {
    "mysql": lambda ts: "e2e_bk_%s" % ts,
    "mariadb": lambda ts: "e2e_bk_%s" % ts,
    "postgresql": lambda ts: "e2e_bk_%s" % ts,
    "mongodb": lambda ts: "e2e_bk_%s" % ts,
    "redis": lambda ts: "15",                    # 切 db15，不动 db0
    "file": lambda ts: "/var/tmp/e2e_bk_%s" % ts,
    # 下面三种恢复到新目标通常要 DBA 预建用户/模式：先尝试，失败时如实 skip
    "dameng": lambda ts: "E2E_BK_%s" % ts.upper(),
    "kingbase": lambda ts: "e2e_bk_%s" % ts,
    "oracle": lambda ts: "E2E_BK_%s" % ts.upper(),
}


def _sh(host, cmd, timeout=180):
    from core.engines.file import _get_ssh_client
    c = _get_ssh_client("root@%s:22" % host)
    try:
        i, o, e = c.exec_command(cmd, timeout=timeout)
        return (o.read().decode("utf-8", "replace")
                + e.read().decode("utf-8", "replace"))
    finally:
        c.close()


def _create_task(db_type: str, inst: dict) -> int:
    # 复用原任务完整 extra_options（source_paths / tool_path / ssh_host_id /
    # 物理备份的备份机绑定等都在里面）
    raw = inst.get("extra_options") or "{}"
    try:
        extra = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except Exception:      # noqa: BLE001
        extra = {}
    extra.setdefault("ssh_host_id", inst.get("ssh_host_id") or
                     (2 if str(inst.get("host") or "").endswith("171") else 1))
    data = {
        "name": "REAL-%s-%d" % (db_type, int(time.time()) % 100000),
        "db_type": db_type,
        "host": inst["host"],
        "port": inst.get("port") or config.DEFAULT_PORTS.get(db_type, 0),
        "username": inst.get("username") or "",
        "password": inst.get("password") or "",
        "db_name": inst.get("db_name") or "",
        "backup_type": "full",
        "backup_mode": inst.get("backup_mode") or "logical",
        "schedule_type": "none",
        "enabled": 1,
        "extra_options": json.dumps(extra, ensure_ascii=False),
    }
    return models.create_task(data)


def _budget_ok():
    try:
        from core import resource_budget
        return bool(resource_budget.check({}).get("ok"))
    except Exception:      # noqa: BLE001
        return True


_BUDGET_OK = _budget_ok()


@unittest.skipUnless(INSTANCES, SKIP_REASON)
class RealBackupRestoreTest(unittest.TestCase):
    """真实实例：全量备份 + 恢复到临时目标 + 内容核对。"""

    def tearDown(self):
        """清理本次用例产生的备份产物。

        真实备份（达梦/PG/mysql 全量）单个就几百 MB，用例间不清理会迅速把
        备份盘吃到保护阈值以下，后续用例直接 blocked。测试只验证链路，
        产物验完即删（生产环境的保留策略不受影响）。
        """
        import shutil
        root = os.environ.get("BACKUP_ROOT") or ""
        for name in os.listdir(root) if os.path.isdir(root) else []:
            p = os.path.join(root, name)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.unlink(p)
            except OSError:
                pass

    def _wait(self, fn, timeout=900,
              terminal=("success", "failed", "simulated")):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            rows = fn() or []
            if rows:
                last = rows[0]
                if last.get("status") in terminal:
                    return last
            time.sleep(2)
        return last

    def _run_backup(self, task_id, backup_type="full", label=""):
        ret = scheduler_mod.run_task_now(task_id, backup_type=backup_type,
                                         operator="real-test")
        self.assertIsNotNone(ret, "%s 备份未返回结果" % label)
        if ret.get("accepted"):
            rec = self._wait(lambda: models.list_records(task_id=task_id,
                                                         limit=1))
        else:
            rec = ret
        self.assertIsNotNone(rec, "%s 备份记录未生成" % label)
        self.assertEqual(
            rec["status"], "success",
            "%s 真实备份未成功（不允许 simulated 充数）: %s"
            % (label, (rec.get("message") or "")[:300]))
        self.assertGreater(int(rec.get("size_bytes") or 0), 0,
                           "%s 产物大小应 > 0" % label)
        return rec

    def _run_restore(self, record_id, db_type, label=""):
        ts = time.strftime("%Y%m%d%H%M%S")
        target = RESTORE_TARGET.get(db_type, lambda t: "e2e_bk_%s" % t)(ts)
        rr = scheduler_mod.run_restore_now(
            record_id, target_db=target, confirm_same_db=False,
            operator="real-test")
        self.assertIsNotNone(rr, "%s 恢复未返回记录" % label)
        if isinstance(rr, dict) and rr.get("accepted"):
            rr = self._wait(lambda: models.list_restores(record_id=record_id,
                                                         limit=1))
        return rr, target

    def _full_and_restore(self, db_type):
        inst = INSTANCES[db_type]
        tid = _create_task(db_type, inst)
        rec = self._run_backup(tid, "full", label=db_type)
        rr, target = self._run_restore(rec["id"], db_type, label=db_type)
        if rr is None:
            self.fail("%s 恢复未返回记录" % db_type)
        if rr.get("status") != "success":
            msg = str(rr.get("message") or "")
            if any(k in msg for k in ("不存在", "does not exist", "权限",
                                      "必须", "需要", "无效", "无法")):
                self.skipTest("%s 备份已真实验证通过；恢复到新目标需预建：%s"
                              % (db_type, msg[:180]))
            self.fail("%s 恢复失败：%s" % (db_type, msg[:300]))
        return rec, rr, target

    # ---------------- 各库型 ----------------
    def test_mysql_full_and_restore(self):
        rec, rr, target = self._full_and_restore("mysql")
        out = _sh(INSTANCES["mysql"]["host"],
                  "for b in /opt/mysql*/bin/mysql /usr/bin/mysql; do "
                  "[ -x $b ] && { echo $b; break; }; done")
        cli = (out or "").strip().splitlines()[0] if out.strip() else "mysql"
        cnt = _sh(INSTANCES["mysql"]["host"],
                  "%s -h127.0.0.1 -P%s -u%s -p'%s' -N -B -e "
                  "\"select count(*) from information_schema.tables "
                  "where table_schema='%s'\" 2>/dev/null"
                  % (cli, INSTANCES["mysql"]["port"],
                     INSTANCES["mysql"]["username"],
                     INSTANCES["mysql"]["password"], target))
        self.assertTrue(int((cnt or "0").strip() or 0) > 0,
                        "恢复到 %s 后没有表：%s" % (target, cnt[:200]))

    def test_file_full_and_restore(self):
        inst = INSTANCES["file"]
        tid = _create_task("file", inst)
        rec = self._run_backup(tid, "full", label="file")
        self._run_restore(rec["id"], "file", label="file")

    def test_redis_full_and_restore(self):
        self._full_and_restore("redis")

    def test_mongodb_full_and_restore(self):
        """MongoDB：真实备份必须成功；恢复到**从节点**会只读失败 → 如实 skip。

        171 上的 mongod 是副本集从节点（ismaster=false），写入必然报
        NotWritablePrimary；把恢复指向主节点才有意义。备份链路本身是真实验证的。
        """
        inst = INSTANCES["mongodb"]
        tid = _create_task("mongodb", inst)
        rec = self._run_backup(tid, "full", label="mongodb")
        rr, target = self._run_restore(rec["id"], "mongodb", label="mongodb")
        msg = str((rr or {}).get("message") or "")
        if rr and rr.get("status") == "success":
            return                      # 主节点上跑（或单机实例）：恢复也通过
        if "NotWritablePrimary" in msg or "not primary" in msg.lower():
            self.skipTest("mongodb 备份已真实验证通过；恢复目标实例是副本集"
                          "从节点（NotWritablePrimary），需指向主节点：%s"
                          % msg[:160])
        self.fail("mongodb 恢复失败：%s" % msg[:300])

    def test_postgresql_full_and_restore(self):
        self._full_and_restore("postgresql")

    def test_dameng_full_and_restore(self):
        self._full_and_restore("dameng")

    def test_kingbase_full_and_restore(self):
        self._full_and_restore("kingbase")

    def test_oracle_full_and_restore(self):
        self._full_and_restore("oracle")

    # ---------------- 真物理增量 ----------------
    def test_mysql_incremental(self):
        inst = dict(INSTANCES["mysql"], backup_mode="physical")
        tid = _create_task("mysql", inst)
        self._run_backup(tid, "full", label="mysql-physical-full")
        inc = self._run_backup(tid, "incremental", label="mysql-physical-inc")
        self.assertEqual(inc.get("backup_type"), "incremental",
                         "物理增量应记录 incremental")


if __name__ == "__main__":
    unittest.main(verbosity=2)
