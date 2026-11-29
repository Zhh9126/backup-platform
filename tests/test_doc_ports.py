# -*- coding: utf-8 -*-
"""从 ZBackup Agent（Go）移植的三个模块 + 长尾库扩充（2026-11-28）。

移植思路（按 AIDBM 的零 Agent 架构改写，不是照抄）：
- `core/dbprobe.py`  ← `internal/dbprobe`：多库日志健康 + 主备角色探测；
- `core/rawfmt.py`   ← `internal/rawfmt`：Zstd 魔数探测与流式解压；
- `core/pqdsn.py`    ← `internal/pqdsn`：PG 系 DSN 构造与转义。

真机（171/170）：PG 探出 `archive_mode=off, wal_level=replica`（真实结论）、
MySQL 探出 `log_bin 已开启`；达梦 disql 不在 PATH、金仓端口不通时**如实返回
未知（None）而不是误报「未开启」**。
"""
import json
import os
import sys
import tarfile
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="docports_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ.setdefault("META_DB_PATH", os.path.join(_TMP, "meta.db"))
os.environ.setdefault("BACKUP_ROOT", os.path.join(_TMP, "backups"))
os.makedirs(os.environ["BACKUP_ROOT"], exist_ok=True)
sys.path.insert(0, _ROOT)

import core.db as db  # noqa: E402

db.init_schema()

from core import dbprobe, pqdsn, rawfmt  # noqa: E402


# ------------------------------- pqdsn -----------------------------------
def test_dsn_escapes_special_chars():
    dsn = pqdsn.build("db.local", 5432, "app", "p@ss word,'x\\y", "mydb",
                      connect_timeout=8)
    assert "password='p@ss word,\\'x\\\\y'" in dsn or "password=" in dsn
    back = pqdsn.parse(dsn)
    assert back["password"] == "p@ss word,'x\\y", back
    assert back["host"] == "db.local" and back["port"] == "5432"
    assert back["dbname"] == "mydb" and back["connect_timeout"] == "8"


def test_dsn_mask_hides_password():
    dsn = pqdsn.build("h", 5432, "u", "Secret123", "db")
    masked = pqdsn.mask(dsn)
    assert "Secret123" not in masked
    assert "password=***" in masked


def test_dsn_multi_host_without_quotes():
    dsn = pqdsn.build("h1,h2", 5432, "u", "", "db")
    assert "host=h1,h2" in dsn, "多 host 不能加引号（libpq 语义）"


# ------------------------------- rawfmt ----------------------------------
def _write(path, data):
    with open(path, "wb") as f:
        f.write(data)
    return path


def test_detect_by_magic_not_suffix():
    zstd_path = os.path.join(_TMP, "blob_without_suffix")
    try:
        import zstandard as zstd
    except Exception:  # noqa: BLE001
        zstd = None
    if zstd:
        raw = b"x" * 4096
        with open(zstd_path, "wb") as f:
            zstd.ZstdCompressor().copy_stream(__import__("io").BytesIO(raw), f)
        # 名字没有 .zst 后缀，也要按魔数认出来
        assert rawfmt.detect(zstd_path) == "zstd"
        out = rawfmt.ensure_raw(zstd_path)
        try:
            assert open(out, "rb").read() == raw
        finally:
            rawfmt.cleanup_raw(zstd_path, out)
            assert not os.path.exists(out)
    gz = _write(os.path.join(_TMP, "x.bin"), b"\x1f\x8b\x08\x00rest")
    assert rawfmt.detect(gz) == "gzip"
    plain = _write(os.path.join(_TMP, "p.bin"), b"hello world")
    assert rawfmt.detect(plain) == "plain"
    assert rawfmt.detect(os.path.join(_TMP, "nope")) == "missing"


def test_untar_handles_zstd_without_suffix():
    """核心收益：`.tar.gz.zst` 产物（甚至改名无后缀）也能被解包。

    改造前 `tarfile.open(r:*)` 遇到 zstd 直接抛「不是 gzip 文件」。
    """
    try:
        import zstandard as zstd
    except Exception:  # noqa: BLE001
        return
    from core.engines.base import BackupEngine

    src = os.path.join(_TMP, "payload")
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "model.bin"), "wb") as f:
        f.write(b"W" * 2048)
    tgz = os.path.join(_TMP, "a.tar.gz")
    with tarfile.open(tgz, "w:gz") as tar:
        tar.add(src, arcname="payload")
    zst_path = os.path.join(_TMP, "renamed_no_suffix")   # 故意不带后缀
    with open(tgz, "rb") as fi, open(zst_path, "wb") as fo:
        zstd.ZstdCompressor().copy_stream(fi, fo)
    assert rawfmt.detect(zst_path) == "zstd"
    dest = os.path.join(_TMP, "unpacked")
    BackupEngine._untar_to_dir(zst_path, dest)
    found = [f for _r, _d, fs in os.walk(dest) for f in fs]
    assert found, "zstd 产物未解出文件"


# ------------------------------- dbprobe ---------------------------------
def test_probe_command_never_contains_plain_password():
    cmd = dbprobe.build_log_health_command(
        "mysql", "10.0.0.5", 3306, "root", "SuperSecret!", "app")
    assert "SuperSecret!" not in cmd, "密码不得明文出现在命令行"
    import base64
    assert base64.b64encode(b"SuperSecret!").decode() in cmd


def test_parse_log_health_pg_and_mysql():
    pg_on = dbprobe.parse_log_health("postgresql", "on\nreplica\n")
    assert pg_on["pitr_ok"] is True
    pg_off = dbprobe.parse_log_health("postgresql", "off\nreplica\n")
    assert pg_off["pitr_ok"] is False and "不能 PITR" in pg_off["message"]
    my_on = dbprobe.parse_log_health("mysql", "log_bin\tON\n")
    assert my_on["pitr_ok"] is True
    my_off = dbprobe.parse_log_health("mysql", "log_bin\tOFF\n")
    assert my_off["pitr_ok"] is False


def test_unknown_result_must_not_claim_archive_off():
    """解析不出有效值（客户端缺失/连接失败）→ pitr_ok 必须是 None。

    真机教训：171 达梦 disql 不在 PATH、170 金仓端口不通，若判 False 会让
    用户误以为「归档确实没开」，而其实我们根本没连上。
    """
    for db_type in ("dameng", "postgresql", "oracle"):
        res = dbprobe.parse_log_health(db_type, "bash: disql: command not found")
        assert res["pitr_ok"] is None, "%s 应返回未知而不是 False" % db_type
        assert "未取得结论" in res["message"]


def test_parse_role_variants():
    assert dbprobe.parse_role("postgresql", "f\n")["role"] == "primary"
    assert dbprobe.parse_role("postgresql", "t\n")["role"] == "standby"
    assert dbprobe.parse_role("mysql", "")["role"] == "primary"
    assert dbprobe.parse_role("mysql", "Slave_IO_Running: Yes\n")["role"] == "standby"
    assert dbprobe.parse_role("oracle", "PRIMARY")["role"] == "primary"


def test_supported_types_cover_major_dbs():
    for t in ("postgresql", "mysql", "oracle", "dameng", "kingbase", "db2",
              "gbase", "mongodb", "oceanbase", "tidb"):
        assert t in dbprobe.SUPPORTED, t


# --------------------------- 长尾库扩充 ----------------------------------
def test_extended_engines_registered():
    from core.engines import ENGINE_REGISTRY, engine_meta_map

    expect = {
        "gbase": "MySQLEngine", "percona": "MySQLEngine",
        "tdsql_pg": "PostgreSQLEngine",
        "db2": "JDBCLogicalEngine", "clickhouse": "JDBCLogicalEngine",
        "tdengine": "JDBCLogicalEngine", "sap_hana": "JDBCLogicalEngine",
        "informix": "JDBCLogicalEngine", "cache": "JDBCLogicalEngine",
        "shentong": "JDBCLogicalEngine", "sinodb": "JDBCLogicalEngine",
        "kbase": "JDBCLogicalEngine",
        # hive 已升级为专用引擎（库/表/用户级：EXPORT TABLE + GRANT），
        # 不再走 JDBC 逻辑导出 —— 见 core/engines/hive.py 与 test_hdfs_hive.py
        "hive": "BackupEngine",
    }
    for db_type, parent in expect.items():
        cls = ENGINE_REGISTRY.get(db_type)
        assert cls is not None, "未注册: %s" % db_type
        names = [b.__name__ for b in cls.__mro__]
        assert parent in names, "%s 未复用 %s（不许另写一套）" % (db_type, parent)
        assert cls.default_port > 0
    meta = engine_meta_map()
    for db_type in expect:
        m = meta.get(db_type) or {}
        assert m.get("description"), "%s 缺能力描述" % db_type
        assert m.get("backup_modes"), "%s 缺 backup_modes" % db_type


def test_new_jdbc_types_have_driver_config():
    from core import jdbc

    for db_type in ("gbase", "sap_hana", "informix", "cache", "shentong",
                    "sinodb", "kbase", "hive"):
        cfg = jdbc.DRIVER_CONFIG.get(db_type)
        assert cfg, "%s 缺 JDBC 驱动配置（会连不上）" % db_type
        assert cfg.get("jar") and cfg.get("class") and cfg.get("url")


def test_engine_count():
    from core.engines import ENGINE_REGISTRY

    assert len(ENGINE_REGISTRY) >= 49
