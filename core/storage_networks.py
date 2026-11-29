# -*- coding: utf-8 -*-
"""多存储网络（对标鼎甲 DBackup「2.9 多存储网络」）。

现场痛点：备份服务器常有多个网卡（业务网 / 存储网 / 复制专线），不同客户端
必须走不同网段与存储通信。DBackup 用「网络」对象描述这一点：一个网络 = 一个
存储侧地址 + 名称 + 用途标签（数据/管理/复制）+ 是否加密。

本模块提供同样的抽象：
- ``storage_networks`` 表：name / address / purposes / encrypt / note / enabled；
- 存储目标（``storage_targets``）可在 ``extra_options.network`` 绑定某个网络；
- 取目标连接地址时用 :func:`resolve_endpoint` 把 endpoint 的 host 换成该网络的
  地址（未绑定或网络停用时原样返回，保证既有行为不变）。

为什么不做成"改 storage_targets.endpoint"：同一个目标在不同网络下要用不同地址，
落库改写会互相覆盖；用"网络 + 解析"才能同时保留多套出口。
"""
import logging
import re
from typing import List, Optional

from core import db

logger = logging.getLogger(__name__)

PURPOSES = ("data", "manage", "replication")
PURPOSE_LABELS = {"data": "数据", "manage": "管理", "replication": "复制"}

#: 允许 IPv4 / IPv6 / 主机名（不接受带协议或端口的一整串，避免与 endpoint 混淆）
_ADDR_RE = re.compile(
    r"^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$"
    r"|^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*$"
    r"|^[0-9A-Fa-f:]{2,45}$")


def _ensure_table() -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS storage_networks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        address TEXT NOT NULL,
        purposes TEXT DEFAULT 'data',
        encrypt INTEGER DEFAULT 0,
        note TEXT,
        enabled INTEGER DEFAULT 1,
        created_at TEXT,
        updated_at TEXT
    )""")


def _now() -> str:
    return db.now_iso()


def _norm_purposes(raw) -> str:
    items = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
    out = []
    for x in items:
        p = str(x or "").strip().lower()
        if not p:
            continue
        if p not in PURPOSES:
            raise ValueError("用途只能是 %s" % "、".join(PURPOSES))
        if p not in out:
            out.append(p)
    if not out:
        raise ValueError("至少要指定一个用途（data/manage/replication）")
    return ",".join(out)


def _check_address(addr: str) -> str:
    a = str(addr or "").strip()
    if not a:
        raise ValueError("地址不能为空")
    if "://" in a or "/" in a or ":" in a and a.count(":") == 1:
        raise ValueError("这里只填网络地址（IP 或主机名），不要带协议/端口/路径")
    if not _ADDR_RE.match(a):
        raise ValueError("非法地址: %s" % a)
    return a


# --------------------------------------------------------------------------- CRUD
def create(name: str, address: str, purposes="data", encrypt: bool = False,
           note: str = "", enabled: bool = True) -> dict:
    _ensure_table()
    nm = str(name or "").strip()
    if not nm:
        raise ValueError("网络名称不能为空")
    if db.query_one("SELECT id FROM storage_networks WHERE name=?", (nm,)):
        raise ValueError("网络名称已存在: %s" % nm)
    addr = _check_address(address)
    pur = _norm_purposes(purposes)
    nid = db.execute(
        "INSERT INTO storage_networks(name,address,purposes,encrypt,note,enabled,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (nm, addr, pur, 1 if encrypt else 0, (note or "")[:200],
         1 if enabled else 0, _now(), _now()))
    return get(int(nid)) or {}


def update(net_id: int, **kw) -> dict:
    _ensure_table()
    row = get(int(net_id))
    if not row:
        raise ValueError("网络不存在: %s" % net_id)
    sets, params = [], []
    if kw.get("name"):
        nm = str(kw["name"]).strip()
        dup = db.query_one("SELECT id FROM storage_networks WHERE name=? AND id<>?",
                           (nm, int(net_id)))
        if dup:
            raise ValueError("网络名称已存在: %s" % nm)
        sets.append("name=?")
        params.append(nm)
    if kw.get("address"):
        sets.append("address=?")
        params.append(_check_address(kw["address"]))
    if kw.get("purposes") is not None and str(kw.get("purposes")) != "":
        sets.append("purposes=?")
        params.append(_norm_purposes(kw["purposes"]))
    if "encrypt" in kw and kw["encrypt"] is not None:
        sets.append("encrypt=?")
        params.append(1 if kw["encrypt"] else 0)
    if "enabled" in kw and kw["enabled"] is not None:
        sets.append("enabled=?")
        params.append(1 if kw["enabled"] else 0)
    if kw.get("note") is not None:
        sets.append("note=?")
        params.append(str(kw["note"])[:200])
    if sets:
        sets.append("updated_at=?")
        params.extend([_now(), int(net_id)])
        db.execute("UPDATE storage_networks SET %s WHERE id=?" % ",".join(sets),
                   tuple(params))
    return get(int(net_id)) or {}


def delete(net_id: int) -> dict:
    _ensure_table()
    row = get(int(net_id))
    if not row:
        raise ValueError("网络不存在: %s" % net_id)
    db.execute("DELETE FROM storage_networks WHERE id=?", (int(net_id),))
    return {"deleted": int(net_id), "name": row.get("name")}


def get(net_id: int) -> Optional[dict]:
    _ensure_table()
    row = db.query_one("SELECT * FROM storage_networks WHERE id=?", (int(net_id),))
    return _decorate(dict(row)) if row else None


def get_by_name(name: str) -> Optional[dict]:
    _ensure_table()
    row = db.query_one("SELECT * FROM storage_networks WHERE name=?",
                       (str(name or "").strip(),))
    return _decorate(dict(row)) if row else None


def _decorate(row: dict) -> dict:
    row["purpose_list"] = [p for p in str(row.get("purposes") or "").split(",") if p]
    row["purposes_label"] = [PURPOSE_LABELS.get(p, p) for p in row["purpose_list"]]
    row["encrypt"] = bool(row.get("encrypt"))
    row["enabled"] = bool(int(row.get("enabled") or 0))
    return row


def list_networks(purpose: str = "", only_enabled: bool = False) -> List[dict]:
    _ensure_table()
    rows = [dict(r) for r in db.query(
        "SELECT * FROM storage_networks ORDER BY enabled DESC, name")]
    out = [_decorate(r) for r in rows]
    if purpose:
        p = str(purpose).strip().lower()
        out = [r for r in out if p in r["purpose_list"]]
    if only_enabled:
        out = [r for r in out if r["enabled"]]
    return out


# --------------------------------------------------------------------------- 选路
def split_endpoint(endpoint: str) -> dict:
    """把 endpoint 拆成 (scheme, host, port, rest)。支持 http(s)://host:port/path。"""
    raw = str(endpoint or "").strip()
    scheme = ""
    rest = raw
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*)://(.*)$", raw)
    if m:
        scheme, rest = m.group(1), m.group(2)
    host, port, tail = rest, "", ""
    if "/" in rest:
        host_port, _, tail = rest.partition("/")
        tail = "/" + tail
    else:
        host_port = rest
    # host:port（IPv6 形如 [::1]:9000）
    if host_port.startswith("["):
        h, _, p = host_port.partition("]")
        host = h.lstrip("[")
        if p.startswith(":"):
            port = p[1:]
    elif host_port.count(":") == 1:
        host, port = host_port.rsplit(":", 1)
    else:
        host = host_port
    return {"scheme": scheme, "host": host, "port": port, "tail": tail,
            "raw": raw}


def resolve_endpoint(endpoint: str, network_name: str = "",
                     purpose: str = "data") -> dict:
    """按绑定的网络把 endpoint 的 host 换成网络地址。

    未绑定 / 网络不存在 / 网络停用 / 网络不含该用途 → **原样返回**（行为不变），
    并把原因放在 ``note`` 里，便于页面解释"为什么没走存储网"。
    """
    info = split_endpoint(endpoint)
    info["note"] = ""
    info["network"] = ""
    if not network_name:
        return info
    net = get_by_name(network_name)
    if not net:
        info["note"] = "网络不存在: %s（使用原地址）" % network_name
        return info
    if not net.get("enabled"):
        info["note"] = "网络已停用: %s（使用原地址）" % network_name
        return info
    if purpose and purpose not in net.get("purpose_list", []):
        info["note"] = ("网络 %s 不含用途 %s（使用原地址）"
                        % (network_name, PURPOSE_LABELS.get(purpose, purpose)))
        return info
    old_host = info["host"]
    info["host"] = net["address"]
    info["network"] = net["name"]
    if info["scheme"]:
        info["resolved"] = "%s://%s%s%s" % (info["scheme"], info["host"],
                                            (":" + info["port"]) if info["port"] else "",
                                            info["tail"])
    else:
        info["resolved"] = "%s%s%s" % (info["host"],
                                       (":" + info["port"]) if info["port"] else "",
                                       info["tail"])
    info["note"] = "%s → %s（通过网络 %s）" % (old_host, info["host"], net["name"])
    return info


def target_network(target: dict) -> str:
    """取存储目标绑定的网络名（storage_targets.extra_options.network）。"""
    import json
    eo = (target or {}).get("extra_options")
    if isinstance(eo, str):
        try:
            eo = json.loads(eo or "{}")
        except Exception:                      # noqa: BLE001
            eo = {}
    if not isinstance(eo, dict):
        return ""
    return str(eo.get("network") or "").strip()


def resolve_target(target: dict, purpose: str = "data") -> dict:
    """给存储目标解析出最终连接地址（供复制/归档使用）。"""
    endpoint = str((target or {}).get("endpoint") or "")
    return resolve_endpoint(endpoint, target_network(target), purpose)


def stats() -> dict:
    nets = list_networks()
    return {"total": len(nets),
            "enabled": sum(1 for n in nets if n["enabled"]),
            "by_purpose": {p: sum(1 for n in nets if p in n["purpose_list"])
                           for p in PURPOSES}}
