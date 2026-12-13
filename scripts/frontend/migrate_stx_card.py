#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bootstrap `.card` 容器 → stx `.stx-card`（token 级替换，不动结构与 id）。

映射：
    card        → stx-card
    card-body   → stx-card-body
    card-header → stx-card-head
    card-footer → stx-card-foot
    card-title  → stx-card-title
其余 card-*（card-img / card-text / card-group）无 stx 等价物，保留。

安全边界：
  * 只处理 class 属性里「完整 token」，card-body 不会被误当成 card；
  * class 值里含 ${…} 的（JS 模板串动态类名）整条跳过；
  * 跳过 *.min.js 与 vendor/。

用法：python3 scripts/frontend/migrate_stx_card.py [--dry-run] <file> [...]
"""
import os
import re
import sys

MAP = {
    "card": "stx-card",
    "card-body": "stx-card-body",
    "card-header": "stx-card-head",
    "card-footer": "stx-card-foot",
    "card-title": "stx-card-title",
}
CLASS_ATTR = re.compile(r'class\s*=\s*"([^"]*)"|class\s*=\s*\'([^\']*)\'')


def convert(text):
    hits = [0]

    def repl(m):
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        if "${" in raw:
            return m.group(0)
        toks = raw.split()
        out = []
        for t in toks:
            if t in MAP:
                hits[0] += 1
                out.append(MAP[t])
            else:
                out.append(t)
        if "".join(toks) == "".join(out) and len(toks) == len(out):
            return m.group(0)
        quote = '"' if m.group(1) is not None else "'"
        return "class=%s%s%s" % (quote, " ".join(out), quote)

    return CLASS_ATTR.sub(repl, text), hits[0]


def main(argv):
    dry = "--dry-run" in argv
    files = [a for a in argv if not a.startswith("--")]
    total = 0
    for path in files:
        if path.endswith(".min.js") or os.sep + "vendor" + os.sep in os.path.abspath(path):
            print("[skip] %s 压缩或第三方文件不迁移" % path)
            continue
        src = open(path, encoding="utf-8").read()
        dst, n = convert(src)
        total += n
        if n and not dry:
            open(path, "w", encoding="utf-8").write(dst)
        print("[%s] %s 替换 %d 个 token" % ("dry-run" if dry else "write", path, n))
    print("\n合计 %d 个 card token" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
