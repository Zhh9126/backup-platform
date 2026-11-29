# -*- coding: utf-8 -*-
"""产物格式的**魔数**探测与流式透明解压。

移植自 ZBackup Agent 的 ``internal/rawfmt``（Go：``IsZstdFile`` / ``EnsureRaw``）。

为什么需要（这是真问题，不是照抄）：
平台多处按**文件后缀**判断压缩方式（`.tar.gz` / `.tar.gz.zst` / `.gz`）。
一旦产物被改名、后缀丢失、或引擎换了压缩器，后缀判断就会走错分支：
  - 把 zstd 当 gzip 解 → `tarfile` 直接抛错（用户看到"备份损坏"）；
  - 或把没压缩的当压缩解 → 同样失败；
  - 更糟的是**静默跳过解压**，把压缩包原样交给用户当数据文件
    （此前 AI 组恢复就踩过 `.tar.gz.zst` 不解包的问题）。

正确做法与 Go 版一致：**读前 4~6 字节魔数**判断，再流式解压（内存恒定）。
"""
import bz2
import gzip
import logging
import lzma
import os
import shutil
import tempfile

logger = logging.getLogger(__name__)

# 魔数表（顺序有意义：越具体的放前面）
_MAGIC = (
    ("zstd", (b"\x28\xb5\x2f\xfd",)),          # Zstandard 帧
    ("gzip", (b"\x1f\x8b",)),                  # gzip
    ("bzip2", (b"BZh",)),                      # bzip2
    ("xz", (b"\xfd7zXZ\x00",)),                # xz
    ("tar", (b"ustar",)),                      # 裸 tar（偏移 257 处才是 ustar，单独处理）
    ("zip", (b"PK\x03\x04",)),
    ("7z", (b"7z\xbc\xaf\x27\x1c",)),
)

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def head_bytes(path: str, n: int = 512) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(n)
    except OSError:
        return b""


def detect(path: str) -> str:
    """按魔数判断压缩/归档格式：zstd / gzip / bzip2 / xz / tar / zip / 7z / plain / missing。"""
    if not path or not os.path.isfile(path):
        return "missing"
    h = head_bytes(path, 512)
    if not h:
        return "empty"
    for name, magics in _MAGIC:
        if name == "tar":
            continue
        for m in magics:
            if h.startswith(m):
                return name
    # tar：ustar 在偏移 257
    if len(h) >= 262 and h[257:262] == b"ustar":
        return "tar"
    return "plain"


def is_compressed(path: str) -> bool:
    return detect(path) in ("zstd", "gzip", "bzip2", "xz", "zip", "7z")


def looks_like_tar(path: str) -> bool:
    """是否为 tar（含被压缩的 tar，会先解一层再判断）。"""
    fmt = detect(path)
    if fmt == "tar":
        return True
    if fmt not in ("zstd", "gzip", "bzip2", "xz"):
        return False
    try:
        raw = ensure_raw(path)
    except Exception:  # noqa: BLE001 - 判断失败就不声称是 tar
        return False
    try:
        return detect(raw) == "tar"
    finally:
        cleanup_raw(path, raw)


def _zstd_module():
    try:
        import zstandard  # noqa: F401
        return zstandard
    except Exception:  # noqa: BLE001
        return None


def ensure_raw(path: str) -> str:
    """若是 zstd 则流式解压出明文副本并返回其路径；否则原样返回 ``path``。

    与 Go 版 ``EnsureRaw`` 一致：只在真的是 zstd 时动手，其他格式（gzip/xz/
    bzip2）交给 ``tarfile`` 的 ``r:*`` 自己处理，避免多解一层。
    """
    if detect(path) != "zstd":
        return path
    zstd = _zstd_module()
    if zstd is None:
        raise RuntimeError(
            "产物是 Zstandard 压缩，但平台缺少 zstandard 依赖；"
            "请安装（pip install zstandard）或手工解压后再恢复")
    out_path = os.path.join(os.path.dirname(path) or ".",
                            ".raw." + os.path.basename(path))
    try:
        with open(path, "rb") as src, open(out_path, "wb") as dst:
            zstd.ZstdDecompressor().copy_stream(src, dst)   # 流式，内存恒定
        logger.info("[rawfmt] zstd → raw：%s（%d 字节）",
                    os.path.basename(path), os.path.getsize(out_path))
        return out_path
    except Exception:
        try:
            os.unlink(out_path)
        except OSError:
            pass
        raise


def cleanup_raw(original: str, produced: str) -> None:
    """删除 ensure_raw 产生的临时文件（original == produced 时不动）。"""
    try:
        if produced and produced != original and os.path.isfile(produced):
            os.unlink(produced)
    except OSError:
        pass


def decompress_to(src: str, dst: str) -> str:
    """把（可能压缩的）``src`` 解压成明文 ``dst``；返回 ``dst``。"""
    fmt = detect(src)
    if fmt == "zstd":
        zstd = _zstd_module()
        if zstd is None:
            raise RuntimeError("缺少 zstandard 依赖，无法解压 zstd 产物")
        with open(src, "rb") as fi, open(dst, "wb") as fo:
            zstd.ZstdDecompressor().copy_stream(fi, fo)
    elif fmt == "gzip":
        with gzip.open(src, "rb") as fi, open(dst, "wb") as fo:
            shutil.copyfileobj(fi, fo, 8 * 1024 * 1024)
    elif fmt == "bzip2":
        with bz2.open(src, "rb") as fi, open(dst, "wb") as fo:
            shutil.copyfileobj(fi, fo, 8 * 1024 * 1024)
    elif fmt == "xz":
        with lzma.open(src, "rb") as fi, open(dst, "wb") as fo:
            shutil.copyfileobj(fi, fo, 8 * 1024 * 1024)
    elif fmt in ("tar", "plain", "zip", "7z"):
        shutil.copy2(src, dst)
    else:
        raise RuntimeError("无法识别的产物格式（%s）: %s" % (fmt, src))
    return dst


def extracted_suffix(path: str) -> str:
    """去掉已知压缩后缀后的名字（仅用于展示/临时文件命名，判断逻辑请用 detect）。"""
    name = os.path.basename(path or "")
    for suf in (".zst", ".gz", ".bz2", ".xz"):
        if name.lower().endswith(suf):
            return name[: -len(suf)]
    return name
