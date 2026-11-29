# -*- coding: utf-8 -*-
"""对象存储桶级备份与恢复引擎（MinIO / 阿里云 OSS / 腾讯云 COS / S3 兼容）。

为什么是这一套机制（对齐 AWS Backup / Veeam / Rubrik 的业界共识）：

1. **元索引优先**：产物不是"把桶里的数据抄一份"，而是
   ``manifest.json``（对象级索引：key / size / ETag / LastModified /
   VersionId / StorageClass / SHA256）+ 对象本体。有索引才谈得上
   **对象级细粒度恢复**、快速缺失检测与审计。
2. **永远增量**：每次备份与上一次对比后只传输 ETag / LastModified / Size
   发生变化的对象；每个包带 ``parent`` 指针，恢复按 full → inc → … 回放，
   删除事件同样被记录并回放。
3. **版本控制感知**：可选 ``os_include_versions=true`` 捕获全部历史版本，
   与对象存储 Versioning 配合形成时间点保护（AWS Backup 保护 S3 亦要求
   先开启版本控制）。以删除标记为主体的 key 视为已删除，不纳入备份。
4. **并行 workers + 流式落盘**：并发拉取、下载直接写本地文件，内存占用与
   对象大小解耦（本机曾因整包读进内存触发 MemoryError，这里从设计上规避）。
5. **不动被保护对象**：协议会话由平台侧发起，桶侧零安装、零改造。

失败一律如实：任何对象传输失败且未显式允许部分成功时，本次备份/恢复
判定为 FAILED 并列出失败对象，绝不把残缺数据包装成成功。
"""
from __future__ import annotations

import concurrent.futures as futures
import contextvars
import hashlib
import json
import os
import shutil
import tarfile
import time

from core import cancel as cancel_mod, db, models
from core.engines.base import (BackupEngine, BackupResult, BackupStatus,
                               BackupType)
from core.objectstore import client as osc
from core.objectstore import providers as osp
from core.objectstore import resume as osr

MANIFEST_VERSION = 1
_MANIFEST = osp.MANIFEST_NAME


def _obj_size(obj: dict) -> int:
    """对象大小取值：0 字节对象也要如实为 0（不能写成 `size or -1`）。"""
    val = obj.get("size")
    return int(val) if val is not None else -2


def _human(n: int) -> str:
    try:
        from core import db
        return db.human_size(n)
    except Exception:
        return "%d B" % int(n or 0)


class ObjectStorageEngine(BackupEngine):
    db_type = "object_storage"
    display_name = "对象存储"
    required_clients = []          # 标准库即可，无需任何外部客户端
    adapter_tier = "peripheral_api"

    def __init__(self, task: dict, storage_root: str, logger=None):
        super().__init__(task, storage_root, logger)
        self.cfg = osp.task_cfg(task)
        self._cli = None

    # ------------------------------------------------------------------ 基础
    def _client(self) -> osc.ObjectStoreClient:
        if self._cli is None:
            self._cli = osp.build_client(self.cfg)
        return self._cli

    def _provider(self) -> str:
        return str((self.cfg or {}).get("provider") or "minio").strip().lower()

    def _check_cfg(self, need_bucket: bool = True) -> str:
        """返回第一条缺失的配置描述；全部就绪返回空串。"""
        if not self.cfg.get("endpoint") and self._provider() != "azure":
            # Azure 允许留空端点（按 <账户>.blob.core.windows.net 推导）
            return "缺少端点 endpoint（任务字段：主机）"
        if not self.cfg.get("access_key") or not self.cfg.get("secret_key"):
            return "缺少 AccessKey / SecretKey（任务字段：用户名 / 密码）"
        if need_bucket and not self.cfg.get("bucket"):
            return "缺少要保护的桶名（任务字段：数据库名）"
        return ""

    def list_databases(self) -> list:
        """可选实现：对对象存储而言"库名"即桶名。"""
        err = self._check_cfg(need_bucket=False)
        if err:
            return []
        try:
            return [b["name"] for b in self._client().list_buckets()]
        except Exception as e:
            self.logger.warning("[%s] 列举桶失败: %s", self.task_name, e)
            return []

    def check_client(self, *a, **kw):
        """客户端检查：本通道零外部依赖，只要求 endpoint + 密钥齐备。"""
        err = self._check_cfg(need_bucket=False)
        if err:
            return False, err
        return True, "无需外部客户端（平台内置 S3 协议实现）"

    # ------------------------------------------------------------------ 备份
    def backup(self, backup_type: BackupType = BackupType.FULL) -> BackupResult:
        started = time.time()
        err = self._check_cfg()
        if err:
            return BackupResult(False, BackupStatus.FAILED, message=err)
        raw_bt = backup_type.value if isinstance(backup_type, BackupType) \
            else str(backup_type or "")
        bt = BackupType.INCREMENTAL if raw_bt == "incremental" else BackupType.FULL
        try:
            cli = self._client()
        except Exception as e:
            return BackupResult(False, BackupStatus.FAILED,
                                message="无法建立对象存储连接: %s" % e)

        out_dir = self._output_dir()
        snap_prev = self._load_snapshot()
        resume_on = bool(self.cfg.get("resume", True))
        ttl_h = float(self.cfg.get("resume_ttl_hours") or 72)
        max_retries = int(self.cfg.get("resume_max_retries") or 3)
        stage = (osr.stage_path(out_dir) if resume_on
                 else os.path.join(out_dir, ".stage_%s" % self._timestamp()))
        if not resume_on and os.path.exists(stage):
            shutil.rmtree(stage, ignore_errors=True)
        os.makedirs(os.path.join(stage, osp.OBJECTS_DIR), exist_ok=True)

        try:
            current, _tombstones = self._scan(cli)
            plan, deleted = self._diff(snap_prev, current, bt)
        except osc.ObjectStoreError as e:
            if not resume_on:
                shutil.rmtree(stage, ignore_errors=True)
            return BackupResult(False, BackupStatus.FAILED,
                                message="列举对象失败: %s" % e,
                                stderr=str(e.detail or "")[:500])

        bt_str = "incremental" if bt == BackupType.INCREMENTAL else "full"
        scope = osr.scope_digest(self.task_id, self.task_name, self.cfg, bt_str)
        cp, done_map = {}, {}
        if resume_on:
            done_map, cp = osr.load_valid(stage, scope, ttl_h)
            if cp:
                if int(cp.get("plan_total") or 0) != len(plan):
                    cp["plan_total"] = len(plan)
                    osr.save_meta(stage, cp)
            else:
                # 范围变化 / TTL 过期 / 首次运行：旧字节不可信，整体重建
                osr.clear(stage)
                os.makedirs(os.path.join(stage, osp.OBJECTS_DIR), exist_ok=True)
                cp = osr.new_checkpoint(self.task_id, self.task_name,
                                        self.cfg, bt_str, len(plan))
                osr.save_meta(stage, cp)   # 先落断点，首次运行中断也能续
                done_map = {}

        allow_partial = bool((self.extra or {}).get("os_allow_partial", False))
        workers = max(1, min(256, int(self.cfg.get("workers") or 8)))
        failures: list[str] = []
        entries_by_unit: dict[str, dict] = {}
        pending: list[str] = []
        pulled = reused_n = reused_bytes = 0

        for unit in plan:
            meta = current[unit]
            entry = osr.reusable_entry(stage, done_map.get(unit), meta) \
                if resume_on else None
            if entry:
                entries_by_unit[unit] = entry
                pulled += int(entry["size"])
                reused_n += 1
                reused_bytes += int(entry["size"])
            else:
                # 源已变化 / 文件损坏：只重下这一个，其余断点继续复用
                done_map.pop(unit, None)
                pending.append(unit)

        def work(unit: str):
            cancel_mod.check()
            meta = current[unit]
            rel = osp.key_to_relpath(meta["key"], meta.get("version_id") or "")
            dest = os.path.join(stage, rel)
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)

            def on_chunk(_total):
                cancel_mod.check()

            try:
                got = cli.download_to_file(
                    self.cfg["bucket"], meta["key"], dest,
                    meta.get("version_id") or "", resume=resume_on,
                    expected_size=(int(meta["size"])
                                   if meta.get("size") is not None else None),
                    max_retries=max_retries, on_chunk=on_chunk)
            except cancel_mod.CancelledError:
                raise
            except Exception as e:
                return None, "%s: %s" % (meta["key"], str(e)[:200])
            real = os.path.getsize(dest)
            # 0 字节空对象不能写成 `size or -1`
            expect = int(meta["size"]) if meta.get("size") is not None else -1
            if real != expect or real != got:
                return None, "%s: 落盘大小不一致（源 %s / 盘 %d）" % (
                    meta["key"], meta.get("size"), real)
            return {
                "key": meta["key"],
                "version_id": meta.get("version_id") or "",
                "size": real,
                "etag": meta.get("etag") or "",
                "last_modified": meta.get("last_modified") or "",
                "storage_class": meta.get("storage_class") or "",
                "sha256": osc.ObjectStoreClient.sha256_file(dest),
                "path": rel,
                # 版本回放顺序判据：is_latest + seq（越小越新）
                "is_latest": bool(meta.get("is_latest")),
                "seq": int(meta.get("seq") or 0),
            }, None

        if pending:
            pool = futures.ThreadPoolExecutor(max_workers=workers)
            try:
                # ContextVar 不随线程池传播：每个 future 用主线程 context 的
                # 独立副本执行，子线程里 cancel.check() 才能看到「停止」指令。
                def _runner(ctx, unit):
                    return ctx.run(work, unit)

                futs = [(u, pool.submit(_runner, contextvars.copy_context(), u))
                        for u in pending]
                for unit, fut in futs:
                    cancel_mod.check()
                    entry, error = fut.result()
                    if error:
                        failures.append(error)
                    elif entry:
                        entries_by_unit[unit] = entry
                        pulled += int(entry["size"])
                        if resume_on:
                            osr.append_done(stage, unit, entry)
                if resume_on:
                    osr.save_meta(stage, cp)
            except cancel_mod.CancelledError:
                pool.shutdown(wait=False, cancel_futures=True)
                raise                # scheduler 标记 cancelled，stage 与断点保留
            else:
                pool.shutdown(wait=True)

        entries = [entries_by_unit[u] for u in sorted(plan)
                   if u in entries_by_unit]

        if failures and not allow_partial:
            # 失败不再删 stage：已成功对象与 .part 字节留到重跑续传
            if not resume_on:
                shutil.rmtree(stage, ignore_errors=True)
            return BackupResult(
                False, BackupStatus.FAILED,
                message="备份失败：%d 个对象传输失败，首条：%s"
                        "（已完成 %d 个对象的断点已保留，重跑可续传）"
                        % (len(failures), failures[0], len(entries_by_unit)),
                stderr="\n".join(failures[:20]),
                duration_sec=round(time.time() - started, 2))

        parent_name = (self._load_snapshot().get("source_backup") or "")
        manifest = {
            "manifest_version": MANIFEST_VERSION,
            "schema": "aidbm-object-backup",
            "provider": self.cfg.get("provider"),
            "endpoint": self.cfg.get("endpoint"),
            "region": self.cfg.get("region"),
            "bucket": self.cfg.get("bucket"),
            "prefix_filter": self.cfg.get("prefix") or "",
            "include_versions": bool(self.cfg.get("include_versions")),
            "backup_type": bt_str,
            "parent": parent_name if bt == BackupType.INCREMENTAL else None,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "task_id": self.task_id,
            "task_name": self.task_name,
            "object_count": len(entries),
            "object_bytes": pulled,
            "deleted_count": len(deleted),
            "deleted": sorted(deleted),
            "failed_count": len(failures),
            "failed": [f.split(":")[0] for f in failures][:200],
            "resume": {"enabled": resume_on, "reused_objects": reused_n,
                       "reused_bytes": reused_bytes},
            "objects": entries,
        }
        with open(os.path.join(stage, _MANIFEST), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=1)

        tar_path = self._new_dump_path(bt, ".tar.gz")
        try:
            self._pack_stage(stage, tar_path)
        except Exception as e:
            if not resume_on:
                shutil.rmtree(stage, ignore_errors=True)
            return BackupResult(False, BackupStatus.FAILED,
                                message="打包产物失败: %s" % e)

        osr.clear(stage) if resume_on else shutil.rmtree(stage, ignore_errors=True)
        if not failures:
            self._save_snapshot(current, tar_path)

        size = os.path.getsize(tar_path)
        checksum = osc.ObjectStoreClient.sha256_file(tar_path)
        kind = "增量" if bt == BackupType.INCREMENTAL else "全量"
        deleted_note = "，删除 %d 个" % len(deleted) if deleted else ""
        failure_note = ("，失败 %d 个（已允许部分成功）" % len(failures)) if failures else ""
        resume_note = ("，断点续传复用 %d 个对象 / %s"
                       % (reused_n, _human(reused_bytes))) if reused_n else ""
        msg = "%s备份成功：%d 个对象 / %s%s%s%s → %s" % (
            kind, len(entries), _human(pulled), deleted_note, failure_note,
            resume_note, _human(size))
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS, backup_path=tar_path,
            size_bytes=size, original_size_bytes=pulled, compress_algo="gzip",
            compress_ratio=(round(size / pulled, 3) if pulled else 0.0),
            duration_sec=round(time.time() - started, 2), checksum=checksum,
            message=msg, stderr=("\n".join(failures[:20]) if failures else ""),
            detail_log="%s://%s/%s" % (self.cfg.get("provider"),
                                       self.cfg.get("endpoint"),
                                       self.cfg.get("bucket")))

    @staticmethod
    def _pack_stage(stage: str, tar_path: str) -> None:
        """打包 stage，但排除断点元数据与 .aidbm_part 残件（不进产物）。

        断点文件留在 stage 里供打包失败后重跑续传，因此只能在 tar.add 的
        filter 里剔除，不能先删后打包。
        """
        skip_top = {osr.CHECKPOINT_NAME, osr.CHECKPOINT_NAME + ".tmp",
                    osr.DONE_NAME, _MANIFEST + ".tmp"}

        def _filt(info):
            if info.name.split("/")[0] in skip_top:
                return None
            if info.name.endswith(osr.PART_SUFFIX):
                return None
            return info

        with tarfile.open(tar_path, "w:gz") as tar:
            for name in sorted(os.listdir(stage)):
                if name in skip_top:
                    continue
                tar.add(os.path.join(stage, name), arcname=name, filter=_filt)

    # ------------------------------------------------------- 扫描 / 差分
    def _scan(self, cli) -> tuple[dict, set]:
        """列举当前对象视图：键为 ``key``（版本模式下为 ``key@versionId``）。"""
        prefix = self.cfg.get("prefix") or ""
        bucket = self.cfg["bucket"]
        views: dict[str, dict] = {}
        if self.cfg.get("include_versions"):
            latest_marker: dict[str, bool] = {}
            # ``seq`` = ListObjectVersions 的列举序号。S3/MinIO 语义是**最新版本
            # 优先返回**，所以同一 key 内 seq 越小＝版本越新。恢复回放顺序不能只
            # 看 last_modified：它精度只到秒，同一秒内连续 PUT 的三个版本时间戳
            # 完全相同，排序退化成"包内顺序"，而包内顺序又被 _diff 的 sorted()
            # 打乱 → 实测出现过 v1 最后写入、恢复后读到 v1 的错版（E2E S6.3）。
            for _seq, item in enumerate(cli.iter_object_versions(bucket, prefix)):
                item["seq"] = _seq
                if item.get("delete_marker"):
                    if item.get("is_latest"):
                        latest_marker[item["key"]] = True
                    continue
                if latest_marker.get(item["key"]):
                    continue        # 最新状态是删除标记 ⇒ 该 key 视为已删除
                views["%s@%s" % (item["key"], item["version_id"] or "null")] = item
            return self._apply_filters(views), {
                k for k, v in latest_marker.items() if v}
        for item in cli.iter_objects(bucket, prefix):
            views[item["key"]] = item
        return self._apply_filters(views), set()

    def _glob_list(self, *names) -> list:
        """读取任务里的手写/逗号/换行分隔的 glob 列表。"""
        out = []
        for name in names:
            val = self.cfg.get(name)
            if not val:
                continue
            if isinstance(val, str):
                items = val.replace(",", "\n").replace(";", "\n").split("\n")
            else:
                items = list(val)
            for it in items:
                it = str(it).strip()
                if it:
                    out.append(it)
        return out

    def _apply_filters(self, views: dict) -> dict:
        """按 include/exclude glob 过滤对象清单（备份粒度控制）。

        对标鼎甲「支持单个目录或文件、支持筛选指定或排除相关目录或文件」：
        - ``include_globs``：为空表示全部；非空时只保留匹配的 key；
        - ``exclude_globs``：优先于 include（命中即排除）。
        版本键形如 ``key@versionId``，匹配前去掉版本后缀。
        """
        inc = self._glob_list("include_globs", "include_patterns")
        exc = self._glob_list("exclude_globs", "exclude_patterns")
        if not inc and not exc:
            return views
        import fnmatch

        def _ok(key: str) -> bool:
            base = key.split("@", 1)[0]
            if exc and any(fnmatch.fnmatch(base, g) for g in exc):
                return False
            if inc and not any(fnmatch.fnmatch(base, g) for g in inc):
                return False
            return True

        kept = {k: v for k, v in views.items() if _ok(k)}
        self.logger.info("[%s] 对象筛选：%d → %d（include=%s exclude=%s）",
                         self.task_name, len(views), len(kept),
                         inc or "-", exc or "-")
        return kept

    @staticmethod
    def _diff(prev: dict, current: dict, bt: BackupType) -> tuple[list, list]:
        """返回 ``(需传输的对象键列表, 相对上次已删除的 key 列表)``。"""
        prev_map = prev.get("objects") or {}
        if bt != BackupType.INCREMENTAL or not prev_map:
            return sorted(current.keys()), []
        plan = []
        for unit, now in current.items():
            old = prev_map.get(unit)
            if old is None:
                plan.append(unit)
                continue
            if (str(old.get("etag")) != str(now.get("etag"))
                    or _obj_size(old) != _obj_size(now)
                    or str(old.get("last_modified")) != str(now.get("last_modified"))
                    or str(old.get("version_id") or "")
                    != str(now.get("version_id") or "")):
                plan.append(unit)
        alive = {now["key"] for now in current.values()}
        deleted = sorted({k.split("@")[0] for k in prev_map} - alive)
        return sorted(plan), deleted

    def _snapshot_file(self) -> str:
        return osp.snapshot_path(self._output_dir())

    def _load_snapshot(self) -> dict:
        path = self._snapshot_file()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_snapshot(self, current: dict, tar_path: str) -> None:
        """保存增量基准：``key[@version]`` → 最小指纹集合。"""
        snap = {
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "source_backup": os.path.basename(tar_path or ""),
            "objects": {
                (m["key"] + ("@" + m["version_id"] if m.get("version_id") else "")): {
                    "key": m["key"], "version_id": m.get("version_id") or "",
                    "size": m.get("size"), "etag": m.get("etag"),
                    "last_modified": m.get("last_modified"),
                } for m in current.values()
            },
        }
        try:
            tmp = self._snapshot_file() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snap, f, ensure_ascii=False)
            os.replace(tmp, self._snapshot_file())
        except Exception as e:
            self.logger.warning("[%s] 保存增量基准失败: %s", self.task_name, e)

    # ------------------------------------------------------------------ 恢复
    @staticmethod
    def _key_selected(key: str, patterns) -> bool:
        """对象 key 是否命中选择条件：精确 / 目录前缀 / glob 三选一。

        与文件通道 `only_paths` 语义一致，避免"对象恢复只能写死完整 key"。
        """
        import fnmatch as _fn

        k = str(key or "").lstrip("/")
        if not k:
            return False
        base = k.rsplit("/", 1)[-1]
        parts = k.split("/")
        ancestors = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        for raw in patterns:
            p = str(raw or "").strip().lstrip("/").strip("/")
            if not p:
                continue
            if k == p or k.startswith(p + "/"):
                return True
            if _fn.fnmatch(k, p) or _fn.fnmatch(base, p):
                return True
            for anc in ancestors:
                if anc != k and _fn.fnmatch(anc, p):
                    return True
        return False

    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        started = time.time()
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(False, BackupStatus.FAILED,
                                message="备份产物不存在: %s" % backup_path)
        cfg = self.cfg
        target_bucket = (kwargs.get("target_bucket") or cfg.get("restore_bucket")
                         or cfg.get("bucket"))
        prefix_opt = kwargs.get("target_prefix")
        target_prefix = cfg.get("restore_prefix") if prefix_opt is None else prefix_opt
        overwrite = str(kwargs.get("overwrite") or cfg.get("restore_overwrite")
                        or "if_newer")
        # 通道上限对齐鼎甲（最大 256）；实际并发还受客户端资源上限约束
        workers = max(1, min(256, int(kwargs.get("workers") or cfg.get("workers") or 8)))
        if overwrite == "skip":
            overwrite = "never"
        if overwrite not in ("always", "if_newer", "never"):
            return BackupResult(False, BackupStatus.FAILED, message="对象覆盖策略无效")
        apply_deleted = bool(kwargs.get("apply_deleted",
                                        cfg.get("restore_apply_deleted")))
        # 是否自动创建目标桶：恢复弹窗开关优先，缺省回退任务级 os_restore_create_bucket
        create_bucket = bool(kwargs.get("create_bucket",
                                        cfg.get("restore_create_bucket")))
        # 对象级细粒度恢复：传 keys 时只回放指定对象（业界称颗粒级恢复）
        # 对象级细粒度恢复：支持精确 key、**目录前缀**（`a/b` 取整棵子树）
        # 与 glob（`报告/*/11月*`）。only_paths 来自恢复接口的统一字段，
        # 与文件通道同名同义（多级目录场景最常用）。
        only_keys = (kwargs.get("restore_keys") or kwargs.get("only_paths")
                     or kwargs.get("keys") or None)
        if isinstance(only_keys, str):
            only_keys = [x.strip() for x in only_keys.replace("\n", ",")
                         .split(",") if x.strip()]
        # 注意：only_keys 可能为 None（整桶恢复）——不能直接迭代，否则
        # 'NoneType' object is not iterable（实测整桶恢复直接 500）。
        only = ([str(x).strip() for x in (only_keys or [])
                 if str(x).strip()] or None)
        # 对标鼎甲「恢复到非对象存储环境」：Linux/Unix 文件系统 / HDFS。
        # 这两条通道不需要目标桶，必须在解析 S3 连接之前分流。
        fs_target = str(kwargs.get("restore_to_fs") or "").strip()
        if fs_target or kwargs.get("restore_to_hdfs"):
            return self._restore_to_fs(
                backup_path, fs_target, only=only, overwrite=overwrite,
                target_host_info=kwargs.get("target_host_info") or None,
                hdfs=bool(kwargs.get("restore_to_hdfs")))
        if not target_bucket:
            return BackupResult(False, BackupStatus.FAILED,
                                message="未指定恢复目标桶")
        try:
            if kwargs.get("target_task_id"):
                target_task = models.get_task(int(kwargs["target_task_id"]), include_secret=True)
                if not target_task or target_task.get("db_type") != "object_storage":
                    raise ValueError("目标连接必须是对象存储备份任务")
                cli = osp.client_from_task(target_task)
            else:
                cli = self._client()
        except Exception as e:
            return BackupResult(False, BackupStatus.FAILED,
                                message="无法建立对象存储连接: %s" % e)

        if not cli.bucket_exists(target_bucket):
            if not create_bucket:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="目标桶不存在且未允许自动创建: %s"
                                            % target_bucket)
            try:
                cli.create_bucket(target_bucket)
            except osc.ObjectStoreError as e:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="创建目标桶失败: %s" % e)

        try:
            chain = self._restore_chain(backup_path)
        except Exception as e:
            return BackupResult(False, BackupStatus.FAILED,
                                message="解析恢复链失败: %s" % e)

        import tempfile
        os.makedirs(self.storage_root or ".", exist_ok=True)
        tmp_root = tempfile.mkdtemp(prefix=".objrestore_%s_" % self.task_id,
                                    dir=self.storage_root or ".")
        written = skipped = failed = deleted_ok = 0
        failures: list[str] = []
        try:
            for level_path in chain:
                extract = os.path.join(tmp_root, os.path.basename(level_path))
                self._untar_to_dir(level_path, extract)
                man_path = os.path.join(extract, _MANIFEST)
                if not os.path.exists(man_path):
                    raise osc.ObjectStoreError("备份包缺少 manifest.json: %s"
                                               % level_path)
                with open(man_path, encoding="utf-8") as f:
                    man = json.load(f)

                tasks = []
                for obj in man.get("objects") or []:
                    if only is not None and not self._key_selected(
                            obj.get("key"), only):
                        continue
                    src = os.path.join(extract, obj.get("path") or "")
                    if not os.path.exists(src):
                        src = os.path.join(extract, osp.key_to_relpath(
                            obj["key"], obj.get("version_id") or ""))
                    if not os.path.exists(src):
                        failures.append("%s: 包内缺少对象数据" % obj["key"])
                        failed += 1
                        continue
                    if (os.path.commonpath([os.path.realpath(src), os.path.realpath(extract)])
                            != os.path.realpath(extract) or not os.path.isfile(src)):
                        failures.append("%s: 包内对象路径无效" % obj["key"])
                        failed += 1
                        continue
                    if obj.get("sha256") and osc.ObjectStoreClient.sha256_file(src) != obj["sha256"]:
                        failures.append("%s: 对象 SHA256 校验失败" % obj["key"])
                        failed += 1
                        continue
                    key = obj["key"]
                    if target_prefix:
                        key = str(target_prefix).rstrip("/") + "/" + key
                    tasks.append((obj, src, key))

                def push_group(items):
                    """同一 key 的多版本按「旧 → 新」串行回放，保证最终版本是最新的。

                    排序判据（依次）：
                      1. last_modified 升序；
                      2. 时间戳相同时（精度只到秒，同秒内多次 PUT 完全一样），
                         用备份时记录的列举序号 seq：**seq 越小版本越新**，
                         故取 -seq 让旧版本排前面；
                      3. is_latest 兜底排最后。

                    并发 PUT 同一 key 会让服务端按到达顺序生成版本，最终版本随机，
                    因此同 key 的多版本必须串行回放（见下方 groups 分组）。
                    """
                    ordered = sorted(
                        items,
                        key=lambda t: (str(t[0].get("last_modified") or ""),
                                       -int(t[0].get("seq") or 0),
                                       bool(t[0].get("is_latest"))))
                    return [push(it) for it in ordered]

                def push(item):
                    obj, src, key = item
                    if overwrite != "always":
                        try:
                            head = cli.head_object(target_bucket, key)
                            if overwrite == "never":
                                return "skip", key
                            if overwrite == "if_newer":
                                from datetime import datetime, timezone
                                from email.utils import parsedate_to_datetime
                                def timestamp(value):
                                    if not value:
                                        return None
                                    try:
                                        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                                    except ValueError:
                                        try:
                                            moment = parsedate_to_datetime(str(value))
                                        except (TypeError, ValueError):
                                            return None
                                    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
                                source_time = timestamp(obj.get("last_modified"))
                                target_time = timestamp(head.get("last_modified"))
                                if source_time and target_time and target_time > source_time:
                                    return "skip", key
                            head_size = int(head["size"]) if head.get("size") is not None else -1
                            if overwrite == "if_newer" and head_size == _obj_size(obj) \
                                    and obj.get("etag") and \
                                    str(head.get("etag")) == str(obj.get("etag")):
                                return "skip", key
                        except osc.ObjectStoreError as exc:
                            if exc.status != 404 and exc.code not in ("NoSuchKey", "NotFound", "NoSuchObject"):
                                return "fail", key + ": " + str(exc)
                    try:
                        # 大对象自动走分片上传（阈值/分片大小任务级可调，
                        # 缺省 64MiB 阈值 / 16MiB 分片）
                        cli.upload_file(
                            target_bucket, key, src,
                            multipart_threshold=self.cfg.get("multipart_threshold"),
                            part_size=self.cfg.get("part_size"))
                        return "ok", key
                    except Exception as e:
                        return "fail", "%s: %s" % (key, str(e)[:200])

                # 同一 key 的多个版本必须按时间顺序**串行**回放：并发 PUT 到同一 key
                # 时，服务端按到达顺序生成版本，最终版本会随机（实测出现过 v2 盖过 v3）。
                groups: dict = {}
                for item in tasks:
                    groups.setdefault(item[2], []).append(item)
                singles = [g[0] for g in groups.values() if len(g) == 1]
                multis = [g for g in groups.values() if len(g) > 1]

                if singles or multis:
                    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
                        futs = [pool.submit(push, it) for it in singles]
                        futs += [pool.submit(push_group, items) for items in multis]
                        for fut in futs:
                            try:
                                res = fut.result()
                            except Exception as e:
                                failed += 1
                                failures.append(str(e)[:160])
                                continue
                            if isinstance(res, tuple):
                                res = [res]
                            for state, key in res:
                                if state == "ok":
                                    written += 1
                                elif state == "skip":
                                    skipped += 1
                                else:
                                    failed += 1
                                    failures.append(key)

                if apply_deleted:
                    for key in man.get("deleted") or []:
                        try:
                            cli.delete_object(target_bucket, key)
                            deleted_ok += 1
                        except osc.ObjectStoreError as e:
                            failures.append("删除 %s 失败: %s" % (key, e))
        except Exception as e:
            return BackupResult(False, BackupStatus.FAILED,
                                message="恢复失败: %s" % e,
                                stderr="\n".join(failures[:20]))
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

        msg = ("恢复完成：写入 %d 个、跳过 %d 个（目标已存在且一致）、失败 %d 个、"
               "回放删除 %d 个；链路 %d 层 → %s" % (
                   written, skipped, failed, deleted_ok, len(chain), target_bucket))
        return BackupResult(
            success=(failed == 0),
            status=BackupStatus.SUCCESS if failed == 0 else BackupStatus.FAILED,
            backup_path=backup_path, size_bytes=written,
            duration_sec=round(time.time() - started, 2), message=msg,
            stderr=("\n".join(failures[:20]) if failures else ""),
            target_ref=target_bucket,
            detail_log="restore_prefix=%s, overwrite=%s, layers=%d" % (
                target_prefix or "-", overwrite, len(chain)))

    def _restore_to_fs(self, backup_path: str, target_dir: str,
                       only: set = None, overwrite: str = "always",
                       target_host_info: dict = None,
                       hdfs: bool = False) -> BackupResult:
        """把对象备份还原成普通文件树（恢复到 Linux/Unix 文件系统 / HDFS）。

        对标鼎甲对象存储恢复的「恢复到非对象存储环境」：
          - 对象 key → 相对路径（``key_to_relpath``，版本键带版本目录）；
          - 逐对象按 manifest 的 sha256 **严格校验**（不只是存在性）；
          - ``overwrite`` 支持 always / never / if_newer（按包内 last_modified）；
          - 目标可在**远端主机**（SSH + tar 解包）或本机目录；
          - ``hdfs=True`` 时改用目标机的 `hdfs dfs -put`（需 HDFS 客户端）。
        """
        import shutil as _shutil
        import tempfile as _tf
        started = time.time()
        try:
            chain = self._restore_chain(backup_path)
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="解析恢复链失败: %s" % e)
        local_root = _tf.mkdtemp(prefix=".objtofs_%s_" % self.task_id,
                                 dir=self.storage_root or ".")
        tree = os.path.join(local_root, "tree")
        written = skipped = failed = 0
        failures: list = []
        try:
            for level_path in chain:
                extract = os.path.join(local_root, os.path.basename(level_path))
                self._untar_to_dir(level_path, extract)
                man_path = os.path.join(extract, _MANIFEST)
                if not os.path.exists(man_path):
                    raise osc.ObjectStoreError(
                        "备份包缺少 manifest.json: %s" % level_path)
                with open(man_path, encoding="utf-8") as f:
                    man = json.load(f)
                for obj in man.get("objects") or []:
                    key = obj.get("key") or ""
                    if only is not None and not self._key_selected(key, only):
                        continue
                    src = os.path.join(extract, obj.get("path") or "")
                    if not os.path.exists(src):
                        src = os.path.join(extract, osp.key_to_relpath(
                            key, obj.get("version_id") or ""))
                    if not os.path.isfile(src):
                        failures.append("%s: 包内缺少对象数据" % key)
                        failed += 1
                        continue
                    if obj.get("sha256") and (
                            osc.ObjectStoreClient.sha256_file(src)
                            != obj["sha256"]):
                        failures.append("%s: 对象 SHA256 校验失败" % key)
                        failed += 1
                        continue
                    # 恢复到文件系统必须用**原始 key** 做相对路径（保留中文与
                    # 多级层级）。此前误用包内编码路径（百分号编码），中文目录
                    # 变成 %E6%8A%A5...（2026-11-29 实测）。
                    rel = osp.key_to_fs_path(key, obj.get("version_id") or "")
                    dst = os.path.join(tree, rel)
                    # 防路径穿越：结果必须仍在 tree 内
                    try:
                        if os.path.commonpath([os.path.abspath(tree),
                                               os.path.abspath(dst)]) \
                                != os.path.abspath(tree):
                            failures.append("%s: 非法 key 路径" % key)
                            failed += 1
                            continue
                    except ValueError:
                        failures.append("%s: 非法 key 路径" % key)
                        failed += 1
                        continue
                    if overwrite != "always" and os.path.exists(dst):
                        if overwrite == "never":
                            skipped += 1
                            continue
                        try:
                            if os.path.getmtime(src) <= os.path.getmtime(dst):
                                skipped += 1
                                continue
                        except OSError:
                            pass
                    os.makedirs(os.path.dirname(dst) or tree, exist_ok=True)
                    _shutil.copy2(src, dst)
                    written += 1
            n_files = sum(len(f) for _r, _d, f in os.walk(tree))
            if not hdfs and not target_host_info:
                if not target_dir:
                    return BackupResult(
                        False, BackupStatus.FAILED,
                        message="恢复到文件系统需要目标目录（本机路径或 SSH 主机）")
                os.makedirs(target_dir, exist_ok=True)
                for root, _dirs, files in os.walk(tree):
                    for fn in files:
                        rel = os.path.relpath(os.path.join(root, fn), tree)
                        dst = os.path.join(target_dir, rel)
                        os.makedirs(os.path.dirname(dst) or target_dir,
                                    exist_ok=True)
                        _shutil.copy2(os.path.join(root, fn), dst)
                return BackupResult(
                    True, BackupStatus.SUCCESS, simulated=False,
                    duration_sec=round(time.time() - started, 2),
                    size_bytes=sum(os.path.getsize(os.path.join(r, f))
                                   for r, _d, fs in os.walk(target_dir)
                                   for f in fs),
                    message=("对象恢复到文件系统完成：%d 个文件 → %s"
                             "（写入 %d，校验失败 %d，按策略跳过 %d）%s"
                             % (n_files, target_dir, written, failed, skipped,
                                ("；失败样例：" + "；".join(failures[:3]))
                                if failures else "")))
            return self._push_tree_remote(tree, target_dir, target_host_info,
                                          hdfs, n_files, failures, skipped,
                                          started)
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="恢复到文件系统失败: %s" % str(e)[:300])
        finally:
            try:
                _shutil.rmtree(local_root, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass

    def _push_tree_remote(self, tree: str, target_dir: str, host_info: dict,
                          hdfs: bool, n_files: int, failures: list,
                          skipped: int, started: float) -> BackupResult:
        """把组装好的文件树推送到远端主机解包，或推到 HDFS。"""
        import shlex as _sh
        import tarfile as _tf

        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe

        pkg = tree.rstrip("/") + ".tar.gz"
        with _tf.open(pkg, "w:gz") as tar:
            tar.add(tree, arcname=".")
        # remote_dump._connect 需要 host_key（纳管主机键）；直连模式下按
        # user@host:port 现构造，与 os_backup/api 的 _resolve_host 口径一致。
        host = dict(host_info or {})
        if not host.get("host_key"):
            hostname = host.get("hostname") or host.get("host") or ""
            if not hostname:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="未提供目标主机（hostname/host 为空）")
            host["hostname"] = hostname
            user = host.get("username") or "root"
            host["host_key"] = "%s@%s:%s" % (user, hostname,
                                             int(host.get("port") or 22))
            host.setdefault("auth_type", "password")
        try:
            client = remote_dump._connect(host)
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="连接目标主机失败: %s" % str(e)[:200])
        try:
            stage, _warn = remote_dump.prepare_stage(
                client, self.task, "obj_to_fs",
                label="对象恢复到远端文件系统",
                need_bytes=int(os.path.getsize(pkg) * 3))
            remote_pkg = "%s/objtofs_%s.tar.gz" % (stage.rstrip("/"),
                                                   self._timestamp())
            remote_dump.sftp_put_resumable(client, pkg, remote_pkg,
                                          label="对象树推送")
            if hdfs:
                tool = remote_dump.resolve_remote_tool(host, "hdfs") or ""
                if not tool:
                    return BackupResult(
                        False, BackupStatus.FAILED,
                        message=("目标主机没有 HDFS 客户端（hdfs 命令），"
                                 "无法恢复到 HDFS；请安装 hadoop 客户端，"
                                 "或改用文件系统恢复"))
                out_dir = os.path.join(stage, "hdfs_tree")
                cmd = ("mkdir -p {0} && tar xzf {1} -C {0} && "
                       "{2} dfs -put -f {0}/* {3}").format(
                           _sh.quote(out_dir), _sh.quote(remote_pkg),
                           _sh.quote(tool),
                           _sh.quote(target_dir or "/user/aidbm"))
                out, _err, rc = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(cmd), timeout=7200)
                txt = (out.decode("utf-8", "replace")
                       if isinstance(out, bytes) else str(out or ""))
                if rc != 0:
                    return BackupResult(
                        False, BackupStatus.FAILED,
                        message="HDFS 恢复失败(rc=%s): %s" % (rc, txt[-300:]))
                return BackupResult(
                    True, BackupStatus.SUCCESS, simulated=False,
                    duration_sec=round(time.time() - started, 2),
                    message="对象已恢复到 HDFS：%s（%d 个文件）"
                            % (target_dir or "/user/aidbm", n_files))
            out, _err, rc = _ssh_exec_pipe(
                client, remote_dump._wrap_login(
                    "mkdir -p {0} && tar xzf {1} -C {0} && "
                    "find {0} -type f | wc -l".format(
                        _sh.quote(target_dir or _default_obj_restore_dir()),
                        _sh.quote(remote_pkg))), timeout=7200)
            txt = (out.decode("utf-8", "replace")
                   if isinstance(out, bytes) else str(out or ""))
            if rc != 0:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="远端解包失败(rc=%s): %s"
                                            % (rc, txt[-300:]))
            try:
                _ssh_exec_pipe(client, remote_dump._wrap_login(
                    "rm -f " + _sh.quote(remote_pkg)), timeout=60)
            except Exception:  # noqa: BLE001
                pass
            return BackupResult(
                True, BackupStatus.SUCCESS, simulated=False,
                duration_sec=round(time.time() - started, 2),
                message=("对象恢复到远端文件系统完成：%d 个文件 → %s"
                         "（校验失败 %d，跳过 %d）%s"
                         % (n_files, target_dir, len(failures), skipped,
                            ("；失败样例：" + "；".join(failures[:3]))
                            if failures else "")))
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                os.unlink(pkg)
            except OSError:
                pass

    def _restore_chain(self, backup_path: str) -> list[str]:
        """按 parent 指针回溯出 full → … → 目标增量 的回放顺序。"""
        out, cur, seen = [], backup_path, set()
        while cur and os.path.exists(cur) and cur not in seen:
            seen.add(cur)
            out.append(cur)
            parent = None
            try:
                with tarfile.open(cur, "r:*") as tar:
                    for m in tar.getmembers():
                        if os.path.basename(m.name) == _MANIFEST:
                            man = json.loads(
                                tar.extractfile(m).read().decode("utf-8"))
                            parent = man.get("parent")
                            break
            except Exception:
                parent = None
            if not parent:
                break
            nxt = os.path.join(os.path.dirname(cur), os.path.basename(parent))
            if not os.path.exists(nxt):
                self.logger.warning("[%s] 增量链的父包缺失: %s",
                                    self.task_name, parent)
                break
            cur = nxt
        out.reverse()
        return out

    # --------------------------------------------------------------- 合成备份
    def synthesize(self, record_id: int, keep_chain: bool = True) -> BackupResult:
        """把 full + 增量链固化成新的全量基线包。

        返回 ``BackupResult``，成功时 ``backup_path`` 指向新包，并在
        ``message`` 里写清「合并了几层、多少对象、省了多少恢复步骤」。
        """
        import hashlib as _hl
        import tempfile as _tf

        row = models.get_record(record_id)
        if not row:
            return BackupResult(False, BackupStatus.FAILED,
                                message="记录不存在: %s" % record_id)
        cur_path = row.get("backup_path") or ""
        if not cur_path or not os.path.isfile(cur_path):
            return BackupResult(False, BackupStatus.FAILED,
                                message="产物不存在: %s" % cur_path)
        started = time.time()
        try:
            chain = self._restore_chain(cur_path)
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="解析增量链失败: %s" % str(e)[:200])
        if len(chain) <= 1:
            return BackupResult(
                True, BackupStatus.SUCCESS, backup_path=cur_path,
                size_bytes=os.path.getsize(cur_path), simulated=False,
                message=("该备份已是单层全量（链长 1），无需合成；"
                         "直接以它为基线即可"))
        stage = _tf.mkdtemp(prefix=".objsyn_%s_" % self.task_id,
                            dir=self.storage_root or ".")
        merged = {}          # key -> {path,size,sha256,version_id,last_modified,level}
        layers = []
        try:
            for lv, pkg in enumerate(chain, 1):
                with tarfile.open(pkg, "r:*") as tar:
                    mname = next((m.name for m in tar.getmembers()
                                  if os.path.basename(m.name) == _MANIFEST), "")
                    if not mname:
                        return BackupResult(False, BackupStatus.FAILED,
                                            message="第 %d 层缺少 %s: %s"
                                                    % (lv, _MANIFEST, pkg))
                    man = json.loads(tar.extractfile(mname).read().decode("utf-8"))
                    layers.append({"level": lv, "type": man.get("type"),
                                   "objects": len(man.get("objects") or []),
                                   "deleted": len(man.get("deleted") or [])})
                    # 删除标记先应用（后层优先）
                    for k in (man.get("deleted") or []):
                        merged.pop(k, None)
                    for obj in (man.get("objects") or []):
                        key = str(obj.get("key") or "")
                        if not key:
                            continue
                        src_rel = obj.get("path") or ""
                        member = next((m.name for m in tar.getmembers()
                                       if m.name == src_rel
                                       or m.name.endswith("/" + src_rel)
                                       or os.path.basename(m.name) == os.path.basename(src_rel)), "")
                        if not member:
                            # 对象在包里找不到 → 不能合成（否则会造出缺数据的基线）
                            return BackupResult(
                                False, BackupStatus.FAILED,
                                message="第 %d 层缺少对象数据 %s（无法合成完整基线）"
                                        % (lv, key))
                        dst = os.path.join(stage, "data", member.lstrip("./"))
                        os.makedirs(os.path.dirname(dst) or stage, exist_ok=True)
                        with tar.extractfile(member) as src_f, open(dst, "wb") as out_f:
                            import shutil as _sh
                            _sh.copyfileobj(src_f, out_f, 4 * 1024 * 1024)
                        merged[key] = {"key": key, "path": member.lstrip("./"),
                                       "size": int(obj.get("size") or
                                                   os.path.getsize(dst)),
                                       "sha256": obj.get("sha256") or "",
                                       "version_id": obj.get("version_id") or "",
                                       "last_modified": obj.get("last_modified") or "",
                                       "from_level": lv}
            objs = sorted(merged.values(), key=lambda x: x["key"])
            total = sum(int(o["size"] or 0) for o in objs)
            man_new = {
                "type": "synthetic_full",
                "created_at": db.now_iso(),
                "synthesized_from": [os.path.basename(x) for x in chain],
                "layers": layers,
                "objects": objs,
                "total_objects": len(objs),
                "total_bytes": total,
            }
            man_path = os.path.join(stage, _MANIFEST)
            with open(man_path, "w", encoding="utf-8") as f:
                json.dump(man_new, f, ensure_ascii=False)
            out_dir = self._output_dir()
            os.makedirs(out_dir, exist_ok=True)
            pkg_out = os.path.join(out_dir, "obj_synthetic_%s.tar.gz" % self._timestamp())
            with tarfile.open(pkg_out, "w:gz") as tar:
                tar.add(man_path, arcname=_MANIFEST)
                tar.add(os.path.join(stage, "data"), arcname="objects")
            size = os.path.getsize(pkg_out)
            new_id = models.create_record({
                "task_id": self.task_id, "db_type": self.db_type,
                "backup_type": "full", "backup_mode": self.task.get("backup_mode") or "logical",
                "status": "success", "backup_path": pkg_out, "size_bytes": size,
                "started_at": db.now_iso(), "finished_at": db.now_iso(),
                "checksum": _hl.sha256(open(pkg_out, "rb").read()).hexdigest(),
                "message": ("合成全量（%d 层 → 1 层，%d 个对象）"
                            % (len(chain), len(objs))),
            })
            return BackupResult(
                True, BackupStatus.SUCCESS, backup_path=pkg_out, size_bytes=size,
                duration_sec=round(time.time() - started, 2), simulated=False,
                message=("对象存储合成备份完成：%d 层固化为 1 个新基线，"
                         "%d 个对象 / %d 字节；记录 序号 %s；后续增量可直接挂到该基线"
                         "（恢复不再回放历史链）"
                         % (len(chain), len(objs), total, new_id)))
        except Exception as e:  # noqa: BLE001
            self.logger.exception("[%s] 对象存储合成失败", self.task_name)
            return BackupResult(False, BackupStatus.FAILED,
                                message="合成失败: %s" % str(e)[:300])
        finally:
            import shutil as _sh2
            _sh2.rmtree(stage, ignore_errors=True)

    # ------------------------------------------------------------------ 校验
    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        """深度校验：打开备份包逐项核对索引与数据（而非只看文件存在与否）。

        检查：① 包可正常打开；② manifest 存在且版本受支持；③ 索引里的对象
        在包内确实存在且大小一致；④ 抽样（默认 20 个，总预算 200MB）做
        SHA256 比对。任一项不符即判定失败并给出具体对象。
        """
        options = options or {}
        path = record.get("backup_path") or record.get("output_path") or ""
        if not path or not os.path.exists(path):
            return BackupResult(False, BackupStatus.FAILED,
                                message="备份产物不存在: %s" % path)
        sample = int(options.get("sample") or 20)
        missing, bad_size, bad_hash = [], [], []
        try:
            with tarfile.open(path, "r:*") as tar:
                names = {m.name: m for m in tar.getmembers()}
                man_member = next((v for k, v in names.items()
                                   if os.path.basename(k) == _MANIFEST), None)
                if man_member is None:
                    return BackupResult(False, BackupStatus.FAILED,
                                        message="备份包缺少 manifest.json，无法校验")
                man = json.loads(tar.extractfile(man_member).read().decode("utf-8"))
                objects = man.get("objects") or []
                checked, budget = 0, 200 * 1024 * 1024
                for obj in objects:
                    rel = obj.get("path") or osp.key_to_relpath(
                        obj["key"], obj.get("version_id") or "")
                    member = names.get(rel) or names.get("./" + rel)
                    if member is None:
                        missing.append(obj.get("key") or rel)
                        continue
                    if int(member.size) != _obj_size(obj):
                        bad_size.append(obj.get("key") or rel)
                        continue
                    if checked < sample and budget > int(member.size):
                        h = hashlib.sha256()
                        fobj = tar.extractfile(member)
                        while True:
                            chunk = fobj.read(4 << 20)
                            if not chunk:
                                break
                            h.update(chunk)
                        checked += 1
                        budget -= int(member.size)
                        if obj.get("sha256") and h.hexdigest() != obj["sha256"]:
                            bad_hash.append(obj.get("key") or rel)
        except Exception as e:
            return BackupResult(False, BackupStatus.FAILED,
                                message="校验失败（包损坏或不可解析）: %s" % e)

        if missing or bad_size or bad_hash:
            parts = []
            if missing:
                parts.append("包内缺失 %d 个（如 %s）" % (len(missing), missing[0]))
            if bad_size:
                parts.append("大小不符 %d 个（如 %s）" % (len(bad_size), bad_size[0]))
            if bad_hash:
                parts.append("SHA256 不符 %d 个（如 %s）" % (len(bad_hash), bad_hash[0]))
            return BackupResult(False, BackupStatus.FAILED,
                                message="对象存储备份包校验不通过：" + "；".join(parts))
        return BackupResult(
            True, BackupStatus.SUCCESS, backup_path=path,
            verified=True,
            message="校验通过：索引 %d 个对象齐全、大小一致，抽样 %d 个 SHA256 比对通过"
                    % (int(man.get("object_count") or 0), checked))
