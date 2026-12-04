#!/usr/bin/env python3
"""把徽章上的 Bootstrap 配色类统一为 stx 语义变体（只改颜色，不动 base 类与结构）。

为什么必须做：
  * Bootstrap 的 `.text-dark` 是固定近黑色，`app.css` 的深色主题没有兜底，
    暗色下「透明底徽章 + text-dark」= 黑字深底，不可读；
  * 现网同一枚徽章存在两套写法（`bg-success` 与 `stx-badge--success`），
    视觉不统一，违反 Fronted_rule §4.1「颜色只来自 token」。

映射规则（只作用于 class 串里含 badge 的元素）：
    bg-success / bg-success-subtle + text-success   → stx-badge--success
    bg-danger  / bg-danger-subtle  + text-danger    → stx-badge--danger
    bg-warning / bg-warning-subtle                  → stx-badge--warning
    bg-info    / bg-info-subtle                     → stx-badge--info
    bg-primary / bg-primary-subtle                  → stx-badge--primary
    bg-secondary / bg-purple 等非语义色              → stx-badge--neutral
    bg-light / text-bg-light                        → stx-badge--outline
    text-bg-<semantic>                              → stx-badge--<semantic>
    其余 text-dark / text-muted / bg-opacity-* / border-* 伴生类         → 删除

同时处理 JS 里「纯配色字符串」（如 "bg-warning text-dark"）：
  只替换含 text-dark 的组合，因为进度条等场景也用单令牌 "bg-success"，
  盲替换会破坏它们。

用法：
    python3 scripts/frontend/migrate_stx_badge.py --dry-run templates/x.html
    python3 scripts/frontend/migrate_stx_badge.py templates/*.html static/js/*.js
"""
import re
import sys

SEM = ("success", "danger", "warning", "info", "primary")
SUBTLE_RE = re.compile(r"^bg-(%s)-subtle$" % "|".join(SEM))

CLASS_ATTR = re.compile(r'class="([^"]*)"')
# 引号内的纯配色串（必须含 text-dark，避免误伤进度条的单令牌 "bg-success"）。
# 模板内联脚本同样适用（alias 表 / className 赋值）。
COLOR_STR = re.compile(r'(["\'])([^"\'\n]*?text-dark[^"\'\n]*?)\1')
# 允许出现在配色串里的 token（用于判定"这串只是类名拼接，不是文案"）
TOKEN_OK = re.compile(
    r'^(badge|stx-badge|stx-badge--[a-z-]+|bg-[a-z0-9-]+|text-[a-z-]+|border|border-[a-z-]+'
    r'|m[bset]?-\d+|p[bset]?-\d+|align-middle|fw-bold|small)$')

PAIR_MAP = {
    "bg-success": "stx-badge--success",
    "bg-danger": "stx-badge--danger",
    "bg-warning": "stx-badge--warning",
    "bg-info": "stx-badge--info",
    "bg-primary": "stx-badge--primary",
    "bg-secondary": "stx-badge--neutral",
    "bg-light": "stx-badge--outline",
    "bg-dark": "stx-badge--neutral",
}

# 与徽章无关、但经常一起出现的装饰类（stx 变体自带底色与描边）
DROP_TOKENS = {"text-dark", "text-muted", "bg-opacity-75", "bg-opacity-50",
               "align-middle", "border"}
DROP_PREFIX = ("border-",)


def _is_badge(toks):
    return any(t == "badge" or t == "stx-badge" or t.startswith("stx-badge--") for t in toks)


def map_class(raw, force=False):
    # 跨行属性（class="..." 内含换行）不做处理：split() 重建会把换行压成空格，
    # 导致整文件行错位（历史踩坑：dry-run 全文件「改动」的假象即此）。
    if "\n" in raw or "\r" in raw:
        return raw
    toks = raw.split()
    if not force and not _is_badge(toks):
        return raw

    variant = None
    drop = set()
    for t in toks:
        if t.startswith("stx-badge--"):
            # 已显式指定变体（--outline/--success…）时以它为准
            base = t[len("stx-badge--"):].split("-")[0]
            if base in SEM or base in ("outline", "neutral"):
                variant = variant or t
        elif t in PAIR_MAP:
            variant = variant or PAIR_MAP[t]
            drop.add(t)
        else:
            m = SUBTLE_RE.match(t)
            if m and variant is None:
                variant = "stx-badge--" + m.group(1)
            if m:
                drop.add(t)
        if t.startswith("text-bg-"):
            name = t[len("text-bg-"):]
            if name in SEM:
                variant = variant or "stx-badge--" + name
            elif name in ("light", "white"):
                variant = variant or "stx-badge--outline"
            else:
                variant = variant or "stx-badge--neutral"
            drop.add(t)
        if t == "text-dark" or t in DROP_TOKENS or t.startswith(DROP_PREFIX):
            drop.add(t)

    # 若原串含 bg-light（无 text-dark），也归到描边变体
    if variant is None and "bg-light" in toks:
        variant = "stx-badge--outline"
        drop.add("bg-light")

    out = [t for t in toks if t not in drop]
    if variant and variant not in out:
        # 变体紧跟基础类（badge / stx-badge），保持类名可读性
        idx = next((i for i, t in enumerate(out) if t in ("badge", "stx-badge")), -1)
        out.insert(idx + 1 if idx >= 0 else 0, variant)
    return " ".join(out)


def transform(text, js_mode=False):
    def cls_repl(m):
        return 'class="%s"' % map_class(m.group(1))

    text = CLASS_ATTR.sub(cls_repl, text)

    def str_repl(m):
        body = m.group(2)
        toks = body.split()
        if not toks or not all(TOKEN_OK.match(t) for t in toks):
            return m.group(0)          # 含文案/非类名 token —— 不动
        return m.group(1) + map_class(body, force=True) + m.group(1)

    return COLOR_STR.sub(str_repl, text)


def main(argv):
    dry = "--dry-run" in argv
    files = [a for a in argv if not a.startswith("--")]
    if not files:
        print("usage: migrate_stx_badge.py [--dry-run] <file> [...]")
        return 2

    total = 0
    for path in files:
        src = open(path, encoding="utf-8").read()
        dst = transform(src, js_mode=path.endswith(".js"))
        if src == dst:
            continue
        changed = sum(1 for a, b in zip(src.splitlines(), dst.splitlines()) if a != b)
        total += changed
        if dry:
            print("[dry-run] %s 命中 %d 行" % (path, changed))
            shown = 0
            for a, b in zip(src.splitlines(), dst.splitlines()):
                if a != b and shown < 6:
                    print("  - %s\n  + %s" % (a.strip()[:150], b.strip()[:150]))
                    shown += 1
        else:
            open(path, "w", encoding="utf-8").write(dst)
            print("[write] %s 改动 %d 行" % (path, changed))
    print("\n合计改动 %d 行" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
