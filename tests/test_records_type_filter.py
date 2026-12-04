# -*- coding: utf-8 -*-
"""备份记录页：类型筛选 + 列样式（2026-12-04 用户要求）。

诉求：
1. 对象存储 / 网络存储 / 网络设备 / 操作系统 / 虚机平台 / 容器集群 / AI 模型 /
   知识库的备份记录，统一到「备份记录」页按类型查看（新增类型下拉）；
2. 「业务系统」列不要背景色/加粗，「备份方式」列不要彩色徽章。

本文件做静态契约：控件、分组表、URL 预置、样式回归，防止后续改动把它们弄回去。
"""
import io
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    return io.open(os.path.join(ROOT, *parts), encoding="utf-8").read()


def test_records_page_has_type_filter():
    tpl = _read("templates", "records.html")
    assert 'id="recordTypeFilter"' in tpl, "备份记录页缺少「类型」下拉"
    # 10 个选项：全部 + 库表数据 + 8 类负载 + 文件目录
    for val in ("db", "file", "object_storage", "nas", "netdev",
                "os", "vm", "container", "ai", "rag"):
        assert 'value="%s"' % val in tpl, "类型下拉缺少选项: %s" % val
    for label in ("库表数据", "文件目录", "对象存储", "网络存储", "网络设备",
                  "操作系统", "虚机平台", "容器集群", "AI 模型", "知识库"):
        assert label in tpl, "类型下拉缺少文案: %s" % label


def test_type_groups_cover_legacy_names():
    js = _read("static", "js", "app.js")
    assert "REC_TYPE_GROUPS" in js and "recTypeMatch" in js
    for key in ("file", "object_storage", "nas", "netdev", "os",
                "vm", "container", "ai", "rag"):
        assert re.search(r"\b%s:\s*\[" % key, js), "分组缺少 %s" % key
    # 历史命名兼容：ai/ai_backup、rag/rag_backup、container/docker/k8s、synology/ndmp
    for alias in ('"ai_backup"', '"rag_backup"', '"docker"', '"k8s"', '"synology"', '"ndmp"'):
        assert alias in js, "分组未兼容历史类型名 %s" % alias
    # san（LAN-Free 磁带）不归任何专类，但必须从「库表数据」里排除
    assert '"san"' in js


def test_filter_wired_into_load_records():
    js = _read("static", "js", "app.js")
    assert 'recTypeMatch(r, typeKey)' in js, "loadRecords 未应用类型过滤"
    assert 'rtSel.onchange = loadRecords' in js, "类型下拉未绑定刷新"
    # 其它页面下钻：/records?type=xxx 预置筛选
    assert 'urlParams.get("type")' in js, "未支持 ?type= 预置类型"


def test_biz_and_mode_columns_have_no_emphasis():
    js = _read("static", "js", "app.js")
    # 业务系统：不再 fw-bold
    m = re.search(r"var fmtBizCell = function \(r\) \{(.*?)\};", js, re.S)
    assert m, "fmtBizCell 未找到"
    assert "fw-bold" not in m.group(1), "业务系统列仍在加粗"
    # 备份方式：不再用 badge（无背景色）
    m2 = re.search(r"const modeCell = r\.backup_mode(.*?);", js, re.S)
    assert m2, "modeCell 未找到"
    assert "badge" not in m2.group(1), "备份方式列仍在使用彩色徽章"


def test_other_pages_link_to_unified_records():
    for fname, typ in (("object_storage.html", "object_storage"),
                       ("netdev.html", "netdev"),
                       ("os_backup.html", "os"),
                       ("synology.html", "nas")):
        tpl = _read("templates", fname)
        assert "/records?type=%s" % typ in tpl, "%s 缺少统一记录入口" % fname


def test_restore_records_has_same_type_filter():
    """恢复记录页：与备份记录页同一套类型口径（2026-12-04 追加）。"""
    tpl = _read("templates", "restore_records.html")
    assert 'id="restoreTypeFilter"' in tpl, "恢复记录页缺少「类型」下拉"
    for val in ("db", "file", "object_storage", "nas", "netdev",
                "os", "vm", "container", "ai", "rag"):
        assert 'value="%s"' % val in tpl, "恢复记录类型下拉缺少选项: %s" % val
    js = _read("static", "js", "app.js")
    # 复用同一分组函数，且接线到 initRestoreRecords 与 change 事件
    assert "recTypeMatch(r, typeKey)" in js
    assert 'restoreTypeFilter").value' in js
    assert 'tf.addEventListener("change", initRestoreRecords)' in js
    # 支持 /restore_records?type=xxx 下钻
    assert 'new URLSearchParams(location.search).get("type")' in js
