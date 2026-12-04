#!/usr/bin/env python3
"""把 Bootstrap 表单控件类名迁移为 stx 组件类名（按标签名区分组件）。

与 migrate_stx.py（按钮版）的关键差别：表单控件必须在**标签级**判断，
因为 <textarea class="form-control"> 必须换成 .stx-textarea，
否则会被 .stx-input 的固定 36px 高度锁死（多行输入框塌成一行）。
同理 <select multiple> 需要 .stx-select--multi（不套固定高度）。

用法：
    python3 scripts/frontend/migrate_stx_form.py --dry-run templates/xxx.html
    python3 scripts/frontend/migrate_stx_form.py templates/xxx.html
    python3 scripts/frontend/migrate_stx_form.py static/js/app.js

覆盖形式：
  1) <input|select|textarea ... class="...">        —— 按标签映射（含属性里的 multiple）
  2) el.className = "form-control form-control-sm"  —— 按文本控件映射（stx-input）

不改：form-check / form-check-input / form-check-label（Bootstrap 结构与自绘外观，
      替换需改 DOM 结构，属独立批次）。
"""
import re
import sys

MAIN = {
    "input": ("stx-input", "stx-input"),
    "select": ("stx-select", "stx-select"),
    "textarea": ("stx-textarea", "stx-input"),  # textarea 无尺寸变体，退回 input 尺寸类名
}

TAG_OPEN = re.compile(r'<(input|select|textarea)\b([^>]*)>', re.I)
CLASS_IN_TAG = re.compile(r'class="([^"]*)"')
CLASSNAME = re.compile(r'className\s*=\s*"([^"]*)"')

CONTROL_TOKENS = {"form-control", "form-select", "form-control-sm", "form-select-sm",
                  "form-control-lg", "form-select-lg"}


def _map_tokens(raw, tag=None, multi=False):
    toks = raw.split()
    if not (CONTROL_TOKENS & set(toks)):
        return raw

    if tag:
        main, size_prefix = MAIN[tag]
    else:
        main, size_prefix = ("stx-input", "stx-input")

    out = []
    for t in toks:
        if t in ("form-control", "form-select"):
            if main not in out:
                out.append(main)
        elif t in ("form-control-sm", "form-select-sm"):
            sm = size_prefix + "--sm"
            if sm not in out:
                out.append(sm)
        elif t in ("form-control-lg", "form-select-lg"):
            lg = size_prefix + "--lg"
            if lg not in out:
                out.append(lg)
        else:
            if t not in out:
                out.append(t)

    if main in out:
        out.remove(main)
        out.insert(0, main)

    if tag == "select" and multi and "stx-select--multi" not in out:
        out.append("stx-select--multi")

    return " ".join(out)


def transform(text):
    def tag_repl(m):
        tag = m.group(1).lower()
        attrs = m.group(2)
        if not CLASS_IN_TAG.search(attrs):
            return m.group(0)
        multi = bool(re.search(r'\bmultiple\b', attrs, re.I))

        def cls_repl(m2):
            return 'class="%s"' % _map_tokens(m2.group(1), tag, multi)

        return '<%s%s>' % (tag, CLASS_IN_TAG.sub(cls_repl, attrs))

    text = TAG_OPEN.sub(tag_repl, text)

    def cn_repl(m):
        return 'className = "%s"' % _map_tokens(m.group(1), None)

    return CLASSNAME.sub(cn_repl, text)


def main(argv):
    dry = "--dry-run" in argv
    files = [a for a in argv if not a.startswith("--")]
    if not files:
        print("usage: migrate_stx_form.py [--dry-run] <file> [...]")
        return 2

    for path in files:
        src = open(path, encoding="utf-8").read()
        dst = transform(src)
        if src == dst:
            print("[skip] %s" % path)
            continue
        changed = sum(1 for a, b in zip(src.splitlines(), dst.splitlines()) if a != b)
        if dry:
            print("[dry-run] %s 命中 %d 行" % (path, changed))
            shown = 0
            for a, b in zip(src.splitlines(), dst.splitlines()):
                if a != b and shown < 12:
                    print("  - %s\n  + %s" % (a.strip()[:150], b.strip()[:150]))
                    shown += 1
        else:
            open(path, "w", encoding="utf-8").write(dst)
            print("[write] %s 改动 %d 行" % (path, changed))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
