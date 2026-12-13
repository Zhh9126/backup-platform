#!/usr/bin/env python3
"""在 app.css 里为 `.stx-table` 生成与既有 `.table` 等价的样式桥接（幂等）。

背景：
  现网表格视觉全部由 app.css 的 `.table` 规则提供（表头吸顶、hover 左缘强调、
  深色主题表头、单元格 padding、字号…共 27 条选择器）。直接把模板里的
  `class="table"` 换成 `stx-table` 会丢掉这些定制，造成全站表格视觉回归。

做法：
  把每条形如 `X .table Y { ... }` 的规则复制一份 `X .stx-table Y { ... }`，
  追加到 app.css 末尾的标记块内（重复执行只更新该块，不重复追加）。
  CSS 顺序上桥接块在末尾 → 优先级与 `.table` 完全一致，替换类名后视觉不变。

用法：
    python3 scripts/frontend/bridge_stx_table.py --dry-run
    python3 scripts/frontend/bridge_stx_table.py
"""
import os
import re
import sys

APP_CSS = "static/css/app.css"
BEGIN = "/* ===== stx-table 视觉桥接（由 scripts/frontend/bridge_stx_table.py 生成，勿手改） ===== */"
END = "/* ===== stx-table 视觉桥接 结束 ===== */"

# 最内层规则块：选择器 { 声明 }
RULE = re.compile(r"([^{}@;]+)\{([^{}]*)\}")
# .table 作为独立类名 token（不匹配 .table-responsive / .table-sm 等）
TABLE_TOKEN = re.compile(r"\.table(?![\w-])")


def build_bridge(css):
    seen = set()
    out = []
    for m in RULE.finditer(css):
        selector, body = m.group(1).strip(), m.group(2)
        if not TABLE_TOKEN.search(selector):
            continue
        # 只复制".table 本身"相关的语义：含 .table-hover/.table-sm 等修饰类的规则不复制
        # （迁移时这些类会被删除，stx-table 自带 hover；compact 由 --compact 承接）
        if re.search(r"\.table-(?!hover\b)", selector):
            continue
        if ".table-hover" in selector:
            continue
        new_sel = TABLE_TOKEN.sub(".stx-table", selector)
        key = (new_sel, body.strip())
        if key in seen:
            continue
        seen.add(key)
        out.append("%s {%s}" % (new_sel, body))
    return out


def main(argv):
    dry = "--dry-run" in argv
    css = open(APP_CSS, encoding="utf-8").read()

    # 幂等：先剥掉旧块
    if BEGIN in css:
        css = re.sub(re.escape(BEGIN) + r".*?" + re.escape(END), "", css, flags=re.S).rstrip() + "\n"

    rules = build_bridge(css)
    block = [BEGIN, "\n"] + [r + "\n" for r in rules]
    block.append(
        "/* 单元格 padding 与 .table 完全对齐（stx 组件默认 10px 13px，现网为 10px 12px） */\n"
        ".stx-table { font-size: var(--font-size-sm); color: var(--text-primary); }\n"
        ".stx-table thead th { padding: var(--bs-table-cell-padding-y, 10px) var(--bs-table-cell-padding-x, 12px); }\n"
        ".stx-table tbody td { padding: var(--bs-table-cell-padding-y, 10px) var(--bs-table-cell-padding-x, 12px);\n"
        "  border-bottom: 1px solid var(--border-base); }\n"
    )
    block.append(END + "\n")
    new_css = css.rstrip() + "\n\n" + "".join(block)

    print("桥接规则 %d 条" % len(rules))
    if dry:
        for r in rules[:12]:
            print("  + " + r[:120])
        return 0
    open(APP_CSS, "w", encoding="utf-8").write(new_css)
    print("已写入 %s（%d 字节）" % (APP_CSS, len(new_css)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
