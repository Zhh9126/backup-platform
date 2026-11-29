# -*- coding: utf-8 -*-
"""
ITSM 适配层：工单创建 / 审批 / 回调，支持多后端可插拔。

设计目标
--------
- 抽象基类 `ITSMAdapter` 统一对外接口：`create_ticket / query_status /
  approve_ticket / reject_ticket / callback`。
- `InternalITSMAdapter`：内置审批（默认后端，无需外部系统即可跑通）。
  工单创建后进入 open，由平台内 `approve_ticket/reject_ticket` 驱动；
  可通过 system_config.itsm_auto_approve 配置为 auto-approve 以便演示。
- `DingTalkITSMAdapter` / `ServiceNowITSMAdapter`：可插拔 stub。
  实现上述接口骨架：未配置真实凭证时降级为 internal（仅建本地工单 + 记录日志），
  绝不抛出未捕获异常；DEMO 模式下直接仿真外部审批（工单设为 approved）。
- 工厂 `get_itsm_adapter(system)` 按 system 返回对应适配器；默认 internal。

所有外部依赖（钉钉 / ServiceNow）均支持 DEMO_MODE 仿真兜底，保证无真实环境也能跑通自测。
"""
import json
import logging
from typing import Optional

import config
import core.models as models
import core.db as db


_logger = db.get_logger("itsm")

VALID_SYSTEMS = ("internal", "dingtalk", "servicenow")
VALID_REF_TYPES = ("clone", "migration", "drill")
VALID_TICKET_STATUS = ("open", "approved", "rejected", "closed")


def _auto_approve_enabled() -> bool:
    try:
        return bool(int(db.get_system_config("itsm_auto_approve") or 0))
    except Exception:
        return False


def _default_system() -> str:
    raw = db.get_system_config("itsm_system")
    if raw in VALID_SYSTEMS:
        return raw
    return "internal"


class ITSMAdapter:
    """ITSM 适配层抽象基类（统一契约）。

    子类需实现 create_ticket / query_status / approve_ticket / reject_ticket /
    callback。所有方法应捕获内部异常，避免向调用方抛出未捕获异常。
    """

    system = "internal"

    def create_ticket(self, ref_type: str, ref_id: Optional[int],
                      payload: dict = None) -> dict:
        raise NotImplementedError

    def query_status(self, ticket_id: int) -> str:
        raise NotImplementedError

    def approve_ticket(self, ticket_id: int, by: str = "admin") -> bool:
        raise NotImplementedError

    def reject_ticket(self, ticket_id: int, by: str = "admin") -> bool:
        raise NotImplementedError

    def callback(self, ticket_no: str, status: str,
                 payload: dict = None) -> None:
        """外部系统推送审批结果（预留入口，由外部 Webhook 调用）。"""
        raise NotImplementedError


class InternalITSMAdapter(ITSMAdapter):
    """内置审批适配器（默认后端，无需任何外部系统）。"""

    system = "internal"

    def create_ticket(self, ref_type: str, ref_id: Optional[int],
                      payload: dict = None) -> dict:
        if ref_type not in VALID_REF_TYPES:
            ref_type = "clone"
        status = "approved" if _auto_approve_enabled() else "open"
        tid = models.create_itsm_ticket({
            "system": "internal",
            "ref_type": ref_type,
            "ref_id": ref_id,
            "status": status,
            "payload": json.dumps(payload or {}, ensure_ascii=False),
        })
        ticket = models.get_itsm_ticket(tid)
        if status == "approved":
            _logger.info("[itsm] 内置工单 %s 已自动审批（itsm_auto_approve）", tid)
        else:
            _logger.info("[itsm] 内置工单 %s 已创建（ref=%s/%s）", tid, ref_type, ref_id)
        return ticket

    def query_status(self, ticket_id: int) -> str:
        t = models.get_itsm_ticket(ticket_id)
        return t["status"] if t else "open"

    def approve_ticket(self, ticket_id: int, by: str = "admin") -> bool:
        t = models.get_itsm_ticket(ticket_id)
        if not t:
            return False
        payload = {}
        try:
            payload = json.loads(t.get("payload") or "{}")
        except Exception:
            pass
        payload["approved_by"] = by
        models.update_itsm_ticket(ticket_id, {
            "status": "approved",
            "payload": json.dumps(payload, ensure_ascii=False),
        })
        _logger.info("[itsm] 工单 %s 已审批（by=%s）", ticket_id, by)
        return True

    def reject_ticket(self, ticket_id: int, by: str = "admin") -> bool:
        t = models.get_itsm_ticket(ticket_id)
        if not t:
            return False
        payload = {}
        try:
            payload = json.loads(t.get("payload") or "{}")
        except Exception:
            pass
        payload["rejected_by"] = by
        models.update_itsm_ticket(ticket_id, {
            "status": "rejected",
            "payload": json.dumps(payload, ensure_ascii=False),
        })
        _logger.info("[itsm] 工单 %s 已驳回（by=%s）", ticket_id, by)
        return True

    def callback(self, ticket_no: str, status: str,
                 payload: dict = None) -> None:
        """内部系统一般无需外部回调；此处按 ticket_no 更新对应工单状态。"""
        rows = db.query("SELECT * FROM itsm_tickets WHERE ticket_no=? ORDER BY id DESC",
                        (ticket_no,))
        if not rows:
            _logger.warning("[itsm] callback ticket_no=%s 未找到对应工单", ticket_no)
            return
        t = rows[0]
        if status in VALID_TICKET_STATUS:
            models.update_itsm_ticket(t["id"], {
                "status": status,
                "payload": json.dumps(payload or {}, ensure_ascii=False),
            })


class _ExternalError(RuntimeError):
    """外部工单系统调用失败（网络/鉴权/参数）。

    调用方一律**降级为本地工单并把原因写进 payload.external_error**：
    审批链路不能因为外部系统抖动而阻断克隆/迁移（可用性优先），
    但也绝不能让用户以为"外部工单已建"（真实性优先）。
    """


def _cfg(key: str, default: str = "") -> str:
    try:
        return db.get_system_config(key) or default
    except Exception:
        return default


def _http_json(method: str, url: str, payload=None, headers: dict = None,
               timeout: int = 10):
    """最小 JSON HTTP（标准库，离线可用）；非 2xx 抛 :class:`_ExternalError`。"""
    import urllib.error
    import urllib.request

    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    hdrs.update(headers or {})
    data = (json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None else None)
    req = urllib.request.Request(url, data=data, method=method.upper(),
                                 headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(text) if text.strip() else {})
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read(400).decode("utf-8", "replace")
        except Exception:
            pass
        raise _ExternalError("HTTP %s：%s"
                             % (e.code, (detail or str(e.reason))[:300]))
    except Exception as e:      # noqa: BLE001
        raise _ExternalError(str(e) or type(e).__name__)


_REF_LABELS = {"clone": "克隆库", "migration": "数据迁移", "drill": "容灾演练"}


class _ExternalITSMStub(ITSMAdapter):
    """外部系统（钉钉审批 / ServiceNow）适配层。

    2026-11-29 起由"纯骨架"升级为**真实建单**：
      * 已配置凭证 → 调用对方 OpenAPI 创建工单，``ticket_no`` 写对方单号；
      * 未配置 / 调用失败 → 降级本地工单，失败原因写进
        ``payload.external_error``（供页面与排障查看），绝不静默；
      * DEMO 模式 → 保持原语义：只建本地工单并按 itsm_auto_approve 置状态，
        **不发任何外部请求**（离线演示不能依赖公网）。

    审批结果回写：外部系统通过 ``POST /api/itsm/callback``（需配置
    ``itsm_callback_token``）或平台内审批按钮驱动，二者共用同一状态机。
    """

    system = "internal"
    display_name = "外部系统"

    def __init__(self, system: str):
        self.system = system

    def _configured(self) -> bool:
        """子类可重写：返回是否已配置真实凭证。缺省视为未配置。"""
        return False

    def _create_external(self, ref_type: str, ref_id: Optional[int],
                         payload: dict) -> dict:
        """子类实现：返回 ``{"ticket_no": "...", "detail": {...}}``。"""
        raise _ExternalError("%s 未实现外部建单" % self.display_name)

    def create_ticket(self, ref_type: str, ref_id: Optional[int],
                      payload: dict = None) -> dict:
        if ref_type not in VALID_REF_TYPES:
            ref_type = "clone"
        payload = payload or {}
        external, err = None, ""
        if config.DEMO_MODE == "off" and self._configured():
            try:
                external = self._create_external(ref_type, ref_id, payload)
            except _ExternalError as e:
                err = str(e)[:300]
                _logger.warning("[itsm] %s 建单失败，降级为本地工单：%s",
                                self.display_name, err)
            except Exception as e:      # noqa: BLE001 —— 外部系统异常不外溢
                err = "%s" % (str(e) or type(e).__name__)[:300]
                _logger.warning("[itsm] %s 建单异常，降级为本地工单：%s",
                                self.display_name, err)
        if external:
            body = dict(payload)
            body["external"] = external
            tid = models.create_itsm_ticket({
                "system": self.system,
                "ref_type": ref_type,
                "ref_id": ref_id,
                "status": "open",
                "ticket_no": str(external.get("ticket_no") or ""),
                "payload": json.dumps(body, ensure_ascii=False),
            })
            _logger.info("[itsm] %s 工单已创建（外部单号 %s，本地 id=%s）",
                         self.display_name, external.get("ticket_no"), tid)
            return models.get_itsm_ticket(tid)

        auto = config.DEMO_MODE != "off" or _auto_approve_enabled()
        status = "approved" if auto else "open"
        body = dict(payload)
        if err:
            body["external_error"] = err
        tid = models.create_itsm_ticket({
            "system": self.system,
            "ref_type": ref_type,
            "ref_id": ref_id,
            "status": status,
            "payload": json.dumps(body, ensure_ascii=False),
        })
        _logger.info("[itsm] %s 工单 %s 已创建（本地降级，status=%s%s）",
                     self.display_name, tid, status,
                     "，原因: " + err if err else "，未配置外部凭证")
        return models.get_itsm_ticket(tid)

    def query_status(self, ticket_id: int) -> str:
        t = models.get_itsm_ticket(ticket_id)
        return t["status"] if t else "open"

    def approve_ticket(self, ticket_id: int, by: str = "admin") -> bool:
        # 外部系统：真实环境应由对方回调驱动；此处兼容平台内审批入口
        return InternalITSMAdapter().approve_ticket(ticket_id, by)

    def reject_ticket(self, ticket_id: int, by: str = "admin") -> bool:
        return InternalITSMAdapter().reject_ticket(ticket_id, by)

    def callback(self, ticket_no: str, status: str,
                 payload: dict = None) -> None:
        """外部系统推送审批结果入口（Webhook）。"""
        rows = db.query("SELECT * FROM itsm_tickets WHERE ticket_no=? ORDER BY id DESC",
                        (ticket_no,))
        if not rows:
            _logger.warning("[itsm] %s callback ticket_no=%s 未找到对应工单",
                            self.display_name, ticket_no)
            return
        if status in VALID_TICKET_STATUS:
            models.update_itsm_ticket(rows[0]["id"], {
                "status": status,
                "payload": json.dumps(payload or {}, ensure_ascii=False),
            })
            _logger.info("[itsm] %s callback 工单 %s -> %s",
                         self.display_name, rows[0]["id"], status)


class DingTalkITSMAdapter(_ExternalITSMStub):
    """钉钉审批（OA 审批实例）：``accessToken`` → ``processInstances``。

    配置（系统设置 / ``POST /api/itsm/config``）：
      ``dingtalk_app_key`` / ``dingtalk_app_secret`` / ``dingtalk_process_code``
      ``dingtalk_originator_user_id``（发起人 userId，必填）
      ``dingtalk_dept_id``（默认 1）、``dingtalk_api_base``（默认官方域名，
        私有网关/联调可指向自建）、``dingtalk_form_components``（自定义表单
        JSON，留空则用「标题 + 摘要」两栏）
    """

    system = "dingtalk"
    display_name = "钉钉审批"

    def __init__(self):
        super().__init__(self.system)

    def _configured(self) -> bool:
        return bool(_cfg("dingtalk_app_key") and _cfg("dingtalk_app_secret")
                    and _cfg("dingtalk_process_code"))

    def _create_external(self, ref_type: str, ref_id, payload: dict) -> dict:
        base = (_cfg("dingtalk_api_base") or "https://api.dingtalk.com").rstrip("/")
        _, tok = _http_json("POST", base + "/v1.0/oauth2/accessToken",
                            {"appKey": _cfg("dingtalk_app_key"),
                             "appSecret": _cfg("dingtalk_app_secret")})
        token = tok.get("accessToken") or tok.get("access_token")
        if not token:
            raise _ExternalError("获取 accessToken 失败：%s" % str(tok)[:200])
        originator = _cfg("dingtalk_originator_user_id")
        if not originator:
            raise _ExternalError("未配置 dingtalk_originator_user_id"
                                 "（审批发起人 userId，钉钉必填）")
        label = _REF_LABELS.get(ref_type, ref_type)
        form = None
        raw_form = _cfg("dingtalk_form_components")
        if raw_form:
            try:
                parsed = json.loads(raw_form)
                if isinstance(parsed, list):
                    form = parsed
            except Exception:      # noqa: BLE001
                form = None
        if form is None:
            form = [
                {"name": "标题",
                 "value": "%s审批申请 序号 %s" % (label, ref_id)},
                {"name": "摘要",
                 "value": json.dumps(payload or {}, ensure_ascii=False)[:900]},
            ]
        body = {
            "processCode": _cfg("dingtalk_process_code"),
            "originatorUserId": originator,
            "deptId": int(_cfg("dingtalk_dept_id") or 1),
            "formComponents": form,
        }
        _, res = _http_json("POST", base + "/v1.0/workflow/processInstances",
                            body, headers={"x-acs-dingtalk-access-token": token})
        inst = res.get("instanceId") or res.get("id") or res.get("processInstanceId")
        if not inst:
            raise _ExternalError("钉钉创建审批实例失败：%s" % str(res)[:200])
        return {"ticket_no": str(inst), "detail": res}


class ServiceNowITSMAdapter(_ExternalITSMStub):
    """ServiceNow Table API 建单（默认 ``change_request``）。

    配置：``servicenow_endpoint``（实例根地址，如
    ``https://xxx.service-now.com``）、``servicenow_username`` /
    ``servicenow_password``（Basic）或 ``servicenow_token``（Bearer），
    可选 ``servicenow_table``（默认 change_request）、``servicenow_group``。
    """

    system = "servicenow"
    display_name = "ServiceNow"

    def __init__(self):
        super().__init__(self.system)

    def _configured(self) -> bool:
        return bool(_cfg("servicenow_endpoint")
                    and (_cfg("servicenow_token") or _cfg("servicenow_username")))

    def _create_external(self, ref_type: str, ref_id, payload: dict) -> dict:
        import base64

        base = _cfg("servicenow_endpoint").rstrip("/")
        if not base:
            raise _ExternalError("未配置 servicenow_endpoint")
        table = _cfg("servicenow_table") or "change_request"
        headers = {}
        tok = _cfg("servicenow_token")
        if tok:
            headers["Authorization"] = "Bearer " + tok
        elif _cfg("servicenow_username"):
            headers["Authorization"] = "Basic " + base64.b64encode(
                ("%s:%s" % (_cfg("servicenow_username"),
                            _cfg("servicenow_password"))).encode()).decode()
        label = _REF_LABELS.get(ref_type, ref_type)
        body = {
            "short_description": "%s审批申请 序号 %s" % (label, ref_id),
            "description": json.dumps(payload or {}, ensure_ascii=False)[:4000],
            "category": "Database",
        }
        group = _cfg("servicenow_group")
        if group:
            body["assignment_group"] = group
        _, res = _http_json("POST", base + "/api/now/table/" + table, body,
                            headers=headers)
        result = (res or {}).get("result") or {}
        no = result.get("number") or result.get("sys_id")
        if not no:
            raise _ExternalError("ServiceNow 建单返回缺少 number/sys_id：%s"
                                 % str(res)[:200])
        return {"ticket_no": str(no), "detail": result}


_ADAPTERS = {
    "internal": InternalITSMAdapter,
    "dingtalk": DingTalkITSMAdapter,
    "servicenow": ServiceNowITSMAdapter,
}


def get_itsm_adapter(system: str = None) -> ITSMAdapter:
    """按 system 返回对应 ITSM 适配器；缺省取 system_config.itsm_system（internal）。"""
    system = system or _default_system()
    if system not in _ADAPTERS:
        system = "internal"
    return _ADAPTERS[system]()
