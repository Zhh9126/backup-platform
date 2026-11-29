# -*- coding: utf-8 -*-
"""容器化负载（Docker / Kubernetes）备份产物的明细查询 API。

背景
----
容器/K8s 的恢复点是一份 tar 产物（``MANIFEST.json`` + ``docker/`` 或 ``k8s/``
子树）。页面上要回答「这份恢复点到底备了什么」——镜像、命名卷（文件数/字节数）、
命名空间、PVC 数据、被跳过的 PVC——只能解析产物本身，不能靠记录里的摘要字符串。

本模块只做**只读解析**：遍历 tar 成员（只读 header，不读数据），按目录归组，
体积来自成员 size。不解包、不落临时文件、不改产物。

接口
----
``GET /api/container/records/<record_id>/manifest``
    返回 ``{ok, kind, record_id, manifest, containers/namespaces, images,
    volumes[{name, files, bytes, bytes_human}], pvcs[...], skipped[...],
    members, bytes_human}``。
"""
import io
import json
import os
import re
import tarfile

from flask import request, jsonify

from auth import login_required
from core import models, db as core_db
from . import api_bp

# 成员数上限：超大 K8s 产物（几万个小文件）也不至于把请求拖死
MAX_MEMBERS = 200000
# 读取文本成员（skipped.txt 等）的体积上限
MAX_TEXT_BYTES = 64 * 1024


def _norm_member(name: str) -> str:
    n = (name or "").lstrip("./")
    return n


def _bucket(members, prefix, skip_json=False):
    """按 prefix 下的「第一级目录/文件名」归组，累加文件数与字节数。"""
    out = {}
    for m in members:
        if not m.name.startswith(prefix):
            continue
        rest = m.name[len(prefix):].lstrip("/")
        if not rest or rest.endswith("/"):
            continue
        top = rest.split("/", 1)[0]
        if skip_json and top.endswith(".json"):
            continue
        slot = out.setdefault(top, {"name": top, "files": 0, "bytes": 0})
        slot["files"] += 1
        slot["bytes"] += int(m.size or 0)
    return sorted(out.values(), key=lambda x: (-x["bytes"], x["name"]))


def parse_bundle(path: str, db_type: str) -> dict:
    """只读解析容器化产物（流式读 tar header，不解包、不落临时文件）。

    Raises:
        tarfile.TarError: 归档损坏/不是 tar（调用方转 4xx）。
    """
    manifest = {}
    members = []
    total = 0
    truncated = False
    skipped_txt = ""
    # 流式顺序读（r|*）：gzip 产物无法随机 seek，遍历时顺带取 MANIFEST.json
    # 与 skipped.txt，避免二次从头部重读整个归档。
    with tarfile.open(path, "r|*") as tf:
        for m in tf:
            n = _norm_member(m.name)
            members.append(m)
            total += int(m.size or 0)
            if n == "MANIFEST.json" and not manifest:
                try:
                    fh = tf.extractfile(m)
                    if fh is not None:
                        manifest = json.loads(
                            fh.read(MAX_TEXT_BYTES).decode("utf-8", "replace"))
                except Exception:  # noqa: BLE001
                    manifest = {}
            elif n == "k8s/skipped.txt" and not skipped_txt:
                try:
                    fh = tf.extractfile(m)
                    if fh is not None:
                        skipped_txt = fh.read(MAX_TEXT_BYTES).decode(
                            "utf-8", "replace")
                except Exception:  # noqa: BLE001
                    pass
            if len(members) >= MAX_MEMBERS:
                truncated = True
                break
    result = {
        "ok": True,
        "db_type": db_type,
        "path": path,
        "size_bytes": os.path.getsize(path),
        "size_human": core_db.human_size(os.path.getsize(path)),
        "manifest": manifest,
        "members": len(members),
        "members_truncated": truncated,
        "bytes_human": core_db.human_size(total),
        "images": [],
        "volumes": [],
        "containers": [],
        "namespaces": [],
        "pvcs": [],
        "skipped": [ln for ln in (skipped_txt or "").splitlines() if ln.strip()][:100],
    }

    if db_type == "docker":
        result["images"] = _bucket(members, "docker/images/")
        result["volumes"] = _bucket(members, "docker/volumes/")
        # 卷在产物里是 <vol>.tar.gz 单文件：展示卷名，原文件名放 file 供追溯
        for it in result["volumes"]:
            it["file"] = it["name"]
            if it["name"].endswith((".tar.gz", ".tar")):
                it["name"] = it["name"].rsplit(".tar", 1)[0]
        # 容器运行时配置：docker/container_<i>.json（按索引命名，不是固定目录）
        for m in members:
            n = _norm_member(m.name)
            if re.match(r"^docker/container_\d+\.json$", n):
                result["containers"].append({
                    "name": n.rsplit("/", 1)[-1],
                    "files": 1,
                    "bytes": int(m.size or 0),
                })
        # 镜像引用映射：docker/image_ref_<safe image name>.txt
        refs = []
        for m in members:
            n = _norm_member(m.name)
            if n.startswith("docker/image_ref_") and n.endswith(".txt"):
                refs.append(n[len("docker/image_ref_"):-len(".txt")])
        result["image_refs"] = refs
    else:
        result["namespaces"] = [{"name": n} for n in (manifest.get("targets") or [])]
        result["pvcs"] = _bucket(members, "k8s/pvc/")
        # k8s/pvc/<ns>/<pvc>/... 的第一级是命名空间，展开一层给出 PVC 级明细
        pvc_detail = []
        for m in members:
            if not m.name.startswith("k8s/pvc/"):
                continue
            rest = m.name[len("k8s/pvc/"):].lstrip("/")
            parts = rest.split("/")
            if len(parts) < 3:
                continue
            ns, pvc = parts[0], parts[1]
            pvc_detail.append((ns, pvc, int(m.size or 0)))
        agg = {}
        for ns, pvc, size in pvc_detail:
            slot = agg.setdefault((ns, pvc), {"namespace": ns, "name": pvc,
                                             "files": 0, "bytes": 0})
            slot["files"] += 1
            slot["bytes"] += size
        result["pvc_details"] = sorted(
            agg.values(), key=lambda x: (-x["bytes"], x["namespace"], x["name"]))

    # 汇总体积的人类可读值（逐项都要给，前端不再自己算）
    for key in ("images", "volumes", "containers", "pvcs", "pvc_details"):
        for it in result.get(key) or []:
            it["bytes_human"] = core_db.human_size(it.get("bytes") or 0)
    return result


@api_bp.route("/container/records/<int:record_id>/manifest", methods=["GET"])
@login_required
def api_container_manifest(record_id):
    rec = models.get_record(record_id)
    if not rec:
        return jsonify({"error": "备份记录不存在"}), 404
    db_type = (rec.get("db_type") or "").lower()
    if db_type not in ("docker", "k8s"):
        return jsonify({"error": "该记录不是容器化负载备份（类型=%s）" % db_type}), 400
    path = rec.get("backup_path") or ""
    if not path or not os.path.isfile(path):
        return jsonify({"error": "备份产物不存在或已被清理: %s" % (path or "-")}), 404
    if not tarfile.is_tarfile(path):
        return jsonify({"error": "产物不是 tar 归档，无法解析明细"}), 400
    try:
        result = parse_bundle(path, db_type)
    except tarfile.TarError as e:
        return jsonify({"error": "解析产物失败: %s" % e}), 500
    result["record_id"] = record_id
    return jsonify(result)
