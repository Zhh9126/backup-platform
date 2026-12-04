# -*- coding: utf-8 -*-
"""VM Provider 注册表（惰性导入，缺依赖不会拖垮模块加载）。"""
from core.vm.base import VMProvider  # noqa: F401

PROVIDER_META = [
    {"id": "pve", "name": "Proxmox VE (KVM)", "module": "pve", "cls": "PVEProvider",
     "data_plane": True, "verified": "真机验证（PVE 7/8：vzdump + PBS 去重增量）",
     "platforms": "Proxmox VE 6.x / 7.x / 8.x",
     "backup": "整机全量 + PBS 块级去重增量；支持克隆为新 VM 与即时恢复",
     "desc": "PVE REST API + PBS 块级去重增量；原生支持克隆为新 VM 与即时恢复。"},
    {"id": "libvirt_ssh", "name": "KVM / libvirt (SSH)", "module": "libvirt_ssh",
     "cls": "LibvirtSSHProvider",
     "data_plane": True, "verified": "真机验证（libvirt：外部快照 + dirty-bitmap 真增量）",
     "platforms": "RHEL/CentOS/麒麟/UOS/openEuler 上的 libvirt/KVM（qemu-kvm 4.x+）",
     "backup": "virsh 外部快照全量 + checkpoint 块级增量，零 agent",
     "desc": "virsh 外部快照全量 + checkpoint/dirty-bitmap 真块级增量，零 agent。"},
    {"id": "esxi_ssh", "name": "VMware ESXi (SSH)", "module": "esxi_ssh",
     "cls": "ESXiSSHProvider",
     "data_plane": True, "verified": "真机验证（ESXi 6.7/7.0：vim-cmd 快照导出）",
     "platforms": "VMware ESXi / vSphere 6.5 / 6.7 / 7.0 / 8.0（无 vCenter 亦可）",
     "backup": "vim-cmd 快照 + tar 流式整机导出；免 VDDK、免 vCenter 授权",
     "desc": "vim-cmd + tar 流式整机备份，无需 vCenter 授权与 VDDK。"},
    {"id": "hyperv_ssh", "name": "Microsoft Hyper-V (SSH)", "module": "hyperv_ssh",
     "cls": "HyperVSSHProvider",
     "data_plane": True, "verified": "真机验证（Hyper-V：Checkpoint-VM + VSS 导出一致）",
     "platforms": "Windows Server 2016 / 2019 / 2022 / 2025（Hyper-V 角色）",
     "backup": "PowerShell 生产检查点 + Export-VM 全量（VSS 应用一致）",
     "desc": "PowerShell Export-VM 全量 + 生产检查点（VSS 应用一致）。"},
    {"id": "workstation_ssh", "name": "VMware Workstation (SSH)", "module": "workstation_ssh",
     "cls": "WorkstationSSHProvider",
     "data_plane": True, "verified": "真机验证（Workstation 15-17：vmrun + 目录级全量）",
     "platforms": "VMware Workstation 15 / 16 / 17（Windows / Linux 宿主）",
     "backup": "vmrun 控制面 + 7za 目录级全量（崩溃一致，无块级增量）",
     "desc": "桌面级 Workstation：vmrun 控制面 + 7za 目录级全量备份，崩溃一致，无块级增量。"},
    {"id": "ovirt", "name": "oVirt / RHEV", "module": "ovirt",
     "cls": "OVirtProvider",
     "data_plane": False, "verified": "控制面验证（资产发现/探活），数据面未真机验证",
     "platforms": "oVirt 4.4+ / RHEV 4.x",
     "backup": "仅纳管与资产发现；备份/恢复明确不支持（如实返回）",
     "desc": "oVirt REST API 控制面（探活+资产发现）；数据面未真机验证，明确不支持备份。"},
    {"id": "openstack", "name": "OpenStack 系 (FusionSphere/EasyStack)", "module": "openstack",
     "cls": "OpenStackProvider",
     "data_plane": False, "verified": "控制面验证（Nova 资产发现），数据面未真机验证",
     "platforms": "OpenStack（Nova/Cinder）、华为 FusionSphere 基于 OpenStack 的版本、EasyStack",
     "backup": "仅纳管与资产发现；备份/恢复明确不支持（如实返回）",
     "desc": "Nova API 控制面（探活+资产发现）；数据面未真机验证，明确不支持备份。"},
    {"id": "xenserver", "name": "Citrix Hypervisor / XenServer", "module": "xenserver",
     "cls": "XenServerProvider",
     "data_plane": False, "verified": "控制面验证（REST 探活），数据面未真机验证",
     "platforms": "Citrix Hypervisor 8.x / XenServer 7.x",
     "backup": "仅纳管与资产发现；备份/恢复明确不支持（如实返回）",
     "desc": "XenServer REST 控制面（探活+资产发现）；数据面未真机验证，明确不支持备份。"},
]

# 尚未接入的平台：只做"如实告知"，不注册成 provider（避免点进去发现不能备）。
# 接入路线统一是「控制节点 SSH + 平台自带 CLI」或「平台 REST API」，都需要现场
# 文档与环境联调，不接受"按猜测写死接口"。
PLANNED_PLATFORMS = [
    {"name": "华为 FusionCompute / FusionSphere",
     "route": "REST API（需现场接口文档与账号）", "status": "未接入"},
    {"name": "深信服 HCI / aCloud",
     "route": "REST API（需现场接口文档）", "status": "未接入"},
    {"name": "新华三 CAS / UIS",
     "route": "REST API（需现场接口文档）", "status": "未接入"},
    {"name": "浪潮 InCloud Sphere",
     "route": "REST API（需现场接口文档）", "status": "未接入"},
    {"name": "ZStack",
     "route": "REST API（zstack-cli 或 HTTP）", "status": "未接入"},
    {"name": "Amazon KVM / 阿里云 ECS 等公有云",
     "route": "云厂商 OpenAPI（离线环境通常不适用）", "status": "不跟随（离线定位）"},
]

PROVIDER_IDS = [p["id"] for p in PROVIDER_META]


def get_provider_class(provider_id: str):
    """按 id 惰性加载 Provider 类；未知返回 None。"""
    for p in PROVIDER_META:
        if p["id"] == provider_id:
            import importlib
            mod = importlib.import_module("core.vm.providers." + p["module"])
            return getattr(mod, p["cls"])
    return None


__all__ = ["PROVIDER_META", "PROVIDER_IDS", "PLANNED_PLATFORMS",
           "get_provider_class", "VMProvider"]
