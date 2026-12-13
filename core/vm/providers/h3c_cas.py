# -*- coding: utf-8 -*-
"""新华三 H3C CAS Provider（控制面）。

接口依据（公开资料，需现场核对）
------------------------------
1) CAS 云管理平台（CVM）内置 REST 接口，基路径 ``/api/v1``；部分版本另有
   ``/cas/casrs/...`` 风格接口（如 ``/cas/casrs/vm/volume/info``）。
2) 认证为 Web 会话（登录后 ``Set-Cookie: JSESSIONID=...``），本 Provider 走
   ``session_form`` 模式，登录端点默认 ``/cas/login``，可由
   ``extra_config.session_path`` 覆盖。

版本差异（重要，来自一线实测汇总）
--------------------------------
H3C CAS **没有 URL 版本路由**（不存在 /api/v2 区分），接口随版本滚动迭代：
R0786 → E0920 属「大体兼容、存在隐性断裂点」，同一份脚本不能保证跨版本可用。
因此本 Provider 提供候选路径按序探测，并把探测结果如实打印。

诚实边界
--------
- 登录端点与列表路径依据公开资料推断，**未在真机验证**；H3C 完整接口文档需
  合作伙伴账号，公开渠道拿不到字段级定义；
- 数据面（快照/克隆/导出）继承父类明确拒绝，不返回假成功；
- 现场拿到文档后，只需覆盖 ``list_path`` / ``session_path`` 即可锁定版本差异，
  不需要改代码。
"""
from core.vm.providers.rest_api import SessionAuthRestProvider
from core.vm.types import VMDisk, VMInfo

_POWER_MAP = {
    "running": "running", "stopped": "stopped", "paused": "paused",
    "suspended": "paused", "shutdown": "stopped", "started": "running",
}


class H3CCASProvider(SessionAuthRestProvider):
    """新华三 CAS（/api/v1 REST + JSESSIONID）控制面适配器。"""

    provider_id = "h3c_cas"
    display_name = "新华三 CAS / UIS"
    auth_mode = "session_form"
    session_path = "/cas/login"
    token_header = "X-Auth-Token"
    password_digest = ""
    default_port = 443
    list_path = "/api/v1/vms"
    list_path_candidates = (
        "/api/v1/vms",
        "/api/v1/vm",
        "/cas/casrs/vm/list",
    )

    def _extract_items(self, data):
        if isinstance(data, dict):
            for key in ("vms", "vm", "data", "rows", "list"):
                if isinstance(data.get(key), list):
                    return data[key]
        return super()._extract_items(data)

    def _map_vm(self, row):
        status = str(row.get("status") or row.get("state") or "unknown")
        status = _POWER_MAP.get(status.lower(), status.lower())
        mem = row.get("memory") or row.get("memoryMB") or row.get("mem") or 0
        try:
            mem_mb = int(mem)
        except Exception:
            mem_mb = 0
        cpu = row.get("cpu") or row.get("vcpu") or row.get("cpuNum") or 0
        try:
            cpu = int(cpu)
        except Exception:
            cpu = 0
        disks = []
        for d in (row.get("disks") or row.get("volumes") or []):
            if not isinstance(d, dict):
                continue
            try:
                size = int(float(d.get("size") or d.get("capacity") or 0))
            except Exception:
                size = 0
            disks.append(VMDisk(
                key=str(d.get("uuid") or d.get("name") or ""),
                path=str(d.get("path") or d.get("file") or ""),
                size_bytes=size))
        return VMInfo(
            ref=str(row.get("uuid") or row.get("id") or row.get("name") or ""),
            name=str(row.get("name") or row.get("title") or ""),
            node=str(row.get("hostName") or row.get("host") or ""),
            guest_os=str(row.get("osType") or row.get("os") or ""),
            power_state=status, cpu=cpu, memory_mb=mem_mb,
            disks=disks, raw=row)
