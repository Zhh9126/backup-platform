# -*- coding: utf-8 -*-
"""巡检覆盖「平台支持的全部备份类型」门禁（2026-11-28）。

背景：此前 `_inspect_one` 只有 `file` 与「其它一律当数据库」两条分支，
容器/K8s、虚拟机、对象存储、NAS、LAN-Free、网络设备都会走
`probe.probe_db_connection` 并被判成「源已配置（未知数据库类型: xxx）」——
看着是「正常」，实际什么都没查；巡检明细里还会冒出「未知数据库类型」。

本用例用假任务 + monkeypatch 覆盖各类型的专项检查与分发，不连真实网络。
"""
import pytest

from core import inspection


def _task(**kw):
    base = {"id": 1, "name": "t", "enabled": 1, "schedule_type": "manual",
            "last_status": "success", "db_name": "", "host": "", "port": 0,
            "username": "", "password": "", "extra_options": {}}
    base.update(kw)
    return base


# --------------------------------------------------------------------------- #
# 分发：每种类型都必须走自己的专项检查（不再落到数据库探测）
# --------------------------------------------------------------------------- #
def test_all_types_have_dedicated_inspector():
    for t in ("file", "docker", "k8s", "vm", "object_storage", "synology",
              "netdev"):
        assert t in inspection._INSPECTORS, "%s 缺少专项巡检" % t


def test_container_docker_ok(monkeypatch):
    monkeypatch.setattr(inspection, "_channel_host", lambda task: None)
    monkeypatch.setattr(inspection, "_run_script", lambda host, script, timeout=15: {
        "returncode": 0, "stdout": "web\nredis\n", "stderr": ""})
    checks = inspection._inspect_one(_task(db_type="docker", db_name="web"))
    assert checks["status"] == "pass", checks["detail"]
    assert "docker 可用" in checks["detail"]
    assert "目标全部存在" in checks["detail"]


def test_container_missing_tool_is_fail(monkeypatch):
    monkeypatch.setattr(inspection, "_channel_host", lambda task: None)
    monkeypatch.setattr(inspection, "_run_script", lambda host, script, timeout=15: {
        "returncode": 0, "stdout": "__AIDBM_NO_TOOL__\n", "stderr": ""})
    res = inspection._inspect_one(_task(db_type="docker"))
    assert res["status"] == "fail"
    assert "缺少 docker" in res["detail"]


def test_container_missing_target_is_warn(monkeypatch):
    monkeypatch.setattr(inspection, "_channel_host", lambda task: None)
    monkeypatch.setattr(inspection, "_run_script", lambda host, script, timeout=15: {
        "returncode": 0, "stdout": "web\n", "stderr": ""})
    res = inspection._inspect_one(_task(db_type="docker", db_name="gone"))
    assert res["status"] == "warn"
    assert "目标不存在或未运行" in res["detail"]


def test_k8s_without_namespace_is_warn(monkeypatch):
    monkeypatch.setattr(inspection, "_channel_host", lambda task: None)
    monkeypatch.setattr(inspection, "_run_script", lambda host, script, timeout=15: {
        "returncode": 0, "stdout": "default\nkube-system\n", "stderr": ""})
    res = inspection._inspect_one(_task(db_type="k8s", db_name=""))
    assert res["status"] == "warn"
    assert "未指定命名空间" in res["detail"]


def test_san_is_no_longer_a_database_type():
    """LAN-Free 是传输通道，不是数据库类型（2026-11-28 纠正）。

    历史实现把 san 注册成一个库型，导致「数据库类型」下拉里出现
    「LAN-Free（SAN 直连磁带）」这种与库型正交的选项。这里锁死：
    san 不再注册、巡检不再有专属分支、按未知库型如实给出提示。
    """
    from core.engines import ENGINE_REGISTRY
    assert "san" not in ENGINE_REGISTRY
    res = inspection._inspect_one(_task(db_type="san", db_name="/mnt/san/db"))
    assert res["status"] in ("warn", "fail")
    assert "磁带设备/目录不可用" not in res.get("detail", "")


def test_object_storage_uses_s3_probe(monkeypatch):
    monkeypatch.setattr(inspection.probe, "probe_db_connection",
                        lambda *a, **k: (True, "对象存储 XXX 桶可访问"))
    res = inspection._inspect_one(_task(db_type="object_storage", host="minio.local"))
    assert res["status"] == "pass"
    assert "对象存储" in res["detail"]


def test_object_storage_unreachable_is_fail(monkeypatch):
    monkeypatch.setattr(inspection.probe, "probe_db_connection",
                        lambda *a, **k: (False, "Connection refused"))
    res = inspection._inspect_one(_task(db_type="object_storage", host="minio.local"))
    assert res["status"] == "fail"


def test_vm_without_protected_vm_is_warn(monkeypatch):
    monkeypatch.setattr(inspection.models, "get_vm_protected_by_task",
                        lambda tid: None)
    res = inspection._inspect_one(_task(db_type="vm", extra_options={}))
    assert res["status"] == "warn"
    assert "未关联受保护虚拟机" in res["detail"]


def test_vm_platform_unreachable_is_fail(monkeypatch):
    monkeypatch.setattr(inspection.models, "get_vm_protected_by_task",
                        lambda tid: {"id": 7, "name": "vm-a", "vm_ref": "vm-101",
                                     "hypervisor_id": 3})
    monkeypatch.setattr(inspection.models, "get_vm_hypervisor",
                        lambda hv_id, include_secret=False: {
                            "id": hv_id, "name": "esxi-a",
                            "endpoint": "192.0.2.10", "provider": "esxi"})
    import core.vm as vm_mod

    class _P:
        def connect(self):
            return False, "connection refused"

    monkeypatch.setattr(vm_mod, "provider_for", lambda hv, logger=None: _P())
    res = inspection._inspect_one(_task(db_type="vm"))
    assert res["status"] == "fail"
    assert "虚拟化平台" in res["detail"]


def test_synology_probe_reports_ok(monkeypatch):
    import core.synology.client as sc

    class _Cli:
        def __init__(self, *a, **k):
            pass

        def probe(self):
            return {"ok": True, "dsm_version": "DSM 7.2", "share_count": 6}

    monkeypatch.setattr(sc, "DSMClient", _Cli)
    res = inspection._inspect_one(_task(db_type="synology", host="nas.local"))
    assert res["status"] == "pass"
    assert "DSM 7.2" in res["detail"]


def test_netdev_device_missing_is_fail(monkeypatch):
    import core.netdev as nd
    monkeypatch.setattr(nd, "get_device", lambda did, include_secret=False: None)
    monkeypatch.setattr(nd, "list_devices", lambda include_secret=False: [])
    res = inspection._inspect_one(_task(db_type="netdev", db_name="core-sw1"))
    assert res["status"] == "fail"
    assert "未找到对应设备" in res["detail"]


def test_netdev_ssh_ok(monkeypatch):
    import core.netdev as nd
    monkeypatch.setattr(nd, "get_device", lambda did, include_secret=False: {"id": did})
    monkeypatch.setattr(nd, "test_ssh_connection",
                        lambda did: {"ok": True, "message": "SSH 登录成功"})
    res = inspection._inspect_one(_task(db_type="netdev", db_name="42"))
    assert res["status"] == "pass"
    assert "SSH 登录成功" in res["detail"]


# --------------------------------------------------------------------------- #
# 调度口径：数据库类型「启用但无调度」才告警；非数据库类型手动执行视为正常
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("db_type,schedule_type,expect_level", [
    # 数据库族：启用但完全没配调度 → 告警（manual 仍算有明确口径，保持原行为）
    ("mysql", None, "warn"), ("postgresql", "", "warn"), ("oracle", "none", "warn"),
    ("mysql", "manual", "ok"),
    # 非数据库类型：手动执行是常态，不告警
    ("docker", None, "ok"), ("k8s", None, "ok"), ("vm", None, "ok"),
    ("file", None, "ok"), ("object_storage", None, "ok"),
    ("san", None, "ok"), ("netdev", None, "ok"),
])
def test_schedule_severity_by_type(db_type, schedule_type, expect_level):
    label, level, _ = inspection._schedule_check(
        {"db_type": db_type, "enabled": 1, "schedule_type": schedule_type})
    assert label == "调度"
    assert level == expect_level


def test_inspector_exception_does_not_break(monkeypatch):
    def boom(task):
        raise RuntimeError("probe crashed")

    monkeypatch.setitem(inspection._INSPECTORS, "docker", boom)
    res = inspection._inspect_one(_task(db_type="docker"))
    assert res["status"] in ("warn", "pass")
    assert "检查过程异常" in res["detail"]
