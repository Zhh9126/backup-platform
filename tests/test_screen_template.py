# -*- coding: utf-8 -*-
"""大屏模板结构门禁（/screen 是独立单文件，最容易被脚本拼接改坏）。

2026-11-28 真机事故：新增的渲染函数被插到了 <style> 里（锚点注释在 CSS 中
先出现），浏览器执行 load() 时 `drawRings is not defined`，整屏 8 个面板全部
「加载中…」——但 node --check 与 CSS 花括号平衡都发现不了。这里把三条硬约束
固化：渲染函数必须真的在 <script> 内、CSS 内不得残留 JS、JS 引用的 id 必须存在。
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCREEN = os.path.join(ROOT, "templates", "screen.html")

RENDER_FUNCS = ("drawRings", "drawHero", "drawMetrics", "drawFailBars",
                "drawFailTable", "drawAlerts", "drawBoard", "drawTrend",
                "drawDonut", "drawTicker", "fmtInt", "tweenNum")


def _read():
    with open(SCREEN, encoding="utf-8") as f:
        return f.read()


def _split(html):
    css = re.search(r"<style>(.*?)</style>", html, re.S).group(1)
    script = html[html.index("<script>"):]
    return css, script


def test_render_functions_live_inside_script_not_style():
    css, script = _split(_read())
    for fn in RENDER_FUNCS:
        assert ("function " + fn) in script, f"{fn} 不在 <script> 内（大屏会整屏无数据）"
        assert ("function " + fn) not in css, f"{fn} 被误插进了 <style>（CSS 花括号可能仍平衡）"


def test_style_block_has_no_js_residue():
    css, _ = _split(_read())
    assert "function " not in css, "CSS 内出现 JS 代码，说明拼接锚点串区了"
    assert css.count("{") == css.count("}"), "CSS 花括号不平衡"


def test_js_referenced_ids_exist_in_markup():
    html = _read()
    markup = html[:html.index("<script>")]
    script = html[html.index("<script>"):]
    ids_html = set(re.findall(r'id="([^"]+)"', markup))
    ids_js = set(re.findall(r'\$\("([^"]+)"\)', script))
    missing = sorted(ids_js - ids_html)
    assert not missing, f"JS 引用了不存在的元素 id（运行时 null 崩溃）：{missing}"


def test_load_pipeline_calls_all_panels():
    """load() 必须把每个面板的渲染函数都调起来，漏一个就是一片空白。"""
    html = _read()
    script = html[html.index("<script>"):]
    start = script.index("async function load()")
    end = script.index("window.addEventListener", start) if "window.addEventListener" in script[start:] else len(script)
    body = script[start:end]
    for fn in ("drawRings", "drawHero", "drawMetrics", "drawBoard", "drawTrend",
               "drawDonut", "drawFailBars", "drawFailTable", "drawAlerts",
               "drawTicker"):
        assert fn + "(" in body, f"load() 没有调用 {fn}"


def test_div_tags_balanced_in_markup():
    html = _read()
    markup = html[html.index("</style>"):html.index("<script>")]
    assert markup.count("<div") == markup.count("</div>")
    assert markup.count("<table") == markup.count("</table>")
