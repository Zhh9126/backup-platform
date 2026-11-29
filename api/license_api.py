# -*- coding: utf-8 -*-
"""AIDBM 系统授权与纳管配额 API。"""
import logging
from flask import jsonify, request

from api import api_bp
from auth import login_required
from core import license

logger = logging.getLogger("aidbm.license_api")


@api_bp.route("/system/license", methods=["GET"])
@login_required
def get_system_license():
    """获取当前系统授权状态与纳管配额使用情况。"""
    try:
        info = license.get_license_info()
        quotas = license.get_quotas()
        return jsonify({
            "code": 0,
            "data": {
                "license": info,
                "quotas": quotas,
                "server_view": license.server_view(),
            }
        })
    except Exception as e:
        logger.error("获取授权状态失败: %s", e)
        return jsonify({"code": 500, "error": f"获取授权信息异常: {e}"}), 500


@api_bp.route("/system/license/edition", methods=["POST"])
@login_required
def set_license_edition():
    """切换版本模式：社区版 / 专业版（未授权体验）。

    规则（诚实口径）：
    - 已录入商业授权码 → 恒为企业永久版，该开关不生效（返回时说明）；
    - 未授权时可选 community（受每类限额）或 professional（解除限额，但徽标
      显示「专业版（未授权）」，不会伪装成已授权）。
    """
    data = request.get_json(silent=True) or {}
    mode = data.get("edition") or data.get("mode")
    try:
        applied = license.set_edition_mode(mode)
        info = license.get_license_info()
        note = ""
        if info.get("is_licensed"):
            note = "已录入商业授权码，版本恒为企业永久版；版本开关仅对未授权环境生效"
        elif applied == license.EDITION_PROFESSIONAL:
            note = "专业版（未授权体验）：限额已解除；正式对外使用请录入商业授权码"
        return jsonify({
            "code": 0,
            "data": {"edition_mode": applied, "license": info,
                     "quotas": license.get_quotas(),
                     "server_view": license.server_view()},
            "note": note,
        })
    except ValueError as e:
        return jsonify({"code": 400, "error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        logger.error("切换版本失败: %s", e)
        return jsonify({"code": 500, "error": "切换版本失败: %s" % e}), 500


@api_bp.route("/system/license/servers", methods=["GET"])
@login_required
def get_license_servers():
    """按 distinct host 的授权计量视图（同一服务器多任务只占一个名额）。"""
    try:
        return jsonify({"code": 0, "data": license.server_view()})
    except Exception as e:
        logger.error("获取服务器计量视图失败: %s", e)
        return jsonify({"code": 500, "error": str(e)}), 500


@api_bp.route("/system/license/mac", methods=["GET"])
@login_required
def get_system_mac():
    """获取当前服务器物理网卡 MAC 地址。"""
    return jsonify({
        "code": 0,
        "primary_mac": license.get_primary_mac(),
        "local_macs": license.get_local_mac_addresses(),
    })


@api_bp.route("/system/license/activate", methods=["POST"])
@login_required
def activate_system_license():
    """激活与当前服务器物理 MAC 绑定的永久企业授权码。"""
    data = request.get_json(silent=True) or {}
    code = (data.get("license_code") or "").strip()
    if not code:
        return jsonify({"code": 400, "error": "请输入授权码"}), 400

    try:
        res = license.activate_license(code)
        return jsonify({
            "code": 0,
            "msg": "企业永久授权激活成功！所有模块已解除纳管配额限制，无上限使用。",
            "data": res,
            "quotas": license.get_quotas(),
        })
    except license.LicenseError as le:
        return jsonify({"code": 400, "error": str(le)}), 400
    except Exception as e:
        logger.exception("激活授权异常: %s", e)
        return jsonify({"code": 500, "error": f"授权激活失败: {e}"}), 500


@api_bp.route("/system/license/deactivate", methods=["POST"])
@login_required
def deactivate_system_license():
    """注销当前商业授权，恢复至社区免费版。"""
    try:
        license.deactivate_license()
        return jsonify({
            "code": 0,
            "msg": "已注销当前授权，系统已恢复为社区免费版（各模块限制最多纳管 5 个）。",
            "data": license.get_license_info(),
            "quotas": license.get_quotas(),
        })
    except Exception as e:
        return jsonify({"code": 500, "error": f"注销授权失败: {e}"}), 500

