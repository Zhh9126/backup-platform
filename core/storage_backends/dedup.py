# -*- coding: utf-8 -*-
"""内容寻址去重仓库存储后端（zBackup 式，2026-11-26）。

storage_targets 存储类型 "dedup"：endpoint 为仓库目录。save_file 把备份
产物切块入库（块级全局去重），get_file 按快照清单字节精确重组。

与 local 后端的差异：local 是整文件复制（相同文件也各占一份空间），
dedup 仓库跨备份集/跨任务全局去重——文件内部只变 5% 时物理只增 ~5%。
池复制（pool_chains）、分层复制（TierReplicate）、取回（fetch_back）、
保留清理均经由本接口，自动继承。
"""
import os
from pathlib import Path
from typing import Optional

from .base import StorageBackend


class DedupRepoStorageBackend(StorageBackend):
    display_name = "内容寻址去重仓库"
    tier = 1

    def _repo(self):
        from core.dedup_repo import DedupRepo
        endpoint = (self.config.get("endpoint") or "").strip()
        if not endpoint:
            raise ValueError("去重仓库需要 endpoint（仓库目录路径）")
        return DedupRepo(endpoint)

    def save_file(self, file_path: str, object_key: str = None,
                  dedup: bool = False, chunked: bool = False) -> bool:
        """切块入库（块级去重，无需整文件级前置——相同块天然 0 新增）。"""
        if not os.path.isfile(file_path):
            raise ValueError("入库文件不存在: %s" % file_path)
        repo = self._repo()
        key = object_key or os.path.basename(file_path)
        snap = repo.ingest_file(file_path, logical_name=os.path.basename(file_path))
        repo.map_key(key, snap["id"])
        self.logger.info(
            "[dedup] 入库 %s：逻辑 %d B，新块 %d B（节省 %d B）",
            key, snap["logical_bytes"], snap["new_bytes"],
            snap["logical_bytes"] - snap["new_bytes"])
        return True

    def get_file(self, object_key: str, dest_path: str = None) -> Optional[bytes]:
        repo = self._repo()
        snap_id = repo.snap_for_key(object_key)
        if not snap_id:
            return None
        if dest_path:
            repo.materialize(snap_id, dest_path)
            with open(dest_path, "rb") as f:
                return f.read()
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tmp = tf.name
        try:
            repo.materialize(snap_id, tmp)
            with open(tmp, "rb") as f:
                return f.read()
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def delete_file(self, object_key: str) -> bool:
        self._repo().delete_key(object_key)
        return True

    def file_exists(self, object_key: str) -> bool:
        return bool(self._repo().snap_for_key(object_key))

    def test_connection(self) -> tuple[bool, str]:
        try:
            endpoint = (self.config.get("endpoint") or "").strip()
            if not endpoint:
                return False, "缺少 endpoint（仓库目录路径）"
            p = Path(endpoint)
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".aidbm_probe"
            probe.write_text("ok")
            probe.unlink()
            from core.dedup_repo import DedupRepo
            stats = DedupRepo(endpoint).stats()
            return True, ("仓库可用：%d 个快照，逻辑 %d B / 物理 %d B（节省 %.1f%%）"
                          % (stats["snapshots"], stats["logical_bytes"],
                             stats["physical_bytes"], stats["saved_pct"]))
        except Exception as exc:
            return False, "仓库不可用: %s" % exc

    def get_info(self) -> dict:
        info = super().get_info()
        try:
            stats = self._repo().stats()
            info["dedup_stats"] = stats
        except Exception:
            pass
        return info
