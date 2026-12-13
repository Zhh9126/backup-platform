# -*- coding: utf-8 -*-
"""数据恢复二级菜单 + 7 类恢复目录契约（2026-11-28）。

用户要求：
1. 「容器 / K8s 备份」改为「容器/K8s备份」（去空格）；
2. 各资源页的恢复能力统一收进「数据恢复」，并按类型拆成二级菜单
   （数据库 / 文件与 NAS / 对象存储 / 虚拟机 / 操作系统 / AI 大模型 / 网络设备）；
3. 恢复目录（catalog）支持这 7 类，操作系统走自己的记录表与恢复接口。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)


def _src(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_container_title_has_no_spaces():
    html = _src("templates/container.html")
    assert "容器/K8s备份" in html
    assert "容器 / K8s 备份" not in html
    base = _src("templates/base.html")
    # 2026-12-04：侧栏菜单统一命名为「容器集群」（与备份记录类型下拉、恢复目录一致），
    # 断言放宽为「旧名或现行名，且不带空格写法」——去空格的产品要求本身不变。
    assert ("容器/K8s备份" in base) or ("容器集群" in base)
    assert "容器 / K8s 备份" not in base


def test_restore_nav_is_grouped():
    base = _src("templates/base.html")
    assert 'id="rcNavParent"' in base and 'id="rcNavSub"' in base
    for cat in ("db", "file", "obj", "vm", "os", "ai", "netdev"):
        assert "/restore?cat=%s" % cat in base, cat
    # 恢复校验 / 特殊恢复 也归到同一二级菜单
    assert "/restore-verify" in base and "/scan-fs" in base


def test_categories_cover_seven_types():
    from core import recovery_catalog
    assert tuple(recovery_catalog.CATEGORIES) == (
        "db", "file", "obj", "vm", "os", "ai", "netdev")


def test_os_uses_own_table_and_endpoint():
    src = _src("core/recovery_catalog.py")
    # 操作系统记录在 os_backup_records，不能当成 backup_records
    assert "os_backup_records" in src
    assert 'category == "os"' in src
    js = _src("static/js/restore-center.js")
    assert "/api/os-backup/restore" in js
    assert "archive_path" in js


def test_restore_page_has_no_duplicate_type_cards():
    """恢复页不再重复排横向类型卡片（2026-11-28 用户要求）。

    类型切换统一由左侧「数据恢复」二级菜单（?cat=）完成，页内只在标题旁
    显示「当前恢复类型」标签；同一信息排两遍反而让人不知道该点哪个。
    """
    html = _src("templates/restore.html")
    assert 'class="rc-types"' not in html, "不应再有横向类型卡片区"
    assert "data-rc-type=" not in html, "不应再有卡片按钮"
    assert 'id="rcCurrentType"' in html, "页头应有当前类型标签"
    # 旧的「文件 / NAS」（带空格）写法不允许回归
    assert "文件 / NAS" not in html
    # 类型切换仍由左侧菜单提供（base.html 里的 7 个 ?cat= 链接）
    base = _src("templates/base.html")
    for cat in ("db", "file", "obj", "vm", "os", "ai", "netdev"):
        assert "/restore?cat=%s" % cat in base, cat


def test_vm_page_links_to_restore_center():
    js = _src("static/js/vm.js")
    assert "/restore?cat=vm&rp_id=" in js


# ---------------------------------------------------------------------------
# 「最近恢复作业」按当前恢复类型过滤（2026-11-29 用户反馈：数据库恢复页
# 里混着 SAN/Docker/Redis 的作业，看不出这一类的历史）
# ---------------------------------------------------------------------------
def test_category_of_mapping():
    from core import recovery_catalog as rc

    assert rc.category_of("postgresql") == "db"
    assert rc.category_of("redis") == "db"          # Redis 是数据库，不是文件
    assert rc.category_of("docker") == "file"
    assert rc.category_of("san") == "file"          # 虚拟带库属存储侧产物
    assert rc.category_of("ndmp") == "file"
    assert rc.category_of("hdfs") == "file"
    assert rc.category_of("object_storage") == "obj"
    assert rc.category_of("vm") == "vm"
    assert rc.category_of("os") == "os"
    assert rc.category_of("netdev") == "netdev"


def test_types_for_category_are_disjoint():
    from core import recovery_catalog as rc

    seen = {}
    for cat in rc.CATEGORIES:
        for t in rc.types_for_category(cat):
            assert t not in seen, "类型 %s 同时出现在 %s 和 %s" % (t, seen[t], cat)
            seen[t] = cat
    assert seen.get("postgresql") == "db" and seen.get("docker") == "file"


def test_list_restores_filters_by_db_types():
    from core import db, models

    tid = models.create_task({"name": "UT-hist", "db_type": "mysql",
                              "host": "127.0.0.1", "backup_mode": "logical",
                              "backup_type": "full", "enabled": 0,
                              "schedule_type": "manual"})
    rid = models.create_record({
        "task_id": tid, "db_type": "mysql", "backup_type": "full",
        "backup_mode": "logical", "status": "success",
        "backup_path": "/tmp/ut-hist.tar.gz", "size_bytes": 1,
        "started_at": db.now_iso(), "finished_at": db.now_iso(),
        "message": "ut"})
    models.create_restore({"task_id": tid, "record_id": rid,
                           "status": "success", "target_db": "ut_target",
                           "started_at": db.now_iso()})
    only_db = models.list_restores(db_types=["mysql"])
    only_obj = models.list_restores(db_types=["object_storage"])
    assert all(str(r.get("db_type")) == "mysql" for r in only_db)
    assert only_obj == [] or all(str(r.get("db_type")) == "object_storage"
                                 for r in only_obj)


def test_history_js_requests_with_category():
    js = _src("static/js/restore-center.js")
    assert "/api/restores?category=" in js, "作业列表必须按当前类型请求"
    # VM 作业只在 vm 类加载（否则又会混进来）
    assert 'cat === "vm"' in js
