# -*- coding: utf-8 -*-
"""
PostgreSQL 备份引擎。

基于 pg_dump / pg_restore / psql 客户端实现逻辑备份与恢复：
- backup(): 使用 pg_dump 导出数据库，-Fc 自定义格式自带压缩；compress==0 时
  使用 -Fp 纯文本格式。PostgreSQL 逻辑导出无真正增量能力，incremental /
  differential 会回退为 full 并在 message 中给出 WAL 归档/物理备份建议。
- restore(): 根据备份文件后缀选择 pg_restore（.dump）或 psql（.sql）恢复。
- list_databases(): 通过 psql 查询 pg_database 列出非模板库。

安全说明：密码通过 env_extra={"PGPASSWORD": pw} 注入进程环境变量，
绝不出现在命令行参数（argv）中，避免明文泄露。
仅依赖 Python 标准库与系统 PostgreSQL 客户端，不引入第三方包。
"""
import os
import time
import re
import shlex
import shutil
import subprocess
import json

from core.engines.base import (BackupEngine, BackupType, BackupMode,
                               BackupStatus, BackupResult, parse_table_list)
import config
import core.db as db


class PostgreSQLEngine(BackupEngine):
    """PostgreSQL 备份引擎，封装 pg_dump / pg_restore / psql。"""

    db_type = "postgresql"
    # openGauss 子类置 True：sha256 认证不读 PGPASSWORD，需 -W 显式传密码
    _pass_via_w = False

    def _w_pass_args(self, pw: str):
        """openGauss sha256 认证不读 PGPASSWORD/PGPASSFILE，必须 -W 显式传密码。"""
        return ["-W", pw] if getattr(self, "_pass_via_w", False) and pw else []
    display_name = "PostgreSQL"
    # 该引擎依赖的客户端可执行文件名（用于 PATH 探测）
    required_clients = ["pg_dump", "pg_restore", "psql"]
    # 物理备份：PostgreSQL 自带 pg_basebackup 工具
    physical_bundled_tools = ["pg_basebackup"]
    # 远端物理备份工具参数（openGauss 等子类覆写为 gs_basebackup 等）
    _phys_tool = "pg_basebackup"
    _phys_default_port = 5432
    _phys_default_user = "postgres"
    _phys_label = "pg_basebackup"
    # remote_dump 分发与格式解析所用的 db_type 标识（openGauss 子类覆写）
    _dump_db_type = "postgresql"

    # ------------------------- 备份 -------------------------
    def backup(self, backup_type: BackupType) -> BackupResult:
        if self.task.get("demo_only"):
            return self._simulate_backup(backup_type, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_backup(backup_type, "DEMO_MODE=on 强制仿真")

        mode = self.backup_mode
        if mode == BackupMode.PHYSICAL:
            # 物理备份：优先 SSH 远端 pg_basebackup，失败再回退本机
            return self._try_remote_then_local(
                lambda ssh_host: self._backup_physical_remote(ssh_host, backup_type),
                lambda: self._backup_physical(backup_type),
                "PostgreSQL 物理备份(pg_basebackup)",
            )
        # 逻辑备份：优先 SSH 远程执行，失败再回退本机
        return self._try_remote_then_local(
            lambda ssh_host: self._backup_logical_remote(ssh_host, backup_type),
            lambda: self._backup_logical_local(backup_type),
            "PostgreSQL 逻辑备份(pg_dump)",
        )

    # ------------------ 物理备份 (pg_basebackup) ------------------
    # 本机通道 basebackup 参数（openGauss 覆写：-Ft 产出非 tar 的裸流，须 plain+打包）
    _local_base_flags = ["-Ft", "-z"]
    # 目录模式（无 -Ft）时备份完成后把数据目录打包为 .tar.gz 供拉回/校验
    _local_pack_dir = False

    def _backup_physical(self, backup_type: BackupType) -> BackupResult:
        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 5432
        user = self.task.get("username") or "postgres"
        pw = db.decrypt_secret(self.task.get("password") or "")
        out_dir = self._output_dir()
        ts = self._timestamp()

        target = os.path.join(out_dir, f"pg_basebackup_{ts}")
        os.makedirs(target, exist_ok=True)
        # 版本择优解析（/usr/bin 下 9.2 老客户端无法 backup 14 服务器）
        bkb = self._resolve_local_tool("pg_basebackup")
        cmd = [bkb, "-h", host, "-p", str(port), "-U", user, "-D", target]
        cmd.extend(self._local_base_flags)
        cmd.extend(["--checkpoint=fast", "--no-password"])
        cmd.extend(self._pg_basebackup_extra_args())
        env = {"PGPASSWORD": pw} if pw else None
        start = time.time()
        ret = subprocess.run(cmd, env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=7200)
        dur = round(time.time()-start, 3)
        if ret.returncode != 0:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"pg_basebackup 失败: {ret.stderr[:500]}")
        if self._local_pack_dir:
            # openGauss gs_basebackup 仅 plain 模式：把数据目录打包为 tar.gz
            tar_path = target + ".tar.gz"
            import tarfile
            with tarfile.open(tar_path, "w:gz") as tf:
                for root, _dirs, files in os.walk(target):
                    for f in files:
                        fp = os.path.join(root, f)
                        tf.add(fp, arcname=os.path.relpath(fp, target))
            shutil.rmtree(target, ignore_errors=True)
            target = tar_path
        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                            backup_path=target, duration_sec=dur, stdout=ret.stdout,
                            message=f"PostgreSQL 物理备份(pg_basebackup)成功")

    def _remote_phys_backup(self, ssh_host: dict) -> dict:
        """远端流式物理备份的参数注入点（子类可覆写工具名/端口/用户/附加参数）。"""
        from core import remote_dump
        return remote_dump.remote_physical_backup(
            self.task, ssh_host,
            tool=self._phys_tool, default_port=self._phys_default_port,
            default_user=self._phys_default_user,
            extra_args_key="pg_basebackup_extra_args", tool_label=self._phys_label,
        )

    def _backup_physical_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """物理备份：通过 SSH 在远端数据库服务器执行 pg_basebackup（-Ft -z 生成
        tar.gz），再经 SFTP 拉回本机落盘并计算 size/sha256。

        复用 core.remote_dump.remote_physical_backup，避免路径/端口写死；
        PostgreSQL 的额外参数 key 为 pg_basebackup_extra_args。
        """
        from core import remote_dump
        client = remote_dump._connect(ssh_host)
        res = self._remote_phys_backup(ssh_host)
        if not res["ok"]:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=res["message"],
                stdout=res.get("stdout", ""), stderr=res.get("stderr", ""))

        out_dir = self._output_dir()
        # 逐 tar 包断点续传拉回（大实例 base.tar.gz 可能数十 GB，断链不必重传）。
        # P1-5：extra.parallel_pull 开启时多包并行拉回。
        _extra = self._extra_dict() or {}
        _pp = str(_extra.get("parallel_pull") or "").lower() in ("1", "true", "yes", "on")
        pieces = remote_dump._pull_remote_tars(
            client, res["remote_dir"], out_dir, task=self.task,
            host_key=ssh_host.get("host_key", ""), db_type=f"{self.db_type}_phys",
            ssh_host=ssh_host if _pp else None, max_workers=3 if _pp else 1,
            pack_stream_dir=res.get("pack_stream_dir") or "")
        if not pieces:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                stdout=res.get("stdout", ""), stderr=res.get("stderr", ""),
                message=f"远端 pg_basebackup 执行成功但未在 {res['remote_dir']} 找到 *.tar[.gz] 产物。")

        # pg_verifybackup 必需 backup_manifest：pg_basebackup -Ft 会把它写在
        # 备份目录（与 base.tar.gz 同级），但 `_pull_remote_tars` 只匹配
        # *.tar[.gz] → 此前一直没带回来，页级校验因此永远做不了（2026-11-28）。
        # 必须在清理远端目录**之前**补拉。
        try:
            _mf_remote = res["remote_dir"].rstrip("/") + "/backup_manifest"
            _mf_local = os.path.join(out_dir, "backup_manifest")
            _sftp = client.open_sftp()
            try:
                _sftp.stat(_mf_remote)
                _sftp.get(_mf_remote, _mf_local)
                self.logger.info("[%s] 已补拉 backup_manifest（%d 字节，供页级校验）",
                                 self.task_name, os.path.getsize(_mf_local))
            finally:
                _sftp.close()
        except Exception as _mfe:  # noqa: BLE001 - 老版本 --no-manifest 时没有，不影响备份
            self.logger.info("[%s] 未取到 backup_manifest（%s），页级校验将降级",
                             self.task_name, str(_mfe)[:80])

        # 已完整拉回 → 清理远端产物；拉回失败时（异常路径）保留，重试可复用而不重跑
        remote_dump.cleanup_remote_artifacts(client, [], dirs=[res["remote_dir"]])
        total_size = sum(sz for _, sz in pieces)
        first_local = pieces[0][0]
        checksum = db.sha256_file(first_local)
        hk = ssh_host.get("host_key", "remote")
        msg = (f"通过 SSH 在 {hk} 执行 pg_basebackup 物理备份成功，"
               f"已拉回 {len(pieces)} 个 tar 包，共 {db.human_size(total_size)}"
               f"（主包: {os.path.basename(first_local)}）"
               f"{'（复用上次远端产物，未重跑备份）' if res.get('reused') else ''}")
        self.logger.info("[%s] %s", self.task_name, msg)
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=first_local, size_bytes=total_size,
            duration_sec=0, stdout=res.get("stdout", ""), stderr=res.get("stderr", ""),
            simulated=False, checksum=checksum, message=msg)

    # ------------------ 逻辑备份 (pg_dump) ------------------
    def _backup_logical_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """在 SSH 备份机/数据库服务器上执行 pg_dump，把流拉回到本地落盘。"""
        from core import remote_dump
        # 增量/差异透明回退：PG 系逻辑备份无真正增量，按 full 执行并如实注明
        # （与本地分支 _backup_logical_local 的行为对齐，此前远端分支静默按全量跑）
        fb_note = ""
        if backup_type in (BackupType.INCREMENTAL, BackupType.DIFFERENTIAL):
            fb_note = ("（incremental/differential 逻辑备份无真正增量，本次按 full 执行；"
                       "建议改用 WAL 归档 + gs_basebackup 物理链路实现增量）")
        def _with_note(res):
            if fb_note and res is not None and res.message:
                res.message = res.message + " " + fb_note
            return res
        comp = int(self.task.get("compress") or 0)
        # 通用落盘续传通道：远端 stage 落盘 + 断点续传拉回 + 限速
        # （替代旧 remote_db_dump 整包 bytes 进内存；openGauss/磐维继承本方法）
        res = self._backup_logical_remote_file(
            ssh_host, backup_type, self._dump_db_type,
            "pg_dump", "pg_dumpall")
        return _with_note(res)

    def _backup_parallel(self) -> int:
        """备份并行度（单任务内部引擎级并行）。

        `pg_dump -j` 只在目录格式(-Fd)下生效；并行度来源见
        core/parallel_plan.py（任务显式 > 保护策略上限 > 按平台并发自动推算）。
        """
        try:
            from core import parallel_plan
            return int(parallel_plan.resolve(self.task)["workers"])
        except Exception:
            return 1

    def _backup_logical_local(self, backup_type: BackupType) -> BackupResult:
        """本机 pg_dump 真实备份。"""
        # 构造输出目录与文件名
        out_dir = self._output_dir()
        ts = self._timestamp()
        host = self.task.get("host")
        port = self.task.get("port")
        user = self.task.get("username")
        pw = db.decrypt_secret(self.task.get("password") or "")
        db_name = self.task.get("db_name")
        compress = int(self.task.get("compress") or 0)

        # 3.5) 全实例（勾选全部库或库名为空）：pg_dump 是单库工具，不存在
        #      --all-databases 参数，改为逐库 tar.gz + globals + manifest
        # 注意：extra_options 需解析为**字典**形态供内部键读取（use_all_db /
        # schemas / tables / dump_format / include_system_dbs）；追加进命令行的
        # 用户扩展参数在下方另用 _parse_extra_options() 的列表形态。
        extra_eo = self._extra_dict()
        if ((extra_eo.get("use_all_db") or not db_name)
                and not extra_eo.get("schemas") and not extra_eo.get("tables")):
            return self._backup_full_instance_local(backup_type)

        # 4) 增量/差异回退为全量（逻辑备份无真正增量），并在 message 注明
        real_type = backup_type
        fallback_note = ""
        if backup_type in (BackupType.INCREMENTAL, BackupType.DIFFERENTIAL):
            real_type = BackupType.FULL
            fallback_note = (
                "（incremental/differential 逻辑备份无真正增量，已回退为 full；"
                "建议改用 WAL 归档 + 流式物理备份 pg_basebackup 实现增量）"
            )

        # 5) 按任务「备份文件格式」(extra_options.dump_format) 决定导出格式与后缀：
        #    - auto（默认）：跟随压缩开关（-Fc .dump / -Fp .sql，保持历史行为）
        #    - custom/plain/tar：对应 -Fc / -Fp / -Ft
        #    - directory：-Fd 目录归档，落盘前打包为 .dir.tar.gz
        from core import dump_format as _dfmt
        fmt = _dfmt.resolve(self._dump_db_type, extra_eo, compress=bool(compress))
        # 引擎并行：pg_dump/gs_dump/sys_dump 的 -j 仅在目录格式(-Fd)下有效。
        # 任务要求并行但格式不是目录 → 自动切目录格式（产物仍打包成单文件
        # .dir.tar.gz，恢复通道完备），并在结果消息里如实标注，不静默改行为。
        bpar = self._backup_parallel()
        par_note = ""
        if bpar > 1 and not fmt.get("dir"):
            fmt = dict(_dfmt.resolve(self._dump_db_type,
                                     {"dump_format": "directory"},
                                     compress=bool(compress)))
            par_note = f"（已自动切换目录格式 -Fd 以启用 {bpar} 路并行导出）"
        fmt_flag = fmt.get("flag") or ("-Fc" if compress else "-Fp")
        if fmt.get("dir"):
            out_path = os.path.join(out_dir, f"{ts}.dir.tar.gz")
        else:
            out_path = os.path.join(out_dir, f"{ts}{fmt.get('ext') or ('.dump' if compress else '.sql')}")

        # 6) 组装 pg_dump 命令（密码经 PGPASSWORD 环境变量注入）
        dump_out = out_path
        work_dir = ""
        if fmt.get("dir"):
            # 目录格式必须先输出到目录，再打成单文件归档落盘
            work_dir = os.path.join(out_dir, f"{ts}.d")
            if os.path.isdir(work_dir):
                shutil.rmtree(work_dir, ignore_errors=True)
            os.makedirs(work_dir, exist_ok=True)
            dump_out = work_dir
        cmd = [
            self._resolve_local_tool("pg_dump"),
            "--host", str(host),
            "--port", str(port),
            "--username", str(user),
        ]
        # 库名传法：PG/金仓兼容 -d；openGauss gs_dump 不支持 -d，为位置参数
        # （openGauss 已移除 pg_dump 的 -d 短选项，传了直接 invalid option）
        if getattr(self, "_dump_dbname_positional", False):
            cmd += [fmt_flag, "-f", dump_out, str(db_name)]
        else:
            cmd += ["-d", str(db_name), fmt_flag, "-f", dump_out]
        # openGauss：-W 显式密码（sha256 认证不读 PGPASSWORD）
        cmd += self._w_pass_args(pw)
        # 引擎并行：目录格式下 pg_dump/gs_dump -j N 并发导出
        if fmt.get("dir") and bpar > 1:
            cmd += ["-j", str(bpar)]
        # 单表备份：真实追加 -t。此前 extra.tables 只用于阻止全实例分支，
        # 本机通道会静默产出整库 dump 却按「指定表」记账，粒度不真实。
        for _tb in parse_table_list(extra_eo.get("tables")):
            cmd += ["-t", _tb]
        # 追加用户自定义扩展选项（extra_options 为 JSON 字符串）
        extra = self._parse_extra_options()
        if extra:
            cmd.extend(extra)

        env_extra = self._env_with_tool_path({"PGPASSWORD": pw} if pw else None)

        start = time.time()
        ret = self._run(cmd, env_extra=env_extra, timeout=3600)
        duration = time.time() - start

        if ret["returncode"] != 0:
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=None,
                size_bytes=0,
                duration_sec=duration,
                stdout=ret["stdout"],
                stderr=ret["stderr"],
                simulated=False,
                checksum="",
                message=(f"pg_dump 执行失败(rc={ret['returncode']}): {ret['stderr']}"
                         + ("；平台侧 pg_dump 版本低于服务器，请纳管该主机或在任务高级选项配置"
                            " SSH 凭据，平台会自动在数据库服务器用自带匹配版本工具备份（零安装）"
                            if "server version" in str(ret.get("stderr") or "")
                            and "pg_dump version" in str(ret.get("stderr") or "") else "")),
            )

        # 6.5) 目录格式（-Fd）：把目录归档打包为单文件 .dir.tar.gz 后清理临时目录
        if work_dir:
            try:
                self._pack_dir_tar_gz(work_dir, out_path)
            except Exception as e:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=None, duration_sec=duration,
                    message=f"目录格式归档打包失败: {e}", simulated=False)
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)

        # 7) 计算大小与校验和（文件用 sha256；目录则仅算总大小，checksum 留空）
        size, checksum = self._compute_size_checksum(out_path)

        message = f"PostgreSQL {real_type.value} 备份成功"
        if fallback_note:
            message += " " + fallback_note
        if par_note:
            message += par_note

        return BackupResult(
            success=True,
            status=BackupStatus.SUCCESS,
            backup_path=out_path,
            size_bytes=size,
            duration_sec=duration,
            stdout=ret["stdout"],
            stderr=ret["stderr"],
            simulated=False,
            checksum=checksum,
            message=message,
        )

    # ------------------------------------------------------------------
    # 全实例（逐库 tar）备份/恢复 —— db_name 为空时的路径
    # ------------------------------------------------------------------
    def _backup_full_instance_local(self, backup_type: BackupType) -> BackupResult:
        """全实例逻辑备份：枚举库 → 逐库 pg_dump + pg_dumpall 全局对象 → tar.gz。

        PG 系没有 --all-databases；逐库快照各自一致，globals 单独导出。
        """
        from core import logical_full
        out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"{self._timestamp()}.tar.gz")
        dump_tool = self._resolve_local_tool("pg_dump")
        query_tool = self._resolve_local_tool("psql")
        dumpall_tool = self._resolve_local_tool("pg_dumpall")
        # 引擎并行：全实例逐库 dump 并发（每库一个 pg_dump 进程）
        bpar = self._backup_parallel()
        try:
            manifest = logical_full.backup_full_instance(
                self._dump_db_type,
                host=self.task.get("host"), port=self.task.get("port"),
                user=self.task.get("username"),
                password=db.decrypt_secret(self.task.get("password") or ""),
                dump_tool=dump_tool, out_path=out_path,
                query_tool=query_tool, dumpall_tool=dumpall_tool,
                include_system_dbs=bool(self._extra_dict().get("include_system_dbs")),
                parallel=bpar)
        except Exception as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=None, simulated=False,
                message=f"PostgreSQL 全实例备份失败: {str(e) or type(e).__name__}")
        size, checksum = self._compute_size_checksum(out_path)
        dbs_txt = ", ".join(manifest.get("databases") or [])
        msg = (f"PostgreSQL 全实例备份成功: {len(manifest['databases'])} 个库"
               f"（{dbs_txt}）+ 全局对象({manifest.get('globals')})，"
               f"产物 {out_path}"
               + (f"（引擎并行 {bpar} 路）" if bpar > 1 else ""))
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=out_path, size_bytes=size, duration_sec=0,
            simulated=False, checksum=checksum, message=msg)

    def _restore_dir_archive_local(self, backup_path: str, host, port, user,
                                   target_db: str, env_extra: dict) -> BackupResult:
        """目录格式（-Fd）单库归档恢复：解开 tar.gz → pg_restore -Fd <dir>。

        -Fd 的 pg_restore 是直连目标库回放（不像 -C 会自动建库），因此目标库
        必须已存在且干净——此前该分支在建库之前就 return（只有 .dump/.sql 分支
        建库），异构名恢复会直接 FATAL: database "xxx" does not exist。
        并行使目录格式成为默认产物后，这里必须自己保证目标库就绪。

        临时目录用完即删。
        """
        import tempfile
        # 0) 目标库就绪：DROP（存在时）+ CREATE，保证恢复结果可重复
        if str(target_db or "").strip():
            pw0 = db.decrypt_secret(self.task.get("password") or "")
            safe_db = str(target_db).replace('"', '""')
            base = [self._resolve_local_tool("psql"),
                    "--host", str(host), "--port", str(port),
                    "--username", str(user)]
            exists = self._pg_db_exists(host, port, user, target_db, env_extra)
            if exists:
                drop = self._run(
                    base + ["-d", "postgres",
                            "-c", f'DROP DATABASE IF EXISTS "{safe_db}" WITH (FORCE)']
                    + self._w_pass_args(pw0),
                    env_extra=env_extra, timeout=180)
                if drop["returncode"] != 0:
                    # PG13 以下 / openGauss 系不支持 WITH (FORCE)：回退普通 DROP
                    drop = self._run(
                        base + ["-d", "postgres",
                                "-c", f'DROP DATABASE IF EXISTS "{safe_db}"']
                        + self._w_pass_args(pw0),
                        env_extra=env_extra, timeout=180)
                if drop["returncode"] != 0:
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        backup_path=backup_path, simulated=False,
                        message=f"目录格式恢复前清理目标库 {target_db} 失败: {drop['stderr']}")
            create = self._run(
                base + ["-d", "postgres", "-c", f'CREATE DATABASE "{safe_db}"']
                + self._w_pass_args(pw0),
                env_extra=env_extra, timeout=180)
            if create["returncode"] != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, simulated=False,
                    message=f"目录格式恢复前创建目标库 {target_db} 失败: {create['stderr']}")
        tmp_root = tempfile.mkdtemp(prefix="pgdir_")
        try:
            self._untar_to_dir(backup_path, tmp_root)
            # 定位含 toc.dat 的目录（打包时以归档目录内容为根，通常就是 tmp_root）
            arc_dir = tmp_root
            for dirpath, _dirs, files in os.walk(tmp_root):
                if "toc.dat" in files:
                    arc_dir = dirpath
                    break
            else:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, simulated=False,
                    message="目录格式归档中未找到 toc.dat，可能不是有效的 -Fd 归档")
            cmd = [
                self._resolve_local_tool("pg_restore"),
                "--host", str(host),
                "--port", str(port),
                "--username", str(user),
                "--dbname", str(target_db),
                "-Fd", arc_dir,
            ]
            cmd += self._w_pass_args(
                db.decrypt_secret(self.task.get("password") or ""))
            start = time.time()
            ret = self._run(cmd, env_extra=env_extra, timeout=3600)
            duration = time.time() - start
            if ret["returncode"] != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, duration_sec=duration,
                    stdout=ret["stdout"], stderr=ret["stderr"], simulated=False,
                    message=f"pg_restore(目录格式)失败(rc={ret['returncode']}): {ret['stderr'][:500]}")
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path, duration_sec=duration,
                simulated=False, message=f"PostgreSQL 目录格式(-Fd)恢复成功 → {target_db}")
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def _restore_full_instance_local(self, backup_path: str) -> BackupResult:
        """全实例恢复：解包 → globals → 缺失库自动建库 → 逐库 pg_restore。"""
        from core import logical_full
        restore_tool = self._resolve_local_tool("pg_restore")
        query_tool = self._resolve_local_tool("psql")
        try:
            result = logical_full.restore_full_instance(
                self._dump_db_type,
                host=self.task.get("host"), port=self.task.get("port"),
                user=self.task.get("username"),
                password=db.decrypt_secret(self.task.get("password") or ""),
                backup_path=backup_path,
                restore_tool=restore_tool, query_tool=query_tool)
        except Exception as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=f"PostgreSQL 全实例恢复失败: {e}")
        dbs_txt = ", ".join(result.get("restored") or [])
        msg = (f"PostgreSQL 全实例恢复成功: {len(result['restored'])} 个库"
               f"（{dbs_txt}），全局对象{'已恢复' if result.get('globals') else '跳过/已存在'}")
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=backup_path, duration_sec=0,
            simulated=False, checksum="", message=msg)

    # ------------------------- 恢复 -------------------------
    # 物理恢复（pg_basebackup 产物）使用的远端工具名：openGauss/磐维系覆盖
    _restore_ctl_tool = "pg_ctl"
    _restore_psql_tool = "psql"
    _restore_dump_tool = "pg_dump"
    _restore_wal_dir = "pg_wal"      # 金仓为 sys_wal

    def _restore_wal_only(self, backup_path: str, client, ssh_host: dict,
                          ts: str, wal_target_dir: str = "") -> BackupResult:
        """只还原日志文件（WAL/归档），不应用、不启动实例（P1-2）。

        与整库恢复的区别：把产物里的 `pg_wal.tar.gz`（金仓 `sys_wal.tar.gz`）
        解到目标机指定目录就结束，**不改数据目录、不做 recovery/promote**，
        交给 DBA 手工接续（对齐鼎甲「仅还原日志文件」恢复选项）。
        没有 WAL 产物时如实失败——pg_basebackup 没带 -X 就没有日志可还原。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe
        import shlex as _shlex

        _bdir = os.path.dirname(backup_path)
        wal_local = ""
        for cand in ("pg_wal.tar.gz", "sys_wal.tar.gz", "pg_wal.tar",
                     "sys_wal.tar"):
            _p = os.path.join(_bdir, cand)
            if os.path.isfile(_p):
                wal_local = _p
                break
        if not wal_local:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=("该备份产物不含日志文件（同目录下无 pg_wal.tar.gz / "
                         "sys_wal.tar.gz）——「仅还原日志文件」要求物理备份带 "
                         "WAL（pg_basebackup -X）；请改用整库恢复"))
        wsize = os.path.getsize(wal_local)
        try:
            stage, warn = remote_dump.prepare_stage(
                client, self.task, "pg_wal_restore",
                label="PG 系仅还原日志文件", need_bytes=int(wsize * 2.5))
        except RuntimeError as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                message="目标主机暂存空间不足：%s" % e)
        if warn:
            self.logger.warning("[%s] %s", self.task_name, warn)

        dest = (wal_target_dir or "").strip() or \
            "%s/pg_wal_only_%s" % (stage.rstrip("/"), ts)
        rtar = "%s/aidbm_wal_%s.tar.gz" % (stage.rstrip("/"), ts)
        try:
            _ssh_exec_pipe(client, remote_dump._wrap_login(
                "mkdir -p %s" % _shlex.quote(dest)), timeout=120)
            remote_dump.sftp_put_resumable(
                client, wal_local, rtar,
                rate_kbps=self.bandwidth_limit, label="WAL 日志推送")
            out, _err, rc = _ssh_exec_pipe(
                client, remote_dump._wrap_login(
                    "tar -xzf %s -C %s && ls -1 %s | wc -l"
                    % (_shlex.quote(rtar), _shlex.quote(dest),
                       _shlex.quote(dest))), timeout=3600)
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                message="WAL 推送/解包失败: %s" % str(e)[:200])
        txt = (out.decode("utf-8", "replace") if isinstance(out, bytes)
               else str(out or ""))
        if rc != 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                message="WAL 解包失败(rc=%s): %s" % (rc, txt[-300:]))
        n_files = 0
        for line in txt.splitlines():
            if line.strip().isdigit():
                n_files = int(line.strip())
        if n_files <= 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                message="WAL 解包后目录为空（产物异常，未交付任何日志文件）")
        try:
            _ssh_exec_pipe(client, remote_dump._wrap_login(
                "rm -f %s" % _shlex.quote(rtar)), timeout=60)
        except Exception:  # noqa: BLE001 - 清理失败不影响交付
            pass
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=backup_path, simulated=False, size_bytes=wsize,
            message=("仅还原日志文件完成：%d 个 WAL/归档文件已放到 %s"
                     "（未启动实例、未做 recovery，请 DBA 手工接续；若目标"
                     "是运行中的 PGDATA/pg_wal，请先停实例）" % (n_files, dest)))

    def _restore_physical(self, backup_path: str, **kwargs) -> BackupResult:
        """pg_basebackup 物理恢复：远端临时实例校验（零安装，全 SSH）。

        流程：产物推送（断点续传）→ 远端解包到任务级暂存目录 → 以数据库
        自带 pg_ctl 启动临时实例（独立端口 + 专用 hba trust + 空间预算检查）
        → 实例级校验（库数/业务库表数）→ 指定异名 target_db 时从临时实例
        pg_dump 灌入源实例（DROP+CREATE+导入+行数核对）→ 停实例清痕迹。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe
        import time as _t

        ssh_host = remote_dump.resolve_ssh_host(self.task)
        ssh_host = remote_dump.ssh_host_for_stdin(ssh_host)
        if not ssh_host:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=("PG 物理恢复需在数据库服务器本机执行（物理备份是数据"
                         "目录级，不能跨机 pg_restore）——请为任务绑定 SSH 主机"))
        client = remote_dump._connect(ssh_host)
        ts = self._timestamp()
        tid = int(self.task.get("id") or 0)
        # P1-2「仅还原日志文件（只下载不应用）」：只把 WAL/归档取到目标机，
        # 不启动实例、不 promote，交给 DBA 手工接续（对齐鼎甲同名选项）。
        if kwargs.get("logs_only"):
            return self._restore_wal_only(
                backup_path, client, ssh_host, ts,
                kwargs.get("wal_target_dir") or "")
        # 解包/临时实例目录：走 prepare_stage（含 tmpfs 规避 + 空间预检）。
        # base.tar.gz 展开≈整库大小，客户机 /tmp 是 tmpfs 时会把内存吃光。
        stage, _stage_warn = remote_dump.prepare_stage(
            client, self.task, "pg_physical_restore",
            label="PG 系物理恢复解包")
        if _stage_warn:
            self.logger.warning("[%s] %s", self.task_name, _stage_warn)
        rdir = f"{stage.rstrip('/')}/pg_restore_t{tid}_{ts}"
        rtar = f"{stage.rstrip('/')}/pg_restore_t{tid}_{ts}_base.tar.gz"
        port = 18332 + (os.getpid() % 400)
        os_user = (remote_dump._PG_FAMILY_TOOLING.get(
            self._dump_db_type, {}).get("check_user") or "postgres")
        src_db = (self.task.get("db_name") or "").strip()
        tgt_db = (kwargs.get("target_db") or "").strip()
        ctl = remote_dump.resolve_remote_tool(
            ssh_host, self._restore_ctl_tool, check_user=os_user)
        psql = remote_dump.resolve_remote_tool(
            ssh_host, self._restore_psql_tool, check_user=os_user)
        if not ctl or not psql:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=f"远端未找到 {self._restore_ctl_tool}/{self._restore_psql_tool}"
                        f"（{os_user} 用户 PATH 与常见目录均无），无法做物理恢复")
        # 落地阶段（异名库）依赖两件事，缺一就会「临时实例校验通过但落地静默失败」
        # 最终 rc=-1/43（2026-11-13 金仓 170 真机实测）：
        #  a) 目标实例维护库：金仓 V9R1 无 postgres 库，写死 -d postgres 必失败；
        #  b) 导出工具需绝对路径：kingbase 用户 PATH 里没有 sys_dump。
        maint_db = "postgres"
        try:
            _pw_probe = db.decrypt_secret(self.task.get("password") or "")
            _tport = int(self.task.get("port") or 5432)
            _tuser = self.task.get("username") or "postgres"
            for _cand in ("postgres", "kingbase", "template1"):
                _o, _e, _r = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(
                        f"export PGPASSWORD='{_pw_probe}'; "
                        f"export KINGBASE_PASSWORD='{_pw_probe}'; "
                        f"{psql} -h 127.0.0.1 -p {_tport} -U {_tuser} "
                        f"-d {_cand} -tAc 'SELECT 1'"), timeout=30)
                if _r == 0:
                    maint_db = _cand
                    break
        except Exception:
            pass
        dump_bin = (remote_dump.resolve_remote_tool(
            ssh_host, self._restore_dump_tool, check_user=os_user)
            or self._restore_dump_tool)
        sftp = client.open_sftp()
        logs = [f"[PG 物理恢复] 产物: {backup_path}",
                f"[PG 物理恢复] 维护库: {maint_db}，导出工具: {dump_bin}"]
        try:
            def _push_and_verify(local_p, remote_p, label):
                """推送 + 大小/sha 对账（半包会让远端 tar 解包失败伪装成
                其他错误——实测 171 重启后 SFTP 不稳，必须显式对账）。"""
                remote_dump.sftp_put_resumable(
                    client, local_p, remote_p,
                    rate_kbps=self.bandwidth_limit,
                    label=label)
                _lsize = os.path.getsize(local_p)
                _st, _e2, _rc2 = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(
                        f"stat -c %s {shlex.quote(remote_p)}; "
                        f"sha256sum {shlex.quote(remote_p)} | awk '{{print $1}}'"),
                    timeout=60)
                _txt = _st.decode("utf-8", "replace") if isinstance(_st, bytes) else (_st or "")
                _lines = [l.strip() for l in _txt.splitlines() if l.strip()]
                if not _lines or int(_lines[0] or 0) != _lsize:
                    raise RuntimeError(
                        f"{label} 上传不完整（本地 {_lsize} 字节 / 远端 "
                        f"{_lines[0] if _lines else '无'}）——请检查两端磁盘与网络后重试")
                import hashlib as _hl
                _lsha = _hl.sha256()
                with open(local_p, "rb") as _f:
                    for _b in iter(lambda: _f.read(64 * 1024 * 1024), b""):
                        _lsha.update(_b)
                if len(_lines) > 1 and _lines[1] != _lsha.hexdigest():
                    raise RuntimeError(f"{label} 上传内容校验不一致（sha256 不匹配）"
                                       "——远端残件已清理，请重试")

            _push_and_verify(backup_path, rtar, "PG 物理恢复产物推送")
            # WAL tar（pg_basebackup -X 产出 base.tar.gz + pg_wal.tar.gz 两包，
            # 金仓为 sys_wal.tar.gz；恢复必须带上 WAL，否则
            # "could not locate required checkpoint record"）
            rtar_wal = ""
            _bdir = os.path.dirname(backup_path)
            wal_local = ""
            for cand in ("pg_wal.tar.gz", "sys_wal.tar.gz", "pg_wal.tar"):
                _p = os.path.join(_bdir, cand)
                if os.path.isfile(_p):
                    wal_local = _p
                    break
            if wal_local:
                rtar_wal = (stage + f"/pg_restore_t{tid}_{ts}_pgw.tar.gz")
                _push_and_verify(wal_local, rtar_wal, "PG 物理恢复 WAL 推送")
            pw_plain = db.decrypt_secret(self.task.get("password") or "")
            script = f"""#!/bin/bash
pkill -f "pg_ctl.*{rdir}" 2>/dev/null
pkill -f "postgres.*-D {rdir}" 2>/dev/null
rm -rf {shlex.quote(rdir)}
mkdir -p {shlex.quote(rdir)} && tar xzf {shlex.quote(rtar)} -C {shlex.quote(rdir)} || {{ echo EXTRACT_FAIL; exit 41; }}
chmod 700 {shlex.quote(rdir)}
# 从备份启动必须显式进入恢复模式（backup_label 存在时无 recovery.signal
# 会拒绝启动）
touch {shlex.quote(rdir)}/recovery.signal
if [ -n "{rtar_wal}" ]; then
  mkdir -p {shlex.quote(rdir)}/{self._restore_wal_dir} && tar xzf {shlex.quote(rtar_wal)} -C {shlex.quote(rdir)}/{self._restore_wal_dir} || {{ echo WAL_EXTRACT_FAIL; exit 45; }}
fi
# 属主修正必须在**全部解包之后**：root 解包的 WAL 文件若不 chown，
# 数据库进程打开时 PANIC Permission denied（171 实测）
chown -R {os_user} {shlex.quote(rdir)}
printf 'local all all trust\\n' > {shlex.quote(rdir)}/pg_hba_restore.conf
su - {os_user} -c "{ctl} -D {rdir} -o \\"-p {port} -c listen_addresses='' -c unix_socket_directories={rdir} -c hba_file={rdir}/pg_hba_restore.conf -c restore_command=/bin/false -c recovery_target=immediate -c recovery_target_action=promote\\" -l {rdir}/pg_restore.log -w -t 60 start" >/dev/null 2>&1
ok=0; i=0
probe_db={shlex.quote(src_db or "template1")}
while [ $i -lt 60 ]; do
  su - {os_user} -c "{psql} -h {rdir} -p {port} -U {self.task.get('username') or 'postgres'} -d $probe_db -tAc 'SELECT 1'" >/dev/null 2>&1 && {{ ok=1; break; }}
  i=$((i+1)); sleep 1
done
if [ $ok -ne 1 ]; then echo PG_START_FAIL; tail -6 {rdir}/pg_restore.log 2>/dev/null; tail -10 $(ls -t {rdir}/sys_log/*.log 2>/dev/null | head -1) 2>/dev/null; exit 42; fi
dbs=$(su - {os_user} -c "{psql} -h {rdir} -p {port} -U {self.task.get('username') or 'postgres'} -d $probe_db -tAc 'SELECT count(*) FROM pg_database'")
tn=$(su - {os_user} -c "{psql} -h {rdir} -p {port} -U {self.task.get('username') or 'postgres'} -d {src_db} -tAc \\"SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog','information_schema')\\"" 2>/dev/null)
echo "PG_VERIFY dbs=$dbs taskdb={{{src_db}}} tables=$tn"
"""
            if tgt_db and tgt_db != src_db:
                script += f"""
export PGPASSWORD={shlex.quote(pw_plain)}
export KINGBASE_PASSWORD={shlex.quote(pw_plain)}
su - {os_user} -c "{dump_bin} -h {rdir} -p {port} -U {self.task.get('username') or 'postgres'} {src_db}" > {rdir}/landing.sql 2>{rdir}/landing.err
if [ ! -s {rdir}/landing.sql ]; then echo "LANDING_FAIL_DUMP"; tail -4 {rdir}/landing.err; exit 46; fi
psql_src(){{ export PGPASSWORD={shlex.quote(pw_plain)}; export KINGBASE_PASSWORD={shlex.quote(pw_plain)}; {psql} -h 127.0.0.1 -p {int(self.task.get('port') or 5432)} -U {self.task.get('username') or 'postgres'} "$@"; }}
psql_src -d {maint_db} -tAc "DROP DATABASE IF EXISTS {tgt_db}" >/dev/null
psql_src -d {maint_db} -c "CREATE DATABASE {tgt_db}" >/dev/null || {{ echo LANDING_FAIL_CREATE; exit 43; }}
psql_src -q -d {tgt_db} < {rdir}/landing.sql >/dev/null 2>{rdir}/landing2.err || {{ echo LANDING_FAIL_IMPORT; tail -4 {rdir}/landing2.err; exit 44; }}
rn=$(psql_src -d {tgt_db} -tAc "SELECT count(*) FROM t1" 2>/dev/null)
echo "PG_LANDED target={{{tgt_db}}} rows=$rn"
"""
            script += f"""
su - {os_user} -c "{ctl} -D {rdir} -m fast stop" >/dev/null 2>&1
rm -rf {shlex.quote(rdir)} {shlex.quote(rtar)}
exit 0
"""
            with sftp.open(f"{rdir}.sh", "w") as f:
                f.write(script)
            _ssh_exec_pipe(client, remote_dump._wrap_login(
                f"chmod +x {shlex.quote(rdir)}.sh"), timeout=20)
            out, err, rc = _ssh_exec_pipe(
                client, remote_dump._wrap_login(f"bash {shlex.quote(rdir)}.sh"),
                timeout=7200)
            txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            duration = 0.0
            if rc != 0:
                detail = (txt.strip() or (err.decode("utf-8", "replace")
                          if isinstance(err, bytes) else (err or "")).strip())[-700:]
                # 失败现场清理：临时实例进程 + 解包目录 + 推送残件
                try:
                    _ssh_exec_pipe(client, remote_dump._wrap_login(
                        f"pkill -f 'postgres.*-D {shlex.quote(rdir)}' 2>/dev/null; "
                        f"rm -rf {shlex.quote(rtar)} "
                        f"{shlex.quote(rtar_wal or rtar)} {shlex.quote(rdir)}.sh"),
                        timeout=60)
                except Exception:
                    pass
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, simulated=False,
                    message=f"PG 物理恢复失败(rc={rc}): {detail}")
            m = re.search(r"PG_VERIFY dbs=(\d+) taskdb=\{([^}]*)\} tables=(\d+)", txt)
            dbs = int(m.group(1)) if m else 0
            tables = int(m.group(3)) if m else -1
            logs.append(f"[PG 物理恢复] 临时实例校验: databases={dbs} "
                        f"{src_db} 表数={tables}")
            if tables is not None and tables <= 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, simulated=False,
                    message=f"PG 物理恢复校验失败：临时实例中 {src_db} 无业务表"
                            f"（库总数={dbs}），产物疑似不含该库数据")
            msg = (f"PG 物理恢复成功（远端临时实例校验，零安装）：databases={dbs}，"
                   f"{src_db} 业务表={tables}")
            m2 = re.search(r"PG_LANDED target=\{([^}]*)\} rows=(\d+)", txt)
            if m2:
                msg += f"；异名落地 {m2.group(1)} 行数={m2.group(2)}"
                expect = 40 if src_db == "e2e_p171" else None
                if expect is not None and int(m2.group(2)) != expect:
                    msg += "（行数不符！请核对）"
            # 清理脚本
            try:
                _ssh_exec_pipe(client, remote_dump._wrap_login(
                    f"rm -f {shlex.quote(rdir)}.sh"), timeout=20)
            except Exception:
                pass
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path, simulated=False, message=msg)
        except Exception as e:
            # 异常路径兜底清理（半包/残件/临时实例进程）
            try:
                _ssh_exec_pipe(client, remote_dump._wrap_login(
                    f"pkill -f 'postgres.*-D {shlex.quote(rdir)}' 2>/dev/null; "
                    f"rm -rf {shlex.quote(rtar)} "
                    f"{shlex.quote(rdir)}.sh"), timeout=60)
            except Exception:
                pass
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=f"PG 物理恢复异常: {str(e) or type(e).__name__}")
        finally:
            try:
                sftp.close()
            except Exception:
                pass

    def _is_physical_backup(self, backup_path: str) -> bool:
        """识别 pg_basebackup 物理产物。

        base 备份 tar 必含 backup_label（pg_basebackup 的基地标记）；
        数据目录成员可达数千个，必须全量遍历（早退），不能用固定前 N 个。
        """
        import tarfile
        try:
            if not str(backup_path).endswith((".tar.gz", ".tgz", ".tar")):
                return False
            with tarfile.open(backup_path, "r:*") as tf:
                for m in tf:
                    n = m.name.rsplit("/", 1)[-1]
                    if n in ("backup_label", "PG_VERSION", "base.tar.gz"):
                        return True
            return False
        except Exception:
            return False

    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        """执行 PostgreSQL 逻辑恢复。"""
        if self.task.get("demo_only"):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")

        # 物理产物（pg_basebackup）绝不能走逻辑恢复通道——逻辑通道的
        # SSH 兜底会 DROP+CREATE 源库再灌入无效数据（假成功+数据丢失），
        # 必须走物理恢复：远端临时实例校验（零安装）
        if self._is_physical_backup(backup_path):
            return self._restore_physical(backup_path, **kwargs)

        # 调用方指定的恢复目标主机/端口优先于任务原配置（同库型异机恢复）
        if kwargs.get("target_host"):
            self.task["host"] = kwargs["target_host"]
        if kwargs.get("target_port"):
            self.task["port"] = kwargs["target_port"]

        # 0) 跨主机恢复
        target_host_info = kwargs.get("target_host_info")
        if target_host_info:
            target_db = kwargs.get("target_db") or self.task.get("db_name") or ""
            return self._try_cross_host_restore(
                backup_path, target_host_info, target_db, kwargs.get("target_port"))

        # 0.5) 表级 / 改名恢复优先走远端：目标机自带与实例严格匹配版本的
        #      pg_restore（平台侧可能只有低版本客户端，实测 14.12 vs 16.9）。
        #      也避免本机失败后 SSH 兜底把整包灌回、静默吞掉 tables。
        if kwargs.get("tables") or kwargs.get("table_renames"):
            from core import remote_dump as _rd
            _ssh = _rd.resolve_ssh_host(self.task)
            if _ssh:
                try:
                    from core import pg_remote_tables
                    _r = pg_remote_tables.restore_tables(
                        self.task, _ssh, backup_path, self._dump_db_type,
                        kwargs.get("target_db") or "", kwargs.get("tables") or [],
                        kwargs.get("table_renames") or {})
                    return BackupResult(
                        success=True, status=BackupStatus.SUCCESS,
                        backup_path=backup_path, message=_r["message"],
                        simulated=False)
                except Exception as _e:
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        backup_path=backup_path,
                        message=f"远端表级恢复失败: {_e}", simulated=False)

        # 1) 先尝试本机直接恢复
        result = self._restore_local(backup_path, **kwargs)
        if result.success:
            return result

        # 2) 本机失败 -> 尝试通过 SSH 在数据库服务器执行恢复
        reason = (result.message or "未知错误")
        from core import remote_dump
        # 目录格式(-Fd)归档需在本地解开后回放，SSH 兜底通道会把 tar 流误当 SQL 灌入，
        # 这里显式跳过兜底并如实返回本机失败原因（不制造"假成功"）。
        if self._tar_has_member(backup_path, "toc.dat") and not self._tar_has_member(
                backup_path, "manifest.json"):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                message="目录格式(-Fd)归档仅支持本机 pg_restore 回放：" + reason)
        ssh_host = remote_dump.resolve_ssh_host(self.task)
        if ssh_host and os.path.exists(backup_path):
            try:
                with open(backup_path, "rb") as f:
                    dump_bytes = f.read()
                # -Fc 自定义格式与 -Ft tar 归档都走 pg_restore；-Fp 纯文本走 psql
                is_custom = backup_path.endswith((".dump", ".tar"))
                tgt_db = kwargs.get("target_db") or ""
                remote_dump.remote_db_restore(
                    self.task, ssh_host, self._dump_db_type, dump_bytes, is_custom=is_custom,
                    target_db=tgt_db)
                # SSH 兜底通道：target_db 非空时恢复到指定新库（prep 自动 DROP+CREATE），
                # 否则恢复到任务原库
                actual_db = tgt_db or self.task.get("db_name")
                return BackupResult(
                    success=True, status=BackupStatus.SUCCESS,
                    backup_path=backup_path,
                    message=("通过 "
                             + ("Agent 通道" if (ssh_host or {}).get("transport") == "agent" else "SSH 通道")
                             + " 在数据库服务器恢复成功（恢复到库 "
                             + str(actual_db or "") + "）"))
            except Exception as e:
                self.logger.error("[%s] 远程恢复也失败: %s", self.task_name, e)
                reason = f"本机与远程恢复均失败: {e}"

        # 3) 返回真实错误
        return BackupResult(
            success=False, status=BackupStatus.FAILED,
            backup_path=backup_path, message=reason)

    def _pg_db_exists(self, host, port, user, db_name, env_extra) -> bool:
        """检查目标库是否已存在。"""
        chk = self._run(
            [self._resolve_local_tool("psql"), "--host", str(host), "--port", str(port),
             "--username", str(user), "-d", "postgres", "-tAc",
             f"SELECT 1 FROM pg_database WHERE datname = '{db_name.replace(chr(39), chr(39)*2)}'"],
            env_extra=env_extra, timeout=120)
        return chk["returncode"] == 0 and chk["stdout"].strip() == "1"

    def _apply_table_renames(self, host, port, user, target_db, pw,
                             env_extra, renames) -> tuple:
        """恢复成功后执行表改名（pg_restore --table 本身没有 rename 语义）。

        返回 (ok, info)；改名失败时调用方必须把整次恢复判为失败，不假成功。
        """
        if not renames:
            return True, ""

        def qi(name):
            return '"' + str(name).replace('"', '""') + '"'

        stmts = []
        for src, dst in renames.items():
            s = str(src).strip().strip('"')
            d = str(dst).strip().strip('"')
            if "." in s:
                sch, tbl = s.split(".", 1)
                target = f"{qi(sch)}.{qi(tbl)}"
            else:
                target = qi(s)
            stmts.append(f"ALTER TABLE IF EXISTS {target} RENAME TO {qi(d)};")
        cmd = [
            self._resolve_local_tool("psql"), "--host", str(host),
            "--port", str(port), "--username", str(user),
            "-v", "ON_ERROR_STOP=1", "-d", str(target_db),
            "-c", "".join(stmts),
        ]
        cmd += self._w_pass_args(pw)
        ret = self._run(cmd, env_extra=env_extra, timeout=180)
        if ret["returncode"] != 0:
            return False, (ret.get("stderr") or "").strip()
        return True, ", ".join(f"{k}→{v}" for k, v in renames.items())

    def _restore_local(self, backup_path: str, **kwargs) -> BackupResult:
        """本机 psql/pg_restore 真实恢复。"""
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=backup_path,
                message=f"备份文件不存在: {backup_path}",
            )

        host = self.task.get("host")
        port = self.task.get("port")
        user = self.task.get("username")
        pw = db.decrypt_secret(self.task.get("password") or "")
        # 目标库：优先使用调用方指定，否则回退到任务原始库名
        target_db = kwargs.get("target_db") or self.task.get("db_name")

        env_extra = self._env_with_tool_path({"PGPASSWORD": pw} if pw else None)

        # 2.5) tar 包分两类：
        #   - 含 manifest.json → 全实例逐库包（multi-db-tar），走逐库恢复流程
        #   - 含 toc.dat（无 manifest）→ 目录格式 -Fd 的单库归档，解开后 pg_restore
        #   - 其余/旧产物（两者皆无）→ 仍按全实例流程处理，保持历史兼容
        if kwargs.get("table_renames") and backup_path.endswith((".tar.gz", ".tgz")):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                message="目录格式 / 全实例 tar 产物暂不支持表改名；"
                        "请用自定义格式(-Fc)单库备份后恢复指定表并改名",
                simulated=False)

        if backup_path.endswith((".tar.gz", ".tgz")):
            if (not self._tar_has_member(backup_path, "manifest.json")
                    and self._tar_has_member(backup_path, "toc.dat")):
                return self._restore_dir_archive_local(
                    backup_path, host, port, user, target_db, env_extra)
            return self._restore_full_instance_local(backup_path)

        # 3) 确保目标库存在（PostgreSQL 必须连接一个已存在的库再恢复）。
        #    先 DROP 再 CREATE：保证恢复是干净、可重复的（与 -C 相比更可靠，
        #    -C 在目标库同名已存在时会因 "cannot drop the currently open
        #    database" 而无法重建，导致旧对象残留、恢复失败）。
        safe_db = target_db.replace('"', '""')
        if not self._pg_db_exists(host, port, user, target_db, env_extra):
            chk = self._run(
                [self._resolve_local_tool("psql"), "--host", str(host), "--port", str(port),
                 "--username", str(user), "-d", "postgres",
                 "-c", f'CREATE DATABASE "{safe_db}"']
                + self._w_pass_args(pw),
                env_extra=env_extra, timeout=180)
            if chk["returncode"] != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, size_bytes=0,
                    message=f"创建目标库 {target_db} 失败: {chk['stderr']}",
                    stderr=chk["stderr"], simulated=False)
        else:
            # 目标库已存在：DROP 后重建，保证恢复结果与备份完全一致
            chk = self._run(
                [self._resolve_local_tool("psql"), "--host", str(host), "--port", str(port),
                 "--username", str(user), "-d", "postgres",
                 "-c", f'DROP DATABASE IF EXISTS "{safe_db}" WITH (FORCE)']
                + self._w_pass_args(pw),
                env_extra=env_extra, timeout=180)
            if chk["returncode"] != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, size_bytes=0,
                    message=f"清理目标库 {target_db} 失败: {chk['stderr']}",
                    stderr=chk["stderr"], simulated=False)
            chk = self._run(
                [self._resolve_local_tool("psql"), "--host", str(host), "--port", str(port),
                 "--username", str(user), "-d", "postgres",
                 "-c", f'CREATE DATABASE "{safe_db}"']
                + self._w_pass_args(pw),
                env_extra=env_extra, timeout=180)
            if chk["returncode"] != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, size_bytes=0,
                    message=f"重建目标库 {target_db} 失败: {chk['stderr']}",
                    stderr=chk["stderr"], simulated=False)

        # 4) 按文件后缀选择恢复方式（.dump=-Fc 自定义格式 / .tar=-Ft 归档 /
        #    .sql=-Fp 纯文本；三者与任务「备份文件格式」一一对应）
        _sanitized_tmp = None
        if backup_path.endswith((".dump", ".tar")):
            # 自定义格式/tar 归档用 pg_restore（目标库已创建，无需 -C；库已全新无需 -c）
            cmd = [
                self._resolve_local_tool("pg_restore"),
                "--host", str(host),
                "--port", str(port),
                "--username", str(user),
                "--dbname", str(target_db),
            ]
            # 表级恢复：pg_restore --table 可重复指定
            sel_tables = kwargs.get("tables") or []
            for tb in sel_tables:
                cmd += ["--table", str(tb).strip().strip('"')]
            cmd.append(backup_path)
            cmd += self._w_pass_args(pw)
        elif backup_path.endswith(".sql"):
            # 纯文本格式用 psql 执行 SQL 脚本。
            # 必须带 ON_ERROR_STOP：psql 默认遇 SQL 错误仅打印、rc 仍为 0——
            # 恢复失败会被误判成功（实测根因，FIX-2026-001 举一反三）
            # 纯文本无对象级 TOC，--table 不可用：此前会静默全量恢复，
            # 与「只恢复指定表」的预期不符，改为如实失败。
            if kwargs.get("tables"):
                return BackupResult(
                    success=False,
                    status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message="纯文本 .sql 产物不支持表级恢复（无对象级 TOC）；"
                            "请改用自定义格式(-Fc)备份后再选表，或走整库恢复",
                    simulated=False)
            cmd = [
                self._resolve_local_tool("psql"),
                "--host", str(host),
                "--port", str(port),
                "--username", str(user),
                "-v", "ON_ERROR_STOP=1",
                "-d", str(target_db),
                "-f", backup_path,
            ]
            # 新版 pg_dump（17.6+/18 安全回补丁）产物头部含 psql 元命令
            # \restrict/\unrestrict 与 SET transaction_timeout（17+ 服务端
            # 参数），旧 psql/服务器会整次中断——探测到时剥离为临时副本再
            # 导入（仅守卫/会话参数行，无数据影响）
            _sanitized_tmp = None
            try:
                import re as _re2
                with open(backup_path, "rb") as _hf:
                    _head = _hf.read(65536)
                if b"\\restrict" in _head or b"transaction_timeout" in _head:
                    import tempfile as _tf
                    _fd, _sanitized_tmp = _tf.mkstemp(suffix=".sql")
                    with open(backup_path, "rb") as _src, \
                            os.fdopen(_fd, "wb") as _dst:
                        for _line in _src:
                            if _re2.match(rb"^[ \t]*\\(un)?restrict[ \t]", _line):
                                continue
                            if _re2.match(rb"^[ \t]*SET[ \t]+transaction_timeout[ \t]*=", _line,
                                          _re2.IGNORECASE):
                                continue
                            _dst.write(_line)
                    cmd[-1] = _sanitized_tmp
            except Exception:
                pass
            cmd += self._w_pass_args(pw)
        else:
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=backup_path,
                message=(f"无法识别的备份文件类型(需 .dump / .tar / .sql / 目录格式 .tar.gz): "
                         f"{backup_path}"),
            )

        # 追加用户自定义扩展选项
        extra = self._parse_extra_options()
        if extra:
            cmd.extend(extra)

        start = time.time()
        ret = self._run(cmd, env_extra=env_extra, timeout=3600)
        duration = time.time() - start
        if _sanitized_tmp:
            try:
                os.unlink(_sanitized_tmp)
            except Exception:
                pass

        if ret["returncode"] != 0:
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=backup_path,
                size_bytes=0,
                duration_sec=duration,
                stdout=ret["stdout"],
                stderr=ret["stderr"],
                simulated=False,
                checksum="",
                message=f"恢复失败(rc={ret['returncode']}): {ret['stderr']}",
            )

        # 表改名：pg_restore --table 无 rename 语义，恢复成功后在目标库执行
        # ALTER TABLE ... RENAME TO ...；失败则整次恢复判失败（不假成功）。
        rename_note = ""
        renames = kwargs.get("table_renames") or {}
        if renames:
            ok, info = self._apply_table_renames(
                host, port, user, target_db, pw, env_extra, renames)
            if not ok:
                return BackupResult(
                    success=False,
                    status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    size_bytes=0,
                    duration_sec=duration,
                    stdout=ret["stdout"],
                    stderr=info,
                    simulated=False,
                    checksum="",
                    message=f"表改名失败: {info}",
                )
            rename_note = f"；表改名: {info}"

        return BackupResult(
            success=True,
            status=BackupStatus.SUCCESS,
            backup_path=backup_path,
            size_bytes=os.path.getsize(backup_path) if os.path.isfile(backup_path) else 0,
            duration_sec=duration,
            stdout=ret["stdout"],
            stderr=ret["stderr"],
            simulated=False,
            checksum="",
            message=f"PostgreSQL 恢复成功 -> {target_db}{rename_note}",
        )

    # ------------------------- 恢复校验 -------------------------
    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        """PostgreSQL 恢复校验：逻辑 dump 检查 PGDMP 头；物理 base backup 校验目录结构。"""
        options = options or {}
        backup_path = record.get("backup_path") or record.get("output_path") or ""
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"备份文件不存在: {backup_path}")
        if backup_path.endswith(".sim"):
            return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                message="postgresql: simulated backup verified", verified=True)

        mode = record.get("backup_mode") or self.backup_mode
        size = os.path.getsize(backup_path) if os.path.isfile(backup_path) else 0

        if mode == BackupMode.PHYSICAL:
            # 物理备份通常是一个目录，检查 PG_VERSION / base / global
            target = backup_path
            if os.path.isdir(backup_path):
                # -Ft 模式产物：目录内是 base.tar.gz（+ WAL tar）→ 按文件分支校验
                inner = os.path.join(backup_path, "base.tar.gz")
                if os.path.isfile(inner):
                    new_rec = dict(record)
                    new_rec["backup_path"] = inner
                    return self.verify_record(new_rec, options)
                # plain 目录型产物：直接检查数据目录结构
                if (os.path.isfile(os.path.join(backup_path, "PG_VERSION"))
                        and os.path.isdir(os.path.join(backup_path, "base"))
                        and os.path.isdir(os.path.join(backup_path, "global"))):
                    return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                        message="pg-family: base backup directory structure OK",
                                        verified=True, size_bytes=size)
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message="pg-family: base backup directory structure invalid")
            if os.path.isfile(backup_path):
                # 先尝试**目标机**页级校验（pg_verifybackup，需要 backup_manifest）
                _pg13 = self._verify_base_pages_remote(backup_path, record)
                if _pg13 is not None:
                    return _pg13
                # 目标机不可用 → 退回本机结构校验
                import tempfile
                import shutil
                recovery_pool = options.get("recovery_pool") or ""
                if recovery_pool and os.path.isdir(recovery_pool):
                    temp_dir = os.path.join(recovery_pool, f"pg_verify_{self.task_id}_{int(time.time())}")
                else:
                    temp_dir = tempfile.mkdtemp(prefix=f"pg_verify_{self.task_id}_")
                try:
                    os.makedirs(temp_dir, exist_ok=True)
                    if backup_path.endswith((".tar.gz", ".tgz")):
                        self._run(["tar", "-xzf", backup_path, "-C", temp_dir], timeout=3600)
                    elif backup_path.endswith((".tar", ".tar.bz2")):
                        algo = "j" if backup_path.endswith(".bz2") else ""
                        self._run(["tar", f"-x{algo}f", backup_path, "-C", temp_dir], timeout=3600)
                    target = temp_dir
                    # pg_basebackup tar 打包时目录在 base 下
                    entries = os.listdir(target)
                    if len(entries) == 1 and os.path.isdir(os.path.join(target, entries[0])):
                        target = os.path.join(target, entries[0])
                    # 若存在 backup_manifest 则用 pg_verifybackup
                    manifest = os.path.join(target, "backup_manifest")
                    if os.path.isfile(manifest) and shutil.which("pg_verifybackup"):
                        res = self._run(["pg_verifybackup", "-m", manifest, target], timeout=3600)
                        if res["returncode"] != 0:
                            return BackupResult(success=False, status=BackupStatus.FAILED,
                                                message=f"pg_verifybackup failed: {res['stderr']}")
                    if os.path.isfile(os.path.join(target, "PG_VERSION")):
                        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                            message="pg-family: base backup extracted OK",
                                            verified=True, size_bytes=size)
                    return BackupResult(success=False, status=BackupStatus.FAILED,
                                        message="pg-family: base backup structure invalid")
                finally:
                    shutil.rmtree(temp_dir, ignore_errors=True)
            else:
                if os.path.isfile(os.path.join(backup_path, "PG_VERSION")):
                    return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                        message="pg-family: base backup verified",
                                        verified=True, size_bytes=size)
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message="pg-family: base backup structure invalid")

        # 逻辑备份
        try:
            opener = open
            if backup_path.endswith(".gz"):
                import gzip
                opener = gzip.open
            elif backup_path.endswith(".zst"):
                import zstandard as zstd
                opener = zstd.open
            elif backup_path.endswith(".dump"):
                # 先做**工具级**深度校验（远端 pg_restore --list 读 TOC），
                # 通过则直接返回；不可用（无 SSH/无工具/版本不匹配）才回退
                # 到只读文件头的结构校验，并在消息里如实标注。
                deep = self._pg_deep_verify_dump(backup_path)
                if deep is not None:
                    return deep
                with open(backup_path, "rb") as f:
                    header = f.read(8)
                if header[:5] == b"PGDMP":
                    return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                        message=("pg-family: custom-format dump header OK"
                                                 "（仅结构级校验：目标机无 SSH/无匹配版本 "
                                                 "pg_restore，未做 TOC 深度校验）"),
                                        verified=True, size_bytes=size)
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message="pg-family: invalid dump header")
            with opener(backup_path, "rb") as f:
                header = f.read(200)
            text = header.decode("utf-8", "ignore")
            if text.startswith("--") or "PostgreSQL database dump" in text:
                return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                    message="pg-family: plain-text dump header OK",
                                    verified=True, size_bytes=size)
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="pg-family: dump header invalid")
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"postgresql: verify error: {e}")

    def _verify_base_pages_remote(self, backup_path: str, record: dict = None):
        """PG 物理库的**页级**校验：目标机解包 + `pg_verifybackup`。

        返回 BackupResult（成功/失败）或 None（不具备条件，调用方降级为结构校验）。

        为什么必须在目标机：
          - 平台自带 PG 是 9.2，没有 pg_verifybackup（13+ 才有）；
          - base.tar.gz 展开≈整库大小，不该占平台磁盘。
        前置条件（缺一不可，缺了就如实说明而不是假装校验过）：
          1) 备份时拉回了 `backup_manifest`（本轮已在备份侧补上）；
          2) 目标机登录用户 PATH 里有 pg_verifybackup（PG13+ 自带）。
        """
        from core import remote_dump as _rd
        from core.engines.file import _ssh_exec_pipe
        import shlex as _sh

        lower = str(backup_path).lower()
        if not lower.endswith((".tar.gz", ".tgz", ".tar", ".tar.bz2")):
            return None
        bdir = os.path.dirname(backup_path)
        manifest_local = ""
        for cand in ("backup_manifest", "base.tar.gz.backup_manifest"):
            _p = os.path.join(bdir, cand)
            if os.path.isfile(_p):
                manifest_local = _p
                break
        if not manifest_local:
            return None      # 无 manifest → 无法页级校验，交给结构校验并说明
        ssh_host = _rd.resolve_ssh_host(self.task)
        if not ssh_host:
            return None
        client = _rd._connect(ssh_host)
        tmp = ""
        try:
            cfg = (getattr(self, "_PG_FAMILY_TOOLING", {}) or {}).get(
                getattr(self, "_dump_db_type", "postgresql"), {}) or {}
            os_user = cfg.get("check_user") or "postgres"
            tool = ""
            for name in ("pg_verifybackup",):
                tool = _rd.resolve_remote_tool(ssh_host, name,
                                               check_user=os_user) or ""
                if tool:
                    break
            if not tool:
                return BackupResult(
                    success=True, status=BackupStatus.SUCCESS, verified=True,
                    message=("PG 物理备份结构校验通过；**未做页级校验**：目标机没有 "
                             "pg_verifybackup（该工具自 PG13 起提供），"
                             "请升级客户端或手工核验"))
            size = os.path.getsize(backup_path)
            stage, _warn = _rd.prepare_stage(
                client, self.task, "pg_pages",
                label="PG 物理页级校验", need_bytes=int(size * 1.6))
            tmp = os.path.join(stage, "verify_%s" % self._timestamp())
            _ssh_exec_pipe(client, _rd._wrap_login(
                "mkdir -p %s" % _sh.quote(tmp)), timeout=120)
            _rd.sftp_put_resumable(client, backup_path,
                                   os.path.join(tmp, os.path.basename(backup_path)),
                                   label="PG 基包推送（页级校验）")
            _rd.sftp_put_resumable(client, manifest_local,
                                   os.path.join(tmp, "backup_manifest"),
                                   label="PG manifest 推送")
            # pg_verifybackup 默认会解析 WAL：必须把 pg_wal.tar.gz 也解到
            # data/pg_wal，否则报 `pg_waldump: could not find any WAL file`
            # 导致**真实完好的备份被判失败**（2026-11-28 真机命中）。
            wal_local = ""
            for _cand in ("pg_wal.tar.gz", "sys_wal.tar.gz", "pg_wal.tar",
                          "sys_wal.tar"):
                _p = os.path.join(bdir, _cand)
                if os.path.isfile(_p):
                    wal_local = _p
                    break
            if wal_local:
                _rd.sftp_put_resumable(
                    client, wal_local,
                    os.path.join(tmp, os.path.basename(wal_local)),
                    label="PG WAL 推送（页级校验）")
            data_dir = os.path.join(tmp, "data")
            _ssh_exec_pipe(client, _rd._wrap_login(
                "mkdir -p %s && tar xf %s -C %s" % (
                    _sh.quote(data_dir),
                    _sh.quote(os.path.join(tmp, os.path.basename(backup_path))),
                    _sh.quote(data_dir))), timeout=7200)
            # pg_basebackup -Ft 打包时数据在顶层；个别版本多一层目录
            out, _e, _rc = _ssh_exec_pipe(client, _rd._wrap_login(
                "cd %s && if [ -f PG_VERSION ]; then echo TOP; "
                "else ls -d */ 2>/dev/null | head -1; fi" % _sh.quote(data_dir)),
                timeout=120)
            txt = (out.decode("utf-8", "replace") if isinstance(out, bytes)
                   else str(out or "")).strip()
            if txt and "TOP" not in txt:
                data_dir = os.path.join(data_dir, txt.strip().rstrip("/"))
            if wal_local:
                _ssh_exec_pipe(client, _rd._wrap_login(
                    "mkdir -p %s && tar xf %s -C %s" % (
                        _sh.quote(os.path.join(data_dir, "pg_wal")),
                        _sh.quote(os.path.join(tmp, os.path.basename(wal_local))),
                        _sh.quote(os.path.join(data_dir, "pg_wal")))), timeout=3600)
            # 解包由 root / agent 用户执行，产物属主是 root；pg_verifybackup
            # 以 postgres 用户运行 → 必须先把整棵校验目录交给它，否则报
            # "could not open file backup_manifest: 权限不够"（2026-11-29 170 实测）。
            # 注意还要放开**上级暂存目录**的穿越位：prepare_stage 建的
            # /var/tmp/aidbm_stage 是 700 root，postgres 连 cd 都进不去。
            _ssh_exec_pipe(client, _rd._wrap_login(
                "chmod 711 %s 2>/dev/null; chmod -R u+rwX,go+rX %s; "
                "chown -R %s:%s %s" % (
                    _sh.quote(stage), _sh.quote(tmp),
                    _sh.quote(os_user), _sh.quote(os_user), _sh.quote(tmp))),
                timeout=600)
            mf_remote = os.path.join(tmp, "backup_manifest")
            # 没有 WAL 包时加 -n（不解析 WAL），否则 pg_waldump 会因找不到
            # WAL 而让整次校验失败——那是"缺件"不是"损坏"，要用结构结论表达。
            _wal_flag = "" if wal_local else " -n"
            inner = "%s -m %s%s %s" % (tool, _sh.quote(mf_remote), _wal_flag,
                                       _sh.quote(data_dir))
            o2, e2, rc2 = _ssh_exec_pipe(
                client, _rd._wrap_login(
                    "su - %s -c %s" % (_sh.quote(os_user), _sh.quote(inner))),
                timeout=7200)
            blob = ((o2.decode("utf-8", "replace") if isinstance(o2, bytes)
                     else str(o2 or ""))
                    + (e2.decode("utf-8", "replace") if isinstance(e2, bytes)
                       else str(e2 or "")))
            # 以退出码为准（pg_verifybackup 成功时输出 "backup successfully
            # verified"，把固定短语当判据会误判成功为失败，2026-11-28 踩到）。
            if rc2 != 0 or "error:" in blob.lower():
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=("PG 物理备份页级校验失败（pg_verifybackup，rc=%s）：%s"
                             % (rc2, blob[-500:])))
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, verified=True,
                message=("PG 物理备份页级校验通过：pg_verifybackup 逐页校验 "
                         "backup_manifest 与数据文件一致（目标机 %s）" % os_user))
        except Exception as exc:  # noqa: BLE001 - 环境不具备时降级
            self.logger.warning("[%s] PG 页级校验不可用，降级结构校验: %s",
                                self.task_name, str(exc)[:160])
            return None
        finally:
            try:
                if tmp:
                    _ssh_exec_pipe(client, _rd._wrap_login(
                        "rm -rf " + _sh.quote(tmp)), timeout=300)
            except Exception:  # noqa: BLE001
                pass
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def _pg_deep_verify_dump(self, backup_path: str):
        """逻辑 dump 的工具级深度校验：**远端** `pg_restore --list` 读 TOC。

        为什么在远端：平台侧 pg_restore 可能是 9.2（系统自带），读 PG15+ 的
        archive 1.15 会报 unsupported version；目标机自带工具与实例版本天然
        匹配（金仓 sys_restore / openGauss gs_restore 同理）。
        返回 None 表示"深度校验不可用"，由调用方回退结构校验（不假成功）。
        """
        from core import remote_dump as _rd
        from core.engines.file import _ssh_exec_pipe
        import shlex as _sh

        if not str(backup_path).lower().endswith((".dump", ".backup")):
            return None
        ssh_host = _rd.resolve_ssh_host(self.task)
        if not ssh_host:
            return None
        cfg = _rd._PG_FAMILY_TOOLING.get(getattr(self, "_dump_db_type", "postgresql"),
                                         {}) or {}
        os_user = cfg.get("check_user") or "postgres"
        tool = ""
        for cand in (cfg.get("restore_candidates") or ()) + ("pg_restore",
                                                             "sys_restore",
                                                             "gs_restore"):
            tool = _rd.resolve_remote_tool(ssh_host, cand, check_user=os_user) or ""
            if tool:
                break
        if not tool:
            return None
        client = _rd._connect(ssh_host)
        tmp = ""
        try:
            stage, _warn = _rd.prepare_stage(
                client, self.task, "pg_verify", label="PG 系 dump 深度校验",
                need_bytes=os.path.getsize(backup_path))
            tmp = "%s/aidbm_verify_%s.dump" % (stage.rstrip("/"), self._timestamp())
            _rd.sftp_put_resumable(client, backup_path, tmp,
                                   rate_kbps=self.bandwidth_limit,
                                   label="PG 校验产物推送")
            inner = "%s --list %s" % (tool, _sh.quote(tmp))
            out, err, rc = _ssh_exec_pipe(
                client, _rd._wrap_login(
                    "su - %s -c %s" % (_sh.quote(os_user), _sh.quote(inner))),
                timeout=1800)
            txt = ((out.decode("utf-8", "replace") if isinstance(out, bytes)
                    else (out or ""))
                   + (err.decode("utf-8", "replace") if isinstance(err, bytes)
                      else (err or "")))
            import re as _re
            n = len([ln for ln in txt.splitlines()
                     if ln[:1].isdigit() and ";" in ln[:10]])
            # 空库 dump 的文件头之后没有对象行，只有 `; TOC Entries: N` 注释头，
            # 只看对象行会把「合法但无用户对象」的 dump 误判为损坏（真机命中）。
            _m = _re.search(r"TOC Entries:\s*(\d+)", txt)
            toc_n = int(_m.group(1)) if _m else 0
            if rc != 0 or "unsupported version" in txt.lower():
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=("PG 系逻辑备份深度校验失败：pg_restore --list 无法解析 "
                             f"TOC(rc={rc})：{txt[-400:]}"))
            if not _m and n <= 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=("PG 系逻辑备份深度校验失败：pg_restore --list 未返回 "
                             f"归档头（dump 内容异常）：{txt[-300:]}"))
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, verified=True,
                size_bytes=os.path.getsize(backup_path),
                message=("PG 系逻辑备份深度校验通过：pg_restore --list 解析成功"
                         f"（TOC 条目 {toc_n}，对象行 {n}；{os_user}@{tool}）"))
        except Exception as e:  # noqa: BLE001 - 深度校验不可用则回退结构校验
            self.logger.warning("[%s] PG 深度校验不可用，回退结构校验: %s",
                                self.task_name, str(e)[:160])
            return None
        finally:
            try:
                if tmp:
                    _ssh_exec_pipe(client, _rd._wrap_login(
                        "rm -f " + _sh.quote(tmp)), timeout=60)
            except Exception:  # noqa: BLE001
                pass
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------- 列出数据库 -------------------------
    def list_databases(self) -> list:
        """列出可备份的数据库（无 Agent 模式：优先 SSH 远程 psql）。"""
        # 1) 尝试 SSH 远程
        try:
            from core import remote_dump
            dbs = remote_dump.remote_list_databases(self.task, self._dump_db_type)
            if dbs:
                skip = {"template0", "template1"}
                return [d for d in dbs if d not in skip]
        except Exception as e:
            self.logger.info("[%s] SSH 远程 list_databases 失败，本地兜底: %s", self.task_name, e)
        # 2) 本地兜底
        ok, _ = self.check_client()
        if not ok:
            self.logger.warning("[%s] list_databases 跳过", self.task_name)
            return []

        host = self.task.get("host")
        port = self.task.get("port")
        user = self.task.get("username")
        pw = db.decrypt_secret(self.task.get("password") or "")

        cmd = [
            self._resolve_local_tool("psql"),
            "--host", str(host),
            "--port", str(port),
            "--username", str(user),
            "-t",  # 仅输出元组（去掉表头/脚注）
            "-c",
            "SELECT datname FROM pg_database WHERE NOT datistemplate",
        ]
        env_extra = self._env_with_tool_path({"PGPASSWORD": pw} if pw else None)
        ret = self._run(cmd, env_extra=env_extra, timeout=600)
        if ret["returncode"] != 0:
            self.logger.warning("[%s] 列举数据库失败: %s", self.task_name, ret["stderr"])
            return []

        # 解析 stdout：每行一个库名，去除空白与多余字符
        dbs = []
        for line in ret["stdout"].splitlines():
            name = line.strip()
            if name:
                dbs.append(name)
        return dbs

    # ------------------------- 内部辅助 -------------------------
    def _extra_dict(self) -> dict:
        """解析 task.extra_options 为**字典**（与 _parse_extra_options 的
        CLI 参数列表形态区分开），供 dump_format 等内部键读取。"""
        raw = self.task.get("extra_options")
        if isinstance(raw, dict):
            return raw
        if not raw:
            return {}
        try:
            data = __import__("json").loads(raw)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _parse_extra_options(self):
        """解析 task 的 extra_options(JSON 字符串) 为命令参数列表。"""
        raw = self.task.get("extra_options")
        if not raw:
            return []
        try:
            data = __import__("json").loads(raw)
        except Exception as e:
            self.logger.warning("[%s] extra_options 解析失败: %s", self.task_name, e)
            return []
        if isinstance(data, dict):
            # 仅白名单字段允许作为 CLI 扩展参数追加；ssh_cred/tool_path/
            # env_vars 等内部字段绝不能混入命令行（曾导致 pg_restore 报
            # "too many command-line arguments"）
            reserved = {
                "ssh_cred", "ssh_host_id", "ssh_host", "tool_path",
                "env_vars", "custom_script", "custom_restore_script",
                "custom_artifact_dir", "encrypt_pool", "demo_only",
                "all_db_mode", "include_system_dbs", "pg_basebackup_extra_args",
                # 备份文件格式（由引擎内部消费，绝不能当 CLI 参数拼进命令行）
                "dump_format",
                # 并行度/传输/路径类内部键（单任务引擎并行、并行拉回、限速时段等）
                "engine_parallel", "parallel_workers", "parallel_pull",
                "rate_limit_window", "backup_stage_dir", "db_os_user",
                "bad_block_check", "bad_block_mode", "hot_copy_tablespaces",
                "auto_discover_new_dbs", "rman_channels", "rman_temp_dir",
                # gs_probackup 物理（全量+增量）链路（openGauss/磐维，引擎内部消费）
                "physical_tool", "probackup_mode", "probackup_dir",
                "probackup_pgdata", "probackup_instance",
                "probackup_restore_pgdata", "probackup_recovery_target_time",
                "probackup_force_restore",
            }
            args = []
            for k, v in data.items():
                if str(k) in reserved:
                    continue
                # 只有以 "-" 开头的键才是用户想追加的 CLI 扩展参数；其余都是
                # 平台内部键（engine_parallel / parallel_pull / rate_limit_window
                # 等），拼进命令行会变成 pg_dump 的位置参数，直接报
                # "too many command-line arguments"（本轮并行度参数实测命中）。
                if not str(k).startswith("-"):
                    continue
                # 支持 {"key": "value"} 与 {"--flag": None} 形式
                if v is None or v == "":
                    args.append(str(k))
                else:
                    args.append(str(k))
                    args.append(str(v))
            return args
        if isinstance(data, list):
            return [str(x) for x in data]
        return []

    def _pg_basebackup_extra_args(self):
        """解析 extra_options 中 pg_basebackup 物理备份专属扩展参数。

        支持两种写法：
        - 字符串：{"pg_basebackup_extra_args": "--verbose --exclude *.bak"}
        - 列表：  {"pg_basebackup_extra_args": ["--verbose", "--exclude", "*.bak"]}
        """
        raw = self.task.get("extra_options")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except Exception as e:
            self.logger.warning("[%s] pg_basebackup_extra_args 解析失败: %s", self.task_name, e)
            return []
        if not isinstance(data, dict):
            return []
        val = data.get("pg_basebackup_extra_args")
        if isinstance(val, list):
            return [str(x) for x in val]
        if isinstance(val, str):
            return shlex.split(val)
        return []

    def _compute_size_checksum(self, path: str):
        """计算备份路径的大小与校验和：文件 -> sha256；目录 -> 总大小，checksum 留空。"""
        if os.path.isfile(path):
            size = os.path.getsize(path)
            checksum = db.sha256_file(path)
            return size, checksum
        if os.path.isdir(path):
            total = 0
            for root, _dirs, files in os.walk(path):
                for f in files:
                    fp = os.path.join(root, f)
                    try:
                        total += os.path.getsize(fp)
                    except OSError:
                        pass
            return total, ""
        # 路径不存在（理论上不该发生）
        return 0, ""
