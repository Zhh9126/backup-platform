# -*- coding: utf-8 -*-
"""UI 排版一致性门禁（侧栏一级菜单字号 / 页头标题字号）。

背景（2026-11-28 用户实测）：侧栏一级菜单里「普通菜单项」用的是
``var(--font-size-sm)``，而「可折叠父菜单项」（存储管理/容灾管理/运维监控/
系统设置，class=nav-parent）仍写死 ``15px`` —— 同一层级的菜单文字被渲染成两种
字号。另外页头标题在 app.css 里有两处不同定义（20px 与 22px 后者覆盖前者），
且 migration.html 用内联 ``style="font-size:1.05rem"`` 又改了字号。

这里把规则固化，避免以后再漂。
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS = os.path.join(ROOT, "static", "css", "app.css")
TPL_DIR = os.path.join(ROOT, "templates")


def _css():
    with open(CSS, encoding="utf-8") as f:
        return f.read()


def _rule_body(css, selector):
    """取**精确选择器**最后一个规则块的内容（后出现的覆盖前者）。

    前面必须是行首或右花括号：避免把
    ``.layout.sidebar-collapsed .sidebar .nav-parent`` 这类复合选择器
    误当成 ``.sidebar .nav-parent`` 本身（曾导致门禁读错规则块）。
    """
    pat = r"(?:^|[\n}])\s*" + re.escape(selector) + r"\s*\{([^}]*)\}"
    bodies = re.findall(pat, css)
    return bodies[-1] if bodies else ""


def test_sidebar_top_level_menu_font_is_unified():
    css = _css()
    link = _rule_body(css, ".sidebar .nav-link")
    parent = _rule_body(css, ".sidebar .nav-parent")
    assert "var(--font-size-sm)" in link, "一级菜单项（nav-link）字号应走 --font-size-sm"
    assert "var(--font-size-sm)" in parent, (
        "可折叠父菜单项（nav-parent）必须与普通菜单项同字号，"
        "否则同一层级出现两种字体大小")
    # 不允许再出现写死的 px 字号（15px 是历史不一致的根因）
    assert not re.search(r"font-size:\s*1[0-9]px", link + parent), \
        "侧栏一级菜单不要再写死 px 字号，统一用 --font-size-sm"


def test_sidebar_submenu_is_one_step_smaller():
    css = _css()
    sub = _rule_body(css, ".sidebar .nav-sub .nav-link")
    assert "var(--font-size-xs)" in sub, "二级子菜单应比一级小一档（--font-size-xs）"


def test_page_title_uses_single_source_of_truth():
    css = _css()
    assert "--font-size-page-title" in css, "页头标题需要唯一字号变量"
    bodies = re.findall(r"(?:^|[\n}])\s*\.page-title\s*\{([^}]*)\}", css)
    assert bodies, "未找到 .page-title 规则"
    for body in bodies:
        if "font-size" in body:
            assert "var(--font-size-page-title)" in body, (
                "所有 .page-title 的字号都必须引用 --font-size-page-title，"
                "不允许另一处写死像素值（曾出现 20px/22px 双源）")


def test_no_inline_font_size_on_titles_or_menu():
    bad = []
    for name in sorted(os.listdir(TPL_DIR)):
        if not name.endswith(".html"):
            continue
        with open(os.path.join(TPL_DIR, name), encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if "font-size" not in line:
                    continue
                if ("page-title" in line or "nav-label" in line or "nav-parent" in line):
                    bad.append("%s:%d %s" % (name, i, line.strip()[:120]))
    assert not bad, "标题/菜单不允许内联 font-size（破坏全站统一）：\n" + "\n".join(bad)
