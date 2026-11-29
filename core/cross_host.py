# -*- coding: utf-8 -*-
"""
跨主机恢复辅助：将备份文件 SFTP 推送到目标主机，SSH 远程执行恢复命令。

支持的恢复类型：
- mysql    : mysql / mariadb 客户端
- postgresql: psql / pg_restore
- oracle   : impdp（服务端工具，需要 DIRECTORY）
- redis    : redis-server（加载 .rdb 文件并启动）
- mongodb  : mongorestore
- file     : tar 解压到指定目录
- kingbase : ksql / sys_restore
- dameng   : dimp 导入

通用流程：
1. SFTP 上传 backup_path 到目标主机的任务暂存目录（resolve_stage_dir，
   不再写死 /tmp：客户机 /tmp 常是 tmpfs 或根分区，恢复包会把它撑满），
   上传前做一次空间预检（ensure_remote_stage_ok）
2. SSH 在目标主机上调用对应恢复命令（解包工作目录同样落在暂存目录）
3. 流式捕获执行日志
4. 返回结果
"""
import os
import re
import time
from shlex import quote as shlex_quote
import paramiko

from core.redact import redact_cmd as _redact_cmd

# 目标库名会拼进远端 shell 命令（以目标主机的 SSH 用户身份执行），必须先做
# 字符白名单校验：含引号/反引号/分号/$() 等即等于允许命令注入。
_DB_NAME_UNSAFE = re.compile(r"[\s'\"`\\;|&$<>()\n\r\t]")


def _guard_db_name(name: str, kind: str = "目标库") -> str:
    """恢复目标库名安全校验（空值原样返回，表示沿用源库/默认）。"""
    s = (name or "").strip()
    if not s:
        return ""
    if _DB_NAME_UNSAFE.search(s):
        raise ValueError(
            "非法的%s名 %r：不允许空白与 shell 特殊字符"
            "（'\"`\\;|&$<>() 等），以免远端恢复命令被注入。" % (kind, s))
    return s


def _stage_task_for(target_host_info: dict, task: dict = None) -> dict:
    """构造「目标主机」的暂存目录解析上下文。

    ``resolve_stage_dir`` 的 tmpfs 规避探测按 ssh_host_key/host 做 30 分钟缓存，
    而跨主机恢复的目标主机与源任务主机不是同一台——必须把目标主机标识注入，
    否则会误用源主机的探测结果，把大包写到目标机的 tmpfs 上。
    显式配置的 ``extra_options.backup_stage_dir`` 原样保留（用户意图）。
    """
    st = dict(task or {})
    info = target_host_info or {}
    hk = str(info.get("host_key") or info.get("hostname") or "").strip()
    if hk:
        st["ssh_host_key"] = f"{hk}|xrestore"
    return st


def _host_key_policy():
    """主机公钥策略：默认兼容，严格模式校验 known_hosts。

    system_config ``ssh_strict_host_key=1`` 时切到 RejectPolicy 并加载系统
    known_hosts（防 MITM）；未登记过的目标主机连接会直接失败，需先把公钥
    写入 known_hosts。默认保持 AutoAddPolicy 以兼容存量部署。
    """
    try:
        import core.db as _db
        if str(_db.get_system_config("ssh_strict_host_key") or "").strip().lower() in (
                "1", "true", "yes", "on"):
            return paramiko.RejectPolicy(), True
    except Exception:  # noqa: BLE001
        pass
    return paramiko.AutoAddPolicy(), False


def _build_ssh(target_host_info: dict):
    """构造到目标主机的 SSH 客户端（不复用主连接池，因为恢复是一次性操作）。"""
    client = paramiko.SSHClient()
    _policy, _strict = _host_key_policy()
    client.set_missing_host_key_policy(_policy)
    if _strict:
        client.load_system_host_keys()
    connect = dict(
        hostname=target_host_info.get("hostname") or "",
        port=int(target_host_info.get("port") or 22),
        username=target_host_info.get("username") or "root",
        timeout=30,
        allow_agent=False, look_for_keys=False,
    )
    pw = target_host_info.get("password") or ""
    auth = target_host_info.get("auth_type") or "password"
    if auth == "key" and target_host_info.get("private_key"):
        import io
        try:
            key = paramiko.RSAKey.from_private_key(io.StringIO(target_host_info["private_key"]))
        except Exception:
            key = paramiko.Ed25519Key.from_private_key(io.StringIO(target_host_info["private_key"]))
        connect["pkey"] = key
    else:
        connect["password"] = pw
    client.connect(**connect)
    return client


def _sftp_upload(client, local_path: str, remote_path: str, log) -> int:
    """SFTP 上传文件并返回远端文件大小。"""
    sftp = client.open_sftp()
    try:
        sftp.put(local_path, remote_path)
        sftp.chmod(remote_path, 0o644)
        st = sftp.stat(remote_path)
        return st.st_size
    finally:
        sftp.close()


def _remote_exec_logged(client, cmd: str, timeout: int = 3600, log=None):
    """在远程执行命令并逐行回调 log(line)，返回 (out, err, rc)。"""
    log = log or (lambda x: None)
    t = client.get_transport()
    sess = t.open_session()
    sess.exec_command(cmd)
    out, err = b"", b""
    start = time.time()
    last_beat = start
    while not sess.exit_status_ready():
        if time.time() - start > timeout:
            sess.close()
            raise RuntimeError(f"远程命令超时({timeout}s)")
        if time.time() - last_beat >= 30:
            log(f"…心跳: 已执行 {int(time.time()-start)}s")
            last_beat = time.time()
        if sess.recv_ready():
            out += sess.recv(65536)
        elif sess.recv_stderr_ready():
            err += sess.recv_stderr(4096)
        else:
            time.sleep(0.05)
    while sess.recv_ready():
        out += sess.recv(65536)
    while sess.recv_stderr_ready():
        err += sess.recv_stderr(4096)
    rc = sess.recv_exit_status()
    return out, err, rc


def _is_real_error(s: str) -> bool:
    up = s.upper()
    if "[ERROR]" in up or up.startswith("ERROR "):
        return True
    if "FATAL" in up and "ERROR" in up:
        return True
    if " [ERROR] " in s and "[MY-" in s:
        return True
    return False


def cross_host_restore(db_type: str, backup_path: str, target_host_info: dict,
                        target_db: str = "", extra: dict = None, log=None,
                        task: dict = None) -> dict:
    """跨主机恢复主入口。
    返回 {ok, message, target_path}。

    task: 源任务字典（可选，仅用于解析暂存目录与空间预检所需的
    ``extra_options.backup_stage_dir`` / 任务 id / 上次产物大小）。
    """
    extra = extra or {}
    log = log or (lambda x: None)
    if not os.path.isfile(backup_path):
        return {"ok": False, "message": f"备份文件不存在: {backup_path}"}

    log(f"跨主机恢复: {db_type} -> {target_host_info.get('hostname')}")
    client = _build_ssh(target_host_info)
    tmp_plain = None
    remote = ""
    try:
        from core.remote_dump import _resolve_remote_bin
        # 压缩产物处理：平台默认 zstd 压缩。优先在目标机解压（有 zstd/gunzip）；
        # 目标机没有解压工具时（用户要求"数据库服务器不装任何工具"），在平台侧
        # 解压后上传明文，保证离线/免安装场景也能恢复。
        upload_path = backup_path
        lower_bp = backup_path.lower()
        if lower_bp.endswith(".zst") or lower_bp.endswith(".gz"):
            _tool = "zstd" if lower_bp.endswith(".zst") else "gunzip"
            if not (_resolve_remote_bin(client, "zstd") if _tool == "zstd"
                    else (_resolve_remote_bin(client, "gunzip")
                          or _resolve_remote_bin(client, "gzip"))):
                import subprocess as _sp
                import tempfile as _tf
                tmp_plain = _tf.NamedTemporaryFile(
                    prefix="bk_xrestore_", suffix=".sql", delete=False).name
                _dec = (["zstd", "-dc", backup_path] if _tool == "zstd"
                        else ["gunzip", "-c", backup_path])
                with open(tmp_plain, "wb") as _out:
                    _r = _sp.run(_dec, stdout=_out, stderr=_sp.PIPE, timeout=3600)
                if _r.returncode != 0:
                    return {"ok": False,
                            "message": f"平台侧解压失败（{_tool}）: "
                                       f"{_r.stderr.decode('utf-8','replace')[:300]}"}
                upload_path = tmp_plain
                log(f"目标机无 {_tool}，已在平台侧解压为明文上传: "
                    f"{os.path.getsize(tmp_plain)} bytes")

        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"bk_restore_{ts}_{os.path.basename(upload_path)}"
        # 远端暂存目录：不再写死 /tmp（客户机 /tmp 常是 tmpfs=内存盘或根分区，
        # 恢复包 + 解包目录会把机器撑满，与备份侧同款事故）。按目标主机解析，
        # 并在上传前做空间预检——空间不够要在这里失败，而不是上传到一半 ENOSPC。
        from core.remote_dump import prepare_stage
        stage_task = _stage_task_for(target_host_info, task)
        try:
            # 统一入口：解析（含 tmpfs 规避）+ 建目录 + 空间预检；
            # 恢复包要上传 + 解包，按 3 倍预算（need_factor=3.0）。
            stage_dir, _warn = prepare_stage(
                client, stage_task, db_type,
                label=f"{db_type} 跨主机恢复包", need_factor=3.0)
        except RuntimeError as _e:
            return {"ok": False,
                    "message": f"目标主机暂存空间不足，恢复未开始：{_e}"}
        if _warn:
            log(f"[暂存目录提示] {_warn}")
        remote = f"{stage_dir}/{fname}"
        local_size = os.path.getsize(upload_path)
        log(f"SFTP 上传: {upload_path}({local_size} bytes) -> {remote}")
        up_size = _sftp_upload(client, upload_path, remote, log)
        log(f"上传完成: 远端 {up_size} bytes")

        # 构造恢复命令
        # PostgreSQL/Kingbase 的工具可能不在 PATH（旧版 /usr/bin/psql 无法
        # 完成 SCRAM 认证），需从运行中进程解析正确版本，注入命令构造。
        if db_type == "mysql":
            # MySQL 8.4+ 移除了 RESET MASTER，需根据目标实例版本选择重置语句
            extra = dict(extra)
            mysql_bin = _resolve_remote_bin(client, "mysql") or "mysql"
            # 注入绝对路径，命令构造处统一使用（远端 PATH 常没有 mysql）
            extra["_mysql_bin"] = mysql_bin
            mhost, mport = "127.0.0.1", extra.get("source_port") or 3306
            muser = extra.get("source_username") or "root"
            mpw = extra.get("source_password") or ""
            ver_cmd = (f"{mysql_bin} -h {mhost} -P {mport} -u {muser} "
                       f"-p'{mpw}' -N -e 'SELECT VERSION();' 2>/dev/null")
            _o, _e, _rc = _remote_exec_logged(client, ver_cmd, timeout=60, log=lambda x: None)
            _ver = (_o or b"").decode("utf-8", "replace").strip()
            _parts = _ver.split(".")
            _maj = int(_parts[0]) if _parts and _parts[0].isdigit() else 0
            _min = int(_parts[1]) if len(_parts) > 1 and _parts[1].isdigit() else 0
            if _maj > 8 or (_maj == 8 and _min >= 4):
                extra["_mysql_reset_sql"] = "RESET BINARY LOGS AND GTIDS"
            else:
                extra["_mysql_reset_sql"] = "RESET MASTER"
        if db_type == "postgresql":
            from core.remote_dump import _resolve_remote_bin
            extra = dict(extra)
            extra["_pg_psql_bin"] = _resolve_remote_bin(client, "psql") or "psql"
            extra["_pg_restore_bin"] = _resolve_remote_bin(client, "pg_restore") or "pg_restore"
        if db_type in ("opengauss", "panwei"):
            from core.remote_dump import _resolve_remote_bin
            extra = dict(extra)
            extra["_og_restore_bin"] = _resolve_remote_bin(client, "gs_restore") or "gs_restore"
            extra["_og_gsql_bin"] = _resolve_remote_bin(client, "gsql") or "gsql"
        if db_type == "kingbase":
            # 金仓客户端工具通常不在 root PATH（Server/ClientTools 专用目录），
            # 必须动态解析绝对路径，否则 rc=127 command not found
            from core.remote_dump import _resolve_remote_bin
            extra = dict(extra)
            extra["_kb_restore_bin"] = _resolve_remote_bin(client, "sys_restore") or "sys_restore"
            extra["_kb_ksql_bin"] = _resolve_remote_bin(client, "ksql") or "ksql"
        # 全实例 tar.gz：解包后逐库恢复（结构按源端、库名沿用 manifest）
        if os.path.basename(remote).lower().endswith(
                (".tar.gz", ".tgz")) and db_type in (
                "mysql", "mariadb", "postgresql", "kingbase", "opengauss", "panwei"):
            cmd = _build_full_instance_restore_cmd(db_type, remote, extra)
            # 任务级自定义环境变量前缀（contextvar，由 scheduler 设置）
            from core.remote_dump import current_task_env_export
            cmd = current_task_env_export() + cmd
            log(f"全实例跨主机恢复: {_redact_cmd(cmd, 200)}")
            out, err, rc = _remote_exec_logged(client, cmd, timeout=14400, log=log)
            out_s = out.decode("utf-8", "replace")
            err_s = err.decode("utf-8", "replace")
            for line in (out_s + err_s).splitlines():
                s = line.strip()
                if s:
                    log(f"REMOTE: {s}")
            ok = rc == 0
            msg = f"全实例跨主机恢复{'成功' if ok else '失败'}(rc={rc})"
            return {"ok": ok, "message": msg, "rc": rc,
                    "remote_path": remote, "stdout_tail": out_s[-2000:],
                    "stderr_tail": err_s[-2000:],
                    "full_instance": True}

        cmd = _build_restore_cmd(db_type, remote, target_db, extra, target_host_info)
        # 任务级自定义环境变量前缀（contextvar，由 scheduler 设置）
        from core.remote_dump import current_task_env_export
        cmd = current_task_env_export() + cmd
        log(f"远程执行: {_redact_cmd(cmd, 200)}")
        out, err, rc = _remote_exec_logged(client, cmd, timeout=7200, log=log)
        out_s = out.decode("utf-8", "replace")
        err_s = err.decode("utf-8", "replace")
        for line in (out_s + err_s).splitlines():
            s = line.strip()
            if not s:
                continue
            log(f"REMOTE: {s}")
        ok = rc == 0
        if not ok and db_type == "dameng":
            # 达梦 dimp 在「导入成功但有警告」时返回 2（日志「成功终止导入」）。
            # 跨主机恢复与引擎内通道必须同口径，否则同一份产物两条通道结论不一致。
            try:
                from core.engines.dameng import DamengEngine
                _okd, _note = DamengEngine._dimp_result_ok(rc, out_s + err_s)
                if _okd:
                    ok = True
                    log(f"[达梦] {_note}")
            except Exception:  # noqa: BLE001
                pass
        msg = f"恢复{'成功' if ok else '失败'}(rc={rc})"
        # 达梦：dimp 在「目标模式里没有任何对象」时同样返回 0（假成功，170 实测）。
        # 指定目标模式时回查对象数，0 即如实判失败。
        if ok and db_type == "dameng" and (target_db or "").strip():
            try:
                import dmPython as _dm
                _pwv = extra.get("source_password") or extra.get("dm_sysdba") or ""
                _thost = ((target_host_info or {}).get("hostname")
                          or extra.get("source_host") or "127.0.0.1")
                _c = _dm.connect(user="SYSDBA", password=_pwv, server=_thost,
                                 port=int(extra.get("source_port") or 5236),
                                 login_timeout=6)
                _cur = _c.cursor()
                _cur.execute("SELECT COUNT(*) FROM DBA_OBJECTS WHERE OWNER='%s'"
                             % str(target_db).upper().replace("'", "''"))
                _n = int((_cur.fetchone() or [0])[0] or 0)
                _cur.close()
                _c.close()
                if _n <= 0:
                    ok = False
                    msg = (f"恢复失败(rc={rc})：目标模式 {target_db} 内无任何对象"
                           f"（dimp 未实际导入，请核对备份范围与目标模式映射）")
                else:
                    msg = f"恢复成功(rc={rc})：目标模式 {target_db} 对象数={_n}"
            except Exception as _e:
                log(f"[校验] 达梦恢复后对象校验跳过: {str(_e)[:120]}")
        return {"ok": ok, "message": msg, "rc": rc,
                "remote_path": remote, "stdout_tail": out_s[-2000:],
                "stderr_tail": err_s[-2000:]}
    except Exception as e:
        log(f"跨主机恢复异常: {e}")
        return {"ok": False, "message": f"跨主机恢复异常: {e}"}
    finally:
        if tmp_plain and os.path.exists(tmp_plain):
            try:
                os.unlink(tmp_plain)
            except Exception:
                pass
        # 清理目标机侧的大文件（恢复包 + 解压出的明文/过滤中间件）。
        # 此前恢复包永久留在 /tmp，反复恢复会在小磁盘机器上累积撑爆根分区。
        if remote:
            _cands = [remote, remote + ".strip"]
            for _suf in (".gz", ".zst", ".bz2"):
                if remote.endswith(_suf):
                    _cands.append(remote[:-len(_suf)])
            try:
                _cmd = ("rm -f " + " ".join(shlex_quote(p) for p in _cands)
                        + " 2>/dev/null")
                _sess = client.get_transport().open_session()
                _sess.exec_command(_cmd)
                _sess.recv_exit_status()
                _sess.close()
            except Exception:
                pass
        try:
            client.close()
        except Exception:
            pass


def _build_full_instance_restore_cmd(db_type: str, remote_pkg: str,
                                     extra: dict) -> str:
    """全实例 tar.gz 跨主机恢复命令：解包 → 逐库恢复（库名沿用源端）。

    tar 结构（备份端生成）：manifest.json + dbs/<db>.sql|.dump [ + globals.sql ]
    - mysql/mariadb：CREATE DATABASE IF NOT EXISTS → 逐库导入（含 RESET 主库 binlog/GTID）
    - postgresql：CREATE DATABASE → pg_restore 逐库；globals.sql 存在则一并应用
    - kingbase：同上，工具为 sys_restore / ksql
    目标库名 target_db 参数对全实例产物不适用（多库沿用源端库名）。
    """
    host = "127.0.0.1"
    # 解包工作目录落在「恢复包所在目录」（即目标机的任务暂存目录）：
    # 不再写死 /tmp，避免 tmpfs/根分区被整库解包内容撑满。
    work_base = os.path.dirname(remote_pkg) or "/tmp"
    work_tpl = f"{work_base}/bp_fi_restore.XXXXXX"
    if db_type in ("mysql", "mariadb"):
        port = extra.get("source_port") or 3306
        user = extra.get("source_username") or "root"
        pw = extra.get("source_password") or ""
        pw_esc = pw.replace("'", "'\\''")
        reset_sql = extra.get("_mysql_reset_sql") or "RESET MASTER"
        return f"""set -e
WORK=$(mktemp -d '{work_tpl}')
trap 'rm -rf "$WORK"' EXIT
tar -xzf '{remote_pkg}' -C "$WORK"
# 用函数封装连接参数：避免带引号命令存入变量后引号不再解析（密码会带上引号）
run_sql() {{ mysql --no-defaults -h {host} -P {port} -u {user} -p'{pw_esc}' "$@"; }}
run_sql -e '{reset_sql}' || true
OK=0; FAIL=0
for f in "$WORK"/dbs/*.sql; do
  [ -e "$f" ] || continue
  db=$(basename "$f" .sql)
  if run_sql -e "CREATE DATABASE IF NOT EXISTS \\`$db\\` CHARACTER SET utf8mb4" \\
     && run_sql "$db" < "$f"; then
    echo "[OK] $db"; OK=$((OK+1))
  else
    echo "[FAIL] $db"; FAIL=$((FAIL+1))
  fi
done
echo "RESTORE_SUMMARY ok=$OK fail=$FAIL"
[ "$FAIL" -eq 0 ]"""

    # ---- PG 系 ----
    if db_type == "postgresql":
        port = extra.get("source_port") or 5432
        user = extra.get("source_username") or "postgres"
        pw = extra.get("source_password") or ""
        psql_bin = extra.get("_pg_psql_bin") or "psql"
        restore_bin = extra.get("_pg_restore_bin") or "pg_restore"
        maint = "postgres"
        env = f"export PGPASSWORD='{pw}';"
        loop_restore = restore_bin
        create_via = psql_bin
        global_apply = f'[ -f "$WORK/globals.sql" ] && {psql_bin} -h {host} -p {port} -U {user} -d {maint} -f "$WORK/globals.sql" || echo "[SKIP] globals"'
    elif db_type == "kingbase":
        port = extra.get("source_port") or 54321
        user = extra.get("source_username") or "SYSTEM"
        pw = extra.get("source_password") or ""
        psql_bin = extra.get("_kb_ksql_bin") or "ksql"
        restore_bin = extra.get("_kb_restore_bin") or "sys_restore"
        maint = "kingbase"
        env = (f"export PGPASSWORD='{pw}';"
               f"export KINGBASE_PASSWORD='{pw}';")
        loop_restore = restore_bin
        create_via = psql_bin
        wflag = ""
        global_apply = f'[ -f "$WORK/globals.sql" ] && {psql_bin} -h {host} -p {port} -U {user} -d {maint} -f "$WORK/globals.sql" || echo "[SKIP] globals"'
    elif db_type in ("opengauss", "panwei"):
        # sha256 认证不读 PGPASSWORD：全部命令带 -W；gs_* 需 GAUSSHOME/lib
        # （openGauss 默认 26000/gaussadmin；磐维默认 12800/omm）
        port = extra.get("source_port") or (12800 if db_type == "panwei" else 26000)
        user = extra.get("source_username") or ("omm" if db_type == "panwei" else "gaussadmin")
        pw = extra.get("source_password") or ""
        psql_bin = extra.get("_og_gsql_bin") or "gsql"
        restore_bin = extra.get("_og_restore_bin") or "gs_restore"
        maint = "postgres"
        env = (f"export GAUSSHOME=$(dirname $(dirname {psql_bin}));"
               f"export LD_LIBRARY_PATH=$GAUSSHOME/lib:${{LD_LIBRARY_PATH:-}};")
        loop_restore = restore_bin
        create_via = psql_bin
        wflag = f"-W '{pw}'"
        global_apply = f'[ -f "$WORK/globals.sql" ] && {psql_bin} -h {host} -p {port} -U {user} {wflag} -d {maint} -f "$WORK/globals.sql" || echo "[SKIP] globals"'
    else:
        return f"echo '[ERROR] db_type {db_type} 不支持全实例跨主机恢复'; exit 1"

    return f"""set -e
WORK=$(mktemp -d '{work_tpl}')
trap 'rm -rf "$WORK"' EXIT
tar -xzf '{remote_pkg}' -C "$WORK"
{env}
OK=0; FAIL=0
for f in "$WORK"/dbs/*.dump; do
  [ -e "$f" ] || continue
  db=$(basename "$f" .dump)
  EXISTS=$({create_via} -h {host} -p {port} -U {user} {wflag} -d {maint} -tAc \\
    "SELECT 1 FROM pg_database WHERE datname='$db'" 2>/dev/null || true)
  [ "$EXISTS" = "1" ] || {create_via} -h {host} -p {port} -U {user} {wflag} -d {maint} \\
    -c "CREATE DATABASE \\"$db\\"" || {{ echo "[FAIL] $db (createdb)"; FAIL=$((FAIL+1)); continue; }}
  if {loop_restore} -h {host} -p {port} -U {user} {wflag} -d "$db" --no-owner "$f"; then
    echo "[OK] $db"; OK=$((OK+1))
  else
    echo "[FAIL] $db (restore)"; FAIL=$((FAIL+1))
  fi
done
{global_apply} || true
echo "RESTORE_SUMMARY ok=$OK fail=$FAIL"
[ "$FAIL" -eq 0 ]"""


def _build_restore_cmd(db_type: str, remote_pkg: str, target_db: str,
                       extra: dict, target_host_info: dict) -> str:
    """构造各 DB 跨主机恢复命令（目标主机上执行）。"""
    # 统一入口校验：库名来自 API 入参，直接拼 shell 会成为命令注入通道。
    # file 类型的目标是目录路径（允许空格等，走 shlex_quote），不做库名白名单。
    if db_type != "file":
        target_db = _guard_db_name(target_db)
    base = extra.get("base_dir") or ""
    # 数据库 OS 用户（标准变量：主机级 db_os_user > 库型默认），
    # Oracle/DM 等工具链仅在其属主用户 profile 中可用
    from core.remote_dump import resolve_db_os_user
    os_user = resolve_db_os_user(None, target_host_info, db_type=db_type)
    # 跨主机恢复统一在目标主机本机执行（127.0.0.1），而不是连接源库地址。
    # 端口默认取源任务端口（假设目标机运行同端口实例），可由 target_port 覆盖。
    if db_type == "mysql":
        host = "127.0.0.1"
        port = extra.get("source_port") or 3306
        user = extra.get("source_username") or "root"
        pw = extra.get("source_password") or ""
        pw_esc = pw.replace("'", "'\\''")
        # 远端 mysql 客户端绝对路径（cross_host_restore 解析注入）；
        # 目标机 PATH 里常常没有 mysql（源码安装于 /opt/mysql*/bin）
        mysql_bin = extra.get("_mysql_bin") or "mysql"
        # 解压：平台默认 zstd，历史产物可能是 gzip；明文则直接回放。
        # 注意 .zst/.gz 必须解压后再交给 mysql，直接喂压缩流必然 rc=1。
        actual = remote_pkg
        if remote_pkg.endswith(".gz"):
            actual = remote_pkg[:-3]
            pre = f"gunzip -c '{remote_pkg}' > '{actual}' && "
        elif remote_pkg.endswith(".zst"):
            actual = remote_pkg[:-4]
            pre = f"zstd -dc '{remote_pkg}' > '{actual}' && "
        elif remote_pkg.endswith(".bz2"):
            actual = remote_pkg[:-4]
            pre = f"bunzip2 -c '{remote_pkg}' > '{actual}' && "
        else:
            pre = ""
        target = shlex_quote(target_db) if target_db else ""
        # 目标库不存在时自动创建：单库 dump 不含 CREATE DATABASE，
        # 否则导入报 ERROR 1049 Unknown database（全实例路径已有自动建库，
        # 单库跨主机路径此前缺失）。
        create_part = ""
        strip_part = ""
        if target_db:
            # 已过 _guard_db_name（无引号/反引号/分号等），再剔除反引号确保
            # CREATE DATABASE 的标识符包裹不可被闭合
            safe_db = str(target_db).replace("`", "")
            create_part = (
                f"{mysql_bin} -h {host} -P {port} -u {user} -p'{pw_esc}' "
                f"-e 'CREATE DATABASE IF NOT EXISTS `{safe_db}`' && "
            )
            # mysqldump --databases 产物自带 CREATE DATABASE/USE，会把数据
            # 写回源库名（目标库变空壳、甚至污染源库），导入前必须剥离。
            # 用 grep -a 按文本方式过滤，避免二进制列被当作 binary 文件跳过。
            strip_part = (
                f"LC_ALL=C grep -avE '^(CREATE DATABASE|USE )' '{actual}' "
                f"> '{actual}.strip' && mv -f '{actual}.strip' '{actual}' && "
            )
        # 恢复前清空 GTID，避免含 GTID_PURGED 的备份导入时报 1840；
        # 无 RELOAD 权限时不应阻断导入，故容错处理（导入本身仍会报真实错误）
        reset_sql = extra.get("_mysql_reset_sql") or "RESET MASTER"
        return (
            f"{pre}{strip_part}{create_part}"
            f"{mysql_bin} -h {host} -P {port} -u {user} -p'{pw_esc}' "
            f"-e '{reset_sql}' || true; "
            f"{mysql_bin} -h {host} -P {port} -u {user} -p'{pw_esc}' {target} < '{actual}'"
        )

    elif db_type == "postgresql":
        host = "127.0.0.1"
        port = extra.get("source_port") or 5432
        user = extra.get("source_username") or "postgres"
        pw = extra.get("source_password") or ""
        # 优先使用从运行中进程解析出的正确版本工具（避免 PATH 中旧版
        # /usr/bin/psql 因 SCRAM 认证失败）
        psql_bin = extra.get("_pg_psql_bin") or "psql"
        pg_restore_bin = extra.get("_pg_restore_bin") or "pg_restore"
        actual = remote_pkg
        if remote_pkg.endswith(".gz"):
            actual = remote_pkg[:-3]
            pre = f"gunzip -c '{remote_pkg}' > '{actual}' && "
        elif remote_pkg.endswith(".zst"):
            actual = remote_pkg[:-4]
            pre = f"zstd -dc '{remote_pkg}' > '{actual}' && "
        elif remote_pkg.endswith(".bz2"):
            actual = remote_pkg[:-4]
            pre = f"bunzip2 -c '{remote_pkg}' > '{actual}' && "
        else:
            pre = ""
        # 目标库不存在时自动创建（2026-11-13 170 真机实测缺陷：单库 dump 不含
        # CREATE DATABASE，恢复到异名库必报 FATAL: database "xxx" does not exist；
        # MySQL 分支早有该逻辑，PG 分支此前缺失）。
        safe_db = ""
        createdb = ""
        if target_db:
            safe_db = (str(target_db).replace('"', "").replace("'", "")
                       .replace(";", "").replace("`", "").strip())
            if safe_db:
                createdb = (
                    f"export PGPASSWORD='{pw}'; "
                    f"{psql_bin} -h {host} -p {port} -U {user} -d postgres -tAc "
                    f"\"SELECT 1 FROM pg_database WHERE datname='{safe_db}'\" | grep -q 1 || "
                    f"{psql_bin} -h {host} -p {port} -U {user} -d postgres "
                    f"-c 'CREATE DATABASE \"{safe_db}\"' || true; ")
        if remote_pkg.endswith(".dump"):
            return (f"{createdb}export PGPASSWORD='{pw}'; {pre}{pg_restore_bin} "
                    f"-h {host} -p {port} -U {user} -d {shlex_quote(safe_db or 'postgres')} -c '{actual}'")
        target = f"-d {shlex_quote(safe_db)}" if safe_db else ""
        return (f"{createdb}export PGPASSWORD='{pw}'; {pre}{psql_bin} "
                f"-h {host} -p {port} -U {user} {target} -f '{actual}'")

    elif db_type == "oracle":
        # Oracle 真实 impdp 恢复：动态解析 impdp 与 DATA_PUMP_DIR（不写死路径），
        # dmp 是 Data Pump 逻辑备份时直接导入；RMAN 物理备份片(.bkp)无法用 impdp，
        # 如实报错（不伪造成功）。
        if not remote_pkg.endswith((".dmp", ".dmp.gz")):
            return (f"echo '[ERROR] RMAN 物理备份片(.bkp)请使用 RMAN 恢复通道"
                    f"（RESTORE/RECOVER），impdp 不适用'; exit 1;")
        svc = extra.get("source_db") or target_db or "orcl"
        port = extra.get("source_port") or 1521
        user = extra.get("source_username") or "system"
        pw = extra.get("source_password") or ""
        conn = f"{user}/{pw}@//127.0.0.1:{port}/{svc}"
        script = f"""#!/bin/bash
set -u
IMPDP=$(su - {os_user} -c 'command -v impdp' 2>/dev/null | head -1)
if [ -z "$IMPDP" ]; then
  IMPDP=$(find /u01/app/oracle/product/*/*/bin /u01/app/oracle/*/bin -maxdepth 1 -name impdp -type f 2>/dev/null | head -1)
fi
if [ -z "$IMPDP" ]; then
  echo "[ERROR] 目标主机未找到 impdp（{os_user} 用户 PATH 与常见 ORACLE_HOME 目录均无）"
  exit 127
fi
echo "IMPDP=$IMPDP"
DP=$(su - {os_user} -c "sqlplus -s / as sysdba" <<'EOSQL' 2>/dev/null | grep '^/' | head -1
SET HEADING OFF
SET PAGESIZE 0
SET FEEDBACK OFF
SELECT directory_path FROM all_directories WHERE directory_name = 'DATA_PUMP_DIR';
EXIT;
EOSQL
)
if [ -z "$DP" ]; then
  echo "[ERROR] 无法在目标主机解析 DATA_PUMP_DIR 实际路径"
  exit 1
fi
echo "DP=$DP"
cp '{remote_pkg}' "$DP/platform_restore.dmp" || exit 1
chown {os_user} "$DP/platform_restore.dmp" 2>/dev/null
su - {os_user} -c "$IMPDP '{conn}' DIRECTORY=DATA_PUMP_DIR DUMPFILE=platform_restore.dmp LOGFILE=platform_restore.log TABLE_EXISTS_ACTION=REPLACE"
RC=$?
tail -30 "$DP/platform_restore.log" 2>/dev/null
exit $RC
"""
        import base64
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        return f"echo {b64} | base64 -d | bash"

    elif db_type == "kingbase":
        host = "127.0.0.1"
        port = extra.get("source_port") or 54321
        user = extra.get("source_username") or "SYSTEM"
        pw = extra.get("source_password") or ""
        pw_esc = pw.replace("'", "'\\''")
        # V8 兼容 PGPASSWORD；V9 起读 KINGBASE_PASSWORD，两个都导出
        env = f"export PGPASSWORD='{pw_esc}'; export KINGBASE_PASSWORD='{pw_esc}';"
        restore_bin = extra.get("_kb_restore_bin") or "sys_restore"
        ksql_bin = extra.get("_kb_ksql_bin") or "ksql"
        actual = remote_pkg
        if remote_pkg.endswith(".gz"):
            actual = remote_pkg[:-3]
            pre = f"gunzip -c '{remote_pkg}' > '{actual}' && "
        else:
            pre = ""
        # 目标库不存在时自动创建（2026-11-13 170 真机实测：单库 dump 不含
        # CREATE DATABASE，恢复到异名库必报 database "xxx" does not exist）。
        # 维护库用 kingbase（KingbaseES V9R1 无 postgres 维护库）。
        safe_db = ""
        createdb = ""
        if target_db:
            safe_db = (str(target_db).replace('"', "").replace("'", "")
                       .replace(";", "").replace("`", "").strip())
            if safe_db:
                createdb = (
                    f"{env} {ksql_bin} -h {host} -p {port} -U {user} -d kingbase -tAc "
                    f"\"SELECT 1 FROM pg_database WHERE datname='{safe_db}'\" | grep -q 1 || "
                    f"{ksql_bin} -h {host} -p {port} -U {user} -d kingbase "
                    f"-c 'CREATE DATABASE \"{safe_db}\"' || true; ")
        if remote_pkg.endswith(".dump"):
            return (f"{createdb}{env} {pre}{restore_bin} -h {host} -p {port} -U {user} "
                    f"-d {shlex_quote(safe_db or 'kingbase')} '{actual}'")
        target = f"-d {shlex_quote(safe_db)}" if safe_db else ""
        return (f"{createdb}{env} {pre}{ksql_bin} -h {host} -p {port} -U {user} "
                f"{target} -f '{actual}'")

    elif db_type in ("opengauss", "panwei"):
        # openGauss/磐维单库跨主机恢复：sha256 认证不读 PGPASSWORD，全部命令 -W；
        # 目标库不存在时自动创建；gs_* 需 GAUSSHOME/lib（按解析出的绝对路径反推）
        host = "127.0.0.1"
        port = extra.get("source_port") or (12800 if db_type == "panwei" else 26000)
        user = extra.get("source_username") or ("omm" if db_type == "panwei" else "gaussadmin")
        pw = extra.get("source_password") or ""
        restore_bin = extra.get("_og_restore_bin") or "gs_restore"
        gsql_bin = extra.get("_og_gsql_bin") or "gsql"
        pre_env = (f"export GAUSSHOME=$(dirname $(dirname {restore_bin}));"
                   f"export LD_LIBRARY_PATH=$GAUSSHOME/lib:${{LD_LIBRARY_PATH:-}};")
        wflag = f"-W '{pw}'"
        actual = remote_pkg
        if remote_pkg.endswith(".gz"):
            actual = remote_pkg[:-3]
            pre = f"gunzip -c '{remote_pkg}' > '{actual}' && "
        else:
            pre = ""
        tdb = target_db or "postgres"
        # 目标库缺失自动创建（单库 dump 不含 CREATE DATABASE）
        createdb = (f"{gsql_bin} -h {host} -p {port} -U {user} {wflag} -d postgres -tAc "
                    f"\"SELECT 1 FROM pg_database WHERE datname='{tdb}'\" | grep -q 1 || "
                    f"{gsql_bin} -h {host} -p {port} -U {user} {wflag} -d postgres "
                    f"-c 'CREATE DATABASE \"{tdb}\"' || true; ")
        if remote_pkg.endswith(".dump"):
            return (f"{pre_env} {pre}{createdb}"
                    f"{restore_bin} -h {host} -p {port} -U {user} {wflag} "
                    f"-d '{tdb}' '{actual}'")
        target = f"-d '{tdb}'" if tdb else ""
        return (f"{pre_env} {pre}{createdb}"
                f"{gsql_bin} -h {host} -p {port} -U {user} {wflag} {target} -f '{actual}'")

    elif db_type == "redis":
        # Redis 跨主机恢复（2026-11-04 170/171 真机测试发现旧命令假成功修复）：
        # 旧命令的问题——①无密码实例注入 -a '$(echo)' 导致 CONFIG SET/SHUTDOWN
        # 全部认证失败，实例根本没重启但 rc=0；②dir 写死 /tmp；③新起 6379
        # 端口实例而非重启目标实例。
        # 新语义（对齐引擎通道的保真 conf 重启）：按目标端口定位实例 →
        # CONFIG GET 读 dir/dbfilename/appendonly/save → 生成最小保真 conf →
        # 停库→cat 替换 rdb（避免 cp -i 挂起）→重启→PING 必须返回 PONG。
        port = int(extra.get("source_port") or 6379)
        pw = extra.get("source_password") or ""
        auth = (" -a " + shlex_quote(pw)) if pw else ""
        pkg = shlex_quote(remote_pkg)
        return (
            "CLI=$(command -v redis-cli || ls /usr/local/redis/bin/redis-cli "
            "/opt/redis/bin/redis-cli 2>/dev/null | head -1); "
            "SRV=$(command -v redis-server || ls /usr/local/redis/bin/redis-server "
            "/opt/redis/bin/redis-server 2>/dev/null | head -1); "
            "[ -n \"$CLI\" ] || { echo '[ERROR] 目标主机未找到 redis-cli'; exit 127; }; "
            "[ -n \"$SRV\" ] || { echo '[ERROR] 目标主机未找到 redis-server'; exit 127; }; "
            f"PORT={port}; "
            f"CLI=\"$CLI -h 127.0.0.1 -p $PORT{auth}\"; "
            "DATA_DIR=$($CLI CONFIG GET dir 2>/dev/null | tail -1); "
            "DBFN=$($CLI CONFIG GET dbfilename 2>/dev/null | tail -1); "
            "AOF=$($CLI CONFIG GET appendonly 2>/dev/null | tail -1); "
            "SAVE=$($CLI CONFIG GET save 2>/dev/null | tail -1); "
            "[ -n \"$DATA_DIR\" ] || { echo '[ERROR] 无法读取实例数据目录"
            "（实例不可达或认证失败）'; exit 1; }; "
            # appendonly 恒写 no：实例开启 AOF 时 Redis 启动只加载 AOF，
            # 替换的 dump.rdb 会被忽略（2026-11-13 171 真机实测：恢复报成功
            # 但数据没变）。起来后再按原配置把 AOF 打开（重写当前数据集）。
            f"printf 'port {port}\\nbind 0.0.0.0\\ndir %s\\ndbfilename %s\\n"
            "appendonly no\\nsave %s\\ndaemonize yes\\n"
            f"pidfile /tmp/platform_redis_{port}.pid\\n"
            f"logfile /tmp/platform_redis_{port}.log\\n' "
            "\"$DATA_DIR\" \"${DBFN:-dump.rdb}\" \"${SAVE:-}\" "
            f"> $(dirname {pkg})/platform_redis_restart_{port}.conf; "
            + (f"printf 'requirepass %s\\n' {shlex_quote(pw)} >> $(dirname {pkg})/platform_redis_restart_{port}.conf; "
               if pw else "")
            + f"$CLI SHUTDOWN NOSAVE >/dev/null 2>&1; "
            f"sleep 2; "
            # AOF 在场时先挪开，避免重启只回放 AOF 让 rdb 替换形同无效
            "if [ -d \"$DATA_DIR/appendonlydir\" ]; then mv -f \"$DATA_DIR/appendonlydir\" "
            "\"$DATA_DIR/appendonlydir.bak_restore\" 2>/dev/null; fi; "
            "if [ -f \"$DATA_DIR/appendonly.aof\" ]; then mv -f \"$DATA_DIR/appendonly.aof\" "
            "\"$DATA_DIR/appendonly.aof.bak_restore\" 2>/dev/null; fi; "
            f"cat {pkg} > \"$DATA_DIR/${{DBFN:-dump.rdb}}\"; "
            "RC_CP=$?; "
            f"setsid \"$SRV\" $(dirname {pkg})/platform_redis_restart_{port}.conf >/dev/null 2>&1 & "
            "sleep 3; "
            "echo CP_RC=$RC_CP; "
            "if [ \"$AOF\" = \"yes\" ]; then $CLI CONFIG SET appendonly yes >/dev/null 2>&1; fi; "
            "PING_OUT=$($CLI PING 2>&1); echo \"$PING_OUT\"; "
            "echo \"$PING_OUT\" | grep -q PONG")

    elif db_type == "mongodb":
        host = "127.0.0.1"
        port = extra.get("source_port") or 27017
        target = f"--db {shlex_quote(str(target_db))}" if target_db else ""
        # 认证参数（2026-11-29 真实实例暴露）：此前命令完全不带凭据，
        # 开了认证的实例必报 "Authentication failed"（tools 默认用目标库认证，
        # 管理账号又通常建在 admin，因此还要显式 --authenticationDatabase）
        user = str(extra.get("source_username") or "")
        pw = str(extra.get("source_password") or "")
        auth = ""
        if user:
            auth += " --username %s" % shlex_quote(user)
        if pw:
            auth += " --password %s" % shlex_quote(pw)
        _auth_db = str(extra.get("authSource") or ("admin" if user else ""))
        if _auth_db:
            auth += " --authenticationDatabase %s" % shlex_quote(_auth_db)
        # 压缩标志按产物后缀判断：.zst 不能用 --gzip（否则 mongorestore 解不开）
        _gz = " --gzip" if str(remote_pkg).endswith(".gz") else ""
        return ("mongorestore --host %s --port %s %s%s%s --archive=%s"
                % (host, port, target, auth, _gz, remote_pkg))

    elif db_type == "file":
        # 未指定目标目录时不再默认落到 /tmp/restore（小磁盘机器根分区会被
        # 恢复出来的整棵树撑满），改为暂存目录旁的 restore 目录。
        target = target_db or (os.path.dirname(remote_pkg) or "/tmp") + "/restore"
        # 目录路径允许空格，统一 shlex.quote，避免 root shell 任意命令执行
        tq = shlex_quote(target)
        return f"mkdir -p {tq} && tar -xzf {shlex_quote(remote_pkg)} -C {tq} && echo '已解压到 '{tq}"

    elif db_type == "dameng":
        # DM 真实 dimp 恢复：动态解析 dimp（dmdba 用户 profile → 常见安装目录），
        # 找不到时如实报错（不伪造成功）。
        # SYSDBA 密码：优先 extra_options.dm_sysdba，其次复用任务连接密码
        dm_pwd = (extra.get("dm_sysdba") or extra.get("source_password")
                  or "Dameng123")
        # 密码含特殊字符（@ 等）时需双引号包裹，否则达梦连接串被截断
        if dm_pwd and not dm_pwd.isalnum():
            dm_pwd = '"{0}"'.format(dm_pwd)
        dm_port = extra.get("source_port") or 5236
        # 目标 schema 语义（2026-11-13 170 真机实测）：dimp 的 SCHEMAS= 是
        # 「从 dump 里挑源模式」的过滤器，用它当目标模式会把对象全过滤掉且
        # rc=0（假成功）。异名必须 REMAP_SCHEMA=源:目标，并预先建好目标模式。
        _tgt_schema = (target_db or "").strip().upper()
        _src_schema = ""
        _sc = extra.get("schemas")
        if isinstance(_sc, (list, tuple)) and _sc:
            _src_schema = str(_sc[0]).strip().upper()
        elif isinstance(_sc, str) and _sc:
            _src_schema = _sc.split(",")[0].strip().upper()
        if not _src_schema:
            _src_schema = str(extra.get("remap_source_schema")
                              or extra.get("schema") or extra.get("owner")
                              or extra.get("source_db") or "").strip().upper()
        dm_scope = ""
        if _tgt_schema:
            if _src_schema and _src_schema != _tgt_schema:
                dm_scope = f"REMAP_SCHEMA={_src_schema}:{_tgt_schema}"
            else:
                dm_scope = f"SCHEMAS={_tgt_schema}"
        dm_create = ""
        if _tgt_schema and dm_scope.startswith("REMAP_SCHEMA"):
            dm_create = (
                f"DISQL=$(dirname \"$DIMP\")/disql\n"
                f"if [ -x \"$DISQL\" ]; then\n"
                f"  \"$DISQL\" SYSDBA/'{dm_pwd}'@localhost:{dm_port} <<'AIDBM_DM' >/dev/null 2>&1\n"
                f'CREATE SCHEMA "{_tgt_schema}" AUTHORIZATION "SYSDBA";\n'
                f"EXIT;\n"
                f"AIDBM_DM\n"
                f"fi\n"
            )
        script = f"""#!/bin/bash
set -u
DIMP=$(su - {os_user} -c 'command -v dimp' 2>/dev/null | head -1)
if [ -z "$DIMP" ]; then
  DIMP=$(find /dm8/bin /opt/dmdbms/bin /home/dmdba/dmdbms/bin /opt/dm*/bin /dm*/bin -maxdepth 2 -name dimp -type f 2>/dev/null | head -1)
fi
if [ -z "$DIMP" ]; then
  echo "[ERROR] 目标主机未找到 dimp（{os_user} 用户 PATH 与常见安装目录均无）"
  exit 127
fi
echo "DIMP=$DIMP"
DM_FDIR=$(dirname '{remote_pkg}')
DM_FBASE=$(basename '{remote_pkg}')
{dm_create}"$DIMP" SYSDBA/'{dm_pwd}'@localhost:{dm_port} FILE="$DM_FBASE" DIRECTORY="$DM_FDIR" LOG="$DM_FDIR/dm_restore_{int(time.time())}.log" TABLE_EXISTS_ACTION=REPLACE {dm_scope}
exit $?
"""
        import base64
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        return f"echo {b64} | base64 -d | bash"

    else:
        raise RuntimeError(f"不支持的跨主机恢复类型: {db_type}")
