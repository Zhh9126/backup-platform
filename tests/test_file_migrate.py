# -*- coding: utf-8 -*-
"""文件级数据迁移（core.file_migrate）回归：本机 → 本机真实跑通。

覆盖：
  1. 引用规范化（local / s:<id> / a:<id> / 纯数字），非法引用报错；
  2. 全量迁移：目录（含中文名、子目录、二进制）真实对拷 + 逐文件 SHA256 校验通过；
  3. 二次执行：目标已一致 → 不传输（跳过计数正确）；
  4. 源文件变化 → 只传变化文件（增量跳过语义），目标内容随之更新；
  5. 校验能抓出差异（目标被篡改 → failed + 差异明细）；
  6. 排除规则生效（*.tmp 不进清单、不传）；
  7. 平台暂存 tar 用完即删（临时目录不留垃圾）；
  8. 作业 CRUD 与执行记录落库。

诚实边界：本文件只覆盖**本机通道**（Linux，真实 subprocess + 真实 tar）；
跨主机 SSH / Agent 通道走同一套 `_client_for/_pack/_unpack` 分支，需要真机环境
（192.168.220.171 等）单独 E2E，不在单测里模拟。
"""
import os
import sys
import tempfile
import uuid

_TMP = os.path.join(tempfile.mkdtemp(prefix="fm_test_"), "work")
os.makedirs(_TMP, exist_ok=True)
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config                                    # noqa: E402
import core.db as db                             # noqa: E402

config.META_DB_PATH = os.environ["META_DB_PATH"]
config.BACKUP_ROOT = os.path.join(_TMP, "backups")
os.makedirs(config.BACKUP_ROOT, exist_ok=True)
db.init_schema()                                 # noqa: E402

import pytest                                    # noqa: E402

from core import file_migrate as fm              # noqa: E402


@pytest.fixture(autouse=True)
def _pin_paths():
    config.META_DB_PATH = os.environ["META_DB_PATH"]
    config.BACKUP_ROOT = os.path.join(_TMP, "backups")
    fm.init_schema()
    yield


def _mk_src(name="src"):
    base = os.path.join(_TMP, name + "_" + uuid.uuid4().hex[:6])
    os.makedirs(os.path.join(base, "sub"), exist_ok=True)
    with open(os.path.join(base, "订单.txt"), "w", encoding="utf-8") as f:
        f.write("订单-甲\n订单-乙\n")
    with open(os.path.join(base, "sub", "日志.log"), "w", encoding="utf-8") as f:
        f.write("line1\nline2\n")
    with open(os.path.join(base, "blob.bin"), "wb") as f:
        f.write(os.urandom(4096))
    return base


def _mk_dst():
    return os.path.join(_TMP, "dst_" + uuid.uuid4().hex[:6])


# ---------------------------------------------------------------- 引用解析
@pytest.mark.parametrize("ref,expect", [
    ("", ""), ("local", ""), ("本机", ""), ("127.0.0.1", ""),
    ("s:3", "s:3"), ("S:3", "s:3"), ("a:11", "a:11"), ("12", "s:12"),
])
def test_parse_ref(ref, expect):
    assert fm.parse_ref(ref) == expect


@pytest.mark.parametrize("bad", ["x:1", "s:", "abc"])
def test_parse_ref_rejects_bad(bad):
    with pytest.raises(fm.FileMigrateError):
        fm.parse_ref(bad)


# ---------------------------------------------------------------- 全量迁移
def test_full_migration_copies_and_verifies():
    src, dst = _mk_src(), _mk_dst()
    jid = fm.create_job({"name": "单测-全量迁移", "src_ref": "local", "src_path": src,
                         "dst_ref": "", "dst_path": dst, "verify_mode": "sha256",
                         "skip_unchanged": True})
    rec = fm.run_job(jid)
    assert rec["status"] == "success", rec["message"]
    assert rec["verify_ok"] == 1
    assert rec["files_copied"] == 3
    # 中文名 / 子目录 / 二进制逐字节一致
    assert os.path.isfile(os.path.join(dst, "订单.txt"))
    assert os.path.isfile(os.path.join(dst, "sub", "日志.log"))
    with open(os.path.join(src, "blob.bin"), "rb") as a, \
         open(os.path.join(dst, "blob.bin"), "rb") as b:
        assert a.read() == b.read()
    # 暂存 tar 用完即删
    stage_dir = os.path.join(config.BACKUP_ROOT, ".file_migrate")
    assert not [f for f in os.listdir(stage_dir)] if os.path.isdir(stage_dir) else True


def test_second_run_skips_identical_files():
    src, dst = _mk_src(), _mk_dst()
    jid = fm.create_job({"name": "单测-无变化", "src_ref": "", "src_path": src,
                         "dst_ref": "", "dst_path": dst, "verify_mode": "sha256",
                         "skip_unchanged": True})
    fm.run_job(jid)
    rec = fm.run_job(jid)
    assert rec["status"] == "success"
    assert "无需传输" in (rec["message"] or "")
    assert rec["files_copied"] == 0
    assert rec["files_skipped"] == 3


def test_changed_file_is_transferred_only():
    src, dst = _mk_src(), _mk_dst()
    jid = fm.create_job({"name": "单测-增量", "src_ref": "", "src_path": src,
                         "dst_ref": "", "dst_path": dst, "verify_mode": "sha256",
                         "skip_unchanged": True})
    fm.run_job(jid)
    # 改一个文件（内容变化 → sha 变化）
    with open(os.path.join(src, "订单.txt"), "w", encoding="utf-8") as f:
        f.write("订单-丙\n")
    rec = fm.run_job(jid)
    assert rec["status"] == "success"
    assert rec["files_copied"] == 1               # 只传变化的那一个
    with open(os.path.join(dst, "订单.txt"), encoding="utf-8") as f:
        assert f.read().strip() == "订单-丙"


def test_verify_detects_tampered_target():
    src, dst = _mk_src(), _mk_dst()
    jid = fm.create_job({"name": "单测-校验不一致", "src_ref": "", "src_path": src,
                         "dst_ref": "", "dst_path": dst, "verify_mode": "sha256",
                         "skip_unchanged": False})
    # 目标目录预置一份同名但内容不同的文件：解包会覆盖，因此在解包后篡改才能抓——
    # 这里用「迁移完再手工改目标 + 直接调用比对」验证比对逻辑真实生效。
    fm.run_job(jid)
    with open(os.path.join(dst, "订单.txt"), "w", encoding="utf-8") as f:
        f.write("被篡改\n")
    src_man = fm.manifest("", None, src, [])
    dst_man = fm.manifest("", None, dst, [])
    vres = fm._compare(src_man, dst_man, "sha256")
    assert vres["ok"] is False
    assert any("订单.txt" in d for d in vres["diff"])


def test_excludes_are_respected():
    src, dst = _mk_src(), _mk_dst()
    with open(os.path.join(src, "skip.tmp"), "w", encoding="utf-8") as f:
        f.write("临时文件")
    jid = fm.create_job({"name": "单测-排除", "src_ref": "", "src_path": src,
                         "dst_ref": "", "dst_path": dst, "verify_mode": "sha256",
                         "skip_unchanged": True, "excludes": "*.tmp"})
    rec = fm.run_job(jid)
    assert rec["status"] == "success"
    assert rec["files_copied"] == 3               # 3 个正常文件，*.tmp 不计
    assert not os.path.exists(os.path.join(dst, "skip.tmp"))


# ---------------------------------------------------------------- 作业 CRUD
def test_job_crud_and_records():
    jid = fm.create_job({"name": "单测-CRUD", "src_path": "/tmp/a", "dst_path": "/tmp/b",
                         "verify_mode": "size", "mode": "overlay"})
    assert fm.get_job(jid)["name"] == "单测-CRUD"
    fm.update_job(jid, {"name": "单测-CRUD2", "verify_mode": "none"})
    assert fm.get_job(jid)["name"] == "单测-CRUD2"
    assert any(j["id"] == jid for j in fm.list_jobs())
    fm.delete_job(jid)
    assert not fm.get_job(jid)


def test_create_job_requires_paths():
    with pytest.raises(fm.FileMigrateError):
        fm.create_job({"name": "缺路径"})
