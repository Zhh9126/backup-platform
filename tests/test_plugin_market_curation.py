# -*- coding: utf-8 -*-
"""插件市场清理：能内置的内置，下不动的下架（2026-12-01 用户口径）。

用户原话：「这些都内置吧，如果下载不了，就把这些取掉吧」——现场 pgBackRest
点一键安装必然失败（离线环境访问不了 GitHub，且 URL 已 404）。处理原则：

1. **平台不依赖**的第三方工具 → 下架（清单保留 + ``hidden``，不再出现在市场、
   不再参与推荐，避免"点了必然失败"的按钮）；
2. **平台实际使用且随仓库/镜像分发**的 → ``builtin``（内置，不可卸载）；
3. **操作系统/libtvirt 等自带**的 → ``server_provided``（显示"系统自带"，
   只做检测，不给安装按钮）。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="plugin_curation_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

from core import plugin_catalog as catalog  # noqa: E402
from core import plugin_installer as installer  # noqa: E402

REMOVED = ("pgbackrest", "percona-toolkit", "rclone", "pigz")
BUILTIN = ("mongodb-database-tools", "redis-tools",
           "percona-xtrabackup-24", "percona-xtrabackup-80", "mariabackup")
SERVER = ("zstd", "lvm-snapshot", "virsh", "qemu-img",
          "dm-dmrman", "oracle-rman", "kingbase-sysbackup")


def test_removed_plugins_are_not_listed():
    ids = {r["id"] for r in catalog.list_plugins()}
    for pid in REMOVED:
        assert pid not in ids, "下架插件仍出现在市场: %s" % pid
        assert catalog.get_plugin(pid) is None, pid
        assert pid not in catalog.load_all(), pid


def test_removed_plugins_keep_manifest_for_future():
    """下架不等于删文件：清单仍在 manifests/ 内，置 hidden，将来内置可复用。"""
    for pid in REMOVED:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "core", "plugins", "manifests", pid + ".json")
        assert os.path.isfile(path), "下架插件应保留清单: %s" % pid
        import json
        raw = json.loads(open(path, encoding="utf-8").read())
        assert raw.get("hidden") is True, pid
        assert raw.get("hidden_note"), pid


def test_no_plugin_is_pending_install():
    """市场里不应再出现"待安装 + 可安装策略"的条目（点了必然失败的那种）。"""
    rows = catalog.list_plugins()
    pending = [r["id"] for r in rows
               if r["status"] not in ("installed", "server_provided")
               and not r.get("builtin")]
    assert pending == [], "仍有可点击安装的第三方插件: %s" % pending
    assert all(not r.get("recommended") for r in rows)


def test_builtin_plugins_report_installed():
    rows = {r["id"]: r for r in catalog.list_plugins()}
    for pid in BUILTIN:
        r = rows[pid]
        assert r["builtin"] is True, pid
        assert r["installed"] is True, "%s 应显示已内置" % pid
        assert r["builtin_note"], pid


def test_mongodb_and_redis_tools_are_bundled():
    """随仓库 tools/ 分发的客户端用相对路径登记，不依赖进程 CWD。"""
    allm = catalog.load_all()
    for pid in ("mongodb-database-tools", "redis-tools"):
        paths = allm[pid].get("bundled_paths") or []
        assert paths and any(p.startswith("tools/") for p in paths), pid


def test_system_provided_plugins_have_no_install_button():
    rows = {r["id"]: r for r in catalog.list_plugins()}
    for pid in SERVER:
        r = rows[pid]
        assert r["server_provided"] is True, pid
        assert r["install_required"] is False, pid
        # 系统自带不需要安装策略
        st = installer._select_strategy_for_os(catalog.load_all()[pid], "linux", "yum")
        assert st and st["method"] == "server_provided", pid
