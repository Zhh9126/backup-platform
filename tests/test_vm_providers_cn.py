# -*- coding: utf-8 -*-
"""国产私有云 VM Provider（FusionCompute / 深信服 HCI / H3C CAS）契约测试。

说明（诚实边界）
--------------
本文件用**本地 HTTP mock** 校验代码链路：登录握手、会话凭据透传、
候选路径探测、响应解析、能力拒绝。mock 的响应结构严格按各厂商公开资料
构造，因此它能证明「代码逻辑正确」，**不能替代真机验证** —— 现场仍需
按 provider 文档的 L1/L2 分级跑真实环境。
"""
import contextlib
import hashlib
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CODEBUDDY_SAFE_DELETE_ENABLED", "0")

from core.vm.providers import (  # noqa: E402
    PLANNED_PLATFORMS, PROVIDER_IDS, get_provider_class,
)
from core.vm.providers.h3c_cas import H3CCASProvider  # noqa: E402
from core.vm.providers.fusioncompute import FusionComputeProvider  # noqa: E402
from core.vm.providers.sangfor_hci import SangforHCIProvider  # noqa: E402
from core.vm.types import VMProviderError  # noqa: E402


class _FakeAPI:
    """极简 mock API：routes[(method, path)] = (status, headers, body) 或 callable。"""

    def __init__(self):
        self.routes = {}
        self.log = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
                rec = {"method": self.command, "path": self.path, "body": body,
                       "headers": {k.lower(): v for k, v in self.headers.items()}}
                outer.log.append(rec)
                entry = outer.routes.get((self.command, self.path))
                if entry is None:
                    entry = outer.routes.get((self.command, urlparse(self.path).path))
                if entry is None:
                    return self._send(404, {}, '{"error": "not found"}')
                status, headers, payload = entry(rec) if callable(entry) else entry
                self._send(status, headers, payload)

            def _send(self, status, headers, payload):
                data = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = _handle

            def log_message(self, *args):
                return

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@contextlib.contextmanager
def fake_api():
    srv = _FakeAPI()
    try:
        yield srv
    finally:
        srv.close()


def _hv(port, **extra):
    cfg = {"api_base": "http://127.0.0.1:%d" % port}
    cfg.update(extra)
    return {"host": "127.0.0.1", "port": port, "username": "admin",
            "password": "Hidden@123", "extra_config": json.dumps(cfg)}


# ---------------- 注册表 ----------------
def test_cn_providers_registered():
    for pid in ("fusioncompute", "sangfor_hci", "h3c_cas"):
        assert pid in PROVIDER_IDS
        assert get_provider_class(pid) is not None
    names = [p["name"] for p in PLANNED_PLATFORMS]
    assert not any("FusionCompute" in n or "深信服" in n or "CAS" in n for n in names)


def test_caps_honest():
    for pid in ("fusioncompute", "sangfor_hci", "h3c_cas"):
        caps = get_provider_class(pid)({"host": "127.0.0.1"}).capabilities()
        assert caps.incremental is False
        assert caps.snapshot is False
        assert "仅接入控制面" in caps.notes


def test_data_plane_rejected():
    for pid in ("fusioncompute", "sangfor_hci", "h3c_cas"):
        p = get_provider_class(pid)({"host": "127.0.0.1"})
        for name, args in (("backup_full", ("vm-1",)),
                           ("backup_incremental", ("vm-1",)),
                           ("restore_in_place", (None,)),
                           ("clone_to_new_vm", (None, None))):
            try:
                getattr(p, name)(*args)
                raise AssertionError("%s.%s 未拒绝" % (pid, name))
            except VMProviderError:
                pass


# ---------------- 华为 FusionCompute ----------------
def test_fusioncompute_login_sha256_token_and_list():
    with fake_api() as s:
        s.routes[("POST", "/service/session")] = (
            200, {"X-Auth-Token": "tok-fc"}, "{}")
        s.routes[("GET", "/service/sites")] = (200, {}, json.dumps(
            {"sites": [{"uri": "/service/sites/1", "name": "default"}]}))
        s.routes[("GET", "/service/sites/1/vms")] = (200, {}, json.dumps({"vms": [
            {"uuid": "vm-1", "name": "web-01", "status": "running",
             "vmConfig": {"cpu": {"quantity": 4}, "memory": {"quantity": 8192}}},
            {"uuid": "vm-2", "name": "db-01", "status": "stopped",
             "vmConfig": {"cpu": {"quantity": 8}, "memory": {"quantity": 16384}}},
        ]}))
        p = FusionComputeProvider(_hv(s.port))
        ok, msg = p.connect()
        assert ok, msg
        assert "2 台" in msg

        vms = p.list_vms()
        assert [v.ref for v in vms] == ["vm-1", "vm-2"]
        assert vms[0].cpu == 4 and vms[0].memory_mb == 8192
        assert vms[0].power_state == "running"
        assert vms[1].power_state == "stopped"

        # 密码必须以 sha256 传输，且业务请求带 X-Auth-Token
        login = [r for r in s.log if r["path"] == "/service/session"][0]
        expect = hashlib.sha256("Hidden@123".encode("utf-8")).hexdigest()
        assert expect in login["body"]
        assert "Hidden@123" not in login["body"]
        vms_req = [r for r in s.log if r["path"] == "/service/sites/1/vms"][0]
        assert vms_req["headers"].get("x-auth-token") == "tok-fc"


def test_fusioncompute_login_without_credential_reports_clearly():
    with fake_api() as s:
        s.routes[("POST", "/service/session")] = (200, {}, "{}")
        p = FusionComputeProvider(_hv(s.port))
        ok, msg = p.connect()
        assert not ok
        assert "登录未返回会话凭据" in msg


def test_fusioncompute_auth_failure_hint():
    with fake_api() as s:
        s.routes[("POST", "/service/session")] = (401, {}, '{"error":"bad pwd"}')
        p = FusionComputeProvider(_hv(s.port))
        ok, msg = p.connect()
        assert not ok
        assert "401" in msg and "账号或密码不匹配" in msg


# ---------------- 深信服 HCI ----------------
def test_sangfor_flatten_grouped_vms_and_cookie():
    with fake_api() as s:
        s.routes[("POST", "/vapi/extjs/login")] = (
            200, {"Set-Cookie": "JSESSIONID=sg-abc; Path=/"}, '{"success": 1}')
        s.routes[("GET", "/vapi/extjs/cluster/vms")] = (200, {}, json.dumps({
            "success": 1,
            "data": [{
                "name": "cluster-a", "direct_vm_num": 2,
                "data": [
                    {"name": "vm-a", "pid": "1001", "hstatus": 1,
                     "mem_total": 4294967296, "hostname": "10.0.0.1"},
                    {"name": "vm-b", "pid": "1002", "hstatus": 0,
                     "mem_total": 2147483648, "hostname": "10.0.0.2"},
                ]}],
        }))
        p = SangforHCIProvider(_hv(s.port))
        ok, msg = p.connect()
        assert ok, msg
        assert "2 台" in msg

        vms = p.list_vms()
        assert [v.name for v in vms] == ["vm-a", "vm-b"]
        assert vms[0].memory_mb == 4096
        assert vms[0].power_state == "running"
        assert vms[1].power_state == "stopped"
        assert vms[0].ref == "1001"
        vms_req = [r for r in s.log if "/cluster/vms" in r["path"]][0]
        assert "JSESSIONID=sg-abc" in vms_req["headers"].get("cookie", "")


# ---------------- 新华三 CAS ----------------
def test_h3c_candidate_path_probe():
    with fake_api() as s:
        s.routes[("POST", "/cas/login")] = (
            200, {"Set-Cookie": "JSESSIONID=cas-xyz; Path=/"}, '{"code": 0}')
        s.routes[("GET", "/api/v1/vms")] = (404, {}, '{"error": "no route"}')
        s.routes[("GET", "/api/v1/vm")] = (200, {}, json.dumps({"data": [
            {"uuid": "cas-1", "name": "cas-01", "status": "running",
             "cpu": 2, "memory": 4096}]}))
        p = H3CCASProvider(_hv(s.port))
        ok, msg = p.connect()
        assert ok, msg
        vms = p.list_vms()
        assert len(vms) == 1
        assert vms[0].ref == "cas-1" and vms[0].power_state == "running"
        # 首选的 /api/v1/vms 返回 404 后自动回退到 /api/v1/vm
        tried = [r["path"] for r in s.log]
        assert "/api/v1/vms" in tried and "/api/v1/vm" in tried


def test_probe_failure_reports_every_candidate():
    with fake_api() as s:
        s.routes[("POST", "/cas/login")] = (
            200, {"Set-Cookie": "JSESSIONID=x; Path=/"}, '{"code": 0}')
        p = H3CCASProvider(_hv(s.port))
        ok, msg = p.connect()
        assert not ok
        assert "候选路径" in msg
        assert "HTTP 404" in msg
        assert "/api/v1/vms" in msg and "/cas/casrs/vm/list" in msg
        assert "extra_config" in msg


# ---------------- 现场可覆盖 ----------------
def test_endpoint_forms_resolve_to_api_base():
    """vm_hypervisors 只有 endpoint 列，必须能解析各种现场写法。"""
    p = FusionComputeProvider({"endpoint": "10.0.0.1"})
    assert p._api_url("/service/session") == "https://10.0.0.1:7443/service/session"
    p2 = FusionComputeProvider({"endpoint": "https://10.0.0.1:8443/"})
    assert p2._api_url("service/sites") == "https://10.0.0.1:8443/service/sites"
    p3 = H3CCASProvider({"endpoint": "admin@10.0.0.5"})
    assert p3._api_url("/api/v1/vms") == "https://10.0.0.5:443/api/v1/vms"
    p4 = H3CCASProvider({"endpoint": "https://cas01.local/cas"})
    assert p4._api_url("/api/v1/vms") == "https://cas01.local/cas/api/v1/vms"


def test_endpoint_only_config_works_end_to_end():
    """不配 extra_config.api_base，仅靠界面填的 endpoint 也能走通全链。"""
    with fake_api() as s:
        s.routes[("POST", "/service/session")] = (
            200, {"X-Auth-Token": "tok-ep"}, "{}")
        s.routes[("GET", "/service/sites")] = (200, {}, json.dumps(
            {"sites": [{"uri": "/service/sites/1"}]}))
        s.routes[("GET", "/service/sites/1/vms")] = (200, {}, json.dumps({
            "vms": [{"uuid": "e1", "name": "ep-01", "status": "running"}]}))
        p = FusionComputeProvider({
            "endpoint": "http://127.0.0.1:%d" % s.port,
            "username": "admin", "password": "Hidden@123", "extra_config": ""})
        ok, msg = p.connect()
        assert ok, msg
        assert [v.ref for v in p.list_vms()] == ["e1"]


def test_endpoint_override_via_extra_config():
    with fake_api() as s:
        s.routes[("POST", "/custom/login")] = (200, {"X-Auth-Token": "t2"}, "{}")
        s.routes[("GET", "/custom/vms")] = (200, {}, json.dumps({"vms": [
            {"uuid": "u1", "name": "n1", "status": "running"}]}))
        p = FusionComputeProvider(_hv(
            s.port, session_path="/custom/login", list_path="/custom/vms"))
        ok, msg = p.connect()
        assert ok, msg
        assert len(p.list_vms()) == 1
