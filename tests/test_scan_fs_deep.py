# -*- coding: utf-8 -*-
"""特殊恢复（scan-fs）深度优化回归（2026-12-04）。

锁定两轮真机（192.168.220.170）实测暴露的缺陷修复：

1. 实例真实数据目录必须自动纳入扫描根 —— 旧实现只扫 DEFAULT_ROOTS，
   170 上 MySQL/金仓/达梦/MongoDB 四个实例的数据目录全在默认清单之外，
   扫描"成功"却一个文件都没扫到；
2. 逐根目录的配额截断必须如实上报 —— 旧实现 /data/kingbase 19129 个文件
   只取 500、/data/postgresql 19601 只取 500，却因总量未到上限报
   truncated=False；
3. 拉回断点续传：传输前必须写 in-progress sidecar（旧实现只在成功后写，
   首次中断永远续不上）；
4. 安全：dest_dir 必须落在备份根目录内、敏感文件不进拉回范围、
   scan 接口不再只要求登录（去掉 perm_map 的豁免）。
"""
import os
import sys
import tempfile
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CODEBUDDY_SAFE_DELETE_ENABLED", "0")

import config  # noqa: E402
from core import scan_fs  # noqa: E402


# ------------------------------------------------------------------ 工具桩

class _FakeClient:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeStat:
    def __init__(self, size, mtime=1000):
        self.st_size = size
        self.st_mtime = mtime


class _FakeStream:
    """可控的 SFTP 读句柄：fail_after 字节后抛错（模拟断链）。"""

    def __init__(self, data, fail_after=None):
        self.data = data
        self.pos = 0
        self.fail_after = fail_after

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def seek(self, n):
        self.pos = n

    def read(self, n):
        if self.fail_after is not None and self.pos >= self.fail_after:
            raise IOError("连接中断（测试注入）")
        end = min(len(self.data), self.pos + n)
        if self.fail_after is not None:
            end = min(end, self.fail_after)
        chunk = self.data[self.pos:end]
        self.pos = end
        return chunk


class _FakeSFTP:
    def __init__(self, files, fail_after=None):
        self.files = files
        self.fail_after = fail_after

    def stat(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return _FakeStat(len(self.files[path]))

    def open(self, path, mode):
        if path not in self.files:
            raise FileNotFoundError(path)
        return _FakeStream(self.files[path], self.fail_after)

    def close(self):
        pass


class _FakeClientWithSFTP(_FakeClient):
    def __init__(self, files, fail_after=None):
        _FakeClient.__init__(self)
        self._sftp = _FakeSFTP(files, fail_after)

    def open_sftp(self):
        return self._sftp


@pytest.fixture()
def backup_root(tmp_path):
    old = config.get_backup_root
    config.BACKUP_ROOT = str(tmp_path)
    config.get_backup_root = lambda: str(tmp_path)
    os.environ["BACKUP_ROOT"] = str(tmp_path)
    try:
        yield str(tmp_path)
    finally:
        config.get_backup_root = old


# ------------------------------------------------ 1. 实例目录自动纳入扫描

def test_instance_datadirs_are_auto_added_to_roots():
    requested = ["/var/lib/mysql"]
    instances = [{"db_type": "postgresql", "name": "postgres",
                  "datadir": "/data/pg", "port": "5432", "source": "process"}]
    roots, auto, warnings = scan_fs._scan_roots(requested, instances)
    assert "/data/pg" in roots and auto == ["/data/pg"]
    assert not warnings
    # 关掉开关就只按用户填的目录扫（保留旧行为的可控性）
    roots2, auto2, _ = scan_fs._scan_roots(requested, instances,
                                           include_instance_dirs=False)
    assert roots2 == ["/var/lib/mysql"] and auto2 == []


def test_overlapping_requested_roots_dedupe_but_instance_dir_kept():
    """请求根目录互相包含要去重；实例目录即使被包含也要单独纳入（配额独立）。"""
    roots, auto, _ = scan_fs._scan_roots(
        ["/data", "/data/postgresql", "/data"],
        [{"db_type": "postgresql", "datadir": "/data/postgresql"}])
    assert roots.count("/data") == 1
    assert roots[0] == "/data"
    assert "/data/postgresql" in auto


def test_root_limit_reports_dropped_dirs():
    inst = [{"db_type": "mysql", "datadir": "/data/d%d" % i}
            for i in range(scan_fs.MAX_ROOTS + 3)]
    roots, auto, warnings = scan_fs._scan_roots(["/var/lib/mysql"], inst)
    assert len(auto) == scan_fs.MAX_ROOTS - 1
    assert warnings and "未纳入" in warnings[0]


# ------------------------------------------------ 2. 逐根目录统计与截断上报

def test_count_roots_parses_totals_and_never_fakes_numbers():
    cli = _FakeClient()
    out = "@@/data/pg@@19601 12345\r\n@@/var/lib/mysql@@12 \r\n"
    with mock.patch.object(scan_fs, "_exec", return_value=out):
        st = scan_fs._count_roots(cli, ["/data/pg", "/var/lib/mysql"])
    assert st["/data/pg"]["total_files"] == 19601
    assert st["/data/pg"]["total_bytes"] == 12345
    # du 缺失时字节数为 None，不编造
    assert st["/var/lib/mysql"]["total_files"] == 12
    assert st["/var/lib/mysql"]["total_bytes"] is None


def test_count_roots_failure_is_marked_not_zero():
    cli = _FakeClient()

    def boom(*a, **k):
        raise scan_fs.ScanFSError("远端命令执行失败: timeout")

    with mock.patch.object(scan_fs, "_exec", side_effect=boom):
        st = scan_fs._count_roots(cli, ["/data/pg"])
    assert st["/data/pg"]["total_files"] is None
    assert st["/data/pg"]["count_failed"]


def test_find_pass_parses_rows_and_skips_garbage():
    cli = _FakeClient()
    out = ("/data/pg/PG_VERSION\t3\t1700000000.5\r\n"
           "broken-line\r\n"
           "relative/path\t1\t1700000000\r\n")
    with mock.patch.object(scan_fs, "_exec", return_value=out):
        rows = scan_fs._find_pass(cli, ["/data/pg"], 100, 30, "", "gnu")
    assert [r["path"] for r in rows] == ["/data/pg/PG_VERSION"]
    assert rows[0]["size"] == 3 and rows[0]["mtime"] == 1700000000.5


def _patch_scan_io(monkeypatch, instances, counts, rows):
    monkeypatch.setattr(scan_fs, "_client", lambda task: _FakeClient())
    monkeypatch.setattr(scan_fs, "_volumes", lambda cli: [{"name": "sda"}])
    monkeypatch.setattr(scan_fs, "_instances", lambda cli: (instances, []))
    monkeypatch.setattr(scan_fs, "_find_flavor", lambda cli: "gnu")
    monkeypatch.setattr(scan_fs, "_count_roots", lambda cli, roots, **k: counts)
    monkeypatch.setattr(scan_fs, "_find_pass",
                        lambda cli, roots, quota, timeout, key_expr="", flavor="gnu": rows)


def test_scan_host_reports_per_root_truncation_and_units(monkeypatch):
    """170 实测场景：PG 数据目录 19601 个文件只采样到 2 个 —— 必须标截断。"""
    instances = [{"db_type": "postgresql", "db_label": "PostgreSQL",
                  "name": "postgres", "datadir": "/data/pg",
                  "port": "5432", "source": "process"}]
    counts = {"/var/lib/mysql": {"total_files": 0, "total_bytes": 0, "count_failed": ""},
              "/data/pg": {"total_files": 19601, "total_bytes": 999, "count_failed": ""}}
    rows = [{"path": "/data/pg/PG_VERSION", "size": 3, "mtime": 1.0},
            {"path": "/data/pg/base/1/1259", "size": 8192, "mtime": 1.0}]
    _patch_scan_io(monkeypatch, instances, counts, rows)

    res = scan_fs.scan_host({"id": 1, "host": "170"}, roots=["/var/lib/mysql"])
    assert res["ok"] is True
    assert res["roots_auto"] == ["/data/pg"]
    assert res["truncated"] is True and "/data/pg" in res["truncated_roots"]
    pg = [r for r in res["per_root"] if r["root"] == "/data/pg"][0]
    assert pg["total_files"] == 19601 and pg["sampled"] == 2 and pg["truncated"] is True
    assert pg["auto"] is True
    # 告警必须点明"清单不完整"，不能让用户以为扫全了
    assert any("截断" in w and "不完整" in w for w in res["warnings"])
    units = [u for u in res["units"] if u["datadir"] == "/data/pg"]
    assert units and units[0]["files_total"] == 19601 and units[0]["pullable"] is True
    assert units[0]["hint"]
    assert res["db_types_declared"] == ["postgresql"]


def test_scan_host_warns_when_instance_has_no_data_files(monkeypatch):
    instances = [{"db_type": "kingbase", "name": "kingbase",
                  "datadir": "/data/kingbase", "port": "54321", "source": "process"}]
    counts = {"/data/kingbase": {"total_files": 19129, "total_bytes": 1,
                                 "count_failed": ""}}
    _patch_scan_io(monkeypatch, instances, counts, [])
    res = scan_fs.scan_host({"id": 1, "host": "170"}, roots=["/data/kingbase"])
    assert res["file_count"] == 0
    assert any("没有其数据文件" in w for w in res["warnings"])


def test_scan_host_still_rejects_unsafe_roots():
    for bad in ("../etc", "/data; rm -rf /", "relative/path", "/"):
        with pytest.raises(scan_fs.ScanFSError):
            scan_fs.scan_host({"id": 1}, roots=[bad])


# ------------------------------------------------ 3. 拉回：安全 / 续传 / 审计

def test_pull_blocks_sensitive_files(backup_root):
    files = {"/root/.ssh/id_rsa": b"PRIVATE", "/etc/shadow": b"root:*"}
    cli = _FakeClientWithSFTP(files)
    with mock.patch.object(scan_fs, "_client", return_value=cli):
        r = scan_fs.pull_objects({"host": "170"}, list(files), dest_dir=backup_root)
    assert r["pulled_count"] == 0 and r["failed_count"] == 2
    assert all("敏感文件" in f["error"] for f in r["failures"])


def test_pull_rejects_dest_outside_backup_root(backup_root):
    with pytest.raises(scan_fs.ScanFSError) as e:
        scan_fs.pull_objects({"host": "170"}, ["/data/x"], dest_dir="/etc")
    assert "备份根目录" in str(e.value)


def test_pull_resumes_after_first_interruption(backup_root):
    """首次传输中断也要能续：传输前先写 in-progress sidecar。"""
    payload = b"A" * (3 * 1024 * 1024)
    src = "/data/pg/base/1/1259"
    # 第一次：读到 1MB 就断链（逐文件异常被收敛成 failures，不炸整个请求）
    cli1 = _FakeClientWithSFTP({src: payload}, fail_after=1024 * 1024)
    with mock.patch.object(scan_fs, "_client", return_value=cli1):
        r1 = scan_fs.pull_objects({"host": "170"}, [src], dest_dir=backup_root)
    assert r1["ok"] is False and r1["failed_count"] == 1
    assert "连接中断" in r1["failures"][0]["error"]
    # 中断后必须留下 sidecar + part（旧实现两者都没有 → 永远续不上）
    parts = [f for f in os.listdir(backup_root) if f.endswith(".part")]
    metas = [f for f in os.listdir(backup_root) if f.endswith(".meta.json")]
    assert parts and metas, "首次中断后应留下 .part 与 sidecar"
    first = os.path.getsize(os.path.join(backup_root, parts[0]))
    assert 0 < first <= len(payload)
    # 第二次：正常通道，应从中断处续传
    cli2 = _FakeClientWithSFTP({src: payload})
    with mock.patch.object(scan_fs, "_client", return_value=cli2):
        r = scan_fs.pull_objects({"host": "170"}, [src], dest_dir=backup_root)
    assert r["ok"] is True and r["pulled_count"] == 1
    assert r["resumed_count"] == 1
    assert r["pulled"][0]["resumed_from"] == first
    local = r["pulled"][0]["local"]
    assert open(local, "rb").read() == payload


def test_pull_writes_audit_log(backup_root):
    src = "/data/x"
    cli = _FakeClientWithSFTP({src: b"hello"})
    seen = []
    with mock.patch.object(scan_fs, "_client", return_value=cli), \
            mock.patch.object(scan_fs, "_audit",
                              lambda msg, detail="", level="INFO": seen.append(msg)):
        r = scan_fs.pull_objects({"host": "170"}, [src], dest_dir=backup_root,
                                 operator="tester")
    assert r["ok"] is True
    assert seen and "特殊恢复拉回文件" in seen[0]


# ------------------------------------------------ 4. 目录整体打包拉回

def test_pull_tree_blocks_top_level_dirs(backup_root):
    for bad in ("/", "/proc", "/etc", "/var", "/data"):
        with pytest.raises(scan_fs.ScanFSError):
            scan_fs.pull_tree({"host": "170"}, [bad], dest_dir=backup_root)


def test_pull_tree_rejects_unsafe_dirs(backup_root):
    with pytest.raises(scan_fs.ScanFSError):
        scan_fs.pull_tree({"host": "170"}, ["/data/../etc"], dest_dir=backup_root)
    with pytest.raises(scan_fs.ScanFSError):
        scan_fs.pull_tree({"host": "170"}, [], dest_dir=backup_root)


# ------------------------------------------------ 5. 远端命令语法可解析

def _bash_ok(cmd):
    import subprocess
    r = subprocess.run(["bash", "-n", "-c", cmd], capture_output=True)
    return r.returncode == 0, r.stderr.decode("utf-8", "replace")


def test_generated_remote_commands_parse_in_bash():
    """真机踩过的坑：KEY_FIND_EXPR 右括号漏转义 → 远端 bash 语法错，
    rc=1 被当成"正常"静默返回空清单（扫描看起来成功但关键文件 0 个）。"""
    roots = ["/data/pg", "/data/mysql3306", "/var/lib/mysql"]
    cases = [
        scan_fs._count_cmd("/data/pg", roots),
        scan_fs._find_cmd("/data/pg", roots, 500),
        scan_fs._find_cmd("/data/pg", roots, 500, scan_fs.KEY_FIND_EXPR),
        scan_fs._find_cmd("/data/pg", roots, 500, scan_fs.KEY_FIND_EXPR, "other"),
        scan_fs._find_cmd("/data/pg", roots, 500, "", "other"),
        scan_fs._find_cmd("/data/pg", ["/data/pg", "/data/pg/base"], 500),
    ]
    for cmd in cases:
        ok_parse, err = _bash_ok(cmd)
        assert ok_parse, "远端命令语法错误: %s\n%s" % (cmd[:200], err)


def test_key_find_expr_filters_are_parenthesised():
    """关键文件表达式必须是 find 能识别的 `\\( ... \\)` 整体条件。"""
    expr = scan_fs.KEY_FIND_EXPR.strip()
    assert expr.startswith("\\(") and expr.endswith("\\)"), expr[:40]


def test_exec_treats_rc1_with_stderr_as_failure():
    """rc=1 且 stderr 非空 = 命令本身写错了，不能静默返回空结果。"""
    class _Out:
        def __init__(self, text, rc):
            self._text = text
            self.channel = type("C", (), {"recv_exit_status": lambda self: rc})()

        def read(self):
            return self._text.encode()

    class _Cli:
        def __init__(self, rc, err):
            self.rc, self.err = rc, err

        def exec_command(self, cmd, timeout=None):
            return None, _Out("", self.rc), _Out(self.err, 0)

    with pytest.raises(scan_fs.ScanFSError) as e:
        scan_fs._exec(_Cli(1, "bash: 未预期的符号 `)' 附近有语法错误"), "find ...")
    assert "语法错误" in str(e.value)
    # 正常场景（rc=0 / rc=1 无 stderr）不受影响
    assert scan_fs._exec(_Cli(0, ""), "x") == ""
    assert scan_fs._exec(_Cli(1, ""), "x") == ""


# ------------------------------------------------ 6. 权限收口

def test_scan_endpoint_is_no_longer_exempt_from_permission():
    from api import perm_map
    perm, reason = perm_map.resolve("/api/scan-fs/scan", "POST")
    assert perm == "backup.task.manage", "只读扫描曾豁免权限，允许任意主机 SSH 探测"
    assert reason != "exempt"
    assert perm_map.resolve("/api/scan-fs/pull-tree", "POST")[0] == "backup.task.manage"
