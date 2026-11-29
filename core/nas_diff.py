# -*- coding: utf-8 -*-
"""专业 NAS 阵列快照差量适配层（对标 PB 级方案 §2，当前只到「探测位」）。

背景
----
PB 级 NAS（数十亿小文件）如果靠 SSH `find+sha256sum` 全树遍历，一轮扫描就要
数小时甚至数天。方案的做法是调**阵列自身的快照差量 API**（NetApp SnapDiff v3 /
Isilon ChangelistCreate / 华为 Dorado diff_session）直接拿"变更文件列表"。

现状（必须如实说）
------------------
1. 阵列**连通性与认证探测**：已实现；
2. **通用快照目录差量**：已实现（``vendor="snapshot_dir"``）。对「快照能以只读
   目录形式访问」的场景（NetApp ``.snapshot``、群晖 ``#snapshot``、Isilon
   ``.snapshot``、任意 NFS/SMB 挂载）只读两棵树的大小+mtime 清单即可算出
   added/modified/deleted —— 不需要厂商私有 API，也不需要读文件内容；
3. 厂商私有 API（SnapDiff v3 / ChangelistCreate / diff_session）：**仍未实现**，
   必须真机联调；此时 ``list_snapshot_changes`` 会明确告知走哪条 API，绝不返回
   伪造的变更清单。
"""
import base64
import json
import socket
try:
    import ssl
except ImportError:
    ssl = None
import urllib.error
import urllib.request

_VENDORS = {
    "netapp": {
        "name": "NetApp ONTAP",
        "scheme": "https",
        "port": 443,
        "probe_path": "/api/storage/volumes?fields=name&max_records=1",
        "diff_api": "SnapDiff v3（RPC）/ REST /api/snapdiff",
        "note": "需开启 ONTAP REST 服务并授予只读 API 角色",
    },
    "isilon": {
        "name": "Dell PowerScale (Isilon)",
        "scheme": "https",
        "port": 8080,
        "probe_path": "/platform/1/protocols/nfs/exports?limit=1",
        "diff_api": "OneFS Platform API：ChangelistCreate + 分页拉取",
        "note": "需 OneFS 8.0+，账号具备 ISI_PRIV_SYNCIQ/快照读权限",
    },
    "dorado": {
        "name": "华为 OceanStor Dorado",
        "scheme": "https",
        "port": 8088,
        "probe_path": "/deviceManager/rest/",
        "diff_api": "deviceManager REST：diff_session（存储芯片加速输出差量）",
        "note": "需先用 /deviceManager/rest/{deviceId}/login 取 token",
    },
}


def vendors() -> dict:
    """支持的厂商与所需权限（给前端下拉/说明用）。"""
    out = {k: {kk: vv for kk, vv in v.items() if kk != "diff_impl"}
           for k, v in _VENDORS.items()}
    # 通用通道：不依赖厂商私有 API，任何「快照能以只读目录访问」的 NAS 都能用
    out[SNAPSHOT_DIR_VENDOR] = {
        "name": "通用快照目录（推荐先用这个）",
        "scheme": "ssh/local",
        "port": 22,
        "probe_path": "",
        "diff_api": "两棵快照目录的大小+mtime 清单 diff（无需厂商 API）",
        "note": ("快照根模板含 {snap}，如 /mnt/nas/.snapshot/{snap}；"
                 "NetApp=.snapshot / 群晖=#snapshot / Isilon=.snapshot / "
                 "NFS·SMB 挂载均可"),
        "diff_implemented": True,
    }
    return out


def _ssl_ctx(verify_tls: bool):
    if verify_tls:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE     # 内网自签证书场景（仅探测）
    return ctx


def _http_get(url: str, username: str = "", password: str = "",
              verify_tls: bool = False, timeout: int = 8,
              headers: dict = None):
    req = urllib.request.Request(url, method="GET")
    if username:
        token = base64.b64encode(
            ("%s:%s" % (username, password)).encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=_ssl_ctx(verify_tls)) as resp:
            body = resp.read(4096).decode("utf-8", "replace")
            return resp.status, body
    except urllib.error.HTTPError as e:
        try:
            body = e.read(2048).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        return e.code, body
    except socket.timeout:
        return -2, "连接超时（%ss）" % timeout
    except ssl.SSLError as e:
        return -3, "TLS 握手失败: %s" % str(e)[:160]
    except urllib.error.URLError as e:
        return -1, "连接失败: %s" % str(e.reason)[:160]
    except Exception as e:  # noqa: BLE001
        return -1, str(e)[:160]


def probe(vendor: str, host: str, port: int = None, username: str = "",
          password: str = "", verify_tls: bool = False, timeout: int = 8) -> dict:
    """探测阵列连通性与认证（不读取任何业务数据）。

    返回 ``{ok, status, auth_ok, reason, diff_api, note}``：
    - ``ok``：能连上并拿到 2xx；
    - ``auth_ok``：认证通过（401/403 说明地址通但账号权限不对——这对现场
      排障比"连不上"更有信息量）。
    """
    v = _VENDORS.get((vendor or "").lower())
    if not v:
        return {"ok": False, "status": -1,
                "reason": "不支持的阵列类型: %s（支持: %s）"
                          % (vendor, ", ".join(_VENDORS))}
    host = (host or "").strip()
    if not host:
        return {"ok": False, "status": -1, "reason": "阵列地址为空"}
    p = int(port or v["port"])
    url = "%s://%s:%d%s" % (v["scheme"], host, p, v["probe_path"])
    status, body = _http_get(url, username, password, verify_tls, timeout)
    auth_ok = status in (200, 201, 204)
    if status in (401, 403):
        reason = ("已连通但认证失败（HTTP %s）——请核对账号/密码与只读 API 权限"
                  % status)
    elif status in (200, 201, 204):
        reason = "连通且认证通过"
    elif status == -3:
        reason = body
    else:
        reason = "%s（HTTP %s）：%s" % (v["name"], status, str(body)[:120])
    return {
        "ok": auth_ok,
        "status": status,
        "auth_ok": auth_ok,
        "endpoint": url,
        "vendor": v["name"],
        "reason": reason,
        "diff_api": v["diff_api"],
        "note": v["note"],
        "body_head": str(body)[:200],
        "diff_implemented": False,
        "capability": ("仅探测：变更清单（snapshot diff）需拿到真机后按 %s 对接"
                       % v["diff_api"]),
    }


def list_snapshot_changes(vendor: str, *args, **kwargs):
    """获取快照间的变更文件列表。

    * ``vendor="snapshot_dir"``：走**通用快照目录清单 diff**（已实现，参数见
      :func:`list_snapshot_changes_by_dir`）；
    * 其余厂商：需要各自私有 API，仍抛 ``NotImplementedError`` 并说明是哪条
      API（绝不用伪造清单冒充）。
    """
    v_key = (vendor or "").strip().lower()
    if v_key in (SNAPSHOT_DIR_VENDOR, "generic", "dir"):
        return list_snapshot_changes_by_dir(
            kwargs.get("host", ""), kwargs.get("snapshot_root_tpl", ""),
            kwargs.get("snap_a", ""), kwargs.get("snap_b", ""),
            sub_path=kwargs.get("sub_path", ""),
            limit=int(kwargs.get("limit") or 2000000),
            timeout=int(kwargs.get("timeout") or 1800))
    return _list_snapshot_changes_vendor(v_key, *args, **kwargs)


def _list_snapshot_changes_vendor(vendor: str, *args, **kwargs):
    """获取快照间的变更文件列表（**尚未实现**）。

    拿到真机后在此实现对应厂商的差量 API，并保持返回结构一致：
    ``{"added": [...], "modified": [...], "deleted": [...]}``
    （相对路径，供文件备份按增量拉取）。
    """
    v = _VENDORS.get((vendor or "").lower())
    if not v:
        raise ValueError("不支持的阵列类型: %s" % vendor)
    raise NotImplementedError(
        "NAS 快照差量尚未实现：需要在真机环境对接 %s（%s）。"
        "当前可用的替代方案是 SSH 只读指纹清单（find+sha256sum+stat）"
        "配合文件级源端去重。" % (v["diff_api"], v["name"]))


# --------------------------------------------------------------------------- #
# 通用快照目录差量（snapshot_dir）
#
# 典型快照可见路径：
#   NetApp ONTAP  : /vol/<卷>/.snapshot/<snapname>[/子目录]
#   群晖 DSM      : /volume1/#snapshot/<snapname>[/子目录]（需 admin）
#   Dell Isilon   : /ifs/<路径>/.snapshot/<snapname>[/子目录]
#   NFS/SMB 挂载  : /mnt/nas/.snapshot/<snapname>[/子目录]
# --------------------------------------------------------------------------- #
SNAPSHOT_DIR_VENDOR = "snapshot_dir"

#: 单次 find 的清单行格式：相对路径 	 大小 	 mtime(秒)
_FIND_TPL = ("cd {root} 2>/dev/null || exit 3; "
             "find . -type f -printf '%P\\t%s\\t%T@\\n' 2>/dev/null "
             "| head -n {limit}")


def _parse_find(out: str) -> dict:
    """把 find 输出解析成 ``{relpath: (size, mtime)}``。"""
    items = {}
    for line in (out or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        rel, size, mtime = parts[0], parts[1], parts[2]
        if not rel:
            continue
        try:
            size_i = int(float(size))
        except (TypeError, ValueError):
            size_i = 0
        try:
            mtime_f = float(mtime)
        except (TypeError, ValueError):
            mtime_f = 0.0
        items[rel] = (size_i, mtime_f)
    return items


def _local_scan(root: str, limit: int) -> dict:
    import os
    items = {}
    root = os.path.abspath(os.path.expanduser(root))
    if not os.path.isdir(root):
        raise ValueError("快照目录不存在: %s" % root)
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            try:
                st = os.stat(full)
            except OSError:
                continue
            items[rel] = (int(st.st_size), float(st.st_mtime))
            if len(items) >= limit:
                return items
    return items


def _remote_scan(host: str, root: str, limit: int, timeout: int = 1800) -> dict:
    """在远端主机上跑一次 find，拿相对路径/大小/mtime 清单。"""
    import shlex

    from core.engines.file import _get_ssh_client, _ssh_exec_pipe

    if not host:
        raise ValueError("缺少 SSH 主机（host 形如 root@1.2.3.4:22）")
    # 注意：_get_ssh_client 接受 host_key 字符串并自带连接池；
    # remote_dump._connect 要的是 ssh_host dict（传字符串会 AttributeError）。
    client = _get_ssh_client(host)
    try:
        cmd = _FIND_TPL.format(root=shlex.quote(root), limit=int(limit))
        out, err, rc = _ssh_exec_pipe(client, cmd, timeout=timeout)
        text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)
        if rc not in (0, None):
            msg = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)
            if rc == 3:
                raise ValueError("远端快照目录不存在: %s" % root)
            raise RuntimeError("扫描快照目录失败（rc=%s）：%s"
                               % (rc, (msg or text)[:200]))
        return _parse_find(text)
    finally:
        try:
            client.close()
        except Exception:      # noqa: BLE001
            pass


def diff_manifests(a: dict, b: dict) -> dict:
    """两个清单求差：a=旧快照，b=新快照（返回相对路径列表，稳定排序）。"""
    added = sorted(set(b) - set(a))
    deleted = sorted(set(a) - set(b))
    modified = []
    for rel in sorted(set(a) & set(b)):
        sa, ma = a[rel]
        sb, mb = b[rel]
        # 大小变了 → 必变；大小相同但 mtime 变了 → 视为修改（内容可能改）
        if sb != sa or abs(mb - ma) > 0.001:
            modified.append(rel)
    return {"added": added, "modified": modified, "deleted": deleted,
            "counts": {"added": len(added), "modified": len(modified),
                       "deleted": len(deleted),
                       "unchanged": len(set(a) & set(b)) - len(modified)}}


def list_snapshot_changes_by_dir(host: str, snapshot_root_tpl: str,
                                 snap_a: str, snap_b: str,
                                 sub_path: str = "", limit: int = 2000000,
                                 timeout: int = 1800) -> dict:
    """通用快照差量：比较两个快照目录树，返回变更文件清单。

    Args:
        host: SSH 主机（``user@ip:port``）；留空表示**平台本机路径**。
        snapshot_root_tpl: 快照根模板，含 ``{snap}`` 占位，
            如 ``/mnt/nas/.snapshot/{snap}``。
        snap_a / snap_b: 旧 / 新 快照名（对应模板里的 ``{snap}``）。
        sub_path: 可选子目录（相对快照根），只比较该子树。
        limit: 清单条数上限（防止超大目录撑爆内存，默认 200 万）。

    Returns:
        ``{"added": [...], "modified": [...], "deleted": [...], "counts": {...},
           "method": "snapshot_dir", "scanned": {...}, "note": "..."}``
    """
    tpl = (snapshot_root_tpl or "").strip()
    if "{snap}" not in tpl:
        raise ValueError("snapshot_root_tpl 必须包含 {snap} 占位，"
                         "例如 /mnt/nas/.snapshot/{snap}")
    if not snap_a or not snap_b:
        raise ValueError("snap_a / snap_b 必填（旧 / 新 快照名）")
    sub = (sub_path or "").strip().strip("/")

    def _root(snap: str) -> str:
        base = tpl.replace("{snap}", snap).rstrip("/")
        return (base + "/" + sub) if sub else base

    ra, rb = _root(snap_a), _root(snap_b)
    scan = _remote_scan if (host or "").strip() else \
        (lambda h, root, lim, timeout=1800: _local_scan(root, lim))
    a = scan(host, ra, limit, timeout)
    b = scan(host, rb, limit, timeout)
    res = diff_manifests(a, b)
    res.update({
        "method": "snapshot_dir",
        "vendor": SNAPSHOT_DIR_VENDOR,
        "roots": {"a": ra, "b": rb},
        "scanned": {"a": len(a), "b": len(b),
                    "truncated": len(a) >= limit or len(b) >= limit},
        "note": ("按快照目录的大小+mtime 清单比对（只读元数据，不读文件内容）；"
                 "同一大小且 mtime 未变的文件视为未修改"),
    })
    return res
