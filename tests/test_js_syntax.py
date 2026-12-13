# -*- coding: utf-8 -*-
"""前端 JS 语法门禁（2026-12-04 事故复盘）。

事故：给 i18n.js 追加词条时，某条 key 里带了**真实换行**（未转义 \\n），
导致整个 i18n.js 语法错误 → window.I18N / window.T 都没生成 →
全站所有 T() 调用报「window.T is not a function / T is not defined」，
文件备份等页面列表直接空白。此前的 i18n 覆盖测试只解析文本、不校验语法，
所以没能拦住。

本文件补两道闸：
1. `node --check` 全量校验 static/js/*.js（无 node 时 skip，不误报失败）；
2. i18n.js 静态规则：不允许「以引号开头但整行没有闭合引号」的跨行字符串键。
"""
import glob
import io
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_DIR = os.path.join(ROOT, "static", "js")


def _node_bin():
    p = shutil.which("node")
    if p:
        return p
    for cand in glob.glob("/root/.codebuddy-server-cn/bin/stable-*/node"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _js_files():
    return sorted(glob.glob(os.path.join(JS_DIR, "*.js")))


def test_js_files_exist():
    assert _js_files(), "static/js 下没有找到任何 js 文件"


def test_all_js_pass_node_check():
    node = _node_bin()
    if not node:
        pytest.skip("环境无 node，跳过 JS 语法校验")
    bad = []
    for path in _js_files():
        r = subprocess.run([node, "--check", path], capture_output=True, text=True)
        if r.returncode != 0:
            bad.append((os.path.basename(path), (r.stderr or r.stdout)[:400]))
    assert not bad, "JS 语法错误（会导致整站脚本失效）：\n" + "\n".join(
        "%s:\n%s" % (n, msg) for n, msg in bad)


def test_i18n_has_no_multiline_string_key():
    """i18n 词典里不允许出现跨行字符串（未转义的换行会让整个文件报废）。"""
    path = os.path.join(JS_DIR, "i18n.js")
    src = io.open(path, encoding="utf-8").read()
    bad = []
    for no, line in enumerate(src.splitlines(), 1):
        s = line.strip()
        if not s.startswith('"'):
            continue
        # 合法形态：`"key": "value",` / `"key":` / 纯注释等；非法：引号未闭合
        # 去掉转义引号 \" 再数，避免把合法的 " 误判成未闭合
        if s.replace('\\"', "").count('"') % 2 == 1:
            bad.append("%d: %s" % (no, s[:90]))
    assert not bad, ("i18n.js 存在未闭合/跨行的字符串（会破坏整个 JS 文件）：\n"
                     + "\n".join(bad[:10]))


def test_i18n_exports_T_and_I18N():
    src = io.open(os.path.join(JS_DIR, "i18n.js"), encoding="utf-8").read()
    assert "window.T = function" in src, "i18n.js 未导出 window.T（全站 T() 会报错）"
    assert "window.I18N = (function" in src, "i18n.js 未导出 window.I18N"
    # 定义必须在文件末尾之前（不能被 return 提前截断）
    assert src.index("window.T = function") > src.index("window.I18N = (function")
