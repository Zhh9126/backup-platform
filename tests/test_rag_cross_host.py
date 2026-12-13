# -*- coding: utf-8 -*-
"""RAG知识库备份：异机恢复目标（2026-12-01 用户诉求）。

用户口径：「AI模型备份里面怎么还要RAG备份呢，而且RAG备份肯定要支持异机的啊」。
本文件锁定：
1. 知识库支持记录异机恢复目标（target_host / target_port），可新增可修改；
2. 恢复前校验会先**真实探测**异机目标（Qdrant HTTP / 其它库型 TCP），
   不可达即明确拒绝并给处置，不会等到恢复一半才发现连不上；
3. 未配置异机目标时行为不变（恢复到源主机）。
"""
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="rag_cross_test_")
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = _TMP
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db as _db  # noqa: E402

_db.init_schema()

from core import rag_backup as R  # noqa: E402

R.init_schema()


def _make_vector_task(db_type="qdrant", port=6333):
    _db.execute(
        "INSERT INTO backup_tasks(name, db_type, host, port, username, password,"
        " db_name, backup_mode, enabled, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("ut-vector-%s" % db_type, db_type, "127.0.0.1", port, "", "", "",
         "logical", 0, _db.now_iso()))
    return int(_db.query_one("SELECT MAX(id) AS i FROM backup_tasks")["i"])


def _kb(**kw):
    data = dict(name="ut-kb", vector_task_id=_make_vector_task(),
                embed_model="text-embedding-3-large", embed_version="v2",
                embed_dim=1536, distance_metric="Cosine",
                chunk_size=512, chunk_overlap=64, chunk_strategy="recursive")
    data.update(kw)
    return R.create_kb(data)


def test_cross_host_fields_roundtrip():
    kid = _kb(target_host="192.168.163.60", target_port=6333)
    kb = R.get_kb(kid)
    assert kb["target_host"] == "192.168.163.60"
    assert int(kb["target_port"]) == 6333
    # 修改
    R.update_kb(kid, {"target_host": "192.168.163.61", "target_port": 6334})
    kb = R.get_kb(kid)
    assert kb["target_host"] == "192.168.163.61"
    assert int(kb["target_port"]) == 6334
    # 清空 = 回源主机
    R.update_kb(kid, {"target_host": "", "target_port": 0})
    assert R.get_kb(kid)["target_host"] == ""


def test_probe_target_without_cross_host_is_noop():
    kid = _kb()
    probe = R.probe_target(R.get_kb(kid))
    assert probe["host"] == ""
    assert probe["reachable"] is None          # 不探测，按源主机处理
    assert "源主机" in probe["note"]


def test_probe_target_unreachable_port():
    kid = _kb(target_host="127.0.0.1", target_port=1)   # 1 端口必然连不上
    probe = R.probe_target(R.get_kb(kid))
    assert probe["reachable"] is False
    assert "不可达" in probe["note"]


def test_precheck_blocks_when_cross_host_unreachable():
    kid = _kb(target_host="127.0.0.1", target_port=1)
    R.build_baseline(kid)                       # 先有基线
    res = R.precheck_restore(kid)
    assert res["ok"] is False
    assert "异机目标不可用" in res["reason"]
    assert res["hint"]


def test_precheck_same_host_keeps_original_behaviour():
    """未配异机目标：仍按配置指纹判定，不因缺少网络探测而失败。"""
    kid = _kb()
    R.build_baseline(kid)
    res = R.precheck_restore(kid)
    assert res.get("target", {}).get("host", "") == ""
    assert res["ok"] is True
