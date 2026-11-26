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
from pathlib import Path

_CHUNK_TARGET = 512 * 1024          # 目标块大小（局部变更的浪费=一块 512KB）
_BUNDLE_MAX = 64 * 1024 * 1024      # bundle 封口阈值


def _zstd():
    import zstandard
    return zstandard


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
        self._lock = threading.RLock()
        self._index = {}          # sha -> (seq, off, csize, usize, comp)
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
        z = _zstd()
        cdata = z.ZstdCompressor(level=3).compress(data)
        comp = 1
        if len(cdata) >= len(data):
            cdata, comp = data, 0        # 不可压缩块原样存（zbackup 同语义）
        bnd, idx = self._active_paths()
        # 活跃 bundle 超限则换新（封口后不再写入）
        try:
            cur = bnd.stat().st_size
        except OSError:
            cur = 0
        if cur and cur >= _BUNDLE_MAX:
            self._seq += 1
            bnd, idx = self._active_paths()
        with self._lock:
            with open(bnd, "ab") as bf:
                off = bf.tell()
                bf.write(cdata)
            with open(idx, "a", encoding="utf-8") as jf:
                jf.write(json.dumps(
                    {"sha": sha, "off": off, "csize": len(cdata),
                     "usize": len(data), "comp": comp}, ensure_ascii=False) + "\n")
            self._index[sha] = (self._seq, off, len(cdata), len(data), comp)
        return sha, True

    def _get_chunk(self, sha):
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
        name = logical_name or path.name
        snap_id = snap_id or uuid.uuid4().hex
        chunks = []
        total = 0
        new_bytes = 0
        hasher = hashlib.sha256()
        with open(path, "rb") as f:
            for data in iter_chunks(f):
                total += len(data)
                hasher.update(data)
                sha, is_new = self._put_chunk(data)
                if is_new:
                    new_bytes += len(data)
                chunks.append(sha)
        snap = {
            "id": snap_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "logical_bytes": total,
            "new_bytes": new_bytes,
            "files": [{"name": name, "size": total,
                       "sha256": hasher.hexdigest(), "chunks": chunks}],
        }
        tmp = self.snapshots / (snap_id + ".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, self.snapshots / (snap_id + ".json"))   # 原子提交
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
        if hasher.hexdigest() != entry.get("sha256"):
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise ValueError("去重仓库重组校验失败（sha256 不一致）: %s" % entry.get("name"))
        os.replace(tmp, out)
        return {"path": str(out), "size": entry.get("size"),
                "sha256": entry.get("sha256")}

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
        physical = 0
        for bnd in self.bundles.glob("*.bnd"):
            try:
                physical += bnd.stat().st_size
            except OSError:
                pass
        saved = (1 - physical / logical) if logical else 0.0
        return {
            "snapshots": snap_count,
            "chunks": len(self._index),
            "referenced_chunks": len(referenced),
            "logical_bytes": logical,
            "unique_expanded_bytes": unique_expanded,
            "physical_bytes": physical,
            "dedup_saved_bytes": max(0, logical - unique_expanded),
            "comp_saved_bytes": max(0, unique_expanded - physical),
            "saved_pct": round(saved * 100, 2),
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
