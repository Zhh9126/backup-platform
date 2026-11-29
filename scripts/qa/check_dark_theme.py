#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""深色主题静态巡检：找出「写死浅色背景」的样式规则。

背景（2026-11-28）：切深色后仪表盘/若干页面残留白块。本机是 CentOS 7
（glibc 2.17），新版 Chromium 跑不起来，无法做真实渲染比对，因此用静态
规则扫描代替：凡是 `background(-color)?: <近白字面量>` 且不在深色覆盖块里，
就视为潜在白块（浅色下正常、深色下漏白）。

用法：
    python scripts/qa/check_dark_theme.py            # 打印清单，有问题返回 1
    python scripts/qa/check_dark_theme.py --json     # 机器可读

判定口径：
- 只扫 `templates/*.html` 的 <style> 块与 `static/css/*.css`；
- 忽略 `--xxx: #fff` 这类**变量定义**（令牌本身允许浅色，深色块会覆盖）；
- 忽略 `!important` 之外的 fallback 写法？不做特判，统一报告，人工判断。

修复口径（写进文档，避免又写死）：
- 背景用 `var(--card-bg)` / `var(--page-bg)` / `var(--input-bg)`；
- 文字用 `var(--text-primary|--text-secondary|--text-muted)`；
- 边框用 `var(--border-base|--border-strong)`；
- 语义色用 `var(--success-light|--warning-light|--error-light)`。
"""
import argparse
import glob
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NEAR_WHITE = (
    "#fff", "#ffffff", "#f8fafc", "#f9fafb", "#fafafa", "#f1f5f9",
    "#f5f8fa", "#f7f9fb", "#eef2f7", "#eef2ff", "#f0f4f7", "#f3f4f6",
    "#f6f8fa", "#fcfcfc", "#fdfdfd", "#ffffff",
)
_BG_RE = re.compile(
    r"background(?:-color)?\s*:\s*([^;}]*)", re.IGNORECASE)
_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}", re.S)
_STYLE_RE = re.compile(r"<style[^>]*>(.*?)</style>", re.S | re.I)


def _hits_in_css(css: str, src: str) -> list:
    out = []
    for m in _RULE_RE.finditer(css):
        sel = " ".join(m.group(1).split())[:120]
        body = m.group(2)
        for bg in _BG_RE.finditer(body):
            val = (bg.group(1) or "").strip().lower()
            # 变量定义（--x: #fff）不在此列：上面正则匹配的是 background 声明
            for token in str(val).split():
                if token.startswith("var("):
                    continue
                if token.strip() in NEAR_WHITE:
                    out.append({"file": src, "selector": sel,
                                "decl": "background: %s" % val[:60]})
                    break
    return out


# 白名单：这些写死值有明确理由（防白闪的首帧内联样式，紧跟深色覆盖规则；
# 且此段必须在 CSS 变量就绪之前生效，所以不能改成 var()）。
ALLOW = (
    ("templates/base.html", "html"),          # 首帧底色，深色在下一行覆盖
    ("templates/base.html", ".sidebar"),      # 侧栏防闪，深色在下一行覆盖
)


def _allowed(file, selector) -> bool:
    for f, sel in ALLOW:
        if file.endswith(f) and selector.strip() == sel:
            return True
    return False


def scan() -> list:
    hits = []
    for path in sorted(glob.glob(os.path.join(ROOT, "templates", "*.html"))):
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except OSError:
            continue
        for m in _STYLE_RE.finditer(text):
            hits.extend(_hits_in_css(m.group(1),
                                    "templates/%s" % os.path.basename(path)))
    for path in sorted(glob.glob(os.path.join(ROOT, "static", "css", "*.css"))):
        name = os.path.basename(path)
        if name.endswith(".min.css"):      # 第三方（Bootstrap）不扫
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                css = f.read()
        except OSError:
            continue
        hits.extend(_hits_in_css(css, "static/css/%s" % name))
    return [h for h in hits if not _allowed(h["file"], h["selector"])]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    hits = scan()
    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=2))
        return 0 if not hits else 1
    if not hits:
        print("OK 未发现写死浅色背景的样式规则")
        return 0
    print("发现 %d 处写死浅色背景（深色主题下会残留白块）：" % len(hits))
    for h in hits[:80]:
        print("  %-34s %-60s %s" % (h["file"], h["selector"], h["decl"]))
    if len(hits) > 80:
        print("  ...（共 %d 处）" % len(hits))
    return 1


if __name__ == "__main__":
    sys.exit(main())
