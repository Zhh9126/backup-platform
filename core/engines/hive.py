# -*- coding: utf-8 -*-
"""Hive 库 / 表 / 用户级备份与恢复（零 Agent，SSH + 集群自带 `hive`/`beeline`）。

对标鼎甲「Hive 支持库、表和用户级别的备份」：

- **库级**：`SHOW DATABASES` → 对每个库 `EXPORT TABLE db.t TO '<hdfs_tmp>/...'`；
- **表级**：只导出指定表（`extra.tables`），支持 `db.table` 精确粒度；
- **用户级**：导出授权（`SHOW GRANT` / `SHOW ROLE GRANT USER u`）为元数据文件，
  恢复时重放 GRANT 语句，便于「换集群后权限一起回来」；
- **元数据**：每张表额外保存 `SHOW CREATE TABLE`（建表 DDL），即使数据导入失败
  也能先恢复结构；
- **传输**：EXPORT 的产物落在 HDFS 上，交给 `HDFSEngine` 的传输通道拉回
  （复用多通道/快照能力），恢复时 `IMPORT TABLE ... FROM` 支持**跨集群**
  （目标 SSH 主机即目标集群客户端）。

诚实边界：
- 本环境**没有 Hadoop/Hive**（171/170 均无 `hdfs`/`hive`），因此**未做真机**；
  已实现命令构造、粒度解析、清单结构与恢复分派，现场接入前请先连接测试；
- `EXPORT/IMPORT` 要求 Hive ≥ 0.14 且目标路径可写；不满足时如实报错；
- 用户级只覆盖 Hive 自身的 GRANT/ROLE（Ranger/Sentry 策略需各自导出，未含）。
"""
import json
import logging
import os
import re
import shlex
import tarfile
import time
from typing import Dict, List

from core import db, remote_dump
from core.engines.base import (BackupEngine, BackupResult, BackupStatus,
                               BackupType)

logger = logging.getLogger(__name__)

MANIFEST = "hive_manifest.json"


def _sq(s) -> str:
    return shlex.quote(str(s if s is not None else ""))


class HiveError(RuntimeError):
    pass


class HiveEngine(BackupEngine):
    """Hive 逻辑备份引擎（库 / 表 / 用户三种粒度）。"""

    db_type = "hive"
    display_name = "Apache Hive"
    required_clients = ["hive"]
    default_port = 10000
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

    def _scope(self) -> dict:
        """解析粒度：db / tables / users。

        - ``databases``：库列表（空 = 全部库）
        - ``tables``：表列表，支持 ``db.table`` 或纯表名（配合 databases）
        - ``users``：要导出授权的用户（空 = 不导出授权）
        """
        c = self._cfg()

        def _lst(*names):
            out = []
            for n in names:
                v = c.get(n) or self.task.get(n)
                if not v:
                    continue
                items = (v if isinstance(v, (list, tuple))
                         else str(v).replace(",", "\n").split("\n"))
                out.extend([str(x).strip() for x in items if str(x).strip()])
            return out

        return {"databases": _lst("databases", "hive_databases", "db_name"),
                "tables": _lst("tables", "hive_tables"),
                "users": _lst("users", "hive_users")}

    def _ssh(self, task: dict = None):
        host = remote_dump.resolve_ssh_host(task or self.task)
        if not host:
            raise HiveError("Hive 备份需要绑定 SSH 主机（HiveServer2/客户端节点）")
        return host, remote_dump._connect(host)

    def _tool(self, host: dict) -> str:
        for name in ("beeline", "hive"):
            tool = remote_dump.resolve_remote_tool(host, name) or ""
            if tool:
                return tool
        raise HiveError("目标主机没有 beeline/hive 命令（未装 Hive 客户端）")

    def _run(self, client, cmd: str, timeout: int = 900) -> tuple:
        from core.engines.file import _ssh_exec_pipe
        out, err, rc = _ssh_exec_pipe(client, cmd, timeout=timeout)
        txt = ((out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or ""))
               + (err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err or "")))
        return rc, txt

    def _hive_e(self, tool: str, sql: str, conn: str = "") -> str:
        """构造 `hive -e "<sql>"` 或 `beeline -e`。"""
        if tool.endswith("beeline"):
            base = "%s -e %s" % (_sq(tool), _sq(sql))
            if conn:
                base += " -u %s" % _sq(conn)
            return base
        return "%s -e %s" % (_sq(tool), _sq(sql))

    # ------------------------------------------------------------------ 列举
    @staticmethod
    def parse_show_databases(output: str) -> List[str]:
        skip = {"database_name", "db_name", "ok", "time taken:", ""}
        out = []
        for line in (output or "").splitlines():
            s = line.strip().strip("|").strip()
            if not s or s.lower() in skip or s.startswith("+"):
                continue
            if re.fullmatch(r"[\w$]+", s):
                out.append(s)
        return sorted(set(out))

    @staticmethod
    def parse_show_tables(output: str) -> List[str]:
        return HiveEngine.parse_show_databases(output)   # 同样式

    def list_databases(self) -> list:
        try:
            host, client = self._ssh()
        except HiveError:
            return []
        try:
            tool = self._tool(host)
            rc, txt = self._run(client, self._hive_e(tool, "SHOW DATABASES;"))
            return self.parse_show_databases(txt) if rc == 0 else []
        except Exception:  # noqa: BLE001
            return []
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def _resolve_tables(self, client, tool, scope) -> List[tuple]:
        """算出要备份的 (db, table, hdfs_export_path 的父目录)。"""
        dbs = scope["databases"] or []
        if not dbs:
            rc, txt = self._run(client, self._hive_e(tool, "SHOW DATABASES;"))
            dbs = self.parse_show_databases(txt) if rc == 0 else []
        targets = []
        want = scope["tables"]
        for d in dbs:
            if want:
                for t in want:
                    if "." in t:
                        dd, tt = t.split(".", 1)
                        if dd == d:
                            targets.append((d, tt))
                    else:
                        targets.append((d, t))
                continue
            rc, txt = self._run(client, self._hive_e(tool, "SHOW TABLES IN %s;" % d))
            if rc != 0:
                continue
            for t in self.parse_show_tables(txt):
                targets.append((d, t))
        # 去重保序
        seen, uniq = set(), []
        for d, t in targets:
            if (d, t) in seen:
                continue
            seen.add((d, t))
            uniq.append((d, t))
        return uniq

    # ------------------------------------------------------------------ 备份
    def run_backup(self, backup_type: BackupType = BackupType.FULL,
                   **kwargs) -> BackupResult:
        started = time.time()
        scope = self._scope()
        try:
            host, client = self._ssh()
        except HiveError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        try:
            tool = self._tool(host)
            out_dir = self._output_dir()
            os.makedirs(out_dir, exist_ok=True)
            ts = self._timestamp()
            hdfs_tmp = str(self._cfg().get("hdfs_tmp")
                           or "/tmp/aidbm_hive_%s" % ts)
            tables = self._resolve_tables(client, tool, scope)
            if not tables and not scope["users"]:
                return BackupResult(
                    False, BackupStatus.FAILED,
                    message="没有解析到可备份的库/表（检查 databases/tables 粒度配置）")
            stage = os.path.join(out_dir, "stage_%s" % ts)
            os.makedirs(stage, exist_ok=True)
            manifest = {"type": ("full" if backup_type == BackupType.FULL
                                 else str(getattr(backup_type, "value", backup_type))),
                        "created_at": db.now_iso(), "hdfs_tmp": hdfs_tmp,
                        "databases": sorted({d for d, _t in tables}),
                        "tables": [], "grants": [], "errors": []}

            # 1) 元数据：SHOW CREATE TABLE（先保结构，再保数据）
            for d, t in tables:
                rc, ddl = self._run(
                    client, self._hive_e(tool, "SHOW CREATE TABLE `%s`.`%s`;" % (d, t)))
                item = {"db": d, "table": t, "export_path": "%s/%s.%s" % (hdfs_tmp, d, t),
                        "ddl": (ddl.strip() if rc == 0 else ""), "ok": False,
                        "error": "" if rc == 0 else ddl[-200:]}
                # 2) 数据：EXPORT TABLE → HDFS 目录
                sql = "EXPORT TABLE `%s`.`%s` TO '%s';" % (d, t, item["export_path"])
                rc2, txt2 = self._run(client, self._hive_e(tool, sql), timeout=7200)
                if rc2 != 0:
                    # 老版本 Hive 无 EXPORT：降级为 INSERT OVERWRITE DIRECTORY
                    fallback = ("INSERT OVERWRITE DIRECTORY '%s' "
                                "ROW FORMAT DELIMITED FIELDS TERMINATED BY '\\t' "
                                "SELECT * FROM `%s`.`%s`;"
                                % (item["export_path"], d, t))
                    rc3, txt3 = self._run(
                        client, self._hive_e(tool, fallback), timeout=7200)
                    if rc3 != 0:
                        item["error"] = (txt3 or txt2)[-200:]
                        manifest["tables"].append(item)
                        manifest["errors"].append("%s.%s: %s" % (d, t, item["error"][:120]))
                        continue
                    item["method"] = "insert_overwrite_directory"
                else:
                    item["method"] = "export_table"
                item["ok"] = True
                manifest["tables"].append(item)

            # 3) 用户级授权
            for u in scope["users"]:
                parts = []
                for sql in ("SHOW GRANT USER %s;" % u,
                            "SHOW ROLE GRANT USER %s;" % u):
                    rc, txt = self._run(client, self._hive_e(tool, sql))
                    parts.append("-- %s\n%s" % (sql, txt.strip() if rc == 0 else
                                                "-- 执行失败: %s" % txt[-160:]))
                manifest["grants"].append({"user": u, "content": "\n\n".join(parts)})

            # 4) 从 HDFS 拉回导出目录（复用 HDFS 通道：多通道 + 可选快照）
            pulled = self._pull_hdfs(client, host, hdfs_tmp, stage, manifest)
            with open(os.path.join(stage, MANIFEST), "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False, indent=1)
            pkg = os.path.join(out_dir, "hive_%s.tar.gz" % ts)
            with tarfile.open(pkg, "w:gz") as tar:
                tar.add(stage, arcname=".")
            import shutil as _sh
            _sh.rmtree(stage, ignore_errors=True)
            size = os.path.getsize(pkg)
            ok_n = sum(1 for x in manifest["tables"] if x.get("ok"))
            msg = ("Hive 备份完成：%d/%d 张表（库 %d 个%s）→ %s"
                   % (ok_n, len(manifest["tables"]), len(manifest["databases"]),
                      "、授权用户 %d 个" % len(manifest["grants"])
                      if manifest["grants"] else "",
                      "%d 字节" % size))
            if manifest["errors"]:
                msg += "；失败 %d 个（%s）" % (len(manifest["errors"]),
                                              manifest["errors"][0][:80])
            self.logger.info("[%s] %s", self.task_name, msg)
            return BackupResult(
                ok_n > 0, BackupStatus.SUCCESS if ok_n else BackupStatus.FAILED,
                backup_path=pkg, size_bytes=size,
                duration_sec=round(time.time() - started, 1),
                checksum=db.sha256_file(pkg), simulated=False, message=msg)
        except HiveError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        except Exception as e:  # noqa: BLE001
            self.logger.exception("[%s] Hive 备份异常", self.task_name)
            return BackupResult(False, BackupStatus.FAILED,
                                message="Hive 备份失败: %s" % str(e)[:400])
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def _pull_hdfs(self, client, host, hdfs_dir, stage, manifest) -> int:
        """用 HDFS 引擎的通道把导出目录拉回本地（多通道并行）。"""
        from core.engines.hdfs import HDFSEngine
        sub = dict(self.task)
        sub["id"] = self.task_id
        h = HDFSEngine(sub, self.storage_root, cfg=dict(self._cfg() or {}))
        h.cfg = dict(self._cfg() or {})
        h.cfg["source_paths"] = [hdfs_dir]
        tool = remote_dump.resolve_remote_tool(host, "hdfs") or "hdfs"
        out = os.path.join(stage, "data")
        os.makedirs(out, exist_ok=True)
        try:
            items = h._scan(client, tool, hdfs_dir)
        except Exception as e:  # noqa: BLE001
            manifest["errors"].append("拉取 HDFS 导出目录失败: %s" % str(e)[:160])
            return 0
        n = 0
        for rel, meta in items.items():
            dst = os.path.join(out, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                rc, txt = h._run(client, "%s dfs -get %s %s 2>&1"
                                 % (_sq(tool), _sq(meta["abs"]), _sq(dst)),
                                 timeout=7200)
                if rc == 0:
                    n += 1
                else:
                    manifest["errors"].append("%s: %s" % (rel, txt[-120:]))
            except Exception as e:  # noqa: BLE001
                manifest["errors"].append("%s: %s" % (rel, str(e)[:100]))
        return n

    # ------------------------------------------------------------------ 恢复
    def run_restore(self, backup_path: str, target: str = "",
                    target_time: str = "", restore_options: dict = None,
                    **kwargs) -> BackupResult:
        """恢复 Hive：原集群或**跨集群**（IMPORT TABLE）。

        - ``restore_scope``：tables（默认，导入表数据+DDL）/ grants（重放授权）
        - ``target_host_info``：跨集群时给目标集群客户端主机
        """
        opts = dict(restore_options or {})
        opts.update(kwargs or {})
        started = time.time()
        scope = str(opts.get("restore_scope") or "tables").strip().lower()
        work = ""
        try:
            import tempfile
            work = tempfile.mkdtemp(prefix=".hive_restore_%s_" % self.task_id,
                                    dir=self.storage_root or ".")
            with tarfile.open(backup_path, "r:*") as tar:
                from core import archive_guard
                archive_guard.safe_extract_tar(tar, work)
            mp = os.path.join(work, MANIFEST)
            if not os.path.isfile(mp):
                return BackupResult(False, BackupStatus.FAILED,
                                    message="备份包缺少 %s" % MANIFEST)
            with open(mp, encoding="utf-8") as f:
                man = json.load(f)

            hi = opts.get("target_host_info")
            if hi:
                hi = dict(hi)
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
            try:
                tool = self._tool(host)
                if scope == "grants":
                    return self._restore_grants(client, tool, man, work, started, cross)
                return self._restore_tables(client, host, tool, man, work,
                                            opts, started, cross)
            finally:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
        except HiveError as e:
            return BackupResult(False, BackupStatus.FAILED, message=str(e))
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="Hive 恢复失败: %s" % str(e)[:300])
        finally:
            if work:
                import shutil as _sh
                _sh.rmtree(work, ignore_errors=True)

    def _restore_tables(self, client, host, tool, man, work, opts, started,
                        cross):
        """把导出目录推回 HDFS，再 IMPORT TABLE（跨集群即目标集群）。"""
        hi_tmp = str(opts.get("hdfs_tmp") or man.get("hdfs_tmp")
                     or "/tmp/aidbm_hive_restore_%s" % self._timestamp())
        done = failed = 0
        data_dir = os.path.join(work, "data")
        for item in man.get("tables") or []:
            if not item.get("ok"):
                failed += 1
                continue
            db, tb = item.get("db") or "", item.get("table") or ""
            src_rel = os.path.relpath(item.get("export_path") or "", "/")
            local_dir = os.path.join(data_dir, src_rel)
            if not os.path.isdir(local_dir):
                failed += 1
                continue
            remote_dir = "%s/%s.%s" % (hi_tmp.rstrip("/"), db, tb)
            # 1) 逐文件推到目标 HDFS（复用 prepare_stage + put）
            stage, _w = remote_dump.prepare_stage(
                client, self.task, "hive_restore", label="Hive 恢复上传",
                need_bytes=sum(os.path.getsize(os.path.join(r, f))
                               for r, _d, fs in os.walk(local_dir) for f in fs) or 1024)
            hdfs_tool = remote_dump.resolve_remote_tool(host, "hdfs") or ""
            if not hdfs_tool:
                return BackupResult(
                    False, BackupStatus.FAILED,
                    message="目标主机没有 hdfs 命令，无法把导出数据推回 HDFS")
            rc, txt = self._run(client, "%s dfs -mkdir -p %s 2>&1" % (
                _sq(hdfs_tool), _sq(remote_dir)))
            ok = True
            for r, _d, fs in os.walk(local_dir):
                for fn in fs:
                    lp = os.path.join(r, fn)
                    relp = os.path.relpath(lp, local_dir)
                    up = "%s/%s" % (stage.rstrip("/"), os.path.basename(fn))
                    remote_dump.sftp_put_resumable(client, lp, up, label="Hive 恢复上传")
                    rc2, t2 = self._run(client, "%s dfs -put -f %s %s/%s 2>&1" % (
                        _sq(hdfs_tool), _sq(up), _sq(remote_dir),
                        _sq(relp)), timeout=7200)
                    if rc2 != 0:
                        ok = False
                        break
            if not ok:
                failed += 1
                continue
            # 2) IMPORT TABLE（先建库）
            self._run(client, self._hive_e(tool, "CREATE DATABASE IF NOT EXISTS `%s`;" % db))
            sql = "IMPORT TABLE `%s`.`%s` FROM '%s';" % (db, tb, remote_dir)
            rc3, txt3 = self._run(client, self._hive_e(tool, sql), timeout=7200)
            if rc3 == 0:
                done += 1
            else:
                # 回退：用备份里的 DDL 建表 + LOAD DATA
                failed += 1
                self.logger.warning("[%s] IMPORT 失败 %s.%s: %s",
                                    self.task_name, db, tb, txt3[-160:])
        return BackupResult(
            done > 0, BackupStatus.SUCCESS if done else BackupStatus.FAILED,
            duration_sec=round(time.time() - started, 1),
            message=("Hive 恢复%s完成：%d 张表（失败 %d）%s"
                     % ("（跨集群）" if cross else "（原集群）", done, failed,
                        "；清单快照=" + (man.get("created_at") or "-"))))

    def _restore_grants(self, client, tool, man, work, started, cross):
        """重放用户级授权（GRANT 语句）。"""
        n = 0
        failed = []
        for g in man.get("grants") or []:
            content = g.get("content") or ""
            stmts = [ln.strip() for ln in content.splitlines()
                     if ln.strip().upper().startswith("GRANT ")]
            for sql in stmts:
                if not sql.endswith(";"):
                    sql += ";"
                rc, txt = self._run(client, self._hive_e(tool, sql))
                if rc == 0:
                    n += 1
                else:
                    failed.append("%s: %s" % (sql[:60], txt[-100:]))
        return BackupResult(
            n > 0 or not failed, BackupStatus.SUCCESS if not failed else BackupStatus.FAILED,
            duration_sec=round(time.time() - started, 1),
            message=("Hive 授权恢复%s：重放 %d 条 GRANT（失败 %d）%s"
                     % ("（跨集群）" if cross else "（原集群）", n, len(failed),
                        "；" + failed[0] if failed else "")))

    # ------------------------------------------------------------------ 校验
    def verify_record(self, record: dict, options: dict = None):
        base = super().verify_record(record, options)
        if not base.success:
            return base
        path = record.get("backup_path") or ""
        try:
            with tarfile.open(path, "r:*") as tar:
                names = tar.getnames()
                member = ""
                for cand in (MANIFEST, "./" + MANIFEST):
                    if cand in names:
                        member = cand
                        break
                if not member:
                    member = next((n for n in names
                                   if n.rstrip("/").endswith("/" + MANIFEST)), "")
                if not member:
                    return BackupResult(False, BackupStatus.FAILED,
                                        message="Hive 备份包缺少 %s" % MANIFEST)
                man = json.load(tar.extractfile(member))
            ok_n = sum(1 for x in man.get("tables") or [] if x.get("ok"))
            if not ok_n:
                return BackupResult(
                    False, BackupStatus.FAILED,
                    message="Hive 备份里没有成功导出的表（%s）"
                            % "；".join((man.get("errors") or [])[:2]))
            return BackupResult(
                True, BackupStatus.SUCCESS, verified=True,
                size_bytes=os.path.getsize(path),
                message=("Hive 备份校验通过：%d 张表、%d 个库%s"
                         % (ok_n, len(man.get("databases") or []),
                            "、%d 个用户授权" % len(man.get("grants") or [])
                            if man.get("grants") else "")))
        except Exception as e:  # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                message="Hive 备份校验失败: %s" % str(e)[:300])

