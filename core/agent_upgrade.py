# -*- coding: utf-8 -*-
"""Agent（执行器插件）版本检查与自动升级。

背景
----
Agent 是装在受保护主机上的**唯一常驻组件**，它自己还要承载 xtrabackup /
percona / mariabackup 等**依赖插件**。此前只有"一键安装"，装完之后：

* 平台不知道主机上是哪个版本（`agent_hosts.agent_version` 只有在能力自报时才写入）；
* 发布新版本包后，没有任何入口能批量升级，运维只能一台台重新点安装；
* 没有维护窗口/失败回滚/升级历史，几十台主机时完全不可运维。

本模块提供（全部真实执行，不伪造）：

1. **版本计划**：平台最新包版本 vs 每台纳管 Agent 自报版本 → 是否需要升级；
2. **执行升级**：复用 `agent_distribution.deploy(phase="install")`——它是幂等的
   覆盖安装，自带 **rollback 目录 + 失败自动回滚**（不重复造一套）；
3. **自动升级策略**：`off`（默认）/ `manual`（只出计划）/ `auto`（窗口内自动升级），
   支持维护窗口（如 02:00-05:00）与每批台数，避免业务高峰重启 Agent；
4. **升级历史**：`agent_upgrade_log` 表，记录 from/to/状态/耗时/原因。

依赖关系提醒：Agent 升级不会自动重装"备份依赖插件"（xtrabackup 等），
但平台侧插件分发（`api/plugins.py`）本身是幂等的，Agent 重启后会按需重新校验。
"""
import time
from typing import List, Optional

from core import db

#: 自动升级策略：off=不检查 manual=只出计划 auto=窗口内自动升级
CFG_AUTO = "agent_auto_upgrade"
#: 维护窗口（HH:MM-HH:MM，可跨零点），仅 auto 生效
CFG_WINDOW = "agent_upgrade_window"
#: 每批升级台数（串行执行，避免同时重启多台 Agent）
CFG_BATCH = "agent_upgrade_batch"

DEFAULT_WINDOW = "02:00-05:00"
DEFAULT_BATCH = 3


# --------------------------------------------------------------------- 配置
def _cfg(key: str, default: str = "") -> str:
    try:
        v = db.get_system_config(key)
        return default if v in (None, "") else str(v)
    except Exception:      # noqa: BLE001
        return default


def config_get() -> dict:
    mode = (_cfg(CFG_AUTO, "off") or "off").strip().lower()
    if mode not in ("off", "manual", "auto"):
        mode = "off"
    try:
        batch = max(1, min(int(_cfg(CFG_BATCH, str(DEFAULT_BATCH)) or DEFAULT_BATCH), 20))
    except (TypeError, ValueError):
        batch = DEFAULT_BATCH
    return {"mode": mode,
            "window": _cfg(CFG_WINDOW, DEFAULT_WINDOW) or DEFAULT_WINDOW,
            "batch": batch}


def config_set(mode: str = None, window: str = None, batch=None,
               operator: str = "") -> dict:
    if mode is not None:
        mode = str(mode).strip().lower()
        if mode not in ("off", "manual", "auto"):
            raise ValueError("自动升级策略只能是 off / manual / auto")
        db.set_system_config(CFG_AUTO, mode)
    if window is not None:
        window = str(window).strip()
        if window and not _parse_window(window):
            raise ValueError("维护窗口格式应为 HH:MM-HH:MM（如 02:00-05:00）")
        db.set_system_config(CFG_WINDOW, window or DEFAULT_WINDOW)
    if batch is not None:
        try:
            b = max(1, min(int(batch), 20))
        except (TypeError, ValueError):
            raise ValueError("每批台数需为 1..20 的整数")
        db.set_system_config(CFG_BATCH, str(b))
    cfg = config_get()
    db.add_log("INFO", "agent-upgrade",
               "%s 修改 Agent 升级策略：mode=%s window=%s batch=%s"
               % (operator or "-", cfg["mode"], cfg["window"], cfg["batch"]))
    return cfg


def _parse_window(text: str):
    """``HH:MM-HH:MM`` → (start_minutes, end_minutes)；非法返回 None。"""
    try:
        a, b = str(text or "").split("-", 1)
        h1, m1 = (int(x) for x in a.strip().split(":"))
        h2, m2 = (int(x) for x in b.strip().split(":"))
        if not (0 <= h1 <= 23 and 0 <= h2 <= 24 and 0 <= m1 <= 59 and 0 <= m2 <= 59):
            return None
        return h1 * 60 + m1, (h2 * 60 + m2) % (24 * 60)
    except Exception:      # noqa: BLE001
        return None


def in_window(now: Optional[float] = None) -> bool:
    """当前是否处于维护窗口内（支持跨零点，如 23:00-02:00）。"""
    win = _parse_window(_cfg(CFG_WINDOW, DEFAULT_WINDOW) or DEFAULT_WINDOW)
    if not win:
        return True                     # 窗口配置非法时不阻塞（宁可升级）
    lt = time.localtime(now or time.time())
    cur = lt.tm_hour * 60 + lt.tm_min
    start, end = win
    if start == end:
        return True
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end     # 跨零点


# --------------------------------------------------------------------- 版本
def _vt(v: str):
    """"1.2.3" → (1,2,3)；非数字段按 0 处理，保证可比较。"""
    out = []
    for part in str(v or "").strip().lstrip("vV").replace("-", ".").split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out + [0] * (3 - len(out)))[:3]


def latest() -> dict:
    """平台侧最新 Agent 包信息（版本/形态/摘要/平台版本）。"""
    from core import agent_distribution as ad
    try:
        man = ad.agent_manifest()
    except Exception as e:      # noqa: BLE001
        return {"ok": False, "version": "", "error": str(e)[:200]}
    return {"ok": True,
            "version": man.get("version") or "",
            "sha256": man.get("sha256") or "",
            "mode": man.get("mode") or "",
            "platform_version": man.get("platform_version") or ""}


def _ssh_host_for_agent(agent: dict) -> Optional[dict]:
    """按主机名找纳管 SSH 主机（升级要走 SSH 覆盖安装）。"""
    from core import ssh_hosts
    host = str(agent.get("hostname") or "").strip()
    if not host:
        return None
    for h in ssh_hosts.list_hosts(include_secret=True) or []:
        if str(h.get("hostname") or "").strip() == host:
            return h
    return None


def plan() -> dict:
    """版本计划：每台纳管 Agent 的当前版本、最新版本、是否需升级、能否升级。"""
    from core import agent_hosts
    lt = latest()
    if not lt.get("ok"):
        return {"ok": False, "error": "读取 Agent 包信息失败: %s" % lt.get("error"),
                "items": []}
    new_v = lt["version"]
    items: List[dict] = []
    for h in agent_hosts.list_hosts() or []:
        cur = str(h.get("agent_version") or "")
        ssh = _ssh_host_for_agent(h)
        need = bool(new_v) and (_vt(cur) < _vt(new_v))
        items.append({
            "agent_id": h.get("id"), "name": h.get("name"),
            "hostname": h.get("hostname"), "port": h.get("port"),
            "current": cur, "latest": new_v,
            "need_upgrade": need,
            "ssh_host_id": (ssh or {}).get("id"),
            "upgradable": bool(ssh),
            "reason": ("" if ssh else "未纳管同主机名的 SSH 主机，无法覆盖安装"),
            "last_check_at": h.get("last_check_at"),
            "enabled": bool(h.get("enabled")),
        })
    pend_plugins = {"ok": False, "total": 0, "items": []}
    try:
        pend_plugins = plugins_pending()
    except Exception:      # noqa: BLE001
        pass
    return {"ok": True, "latest": lt, "items": items,
            "pending": len([x for x in items if x["need_upgrade"] and x["upgradable"]]),
            "plugins_pending": pend_plugins.get("total") or 0,
            "plugins": (pend_plugins.get("items") or [])[:20],
            "config": config_get(), "in_window": in_window()}


# --------------------------------------------------------------------- 执行
def _ensure_log_table() -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS agent_upgrade_log ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " agent_id INTEGER, agent_name TEXT, hostname TEXT,"
        " from_version TEXT, to_version TEXT, status TEXT,"
        " message TEXT, operator TEXT, elapsed_sec REAL, created_at TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_agent_upgrade_agent "
               "ON agent_upgrade_log(agent_id, id)")


def _ssh_client(ssh_host: dict):
    """建立 SSH 连接（与部署入口一致：密码或私钥）。"""
    import paramiko
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    from core import ssh_hosts
    options = dict(hostname=ssh_host["hostname"],
                   port=int(ssh_host.get("port") or 22),
                   username=ssh_host.get("username") or "root",
                   timeout=20, allow_agent=False, look_for_keys=False)
    key = (ssh_hosts.load_pkey(ssh_host.get("private_key") or "")
           if ssh_host.get("private_key") else None)
    options.update({"pkey": key} if key is not None
                   else {"password": ssh_host.get("password") or ""})
    client.connect(**options)
    return client


def plugins_pending(host_id: Optional[int] = None) -> dict:
    """依赖插件（xtrabackup / percona / mariabackup 等）缺口。

    插件版本矩阵（`plugin_version_matrix`）本来就比对"已装版本 vs 期望版本"，
    这里只是把它接进 Agent 升级页/自动升级流程：Agent 升级后顺带把缺的、
    旧的插件补上（`plugin_installer.install` 幂等，装/升同一条通道）。
    """
    try:
        from core import plugin_version_matrix as pvm
        m = pvm.matrix(host_id)
    except Exception as e:      # noqa: BLE001
        return {"ok": False, "error": str(e)[:200], "items": []}
    items = []
    for s in (m.get("suggestions") or []):
        pid = s.get("plugin_id") or s.get("pid") or s.get("id") or ""
        if not pid:
            continue
        items.append({"plugin_id": pid, "host_key": s.get("host_key") or "",
                      "host_id": s.get("host_id"),
                      "installed": s.get("installed") or "",
                      "expected": s.get("expected") or "",
                      "action": s.get("action") or "安装"})
    return {"ok": True, "total": len(items), "items": items,
            "summary": m.get("summary") or {}}


def upgrade_plugins(host_id: Optional[int] = None, operator: str = "auto") -> dict:
    """把缺口插件装上/升到位（幂等；失败逐个上报，不中断其余插件）。"""
    from core import plugin_installer
    pend = plugins_pending(host_id)
    if not pend.get("ok"):
        return {"ok": False, "error": pend.get("error"), "results": []}
    results = []
    for it in pend["items"]:
        try:
            res = plugin_installer.install(it["plugin_id"], host_id=host_id)
            ok = bool(res.get("ok")) if isinstance(res, dict) else bool(res)
            results.append({"plugin_id": it["plugin_id"], "ok": ok,
                            "from": it["installed"], "to": it["expected"],
                            "message": str((res or {}).get("message") or "")[:200]
                            if isinstance(res, dict) else ""})
        except Exception as e:      # noqa: BLE001
            results.append({"plugin_id": it["plugin_id"], "ok": False,
                            "message": str(e)[:200]})
    ok_n = len([r for r in results if r["ok"]])
    if results:
        db.add_log("INFO" if ok_n == len(results) else "WARNING", "agent-upgrade",
                   "%s 依赖插件同步：成功 %d / 共 %d"
                   % (operator or "-", ok_n, len(results)))
    return {"ok": ok_n == len(results), "total": len(results), "success": ok_n,
            "results": results,
            "message": "依赖插件：成功 %d / 共 %d" % (ok_n, len(results))}


def upgrade_one(agent_id: int, operator: str = "auto",
                platform_url: str = "", with_plugins: bool = False) -> dict:
    """升级单台 Agent：复用幂等 deploy(install)，失败自动回滚（由 deploy 保证）。"""
    from core import agent_hosts, agent_distribution
    _ensure_log_table()
    agent = agent_hosts.get_by_id(int(agent_id))
    if not agent:
        raise ValueError("Agent 不存在: %s" % agent_id)
    ssh = _ssh_host_for_agent(agent)
    if not ssh:
        raise ValueError("主机 %s 未纳管同名 SSH 主机，无法升级"
                         % agent.get("hostname"))
    from_ver = str(agent.get("agent_version") or "")
    to_ver = latest().get("version") or ""
    started = time.time()
    status, message = "failed", ""
    try:
        client = _ssh_client(ssh)
        try:
            res = agent_distribution.deploy(
                client, agent["hostname"], int(agent.get("port") or 8466),
                "install", platform_url=platform_url, prefer="auto")
        finally:
            try:
                client.close()
            except Exception:      # noqa: BLE001
                pass
        ok = bool(res.get("ok"))
        status = "success" if ok else "failed"
        message = (res.get("hint") or res.get("error")
                   or ("升级完成" if ok else "升级失败"))
    except Exception as e:      # noqa: BLE001
        message = "%s: %s" % (type(e).__name__, str(e)[:300])
    elapsed = round(time.time() - started, 1)
    if status == "success":
        # 升级成功后必须回填版本，否则下一轮计划仍判「待升级」→ 反复重启 Agent。
        # 优先用 Agent 自报版本（最真实），探测失败再退回平台包版本。
        got = ""
        try:
            pr = agent_hosts.probe(int(agent_id))
            got = str(((pr or {}).get("caps") or {}).get("version") or "")
        except Exception:      # noqa: BLE001
            got = ""
        to_ver = got or to_ver
        try:
            agent_hosts.mark_version(int(agent_id), to_ver, status="online")
        except Exception:      # noqa: BLE001
            pass
    db.execute(
        "INSERT INTO agent_upgrade_log(agent_id, agent_name, hostname,"
        " from_version, to_version, status, message, operator, elapsed_sec,"
        " created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (int(agent_id), agent.get("name"), agent.get("hostname"), from_ver,
         to_ver, status, (message or "")[:2000], operator or "", elapsed, _now()))
    db.add_log("INFO" if status == "success" else "WARNING", "agent-upgrade",
               "Agent %s（%s）%s → %s：%s"
               % (agent.get("name"), agent.get("hostname"), from_ver or "?",
                  to_ver or "?", (message or "")[:200]))
    out = {"ok": status == "success", "agent_id": int(agent_id),
           "hostname": agent.get("hostname"), "from": from_ver, "to": to_ver,
           "status": status, "message": (message or "")[:500],
           "elapsed_sec": elapsed}
    if with_plugins and status == "success":
        # Agent 已是最新也顺手补齐依赖插件（幂等，缺什么补什么）
        try:
            out["plugins"] = upgrade_plugins(
                host_id=agent.get("ssh_host_id") or None, operator=operator)
        except Exception as e:      # noqa: BLE001
            out["plugins"] = {"ok": False, "error": str(e)[:200]}
    return out


def upgrade_many(agent_ids: List[int] = None, all_pending: bool = False,
                 operator: str = "", platform_url: str = "",
                 with_plugins: bool = False) -> dict:
    """批量升级（串行，失败不中断其余主机）。"""
    p = plan()
    if not p.get("ok"):
        return {"ok": False, "error": p.get("error"), "results": []}
    targets = []
    for it in p["items"]:
        if not (it["need_upgrade"] and it["upgradable"]):
            continue
        if all_pending or (agent_ids and int(it["agent_id"]) in
                           {int(x) for x in agent_ids}):
            targets.append(it)
    if not targets:
        return {"ok": True, "total": 0, "results": [],
                "message": "没有需要升级（或可升级）的 Agent"}
    results = []
    for it in targets[: max(1, config_get()["batch"] * 4)]:
        try:
            results.append(upgrade_one(it["agent_id"], operator=operator,
                                       platform_url=platform_url,
                                       with_plugins=with_plugins))
        except Exception as e:      # noqa: BLE001
            results.append({"ok": False, "agent_id": it["agent_id"],
                            "hostname": it["hostname"], "status": "failed",
                            "message": str(e)[:300]})
    ok_n = len([r for r in results if r.get("ok")])
    return {"ok": ok_n == len(results), "total": len(results), "success": ok_n,
            "failed": len(results) - ok_n, "results": results,
            "message": "升级完成：成功 %d / 失败 %d"
                       % (ok_n, len(results) - ok_n)}


def history(limit: int = 100) -> List[dict]:
    _ensure_log_table()
    rows = db.query("SELECT * FROM agent_upgrade_log ORDER BY id DESC LIMIT ?",
                    (int(limit),))
    return [dict(r) for r in rows]


def auto_tick(operator: str = "auto") -> dict:
    """周期任务入口：auto 模式且处于维护窗口时，自动升级待升级的 Agent。"""
    cfg = config_get()
    if cfg["mode"] != "auto":
        return {"skipped": True, "reason": "策略为 %s（非 auto）" % cfg["mode"]}
    if not in_window():
        return {"skipped": True, "reason": "当前不在维护窗口 %s 内" % cfg["window"]}
    p = plan()
    if not p.get("ok"):
        return {"skipped": True, "reason": p.get("error")}
    if not p["pending"]:
        return {"skipped": True, "reason": "所有 Agent 已是最新（%s）"
                                           % p["latest"]["version"]}
    # 每批只升 batch 台，批间由下一轮周期继续，避免同时重启过多 Agent
    picked = [x["agent_id"] for x in p["items"]
              if x["need_upgrade"] and x["upgradable"]][:cfg["batch"]]
    res = upgrade_many(agent_ids=picked, operator=operator)
    return {"skipped": False, "batch": picked, "result": res}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")
