# -*- coding: utf-8 -*-
"""RAG 备份：多向量库 + 异机通道（2026-12-02 现场反馈）。

锁定四项：
1. 向量库不再硬编码 Qdrant/Chroma：注册表驱动，并如实标注能否读元数据；
2. 异机探测**优先走纳管 SSH**（在目标机本机执行），无纳管才回落平台直连——
   目标库只监听 127.0.0.1 / 防火墙未放通时，直连会误报不可达；
3. 目录型（Chroma）按目标目录核对，缺目录必须明确提示而不是静默通过；
4. target_path（异机落点）可新增可修改。
"""
import os
import sys
import json
import tempfile
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="rag_multi_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

from core import rag_backup as R  # noqa: E402

R.init_schema()


def _task(db_type="qdrant", port=6333):
    _db.execute(
        "INSERT INTO backup_tasks(name, db_type, host, port, username, password,"
        " db_name, backup_mode, enabled, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("ut-%s" % db_type, db_type, "10.0.0.1", port, "", "", "", "logical", 0,
         _db.now_iso()))
    return int(_db.query_one("SELECT MAX(id) AS i FROM backup_tasks")["i"])


def _kb(db_type="qdrant", **kw):
    data = dict(name="ut-kb", vector_task_id=_task(db_type),
                embed_model="bge", embed_version="v1", embed_dim=1024,
                distance_metric="Cosine", chunk_size=512, chunk_overlap=64)
    data.update(kw)
    return R.create_kb(data)


# --------------------------------------------------------------------------- #
# 1. 注册表：多向量库 + 能力标注
# --------------------------------------------------------------------------- #
def test_registry_covers_multiple_vector_dbs():
    engines = {e["db_type"]: e for e in R.list_engines()}
    for key in ("qdrant", "milvus", "weaviate", "elasticsearch", "chroma",
                "pgvector"):
        assert key in engines, "注册表必须包含 %s" % key
        assert engines[key]["label"] and engines[key]["doc"]
    # 能真实读元数据 / 只能快照级，必须区分（不虚报）
    assert engines["qdrant"]["meta"] is True
    assert engines["milvus"]["meta"] is True
    assert engines["chroma"]["meta"] is False
    assert engines["chroma"]["path_based"] is True
    assert engines["pgvector"]["meta"] is False


def test_unknown_engine_is_marked_unsupported():
    info = R.engine_of("not-a-vdb")
    assert info["supported"] is False
    assert info["meta"] is False


def test_parse_payload_for_each_engine():
    names, _, note = R._parse_engine_payload(
        "qdrant", {"result": {"collections": [{"name": "kb1"}, {"name": "kb2"}]}})
    assert names == ["kb1", "kb2"] and "2" in note

    names, _, _ = R._parse_engine_payload(
        "milvus", {"data": ["c1", {"collectionName": "c2"}]})
    assert names == ["c1", "c2"]

    names, details, _ = R._parse_engine_payload(
        "weaviate", {"classes": [{"class": "Doc", "vectorizer": "none",
                                  "vectorIndexConfig": {"distance": "cosine"}}]})
    assert names == ["Doc"] and details[0]["distance"] == "cosine"

    names, details, _ = R._parse_engine_payload(
        "elasticsearch", [{"index": "docs", "docs.count": "12"},
                          {"index": ".kibana", "docs.count": "1"}])
    assert names == ["docs"] and details[0]["points_count"] == 12


# --------------------------------------------------------------------------- #
# 2. 异机通道：SSH 优先，直连兜底
# --------------------------------------------------------------------------- #
_SSH = {"id": 1, "name": "target", "host_key": "root@10.0.0.9:22",
        "hostname": "10.0.0.9", "port": 22, "username": "root",
        "os_type": "linux"}


def test_target_probe_uses_ssh_channel_when_managed():
    kid = _kb("qdrant", target_host="10.0.0.9", target_port=6333)
    body = json.dumps({"result": {"collections": [{"name": "kb1"}]}})
    with mock.patch.object(R, "match_ssh_host", return_value=_SSH), \
            mock.patch.object(R, "_ssh_http_get",
                              return_value=(0, body, "")) as ssh_get, \
            mock.patch.object(R, "_http_json",
                              side_effect=AssertionError("纳管主机时不应直连")):
        res = R.probe_target(R.get_kb(kid))
    assert res["channel"] == "ssh"
    assert res["reachable"] is True
    assert res["collections"] == ["kb1"]
    assert "SSH" in res["note"]
    # 关键：在目标机本机（127.0.0.1）执行，而不是从平台连目标 IP
    assert "127.0.0.1:6333" in ssh_get.call_args[0][1]


def test_target_probe_falls_back_to_direct_without_ssh():
    kid = _kb("qdrant", target_host="10.0.0.8", target_port=6333)
    with mock.patch.object(R, "match_ssh_host", return_value=None), \
            mock.patch.object(R, "_ssh_http_get",
                              side_effect=AssertionError("无纳管不该走 SSH")), \
            mock.patch.object(R, "_http_json",
                              return_value=("{}", {"result": {"collections": []}})):
        res = R.probe_target(R.get_kb(kid))
    assert res["channel"] == "direct"
    assert res["reachable"] is True


def test_target_probe_unreachable_gives_actionable_hint():
    kid = _kb("qdrant", target_host="10.0.0.7", target_port=6333)
    with mock.patch.object(R, "match_ssh_host", return_value=None), \
            mock.patch.object(R, "_http_json",
                              side_effect=OSError("Connection refused")):
        res = R.probe_target(R.get_kb(kid))
    assert res["reachable"] is False
    assert "不可达" in res["note"]
    assert "纳管" in res["hint"]          # 给出可执行处置，不是裸错误


def test_target_probe_rejects_non_json_response():
    """端口通但连到的不是向量库（返回纯文本/HTML）→ 不得判为就绪。"""
    kid = _kb("qdrant", target_host="10.0.0.9", target_port=22)
    with mock.patch.object(R, "match_ssh_host", return_value=_SSH), \
            mock.patch.object(R, "_ssh_http_get",
                              return_value=(0, "SSH-2.0-OpenSSH_8.0", "")):
        res = R.probe_target(R.get_kb(kid))
    assert res["reachable"] is False
    assert "JSON" in res["note"]
    assert res["hint"]


def test_target_probe_ssh_failure_reports_channel():
    kid = _kb("qdrant", target_host="10.0.0.9", target_port=6333)
    with mock.patch.object(R, "match_ssh_host", return_value=_SSH), \
            mock.patch.object(R, "_ssh_http_get",
                              return_value=(7, "", "Failed to connect")):
        res = R.probe_target(R.get_kb(kid))
    assert res["reachable"] is False
    assert "经 SSH" in res["note"]


# --------------------------------------------------------------------------- #
# 3. 目录型向量库（Chroma）
# --------------------------------------------------------------------------- #
def test_dir_engine_without_path_prompts_for_directory():
    kid = _kb("chroma", target_host="10.0.0.9", target_port=8000)
    res = R.probe_target(R.get_kb(kid))
    assert res["reachable"] is None
    assert "目标目录" in res["note"] or "目标目录" in res["hint"]


def test_dir_engine_probes_directory_over_ssh():
    kid = _kb("chroma", target_host="10.0.0.9", target_port=8000,
              target_path="/data/chroma")
    with mock.patch.object(R, "match_ssh_host", return_value=_SSH), \
            mock.patch.object(R, "_ssh_dir_probe",
                              return_value={"exists": True, "files": 7,
                                            "rc": 0, "stderr": ""}):
        res = R.probe_target(R.get_kb(kid))
    assert res["channel"] == "ssh"
    assert res["reachable"] is True
    assert "7" in res["note"]


def test_dir_engine_without_ssh_is_honest():
    kid = _kb("chroma", target_host="10.0.0.8", target_path="/data/chroma")
    with mock.patch.object(R, "match_ssh_host", return_value=None):
        res = R.probe_target(R.get_kb(kid))
    assert res["reachable"] is None
    assert "纳管" in res["note"]


# --------------------------------------------------------------------------- #
# 4. target_path 存取 + 探测参数覆盖
# --------------------------------------------------------------------------- #
def test_target_path_roundtrip():
    kid = _kb("chroma", target_host="10.0.0.9", target_port=8000,
              target_path="/data/chroma")
    assert R.get_kb(kid)["target_path"] == "/data/chroma"
    R.update_kb(kid, {"target_path": "/srv/chroma"})
    assert R.get_kb(kid)["target_path"] == "/srv/chroma"


def test_probe_target_override_wins_over_saved_config():
    kid = _kb("qdrant", target_host="", target_port=0)
    with mock.patch.object(R, "match_ssh_host", return_value=None), \
            mock.patch.object(R, "_http_json",
                              return_value=("{}", {"result": {"collections": []}})):
        res = R.probe_target(R.get_kb(kid),
                             {"target_host": "10.0.0.6", "target_port": 6334})
    assert res["host"] == "10.0.0.6"
    assert res["port"] == 6334
    assert res["reachable"] is True
