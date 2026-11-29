# -*- coding: utf-8 -*-
"""卷级持续保护：注册预检 + 多快照后端（2026-11-28）。

用户要求：
1. 注册前预检——提前告知 VG 空间够不够、卷多大、首轮要传多少，避免点了
   「开始保护」才发现降级；
2. 快照后端不止 LVM，还要支持 dm-thin / btrfs(reflink) / ZFS zvol。

真机已验证（171）：`/dev/mapper/klas-root` → block 55.1 GB、method=lvm、
need=6765MB、free=0MB → 如实降级直读并给出警告；`/dev/dm-0` 经 dmsetup
解析后同样正确；不存在的路径如实失败。
thin / zfs / btrfs 分支无对应环境，用假 SSH 客户端验证**命令构造**。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
_TMP = os.path.join(_ROOT, "build", "test-vcdp-preflight")
os.makedirs(_TMP, exist_ok=True)
os.environ.setdefault("META_DB_PATH", os.path.join(_TMP, "meta.db"))
os.environ.setdefault("BACKUP_ROOT", _TMP)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import volume_cdp as v  # noqa: E402


class _FakeChannel:
    def __init__(self, rc=0):
        self._rc = rc

    def recv_exit_status(self):
        return self._rc


class _FakeOut:
    def __init__(self, text="", rc=0):
        self._t = text
        self.channel = _FakeChannel(rc)

    def read(self):
        return self._t.encode()


class _FakeClient:
    """记录执行过的命令，返回 (rc, stdout, stderr) 预设结果。"""

    def __init__(self, rc=0, out="", err=""):
        self.calls = []
        self.rc, self.out, self.err = rc, out, err

    def exec_command(self, cmd, timeout=None):
        self.calls.append(cmd)
        return None, _FakeOut(self.out, self.rc), _FakeOut(self.err, self.rc)

    def close(self):
        pass


def test_human():
    assert v._human(0) == "0 B"
    assert v._human(1024).startswith("1.0 KB")
    assert v._human(55 * 1024 ** 3).startswith("55.0 GB")


def test_preflight_missing_path():
    pf = v.preflight("", "/definitely/not/here_1128.img")
    assert pf["ok"] is False
    assert pf["warnings"]


def test_preflight_local_file_reports_size_and_first_push():
    p = os.path.join(_TMP, "disk.img")
    with open(p, "wb") as f:
        f.write(b"\0" * (2 * 1024 * 1024))
    pf = v.preflight("", p, "auto")
    assert pf["ok"] is True
    probe = pf["probe"]
    assert probe["kind"] == "file"
    assert probe["size_bytes"] == 2 * 1024 * 1024
    # 首轮传输 = 整卷大小
    assert probe["first_push_bytes"] == probe["size_bytes"]
    assert pf["first_push_human"].endswith("MB")


def test_snapshot_dispatch_thin_has_no_size_flag():
    """dm-thin 快照不能用 -L（thin 快照零预分配，带 -L 会报错）。"""
    c = _FakeClient(rc=0, out="")
    probe = {"snapshot": {"method": "thin", "ok": True},
             "lvm": {"vg": "vg01", "lv": "data"}, "size_bytes": 10 * 1024 ** 3}
    snap, why, method = v._remote_snapshot(c, "/dev/vg01/data", probe)
    assert method == "thin"
    assert snap == "/dev/vg01/aidbm_vcdp_" + snap.rsplit("_", 1)[-1]
    cmd = c.calls[0]
    assert "-L " not in cmd and "-s" in cmd and "-p r" in cmd


def test_snapshot_dispatch_lvm_has_12pct_size():
    c = _FakeClient(rc=0, out="")
    probe = {"snapshot": {"method": "lvm", "ok": True},
             "lvm": {"vg": "vg01", "lv": "data"},
             "size_bytes": 10 * 1024 ** 3}          # 10GB → 12% ≈ 1229MB
    _snap, why, method = v._remote_snapshot(c, "/dev/vg01/data", probe)
    assert method == "lvm"
    assert "-L " in c.calls[0]
    need = int(c.calls[0].split("-L ")[1].split("M")[0])
    assert 1200 <= need <= 1300


def test_snapshot_dispatch_zfs():
    c = _FakeClient(rc=0, out="")
    probe = {"snapshot": {"method": "zfs", "ok": True},
             "zfs": {"dataset": "tank/vmdisk"}, "size_bytes": 1024}
    snap, _why, method = v._remote_snapshot(c, "/dev/zvol/tank/vmdisk", probe)
    assert method == "zfs"
    assert "zfs snapshot tank/vmdisk@aidbm_vcdp_" in c.calls[0]
    assert snap.startswith("/dev/zvol/tank/vmdisk@")
    # 清理走 zfs destroy
    c2 = _FakeClient(rc=0, out="")
    v._remote_drop_snapshot(c2, snap, "zfs")
    assert "zfs destroy tank/vmdisk@aidbm_vcdp_" in c2.calls[0]


def test_snapshot_dispatch_btrfs_reflink():
    c = _FakeClient(rc=0, out="")
    probe = {"snapshot": {"method": "btrfs_reflink", "ok": True},
             "size_bytes": 1024}
    snap, _why, method = v._remote_snapshot(c, "/data/a.img", probe)
    assert method == "btrfs_reflink"
    assert "--reflink=always" in c.calls[0]
    assert snap.startswith("/var/tmp/aidbm_vcdp_")
    c2 = _FakeClient(rc=0, out="")
    v._remote_drop_snapshot(c2, snap, "btrfs_reflink")
    assert c2.calls[0].startswith("rm -f ")


def test_snapshot_failure_degrades_honestly():
    c = _FakeClient(rc=1, out="", err="Insufficient free space")
    probe = {"snapshot": {"method": "lvm", "ok": True},
             "lvm": {"vg": "vg01", "lv": "d"}, "size_bytes": 1024}
    snap, why, method = v._remote_snapshot(c, "/dev/vg01/d", probe)
    assert snap == "" and method == "none"
    assert "失败" in why and "直读" in why


def test_probe_method_none_when_no_backend():
    c = _FakeClient(rc=0, out="")
    snap, why, method = v._remote_snapshot(c, "/dev/sdx", {"snapshot": {"method": "none"}})
    assert (snap, method) == ("", "none")
    assert "直读" in why
