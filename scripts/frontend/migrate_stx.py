#!/usr/bin/env python3
"""把模板里 Bootstrap 的按钮/提示条类名迁移为 stx 组件类名（受控替换）。

只做「类名等价替换」，不动结构、id、onclick、data-* —— 因此不会改变页面行为。
用法：
    python3 scripts/frontend/migrate_stx.py --dry-run templates/records.html
    python3 scripts/frontend/migrate_stx.py templates/records.html

设计要点（避免踩坑）：
  * 跳过 btn-row / btn-close / btn-check / btn-group-toggle 等「不是普通按钮」的类；
  * 未识别的 btn-* 类保留原样并输出警告，绝不猜测；
  * 输出逐行 diff，便于人工核对后再提交。
"""
import re
import sys

# 单个 token 的映射（None 表示删除该 token）
TOKEN_MAP = {
    "btn": "stx-btn",
    "btn-sm": "stx-btn--sm",
    "btn-lg": "stx-btn--lg",
    "btn-primary": None,                      # 默认变体即 primary
    "btn-outline-secondary": "stx-btn--outline",
    "btn-outline-primary": "stx-btn--outline",  # 次要操作统一次级描边（规范：唯一 primary）
    "btn-outline-success": "stx-btn--outline",
    "btn-outline-dark": "stx-btn--outline",
    "btn-outline-info": "stx-btn--outline",
    "btn-outline-warning": "stx-btn--outline",
    "btn-outline-light": "stx-btn--outline",
    "btn-light": "stx-btn--secondary",
    "btn-dark": "stx-btn--outline",
    "btn-secondary": "stx-btn--outline",
    "btn-success": None,
    "btn-danger": "stx-btn--danger-outline",    # 危险操作默认描边，悬停才显红
    "btn-outline-danger": "stx-btn--danger-outline",
    "btn-warning": "stx-btn--outline",
    "btn-link": "stx-btn--link",
    "btn-block": "stx-btn--block",
    "w-100": "stx-btn--block",
    "btn-group": "stx-btn-group",
    "btn-group-sm": None,
}

# 出现这些 token 时整段跳过（不是普通按钮）
SKIP_TOKENS = {"btn-row", "btn-close", "btn-check", "btn-group-toggle", "btn-toolbar"}

# 提示条映射
ALERT_RE = re.compile(r"\balert alert-(info|warning|danger|success|light|secondary)\b")
ALERT_MAP = {
    "info": "stx-alert stx-alert--info",
    "warning": "stx-alert stx-alert--warning",
    "danger": "stx-alert stx-alert--danger",
    "success": "stx-alert stx-alert--success",
    "light": "stx-alert",
    "secondary": "stx-alert",
}

CLASS_ATTR = re.compile(r'class="([^"]*)"')
UNKNOWN = []


def _transform_btn_class(raw):
    toks = raw.split()
    # 纯容器：btn-group / btn-group-sm -> stx-btn-group（没有 btn token 也要处理）
    if "btn" not in toks:
        if "btn-group" in toks:
            return " ".join(["stx-btn-group"] + [t for t in toks if t not in ("btn-group", "btn-group-sm")])
        return raw
    if SKIP_TOKENS & set(toks):
        return raw

    out = []
    for t in toks:
        if t in TOKEN_MAP:
            mapped = TOKEN_MAP[t]
            if mapped and mapped not in out:
                out.append(mapped)
        elif t.startswith("btn-"):
            UNKNOWN.append(t)
            out.append(t)
        else:
            if t not in out:
                out.append(t)
    # --block 与固定 padding 的尺寸类同用时，--block 放最后更直观
    return " ".join(out)


def transform(text, with_alert=True):
    def repl(m):
        raw = m.group(1)
        return 'class="%s"' % _transform_btn_class(raw)

    text = CLASS_ATTR.sub(repl, text)
    if not with_alert:
        return text

    def alert_repl(m):
        return ALERT_MAP[m.group(1)]

    return ALERT_RE.sub(alert_repl, text)


def main(argv):
    dry = "--dry-run" in argv
    files = [a for a in argv if not a.startswith("--")]
    if not files:
        print("usage: migrate_stx.py [--dry-run] <template> [...]")
        return 2

    for path in files:
        src = open(path, encoding="utf-8").read()
        # JS 里动态生成的 alert 也可以迁移了：.stx-alert 已由 flex 改回 block 布局
        # （flex 会把「裸文本 + <b>」拆成多个 flex item 挤成一坨，见 feedback.css 注释），
        # 与 Bootstrap .alert 的块级语义一致，替换不再改变布局。
        dst = transform(src, with_alert=True)
        if src == dst:
            print("[skip] %s 无需改动" % path)
            continue
        changed = sum(1 for a, b in zip(src.splitlines(), dst.splitlines()) if a != b)
        if dry:
            print("[dry-run] %s 命中 %d 行" % (path, changed))
            for a, b in zip(src.splitlines(), dst.splitlines()):
                if a != b:
                    print("  - %s\n  + %s" % (a.strip()[:150], b.strip()[:150]))
        else:
            open(path, "w", encoding="utf-8").write(dst)
            print("[write] %s 改动 %d 行" % (path, changed))

    if UNKNOWN:
        print("未识别的 btn-* 类（已保留原样，请人工确认）：%s" % sorted(set(UNKNOWN)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
