# -*- coding: utf-8 -*-
"""Windows 备份集 → Linux 文件系统恢复（跨 OS 迁移）。

用户场景：Windows 上的文件备份集，要恢复到银河麒麟 / 统信 UOS / 欧拉 /
CentOS / Ubuntu 等，做信创环境的数据迁移。

**为什么不能直接解包**（四个硬差异，都会让"看起来成功"变成"用不了"）：
1. **路径风格**：Windows 用反斜杠与盘符（`C:\\Windows\\System32\\...`），
   Linux 没有盘符；直接解会出现名为 `C:` 的目录（含冒号）或把 `\` 当文件名。
2. **非法字符**：Windows 允许 `: * ? " < > |`，Linux 只禁 `/` 与 NUL。
   不替换的话 `a:b.txt`、`what?.log` 这类名字在 Linux 上能建但很难用
   （冒号在 shell / rsync / tar 里都有特殊含义），跨平台工具链会接连踩坑。
3. **大小写**：Windows 不区分，Linux 区分。`Readme.txt` 与 `README.TXT`
   解到同一目录会互相覆盖（后写的赢），静默丢数据。
4. **编码**：Windows 端打包常用 GBK 代码页，成员名直接被 latin-1/代理字符
   带过来，会出现乱码文件名。

本模块把这四件事显式处理，并**如实回报**改了多少名字、跳过了什么。
"""
import logging
import os
import re
import tarfile

logger = logging.getLogger(__name__)

# Windows 文件名里合法、Linux 里麻烦的字符（默认替换为下划线）
_ILLEGAL = {
    ":": "_", "*": "_", "?": "_", '"': "_",
    "<": "_", ">": "_", "|": "_",
    # 控制字符也一并替换（Linux 允许但极易出问题）
}
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE = re.compile(r"^([A-Za-z]):[\\/]*")
_ABS_WIN = re.compile(r"^[\\/]{2}|^[A-Za-z]:[\\/]")


def fix_name_encoding(name: str) -> str:
    """修复成员名编码（GBK 代码页被当作 latin-1/代理字符读入的情况）。"""
    if not name:
        return name
    try:
        # Python 的 tarfile 在无法按 utf-8 解码时用 surrogateescape
        if any("\udc80" <= ch <= "\udcff" for ch in name):
            return name.encode("utf-8", "surrogateescape").decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        pass
    try:
        raw = name.encode("latin-1")
        if any(b > 0x7F for b in raw):
            for enc in ("utf-8", "gbk", "gb18030"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return name


def sanitize_relpath(name: str, opts: dict = None) -> str:
    """把 Windows 风格路径映射成安全的 Linux 相对路径。

    opts:
      - ``strip_drive``（默认 False）：True 时去掉盘符，False 时把 `C:` 变 `C/`
        （保留盘符信息更利于追溯"这个文件原来在哪个盘"）
      - ``replace_char``（默认 ``_``）：非法字符替换符
      - ``lowercase``（默认 False）：全部转小写（避免大小写冲突时可选）
      - ``keep_backslash``（默认 False）：不转反斜杠（仅调试用）
    """
    o = dict(opts or {})
    rep = str(o.get("replace_char") or "_")
    s = fix_name_encoding(str(name or ""))
    # 1) 绝对路径先去前导（Windows 归档常是 /C:/... 或 C:\...）
    s = s.replace("\\", "/") if not o.get("keep_backslash") else s
    s = s.lstrip("/")
    # 2) 盘符
    m = _DRIVE.match(s)
    if m:
        drive = m.group(1).upper()
        rest = s[m.end():]
        s = rest if o.get("strip_drive") else ("%s/%s" % (drive, rest))
    # 3) 非法字符
    for bad, good in _ILLEGAL.items():
        s = s.replace(bad, good if rep == "_" else rep)
    s = _CTRL.sub("_", s)
    # 4) 逐段清洗：去尾随空格/点、防空段、防 `..`
    parts = []
    for seg in s.split("/"):
        seg = seg.rstrip(" .")
        if not seg or seg in (".", ".."):
            continue
        parts.append(seg)
    if o.get("lowercase"):
        parts = [p.lower() for p in parts]
    return "/".join(parts)


def map_source_root(win_root: str, opts: dict = None) -> str:
    """Windows 源根 → Linux 子路径（如 ``C:\\Windows\\System32\\drivers\\etc``
    → ``C/Windows/System32/drivers/etc``），用作目标目录下的落地子目录。"""
    return sanitize_relpath(win_root, opts)


def _unique(dest: str, rel: str, used: dict) -> tuple:
    """处理大小写/替换后重名。

    Linux 区分大小写但**同一目录下的 `README.txt` 与 `readme.txt` 并存**
    会让人误判；Windows 侧本是一个目录里的两个不同文件，迁移后若撞名
    （例如 `a:b` 与 `a_b` 都映射成 `a_b`）必须加后缀，否则静默覆盖。
    """
    key = rel.lower()
    if key not in used:
        used[key] = rel
        return rel, False
    if used[key] == rel:
        return rel, False
    base, ext = os.path.splitext(rel)
    i = 1
    while True:
        cand = "%s~%d%s" % (base, i, ext)
        if cand.lower() not in used:
            used[cand.lower()] = cand
            return cand, True
        i += 1


def extract_cross_os(archive_path: str, target_dir: str, opts: dict = None,
                     progress=None) -> dict:
    """把 Windows 备份集（tar）解到 Linux 目录，返回真实统计。

    返回 ``{ok, files, bytes, renamed, skipped, mappings, target_dir, message}``：
    - ``renamed``：因大小写/替换撞名而加后缀的数量（>0 必须告诉用户）；
    - ``mappings``：路径改写样例（最多 5 条），便于核对映射规则。
    """
    o = dict(opts or {})
    os.makedirs(target_dir, exist_ok=True)
    stats = {"ok": True, "files": 0, "bytes": 0, "renamed": 0, "skipped": 0,
             "mappings": [], "target_dir": target_dir, "message": ""}
    used = {}
    try:
        with tarfile.open(archive_path, "r:*") as tar:
            members = tar.getmembers()
            for m in members:
                raw = m.name
                if raw in (".", "./", ""):
                    continue
                rel = sanitize_relpath(raw, o)
                if not rel:
                    continue
                rel, was_renamed = _unique(target_dir, rel, used)
                if was_renamed:
                    stats["renamed"] += 1
                dst = os.path.join(target_dir, rel)
                # 目录穿越兜底（映射后再校验一次）
                real_root = os.path.realpath(target_dir)
                if not os.path.realpath(os.path.dirname(dst)).startswith(real_root):
                    stats["skipped"] += 1
                    continue
                if m.isdir():
                    os.makedirs(dst, exist_ok=True)
                    continue
                if not m.isfile():
                    stats["skipped"] += 1        # 符号链接/设备文件：跨 OS 不迁移
                    continue
                os.makedirs(os.path.dirname(dst) or target_dir, exist_ok=True)
                src = tar.extractfile(m)
                if src is None:
                    stats["skipped"] += 1
                    continue
                with open(dst, "wb") as out:
                    while True:
                        chunk = src.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        stats["bytes"] += len(chunk)
                stats["files"] += 1
                if len(stats["mappings"]) < 5 and raw != rel:
                    stats["mappings"].append("%s → %s" % (raw, rel))
                if progress:
                    try:
                        progress(stats["files"], stats["bytes"])
                    except Exception:  # noqa: BLE001
                        pass
    except Exception as e:  # noqa: BLE001
        stats["ok"] = False
        stats["message"] = "跨 OS 解包失败: %s" % str(e)[:300]
        return stats
    msg = ("Windows 备份已迁移到 Linux：%d 个文件（%.1f KB）→ %s"
           % (stats["files"], stats["bytes"] / 1024.0, target_dir))
    if stats["renamed"]:
        msg += "；%d 个文件因大小写/字符替换撞名已加后缀（~N）" % stats["renamed"]
    if stats["skipped"]:
        msg += "；%d 项跳过（符号链接/特殊文件/越界路径）" % stats["skipped"]
    if stats["mappings"]:
        msg += "；路径改写样例：" + "；".join(stats["mappings"][:3])
    stats["message"] = msg
    return stats


def normalize_manifest(manifest: dict, opts: dict = None) -> dict:
    """把 Windows 清单里的绝对路径映射成 Linux 相对路径（用于界面预览）。"""
    out = dict(manifest or {})
    files = []
    for f in (out.get("files") or []):
        item = dict(f)
        p = str(item.get("path") or item.get("rel") or "")
        item["rel"] = sanitize_relpath(p, opts)
        files.append(item)
    out["files"] = files
    root = str(out.get("source_root") or "")
    if root:
        out["linux_root"] = map_source_root(root, opts)
    return out


def is_cross_os(backup_platform: str, target_os: str) -> bool:
    """来源 Windows 且目标非 Windows → 需要跨 OS 迁移。"""
    src = str(backup_platform or "").strip().lower()
    dst = str(target_os or "").strip().lower()
    return src.startswith("win") and not dst.startswith("win")
