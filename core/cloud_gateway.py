# -*- coding: utf-8 -*-
"""云网关：把本地备份数据推送到云端对象存储（D2C 系列）。

对标鼎甲「云网关：通过 D2C / D2D2C / D2T2C / D2C2C 等多种方式，把本地备份数据
保存到云端的对象存储（AWS/阿里/百度/华为…），减少本地存储建设成本，实现云端
与本地多地保护」。

四种模式的语义（平台侧只关心"从哪里来、到哪里去"，中间的 D/T 是路径差异）：
- ``D2C``   本地（Direct）→ 云：平台直接把产物上传到云；
- ``D2D2C`` 本地 → 备份服务器（Disk）→ 云：先在本地留一份，再异步上云；
- ``D2T2C`` 本地 → 磁带（Tape）→ 云：磁带副本 + 云端副本并存（磁带由外部系统管）；
- ``D2C2C`` 云 → 云：从一个云桶复制到另一个云桶（跨云容灾）。

实现要点：
- 复用平台已有的 S3 兼容客户端（`core.objectstore.client`）+ 16 家 provider 模板，
  不另写一套协议；
- 每次上传都**记录副本**（object_key / size / sha256 / 耗时 / 状态），
  可随时 `verify_copy` 回查云端大小与摘要是否一致；
- 支持 `keep_local`：D2C 场景可只保留云端副本（省本地空间），但**默认保留**
  （删本地是不可逆动作，必须显式选择）。
"""
import json
import logging
import os
import time
from typing import Optional

from core import db

logger = logging.getLogger(__name__)

MODE_D2C = "d2c"
MODE_D2D2C = "d2d2c"
MODE_D2T2C = "d2t2c"
MODE_D2C2C = "d2c2c"
MODES = (MODE_D2C, MODE_D2D2C, MODE_D2T2C, MODE_D2C2C)
MODE_LABELS = {
    MODE_D2C: "D2C（本地直传云）",
    MODE_D2D2C: "D2D2C（本地→备份服务器→云）",
    MODE_D2T2C: "D2T2C（本地→磁带→云）",
    MODE_D2C2C: "D2C2C（云→云）",
}


def init_schema() -> None:
    """建表（幂等）。"""
    for ddl in (
        """CREATE TABLE IF NOT EXISTS cloud_gateway_policies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            mode TEXT DEFAULT 'd2c',
            provider TEXT DEFAULT 's3',
            endpoint TEXT DEFAULT '',
            region TEXT DEFAULT '',
            bucket TEXT DEFAULT '',
            prefix TEXT DEFAULT '',
            access_key TEXT DEFAULT '',
            secret_key TEXT DEFAULT '',
            enabled INTEGER DEFAULT 1,
            keep_local INTEGER DEFAULT 1,
            bandwidth_kbps INTEGER DEFAULT 0,
            created_at TEXT)""",
        """CREATE TABLE IF NOT EXISTS cloud_gateway_copies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id INTEGER,
            task_id INTEGER,
            policy_id INTEGER,
            object_key TEXT,
            size_bytes INTEGER DEFAULT 0,
            sha256 TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            message TEXT DEFAULT '',
            duration_sec REAL DEFAULT 0,
            created_at TEXT,
            verified_at TEXT,
            verify_result TEXT DEFAULT '')""",
    ):
        try:
            db.execute(ddl)
        except Exception:  # noqa: BLE001 - 已存在/后端差异
            pass


# --------------------------------------------------------------------------
# 策略
# --------------------------------------------------------------------------
def create_policy(data: dict) -> int:
    init_schema()
    d = dict(data or {})
    mode = str(d.get("mode") or MODE_D2C).strip().lower()
    if mode not in MODES:
        raise ValueError("模式必须是 %s 之一" % "/".join(MODES))
    if not str(d.get("bucket") or "").strip():
        raise ValueError("必须指定云端桶（bucket）")
    if not str(d.get("endpoint") or "").strip():
        raise ValueError("必须指定云端 Endpoint")
    pid = db.execute(
        "INSERT INTO cloud_gateway_policies(name,mode,provider,endpoint,region,"
        "bucket,prefix,access_key,secret_key,enabled,keep_local,bandwidth_kbps,"
        "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (str(d.get("name") or ("云网关-%s" % mode)), mode,
         str(d.get("provider") or "s3"), str(d.get("endpoint") or ""),
         str(d.get("region") or ""), str(d.get("bucket") or ""),
         str(d.get("prefix") or "").strip("/"),
         str(d.get("access_key") or ""), str(d.get("secret_key") or ""),
         1 if d.get("enabled", True) else 0,
         1 if d.get("keep_local", True) else 0,
         int(d.get("bandwidth_kbps") or 0), db.now_iso()))
    return int(pid)


def list_policies() -> list:
    init_schema()
    rows = db.query("SELECT * FROM cloud_gateway_policies ORDER BY id DESC") or []
    out = []
    for r in rows:
        item = dict(r)
        item["secret_key"] = "***" if item.get("secret_key") else ""
        item["mode_label"] = MODE_LABELS.get(item.get("mode") or "", item.get("mode"))
        out.append(item)
    return out


def get_policy(pid: int, with_secret: bool = False) -> Optional[dict]:
    init_schema()
    r = db.query_one("SELECT * FROM cloud_gateway_policies WHERE id=?", (int(pid),))
    if not r:
        return None
    item = dict(r)
    if not with_secret:
        item["secret_key"] = "***" if item.get("secret_key") else ""
    item["mode_label"] = MODE_LABELS.get(item.get("mode") or "", item.get("mode"))
    return item


def delete_policy(pid: int) -> None:
    db.execute("DELETE FROM cloud_gateway_policies WHERE id=?", (int(pid),))


# --------------------------------------------------------------------------
# 客户端
# --------------------------------------------------------------------------
def _client(policy: dict):
    from core.objectstore.client import ObjectStoreClient

    mode = str(policy.get("mode") or MODE_D2C)
    if mode == MODE_D2C2C:
        # 云→云：源桶在 extension 里（source_bucket/source_endpoint…）
        src = json.loads(policy.get("extension") or "{}") if policy.get("extension") else {}
        return ObjectStoreClient(
            endpoint=src.get("endpoint") or "",
            access_key=src.get("access_key") or "",
            secret_key=src.get("secret_key") or "",
            region=src.get("region") or "us-east-1",
            provider=src.get("provider") or "s3") if src else None
    return ObjectStoreClient(
        endpoint=policy.get("endpoint") or "",
        access_key=policy.get("access_key") or "",
        secret_key=policy.get("secret_key") or "",
        region=policy.get("region") or "us-east-1",
        provider=policy.get("provider") or "s3")


def test_policy(pid: int) -> dict:
    """连通性测试（不传数据）。"""
    pol = get_policy(pid, with_secret=True)
    if not pol:
        raise ValueError("策略不存在")
    try:
        cli = _client(pol)
        ok, msg = cli.test_connection()
        return {"ok": bool(ok), "policy_id": int(pid), "message": msg,
                "mode": pol.get("mode"), "bucket": pol.get("bucket")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "policy_id": int(pid),
                "message": "连接失败: %s" % str(e)[:240]}


# --------------------------------------------------------------------------
# 推送 / 校验 / 回取
# --------------------------------------------------------------------------
def _object_key(policy: dict, record: dict, src: str) -> str:
    prefix = str(policy.get("prefix") or "").strip("/")
    name = os.path.basename(src or "")
    tid = record.get("task_id") or 0
    date = (record.get("finished_at") or db.now_iso())[:10].replace("-", "")
    key = "task%d/%s/%s" % (int(tid), date, name)
    return ("%s/%s" % (prefix, key)) if prefix else key


def push_record(record_id: int, policy_id: int, keep_local: bool = None) -> dict:
    """把一个备份产物推送到云（D2C 系列）。"""
    init_schema()
    rec = db.query_one("SELECT * FROM backup_records WHERE id=?", (int(record_id),))
    if not rec:
        raise ValueError("备份记录不存在: %s" % record_id)
    pol = get_policy(policy_id, with_secret=True)
    if not pol:
        raise ValueError("云网关策略不存在: %s" % policy_id)
    if not int(pol.get("enabled") or 0):
        raise ValueError("策略已停用: %s" % pol.get("name"))
    src = str(rec.get("backup_path") or "")
    if not src or not os.path.isfile(src):
        raise ValueError("产物不存在或不可读: %s" % (src or "(空)"))
    cli = _client(pol)
    if cli is None:
        raise ValueError("D2C2C 模式缺少源端配置（extension 里应有 source_* 字段）")
    key = _object_key(pol, dict(rec), src)
    bucket = str(pol.get("bucket") or "")
    size = os.path.getsize(src)
    started = time.time()
    cid = db.execute(
        "INSERT INTO cloud_gateway_copies(record_id,task_id,policy_id,object_key,"
        "size_bytes,sha256,status,created_at) VALUES(?,?,?,?,?,?,?,?)",
        (int(record_id), int(rec.get("task_id") or 0), int(policy_id), key,
         size, "", "uploading", db.now_iso()))
    try:
        from core.objectstore.client import ObjectStoreClient
        cli.upload_file(bucket, key, src)
        sha = ObjectStoreClient.sha256_file(src)
        db.execute("UPDATE cloud_gateway_copies SET status=?,sha256=?,duration_sec=?,"
                   "message=? WHERE id=?",
                   ("success", sha, round(time.time() - started, 2),
                    "已上传 %d 字节到 %s/%s" % (size, bucket, key), int(cid)))
        keep = int(pol.get("keep_local") if keep_local is None else (1 if keep_local else 0))
        return {"ok": True, "copy_id": int(cid), "policy_id": int(policy_id),
                "record_id": int(record_id), "object_key": key, "bucket": bucket,
                "size_bytes": size, "sha256": sha, "kept_local": bool(keep),
                "mode": pol.get("mode"),
                "message": "云网关上传成功（%s）：%s/%s（%d 字节）"
                           % (MODE_LABELS.get(pol.get("mode"), pol.get("mode")),
                              bucket, key, size)}
    except Exception as e:  # noqa: BLE001
        db.execute("UPDATE cloud_gateway_copies SET status=?,message=? WHERE id=?",
                   ("failed", str(e)[:400], int(cid)))
        return {"ok": False, "copy_id": int(cid), "record_id": int(record_id),
                "object_key": key, "bucket": bucket,
                "message": "云网关上传失败: %s" % str(e)[:300]}


def verify_copy(copy_id: int, download: bool = False) -> dict:
    """校验云端副本：大小一致 + （可选）下载比对 sha256。"""
    init_schema()
    cp = db.query_one("SELECT * FROM cloud_gateway_copies WHERE id=?", (int(copy_id),))
    if not cp:
        raise ValueError("副本记录不存在: %s" % copy_id)
    pol = get_policy(cp["policy_id"], with_secret=True)
    if not pol:
        return {"ok": False, "message": "策略已删除，无法校验"}
    cli = _client(pol)
    bucket, key = str(pol.get("bucket") or ""), str(cp.get("object_key") or "")
    try:
        head = cli.head_object(bucket, key)
        raw_size = head.get("size") or head.get("ContentLength") or 0
        # 某些网关/代理会把 Content-Length 重复下发（"86016, 0"），
        # 取第一个数字，别让校验因为头部格式而误判（真机踩到）。
        try:
            remote_size = int(str(raw_size).split(",")[0].strip() or 0)
        except (TypeError, ValueError):
            remote_size = 0
        local_size = int(cp.get("size_bytes") or 0)
        ok = remote_size == local_size
        detail = "云端 %d 字节 / 本地 %d 字节" % (remote_size, local_size)
        if ok and download:
            import tempfile

            tmp = tempfile.mktemp(prefix="gwverify_")
            cli.download_to_file(bucket, key, tmp)
            from core.objectstore.client import ObjectStoreClient
            sha = ObjectStoreClient.sha256_file(tmp)
            ok = sha == (cp.get("sha256") or "")
            detail += "；sha256 %s" % ("一致" if ok else "不一致")
            try:
                os.unlink(tmp)
            except OSError:
                pass
        db.execute("UPDATE cloud_gateway_copies SET verified_at=?,verify_result=? "
                   "WHERE id=?", (db.now_iso(), ("ok" if ok else "mismatch"),
                                  int(copy_id)))
        return {"ok": bool(ok), "copy_id": int(copy_id), "remote_size": remote_size,
                "local_size": local_size, "detail": detail,
                "message": ("云端副本校验通过：%s" if ok else "云端副本不一致：%s") % detail}
    except Exception as e:  # noqa: BLE001
        db.execute("UPDATE cloud_gateway_copies SET verified_at=?,verify_result=? "
                   "WHERE id=?", (db.now_iso(), "error", int(copy_id)))
        return {"ok": False, "copy_id": int(copy_id),
                "message": "校验失败: %s" % str(e)[:300]}


def list_copies(record_id: int = None, limit: int = 100) -> list:
    init_schema()
    if record_id:
        rows = db.query("SELECT * FROM cloud_gateway_copies WHERE record_id=? "
                        "ORDER BY id DESC LIMIT ?", (int(record_id), int(limit))) or []
    else:
        rows = db.query("SELECT * FROM cloud_gateway_copies "
                        "ORDER BY id DESC LIMIT ?", (int(limit),)) or []
    return [dict(r) for r in rows]


def stats() -> dict:
    init_schema()
    pol = db.query_one("SELECT COUNT(*) AS n, "
                       "SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END) AS on_ "
                       "FROM cloud_gateway_policies") or {}
    cp = db.query_one("SELECT COUNT(*) AS n, "
                      "SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS done, "
                      "COALESCE(SUM(CASE WHEN status='success' THEN size_bytes ELSE 0 END),0) AS bytes "
                      "FROM cloud_gateway_copies") or {}
    return {"policies": int(pol.get("n") or 0),
            "policies_enabled": int(pol.get("on_") or 0),
            "copies": int(cp.get("n") or 0),
            "copies_ok": int(cp.get("done") or 0),
            "cloud_bytes": int(cp.get("bytes") or 0)}
