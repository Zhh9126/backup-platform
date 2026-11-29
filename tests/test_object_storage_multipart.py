# -*- coding: utf-8 -*-
"""S3 分片上传（Multipart Upload）回归（2026-11-29 新增）。

背景：此前 `upload_file` 只有单次 Put Object，而 S3 单次 PUT 上限 5 GiB——
几十 GB 的备份产物必然失败，文档里也自认 "Multipart 尚未实现"。
本轮实现 CreateMultipartUpload / UploadPart / Complete / Abort，
本测试用进程内伪 S3 服务锁住协议细节：

* 分片必须按 PartNumber 顺序拼接，最终字节与源文件逐字节一致；
* 单片小于 5 MiB 时客户端自动抬到最小分片（S3 硬性要求）；
* 任一分片失败必须 **Abort**，不留悬挂分片；
* 小对象仍走单次 PUT（multipart=False），不改变既有行为。
"""
import hashlib
import os
import re
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)

from core.objectstore.client import ObjectStoreClient, ObjectStoreError  # noqa: E402


class _FakeS3:
    def __init__(self):
        self.buckets = {}          # bucket -> {key: bytes}
        self.uploads = {}          # upload_id -> {"bucket","key","parts":{n:bytes}}
        self.aborted = []
        self.fail_part = 0         # >0 时该分片返回 500

    def handle(self, h, method):
        parsed = urllib.parse.urlparse(h.path)
        path = urllib.parse.unquote(parsed.path)
        q = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        parts = [p for p in path.split("/") if p]
        if not parts:
            return self._xml(h, 200, "<ListAllMyBucketsResult/>")
        bucket = parts[0]
        key = "/".join(parts[1:]) if len(parts) > 1 else ""
        if not key:
            if method == "PUT":
                self.buckets.setdefault(bucket, {})
                return self._empty(h, 200)
            if method == "DELETE":
                self.buckets.pop(bucket, None)
                return self._empty(h, 204)
            return self._empty(h, 404)
        store = self.buckets.setdefault(bucket, {})

        if method == "POST" and "uploads" in q:
            uid = "up%d" % (len(self.uploads) + 1)
            self.uploads[uid] = {"bucket": bucket, "key": key, "parts": {}}
            return self._xml(h, 200,
                             "<InitiateMultipartUploadResult><UploadId>%s"
                             "</UploadId></InitiateMultipartUploadResult>" % uid)
        if method == "PUT" and q.get("uploadId"):
            uid = q["uploadId"]
            no = int(q.get("partNumber") or 0)
            if self.fail_part and no == self.fail_part:
                return self._xml(h, 500, "<Error><Code>InternalError</Code>"
                                         "<Message>boom</Message></Error>")
            self.uploads[uid]["parts"][no] = body
            h.send_response(200)
            h.send_header("ETag", '"etag-%d"' % no)
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if method == "POST" and q.get("uploadId"):
            uid = q["uploadId"]
            st = self.uploads.pop(uid)
            data = b"".join(st["parts"][n] for n in sorted(st["parts"]))
            store[key] = data
            return self._xml(h, 200,
                             "<CompleteMultipartUploadResult><Location>/%s/%s"
                             "</Location><ETag>\"final\"</ETag>"
                             "</CompleteMultipartUploadResult>" % (bucket, key))
        if method == "DELETE" and q.get("uploadId"):
            uid = q["uploadId"]
            self.uploads.pop(uid, None)
            self.aborted.append(uid)
            return self._empty(h, 204)
        if method == "PUT":
            store[key] = body
            h.send_response(200)
            h.send_header("ETag", '"etag-single"')
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if method == "GET":
            if key not in store:
                return self._xml(h, 404, "<Error><Code>NoSuchKey</Code></Error>")
            data = store[key]
            rng = h.headers.get("Range") or ""
            m = re.match(r"bytes=(\d+)-", rng or "")
            if m:
                start = int(m.group(1))
                chunk = data[start:]
                h.send_response(206)
                h.send_header("Content-Range", "bytes %d-%d/%d"
                              % (start, len(data) - 1, len(data)))
            else:
                chunk = data
                h.send_response(200)
            h.send_header("Content-Length", str(len(chunk)))
            h.send_header("ETag", '"e"')
            h.end_headers()
            h.wfile.write(chunk)
            return
        if method == "DELETE":
            store.pop(key, None)
            return self._empty(h, 204)
        return self._empty(h, 400)

    @staticmethod
    def _xml(h, code, text):
        payload = text.encode()
        h.send_response(code)
        h.send_header("Content-Type", "application/xml")
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        h.wfile.write(payload)

    @staticmethod
    def _empty(h, code):
        h.send_response(code)
        h.send_header("Content-Length", "0")
        h.end_headers()


def _serve(fake):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _go(self, method):
            try:
                fake.handle(self, method)
            except Exception as e:      # noqa: BLE001
                fake._xml(self, 500, "<Error><Message>%s</Message></Error>" % e)

        def do_GET(self):
            self._go("GET")

        def do_PUT(self):
            self._go("PUT")

        def do_POST(self):
            self._go("POST")

        def do_DELETE(self):
            self._go("DELETE")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _client(port):
    return ObjectStoreClient(endpoint="127.0.0.1:%d" % port,
                             access_key="ak", secret_key="sk",
                             secure=False, addressing="path", retries=0)


def test_multipart_upload_roundtrip(tmp_path):
    fake = _FakeS3()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        cli = _client(port)
        cli.create_bucket("b")
        data = os.urandom(11 * 1024 * 1024)      # 11MB → 5+5+1MB 三片
        src = str(tmp_path / "big.bin")
        with open(src, "wb") as f:
            f.write(data)
        res = cli.upload_file("b", "big/大文件.bin", src,
                              multipart_threshold=1, part_size=5 * 1024 * 1024)
        assert res["multipart"] is True
        assert res["size"] == len(data)
        assert res["sha256"] == hashlib.sha256(data).hexdigest()
        # 5MiB 分片 → 3 片
        assert res["parts"] == 3
        assert fake.buckets["b"]["big/大文件.bin"] == data
        assert fake.uploads == {}
    finally:
        srv.shutdown()


def test_part_size_is_clamped_to_s3_minimum(tmp_path):
    fake = _FakeS3()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        cli = _client(port)
        src = str(tmp_path / "s.bin")
        with open(src, "wb") as f:
            f.write(b"x" * (6 * 1024 * 1024))
        # 传入 1MB 分片：S3 规定非末片最小 5MiB，客户端必须自动抬到 5MiB
        res = cli.upload_file("b", "s.bin", src, multipart_threshold=1,
                              part_size=1 * 1024 * 1024)
        assert res["part_size"] >= 5 * 1024 * 1024
        assert res["parts"] == 2
        assert fake.buckets["b"]["s.bin"] == b"x" * (6 * 1024 * 1024)
    finally:
        srv.shutdown()


def test_small_object_stays_single_put(tmp_path):
    fake = _FakeS3()
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        cli = _client(port)
        src = str(tmp_path / "small.bin")
        with open(src, "wb") as f:
            f.write(b"abc")
        res = cli.upload_file("b", "small.bin", src)
        assert res["multipart"] is False
        assert fake.uploads == {}
        assert fake.buckets["b"]["small.bin"] == b"abc"
    finally:
        srv.shutdown()


def test_failed_part_aborts_upload(tmp_path):
    fake = _FakeS3()
    fake.fail_part = 2
    srv = _serve(fake)
    port = srv.server_address[1]
    try:
        cli = _client(port)
        src = str(tmp_path / "fail.bin")
        with open(src, "wb") as f:
            f.write(os.urandom(11 * 1024 * 1024))
        try:
            cli.upload_file("b", "fail.bin", src, multipart_threshold=1,
                            part_size=5 * 1024 * 1024)
            raise AssertionError("分片失败必须抛错，不能假装上传成功")
        except ObjectStoreError:
            pass
        # 失败路径必须 Abort，否则残留分片继续占空间/计费
        assert fake.aborted, "未调用 AbortMultipartUpload"
        assert fake.uploads == {}
        assert "fail.bin" not in fake.buckets.get("b", {})
    finally:
        srv.shutdown()


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
