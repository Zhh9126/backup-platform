# -*- coding: utf-8 -*-
"""Elasticsearch / OpenSearch 引擎（2026-11-29 新增）协议级回归。

本机没有 ES 集群，测试用**进程内真实 HTTP 服务**模拟 Elasticsearch REST
语义（/、_cat/indices、_mapping、_settings、scroll、_bulk、_count、_refresh），
因此验证的是引擎实际发出的请求与解析逻辑，而不是打桩函数：

* 备份：索引过滤（系统索引排除/通配/排除规则）→ 映射与设置落盘 →
  scroll 分批导出（每批受 es_batch 限制）→ 归档内文档数与清单一致；
* 恢复：单索引改名、多索引前缀改名、目标已存在的覆盖保护、
  _bulk 灌入后 _count 硬核对；
* 校验：归档条数与清单一致才通过，篡改清单必须失败。
"""
import io
import json
import os
import socket
import sys
import tarfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)

from core.engines.elasticsearch import ElasticsearchEngine  # noqa: E402


class _FakeES:
    """极简 ES 状态机（覆盖引擎用到的 REST 端点）。"""

    def __init__(self):
        self.indices = {
            "orders": {
                "mapping": {"properties": {"id": {"type": "integer"},
                                           "name": {"type": "text"}}},
                "settings": {"index": {"number_of_shards": "1",
                                       "number_of_replicas": "1",
                                       "uuid": "U1", "creation_date": "1",
                                       "provided_name": "orders",
                                       "version": {"created": "8000099"},
                                       "routing": {"allocation": {"include": {
                                           "_tier_preference": "data_content"}}}}},
                "docs": {"1": {"id": 1, "name": "订单-甲"},
                         "2": {"id": 2, "name": "订单-乙"},
                         "3": {"id": 3, "name": "订单-丙"},
                         "4": {"id": 4, "name": "订单-丁"},
                         "5": {"id": 5, "name": "订单-戊"}},
            },
            "logs-2026": {
                "mapping": {"properties": {"msg": {"type": "text"}}},
                "settings": {"index": {"number_of_shards": "1",
                                       "number_of_replicas": "0"}},
                "docs": {"a": {"msg": "启动"}, "b": {"msg": "停止"},
                         "c": {"msg": "重启"}},
            },
            ".kibana": {
                "mapping": {"properties": {"x": {"type": "keyword"}}},
                "settings": {"index": {"number_of_shards": "1"}},
                "docs": {"k": {"x": "系统索引"}},
            },
        }
        self.scrolls = {}
        self.created = []
        self.deleted = []
        self.snapshots = {}        # (repo, snap) -> {state, indices, polls}
        self.restores = []         # 收到的 _restore 请求体
        self.snapshot_fail = ""    # 非空则快照以此状态结束（PARTIAL/FAILED）

    # ---- 路由 ----
    def handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        parsed = urllib.parse.urlparse(h.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        raw = h.rfile.read(int(h.headers.get("Content-Length") or 0)) \
            if method in ("POST", "PUT") else b""
        body = {}
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = {}

        if path == "/" and method == "GET":
            return self._json(h, 200, {
                "cluster_name": "fake-cluster",
                "version": {"number": "8.11.1"}, "_nodes": {"total": 1}})
        if path == "/_cat/indices" and method == "GET":
            rows = []
            for name, spec in self.indices.items():
                rows.append({"index": name, "health": "green", "status": "open",
                             "docs.count": str(len(spec["docs"])),
                             "store.size": "1kb"})
            return self._json(h, 200, rows)
        if path == "/_search/scroll":
            if method == "DELETE":
                return self._json(h, 200, {"succeeded": True})
            sid = body.get("scroll_id")
            st = self.scrolls.get(sid)
            if not st:
                return self._json(h, 404, {"error": {"type": "search_phase",
                                                     "reason": "无此游标"}})
            batch = st["docs"][:st["size"]]
            st["docs"] = st["docs"][st["size"]:]
            hits = [{"_id": i, "_source": s} for i, s in batch]
            return self._json(h, 200, {"_scroll_id": sid,
                                       "hits": {"hits": hits}})
        if path == "/_bulk" and method == "POST":
            return self._bulk(h, raw)
        if path == "/_recovery":
            # 恢复已完成：active_only 里没有条目（引擎据此判定 done）
            return self._json(h, 200, {})
        if path.startswith("/_snapshot/"):
            return self._snapshot_route(h, method, path, body)

        parts = [p for p in path.split("/") if p]
        if not parts:
            return self._json(h, 404, {"error": "unknown"})
        idx = urllib.parse.unquote(parts[0])
        tail = "/".join(parts[1:])
        spec = self.indices.get(idx)

        if not tail:                          # /{index}
            if method == "HEAD":
                if spec is None:
                    return self._empty(h, 404)
                return self._empty(h, 200)
            if method == "PUT":
                if spec is not None and not body.get("_recreate"):
                    return self._json(h, 400, {"error": {
                        "type": "resource_already_exists_exception",
                        "reason": "index [%s] already exists" % idx}})
                self.indices[idx] = {
                    "mapping": body.get("mappings") or {},
                    "settings": {"index": body.get("settings") or {}},
                    "docs": {}}
                self.created.append(idx)
                return self._json(h, 200, {"acknowledged": True})
            if method == "DELETE":
                self.indices.pop(idx, None)
                self.deleted.append(idx)
                return self._json(h, 200, {"acknowledged": True})
        if spec is None:
            return self._json(h, 404, {"error": {"type": "index_not_found_exception",
                                                 "reason": "no such index [%s]" % idx}})
        if tail == "_mapping" and method == "GET":
            return self._json(h, 200, {idx: {"mappings": spec["mapping"]}})
        if tail == "_settings" and method == "GET":
            return self._json(h, 200, {idx: {"settings": spec["settings"]}})
        if tail == "_count" and method == "GET":
            return self._json(h, 200, {"count": len(spec["docs"])})
        if tail == "_refresh":
            return self._json(h, 200, {"_shards": {"total": 1}})
        if tail == "_search" and method == "POST":
            size = int(body.get("size") or 10)
            sid = "scroll-%d" % (len(self.scrolls) + 1)
            items = list(spec["docs"].items())
            self.scrolls[sid] = {"docs": items[size:], "size": size,
                                 "index": idx}
            hits = [{"_id": i, "_source": s} for i, s in items[:size]]
            return self._json(h, 200, {"_scroll_id": sid,
                                       "hits": {"hits": hits}})
        return self._json(h, 400, {"error": {"type": "bad_request",
                                             "reason": "unsupported %s %s"
                                                       % (method, tail)}})

    def _bulk(self, h, raw: bytes):
        lines = [l for l in raw.decode("utf-8").split("\n") if l.strip()]
        items, errors = [], False
        i = 0
        while i + 1 < len(lines):
            action = json.loads(lines[i]).get("index") or {}
            doc = json.loads(lines[i + 1])
            idx = action.get("_index")
            spec = self.indices.get(idx)
            if spec is None:
                errors = True
                items.append({"index": {"_id": action.get("_id"), "status": 404,
                                        "error": {"reason": "no such index"}}})
            else:
                spec["docs"][str(action.get("_id"))] = doc
                items.append({"index": {"_id": action.get("_id"), "status": 201}})
            i += 2
        return self._json(h, 200, {"errors": errors, "items": items})

    # ---------- 原生快照 ----------
    def _snapshot_route(self, h, method: str, path: str, body: dict) -> None:
        parts = [p for p in path.split("/") if p]      # ['_snapshot', repo, snap, ...]
        if len(parts) < 3:
            return self._json(h, 400, {"error": "repo/snapshot required"})
        repo, snap = urllib.parse.unquote(parts[1]), urllib.parse.unquote(parts[2])
        tail = "/".join(parts[3:])
        key = (repo, snap)
        if method == "PUT" and not tail:
            inds = str(body.get("indices") or "").split(",")
            inds = [x for x in inds if x]
            self.snapshots[key] = {"state": "IN_PROGRESS", "indices": inds,
                                   "polls": 0}
            return self._json(h, 200, {"accepted": True})
        rec = self.snapshots.get(key)
        if rec is None:
            return self._json(h, 404, {"error": {"type": "snapshot_missing",
                                                 "reason": "no such snapshot"}})
        if tail == "_status" and method == "GET":
            rec["polls"] += 1
            if rec["polls"] >= 2:      # 第二次轮询即完成（避免测试等待）
                rec["state"] = self.snapshot_fail or "SUCCESS"
            return self._json(h, 200, {"snapshots": [{
                "snapshot": snap, "repository": repo, "state": rec["state"],
                "stats": {"total": {"file_count": 12 + len(rec["indices"]),
                                    "size_in_bytes": 4096 * len(rec["indices"])}},
                "indices": rec["indices"]}]})
        if not tail and method == "GET":
            return self._json(h, 200, {"snapshots": [{
                "snapshot": snap, "state": rec["state"],
                "indices": rec["indices"]}]})
        if tail == "_restore" and method == "POST":
            self.restores.append(body)
            inds = str(body.get("indices") or "").split(",")
            pat = body.get("rename_pattern")
            rep = body.get("rename_replacement")
            import re as _re
            for raw_idx in (x for x in inds if x):
                name = urllib.parse.unquote(raw_idx)
                if pat and rep:
                    # ES 用 $1 引用捕获组，Python re 用 \1 —— mock 侧做等价转换
                    name = _re.sub(pat, str(rep).replace("$", "\\"), name)
                if name not in self.indices:
                    self.indices[name] = {"mapping": {}, "settings": {"index": {}},
                                          "docs": {}}
                    self.created.append(name)
            return self._json(h, 200, {"accepted": True})
        return self._json(h, 400, {"error": "unsupported %s %s" % (method, path)})

    # ---- 输出 ----
    @staticmethod
    def _json(h, code: int, obj) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        h.send_response(code)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        h.wfile.write(payload)

    @staticmethod
    def _empty(h, code: int) -> None:
        h.send_response(code)
        h.send_header("Content-Length", "0")
        h.end_headers()


def _serve(fake: _FakeES):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):        # 静默
            pass

        def _go(self, method):
            try:
                fake.handle(self, method)
            except Exception as e:        # noqa: BLE001
                try:
                    fake._json(self, 500, {"error": str(e)})
                except Exception:
                    pass

        def do_GET(self):
            self._go("GET")

        def do_HEAD(self):
            self._go("HEAD")

        def do_POST(self):
            self._go("POST")

        def do_PUT(self):
            self._go("PUT")

        def do_DELETE(self):
            self._go("DELETE")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _task(port: int, **kw) -> dict:
    task = {"id": 901, "name": "es-e2e", "db_type": "elasticsearch",
            "host": "127.0.0.1", "port": port, "username": "",
            "password": "", "db_name": "orders", "extra_options": "{}"}
    task.update(kw)
    return task


def test_backup_restore_roundtrip(tmp_path):
    fake = _FakeES()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        eng = ElasticsearchEngine(_task(port), str(tmp_path))

        # 1) 单索引备份（db_name=orders），es_batch=3 触发多轮 scroll
        eng.task["extra_options"] = json.dumps({"es_batch": 3})
        res = eng.backup(None)
        assert res.success, res.message
        assert os.path.isfile(res.backup_path)
        with tarfile.open(res.backup_path) as tf:
            names = tf.getnames()
            manifest = json.loads(tf.extractfile("manifest.json").read())
            # 设置里不可恢复项必须被剔除（uuid/provided_name/version 等）
            settings = json.loads(
                tf.extractfile("indices/orders/settings.json").read())
        assert [e["index"] for e in manifest["indices"]] == ["orders"]
        assert manifest["totals"]["doc_count"] == 5
        assert "uuid" not in settings and "provided_name" not in settings
        assert settings.get("number_of_shards") == "1"
        assert settings.get("routing.allocation.include._tier_preference") \
            == "data_content"
        assert "indices/orders/docs.ndjson" in names
        assert "indices/orders/mapping.json" in names

        # 2) 归档校验通过
        v = eng.verify_record({"backup_path": res.backup_path})
        assert v.success, v.message
        assert "5 条文档" in v.message

        # 3) 恢复到异名索引
        r = eng.restore(res.backup_path, target_db="orders_restored")
        assert r.success, r.message
        assert fake.indices["orders_restored"]["docs"].keys() == {"1", "2", "3", "4", "5"}
        assert fake.indices["orders_restored"]["docs"]["1"]["name"] == "订单-甲"
        assert fake.indices["orders"]["docs"].keys() == {"1", "2", "3", "4", "5"}

        # 4) 目标已存在 → 覆盖保护（绝不静默删除生产索引）
        again = eng.restore(res.backup_path, target_db="orders_restored")
        assert not again.success
        assert "已存在" in again.message

        # 5) 显式允许覆盖 → 删除重建
        eng.task["extra_options"] = json.dumps({"es_restore_overwrite": True})
        over = eng.restore(res.backup_path, target_db="orders_restored")
        assert over.success, over.message
        assert "orders_restored" in fake.deleted

        # 6) 全索引备份：系统索引默认排除，多索引恢复用前缀
        eng.task["db_name"] = ""
        eng.task["extra_options"] = "{}"
        res2 = eng.backup(None)
        assert res2.success, res2.message
        with tarfile.open(res2.backup_path) as tf:
            m2 = json.loads(tf.extractfile("manifest.json").read())
        got = sorted(e["index"] for e in m2["indices"])
        # 上一步恢复出的 orders_restored 也是集群里的真实索引，必须一并纳入
        assert got == ["logs-2026", "orders", "orders_restored"]
        assert m2["totals"]["doc_count"] == 13

        r2 = eng.restore(res2.backup_path, target_db="pfx")
        assert r2.success, r2.message
        assert "pfx-orders" in fake.indices and "pfx-logs-2026" in fake.indices
        assert len(fake.indices["pfx-orders"]["docs"]) == 5

        # 7) 索引清单（供自动发现/预检）
        assert "orders" in eng.list_databases()
    finally:
        srv.shutdown()


def test_system_indices_can_be_included(tmp_path):
    fake = _FakeES()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        eng = ElasticsearchEngine(_task(port, db_name=""),
                                  str(tmp_path))
        eng.task["extra_options"] = json.dumps({"es_include_system": True})
        res = eng.backup(None)
        assert res.success, res.message
        with tarfile.open(res.backup_path) as tf:
            m = json.loads(tf.extractfile("manifest.json").read())
        assert ".kibana" in [e["index"] for e in m["indices"]]
    finally:
        srv.shutdown()


def test_verify_detects_tampered_manifest(tmp_path):
    """清单声称 99 条、归档里只有 1 条 → 校验必须失败（不许假通过）。"""
    path = str(tmp_path / "bad.tar.gz")
    manifest = {"indices": [{"index": "orders", "docs_backed_up": 99}]}
    with tarfile.open(path, "w:gz") as tf:
        raw = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
        docs = b'{"_id": "1", "_source": {}}\n'
        info2 = tarfile.TarInfo("indices/orders/docs.ndjson")
        info2.size = len(docs)
        tf.addfile(info2, io.BytesIO(docs))
    eng = ElasticsearchEngine(_task(1), str(tmp_path))
    res = eng.verify_record({"backup_path": path})
    assert not res.success
    assert "不一致" in res.message


def test_unreachable_cluster_reports_real_reason(tmp_path):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                       # 端口已释放 → 连接必然被拒
    eng = ElasticsearchEngine(_task(port), str(tmp_path))
    res = eng.backup(None)
    assert not res.success
    assert "连接" in res.message and "失败" in res.message


def test_probe_uses_same_http_channel():
    from core.probe import probe_db_connection
    fake = _FakeES()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        ok, msg = probe_db_connection("elasticsearch", "127.0.0.1", port,
                                      "", "", "", 5)
        assert ok is True, msg
        assert "8.11.1" in msg and "fake-cluster" in msg
    finally:
        srv.shutdown()


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))


def test_snapshot_channel_backup(tmp_path):
    """配置 es_snapshot_repo 后走原生快照：产物是清单，指向仓库里的快照。"""
    fake = _FakeES()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        eng = ElasticsearchEngine(_task(port), str(tmp_path))
        eng.task["extra_options"] = json.dumps(
            {"es_snapshot_repo": "backup_repo", "es_snapshot_wait": 60})
        res = eng.backup(None)
        assert res.success, res.message
        assert "backup_repo" in res.message and "快照" in res.message
        assert "集群仓库" in res.message          # 诚实提示必须出现
        with tarfile.open(res.backup_path) as tf:
            man = json.loads(tf.extractfile("manifest.json").read())
        assert man["channel"] == "snapshot"
        assert man["repo"] == "backup_repo"
        assert man["snapshot"].startswith("aidbm_")
        assert [i["index"] for i in man["indices"]] == ["orders"]
        assert man["totals"]["files"] == 13
        key = ("backup_repo", man["snapshot"])
        assert fake.snapshots[key]["state"] == "SUCCESS"
    finally:
        srv.shutdown()


def test_snapshot_partial_is_reported(tmp_path):
    fake = _FakeES()
    fake.snapshot_fail = "PARTIAL"
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        eng = ElasticsearchEngine(_task(port, db_name="orders,logs-2026"),
                                  str(tmp_path))
        eng.task["extra_options"] = json.dumps(
            {"es_snapshot_repo": "repo2", "es_snapshot_wait": 60})
        res = eng.backup(None)
        assert res.success, res.message
        assert "PARTIAL" in res.message          # 不能静默当成功
    finally:
        srv.shutdown()


def test_snapshot_failed_is_failed(tmp_path):
    fake = _FakeES()
    fake.snapshot_fail = "FAILED"
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        eng = ElasticsearchEngine(_task(port), str(tmp_path))
        eng.task["extra_options"] = json.dumps(
            {"es_snapshot_repo": "repo3", "es_snapshot_wait": 60})
        res = eng.backup(None)
        assert not res.success
        assert "repo3" in res.message
    finally:
        srv.shutdown()


def test_snapshot_restore_uses_restore_api(tmp_path):
    """从快照清单恢复：调 _restore 并带改名规则，目标索引真实出现在集群里。"""
    fake = _FakeES()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        eng = ElasticsearchEngine(_task(port), str(tmp_path))
        eng.task["extra_options"] = json.dumps(
            {"es_snapshot_repo": "backup_repo", "es_snapshot_wait": 60})
        res = eng.backup(None)
        assert res.success, res.message

        fake.indices.pop("orders", None)         # 模拟源索引已删
        r2 = eng.restore(res.backup_path, target_db="bak")
        assert r2.success, r2.message
        assert fake.restores, "必须真的调用 _restore"
        body = fake.restores[0]
        assert body["indices"] == "orders"
        # 单索引：target_db 直接就是目标索引名，rename 必须精确匹配
        assert body["rename_pattern"] == "orders"
        assert body["rename_replacement"] == "bak"
        assert "bak" in fake.indices             # 目标索引真实存在
        assert "bak" in r2.message
    finally:
        srv.shutdown()


def test_logical_channel_still_default_without_repo(tmp_path):
    fake = _FakeES()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        eng = ElasticsearchEngine(_task(port), str(tmp_path))
        res = eng.backup(None)
        assert res.success, res.message
        with tarfile.open(res.backup_path) as tf:
            man = json.loads(tf.extractfile("manifest.json").read())
        assert man.get("channel") != "snapshot"   # 未配置仓库仍走逻辑导出
        assert fake.snapshots == {}
    finally:
        srv.shutdown()
