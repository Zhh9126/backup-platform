# -*- coding: utf-8 -*-
"""备份落点持久化评估与一键迁移（2026-11-27 容器未挂卷风险）。

现场：平台跑在 Docker 里、备份目录 /data/backups 未挂卷 —— 产物写在容器
可写层，容器重建即全部丢失；旧实现只在日志文件里打一行 warning，用户要翻
日志才发现（截图里就是从「备份路径」那行红字发现的）。

覆盖：
- 风险分级：容器未挂载 + 已有产物 = critical；空目录 = warning；已挂载 = ok；
- 非容器环境不误报；
- 迁移候选目录过滤系统目录；
- migrate 真实搬移 + 拒绝系统目录/同路径；
- startup_check 把结论写进 system_logs（日志中心可见）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from core import db, platform_env, storage_safety  # noqa: E402


@pytest.fixture()
def backup_root(tmp_path):
    old = config.get_backup_root()
    root = tmp_path / "backups"
    root.mkdir()
    config.set_backup_root(str(root), origin="ui")
    yield root
    config.set_backup_root(old, origin="ui")


@pytest.fixture()
def docker_unmounted(monkeypatch):
    monkeypatch.setattr(platform_env, "in_docker", lambda: True)
    monkeypatch.setattr(platform_env, "host_path_for", lambda p: None)
    monkeypatch.setattr(platform_env, "_parse_mountinfo", lambda: [])


# --------------------------------------------------------------------- #
# 风险分级
# --------------------------------------------------------------------- #
def test_local_env_is_ok(backup_root, monkeypatch):
    monkeypatch.setattr(platform_env, "in_docker", lambda: False)
    info = storage_safety.assess()
    assert info["in_docker"] is False
    assert info["mounted"] is True
    assert info["severity"] in ("ok", "warning")


def test_container_unmounted_with_artifacts_is_critical(backup_root, docker_unmounted):
    (backup_root / "mysql").mkdir()
    (backup_root / "mysql" / "t1.tar").write_bytes(b"x" * 2048)
    info = storage_safety.assess()
    assert info["mounted"] is False
    assert info["severity"] == "critical"
    assert info["artifacts"]["count"] >= 1
    assert "全部丢失" in info["message"]
    assert any("docker run" in s for s in info["fix_steps"])
    assert info["docker_flag"].startswith("-v ")


def test_container_unmounted_empty_is_warning(backup_root, docker_unmounted):
    info = storage_safety.assess()
    assert info["severity"] == "warning"
    assert info["artifacts"]["count"] == 0


def test_container_mounted_is_ok(backup_root, monkeypatch):
    monkeypatch.setattr(platform_env, "in_docker", lambda: True)
    monkeypatch.setattr(platform_env, "host_path_for",
                        lambda p: "/opt/aidbm/data/backups")
    (backup_root / "a.tar").write_bytes(b"x")
    info = storage_safety.assess()
    assert info["mounted"] is True
    assert info["severity"] == "ok"
    assert info["host_path"] == "/opt/aidbm/data/backups"


# --------------------------------------------------------------------- #
# 候选目录
# --------------------------------------------------------------------- #
def test_candidates_skip_system_paths(monkeypatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(platform_env, "_parse_mountinfo", lambda: [
        ("/proc", "proc"), ("/sys", "sysfs"), ("/etc/hosts", "/etc/hosts"),
        (str(data), "/dev/sdb1")])
    cands = storage_safety.candidates()
    paths = [c["path"] for c in cands]
    assert str(data) in paths
    assert not any(p.startswith("/proc") or p.startswith("/sys") for p in paths)
    assert not any(p.startswith("/etc") for p in paths)
    assert "free_human" in cands[0]


# --------------------------------------------------------------------- #
# 迁移
# --------------------------------------------------------------------- #
def test_migrate_moves_artifacts(backup_root, tmp_path):
    (backup_root / "mysql").mkdir()
    (backup_root / "mysql" / "a.tar").write_bytes(b"hello")
    target = tmp_path / "newroot"
    res = storage_safety.migrate(str(target))
    assert res["ok"] is True
    assert (target / "mysql" / "a.tar").read_bytes() == b"hello"
    assert res["moved"] and "mysql" in res["moved"]
    assert config.get_backup_root().rstrip("/") == str(target).rstrip("/")


def test_migrate_rejects_system_dir(backup_root):
    for bad in ("/etc/aidbm", "/proc/backup", "/"):
        with pytest.raises(ValueError):
            storage_safety.migrate(bad)


def test_migrate_rejects_same_path(backup_root):
    with pytest.raises(ValueError) as e:
        storage_safety.migrate(str(backup_root))
    assert "相同" in str(e.value)


def test_migrate_reports_conflict(backup_root, tmp_path):
    (backup_root / "mysql").mkdir()
    (backup_root / "mysql" / "a.tar").write_bytes(b"1")
    target = tmp_path / "newroot"
    (target / "mysql").mkdir(parents=True)
    (target / "mysql" / "a.tar").write_bytes(b"2")
    res = storage_safety.migrate(str(target))
    assert res["failed"] and "mysql" in res["failed"][0]
    assert (target / "mysql" / "a.tar").read_bytes() == b"2", "冲突时不能覆盖已有产物"


# --------------------------------------------------------------------- #
# 启动自检写系统日志
# --------------------------------------------------------------------- #
def test_startup_check_writes_system_log(backup_root, docker_unmounted, monkeypatch):
    (backup_root / "x.tar").write_bytes(b"x")
    info = storage_safety.startup_check()
    assert info["severity"] == "critical"
    rows = db.query("SELECT level, source, message FROM system_logs "
                    "WHERE source='storage_safety' ORDER BY id DESC LIMIT 3")
    assert rows and rows[0]["level"] == "ERROR"
    assert "容器" in rows[0]["message"]


def test_program_dir_with_artifacts_is_warning(backup_root, monkeypatch, tmp_path):
    """备份目录在程序安装目录内（非 data/）且已有产物 → warning。

    现场：容器里 /data/backups 未挂卷；非容器部署时备份落在程序目录内，
    重新部署/升级同样会丢——旧 persistence 判定在部分环境会误判成 info。
    """
    fake_base = tmp_path / "app"
    fake_base.mkdir()
    root = fake_base / "backups"
    root.mkdir()
    (root / "a.tar").write_bytes(b"x")
    monkeypatch.setattr(config, "BASE_DIR", str(fake_base))
    monkeypatch.setattr(platform_env, "in_docker", lambda: False)
    config.set_backup_root(str(root), origin="ui")
    try:
        info = storage_safety.assess()
        assert info["severity"] == "warning"
        assert "程序安装目录" in info["message"]
        assert info["fix_steps"]
    finally:
        config.set_backup_root(str(backup_root), origin="ui")


def test_program_data_dir_is_not_flagged(tmp_path, monkeypatch):
    fake_base = tmp_path / "app"
    data = fake_base / "data" / "backups"
    data.mkdir(parents=True)
    (data / "a.tar").write_bytes(b"x")
    monkeypatch.setattr(config, "BASE_DIR", str(fake_base))
    monkeypatch.setattr(platform_env, "in_docker", lambda: False)
    old = config.get_backup_root()
    config.set_backup_root(str(data), origin="ui")
    try:
        info = storage_safety.assess()
        assert info["severity"] != "critical"
        assert "程序安装目录" not in info["message"]
    finally:
        config.set_backup_root(old, origin="ui")
