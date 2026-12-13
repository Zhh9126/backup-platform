# -*- coding: utf-8 -*-
"""备份记录统一目录：把各负载的独立记录表归一成 backup_records 风格的行。

背景（2026-12-04 用户要求）
---------------------------
「备份记录」页原来只查 backup_records 一张表。对象存储 / 容器 / NAS / 文件这些负载的
记录本来就写 backup_records，天然可见；但下面四类有**自己的记录表**、从不写
backup_records，导致 /records 的类型下拉里「操作系统 / 虚机平台 / 网络设备 / AI 模型」
选了永远为空——下拉是个假入口：

    操作系统   os_backup_records
    虚机平台   vm_recovery_points
    网络设备   netdev_backups
    AI 模型    ai_backup_records

本模块只做**读取聚合**，不改任何写入链路（各表写入方与字段语义保持原样）。
需要提醒的诚实边界：异源行没有 backup_records 的那套能力（保留锁定 / 完整性复检 /
安全检测 / 副本分布 / 克隆），前端必须按 ``is_unified`` 降级，不能拿它们的 id 去调
backup_records 的接口。

行约定
------
uid         全局唯一：bak:12 / os:37 / vm:1 / nd:7 / ai:3
source      backup | os | vm | netdev | ai
id          各表自身主键；异源 id 不能当 backup_records.id 用
is_unified  True = 来自其它记录表的聚合行；False = backup_records 原生行
src_url     异源行「去原页看详情」的入口
"""
from datetime import datetime

import config
from core import db, models

SOURCES = ("backup", "os", "vm", "netdev", "ai")

# 每张表最多取多少条参与合并。各表历史上都是百条级，前端再做分页，
# 取全量再统一排序是对的；真正上万条时应改成后端游标分页。
PER_SOURCE_LIMIT = 2000


def _ts_key(v) -> float:
    """把各种时间写法归一成时间戳用于跨表排序（解析失败排最后）。"""
    s = str(v or "").strip()
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        pass
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(s[:n], fmt).timestamp()
        except Exception:
            continue
    return 0.0


def _host_ip(v) -> str:
    """从 host_key / host_raw 里取 IP：root@192.168.220.171:22 -> 192.168.220.171。"""
    s = str(v or "").strip()
    if not s:
        return ""
    s = s.split("@")[-1]
    if s.startswith("["):                       # [IPv6]:port
        return s[1:s.find("]")] if "]" in s else s
    return s.split(":")[0]


def _disp(db_type: str) -> str:
    try:
        return config.DB_DISPLAY_NAMES.get(db_type, db_type)
    except Exception:
        return db_type


def _row(**kw) -> dict:
    """统一行骨架：缺字段由前端按 backup_records 的习惯安全兜底（不出现 undefined）。"""
    base = {
        "uid": "", "id": None, "source": "backup", "is_unified": False,
        "db_type": "", "db_type_display": "", "task_name": "-", "host_raw": "",
        "host_ip": "", "biz_system": "", "biz_label": "-",
        "backup_type": "full", "backup_type_display": "全量",
        "backup_mode": "", "backup_mode_display": "-",
        "status": "", "started_at": "", "finished_at": "", "duration_sec": None,
        "size_bytes": 0, "backup_path": "", "checksum": "", "message": "",
        "verified": 0, "verify_msg": "", "src_url": "", "src_label": "",
        "file_count": None, "detail": "",
    }
    base.update(kw)
    return base


# ---------------------------------------------------------------- 各来源
def _from_backup(task_id=None, keyword=None, policy_id=None, db_type=None):
    """backup_records：对象存储 / 容器 / NAS / 文件 / 数据库全都在这里。"""
    rows = models.list_records(task_id=task_id, keyword=keyword, policy_id=policy_id,
                               db_type=db_type, limit=PER_SOURCE_LIMIT, offset=0)
    for r in rows:
        r["uid"] = "bak:%s" % r.get("id")
        r["source"] = "backup"
        r["is_unified"] = False
        r["src_url"] = ""
        r["src_label"] = ""
    return rows


def _from_os():
    """操作系统备份：os_backup_records（kind 区分「备份 / 恢复」）。

    只取 kind='backup'：这张表把恢复作业也记在一起（kind='restore'），
    它们属于「恢复记录」口径，混进备份记录页会让用户误以为多了一倍的备份。
    """
    rows = db.query(
        "SELECT id,label,source_root,archive_path,status,size_bytes,file_count,checksum,"
        "created_at,finished_at,started_at,duration_sec,kind,host_key,platform,message,"
        "error_detail,target_root FROM os_backup_records"
        " WHERE COALESCE(kind,'backup')='backup' ORDER BY id DESC LIMIT ?",
        (PER_SOURCE_LIMIT,))
    out = []
    for r in rows:
        kind = str(r.get("kind") or "backup").lower()
        out.append(_row(
            uid="os:%s" % r["id"], id=r["id"], source="os", is_unified=True,
            db_type="os", db_type_display=_disp("os"),
            task_name=r.get("label") or "-",
            host_raw=r.get("host_key") or "", host_ip=_host_ip(r.get("host_key")),
            biz_system="", biz_label=r.get("label") or "-",
            backup_mode=kind,
            backup_mode_display=("备份" if kind == "backup" else "恢复"),
            status=str(r.get("status") or "").lower(),
            started_at=r.get("started_at") or r.get("created_at") or "",
            finished_at=r.get("finished_at") or "",
            duration_sec=r.get("duration_sec"),
            size_bytes=int(r.get("size_bytes") or 0),
            backup_path=r.get("archive_path") or "",
            checksum=r.get("checksum") or "",
            message=r.get("message") or r.get("error_detail") or "",
            file_count=r.get("file_count"),
            detail="保护范围 %s" % (r.get("source_root") or "-"),
            src_url="/os_backup", src_label="操作系统备份",
        ))
    return out


def _from_vm():
    """虚机恢复点：vm_recovery_points。

    该表**没有 status 列**，只有 verified/verify_msg。这里按「有产物路径即生成成功」
    判定 status，verified 单独透出——不拿事后校验结论冒充执行状态。
    """
    rows = db.query(
        "SELECT rp.id, rp.vm_id, rp.task_id, rp.rp_type, rp.pit_at, rp.consistency,"
        " rp.artifact_path, rp.size_bytes, rp.checksum, rp.duration_sec, rp.verified,"
        " rp.verify_msg, rp.created_at, t.name AS task_name, t.host AS host_raw,"
        " t.biz_system AS biz_system"
        " FROM vm_recovery_points rp LEFT JOIN backup_tasks t ON rp.task_id = t.id"
        " ORDER BY rp.id DESC LIMIT ?", (PER_SOURCE_LIMIT,))
    out = []
    for r in rows:
        has_art = bool(str(r.get("artifact_path") or "").strip())
        rp_type = str(r.get("rp_type") or "full").lower()
        out.append(_row(
            uid="vm:%s" % r["id"], id=r["id"], source="vm", is_unified=True,
            db_type="vm", db_type_display=_disp("vm"),
            task_name=r.get("task_name") or "虚机 %s" % (r.get("vm_id") or "-"),
            host_raw=r.get("host_raw") or "", host_ip=_host_ip(r.get("host_raw")),
            biz_system=r.get("biz_system") or "",
            biz_label=r.get("task_name") or r.get("biz_system") or "-",
            backup_type=rp_type,
            backup_type_display="增量" if rp_type.startswith("incr") else "全量",
            backup_mode="snapshot", backup_mode_display="快照",
            status="success" if has_art else "unknown",
            started_at=r.get("pit_at") or r.get("created_at") or "",
            finished_at=r.get("created_at") or "",
            duration_sec=r.get("duration_sec"),
            size_bytes=int(r.get("size_bytes") or 0),
            backup_path=r.get("artifact_path") or "",
            checksum=r.get("checksum") or "",
            message=r.get("verify_msg") or "",
            verified=1 if r.get("verified") else 0,
            verify_msg=r.get("verify_msg") or "",
            detail="一致性 %s" % (r.get("consistency") or "-"),
            src_url="/vm", src_label="虚机平台",
        ))
    return out


def _from_netdev():
    """网络设备配置备份：netdev_backups（无 started_at，用 created_at）。"""
    rows = db.query(
        "SELECT id,device_id,device_name,device_ip,device_type,vendor,target_type,"
        "target_location,file_name,file_size,sha256,status,error_message,duration_sec,"
        "created_at FROM netdev_backups ORDER BY id DESC LIMIT ?", (PER_SOURCE_LIMIT,))
    out = []
    for r in rows:
        out.append(_row(
            uid="nd:%s" % r["id"], id=r["id"], source="netdev", is_unified=True,
            db_type="netdev", db_type_display=_disp("netdev"),
            task_name=r.get("device_name") or r.get("device_ip") or "-",
            host_raw=r.get("device_ip") or "", host_ip=_host_ip(r.get("device_ip")),
            biz_system="", biz_label=r.get("device_name") or "-",
            backup_type="config", backup_type_display="配置文件",
            backup_mode="config", backup_mode_display="配置备份",
            status=str(r.get("status") or "").lower(),
            started_at=r.get("created_at") or "",
            finished_at=r.get("created_at") or "",
            duration_sec=r.get("duration_sec"),
            size_bytes=int(r.get("file_size") or 0),
            backup_path=r.get("target_location") or r.get("file_name") or "",
            checksum=r.get("sha256") or "",
            message=r.get("error_message") or "",
            detail="%s %s" % (r.get("vendor") or "", r.get("device_type") or ""),
            src_url="/netdev", src_label="网络设备",
        ))
    return out


def _from_ai():
    """AI 模型备份：ai_backup_records（status 可能为空，回落到 ok 布尔）。"""
    rows = db.query(
        "SELECT id,plan_id,plan_name,epoch,consistency,drift_sec,ok,artifact_path,"
        "layer_count,total_bytes,status,message,created_at FROM ai_backup_records"
        " ORDER BY id DESC LIMIT ?", (PER_SOURCE_LIMIT,))
    out = []
    for r in rows:
        st = str(r.get("status") or "").lower() or ("success" if r.get("ok") else "failed")
        out.append(_row(
            uid="ai:%s" % r["id"], id=r["id"], source="ai", is_unified=True,
            db_type="ai", db_type_display=_disp("ai"),
            task_name=r.get("plan_name") or "计划 %s" % (r.get("plan_id") or "-"),
            biz_label=r.get("plan_name") or "-",
            backup_type="full", backup_type_display="全量",
            backup_mode="snapshot", backup_mode_display="快照",
            status=st,
            started_at=r.get("created_at") or "",
            finished_at=r.get("created_at") or "",
            size_bytes=int(r.get("total_bytes") or 0),
            backup_path=r.get("artifact_path") or "",
            message=r.get("message") or "",
            file_count=r.get("layer_count"),
            detail="一致性 %s / Epoch %s" % (r.get("consistency") or "-", r.get("epoch") or "-"),
            src_url="/ai_backup", src_label="AI 模型备份",
        ))
    return out


# ---------------------------------------------------------------- 主入口
def list_union(task_id=None, keyword=None, policy_id=None, db_type=None,
               sources=None, limit=PER_SOURCE_LIMIT) -> list:
    """合并多张记录表并按时间倒序返回（前端再按类型/状态/分页处理）。

    ``db_type`` 指向某个异源类型（os/vm/netdev/ai）时只查那一张表；
    指向具体库型时只查 backup_records——避免为一次库表筛选去扫四张无关表。
    """
    want = [str(s).strip().lower() for s in (sources or []) if str(s).strip()] or list(SOURCES)
    only = None
    if db_type:
        first = str(db_type).split(",")[0].strip().lower()
        if first in ("os", "vm", "netdev", "ai"):
            only = first
            want = [only]
        elif "backup" in want:
            want = ["backup"]

    rows = []
    if (only is None) and ("backup" in want):
        rows.extend(_from_backup(task_id, keyword, policy_id, db_type))
    if "os" in want:
        rows.extend(_from_os())
    if "vm" in want:
        rows.extend(_from_vm())
    if "netdev" in want:
        rows.extend(_from_netdev())
    if "ai" in want:
        rows.extend(_from_ai())

    # 关键字只作用于异源行：backup_records 的 keyword 已在 SQL 里生效，
    # 这里补上任务名 / 主机 / 业务系统 / 保护范围的模糊匹配，避免「选了类型再搜索」时
    # 其它来源的记录完全不受搜索框影响。
    kw = str(keyword or "").strip().lower()
    if kw:
        def _hit(r):
            if r.get("source") == "backup":
                return True
            blob = " ".join(str(r.get(k) or "") for k in
                            ("task_name", "host_raw", "host_ip", "biz_system",
                             "biz_label", "detail", "backup_path"))
            return kw in blob.lower()
        rows = [r for r in rows if _hit(r)]

    if task_id:
        rows = [r for r in rows if r.get("source") == "backup"]

    rows.sort(key=lambda r: _ts_key(r.get("started_at") or r.get("finished_at")),
              reverse=True)
    return rows[:limit]


def list_os_restores(keyword=None, limit=PER_SOURCE_LIMIT) -> list:
    """操作系统恢复作业（os_backup_records.kind='restore'），供「恢复记录」页统一展示。

    字段按 restore_records 的消费者口径对齐（db_type_display / target_db / started_at…），
    ``id`` 用字符串 ``os:<id>`` 以免与 restore_records 的自增 id 撞号——前端必须按
    ``is_unified`` 禁用批量操作，并把「查看」指向操作系统记录日志接口。
    """
    rows = db.query(
        "SELECT id,label,source_root,archive_path,status,size_bytes,file_count,checksum,"
        "created_at,finished_at,started_at,duration_sec,host_key,platform,message,"
        "error_detail,target_root FROM os_backup_records"
        " WHERE COALESCE(kind,'backup')='restore' ORDER BY id DESC LIMIT ?",
        (limit,))
    kw = str(keyword or "").strip().lower()
    out = []
    for r in rows:
        row = {
            "id": "os:%s" % r["id"], "source": "os", "is_unified": True,
            "record_id": r["id"],
            "db_type": "os", "db_type_display": _disp("os"),
            "task_name": r.get("label") or "操作系统恢复",
            "biz_system": "", "biz_label": r.get("label") or "-",
            "host_ip": _host_ip(r.get("host_key")),
            "target_host": r.get("host_key") or "本机",
            "target_db": r.get("target_root") or "-",
            "backup_started_at": None,
            "started_at": r.get("started_at") or r.get("created_at") or "",
            "finished_at": r.get("finished_at") or "",
            "duration_sec": r.get("duration_sec"),
            "status": str(r.get("status") or "").lower(),
            "message": r.get("message") or r.get("error_detail") or "",
            "operator": "-",
            "restored_size_bytes": int(r.get("size_bytes") or 0),
            # 供「恢复数据量」列直接显示（口径=归档产物大小，不是恢复后实测库容）
            "restored_size_human": db.human_size(int(r.get("size_bytes") or 0)),
            "restored_tables": None, "restored_rows": None,
            "restored_measured_at": None,
            "restored_measure_note": "操作系统恢复的产物口径为归档大小，未做目标端实测",
        }
        if kw and kw not in " ".join(str(row.get(k) or "") for k in
                                      ("task_name", "biz_label", "host_ip",
                                       "target_db", "message")).lower():
            continue
        out.append(row)
    return out


def source_counts() -> dict:
    """各来源真实条数（给页面下拉显示「操作系统(6)」这类提示，避免用户以为没数据）。"""
    out = {"backup": 0, "os": 0, "vm": 0, "netdev": 0, "ai": 0}
    for key, sql in (
        ("backup", "SELECT COUNT(*) AS n FROM backup_records"),
        ("os", "SELECT COUNT(*) AS n FROM os_backup_records"),
        ("vm", "SELECT COUNT(*) AS n FROM vm_recovery_points"),
        ("netdev", "SELECT COUNT(*) AS n FROM netdev_backups"),
        ("ai", "SELECT COUNT(*) AS n FROM ai_backup_records"),
    ):
        try:
            r = db.query_one(sql)
            out[key] = int(r["n"]) if r else 0
        except Exception:
            out[key] = 0
    return out
