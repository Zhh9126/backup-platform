# -*- coding: utf-8 -*-
"""LAN-Free（SAN 直连磁带）引擎单测。

真机（/dev/nst*）在本环境没有硬件，因此：
  - 数据面用「目录模拟带库」（普通文件当磁带）做**真实**备份/恢复往返；
  - 真机路径只验证脚本构造（mt rewind / weof / tar -b / mt fsf）与参数校验。
"""
import json
import os

import pytest

from core.engines.san import SanEngine, parse_markers, _safe_device, _safe_src
from core.engines.base import BackupType


def _task(tmp_path, src, device, **extra):
    eo = {"san_tape_device": device, "san_verify": True,
          "san_lock_file": str(tmp_path / "san.lock"),
          "san_block_kb": 256}
    eo.update(extra)
    return {"id": 9901, "name": "LANFree 单测", "db_type": "san",
            "host": "127.0.0.1", "port": 22, "db_name": src,
            "extra_options": eo}


def test_device_and_src_guards():
    assert _safe_device("/dev/nst0") == "/dev/nst0"
    assert _safe_device("/dev/tape/by-id/scsi-123") == "/dev/tape/by-id/scsi-123"
    assert _safe_device("/tmp/tape_001.tar") == "/tmp/tape_001.tar"
    for bad in ("/dev/sda", "/dev/sda1", "nst0", "/dev/nst0; rm -rf /", ""):
        with pytest.raises(ValueError):
            _safe_device(bad)
    assert _safe_src("/mnt/san/db") == "/mnt/san/db"
    for bad in ("/", "relative/path", "/mnt/san; rm -rf /", ""):
        with pytest.raises(ValueError):
            _safe_src(bad)


def test_parse_markers():
    m = parse_markers("noise\nAIDBM_SAN_RC=0\nAIDBM_SAN_MEMBERS=3\nAIDBM_SAN_ISDEV=0\n")
    assert m == {"rc": "0", "members": "3", "isdev": "0"}


def test_backup_and_restore_roundtrip(tmp_path):
    src = tmp_path / "san_data"
    src.mkdir()
    (src / "a.txt").write_text("甲" * 100, encoding="utf-8")
    (src / "b.bin").write_bytes(b"\x00\x01" * 50)
    tape = str(tmp_path / "tape_001.tar")
    eng = SanEngine(_task(tmp_path, str(src), tape), str(tmp_path / "store"))

    res = eng.backup(BackupType.FULL)
    assert res.success, res.message
    assert os.path.isfile(res.backup_path)
    m = json.load(open(res.backup_path, encoding="utf-8"))
    assert m["kind"] == "lan_free_tape"
    assert m["tape_device"] == tape and m["device_is_block"] is False
    assert m["sources"] == [str(src)]
    # tar 会把源目录自身也列为一个成员，故 2 个文件 + 1 个目录 = 3
    assert m["members"] == 3
    assert m["source_bytes"] == os.path.getsize(src / "a.txt") + os.path.getsize(src / "b.bin")
    assert res.size_bytes == m["source_bytes"]
    assert "零数据搬运" in res.message
    # 数据确实写在"磁带"（目录模拟文件）里
    assert os.path.getsize(tape) > 0

    # 恢复到另一个目录（数据从磁带读出）
    target = str(tmp_path / "restored")
    out = eng.restore(res.backup_path, target_path=target)
    assert out.success, out.message
    assert (tmp_path / "restored" / "san_data" / "a.txt").read_text(encoding="utf-8") == "甲" * 100
    assert (tmp_path / "restored" / "san_data" / "b.bin").read_bytes() == b"\x00\x01" * 50


def test_incremental_falls_back_to_full(tmp_path):
    src = tmp_path / "d"
    src.mkdir()
    (src / "f").write_text("x", encoding="utf-8")
    eng = SanEngine(_task(tmp_path, str(src), str(tmp_path / "tape.tar")),
                    str(tmp_path / "store"))
    res = eng.backup(BackupType.INCREMENTAL)
    assert res.success
    assert "如实按全量执行" in res.message


def test_verify_record_accepts_manifest(tmp_path):
    src = tmp_path / "d"
    src.mkdir()
    (src / "f").write_text("x", encoding="utf-8")
    eng = SanEngine(_task(tmp_path, str(src), str(tmp_path / "tape.tar")),
                    str(tmp_path / "store"))
    res = eng.backup(BackupType.FULL)
    v = eng.verify_record({"backup_path": res.backup_path})
    assert v.success and "磁带索引有效" in v.message
    # 索引不是 LAN-Free 的 → 如实失败
    other = tmp_path / "other.json"
    other.write_text('{"kind":"docker"}', encoding="utf-8")
    v2 = eng.verify_record({"backup_path": str(other)})
    assert not v2.success and "不是 LAN-Free" in v2.message


def test_backup_script_for_block_device(tmp_path):
    """真机路径的脚本构造：mt rewind → tar -b 直写 → weof（不回读）。"""
    eng = SanEngine(_task(tmp_path, "/mnt/san/db", "/dev/nst0"), str(tmp_path / "store"))
    script = eng._backup_script("/dev/nst0", ["/mnt/san/db"])
    assert "mt -f \"$DEV\" rewind" in script
    assert 'tar -b 512 -cf "$DEV" -C /mnt/san db' in script
    assert "mt -f \"$DEV\" weof 1" in script
    # 真机模式不回读统计（避免扰动带位）
    assert "[ \"$ISDEV\" = \"0\" ] && [ \"1\" = \"1\" ]" in script
    r = eng._restore_script({"tape_device": "/dev/nst0", "filemark": 2}, "/mnt/san/restore")
    assert "mt -f \"$DEV\" rewind" in r and "mt -f \"$DEV\" fsf 2" in r
    assert "tar -xf \"$DEV\" -C /mnt/san/restore" in r


def test_requires_source_path(tmp_path):
    eng = SanEngine(_task(tmp_path, "", str(tmp_path / "t.tar")), str(tmp_path / "store"))
    res = eng.backup(BackupType.FULL)
    assert not res.success and "未指定源路径" in res.message


def test_missing_tape_dir_reports_clear_error(tmp_path):
    """目录模拟带库时父目录必须存在（否则报可自查的错误，而不是静默失败）。"""
    src = tmp_path / "d"
    src.mkdir()
    eng = SanEngine(_task(tmp_path, str(src), str(tmp_path / "no_dir" / "tape.tar")),
                    str(tmp_path / "store"))
    res = eng.backup(BackupType.FULL)
    assert not res.success
    assert "磁带目录不存在" in (res.message or "")
