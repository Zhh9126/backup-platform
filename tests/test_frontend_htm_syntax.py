# -*- coding: utf-8 -*-
"""前端 htm 模板语法门禁（Preact 页面）。

背景（2026-11-27 用户实测）：数据对比报告弹窗点「明细」报
``Failed to execute 'setAttribute' on 'Element': '/export?format=xlsx}'
is not a valid attribute name``。

根因：htm 只认 ``attr=${expr}``（或带引号的属性值），写成 ``attr={expr}``
时 htm 不会求值——浏览器里会把表达式剩余部分（``/export?format=xlsx}``）
当成**属性名**交给 setAttribute，直接抛异常，整个弹窗渲染中断。

这类错误 node --check 抓不到（语法本身合法），只在浏览器渲染时炸，
所以固化成本门禁：任何使用 ``html``` 的文件里出现 ``attr={...}`` 即失败。
"""
import glob
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(ROOT, "static", "js")

# 属性名={ （前面不是 $、不是标识符字符）
RE_HTM_ATTR_BRACE = re.compile(r"(?<![\$\w-])([A-Za-z][\w-]*)=\{")
# 引号内插值的合法写法：attr=${...} / attr="${...}" / attr='${...}'
RE_HTM_ATTR_OK = re.compile(r"(?<![\$\w-])([A-Za-z][\w-]*)=\$\{")


def _htm_files():
    out = []
    for p in sorted(glob.glob(os.path.join(JS_DIR, "*.js"))):
        name = os.path.basename(p)
        if name.endswith(".min.js") or name.startswith("bootstrap"):
            continue
        with open(p, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if "html`" in text:
            out.append((p, text))
    return out


def test_htm_attr_interpolation_uses_dollar_brace():
    offenders = []
    for path, text in _htm_files():
        for i, line in enumerate(text.splitlines(), 1):
            if "//" in line:
                line = line.split("//", 1)[0]
            for m in RE_HTM_ATTR_BRACE.finditer(line):
                offenders.append("%s:%d  %s={...}  →  %s" % (
                    os.path.relpath(path, ROOT), i, m.group(1), line.strip()[:120]))
    assert not offenders, (
        "htm 模板里属性插值必须写 `attr=${expr}`（写成 `attr={expr}` 会让浏览器把"
        "表达式剩余部分当属性名，setAttribute 直接抛错、弹窗渲染中断）：\n"
        + "\n".join(offenders))


def test_htm_files_found():
    """确认扫描器本身有效（本仓至少有一个 Preact/htm 页面）。"""
    assert _htm_files(), "未找到使用 html` 的前端文件，扫描器可能已失效"


def test_known_preact_page_has_correct_export_links():
    """数据对比报告弹窗的导出链接：回归本次用户报错点。"""
    path = os.path.join(JS_DIR, "data_compare_preact.js")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    assert "/export?format=xlsx" in text and "/export?format=csv" in text
    # 必须是 href=${...} 形式，不能是 href={...}
    assert re.search(r"href=\$\{[^}]*\/export\?format=xlsx", text), \
        "导出 Excel 链接必须用 href=${...} 插值"
    assert re.search(r"href=\$\{[^}]*\/export\?format=csv", text), \
        "导出 CSV 链接必须用 href=${...} 插值"
