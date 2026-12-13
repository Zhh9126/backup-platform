# -*- coding: utf-8 -*-
"""一、二级菜单授权，复用功能开关与已有操作权限。"""
from urllib.parse import urlsplit, parse_qs

CATALOG = [
    {'id': 'dashboard', 'name': '仪表看板', 'path': '/', 'parent': None, 'section': '系统概览', 'permission': 'dashboard.view', 'feature': 'dashboard'},
    {'id': 'hosts', 'name': '主机纳管', 'path': '/hosts', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'tasks', 'name': '库表数据', 'path': '/tasks', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'file_backup', 'name': '文件目录', 'path': '/file_backup', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'object_storage', 'name': '对象存储', 'path': '/object_storage', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'storage'},
    {'id': 'synology', 'name': '网络存储', 'path': '/synology', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'netdev', 'name': '网络设备', 'path': '/netdev', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'os_backup', 'name': '操作系统', 'path': '/os-backup', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'vm', 'name': '虚机平台', 'path': '/vm', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'vm'},
    {'id': 'container', 'name': '容器集群', 'path': '/container', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'ai_backup', 'name': 'AI 模型', 'path': '/ai_backup', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'rag_backup', 'name': '知识库', 'path': '/rag_backup', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'storageNavParent', 'name': '存储管理', 'parent': None, 'path': None, 'section': '备份管理'},
    {'id': 'storage_media', 'name': '介质总览', 'path': '/storage-media', 'parent': 'storageNavParent', 'section': '备份管理', 'permission': 'backup.storage.manage', 'feature': 'storage'},
    {'id': 'storage', 'name': '存储设备', 'path': '/storage', 'parent': 'storageNavParent', 'section': '备份管理', 'permission': 'backup.storage.manage', 'feature': 'storage'},
    {'id': 'tape', 'name': '磁带管理', 'path': '/tape', 'parent': 'storageNavParent', 'section': '备份管理', 'permission': 'backup.storage.manage', 'feature': 'storage'},
    {'id': 'protection', 'name': '备份策略', 'path': '/protection', 'parent': None, 'section': '备份管理', 'permission': 'backup.policy.manage', 'feature': 'policy'},
    {'id': 'rtNavParent', 'name': '实时备份', 'parent': None, 'path': None, 'section': '备份管理'},
    {'id': 'realtime', 'name': '库表数据', 'path': '/realtime', 'parent': 'rtNavParent', 'section': '备份管理', 'permission': 'rt.manage', 'feature': 'realtime'},
    {'id': 'file_sync', 'name': '文件同步', 'path': '/file-sync', 'parent': 'rtNavParent', 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'win_protect', 'name': '终端防护', 'path': '/win-protect', 'parent': 'rtNavParent', 'section': '备份管理', 'permission': 'backup.task.manage', 'feature': 'backup_task'},
    {'id': 'volume_cdp', 'name': '卷级保护', 'path': '/volume_cdp', 'parent': None, 'section': '备份管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'rcNavParent', 'name': '数据恢复', 'parent': None, 'path': None, 'section': '恢复管理'},
    {'id': 'restore_db', 'name': '库表恢复', 'path': '/restore?cat=db', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'restore_file', 'name': '文件恢复', 'path': '/restore?cat=file', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'restore_obj', 'name': '对象恢复', 'path': '/restore?cat=obj', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'restore_vm', 'name': '虚机恢复', 'path': '/restore?cat=vm', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'restore_os', 'name': '主机恢复', 'path': '/restore?cat=os', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'restore_ai', 'name': '模型恢复', 'path': '/restore?cat=ai', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'restore_netdev', 'name': '设备恢复', 'path': '/restore?cat=netdev', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'restore_verify', 'name': '恢复校验', 'path': '/restore-verify', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'restore.verify.manage', 'feature': 'restore_verify'},
    {'id': 'scan_fs', 'name': '特殊恢复', 'path': '/scan-fs', 'parent': 'rcNavParent', 'section': '恢复管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'data_compare', 'name': '数据对比', 'path': '/data-compare', 'parent': None, 'section': '恢复管理', 'permission': 'data_compare.run', 'feature': 'data_compare'},
    {'id': 'deploy', 'name': '数据部署', 'path': '/deploy', 'parent': None, 'section': '恢复管理', 'permission': 'deploy.manage', 'feature': 'deploy'},
    {'id': 'records', 'name': '备份记录', 'path': '/records', 'parent': None, 'section': '记录管理', 'permission': 'backup.task.view', 'feature': 'backup_task'},
    {'id': 'restore_records', 'name': '恢复记录', 'path': '/restore_records', 'parent': None, 'section': '记录管理', 'permission': 'restore.run', 'feature': 'restore'},
    {'id': 'migNavParent', 'name': '数据迁移', 'parent': None, 'path': None, 'section': '灾备管理'},
    {'id': 'migration', 'name': '数据库迁移', 'path': '/migration', 'parent': 'migNavParent', 'section': '灾备管理', 'permission': 'dr.migration.manage', 'feature': 'migration'},
    {'id': 'file_migrate', 'name': '文件迁移', 'path': '/file-migrate', 'parent': 'migNavParent', 'section': '灾备管理', 'permission': 'dr.migration.manage', 'feature': 'migration'},
    {'id': 'sync', 'name': '数据同步', 'path': '/sync', 'parent': None, 'section': '灾备管理', 'permission': 'dr.sync.manage', 'feature': 'sync'},
    {'id': 'clone', 'name': '克隆服务', 'path': '/clone', 'parent': None, 'section': '灾备管理', 'permission': 'dr.clone.manage', 'feature': 'clone'},
    {'id': 'drNavParent', 'name': '容灾管理', 'parent': None, 'path': None, 'section': '灾备管理'},
    {'id': 'dr', 'name': '容灾总览', 'path': '/dr', 'parent': 'drNavParent', 'section': '灾备管理', 'permission': 'dr.link.manage', 'feature': 'dr_link'},
    {'id': 'dr_link', 'name': '容灾链路', 'path': '/dr-link', 'parent': 'drNavParent', 'section': '灾备管理', 'permission': 'dr.link.manage', 'feature': 'dr_link'},
    {'id': 'dr_switch', 'name': '一键切换', 'path': '/dr-switch', 'parent': 'drNavParent', 'section': '灾备管理', 'permission': 'dr.link.manage', 'feature': 'dr_link'},
    {'id': 'dr_inspection', 'name': '容灾巡检', 'path': '/dr-inspection', 'parent': 'drNavParent', 'section': '灾备管理', 'permission': 'dr.link.manage', 'feature': 'dr_link'},
    {'id': 'drills', 'name': '切换演练', 'path': '/drills', 'parent': 'drNavParent', 'section': '灾备管理', 'permission': 'dr.link.manage', 'feature': 'inspection'},
    {'id': 'runbook', 'name': '恢复剧本', 'path': '/runbook', 'parent': 'drNavParent', 'section': '灾备管理', 'permission': 'dr.link.manage', 'feature': 'dr_link'},
    {'id': 'agent', 'name': '智能助手', 'path': '/agent', 'parent': None, 'section': '运维设置', 'permission': 'agent.use', 'feature': 'ai_assistant'},
    {'id': 'opsNavParent', 'name': '运维监控', 'parent': None, 'path': None, 'section': '运维设置'},
    {'id': 'operations', 'name': '运营分析', 'path': '/operations', 'parent': 'opsNavParent', 'section': '运维设置', 'permission': 'operations.view', 'feature': 'logs'},
    {'id': 'inspection', 'name': '任务巡检', 'path': '/inspection', 'parent': 'opsNavParent', 'section': '运维设置', 'permission': 'inspection.manage', 'feature': 'inspection'},
    {'id': 'monitor', 'name': '任务监控', 'path': '/monitor', 'parent': 'opsNavParent', 'section': '运维设置', 'permission': 'inspection.manage', 'feature': 'inspection'},
    {'id': 'reports', 'name': '报表中心', 'path': '/reports', 'parent': 'opsNavParent', 'section': '运维设置', 'permission': 'inspection.manage', 'feature': 'inspection'},
    {'id': 'alert', 'name': '智能告警', 'path': '/alert', 'parent': 'opsNavParent', 'section': '运维设置', 'permission': 'alert.manage', 'feature': 'alert'},
    {'id': 'datamining', 'name': '数据挖掘', 'path': '/datamining', 'parent': 'opsNavParent', 'section': '运维设置', 'permission': 'alert.manage', 'feature': 'data_compare'},
    {'id': 'sysNavParent', 'name': '系统设置', 'parent': None, 'path': None, 'section': '运维设置'},
    {'id': 'settings', 'name': '系统参数', 'path': '/settings', 'parent': 'sysNavParent', 'section': '运维设置', 'permission': 'system.settings', 'feature': 'system'},
    {'id': 'ransomware', 'name': '数据安全', 'path': '/ransomware', 'parent': 'sysNavParent', 'section': '运维设置', 'permission': 'system.settings', 'feature': 'backup_task'},
    {'id': 'integration', 'name': '接口对接', 'path': '/integration', 'parent': 'sysNavParent', 'section': '运维设置', 'permission': 'system.settings', 'feature': 'system'},
    {'id': 'agentless', 'name': 'Agent 管理', 'path': '/agentless', 'parent': 'sysNavParent', 'section': '运维设置', 'permission': 'backup.task.view', 'feature': 'agent'},
    {'id': 'plugins', 'name': '备份插件', 'path': '/plugins', 'parent': 'sysNavParent', 'section': '运维设置', 'permission': 'backup.plugins.manage', 'feature': 'plugins'},
    {'id': 'users', 'name': '用户管理', 'path': '/users', 'parent': 'sysNavParent', 'section': '运维设置', 'permission': 'users.manage', 'feature': 'system'},
    {'id': 'logs', 'name': '系统日志', 'path': '/logs', 'parent': 'sysNavParent', 'section': '运维设置', 'permission': 'logs.view', 'feature': 'logs'},
]

BY_ID = {m["id"]: m for m in CATALOG}
LEAVES = {m["id"] for m in CATALOG if m.get("path")}
ADMIN_RECOVERY = {"settings", "users", "dashboard"}


def catalog():
    return [dict(m) for m in CATALOG]


def expand(ids):
    selected = set(ids) & LEAVES
    selected.update(m["id"] for m in CATALOG if m.get("parent") in ids)
    return selected


def normalize(data):
    """仅保存明确的布尔开关与已登记菜单，空列表表示明确拒绝。"""
    if not isinstance(data, dict):
        raise ValueError("菜单权限配置必须为对象")
    out = {"enabled": {}, "roles": {}, "users": {}}
    enabled = data.get("enabled", {})
    if not isinstance(enabled, dict):
        raise ValueError("菜单启用配置必须为对象")
    for key, value in enabled.items():
        if key not in BY_ID or not isinstance(value, bool):
            raise ValueError("菜单开关包含无效菜单或非布尔值")
        for mid in expand([key]):
            out["enabled"][mid] = value
    for field in ("roles", "users"):
        entries = data.get(field, {})
        if not isinstance(entries, dict):
            raise ValueError("菜单分配必须为对象")
        for key, ids in entries.items():
            if not isinstance(ids, list) or any(not isinstance(i, str) or i not in BY_ID for i in ids):
                raise ValueError("菜单分配包含无效菜单")
            if field == "roles":
                from core.rbac import VALID_ROLES
                if key not in VALID_ROLES:
                    raise ValueError("未知角色")
            out[field][str(key)] = sorted(expand(ids))
    out["enabled"]["dashboard"] = True
    return out


def defaults(user):
    from core import rbac
    perms = rbac.effective_permissions(user)
    return {m["id"] for m in CATALOG if m.get("path") and
            (user.get("role") == "admin" or m["permission"] in perms)} | {"dashboard"}


def allowed(user):
    from core import features
    if not user:
        return set()
    cfg = features.get_config()
    menus = cfg.get("menus") or {}
    role, name = user.get("role"), user.get("username")
    users, roles = menus.get("users", {}), menus.get("roles", {})
    if name in users:
        selected = expand(users[name])
    elif role in roles:
        selected = expand(roles[role])
    else:
        selected = defaults(user)
    explicit = name in users or role in roles
    active = features.enabled_features() if explicit else features.allowed_features(user)
    enabled = menus.get("enabled", {})
    selected = {mid for mid in selected if enabled.get(mid, True) and
                BY_ID[mid].get("feature") in active}
    selected.add("dashboard")
    if role == "admin":
        selected |= ADMIN_RECOVERY
    return selected


def for_page(url):
    parts = urlsplit(url)
    path = parts.path.rstrip("/") or "/"
    if path == "/screen":
        return "dashboard"
    if path == "/restore":
        cat = parse_qs(parts.query).get("cat", ["db"])[0]
        return "restore_" + cat if "restore_" + cat in LEAVES else "restore_db"
    aliases = {"/remote-pull": "storage", "/sql-export": "datamining",
               "/cdc": "realtime", "/rt-timeline": "realtime",
               "/vdb": "clone", "/db-adapters": "plugins", "/test-records": "restore_verify"}
    if path in aliases:
        return aliases[path]
    return next((m["id"] for m in CATALOG if m.get("path") == path), None)


# 独立业务 API 与一、二级菜单对应。共享的只读选项接口列出业务调用方。
API_MENUS = {
    "file-migrate": ["file_migrate"], "db-migrate": ["migration"],
    "migration-plans": ["migration"], "migration": ["migration"],
    "migration-protection-plans": ["migration"], "sync-tasks": ["sync"], "sync": ["sync"],
    "file-sync": ["file_sync"], "volume-cdp": ["volume_cdp"],
    "vm": ["vm"], "container": ["container"],
    "os-backup": ["os_backup"], "ai-plans": ["ai_backup"],
    "ai-backup": ["ai_backup"], "rag-kb": ["rag_backup"],
    "netdev": ["netdev"], "synology": ["synology"],
    "win-protect": ["win_protect"], "policy": ["protection"],
    "storage": ["storage", "storage_media"], "tape": ["tape"], "pool": ["storage"],
    "chunk-store": ["storage"], "remote-pull": ["storage"],
    "object-storage": ["object_storage"],
    "clone": ["clone"], "vdb": ["clone"], "deploy": ["deploy"],
    "data-compare-tasks": ["data_compare"], "data-compare-reports": ["data_compare"],
    "data-compare-stats": ["data_compare"], "datamining": ["datamining"],
    "sql-export": ["datamining", "tasks"],
    "rt": ["realtime"], "cdc": ["realtime"], "scan-fs": ["scan_fs"],
    "restore-verify-policies": ["restore_verify"], "restore-verify-stats": ["restore_verify"],
    "test-records": ["restore_verify"], "restore-test-reports": ["restore_verify"],
    "disaster-links": ["dr_link"], "dr-dns": ["dr_link"], "dr-inspections": ["dr_inspection"],
    "drills": ["drills"], "runbooks": ["runbook"], "runbook-runs": ["runbook"],
    "inspection": ["inspection"], "job-monitor": ["monitor"], "db-monitor": ["monitor"],
    "report-center": ["reports"], "operations": ["operations"],
    "logs": ["logs"], "alerts": ["alert"], "notify-config": ["alert", "settings"],
    "agent": ["agent"], "agents": ["agentless"], "agentless": ["agentless"],
    "agent-plugins": ["agentless"], "plugins": ["plugins"], "jdbc": ["plugins"],
    "db-adapters": ["plugins"], "integration": ["integration"], "itsm": ["integration"],
    "ransomware": ["ransomware"], "source-guard": ["settings"],
    "system": ["settings"], "settings": ["settings"], "tokens": ["settings"],
    "webhooks": ["settings"], "access-keys": ["settings"], "snmp": ["settings"],
    "scheduler": ["settings"], "meta-db": ["settings"], "op-guard": ["settings"],
}
RESTORE_MENUS = ["restore_" + c for c in ("db", "file", "obj", "vm", "os", "ai", "netdev")]


def for_api(path, method="GET"):
    """按资源归属校验，v1 别名使用同一套映射。"""
    from flask import has_request_context, request
    path = path.replace("/api/v1/", "/api/", 1)
    parts = path.removeprefix("/api/").strip("/").split("/")
    segment = parts[0]
    if segment in ("vm", "os-backup", "netdev", "synology", "object-storage", "ai-backup"):
        restore_category = {"vm": "vm", "os-backup": "os", "netdev": "netdev",
                            "synology": "file", "object-storage": "obj", "ai-backup": "ai"}[segment]
        if any(action in parts[1:] for action in ("restore", "restore-plan", "restore-precheck")):
            return ["restore_" + restore_category]
    if segment == "rbac":
        if path.startswith("/api/rbac/me/") or path in ("/api/rbac/me", "/api/rbac/password", "/api/rbac/change-password"):
            return []
        return ["settings"] if len(parts) > 1 and parts[1] in (
            "features", "password-policy", "password-change-policy") else ["users"]
    if segment == "dr":
        if len(parts) > 1 and parts[1] in ("switch", "failover", "failback"):
            return ["dr_switch"]
        return ["dr", "dr_link", "dr_switch"]
    if segment in ("recovery", "restores", "targets", "instant-mount"):
        cat = request.args.get("category", "") if has_request_context() else ""
        if segment == "recovery" and not cat:
            cat = "db"
        if has_request_context() and method != "GET":
            body = request.get_json(silent=True) or {}
            record_id = body.get("record_id")
            if record_id:
                from core import models, recovery_catalog
                record = models.get_record(record_id)
                if record:
                    task = models.get_task(record.get("task_id")) or {}
                    cat = recovery_catalog.category_of(record.get("db_type") or task.get("db_type"))
        if cat and "restore_" + cat in LEAVES:
            return ["restore_" + cat]
        return RESTORE_MENUS + (["restore_records"] if method == "GET" else [])
    if segment == "hosts":
        if method == "GET":
            return ["hosts", "tasks", "file_backup", "synology", "netdev", "os_backup",
                    "vm", "container", "ai_backup", "rag_backup", "volume_cdp", "clone",
                    "migration", "file_migrate", "sync", "file_sync", "deploy"] + RESTORE_MENUS
        return ["hosts"]
    if segment == "records":
        return (["records", "clone", "data_compare"] + RESTORE_MENUS
                if method == "GET" else ["records"])
    if segment == "tasks":
        if method == "GET":
            return ["tasks", "file_backup", "object_storage", "clone", "sync", "migration"] + RESTORE_MENUS
        body = (request.get_json(silent=True) or {}) if has_request_context() else {}
        task = {}
        if len(parts) > 1 and parts[1].isdigit():
            from core import models
            task = models.get_task(int(parts[1])) or {}
        db_type = task.get("db_type") or body.get("db_type") or ""
        from core.recovery_catalog import category_of
        category = category_of(db_type)
        return [{"file": "file_backup", "obj": "object_storage", "os": "os_backup",
                 "vm": "vm", "ai": "ai_backup", "netdev": "netdev"}.get(category, "tasks")]
    return API_MENUS.get(segment, [])


def can_access(user, url, method="GET"):
    permitted = allowed(user)
    if url.startswith("/api/"):
        required = for_api(url, method)
        return not required or bool(permitted.intersection(required))
    mid = for_page(url)
    return mid is None or mid in permitted
