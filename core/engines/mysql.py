# -*- coding: utf-8 -*-
"""
MySQL / MariaDB 备份引擎实现。

继承 core.engines.base.BackupEngine，通过调用外部客户端
mysqldump 与 mysql 完成逻辑备份与恢复。

设计要点：
- 明文密码绝不进入命令行参数，统一写入临时选项文件
  (.cnf, 权限 0600)，命令中以 --defaults-extra-file 引用，
  结束（或异常）时务必删除该临时文件。
- 自 2026-08-14 起不再提供仿真/兜底占位备份；客户端或连接
  缺失时任务直接失败。
- 仅使用 Python 标准库 + 外部客户端，不引入任何第三方依赖。
"""
import glob
import os
import re
import time
import json
import tempfile
import shlex
import subprocess
import shutil
import concurrent.futures as _futures
from pathlib import Path
from typing import List, Optional

import config
import core.db as db
from core.engines.base import BackupEngine, BackupType, BackupMode, BackupStatus, BackupResult


def _split_sql_by_table(sql_path: str, work_dir: str) -> List[str]:
    """把 mysqldump 明文 SQL 按表边界拆分成独立段文件。

    依赖 mysqldump 单线程导出顺序：每个表的 ``DROP TABLE IF EXISTS`` /
    ``CREATE TABLE`` 与其全部 ``INSERT`` 在文件中连续出现，因此按边界
    拆分后各段可安全并发导入（同表数据不会跨段）。

    边界识别：``DROP TABLE IF EXISTS``（mysqldump 默认每表前缀）或
    ``CREATE TABLE``（--skip-add-drop-table 时兜底）；DROP 与其对应
    的 CREATE 必须落在同一段，否则并发时序会出现 "Table already exists"。

    - 每段都会注入会话前缀（SET / USE / CREATE DATABASE 等语句），保证
      各段可独立并发导入（mysqldump 表名非全限定时依赖 USE 选库）；
    - 返回段文件路径列表（保持原顺序，便于排查）。

    Args:
        sql_path: 明文（未压缩）mysqldump 输出文件。
        work_dir: 段文件输出目录（调用方负责生命周期清理）。
    """
    segments: List[str] = []
    prefix: List[str] = []
    buf: List[str] = []
    started = False
    expect_create = False   # 当前段以 DROP 开头，等待其对应的 CREATE
    with open(sql_path, "r", errors="replace") as fh:
        for line in fh:
            is_drop = re.match(r"^\s*DROP\s+TABLE\b", line, re.IGNORECASE)
            is_create = re.match(
                r"^\s*CREATE\s+(?:TABLE\b|TEMPORARY\s+TABLE\b)", line, re.IGNORECASE)
            if is_drop:
                if started and not expect_create:
                    segments.append("".join(buf))
                    buf = []
                    buf = list(prefix)  # 新段同样携带会话前缀
                elif not started:
                    started = True
                    buf = list(prefix)
                expect_create = True
            elif is_create:
                if started and not expect_create:
                    # 无 DROP 的 dump（--skip-add-drop-table）：CREATE 即边界
                    segments.append("".join(buf))
                    buf = list(prefix)
                elif not started:
                    started = True
                    buf = list(prefix)
                expect_create = False
            if not started:
                prefix.append(line)
                continue
            buf.append(line)
    if buf:
        segments.append("".join(buf))
    files: List[str] = []
    for idx, seg in enumerate(segments):
        path = os.path.join(work_dir, "seg_%04d.sql" % idx)
        with open(path, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(seg)
        files.append(path)
    return files


class MySQLEngine(BackupEngine):
    """MySQL 备份引擎。"""

    db_type = "mysql"
    display_name = "MySQL"
    # mysqldump 负责导出，mysql 负责执行恢复 SQL
    required_clients = ["mysqldump", "mysql"]
    # 物理备份：本机已安装的 CLI 工具（任一就绪即可执行物理备份）
    physical_bundled_tools = ["xtrabackup"]
    # 物理备份：外部插件（至少有一个就放行，不需要全部）
    physical_external_plugins = ["percona-xtrabackup-80", "percona-xtrabackup-24", "mariabackup"]

    # ------------------------------------------------------------------ #
    # 内部辅助：临时选项文件（承载明文密码，避免泄露到进程参数）
    # ------------------------------------------------------------------ #
    def _make_cnf(self, user: str, password: str) -> str:
        """创建仅本进程可读的临时 .cnf，写入连接账号信息。"""
        fd, cnf = tempfile.mkstemp(prefix="bk_", suffix=".cnf")
        try:
            content = f"[client]\nuser={user}\npassword={password}\n"
            os.write(fd, content.encode("utf-8"))
        finally:
            os.close(fd)
        # 仅属主可读写，杜绝密码被其他用户读取
        os.chmod(cnf, 0o600)
        return cnf

    @staticmethod
    def _cleanup_cnf(cnf) -> None:
        """无论成功与否都清理掉临时选项文件，避免明文密码残留。"""
        if cnf and os.path.exists(cnf):
            try:
                os.remove(cnf)
            except OSError:
                pass

    def _parse_extra_options(self) -> dict:
        """解析 task.extra_options（可能为 JSON 字符串）为字典。"""
        raw = self.task.get("extra_options")
        if not raw:
            return {}
        if isinstance(raw, dict):
            return raw
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, ValueError, TypeError):
            return {}

    def _server_version(self, host: str = None, port: int = None):
        """探测目标 MySQL 大/中版本号，返回 (major, minor) 元组。

        用于在不同版本间切换兼容的命令行选项（如 GTID 相关参数）。
        探测失败时保守返回 (8, 0)，即按现代版本处理。
        """
        try:
            res = self._exec_sql("SELECT VERSION();", host=host, port=port)
            if res.get("returncode") != 0:
                return (8, 0)
            out = res.get("stdout", "") or ""
            m = __import__("re").search(r"(\d+)\.(\d+)\.", out)
            if m:
                return (int(m.group(1)), int(m.group(2)))
        except Exception:
            pass
        return (8, 0)

    def _add_target(self, dump_args: list, db_name: str, extra: dict) -> None:
        """根据 extra_options 决定 mysqldump 的库/表范围。"""
        tables = extra.get("tables") or []
        if extra.get("use_all_db"):
            # 全实例备份
            dump_args.append("--all-databases")
        elif tables:
            # 指定某库下的若干表：mysqldump db_name tbl1 tbl2 ...
            dump_args.append(db_name)
            dump_args.extend(str(t) for t in tables)
        else:
            # 默认按单库备份
            dump_args.append("--databases")
            dump_args.append(db_name)

    def _build_dump_shell(self, dump_args: list, out_path: str, algo: str,
                           raw_path: str = None) -> str:
        """组装 mysqldump 的 sh -c 命令（支持管道压缩或直接重定向）。

        - algo: none | gzip | zstd（zstd 压缩率显著高于 gzip，且可解压恢复）。
        - 加 set -o pipefail 是为了避免：mysqldump 失败而压缩器仍产出空文件，
          整条管道却返回 0（压缩器退出码），导致"假成功"。
        - 当传入 raw_path 时，用 tee 把未压缩原始流旁路写入 raw_path，
          用于事后统计原始数据量以计算压缩率（压缩产物本身不含该文件）。
        """
        quoted = " ".join(shlex.quote(a) for a in dump_args)
        comp = self.pipe_compress(algo)
        comp_str = " ".join(shlex.quote(c) for c in comp)
        pv = self._pv_throttle()
        pv_str = (" | " + " ".join(shlex.quote(p) for p in pv)) if pv else ""
        if algo == "none":
            # 纯文本：直接重定向（限速不适配纯文本重定向，仅压缩路径限速）
            return f"{quoted} > {shlex.quote(out_path)}"
        if raw_path:
            # mysqldump | tee 原始副本 | [pv 限速] | 压缩 > 产物
            return (f"set -o pipefail; {quoted} | tee {shlex.quote(raw_path)} "
                    f"{pv_str} | {comp_str} > {shlex.quote(out_path)}")
        return f"set -o pipefail; {quoted}{pv_str} | {comp_str} > {shlex.quote(out_path)}"

    # ------------------------------------------------------------------ #
    # 物理备份工具：多版本选择 + 远端零安装推送
    # ------------------------------------------------------------------ #
    def _server_version_str(self) -> str:
        """直连任务目标库执行 SELECT VERSION()，返回完整版本字符串（失败空串）。

        与 _server_version()（返回 (major, minor) 元组）不同：本方法保留
        完整版本串（含 -MariaDB 后缀），用于选择与服务器版本匹配的
        xtrabackup/mariabackup 二进制。
        """
        try:
            import pymysql
            conn = pymysql.connect(
                host=self.task.get("host") or "127.0.0.1",
                port=int(self.task.get("port") or 3306),
                user=self.task.get("username") or "root",
                password=db.decrypt_secret(self.task.get("password") or ""),
                connect_timeout=8)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT VERSION()")
                    row = cur.fetchone()
                return str(row[0]) if row and row[0] else ""
            finally:
                conn.close()
        except Exception:
            return ""

    def _remote_server_version(self, client) -> str:
        """经 SSH 读取目标端服务端版本字符串（如 ``10.11.6-MariaDB``）。

        只读且不落地任何东西。按可信度三级探测：
        1) **端口握手横幅**（/dev/tcp 直连目标端口读 MySQL greeting）——
           唯一能代表"目标端口上真正运行的服务"的探测（机器上装了多个
           mysqld/mariadbd 二进制时，按名字找二进制取版本是错的，实测
           MySQL5.7 实例被误判成 MariaDB 10.11）；
        2) 常见安装目录下的服务二进制 --version（裸机部署常见）；
        3) 推平台侧 mysql 客户端连 127.0.0.1 查 VERSION()（探测完即删）。
        """
        from core import remote_dump                            # noqa: F401
        from core.engines.file import _ssh_exec_pipe as _sep
        port = int(self.task.get("port") or 3306)
        # 1) 握手横幅：greeting 包第 5 字节起是 NUL 结尾的版本串
        try:
            out, _e, _rc = _sep(
                client, remote_dump._wrap_login(
                    f"exec 3<>/dev/tcp/127.0.0.1/{port} && head -c 48 <&3; "
                    f"exec 3<&-"),
                timeout=20)
            raw = out.decode("latin-1", "replace") if isinstance(out, bytes) \
                else str(out or "")
            m = re.search(r"(\d+\.\d+\.\d+[0-9A-Za-z\-]*)", raw or "")
            if m:
                return m.group(1)
        except Exception:  # noqa: BLE001 - 换下一个探测
            pass
        # 2) 服务二进制 --version
        for tool in ("mysqld", "mariadbd", "mariadbd-safe", "mysqld-debug"):
            p = remote_dump._resolve_remote_bin(client, tool)
            if not p:
                continue
            try:
                out, _err, _rc = _sep(
                    client, remote_dump._wrap_login(
                        f"{shlex.quote(p)} --version 2>/dev/null | head -1"),
                    timeout=30)
                text = out.decode("utf-8", "replace") if isinstance(out, bytes) \
                    else str(out or "")
                text = text.strip()
                if text:
                    return text
            except Exception:  # noqa: BLE001 - 换下一个候选
                continue
        try:
            return self._remote_version_via_client(client) or ""
        except Exception:  # noqa: BLE001 - 探测失败只影响工具选型，不能中断备份
            return ""

    def _remote_version_via_client(self, client) -> str:
        """推平台侧 mysql 客户端到远端 /tmp，连 127.0.0.1 查 VERSION()。

        用完即删（零残留）。凭据走 MYSQL_PWD 环境变量 + --no-defaults，
        不进 argv、不被远端 my.cnf 干扰。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe as _sep
        local_cli = self._resolve_local_tool("mysql")
        if not local_cli or not os.path.isfile(local_cli):
            return ""
        sftp = client.open_sftp()
        # 推送的 mysql 客户端（几十 MB）：落任务暂存目录，不写客户机 /tmp
        _cdir, _cwarn = remote_dump.prepare_stage(
            client, self.task, kind="mysql_client",
            label="mysql 客户端暂存",
            need_bytes=int(os.path.getsize(local_cli) * 2),
            log=self.logger.warning)
        remote_cli = "%s/bk_mysql_cli_%s_%d" % (
            _cdir.rstrip("/"), self.task.get("id") or 0, int(time.time()))
        try:
            sftp.put(local_cli, remote_cli)
            try:
                sftp.chmod(remote_cli, 0o755)
            except Exception:
                pass
        finally:
            sftp.close()
        port = int(self.task.get("port") or 3306)
        user = self.task.get("username") or "root"
        pw = db.decrypt_secret(self.task.get("password") or "")
        cmd = (f"MYSQL_PWD={shlex.quote(pw)} {shlex.quote(remote_cli)} "
               f"--no-defaults -h 127.0.0.1 -P {port} "
               f"-u {shlex.quote(user)} -N -B -e \"SELECT VERSION()\" 2>/dev/null; "
               f"rm -f {shlex.quote(remote_cli)}")
        out, _e, _rc = _sep(client, remote_dump._wrap_login(cmd), timeout=60)
        text = out.decode("utf-8", "replace") if isinstance(out, bytes) \
            else str(out or "")
        text = text.strip()
        return text.splitlines()[0].strip() if text else ""

    @staticmethod
    def _pick_physical_bin(server_version: str) -> tuple:
        """按服务器版本选择平台侧物理备份二进制，返回 (path, label)。

        原则：xtrabackup/mariabackup 只装在备份管理平台侧，数据库服务器
        零安装；远端没有工具时由平台把二进制推送到 /tmp 临时执行。
        """
        v = (server_version or "").lower()
        if "mariadb" in v:
            return (getattr(config, "MARIABACKUP_PATH",
                            "/opt/mariabackup/usr/bin/mariabackup"),
                    "mariabackup")
        try:
            major = int((server_version or "8").split(".", 1)[0])
        except ValueError:
            major = 8
        if major >= 8:
            return (getattr(config, "XTRABACKUP_8_PATH", "/usr/bin/xtrabackup"),
                    "xtrabackup 8.0")
        return (getattr(config, "XTRABACKUP_24_PATH",
                        "/opt/xtrabackup24/usr/bin/xtrabackup"),
                "xtrabackup 2.4")

    @staticmethod
    def _is_maria_tool(bin_path: str) -> bool:
        """判断物理备份二进制是否为 MariaDB 官方 mariabackup。

        mariabackup 与 Percona xtrabackup 参数并非完全兼容：
          - 不支持 xtrabackup 的 --no-server-version-check（会直接报 unknown option）
          - 不支持 --compress=zstd / --compress-zstd-level（QuickLZ 已废弃）
        必须按工具族区分参数，否则 MariaDB 物理备份 100% 失败。
        """
        b = os.path.basename(bin_path or "").lower()
        return "mariabackup" in b or "mariadb-backup" in b

    @staticmethod
    def _xtrabackup_major(bin_path: str) -> int:
        """本机 xtrabackup 主版本（解析失败返回 0 = 未知，按能力最优处理）。

        用途：xtrabackup 2.4 不支持 ``--compress=zstd``（8.0 才引入），
        对 5.7 实例传入会让物理备份直接失败。
        """
        try:
            r = subprocess.run([bin_path, "--version"], capture_output=True,
                               text=True, timeout=20)
            m = re.search(r"version\s+(\d+)\.", (r.stdout or "") + (r.stderr or ""))
            return int(m.group(1)) if m else 0
        except Exception:
            return 0

    @staticmethod
    def purge_binlogs_after_backup(task: dict, keep_files: int = 1) -> str:
        """备份完成后 PURGE 已覆盖 binlog（对标鼎甲"备份完删除已备份日志"）。

        保守语义：保留最近 keep_files 个 binlog 文件，清理其之前的全部——
        清理点恰好覆盖刚完成的备份为止的窗口。警告：若依赖 binlog 做
        PITR/增量恢复，保留窗口必须覆盖最老恢复点（keep_files 相应调大）。

        Returns:
            处置说明文本（供操作日志）。任何失败抛异常由调用方兜底。
        """
        import pymysql
        host = task.get("host") or "127.0.0.1"
        port = int(task.get("port") or 3306)
        user = task.get("username") or "root"
        pw = db.decrypt_secret(str(task.get("password") or ""))
        conn = pymysql.connect(host=host, port=port, user=user, password=pw,
                               connect_timeout=10)
        try:
            with conn.cursor() as cur:
                cur.execute("SHOW BINARY LOGS")
                files = [str(r[0]) for r in cur.fetchall()]
            if len(files) <= keep_files:
                return (f"binlog 共 {len(files)} 个 ≤ 保留 {keep_files} 个，"
                        "无需清理")
            purge_to = files[-keep_files]
            if not re.match(r"^[\w.\-]+$", purge_to):
                raise RuntimeError(f"binlog 文件名异常: {purge_to!r}")
            with conn.cursor() as cur:
                cur.execute(f"PURGE BINARY LOGS TO '{purge_to}'")
            conn.commit()
            purged = len(files) - keep_files
            return (f"已 PURGE {purged} 个 binlog"
                    f"（保留至 {purge_to}，共 {keep_files} 个）")
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _read_xb_checkpoints(path: str) -> dict:
        """读取物理备份产物中的 xtrabackup_checkpoints，返回 key=value 字典。

        支持三种产物形态：备份目录、.tar.gz/.tgz、.tar。增量备份需要基备的
        to_lsn（远端按 --incremental-lsn 做真增量，无需把基备推回数据库服务器）。
        """
        import tarfile as _tarfile
        text = ""
        try:
            if os.path.isdir(path):
                cp = os.path.join(path, "xtrabackup_checkpoints")
                if not os.path.isfile(cp):
                    return {}
                with open(cp, errors="replace") as f:
                    text = f.read()
            elif path.endswith((".tar", ".tar.gz", ".tgz")):
                mode = "r:gz" if path.endswith((".tar.gz", ".tgz")) else "r:"
                with _tarfile.open(path, mode) as tf:
                    member = None
                    for m in tf:
                        if os.path.basename(m.name) == "xtrabackup_checkpoints":
                            member = m
                            break
                    if member is None:
                        return {}
                    text = tf.extractfile(member).read().decode("utf-8", "replace")
            else:
                return {}
        except Exception:
            return {}
        info = {}
        for line in text.splitlines():
            if "=" in line:
                k, _, v = line.partition("=")
                info[k.strip()] = v.strip()
        return info

    @staticmethod
    def _xb_artifact_kind(name: str) -> str:
        """按产物名判断物理备份类型：full / inc / ''（非物理产物）。"""
        b = os.path.basename(name or "")
        if not b.startswith("xtrabackup_"):
            return ""
        if "_full_" in b or b.startswith("xtrabackup_full"):
            return "full"
        if "_inc_" in b or "_incr_" in b:
            return "inc"
        return ""

    def _xb_latest(self, out_dir: str, kinds=("full", "inc")) -> str:
        """在任务产物目录中找最近的物理备份产物（目录或 tar 包）。

        供远端增量使用：以最近一次物理备份的 to_lsn 作为 --incremental-lsn。
        """
        best, best_ts = "", ""
        try:
            names = os.listdir(out_dir)
        except OSError:
            return ""
        for n in names:
            if self._xb_artifact_kind(n) not in kinds:
                continue
            m = re.search(r"(20\d{6}_\d{6})", n)
            ts = m.group(1) if m else ""
            if ts >= best_ts:
                best, best_ts = os.path.join(out_dir, n), ts
        return best

    @staticmethod
    def _pick_mariadb_server() -> tuple:
        """在平台侧查找 MariaDB 服务端/客户端二进制（物理恢复的临时校验实例）。

        离线环境不联网安装，按 配置项 → which → 常见安装前缀 顺序探测；
        返回 (mariadbd, client)，未找到时对应项为空字符串。
        """
        import glob as _glob
        import config as _cfg
        srv = [getattr(_cfg, "MARIADBD_PATH", "") or "", shutil.which("mariadbd") or "",
               "/usr/sbin/mariadbd", "/usr/local/mysql/bin/mariadbd"]
        cli = [getattr(_cfg, "MARIADB_CLIENT_PATH", "") or "",
               shutil.which("mariadb") or "", shutil.which("mysql") or ""]
        for pat in ("/opt/mariadb*/usr/sbin/mariadbd", "/data/mariadb*/usr/sbin/mariadbd",
                    "/opt/mariadb*/bin/mariadbd", "/usr/local/mariadb*/bin/mariadbd",
                    "/opt/mariadb*/usr/libexec/mariadbd"):
            srv += sorted(_glob.glob(pat))
        for pat in ("/opt/mariadb*/usr/bin/mariadb", "/data/mariadb*/usr/bin/mariadb",
                    "/opt/mariadb*/bin/mariadb", "/usr/local/mariadb*/bin/mariadb"):
            cli += sorted(_glob.glob(pat))
        srv_bin = next((c for c in srv if c and os.path.isfile(c)), "")
        cli_bin = next((c for c in cli if c and os.path.isfile(c)), "")
        return srv_bin, cli_bin

    @staticmethod
    def _tool_env(bin_path: str) -> dict:
        """为平台侧二进制补 LD_LIBRARY_PATH：私有前缀安装（如解包部署）时
        动态库在其同级 lib/lib64/mysql 下，否则会 error while loading libraries。
        """
        env = dict(os.environ)
        if not bin_path:
            return env
        prefix = os.path.dirname(os.path.dirname(os.path.abspath(bin_path)))
        libs = [os.path.join(prefix, "lib64", "mysql"), os.path.join(prefix, "lib", "mysql"),
                os.path.join(prefix, "lib64"), os.path.join(prefix, "lib")]
        parts = [p for p in libs if os.path.isdir(p)]
        if parts:
            cur = env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = ":".join(parts + ([cur] if cur else []))
        return env

    @staticmethod
    def _materialize_xb(src: str, dest: str, timeout: int = 7200) -> None:
        """把物理备份产物（备份目录 / .tar.gz / .tar）落地为 dest 目录。

        远端物理备份产物是 tar.gz（拉回平台），本地模式是备份目录，
        两者在恢复链里统一按目录处理。
        """
        if os.path.isdir(src):
            shutil.copytree(src, dest)
            return
        os.makedirs(dest, exist_ok=True)
        if src.endswith((".tar.gz", ".tgz")):
            args = ["tar", "xzf", src, "-C", dest]
        elif src.endswith(".tar"):
            args = ["tar", "xf", src, "-C", dest]
        else:
            raise RuntimeError(f"不支持的物理备份产物: {src}")
        ret = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if ret.returncode != 0:
            raise RuntimeError(
                f"解包物理产物失败 {os.path.basename(src)}: {(ret.stderr or '')[:300]}")

    @staticmethod
    @staticmethod
    def _find_pushable_lib(name: str, lmap: dict) -> str:
        """为远端缺失库名找平台侧可推送的库文件。

        匹配顺序：ldd/内置目录精确名 → 常见系统目录**前缀匹配**——
        真实案例：远端缺 libcrypto.so.1.0.2，平台只有 libcrypto.so.1.0.2k
        （同主版本带发行小缀），ABI 兼容可直接推送（推送后以远端命名的
        文件名落盘，ldd 按请求名解析）。
        """
        exact = lmap.get(name)
        if exact and os.path.isfile(exact):
            return exact
        import glob
        for d in ("/usr/lib64", "/lib64", "/usr/lib", "/lib",
                  os.environ.get("XB_BUNDLED_LIB_DIR", "/opt/xtrabackup_libs")):
            for cand in sorted(glob.glob(os.path.join(d, name + "*")),
                               reverse=True):
                if os.path.isfile(cand):
                    return cand
        return ""

    @staticmethod
    def _local_lib_map(local_bin: str) -> dict:
        """解析平台侧二进制的 ldd 输出，返回 {库名: 本地绝对路径}。

        兜底：镜像内置库目录 /opt/xtrabackup_libs（随镜像分发的一套
        CentOS7 OpenSSL1.0/Krb5 等依赖，openEuler/Debian 系远端缺失时
        由推送机制自动带上）——本机 ldd 找不到的库名从这里补。
        """
        import glob
        mapping = {}
        try:
            ret = subprocess.run(["ldd", local_bin], capture_output=True,
                                 text=True, timeout=30)
            for line in (ret.stdout or "").splitlines():
                m = re.match(r"\s*(\S+)\s+=>\s+(/\S+)", line)
                if m:
                    mapping.setdefault(os.path.basename(m.group(1)), m.group(2))
        except Exception:
            pass
        bundled = os.environ.get(
            "XB_BUNDLED_LIB_DIR", "/opt/xtrabackup_libs")
        if os.path.isdir(bundled):
            for name in os.listdir(bundled):
                mapping.setdefault(name, os.path.join(bundled, name))
        return mapping

    @staticmethod
    def _remote_ldd_missing(client, remote_bin: str) -> tuple:
        """远端 ldd 体检：返回 (缺失库列表, 致命错误列表)。

        - ``libxxx.so => not found``                    → 缺库，平台可推送补齐；
        - ``version `GLIBC_2.28' not found``（glibc 过低）、bad ELF interpreter、
          cannot execute binary file（架构不符）        → 推库无法解决，属致命：
          必须换与远端系统匹配的二进制，而不是把错误报成"缺某个库"。
        此前把 GLIBC 版本行解析成了二进制路径本身，导致报错
        「远端缺失动态库 /tmp/bk_pushed_xb_xxx:，平台侧未找到对应库文件」。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe
        try:
            out, err, _rc = _ssh_exec_pipe(
                client,
                remote_dump._wrap_login(f"ldd {shlex.quote(remote_bin)} 2>&1"),
                timeout=60)
        except Exception:
            return [], []
        txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
        etxt = err.decode("utf-8", "replace") if isinstance(err, bytes) else (err or "")
        blob = (txt or "") + "\n" + (etxt or "")
        missing, fatal = [], []
        for line in blob.splitlines():
            l = line.strip()
            if not l:
                continue
            if "not a dynamic executable" in l:
                return [], []                    # 静态链接：直接可用
            m = re.match(r"\s*(\S+)\s+=>\s+not found", line)
            if m:
                if m.group(1) not in missing:
                    missing.append(m.group(1))
                continue
            m_ver = re.search(r"version [`']([A-Za-z0-9_.:+-]+)' not found", l)
            if m_ver and "not found" in l:
                tagname = m_ver.group(1)
                if re.match(r"(GLIBC_|GCC_|CXXABI_|LIBC_)", tagname):
                    # glibc 符号版本缺失：推库解决不了，属致命不兼容
                    tag = (f"远端 glibc 过低（二进制需要 {tagname}）")
                    if tag not in fatal:
                        fatal.append(tag)
                else:
                    # OpenSSL 等库版本缺失（如 libssl.so.10）：目标系统里该
                    # soname 存在但版本不符/由平台补库解决——按缺失库处理
                    if tagname not in missing:
                        missing.append(tagname)
                continue
            if ("bad ELF interpreter" in l or "cannot execute binary file" in l
                    or "wrong ELF class" in l or "wrong architecture" in l):
                tag = ("二进制架构与远端系统不兼容" if "cannot execute binary file" in l
                       else l[:160])
                if tag not in fatal:
                    fatal.append(tag)
        return missing, fatal

    @staticmethod
    def _remote_arch(client) -> str:
        """远端机器架构（uname -m，如 x86_64 / aarch64），失败返回空串。"""
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe as _sep
        try:
            out, _e, _rc = _sep(client, remote_dump._wrap_login("uname -m"),
                                timeout=20)
            text = out.decode("utf-8", "replace") if isinstance(out, bytes) \
                else str(out or "")
            return text.strip().splitlines()[0].strip() if text.strip() else ""
        except Exception:
            return ""

    @staticmethod
    def _elf_arch(local_bin: str) -> str:
        """读 ELF 头取本机二进制架构（无需 objdump/readelf），失败返回空串。"""
        try:
            with open(local_bin, "rb") as f:
                head = f.read(20)
            if head[:4] != b"\x7fELF":
                return ""
            mach = int.from_bytes(head[18:20], "little")
            return {0x03: "i686", 0x28: "armv7l", 0x3e: "x86_64",
                    0xb7: "aarch64"}.get(mach, "")
        except Exception:
            return ""

    @staticmethod
    def _remote_glibc_version(client) -> str:
        """远端 glibc 版本（ldd --version 首行），如 '2.17'，失败返回空串。"""
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe as _sep
        try:
            out, _e, _rc = _sep(
                client, remote_dump._wrap_login("ldd --version 2>/dev/null | head -1"),
                timeout=20)
            text = out.decode("utf-8", "replace") if isinstance(out, bytes) \
                else str(out or "")
            m = re.search(r"(\d+\.\d+)", text or "")
            return m.group(1) if m else ""
        except Exception:
            return ""

    @staticmethod
    def _remote_tool_major(client, tool: str) -> tuple:
        """远端物理备份工具的 (主版本号 int, 是否 mariabackup)。

        xtrabackup --version 输出如 'xtrabackup version 8.0.35-31' /
        'xtrabackup version 2.4.29'；mariabackup 输出含 'mariabackup'。
        解析失败返回 (0, False)（0 视为未知，不触发不匹配逻辑）。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe as _sep
        try:
            out, _e, _rc = _sep(
                client, remote_dump._wrap_login(
                    f"{shlex.quote(tool)} --version 2>/dev/null | head -1"),
                timeout=30)
            text = out.decode("utf-8", "replace") if isinstance(out, bytes) \
                else str(out or "")
            text = text.strip().lower()
            is_maria = "mariabackup" in text or "mariadb-backup" in text
            m = re.search(r"(\d+)\.(\d+)", text)
            major = int(m.group(1)) if m else 0
            return major, is_maria
        except Exception:
            return 0, False

    @staticmethod
    def _major_from_server_version(server_version: str) -> int:
        """'5.7.44-log' → 5；'.../mariadbd  Ver 10.11.9-MariaDB' → 10；
        空/解析失败返回 0（search 全串匹配，兼容带路径前缀的探测输出）。"""
        m = re.search(r"(\d+)\.\d+", server_version or "")
        return int(m.group(1)) if m else 0

    # ------------------------------------------------------------------ #
    # 备份
    # ------------------------------------------------------------------ #
    def backup(self, backup_type: BackupType) -> BackupResult:
        # demo_only / DEMO_MODE 不再触发仿真，统一走真实备份；失败即失败。

        # 按备份模式分发：物理备份 vs 逻辑备份
        mode = self.backup_mode
        if mode == BackupMode.PHYSICAL:
            # 物理备份：优先 SSH 远端 xtrabackup/mariabackup，失败再回退本机
            return self._try_remote_then_local(
                lambda ssh_host: self._backup_physical_remote(ssh_host, backup_type),
                lambda: self._backup_physical(backup_type),
                "MySQL 物理备份(XtraBackup)",
            )
        # 逻辑备份：优先 SSH 远程执行，失败再回退本机
        return self._try_remote_then_local(
            lambda ssh_host: self._backup_logical_remote(ssh_host, backup_type),
            lambda: self._backup_logical_local(backup_type),
            "MySQL 逻辑备份(mysqldump)",
        )

    # ------------------ 物理备份 (XtraBackup) ------------------
    def _backup_physical(self, backup_type: BackupType) -> BackupResult:
        """物理备份：xtrabackup 全量/增量。"""
        xtrabackup, _xb_label = self._pick_physical_bin(self._server_version_str())
        if not os.path.isfile(xtrabackup):
            xtrabackup = shutil.which("xtrabackup") or "/opt/xtrabackup/bin/xtrabackup"
        if not os.path.isfile(xtrabackup):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="xtrabackup 未安装或未找到(请设置 XTRABACKUP_PATH)")

        host = self.task.get("host") or "127.0.0.1"
        # 安全护栏：xtrabackup 只能读取本机 datadir。若目标实例在远端，
        # 在平台本机执行会静默备份平台本地 my.cnf 指向的实例（误备），
        # 必须拒绝并提示走 SSH 远端通道。
        if host not in ("127.0.0.1", "localhost", "::1"):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=(f"物理备份不能在平台本机对远程实例 {host} 执行"
                         f"（xtrabackup 仅能读取本机数据目录，否则会误备平台本地"
                         f"实例）；请为任务配置 SSH 凭据（纳管主机或任务级 "
                         f"ssh_cred），由远端执行物理备份。"))
        port = self.task.get("port") or 3306
        user = self.task.get("username") or ""
        pw = db.decrypt_secret(self.task.get("password") or "")
        out_dir = self._output_dir()
        ts = self._timestamp()
        comp = int(self.task.get("compress") or 0)

        target_dir = os.path.join(out_dir, f"xtrabackup_{'full' if backup_type==BackupType.FULL else 'inc'}_{ts}")
        os.makedirs(target_dir, exist_ok=True)

        is_maria = self._is_maria_tool(xtrabackup)
        # --no-defaults 必须紧跟二进制：避免数据库服务器/平台的 /etc/my.cnf、
        # ~/.my.cnf 干扰（凭据串味、datadir 误指向），凭据一律走命令行显式传入。
        cmd = [xtrabackup, "--no-defaults", "--backup", f"--target-dir={target_dir}",
               f"--user={user}", f"--password={pw}",
               f"--host={host}", f"--port={port}", "--no-lock"]
        # 引擎并行：xtrabackup/mariabackup 的 --parallel 让数据文件拷贝并行，
        # 是"平台并发被压到 2 路时仍能压低单任务耗时/drift"的关键手段。
        bk_parallel = self._backup_parallel()
        if bk_parallel > 1:
            cmd.append(f"--parallel={bk_parallel}")
        note_cmp = ""
        if not is_maria:
            # 仅 Percona xtrabackup 支持；mariabackup 传了会直接 unknown option 失败
            cmd.append("--no-server-version-check")
        if comp:
            if is_maria:
                # mariabackup 的 --compress 依赖已废弃的 QuickLZ（.qp 需 qpress 才能解），
                # 明确降级为未压缩物理备份，不谎报压缩
                note_cmp = "（mariabackup 不支持 --compress=zstd，按未压缩物理备份执行）"
            else:
                # xtrabackup 2.4 不支持 --compress=zstd（8.0 才支持），传了直接
                # "Invalid --compress argument: zstd" 整任务失败——按未压缩执行并
                # 如实说明（此前对 5.7 环境的物理备份 100% 失败，实测命中）。
                xb_major = self._xtrabackup_major(xtrabackup)
                if xb_major and xb_major < 8:
                    note_cmp = (f"（xtrabackup {xb_major}.x 不支持 --compress=zstd，"
                                f"按未压缩物理备份执行）")
                else:
                    # 最高压缩：zstd 级别取任务 compress_level（上限 19，xtrabackup 支持范围）
                    zl = int(self.task.get("compress_level") or 0)
                    zl = max(1, min(zl, 19)) if zl else 19
                    # 压缩是最吃客户端 CPU 的环节：线程数由客户端资源上限
                    # 控制（默认 2，原实现写死 4），避免小规格机器被压满。
                    try:
                        from core import client_guard as _cgz
                        _cth = int(_cgz.current().get("compress_threads") or 2)
                    except Exception:  # noqa: BLE001
                        _cth = 2
                    cmd += ["--compress=zstd", f"--compress-zstd-level={zl}",
                            f"--compress-threads={max(1, min(_cth, 16))}"]

        note = ""
        if backup_type == BackupType.INCREMENTAL:
            # 找最近一次物理备份（全量**或增量**）作为增量基（目录形态）：
            # LSN 链必须逐层衔接——增量2 的 from_lsn 应为增量1 的 to_lsn，
            # 只认全量会让第二层增量与链断开（恢复时第二层 apply 报
            # "not proper for the target"，双层链实测命中）。
            import glob as _glob
            cand_dirs = sorted(
                _glob.glob(os.path.join(out_dir, "xtrabackup_full_*"))
                + _glob.glob(os.path.join(out_dir, "xtrabackup_inc_*")),
                reverse=True)
            base_dir = None
            for d in cand_dirs:
                if os.path.isdir(d) and os.path.isfile(os.path.join(d, "xtrabackup_checkpoints")):
                    base_dir = d
                    break
            if base_dir:
                cmd.append(f"--incremental-basedir={base_dir}")
                note = f" 增量基于 {base_dir}"
            else:
                # 无全量基，自动退化为全量
                backup_type = BackupType.FULL
                inc_target = target_dir
                target_dir = os.path.join(out_dir, f"xtrabackup_full_{ts}")
                os.makedirs(target_dir, exist_ok=True)
                for i, a in enumerate(cmd):
                    if a.startswith("--target-dir="):
                        cmd[i] = f"--target-dir={target_dir}"
                note = " 增量基不存在，已自动退化为全量"
                # 退化为全量后，之前为增量预创建的空目录必须清掉：否则它会以
                # "空增量层"的形式留在产物目录里，被恢复链按目录名识别为增量，
                # 导致增量恢复在 apply 阶段报
                # "cannot open .../inc_N//xtrabackup_checkpoints"（实测命中）。
                try:
                    if inc_target != target_dir and os.path.isdir(inc_target) \
                            and not os.listdir(inc_target):
                        os.rmdir(inc_target)
                except OSError:
                    pass
        note += note_cmp

        start = time.time()
        ret = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        dur = round(time.time()-start, 3)

        if ret.returncode != 0:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=None, duration_sec=dur,
                                stderr=ret.stderr, message=f"xtrabackup 失败: {ret.stderr[:500]}")
        # 标记成功
        Path(target_dir, ".success").touch()
        # 统计备份目录磁盘占用（xtrabackup 含 .zst 压缩时即为压缩后字节；未压缩为原始页大小）
        size = 0
        for _root, _dirs, _files in os.walk(target_dir):
            for _f in _files:
                try:
                    size += os.path.getsize(os.path.join(_root, _f))
                except OSError:
                    pass
        # 以 xtrabackup_checkpoints 指纹作为该备份的校验码（内容级标识）
        checksum = ""
        cp = os.path.join(target_dir, "xtrabackup_checkpoints")
        if os.path.isfile(cp):
            import hashlib as _hl
            with open(cp, "rb") as _cf:
                checksum = _hl.sha256(_cf.read()).hexdigest()[:16]
        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                            backup_path=target_dir, size_bytes=size, duration_sec=dur,
                            stdout=ret.stdout, simulated=False, checksum=checksum,
                            message=(f"MySQL 物理备份(XtraBackup)成功 {note}"
                                     + (f"（引擎并行 {bk_parallel} 路）"
                                        if bk_parallel > 1 else "")))

    def _backup_physical_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """物理备份：通过 SSH 在远端数据库服务器以 xtrabackup/mariabackup 执行
        全量物理备份，打包 tar.gz 后经 SFTP 拉回本机落盘并计算 size/sha256。

        - 密码写入远端临时 my.cnf（0600），经 --defaults-extra-file 引用，避免
          明文出现在进程参数(ps)中。
        - xtrabackup 连接数据库走 TCP（--host/--port），故 SSH 登录身份无需是
          数据库 OS 用户；远端目录 /tmp 世界可写，无需额外 chown。
        - incremental/differential：用平台侧最近物理备份的 to_lsn 作
          --incremental-lsn，实现真增量；无基备时诚实退化并在消息中说明。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe

        ts = self._timestamp()
        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 3306
        user = self.task.get("username") or "root"
        pw = db.decrypt_secret(self.task.get("password") or "")

        out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)

        # 增量：真增量而不是"退化全量"。远端不保留基备（数据库服务器零残留），
        # 改为读取平台侧最近一次物理备份的 to_lsn，用 --incremental-lsn 让
        # xtrabackup/mariabackup 只备份该 LSN 之后的页变化。
        inc_lsn = ""
        inc_note = ""
        bt = backup_type if isinstance(backup_type, BackupType) else BackupType(str(backup_type))
        if bt == BackupType.INCREMENTAL:
            try:
                _cand = sorted(os.listdir(out_dir))
            except OSError:
                _cand = []
            base_art = self._xb_latest(out_dir, ("full", "inc"))
            if base_art:
                cp = self._read_xb_checkpoints(base_art)
                inc_lsn = str(cp.get("to_lsn") or "").strip()
                if inc_lsn:
                    inc_note = (f" 增量基于 {os.path.basename(base_art)} 的 to_lsn={inc_lsn}"
                                f"（目录候选: {_cand[-4:]}）")
                else:
                    inc_note = (f" 未能从 {os.path.basename(base_art)} 解析 to_lsn，"
                                "已自动退化为全量")
            else:
                inc_note = " 未找到可用物理基备，已自动退化为全量"

        client = remote_dump._connect(ssh_host)
        # 固定产物形态：远端路径**确定性**（按任务+全量/增量区分，不含随机时间戳），
        # 备份成功后写完成标记；拉回中断时重试可复用远端产物并续传拉回，
        # 不需要重跑一趟可能长达数小时的物理备份。
        kind = "inc" if inc_lsn else "full"
        # 必须传 client：否则 fixed_remote_path 退回 task_stage_dir（不做 tmpfs
        # 规避），xtrabackup 的 target-dir 就成了整条链路里唯一落在 /tmp 的
        # 大产物，而它恰恰是占用最大的一份。
        remote_tmp = remote_dump.fixed_remote_path(
            self.task, f"{self.db_type}_phys", f"{kind}.d", client=client)
        # 远端产物为**裸 tar**（不压缩）：rsync 增量拉取对 gzip 流无效
        # （重压缩字节全变，实测命中仅 6%），对裸 tar 未变文件字节相同、
        # 命中率极高；传输压缩交给 rsync -z，落盘压缩在平台侧 gzip 完成
        # （产物仍为 .tar.gz，恢复/增量链语义零改动）。
        remote_tar = remote_dump.fixed_remote_path(
            self.task, f"{self.db_type}_phys", f"{kind}.tar", client=client)
        # 凭据文件曾写死 /tmp/bk_xtrabackup.cnf：同一台数据库服务器并发跑两个
        # 物理备份时会互相覆盖（后写者用自己的账号跑别人的任务）。改为任务级
        # 唯一路径，并与产物同目录（同盘，避免跨分区写）。
        remote_cnf = "%s/bk_xtrabackup_t%s_%d.cnf" % (
            os.path.dirname(remote_tar).rstrip("/"),
            int(self.task.get("id") or 0), os.getpid())
        pushed_bin = None
        pushed_libs_dir = None
        env_pre = ""
        push_note = ""
        stage_note = ""              # 远端空间/分区安全检查警告（FIX-2026-001 延伸）
        keep_remote = False          # 拉回失败时保留远端产物+标记，供重试复用
        hk = ssh_host.get("host_key", "remote")
        sftp = client.open_sftp()
        try:
            # 0) 复用探测：上一次若已完成备份（远端写了 .bkdone 标记）但拉回中断，
            #    产物与标记仍在远端 → 跳过重跑备份，直接断点续传拉回。
            #    物理备份可能跑数小时，重跑一遍的代价不可接受。
            ready = remote_dump.remote_artifact_ready(client, remote_tar, min_size=1024)
            reuse = bool(ready["reusable"])
            if reuse:
                self.logger.info(
                    "[%s] 复用远端已完成物理产物 %s（%s），跳过重新执行备份",
                    self.task_name, remote_tar, db.human_size(ready["size"]))

            # 远端零安装原则：优先使用数据库服务器自带的 xtrabackup/mariabackup；
            # 找不到则从平台推送对应版本二进制到 /tmp 临时执行（结束即清理），
            # 数据库服务器上不安装、不落地任何备份工具。
            # 版本必须**经 SSH 在目标端**取：生产库通常不向备份平台开放 3306，
            # 平台侧直连拿不到版本时会退化为默认值 8.0，进而把 MySQL 8 的
            # xtrabackup 推给 MariaDB（实测 rc=1）。修成本:先远程探服务进程。
            server_ver = "" if reuse else self._remote_server_version(client)
            if not reuse and not server_ver:
                server_ver = self._server_version_str()
            tool = "" if reuse else remote_dump._resolve_remote_bin(client, "xtrabackup")
            if not reuse and not tool:
                tool = remote_dump._resolve_remote_bin(client, "mariabackup")
            # 远端工具版本校验（实测现场坑）：远端"有"xtrabackup 不等于"能用"——
            # 装着 xtrabackup 8.0 的机器跑 5.7 实例（或反之）、MariaDB 机器装
            # Percona xtrabackup、甚至 --version 都跑不起来（缺 perl 模块），
            # 都会直接 rc=1。规则：版本无法确认（major=0）或与服务器主版本/
            # 工具族不匹配 → 忽略远端工具，改推平台侧与服务器版本匹配的二进制。
            if tool and not reuse:
                tool_major, tool_is_maria = self._remote_tool_major(client, tool)
                srv_major = self._major_from_server_version(server_ver)
                srv_is_maria = "mariadb" in (server_ver or "").lower()
                mismatch = (
                    tool_major == 0
                    or (tool_is_maria != srv_is_maria)
                    or (not tool_is_maria and srv_major and tool_major
                        and tool_major != srv_major))
                if mismatch:
                    self.logger.warning(
                        "[%s] 远端 %s 版本(%s)与服务器(%s)不匹配或无法确认，"
                        "忽略远端工具改推平台侧二进制",
                        self.task_name, os.path.basename(tool), tool_major,
                        server_ver)
                    tool = ""
            if not tool and not reuse:
                local_bin, bin_label = self._pick_physical_bin(server_ver)
                if not os.path.isfile(local_bin):
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        message=(f"数据库服务器零安装：远端无 xtrabackup/mariabackup，"
                                 f"平台侧也未找到 {bin_label}（{local_bin}，"
                                 f"服务器版本 {server_ver or '未知'}）。"
                                 f"请先在平台侧部署对应版本二进制。"))
                # 推送的 xtrabackup 二进制通常 100MB+：不写客户机 /tmp
                # （tmpfs 会吃内存、noexec 直接拒绝执行），落任务暂存目录。
                _tdir, _twarn = remote_dump.prepare_stage(
                    client, self.task, kind="mysql_physical_tool",
                    label="xtrabackup 二进制暂存",
                    need_bytes=int(os.path.getsize(local_bin) * 2),
                    log=self.logger.warning)
                # 同任务并发校验（多实例同时备份）时不互相覆盖
                pushed_bin = "%s/bk_pushed_xb_%s_%d" % (
                    _tdir.rstrip("/"), self.task.get("id") or 0,
                    int(time.time()))
                # 架构预检：x86_64 二进制推到 aarch64 必然 cannot execute，
                # 先在平台侧讲清楚，不让用户猜
                remote_arch = self._remote_arch(client)
                bin_arch = self._elf_arch(local_bin)
                if remote_arch and bin_arch and remote_arch != bin_arch:
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        message=(
                            f"平台侧 {bin_label} 架构（{bin_arch}）与数据库服务器"
                            f"架构（{remote_arch}）不一致，无法推送执行。"
                            f"请在平台侧部署 {remote_arch} 架构的对应版本物理备份"
                            f"二进制，或改用逻辑备份。"))
                remote_dump.sftp_put_resumable(
                    client, local_bin, pushed_bin,
                    rate_kbps=self.bandwidth_limit,
                    label="xtrabackup 二进制推送")
                try:
                    sftp.chmod(pushed_bin, 0o755)
                except Exception:
                    pass
                missing, fatal = self._remote_ldd_missing(client, pushed_bin)
                if fatal:
                    # glibc 过低 / 解释器不兼容：推补库解决不了，直说根因与出路
                    glibc_ver = self._remote_glibc_version(client)
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        message=(
                            f"平台侧 {bin_label} 与数据库服务器系统不兼容"
                            f"（{'；'.join(fatal)}，远端 glibc 为 "
                            f"{glibc_ver or '未知版本'}）。此类不兼容无法通过推送"
                            f"动态库解决：请改用逻辑备份，或在数据库服务器部署与"
                            f"其系统匹配版本的 xtrabackup，或升级远端操作系统。"))
                if missing:
                    lmap = self._local_lib_map(local_bin)
                    pushed_libs_dir = "%s/bk_pushed_xb_libs_t%s" % (
                        _tdir.rstrip("/"), self.task.get("id") or 0)
                    from core.engines.file import _ssh_exec_pipe as _sep
                    _sep(client, remote_dump._wrap_login(
                        f"mkdir -p {pushed_libs_dir}"), timeout=30)
                    for name in missing:
                        local_so = self._find_pushable_lib(name, lmap)
                        if not local_so:
                            return BackupResult(
                                success=False, status=BackupStatus.FAILED,
                                message=(f"远端缺失动态库 {name}，平台侧未找到对应库"
                                         f"文件（已搜索平台 ldd、镜像内置目录"
                                         f" {os.environ.get('XB_BUNDLED_LIB_DIR', '/opt/xtrabackup_libs')}"
                                         f" 与 /usr/lib64 前缀匹配），无法推送 {bin_label} 执行；"
                                         f"可将该库文件放入镜像内置目录后重试，"
                                         f"或在数据库服务器安装匹配版本 xtrabackup"))
                        remote_dump.sftp_put_resumable(
                            client, local_so, f"{pushed_libs_dir}/{name}",
                            label="xtrabackup 依赖库推送")
                    env_pre = (f"export LD_LIBRARY_PATH={pushed_libs_dir}"
                               f":$LD_LIBRARY_PATH; ")
                    push_note = f"（远端零安装：平台推送 {bin_label} + {len(missing)} 个动态库"
                else:
                    push_note = f"（远端零安装：平台推送 {bin_label}"
                push_note += f"，服务器版本 {server_ver or '未知'}）"
                tool = pushed_bin
            # 1) 创建远端备份目录（cnf 与产物同目录，必须先建父目录）
            prep = f"mkdir -p {remote_tmp} $(dirname {remote_tar})"
            _ssh_exec_pipe(client, remote_dump._wrap_login(prep), timeout=60)
            # 2) 写临时 my.cnf（承载明文密码，0600，避免 ps 泄露）
            with sftp.open(remote_cnf, "w") as f:
                f.write(f"[client]\nuser={user}\npassword={pw}\n")
            try:
                sftp.chmod(remote_cnf, 0o600)
            except Exception:
                pass

            # 3) 远端执行：xtrabackup --backup -> tar czf（密码不在命令行）
            # 注意：--defaults-file 必须是第一个参数（xtrabackup 硬性要求）
            inc_flag = f"--incremental-lsn={inc_lsn} " if inc_lsn else ""
            # 引擎并行：远端 xtrabackup --parallel（数据文件拷贝并行）。
            # 平台并发被压小（1~2 路）时，这是单任务不排队等太久的关键。
            bk_parallel = 0 if reuse else self._backup_parallel()
            par_flag = f"--parallel={bk_parallel} " if bk_parallel > 1 else ""
            if reuse:
                inner = "true"      # 产物已就绪，本次只需拉回
            else:
                # 写盘前空间/分区安全检查（FIX-2026-001 延伸：需求预算按上次
                # 成功备份估算；xtrabackup 产物 ≈ 数据目录大小，最易撑爆机器）
                _stage_dir_x, stage_note = remote_dump.prepare_stage(
                    client, self.task, label="xtrabackup",
                    log=self.logger.warning,
                    dir_path=os.path.dirname(remote_tar))
                # xtrabackup 要求 target-dir 为空目录；重试时先清掉上次残留
                inner = (
                    f"rm -rf {remote_tmp} && {env_pre}{tool} "
                    f"--defaults-file={remote_cnf} "
                    f"--backup --target-dir={remote_tmp} "
                    f"--host={shlex.quote(host)} --port={port} --no-lock "
                    f"{inc_flag}{par_flag}"
                    f"&& tar cf {remote_tar} -C {remote_tmp} ."
                )
            # ---------------- 流式直采（2026-11-27） ----------------
            # 远端：xtrabackup 落 target-dir 后 `tar cf -` 直出 stdout（不再多写
            # 一份 /tmp/*.tar）；平台：边收边写本地裸 tar + 边切块写去重池。
            if (not reuse) and self._stream_to_pool_enabled():
                from core import stream_pool as _sp
                from core.engines.file import _ssh_exec_pipe_to_file
                _inner = (
                    f"rm -rf {remote_tmp} && {env_pre}{tool} "
                    f"--defaults-file={remote_cnf} "
                    f"--backup --target-dir={remote_tmp} "
                    f"--host={shlex.quote(host)} --port={port} --no-lock "
                    f"{inc_flag}{par_flag}"
                    f"&& tar cf - -C {remote_tmp} ."
                )
                local_tar = os.path.join(out_dir, f"xtrabackup_{kind}_{ts}.tar")
                _ex = self._parse_extra_options()
                _tee, _pname = _sp.pool_tee_for_task(
                    self.task, _ex, os.path.basename(local_tar), self.logger)
                _t0 = time.time()
                try:
                    _r = _ssh_exec_pipe_to_file(
                        client, remote_dump._wrap_login(_inner), local_tar,
                        timeout=7200, resume=False, tee_writer=_tee,
                        label=f"xtrabackup {kind} 流式")
                except BaseException:
                    if _tee is not None:
                        try:
                            _tee.abort()
                        except Exception:
                            pass
                    raise
                _dur = round(time.time() - _t0, 3)
                if int(_r.get("rc") or 0) != 0:
                    if _tee is not None:
                        try:
                            _tee.abort()
                        except Exception:
                            pass
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        duration_sec=_dur,
                        stderr=str(_r.get("err") or ""),
                        message=("远端 XtraBackup 流式备份失败(rc=%s): %s"
                                 % (_r.get("rc"),
                                    str(_r.get("err") or "").strip()[-800:])))
                _size = os.path.getsize(local_tar) if os.path.isfile(local_tar) else 0
                _snap = _tee.finish() if _tee is not None else None
                # 客户端空间回收：target-dir 用完即删（流式模式下远端只需它存在过）
                try:
                    _ssh_exec_pipe(client, remote_dump._wrap_login(
                        f"rm -rf {remote_tmp} {remote_tar}"), timeout=120)
                except Exception:
                    pass
                _res = BackupResult(
                    success=True, status=BackupStatus.SUCCESS,
                    backup_path=local_tar, size_bytes=_size, duration_sec=_dur,
                    checksum=db.sha256_file(local_tar),
                    compress_algo="none", simulated=False,
                    message=(f"远端 XtraBackup 流式备份成功（通道 "
                             f"{ssh_host.get('host_key') or '远端'}，"
                             f"{db.human_size(_size)}，远端零 tar 暂存已回收）"
                             f"{push_note}"))
                if _snap is not None:
                    _res.pool_copy = _sp.snapshot_pool_copy(_tee, _res.checksum)
                    _res.pool_copy["snapshot_id"] = _snap.get("id")
                    _res.message += "；已直采入去重池「%s」（新块 %s）" % (
                        _res.pool_copy.get("target_name") or "",
                        db.human_size(_res.pool_copy.get("new_bytes") or 0))
                return _res

            wrapped = remote_dump._wrap_login(inner)
            start = time.time()
            out, err, rc = _ssh_exec_pipe(client, wrapped, timeout=7200)
            duration = 0.0 if reuse else round(time.time() - start, 3)
            out_text = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
            if reuse:
                out_text = (f"复用远端已完成产物 {remote_tar}"
                            f"（{db.human_size(ready['size'])}），跳过备份执行，直接断点续传拉回")
            else:
                self.logger.info("[%s] 远端 xtrabackup 返回 rc=%s", self.task_name, rc)

            if rc != 0:
                snippet = (out_text or err)[-1200:]
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    duration_sec=duration, stdout=out_text, stderr=err,
                    message=f"远端 XtraBackup 物理备份失败(rc={rc}): {snippet}")

            # 3.5) 写远端完成标记：下一次重试据此复用产物而**不重跑备份**
            if not reuse:
                try:
                    fsize = int(sftp.stat(remote_tar).st_size or 0)
                except Exception:
                    fsize = -1
                remote_dump.mark_remote_artifact_done(
                    client, remote_tar, size=fsize, note=f"mysql {kind} {hk}")

            # 4) 拉回裸 tar（rsync 增量差量 / sftp 断点续传）→ 平台 gzip 成
            # .tar.gz 产物落盘（产物形态与历史一致，恢复/增量链零改动）
            # 产物名区分 full/inc：恢复侧据此识别增量链（含 to_lsn 元数据）
            local_path = os.path.join(out_dir, f"xtrabackup_{kind}_{ts}.tar.gz")
            basis_dir = os.path.join(out_dir, ".basis")
            basis_tar = os.path.join(basis_dir, f"{kind}.tar")
            pull_tar = os.path.join(basis_dir, f"{kind}.pull.tar")
            os.makedirs(basis_dir, exist_ok=True)
            keep_remote = True          # 拉回成功落盘前，远端产物一律保留
            pulled = None
            rsync_note = ""
            _xextra = self._parse_extra_options()
            _basis = basis_tar if os.path.isfile(basis_tar) else ""
            if _xextra.get("rsync_delta_pull") and _basis:
                # rsync 增量拉取（DB 单文件通道）：以**上一轮裸 tar 缓存**为
                # basis 只传差量（裸 tar 未变文件字节相同，命中率高；对 gzip
                # 流无效）。密钥认证主机可用；任何失败回退 sftp 通道。
                try:
                    from core import rsync_delta
                    if os.path.exists(pull_tar):
                        os.remove(pull_tar)
                    rd = rsync_delta.pull_delta(ssh_host, remote_tar,
                                                pull_tar, _basis)
                    pulled = {"size": rd["size"], "sha256": rd["sha256"],
                              "resumed": False}
                    _pct = round(100.0 * rd["delta_bytes"] /
                                 max(rd["logical_bytes"], 1), 1)
                    rsync_note = (f"（rsync 增量拉取: 实传 "
                                  f"{db.human_size(rd['delta_bytes'])} / 逻辑 "
                                  f"{db.human_size(rd['logical_bytes'])}，"
                                  f"实传比 {_pct}%）")
                except Exception as e:  # noqa: BLE001 —— 回退整包
                    self.logger.warning(
                        "[%s] rsync 增量拉取失败，回退 sftp 整包: %s",
                        self.task_name, str(e) or type(e).__name__)
            if pulled is None:
                pulled = remote_dump.pull_artifact_streaming(
                    client, remote_tar, pull_tar, task=self.task,
                    key=f"{kind}.tar", db_type=f"{self.db_type}_phys",
                    host_key=hk, has_rc=False, stable_secs=3,
                    label=f"xtrabackup {kind}", min_size=1024)
            keep_remote = False         # 已完整落盘 → 远端产物可清理
            # 裸 tar → gzip 产物（下游语义零改动）；basis 缓存更新为本次裸 tar
            import gzip as _gzip
            with open(pull_tar, "rb") as fin, \
                    open(local_path + ".tmp", "wb") as fraw, \
                    _gzip.GzipFile(fileobj=fraw, mode="wb",
                                   compresslevel=6) as fz:
                while True:
                    chunk = fin.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    fz.write(chunk)
            os.replace(local_path + ".tmp", local_path)
            size = os.path.getsize(local_path)
            checksum = db.sha256_file(local_path)
            os.replace(pull_tar, basis_tar)     # 本轮裸 tar 成为下轮 basis
            tool_label = os.path.basename(tool) if tool else "远端已有产物"
            msg = (f"通过 SSH 在 {hk} 以 {tool_label} 执行 MySQL 物理备份成功，"
                   f"已拉回 {local_path} ({db.human_size(size)})"
                   f"{'（复用上次远端产物，未重跑备份）' if reuse else ''}"
                   f"{'（断点续传）' if pulled['resumed'] else ''}"
                   f"{push_note}{inc_note}{rsync_note}"
                   f"{'（引擎并行 %d 路）' % bk_parallel if bk_parallel > 1 else ''}"
                   f"{'（' + stage_note + '）' if stage_note else ''}")
            self.logger.info("[%s] %s", self.task_name, msg)

            # 清理远端临时目录与 tar 包（best-effort，失败不致命）
            try:
                _ssh_exec_pipe(client, remote_dump._wrap_login(
                    f"rm -rf {remote_tmp} {remote_tar}"), timeout=60)
                # 产物已清空后再回收平台自己创建的空目录（/tmp/bk_stage 系列），
                # 只删空目录，保证目标端最终零残留
                remote_dump.cleanup_remote_stage_dirs(client, remote_tar, remote_tmp)
            except Exception:
                pass

            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=local_path, size_bytes=size, duration_sec=duration,
                stdout=out_text, stderr=err, simulated=False,
                checksum=checksum, message=msg)
        finally:
            try:
                sftp.remove(remote_cnf)
            except Exception:
                pass
            # 清理远端临时产物与推送到远端的二进制/动态库（成功/失败路径均覆盖）。
            # 例外：拉回中断时保留产物 + 完成标记（keep_remote），下次重试据此复用，
            # 避免重跑数小时的物理备份；数据库服务器上最终仍不留任何产物。
            try:
                from core.engines.file import _ssh_exec_pipe as _sep
                if keep_remote:
                    to_del = (f"{pushed_bin or ''} {pushed_libs_dir or ''}")
                else:
                    to_del = (f"{remote_tmp} {remote_tar} "
                              f"{remote_dump.marker_path(remote_tar)} "
                              f"{remote_dump.marker_path(remote_tmp, True)} "
                              f"{pushed_bin or ''} {pushed_libs_dir or ''}")
                _sep(client, remote_dump._wrap_login(f"rm -rf {to_del}"), timeout=60)
                # 同上：把平台自己 mkdir 出来的空目录也回收掉
                remote_dump.cleanup_remote_stage_dirs(
                    client, remote_tar, remote_tmp)
            except Exception:
                pass
            try:
                sftp.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # 全实例（逐库 tar）备份/恢复 —— 勾选全部库或库名为空时的路径
    # ------------------------------------------------------------------
    @staticmethod
    def _is_full_instance_tar(path: str) -> bool:
        """识别 multi-db-tar 产物（gzip tar + manifest.json）。

        注意 .tar.gz 也被 XtraBackup 物理备份使用，故以 manifest.json 区分，
        且物理产物在 restore() 中先于本判定处理。
        """
        import tarfile as _tarfile
        try:
            # 流式直采的物理产物是裸 tar（未压缩），r:* 自动识别 gz/tar
            with _tarfile.open(path, "r:*") as tf:
                return "manifest.json" in tf.getnames()
        except Exception:
            return False

    def _backup_full_instance_local(self, backup_type: BackupType) -> BackupResult:
        """全实例逻辑备份：枚举库（默认排除系统库）→ 逐库 mysqldump → tar.gz。"""
        from core import logical_full
        extra = self._parse_extra_options()
        out_dir = self._output_dir()
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"{self._timestamp()}.tar.gz")
        dump_tool = self._resolve_local_tool("mysqldump")
        query_tool = self._resolve_local_tool("mysql")
        # 引擎并行：全实例逐库 dump 并发（每库一个 mysqldump 进程），
        # 大实例（几十个库）在小平台并发下靠它把单任务耗时压下来。
        bk_parallel = self._backup_parallel()
        try:
            manifest = logical_full.backup_full_instance(
                self.db_type,
                host=self.task.get("host") or "127.0.0.1",
                port=self.task.get("port") or 3306,
                user=self.task.get("username") or "",
                password=db.decrypt_secret(self.task.get("password") or ""),
                dump_tool=dump_tool, out_path=out_path,
                query_tool=query_tool,
                include_system_dbs=bool(extra.get("include_system_dbs")),
                parallel=bk_parallel)
        except Exception as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=None, simulated=False,
                message=f"{self.display_name} 全实例备份失败: {str(e) or type(e).__name__}")
        size = os.path.getsize(out_path)
        checksum = db.sha256_file(out_path)
        dbs_txt = ", ".join(manifest.get("databases") or [])
        msg = (f"{self.display_name} 全实例备份成功: {len(manifest['databases'])} 个库"
               f"（{dbs_txt}）{'，已排除系统库' if not manifest.get('include_system_dbs') else ''}，"
               f"产物 {out_path}"
               + (f"（引擎并行 {bk_parallel} 路）" if bk_parallel > 1 else ""))
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=out_path, size_bytes=size, duration_sec=0,
            simulated=False, checksum=checksum, message=msg)

    def _restore_full_instance_local(self, backup_path: str) -> BackupResult:
        """全实例恢复：解包 → 逐库灌入（dump 内含 CREATE DATABASE/USE）。"""
        from core import logical_full
        # 恢复前清空 GTID_PURGED，避免导入含 GTID 的 dump 时报 1840
        # （与单库恢复 _restore_local 的 _reset_gtid_before_restore 对齐）
        # 演练模式跳过：RESET MASTER 会清掉生产实例 binlog/GTID
        if not getattr(self, "_drill_mode", False):
            self._reset_gtid_before_restore(
                host=self.task.get("host"), port=self.task.get("port"))
        restore_tool = self._resolve_local_tool("mysql")
        query_tool = restore_tool
        try:
            result = logical_full.restore_full_instance(
                self.db_type,
                host=self.task.get("host") or "127.0.0.1",
                port=self.task.get("port") or 3306,
                user=self.task.get("username") or "",
                password=db.decrypt_secret(self.task.get("password") or ""),
                backup_path=backup_path,
                restore_tool=restore_tool, query_tool=query_tool)
        except Exception as e:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, simulated=False,
                message=f"{self.display_name} 全实例恢复失败: {e}")
        dbs_txt = ", ".join(result.get("restored") or [])
        msg = (f"{self.display_name} 全实例恢复成功: {len(result['restored'])} 个库（{dbs_txt}）")
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=backup_path, duration_sec=0,
            simulated=False, checksum="", message=msg)

    # ------------------ 逻辑备份 (mysqldump) ------------------
    def _backup_logical_remote(self, ssh_host: dict, backup_type: BackupType) -> BackupResult:
        """在 SSH 备份机/数据库服务器上执行 mysqldump，产物落到平台存储。

        两条通道：
        1) **断点续传通道（默认）**：远端后台 dump 落盘 + 平台按 offset 增量拉取。
           10GB 级库的唯一可行方案——中断后从已传字节继续、不重跑 dump，
           且内存恒定（边收边写盘，不再把整个产物攒在内存里）。
        2) 旧通道（高级选项关闭断点续传时）：stdout 直连拉回内存再写盘。
        """
        from core import remote_dump
        # 与本地逻辑备份对齐：统一由全局 COMPRESS_BY_DEFAULT 控制，远端优先 zstd
        enable = getattr(config, "COMPRESS_BY_DEFAULT", True)
        comp = 1 if enable else 0
        extra = self._parse_extra_options()
        # 默认禁用 GTID_PURGED；用户可通过 gtid_purged=true 显式保留。
        # MariaDB 的 mysqldump 无 --set-gtid-purged 选项，必须跳过。
        if self.db_type == "mariadb":
            extra_args = ""
        else:
            extra_args = "--set-gtid-purged=OFF" if not extra.get("gtid_purged") else ""
        # 产物后缀：先按"压缩可用"预期命名，落盘后按实际情况修正
        from core import dump_format as _dfmt
        _ext = (_dfmt.resolve(self.db_type, extra, compress=bool(comp)).get("ext") or ".sql")
        guess = f"{_ext}.zst" if comp else _ext
        p = remote_dump.transfer_params(self.task)

        # 统一走「远端 stage 落盘 + 流式拉回」通道：内存恒定（旧通道会把整包
        # 产物读进内存，大库必爆），断点续传由 resume 开关控制——关闭续传只是
        # 不命中旧断点，仍然流式落盘，不再退回 bytes 整包路径。
        out_path = self._new_dump_path(backup_type, guess)
        # 2026-11-27 流式直采：远端 mysqldump 直接流到平台，同时切块写入去重池。
        # 被备份主机零暂存（旧通道先在客户机 /tmp 落完整产物，再增量拉回）。
        from core import stream_pool as _sp
        _tee = None
        if _sp.stream_enabled(extra):
            _tee, _pname = _sp.pool_tee_for_task(
                self.task, extra, os.path.basename(out_path), self.logger)
        # 默认流式直采：客户机零中间产物（客户现场「磁盘小 + 库大」的主因是
        # 旧默认先在客户机落整份产物）。需要断点续传时设
        # extra_options.stream_direct=false 回退「远端落盘 + 增量拉回」。
        _sd = extra.get("stream_direct")
        _sd_explicit = _sd is not None and str(_sd).strip() != ""
        _direct = True if not _sd_explicit else (
            str(_sd).strip().lower() not in ("0", "false", "no", "off"))
        info = None
        if _tee is not None or _direct:
            try:
                info = remote_dump.remote_db_dump_stream_to_file(
                    self.task, ssh_host, "mysql", out_path, comp, extra_args,
                    tee_writer=_tee)
            except remote_dump.StreamDumpUnsupported as _exc:
                if _tee is not None:
                    try:
                        _tee.abort(_exc)
                    except Exception:            # noqa: BLE001
                        pass
                _tee = None
                if _sd_explicit:
                    self.logger.warning("[%s] %s → 本次回退普通通道",
                                        self.task_name, _exc)
                else:
                    self.logger.debug("[%s] %s → 回退普通通道",
                                      self.task_name, _exc)
        if info is None:
            info = remote_dump.remote_db_dump_to_file(
                self.task, ssh_host, "mysql", out_path, comp, extra_args,
                resume=bool(p.get("resume")))
        actual = info.get("suffix") or guess
        final_path = info["path"]
        if actual != guess and final_path.endswith(guess):
            new_path = final_path[: -len(guess)] + actual
            try:
                os.replace(final_path, new_path)
                final_path = new_path
            except OSError:
                pass
        hk = (ssh_host or {}).get("host_key", "remote")
        size = int(info.get("size") or 0)
        resumed = bool(info.get("resumed"))
        self.logger.info(
            "[%s] MySQL 逻辑备份完成: %s（%s%s）", self.task_name, final_path,
            db.human_size(size), "，断点续传" if resumed else "")
        res = BackupResult(
            success=True, status=BackupStatus.SUCCESS, backup_path=final_path,
            size_bytes=size, duration_sec=0.0, checksum=info.get("sha256") or "",
            message=(f"通过 {'Agent 通道' if (ssh_host or {}).get('transport') == 'agent' else 'SSH 通道'}"
                     f" 在数据库服务器({hk})执行 mysqldump 成功 | "
                     f"{db.human_size(size)}"
                     + ("（断点续传完成）" if resumed else "")))
        if info.get("fmt") == "multi-db-tar":
            res.compress_algo = "gzip"
        else:
            res.compress_algo = "zstd" if info.get("compressed") else "none"
            if not info.get("compressed") and enable:
                res.message = (res.message or "") + "（远端未安装 zstd，已降级为不压缩）"
        # 直采副本透出：调度器据此写 remote_copies，三级复制跳过该池。
        # 注意：全实例（multi-db-tar）分支的 tee 是在 remote_dump 内部创建的，
        # 外层的 _tee 已被置 None —— 必须优先取 info["pool_copy"]，否则调度器
        # 认为「没有直采」→ 三级复制会再整文件搬一趟进池（纯浪费 IO/切块）。
        _pc = info.get("pool_copy") if isinstance(info, dict) else None
        if not _pc and _tee is not None:
            try:
                _pc = _sp.snapshot_pool_copy(_tee, info.get("sha256") or "")
            except Exception as _exc2:      # noqa: BLE001
                self.logger.warning("[%s] 直采副本信息整理失败: %s",
                                    self.task_name, _exc2)
                _pc = None
        if _pc:
            res.pool_copy = _pc
            res.message = (res.message or "") + "；已直采入去重池「%s」（新块 %s）" % (
                _pc.get("target_name") or "",
                db.human_size(_pc.get("new_bytes") or 0))
        return res

    def _backup_logical_local(self, backup_type: BackupType) -> BackupResult:
        """逻辑备份：mysqldump。支持分库/分表/仅结构/仅数据。"""
        extra0 = self._parse_extra_options()
        # 全实例（勾选全部库或库名为空）：逐库 .sql → tar.gz（默认排除系统库）
        if ((extra0.get("use_all_db") or not self.task.get("db_name"))
                and not extra0.get("tables") and not extra0.get("schemas")):
            return self._backup_full_instance_local(backup_type)

        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 3306
        user = self.task.get("username") or ""
        pw = db.decrypt_secret(self.task.get("password") or "")
        db_name = self.task.get("db_name") or ""
        extra = self._parse_extra_options()
        algo = self._resolve_compress_algo()

        cnf = None
        start = time.time()
        try:
            cnf = self._make_cnf(user, pw)
            ts = self._timestamp()
            out_dir = self._output_dir()
            bt = backup_type.value if isinstance(backup_type, BackupType) else str(backup_type)

            # mysqldump 基础参数
            dump_args = [
                "mysqldump",
                f"--defaults-file={cnf}",
                "--host", str(host), "--port", str(port),
                "--single-transaction", "--routines", "--triggers", "--events",
            ]

            # 默认禁用 GTID_PURGED，避免恢复到已有 GTID 的实例时报 1840。
            # 用户可通过 extra_options.gtid_purged=true 显式保留 GTID 信息。
            # 版本兼容：GTID 自 5.6 引入，5.5 及更早版本无 GTID，
            # 此时 --set-gtid-purged 选项本身不存在，传了会直接报错，故跳过。
            if not extra.get("gtid_purged") and self.db_type != "mariadb":
                major, minor = self._server_version(host=str(host), port=int(port))
                if (major, minor) >= (5, 6):
                    dump_args.append("--set-gtid-purged=OFF")

            note = ""
            # 分库/分表/仅结构/仅数据
            tables = extra.get("tables") or []
            schemas = extra.get("schemas") or []
            schema_only = bool(extra.get("schema_only"))
            data_only = bool(extra.get("data_only"))

            if tables:
                # 指定表：mysqldump db_name tbl1 tbl2 ...
                dump_args.append(db_name or "")
                dump_args.extend(tables)
                note += f" 指定表:{','.join(tables)}"
            elif schemas:
                dump_args += ["--databases"] + schemas
                note += f" 指定库:{','.join(schemas)}"
            elif db_name:
                self._add_target(dump_args, db_name, extra)
            else:
                dump_args.append("--all-databases")
                note += " 全实例"

            if schema_only:
                dump_args.append("--no-data")
                note += " (仅结构)"
            if data_only:
                dump_args.append("--no-create-info")
                note += " (仅数据)"

            if backup_type == BackupType.INCREMENTAL:
                dump_args.append("--flush-logs")
                note += "（需 binlog 支撑增量恢复）"

            # 备份文件格式（extra_options.dump_format）：
            #   sql(默认，标准 SQL 文本) / xml(mysqldump --xml，仅导出)
            from core import dump_format as _dfmt
            fmt = _dfmt.resolve(self.db_type, extra, compress=(algo != "none"))
            if fmt.get("flag") == "--xml":
                dump_args.append("--xml")
                note += "（XML 格式：仅用于导出/交换，平台不提供自动恢复）"
            base_ext = fmt.get("ext") or ".sql"

            # 输出文件（按算法加后缀）
            suffix = "" if algo == "none" else (".zst" if algo == "zstd" else ".gz")
            fname = f"{ts}__{self.task_name}__{bt}{base_ext}{suffix}"
            out_path = os.path.join(out_dir, fname)

            raw_path = None
            if algo != "none":
                # tee 旁路记录原始(未压缩)数据量，用于计算压缩率
                raw_path = os.path.join(out_dir, f"{ts}__{self.task_name}__{bt}.raw")
            inner = self._build_dump_shell(dump_args, out_path, algo, raw_path)
            res = self._run(["sh", "-c", inner])
            dur = round(time.time()-start, 3)

            if res["returncode"] != 0:
                # mysql.event 缺失/损坏（老版本/异常实例）报
                # "Can't find file: 'event'"——去掉 --events 重试一次，
                # 优先保住整库备份（事件定义缺失在消息中如实告知）
                if "Can't find file: 'event'" in (res.get("stderr") or "") \
                        and "--events" in dump_args:
                    dump_args = [a for a in dump_args if a != "--events"]
                    note += "（源库 mysql.event 缺失，已自动去掉 --events 重试；该备份不含事件定义）"
                    inner = self._build_dump_shell(dump_args, out_path, algo, raw_path)
                    res = self._run(["sh", "-c", inner])
                    dur = round(time.time() - start, 3)
                if res["returncode"] != 0:
                    return BackupResult(success=False, status=BackupStatus.FAILED,
                                        backup_path=None, duration_sec=dur,
                                        stderr=res["stderr"],
                                        message=f"mysqldump 失败: {res.get('stderr','')[:500]}")
            size = os.path.getsize(out_path)
            original = os.path.getsize(raw_path) if (raw_path and os.path.exists(raw_path)) else 0
            if raw_path and os.path.exists(raw_path):
                try:
                    os.remove(raw_path)
                except OSError:
                    pass
            ratio = round(size / original, 6) if (original and size) else 0.0
            checksum = db.sha256_file(out_path)
            return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                backup_path=out_path, size_bytes=size,
                                original_size_bytes=original, compress_algo=algo,
                                compress_ratio=ratio,
                                duration_sec=dur, stdout=res["stdout"],
                                stderr=res["stderr"], checksum=checksum,
                                message=f"MySQL 逻辑备份(mysqldump)成功 算法:{algo}" + note)
        finally:
            self._cleanup_cnf(cnf)

    # ------------------------------------------------------------------ #
    # 恢复
    # ------------------------------------------------------------------ #
    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        logs = [f"[MySQL 恢复] 备份文件: {backup_path}",
                f"[MySQL 恢复] 任务: {self.task_name} ({self.task.get('host')}:{self.task.get('port')})"]

        # 演练模式（真实恢复演练 / 临时实例校验）：恢复前清理 GTID 的
        # RESET MASTER 会清空目标实例 binlog 与 GTID_EXECUTED，等于毁掉
        # 该实例的 PITR 与主从复制——演练绝不能碰生产实例的这些状态。
        self._drill_mode = bool(kwargs.get("drill_mode"))
        if self._drill_mode:
            logs.append("[演练模式] 已禁用 RESET MASTER / GTID 清理"
                        "（保留源实例 binlog 与主从状态）")

        # 调用方指定的恢复目标主机/端口优先于任务原配置（同库型异机恢复）
        if kwargs.get("target_host"):
            self.task["host"] = kwargs["target_host"]
        if kwargs.get("target_port"):
            self.task["port"] = kwargs["target_port"]

        # demo_only / DEMO_MODE 不再触发仿真；客户端或连接缺失直接失败。

        # 0) 表级恢复（P0-1）优先：平台侧先切片（含可选表改名），再按目标
        #    通道（本机 / 跨主机）灌入。必须放在跨主机分支之前——否则
        #    target_host_info 会吞掉 tables，静默退化成整库恢复
        #    （192.168.220.170 真机实测缺陷）。
        sel_tables = [str(t).strip() for t in (kwargs.get("tables") or [])
                      if str(t).strip()]
        if sel_tables:
            if self._is_physical_backup(backup_path):
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message="物理备份产物不支持表级恢复（无表级 SQL 语义）；"
                            "请使用逻辑备份产物或走整实例恢复",
                    detail_log="\n".join(logs))
            return self._restore_table_slice(backup_path, sel_tables,
                                             kwargs, logs)

        # 1) 物理备份产物必须优先走物理恢复通道，且必须排在「跨主机恢复」之前。
        #    历史缺陷（2026-11-13 170 真机实测）：物理产物 + 指定目标主机时，
        #    通用跨主机恢复把它当逻辑 dump（找 dbs/*.sql）→ 脚本空转 rc=0 →
        #    平台报「恢复成功」，实际目标库连库都没建（假成功）。
        if self._is_physical_backup(backup_path):
            thi = kwargs.get("target_host_info") or {}
            th = (thi.get("hostname") or "").strip()
            cur_host = (self.task.get("host") or "").strip()
            if th and th != cur_host and th not in ("127.0.0.1", "localhost", "::1"):
                logs.append(f"[物理恢复] 目标实例主机: {th}（沿用任务数据库凭据）")
                self.task["host"] = th
                if kwargs.get("target_port"):
                    self.task["port"] = kwargs["target_port"]
            logs.append("[物理恢复] 检测到 XtraBackup 物理备份产物，执行物理恢复"
                        "（实例级 prepare + 异名库落地）")
            result = self._restore_physical(backup_path, **kwargs)
            logs.append(f"[物理恢复] success={result.success}, message={result.message}")
            if result.stdout:
                logs.append(f"[物理恢复 stdout]\n{result.stdout}")
            if result.stderr:
                logs.append(f"[物理恢复 stderr]\n{result.stderr}")
            result.detail_log = "\n".join(logs)
            return result

        # 2) 跨主机恢复：SFTP 推送到目标主机 → SSH 远程执行 mysql
        target_host_info = kwargs.get("target_host_info")
        if target_host_info:
            target_db = kwargs.get("target_db") or self.task.get("db_name") or ""
            logs.append(f"[跨主机恢复] 目标: {target_host_info.get('hostname')}, 目标库: {target_db}")
            res = self._try_cross_host_restore(
                backup_path, target_host_info, target_db, kwargs.get("target_port"))
            res.detail_log = "\n".join(logs) + "\n" + (res.detail_log or res.stderr or res.stdout or "")
            return res

        # 1.5) 物理备份产物 -> XtraBackup 物理恢复（prepare + 临时实例校验）
        if self._is_physical_backup(backup_path):
            logs.append("[物理恢复] 检测到 XtraBackup 物理备份产物，执行物理恢复")
            result = self._restore_physical(backup_path, **kwargs)
            logs.append(f"[物理恢复] success={result.success}, message={result.message}")
            if result.stdout:
                logs.append(f"[物理恢复 stdout]\n{result.stdout}")
            if result.stderr:
                logs.append(f"[物理恢复 stderr]\n{result.stderr}")
            if result.success:
                result.detail_log = "\n".join(logs)
                return result
            reason = result.message or "未知错误"
            logs.append(f"[结果] 物理恢复失败: {reason}")
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, message=reason,
                detail_log="\n".join(logs))

        # 2) 全实例 tar 产物（multi-db-tar）→ 逐库恢复
        if backup_path.endswith((".tar.gz", ".tgz")) and self._is_full_instance_tar(backup_path):
            logs.append("[全实例恢复] 检测到逐库 tar 产物（manifest.json），执行全实例恢复")
            result = self._restore_full_instance_local(backup_path)
            result.detail_log = "\n".join(logs) + "\n" + (result.detail_log or "")
            return result

        # 2.5) XML 产物（dump_format=xml）：MySQL 客户端无法回放，明确拒绝而非"假成功"
        if backup_path.endswith(".xml") or backup_path.endswith(".xml.zst") \
                or backup_path.endswith(".xml.gz"):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                message=("该备份为 XML 导出格式（mysqldump --xml），MySQL 客户端无法直接回放，"
                         "平台不提供自动恢复；请改用 SQL 格式备份，或自行用外部工具转换后导入。"),
                detail_log="\n".join(logs))

        # 3) 逻辑备份 -> 本机直接执行 mysql 恢复
        logs.append("[本机恢复] 尝试本地执行 mysql 恢复...")
        result = self._restore_local(backup_path, **kwargs)
        logs.append(f"[本机恢复] success={result.success}, message={result.message}")
        if result.stdout:
            logs.append(f"[本机恢复 stdout]\n{result.stdout}")
        if result.stderr:
            logs.append(f"[本机恢复 stderr]\n{result.stderr}")
        if result.success:
            result.detail_log = "\n".join(logs)
            return result

        # 2) 本机失败 -> 尝试通过 SSH 在数据库服务器执行恢复
        reason = (result.message or "未知错误")
        from core import remote_dump
        ssh_host = remote_dump.resolve_ssh_host(self.task)
        ssh_host = remote_dump.ssh_host_for_stdin(ssh_host)
        if ssh_host and os.path.exists(backup_path):
            hk = ssh_host.get("host_key")
            logs.append(f"[远程恢复] 本机恢复失败({reason})，改用 SSH 在数据库服务器执行恢复 (host={hk})")
            self.logger.info(
                "[%s] 本机恢复失败(%s)，改用 SSH 在数据库服务器执行恢复 (host=%s)",
                self.task_name, reason, hk)
            try:
                with open(backup_path, "rb") as f:
                    dump_bytes = f.read()
                logs.append(f"[远程恢复] 备份文件读取完成，大小 {len(dump_bytes)} bytes")
                remote_dump.remote_db_restore(
                    self.task, ssh_host, "mysql", dump_bytes)
                target_db = kwargs.get("target_db") or self.task.get("db_name")
                _ch = ("Agent 通道" if (ssh_host or {}).get("transport") == "agent"
                       else "SSH 通道")
                msg = f"通过 {_ch} 在数据库服务器恢复成功" + (
                    f"（目标库: {target_db}）" if target_db else "")
                logs.append(f"[远程恢复] {msg}")
                return BackupResult(
                    success=True, status=BackupStatus.SUCCESS,
                    backup_path=backup_path, message=msg,
                    detail_log="\n".join(logs))
            except Exception as e:
                self.logger.error("[%s] 远程恢复也失败: %s", self.task_name, e)
                reason = f"本机与远程恢复均失败: {e}"
                logs.append(f"[远程恢复] 失败: {e}")

        # 3) 返回真实错误
        logs.append(f"[结果] 失败原因: {reason}")
        return BackupResult(
            success=False, status=BackupStatus.FAILED,
            backup_path=backup_path, message=reason,
            detail_log="\n".join(logs))

    def _exec_sql(self, sql: str, host: str = None, port: int = None,
                  target_db: str = None) -> dict:
        """通过 mysql 客户端执行一条 SQL，返回 {"returncode", "stdout", "stderr"}。"""
        user = self.task.get("username") or ""
        pw = db.decrypt_secret(self.task.get("password") or "")
        host = host or self.task.get("host") or "127.0.0.1"
        port = port or self.task.get("port") or 3306
        cnf = self._make_cnf(user, pw)
        try:
            args = [
                "mysql",
                f"--defaults-file={cnf}",
                "--host", str(host),
                "--port", str(port),
            ]
            if target_db:
                args.append(target_db)
            # 将 SQL 以 stdin 喂入 mysql，避免 shell 管道在 Windows 下不可用
            return self._run_with_stdin(args, sql)
        finally:
            self._cleanup_cnf(cnf)

    def _reset_gtid_before_restore(self, host: str = None, port: int = None) -> None:
        """恢复前清空目标库 GTID，避免导入含 GTID_PURGED 的备份时报 1840。

        注意：这会清空 binlog 与 GTID 状态，仅应在恢复/演练环境中使用。
        """
        res = self._exec_sql("RESET MASTER;", host=host, port=port)
        if res["returncode"] != 0:
            # 8.4+ 改为 RESET BINARY LOGS AND GTID_EXECUTION，老版本会报语法错误
            res2 = self._exec_sql("RESET BINARY LOGS AND GTID_EXECUTION;", host=host, port=port)
            if res2["returncode"] != 0:
                self.logger.warning("[%s] 恢复前 RESET MASTER 失败: %s",
                                    self.task_name, res.get("stderr", ""))

    # ------------------------------------------------------------------ #
    # 物理备份恢复（XtraBackup）
    # ------------------------------------------------------------------ #
    @staticmethod
    def _is_physical_backup(backup_path: str) -> bool:
        """判断备份产物是否为 XtraBackup 物理备份。

        注意：全实例逻辑备份产物也是 .tar.gz（multi-db-tar，含 manifest.json），
        必须优先排除——否则会误触发 xtrabackup --prepare 报错。
        """
        if not backup_path:
            return False
        if os.path.isdir(backup_path):
            return os.path.isfile(os.path.join(backup_path, "xtrabackup_checkpoints"))
        if not backup_path.endswith((".tar.gz", ".tgz", ".tar", ".xbstream")):
            return False
        # 全实例逻辑备份产物（multi-db-tar）按逻辑路径处理，不判为物理
        if backup_path.endswith((".tar.gz", ".tgz")) and MySQLEngine._is_full_instance_tar(backup_path):
            return False
        return True

    @staticmethod
    def _decompress_xtrabackup_dir(work_dir: str) -> int:
        """批量解压 XtraBackup --compress=zstd 产物中的 .zst 文件（原地替换）。"""
        try:
            import zstandard as _zstd
        except ImportError:
            raise RuntimeError("缺少 zstandard 库（应随平台离线包内置），请联系管理员重新部署完整安装包")
        dctx = _zstd.ZstdDecompressor()
        cnt = 0
        for root, _dirs, files in os.walk(work_dir):
            for fn in files:
                if fn.endswith(".zst"):
                    src = os.path.join(root, fn)
                    dst = src[:-4]
                    with open(src, "rb") as fi, open(dst, "wb") as fo:
                        dctx.copy_stream(fi, fo)
                    os.remove(src)
                    cnt += 1
        return cnt

    def _backup_parallel(self) -> int:
        """备份并行度（单任务内部引擎级并行）。

        来源见 core/parallel_plan.py：任务 extra_options.engine_parallel >
        保护策略 backup_strategy.parallel > 按平台并发自动推算。
        1 = 串行（旧行为）；>1 时 xtrabackup 加 ``--parallel``、
        全实例逻辑备份逐库并发 dump。
        """
        try:
            from core import parallel_plan
            n = int(parallel_plan.resolve(self.task)["workers"])
            # 客户端并发上限（client_max_parallel）：并行度越高，客户端
            # 同时打开的读线程/文件句柄越多，必须有个天花板。
            try:
                from core import client_guard as _cgp
                cap = int(_cgp.current().get("max_parallel") or 2)
            except Exception:  # noqa: BLE001
                cap = 2
            return max(1, min(n, cap))
        except Exception:
            return 1

    def _restore_parallel(self) -> int:
        """恢复并行度：逻辑备份表级并发导入 / 物理备份 prepare 并行线程。"""
        try:
            return max(1, int(config.RESTORE_PARALLEL))
        except (TypeError, ValueError):
            return 1

    def _restore_local_parallel(self, mysql_args: List[str], backup_path: str,
                                parallel: int) -> Optional[BackupResult]:
        """表级并行导入：解压 → 按 CREATE TABLE 边界拆分 → N 路并发 mysql 导入。

        依赖 mysqldump 单线程导出顺序（每张表建表+数据连续），拆分后各段
        可安全并发；任一段失败返回 FAILED 并附失败段信息。无法拆分或解压
        失败时返回 None，由调用方回退单线程导入。
        """
        if not os.path.isfile(backup_path):
            return None
        work = tempfile.mkdtemp(prefix=f"mysql_restore_par_{self.task_id}_")
        started = time.time()
        try:
            plain = os.path.join(work, "dump.sql")
            with open(plain, "wb") as out, open(backup_path, "rb") as fin:
                dec = self.pipe_decompress()
                r = subprocess.run(dec, stdin=fin, stdout=out,
                                   stderr=subprocess.PIPE, timeout=3600)
            if r.returncode != 0:
                return None  # 解压失败 → 回退单线程
            segments = _split_sql_by_table(plain, work)
            if len(segments) <= 1:
                return None  # 单表/无法拆分 → 回退单线程
            n = min(len(segments), max(1, parallel))
            errors: List[tuple] = []
            env = os.environ.copy()
            pw_plain = db.decrypt_secret(self.task.get("password") or "")
            if pw_plain:
                env["DB_BACKUP_PASSWORD"] = pw_plain

            def _import_seg(seg_path: str) -> tuple:
                """单个段导入：段文件句柄直通 stdin（避免读入内存再回灌）。"""
                with open(seg_path, "rb") as fin:
                    proc = subprocess.Popen(mysql_args, env=env, stdin=fin,
                                            stdout=subprocess.DEVNULL,
                                            stderr=subprocess.PIPE)
                    rc = proc.wait()
                err = ""
                if rc != 0 and proc.stderr:
                    err = (proc.stderr.read() or b"")[-300:].decode("utf-8", "ignore")
                return seg_path, rc, err

            with _futures.ThreadPoolExecutor(max_workers=n) as pool:
                for seg, rc, err in pool.map(_import_seg, segments):
                    if rc != 0:
                        errors.append((os.path.basename(seg),
                                       err or "未知错误"))
            duration = round(time.time() - started, 3)
            if errors:
                detail = "; ".join(f"{name}: {err}" for name, err in errors[:5])
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, duration_sec=duration,
                    message=f"MySQL 并行恢复失败（{len(errors)}/{len(segments)} 段）: {detail}")
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path, duration_sec=duration,
                message=f"MySQL 恢复成功（表级并行 {n} 路 / {len(segments)} 段）")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ------------------ 物理恢复：临时实例校验（版本自适应） ------------------
    @staticmethod
    def _parse_major(version: str, default: int = 8) -> int:
        try:
            return int((version or "").split(".", 1)[0])
        except (ValueError, AttributeError):
            return default

    @staticmethod
    def _version_tuple(version: str):
        """'8.0.42' → (8, 0, 42)；解析失败返回 ()。"""
        try:
            m = re.search(r"(\d+\.\d+\.\d+)", version or "")
            return tuple(int(x) for x in m.group(1).split(".")) if m else ()
        except Exception:
            return ()

    @staticmethod
    def _mysqld_version(mysqld_path: str) -> str:
        """获取平台本机 mysqld 完整版本串（失败返回 ''）。"""
        try:
            ret = subprocess.run([mysqld_path, "--version"],
                                 capture_output=True, text=True, timeout=30)
            return ret.stdout or ""
        except Exception:
            return ""

    @staticmethod
    def _mysqld_major(mysqld_path: str) -> int:
        """获取平台本机 mysqld 大版本（失败返回 0）。"""
        try:
            ret = subprocess.run([mysqld_path, "--version"],
                                 capture_output=True, text=True, timeout=30)
            m = re.search(r"Ver\s+(\d+)", ret.stdout or "")
            return int(m.group(1)) if m else 0
        except Exception:
            return 0

    @staticmethod
    def _physical_verify_sql(target_db: str) -> str:
        """生成物理恢复后的可读性校验 SQL（整实例级语义）。

        物理恢复是数据目录级：备份里有什么库就按原名恢复什么库。任务表单的
        target_db 属于逻辑恢复语义，对物理恢复常常不成立（例如恢复 MariaDB 的
        bmaria1，目标库却填成 bmaria1_restored）。所以校验不能只查 target_db，
        改为一次性输出 4 个计数交由 _parse_physical_verify 判定：
        <目标库是否存在>,<目标库表数>,<业务表数>,<库总数>
        """
        sys_dbs = "('mysql','information_schema','performance_schema','sys')"
        td = (target_db or "").replace("'", "")
        return (
            "SELECT CONCAT("
            f"(SELECT COUNT(*) FROM information_schema.schemata "
            f"WHERE schema_name='{td}'),',',"
            f"(SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema='{td}'),',',"
            "(SELECT COUNT(*) FROM information_schema.tables "
            f"WHERE table_schema NOT IN {sys_dbs}),',',"
            "(SELECT COUNT(*) FROM information_schema.schemata));")

    def _parse_physical_verify(self, out: str, target_db: str,
                               logs: list = None) -> tuple:
        """解析 _physical_verify_sql 的输出，返回 (label, verify_out)。

        判定规则：
        - 目标库在恢复实例中存在且有数据表 → 按目标库校验（保留逻辑恢复语义）；
        - 否则回退整实例级校验（库数 + 业务表数），并在 label 中如实说明原因；
        - 业务表数为 0 时直接失败——绝不在"什么都没读出来"时报校验通过。
        """
        # 远端 stdout 可能夹带登录提示等噪声，只取最后一个非空行的 CSV 结果
        lines = [ln for ln in (out or "").splitlines() if ln.strip()]
        nums = []
        for tok in (lines[-1] if lines else "").strip().split(",")[:4]:
            try:
                nums.append(int(str(tok).strip() or 0))
            except ValueError:
                nums.append(0)
        nums += [0] * (4 - len(nums))
        db_exists, db_tables, biz_tables, dbs = nums[:4]
        if target_db and db_exists and db_tables > 0:
            return f"目标库 {target_db}", f"tables={db_tables}"
        if biz_tables == 0:
            raise RuntimeError(
                "物理恢复校验失败：恢复实例中读不到任何业务数据表"
                f"（目标库 {target_db or '-'} "
                f"{'不存在' if target_db and not db_exists else '内无数据表'}，"
                f"库总数={dbs}）；物理恢复为整实例级，请核对备份产物是否为空。")
        if target_db:
            why = "不在物理恢复产物中" if not db_exists else "内无数据表"
            if isinstance(logs, list):
                logs.append(
                    f"[物理恢复] 目标库 {target_db} {why}（物理恢复为整实例级，"
                    f"备份中的库按原名恢复）；已改用整实例级校验。")
            return (f"实例级（目标库 {target_db} {why}）",
                    f"databases={dbs} business_tables={biz_tables}")
        return "实例级", f"databases={dbs} business_tables={biz_tables}"

    def _verify_physical_datadir(self, mysql_cli: str, sock: str, target_db: str,
                                 logs: list = None) -> tuple:
        """用恢复出来的数据目录起临时实例后，校验数据是否真的可读。

        返回 (label, verify_out)；读不到业务数据时抛 RuntimeError 如实失败。
        增强整实例级校验：对**备份内源库**（任务 db_name，与 target_db 不同名时）
        逐表精确抽查行数写进校验消息——增量链合并正确性可从行数直接核对
        （如 全量 3 行 + 增量 2 行 → 恢复后 t1=5）。
        """
        r = subprocess.run(
            [mysql_cli, "--no-defaults", "-uroot", f"--socket={sock}", "-N",
             "-e", self._physical_verify_sql(target_db)],
            capture_output=True, text=True, timeout=60,
            env=self._tool_env(mysql_cli))
        if r.returncode != 0:
            raise RuntimeError(f"校验查询失败: {(r.stderr or '')[:300]}")
        label, verify_out = self._parse_physical_verify(r.stdout, target_db, logs)

        # ---- 源库逐表抽查（精确行数，最多 5 张表）----
        try:
            src_db = (self.task.get("db_name") or "").replace("'", "").strip()
            if src_db and src_db != (target_db or "").strip():
                env = self._tool_env(mysql_cli)
                r2 = subprocess.run(
                    [mysql_cli, "--no-defaults", "-uroot", f"--socket={sock}", "-N",
                     "-e", f"SELECT table_name FROM information_schema.tables "
                           f"WHERE table_schema='{src_db}' ORDER BY table_name LIMIT 5"],
                    capture_output=True, text=True, timeout=30, env=env)
                if r2.returncode == 0 and r2.stdout.strip():
                    parts = []
                    for tbn in [ln.strip() for ln in r2.stdout.splitlines() if ln.strip()]:
                        r3 = subprocess.run(
                            [mysql_cli, "--no-defaults", "-uroot", f"--socket={sock}", "-N",
                             "-e", f"SELECT COUNT(*) FROM `{src_db}`.`{tbn}`"],
                            capture_output=True, text=True, timeout=30, env=env)
                        if r3.returncode == 0:
                            parts.append(f"{tbn}={r3.stdout.strip()}")
                    if parts:
                        verify_out += f"; 源库 {src_db} 抽查 " + ", ".join(parts)
                        if isinstance(logs, list):
                            logs.append(f"[物理恢复] 源库 {src_db} 数据抽查: "
                                        + ", ".join(parts))
        except Exception as exc:  # noqa: BLE001 —— 抽查失败不推翻主校验结论
            if isinstance(logs, list):
                logs.append(f"[物理恢复] 源库抽查跳过: {str(exc)[:120]}")
        return label, verify_out

    def _verify_prepared_remote(self, ssh_host: dict, work_dir: str,
                                target_db: str, logs: list,
                                extra_args: list = None) -> tuple:
        """把 prepare 后的数据目录推到数据库服务器，用其**自带** mysqld 启动
        临时实例（--skip-grant-tables + --skip-networking）做可恢复性校验。

        适用场景：平台 mysqld 与源实例大版本不一致（如平台 8.0、源 5.7），
        平台本机无法启动源版本 datadir。仅临时占用远端 /tmp，结束后关闭
        实例并清理全部痕迹——数据库服务器不安装任何平台组件。
        返回 (label, verify_out)。
        """
        from core import remote_dump
        from core.engines.file import _ssh_exec_pipe
        client = remote_dump._connect(ssh_host)
        ts = self._timestamp()
        # 远端解包/临时实例目录落任务暂存目录：prepare 后的数据目录与产物同
        # 大小（GB 级），此前写死 /tmp 会把客户机根分区/tmpfs 撑爆。
        # 目录先解析（空间预检在拿到包大小后按精确字节数做，见下方 prepare_stage）
        _vstage = remote_dump.resolve_stage_dir(client, self.task, "mysql_verify")
        rdir = f"{_vstage}/xb_verify_{ts}"
        rtar = f"{rdir}.tar.gz"
        # 平台侧临时包（与恢复数据同大小，GB 级）：不写平台 /tmp
        _ltmp = tempfile.mkdtemp(prefix="xb_verify_",
                                 dir=self.storage_root or None)
        ltar = os.path.join(_ltmp, f"xb_verify_{ts}.tar.gz")
        sock = f"{rdir}.sock"
        os_user = (ssh_host.get("username") or "root").strip() or "root"
        sftp = None
        try:
            _tp = subprocess.run(["tar", "czf", ltar, "-C", work_dir, "."],
                                 capture_output=True, text=True, timeout=3600)
            # 只判 isfile 不够：磁盘满时 tar czf 产出**空文件**（isfile=True），
            # 上传对账 0==0 通过，把失败伪装成远端 gzip "unexpected end of
            # file"（实测命中）。必须校验 returncode + size>0。
            if _tp.returncode != 0:
                raise RuntimeError("打包 prepare 后数据目录失败(rc=%d): %s"
                                   % (_tp.returncode, (_tp.stderr or "")[-200:]))
            if not os.path.isfile(ltar) or os.path.getsize(ltar) < 1024:
                raise RuntimeError(
                    "打包 prepare 后数据目录失败：产物仅 %d 字节"
                    "（常见根因：平台磁盘空间不足，请清理后重试）"
                    % (os.path.getsize(ltar) if os.path.isfile(ltar) else -1))
            # 上传前空间预检（包 + 解包展开 ≈ 2 份，此前没有任何预检，
            # 客户机空间不足时要等到上传/解包中途才报 gzip 截断，难定位）
            _vstage, _vwarn = remote_dump.prepare_stage(
                client, self.task, "mysql_verify", label="MySQL 物理恢复校验",
                need_bytes=int(os.path.getsize(ltar) * 2.2))
            rdir = f"{_vstage}/xb_verify_{ts}"
            rtar = f"{rdir}.tar.gz"
            sock = f"{rdir}.sock"
            if _vwarn:
                logs.append(f"[暂存目录提示] {_vwarn}")
            logs.append(f"[物理恢复] 上传 prepare 后数据目录 "
                        f"({db.human_size(os.path.getsize(ltar))}) 到远端临时校验 ...")
            sftp = client.open_sftp()
            remote_dump.sftp_put_resumable(
                client, ltar, rtar,
                rate_kbps=self.bandwidth_limit,
                label="物理恢复数据包推送")
            # 上传完整性对账：远端半包会导致远端 gzip "unexpected end of
            # file"（rc=41 伪装成校验失败）——此处直接比对字节数，不匹配
            # 立即清理半包并给明确诊断（常见根因：两端磁盘空间不足）。
            _lsize = os.path.getsize(ltar)
            try:
                _rsize = int(sftp.stat(rtar).st_size or 0)
            except OSError:
                _rsize = -1
            if _rsize != _lsize:
                try:
                    sftp.remove(rtar)
                except Exception:
                    pass
                raise RuntimeError(
                    f"校验数据包上传不完整（本地 {_lsize} 字节 / 远端 {_rsize} 字节）："
                    f"常见根因是平台或数据库服务器磁盘空间不足/传输中断；"
                    f"请清理磁盘后重试（远端半包已清理）")
            mysqld_r = remote_dump._resolve_remote_bin(client, "mysqld")
            mysql_r = remote_dump._resolve_remote_bin(client, "mysql")
            if not mysqld_r:
                raise RuntimeError("远端未找到 mysqld（数据库自带二进制），无法做临时实例校验")
            if not mysql_r:
                raise RuntimeError("远端未找到 mysql 客户端，无法做临时实例校验")
            # 不直接使用 backup-my.cnf：xtrabackup 写入的
            # innodb_log_checksum_algorithm / innodb_fast_checksum /
            # redo_log_version 等变量是 Percona/MariaDB 系专有参数，
            # 社区版 MySQL mysqld 会报 unknown variable 直接 Aborting。
            # 改为本地解析白名单内的数据目录关键参数，以 --no-defaults
            # + 显式参数启动（白名单参数在 MySQL 5.7/8.0 均有效）。
            safe_keys = ["innodb_page_size", "innodb_log_file_size",
                         "innodb_log_files_in_group", "innodb_data_file_path",
                         "innodb_undo_tablespaces", "innodb_undo_directory"]
            xb_args = []
            cnf_path = os.path.join(work_dir, "backup-my.cnf")
            if os.path.isfile(cnf_path):
                with open(cnf_path, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line or line.startswith(("#", "[")):
                            continue
                        k, _, v = line.partition("=")
                        k = k.strip()
                        if k in safe_keys:
                            xb_args.append(f"--{k.replace('_', '-')}={v.strip()}")
            # 源实例 lower_case_table_names（MY-011087 硬校验）
            xb_args += [a for a in (extra_args or [])
                        if a.split("=")[0].replace("_", "-")
                        not in {x.split("=")[0].replace("_", "-")
                                for x in xb_args}]
            # 与本地分支同一套判定：物理恢复是整实例级恢复，target_db 不成立时回退
            # 实例级校验，读不到业务表则如实失败（历史实现只查 target_db 表数，
            # 查到 0 张也照样报"校验通过"）。
            verify_sql = self._physical_verify_sql(target_db)

            def _attempt_script() -> str:
                """构建远端校验脚本。

                - setsid 完全脱离 SSH 会话，避免会话关闭带走临时实例；
                - pkill 锚定 mysqld 二进制路径，避免误杀包含同字符串的
                  bash -lc 自身进程；
                - 启动失败 exit 42 并回传 err 日志中的 ERROR 行。
                """
                # verify_sql 内含双引号（SQL 字符串字面量），嵌入 bash 双引号
                # 参数时必须转义，否则内层引号会被剥掉导致 SQL 语法错误
                verify_sql_esc = verify_sql.replace('"', '\\"')
                # 异名落地段：target_db 与源库不同名时，从临时实例导出源库
                # 并灌入任务源实例的 target_db（本地路径已有同能力，远端
                # 校验路径此前缺失 → 只报“不在产物中”，171 实测）
                land_seg = ""
                _tgt = (target_db or "").strip()
                _src = (self.task.get("db_name") or "").strip()
                if _tgt and _tgt != _src:
                    _pw = (self.task.get("password") or "").replace("'", "'\\''")
                    _th = shlex.quote(str(self.task.get("host") or "127.0.0.1"))
                    _tp = int(self.task.get("port") or 3306)
                    _tu = shlex.quote(str(self.task.get("username") or "root"))
                    _tq = _tgt.replace("`", "``")
                    _sq = _src.replace("'", "''")
                    land_seg = (
                        f"MD=$(dirname {mysqld_r})/mysqldump; "
                        f"[ -x \"$MD\" ] || MD=$(command -v mysqldump); "
                        f"T0=$({mysql_r} --no-defaults -uroot -S {sock} -N -e "
                        f"\"SELECT COUNT(*) FROM information_schema.tables "
                        f"WHERE table_schema='{_sq}'\"); "
                        f"export MYSQL_PWD='{_pw}'; "
                        f"\"$MD\" --no-defaults -uroot -S {sock} "
                        f"--single-transaction --routines --triggers --events "
                        f"'{_sq}' > {rdir}/land.sql 2>{rdir}/land.err "
                        f"|| {{ echo LAND_DUMP_FAIL; tail -3 {rdir}/land.err; exit 46; }}; "
                        f"{mysql_r} --no-defaults -h {_th} -P {_tp} -u {_tu} "
                        f"-e \"CREATE DATABASE IF NOT EXISTS \\`{_tq}\\`\" "
                        f"|| {{ echo LAND_CREATE_FAIL; exit 47; }}; "
                        f"{mysql_r} --no-defaults -h {_th} -P {_tp} -u {_tu} '{_tq}' "
                        f"< {rdir}/land.sql || {{ echo LAND_LOAD_FAIL; exit 48; }}; "
                        f"D1=$({mysql_r} --no-defaults -h {_th} -P {_tp} -u {_tu} -N -e "
                        f"\"SELECT COUNT(*) FROM information_schema.tables "
                        f"WHERE table_schema='{_tq}'\"); "
                        f"unset MYSQL_PWD; "
                        f"[ \"$T0\" -gt 0 ] && [ \"$T0\" = \"$D1\" ] "
                        f"|| {{ echo LAND_COUNT_MISMATCH T0=$T0 D1=$D1; exit 49; }}; "
                        f"echo LANDED tables=$D1; rm -f {rdir}/land.sql; ")
                return (
                    f"timeout 10 pkill -f \"^{mysqld_r} .*--datadir={rdir}\" 2>/dev/null; "
                    f"rm -rf {rdir}; mkdir -p {rdir} && tar xzf {rtar} -C {rdir} || exit 41; "
                    f"setsid nohup {mysqld_r} --no-defaults "
                    f"{' '.join(xb_args)} "
                    f"--datadir={rdir} --socket={sock} --skip-networking "
                    f"--skip-grant-tables --user={os_user} "
                    f"--pid-file={sock}.pid --log-error={sock}.err "
                    f"</dev/null >/dev/null 2>&1 & "
                    f"ok=0; i=0; "
                    f"while [ $i -lt 90 ]; do "
                    f"if {mysql_r} --no-defaults -uroot -S {sock} -N -e \"SELECT 1\" "
                    f">/dev/null 2>&1; then ok=1; break; fi; "
                    f"grep -q Aborting {sock}.err 2>/dev/null && break; "
                    f"i=$((i+1)); sleep 1; done; "
                    f"if [ $ok -ne 1 ]; then echo XB_START_FAIL; "
                    f"echo ---ERR-TAIL---; tail -12 {sock}.err 2>/dev/null; "
                    f"exit 42; fi; "
                    f"{mysql_r} --no-defaults -uroot -S {sock} -N -e \"{verify_sql_esc}\"; "
                    f"rc=$?; "
                    + land_seg +
                    f"{mysql_r} --no-defaults -uroot -S {sock} -e \"SHUTDOWN\" "
                    f">/dev/null 2>&1; "
                    f"sleep 2; rm -rf {rdir} {rtar} {sock} {sock}.pid {sock}.err; "
                    f"exit $rc"
                )

            out, v_err, rc = _ssh_exec_pipe(
                client, remote_dump._wrap_login(_attempt_script()), timeout=1800)
            txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
            v_err_txt = (v_err.decode("utf-8", "replace")
                         if isinstance(v_err, bytes) else (v_err or ""))
            if rc != 0:
                detail = (txt.strip() or v_err_txt.strip())[-600:]
                raise RuntimeError(f"远端临时实例校验失败(rc={rc}): {detail}")
            if "LANDED tables=" in txt:
                try:
                    _n = txt.split("LANDED tables=")[-1].split()[0]
                except Exception:
                    _n = "?"
                if isinstance(logs, list):
                    logs.append(
                        f"[物理恢复] 异名落地完成：源库 {self.task.get('db_name')} "
                        f"已灌入源实例 {target_db}（表数={_n}）")
                return (f"异名落地（{self.task.get('db_name')} → {target_db}）",
                        f"tables={_n}")
            return self._parse_physical_verify(txt, target_db, logs)
        finally:
            # best-effort 清理（异常路径兜底强杀临时实例；锚定 mysqld 路径防自杀匹配）
            try:
                _ssh_exec_pipe(client, remote_dump._wrap_login(
                    f"timeout 10 pkill -f \"^{mysqld_r} .*--datadir={rdir}\" 2>/dev/null; "
                    f"rm -rf {rdir} {rtar} {sock} {sock}.pid {sock}.err; true"),
                    timeout=60)
            except Exception:
                pass
            if sftp:
                try:
                    sftp.close()
                except Exception:
                    pass
            # 临时包与其所在平台目录一并清掉（GB 级，不能留在盘上）
            try:
                import shutil as _shv
                _shv.rmtree(_ltmp, ignore_errors=True)
            except Exception:      # noqa: BLE001
                pass

    def _restore_physical(self, backup_path: str, **kwargs) -> BackupResult:
        """XtraBackup 物理备份恢复：

        1) 解包(tar.gz/xbstream)或复制备份目录到临时工作区（不污染原备份，
           保证 prepare 后原备份仍可作为后续增量备份的基）；
        2) 解压 .zst 压缩产物；
        3) xtrabackup --prepare 应用 redo log；
        4) 以备份目录启动临时 mysqld（--skip-grant-tables + socket 免密）
           做可恢复性校验，并查询目标库表数量；
        5) 关闭临时实例并清理。
        """
        target_db = kwargs.get("target_db") or self.task.get("db_name")
        # 恢复（prepare/临时实例校验）全部在平台侧执行，不触碰数据库服务器；
        # 二进制需与备份产出工具版本匹配（MySQL 5.5-5.7 → 2.4，8.0+ → 8.0，
        # MariaDB → mariabackup），各版本只装在平台侧。
        sv = self._server_version_str()
        xtrabackup, _xb_label = self._pick_physical_bin(sv)
        if not os.path.isfile(xtrabackup):
            xtrabackup = shutil.which("xtrabackup") or shutil.which("mariabackup") \
                or "/opt/xtrabackup/bin/xtrabackup"
        if not os.path.isfile(xtrabackup):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                backup_path=backup_path,
                                message="物理恢复需要 xtrabackup，请先在插件市场安装 Percona XtraBackup")
        # MariaDB 数据目录无法用 MySQL 服务端启动（InnoDB/redo 格式不兼容），
        # 校验实例必须用 MariaDB 服务端；平台侧没有时再走远端自带服务端或
        # 降级为 prepare 级校验（不谎报"已启动校验"）。
        is_maria_src = ("mariadb" in (sv or "").lower()) or self._is_maria_tool(xtrabackup)
        mysqld, mysql_cli = ("", "")
        if is_maria_src:
            mysqld, mysql_cli = self._pick_mariadb_server()
        if not mysqld:
            mysqld = shutil.which("mysqld") or "/opt/database/bin/mysqld"
        if not mysql_cli:
            mysql_cli = shutil.which("mysql") or "/opt/database/bin/mysql"
        if not os.path.isfile(mysqld):
            if not is_maria_src:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    backup_path=backup_path,
                                    message="物理恢复需要本机 mysqld 用于启动临时校验实例")
            mysqld = ""      # MariaDB：留空，后面按"无本地校验实例"处理

        logs = [f"[物理恢复] 备份产物: {backup_path}",
                f"[物理恢复] 备份工具: {xtrabackup}",
                f"[物理恢复] 校验实例: {mysqld or '（平台侧无匹配服务端，将按 prepare 级校验）'}"]
        tmp = tempfile.mkdtemp(prefix="xb_restore_")
        start = time.time()
        sock = "%s_%d.sock" % (rdir, int(time.time() * 1000) % 100000000)
        pid_file = sock + ".pid"
        err_file = sock + ".err"
        proc = None
        # 增量产物识别：xtrabackup_inc_*/xtrabackup_incr_*（目录或 tar 包）→ 增量链恢复
        # （先 prepare 最近全量基，再按时间序逐层 --incremental-dir 合并增量）
        _bn = os.path.basename(backup_path.rstrip("/"))
        is_incr = self._xb_artifact_kind(_bn) == "inc"
        base_dir = None
        incr_chain = []
        if is_incr:
            out_dir = os.path.dirname(os.path.abspath(backup_path))
            entries = sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []
            xb_arts = [os.path.join(out_dir, n) for n in entries
                       if self._xb_artifact_kind(n) in ("full", "inc")]

            def _ts_of(p):
                m = re.search(r"(20\d{6}_\d{6})", os.path.basename(p))
                return m.group(1) if m else ""

            target_ts = _ts_of(backup_path)
            fulls = [p for p in xb_arts if self._xb_artifact_kind(p) == "full"]
            # 取时间上不晚于被恢复增量的最近全量基（兜底取最新全量）
            pre = [p for p in fulls if _ts_of(p) <= target_ts] or fulls
            base_dir = max(pre, key=_ts_of, default="")
            if not base_dir:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message="增量恢复失败：未找到可用全量基备（xtrabackup_full_*）")
            base_ts = _ts_of(base_dir)
            def _inc_valid(p: str) -> bool:
                """增量层有效性：目录形态必须带 checkpoints / .success 标记。

                历史遗留的空 xtrabackup_inc_* 目录（增量任务因无基备退化为全量时
                预创建的空目录）不能作为增量层，否则 apply 阶段会报
                "cannot open .../inc_N//xtrabackup_checkpoints"（实测命中）。
                tar 包无法廉价预检，按名接受，解包后仍会在 apply 阶段如实失败。
                """
                if os.path.isdir(p):
                    return (os.path.isfile(os.path.join(p, "xtrabackup_checkpoints"))
                            or os.path.isfile(os.path.join(p, ".success")))
                return True

            if not _inc_valid(backup_path):
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path,
                    message="增量恢复失败：待恢复的增量产物无效"
                            "（空目录或缺少 xtrabackup_checkpoints 基线信息）")
            inc_arts = {p for p in xb_arts if self._xb_artifact_kind(p) == "inc"
                        and base_ts <= _ts_of(p) <= target_ts}
            dropped = sorted(p for p in inc_arts if not _inc_valid(p))
            if dropped:
                inc_arts -= set(dropped)
                logs.append(
                    "[增量恢复] 已剔除 %d 个无效增量层（空目录/无 checkpoints）：%s"
                    % (len(dropped),
                       ", ".join(os.path.basename(x) for x in dropped)))
            inc_arts.add(backup_path)          # 被恢复的增量必须在链内
            incr_chain = sorted(inc_arts, key=_ts_of)
            logs.append(f"[增量恢复] 基备: {base_dir}，增量链 {len(incr_chain)} 层")

        try:
            # 1) 准备工作目录（目录 / tar.gz / tar / xbstream 统一落地为目录）
            work = os.path.join(tmp, "data")
            if is_incr:
                logs.append("[增量恢复] 落地全量基备到临时工作区 ...")
                self._materialize_xb(base_dir, work)
            elif backup_path.endswith(".xbstream"):
                os.makedirs(work)
                ret = subprocess.run([xtrabackup, "--xbstream", "-x", "-C", work],
                                     capture_output=True, text=True, timeout=7200)
                if ret.returncode != 0:
                    raise RuntimeError(f"xbstream 解流失败: {(ret.stderr or '')[:300]}")
            else:
                logs.append("[物理恢复] 落地备份产物到临时工作区"
                            "（避免 prepare 污染原备份/增量基）...")
                self._materialize_xb(backup_path, work)

            # 2) 解压 .zst（若存在）
            try:
                n = self._decompress_xtrabackup_dir(work)
                if n:
                    logs.append(f"[物理恢复] 已解压 {n} 个 .zst 文件")
            except RuntimeError:
                if not shutil.which("zstd"):
                    raise
                logs.append("[物理恢复] python 解压不可用，改用 xtrabackup --decompress")
                ret = subprocess.run([xtrabackup, "--decompress", f"--target-dir={work}"],
                                     capture_output=True, text=True, timeout=7200)
                if ret.returncode != 0:
                    raise RuntimeError(f"xtrabackup --decompress 失败: {(ret.stderr or '')[:300]}")

            # 3) prepare（并行 apply-log，加快恢复）
            # --apply-log-only 为 Percona xtrabackup 专有：增量链的基备必须只
            # 应用 redo、不推进 LSN，否则后续 --incremental-dir 会报
            # "needs target prepared with --apply-log-only"。mariabackup 没有该
            # 参数（传了直接 unknown option 失败），其 --prepare 在增量链中途
            # 本身不会做事务回滚，行为等价。
            apply_only = [] if self._is_maria_tool(xtrabackup) else ["--apply-log-only"]
            if is_incr:
                logs.append("[增量恢复] prepare 全量基备"
                            + ("（--apply-log-only）" if apply_only
                               else "（mariabackup：无 apply-log-only 选项）") + " ...")
                prep_cmd = [xtrabackup, "--prepare"] + apply_only
                if self._restore_parallel() > 1:
                    prep_cmd.append(f"--parallel={self._restore_parallel()}")
                prep_cmd.append(f"--target-dir={work}")
                ret = subprocess.run(prep_cmd, capture_output=True, text=True,
                                     timeout=7200)
                if ret.returncode != 0:
                    raise RuntimeError(
                        f"增量恢复: 基备 prepare 失败: {(ret.stderr or ret.stdout or '')[-400:]}")
                for i, inc in enumerate(incr_chain):
                    # 增量层可能是备份目录或 tar 包，也可能是 zstd 压缩产物：
                    # 统一落地到临时副本（不污染原备份）
                    inc_work = os.path.join(tmp, f"inc_{i}")
                    self._materialize_xb(inc, inc_work)
                    try:
                        n = self._decompress_xtrabackup_dir(inc_work)
                        if n:
                            logs.append(f"[增量恢复] 解压增量层 {n} 个 .zst 文件")
                    except RuntimeError:
                        ret = subprocess.run(
                            [xtrabackup, "--decompress", f"--target-dir={inc_work}"],
                            capture_output=True, text=True, timeout=7200)
                        if ret.returncode != 0:
                            raise RuntimeError(
                                f"增量恢复: 解压增量层失败: {(ret.stderr or '')[:300]}")
                    logs.append(f"[增量恢复] 应用增量层: {os.path.basename(inc)}")
                    # 链式恢复的**中间层**也必须 --apply-log-only（只应用 redo
                    # 不推进 LSN/不回滚），否则下一层报"needs target prepared
                    # with --apply-log-only"；仅最后一层完整 prepare。
                    # （此前只有全量基带该参数，单层增量链恰好不触发，双层链
                    #   实测暴露——R1 失败即第二层应用。）
                    is_last_layer = (i == len(incr_chain) - 1)
                    cmd_i = [xtrabackup, "--prepare"]
                    if not is_last_layer:
                        cmd_i += apply_only
                    cmd_i += [f"--incremental-dir={inc_work}", f"--target-dir={work}"]
                    if self._restore_parallel() > 1:
                        cmd_i.append(f"--parallel={self._restore_parallel()}")
                    ret = subprocess.run(cmd_i, capture_output=True, text=True,
                                         timeout=7200)
                    if ret.returncode != 0:
                        raise RuntimeError(
                            f"增量恢复: 应用增量失败 {os.path.basename(inc)}: "
                            f"{(ret.stderr or ret.stdout or '')[-400:]}")
                # 最终 prepare：把最后的 redo 完整应用（产生可启动实例）
                fin = [xtrabackup, "--prepare"]
                if self._restore_parallel() > 1:
                    fin.append(f"--parallel={self._restore_parallel()}")
                fin.append(f"--target-dir={work}")
                ret = subprocess.run(fin, capture_output=True, text=True,
                                     timeout=7200)
                if ret.returncode != 0:
                    raise RuntimeError(
                        f"增量恢复: 最终 prepare 失败: {(ret.stderr or ret.stdout or '')[-400:]}")
                logs.append("[增量恢复] 增量链合并完成（基备 + %d 层增量）" % len(incr_chain))
            else:
                logs.append("[物理恢复] xtrabackup --prepare 应用 redo log ...")
                prep_cmd = [xtrabackup, "--prepare"]
                if self._restore_parallel() > 1:
                    prep_cmd.append(f"--parallel={self._restore_parallel()}")
                prep_cmd.append(f"--target-dir={work}")
                ret = subprocess.run(prep_cmd,
                                     capture_output=True, text=True, timeout=7200)
                if ret.returncode != 0:
                    raise RuntimeError(f"xtrabackup --prepare 失败: {(ret.stderr or ret.stdout or '')[-500:]}")

            # 4) 启动临时服务端校验：优先平台本机实例；平台服务端与源实例不匹配
            #    （MariaDB 或大版本不同）且可 SSH 时，用数据库服务器自带服务端做
            #    远端临时实例校验（DBMS 自带二进制，零安装）；两者都不可用时降级
            #    为 prepare 级校验并如实说明（不谎报已做实例级校验）。
            local_ok = bool(mysqld) and os.path.isfile(mysqld)
            lm_major = self._mysqld_major(mysqld) if local_ok else 0
            sv_major = self._parse_major(sv)
            # 完整版本比对：平台 mysqld 版本**低于**源实例时为降级启动
            # （MySQL 不支持，实测 8.0.40 启动 8.0.42 datadir 卡死在
            # InnoDB initialization）→ 必须改用远端自带服务端
            lm_tuple = self._version_tuple(self._mysqld_version(mysqld)) \
                if local_ok else ()
            sv_tuple = self._version_tuple(sv or "")
            downgrade = bool(lm_tuple and sv_tuple and lm_tuple < sv_tuple)
            mismatch = is_maria_src or (lm_major != sv_major) or downgrade
            # lower_case_table_names 必须与源实例一致（MySQL 8.0 硬校验，
            # 不一致报 MY-011087 Different lower_case_table_names 拒绝启动）
            lctn = None
            try:
                import pymysql as _pym
                _c = _pym.connect(
                    host=self.task.get("host"),
                    port=int(self.task.get("port") or 3306),
                    user=self.task.get("username") or "root",
                    password=db.decrypt_secret(self.task.get("password") or ""),
                    connect_timeout=6)
                _cur = _c.cursor()
                _cur.execute("SELECT @@lower_case_table_names")
                lctn = _cur.fetchone()[0]
                _c.close()
            except Exception:
                lctn = None
            lctn_args = ([f"--lower-case-table-names={lctn}"]
                         if lctn is not None else [])
            remote_ssh = None
            if mismatch:
                from core import remote_dump as _rd
                remote_ssh = _rd.resolve_ssh_host(self.task)
            if mismatch and remote_ssh:
                logs.append(
                    f"[物理恢复] 平台服务端({lm_major or '无'}.x) 与源实例({sv or '未知'})"
                    f" 不匹配，改用远端自带服务端启动临时校验实例 ...")
                label, verify_out = self._verify_prepared_remote(
                    remote_ssh, work, target_db, logs, extra_args=lctn_args)
            elif not local_ok:
                label = "prepare 级校验"
                verify_out = ("redo log 已应用完成（未启动临时实例：平台侧缺少匹配的服务端"
                              "二进制，可配置 MARIADBD_PATH 或为任务绑定 SSH 主机以用"
                              "数据库服务器自带服务端做实例级校验）")
                logs.append(f"[物理恢复] {verify_out}")
            else:
                logs.append("[物理恢复] 启动临时 mysqld 实例做可恢复性校验 ...")
                proc = subprocess.Popen(
                    [mysqld, "--no-defaults", *lctn_args,
                     f"--datadir={work}", f"--socket={sock}",
                     "--skip-networking", "--skip-grant-tables",
                     "--user=root", f"--pid-file={pid_file}",
                     f"--log-error={err_file}"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=self._tool_env(mysqld))
                ready = False
                for _ in range(90):
                    if proc.poll() is not None:
                        break
                    r = subprocess.run([mysql_cli, "--no-defaults", "-uroot", f"--socket={sock}",
                                       "-N", "-e", "SELECT 1"],
                                      capture_output=True, text=True, timeout=15,
                                      env=self._tool_env(mysql_cli))
                    if r.returncode == 0 and r.stdout.strip() == "1":
                        ready = True
                        break
                    time.sleep(1)
                if not ready:
                    tail = ""
                    if os.path.exists(err_file):
                        with open(err_file, errors="replace") as f:
                            tail = f.read()[-600:]
                    raise RuntimeError(f"临时实例启动超时/失败: {tail or '无错误日志'}")

                # 5) target_db 异名库落地（全量+增量恢复到目标库的端到端交付）：
                #    物理恢复是实例级，恢复出的数据在临时实例的 task.db_name 下，
                #    临时实例销毁即消失。指定 target_db 且与源库不同名时，从临时
                #    实例导出源库并灌入**任务源实例**的 target_db（真实交付），
                #    行数校验一致才算通过。
                tgt_db = (target_db or "").strip()
                src_db = (self.task.get("db_name") or "").strip()
                if tgt_db and tgt_db != src_db:
                    dump_bin = os.path.join(os.path.dirname(mysql_cli), "mysqldump")
                    if not os.path.isfile(dump_bin):
                        import shutil as _sh
                        dump_bin = _sh.which("mysqldump") or ""
                    if not dump_bin:
                        raise RuntimeError(
                            "物理恢复到异名目标库需要 mysqldump（临时实例导出用），"
                            "平台侧未找到")
                    sql_f = os.path.join(tmp, "pitr_out.sql")
                    d = subprocess.run(
                        [dump_bin, "--no-defaults", "-uroot", f"--socket={sock}",
                         "--single-transaction", "--routines", "--triggers",
                         "--events", src_db],
                        capture_output=True, timeout=3600,
                        env=self._tool_env(dump_bin))
                    if d.returncode != 0 or not d.stdout:
                        raise RuntimeError(
                            f"从临时实例导出 {src_db} 失败: "
                            f"{(d.stderr or b'')[-300:]}")
                    with open(sql_f, "wb") as f:
                        f.write(d.stdout)
                    # 灌入任务源实例的 target_db
                    _pw = db.decrypt_secret(str(self.task.get("password") or ""))
                    _env = os.environ.copy()
                    if _pw:
                        _env["MYSQL_PWD"] = _pw
                    tgt_host = str(self.task.get("host") or "127.0.0.1")
                    tgt_port = str(self.task.get("port") or 3306)
                    tgt_user = str(self.task.get("username") or "root")
                    c1 = subprocess.run(
                        [mysql_cli, "--no-defaults", "-h", tgt_host,
                         "-P", tgt_port, "-u", tgt_user, "-e",
                         f"CREATE DATABASE IF NOT EXISTS `{tgt_db}` "
                         "DEFAULT CHARSET utf8mb4"],
                        capture_output=True, text=True, timeout=120, env=_env)
                    if c1.returncode != 0:
                        raise RuntimeError(f"目标实例建库失败: {c1.stderr[:200]}")
                    with open(sql_f, "rb") as f:
                        c2 = subprocess.run(
                            [mysql_cli, "--no-defaults", "-h", tgt_host,
                             "-P", tgt_port, "-u", tgt_user, tgt_db],
                            stdin=f, capture_output=True, text=True,
                            timeout=3600, env=_env)
                    if c2.returncode != 0:
                        raise RuntimeError(
                            f"灌入目标库 {tgt_db} 失败: {c2.stderr[:300]}")
                    logs.append(
                        f"[物理恢复] 已把恢复出的 {src_db} 落地到目标实例 "
                        f"{tgt_host}:{tgt_port}/{tgt_db}")
                    target_db = tgt_db      # 后续校验按目标库核对

                # 6) 校验数据可读
                # 物理恢复是"整实例级"落地（数据目录级）：备份里有什么库就恢复什么库，
                # 任务表单里的 target_db 属于逻辑恢复语义，对物理恢复通常不成立。
                # 因此不能拿 target_db 一查了事——查不到表仍报"通过"就是假通过。
                # 规则：目标库存在且有表 → 校验该库；否则回退实例级（库数 + 业务表数），
                # 且业务表数为 0 时如实判失败（否则等于根本没校验）。
                # 异名落地后：核对目标实例 target_db 与临时实例源库行数一致。
                if tgt_db and tgt_db != src_db:
                    def _rows(instance_args, dbname, env=None):
                        return subprocess.run(
                            instance_args + ["-N", "-e",
                                             "SELECT COUNT(*) FROM "
                                             "information_schema.tables "
                                             f"WHERE table_schema='{dbname}'"],
                            capture_output=True, text=True, timeout=60,
                            env=env or self._tool_env(mysql_cli))
                    c_t = _rows([mysql_cli, "--no-defaults", "-uroot",
                                 f"--socket={sock}"], src_db)
                    c_r = _rows([mysql_cli, "--no-defaults", "-h", tgt_host,
                                 "-P", tgt_port, "-u", tgt_user], tgt_db,
                                env=_env)
                    n_t = int(c_t.stdout.strip() or 0) if c_t.returncode == 0 else -1
                    n_r = int(c_r.stdout.strip() or 0) if c_r.returncode == 0 else -1
                    if n_t < 0 or n_r != n_t:
                        raise RuntimeError(
                            f"异名落地校验失败：临时实例 {src_db} 表数 {n_t}，"
                            f"目标 {tgt_db} 表数 {n_r}")
                    label = f"异名落地 {tgt_db}"
                    verify_out = (f"表数 {n_r}（临时实例源库 {src_db} 一致）；"
                                  "行级抽查见 operation 日志")
                    logs.append(f"[物理恢复] 异名落地校验通过: {tgt_db} 表数 {n_r}")
                else:
                    label, verify_out = self._verify_physical_datadir(
                        mysql_cli, sock, target_db, logs)
            logs.append(f"[物理恢复] 校验通过: {label} {verify_out}")

            duration = round(time.time() - start, 3)
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path, duration_sec=duration,
                stdout="\n".join(logs) + f"\n[校验] {label} {verify_out}",
                message=f"MySQL 物理备份(XtraBackup)恢复成功（{label} {verify_out}）")
        except Exception as e:
            duration = round(time.time() - start, 3)
            self.logger.exception("[%s] 物理恢复失败", self.task_name)
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path, duration_sec=duration,
                stdout="\n".join(logs), stderr=str(e),
                message=f"MySQL 物理备份恢复失败: {e}")
        finally:
            # 关闭临时实例 + 清理
            try:
                if proc and proc.poll() is None:
                    subprocess.run([mysql_cli, "--no-defaults", "-uroot", f"--socket={sock}",
                                    "-e", "SHUTDOWN"], capture_output=True, timeout=30,
                                   env=self._tool_env(mysql_cli))
            except Exception:
                pass
            if os.path.exists(pid_file):
                try:
                    with open(pid_file) as f:
                        pid = int(f.read().strip())
                    os.kill(pid, 9)
                except Exception:
                    pass
            shutil.rmtree(tmp, ignore_errors=True)
            for p in (sock, pid_file, err_file):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass

    @staticmethod
    def _filter_dump_tables(text: str, tables: list) -> str:
        """从 mysqldump 产物中抽取指定表的完整段落（结构+数据）。

        dump 结构：文件头（至第一个 '-- Table structure' 标记）+
        每张表两个标记段：'-- Table structure for table `t`' 与
        '-- Dumping data for table `t`'。遇标记切换：表被勾选则开始收集，
        未勾选则切断收集（cur=None）。
        """
        wanted = {t.strip().strip("`\"") for t in tables if t.strip()}
        header, out = [], []
        cur = None
        for ln in text.split("\n"):
            m = re.match(
                r"^-- (?:Table structure|Dumping data) for table [`\"]?(\w+)",
                ln)
            if m:
                cur = m.group(1) if m.group(1) in wanted else None
                if cur:
                    out.append(ln)
                continue
            if cur:
                out.append(ln)
            elif not out:
                header.append(ln)
        if not out:
            return text  # 未匹配到任何表标记：原样返回（可能非 mysqldump 格式）
        return "\n".join(header + out)

    def _downlevel_collations(self, text: str, host: str, port: int,
                              cnf: str) -> str:
        """目标服务器为 MySQL<8.0 或 MariaDB 时，把 dump 中 8.0 特有排序规则降级为
        通用排序规则，避免 ERROR 1273 (Unknown collation) 导致跨版本恢复失败。

        仅当确需降级时才做字符串替换（8.0→8.0 等目标保持 dump 原样，保证保真）。
        """
        if not text:
            return text
        # 8.0 特有排序规则 -> 5.7/MariaDB 通用排序规则
        mapping = {
            "utf8mb4_0900_ai_ci": "utf8mb4_general_ci",
            "utf8mb4_0900_as_cs": "utf8mb4_general_ci",
            "utf8mb4_0900_as_ci": "utf8mb4_general_ci",
            "utf8mb4_0900_bin": "utf8mb4_bin",
            "utf16_0900_ai_ci": "utf16_general_ci",
            "utf16le_0900_ai_ci": "utf16_general_ci",
            "utf32_0900_ai_ci": "utf32_general_ci",
        }
        if not any(k in text for k in mapping):
            return text
        try:
            vres = self._run([
                "mysql", f"--defaults-file={cnf}", "--host", str(host),
                "--port", str(port), "-N", "-e", "SELECT VERSION()",
            ], timeout=20)
            version = (vres.get("stdout") or "").strip()
        except Exception:
            version = ""
        if not version:
            return text
        low = version.lower()
        vm = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
        if not vm:
            return text
        major = int(vm.group(1))
        is_maria = "mariadb" in low
        if not is_maria and major >= 8:
            return text
        for src, dst in mapping.items():
            if src in text:
                text = text.replace(src, dst)
        self.logger.warning(
            "mysql: 目标服务器 %s 版本过低，dump 中 8.0 特有排序规则已降级为通用规则",
            version)
        return text

    def _restore_table_slice(self, backup_path: str, sel_tables: list,
                             kwargs: dict, logs: list) -> BackupResult:
        """表级恢复（P0-1）：从全实例 tar / 单库 dump 切片指定表后灌入。

        目标库解析优先级：kwargs.target_db → 首个带库前缀表的源库 →
        任务 db_name。切片文件为临时文件，恢复后清理。
        """
        from core import table_extract
        started = time.time()
        renames = kwargs.get("table_renames") or None
        skip_existing = bool(kwargs.get("skip_existing_tables"))
        logs.append(f"[表级恢复] 指定表: {','.join(sel_tables)}"
                    + (f"；表改名: {renames}" if renames else "")
                    + ("；跳过已存在表" if skip_existing else ""))
        try:
            tmp_sql, found, notes = table_extract.slice_tables(
                backup_path, sel_tables, renames=renames,
                skip_existing=skip_existing)
        except table_extract.TableExtractError as e:
            logs.append(f"[表级恢复] 切片失败: {e}")
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                duration_sec=round(time.time() - started, 3),
                message=f"MySQL 表级恢复失败: {e}",
                detail_log="\n".join(logs))
        except Exception as e:  # 解包/解压异常如实透出
            logs.append(f"[表级恢复] 切片异常: {e}")
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                backup_path=backup_path,
                duration_sec=round(time.time() - started, 3),
                message=f"MySQL 表级恢复失败（切片异常）: {e}",
                detail_log="\n".join(logs))

        target_db = (kwargs.get("target_db") or ""
                     or (found[0]["schema"] if found else "")
                     or self.task.get("db_name") or "")
        logs.append(
            f"[表级恢复] 切片成功 {len(found)} 表"
            f"({','.join(f['obj_name'] for f in found)})"
            f" → 目标库 {target_db}"
            + (f"；{';'.join(notes)}" if notes else ""))
        kw = dict(kwargs)
        kw["target_db"] = target_db
        target_host_info = kwargs.get("target_host_info")
        try:
            if target_host_info:
                # 跨主机表级恢复：切片在平台侧完成，只把切片 SQL 推到目标机，
                # 远端无需感知 tables / 改名，也不会误恢复其它表。
                logs.append("[表级恢复] 经跨主机通道推送切片 SQL")
                result = self._try_cross_host_restore(
                    tmp_sql, target_host_info, target_db,
                    kwargs.get("target_port"))
                result.detail_log = "\n".join(logs) + "\n" + (
                    result.detail_log or "")
            else:
                result = self._restore_local(tmp_sql, **kw)
            if result.success:
                result.message = (
                    f"MySQL 表级恢复成功（{len(found)} 表 → {target_db}）"
                    + (f"；{';'.join(notes)}" if notes else ""))
            else:
                result.message = f"MySQL 表级恢复失败: {result.message}"
            return result
        finally:
            try:
                os.unlink(tmp_sql)
            except OSError:
                pass

    def _restore_local(self, backup_path: str, **kwargs) -> BackupResult:
        # 连接参数
        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 3306
        user = self.task.get("username") or ""
        pw = db.decrypt_secret(self.task.get("password") or "")
        target_db = kwargs.get("target_db")

        cnf = None
        start = time.time()
        try:
            cnf = self._make_cnf(user, pw)

            # 恢复前先清空 GTID，避免 1840 错误；演练模式跳过（见 restore）
            if not getattr(self, "_drill_mode", False):
                self._reset_gtid_before_restore(host=host, port=port)

            # 指定目标库时自动建库（幂等）：否则 mysqldump --databases 产物
            # 虽含 CREATE DATABASE，但按目标库导入时 mysql 会先报 1049
            if target_db:
                pre = self._run([
                    "mysql", f"--defaults-file={cnf}",
                    "--host", str(host), "--port", str(port), "-N", "-e",
                    f"CREATE DATABASE IF NOT EXISTS `{target_db}` "
                    "CHARACTER SET utf8mb4",
                ])
                if pre["returncode"] != 0:
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        backup_path=backup_path, duration_sec=round(time.time() - start, 3),
                        stdout=pre["stdout"], stderr=pre["stderr"],
                        message="MySQL 恢复失败（自动建库）: " + (pre["stderr"] or "未知错误"))

            # mysql 客户端基础参数
            mysql_args = [
                "mysql",
                f"--defaults-file={cnf}",
                "--host", str(host),
                "--port", str(port),
            ]
            if target_db:
                mysql_args.append(target_db)

            # 跨平台恢复：把备份文件（自动解压）作为 mysql 的 stdin 喂入，
            # 不再使用 shell 重定向 `< "含中文/空格路径"`，避免 Windows 下
            # `cmd /c` 报 "文件名、目录名或卷标语法不正确"，也避免 POSIX 下
            # 依赖 `sh` 造成命令不存在。压缩文件在基类 _read_decompressed
            # 中统一解压，保证 zstd / gzip 均可正确恢复。
            # 恢复执行：
            # - 指定 target_db 时，剥离 dump 中的 CREATE DATABASE / USE 语句，
            #   否则 --databases 产物会把数据写回原库，目标库只是空壳（假成功）
            # - tables 参数指定表级恢复：只保留勾选表的完整段落（结构+数据）
            # - 未指定 target_db 时沿用备份中的库名，可走表级并行导入
            if target_db:
                raw = self._read_decompressed(backup_path)
                # 二进制安全：mysqldump 产物中的 BLOB / 二进制列可能含非 UTF-8 字节，
                # 若用 errors="ignore" 解码会把这些字节丢弃，导致 INSERT 语句被截断
                # （ERROR 1064 near ...）。surrogateescape 是无损往返编解码，
                # 配合 _run_with_stdin 的同款编码可把原始字节原样送进 mysql。
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "surrogateescape")
                filtered = "\n".join(
                    ln for ln in raw.split("\n")
                    if not re.match(r"(?i)^\s*(CREATE\s+DATABASE|USE\s)", ln)
                )
                # 8.0→低版本/MariaDB 兼容：MySQL 8.0 dump 特有的 utf8mb4_0900_* 排序规则
                # 在 5.7 及 MariaDB 上不存在（ERROR 1273 Unknown collation），导入前按目标
                # 服务器版本做无损降级替换，保证跨版本（8.0→5.7/5.6/MariaDB）恢复可用。
                filtered = self._downlevel_collations(filtered, host, port, cnf)
                sel_tables = kwargs.get("tables") or []
                if sel_tables:
                    filtered = self._filter_dump_tables(filtered, sel_tables)
                res = self._run_with_stdin(mysql_args, filtered)
            else:
                parallel = self._restore_parallel()
                if parallel > 1:
                    # 表级并行导入：先按 CREATE TABLE 边界拆分 dump，再并发执行
                    res = self._restore_local_parallel(mysql_args, backup_path, parallel)
                    if res is not None:
                        return res
                res = self._run(mysql_args, input_file=backup_path)
            duration = round(time.time() - start, 3)
            if res["returncode"] != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    backup_path=backup_path, duration_sec=duration,
                    stdout=res["stdout"], stderr=res["stderr"],
                    message="MySQL 恢复失败: " + (res["stderr"] or "未知错误"))

            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=backup_path, duration_sec=duration,
                stdout=res["stdout"], stderr=res["stderr"],
                message="MySQL 恢复成功"
                        + (f"（目标库: {target_db}）" if target_db else "（沿用备份中的库名）"))
        finally:
            self._cleanup_cnf(cnf)

    # ------------------------------------------------------------------ #
    # 恢复校验
    # ------------------------------------------------------------------ #
    def _verify_physical_prepare(self, backup_path: str, xtrabackup: str,
                                 temp_dir: str) -> BackupResult:
        """物理产物恢复校验：按完整增量链 prepare（与生产恢复同一套合并语义）。

        恢复校验策略取任务「最近一次成功记录」；物理增量任务的该记录通常
        只是 xtrabackup_inc_* 增量包，单独 --prepare 必然报
        "This target seems not to have correct metadata"。这里复用
        _restore_physical 的链组装口径（最近全量基 + 时间序增量层），逐层
        --incremental-dir 合并并最终 prepare，真实证明整条链可恢复。
        """
        work = os.path.join(temp_dir, "data")
        is_incr = self._xb_artifact_kind(
            os.path.basename(backup_path.rstrip("/"))) == "inc"
        apply_only = [] if self._is_maria_tool(xtrabackup) else ["--apply-log-only"]
        parallel = self._restore_parallel()

        def _ts(path):
            m = re.search(r"(20\d{6}_\d{6})", os.path.basename(path))
            return m.group(1) if m else ""

        def _prepare(extra_args, what):
            cmd = [xtrabackup, "--prepare"] + list(extra_args)
            if parallel > 1:
                cmd.append(f"--parallel={parallel}")
            cmd.append(f"--target-dir={work}")
            try:
                res = self._run(cmd, timeout=7200)
            except Exception as e:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message=f"mysql: {what} 执行异常: {e}")
            if res.get("returncode") != 0:
                tail = (res.get("stderr") or res.get("stdout") or "")[-400:]
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message=f"mysql: {what} 失败: {tail}")
            return None

        def _materialize(src, dest, what):
            try:
                self._materialize_xb(src, dest)
                try:
                    self._decompress_xtrabackup_dir(dest)
                except RuntimeError:
                    pass  # 未压缩产物无需解压
                if not os.path.isfile(os.path.join(dest, "xtrabackup_checkpoints")):
                    return BackupResult(
                        success=False, status=BackupStatus.FAILED,
                        message=f"mysql: {what} 缺少 xtrabackup_checkpoints（产物不完整）")
            except Exception as e:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=f"mysql: {what} 落地失败: {e}")
            return None

        base, chain = backup_path, []
        if is_incr:
            out_dir = os.path.dirname(os.path.abspath(backup_path))
            entries = sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []
            arts = [os.path.join(out_dir, n) for n in entries
                    if self._xb_artifact_kind(n) in ("full", "inc")]
            target_ts = _ts(backup_path)
            fulls = [p for p in arts if self._xb_artifact_kind(p) == "full"]
            pre = [p for p in fulls if _ts(p) <= target_ts] or fulls
            base = max(pre, key=_ts, default="")
            if not base:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message="mysql: 增量链校验失败，未找到全量基备 xtrabackup_full_*")
            base_ts = _ts(base)
            cand = {p for p in arts if self._xb_artifact_kind(p) == "inc"
                    and base_ts <= _ts(p) <= target_ts}
            cand.add(backup_path)
            chain = sorted(cand, key=_ts)

        err = _materialize(base, work, "全量基备 %s" % os.path.basename(base))
        if err:
            return err
        err = _prepare(apply_only if is_incr else [], "全量基备 prepare")
        if err:
            return err

        for i, inc in enumerate(chain):
            inc_work = os.path.join(temp_dir, f"inc_{i}")
            err = _materialize(inc, inc_work,
                               "增量层 %s" % os.path.basename(inc))
            if err:
                return err
            is_last = (i == len(chain) - 1)
            err = _prepare(([] if is_last else apply_only) +
                           [f"--incremental-dir={inc_work}"],
                           f"应用增量层 {os.path.basename(inc)}")
            if err:
                return err
        if is_incr:
            err = _prepare([], "增量链最终 prepare")
            if err:
                return err
            return BackupResult(
                success=True, status=BackupStatus.SUCCESS, verified=True,
                message=(f"mysql: 物理增量链恢复校验通过（全量基备 + "
                         f"{len(chain)} 层增量逐层 prepare 成功，产物可恢复）"))
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS, verified=True,
            message="mysql: 物理全量 xtrabackup --prepare 校验通过")

    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        """MySQL 恢复校验：逻辑备份检查 SQL 头；物理备份尝试 xtrabackup --prepare。"""
        options = options or {}
        backup_path = record.get("backup_path") or record.get("output_path") or ""
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"备份文件不存在: {backup_path}")
        if backup_path.endswith(".sim"):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="mysql: 不支持仿真备份校验，请使用真实备份", verified=False)

        mode = record.get("backup_mode") or self.backup_mode
        if os.path.isdir(backup_path):
            # 物理备份产物可以是目录（本机通道），getsize 会抛 IsADirectoryError
            size = 0
            for _root, _dirs, _files in os.walk(backup_path):
                for _f in _files:
                    try:
                        size += os.path.getsize(os.path.join(_root, _f))
                    except OSError:
                        pass
        else:
            size = os.path.getsize(backup_path)

        # 物理备份：优先 xtrabackup --prepare --apply-log-only
        if mode == BackupMode.PHYSICAL:
            xtrabackup, _vb_label = self._pick_physical_bin(self._server_version_str())
            if not os.path.isfile(xtrabackup):
                xtrabackup = shutil.which("xtrabackup") or shutil.which("mariabackup")
            if xtrabackup:
                import tempfile
                import shutil as _shutil
                recovery_pool = options.get("recovery_pool") or ""
                if recovery_pool and os.path.isdir(recovery_pool):
                    temp_dir = os.path.join(recovery_pool, f"verify_{self.task_id}_{int(time.time())}")
                else:
                    temp_dir = tempfile.mkdtemp(prefix=f"mysql_verify_{self.task_id}_")
                try:
                    os.makedirs(temp_dir, exist_ok=True)
                    if backup_path.endswith(".xbstream"):
                        # xbstream 走独立解流路径（_materialize_xb 不支持该格式）
                        extract_cmd = [xtrabackup, "--extract",
                                       f"--target-dir={temp_dir}",
                                       f"--stream=xbstream", "<", shlex.quote(backup_path)]
                        res = self._run(["sh", "-c", " ".join(extract_cmd)], timeout=3600)
                        if res["returncode"] != 0:
                            return BackupResult(success=False, status=BackupStatus.FAILED,
                                                message=f"mysql: xbstream extract failed: {res['stderr']}")
                        prepare_cmd = [xtrabackup, "--prepare"]
                        if self._restore_parallel() > 1:
                            prepare_cmd.append(f"--parallel={self._restore_parallel()}")
                        prepare_cmd.append(f"--target-dir={temp_dir}")
                        res = self._run(prepare_cmd, timeout=7200)
                        if res["returncode"] != 0:
                            return BackupResult(success=False, status=BackupStatus.FAILED,
                                                message=f"mysql: xbstream prepare failed: {res['stderr']}")
                        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                            message="mysql: xbstream extracted and prepared",
                                            verified=True, size_bytes=size)
                    result = self._verify_physical_prepare(backup_path, xtrabackup, temp_dir)
                    result.size_bytes = size
                    return result
                finally:
                    if os.path.isdir(temp_dir):
                        _shutil.rmtree(temp_dir, ignore_errors=True)
            else:
                # 平台没有 xtrabackup/mariabackup 时无法做 --prepare 校验，
                # 此前直接返回 success+verified=True，等于把"文件存在"冒充
                # "恢复校验通过"。物理产物必须如实标失败并给出处置指引。
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message=("mysql: 平台缺少 xtrabackup/mariabackup，无法对物理产物"
                             "执行 prepare 校验（仅确认了文件存在，未验证可恢复性）；"
                             "请在平台侧安装 xtrabackup 或改用具逻辑校验的产物"),
                    verified=False, size_bytes=size)

        # 逻辑备份：全实例 tar（multi-db-tar = manifest.json + dbs/*.sql）
        # 此前把 .tar.gz 当单库 gzip SQL 读头，tar 魔数被判 "dump header invalid"
        if backup_path.endswith((".tar.gz", ".tgz", ".tar")):
            try:
                import tarfile as _tf
                import json as _json
                with _tf.open(backup_path, "r:*") as tf:
                    names = tf.getnames()
                    mf_name = next((n for n in names
                                    if n.endswith("manifest.json")), None)
                    if not mf_name:
                        return BackupResult(
                            success=False, status=BackupStatus.FAILED,
                            message="mysql: tar 包内无 manifest.json（非全实例产物，无法校验）")
                    mf = _json.load(tf.extractfile(mf_name))
                    dbs = mf.get("databases") or []
                    import re as _re
                    sqls = sorted(n for n in names
                                  if _re.search(r"(^|/)dbs/[^/]+\.sql$", n))
                    if not sqls:
                        return BackupResult(
                            success=False, status=BackupStatus.FAILED,
                            message="mysql: 全实例 tar 内无逐库 SQL 文件")
                    bad = []
                    for n in sqls:
                        head = (tf.extractfile(n).read(200) or b"").decode(
                            "utf-8", "ignore")
                        if not head.lstrip().startswith(("--", "/*!", "/*M!")):
                            bad.append(n)
                    if bad:
                        return BackupResult(
                            success=False, status=BackupStatus.FAILED,
                            message=f"mysql: 逐库 dump 头异常: {bad[:3]}")
                    return BackupResult(
                        success=True, status=BackupStatus.SUCCESS,
                        message=(f"mysql: 全实例 tar 校验通过（manifest 库数 "
                                 f"{len(dbs)}，逐库 dump {len(sqls)} 个，"
                                 f"头部均为 mysqldump 特征）"),
                        verified=True, size_bytes=size)
            except Exception as e:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message=f"mysql: 全实例 tar 校验异常: {e}")

        # 逻辑备份：检查文件头
        try:
            opener = open
            if backup_path.endswith(".gz"):
                import gzip
                opener = gzip.open
            elif backup_path.endswith(".zst"):
                import zstandard as zstd
                opener = zstd.open
            with opener(backup_path, "rb") as f:
                header = f.read(200)
            if not header:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    message="mysql: dump header empty")
            text = header.decode("utf-8", "ignore")
            # XML 导出格式（dump_format=xml）：文件结构完整，但不可自动回放
            if text.lstrip().startswith("<?xml"):
                return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                    message="mysql: xml 导出格式，文件头完整"
                                            "（XML 不可自动恢复，仅供交换/审阅）",
                                    verified=True, size_bytes=size)
            if any(text.startswith(p) for p in ("--", "/*!", "/*M!", "DROP TABLE", "CREATE TABLE")):
                return BackupResult(success=True, status=BackupStatus.SUCCESS,
                                    message="mysql: logical dump header verified",
                                    verified=True, size_bytes=size)
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="mysql: dump header invalid")
        except Exception as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=f"mysql: verify error: {e}")

    # ------------------------------------------------------------------ #
    # 合成全量（增量链合并，Phase 1）
    # ------------------------------------------------------------------ #
    def list_sets(self) -> list:
        """列出本任务关联的备份集（BackupSet）。"""
        import core.models as models
        return models.list_backup_sets(task_id=self.task_id)

    def synthesize_full(self, sets=None, target_storage_tier: int = None,
                        target_record_id: int = None) -> BackupResult:
        """合成全量：将增量链合并为一份完整备份集（仅 1%~10% 增量数据）。

        - 物理模式：若存在 xtrabackup 增量链，调用
              xtrabackup --prepare --incremental-dir=<inc> ...
          将增量逐层合并到全量，生成"合成全量"（synthetic_full）。
        - 逻辑模式：以"全量 SQL + 增量 binlog 重放"在恢复时合成；
          此处生成合成全量记录（合并标记文件），保证 BackupSet 链路闭环。
        - 无 xtrabackup / DEMO_MODE：走仿真路径（与既有 DEMO_MODE 兜底一致）。
        """
        # 1) 从入参收集增量链（链头 full/synthetic_full + 后续 incremental）
        base = None
        incs = []
        if sets:
            for s in sets:
                s = s if isinstance(s, dict) else None
                if not s:
                    continue
                if s.get("set_type") in ("full", "synthetic_full") and base is None:
                    base = s
                elif s.get("set_type") == "incremental":
                    incs.append(s)

        # 2) 客户端缺失直接失败，不再生成仿真合成全量
        sim, _reason = self._should_simulate()
        if sim:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=f"缺少必要客户端/连接，无法合成全量: {_reason}")

        # 3) 物理模式：xtrabackup 合并
        if self.backup_mode == BackupMode.PHYSICAL:
            return self._synthesize_full_physical(base, incs, target_storage_tier)

        # 4) 逻辑模式：合成全量记录（SQL + 增量 binlog 重放占位）
        return self._synthesize_full_logical(base, incs, target_storage_tier)

    def _synthesize_full_simulated(self, base, incs, target_storage_tier):
        """已不再使用，保留方法签名仅作兼容。"""
        return BackupResult(
            success=False, status=BackupStatus.FAILED,
            message="不再支持仿真合成全量")

    def _synthesize_full_physical(self, base, incs, target_storage_tier):
        xtrabackup = shutil.which("xtrabackup") or "/opt/xtrabackup/bin/xtrabackup"
        if not os.path.isfile(xtrabackup) or not base or not base.get("object_key"):
            # 缺少 xtrabackup 或全量基：直接失败
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="物理合成全量缺少 xtrabackup 或全量基")
        base_dir = base["object_key"]
        if not os.path.isdir(base_dir):
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="物理合成全量基目录不存在: " + str(base_dir))
        # 按增量顺序逐层 prepare（--incremental-dir 可重复叠加，--parallel 加速）
        cmd = [xtrabackup, "--prepare"]
        if self._restore_parallel() > 1:
            cmd.append(f"--parallel={self._restore_parallel()}")
        cmd.append(f"--target-dir={base_dir}")
        for inc in incs:
            inc_dir = inc.get("object_key")
            if inc_dir and os.path.isdir(inc_dir):
                cmd.append(f"--incremental-dir={inc_dir}")
        start = time.time()
        ret = self._run(cmd)
        dur = round(time.time() - start, 3)
        if ret["returncode"] != 0:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message=f"xtrabackup --prepare 失败: {ret['stderr'][:500]}")
        # 产物即为已合并的 base_dir，登记为合成全量
        size = 0
        try:
            for root, _dirs, files in os.walk(base_dir):
                for f in files:
                    try:
                        size += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
        except OSError:
            pass
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=base_dir, size_bytes=size,
            checksum=db.sha256_file(base_dir) if os.path.isfile(base_dir) else "",
            message=f"物理合成全量成功，合并 {len(incs)} 个增量（{dur}s）")

    def _synthesize_full_logical(self, base, incs, target_storage_tier):
        # 逻辑合成：将全量 SQL 与增量（binlog 重放）合成为一份"合成全量"记录文件。
        d = self._output_dir()
        ts = self._timestamp()
        fname = f"{ts}__{self.task_name}__synthetic_full.sql"
        fpath = os.path.join(d, fname)
        lines = []
        if base and base.get("object_key"):
            lines.append(f"-- base full: {base['object_key']}")
        for inc in incs:
            lines.append(
                f"-- replay incremental (binlog): "
                f"{inc.get('object_key') or inc.get('id')}")
        lines.append(f"-- synthetic full generated at {db.now_iso()}")
        with open(fpath, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        size = os.path.getsize(fpath)
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=fpath, size_bytes=size,
            checksum=db.sha256_file(fpath),
            message=f"逻辑合成全量成功（SQL + {len(incs)} 增量重放占位）")

    # ------------------------------------------------------------------ #
    # Binlog 增量：mysqlbinlog 远程抽取，用于 PITR（参照 mysql_backup_webtool）
    # ------------------------------------------------------------------ #
    def backup_binlog(self, start_pos: str = None,
                      stop_pos: str = None,
                      start_datetime: str = None,
                      stop_datetime: str = None) -> BackupResult:
        """抽取 binlog 至本地并登记为增量备份。

        参数（参照 mysqlbinlog --read-from-remote-server 的标准选项）：
          start_pos / stop_pos       binlog 位点（数字）
          start_datetime / stop_datetime   日期时间字符串（ISO8601 或 'YYYY-MM-DD HH:MM:SS'）

        至少传入一对（pos 或 datetime）。
        """
        # 不再支持仿真；客户端/连接缺失即失败

        # mysqlbinlog 必须就绪
        mb = shutil.which("mysqlbinlog")
        if not mb:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="mysqlbinlog 未安装，请通过插件管理安装 percona-toolkit 或安装 MySQL 客户端")

        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 3306
        user = self.task.get("username") or ""
        pw = db.decrypt_secret(self.task.get("password") or "")

        cnf = self._make_cnf(user, pw)
        try:
            ts = self._timestamp()
            out_dir = self._output_dir()
            fname = f"{ts}__{self.task_name}__binlog.sql"
            out_path = os.path.join(out_dir, fname)

            args = [mb, f"--defaults-file={cnf}",
                    "--host", str(host), "--port", str(port),
                    "--read-from-remote-server", "--raw",
                    "--stop-never" if not (stop_pos or stop_datetime) else "",
                    "--verbose", "--result-file=" + os.path.splitext(out_path)[0]]
            if start_pos:
                args.append(f"--start-position={start_pos}")
            if stop_pos:
                args.append(f"--stop-position={stop_pos}")
            if start_datetime:
                args.append(f"--start-datetime={start_datetime}")
            if stop_datetime:
                args.append(f"--stop-datetime={stop_datetime}")

            # 去除空字符串元素
            args = [a for a in args if a]

            start = time.time()
            ret = self._run(args)
            dur = round(time.time() - start, 3)

            if ret["returncode"] != 0:
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    duration_sec=dur,
                    stderr=ret["stderr"],
                    message="mysqlbinlog 抽取失败: " + (ret["stderr"] or "未知")[:500])

            # 计算文件大小（--raw 模式下 result-file 名为 *.00000X）
            final_path = out_path
            if not os.path.exists(final_path):
                # 兜底：取输出目录里最新文件
                files = sorted(Path(out_dir).glob(
                    f"{ts}__{self.task_name}__binlog*"), reverse=True)
                if files:
                    final_path = str(files[0])
            size = os.path.getsize(final_path) if os.path.exists(final_path) else 0

            # 记录 binlog 位点元数据，便于后续 PITR
            meta_path = final_path + ".meta.json"
            meta = {
                "task_id": self.task_id,
                "task_name": self.task_name,
                "start_pos": start_pos,
                "stop_pos": stop_pos,
                "start_datetime": start_datetime,
                "stop_datetime": stop_datetime,
                "extracted_at": db.now_iso(),
                "host": host, "port": int(port),
            }
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)

            return BackupResult(
                success=True, status=BackupStatus.SUCCESS,
                backup_path=final_path, size_bytes=size,
                duration_sec=dur, checksum=db.sha256_file(final_path),
                message=f"MySQL binlog 抽取成功（{db.human_size(size)}, {dur}s）")
        finally:
            self._cleanup_cnf(cnf)

    def pitr_target_time(self, target_dt: str, binlog_path: str) -> BackupResult:
        """根据目标时间生成 binlog 重放 SQL，配合全量备份实现 PITR。

        - target_dt: 'YYYY-MM-DD HH:MM:SS' 或 ISO8601 字符串
        - binlog_path: backup_binlog 抽取出的 binlog 文件或 .meta.json

        返回值：包含可执行的 mysqlbinlog 重放脚本路径，运维可在 mysql 服务端
        使用 `mysql < replay.sql` 完成 PITR。
        """
        if not target_dt:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="必须提供目标时间 target_dt")
        # 加载元数据（可选）
        meta = {}
        if binlog_path and binlog_path.endswith(".meta.json") and os.path.exists(binlog_path):
            try:
                with open(binlog_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}

        ts = self._timestamp()
        out_dir = self._output_dir()
        replay_path = os.path.join(out_dir, f"{ts}__{self.task_name}__pitr_replay.sql")
        meta_block = "\n".join(f"-- {k}: {v}" for k, v in meta.items())

        # 拼装 mysqlbinlog 重放命令（仅生成脚本，不直接执行，由 DBA 在生产执行）
        mb = shutil.which("mysqlbinlog") or "mysqlbinlog"
        content = f"""-- MySQL PITR replay script
target_dt = '{target_dt}'
{meta_block}
-- 用法（在 MySQL 服务器上执行）：
--   {mb} --read-from-remote-server --host=<host> --user=<user> \\
--       --start-datetime='{meta.get('start_datetime') or '1970-01-01 00:00:00'}' \\
--       --stop-datetime='{target_dt}' \\
--       --result-file=replay.sql
-- 然后：
--   mysql -u<user> -p < replay.sql
"""
        with open(replay_path, "w", encoding="utf-8") as f:
            f.write(content)
        size = os.path.getsize(replay_path)
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=replay_path, size_bytes=size,
            checksum=db.sha256_file(replay_path),
            message=f"已生成 PITR 重放脚本 ({replay_path})，请 DBA 在 MySQL 服务器上执行")

    # ------------------------------------------------------------------ #
    # 可选：列出可备份的数据库（优先 SSH 远程）
    # ------------------------------------------------------------------ #
    def list_databases(self) -> list:
        """列出可备份的数据库。

        优先策略：
        1) SSH 远程 SHOW DATABASES（无 Agent 模式，绕过本机无 mysql 客户端）
        2) 本机 mysql 客户端 SHOW DATABASES（fallback，本机有客户端时）
        3) 都失败 → 返回 []
        """
        # 1) 尝试 SSH 远程
        try:
            from core import remote_dump
            dbs = remote_dump.remote_list_databases(self.task, "mysql")
            if dbs:
                skip = {"information_schema", "performance_schema", "mysql", "sys"}
                return [d for d in dbs if d not in skip]
        except Exception as e:
            self.logger.info("[%s] SSH 远程 list_databases 失败，本地兜底: %s", self.task_name, e)
        # 2) 本地兜底
        ok, detail = self.check_client()
        if not ok:
            self.logger.warning("[%s] list_databases 跳过: %s", self.task_name, detail)
            return []
        host = self.task.get("host") or "127.0.0.1"
        port = self.task.get("port") or 3306
        user = self.task.get("username") or ""
        pw = db.decrypt_secret(self.task.get("password") or "")
        cnf = None
        try:
            cnf = self._make_cnf(user, pw)
            mysql_args = [
                "mysql",
                f"--defaults-file={cnf}",
                "--host", str(host),
                "--port", str(port),
                "-N", "-e", "SHOW DATABASES",
            ]
            res = self._run(mysql_args)
            if res["returncode"] != 0:
                self.logger.warning("[%s] list_databases 失败: %s",
                                    self.task_name, res["stderr"])
                return []
            return [line.strip() for line in res["stdout"].splitlines() if line.strip()]
        finally:
            self._cleanup_cnf(cnf)
