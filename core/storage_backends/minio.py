# -*- coding: utf-8 -*-
"""
MinIO 存储后端（Tier 2 — 热数据层）。

使用 MinIO 官方 Python SDK（minio），兼容所有 S3 协议服务。
适用于高频访问的热备数据，提供快速读写能力。
支持分块上传（multipart）以处理大文件。
"""
import logging
import os
import time
import hashlib
from io import BytesIO

from .base import StorageBackend

# 延迟导入 minio（可选依赖）
_minio = None


def _get_minio():
    global _minio
    if _minio is None:
        try:
            import minio as _m
            _minio = _m
        except ImportError:
            raise RuntimeError(
                "MinIO 后端需要安装 minio SDK。请执行: pip install minio"
            )
    return _minio


_HANDSHAKE_MARKERS = ("ssl", "wrong_version_number", "max retries exceeded",
                      "certificate", "connection refused", "timed out",
                      "handshake", "eof occurred", "protocol")


def protocol_hint(endpoint: str, access_key: str, secret_key: str,
                  region: str, bucket: str, exc: Exception) -> str:
    """HTTPS 连不上时用 HTTP 探测一次，把结论直接告诉用户（不改配置）。

    内网自建 MinIO 绝大多数是 HTTP（9000 端口），而平台默认按 HTTPS 连，
    失败报错只有一句 ``Max retries exceeded``，用户无从判断是地址错、凭据错
    还是协议错——这是存储对接最高频的"配了连不上"。这里做一次只读探测：
    能连通就明确建议改 http://，连不通则如实说明两者都不可达。
    """
    try:
        text = str(exc or "").lower()
        if not any(m in text for m in _HANDSHAKE_MARKERS):
            return ""
        m = _get_minio()
        probe = m.Minio(endpoint, access_key=access_key, secret_key=secret_key,
                        secure=False, region=region or "us-east-1")
        try:
            probe.bucket_exists(bucket)
        except Exception as e2:  # noqa: BLE001
            return ("。HTTPS 与 HTTP 均未连通（HTTP 探测：%s）。"
                    "请核对地址/端口、访问密钥与防火墙。" % str(e2)[:100])
        return ("。检测到该端点在 **HTTP** 下可以连通：请把 Endpoint 写成 "
                "http://%s，或在「传输协议」里选择 HTTP 后重试。" % endpoint)
    except Exception:  # noqa: BLE001
        return ""


class MinIOStorageBackend(StorageBackend):
    """MinIO / S3 兼容对象存储（热数据层）。"""

    display_name = "MinIO 热存储"
    tier = 2

    def __init__(self, config: dict, logger: logging.Logger = None):
        super().__init__(config, logger)
        self.endpoint = config.get("endpoint", "").rstrip("/")
        self.access_key = config.get("access_key", "")
        self.secret_key = config.get("secret_key", "")
        self.bucket = config.get("bucket", "")
        self.region = config.get("region", "") or "us-east-1"
        self.prefix = (config.get("prefix") or "").strip("/")
        # 解析额外选项（兼容 dict 或 JSON 字符串两种存储形态）
        extra = config.get("extra_options")
        if isinstance(extra, str) and extra:
            try:
                import json
                extra = json.loads(extra)
            except Exception:
                extra = {}
        if not isinstance(extra, dict):
            extra = {}
        # 协议识别：endpoint 显式带 http:// 或 https:// 时按协议决定 secure；
        # 未带协议时以 extra_options.insecure 覆盖（默认 https）
        ep = self.endpoint.lower()
        self.secure = True
        if ep.startswith("http://"):
            self.secure = False
            self.endpoint = self.endpoint[7:]
        elif ep.startswith("https://"):
            self.secure = True
            self.endpoint = self.endpoint[8:]
        elif extra.get("insecure"):
            self.secure = False
        self._client = None

    def _get_client(self):
        """懒加载 MinIO 客户端（单例）。"""
        if self._client is None:
            m = _get_minio()
            extra_kwargs = {"region": self.region}
            if not self.secure:
                extra_kwargs["secure"] = False
            self._client = m.Minio(
                self.endpoint,
                access_key=self.access_key,
                secret_key=self.secret_key,
                **extra_kwargs,
            )
        return self._client

    def save_file(self, file_path: str, object_key: str = None,
                  dedup: bool = False, chunked: bool = False) -> bool:
        # 对象级去重：命中已存在 checksum 则跳过写入并记录引用
        if dedup and self._dedup_prepare(file_path):
            return True
        try:
            client = self._get_client()
            # 确保 bucket 存在
            if not client.bucket_exists(self.bucket):
                client.make_bucket(self.bucket)

            if object_key is None:
                from pathlib import Path
                object_key = Path(file_path).name

            full_key = f"{self.prefix}/{object_key}".lstrip("/") if self.prefix else object_key

            # 流式 + 分块断点续传 + 网络重试（详见 transfer 模块文档）：
            # 小文件单次 PUT；大文件 multipart，每块成功即落状态，中断后只补缺块。
            # 内存占用恒定为一块大小，与对象大小无关——视频/镜像等大对象可用。
            from .transfer import upload_file, RetryPolicy
            res = upload_file(
                client, self.bucket, full_key, file_path,
                part_size=(64 * 1024 * 1024 if chunked else None),
                retry=RetryPolicy(attempts=self._retry_attempts()),
                logger=self.logger,
            )
            self.logger.info(
                "[MinIO] 已上传: %s (%.1f MB, mode=%s, 本次传 %.1f MB, 复用 %s 块)",
                full_key, res["size"] / 1048576.0, res["mode"],
                res.get("bytes_sent", 0) / 1048576.0, res.get("parts_reused", 0),
            )
            return True
        except Exception as e:
            self.logger.error(
                "[MinIO] 上传失败（分块断点已保留，下次自动续传）: %s", e)
            return False

    def _retry_attempts(self) -> int:
        extra = self.config.get("extra_options")
        if isinstance(extra, str):
            try:
                import json
                extra = json.loads(extra)
            except Exception:
                extra = {}
        if not isinstance(extra, dict):
            extra = {}
        try:
            return max(1, min(int(extra.get("retry_attempts") or 5), 20))
        except (TypeError, ValueError):
            return 5

    def get_file(self, object_key: str, dest_path: str = None):
        try:
            client = self._get_client()
            full_key = f"{self.prefix}/{object_key}".lstrip("/") if self.prefix else object_key

            # 流式 + Range 断点续传 + 重试：内存恒定 8MB，与对象大小无关。
            # 旧实现 response.read() 整包进内存，10GB 视频恢复会直接 OOM。
            from .transfer import download_file, RetryPolicy
            if dest_path:
                download_file(client, self.bucket, full_key, dest_path,
                              retry=RetryPolicy(attempts=self._retry_attempts()),
                              logger=self.logger)
                return True
            # 无 dest_path 时保持旧契约返回 bytes（调用方明确要内存内容，
            # 大对象请一律传 dest_path 走流式，避免打爆内存）
            import tempfile
            tf = tempfile.NamedTemporaryFile(delete=False, suffix=".obj")
            tf.close()
            try:
                download_file(client, self.bucket, full_key, tf.name,
                              retry=RetryPolicy(attempts=self._retry_attempts()),
                              logger=self.logger)
                with open(tf.name, "rb") as f:
                    return f.read()
            finally:
                try:
                    os.unlink(tf.name)
                except OSError:
                    pass
        except Exception as e:
            self.logger.error("[MinIO] 下载失败（.part 残片保留，重试自动续传）: %s", e)
            return None

    def delete_file(self, object_key: str) -> bool:
        try:
            client = self._get_client()
            full_key = f"{self.prefix}/{object_key}".lstrip("/") if self.prefix else object_key
            client.remove_object(self.bucket, full_key)
            self.logger.info("[MinIO] 已删除: %s", full_key)
            return True
        except Exception as e:
            self.logger.error("[MinIO] 删除失败: %s", e)
            return False

    def test_connection(self) -> tuple:
        try:
            client = self._get_client()
            # 检查 bucket 是否存在或可创建
            if not client.bucket_exists(self.bucket):
                client.make_bucket(self.bucket)

            # 写入测试对象
            test_key = f"{self.prefix}/__conn_test__".lstrip("/") if self.prefix else "__conn_test__"
            test_data = f"storage_test_{int(time.time())}".encode()
            client.put_object(
                self.bucket, test_key,
                BytesIO(test_data), length=len(test_data),
            )
            client.remove_object(self.bucket, test_key)

            return True, f"MinIO 连接正常 (bucket={self.bucket}, endpoint={self.endpoint})"
        except Exception as e:
            hint = ""
            if self.secure:
                hint = protocol_hint(self.endpoint, self.access_key,
                                     self.secret_key, self.region,
                                     self.bucket, e)
            return False, f"MinIO 连接失败: {e}{hint}"

    def file_exists(self, object_key: str) -> bool:
        try:
            client = self._get_client()
            full_key = f"{self.prefix}/{object_key}".lstrip("/") if self.prefix else object_key
            client.stat_object(self.bucket, full_key)
            return True
        except Exception:
            return False

    def list_objects(self, prefix_filter: str = None) -> list:
        """列出 bucket 中指定前缀的对象。"""
        try:
            client = self._get_client()
            search_prefix = f"{self.prefix}/{prefix_filter}".lstrip("/") if prefix_filter else (self.prefix or None)
            objects = client.list_objects(self.bucket, prefix=search_prefix, recursive=True)
            return [
                {
                    "key": obj.object_name,
                    "size": obj.size,
                    "last_modified": obj.last_modified.isoformat() if obj.last_modified else None,
                    "etag": obj.etag,
                }
                for obj in objects
            ]
        except Exception as e:
            self.logger.error("[MinIO] 列举对象失败: %s", e)
            return []

    def get_bucket_usage(self) -> dict:
        """获取 bucket 总用量（遍历所有对象累加 size_bytes）。

        Returns:
            dict with keys: total_bytes, used_bytes, free_bytes, used_percent, object_count
            若获取失败返回 None。
        """
        try:
            client = self._get_client()
            total_bytes = 0
            object_count = 0
            objects = client.list_objects(self.bucket, prefix=self.prefix or None, recursive=True)
            for obj in objects:
                total_bytes += obj.size or 0
                object_count += 1
            # MinIO/S3 通常无固定 quota，free_bytes 无法精确获知
            # 这里仅返回已用量；used_percent 依赖外部设置的 total_capacity
            return {
                "used_bytes": total_bytes,
                "object_count": object_count,
                "total_bytes": 0,   # 未知，需从外部配置获取
                "free_bytes": 0,    # 未知
                "used_percent": 0,  # 无法计算，依赖外部
            }
        except Exception as e:
            self.logger.error("[MinIO] 获取 bucket 用量失败: %s", e)
            return None
