# -*- coding: utf-8 -*-
"""Azure Blob Storage 客户端（SharedKey 签名，仅标准库）。

为什么单独实现而不是塞进 S3 客户端：
Azure Blob 与 S3 的 REST 语义不同——鉴权是 **SharedKey**
（HMAC-SHA256 over 规范化头 + 规范化资源），列举是 ``?restype=container&comp=list``
XML，写入必须带 ``x-ms-blob-type``。硬塞进 SigV4 分支只会得到
"能连上但每个请求都 403"的假象，因此这里独立实现，并在 provider 列表里
单列 ``azure``。

对外方法面与 :class:`core.objectstore.client.ObjectStoreClient` **保持一致**
（对象存储引擎按 duck-typing 调用）：

    test_connection / list_buckets / bucket_exists / create_bucket
    iter_objects / iter_object_versions / head_object
    download_to_file（Range 断点续传 + on_chunk 回调）
    upload_file（单次 Put Blob，流式发送）/ delete_object / close

凭据映射（与任务字段复用一致）：
    username = **存储账户名**（account name）
    password = **账户密钥**（account key）
    host     = 端点，可留空（留空按 ``<account>.blob.core.windows.net`` 推导）

诚实边界：
  * 单次 ``Put Blob`` 上限 5000 MiB（API 2019-12-12+），超过需分块上传
    （未实现，会明确报错而不是静默截断）；
  * 版本/快照列举走 ``include=versions``，老版本服务（或 Azurite 部分版本）
    不支持时会**如实失败**并提示关闭版本捕获，不伪装成"没有历史版本"；
  * 本机无 Azure 账号，未做真机验证；测试用进程内 Azurite 语义 mock 校验
    签名串、XML 解析、Range 续传与上传/下载往返。
"""
from __future__ import annotations

import base64
import email.utils
import hashlib
import hmac
import http.client
import os
import re
import socket
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Callable, Iterator, Optional

from .client import ObjectStoreError

try:
    import ssl
except ImportError:      # pragma: no cover
    ssl = None

__all__ = ["AzureBlobClient"]

_CHUNK = 8 << 20
_RETRY_STATUS = {408, 429, 500, 502, 503, 504}
_API_VERSION = "2021-08-06"
_MAX_SINGLE_PUT = 5000 * 1024 * 1024
#: Block Blob 分块：默认 64 MiB 以上走分块、每块 16 MiB
#: （Azure 单块上限 4000 MiB，单 Blob 最长 50000 块）
_BLOCK_THRESHOLD = 64 << 20
_BLOCK_SIZE = 16 << 20
_BLOCK_MIN = 1 << 20
_BLOCK_MAX = 4000 << 20


def _local(tag: str) -> str:
    return tag.split("}")[-1] if "}" in tag else tag


def _child(el, name: str):
    for c in list(el):
        if _local(c.tag) == name:
            return c
    return None


def _child_text(el, name: str, default: str = "") -> str:
    c = _child(el, name)
    return (c.text or "").strip() if c is not None else default


def _parse_error(body: bytes) -> tuple[str, str]:
    try:
        root = ET.fromstring(body)
        return _child_text(root, "Code", ""), _child_text(root, "Message", "")
    except Exception:
        return "", body[:300].decode("utf-8", "ignore")


def _http_date() -> str:
    return email.utils.formatdate(time.time(), usegmt=True)


class AzureBlobClient:
    """Azure Blob 最小可用客户端（SharedKey 鉴权，零第三方依赖）。"""

    def __init__(self, account: str, account_key: str, endpoint: str = "",
                 secure: bool = True, verify_ssl: bool = False,
                 addressing: str = "auto", timeout: int = 60, retries: int = 3,
                 provider: str = "azure"):
        self.account = (account or "").strip()
        self.account_key = (account_key or "").strip()
        ep = (endpoint or "").strip()
        if "://" in ep:
            parsed = urllib.parse.urlparse(ep)
            secure = parsed.scheme == "https"
            ep = parsed.netloc or parsed.path
        ep = ep.rstrip("/")
        if not ep and self.account:
            ep = "%s.blob.core.windows.net" % self.account
        self.endpoint = ep
        self.secure = bool(secure)
        self.verify_ssl = bool(verify_ssl)
        self.addressing = (addressing or "auto").lower()
        self.timeout = int(timeout or 60)
        self.retries = max(0, int(retries or 0))
        self.provider = provider
        self.api_version = _API_VERSION
        #: 供上层显示/排障（与 S3 客户端保持同名属性）
        self.region = ""

    # ------------------------------------------------------------------ 基础
    def _path_style(self) -> bool:
        """IP/本地端点（Azurite）用 path 风格 ``/account/container/blob``。"""
        if self.addressing == "path":
            return True
        if self.addressing == "virtual":
            return False
        host = self.endpoint.split(":")[0]
        if host in ("localhost", "127.0.0.1"):
            return True
        if host.startswith("[") or host.replace(".", "").isdigit():
            return True
        # 端点里没写账户前缀（自定义域名/网关）时也走 path 风格
        if self.account and not host.startswith(self.account + "."):
            return True
        return False

    def _host_and_path(self, container: Optional[str], key: str = "") -> tuple:
        key_part = "/" + key.lstrip("/") if key else ""
        if not container:
            p = "/%s" % self.account if self._path_style() and self.account else "/"
            return self.endpoint, p
        if self._path_style():
            return self.endpoint, "/%s/%s%s" % (self.account, container, key_part)
        host = self.endpoint
        if self.account and not host.startswith(self.account + "."):
            host = "%s.%s" % (self.account, host)
        return host, "/%s%s" % (container, key_part)

    def _sign(self, method: str, path: str, headers: dict, query: dict) -> str:
        """按 Azure SharedKey 规范计算 Authorization 值。"""
        hl = {k.lower(): ("" if v is None else str(v))
              for k, v in headers.items()}
        ms_headers = {k: v for k, v in hl.items() if k.startswith("x-ms-")}
        canon_headers = "".join(
            "%s:%s\n" % (k, ms_headers[k].strip()) for k in sorted(ms_headers))
        # 规范化资源：/account/path + 逐行 "查询参数名:值"（升序，同名多值排序）
        canon_res = "/" + self.account + path
        pairs = []
        for k, v in (query or {}).items():
            vals = v if isinstance(v, (list, tuple)) else [v]
            for one in vals:
                pairs.append((str(k).lower(), "" if one is None else str(one)))
        for k, v in sorted(pairs):
            canon_res += "\n%s:%s" % (k, v)
        content_length = hl.get("content-length", "")
        if content_length in ("0",):
            content_length = ""
        string_to_sign = "\n".join([
            method.upper(),
            hl.get("content-encoding", ""),
            hl.get("content-language", ""),
            content_length,
            hl.get("content-md5", ""),
            hl.get("content-type", ""),
            "",                                   # Date（用 x-ms-date 时留空）
            hl.get("if-modified-since", ""),
            hl.get("if-match", ""),
            hl.get("if-none-match", ""),
            hl.get("if-unmodified-since", ""),
            hl.get("range", ""),
        ]) + "\n" + canon_headers + canon_res
        try:
            key = base64.b64decode(self.account_key)
        except Exception:
            key = (self.account_key or "").encode("utf-8")
        digest = hmac.new(key, string_to_sign.encode("utf-8"),
                          hashlib.sha256).digest()
        return "SharedKey %s:%s" % (self.account,
                                    base64.b64encode(digest).decode())

    def _conn(self):
        if self.secure:
            ctx = ssl.create_default_context()
            if not self.verify_ssl:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            return http.client.HTTPSConnection(self.endpoint,
                                               timeout=self.timeout, context=ctx)
        return http.client.HTTPConnection(self.endpoint, timeout=self.timeout)

    @staticmethod
    def _quote_path(path: str) -> str:
        return "/".join(urllib.parse.quote(seg, safe="")
                        for seg in path.split("/"))

    def _request(self, method: str, container: Optional[str], key: str = "",
                 query: dict | None = None, headers: dict | None = None,
                 body: bytes | None = None,
                 body_sender: Optional[Callable] = None,
                 content_length: Optional[int] = None,
                 timeout: int | None = None):
        """发一次签名请求，返回未读取的 HTTPResponse（调用方负责关闭）。"""
        host, path = self._host_and_path(container, key)
        query = {k: v for k, v in (query or {}).items() if v is not None}
        hdrs = {k.lower(): v for k, v in (headers or {}).items()}
        hdrs["x-ms-date"] = _http_date()
        hdrs["x-ms-version"] = self.api_version
        if body is not None:
            hdrs["content-length"] = str(len(body))
            hdrs.setdefault("content-type", "application/octet-stream")
        elif body_sender is not None:
            hdrs["content-length"] = str(int(content_length or 0))
        if not self.account or not self.account_key:
            raise ObjectStoreError(
                "Azure Blob 缺少凭据：用户名填存储账户名、密码填账户密钥")
        hdrs["authorization"] = self._sign(method, path, hdrs, query)

        url = self._quote_path(path)
        if query:
            url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
        last_err = None
        for attempt in range(self.retries + 1):
            conn = None
            old = None
            try:
                if timeout is not None:
                    old, self.timeout = self.timeout, int(timeout)
                conn = self._conn()
                conn.putrequest(method.upper(), url, skip_host=True,
                                skip_accept_encoding=True)
                conn.putheader("Host", host)
                for k, v in hdrs.items():
                    if v is None:
                        continue
                    conn.putheader(k, str(v))
                conn.endheaders()
                if body:
                    conn.send(body)
                elif body_sender:
                    body_sender(conn)
                resp = conn.getresponse()
                if resp.status in _RETRY_STATUS and attempt < self.retries:
                    resp.read()
                    conn.close()
                    time.sleep(min(2 ** attempt, 8))
                    continue
                return resp, conn
            except (socket.timeout, TimeoutError, ConnectionError,
                    http.client.HTTPException, OSError) as e:
                last_err = e
                try:
                    if conn:
                        conn.close()
                except Exception:
                    pass
                if attempt >= self.retries:
                    break
                time.sleep(min(2 ** attempt, 8))
            finally:
                if old is not None:
                    self.timeout = old
        raise ObjectStoreError(
            "Azure Blob 请求失败（%s %s）: %s"
            % (method.upper(), self.endpoint, str(last_err)[:300]),
            detail=str(last_err or "")[:500])

    # ------------------------------------------------------------------ 桶
    def list_buckets(self) -> list:
        resp, conn = self._request("GET", None, "", query={"comp": "list"})
        try:
            body = resp.read()
            self._raise_if_error(resp, body)
            root = ET.fromstring(body)
            out = []
            containers = _child(root, "Containers")
            for c in list(containers if containers is not None else []):
                if _local(c.tag) != "Container":
                    continue
                out.append({"name": _child_text(c, "Name"),
                            "created_at": _child_text(c, "Last-Modified")})
            return out
        finally:
            conn.close()

    def bucket_exists(self, container: str) -> bool:
        try:
            resp, conn = self._request("HEAD", container, "",
                                       query={"restype": "container"})
            try:
                return 200 <= resp.status < 400
            finally:
                conn.close()
        except ObjectStoreError:
            return False

    def create_bucket(self, container: str) -> bool:
        resp, conn = self._request("PUT", container, "",
                                   query={"restype": "container"})
        try:
            body = resp.read()
            if resp.status == 409:
                return True      # ContainerAlreadyExists → 幂等成功
            self._raise_if_error(resp, body)
            return True
        finally:
            conn.close()

    # ------------------------------------------------------------------ 列举
    def iter_objects(self, container: str, prefix: str = "",
                     max_keys: int = 1000) -> Iterator[dict]:
        marker = ""
        while True:
            query = {"restype": "container", "comp": "list", "prefix": prefix,
                     "maxresults": str(max_keys)}
            if marker:
                query["marker"] = marker
            resp, conn = self._request("GET", container, "", query=query)
            try:
                body = resp.read()
                self._raise_if_error(resp, body)
                root = ET.fromstring(body)
            finally:
                conn.close()
            blobs = _child(root, "Blobs")
            for b in list(blobs if blobs is not None else []):
                if _local(b.tag) != "Blob":
                    continue
                yield self._blob_meta(b)
            marker = _child_text(root, "NextMarker")
            if not marker:
                return

    def iter_object_versions(self, container: str, prefix: str = "",
                             max_keys: int = 1000) -> Iterator[dict]:
        """列举历史版本/快照（``include=versions``）。

        服务不支持时会抛 ``ObjectStoreError``（含可执行提示），
        **不静默返回空清单**——那会让用户以为"没有历史版本"。
        """
        marker = ""
        while True:
            query = {"restype": "container", "comp": "list", "prefix": prefix,
                     "maxresults": str(max_keys), "include": "versions"}
            if marker:
                query["marker"] = marker
            resp, conn = self._request("GET", container, "", query=query)
            try:
                body = resp.read()
                if resp.status >= 400:
                    code, msg = _parse_error(body)
                    raise ObjectStoreError(
                        "该存储不支持列举 Blob 版本（HTTP %s %s: %s）。"
                        "处置：关闭任务的「包含历史版本」选项，"
                        "或在账户侧启用 Blob 版本控制后再试。"
                        % (resp.status, code, (msg or "")[:200]),
                        status=resp.status, code=code, detail=msg)
                root = ET.fromstring(body)
            finally:
                conn.close()
            blobs = _child(root, "Blobs")
            for b in list(blobs if blobs is not None else []):
                kind = _local(b.tag)
                if kind not in ("Version", "Snapshot", "Blob"):
                    continue
                item = self._blob_meta(b)
                if kind in ("Version", "Snapshot"):
                    item["version_id"] = _child_text(b, "VersionId") or \
                        _child_text(b, "Snapshot")
                    item["is_latest"] = _child_text(b, "IsCurrentVersion").lower() == "true"
                else:
                    item["version_id"] = ""
                    item["is_latest"] = True
                yield item
            marker = _child_text(root, "NextMarker")
            if not marker:
                return

    @staticmethod
    def _blob_meta(el) -> dict:
        props = _child(el, "Properties")
        size = _child_text(props, "Content-Length") if props is not None else "0"
        return {
            "key": _child_text(el, "Name"),
            "size": int(size or 0),
            "etag": _child_text(props, "Etag").strip('"') if props is not None else "",
            "last_modified": (_child_text(props, "Last-Modified")
                              if props is not None else ""),
            "storage_class": (_child_text(props, "AccessTier")
                              if props is not None else ""),
            "version_id": "",
            "is_latest": True,
            "delete_marker": False,
        }

    # ------------------------------------------------------------------ 读写
    def head_object(self, container: str, key: str, version_id: str = "") -> dict:
        query = {"versionid": version_id} if version_id else None
        resp, conn = self._request("HEAD", container, key, query=query)
        try:
            if resp.status >= 400:
                if resp.status == 404:
                    raise ObjectStoreError("对象不存在: %s" % key, status=404,
                                           code="BlobNotFound")
                raise ObjectStoreError("HEAD %s 失败（HTTP %s）"
                                       % (key, resp.status), status=resp.status)
            return {
                "size": int(resp.getheader("content-length") or 0),
                "etag": (resp.getheader("etag") or "").strip('"'),
                "last_modified": resp.getheader("last-modified") or "",
                "content_type": resp.getheader("content-type") or "",
                "storage_class": resp.getheader("x-ms-access-tier") or "",
                "blob_type": resp.getheader("x-ms-blob-type") or "",
            }
        finally:
            conn.close()

    def get_bytes(self, container: str, key: str, version_id: str = "") -> bytes:
        query = {"versionid": version_id} if version_id else None
        resp, conn = self._request("GET", container, key, query=query)
        try:
            body = resp.read()
            self._raise_if_error(resp, body)
            return body
        finally:
            conn.close()

    def download_to_file(self, container: str, key: str, dest: str,
                         version_id: str = "", resume: bool = False,
                         expected_size: int | None = None,
                         max_retries: int = 3, on_chunk=None) -> int:
        """流式下载到文件（内存与对象大小解耦），返回落盘总字节数。"""
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        query = {"versionid": version_id} if version_id else None
        part = dest + ".aidbm_part"
        attempts = max(0, int(max_retries)) if resume else 0
        for attempt in range(attempts + 1):
            offset = os.path.getsize(part) if (resume and os.path.isfile(part)) else 0
            if expected_size is not None and offset > int(expected_size):
                try:
                    os.remove(part)
                except OSError:
                    pass
                offset = 0
            if not resume:
                offset = 0
            headers = {"range": "bytes=%d-" % offset} if offset else None
            conn = None
            try:
                resp, conn = self._request("GET", container, key, query=query,
                                           headers=headers)
                if resp.status >= 400:
                    body = resp.read()
                    raise self._make_error(resp, body)
                append = False
                if offset:
                    if resp.status == 206:
                        cr = resp.getheader("content-range") or ""
                        m = re.match(r"\s*bytes\s+(\d+)\s*-\s*(\d+)", cr)
                        if not m or int(m.group(1)) != offset:
                            resp.read()
                            conn.close()
                            conn = None
                            try:
                                os.remove(part)
                            except OSError:
                                pass
                            continue
                        append = True
                    elif resp.status == 200:
                        offset = 0
                total = offset
                target = part if resume else dest
                with open(target, "ab" if append else "wb") as f:
                    while True:
                        chunk = resp.read(_CHUNK)
                        if not chunk:
                            break
                        f.write(chunk)
                        total += len(chunk)
                        if on_chunk:
                            on_chunk(total)
                total = os.path.getsize(target)
                if expected_size is not None and total != int(expected_size):
                    raise ObjectStoreError(
                        "下载后大小不一致（期望 %s / 实际 %d）"
                        % (expected_size, total))
                if resume:
                    os.replace(part, dest)
                return total
            except (socket.timeout, TimeoutError, ConnectionError,
                    http.client.HTTPException, OSError) as e:
                if attempt >= attempts:
                    kept = os.path.getsize(part) if os.path.isfile(part) else 0
                    raise ObjectStoreError(
                        "Azure Blob 下载中断（已保留断点 %d 字节）: %s"
                        % (kept, str(e)[:200]))
                time.sleep(min(2 ** attempt, 8))
            finally:
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
        raise ObjectStoreError("Azure Blob 下载失败：重试次数已耗尽")

    def upload_file(self, container: str, key: str, src: str,
                    content_type: str = "", metadata: dict | None = None,
                    storage_class: str = "",
                    block_threshold: int | None = None,
                    block_size: int | None = None,
                    multipart_threshold: int | None = None,
                    part_size: int | None = None) -> dict:
        """上传对象：小文件单次 Put Blob，大文件走 **Block Blob 分块**。

        Azure 单次 ``Put Blob`` 上限 5000 MiB（API 2019-12-12+），备份产物
        动辄几十 GB——因此 ≥64 MiB 自动改用 ``Put Block`` + ``Put Block List``
        （未提交的分块由服务端 7 天后自动回收，失败无需显式 abort）。
        """
        size = os.path.getsize(src)
        # 兼容引擎侧通用的 multipart_threshold / part_size 命名（S3 客户端同名）
        if block_threshold is None:
            block_threshold = multipart_threshold
        if block_size is None:
            block_size = part_size
        thr = int(block_threshold or _BLOCK_THRESHOLD)
        bsz = max(_BLOCK_MIN, min(int(block_size or _BLOCK_SIZE), _BLOCK_MAX))
        if size >= thr:
            return self.upload_file_blocks(container, key, src,
                                           content_type=content_type,
                                           metadata=metadata,
                                           storage_class=storage_class,
                                           block_size=bsz)
        sha = self.sha256_file(src)
        hdrs = {"x-ms-blob-type": "BlockBlob",
                "content-type": content_type or "application/octet-stream"}
        if storage_class:
            hdrs["x-ms-access-tier"] = storage_class
        for k, v in (metadata or {}).items():
            hdrs["x-ms-meta-" + str(k).lower()] = str(v)

        def sender(conn):
            with open(src, "rb") as f:
                while True:
                    chunk = f.read(_CHUNK)
                    if not chunk:
                        break
                    conn.send(chunk)

        resp, conn = self._request("PUT", container, key, headers=hdrs,
                                   body_sender=sender, content_length=size,
                                   timeout=max(self.timeout, 120))
        try:
            body = resp.read()
            self._raise_if_error(resp, body)
            return {"size": size,
                    "etag": (resp.getheader("etag") or "").strip('"'),
                    "sha256": sha, "multipart": False}
        finally:
            conn.close()

    def upload_file_blocks(self, container: str, key: str, src: str,
                           content_type: str = "", metadata: dict | None = None,
                           storage_class: str = "",
                           block_size: int = _BLOCK_SIZE) -> dict:
        """Block Blob 分块上传（Put Block × N + Put Block List）。"""
        size = os.path.getsize(src)
        block_size = max(_BLOCK_MIN, min(int(block_size), _BLOCK_MAX))
        # Block ID 必须等长（Azure 按长度排序校验），base64 后固定 20 字符
        ids, sha = [], hashlib.sha256()
        sent = 0
        with open(src, "rb") as f:
            idx = 0
            while True:
                chunk = f.read(block_size)
                if not chunk:
                    break
                idx += 1
                sha.update(chunk)
                bid = base64.b64encode(("aidbm-%08d" % idx).encode()).decode()
                resp, conn = self._request(
                    "PUT", container, key,
                    query={"comp": "block", "blockid": bid},
                    body=chunk, content_length=len(chunk), timeout=None)
                try:
                    body = resp.read()
                    self._raise_if_error(resp, body)
                finally:
                    conn.close()
                ids.append(bid)
                sent += len(chunk)
        if sent != size:
            raise ObjectStoreError(
                "Azure 分块上传字节数不一致（读 %d / 文件 %d）" % (sent, size))
        xml = ("<?xml version=\"1.0\" encoding=\"utf-8\"?>"
               "<BlockList>" + "".join("<Latest>%s</Latest>" % b for b in ids)
               + "</BlockList>").encode("utf-8")
        hdrs = {"content-type": content_type or "application/octet-stream"}
        if storage_class:
            hdrs["x-ms-access-tier"] = storage_class
        for k, v in (metadata or {}).items():
            hdrs["x-ms-meta-" + str(k).lower()] = str(v)
        resp, conn = self._request(
            "PUT", container, key, query={"comp": "blocklist"},
            headers=hdrs, body=xml, content_length=len(xml), timeout=None)
        try:
            body = resp.read()
            self._raise_if_error(resp, body)
            return {"size": size,
                    "etag": (resp.getheader("etag") or "").strip('"'),
                    "sha256": sha.hexdigest(), "multipart": True,
                    "parts": len(ids), "part_size": block_size}
        finally:
            conn.close()

    def delete_object(self, container: str, key: str, version_id: str = "") -> None:
        query = {"versionid": version_id} if version_id else None
        resp, conn = self._request("DELETE", container, key, query=query,
                                   headers={"x-ms-delete-snapshots": "include"})
        try:
            body = resp.read()
            if resp.status == 404:
                return          # 已不存在按幂等成功（与 S3 DELETE 语义一致）
            self._raise_if_error(resp, body)
        finally:
            conn.close()

    # ------------------------------------------------------------------ 其它
    def test_connection(self) -> tuple[bool, str]:
        try:
            buckets = self.list_buckets()
        except ObjectStoreError as e:
            return False, self._human_error(e)
        return True, "连接正常（Azure 容器 %d 个）" % len(buckets)

    @staticmethod
    def sha256_file(path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(_CHUNK)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()

    def close(self) -> None:
        """与 S3 客户端保持同名（本实现按请求建连，无需持有连接池）。"""

    @staticmethod
    def _make_error(resp, body: bytes) -> ObjectStoreError:
        code, msg = _parse_error(body)
        text = msg or body[:300].decode("utf-8", "ignore")
        return ObjectStoreError("HTTP %s %s: %s" % (resp.status, code, text),
                                status=resp.status, code=code, detail=text)

    def _raise_if_error(self, resp, body: bytes) -> None:
        if resp.status >= 400:
            raise self._make_error(resp, body)

    @staticmethod
    def _human_error(e: ObjectStoreError) -> str:
        hint = {
            "AuthenticationFailed": ("签名/密钥不匹配：用户名为存储账户名、"
                                     "密码为账户密钥（不是 SAS）"),
            "InvalidAuthenticationInfo": "认证头格式异常：请核对账户名与密钥",
            "ContainerNotFound": "容器不存在",
            "AuthorizationPermissionMismatch": "密钥权限不足（需 Blob 读写）",
        }.get(e.code, "")
        return e.args[0] + ("　" + hint if hint else "")
