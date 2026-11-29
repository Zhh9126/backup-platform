# -*- coding: utf-8 -*-
"""
三级存储复制引擎：备份完成后自动执行 L1→L2→L3 的级联复制。

架构：
  L1 本地（备份第一落点，由引擎直接写入）
    ↓ 备份成功后自动触发
  L2 MinIO 热数据（高频访问、快速恢复）
    ↓ 可选：热数据到期后
  L3 S3 冷数据（长期归档、低成本容灾）

调用入口：scheduler._execute_backup() 在备份成功后调用 replicate_to_tiers()
也可通过 API /api/storage/replicate/<record_id> 手动触发。
"""
import os
import time
import logging
import threading

import core.db as db


_logger = db.get_logger("tier_replication")


def replicate_to_tiers(backup_path: str, task: dict, record_id: int,
                       logger: logging.Logger = None,
                       manual: bool = False,
                       skip_target_ids=None) -> dict:
    """对已完成的备份执行三级复制（根据用户配置的策略）。

    Args:
        backup_path: 本地备份文件绝对路径
        task: 备份任务字典
        record_id: 备份记录 ID（用于更新 storage_tier 字段）
        logger: 日志记录器

    Returns:
        各层级复制结果 {"local": bool, "minio": bool|None, "s3": bool|None}
    """
    log = logger or _logger
    result = {"minio": None, "s3": None, "local": None,
              "tape": None, "tape_details": [],
              "sftp": None, "sftp_details": [],
              # 通用层：除上述 5 个历史类型外，其余已启用目标（mount/ftp/dedup
              # 以及将来新增的类型）同样必须真实复制，不再依赖硬编码白名单。
              "extra": None, "extra_details": []}
    # 远端副本清单：写入 backup_records.remote_copies。本地产物被清理后，
    # 恢复可据此从对象存储/NAS 回取，UI 也能显示"副本在哪"。
    copies = []
    if not backup_path or not os.path.exists(backup_path):
        log.warning("[TierReplicate] 备份文件不存在，跳过三级复制: %s", backup_path)
        return result

    # 目录型产物（xtrabackup 物理备份集、全实例解包目录等）需先打包：
    # 下游 _replicate_to_target 按单文件读取，直接传目录会抛 IsADirectoryError，
    # 且带重试的任务会按固定间隔反复报错刷屏。
    packed_tmp = None
    if os.path.isdir(backup_path):
        try:
            import tarfile
            import tempfile
            packed_tmp = os.path.join(
                tempfile.gettempdir(),
                f"bkp_tier_{record_id}_{int(time.time())}.tar.gz")
            with tarfile.open(packed_tmp, "w:gz") as _tf:
                _tf.add(backup_path, arcname=os.path.basename(backup_path.rstrip("/")))
            log.info("[TierReplicate] 目录型产物已打包待复制: %s -> %s (%d bytes)",
                     backup_path, packed_tmp, os.path.getsize(packed_tmp))
            backup_path = packed_tmp
        except Exception as exc:
            log.warning("[TierReplicate] 目录型产物打包失败，跳过三级复制: %s", exc)
            return result

    strategy = _get_replication_strategy(log)

    timing = strategy.get("timing", "immediate")
    if timing == "manual" and not manual:
        log.info("[TierReplicate] 复制策略为「仅手动触发」，自动复制跳过")
        if packed_tmp and os.path.exists(packed_tmp):
            try:
                os.unlink(packed_tmp)
            except OSError:
                pass
        return result
    if timing != "immediate":
        delay_map = {"delay_5min": 300, "delay_30min": 1800, "delay_1hour": 3600}
        delay_secs = delay_map.get(timing, 0)
        if delay_secs > 0:
            log.info("[TierReplicate] 策略要求延迟 %d 秒后执行", delay_secs)
            time.sleep(delay_secs)

    targets = _get_enabled_targets(log)
    # 2026-11-27：流式直采（备份过程中边传边切块）已经写过的池，跳过整文件复制——
    # 否则同一个池会在备份完成后再被整份搬运一遍，正是用户反馈的"备份完再拉取"。
    try:
        import json as _json
        _row = db.query_one(
            "SELECT remote_copies FROM backup_records WHERE id=?", (record_id,)) or {}
        _streamed = set(skip_target_ids or ())
        if _row.get("remote_copies"):
            for c in (_json.loads(_row["remote_copies"]) or []):
                if isinstance(c, dict) and c.get("source") == "stream_direct":
                    _streamed.add(c.get("target_id"))
        if _streamed:
            kept = [t for t in targets if t.get("id") not in _streamed]
            if len(kept) != len(targets):
                log.info("[TierReplicate] 记录 %s 已流式直采入池 %s → 跳过该池整文件复制",
                         record_id, sorted(x for x in _streamed if x is not None))
            targets = kept
    except Exception:
        pass
    if not targets:
        log.info("[TierReplicate] 无已启用的存储目标，仅保留本地转储 (L1 前置)")
        _update_record_tier(record_id, "local")
        return result

    filename = os.path.basename(backup_path)
    ts = time.strftime("%Y%m%d_%H%M%S")
    object_key_base = f"{task.get('db_type', 'unknown')}/{task.get('id')}_{task.get('name', 'task')}/{ts}__{filename}"

    max_retries = int(strategy.get("max_retries", 3))
    retry_interval = int(strategy.get("retry_interval", 30))

    # L1 MinIO（热数据，第一落点）
    if strategy.get("push_l1_minio"):
        t = next((x for x in targets if x.get("type") == "minio"), None)
        if t:
            ok = _replicate_with_retry(backup_path, t, object_key_base, log,
                                       tier_label="L1-MinIO", max_retries=max_retries,
                                       retry_interval=retry_interval)
            result["minio"] = ok
            _note_copy(copies, t, object_key_base, ok, backup_path, log)
            if not ok:
                log.warning("[TierReplicate] L1 MinIO 复制失败")
        else:
            log.info("[TierReplicate] 未配置 MinIO 目标，跳过 L1")

    # L2 S3（冷数据）
    if strategy.get("push_l2_s3"):
        t = next((x for x in targets if x.get("type") == "s3"), None)
        if t:
            ok = _replicate_with_retry(backup_path, t, object_key_base, log,
                                       tier_label="L2-S3", max_retries=max_retries,
                                       retry_interval=retry_interval)
            result["s3"] = ok
            _note_copy(copies, t, object_key_base, ok, backup_path, log)
            if not ok:
                log.warning("[TierReplicate] L2 S3 复制失败")
        else:
            log.info("[TierReplicate] 未配置 S3 目标，跳过 L2")

    # L3 源端本地路径导出
    if strategy.get("push_l3_local"):
        t = next((x for x in targets if x.get("type") == "local"), None)
        if t:
            ok = _replicate_with_retry(backup_path, t, object_key_base, log,
                                       tier_label="L3-Local", max_retries=max_retries,
                                       retry_interval=retry_interval)
            result["local"] = ok
            _note_copy(copies, t, object_key_base, ok, backup_path, log)
            if not ok:
                log.warning("[TierReplicate] L3 本地导出失败")
        else:
            log.info("[TierReplicate] 未配置本地导出目标，跳过 L3")

    # D2T 磁带归档（P2 落地）：启用中的 tape 目标自动参与每次备份复制。
    # 磁带作为离线长期保存层，独立于 L1/L2/L3 互斥策略之外。
    tape_targets = [x for x in targets if x.get("type") == "tape"]
    tape_details = []
    for tt in tape_targets:
        ok = _replicate_with_retry(backup_path, tt, object_key_base, log,
                                   tier_label=f"D2T-{tt.get('name')}",
                                   max_retries=max_retries,
                                   retry_interval=retry_interval)
        tape_details.append({"target_id": tt.get("id"),
                             "name": tt.get("name"), "ok": bool(ok)})
        _note_copy(copies, tt, object_key_base, ok, backup_path, log)
        if not ok:
            log.warning("[TierReplicate] D2T 磁带归档失败: %s", tt.get("name"))
    # 多磁带目标：任一成功即算归档成功，明细单独保留（旧实现结果互相覆盖）
    result["tape"] = any(d["ok"] for d in tape_details) if tape_details else None
    result["tape_details"] = tape_details

    # L2 SFTP / NAS：与 S3 同属异地冷层，启用 L2 策略时一起参与复制。
    sftp_details = []
    if strategy.get("push_l2_s3"):
        for st in [x for x in targets if x.get("type") == "sftp"]:
            ok = _replicate_with_retry(backup_path, st, object_key_base, log,
                                       tier_label=f"L2-SFTP-{st.get('name')}",
                                       max_retries=max_retries,
                                       retry_interval=retry_interval)
            sftp_details.append({"target_id": st.get("id"),
                                 "name": st.get("name"), "ok": bool(ok)})
            _note_copy(copies, st, object_key_base, ok, backup_path, log)
            if not ok:
                log.warning("[TierReplicate] L2 SFTP 复制失败: %s", st.get("name"))
    result["sftp"] = any(d["ok"] for d in sftp_details) if sftp_details else None
    result["sftp_details"] = sftp_details

    # ---- 通用层：其余已启用目标（mount 外挂/NFS、ftp、dedup 去重仓库等）----
    # 这些类型不受 L1/L2/L3 历史策略开关约束：用户在存储管理里「启用」
    # 即代表希望数据落到该目标（启用了却不复制 = 配置不生效）。
    handled = ("minio", "s3", "local", "tape", "sftp")
    extra_targets = [x for x in targets if x.get("type") not in handled]
    extra_details = []
    for et in extra_targets:
        ok = _replicate_with_retry(backup_path, et, object_key_base, log,
                                   tier_label=f"COPY-{et.get('type')}-{et.get('name')}",
                                   max_retries=max_retries,
                                   retry_interval=retry_interval)
        extra_details.append({"target_id": et.get("id"), "name": et.get("name"),
                              "type": et.get("type"), "ok": bool(ok)})
        _note_copy(copies, et, object_key_base, ok, backup_path, log)
        if not ok:
            log.warning("[TierReplicate] %s 目标复制失败: %s",
                        et.get("type"), et.get("name"))
    result["extra"] = any(d["ok"] for d in extra_details) if extra_details else None
    result["extra_details"] = extra_details

    tiers_achieved = [k for k in ("minio", "s3", "sftp", "local", "tape")
                      if result.get(k)]
    final_tier = "+".join(tiers_achieved) if tiers_achieved else "local"
    if result.get("extra"):
        final_tier = (final_tier + "+storage") if final_tier != "local" else "storage"
    _update_record_tier(record_id, final_tier)
    _flush_remote_copies(record_id, copies)
    log.info("[TierReplicate] 完成: minio=%s s3=%s sftp=%s local=%s tape=%s extra=%s → %s",
             result.get("minio"), result.get("s3"), result.get("sftp"),
             result.get("local"), result.get("tape"), result.get("extra"), final_tier)
    if packed_tmp and os.path.exists(packed_tmp):
        try:
            os.unlink(packed_tmp)
        except Exception:
            pass
    return result


def _note_copy(copies: list, target: dict, object_key: str, ok: bool,
               file_path: str, logger: logging.Logger = None) -> None:
    """把一次**成功**的复制记入副本清单（失败不记，避免出现取不回的假副本）。"""
    if not ok:
        return
    try:
        size = os.path.getsize(file_path) if os.path.isfile(file_path) else None
        copies.append({
            "target_id": target.get("id"),
            "target_name": target.get("name"),
            "type": target.get("type"),
            "object_key": object_key,
            "size": size,
            "at": db.now_iso(),
        })
    except Exception as exc:  # noqa: BLE001
        if logger:
            logger.debug("[TierReplicate] 记录副本清单失败: %s", exc)


def _flush_remote_copies(record_id: int, copies: list) -> None:
    """把副本清单写入 backup_records.remote_copies（恢复回取的依据）。

    2026-11-27 改为**合并**语义：流式直采在备份过程中就写了 stream_direct 副本，
    三级复制随后再 flush 一次若是整体覆盖，会把直采那份记录冲掉（恢复时就没有
    回取依据了）。按 (target_id, object_key) 去重合并，两类副本共存。
    """
    if not record_id:
        return
    try:
        import json as _json
        row = db.query_one("SELECT remote_copies FROM backup_records WHERE id=?",
                           (record_id,)) or {}
        existing = []
        if row.get("remote_copies"):
            try:
                existing = _json.loads(row["remote_copies"]) or []
            except Exception:
                existing = []
        merged = {}
        for c in existing:
            if isinstance(c, dict):
                merged[(c.get("target_id"), c.get("object_key"))] = c
        for c in (copies or []):
            if isinstance(c, dict):
                merged[(c.get("target_id"), c.get("object_key"))] = c
        db.execute("UPDATE backup_records SET remote_copies=? WHERE id=?",
                   (_json.dumps(list(merged.values()), ensure_ascii=False), record_id))
    except Exception as e:  # noqa: BLE001
        _logger.warning("[TierReplicate] 写 remote_copies 失败: %s", e)


def _get_enabled_targets(logger: logging.Logger = None) -> list:
    """获取所有已启用的存储目标。

    2026-11-27 修复：此前 SQL 里硬编码 ``type IN ('minio','s3','local','tape','sftp')``，
    导致存储管理页能配、能测通的 mount（NFS/外挂）、ftp、dedup（去重仓库）
    三类目标**永远不会被复制**——用户在页面上加好了目标、看到「连接正常」，
    备份完成后数据却没过去，属"配了不生效"的断链。
    现在不再按类型过滤，由 replicate_to_tiers 决定各类型的落层方式。
    """
    try:
        rows = db.query(
            "SELECT * FROM storage_targets WHERE enabled=1 ORDER BY tier, id"
        )
        targets = []
        for r in rows:
            d = dict(r)
            # 解密 secret_key
            if d.get("secret_key"):
                d["secret_key"] = db.decrypt_secret(d["secret_key"])
            # 解析 extra_options
            if d.get("extra_options"):
                import json
                try:
                    d["extra_options"] = json.loads(d["extra_options"])
                except Exception:
                    pass
            targets.append(d)
        return targets
    except Exception as e:
        if logger:
            logger.error("[TierReplicate] 获取存储目标失败: %s", e)
        return []


def _replicate_to_target(file_path: str, target: dict, object_key_base: str,
                         logger: logging.Logger, tier_label: str = "") -> bool:
    """将文件复制到单个存储目标。"""
    try:
        # 多存储网络：目标绑定了网络（extra_options.network）时，把 endpoint 里的
        # host 换成该网络地址（数据面走存储网/复制专线，而不是业务网）。
        # 未绑定 / 网络停用 / 不含 replication 用途 → 原样使用（行为不变）。
        try:
            from core import storage_networks as _sn
            _res = _sn.resolve_target(target, purpose="replication")
            if _res.get("network"):
                target = dict(target)
                target["endpoint"] = _res["resolved"]
                logger.info("[TierReplicate] %s 走存储网络 %s：%s",
                            target.get("name"), _res["network"], _res["resolved"])
            elif _res.get("note"):
                logger.info("[TierReplicate] %s %s", target.get("name"), _res["note"])
        except Exception as _exc:              # noqa: BLE001 - 选路失败不影响原路径
            logger.warning("[TierReplicate] 存储网络解析失败，按原地址复制: %s",
                           str(_exc)[:150])
        from core.storage_backends import get_backend
        backend = get_backend(target["type"], target, logger)
        success = backend.save_file(file_path, object_key_base)
        if success:
            logger.info("[TierReplicate][%s] ✅ 已复制到: %s", tier_label, target.get("name"))
        else:
            logger.error("[TierReplicate][%s] ❌ 复制失败: %s", tier_label, target.get("name"))
        # 更新目标的 last_error
        now = db.now_iso()
        db.execute(
            "UPDATE storage_targets SET last_error=?, last_test_at=?, updated_at=? WHERE id=?",
            ("" if success else f"{tier_label} 上传失败", now, now, target["id"]),
        )
        return success
    except Exception as e:
        logger.error("[TierReplicate][%s] 异常: %s — %s", tier_label, target.get("name"), e)
        # 记录错误到目标
        now = db.now_iso()
        db.execute(
            "UPDATE storage_targets SET last_error=?, updated_at=? WHERE id=?",
            (str(e), now, target["id"]),
        )
        return False


def _update_record_tier(record_id: int, tier_value: str) -> None:
    """更新备份记录的存储层级字段。"""
    try:
        db.execute(
            "UPDATE backup_records SET storage_tier=? WHERE id=?",
            (tier_value, record_id),
        )
    except Exception as e:
        _logger.warning("[TierReplicate] 更新 record storage_tier 失败: %s", e)


def replicate_async(backup_path: str, task: dict, record_id: int,
                    logger: logging.Logger = None,
                    skip_target_ids=None) -> None:
    """异步执行三级复制（不阻塞备份主流程）。

    ``skip_target_ids``：已由「流式直采」在备份过程中写入的存储池 id。必须由
    调用方显式传入——异步线程启动时记录里的 remote_copies 可能还没写进去，
    只靠查库会漏判，导致同一个池又被整文件读一遍（2026-11-27 实测：每个产物
    都多出一次全量切块，new_bytes=0 但白烧 CPU）。
    """
    t = threading.Thread(
        target=replicate_to_tiers,
        args=(backup_path, task, record_id, logger, False, skip_target_ids),
        daemon=True,
        name=f"tier-rep-{record_id}",
    )
    t.start()
    if logger:
        logger.info("[TierReplicate] 已提交后台线程异步复制 record=%d", record_id)


def get_replication_status(record_id: int) -> dict:
    """查询某条备份记录的三级复制状态。"""
    row = db.query_one(
        "SELECT id, storage_tier, backup_path, status FROM backup_records WHERE id=?",
        (record_id,),
    )
    if not row:
        return {"error": "记录不存在"}
    return {
        "record_id": record_id,
        "storage_tier": row.get("storage_tier", "local"),
        "status": row.get("status"),
        "tiers": {
            "local": "local" in (row.get("storage_tier") or ""),
            "minio": "minio" in (row.get("storage_tier") or ""),
            "s3": "s3" in (row.get("storage_tier") or ""),
            "sftp": "sftp" in (row.get("storage_tier") or ""),
            "tape": "tape" in (row.get("storage_tier") or ""),
        },
    }


def _get_replication_strategy(logger: logging.Logger = None) -> dict:
    """从 system_config 读取用户配置的复制策略。"""
    import json as _json
    default = {
        "push_l1_minio": 1,
        "push_l2_s3": 1,
        "push_l3_local": 1,
        "timing": "immediate",
        "max_retries": 3,
        "retry_interval": 30,
    }
    try:
        row = db.query_one(
            f"SELECT value FROM system_config WHERE {db.qcol('key')}=?",
            ("replication_strategy",)
        )
        if row and row.get("value"):
            cfg = _json.loads(row["value"])
            for k, v in default.items():
                if k not in cfg:
                    cfg[k] = v
            return cfg
    except Exception as e:
        if logger:
            logger.warning("[TierReplicate] 读取复制策略失败，使用默认: %s", e)
    return default


def _replicate_with_retry(file_path: str, target: dict, object_key_base: str,
                          logger: logging.Logger, tier_label: str = "",
                          max_retries: int = 3, retry_interval: int = 30) -> bool:
    """带重试机制的复制到目标。"""
    for attempt in range(1, max_retries + 1):
        ok = _replicate_to_target(file_path, target, object_key_base, logger, tier_label=tier_label)
        if ok:
            return True
        if attempt < max_retries:
            logger.info(
                "[TierReplicate][%s] 第 %d/%d 次失败，%d 秒后重试...",
                tier_label, attempt, max_retries, retry_interval,
            )
            time.sleep(retry_interval)
    return False
