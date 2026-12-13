#!/usr/bin/env python3
"""复选框 / 单选 / 开关：Bootstrap 结构 → stx 结构（**结构级**迁移）。

为什么必须改结构（不是只换类名）：
  Bootstrap 的写法是「容器 div + input + label 三个兄弟节点」，点击文本能勾选
  靠的是 label 的 for 指向 input 的 id。stx 的写法是「一个 label 包住 input + 文本」，
  点击区域天然覆盖整块，也不再依赖 for/id 配对（少一个「id 写错就点不动」的坑）。
  只换类名会得到一个既不是 Bootstrap 也不是 stx 的中间态。

可自动处理的三种形态：
  1. <div class="form-check [inline]"> <input class="form-check-input"> <label class="form-check-label">文本</label> </div>
     → <label class="stx-check [其它修饰类]"> <input …> 文本 </label>
  2. <div class="form-check form-switch"> … </div>
     → <label class="stx-check"> <input class="stx-switch"> 文本 </label>
  3. <label class="form-check-label"> <input class="form-check-input"> 文本 </label>
     → <label class="stx-check"> <input …> 文本 </label>

实现要点（踩过的坑，别改回去）：
  * **不能用「<div …>.*?</div>」整块匹配**：外层普通 div 会先被匹配并消耗到内层的
    `</div>`，导致里面的 form-check 容器永远匹配不到（实测只改到一半、剩下的一半
    被兜底规则改成裸框，页面结构彻底坏掉）。
  * 正确姿势：只匹配 `<div class="…">` 开标签，再从开标签之后**紧邻**解析
    「input + label + </div>」，三者之间只允许空白。不紧邻就是结构不干净 →
    原样跳过并报行号，绝不猜。
  * 裸复选框（表格行选择、筛选栏里没有 label 的 input）统一改 `.stx-checkbox`。

用法：
    python3 scripts/frontend/migrate_stx_check.py --dry-run templates/x.html static/js/x.js
    python3 scripts/frontend/migrate_stx_check.py templates/*.html static/js/*.js
"""
import re
import sys

# 所有 div 开标签（只取属性串，不跨越 `>`）
OPEN_RE = re.compile(r'<div class="([^"]*)">')

# 开标签之后必须紧邻：input + label（可跨行 —— label 文本经常写成
#   多行，甚至内含 <code>/<b>；漏了 re.S 会把这类结构全判成"不干净"而漏迁）
# input 的 class 允许带附加类（如 "form-check-input tbl-pick"），这些附加类要保留
INNER_RE = re.compile(
    r'\s*(?P<input><input\b[^>]*?class="form-check-input(?![-\w])[^"]*"[^>]*?>)'
    r'\s*<label class="form-check-label(?P<lcls>[^"]*)"(?P<lattr>[^>]*)>(?P<body>.*?)</label>',
    re.S)
# label 之后允许跟若干个提示块（.stx-hint / .form-text 等单层 div），它们
# 不能放进 label 里（放进去点击提示文字也会切换勾选），转换后保留在 label 外。
HINT_RE = re.compile(r'(?P<hint>(?:\s*<div\b[^>]*>.*?</div>)*)', re.S)
# 容器里只有 input、没有 label（纯开关，右侧靠 stx-label 说明）：
# 直接把外层 div 去掉，把它的修饰类挪到 input 上。
ONLY_INPUT_RE = re.compile(
    r'\s*(?P<input><input\b[^>]*?class="form-check-input(?![\w-])[^"]*"[^>]*?>)\s*')
CLOSE_RE = re.compile(r'\s*</div>')

# label 本身当容器（<label class="form-check"> input + span.form-check-label </label>；
# 现场还有嵌套 label 的错误写法，这里一并收敛成单层 label.stx-check）
LABEL_BOX_RE = re.compile(
    r'<label class="(?P<lcls>[^"]*\bform-check(?![\w-])[^"]*)">'
    r'(?P<inner>\s*<input\b[^>]*?class="form-check-input(?![\w-])[^"]*"[^>]*?>\s*'
    r'<(?P<tag>span|label) class="form-check-label[^"]*"[^>]*>(?P<body>.*?)</(?P=tag)>\s*)'
    r'</label>', re.S)

# label 已包住 input（只是基类不对）
WRAP_RE = re.compile(
    r'<label class="form-check-label(?P<lcls>[^"]*)"(?P<lattr>[^>]*)>'
    r'(?P<sep>\s*)'
    r'(?P<input><input\b[^>]*?class="form-check-input(?![\w-])[^"]*"[^>]*?>)'
    r'(?P<body>.*?)</label>', re.S)

# 兜底：仍带 form-check-input 的裸 input（表格行选择、动态勾选清单）
BARE_RE = re.compile(r'(<input\b[^>]*?class=")form-check-input(?![\w-])')

DROP_DIV_TOKENS = {"form-check", "form-check-inline", "form-switch"}


def _merge_cls(base, raw):
    toks = []
    for t in (raw or "").split():
        if t not in DROP_DIV_TOKENS and t not in toks:
            toks.append(t)
    return " ".join([base] + toks)


INPUT_CLS_RE = re.compile(r'class="form-check-input(?![\w-])(?P<rest>[^"]*)"')


def _set_input_class(tag, new_class=None):
    """把 form-check-input 换成 stx 类，**保留附加类**（tbl-pick / rec-sel 等，
    JS 靠它们做事件委托；早期只匹配裸 class 会漏掉一半按钮）。"""
    def repl(m):
        toks = []
        if new_class:
            toks.append(new_class)
        for t in (m.group("rest") or "").split():
            if t not in toks and t != "form-check-input":
                toks.append(t)
        return ('class="%s"' % " ".join(toks)) if toks else ""

    out = INPUT_CLS_RE.sub(repl, tag, count=1)
    return re.sub(r'\s+>', '>', out)   # 去掉空 class 留下的多余空格


def _scan_containers(text, stats):
    """扫描 div.form-check 容器，返回 [(start, end, new_text)]。"""
    hits = []
    for m in OPEN_RE.finditer(text):
        toks = m.group(1).split()
        if "form-check" not in toks:
            continue
        inner = INNER_RE.match(text, m.end())
        if not inner:
            # 退化形态：容器里只有一个裸 input（没有 label/文本）
            only = ONLY_INPUT_RE.match(text, m.end())
            only_close = CLOSE_RE.match(text, only.end()) if only else None
            if only and only_close:
                is_switch = "form-switch" in toks
                new_cls = _merge_cls("stx-switch" if is_switch else "stx-checkbox",
                                     m.group(1))
                # 把容器的修饰类（mt-2 等）挪到 input 上，类名顺序：stx-* 在前
                inp = _set_input_class(only.group("input"), new_cls)
                hits.append((m.start(), only_close.end(), inp))
                stats["switch" if is_switch else "bare"] += 1
                continue
            stats["dirty"].append((text[:m.start()].count("\n") + 1,
                                   text[m.start():m.start() + 80].split("\n")[0]))
            continue
        hint = HINT_RE.match(text, inner.end())
        close = CLOSE_RE.match(text, hint.end()) if hint else None
        if not close:
            stats["dirty"].append((text[:m.start()].count("\n") + 1,
                                   text[m.start():m.start() + 80].split("\n")[0]))
            continue
        is_switch = "form-switch" in toks
        new_cls = _merge_cls("stx-check", m.group(1))
        if inner.group("lcls"):
            new_cls = _merge_cls(new_cls, inner.group("lcls"))
        inp = _set_input_class(inner.group("input"), "stx-switch" if is_switch else None)
        # 提示块原样留在 label 外面（点提示文字不该切换勾选）
        new_text = '<label class="%s"%s>%s%s</label>%s' % (
            new_cls, inner.group("lattr"), inp, inner.group("body"),
            hint.group("hint") if hint else "")
        hits.append((m.start(), close.end(), new_text))
        stats["switch" if is_switch else "check"] += 1

    # label.form-check 容器（input + span/label.form-check-label）
    for m in LABEL_BOX_RE.finditer(text):
        toks = m.group("lcls").split()
        is_switch = "form-switch" in toks
        new_cls = _merge_cls("stx-check", m.group("lcls"))
        inp_tag = re.search(r'<input\b[^>]*?>', m.group("inner")).group(0)
        inp = _set_input_class(inp_tag, "stx-switch" if is_switch else None)
        hits.append((m.start(), m.end(),
                     '<label class="%s">%s%s</label>' % (new_cls, inp, m.group("body"))))
        stats["switch" if is_switch else "check"] += 1
    return hits


def transform(text):
    stats = {"switch": 0, "check": 0, "wrap": 0, "bare": 0, "dirty": []}

    # 容器替换：从后往前拼，避免偏移错位
    hits = _scan_containers(text, stats)
    # 必须按位置**降序**统一替换：hits 里混着 div 容器与 label 容器两批，
    # 各自的扫描顺序不同，直接 reversed(hits) 不是降序 → 后一次替换用旧偏移
    # 覆盖前一次结果（实测丢改并破坏结构）。
    for start, end, new_text in sorted(hits, key=lambda h: h[0], reverse=True):
        text = text[:start] + new_text + text[end:]

    def wrap_repl(m):
        stats["wrap"] += 1
        new_cls = _merge_cls("stx-check", m.group("lcls"))
        inp = _set_input_class(m.group("input"))
        return '<label class="%s"%s>%s%s%s</label>' % (
            new_cls, m.group("lattr"), m.group("sep"), inp, m.group("body"))

    text = WRAP_RE.sub(wrap_repl, text)
    text, n = BARE_RE.subn(r'\1stx-checkbox', text)
    stats["bare"] = n
    return text, stats


def main(argv):
    dry = "--dry-run" in argv
    files = [a for a in argv if not a.startswith("--")]
    if not files:
        print("usage: migrate_stx_check.py [--dry-run] <file> [...]")
        return 2

    total = 0
    dirty_all = []
    for path in files:
        # newline="" 读写保留文件原有行尾（模板多为 CRLF，混写会让 diff 灾难化）
        with open(path, encoding="utf-8", newline="") as fh:
            src = fh.read()
        dst, stats = transform(src)
        for line_no, frag in stats["dirty"]:
            dirty_all.append((path, line_no, frag))
        hit = stats["switch"] + stats["check"] + stats["wrap"] + stats["bare"]
        if src == dst:
            continue
        total += hit
        msg = "开关=%d 复选=%d 包裹=%d 裸框=%d" % (
            stats["switch"], stats["check"], stats["wrap"], stats["bare"])
        if dry:
            print("[dry-run] %s  %s" % (path, msg))
        else:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(dst)
            print("[write] %s  %s" % (path, msg))

    if dirty_all:
        print("\n以下容器结构不干净（div.form-check 内不止 input+label），已跳过，请人工处理：")
        for path, line, frag in dirty_all[:40]:
            print("  %s:%s  %s…" % (path, line, frag))
    print("\n合计迁移 %d 处" % total)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
