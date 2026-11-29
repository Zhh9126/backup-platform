# -*- coding: utf-8 -*-
"""Azure Blob provider（2026-11-29 新增）协议级回归。

本机没有 Azure 账号，测试用进程内 HTTP 服务模拟 Azure Blob REST：

* **服务端独立复算 SharedKey 签名**（用原始请求头/查询串按规范重算），
  签名不符即 403 —— 这样能真正校验客户端是否发全了 ``x-ms-date`` /
  ``x-ms-version`` / ``content-length`` / 规范化资源与查询参数；
* 覆盖容器列举/创建、Blob 列举（含分页 marker）、上传（Put Blob）、
  下载（含 Range 断点续传）、HEAD、DELETE；
* 版本列举在服务不支持时必须**如实报错**（不许返回空清单冒充"没有历史版本"）；
* 对象存储引擎（ObjectStorageEngine）走 provider=azure 的完整备份/恢复闭环，
  证明新客户端与既有引擎 duck-typing 完全兼容。
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)

from core.objectstore.azure import AzureBlobClient  # noqa: E402
from core.objectstore.client import ObjectStoreError  # noqa: E402

ACCOUNT = "aidbmtest"
KEY = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()


def _expected_auth(method, path, query_items, headers) -> str:
    """按 Azure SharedKey 规范独立复算签名（服务端视角）。"""
    hl = {k.lower(): ("" if v is None else v) for k, v in headers}
    ms = {k: v for k, v in hl.items() if k.startswith("x-ms-")}
    canon_h = "".join("%s:%s\n" % (k, ms[k].strip()) for k in sorted(ms))
    canon_r = "/" + ACCOUNT + path
    for k, v in sorted(query_items):
        canon_r += "\n%s:%s" % (k.lower(), v)
    cl = hl.get("content-length", "")
    if cl == "0":
        cl = ""
    sts = "\n".join([
        method.upper(), hl.get("content-encoding", ""),
        hl.get("content-language", ""), cl, hl.get("content-md5", ""),
        hl.get("content-type", ""), "", hl.get("if-modified-since", ""),
        hl.get("if-match", ""), hl.get("if-none-match", ""),
        hl.get("if-unmodified-since", ""), hl.get("range", ""),
    ]) + "\n" + canon_h + canon_r
    sig = base64.b64encode(hmac.new(base64.b64decode(KEY), sts.encode("utf-8"),
                                    hashlib.sha256).digest()).decode()
    return "SharedKey %s:%s" % (ACCOUNT, sig)


class _FakeAzure:
    def __init__(self):
        self.containers = {
            "backup": {
                "文件/报告.txt": "中文内容".encode("utf-8"),
                "logs/a.log": b"line1\nline2\n",
                "empty.bin": b"",
            }
        }
        self.versions = {
            "backup": {
                "logs/a.log": [("v1", b"old"), ("v2", b"line1\nline2\n")],
            }
        }
        self.support_versions = False
        self.auth_failures = []
        self.requests = []
        self.blocks = {}          # (container, blob) -> {blockid: bytes}
        self.block_commits = []

    def buckets_store(self, container, key):
        return (self.containers.get(container) or {}).get(key)

    # ---------- 路由 ----------
    def handle(self, h, method):
        parsed = urllib.parse.urlparse(h.path)
        raw_path = urllib.parse.unquote(parsed.path)
        q = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        query = dict(q)
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""

        expect = _expected_auth(method, raw_path, q, h.headers.items())
        got = h.headers.get("Authorization") or ""
        if got != expect:
            self.auth_failures.append((method, raw_path, got, expect))
            return self._xml(h, 403, "AuthenticationFailed",
                             "签名不匹配（服务端复算 %s）" % expect[:40])

        self.requests.append((method, raw_path, query))
        parts = [p for p in raw_path.split("/") if p]
        if parts and parts[0] == ACCOUNT:
            parts = parts[1:]

        # 账户级：列容器
        if not parts:
            if method == "GET" and query.get("comp") == "list":
                items = "".join(
                    "<Container><Name>%s</Name>"
                    "<Last-Modified>Mon, 01 Jan 2026 00:00:00 GMT</Last-Modified>"
                    "</Container>" % n for n in self.containers)
                body_xml = ('<?xml version="1.0" encoding="utf-8"?>'
                            '<EnumerationResults><Containers>%s</Containers>'
                            '<NextMarker /></EnumerationResults>' % items)
                return self._raw_xml(h, 200, body_xml)
            return self._xml(h, 400, "InvalidUri", "unsupported account op")

        container = parts[0]
        blob = "/".join(parts[1:]) if len(parts) > 1 else ""

        if not blob:
            if method == "PUT" and query.get("restype") == "container":
                self.containers.setdefault(container, {})
                return self._empty(h, 201)
            if method == "HEAD":
                return self._empty(h, 200 if container in self.containers else 404)
            if method == "GET" and query.get("comp") == "list":
                if container not in self.containers:
                    return self._xml(h, 404, "ContainerNotFound", "no container")
                if query.get("include") == "versions" and not self.support_versions:
                    return self._xml(h, 400, "InvalidQueryParameterValue",
                                     "include=versions not supported")
                if query.get("include") == "versions":
                    rows = []
                    for key, vers in (self.versions.get(container) or {}).items():
                        for vid, data in vers:
                            rows.append(
                                "<Version><Name>%s</Name><VersionId>%s</VersionId>"
                                "<IsCurrentVersion>%s</IsCurrentVersion>"
                                "<Properties><Content-Length>%d</Content-Length>"
                                "<Etag>&quot;e%s&quot;</Etag>"
                                "<Last-Modified>Mon, 01 Jan 2026 00:00:00 GMT"
                                "</Last-Modified></Properties></Version>"
                                % (key, vid, "true" if vid == vers[-1][0] else "false",
                                   len(data), vid))
                    return self._raw_xml(
                        h, 200,
                        '<EnumerationResults><Blobs>%s</Blobs>'
                        '<NextMarker /></EnumerationResults>' % "".join(rows))
                prefix = query.get("prefix") or ""
                keys = [k for k in self.containers[container] if k.startswith(prefix)]
                keys.sort()
                # 模拟分页：每次最多 2 条，用 NextMarker 续
                start = 0
                marker = query.get("marker") or ""
                if marker:
                    start = keys.index(marker) if marker in keys else 0
                page = keys[start:start + 2]
                rows = []
                for k in page:
                    data = self.containers[container][k]
                    rows.append(
                        "<Blob><Name>%s</Name><Properties>"
                        "<Content-Length>%d</Content-Length>"
                        "<Etag>&quot;e%s&quot;</Etag>"
                        "<Last-Modified>Mon, 01 Jan 2026 00:00:00 GMT</Last-Modified>"
                        "</Properties></Blob>" % (k, len(data), len(data)))
                nxt = keys[start + 2] if len(keys) > start + 2 else ""
                return self._raw_xml(
                    h, 200,
                    '<EnumerationResults><Blobs>%s</Blobs><NextMarker>%s</NextMarker>'
                    '</EnumerationResults>' % ("".join(rows), nxt))

        # Blob 级
        store = self.containers.get(container)
        if store is None:
            return self._xml(h, 404, "ContainerNotFound", "no container")
        if method == "PUT" and query.get("comp") == "block":
            self.blocks.setdefault((container, blob), {})[query["blockid"]] = body
            return self._empty(h, 201)
        if method == "PUT" and query.get("comp") == "blocklist":
            import re as _re
            ids = _re.findall(r"<Latest>(.*?)</Latest>",
                              body.decode("utf-8", "replace"))
            pending = self.blocks.pop((container, blob), {})
            missing = [b for b in ids if b not in pending]
            if missing:
                return self._xml(h, 400, "InvalidBlockList",
                                 "missing blocks: %s" % missing[:3])
            store[blob] = b"".join(pending[b] for b in ids)
            self.block_commits.append((container, blob, len(ids)))
            return self._empty(h, 201)
        if method == "PUT":
            store[blob] = body
            return self._empty(h, 201)
        if method == "HEAD":
            if blob not in store:
                return self._empty(h, 404)
            h.send_response(200)
            h.send_header("Content-Length", str(len(store[blob])))
            h.send_header("ETag", '"etag-%d"' % len(store[blob]))
            h.send_header("Last-Modified", "Mon, 01 Jan 2026 00:00:00 GMT")
            h.send_header("x-ms-blob-type", "BlockBlob")
            h.end_headers()
            return
        if method == "DELETE":
            store.pop(blob, None)
            return self._empty(h, 202)
        if method == "GET":
            if blob not in store:
                return self._xml(h, 404, "BlobNotFound", "no blob")
            data = store[blob]
            rng = h.headers.get("Range") or ""
            if rng.startswith("bytes="):
                start = int(rng[len("bytes="):].split("-")[0] or 0)
                chunk = data[start:]
                h.send_response(206)
                h.send_header("Content-Range", "bytes %d-%d/%d"
                              % (start, max(len(data) - 1, start), len(data)))
            else:
                chunk = data
                h.send_response(200)
            h.send_header("Content-Length", str(len(chunk)))
            h.send_header("ETag", '"etag-%d"' % len(data))
            h.end_headers()
            h.wfile.write(chunk)
            return
        return self._xml(h, 400, "UnsupportedHttpVerb", "unsupported %s" % method)

    # ---------- 输出 ----------
    @staticmethod
    def _raw_xml(h, code, text):
        payload = text.encode("utf-8")
        h.send_response(code)
        h.send_header("Content-Type", "application/xml")
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        h.wfile.write(payload)

    def _xml(self, h, code, err_code, msg):
        return self._raw_xml(
            h, code,
            '<?xml version="1.0" encoding="utf-8"?><Error><Code>%s</Code>'
            "<Message>%s</Message></Error>" % (err_code, msg))

    @staticmethod
    def _empty(h, code):
        h.send_response(code)
        h.send_header("Content-Length", "0")
        h.end_headers()


def _serve(fake: _FakeAzure):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _go(self, method):
            try:
                fake.handle(self, method)
            except Exception as e:      # noqa: BLE001
                try:
                    fake._xml(self, 500, "InternalError", str(e)[:200])
                except Exception:
                    pass

        def do_GET(self):
            self._go("GET")

        def do_HEAD(self):
            self._go("HEAD")

        def do_PUT(self):
            self._go("PUT")

        def do_DELETE(self):
            self._go("DELETE")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _client(port: int) -> AzureBlobClient:
    return AzureBlobClient(account=ACCOUNT, account_key=KEY,
                           endpoint="127.0.0.1:%d" % port, secure=False,
                           addressing="path", retries=0)


def test_client_crud_and_signature(tmp_path):
    fake = _FakeAzure()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        cli = _client(port)
        ok, msg = cli.test_connection()
        assert ok, msg
        assert "1 个" in msg or "容器 1" in msg

        assert cli.bucket_exists("backup") is True
        assert cli.bucket_exists("nope") is False
        assert cli.create_bucket("newc") is True

        # 列出（prefix 分页：每页 2 条，必须翻页取全）
        keys = [o["key"] for o in cli.iter_objects("backup")]
        assert keys == sorted(fake.containers["backup"].keys())
        assert "文件/报告.txt" in keys

        # HEAD / 下载（含中文 key 与 0 字节对象）
        head = cli.head_object("backup", "文件/报告.txt")
        assert head["size"] == len("中文内容".encode("utf-8"))
        dest = str(tmp_path / "下载.bin")
        n = cli.download_to_file("backup", "文件/报告.txt", dest)
        assert n == head["size"]
        with open(dest, "rb") as f:
            assert f.read().decode("utf-8") == "中文内容"

        # 上传 + 读回
        src = tmp_path / "up.bin"
        src.write_bytes(b"x" * 1024)
        res = cli.upload_file("backup", "up/上传.bin", str(src))
        assert res["size"] == 1024
        assert cli.get_bytes("backup", "up/上传.bin") == b"x" * 1024

        # Range 断点续传：模拟上次中断留下 300 字节前缀，续传后必须逐字节完整
        dest2 = str(tmp_path / "resume.bin")
        with open(dest2 + ".aidbm_part", "wb") as f:
            f.write(b"x" * 300)
        got = cli.download_to_file("backup", "up/上传.bin", dest2, resume=True,
                                   expected_size=1024)
        assert got == 1024
        assert open(dest2, "rb").read() == b"x" * 1024
        assert not os.path.exists(dest2 + ".aidbm_part")

        # 删除（幂等）
        cli.delete_object("backup", "up/上传.bin")
        cli.delete_object("backup", "up/上传.bin")
        assert "up/上传.bin" not in fake.containers["backup"]

        # 全程签名都被服务端认可（否则上面任何一步都会 403）
        assert fake.auth_failures == []
    finally:
        srv.shutdown()


def test_block_upload_roundtrip(tmp_path):
    """大对象走 Block Blob 分块（Put Block + Put Block List），字节必须完整。"""
    fake = _FakeAzure()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        cli = _client(port)
        data = os.urandom(11 * 1024 * 1024)
        src = str(tmp_path / "big.bin")
        with open(src, "wb") as f:
            f.write(data)
        res = cli.upload_file("backup", "big/大文件.bin", src,
                              block_threshold=1, block_size=5 * 1024 * 1024)
        assert res["multipart"] is True
        assert res["parts"] == 3
        assert fake.buckets_store("backup", "big/大文件.bin") == data
        assert fake.block_commits and fake.block_commits[-1][2] == 3
    finally:
        srv.shutdown()


def test_versions_unsupported_is_honest(tmp_path):
    fake = _FakeAzure()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        cli = _client(port)
        try:
            list(cli.iter_object_versions("backup", "logs/"))
            raise AssertionError("不支持版本列举时必须抛错，不能返回空清单")
        except ObjectStoreError as e:
            assert "版本" in str(e)

        # 服务支持时能正常列出历史版本
        fake.support_versions = True
        vers = [v["version_id"] for v in cli.iter_object_versions("backup", "logs/")]
        assert vers == ["v1", "v2"]
    finally:
        srv.shutdown()


def test_engine_backup_restore_over_azure(tmp_path):
    """对象存储引擎按 provider=azure 走完整备份/恢复闭环。"""
    from core.engines.object_storage import ObjectStorageEngine

    fake = _FakeAzure()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        task = {
            "id": 77, "name": "azure-e2e", "db_type": "object_storage",
            "host": "127.0.0.1:%d" % port, "port": None,
            "username": ACCOUNT, "password": KEY, "db_name": "backup",
            "extra_options": json.dumps({"os_provider": "azure",
                                         "os_secure": False,
                                         "os_addressing": "path"}),
        }
        eng = ObjectStorageEngine(task, str(tmp_path))
        assert eng.check_client()[0] is True
        res = eng.backup(None)
        assert res.success, res.message
        assert os.path.isfile(res.backup_path)
        # 产物里必须有对象索引与中文 key
        import tarfile
        with tarfile.open(res.backup_path) as tf:
            manifest = json.loads(tf.extractfile("manifest.json").read())
        keys = [o["key"] for o in manifest.get("objects") or
                (manifest.get("buckets") or [{}])[0].get("objects") or []]
        assert "文件/报告.txt" in keys, manifest.keys()

        # 恢复到新的容器名（engine 会按需自动建容器）
        r = eng.restore(res.backup_path, target_bucket="restored",
                        create_bucket=True, overwrite="always")
        assert r.success, r.message
        assert "restored" in fake.containers
        assert fake.containers["restored"]["文件/报告.txt"].decode("utf-8") == "中文内容"
    finally:
        srv.shutdown()


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
