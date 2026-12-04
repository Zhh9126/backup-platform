# -*- coding: utf-8 -*-
"""深信服 HCI / aCloud Provider（控制面）。

接口依据（社区实测资料，需现场核对）
----------------------------------
1) 资产列表：``GET /vapi/extjs/cluster/vms?group_type=group``
   返回 ``{"success": 1, "data": [ {分组..., "data": [ {VM...} ] } ]}``
   —— 注意 ``data`` 是**按主机分组的两层结构**，VM 在第二层，需拍平。
2) 认证：与 Web 控制台共用会话（Cookie）。登录入口在不同版本上可能是
   ``/vapi/extjs/login`` 或平台自身的 session 接口，**登录路径与参数未经核实**，
   因此本 Provider 把登录端点做成可覆盖项（``extra_config.session_path``）。

诚实边界
--------
- 深信服官方 HCI 接口文档在 support.sangfor.com.cn 需登录下载，本实现依据的
  是公开社区实测的响应结构，**登录握手与字段语义未在真机确认**；
- 因此连接失败时不要怀疑代码，先按返回的「候选路径 + HTTP 状态」用
  ``extra_config`` 对齐现场实际端点；
- 数据面（快照/克隆/导出）一律继承父类明确拒绝，不返回假成功。
- 另有一条已确认的公开路线：深信服 SCP 云管平台对外提供 OpenStack 规范接口，
  该路线可直接用 ``openstack`` provider 纳管（SCP 账号），不需要本 Provider。
"""
from core.vm.providers.rest_api import SessionAuthRestProvider
from core.vm.types import VMDisk, VMInfo

# hstatus 语义据社区资料（1=运行），未真机核对；拿不到明确状态时返回 unknown
_HSTATUS_MAP = {1: "running", 0: "stopped"}


class SangforHCIProvider(SessionAuthRestProvider):
    """深信服超融合 HCI（/vapi/extjs REST）控制面适配器。"""

    provider_id = "sangfor_hci"
    display_name = "深信服 HCI / aCloud"
    auth_mode = "session_form"
    session_path = "/vapi/extjs/login"
    token_header = "X-Auth-Token"
    password_digest = ""
    default_port = 443
    list_path = "/vapi/extjs/cluster/vms?group_type=group"
    list_path_candidates = (
        "/vapi/extjs/cluster/vms?group_type=group",
        "/vapi/extjs/cluster/vms",
        "/vapi/extjs/vm/list",
    )

    def _extract_items(self, data):
        """把「主机分组 -> VM 列表」的两层结构拍平。"""
        if not isinstance(data, dict):
            return super()._extract_items(data)
        if data.get("success") in (0, "0", False):
            return []
        rows = data.get("data")
        if isinstance(rows, list):
            return self._flatten(rows)
        return super()._extract_items(data)

    @classmethod
    def _flatten(cls, rows):
        out = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            inner = row.get("data")
            if isinstance(inner, list) and inner:
                out.extend(cls._flatten(inner))
                continue
            # 只收看起来像虚拟机的对象（有名字且带 VM 特征字段）
            if row.get("name") and any(
                    k in row for k in ("hstatus", "vmtype", "pid", "ostype")):
                out.append(row)
        return out

    def _map_vm(self, row):
        status = row.get("status") or row.get("power_state") or row.get("power")
        if status is None:
            try:
                status = _HSTATUS_MAP.get(int(row.get("hstatus")))
            except Exception:
                status = None
        mem = row.get("mem_total") or 0
        try:
            mem_mb = int(int(mem) / (1024 * 1024))
        except Exception:
            mem_mb = 0
        disks = []
        for d in (row.get("disks") or row.get("volumes") or []):
            if not isinstance(d, dict):
                continue
            try:
                size = int(float(d.get("size") or d.get("capacity") or 0))
            except Exception:
                size = 0
            disks.append(VMDisk(key=str(d.get("name") or d.get("path") or ""),
                                path=str(d.get("path") or ""),
                                size_bytes=size))
        return VMInfo(
            ref=str(row.get("uuid") or row.get("pid") or row.get("path")
                    or row.get("name") or ""),
            name=str(row.get("name") or ""),
            node=str(row.get("hostname") or row.get("host") or ""),
            guest_os=str(row.get("ostype") or ""),
            power_state=str(status or "unknown"),
            cpu=int(row.get("cpu") or row.get("vcpus") or 0) if str(
                row.get("cpu") or row.get("vcpus") or 0).isdigit() else 0,
            memory_mb=mem_mb, disks=disks, raw=row)
