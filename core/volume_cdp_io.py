# -*- coding: utf-8 -*-
"""IO 级 CDP（dm-thin 快照 + `thin_delta` 块差异）—— 秒级 RPO。

## 为什么要这一层

原「卷级持续保护」每周期**整卷读一遍**再比内容块（CDC 差分），RPO = 周期
（最小 5s），且每次捕获都有整卷 IO。真正的 IO 级 CDP 要在写路径上拦一份日志，
工程上有两条路：

1. 自研内核过滤驱动（minifilter / dm 模块）——需要内核头文件、签名、与发行版
   绑定，无法在此环境「实现并验证」；
2. **用内核自带 device-mapper target 组合出等价能力**——这正是本模块：

   * 受保护卷放在 **dm-thin** 池上；
   * 每个周期 `lvcreate -s` 建一个 thin 快照（**元数据操作，毫秒级**，
     不做数据拷贝），快照时刻即一致恢复点 → RPO 可到 1 秒；
   * 两次快照之间到底哪些块变了，由 `thin_delta --snap1 A --snap2 B <pool>`
     精确给出（dm-thin 的元数据里本来就记录每个块属于哪个快照）；
   * 只 `dd` 读这些变化块入库，恢复 = 基线 + 顺序回放增量块。

   与「内核 IO 拦截」相比：拦截式能拿到**写顺序**（可做到 IO 级、可回放到
   任意单次写），本方案粒度是 **dm-thin chunk（默认 64KiB）**、时延是
   **快照周期（可到 1s）**。这是内核能力边界内能做到的最强形态，页面按此
   如实标注（不再以"零安装冲突"为由拒绝）。

## 前置条件（页面/接口都会显式校验并给出可执行提示）

* 受保护主机需安装 **Agent**（或纳管 SSH），且平台侧以 **root** 执行
  `lvcreate` / `thin_delta`（这两条命令走受保护主机的 LVM 工具，不装任何
  自研驱动）；
* 受保护卷必须是 **thin LV**（`segtype=thin`），且其池有可用空间；
* `thin_delta` 属于 `thin-provisioning-tools`（RHEL/CentOS 包名
  `device-mapper-persistent-data`），DP 环境需预装。

## 数据布局（store_root = BACKUP_ROOT/cdpstore/<vid>/）

    base_<seq>.raw            基线（首点整卷，或由调用方指定的基线快照）
    d<seq>.blocks             增量块文件：连续若干条 [8字节块号 + chunk 数据]
    points 台账（在主模块表里，kind/seq 见 volume_cdp_io_points）

恢复 = `base.raw` 顺序 `pwrite` 每个增量块，最后可直接 `losetup -f` 挂载。
"""
from __future__ import annotations

import logging
import os
import shlex
import struct
import time
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_CHUNK = 65536          # dm-thin 默认 chunk 64KiB（recover 时以实测为准）
MIN_INTERVAL = 1               # IO 模式最小周期 1 秒
SNAP_PREFIX = "aidbm_cdp"


def _ensure_table() -> None:
    """IO 模式的点台账（与主模块的 CDC 点表分开，语义不同）。"""
    import core.db as db
    db.execute("""CREATE TABLE IF NOT EXISTS volume_cdp_io_points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        volume_id INTEGER NOT NULL,
        seq INTEGER DEFAULT 0,
        kind TEXT DEFAULT 'delta',
        file TEXT,
        snap_lv TEXT,
        thin_id INTEGER DEFAULT 0,
        blocks INTEGER DEFAULT 0,
        bytes INTEGER DEFAULT 0,
        source_size INTEGER DEFAULT 0,
        chunk_bytes INTEGER DEFAULT 65536,
        captured_at TEXT,
        elapsed_sec REAL,
        message TEXT
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_vcdp_io_vol "
               "ON volume_cdp_io_points(volume_id, id)")
    # 2026-11-29：thin_delta 需要 thin_id（数字），旧表补齐该列
    try:
        db.execute("ALTER TABLE volume_cdp_io_points ADD COLUMN thin_id "
                   "INTEGER DEFAULT 0")
    except Exception:      # noqa: BLE001 - 列已存在
        pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def parse_delta_xml(text: str) -> List[Tuple[int, int]]:
    """解析 ``thin_delta`` 的输出，返回合并后的变化块区间 ``[(begin, end)]``。

    真实输出是 XML（不是行列）：

        <superblock ...>
          <diff left="3" right="4">
            <different begin="16" length="1"/>
          </diff>
        </superblock>

    两种格式都容错：也接受旧版「begin end changed」的纯文本行。
    """
    import re as _re

    ranges: List[Tuple[int, int]] = []
    for m in _re.finditer(r'<different\s+begin="(\d+)"\s+length="(\d+)"',
                          text or ""):
        b, ln = int(m.group(1)), int(m.group(2))
        if ln > 0:
            ranges.append((b, b + ln))
    if not ranges:      # 兼容旧版文本格式
        for line in (text or "").splitlines():
            f = line.split()
            if len(f) >= 3 and f[2].lower() in ("changed", "different", "diff"):
                try:
                    b, e = int(f[0]), int(f[1])
                except (TypeError, ValueError):
                    continue
                if e > b:
                    ranges.append((b, e))
    ranges.sort()
    merged: List[Tuple[int, int]] = []
    for b, e in ranges:
        if merged and b <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((b, e))
    return merged


# --------------------------------------------------------------------------- 探测
def probe_thin(host: str, path: str) -> dict:
    """探测卷是否具备 IO 级 CDP 条件（只读）。

    返回 ``{ok, mode, vg, lv, pool, chunk_kb, free_mb, size_bytes, reason}``。
    """
    from core.volume_cdp import _remote_run, _get_ssh_client_like
    client, close = _get_ssh_client_like(host)
    out = {"host": host or "(平台本机)", "path": path, "ok": False,
           "mode": "", "vg": "", "lv": "", "pool": "", "chunk_kb": 0,
           "free_mb": 0, "size_bytes": 0, "reason": ""}
    try:
        q = shlex.quote(path)
        real = path
        rc, so, _e = _remote_run(client, "readlink -f %s 2>/dev/null" % q, 30)
        if (so or "").strip():
            real = (so or "").strip()
        rc, so, _e = _remote_run(
            client, "dmsetup info -c --noheadings -o name %s 2>/dev/null | head -1"
                    % shlex.quote(real), 30)
        dm = (so or "").strip()
        if not dm:
            # 分情况给可执行处置：裸块设备可以现场建 thin 池；镜像文件不行。
            # （现场反馈："IO 级 CDP 不可用：该路径不是 device-mapper 设备"看不出下一步做什么）
            _rc, _kind, _e = _remote_run(
                client, "if test -b %s; then echo block; "
                        "elif test -f %s; then echo file; else echo other; fi"
                        % (shlex.quote(real), shlex.quote(real)), 30)
            kind = (_kind or "").strip()
            if kind == "block":
                out["reason"] = (
                    "%s 是裸块设备（没有 LVM/device-mapper 层），IO 级 CDP 需要 thin LV。"
                    "处置（在受保护主机上执行，会新建卷、不动原盘）："
                    "① pvcreate %s && vgcreate cdpvg %s；"
                    "② lvcreate -L <池大小> -T cdpvg/cdppool && "
                    "lvcreate -V <卷大小> -T cdpvg/cdppool -n cdplv；"
                    "③ 改用 /dev/cdpvg/cdplv 重新登记；"
                    "若不想改存储结构，请改用「快速方式（周期快照/快照差）」"
                    % (real, real, real))
            elif kind == "file":
                out["reason"] = (
                    "镜像文件 %s 不支持 IO 级模式（内核 device-mapper 无法对文件做块级跟踪）。"
                    "处置：把镜像文件放到 LVM thin LV 上并按块设备登记，"
                    "或改用「快速方式（周期快照/快照差）」" % real)
            else:
                out["reason"] = ("该路径不是 device-mapper 设备，且不是块设备/镜像文件：%s"
                                 % real)
            return out
        # 不用 lvs 的 dm_name 字段（部分 lvm2 版本不支持该字段，整条命令会直接
        # 空输出）。改为取全部 LV 后，按 LVM 的命名规则 <vg>-<lv>（名字里的 "-"
        # 转义为 "--"）自己拼出 dm 名来匹配。
        rc, so, _e = _remote_run(
            client, "lvs --noheadings --nosuffix -o vg_name,lv_name,segtype,"
                    "pool_lv,chunk_size --units b 2>/dev/null", 30)
        rows = [ln.split() for ln in (so or "").splitlines() if ln.split()]
        target = None
        for f in rows:
            if len(f) < 3:
                continue
            # dm 名 = <vg>-<lv>；只有 vg/lv 名本身含 "-" 时才转义成 "--"
            plain = "%s-%s" % (f[0], f[1])
            if dm in (plain, plain.replace("-", "--")):
                target = f
                break
        if target is None:
            out["reason"] = ("无法解析 LVM 信息（dm 名 %s 未匹配到任何 LV）" % dm)
            return out
        out["vg"], out["lv"], segtype = target[0], target[1], target[2]
        if "thin" not in segtype.lower():
            out["reason"] = ("卷 %s/%s 的 segtype=%s，IO 级模式要求 thin LV"
                             "（`lvcreate -V <size> -T <vg>/<pool> -n <lv>`）"
                             % (out["vg"], out["lv"], segtype))
            return out
        pool = target[3] if len(target) > 3 and target[3] != "-" else ""
        chunk = 0
        try:
            chunk = int(float((target[4] if len(target) > 4 else "0")
                              .replace("B", "")))
        except (TypeError, ValueError):
            chunk = 0
        if not chunk and pool:
            for f in rows:
                if len(f) > 4 and f[0] == out["vg"] and f[1] == pool:
                    try:
                        chunk = int(float((f[4] or "0").replace("B", "")))
                    except (TypeError, ValueError):
                        chunk = 0
                    break
        out["pool"] = pool
        out["chunk_kb"] = int((chunk or DEFAULT_CHUNK) / 1024)
        rc, so4, _e = _remote_run(
            client, "blockdev --getsize64 %s 2>/dev/null" % shlex.quote(real), 30)
        try:
            out["size_bytes"] = int((so4 or "0").strip() or 0)
        except (TypeError, ValueError):
            out["size_bytes"] = 0
        rc, so5, _e = _remote_run(
            client, "which thin_delta 2>/dev/null; "
                    "vgs --noheadings -o vg_free --units m %s 2>/dev/null | head -1"
                    % shlex.quote(out["vg"]), 30)
        txt = (so5 or "").strip().splitlines()
        has_delta = any("thin_delta" in ln for ln in txt)
        free_mb = 0
        for ln in txt:
            ln = ln.strip().replace("<", "")
            if ln and not ln.startswith("/"):
                try:
                    free_mb = int(float(ln.replace("m", "")))
                except (TypeError, ValueError):
                    pass
        out["free_mb"] = free_mb
        if not has_delta:
            out["reason"] = ("受保护主机缺少 thin_delta（安装 "
                             "device-mapper-persistent-data / thin-provisioning-tools）")
            return out
        if not out["pool"]:
            out["reason"] = "无法确定 thin pool（lv 的 pool_lv 为空）"
            return out
        out.update({"ok": True, "mode": "io_thin",
                    "reason": ("thin 池 %s，chunk %dKiB → 快照周期即 RPO（可到 1s），"
                               "仅传变化块" % (out["pool"], out["chunk_kb"]))})
        return out
    finally:
        close()


# --------------------------------------------------------------------------- 快照
def _snap_name(vid: int, seq: int) -> str:
    return "%s_%d_%06d" % (SNAP_PREFIX, int(vid), int(seq))


def create_snapshot(host: str, vg: str, lv: str, vid: int, seq: int) -> Tuple[str, str]:
    """创建 thin 快照（毫秒级），返回 ``(快照 LV 全名, 错误)``。"""
    from core.volume_cdp import _remote_run, _get_ssh_client_like
    client, close = _get_ssh_client_like(host)
    name = _snap_name(vid, seq)
    try:
        # -kn：不跳过激活（旧内核行为差异兜底）；thin 快照不占数据空间
        cmd = ("lvcreate -s -n %s -kn %s/%s 2>&1"
               % (shlex.quote(name), shlex.quote(vg), shlex.quote(lv)))
        rc, so, se = _remote_run(client, cmd, timeout=120)
        if rc != 0:
            # 部分版本 -kn 不被接受，回退到不带该参数
            cmd2 = ("lvcreate -s -n %s %s/%s 2>&1"
                    % (shlex.quote(name), shlex.quote(vg), shlex.quote(lv)))
            rc2, so2, se2 = _remote_run(client, cmd2, timeout=120)
            if rc2 != 0:
                return "", ((se2 or so2 or se or so or "").strip()[:200]
                            or "lvcreate 失败")
            name_ok = name
        else:
            name_ok = name
        return "%s/%s" % (vg, name_ok), ""
    finally:
        close()


def drop_snapshot(host: str, vg: str, lv_name: str) -> None:
    from core.volume_cdp import _remote_run, _get_ssh_client_like
    client, close = _get_ssh_client_like(host)
    try:
        _remote_run(client, "lvremove -f %s >/dev/null 2>&1"
                    % shlex.quote("%s/%s" % (vg, lv_name)), timeout=120)
    finally:
        close()


def list_snapshots(host: str, vid: int) -> List[str]:
    """列出本模块创建的快照 LV 名（不含 VG 前缀）。"""
    from core.volume_cdp import _remote_run, _get_ssh_client_like
    client, close = _get_ssh_client_like(host)
    try:
        rc, so, _e = _remote_run(
            client, "lvs --noheadings -o lv_name 2>/dev/null | "
                    "grep -E '^%s_%d_' | head -200" % (SNAP_PREFIX, int(vid)), 60)
        return [ln.strip() for ln in (so or "").splitlines() if ln.strip()]
    finally:
        close()


def thin_id(host: str, vg: str, lv_name: str) -> int:
    """取 thin LV/快照在池内的 device id（thin_delta 需要数字 id）。"""
    from core.volume_cdp import _remote_run, _get_ssh_client_like
    client, close = _get_ssh_client_like(host)
    try:
        rc, so, _e = _remote_run(
            client, "lvs --noheadings --nosuffix -o thin_id %s/%s 2>/dev/null "
                    "| head -1" % (shlex.quote(vg), shlex.quote(lv_name)), 30)
        txt = (so or "").strip()
        return int(txt) if txt.isdigit() else 0
    except (TypeError, ValueError):
        return 0
    finally:
        close()


def _pool_dm(host: str, vg: str, pool: str) -> Tuple[str, str]:
    """返回 ``(tpool_dm, tmeta_path)``；找不到时给出空串。"""
    from core.volume_cdp import _remote_run, _get_ssh_client_like
    client, close = _get_ssh_client_like(host)
    try:
        rc, so, _e = _remote_run(client, "dmsetup ls 2>/dev/null", 30)
        tpool = tmeta = ""
        for ln in (so or "").splitlines():
            name = ln.split()[0] if ln.strip() else ""
            if name == "%s-%s-tpool" % (vg, pool):
                tpool = name
            elif name == "%s-%s_tmeta" % (vg, pool):
                tmeta = "/dev/mapper/" + name
        return tpool, tmeta
    finally:
        close()


def delta_ranges(host: str, vg: str, pool: str, id_prev: int,
                 id_cur: int) -> Tuple[List[Tuple[int, int]], str]:
    """求两个 thin 快照间的变化块区间 ``[(begin, end)]``（块号，含首不含尾）。

    先 reserve_metadata_snap（否则 thin_delta 拒绝在 live metadata 上运行），
    解析 XML 的 ``<different begin= length=/>``，最后释放元数据快照。
    """
    import re as _re

    from core.volume_cdp import _remote_run, _get_ssh_client_like

    if not id_prev or not id_cur:
        return [], "缺少 thin_id（无法比较快照）"
    tpool, tmeta = _pool_dm(host, vg, pool)
    if not tpool or not tmeta:
        return [], ("找不到 thin 池的 dm 设备（%s-%s-tpool / _tmeta）"
                    % (vg, pool))
    client, close = _get_ssh_client_like(host)
    try:
        _remote_run(client, "dmsetup message %s 0 reserve_metadata_snap"
                    % shlex.quote(tpool), 60)
        cmd = ("thin_delta -m --snap1 %d --snap2 %d %s 2>&1"
               % (int(id_prev), int(id_cur), shlex.quote(tmeta)))
        rc, so, se = _remote_run(client, cmd, timeout=900)
        txt = (so or "") + (se or "")
        if rc != 0 and "<different" not in txt and "no changes" not in txt.lower():
            _remote_run(client, "dmsetup message %s 0 release_metadata_snap"
                        % shlex.quote(tpool), 60)
            return [], txt.strip()[:200] or "thin_delta 失败"
        merged = parse_delta_xml(so or "")
        _remote_run(client, "dmsetup message %s 0 release_metadata_snap"
                    % shlex.quote(tpool), 60)
        return merged, ""
    finally:
        close()


def read_blocks(host: str, dev: str, chunk: int, ranges: List[Tuple[int, int]],
                out_path: str) -> Tuple[int, int]:
    """把变化块读出来写成增量文件，返回 ``(块数, 字节数)``。

    每条记录：8 字节大端块号 + chunk 字节数据（末块不足 chunk 时按实际长度，
    由恢复端按块号 pwrite，长度取记录实际长度）。
    """
    from core.volume_cdp import _get_ssh_client_like
    client, close = _get_ssh_client_like(host)
    blocks = nbytes = 0
    try:
        with open(out_path, "wb") as f:
            for b, e in ranges:
                skip = b
                cnt = e - b
                cmd = ("dd if=%s bs=%d skip=%d count=%d 2>/dev/null"
                       % (shlex.quote(dev), chunk, skip, cnt))
                if client is None:                    # 平台本机：本地进程直读
                    import subprocess as _sp
                    proc = _sp.Popen(["bash", "-lc", cmd], stdout=_sp.PIPE,
                                     stderr=_sp.DEVNULL)
                    out_fh = proc.stdout
                else:
                    _i, out_fh, _e_fh = client.exec_command(cmd, timeout=7200)
                    proc = None
                idx = b
                while True:
                    data = out_fh.read(chunk)
                    if not data:
                        break
                    f.write(struct.pack(">Q", idx))
                    f.write(data)
                    blocks += 1
                    nbytes += len(data)
                    idx += 1
                if proc is not None:
                    try:
                        proc.wait(timeout=7200)
                    except Exception:      # noqa: BLE001
                        proc.kill()
                    try:
                        proc.stdout.close()
                    except Exception:      # noqa: BLE001
                        pass
        return blocks, nbytes
    finally:
        close()


def apply_deltas(base: str, deltas: List[str], target: str,
                 chunk: int) -> Tuple[int, str]:
    """基线与增量回放 → 目标镜像，返回 ``(应用的块数, 错误)``。"""
    import shutil
    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        shutil.copyfile(base, target)
    except OSError as exc:
        return 0, "复制基线失败: %s" % (str(exc)[:150])
    applied = 0
    try:
        with open(target, "r+b") as dst:
            for path in deltas:
                if not os.path.isfile(path):
                    return applied, "增量文件缺失: %s" % path
                with open(path, "rb") as src:
                    while True:
                        head = src.read(8)
                        if not head or len(head) < 8:
                            break
                        block = struct.unpack(">Q", head)[0]
                        data = src.read(chunk)
                        if not data:
                            break
                        dst.seek(block * chunk)
                        dst.write(data)
                        applied += 1
        return applied, ""
    except OSError as exc:
        return applied, "回放失败: %s" % (str(exc)[:150])
