# -*- coding: utf-8 -*-
"""NAS 阵列快照差量适配：厂商清单 + 连通/认证探测（只探测）。

- GET  /api/nas/vendors   支持的阵列与所需 API
- POST /api/nas/probe     探测地址/端口/账号（不读业务数据）
- POST /api/nas/diff      快照差量（通用快照目录通道，已可用；厂商私有 API 待真机）
"""
from flask import jsonify, request

from auth import login_required, permission_required
from core import nas_diff
from . import api_bp


@api_bp.route("/nas/vendors", methods=["GET"])
@login_required
def nas_vendors():
    vs = nas_diff.vendors()
    return jsonify({"ok": True, "vendors": vs,
                    # 通用通道已实现；厂商私有 API 仍需真机
                    "diff_implemented": any(
                        v.get("diff_implemented") for v in vs.values()),
                    "diff_channels": {
                        "snapshot_dir": "通用快照目录清单 diff（已实现）",
                        "netapp/isilon/dorado": "厂商私有 API（需真机联调）"}})


@api_bp.route("/nas/probe", methods=["POST"])
@login_required
def nas_probe():
    p = request.get_json(silent=True) or {}
    res = nas_diff.probe(
        p.get("vendor"), p.get("host"), p.get("port"),
        username=p.get("username") or "", password=p.get("password") or "",
        verify_tls=bool(p.get("verify_tls")), timeout=int(p.get("timeout") or 8))
    return jsonify(res), (200 if res.get("ok") else 400)


@api_bp.route("/nas/diff", methods=["POST"])
@login_required
@permission_required("backup.task.view")
def nas_diff_changes():
    """快照差量预览：比较两个快照目录，返回新增/修改/删除清单。

    Body::

        {"vendor": "snapshot_dir",
         "host": "root@192.168.220.171:22",   // 留空=平台本机路径
         "snapshot_root_tpl": "/mnt/nas/.snapshot/{snap}",
         "snap_a": "daily.0", "snap_b": "daily.1",
         "sub_path": "share/data", "limit": 2000000}

    说明：只读两棵树的元数据（大小+mtime），不读文件内容，PB 级也远快于
    `find+sha256sum` 全树哈希；厂商私有 API（SnapDiff/Changelist/diff_session）
    仍需真机联调，未实现时接口会明确报错而不是返回空清单。
    """
    p = request.get_json(silent=True) or {}
    vendor = (p.get("vendor") or nas_diff.SNAPSHOT_DIR_VENDOR).strip().lower()
    try:
        res = nas_diff.list_snapshot_changes(
            vendor,
            host=(p.get("host") or "").strip(),
            snapshot_root_tpl=(p.get("snapshot_root_tpl") or "").strip(),
            snap_a=(p.get("snap_a") or "").strip(),
            snap_b=(p.get("snap_b") or "").strip(),
            sub_path=(p.get("sub_path") or "").strip(),
            limit=int(p.get("limit") or 2000000),
            timeout=int(p.get("timeout") or 1800))
    except NotImplementedError as e:
        return jsonify({"ok": False, "error": str(e),
                        "vendor_api_required": True, "vendor": vendor}), 501
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:      # noqa: BLE001
        return jsonify({"ok": False, "error": "差量计算失败: %s"
                                             % (str(e) or type(e).__name__)}), 500
    return jsonify({"ok": True, **res})
