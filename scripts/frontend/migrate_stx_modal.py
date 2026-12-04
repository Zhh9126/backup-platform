#!/usr/bin/env python3
"""把 Bootstrap 弹窗迁移为原生 <dialog class="stx-modal">（STX.modal）。

结构映射：
    <div class="modal fade" id="x">           →  <dialog class="stx-modal" id="x">
      <div class="modal-dialog ...">          →  （该层整体删除）
        <div class="modal-content">           →  （该层整体删除）
          <div class="modal-header">          →  <div class="stx-modal-head">
          <h5 class="modal-title">            →  <h5 class="stx-modal-title">
          <button class="btn-close">          →  <button class="stx-modal-x" data-close>
          <div class="modal-body">            →  <div class="stx-modal-body">
          <div class="modal-footer">          →  <footer class="stx-modal-foot">
        </div></div>
    </div>                                    →  </dialog>

尺寸：modal-lg/xl/sm/fullscreen → stx-modal--lg/xl/sm/full；
      modal-dialog-centered / modal-dialog-scrollable 无需类（dialog 原生居中，
      .stx-modal-body 已 overflow-y:auto）。

JS 映射（同脚本）：
    new bootstrap.Modal(X) / Modal.getInstance(X) / getOrCreateInstance(X) → STX.modal(X)
    .hide() → .close()
    'hidden.bs.modal' / 'hide.bs.modal' → 'stx:closed'
    data-bs-dismiss="modal" → data-close
    data-bs-toggle="modal" data-bs-target="#x" → onclick="STX.modal('#x').show()"

边界（踩过的坑，改动前必读）：
  * 跳过 *.min.js 与 vendor/：压缩库里 .hide()/data-bs-dismiss 是库自身实现，改写会毁库；
  * 含 ${…} 的块（Preact/htm JSX、JS 模板串）默认不改，留给 STX.modal 运行时升级
    （stx.js 的 upgradeLegacy 把 div.modal.fade 就地升级成「宿主 div > dialog」，
     宿主保留 id 与原 querySelector 路径）；确认 node --check 通过可用 --allow-interpolation 强制静态转换；
  * 尺寸类在 .modal-dialog 上（不在根 div），必须先取再删该层；
  * 关闭按钮只改类名 + data-close，保留 onClick / ref / id（Preact 页在用）。

用法：
    python3 scripts/frontend/migrate_stx_modal.py --dry-run templates/x.html
    python3 scripts/frontend/migrate_stx_modal.py templates/x.html static/js/x.js
    python3 scripts/frontend/migrate_stx_modal.py --allow-interpolation static/js/x_preact.js
"""
import re
import sys

# 关键：`modal` 必须是独立 token（`\bmodal\b` 会误匹配 modal-dialog / modal-content，
# 因为 `-` 属于词边界；曾导致把内层结构当成弹窗根节点转换）。
OPEN_MODAL = re.compile(r'<div\b[^>]*class="[^"]*(?<![\w-])modal(?![\w-])[^"]*"[^>]*>', re.I)
ID_ATTR = re.compile(r'\bid="([^"]+)"')
CLASS_ATTR = re.compile(r'\bclass="([^"]*)"')
TAG = re.compile(r'<(/?)(div|footer)\b([^>]*)>', re.I)

SIZE = (("modal-fullscreen", "stx-modal--full"), ("modal-xl", "stx-modal--xl"),
        ("modal-lg", "stx-modal--lg"), ("modal-sm", "stx-modal--sm"))

# 会覆盖 stx 组件内边距的工具类
TRIM = {"py-1", "py-2", "py-3", "px-2", "px-3", "pt-0", "pb-0", "mb-0", "mb-2"}


def _find_block_end(text, start):
    depth = 0
    for m in TAG.finditer(text, start):
        if m.group(2).lower() != "div":
            continue
        depth += -1 if m.group(1) else 1
        if depth == 0:
            return m.end()
    return -1


def _cls_set(attrs, new_cls):
    if CLASS_ATTR.search(attrs):
        return CLASS_ATTR.sub('class="%s"' % new_cls, attrs, count=1)
    return attrs + ' class="%s"' % new_cls


def _strip(toks, *drop):
    return [t for t in toks if t not in TRIM and t not in drop]


def _button_spans(text):
    """产出 <button …> 的 (start, end)。JSX 里 ${() => x} 含 '>'，不能按正则收尾。"""
    i = 0
    while True:
        s = text.find("<button", i)
        if s < 0:
            return
        j, depth = s + 7, 0
        while j < len(text):
            ch = text[j]
            if ch == "{" and text[j - 1] == "$":
                depth += 1
            elif ch == "}" and depth:
                depth -= 1
            elif ch == ">" and not depth:
                break
            j += 1
        yield s, j + 1
        i = j + 1


def _rewrite_close_buttons(text):
    """btn-close → stx-modal-x + data-close，保留其它属性（id / onClick / ref 等）。"""
    out, pos = [], 0
    for s, e in _button_spans(text):
        tag = text[s:e]
        if "btn-close" not in tag:
            continue

        def _cls(mm):
            toks = ["stx-modal-x" if t == "btn-close" else t for t in mm.group(1).split()]
            return 'class="%s"' % " ".join(dict.fromkeys(toks))

        # 先摘掉标签收尾，属性必须加在 '>' 之前（否则属性会漏到标签外）
        if tag.endswith("/>"):
            head, tail = tag[:-2], "/>"
        else:
            head, tail = tag[:-1], ">"
        new = CLASS_ATTR.sub(_cls, head, count=1)
        new = new.replace(' data-bs-dismiss="modal"', "").replace('data-bs-dismiss="modal"', "")
        if "data-close" not in new:
            new += " data-close"
        if "aria-label" not in new:
            new += ' aria-label="关闭"'
        new += tail
        out.append(text[pos:s])
        close_at = text.find("</button>", e)
        if close_at >= 0 and not text[e:close_at].strip():
            out.append(new + '<i class="bi bi-x-lg"></i>')
            pos = close_at                       # </button> 留在后续原样输出
        else:
            out.append(new)
            pos = e
    out.append(text[pos:])
    return "".join(out)


ROOT_DROP = ("class", "tabindex", "aria-hidden")


def _keep_root_attrs(root, drop=ROOT_DROP):
    """保留 dialog 上有意义的属性（id/aria-labelledby/ref=${ref} 等）。"""
    kept = []
    for am in re.finditer(r'([\w:.$-]+)="([^"]*)"|([\w:.$-]+)=\$\{([^{}]*)\}', root):
        if am.group(1):
            name, val = am.group(1), '"%s"' % am.group(2)
        else:
            name, val = am.group(3), "${%s}" % am.group(4)
        if name.lower() in drop:
            continue
        kept.append("%s=%s" % (name, val))
    return "".join(" " + a for a in kept)


def convert_block(block):
    m = OPEN_MODAL.match(block)
    if not m:
        return None
    root, root_end = m.group(0), m.end()
    # 尺寸类在 .modal-dialog 上（Bootstrap 语义），该层随后被删除，必须先取
    dm = re.search(r'<div\b[^>]*class="([^"]*\bmodal-dialog\b[^"]*)"', block, re.I)
    dtoks = dm.group(1).split() if dm else []
    size = ""
    for k, v in SIZE:
        if k in dtoks:
            size = " " + v
            break
    new_root = '<dialog class="stx-modal%s"%s>' % (size, _keep_root_attrs(root))

    body = block[root_end:]
    out, stack, pos = [], ["root"], 0
    for t in TAG.finditer(body):
        out.append(body[pos:t.start()])
        pos = t.end()
        closing, name, attrs = t.group(1), t.group(2).lower(), t.group(3)
        if not closing:
            cm = CLASS_ATTR.search(attrs)
            toks = cm.group(1).split() if cm else []
            if name == "div" and ("modal-dialog" in toks or "modal-content" in toks):
                stack.append("drop")
                continue                                  # 整层删除
            if "modal-header" in toks:
                rest = _strip(toks, "modal-header")
                out.append("<div%s>" % _cls_set(attrs, " ".join(["stx-modal-head"] + rest)))
                stack.append("keep")
                continue
            if "modal-footer" in toks:
                rest = _strip(toks, "modal-footer")
                out.append("<footer%s>" % _cls_set(attrs, " ".join(["stx-modal-foot"] + rest)))
                stack.append("footer")
                continue
            if "modal-body" in toks:
                rest = _strip(toks, "modal-body")
                out.append("<div%s>" % _cls_set(attrs, " ".join(["stx-modal-body"] + rest)))
                stack.append("keep")
                continue
            if "modal-title" in toks:
                rest = _strip(toks, "modal-title")
                attrs = _cls_set(attrs, " ".join(["stx-modal-title"] + rest))
            stack.append("keep")
            out.append("<%s%s>" % (name, attrs))
        else:
            kind = stack.pop() if stack else "keep"
            if kind == "drop":
                continue
            if kind == "footer":
                out.append("</footer>")
                continue
            if kind == "root":
                out.append("</dialog>")
                continue
            out.append("</%s>" % name)
    out.append(body[pos:])
    text = new_root + "".join(out)

    # 标题（h5/h6 等非 div/footer 标签，栈扫描覆盖不到）
    text = re.sub(r'class="([^"]*(?<![\w-])modal-title(?![\w-])[^"]*)"',
                  lambda mm: 'class="%s"' % re.sub(r'(?<![\w-])modal-title(?![\w-])',
                                                   'stx-modal-title', mm.group(1)), text)
    # 关闭按钮 + 声明式关闭
    text = _rewrite_close_buttons(text)
    text = text.replace('data-bs-dismiss="modal"', 'data-close')
    return text


def transform(text, label="", skip=None, allow_interp=False):
    out, pos, blocks = [], 0, 0
    for m in OPEN_MODAL.finditer(text):
        if m.start() < pos:
            continue
        end = _find_block_end(text, m.start())
        if end < 0:
            continue
        block = text[m.start():end]
        # 含 ${…} 的内插标记（JSX / JS 模板串）静态改写风险高：默认交给 STX.modal 运行时升级
        if "${" in block and not allow_interp:
            if skip is not None:
                skip.append(label or "?")
            continue
        new = convert_block(block)
        if not new:
            continue
        out.append(text[pos:m.start()])
        out.append(new)
        pos = end
        blocks += 1
    out.append(text[pos:])
    return "".join(out), blocks


def transform_js(text):
    text = re.sub(r'new bootstrap\.Modal\(', 'STX.modal(', text)
    text = re.sub(r'bootstrap\.Modal\.get(?:OrCreate)?Instance\(', 'STX.modal(', text)
    text = text.replace(".hide()", ".close()")
    for ev in ("hidden.bs.modal", "hide.bs.modal"):
        text = text.replace('"%s"' % ev, '"stx:closed"').replace("'%s'" % ev, "'stx:closed'")
    text = text.replace('data-bs-dismiss="modal"', 'data-close')
    text = re.sub(r'data-bs-toggle="modal"\s+data-bs-target="#([^"]+)"',
                  lambda m: 'onclick="STX.modal(\'#%s\').show()"' % m.group(1), text)
    return text


def main(argv):
    dry = "--dry-run" in argv
    allow_interp = "--allow-interpolation" in argv
    files = [a for a in argv if not a.startswith("--")]
    if not files:
        print("usage: migrate_stx_modal.py [--dry-run] [--allow-interpolation] <file> [...]")
        return 2
    total, manual = 0, []
    for path in files:
        norm = path.replace("\\", "/")
        # 压缩产物 / 第三方库：其中的 .hide() 与 data-bs-dismiss 是库自身实现，改写会破坏库
        if norm.endswith(".min.js") or "/vendor/" in norm:
            print("[skip] %s 压缩或第三方文件不迁移" % path)
            continue
        src = open(path, encoding="utf-8").read()
        dst, n = transform(src, label=path, skip=manual, allow_interp=allow_interp)
        dst = transform_js(dst)
        if src == dst:
            continue
        total += n
        if dry:
            print("[dry-run] %s 转换 %d 个弹窗" % (path, n))
        else:
            open(path, "w", encoding="utf-8").write(dst)
            print("[write] %s 转换 %d 个弹窗" % (path, n))
    print("\n合计转换 %d 个弹窗" % total)
    if manual:
        print("[manual] 含 ${…} 内插、需手工迁移：%s" % ", ".join(sorted(set(manual))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
