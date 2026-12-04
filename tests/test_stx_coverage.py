# -*- coding: utf-8 -*-
"""stx 设计体系覆盖率门禁。

背景：全站 UI 从 Bootstrap 组件类迁移到 static/vendor/stx（自有设计体系）。
审计脚本 scripts/frontend/audit_stx_coverage.py 定义了「可迁移残留」的口径，
迁移完成后必须保持为 0，否则新写的代码会把 Bootstrap 组件类又带回来
（视觉两套体系并存、主题色与暗色模式不一致）。

本门禁校验三件事：
1) 98 个模板/JS 文件的可迁移残留为 0（口径见审计脚本 docstring）；
2) stx 组件 CSS 全部在 base.html 中按序引用且带缓存戳；
3) 弹窗不再回退到 Bootstrap 结构（.modal-content 等宿主标记）。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts", "frontend"))

import audit_stx_coverage as audit  # noqa: E402

BASE = os.path.join(ROOT, "templates", "base.html")

COMPONENTS = ("tokens.css", "base.css", "button.css", "form.css",
              "card.css", "badge.css", "table.css", "modal.css", "feedback.css")


def _audit_rows():
    import glob
    files = sorted(glob.glob(os.path.join(ROOT, "templates/*.html")))
    files += sorted(glob.glob(os.path.join(ROOT, "templates/partials/*.html")))
    files += sorted(f for f in glob.glob(os.path.join(ROOT, "static/js/*.js"))
                    if not f.endswith(".min.js"))
    rows = []
    for f in files:
        rel = os.path.relpath(f, ROOT)
        st = audit.classify(open(f, encoding="utf-8", errors="ignore").read())
        total = sum(sum(v.values()) for v in st.values())
        rows.append((total, rel, audit.fmt(st)))
    return rows


def test_no_migratable_bootstrap_residue():
    """任何文件残留 Bootstrap 组件类即失败，并列出可定位的明细。"""
    bad = [(rel, total, detail) for total, rel, detail in _audit_rows() if total]
    detail = "\n".join("%-40s %3d  %s" % (rel, total, d) for rel, total, d in bad[:20])
    assert not bad, (
        "以下文件仍残留可迁移的 Bootstrap 类（应改用 static/vendor/stx 组件类）：\n" + detail
    )


def test_audit_actually_detects_legacy_classes():
    """门禁自身不能空转：旧类名必须能被判为残留。"""
    assert audit.classify('<div class="modal-content">').get("modal")
    assert audit.classify('<span class="badge bg-success">').get("badge")
    assert audit.classify('<table class="table table-bordered">').get("table")
    assert audit.classify('<div class="alert alert-warning">').get("alert")
    assert audit.classify('<button class="btn btn-sm btn-primary">').get("btn")
    assert audit.classify('<input class="form-control">').get("form")
    # 白名单项不能被误判：stx 有意共存的 input-group、项目自有 hook 类
    assert not audit.classify('<div class="input-group input-group-sm">')
    assert not audit.classify('<button class="stx-btn btn-row-primary">')
    assert not audit.classify('<div class="stx-alert stx-alert--info">')


def test_stx_components_linked_with_cache_buster():
    base = open(BASE, encoding="utf-8").read()
    for css in COMPONENTS:
        pat = r"/static/vendor/stx/(?:core|components)/%s\?v=(\d+)" % re.escape(css)
        m = re.search(pat, base)
        assert m, "base.html 未引用 stx 组件样式：%s" % css
        assert int(m.group(1)) >= 2026120400, "%s 缓存戳异常：%s" % (css, m.group(1))
    assert re.search(r"/static/vendor/stx/stx\.js\?v=\d+", base), "base.html 未引用 stx.js"


def test_modal_shell_does_not_fall_back_to_bootstrap():
    """弹窗必须由 <dialog class="stx-modal"> 承载，不能再出现旧的宿主结构。

    只查 class 属性内的类名（注释里出现 .modal-content 属正常说明）。
    """
    legacy = re.compile(
        r'class\s*=\s*["\'][^"\']*(?<![\w-])modal-(?:content|dialog|header|footer|title|body)\b')
    offenders = []
    for name in sorted(os.listdir(os.path.join(ROOT, "static", "js"))):
        if not name.endswith(".js") or name.endswith(".min.js"):
            continue
        path = os.path.join(ROOT, "static", "js", name)
        for no, line in enumerate(open(path, encoding="utf-8", errors="ignore"), 1):
            if legacy.search(line):
                offenders.append("static/js/%s:%d %s" % (name, no, line.strip()[:80]))
    assert not offenders, "弹窗结构仍在用 Bootstrap 类：\n" + "\n".join(offenders[:10])
