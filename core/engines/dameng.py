# -*- coding: utf-8 -*-
"""
DM 达梦（Dameng）逻辑备份/恢复引擎。

本文件实现 DamengEngine，基于达梦官方逻辑导出/导入工具 dexp / dimp 完成
备份（backup）与恢复（restore）。仅依赖 Python 标准库与达梦客户端可执行文件，
不引入任何第三方包。

================== 达梦 dexp / dimp 前置条件 ==================
1. 必须在执行节点安装 DM 数据库客户端（如 DM8），dexp 与 dimp 位于客户端
   安装目录的 bin 子目录下（例如 $DM_HOME/bin/dexp、bin/dimp）。
2. 需将 dexp、dimp 所在目录加入系统 PATH，或确保 `shutil.which("dexp")`
   / `shutil.which("dimp")` 能够探测到，否则引擎将走仿真兜底。
3. 连接目标库需要数据库用户名、密码、主机与端口（达梦默认端口 5236）。
   达梦逻辑导出工具的惯例是将密码直接写在 USERID 参数中，形如:
       USERID=用户名/密码@主机:端口
   即密码随命令行参数传递（而非独立 -p 选项）。这是达梦 dexp/dimp 的固定
   语法，平台已在 message 中明确说明，便于运维知悉此行为。
4. 本引擎执行的是“逻辑导出”（dexp 生成 .dmp 逻辑转储文件），属于逻辑备份，
   与物理备份工具 dmrman 不同。达梦 dexp 本身不支持真正的增量/差异逻辑导出，
   因此本引擎对 incremental / differential 类型回退为 full，并在 message
   中提示应使用 dmrman 做物理增量备份。
==============================================================
"""

import os
import time
import re
import json
import shlex

import config
import core.db as db
from core.engines.base import (
    BackupEngine,
    BackupType,
    BackupMode,
    BackupStatus,
    BackupResult,
)


def _tail_text(text: str, n: int = 600) -> str:
    """取输出末尾的**有效片段**：剥 ANSI 转义/控制字符、去空行。

    2026-11-29 真机暴露：达梦 disql 的 stdout 尾部是大量 ANSI 控制序列与空行，
    直接 `online_out[-600:]` 取到的是空白 → 日志变成
    「联机物理备份失败，尝试 dmrman 兜底: 」（原因为空，无法排障）。
    """
    import re as _re
    s = _re.sub(r"\x1b\][^\x07]*(\x07|$)", "", text or "")
    s = _re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", s)
    s = s.replace("\r", "")
    lines = [ln.rstrip() for ln in s.splitlines()]
    lines = [ln for ln in lines if ln.strip()]
    return ("\n".join(lines))[-int(n):]


class DamengEngine(BackupEngine):
    """达梦 DM 逻辑备份引擎，基于 dexp / dimp。"""

    db_type = "dameng"
    display_name = "DM 达梦"
    # dexp 负责导出（备份），dimp 负责导入（恢复）
    required_clients = ["dexp", "dimp"]
    # 物理备份：达梦自带 dmrman 工具
    physical_bundled_tools = ["dmrman"]
    # 远端工具探测用户：dexp/dimp/dmrman 仅在 dmdba 用户 profile PATH 中可见
    tool_check_user = "dmdba"

    # ---------------- 内部辅助 ----------------
    def _parse_extra(self) -> dict:
        """解析 task 中的 extra_options（JSON 字符串），返回字典。

        可能包含:
            schemas: 需要导出的模式列表或逗号字符串，如 ["SYSDBA","TEST"] 或 "SYSDBA,TEST"
            owner:   按属主（用户）导出，字符串
        解析失败时返回空字典，不影响主流程。
        """
        raw = self.task.get("extra_options") or ""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    def _connect_userid(self) -> str:
        """构造达梦 dexp/dimp 的连接串 USERID=用户/密码@主机:端口。

        注意：按达梦惯例，密码直接嵌入 USERID（明文出现在命令行参数），
        这是 dexp/dimp 的连接语法要求。密码含 @ 等特殊字符时必须用
        双引号包裹，否则连接串会被密码中的 @ 截断导致登录失败。
        """
        user = self.task.get("username") or ""
        pw = self.task.get("password") or ""  # task 中密码为已解密明文
        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 5236
        # 含字母数字以外字符（@ / : 等）的密码用双引号包裹（达梦官方语法）
        if pw and not pw.isalnum():
            pw = '"{0}"'.format(pw)
        return "{user}/{pw}@{host}:{port}".format(
            user=user, pw=pw, host=host, port=port
        )

    def _connect_userid_only(self) -> str:
        """仅返回「用户/密码」部分（不含 @host:port），配合 HOST=/PORT= 使用。

        为什么需要：密码含 `@` 时，`USERID=SYSDBA/"Dameng@123"@host:port`
        会被 dimp 按**第一个 @** 截断——实测日志 `servername is 123@127.0.0.1`
        → `-70028 创建SOCKET连接失败`；而 dimp 随后仍打印「成功终止导入,
        出现1个警告」并返回 rc=2，平台旧逻辑据此判成功（假成功）。
        把主机端口拆成独立参数后，密码里的 @ 不再参与切分。
        """
        user = self.task.get("username") or ""
        pw = self.task.get("password") or ""
        if pw and not pw.isalnum():
            pw = '"{0}"'.format(pw)
        return "{0}/{1}".format(user, pw)

    def _scope_args(self, extra: dict, target_db: str = None,
                  include_tables: bool = True) -> list:
        """根据范围参数生成 dexp/dimp 的限定参数。

        优先级:
            1. 恢复时若传入 target_db，则作为目标 schema 映射到 SCHEMAS。
            2. 否则若 extra_options 指定了 schemas，则使用 SCHEMAS=...。
            3. 否则若 extra_options 指定了 owner，则使用 OWNER=...。
            4. 否则使用 FULL=Y（整库导出/导入）。
        """
        # 目标库映射到 SCHEMAS（恢复场景，170:5236 实测可用）。
        # 显式 remap_schema=1 且给出源 schema 时改用 REMAP_SCHEMA=源:目标，
        # 保持对象归属重映射语义（与 Oracle REMAP_SCHEMA 对齐）。
        if target_db:
            src = (extra.get("remap_source_schema") or extra.get("schema")
                   or extra.get("owner")) or ""
            if not src:
                # 备份范围常用 extra.schemas 指定（["E2E_DM"] / "A,B"），
                # 恢复时它也代表 dump 里对象的源归属——必须作为 REMAP 的源。
                sc = extra.get("schemas")
                if isinstance(sc, (list, tuple)):
                    src = sc[0] if sc else ""
                elif isinstance(sc, str):
                    src = sc.split(",")[0]
            if not src:
                src = (extra.get("db_name")
                       or (getattr(self, "task", None) or {}).get("db_name") or "")
            src_u = str(src or "").strip().upper()
            tgt_u = str(target_db).strip().upper()
            # 2026-11-13 170 真机实测缺陷：dimp 的 SCHEMAS= 是「从 dump 里
            # 挑选源模式」的过滤器，不是目标重映射——恢复到异名模式时用
            # SCHEMAS=<目标> 会把全部对象过滤掉，dimp 仍 rc=0，平台报
            # "恢复成功"但目标模式空（假成功）。异名必须用 REMAP_SCHEMA。
            if src_u and src_u != tgt_u:
                return ["REMAP_SCHEMA={0}:{1}".format(src_u, tgt_u)]
            return ["SCHEMAS={0}".format(target_db)]

        schemas = extra.get("schemas")
        # 单表优先：tables 存在时不能让 SCHEMAS 抢先返回（否则静默导整模式）
        if schemas and not (include_tables and extra.get("tables")):
            # 兼容 list 与逗号字符串两种写法
            if isinstance(schemas, (list, tuple)):
                schemas_str = ",".join(str(s) for s in schemas)
            else:
                schemas_str = str(schemas)
            return ["SCHEMAS={0}".format(schemas_str)]

        owner = extra.get("owner")
        if owner and not (include_tables and extra.get("tables")):
            return ["OWNER={0}".format(owner)]

        # 单表导出：dexp 的 TABLES 与 SCHEMAS/OWNER/FULL 是互斥「导出模式」，
        # 同时给出会 rc=1「暂时不支持多种导出模式」（170:5236 实测）。
        # 因此只输出 TABLES，并把裸表名补成 schema.table 精确定位，
        # 否则 dexp 会按连接用户（SYSDBA）的默认 schema 找表、导错对象。
        # 恢复路径（dimp）单独用 kwargs.tables 处理，避免重复参数。
        tables = extra.get("tables")
        if include_tables and tables:
            if isinstance(tables, (list, tuple)):
                names = [str(x).strip() for x in tables if str(x).strip()]
            else:
                names = [x.strip() for x in str(tables).split(",") if x.strip()]
            if names:
                schemas = extra.get("schemas")
                if isinstance(schemas, (list, tuple)):
                    schemas = schemas[0] if schemas else ""
                elif isinstance(schemas, str):
                    schemas = schemas.split(",")[0]
                sc = (extra.get("schema") or schemas or extra.get("owner")
                      or extra.get("db_name")
                      or (getattr(self, "task", None) or {}).get("db_name") or "")
                sc = str(sc).strip().strip('"')
                if sc:
                    names = [n if "." in n else "{0}.{1}".format(sc, n)
                             for n in names]
                return ["TABLES={0}".format(",".join(names))]

        return ["FULL=Y"]

    # ---------------- 逻辑通道选择（2026-11-25） ----------------
    _LOGICAL_CHANNELS = ("auto", "tool", "jdbc")

    def _logical_channel(self) -> str:
        """任务级逻辑导出通道：auto（默认，先工具后 JDBC）/ tool / jdbc。"""
        ch = str(self._parse_extra().get("logical_channel") or "auto").strip().lower()
        return ch if ch in self._LOGICAL_CHANNELS else "auto"

    def _jdbc_engine(self):
        """达梦 JDBC 逻辑引擎（同一任务参数，平台侧零客户端）。"""
        from core.engines.dameng_jdbc import DamengJDBCEngine
        return DamengJDBCEngine(self.task, self.storage_root, self.logger)

    def _jdbc_probe(self) -> tuple:
        try:
            return self._jdbc_engine().probe()
        except Exception as e:                       # noqa: BLE001
            return False, "%s: %s" % (type(e).__name__, str(e)[:200])

    def _tools_ready(self) -> tuple:
        """dexp/dimp 是否真的可执行（本机 → SSH 远端），实例内缓存。"""
        cached = getattr(self, "_tools_ready_info", None)
        if cached is not None:
            return cached
        ok, detail = self.check_client()
        if ok:
            info = (True, "本机 dexp/dimp 就绪")
            self._tools_ready_info = info
            return info
        from core import remote_dump
        try:
            ssh = remote_dump.resolve_ssh_host(self.task)
        except Exception:                            # noqa: BLE001
            ssh = None
        if ssh:
            if str(ssh.get("os_type") or "").lower() == "windows":
                # Windows 服务器的 dexp.exe 需要 cmd 通道执行，平台当前只对
                # SQL Server 打通了 cmd 通道；这里不假装就绪，直接引导 JDBC。
                info = (False,
                        "数据库服务器为 Windows（%s），dexp.exe 需 Windows 命令"
                        "通道执行，该组合暂未打通" % (ssh.get("host_key") or ""))
                self._tools_ready_info = info
                return info
            ok2, msg2 = self._preflight_remote_logical(ssh)
            info = ((True, "数据库服务器远端 dexp/dimp 就绪（%s）" %
                     (ssh.get("host_key") or "")) if ok2 else (False, msg2))
            self._tools_ready_info = info
            return info
        info = (False, "%s；且未配置 SSH 通道（平台机是 Linux，看不到 Windows "
                       "实例上的 dexp.exe）" % detail)
        self._tools_ready_info = info
        return info

    def _logical_route(self) -> tuple:
        """决定逻辑备份走哪条通道：("tool"|"jdbc"|None, 说明)。"""
        ch = self._logical_channel()
        tool_ok, tool_msg = self._tools_ready()
        if ch == "tool":
            if tool_ok:
                return "tool", tool_msg
            return None, tool_msg + "（任务已固定为「客户端工具通道」，不会自动改用 JDBC）"
        if ch == "jdbc":
            jok, jmsg = self._jdbc_probe()
            return ("jdbc", jmsg) if jok else (None, "JDBC 逻辑导出通道不可用：" + jmsg)
        if tool_ok:
            return "tool", tool_msg
        jok, jmsg = self._jdbc_probe()
        if jok:
            # 工具失败原因写日志（预检弹窗只留 200 字，长文案会把关键结论截掉）
            self.logger.warning("[%s] dexp/dimp 不可用：%s", self.task_name,
                                str(tool_msg)[:300])
            return "jdbc", ("未发现可用的 dexp/dimp，已自动改用 JDBC 逻辑导出"
                            "通道（%s）" % jmsg)
        return None, ("dexp/dimp 不可用（%s）；JDBC 逻辑导出通道也不可用（%s）"
                      % (str(tool_msg)[:120], jmsg))

    def preflight(self) -> tuple:
        """前置检查：逻辑备份按通道选择判定，物理备份沿用基类。

        2026-11-25 现场问题：达梦实例在 Windows 上，平台机（Linux）没有
        dexp/dimp，旧逻辑直接报「缺少客户端工具」，而 JDBC 明明连得上。
        现在 auto 模式下自动落到 JDBC 逻辑导出通道，不再误判为能力缺失。
        """
        if (self._parse_extra() or {}).get("custom_script"):
            return super().preflight()
        if self.backup_mode == BackupMode.PHYSICAL:
            return super().preflight()
        route, reason = self._logical_route()
        if route == "tool":
            return True, "逻辑备份通道：客户端工具（%s）" % reason
        if route == "jdbc":
            return True, ("逻辑备份通道：JDBC 逻辑导出（%s）。"
                          "该通道导出表结构与数据，不含视图/存储过程/触发器/权限"
                          "——需要完整对象请配置 dexp 客户端通道。" % reason)
        return False, (
            "达梦逻辑备份通道不可用：%s。可选处置：① 在任务高级选项把「逻辑导出"
            "通道」设为 JDBC（并在【JDBC 驱动】页注册达梦驱动 jar）；② 为数据库"
            "服务器启用 OpenSSH 并纳管为 SSH 主机（Linux 服务器），平台自动探测 "
            "dexp；③ 在平台机安装达梦客户端并把 bin 目录填入「备份命令所在目录」。"
            % reason)

    # ---------------- 备份 ----------------
    def backup(self, backup_type: BackupType) -> BackupResult:
        """达梦备份：按 backup_mode 分发物理(dmrman)/逻辑(dexp)。

        逻辑备份优先在 SSH 备份机/数据库服务器执行 dexp，失败再回退本机。
        """
        if self.task.get("demo_only"):
            return self._simulate_backup(backup_type, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_backup(backup_type, "DEMO_MODE=on 强制仿真")

        if self.backup_mode == BackupMode.PHYSICAL:
            # 物理备份：优先 SSH 远端 dmrman，失败再回退本机
            return self._try_remote_then_local(
                lambda ssh_host: self._backup_physical_remote(ssh_host, backup_type),
                lambda: self._backup_physical(backup_type),
                "达梦 物理备份(dmrman)",
            )

        # 逻辑备份：按通道选择（auto 先 dexp/dimp，缺失时自动改走 JDBC）
        route, reason = self._logical_route()
        if route is None:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="达梦逻辑备份通道不可用：" + reason)
        if route == "jdbc":
            self.logger.warning("[%s] 达梦逻辑备份改用 JDBC 通道：%s",
                                self.task_name, reason)
            res = self._jdbc_engine().backup(backup_type)
            if res and getattr(res, "success", False):
                res.message = ("%s（通道：JDBC 逻辑导出；%s；仅含表结构与数据，"
                               "不含视图/存储过程/权限）"
                               % (res.message or "", reason))
                res.detail_log = (getattr(res, "detail_log", "") or "") + \
                    "\n[通道选择] %s" % reason
            elif res is not None:
                res.message = "达梦 JDBC 逻辑备份失败：%s" % (res.message or "")
            return res

        return self._try_remote_then_local(
            lambda ssh_host: self._backup_logical_remote(ssh_host, backup_type),
            lambda: self._backup_logical_local(backup_type),
            "达梦 逻辑备份(dexp)",
        )

    def _backup_physical(self, backup_type: BackupType) -> BackupResult:
        """物理备份：dmrman。"""
        out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        ts = self._timestamp()
        # dmrman 只认 .sql 后缀的脚本文件（.cmd 会报 -2423 postfix invalid）
        script = os.path.join(out_dir, f"dmrman_{ts}.ctl")
        with open(script, "w") as f:
            f.write(f"BACKUP DATABASE FULL TO {out_dir};\nexit;\n")
        start = time.time()
        ret = self._run(["dmrman", f"CTLFILE={script}"], timeout=7200)
        dur = round(time.time()-start, 3)
        if ret["returncode"] != 0:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"dmrman 物理备份失败: {ret.get('stderr','')[:500]}")
        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                            backup_path=out_dir, duration_sec=dur,
                            message="达梦 物理备份(dmrman)成功")

    def _backup_physical_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """物理备份：通过 SSH 在远端达梦服务器执行联机全量备份，再把备份集
        打成 tar.gz 经 SFTP 拉回本机落盘并计算 size/sha256。

        实现说明（E2E 已在 DM8 真机验证）：
        - **联机备份优先**：实例运行中时 dmrman（离线工具）无法备份，正确做法是
          经 disql 执行 `BACKUP DATABASE FULL BACKUPSET '<dir>'`（要求归档模式）。
          工具路径与归档目录均动态准备：备份目录 chown 给 dmdba（dmserver 运行
          用户）避免权限拒绝。
        - **dmrman 离线兜底**：disql 失败时再尝试 dmrman 脚本方式（仅当实例
          已关闭时才可能成功，作为兜底保留）。
        - 产物以「备份集目录非空」为真实判据，不以 disql 退出码为准。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe

        ts = self._timestamp()
        client = remote_dump._connect(ssh_host)
        sftp = client.open_sftp()
        # 固定产物形态：远端路径**确定性**（按任务固定，不含随机时间戳），
        # 备份成功后写完成标记 → 拉回中断时重试直接续传，**不重跑 DM 备份**。
        tid = int(self.task.get("id") or 0)
        _dm_os_user = self._resolve_check_user(ssh_host)
        remote_dir = f"/home/{_dm_os_user}/dm_bkp_t{tid}"
        remote_tar = f"{remote_dir}.tar.gz"

        try:
            # 0) 复用探测：上次联机/dmrman 备份已跑完，只是拉回中断
            #    （2026-11-28 起远端不再落 tar.gz，产物就是备份集目录本身）
            ready = remote_dump.remote_artifact_ready(client, remote_dir,
                                                      is_dir=True, min_size=1)
            _is_incr = (str(getattr(backup_type, "value", backup_type))
                        == "incremental")
            # 增量**禁止复用**：全量后我们刻意保留了基备目录（供增量依赖），
            # 若按"目录有内容就复用"判定，增量会直接复用上次全量产物，
            # 出现"增量成功但根本没跑 INCREMENT"的假增量（2026-11-29 实测）。
            reuse = bool(ready["reusable"]) and not _is_incr
            if reuse:
                self.logger.info("[%s] 复用远端已完成备份集 %s（%s），跳过 DM 备份执行",
                                 self.task_name, remote_dir,
                                 db.human_size(ready["size"]))

            # 1) 建备份目录并 chown 给数据库 OS 用户（dmserver 以该用户运行，
            #    备份集由服务端进程写入，必须可写）；非复用路径清空上次残留
            if not reuse:
                # 达梦联机增量（BACKUP DATABASE INCREMENT）要求**同一 BACKUPSET
                # 目录里保留基础备份**：增量前绝不能清空该目录（实测清空后
                # 报 [-8036] No base backup or no base backup matched）。
                if _is_incr:
                    prep = (f"mkdir -p {remote_dir} "
                            f"&& chown {_dm_os_user} {remote_dir} "
                            f"&& chmod 755 {remote_dir}")
                else:
                    prep = (f"rm -rf {remote_dir} {remote_tar} "
                            f"&& mkdir -p {remote_dir} "
                            f"&& chown {_dm_os_user} {remote_dir} "
                            f"&& chmod 755 {remote_dir}")
                _ssh_exec_pipe(client, remote_dump._wrap_login(prep), timeout=60)
            if _is_incr:
                _chk, _ce, _crc = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(
                        f"find {remote_dir} -maxdepth 2 -name '*.bak' | head -1"),
                    timeout=30)
                _chk_text = (_chk.decode("utf-8", "replace")
                             if isinstance(_chk, bytes) else _chk) or ""
                if not _chk_text.strip():
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        message=(f"达梦增量备份缺少基础备份：远端 {remote_dir} 内没有 .bak。"
                                 "请先执行一次「全量」物理备份（全量完成后平台会保留该"
                                 "基备目录，供后续增量使用），再重试增量。"))

            # 2) 联机备份：disql 执行 BACKUP DATABASE（SQL 写文件执行，避免引号嵌套）
            disql_bin = remote_dump.resolve_remote_tool(ssh_host, "disql",
                                                        check_user=_dm_os_user)
            online_out = ""
            online_ok = bool(reuse)      # 复用时视作已成功，跳过全部备份执行
            if disql_bin and not reuse:
                pw = db.decrypt_secret(self.task.get("password") or "")
                user = self.task.get("username") or "SYSDBA"
                port = self.task.get("port") or 5236
                # 控制脚本落任务脚本目录（不写客户机 /tmp：tmpfs/noexec/残留）
                sql_path = remote_dump.script_dir(
                    client, self.task, "dameng_physical",
                    log=self.logger.warning) + f"/dm_online_bkp_{ts}.sql"
                # 增量物理备份：基于最近一次基备份集；PITR 链路 = 全量基备 +
                # 增量链 + 归档日志（recover until time）
                incr_kw = "INCREMENT " if str(
                    getattr(backup_type, "value", backup_type)) == "incremental" else ""
                with sftp.open(sql_path, "w") as f:
                    f.write(f"BACKUP DATABASE {incr_kw}BACKUPSET '{remote_dir}';\n"
                            f"SELECT CUR_LSN FROM V$RLOG;\nexit\n")
                try:
                    sftp.chmod(sql_path, 0o644)
                except Exception:
                    pass
                # 密码含特殊字符时用双引号包裹（达梦官方语法）
                if pw and not pw.isalnum():
                    pw = '"{0}"'.format(pw)
                shell = (f"timeout 7200 {disql_bin} "
                         f"{shlex.quote(user + '/' + pw + '@localhost:' + str(port))} "
                         f"\\`{sql_path}")
                start = time.time()
                out, err, rc = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(shell), timeout=7260)
                duration = round(time.time() - start, 3)
                online_out = (out.decode("utf-8", "replace")
                              if isinstance(out, bytes) else out) or ""
                # 产物判据：备份集目录下出现真实备份文件（.bak/.meta）
                check_cmd = (f"find {remote_dir} -type f \\( -name '*.bak' -o "
                             f"-name '*.meta' \\) | head -3")
                chk_out, _e2, _rc2 = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(check_cmd), timeout=30)
                chk_text = (chk_out.decode("utf-8", "replace")
                            if isinstance(chk_out, bytes) else chk_out) or ""
                online_ok = bool(chk_text.strip())
                if not online_ok:
                    snippet = _tail_text(online_out, 600)
                    if "DMAP" in snippet or "-7170" in snippet:
                        hint = ("；提示：达梦联机备份依赖 DmAPService（dmap 辅助进程）。"
                                "请在数据库服务器上启动：使用数据库实际操作系统账号执行 nohup <DM_HOME>/bin/dmap &。")
                    elif ("归档" in snippet or "-718" in snippet or "-8003" in snippet
                            or "archive" in snippet.lower()):
                        hint = ("；提示：达梦联机备份要求数据库处于归档模式"
                                "(ARCH_MODE=Y)。请先开启归档：dm.ini 设 ARCH_INI=1、"
                                "配置 dmarch.ini 并重启实例。")
                    else:
                        hint = ""
                    self.logger.warning("[%s] 联机物理备份失败，尝试 dmrman 兜底: %s",
                                        self.task_name, snippet[:200])
                    last_err = snippet + hint
                else:
                    last_err = ""
            else:
                duration = 0
                last_err = f"远端主机未找到 disql（{_dm_os_user} 用户 PATH 与常见安装目录均无）"

            # 3) dmrman 离线兜底（实例关闭时才可用；联机已成功则跳过）
            if not online_ok:
                dmrman_bin = remote_dump.resolve_remote_tool(ssh_host, "dmrman",
                                                             check_user=_dm_os_user)
                if dmrman_bin:
                    user = _dm_os_user
                    # DM 的 BACKUPSET 目标目录必须为空；上一轮残留会让本次失败
                    try:
                        _ssh_exec_pipe(client, remote_dump._wrap_login(
                            f"rm -rf {remote_dir}"), timeout=60)
                    except Exception:
                        pass
                    # 2026-11-29 真机实测：dmrman 的 CTLFILE **对后缀有硬限制**
                    # （.sql/.ctl/.txt/.dmr/.rman 与无后缀全部 RMAN[-2423]
                    # The postfix of the file is invalid），这条兜底因此
                    # 永远走不通。改用 CTLSTMT 直接传语句（并去掉 TO/FULL：
                    # `BACKUP DATABASE '<目录>'` 才是该版本的合法语法）。
                    # 注意：dmrman BACKUP 要求实例处于 mount 状态，open 状态
                    # 下本兜底不适用（会如实报错）。
                    _stmt = "BACKUP DATABASE '%s';" % str(remote_dir).replace("'", "")
                    shell = (f"su - {user} -c "
                             + shlex.quote(dmrman_bin + " CTLSTMT="
                                           + shlex.quote(_stmt)))
                    out, err, rc = _ssh_exec_pipe(
                        client, remote_dump._wrap_login(shell), timeout=7200)
                    online_out = (out.decode("utf-8", "replace")
                                  if isinstance(out, bytes) else out) or ""
                    check_cmd = (f"find {remote_dir} -type f | head -3")
                    chk_out, _e2, _rc2 = _ssh_exec_pipe(
                        client, remote_dump._wrap_login(check_cmd), timeout=30)
                    chk_text = (chk_out.decode("utf-8", "replace")
                                if isinstance(chk_out, bytes) else chk_out) or ""
                    online_ok = bool(chk_text.strip())
                    if not online_ok:
                        last_err = ((last_err or "")
                                    + "；dmrman 兜底也失败: "
                                    + _tail_text(online_out, 400))
                elif not last_err:
                    last_err = f"远端主机未找到 dmrman（{_dm_os_user} 用户 PATH 与常见安装目录均无）"

            if not online_ok:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    duration_sec=duration, stdout=online_out, stderr="",
                    message=("达梦物理备份失败: "
                             + (last_err[:900] or
                                "未取得可用输出（请查看该任务的操作日志与远端 disql 输出）")))

            # 4) 直接把备份集目录 tar 成流拉回（2026-11-28 改造）
            #    旧实现先在远端 `tar czf <dir>.tar.gz` 再断点续传：备份集 + tar.gz
            #    两份同时留在数据库服务器磁盘上，大实例会把客户端盘吃满。
            #    现在 `tar -czf -` 直出 stdout，边收边落盘（并可边切块入池），
            #    远端只保留备份集目录一份；代价是这条通道没有本地断点续传
            #    （中断则整趟重传，但不会重跑 DM 备份 —— 见下面的完成标记）。
            # 4.1) 写远端完成标记：下次重试据此复用，**不重跑 DM 备份**
            if not reuse:
                remote_dump.mark_remote_artifact_done(
                    client, remote_dir, is_dir=True, size=ready["size"] if ready else -1,
                    note=f"dameng {ssh_host.get('host_key','')}")

            out_dir = self._output_dir()
            os.makedirs(out_dir, exist_ok=True)
            # 打包**保留备份集目录层**（tar 成员为 dm_bkp_t<id>/dm_bkp_t<id>.meta）：
            # dmrman 要求「目录名 == 备份集名」，用 `-C <dir> .` 会丢层 → 解包后
            # 变扁平文件，CHECK BACKUPSET 报 SBT[-101]/RMAN[-8273]（2026-11-28
            # 170 真机 A/B/C 实验确认）。
            _rdir = remote_dir.rstrip("/")
            _rparent = os.path.dirname(_rdir) or "/"
            _rname = os.path.basename(_rdir)
            pulled = remote_dump.stream_cmd_to_file(
                client, "tar -czf - -C {0} {1}".format(
                    shlex.quote(_rparent), shlex.quote(_rname)),
                os.path.join(out_dir, f"dm_backup_{ts}.tar.gz"),
                task=self.task, label="达梦备份集", key="dm.tar.gz",
                db_type=f"{self.db_type}_phys",
                host_key=ssh_host.get("host_key", ""),
                # 运行中的备份集目录可能有瞬时文件变化，tar rc=1 属可接受
                allow_rc=(0, 1), min_size=1024, timeout=3600)
            local_path = pulled["path"]

            size = os.path.getsize(local_path)
            checksum = db.sha256_file(local_path)
            hk = ssh_host.get("host_key", "remote")
            btype = str(getattr(backup_type, "value", backup_type))
            # 记录备份完成时的 LSN/时间（PITR 恢复点元数据，前端展示与恢复向导用）
            pitr_info = ""
            try:
                _u = self.task.get("username") or "SYSDBA"
                _p = db.decrypt_secret(self.task.get("password") or "")
                if _p and not _p.isalnum():
                    _p = '"{0}"'.format(_p)
                _disql = remote_dump.resolve_remote_tool(ssh_host, "disql",
                                                         check_user=_dm_os_user) \
                         or "disql"
                lsn_out, _e, _rc = _ssh_exec_pipe(
                    client, remote_dump._wrap_login(
                        f"{_disql} {shlex.quote(_u + '/' + _p + '@localhost:5236')} "
                        f"<<'SQL'\nSELECT CUR_LSN FROM V$RLOG;\nexit\nSQL"),
                    timeout=60)
                m = re.search(r"CUR_LSN\s*\n-+\s*\n(\d+)",
                              (lsn_out.decode("utf-8", "replace")
                               if isinstance(lsn_out, bytes) else lsn_out) or "")
                if m:
                    pitr_info = (f" | PITR点: LSN={m.group(1)}"
                                 f"@{time.strftime('%Y-%m-%d %H:%M:%S')}")
            except Exception:
                pass
            msg = (f"通过 SSH 在 {hk} 对达梦执行联机{('增量' if btype == 'incremental' else '全量')}"
                   f"物理备份成功，"
                   f"备份集已拉回 {local_path} ({db.human_size(size)}){pitr_info}"
                   f"{'（复用上次远端产物，未重跑备份）' if reuse else ''}"
                   f"{'（流式直采，客户端无中间产物）' if pulled.get('streamed') else ''}"
                   f"；基备保留在远端 {remote_dir}（增量依赖，勿手工清理）")
            self.logger.info("[%s] %s", self.task_name, msg)

            # 清理远端 tar 与完成标记；**基备目录必须保留**——达梦联机增量
            # 依赖同一 BACKUPSET 目录里的基础备份，删掉就无法增量（[-8036]）。
            try:
                _ssh_exec_pipe(client, remote_dump._wrap_login(
                    f"rm -f {remote_tar} "
                    f"{remote_dump.marker_path(remote_tar)}"), timeout=60)
            except Exception:
                pass

            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=local_path, size_bytes=size, duration_sec=duration,
                stdout=online_out, stderr="", simulated=False,
                checksum=checksum, message=msg)
        finally:
            try:
                sftp.close()
            except Exception:
                pass

    def _backup_logical_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """在 SSH 备份机执行 dexp，把 dmp 文件通过 SFTP 拉回本地。

        dexp 绝不写死：通过 resolve_remote_tool 动态解析（dmdba 用户 profile
        优先，覆盖 /dm*/bin、/opt/dm*/bin 等任意安装目录）。
        """
        from core import remote_dump
        import time
        ts = self._timestamp()
        userid = self._connect_userid()
        extra = self._parse_extra()
        scope = " ".join(self._scope_args(extra))
        _dm_os_user = self._resolve_check_user(ssh_host)
        dexp_bin = remote_dump.resolve_remote_tool(ssh_host, "dexp",
                                                   check_user=_dm_os_user)
        if not dexp_bin:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=(f"远端主机未找到 dexp（{_dm_os_user} 用户 PATH 与常见安装目录均无），"
                         "无法执行达梦逻辑备份。"))
        # 远端暂存目录：任务级可配（FIX-2026-001 延伸：默认 /tmp 在根分区，
        # dmp 体积≈整库，会撑爆数据库服务器）
        from core import remote_dump as _rd
        # 用 prepare_stage（含 tmpfs 规避）而不是 task_stage_dir：dmp 体积≈整库，
        # 客户机 /tmp 若挂成 tmpfs 会把内存吃光（与 11-22 的 170 事故同源）。
        _dm_client = _rd._connect(ssh_host)
        try:
            _dm_stage, stage_note = _rd.prepare_stage(
                _dm_client, self.task, "dameng_dexp", label="达梦 dexp")
        finally:
            try:
                _dm_client.close()
            except Exception:  # noqa: BLE001 - 连接关闭失败不影响备份
                pass
        remote_tmp = f"{_dm_stage}/dm_bkp_{ts}"
        remote_dmp = f"{remote_tmp}/{ts}.dmp"
        remote_log = f"{remote_tmp}/{ts}.log"
        import shlex as _shlex
        # USERID 中密码带双引号（含特殊字符时），必须整体单引号包裹，
        # 防止 bash -lc 剥掉双引号后达梦连接串被密码中的 @ 截断
        remote_cmd = (
            f"mkdir -p {remote_tmp} && "
            f"{dexp_bin} {_shlex.quote('USERID=' + userid)} "
            f"FILE={ts}.dmp DIRECTORY={remote_tmp} LOG={ts}.log {scope}"
        )
        t0 = time.time()
        out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        local_path = os.path.join(out_dir, f"{ts}.dmp")
        # 落盘续传通道：dmp 以断点续传方式拉回（限速 + 瞬时重试内置），
        # 替代旧 sftp.getfo 整包读进内存
        res_d = remote_dump.remote_exec_fetch_to_file(
            ssh_host, remote_cmd, remote_dmp, local_path, task=self.task,
            timeout=7200, label="达梦 dexp dmp 拉回")
        # 已完整拉回 → 清理远端 dmp/log 与临时目录（best-effort）。dexp 产物
        # = 整库大小，此前不清理，等于每跑一次就在数据库服务器永久留一份。
        try:
            _cl = remote_dump._connect(ssh_host)
            try:
                remote_dump.cleanup_remote_artifacts(_cl, [], dirs=[remote_tmp])
            finally:
                _cl.close()
        except Exception:  # noqa: BLE001 - 清理失败不影响备份结论
            pass
        duration = round(time.time() - t0, 3)
        size = int(res_d.get("size") or 0)
        note = "（断点续传拉回）" if res_d.get("resumed") else ""
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=local_path, size_bytes=size, duration_sec=duration,
            simulated=False, checksum=res_d.get("sha256") or "",
            message=(f"达梦 逻辑备份(dexp)成功（通道 "
                     f"{ssh_host.get('host_key') or '远端'}）: {local_path}{note}"
                     f"{'（' + stage_note + '）' if stage_note else ''}"))

    def _backup_logical_local(self, backup_type: BackupType) -> BackupResult:
        """逻辑备份：dexp（沿用原有实现）。"""
        # 客户端探测
        ok, detail = self.check_client()
        if not ok:
            # 非仿真模式下客户端不可用，直接返回失败
            self.logger.error("[%s] 客户端不可用，无法执行真实备份: %s",
                              self.task_name, detail)
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=None,
                size_bytes=0,
                stdout="",
                stderr=detail,
                simulated=False,
                checksum="",
                message="备份失败: " + detail,
            )

        extra = self._parse_extra()
        out_dir = self._output_dir()
        ts = self._timestamp()
        userid = self._connect_userid()

        # 3) 构造 dexp 命令
        # dexp USERID=... FILE={ts} DIRECTORY={dir} LOG={ts}.log <范围参数>
        cmd = [
            "dexp",
            "USERID={0}".format(userid),
            "FILE={0}".format(ts),
            "DIRECTORY={0}".format(out_dir),
            "LOG={0}.log".format(ts),
        ]

        # 达梦 dexp 不提供真正的增量/差异逻辑导出，回退为 full
        effective_type = backup_type
        fallback_msg = ""
        if backup_type in (BackupType.INCREMENTAL, BackupType.DIFFERENTIAL):
            effective_type = BackupType.FULL
            fallback_msg = (
                "达梦逻辑导出 dexp 无真正增量/差异能力，已回退为整库 FULL 导出；"
                "如需增量备份请使用物理备份工具 dmrman。"
            )

        cmd.extend(self._scope_args(extra))

        # 说明密码内置于 USERID 的达梦惯例
        conn_note = "（达梦 dexp 将密码写入 USERID 参数，属官方语法惯例）"

        start = time.time()
        res = self._run(cmd, timeout=3600)
        duration = round(time.time() - start, 3)

        # 4) 判定结果
        if res["returncode"] != 0:
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=None,
                size_bytes=0,
                duration_sec=duration,
                stdout=res["stdout"],
                stderr=res["stderr"],
                simulated=False,
                checksum="",
                message="dexp 备份失败(returncode={0}) {1}".format(
                    res["returncode"], conn_note),
            )

        # 计算生成的 .dmp 文件大小与校验和
        dmp_path = os.path.join(out_dir, ts + ".dmp")
        size_bytes = 0
        checksum = ""
        if os.path.exists(dmp_path):
            size_bytes = os.path.getsize(dmp_path)
            checksum = db.sha256_file(dmp_path)
        else:
            self.logger.warning("[%s] dexp 返回成功但未找到预期文件: %s",
                                self.task_name, dmp_path)

        message = "dexp 逻辑备份成功{0} {1}".format(
            "（{0}）".format(fallback_msg) if fallback_msg else "", conn_note)

        return BackupResult(
            success=True,
            status=BackupStatus.SUCCESS,
            backup_path=dmp_path,
            size_bytes=size_bytes,
            duration_sec=duration,
            stdout=res["stdout"],
            stderr=res["stderr"],
            simulated=False,
            checksum=checksum,
            message=message,
        )

    # ---------------- 恢复 ----------------
    def _restore_pitr(self, backup_path: str, **kwargs) -> BackupResult:
        """达梦 PITR 时点恢复（物理备份集 + 归档日志）。

        流程（对标 DBackup 恢复编排，默认非破坏性演练恢复）：
        1. 定位 SSH 目标主机（必须与备份源同环境，需要 dmrman + 归档目录）
        2. 本地 tar.gz 经 SFTP 推回目标机并解包出备份集目录
        3. dmrman RESTORE DATABASE '<ini>' TO '<还原目录>' FROM BACKUPSET '...'
        4. dmrman RECOVER DATABASE '<还原目录>/dm.ini' WITH ARCHIVEDIR '<归档目录>'
           UNTIL TIME 'YYYY-MM-DD HH:MM:SS'（target_time 缺省=恢复至最新）
        5. RECOVER ... UPDATE DB_MAGIC（使还原副本可独立 OPEN）
        kwargs:
          target_time     PITR 时间点（'YYYY-MM-DD HH:MM:SS'）；缺省恢复到最新
          target_host_info 纳管主机信息（含 SSH 凭据）；缺省按 ssh_host_id/任务配置解析
          pitr_restore_dir 还原目录（默认 /home/dmdba/pitr_restore_<ts>）
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe

        ts = self._timestamp()
        target_time = (kwargs.get("target_time") or "").strip()

        # 1) SSH 目标
        ssh_host = kwargs.get("target_host_info")
        if not ssh_host:
            from core import remote_dump as _rd
            ssh_host = _rd.resolve_ssh_host(self.task)
        # 数据库 OS 用户（标准变量：任务 > 主机 > 引擎默认 dmdba）
        _dm_os_user = self._resolve_check_user(ssh_host)
        restore_dir = (kwargs.get("pitr_restore_dir")
                       or f"/home/{_dm_os_user}/pitr_restore_{ts}").rstrip("/")
        # 还原目录来自 API 入参，会被拼进远端 shell 命令：必须是绝对路径且
        # 不含 shell 元字符，否则等于以数据库 OS 用户身份任意命令执行。
        if (not restore_dir.startswith("/")
                or re.search(r"[\s'\"`\\;|&$<>()\n\r\t]", restore_dir)):
            return BackupResult(
                success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                message=f"非法的 PITR 还原目录 {restore_dir!r}：必须是绝对路径，"
                        f"且不含空白与 shell 特殊字符（'\"`;|&$ 等）")
        _rd_q = shlex.quote(restore_dir)
        if not ssh_host:
            return BackupResult(
                success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                message="达梦 PITR 恢复需要 SSH 目标主机（纳管主机或直接输入），未找到")
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(
                success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                message=f"备份产物不存在: {backup_path}")

        client = remote_dump._connect(ssh_host)
        sftp = client.open_sftp()
        logs = []
        remote_pkg = ""
        try:
            # 备份集包落任务暂存目录（不写死 /tmp：客户机 /tmp 常是 tmpfs 或
            # 根分区，PITR 备份集往往 GB 级），并在推送前做空间预检
            try:
                _need = int(os.path.getsize(backup_path) * 1.2)
            except Exception:
                _need = 0
            try:
                # 统一入口：解析（含 tmpfs 规避）+ 建目录 + 空间预检
                stage_dir, _warn = remote_dump.prepare_stage(
                    client, self.task, "dameng_pitr",
                    label="达梦 PITR 备份集", need_bytes=_need)
            except RuntimeError as _e:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message=f"目标主机暂存空间不足，恢复未开始：{_e}")
            if _warn:
                logs.append(f"[暂存目录提示] {_warn}")
            remote_pkg = f"{stage_dir}/dm_pitr_{ts}.tar.gz"
            bset_dir = f"/home/{_dm_os_user}/dm_pitr_bset_{ts}"
            # 2) 推送并解包备份集
            logs.append(f"[PITR] 推送备份集: {os.path.basename(backup_path)}")
            remote_dump.sftp_put_resumable(
                client, backup_path, remote_pkg,
                rate_kbps=self.bandwidth_limit,
                label="达梦 PITR 备份集推送")
            out, err, rc = _ssh_exec_pipe(client, remote_dump._wrap_login(
                f"mkdir -p {bset_dir} {_rd_q} && chown -R {_dm_os_user} {bset_dir} "
                f"{_rd_q} && tar xzf {remote_pkg} -C {bset_dir} && "
                f"find {bset_dir} -type f | head -3"), timeout=300)
            if rc != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                    stderr=(err or b"").decode("utf-8", "ignore") if isinstance(err, bytes) else (err or ""),
                    message=f"PITR 备份集解包失败(rc={rc})")
            logs.append("[PITR] 备份集已解包")

            # 3) 动态定位 dm.ini 与归档目录（dmserver 进程 cmdline）
            out, _e, _rc = _ssh_exec_pipe(client, remote_dump._wrap_login(
                "ps -ef | grep dmserver | grep -v grep | head -1"), timeout=30)
            m_ini = re.search(r"path=(\S+?dm\.ini)",
                              (out.decode("utf-8", "replace")
                               if isinstance(out, bytes) else out) or "")
            if not m_ini:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                    message="未在目标机发现运行中的 dmserver（dm.ini 路径无法确定）")
            src_ini = m_ini.group(1)
            data_dir = os.path.dirname(src_ini)
            arch_dir = ""
            out, _e, _rc = _ssh_exec_pipe(client, remote_dump._wrap_login(
                f"grep -iE '^ARCH_DEST' {data_dir}/dmarch.ini 2>/dev/null | head -1"),
                timeout=30)
            m_arch = re.search(r"ARCH_DEST\s*=\s*(\S+)",
                               (out.decode("utf-8", "replace")
                                if isinstance(out, bytes) else out) or "")
            if m_arch:
                arch_dir = m_arch.group(1)
            logs.append(f"[PITR] 源 dm.ini={src_ini} 归档目录={arch_dir or '未配置'}")

            dmrman_bin = remote_dump.resolve_remote_tool(ssh_host, "dmrman",
                                                         check_user=_dm_os_user)
            if not dmrman_bin:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                    message=f"目标机未找到 dmrman（{_dm_os_user} 用户）")

            # 3.5) dminit 初始化新实例骨架（官方"还原到指定目录"做法）：
            #      新 dm.ini 必须存在且 SYSTEM_PATH 指向新目录，否则
            #      RESTORE 报 -104 Invalid INI / -137 实例运行冲突
            inst_name = os.path.basename(data_dir) or "DAMENG"
            new_ini = os.path.join(restore_dir, inst_name, "dm.ini")
            dminit_bin = remote_dump.resolve_remote_tool(ssh_host, "dminit",
                                                         check_user=_dm_os_user)
            if not dminit_bin:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                    message=f"目标机未找到 dminit（{_dm_os_user} 用户，用于初始化还原目录）")
            # 还原副本用独立端口，避免与运行中的源实例冲突；
            # SYSDBA_PWD 必须显式给（达梦新安全策略要求复杂密码，缺省会 init 失败）
            replica_port = int(self.task.get("port") or 5236) + 100
            src_pwd = db.decrypt_secret(self.task.get("password") or "") or "Ceshi@5235"
            # 注：非安全版 dminit 不接受 SYSSSO_PWD（会报
            # "Current dminit is not a secure version, you can't set [SYSSSO_PWD]"）
            # 页大小/簇大小必须与源实例一致，否则 RESTORE 报
            # DM[-105] Invalid control file（备份集与目标实例页大小不匹配）
            page_size, extent_size = 8, 16
            charset, case_sensitive, length_in_char = None, None, None
            try:
                from core.sync.plugins.dameng import _jdbc_connect as _dmconn
                _c = _dmconn(self.task.get("host") or "127.0.0.1",
                             int(self.task.get("port") or 5236),
                             self.task.get("username") or "SYSDBA",
                             db.decrypt_secret(self.task.get("password") or ""))
                _cur = _c.cursor()
                _cur.execute("SELECT SF_GET_PAGE_SIZE()")
                # dminit PAGE_SIZE 单位=K（合法值 4/8/16/32），
                # SF_GET_PAGE_SIZE 返回字节 → 换算为 K
                page_size = max(int(_cur.fetchone()[0]) // 1024, 4) or 8
                try:
                    _cur.execute("SELECT SF_GET_EXTENT_SIZE()")
                    extent_size = max(int(_cur.fetchone()[0]) // 1024, 16)
                except Exception:
                    extent_size = 16
                # 备份集控制文件与骨架实例属性强校验（缺一即 DM[-105]
                # Invalid control file，171 实测）：字符集/大小写敏感/长度语义
                # 必须与源实例一致，dminit 骨架必须显式传齐。
                for _fn, _var in (("SF_GET_UNICODE_FLAG", "charset"),
                                  ("SF_GET_CASE_SENSITIVE_FLAG", "case_sensitive"),
                                  ("SF_GET_LENGTH_IN_CHAR", "length_in_char")):
                    try:
                        _cur.execute(f"SELECT {_fn}()")
                        _v = int(_cur.fetchone()[0])
                        if _var == "charset":
                            charset = _v
                        elif _var == "case_sensitive":
                            case_sensitive = _v
                        else:
                            length_in_char = _v
                    except Exception:
                        pass
                _cur.close()
                _c.close()
                logs.append(f"[PITR] 源实例页大小={page_size}K 簇大小={extent_size}K")
            except Exception as _e:
                logs.append(f"[PITR] 页大小探测失败（用默认 8K）: {_e}")
            dminit_args = (dminit_bin + " path=" + restore_dir +
                           " PORT_NUM=" + str(replica_port) +
                           " PAGE_SIZE=" + str(page_size) +
                           " EXTENT_SIZE=" + str(extent_size) +
                           # 骨架 redo 用最小值：默认 4096M×2 与页大小挂钩，
                           # 32K 页实例骨架需要 8.5G 磁盘（171 实测 ENOSPC）；
                           # 副本 redo 由 RESTORE 重建，骨架大小不影响恢复正确性
                           " LOG_SIZE=256" +
                           " SYSDBA_PWD=" + src_pwd +
                           " SYSAUDITOR_PWD=" + src_pwd)
            if charset is not None:
                dminit_args += " CHARSET=" + str(charset)
            if case_sensitive is not None:
                dminit_args += " CASE_SENSITIVE=" + str(case_sensitive)
            # 注意：LENGTH_IN_CHAR 不是 dminit 启动参数（dm.ini 参数），
            # 传入会 "Invalid parameter:LENGTH_IN_CHAR" 直接 init 失败（171 实测）
            init_shell = f"su - {_dm_os_user} -c " + shlex.quote(dminit_args)
            out, _e, _rc = _ssh_exec_pipe(
                client, remote_dump._wrap_login(init_shell) + " 2>&1 | tail -3",
                timeout=300)
            logs.append(f"[PITR] dminit 新实例骨架: {restore_dir} "
                        f"(PORT_NUM={replica_port})")
            # 动态定位生成的 dm.ini（实例目录名可能为 DAMENG/源实例名等）
            ini_chk, _e, _rc = _ssh_exec_pipe(client, remote_dump._wrap_login(
                f"find {_rd_q} -name dm.ini -type f 2>/dev/null | head -1"),
                timeout=30)
            found_ini = (ini_chk.decode("utf-8", "replace")
                         if isinstance(ini_chk, bytes) else ini_chk or "").strip()
            if not found_ini:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                    stdout="\n".join(logs),
                    message=f"dminit 未在 {restore_dir} 生成 dm.ini，还原目录初始化失败")
            new_ini = found_ini.split("\n")[0].strip()
            logs.append(f"[PITR] 新实例 dm.ini: {new_ini}")

            def _dmrman(stmt: str, timeout: int = 3600) -> dict:
                """执行单条 dmrman 语句，返回 {"ok", "output"}。

                优先 CTLSTMT（语句作为单个参数内联执行，171 实测三条语句
                RESTORE/RECOVER/UPDATE DB_MAGIC 全部成功）；CTLFILE 脚本方式
                在本介质上不可靠：.cmd/.sql 报 -2423 postfix invalid，.txt 能
                执行 RESTORE 但 RECOVER 报 -2007（语句解析差异）。
                踩坑备忘（137 PROD 验证，CTLFILE 通道）：脚本 owner 必须为
                数据库 OS 用户，否则 -8291；脚本内不能写 exit;（报 -2007）。"""
                shell = (f"su - {_dm_os_user} -c " +
                         shlex.quote('LD_LIBRARY_PATH={dm_bin_dir} {bin} CTLSTMT="{stmt}"'.format(
                             dm_bin_dir=os.path.dirname(dmrman_bin),
                             bin=dmrman_bin, stmt=stmt)))
                o, e, rc = _ssh_exec_pipe(client, remote_dump._wrap_login(shell),
                                          timeout=timeout)
                text = (o.decode("utf-8", "replace") if isinstance(o, bytes) else o) or ""
                errt = (e.decode("utf-8", "replace") if isinstance(e, bytes) else e) or ""
                bad = any(k in text for k in ("失败", "error", "Error", "[-"))
                return {"ok": (not bad), "output": text + errt}

            # 4a) RESTORE 到独立目录（非破坏）：DATABASE 参数直接用新目录的
            #     dm.ini（保留 dminit 后动态定位的 found_ini——此前此处被
            #     os.path.join(restore_dir, "dm.ini") 硬编码覆盖，导致
            #     DM[-140] Can not access INI file）
            #     dm.ini 路径（DM8 dmrman 还原到指定目录的语法；不带 TO 子句）
            r1 = _dmrman(
                f"RESTORE DATABASE '{new_ini}' "
                f"FROM BACKUPSET '{bset_dir}'")
            logs.append(f"[PITR] RESTORE: {'成功' if r1['ok'] else '失败'}")
            if not r1["ok"]:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                    stdout=r1["output"],
                    message="PITR RESTORE 失败: " + r1["output"][-500:],
                    detail_log="\n".join(logs))

            # 4b) RECOVER（归档前滚，支持 UNTIL TIME）
            until_clause = f" UNTIL TIME '{target_time}'" if target_time else ""
            r2 = _dmrman(
                f"RECOVER DATABASE '{new_ini}' WITH ARCHIVEDIR '{arch_dir}'"
                f"{until_clause}")
            logs.append(f"[PITR] RECOVER(until {target_time or '最新'}): "
                        f"{'成功' if r2['ok'] else '失败'}")
            if not r2["ok"]:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                    stdout=r2["output"],
                    message="PITR RECOVER 失败: " + r2["output"][-500:],
                    detail_log="\n".join(logs))

            # 4c) UPDATE DB_MAGIC（副本可独立 OPEN）
            r3 = _dmrman(f"RECOVER DATABASE '{new_ini}' UPDATE DB_MAGIC")
            logs.append(f"[PITR] UPDATE DB_MAGIC: {'成功' if r3['ok'] else '失败'}")

            # 5) 自动化收尾：启动副本实例（独立端口，避免与源实例冲突）
            #    并用 disql 真实登录验证——副本"能启动、能登录"才是恢复交付的
            #    硬判据（此前只打印"可用 dmserver 启动该副本"让人工收尾）。
            replica_started, replica_msg = False, ""
            _vc = None    # 副本启动/验证专用独立连接（分发后不读不关，判定完统一关闭）
            _sess0 = None
            try:
                start_shell = (
                    f"su - {_dm_os_user} -c " + shlex.quote(
                        f"cd {os.path.dirname(new_ini)} && "
                        f"LD_LIBRARY_PATH={os.path.dirname(dmrman_bin)} setsid nohup "
                        f"{os.path.dirname(dmrman_bin)}/dmserver path={new_ini} -noconsole "
                        f"> {restore_dir}/dmserver.out 2>&1 &"))
                # 常驻 daemon 启动的三种姿势取舍（171 三轮实测）：
                # a) 池化/独立连接上读回：常驻会话永不结束 → agent 通道
                #    recv_ready 是同步 HTTP 分块读、无限阻塞，循环级超时
                #    走不到 → 恢复线程卡死、记录永远 running（r4/r6）；
                # b) 分发后立即关会话：dmserver 尚未 spawn 就被连带杀掉
                #    （r5，dmserver.out 都没生成）；
                # c) 正确姿势 = **分发后不读不关**：agent 通道 exec 带
                #    killpg 硬顶（setsid 的守护不在被杀进程组内，20s 后
                #    会话自然收尾）；paramiko 通道会话随守护 FD 存续，
                #    端口轮询判定完成后统一关闭，届时守护已 setsid 存活。
                _vc = remote_dump._connect_isolated(ssh_host)
                _sess0 = _vc.get_transport().open_session()
                _start_cmd = remote_dump._wrap_login(start_shell)
                try:
                    _sess0.exec_command(_start_cmd, timeout=20)
                except TypeError:
                    _sess0.exec_command(_start_cmd)
                except Exception:
                    raise
                for _i in range(15):
                    time.sleep(2)
                    out, _e, _rc = _ssh_exec_pipe(_vc, remote_dump._wrap_login(
                        f"ss -lnt | grep -q ':{replica_port} ' && echo OK || echo NO"),
                        timeout=30)
                    chk = (out.decode("utf-8", "replace")
                           if isinstance(out, bytes) else out) or ""
                    if "OK" in chk:
                        replica_started = True
                        break
                if replica_started:
                    logs.append(f"[PITR] 副本实例已启动（端口 {replica_port}）")
                    # disql 登录验证（口令含 @ 用双引号包裹，达梦官方语法）
                    probe_sql = f"/home/{_dm_os_user}/dm_pitr_probe_{ts}.sql"
                    with sftp.open(probe_sql, "w") as f:
                        f.write(f"conn SYSDBA/\"{src_pwd}\"@127.0.0.1:{replica_port}\n"
                                "select 'DM_PITR_REPLICA_OK' as probe;\nexit\n")
                    try:
                        sftp.chmod(probe_sql, 0o644)
                    except Exception:
                        pass
                    disql_bin = remote_dump.resolve_remote_tool(
                        ssh_host, "disql", check_user=_dm_os_user)
                    if disql_bin:
                        vshell = (
                            f"su - {_dm_os_user} -c " + shlex.quote(
                                f"LD_LIBRARY_PATH={os.path.dirname(disql_bin)} "
                                f"{disql_bin} /nolog < {probe_sql}"))
                        vout, _e2, _rc2 = _ssh_exec_pipe(
                            _vc, remote_dump._wrap_login(vshell), timeout=60)
                        vtext = (vout.decode("utf-8", "replace")
                                 if isinstance(vout, bytes) else vout) or ""
                        replica_msg = ("disql 登录验证通过"
                                       if "DM_PITR_REPLICA_OK" in vtext
                                       else "副本已启动但 disql 验证未通过: " + vtext[-200:])
                        logs.append(f"[PITR] 副本验证: {replica_msg}")
                    else:
                        replica_msg = "副本已启动（远端未找到 disql，跳过登录验证）"
                        logs.append(f"[PITR] {replica_msg}")
                    try:
                        _ssh_exec_pipe(_vc, remote_dump._wrap_login(
                            f"rm -f {probe_sql}"), timeout=30)
                    except Exception:
                        pass
                else:
                    replica_msg = (f"副本未能在 30 秒内监听端口"
                                   f"（日志: {restore_dir}/dmserver.out）")
                    logs.append(f"[PITR] 副本启动失败: {replica_msg}")
            except Exception as _se:  # noqa: BLE001 - 副本启动失败不否定恢复本身
                replica_msg = f"副本启动异常: {_se}"
                logs.append(f"[PITR] {replica_msg}")
            finally:
                try:
                    if _sess0 is not None:
                        _sess0.close()
                except Exception:
                    pass
                try:
                    if _vc is not None:
                        _vc.close()
                except Exception:
                    pass

            msg = (f"达梦 PITR 恢复完成（{restore_dir}），"
                   f"时点: {target_time or '最新可用'}"
                   f"{'；UPDATE DB_MAGIC ' + ('成功' if r3['ok'] else '失败')}"
                   + (f"；副本实例自动启动于端口 {replica_port}，{replica_msg}"
                      if replica_started else
                      f"；副本未自动启动（{replica_msg}），可手动: "
                      f"dmserver path={new_ini} 启动"))
            self.logger.info("[%s] %s", self.task_name, msg)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, backup_path=backup_path,
                stdout="\n".join(logs) + "\n" + (r3["output"] or "")[:800],
                simulated=False, message=msg,
                detail_log="\n".join(logs))
        finally:
            try:
                sftp.close()
            except Exception:
                pass
            try:
                if remote_pkg:
                    _ssh_exec_pipe(
                        client,
                        remote_dump._wrap_login(
                            f"rm -f {shlex.quote(remote_pkg)}"),
                        timeout=60)
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        """执行达梦恢复：按产物类型分发。

        - .tar.gz（物理备份集，PITR）：走 _restore_pitr —— dmrman
          RESTORE ... TO '<还原目录>' + RECOVER ... WITH ARCHIVEDIR ... UNTIL
          TIME '<target_time>'，默认恢复到独立目录（非破坏演练），可选覆盖原库
        - .dmp（逻辑导出，dimp）：表/schema/整库导入
        """
        # ---- JDBC 逻辑产物（.jsonl）：平台侧直连回放，无需 dimp ----
        if backup_path.endswith(".jsonl"):
            return self._jdbc_engine().restore(backup_path, **kwargs)

        # ---- PITR 物理时点恢复（tar.gz 物理备份集 + target_time）----
        if backup_path.endswith(".tar.gz") or kwargs.get("target_time"):
            return self._restore_pitr(backup_path, **kwargs)

        if self.task.get("demo_only"):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")

        # 跨主机恢复（达梦 disql/dimp）
        target_host_info = kwargs.get("target_host_info")
        if target_host_info:
            return self._try_cross_host_restore(backup_path, target_host_info,
                                                 kwargs.get("target_db") or "")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")

        # 客户端探测
        ok, detail = self.check_client()
        if not ok:
            # 平台机无 dexp/dimp（零安装原则）→ 走 SSH 远端 dimp（与备份通道对称）
            from core import remote_dump as _rd
            _ssh = _rd.resolve_ssh_host(self.task)
            if _ssh and backup_path and os.path.exists(backup_path):
                self.logger.info("[%s] 本机无 dimp 客户端，改走远端通道（Agent/SSH）恢复", self.task_name)
                return self._restore_logical_remote(_ssh, backup_path, **kwargs)
            self.logger.error("[%s] 客户端不可用，无法执行真实恢复: %s",
                              self.task_name, detail)
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=backup_path,
                size_bytes=0,
                stdout="",
                stderr=detail,
                simulated=False,
                checksum="",
                message="恢复失败: " + detail,
            )

        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=backup_path,
                size_bytes=0,
                stdout="",
                stderr="备份文件不存在: {0}".format(backup_path),
                simulated=False,
                checksum="",
                message="恢复失败: 备份文件不存在",
            )

        extra = self._parse_extra()
        userid = self._connect_userid()
        target_db = kwargs.get("target_db")
        # dimp 的 FILE 为文件名（不含扩展名），DIRECTORY 为文件所在目录
        dmp_dir = os.path.dirname(backup_path)
        dmp_base = os.path.splitext(os.path.basename(backup_path))[0]
        ts = self._timestamp()

        # 3) 构造 dimp 命令
        # dimp USERID=... FILE={base} DIRECTORY={dir} LOG={ts}.log <范围参数>
        cmd = [
            "dimp",
            "USERID={0}".format(userid),
            "FILE={0}".format(dmp_base),
            "DIRECTORY={0}".format(dmp_dir),
            "LOG={0}.log".format(ts),
            # 恢复语义=覆盖既有对象（与远端 dimp 分支、Oracle impdp 对齐；
            # 不加 IGNORE=Y——会跳过重建直接插数据触发 -6602，与 REPLACE 互斥）
            "TABLE_EXISTS_ACTION=REPLACE",
        ]
        cmd.extend(self._scope_args(extra, target_db=target_db,
                                    include_tables=False))

        # 表级恢复：tables 参数 → dimpr TABLES=表1,表2
        sel_tables = kwargs.get("tables") or []
        if sel_tables:
            names = ",".join(str(t).strip().strip('"') for t in sel_tables)
            cmd.append("TABLES=" + names)

        conn_note = "（达梦 dimp 将密码写入 USERID 参数，属官方语法惯例）"
        target_note = " 目标库/模式={0}".format(target_db) if target_db else ""

        start = time.time()
        res = self._run(cmd, timeout=3600)
        duration = round(time.time() - start, 3)

        _ok, _rc_note = self._dimp_result_ok(
            res["returncode"], (res.get("stdout") or "") + (res.get("stderr") or ""))
        if not _ok:
            return BackupResult(
                success=False,
                status=BackupStatus.FAILED,
                backup_path=backup_path,
                size_bytes=0,
                duration_sec=duration,
                stdout=res["stdout"],
                stderr=res["stderr"],
                simulated=False,
                checksum="",
                message="dimp 恢复失败(returncode={0}){1}{2}".format(
                    res["returncode"], conn_note, target_note),
            )

        return BackupResult(
            success=True,
            status=BackupStatus.SUCCESS,
            backup_path=backup_path,
            size_bytes=os.path.getsize(backup_path),
            duration_sec=duration,
            stdout=res["stdout"],
            stderr=res["stderr"],
            simulated=False,
            checksum=db.sha256_file(backup_path),
            message="dimp 逻辑恢复成功{0}{1}{2}".format(conn_note, target_note, _rc_note),
        )

    # ---- dimp 返回码语义（170 真机实测）----------------------------------
    # 达梦 dimp 在「导入成功但存在警告」时返回 **2**（日志末行是
    # 「成功终止导入, 出现3个警告」+ 每张表都是「数据导入完成」）。
    # 旧实现把 rc!=0 一律判失败 → 明明恢复成功，页面显示失败（170 实测：
    # DT_DM_R.DT_T 3 行已导入，却报 "远端 dimp 恢复失败(returncode=2)"）。
    # 这里按达梦官方语义：既有成功终止标记、又没有真正的失败关键字，才算成功；
    # 任何真正的错误（无法打开/错误码/导入失败…）仍然如实判失败。
    _DIMP_FATAL_MARKERS = (
        "导入失败", "无法打开", "无法继续", "错误码", "用户名或密码错误",
        "不是一个有效的", "文件不存在", "磁盘空间不足", "表空间不足",
        # 连接/认证类：dimp 对这类问题只打「[警告]」并照样输出「成功终止导入」
        # （rc=2），不单独拦住就会被判成功（2026-11-28 实测 -70028 假成功）
        "登录失败", "SOCKET连接失败", "-70028", "-70029", "-70019",
    )

    @classmethod
    def _dimp_result_ok(cls, rc: int, text: str) -> tuple:
        """返回 (是否成功, 附加说明)。只对 dimp/dimp 的 rc=2 警告语义放宽。"""
        if rc == 0:
            return True, ""
        blob = text or ""
        if any(m in blob for m in cls._DIMP_FATAL_MARKERS):
            return False, ""
        # 「成功终止导入」是 dimp 的官方收尾标记（英文版：successfully terminated）
        if ("成功终止导入" in blob) or ("successfully terminated" in blob.lower()):
            return True, "（dimp 返回码 {0}，日志为「成功终止导入 + 警告」，按达梦官方返回码语义判定成功）".format(rc)
        return False, ""

    # ---------------- 恢复校验（深度校验） ----------------
    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        """达梦恢复校验（真实产物深度校验，非文件级占位）：

        - 逻辑备份（.dmp）：SFTP 推回服务端执行 `dimp SHOW=y` —— 真实解析
          dump 的对象清单（schema/表/行数统计，不落数据零风险），能完整解析
          即证明可导入；
        - 物理备份（.tar.gz 备份集）：SFTP 推回服务端解包后执行 dmrman
          `CHECK BACKUPSET`（离线完整性校验，逐备份片验证可恢复性）；
        - 其他产物 / 未纳管 SSH：回退基类通用校验（文件存在/非空/sha256）。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe

        base_res = super().verify_record(record, options)
        if not base_res.success:
            return base_res

        backup_path = record.get("backup_path") or record.get("output_path") or ""
        # JDBC 逻辑产物：JSONL 结构校验（不需要 dimp / SSH）
        if backup_path.endswith(".jsonl"):
            return self._jdbc_engine().verify_record(record, options)
        ssh_host = remote_dump.resolve_ssh_host(self.task)
        if not ssh_host:
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, verified=True,
                size_bytes=base_res.size_bytes,
                message=base_res.message + "（未纳管 SSH 主机，仅完成文件级校验）")
        if not (backup_path.endswith(".dmp") or backup_path.endswith(".tar.gz")):
            return base_res

        client = remote_dump._connect(ssh_host)
        ts = self._timestamp()
        # dmrman CHECK BACKUPSET 不接受 /tmp 下的备份集目录（2026-11-27 170
        # 实测：/tmp/... 恒报 SBT[-127] 无效的备份集目录 + MML[-10001]
        # 设置第三方MM属性失败；同内容移到达梦 OS 用户家目录即校验通过）。
        # 物理深度校验统一放在达梦用户 HOME 下，逻辑校验沿用原暂存目录。
        _dm_user = self._resolve_check_user(ssh_host)
        if backup_path.endswith(".tar.gz"):
            # 目录名**不能以点开头**：dmrman/SBT 对隐藏目录（/.xxx）解析异常，
            # CHECK BACKUPSET 恒报 RMAN[-8273] 无效的备份集目录；同一产物换到
            # 非隐藏目录立即校验通过（2026-11-28 170 真机对照实验确认）。
            remote_tmp = "/home/{0}/dm_verify_{1}".format(_dm_user, ts)
        else:
            # 逻辑产物需推回客户机再跑 dimp SHOW=y，体积≈dmp 本身：走
            # prepare_stage 做 tmpfs 规避 + 空间预检（别把客户机根分区写满）。
            import logging as _logging
            _vstage, _vwarn = remote_dump.prepare_stage(
                client, self.task, "dameng_verify", label="达梦产物深度校验")
            if _vwarn:
                _logging.getLogger(__name__).warning(
                    "[dameng] 校验暂存目录: %s", _vwarn)
            remote_tmp = "{0}/dm_verify_{1}".format(_vstage.rstrip("/"), ts)
        try:
            if backup_path.endswith(".dmp"):
                return self._verify_logical_remote(client, ssh_host, record,
                                                   backup_path, remote_tmp)
            return self._verify_physical_remote(client, ssh_host, record,
                                                backup_path, remote_tmp)
        finally:
            try:
                _ssh_exec_pipe(client, remote_dump._wrap_login(
                    "rm -rf {0}".format(remote_tmp)), timeout=30)
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

    def _verify_logical_remote(self, client, ssh_host, record, backup_path,
                               remote_tmp) -> BackupResult:
        """逻辑产物深度校验：dimp SHOW=y 真实解析 dump 对象清单（零风险）。"""
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe
        import time as _time

        _dm_os_user = self._resolve_check_user(ssh_host)
        dimp_bin = remote_dump.resolve_remote_tool(ssh_host, "dimp",
                                                   check_user=_dm_os_user)
        if not dimp_bin:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=(f"远端主机未找到 dimp（{_dm_os_user} 用户），"
                         "无法执行 SHOW=y 深度校验"))
        ts = self._timestamp()
        remote_dmp = "{0}/{1}.dmp".format(remote_tmp, ts)
        try:
            _ssh_exec_pipe(client, remote_dump._wrap_login(
                "mkdir -p {0}".format(remote_tmp)), timeout=60)
            remote_dump.sftp_put_resumable(
                client, backup_path, remote_dmp,
                rate_kbps=self.bandwidth_limit,
                label="达梦 dmp 校验推送")
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="校验产物推送远端失败: " + str(e)[:200])
        # SHOW=y 只解析对象清单不落数据（官方「仅显示导入内容」模式，值只能
        # y/Y/n/N）；密码含特殊字符的 USERID 单引号包裹规则与备份/恢复一致
        userid = self._connect_userid()
        cmd = (f"mkdir -p {remote_tmp} && {dimp_bin} "
               f"{shlex.quote('USERID=' + userid)} FILE={ts}.dmp "
               f"DIRECTORY={remote_tmp} LOG={ts}.log SHOW=y")
        start = _time.time()
        out, err, rc = _ssh_exec_pipe(
            client, remote_dump._wrap_login(cmd), timeout=1800)
        duration = round(_time.time() - start, 3)
        text = (out.decode("utf-8", "replace") if isinstance(out, bytes) else out) or ""
        errt = (err.decode("utf-8", "replace") if isinstance(err, bytes) else err) or ""
        blob = text + errt
        ok, note = self._dimp_result_ok(rc, blob)
        # 对象清单证据：dimp SHOW=y 逐对象打印（如 "T_DEPLOY_E2E, 3 lines"）
        objs = re.findall(r"([\w\"'\.]+),\s*(\d+)\s*(?:lines|行)", blob)
        if not ok:
            return BackupResult(
                success=False, status=BackupStatus.FAILED, duration_sec=duration,
                stdout=blob[-1000:],
                message=("达梦逻辑备份深度校验失败：dimp SHOW=y 解析异常"
                         f"(rc={rc})，dmp 可能损坏: {blob[-500:]}"))
        if not objs and not blob.strip():
            return BackupResult(
                success=False, status=BackupStatus.FAILED, duration_sec=duration,
                message="dimp SHOW=y 无解析输出，dmp 内容异常")
        sample = "、".join(f"{n}({c}行)" for n, c in objs[:5])
        msg = ("达梦逻辑备份深度校验通过：dimp SHOW=y 解析出 %d 个对象%s%s"
               % (len(objs), ("（" + sample + "）") if objs else "",
                  ("；" + note) if note else ""))
        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                            verified=True, duration_sec=duration,
                            stdout=blob[-1000:], message=msg)

    def _verify_physical_remote(self, client, ssh_host, record, backup_path,
                                remote_tmp) -> BackupResult:
        """物理产物深度校验：dmrman CHECK BACKUPSET 离线校验备份集完整性。"""
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe
        import time as _time

        _dm_os_user = self._resolve_check_user(ssh_host)
        dmrman_bin = remote_dump.resolve_remote_tool(ssh_host, "dmrman",
                                                     check_user=_dm_os_user)
        if not dmrman_bin:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=(f"远端主机未找到 dmrman（{_dm_os_user} 用户），"
                         "无法执行 CHECK BACKUPSET 深度校验"))
        ts = self._timestamp()
        remote_pkg = "{0}/{1}.tar.gz".format(remote_tmp, ts)
        # 备份集必须直接位于校验目录内（与 dmrman 自身产出的备份集同构）。
        # 2026-11-27 170 实测：多一层 `unpack/` 子目录时，dmrman 报
        # RMAN[-8273] 无效的备份集目录；同文件直接放校验目录即校验通过。
        unpack_dir = remote_tmp
        try:
            _ssh_exec_pipe(client, remote_dump._wrap_login(
                f"mkdir -p {unpack_dir} && chown {_dm_os_user} {remote_tmp} {unpack_dir}"),
                timeout=60)
            remote_dump.sftp_put_resumable(
                client, backup_path, remote_pkg,
                rate_kbps=self.bandwidth_limit,
                label="达梦物理备份集校验推送")
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="校验产物推送远端失败: " + str(e)[:200])
        out, _e, rc = _ssh_exec_pipe(client, remote_dump._wrap_login(
            f"tar xzf {remote_pkg} -C {unpack_dir} && "
            # 解包产物属主是执行用户（root），dmrman 以达梦 OS 用户运行会
            # 读不到备份片，报 SBT[-127] 无效的备份集目录（2026-11-27 170
            # 实测：产物结构正常但 CHECK BACKUPSET 恒失败）——解包后必须
            # 递归改属主。
            f"chown -R {_dm_os_user} {unpack_dir} && "
            f"find {unpack_dir} -type f \\( -name '*.meta' -o -name '*.bak' \\) "
            f"-printf '%p\\n' | head -5 && echo '===COUNT===' && "
            f"find {unpack_dir} -type f \\( -name '*.meta' -o -name '*.bak' \\) "
            f"| wc -l"), timeout=600)
        listing = ((out.decode("utf-8", "replace")
                    if isinstance(out, bytes) else out) or "").strip()
        if rc != 0 or not listing:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=f"备份集解包失败或产物内无备份文件(rc={rc})")
        _files, _cnt = [], 0
        for line in listing.splitlines():
            s = line.strip()
            if s == "===COUNT===":
                continue
            if s.isdigit():
                _cnt = int(s)
            elif s:
                _files.append(s)
        meta_line = next((l for l in _files if l.lower().endswith(".meta")), "")
        if not meta_line:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=("产物中未找到备份集元数据(.meta)，不是有效的达梦备份集；"
                         "解包内容: " + "、".join(_files[:5] or ["(空)"])))
        # dmrman `CHECK BACKUPSET` 的入参是**备份集目录**，且要求
        # 「目录名 == 备份集名」（目录内是 <名>.meta / <名>.bak）。
        #   正确：/home/dmdba/dm_probe_1128/{dm_probe_1128.meta, .bak}
        #   我们旧产物：tar 打包丢了目录层 → 解包后 <名>.meta 直接躺在父目录，
        #   CHECK 传父目录 → SBT[-101] 无效路径；传 <名> 前缀 → RMAN[-8273]
        #   无效的备份集目录（2026-11-28 170 真机 A/B/C 实验确认）。
        # 因此这里做**结构归位**：扁平产物自动收进 <名>/ 子目录再校验。
        _meta_dir = os.path.dirname(meta_line).rstrip("/") or unpack_dir
        _base = os.path.splitext(os.path.basename(meta_line))[0]
        if os.path.basename(_meta_dir) == _base:
            bset_dir = _meta_dir                      # 已是标准结构
        else:
            bset_dir = f"{_meta_dir}/{_base}"
            _mv = (
                f"mkdir -p {shlex.quote(bset_dir)} && "
                f"mv {shlex.quote(_meta_dir)}/{shlex.quote(_base)}.meta "
                f"{shlex.quote(_meta_dir)}/{shlex.quote(_base)}.bak "
                f"{shlex.quote(_meta_dir)}/{shlex.quote(_base)}_*.bak "
                f"{shlex.quote(bset_dir)}/ 2>/dev/null; "
                f"chown -R {_dm_os_user} {shlex.quote(bset_dir)}")
            _mv_out, _mve, _mvrc = _ssh_exec_pipe(
                client, remote_dump._wrap_login(_mv), timeout=120)
            _chk, _ce, _crc = _ssh_exec_pipe(client, remote_dump._wrap_login(
                f"test -f {shlex.quote(bset_dir + '/' + _base + '.meta')} "
                f"&& echo BSET_OK"), timeout=30)
            _chk_txt = ((_chk.decode("utf-8", "replace")
                         if isinstance(_chk, bytes) else _chk) or "")
            if "BSET_OK" not in _chk_txt:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=(f"备份集结构异常：无法归位到 {bset_dir}/"
                             f"{_base}.meta（解包内容: %s）。请确认产物是达梦"
                             f"备份集（含同名 .meta/.bak）"
                             % "、".join(_files[:5])))
        # CHECK BACKUPSET 用 CTLSTMT 内联（与 PITR 同款：CTLFILE 在本介质
        # 报 -2423 postfix invalid；语句内字符串必须单引号）
        stmt = f"CHECK BACKUPSET '{bset_dir}'"
        shell = (f"su - {_dm_os_user} -c " +
                 shlex.quote('LD_LIBRARY_PATH={dm_bin_dir} {bin} CTLSTMT="{stmt}"'.format(
                     dm_bin_dir=os.path.dirname(dmrman_bin),
                     bin=dmrman_bin, stmt=stmt)))
        start = _time.time()
        out, err, rc = _ssh_exec_pipe(
            client, remote_dump._wrap_login(shell), timeout=3600)
        duration = round(_time.time() - start, 3)
        text = (out.decode("utf-8", "replace") if isinstance(out, bytes) else out) or ""
        errt = (err.decode("utf-8", "replace") if isinstance(err, bytes) else err) or ""
        blob = text + errt
        _ok_words = ("check backupset successfully", "检查备份集成功",
                     "校验备份集成功")
        if any(w in blob.lower() for w in _ok_words):
            n_files = _cnt or len(_files)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, verified=True,
                duration_sec=duration, stdout=blob[-1000:],
                message=(f"达梦物理备份深度校验通过：dmrman CHECK BACKUPSET "
                         f"校验成功（备份集 {bset_dir}，{n_files} 个备份文件）"))
        hint = ""
        if "DMAP" in blob or "-7170" in blob:
            hint = ("；提示：dmrman 依赖 DmAPService（dmap 辅助进程），"
                    "请在数据库服务器上启动: "
                    "使用数据库实际操作系统账号执行 nohup <DM_HOME>/bin/dmap &")
        return BackupResult(
            success=False, status=BackupStatus.FAILED, duration_sec=duration,
            stdout=blob[-1000:],
            message=("达梦物理备份深度校验失败：CHECK BACKUPSET 未通过"
                     f"(rc={rc}): {blob[-500:]}" + hint))

    def _restore_logical_remote(self, ssh_host: dict, backup_path: str,
                                **kwargs) -> BackupResult:
        """SSH 远端 dimp 逻辑恢复（平台机零安装：SFTP 推 .dmp → 远端 dimp 导入）。"""
        from core import remote_dump
        import time as _time
        ts = self._timestamp()
        dimp_bin = remote_dump.resolve_remote_tool(ssh_host, "dimp",
                                                   check_user=self._resolve_check_user(ssh_host))
        if not dimp_bin:
            return BackupResult(
                success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                message=(f"远端主机未找到 dimp（{self._resolve_check_user(ssh_host)} "
                         "用户 PATH 与常见安装目录均无），无法执行达梦逻辑恢复。"))
        extra = self._parse_extra()
        userid = self._connect_userid()
        target_db = kwargs.get("target_db")
        # remote_tmp/remote_dmp 在 try 内由 prepare_stage 给出（含 tmpfs 规避：
        # dmp 推送+解包体积≈整库，客户机 /tmp 挂成 tmpfs 会吃光内存）
        remote_tmp = ""
        remote_dmp = ""
        try:
            client = remote_dump._connect(ssh_host)
            from core.engines.file import _ssh_exec_pipe as _sep
            # 暂存目录必须落在**数据库 OS 用户可写**的位置：dimp 以该用户执行，
            # 而默认 /var/tmp/aidbm_stage 由 root 建、权限 700，低权用户连进入都
            # 不行 —— 实测报 "mkdir: 无法创建目录 /var/tmp/aidbm_stage: 权限不够"
            # 且要等到恢复阶段才炸。优先用该用户家目录下的 aidbm_stage。
            import shlex as _shlex_home
            _home_stage = ""
            try:
                _oh, _eh, _rch = _sep(
                    client, remote_dump._wrap_login(
                        "su - {0} -c 'mkdir -p $HOME/aidbm_stage && echo $HOME/aidbm_stage'"
                        .format(_shlex_home.quote(self._resolve_check_user(ssh_host)))),
                    timeout=30)
                _hl = (_oh.decode("utf-8", "replace") if isinstance(_oh, bytes)
                       else (_oh or "")).strip().splitlines()
                if _rch == 0 and _hl:
                    _home_stage = _hl[-1]
            except Exception:  # noqa: BLE001 - 探测失败沿用默认暂存目录
                _home_stage = ""
            _stage_base, _stage_warn = remote_dump.prepare_stage(
                client, self.task, "dameng_restore", label="达梦 dmp 恢复",
                dir_path=_home_stage or "")
            if _stage_warn:
                self.logger.warning("[%s] 恢复暂存目录: %s",
                                    self.task_name, _stage_warn)
            remote_tmp = "{0}/dm_rst_{1}".format(_stage_base.rstrip("/"), ts)
            remote_dmp = "{0}/{1}.dmp".format(remote_tmp, ts)
            # 先建远端目录再 SFTP 推送（put 不自动建目录）
            _sep(client, remote_dump._wrap_login(
                "mkdir -p {0}".format(remote_tmp)), timeout=60)
            sftp = client.open_sftp()
            sftp.close()
            remote_dump.sftp_put_resumable(
                client, backup_path, remote_dmp,
                rate_kbps=self.bandwidth_limit,
                label="达梦 dmp 恢复推送")
            # 暂存目录是平台（root）建的，而 dimp 以数据库 OS 用户（dmdba）执行、
            # 要在该目录写 LOG —— 不 chown 会「无日志 + rc 不可信」，平台侧
            # 甚至 1.7s 就报成功但目标 schema 为空（2026-11-28 真机命中）。
            import shlex as _shlex0
            try:
                _sep(client, remote_dump._wrap_login(
                    "chown -R {0} {1}".format(
                        _shlex0.quote(self._resolve_check_user(ssh_host)),
                        _shlex0.quote(remote_tmp))), timeout=60)
            except Exception as _ce:  # noqa: BLE001
                self.logger.warning("[%s] 恢复目录 chown 失败: %s",
                                    self.task_name, str(_ce)[:120])
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                message="恢复产物推送远端失败: " + str(e)[:200])
        scope_args = self._scope_args(extra, target_db=target_db,
                                     include_tables=False)
        # 异名 schema 恢复前置：dimp 的 SCHEMAS 目标必须已存在（170:5236 实测
        # 缺失时 rc=2）——用 dmPython 直连创建目标 schema（disql 管道引号
        # 多层嵌套不可靠，db_migrate 的 dmPython 方式已真机验证）
        if target_db:
            _pw2 = db.decrypt_secret(self.task.get("password") or "")
            try:
                import dmPython
                _conn = dmPython.connect(user="SYSDBA", password=_pw2,
                                         server=self.task.get("host"),
                                         port=int(self.task.get("port") or 5236),
                                         login_timeout=5)
                _cur = _conn.cursor()
                _cur.execute('CREATE SCHEMA "{0}" AUTHORIZATION "SYSDBA"'
                             .format(target_db.replace('"', '""')))
                _cur.close()
                _conn.close()
                self.logger.info("[%s] 已创建达梦目标 schema: %s",
                                 self.task_name, target_db)
            except Exception as _e:
                # 已存在（-2108 等）不阻塞；真实错误由 dimp 阶段如实暴露
                self.logger.info("[%s] 目标 schema 预创建跳过: %s",
                                 self.task_name, str(_e)[:120])
        # dimp 必须用解析出的绝对路径：root 登录 shell 的 PATH 通常没有
        # dimp（裸命令 rc=127，137 实测），dimp_bin 已在方法头解析
        # 连接串只放用户名，**密码走 stdin**（见下方 printf 管道）。实测该
        # 版本 dimp 不认 `USERID=SYSDBA/"pw"@host` 的双引号写法（密码含 @
        # 会被按第一个 @ 截断成 servername=123@host → -70028），也不支持
        # HOST=/PORT= 参数；唯一可靠的是交互式密码（A/B 实验 2026-11-28）。
        _dm_user = self.task.get("username") or "SYSDBA"
        _dm_host = self.task.get("host") or "127.0.0.1"
        _dm_port = int(self.task.get("port") or 5236)
        # decrypt_secret 对明文原样返回，避免任务密码是密文时把密文喂给 dimp
        _dm_pw = db.decrypt_secret(self.task.get("password") or "")
        cmd_parts = [dimp_bin or "dimp",
                     "USERID={0}@{1}:{2}".format(_dm_user, _dm_host, _dm_port),
                     "FILE={0}.dmp".format(ts),
                     "DIRECTORY={0}".format(remote_tmp),
                     "LOG={0}.log".format(ts),
                     # 恢复语义=以备份为准覆盖既有对象：目标 schema 已存在
                     # 同名表时 dimp 默认整表 fail（rc=2，137 实测：SYSDBA
                     # 存量测试表导致恢复失败）。REPLACE=drop+重建后重导。
                     # 注意不能加 IGNORE=Y：它会让 dimp 在表已存在时跳过
                     # 重建直接插数据，触发 -6602 唯一约束冲突（137 实测），
                     # 与 REPLACE 语义互斥。
                     "TABLE_EXISTS_ACTION=REPLACE"]
        sel_tables = kwargs.get("tables") or []
        if sel_tables:
            # DM8 dimp 的 SCHEMAS/OWNER/FULL 与 TABLES 属互斥「导入模式」，
            # 同时给出会 rc=1「暂时不支持多种导入模式」（170:5236 实测）。
            # 指定表时只保留映射参数 REMAP_SCHEMA，并用 TABLES=<源模式>.<表>
            # 精确定位（裸表名会让 dimp 找不到对象/等待确认）。
            scope_args = [a for a in scope_args
                          if a.startswith("REMAP_SCHEMA=")]
            _schemas = extra.get("schemas")
            if isinstance(_schemas, (list, tuple)):
                _schemas = _schemas[0] if _schemas else None
            elif isinstance(_schemas, str):
                _schemas = _schemas.split(",")[0]
            _src_schema = (extra.get("remap_source_schema") or _schemas
                           or extra.get("schema") or extra.get("owner")
                           or self.task.get("db_name") or "")
            _prefix = (_src_schema.strip('"') + ".") if _src_schema else ""
            names = ",".join(
                _prefix + str(x).strip().strip('"')
                for x in sel_tables if str(x).strip())
            cmd_parts.extend(scope_args)
            if names:
                cmd_parts.append("TABLES=" + names)
        else:
            cmd_parts.extend(scope_args)
        import shlex as _shlex
        from core.engines.file import _ssh_exec_pipe as _sep
        remote_cmd = " ".join(_shlex.quote(p) for p in cmd_parts)
        # 密码经 stdin 喂给 dimp（不进 argv、也不会被 USERID 里的 @ 截断）；
        # timeout 兜底防 dimp 停在其它交互提示上挂死（此前收到 0 字节到超时）。
        remote_cmd = ("mkdir -p {0} && printf '%s\\n' {1} | timeout 3400 {2}"
                      .format(_shlex.quote(remote_tmp),
                              _shlex.quote(_dm_pw), remote_cmd))
        # **必须以数据库 OS 用户执行**（与备份通道 dexp 对称）：dimp 需要 dmdba
        # 的环境变量（DM_HOME/PATH/LD_LIBRARY_PATH）与目录权限。root 直跑会
        # 立即退出且 rc=0、一个对象都不导，平台据此判"恢复成功"（假成功，
        # 2026-11-28 真机复现：1.9s 返回成功、目标 schema 空）。
        _dm_os_user = self._resolve_check_user(ssh_host)
        remote_cmd = "su - {0} -c {1}".format(
            _shlex.quote(_dm_os_user), _shlex.quote(remote_cmd))
        start = _time.time()
        out, err, rc = _sep(
            client, remote_dump._wrap_login(remote_cmd), timeout=3600)
        duration = round(_time.time() - start, 3)
        otext = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)
        etext = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)
        # dimp 的 LOG 是唯一可信证据（rc 与 stdout 都可能误导）：先读回再清理，
        # 否则失败时只剩一句「rc=0」无从排查（2026-11-28 达梦假成功踩到）。
        _dimp_log = ""
        try:
            _sftp = client.open_sftp()
            try:
                _lf = "{0}/{1}.log".format(remote_tmp, ts)
                with _sftp.open(_lf, "r") as _fh:
                    _dimp_log = _fh.read().decode("utf-8", "replace")[-2000:]
            finally:
                _sftp.close()
        except Exception:  # noqa: BLE001 - 日志缺失不阻断
            pass
        try:
            remote_dump.cleanup_remote_artifacts(client, [], dirs=[remote_tmp])
        except Exception:  # noqa: BLE001
            pass
        conn_note = "（达梦 dimp 将密码写入 USERID 参数，属官方语法惯例）"
        target_note = " 目标库/模式={0}".format(target_db) if target_db else ""
        _ok, _rc_note = self._dimp_result_ok(rc, otext + etext)
        # 假成功防护：dimp 在「一个对象都没选中 / 目标模式不存在」时也可能
        # rc=0。指定 target_db 时直接查目标 schema 的对象数作硬证据，
        # 为空即判失败（2026-11-28 真机：异名恢复报成功、目标 schema 空）。
        if _ok and target_db:
            try:
                import dmPython as _dmp
                _c = _dmp.connect(
                    user="SYSDBA",
                    password=db.decrypt_secret(self.task.get("password") or ""),
                    server=self.task.get("host"),
                    port=int(self.task.get("port") or 5236),
                    login_timeout=5)
                _cu = _c.cursor()
                # 必须查「表」数：schema 自身也在 dba_objects 里占一条，
                # 用 dba_objects 会把空 schema 判成"有对象"（2026-11-28 踩到）
                _cu.execute("select count(*) from dba_tables where owner=?",
                            (str(target_db).upper(),))
                _n = int(_cu.fetchone()[0])
                _cu.close()
                _c.close()
                if _n == 0:
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        backup_path=backup_path,
                        message=("达梦 dimp 返回成功但目标模式 {0} 为空"
                                 "（假成功防护：未导入任何对象，请核对 dump 的"
                                 "源模式与 REMAP_SCHEMA 参数）".format(target_db)))
            except Exception as _ce:  # noqa: BLE001 - 核对失败不推翻 dimp 结论
                self.logger.warning("[%s] 恢复后对象数核对失败: %s",
                                    self.task_name, str(_ce)[:120])
        if not _ok:
            return BackupResult(
                success=False, status=BackupStatus.FAILED, backup_path=backup_path,
                duration_sec=duration, stdout=otext, stderr=etext,
                message="远端 dimp 恢复失败(returncode={0}){1}{2}: {3}{4}".format(
                    rc, conn_note, target_note, (otext + etext)[-500:],
                    ("；dimp 日志尾部: " + _dimp_log[-600:]) if _dimp_log else ""))
        if _rc_note:
            conn_note = conn_note + _rc_note
        # 表改名：dimp 无 REMAP_TABLE，恢复成功后用远端 disql 执行
        # ALTER TABLE <schema>.<old> RENAME TO <new>（DM8 真机语法已验证）。
        # 失败必须让整次恢复判失败，不能留下「成功但表名没改」的假结果。
        renames = kwargs.get("table_renames") or {}
        renamed_note = ""
        if renames:
            # 改名目标 schema 必须是本次 dimp 实际导入的模式：优先 target_db，
            # 其次备份任务配置的 schemas/schema/owner/db_name。旧实现缺省写死
            # SYSDBA，源数据位于自建模式时 ALTER TABLE 找不到表（真机暴露）。
            _schemas = extra.get("schemas")
            if isinstance(_schemas, (list, tuple)):
                _schemas = _schemas[0] if _schemas else None
            elif isinstance(_schemas, str):
                _schemas = _schemas.split(",")[0]
            _imp_schema = (target_db or _schemas or extra.get("schema")
                           or extra.get("owner") or self.task.get("db_name")
                           or "SYSDBA")
            _schema_q = str(_imp_schema).strip('"').replace('"', '""')
            _lines = []
            for _old, _new in renames.items():
                _o = str(_old).split(".")[-1].replace('"', '""')
                _n = str(_new).replace('"', '""')
                _lines.append(
                    f'ALTER TABLE "{_schema_q}"."{_o}" RENAME TO "{_n}";')
            _disql = remote_dump.resolve_remote_tool(
                ssh_host, "disql",
                check_user=self._resolve_check_user(ssh_host)) or "disql"
            _shell = ("{bin} {uid} <<'AIDBM_SQL'\n{sql}\nEXIT;\nAIDBM_SQL").format(
                bin=_shlex.quote(_disql), uid=_shlex.quote(self._connect_userid()),
                sql="\n".join(_lines))
            try:
                _o2, _e2, _rc2 = _sep(
                    client, remote_dump._wrap_login(_shell), timeout=180)
                _t2 = ((_o2.decode("utf-8", "replace") if isinstance(_o2, bytes)
                        else str(_o2))
                       + (_e2.decode("utf-8", "replace") if isinstance(_e2, bytes)
                          else str(_e2)))
                if _rc2 != 0 or "[-" in _t2 or "语法分析出错" in _t2:
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        backup_path=backup_path, duration_sec=duration,
                        stdout=otext, stderr=_t2[-500:],
                        message="达梦表改名失败: " + _t2[-300:])
                renamed_note = "；表改名: " + ",".join(
                    f"{a}→{b}" for a, b in renames.items())
            except Exception as _re:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, duration_sec=duration,
                    message=f"达梦表改名执行失败: {_re}")
        # 恢复后校验（2026-11-13 170 真机实测缺陷）：dimp 在「目标模式里没有
        # 任何对象」时同样 rc=0，平台会报恢复成功但数据根本没落地（假成功）。
        # 指定目标模式时必须确认该模式里有对象，否则如实判失败。
        if target_db:
            try:
                import dmPython
                _pw3 = db.decrypt_secret(self.task.get("password") or "")
                _c3 = dmPython.connect(user="SYSDBA", password=_pw3,
                                       server=self.task.get("host"),
                                       port=int(self.task.get("port") or 5236),
                                       login_timeout=5)
                _cur3 = _c3.cursor()
                _cur3.execute("SELECT COUNT(*) FROM DBA_OBJECTS WHERE OWNER='%s'"
                              % str(target_db).upper().replace("'", "''"))
                _row3 = _cur3.fetchone() or [0]
                _n_obj = int(_row3[0] or 0)
                _cur3.close()
                _c3.close()
                if _n_obj <= 0:
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        backup_path=backup_path, duration_sec=duration,
                        stdout=otext, stderr=etext,
                        message=("达梦恢复未落地：目标模式 {0} 内无任何对象"
                                 "（dimp rc=0 但未导入任何数据）——请核对备份范围"
                                 "（SCHEMAS/OWNER）与恢复模式映射").format(target_db))
                self.logger.info("[%s] 达梦恢复校验: 目标模式 %s 对象数=%d",
                                 self.task_name, target_db, _n_obj)
            except Exception as _ve:
                self.logger.warning("[%s] 达梦恢复后对象校验跳过: %s",
                                    self.task_name, str(_ve)[:150])
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS, backup_path=backup_path,
            duration_sec=duration, stdout=otext, stderr=etext,
            checksum=db.sha256_file(backup_path),
            message="达梦 远程 dimp 逻辑恢复成功{0}{1}{2}".format(
                conn_note, target_note, renamed_note))

    # ---------------- 列出数据库 ----------------
    def list_databases(self) -> list:
        """列举达梦实例/数据库名。

        完整列举需使用 disql 连接后查询，本引擎为简化实现直接返回空列表，
        由用户在任务配置中指定 db_name / schemas / owner。
        """
        return []
