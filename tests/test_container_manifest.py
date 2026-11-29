# -*- coding: utf-8 -*-
"""容器/K8s 产物明细解析单测（api/container.py::parse_bundle）。

造真实 tar 产物（不压缩 / gzip 各一例），断言：
  - Docker：镜像包、命名卷（按卷归组文件数与字节）、容器配置
  - K8s：命名空间、PVC 级明细（namespace+pvc）、被跳过 PVC 记录
  - MANIFEST.json 解析、成员数/总体积
  - 非 tar 文件抛 tarfile.TarError（路由转 4xx）
"""
import io
import json
import os
import tarfile

import pytest

from api.container import parse_bundle

DOCKER_MANIFEST = {
    "manifest_version": "aidbm-container-1",
    "kind": "docker",
    "created_at": "2026-11-27T22:58:32",
    "targets": ["aidbm_e2e_c1_r"],
    "options": {"save_image": True, "stop_during_backup": False,
                "volumes": ["aidbm_e2e_vol"]},
    "consistency": "online_copy",
}
K8S_MANIFEST = {
    "manifest_version": "aidbm-container-1",
    "kind": "k8s",
    "targets": ["default", "prod"],
    "resources": "all,cm,secret",
    "pvc_data": True,
}


def _write_tar(path, members, mode="w"):
    with tarfile.open(path, mode) as tf:
        for name, data in members:
            raw = data.encode("utf-8") if isinstance(data, str) else data
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))


@pytest.mark.parametrize("mode,suffix", [("w", ".tar"), ("w:gz", ".tar.gz")])
def test_parse_docker_bundle(tmp_path, mode, suffix):
    p = str(tmp_path / ("docker_bundle" + suffix))
    _write_tar(p, [
        ("MANIFEST.json", json.dumps(DOCKER_MANIFEST)),
        ("docker/images/aidbm_e2e_c1_r.tar", b"x" * 1000),
        ("docker/volumes/aidbm_e2e_vol/data/f1.txt", "中文" * 10),
        ("docker/volumes/aidbm_e2e_vol/data/f2.txt", "y" * 200),
        ("docker/container_0.json", json.dumps({"Name": "/aidbm_e2e_c1_r"})),
        ("docker/image_ref_jpillora_dnsmasq.txt", "jpillora/dnsmasq:latest\n"),
    ], mode)
    r = parse_bundle(p, "docker")
    assert r["ok"] is True and r["db_type"] == "docker"
    assert r["manifest"]["kind"] == "docker"
    assert r["manifest"]["targets"] == ["aidbm_e2e_c1_r"]
    assert [i["name"] for i in r["images"]] == ["aidbm_e2e_c1_r.tar"]
    assert len(r["volumes"]) == 1
    vol = r["volumes"][0]
    assert vol["name"] == "aidbm_e2e_vol" and vol["files"] == 2
    assert vol["bytes"] == len(("中文" * 10).encode("utf-8")) + 200
    assert vol["bytes_human"]
    assert [c["name"] for c in r["containers"]] == ["container_0.json"]
    assert r["image_refs"] == ["jpillora_dnsmasq"]
    assert r["members"] == 6 and r["members_truncated"] is False


def test_parse_k8s_bundle(tmp_path):
    p = str(tmp_path / "k8s_bundle.tar.gz")
    _write_tar(p, [
        ("MANIFEST.json", json.dumps(K8S_MANIFEST)),
        ("k8s/ns_default.yaml", "kind: Namespace\n"),
        ("k8s/pvc/default/data-pvc/dump.bin", b"z" * 500),
        ("k8s/pvc/default/data-pvc/more.bin", b"z" * 100),
        ("k8s/pvc/prod/logs-pvc/a.log", "日志" * 5),
        ("k8s/skipped.txt", "default/orphan-pvc 无 Pod 挂载，已跳过\n"),
    ], "w:gz")
    r = parse_bundle(p, "k8s")
    assert r["manifest"]["targets"] == ["default", "prod"]
    assert [n["name"] for n in r["namespaces"]] == ["default", "prod"]
    details = {(d["namespace"], d["name"]): d for d in r["pvc_details"]}
    assert set(details) == {("default", "data-pvc"), ("prod", "logs-pvc")}
    assert details[("default", "data-pvc")]["files"] == 2
    assert details[("default", "data-pvc")]["bytes"] == 600
    assert details[("prod", "logs-pvc")]["bytes"] == len(("日志" * 5).encode("utf-8"))
    assert r["skipped"] and "orphan-pvc" in r["skipped"][0]


def test_non_tar_raises(tmp_path):
    p = tmp_path / "not_a_tar.bin"
    p.write_bytes(b"definitely not a tar archive")
    with pytest.raises(tarfile.TarError):
        parse_bundle(str(p), "docker")


def test_missing_manifest_still_returns_members(tmp_path):
    """产物缺 MANIFEST.json 时不能崩：仍返回成员统计（如实标空清单）。"""
    p = str(tmp_path / "no_manifest.tar")
    _write_tar(p, [("docker/images/x.tar", b"a" * 10)], "w")
    r = parse_bundle(p, "docker")
    assert r["manifest"] == {}
    assert r["members"] == 1 and r["bytes_human"]
    assert os.path.getsize(p) == r["size_bytes"]
