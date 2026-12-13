#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stx 组件对比度检查（WCAG 2.1 AA）。

用途：改主题令牌（tokens.css / app.css 的 dark 块）或改组件颜色后，量化检查
「文字色 vs 实际背景色」的对比度，避免暗色主题下出现读不清的弹窗/按钮/徽章。

设计要点：
  * 颜色按 var() 链解析：tokens.css 的 --stx-* 全部回落到 app.css 的语义变量，
    所以必须把两套 :root / [data-theme="dark"] 合并后再求值，否则结论是假的。
  * 半透明色（暗色主题的 *-subtle 是 rgba）按 WCAG 规则叠到**父背景**上再算，
    直接拿 rgba 的 RGB 分量算亮度会得出完全错误的结论。
  * 阈值：正文 4.5 / 大字（≥24px，或 ≥18.66px 且 600 字重）3.0 / 图形边界 3.0。
    decor（纯装饰分隔线）不计阈值，只打印数值供参考。
  * 分组：component 组是真缺陷（门禁据此判定）；brand 组留给「涉及全站观感、
    需产品拍板」的项（当前为空，主按钮渐变已调到达标并纳入 component 组）。

用法：
  python3 scripts/frontend/check_contrast.py            # 两套主题全量
  python3 scripts/frontend/check_contrast.py --dark     # 只看暗色
  python3 scripts/frontend/check_contrast.py --strict   # component 组有 FAIL 时退出码 1
"""
import argparse
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STX = os.path.join(ROOT, "static", "vendor", "stx")
APP_CSS = os.path.join(ROOT, "static", "css", "app.css")

VAR_RE = re.compile(r"(--[\w-]+)\s*:\s*([^;{}]+);")
BLOCK_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")

RGB_RE = re.compile(
    r"rgba?\(\s*([\d.]+)\s*[, ]\s*([\d.]+)\s*[, ]\s*([\d.]+)\s*(?:[,/]\s*([\d.%]+)\s*)?\)")
HEX_RE = re.compile(r"#([0-9a-fA-F]{3,8})\b")


# --------------------------------------------------------------------------- 颜色
class Color(object):
    __slots__ = ("r", "g", "b", "a")

    def __init__(self, r, g, b, a=1.0):
        self.r, self.g, self.b, self.a = r, g, b, a

    def over(self, base):
        """把自身（可半透明）叠到不透明 base 上。"""
        if self.a >= 1.0:
            return Color(self.r, self.g, self.b, 1.0)
        a = self.a
        return Color(self.r * a + base.r * (1 - a),
                     self.g * a + base.g * (1 - a),
                     self.b * a + base.b * (1 - a), 1.0)

    def hex(self):
        return "#%02X%02X%02X" % (round(self.r), round(self.g), round(self.b))


def _channel_to_linear(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def luminance(c):
    return (0.2126 * _channel_to_linear(c.r) +
            0.7152 * _channel_to_linear(c.g) +
            0.0722 * _channel_to_linear(c.b))


def contrast(fg, bg):
    l1, l2 = luminance(fg), luminance(bg)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def parse_color(text):
    """解析 CSS 颜色字面量；不支持的颜色返回 None。"""
    if not text:
        return None
    t = text.strip()
    m = HEX_RE.fullmatch(t)
    if m:
        h = m.group(1)
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) == 6:
            return Color(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        if len(h) == 8:
            return Color(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16),
                         int(h[6:8], 16) / 255.0)
        return None
    m = RGB_RE.fullmatch(t)
    if m:
        a = 1.0
        if m.group(4):
            raw = m.group(4)
            a = float(raw[:-1]) / 100.0 if raw.endswith("%") else float(raw)
        return Color(float(m.group(1)), float(m.group(2)), float(m.group(3)), a)
    if t == "transparent":
        return Color(0, 0, 0, 0.0)
    return None


# --------------------------------------------------------------------------- 变量
def load_vars(*paths):
    """返回 {选择器类别: {变量: 原值}}；类别为 light / dark。"""
    out = {"light": {}, "dark": {}}
    for path in paths:
        if not os.path.exists(path):
            continue
        css = open(path, encoding="utf-8", errors="ignore").read()
        # 先剥注释：块头注释会被 BLOCK_RE 当成选择器前缀，导致 :root 块被整体漏掉
        css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        for m in BLOCK_RE.finditer(css):
            sel = m.group(1).strip()
            body = m.group(2)
            if "dark" in sel:
                bucket = out["dark"]
            elif sel.startswith(":root") or sel == "html":
                bucket = out["light"]
            else:
                continue
            for vm in VAR_RE.finditer(body):
                bucket.setdefault(vm.group(1), vm.group(2).strip())
    return out


def stx_css_files():
    files = []
    for sub in ("core", "components"):
        d = os.path.join(STX, sub)
        if os.path.isdir(d):
            for name in sorted(os.listdir(d)):
                if name.endswith(".css"):
                    files.append(os.path.join(d, name))
    return files


class Resolver(object):
    def __init__(self, theme):
        merged = {}
        v = load_vars(APP_CSS)
        merged.update(v["light"])
        if theme == "dark":
            merged.update(v["dark"])
        stx = load_vars(*stx_css_files())
        merged.update(stx["light"])
        if theme == "dark":
            merged.update(stx["dark"])
        self.vars = merged

    def value(self, name, depth=0):
        if depth > 12 or name not in self.vars:
            return None
        raw = self.vars[name].strip()
        m = re.fullmatch(r"var\(\s*(--[\w-]+)\s*(?:,\s*(.+))?\)", raw, re.S)
        if m:
            got = self.value(m.group(1), depth + 1)
            if got is not None:
                return got
            fallback = m.group(2)
            return fallback.strip() if fallback else None
        return raw

    def color(self, name, depth=0):
        val = self.value(name, depth)
        if val is None:
            return None
        c = parse_color(val)
        if c is not None:
            return c
        # color-mix(in srgb, A X%, transparent) 等：取 A 的色值近似
        mm = re.search(r"color-mix\([^,]+,\s*(--[\w-]+|#[0-9a-fA-F]{3,8}|rgba?\([^)]*\))", val)
        if mm:
            inner = mm.group(1)
            return self.color(inner, depth + 1) if inner.startswith("--") else parse_color(inner)
        return None


# --------------------------------------------------------------------------- 用例
# (说明, 前景变量, 背景变量, 类型, 分组)
# 类型: text(4.5) / large(3.0) / ui(3.0) / decor(仅参考)
# 分组: component(真缺陷) / brand(品牌观感，待拍板)
CASES = [
    # ---- 弹窗（暗色重点是「弹窗底」与「遮罩」的分层，见 backdrop_report） ----
    ("弹窗 标题文字", "--stx-fg", "--stx-modal-bg", "text", "component"),
    ("弹窗 标题图标", "--stx-primary-fg", "--stx-modal-bg", "large", "component"),
    ("弹窗 正文文字", "--stx-fg-muted", "--stx-modal-bg", "text", "component"),
    ("弹窗 副标题/说明", "--stx-fg-muted", "--stx-modal-bg", "text", "component"),
    ("弹窗 关闭按钮", "--stx-fg-muted", "--stx-modal-bg", "ui", "component"),
    ("弹窗 关闭按钮 hover", "--stx-fg", "--stx-bg-subtle", "ui", "component"),
    ("弹窗 底栏文字", "--stx-fg-muted", "--stx-bg-subtle", "text", "component"),
    ("弹窗 底栏描边按钮", "--stx-fg", "--stx-bg-subtle", "text", "component"),
    ("弹窗 分隔线（装饰）", "--stx-border", "--stx-modal-bg", "decor", "component"),
    # ---- 按钮 ----
    ("描边按钮 文字", "--stx-primary-fg", "--stx-bg", "text", "component"),
    ("次级按钮 文字", "--stx-primary-fg", "--stx-primary-subtle", "text", "component"),
    ("主按钮 文字/渐变起点", "--stx-primary-contrast", "--stx-primary-grad-from", "text", "component"),
    ("主按钮 文字/渐变终点", "--stx-primary-contrast", "--stx-primary-grad-to", "text", "component"),
    ("主按钮 hover 文字", "--stx-primary-contrast", "--stx-primary-grad-from-hover", "text", "component"),
    # ---- 表单 ----
    ("输入框 文字", "--stx-fg", "--stx-bg", "text", "component"),
    ("输入框 占位符", "--stx-fg-subtle", "--stx-bg", "text", "component"),
    ("输入框 边框", "--stx-control-border", "--stx-bg", "ui", "component"),
    # ---- 反馈 ----
    ("提示条 成功 文字", "--stx-fg-muted", "--stx-success-subtle", "text", "component"),
    ("提示条 警告 文字", "--stx-fg-muted", "--stx-warning-subtle", "text", "component"),
    ("提示条 危险 文字", "--stx-fg-muted", "--stx-danger-subtle", "text", "component"),
    ("提示条 成功 图标", "--stx-success-fg", "--stx-success-subtle", "large", "component"),
    ("提示条 警告 图标", "--stx-warning-fg", "--stx-warning-subtle", "large", "component"),
    ("提示条 危险 图标", "--stx-danger-fg", "--stx-danger-subtle", "large", "component"),
    # ---- 徽章 ----
    ("徽章 主色", "--stx-primary-fg", "--stx-primary-subtle", "text", "component"),
    ("徽章 成功", "--stx-success-fg", "--stx-success-subtle", "text", "component"),
    ("徽章 警告", "--stx-warning-fg", "--stx-warning-subtle", "text", "component"),
    ("徽章 危险", "--stx-danger-fg", "--stx-danger-subtle", "text", "component"),
    ("徽章 中性", "--stx-fg-muted", "--stx-bg-subtle", "text", "component"),
    # ---- 表格 ----
    ("表格 表头文字", "--stx-fg-muted", "--stx-bg-subtle", "text", "component"),
    ("表格 单元格文字", "--stx-fg", "--stx-bg", "text", "component"),
    ("表格 弱化行文字", "--stx-fg-subtle", "--stx-bg-subtle", "text", "component"),
]

THRESHOLD = {"text": 4.5, "large": 3.0, "ui": 3.0, "decor": 0.0}


def check(theme):
    r = Resolver(theme)
    page = r.color("--stx-bg-subtle") or Color(255, 255, 255)
    rows = []
    for label, fg_name, bg_name, kind, group in CASES:
        fg = r.color(fg_name)
        bg = r.color(bg_name)
        if fg is None or bg is None:
            rows.append(dict(label=label, fg=fg_name, bg=bg_name, ratio=None,
                             limit=THRESHOLD[kind], kind=kind, group=group, status="N/A"))
            continue
        bg_eff = bg.over(page) if bg.a < 1 else bg
        fg_eff = fg.over(bg_eff)
        ratio = contrast(fg_eff, bg_eff)
        limit = THRESHOLD[kind]
        if kind == "decor":
            status = "REF"
        elif ratio >= limit:
            status = "PASS"
        elif ratio >= limit * 0.9:
            status = "WARN"
        else:
            status = "FAIL"
        rows.append(dict(label=label, fg=fg_name, bg=bg_name, ratio=ratio, limit=limit,
                         kind=kind, group=group, status=status,
                         fg_hex=fg_eff.hex(), bg_hex=bg_eff.hex()))
    return rows


def backdrop_report(theme):
    """弹窗与背景的分层可感知度。

    暗色主题的固有问题：页面底色本身极暗（#0b1220），遮罩再怎么压黑，
    「弹窗 vs 遮罩」的亮度比也上不去 —— 所以判断弹窗是否清晰，必须看三项：
      1) 遮罩相对页面的压暗程度（浅色主题 ≥1.15 才有「背景被压下去」的观感；
         暗色主题页面已近黑，此项只能到 ~1.06，属物理极限）
      2) 弹窗相对遮罩的抬升（≥1.30 才不糊在背景里）—— 两套主题都必须达标
      3) 弹窗外框与遮罩的交界（≥1.30 才看得出弹窗边界）
    """
    r = Resolver(theme)
    page = r.color("--stx-bg-subtle") or Color(11, 18, 32)
    modal = r.color("--stx-modal-bg") or r.color("--stx-bg") or page
    border = r.color("--stx-border-strong") or Color(203, 213, 225)
    raw = r.value("--stx-backdrop") or "rgb(15 23 42 / .48)"
    backdrop = parse_color(raw) or Color(15, 23, 42, 0.48)
    masked = backdrop.over(page)
    return dict(page=page, modal=modal, masked=masked, border=border,
                sep=contrast(masked, page), lift=contrast(modal, masked),
                edge=contrast(border, masked), raw=raw)


def _print_rows(rows, title):
    print("\n-- %s" % title)
    print("%-22s %-30s %8s %6s  %s" % ("用例", "前景 / 背景", "比值", "阈值", "结论"))
    print("-" * 96)
    fails = 0
    for row in rows:
        if row["ratio"] is None:
            print("%-22s %-30s %8s %6.1f  %s" % (
                row["label"], "%s / %s" % (row["fg"].replace("--stx-", ""),
                                           row["bg"].replace("--stx-", "")),
                "-", row["limit"], row["status"]))
            continue
        if row["status"] == "FAIL":
            fails += 1
        print("%-22s %-30s %8.2f %6.1f  %-4s  %s on %s" % (
            row["label"], "%s / %s" % (row["fg"].replace("--stx-", ""),
                                       row["bg"].replace("--stx-", "")),
            row["ratio"], row["limit"], row["status"], row["fg_hex"], row["bg_hex"]))
    return fails


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dark", action="store_true", help="只检查暗色主题")
    ap.add_argument("--strict", action="store_true", help="component 组存在 FAIL 时退出码 1")
    args = ap.parse_args()

    themes = ["dark"] if args.dark else ["light", "dark"]
    total_fail = 0
    for theme in themes:
        print("\n=== %s ===" % ("浅色 (light)" if theme == "light" else "暗色 (dark)"))
        rows = check(theme)
        comp = [r for r in rows if r["group"] == "component"]
        brand = [r for r in rows if r["group"] == "brand"]
        total_fail += _print_rows(comp, "组件（门禁判定）")
        if brand:
            _print_rows(brand, "品牌（需产品拍板，不计入失败）")
        bd = backdrop_report(theme)
        print("-" * 96)
        print("分层可感知：遮罩压暗 %.2f（浅色≥1.15 / 暗色物理极限~1.06）| "
              "弹窗抬升 %.2f（≥1.30）| 外框交界 %.2f（≥1.30）"
              % (bd["sep"], bd["lift"], bd["edge"]))
        print("  %s → 遮罩 %s → 弹窗 %s（外框 %s，遮罩值 %s）"
              % (bd["page"].hex(), bd["masked"].hex(), bd["modal"].hex(),
                 bd["border"].hex(), bd["raw"]))

    print("\ncomponent 组合计 FAIL：%d" % total_fail)
    if args.strict and total_fail:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
