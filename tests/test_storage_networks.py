# -*- coding: utf-8 -*-
"""多存储网络（对标鼎甲 2.9）单测：实体校验、选路解析、复制链路接入。"""
import json

import pytest

import config
from core import db, storage_networks as sn


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "META_DB_PATH", str(tmp_path / "meta.db"))
    monkeypatch.setattr(db, "_ACTIVE", {"backend": "sqlite"})
    db.init_schema()
    yield tmp_path
    db.reset_thread_conn()


def test_create_and_list(env):
    net = sn.create("存储网A", "10.20.30.40", ["data", "replication"], encrypt=True)
    assert net["address"] == "10.20.30.40"
    assert net["purpose_list"] == ["data", "replication"]
    assert net["encrypt"] is True
    assert [n["name"] for n in sn.list_networks()] == ["存储网A"]
    assert len(sn.list_networks("replication")) == 1
    assert len(sn.list_networks("manage")) == 0


def test_address_and_purpose_validation(env):
    with pytest.raises(ValueError):
        sn.create("x", "http://1.2.3.4:9000")       # 不能带协议/端口
    with pytest.raises(ValueError):
        sn.create("x", "1.2.3.4", ["nope"])         # 非法用途
    with pytest.raises(ValueError):
        sn.create("x", "")                          # 空地址
    sn.create("dup", "1.2.3.4")
    with pytest.raises(ValueError):
        sn.create("dup", "1.2.3.5")                 # 重名


def test_endpoint_split_supports_url_and_hostport():
    a = sn.split_endpoint("http://127.0.0.1:9000/bucket")
    assert (a["scheme"], a["host"], a["port"], a["tail"]) == ("http", "127.0.0.1", "9000", "/bucket")
    b = sn.split_endpoint("127.0.0.1:3306")
    assert (b["host"], b["port"]) == ("127.0.0.1", "3306")
    c = sn.split_endpoint("nas.local")
    assert c["host"] == "nas.local" and c["port"] == ""


def test_resolve_endpoint_keeps_shape_and_swaps_host(env):
    sn.create("存储网A", "10.20.30.40", ["data", "replication"], encrypt=True)
    r = sn.resolve_endpoint("http://127.0.0.1:9000/bucket", "存储网A", "data")
    assert r["resolved"] == "http://10.20.30.40:9000/bucket"
    assert r["network"] == "存储网A"

    # 用途不符 → 原样返回并说明原因（不能悄悄走错网）
    r2 = sn.resolve_endpoint("http://127.0.0.1:9000/bucket", "存储网A", "manage")
    assert not r2.get("network") and "不含用途" in r2["note"]
    assert "resolved" not in r2

    # 未绑定 → 原样
    r3 = sn.resolve_endpoint("http://127.0.0.1:9000/bucket", "", "data")
    assert "network" not in r3 or not r3["network"]
    assert "resolved" not in r3


def test_disabled_network_falls_back(env):
    net = sn.create("停用网", "10.0.0.9", ["data"])
    sn.update(net["id"], enabled=False)
    r = sn.resolve_endpoint("http://127.0.0.1:9000", "停用网", "data")
    assert not r.get("network") and "停用" in r["note"]


def test_target_network_reads_extra_options():
    assert sn.target_network({"extra_options": json.dumps({"network": "存储网A"})}) == "存储网A"
    assert sn.target_network({"extra_options": "{}"}) == ""
    assert sn.target_network({}) == ""


def test_tier_replication_uses_network_endpoint(env, monkeypatch):
    """复制链路真的把 endpoint 换成网络地址（不是只有 API 解析）。"""
    from core import tier_replication

    sn.create("存储网A", "10.20.30.40", ["data", "replication"])
    captured = {}

    class _Backend:
        def __init__(self):
            pass

        def save_file(self, path, key):
            return True

    def _fake_get_backend(storage_type, cfg, logger=None):
        captured["endpoint"] = cfg.get("endpoint")
        return _Backend()

    monkeypatch.setattr("core.storage_backends.get_backend", _fake_get_backend)
    target = {"id": 1, "name": "minio-1", "type": "minio",
              "endpoint": "http://127.0.0.1:9000",
              "extra_options": json.dumps({"network": "存储网A"})}
    import logging
    ok = tier_replication._replicate_to_target("/tmp/x", target,
                                               "obj/key", logging.getLogger("t"), "L2")
    assert ok is True
    assert captured["endpoint"] == "http://10.20.30.40:9000"


def test_tier_replication_without_network_keeps_endpoint(env, monkeypatch):
    from core import tier_replication
    captured = {}

    class _Backend:
        def save_file(self, path, key):
            return True

    def _fake_get_backend(storage_type, cfg, logger=None):
        captured["endpoint"] = cfg.get("endpoint")
        return _Backend()

    monkeypatch.setattr("core.storage_backends.get_backend", _fake_get_backend)
    target = {"id": 2, "name": "minio-2", "type": "minio",
              "endpoint": "http://127.0.0.1:9000", "extra_options": "{}"}
    import logging
    assert tier_replication._replicate_to_target("/tmp/x", target, "k",
                                                 logging.getLogger("t"), "L2") is True
    assert captured["endpoint"] == "http://127.0.0.1:9000"
