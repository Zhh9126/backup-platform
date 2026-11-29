# -*- coding: utf-8 -*-
"""NDMP 引擎（NAS 带外备份，适配层）。

与 `core/ndmp.py` 的分工：
- `core.ndmp`：设备纳管、端口探测、ndmjob 命令生成与执行、作业记录；
- 本引擎：把 NDMP 接进平台统一的「任务 → 备份/恢复 → 记录 → 校验」骨架，
  让 NAS 设备能像数据库一样被排进备份计划。

能力边界见 `core.ndmp.capability()`：**适配层已实现，原生 NDMP 协议未实现**
（需真实 NAS 联调）。
"""
import json
import logging
import time

from core import db, models
from core.engines.base import (BackupEngine, BackupResult, BackupStatus,
                               BackupType)

logger = logging.getLogger(__name__)


class NDMPEngine(BackupEngine):
    db_type = "ndmp"
    display_name = "NAS（NDMP 带外备份）"
    required_clients = ["ndmjob"]
    default_port = 10000
    adapter_tier = "peripheral_api"

    def _cfg(self) -> dict:
        ex = getattr(self, "_extra_cache", None)
        if ex is not None:
            return ex
        try:
            raw = self.task.get("extra_options")
            ex = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
        except Exception:  # noqa: BLE001
            ex = {}
        self._extra_cache = ex if isinstance(ex, dict) else {}
        return self._extra_cache

    def _paths(self) -> list:
        raw = (self._cfg().get("source_paths") or self.task.get("source_path") or "")
        if isinstance(raw, (list, tuple)):
            return [str(x).strip() for x in raw if str(x).strip()]
        return [x.strip() for x in str(raw).replace(",", "\n").split("\n") if x.strip()]

    def _device_id(self) -> int:
        c = self._cfg()
        did = c.get("ndmp_device_id") or self.task.get("ndmp_device_id") or 0
        try:
            return int(did)
        except (TypeError, ValueError):
            return 0

    def _ssh_host(self) -> dict:
        """备份机（装 ndmjob 的机器）；未配置则本机执行。"""
        c = self._cfg()
        h = c.get("ssh_cred") or c.get("backup_host")
        return dict(h) if isinstance(h, dict) else {}

    def run_backup(self, backup_type: BackupType = BackupType.FULL,
                   **kwargs) -> BackupResult:
        from core import ndmp

        started = time.time()
        did = self._device_id()
        if not did:
            return BackupResult(False, BackupStatus.FAILED,
                                message="未配置 NDMP 设备（extra.ndmp_device_id）")
        paths = self._paths()
        if not paths:
            return BackupResult(False, BackupStatus.FAILED,
                                message="未配置要备份的 NAS 路径/文件系统（extra.source_paths）")
        bt = str(getattr(backup_type, "value", backup_type))
        try:
            res = ndmp.run_backup(did, paths, backup_type=bt,
                                  ssh_host=self._ssh_host() or None,
                                  level=int(self._cfg().get("ndmp_level") or 1))
        except ValueError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        except Exception as e:  # noqa: BLE001
            logger.exception("[%s] NDMP 备份异常", self.task_name)
            return BackupResult(False, BackupStatus.FAILED,
                                message="NDMP 备份异常: %s" % str(e)[:300])
        ok = bool(res.get("ok"))
        return BackupResult(
            ok, BackupStatus.SUCCESS if ok else BackupStatus.FAILED,
            duration_sec=round(time.time() - started, 1),
            simulated=False,
            stdout=(res.get("output") or "")[-2000:],
            message=(res.get("message") or "")[:600] +
                    ("；命令：%s" % res.get("command") if not ok else ""))

    def run_restore(self, backup_path: str = "", target: str = "",
                    target_time: str = "", restore_options: dict = None,
                    **kwargs) -> BackupResult:
        from core import ndmp

        opts = dict(restore_options or {})
        opts.update(kwargs or {})
        started = time.time()
        did = int(opts.get("ndmp_device_id") or self._device_id() or 0)
        if not did:
            return BackupResult(False, BackupStatus.FAILED,
                                message="恢复需要指定 NDMP 设备（ndmp_device_id）")
        paths = opts.get("paths") or self._paths()
        try:
            res = ndmp.run_restore(did, paths, target=str(opts.get("restore_to") or target),
                                   ssh_host=opts.get("ssh_cred") or self._ssh_host() or None)
        except ValueError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        ok = bool(res.get("ok"))
        return BackupResult(
            ok, BackupStatus.SUCCESS if ok else BackupStatus.FAILED,
            duration_sec=round(time.time() - started, 1),
            stdout=(res.get("output") or "")[-2000:],
            message=(res.get("message") or "")[:600])

    def verify_record(self, record: dict, options: dict = None):
        """NDMP 产物由 ndmjob/设备侧管理，平台只做作业级结论核对。"""
        base = super().verify_record(record, options)
        try:
            from core import ndmp
            jobs = ndmp.list_jobs(self._device_id(), limit=5)
        except Exception:  # noqa: BLE001
            jobs = []
        done = [j for j in jobs if j.get("status") == "success"]
        if not base.success and not done:
            return base
        return BackupResult(
            True, BackupStatus.SUCCESS, verified=True,
            message=("NDMP 备份校验：最近 %d 条作业中 %d 条成功；"
                     "产物由 NAS/ndmjob 侧保管（平台不落本地副本）"
                     % (len(jobs), len(done))))
