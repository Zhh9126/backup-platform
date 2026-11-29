# -*- coding: utf-8 -*-
"""
MongoDB 备份引擎实现。

继承 core.engines.base.BackupEngine，基于 mongodump / mongorestore 客户端
完成逻辑备份与恢复。备份以目录方式输出（--out {dir}/{ts}），恢复时直接将
目录还原到目标库（--drop）。

说明：
- MongoDB 官方工具采用在命令行参数中直接传递 --password 的惯例（而非通过
  环境变量读取），因此本引擎在构造命令时显式加入 --password {pw}。
- 增量/差异备份在 MongoDB 中没有等效的 mongodump 原生选项，统一回退为全量
  备份（full），并在 message 中提示建议改用 oplog / 时间点恢复方案。
"""
import os
import re
import json
import shutil
import subprocess

import config
import core.db as db
from core.engines.base import (
    BackupEngine, BackupType, BackupStatus, BackupResult
)


class MongoEngine(BackupEngine):
    """MongoDB 备份恢复引擎。"""

    db_type = "mongodb"
    display_name = "MongoDB"
    required_clients = ["mongodump", "mongorestore"]
    # 物理备份：外部插件 mongodb-database-tools
    physical_external_plugins = ["mongodb-database-tools"]

    def _parse_extra_options(self) -> dict:
        """解析 task 中的 extra_options（JSON 字符串），返回字典。"""
        raw = self.task.get("extra_options") or "{}"
        try:
            opts = json.loads(raw)
        except Exception:
            opts = {}
        return opts if isinstance(opts, dict) else {}

    def _build_auth_args(self, cmd: list) -> list:
        """追加 --authenticationDatabase。

        2026-11-13 真机暴露：任务只填了 root/Zhh@190226（用户建在 admin 库），
        未填 authSource 时 mongodump 不带 --authenticationDatabase，
        认证直接失败。MongoDB 惯例是管理账号建在 ``admin`` 库，因此
        未显式配置且用户名非空时默认 ``admin``（可在 extra_options.authSource 覆盖）。
        """
        opts = self._parse_extra_options()
        auth_source = opts.get("authSource")
        if not auth_source and (self.task.get("username") or "").strip():
            auth_source = "admin"
        if auth_source:
            cmd += ["--authenticationDatabase", str(auth_source)]
        return cmd

    def backup(self, backup_type: BackupType) -> BackupResult:
        """执行 MongoDB 逻辑备份。

        优先在 SSH 备份机/数据库服务器执行 mongodump --archive，失败再回退本机。
        """
        if self.task.get("demo_only"):
            return self._simulate_backup(backup_type, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_backup(backup_type, "DEMO_MODE=on 强制仿真")

        return self._try_remote_then_local(
            lambda ssh_host: self._backup_remote(ssh_host, backup_type),
            lambda: self._backup_local(backup_type),
            "MongoDB 逻辑备份(mongodump)",
        )

    def _backup_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """在 SSH 备份机执行 mongodump --archive，远端落盘 + 断点续传拉回。"""
        from core import remote_dump
        import time
        # 与本地逻辑备份对齐：统一由全局 COMPRESS_BY_DEFAULT 控制，远端强制 zstd
        enable = getattr(config, "COMPRESS_BY_DEFAULT", True)
        compress = 1 if enable else 0
        t0 = time.time()
        out_dir = self._output_dir()
        ts = self._timestamp()
        # 落盘后缀由任务「备份文件格式」决定（archive / gzip / directory）
        from core import dump_format as _dfmt
        _spec = _dfmt.resolve("mongodb", self._parse_extra_options(), compress=bool(compress))
        if _spec.get("dir"):
            ext = ".tar.gz"
        elif _spec.get("value") == "gzip":
            ext = ".archive.gz"
        else:
            ext = ".archive.zst" if compress else ".archive"
        archive_path = os.path.join(out_dir, "%s%s" % (ts, ext))
        res_d = remote_dump.remote_db_dump_to_file(
            self.task, ssh_host, "mongodb", archive_path, compress)
        duration = round(time.time() - t0, 3)
        size = int(res_d.get("size") or 0)
        # 空产物保护：mongodump 未输出真实数据时（客户端缺失/认证失败被管道
        # 吞掉）会得到一个十几字节的空归档。这种情况必须判失败，让上层回退
        # 平台本机直连或提示安装 mongodb-database-tools，绝不能报"备份成功"。
        if size < 1024:
            try:
                os.remove(archive_path)
            except Exception:
                pass
            raise RuntimeError(
                "MongoDB 远端导出产物异常（仅 %d 字节）：通常是数据库主机缺少 "
                "mongodump 或认证失败。请在数据库主机安装 mongodb-database-tools "
                "（或在「备份插件」页一键安装），或确认任务已填写正确的认证库。" % size)
        note = "（断点续传拉回）" if res_d.get("resumed") else ""
        _res = BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=archive_path, size_bytes=size, duration_sec=duration,
            compress_algo="zstd" if compress else "none",
            simulated=False, checksum=res_d.get("sha256") or "",
            message="MongoDB 远程归档备份成功(mongodump --archive)" + note)
        return self._attach_pool_copy(_res, res_d)

    def _backup_local(self, backup_type: BackupType) -> BackupResult:
        """本机执行 MongoDB 逻辑备份。"""
        # 1. 客户端检测
        ok, detail = self.check_client()
        if not ok:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="MongoDB 客户端检测失败: " + detail)

        # 2. 构造 mongodump 命令
        host = self.task.get("host")
        port = int(self.task.get("port") or 27017)
        username = self.task.get("username") or ""
        password = self.task.get("password") or ""
        db_name = self.task.get("db_name") or ""
        compress = int(self.task.get("compress") or 0)

        out_dir = self._output_dir()
        ts = self._timestamp()
        target_dir = os.path.join(out_dir, ts)

        # 本机工具解析：ToolPack 随包 mongodump（tools/mongodb/bin）兜底，
        # 避免"平台未装 mongodb-database-tools"就误判失败。
        mongodump_bin = self._resolve_local_tool("mongodump")
        cmd = [
            mongodump_bin,
            "--host", str(host),
            "--port", str(port),
            "--username", str(username),
            "--password", str(password),
        ]
        # oplog 时点恢复前置：显式开启时整库导出并加 --oplog（与 --db 互斥），
        # 产物内多 oplog.bson，恢复侧用 --oplogReplay/--oplogLimit 回放。
        opts = self._parse_extra_options()
        oplog_on = bool(opts.get("oplog")) or bool(self.task.get("oplog_capture"))
        if oplog_on:
            cmd.append("--oplog")
        else:
            cmd += ["--db", str(db_name)]
        # Mongo 惯例：密码以 --password 参数明文传入命令行
        cmd = self._build_auth_args(cmd)

        # 导出格式（extra_options.dump_format）：
        #   archive(默认) 单文件 --archive=<file>
        #   gzip           --archive=<file> --gzip（mongodump 自带压缩）
        #   directory      --out <dir>（每集合一个 BSON），结束后打包 .tar.gz
        from core import dump_format as _dfmt
        fmt = _dfmt.resolve("mongodb", self._parse_extra_options(), compress=bool(compress))
        is_dir_fmt = bool(fmt.get("dir"))
        archive_path = ""
        if is_dir_fmt:
            cmd += ["--out", target_dir]
        else:
            ext = ".archive.gz" if fmt.get("value") == "gzip" else ".archive"
            archive_path = os.path.join(out_dir, "%s%s" % (ts, ext))
            cmd += ["--archive=%s" % archive_path]
            if fmt.get("value") == "gzip":
                cmd += ["--gzip"]

        # 增量/差异备份在 mongodump 无原生支持，统一回退为全量
        note = ""
        if backup_type.value in ("incremental", "differential"):
            note = ("MongoDB 不支持增量/差异逻辑备份，已回退为全量备份；"
                    "建议改用 oplog 重放或时间点恢复(PITR)方案。")

        # 4. 执行命令
        start = __import__("time").time()
        res = self._run(cmd)
        duration = __import__("time").time() - start

        # 5. 按 returncode 判定结果
        if res["returncode"] != 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=target_dir if os.path.isdir(target_dir) else None,
                duration_sec=duration,
                stdout=res["stdout"], stderr=res["stderr"],
                message="mongodump 执行失败(返回码=%s)" % res["returncode"])

        # 6. 产物落盘形态
        #    目录格式：--out 目录 → 打包为单文件 .tar.gz（与远端对称）
        #    归档格式：直接使用 --archive 产出的单文件
        if is_dir_fmt:
            out_path = os.path.join(out_dir, "%s.tar.gz" % ts)
            self._pack_dir_tar_gz(target_dir, out_path)
            shutil.rmtree(target_dir, ignore_errors=True)
            final_path = out_path
            size_bytes = os.path.getsize(out_path)
        else:
            final_path = archive_path
            size_bytes = (os.path.getsize(archive_path)
                          if archive_path and os.path.isfile(archive_path) else 0)

        msg = "mongodump 全量备份成功(%s)；密码以 --password 参数传入命令行(mongo 惯例)。" \
              % (fmt.get("label") or "archive")
        if note:
            msg = note + " " + msg

        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=final_path, size_bytes=size_bytes,
            duration_sec=duration,
            stdout=res["stdout"], stderr=res["stderr"],
            simulated=False, checksum="",
            message=msg)

    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        """执行 MongoDB 逻辑恢复。

        仿真检测 → 客户端检测 → 构造 mongorestore 命令 → 执行 → 按 returncode 判定。
        """
        if self.task.get("demo_only"):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")

        # 跨主机恢复：SFTP 推归档 + 远端 mongorestore
        target_host_info = kwargs.get("target_host_info")
        if target_host_info:
            return self._try_cross_host_restore(backup_path, target_host_info,
                                                 kwargs.get("target_db") or "")

        # 1. 客户端检测
        ok, detail = self.check_client()
        if not ok:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="MongoDB 客户端检测失败: " + detail)

        # 3. 构造 mongorestore 命令
        host = self.task.get("host")
        port = int(self.task.get("port") or 27017)
        username = self.task.get("username") or ""
        password = self.task.get("password") or ""
        db_name = self.task.get("db_name") or ""
        target_db = kwargs.get("target_db") or db_name
        compress = int(self.task.get("compress") or 0)

        is_archive = (
            str(backup_path).endswith(".archive")
            or str(backup_path).endswith(".archive.gz")
            or str(backup_path).endswith(".archive.zst")
        )
        # 目录格式产物（mongodump --out 打包的 tar.gz）：解开后按目录恢复
        tmp_dir = ""
        if str(backup_path).endswith((".tar.gz", ".tgz")):
            import tempfile
            tmp_dir = tempfile.mkdtemp(prefix="mongodir_")
            self._untar_to_dir(backup_path, tmp_dir)
            is_archive = False
            restore_archive = tmp_dir
        # 外部压缩的归档需先解压再喂给 mongorestore --archive
        elif str(backup_path).endswith(".archive.zst"):
            import tempfile
            tmp = tempfile.NamedTemporaryFile(suffix=".archive", delete=False)
            tmp_path = tmp.name
            tmp.close()
            dec = self.pipe_decompress("zstd")
            rc = subprocess.run(dec + [backup_path, tmp_path])
            if rc.returncode != 0:
                os.unlink(tmp_path)
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message="MongoDB 备份解压 zstd 失败(rc=%s)" % rc.returncode)
            restore_archive = tmp_path
        elif str(backup_path).endswith(".archive.gz"):
            # 兼容性：历史远程 gzip 压缩归档（升级前产物）
            import tempfile
            tmp = tempfile.NamedTemporaryFile(suffix=".archive", delete=False)
            tmp_path = tmp.name
            tmp.close()
            dec = self.pipe_decompress("gzip")
            rc = subprocess.run(dec + [backup_path, tmp_path])
            if rc.returncode != 0:
                os.unlink(tmp_path)
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message="MongoDB 备份解压 gzip 失败(rc=%s)" % rc.returncode)
            restore_archive = tmp_path
        else:
            restore_archive = backup_path

        mongorestore_bin = self._resolve_local_tool("mongorestore")
        cmd = [
            mongorestore_bin,
            "--host", str(host),
            "--port", str(port),
            "--username", str(username),
            "--password", str(password),
        ]
        if is_archive:
            # 2026-11-13 真机暴露：归档（--archive）模式下 mongorestore **忽略 --db**，
            # 归档内的 namespace 是源库（e2e_mongo_t.t1），因此指定目标库后
            # 数据仍写回源库、并与已有 _id 冲突 → "2 failures"，而 rc 依然是 0，
            # 平台就报了"恢复成功、目标库却 0 集合"。
            # 正确做法：用 --nsFrom/--nsTo 做 namespace 重命名（mongorestore 4.2+）。
            src_db = db_name or target_db
            if target_db and src_db and target_db != src_db:
                cmd += ["--nsFrom=%s.*" % src_db, "--nsTo=%s.*" % target_db]
            cmd += ["--drop", "--archive=%s" % restore_archive]
        else:
            cmd += ["--db", str(target_db), "--drop", restore_archive]

        # 恢复选项细化：oplog 时点恢复（需求「Mongo oplog 时点」）。
        # mongodump --oplog 产物需 --oplogReplay；--oplogLimit 用 BSON timestamp
        # "<seconds>:<ordinal>" 截断到指定时点。两者必须由调用方显式指定，
        # 平台不猜测时点（诚实边界：需配合备份时开启 --oplog）。
        oplog_replay = bool(kwargs.get("oplog_replay"))
        oplog_limit = str(kwargs.get("oplog_limit") or "").strip()
        if oplog_replay or oplog_limit:
            # mongorestore 硬约束：--oplogReplay 不能与 --nsFrom/--nsTo 同用
            # （官方报错 "cannot use --oplogReplay with namespace renames specified"）。
            # 异名库 + 时点恢复是语义冲突，必须在构造命令前显式拒绝，而不是
            # 发出一条必然失败的命令让用户看 rc=1。正确做法：恢复到源同名库
            # 做 oplog 回放，需要异名时再在库内 rename collection。
            if is_archive and target_db and db_name and target_db != db_name:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message=("Mongo oplog 时点恢复不支持异名库：mongorestore 的 "
                             "--oplogReplay 与 --nsFrom/--nsTo 互斥。请先恢复到"
                             "源同名库 %s 做时点回放，再按需 rename collection；"
                             "或将备份与恢复目标库设为同名。" % db_name))
            if not re.match(r"^\d+(:\d+)?$", oplog_limit or "0"):
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message="oplog_limit 格式须为 <seconds> 或 <seconds>:<ordinal>"
                            "（BSON 时间戳，如 1700000000:1）")
            cmd.append("--oplogReplay")
            if oplog_limit:
                cmd += ["--oplogLimit", oplog_limit]
        cmd = self._build_auth_args(cmd)

        # 4. 执行命令（目录格式用完即清理临时解压目录）
        start = __import__("time").time()
        try:
            res = self._run(cmd)
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        duration = __import__("time").time() - start

        # 5. 按 returncode + 输出统计判定结果
        #    mongorestore 在"文档全部写入失败"（例如 _id 冲突）时 **rc 仍为 0**，
        #    只看返回码会漏判成成功（真机实测：0 成功 / 2 失败，平台报 success）。
        if res["returncode"] != 0:
            _err = ((res.get("stderr") or "") + (res.get("stdout") or "")).strip()
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, duration_sec=duration,
                stdout=res["stdout"], stderr=res["stderr"],
                message=("mongorestore 执行失败(返回码=%s)%s"
                         % (res["returncode"],
                            ("：" + _err[-400:]) if _err else
                            "：客户端没有输出（检查 mongorestore 是否可用/权限）")))

        combined = (res["stdout"] or "") + (res["stderr"] or "")
        failed_docs = 0
        ok_docs = 0
        for mt in re.finditer(r"(\d+)\s+document\(s\)\s+failed to restore", combined):
            failed_docs = max(failed_docs, int(mt.group(1)))
        for mt in re.finditer(r"(\d+)\s+document\(s\)\s+restored successfully", combined):
            ok_docs += int(mt.group(1))
        if failed_docs > 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, duration_sec=duration,
                stdout=res["stdout"], stderr=res["stderr"],
                message=("MongoDB 恢复失败：%d 个文档写入失败（成功 %d 个）。"
                         "常见原因：目标库已有同 _id 文档，或归档内 namespace "
                         "与目标库不匹配。" % (failed_docs, ok_docs)))

        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=backup_path, duration_sec=duration,
            stdout=res["stdout"], stderr=res["stderr"],
            simulated=False, checksum="",
            message=("mongorestore 恢复成功：目标库=%s，成功写入 %d 个文档"
                     "（密码以 --password 参数传入命令行，mongo 惯例）。"
                     % (target_db, ok_docs)))

    def list_databases(self) -> list:
        """列出可备份的数据库名。

        mongosh/mongo 列举库较为复杂，此处简化返回空列表。
        """
        return []

    # ---------------- 深度校验：mongorestore --dryRun ----------------
    def verify_record(self, record: dict, options: dict = None):
        """文件级校验 + 目标机 `mongorestore --dryRun`（只解析不入库）。"""
        base = super().verify_record(record, options)
        if not base.success:
            return base
        path = record.get("backup_path") or record.get("output_path") or ""
        deep = self._verify_archive_dryrun(path)
        return deep or base

    def _verify_archive_dryrun(self, backup_path: str):
        """把归档推到目标机，用 mongorestore --dryRun 真解析一遍。

        返回 BackupResult；环境不具备（无 SSH/无 mongorestore/版本 <4.4/
        zstd 归档）时返回 None，由调用方用文件级结论兜底。
        """
        import os as _os
        import shlex as _sh

        from core import remote_dump as _rd
        from core.engines.file import _ssh_exec_pipe

        p = str(backup_path or "")
        lower = p.lower()
        if not _os.path.isfile(p):
            return None
        if lower.endswith(".zst"):
            return None          # mongorestore 不认 zstd 归档，不做假校验
        gzip_flag = " --gzip" if lower.endswith(".gz") else ""
        ssh_host = _rd.resolve_ssh_host(self.task)
        if not ssh_host:
            return None
        tool = _rd.resolve_remote_tool(ssh_host, "mongorestore") or ""
        if not tool:
            return None
        client = _rd._connect(ssh_host)
        tmp = ""
        try:
            size = _os.path.getsize(p)
            stage, _warn = _rd.prepare_stage(
                client, self.task, "mongo_verify",
                label="Mongo 归档深度校验", need_bytes=int(size * 1.2))
            tmp = _os.path.join(stage, "verify_%s%s" % (
                self._timestamp(), _os.path.splitext(p)[1]))
            _rd.sftp_put_resumable(client, p, tmp, label="Mongo 归档推送")
            inner = ("%s --dryRun --archive=%s%s" % (tool, _sh.quote(tmp),
                                                     gzip_flag))
            out, err, rc = _ssh_exec_pipe(
                client, _rd._wrap_login(inner), timeout=7200)
            blob = ((out.decode("utf-8", "replace") if isinstance(out, bytes)
                     else str(out or ""))
                    + (err.decode("utf-8", "replace") if isinstance(err, bytes)
                       else str(err or "")))
            low = blob.lower()
            if "unknown option" in low or "unrecognized" in low:
                return BackupResult(
                    success=True, status=BackupStatus.SUCCESS, verified=True,
                    message=("MongoDB 归档结构校验通过；**未做深度校验**：目标机 "
                             "mongorestore 版本过低（--dryRun 需 4.4+），"
                             "建议升级 mongodb-database-tools"))
            if rc != 0 or "error" in low:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=("MongoDB 归档深度校验失败（mongorestore --dryRun，"
                             "rc=%s）：%s" % (rc, blob[-400:])))
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, verified=True,
                message=("MongoDB 归档深度校验通过：mongorestore --dryRun 已成功"
                         "解析归档（未写入任何数据）"))
        except Exception as exc:  # noqa: BLE001 - 环境不具备则降级
            self.logger.warning("[%s] Mongo 深度校验不可用，降级文件级: %s",
                                self.task_name, str(exc)[:160])
            return None
        finally:
            try:
                if tmp:
                    _ssh_exec_pipe(client, _rd._wrap_login(
                        "rm -f " + _sh.quote(tmp)), timeout=120)
            except Exception:  # noqa: BLE001
                pass
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

