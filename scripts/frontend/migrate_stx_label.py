#!/usr/bin/env python3
"""把表单标签/提示文案类迁移为 stx：`.form-label → .stx-label`、`.form-text → .stx-hint`。

前置（已在本仓库完成，勿跳过）：
  1. `static/vendor/stx/components/form.css` 的 `.stx-label` / `.stx-hint` 基线
     已对齐 app.css 的 `.form-label` / Bootstrap `.form-text`
     （14px / 500 字重 / 次级灰 / 4px 间距），因此替换**零视觉变化**；
  2. `app.css` 里 `.task-page`、`.task-modal-full`、`.content-inner` 下的
     `.form-label`/`.form-text` 局部覆盖已加 `.stx-label`/`.stx-hint` 别名。

注意：
  * 只按**完整 token** 匹配，避免误伤自定义类 `form-text-hint`（app.css 自有）；
  * 不改结构、id、for、onclick。

用法：
    python3 scripts/frontend/migrate_stx_label.py --dry-run templates/x.html
    python3 scripts/frontend/migrate_stx_label.py templates/*.html static/js/*.js
"""
import re
import sys

# 完整 token 边界：前后不能是单词字符或连字符（保护 form-text-hint / form-label-xxx）
LABEL = re.compile(r'(?<![\w-])form-label(?![\w-])')
TEXT = re.compile(r'(?<![\w-])form-text(?![\w-])')
CLASS_ATTR = re.compile(r'class="([^"]*)"')
# JS 动态设置：el.className = "form-text text-danger" / setAttribute('class', '...')
CLASSNAME = re.compile(r'(\.className\s*=\s*["\'])([^"\']*)(["\'])')
CLASS_ATTR_JS = re.compile(r'(setAttribute\(\s*["\']class["\']\s*,\s*["\'])([^"\']*)(["\']\s*\))')


def map_class(raw):
    if "\n" in raw or "\r" in raw:
        return raw
    out = LABEL.sub("stx-label", raw)
    out = TEXT.sub("stx-hint", out)
    return out


def transform(text):
    text = CLASS_ATTR.sub(lambda m: 'class="%s"' % map_class(m.group(1)), text)
    text = CLASSNAME.sub(lambda m: m.group(1) + map_class(m.group(2)) + m.group(3), text)
    text = CLASS_ATTR_JS.sub(lambda m: m.group(1) + map_class(m.group(2)) + m.group(3), text)
    return text


def main(argv):
    dry = "--dry-run" in argv
    files = [a for a in argv if not a.startswith("--")]
    if not files:
        print("usage: migrate_stx_label.py [--dry-run] <file> [...]")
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
                if a != b and shown < 4:
                    print("  - %s\n  + %s" % (a.strip()[:140], b.strip()[:140]))
                    shown += 1
        else:
            open(path, "w", encoding="utf-8").write(dst)
            print("[write] %s 改动 %d 行" % (path, changed))
    print("\n合计 %d 行" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
