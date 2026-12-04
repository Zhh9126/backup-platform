# -*- coding: utf-8 -*-
"""写端点 → RBAC 权限点统一映射（全站兜底，替代逐端点手写装饰器）。

背景
----
全站有 239 个唯一写端点（另有 /api/v1 别名），逐条补 @permission_required
既不现实又容易漏。这里在 api_bp.before_request 统一按「一级模块 + 精确动作」
判定所需权限点；已有 @permission_required 的端点仍保有更细粒度的判定。

判定顺序
--------
1. 非写方法（GET/HEAD/OPTIONS）不检查。
2. 自助类精确豁免（改自己的密码）。
3. FORCE_CHECK：看起来像探测、实则有写副作用的端点强制校验权限。
4. 探测/预览/校验类：仅 POST + 末段为白名单动作词（精确匹配，不是子串），
   或命中显式正则，才豁免。DELETE/PUT/PATCH 一律不豁免。
5. 精确动作覆盖（如 /tasks/<id>/run → backup.run）。
6. 一级模块前缀映射；未覆盖时回落 system.settings 并记 WARNING（不静默放行）。

诚实边界：这是「菜单级权限」兜底，不替代高危操作的双闸（验证码/确认）。
"""
import logging
import re

logger = logging.getLogger("aidbm.perm_map")

WRITE_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})
_V1_PREFIX = "/api/v1/"


def normalize(path: str) -> str:
    """/api/v1/xxx 与 /api/xxx 视为同一端点。"""
    if path.startswith(_V1_PREFIX):
        return "/api/" + path[len(_V1_PREFIX):]
    return path or ""


# ---- 一级模块（/api/<seg>）→ 权限点，覆盖 url_map 全部写端点 ----
SEGMENT_PERMS = {
    # 备份管理
    "tasks": "backup.task.manage",
    "test-records": "system.settings",
    "os-backup": "backup.task.manage",
    # 源端资源保护配置（阈值/开关）属系统级设置
    "source-guard": "system.settings",
    # 无备份目录扫描恢复（pull 会拉回数据，按任务管理权限校验）
    "scan-fs": "backup.task.manage",
    "file-sync": "backup.task.manage",
    "file-migrate": "dr.migration.manage",
    # 卷级持续保护：注册/启停/抓点属任务管理；「恢复到时间点」按恢复权限（见 ACTION_RULES）
    "volume-cdp": "backup.task.manage",
    # 块设备备份 / 即时挂载 / 资源标签：此前无映射，落 system.settings 兜底，
    # 等于「能改系统设置的人就能发起块级恢复」，权限面过大。
    "block": "backup.task.manage",
    "instant-mount": "restore.run",
    "tags": "backup.task.manage",
    "hosts": "backup.task.manage",
    "vm": "backup.task.manage",
    # 容器化负载（Docker/K8s）：与备份任务同一权限面
    "container": "backup.task.manage",
    # 平台侧 SQL 导出：只读取数导出，按备份任务管理权限（含删除产物）
    "sql-export": "backup.task.manage",
    "netdev": "backup.task.manage",
    "synology": "backup.task.manage",
    # 2026-11-29 补齐（权限映射缺口 = 停用功能后接口仍可写，属安全问题）：
    #   - NDMP（NAS 带外）与 AI 模型备份：同属备份任务权限面
    "ndmp": "backup.task.manage",
    "ai-backup": "backup.task.manage",
    #   - 对外 Open API：写操作等同触发备份/恢复，恢复另受「允许触发恢复」开关约束
    "open": "backup.task.manage",
    #   - 通知中心：任何登录用户都要能标记已读（自身收件箱），不设管理权限
    "notifications": "backup.task.view",
    #   - 传输通道 / 客户机防护 / 云网关 / 按需读 / 块加密：系统级能力配置
    "transport": "system.settings",
    "client-guard": "system.settings",
    "cloud-gateway": "backup.storage.manage",
    "demandread": "backup.task.manage",
    # 客户机暂存残留扫描/清理（会删客户机文件，按任务管理权限校验）
    "stage": "backup.task.manage",
    # silog 日志分析对接（外送/回补属系统级行为配置）
    "silog": "system.settings",
    "blob-crypto": "security.manage",
    # 接口对接中心（外联第三方接口，按系统设置权限校验）
    "integration": "system.settings",
    "integration-tasks": "system.settings",
    "win-protect": "backup.task.manage",
    "records": "backup.task.manage",
    "backup-cleanup": "backup.task.manage",
    "policy": "backup.policy.manage",
    "storage": "backup.storage.manage",
    "storage-networks": "backup.storage.manage",
    "host-tuning": "backup.storage.manage",
    "bw-broker": "backup.storage.manage",
    "chunk-store": "backup.storage.manage",
    "sandbox": "backup.task.manage",
    "nas": "backup.storage.manage",
    "lifecycle": "backup.storage.manage",
    "dedup": "backup.storage.manage",
    "tape": "backup.storage.manage",
    "pool": "backup.storage.manage",
    "remote-pull": "backup.storage.manage",
    "object-storage": "backup.storage.manage",
    "synthesize": "backup.storage.manage",
    "plugins": "backup.plugins.manage",
    "db-adapters": "backup.dbtypes.manage",
    "jdbc": "backup.dbtypes.manage",
    "rt": "rt.manage",
    "cdc": "rt.manage",
    # 恢复
    "restores": "restore.run",
    "recovery": "restore.run",
    "restore-test-reports": "restore.verify.manage",
    "restore-verify-policies": "restore.verify.manage",
    "oracle-txn": "restore.run",
    # 数据对比 / 价值挖掘
    "data-compare-tasks": "data_compare.run",
    "data-compare-reports": "data_compare.run",
    "datamining": "data_compare.run",
    # 部署
    "deploy": "deploy.manage",
    # 灾备
    "migration": "dr.migration.manage",
    "migration-plans": "dr.migration.manage",
    "db-migrate": "dr.migration.manage",
    "migration-protection-plans": "dr.migration.manage",
    "sync": "dr.sync.manage",
    "sync-tasks": "dr.sync.manage",
    "disaster-links": "dr.link.manage",
    "dr-dns": "dr.link.manage",
    "dr": "dr.link.manage",
    "runbooks": "dr.link.manage",
    "runbook-runs": "dr.link.manage",
    "dr-inspections": "inspection.manage",
    "clone": "dr.clone.manage",
    "vdb": "dr.clone.manage",
    # 运维
    "drills": "inspection.manage",
    "inspection": "inspection.manage",
    "agent": "agent.use",
    "agents": "agent.use",
    # Agent 执行器插件（安装/调用）同属 Agent 能力面；此前漏配会落到
    # system.settings 兜底并刷 WARNING，门禁也会判未映射。
    "agent-plugins": "agent.use",
    "ai-plans": "agent.use",
    "rag-kb": "agent.use",
    "alerts": "alert.manage",
    "notify-config": "alert.manage",
    "logs": "system.settings",
    "itsm": "system.settings",
    # 系统 / 安全
    "system": "system.settings",
    "settings": "system.settings",
    "brand": "system.settings",
    "scheduler": "system.settings",
    "meta-db": "system.settings",
    "rbac": "users.manage",
    "tokens": "security.manage",
    "webhooks": "security.manage",
    "op-guard": "security.manage",
    "access-keys": "security.manage",
    "snmp": "security.manage",
    "pool-crypto": "security.manage",
    "ransomware": "system.settings",
}

# ---- 自助类：任何登录用户都不需要额外权限点 ----
SELF_SERVICE = frozenset({
    "/api/rbac/me/password",
    # 通知中心：标记已读/未读、删除自己的通知属自服务，不设管理权限
    "/api/notifications",
    "/api/notifications/read",
    "/api/notifications/unread",
})

# ---- 看似探测、实则有写副作用：必须校验权限（优先于豁免） ----
FORCE_CHECK = tuple(re.compile(p) for p in (
    r"^/api/meta-db/(test|plan|migrate|rollback)$",
    r"^/api/datamining/(export|scan|classify)$",
    # 磁带显式写后校验会 rewind/扫描物理带位，不是只读探测
    r"^/api/tape/verify$",
    # 迁移的 verify / dry-run 会写 phases_json 或 verified 标记，不是只读探测
    r"^/api/(migration|db-migrate|migration-plans|migration-protection-plans)/\d+/(verify|dry-run)$",
    # 同步任务的 validate / verify 有写副作用，不能因动作词被豁免
    r"^/api/sync-tasks/\d+/(validate|verify)$",
))

# ---- 精确动作覆盖：按实际路径（数字 id）匹配 ----
ACTION_RULES = tuple((re.compile(p), perm) for p, perm in (
    (r"^/api/tasks/quick-backup$", "backup.run"),
    (r"^/api/tasks/\d+/run$", "backup.run"),
    (r"^/api/tasks/\d+/stop$", "backup.run"),
    # 剧本"定义"与"执行/审批"分权：三员分立不能被一级模块映射击穿
    # （否则只有 restore.run 的执行人反被 403，P1-12）
    (r"^/api/runbooks/\d+/run$", "restore.run"),
    (r"^/api/runbook-runs/\d+/(approve|stop)$", "restore.run"),
    # 防勒索扫描是只读探测（附带检测结论落库/隔离），operator 也要能发起
    (r"^/api/ransomware/(scan/\d+|scan-recent)$", "backup.task.manage"),
    # 把推荐窗口写入任务 cron 属于任务配置变更
    (r"^/api/source-guard/window/\d+/apply$", "backup.task.manage"),
    # 卷级 CDP 恢复到时间点：产物落盘属于恢复动作，按恢复权限校验（不被一级段降级）
    (r"^/api/volume-cdp/\d+/restore$", "restore.run"),
))

# ---- 只读语义动作词（POST 且为路径末段，精确相等；非子串匹配） ----
READ_ACTIONS = frozenset({
    "precheck", "restore-precheck", "preflight", "preview", "probe", "dry-run",
    "security-check", "verify", "check", "check-consistency",
    "takeover-check", "diff",
    "test", "test-connection", "test-ssh", "test-ftp", "batch-test",
    "resolve", "analyze", "estimate", "compare", "query", "search",
    "list-tables", "list-shares", "list-databases", "mask-preview",
    "badblock-check", "validate", "preview-rules", "health",
})

# ---- 额外豁免正则（末段是动态 id / 参数，动作词无法覆盖） ----
EXTRA_EXEMPT = tuple(re.compile(p) for p in (
    r"^/api/backup-cleanup/preview(/\d+)?$",
    r"^/api/sync-tasks/\d+/test/[^/]+$",
    r"^/api/sync/\d+/test/[^/]+$",
    r"^/api/db-adapters/preview$",
    r"^/api/object-storage/preview$",
    # 源端 CPU 实时采样是只读探测（会落一条负载样本，不改业务数据）
    r"^/api/source-guard/sample/\d+$",
    # 注意：/api/scan-fs/scan 曾在此豁免「只读探测」，2026-12-04 已移除——
    # 特殊恢复支持「请求里直填任意主机 + SSH 凭据」，仅登录即可调用等于给
    # 只读账号一个跳板；现统一走段权限 backup.task.manage。
))

DEFAULT_PERM = "system.settings"


def resolve(path: str, method: str):
    """返回 (所需权限点, 原因)。权限点为 None 表示豁免（仍需登录）。

    reason ∈ self_service / force_check / action / exempt / segment / fallback
    """
    if method not in WRITE_METHODS:
        return None, "read"
    p = normalize((path or "").rstrip("/") or "/")
    if p in SELF_SERVICE:
        return None, "self_service"
    if any(rx.match(p) for rx in FORCE_CHECK):
        perm = _segment_perm(p) or DEFAULT_PERM
        return perm, "force_check"
    if method == "POST":
        if any(rx.match(p) for rx in EXTRA_EXEMPT):
            return None, "exempt"
        if p.rsplit("/", 1)[-1] in READ_ACTIONS:
            return None, "exempt"
    for rx, perm in ACTION_RULES:
        if rx.match(p):
            return perm, "action"
    perm = _segment_perm(p)
    if perm:
        return perm, "segment"
    logger.warning("[perm_map] 写端点未配置权限映射，按 %s 兜底: %s %s",
                   DEFAULT_PERM, method, p)
    return DEFAULT_PERM, "fallback"


def _segment_perm(p: str):
    parts = p.split("/")
    if len(parts) < 3 or parts[1] != "api":
        return None
    return SEGMENT_PERMS.get(parts[2])
