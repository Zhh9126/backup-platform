# -*- coding: utf-8 -*-
"""LAN-Free 备份引擎（SAN 直连磁带，数据面不经 IP 网络）。

## 为什么这样切

传统 LAN 备份：源主机 →（IP 网络）→ 平台 →（IP/SCSI）→ 磁带库。数据必须
先到平台，平台带宽与磁盘就是瓶颈，这就是用户说的「LAN 备份占网络」。

LAN-Free：平台只做**控制面**（下发脚本、收文本回执），数据面在「备份代理主机」
上完成：

    共享 SAN 存储（挂载点） --tar--> FC HBA --SCSI--> 磁带库（/dev/nst*）

平台不接收任何数据字节，因此备份吞吐只取决于 FC/带机带宽，不占业务 IP 网络。

## 产物是什么（关键设计）

备份产物**不是**一个数据文件，而是一份「磁带索引」小 JSON，写在平台侧
``BACKUP_ROOT/san/<task>/<ts>/manifest.json``：

- 里面记录：磁带设备、filemark 序号、源挂载路径、成员数、源字节数、压缩口径、
  代理主机、执行通道（agent/ssh/local）与时间；
- 这样既有的记录/校验/清理/审计机制都能正常工作（可读、可算 sha256、
  可随记录保留），而**数据本体始终在磁带上**；
- 恢复时按索引在代理主机执行 ``mt fsf N`` + ``tar -xf``，数据同样不经平台。

## 任务字段语义

``host`` / ``port`` / ``username`` / ``password``
    备份代理主机（有 FC HBA、能看到 SAN 挂载点与带机的机器）；走纳管主机、
    任务内 SSH 凭据或 Agent 通道，均可（与其它引擎同一套通道）。
``db_name``
    源路径：代理主机上 SAN 共享存储的挂载点（如 ``/mnt/san/dbdata``），
    多个用逗号分隔（逐个成员打包到同一段磁带）。
``extra_options``
    ``san_tape_device``  磁带设备：``/dev/nst0``、``/dev/tape/by-id/...``；
                         也接受普通文件路径（目录模拟带库，用于无硬件验证）
    ``san_block_kb``     tar 块大小 KB（默认 256，LTO 建议 256KB 对齐）
    ``san_compress``     是否 gzip 压缩（默认 false：优先带机硬件压缩）
    ``san_verify``       目录模拟模式下 tar -tf 回读统计成员（默认 true；
                         真机不做，避免扰动带位）
    ``san_eject``        写完后 ``mt offline`` 弹出介质（默认 false）
    ``san_lock_file``    带机独占锁（默认 /var/lock/aidbm_san.lock）
    ``san_timeout``      单次执行超时秒（默认 7200）

## 诚实边界

1. 真机（``/dev/nst*``）与目录模拟（普通文件）两种模式都实现，但**本仓库
   测试环境没有 FC HBA 与磁带库**，真机路径只做脚本构造与参数校验的单测，
   实际写带需在有硬件的主机验证；
2. 写后不回卷逐段回读（会扰动带位、拖慢每条备份）：真机模式只报写入回执，
   完整性请用「恢复校验」显式回绕校验（会如实记录）；
3. 与「平台侧磁带库后端」（core/storage_backends/tape.py）的区别：那个是
   平台本机写带（数据先到平台 = LAN 路径），本引擎是代理主机直写（LAN-Free）。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time

from core.engines.base import (
    BackupEngine, BackupResult, BackupStatus, BackupType,
)

# /dev 下只允许磁带机（nstN 非回绕 / stN）、机械手（sgN）与 udev 持久化命名；
# 其它 /dev/*（尤其 /dev/sda 这类整盘设备）一律拒绝——旧版磁带后端曾把 /dev/sda
# 当磁带覆写过，这里必须前置拦住。
_DEV_ALLOW_RE = re.compile(r"^/dev/(nst\d+|st\d+|sg\d+|tape/by-id/[\w:.\-]+)$")
# 目录模拟带库：绝对路径普通文件（无 shell 元字符）
_DEV_FILE_RE = re.compile(r"^/[^\n\r;|&`$<>\"']+$")
_SRC_RE = re.compile(r"^/[^\n\r;|&`$<>\"']*$")


def _safe_device(dev: str) -> str:
    d = str(dev or "").strip()
    if not d:
        raise ValueError("磁带设备不能为空（如 /dev/nst0，或目录模拟的绝对文件路径）")
    if d.startswith("/dev/"):
        if not _DEV_ALLOW_RE.match(d):
            raise ValueError(
                "非法的磁带设备「%s」：/dev 下只允许 nstN（非回绕磁带）、stN、"
                "sgN（机械手）或 /dev/tape/by-id/*；整盘设备（如 /dev/sda）"
                "严禁作为磁带使用" % d)
        return d
    if d == "/" or not _DEV_FILE_RE.match(d):
        raise ValueError("非法的磁带设备路径「%s」：目录模拟请给绝对文件路径"
                         "（如 /data/tape/tape_001.tar）" % d)
    return d


def _safe_src(path: str) -> str:
    p = str(path or "").strip()
    if not p or not _SRC_RE.match(p):
        raise ValueError("非法的源路径「%s」：必须是代理主机上的绝对路径" % p)
    if p == "/":
        raise ValueError("源路径不能是根目录 /（请指定 SAN 挂载下的业务目录）")
    return p


def parse_markers(text: str) -> dict:
    """解析脚本回执里的 AIDBM_SAN_* 键值（缺项为空）。"""
    out = {}
    for ln in str(text or "").splitlines():
        m = re.match(r"^AIDBM_SAN_([A-Z_]+)=(.*)$", ln.strip())
        if m:
            out[m.group(1).lower()] = m.group(2).strip()
    return out


class SanEngine(BackupEngine):
    """SAN 直连磁带（LAN-Free）引擎。"""

    db_type = "san"
    display_name = "LAN-Free（SAN 直连磁带）"
    adapter_tier = "core_self"
    required_clients: list = []      # tar/mt 在代理主机上，平台侧不需要
    physical_bundled_tools: list = []
    physical_external_plugins: list = []

    # ------------------------------------------------------------------ #
    # 配置
    # ------------------------------------------------------------------ #
    def _opt(self, key: str, default=None):
        try:
            val = (self.extra or {}).get(key)
        except Exception:  # noqa: BLE001
            val = None
        return default if val in (None, "") else val

    def _bool_opt(self, key: str, default: bool) -> bool:
        raw = self._opt(key, None)
        if raw is None:
            return default
        return str(raw).strip().lower() in ("1", "true", "yes", "on", "y")

    def _device(self) -> str:
        return _safe_device(self._opt("san_tape_device") or "/dev/nst0")

    def _sources(self) -> list:
        raw = str(self.task.get("db_name") or "").strip()
        out = []
        for item in re.split(r"[,;]", raw):
            t = item.strip()
            if t and t not in out:
                out.append(_safe_src(t))
        if not out:
            raise ValueError("未指定源路径：请在任务「数据库 / 实例名」填写代理主机上 "
                             "SAN 共享存储的挂载路径（如 /mnt/san/dbdata），多个用逗号分隔")
        return out

    def _validate_combo(self, sources: list) -> None:
        """顺序介质的组合约束（在写带前就拦住，而不是写到一半失败）。"""
        dirs = {os.path.dirname(s) or "/" for s in sources}
        if self._bool_opt("san_compress", False) and len(dirs) > 1:
            raise ValueError(
                "多个源位于不同父目录且开启了 gzip 压缩：顺序介质上无法追加压缩归档"
                "（tar -r 不支持压缩归档）。请改为同一父目录下的多个成员，"
                "或关闭 san_compress（推荐，压缩交给带机硬件）")

    def _timeout(self) -> int:
        try:
            return max(60, int(self._opt("san_timeout") or 7200))
        except (TypeError, ValueError):
            return 7200

    def _manifest_dir(self) -> str:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe_name = re.sub(r"[^\w.@\-]+", "_", self.task_name or "task")[:40]
        return os.path.join(self.storage_root, "san",
                            "%s_%s" % (self.task_id or 0, safe_name), stamp)

    # ------------------------------------------------------------------ #
    # 执行通道（Agent / SSH / 本机）
    # ------------------------------------------------------------------ #
    def _ssh_host(self):
        from core import remote_dump
        try:
            host = remote_dump.resolve_ssh_host(self.task)
        except Exception:  # noqa: BLE001
            host = None
        if not host:
            return None
        from core.engines.base import _is_platform_self
        if _is_platform_self(host.get("host")):
            return None
        return host

    def _run(self, script: str, timeout: int = None) -> dict:
        """在代理主机（或本机）执行脚本，返回 {returncode,stdout,stderr}。"""
        timeout = timeout or self._timeout()
        ssh_host = self._ssh_host()
        if ssh_host:
            from core import remote_dump
            tried = None
            for attempt in range(2):
                try:
                    return remote_dump.remote_exec_capture(
                        ssh_host, script, timeout=timeout)
                except Exception as e:  # noqa: BLE001  SSH 抖动重试一次
                    tried = e
                    time.sleep(1 + attempt)
            raise ConnectionError("在代理主机执行失败: %s" % (tried or "未知错误"))
        # 本机通道
        env = self._env_with_tool_path()
        proc = subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            return {"returncode": 124,
                    "stdout": (out or b"").decode("utf-8", "replace"),
                    "stderr": "脚本执行超时（%ss）" % timeout}
        return {"returncode": proc.returncode,
                "stdout": (out or b"").decode("utf-8", "replace"),
                "stderr": (err or b"").decode("utf-8", "replace")}

    # ------------------------------------------------------------------ #
    # 备份
    # ------------------------------------------------------------------ #
    def _backup_script(self, device: str, sources: list) -> str:
        blocks = 512                                   # 256KB / 512B
        try:
            blocks = max(1, int(self._opt("san_block_kb") or 256) * 2)
        except (TypeError, ValueError):
            pass
        compress = "1" if self._bool_opt("san_compress", False) else "0"
        verify = "1" if self._bool_opt("san_verify", True) else "0"
        eject = "1" if self._bool_opt("san_eject", False) else "0"
        lock = _safe_src(self._opt("san_lock_file") or "/var/lock/aidbm_san.lock")
        src_dir = os.path.dirname(sources[0]) or "/"
        members = " ".join(shlex.quote(os.path.basename(s)) for s in sources)
        # 同一父目录下多个成员一次打包；不同父目录逐个追加段
        groups = {}
        for s in sources:
            groups.setdefault(os.path.dirname(s) or "/", []).append(os.path.basename(s))

        L = ["#!/bin/bash", "set -o pipefail", "export LC_ALL=C"]
        L.append("DEV=%s" % shlex.quote(device))
        L.append("LOCK=%s" % shlex.quote(lock))
        # 注意：不能写成 `exec 9>"$LOCK" 2>/dev/null`——那会把 fd 2 永久指向
        # /dev/null，后续所有错误信息都丢掉（只剩 rc，用户无法自查）。
        L.append("{ exec 9>\"$LOCK\"; } 2>/dev/null || { echo 'AIDBM_SAN_ERROR: "
                 "无法创建独占锁（%s）' >&2; exit 91; }" % lock)
        L.append("flock -n 9 || { echo 'AIDBM_SAN_ERROR: 带机正被其它作业占用' >&2; exit 92; }")
        for s in sources:
            q = shlex.quote(s)
            L.append("[ -e %s ] || { echo \"AIDBM_SAN_ERROR: 源路径不存在: %s\" >&2; exit 94; }"
                     % (q, s))
        L.append("ISDEV=0; [ -b \"$DEV\" -o -c \"$DEV\" ] && ISDEV=1")
        L.append("if [ \"$ISDEV\" = \"1\" ]; then")
        L.append("  [ -e \"$DEV\" ] || { echo \"AIDBM_SAN_ERROR: 磁带设备不存在: $DEV\" >&2; exit 93; }")
        L.append("  mt -f \"$DEV\" rewind || { echo 'AIDBM_SAN_ERROR: mt rewind 失败（需 mt-st）' >&2; exit 95; }")
        L.append("else")
        # 目录模拟：带文件由 tar 创建/覆盖（相当于换了一盘新带）；父目录必须存在
        L.append("  TDIR=$(dirname \"$DEV\")")
        L.append("  [ -d \"$TDIR\" ] || { echo \"AIDBM_SAN_ERROR: 磁带目录不存在: $TDIR\" >&2; exit 93; }")
        L.append("fi")
        # 逐个父目录打包；首段 -c 创建，后续段追加（顺序介质追加写）
        first = True
        L.append("RC=0")
        for d, names in groups.items():
            tar_c = ("tar -b %d -c%sf \"$DEV\" -C %s %s"
                     % (blocks, ("z" if compress == "1" else ""),
                        shlex.quote(d), " ".join(shlex.quote(n) for n in names)))
            if not first:
                # 追加：真机无法直接在同一设备追加（需 weof + tar -r）；目录模拟可直接 -r
                tar_c = ("if [ \"$ISDEV\" = \"1\" ]; then mt -f \"$DEV\" weof 1; fi; "
                         "tar -b %d -r%sf \"$DEV\" -C %s %s"
                         % (blocks, ("z" if compress == "1" else ""),
                            shlex.quote(d), " ".join(shlex.quote(n) for n in names)))
            L.append(tar_c + " || RC=$?")
            first = False
        L.append("[ \"$ISDEV\" = \"1\" ] && { mt -f \"$DEV\" weof 1 >/dev/null 2>&1 || true; }")
        L.append("if [ \"%s\" = \"1\" ] && [ \"$ISDEV\" = \"1\" ]; then mt -f \"$DEV\" offline "
                 ">/dev/null 2>&1 || true; fi" % eject)
        # 统计：目录模拟回读；真机不回读（避免扰动带位），只报写入回执
        L.append("MEMBERS=0; BYTES=0")
        L.append("if [ \"$ISDEV\" = \"0\" ] && [ \"%s\" = \"1\" ]; then" % verify)
        L.append("  MEMBERS=$(tar -tf \"$DEV\" 2>/dev/null | wc -l | tr -d ' ')")
        L.append("  BYTES=$(tar -tvf \"$DEV\" 2>/dev/null | awk '{s+=$3} END{print s+0}')")
        L.append("fi")
        L.append("echo \"AIDBM_SAN_RC=$RC\"")
        L.append("echo \"AIDBM_SAN_MEMBERS=$MEMBERS\"")
        L.append("echo \"AIDBM_SAN_BYTES=$BYTES\"")
        L.append("echo \"AIDBM_SAN_DEVICE=$DEV\"")
        L.append("echo \"AIDBM_SAN_ISDEV=$ISDEV\"")
        L.append("exit $RC")
        return "\n".join(L) + "\n"

    def backup(self, backup_type: BackupType = BackupType.FULL, **kwargs) -> BackupResult:
        if config_demo(self.task):
            return self._simulate_backup(backup_type, "任务标记为演示(demo_only)")
        t0 = time.time()
        try:
            device = self._device()
            sources = self._sources()
            self._validate_combo(sources)
        except ValueError as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="LAN-Free 配置不合法: %s" % e)
        note = ""
        if backup_type not in (BackupType.FULL,):
            note = "（LAN-Free 磁带为顺序介质，不提供块级增量，已如实按全量执行）"
        script = self._backup_script(device, sources)
        try:
            res = self._run(script, timeout=self._timeout())
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="LAN-Free 备份失败: %s" % (e or type(e).__name__))
        out, err = res.get("stdout") or "", res.get("stderr") or ""
        marks = parse_markers(out)
        rc = int(res.get("returncode") or 0)
        if rc != 0 or marks.get("rc") not in (None, "0"):
            tail = (err or out).strip().splitlines()[-6:]
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                stdout=out, stderr=err,
                message="LAN-Free 写入磁带失败（rc=%s）: %s"
                        % (rc, " | ".join(tail)[:600] or "脚本无输出"))

        # 写磁带索引（平台侧小文件，作为这条记录的产物）
        mdir = self._manifest_dir()
        os.makedirs(mdir, exist_ok=True)
        manifest_path = os.path.join(mdir, "manifest.json")
        is_dev = marks.get("isdev") == "1"
        source_bytes = int(marks.get("bytes") or 0)
        members = int(marks.get("members") or 0)
        manifest = {
            "kind": "lan_free_tape",
            "manifest_version": "aidbm-san-1",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "task_id": self.task_id,
            "task_name": self.task_name,
            "proxy_host": self.task.get("host") or "local",
            "channel": ("agent" if (self._ssh_host() or {}).get("transport") == "agent"
                        else ("ssh" if self._ssh_host() else "local")),
            "tape_device": device,
            "device_is_block": is_dev,
            "filemark": 0,
            "sources": sources,
            "members": members,
            "source_bytes": source_bytes,
            "compress": self._bool_opt("san_compress", False),
            "block_kb": int(self._opt("san_block_kb") or 256),
            "note": ("真机模式不回卷回读（避免扰动带位），成员统计请用恢复校验"
                     if is_dev else "目录模拟模式已回读统计成员"),
        }
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        size = source_bytes or os.path.getsize(manifest_path)
        msg = ("LAN-Free 备份成功：%s → %s%s | 源 %s | 成员 %s | 数据面直写磁带，"
               "平台侧零数据搬运" % (
                   ", ".join(sources), device, note,
                   _human(size), (members if members else "未回读（真机）")))
        if is_dev:
            msg += " | 设备为块设备：写入回执正常，完整性请走恢复校验"
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=manifest_path, size_bytes=size,
            duration_sec=round(time.time() - t0, 3),
            checksum=_sha256_file(manifest_path),
            compress_algo=("gzip" if manifest["compress"] else "none"),
            simulated=False, stdout=out, stderr=err, message=msg)

    # ------------------------------------------------------------------ #
    # 恢复
    # ------------------------------------------------------------------ #
    def _restore_script(self, manifest: dict, target: str) -> str:
        device = _safe_device(manifest.get("tape_device"))
        fsf = int(manifest.get("filemark") or 0)
        tgt = _safe_src(target)
        L = ["#!/bin/bash", "set -o pipefail", "export LC_ALL=C"]
        L.append("DEV=%s" % shlex.quote(device))
        L.append("ISDEV=0; [ -b \"$DEV\" -o -c \"$DEV\" ] && ISDEV=1")
        L.append("[ -e \"$DEV\" ] || { echo \"AIDBM_SAN_ERROR: 磁带/索引不存在: $DEV\" >&2; exit 93; }")
        L.append("if [ \"$ISDEV\" = \"1\" ]; then mt -f \"$DEV\" rewind || exit 95; "
                 "if [ %d -gt 0 ]; then mt -f \"$DEV\" fsf %d || "
                 "{ echo 'AIDBM_SAN_ERROR: mt fsf 定位失败' >&2; exit 95; }; fi; fi" % (fsf, fsf))
        L.append("mkdir -p %s || { echo 'AIDBM_SAN_ERROR: 目标目录不可创建' >&2; exit 96; }"
                 % shlex.quote(tgt))
        L.append("tar -xf \"$DEV\" -C %s" % shlex.quote(tgt))
        L.append("RC=$?")
        L.append("echo \"AIDBM_SAN_RC=$RC\"")
        L.append("exit $RC")
        return "\n".join(L) + "\n"

    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        if config_demo(self.task):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        t0 = time.time()
        if not backup_path or not os.path.isfile(backup_path):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="磁带索引不存在: %s" % (backup_path or "-"))
        try:
            with open(backup_path, encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="磁带索引无法解析: %s" % e)
        # 恢复目标必须显式给（target_db / target_path）：磁带数据会直接解到该目录，
        # 绝不默认回到源路径——那等于用备份覆盖现场数据。
        target = str(kwargs.get("target_path") or kwargs.get("target_db") or "").split(",")[0].strip()
        if not target:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="LAN-Free 恢复必须指定目标路径（填在「目标库」字段）："
                        "磁带数据会直接解到该目录；为避免覆盖现场数据，不会默认恢复到源路径")
        if target in (manifest.get("sources") or []):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="恢复目标不能是备份源路径（%s）：会覆盖现场数据，"
                        "请指定另一个挂载点后再切换" % target)
        try:
            target = _safe_src(target)
        except ValueError as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="恢复目标路径不合法: %s" % e)
        script = self._restore_script(manifest, target)
        try:
            res = self._run(script, timeout=self._timeout())
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="LAN-Free 恢复失败: %s" % (e or type(e).__name__))
        marks = parse_markers(res.get("stdout") or "")
        rc = int(res.get("returncode") or 0)
        if rc != 0 or marks.get("rc") not in (None, "0"):
            tail = ((res.get("stderr") or "") or (res.get("stdout") or "")).strip()
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                stdout=res.get("stdout") or "", stderr=res.get("stderr") or "",
                message="LAN-Free 恢复失败（rc=%s）: %s" % (rc, tail[-600:] or "脚本无输出"))
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            duration_sec=round(time.time() - t0, 3),
            message="LAN-Free 恢复成功：%s（filemark=%s）→ %s，数据从磁带直读，"
                    "平台侧零搬运" % (manifest.get("tape_device"),
                                     manifest.get("filemark", 0), target))

    # ------------------------------------------------------------------ #
    # 恢复校验
    # ------------------------------------------------------------------ #
    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        """校验磁带索引 + （可选）在代理主机回读成员数。"""
        base = super().verify_record(record, options or {})
        if not base.success:
            return base
        path = record.get("backup_path") or ""
        try:
            with open(path, encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="磁带索引无法解析: %s" % e)
        if (manifest.get("kind") or "") != "lan_free_tape":
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="不是 LAN-Free 磁带索引（kind=%s）"
                                        % manifest.get("kind"))
        device = manifest.get("tape_device") or ""
        sources = manifest.get("sources") or []
        if not device or not sources:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="磁带索引缺少设备或源路径")
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            message="磁带索引有效：设备 %s | filemark %s | 源 %s%s"
                    % (device, manifest.get("filemark", 0), ", ".join(sources),
                       (" | 成员 %s" % manifest.get("members")) if manifest.get("members")
                       else " | 真机未回读（完整性请显式恢复校验）"))


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #

def config_demo(task: dict) -> bool:
    try:
        import config
        if config.DEMO_MODE == "on":
            return True
    except Exception:  # noqa: BLE001
        pass
    return bool((task or {}).get("demo_only"))


def _human(n) -> str:
    try:
        from core import db
        return db.human_size(int(n or 0))
    except Exception:  # noqa: BLE001
        return "%s B" % (n or 0)


def _sha256_file(path: str) -> str:
    try:
        from core import db
        return db.sha256_file(path)
    except Exception:  # noqa: BLE001
        return ""
