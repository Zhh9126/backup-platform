# -*- coding: utf-8 -*-
"""页面自动刷新回归（静态契约）。

背景（2026-11-27）：此前只有实时面板/监控等少数页面自带轮询，任务列表里的
「下次执行」、备份记录、克隆/VDB 状态等**定时任务数据**必须手动点刷新。
现统一按 body[data-page] 注册刷新函数，30 秒一轮。本测试锁住几个容易回退的点：
1. 关键页面都在刷新目标表里
2. 页面切后台暂停、回前台立即补刷
3. 弹窗打开时跳过（不打断正在编辑的表单）
4. 开关状态持久化 + UI 按钮存在
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8", errors="replace") as f:
        return f.read()


def test_app_js_has_auto_refresh():
    src = _read("static", "js", "app.js")
    assert "initAutoRefresh" in src
    assert "INTERVAL_MS = 30000" in src


def test_key_pages_registered():
    src = _read("static", "js", "app.js")
    seg = src[src.index("initAutoRefresh"):]
    for page in ("tasks", "records", "restore_records", "clone", "vdb",
                 "drills", "file_backup", "data-compare"):
        pat = r"[\"']?%s[\"']?\s*:" % re.escape(page)
        assert re.search(pat, seg), "页面 %s 未注册自动刷新" % page


def test_pauses_when_hidden_or_modal_open():
    src = _read("static", "js", "app.js")
    assert "document.hidden" in src
    # 弹窗已迁移到原生 <dialog>：打开判据是 open 属性，不再是 Bootstrap 的 .show
    assert 'document.querySelector("dialog.stx-modal[open]")' in src
    assert "visibilitychange" in src


def test_switch_persisted_in_localstorage():
    src = _read("static", "js", "app.js")
    assert "aidbm-auto-refresh" in src
    assert "localStorage.setItem" in src


def test_fab_button_and_style_exist():
    html = _read("templates", "base.html")
    assert 'id="autoRefreshFab"' in html
    assert "autoRefreshLabel" in html
    css = _read("static", "css", "app.css")
    assert ".auto-fab" in css


def test_data_compare_exposes_refresh_hook():
    """数据对比页是 Preact 组件，必须导出刷新入口供自动刷新调用。"""
    src = _read("static", "js", "data_compare_preact.js")
    assert "window.dcRefresh" in src


def test_static_assets_bump_cache():
    """改 JS/CSS 必须同步升缓存戳，否则用户浏览器永远拿旧文件。"""
    html = _read("templates", "base.html")
    m = re.search(r"app\.js\?v=(\d+)", html)
    assert m and int(m.group(1)) >= 2026112703, m.group(0) if m else "missing"
