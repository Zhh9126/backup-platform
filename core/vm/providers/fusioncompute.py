# -*- coding: utf-8 -*-
"""华为 FusionCompute / FusionSphere Provider（控制面）。

接口依据（公开资料，需现场核对）
-------------------------------
1) 认证：``POST /service/session``，JSON body
   ``{"userName": "...", "password": "<sha256 十六进制>"}``，
   响应头返回 ``X-Auth-Token``；后续请求带该头。
2) 站点：``GET /service/sites`` → ``{"sites": [{"uri": "/service/sites/1", ...}]}``
3) 虚拟机：``GET {siteUri}/vms`` → ``{"vms": [{...}]}``
4) REST 服务端口默认 7443（VRM 管理面 8443 是 Web 界面，两者不同）。

诚实边界
--------
- 上述三个端点来自公开技术资料，**未在真机验证**；路径/字段如与现场版本不符，
  用 ``extra_config`` 覆盖 ``api_base`` / ``session_path`` / ``list_path``，
  探活失败会打印每个候选路径的 HTTP 状态，便于一次定位。
- 数据面（磁盘导出、快照、克隆）参数未验证，一律继承父类明确拒绝，
  绝不返回「备份成功」。
- 账号需具备资源池管理员权限，否则列表返回空数组（FusionCompute 的常见坑）。
"""
import json

from core.vm.providers.rest_api import SessionAuthRestProvider
from core.vm.types import VMDisk, VMInfo, VMProviderError

# FusionCompute 电源状态 -> 平台统一语义
_POWER_MAP = {
    "running": "running",
    "stopped": "stopped",
    "paused": "paused",
    "hibernated": "stopped",
    "creating": "creating",
    "unknown": "unknown",
}


class FusionComputeProvider(SessionAuthRestProvider):
    """华为 FusionCompute（VRM REST API）控制面适配器。"""

    provider_id = "fusioncompute"
    display_name = "华为 FusionCompute / FusionSphere"
    auth_mode = "session_json"
    session_path = "/service/session"
    token_header = "X-Auth-Token"
    password_digest = "sha256"
    default_port = 7443
    port_hint = ("；FusionCompute 的 REST 服务端口是 7443，"
                 "Web 管理界面（VRM）是 8443，两者不是同一个端口")
    sites_path = "/service/sites"
    list_path = "/service/sites/{site}/vms"
    list_path_candidates = ("/service/sites/{site}/vms",)

    def __init__(self, hypervisor, logger=None):
        super().__init__(hypervisor, logger)
        self._site_uri = str(self.extra.get("site_uri") or "").rstrip("/")

    # ---------------- 站点 ----------------
    def _ensure_site(self):
        if self._site_uri:
            return self._site_uri
        status, _h, text = self._http(self.sites_path, timeout=15)
        if status is None:
            raise VMProviderError("获取站点列表失败：%s" % self._last_err)
        if status >= 400:
            raise VMProviderError("获取站点列表返回 HTTP %s（%s）" % (
                status, self._STATUS_HINT.get(status, "见平台日志")))
        try:
            sites = (json.loads(text or "{}") or {}).get("sites") or []
        except ValueError:
            raise VMProviderError("站点列表返回非 JSON（会话可能未生效）")
        if not sites:
            raise VMProviderError(
                "平台未返回任何站点：账号可能缺少资源池管理员权限，"
                "或 api_base 指向了非 VRM 服务")
        uri = str((sites[0] or {}).get("uri") or "").rstrip("/")
        if not uri:
            raise VMProviderError("站点信息缺少 uri 字段，请用 extra_config.site_uri 指定")
        self._site_uri = uri
        return uri

    def _expand_path(self, path):
        if "{site}" not in path:
            return path
        uri = self._ensure_site()
        site_id = uri.rsplit("/", 1)[-1]
        return path.replace("{site}", site_id)

    # ---------------- 解析 ----------------
    def _extract_items(self, data):
        if isinstance(data, dict):
            for key in ("vms", "vm"):
                if isinstance(data.get(key), list):
                    return data[key]
        return super()._extract_items(data)

    @staticmethod
    def _nested(row, *path):
        cur = row
        for key in path:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(key)
        return cur

    def _map_vm(self, row):
        cfg = row.get("vmConfig") if isinstance(row.get("vmConfig"), dict) else {}
        cpu = (self._nested(cfg, "cpu", "quantity")
               or row.get("cpuQuantity") or row.get("cpu") or 0)
        mem = (self._nested(cfg, "memory", "quantity")
               or row.get("memorySizeMB") or row.get("memory") or 0)
        try:
            cpu = int(cpu)
        except Exception:
            cpu = 0
        try:
            mem = int(mem)
        except Exception:
            mem = 0
        disks = []
        for d in (row.get("disks") or cfg.get("disks") or []):
            if not isinstance(d, dict):
                continue
            gb = d.get("quantityGB") or d.get("sizeGB") or 0
            try:
                size = int(float(gb) * 1024 ** 3)
            except Exception:
                size = 0
            disks.append(VMDisk(
                key=str(d.get("volumeUri") or d.get("urn") or d.get("sequenceNum") or ""),
                path=str(d.get("volumeUri") or ""),
                size_bytes=size, format="qcow2" if d.get("isThin") else "raw"))
        status = str(row.get("status") or "unknown").lower()
        return VMInfo(
            ref=str(row.get("uuid") or row.get("uri") or ""),
            name=str(row.get("name") or row.get("displayName") or ""),
            node=str(self._nested(cfg, "location", "name") or ""),
            guest_os=str(self._nested(cfg, "osOptions", "osType") or ""),
            power_state=_POWER_MAP.get(status, status),
            cpu=cpu, memory_mb=mem, disks=disks, raw=row)
