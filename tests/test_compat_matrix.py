# -*- coding: utf-8 -*-
"""兼容性矩阵（2026-11-28）：对象存储 provider 与数据库同族适配。

用户贴了鼎甲的兼容性清单（客户端 OS / 数据库 / 应用 / 虚拟化 / 对象存储）。
本轮把**协议兼容即可零成本接入**的两大类做了扩展：
1) 对象存储：主流云 S3 兼容接口全部进 provider 列表（共用同一 S3 客户端）；
2) 数据库：国产/云库的 PG / openGauss / MySQL 同族薄子类（复用同族工具链）。

未逐家真机（无对应实例/账号），因此每家都标 verified=False 或写明未验证，
本测试只锁"能选到、继承正确、元数据在位"。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)

from core.engines import ENGINE_REGISTRY, engine_meta_map  # noqa: E402
from core.objectstore import providers as osp  # noqa: E402


def test_object_storage_providers_cover_major_clouds():
    vals = {p["value"] for p in osp.providers()}
    for need in ("s3", "oss", "obs", "cos", "bos", "ks3", "qiniu", "ufile",
                 "qingstor", "ecloud", "ctyun", "ibmcos", "gcs_s3",
                 "bingocloud", "ceph", "minio"):
        assert need in vals, "缺 provider: %s" % need
    # 新增项必须显式标注「未真机验证」，避免误导用户
    for p in osp.providers():
        if p["value"] in ("bos", "ks3", "qiniu", "ufile", "qingstor",
                          "ecloud", "ctyun", "ibmcos", "gcs_s3",
                          "bingocloud"):
            assert p.get("verified") is False, p["value"]
            assert "未真机" in (p.get("note") or ""), p["value"]


def test_domestic_db_family_registered():
    expect = {
        "mogdb": "OpenGaussEngine",
        "antdb": "PostgreSQLEngine",
        "fusiondb": "PostgreSQLEngine",
        "sgrbdpg": "PostgreSQLEngine",
        "polardb_pg": "PostgreSQLEngine",
        "tdsql_mysql": "MySQLEngine",
        "hotdb": "MySQLEngine",
        "polardb_mysql": "MySQLEngine",
    }
    for db_type, parent in expect.items():
        cls = ENGINE_REGISTRY.get(db_type)
        assert cls is not None, "未注册: %s" % db_type
        # 必须继承同族引擎（不能另写一套备份逻辑）
        bases = [b.__name__ for b in cls.__mro__]
        assert parent in bases, "%s 未继承 %s" % (db_type, parent)
        assert cls.db_type == db_type
        assert cls.default_port > 0


def test_new_types_have_meta():
    meta = engine_meta_map()
    for db_type in ("mogdb", "antdb", "fusiondb", "sgrbdpg", "polardb_pg",
                    "tdsql_mysql", "hotdb", "polardb_mysql"):
        m = meta.get(db_type) or {}
        assert m.get("description"), "%s 缺能力描述" % db_type
        assert m.get("backup_modes"), "%s 缺 backup_modes" % db_type


def test_engine_count_grew():
    # 扩展前 29，扩展后 37（含 vm 动态注册可能更多）
    assert len(ENGINE_REGISTRY) >= 36   # 扩展前 28，扩展后 36（vm 为动态注册）
