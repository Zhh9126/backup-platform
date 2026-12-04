# -*- coding: utf-8 -*-
"""Windows 客户端目录防护 API（防删除 / 防勒索，零安装）。

- ``GET  /api/win-protect/hosts``            Windows 主机（SSH 纳管 + Agent 两条通道）
- ``GET  /api/win-protect/rules``            防护规则
- ``POST /api/win-protect/rules``            新增规则（可同时下发）
- ``DELETE /api/win-protect/rules/<id>``     删除规则（不自动解除，需显式解除）
- ``POST /api/win-protect/apply``            下发防护（body: host_ref/paths/mode）
- ``POST /api/win-protect/remove``           解除防护
- ``POST /api/win-protect/check``            核查主机侧真实状态

主机引用 ``host_ref``：``s:<id>`` = SSH 纳管主机，``a:<id>`` = Agent 主机
（仅装 Agent、未开 SSH 的 Windows 也可下发）；只传纯数字 ``host_id`` 时按 SSH 处理。
"""
from __future__ import annotations

from flask import jsonify, request

from auth import login_required
from core import win_protect as wp
from core import ssh_hosts
from . import api_bp, contract

_PARAM = "AIDBM-1001"
_NOT_FOUND = "AIDBM-1004"
_EXEC = "AIDBM-5001"


def _body() -> dict:
    b = request.get_json(silent=True)
    return b if isinstance(b, dict) else {}


def _paths(b: dict) -> list[str]:
    raw = b.get("paths")
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x).strip()]
    return [x.strip() for x in str(raw or "").splitlines() if x.strip()]


def _ref(b: dict) -> str:
    """主机引用：``s:<id>``（SSH 纳管）/ ``a:<id>``（Agent）。

    兼容旧前端：只传 host_id（纯数字）时按 SSH 主机处理。
    """
    return str(b.get("host_ref") or b.get("host_id") or "").strip()


def _call(fn, *a, **kw):
    try:
        return jsonify({"ok": True, "data": fn(*a, **kw)})
    except wp.WinProtectError as e:
        return contract.error_response(_PARAM, str(e))
    except Exception as e:
        return contract.error_response(_EXEC, "执行失败: %s" % str(e)[:300])


@api_bp.route("/win-protect/hosts", methods=["GET"])
@login_required
def wp_hosts():
    """可下发防护的 Windows 主机：SSH 纳管主机 + Agent 主机（两条通道）。"""
    from core import agent_hosts
    items = []
    try:
        for h in ssh_hosts.list_hosts():
            if (h.get("os_type") or "").lower() != "windows":
                continue
            items.append({"ref": "s:%s" % h.get("id"), "kind": "ssh",
                          "id": h.get("id"), "name": h.get("name"),
                          "hostname": h.get("hostname"), "port": h.get("port"),
                          "os_type": "windows", "channel": "SSH",
                          "status": h.get("last_status") or ""})
    except Exception as e:                              # noqa: BLE001
        return contract.error_response(_EXEC, "读取主机失败: %s" % str(e)[:200])
    try:
        for a in agent_hosts.list_hosts():
            if not a.get("enabled", 1):
                continue
            osv = wp.agent_os(a)
            if osv == "linux":
                continue        # 明确自报非 Windows 的 Agent 不列入（避免误下发）
            items.append({"ref": "a:%s" % a.get("id"), "kind": "agent",
                          "id": a.get("id"),
                          "name": a.get("name") or a.get("hostname"),
                          "hostname": a.get("hostname"),
                          "port": a.get("port"), "os_type": osv or "",
                          "channel": "Agent",
                          "status": a.get("last_status") or ""})
    except Exception:                                   # noqa: BLE001
        pass                # Agent 表读取失败不影响 SSH 主机列表
    return jsonify({"ok": True, "items": items, "total": len(items)})


@api_bp.route("/win-protect/rules", methods=["GET"])
@login_required
def wp_rules():
    return jsonify({"ok": True, "items": wp.list_rules(),
                    "total": len(wp.list_rules())})


@api_bp.route("/win-protect/rules", methods=["POST"])
@login_required
def wp_add_rule():
    b = _body()
    ref = _ref(b)
    if not ref:
        return contract.error_response(_PARAM, "缺少必填项: host_ref（s:<id> 或 a:<id>）")
    ps = _paths(b)
    if not ps:
        return contract.error_response(_PARAM, "缺少必填项: paths")
    try:
        ids = [wp.add_rule(ref, p, b.get("mode") or "cfa",
                           b.get("allowed_apps") or []) for p in ps]
    except wp.WinProtectError as e:
        return contract.error_response(_PARAM, str(e))
    except Exception as e:
        return contract.error_response(_EXEC, "保存规则失败: %s" % str(e)[:300])
    out = {"ids": ids}
    if b.get("apply_now"):
        res = _call(wp.apply, ref, ps, b.get("mode") or "cfa",
                    b.get("allowed_apps") or [])
        if res.status_code != 200:
            return res
        out["apply"] = res.get_json().get("data")
    return jsonify({"ok": True, "data": out}), 201


@api_bp.route("/win-protect/rules/<int:rid>", methods=["DELETE"])
@login_required
def wp_del_rule(rid):
    try:
        wp.delete_rule(rid)
    except Exception as e:
        return contract.error_response(_EXEC, "删除失败: %s" % str(e)[:200])
    return jsonify({"ok": True, "message": "规则已删除（主机侧防护需单独解除）"})


@api_bp.route("/win-protect/apply", methods=["POST"])
@login_required
def wp_apply():
    b = _body()
    ref = _ref(b)
    if not ref:
        return contract.error_response(_PARAM, "缺少必填项: host_ref（s:<id> 或 a:<id>）")
    return _call(wp.apply, ref, _paths(b),
                 b.get("mode") or "cfa", b.get("allowed_apps") or [])


@api_bp.route("/win-protect/remove", methods=["POST"])
@login_required
def wp_remove():
    b = _body()
    ref = _ref(b)
    if not ref:
        return contract.error_response(_PARAM, "缺少必填项: host_ref（s:<id> 或 a:<id>）")
    return _call(wp.remove, ref, _paths(b), b.get("mode") or "cfa")


@api_bp.route("/win-protect/check", methods=["POST"])
@login_required
def wp_check():
    b = _body()
    ref = _ref(b)
    if not ref:
        return contract.error_response(_PARAM, "缺少必填项: host_ref（s:<id> 或 a:<id>）")
    return _call(wp.check, ref, _paths(b))
