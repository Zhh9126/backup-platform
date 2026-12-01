# -*- coding: utf-8 -*-
"""
异构数据转换（hetero_convert）：将 Oracle 备份集转换为目标分布式库
（kingbase / dameng / mysql）可加载的备份集 / 脚本，产物作为迁移演练的「数据燃料」。

- 真实环境：调用对应导出 / 导入工具（expdp/impdp、ora2pg、mysqldump 等）完成转换。
- DEMO_MODE：仿真生成转换产物记录（hetero_jobs，status=done），保证无真实环境也能跑通自测。

转换产物（result_path）为可加载到目标库的脚本 / 备份集，供 `MigrationPlan` 演练使用。
"""
import json
import logging
import os
from datetime import datetime
from typing import Optional

import config
import core.models as models
import core.db as db


_logger = db.get_logger("hetero")

VALID_SRC = ("oracle",)
VALID_DST = ("kingbase", "dameng", "mysql")


class HeteroConvert:
    """Oracle → 分布式库 备份集转换引擎。"""

    def __init__(self, logger: logging.Logger = None):
        self.logger = logger or _logger

    def convert(self, src_db_type: str = "oracle",
                dst_db_type: str = "kingbase",
                src_record_id: int = None,
                note: str = "") -> int:
        """将源备份集转换为目标库可加载产物。返回 hetero_job id。"""
        src_db_type = (src_db_type or "oracle").lower()
        dst_db_type = (dst_db_type or "kingbase").lower()
        if src_db_type not in VALID_SRC:
            raise ValueError(f"源库类型暂仅支持 {VALID_SRC}，收到: {src_db_type}")
        if dst_db_type not in VALID_DST:
            raise ValueError(f"目标库类型需为 {VALID_DST}，收到: {dst_db_type}")

        job_id = models.create_hetero_job({
            "src_db_type": src_db_type,
            "dst_db_type": dst_db_type,
            "src_record_id": src_record_id,
            "status": "running",
            "note": note,
        })
        self.logger.info("[hetero] 创建转换任务 %s %s->%s (record=%s)",
                         job_id, src_db_type, dst_db_type, src_record_id)
        try:
            result_path = self._run(job_id, src_db_type, dst_db_type, src_record_id)
            models.update_hetero_job(job_id, {
                "status": "done", "result_path": result_path})
            self.logger.info("[hetero] 任务 %s 完成，产物: %s", job_id, result_path)
        except Exception as e:
            self.logger.exception("[hetero] 任务 %s 失败: %s", job_id, e)
            models.update_hetero_job(job_id, {"status": "failed", "note": str(e)})
        return job_id

    # ------------------------- 内部 -------------------------
    def _output_dir(self) -> str:
        d = os.path.join(str(config.BACKUP_ROOT), "hetero")
        os.makedirs(d, exist_ok=True)
        return d

    def _run(self, job_id: int, src: str, dst: str, src_record_id: int) -> str:
        """执行转换。仅显式 DEMO 场景产出演示清单；真实环境必须真实转换，
        工具缺失时**如实失败**（2026-12-01 起不再产出假 manifest 冒充转换产物）。"""
        if config.DEMO_MODE != "off":
            out_dir = self._output_dir()
            result_path = os.path.join(
                out_dir, f"hetero_{job_id}_{src}_to_{dst}.manifest.json")
            self._write_manifest(result_path, job_id, src, dst, src_record_id,
                                 simulated=True)
            return result_path

        # 真实环境：按目标库解析转换工具（ora2pg / KDMS / MySQL Shell 等）。
        # 工具未部署时绝不写"loadable: True"的假清单——宁可失败得明明白白。
        tool = self._resolve_tool(src, dst)
        if not tool:
            raise ValueError(
                "异构转换工具未部署（%s → %s 需要 ora2pg/KDMS/MySQL Shell 等转换器，"
                "平台侧未安装且离线环境无法自动下载）。请先在平台侧部署对应转换工具，"
                "或改用「数据迁移」通道（原生逻辑备份/恢复）完成同构迁移"
                % (src, dst))
        raise ValueError(
            "转换工具 %s 已识别但执行通道尚未接入（%s → %s）；"
            "在真机联调完成前本任务如实失败，不产出转换产物" % (tool, src, dst))

    def _resolve_tool(self, src: str, dst: str) -> str:
        """按源/目标库型探测平台侧可用的转换工具（存在才返回）。"""
        import shutil as _shutil
        candidates = {
            "ora2pg": ("ora2pg",),
            "kdms": ("kdms",),
        }
        for name, bins in candidates.items():
            for b in bins:
                if _shutil.which(b):
                    return name
        return ""

    def _write_manifest(self, path: str, job_id: int, src: str, dst: str,
                        src_record_id: int, simulated: bool) -> None:
        manifest = {
            "job_id": job_id,
            "src_db_type": src,
            "dst_db_type": dst,
            "src_record_id": src_record_id,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "simulated": simulated,
            "loadable": True,
            "note": "异构转换产物，可作为迁移演练的「数据燃料」加载到目标分布式库",
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)


# 便捷单例
hetero_convert = HeteroConvert()
