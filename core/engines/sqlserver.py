# -*- coding: utf-8 -*-
"""SQL Server 备份/恢复引擎（Linux + Windows）。

严格遵循 Microsoft 官方 T-SQL 语法（BACKUP/RESTORE (Transact-SQL)）：
- 完整备份：BACKUP DATABASE [db] TO DISK = N'<path>'
            WITH NAME=..., COMPRESSION, CHECKSUM, STATS=10, INIT
- 差异备份：... WITH DIFFERENTIAL, COMPRESSION, CHECKSUM, INIT（基于完整备份基准）
- 日志备份：BACKUP LOG [db] TO DISK = N'<path>' WITH ...（需 FULL/BULK_LOGGED 恢复模式）
- 还原：RESTORE FILELISTONLY 获取逻辑文件名 → RESTORE DATABASE [db] FROM DISK=N'...'
        WITH MOVE ..., REPLACE, RECOVERY
- 校验：RESTORE VERIFYONLY FROM DISK=N'...' WITH CHECKSUM

安全说明：密码通过 sqlcmd 官方环境变量 SQLCMDPASSWORD 注入，绝不进入 argv。

平台约束：平台不装任何依赖、不配环境变量即可用——sqlcmd 在数据库服务器上
（Linux 默认 /opt/mssql-tools/bin），平台通过 SSH 远程执行并动态发现工具；
发现失败时可用任务 extra_options.tool_path 手动兜底；任务级 SSH 凭据（免纳管）
同样适用。Windows 目标（ssh_hosts.os_type=windows）走 cmd 语法。
"""
import os
import time

import config
import core.db as db
from core.engines.base import (
    BackupEngine, BackupType, BackupMode, BackupStatus, BackupResult,
)

# 系统数据库（list_databases 过滤；database_id<=4 即 master/tempdb/model/msdb）
_SYSTEM_DBS = ("master", "tempdb", "model", "msdb")

_LINUX_DEFAULT_BACKUP_DIR = "/var/opt/mssql/backup"
_WIN_DEFAULT_BACKUP_DIR = "C:\\MSSQL\\backup"


def _sh(s: str) -> str:
    """POSIX 单引号转义。"""
    import shlex
    return shlex.quote(str(s or ""))


def _to_text(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v or "")


def _q(tsql: str) -> str:
    """bash 双引号包裹 T-SQL（sqlcmd -Q 参数）。

    T-SQL 内的 N'...' 单引号无需处理；需转义双引号/$/反引号，
    反斜杠在双引号内成对转义后还原为原字符，路径不受影响。
    """
    s = (str(tsql).replace("\\", "\\\\").replace('"', '\\"')
         .replace("$", "\\$").replace("`", "\\`"))
    return f'"{s}"'


class SQLServerEngine(BackupEngine):
    """SQL Server 备份引擎（BACKUP/RESTORE T-SQL，经 sqlcmd 执行）。"""

    db_type = "sqlserver"
    display_name = "SQL Server"
    # 本机回退执行时依赖 sqlcmd；远程执行时工具在数据库服务器上自动发现
    required_clients = ["sqlcmd"]
    physical_bundled_tools = []

    # ------------------------------------------------------------------
    # 基础设施
    # ------------------------------------------------------------------
    def _is_win(self, ssh_host: dict = None) -> bool:
        """目标是否 Windows（ssh_hosts.os_type=windows）。"""
        return str((ssh_host or {}).get("os_type") or "").lower() == "windows"

    def _task_tool_path(self) -> str:
        """任务级工具路径兜底（extra_options.tool_path）。"""
        from core.remote_dump import task_tool_path
        return task_tool_path(self.task)

    def _parse_extra(self) -> dict:
        raw = self.task.get("extra_options")
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            import json
            try:
                return json.loads(raw)
            except Exception:
                return {}
        return {}

    class _FallToLocal(Exception):
        """远端缺工具（零安装原则）→ 跳转平台服务端本机执行。"""

    def _exec_tsql(self, tsql: str, ssh_host: dict = None, timeout: int = 7200,
                   col_sep: str = None):
        """执行 T-SQL，返回 (rc, stdout, stderr)。

        优先经 SSH 在数据库服务器上执行（sqlcmd -S 127.0.0.1,<port>）；
        未传 ssh_host 时自动按任务解析（含任务级 SSH 凭据，免纳管），
        完全无 SSH 通道时回退本机 sqlcmd 连任务地址。
        密码走 SQLCMDPASSWORD 环境变量。

        col_sep：额外指定 sqlcmd 列分隔符（-s），供需要按列拆分结果集的场景
        使用（如 RESTORE FILELISTONLY）。默认不指定，保持 sqlcmd 默认空格对齐
        输出，兼容既有的单行/单列解析逻辑。
        """
        if ssh_host is None:
            from core import remote_dump
            ssh_host = remote_dump.resolve_ssh_host(self.task)
        user = self.task.get("username") or "sa"
        pw = db.decrypt_secret(self.task.get("password") or "")
        port = int(self.task.get("port") or 1433)
        tp = self._task_tool_path()
        # 列分隔符参数：默认不带，避免影响既有解析
        sep_arg = f' -s "{col_sep}"' if col_sep else ""

        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe

        if ssh_host is not None:
            client = remote_dump._connect(ssh_host)
            try:
                if self._is_win(ssh_host):
                    # Windows：cmd 语法，set 注入密码后执行；-b 使 T-SQL 错误返回非零
                    safe_pw = str(pw).replace("^", "^^")
                    inner = (f"set SQLCMDPASSWORD={safe_pw}&& "
                             f"sqlcmd -S 127.0.0.1,{port} -U {user} -W -b{sep_arg} "
                             f"-Q \"{tsql}\"")
                    out, err, rc = _ssh_exec_pipe(
                        client, remote_dump._wrap_login(inner, windows=True),
                        timeout=timeout)
                    return rc, _to_text(out), _to_text(err)
                # Linux
                sqlcmd = remote_dump.resolve_remote_tool(
                    ssh_host, "sqlcmd", extra_paths=tp)
                if not sqlcmd:
                    # 零安装原则：数据库服务器不安装任何组件。远端未自带
                    # sqlcmd 时不要求用户在远端安装，而是回退到平台服务端
                    # 本机 sqlcmd 直连远程 1433 执行（服务端插件化）。
                    import logging
                    logging.getLogger("backup").warning(
                        "[%s] 远端主机未自带 sqlcmd，回退平台服务端执行"
                        "（数据库服务器零安装）", self.task_name)
                    raise self._FallToLocal()
                # -b：T-SQL 报错时 sqlcmd 返回非零退出码（官方参数），
                # 否则 BACKUP/RESTORE 失败也会被 rc=0 掩盖
                script = (
                    f"set -o pipefail; "
                    f"export SQLCMDPASSWORD={_sh(pw)}; "
                    f"{_sh(sqlcmd)} -S 127.0.0.1,{port} -U {_sh(user)} -W -b{sep_arg} "
                    f"-Q {_q(tsql)}"
                )
                out, err, rc = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(script), timeout=timeout)
                return rc, _to_text(out), _to_text(err)
            except self._FallToLocal:
                pass  # 落到函数尾部本机回退段
            finally:
                try:
                    client.close()
                except Exception:
                    pass

        # 本机回退：sqlcmd 直连任务地址
        import subprocess
        import shutil as _shutil
        sqlcmd = _shutil.which("sqlcmd")
        if not sqlcmd and tp:
            for d in tp.split(":"):
                cand = os.path.join(d, "sqlcmd")
                if os.path.isfile(cand):
                    sqlcmd = cand
                    break
        if not sqlcmd:
            raise RuntimeError("本机未找到 sqlcmd，且任务未配置 SSH 通道")
        env = os.environ.copy()
        if pw:
            env["SQLCMDPASSWORD"] = pw
        cmd = [sqlcmd, "-S", f"{self.task.get('host')},{port}", "-U", user,
               "-W", "-b"]
        if col_sep:
            cmd += ["-s", col_sep]
        cmd += ["-Q", tsql]
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, env=env)
        return p.returncode, p.stdout or "", p.stderr or ""

    def _backup_dir(self, ssh_host: dict) -> str:
        """解析服务器端备份目录：extra.backup_dir > 实例默认备份目录 > 平台默认。"""
        custom = str(self._parse_extra().get("backup_dir") or "").strip()
        if custom:
            return custom.rstrip("/\\")
        win = self._is_win(ssh_host)
        try:
            val = self._instance_path(ssh_host, "InstanceDefaultBackupPath")
            if val:
                return val
        except Exception:
            pass
        return _WIN_DEFAULT_BACKUP_DIR if win else _LINUX_DEFAULT_BACKUP_DIR

    # ------------------------------------------------------------------
    # 备份（BACKUP DATABASE/LOG TO DISK → SFTP 拉回）
    # ------------------------------------------------------------------
    def backup(self, backup_type: BackupType) -> BackupResult:
        # 逻辑备份 = JDBC 拉取通道（免安装免 SSH，纯 1433）；
        # 物理/差异/日志 = BACKUP DATABASE T-SQL（需 SSH 通道执行 sqlcmd）。
        if self.backup_mode == BackupMode.LOGICAL:
            return self._backup_jdbc_logical()
        from core import remote_dump
        ssh_host = remote_dump.resolve_ssh_host(self.task)
        return self._backup_remote(ssh_host, backup_type)

    # ------------------------------------------------------------------
    # JDBC 逻辑备份/恢复（Windows 主机未开 SSH 时的完整替代通道）
    # ------------------------------------------------------------------
    def _backup_jdbc_logical(self) -> BackupResult:
        start = time.time()
        db_name = (self.task.get("db_name") or "").strip()
        if not db_name:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                simulated=False,
                                message="JDBC 逻辑备份必须指定库名（db_name）")
        try:
            from core import sqlserver_jdbc
            tables = None
            try:
                extra = self.extra or {}
                raw_tables = extra.get("tables")
                if raw_tables:
                    import json as _json
                    tables = (_json.loads(raw_tables)
                              if isinstance(raw_tables, str) else list(raw_tables))
            except Exception:
                tables = None
            ts = self._timestamp()
            tid = int(self.task.get("id") or 0)
            out_dir = self._output_dir()
            os.makedirs(out_dir, exist_ok=True)
            out_path = os.path.join(
                out_dir, f"{db_name}_jdbc_logic_t{tid}_{ts}.sql.gz")
            stats = sqlserver_jdbc.export_db(self.task, out_path, tables=tables)
            checksum = db.sha256_file(out_path)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=out_path, size_bytes=stats["size_bytes"],
                duration_sec=round(time.time() - start, 2), simulated=False,
                checksum=checksum,
                message=(f"JDBC 逻辑备份完成: {stats['tables']} 表 / "
                         f"{stats['rows']} 行（表结构+数据，免安装免 SSH；"
                         f"不含存储过程/触发器/视图/索引）"))
        except Exception as e:
            from core.engines.base import _err_text
            return BackupResult(
                success=False, status=BackupStatus.FAILED, simulated=False,
                message=f"JDBC 逻辑备份失败（1433 连通性/账号密码/库名）: "
                        f"{_err_text(e)}")

    def _restore_jdbc_logical(self, backup_path: str, kwargs: dict) -> BackupResult:
        target_db = (kwargs.get("target_db") or self.task.get("db_name") or "").strip()
        if not target_db:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message="JDBC 逻辑恢复必须指定目标库名（target_db）")
        try:
            from core import sqlserver_jdbc
            stats = sqlserver_jdbc.replay_artifact(self.task, backup_path, target_db)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path, simulated=False,
                message=(f"JDBC 逻辑恢复完成: 目标库 [{target_db}]，"
                         f"执行 {stats['stmts']} 段（建表 {stats['tables']}，"
                         f"INSERT 批 {stats['inserts']}）"))
        except Exception as e:
            from core.engines.base import _err_text
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=f"JDBC 逻辑恢复失败: {_err_text(e)}")

    def _probe_ssh_channel(self):
        """SSH 通道探测：返回 (ssh_host|None, 就绪 bool)。"""
        try:
            from core import remote_dump
            return remote_dump.resolve_ssh_host(self.task)
        except Exception:
            return None

    def _probe_jdbc_channel(self) -> (bool, str):
        """JDBC 通道探测：真实连接一次。"""
        try:
            from core import sqlserver_jdbc
            conn = sqlserver_jdbc._connect(self.task)
            try:
                cur = conn.cursor()
                cur.execute("SELECT 1")
                cur.fetchall()
                cur.close()
            finally:
                conn.close()
            return True, ""
        except Exception as e:
            from core.engines.base import _err_text
            return False, _err_text(e)

    def preflight(self) -> (bool, str):
        """SQL Server 双通道预检（二选一）：

        - 逻辑备份 = JDBC 通道（免安装免 SSH，纯 1433）：真实测连接；
        - 物理备份 = SSH + sqlcmd（BACKUP DATABASE）：SSH 不可达时给出
          明确的二选一指引（改用逻辑备份），不做静默降级；
        - 差异/日志备份（增量语义）仅物理通道支持，JDBC 不可替代；
        - 自定义脚本模式交给基类。
        """
        try:
            if (self._parse_task_extra() or {}).get("custom_script"):
                return super().preflight()
        except Exception:
            pass

        ssh_host = self._probe_ssh_channel()
        ssh_note = ("SSH 通道就绪（%s）" % (ssh_host or {}).get("host_key", "")) \
            if ssh_host else "SSH 通道未配置/不可达"

        if self.backup_mode == BackupMode.LOGICAL:
            ok, err = self._probe_jdbc_channel()
            if ok:
                msg = "ok（JDBC 逻辑通道连接成功，免安装免 SSH）"
                if not ssh_host:
                    msg += "；提示：配置 SSH 后可用物理备份（BACKUP DATABASE，含存储过程/索引等完整对象）"
                return True, msg
            # JDBC 失败但 SSH 可达：物理通道仍可工作，不阻断
            if ssh_host:
                self.logger.warning(
                    "[%s] JDBC 逻辑通道不可用（%s），SSH 物理通道就绪可继续",
                    self.task_name, err)
                return True, ("ok（JDBC 逻辑通道不可用: %s；SSH 物理通道就绪，"
                              "物理/差异/日志备份不受影响）" % err[:120])
            return False, ("两条通道均不可用 → JDBC: %s | SSH: 未配置。"
                           "Windows SQL Server 修复路径：① 检查 1433 TCP/IP 监听与账号"
                           "密码（JDBC）；② 或启用 OpenSSH Server 并纳管（物理备份）"
                           % err[:150])

        # 物理模式（BACKUP DATABASE / 差异 / 日志）
        if not ssh_host:
            return False, (
                "物理备份需要 SSH 通道在数据库服务器上执行 sqlcmd，当前未配置。"
                "二选一：① 改用逻辑备份（JDBC 通道，免安装免 SSH，表结构+数据；"
                "备份方式选「逻辑备份」）；② 或启用 Windows 自带 OpenSSH Server"
                "（设置→可选功能）并纳管后使用物理备份（含存储过程/索引等完整对象，"
                "支持差异/日志备份）")
        return super().preflight()

    def _backup_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        from core.engines.file import _ssh_exec_pipe
        from core import remote_dump

        db_name = (self.task.get("db_name") or "").strip()
        if not db_name:
            return BackupResult(
                success=False, status=BackupStatus.FAILED, simulated=False,
                message="SQL Server 备份必须指定库名（db_name）；"
                        "系统库 master/tempdb/model/msdb 请勿作为业务备份对象")

        bt = backup_type if isinstance(backup_type, BackupType) \
            else BackupType(str(backup_type))
        if bt == BackupType.INCREMENTAL:
            # SQL Server 的真正增量 = 事务日志备份（需 FULL 恢复模式）
            tsql_op, ext = "LOG", ".trn"
        elif bt == BackupType.DIFFERENTIAL:
            tsql_op, ext = "DATABASE", ".diff"
        else:
            tsql_op, ext = "DATABASE", ".bak"

        win = self._is_win(ssh_host) if ssh_host else False
        try:
            bdir = self._backup_dir(ssh_host)
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                simulated=False,
                                message=f"解析备份目录失败: {e}")

        ts = self._timestamp()
        # 固定产物形态：文件名**确定性**（按任务固定，不含随机时间戳），
        # 备份成功后写完成标记 → 拉回中断时重试直接续传，**不重跑 BACKUP**。
        # T-SQL 用 WITH INIT，同名文件会被本次备份覆盖，不会产生叠加。
        tid = int(self.task.get("id") or 0)
        fname = f"{db_name}_{bt.value}_t{tid}{ext}"
        sep = "\\" if win else "/"
        disk_path = f"{bdir}{sep}{fname}"
        # SFTP 侧统一用正斜杠（Windows OpenSSH 的 SFTP 接受正斜杠路径）
        remote_ref = disk_path.replace("\\", "/")
        remote_marker = f"{remote_ref}.bkdone"

        # 确保目录存在（Linux 归属 mssql 用户，避免“操作系统错误 5/访问被拒绝”）
        stage_note = ""
        if ssh_host and win:
            from core import remote_dump as _rd
            client = _rd._connect(ssh_host)
            try:
                prep = f'if not exist "{bdir}" mkdir "{bdir}"'
                _ssh_exec_pipe(client, _rd._wrap_login(prep, windows=True),
                               timeout=60)
            except Exception:
                pass
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        if ssh_host and not win:
            from core import remote_dump as _rd
            client = _rd._connect(ssh_host)
            try:
                prep = (f"mkdir -p {_sh(bdir)} && chown mssql:mssql {_sh(bdir)} "
                        f"2>/dev/null || true")
                _ssh_exec_pipe(client, _rd._wrap_login(prep), timeout=60)
                # 建目录 + 空间预算检查（FIX-2026-001 延伸：bak 体积≈数据库大小）
                # 统一走 prepare_stage（dir_path 模式：目录已由任务/实例推导，
                # 只需 mkdir + 预检 + 告警回传）
                _bdir_ok, stage_note = _rd.prepare_stage(
                    client, self.task, label="SQL Server 备份目录",
                    log=self.logger.warning, dir_path=bdir)
            except RuntimeError as e:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    simulated=False,
                                    message=f"SQL Server 备份前置检查未通过: {str(e)[:300]}")
            except Exception:
                pass
            finally:
                try:
                    client.close()
                except Exception:
                    pass

        # 官方 T-SQL：BACKUP DATABASE/LOG ... TO DISK WITH COMPRESSION/CHECKSUM
        # 版本自适应：COMPRESSION 自 SQL Server 2008 起提供，2005(major=9) 必须去掉，
        # 否则 BACKUP 直接语法报错（2026-11-21 用户现场 2005 备份失败根因之一）。
        major = self._server_major(ssh_host)
        compress = self._compress_option(major)
        ver_note = ""
        if major == 9:
            ver_note = "；检测到 SQL Server 2005，已按版本关闭 COMPRESSION（2008 才支持）"

        # P1-3 Always On 感知：备份必须落到主副本——辅助副本上的**常规**备份
        # 会打断日志链（2016+ 才允许辅助副本做 COPY_ONLY）。这里先判定本地角色：
        #   SECONDARY → 自动改用 COPY_ONLY（安全）+ 明确提示改连监听器/主副本；
        #   PRIMARY   → 常规备份，消息里标注已识别主副本。
        ag_role = self._ag_role(ssh_host)
        copy_only = ""
        ag_note = ""
        if ag_role == "SECONDARY":
            _pri = self._ag_primary_name(ssh_host)
            copy_only = "COPY_ONLY, "
            ag_note = ("；当前连的是可用性组**辅助副本**，已自动改用 COPY_ONLY"
                       "以免打断日志链——正式备份请把任务主机改为 AG 监听器"
                       "或主副本%s" % (("（主副本: %s）" % _pri) if _pri else ""))
        elif ag_role == "PRIMARY":
            ag_note = "；已识别 Always On 主副本，按常规备份"
        elif ag_role == "RESOLVING":
            ag_note = "；可用性组处于 RESOLVING（故障转移中），备份结果可能不稳定"

        if bt == BackupType.INCREMENTAL:
            tsql = (f"BACKUP LOG [{db_name}] TO DISK = N'{disk_path}' "
                    f"WITH NAME = N'backup-platform', {copy_only}{compress}CHECKSUM, "
                    f"STATS = 10, INIT")
        elif bt == BackupType.DIFFERENTIAL:
            tsql = (f"BACKUP DATABASE [{db_name}] TO DISK = N'{disk_path}' "
                    f"WITH DIFFERENTIAL, {copy_only}{compress}CHECKSUM, "
                    f"STATS = 10, INIT")
        else:
            tsql = (f"BACKUP DATABASE [{db_name}] TO DISK = N'{disk_path}' "
                    f"WITH NAME = N'backup-platform', {copy_only}{compress}CHECKSUM, "
                    f"STATS = 10, INIT")

        # 复用探测：上次 BACKUP 已完成但产物拉回中断 → 跳过重跑 BACKUP
        reuse = False
        if ssh_host:
            try:
                _c = remote_dump._connect(ssh_host)
                try:
                    reuse = bool(remote_dump.remote_artifact_ready(
                        _c, remote_marker, min_size=1)["reusable"])
                finally:
                    try:
                        _c.close()
                    except Exception:
                        pass
            except Exception:
                reuse = False

        if reuse:
            self.logger.info("[%s] 复用远端已完成备份产物 %s，跳过 BACKUP 执行",
                             self.task_name, disk_path)
            start = time.time()
            rc, out, err = 0, "", ""
        else:
            start = time.time()
            try:
                rc, out, err = self._exec_tsql(tsql, ssh_host=ssh_host)
            except Exception as e:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    simulated=False,
                                    message=f"SQL Server 备份执行失败: {e}")
            if rc != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, simulated=False,
                    stdout=out, stderr=err,
                    message=f"BACKUP 失败(rc={rc}): {(err or out)[:500]}")

        # 服务器端产物存在性与大小
        size = 0
        if ssh_host:
            try:
                client = remote_dump._connect(ssh_host)
                try:
                    if win:
                        check = (f"powershell -NoProfile -Command \""
                                 f"if (Test-Path '{disk_path}') "
                                 f"{{ (Get-Item '{disk_path}').Length }} "
                                 f"else {{ 'missing' }}\"")
                    else:
                        check = (f"stat -c %s {_sh(disk_path)} 2>/dev/null "
                                 f"|| echo missing")
                    _, out2, _rc2 = _ssh_exec_pipe(
                        client,
                        remote_dump._wrap_login(check, windows=win), timeout=60)
                    txt = _to_text(out2).strip()
                    size = 0 if txt == "missing" else int(txt or 0)
                    # 写远端完成标记：下次重试据此复用，**不重跑 BACKUP**
                    if (not reuse) and size > 0:
                        remote_dump.mark_remote_artifact_done(
                            client, remote_marker, size=size,
                            note=f"sqlserver {fname}")
                finally:
                    try:
                        client.close()
                    except Exception:
                        pass
            except Exception:
                pass

        # 断点续传拉回产物（中断后从已传字节继续，不重跑 BACKUP）
        out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        local_path = os.path.join(out_dir, fname)
        resumed = False
        try:
            client = remote_dump._connect(ssh_host)
            try:
                _r = remote_dump.pull_artifact_streaming(
                    client, remote_ref, local_path, task=self.task,
                    key="mssql.bak", db_type=f"{self.db_type}_bak",
                    host_key=(ssh_host or {}).get("host_key", ""),
                    has_rc=False, stable_secs=3,
                    label=os.path.basename(fname), min_size=1024)
                resumed = bool(_r.get("resumed"))
                local_path = _r["path"]
                # 已完整拉回 → 清理远端产物与完成标记（服务器不留产物）
                remote_dump.cleanup_remote_artifacts(
                    client, [remote_ref, remote_marker])
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        except Exception as e:
            if size > 0:
                return BackupResult(
                    success=True, status=BackupStatus.SUCCESS,
                    backup_path=disk_path, size_bytes=size,
                    duration_sec=round(time.time() - start, 3),
                    simulated=False,
                    message=f"BACKUP 成功但产物拉回失败（保留在服务器 {disk_path}）: {e}")
            return BackupResult(
                success=False, status=BackupStatus.FAILED, simulated=False,
                message=f"备份产物拉回失败: {e}")

        size = os.path.getsize(local_path) or size
        checksum = db.sha256_file(local_path)
        hk = (ssh_host or {}).get("host_key", "remote")
        if bt == BackupType.INCREMENTAL:
            op_label = "日志备份(BACKUP LOG)"
        elif bt == BackupType.DIFFERENTIAL:
            op_label = "差异备份(WITH DIFFERENTIAL)"
        else:
            op_label = "完整备份(BACKUP DATABASE)"
        msg = (f"SQL Server {op_label}成功: [{db_name}] → "
               f"{os.path.basename(local_path)} ({db.human_size(size)})，"
               f"经 SSH 自 {hk} 拉回"
               f"{'（' + stage_note + '）' if stage_note else ''}"
               f"{'（复用上次远端产物，未重跑备份）' if reuse else ''}"
               f"{'（断点续传）' if resumed else ''}"
               f"{ver_note}{ag_note}")
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=local_path, size_bytes=size,
            duration_sec=round(time.time() - start, 3),
            stdout=out, stderr=err, simulated=False,
            checksum=checksum, message=msg)

    # ------------------------------------------------------------------
    # 恢复（SFTP 推送 → RESTORE FILELISTONLY → RESTORE DATABASE WITH MOVE/REPLACE）
    # ------------------------------------------------------------------
    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        # JDBC 逻辑产物（.sql/.sql.gz）回放：无需 SSH
        if backup_path and backup_path.endswith((".sql", ".sql.gz")):
            return self._restore_jdbc_logical(backup_path, kwargs)
        from core import remote_dump
        ssh_host = remote_dump.resolve_ssh_host(self.task)
        if not ssh_host:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message="SQL Server 恢复需要 SSH 通道推送 .bak 到服务器"
                        "（请纳管主机或在任务中配置 SSH 凭据）")
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=f"备份文件不存在: {backup_path}")

        target_db = (kwargs.get("target_db") or self.task.get("db_name") or "").strip()
        if not target_db:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message="恢复必须指定目标库名")

        win = self._is_win(ssh_host)
        sep = "\\" if win else "/"
        try:
            bdir = self._backup_dir(ssh_host)
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path, simulated=False,
                                message=f"解析备份目录失败: {e}")

        fname = os.path.basename(backup_path)
        disk_path = f"{bdir}{sep}{fname}"

        # 1) SFTP 推送 .bak 到服务器备份目录
        try:
            client = remote_dump._connect(ssh_host)
            sftp = client.open_sftp()
            try:
                remote_ref = disk_path.replace("\\", "/") if win else disk_path
                sftp.close()
                remote_dump.sftp_put_resumable(
                    client, backup_path, remote_ref, label="mssql .bak 推送")
            finally:
                sftp.close()
                try:
                    client.close()
                except Exception:
                    pass
        except Exception as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=f"推送备份文件到服务器失败: {e}")

        # 2) RESTORE FILELISTONLY 获取逻辑文件名（官方推荐，配合 WITH MOVE）
        moves = ""
        try:
            rc, out, _e = self._exec_tsql(
                f"RESTORE FILELISTONLY FROM DISK = N'{disk_path}'",
                ssh_host=ssh_host, timeout=300, col_sep="|")
            if rc == 0:
                moves = self._build_move_clauses(out, target_db, win, ssh_host)
        except Exception:
            moves = ""  # 解析失败时不阻塞：同实例恢复通常无需 MOVE

        # 3) 官方还原：RESTORE DATABASE ... WITH MOVE, REPLACE, RECOVERY
        # T-SQL 语法要求 MOVE 必须位于 WITH 之后：
        # RESTORE DATABASE [db] FROM DISK = N'..' WITH MOVE .., REPLACE, RECOVERY
        # moves 为空时同样成立（退化为 WITH REPLACE, RECOVERY）。
        tsql = (f"RESTORE DATABASE [{target_db}] FROM DISK = N'{disk_path}' "
                f"WITH {moves}REPLACE, RECOVERY")
        start = time.time()
        rc, out, err = self._exec_tsql(tsql, ssh_host=ssh_host)
        if rc != 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                stdout=out, stderr=err,
                message=f"RESTORE 失败(rc={rc}): {(err or out)[:500]}")

        # 4) 清理服务器端临时 .bak（best-effort）
        self._cleanup_remote_file(ssh_host, disk_path, win)

        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=backup_path,
            duration_sec=round(time.time() - start, 3),
            stdout=out, simulated=False,
            message=f"SQL Server 恢复成功: [{target_db}] FROM DISK=N'{fname}' "
                    f"(WITH REPLACE, RECOVERY)")

    def _cleanup_remote_file(self, ssh_host: dict, disk_path: str, win: bool):
        try:
            from core.engines.file import _ssh_exec_pipe
            from core import remote_dump
            client = remote_dump._connect(ssh_host)
            try:
                if win:
                    cleanup = (f"powershell -NoProfile -Command "
                               f"\"Remove-Item -Force '{disk_path}' "
                               f"-ErrorAction SilentlyContinue\"")
                else:
                    cleanup = f"rm -f {_sh(disk_path)}"
                _ssh_exec_pipe(client,
                               remote_dump._wrap_login(cleanup, windows=win),
                               timeout=60)
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        except Exception:
            pass

    def _build_move_clauses(self, filelistonly_out: str, target_db: str,
                            win: bool, ssh_host: dict) -> str:
        """解析 RESTORE FILELISTONLY 输出，构造 WITH MOVE 子句。"""
        try:
            data_dir = self._instance_path(ssh_host, "InstanceDefaultDataPath")
            log_dir = self._instance_path(ssh_host, "InstanceDefaultLogPath")
        except Exception:
            return ""
        if not data_dir:
            return ""
        sep = "\\" if win else "/"
        moves = []
        for line in (filelistonly_out or "").splitlines():
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 4:
                continue
            logical, ftype = parts[0], (parts[2] or "").upper()[:1]
            if not logical or logical in ("LogicalName",) or logical.startswith("-"):
                continue
            if ftype not in ("D", "L"):
                continue
            ext = ".mdf" if ftype == "D" else ".ldf"
            dest_dir = data_dir if ftype == "D" else (log_dir or data_dir)
            fname = f"{target_db}_{logical.replace(' ', '_')}{ext}"
            dest = f"{dest_dir}{sep}{fname}"
            moves.append(f"MOVE N'{logical}' TO N'{dest}',")
        return " ".join(moves) + " " if moves else ""

    def _compress_option(self, major: int) -> str:
        """BACKUP 的 COMPRESSION 选项：SQL Server 2008 起支持，2005(major=9) 必须关闭。

        major=0 表示版本探测失败：保持旧行为（带 COMPRESSION），由 SQL Server
        自己报错，不在这里猜测。
        """
        return "COMPRESSION, " if (major == 0 or major >= 10) else ""

    def _ag_role(self, ssh_host: dict = None) -> str:
        """当前实例在 Always On 可用性组中的角色。

        返回 PRIMARY / SECONDARY / RESOLVING，未启用 AG 或查询失败返回空串。
        走已有的 sqlcmd/SSH 通道（零安装），不额外依赖任何客户端。
        """
        try:
            rc, out, _e = self._exec_tsql(
                "SET NOCOUNT ON; SELECT role_desc FROM "
                "sys.dm_hadr_availability_replica_states WHERE is_local = 1;",
                ssh_host=ssh_host, timeout=120)
        except Exception:  # noqa: BLE001 - 老版本/无权限都按"非 AG"处理
            return ""
        if rc != 0:
            return ""
        for line in (out or "").splitlines():
            t = line.strip().upper()
            if t in ("PRIMARY", "SECONDARY", "RESOLVING"):
                return t
        return ""

    def _ag_primary_name(self, ssh_host: dict = None) -> str:
        """可用性组主副本名（仅用于提示用户改连目标），查不到返回空串。"""
        try:
            rc, out, _e = self._exec_tsql(
                "SET NOCOUNT ON; SELECT ar.replica_server_name FROM "
                "sys.dm_hadr_availability_replica_states s JOIN "
                "sys.availability_replicas ar ON ar.replica_id = s.replica_id "
                "WHERE s.role_desc = 'PRIMARY';", ssh_host=ssh_host, timeout=120)
        except Exception:  # noqa: BLE001
            return ""
        if rc != 0:
            return ""
        for line in (out or "").splitlines():
            t = line.strip()
            low = t.lower()
            if t and not t.startswith("(") and "rows affected" not in low:
                return t
        return ""

    def _server_major(self, ssh_host: dict = None) -> int:
        """探测 SQL Server 主版本：9=2005、10=2008、11=2012…，失败返回 0。

        2005 没有 SERVERPROPERTY('ProductMajorVersion')（2008 才有），
        因此用 ProductVersion 前缀解析；探测失败按 0 处理（保持旧行为）。
        """
        import re as _re
        try:
            rc, out, _e = self._exec_tsql(
                "SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(64));",
                ssh_host=ssh_host, timeout=60)
        except Exception:
            return 0
        if rc != 0:
            return 0
        for ln in (out or "").splitlines():
            s = ln.strip()
            if not s or s.lower() == "null":
                continue
            if s.startswith("(") or set(s) <= {"-"}:
                continue
            m = _re.match(r"(\d+)", s)
            if m:
                try:
                    return int(m.group(1))
                except Exception:
                    return 0
        return 0


    def _instance_path(self, ssh_host: dict, prop: str) -> str:
        """查询 SERVERPROPERTY 路径属性，过滤 sqlcmd 表头/分隔线/行数脚注。"""
        rc, out, _e = self._exec_tsql(
            f"SELECT CAST(SERVERPROPERTY('{prop}') AS nvarchar(260));",
            ssh_host=ssh_host, timeout=60)
        if rc != 0:
            return ""
        for ln in (out or "").splitlines():
            s = ln.strip()
            if not s or s.lower() == "null":
                continue
            if s.startswith("(") or set(s) <= {"-"} or s.lower() == prop.lower():
                continue
            return s.rstrip("/\\")
        return ""

    # ------------------------------------------------------------------
    # 库清单 / 校验
    # ------------------------------------------------------------------
    def list_databases(self) -> list:
        """列出业务库（database_id>4 即排除 master/tempdb/model/msdb，且 state=0）。"""
        try:
            rc, out, _e = self._exec_tsql(
                "SELECT name FROM sys.databases WHERE database_id > 4 "
                "AND state = 0 ORDER BY name;", timeout=60)
        except Exception:
            return []
        if rc != 0:
            return []
        # 过滤 sqlcmd 表头/分隔线/行数脚注
        skip_prefixes = ("(", "-",)
        return [ln.strip() for ln in (out or "").splitlines()
                if ln.strip() and ln.strip() not in _SYSTEM_DBS
                and not ln.strip().startswith(skip_prefixes)
                and ln.strip() != "name"]

    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        """恢复校验：文件存在/SHA256 + 官方 RESTORE VERIFYONLY WITH CHECKSUM。"""
        options = options or {}
        backup_path = (record.get("backup_path") or record.get("output_path") or "")
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"备份文件不存在: {backup_path}")
        checksum = record.get("checksum") or ""
        if checksum.startswith("sha256:"):
            import hashlib
            h = hashlib.sha256()
            with open(backup_path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            if h.hexdigest() != checksum.split(":", 1)[1]:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message="SHA256 校验不一致，备份文件已损坏")

        # RESTORE VERIFYONLY（官方校验语法）：需把产物放回服务器备份目录
        from core import remote_dump
        ssh_host = remote_dump.resolve_ssh_host(self.task)
        if not ssh_host:
            return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                message="文件存在且 SHA256 校验通过"
                                        "（未配置 SSH，跳过 RESTORE VERIFYONLY）")
        win = self._is_win(ssh_host)
        sep = "\\" if win else "/"
        try:
            bdir = self._backup_dir(ssh_host)
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"解析备份目录失败: {e}")
        fname = os.path.basename(backup_path)
        disk_path = f"{bdir}{sep}{fname}"
        client = remote_dump._connect(ssh_host)
        sftp = client.open_sftp()
        try:
            remote_ref = disk_path.replace("\\", "/") if win else disk_path
            sftp.close()
            remote_dump.sftp_put_resumable(
                client, backup_path, remote_ref, label="mssql .bak 恢复推送")
        finally:
            sftp.close()
            try:
                client.close()
            except Exception:
                pass
        rc, out, err = self._exec_tsql(
            f"RESTORE VERIFYONLY FROM DISK = N'{disk_path}' WITH CHECKSUM;",
            ssh_host=ssh_host, timeout=1800)
        self._cleanup_remote_file(ssh_host, disk_path, win)
        if rc != 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=f"RESTORE VERIFYONLY 失败(rc={rc}): {(err or out)[:400]}")
        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                            message="SHA256 校验通过；服务器端 RESTORE VERIFYONLY "
                                    "WITH CHECKSUM 通过（备份可恢复）")
