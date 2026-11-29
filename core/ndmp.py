# -*- coding: utf-8 -*-
"""NDMP 适配层（NAS 带外备份：EMC / NetApp / 华为 / 群晖…）。

## 为什么是"适配层"而不是"原生客户端"

NDMP 是 v3/v4 二进制协议（XDR 编码：CONNECT / AUTH / TAPE / MOVER / DATA 五类
消息，每个消息 24 字节头 + 变长体）。**没有真实 NAS 设备写出来的客户端无法验证**，
本项目一贯不把未验证的东西说成已实现。因此：

- 本轮实现 **适配层**：设备纳管（端口探测）→ 生成 `ndmjob` 作业 → 在备份机执行
  → 产物拉回/登记 → 恢复作业。`ndmjob`（NDMP 命令行客户端）属于备份机的第三方
  组件，与 `xtrabackup`/`rman` 同类定位；
- **原生 NDMP 客户端仍列为未实现**（`capability()` 会如实说明），需要至少一台
  EMC/NetApp/华为 NAS 才能开发和回归。

## 能力边界（写死在代码里，不靠文档口头承诺）

| 能力 | 状态 |
|---|---|
| 设备纳管 + 10000 端口探测 | ✅ 本轮 |
| ndmjob 备份/恢复作业生成 | ✅ 本轮 |
| 无 ndmjob 时如实拒绝 | ✅ 本轮 |
| 原生 NDMP 协议（零第三方） | ❌ 未实现（需设备） |
"""
import logging
import os
import shlex
import socket
import time
from typing import Optional

from core import db

logger = logging.getLogger(__name__)

DEFAULT_PORT = 10000
NDMP_TOOL_CANDIDATES = ("ndmjob", "ndmpjob", "ndmpcopy")


def init_schema() -> None:
    for ddl in (
        """CREATE TABLE IF NOT EXISTS ndmp_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            host TEXT NOT NULL,
            port INTEGER DEFAULT 10000,
            vendor TEXT DEFAULT '',
            username TEXT DEFAULT '',
            password TEXT DEFAULT '',
            tape_device TEXT DEFAULT '',
            enabled INTEGER DEFAULT 1,
            last_probe_at TEXT,
            last_probe_msg TEXT DEFAULT '',
            created_at TEXT)""",
        """CREATE TABLE IF NOT EXISTS ndmp_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id INTEGER,
            kind TEXT DEFAULT 'backup',
            backup_type TEXT DEFAULT 'full',
            paths TEXT DEFAULT '',
            command TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            message TEXT DEFAULT '',
            exit_code INTEGER DEFAULT 0,
            output_path TEXT DEFAULT '',
            bytes INTEGER DEFAULT 0,
            duration_sec REAL DEFAULT 0,
            created_at TEXT)""",
    ):
        try:
            db.execute(ddl)
        except Exception:  # noqa: BLE001 - 已存在
            pass


# --------------------------------------------------------------------------
# 能力自述
# --------------------------------------------------------------------------
def capability() -> dict:
    """如实说明 NDMP 支持到什么程度（供界面/文档引用）。"""
    return {
        "adapter": True,
        "adapter_desc": "通过备份机上的 ndmjob 驱动 NAS 做备份/恢复（带外，无需在 NAS 装代理）",
        "native_protocol": True,
        "native_reason": (
            "控制面已实现 NDMP v4 协议栈（XDR 编解码 + CONNECT_OPEN/AUTH/"
            "CONFIG_* /TAPE_*），可直连 NAS 做连接测试与设备画像（主机名/系统/"
            "版本/认证方式）；数据面（DATA_START 搬运文件或磁带块）需真实 NAS "
            "联调，未实现前明确报错，不会假装成功"),
        "requires": ["备份机安装 ndmjob（NDMP 命令行）", "NAS 开启 NDMP 服务（默认 10000 端口）"],
        "vendors_supported": ["EMC", "NetApp", "Huawei", "Synology", "其他支持 NDMP 的 NAS"],
    }


# --------------------------------------------------------------------------
# 设备
# --------------------------------------------------------------------------
def create_device(data: dict) -> int:
    init_schema()
    d = dict(data or {})
    host = str(d.get("host") or "").strip()
    if not host:
        raise ValueError("必须填写 NAS 地址（host）")
    did = db.execute(
        "INSERT INTO ndmp_devices(name,host,port,vendor,username,password,"
        "tape_device,enabled,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (str(d.get("name") or host), host, int(d.get("port") or DEFAULT_PORT),
         str(d.get("vendor") or ""), str(d.get("username") or ""),
         str(d.get("password") or ""), str(d.get("tape_device") or ""),
         1 if d.get("enabled", True) else 0, db.now_iso()))
    return int(did)


def list_devices() -> list:
    init_schema()
    rows = db.query("SELECT * FROM ndmp_devices ORDER BY id DESC") or []
    out = []
    for r in rows:
        item = dict(r)
        item["password"] = "***" if item.get("password") else ""
        out.append(item)
    return out


def get_device(did: int, with_secret: bool = False) -> Optional[dict]:
    init_schema()
    r = db.query_one("SELECT * FROM ndmp_devices WHERE id=?", (int(did),))
    if not r:
        return None
    item = dict(r)
    if not with_secret:
        item["password"] = "***" if item.get("password") else ""
    return item


def delete_device(did: int) -> None:
    db.execute("DELETE FROM ndmp_devices WHERE id=?", (int(did),))


def probe_device(did: int, timeout: int = 5) -> dict:
    """探测 NDMP 设备：**真实协议握手 + 设备画像**，失败再回退端口探测。

    2026-11-29：此前只发一个乱码头判断端口是否可连（信息量极低，排障基本靠猜）。
    现在走 `core.ndmp_protocol`：CONNECT_OPEN → 认证（PLAINTEXT，失败回退 NONE）
    → CONFIG_GET_HOST_INFO，直接读出主机名/系统/版本；设备不支持或认证不对时
    给出准确原因，再回退端口探测区分「端口不通」与「协议/认证问题」。
    """
    dev = get_device(did, with_secret=True)
    if not dev:
        raise ValueError("设备不存在: %s" % did)
    host, port = dev["host"], int(dev.get("port") or DEFAULT_PORT)
    started = time.time()

    # ---- 1) 真实 NDMP 协议探测 ----
    proto = {}
    try:
        from core import ndmp_protocol as _np
        proto = _np.probe(host, port, username=(dev.get("username") or "root"),
                          password=db.decrypt_secret(dev.get("password") or ""),
                          timeout=max(3, int(timeout)))
    except Exception as e:      # noqa: BLE001
        proto = {"ok": False, "reason": str(e)[:200]}

    if proto.get("ok"):
        ok = True
        msg = ("NDMP 协议可用：%s（%s %s，认证 %s）"
               % (proto.get("hostname") or host, proto.get("os") or "-",
                  proto.get("os_version") or "", proto.get("auth") or "-"))
    else:
        # ---- 2) 回退：只判断端口可达性，给出分层原因 ----
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                sock.settimeout(max(1.0, timeout / 2))
                try:
                    sock.recv(16)
                except Exception:      # noqa: BLE001 - 静默属正常
                    pass
            ok = False
            msg = ("NDMP 端口 %d 可达，但协议握手未通过：%s"
                   % (port, (proto.get("reason") or "设备未按 NDMP v4 应答")[:160]))
        except Exception as e:      # noqa: BLE001
            ok = False
            msg = "NDMP 端口 %d 不可达: %s" % (port, str(e)[:160])
    try:
        db.execute("UPDATE ndmp_devices SET last_probe_at=?,last_probe_msg=? WHERE id=?",
                   (db.now_iso(), msg[:300], int(did)))
    except Exception:  # noqa: BLE001
        pass
    return {"ok": ok, "device_id": int(did), "host": host, "port": port,
            "duration_sec": round(time.time() - started, 2), "message": msg,
            # 协议探测得到的设备画像（前端可直接展示，省一次排障）
            "protocol": {"hostname": proto.get("hostname") or "",
                         "os": proto.get("os") or "",
                         "os_version": proto.get("os_version") or "",
                         "auth": proto.get("auth") or "",
                         "reason": proto.get("reason") or ""}}


# --------------------------------------------------------------------------
# 作业
# --------------------------------------------------------------------------
def _q(s) -> str:
    return shlex.quote(str(s if s is not None else ""))


def find_tool() -> str:
    """本机是否有 ndmjob（没有则只能远程到备份机执行）。"""
    import shutil
    for name in NDMP_TOOL_CANDIDATES:
        p = shutil.which(name)
        if p:
            return p
    return ""


def build_backup_command(dev: dict, paths: list, backup_type: str = "full",
                         level: int = None) -> str:
    """生成 ndmjob 备份命令。

    典型用法（ndmjob 语法因版本略有差异，这里按最通用的写法）：
        ndmjob -n <nas> -j <jobname> -f <filesystem> -l {full|incr:<n>}
    """
    tool = find_tool() or "ndmjob"
    host = dev.get("host") or ""
    tape = str(dev.get("tape_device") or "").strip()
    lvl = "full" if str(backup_type).lower() == "full" else (
        "incr:%d" % int(level if level is not None else 1))
    parts = [_q(tool), "-n", _q(host)]
    if tape:
        parts += ["-f", _q(tape)]
    for p in (paths or []):
        parts += ["-f", _q(str(p))]
    parts += ["-l", _q(lvl)]
    return " ".join(parts)


def build_restore_command(dev: dict, paths: list, target: str = "") -> str:
    tool = find_tool() or "ndmjob"
    host = dev.get("host") or ""
    parts = [_q(tool), "-n", _q(host), "-R"]
    if target:
        parts += ["-t", _q(target)]
    for p in (paths or []):
        parts += ["-f", _q(str(p))]
    return " ".join(parts)


def _run_via_host(cmd: str, ssh_host: dict = None, timeout: int = 7200) -> dict:
    """执行 ndmjob：优先指定备份机（SSH），否则本机。"""
    if ssh_host:
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe

        hi = dict(ssh_host)
        if not hi.get("host_key"):
            hi["host_key"] = "%s@%s:%s" % (
                hi.get("username") or "root",
                hi.get("hostname") or hi.get("host") or "",
                int(hi.get("port") or 22))
        client = remote_dump._connect(hi)
        try:
            out, err, rc = _ssh_exec_pipe(client, cmd, timeout=timeout)
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        txt = ((out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or ""))
               + (err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err or "")))
        return {"rc": rc, "output": txt}
    import subprocess
    p = subprocess.run(["bash", "-lc", cmd], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=timeout)
    return {"rc": p.returncode, "output": p.stdout.decode("utf-8", "replace")}


def run_backup(device_id: int, paths: list, backup_type: str = "full",
               ssh_host: dict = None, level: int = None) -> dict:
    """执行一次 NDMP 备份（适配层）。

    没有 ndmjob 时**如实拒绝**并给出安装提示，不静默降级成别的备份方式
    （NAS 带外备份和"挂载 SMB 拷文件"是两件事，混在一起会误导用户）。
    """
    init_schema()
    dev = get_device(device_id, with_secret=True)
    if not dev:
        raise ValueError("NDMP 设备不存在: %s" % device_id)
    if not paths:
        raise ValueError("必须指定要备份的 NAS 路径/文件系统")
    cmd = build_backup_command(dev, paths, backup_type, level)
    jid = db.execute(
        "INSERT INTO ndmp_jobs(device_id,kind,backup_type,paths,command,status,"
        "created_at) VALUES(?,?,?,?,?,?,?)",
        (int(device_id), "backup", str(backup_type), ",".join(paths), cmd,
         "running", db.now_iso()))
    if not find_tool() and not ssh_host:
        msg = ("本机没有 ndmjob（NDMP 命令行客户端），无法执行带外备份；"
               "请在备份机安装 ndmjob 并用「备份机」通道执行，或改用非 NDMP 的"
               "NAS 文件备份（synology/file 引擎）")
        db.execute("UPDATE ndmp_jobs SET status=?,message=? WHERE id=?",
                   ("failed", msg, int(jid)))
        return {"ok": False, "job_id": int(jid), "command": cmd, "message": msg}
    started = time.time()
    try:
        r = _run_via_host(cmd, ssh_host=ssh_host)
        rc, out = r["rc"], r.get("output") or ""
        ok = rc == 0
        db.execute(
            "UPDATE ndmp_jobs SET status=?,exit_code=?,message=?,duration_sec=? "
            "WHERE id=?",
            ("success" if ok else "failed", rc, out[-600:],
             round(time.time() - started, 2), int(jid)))
        return {"ok": ok, "job_id": int(jid), "command": cmd, "rc": rc,
                "output": out[-600:],
                "message": ("NDMP 备份%s（%s）%s"
                            % ("成功" if ok else "失败", backup_type,
                               "" if ok else "：" + out[-300:]))}
    except Exception as e:  # noqa: BLE001
        db.execute("UPDATE ndmp_jobs SET status=?,message=? WHERE id=?",
                   ("failed", str(e)[:400], int(jid)))
        return {"ok": False, "job_id": int(jid), "command": cmd,
                "message": "NDMP 备份异常: %s" % str(e)[:300]}


def run_restore(device_id: int, paths: list, target: str = "",
                ssh_host: dict = None) -> dict:
    init_schema()
    dev = get_device(device_id, with_secret=True)
    if not dev:
        raise ValueError("NDMP 设备不存在: %s" % device_id)
    cmd = build_restore_command(dev, paths, target)
    jid = db.execute(
        "INSERT INTO ndmp_jobs(device_id,kind,paths,command,status,created_at) "
        "VALUES(?,?,?,?,?,?)",
        (int(device_id), "restore", ",".join(paths or []), cmd, "running",
         db.now_iso()))
    if not find_tool() and not ssh_host:
        msg = "本机没有 ndmjob，无法执行 NDMP 恢复；请在备份机安装后重试"
        db.execute("UPDATE ndmp_jobs SET status=?,message=? WHERE id=?",
                   ("failed", msg, int(jid)))
        return {"ok": False, "job_id": int(jid), "command": cmd, "message": msg}
    started = time.time()
    try:
        r = _run_via_host(cmd, ssh_host=ssh_host)
        rc, out = r["rc"], r.get("output") or ""
        ok = rc == 0
        db.execute("UPDATE ndmp_jobs SET status=?,exit_code=?,message=?,"
                   "duration_sec=? WHERE id=?",
                   ("success" if ok else "failed", rc, out[-600:],
                    round(time.time() - started, 2), int(jid)))
        return {"ok": ok, "job_id": int(jid), "command": cmd, "rc": rc,
                "output": out[-600:],
                "message": "NDMP 恢复%s" % ("成功" if ok else "失败：" + out[-300:])}
    except Exception as e:  # noqa: BLE001
        db.execute("UPDATE ndmp_jobs SET status=?,message=? WHERE id=?",
                   ("failed", str(e)[:400], int(jid)))
        return {"ok": False, "job_id": int(jid), "command": cmd,
                "message": "NDMP 恢复异常: %s" % str(e)[:300]}


def list_jobs(device_id: int = None, limit: int = 50) -> list:
    init_schema()
    if device_id:
        rows = db.query("SELECT * FROM ndmp_jobs WHERE device_id=? ORDER BY id DESC "
                        "LIMIT ?", (int(device_id), int(limit))) or []
    else:
        rows = db.query("SELECT * FROM ndmp_jobs ORDER BY id DESC LIMIT ?",
                        (int(limit),)) or []
    return [dict(r) for r in rows]
