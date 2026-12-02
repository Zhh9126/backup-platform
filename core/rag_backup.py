# -*- coding: utf-8 -*-
"""RAG 知识库备份单元（AI 大模型备份的能力补齐）。

问题背景
--------
向量库快照（Qdrant/Chroma）只保住「向量索引」这一层。一个能正确回答问题的
RAG 知识库还依赖三层快照**不包含**的配置：

    embedding 模型名 + 版本 + 向量维度（换了模型 = 向量空间全变，检索静默失效）
    分块规则（chunk_size / overlap / strategy）（换了 = 切片全部错位）
    原始文档资产（对象存储/文件任务）（索引可重建但文档丢了 RAG 无源可依）

本模块把这三件事做成一等公民：**RAG 知识库 = 向量任务 + 文档任务 +
embedding 配置指纹**，并提供：

1. 配置指纹 `fingerprint`：关键配置 sha256，恢复前比对，漂移即拦截/告警；
2. 备份清单 `build_baseline`：固化配置 + 当前 collection 元数据（points 数、
   维度、距离度量），作为检索质量基线随保护计划留存；
3. 恢复前校验 `precheck_restore`：目标侧配置与基线不一致时明确拒绝，
   不让"版本漂移的静默错误"发生；
4. 检索质量复核 `verify_retrieval`：恢复后探测 collection 的 points_count /
   维度 / 状态与基线对比，偏差如实报告（诚实边界：不做语义相关性打分，
   那需要 embedding 模型与查询集在场，见 docs/benchmark_ai_backup）。

零安装/离线：纯 Python 标准库 + core.db，向量库探测走各引擎既有 HTTP/SSH 通道。
不依赖收费 AI 助手模块。
"""
import base64
import hashlib
import json
import shlex
import time
import urllib.error
import urllib.request
from typing import Optional

import core.db as db

KB_TABLE = """CREATE TABLE IF NOT EXISTS rag_knowledge_bases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    vector_task_id INTEGER,
    doc_task_id INTEGER DEFAULT 0,
    embed_model TEXT DEFAULT '',
    embed_version TEXT DEFAULT '',
    embed_dim INTEGER DEFAULT 0,
    distance_metric TEXT DEFAULT '',
    chunk_size INTEGER DEFAULT 0,
    chunk_overlap INTEGER DEFAULT 0,
    chunk_strategy TEXT DEFAULT '',
    top_k INTEGER DEFAULT 0,
    strict_version INTEGER DEFAULT 1,
    baseline TEXT DEFAULT '',
    last_verify TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    remark TEXT DEFAULT '',
    -- 异机恢复目标（2026-12-01）：留空=恢复到源主机
    target_host TEXT DEFAULT '',
    target_port INTEGER DEFAULT 0,
    -- 目录型向量库（Chroma 等）在目标机上的数据目录（2026-12-02）
    target_path TEXT DEFAULT '',
    created_at TEXT,
    updated_at TEXT
)"""

# 参与配置指纹的字段（顺序固定，变更任一即指纹变化）
FINGERPRINT_FIELDS = (
    "embed_model", "embed_version", "embed_dim", "distance_metric",
    "chunk_size", "chunk_overlap", "chunk_strategy",
)
# 顶层不参与指纹（只是恢复行为开关/展示）
NON_FINGERPRINT_FIELDS = ("name", "vector_task_id", "doc_task_id", "top_k",
                          "strict_version", "enabled", "remark", "baseline",
                          "last_verify")


# ---------------- 向量库注册表（2026-12-02：不再硬编码 Qdrant/Chroma） ----------------
# meta=True  能通过公开 API 真实读取 collection/索引元数据（不伪造）；
# meta=False 只有快照级能力或需要数据库通道，界面如实标注。
VECTOR_ENGINES = {
    "qdrant": {
        "label": "Qdrant", "default_port": 6333, "kind": "http",
        "meta": True, "path_based": False, "probe_path": "/collections",
        "doc": "REST /collections 真实读取 collection（points_count / 维度 / 距离）",
    },
    "milvus": {
        "label": "Milvus", "default_port": 19530, "kind": "http",
        "meta": True, "path_based": False,
        "probe_path": "/v2/vectordb/collections/list",
        "doc": "REST v2 collections/list（Milvus 2.4+ 需开启 RESTful 服务）",
    },
    "weaviate": {
        "label": "Weaviate", "default_port": 8080, "kind": "http",
        "meta": True, "path_based": False, "probe_path": "/v1/schema",
        "doc": "REST /v1/schema 读取 class 与向量化配置",
    },
    "elasticsearch": {
        "label": "Elasticsearch（dense_vector）", "default_port": 9200,
        "kind": "http", "meta": True, "path_based": False,
        "probe_path": "/_cat/indices?format=json&h=index,docs.count,store.size",
        "doc": "索引清单真实读取；dense_vector 字段需逐索引 mapping 检查",
    },
    "chroma": {
        "label": "Chroma", "default_port": 8000, "kind": "dir",
        "meta": False, "path_based": True, "probe_path": "",
        "doc": "目录级快照（sqlite + 段文件），无元数据 API；按目录与 sqlite 完整性核对",
    },
    "pgvector": {
        "label": "PostgreSQL + pgvector", "default_port": 5432, "kind": "sql",
        "meta": False, "path_based": False, "probe_path": "",
        "doc": "复用 PostgreSQL 备份任务；向量列/维度需在库内 SQL 核对（本页不直连）",
    },
}


def engine_of(db_type) -> dict:
    """库型 → 注册表条目（未注册的库型如实标记 supported=False）。"""
    key = str(db_type or "").strip().lower()
    info = VECTOR_ENGINES.get(key)
    if not info:
        return {"db_type": key, "label": key or "未知库型", "supported": False,
                "meta": False, "path_based": False, "kind": "",
                "default_port": 0, "doc": "未注册的库型：仅记录任务配置，不做元数据探测"}
    out = dict(info)
    out.update({"db_type": key, "supported": True})
    return out


def list_engines() -> list:
    """前端下拉用：受支持的向量库清单（含能力标注）。"""
    return [engine_of(k) for k in VECTOR_ENGINES]


class RAGError(ValueError):
    pass


def init_schema():
    db.execute(KB_TABLE)
    # 增量迁移：老库补列
    for col, ddl in (
        ("embed_version", "TEXT DEFAULT ''"),
        ("embed_dim", "INTEGER DEFAULT 0"),
        ("distance_metric", "TEXT DEFAULT ''"),
        ("chunk_size", "INTEGER DEFAULT 0"),
        ("chunk_overlap", "INTEGER DEFAULT 0"),
        ("chunk_strategy", "TEXT DEFAULT ''"),
        ("top_k", "INTEGER DEFAULT 0"),
        ("strict_version", "INTEGER DEFAULT 1"),
        ("baseline", "TEXT DEFAULT ''"),
        ("last_verify", "TEXT DEFAULT ''"),
        ("doc_task_id", "INTEGER DEFAULT 0"),
        ("target_host", "TEXT DEFAULT ''"),
        ("target_port", "INTEGER DEFAULT 0"),
        ("target_path", "TEXT DEFAULT ''"),
    ):
        try:
            db.execute("ALTER TABLE rag_knowledge_bases ADD COLUMN %s %s" % (col, ddl))
        except Exception:
            pass


def _now():
    return db.now_iso()


def config_of(kb: dict) -> dict:
    """取参与指纹的配置子集（归一为字符串）。"""
    return {f: str(kb.get(f) or "") for f in FINGERPRINT_FIELDS}


def fingerprint(kb: dict) -> str:
    """配置指纹：模型/版本/维度/距离/分块任一变化即变化。"""
    canon = json.dumps(config_of(kb), sort_keys=True, ensure_ascii=False,
                       separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _parse(raw):
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except Exception:
            return None
    return None


def list_kbs() -> list:
    # 幂等建表 + 增量补列：本模块没有集中在 db.init_schema 注册，老库
    # （12-01 之前建的 rag_knowledge_bases）缺 target_host/target_port/target_path，
    # 不在这里补列会让「新建知识库」直接 500。
    init_schema()
    rows = db.query("SELECT * FROM rag_knowledge_bases ORDER BY id DESC") or []
    # 一次性取任务索引，避免逐行 N+1 查询；列表要展示向量库类型与异机目标
    tasks = {}
    try:
        for t in (db.query("SELECT id, name, db_type, host, port "
                           "FROM backup_tasks") or []):
            tasks[int(t["id"])] = dict(t)
    except Exception:                       # noqa: BLE001
        tasks = {}
    out = []
    for r in rows:
        d = dict(r)
        d["config"] = config_of(d)
        d["fingerprint"] = fingerprint(d)
        d["baseline"] = _parse(d.get("baseline"))
        d["last_verify"] = _parse(d.get("last_verify"))
        vt = tasks.get(int(d.get("vector_task_id") or 0)) or {}
        d["vector_task"] = vt
        d["engine"] = engine_of(vt.get("db_type"))
        out.append(d)
    return out


def get_kb(kb_id: int) -> Optional[dict]:
    for k in list_kbs():
        if k["id"] == kb_id:
            return k
    return None


def _validate_task(task_id, field_name, allow_empty=True):
    if not task_id:
        return 0
    tid = int(task_id)
    row = db.query_one("SELECT id, name, db_type FROM backup_tasks WHERE id=?", (tid,))
    if not row:
        raise RAGError("%s 对应的备份任务不存在: %s" % (field_name, tid))
    return tid


def create_kb(data: dict) -> int:
    init_schema()          # 老库缺列时先补齐，否则 INSERT 直接报 no such column
    name = (data.get("name") or "").strip()
    if not name:
        raise RAGError("知识库名称必填")
    vtid = _validate_task(data.get("vector_task_id"), "向量索引任务", False)
    if not vtid:
        raise RAGError("必须指定向量索引备份任务")
    dtid = _validate_task(data.get("doc_task_id"), "原始文档任务")
    now = _now()
    return db.execute(
        "INSERT INTO rag_knowledge_bases(name, vector_task_id, doc_task_id, "
        "embed_model, embed_version, embed_dim, distance_metric, chunk_size, "
        "chunk_overlap, chunk_strategy, top_k, strict_version, enabled, remark, "
        "target_host, target_port, target_path, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (name, vtid, dtid,
         (data.get("embed_model") or "").strip(),
         (data.get("embed_version") or "").strip(),
         int(data.get("embed_dim") or 0),
         (data.get("distance_metric") or "").strip(),
         int(data.get("chunk_size") or 0),
         int(data.get("chunk_overlap") or 0),
         (data.get("chunk_strategy") or "").strip(),
         int(data.get("top_k") or 0),
         1 if data.get("strict_version", True) else 0,
         1 if data.get("enabled", True) else 0,
         (data.get("remark") or "").strip(),
         (data.get("target_host") or "").strip(),
         int(data.get("target_port") or 0),
         (data.get("target_path") or "").strip(),
         now, now))


def update_kb(kb_id: int, data: dict) -> bool:
    if not get_kb(kb_id):
        raise RAGError("知识库不存在: %s" % kb_id)
    sets, params = [], []
    for f in FINGERPRINT_FIELDS + ("top_k", "name", "remark"):
        if f in data:
            v = data[f]
            if f in ("embed_dim", "chunk_size", "chunk_overlap", "top_k"):
                v = int(v or 0)
            elif f != "name":
                v = (v or "").strip() if isinstance(v, str) else v
            sets.append("%s=?" % f)
            params.append(v)
    if "vector_task_id" in data:
        sets.append("vector_task_id=?")
        params.append(_validate_task(data["vector_task_id"], "向量索引任务", False))
    if "doc_task_id" in data:
        sets.append("doc_task_id=?")
        params.append(_validate_task(data["doc_task_id"], "原始文档任务"))
    for f in ("enabled", "strict_version"):
        if f in data:
            sets.append("%s=?" % f)
            params.append(1 if data[f] else 0)
    # 异机恢复目标
    if "target_host" in data:
        sets.append("target_host=?")
        params.append((data.get("target_host") or "").strip())
    if "target_port" in data:
        sets.append("target_port=?")
        params.append(int(data.get("target_port") or 0))
    if "target_path" in data:
        sets.append("target_path=?")
        params.append((data.get("target_path") or "").strip())
    if not sets:
        return False
    sets.append("updated_at=?"); params.append(_now())
    params.append(kb_id)
    db.execute("UPDATE rag_knowledge_bases SET " + ",".join(sets) + " WHERE id=?",
               tuple(params))
    return True


def delete_kb(kb_id: int) -> bool:
    if not get_kb(kb_id):
        return False
    db.execute("DELETE FROM rag_knowledge_bases WHERE id=?", (kb_id,))
    return True


# ---------------- 向量库元数据探测（复用引擎通道） ----------------
def _http_json(url: str, headers: dict = None, timeout: int = 10):
    """极简 HTTP GET（标准库 urllib；离线镜像不装 requests）。"""
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return raw, (json.loads(raw) if raw.strip() else {})


def _task_http_headers(d: dict) -> dict:
    """用任务凭据组装 HTTP 认证头（ES/Weaviate/带鉴权的 Milvus）。"""
    user = (d.get("username") or "").strip()
    if not user:
        return {}
    enc = d.get("password") or ""
    try:
        pw = db.decrypt_secret(enc) if enc else ""
    except Exception:                       # noqa: BLE001
        pw = ""
    token = base64.b64encode(("%s:%s" % (user, pw)).encode("utf-8")).decode("ascii")
    return {"Authorization": "Basic " + token}


def _parse_engine_payload(key: str, obj) -> tuple:
    """把各向量库的清单响应归一为 (names, details, note)。"""
    names, details = [], []
    if key == "qdrant":
        res = (obj or {}).get("result") or {}
        for it in (res.get("collections") or []):
            name = (it or {}).get("name") or ""
            if name:
                names.append(name)
                details.append({"name": name})
        return names, details, "Qdrant 已读取 collection %d 个" % len(names)
    if key == "milvus":
        data = (obj or {}).get("data")
        if isinstance(data, list):
            for it in data:
                name = it if isinstance(it, str) else (
                    (it or {}).get("collectionName") or (it or {}).get("name"))
                if name:
                    names.append(name)
                    details.append({"name": name})
        return names, details, "Milvus 已读取 collection %d 个" % len(names)
    if key == "weaviate":
        for cls in ((obj or {}).get("classes") or []):
            name = cls.get("class") or ""
            if not name:
                continue
            names.append(name)
            vcfg = (cls.get("vectorIndexConfig") or {})
            details.append({"name": name,
                            "vectorizer": cls.get("vectorizer") or "",
                            "distance": vcfg.get("distance") or ""})
        return names, details, "Weaviate 已读取 class %d 个" % len(names)
    if key == "elasticsearch":
        rows = obj if isinstance(obj, list) else []
        for it in rows:
            name = (it or {}).get("index") or ""
            if not name or name.startswith("."):
                continue
            names.append(name)
            details.append({"name": name,
                            "points_count": int((it or {}).get("docs.count") or 0),
                            "size": (it or {}).get("store.size") or ""})
        return names, details, ("Elasticsearch 已读取索引 %d 个（dense_vector 字段"
                                "需逐索引 mapping 核对）" % len(names))
    return names, details, ""

def _probe_http_engine(d: dict, eng: dict) -> dict:
    """HTTP 类向量库：真实读取 collection / 索引清单（失败如实返回 error）。"""
    host = (d.get("host") or "127.0.0.1").strip()
    port = int(d.get("port") or eng.get("default_port") or 0)
    base = "http://%s:%d" % (host, port)
    out = {"collections": [], "details": [], "note": "",
           "endpoint": base + (eng.get("probe_path") or "")}
    try:
        _, obj = _http_json(base + (eng.get("probe_path") or ""),
                            _task_http_headers(d), timeout=15)
    except Exception as e:                  # noqa: BLE001
        out["note"] = ("%s 元数据探测失败（%s）：%s"
                       % (eng.get("label"), base, str(e)[:150]))
        return out
    names, details, note = _parse_engine_payload(eng["db_type"], obj)
    out.update({"collections": names, "details": details, "note": note})
    return out


def probe_vector_task(task_id: int) -> dict:
    """从向量库备份任务读当前元数据（collection / 索引 / 维度 / 距离）。

    按 VECTOR_ENGINES 注册表分派：能真实读取的（Qdrant/Milvus/Weaviate/ES）
    走各自公开 API；目录型（Chroma）与数据库型（pgvector）如实标注能力边界，
    绝不伪造元数据。
    """
    row = db.query_one("SELECT * FROM backup_tasks WHERE id=?", (task_id,))
    if not row:
        raise RAGError("向量备份任务不存在: %s" % task_id)
    d = dict(row)
    eng = engine_of(d.get("db_type"))
    out = {"task_id": task_id, "db_type": d.get("db_type"), "engine": eng,
           "db_name": d.get("db_name") or "", "collections": [],
           "details": [], "note": ""}
    db_type = eng["db_type"]
    if db_type == "qdrant":
        try:
            from core.engines.qdrant import QdrantEngine
            import config as _cfg
            engine = QdrantEngine(d, str(_cfg.get_backup_root()))
            cols = engine._collections()
            out["collections"] = cols
            base = engine._base_url()
            details = []
            for c in cols:
                try:
                    from core.engines.qdrant import _http
                    _, body = _http("GET", "%s/collections/%s" % (base, c),
                                    headers=engine._headers(), timeout=15)
                    res = (json.loads(body).get("result") or {})
                    params = res.get("config", {}).get("params", {}) or {}
                    vec = params.get("vectors") or {}
                    details.append({
                        "name": c,
                        "status": res.get("status") or "",
                        "points_count": res.get("points_count"),
                        "dim": (vec.get("size") if isinstance(vec, dict)
                                else None),
                        "distance": (vec.get("distance") if isinstance(vec, dict)
                                     else None),
                    })
                except Exception as e:      # noqa: BLE001
                    details.append({"name": c, "error": str(e)[:120]})
            out["details"] = details
            out["note"] = "Qdrant 已读取 collection %d 个" % len(cols)
        except Exception as e:              # noqa: BLE001
            out["note"] = "Qdrant 元数据探测失败: %s" % str(e)[:150]
    elif db_type in ("milvus", "weaviate", "elasticsearch"):
        probe = _probe_http_engine(d, eng)
        out.update({"collections": probe["collections"],
                    "details": probe["details"], "note": probe["note"],
                    "endpoint": probe.get("endpoint")})
    elif db_type == "chroma":
        out["note"] = ("Chroma 为目录级快照，无 collection 元数据 API；"
                       "质量基线以 sqlite 完整性 + 目录清单为准")
    elif db_type == "pgvector":
        out["note"] = ("pgvector 为 PostgreSQL 扩展：向量列/维度需在库内 SQL 核对"
                       "（本页不直连数据库，避免与备份通道重复建连）")
    else:
        out["note"] = ("未注册的向量库型「%s」：仅记录任务配置，不做元数据探测"
                       % (db_type or "-"))
    return out


# ---------------- 备份基线（固化配置 + 当前元数据） ----------------
def build_baseline(kb_id: int) -> dict:
    """固化知识库配置指纹 + 向量库当前元数据，作为可核对的检索质量基线。"""
    kb = get_kb(kb_id)
    if not kb:
        raise RAGError("知识库不存在: %s" % kb_id)
    cur = probe_vector_task(kb["vector_task_id"])
    baseline = {
        "kb_id": kb_id,
        "fingerprint": fingerprint(kb),
        "config": config_of(kb),
        "vector_probe": cur,
        "doc_task_id": kb.get("doc_task_id") or 0,
        "built_at": _now(),
        "note": ("基线=配置指纹 + 探测时点元数据；检索质量语义对比需 embedding "
                 "模型与查询集在场，见 docs/benchmark_ai_backup_20261103.md"),
    }
    db.execute("UPDATE rag_knowledge_bases SET baseline=?, updated_at=? WHERE id=?",
               (json.dumps(baseline, ensure_ascii=False), _now(), kb_id))
    db.add_log("info", "rag_backup",
               "RAG 知识库「%s」备份基线已固化（fp=%s，collections=%s）"
               % (kb["name"], baseline["fingerprint"][:12],
                  ",".join(cur.get("collections") or []) or "-"))
    return baseline


def match_ssh_host(host: str):
    """把目标主机（IP / 主机名 / user@ip:port）匹配到纳管 SSH 主机（含凭据）。

    异机恢复不能只靠"平台直连 host:port"：目标机上的向量库经常只监听
    127.0.0.1，或中间隔着防火墙/网闸，平台直连必然误报不可达。有纳管主机时
    优先走 SSH 在**目标机本机**执行探测（零安装、零 Agent）。
    """
    h = (host or "").strip()
    if not h:
        return None
    target = h.split("@")[-1].split(":")[0].strip()
    if not target:
        return None
    try:
        from core import ssh_hosts
        for rec in ssh_hosts.list_hosts(include_secret=True):
            hk = str(rec.get("host_key") or "").strip()
            names = {str(rec.get("hostname") or "").strip(),
                     hk.split("@")[-1].split(":")[0].strip(), hk}
            if target in names:
                return rec
    except Exception:                       # noqa: BLE001
        return None
    return None


def _ssh_http_get(ssh_host: dict, url: str, timeout: int = 10):
    """在目标机本机执行 HTTP GET（Linux: curl / Windows: PowerShell）。"""
    from core import remote_dump
    win = str(ssh_host.get("os_type") or "").lower() == "windows"
    if win:
        cmd = ('powershell -NoProfile -Command "(Invoke-WebRequest -UseBasicParsing '
               '-TimeoutSec %d \'%s\').Content"'
               % (timeout, url.replace("'", "''")))
    else:
        cmd = "curl -sS --max-time %d %s" % (timeout, shlex.quote(url))
    res = remote_dump.remote_exec_capture(ssh_host, cmd, timeout=timeout + 25)
    rc = res.get("returncode")
    return (int(rc) if rc is not None else -1,
            str(res.get("stdout") or "").strip(),
            str(res.get("stderr") or "").strip())


def _ssh_dir_probe(ssh_host: dict, path: str, timeout: int = 15) -> dict:
    """目录型向量库（Chroma）：确认目标机目录存在并统计一级文件数。"""
    from core import remote_dump
    cmd = ('p=%s; if [ -d "$p" ]; then echo DIR; find "$p" -maxdepth 1 -type f '
           '2>/dev/null | wc -l; else echo MISSING; fi' % shlex.quote(path))
    res = remote_dump.remote_exec_capture(ssh_host, cmd, timeout=timeout + 20)
    rc = res.get("returncode")
    lines = [x.strip() for x in str(res.get("stdout") or "").splitlines() if x.strip()]
    exists = int(rc or 0) == 0 and bool(lines) and lines[0] == "DIR"
    count = 0
    if exists and len(lines) > 1:
        try:
            count = int(lines[1])
        except ValueError:
            count = 0
    return {"exists": exists, "files": count, "rc": int(rc or 0),
            "stderr": str(res.get("stderr") or "")[:200]}


def probe_target(kb: dict, override: dict = None) -> dict:
    """探测**恢复目标**（异机）是否就绪：SSH 通道优先，平台直连仅兜底。

    2026-12-02 修复（现场反馈「异机怎么去连接」）：原实现无条件从平台直连
    ``http://host:port``，当目标机向量库只监听 127.0.0.1、端口未放通、或平台与
    目标跨网段时必然误报"不可达"，而实际目标机上的库是好的。现在只要有纳管
    SSH 主机（或 ``user@ip:port`` 可达），就在目标机本机执行 curl / 目录检查，
    并在结果里如实标明所用的通道；直连仅在没有 SSH 通道时兜底。

    返回 ``{host, port, path, engine, channel, reachable, collections, note, hint}``。
    未配置异机目标时 ``host`` 为空、``reachable`` 为 None（恢复到源主机）。
    """
    ov = dict(override or {})
    host = str(ov.get("target_host", kb.get("target_host")) or "").strip()
    path = str(ov.get("target_path", kb.get("target_path")) or "").strip()
    task = db.query_one("SELECT * FROM backup_tasks WHERE id=?",
                        (kb.get("vector_task_id"),)) or {}
    task = dict(task)
    eng = engine_of(task.get("db_type"))
    port = int(ov.get("target_port") or kb.get("target_port")
               or task.get("port") or eng.get("default_port") or 0)
    out = {"host": host, "port": port, "path": path, "engine": eng,
           "channel": "", "reachable": None, "collections": [],
           "note": "", "hint": ""}
    if not host:
        out["note"] = "未配置异机目标：按恢复到源主机处理"
        return out

    ssh_rec = match_ssh_host(host)
    out["channel"] = "ssh" if ssh_rec else "direct"

    # 目录型向量库（Chroma）：异机恢复的"连接"其实是目标目录可用性
    if eng.get("path_based"):
        if not path:
            out["note"] = ("目录型向量库（%s）需要填写目标机数据目录，"
                           "才能确认异机恢复落点" % eng.get("label"))
            out["hint"] = "在「目标目录」填目标机上的向量库数据目录，如 /data/chroma"
            return out
        if not ssh_rec:
            out["channel"] = ""
            out["note"] = ("目录型向量库无法用端口探测验证；请在「主机管理」纳管"
                           "目标机 SSH（零安装），平台会在目标机本机检查目录")
            out["hint"] = "纳管目标主机 SSH 后重试（无需在目标机装任何 Agent）"
            return out
        probe = _ssh_dir_probe(ssh_rec, path)
        out["reachable"] = bool(probe["exists"])
        if probe["exists"]:
            out["note"] = ("目标目录可达（经 SSH %s）：%s，一级文件 %d 个"
                           % (ssh_rec.get("host_key"), path, probe["files"]))
        else:
            out["note"] = ("目标目录不存在或不可读（经 SSH %s）：%s%s"
                           % (ssh_rec.get("host_key"), path,
                              ("；" + probe["stderr"]) if probe["stderr"] else ""))
            out["hint"] = "确认目标机已部署同款向量库、目录正确且有读权限"
        return out

    # 数据库型（pgvector 等）：只做端口可达性，SQL 级核对在库内进行
    if eng.get("kind") == "sql":
        import socket
        if not port:
            out["note"] = "该库型未配置端口，无法探测目标可达性"
            return out
        try:
            sock = socket.create_connection((host, port), timeout=5)
            sock.close()
            out["reachable"] = True
            out["note"] = ("目标 %s:%d 端口可达（向量列为库内扩展，需在目标库执行 "
                           "SQL 核对）" % (host, port))
        except Exception as e:              # noqa: BLE001
            out["reachable"] = False
            out["note"] = "目标 %s:%d 不可达：%s" % (host, port, str(e)[:120])
        return out

    # HTTP 类：SSH 本机探测优先，直连兜底
    url = "http://127.0.0.1:%d%s" % (port, eng.get("probe_path") or "")
    body, err, rc = "", "", -1
    if ssh_rec:
        rc, body, err = _ssh_http_get(ssh_rec, url, timeout=10)
        out["channel"] = "ssh"
    else:
        try:
            body, _ = _http_json("http://%s:%d%s" % (host, port, eng.get("probe_path") or ""),
                                 _task_http_headers(task), timeout=10)
            rc = 0
        except Exception as e:              # noqa: BLE001
            rc, err = -1, str(e)[:160]
        out["channel"] = "direct"
    if rc != 0:
        out["reachable"] = False
        via = ("经 SSH %s 在目标机本机执行" % ssh_rec.get("host_key")
               if ssh_rec else "平台直连 %s:%d" % (host, port))
        # curl/urllib 的英文错误对现场无指导意义，附一句中文释义
        low = (err or "").lower()
        for en, zh in (("connection refused", "该端口没有服务在监听"),
                       ("received http/0.9", "该端口不是 HTTP 服务（可能端口填错）"),
                       ("could not resolve", "主机名解析失败"),
                       ("timed out", "连接超时（防火墙或端口未放通）"),
                       ("empty reply", "服务无响应"),
                       ("name or service not known", "主机名解析失败")):
            if en in low:
                out["note"] = ("目标 %s 不可达（%s）：%s（%s）"
                               % (eng.get("label") or eng.get("db_type"), via,
                                  err[:140], zh))
                break
        else:
            out["note"] = ("目标 %s 不可达（%s）：%s"
                           % (eng.get("label") or eng.get("db_type"), via,
                              (err or "返回码 %s" % rc)[:160]))
        out["hint"] = ("优先纳管目标机 SSH（零安装）：平台会在目标机本机探测，"
                       "不受监听地址/防火墙影响；或确认目标端口已放通")
        return out
    try:
        obj = json.loads(body) if body.strip() else {}
    except Exception:                       # noqa: BLE001
        obj = None
    if obj is None:
        # 端口通但响应不是 JSON：多半连到了别的服务（或需要前置代理/鉴权），
        # 这种情况不能算"目标就绪"，否则恢复时才炸。
        out["reachable"] = False
        out["note"] = ("目标端口可达，但返回的不是 %s 的 JSON 响应"
                       "（可能连到别的服务或缺少鉴权）：%s"
                       % (eng.get("label") or eng.get("db_type"), (body or "")[:120]))
        out["hint"] = ("确认目标端口确实是该向量库；Qdrant/ES 开了鉴权时请把账号密码"
                       "填在向量索引备份任务里（探测会带 Basic 认证）")
        return out
    names, details, note = _parse_engine_payload(eng["db_type"], obj)
    out.update({"reachable": True, "collections": names, "details": details,
                "note": "目标 %s 可达（%s），%s"
                        % (eng.get("label") or eng.get("db_type"),
                           "SSH 本机通道" if ssh_rec else "平台直连通道",
                           note or "已读到清单")})
    return out


# ---------------- 恢复前校验（核心：拦截配置漂移） ----------------
def precheck_restore(kb_id: int, target_config: dict = None) -> dict:
    """恢复前校验：目标配置指纹必须与备份基线一致，否则拒绝。

    这是"怎么备份 RAG"的核心结论：只恢复向量快照而不锁定 embedding 配置，
    恢复后的系统会静默给出错误检索结果——比不恢复更危险。

    target_config 不传则用知识库当前配置（即"恢复到原系统"场景）。
    """
    kb = get_kb(kb_id)
    if not kb:
        raise RAGError("知识库不存在: %s" % kb_id)
    baseline = kb.get("baseline")
    if not baseline:
        return {"ok": False, "reason": "尚未固化备份基线（先执行 build_baseline）",
                "hint": "POST /api/rag-kb/<id>/baseline"}
    if not isinstance(baseline, dict):
        return {"ok": False, "reason": "基线格式异常"}
    # 异机恢复：先真实探测目标机向量库（不是等恢复到一半才发现连不上）
    target_probe = probe_target(kb)
    if target_probe.get("reachable") is False:
        return {"ok": False, "strict": bool(kb.get("strict_version")),
                "target": target_probe,
                "reason": "异机目标不可用：%s" % target_probe.get("note"),
                "hint": "确认目标主机已部署同款向量库、端口放通；或把「恢复目标主机」留空恢复到源主机"}
    target = dict(kb)
    if target_config:
        for f in FINGERPRINT_FIELDS:
            if f in target_config:
                target[f] = target_config[f]
    want = baseline.get("fingerprint")
    got = fingerprint(target)
    strict = bool(kb.get("strict_version"))
    if want != got:
        diffs = {f: {"baseline": baseline.get("config", {}).get(f, ""),
                     "target": config_of(target).get(f, "")}
                 for f in FINGERPRINT_FIELDS
                 if baseline.get("config", {}).get(f, "") != config_of(target).get(f, "")}
        msg = ("RAG 配置漂移：备份基线 fp=%s，目标 fp=%s；差异=%s"
               % (want[:12], got[:12], json.dumps(diffs, ensure_ascii=False)))
        db.add_log("warning" if not strict else "error", "rag_backup",
                   "知识库「%s」恢复前校验：%s（strict=%s）"
                   % (kb["name"], msg, strict))
        return {"ok": False, "strict": strict, "reason": msg, "diffs": diffs,
                "hint": ("strict 模式下拒绝恢复；确认要跨版本恢复请先调整配置或"
                         "关闭 strict_version（风险自担）") if strict else
                        "非 strict 模式仅告警，可继续但检索质量不保证"}
    return {"ok": True, "strict": strict, "fingerprint": got,
            "target": target_probe,
            "note": "配置指纹一致，可继续恢复（仍需按引擎通道完成快照回放）"
                    + ("；目标为异机 %s" % target_probe.get("host")
                       if target_probe.get("host") else "")}


# ---------------- 恢复后检索质量复核 ----------------
def verify_retrieval(kb_id: int) -> dict:
    """恢复后对比 collection 元数据与基线：points 数/维度/距离偏差如实报告。

    诚实边界：这是"结构完整性 + 规模"复核，不是语义相关性评分。语义质量
    需 embedding 模型 + 查询集在场做 top-k 对比（列为 P2，不虚报）。
    """
    kb = get_kb(kb_id)
    if not kb:
        raise RAGError("知识库不存在: %s" % kb_id)
    baseline = kb.get("baseline") or {}
    cur = probe_vector_task(kb["vector_task_id"])
    base_probe = baseline.get("vector_probe") or {}
    b_details = {d["name"]: d for d in base_probe.get("details", [])}
    c_details = {d["name"]: d for d in cur.get("details", [])}
    diffs = []
    for name in sorted(set(b_details) | set(c_details)):
        b, c = b_details.get(name, {}), c_details.get(name, {})
        if not b:
            diffs.append({"collection": name, "issue": "基线无此 collection，恢复后新增"})
            continue
        if not c:
            diffs.append({"collection": name, "issue": "基线有此 collection，恢复后缺失"})
            continue
        if b.get("points_count") != c.get("points_count"):
            diffs.append({"collection": name, "issue": "points 数变化",
                          "baseline": b.get("points_count"),
                          "current": c.get("points_count")})
        if b.get("dim") and c.get("dim") and b["dim"] != c["dim"]:
            diffs.append({"collection": name, "issue": "向量维度变化",
                          "baseline": b["dim"], "current": c["dim"]})
        if b.get("distance") and c.get("distance") and b["distance"] != c["distance"]:
            diffs.append({"collection": name, "issue": "距离度量变化",
                          "baseline": b["distance"], "current": c["distance"]})
    result = {"ok": not diffs, "kb_id": kb_id, "diffs": diffs,
              "current": cur, "baseline_at": baseline.get("built_at"),
              "verified_at": _now(),
              "note": "结构/规模复核；语义检索质量对比需 embedding 模型+查询集（未做，不虚报）"}
    db.execute("UPDATE rag_knowledge_bases SET last_verify=?, updated_at=? WHERE id=?",
               (json.dumps(result, ensure_ascii=False), _now(), kb_id))
    return result
