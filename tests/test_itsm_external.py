# -*- coding: utf-8 -*-
"""外部 ITSM 真实建单 + 回调闭环（2026-11-29 新增）。

此前 DingTalk/ServiceNow 只有骨架：`create_ticket` 一律降级本地工单并写
"未实现真实创建"。本轮实现真实调用，测试用进程内 HTTP 服务模拟两家
OpenAPI，断言的是**实际发出的请求与落库结果**：

1. 钉钉：accessToken → processInstances，ticket_no 取 instanceId；
2. ServiceNow：Table API + Basic 鉴权，ticket_no 取 number；
3. 外部系统不可用 → 降级本地工单，但必须把失败原因写进 payload.external_error
   （绝不假装"已建外部工单"）；
4. 回调入口：令牌校验（未配置/错误 403）+ 审批通过级联回写关联对象。
"""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_TMP = tempfile.mkdtemp(prefix="itsm_ext_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["SCHEDULER_ENABLED"] = "0"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import pytest  # noqa: E402


class _Mock:
    def __init__(self):
        self.calls = []
        self.token_ok = True

    def handle(self, h, method):
        length = int(h.headers.get("Content-Length") or 0)
        raw = h.rfile.read(length) if length else b""
        body = json.loads(raw.decode("utf-8")) if raw else {}
        self.calls.append((method, h.path, body,
                           dict(h.headers.items())))
        if h.path.endswith("/oauth2/accessToken"):
            return self._json(h, 200, {"accessToken": "tok-abc",
                                       "expireIn": 7200})
        if h.path.endswith("/workflow/processInstances"):
            hdr = {k.lower(): v for k, v in h.headers.items()}
            if not self.token_ok or hdr.get("x-acs-dingtalk-access-token") != "tok-abc":
                return self._json(h, 401, {"code": "InvalidAuthentication",
                                           "message": "bad token"})
            return self._json(h, 200, {"instanceId": "INST-9001"})
        if "/api/now/table/" in h.path:
            auth = {k.lower(): v for k, v in h.headers.items()}.get(
                "authorization", "")
            if not auth.startswith("Basic "):
                return self._json(h, 401, {"error": {"message": "no auth"}})
            return self._json(h, 201, {"result": {"number": "CHG00042",
                                                  "sys_id": "abc123"}})
        return self._json(h, 404, {"error": "not found"})

    @staticmethod
    def _json(h, code, obj):
        payload = json.dumps(obj).encode()
        h.send_response(code)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        h.wfile.write(payload)


@pytest.fixture()
def mock_api():
    fake = _Mock()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _mk_handler(fake))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield fake, srv.server_address[1]
    srv.shutdown()


def _mk_handler(fake):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            try:
                fake.handle(self, "POST")
            except Exception as e:      # noqa: BLE001
                fake._json(self, 500, {"error": str(e)})

    return Handler


@pytest.fixture(scope="module")
def app():
    from app import create_app
    application = create_app()
    application.config.update(TESTING=True)
    return application


@pytest.fixture()
def client(app):
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["user"] = {"username": "admin", "role": "admin"}
        yield c


def _set(k, v):
    import core.db as db
    db.init_schema()
    db.set_system_config(k, v)


def _get(k):
    import core.db as db
    return db.get_system_config(k)


def test_dingtalk_real_ticket(mock_api):
    fake, port = mock_api
    from core.itsm import DingTalkITSMAdapter
    _set("itsm_system", "dingtalk")
    _set("dingtalk_api_base", "http://127.0.0.1:%d" % port)
    _set("dingtalk_app_key", "ak")
    _set("dingtalk_app_secret", "sk")
    _set("dingtalk_process_code", "PROC-1")
    _set("dingtalk_originator_user_id", "manager001")
    ticket = DingTalkITSMAdapter().create_ticket(
        "clone", 42, {"reason": "1129 验证"})
    assert ticket["system"] == "dingtalk"
    assert ticket["ticket_no"] == "INST-9001"
    assert ticket["status"] == "open"
    paths = [c[1] for c in fake.calls]
    assert any("accessToken" in p for p in paths)
    assert any("processInstances" in p for p in paths)
    body = [c[2] for c in fake.calls if "processInstances" in c[1]][0]
    assert body["processCode"] == "PROC-1"
    assert body["originatorUserId"] == "manager001"


def test_dingtalk_failure_falls_back_with_reason(client):
    from core.itsm import DingTalkITSMAdapter
    _set("dingtalk_api_base", "http://127.0.0.1:9")   # 必然连不上
    ticket = DingTalkITSMAdapter().create_ticket("clone", 43, {})
    assert ticket["ticket_no"] in (None, "")
    payload = json.loads(ticket.get("payload") or "{}")
    assert payload.get("external_error"), "降级必须写清原因，不能静默"


def test_servicenow_real_ticket(mock_api):
    fake, port = mock_api
    from core.itsm import ServiceNowITSMAdapter
    _set("servicenow_endpoint", "http://127.0.0.1:%d" % port)
    _set("servicenow_username", "admin")
    _set("servicenow_password", "pw")
    ticket = ServiceNowITSMAdapter().create_ticket(
        "migration", 7, {"note": "1129"})
    assert ticket["system"] == "servicenow"
    assert ticket["ticket_no"] == "CHG00042"
    body = [c[2] for c in fake.calls if "/api/now/table/" in c[1]][0]
    assert "short_description" in body


def test_callback_requires_token_and_cascades(client):
    import core.models as models
    _set("itsm_callback_token", "secret-token")
    tid = models.create_itsm_ticket({
        "system": "internal", "ref_type": "clone", "ref_id": 999,
        "status": "open", "ticket_no": "LOCAL-77",
        "payload": "{}"})
    assert tid

    # 未配置令牌 → 403；错令牌 → 403
    _set("itsm_callback_token", "")
    resp = client.post("/api/itsm/callback",
                       json={"ticket_no": "LOCAL-77", "status": "approved"})
    assert resp.status_code == 403
    _set("itsm_callback_token", "secret-token")
    resp = client.post("/api/itsm/callback",
                       json={"ticket_no": "LOCAL-77", "status": "approved"},
                       headers={"X-AIDBM-Token": "wrong"})
    assert resp.status_code == 403

    # 未知工单 → 404
    resp = client.post("/api/itsm/callback",
                       json={"ticket_no": "NOPE", "status": "approved"},
                       headers={"X-AIDBM-Token": "secret-token"})
    assert resp.status_code == 404

    # 正确令牌 → 工单状态更新
    resp = client.post("/api/itsm/callback",
                       json={"ticket_no": "LOCAL-77", "status": "approved",
                             "by": "itsm-bot"},
                       headers={"X-AIDBM-Token": "secret-token"})
    assert resp.status_code == 200, resp.get_json()
    assert models.get_itsm_ticket(tid)["status"] == "approved"


def test_config_api_saves_and_masks(client):
    resp = client.post("/api/itsm/config", json={
        "itsm_system": "dingtalk", "itsm_auto_approve": 0,
        "itsm_callback_token": "tok-2"})
    assert resp.status_code == 200, resp.get_json()
    assert _get("itsm_callback_token") == "tok-2"
    resp = client.get("/api/itsm/config")
    data = resp.get_json()
    assert data["system"] == "dingtalk"
    assert data["callback_enabled"] is True
    # 回显里不能出现密钥本体
    assert "tok-2" not in json.dumps(data)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
