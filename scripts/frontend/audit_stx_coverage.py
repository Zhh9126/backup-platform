#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全站 stx 设计体系迁移完成度体检（token 级，已排除 stx-* / 项目自有类 / 无 stx 等价的组件）。

用法：
    python3 scripts/frontend/audit_stx_coverage.py            # 全部
    python3 scripts/frontend/audit_stx_coverage.py templates  # 只看模板
    python3 scripts/frontend/audit_stx_coverage.py js         # 只看 JS

分类口径（每类都有确定的 stx 等价物，才算“可迁移残留”）：
    btn      .btn/.btn-*          → .stx-btn / --outline / --sm / --danger …
    form     form-control/select  → .stx-input / .stx-select / .stx-label / .stx-hint / .stx-check / .stx-switch
    badge    .badge               → .stx-badge--*
    alert    .alert(.alert-*)     → .stx-alert(.stx-alert--*)
    card     .card(.card-body…)   → .stx-card(.stx-card-head/body/foot)
    table    .table(.table-*)     → .stx-table(--compact/--striped/--sticky)
    modal    .modal/.fade/btn-close → <dialog class="stx-modal"> + .stx-modal-x
白名单（无 stx 等价物，保留 Bootstrap）：nav-tabs/nav-link/nav-item（tab 无 stx 版）、
progress/progress-bar、table-responsive、btn-check、collapse/dropdown/accordion（JS 行为）。

另一类白名单是**项目自有类/hook 类**被旧规则误伤（Bootstrap 里并不存在这些类名）：
    form-text-hint、btn-row-primary/danger、btn-xs、alert-link、btn-stop/start/evt/del、
    btn-login-submit …（均在 app.css 或组件 css 中定义，或纯 JS 选择器钩子）
input-group 一族是 stx 有意共用的 Bootstrap 布局原语（圆角合并由 Bootstrap 提供，
stx-input 在组内的弹性/圆角由 components/form.css 末尾「Bootstrap input-group 共存」段桥接），
故不计入可迁移残留。
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

KEEP = {"nav-tabs", "nav-link", "nav-item", "nav-pills", "progress", "progress-bar",
        "table-responsive", "btn-check", "btn-row", "btn-group-toggle", "collapse",
        "collapsing", "collapsed", "dropdown-toggle", "dropdown-menu", "dropdown-item",
        "modal-open", "modal-backdrop", "fade", "show", "active", "disabled",
        "table-dash", "card-stat", "stat-num", "stat-label", "stat-icon", "stat-sub",
        # stx 有意共存的 Bootstrap 布局原语（见 components/form.css 末尾桥接段）
        "input-group", "input-group-sm", "input-group-lg", "input-group-text",
        # 项目自有类 / JS 选择器钩子（Bootstrap 中不存在同名类）
        "form-text-hint", "btn-row-primary", "btn-row-danger", "btn-xs",
        "alert-link", "btn-stop", "btn-start", "btn-evt", "btn-del",
        "btn-login-submit", "modal-warn-icon"}

RULES = [
    ("modal", re.compile(r"^modal$|^modal-|^btn-close$")),
    # 只认 Bootstrap 真实存在的 btn 语义类，避免把 btn-xxx 形式的自有 hook 类误判
    ("btn", re.compile(r"^btn$|^btn-(primary|secondary|success|danger|warning|info|light|"
                       r"dark|link|sm|lg|block|outline-[a-z]+)$")),
    ("form", re.compile(r"^form-(control|select|label|check|switch)(-|$)|^form-text$")),
    ("badge", re.compile(r"^badge$")),
    ("alert", re.compile(r"^alert$|^alert-")),
    ("card", re.compile(r"^card$|^card-(body|header|footer|title|text|img)$")),
    ("table", re.compile(r"^table$|^table-(?!responsive)")),
]
CLASS_ATTR = re.compile(r'class\s*=\s*"([^"]*)"|class\s*=\s*\'([^\']*)\'')


def tokens(text):
    out = []
    for m in CLASS_ATTR.finditer(text):
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        if "${" in raw:
            continue          # JS 模板串里的动态类名，静态判定不可靠
        out.extend(t for t in raw.split() if t)
    return out


def classify(text):
    stats = {}
    for t in tokens(text):
        if t in KEEP or t.startswith("stx-"):
            continue
        for name, rx in RULES:
            if rx.match(t):
                slot = stats.setdefault(name, {})
                slot[t] = slot.get(t, 0) + 1
                break
    return stats


def fmt(stats, limit=3):
    parts = []
    for name in ("modal", "btn", "form", "badge", "alert", "card", "table"):
        slot = stats.get(name)
        if not slot:
            continue
        total = sum(slot.values())
        top = sorted(slot.items(), key=lambda kv: -kv[1])[:limit]
        parts.append("%s×%d(%s)" % (name, total, ",".join("%s:%d" % kv for kv in top)))
    return "; ".join(parts)


def main():
    scope = sys.argv[1] if len(sys.argv) > 1 else "all"
    files = []
    if scope in ("all", "templates"):
        files += sorted(glob.glob(os.path.join(ROOT, "templates/*.html")))
        files += sorted(glob.glob(os.path.join(ROOT, "templates/partials/*.html")))
    if scope in ("all", "js"):
        files += sorted(f for f in glob.glob(os.path.join(ROOT, "static/js/*.js"))
                        if not f.endswith(".min.js"))
    rows, agg = [], {}
    for f in files:
        rel = os.path.relpath(f, ROOT)
        st = classify(open(f, encoding="utf-8", errors="ignore").read())
        total = sum(sum(v.values()) for v in st.values())
        for name, slot in st.items():
            agg[name] = agg.get(name, 0) + sum(slot.values())
        rows.append((total, rel, st))
    rows.sort(key=lambda r: -r[0])
    clean = [r for r in rows if r[0] == 0]
    print("扫描 %d 个文件 | 无残留 %d | 有残留 %d\n" % (len(rows), len(clean), len(rows) - len(clean)))
    for total, rel, st in rows:
        if total:
            print("%-42s %5d  %s" % (rel, total, fmt(st)[:150]))
    print("\n=== 分类汇总（可迁移残留） ===")
    for name in ("modal", "btn", "form", "badge", "alert", "card", "table"):
        print("  %-6s %d" % (name, agg.get(name, 0)))
    if len(clean) > 40:
        print("\n[已完全迁移] %d 个文件" % len(clean))
    else:
        print("\n[已完全迁移] " + ", ".join(os.path.basename(r[1]) for r in clean))
    return 0


if __name__ == "__main__":
    sys.exit(main())
