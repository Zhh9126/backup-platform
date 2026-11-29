"""Paged recovery choices for databases, files/NAS, object storage and VM recovery points."""
import config
from core import db

# 恢复类型（2026-11-28 扩展）：数据库 / 文件与 NAS / 对象存储 / 虚拟机 /
# 操作系统 / AI 大模型 / 网络设备 —— 与左侧「数据恢复」二级菜单一一对应，
# 恢复入口统一收敛到恢复工作台，不再散落在各资源页。
CATEGORIES = ("db", "file", "obj", "vm", "os", "ai", "netdev")

# 文件/NAS 类：文件级负载 + 分布式文件(HDFS) + NAS 带外(NDMP)
_FILE_LIKE = tuple(config.FILE_LEVEL_BACKUP_TYPES) + (
    "nas", "hdfs", "ndmp",      # NAS / 分布式文件 / NDMP 带外
    "san", "tape",              # SAN 虚拟带库 / 磁带（存储侧产物，不是数据库）
)


def category_of(db_type: str) -> str:
    """db_type → 恢复分类（与 catalog 的 SQL CASE 保持同一口径）。"""
    t = str(db_type or "").strip().lower()
    if t in _FILE_LIKE:
        return "file"
    if t == "object_storage":
        return "obj"
    if t == "vm":
        return "vm"
    if t == "os":
        return "os"
    if t in ("ai", "ai_model", "llm", "ai_workload"):
        return "ai"
    if t in ("netdev", "network"):
        return "netdev"
    return "db"


def types_for_category(category: str) -> list:
    """某恢复分类下包含哪些 db_type（供 SQL `IN (...)` 过滤用）。"""
    cat = str(category or "").strip().lower()
    if not cat:
        return []
    known = set()
    try:
        from core.engines import supported_types
        known |= set(supported_types())
    except Exception:  # noqa: BLE001
        pass
    known |= set(_FILE_LIKE) | {"object_storage", "vm", "os", "ai", "netdev"}
    try:                    # 历史/外部写入的 db_type 也要归得进去（如 san）
        from core import db as _db
        for r in (_db.query("SELECT DISTINCT db_type FROM backup_records "
                            "WHERE COALESCE(db_type,'')<>''") or []):
            known.add(str(r["db_type"]).strip().lower())
    except Exception:  # noqa: BLE001
        pass
    out = sorted(t for t in known if category_of(t) == cat)
    # 老数据里可能出现的别名
    alias = {"ai": ["ai_model", "llm", "ai_workload"],
             "netdev": ["network"]}.get(cat, [])
    return sorted(set(out) | set(alias))
# 文件级产物归入「文件与 NAS」恢复通道：本地目录 / 群晖 NAS / Docker 容器 /
# K8s 命名空间 / SAN LAN-Free（恢复目标是目录或磁带回写目录，不是数据库）。
# 类型清单统一取自 config.FILE_LEVEL_BACKUP_TYPES，避免新增负载类型后
# 被误判成数据库恢复点、要求用户填「目标库名」（曾经只有 file/synology/nas 三种，
# docker/k8s/san 的记录会掉进 db 分类）。
_FILE_LEVEL_SQL = ",".join(
    "'%s'" % t for t in tuple(config.FILE_LEVEL_BACKUP_TYPES) + ("nas",))
_RECORD_CATEGORY = (
    "CASE WHEN COALESCE(NULLIF(r.db_type,''),t.db_type) IN (%s) THEN 'file' "
    "WHEN COALESCE(NULLIF(r.db_type,''),t.db_type)='object_storage' THEN 'obj' "
    "WHEN COALESCE(NULLIF(r.db_type,''),t.db_type)='os' THEN 'os' "
    "WHEN COALESCE(NULLIF(r.db_type,''),t.db_type) IN "
    "     ('ai','ai_model','llm','ai_workload') THEN 'ai' "
    "WHEN COALESCE(NULLIF(r.db_type,''),t.db_type) IN ('netdev','network') "
    "     THEN 'netdev' "
    "ELSE 'db' END" % _FILE_LEVEL_SQL)
# 虚拟机恢复点单独在 vm_recovery_points 表；其余类型都从 backup_records 取
_RECORD_FILTER = ("r.status='success' AND COALESCE(r.is_simulated,0)=0 "
                  "AND COALESCE(NULLIF(r.db_type,''),t.db_type,'')<>'vm'")
_RECORD_FROM = "FROM backup_records r LEFT JOIN backup_tasks t ON t.id=r.task_id "
_VM_FROM = ("FROM vm_recovery_points r JOIN vm_protected p ON p.id=r.vm_id "
            "LEFT JOIN vm_hypervisors h ON h.id=p.hypervisor_id ")
_VM_FILTER = ("COALESCE(r.is_simulated,0)=0 AND COALESCE(r.artifact_path,'')<>'' "
              "AND (COALESCE(r.expires_at,'')='' OR r.expires_at>?)")


def catalog(category="db", keyword="", page=1, size=8, record_id=None, rp_id=None):
    if category not in CATEGORIES:
        raise ValueError("恢复类型无效")
    page, size = max(1, int(page)), max(1, min(50, int(size)))
    now = db.now_iso()
    counts = dict.fromkeys(CATEGORIES, 0)
    for row in db.query("SELECT " + _RECORD_CATEGORY + " AS category, COUNT(*) AS n " +
                        _RECORD_FROM + "WHERE " + _RECORD_FILTER + " GROUP BY " + _RECORD_CATEGORY):
        counts[row["category"]] = row["n"]
    counts["vm"] = db.query_one("SELECT COUNT(*) AS n " + _VM_FROM + "WHERE " + _VM_FILTER, (now,))["n"]
    # AI 大模型：组恢复点（跨层一致的那一次运行）
    try:
        from core import ai_protection as _aip
        counts["ai"] = int((db.query_one(
            "SELECT COUNT(*) n FROM ai_backup_records WHERE status='success'")
            or {}).get("n") or 0)
    except Exception:  # noqa: BLE001 - 老库无该表
        counts["ai"] = 0
    # 网络设备：配置备份历史（netdev_backups）
    try:
        counts["netdev"] = int((db.query_one(
            "SELECT COUNT(*) n FROM netdev_backups WHERE status='success'")
            or {}).get("n") or 0)
    except Exception:  # noqa: BLE001
        counts["netdev"] = 0
    # 操作系统备份有独立记录表（不进 backup_records），单独统计
    try:
        counts["os"] = db.query_one(
            "SELECT COUNT(*) AS n FROM os_backup_records WHERE status='success' "
            "AND COALESCE(kind,'backup')='backup' "
            "AND COALESCE(archive_path,'')<>''")["n"]
    except Exception:  # noqa: BLE001 - 老库无该表时按 0
        counts["os"] = 0
    if rp_id:
        category = "vm"
    if record_id and not rp_id:
        linked = db.query_one("SELECT id FROM vm_recovery_points WHERE record_id=? "
                              "AND COALESCE(is_simulated,0)=0 ORDER BY id DESC LIMIT 1", (int(record_id),))
        if linked:
            rp_id, category = linked["id"], "vm"
    if record_id and not rp_id:
        row = db.query_one("SELECT " + _RECORD_CATEGORY + " AS category " + _RECORD_FROM +
                           "WHERE r.id=? AND " + _RECORD_FILTER, (int(record_id),))
        if row:
            category = row["category"]
    where, args = [], []
    if category == "vm":
        select = ("SELECT r.id AS source_id,r.vm_id,r.record_id,r.task_id,r.pit_at AS created_at,"
                  "r.size_bytes,r.verified,r.checksum,r.rp_type AS mode,p.vm_name AS name,"
                  "p.node AS source,h.provider,p.vm_ref AS source_db ")
        source, base_filter = _VM_FROM, _VM_FILTER
        args.append(now)
        if rp_id:
            where.append("r.id=?")
            args.append(int(rp_id))
        if keyword:
            where.append("(LOWER(p.vm_name) LIKE ? OR LOWER(p.node) LIKE ? OR CAST(r.id AS TEXT)=?)")
            args.extend(["%" + keyword.lower() + "%"] * 2 + [keyword])
    elif category == "ai":
        # AI 大模型：一次「组运行」= 一个跨层一致恢复点
        try:                    # 老库首次访问时按需建表（幂等）
            from core import ai_protection as _aip2
            _aip2.init_schema()
        except Exception:  # noqa: BLE001
            pass
        select = ("SELECT r.id AS source_id,r.created_at,r.total_bytes AS size_bytes,"
                  "CASE WHEN COALESCE(r.ok,0)=1 THEN 1 ELSE 0 END AS verified,"
                  "'' AS checksum,'group' AS mode,'group' AS recorded_mode,"
                  "'ai' AS db_type,r.plan_name AS name,"
                  "COALESCE(r.consistency,'') AS source,"
                  "COALESCE(r.epoch,'') AS source_db,"
                  "COALESCE(r.artifact_path,'') AS backup_path,'' AS extra_options ")
        source = "FROM ai_backup_records r "
        base_filter = "r.status='success'"
        if record_id:
            where.append("r.id=?")
            args.append(int(record_id))
        if keyword:
            where.append("(LOWER(r.plan_name) LIKE ? OR LOWER(r.consistency) LIKE ? "
                         "OR CAST(r.id AS TEXT)=?)")
            args.extend(["%" + keyword.lower() + "%"] * 2 + [keyword])
    elif category == "netdev":
        # 网络设备：配置备份历史（设备配置文本，恢复到目录或推回设备）
        select = ("SELECT r.id AS source_id,r.created_at,r.file_size AS size_bytes,"
                  "0 AS verified,COALESCE(r.sha256,'') AS checksum,"
                  "'config' AS mode,'config' AS recorded_mode,'netdev' AS db_type,"
                  "COALESCE(NULLIF(r.device_name,''),r.device_ip) AS name,"
                  "COALESCE(r.device_ip,'') AS source,"
                  "COALESCE(r.target_location,'') AS source_db,"
                  "COALESCE(r.target_location,'') || '/' || "
                  "COALESCE(NULLIF(r.file_name,''),'') AS backup_path,"
                  "'' AS extra_options ")
        source = "FROM netdev_backups r "
        base_filter = "r.status='success'"
        if record_id:
            where.append("r.id=?")
            args.append(int(record_id))
        if keyword:
            where.append("(LOWER(r.device_name) LIKE ? OR LOWER(r.device_ip) LIKE ? "
                         "OR LOWER(r.file_name) LIKE ? OR CAST(r.id AS TEXT)=?)")
            args.extend(["%" + keyword.lower() + "%"] * 3 + [keyword])
    elif category == "os":
        # 操作系统备份：记录在 os_backup_records（独立表），恢复走
        # /api/os-backup/restore（archive_path + target_root），不能当普通
        # backup_records 恢复（那张表里没有它）。
        select = ("SELECT r.id AS source_id,r.created_at,r.size_bytes,"
                  "0 AS verified,COALESCE(r.checksum,'') AS checksum,"
                  "'logical' AS mode,'logical' AS recorded_mode,'os' AS db_type,"
                  "r.label AS name,r.label AS task_name,"
                  "COALESCE(r.source_root,'') AS source,"
                  "COALESCE(r.host_key,'') AS source_db,"
                  "r.archive_path AS backup_path,'' AS extra_options ")
        source, base_filter = "FROM os_backup_records r ", (
            "r.status='success' AND COALESCE(r.kind,'backup')='backup' "
            "AND COALESCE(r.archive_path,'')<>''")
        if record_id:
            where.append("r.id=?")
            args.append(int(record_id))
        if keyword:
            where.append("(LOWER(r.label) LIKE ? OR LOWER(r.source_root) LIKE ? "
                         "OR CAST(r.id AS TEXT)=?)")
            args.extend(["%" + keyword.lower() + "%"] * 2 + [keyword])
    else:
        select = ("SELECT r.id AS source_id,r.task_id,r.started_at AS created_at,r.size_bytes,r.verified,"
                  "r.checksum,COALESCE(NULLIF(r.backup_mode,''),t.backup_mode,'') AS mode,r.backup_mode AS recorded_mode,"
                  "r.backup_type,COALESCE(NULLIF(r.db_type,''),t.db_type) AS db_type,"
                  "COALESCE(NULLIF(t.biz_system,''),t.name,'已删除任务') AS name,t.name AS task_name,"
                  "t.host AS source,t.db_name AS source_db,t.extra_options ")
        source, base_filter = _RECORD_FROM, _RECORD_FILTER + " AND " + _RECORD_CATEGORY + "=?"
        args.append(category)
        if record_id:
            where.append("r.id=?")
            args.append(int(record_id))
        if keyword:
            where.append("(LOWER(COALESCE(NULLIF(t.biz_system,''),t.name,'')) LIKE ? OR LOWER(t.host) LIKE ? "
                         "OR LOWER(t.db_name) LIKE ? OR CAST(r.id AS TEXT)=?)")
            args.extend(["%" + keyword.lower() + "%"] * 3 + [keyword])
    filters = "WHERE " + base_filter + "".join(" AND " + item for item in where)
    total = db.query_one("SELECT COUNT(*) AS n " + source + filters, tuple(args))["n"]
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    rows = db.query(select + source + filters + " ORDER BY r.id DESC LIMIT ? OFFSET ?",
                    tuple(args) + (size, (page - 1) * size))
    items = []
    for row in rows:
        row = dict(row)
        if category == "obj":
            import json
            try:
                options = json.loads(row.get("extra_options") or "{}")
                row["provider"] = options.get("os_provider") or options.get("provider") or "s3"
            except (TypeError, ValueError):
                row["provider"] = "s3"
        row.pop("extra_options", None)
        row["mode_inferred"] = category != "vm" and not row.pop("recorded_mode", None)
        row.update(category=category, key=category + ":" + str(row["source_id"]),
                   checksum_present=bool(row.pop("checksum", None)))
        items.append(row)
    return {"category": category, "items": items, "counts": counts, "total": total,
            "page": page, "pages": pages, "size": size}
