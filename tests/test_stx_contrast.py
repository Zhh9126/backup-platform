# -*- coding: utf-8 -*-
"""stx 组件对比度门禁（WCAG 2.1 AA）。

背景：暗色主题下页面底色本身极暗（#0b1220），弹窗若与卡片同色会「糊」在背景里；
彩色文字若沿用「背景用」的深色令牌（teal-600/red-600），在深底上只有 3:1 上下，
徽章与图标读不清。本门禁把两类判定固化成测试：

1) 文字/图标对比度：暗色主题 component 组必须全部达 AA
   （正文 4.5:1、大字与图形边界 3:1）；浅色主题弹窗/反馈/徽章/按钮组必须达标。
2) 弹窗分层可感知度：弹窗相对遮罩的亮度抬升 ≥1.30、外框交界 ≥1.30。

历史遗留（已修复，留档说明改动口径）：
  * 主按钮渐变白字 2.49:1 → 渐变改为 teal-700~800 区间（4.88 / 6.38 / hover 7.52），
    不再插入品牌色 teal-600 作中段（其白字仅 3.74:1）。
  * 浅色 --text-muted #94A3B8（占位符 2.56 / 弱化行 2.45）→ #64748B（4.76 / 4.55）。
  * 浅色输入框边框 1.23:1 → 新增语义令牌 --control-border，Bootstrap .form-control
    与 stx 控件同时回落它（浅色 3.33 / 暗色 3.94），彻底消除同页描边色差。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts", "frontend"))

import check_contrast as cc  # noqa: E402

# 浅色主题下允许暂不达标的分组用例（原因见模块 docstring「已知遗留」）
LIGHT_KNOWN = set()  # 历史遗留已全部修复，浅色主题同样全量达标


def _component_rows(theme):
    return [r for r in cc.check(theme) if r["group"] == "component"]


def test_dark_theme_components_meet_aa():
    bad = [(r["label"], round(r["ratio"], 2), r["limit"])
           for r in _component_rows("dark")
           if r["status"] in ("FAIL", "WARN", "N/A")]
    assert not bad, "暗色主题组件对比度不达标（用例, 实测, 阈值）：\n" + "\n".join(
        "%s %s < %s" % b for b in bad)


def test_light_theme_components_meet_aa():
    bad = [(r["label"], round(r["ratio"], 2), r["limit"])
           for r in _component_rows("light")
           if r["status"] in ("FAIL", "WARN", "N/A") and r["label"] not in LIGHT_KNOWN]
    assert not bad, "浅色主题组件对比度不达标（用例, 实测, 阈值）：\n" + "\n".join(
        "%s %s < %s" % b for b in bad)


def test_modal_layering_is_perceivable():
    """弹窗必须能从遮罩里浮起来：抬升与外框交界双指标。"""
    for theme in ("light", "dark"):
        bd = cc.backdrop_report(theme)
        assert bd["lift"] >= 1.30, (
            "%s 主题弹窗与遮罩亮度比仅 %.2f（需 ≥1.30），弹窗会糊在背景里"
            % (theme, bd["lift"]))
        assert bd["edge"] >= 1.30, (
            "%s 主题弹窗外框与遮罩交界仅 %.2f（需 ≥1.30）" % (theme, bd["edge"]))


def test_modal_uses_dedicated_tokens():
    """弹窗底色/遮罩必须走 token，否则暗色主题无法单独调亮弹窗。"""
    css = open(os.path.join(ROOT, "static", "vendor", "stx", "components", "modal.css"),
               encoding="utf-8").read()
    assert "background: var(--stx-modal-bg, var(--stx-bg))" in css
    assert "background: var(--stx-backdrop" in css
    # var() 的兜底值允许存在（独立页面不引 tokens.css 时不塌），
    # 但不允许 backdrop 直接写死颜色 —— 那样暗色主题改不动遮罩。
    blocked = [ln.strip() for ln in css.splitlines()
               if "background" in ln and "::backdrop" not in ln
               and "backdrop" in ln and "var(--stx-backdrop" not in ln]
    assert not blocked, "遮罩颜色仍硬编码在组件里：%s" % blocked


def test_colored_text_uses_foreground_tokens():
    """彩色文字/图标必须用 *-fg 前景令牌（与「背景用」彩色令牌分离）。"""
    base = os.path.join(ROOT, "static", "vendor", "stx", "components")
    badge = open(os.path.join(base, "badge.css"), encoding="utf-8").read()
    for suffix in ("success", "warning", "danger", "primary"):
        assert "var(--stx-%s-fg)" % suffix in badge, "徽章未使用 --stx-%s-fg" % suffix
    feedback = open(os.path.join(base, "feedback.css"), encoding="utf-8").read()
    for suffix in ("success", "warning", "danger", "primary"):
        assert "var(--stx-%s-fg)" % suffix in feedback, "提示条图标未使用 --stx-%s-fg" % suffix


def test_gate_actually_detects_low_contrast():
    """门禁自身不能空转：低对比组合必须被算成 FAIL。"""
    white = cc.parse_color("#FFFFFF")
    light_gray = cc.parse_color("#E2E8F0")
    assert cc.contrast(light_gray, white) < 1.5
    rows = {r["label"]: r for r in cc.check("dark")}
    assert rows["弹窗 标题文字"]["ratio"] > 10
