# -*- coding: utf-8 -*-
"""深色主题门禁：不允许写死浅色背景（2026-11-28）。

用户反馈切深色后仪表盘/若干页面残留白块。本机 CentOS 7（glibc 2.17）跑不了
新版 Chromium，无法做真实渲染比对，改用静态规则扫描并把清单归零作为门禁：

- 背景必须用 `var(--card-bg | --page-bg | --input-bg)`；
- 语义色用 `var(--success-light | --warning-light | --error-light)`；
- 唯一豁免：`templates/base.html` 的首帧防闪内联样式（紧跟深色覆盖）。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, os.path.join(_ROOT, "scripts", "qa"))
sys.path.insert(0, _ROOT)

import check_dark_theme as cdt  # noqa: E402


def test_no_hardcoded_light_backgrounds():
    hits = cdt.scan()
    msg = "\n".join("  %s | %s | %s" % (h["file"], h["selector"], h["decl"])
                    for h in hits[:40])
    assert not hits, "存在写死浅色背景（深色主题会漏白）：\n" + msg


def test_dashboard_uses_theme_vars():
    """仪表盘曾是最严重的白块页：内联样式必须改用主题变量。"""
    path = os.path.join(_ROOT, "templates/dashboard.html")
    src = open(path, encoding="utf-8").read()
    assert "var(--card-bg)" in src and "var(--text-primary)" in src
    for bad in ("background:#fff", "background: #fff", "background:#f8fafc",
                "#eef2f7", "#334155"):
        assert bad not in src, "仪表盘仍写死浅色: %s" % bad


def test_dark_overrides_exist_for_bootstrap_light_classes():
    css = open(os.path.join(_ROOT, "static/css/app.css"), encoding="utf-8").read()
    for cls in (".bg-white", ".bg-light", ".progress", ".table-light", ".toast"):
        assert ':root[data-theme="dark"] %s' % cls in css, "缺少深色覆盖: %s" % cls


def test_restore_center_dark_overrides():
    css = open(os.path.join(_ROOT, "static/css/restore-center.css"),
               encoding="utf-8").read()
    # 变量名写错会让深色回落成 #fff（曾真实发生：--bg-card 应为 --card-bg）
    assert "var(--bg-card," not in css
    assert ':root[data-theme="dark"] .rc-card' in css
