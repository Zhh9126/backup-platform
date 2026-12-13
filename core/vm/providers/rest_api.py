# -*- coding: utf-8 -*-
"""REST API 型虚拟化平台通用适配器（oVirt/RHEV、OpenStack 系、XenServer）。

诚实边界（重要）：
- 这些平台没有现成真机验证环境，因此**只落地控制面接入**（连接探活 +
  资产发现），数据面备份/恢复一律抛 VMProviderError「当前 provider 仅支持
  资产发现，备份请选用已验证的 PVE/libvirt/ESXi/Hyper-V」——绝不伪造成功；
- 控制面用平台自带的 urllib（离线零依赖），token/密码从 hypervisor 行读取
  （已由引擎解密），不落日志；
- 未来接入数据面时，在本基类上覆盖 backup_full/restore_in_place 即可，
  不需改注册表与 UI。
"""
import base64
import hashlib
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

from core.vm.base import VMProvider
from core.vm.types import ProviderCaps, VMInfo, VMProviderError


class RestAPIVMProvider(VMProvider):
    """通用 REST 控制面 Provider 基类。子类只需定义端点和字段映射。"""

    api_base = ""            # 如 https://host/ovirt-engine/api
    list_path = ""           # 资产列表端点（相对 api_base）
    auth_header = "Authorization"
    auth_prefix = "Bearer "  # token 前缀；Basic 由子类覆写 _auth_value

    def _api_url(self, path):
        base = (self.extra.get("api_base") or self.api_base or "").rstrip("/")
        if not base:
            host = self.hv.get("host") or self.hv.get("hostname") or ""
            port = self.hv.get("port") or 443
            if not host:
                raise VMProviderError("未配置 API 地址（api_base 或 host）")
            base = "https://%s:%s" % (host, port)
        return base + "/" + str(path).lstrip("/")

    def _auth_value(self):
        token = self.hv.get("token_secret") or self.hv.get("token") or ""
        if token:
            return self.auth_prefix + token
        import base64
        user = self.hv.get("username") or ""
        pw = self.hv.get("password") or ""
        return "Basic " + base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()

    def _request(self, path, timeout=20):
        req = urllib.request.Request(
            self._api_url(path),
            headers={self.auth_header: self._auth_value(),
                     "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise VMProviderError("API %s 返回 HTTP %s" % (path, e.code))
        except Exception as e:
            raise VMProviderError("API %s 请求失败: %s" % (path, str(e)[:200]))
        try:
            return json.loads(raw)
        except ValueError:
            raise VMProviderError("API %s 返回非 JSON（可能未启用 API 或认证失败）" % path)

    def connect(self):
        try:
            data = self._request(self.list_path, timeout=15)
        except VMProviderError as e:
            return False, "%s 连接失败: %s" % (self.display_name, e)
        return True, "%s 连接正常（API 可达，返回 %s 条资产）" % (
            self.display_name, len(self._extract_items(data)))

    def version(self):
        try:
            return str(self.extra.get("api_version") or "REST API（未探测版本）")
        except Exception:
            return ""

    def _extract_items(self, data):
        """子类可覆写：从 API 响应中取资产数组。"""
        if isinstance(data, list):
            return data
        for key in ("vm", "vms", "servers", "items", "results", "value"):
            if isinstance(data, dict) and isinstance(data.get(key), list):
                return data[key]
        return []

    def list_vms(self):
        data = self._request(self.list_path)
        out = []
        for row in self._extract_items(data):
            try:
                out.append(self._map_vm(row))
            except Exception:
                continue
        return out

    def _map_vm(self, row):
        """子类覆写：API 对象 -> VMInfo。"""
        return VMInfo(ref=str(row.get("id") or row.get("uuid") or ""),
                      name=str(row.get("name") or ""),
                      power_state=str(row.get("status") or "unknown"),
                      raw=row if isinstance(row, dict) else {})

    def get_vm(self, ref):
        for vm in self.list_vms():
            if vm.ref == ref or vm.name == ref:
                return vm
        raise VMProviderError("未找到虚拟机: %s" % ref)

    def capabilities(self):
        return ProviderCaps(
            incremental=False, change_tracking=False, instant_restore=False,
            clone_to_new_vm=False, file_restore=False, snapshot=False,
            consistency_levels=["crash"],
            notes=(self.display_name +
                   "：当前仅接入控制面（连接探活 + 资产发现）；"
                   "数据面备份/恢复未在本环境真机验证，明确不支持，"
                   "请选择已验证的 PVE/libvirt/ESXi/Hyper-V provider。"))

    # 数据面全部明确拒绝（不静默降级、不造假）
    def _not_implemented(self, action):
        raise VMProviderError(
            "%s provider 当前仅支持连接探活与资产发现，%s 未实现"
            "（无真机验证环境，不提供未经验证的备份/恢复能力）"
            % (self.display_name, action))

    def ensure_change_tracking(self, ref):
        self._not_implemented("变更跟踪启用")

    def backup_full(self, ref, **kwargs):
        self._not_implemented("全量备份")

    def backup_incremental(self, ref, **kwargs):
        self._not_implemented("增量备份")

    def download_artifact(self, artifact, local_path, **kwargs):
        self._not_implemented("产物下载")

    def upload_artifact(self, local_path, **kwargs):
        self._not_implemented("产物上传")

    def cleanup_artifact(self, artifact):
        self._not_implemented("产物清理")

    def synthesize(self, chain, **kwargs):
        self._not_implemented("合成全量")

    def restore_in_place(self, artifact, **kwargs):
        self._not_implemented("原位恢复")

    def clone_to_new_vm(self, artifact, spec, **kwargs):
        self._not_implemented("克隆新 VM")

    def delete_vm(self, ref):
        self._not_implemented("删除 VM")


class SessionAuthRestProvider(RestAPIVMProvider):
    """会话式认证的 REST Provider 基类（国产私有云统一形态）。

    华为 FusionCompute / 深信服 HCI / 新华三 CAS 都不是「每请求带 Basic/Bearer」，
    而是先登录换 session（响应头 token 或 JSESSIONID cookie），再调业务接口。

    现场可调（关键设计）
    --------------------
    这几个平台的接口路径存在**版本/发行版差异**（如 H3C CAS 786 → 920 无 URL 版本
    路由、隐性断裂），因此路径不写死成唯一值：默认路径 + ``list_path_candidates``
    按序探测，任一命中即锁定；现场发现差异时可用 hypervisor.extra_config 覆盖
    ``api_base`` / ``scheme`` / ``session_path`` / ``list_path`` / ``auth_mode`` /
    ``extra_login_fields``，**不需要改代码**。
    探测失败会把「每个候选路径的 HTTP 状态」一起抛出，便于现场一次定位是端口、
    认证权限还是路径差异。

    诚实边界：仍只做控制面（探活 + 资产发现）。数据面参数未经真机验证，
    继承父类一律明确拒绝，不造假成功。
    """

    auth_mode = "session_json"        # session_json | session_form | bearer | basic | none
    session_path = ""
    token_header = "X-Auth-Token"
    password_digest = ""              # "sha256" = 登录前先对密码做 sha256
    default_port = 443
    verify_tls = False                # 国产私有云普遍自签证书
    list_path_candidates = ()

    _STATUS_HINT = {
        400: "请求格式被拒绝（字段名或 Content-Type 不符）",
        401: "认证失败：账号或密码不匹配",
        403: "已认证但无权限：账号需具备管理员/资源池管理员角色",
        404: "路径不存在：多半是版本差异，用 extra_config.list_path 覆盖",
        405: "请求方法不被接受：用 extra_config.auth_mode 换登录方式",
        502: "网关异常：平台 API 服务未启动或端口不对",
    }
    port_hint = "；确认 API 服务已开启且端口可达（HTTPS 自签证书不影响调用）"

    def _port_hint(self):
        return str(self.extra.get("port_hint") or self.port_hint or "")

    def __init__(self, hypervisor, logger=None):
        super().__init__(hypervisor, logger)
        self._token = str(self.hv.get("token_secret") or "")
        self._cookies = {}
        self._resolved_list_path = ""
        self._attempts = []
        self._last_err = ""

    # ---------------- 基础 HTTP ----------------
    def _base_from_endpoint(self, ep):
        """把 vm_hypervisors.endpoint 解析成 API 基地址。

        表里只有 endpoint 列（无 host/port），现场填的形态有：
        ``10.0.0.1`` / ``https://10.0.0.1`` / ``https://10.0.0.1:8443`` /
        ``admin@10.0.0.1:443`` / ``https://host/ovirt-engine/api``。
        无端口且无路径时补该类平台的默认端口（FusionCompute=7443）。
        """
        ep = str(ep or "").strip().rstrip("/")
        scheme = ""
        if "://" in ep:
            scheme, ep = ep.split("://", 1)
        scheme = scheme or self.extra.get("scheme") or "https"
        hostpart, _, pathpart = ep.partition("/")
        if "@" in hostpart:
            hostpart = hostpart.rsplit("@", 1)[-1]
        port = ""
        if (hostpart.count(":") == 1
                and hostpart.rsplit(":", 1)[-1].isdigit()):
            hostpart, port = hostpart.rsplit(":", 1)
        if not hostpart:
            raise VMProviderError("连接地址（endpoint）格式无法解析：%s" % ep)
        if not port and not pathpart:
            port = str(self.hv.get("port") or self.extra.get("port")
                       or self.default_port or "")
        base = "%s://%s%s" % (scheme, hostpart, (":" + port) if port else "")
        if pathpart:
            base += "/" + pathpart
        return base

    def _api_url(self, path):
        base = (self.extra.get("api_base") or self.api_base or "").rstrip("/")
        if not base:
            ep = (self.hv.get("endpoint") or self.hv.get("host")
                  or self.hv.get("hostname") or "")
            if not ep:
                raise VMProviderError(
                    "未配置连接地址（endpoint）；也可用 extra_config.api_base 指定")
            base = self._base_from_endpoint(ep)
        return base + "/" + str(path).lstrip("/")

    def _ssl_context(self):
        ctx = ssl.create_default_context()
        if not (self.extra.get("verify_tls", self.verify_tls)):
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _http(self, path, method="GET", body=None, headers=None, timeout=20):
        """发一次请求。返回 (status|None, headers_lower, text)。网络层失败 status=None。"""
        url = self._api_url(path)
        data = None
        hdrs = {"Accept": "application/json"}
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
            else:
                data = str(body).encode("utf-8")
        hdrs.update(headers or {})
        if self._token and self.auth_mode not in ("none",):
            if self._token.lower().startswith(("basic ", "bearer ")):
                hdrs.setdefault("Authorization", self._token)
            else:
                hdrs.setdefault(self.token_header, self._token)
        if self._cookies:
            hdrs["Cookie"] = "; ".join("%s=%s" % (k, v)
                                       for k, v in self._cookies.items())
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        self._last_err = ""
        try:
            with urllib.request.urlopen(req, timeout=timeout,
                                        context=self._ssl_context()) as resp:
                raw = resp.read().decode("utf-8", "replace")
                rh = {k.lower(): v for k, v in resp.headers.items()}
                self._absorb_cookies(resp.headers)
                return resp.status, rh, raw
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode("utf-8", "replace")
            except Exception:
                raw = ""
            self._absorb_cookies(e.headers)
            return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, raw
        except Exception as e:
            self._last_err = "%s: %s" % (type(e).__name__, str(e)[:200])
            return None, {}, ""

    def _absorb_cookies(self, headers):
        try:
            items = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else []
        except Exception:
            items = []
        for raw in items or []:
            first = str(raw).split(";")[0]
            if "=" in first:
                k, v = first.split("=", 1)
                self._cookies[k.strip()] = v.strip()

    # ---------------- 认证 ----------------
    def _password_for_login(self):
        pw = str(self.hv.get("password") or "")
        if self.password_digest == "sha256":
            return hashlib.sha256(pw.encode("utf-8")).hexdigest()
        return pw

    def _login(self):
        if self._token or self._cookies:
            return
        mode = self.extra.get("auth_mode") or self.auth_mode
        user = str(self.hv.get("username") or "")
        pw = self._password_for_login()
        if mode == "basic":
            self._token = "Basic " + base64.b64encode(
                ("%s:%s" % (user, self.hv.get("password") or "")).encode()).decode()
            return
        if mode == "none":
            return
        path = self.extra.get("session_path") or self.session_path
        if not path:
            raise VMProviderError("%s 未配置登录端点（session_path）" % self.display_name)
        fields = dict(self.extra.get("extra_login_fields") or {})
        if mode == "session_form":
            payload = {"username": user, "password": pw}
            payload.update(fields)
            body = urllib.parse.urlencode(payload)
            extra_h = {"Content-Type": "application/x-www-form-urlencoded"}
        else:
            payload = {"userName": user, "password": pw}
            payload.update(fields)
            body = json.dumps(payload)
            extra_h = {"Content-Type": "application/json"}
        status, hdrs, text = self._http(path, "POST", body, extra_h, timeout=20)
        if status is None:
            raise VMProviderError("登录请求发送失败：%s%s" % (
                self._last_err, self._port_hint()))
        if status >= 400:
            raise VMProviderError("登录返回 HTTP %s（%s）%s" % (
                status, self._STATUS_HINT.get(status, "见平台日志"),
                ("：" + text[:200]) if text else ""))
        tok = hdrs.get(self.token_header.lower()) or ""
        if not tok:
            try:
                j = json.loads(text or "{}")
            except ValueError:
                j = {}
            if isinstance(j, dict):
                for k in ("token", "access_token", "accessToken"):
                    if j.get(k):
                        tok = str(j[k])
                        break
                data = j.get("data")
                if not tok and isinstance(data, dict):
                    for k in ("token", "access_token"):
                        if data.get(k):
                            tok = str(data[k])
                            break
        if tok:
            self._token = tok
        elif not self._cookies:
            raise VMProviderError(
                "登录未返回会话凭据（既无 %s 响应头，也无 token 字段/Cookie）"
                "；用 extra_config.auth_mode 或 session_path 对齐平台实际登录接口"
                % self.token_header)

    # ---------------- 资产发现 ----------------
    def _candidate_list_paths(self):
        cands = []
        for p in (self.extra.get("list_path"), self.list_path):
            if p and p not in cands:
                cands.append(p)
        for p in self.list_path_candidates or ():
            if p and p not in cands:
                cands.append(p)
        return cands

    def _expand_path(self, path):
        """子类可覆写：把路径里的占位符（站点/集群前缀）展开成真实路径。"""
        return path

    def _resolve_list_path(self):
        if self._resolved_list_path:
            return self._resolved_list_path
        self._attempts = []
        for p in self._candidate_list_paths():
            expanded = self._expand_path(p)
            status, _h, _t = self._http(expanded, timeout=15)
            self._attempts.append((expanded, status if status else self._last_err))
            if status and 200 <= status < 300:
                self._resolved_list_path = expanded
                return expanded
        raise VMProviderError(self._probe_report())

    def _probe_report(self):
        lines = ["资产列表接口探测失败（共 %d 个候选路径）：" % len(self._attempts)]
        for p, st in self._attempts:
            if isinstance(st, int):
                lines.append("  %s -> HTTP %s（%s）" % (
                    p, st, self._STATUS_HINT.get(st, "见平台文档")))
            else:
                lines.append("  %s -> 网络层失败：%s" % (p, st))
        lines.append("处置：确认端口/API 开关，或用 hypervisor.extra_config 的 "
                     "api_base / scheme / list_path 覆盖为现场实际值")
        return "\n".join(lines)

    def list_vms(self):
        self._login()
        path = self._resolve_list_path()
        status, _h, text = self._http(path, timeout=30)
        if status is None:
            raise VMProviderError("获取虚拟机列表失败：%s" % self._last_err)
        if status >= 400:
            raise VMProviderError("获取虚拟机列表返回 HTTP %s（%s）" % (
                status, self._STATUS_HINT.get(status, "见平台日志")))
        try:
            data = json.loads(text or "{}")
        except ValueError:
            raise VMProviderError("虚拟机列表返回非 JSON（可能返回了登录页 HTML，"
                                  "说明会话未生效或路径不对）")
        out = []
        for row in self._extract_items(data):
            if not isinstance(row, dict):
                continue
            try:
                out.append(self._map_vm(row))
            except Exception:
                continue
        return out

    def connect(self):
        try:
            self._login()
            vms = self.list_vms()
        except VMProviderError as e:
            return False, "%s 连接失败: %s" % (self.display_name, e)
        except Exception as e:
            return False, "%s 连接失败: %s: %s" % (
                self.display_name, type(e).__name__, str(e)[:200])
        ver = self.version()
        return True, "%s 连接正常（%sAPI 可达，返回 %d 台虚拟机）" % (
            self.display_name, ("版本 %s，" % ver) if ver else "", len(vms))

    def version(self):
        try:
            return str(self.extra.get("api_version") or "")
        except Exception:
            return ""
