"""容器引擎产物成员名与 docker run 还原语义的回归测试。

覆盖 2026-11-27 实测暴露的三个真缺陷（真机 e2e：
/root/e2e/e2e_container_docker_1127.py，19 PASS / 0 FAIL）：

1. 产物成员带 `./` 前缀 —— 备份侧改为显式列顶层成员（MANIFEST.json docker /
   MANIFEST.json k8s），消费侧用 `_member_map` 归一（历史产物仍可读）。
2. `--entrypoint` 只能接一个可执行文件，Entrypoint 列表其余元素必须当命令参数，
   否则重建的容器立刻 restarting（webproc: Too few arguments）。
3. `docker run -d` 返回 0 不代表容器起来了，必须解析恢复脚本回的
   AIDBM_RESTORED 状态并把非 running 如实透出。
"""
import json
import os
import sys
import tarfile
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.engines.container import (  # noqa: E402
    DockerEngine,
    _member_map,
    _parse_restored_status,
    _read_docker_bundle,
)


def _engine():
    return DockerEngine.__new__(DockerEngine)


# --------------------------------------------------------------------- #
# 1. 成员名归一
# --------------------------------------------------------------------- #
def test_member_map_strips_dot_prefix():
    mmap = _member_map(["./MANIFEST.json", "./docker/container_0.json", "docker/images/a.tar.gz"])
    assert set(mmap.keys()) == {"MANIFEST.json", "docker/container_0.json",
                                "docker/images/a.tar.gz"}
    assert mmap["MANIFEST.json"] == "./MANIFEST.json"


def test_member_map_keeps_clean_names():
    mmap = _member_map(["MANIFEST.json", "docker/container_0.json"])
    assert mmap["MANIFEST.json"] == "MANIFEST.json"


def test_read_bundle_tolerates_legacy_dot_prefix():
    """历史产物（成员带 ./）仍必须能被恢复规划读到。"""
    body = [{"Name": "/legacy", "Config": {"Image": "alpine"}}]
    fd, path = tempfile.mkstemp(suffix=".tar")
    os.close(fd)
    try:
        with tarfile.open(path, "w") as tar:
            for name, data in (("./MANIFEST.json", json.dumps({"kind": "docker"})),
                               ("./docker/container_0.json", json.dumps(body))):
                raw = data.encode("utf-8")
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                import io
                tar.addfile(info, io.BytesIO(raw))
        bundle = _read_docker_bundle(path)
        assert bundle["manifest"]["kind"] == "docker"
        assert [c["name"] for c in bundle["containers"]] == ["legacy"]
    finally:
        os.unlink(path)


# --------------------------------------------------------------------- #
# 2. docker run 还原
# --------------------------------------------------------------------- #
def test_run_command_keeps_entrypoint_args():
    cj = {
        "Config": {
            "Image": "jpillora/dnsmasq",
            "Entrypoint": ["webproc", "--config", "/etc/dnsmasq.conf", "--", "dnsmasq"],
            "Cmd": ["--no-daemon"],
        },
        "HostConfig": {},
    }
    cmd = _engine()._docker_run_command(cj, "c1")
    assert "--entrypoint webproc" in cmd
    # 镜像名之后必须带上 Entrypoint 剩余元素 + Cmd，否则容器起不来
    assert cmd.endswith("jpillora/dnsmasq --config /etc/dnsmasq.conf -- dnsmasq --no-daemon")


def test_run_command_single_entrypoint_without_args():
    cj = {"Config": {"Image": "alpine", "Entrypoint": ["/bin/sh"]}, "HostConfig": {}}
    cmd = _engine()._docker_run_command(cj, "c1")
    assert cmd.endswith("alpine")


def test_run_command_no_entrypoint_uses_cmd():
    cj = {"Config": {"Image": "alpine", "Cmd": ["sleep", "30"]}, "HostConfig": {}}
    cmd = _engine()._docker_run_command(cj, "c1")
    assert "--entrypoint" not in cmd
    assert cmd.endswith("alpine sleep 30")


# --------------------------------------------------------------------- #
# 3. 恢复后状态如实透出
# --------------------------------------------------------------------- #
def test_parse_restored_status_flags_non_running():
    err = ("AIDBM_RESTORED c1 status=running\n"
           "AIDBM_RESTORED c2 status=restarting\n"
           "noise line\n")
    assert _parse_restored_status(err) == [("c2", "restarting")]


def test_parse_restored_status_all_running():
    assert _parse_restored_status("AIDBM_RESTORED c1 status=running\n") == []
