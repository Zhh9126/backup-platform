# -*- coding: utf-8 -*-
"""插件市场「服务器自带」终态回归。

背景（现场 2026-12-01 反馈）：插件市场里 dmrman / Oracle RMAN / 金仓
sys_basebackup 这三个「随数据库软件装在数据库服务器上」的工具，清单里既没有
包管理器命令也没有离线包地址，策略解析返回 None，被安装器当成
「安装失败：当前系统暂不支持此插件的自动安装」。而这三个工具按产品的零安装
原则本来就不该由平台安装——平台是经 SSH 在数据库服务器上直接调用它们的
绝对路径。

本文件锁住四件事：
1. 三个清单必须标 server_provided，且策略恒为 server_provided（任何 OS）；
2. 列表/详情状态归一为 server_provided，不算「待安装」、不参与推荐，
   并清掉历史点击留下的失败文案；
3. 一键安装入口直接返回免安装成功，不再落 failed；
4. 无关插件（pigz 等）行为不变，且 recommended / strategy_available 是布尔。
"""
import json

import pytest

from core import plugin_catalog as catalog
from core import plugin_installer as installer

SERVER_PROVIDED_IDS = ("dm-dmrman", "oracle-rman", "kingbase-sysbackup")


@pytest.fixture()
def isolated_state(tmp_path, monkeypatch):
    """把状态/日志/安装目录隔离到 tmp，避免污染仓库内 core/plugins/。"""
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    installed = tmp_path / "installed"
    for d in (state, logs, installed):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(installer, "STATE_DIR", state)
    monkeypatch.setattr(installer, "LOG_DIR", logs)
    monkeypatch.setattr(installer, "INSTALL_ROOT", installed)
    return state


def test_manifests_declare_server_provided():
    allm = catalog.load_all()
    for pid in SERVER_PROVIDED_IDS:
        m = allm[pid]
        assert m.get("server_provided") is True, pid
        assert m.get("server_provided_note"), pid


@pytest.mark.parametrize("os_name,pm", [
    ("linux", "yum"), ("linux", "apt"), ("linux", None),
    ("windows", None), ("unknown", None),
])
def test_strategy_is_server_provided_on_any_os(os_name, pm):
    """免安装结论与 OS / 包管理器无关——不能因为探测不到就退回 None。"""
    allm = catalog.load_all()
    for pid in SERVER_PROVIDED_IDS:
        st = installer._select_strategy_for_os(allm[pid], os_name, pm)
        assert st and st["method"] == "server_provided", (pid, os_name, pm)
        assert st.get("note")


def test_install_returns_ok_and_persists_server_provided(isolated_state,
                                                         monkeypatch):
    """点一键安装不再报错：直接给免安装结论，并把状态纠正为 server_provided。"""
    calls = []
    monkeypatch.setattr(installer, "_persist_db",
                        lambda *a, **kw: calls.append((a, kw)))

    # 先伪造一次历史失败，模拟现场卡片上的「失败」痕迹
    installer._write_state("dm-dmrman", {
        "id": "dm-dmrman", "plugin_id": "dm-dmrman",
        "name": "达梦 dmrman（物理备份/还原）",
        "status": "failed",
        "message": "当前系统暂不支持此插件的自动安装，请参考插件说明手工安装",
    }, host_key="local")

    res = installer.install("dm-dmrman")
    assert res["ok"] is True
    assert res.get("server_provided") is True
    assert "无需" in (res.get("message") or "") or "服务器" in (
        res.get("message") or "")
    # 没有派发失败记录
    assert all("failed" != (a[2] if len(a) > 2 else kw.get("status"))
               for a, kw in calls)
    state = installer.get_state("dm-dmrman", host_key="local")
    assert state["status"] == "server_provided"


def test_list_plugin_status_is_server_provided(isolated_state):
    rows = {r["id"]: r for r in catalog.list_plugins()}
    for pid in SERVER_PROVIDED_IDS:
        r = rows[pid]
        assert r["server_provided"] is True, pid
        assert r["install_required"] is False, pid
        assert r["status"] == "server_provided", pid
        assert r["recommended"] is False, pid
        # 历史失败文案必须被清掉，否则卡片上还挂着"不支持自动安装"
        assert not r["last_message"], pid


def test_list_plugin_clears_stale_failed_message(isolated_state):
    """即使状态文件里是 failed，列表也不能再显示失败。"""
    installer._write_state("oracle-rman", {
        "id": "oracle-rman", "plugin_id": "oracle-rman",
        "name": "Oracle RMAN（物理备份）",
        "status": "failed",
        "message": "当前系统暂不支持此插件的自动安装，请参考插件说明手工安装",
    }, host_key="local")
    rows = {r["id"]: r for r in catalog.list_plugins()}
    r = rows["oracle-rman"]
    assert r["status"] == "server_provided"
    assert r["last_message"] == ""


def test_get_plugin_status_is_server_provided(isolated_state):
    for pid in SERVER_PROVIDED_IDS:
        d = catalog.get_plugin(pid)
        assert d["server_provided"] is True, pid
        assert d["status"] == "server_provided", pid
        assert d["install_required"] is False, pid


def test_recommend_excludes_server_provided(isolated_state):
    rows = catalog.recommend_for_host(["dameng", "oracle", "kingbase"])
    ids = {r["id"] for r in rows}
    for pid in SERVER_PROVIDED_IDS:
        assert pid not in ids, pid


def test_other_plugins_unaffected_and_flags_are_bool(isolated_state):
    """在架插件的标志位都必须是布尔（前端直接消费，不能是 None/字符串）。

    2026-12-01 插件市场清理后，原先作为"对照组"的 pigz 已下架（平台压缩走
    zstd），故改为对**全部在架插件**统一断言布尔性，并锁定 pigz 不再出现。
    """
    rows = catalog.list_plugins()
    assert rows, "插件目录不应为空"
    for r in rows:
        for flag in ("recommended", "strategy_available", "install_required",
                     "server_provided", "builtin", "installed"):
            assert isinstance(r.get(flag), bool), (r.get("id"), flag, r.get(flag))
    # 已下架的对照组不得再出现（避免"看似还在、点了必然失败"）
    assert "pigz" not in {r["id"] for r in rows}


def test_status_map_covers_server_provided():
    assert installer._map_status_to_db("server_provided") == "server_provided"
