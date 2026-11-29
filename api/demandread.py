# -*- coding: utf-8 -*-
"""按需读（demandread）与传输后端（transport）API。

- GET  /api/transport/backends         各后端可用性与依赖说明
- POST /api/transport/send             按后端做一次传输（http 直传 / mbuffer、zfs 生成命令）
- GET  /api/demandread/stats           分段缓存状态（目录/段数/占用/剩余）
- POST /api/demandread/read            按偏移读一个本地产物（验证按需读能力）

说明：UDS 服务的启停需要绑定具体产物与生命周期，本轮只开放只读/一次性接口，
避免留下无人回收的常驻 socket。
"""
import os

from flask import jsonify, request

from auth import login_required, permission_required

from . import api_bp


@api_bp.route("/transport/backends", methods=["GET"])
@login_required
def transport_backends():
    from core import transport
    return jsonify({"ok": True, "items": transport.list_backends()})


@api_bp.route("/transport/send", methods=["POST"])
@login_required
@permission_required("backup.task.run")
def transport_send():
    from core import transport
    d = request.get_json(force=True, silent=True) or {}
    try:
        res = transport.send(str(d.get("src") or ""),
                             backend=str(d.get("backend") or transport.BACKEND_HTTP),
                             **{k: v for k, v in d.items()
                                if k not in ("src", "backend")})
        return jsonify(res)
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/demandread/stats", methods=["GET"])
@login_required
def demandread_stats():
    from core import demandread
    cache_dir = request.args.get("dir") or os.path.join(
        os.path.expanduser("~"), ".aidbm_demandread")
    try:
        cache = demandread.SegmentCache(
            cache_dir, min_free_bytes=int(request.args.get("min_free") or 0))
        st = cache.stats()
        cache.close()
        return jsonify({"ok": True, **st})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:240]}), 400


@api_bp.route("/demandread/read", methods=["POST"])
@login_required
def demandread_read():
    """按偏移读一个本地文件（不落整卷，只拉被读的段）。"""
    import hashlib
    import tempfile

    from core import demandread

    d = request.get_json(force=True, silent=True) or {}
    path = str(d.get("path") or "")
    if not path or not os.path.isfile(path):
        return jsonify({"ok": False, "error": "文件不存在: %s" % path}), 400
    offset = int(d.get("offset") or 0)
    length = int(d.get("length") or 65536)
    work = tempfile.mkdtemp(prefix=".dr_read_")
    cache = demandread.SegmentCache(os.path.join(work, "cache"),
                                    max_bytes=256 * 1024 ** 2,
                                    min_free_bytes=1024)
    seg = int(d.get("segment_size") or demandread.DEFAULT_SEGMENT_SIZE)

    def fetch(off, ln, write):
        with open(path, "rb") as f:
            f.seek(off)
            write(f.read(ln))

    try:
        reader = demandread.SegmentedReader(os.path.getsize(path), fetch,
                                            segment_size=seg, cache=cache)
        data = reader.read(offset, length)
        return jsonify({"ok": True, "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "offset": offset, "length": length,
                        "segments_cached": cache.stats()["segments"],
                        "message": "按需读 %d 字节（偏移 %d，仅缓存命中 %d 段）"
                                   % (len(data), offset,
                                      cache.stats()["segments"])})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:240]}), 400
    finally:
        cache.close()
        import shutil
        shutil.rmtree(work, ignore_errors=True)


@api_bp.route("/blob-crypto/rotate", methods=["POST"])
@login_required
@permission_required("system.settings")
def blob_crypto_rotate():
    """轮换数据加密密钥（逐块旧钥解→新钥加）。先看 dry-run 规模再执行。"""
    from core import blob_crypto
    d = request.get_json(force=True, silent=True) or {}
    return jsonify(blob_crypto.rotate_key(store_root=str(d.get("store_root") or ""),
                                          dry_run=bool(d.get("dry_run"))))


@api_bp.route("/blob-crypto/purge-old-key", methods=["POST"])
@login_required
@permission_required("system.settings")
def blob_crypto_purge_old():
    from core import blob_crypto
    return jsonify(blob_crypto.purge_old_key())


@api_bp.route("/pool/replicas/verify", methods=["POST"])
@login_required
def pool_replicas_verify():
    """副本一致性巡检：重新下载校验（灾备最怕"以为有副本"）。"""
    from core import pool_replication
    d = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(pool_replication.verify_replicas(
            record_id=int(d.get("record_id") or 0),
            chain_id=int(d.get("chain_id") or 0),
            sample=int(d.get("sample") or 0),
            deep=bool(d.get("deep", True))))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:300]}), 400
