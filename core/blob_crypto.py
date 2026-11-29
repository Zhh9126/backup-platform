# -*- coding: utf-8 -*-
"""备份数据加密存放（块级 AES-GCM）。

对标鼎甲「备份数据支持加密传输、加密存放」：

- **传输加密**：平台所有远端通道都是 SSH（`paramiko`/agent 隧道），已具备；
- **加密存放**（本轮）：重删块存储（`chunk_store` 的 `blobs/`）与 CDC 块
  （`.dedup_store/`）支持**落盘即密文**。开启后：
  - 直接 `cat` blob 看到的是密文（运维/运维外包无法顺手拷走数据）；
  - 篡改单字节 → 恢复时 AES-GCM 校验失败（`InvalidTag`），不会静默返回脏数据；
  - 密钥存系统配置（`backup_enc_key`，base64 32 字节），首次自动生成。

设计取舍：
- 按**块**加密而不是整包加密：块是 content-addressed，逐块加密能保留
  「同块复用」的重删优势（整包加密会让任何微小变化都变成新包）；
- 用 AES-GCM 而非 CBC：自带完整性校验，能发现篡改/位翻转；
- 密文头 `AIDBMENC1` + 12 字节 nonce，便于**识别与向后兼容**（老明文块照常读）。
"""
import base64
import logging
import os

from core import crypto, db

logger = logging.getLogger(__name__)

MAGIC = b"AIDBMENC1"
CFG_KEY = "backup_enc_key"
CFG_ENABLED = "backup_encrypt_enabled"


def enabled() -> bool:
    """是否开启「加密存放」（系统设置 backup_encrypt_enabled=1）。"""
    try:
        return str(db.get_system_config(CFG_ENABLED) or "0").strip() in (
            "1", "true", "yes", "on")
    except Exception:  # noqa: BLE001
        return False


def get_key(create: bool = True) -> bytes:
    """取（或生成）数据加密密钥。"""
    raw = ""
    try:
        raw = str(db.get_system_config(CFG_KEY) or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    if raw:
        try:
            return base64.b64decode(raw)
        except Exception:  # noqa: BLE001
            logger.warning("[blob_crypto] 密钥格式异常，将重新生成")
    if not create:
        return b""
    key = os.urandom(32)
    try:
        db.set_system_config(CFG_KEY, base64.b64encode(key).decode("ascii"))
    except Exception as e:  # noqa: BLE001
        logger.warning("[blob_crypto] 密钥保存失败（仅本次生效）: %s", e)
    return key


def is_encrypted(blob: bytes) -> bool:
    return bool(blob) and blob.startswith(MAGIC)


def encrypt_blob(data: bytes, key: bytes = None) -> bytes:
    """加密一个块：MAGIC + 信封(JSON: nonce/ciphertext b64)。"""
    if not data:
        return data
    k = key or get_key()
    env = crypto.encrypt_bytes(k, data, aad=MAGIC)   # {"enc":1,"n":..,"ct":..}
    import json
    return MAGIC + json.dumps(env, separators=(",", ":")).encode("utf-8")


def decrypt_blob(blob: bytes, key: bytes = None) -> bytes:
    """解密；``InvalidTag`` 会向上抛（篡改必须暴露，不能吞）。"""
    if not is_encrypted(blob):
        return blob                      # 明文块（老数据/未开启时）原样返回
    import json
    env = json.loads(blob[len(MAGIC):].decode("utf-8"))
    keys = []
    if key:
        keys = [key]
    else:
        cur = get_key(create=False)
        if cur:
            keys.append(cur)
        # 双钥过渡：轮换后未重加密的旧块要用旧钥解；轮换中断也不至于读不出
        try:
            prev_b64 = str(db.get_system_config(CFG_KEY_OLD) or "").strip()
            if prev_b64:
                keys.append(base64.b64decode(prev_b64))
        except Exception:  # noqa: BLE001
            pass
    if not keys:
        raise RuntimeError("块是密文，但平台缺少解密密钥（backup_enc_key 丢失）")
    last = None
    for k in keys:
        try:
            return crypto.decrypt_bytes(k, env, aad=MAGIC)  # AAD 必须与加密一致
        except Exception as e:  # noqa: BLE001 - 换下一把钥
            last = e
    raise last if last else RuntimeError("解密失败")


def encrypt_file_inplace(path: str, key: bytes = None) -> dict:
    """把一个已落盘的文件改成密文（用于产物级加密）。"""
    with open(path, "rb") as f:
        raw = f.read()
    if is_encrypted(raw):
        return {"ok": True, "skipped": True, "bytes": len(raw)}
    enc = encrypt_blob(raw, key)
    tmp = path + ".enc.tmp"
    with open(tmp, "wb") as f:
        f.write(enc)
    os.replace(tmp, path)
    return {"ok": True, "skipped": False, "raw_bytes": len(raw),
            "enc_bytes": len(enc)}


def status() -> dict:
    """加密状态（供界面展示，不泄露密钥内容）。"""
    key = get_key(create=False)
    return {"supported": crypto.has_aes(), "enabled": enabled(),
            "key_present": bool(key), "key_len": len(key),
            "magic": MAGIC.decode("ascii")}


# --------------------------------------------------------------------------
# 密钥轮换（2026-11-29）
# --------------------------------------------------------------------------
CFG_KEY_OLD = "backup_enc_key_prev"


def rotate_key(store_root: str = "", dry_run: bool = False,
               progress=None) -> dict:
    """轮换数据加密密钥：逐块「旧钥解 → 新钥加 → 原子替换」。

    为什么需要：密钥一旦泄露，光换配置没用——**旧密文仍是旧钥能解的**。
    必须把存量块重加密。这也解释了为什么轮换代价高（content-addressed 块
    全部要重写），所以默认带 ``dry_run`` 先报规模。

    轮换期间双钥可读：旧钥存 `backup_enc_key_prev`，解密失败时回退旧钥，
    保证轮换中断也能读回已处理与未处理的块。
    """
    import time as _t
    from core import chunk_store

    root = store_root or ""
    base = os.path.join(chunk_store._root(root), "blobs")
    if not os.path.isdir(base):
        return {"ok": False, "message": "块存储目录不存在：%s" % base,
                "rotated": 0}
    old_key = get_key(create=False)
    if not old_key:
        return {"ok": False, "message": "当前没有加密密钥，无需轮换",
                "rotated": 0}
    files = []
    for r, _d, fs in os.walk(base):
        for f in fs:
            if f.endswith(".tmp"):
                continue
            files.append(os.path.join(r, f))
    total = len(files)
    enc_n = 0
    for p in files:
        try:
            with open(p, "rb") as f:
                if is_encrypted(f.read(16)):
                    enc_n += 1
        except OSError:
            pass
    if dry_run:
        return {"ok": True, "dry_run": True, "blocks": total,
                "encrypted_blocks": enc_n,
                "message": ("将轮换 %d 个块（其中 %d 个已是密文）；"
                            "明文块保持原样（未开启加密时写入的）"
                            % (total, enc_n))}
    new_key = os.urandom(32)
    started = _t.time()
    rotated = failed = skipped = 0
    for p in files:
        try:
            with open(p, "rb") as f:
                raw = f.read()
        except OSError:
            failed += 1
            continue
        if not is_encrypted(raw):
            skipped += 1           # 明文块不动（开启加密前后混存是允许的）
            continue
        try:
            plain = decrypt_blob(raw, old_key)
            blob = encrypt_blob(plain, new_key)
            tmp = p + ".rot.tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, p)
            rotated += 1
            if progress:
                try:
                    progress(rotated, total)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001 - 单块失败不应中断整轮
            logger.warning("[blob_crypto] 轮换失败 %s: %s", os.path.basename(p),
                           str(e)[:120])
            failed += 1
    # 双钥过渡：新钥生效，旧钥留作回退读
    try:
        db.set_system_config(CFG_KEY_OLD,
                             db.get_system_config(CFG_KEY) or "")
        db.set_system_config(CFG_KEY, base64.b64encode(new_key).decode("ascii"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "rotated": rotated, "failed": failed,
                "message": "块已重加密但密钥保存失败（危险）: %s" % str(e)[:200]}
    return {"ok": failed == 0, "rotated": rotated, "failed": failed,
            "skipped_plain": skipped, "blocks": total,
            "duration_sec": round(_t.time() - started, 2),
            "message": ("密钥轮换完成：重加密 %d 块，明文跳过 %d，失败 %d，"
                        "耗时 %.1fs；旧钥已保留为回退（如需彻底废弃请调用 "
                        "purge_old_key）"
                        % (rotated, skipped, failed, _t.time() - started))}


def purge_old_key() -> dict:
    """彻底废弃旧钥（轮换确认无误后调用，之后旧密文再也解不开）。"""
    try:
        prev = db.get_system_config(CFG_KEY_OLD) or ""
        db.set_system_config(CFG_KEY_OLD, "")
        return {"ok": True, "had_prev": bool(prev),
                "message": "旧钥已清除" if prev else "没有旧钥可清除"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": str(e)[:200]}
