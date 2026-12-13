#!/usr/bin/env python3
"""把 <table> 上的 Bootstrap 表格类迁移为 stx-table（前置：先跑 bridge_stx_table.py）。

映射：
    table            → stx-table            （基础样式，app.css 已做视觉等价桥接）
    table-sm         → stx-table--compact
    table-striped    → stx-table--striped
    table-hover      → 删除（stx-table 默认行悬停）
    table-light/dark → 删除（主题由 token 决定）
    table-bordered   → 保留（Bootstrap 独立类，不依赖 .table）
    其余（align-middle / mb-0 / small / 业务自定义 hv-table…）原样保留

只改 <table ...> 标签内部的 class 属性，因此不会误伤
`.table-responsive` 容器、`<td class="table-cell">` 等其它位置。

用法：
    python3 scripts/frontend/migrate_stx_table.py --dry-run templates/tasks.html
    python3 scripts/frontend/migrate_stx_table.py templates/*.html static/js/*.js
"""
import re
import sys

TABLE_TAG = re.compile(r"<table\b([^>]*)>", re.I)
CLASS_ATTR = re.compile(r'class="([^"]*)"')

DROP = {"table-hover", "table-light", "table-dark"}
MAP = {"table": "stx-table", "table-sm": "stx-table--compact",
       "table-striped": "stx-table--striped"}


def map_class(raw):
    if "\n" in raw or "\r" in raw:
        return raw
    toks = raw.split()
    out = []
    for t in toks:
        if t in DROP:
            continue
        out.append(MAP.get(t, t))
    if "stx-table" not in out and any(t.startswith("stx-table") for t in out) is False:
        out.insert(0, "stx-table")
    return " ".join(out)


def transform(text):
    def tag_repl(m):
        attrs = m.group(1)
        if CLASS_ATTR.search(attrs):
            attrs = CLASS_ATTR.sub(lambda mm: 'class="%s"' % map_class(mm.group(1)), attrs, count=1)
        else:
            attrs = ' class="stx-table"' + attrs
        return "<table%s>" % attrs

    return TABLE_TAG.sub(tag_repl, text)


def main(argv):
    dry = "--dry-run" in argv
    files = [a for a in argv if not a.startswith("--")]
    if not files:
        print("usage: migrate_stx_table.py [--dry-run] <file> [...]")
        return 2
    total = 0
    for path in files:
        src = open(path, encoding="utf-8").read()
        dst = transform(src)
        if src == dst:
            continue
        changed = sum(1 for a, b in zip(src.splitlines(), dst.splitlines()) if a != b)
        total += changed
        if dry:
            print("[dry-run] %s 命中 %d 行" % (path, changed))
            shown = 0
            for a, b in zip(src.splitlines(), dst.splitlines()):
                if a != b and shown < 5:
                    print("  - %s\n  + %s" % (a.strip()[:150], b.strip()[:150]))
                    shown += 1
        else:
            open(path, "w", encoding="utf-8").write(dst)
            print("[write] %s 改动 %d 行" % (path, changed))
    print("\n合计 %d 行" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
