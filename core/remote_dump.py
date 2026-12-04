# -*- coding: utf-8 -*-
"""
通过 SSH 在数据库服务器上执行原生 dump/restore —— 实现「无 Agent」的真实备份。

背景与必要性：
- 备份平台所在服务器未必安装 mysqldump / pg_dump 等客户端；
- 但被备份的数据库服务器自身必然带有这些客户端（要备份的库上面肯定有相关命令）。

因此当本地缺少客户端时，自动改由 SSH 登录到数据库服务器，在其“本机”执行
dump（连接 127.0.0.1），再把数据流（字节）回传到备份服务器落盘。整个过程：
- 不需要在备份服务器安装任何数据库客户端；
- 不需要在被备份机器部署任何 Agent；
- 数据库账号密码仅用于数据库本身，SSH 走主机纳管中已加密存储的凭据。
"""
import os
import io
import json
import re
import shlex
import tempfile
import time
import logging
import contextvars

import config
import core.db as db
from core import ssh_hosts
from core.logical_full import SYSTEM_DBS


def resolve_ssh_host(task: dict):
    """解析任务的 SSH 主机（用于远程执行 dump）。

    解析优先级：
    0) 任务自带 SSH 凭据（extra_options.ssh_cred，API 层已加密保存密码）——
       **无需纳管主机**，适合"数据库与 SSH 同机"的快速接入场景；
    1) extra_options.ssh_host_id 显式指定（数据库任务表单下拉框写入）
    2) 按任务 host（数据库地址）匹配 ssh_hosts 的 hostname 或 host_key
    3) 无匹配则返回 None（调用方将回退本机执行）
    """
    extra = {}
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        extra = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            extra = json.loads(raw)
        except Exception:
            extra = {}

    # 0) 任务表单显式选择的 Agent 主机（extra_options.agent_host_id）：
    #    「连接方式 = Agent 代理」时前端写入，**优先于一切地址匹配**——用户已明确
    #    指定在目标机 Agent 上执行，不再按数据库地址去猜 Agent/SSH，也不会因为
    #    地址没匹配上而静默回退 SSH（那正是「选了 Agent 却仍要求密码」的根源）。
    _aid = extra.get("agent_host_id") or task.get("agent_host_id")
    if _aid:
        from core import agent_hosts as _ah0
        try:
            rec = _ah0.get_by_id(int(_aid))
        except (TypeError, ValueError):
            rec = {}
        if not rec:
            raise ValueError(
                "任务指定的 Agent 主机（id=%s）不存在，已被删除或从未注册；"
                "请在「Agent 管理」确认后重新选择" % _aid)
        if not rec.get("enabled"):
            raise ValueError(
                "任务指定的 Agent 主机 %s 已停用，请先在「Agent 管理」启用后再执行"
                % (rec.get("name") or rec.get("hostname") or _aid))
        _hname = (rec.get("hostname") or "").strip()
        if not _hname:
            raise ValueError("任务指定的 Agent 主机（id=%s）未登记主机地址" % _aid)
        return {
            "name": rec.get("name") or _hname,
            "host_key": rec.get("host_key") or ("agent@%s:%s" % (
                _hname, rec.get("port") or 8466)),
            "hostname": _hname,
            "port": int(rec.get("port") or 8466),
            "transport": "agent",
            "agent_token": _ah0.get_token(rec),
            "os_type": "linux",
            "remark": "Agent 代理通道（任务表单指定，免 SSH）",
        }

    # 0) 任务自带凭据（免纳管）：{host, port, username, password(密文)}
    cred = extra.get("ssh_cred") or {}
    if isinstance(cred, dict) and (cred.get("host") or cred.get("hostname")):
        ch = (cred.get("host") or cred.get("hostname") or "").strip()
        cp = int(cred.get("port") or 22)
        cu = (cred.get("username") or "root").strip()
        enc_pw = cred.get("password") or ""
        pw = db.decrypt_secret(enc_pw) if enc_pw else ""
        return {
            "name": "task-direct",
            "host_key": f"{cu}@{ch}:{cp}",
            "hostname": ch,
            "port": cp,
            "username": cu,
            "password": pw,
            "auth_type": "password",
            "has_password": bool(pw),
            "os_type": cred.get("os_type") or "linux",
            "remark": "任务自带 SSH 凭据（未纳管）",
        }

    # 1) 显式指定
    hid = extra.get("ssh_host_id") or task.get("ssh_host_id")
    if hid:
        try:
            h = ssh_hosts.get_host(int(hid), include_secret=True)
            if h:
                return h
        except (ValueError, TypeError):
            pass

    # 1.5) 备份通道（与库型正交）：lan=只用 SSH/TCP；lanfree=只用 Agent；
    #      auto=有在线 Agent 优先。任务级 backup_transport 优先于主机级配置。
    #      真机语义：LAN-Free = 数据流经 Agent（不经业务 LAN 直连数据库）。
    _want = str(task.get("backup_transport") or extra.get("transport")
                or "auto").strip().lower()
    if _want not in ("auto", "lan", "lanfree"):
        _want = "auto"
    host = (task.get("host") or "").strip()
    from core import agent_hosts as _ah
    _loopback = host.lower() in ("127.0.0.1", "localhost", "::1")
    if _want == "lan":
        # 明确要求走 LAN：完全跳过 Agent 匹配（即使本机装了 Agent 也不用）
        rec = None
    elif not host or _loopback:
        # 本机/回环：LAN-Free 需要目标主机上的 Agent；本机场景如实拒绝，
        # 而不是"看起来 LAN-Free、实际本地直读"。
        if _want == "lanfree":
            raise ValueError(
                "LAN-Free 通道需要目标主机部署并纳管 Agent；当前任务的主机为"
                "本机/回环地址（%s），请改为「LAN（直连）」或先纳管该主机的 Agent"
                % (host or "空"))
        rec = None
    else:
        rec = _ah.get_by_host(host, (task.get("db_type") or "").strip().lower())
    if _want == "lanfree" and not rec:
        raise ValueError(
            "LAN-Free 通道要求目标主机 %s 已纳管在线 Agent（当前未找到）；"
            "请先在「Agent 管理」纳管，或将任务通道改为「LAN（直连）」" % host)
    if rec:
        mode = (rec.get("transport") or "auto").lower()
        if _want == "lanfree":
            mode = "agent"          # 任务级要求 LAN-Free → 强制 Agent
        _agent_desc = {
            "name": rec.get("name") or host,
            "host_key": rec["host_key"],
            "hostname": rec["hostname"],
            "port": int(rec.get("port") or 8466),
            "transport": "agent",
            "agent_token": _ah.get_token(rec),
            "os_type": "linux",
            "remark": "Agent 代理通道（数据库服务器可不开 SSH）",
        }
        if mode == "agent":
            return _agent_desc
        try:
            from core.agent_client import AgentTransport
            # 探活超时放宽到 8s：Agent 首次协商（SM4 握手 + 能力自报）
            # 在 5s 内偶发超时，会把「本可用的 LAN-Free」误判成离线而回退 SSH
            AgentTransport(rec["hostname"], int(rec.get("port") or 8466),
                           _ah.get_token(rec), timeout=8).health()
            return _agent_desc
        except Exception:
            pass  # Agent 离线 → 回退 SSH 匹配

    # 2) 按数据库地址 IP 匹配（FIX-2026-001 P2：同机多库型纳管后，
    #    优先命中与任务库型一致的记录，其次通用记录，最后任一记录）
    # 回环地址 = 数据库与平台同机，走本机通道即可；若自动匹配到某台
    # hostname 为 127.0.0.1 的 SSH 主机（如取证专用 2222 通道），远程
    # mysqldump/redis-cli 等要么连不上要么缺工具，徒增一次失败重试。
    # （显式 ssh_host_id / ssh_cred 仍可强制远程，尊重用户意图。）
    if host.lower() in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
        return None
    task_dbtype = (task.get("db_type") or "").strip().lower()
    if host:
        _rank = {2: [], 1: [], 0: []}   # 2=库型一致 1=通用 0=其他
        for h in ssh_hosts.list_hosts(include_secret=True):
            hit = (h.get("hostname") == host)
            if not hit:
                hk = h.get("host_key", "")
                # host_key 形如 user@1.2.3.4:22
                if "@" in hk:
                    ip = hk.rsplit("@", 1)[-1].split(":")[0]
                    hit = (ip == host)
            if hit:
                hdt = (h.get("db_type") or "").strip().lower()
                rank = 2 if (task_dbtype and hdt == task_dbtype) else \
                    (1 if not hdt else 0)
                _rank[rank].append(h)
        for r in (2, 1, 0):
            if _rank[r]:
                return _rank[r][0]
    return None


def task_tool_path(task: dict) -> str:
    """任务级工具路径覆盖（extra_options.tool_path）。

    自动探测不到备份命令时的**手动兜底**：填写数据库服务器上备份命令所在的
    bin 目录（冒号/分号分隔多个），会作为 PATH 前缀注入远端命令与本机回退执行，
    并优先于常见目录 glob 参与探测。返回规范化的冒号分隔串（无则空串）。
    """
    extra = {}
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        extra = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            extra = json.loads(raw)
        except Exception:
            extra = {}
    tp = str(extra.get("tool_path") or "").strip()
    if not tp:
        return ""
    parts = []
    for seg in tp.replace(";", ":").replace(",", ":").split(":"):
        seg = seg.strip().rstrip("/\\")
        if seg and seg not in parts:
            parts.append(seg)
    return ":".join(parts)


# ------------------------- 标准变量：数据库软件 OS 用户 -------------------------
# 各库型数据库服务器上软件属主的默认 OS 用户（仅作为兜底默认值；
# 客户环境可能用其他用户安装，须可被主机级 / 任务级变量覆盖）。
DB_OS_USER_DEFAULTS = {
    "oracle": "oracle",
    "dameng": "dmdba",
    "opengauss": "omm",
    "panwei": "omm",
    "kingbase": "kingbase",
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
    # 2026-11-13 协议兼容层（MySQL 系国产库）：OS 用户与工具族同 MySQL
    "greatdb": "mysql",
    "goldendb": "mysql",
    "gaussdb": "omm",
    "vastbase": "postgres",
}


def resolve_db_os_user(task: dict, ssh_host: dict = None,
                       db_type: str = None, engine=None) -> str:
    """解析「数据库软件 OS 用户」标准变量（环境差异收敛为变量，不写死）。

    优先级（高 → 低）：
      1. 任务级：task.extra_options.db_os_user；
      2. 主机级：ssh_hosts.db_os_user（纳管主机时按实际安装用户填写）；
      3. 引擎级：engine.tool_check_user（各引擎声明的默认探测用户）；
      4. 库型默认：DB_OS_USER_DEFAULTS[db_type]。
    全部无果返回 "root"（MySQL/MariaDB/PG 系等以 root 直接执行也可用的场景）。
    """
    def _from_extra(raw):
        extra = {}
        if isinstance(raw, dict):
            extra = raw
        elif isinstance(raw, str) and raw.strip():
            try:
                extra = json.loads(raw)
            except Exception:
                extra = {}
        return str(extra.get("db_os_user") or "").strip()

    # 1) 任务级
    if task:
        u = _from_extra(task.get("extra_options"))
        if u:
            return u
        # 兼容任务里直接带 db_type 的场景
        db_type = db_type or task.get("db_type") or ""

    # 2) 主机级
    if ssh_host:
        u = str(ssh_host.get("db_os_user") or "").strip()
        if u:
            return u

    # 3) 引擎级声明
    if engine is not None:
        u = str(getattr(engine, "tool_check_user", "") or "").strip()
        if u:
            return u

    # 4) 库型默认
    return DB_OS_USER_DEFAULTS.get((db_type or "").lower(), "root")


def _tool_path_export(tool_path: str) -> str:
    """生成注入 PATH 的 export 语句（远端脚本首行用），空则空串。"""
    if not tool_path:
        return ""
    return f"export PATH={shlex.quote(tool_path)}:$PATH; "


def as_name_list(value) -> list:
    """把 tables / schemas 配置归一成名字列表。

    支持 list/tuple/set，或字符串（逗号 / 分号 / 空白分隔）。

    **字符串绝不能直接迭代**：那会按字符拆成 ``['e','2','e','_','r','t'...]``。
    2026-11-27 真机（171 金仓）就踩了这个坑——``tables="e2e_rt_kb"`` 变成
    ``sys_dump -t e -t 2 -t e ...``，备份 0 字节且报错。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(x).strip() for x in value if str(x).strip()]
    text = str(value).strip()
    if not text:
        return []
    return [p.strip() for p in re.split(r"[,;\s]+", text) if p.strip()]


def task_extra(task: dict) -> dict:
    """读取任务 extra_options（dict 或 JSON 字符串），异常统一返回空 dict。"""
    raw = (task or {}).get("extra_options")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception:                            # noqa: BLE001
            return {}
    return {}


def remote_nice_from_task(task: dict) -> bool:
    """远端命令是否降优先级（默认 True，``extra_options.remote_nice=false`` 关闭）。"""
    v = task_extra(task).get("remote_nice")
    if v is None or str(v).strip() == "":
        return True
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def parse_task_env_vars(task: dict) -> dict:
    """解析任务级自定义环境变量（extra_options.env_vars）。

    支持两种存储形态：
    - dict：{"KEY": "VALUE", ...}
    - str：每行一条 KEY=VALUE（兼容 ; 分隔）；# 开头视为注释
    返回 {KEY: VALUE}；键名不符合 shell 变量规则的条目被忽略。
    """
    extra = {}
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        extra = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            extra = json.loads(raw)
        except Exception:
            extra = {}
    raw_env = extra.get("env_vars") if isinstance(extra, dict) else None
    result: dict = {}
    if isinstance(raw_env, dict):
        items = list(raw_env.items())
    elif isinstance(raw_env, str) and raw_env.strip():
        items = []
        for line in raw_env.replace(";", "\n").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            items.append((k.strip(), v.strip()))
    else:
        items = []
    for k, v in items:
        k = str(k).strip()
        if not k or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            continue
        result[k] = str(v)
    return result


def task_env_export(task: dict) -> str:
    """生成任务级环境变量的 export 前缀（远端脚本用），无则空串。

    PATH 特殊处理：用户配置的 PATH 以「前缀」方式合并（PATH=xxx:$PATH），
    而非直接覆盖，避免清空系统查找路径导致命令全部找不到。
    """
    env_vars = parse_task_env_vars(task)
    if not env_vars:
        return ""
    parts = []
    user_path = env_vars.pop("PATH", None)
    for k, v in env_vars.items():
        parts.append(f"export {k}={shlex.quote(v)}; ")
    if user_path:
        parts.append(f"export PATH={shlex.quote(user_path)}:$PATH; ")
    return "".join(parts)


# 当前执行上下文的任务环境变量 export 前缀。
# 由 scheduler 在调用 engine.run_backup()/run_restore() 前设置，
# _wrap_login 读取并注入到所有远程 SSH 命令（覆盖全部引擎与自定义脚本）。
_task_env_export_cv: contextvars.ContextVar = contextvars.ContextVar(
    "bp_task_env_export", default="")
# 同一上下文的原始 env dict（Windows cmd set 前缀注入用——export 串是 bash
# 形态，Windows 通道需原始键值重排）。
_task_env_dict_cv: contextvars.ContextVar = contextvars.ContextVar(
    "bp_task_env_dict", default={})

# 远端命令是否降优先级（nice 19 + ionice idle class）。
# 客户现场「客户端资源紧张时备份把生产库打挂」的主因是备份进程与业务抢
# CPU/IO；这一步在唯一的命令收口 _wrap_login 上统一注入，覆盖 mysqldump /
# pg_dump / xtrabackup / RMAN / expdp / tar 等全部通道，无需逐引擎改。
_remote_nice_cv: contextvars.ContextVar = contextvars.ContextVar(
    "bp_remote_nice", default=True)


def remote_nice_enabled() -> bool:
    return bool(_remote_nice_cv.get())


def _remote_nice_prefix() -> str:
    """返回「把当前 shell 及其子进程降优先级」的 shell 前缀，已关闭则空串。

    为什么不用 ``nice -n 19 <cmd>`` 前缀（2026-11-27 真机教训）：远程 shell
    常常以 ``set -o pipefail; export ...; cmd`` 开头，把 ``nice/ionice`` 拼在
    最前面会变成 ``ionice -c 3 set -o pipefail``——``set`` 是内建命令，直接报
    ``ionice: 执行 set 失败``（金仓 sys_dump 因此 rc=1 备份失败）。

    改为对 shell 自身 ``renice`` / ``ionice -p $$``：优先级被子进程继承，
    不改写命令结构，也不受 ``set -e/pipefail`` 影响。ionice 缺失时只降 nice。
    """
    if not remote_nice_enabled():
        return ""
    # 2026-11-28：从「只降优先级」升级为「可设硬上限」——由 client_guard 按
    # 系统设置/任务选项生成前缀（内存 ulimit -v、CPU cpulimit、ionice/nice）。
    # 这里保持唯一收口，mysqldump / xtrabackup / pg_dump / RMAN / tar 等
    # 全部通道自动生效，无需逐引擎改。
    try:
        from core import client_guard
        return client_guard.build_prefix()
    except Exception:  # noqa: BLE001 - 兜底回旧行为，绝不阻断备份
        return ("{ command -v ionice >/dev/null 2>&1 && "
                "ionice -c 3 -p $$ >/dev/null 2>&1; "
                "renice 19 -p $$ >/dev/null 2>&1; } || true; ")


def set_task_env_export(export_str: str, env_dict: dict = None,
                        remote_nice: bool = True):
    """设置当前上下文的任务环境变量前缀，返回 token 供 reset。

    remote_nice：远端命令是否降优先级（nice 19 + ionice idle）。默认开，
    任务级 ``extra_options.remote_nice=false`` 可关。
    """
    _task_env_dict_cv.set(dict(env_dict or {}))
    tokens = (_task_env_export_cv.set(export_str or ""),
              _remote_nice_cv.set(bool(remote_nice)))
    return tokens


def reset_task_env_export(token) -> None:
    if isinstance(token, (tuple, list)):
        for tok in token:
            try:
                if tok is not None:
                    tok.var.reset(tok)
            except Exception:                        # noqa: BLE001
                pass
        return
    try:
        _task_env_export_cv.reset(token)
    except Exception:                                # noqa: BLE001
        pass


def current_task_env_export() -> str:
    return _task_env_export_cv.get()


# 最近一次工具探测的失败原因（连接层问题）。remote_has_tool 只返回布尔值，
# 但"工具不存在"与"SSH 连不上"是两类完全不同的故障：早期把连接失败也报成
# 「缺少客户端工具」，会误导用户去装工具（2026-11-14 实测：170 被 SSH 限流，
# Redis 备份报"缺少 redis-cli"，而该机器上工具明明存在）。
_LAST_PROBE_ERROR = ""


def get_last_probe_error() -> str:
    """返回最近一次 remote_has_tool 的连接层错误（空 = 无异常）。"""
    return _LAST_PROBE_ERROR


# 工具 → 安装家族（用于按 OS 取内置目录候选；未列出走通用目录）
_TOOL_FAMILY = {
    "dexp": "dameng", "dimp": "dameng", "disql": "dameng", "dmrman": "dameng",
    "sqlcmd": "sqlserver",
}


def windows_tool_candidates(tool: str, extra_paths: str = None) -> list:
    """Windows 目标机的工具目录候选（任务 tool_path 优先，其次内置家族目录）。

    现场常见截图：用户把安装目录下的 ``D:\\dmdbms\\tool``（管理工具目录，
    只有 plugins/templates/workspace）填成工具路径——而 dexp.exe 在同级
    ``bin`` 里。这里对 ``...\\tool`` 自动补同级 ``bin``，避免"路径好像是对的
    但就是找不到命令"。
    """
    cands = []
    for d in (re.split(r"[;,]", extra_paths) if extra_paths else []):
        d = (d or "").strip().strip('"')
        if not d:
            continue
        cands.append(d)
        base = d.rstrip("\\/")
        if base.lower().endswith("\\tool") or base.lower().endswith("/tool"):
            cands.append(base[:-5] + "\\bin")
    fam = _TOOL_FAMILY.get(str(tool or "").lower())
    if fam:
        try:
            import config as _cfg
            for d in (getattr(_cfg, "TOOL_DIRS_WINDOWS", {}) or {}).get(fam, []):
                cands.append(d)
        except Exception:                            # noqa: BLE001
            pass
    out, seen = [], set()
    for d in cands:
        key = d.lower().rstrip("\\/")
        if key and key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _resolve_remote_tool_windows(client, tool: str, extra_paths: str = None) -> str:
    """Windows 目标机工具解析：``where`` → 任务 tool_path → 内置目录候选。"""
    from core.engines.file import _ssh_exec_pipe

    out, _err, rc = _ssh_exec_pipe(client, f"where {tool}", timeout=30)
    text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
    for line in text.splitlines():
        line = line.strip()
        if line.lower().endswith(".exe"):
            return line
    exe = f"{tool}.exe"
    for d in windows_tool_candidates(tool, extra_paths):
        path = "%s\\%s" % (d.rstrip("\\/"), exe)
        out2, _e2, rc2 = _ssh_exec_pipe(
            client, f'if exist "{path}" echo {path}', timeout=30)
        if rc2 == 0:
            text2 = (out2.decode("utf-8", "replace")
                     if isinstance(out2, bytes) else str(out2 or "")).strip()
            if exe.lower() in text2.lower():
                return text2.splitlines()[0].strip()
    return ""


def remote_has_tool(ssh_host: dict, tool: str, check_user: str = None,
                    extra_paths: str = None) -> bool:
    """检查远程 SSH 主机上是否存在指定命令（独立连接，不污染连接池）。

    check_user：以指定用户身份探测（su - <user> -c），用于工具仅在某个
    服务运行用户的 profile PATH 中可见的场景（如 Oracle 的 expdp/rman
    只在 oracle 用户环境变量中）。默认以 SSH 登录用户探测。
    extra_paths：任务级工具路径（PATH 前缀），自动探测不到时的手动兜底。
    """
    client = None
    try:
        client = _connect_isolated(ssh_host)
        # Windows 目标：默认 shell 是 cmd，bash -lc / command -v 均无效——
        # 用 where 探测 + 任务级 tool_path（; 分隔，Windows 路径含冒号）
        # 逐目录 if exist 兜底（SQL Server Windows 主机纳管场景）。
        if str((ssh_host or {}).get("os_type") or "").lower() == "windows":
            return bool(_resolve_remote_tool_windows(client, tool, extra_paths))
        tp_export = _tool_path_export(extra_paths)
        if check_user:
            inner = tp_export + f"command -v {shlex.quote(tool)} >/dev/null 2>&1"
            probe = (f"su - {shlex.quote(check_user)} -c "
                     f"{shlex.quote(inner)}")
            shell = _wrap_login(probe)
            from core.engines.file import _ssh_exec_pipe
            _out, _err, rc = _ssh_exec_pipe(client, shell, timeout=30)
            if rc == 0:
                return True
            # su 探测失败不等于工具不存在：该用户 profile 可能没配 PATH。
            # 复用 resolve_remote_tool 的完整三级解析（进程定位 / glob 枚举 /
            # find 兜底，含缓存），修复金仓等工具不在属主用户 PATH 时
            # 预检误报"缺少客户端工具"（137 实测：kingbase 用户无 PATH，
            # sys_dump 实际在 KESRealPro/<版本>/Server/bin）。
            return bool(resolve_remote_tool(
                ssh_host, tool, check_user=check_user, extra_paths=extra_paths))
        if tp_export:
            shell = _wrap_login(tp_export + f"command -v {shlex.quote(tool)} >/dev/null 2>&1")
            from core.engines.file import _ssh_exec_pipe
            _out, _err, rc = _ssh_exec_pipe(client, shell, timeout=30)
            return rc == 0
        return _resolve_remote_bin(client, tool) is not None
    except Exception as exc:                       # noqa: BLE001
        # 记录连接层失败原因，交由调用方区分「工具缺失」与「连不上」
        global _LAST_PROBE_ERROR
        _LAST_PROBE_ERROR = "%s: %s" % (type(exc).__name__, exc)
        return False
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass


def last_probe_error() -> str:
    """最近一次 remote_has_tool 探测的连接层失败原因（空串=无异常）。"""
    return _LAST_PROBE_ERROR


def _connect(ssh_host: dict):
    # Agent 代理通道：ssh_host 带 transport='agent'（resolve_ssh_host 注入）
    # 时返回 paramiko 兼容的 AgentSSHClient——引擎零改动。
    if (ssh_host or {}).get("transport") == "agent":
        from core.agent_client import connect_agent
        return connect_agent(ssh_host["hostname"], int(ssh_host.get("port") or 8466),
                             ssh_host["agent_token"])
    from core.engines.file import _get_ssh_client
    # 任务级 SSH 凭据（resolve_ssh_host 构造的临时主机）直接带密码；
    # 已纳管主机 dict 也含解密后密码与 private_key（PEM 内容），传入可省
    # 一次 DB 查询。密钥认证主机（auth_type=key）password 可能为空或占位。
    pw = ssh_host.get("password") or None
    return _get_ssh_client(ssh_host["host_key"], password=pw,
                           private_key=ssh_host.get("private_key") or "")


def remote_exec_capture(ssh_host: dict, shell: str, timeout: int = 1800,
                        idle_timeout: int = 0, windows_utf8: bool = False) -> dict:
    """在远端执行一条 shell 命令，捕获 stdout/stderr/returncode。

    供 plugin_installer 远端安装/验证复用。shell 会被 _wrap_login 包裹
    （bash -lc），保证加载 /etc/profile 后 PATH 可用。

    idle_timeout: 数据流空闲超时（秒，0=不限）。命令把产物写远端文件、
    stdout/stderr 长时间无输出时（如 tar 读阻塞在 FIFO/网络挂载），
    用于快速判定卡死而不是干等满 timeout。stderr 心跳可刷新空闲计时。

    返回: {"returncode": int, "stdout": str, "stderr": str}
    """
    from core.engines.file import _ssh_exec_pipe, _decode_remote_text

    client = None
    try:
        client = _connect(ssh_host)
        # Windows OpenSSH 默认 shell 是 cmd，`bash -lc` 一律报
        # 「'bash' 不是内部或外部命令」——必须先按 os_type 分流，
        # 否则纳管成功的 Windows 主机所有远程命令都必然失败。
        win = str((ssh_host or {}).get("os_type") or "").strip().lower() == "windows"
        cmd = _wrap_login(shell, windows=win)
        if win and windows_utf8:
            # 仅诊断类调用切 UTF-8 代码页（避免中文输出按 GBK 落库成菱形乱码）。
            # 数据库类命令（sqlcmd 等）保持原代码页，不改变既有输出编码约定。
            cmd = "chcp 65001>nul && " + cmd
        out, err, rc = _ssh_exec_pipe(
            client, cmd, timeout=timeout,
            idle_timeout=idle_timeout)
        stdout = _decode_remote_text(out)
        return {"returncode": rc, "stdout": stdout, "stderr": err or ""}
    except Exception as e:
        return {"returncode": -1, "stdout": "", "stderr": str(e)}


def sftp_put(ssh_host: dict, local_path: str, remote_path: str) -> None:
    """通过 SFTP 把本地文件上传到远端指定路径（供 plugin_installer 上传离线包）。

    内部走 sftp_put_resumable：断点续传 + 瞬时重试（限速需传 task）。
    """
    client = _connect(ssh_host)
    try:
        sftp_put_resumable(client, local_path, remote_path, ssh_host=ssh_host)
    finally:
        try:
            client.close()
        except Exception:
            pass


def _sftp_session_refresh(client, ssh_host=None, host_key=""):
    """SSH 会话保活 + 断线重连（限速慢传大文件的关键配套）。

    长传输期间 sshd 可能掐掉空闲连接（ClientAlive 超时）——入口先开
    keepalive(15s)；重试前检查会话活性，已断开则重连（断点续传保证
    从已传字节继续，重连不丢进度）。返回（可能新的）client。
    """
    try:
        tr = client.get_transport()
        if tr is not None:
            tr.set_keepalive(15)
            if tr.is_active():
                return client
    except Exception:
        pass
    if ssh_host is not None or host_key:
        logging.getLogger(__name__).info(
            "[remote_dump] SSH 会话已断开，重连后从断点重试")
        return _connect(ssh_host if ssh_host is not None
                        else {"host_key": host_key})
    return client


def _retry_wait(attempt, interval):
    """有上限的指数退避与抖动；等待期间支持用户取消。"""
    from core.network_retry import retry_wait
    retry_wait(attempt, interval)


def _sftp_prefix_matches(sftp, remote_path, local_path, size):
    """按流校验整个续传前缀；传输异常交给外层重试，不当作不存在。"""
    import hashlib
    remote_hash, local_hash = hashlib.sha256(), hashlib.sha256()
    with sftp.open(remote_path, "rb") as remote, open(local_path, "rb") as local:
        remaining = size
        while remaining:
            from core import cancel
            cancel.check()
            amount = min(256 * 1024, remaining)
            data = remote.read(amount)
            if not data:
                return False
            other = local.read(len(data))
            remote_hash.update(data)
            local_hash.update(other)
            remaining -= len(data)
            if len(other) != len(data):
                return False
    return remote_hash.digest() == local_hash.digest()


def sftp_put_resumable(client, local_path: str, remote_path: str, *,
                       rate_kbps: int = 0, attempts: int = 3,
                       label: str = "", ssh_host=None, retry_interval: float = 2) -> dict:
    """通用恢复推送通道：断点续传 + 瞬时异常退避重试 + 平台侧限速。

    机制：先传 remote_path + ".aidbm_part"（SFTP append 从已传字节续传），
    完成后远端原子改名到目标路径——恢复中途中断不会在目标路径留下半成品，
    重试/重跑从断点继续，不重传已推字节。

    返回 dict(remote_path, size, resumed)。
    """
    import time as _t

    log = logging.getLogger(__name__)

    def _push(sftp, part: str, offset: int) -> int:
        size = os.path.getsize(local_path)
        rf = sftp.open(part, "ab" if offset else "wb")
        try:
            try:
                # 单请求写负载必须 ≤ OpenSSH sftp-server 的 255KB 包上限——
                # 512KB 请求会被服务端直接断连（"Server connection dropped"，
                # 本机回环实测必现）。读请求不受此限（服务端自行分片回包）。
                rf.MAX_REQUEST_SIZE = 64 * 1024
            except Exception:
                pass
            if offset:
                rf.seek(offset)
            with open(local_path, "rb") as lf:
                if offset:
                    lf.seek(offset)
                start = _t.time()
                base = offset
                while True:
                    # 协作式取消（用户停止）：块边界生效，断点保留可续传
                    from core import cancel as _cancel_mod
                    _cancel_mod.check()
                    chunk = lf.read(256 * 1024)
                    if not chunk:
                        break
                    rf.write(chunk)
                    offset += len(chunk)
                    if rate_kbps > 0:
                        _expect = (offset - base) / (rate_kbps * 1024.0)
                        _drift = _expect - (_t.time() - start)
                        if _drift > 0.05:
                            _t.sleep(min(_drift, 2.0))
            rf.flush()
        finally:
            try:
                rf.close()
            except Exception:
                pass
        return offset

    last_err = None
    attempts = max(1, min(101, int(attempts)))
    for attempt in range(1, attempts + 1):
        sftp = None
        part = remote_path + ".aidbm_part"
        try:
            client = _sftp_session_refresh(client, ssh_host=ssh_host)
            sftp = client.open_sftp()
            offset = 0
            try:
                offset = int(sftp.stat(part).st_size or 0)
            except OSError as exc:
                if exc.errno != 2:
                    raise
            try:
                lsize = os.path.getsize(local_path)
            except OSError:
                raise RuntimeError(f"本地文件不存在，无法推送：{local_path}")
            initial = os.stat(local_path)
            if offset > lsize or (offset and not _sftp_prefix_matches(
                    sftp, part, local_path, offset)):
                offset = 0
            resumed = offset > 0
            size = _push(sftp, part, offset)
            if size != lsize:
                raise RuntimeError(
                    f"推送字节数不一致（远端 {size} != 本地 {lsize}）")
            current = os.stat(local_path)
            if (initial.st_size, initial.st_mtime_ns, initial.st_ino) != (
                    current.st_size, current.st_mtime_ns, current.st_ino):
                raise RuntimeError("推送源文件在传输期间发生变化，未替换目标")
            if int(sftp.stat(part).st_size) != lsize or not _sftp_prefix_matches(
                    sftp, part, local_path, lsize):
                raise RuntimeError("推送完整性校验失败，未替换目标")
            # POSIX 原子覆盖；不支持扩展时仅在目标不存在的情况下标准 rename。
            try:
                sftp.posix_rename(part, remote_path)
            except OSError as exc:
                import errno
                unsupported = exc.errno in (errno.ENOSYS, errno.EOPNOTSUPP) or (
                    "unsupported" in str(exc).lower())
                if not unsupported:
                    raise
                sftp.rename(part, remote_path)
            if resumed:
                log.info("[remote_dump] 恢复推送断点续传完成: %s（从 %s 处继续）",
                         remote_path, db.human_size(offset))
            return {"remote_path": remote_path, "size": size, "resumed": resumed}
        except Exception as e:                # noqa: BLE001 - 瞬时重试
            last_err = e
            from core.engines.file import _is_transient
            if attempt >= attempts or not _is_transient(e):
                raise
            log.warning("[remote_dump] 恢复推送中断（第 %s/%s 次），退避后从断点重试: %s",
                        attempt, attempts, str(e)[:140])
            _retry_wait(attempt, retry_interval)
        finally:
            try:
                sftp.close()
            except Exception:
                pass
    raise last_err


def _remote_compress_pipe(enable: bool, level: int = None) -> str:
    """返回远端「dump | 压缩」管道片段：统一用 zstd。

    与本地 BackupEngine._resolve_compress_algo() 对齐（zstd 压缩率显著高于
    gzip，统一节省磁盘）。远端强制 `zstd -10 -c -`（级别与本地 _ZSTD_LEVEL=10
    对齐）：保证落盘后缀恒为 .zst，恢复端按 .zst 解压必然可逆；若远端确实未装
    zstd，dump 会直接报错，提示运维安装 zstd，而非悄悄回退 gzip 造成后缀/算法
    不一致导致恢复失败。enable=False 时返回空串（不压缩）。
    level: 任务级压缩级别，0/None 用默认 10。
    """
    if not enable:
        return ""
    lvl = level if level else 10
    return f" | zstd -{lvl} -c -"


def _remote_compress_algo(enable: bool) -> str:
    """返回远端实际使用的压缩算法（与 _remote_compress_pipe 一致）。"""
    if not enable:
        return "none"
    return "zstd"


def _remote_pv_throttle(task: dict) -> str:
    """返回远端「pv -L」限速管道片段（KB/s → 字节/秒）。

    仅当 task.bandwidth_limit>0 时使用；远端缺 pv 时返回空串（调用方直接拼接，
    无需判空），由上层日志提示限速被跳过。
    """
    try:
        bw = int(task.get("bandwidth_limit") or 0)
    except (TypeError, ValueError):
        bw = 0
    if not bw:
        return ""
    return f" | pv -L {bw * 1024}"


def _task_env_set_prefix() -> str:
    """任务环境变量的 Windows cmd 形态前缀（set K=V&& ...）。

    Windows OpenSSH 默认 shell 是 cmd，export 语法无效；set 变量以 && 串联。
    PATH 特殊：cmd 下用 set PATH=<user>;%PATH% 前缀合并。
    """
    task = _task_env_export_cv.get()
    # _task_env_export_cv 里存的是 bash export 串，Windows 通道需要原始键值；
    # 为避免二次解析，这里直接从当前上下文任务重取不可行——
    # 约定：set_task_env_export 时同时保存原始 env dict。
    env = dict(_task_env_dict_cv.get() or {})
    if not env:
        return ""
    parts = []
    user_path = env.pop("PATH", None)
    for k, v in env.items():
        parts.append(f"set {k}={str(v)}&& ")
    if user_path:
        parts.append(f"set PATH={user_path};%PATH%&& ")
    return "".join(parts)


def _wrap_login(shell_cmd: str, windows: bool = False) -> str:
    """将远程 shell 命令用 `bash -lc` 包裹。

    必要性：paramiko 的 exec_command 默认使用非交互、非登录 shell，
    **不加载** /etc/profile、~/.bash_profile 等。多数 Linux 把 mysqldump
    / xtrabackup / go 等放在 /usr/local/* 下，仅在 /etc/profile 中追加到
    PATH。直接执行会得到 rc=127 (command not found)。

    用 `bash -lc '...'` 强制作为 login shell 启动，加载 /etc/profile 后
    再执行命令。注意：必须把 shell_cmd 包成单引号字符串传入。

    windows=True：Windows OpenSSH 默认 shell 是 cmd，bash -lc 与 export
    均无效——不做 bash 包裹，环境变量改用 `set K=V&& ` 前缀注入。
    """
    if windows:
        return _task_env_set_prefix() + shell_cmd
    # 任务级自定义环境变量（extra_options.env_vars）统一注入：
    # 覆盖所有引擎的远程命令与自定义脚本，且不影响工具探测的 PATH 前缀逻辑
    prefix = _task_env_export_cv.get() or ""
    # 用单引号包，并用 sed 把命令里的单引号转义（'\'' 方式）
    escaped = (prefix + _remote_nice_prefix() + shell_cmd).replace("'", "'\\''")
    return f"bash -lc '{escaped}'"


def _resolve_remote_bin(client, tool: str, extra_paths: str = None) -> str | None:
    """在远端 SSH 上检测指定工具的实际路径。

    返回绝对路径；若找不到返回 None。

    extra_paths：任务级工具路径（PATH 前缀，冒号分隔），**最高优先级**——
    注入 command -v 的 PATH 且加入 find 候选目录，用于数据库服务器
    未配置环境变量时的手动兜底。

    探测顺序：
    0) PostgreSQL 家族工具：优先从运行中的 postgres 主进程推断 bin 目录。
       该目录中的工具版本与实例严格匹配，可避免 PATH 中旧版 pg_dump 干扰
       （例如 CentOS 自带 /usr/bin/pg_dump 不支持新版 pg_dump 语法）。
    1) bash -lc 'command -v <tool>'   （加载 /etc/profile 后查 PATH）
    2) find 在常见位置查找
       MySQL/MariaDB: /usr/local/mysql*/bin、/usr/local/mariadb*/bin、/opt/mysql*/bin
       PostgreSQL:    /usr/pgsql-*/bin、/usr/lib/postgresql/*/bin
       通用:           /usr/bin /usr/local/bin /opt
    """
    from core.engines.file import _ssh_exec_pipe

    # 0) PostgreSQL / Kingbase 家族工具：从运行中的数据库主进程定位 bin 目录。
    #    不少环境把 PG/金仓 二进制放在自定义目录（如 /pgdb/pgsql/bin、
    #    /opt/Kingbase/ES/V9/KESRealPro/*/Server/bin），且未加入 PATH；
    #    主进程路径必然真实存在且版本与实例严格匹配，据此可推断
    #    pg_dump/psql/ksql/sys_dump 等工具位置，避免 PATH 中旧版工具
    #    导致 "invalid option" 或 rc=127 类失败。
    _pg_like = ("ksql", "sys_dump", "sys_restore", "sys_basebackup",
                "sys_receivewal", "sys_dumpall",
                # 金仓物理恢复要用的实例控制工具（2026-11-13 170 实测：缺这两项
                # 会导致 resolve_remote_tool 只走 command -v/find 而漏掉
                # /opt/kingbase/... 小写安装目录，物理恢复直接报"远端未找到"）
                "sys_ctl", "sys_rewind")
    # openGauss：主进程名为 gaussdb，工具名为 gs_*（gs_dump/gs_basebackup/...）
    _gs_like = ("gs_dump", "gs_dumpall", "gs_restore", "gsql", "gs_basebackup",
                "gs_ctl", "gs_probackup", "gs_verifybackup")
    if (tool.startswith("pg_") or tool == "psql"
            or tool in _pg_like or tool in _gs_like):
        try:
            if tool in _gs_like:
                # openGauss：主进程名 gaussdb，客户端工具与其同目录（GAUSSHOME/bin）
                proc_cmd = (
                    r"ps -eo cmd= | awk '/\/gaussdb(\s|$)/ && !/awk/ && !/grep/ {print $1; exit}'"
                )
            elif tool in _pg_like:
                # 金仓：主进程名为 kingbase，工具在其 bin 目录
                proc_cmd = (
                    r"ps -eo cmd= | awk '/\/kingbase(\s|$)/ && !/awk/ && !/grep/ {print $1; exit}'"
                )
            else:
                proc_cmd = (
                    r"ps -eo cmd= | awk '/\/postgres(\s|$)/ && !/awk/ && !/grep/ {print $1; exit}'"
                )
            out2, _, rc2 = _ssh_exec_pipe(
                client, _wrap_login(proc_cmd), timeout=20
            )
            if rc2 == 0 and out2:
                pg_exe = out2.decode("utf-8", errors="replace").strip().split()[0]
                # 注意：pg_exe 是 Linux 路径，不能用 os.path.join（Windows 平台会产生反斜杠）
                pg_bin = pg_exe.rsplit("/", 1)[0]
                candidate = f"{pg_bin}/{tool}"
                verify_cmd = f"test -x {shlex.quote(candidate)} && echo {candidate}"
                out3, _, rc3 = _ssh_exec_pipe(
                    client, _wrap_login(verify_cmd), timeout=10
                )
                if rc3 == 0 and out3:
                    found = out3.decode("utf-8", errors="replace").strip()
                    if found.startswith("/"):
                        return found
        except Exception:
            pass

    common_dirs = (
        "/usr/bin /usr/sbin /usr/local/bin /usr/local/sbin /bin /sbin /opt "
        "/usr/local/mysql/bin /usr/local/mariadb/bin /opt/mysql*/bin /opt/database/bin "
        "/usr/pgsql-*/bin /usr/lib/postgresql/*/bin "
        "/usr/local/pgsql/bin /var/lib/pgsql/*/bin /opt/PostgreSQL/*/bin /opt/pg/*/bin "
        "/pgdb/pgsql/bin /pgdb/*/bin "
        # Oracle：静默安装常见目录（ORACLE_HOME 可能为 product/版本/dbhome_n 结构）
        "/u01/app/oracle/product/*/*/bin /u01/app/oracle/*/bin /home/oracle/product/*/*/bin "
        "/opt/oracle/product/*/*/bin /opt/oracle/product/*/*/dbhome_*/bin "
        "/opt/oracle/*/bin "
        # DM 达梦
        "/dm8/bin /opt/dmdbms/bin /home/dmdba/dmdbms/bin /opt/dm*/bin "
        # 人大金仓（V9 为 KESRealPro/<版本>/Server|ClientTools/bin 布局；
        # 170 实测 sys_ctl/ksql 在 <HOME>/ES/V9/Server/bin，与 kingbase 主进程
        # 所在 KESRealPro/<ver>/Server/bin 不同目录，必须两个都覆盖）
        "/opt/Kingbase/ES/V*/bin /opt/kingbase/*/bin /KingbaseES/V*/bin "
        "/opt/Kingbase/ES/V*/Server/bin /opt/kingbase/ES/V*/Server/bin "
        "/opt/kingbase/*/V*/Server/bin /opt/Kingbase/*/V*/Server/bin "
        "/opt/kingbase/*/V*/*/*/Server/bin /opt/Kingbase/*/V*/*/*/Server/bin "
        "/opt/Kingbase/ES/V*/KESRealPro/*/Server/bin "
        "/opt/kingbase/ES/V*/KESRealPro/*/Server/bin "
        "/opt/Kingbase/ES/V*/KESRealPro/*/ClientTools/bin "
        "/opt/kingbase/ES/V*/KESRealPro/*/ClientTools/bin "
        # openGauss（企业版/社区版安装布局：GAUSSHOME/bin 存放 gs_* 工具）
        "/opt/soft/openGauss/*/bin /opt/opengauss/*/bin /opt/openGauss/*/bin "
        "/usr/local/opengauss/bin /usr/local/openGauss/bin "
        "/opt/huawei/install/app/bin /opt/huawei/*/bin /opt/gauss/*/bin "
        "/gauss/*/bin /gaussdb/*/bin /opt/gaussdb/*/bin /home/omm/*/bin "
        # 磐维 PanWeiDB（openGauss 系，工具同名 gs_*；常见安装布局 panweidb/panwei）
        "/opt/panwei/*/bin /opt/panweidb/*/bin /opt/panwei*/app/bin "
        "/usr/local/panwei/bin /usr/local/panweidb/bin "
        "/data/panwei/*/bin /data/panweidb/*/bin /home/panwei/*/bin "
        # Redis / MongoDB
        "/usr/local/redis*/bin /usr/local/redis/bin /opt/redis*/bin "
        "/usr/local/mongodb*/bin /opt/mongodb*/bin /usr/local/mongodb/bin "
        # 通用自部署目录
        "/usr/local/*/bin /data/*/bin /data/*/*/bin /app/*/bin"
    )
    # config.TOOL_DIRS_LINUX 里声明的额外目录：此前该配置**从未被读取**，
    # 而达梦等目录在这里另写了一份硬编码，导致"改了配置不生效"。
    # 现在以配置为增量补充（默认值与下面硬编码一致，故行为不变）。
    try:
        import config as _cfg
        _extra_dirs = set()
        for _dirs in (getattr(_cfg, "TOOL_DIRS_LINUX", {}) or {}).values():
            for _d in (_dirs or []):
                if _d:
                    _extra_dirs.add(str(_d))
        if _extra_dirs:
            common_dirs = common_dirs + " " + " ".join(sorted(_extra_dirs))
    except Exception:  # noqa: BLE001 - 配置不可用不影响工具发现
        pass
    # 单条命令：先 command -v，再用 find 兜底（find 只在声明过的候选目录中找，
    # 绝不硬编码任何单一安装路径 —— 全部以 glob/枚举动态发现）
    tp = extra_paths or ""
    tp_export = _tool_path_export(tp)
    if tp:
        common_dirs = tp + " " + common_dirs
    cmd = (
        f"{tp_export}command -v {shlex.quote(tool)} 2>/dev/null || "
        f"find {common_dirs} -maxdepth 4 -name {shlex.quote(tool)} -type f -perm -u+x 2>/dev/null | head -1"
    )
    shell = _wrap_login(cmd)
    try:
        out, err, rc = _ssh_exec_pipe(client, shell, timeout=45)
    except Exception:
        return None
    if rc != 0:
        return None
    # out 是 bytes，需要 decode
    try:
        text = out.decode("utf-8", errors="replace")
    except Exception:
        return None
    candidates = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # command -v 可能输出 "alias xxx='...'" 之类的非路径；这里只接受绝对路径
    for c in candidates:
        if c.startswith("/"):
            return c

    return None


_remote_bin_cache: dict = {}


def resolve_remote_tool(ssh_host: dict, tool: str, check_user: str = None,
                        extra_paths: str = None) -> str:
    """解析远端数据库自带工具的绝对路径（带缓存），找不到返回 ""。

    解析顺序（绝不硬编码单一路径，全部动态发现）：
    0) extra_paths（任务级 tool_path，PATH 前缀）——手动兜底最高优先级；
    1) 以 check_user（如 oracle）身份 `command -v`（该用户的 profile PATH）；
    2) 以 SSH 登录用户 bash -lc `command -v`（/etc/profile）；
    3) 常见安装目录 glob 枚举 + find（覆盖 Oracle/DM/金仓/MySQL/PG/Redis/Mongo）。
    结果按 (host_key, tool, check_user, extra_paths) 缓存，避免同一任务内反复探测。
    """
    key = (ssh_host.get("host_key") or ssh_host.get("hostname") or "", tool,
           check_user or "", extra_paths or "")
    if key in _remote_bin_cache:
        return _remote_bin_cache[key]

    path = ""
    client = None
    try:
        client = _connect_isolated(ssh_host)
        # Windows 目标机：bash 的 command -v / find 全部无效，走 where + tool_path
        # + 内置目录候选（含 ...\tool → 同级 ...\bin 的自动修正）。
        if str((ssh_host or {}).get("os_type") or "").lower() == "windows":
            path = _resolve_remote_tool_windows(client, tool, extra_paths)
            if path:
                _remote_bin_cache[key] = path
            return path
        tp_export = _tool_path_export(extra_paths)
        if check_user:
            from core.engines.file import _ssh_exec_pipe
            inner = tp_export + f"command -v {shlex.quote(tool)} 2>/dev/null"
            probe = (f"su - {shlex.quote(check_user)} -c "
                     f"{shlex.quote(inner)}")
            out, _err, rc = _ssh_exec_pipe(client, _wrap_login(probe), timeout=30)
            text = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("/"):
                    path = line
                    break
        if not path:
            path = _resolve_remote_bin(client, tool, extra_paths=extra_paths) or ""
    except Exception:
        path = ""
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass

    if path:
        _remote_bin_cache[key] = path
    return path


def _connect_isolated(ssh_host: dict):
    """建立一条独立 SSH 连接（不经过连接池），用完即关，避免影响主流程的连接池。

    地址解析优先级与 _connect 保持一致：优先 host_key，其次 hostname/host/ip。
    Agent 通道（transport=agent）直接返回独立的 Agent 兼容客户端。
    """
    if (ssh_host or {}).get("transport") == "agent":
        from core.agent_client import connect_agent
        return connect_agent(ssh_host["hostname"],
                             int(ssh_host.get("port") or 8466),
                             ssh_host["agent_token"])
    import paramiko
    host_key = ssh_host.get("host_key")
    host = (ssh_host.get("hostname") or ssh_host.get("host") or ssh_host.get("ip"))
    if not host and not host_key:
        raise RuntimeError("ssh_host 缺少 host/ip")
    port = int(ssh_host.get("port") or 22)
    user = ssh_host.get("username") or "root"
    pw = ssh_host.get("password")
    priv_pem = ""
    if host_key:
        row = db.query_one(
            "SELECT password, private_key FROM ssh_hosts WHERE host_key=? LIMIT 1",
            (host_key,),
        )
        if row:
            pw = db.decrypt_secret(row["password"] or "")
            priv_pem = (row["private_key"] or "").strip()
    if host_key:
        # 复用 _connect 的地址解析逻辑（user@host:port 形式）
        addr = host_key
        if ":" in addr and not addr.startswith("["):
            parts = addr.rsplit(":", 1)
            _addr = parts[0]
            try:
                _port = int(parts[1])
            except ValueError:
                _port = 22
        else:
            _addr = addr
            _port = 22
        if "@" in _addr:
            _user, _hostname = _addr.split("@", 1)
        else:
            _user, _hostname = "root", _addr
        host, port, user = _hostname, _port, _user
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    # 握手抖动重试（与 file._get_ssh_client 同款）：本函数被工具探测
    # （resolve_remote_tool / remote_has_tool）高频调用、每次独立建连，
    # 连续建连极易撞上 sshd MaxStartups 瞬时限流（表现为 banner EOF /
    # SSHException），168 Oracle 11g 容器 E2E 实测触发。短暂退避重试。
    # 认证顺序：private_key（PEM 内容/路径）优先，失败回退密码。
    from core.ssh_hosts import load_pkey
    pkey = load_pkey(priv_pem)
    _ssh_exc = paramiko.ssh_exception.SSHException
    _auth_exc = paramiko.ssh_exception.AuthenticationException
    last_exc = None
    for _attempt in (1, 2, 3):
        try:
            if pkey is not None:
                try:
                    client.connect(host, port=port, username=user, pkey=pkey,
                                   timeout=15, allow_agent=False,
                                   look_for_keys=False)
                    last_exc = None
                    break
                except _auth_exc:
                    if not pw:
                        raise
                    # 密钥认证失败且无密码可用则抛出；有密码则回退密码认证
            # 无 pkey 且无密码（未纳管主机）→ 启用 agent/默认密钥探测，
            # 与 file._get_ssh_client 的 no_password 分支语义对齐
            _no_cred = (pkey is None and not pw)
            client.connect(host, port=port, username=user, password=pw,
                           timeout=15, allow_agent=_no_cred,
                           look_for_keys=_no_cred)
            last_exc = None
            break
        except _auth_exc:
            raise
        except (_ssh_exc, OSError, EOFError) as _exc:
            last_exc = _exc
            try:
                client.close()
            except Exception:
                pass
            time.sleep(1.5 * _attempt)
    if last_exc is not None:
        raise last_exc
    try:
        t = client.get_transport()
        if t is not None:
            t.set_keepalive(30)
    except Exception:
        pass
    return client


# ----------------------------- 远程 DUMP -----------------------------

def task_extra_dict(task: dict) -> dict:
    """解析任务 extra_options（兼容 dict 与 JSON 字符串两种形态）。"""
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except Exception:
            return {}
    return {}


def _arbitrate_rate(task: dict, extra: dict) -> int:
    """任务限速经全局带宽仲裁后的实际速率（KB/s，0=不限）。

    未配置 ``global_bandwidth_kbps`` 时等价于任务自身配置（零行为变化）；
    配置后按 Max-Min 分配——多任务并发不会把总出口打满。
    仲裁任何异常都回退任务原值：限速问题绝不影响备份主链路。
    """
    # 注意：_int 是 transfer_params 内部的嵌套函数，模块级这里拿不到；
    # 直接 int() 解析（None/空串/非法 → 0 = 不限速）。
    try:
        _raw_bw = task.get("bandwidth_limit")
        bw = int(_raw_bw) if _raw_bw not in (None, "") else 0
    except (TypeError, ValueError):
        bw = 0
    if not bw:
        return 0
    try:
        from core import bw_broker
        try:
            weight = float((extra or {}).get("bw_weight") or 1.0)
        except (TypeError, ValueError):
            weight = 1.0
        return int(bw_broker.effective_limit(task.get("id"), bw, weight=weight) or 0)
    except Exception:  # noqa: BLE001
        return bw


def transfer_params(task: dict) -> dict:
    """解析任务级「大流量传输」参数（高级选项 / extra_options 覆盖全局默认）。

    为什么要这套参数：10GB 级库在受限链路上一次要数小时，而旧实现把 dump
    超时写死 3600s、重试间隔写死 5s 指数退避，且失败后**从头重跑**。现把这些
    全部开放到任务级高级选项：
      cmd_timeout     单次执行总时长上限（秒），0 = 不限（大库备份推荐）
      idle_timeout    连续无数据输出上限（秒），0 = 不限（区分"大表读得慢"与"真卡死"）
      retry_max       失败重试次数
      retry_interval  重试间隔（秒，默认 60）
      resume          是否启用断点续传（中断后从已传输字节继续，不重跑 dump）
      rate_kbps       平台侧限速 KB/s（0=不限，不依赖远端 pv）
    """
    extra = task_extra_dict(task)

    def _int(*vals, default: int = 0) -> int:
        for v in vals:
            if v is None or v == "":
                continue
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
        return default

    resume = extra.get("resume_enabled")
    if resume is None:
        resume = getattr(config, "BACKUP_RESUME_ENABLED", True)
    else:
        resume = str(resume).lower() in ("1", "true", "yes", "on")

    return {
        "cmd_timeout": _int(extra.get("cmd_timeout"),
                            getattr(config, "BACKUP_CMD_TIMEOUT", 0), default=0),
        "idle_timeout": _int(extra.get("idle_timeout"),
                             getattr(config, "BACKUP_IDLE_TIMEOUT", 1800), default=1800),
        "retry_max": _int(extra.get("retry_max"),
                          getattr(config, "BACKUP_RETRY_MAX", 3), default=3),
        "retry_interval": _int(extra.get("retry_interval"),
                               getattr(config, "BACKUP_RETRY_INTERVAL", 60), default=60),
        "resume": bool(resume),
        "resume_ttl": _int(getattr(config, "BACKUP_RESUME_TTL", 43200), default=43200),
        # 限速：任务级 bandwidth_limit 经**全局带宽仲裁**（Max-Min）后下发。
        # 此前这里直读任务字段，形成"绕开 broker"的第二条路——多任务并发时
        # 全局配额形同虚设（2026-11-20 真机并发实测暴露：broker active 恒空）。
        # 未配置 global_bandwidth_kbps 时 effective_limit 原样返回，零行为变化。
        "rate_kbps": _arbitrate_rate(task, extra),
        "stable_secs": _int(extra.get("stable_secs"),
                            getattr(config, "BACKUP_STABLE_SECS", 20), default=20),
        "keep_remote_done": str(
            extra.get("keep_remote_done",
                      getattr(config, "BACKUP_REMOTE_KEEP_DONE", True))
        ).lower() in ("1", "true", "yes", "on"),
    }


def _resolve_mysql_dump_bin(client, task: dict, remote_cnf: str) -> str:
    """探测远端 mysqldump 真实路径，并按 MySQL/MariaDB 风味自动校正。

    必要性：paramiko exec_command 走非交互 shell，PATH 常缺 /usr/local/mysql/bin；
    同机共存 MySQL 与 MariaDB 客户端时 /usr/bin/mysqldump 可能被 MariaDB 版抢占
    （--set-gtid-purged 仅 MySQL 支持，风味不匹配会直接 unknown variable 失败）。
    """
    mysqldump_bin = _resolve_remote_bin(client, "mysqldump")
    if not mysqldump_bin:
        raise RuntimeError(
            "远端主机未找到 mysqldump（PATH 与 /usr/local/mysql*/bin、/usr/local/mariadb*/bin、/opt 均无）。"
            "请在远端安装 mysql-client 或 xtrabackup 后重试。"
        )

    try:
        from core.engines.file import _ssh_exec_pipe as _sep
        _mysql_cli = os.path.dirname(mysqldump_bin) + "/mysql"
        _vo, _ve, _vrc = _sep(
            client,
            _wrap_login(f"{shlex.quote(_mysql_cli)} --defaults-file={shlex.quote(remote_cnf)} "
                        f"-h 127.0.0.1 -P {int(task.get('port') or 3306)} -N -e \"SELECT VERSION();\" 2>/dev/null"),
            timeout=30)
        _server_ver = (_vo.decode("utf-8", "replace")
                       if isinstance(_vo, bytes) else str(_vo or "")).strip().splitlines()
        _server_ver = _server_ver[-1].strip() if _server_ver else ""
    except Exception:
        _server_ver = ""

    if _server_ver:
        def _dump_flavor(p: str) -> str:
            try:
                o, _e, _rc = _sep(client, _wrap_login(
                    f"{shlex.quote(p)} --version 2>/dev/null"), timeout=30)
                t = o.decode("utf-8", "replace") if isinstance(o, bytes) else str(o or "")
                return "mariadb" if "mariadb" in t.lower() else "mysql"
            except Exception:
                return ""
        want = "mariadb" if "mariadb" in _server_ver.lower() else "mysql"
        if _dump_flavor(mysqldump_bin) != want:
            try:
                fo, _fe, _frc = _sep(client, _wrap_login(
                    "find /usr/local /opt -maxdepth 4 -type f -name mysqldump "
                    "2>/dev/null | head -20"), timeout=30)
                ftxt = fo.decode("utf-8", "replace") if isinstance(fo, bytes) else str(fo or "")
                for cand in [c.strip() for c in ftxt.splitlines() if c.strip()]:
                    if cand != mysqldump_bin and _dump_flavor(cand) == want:
                        mysqldump_bin = cand
                        break
            except Exception:
                pass
    return mysqldump_bin


def _remote_server_flavor(client, task: dict, mysqldump_bin: str,
                          remote_cnf: str) -> str:
    """问目标端真实 DBMS 风味：``"mariadb"`` / ``"mysql"`` / ``""``（探测失败）。

    为什么不能信任务的 ``db_type``：客户常把 MariaDB 实例登记成 ``mysql``
    （反之亦然）。``--set-gtid-purged`` 只有 MySQL/Percona 的 mysqldump 认，
    一旦按错误风味拼参，MariaDB 目标会 100% 报
    ``unknown variable 'set-gtid-purged=OFF'``（rc=7）直接失败。
    """
    try:
        from core.engines.file import _ssh_exec_pipe as _sep
        cli = shlex.quote(os.path.dirname(mysqldump_bin) + "/mysql")
        port = int(task.get("port") or 3306)
        o, _e, _rc = _sep(
            client,
            _wrap_login(f"{cli} --defaults-file={shlex.quote(remote_cnf)} "
                        f"-h 127.0.0.1 -P {port} -N -e \"SELECT VERSION();\" "
                        f"2>/dev/null"), timeout=30)
        txt = o.decode("utf-8", "replace") if isinstance(o, bytes) else str(o or "")
        lines = [x.strip() for x in txt.strip().splitlines() if x.strip()]
        ver = lines[-1] if lines else ""
        if not ver:
            return ""
        return "mariadb" if "mariadb" in ver.lower() else "mysql"
    except Exception:  # noqa: BLE001 - 探测失败时按调用方的判断继续，不阻断备份
        return ""


def _build_mysql_dump_shell(client, task: dict, ssh_host: dict, mysqldump_bin: str,
                            remote_cnf: str, compress: int, extra_args: str = "") -> dict:
    """只负责「组装 mysqldump 命令行」，不负责执行。

    抽出来的原因：旧的「stdout 直传」与新的「远端落盘 + 断点续传」两条通道
    必须共用同一套参数，否则两边行为会慢慢漂移（--set-gtid-purged、压缩、
    XML 格式、schema_only/data_only 等一堆分支）。

    返回 dict：
      fmt     "single"（单库/多库/指定表）或 "multi-db-tar"（全实例逐库 tar）
      shell   未 wrap 的 shell 片段（fmt=multi-db-tar 时为空串）
      enable  是否启用 zstd 压缩
      suffix  建议落盘后缀（.sql.zst / .sql / .tar.gz）
      port    端口（全实例分支需要）
      extra   解析后的 extra_options（全实例分支需要）
    """
    db_name = task.get("db_name") or ""
    port = task.get("port") or 3306
    extra = task_extra_dict(task)
    # 按**目标端真实风味**纠偏参数：任务登记成 mysql 但实例其实是 MariaDB 时，
    # 这里必须剔掉 MariaDB 的 mysqldump 不认识的参数，否则 rc=7 必失败。
    flavor = _remote_server_flavor(client, task, mysqldump_bin, remote_cnf)
    if flavor == "mariadb" and "--set-gtid-purged" in (extra_args or ""):
        extra_args = " ".join(
            a for a in (extra_args or "").split()
            if not a.startswith("--set-gtid-purged"))
        logging.getLogger(__name__).warning(
            "[remote_dump] 任务登记的风味是 %s，但目标端实测为 MariaDB：已剔除 "
            "MariaDB 的 mysqldump 不支持的参数（--set-gtid-purged）",
            task.get("db_type") or "mysql")
    tables = as_name_list(extra.get("tables"))
    schemas = as_name_list(extra.get("schemas"))
    schema_only = bool(extra.get("schema_only"))
    data_only = bool(extra.get("data_only"))
    use_st = extra.get("single_transaction") is not False
    use_routines = extra.get("routines") is not False
    use_triggers = extra.get("triggers") is not False
    use_events = extra.get("events") is not False

    args = [
        mysqldump_bin, f"--defaults-file={remote_cnf}",
        "-h", "127.0.0.1", "-P", str(port),
    ]
    if use_st: args.append("--single-transaction")
    if use_routines: args.append("--routines")
    if use_triggers: args.append("--triggers")
    if use_events: args.append("--events")
    args.append("--default-character-set=utf8mb4")

    try:
        from core import dump_format as _dfmt
        _spec = _dfmt.resolve(task.get("db_type") or "mysql", extra, compress=bool(compress))
        if _spec.get("flag") == "--xml":
            args.append("--xml")
    except Exception:
        pass

    if tables:
        if not db_name:
            raise RuntimeError("指定表（tables）时必须同时填写 task.db_name 库名")
        args.append(db_name)
        args.extend(tables)
    elif schemas:
        args.append("--databases")
        args.extend(schemas)
    elif db_name:
        args.append("--databases")
        args.append(db_name)
    else:
        return {"fmt": "multi-db-tar", "shell": "", "enable": True,
                "suffix": ".tar.gz", "port": int(port), "extra": extra,
                "flavor": flavor}

    if schema_only:
        args.append("--no-data")
    if data_only:
        args.append("--no-create-info")
    if extra.get("gtid_purged"):
        pass
    elif extra_args:
        try:
            args.extend(shlex.split(str(extra_args)))
        except Exception:
            pass
    elif extra.get("extra_args"):
        try:
            args.extend(shlex.split(str(extra["extra_args"])))
        except Exception:
            pass
    else:
        try:
            import re as _re
            _mysql_bin = os.path.dirname(mysqldump_bin) + "/mysql"
            _vshell = (
                f"{shlex.quote(_mysql_bin)} --defaults-file={shlex.quote(remote_cnf)} "
                f"-h 127.0.0.1 -P {shlex.quote(str(port))} -N -e \"SELECT VERSION();\""
            )
            from core.engines.file import _ssh_exec_pipe
            _vout, _verr, _vrc = _ssh_exec_pipe(client, _wrap_login(_vshell), timeout=30)
            _vres = _vout.decode("utf-8", "replace") if isinstance(_vout, bytes) else str(_vout or "")
            _m = _re.search(r"(\d+)\.(\d+)\.", _vres)
            _maj, _min = (int(_m.group(1)), int(_m.group(2))) if _m else (8, 0)
        except Exception:
            _maj, _min, _vres = (8, 0), ""
        if (_maj, _min) >= (5, 6) and "mariadb" not in _vres.lower():
            args.append("--set-gtid-purged=OFF")

    shell = "set -o pipefail; " + " ".join(shlex.quote(a) for a in args)
    enable = bool(compress) and getattr(config, "COMPRESS_BY_DEFAULT", True)
    try:
        clvl = int(task.get("compress_level") or 0)
    except (TypeError, ValueError):
        clvl = 0
    # 远端缺 zstd 时降级为不压缩（落盘后缀随之改为 .sql，恢复端可直接灌入）。
    # 注意：用**当前已建立的连接**探测，避免 remote_has_tool 另起连接失败时
    # 把"连不上"误判成"没装 zstd"——那会让大库备份白白丢掉压缩。
    if enable:
        _has_zstd = False
        try:
            from core.engines.file import _ssh_exec_pipe as _sep2
            _zo, _ze, _zrc = _sep2(client, _wrap_login("command -v zstd 2>/dev/null"), timeout=30)
            _ztxt = _zo.decode("utf-8", "replace") if isinstance(_zo, bytes) else str(_zo or "")
            _has_zstd = bool(_ztxt.strip()) and _zrc == 0
        except Exception:
            _has_zstd = remote_has_tool(ssh_host, "zstd")   # 兜底：另起连接再试一次
        if not _has_zstd:
            enable = False
            logging.getLogger(__name__).warning(
                "[remote_dump] 远端主机 %s 未检测到 zstd，降级为不压缩",
                ssh_host.get("host") or ssh_host.get("ip"))
    # 限速统一由平台侧实现（_ssh_exec_stream.rate_kbps），不再依赖远端 pv
    shell += _remote_compress_pipe(enable, clvl)
    return {"fmt": "single", "shell": shell, "enable": enable,
            "suffix": (".sql.zst" if enable else ".sql"),
            "port": int(port), "extra": extra}


def _remote_mysql_dump(task: dict, ssh_host: dict, compress: int, extra_args: str = "") -> tuple:
    """在远端数据库服务器以 mysqldump 导出，返回 (原始字节, 产物格式, 是否压缩)。

    支持四种备份范围（按 extra_options / task.db_name 自动判定）：
    1) extra.schemas 非空  → --databases schema1 schema2 ...
    2) extra.tables 非空   → --databases <db_name> table1 table2 ...
    3) task.db_name 非空   → --databases <db_name>
    4) 上述都为空          → 全实例（逐库 .sql → tar.gz + manifest，
                              默认排除系统库；extra.include_system_dbs=true 包含）

    关键修复（paramiko PATH 问题）：
    1) 先用 _resolve_remote_bin 探测 mysqldump 真实路径（绕开非交互 shell 的 PATH 缺失）
    2) shell 命令用 _wrap_login 包裹（即 `bash -lc '...'`），强制加载 /etc/profile
    """
    client = _connect(ssh_host)
    sftp = client.open_sftp()
    cnf_local = tempfile.mktemp(suffix=".cnf")
    user = task.get("username") or "root"
    pw = db.decrypt_secret(task.get("password") or "")
    # 用二进制写，避免 Windows \r\n 被传到远端导致 mysql 客户端解析失败
    fd = os.open(cnf_local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(f"[client]\nuser={user}\npassword={pw}\n".encode("utf-8"))
    # 凭据文件曾写死 /tmp/bk_rdump.cnf：同一台数据库服务器并发跑两个 MySQL
    # 备份时，后写者覆盖先写者 → 两个任务共用同一份账号密码（认证失败或连到
    # 别人的实例）。改为任务级唯一路径，并落在任务暂存目录（/tmp 是 tmpfs 时
    # resolve_stage_dir 会自动换到数据盘）。
    from core.engines.file import _ssh_exec_pipe as _sep_cnf
    _cnf_dir = resolve_stage_dir(client, task, "mysql").rstrip("/")
    try:
        _sep_cnf(client, _wrap_login("mkdir -p %s" % shlex.quote(_cnf_dir)),
                 timeout=30)
    except Exception:  # noqa: BLE001 - 建目录失败让 sftp.put 报真实错误
        pass
    remote_cnf = "%s/bk_rdump_t%s_%d.cnf" % (
        _cnf_dir, int(task.get("id") or 0), os.getpid())
    try:
        sftp.put(cnf_local, remote_cnf)
        try:
            sftp.chmod(remote_cnf, 0o600)
        except Exception:
            pass
    finally:
        os.remove(cnf_local)

    # 1) 探测 mysqldump 真实路径（含 MySQL/MariaDB 风味校正）
    mysqldump_bin = _resolve_mysql_dump_bin(client, task, remote_cnf)

    # 2) 组装 mysqldump 命令行（与「远端落盘 + 断点续传」通道共用同一套参数，
    #    避免两条通道的 --set-gtid-purged / 压缩 / 格式分支各自漂移）
    spec = _build_mysql_dump_shell(client, task, ssh_host, mysqldump_bin,
                                   remote_cnf, compress, extra_args)
    if spec["fmt"] == "multi-db-tar":
        # 全实例：逐库 .sql → tar.gz（默认排除系统库）
        data = _remote_mysql_full_instance_tar(
            client, mysqldump_bin, remote_cnf, spec["port"], spec["extra"],
            spec.get("flavor") or "",
            stage=prepare_stage(client, task, "mysql_full_instance",
                                label="MySQL 全实例逐库 dump")[0])
        return data, "multi-db-tar", True
    shell = spec["shell"]
    enable = spec["enable"]

    wrapped = _wrap_login(shell)
    p = transfer_params(task)
    try:
        from core.engines.file import _ssh_exec_pipe
        # 超时改为任务级（默认不限时长，只由空闲超时兜底），
        # 避免 10GB 级备份被写死的 3600s 砍掉后从头重跑。
        out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=p["cmd_timeout"])
        if rc != 0:
            raise RuntimeError(f"远程 mysqldump 失败(rc={rc}, bin={mysqldump_bin}): {err[:600]}")
        # 防御：mysqldump 异常时也可能产生极小的压缩产物
        # （zstd 帧头 ~15 字节；20 字节阈值覆盖空文件）
        if enable and len(out) <= 20:
            raise RuntimeError(
                f"远程 mysqldump 疑似失败：zstd 压缩后仅 {len(out)} 字节（stderr: {err[:200]}）"
            )
        return out, "single", enable
    finally:
        try:
            sftp.remove(remote_cnf)
        except Exception:
            pass
        sftp.close()


def _remote_pg_dump(task: dict, ssh_host: dict, compress: int) -> tuple:
    """在远端数据库服务器以 pg_dump 导出，返回 (原始字节, 产物格式)。

    支持多模式：
    1) extra.schemas 非空  → -n s1 -n s2 ...（多 schema）
    2) extra.tables 非空   → -t tbl1 -t tbl2 ...（限定表）
    3) task.db_name 非空   → -d <db>
    4) 上述都为空          → 全实例（逐库 tar + manifest；extra.all_db_mode
                              == "dumpall" 时改为 sys_dumpall 整实例 SQL 流）
    """
    return _pg_family_dump(task, ssh_host, "postgresql", compress)


def _remote_kingbase_dump(task: dict, ssh_host: dict, compress: int) -> tuple:
    """在远端数据库服务器以 sys_dump 导出，返回 (原始字节, 产物格式)。

    工具解析使用 resolve_remote_tool（kingbase 用户 profile 优先），兼容
    V8/V9 客户端工具不在 root PATH 的现场（如 ClientTools/Server 自定义目录）。
    全实例语义见 _pg_family_dump（PG 系不存在 --all-databases 参数）。
    """
    return _pg_family_dump(task, ssh_host, "kingbase", compress)


def _remote_opengauss_dump(task: dict, ssh_host: dict, compress: int,
                           db_type: str = "opengauss") -> tuple:
    """在远端数据库服务器以 gs_dump 导出，返回 (原始字节, 产物格式)。

    openGauss/磐维客户端工具通常只对 omm 用户可见（GAUSSHOME/bin），工具解析走
    resolve_remote_tool(check_user=omm)；gs_* 动态库依赖由 LD_LIBRARY_PATH 兜底。
    全实例语义见 _pg_family_dump（openGauss/磐维无 --all-databases，逐库 tar.gz）。
    """
    return _pg_family_dump(task, ssh_host, db_type, compress)


# 旧实现占位（由下方 PG 系共用实现整体接管）：
# ---------------------------------------------------------------------------
# PG 系（PostgreSQL / KingbaseES）共用 dump 实现
# ---------------------------------------------------------------------------
# 关键修正：pg_dump/sys_dump 是单库工具，不存在 mysqldump 的 --all-databases
# 参数。全实例备份 = 枚举库 → 逐库 dump（-Fc，各自一致性快照）+
# dumpall --globals-only（角色/表空间等全局对象）→ 打包 tar.gz + manifest.json。

# 各库类型差异点（工具名候选 / 系统目录 / 维护库候选 / 密码环境变量）
_PG_FAMILY_TOOLING = {
    "postgresql": {
        "label": "PostgreSQL",
        "dump_tool": "pg_dump",
        "restore_candidates": ("pg_restore",),
        "query_candidates": ("psql",),
        "dumpall_candidates": ("pg_dumpall",),
        "catalog_table": "pg_database",
        "maint_candidates": ("postgres", "template1"),
        "default_port": 5432,
        "default_user": "postgres",
        "check_user": None,
        "env_exports": ("PGPASSWORD",),
        "db_type": "postgresql",
    },
    # 国产 PG 系发行版（瀚高/优炫）：工具链与社区 PostgreSQL 同名同用法，
    # 仅默认端口/展示名差异——条目内容与 postgresql 相同，db_type 各自标识。
    "highgo": {
        "label": "HighGo",
        "dump_tool": "pg_dump",
        "restore_candidates": ("pg_restore",),
        "query_candidates": ("psql",),
        "dumpall_candidates": ("pg_dumpall",),
        "catalog_table": "pg_database",
        "maint_candidates": ("postgres", "template1"),
        "default_port": 5866,
        "default_user": "postgres",
        "check_user": None,
        "env_exports": ("PGPASSWORD",),
        "db_type": "highgo",
    },
    "uxdb": {
        "label": "UXDB",
        "dump_tool": "pg_dump",
        "restore_candidates": ("pg_restore",),
        "query_candidates": ("psql",),
        "dumpall_candidates": ("pg_dumpall",),
        "catalog_table": "pg_database",
        "maint_candidates": ("postgres", "template1"),
        "default_port": 5432,
        "default_user": "postgres",
        "check_user": None,
        "env_exports": ("PGPASSWORD",),
        "db_type": "uxdb",
    },
    "kingbase": {
        "label": "KingbaseES",
        "dump_tool": "sys_dump",
        "restore_candidates": ("sys_restore", "pg_restore"),
        "query_candidates": ("ksql", "sys_psql", "psql"),
        "dumpall_candidates": ("sys_dumpall", "kb_dumpall", "ksy_dumpall", "pg_dumpall"),
        # V8/V009R003 系统目录为 sys_database；V9R1 为 pg_database——运行时探测
        "catalog_candidates": ("sys_database", "pg_database"),
        "maint_candidates": ("test", "postgres", "security", "template1"),
        "default_port": 54321,
        "default_user": "system",
        "check_user": "kingbase",
        # V8 兼容 PGPASSWORD；V9 起用 KINGBASE_PASSWORD，两个都注入最稳
        "env_exports": ("KINGBASE_PASSWORD", "PGPASSWORD"),
        "db_type": "kingbase",
    },
    # openGauss（华为开源高斯，PG 9.2 内核分支）：
    # - 工具族名为 gs_*：gs_dump/gs_dumpall/gs_restore/gsql
    # - 集群属主为 omm，客户端工具通常只在其 profile PATH 中可见 → check_user=omm
    # - gs_* 动态链接 GAUSSHOME/lib，远端执行需注入 LD_LIBRARY_PATH（set_lib_path）
    # - 密码统一走 PGPASSWORD（gsql/gs_dump/gs_basebackup 均支持）
    "opengauss": {
        "label": "openGauss",
        "dump_tool": "gs_dump",
        "restore_candidates": ("gs_restore",),
        "query_candidates": ("gsql", "psql"),
        "dumpall_candidates": ("gs_dumpall", "pg_dumpall"),
        "catalog_table": "pg_database",
        # openGauss gs_dump 不支持 -d（PG 写法），库名是位置参数
        "dbname_positional": True,
        # openGauss sha256 认证下原生客户端（gs_dump/gsql/gs_restore/gs_dumpall/
        # gs_basebackup）不读 PGPASSWORD/PGPASSFILE，必须 -W 显式传密码
        # （密码进 argv 为 openGauss 平台限制，如实记录）
        "use_w_password": True,
        "maint_candidates": ("postgres", "template1"),
        "default_port": 5432,
        "default_user": "omm",
        "check_user": "omm",
        "env_exports": ("PGPASSWORD",),
        "db_type": "opengauss",
        "set_lib_path": True,
    },
    # 华为 GaussDB（openGauss 血缘）：工具族与 openGauss 同名同用法
    "gaussdb": {
        "label": "GaussDB",
        "dump_tool": "gs_dump",
        "restore_candidates": ("gs_restore",),
        "query_candidates": ("gsql", "psql"),
        "dumpall_candidates": ("gs_dumpall", "pg_dumpall"),
        "catalog_table": "pg_database",
        "dbname_positional": True,
        "use_w_password": True,
        "maint_candidates": ("postgres", "template1"),
        "default_port": 8000,
        "default_user": "omm",
        "check_user": "omm",
        "env_exports": ("PGPASSWORD",),
        "db_type": "gaussdb",
        "set_lib_path": True,
    },
    # 海量 Vastbase（PostgreSQL 系）：工具族同 PG（部分版本提供 vs_* 前缀）
    "vastbase": {
        "label": "Vastbase",
        "dump_tool": "pg_dump",
        "restore_candidates": ("pg_restore",),
        "query_candidates": ("psql",),
        "dumpall_candidates": ("pg_dumpall",),
        "catalog_table": "pg_database",
        "maint_candidates": ("postgres", "template1"),
        "default_port": 5432,
        "default_user": "postgres",
        "check_user": None,
        "env_exports": ("PGPASSWORD",),
        "db_type": "vastbase",
    },
    # 磐维 PanWeiDB（openGauss 系商业发行版，中国移动 × 华为）：
    # 工具族与 openGauss 完全同名同用法（gs_dump/gs_restore/gsql/gs_dumpall/
    # gs_basebackup），GAUSSHOME/LD_LIBRARY_PATH 环境约定一致；集中式与分布式
    # 均经 CN/实例以同套参数导出。sha256 认证同样不读 PGPASSWORD → -W 显式传密码。
    "panwei": {
        "label": "PanWeiDB（磐维）",
        "dump_tool": "gs_dump",
        "restore_candidates": ("gs_restore",),
        "query_candidates": ("gsql", "psql"),
        "dumpall_candidates": ("gs_dumpall", "pg_dumpall"),
        "catalog_table": "pg_database",
        "dbname_positional": True,
        "use_w_password": True,
        "maint_candidates": ("postgres", "template1"),
        "default_port": 12800,
        "default_user": "omm",
        "check_user": "omm",
        "env_exports": ("PGPASSWORD",),
        "db_type": "panwei",
        "set_lib_path": True,
    },
}


def _pg_family_parse_extra(task: dict) -> dict:
    """解析 extra_options（dict 或 JSON 字符串），容忍脏数据。"""
    raw_eo = task.get("extra_options")
    if isinstance(raw_eo, dict):
        return raw_eo
    if isinstance(raw_eo, str) and raw_eo.strip():
        try:
            return json.loads(raw_eo)
        except Exception:
            return {}
    return {}


def _pg_family_env_exports(cfg: dict, pw: str, bin_path: str = "") -> str:
    """密码只走环境变量，不进 argv（各类型注入自己认的环境变量集）。

    openGauss（cfg.set_lib_path）额外注入 GAUSSHOME/PATH/LD_LIBRARY_PATH：
    gs_* 客户端工具默认从 <GAUSSHOME>/lib 加载动态库，且 GAUSSHOME 往往只在
    omm 用户的 profile 中定义；SSH 非登录 shell 下直接调用绝对路径会报
    "error while loading shared libraries"，故按工具路径反推 GAUSSHOME 兜底。
    """
    exports = " ".join(f"export {e}={shlex.quote(pw)};" for e in cfg["env_exports"])
    if cfg.get("set_lib_path"):
        if bin_path:
            guess = f"$(dirname $(dirname {shlex.quote(bin_path)}))"
        else:
            guess = '"${GAUSSHOME:-}"'
        exports += (
            f' [ -n "${{GAUSSHOME:-}}" ] || export GAUSSHOME={guess};'
            ' export LD_LIBRARY_PATH="$GAUSSHOME/lib:${LD_LIBRARY_PATH:-}";'
            ' export PATH="$GAUSSHOME/bin:$PATH";'
        )
    return exports


def _pg_w_pass(cfg: dict, pw: str) -> str:
    """openGauss 的 -W 密码参数片段（sha256 认证不读 PGPASSWORD，必须 -W）。

    非 openGauss（未声明 use_w_password）或无密码时返回空串。
    注意：密码会出现在进程 argv 中，这是 openGauss sha256 认证的平台限制
    （PGPASSWORD/PGPASSFILE 均不生效），无更安全的非交互通道。
    """
    if cfg.get("use_w_password") and pw:
        return " -W " + shlex.quote(pw)
    return ""


def _pg_family_resolve_query_bin(client, cfg) -> str:
    """定位交互式 SQL 客户端（ksql/sys_psql/psql），用于枚举库与建库。"""
    for name in cfg["query_candidates"]:
        p = _resolve_remote_bin(client, name)
        if p:
            return p
    return ""


def _pg_family_resolve_dumpall_bin(client, cfg) -> str:
    """定位 dumpall 工具（sys_dumpall/kb_dumpall/pg_dumpall，版本间命名不一）。"""
    for name in cfg["dumpall_candidates"]:
        p = _resolve_remote_bin(client, name)
        if p:
            return p
    return ""


def _pg_family_full_instance_shell(client, cfg: dict, dump_bin: str,
                                   user: str, pw: str, port: int,
                                   include_sys: bool = False,
                                   tool_path: str = "",
                                   stage: str = "") -> str:
    """全实例备份脚本（stdout=tar.gz 流）：逐库 dump + globals + manifest。

    每库 -Fc（独立一致性快照，支持并行恢复）；单库失败即整体失败（rc=32）；
    dumpall 缺失/失败仅降级跳过 globals（在 manifest 中标记），不阻塞备份。
    默认排除系统库（SYSTEM_DBS），include_sys=True 时包含。

    ``stage``：远端逐库 dump 的工作目录基座（默认回退 /tmp）。客户机 /tmp
    常是 tmpfs 或根分区，**整实例逐库 dump 会先占满它**——与全实例恢复的解包
    目录同源风险，由调用方传任务暂存目录。
    """
    from core.engines.file import _ssh_exec_pipe

    query_bin = _pg_family_resolve_query_bin(client, cfg)
    if not query_bin:
        raise RuntimeError(
            f"远端主机未找到 SQL 客户端（{'/'.join(cfg['query_candidates'])}），"
            "无法枚举数据库清单以执行全实例备份。")
    dumpall_bin = _pg_family_resolve_dumpall_bin(client, cfg)

    env = _pg_family_env_exports(cfg, pw, bin_path=dump_bin)
    # 系统目录表：V8/V009R003=sys_database、V9R1=pg_database —— 候选探测
    catalogs = cfg.get("catalog_candidates") or (cfg["catalog_table"],)
    maints = " ".join(cfg["maint_candidates"])
    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    # 备份记录归属的 db_type：优先取 cfg 显式声明（openGauss 等新增类型）
    db_type = cfg.get("db_type") or (
        "kingbase" if cfg["dump_tool"].startswith("sys_") else "postgresql")

    # 系统库排除：SQL 层 NOT IN 过滤（include_sys 时不过滤）
    sys_dbs = SYSTEM_DBS.get(db_type) or ()
    if include_sys or not sys_dbs:
        cond = "NOT datistemplate"
    else:
        excl = ",".join(f"'{d}'" for d in sys_dbs)
        cond = f"NOT datistemplate AND datname NOT IN ({excl})"

    lines = [
        "set -eu",
        env,
        _tool_path_export(tool_path) or "true;",
        f"DUMP_BIN={shlex.quote(dump_bin)}",
        f"QUERY_BIN={shlex.quote(query_bin)}",
        f"DUMPALL_BIN={shlex.quote(dumpall_bin or '')}",
        # 工作目录基座：父目录必须存在（mktemp -d 不自建父目录）
        f"mkdir -p {shlex.quote(stage.rstrip('/') if stage else '/tmp')}",
        f"PORT={int(port)}",
        f"USERQ={shlex.quote(user)}",
        # openGauss：-W 密码参数（sha256 认证不读 PGPASSWORD；非 openGauss 为空）
        f"WARG={shlex.quote(_pg_w_pass(cfg, pw).strip())}",
        'WORK=$(mktemp -d ' + shlex.quote(
            (stage.rstrip("/") if stage else "/tmp") + "/bp_fullinst.XXXXXX") + ')',
        "trap 'rm -rf \"$WORK\"' EXIT",
        'mkdir -p "$WORK/dbs"',
        f'MAINTS="{maints}"',
        f'CATALOGS="{(" ".join(catalogs))}"',
        'DBS=""',
        "for MDB in $MAINTS; do",
        '  for CAT in $CATALOGS; do',
        f'    if DBS=$("$QUERY_BIN" -h 127.0.0.1 -p $PORT -U "$USERQ" $WARG -d "$MDB" -t -A '
        f'-c "SELECT datname FROM $CAT WHERE {cond} ORDER BY 1" 2>/dev/null) '
        '&& [ -n "$DBS" ]; then MAINT="$MDB"; break 2; fi',
        "  done",
        "done",
        '[ -n "${DBS:-}" ] || { echo "no backupable databases after filtering'
        ' (system dbs excluded; set include_system_dbs=true to include)" >&2; exit 31; }',
        'for d in $DBS; do',
        '  "$DUMP_BIN" -h 127.0.0.1 -p $PORT -U "$USERQ" $WARG -Fc -f "$WORK/dbs/$d.dump" "$d" > /dev/null'
        ' || { echo "dump failed for db $d" >&2; exit 32; }',
        "done",
        'GLOBALS="no"',
        'if [ -n "$DUMPALL_BIN" ]; then',
        '  if "$DUMPALL_BIN" -h 127.0.0.1 -p $PORT -U "$USERQ" $WARG -g > "$WORK/globals.sql" '
        '2>"$WORK/globals.err" && [ -s "$WORK/globals.sql" ]; then GLOBALS="yes"; '
        'else GLOBALS="failed"; fi',
        "fi",
        'DBJSON=$(printf \'%s\\n\' "$DBS" | awk \'BEGIN{ORS="";first=1} '
        '{if(!first)print ","; printf "\\"%s\\"",$0; first=0}\')',
        f'printf \'{{"format":"multi-db-tar","db_type":"{db_type}",'
        '"generated_at":"' + ts + '","globals":"%s","include_system_dbs":'
        + ("true" if include_sys else "false") + ',"databases":[%s]}\' '
        '"$GLOBALS" "$DBJSON" > "$WORK/manifest.json"',
        'if [ -s "$WORK/globals.sql" ]; then',
        '  tar -czf - -C "$WORK" manifest.json dbs globals.sql',
        "else",
        '  tar -czf - -C "$WORK" manifest.json dbs',
        "fi",
    ]
    return "\n".join(lines)


def _pg_family_full_instance_tar(client, cfg: dict, dump_bin: str,
                                 user: str, pw: str, port: int,
                                 include_sys: bool = False,
                                 tool_path: str = "") -> bytes:
    """全实例备份（bytes 形态，供 remote_db_dump 兼容通道使用）。"""
    from core.engines.file import _ssh_exec_pipe
    script = _pg_family_full_instance_shell(
        client, cfg, dump_bin, user, pw, port, include_sys, tool_path)
    wrapped = _wrap_login(script)
    out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=7200)
    if rc != 0:
        raise RuntimeError(
            f"远程全实例备份失败(rc={rc}, bin={dump_bin}): {err[:800]}")
    if len(out) <= 100:
        raise RuntimeError(
            f"远程全实例备份疑似失败：tar 流仅 {len(out)} 字节（stderr: {err[:200]}）")
    return out


def _pg_family_dumpall_shell(client, cfg: dict,
                             user: str, pw: str, port: int,
                             tool_path: str = "", stage: str = "") -> str:
    """整实例 SQL 流脚本（stdout=SQL 文本，extra.all_db_mode="dumpall"）。"""
    from core.engines.file import _ssh_exec_pipe
    dumpall_bin = _pg_family_resolve_dumpall_bin(client, cfg)
    if not dumpall_bin:
        raise RuntimeError(
            f"远端主机未找到 dumpall 工具（{'/'.join(cfg['dumpall_candidates'])}）。"
            "可在 extra_options 中去掉 all_db_mode 使用默认逐库 tar 模式。")
    env = _pg_family_env_exports(cfg, pw, bin_path=dumpall_bin)
    wpass = _pg_w_pass(cfg, pw)
    # gs_dumpall 的进度输出同样走 stdout 会污染 SQL 流：一律 -f 落盘再回传
    tmpf = f"{stage or '/tmp'}/.aidbm_ogdumpall_{os.getpid()}_{int(time.time())}"
    shell = (
        f"set -o pipefail; {_tool_path_export(tool_path)}{env} "
        f"{dumpall_bin} -h 127.0.0.1 -p {port} -U {shlex.quote(user)}{wpass} "
        f"-f {tmpf} > /dev/null && cat {tmpf}; RC=$?; rm -f {tmpf}; exit $RC"
    )
    return shell


def _pg_family_dumpall_stream(client, cfg: dict,
                              user: str, pw: str, port: int,
                              tool_path: str = "") -> bytes:
    """整实例 SQL 流（bytes 形态，供 remote_db_dump 兼容通道使用）。"""
    from core.engines.file import _ssh_exec_pipe
    shell = _pg_family_dumpall_shell(client, cfg, user, pw, port, tool_path)
    out, err, rc = _ssh_exec_pipe(client, _wrap_login(shell), timeout=7200)
    if rc != 0:
        # dumpall_bin 只存在于 _pg_family_dumpall_shell 内，此处引用会抛
        # NameError 并吞掉远端真实 stderr；错误消息只保留可判定的 rc/err。
        raise RuntimeError(
            f"远程 dumpall 失败(rc={rc}): {err[:600]}")
    return out


def _pg_family_dump_shell(task: dict, ssh_host: dict, db_type: str,
                          compress: int) -> tuple:
    """PG 系统一 dump：构建远端 shell（stdout=产物流）。

    返回 (client, shell, kind)：
    - kind="single"       单库/多表/多 schema dump（-Fc 自带压缩或 -Fp 纯文本）
    - kind="multi-db-tar" 全实例逐库 tar.gz（含 manifest.json + globals.sql）
    - kind="dumpall"      整实例 SQL 流（extra.all_db_mode="dumpall" 时）

    shell 形态供两条通道共用：bytes 兼容通道（remote_db_dump）与
    stage 落盘 + 断点续传拉回通道（remote_db_dump_to_file）。
    """
    cfg = _PG_FAMILY_TOOLING[db_type]
    client = _connect(ssh_host)
    # 少数必须落盘的通道（-Fd 目录格式 / dumpall / openGauss -f）用**任务暂存
    # 目录**而不是硬编码 /tmp：/tmp 常被挂成 tmpfs，大库直接把内存吃光
    # （2026-11-22 实测 170 因 /tmp 是 1.5G tmpfs 导致可用内存掉到 48MB）。
    try:
        # prepare_stage：解析(tmpfs 规避) + mkdir + 空间预检 + 告警回传。
        # -Fd 目录格式与产物同大小，缺预检会跑到一半 ENOSPC。
        _stage, _stage_warn = prepare_stage(
            client, task, kind=db_type, label="%s 暂存" % db_type,
            log=logging.getLogger(__name__).warning)
    except RuntimeError:
        raise
    except Exception:                            # noqa: BLE001
        _stage = task_stage_dir(task)
    tp = task_tool_path(task)
    dump_bin = resolve_remote_tool(
        ssh_host, cfg["dump_tool"], check_user=cfg["check_user"], extra_paths=tp)
    if not dump_bin:
        raise RuntimeError(
            f"远端主机未找到 {cfg['dump_tool']}"
            "（root/数据库用户 PATH 与常见安装目录均无）。"
            "请确认数据库服务端/客户端工具已安装后重试。")

    user = task.get("username") or cfg["default_user"]
    pw = db.decrypt_secret(task.get("password") or "")
    db_name = task.get("db_name") or ""
    port = int(task.get("port") or cfg["default_port"])
    # 导出格式：由任务 extra_options.dump_format 决定（auto 时保持历史行为：
    # 开压缩 -Fc / 未开压缩 -Fp）。目录格式 -Fd 需在远端打包成 tar 流再拉回。
    from core import dump_format as _dfmt
    extra0 = _pg_family_parse_extra(task)
    spec = _dfmt.resolve(db_type, extra0, compress=bool(compress))
    fmt_flag = spec.get("flag") or ("-Fc" if compress else "-Fp")
    is_dir_fmt = bool(spec.get("dir"))
    # 引擎并行度（单任务内部）：目录格式下 pg_dump/gs_dump -j N。
    try:
        from core import parallel_plan as _pp
        jobs = int(_pp.resolve(task)["workers"])
    except Exception:
        jobs = 1
    extra = extra0
    schemas = as_name_list(extra.get("schemas"))
    tables = as_name_list(extra.get("tables"))

    # ---- 全实例：逐库 tar / dumpall（勾选全部库或库名为空，且未指定表/schema）----
    if ((extra.get("use_all_db") or not db_name)
            and not schemas and not tables):
        # 默认仅备份业务库（排除系统库），extra.include_system_dbs=true 时包含
        include_sys = bool(extra.get("include_system_dbs"))
        if (extra.get("all_db_mode") or "").strip().lower() == "dumpall":
            return (client,
                    _pg_family_dumpall_shell(
                        client, cfg, user, pw, port, tool_path=tp,
                        stage=_stage),
                    "dumpall")
        return (client,
                _pg_family_full_instance_shell(
                    client, cfg, dump_bin, user, pw, port, include_sys,
                    tool_path=tp, stage=_stage),
                "multi-db-tar")

    # ---- 单库/多表/多 schema（原有行为）----
    # 注意：不使用 "-f -"（显式指定 stdout）。某些环境下 pg_dump 的 "-f -"
    # 参数异常导致输出 0 字节；不带 -f 时默认输出 stdout，行为一致且兼容性更好。
    env = _pg_family_env_exports(cfg, pw, bin_path=dump_bin)
    base = (
        f"set -o pipefail; {_tool_path_export(tp)}{env} "
        f"{dump_bin} -h 127.0.0.1 -p {port} -U {shlex.quote(user)} {fmt_flag}"
    )

    # 库名传法：PG/金仓用 -d；openGauss gs_dump 不支持 -d，库名为位置参数
    wpass = _pg_w_pass(cfg, pw)
    if cfg.get("dbname_positional"):
        db_ref = (shlex.quote(db_name) + wpass) if db_name else wpass
    else:
        db_ref = (f"-d {shlex.quote(db_name)}" + wpass) if db_name else wpass

    if tables:
        if not db_name:
            raise RuntimeError("指定表（tables）时必须同时填写库名（db_name）")
        target_args = f"{db_ref} " + " ".join(
            f"-t {shlex.quote(t)}" for t in tables)
    elif schemas:
        target_args = (f"{db_ref} " if db_ref else "") + " ".join(
            f"-n {shlex.quote(s)}" for s in schemas)
    else:
        target_args = db_ref

    extra_args = ""
    if extra.get("extra_args"):
        try:
            shlex.split(str(extra["extra_args"]))
            extra_args = " " + str(extra["extra_args"])
        except Exception:
            pass

    if is_dir_fmt:
        # 目录格式（-Fd）：远端先 dump 到临时目录，再打成 tar.gz 流拉回；
        # 落盘后缀由调用方按 dump_format 决定（.dir.tar.gz）。
        work = f"{_stage}/.bk_pgdir_{os.getpid()}_{int(time.time())}"
        shell = (
            f"set -o pipefail; {_tool_path_export(tp)}{env} "
            # gs_dump -Fd 要求目标目录不存在（工具自行创建），只预建父目录
            f"rm -rf {work} && mkdir -p {work} && "
            f"{dump_bin} -h 127.0.0.1 -p {port} -U {shlex.quote(user)} {fmt_flag} "
            f"{('-j %d ' % jobs) if jobs > 1 else ''}"
            f"-f {work}/db {target_args}{extra_args} > /dev/null && "
            f"tar -C {work} -czf - db; RC=$?; rm -rf {work}; exit $RC"
        )
    else:
        if cfg.get("dbname_positional"):
            # openGauss gs_dump：任何格式都必须 -f 落盘（含 -Fp——
            # gs_dump 的进度输出走 stdout，直接流式拉回会污染产物），
            # 先落盘到临时文件再 cat 回传；gs_dump 自身的 stdout（进度）丢弃
            tmpf = f"{_stage}/.aidbm_ogdump_{os.getpid()}_{int(time.time())}"
            shell = (
                f"set -o pipefail; {_tool_path_export(tp)}{env} "
                f"{dump_bin} -h 127.0.0.1 -p {port} -U {shlex.quote(user)} {fmt_flag} "
                f"-f {tmpf} {target_args}{extra_args} > /dev/null && "
                f"cat {tmpf}; RC=$?; rm -f {tmpf}; exit $RC"
            )
        else:
            shell = f"{base} {target_args}{extra_args}"
    return client, shell, "single"


def _pg_family_dump(task: dict, ssh_host: dict, db_type: str, compress: int) -> tuple:
    """PG 系统一 dump（bytes 兼容通道，供 remote_db_dump 使用）。"""
    client, shell, kind = _pg_family_dump_shell(task, ssh_host, db_type, compress)
    from core.engines.file import _ssh_exec_pipe
    out, err, rc = _ssh_exec_pipe(client, _wrap_login(shell), timeout=3600)
    if rc != 0:
        raise RuntimeError(
            f"远程 {_PG_FAMILY_TOOLING[db_type]['dump_tool']} 失败"
            f"(rc={rc}): {err[:600]}")
    if kind == "single" and compress and len(out) <= 20:
        raise RuntimeError(
            f"远程 {_PG_FAMILY_TOOLING[db_type]['dump_tool']} 疑似失败："
            f"-Fc 压缩后仅 {len(out)} 字节（stderr: {err[:200]}）")
    return out, kind



def _remote_redis_dump_shell(task: dict, ssh_host: dict) -> tuple:
    """redis-cli --rdb - 的远端 shell（stdout=RDB 流）。返回 (client, shell)。"""
    client = _connect(ssh_host)
    redis_cli = _resolve_remote_bin(client, "redis-cli")
    if not redis_cli:
        raise RuntimeError(
            "远端主机未找到 redis-cli，按数据库服务器零安装原则，"
            "将回退平台服务端 redis-cli 直连远程执行。"
        )
    host = task.get("host") or "127.0.0.1"
    port = task.get("port") or 6379
    pw = db.decrypt_secret(task.get("password") or "")
    auth_args = ""
    if pw:
        auth_args = f" -a {shlex.quote(pw)}"
    shell = (
        f"{redis_cli} -h {shlex.quote(host)} -p {port}{auth_args} --rdb -"
    )
    return client, shell


def _remote_redis_dump(task: dict, ssh_host: dict) -> bytes:
    """在远端备份机执行 redis-cli --rdb -，把 RDB 数据流拉回到本地。"""
    client, shell = _remote_redis_dump_shell(task, ssh_host)
    wrapped = _wrap_login(shell)
    from core.engines.file import _ssh_exec_pipe
    out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=3600)
    if rc != 0:
        raise RuntimeError(f"远程 redis-cli --rdb 失败(rc={rc}): {err[:600]}")
    if len(out) <= 20:
        raise RuntimeError(f"远程 redis-cli --rdb 疑似失败：仅 {len(out)} 字节（stderr: {err[:200]}）")
    return out


def _remote_mongodb_dump_shell(task: dict, ssh_host: dict, compress: int) -> tuple:
    """mongodump 归档流的远端 shell。返回 (client, shell, compressed)。"""
    client = _connect(ssh_host)
    mongodump = _resolve_remote_bin(client, "mongodump")
    pushed_tool = ""
    tool_note = ""
    if not mongodump:
        # 远端零安装：从平台 ToolPack 推送 mongodump 到 /tmp 临时执行（用完清理），
        # 不再要求用户去数据库服务器装 mongodb-database-tools。
        from core import toolpack
        mongodump, tool_note = toolpack.push_tool(client, "mongodump",
                                                   label="MongoDB 逻辑备份")
        pushed_tool = mongodump
    host = task.get("host") or "127.0.0.1"
    port = task.get("port") or 27017
    user = task.get("username") or ""
    pw = db.decrypt_secret(task.get("password") or "")
    db_name = task.get("db_name") or ""

    auth_args = ""
    if user:
        auth_args += f" --username {shlex.quote(user)}"
    if pw:
        auth_args += f" --password {shlex.quote(pw)}"
    # 认证库必须显式给（2026-11-29 真实实例暴露）：管理账号通常建在 admin，
    # 而 mongodump 默认用 --db 指定的库做认证库 → 目标库不存在该用户时
    # 直接 "Authentication failed"（SSH 通道踩到，本机通道早已修过）。
    _extra_auth = (_pg_family_parse_extra(task) or {}).get("authSource")
    _auth_db = str(_extra_auth or ("admin" if user else "")).strip()
    if _auth_db:
        auth_args += f" --authenticationDatabase {shlex.quote(_auth_db)}"

    db_args = f" --db {shlex.quote(db_name)}" if db_name else ""
    # oplog 捕获（时点恢复前置）：mongodump --oplog 要求整库导出，与 --db 互斥。
    # 显式开启时去掉 --db 并加 --oplog，产物内多出 oplog.bson，配合恢复侧
    # --oplogReplay / --oplogLimit 做时间点恢复。
    extra = _pg_family_parse_extra(task)
    oplog_on = bool(extra.get("oplog")) or bool(task.get("oplog_capture"))
    if oplog_on:
        db_args = ""
    oplog_arg = " --oplog" if oplog_on else ""

    # 导出格式（extra_options.dump_format）：archive(默认单文件归档) /
    # gzip(mongodump 自带 --gzip 压缩归档) / directory(--out 目录，远端打 tar.gz 流)
    from core import dump_format as _dfmt
    spec = _dfmt.resolve("mongodb", extra, compress=bool(compress))
    base_shell = (f"{mongodump} --host {shlex.quote(host)} --port {port}"
                  f"{auth_args}{db_args}{oplog_arg}")
    clean = toolpack.cleanup_suffix(pushed_tool) if pushed_tool else ""
    if spec.get("dir"):
        # 目录格式工作区：任务级暂存目录（整库解包落盘，/tmp 会撑爆根分区）
        work = (task_stage_dir(task)
                + f"/.bk_mongo_{os.getpid()}_{int(time.time())}")
        shell = (f"set -o pipefail; rm -rf {work} && mkdir -p {work} && "
                 f"{base_shell} --out {work} && tar -C {work} -czf - .; RC=$?; "
                 f"rm -rf {work}" + (f"; rm -f {pushed_tool}" if pushed_tool else "") +
                 f"; exit $RC")
        return client, shell, False
    if spec.get("value") == "gzip":
        # mongodump 自带 gzip：不再外挂 zstd，避免双重压缩
        shell = base_shell + " --archive --gzip" + clean
        return client, shell, False

    shell = base_shell + " --archive"
    # 统一压缩：--archive 输出到 stdout，外挂 zstd（与本地 mongodump 对齐），
    # 节省磁盘；恢复端按落盘后缀 .archive.zst 用 zstd 解压后 --archive 导入。
    # 远端缺 zstd 时降级为不压缩，避免整条管道 rc=127 导致备份失败。
    if compress and not remote_has_tool(ssh_host, "zstd"):
        logging.getLogger(__name__).warning(
            "[remote_dump] 远端主机 %s 未安装 zstd，MongoDB 远程备份降级为不压缩",
            ssh_host.get("host") or ssh_host.get("ip"),
        )
        compress = False
    if compress:
        # 必须加 pipefail：`mongodump ... | zstd` 时 shell 的 rc 取**最后一个**
        # 命令（zstd）的状态，mongodump 不存在/认证失败（rc=127/1）会被吞掉，
        # 只留下一个 13 字节的空 zstd 帧并当成"备份成功"——2026-11-13
        # MongoDB 真机实测：170 上没有 mongodump，平台却报 success、产物 13 B，
        # 恢复时才报"解压 zstd 失败"。pipefail 让上游失败立刻冒泡回退。
        shell = "set -o pipefail; " + shell + " | zstd -10 -c -"
        # 推送工具的清理放在管道之后，用 PIPESTATUS 保留 mongodump 的真实 rc
        if pushed_tool:
            shell += (f"; _BPIPE=${{PIPESTATUS[0]}}; rm -f {pushed_tool}; "
                      f"(exit $_BPIPE)")
    elif pushed_tool:
        shell += clean
    return client, shell, bool(compress)


def _remote_mongodb_dump(task: dict, ssh_host: dict, compress: int) -> bytes:
    """mongodump 归档流（bytes 兼容通道，供 remote_db_dump 使用）。"""
    client, shell, compressed = _remote_mongodb_dump_shell(task, ssh_host, compress)
    wrapped = _wrap_login(shell)
    from core.engines.file import _ssh_exec_pipe
    # 超时改为任务级（默认不限时长，只由空闲超时兜底），避免大库被 3600s 砍掉后重跑
    out, err, rc = _ssh_exec_pipe(
        client, wrapped, timeout=transfer_params(task)["cmd_timeout"])
    if rc != 0:
        raise RuntimeError(f"远程 mongodump 失败(rc={rc}): {err[:600]}")
    if compressed and len(out) <= 20:
        raise RuntimeError(f"远程 mongodump 疑似失败：压缩后仅 {len(out)} 字节（stderr: {err[:200]}）")
    return out, bool(compressed), "single"


def remote_exec_and_fetch(ssh_host: dict, remote_cmd: str, remote_path: str,
                          timeout: int = 7200) -> bytes:
    """在远端执行命令，并通过 SFTP 取回产物文件。

    适用于 Oracle expdp / 达梦 dexp 等无法直接输出到 stdout 的工具：
    命令在远端生成文件后，通过 SFTP 把文件拉取回备份平台。
    """
    client = _connect(ssh_host)
    try:
        wrapped = _wrap_login(remote_cmd)
        from core.engines.file import _ssh_exec_pipe
        _out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=timeout)
        if rc != 0:
            raise RuntimeError(f"远程命令失败(rc={rc}): {err[:600]}")
        sftp = client.open_sftp()
        try:
            with io.BytesIO() as buf:
                sftp.getfo(remote_path, buf)
                buf.seek(0)
                return buf.read()
        finally:
            sftp.close()
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass


def remote_exec_fetch_to_file(ssh_host: dict, remote_cmd: str, remote_path: str,
                              final_path: str, *, task: dict = None,
                              timeout: int = 7200, label: str = "") -> dict:
    """remote_exec_and_fetch 的落盘续传变体：产物以断点续传方式拉回 final_path。

    适用达梦 dexp / Oracle expdp 等"远端生成文件"型工具——旧实现 sftp.getfo
    把整个产物读进内存；本变体按已传字节增量续拉（限速 + 瞬时重试随
    sftp_pull_resumable 内置）。
    """
    client = _connect(ssh_host)
    try:
        wrapped = _wrap_login(remote_cmd)
        from core.engines.file import _ssh_exec_pipe
        _out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=timeout)
        if rc != 0:
            raise RuntimeError(f"远程命令失败(rc={rc}): {err[:600]}")
        t = task or {}
        return sftp_pull_resumable(
            client, remote_path, final_path, task=t,
            key=os.path.basename(remote_path), db_type="fixed",
            host_key=(ssh_host or {}).get("host_key", ""),
            has_rc=False, label=label or os.path.basename(remote_path))
    finally:
        if client:
            try:
                client.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# 远端落盘 + 断点续传（10GB 级备份能否跑完的关键）
#
# 背景：旧实现把 mysqldump 的 stdout 直接经 SSH 管道拉回平台内存。管道是流式
# 的，**没有偏移量语义**——一旦超时/断链，只能从头重跑 dump。用户实测 10GB
# 库在 600KB/s 链路上传了 1.4GB 后被 3600s 超时砍掉，重试又从 0 开始，永远跑不完。
#
# 现改为两段式：
#   1) 远端后台导出（setsid nohup，SSH 断开也继续，不占平台带宽）
#   2) 平台按 offset 增量拉取（边导出边传），中断后从已拉字节继续，**不重跑导出**
# --------------------------------------------------------------------------- #

_SFTP_READ_CHUNK = 4 * 1024 * 1024


def _remote_stage_dir() -> str:
    """远端暂存目录（关键点：不能装任何东西，只是临时落盘）。"""
    return getattr(config, "BACKUP_REMOTE_STAGE", "/tmp/bk_stage")



def ssh_host_for_stdin(ssh_host: dict) -> dict:
    """需要 stdin 灌入的操作（mysqldump 导入 / pg_restore COPY / impdp USERID）。

    Agent 协议不传 stdin（agent 侧 subprocess 用 stdin=DEVNULL），因此这些操作
    在 Agent 通道上必然失败（"agent 通道暂不支持 stdin 灌入"）。这里把通道
    换成同机已纳管的 SSH 主机——功能等价，且不违反「目标端零安装」。
    找不到 SSH 主机时原样返回（让调用方如实报错）。
    """
    h = dict(ssh_host or {})
    if str(h.get("transport") or "").lower() != "agent":
        return h
    host = str(h.get("hostname") or h.get("host") or "").strip()
    if not host:
        return h
    try:
        from core import ssh_hosts
        for row in ssh_hosts.list_hosts(include_secret=True):
            if str(row.get("hostname") or "") != host:
                continue
            # 不能按端口匹配：Agent 描述符的 port 是 agent 服务端口（8466），
            # 同机纳管 SSH 的 port 是 22，强求一致会导致回退永远找不到主机，
            # 恢复继续走 Agent 通道并报「不支持 stdin 灌入」（171 实测）。
            # 只按 hostname 匹配：同机 SSH 即为所需通道。
            out = dict(row)
            out["transport"] = "ssh"
            out["_stdin_fallback"] = True
            return out
    except Exception:
        pass
    return h


def cleanup_remote_stage_dirs(client, *paths, timeout: int = 40) -> None:
    """回收平台自己在远端 mkdir 出来的暂存目录（**只删空目录**）。

    背景：产物拉回后我们会 ``rm -rf`` 掉产物本身，但 ``/tmp/bk_stage`` 这类由平台
    创建的目录会留下空壳。它虽然不占空间，却与「目标端零残留」的承诺不符，也会被
    ``core.agentless.audit`` 的 A2 分节如实判为 WARN。

    刻意用 ``rmdir`` 而非 ``rm -rf``：只要目录里还有本平台其他任务的产物、
    **或客户自己的任何东西**，系统就会拒绝删除（Directory not empty），
    因此不会误删，也不需要为并发加锁。
    """
    from core.engines.file import _ssh_exec_pipe as _pipe   # 局部导入避免循环依赖

    log = logging.getLogger(__name__)
    for d in _stage_dir_candidates(paths):
        try:
            _out, err, rc = _pipe(client, _wrap_login(
                "rmdir %s" % shlex.quote(d)), timeout=timeout)
            err = (err or "").strip() if isinstance(err, str) else \
                (err.decode("utf-8", "replace").strip() if err else "")
            log.info("[remote_dump] 回收远端空目录 %s: %s",
                     d, "已回收" if rc == 0 else "保留（%s）" % (err[:120] or rc))
        except Exception as e:  # noqa: BLE001 - best-effort，失败不影响备份结果
            log.warning("[remote_dump] 回收远端空目录 %s 异常: %s", d, str(e)[:120])


def _stage_dir_candidates(paths) -> list[str]:
    """把产物路径展开成"平台自己创建的那几层目录"，从深到浅去重。

    **绝不越过根级目录**：像 ``/tmp``、``/var`` 这类由操作系统/客户使用的目录，
    一律不作为候选（早期实现曾一路展开到 ``/tmp`` 本身并在其为空时被 rmdir 掉，
    ——已修。这里的要求是：宁可留一个空目录，也不能碰别人的目录。
    """
    out: list[str] = []
    for raw in paths or ():
        cur = str(raw or "").rstrip("/")
        cur = cur.rsplit("/", 1)[0] if "/" in cur else ""   # 产物本身是文件，只要它的上级目录
        while cur:
            parent = cur.rsplit("/", 1)[0]
            if (not parent) or parent == "/" or cur.count("/") < 2:
                break
            if cur not in out:
                out.append(cur)
            cur = parent
    return out


def _resume_part_path(final_path: str, task: dict, db_type: str, key: str = "") -> str:
    """本地半成品路径：**与时间戳无关**，否则重试换了产物名就命中不了断点。

    key: 同一任务可能有多份产物（RMAN 多个备份片 / PG 多个 tar / 脚本产物多文件），
         用 key 区分，避免互相覆盖断点。
    """
    d = os.path.dirname(final_path) or "."
    suffix = ""
    if key:
        suffix = "_" + re.sub(r"[^0-9A-Za-z._-]", "_", str(key))[:60]
    return os.path.join(d, f".resume_t{int(task.get('id') or 0)}_{db_type}{suffix}.part")


def _meta_read(part_path: str) -> dict:
    try:
        if not os.path.exists(part_path + ".meta"):
            return {}
        with open(part_path + ".meta", "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _meta_write(part_path: str, meta: dict) -> None:
    try:
        tmp = part_path + ".meta.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(tmp, part_path + ".meta")
    except Exception:
        pass


def _meta_drop(part_path: str) -> None:
    for p in (part_path, part_path + ".meta", part_path + ".meta.tmp"):
        try:
            os.remove(p)
        except OSError:
            pass


def _meta_usable(meta: dict, ssh_host: dict, spec: dict, p: dict) -> bool:
    """断点是否可续用：同一主机 + 压缩/格式参数一致 + 未过期。"""
    if not meta.get("remote_path"):
        return False
    if (meta.get("host") or "") != (ssh_host.get("host") or ssh_host.get("ip") or ""):
        return False
    if bool(meta.get("compressed")) != bool(spec.get("enable")):
        return False
    if (meta.get("suffix") or "") != (spec.get("suffix") or ""):
        return False
    try:
        age = time.time() - float(meta.get("started_at") or 0)
    except (TypeError, ValueError):
        age = 0
    return age <= float(p.get("resume_ttl") or 43200)


def _remote_breakpoint_alive(sftp, meta: dict) -> bool:
    """远端断点是否还活着：`.part` 存在且长度不小于本地已传偏移。

    被判死的典型场景：客户清了 /tmp、目标机重启、或上一次断点被外部/上一次失败
    清理过，而本地 meta 还在（且在 TTL 内）。此时若照旧走「续传」，就会一直等一个
    永远不会出现的产物，每次都超时失败——实测线上任务连续多轮失败且报错里的
    remote_path 始终是同一个远古 tag。这种情况必须作废断点、重新导出。
    """
    rp = meta.get("remote_path")
    if not rp:
        return False
    try:
        st = sftp.stat(rp)
        rsize = int(st.st_size or 0)
    except Exception:  # noqa: BLE001 - 取不到 = 远端产物已不存在
        return False
    try:
        offset = int(meta.get("offset") or 0)
    except (TypeError, ValueError):
        offset = 0
    if offset and rsize < offset:      # 远端产物比已传的还短 → 被截断/重建过
        return False
    return True


def _cleanup_remote(sftp, meta: dict) -> None:
    """清理远端暂存产物（成功/断点作废时；best-effort，失败不影响主流程）。

    除了产物自身，还会顺带回收平台**自己创建的**那几层暂存目录
    （``/tmp/bk_stage/fixed`` 之类）：只回收已经变成空目录的层，里面只要还有
    任何东西（客户的、其他任务的、未完成的续传分片）系统都会拒绝删除。
    """
    paths = [meta.get(k) for k in ("remote_path", "rc_path", "err_path", "sh_path")]
    for path in paths:
        if not path:
            continue
        try:
            sftp.remove(path)
        except Exception:  # noqa: BLE001 - best-effort
            pass
    for d in _stage_dir_candidates(paths):
        try:
            sftp.rmdir(d)
        except Exception:  # noqa: BLE001 - 非空目录会失败，正是我们要的保护
            pass


def _remote_rc_ready(sftp, rc_path: str):
    """远端导出是否结束：返回 (ready, rc)。rc!=0 表示导出失败。"""
    try:
        st = sftp.stat(rc_path)
        if int(st.st_size or 0) <= 0:
            return False, -1
        with sftp.open(rc_path, "r") as f:
            raw = f.read().decode("utf-8", "replace").strip()
        if not raw:
            return False, -1
        return True, int(raw.splitlines()[-1])
    except OSError as exc:
        if exc.errno == 2:
            return False, -1
        raise
    except ValueError:
        return False, -1


def _sftp_read_tail(sftp, path: str, limit: int = 800) -> str:
    try:
        with sftp.open(path, "r") as f:
            txt = f.read().decode("utf-8", "replace")
        return txt[-limit:]
    except Exception:
        return ""


def _start_remote_dump(client, sftp, spec: dict, stage: str, sh_path: str,
                       remote_path: str, err_path: str, rc_path: str) -> None:
    """在远端后台启动 dump（setsid 脱离 SSH 会话，平台断线也不中断导出）。"""
    # 先确保暂存目录存在：SFTP 不会递归创建父目录，否则写脚本直接 ENOENT
    try:
        sftp.stat(stage)
    except Exception:
        try:
            sftp.mkdir(stage)
        except Exception:
            pass
    # exec 2> err：整条管道（含 mysqldump 自身）的 stderr 都要落文件。
    # 之前把 2> 写在管道末尾只捕获了 zstd 的 stderr，导出失败时查不到原因。
    script = (
        "#!/bin/bash\n"
        f"exec 2> {shlex.quote(err_path)}\n"
        f"{spec['shell']} > {shlex.quote(remote_path)}\n"
        f"RC=$?\n"
        f"echo $RC > {shlex.quote(rc_path)}\n"
        "exit $RC\n"
    )
    with sftp.open(sh_path, "wb") as rf:
        rf.write(script.encode("utf-8"))
    try:
        sftp.chmod(sh_path, 0o700)
    except Exception:
        pass
    from core.engines.file import _ssh_exec_pipe
    start_cmd = _wrap_login(
        f"mkdir -p {shlex.quote(stage)} && rm -f {shlex.quote(rc_path)} && "
        f"setsid nohup bash -lc {shlex.quote(sh_path)} </dev/null >/dev/null 2>&1 & "
        f"sleep 1; echo started")
    _o, _e, _rc = _ssh_exec_pipe(client, start_cmd, timeout=60)
    logging.getLogger(__name__).info(
        "[remote_dump] 远端后台导出已启动: %s -> %s", sh_path, remote_path)


def _sftp_pull_incremental(sftp, remote_path: str, rc_path: str, local_path: str,
                           meta: dict, p: dict, label: str = "",
                           rate_kbps: int = 0, has_rc: bool = True,
                           stable_secs: float = None, tee_writer=None) -> int:
    """按 offset 增量拉取远端文件：边导出边传，中断后从断点继续。

    has_rc: 远端是否有「完成标记」（rc 文件）。逻辑备份产物由 dump 脚本写 rc；
            **固定产物**（xtrabackup / pg_basebackup / tar 流 / expdp .dmp /
            SQL Server .bak 等）没有 rc，改由 stable_secs 判定写盘结束。
    stable_secs: 固定产物专用——远端文件连续 N 秒不再增长即认为写完。
                 默认取任务级 stable_secs（config.BACKUP_STABLE_SECS，20s）。

    返回已拉取的总字节数（含断点前已有的部分）。
    """
    import time as _t
    has_rc = bool(has_rc and rc_path)
    try:
        stable_secs = float(stable_secs if stable_secs is not None
                            else (p.get("stable_secs") or 20))
    except (TypeError, ValueError):
        stable_secs = 20.0
    _stable_since = None
    offset = int(meta.get("offset") or 0)
    if os.path.exists(local_path):
        try:
            # 续传点以本地半成品**实际大小**为准：meta 只在心跳时落盘，
            # 崩溃/重试间隔内已写入的字节不会反映在 meta 里——若按 meta
            # offset 续传会把这段字节重复拼接（产物 sha 必不一致）。
            offset = os.path.getsize(local_path)
        except OSError:
            offset = 0
    else:
        offset = 0

    # 远端刚启动时产物文件可能还没创建 → 等它出现（最长等 60s，期间若已判失败则报错）
    rf = None
    _wait_start = _t.time()
    while rf is None:
        try:
            rf = sftp.open(remote_path, "rb")
            break
        except OSError as exc:
            if exc.errno != 2:
                raise
            if has_rc:
                _ready0, _rc0 = _remote_rc_ready(sftp, rc_path)
                if _ready0:
                    raise RuntimeError(
                        f"远端导出已结束(rc={_rc0})但产物文件不存在，无法续传")
                _wait_limit = 60
            else:
                _wait_limit = 300          # 固定文件：物理备份可能仍在补齐
            if _t.time() - _wait_start > _wait_limit:
                raise RuntimeError(
                    f"等待远端产物生成超时（{_wait_limit}s）：{remote_path}")
            _t.sleep(0.5)
    try:
        # paramiko 默认单请求 32KB，大文件下请求往返成为瓶颈 → 调大到 512KB
        try:
            rf.MAX_REQUEST_SIZE = 512 * 1024
        except Exception:
            pass
        base_offset = offset      # 限速预算起点（续传时已有进度不计入）
        lf = open(local_path, "ab" if offset else "wb")
        start = _t.time()
        last_hb = start
        hb_bytes = offset
        idle_since = _t.time()
        meta["offset"] = offset
        _meta_write(local_path, meta)
        try:
            while True:
                # 协作式取消（用户停止）：块边界生效，断点保留可续传
                from core import cancel as _cancel_mod
                _cancel_mod.check()
                try:
                    rsize = int(sftp.stat(remote_path).st_size)
                except OSError:
                    raise
                if rsize < offset:
                    raise RuntimeError("传输期间远端文件被截断，断点保留且未发布备份")
                if rsize > offset:
                    rf.seek(offset)
                    while offset < rsize:
                        chunk = rf.read(min(_SFTP_READ_CHUNK, rsize - offset))
                        if not chunk:
                            break
                        lf.write(chunk)
                        if tee_writer is not None:
                            # 边拉边切块入池：与写本地文件同一份字节，零二次读盘
                            tee_writer.write(chunk)
                        offset += len(chunk)
                        idle_since = _t.time()
                        # 平台侧限速（KB/s）：按"应耗时"补 sleep，不依赖远端 pv。
                        # 注意块粒度是 4MB（_SFTP_READ_CHUNK），补睡上限必须
                        # 覆盖单块应耗时间（512KB/s 下单块 8s）——写死 2s 会把
                        # 限速顶穿成 ~1.5MB/s（实测）。
                        if rate_kbps > 0:
                            _expect = (offset - base_offset) / (rate_kbps * 1024.0)
                            _drift = _expect - (_t.time() - start)
                            if _drift > 0.05:
                                _t.sleep(min(_drift, 60.0))
                        now = _t.time()
                        if now - last_hb >= 30:
                            spd = (offset - hb_bytes) / max(now - last_hb, 0.001) / (1024 * 1024)
                            try:
                                logging.getLogger(__name__).info(
                                    "[remote_dump] 拉取进度%s: 已传 %s，速率 %.1f MB/s",
                                    f"（{label}）" if label else "",
                                    db.human_size(offset), spd)
                                from core import oplog
                                op = oplog.current()
                                if op:
                                    op.info("备份数据拉取进度: 已传 %s（速率 %.1f MB/s，耗时 %.0fs）%s",
                                            db.human_size(offset), spd, now - start,
                                            f"[{label}]" if label else "")
                            except Exception:
                                pass
                            last_hb = now
                            hb_bytes = offset
                            lf.flush()
                            meta["offset"] = offset
                            _meta_write(local_path, meta)
                    lf.flush()
                    meta["offset"] = offset
                    _meta_write(local_path, meta)
                now = _t.time()
                if has_rc:
                    ready, rc = _remote_rc_ready(sftp, rc_path)
                    if ready:
                        if rc != 0:
                            raise RuntimeError(f"远端导出失败(rc={rc})，断点保留且未发布备份")
                        try:
                            rsize2 = int(sftp.stat(remote_path).st_size)
                        except OSError:
                            raise
                        if offset >= rsize2:
                            break
                        continue
                else:
                    # 固定文件（物理备份产物 / expdp dmp / .bak 等）：已读满且
                    # 连续 stable_secs 秒不再增长 → 认为远端写盘结束
                    try:
                        rsize2 = int(sftp.stat(remote_path).st_size)
                    except OSError:
                        raise
                    if offset >= rsize2:
                        if _stable_since is None:
                            _stable_since = now
                        elif (now - _stable_since) >= stable_secs:
                            break
                    else:
                        _stable_since = None
                if p.get("cmd_timeout") and (now - start) > float(p["cmd_timeout"]):
                    raise RuntimeError(
                        f"备份传输超时（{p['cmd_timeout']}s，已传 {db.human_size(offset)}），"
                        f"断点已保留，下一次执行自动续传")
                if p.get("idle_timeout") and (now - idle_since) > float(p["idle_timeout"]):
                    raise RuntimeError(
                        f"远端导出空闲超时（{p['idle_timeout']}s 无新增数据，"
                        f"已传 {db.human_size(offset)}）")
                _t.sleep(0.5)
        finally:
            lf.close()
            meta["offset"] = offset
            _meta_write(local_path, meta)
    finally:
        try:
            rf.close()
        except Exception:
            pass
    return offset


# --------------------------------------------------------------------------- #
# 固定产物续传：物理备份 tar 流 / Oracle Data Pump .dmp / SQL Server .bak /
#              达梦备份集 tar / 自定义脚本产物 / 文件备份归档
#
# 与逻辑备份（mysqldump 等）的差别只有两点：
#   1) **不产生 rc 标记文件** → 改用「远端文件连续 stable_secs 秒不再增长」判定
#      写盘结束（通道层 _sftp_pull_incremental 已支持该分支）；
#   2) 产物生成代价极高（xtrabackup 可能跑数小时）→ 拉回中断时**绝不能重跑备份**。
#      因此远端路径对同一任务**确定性**，且备份成功后写 `.bkdone` 完成标记；
#      重试时先探测标记，命中则跳过备份执行，直接从断点续传拉回。
# --------------------------------------------------------------------------- #

def _remote_fixed_dir() -> str:
    """固定产物的远端目录（与逻辑备份暂存分开，便于排查与清理）。"""
    return _remote_stage_dir().rstrip("/") + "/fixed"


def task_stage_dir(task: dict) -> str:
    """任务级远端暂存目录（FIX-2026-001 延伸：防默认路径撑爆数据库服务器）。

    各库型备份在**数据库服务器本地**写入整库大小的临时产物（mysqldump/xtrabackup
    /pg_basebackup/dexp/USERID stage 等）——默认 /tmp/bk_stage 常在根分区，大库
    会把正常机器撑爆。优先级：
      extra_options.backup_stage_dir > config.BACKUP_REMOTE_STAGE(env) > /tmp/bk_stage
    """
    extra = {}
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        extra = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            extra = json.loads(raw)
        except Exception:
            extra = {}
    d = str(extra.get("backup_stage_dir") or "").strip().rstrip("/")
    if d:
        return d
    return _remote_stage_dir().rstrip("/")


_STAGE_AUTO_CACHE: dict = {}


def _cred_cnf_path(client, task: dict, tag: str) -> str:
    """MySQL 客户端凭据文件路径（0600，任务级唯一，落脚本目录）。

    为什么不能写死 ``/tmp/bk_rdump.cnf``：
      * 固定名 → 同机并发任务互相覆盖凭据（连错实例 / 认证失败）；
      * /tmp 常挂 noexec/tmpfs，且失败后文件残留（含明文密码）。
    路径带 task_id + 时间戳，收尾由调用方删除；即使漏删也不会被别的任务复用。
    """
    import time as _t
    try:
        sdir = script_dir(client, task, "mysql_cred")
    except Exception:      # noqa: BLE001 - 极端情况下退回任务暂存目录
        sdir = task_stage_dir(task).rstrip("/") + "/scripts"
    return "%s/bk_%s_t%s_%d.cnf" % (sdir.rstrip("/"), tag,
                                    (task or {}).get("id") or 0,
                                    int(_t.time() * 1000) % 100000000)


def resolve_stage_dir(client, task: dict, db_type: str = "") -> str:
    """任务级远端暂存目录 + **tmpfs 规避**（2026-11-22 实测缺陷）。

    实测事故：170/171 的 /tmp 是 1.5G tmpfs，物理备份的整库产物（xtrabackup
    tar ≈ 774MB）落进去等于吃内存——170 主机可用内存掉到 48MB、load 30，
    sshd 连 banner 都不发（表现为「SSH 连接超时」「备份任务卡死」）。

    规则：
      1) 任务显式配置 extra_options.backup_stage_dir → 尊重用户选择（不探测）
      2) 否则探测默认暂存目录所在文件系统；**是 tmpfs 就换到非 tmpfs 的数据盘**
         （依次尝试 /var/tmp、/data、/opt、$HOME/.aidbm_stage，取可用空间最大的）
      3) 探测结果按主机缓存 30 分钟，避免每次备份多一次 SSH 往返
    """
    extra = {}
    raw = task.get("extra_options")
    if isinstance(raw, dict):
        extra = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            extra = json.loads(raw)
        except Exception:
            extra = {}
    if str(extra.get("backup_stage_dir") or "").strip():
        return task_stage_dir(task)

    stage = task_stage_dir(task)
    try:
        host_key = str((task.get("ssh_host_key") or task.get("host") or "")).strip()
    except Exception:
        host_key = ""
    ck = (host_key, stage)
    hit = _STAGE_AUTO_CACHE.get(ck)
    if hit and (time.time() - hit[0]) < 1800:
        return hit[1]
    chosen = stage
    detected = False
    try:
        from core.engines.file import _ssh_exec_pipe
        # 必须先 mkdir -p：目录不存在时 `stat -f` 直接失败，fstype 为空 →
        # 被当成"非 tmpfs"，于是**首次使用**（暂存目录还没建）永远规避不了
        # tmpfs（2026-11-28 真机实测：171 的 /tmp 是 1.5G tmpfs，前三次
        # resolve 全返回 /tmp/bk_stage，直到目录被建出来才识别）。
        cmd = ("mkdir -p %s 2>/dev/null; stat -f -c %%T %s 2>/dev/null; "
               "df -P -B1 %s 2>/dev/null | tail -1 | awk '{print $4}'"
               % (shlex.quote(stage), shlex.quote(stage), shlex.quote(stage)))
        out, _e, rc = _ssh_exec_pipe(client, _wrap_login(cmd), timeout=20)
        txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
        lines = [x.strip() for x in txt.splitlines() if x.strip()]
        fstype = lines[0].lower() if lines else ""
        detected = bool(fstype)
        free = int(lines[1]) if len(lines) > 1 and lines[1].isdigit() else 0
        if "tmpfs" in fstype:
            log = logging.getLogger(__name__)
            best, best_free = "", 0
            for cand in ("/var/tmp", "/data", "/opt", "/data/backup"):
                if cand in (stage,):
                    continue
                # 必须先 `test -w`：Agent 通道/低权 OS 用户下 /var/tmp 常不可写，
                # 直接 mkdir 会失败并把恢复卡死（实测达梦恢复报
                # "mkdir: 无法创建目录 /var/tmp/aidbm_stage: 权限不够"）。
                c2 = ("test -w %s && echo WRITABLE; stat -f -c %%T %s 2>/dev/null; "
                      "df -P -B1 %s 2>/dev/null | tail -1 | awk '{print $4}'"
                      % (shlex.quote(cand), shlex.quote(cand), shlex.quote(cand)))
                o2, _e2, _rc2 = _ssh_exec_pipe(client, _wrap_login(c2), timeout=15)
                t2 = o2.decode("utf-8", "replace") if isinstance(o2, bytes) else (o2 or "")
                ls2 = [x.strip() for x in t2.splitlines() if x.strip()]
                if not ls2 or ls2[0].upper() != "WRITABLE":
                    continue
                ft2 = ls2[1].lower() if len(ls2) > 1 else ""
                fr2 = int(ls2[2]) if len(ls2) > 2 and ls2[2].isdigit() else 0
                if "tmpfs" in ft2:
                    continue
                if fr2 > best_free:
                    best, best_free = cand, fr2
            if best and best_free > 0:
                newdir = best.rstrip("/") + "/aidbm_stage"
                _o3, _e3, rc3 = _ssh_exec_pipe(
                    client, _wrap_login("mkdir -p %s" % shlex.quote(newdir)), timeout=20)
                if rc3 == 0:
                    chosen = newdir
                    log.warning("[remote_dump] 远端 %s 是 tmpfs（可用 %.1fGB），"
                                "已自动改用非 tmpfs 暂存目录 %s（可用 %.1fGB）——"
                                "否则大库备份会把数据库服务器内存吃光",
                                stage, free / 1024 ** 3, chosen, best_free / 1024 ** 3)
                else:
                    # 建不出来就退回当前用户家目录，绝不把"建不出来的路径"
                    # 交给后续步骤（那会在恢复时才炸，且错误现场已难追）
                    home_stage = "$HOME/.aidbm_stage"
                    _o4, _e4, rc4 = _ssh_exec_pipe(
                        client,
                        _wrap_login('mkdir -p %s && echo $HOME/.aidbm_stage'
                                    % shlex.quote(home_stage)),
                        timeout=20)
                    resolved = (_o4.decode("utf-8", "replace") if isinstance(_o4, bytes)
                                else (_o4 or "")).strip().splitlines()
                    if rc4 == 0 and resolved:
                        chosen = resolved[-1]
                        log.warning("[remote_dump] 暂存目录 %s 创建失败（rc=%s，"
                                    "当前用户无写权限），已回退家目录 %s",
                                    newdir, rc3, chosen)
                    else:
                        log.warning("[remote_dump] 暂存目录 %s 与家目录回退均失败，"
                                    "沿用 %s（大库备份请配置 extra_options."
                                    "backup_stage_dir 指向可写数据盘）",
                                    newdir, stage)
    except Exception as e:  # noqa: BLE001 - 探测失败沿用默认，不阻断备份
        logging.getLogger(__name__).debug("[remote_dump] tmpfs 探测失败: %s", str(e)[:120])

    # 最后一道保险：选定目录必须**真能建出来**。
    # 默认暂存目录就是 /var/tmp/aidbm_stage（非 tmpfs，因此躲过上面的规避逻辑），
    # 但 Agent 通道以低权 OS 用户执行时无权在 /var/tmp 建目录——实测达梦恢复
    # 报 "mkdir: 无法创建目录 /var/tmp/aidbm_stage: 权限不够"，而且要等到恢复
    # 阶段才炸。这里提前验证可建性，失败即回退到当前用户家目录。
    try:
        from core.engines.file import _ssh_exec_pipe as _sep2
        _o5, _e5, rc5 = _sep2(client, _wrap_login(
            "mkdir -p %s" % shlex.quote(chosen)), timeout=20)
        if rc5 != 0:
            _o6, _e6, rc6 = _sep2(client, _wrap_login(
                'mkdir -p "$HOME/.aidbm_stage" && echo "$HOME/.aidbm_stage"'),
                timeout=20)
            txt6 = (_o6.decode("utf-8", "replace") if isinstance(_o6, bytes)
                    else (_o6 or "")).strip().splitlines()
            if rc6 == 0 and txt6:
                logging.getLogger(__name__).warning(
                    "[remote_dump] 暂存目录 %s 不可创建（rc=%s，当前执行用户无写权限），"
                    "已回退家目录 %s", chosen, rc5, txt6[-1])
                chosen = txt6[-1]
                detected = True
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).debug("[remote_dump] 暂存目录可建性检查失败: %s",
                                          str(e)[:120])

    # 只缓存"确认过"的结果：探测失败（老客户端/权限/超时）不能被固化 30 分钟，
    # 否则一条坏缓存会把 tmpfs 规避长期封杀。
    if detected:
        _STAGE_AUTO_CACHE[ck] = (time.time(), chosen)
    return chosen


def _probe_datadir(client, db_type: str, os_user: str,
                   foreign: bool = False, datadir: str = "") -> tuple:
    """PG 系/金仓：定位数据目录 / 扫描不属于数据库 OS 用户的文件（卫生检查）。

    返回 (stdout_text, err, rc)。foreign=False 时 stdout=数据目录路径；
    foreign=True 需传 datadir，stdout=外来文件列表（最多 5 行）。
    """
    from core.engines.file import _ssh_exec_pipe
    if db_type == "kingbase":
        # 数据目录从运行中的 kingbase 主进程 -D 参数反推
        dd_cmd = ("ps -eo cmd= | awk '/kingbase/ && /-D / "
                  "{for(i=1;i<=NF;i++) if($i==\"-D\") print $(i+1); exit}'")
        if not foreign:
            return _ssh_exec_pipe(client, _wrap_login(dd_cmd), timeout=30)
        cmd = (f"find {shlex.quote(datadir)} -maxdepth 1 ! -user "
               f"{shlex.quote(os_user)} | head -5")
        return _ssh_exec_pipe(client, _wrap_login(cmd), timeout=30)
    # PG 系：SQL 查询
    cfg = _PG_FAMILY_TOOLING.get(db_type, {})
    if foreign:
        cmd = (f"find {shlex.quote(datadir)} -maxdepth 1 ! -user "
               f"{shlex.quote(os_user)} | head -5")
        return _ssh_exec_pipe(client, _wrap_login(cmd), timeout=30)
    qbin = os.environ.get("AIDBM_PROBE_PSQL", "")
    if not qbin:
        # 先从运行进程反推 bin 目录（与 _resolve_remote_bin 同思路）
        probe = ("ps -eo cmd= | awk '/postgres(\\s|$)/ && !/awk/ {print $1; exit}'"
                 if db_type != "kingbase" else "")
        if probe:
            out, _e, rc = _ssh_exec_pipe(client, _wrap_login(probe), timeout=20)
            txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            pg_exe = txt.strip().splitlines()[0] if txt.strip() else ""
            qbin = (pg_exe.rsplit("/", 1)[0] + "/psql") if pg_exe else ""
    env = _pg_family_env_exports(cfg, "", bin_path=qbin or "")
    sql_client = qbin or "psql"
    inner = f"{sql_client} -tAc 'show data_directory;'"
    cmd = (f"su - {shlex.quote(os_user)} -c "
           f"{shlex.quote(inner)} 2>/dev/null")
    return _ssh_exec_pipe(client, _wrap_login(cmd), timeout=30)


def ensure_remote_stage_ok(client, task: dict, dir_path: str,
                           label: str = "", need_factor: float = 1.5,
                           need_bytes: int = 0) -> str:
    """远端暂存目录空间与分区安全检查（返回警告文案，""=无警告）。

    - 目录不存在则创建；
    - 需求预算 = 该任务最近一次成功备份产物大小 × need_factor（同形态近似）；
      need_bytes > 0 时以它为准（恢复链路已知待写入字节数时更精确）；
      空闲 < 预算 → RuntimeError（在写盘前失败并给出明确处置指引，
      而不是备份跑到中途 ENOSPC）；
    - 目录与 / 同文件系统、或空闲 < 2GB → 警告（调用方并入任务消息）。
    """
    from core.engines.file import _ssh_exec_pipe
    # 高负载库机（170 实测 load≈35、SSH 建连 54s）用 30s 会必然超时，
    # 进而被误判为"空间不足"。暂存目录探测统一给 90s。
    _ssh_exec_pipe(client, _wrap_login(f"mkdir -p {shlex.quote(dir_path)}"),
                   timeout=90)
    out, _e, _rc = _ssh_exec_pipe(
        client, _wrap_login(
            f"df -P -B1 {shlex.quote(dir_path)} | tail -1; "
            f"stat -c %d / 2>/dev/null; "
            f"stat -c %d {shlex.quote(dir_path)} 2>/dev/null"),
        timeout=30)
    txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    free = None
    if lines and len(lines[0].split()) >= 4:
        try:
            free = int(lines[0].split()[3])   # df -P: Avail 第 4 列
        except Exception:
            free = None
    devs = [l for l in lines[1:] if l.strip().isdigit()]
    same_fs = len(devs) >= 2 and devs[0] == devs[1]

    # 需求预算：任务最近一次成功备份产物大小（同形态近似）
    need = 0
    try:
        tid = int(task.get("id") or 0)
        if tid:
            row = db.query_one(
                "SELECT size_bytes FROM backup_records WHERE task_id=? AND "
                "status='success' ORDER BY id DESC LIMIT 1", (tid,))
            if row and row.get("size_bytes"):
                need = int(float(row["size_bytes"]) * need_factor)
    except Exception:
        need = 0
    if need_bytes and int(need_bytes) > need:
        need = int(need_bytes)
    if need and free is not None and free < need:
        raise RuntimeError(
            f"远端暂存目录 {dir_path} 空闲空间不足：剩余 {db.human_size(free)}，"
            f"本次{label or '任务'}预计需要 {db.human_size(need)}。"
            f"请在任务高级选项配置「远端暂存目录」(backup_stage_dir) 到实际挂载"
            f"分区，或清理该机空间后重试")
    warns = []
    if same_fs:
        warns.append(f"远端暂存目录 {dir_path} 与根分区同一文件系统——大库可能"
                     f"占满根分区，建议在任务高级选项配置独立挂载点")
    if free is not None and free < 2 * 1024 ** 3:
        warns.append(f"远端暂存目录剩余空间仅 {db.human_size(free)}")
    w = "；".join(warns)
    if w:
        logging.getLogger(__name__).warning(
            "[remote_dump] %s: %s", label or "stage", w)
    return w


def prepare_stage(client, task: dict, kind: str = "", need_bytes: int = 0,
                  label: str = "", log=None, need_factor: float = 1.5,
                  dir_path: str = "") -> tuple:
    """大产物暂存目录统一准备：解析 → 建目录 → 空间预检 → 告警回传。

    统一入口的意义：此前多处调用点各自写「resolve_stage_dir + mkdir +
    ensure_remote_stage_ok + 打日志」，漏掉其中任何一步就会重新出现
    「写客户机 /tmp」「跑到中途 ENOSPC」「无告警」这类问题。

    参数
    ----
    dir_path：
        传入时表示**目录已确定**（例如 DATAPUMP 目录、调用方自算的 target-dir），
        只做「建目录 + 空间预检 + 回传告警」；不传则按 ``kind`` 走
        :func:`resolve_stage_dir`（含 tmpfs 规避）。
    need_bytes：
        本次待写入字节数（0 = 按上次成功备份体积 × ``need_factor`` 估算）。
    log：
        调用方的日志函数；警告会同时写进任务日志，避免"只有平台日志里有"。

    返回 ``(stage_dir, warn)``；空间不足抛 ``RuntimeError``（调用方应转任务失败，
    不要降级继续写盘——中途 ENOSPC 的残件比失败更难收拾）。
    """
    stage_dir = (dir_path or "").strip() or resolve_stage_dir(client, task, kind)
    warn = ensure_remote_stage_ok(client, task, stage_dir,
                                  label=label or kind or "暂存目录",
                                  need_factor=need_factor,
                                  need_bytes=need_bytes)
    if warn and log:
        try:
            log(f"[暂存目录提示] {warn}")
        except Exception:  # noqa: BLE001 - 日志失败不影响主流程
            pass
    return stage_dir, warn


def script_dir(client, task: dict, kind: str = "", log=None) -> str:
    """**控制文件目录**（SQL/RMAN 脚本、临时清单等）—— 取代写客户机 /tmp。

    为什么不能写 /tmp：
      * 多数客户机 `/tmp` 是 tmpfs（内存盘），脚本虽小但热备清单/日志会累积；
      * `/tmp` 常挂 `noexec`，`sh /tmp/xxx.sh` 直接失败；
      * 归零清理策略：平台要能"备份结束即清干净"，散落 /tmp 的残留最难追。

    目录形如 ``<任务暂存目录>/scripts``，与数据产物同一棵树，收尾统一清理。
    """
    base = resolve_stage_dir(client, task, kind or "scripts")
    d = base.rstrip("/") + "/scripts"
    try:
        from core.engines.file import _ssh_exec_pipe
        _ssh_exec_pipe(client, _wrap_login("mkdir -p %s" % shlex.quote(d)),
                       timeout=60)
    except Exception as e:      # noqa: BLE001 - 建目录失败让写文件时报真实错误
        if log:
            try:
                log(f"[暂存目录提示] 创建脚本目录失败：{str(e)[:160]}")
            except Exception:  # noqa: BLE001
                pass
    return d


# --------------------------------------------------------------------------- #
# Windows 目标暂存目录（2026-11-28）
#
# Windows 没有 /tmp，旧实现一律落 `C:\Windows\Temp`（系统盘 + 系统目录）：
# 大包会写满系统盘，且与系统临时文件混在一起，事后排障分不清谁的残留。
# 新策略：
#   1) extra_options.backup_stage_dir / stage_dir 显式指定优先；
#   2) 默认 %ProgramData%\AIDBM\stage —— ProgramData 的 ACL 允许普通用户在
#      其下建目录，不需要提权（C:\AIDBM 这种根目录普通用户建不了）；
#   3) 开写前按所在盘可用空间做预检（不足即失败，不跑到一半 ENOSPC）。
# --------------------------------------------------------------------------- #

_WIN_STAGE_CACHE = {}


def _win_run(client, cmd: str, timeout: int = 30) -> tuple:
    """执行 Windows cmd 命令（**不套 bash -lc**）。返回 (out, err, rc)。"""
    _i, o, e = client.exec_command(cmd, timeout=timeout)
    out = o.read().decode("utf-8", "replace")
    err = e.read().decode("utf-8", "replace")
    try:
        rc = o.channel.recv_exit_status()
    except Exception:  # noqa: BLE001 - 通道已关时拿不到退出码
        rc = 0
    return out, err, rc


def windows_stage_dir(client, task: dict) -> str:
    """Windows 任务暂存目录（返回**正斜杠**形式，SFTP 与 tar.exe 都接受）。"""
    extra = _task_extra(task)
    explicit = str(extra.get("backup_stage_dir") or extra.get("stage_dir") or "").strip()
    if explicit:
        p = explicit.replace("\\", "/").rstrip("/")
        try:
            _win_run(client, 'if not exist "%s" mkdir "%s"'
                     % (p.replace("/", "\\"), p.replace("/", "\\")), timeout=30)
        except Exception:  # noqa: BLE001
            pass
        return p
    key = str((task or {}).get("ssh_host_key") or (task or {}).get("host") or "")
    hit = _WIN_STAGE_CACHE.get(key)
    if hit and (time.time() - hit[0]) < 1800:
        return hit[1]
    base = ""
    try:
        out, _e, _rc = _win_run(client, "echo %ProgramData%", timeout=20)
        lines = [x.strip() for x in (out or "").splitlines() if x.strip()]
        base = lines[-1] if lines else ""
    except Exception:  # noqa: BLE001
        base = ""
    if not base or "%" in base:
        base = r"C:\ProgramData"
    path = base.replace("\\", "/").rstrip("/") + "/AIDBM/stage"
    parent = path.rsplit("/", 1)[0]
    for p in (parent, path):
        try:
            _win_run(client, 'if not exist "%s" mkdir "%s"'
                     % (p.replace("/", "\\"), p.replace("/", "\\")), timeout=30)
        except Exception:  # noqa: BLE001 - 建目录失败让后续写入报真实错误
            pass
    _WIN_STAGE_CACHE[key] = (time.time(), path)
    return path


def ensure_win_stage_ok(client, task: dict, dir_path: str, label: str = "",
                        need_factor: float = 1.5, need_bytes: int = 0) -> str:
    """Windows 暂存盘空间预检（返回告警，""=无）。预算不足抛 RuntimeError。"""
    free = None
    try:
        drive = str(dir_path).replace("\\", "/").split(":")[0] + ":"
        out, _e, _rc = _win_run(
            client,
            'powershell -NoProfile -Command "(Get-PSDrive -Name %s).Free"'
            % drive.replace(":", ""), timeout=30)
        num = "".join(ch for ch in (out or "") if ch.isdigit())
        free = int(num) if num else None
    except Exception:  # noqa: BLE001
        free = None

    need = 0
    try:
        tid = int(task.get("id") or 0)
        if tid:
            row = db.query_one(
                "SELECT size_bytes FROM backup_records WHERE task_id=? AND "
                "status='success' ORDER BY id DESC LIMIT 1", (tid,))
            if row and row.get("size_bytes"):
                need = int(float(row["size_bytes"]) * need_factor)
    except Exception:
        need = 0
    if need_bytes and int(need_bytes) > need:
        need = int(need_bytes)
    if need and free is not None and free < need:
        raise RuntimeError(
            f"Windows 暂存目录 {dir_path} 所在盘空间不足：剩余 {db.human_size(free)}，"
            f"本次{label or '任务'}预计需要 {db.human_size(need)}。"
            f"请在任务高级选项配置「远端暂存目录」(backup_stage_dir) 到其余磁盘，"
            f"或清理该盘后重试")
    warns = []
    if free is not None and free < 2 * 1024 ** 3:
        warns.append(f"Windows 暂存目录 {dir_path} 剩余空间仅 {db.human_size(free)}")
    w = "；".join(warns)
    if w:
        logging.getLogger(__name__).warning(
            "[remote_dump] %s: %s", label or "win-stage", w)
    return w


def prepare_stage_win(client, task: dict, label: str = "", need_bytes: int = 0,
                      need_factor: float = 1.5, log=None) -> tuple:
    """Windows 版统一入口：解析 → 建目录 → 空间预检 → 告警回传。"""
    stage_dir = windows_stage_dir(client, task)
    warn = ensure_win_stage_ok(client, task, stage_dir,
                               label=label or "暂存目录",
                               need_factor=need_factor,
                               need_bytes=need_bytes)
    if warn and log:
        try:
            log(f"[暂存目录提示] {warn}")
        except Exception:  # noqa: BLE001
            pass
    return stage_dir, warn


def fixed_remote_path(task: dict, db_type: str, name: str, client=None) -> str:
    """固定产物的确定性远端路径（**不含随机时间戳**）。

    基座 = 任务级暂存目录（task_stage_dir）：任务配置了 backup_stage_dir 时
    整库大小的临时产物（xtrabackup/mysqldump/pg_basebackup 等）落在指定分区。

    传入 client 时启用 **tmpfs 规避**（resolve_stage_dir）：默认 /tmp 常是
    tmpfs（内存盘），整库产物落进去等于吃数据库服务器内存（实测 170 可用
    内存掉到 48MB、sshd 无响应）。
    """
    tid = int(task.get("id") or 0)
    safe = re.sub(r"[^0-9A-Za-z._-]", "_", str(name or "artifact"))[:80]
    base = (resolve_stage_dir(client, task) if client is not None
            else task_stage_dir(task))
    return base.rstrip("/") + f"/fixed/t{tid}_{db_type}_{safe}"


def marker_path(target: str, is_dir: bool = False) -> str:
    """完成标记路径：文件 → `<path>.bkdone`；目录 → `<dir>/.bkdone`。"""
    t = str(target or "").rstrip("/")
    return f"{t}/.bkdone" if is_dir else f"{t}.bkdone"


def remote_artifact_ready(client, target: str, is_dir: bool = False,
                          min_size: int = 0) -> dict:
    """探测远端固定产物能否直接复用（跳过重跑备份）。

    返回 {exists, size, done, reusable}：
      exists   产物存在且有内容
      done     存在完成标记（上次备份已跑完）
      reusable exists and done and size >= min_size
    """
    out = {"exists": False, "size": 0, "done": False, "reusable": False}
    sftp = None
    try:
        sftp = client.open_sftp()
        try:
            if is_dir:
                sizes = [int(a.st_size or 0) for a in sftp.listdir_attr(target)
                         if not a.filename.startswith(".")]
                out["size"] = sum(sizes)
                out["exists"] = bool(sizes)
            else:
                out["size"] = int(sftp.stat(target).st_size or 0)
                out["exists"] = out["size"] > 0
        except (IOError, OSError):
            out["exists"] = False
        try:
            out["done"] = int(sftp.stat(marker_path(target, is_dir)).st_size or 0) > 0
        except (IOError, OSError):
            out["done"] = False
        out["reusable"] = bool(out["exists"] and out["done"]
                               and out["size"] >= int(min_size or 0))
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "[remote_dump] 探测远端产物失败(%s): %s", target, e)
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass
    return out


def mark_remote_artifact_done(client, target: str, is_dir: bool = False,
                              size: int = -1, note: str = "") -> None:
    """写远端完成标记（等价于逻辑备份的 rc 文件），供重试时判定可复用。"""
    sftp = None
    try:
        sftp = client.open_sftp()
        with sftp.open(marker_path(target, is_dir), "w") as f:
            f.write(f"size={int(size)}\n{note}\n")
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "[remote_dump] 写完成标记失败(%s): %s", target, e)
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass


def _sftp_rmtree(sftp, path: str) -> None:
    """递归删除远端目录（best-effort；远端不留任何平台产物）。"""
    try:
        attrs = sftp.listdir_attr(path)
    except Exception:
        attrs = None
    if attrs is None:
        try:
            sftp.remove(path)
        except Exception:
            pass
        return
    for a in attrs:
        child = f"{path.rstrip('/')}/{a.filename}"
        try:
            import stat as _stat
            if _stat.S_ISDIR(a.st_mode or 0):
                _sftp_rmtree(sftp, child)
            else:
                sftp.remove(child)
        except Exception:
            pass
    try:
        sftp.rmdir(path)
    except Exception:
        pass


def cleanup_remote_artifacts(client, targets, dirs=()) -> None:
    """清理远端固定产物与完成标记（成功拉回后调用；best-effort）。

    设计约束（用户硬性要求）：绝不把备份工具/产物留在数据库服务器上。
    """
    sftp = None
    try:
        sftp = client.open_sftp()
        for t in (targets or []):
            for p in (str(t), marker_path(str(t))):
                try:
                    sftp.remove(p)
                except Exception:
                    pass
        for d in (dirs or []):
            d = str(d).rstrip("/")
            try:
                sftp.remove(marker_path(d, True))
            except Exception:
                pass
            _sftp_rmtree(sftp, d)
    except Exception:
        pass
    finally:
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass


def _meta_usable_fixed(meta: dict, remote_path: str, host_key: str, p: dict) -> bool:
    """固定产物断点是否可续用：同一远端产物 + 同一主机 + 未过期。

    注意与逻辑备份的 _meta_usable 不同——固定产物没有压缩/后缀参数，判定依据是
    「远端路径完全一致」，因为它是确定性路径且代表同一份产物。
    """
    if not meta.get("remote_path") or meta.get("remote_path") != remote_path:
        return False
    if host_key and (meta.get("host") or "") != host_key:
        return False
    try:
        age = time.time() - float(meta.get("started_at") or 0)
    except (TypeError, ValueError):
        age = 0
    return age <= float(p.get("resume_ttl") or 43200)


def sftp_pull_resumable(client, remote_path: str, local_path: str, *,
                        task: dict, key: str = "", db_type: str = "fixed",
                        host_key: str = "", has_rc: bool = False,
                        rc_path: str = "", stable_secs: float = None,
                        label: str = "", min_size: int = 0,
                        tee_writer=None) -> dict:
    """固定产物的断点续传拉回（中断后从已传字节继续，**不重跑备份**）。

    has_rc=True 时按 rc 标记判定结束（逻辑备份形态），否则按 stable_secs 判定。

    返回 dict(path, size, sha256, resumed)。
    """
    p = transfer_params(task)
    resume = bool(p.get("resume"))
    if tee_writer is not None:
        # 流式入池时切块依赖完整字节流（缺前缀 → 块边界全错），因此必须整趟重拉
        resume = False
    os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
    part_path = _resume_part_path(local_path, task, db_type, key=key)
    meta = _meta_read(part_path) if resume else {}
    resumed = False
    log = logging.getLogger(__name__)
    if meta and _meta_usable_fixed(meta, remote_path, host_key, p):
        resumed = True
        log.info("[remote_dump] 固定产物命中断点续传: %s 本地已传 %s",
                 remote_path, db.human_size(int(meta.get("offset") or 0)))
        try:
            from core import oplog
            op = oplog.current()
            if op:
                op.info("命中断点续传：从 %s 处继续拉取（%s）",
                        db.human_size(int(meta.get("offset") or 0)),
                        label or os.path.basename(remote_path))
        except Exception:
            pass
    else:
        _meta_drop(part_path)
        meta = {
            "task_id": int(task.get("id") or 0),
            "host": host_key,
            "remote_path": remote_path,
            "kind": db_type,
            "started_at": time.time(),
            "offset": 0,
        }
        _meta_write(part_path, meta)

    # 瞬时网络故障退避重试（SSHException/socket.timeout/EOF 等）：断点保留，
    # 重试从本地半成品实际大小继续，不重跑远端备份。
    from core.engines.file import _is_transient
    attempts = 1 + max(0, min(100, int(p.get("retry_max", 3))))
    for attempt in range(1, attempts + 1):
        sftp = None
        try:
            client = _sftp_session_refresh(client, host_key=host_key)
            sftp = client.open_sftp()
            try:
                remote_stat = sftp.stat(remote_path)
            except OSError as exc:
                if exc.errno == 2:
                    raise RuntimeError(f"远端产物不存在，无法拉取：{remote_path}") from exc
                raise
            offset = os.path.getsize(part_path) if os.path.exists(part_path) else 0
            if offset and (offset > remote_stat.st_size or not _sftp_prefix_matches(
                    sftp, remote_path, part_path, offset)):
                os.remove(part_path)
                meta["offset"] = 0
                resumed = False
            elif offset:
                resumed = True
            _sftp_pull_incremental(
                sftp, remote_path, rc_path, part_path, meta, p,
                label=label or db_type, rate_kbps=int(p.get("rate_kbps") or 0),
                has_rc=bool(has_rc), stable_secs=stable_secs,
                tee_writer=tee_writer)
            size = os.path.getsize(part_path)
            if int(sftp.stat(remote_path).st_size) != size or not _sftp_prefix_matches(
                    sftp, remote_path, part_path, size):
                raise RuntimeError("拉取完整性校验失败，断点保留且未替换目标")
            break
        except Exception as e:                # noqa: BLE001 - 瞬时重试
            if attempt >= attempts or not _is_transient(e):
                raise
            log.warning("[remote_dump] 拉取中断（第 %s/%s 次），退避后从断点重试: %s",
                        attempt, attempts, str(e)[:140])
            _retry_wait(attempt, p.get("retry_interval", 60))
        finally:
            try:
                sftp.close()
            except Exception:
                pass

    size = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    if min_size and size < int(min_size):
        raise RuntimeError(
            f"拉回产物过小（{size} < {min_size} 字节），疑似远端写入不完整；"
            f"断点已保留，重试将自动续传")
    os.replace(part_path, local_path)
    _meta_drop(part_path)
    log.info("[remote_dump] 固定产物已拉回: %s (%s)%s", local_path,
             db.human_size(size), "（续传）" if resumed else "")
    return {"path": local_path, "size": size,
            "sha256": db.sha256_file(local_path), "resumed": resumed}


def sftp_pull_dir_resumable(client, remote_dir: str, out_dir: str, *,
                            task: dict, db_type: str = "fixed_phys",
                            host_key: str = "", patterns=(), label: str = "",
                            min_size: int = 0) -> list:
    """目录形态固定产物（pg_basebackup 多份 tar / 自定义脚本多文件）逐文件续传拉回。

    返回 [(local_path, size, resumed), ...]。
    """
    sftp = client.open_sftp()
    try:
        names = []
        for attr in sftp.listdir_attr(remote_dir):
            fn = attr.filename
            if fn.startswith(".") or int(attr.st_size or 0) <= 0:
                continue
            if patterns and not str(fn).endswith(tuple(patterns)):
                continue
            names.append(fn)
    finally:
        try:
            sftp.close()
        except Exception:
            pass
    os.makedirs(out_dir, exist_ok=True)
    out = []
    for fn in sorted(names):
        rp = f"{remote_dir}/{fn}"
        lp = os.path.join(out_dir, fn)
        res = sftp_pull_resumable(
            client, rp, lp, task=task, key=fn, db_type=db_type,
            host_key=host_key, label=f"{label or db_type}:{fn}", min_size=min_size)
        out.append((res["path"], res["size"], res["resumed"]))
    return out


def sftp_pull_files_parallel(ssh_host: dict, items: list, *,
                             task: dict, db_type: str = "fixed",
                             max_workers: int = 3,
                             stable_secs: float = None,
                             min_size: int = 0) -> list:
    """P1-5 单任务多通道：多文件并行拉回（对标鼎甲 RMAN 多通道）。

    items: [(fname, remote_path, local_path)]（fname 同时作断点续传 key）。
    每个 worker 一条独立 SSH 连接（_connect_isolated，用完即关），单片仍走
    sftp_pull_resumable 的断点续传语义——任一 worker 断链只影响自己那片，
    其余片续传不回退。任务级 bandwidth_limit 视为总带宽按 worker 数均分。
    返回 [(local_path, size)]，顺序与 items 一致；任一片失败抛原异常。
    """
    import concurrent.futures as _fut
    if not items:
        return []
    workers = max(1, min(int(max_workers or 1), len(items), 8))
    rate = int((task or {}).get("bandwidth_limit") or 0)
    per_rate = (rate // workers) if (rate and rate >= workers) else rate
    hk = (ssh_host or {}).get("host_key", "")

    def _one(i, fname, rpath, lpath):
        per_task = dict(task or {})
        if per_rate and per_rate != rate:
            per_task["bandwidth_limit"] = per_rate
        per_client = _connect_isolated(ssh_host)
        try:
            res = sftp_pull_resumable(
                per_client, rpath, lpath, task=per_task, key=fname,
                db_type=db_type, host_key=hk, has_rc=False,
                stable_secs=stable_secs, label=f"{db_type} {fname}",
                min_size=min_size)
            return i, res["path"], res["size"]
        finally:
            try:
                per_client.close()
            except Exception:
                pass

    out = [None] * len(items)
    if workers == 1:
        for i, (fn, rp, lp) in enumerate(items):
            _, path, size = _one(i, fn, rp, lp)
            out[i] = (path, size)
        return out
    with _fut.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_one, i, fn, rp, lp)
                for i, (fn, rp, lp) in enumerate(items)]
        for fu in futs:
            i, path, size = fu.result()
            out[i] = (path, size)
    return out


class StreamDumpUnsupported(RuntimeError):
    """该库型 / 产物形态暂不支持流式直采（调用方回退普通通道并如实提示）。"""


def remote_db_dump_stream_to_file(task: dict, ssh_host: dict, db_type: str,
                                  final_path: str, compress: int = 0,
                                  extra_args: str = "", tee_writer=None,
                                  timeout: int = 7200) -> dict:
    """远端 dump 的 stdout **直连**平台文件（可同时 tee 入去重池）。

    与 ``remote_db_dump_to_file`` 的差别：不再「远端先落 stage、平台再增量拉回」，
    而是 ``mysqldump ... | zstd`` 直接流到平台——**被备份主机不产生任何中间
    文件**（旧通道把完整产物写进客户机 /tmp，大库直接把客户端磁盘打满）。

    代价：流式产物无法从中间续传（压缩流丢前缀即损坏），断连只能整趟重传。

    返回 dict(path, size, compressed, fmt, suffix, sha256, resumed=False, streamed=True)。
    """
    _dt = (db_type or "").lower()
    _mysql_family = _dt in ("mysql", "mariadb", "tidb", "oceanbase")
    _pg_family = _dt in ("postgresql", "kingbase", "opengauss", "panwei",
                         "highgo", "uxdb")
    if not (_mysql_family or _pg_family):
        raise StreamDumpUnsupported(
            "流式直采暂不支持 %s（MySQL 系 / PG 系之外请用普通通道）" % db_type)
    if _pg_family:
        # PG 系：_pg_family_dump_shell 返回的 shell 本身就是把产物写到 stdout
        # （-Fd 分支在远端收尾成 tar 流），直接接 SSH 流即可。
        _client, _shell, _fmt = _pg_family_dump_shell(task, ssh_host, _dt, compress)
        if not _shell or _fmt != "single":
            raise StreamDumpUnsupported("该 PG 导出形态（%s）不支持流式直采" % _fmt)
        from core.engines.file import _ssh_exec_pipe_to_file
        _part = str(final_path) + ".part"
        r = _ssh_exec_pipe_to_file(
            _client, _wrap_login(_shell), _part, timeout=timeout, resume=False,
            tee_writer=tee_writer, label="%s 流式直采" % _PG_FAMILY_TOOLING[_dt]["label"])
        if int(r.get("rc") or 0) != 0:
            if tee_writer is not None:
                try:
                    tee_writer.abort(RuntimeError("dump rc=%s" % r.get("rc")))
                except Exception:
                    pass
            try:
                os.unlink(_part)
            except OSError:
                pass
            raise RuntimeError("远程 %s 失败(rc=%s): %s" % (
                _PG_FAMILY_TOOLING[_dt]["label"], r.get("rc"),
                str(r.get("err") or "").strip()[-400:]))
        if tee_writer is not None:
            tee_writer.finish()
        os.replace(_part, final_path)
        return {"path": final_path, "size": os.path.getsize(final_path),
                "compressed": True, "fmt": "single", "suffix": "",
                "resumed": False, "streamed": True,
                "sha256": db.sha256_file(final_path)}
    client = _connect(ssh_host)
    sftp = client.open_sftp()
    cnf_local = tempfile.mktemp(suffix=".cnf")
    user = task.get("username") or "root"
    pw = db.decrypt_secret(task.get("password") or "")
    fd = os.open(cnf_local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(("[client]\nuser=%s\npassword=%s\n" % (user, pw)).encode("utf-8"))
    # 任务级唯一凭据文件（固定名会让并发任务互相覆盖），落脚本目录
    remote_cnf = _cred_cnf_path(client, task, "rdump")
    part = str(final_path) + ".part"
    try:
        sftp.put(cnf_local, remote_cnf)
        try:
            sftp.chmod(remote_cnf, 0o600)
        except Exception:
            pass
        mysqldump_bin = _resolve_mysql_dump_bin(client, task, remote_cnf)
        spec = _build_mysql_dump_shell(client, task, ssh_host, mysqldump_bin,
                                       remote_cnf, compress, extra_args)
        if spec.get("fmt") != "single" or not spec.get("shell"):
            raise StreamDumpUnsupported("全实例（逐库 tar）产物不支持流式直采")
        from core.engines.file import _ssh_exec_pipe_to_file
        r = _ssh_exec_pipe_to_file(
            client, _wrap_login(spec["shell"]), part, timeout=timeout,
            resume=False, tee_writer=tee_writer, label="mysqldump 流式直采")
        if int(r.get("rc") or 0) != 0:
            if tee_writer is not None:
                try:
                    tee_writer.abort(RuntimeError("mysqldump rc=%s" % r.get("rc")))
                except Exception:
                    pass
            try:
                os.unlink(part)
            except OSError:
                pass
            raise RuntimeError("远程 mysqldump 失败(rc=%s): %s" % (
                r.get("rc"), str(r.get("err") or "").strip()[-400:]))
        if tee_writer is not None:
            tee_writer.finish()      # 池入库必须成功，否则本次备份判失败
        os.replace(part, final_path)
        return {"path": final_path, "size": os.path.getsize(final_path),
                "compressed": bool(spec.get("enable")), "fmt": "single",
                "suffix": spec.get("suffix") or "", "resumed": False,
                "streamed": True, "sha256": db.sha256_file(final_path)}
    finally:
        try:
            sftp.remove(remote_cnf)
        except Exception:
            pass
        try:
            os.remove(cnf_local)
        except OSError:
            pass
        try:
            sftp.close()
        except Exception:
            pass


def _remote_mysql_dump_to_file(task: dict, ssh_host: dict, final_path: str,
                               compress: int, extra_args: str = "",
                               resume: bool = True) -> dict:
    """远端 mysqldump → 远端暂存 → 平台 SFTP 增量续拉（断点续传）。

    返回 dict(path, size, compressed, fmt, suffix, sha256, resumed)。
    """
    p = transfer_params(task)
    resume = bool(resume and p.get("resume"))
    client = _connect(ssh_host)
    sftp = client.open_sftp()
    cnf_local = tempfile.mktemp(suffix=".cnf")
    user = task.get("username") or "root"
    pw = db.decrypt_secret(task.get("password") or "")
    fd = os.open(cnf_local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(f"[client]\nuser={user}\npassword={pw}\n".encode("utf-8"))
    remote_cnf = _cred_cnf_path(client, task, "rdump")
    sftp.put(cnf_local, remote_cnf)
    try:
        sftp.chmod(remote_cnf, 0o600)
    except Exception:
        pass
    os.remove(cnf_local)

    part_path = _resume_part_path(final_path, task, "mysql")
    meta = _meta_read(part_path) if resume else {}
    resumed = False
    try:
        mysqldump_bin = _resolve_mysql_dump_bin(client, task, remote_cnf)
        spec = _build_mysql_dump_shell(client, task, ssh_host, mysqldump_bin,
                                       remote_cnf, compress, extra_args)
        if spec["fmt"] == "multi-db-tar":
            # 全实例：远端逐库 dump 后 tar.gz 直出（远端不写第二份 tar）。
            # 2026-11-27 整改：接收端改**流式落盘**——原通道 `_ssh_exec_pipe`
            # 把整包 tar 读进 bytearray，GB 级实例直接把平台内存打爆；现在用
            # 有界缓冲边收边写盘，并顺手 tee 进去重池实现「传输即入库」。
            from core import stream_pool as _sp
            # 池内对象名按**最终真实后缀**命名：此刻 final_path 还是猜测后缀
            # （.sql.zst），全实例最终会被 rename 成 .tar.gz，名字错了会让
            # 运维按名找产物时误导。
            _key_base = os.path.basename(final_path)
            for _suf in (".sql.zst", ".sql.gz", ".sql", ".dump"):
                if _key_base.endswith(_suf):
                    _key_base = _key_base[: -len(_suf)] + ".tar.gz"
                    break
            _tee, _pname = _sp.pool_tee_for_task(
                task, spec["extra"], _key_base, logging.getLogger(__name__))
            try:
                _res = _remote_mysql_full_instance_tar_file(
                    client, mysqldump_bin, remote_cnf, spec["port"],
                    spec["extra"], spec.get("flavor") or "", final_path,
                    tee_writer=_tee,
                    stage=prepare_stage(client, task, "mysql_full_instance",
                                        label="MySQL 全实例逐库 dump")[0])
                _snap = _tee.finish() if _tee is not None else None
            except BaseException:
                if _tee is not None:
                    try:
                        _tee.abort()
                    except Exception:
                        pass
                raise
            _out = {"path": final_path, "size": _res["size"],
                    "compressed": True, "fmt": "multi-db-tar",
                    "suffix": ".tar.gz", "sha256": _res["sha256"],
                    "resumed": False}
            if _snap is not None:
                _out["pool_copy"] = _sp.snapshot_pool_copy(
                    _tee, _res["sha256"])
                _out["pool_copy"]["snapshot_id"] = _snap.get("id")
            return _out

        stage = resolve_stage_dir(client, task)
        stage_warn = ""
        if not (meta and _meta_usable(meta, ssh_host, spec, p)):
            # 全新导出前：解析 + 建目录 + 空间/分区安全检查（断点复用时跳过）
            stage, stage_warn = prepare_stage(client, task, label="mysqldump")
        if meta and _meta_usable(meta, ssh_host, spec, p) \
                and not _remote_breakpoint_alive(sftp, meta):
            # 断点还"在 TTL 内"，但远端产物已经不存在（客户清过 /tmp、目标机重启、
            # 或上次失败后清理过）→ 不作废就会每轮都傻等超时。
            logging.getLogger(__name__).warning(
                "[remote_dump] 远端断点 %s 已失效（产物不存在或被截断），"
                "作废并重新导出", meta.get("remote_path"))
            _cleanup_remote(sftp, meta)
            _meta_drop(part_path)
            meta = {}

        if meta and _meta_usable(meta, ssh_host, spec, p):
            resumed = True
            logging.getLogger(__name__).info(
                "[remote_dump] 命中断点续传: 远端 %s，本地已传 %s",
                meta.get("remote_path"), db.human_size(int(meta.get("offset") or 0)))
            try:
                from core import oplog
                op = oplog.current()
                if op:
                    op.info("命中断点续传：从 %s 处继续拉取（远端 %s）",
                            db.human_size(int(meta.get("offset") or 0)),
                            meta.get("remote_path"))
            except Exception:
                pass
        else:
            if meta:
                _cleanup_remote(sftp, meta)     # 断点过期/参数变化 → 清旧残留
            _meta_drop(part_path)
            tag = f"t{int(task.get('id') or 0)}_{int(time.time())}"
            meta = {
                "task_id": int(task.get("id") or 0),
                "host": ssh_host.get("host") or ssh_host.get("ip") or "",
                "compressed": bool(spec["enable"]),
                "suffix": spec["suffix"],
                "remote_path": f"{stage}/bk_dump_{tag}.part",
                "rc_path": f"{stage}/bk_dump_{tag}.rc",
                "err_path": f"{stage}/bk_dump_{tag}.err",
                "sh_path": f"{stage}/bk_dump_{tag}.sh",
                "started_at": time.time(),
                "offset": 0,
            }
            _start_remote_dump(client, sftp, spec, stage, meta["sh_path"],
                               meta["remote_path"], meta["err_path"], meta["rc_path"])
            _meta_write(part_path, meta)

        _sftp_pull_incremental(sftp, meta["remote_path"], meta["rc_path"],
                               part_path, meta, p,
                               label=f"mysqldump{' 续传' if resumed else ''}",
                               rate_kbps=int(p.get("rate_kbps") or 0))

        ready, rc = _remote_rc_ready(sftp, meta["rc_path"])
        if ready and rc != 0:
            # 导出进程已终止（而非被中断）：这次没有可续传的余地，必须当场清掉
            # 远端暂存，否则 .part/.rc/.err/.sh 会一直躺在客户机器上。
            # 真实例：task=27 mysqldump 报 unknown variable 'set-gtid-purged=OFF'，
            # 失败退出后目标端残留了整套 bk_dump_* 文件。
            _cleanup_remote(sftp, meta)
            _meta_drop(part_path)
            raise RuntimeError(
                f"远程 mysqldump 失败(rc={rc}, bin={mysqldump_bin}): "
                f"{_sftp_read_tail(sftp, meta['err_path'])}")
        if not ready:
            raise RuntimeError("远端导出未正常结束（无完成标记），断点已保留，重试将自动续传")
        rsize = int(sftp.stat(meta["remote_path"]).st_size)
        if spec["enable"] and rsize <= 20:
            _cleanup_remote(sftp, meta)
            _meta_drop(part_path)
            raise RuntimeError(
                f"远程 mysqldump 疑似失败：压缩后仅 {rsize} 字节"
                f"（stderr: {_sftp_read_tail(sftp, meta['err_path'], 200)}）")

        os.replace(part_path, final_path)
        _meta_drop(part_path)
        _cleanup_remote(sftp, meta)
        return {"path": final_path, "size": os.path.getsize(final_path),
                "compressed": bool(spec["enable"]), "fmt": spec["fmt"],
                "suffix": spec["suffix"], "sha256": db.sha256_file(final_path),
                "resumed": resumed, "warn": stage_warn}
    finally:
        try:
            sftp.remove(remote_cnf)
        except Exception:
            pass
        try:
            sftp.close()
        except Exception:
            pass


def _remote_stage_pull_to_file(client, ssh_host: dict, task: dict, shell: str,
                               final_path: str, *, label: str, stage_key: str,
                               min_size: int = 1, reuse_hours: float = 24.0,
                               tee_writer=None) -> dict:
    """通用「远端 shell stdout → stage 落盘 → 断点续传拉回」通道。

    所有远端 dump（PG 系/Redis/MongoDB/MySQL 等同构）的通用三能力底座：
    - 断点续传：远端产物写到任务级固定 stage 路径 + rc 标记；本地按已传
      字节续拉（sftp_pull_resumable），中断后重跑**不重跑 dump**（stage
      残件 <reuse_hours 小时内有效），也不重传已拉字节。
    - 瞬时重试：sftp_pull_resumable 内置退避重试。
    - 限速：transfer_params(task).rate_kbps 平台侧 sleep 限速。
    返回 dict(path, size, sha256, resumed, dumped)。
    """
    # 必须传 client：否则 fixed_remote_path 退回 task_stage_dir，不做 tmpfs
    # 规避 —— Redis RDB / MongoDB 归档 / PG 系 dump 的远端 stage 就会落在
    # 客户机 /tmp（常是 1.5G tmpfs，等于吃内存）。
    stage = fixed_remote_path(task, stage_key, "f", client=client)
    rc_file = stage + ".rc"
    err_file = stage + ".err"
    dumped = True
    # stage 残件复用判定：存在 + rc=0 + 新鲜 → 跳过重跑 dump 直接续拉
    sftp = client.open_sftp()
    try:
        try:
            st = sftp.stat(stage)
            with sftp.open(rc_file, "r") as f:
                rc_val = (f.read() or b"").decode("utf-8", "replace").strip()
            if rc_val == "0" and (time.time() - (st.st_mtime or 0)) < reuse_hours * 3600:
                dumped = False
                logging.getLogger(__name__).info(
                    "[remote_dump] 复用远端已完成导出: %s（%s）",
                    stage, db.human_size(int(st.st_size or 0)))
        except Exception:
            dumped = True
    finally:
        try:
            sftp.close()
        except Exception:
            pass

    def _rm_remote(*paths):
        try:
            from core.engines.file import _ssh_exec_pipe
            _ssh_exec_pipe(client, _wrap_login(
                "rm -f " + " ".join(shlex.quote(p) for p in paths)), timeout=30)
        except Exception:
            pass

    _stage_warn = ""
    if dumped:
        from core.engines.file import _ssh_exec_pipe
        # 写盘前空间/分区安全检查（需求预算按上次成功备份估算）
        _stage_dir_ok, _stage_warn = prepare_stage(
            client, task, label=label,
            log=logging.getLogger(__name__).warning,
            dir_path=os.path.dirname(stage))
        stage_shell = (
            f"mkdir -p {shlex.quote(os.path.dirname(stage))} && "
            f"( {shell} ) > {stage} 2>{err_file}; RC=$?; "
            f"echo $RC > {rc_file}; tail -c 400 {err_file} 2>/dev/null; exit $RC")
        _out, err, rc = _ssh_exec_pipe(
            client, _wrap_login(stage_shell),
            timeout=transfer_params(task)["cmd_timeout"])
        if rc != 0:
            # 清残件防脏复用（.rc 可能已写非 0 → 复用判定也不会命中，双保险）
            _rm_remote(stage, rc_file, err_file)
            errtxt = ((err or "") + (_out if isinstance(_out, str) else
                      (_out or b"").decode("utf-8", "replace"))).strip()[-600:]
            raise RuntimeError(f"远程 {label} 失败(rc={rc}): {errtxt}")
    else:
        _rm_remote(err_file)

    if tee_writer is not None:
        # 流式直采（2026-11-27）：`cat stage` 直接流进平台，边收边切块写入去重池。
        # 注意 tee 必须收到**完整字节流**（切块依赖前缀），所以这里不用本地断点续传；
        # 断点续传落在池侧块边界上（A 类通道已有），中断则整趟重拉。
        from core.engines.file import _ssh_exec_pipe_to_file
        _tp = transfer_params(task)
        _r = _ssh_exec_pipe_to_file(
            client, "cat %s" % shlex.quote(stage), final_path,
            timeout=_tp["cmd_timeout"], resume=False,
            tee_writer=tee_writer, label=label)
        if int(_r.get("rc") or 0) != 0:
            raise RuntimeError("拉取远端产物失败(rc=%s): %s"
                               % (_r.get("rc"),
                                  str(_r.get("err") or "").strip()[-400:]))
        _size = os.path.getsize(final_path) if os.path.exists(final_path) else 0
        if _size < int(min_size or 1):
            raise RuntimeError("远端产物为空或过小（%d 字节）" % _size)
        res = {"path": final_path, "size": _size,
               "sha256": _r.get("sha256") or "", "resumed": False,
               "streamed": True}
    else:
        res = sftp_pull_resumable(
            client, stage, final_path, task=task,
            key=stage_key, db_type="fixed",
            host_key=(ssh_host or {}).get("host_key", ""),
            has_rc=False, label=label, min_size=min_size)
    # 拉回成功后清 stage 残件：下次备份源可能已变化，防续到过期数据
    _rm_remote(stage, rc_file, err_file)
    res["dumped"] = dumped
    res["warn"] = _stage_warn
    return res


# 这些库型由各自引擎/上层通道自行处理流式（stdout 直出或引擎内建 tee），
# 统一入口不再自建 tee，避免同一产物入库两次
_STREAM_OWNED_BY_ENGINE = {
    "mysql", "mariadb", "tidb", "oceanbase",
    "postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb",
}


def _task_extra(task: dict) -> dict:
    """宽松解析任务 extra_options（调用方可能传 dict 或 JSON 字符串）。"""
    import json as _json
    raw = (task or {}).get("extra_options")
    if isinstance(raw, dict):
        return raw
    try:
        return _json.loads(raw or "{}") or {}
    except Exception:
        return {}



def pull_artifact_streaming(client, remote_path: str, local_path: str, *,
                            task: dict, label: str = "", key: str = "",
                            db_type: str = "fixed", host_key: str = "",
                            has_rc: bool = False, rc_path: str = "",
                            stable_secs: float = None, min_size: int = 0) -> dict:
    """拉取远端固定产物，**同时**流式切块写入去重池（2026-11-27）。

    适用所有"远端工具必须先把产物写成文件"的通道：Oracle expdp .dmp /
    达梦 .dmp / SQLServer .bak / xtrabackup 目录 tar / VM 导出文件。
    与旧路径的差别：不再"拉成完整本地文件 → 备份完成后再整份搬进池"，
    而是拉取循环里同一份字节直接切块入池；入池失败会让备份失败（不静默）。

    返回底层结果 + ``pool_copy``（未开启流式直采时不含该键）。
    """
    from core import stream_pool as _sp
    extra = _task_extra(task)
    tee, _pname = _sp.pool_tee_for_task(
        task, extra, os.path.basename(local_path), logging.getLogger(__name__))
    try:
        res = sftp_pull_resumable(
            client, remote_path, local_path, task=task, key=key,
            db_type=db_type, host_key=host_key, has_rc=has_rc,
            rc_path=rc_path, stable_secs=stable_secs, label=label,
            min_size=min_size, tee_writer=tee)
    except BaseException:
        if tee is not None:
            try:
                tee.abort()
            except Exception:
                pass
        raise
    if tee is not None:
        snap = tee.finish()
        res["pool_copy"] = _sp.snapshot_pool_copy(tee, res.get("sha256") or "")
        res["pool_copy"]["snapshot_id"] = snap.get("id")
        res["streamed"] = True
    return res


def stream_cmd_to_file(client, cmd: str, local_path: str, *, task: dict = None,
                       label: str = "", key: str = "", db_type: str = "fixed",
                       host_key: str = "", allow_rc=(0,), min_size: int = 1,
                       timeout: int = 0, tee_writer=None) -> dict:
    """把远端命令的 **stdout 直接流到本地文件**，客户端不落中间产物。

    与 ``pull_artifact_streaming`` 的区别：那个是"远端已有文件 → 拉回来"，
    这个是"远端边产出边传"，因此**客户端零落盘**（少一份峰值体积）。
    代价：没有本地断点续传（中断需整趟重传）——远端源仍在，重试可复用。

    ``allow_rc``：GNU tar 读运行中的数据目录会返回 rc=1（file changed as we
    read it）但产物完整，调用方按需放宽。
    任务开启 ``stream_to_pool`` 时同一条字节流直接切块入池（入池失败 = 备份失败）。
    """
    from core import stream_pool as _sp
    from core.engines.file import _ssh_exec_pipe_to_file

    extra = _task_extra(task or {})
    # 调用方已经建好 tee（如统一入口为未自建 tee 的库型预建）时直接复用，
    # 否则同一产物会被入库两次。
    tee, _pname = (tee_writer, "")
    own_tee = tee_writer is None
    if own_tee and task and _sp.stream_enabled(extra):
        tee, _pname = _sp.pool_tee_for_task(
            task, extra, os.path.basename(local_path),
            logging.getLogger(__name__))
    os.makedirs(os.path.dirname(os.path.abspath(local_path)), exist_ok=True)
    tp = transfer_params(task or {})
    try:
        r = _ssh_exec_pipe_to_file(
            client, _wrap_login(cmd), local_path,
            timeout=int(timeout or tp["cmd_timeout"]),
            tee_writer=tee, label=label or os.path.basename(local_path))
    except BaseException:
        if tee is not None:
            try:
                tee.abort()
            except Exception:                   # noqa: BLE001
                pass
        raise
    rc = int(r.get("rc") or 0)
    if rc not in tuple(int(x) for x in allow_rc):
        if tee is not None:
            try:
                tee.abort()
            except Exception:                   # noqa: BLE001
                pass
        try:
            if os.path.exists(local_path) and os.path.getsize(local_path) < 4096:
                os.unlink(local_path)
        except OSError:
            pass
        raise RuntimeError("远程 %s 失败(rc=%s): %s"
                           % (label or "流式导出", rc,
                              str(r.get("err") or "").strip()[-600:]))
    size = os.path.getsize(local_path) if os.path.isfile(local_path) else 0
    if size < int(min_size or 1):
        if tee is not None:
            try:
                tee.abort()
            except Exception:                   # noqa: BLE001
                pass
        raise RuntimeError("远程 %s 产物为空或过小（%d 字节）: %s"
                           % (label or "流式导出", size,
                              str(r.get("err") or "").strip()[-300:]))
    res = {"path": local_path, "size": size,
           "sha256": r.get("sha256") or db.sha256_file(local_path),
           "written": size, "rc": rc, "streamed": True}
    if tee is not None and own_tee:
        snap = tee.finish()                # 入池失败必须让备份失败
        res["pool_copy"] = _sp.snapshot_pool_copy(tee, res.get("sha256") or "")
        res["pool_copy"]["snapshot_id"] = snap.get("id")
        res["pool_copy"]["bytes"] = size
    return res

def remote_db_dump_to_file(task: dict, ssh_host: dict, db_type: str, final_path: str,
                           compress: int = 0, extra_args: str = "",
                           resume: bool = True, tee_writer=None) -> dict:
    """统一入口：把远端 dump **直接落盘**到 final_path（内存恒定，可断点续传）。

    与旧 remote_db_dump 的差别：不再把整个产物（可能 10GB）攒在内存里再写盘。
    mysql/mariadb 走专属完整续传通道；PG 系（postgresql/kingbase/opengauss/
    panwei）与 redis/mongodb 走通用「远端 stage 落盘 + 断点续传拉回」通道；
    其余类型保持 bytes 回退。
    返回 dict(path, size, compressed, fmt, suffix, sha256, resumed, dumped)。
    """
    # 2026-11-27 流式直采统一挂载点：未自建 tee 的库型（Oracle/达梦/SQLServer/
    # MongoDB/Redis/Neo4j/向量库…）在这里自动获得「边拉边切块入池」，引擎侧
    # 无需逐个改造；MySQL 系与 PG 系由各自通道处理（避免入库两次）。
    from core import stream_pool as _sp
    _extra = _task_extra(task)
    _own_tee = False
    _tee = tee_writer
    if (_tee is None and str(db_type or "").lower() not in _STREAM_OWNED_BY_ENGINE
            and _sp.stream_enabled(_extra)):
        _tee, _pname = _sp.pool_tee_for_task(
            task, _extra, os.path.basename(final_path),
            logging.getLogger(__name__))
        _own_tee = _tee is not None
    try:
        res = _remote_db_dump_dispatch(task, ssh_host, db_type, final_path,
                                       compress, extra_args, resume, _tee)
    except BaseException:
        if _own_tee and _tee is not None:
            try:
                _tee.abort()
            except Exception:
                pass
        raise
    if _own_tee and _tee is not None:
        snap = _tee.finish()        # 入池失败必须让备份失败，不能默默只留本地
        res["pool_copy"] = _sp.snapshot_pool_copy(_tee, res.get("sha256") or "")
        res["pool_copy"]["snapshot_id"] = snap.get("id")
    return res


def _remote_db_dump_dispatch(task, ssh_host, db_type, final_path, compress,
                             extra_args, resume, _tee) -> dict:
    if (db_type or "").lower() in ("mysql", "mariadb", "tidb", "oceanbase"):
        return _remote_mysql_dump_to_file(task, ssh_host, final_path, compress,
                                          extra_args, resume)
    if db_type in ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb"):
        client, shell, fmt = _pg_family_dump_shell(task, ssh_host, db_type, compress)
        res = _remote_stage_pull_to_file(
            client, ssh_host, task, shell, final_path,
            label=_PG_FAMILY_TOOLING[db_type]["label"] + " 逻辑导出",
            stage_key=f"dump_{db_type}", tee_writer=_tee)
        res["compressed"] = bool(compress) and fmt == "single"
        res["fmt"] = fmt
        res["suffix"] = ""
        return res
    if db_type == "redis":
        client, shell = _remote_redis_dump_shell(task, ssh_host)
        if _task_extra(task).get("remote_stage_pull"):
            # 显式要求断点续传时才落远端 stage（客户端会多一份 RDB）
            res = _remote_stage_pull_to_file(
                client, ssh_host, task, shell, final_path,
                label="Redis RDB 导出", stage_key="dump_redis", tee_writer=_tee)
        else:
            # 默认：`redis-cli --rdb -` 的 stdout 直连平台，客户端零落盘
            # （RDB 就是二进制流，--rdb - 原生支持；早先误以为必须落文件）。
            # min_size=20 与旧的 bytes 通道阈值一致，拦掉空帧假成功。
            res = stream_cmd_to_file(
                client, shell, final_path, task=task, label="Redis RDB 导出",
                key="dump_redis", db_type="redis",
                host_key=(ssh_host or {}).get("host_key", ""),
                min_size=20, tee_writer=_tee)
        res["compressed"] = False
        res["fmt"] = "single"
        res["suffix"] = ""
        return res
    if db_type == "mongodb":
        client, shell, compressed = _remote_mongodb_dump_shell(task, ssh_host, compress)
        if _task_extra(task).get("remote_stage_pull"):
            # 显式要求断点续传时才落远端 stage（客户端会多一份产物）
            res = _remote_stage_pull_to_file(
                client, ssh_host, task, shell, final_path,
                label="MongoDB 归档导出", stage_key="dump_mongodb", tee_writer=_tee)
        else:
            # 默认：mongodump --archive 的 stdout 直连平台，客户端零落盘
            res = stream_cmd_to_file(
                client, shell, final_path, task=task, label="MongoDB 归档导出",
                key="dump_mongodb", db_type="mongodb",
                host_key=(ssh_host or {}).get("host_key", ""),
                min_size=1, tee_writer=_tee)
        res["compressed"] = compressed
        res["fmt"] = "single"
        res["suffix"] = ""
        return res
    data, compressed, fmt = remote_db_dump(task, ssh_host, db_type, compress, extra_args)
    os.makedirs(os.path.dirname(final_path) or ".", exist_ok=True)
    with open(final_path, "wb") as f:
        f.write(data)
    return {"path": final_path, "size": len(data), "compressed": bool(compressed),
            "fmt": fmt, "suffix": "", "sha256": db.sha256_file(final_path),
            "resumed": False}


def remote_db_dump(task: dict, ssh_host: dict, db_type: str, compress: int = 0,
                   extra_args: str = "") -> tuple:
    """统一入口：在数据库服务器本地执行 dump 并返回 (原始字节, 是否压缩, 产物格式)。

    - 返回元组 (data: bytes, compressed: bool, fmt: str)，供调用方决定落盘
      后缀与 compress_algo；当远端缺少压缩工具而降级为不压缩时，compressed=False，
      调用方应以 .sql 落盘而非 .sql.zst，保证恢复可逆。
    - fmt: "single"（单库 dump）/"multi-db-tar"（PG 系全实例逐库 tar.gz）/
      "dumpall"（PG 系整实例 SQL 流）。MySQL/Redis/MongoDB 恒为 "single"。
    - extra_args: 透传给 dump 命令的额外参数（目前 MySQL 用）。
    """
    if db_type in ("mysql", "mariadb", "tidb", "oceanbase"):
        data, fmt, compressed = _remote_mysql_dump(task, ssh_host, compress, extra_args)
        return data, compressed, fmt
    if db_type == "postgresql":
        data, fmt = _remote_pg_dump(task, ssh_host, compress)
        return data, bool(compress) and fmt == "single", fmt
    if db_type in ("highgo", "uxdb"):
        # 国产 PG 系发行版（瀚高/优炫）：工具链同名同用法，复用 PG 通道
        data, fmt = _pg_family_dump(task, ssh_host, db_type, compress)
        return data, bool(compress) and fmt == "single", fmt
    if db_type == "kingbase":
        data, fmt = _remote_kingbase_dump(task, ssh_host, compress)
        return data, bool(compress) and fmt == "single", fmt
    if db_type in ("opengauss", "panwei"):
        # openGauss/磐维与 PG 同源（gs_dump），复用 PG 系 dump 通道（含全实例逐库 tar）
        data, fmt = _remote_opengauss_dump(task, ssh_host, compress, db_type=db_type)
        return data, bool(compress) and fmt == "single", fmt
    if db_type == "redis":
        return _remote_redis_dump(task, ssh_host), False, "single"
    if db_type == "mongodb":
        data, compressed, fmt = _remote_mongodb_dump(task, ssh_host, compress)
        return data, compressed, fmt
    raise RuntimeError(f"不支持的远程 dump 类型: {db_type}")


# ------------------- 远程物理备份（pg_basebackup / sys_basebackup 等） -------------------
#
# 统一入口：所有“服务端流式物理备份”型数据库（PostgreSQL / Kingbase / 其他兼容
# PG 协议的库）共用同一套逻辑，避免每个引擎把路径、端口、用户名、临时目录写死。
# 通过参数驱动，调用方只传入工具名与少量差异项即可。

# pg_basebackup / sys_basebackup 的默认基础参数（tar 流式 + 压缩 + 快速检查点）
_PG_BASEBACKUP_FLAGS = ["-Ft", "-z", "--checkpoint=fast", "--no-password"]

def remote_physical_backup(task: dict, ssh_host: dict, *, tool: str,
                           default_port: int, default_user: str,
                           extra_args_key: str = "pg_basebackup_extra_args",
                           tool_label: str = None, check_user: str = None,
                           base_flags: list = None,
                           extra_env: dict = None,
                           pack_after: bool = False) -> dict:
    """在远端数据库服务器执行流式物理备份（pg_basebackup / sys_basebackup / gs_basebackup）。

    base_flags: 覆盖默认的基础参数（默认 -Ft -z --checkpoint=fast --no-password）。
                openGauss 的 gs_basebackup 不支持 --checkpoint 且需要显式 -X stream，
                由调用方传入 ["-Ft", "-z", "-X", "stream", "-w"]。
    extra_env : 额外环境变量（如 openGauss 的 GAUSSHOME/LD_LIBRARY_PATH）。

    参数
    ----
    task        : 备份任务 dict（含 host/port/username/password/extra_options）
    ssh_host    : SSH 主机 dict（已纳管，用于连接）
    tool        : 远端备份工具命令名（如 pg_basebackup / sys_basebackup）
    default_port: 该库默认端口（任务未配置时回退）
    default_user: 该库默认用户名（任务未配置时回退）
    extra_args_key: extra_options 中透传额外参数的 key
    tool_label  : 报错展示用中文名（默认取 tool）
    check_user  : 工具探测用户（如 kingbase/postgres：该服务端 OS 用户的
                  profile PATH 通常才含有对应客户端工具）

    返回
    ----
    dict: {
        "ok": bool,
        "rc": int,
        "stdout": str, "stderr": str,
        "remote_dir": str,          # 远端生成的 tar 包目录
        "message": str,             # 失败时的可读说明（含权限提示）
    }
    """
    from core.engines.file import _ssh_exec_pipe
    from core.engines.base import BackupStatus

    tool_label = tool_label or tool
    port = int(task.get("port") or default_port)
    user = task.get("username") or default_user
    pw = db.decrypt_secret(task.get("password") or "")

    wpass = (" -W " + shlex.quote(pw)) if (task.get("db_type") or "").lower() in ("opengauss", "panwei") and pw else ""
    client = _connect(ssh_host)
    resolved = resolve_remote_tool(ssh_host, tool, check_user=check_user)
    if not resolved:
        return {
            "ok": False, "rc": 127, "stdout": "", "stderr": "", "remote_dir": "",
            "message": (f"远端主机未找到 {tool}（已在 PATH 及常见安装目录/search，"
                        f"如 /usr/bin、/opt/Kingbase/ES/V*/Server/bin、/pgdb/pgsql/bin 等）。"
                        f"请在数据库服务器安装客户端并加入 PATH，或前往【备份插件】页安装。"),
        }

    # SSH 主机即数据库服务器时，-h 用 127.0.0.1；否则用任务 host
    hk = ssh_host.get("host_key", "")
    ssh_ip = hk.rsplit("@", 1)[-1].split(":")[0] if "@" in hk else ""
    db_host = task.get("host") or "127.0.0.1"
    db_host = "127.0.0.1" if (ssh_ip and ssh_ip == str(db_host)) else str(db_host)

    # 固定产物形态：远端目录**确定性**（不含随机时间戳）+ 完成标记。
    # 拉回中断时重试可直接复用远端产物并断点续传拉回，不必重跑一遍 basebackup
    # （pg_basebackup 对 TB 级实例可能跑数小时）。
    # 物理备份 target-dir 是整条链路里最大的一份产物，必须走 tmpfs 规避
    remote_tmp = fixed_remote_path(task, f"{tool}_phys", "d", client=client)
    _log = logging.getLogger(__name__)
    ready = remote_artifact_ready(client, remote_tmp, is_dir=True, min_size=1)
    reuse = bool(ready["reusable"])
    if reuse:
        _log.info("[remote_dump] 复用远端已完成 %s 产物 %s（%s），跳过备份执行",
                  tool, remote_tmp, db.human_size(ready["size"]))
    else:
        # pg_basebackup -D 要求目标目录为空；重试时先清掉上次残留。
        # agent 通道首航时曾出现"报目录非空但快照为空"：prep 与备份命令
        # 两条命令之间存在间隙，改为**原子前置**（与备份同一条命令执行），
        # 顺带在目录仍非空时把内容带回失败信息（长期排障保留）。
        _stage_snapshot = ""

    # extra_options 透传额外参数（如 --verbose、--exclude）
    extra = []
    try:
        raw = task.get("extra_options")
        if raw:
            data = json.loads(raw)
            val = data.get(extra_args_key)
            if isinstance(val, list):
                extra = [str(x) for x in val]
            elif isinstance(val, str):
                extra = shlex.split(val)
    except Exception:
        extra = []

    # 密码环境变量：PG 兼容库 V8 用 PGPASSWORD，KingbaseES V9 用 KINGBASE_PASSWORD，
    # 两个都注入避免版本差异导致鉴权失败；openGauss 另需 GAUSSHOME/lib
    env_extra = ""
    if extra_env:
        env_extra = "".join(
            f" export {k}={shlex.quote(str(v))};" for k, v in extra_env.items())
    flags = " ".join(shlex.quote(a) for a in (base_flags or _PG_BASEBACKUP_FLAGS))
    if reuse:
        # 产物已在远端且标记为完成 → 本次只需拉回，跳过 basebackup 执行
        rc, err, duration = 0, "", 0.0
        out_text = (f"复用远端已完成产物 {remote_tmp}"
                    f"（{db.human_size(ready['size'])}），跳过备份执行")
    else:
        # 原子前置：清空+建目录与备份命令同一条 shell，消除两命令间隙
        inner = (
            f"rm -rf {remote_tmp} && mkdir -p {remote_tmp} && {{ "
            f"export PGPASSWORD={shlex.quote(pw)}; "
            f"export KINGBASE_PASSWORD={shlex.quote(pw)};"
            f"{env_extra} "
            f"{resolved} -h {shlex.quote(db_host)} -p {port} -U {shlex.quote(user)}{wpass} "
            f"-D {remote_tmp} {flags}"
            f"; }}"
        )
        if extra:
            inner += " " + " ".join(shlex.quote(a) for a in extra)
        wrapped = _wrap_login(inner)
        start = time.time()
        out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=7200)
        duration = round(time.time() - start, 3)
        out_text = out.decode("utf-8", "replace") if isinstance(out, bytes) else out

    if rc != 0:
        snippet = (out_text or err)[-1200:]
        hint = ""
        if "Permission denied" in snippet or "could not open file" in snippet:
            hint = (
                "；提示：数据目录(PGDATA)中存在服务端 OS 用户无权限读取的文件，"
                "请在数据库服务器上修正该文件权限（如 "
                "chown postgres:postgres <file> && chmod 644 <file>），"
                "或将其移出 PGDATA"
            )
        _snap_hint = ""
        if "exists but is not empty" in snippet and _stage_snapshot:
            _snap_hint = f"；prep 后目录快照: {_stage_snapshot}"
        return {
            "ok": False, "rc": rc, "stdout": out_text, "stderr": err,
            "remote_dir": "",
            "message": f"远端 {tool_label} 物理备份失败(rc={rc}): "
                       f"{snippet}{_snap_hint}{hint}",
        }

    # 目录模式（pack_after）：openGauss gs_basebackup 的 -Ft 产出非 tar 的裸 gzip
    # 数据流，必须 plain 目录备份。2026-11-28 起**不在远端二次打包**了：
    # 原实现会在 remote_tmp 里再多写一份 base.tar.gz（远端 2 倍占用，且
    # `tar` 读运行中目录还要整盘再压缩一遍），改为拉取侧
    # `tar -czf - -C <dir> .` 直接流到平台（由 pack_stream_dir 告知调用方）。
    if pack_after and not reuse:
        check_cmd = f"find {remote_tmp} -maxdepth 1 -type f | head -1"
        _out2, _err2, pack_rc = _ssh_exec_pipe(
            client, _wrap_login(check_cmd), timeout=120)
        ptext = ((_out2.decode("utf-8", "replace") if isinstance(_out2, bytes)
                  else str(_out2 or "")) + (_err2 or "")).strip()
        if pack_rc != 0 or not ptext:
            return {
                "ok": False, "rc": pack_rc, "stdout": ptext, "stderr": str(_err2),
                "remote_dir": remote_tmp,
                "message": ("物理备份完成但产物目录为空(rc=%s): %s"
                            % (pack_rc, ptext[-500:])),
            }

    # 写远端完成标记：下一次重试据此复用产物，**不重跑 basebackup**
    if not reuse:
        try:
            done_size = remote_artifact_ready(client, remote_tmp, is_dir=True)["size"]
        except Exception:  # noqa: BLE001
            done_size = -1
        mark_remote_artifact_done(client, remote_tmp, is_dir=True,
                                  size=done_size, note=f"{tool} {hk}")
    return {
        "ok": True, "rc": 0, "stdout": out_text, "stderr": err,
        "remote_dir": remote_tmp, "reused": reuse,
        # pack_after 的目录产物需要调用方用 `tar -czf -` 流式拉回（不再远端打包）
        "pack_stream_dir": remote_tmp if pack_after else "",
        "message": (f"远端 {tool_label} 物理备份"
                    f"{'复用上次产物（未重跑备份）' if reuse else '执行成功(rc=0)'}"
                    f"，产物在 {remote_tmp}"),
    }


# ---------------------------------------------------------------------------
# gs_probackup 物理（全量+增量）备份 —— openGauss / 磐维 专用
# ---------------------------------------------------------------------------
# 与 gs_basebackup（仅全量）不同，gs_probackup 支持全量+增量（-b delta/page，
# 依赖服务端 enable_cbm_tracking=on 的 CBM 变更块跟踪）。四步流程：
# init → add-instance → backup → validate/show；增量链必须保留在数据库服务器的
# 备份目录中（后续增量以全量为基线），因此**绝不清理** probackup 目录。
# 恢复用 restore -D <目标数据目录>（可带 --recovery-target-time 做 PITR）。

_PROBACKUP_CBM_SQL = ("SELECT setting FROM pg_settings WHERE name='enable_cbm_tracking'")


def _probackup_env_prefix(resolved_bin: str, pw: str) -> str:
    """GAUSSHOME/LD_LIBRARY_PATH + 密码环境变量前缀（gs_probackup 基于 libpq，
    读 PGPASSWORD；同时兼容磐维/openGauss 的 GAUSSHOME 依赖布局）。"""
    home = "$(dirname $(dirname %s))" % shlex.quote(resolved_bin)
    return (f"export GAUSSHOME={home}; "
            f"export LD_LIBRARY_PATH=$GAUSSHOME/lib:${{LD_LIBRARY_PATH:-}}; "
            f"export PGPASSWORD={shlex.quote(pw)}; ")


def remote_probackup_backup(task: dict, ssh_host: dict, *, mode: str = "full",
                            default_port: int = 26000, default_user: str = "omm",
                            check_user: str = "omm",
                            label: str = "gs_probackup") -> dict:
    """在远端数据库服务器执行 gs_probackup 物理（全量/增量）备份。

    流程：解析工具 → init(幂等) → add-instance(幂等，PGDATA 自动发现/显式指定)
    → 增量模式预检 enable_cbm_tracking → backup -b <mode> → validate → show 取备份ID
    → 打包该备份ID目录（含 pg_probackup.conf）供平台拉回。
    增量链（backups/<instance> 整目录）保留在远端，不清理。

    返回 dict: {ok, rc, stdout, stderr, remote_dir(拉回用 tar 目录),
                backup_id, mode, catalog_dir, message}
    """
    from core.engines.file import _ssh_exec_pipe

    log = logging.getLogger(__name__)
    client = _connect(ssh_host)
    resolved = resolve_remote_tool(ssh_host, "gs_probackup", check_user=check_user)
    if not resolved:
        return {
            "ok": False, "rc": 127, "stdout": "", "stderr": "", "remote_dir": "",
            "message": ("远端主机未找到 gs_probackup（openGauss/磐维安装目录的 bin 下，"
                        "如 /opt/gaussdb*/bin、/opt/panwei*/bin；随 GAUSSHOME 提供）。"
                        "若仅需全量物理备份，可不选 gs_probackup 改用 gs_basebackup。"),
        }

    eo = {}
    try:
        raw = task.get("extra_options")
        if isinstance(raw, str) and raw:
            eo = json.loads(raw)
        elif isinstance(raw, dict):
            eo = raw
    except Exception:
        eo = {}
    port = int(task.get("port") or default_port)
    user = task.get("username") or default_user
    pw = db.decrypt_secret(task.get("password") or "")
    dbname = task.get("db_name") or "postgres"
    catalog = str(eo.get("probackup_dir") or "/data/gs_probackup")
    instance = str(eo.get("probackup_instance") or f"bp_{port}")
    pgdata = str(eo.get("probackup_pgdata") or "")

    envpfx = _probackup_env_prefix(resolved, pw)
    run = lambda cmd, timeout=300: _ssh_exec_pipe(  # noqa: E731
        client, _wrap_login(envpfx + cmd), timeout=timeout)

    # ① init（幂等：backups/ 已存在则跳过；目录属主须为数据库 OS 用户可写）
    rc_init = 0
    out, err, rc_init = run(f"mkdir -p {shlex.quote(catalog)} && "
                            f"test -d {shlex.quote(catalog + '/backups')} || "
                            f"{resolved} init -B {shlex.quote(catalog)}", timeout=120)
    if rc_init != 0:
        snippet = (out + err).decode("utf-8", "replace")[-800:] if isinstance(out, bytes) else (out + err)[-800:]
        return {"ok": False, "rc": rc_init, "stdout": str(out), "stderr": str(err), "remote_dir": "",
                "message": f"gs_probackup init 失败(rc={rc_init})，目录 {catalog} 不可写或权限不足: {snippet}"}

    # ② add-instance（幂等；PGDATA 未指定时从运行中的 gaussdb 进程自动发现）
    if pgdata:
        disc = ("", 0)
    else:
        pd_out, pd_err, pd_rc = run(
            "ps -eo args | grep '[g]aussdb' | grep -o '\\-D[ =][^ ]*' | head -1 | "
            "sed 's/^-D[ =]//' || true", timeout=60)
        pgdata = (pd_out.decode("utf-8", "replace").strip() if isinstance(pd_out, bytes)
                  else str(pd_out).strip())
        if not pgdata:
            return {"ok": False, "rc": 1, "stdout": "", "stderr": "", "remote_dir": "",
                    "message": ("未能自动发现远端 gaussdb 数据目录(PGDATA)。请在任务高级参数中"
                                "指定 {\"probackup_pgdata\": \"/数据目录\"} 后重试"
                                "（多实例主机必须显式指定）。")}
    out, err, rc_inst = run(
        f"test -f {shlex.quote(f'{catalog}/backups/{instance}/pg_probackup.conf')} || "
        f"{resolved} add-instance -B {shlex.quote(catalog)} -D {shlex.quote(pgdata)} "
        f"--instance {shlex.quote(instance)}", timeout=180)
    if rc_inst != 0:
        text = (out.decode("utf-8", "replace") + err.decode("utf-8", "replace"))[-800:] \
            if isinstance(out, bytes) else (str(out) + str(err))[-800:]
        return {"ok": False, "rc": rc_inst, "stdout": str(out), "stderr": str(err), "remote_dir": "",
                "message": (f"gs_probackup add-instance 失败(rc={rc_inst})：{text}"
                            f"（常见原因：PGDATA 不正确、与已注册实例的数据目录不一致）")}

    # ③ 增量模式预检：enable_cbm_tracking（openGauss/磐维 CBM 变更块跟踪）
    if mode in ("delta", "page", "ptrack"):
        gsql = _resolve_remote_bin(client, "gsql")
        if not gsql:
            return {"ok": False, "rc": 127, "stdout": "", "stderr": "", "remote_dir": "",
                    "message": "增量预检需要远端 gsql 客户端，未找到；请确认安装目录或改用全量。"}
        hk = ssh_host.get("host_key", "")
        ssh_ip = hk.rsplit("@", 1)[-1].split(":")[0] if "@" in hk else ""
        db_host = "127.0.0.1" if (ssh_ip and ssh_ip == str(task.get("host") or "")) \
            else str(task.get("host") or "127.0.0.1")
        q = (f"{shlex.quote(gsql)} -h {shlex.quote(db_host)} -p {port} -U {shlex.quote(user)} "
             f"-d {shlex.quote(dbname)} -tAc \"{_PROBACKUP_CBM_SQL}\"")
        qout, qerr, qrc = _ssh_exec_pipe(client, _wrap_login(
            _probackup_env_prefix(gsql, pw) + q), timeout=60)
        cbm = (qout.decode("utf-8", "replace") if isinstance(qout, bytes) else str(qout)).strip()
        if qrc != 0 or cbm.lower() not in ("on", "t", "true"):
            return {"ok": False, "rc": 1, "stdout": str(qout), "stderr": str(qerr), "remote_dir": "",
                    "message": ("增量备份前置条件不满足：服务端 enable_cbm_tracking 未开启"
                                f"（当前值: {cbm or '查询失败'}）。请在数据库服务器以 omm 执行："
                                "gs_guc reload -D <PGDATA> -c \"enable_cbm_tracking=on\" 后重试；"
                                "或改用全量（-b full）。")}

    # ④ backup
    inner = (f"{resolved} backup -B {shlex.quote(catalog)} --instance {shlex.quote(instance)} "
             f"-b {shlex.quote(mode)} -d {shlex.quote(dbname)} -p {port} -U {shlex.quote(user)}")
    out, err, rc_bk = run(inner, timeout=21600)
    text = (out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)) + \
           (err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err))
    if rc_bk != 0:
        return {"ok": False, "rc": rc_bk, "stdout": str(out), "stderr": str(err), "remote_dir": "",
                "message": f"gs_probackup backup(-b {mode}) 失败(rc={rc_bk}): {text[-1000:]}",
                "catalog_dir": catalog, "backup_id": "", "mode": mode}

    # ⑤ show 取备份 ID（JSON 优先，失败回退文本解析）
    sout, serr, s_rc = run(f"{resolved} show -B {shlex.quote(catalog)} "
                           f"--instance {shlex.quote(instance)} --format=json", timeout=120)
    sid = ""
    stext = sout.decode("utf-8", "replace") if isinstance(sout, bytes) else str(sout)
    try:
        arr = json.loads(stext)
        if isinstance(arr, list) and arr:
            sid = str(arr[0].get("ID") or arr[0].get("id") or "")
    except Exception:
        pass
    if not sid:
        m = re.search(r"\b([A-Z0-9]{6})\b", stext)
        sid = m.group(1) if m else ""
    if not sid:
        return {"ok": False, "rc": 1, "stdout": stext, "stderr": str(serr), "remote_dir": "",
                "message": "备份已完成但未能从 show 输出解析备份 ID（请检查远端 gs_probackup 版本）",
                "catalog_dir": catalog, "mode": mode}

    # ⑥ validate（完整性自检）
    vout, verr, v_rc = run(f"{resolved} validate -B {shlex.quote(catalog)} "
                           f"--instance {shlex.quote(instance)} -i {shlex.quote(sid)}", timeout=1800)
    vtext = (vout.decode("utf-8", "replace") if isinstance(vout, bytes) else str(vout)) + \
            (verr.decode("utf-8", "replace") if isinstance(verr, bytes) else str(verr))
    if v_rc != 0:
        return {"ok": False, "rc": v_rc, "stdout": str(vout), "stderr": str(verr), "remote_dir": "",
                "message": f"备份完成但 validate 校验失败(ID={sid}, rc={v_rc}): {vtext[-800:]}",
                "catalog_dir": catalog, "backup_id": sid, "mode": mode}

    # ⑦ 打包拉回用 tar（仅该备份ID目录 + 实例配置）；增量链保留远端不清理
    # pg_probackup 的备份目录同样是 GB 级产物，走 tmpfs 规避
    remote_tmp = fixed_remote_path(task, f"probackup_{mode}", "d", client=client)
    _ssh_exec_pipe(client, _wrap_login(f"rm -rf {remote_tmp} && mkdir -p {remote_tmp}"), timeout=60)
    # 仅打包该 ID 目录 + 实例配置（避免把整条增量链重复拉回）
    tar_cmd = (f"tar -C {shlex.quote(catalog + '/backups/' + instance)} -czf "
               f"{shlex.quote(remote_tmp + '/probackup.tar.gz')} "
               f"{shlex.quote(sid)} pg_probackup.conf")
    tout, terr, t_rc = _ssh_exec_pipe(client, _wrap_login(tar_cmd), timeout=3600)
    if t_rc != 0:
        return {"ok": False, "rc": t_rc, "stdout": str(tout), "stderr": str(terr), "remote_dir": "",
                "message": "备份完成但拉回用 tar 打包失败", "catalog_dir": catalog,
                "backup_id": sid, "mode": mode}
    log.info("[remote_dump] gs_probackup %s 完成 instance=%s id=%s catalog=%s",
             mode, instance, sid, catalog)
    return {
        "ok": True, "rc": 0, "stdout": text, "stderr": str(err),
        "remote_dir": remote_tmp,
        "backup_id": sid, "mode": mode, "catalog_dir": catalog,
        "message": (f"gs_probackup {mode} 备份成功(ID={sid})，备份链保留在远端 {catalog}"
                    f"（增量模式请勿清理该目录）"),
    }


def remote_probackup_restore(task: dict, ssh_host: dict, *, backup_id: str,
                             instance: str = "", target_pgdata: str,
                             recovery_target_time: str = "",
                             default_port: int = 26000, default_user: str = "omm",
                             check_user: str = "omm") -> dict:
    """远端 gs_probackup restore：把备份恢复到指定数据目录（可带 PITR 目标时间）。

    安全护栏：目标目录非空且包含 postgresql.conf/gaussdb.conf 时拒绝覆盖
    （除非 extra_options.probackup_force_restore=true）。
    """
    from core.engines.file import _ssh_exec_pipe

    client = _connect(ssh_host)
    resolved = resolve_remote_tool(ssh_host, "gs_probackup", check_user=check_user)
    if not resolved:
        return {"ok": False, "rc": 127, "stdout": "", "stderr": "",
                "message": "远端主机未找到 gs_probackup（同备份时的解析路径）"}
    eo = {}
    try:
        raw = task.get("extra_options")
        if isinstance(raw, str) and raw:
            eo = json.loads(raw)
        elif isinstance(raw, dict):
            eo = raw
    except Exception:
        eo = {}
    port = int(task.get("port") or default_port)
    user = task.get("username") or default_user
    pw = db.decrypt_secret(task.get("password") or "")
    dbname = task.get("db_name") or "postgres"
    catalog = str(eo.get("probackup_dir") or "/data/gs_probackup")
    instance = instance or str(eo.get("probackup_instance") or f"bp_{port}")
    envpfx = _probackup_env_prefix(resolved, pw)
    run = lambda cmd, timeout=300: _ssh_exec_pipe(  # noqa: E731
        client, _wrap_login(envpfx + cmd), timeout=timeout)

    # 护栏：目标目录非空且像实例目录 → 拒绝（除非显式 force）
    force = str(eo.get("probackup_force_restore") or "").lower() in ("1", "true", "yes")
    gout, gerr, grc = run(
        f"if [ -d {shlex.quote(target_pgdata)} ] && [ -n \"$(ls -A {shlex.quote(target_pgdata)} 2>/dev/null)\" ] "
        f"&& [ -e {shlex.quote(target_pgdata + '/postgresql.conf')} -o "
        f"-e {shlex.quote(target_pgdata + '/gaussdb.conf')} ]; then echo OVERWRITE_RISK; fi", timeout=60)
    gtext = gout.decode("utf-8", "replace") if isinstance(gout, bytes) else str(gout)
    if "OVERWRITE_RISK" in gtext and not force:
        return {"ok": False, "rc": 1, "stdout": gtext, "stderr": str(gerr),
                "message": (f"拒绝恢复：目标数据目录 {target_pgdata} 非空且像运行中的实例目录。"
                            "请改用一个空目录（或先停实例并确认后，在高级参数加 "
                            '{"probackup_force_restore": true}）。')}

    pitr = ""
    if recovery_target_time:
        pitr = f" --recovery-target-time={shlex.quote(recovery_target_time)}"
    inner = (f"{resolved} restore -B {shlex.quote(catalog)} --instance {shlex.quote(instance)} "
             f"-D {shlex.quote(target_pgdata)} -i {shlex.quote(backup_id)}"
             f"{pitr}")
    out, err, rc = run(inner, timeout=21600)
    text = (out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)) + \
           (err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err))
    if rc != 0:
        return {"ok": False, "rc": rc, "stdout": str(out), "stderr": str(err),
                "message": f"gs_probackup restore 失败(rc={rc}): {text[-1000:]}"}
    note = ""
    if recovery_target_time:
        note = ("；PITR：目标时间已设置，首次以 omm 启动该数据目录实例时将自动回放 WAL 到目标时间"
                "（恢复到一致性点后自动暂停，确认后执行 pg_xlog_replay_resume 恢复对外服务）")
    return {"ok": True, "rc": 0, "stdout": text, "stderr": str(err),
            "message": (f"gs_probackup restore 成功：备份 {backup_id} → {target_pgdata}{note}")}


def _pull_remote_tars(client, remote_dir: str, out_dir: str, *,
                      task: dict = None, host_key: str = "",
                      db_type: str = "pg_phys",
                      ssh_host: dict = None,
                      max_workers: int = 1,
                      pack_stream_dir: str = "") -> list:
    """从远端目录拉取 *.tar[.gz] 到本地 out_dir，返回 [(local_path, size)]。

    ``pack_stream_dir``：目录型产物（openGauss plain 备份）走
    `tar -czf - -C <dir> .` 直接流到本地 base.tar.gz，**远端不落第二份 tar**
    （2026-11-28 改造；原来远端先 `tar czf base.tar.gz` 再拉，占用 2 倍）。

    传入 task 时**逐文件断点续传**（pg_basebackup 会产出 base.tar.gz + 若干 WAL tar，
    大实例单包可能数十 GB，断链后不该从头再传）；未传 task 时退回整文件 sftp.get，
    保持对既有调用方的兼容。
    P1-5：ssh_host + max_workers>1 且多包时并行拉回（extra.parallel_pull 开启）。
    """
    os.makedirs(out_dir, exist_ok=True)
    if pack_stream_dir:
        local_tar = os.path.join(out_dir, "base.tar.gz")
        res = stream_cmd_to_file(
            client, "tar -czf - -C %s ." % shlex.quote(pack_stream_dir),
            local_tar, task=task, label="物理备份目录", key="base.tar.gz",
            db_type=db_type, host_key=host_key,
            # 运行中实例目录有瞬时抖动，GNU tar 返回 rc=1 属可接受（产物完整）
            allow_rc=(0, 1), min_size=1024, timeout=7200)
        return [(res["path"], res["size"])]
    sftp = client.open_sftp()
    try:
        names = sorted(a.filename for a in sftp.listdir_attr(remote_dir)
                       if a.filename.endswith((".tar.gz", ".tar")))
    finally:
        try:
            sftp.close()
        except Exception:
            pass

    if task and ssh_host and int(max_workers or 1) > 1 and len(names) > 1:
        items = [(fn, f"{remote_dir}/{fn}", os.path.join(out_dir, fn))
                 for fn in names]
        return sftp_pull_files_parallel(
            ssh_host, items, task=task, db_type=db_type,
            max_workers=max_workers, stable_secs=3, min_size=1)

    pieces = []
    for fname in names:
        remote_path = f"{remote_dir}/{fname}"
        local_path = os.path.join(out_dir, fname)
        if task:
            res = sftp_pull_resumable(
                client, remote_path, local_path, task=task, key=fname,
                db_type=db_type, host_key=host_key, has_rc=False,
                stable_secs=3, label=fname, min_size=1)
        else:
            sftp2 = client.open_sftp()
            try:
                sftp2.get(remote_path, local_path)
            finally:
                try:
                    sftp2.close()
                except Exception:
                    pass
            res = {"path": local_path, "size": os.path.getsize(local_path)}
        pieces.append((res["path"], res["size"]))
    return pieces


# ----------------------------- 远程 LIST DATABASES -----------------------------

def _remote_list_mysql_databases(task: dict, ssh_host: dict) -> list:
    """通过 SSH 在数据库服务器上跑 SHOW DATABASES，绕过本机无客户端的限制。"""
    client = _connect(ssh_host)
    sftp = client.open_sftp()
    cnf_local = tempfile.mktemp(suffix=".cnf")
    user = task.get("username") or "root"
    pw = db.decrypt_secret(task.get("password") or "")
    fd = os.open(cnf_local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(f"[client]\nuser={user}\npassword={pw}\n".encode("utf-8"))
    remote_cnf = _cred_cnf_path(client, task, "list")
    try:
        sftp.put(cnf_local, remote_cnf)
        try:
            sftp.chmod(remote_cnf, 0o600)
        except Exception:
            pass
    finally:
        os.remove(cnf_local)
    # 探测 mysql 客户端路径
    mysql_bin = _resolve_remote_bin(client, "mysql") or "mysql"
    port = task.get("port") or 3306
    shell = (
        f"set -o pipefail; {mysql_bin} --defaults-file={remote_cnf} "
        f"-h 127.0.0.1 -P {port} -N -B -e 'SHOW DATABASES'"
    )
    wrapped = _wrap_login(shell)
    try:
        from core.engines.file import _ssh_exec_pipe
        out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=30)
        if rc != 0:
            raise RuntimeError(f"远程 SHOW DATABASES 失败: {err[:300]}")
        # 解析输出：每行一个库名
        dbs = []
        for line in out.splitlines():
            line = line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            dbs.append(line)
        return dbs
    finally:
        try:
            sftp.remove(remote_cnf)
        except Exception:
            pass
        sftp.close()


def _remote_list_pg_databases(task: dict, ssh_host: dict, db_type: str = "postgresql") -> list:
    """通过 SSH 在 PG/kingbase/openGauss 上跑 SELECT datname FROM pg_database。

    客户端（psql/ksql/gsql）与默认端口按类型解析；openGauss 额外注入
    GAUSSHOME/lib 以便 gsql 正常加载动态库。
    """
    cfg = _PG_FAMILY_TOOLING.get(db_type) or _PG_FAMILY_TOOLING["postgresql"]
    client = _connect(ssh_host)
    user = task.get("username") or cfg["default_user"]
    pw = db.decrypt_secret(task.get("password") or "")
    pg_bin = ""
    for _name in cfg["query_candidates"]:
        pg_bin = _resolve_remote_bin(client, _name) or ""
        if pg_bin:
            break
    pg_bin = pg_bin or cfg["query_candidates"][0]
    port = task.get("port") or cfg["default_port"]
    maint = "postgres"
    env = _pg_family_env_exports(cfg, pw, bin_path=pg_bin)
    wpass = _pg_w_pass(cfg, pw)
    shell = (
        f"set -o pipefail; {env} "
        f"{pg_bin} -h 127.0.0.1 -p {port} -U {shlex.quote(user)}{wpass} -d {maint} -tA -c "
        f'"SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname"'
    )
    wrapped = _wrap_login(shell)
    try:
        from core.engines.file import _ssh_exec_pipe
        out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=30)
        if rc != 0:
            raise RuntimeError(f"远程 SELECT pg_database 失败: {err[:300]}")
        dbs = []
        for line in out.splitlines():
            line = line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            dbs.append(line)
        return dbs
    finally:
        # 没有 cnf 要清理
        pass


def remote_list_databases(task: dict, db_type: str) -> list:
    """统一入口：通过 SSH 列出数据库/Schema（绕过本机无客户端）。

    返回 list[str]，抛 RuntimeError 给清晰错误。
    """
    ssh_host = resolve_ssh_host(task)
    if not ssh_host:
        raise RuntimeError(
            "未找到匹配的 SSH 主机：无法直接连数据库服务器。请在『任务编辑 -> 高级选项』"
            "配置 SSH 主机（先到『文件备份』页纳管数据库服务器）。"
        )
    if db_type in ("mysql", "mariadb", "tidb", "oceanbase"):
        return _remote_list_mysql_databases(task, ssh_host)
    if db_type in ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb"):
        return _remote_list_pg_databases(task, ssh_host, db_type)
    raise RuntimeError(f"暂不支持为 {db_type} 拉取库/schema 列表")


# ----------------------------- 远程 RESTORE -----------------------------

def _remote_mysql_restore(task: dict, ssh_host: dict, dump_bytes: bytes) -> None:
    client = _connect(ssh_host)
    sftp = client.open_sftp()
    cnf_local = tempfile.mktemp(suffix=".cnf")
    user = task.get("username") or "root"
    pw = db.decrypt_secret(task.get("password") or "")
    # 用二进制写，避免 Windows \r\n 传到远端导致 mysql 客户端解析失败
    fd = os.open(cnf_local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(f"[client]\nuser={user}\npassword={pw}\n".encode("utf-8"))
    remote_cnf = _cred_cnf_path(client, task, "rrestore")
    try:
        sftp.put(cnf_local, remote_cnf)
        try:
            sftp.chmod(remote_cnf, 0o600)
        except Exception:
            pass
    finally:
        os.remove(cnf_local)
    port = task.get("port") or 3306
    # 探测 mysql 真实路径（与 dump 同理，避免 PATH 缺失）
    mysql_bin = _resolve_remote_bin(client, "mysql") or "mysql"

    # 恢复前清空 GTID，避免导入含 GTID_PURGED 的备份时报 1840
    reset_sql = "RESET MASTER;"
    reset_cmd = (
        f"set -o pipefail; echo {shlex.quote(reset_sql)} | {mysql_bin} "
        f"--defaults-file={remote_cnf} -h 127.0.0.1 -P {port}"
    )
    reset_wrapped = _wrap_login(reset_cmd)
    try:
        from core.engines.file import _ssh_exec_pipe
        _out, err, rc = _ssh_exec_pipe(
            client, reset_wrapped, input_data=b"", timeout=300)
        if rc != 0:
            # 8.4+ 语法改为 RESET BINARY LOGS AND GTID_EXECUTION
            reset_sql2 = "RESET BINARY LOGS AND GTID_EXECUTION;"
            reset_cmd2 = (
                f"set -o pipefail; echo {shlex.quote(reset_sql2)} | {mysql_bin} "
                f"--defaults-file={remote_cnf} -h 127.0.0.1 -P {port}"
            )
            _out2, err2, rc2 = _ssh_exec_pipe(
                client, _wrap_login(reset_cmd2), input_data=b"", timeout=300)
            if rc2 != 0:
                # 非致命：继续尝试导入，让后续错误更直观
                pass
    except Exception:
        pass

    shell = (
        f"set -o pipefail; {mysql_bin} --defaults-file={remote_cnf} "
        f"-h 127.0.0.1 -P {port}"
    )
    wrapped = _wrap_login(shell)
    try:
        from core.engines.file import _ssh_exec_pipe
        _out, err, rc = _ssh_exec_pipe(
            client, wrapped, input_data=dump_bytes, timeout=3600)
        if rc != 0:
            raise RuntimeError(f"远程 mysql 恢复失败(rc={rc}): {err[:600]}")
    finally:
        try:
            sftp.remove(remote_cnf)
        except Exception:
            pass
        sftp.close()


def _mysql_full_instance_script(mysqldump_bin: str, remote_cnf: str,
                                port: int, extra: dict,
                                db_type: str = "",
                                stage: str = "") -> str:
    """构造 MySQL/MariaDB 全实例逐库打包 shell（stdout 输出 tar.gz 流）。

    远端形态：逐库 dump 到 ``mktemp -d`` 目录 → ``tar -czf -`` 直出 stdout
    → ``trap EXIT`` 清理，**不额外写一份整包 tar 文件**。
    逐库 .sql 是 mysqldump 的固有产物（工具只能写文件），优化掉的是第二份整包。

    ``stage``：逐库 .sql 中间产物的工作目录基座（默认回退 /tmp）。客户机 /tmp
    常是 tmpfs 或根分区，整实例逐库 .sql 会先把它占满——由调用方传任务暂存目录。
    """
    mysql_bin = os.path.join(os.path.dirname(mysqldump_bin), "mysql")
    include_sys = bool(extra.get("include_system_dbs"))
    sys_dbs = SYSTEM_DBS.get("mysql") or ()
    # 基线过滤：information_schema/performance_schema 是虚拟库，mysqldump
    # 无法导出（--all-databases 同样跳过），无论如何排除。
    # include_sys=false 时再排除 mysql/sys 等系统库；grep 空结果返回 1，
    # set -e 下会让整个脚本意外退出，必须 || true 容错。
    virtual_excl = "^(information_schema|performance_schema)$"
    if include_sys:
        enum_filter = f" | grep -vE '{virtual_excl}' || true"
    else:
        excl = "|".join(list(sys_dbs) + ["information_schema",
                                         "performance_schema"])
        enum_filter = f" | grep -vE '^({excl})$' || true"

    dump_flags = ""
    if extra.get("schema_only"):
        dump_flags += " --no-data"
    if extra.get("data_only"):
        dump_flags += " --no-create-info"
    # 默认禁用 GTID_PURGED（与单库逻辑备份对齐），避免恢复到已开 GTID 的
    # 实例时逐库 dump 的 SET @@GLOBAL.GTID_PURGED 触发 1840。
    # 用户可通过 extra_options.gtid_purged=true 显式保留 GTID 信息。
    # MariaDB 的 mysqldump 无 --set-gtid-purged 选项，按 db_type 跳过。
    if not extra.get("gtid_purged") and (db_type != "mariadb"):
        dump_flags += " --set-gtid-purged=OFF"

    ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    # 工作目录基座：任务暂存目录（配置了 backup_stage_dir 时可能在独立分区）。
    # mktemp -d 要求父目录已存在，故显式 mkdir -p（对 /tmp 无副作用）。
    # 兜底不再写死 /tmp：调用方漏传 stage 时至少走 config.BACKUP_REMOTE_STAGE
    # （仍受 11-28 的 tmpfs 规避约定约束，绝不无声落在客户机 /tmp 根）。
    work_parent = (stage.rstrip("/") if stage
                   else _remote_stage_dir().rstrip("/"))
    lines = [
        "set -eu",
        f"mkdir -p {shlex.quote(work_parent)}",
        f"MYSQL_BIN={shlex.quote(mysql_bin)}",
        f"DUMP_BIN={shlex.quote(mysqldump_bin)}",
        f"CNF={shlex.quote(remote_cnf)}",
        f"PORT={int(port)}",
        'WORK=$(mktemp -d ' + shlex.quote(
            work_parent + "/bp_mysql_fi.XXXXXX") + ')',
        "trap 'rm -rf \"$WORK\"' EXIT",
        'mkdir -p "$WORK/dbs"',
        f'DBS=$("$MYSQL_BIN" --defaults-file="$CNF" -h 127.0.0.1 -P $PORT '
        f'-N -B -e "SHOW DATABASES"{enum_filter})',
        # 业务库兜底：默认排除系统库后为空（实例只有默认系统库）→ 自动包含
        # mysql/sys 等系统库（虚拟库始终排除），不让任务直接失败
        'AUTO_SYS=0',
        'if [ -z "${DBS:-}" ] && [ ' + ("1" if include_sys else "0") + ' -eq 0 ]; then',
        f'  DBS=$("$MYSQL_BIN" --defaults-file="$CNF" -h 127.0.0.1 -P $PORT '
        f'-N -B -e "SHOW DATABASES" | grep -vE \'{virtual_excl}\' || true)',
        '  [ -z "${DBS:-}" ] || AUTO_SYS=1',
        'fi',
        '[ -n "${DBS:-}" ] || { echo "no backupable databases: instance is empty'
        ' (only information_schema/performance_schema virtual dbs)" >&2; exit 31; }',
        'if [ "$AUTO_SYS" -eq 1 ] || [ ' + ("1" if include_sys else "0")
        + ' -eq 1 ]; then INCSYS=true; else INCSYS=false; fi',
        'for d in $DBS; do',
        '  "$DUMP_BIN" --defaults-file="$CNF" -h 127.0.0.1 -P $PORT '
        '--single-transaction --routines --triggers --events '
        '--default-character-set=utf8mb4' + dump_flags + ' '
        '--databases "$d" > "$WORK/dbs/$d.sql" '
        '|| { echo "dump failed for db $d" >&2; exit 32; }',
        "done",
        'DBJSON=$(printf \'%s\\n\' "$DBS" | awk \'BEGIN{ORS="";first=1} '
        '{if(!first)print ","; printf "\\"%s\\"",$0; first=0}\')',
        f'printf \'{{"format":"multi-db-tar","db_type":"mysql",'
        '"generated_at":"' + ts + '","globals":"na"'
        ',"include_system_dbs":\'$INCSYS\',"auto_include_system":\'$AUTO_SYS\''
        ',"databases":[%s]}\' '
        '"$DBJSON" > "$WORK/manifest.json"',
        'tar -czf - -C "$WORK" manifest.json dbs',
    ]
    return "\n".join(lines)


def _remote_mysql_full_instance_tar(client, mysqldump_bin: str, remote_cnf: str,
                                    port: int, extra: dict,
                                    db_type: str = "",
                                    stage: str = "") -> bytes:
    """旧通道：整包 tar 读进内存（GB 级实例有 OOM 风险，仅作回退用）。"""
    from core.engines.file import _ssh_exec_pipe

    script = _mysql_full_instance_script(
        mysqldump_bin, remote_cnf, port, extra, db_type, stage=stage)
    out, err, rc = _ssh_exec_pipe(client, _wrap_login(script), timeout=7200)
    if rc != 0:
        raise RuntimeError(f"远程 MySQL 全实例备份失败(rc={rc}): {err[:800]}")
    if len(out) <= 100:
        raise RuntimeError(
            f"远程 MySQL 全实例备份疑似失败：tar 流仅 {len(out)} 字节"
            f"（stderr: {err[:200]}）")
    return out


def _remote_mysql_full_instance_tar_file(client, mysqldump_bin: str,
                                         remote_cnf: str, port: int, extra: dict,
                                         db_type: str, out_path: str,
                                         tee_writer=None,
                                         stage: str = "") -> dict:
    """流式通道（2026-11-27 整改）：边收边写盘 + 可选边切块入池，内存恒定。

    与 ``_remote_mysql_full_instance_tar`` 唯一差别在接收端：
    旧通道 ``_ssh_exec_pipe`` 把整包 tar 读进 bytearray（GB 级实例直接 OOM），
    本通道用 ``_ssh_exec_pipe_to_file`` 有界缓冲落盘，并可同时喂去重池
    （``tee_writer``），实现「传输即入库」。
    """
    from core.engines.file import _ssh_exec_pipe_to_file

    script = _mysql_full_instance_script(
        mysqldump_bin, remote_cnf, port, extra, db_type, stage=stage)
    r = _ssh_exec_pipe_to_file(client, _wrap_login(script), out_path,
                               timeout=7200, tee_writer=tee_writer)
    rc = int(r.get("rc") or 0)
    if rc != 0:
        raise RuntimeError(
            "远程 MySQL 全实例备份失败(rc=%s): %s"
            % (rc, str(r.get("err") or "")[:800]))
    size = os.path.getsize(out_path) if os.path.isfile(out_path) else 0
    if size <= 100:
        raise RuntimeError(
            "远程 MySQL 全实例备份疑似失败：tar 流仅 %s 字节（stderr: %s）"
            % (size, str(r.get("err") or "")[:200]))
    return {"path": out_path, "size": size, "sha256": db.sha256_file(out_path),
            "written": size, "rc": rc}


def _remote_mysql_restore_tar(task: dict, ssh_host: dict, dump_bytes: bytes) -> None:
    """MySQL 全实例 tar 恢复：SFTP 上传后逐库灌入（dump 内含 CREATE DATABASE/USE）。"""
    import tempfile
    from core.engines.file import _ssh_exec_pipe

    client = _connect(ssh_host)
    mysql_bin = _resolve_remote_bin(client, "mysql")
    if not mysql_bin:
        raise RuntimeError("远端主机未找到 mysql 客户端，无法执行全实例恢复。")
    user = task.get("username") or "root"
    pw = db.decrypt_secret(task.get("password") or "")
    port = int(task.get("port") or 3306)

    # 远端临时包/解包目录放任务暂存目录（/tmp 在小盘机上常是 tmpfs/根分区），
    # 推送前做空间预检；不再硬编码 /tmp（小盘客户端的典型爆盘点）。
    # 预算 = 包本身 + 解包展开（同量级）+ 余量，按已知字节数精确给出。
    stage_dir, _stage_warn = prepare_stage(
        client, task, "mysql_restore", label="MySQL 全实例恢复包",
        need_bytes=int(len(dump_bytes or b"") * 2.2))
    if _stage_warn:
        logging.getLogger(__name__).warning("[remote_dump] %s", _stage_warn)
    tmp = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
    try:
        tmp.write(dump_bytes)
        tmp.close()
        pkg_path = (f"{stage_dir}/bp_mysql_restore_"
                    f"{os.getpid()}_{int(time.time())}.tar.gz")
        sftp = client.open_sftp()
        try:
            sftp.put(tmp.name, pkg_path)
        finally:
            sftp.close()
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass

    # 密码走临时 cnf，不进 argv/环境
    cnf_local = tempfile.mktemp(suffix=".cnf")
    fd = os.open(cnf_local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(f"[client]\nuser={user}\npassword={pw}\n".encode("utf-8"))
    # 并发恢复同名会互相覆盖凭据文件（同远端 dump 的 bk_rdump.cnf 缺陷），
    # 加 pid 保证任务间隔离；脚本 trap 里已负责清理。
    remote_cnf = f"{stage_dir}/bp_mysql_restore_{os.getpid()}.cnf"
    sftp = client.open_sftp()
    try:
        sftp.put(cnf_local, remote_cnf)
        try:
            sftp.chmod(remote_cnf, 0o600)
        except Exception:
            pass
    finally:
        os.remove(cnf_local)
        sftp.close()

    script = "\n".join([
        "set -eu",
        f"MYSQL_BIN={shlex.quote(mysql_bin)}",
        f"CNF={shlex.quote(remote_cnf)}",
        f"PKG={shlex.quote(pkg_path)}",
        f"PORT={int(port)}",
        f"WORK=$(mktemp -d {shlex.quote(stage_dir)}/bp_mysql_restore.XXXXXX)",
        'trap \'rm -rf "$WORK" "$PKG" "$CNF"\' EXIT',
        'tar -xzf "$PKG" -C "$WORK"',
        'RESTORED=""',
        'for f in "$WORK"/dbs/*.sql; do',
        '  [ -e "$f" ] || continue',
        '  "$MYSQL_BIN" --defaults-file="$CNF" -h 127.0.0.1 -P $PORT < "$f"'
        ' || { echo "restore failed for $(basename $f)" >&2; exit 52; }',
        '  RESTORED="$RESTORED $(basename $f .sql)"',
        "done",
        'echo "restored:$RESTORED"',
    ])
    _out, err, rc = _ssh_exec_pipe(client, _wrap_login(script), timeout=7200)
    if rc != 0:
        raise RuntimeError(f"远程 MySQL 全实例恢复失败(rc={rc}): {err[:800]}")


def _pg_family_detect_maint_db(client, cfg: dict, query_bin: str,
                               user: str, pw: str, port: int) -> str:
    """探测可连接的维护库（金仓 V9R1 无 postgres 库，需候选尝试）。

    返回第一个可连通的维护库名；全部失败抛 RuntimeError。
    """
    from core.engines.file import _ssh_exec_pipe
    env = _pg_family_env_exports(cfg, pw, bin_path=query_bin)
    wpass = _pg_w_pass(cfg, pw)
    catalogs = cfg.get("catalog_candidates") or (cfg["catalog_table"],)
    for mdb in cfg["maint_candidates"]:
        probe = (
            f"{env} {query_bin} -h 127.0.0.1 -p {int(port)} "
            f"-U {shlex.quote(user)}{wpass} -d {shlex.quote(mdb)} -t -A "
            f"-c 'SELECT 1' 2>/dev/null"
        )
        _out, _err, rc = _ssh_exec_pipe(client, _wrap_login(probe), timeout=30)
        if rc == 0:
            return mdb
    raise RuntimeError(
        f"无法连接实例（尝试维护库: {', '.join(cfg['maint_candidates'])}），"
        "请检查连接信息")


def _remote_pg_restore(task: dict, ssh_host: dict, dump_bytes: bytes,
                       is_custom: bool, db_type: str = "postgresql",
                       target_db: str = "") -> None:
    """单库 dump 恢复（PG 系通用：postgresql=psql/pg_restore，kingbase=ksql/sys_restore，
    openGauss=gsql/gs_restore）。target_db 指定恢复目标库名（空 = 任务原库）。"""
    cfg = _PG_FAMILY_TOOLING[db_type]
    # 还原工具按类型候选解析（sys_restore/gs_restore/pg_restore 命名不同）
    restore_tool = (cfg.get("restore_candidates") or ("pg_restore",))[0]
    user = task.get("username") or cfg["default_user"]
    pw = db.decrypt_secret(task.get("password") or "")
    db_name = target_db or task.get("db_name") or ""
    port = int(task.get("port") or cfg["default_port"])
    # 探测工具路径
    client = _connect(ssh_host)
    from core.engines.file import _ssh_exec_pipe
    # SQL 客户端提前解析：openGauss 需按工具路径反推 GAUSSHOME（LD_LIBRARY_PATH）
    query_bin_probe = _pg_family_resolve_query_bin(client, cfg)
    env = _pg_family_env_exports(cfg, pw, bin_path=query_bin_probe)
    wpass = _pg_w_pass(cfg, pw)

    # 0) 远程先 DROP+CREATE 目标库，保证干净恢复。
    #    pg_restore 的 "-C" 在目标库同名已存在时会因 "cannot drop the
    #    currently open database" 失败，导致旧对象残留，这里改为两步建库。
    #    维护库不写死 postgres（金仓 V9R1 无 postgres 库）——候选探测。
    if db_name:
        psql_tool = query_bin_probe or _pg_family_resolve_query_bin(client, cfg)
        if not psql_tool:
            raise RuntimeError(
                f"远端主机未找到 SQL 客户端（{'/'.join(cfg['query_candidates'])}），无法恢复。")
        maint = _pg_family_detect_maint_db(client, cfg, psql_tool, user, pw, port)
        safe_db = db_name.replace('"', '""')
        # 安全整改：目标库名来自恢复请求 / 任务配置。
        # 1) SQL 字面量内的单引号必须转义（否则可闭合字符串注入 SQL）；
        # 2) -c 参数统一用 shlex.quote 包裹，原双引号包裹会让 $(...) /
        #    反引号在远端 shell 展开，构成命令注入。
        safe_db_lit = db_name.replace("'", "''")
        psql_base = (f"{psql_tool} -h 127.0.0.1 -p {port} "
                     f"-U {shlex.quote(user)}{wpass} -d {shlex.quote(maint)} ")
        q_drop_force = shlex.quote(
            f'DROP DATABASE IF EXISTS "{safe_db}" WITH (FORCE);')
        q_term_sys = shlex.quote(
            "SELECT sys_terminate_backend(pid) FROM sys_stat_activity "
            f"WHERE datname = '{safe_db_lit}';")
        q_term_pg = shlex.quote(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname = '{safe_db_lit}';")
        q_drop = shlex.quote(f'DROP DATABASE IF EXISTS "{safe_db}";')
        q_create = shlex.quote(f'CREATE DATABASE "{safe_db}";')
        # DROP ... WITH (FORCE) 需 PG13+/金仓较新版本；openGauss/PG9.2 系不支持，
        # 老版本先杀连接再 DROP（pg_terminate_backend 在 openGauss 同样可用）
        prep = (
            f"set -o pipefail; {env} "
            f"{psql_base} -c {q_drop_force} "
            f"|| {{ {psql_base} -c {q_term_sys} "
            f"|| {psql_base} -c {q_term_pg} ; "
            f"{psql_base} -c {q_drop} ; }} "
            f"&& {psql_base} -c {q_create}"
        )
        _out, perr, prc = _ssh_exec_pipe(
            client, _wrap_login(prep), input_data=b"", timeout=300)
        if prc != 0:
            raise RuntimeError(f"远程重建目标库 {db_name} 失败(rc={prc}): {perr[:600]}")

    if is_custom:
        # 自定义格式(-Fc)/tar 归档必须用 pg_restore 从**文件**读取；此前把
        # pg_restore 当 psql 执行 `-v ON_ERROR_STOP=1` 并向 stdin 灌字节，
        # 真机 171 报 "could not open input file ON_ERROR_STOP=1"（假失败）。
        tool = _resolve_remote_bin(client, restore_tool) or restore_tool
        # 待恢复的归档本体（GB 级）不写客户机 /tmp：落任务暂存目录并按实际
        # 字节数做空间预检（/tmp 是 tmpfs 时常把小内存库机直接压死）
        _rstage, _rwarn = prepare_stage(
            client, task, kind="%s_restore" % db_type,
            label="%s 恢复暂存" % db_type, need_bytes=len(dump_bytes or b""),
            log=logging.getLogger(__name__).warning)
        tmp_remote = "%s/custom_rst_%d.dump" % (
            _rstage.rstrip("/"), int(time.time() * 1000) % 100000000)
        sftp = client.open_sftp()
        try:
            with sftp.open(tmp_remote, "wb") as fh:
                fh.write(dump_bytes)
        finally:
            try:
                sftp.close()
            except Exception:
                pass
        # 不用 -C：归档内含原库名，会覆盖 UAT 异名库语义
        shell = (
            f"set -o pipefail; {env} "
            f"{shlex.quote(tool)} -h 127.0.0.1 -p {port} "
            f"-U {shlex.quote(user)}{wpass} "
            f"--dbname {shlex.quote(db_name)} {shlex.quote(tmp_remote)}; "
            f"rc=$?; rm -f {shlex.quote(tmp_remote)}; exit $rc")
        _out, err, rc = _ssh_exec_pipe(
            client, _wrap_login(shell), input_data=b"", timeout=3600)
        err_txt = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)
        if rc != 0 and "transaction_timeout" in err_txt:
            # pg_restore 不因单条 SQL 错误中断，数据已完整导入；仅当所有
            # 错误都是这个跨版本 GUC 时判兼容成功，其它错误照常失败。
            err_lines = [ln for ln in err_txt.splitlines()
                         if "ERROR:" in ln or "error:" in ln]
            if err_lines and all("transaction_timeout" in ln for ln in err_lines):
                rc, err = 0, ""
        if rc != 0:
            raise RuntimeError(f"远程恢复失败(rc={rc}): {err[:600]}")
        return
    else:
        tool = query_bin_probe or _pg_family_resolve_query_bin(client, cfg)
        if not tool:
            raise RuntimeError(
                f"远端主机未找到 SQL 客户端（{'/'.join(cfg['query_candidates'])}），无法恢复。")
    if db_type == "kingbase":
        # 金仓 ksql 对 stdin 的 COPY FROM stdin 有内部 \copy 数据大小上限
        # （实测 KB 级即报 "The data file size exceeds the limit for \copy
        # command processing"，数据被静默丢弃且 rc=0 假成功）——必须把 dump
        # 落远端文件后 -f 灌入，绕开该限制
        _rstage2, _rwarn2 = prepare_stage(
            client, task, kind="%s_restore" % db_type,
            label="%s 恢复暂存" % db_type, need_bytes=len(dump_bytes or b""),
            log=logging.getLogger(__name__).warning)
        tmp_sql = "%s/bp_rst_%d.sql" % (
            _rstage2.rstrip("/"), int(time.time() * 1000) % 100000000)
        sftp = client.open_sftp()
        try:
            with tempfile.NamedTemporaryFile(suffix=".sql", delete=False) as tf:
                tf.write(dump_bytes)
                local_tmp = tf.name
            try:
                sftp.put(local_tmp, tmp_sql)
            finally:
                try:
                    os.unlink(local_tmp)
                except OSError:
                    pass
        finally:
            try:
                sftp.close()
            except Exception:
                pass
        shell = (
            f"set -o pipefail; {env} "
            f"{tool} -h 127.0.0.1 -p {port} -U {shlex.quote(user)}{wpass} "
            f"-d {shlex.quote(db_name)} -f {shlex.quote(tmp_sql)}; "
            f"rc=$?; rm -f {shlex.quote(tmp_sql)}; exit $rc"
        )
        wrapped = _wrap_login(shell)
        _out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=3600)
        otext = _out.decode("utf-8", "replace") if isinstance(_out, bytes) else str(_out)
        if rc != 0:
            raise RuntimeError(f"远程恢复失败(rc={rc}): {err[:600]}")
        # ksql 无 ON_ERROR_STOP 时 SQL 错误不改变 rc：显式检查 COPY 之外的关键错误
        errors = [ln for ln in otext.splitlines()
                  if ln.strip().startswith("ERROR:") and "already exists" not in ln]
        if errors:
            raise RuntimeError(
                "远程恢复 SQL 错误（{0} 条）: {1}".format(len(errors), errors[:5]))
        return

    shell = (
        f"set -o pipefail; {env} "
        f"{tool} -v ON_ERROR_STOP=1 -h 127.0.0.1 -p {port} "
        f"-U {shlex.quote(user)}{wpass} -d {shlex.quote(db_name)}"
    )
    wrapped = _wrap_login(shell)
    _out, err, rc = _ssh_exec_pipe(
        client, wrapped, input_data=dump_bytes, timeout=3600)
    otext = _out.decode("utf-8", "replace") if isinstance(_out, bytes) else str(_out)
    if rc != 0:
        raise RuntimeError(f"远程恢复失败(rc={rc}): {err[:600]}")
    # ON_ERROR_STOP 兜底（老版本 psql/gsql 可能不识别该选项时 rc 仍可能为 0）
    errors = [ln for ln in otext.splitlines()
              if ln.strip().startswith(("ERROR:", "错误:"))
              and "already exists" not in ln and "已存在" not in ln]
    if errors:
        raise RuntimeError(
            "远程恢复 SQL 错误（{0} 条）: {1}".format(len(errors), errors[:5]))


def _pg_family_tar_restore_script(cfg: dict, restore_bin: str, query_bin: str,
                                  pkg_path: str, user: str, pw: str, port: int,
                                  stage_dir: str = "") -> str:
    """构造全实例 tar 包恢复脚本：globals + 逐库（缺失自动建库，-c 清理覆盖）。

    ``stage_dir``：解包工作目录（默认回退 /tmp）。磁盘小的客户端上 /tmp 常是
    tmpfs 或根分区，GB 级全实例包解开会直接撑爆，因此由调用方传任务暂存目录。
    """
    env = _pg_family_env_exports(cfg, pw, bin_path=restore_bin)
    # 系统目录表候选探测（V8=sys_database / V9R1=pg_database）
    catalogs = cfg.get("catalog_candidates") or (cfg["catalog_table"],)
    maints = " ".join(cfg["maint_candidates"])
    # 兜底不再写死 /tmp（同 _mysql_full_instance_script）：GB 级全实例包解在
    # tmpfs 上会直接吃内存，宁可走 config.BACKUP_REMOTE_STAGE。
    work_tmpl = (f"{stage_dir.rstrip('/')}/bp_restore.XXXXXX" if stage_dir
                 else f"{_remote_stage_dir().rstrip('/')}/bp_restore.XXXXXX")
    return "\n".join([
        "set -eu",
        env,
        f"RESTORE_BIN={shlex.quote(restore_bin)}",
        f"QUERY_BIN={shlex.quote(query_bin)}",
        f"PKG={shlex.quote(pkg_path)}",
        f"PORT={int(port)}",
        f"USERQ={shlex.quote(user)}",
        # openGauss：-W 密码参数
        f"WARG={shlex.quote(_pg_w_pass(cfg, pw).strip())}",
        # openGauss：-W 密码参数（sha256 认证不读 PGPASSWORD）
        f"WORK=$(mktemp -d {shlex.quote(work_tmpl)})",
        "trap 'rm -rf \"$WORK\" \"$PKG\"' EXIT",
        'tar -xzf "$PKG" -C "$WORK"',
        # pg_restore/sys_restore 低版本可能无 --if-exists，探测后再用
        'IFEX=""',
        'if "$RESTORE_BIN" --help 2>&1 | grep -q -- "--if-exists"; then IFEX="--if-exists"; fi',
        f'CATALOGS="{(" ".join(catalogs))}"',
        'MAINT=""',
        'DBS_EXIST=""',
        "for MDB in " + maints + "; do",
        '  for CAT in $CATALOGS; do',
        '    if DBS_EXIST=$("$QUERY_BIN" -h 127.0.0.1 -p $PORT -U "$USERQ" $WARG -d "$MDB" -t -A '
        '        -c "SELECT datname FROM $CAT WHERE NOT datistemplate" 2>/dev/null) '
        '&& [ -n "$DBS_EXIST" ]; then MAINT="$MDB"; break 2; fi',
        "  done",
        "done",
        '[ -n "${MAINT:-}" ] || { echo "cannot connect instance to restore" >&2; exit 51; }',
        # 全局对象（角色/表空间）：失败不阻塞（可能已存在）
        'if [ -s "$WORK/globals.sql" ]; then',
        '  "$QUERY_BIN" -h 127.0.0.1 -p $PORT -U "$USERQ" $WARG -d "$MAINT" '
        '-f "$WORK/globals.sql" >/dev/null 2>&1 \\',
        '    || echo "WARN: globals restore failed (may already exist)" >&2',
        "fi",
        'RESTORED=""',
        'for f in "$WORK"/dbs/*.dump; do',
        '  [ -e "$f" ] || continue',
        '  d=$(basename "$f" .dump)',
        '  if ! printf \'%s\\n\' "$DBS_EXIST" | grep -qxF "$d"; then',
        '    "$QUERY_BIN" -h 127.0.0.1 -p $PORT -U "$USERQ" $WARG -d "$MAINT" '
        '-c "CREATE DATABASE \\"$d\\"" >/dev/null 2>&1 || true',
        "  fi",
        '  "$RESTORE_BIN" -h 127.0.0.1 -p $PORT -U "$USERQ" $WARG --dbname "$d" '
        '--clean $IFEX "$f" || { echo "restore failed for db $d" >&2; exit 52; }',
        '  RESTORED="$RESTORED $d"',
        "done",
        'echo "restored:$RESTORED"',
    ])


def _remote_pg_family_restore_tar(task: dict, ssh_host: dict, db_type: str,
                                  dump_bytes: bytes) -> None:
    """全实例 tar 包恢复：SFTP 上传后在远端解包，逐库 restore（含建库/globals）。"""
    import tempfile
    from core.engines.file import _ssh_exec_pipe

    cfg = _PG_FAMILY_TOOLING[db_type]
    client = _connect(ssh_host)
    restore_tool = ""
    restore_bin = ""
    # 还原工具候选（sys_restore/gs_restore/pg_restore），逐个探测取第一个可用
    for _name in (cfg.get("restore_candidates") or ("pg_restore",)):
        restore_bin = _resolve_remote_bin(client, _name) or ""
        if restore_bin:
            restore_tool = _name
            break
    if not restore_bin:
        raise RuntimeError(
            f"远端主机未找到还原工具（{'/'.join(cfg.get('restore_candidates') or ('pg_restore',))}），"
            "无法执行全实例恢复。")
    query_bin = _pg_family_resolve_query_bin(client, cfg)
    if not query_bin:
        raise RuntimeError(
            f"远端主机未找到 SQL 客户端（{'/'.join(cfg['query_candidates'])}），"
            "无法执行全实例恢复。")

    user = task.get("username") or cfg["default_user"]
    pw = db.decrypt_secret(task.get("password") or "")
    port = int(task.get("port") or cfg["default_port"])

    # 远端临时包与解包工作目录都放任务暂存目录（/tmp 在小盘机上常是 tmpfs，
    # GB 级全实例包会直接吃满根分区/内存），推送前做空间预检。
    stage_dir, _stage_warn = prepare_stage(
        client, task, "pg_restore", label="PG 系全实例恢复包",
        need_bytes=int(len(dump_bytes or b"") * 2.2))
    if _stage_warn:
        logging.getLogger(__name__).warning("[remote_dump] %s", _stage_warn)
    # dump 字节流先落本地临时文件，再 SFTP 推送（tar 需远端随机访问，不能走 stdin）
    tmp = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
    try:
        tmp.write(dump_bytes)
        tmp.close()
        pkg_path = f"{stage_dir}/bp_restore_{os.getpid()}_{int(time.time())}.tar.gz"
        sftp = client.open_sftp()
        try:
            sftp.put(tmp.name, pkg_path)
        finally:
            sftp.close()
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass

    script = _pg_family_tar_restore_script(
        cfg, restore_bin, query_bin, pkg_path, user, pw, port, stage_dir=stage_dir)
    out, err, rc = _ssh_exec_pipe(client, _wrap_login(script), timeout=7200)
    otext = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)
    if rc != 0:
        raise RuntimeError(f"远程全实例恢复失败(rc={rc}): {err[:800]}")
    # 逐库失败不改变脚本 rc：必须显式检查 [FAIL] 标记，杜绝假成功
    fails = [ln.strip() for ln in otext.splitlines() if ln.strip().startswith("[FAIL]")]
    if fails:
        raise RuntimeError(
            "远程全实例恢复部分库失败（{0} 个）: {1} | 输出尾部: {2}".format(
                len(fails), " | ".join(fails[:8]), otext[-400:]))


def _looks_like_full_instance_tar(dump_bytes: bytes) -> bool:
    """识别 multi-db-tar 产物：gzip 魔数 + tar 内含 manifest.json。"""
    if dump_bytes[:2] != b"\x1f\x8b":
        return False
    try:
        import io as _io
        import tarfile
        with tarfile.open(fileobj=_io.BytesIO(dump_bytes), mode="r:gz") as tf:
            names = tf.getnames()
        return "manifest.json" in names
    except Exception:
        return False


def remote_db_restore(task: dict, ssh_host: dict, db_type: str,
                      dump_bytes: bytes, is_custom: bool = False,
                      target_db: str = "") -> None:
    """统一入口：将本地 dump 字节流经 SSH 灌入数据库服务器。

    自动识别 multi-db-tar（全实例逐库 tar.gz）产物并走整实例恢复分支。
    target_db: 指定恢复目标库名（单库 dump；空 = 任务原库）。
    """
    if db_type in ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb") and _looks_like_full_instance_tar(dump_bytes):
        _remote_pg_family_restore_tar(task, ssh_host, db_type, dump_bytes)
        return
    if db_type in ("mysql", "mariadb", "tidb", "oceanbase") and _looks_like_full_instance_tar(dump_bytes):
        _remote_mysql_restore_tar(task, ssh_host, dump_bytes)
        return
    if db_type in ("mysql", "mariadb", "tidb", "oceanbase"):
        _remote_mysql_restore(task, ssh_host, dump_bytes)
    elif db_type in ("postgresql", "kingbase", "opengauss", "panwei", "highgo", "uxdb"):
        _remote_pg_restore(task, ssh_host, dump_bytes, is_custom,
                           db_type=db_type, target_db=target_db)
    else:
        raise RuntimeError(f"不支持的远程恢复类型: {db_type}")
