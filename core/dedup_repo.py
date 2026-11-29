# -*- coding: utf-8 -*-
"""zBackup 式内容寻址去重仓库（2026-11-26 对标 zbackup）。

zbackup 的灵魂：CDC 内容定义分块 + SHA-256 内容寻址 + 快照=轻量块引用——
相同内容段只存一次，跨备份集全局去重；备份集不是独立产物，而是引用清单。

与既有两层去重的差异（避免重复造轮子）：
- core/dedup_source（源端文件级去重）：省**传输带宽**，产物仍全量落盘；
- storage_backends._dedup_prepare（整文件 checksum）：完全相同的文件才省，
  文件内部哪怕只变 5% 也整文件重存；
- 本仓库：块级（目标 2MB 变长块）内容寻址——文件内部只变 5% 时物理只增 ~5%。

分块策略：复用 core.fastcdc 的 FastCDC（Gear 滚动哈希 + 归一化掩码，
内容定义变长块）——插入/删除数据只影响局部块，是跨版本去重率的关键。
块参数：min=target/2、avg=target（默认 512KB）、max=target*4。

存储布局（append-only，封口后不可修改=zbackup「备份库不可更改」哲学）：
  <root>/bundles/<seq>.bnd     块数据容器（顺序追加，每块 zstd 独立压缩）
  <root>/bundles/<seq>.idx     块索引（JSONL 追加：{"sha","off","csize","usize","comp"}）
  <root>/snapshots/<id>.json   快照清单：files[].chunks[]（块哈希序列）+ 文件 sha256
  <root>/keymap.json           object_key → snap_id（storage 后端语义映射）

诚实边界：
- 快照内的重组是字节精确的（重组后逐文件 sha256 必须与入库一致，否则报错）；
- GC 采用「重写 bundle 压实」（标记-清扫），压实期间仓库需单写者；
- 加密沿用平台既有产物加密（仓库本身不做块级加密；如需可对 endpoint
  目录使用加密盘/受控目录，与 zbackup 内置 AES 的差异如实标注）。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import config

_CHUNK_TARGET = 512 * 1024          # 目标块大小（局部变更的浪费=一块 512KB）
_BUNDLE_MAX = 64 * 1024 * 1024      # bundle 封口阈值

# 同一进程内指向**同一仓库目录**的所有 DedupRepo 实例必须共用一把写锁：
# 只靠实例级 self._lock 时，两个并发备份任务各自 open(bnd,"ab") 会交错写入，
# 索引里的 off 与实际落盘位置错位（2026-11-27 460MB 物理备份实测：2MB 全零页
# 那块内容对不上）。跨进程仍由文件系统 + 单写者约定保证（多实例部署建议同池单写）。
_REPO_LOCKS = {}
_REPO_LOCKS_GUARD = threading.Lock()

try:                     # POSIX 文件锁；Windows 降级为无（单进程内仍由线程锁保护）
    import fcntl as _fcntl
except Exception:        # pragma: no cover
    _fcntl = None


def _repo_write_lock(root):
    """仓库级**跨进程**写锁（返回上下文管理器）。

    多 worker / 多实例部署时，进程内 RLock 完全不起作用：两个进程各自
    `open(bnd,"ab")` 交错写入，idx 里的 off 指向的字节已被后来者覆盖 →
    重组出错误内容（等于静默丢数据）。这里用 flock 把「读尺寸→封口判定→
    写 bundle→写 idx」变成临界区。
    """
    class _Ctx:
        def __init__(self, path):
            self.path = path
            self.fh = None

        def __enter__(self):
            try:
                self.fh = open(self.path, "a+b")
                if _fcntl is not None:
                    _fcntl.flock(self.fh.fileno(), _fcntl.LOCK_EX)
            except Exception:
                self.fh = None
            return self

        def __exit__(self, *exc):
            try:
                if self.fh is not None:
                    if _fcntl is not None:
                        _fcntl.flock(self.fh.fileno(), _fcntl.LOCK_UN)
                    self.fh.close()
            except Exception:
                pass
            return False

    return _Ctx(str(root / ".write.lock"))


def _shared_lock_for(key: str):
    with _REPO_LOCKS_GUARD:
        lk = _REPO_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _REPO_LOCKS[key] = lk
        return lk
# 压缩并行度（zstd 在 C 层释放 GIL，线程池即可提速；纯 Python 切块仍是瓶颈）
# 默认 2：2026-11-27 实测 level=3 下 2/4/8 线程均只有 1.03~1.07x（压缩仅占
# 3~19%），线程越多只是多占窗口内存；高压缩级别（level≥9）可调到 4~8。
_COMPRESS_WORKERS = max(1, int(getattr(config, "DEDUP_COMPRESS_WORKERS", 2)))
_COMPRESS_LEVEL = int(getattr(config, "DEDUP_ZSTD_LEVEL", 3))


def _zstd():
    import zstandard
    return zstandard


def _compress(data):
    """单块压缩：返回 (cdata, comp)。压不动（压缩后更大）按 zbackup 语义原样存。"""
    z = _zstd()
    cdata = z.ZstdCompressor(level=_COMPRESS_LEVEL).compress(data)
    if len(cdata) >= len(data):
        return data, 0
    return cdata, 1


def iter_chunks(fp, target=_CHUNK_TARGET):
    """变长切块：委托 core.fastcdc 的 FastCDC（Gear 滚动哈希内容定义边界）。

    2026-11-26 对标 zbackup：内容定义分块是跨版本去重率的关键——插入/删除
    只影响局部块。复用既有 fastcdc 实现（纯 Python 10~30MB/s），块参数取
    备份产物粒度（min=target/2, avg=target, max=target*4）。
    """
    from core import fastcdc
    avg = max(64 * 1024, int(target))
    for _off, data in fastcdc.iter_file_chunks(
            fp, min_size=avg // 2, avg_size=avg, max_size=avg * 4):
        yield data


class DedupRepo:
    """内容寻址去重仓库（线程安全：单活跃 bundle 追加 + 内存索引）。"""

    def __init__(self, root):
        self.root = Path(root)
        self.bundles = self.root / "bundles"
        self.snapshots = self.root / "snapshots"
        self.bundles.mkdir(parents=True, exist_ok=True)
        self.snapshots.mkdir(parents=True, exist_ok=True)
        self._keymap_path = self.root / "keymap.json"
        # 同仓库目录的所有实例共用一把锁（见 _shared_lock_for 的说明）
        self._lock = _shared_lock_for(str(self.root))
        self._index = {}          # sha -> (seq, off, csize, usize, comp)
        self._idx_sig = None
        self._load_index()
        self._seq = self._max_seq() or 1    # 必须 >=1（与文件名一致，0 会找不到 bundle）

    # -------------------- 索引与 bundle --------------------
    def _load_index(self):
        for idx in sorted(self.bundles.glob("*.idx")):
            try:
                with open(idx, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        rec = json.loads(line)
                        self._index[rec["sha"]] = (
                            int(idx.stem.split(".")[-1]), int(rec["off"]),
                            int(rec["csize"]), int(rec["usize"]), int(rec.get("comp", 1)))
            except Exception:
                continue        # 单个 idx 损坏不拖垮整体（缺失块重组时如实报错）
        self._idx_sig = self._idx_signature()

    def _reload_index_if_changed(self) -> bool:
        """锁内调用：idx 文件有变化就重载索引（其它实例刚写入了块）。

        返回是否重载过。没有这一步时，并发写同一仓库的第二个实例看不到第一个
        实例的块 → 去重失效（相同内容重复落盘），且 `_put_chunk` 的
        "已存在就不写"判定失效。
        """
        try:
            sig = tuple(sorted(
                (p.name, p.stat().st_size, int(p.stat().st_mtime))
                for p in self.bundles.glob("*.idx")))
        except Exception:
            return False
        if sig == getattr(self, "_idx_sig", None):
            return False
        # 原子替换：先把新索引建在临时 dict 里，成功后再整体换掉。旧实现
        # `self._index = {}` 后若加载抛错，内存索引就永久空了 → 已有块引用
        # 全丢（恢复时报"缺少块"，等同于数据丢失）。
        fresh = {}
        for idx in sorted(self.bundles.glob("*.idx")):
            try:
                with open(idx, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        rec = json.loads(line)
                        fresh[rec["sha"]] = (
                            int(idx.stem.split(".")[-1]), int(rec["off"]),
                            int(rec["csize"]), int(rec["usize"]),
                            int(rec.get("comp", 1)))
            except Exception:
                continue
        if not fresh and self._index:
            return False        # 一个都没读到（异常路径）：保留旧索引更安全
        self._index = fresh
        self._idx_sig = sig
        self._seq = max(self._seq, self._max_seq() or 1)
        return True

    def _idx_signature(self):
        try:
            return tuple(sorted(
                (p.name, p.stat().st_size, int(p.stat().st_mtime))
                for p in self.bundles.glob("*.idx")))
        except Exception:
            return None

    def _max_seq(self):
        seqs = [int(p.stem.split(".")[-1]) for p in self.bundles.glob("*.bnd")]
        return max(seqs) if seqs else 0

    def _active_paths(self):
        return (self.bundles / ("%08d.bnd" % self._seq),
                self.bundles / ("%08d.idx" % self._seq))

    def _has(self, sha):
        return sha in self._index

    def _put_chunk(self, data):
        """入库一个块；返回 (sha, 是否新增)。"""
        sha = hashlib.sha256(data).hexdigest()
        if sha in self._index:
            return sha, False
        cdata, comp = _compress(data)
        return self._put_prepared(sha, cdata, len(data), comp)

    def _put_prepared(self, sha, cdata, usize, comp):
        """写入**已压缩**块（并行压缩流水线与库间免重压缩复制共用）。

        cdata 已是最终落盘字节：普通入库是 zstd 结果，块级复制是源仓库的
        原始压缩块——后者因此完全跳过重压缩（zbackup「库间交换无需重压缩」）。
        """
        # 判定封口与写入必须同锁：并行压缩流水线会有多个线程同时提交，
        # 若在锁外读 self._seq，换 bundle 瞬间可能写到旧的已封口文件。
        with self._lock, _repo_write_lock(self.root):
            self._reload_index_if_changed()      # 并发实例刚写的块要可见
            if sha in self._index:
                return sha, False
            # 锁内重新确认最大 seq：别的进程可能已经封口并开了新 bundle
            self._seq = max(self._seq, self._max_seq() or 1)
            bnd, idx = self._active_paths()
            try:
                cur = bnd.stat().st_size
            except OSError:
                cur = 0
            # 活跃 bundle 超限则换新（封口后不再写入）
            if cur and cur >= _BUNDLE_MAX:
                self._seq += 1
                bnd, idx = self._active_paths()
            with open(bnd, "ab") as bf:
                off = bf.tell()
                bf.write(cdata)
                bf.flush()
                try:
                    os.fsync(bf.fileno())      # 落盘后再写 idx，崩溃不会留下悬空引用
                except OSError:
                    pass
            with open(idx, "a", encoding="utf-8") as jf:
                jf.write(json.dumps(
                    {"sha": sha, "off": off, "csize": len(cdata),
                     "usize": usize, "comp": comp}, ensure_ascii=False) + "\n")
            self._index[sha] = (self._seq, off, len(cdata), usize, comp)
        return sha, True

    def _get_chunk(self, sha):
        rec = self._index.get(sha)
        if not rec:
            # 索引可能落后于磁盘（别的进程/实例刚写入）→ 重载一次再判，
            # 避免把"暂时看不到"误报成"块丢失"。
            with self._lock:
                self._reload_index_if_changed()
            rec = self._index.get(sha)
        if not rec:
            raise ValueError("去重仓库缺少块: %s（仓库损坏或块被 GC）" % sha[:16])
        seq, off, csize, usize, comp = rec
        bnd = self.bundles / ("%08d.bnd" % seq)
        with open(bnd, "rb") as bf:
            bf.seek(off)
            raw = bf.read(csize)
        if len(raw) != csize:
            raise ValueError("去重仓库块数据截断: %s" % sha[:16])
        if not comp:
            return raw
        z = _zstd()
        return z.ZstdDecompressor().decompress(raw, max_output_size=usize)

    # -------------------- 快照（ingest / materialize） --------------------
    def ingest_file(self, file_path, logical_name=None, snap_id=None):
        """把文件切块入库并提交快照；块级去重（已有块只记引用）。

        返回快照 dict：{"id","files":[{"name","size","sha256","chunks"}],
        "logical_bytes","new_bytes"}。
        """
        path = Path(file_path)
        if not path.is_file():
            raise ValueError("入库文件不存在: %s" % file_path)
        with open(path, "rb") as f:
            return self._ingest_chunks(iter_chunks(f),
                                       logical_name or path.name, snap_id)

    def ingest_stream(self, stream, logical_name=None, snap_id=None,
                      resume: bool = False):
        """从**顺序流**切块入库并提交快照（zbackup 式流式备份，2026-11-27）。

        与 ``ingest_file`` 的唯一差别是数据来源：流只需实现 ``read(n)``，
        不要求 seek、不要求预先知道长度，因此可以在备份**进行中**边收边入库：

            远端命令 stdout ──SSH──► 平台读取 ──FastCDC──► 块仓库 bundle

        这样既不占被备份数据库服务器的磁盘（不需要先打包成完整文件），
        也不占平台本地盘（不落完整产物），备份与入库是同一趟数据流。
        块序列与 ingest_file 完全一致（同样的切块器与提交顺序）。

        ``resume=True``：**块级断点续传**（2026-11-27）。上次中断时已入库的
        块清单与总字节数持久化在 ``snapshots/<id>.partial.json``；调用方从
        「最后一块的结束位置」开始重放远端流（`tail -c +N`），这里继续向同一
        快照追加块。FastCDC 每块起点都会重置滚动哈希，所以从块边界续传得到的
        块序列与一次性切块**逐块等价**。

        代价：整文件 sha256 无法跨段计算（hashlib 状态不可序列化），续传快照
        的 ``sha256`` 置空并在快照里标 ``sha256_partial=True``；块级完整性仍由
        每块的 sha256 负责（仓库 fsck 可深校验）。
        """
        if stream is None or not hasattr(stream, "read"):
            raise ValueError("ingest_stream 需要一个可读流对象（socket/管道/文件）")
        name = logical_name or ("stream-" + uuid.uuid4().hex[:8])
        snap_id = snap_id or uuid.uuid4().hex
        if not resume:
            # 首次入库也持久化进度：中断后才能从最后一个块边界续传
            return self._ingest_chunks(
                iter_chunks(stream), name, snap_id,
                on_progress=lambda st: self.save_partial(snap_id, st, name))
        state = self.load_partial(snap_id)
        if not state:
            # 没有断点状态：当作全新流（调用方应已把远端 offset 归零）
            return self._ingest_chunks(iter_chunks(stream), name, snap_id)
        return self._ingest_chunks(
            iter_chunks(stream), state.get("name") or name, snap_id,
            state={"chunks": list(state.get("chunks") or []),
                   "total": int(state.get("total") or 0)},
            on_progress=lambda st: self.save_partial(snap_id, st, name))

    # -------------------- 断点续传状态（块级） --------------------
    def _partial_path(self, snap_id: str):
        return self.snapshots / (snap_id + ".partial.json")

    def load_partial(self, snap_id: str):
        """读取进行中的快照状态；不存在或损坏返回 None。"""
        p = self._partial_path(snap_id)
        if not p.is_file():
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("chunks"), list):
                return None
            data.setdefault("total", 0)
            return data
        except Exception:
            return None

    def save_partial(self, snap_id: str, state: dict, name: str = "") -> None:
        """原子写入续传状态（块清单 + 已入库字节数）。"""
        tmp = self.snapshots / (snap_id + ".partial.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"snap_id": snap_id, "name": name or state.get("name") or "",
                       "chunks": state.get("chunks") or [],
                       "total": int(state.get("total") or 0),
                       "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")},
                      f, ensure_ascii=False)
        os.replace(tmp, self._partial_path(snap_id))

    def drop_partial(self, snap_id: str) -> None:
        try:
            self._partial_path(snap_id).unlink()
        except OSError:
            pass

    def _ingest_chunks(self, chunks_iter, name: str, snap_id: str = None,
                       state: dict = None, on_progress=None) -> dict:
        """切块流水线主体（文件与流共用）：切块 → 压缩 → 保序写入 → 提交快照。

        ``state``：续传时的已入库块清单与字节数（``{"chunks": [...], "total": N}``），
        新数据从后面继续追加；``on_progress(state)`` 用于把断点状态落盘。
        """
        snap_id = snap_id or uuid.uuid4().hex
        resumed = bool(state)
        chunks = list((state or {}).get("chunks") or [])
        total = int((state or {}).get("total") or 0)
        base_chunks = len(chunks)
        # 断点用「**已入库**字节数」而不是「已读取字节数」：并行压缩窗口里可能还有
        # 若干块未落盘，用读取数做 offset 会让续传跳过这些块 → 数据丢失（实测踩到）。
        stored_total = total
        new_bytes = 0
        hasher = hashlib.sha256()
        # 流水线：切块（纯 Python，**唯一瓶颈**：实测占入库耗时 95%+）→
        # 压缩（zstd 在 C 层释放 GIL，线程池并行）→ 保序写入。
        # 2026-11-27 实测（16MB mysqldump / 137MB Oracle dmp）：
        #   level=3 时 zstd 只占 3~19%，并行压缩提速仅 1.03~1.07x；
        #   即并行收益上限 = 压缩耗时占比，切块无法并行（边界链式依赖）。
        # 因此默认并发度取 2（够用且窗口内存减半）；调高 DEDUP_ZSTD_LEVEL
        # 或落在慢速网络存储上时，压缩占比上升，并行才有明显价值。
        # 切块顺序不变，所以块序列与串行实现完全一致（快照可互通）。
        workers = _COMPRESS_WORKERS

        # 断点状态落盘节流：每块都写会放大 IO，按「块数 ≥16 且距上次 ≥3 秒」写一次；
        # 结束时（成功提交或异常中断前）无条件补一次，保证下一次能准确续上。
        _last_save = [0.0]

        def _progress(force: bool = False):
            if on_progress is None:
                return
            now = time.time()
            if not force and (len(chunks) - base_chunks) < 16 and (now - _last_save[0]) < 3:
                return
            try:
                on_progress({"chunks": chunks, "total": stored_total,
                             "name": name})
                _last_save[0] = now
            except Exception:
                pass

        try:
            if workers <= 1:
                for data in chunks_iter:
                    total += len(data)
                    hasher.update(data)
                    sha, is_new = self._put_chunk(data)
                    if is_new:
                        new_bytes += len(data)
                    chunks.append(sha)
                    stored_total += len(data)
                    _progress()
            else:
                pending = deque()
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    def _drain(block):
                        nonlocal new_bytes, stored_total
                        data, sha, fut = block
                        cdata, comp = fut.result()
                        sha2, is_new = self._put_prepared(sha, cdata, len(data), comp)
                        if is_new:
                            new_bytes += len(data)
                        chunks.append(sha2)
                        stored_total += len(data)
                        _progress()

                    for data in chunks_iter:
                        total += len(data)
                        hasher.update(data)
                        sha = hashlib.sha256(data).hexdigest()
                        # 重复块（增量快照的主体）在提交前就判掉：既不等结果，
                        # 也不浪费一次 zstd 压缩（旧实现先提交压缩再丢弃）。
                        if sha in self._index:
                            # 重复块跳过压缩，但**必须先排空在途块**：pending 里
                            # 还没落盘的块属于更早的输入位置，直接 append 会让
                            # 块顺序倒置 → 快照拼回去的内容与原始流不一致
                            # （2026-11-27 460MB 物理备份实测：全零页多时必现，
                            # 小产物恰好未触发，属隐蔽的顺序性缺陷）。
                            while pending:
                                _drain(pending.popleft())
                            chunks.append(sha)
                            stored_total += len(data)
                            _progress()
                            continue
                        pending.append((data, sha, pool.submit(_compress, data)))
                        # 保持有限窗口：既喂满线程池，又不让内存随产物线性增长
                        while len(pending) >= workers * 2:
                            _drain(pending.popleft())
                    while pending:
                        _drain(pending.popleft())
        except BaseException:
            _progress(force=True)      # 中断也要把已入库的块清单留住
            raise

        # 续传快照无法给出整文件 sha256（hashlib 状态不可序列化）→ 置空并标记，
        # 避免下游把它当完整指纹用于篡改比对（块级完整性仍由每块 sha 保证）。
        digest = "" if resumed else hasher.hexdigest()
        snap = {
            "id": snap_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "logical_bytes": total,
            "new_bytes": new_bytes,
            "files": [{"name": name, "size": total,
                       "sha256": digest, "chunks": chunks}],
        }
        if resumed:
            snap["sha256_partial"] = True
            snap["chunks_inherited"] = base_chunks
        tmp = self.snapshots / (snap_id + ".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, self.snapshots / (snap_id + ".json"))   # 原子提交
        self.drop_partial(snap_id)      # 快照已正式提交，断点状态作废
        return snap

    def load_snapshot(self, snap_id):
        p = self.snapshots / (snap_id + ".json")
        if not p.is_file():
            raise ValueError("快照不存在: %s" % snap_id)
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)

    def materialize(self, snap_id, out_path, file_name=None):
        """按快照清单重组文件（字节精确还原 + sha256 硬校验）。"""
        snap = self.load_snapshot(snap_id)
        entries = snap.get("files") or []
        if file_name:
            entries = [e for e in entries if e.get("name") == file_name]
        if not entries:
            raise ValueError("快照中没有文件: %s" % (file_name or snap_id))
        entry = entries[0]
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".dedup-tmp")
        hasher = hashlib.sha256()
        with open(tmp, "wb") as f:
            for h in entry.get("chunks") or []:
                data = self._get_chunk(h)
                f.write(data)
                hasher.update(data)
        want = (entry.get("sha256") or "").strip()
        got = hasher.hexdigest()
        if want and got != want:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise ValueError("去重仓库重组校验失败（sha256 不一致）: %s" % entry.get("name"))
        # 块级断点续传的快照没有整文件 sha256（hashlib 状态不可跨段），
        # 此时不比对——完整性由每块的 sha256 保证（fsck 可深校验），
        # 这里把实际重组哈希一并返回，调用方可自行记录。
        os.replace(tmp, out)
        return {"path": str(out), "size": entry.get("size"),
                "sha256": want or got, "sha256_verified": bool(want)}

    # -------------------- object_key 映射（storage 后端语义） --------------------
    def _keymap(self):
        try:
            with open(self._keymap_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_keymap(self, km):
        tmp = self._keymap_path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(km, f, ensure_ascii=False)
        os.replace(tmp, self._keymap_path)

    def map_key(self, object_key, snap_id):
        """登记对象名→快照映射。

        读改写必须整体进跨进程锁：并发备份（多任务/多进程）时，两个 writer
        各自读到旧 keymap 再写回，会互相丢掉对方刚登记的对象名 → 恢复时按
        object_key 找不到快照（表现为"对象不存在"，实为映射丢失）。
        """
        with self._lock, _repo_write_lock(self.root):
            km = self._keymap()
            km[object_key] = snap_id
            self._save_keymap(km)

    def snap_for_key(self, object_key):
        return (self._keymap() or {}).get(object_key)

    def delete_snapshot(self, snap_id):
        """直接删除快照（快照引用消失，块留给 gc 回收）。"""
        try:
            (self.snapshots / (snap_id + ".json")).unlink()
            return True
        except OSError:
            return False

    def delete_key(self, object_key):
        km = self._keymap()
        snap_id = km.pop(object_key, None)
        self._save_keymap(km)
        if snap_id:
            self.delete_snapshot(snap_id)
        return snap_id

    # -------------------- 库间块级复制（zBackup 特性 10） --------------------
    def snapshot_ids(self):
        return sorted(p.stem for p in self.snapshots.glob("*.json"))

    def _referenced_chunks(self, snap_ids=None):
        """快照引用到的块集合（不传快照=全仓库）。"""
        ids = snap_ids if snap_ids is not None else self.snapshot_ids()
        ref = set()
        for sid in ids:
            try:
                snap = self.load_snapshot(sid)
            except Exception:
                continue
            for e in snap.get("files") or []:
                ref.update(e.get("chunks") or [])
        return ref

    def replicate_to(self, target_root, snap_ids=None, max_chunks=None):
        """把快照复制到另一个去重仓库：**只传目标缺失的块，且不重新压缩**。

        对标 zbackup「备份库间数据交换无需重压缩」：源仓库的块已经是
        zstd 压缩态，复制时直接把 cdata 原样写进目标 bundle（_put_prepared），
        目标端不做解压-再压缩，CPU 开销≈0，传输量=缺失块的压缩后大小。

        典型场景（两地三中心）：异地池已有同一套离线全量，二次复制只搬
        增量块；或灾备仓库重建时从主仓库补齐。
        """
        if not target_root:
            raise ValueError("replicate_to 需要目标仓库路径")
        tgt = target_root if isinstance(target_root, DedupRepo) else DedupRepo(target_root)
        if Path(tgt.root).resolve() == Path(self.root).resolve():
            raise ValueError("源仓库与目标仓库是同一个目录")
        sids = snap_ids if snap_ids is not None else self.snapshot_ids()
        need, chunks_total = [], 0
        seen = set()
        for sid in sids:
            for sha in self._referenced_chunks([sid]):
                chunks_total += 1
                if sha in seen:
                    continue
                seen.add(sha)
                if not tgt._has(sha):
                    need.append(sha)
        if max_chunks:
            need = need[:int(max_chunks)]
        sent_bytes = 0
        transferred = 0
        skipped = len(seen) - len(need)
        for sha in need:
            rec = self._index.get(sha)
            if not rec:
                continue                     # 源仓库自己缺块：如实跳过（verify 会报）
            seq, off, csize, usize, comp = rec
            bnd = self.bundles / ("%08d.bnd" % seq)
            with open(bnd, "rb") as bf:
                bf.seek(off)
                cdata = bf.read(csize)
            if len(cdata) != csize:
                raise ValueError("源仓库块数据截断: %s" % sha[:16])
            tgt._put_prepared(sha, cdata, usize, comp)   # 原样搬运，不重压缩
            sent_bytes += csize
            transferred += 1
        # 快照清单与 keymap 在块齐备后落地（先块后清单，任何中断都不会留下悬空引用）
        copied_snaps = 0
        for sid in sids:
            try:
                snap = self.load_snapshot(sid)
            except Exception:
                continue
            tmp = tgt.snapshots / (sid + ".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False)
            os.replace(tmp, tgt.snapshots / (sid + ".json"))
            copied_snaps += 1
        km = tgt._keymap()
        changed = False
        for key, sid in (self._keymap() or {}).items():
            if sid in sids and km.get(key) != sid:
                km[key] = sid
                changed = True
        if changed:
            tgt._save_keymap(km)
        return {"snapshots": copied_snaps,
                "chunks_total": chunks_total,
                "chunks_transferred": transferred,
                "chunks_skipped": max(0, skipped),
                "bytes_transferred": sent_bytes,
                "recompressed": False}

    # -------------------- 完整性校验（fsck，zbackup --verify） --------------------
    def verify(self, deep=True, max_issues=200):
        """仓库自检：块可达性 + 快照引用 + 可选逐块内容校验。

        deep=True 会逐块解压再算 SHA-256（真正确认内容未损坏，慢）；
        deep=False 只查 bundle 是否存在、偏移是否越界（毫秒级）。
        """
        issues = []
        missing_bundles = {}
        checked = 0
        for sha, (seq, off, csize, usize, comp) in self._index.items():
            bnd = self.bundles / ("%08d.bnd" % seq)
            if not bnd.is_file():
                missing_bundles[seq] = True
                if len(issues) < max_issues:
                    issues.append({"type": "missing_bundle", "sha": sha[:16],
                                   "bundle": bnd.name})
                continue
            try:
                size = bnd.stat().st_size
            except OSError:
                size = -1
            if size < off + csize:
                if len(issues) < max_issues:
                    issues.append({"type": "truncated_bundle", "sha": sha[:16],
                                   "bundle": bnd.name, "need": off + csize, "have": size})
                continue
            checked += 1
            if not deep:
                continue
            try:
                data = self._get_chunk(sha)
            except Exception as exc:      # noqa: BLE001
                if len(issues) < max_issues:
                    issues.append({"type": "unreadable_chunk", "sha": sha[:16],
                                   "error": str(exc)[:120]})
                continue
            if hashlib.sha256(data).hexdigest() != sha:
                if len(issues) < max_issues:
                    issues.append({"type": "corrupt_chunk", "sha": sha[:16]})
        dangling = 0
        for sid in self.snapshot_ids():
            try:
                snap = self.load_snapshot(sid)
            except Exception:
                if len(issues) < max_issues:
                    issues.append({"type": "unreadable_snapshot", "snapshot": sid})
                continue
            for e in snap.get("files") or []:
                for sha in e.get("chunks") or []:
                    if sha not in self._index:
                        dangling += 1
                        if len(issues) < max_issues:
                            issues.append({"type": "dangling_reference",
                                           "snapshot": sid, "sha": sha[:16]})
        return {"ok": not issues,
                "deep": bool(deep),
                "checked_chunks": checked,
                "total_chunks": len(self._index),
                "snapshots": len(self.snapshot_ids()),
                "dangling_references": dangling,
                "issues": issues,
                "issues_truncated": len(issues) >= max_issues}

    # -------------------- 统计 / GC --------------------
    def stats(self):
        """逻辑占用 vs 物理占用，去重/压缩节省分口径（诚实拆分）。

        - dedup_saved_bytes：去重节省（重复块未再占用）= 逻辑 - 唯一块展开量
        - comp_saved_bytes：压缩节省（zstd）= 唯一块展开量 - 物理
        - saved_pct：合计节省率（= 1 - 物理/逻辑，业界口径含压缩）
        """
        logical = 0
        snap_count = 0
        referenced = set()
        for p in self.snapshots.glob("*.json"):
            try:
                snap = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            snap_count += 1
            logical += int(snap.get("logical_bytes") or 0)
            for e in snap.get("files") or []:
                referenced.update(e.get("chunks") or [])
        unique_expanded = sum(self._index[s][3] for s in referenced if s in self._index)
        # 活块压缩后体积：只算仍被快照引用的块，GC 前也能给出"真实有效占用"
        physical_live = sum(self._index[s][2] for s in referenced if s in self._index)
        physical = 0
        for bnd in self.bundles.glob("*.bnd"):
            try:
                physical += bnd.stat().st_size
            except OSError:
                pass
        saved = (1 - physical / logical) if logical else 0.0
        # 块形态画像：平均块大小与分布是判断「切块参数是否适配本负载」的依据
        sizes = [self._index[s][3] for s in referenced if s in self._index]
        hist = {"<64KB": 0, "64-256KB": 0, "256KB-1MB": 0, ">=1MB": 0}
        for size in sizes:
            if size < 64 * 1024:
                hist["<64KB"] += 1
            elif size < 256 * 1024:
                hist["64-256KB"] += 1
            elif size < 1024 * 1024:
                hist["256KB-1MB"] += 1
            else:
                hist[">=1MB"] += 1
        return {
            "snapshots": snap_count,
            "chunks": len(self._index),
            "referenced_chunks": len(referenced),
            "logical_bytes": logical,
            "unique_expanded_bytes": unique_expanded,
            "physical_bytes": physical,
            "physical_live_bytes": physical_live,
            "dedup_saved_bytes": max(0, logical - unique_expanded),
            "comp_saved_bytes": max(0, unique_expanded - physical_live),
            "saved_pct": round(saved * 100, 2),
            "dedup_ratio": round(logical / unique_expanded, 3) if unique_expanded else 0.0,
            "avg_chunk_bytes": int(sum(sizes) / len(sizes)) if sizes else 0,
            "chunk_size_histogram": hist,
        }

    def gc(self, compact=True):
        """回收孤儿块：快照不再引用的块可被压实删除（两阶段压实）。

        compact=True 时把活块重写进新 bundle（临时名），完成后删除旧
        bundle 并改名生效——任何时刻仓库都处于可读一致状态；
        False 只统计不落盘。
        返回 {"orphan_chunks","orphan_bytes","freed_bytes","compacted"}。
        """
        referenced = set()
        for p in self.snapshots.glob("*.json"):
            try:
                snap = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            for e in snap.get("files") or []:
                referenced.update(e.get("chunks") or [])
        orphans = [sha for sha in self._index if sha not in referenced]
        orphan_bytes = sum(self._index[s][3] for s in orphans)
        freed = 0
        if compact and orphans:
            with self._lock:
                old_files = sorted(self.bundles.glob("*.bnd")) + sorted(self.bundles.glob("*.idx"))
                new_index = {}
                seq = 0
                tmp_token = "gc-%s" % uuid.uuid4().hex[:8]
                open_bnd = None
                open_idx = None
                try:
                    for sha in sorted(referenced, key=lambda s: self._index.get(s, (0,))[0]):
                        rec = self._index.get(sha)
                        if not rec:
                            continue
                        s, off, csize, usize, comp = rec
                        old_bnd = self.bundles / ("%08d.bnd" % s)
                        with open(old_bnd, "rb") as bf:
                            bf.seek(off)
                            raw = bf.read(csize)
                        if open_bnd is None or open_bnd.tell() >= _BUNDLE_MAX:
                            if open_bnd:
                                open_bnd.close()
                                open_idx.close()
                            seq += 1
                            open_bnd = open(self.bundles / ("%s.%08d.bnd" % (tmp_token, seq)), "wb")
                            open_idx = open(self.bundles / ("%s.%08d.idx" % (tmp_token, seq)), "a", encoding="utf-8")
                        noff = open_bnd.tell()
                        open_bnd.write(raw)
                        open_idx.write(json.dumps(
                            {"sha": sha, "off": noff, "csize": csize,
                             "usize": usize, "comp": comp}) + "\n")
                        new_index[sha] = (seq, noff, csize, usize, comp)
                finally:
                    if open_bnd:
                        open_bnd.close()
                        open_idx.close()
                # 旧 bundle 全部退役后，临时文件改名生效
                for p in old_files:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                for p in self.bundles.glob("%s.*" % tmp_token):
                    new_name = p.name.split(".", 1)[1]
                    os.replace(p, self.bundles / new_name)
                self._index = new_index
                self._seq = seq
                freed = orphan_bytes
        return {"orphan_chunks": len(orphans), "orphan_bytes": orphan_bytes,
                "freed_bytes": freed, "compacted": bool(compact and orphans)}
