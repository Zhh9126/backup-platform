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

    def ingest_stream(self, stream, object_key: str, snap_id: str = None,
                      resume: bool = False) -> dict:
        """**流式入库**：备份传输过程中直接切块落仓库（2026-11-27）。

        与 ``save_file`` 的差别：数据不必先落成本地完整文件。调用方把 SSH/
        管道流交进来，这里边读边 FastCDC 切块 → 压缩 → 写入 bundle，随后提交
        快照并登记 object_key。因此「备份」与「入池」是同一趟数据流，
        不再有"备份完再整文件搬运一遍"，也不占被备份主机的中间磁盘。
        """
        repo = self._repo()
        key = object_key or ("stream-%s" % os.urandom(4).hex())
        snap = repo.ingest_stream(stream, logical_name=os.path.basename(key),
                                  snap_id=snap_id, resume=resume)
        repo.map_key(key, snap["id"])
        self.logger.info(
            "[dedup] 流式入库 %s：逻辑 %d B，新块 %d B（节省 %d B，%d 块）",
            key, snap["logical_bytes"], snap["new_bytes"],
            snap["logical_bytes"] - snap["new_bytes"],
            len(snap["files"][0]["chunks"]))
        return snap

    def save_stream(self, stream, object_key: str = None) -> bool:
        """StorageBackend 通用流式接口（其它后端未实现时由上层回退）。"""
        self.ingest_stream(stream, object_key or "stream")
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

    def verify(self, deep: bool = True) -> dict:
        """仓库自检（fsck）：块可达性 / 快照引用 / 可选逐块内容哈希。"""
        return self._repo().verify(deep=deep)

    def replicate_peer(self, peer_config: dict, snap_ids: list = None) -> dict:
        """块级复制到另一个去重池：只传目标缺失块且不重压缩（zbackup 特性 10）。

        与池复制（pool_chains，按备份产物整份 save_file）的分工：
        池复制面向「新备份落多池」，本方法面向「存量仓库补建/异地仓库追平」。
        """
        endpoint = ((peer_config or {}).get("endpoint") or "").strip()
        if not endpoint:
            raise ValueError("目标去重池缺少 endpoint（仓库目录）")
        src = self._repo()
        res = src.replicate_to(endpoint, snap_ids=snap_ids)
        self.logger.info(
            "[dedup] 块级复制 → %s：快照 %d，块 %d 传 %d 跳过 %d，传输 %.1f KB",
            endpoint, res["snapshots"], res["chunks_total"],
            res["chunks_transferred"], res["chunks_skipped"],
            res["bytes_transferred"] / 1024.0)
        return res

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
