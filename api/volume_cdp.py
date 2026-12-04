# -*- coding: utf-8 -*-
"""卷级持续数据保护（Volume-level CDP）API。

- GET    /api/volume-cdp                  卷列表 + 汇总（含运行态、恢复点数）
- POST   /api/volume-cdp                  注册卷（name/source/interval_sec/keep_points）
- DELETE /api/volume-cdp/<id>             删除卷（停止 + 清台账）
- POST   /api/volume-cdp/<id>/start       开始持续捕获（后台线程，周期=interval_sec）
- POST   /api/volume-cdp/<id>/stop        停止持续捕获
- POST   /api/volume-cdp/<id>/capture     立即抓一个恢复点（不等周期）
- GET    /api/volume-cdp/<id>/points      恢复点列表（新→旧）
- POST   /api/volume-cdp/<id>/restore     恢复到任意时间点
                                          {point_id | at:"YYYY-MM-DD HH:MM:SS", target_path}

两种捕获模式（接口原样透出给前端展示，不夸大）：

- ``cdc``（默认）：每周期整卷读取 + 内容分块去重。RPO = 周期（最小 5s），
  零内核依赖，任何块设备/镜像文件都能用；
- ``io_thin``：**dm-thin 快照 + thin_delta 块差异**。每周期只建一个 thin
  快照（毫秒级元数据操作）并只读「两快照间变化的块」，RPO 可到 **1 秒**、
  写入放大仅为变化块。前置：受保护主机需装 Agent/纳管 SSH 且以 root 执行
  lvm2 命令；受保护卷必须是 thin LV，主机需有 thin-provisioning-tools。
  它依托内核自带的 device-mapper target，**不需要安装任何自研过滤驱动**。

恢复永远输出到**新文件**，绝不就地覆盖正在使用的卷（避免"恢复变事故"）。
"""
from flask import jsonify, request

from auth import login_required, permission_required, verify_code_gate
from core import volume_cdp
from . import api_bp


def _payload():
    return request.get_json(force=True, silent=True) or {}


@api_bp.route("/volume-cdp", methods=["GET"])
@login_required
def api_vcdp_list():
    return jsonify({
        "ok": True, **volume_cdp.status(),
        "implementation": "cdc_snapshot+io_thin",
        "capture_modes": [
            {"value": "cdc", "label": "周期快照（CDC 差分）",
             "rpo": "RPO = 周期（最小 %ds）" % volume_cdp.MIN_INTERVAL,
             "requirement": "无内核依赖，任何块设备/镜像文件"},
            {"value": "io_thin", "label": "IO 级（dm-thin 快照 + 块差异）",
             "rpo": "RPO = 快照周期（最小 1s），只传变化块",
             "requirement": "需受保护主机装 Agent/SSH(root) + thin LV + "
                            "thin-provisioning-tools；无需自研内核驱动"},
        ],
        "rpo_note": (
            "两种模式都真实可用：CDC 模式 RPO = 周期（最小 %ds）；"
            "IO 级模式用 dm-thin 快照做秒级恢复点（最小 1s），"
            "并按 thin_delta 只传变化块。IO 级不依赖自研内核过滤驱动，"
            "因此不牺牲「受保护主机不装自研驱动」这条运维底线。"
            % volume_cdp.MIN_INTERVAL),
    })


@api_bp.route("/volume-cdp", methods=["POST"])
@login_required
def api_vcdp_register():
    d = _payload()
    try:
        vol = volume_cdp.register(
            name=d.get("name") or "",
            source=d.get("source") or "",
            interval_sec=d.get("interval_sec") or volume_cdp.DEFAULT_INTERVAL,
            keep_points=d.get("keep_points") or volume_cdp.DEFAULT_KEEP,
            store_root=d.get("store_root") or "",
            # host 为空 = 平台本机卷；非空 = 纳管主机的远端卷（SSH 零 Agent）
            host=d.get("host") or "",
            snapshot_mode=d.get("snapshot_mode") or "auto",
            capture_mode=d.get("capture_mode") or "cdc")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:                      # noqa: BLE001
        return jsonify({"error": "注册卷失败: %s" % e}), 500
    return jsonify({"ok": True, "volume": vol}), 201


@api_bp.route("/volume-cdp/preflight", methods=["POST"])
@login_required
@permission_required("backup.task.view")
def volume_cdp_preflight():
    """注册预检：卷大小/类型/文件系统/快照方案/所需空间/首轮传输量。

    目的：让用户在点「开始保护」之前就知道会不会降级、要传多少，
    而不是跑了才发现 VG 空间不够（2026-11-28）。
    """
    from core import volume_cdp
    d = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(volume_cdp.preflight(
            d.get("host") or "", d.get("source") or "",
            d.get("snapshot_mode") or "auto",
            d.get("capture_mode") or "cdc"))
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 400


@api_bp.route("/volume-cdp/<int:vid>/bitmap", methods=["GET"])
@login_required
def volume_cdp_bitmap(vid):
    """恢复点位图（元数据位图）：块级索引，用于快速任意时间点恢复。"""
    from core import volume_cdp
    try:
        pid = request.args.get("point_id", type=int) or 0
        at = (request.args.get("at") or "").strip()
        if request.args.get("build") in ("1", "true", "yes"):
            return jsonify(volume_cdp.build_point_bitmap(vid, point_id=pid, at=at))
        return jsonify(volume_cdp.read_point_bitmap(vid, point_id=pid, at=at))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@api_bp.route("/volume-cdp/<int:vid>/mount", methods=["POST"])
@login_required
@permission_required("restore.run")
def volume_cdp_mount(vid):
    """挂载式即时恢复：恢复点 → raw → losetup + mount，直接读写文件（低 RTO）。"""
    from core import volume_cdp
    d = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(volume_cdp.mount_point(
            vid, point_id=int(d.get("point_id") or 0),
            at=(d.get("at") or "").strip(),
            mount_dir=(d.get("mount_dir") or "").strip(),
            readonly=bool(d.get("readonly", True))))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:300]}), 500


@api_bp.route("/volume-cdp/<int:vid>/umount", methods=["POST"])
@login_required
@permission_required("restore.run")
def volume_cdp_umount(vid):
    from core import volume_cdp
    d = request.get_json(force=True, silent=True) or {}
    try:
        return jsonify(volume_cdp.unmount_point(
            (d.get("mount_dir") or "").strip(),
            (d.get("loop_dev") or "").strip()))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)[:300]}), 500


@api_bp.route("/volume-cdp/<int:vid>", methods=["GET"])
@login_required
def api_vcdp_get(vid):
    vol = volume_cdp.get_volume(vid)
    if not vol:
        return jsonify({"error": "卷不存在"}), 404
    vol["running"] = int(vid) in volume_cdp._WORKERS
    vol["capturing"] = volume_cdp.is_capturing(int(vid))
    vol["points"] = volume_cdp.list_points(vid, limit=200)
    return jsonify({"ok": True, "volume": vol})


@api_bp.route("/volume-cdp/<int:vid>", methods=["DELETE"])
@login_required
def api_vcdp_delete(vid):
    try:
        return jsonify({"ok": True, **volume_cdp.delete_volume(vid)})
    except ValueError as e:
        return jsonify({"error": str(e)}), 404


@api_bp.route("/volume-cdp/<int:vid>/start", methods=["POST"])
@login_required
def api_vcdp_start(vid):
    try:
        return jsonify(volume_cdp.start(vid))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404


@api_bp.route("/volume-cdp/<int:vid>/stop", methods=["POST"])
@login_required
def api_vcdp_stop(vid):
    if not volume_cdp.get_volume(vid):
        return jsonify({"error": "卷不存在"}), 404
    return jsonify(volume_cdp.stop(vid))


@api_bp.route("/volume-cdp/<int:vid>/capture", methods=["POST"])
@login_required
def api_vcdp_capture(vid):
    """抓一个恢复点。

    默认**后台执行**并立即返回 202：几百 GB 的卷整卷读取+分块要跑很久，
    同步请求必然被浏览器/反代超时掐断（现场表现就是"点了没反应，最后报错，
    也没有详细日志"）。请求体传 ``{"sync": true}`` 可同步执行（自动化测试用）。
    """
    d = request.get_json(silent=True) or {}
    try:
        if d.get("sync"):
            return jsonify({"ok": True, **volume_cdp.capture_once(vid)})
        res = volume_cdp.capture_async(vid)
        return jsonify({"ok": True, **res}), (202 if res.get("accepted") else 200)
    except volume_cdp.CaptureBusy as e:
        # 同卷串行：不排队白等，直接告诉前端"本轮跳过"，并给出上一轮已跑多久
        return jsonify({"error": str(e), "skipped": True,
                        "hint": e.hint, "detail": str(e)}), 409
    except ValueError as e:
        return jsonify({"error": str(e), "detail": str(e)}), 404
    except Exception as e:                      # noqa: BLE001
        return jsonify({"error": "捕获失败: %s" % e, "detail": str(e)}), 500


@api_bp.route("/volume-cdp/<int:vid>/log", methods=["GET"])
@login_required
def api_vcdp_log(vid):
    """查看该卷最近一次捕获的详细日志（操作日志 + 失败原因 + 当前进度）。"""
    from core import oplog
    vol = volume_cdp.get_volume(vid)
    if not vol:
        return jsonify({"error": "卷不存在"}), 404
    path = str(vol.get("log_path") or "")
    text = oplog.read_path(path) if path else ""
    if not text:
        text = ("该卷还没有捕获日志文件（可能尚未捕获过，或旧版本创建的卷）。\n"
                "当前现场：状态=%s；消息=%s；失败原因=%s\n"
                % (vol.get("status"), vol.get("last_message") or "-",
                   vol.get("last_error") or "-"))
    return jsonify({"ok": True, "id": vid, "log_path": path, "text": text,
                    "status": vol.get("status"),
                    "capturing": volume_cdp.is_capturing(int(vid)),
                    "last_message": vol.get("last_message") or "",
                    "last_error": vol.get("last_error") or "",
                    "capture_mode": vol.get("capture_mode") or "cdc"})


@api_bp.route("/volume-cdp/<int:vid>/points", methods=["GET"])
@login_required
def api_vcdp_points(vid):
    if not volume_cdp.get_volume(vid):
        return jsonify({"error": "卷不存在"}), 404
    try:
        limit = max(1, min(1000, int(request.args.get("limit") or 100)))
    except (TypeError, ValueError):
        limit = 100
    return jsonify({"ok": True, "points": volume_cdp.list_points(vid, limit=limit)})


@api_bp.route("/volume-cdp/<int:vid>/restore", methods=["POST"])
@login_required
def api_vcdp_restore(vid):
    d = _payload()
    gate = verify_code_gate(d)
    if gate:
        return jsonify(gate[0]), gate[1]
    try:
        res = volume_cdp.restore_point(
            vid, at=(d.get("at") or "").strip(),
            point_id=int(d.get("point_id") or 0),
            target_path=(d.get("target_path") or "").strip(),
            verify=bool(d.get("verify", True)))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except RuntimeError as e:
        return jsonify({"error": str(e), "precheck": None}), 500
    except Exception as e:                      # noqa: BLE001
        return jsonify({"error": "恢复失败: %s" % e}), 500
    return jsonify({"ok": True, **res})
