# -*- coding: utf-8 -*-
"""Agent 执行通道注册表：CRUD + 健康探测 + 执行通道选择。

通道选择语义（transport 字段，作用于任务解析出的目标主机）：
  agent  — 强制走 Agent（未注册/不在线则报错，绝不静默回退 SSH）
  ssh    — 强制走 SSH
  auto   — 优先 Agent（在线即用），失败/未注册回退 SSH（默认）
"""
import json
import time

from core import db, crypto


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _parse_matrix(raw) -> dict:
    """解析落库的能力矩阵 JSON（脏数据不影响列表渲染）。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_capabilities(agent_id: int, caps: dict) -> dict:
    """比对 Agent 自报能力与平台期望清单，落库并返回矩阵。

    平台侧维护期望清单（core/agent_capabilities.py）：装完逐项核对，
    缺哪项、为什么缺都如实展示——「安装成功」不等于「能力齐全」。
    """
    from core import agent_capabilities
    matrix = agent_capabilities.evaluate(caps)
    # 自报操作系统（win32 / linux …）：Windows 客户端防护等按 OS 选择执行通道时必须知道
    # 目标机是什么系统，否则会把"仅装 Agent 的 Windows"误判成 Linux（2026-12-04）。
    try:
        matrix["os"] = str(caps.get("os") or "")
    except Exception:                        # noqa: BLE001
        pass
    try:
        db.execute("UPDATE agent_hosts SET capabilities=?, capabilities_at=?, "
                   "updated_at=? WHERE id=?",
                   (json.dumps(matrix, ensure_ascii=False), _now(), _now(),
                    int(agent_id)))
    except Exception:
        pass
    return matrix


def list_hosts(enabled_only: bool = False) -> list:
    rows = db.query("SELECT * FROM agent_hosts ORDER BY id")
    out = []
    for r in rows or []:
        if enabled_only and not r.get("enabled"):
            continue
        r = dict(r)
        if r.get("token"):
            try:
                r["token_masked"] = db.decrypt_secret(r["token"])[:6] + "***"
            except Exception:
                r["token_masked"] = "***"
        r.pop("token", None)
        r["cap_matrix"] = _parse_matrix(r.get("capabilities"))
        out.append(r)
    return out


def get_by_host(hostname: str, db_type: str = "") -> dict:
    """按主机 IP（+可选库型）取 Agent 注册记录。

    匹配优先：同 host_key 且 db_type 匹配 > 通用（db_type=''）。
    """
    rows = db.query("SELECT * FROM agent_hosts WHERE enabled=1 "
                    "AND hostname=?", (hostname,)) or []
    if not rows:
        return {}
    for r in rows:
        if db_type and (r.get("db_type") or "") == db_type:
            return dict(r)
    for r in rows:
        if not (r.get("db_type") or ""):
            return dict(r)
    return {}


def best_channel(hostname: str, timeout: int = 5) -> dict:
    """按主机地址选**可用的 Agent 通道**（在线探活通过才返回，否则 {}）。

    与 :func:`get_by_host` 的差别：
      · 不要求库型匹配——操作系统 / 卷级 / 文件类保护不区库型，同一台主机
        上登记的 Agent 可能是按 mysql/os 等库型注册的；
      · **先探活再返回**——避免把"登记了但进程没起来"的 Agent 当作可用通道，
        让调用方无谓地等一次超时（现场：块级整机备份提示"仅支持本机/代理直连"，
        用户明明装了 Agent）。
    返回结构可直接作为 ``remote_dump._connect`` 的 host 描述符（transport=agent）。
    """
    hostname = str(hostname or "").strip()
    if not hostname:
        return {}
    try:
        rows = db.query("SELECT * FROM agent_hosts WHERE enabled=1 AND hostname=?",
                        (hostname,)) or []
    except Exception:                       # noqa: BLE001
        return {}
    # 通用记录（db_type=''）优先：它代表"整机级"Agent，能力最全
    rows = sorted([dict(r) for r in rows],
                  key=lambda r: 1 if (r.get("db_type") or "") else 0)
    from core.agent_client import AgentTransport
    for r in rows:
        try:
            AgentTransport(r["hostname"], int(r.get("port") or 8466),
                           get_token(r), timeout=timeout).health()
        except Exception:                   # noqa: BLE001
            continue
        return {"name": r.get("name") or hostname,
                "host_key": r.get("host_key") or ("root@%s:22" % hostname),
                "hostname": r["hostname"],
                "port": int(r.get("port") or 8466),
                "transport": "agent",
                "agent_token": get_token(r),
                "os_type": "linux",
                "remark": "Agent 代理通道（免 SSH）"}
    return {}


def get_by_id(agent_id: int) -> dict:
    r = db.query_one("SELECT * FROM agent_hosts WHERE id=?", (int(agent_id),))
    return dict(r) if r else {}


def create_host(data: dict) -> int:
    hostname = (data.get("hostname") or "").strip()
    if not hostname:
        raise ValueError("hostname 必填")
    try:
        port = int(data.get("port") or 8466)
    except (TypeError, ValueError) as exc:
        raise ValueError("port 必须为整数") from exc
    if not 1 <= port <= 65535:
        raise ValueError("port 必须在 1..65535")
    if data.get("transport", "auto") not in ("auto", "agent", "ssh"):
        raise ValueError("transport 仅支持 auto、agent、ssh")
    # token 会写进 systemd unit 与安装脚本：换行可注入 ExecStartPre，
    # shell 元字符可注入安装命令。这里强制字符集白名单（生成值天然合规）。
    import re
    token = (data.get("token") or "").strip() or crypto.generate_token()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token):
        raise ValueError("token 必须为 16-128 位字母/数字/下划线/连字符，"
                         "不允许空格、换行或 shell 元字符")
    now = _now()
    return db.execute(
        "INSERT INTO agent_hosts(name, host_key, hostname, port, token, "
        "transport, db_type, enabled, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (data.get("name") or hostname, "agent@%s:%d" % (hostname, port),
         hostname, port, db.encrypt_secret(token),
         data.get("transport") or "auto", data.get("db_type") or "",
         1 if data.get("enabled", 1) else 0, now, now))


def update_host(agent_id: int, data: dict):
    import re
    if "token" in data and data["token"]:
        token = str(data["token"]).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token):
            raise ValueError("token 必须为 16-128 位字母、数字、下划线或连字符")
        data = dict(data, token=token)
    if "port" in data:
        data = dict(data, port=int(data["port"]))
        if not 1 <= data["port"] <= 65535:
            raise ValueError("port 必须在 1..65535")
    if "transport" in data and data["transport"] not in ("auto", "agent", "ssh"):
        raise ValueError("transport 仅支持 auto、agent、ssh")
    fields, params = [], []
    for k in ("name", "transport", "db_type", "enabled", "port"):
        if k in data:
            fields.append("%s=?" % k)
            params.append(data[k])
    if data.get("token"):
        fields.append("token=?")
        params.append(db.encrypt_secret(data["token"].strip()))
    if fields:
        fields.append("updated_at=?")
        params.append(_now())
        params.append(int(agent_id))
        db.execute("UPDATE agent_hosts SET " + ",".join(fields) + " WHERE id=?",
                   tuple(params))


def mark_version(agent_id: int, version: str, status: str = "") -> None:
    """回填 Agent 自报/升级后版本（`update_host` 不含该字段，只由探测写入）。

    升级流程若不能回填版本，下一轮版本计划会继续认为"待升级"→ 反复重启
    Agent（2026-11-29 实测踩到）。
    """
    fields = ["agent_version=?", "last_check_at=?", "updated_at=?"]
    params = [str(version or ""), _now(), _now()]
    if status:
        fields.append("last_status=?")
        params.append(str(status))
    params.append(int(agent_id))
    db.execute("UPDATE agent_hosts SET " + ",".join(fields) + " WHERE id=?",
               tuple(params))


def delete_host(agent_id: int):
    db.execute("DELETE FROM agent_hosts WHERE id=?", (int(agent_id),))


def get_token(rec: dict) -> str:
    return db.decrypt_secret(rec.get("token") or "")


def probe(agent_id: int) -> dict:
    """健康探测 + 能力自报回写 + 能力矩阵落库。返回 {ok, caps, matrix|error}。"""
    rec = get_by_id(agent_id)
    if not rec:
        return {"ok": False, "error": "注册记录不存在"}
    from core.agent_client import AgentTransport, AgentError
    t = None
    try:
        t = AgentTransport(rec["hostname"], rec["port"], get_token(rec),
                           timeout=10)
        caps = t.capabilities(refresh=True)
        db.execute(
            "UPDATE agent_hosts SET last_status=?, enc_algo=?, "
            "agent_version=?, last_check_at=?, updated_at=? WHERE id=?",
            ("online", caps.get("algo") or "", caps.get("version") or "",
             _now(), _now(), int(agent_id)))
        matrix = save_capabilities(agent_id, caps)
        return {"ok": True, "caps": caps, "matrix": matrix}
    except Exception as e:
        db.execute(
            "UPDATE agent_hosts SET last_status=?, last_check_at=?, "
            "updated_at=? WHERE id=?",
            ("offline: %s" % str(e)[:120], _now(), _now(), int(agent_id)))
        return {"ok": False, "error": str(e)[:200]}
    finally:
        if t:
            t._reset()


def resolve_channel(hostname: str, db_type: str = "") -> dict:
    """执行通道选择（auto/agent/ssh 语义）。返回：

    {"channel": "agent", "agent": rec} 或 {"channel": "ssh"} / {"channel":"agent_forced_missing"}
    """
    rec = get_by_host(hostname, db_type)
    if not rec:
        return {"channel": "ssh"}
    mode = (rec.get("transport") or "auto").lower()
    if mode == "ssh":
        return {"channel": "ssh"}
    # agent / auto：探测在线性（轻量：直接 health，失败缓存 30s 由调用方处理）
    if mode == "agent":
        p = probe(rec["id"])
        if not p.get("ok"):
            return {"channel": "agent_forced_missing", "error": p.get("error")}
        return {"channel": "agent", "agent": rec}
    # auto：在线即用
    try:
        from core.agent_client import AgentTransport, AgentError
        t = AgentTransport(rec["hostname"], rec["port"], get_token(rec),
                           timeout=5)
        try:
            t.health()
            return {"channel": "agent", "agent": rec}
        finally:
            t._reset()
    except Exception:
        return {"channel": "ssh"}


def install_cmd(hostname: str, port: int = 8466) -> str:
    """返回客户端单文件启动指引，安装包由平台分发接口提供。"""
    return "/opt/aidbm-agent/aidbm-agent --port %d" % int(port)
