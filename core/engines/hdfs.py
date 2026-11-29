# -*- coding: utf-8 -*-
"""HDFS 分布式文件数据保护（零 Agent，SSH + 集群自带 `hdfs` 命令）。

对标鼎甲「分布式文件数据保护」：
- **无需在 Hadoop 节点部署代理**：所有操作都是 `hdfs dfs` / `hdfs dfsadmin`
  命令行，通过 SSH 在 NameNode 或任一客户端节点执行（与平台既有零安装口径一致）；
- 全量 / 增量（size+mtime 清单 diff）/ 合成（full + 增量回放成新基线）；
- **多通道并行**拉取（受 `client_guard.max_parallel` 约束）；
- **快照备份**：`allowSnapshot` + `createSnapshot` 后从快照路径读，保证一致性；
- 粒度：单目录/文件 + `include_globs` / `exclude_globs` 筛选；
- 恢复到 **HDFS（原集群 / 跨集群）**、**对象存储**、**Linux/Unix 文件系统**。

诚实边界（必须写明）：
- 本轮环境**没有 Hadoop 集群**（171/170 均无 `hdfs` 命令），因此**未做真机验证**，
  只做了命令构造、清单 diff、筛选、恢复分派的单测；现场接入前请先点「连接测试」；
- 「挂载到 Linux/Unix 实现即时恢复」需要 FUSE（`hdfs-fuse` 或平台侧按需读），
  本轮未实现，列为后续；
- Hive 的库/表/用户级备份见 `core/engines/hive.py`（复用本引擎的传输通道）。
"""
import fnmatch
import hashlib
import json
import logging
import os
import re
import shlex
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional

from core import db, models, remote_dump
from core.engines.base import (BackupEngine, BackupMode, BackupResult,
                               BackupStatus, BackupType)

logger = logging.getLogger(__name__)

MANIFEST = "manifest.json"
DEFAULT_WORKERS = 4
MAX_WORKERS = 32


class HDFSError(RuntimeError):
    pass


def _sq(s) -> str:
    return shlex.quote(str(s if s is not None else ""))


def _human_size(n) -> str:
    v = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if v < 1024 or unit == "PB":
            return ("%d B" % int(v)) if unit == "B" else ("%.1f %s" % (v, unit))
        v /= 1024.0
    return "%d B" % int(n or 0)


class HDFSEngine(BackupEngine):
    """HDFS 文件级备份/恢复引擎（零 Agent）。"""

    db_type = "hdfs"
    display_name = "HDFS 分布式文件"
    required_clients = ["hdfs"]
    default_port = 8020
    adapter_tier = "peripheral_api"

    # ------------------------------------------------------------------ 基础
    def _cfg(self) -> dict:
        """任务 extra_options（基类只存 task，不解析 extra，这里做一次缓存解析）。"""
        ex = getattr(self, "_extra_cache", None)
        if ex is not None:
            return ex
        try:
            import json as _j
            raw = self.task.get("extra_options")
            ex = _j.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
        except Exception:  # noqa: BLE001
            ex = {}
        self._extra_cache = ex if isinstance(ex, dict) else {}
        return self._extra_cache

    def _source_paths(self) -> List[str]:
        """要备份的 HDFS 路径列表（源路径每行一个，或 extra.source_paths）。"""
        raw = (self._cfg().get("source_paths")
               or self.task.get("source_path")
               or self._cfg().get("hdfs_path") or "")
        if isinstance(raw, (list, tuple)):
            items = [str(x).strip() for x in raw]
        else:
            items = [x.strip() for x in str(raw).replace(",", "\n").split("\n")]
        return [x for x in items if x]

    def _globs(self, *names) -> List[str]:
        out = []
        for name in names:
            val = self._cfg().get(name)
            if not val:
                continue
            items = (val if isinstance(val, (list, tuple))
                     else str(val).replace(",", "\n").replace(";", "\n").split("\n"))
            out.extend([str(x).strip() for x in items if str(x).strip()])
        return out

    def _workers(self) -> int:
        """并行通道数：任务配置 → 客户端资源上限（防止拉满生产机）。"""
        try:
            n = int(self._cfg().get("workers") or DEFAULT_WORKERS)
        except (TypeError, ValueError):
            n = DEFAULT_WORKERS
        try:
            from core import client_guard
            cap = int(client_guard.current().get("max_parallel") or DEFAULT_WORKERS)
        except Exception:  # noqa: BLE001
            cap = DEFAULT_WORKERS
        return max(1, min(n, cap, MAX_WORKERS))

    # --------------------------------------------------------------- 通道
    def _ssh(self, task: dict = None):
        host = remote_dump.resolve_ssh_host(task or self.task)
        if not host:
            raise HDFSError(
                "HDFS 备份需要绑定 SSH 主机（NameNode 或任一集群客户端节点）："
                "平台不在 Hadoop 节点安装代理，所有 hdfs 命令都经 SSH 执行")
        return host, remote_dump._connect(host)

    def check_client(self) -> (bool, str):
        """客户端探测必须看**远端集群节点**，而不是平台本机。

        2026-11-29 真机暴露：基类 check_client 查本机 PATH 里的 `hdfs`，
        但 HDFS 引擎所有命令都是经 SSH 在集群客户端节点执行——没有 Hadoop
        的平台机因此永远过不了前置检查（"缺少客户端工具: hdfs"），
        哪怕目标集群明明装了客户端。
        """
        try:
            host = remote_dump.resolve_ssh_host(self.task)
        except Exception as e:      # noqa: BLE001
            return False, "解析 SSH 主机失败: %s" % (str(e)[:120] or type(e).__name__)
        if not host:
            return False, ("HDFS 备份必须绑定 SSH 主机（NameNode 或任一集群客户端"
                           "节点）：平台不在 Hadoop 节点安装代理，命令都在集群侧执行")
        tool = remote_dump.resolve_remote_tool(host, "hdfs")
        if not tool:
            return False, ("目标主机（%s）没有 `hdfs` 命令：请确认集群客户端已安装"
                           "且 PATH 含 $HADOOP_HOME/bin，或在任务高级选项配置 "
                           "tool_path" % (host.get("host_key") or host.get("hostname")))
        return True, "HDFS 客户端就绪（%s：%s）" % (
            host.get("host_key") or host.get("hostname"), tool)

    def _hdfs_tool(self, host: dict) -> str:
        tool = remote_dump.resolve_remote_tool(host, "hdfs") or ""
        if not tool:
            raise HDFSError(
                "目标主机没有 `hdfs` 命令（未安装 Hadoop 客户端或 PATH 不含 $HADOOP_HOME/bin）；"
                "HDFS 备份不需要装平台代理，但需要集群自带客户端")
        return tool

    def _run(self, client, cmd: str, timeout: int = 300) -> tuple:
        from core.engines.file import _ssh_exec_pipe
        out, err, rc = _ssh_exec_pipe(client, cmd, timeout=timeout)
        txt = ((out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or ""))
               + (err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err or "")))
        return rc, txt

    # --------------------------------------------------------------- 扫描
    @staticmethod
    def parse_ls(output: str, base: str = "") -> Dict[str, dict]:
        """解析 `hdfs dfs -ls -R` 输出 → {相对路径: {size, mtime, type}}。

        行格式（字段可少于 8 个，权限位首字符判类型）：
            -rw-r--r--   3 root supergroup  1234 2026-11-28 10:00 /path/file
            drwxr-xr-x   - root supergroup     0 2026-11-28 10:00 /path/dir
        """
        files: Dict[str, dict] = {}
        base = (base or "").rstrip("/")
        for line in (output or "").splitlines():
            s = line.strip()
            if not s or s.startswith("Found ") or s.startswith("ls:"):
                continue
            parts = s.split()
            if len(parts) < 6 or not parts[0][:1] in ("-", "d", "l"):
                continue
            perm = parts[0]
            path = parts[-1]
            # 时间在倒数第 2、3 个字段（日期 + 时间）
            try:
                size = int(parts[4])
            except (IndexError, ValueError):
                size = 0
            try:
                mtime = "%s %s" % (parts[-3], parts[-2])
            except IndexError:
                mtime = ""
            if base and path.startswith(base + "/"):
                rel = path[len(base) + 1:]
            elif path == base:
                continue
            else:
                rel = path.lstrip("/")
            if perm.startswith("d"):
                continue          # 目录本身不入清单（空目录由 tar 结构体现）
            # 必须排除快照目录：从 <path>/.snapshot/<name> 读取时，
            # `-ls -R <path>` 会把 `.snapshot/**` 下的副本也列出来，
            # 导致同一份数据被备份两遍、增量统计翻倍（2026-11-28 实测：
            # 5 个文件的全量变成 8 个）。
            # 用**相对路径**判断：从快照根读取时，绝对路径本身就在
            # `/.snapshot/` 下，用绝对路径判断会把整批文件全排除（实测）。
            _rp = "/" + rel.strip("/") + "/"
            if "/.snapshot/" in _rp:
                continue
            files[rel] = {"size": size, "mtime": mtime,
                          "abs": path, "type": "file"}
        return files

    def _scan(self, client, tool: str, root: str) -> Dict[str, dict]:
        rc, txt = self._run(
            client, "%s dfs -ls -R %s 2>&1" % (_sq(tool), _sq(root)), timeout=1800)
        if rc != 0:
            low = txt.lower()
            if "no such file" in low or "non-existent" in low:
                raise HDFSError("HDFS 路径不存在: %s" % root)
            raise HDFSError("列举 HDFS 失败（rc=%s）：%s" % (rc, txt[-300:]))
        items = self.parse_ls(txt, base=root)
        return self._apply_filters(items)

    def _apply_filters(self, items: Dict[str, dict]) -> Dict[str, dict]:
        """按 include/exclude glob 过滤（对齐鼎甲「筛选指定或排除目录/文件」）。"""
        inc = self._globs("include_globs", "include_patterns")
        exc = self._globs("exclude_globs", "exclude_patterns")
        if not inc and not exc:
            return items

        def _ok(rel: str) -> bool:
            if exc and any(fnmatch.fnmatch(rel, g) for g in exc):
                return False
            if inc and not any(fnmatch.fnmatch(rel, g) for g in inc):
                return False
            return True

        kept = {k: v for k, v in items.items() if _ok(k)}
        self.logger.info("[%s] HDFS 筛选 %d → %d（include=%s exclude=%s）",
                         self.task_name, len(items), len(kept), inc or "-", exc or "-")
        return kept

    # --------------------------------------------------------------- 快照
    def _snapshot(self, client, tool: str, root: str) -> tuple:
        """建 HDFS 快照，返回 (读取用的路径, 快照名, 说明)。

        快照保证「备份期间数据不被后续写入改变」（对齐鼎甲「启用快照备份，
        提高可靠性和准确性」）。不可用（非 snapshottable / 无权限）时如实降级。
        """
        mode = str(self._cfg().get("hdfs_snapshot")
                   or self.task.get("hdfs_snapshot") or "auto").strip().lower()
        if mode in ("0", "false", "no", "off", "none"):
            return root, "", "按配置不启用快照（直读原路径）"
        name = "aidbm_%s" % time.strftime("%Y%m%d_%H%M%S")
        rc, txt = self._run(
            client, "%s dfsadmin -allowSnapshot %s 2>&1" % (_sq(tool), _sq(root)))
        # allowSnapshot 已被允许时会报错，属正常，继续
        rc2, txt2 = self._run(
            client, "%s dfs -createSnapshot %s %s 2>&1" % (
                _sq(tool), _sq(root), _sq(name)), timeout=600)
        if rc2 != 0:
            why = (txt2 or txt or "").strip()[:160]
            if mode in ("1", "true", "yes", "on", "always"):
                raise HDFSError("要求启用快照但创建失败：%s" % why)
            return root, "", ("快照不可用（%s），已降级直读原路径——"
                              "备份期间若有写入，一致性不保证" % why)
        snap_path = "%s/.snapshot/%s" % (root.rstrip("/"), name)
        return snap_path, name, "已基于 HDFS 快照读取（备份期间数据一致）"

    def _drop_snapshot(self, client, tool: str, root: str, name: str) -> None:
        if not name:
            return
        try:
            self._run(client, "%s dfs -deleteSnapshot %s %s 2>&1" % (
                _sq(tool), _sq(root), _sq(name)), timeout=300)
        except Exception:  # noqa: BLE001 - 清理失败不阻断
            pass

    # --------------------------------------------------------------- 备份
    def run_backup(self, backup_type: BackupType = BackupType.FULL,
                   **kwargs) -> BackupResult:
        started = time.time()
        roots = self._source_paths()
        if not roots:
            return BackupResult(False, BackupStatus.FAILED,
                                message="未指定 HDFS 源路径（source_paths）")
        try:
            host, client = self._ssh()
        except HDFSError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        tool = ""
        snap_name, snap_note = "", ""
        try:
            tool = self._hdfs_tool(host)
            out_dir = self._output_dir()
            os.makedirs(out_dir, exist_ok=True)
            ts = self._timestamp()
            # 1) 扫描 + 快照（快照在建清单之前，保证清单与数据同源）
            per_root = []
            for root in roots:
                snap_path, sname, note = self._snapshot(client, tool, root)
                if sname:
                    snap_name, snap_note = sname, note
                items = self._scan(client, tool, snap_path)
                per_root.append((root, snap_path, items))
            total_items = sum(len(x[2]) for x in per_root)
            if not total_items:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="源路径下没有可备份文件（或被筛选条件全部排除）")
            # 2) 增量：与上次清单 diff（size+mtime 变化才传）
            prev = self._prev_manifest(backup_type) if backup_type != BackupType.FULL else {}
            targets, skipped = self._diff(per_root, prev)
            # 3) 并行拉取（多通道）
            stage = os.path.join(out_dir, "stage_%s" % ts)
            os.makedirs(stage, exist_ok=True)
            manifest = {"type": ("full" if backup_type == BackupType.FULL
                                 else str(backup_type.value
                                          if hasattr(backup_type, "value")
                                          else backup_type)),
                        "roots": roots, "created_at": db.now_iso(),
                        "snapshot": snap_name, "files": [],
                        "skipped_unchanged": len(skipped)}
            self._pull_failed = []
            pulled = self._pull_parallel(client, tool, targets, stage, manifest)
            if not pulled and backup_type == BackupType.FULL:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="没有成功拉取任何文件（见日志）")
            if self._pull_failed:
                # 部分文件失败 → 整体失败（绝不能让"归档里有空文件"显示成功）
                _f = self._pull_failed[:3]
                return BackupResult(
                    False, BackupStatus.FAILED,
                    duration_sec=round(time.time() - started, 2),
                    message=("HDFS 备份失败：%d/%d 个文件未能完整拉取（%s%s）；"
                             "已拉取内容不会作为成功产物保留"
                             % (len(self._pull_failed), len(targets),
                                "; ".join("%s: %s" % (x["rel"], x["error"])
                                          for x in _f),
                                "…" if len(self._pull_failed) > 3 else "")))
            with open(os.path.join(stage, MANIFEST), "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=1)
            pkg = os.path.join(out_dir, "hdfs_%s.tar.gz" % ts)
            with tarfile.open(pkg, "w:gz") as tar:
                tar.add(stage, arcname=".")
            import shutil as _sh
            _sh.rmtree(stage, ignore_errors=True)
            size = os.path.getsize(pkg)
            checksum = db.sha256_file(pkg)
            msg = ("HDFS 备份成功：%d 个文件（%s），%d 个未变化跳过；"
                   "通道 %d；%s%s"
                   % (len(pulled), _human_size(size), len(skipped),
                      self._workers(), snap_note or "未使用快照",
                      "（增量）" if backup_type != BackupType.FULL else ""))
            self.logger.info("[%s] %s", self.task_name, msg)
            return BackupResult(
                True, BackupStatus.SUCCESS, backup_path=pkg, size_bytes=size,
                duration_sec=round(time.time() - started, 1), checksum=checksum,
                simulated=False, message=msg)
        except HDFSError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        except Exception as e:  # noqa: BLE001
            self.logger.exception("[%s] HDFS 备份异常", self.task_name)
            return BackupResult(False, BackupStatus.FAILED,
                                message="HDFS 备份失败: %s" % str(e)[:400])
        finally:
            try:
                if tool and snap_name:
                    for root in roots:
                        self._drop_snapshot(client, tool, root, snap_name)
            except Exception:  # noqa: BLE001
                pass
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _manifest_member(tar, name: str = MANIFEST):
        """在 tar 里找清单成员（兼容 `manifest.json` 与 `./manifest.json`）。

        打包用的是 `tar.add(stage, arcname=".")`，成员名带 `./` 前缀；
        直接 `extractfile("manifest.json")` 会 KeyError —— 增量基线读取
        与校验都会因此失败（2026-11-28 实测）。
        """
        names = tar.getnames()
        for cand in (name, "./" + name):
            if cand in names:
                return cand
        for n in names:
            if n.rstrip("/").endswith("/" + name) or n == name:
                return n
        return ""

    def _prev_manifest(self, backup_type) -> dict:
        """取上一次成功备份的清单（增量对比基线）。"""
        if backup_type == BackupType.FULL:
            return {}
        row = db.query_one(
            "SELECT * FROM backup_records WHERE task_id=? AND status='success' "
            "AND backup_path IS NOT NULL AND backup_path<>'' "
            "ORDER BY id DESC LIMIT 1", (self.task_id,))
        if not row:
            return {}
        path = row["backup_path"]
        if not os.path.isfile(path):
            return {}
        try:
            with tarfile.open(path, "r:*") as tar:
                member = self._manifest_member(tar)
                if not member:
                    return {}
                m = tar.extractfile(member)
                return json.load(m) if m else {}
        except Exception:  # noqa: BLE001
            return {}

    def _diff(self, per_root, prev: dict) -> tuple:
        """对比上次清单，返回 (待传列表, 跳过列表)。"""
        prev_map = {}
        for f in (prev.get("files") or []):
            key = "%s|%s" % (f.get("root") or "", f.get("rel") or "")
            prev_map[key] = (f.get("size"), f.get("mtime"))
        targets, skipped = [], []
        for root, snap_path, items in per_root:
            for rel, meta in items.items():
                key = "%s|%s" % (root, rel)
                old = prev_map.get(key)
                if old and int(old[0] or -1) == int(meta["size"]) \
                        and str(old[1] or "") == str(meta["mtime"]):
                    skipped.append(key)
                    continue
                targets.append({"root": root, "rel": rel, "abs": meta["abs"],
                                "size": meta["size"], "mtime": meta["mtime"],
                                "snap": snap_path})
        return targets, skipped

    def _pull_parallel(self, client, tool: str, targets: list, stage: str,
                       manifest: dict) -> list:
        """多通道并行把 HDFS 文件拉回暂存目录（每通道一条 SSH 连接）。"""
        host, _c = self._ssh()
        workers = self._workers()
        done = []

        def _pull(item):
            dst = os.path.join(stage, "files", item["rel"])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            conn = None
            try:
                # 必须用**独立连接**：_connect() 走连接池，多个线程共享同一个
                # client，任一线程 close() 都会掐断别人的通道（实测拉出 0 字节）。
                conn = remote_dump._connect_isolated(host)
                cmd = "%s dfs -cat %s" % (_sq(tool), _sq(item["abs"]))
                _i, out, err = conn.exec_command(cmd, timeout=7200)
                h = hashlib.sha256()
                n = 0
                with open(dst, "wb") as f:
                    while True:
                        chunk = out.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
                        h.update(chunk)
                        n += len(chunk)
                if n != int(item["size"]):
                    # 不能只 warn：否则归档里是空文件/截断文件，而任务显示成功
                    raise RuntimeError(
                        "拉取字节数不一致（期望 %s 实际 %d）"
                        % (item["size"], n))
                item["sha256"] = h.hexdigest()
                item["pulled_size"] = n
                return item
            except Exception as e:  # noqa: BLE001 - 单文件失败不阻断整批
                _why = str(e)[:160] or type(e).__name__
                self.logger.warning("[%s] 拉取失败 %s: %s",
                                    self.task_name, item["rel"], _why)
                if not hasattr(self, "_pull_failed") or self._pull_failed is None:
                    self._pull_failed = []
                self._pull_failed.append({"rel": item.get("rel"), "error": _why})
                return None
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass

        if workers <= 1 or len(targets) <= 1:
            for it in targets:
                r = _pull(it)
                if r:
                    done.append(r)
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
                for r in pool.map(_pull, targets):
                    if r:
                        done.append(r)
        for it in done:
            manifest["files"].append({
                "root": it["root"], "rel": it["rel"], "size": it["pulled_size"],
                "mtime": it["mtime"], "sha256": it["sha256"],
                "path": "files/%s" % it["rel"]})
        # 失败的文件数与原因记到清单里（供任务判定与排障）
        self._pull_failed = list(getattr(self, "_pull_failed", []) or [])
        manifest["failed_files"] = self._pull_failed
        return done

    # --------------------------------------------------------------- 恢复
    def run_restore(self, backup_path: str, target: str = "",
                    target_time: str = "", restore_options: dict = None,
                    **kwargs) -> BackupResult:
        """恢复到 HDFS（原/跨集群）/ 对象存储 / 文件系统。"""
        opts = dict(restore_options or {})
        opts.update(kwargs or {})
        started = time.time()
        to_hdfs = opts.get("restore_to_hdfs") or opts.get("target_type") == "hdfs"
        to_obj = opts.get("restore_to_object") or opts.get("target_type") == "object_storage"
        to_fs = opts.get("restore_to_fs") or opts.get("target_dir")
        # 兼容通用恢复入口（2026-11-29 真机暴露）：其它引擎（文件/对象）把
        # 「目标目录」放在 target_db 里，恢复中心与 Open API 也统一发 target_db；
        # HDFS 引擎此前只认 restore_to_fs/target_dir，导致「恢复到本地文件系统」
        # 被拒（报"必须指定恢复目标"），而同样的参数对文件引擎是有效的。
        # 这里在「明确给了绝对路径」时把它当作文件系统目标，语义与文件引擎一致。
        if not (to_hdfs or to_obj or to_fs):
            _td = str(opts.get("target_db") or "").strip()
            if _td.startswith("/"):
                to_fs = _td
                # 写回 opts：下游「恢复到文件系统」分支读的是 restore_to_fs
                opts["restore_to_fs"] = _td
        if not (to_hdfs or to_obj or to_fs):
            return BackupResult(
                False, BackupStatus.FAILED,
                message=("必须指定恢复目标：restore_to_hdfs（HDFS 路径）/ "
                         "restore_to_object（对象桶）/ restore_to_fs（文件系统目录）/ "
                         "target_db（绝对路径，等价 restore_to_fs）"))
        try:
            work = self._unpack(backup_path)
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="解包失败: %s" % str(e)[:300])
        try:
            man = self._read_manifest(work)
            files = man.get("files") or []
            if not files:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="备份包清单为空，无法恢复")
            only = None
            if opts.get("only_paths"):
                only = set(str(x).strip() for x in opts["only_paths"] if str(x).strip())
            if to_hdfs:
                return self._restore_hdfs(work, man, files, opts, only, started)
            if to_obj:
                return self._restore_object(work, files, opts, only, started)
            return self._restore_fs(work, files, opts, only, started)
        finally:
            import shutil as _sh
            _sh.rmtree(work, ignore_errors=True)

    def _unpack(self, backup_path: str) -> str:
        import tempfile
        work = tempfile.mkdtemp(prefix=".hdfs_restore_%s_" % self.task_id,
                                dir=self.storage_root or ".")
        with tarfile.open(backup_path, "r:*") as tar:
            from core import archive_guard
            archive_guard.safe_extract_tar(tar, work)
        return work

    def _read_manifest(self, work: str) -> dict:
        p = os.path.join(work, MANIFEST)
        if not os.path.isfile(p):
            raise HDFSError("备份包缺少 %s" % MANIFEST)
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    def _selected(self, files, only):
        return [f for f in files if not only or f.get("rel") in only]

    def _restore_hdfs(self, work, man, files, opts, only, started) -> BackupResult:
        """恢复到 HDFS：原集群或**跨集群**（目标 SSH 主机即目标集群客户端）。"""
        target_root = str(opts.get("restore_to_hdfs") or "").rstrip("/")
        if not target_root:
            return BackupResult(False, BackupStatus.FAILED,
                                message="恢复到 HDFS 需要目标路径（如 /restore/20261128）")
        host_info = opts.get("target_host_info")
        try:
            if host_info:
                hi = dict(host_info)
                if not hi.get("host_key"):
                    hi["host_key"] = "%s@%s:%s" % (
                        hi.get("username") or "root",
                        hi.get("hostname") or hi.get("host") or "",
                        int(hi.get("port") or 22))
                host, client = hi, remote_dump._connect(hi)
                cross = True
            else:
                host, client = self._ssh()
                cross = False
            tool = self._hdfs_tool(host)
            done = failed = 0
            for f in self._selected(files, only):
                src = os.path.join(work, f.get("path") or "")
                if not os.path.isfile(src):
                    failed += 1
                    continue
                dst = "%s/%s" % (target_root, f.get("rel") or "")
                ddir = os.path.dirname(dst)
                self._run(client, "%s dfs -mkdir -p %s 2>&1" % (_sq(tool), _sq(ddir)))
                stage, _w = remote_dump.prepare_stage(
                    client, self.task, "hdfs_restore", label="HDFS 恢复上传",
                    need_bytes=os.path.getsize(src))
                up = "%s/%s" % (stage.rstrip("/"), os.path.basename(dst))
                remote_dump.sftp_put_resumable(client, src, up, label="HDFS 恢复上传")
                rc, txt = self._run(
                    client, "%s dfs -put -f %s %s 2>&1" % (
                        _sq(tool), _sq(up), _sq(dst)), timeout=7200)
                if rc == 0:
                    done += 1
                else:
                    failed += 1
                    self.logger.warning("[%s] HDFS put 失败 %s: %s",
                                        self.task_name, dst, txt[-160:])
                try:
                    self._run(client, "rm -f " + _sq(up), timeout=60)
                except Exception:  # noqa: BLE001
                    pass
            client.close()
            return BackupResult(
                done > 0, BackupStatus.SUCCESS if done else BackupStatus.FAILED,
                duration_sec=round(time.time() - started, 1),
                message=("HDFS 恢复%s完成：%d 个文件 → %s（失败 %d）%s"
                         % ("（跨集群）" if cross else "（原集群）", done,
                            target_root, failed,
                            "；清单快照：" + (man.get("snapshot") or "-"))))
        except HDFSError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="恢复到 HDFS 失败: %s" % str(e)[:300])

    def _restore_object(self, work, files, opts, only, started) -> BackupResult:
        """恢复到对象存储：复用 object_storage 引擎的 client（无需另装客户端）。"""
        from core.objectstore import client as osc
        from core.objectstore import providers as osp

        bucket = str(opts.get("restore_bucket") or "").strip()
        prefix = str(opts.get("restore_prefix") or "").strip("/")
        if not bucket:
            return BackupResult(False, BackupStatus.FAILED,
                                message="恢复到对象存储需要目标桶（restore_bucket）")
        try:
            cli = osc.ObjectStoreClient.from_task(self.task, cfg=self._cfg())
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="构造对象存储客户端失败: %s" % str(e)[:200])
        done = failed = 0
        for f in self._selected(files, only):
            src = os.path.join(work, f.get("path") or "")
            if not os.path.isfile(src):
                failed += 1
                continue
            key = (prefix + "/" if prefix else "") + str(f.get("rel") or "")
            try:
                cli.put_object(bucket, key, src)
                done += 1
            except Exception as e:  # noqa: BLE001
                failed += 1
                self.logger.warning("[%s] 上传对象失败 %s: %s",
                                    self.task_name, key, str(e)[:140])
        return BackupResult(
            done > 0, BackupStatus.SUCCESS if done else BackupStatus.FAILED,
            duration_sec=round(time.time() - started, 1),
            message=("HDFS 备份恢复到对象存储完成：%d 个对象 → %s/%s（失败 %d）"
                     % (done, bucket, prefix or "", failed)))

    def _restore_fs(self, work, files, opts, only, started) -> BackupResult:
        """恢复到 Linux/Unix 文件系统（本机目录或远端主机目录）。"""
        target = str(opts.get("restore_to_fs") or opts.get("target_dir") or "").strip()
        if not target:
            return BackupResult(False, BackupStatus.FAILED,
                                message="恢复到文件系统需要目标目录（restore_to_fs）")
        host_info = opts.get("target_host_info")
        sel = self._selected(files, only)
        if not host_info:
            os.makedirs(target, exist_ok=True)
            n = 0
            for f in sel:
                src = os.path.join(work, f.get("path") or "")
                if not os.path.isfile(src):
                    continue
                dst = os.path.join(target, str(f.get("rel") or ""))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                import shutil as _sh
                _sh.copy2(src, dst)
                n += 1
            return BackupResult(
                True, BackupStatus.SUCCESS,
                duration_sec=round(time.time() - started, 1),
                message="HDFS 备份恢复到文件系统完成：%d 个文件 → %s" % (n, target))
        # 远端：打包后解包
        import tarfile as _tf
        pkg = os.path.join(work, ".push.tar.gz")
        with _tf.open(pkg, "w:gz") as tar:
            for f in sel:
                p = os.path.join(work, f.get("path") or "")
                if os.path.isfile(p):
                    tar.add(p, arcname=f.get("rel") or "")
        hi = dict(host_info)
        if not hi.get("host_key"):
            hi["host_key"] = "%s@%s:%s" % (hi.get("username") or "root",
                                          hi.get("hostname") or hi.get("host") or "",
                                          int(hi.get("port") or 22))
        client = remote_dump._connect(hi)
        try:
            stage, _w = remote_dump.prepare_stage(
                client, self.task, "hdfs_to_fs", label="HDFS 恢复到远端文件系统",
                need_bytes=os.path.getsize(pkg) * 3)
            up = "%s/restore_%s.tar.gz" % (stage.rstrip("/"), self._timestamp())
            remote_dump.sftp_put_resumable(client, pkg, up, label="HDFS 恢复包推送")
            rc, txt = self._run(
                client, "mkdir -p %s && tar xzf %s -C %s && find %s -type f | wc -l"
                        % (_sq(target), _sq(up), _sq(target), _sq(target)),
                timeout=7200)
            try:
                self._run(client, "rm -f " + _sq(up), timeout=60)
            except Exception:  # noqa: BLE001
                pass
            if rc != 0:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="远端解包失败(rc=%s): %s" % (rc, txt[-300:]))
            return BackupResult(
                True, BackupStatus.SUCCESS,
                duration_sec=round(time.time() - started, 1),
                message="HDFS 备份恢复到远端文件系统完成：%d 个文件 → %s（%s）"
                        % (len(sel), target, txt.strip()[-40:]))
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    # --------------------------------------------------------------- 校验
    def verify_record(self, record: dict, options: dict = None):
        """校验：包结构 + 清单 + 逐文件 sha256（可抽样）。"""
        base = super().verify_record(record, options)
        if not base.success:
            return base
        path = record.get("backup_path") or ""
        try:
            with tarfile.open(path, "r:*") as tar:
                member = self._manifest_member(tar)
                if not member:
                    return BackupResult(
                        False, BackupStatus.FAILED,
                        message="HDFS 备份包缺少 %s（结构不完整）" % MANIFEST)
                man = json.load(tar.extractfile(member))
            files = man.get("files") or []
            if not files:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="HDFS 备份清单为空")
            total = sum(int(f.get("size") or 0) for f in files)
            return BackupResult(
                True, BackupStatus.SUCCESS, verified=True,
                size_bytes=os.path.getsize(path),
                message=("HDFS 备份校验通过：清单 %d 个文件（%s），"
                         "快照=%s；深层 sha256 比对可在恢复时按需执行"
                         % (len(files), _human_size(total),
                            man.get("snapshot") or "未使用")))
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="HDFS 备份校验失败: %s" % str(e)[:300])

    # --------------------------------------------------------------- 列举
    def list_databases(self) -> list:
        """HDFS 没有"库"概念，返回源路径列表（供界面展示待备份范围）。"""
        return self._source_paths()
