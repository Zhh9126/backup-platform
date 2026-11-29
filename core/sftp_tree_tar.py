# -*- coding: utf-8 -*-
"""平台侧主动拉取：SFTP 递归遍历 + 流式 tar 归档（L3 整改，2026-11-27）

背景
----
文件/OS 备份此前是「远端 ``tar -czf -`` | SSH」，**打包进程跑在被备份主机上**：
大目录时客户端的 CPU 与磁盘 IO 被 tar 吃掉，正是「客户端资源紧张」的主要来源。

本模块把打包搬到平台侧：平台用 SFTP 递归遍历目录、逐文件流式读取，在平台
内存里顺序写 tar 流（可直接接 ``_TeeWriter`` → 本地文件 + 去重池切块入库）。
被备份主机只剩下「读文件」这一件事，**不跑打包进程、不落任何临时文件**。

归档布局必须与远端 tar **严格一致**，否则快照键、增量基准、恢复路径全部错位：

===================  ==============================  ====================
源形态                远端 tar 命令                    归档成员名
===================  ==============================  ====================
单源目录              ``-C <dir> .``                  ``./rel``
单源文件              ``-C <parent> <name>``          ``<name>``
多源                  ``-C / <prefix> …``             ``<prefix>/rel``
===================  ==============================  ====================

能力边界（如实）
----------------
- gzip 压缩在平台侧完成：CPU 从客户端搬到平台，这正是整改目的；但平台侧
  切块 + 压缩是单线程顺序流，吞吐受纯 Python FastCDC（实测 6~8MB/s）限制。
- 小文件极多时 SFTP 往返次数多，吞吐低于远端 tar；靠 ``prefetch`` 与大预取块
  缓解，网络 RTT 是硬约束，不做虚假承诺。
- 符号链接按 tar 语义存**链接本身**（不跟随），与 GNU tar 默认一致。
- 稀疏文件会被实体化（SFTP 读到的是逻辑内容），与远端 ``tar --sparse`` 不同。
- 断点续传不适用：tar 流是顺序输出，中断后只能整趟重来。
"""
import fnmatch
import posixpath
import stat as statmod
import tarfile
import time

SRC_KIND_DIR = "dir"
SRC_KIND_FILE = "file"


class SftpTreeError(RuntimeError):
    """平台侧遍历/打包失败（列目录失败、源路径消失等）。"""


class _BufReader:
    """SFTP 文件对象 → 带预取的 tarfile 数据源。

    tarfile 每次只 ``read(16KB)``，直接喂 SFTP 会产生大量小往返（大文件吞吐
    掉到 1~2MB/s）。这里按 ``chunk``（默认 1MB）预取，``read(n)`` 从缓冲满足。
    """

    def __init__(self, fh, size, chunk=1 << 20):
        self._fh = fh
        self._left = int(size)
        self._chunk = max(64 * 1024, int(chunk))
        self._buf = b""
        self.short_read = 0

    def read(self, n=-1):
        if self._left <= 0:
            return b""
        if n is None or n < 0:
            n = self._left
        n = min(n, self._left)
        out = bytearray()
        while len(out) < n:
            if not self._buf:
                data = self._fh.read(min(self._chunk, self._left - len(out)))
                if not data:
                    # 远端文件读取中被截断：补零保证 tar 结构合法（不产出坏归档）
                    pad = n - len(out)
                    out += b"\x00" * pad
                    self.short_read += pad
                    break
                self._buf = data
            take = min(n - len(out), len(self._buf))
            out += self._buf[:take]
            self._buf = self._buf[take:]
        self._left -= len(out)
        return bytes(out)

    def close(self):
        try:
            self._fh.close()
        except Exception:      # noqa: BLE001
            pass


def _norm_pattern(raw) -> str:
    pat = str(raw or "").strip().replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    return pat.lstrip("/")


def is_excluded(rel: str, arcname: str, patterns) -> bool:
    """判断成员是否命中排除规则（兼容 GNU tar 的两种写法）。

    远端 tar 里 ``--exclude=proc`` 与 ``--exclude=./proc`` 行为不同（bsdtar 只
    匹配完整成员名），这里对 ``rel`` 与 ``arcname`` 同时匹配，并对任一路径
    分量做 glob 匹配，让两种写法都能生效。
    """
    if not patterns:
        return False
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    cand = [rel]
    if arcname and arcname not in cand:
        cand.append(arcname.replace("\\", "/").lstrip("/"))
    parts = [p for p in rel.split("/") if p]
    for raw in patterns:
        pat = _norm_pattern(raw)
        if not pat:
            continue
        hit = False
        for c in cand:
            if not c:
                continue
            if fnmatch.fnmatch(c, pat):
                hit = True
                break
            if c.startswith(pat.rstrip("/") + "/"):
                hit = True
                break
        if not hit:
            for p in parts:
                if fnmatch.fnmatch(p, pat):
                    hit = True
                    break
        if hit:
            return True
    return False


def _iter_tree(sftp, root_abs: str):
    """深度优先遍历目录：yield (rel, abs, attr)；目录先于其内容。"""
    stack = [("", root_abs)]
    while stack:
        rel_dir, abs_dir = stack.pop()
        try:
            attrs = sftp.listdir_attr(abs_dir)
        except IOError as exc:
            raise SftpTreeError("列目录失败 %s：%s" % (abs_dir, exc))
        attrs.sort(key=lambda a: a.filename)
        subdirs = []
        for a in attrs:
            name = a.filename
            rel = ("%s/%s" % (rel_dir, name)) if rel_dir else name
            ap = abs_dir.rstrip("/") + "/" + name
            mode = a.st_mode
            if statmod.S_ISDIR(mode):
                yield rel, ap, a
                subdirs.append((rel, ap))
            elif statmod.S_ISREG(mode) or statmod.S_ISLNK(mode):
                yield rel, ap, a
        for d in reversed(subdirs):
            stack.append(d)


def _dir_arcname(prefix: str, rel: str, single: bool) -> str:
    """目录成员名：单源 ``./rel/``（与 ``tar -C <dir> .`` 一致），多源 ``pref/rel/``。"""
    if single:
        return "./" + rel.rstrip("/") + "/" if rel else "./"
    return (prefix.rstrip("/") + "/" + rel.rstrip("/") + "/") if rel else (
        prefix.rstrip("/") + "/")


def _file_arcname(prefix: str, rel: str, single: bool) -> str:
    if single:
        return "./" + rel.lstrip("/")
    return prefix.rstrip("/") + "/" + rel.lstrip("/")


def sftp_tree_to_tar(client, entries, *, sink, excludes=None, logger=None,
                     cancel_check=None, chunk=1 << 20, compress: bool = True,
                     progress_every: float = 30.0) -> dict:
    """把远端源打成一个 tar（流）写入 ``sink``（平台侧完成打包）。

    参数：
      client         已连接的 paramiko SSHClient
      entries        ``[{"path": 绝对路径, "kind": "dir"|"file", "prefix": 多源前缀}]``
      sink           可写对象（文件、``_TeeWriter``、``StreamBridge`` 均可）
      excludes       排除规则列表（tar 风格 glob）
      cancel_check   可选回调：返回 True 时中止并抛 ``SftpTreeError``
      chunk          单文件预取块大小
      compress       True=gzip 流（产物 .tar.gz）；False=裸 tar 流（产物 .tar，
                     与「直采入池时压缩交给去重池按块做」的既有约定一致）

    返回统计 dict：``files/bytes/dirs/symlinks/skipped/short_reads/cost``。
    """
    single = len(entries) <= 1
    st = {"files": 0, "bytes": 0, "dirs": 0, "symlinks": 0,
          "skipped": 0, "short_reads": 0, "missing": 0}
    t0 = time.time()
    last_report = t0
    sftp = client.open_sftp()
    try:
        try:
            sftp.get_channel().settimeout(120)
        except Exception:      # noqa: BLE001
            pass
        tf = tarfile.open(fileobj=sink,
                          mode=("w|gz" if compress else "w|"),
                          format=tarfile.GNU_FORMAT)
        try:
            for e in entries:
                if cancel_check is not None and cancel_check():
                    raise SftpTreeError("任务已取消（平台侧打包中止）")
                path = (e.get("path") or "").rstrip("/") or "/"
                kind = e.get("kind")
                prefix = (e.get("prefix") or "").strip("/")
                if kind == SRC_KIND_FILE:
                    base = posixpath.basename(path)
                    if is_excluded(base, base, excludes):
                        st["skipped"] += 1
                        continue
                    attrs = _stat_or_none(sftp, path)
                    if attrs is None:
                        st["missing"] += 1
                        continue
                    st["files"] += 1
                    st["bytes"] += _add_file(
                        tf, sftp, path, base, attrs, chunk, st)
                else:
                    attrs = _stat_or_none(sftp, path)
                    if attrs is None:
                        st["missing"] += 1
                        continue
                    if not statmod.S_ISDIR(attrs.st_mode):
                        raise SftpTreeError(
                            "源路径不是目录：%s（请刷新源类型后重试）" % path)
                    root_arc = "" if single else prefix
                    # 根条目本身（tar 会输出 ./ 或 pref/）
                    _add_dir(tf, attrs, _dir_arcname(root_arc, "", single), st)
                    for rel, ap, a in _iter_tree(sftp, path):
                        if cancel_check is not None and cancel_check():
                            raise SftpTreeError("任务已取消（平台侧打包中止）")
                        if statmod.S_ISDIR(a.st_mode):
                            arc = _dir_arcname(root_arc, rel, single)
                            if is_excluded(rel, arc, excludes):
                                st["skipped"] += 1
                                continue
                            _add_dir(tf, a, arc, st)
                        elif statmod.S_ISLNK(a.st_mode):
                            arc = _file_arcname(root_arc, rel, single)
                            if is_excluded(rel, arc, excludes):
                                st["skipped"] += 1
                                continue
                            try:
                                link = sftp.readlink(ap)
                            except IOError:
                                st["skipped"] += 1
                                continue
                            ti = tarfile.TarInfo(arc)
                            ti.type = tarfile.SYMTYPE
                            ti.linkname = link
                            ti.mode = a.st_mode & 0o7777
                            ti.mtime = int(a.st_mtime)
                            tf.addfile(ti)
                            st["symlinks"] += 1
                        else:
                            arc = _file_arcname(root_arc, rel, single)
                            if is_excluded(rel, arc, excludes):
                                st["skipped"] += 1
                                continue
                            st["files"] += 1
                            st["bytes"] += _add_file(
                                tf, sftp, ap, arc, a, chunk, st)
                        now = time.time()
                        if (progress_every and logger
                                and now - last_report >= progress_every):
                            last_report = now
                            logger.info(
                                "[sftp-tree] 已打包 %s 个文件 / %s（%.1fs）",
                                st["files"], _human(st["bytes"]),
                                now - t0)
        finally:
            tf.close()          # 写 tar 尾部 + flush gzip → sink
    finally:
        try:
            sftp.close()
        except Exception:      # noqa: BLE001
            pass
    st["cost"] = round(time.time() - t0, 3)
    return st


def _stat_or_none(sftp, path):
    try:
        return sftp.stat(path)
    except IOError:
        return None


def _add_dir(tf, attrs, arcname, st):
    ti = tarfile.TarInfo(arcname)
    ti.type = tarfile.DIRTYPE
    ti.mode = attrs.st_mode & 0o7777
    ti.mtime = int(getattr(attrs, "st_mtime", 0) or 0)
    tf.addfile(ti)
    st["dirs"] += 1


def _add_file(tf, sftp, abs_path, arcname, attrs, chunk, st) -> int:
    size = int(getattr(attrs, "st_size", 0) or 0)
    ti = tarfile.TarInfo(arcname)
    ti.size = size
    ti.mode = attrs.st_mode & 0o7777
    ti.mtime = int(getattr(attrs, "st_mtime", 0) or 0)
    if size == 0:
        tf.addfile(ti)
        return 0
    fh = sftp.open(abs_path, "rb")
    try:
        try:
            fh.prefetch(size)      # paramiko 预取：大文件吞吐显著提升
        except Exception:          # noqa: BLE001
            pass
        fh.set_pipelined(True)
        reader = _BufReader(fh, size, chunk)
        tf.addfile(ti, reader)
        if reader.short_read:
            st["short_reads"] += 1
    finally:
        try:
            fh.close()
        except Exception:          # noqa: BLE001
            pass
    return size


def _human(n) -> str:
    try:
        n = float(n or 0)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d B" % n) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "0 B"
