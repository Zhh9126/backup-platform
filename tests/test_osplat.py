# -*- coding: utf-8 -*-
"""操作系统备份「系统识别 + 归档器适配」回归（2026-12-04）。

背景：此前 OS 备份只有 GNU tar 一条主路（外加 bsdtar / busybox），于是
AIX / Solaris / HP-UX 这类「tar 存在但不认 GNU 选项」的系统会整趟失败。
本轮把归档器抽象成 pax / 系统 tar / GNU tar / bsdtar / busybox 多通道，
本测试锁定三件事：

1. 系统识别（family / 发行版 / 归档器）对各家输出都归一正确；
2. 归档器选择规则：UNIX 家族优先 pax，其次系统 tar（generic），Linux 优先 GNU；
3. 生成的远端脚本必须能被 shell 解析（bash -n），且排除规则用 find/grep
   表达（不依赖 --exclude），归档输出是未压缩裸流（否则无法断点续传）。
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CODEBUDDY_SAFE_DELETE_ENABLED", "0")

from core import osplat  # noqa: E402


def _probe(s="Linux", r="5.10.0", m="x86_64", osrel="", rel="",
           tarver="tar (GNU tar) 1.30", tarpath="/usr/bin/tar",
           pax="", cpio="", init="systemd"):
    return "\n".join([
        "@@S@@", s, "@@R@@", r, "@@M@@", m, "@@OSREL@@", osrel,
        "@@LSB@@", "", "@@REL@@", rel, "@@TARVER@@", tarver,
        "@@TARPATH@@", tarpath, "@@PAX@@", pax, "@@CPIO@@", cpio,
        "@@INIT@@", init, "@@SELINUX@@", "Disabled", "@@EGREP@@", "yes",
        "@@XDEV@@", "yes",
    ])


# ---------------------------------------------------------------- 系统识别

def test_linux_distro_matrix():
    cases = [
        ('ID="kylin"\nNAME="Kylin Linux Advanced Server"\nVERSION_ID="V10"', "kylin", None),
        ('ID=uos\nPRETTY_NAME="UnionTech OS Server 20"', "uos", None),
        ('ID="openEuler"\nVERSION_ID="22.03"', "openeuler", "openEuler"),
        ('ID=anolis\nNAME="Anolis OS"', "anolis", "Anolis"),
        ('ID="centos"\nVERSION_ID="7"', "centos", "CentOS"),
        ('ID=ubuntu\nVERSION_ID="22.04"', "ubuntu", "Ubuntu"),
        ('ID="sles"\nVERSION_ID="15.4"', "sles", "SUSE Linux Enterprise"),
        ('ID=rocky\nVERSION_ID="9.3"', "rocky", "Rocky Linux"),
    ]
    for osrel, want_id, want_label in cases:
        fp = osplat.classify(_probe(osrel=osrel))
        assert fp["family"] == "linux"
        assert fp["distro"] == want_id.lower(), (osrel, fp["distro"])
        if want_label:
            assert want_label.lower() in (fp["distro_label"] or "").lower(), fp["distro_label"]
        else:
            assert fp["distro_label"], "发行版显示名不能为空"


def test_distro_labels_have_chinese_names():
    """国产系统在词典里有中文名（没有 PRETTY_NAME 时兜底展示）。"""
    for key in ("kylin", "uos", "openeuler", "anolis", "openkylin"):
        assert key in osplat.DISTRO_LABELS


def test_unix_families_detected():
    fp = osplat.classify(_probe(s="AIX", tarver="tar - AIX 7.2", pax="/usr/bin/pax"))
    assert fp["family"] == "aix" and fp["archiver"] == "pax"
    assert fp["metadata_supported"] is False
    fp = osplat.classify(_probe(s="SunOS", r="5.11", tarver="tar (SunOS)", pax="/usr/bin/pax"))
    assert fp["family"] == "solaris" and fp["archiver"] == "pax"
    fp = osplat.classify(_probe(s="HP-UX", tarver="tar (HP-UX)", pax="/usr/bin/pax"))
    assert fp["family"] == "hpux" and fp["archiver"] == "pax"
    fp = osplat.classify(_probe(s="FreeBSD", tarver="bsdtar 3.5.2 - libarchive 3.5.2"))
    assert fp["family"] == "bsd" and fp["archiver"] == "bsdtar"


def test_archiver_selection_rules():
    # Linux：GNU tar 优先（有 pax 也不用，因为 GNU 版支持 xattrs/心跳）
    fp = osplat.classify(_probe(pax="/usr/bin/pax"))
    assert fp["archiver"] == "gnu" and "pax" in fp["archivers_available"]
    # Linux：只有 busybox tar
    fp = osplat.classify(_probe(tarver="BusyBox v1.35.0 (tar)", tarpath="/bin/tar"))
    assert fp["archiver"] == "busybox"
    # AIX：pax 与 tar 都有 → pax；只有 tar → generic
    fp = osplat.classify(_probe(s="AIX", tarver="tar", pax="/usr/bin/pax"))
    assert fp["archiver"] == "pax"
    fp = osplat.classify(_probe(s="AIX", tarver="tar", pax=""))
    assert fp["archiver"] == "generic"
    assert any("POSIX 选项" in n for n in fp["notes"])
    # 什么归档器都没有 → none（如实报告，不假装能备）
    fp = osplat.classify(_probe(tarver="", tarpath="", pax="", cpio=""))
    assert fp["archiver"] == "none"
    assert fp["notes"]


def test_windows_fingerprint_is_synthesised_by_os_backup(monkeypatch):
    """Windows 不跑 shell 探测脚本，由 os_backup 合成指纹。"""
    from core import os_backup
    fp = os_backup._probe_platform({"host_key": "win@1.2.3.4:22", "os_type": "windows"})
    assert fp["family"] == "windows" and fp["archiver"] == "bsdtar"


# ---------------------------------------------------------------- 命令构造

def _bash_ok(cmd):
    r = subprocess.run(["bash", "-n", "-c", cmd], capture_output=True)
    return r.returncode == 0, r.stderr.decode("utf-8", "replace")


def test_pax_script_is_posix_and_parses():
    plan = osplat.plan_stream_script("pax", "/data/pg", False,
                                     ["/proc", "/sys", "/dev"])
    assert plan["format"] == "ustar"
    script = plan["script"]
    ok, err = _bash_ok(script)
    assert ok, err
    # 排除必须由 find/grep 表达（AIX/Solaris 的 pax 没有 --exclude）
    assert "find" in script and "-xdev" in script and "grep -Ev" in script
    assert "--exclude" not in script
    # 输出到 stdout 的裸流，不能有 -z/-j 压缩（否则无法断点续传）
    assert "pax -w -x ustar -f -" in script
    assert " -czf " not in script and " -cz " not in script
    # 目录模式排除是按 ./ 前缀匹配的
    assert "proc" in script and "sys" in script


def test_generic_and_cpio_scripts_parse():
    g = osplat.plan_stream_script("generic", "/oradata", False, ["/proc"])
    ok, err = _bash_ok(g["script"])
    assert ok, err
    assert "tar -cf - -T -" in g["script"]          # 仅 POSIX 选项
    assert "--exclude" not in g["script"]
    c = osplat.plan_stream_script("cpio", "/oradata", False, [])
    ok, err = _bash_ok(c["script"])
    assert ok, err
    assert "cpio -o -H newc" in c["script"] and c["format"] == "newc"


def test_single_file_source_uses_parent_dir():
    plan = osplat.plan_stream_script("pax", "/etc/my.cnf", True, [])
    assert "cd /etc" in plan["script"] and "find my.cnf" in plan["script"]
    ok, err = _bash_ok(plan["script"])
    assert ok, err


def test_plan_rejects_relative_source():
    with pytest.raises(ValueError):
        osplat.plan_stream_script("pax", "etc/passwd", False, [])


def test_extract_script_by_format():
    tar = osplat.extract_script("ustar", "/tmp/a.tar", "/mnt/t")
    assert tar["tool"] == "tar" and "tar -xf" in tar["script"]
    cpio = osplat.extract_script("newc", "/tmp/a.cpio", "/mnt/t")
    assert cpio["tool"] == "cpio" and "cpio -idm" in cpio["script"]
    for cmd in (tar["script"], cpio["script"]):
        ok, err = _bash_ok(cmd)
        assert ok, err


# ------------------------------------------------- os_backup 集成（参数级）

def test_build_remote_tar_args_switches_channel():
    from core import os_backup
    args = os_backup._build_remote_tar_args("-", "/data/pg", False,
                                            ["/proc"], "pax")
    assert args[0] == "sh" and args[1] == "-c"
    ok, err = _bash_ok(args[2])
    assert ok, err
    args = os_backup._build_remote_tar_args("-", "/data/pg", False,
                                            ["/proc"], "gnu")
    assert args[0] == "tar"
    assert "-cf" in args and "-" in args            # 裸流：未压缩，可断点续传


def test_flavor_maps_platform_archiver(monkeypatch):
    from core import os_backup
    monkeypatch.setattr(os_backup, "_probe_platform",
                        lambda host=None, refresh=False: {"archiver": "pax"})
    assert os_backup._probe_tar_flavor({"host_key": "x"}) == "pax"
    monkeypatch.setattr(os_backup, "_probe_platform",
                        lambda host=None, refresh=False: {"archiver": "none"})
    assert os_backup._probe_tar_flavor({"host_key": "x"}) == "unknown"


def test_cpio_channel_is_refused_with_clear_reason(monkeypatch):
    """cpio(newc) 不是 tar 格式，平台侧无法生成清单 → 必须明确拒绝而不是产坏归档。"""
    from core import os_backup
    monkeypatch.setattr(os_backup, "_probe_tar_flavor", lambda host: "cpio")
    with pytest.raises(ValueError) as e:
        os_backup.create_remote_backup({"host_key": "x", "hostname": "1.2.3.4"},
                                       "/", "t")
    assert "cpio" in str(e.value) and "pax" in str(e.value)


# ---------------------------------------------------------------- 覆盖矩阵

def test_support_matrix_is_honest():
    m = osplat.matrix()
    assert len(m) >= 8
    groups = " ".join(x["group"] for x in m)
    for must in ("Linux", "国产", "Windows", "AIX", "Solaris", "HP-UX", "BSD"):
        assert must in groups, "覆盖矩阵缺少 %s" % must
    for row in m:
        assert row.get("verified"), "每行必须写明验证状态（不许虚报）"
        assert row.get("archiver"), "每行必须写明归档器"
    # 未真机验证的必须显式写"未"，不能含糊
    aix = [x for x in m if x["group"] == "AIX"][0]
    assert "未真机验证" in aix["verified"]
