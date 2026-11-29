# -*- coding: utf-8 -*-
"""
Redis 备份/恢复引擎。

Redis 是内存数据库，其持久化以 RDB 快照为主。本引擎通过 redis-cli 的
`--rdb` 选项直接将远程（或本地）Redis 实例的 RDB 快照文件拉取到本地存储目录，
作为“全量/快照”备份。Redis 没有原生的物理增量备份（逻辑增量需 AOF 或主从复制），
因此 incremental / differential 类型统一回退为 RDB 全量快照，并在结果 message 中注明。

恢复说明：
Redis 不能通过 redis-cli 直接“灌入”一个 rdb 文件；常规做法是把 rdb 文件替换到
目标 Redis 的数据目录（默认 dump.rdb）并重启实例以加载。本引擎据此实现 restore：
将本地 rdb 经由 scp 复制到目标主机的目标目录，并提示在目标端重启 Redis 完成加载。

仅依赖 Python 标准库与 redis-cli 客户端；不使用任何第三方库。
"""

import os
from shlex import quote as shlex_quote

import config
from core.engines.base import (
    BackupEngine, BackupType, BackupStatus, BackupResult
)
import core.db as db


class RedisEngine(BackupEngine):
    """Redis 数据库备份/恢复引擎（基于 redis-cli --rdb 快照）。"""

    db_type = "redis"
    display_name = "Redis"
    required_clients = ["redis-cli"]
    # 物理备份：外部插件 redis-tools
    physical_external_plugins = ["redis-tools"]

    _cli_major_cache = None

    def _redis_cli_major(self):
        """探测 redis-cli 主版本（缓存）。探测失败按 0 处理 → 走 -a 参数。"""
        if self._cli_major_cache is not None:
            return self._cli_major_cache
        major = 0
        try:
            import re as _re
            import subprocess as _sp
            cli = "redis-cli"
            tp = None
            try:
                from core import remote_dump as _rd
                tp = _rd.task_tool_path(self.task) or None
            except Exception:
                pass
            probe = tp.split(":")[0] + "/redis-cli" if tp else cli
            out = _sp.run([probe, "--version"], capture_output=True,
                          text=True, timeout=10).stdout or ""
            m = _re.search(r"redis-cli (?:v?)(\d+)\.", out)
            if m:
                major = int(m.group(1))
        except Exception:
            major = 0
        self._cli_major_cache = major
        return major

    def _redis_cli_args(self):
        """构造 redis-cli 连接基础参数（不含密码，密码走环境变量）。"""
        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 6379
        return ["redis-cli", "-h", str(host), "-p", str(port)]

    def backup(self, backup_type: BackupType) -> BackupResult:
        """执行 Redis 备份（RDB 快照）。

        优先在 SSH 备份机/数据库服务器执行 redis-cli --rdb，失败再回退本机。
        """
        if self.task.get("demo_only"):
            return self._simulate_backup(backup_type, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_backup(backup_type, "DEMO_MODE=on 强制仿真")

        # 统一处理增量/差异 -> 快照
        if backup_type in (BackupType.INCREMENTAL, BackupType.DIFFERENTIAL):
            backup_type = BackupType.SNAPSHOT

        return self._try_remote_then_local(
            lambda ssh_host: self._backup_remote(ssh_host, backup_type),
            lambda: self._backup_local(backup_type),
            "Redis RDB 备份(redis-cli)",
        )

    def _backup_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """在 SSH 备份机执行 redis-cli --rdb -，远端落盘 + 断点续传拉回。"""
        from core import remote_dump
        import time
        t0 = time.time()
        out_dir = self._output_dir()
        ts = self._timestamp()
        rdb_path = os.path.join(out_dir, "%s.rdb" % ts)
        res_d = remote_dump.remote_db_dump_to_file(
            self.task, ssh_host, "redis", rdb_path)
        duration = round(time.time() - t0, 3)
        size = int(res_d.get("size") or 0)
        note = "（断点续传拉回）" if res_d.get("resumed") else ""
        self.logger.info("[%s] Redis 远程备份完成: %s (%d bytes)", self.task_name, rdb_path, size)
        _res = BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=rdb_path, size_bytes=size, duration_sec=duration,
            simulated=False, checksum=res_d.get("sha256") or "",
            message="Redis RDB 远程快照备份成功" + note)
        return self._attach_pool_copy(_res, res_d)

    def _backup_local(self, backup_type: BackupType) -> BackupResult:
        """本机执行 Redis 备份（RDB 快照）。"""
        # 客户端可用性检查
        ok, detail = self.check_client()
        if not ok:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="备份失败: " + detail)

        out_dir = self._output_dir()
        ts = self._timestamp()
        note = ""
        if backup_type in (BackupType.INCREMENTAL, BackupType.DIFFERENTIAL):
            note = ("Redis 逻辑增量需 AOF/主从复制，RDB 为全量快照；"
                    "已将 %s 回退为 RDB 快照备份。" % backup_type.value)
            backup_type = BackupType.SNAPSHOT
        rdb_path = os.path.join(out_dir, "%s.rdb" % ts)

        cmd = list(self._redis_cli_args())
        env_extra = {}
        # 密码传递兼容性：REDISCLI_AUTH 仅 redis-cli >= 6 支持；老版本
        # （如 epel redis-3.2.12，CentOS7 EOL 环境唯一可得的客户端）会
        # 直接忽略该变量导致 NOAUTH rc=1（实测暴露）。按版本分流：
        # >=6 走环境变量（避免密码出现在进程命令行），<6 回退 -a 参数。
        pw = self.task.get("password") or ""
        if pw:
            if self._redis_cli_major() >= 6:
                env_extra = {"REDISCLI_AUTH": pw}
            else:
                cmd += ["-a", pw]
        cmd += ["--rdb", rdb_path]

        t0 = __import__("time").time()
        res = self._run(cmd, env_extra=env_extra, timeout=3600)
        duration = __import__("time").time() - t0

        if res["returncode"] != 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=None, size_bytes=0, duration_sec=duration,
                stdout=res["stdout"], stderr=res["stderr"],
                message="备份失败: redis-cli 返回非零码 %s" % res["returncode"])

        if not os.path.exists(rdb_path):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=None, size_bytes=0, duration_sec=duration,
                stdout=res["stdout"], stderr=res["stderr"],
                message="备份失败: 未生成 RDB 文件 %s" % rdb_path)

        size = os.path.getsize(rdb_path)
        checksum = db.sha256_file(rdb_path)
        msg = "Redis RDB 快照备份成功"
        if note:
            msg += "；" + note
        self.logger.info("[%s] Redis 备份完成: %s (%d bytes)", self.task_name, rdb_path, size)
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=rdb_path, size_bytes=size, duration_sec=duration,
            stdout=res["stdout"], stderr=res["stderr"],
            simulated=False, checksum=checksum, message=msg)

    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        """执行 Redis 恢复。

        Redis 不能经 redis-cli 直接灌入 rdb 文件。本实现将本地 rdb 复制到
        目标 Redis 数据目录并重启加载。

        kwargs:
            target_host_info: 跨主机恢复时必填（SFTP+SSH 推送 .rdb）
            target_db:        目标库实例索引（默认 0）
            target_host: 目标主机（如 user@host）
            target_db:   目标 rdb 目录或完整路径（替换其中的 dump.rdb）
        """
        if self.task.get("demo_only"):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")

        # 跨主机恢复：SFTP 推 .rdb + redis 加载
        target_host_info = kwargs.get("target_host_info")
        if target_host_info:
            target_db = kwargs.get("target_db") or "0"
            return self._try_cross_host_restore(backup_path, target_host_info, target_db)

        # 同机恢复：目标主机缺省为任务数据库地址（Redis 恢复=RDB 整体替换，
        # 不存在「异名库」概念，target_db 仅作 db 索引兜底）。
        # 2026-11-13 170 真机实测：此前要求必须显式给 target_host/target_db，
        # 同机恢复会直接返回提示语，且该提示被默认 status=SUCCESS 记成「恢复成功」。
        target_host = kwargs.get("target_host") or (self.task.get("host") or "")
        target_dir = kwargs.get("target_db") or "0"
        if not target_host:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                message="Redis 恢复失败：无法确定目标主机（任务未配置数据库地址）")

        # 3. SFTP 推送 rdb → 停库 → 替换数据文件 → 重启加载 → PING 验证
        #    （零安装：全平台侧 paramiko 完成，不依赖本机 scp/人工干预）
        t0 = __import__("time").time()
        import re as _re
        from core import remote_dump as _rd
        ssh_host = _rd.resolve_ssh_host(self.task)
        if ssh_host is None:
            ssh_host = {"hostname": target_host.split("@")[-1], "port": 22,
                        "username": "root", "password": ""}
        try:
            client = _rd._connect(ssh_host)
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                message=f"SSH 连接目标失败: {e}")
        sftp = client.open_sftp()
        host = self.task.get("host") or "127.0.0.1"
        src_port = int(self.task.get("port") or 6379)
        # 目标端口：显式 target_port 允许恢复到独立实例（隔离验证）。
        # 2026-11-27 170 实测缺陷：此前端口恒取任务端口，target_db（目录）
        # 也被忽略 → 无法恢复到隔离实例，只能在源实例上自我覆盖，既无法
        # 验证数据又高风险。
        port = int(kwargs.get("target_port") or src_port)
        pw = db.decrypt_secret(self.task.get("password") or "")
        auth = f" -a '{pw}'" if pw else ""
        # redis-cli 路径自适应（170 实测 /opt/redis 不存在，装在
        # /usr/local/redis/bin）——硬编码路径会让 SHUTDOWN/PING 全部落空
        from core.engines.file import _ssh_exec_pipe
        _o, _e, _rc = _ssh_exec_pipe(
            client, _rd._wrap_login(
                "command -v redis-cli || ls /opt/redis/bin/redis-cli "
                "/usr/local/redis/bin/redis-cli 2>/dev/null | head -1"),
            timeout=30)
        cli_bin = (_o.decode("utf-8", "replace").strip().splitlines()
                   or ["/opt/redis/bin/redis-cli"])[-1].strip() or \
            "/opt/redis/bin/redis-cli"
        # 恢复到隔离实例时目标实例通常未设口令：带 -a 连无密码实例会让
        # AUTH 报错、后续命令全部不执行（2026-11-27 170 实测 config get
        # 返回 0 字节、PING 报错）。仅在目标端口=源端口时沿用源口令。
        auth_tgt = auth if port == src_port else ""
        cli_cmd = f"{cli_bin} -h 127.0.0.1 -p {port}{auth_tgt}"
        logs = []
        try:
            def _run(shell, timeout=120):
                o, e, rc = _ssh_exec_pipe(client, _rd._wrap_login(shell),
                                          timeout=timeout)
                return rc, (o.decode("utf-8", "replace") if isinstance(o, bytes) else o or ""), e
            # 0) 读取实例持久化配置（重启保真）：daemonize 后 redis 会把
            #    argv 改写成 "redis-server 0.0.0.0:port"（/proc/cmdline 拿
            #    不到原 conf），因此按 CONFIG GET 生成最小保真 conf 重启
            rc, out, _ = _run(
                f"{cli_cmd} config get dbfilename 2>/dev/null; "
                f"{cli_cmd} config get appendonly 2>/dev/null; "
                f"{cli_cmd} config get save 2>/dev/null | head -2")
            kv = {}
            lines = [x.strip() for x in out.splitlines() if x.strip()]
            for i in range(len(lines) - 1):
                if lines[i] and not lines[i].startswith(("(", "#")) and \
                        not lines[i + 1].startswith(("(", "#")):
                    kv[lines[i].lower()] = lines[i + 1]
            # 1) 定位数据目录（CONFIG GET dir 最可靠，conf grep 兜底）
            rc, out, _ = _run(f"{cli_cmd} config get dir 2>/dev/null | tail -1")
            m = _re.search(r"^(/\S+)", out.strip() or "")
            data_dir = m.group(1) if m else ""
            # 目标实例未运行时，允许用 target_db 显式指定数据目录
            # （恢复到新建隔离实例的场景：先给目录，再由本流程拉起实例）
            if not data_dir and str(target_dir or "").strip().startswith("/"):
                data_dir = str(target_dir).strip()
            if not data_dir:
                rc, out, _ = _run(
                    f"grep -E '^dir ' /opt/redis/redis.conf /etc/redis.conf 2>/dev/null | head -1")
                m = _re.search(r"dir\s+(\S+)", out)
                data_dir = m.group(1) if m else "/data/redis"
            # 2) 生成最小保真 conf 并推送（port/dir/dbfilename/appendonly/
            #    requirepass 保真；daemonize+独立 pid/log 不污染原环境）
            # 本方法内没有模块级 remote_dump 引用，必须就地导入
            # （否则恢复直接 NameError —— 2026-11-29 真实实例测试抓到）
            from core import remote_dump as _rd_rs
            gen_conf = (_rd_rs.script_dir(
                client, self.task, "redis_restart",
                log=self.logger.warning)
                + "/platform_redis_restart_%d.conf" % port)
            # rdb 文件名以实例当前配置为准：恒写 dump.rdb 时，若实例用的是
            # 其它 dbfilename（或启用了 AOF），重启后加载的仍是旧数据 → 假成功。
            rdb_name = (kv.get("dbfilename") or "dump.rdb").strip() or "dump.rdb"
            # AOF 优先：实例开启 appendonly 时 Redis 启动只加载 AOF，被替换的
            # dump.rdb 会被完全忽略（2026-11-13 171 真机实测：替换 rdb 后重启，
            # 数据仍是旧的却报恢复成功）。因此统一以 appendonly no 启动，
            # 起来后再按配置重新打开 appendonly（会按恢复后的数据集重写 AOF）。
            aof_was_on = (kv.get("appendonly") or "no").strip().lower() == "yes"
            conf_text = (
                f"port {port}\nbind 0.0.0.0\ndir {data_dir}\n"
                f"dbfilename {rdb_name}\n"
                f"appendonly no\n"
                f"save {kv.get('save') or ''}\n"
                f"daemonize yes\npidfile /tmp/platform_redis_{port}.pid\n"
                f"logfile /tmp/platform_redis_{port}.log\n")
            # 仅「恢复到源实例自身」时沿用口令；恢复到隔离实例时不写
            # requirepass（否则会给目标实例凭空设上源库口令，与目标环境不符）
            if pw and port == src_port:
                conf_text += "requirepass %s\n" % pw.replace("\n", "")
            with sftp.open(gen_conf, "w") as f:
                f.write(conf_text)
            # 3) 推送 rdb —— 目标目录若在 Agent 白名单之外（如 /usr/local/redis/
            #    data），SFTP 会被 Agent 以 403 拒绝（2026-11-29 171 实测）。
            #    因此先推到白名单内的暂存目录，再由下面的 shell（cat 重定向）
            #    落到数据目录；代价是替换期间数据目录与暂存各存一份 rdb。
            try:
                import os as _os
                _need = int(_os.path.getsize(backup_path) * 1.2)
            except Exception:
                _need = 0
            try:
                stage_dir, _stage_warn = _rd.prepare_stage(
                    client, self.task, "redis_restore",
                    label="Redis rdb 恢复包", need_bytes=_need)
            except RuntimeError as _e:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message=f"目标主机暂存空间不足，恢复未开始：{_e}")
            if _stage_warn:
                self.logger.warning("[%s] %s", self.task_name, _stage_warn)
            tmp_rdb = stage_dir.rstrip("/") + "/.aidbm_restore_%d.rdb" % port
            _rd.sftp_put_resumable(
                client, backup_path, tmp_rdb, label="Redis rdb 恢复推送")
            logs.append(f"rdb 已推送 {tmp_rdb}")
            # 4-6) 停库→替换→重启→PING 合并为**单命令原子执行**：拆成多条
            # SSH 会话时，中间步骤可能因连接停顿丢失，实例会遗留在停机
            # 状态无人重启（170 实测 cp 阶段会话停顿 120s 超时）。重启按
            # 生成的保真 conf；替换失败也照常重启实例（不留死实例）。
            aof_dir_q = shlex_quote(data_dir + "/appendonlydir")
            aof_file_q = shlex_quote(data_dir + "/appendonly.aof")
            # redis-server 用 cli 同目录的二进制：隔离实例的 PATH 可能不含
            # /usr/local/redis/bin（2026-11-27 170 实测）
            srv_bin = cli_bin.rsplit("/", 1)[0] + "/redis-server"
            atomic = (
                f"mkdir -p {shlex_quote(data_dir)}; "
                f"{cli_cmd} SHUTDOWN NOSAVE >/dev/null 2>&1; "
                f"sleep 2; "
                # AOF 在场时必须挪开：否则重启只回放 AOF，替换的 rdb 形同无效
                f"if [ -d {aof_dir_q} ]; then mv -f {aof_dir_q} "
                f"{aof_dir_q}.bak_restore 2>/dev/null; fi; "
                f"if [ -f {aof_file_q} ]; then mv -f {aof_file_q} "
                f"{aof_file_q}.bak_restore 2>/dev/null; fi; "
                # 用 cat 重定向而非 cp：很多环境 root 的 .bashrc 把 cp 别名
                # 成 `cp -i`（bash -lc 登录 shell 会加载），目标存在时 cp -i
                # 等待 y/n 确认 → 无 stdin 永久挂起（170 实测暴露）
                f"cat {shlex_quote(tmp_rdb)} > {shlex_quote(data_dir + '/' + rdb_name)}; "
                f"RC_CP=$?; "
                # 替换完成后删掉临时 rdb，避免每次恢复在数据目录里多留一份副本
                f"rm -f {shlex_quote(tmp_rdb)}; "
                f"setsid {shlex_quote(srv_bin)} {shlex_quote(gen_conf)} >/dev/null 2>&1 & "
                f"sleep 3; "
                f"echo CP_RC=$RC_CP; "
                # 恢复后按原配置重新打开 AOF（会按当前数据集重写，后续重启一致）
                + (f"{cli_cmd} CONFIG SET appendonly yes >/dev/null 2>&1; "
                   if aof_was_on else "")
                + f"{cli_cmd} PING 2>&1"
            )
            rc, out, _ = _run(atomic, timeout=180)
            cp_rc = "?"
            m = _re.search(r"CP_RC=(\d+)", out)
            if m:
                cp_rc = m.group(1)
            logs.append(f"停库+替换({data_dir}/dump.rdb rc_cp={cp_rc})"
                        f"+按保真conf({gen_conf})重启")
            if cp_rc not in ("0", "?"):
                # rdb 未替换成功时，即使实例重启后 PING=PONG，加载的仍是原有
                # 数据——必须如实判失败，不能拿"实例活着"冒充"数据已恢复"。
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    duration_sec=__import__("time").time() - t0,
                    message=("Redis 恢复失败：rdb 文件替换未成功（rc=%s），"
                             "实例已按原有数据重启；" % cp_rc) + "; ".join(logs))
            ping_ok = "PONG" in out
            duration = __import__("time").time() - t0
            if ping_ok:
                self.logger.info("[%s] Redis 恢复完成: %s", self.task_name,
                                 "; ".join(logs))
                return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                    backup_path=backup_path,
                                    duration_sec=duration,
                                    message="Redis 恢复成功（rdb 替换+保真conf"
                                            "重启加载，PING=PONG）")
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                duration_sec=duration,
                                message="Redis 重启后 PING 失败；" + "; ".join(logs))
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                duration_sec=__import__("time").time() - t0,
                                message=f"Redis 恢复失败: {e}; " + "; ".join(logs))
        finally:
            try:
                sftp.close(); client.close()
            except Exception:
                pass

    def list_databases(self) -> list:
        """列出可备份的 Redis 库。

        简化实现：返回空列表（可按需通过 redis-cli --scan 列出 key 空间）。
        """
        return []

    # ---------------- 深度校验：redis-check-rdb ----------------
    def verify_record(self, record: dict, options: dict = None):
        """文件级校验 + 目标机 `redis-check-rdb`（RDB 结构完整性）。"""
        base = super().verify_record(record, options)
        if not base.success:
            return base
        path = record.get("backup_path") or record.get("output_path") or ""
        deep = self._verify_rdb_remote(path)
        return deep or base

    def _verify_rdb_remote(self, backup_path: str):
        """目标机执行 `redis-check-rdb`，检查 RDB 头/校验和/结构。

        返回 BackupResult；无 SSH/无 redis-check-rdb 时返回 None（降级）。
        """
        import os as _os
        import shlex as _sh

        from core import remote_dump as _rd
        from core.engines.file import _ssh_exec_pipe

        p = str(backup_path or "")
        if not _os.path.isfile(p) or not p.lower().endswith((".rdb", ".aof")):
            return None
        ssh_host = _rd.resolve_ssh_host(self.task)
        if not ssh_host:
            return None
        tool = ""
        is_aof = p.lower().endswith(".aof")
        for name in (("redis-check-aof",) if is_aof else ("redis-check-rdb",)):
            tool = _rd.resolve_remote_tool(ssh_host, name) or ""
            if tool:
                break
        if not tool:
            return None
        client = _rd._connect(ssh_host)
        tmp = ""
        try:
            size = _os.path.getsize(p)
            stage, _warn = _rd.prepare_stage(
                client, self.task, "redis_verify",
                label="Redis RDB 深度校验", need_bytes=int(size * 1.2))
            tmp = _os.path.join(stage, "verify_%s%s" % (
                self._timestamp(), ".aof" if is_aof else ".rdb"))
            _rd.sftp_put_resumable(client, p, tmp, label="RDB 推送（校验）")
            out, err, rc = _ssh_exec_pipe(
                client, _rd._wrap_login("%s %s" % (tool, _sh.quote(tmp))),
                timeout=3600)
            blob = ((out.decode("utf-8", "replace") if isinstance(out, bytes)
                     else str(out or ""))
                    + (err.decode("utf-8", "replace") if isinstance(err, bytes)
                       else str(err or "")))
            low = blob.lower()
            if rc != 0 or ("error" in low and "ok" not in low):
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=("Redis RDB 深度校验失败（%s，rc=%s）：%s"
                             % (tool, rc, blob[-400:])))
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, verified=True,
                message=("Redis 快照深度校验通过：%s 报告文件结构完整（%s）"
                         % (_os.path.basename(tool), blob.strip()[:160])))
        except Exception as exc:  # noqa: BLE001 - 环境不具备则降级
            self.logger.warning("[%s] Redis 深度校验不可用，降级文件级: %s",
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

