# -*- coding: utf-8 -*-
"""模板完整性门禁（2026-11-28）。

事故背景：一次「批量把写死的颜色换成主题变量」的脚本写错了——
它只把正则匹配到的 `<style>…</style>` 段写回文件，**把匹配之外的全部内容
（`{% extends %}`、正文、`{% endblock %}`）丢掉了**。结果 `dashboard.html`
只剩 237 行纯样式，首页返回 7KB 空壳、浏览器白屏。

这类破坏很隐蔽（Python 不报错、页面 200），所以加门禁：
1. 走布局的模板必须有 `{% extends %}` + `{% block %}` + `{% endblock %}`；
2. 关键页面必须含有其特征元素（防止「只剩样式」这类空心化）；
3. 不允许出现未渲染的 Jinja 残留（`{{` / `{%` 以外的异常形态）。
"""
import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TPL = os.path.join(_ROOT, "templates")

# 独立整页（不走 base.html 布局）：自带 <html>
_STANDALONE = {"login.html"}
# 片段/短模板：只 include 到别处
_FRAGMENTS = {"remote_pull.html", "test_records.html"}


def _read(name: str) -> str:
    with open(os.path.join(_TPL, name), encoding="utf-8") as f:
        return f.read()


def test_layout_templates_have_extends_and_block():
    bad = []
    for name in sorted(os.listdir(_TPL)):
        if not name.endswith(".html"):
            continue
        if name in _STANDALONE or name in _FRAGMENTS or name == "base.html":
            continue
        src = _read(name)
        if "{% extends" not in src:
            continue            # 片段，跳过
        if "{% block" not in src or "{% endblock" not in src:
            bad.append(name)
    assert not bad, "以下模板缺少 {% block %}/{% endblock %}（疑似被脚本裁断）: %s" % bad


def test_dashboard_is_not_hollow():
    """dashboard.html 被裁断过一次：只剩 <style>，首页白屏。

    必须同时具备：布局继承 + 正文 block + 仪表盘特征容器。
    """
    src = _read("dashboard.html")
    assert "{% extends \"base.html\" %}" in src
    assert "{% block content %}" in src and "{% endblock %}" in src
    # 特征元素（首页靠这些 id 挂数据）
    for anchor in ("storageSafetyBanner", "st_db_tasks", "st_size"):
        assert anchor in src, "仪表盘缺少特征容器: %s" % anchor
    # 正文长度下限：只剩样式时约 7KB，正常 20KB+
    assert len(src) > 15000, "dashboard.html 疑似被裁断（仅 %d 字节）" % len(src)
    # 不能只有 style：正文里必须出现 HTML 标签（div/table/section 等）
    body = re.sub(r"<style.*?</style>", "", src, flags=re.S)
    assert re.search(r"<(div|table|section|header|main)\b", body, re.I), \
        "dashboard.html 正文为空（只剩样式块）"


def test_key_pages_have_content():
    """关键页面都必须有实质正文（不止 style）。"""
    expect = {
        "records.html": "backup", "tasks.html": "task",
        "restore.html": "rc-workspace", "protection.html": "policy",
        "settings.html": "card", "volume_cdp.html": "vcdp",
        "migration.html": "migration", "ransomware.html": "rw",
    }
    for name, anchor in expect.items():
        if not os.path.exists(os.path.join(_TPL, name)):
            continue
        src = _read(name)
        assert len(src) > 500, "%s 内容过短（%d 字节）" % (name, len(src))
        assert anchor.lower() in src.lower(), "%s 缺少特征元素 %s" % (name, anchor)


def test_no_broken_jinja_leftover():
    """模板里不该出现被颜色替换误伤的 Jinja（如 var(--…} 混在 {{ }} 里）。"""
    bad = []
    for name in sorted(os.listdir(_TPL)):
        if not name.endswith(".html"):
            continue
        src = _read(name)
        for m in re.finditer(r"\{\{(.{0,80}?)\}\}", src, re.S):
            inner = m.group(1)
            if "var(--" in inner:
                bad.append((name, inner.strip()[:60]))
    assert not bad, "Jinja 表达式里混入了 CSS 变量（疑似替换误伤）: %s" % bad
