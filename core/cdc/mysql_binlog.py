# -*- coding: utf-8 -*-
"""
MySQL / MariaDB binlog 流式捕获守护。

实现方式（优先级从高到低）：

1. **mysqlbinlog --read-from-remote-server --raw --stop-never**（首选）
   官方客户端伪装成从库持续拉取 binlog，原样落盘到 ``live/``，
   段完整性由 binlog 轮转天然保证（旧文件不再被写）。
2. **python-mysql-replication**（可选依赖 ``mysql-replication``）
   仅在 mysqlbinlog 缺失但 Python 包存在时用于**位点探测**，
   不作为主捕获路径（纯 Python 解析吞吐不足以承担生产日志量）。

不满足条件时由 :mod:`core.cdc` 工厂降级到
:class:`core.cdc.simulated.SimulatedCDCDaemon`。

安全：密码一律经 ``MYSQL_PWD`` 环境变量传递，绝不出现在命令行（会被 ps 看到）。
"""
from __future__ import annotations

import glob as _glob
import hashlib
import os
import re
import shutil
import signal
import subprocess
import time
from typing import Dict, List, Optional, Tuple

import config
import core.db as db

from .base import CDCDaemon

# 形如 mysql-bin.000007 的 binlog 文件名
_BINLOG_NAME_RE = re.compile(r"^(?P<stem>.+)\.(?P<num>\d{6,})$")

# mysqlbinlog --raw 在「从未封口文件的中间位点续传」时，无法确定完整文件身份，
# 会把段落成 ``<stem>.<unix 时间戳>.<序号>``（实测 mysql-bin.1796383366.000096）。
# 这种名字若直接入账，恢复链会因「binlog 文件序号不连续」整体不可用，
# 因此封存前必须归一为标准名 ``<stem>.<序号>``。
_TS_SEG_RE = re.compile(r"^(?P<stem>.+?)\.(?P<ts>\d{10,})\.(?P<seq>\d{6,})$")

# mysql 客户端候选目录（离线环境不依赖 PATH；与 base._COMMON_TOOL_DIR_GLOBS 同源思路）
_MYSQL_CLIENT_CANDIDATES = (
    "/opt/mysql*/bin/mysql", "/usr/local/mysql*/bin/mysql",
    "/usr/local/bin/mysql", "/usr/bin/mysql", "/opt/mysql840b/bin/mysql",
)


def _resolve_mysql_client() -> str:
    """解析平台侧 mysql 客户端：PATH → 常见安装目录 glob。"""
    found = shutil.which("mysql")
    if found:
        return found
    import glob as _glob
    for pattern in _MYSQL_CLIENT_CANDIDATES:
        for cand in sorted(_glob.glob(pattern)):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return ""


def check_binlog_ready(task: dict) -> Dict:
    """MySQL/MariaDB 实时任务开启前预检：log_bin 是否开启、binlog_format
    是否 ROW、位点是否可取。错误前置——此前用户只能等 worker 启动失败
    （"无法获取源库当前 binlog 位点"）才在日志里发现。

    Returns:
        {"ok": bool, "level": "pass|fail|warn", "message": str, "detail": {...}}
    """
    host = str(task.get("host") or "127.0.0.1")
    port = int(task.get("port") or 3306)
    user = str(task.get("username") or "root")
    try:
        import core.db as _db
        pw = _db.decrypt_secret(str(task.get("password") or ""))
    except Exception:  # noqa: BLE001
        pw = str(task.get("password") or "")

    detail = {"host": host, "port": port}
    mysql_bin = _resolve_mysql_client()
    if not mysql_bin:
        return {"ok": False, "level": "fail",
                "message": "平台未找到 mysql 客户端（PATH 与常见安装目录均已探测）",
                "detail": detail}
    env = os.environ.copy()
    if pw:
        env["MYSQL_PWD"] = pw
    cmd = [mysql_bin, "--no-defaults", "-h", host, "-P", str(port),
           "-u", user, "-N", "-e",
           "SHOW VARIABLES WHERE Variable_name IN "
           "('log_bin','binlog_format')"]
    try:
        out = subprocess.run(cmd, env=env, capture_output=True, text=True,
                             timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "level": "fail",
                "message": f"无法连接源库探测 binlog 配置: {exc}",
                "detail": detail}
    if out.returncode != 0:
        return {"ok": False, "level": "fail",
                "message": f"源库连接失败: {(out.stderr or '')[:200]}",
                "detail": detail}
    vars_ = {}
    for line in (out.stdout or "").splitlines():
        parts = line.strip().split("\t")
        if len(parts) >= 2:
            vars_[parts[0]] = parts[1]
    detail["variables"] = vars_
    log_bin = (vars_.get("log_bin") or "").upper()
    fmt = (vars_.get("binlog_format") or "").upper()
    if log_bin in ("OFF", "0", "FALSE", ""):
        return {"ok": False, "level": "fail",
                "message": ("源库未开启 binlog（log_bin=OFF）。请在 my.cnf 配置 "
                            "log_bin=mysql-bin 并重启实例后重试；未开启 binlog "
                            "无法提供实时备份与时间点恢复"),
                "detail": detail}
    if fmt and fmt not in ("ROW",):
        return {"ok": True, "level": "warn",
                "message": (f"binlog_format={fmt}（建议 ROW）：非 ROW 格式下"
                            "binlog 捕获按语句回放，跨时区/不确定性语句有恢复"
                            "偏差风险"),
                "detail": detail}
    return {"ok": True, "level": "pass",
            "message": "binlog 已开启且格式为 ROW", "detail": detail}


def _import_mysql_replication():
    """惰性导入 ``mysql-replication``（可选依赖）。

    Returns:
        ``(BinLogStreamReader | None, 原因)``。
    """
    try:
        from pymysqlreplication import BinLogStreamReader  # type: ignore
        return BinLogStreamReader, ""
    except ImportError as exc:
        return None, f"mysql-replication 未安装（{exc}）"
    except Exception as exc:  # pragma: no cover —— 保护性兜底
        return None, f"mysql-replication 导入失败: {exc}"


class MySQLBinlogDaemon(CDCDaemon):
    """MySQL / MariaDB 的 binlog 持续捕获守护。"""

    engine_key = "mysql_binlog"
    display_name = "MySQL binlog 流式捕获"
    required_clients = ["mysqlbinlog"]
    is_simulated = False
    seal_all_immediately = False

    def __init__(self, task: dict, rt_config, repo, logger=None) -> None:
        super().__init__(task, rt_config, repo, logger=logger)
        self.port = int(self.task.get("port") or 3306)
        self.username = self.task.get("username") or "root"
        # server-id 必须与源库及其它从库不同，用 task_id 偏移保证进程内唯一
        self.server_id: int = 100000 + (self.task_id % 100000)
        self.position.setdefault("binlog_file", "")
        self.position.setdefault("binlog_pos", 4)

    # ------------------------------------------------------------------
    # 能力探测
    # ------------------------------------------------------------------
    #: 解析到的 mysqlbinlog 绝对路径（None=未解析）
    _BIN: Optional[str] = None
    _BIN_META: str = ""

    @classmethod
    def _resolve_bin(cls) -> str:
        """解析 mysqlbinlog：优先 MySQL 官方版，其次 PATH。

        为什么必须区分风味：MariaDB 的 ``mysqlbinlog``（Ver 3.4，平台
        /usr/bin 就是它）读 MySQL 8.0 的 binlog 会直接报
        "Master reported unrecognized MySQL version '8.0.42'"，进程退出、
        守护显示 running 却 **0 字节捕获**——表面健康、实际没有保护
        （2026-11-29 170 真机实测）。
        """
        if cls._BIN is not None:
            return cls._BIN
        cands = []
        for pat in ("/opt/mysql*/bin/mysqlbinlog",
                    "/usr/local/mysql*/bin/mysqlbinlog",
                    "/opt/mariadb*/bin/mysqlbinlog",
                    "/usr/local/mariadb*/bin/mysqlbinlog",
                    "/usr/bin/mysqlbinlog", "/usr/local/bin/mysqlbinlog"):
            cands.extend(sorted(_glob.glob(pat)))
        w = shutil.which("mysqlbinlog")
        if w:
            cands.append(w)
        seen, best = set(), ""
        for path in cands:
            if path in seen or not os.path.isfile(path):
                continue
            seen.add(path)
            try:
                out = subprocess.run([path, "--version"], capture_output=True,
                                     text=True, timeout=10).stdout or ""
            except Exception:     # noqa: BLE001
                continue
            cls._BIN_META = out.strip().splitlines()[0][:120] if out else ""
            # 风味判定：MySQL 官方 mysqlbinlog 的版本号 >= 8.x（5.7 为 5.x），
            # MariaDB 的 mysqlbinlog 版本号是 3.x/4.x 且不一定打印 "MariaDB"
            # （平台 /usr/bin 的 "Ver 3.4" 就是 MariaDB，直接读 MySQL 8 binlog 会失败）。
            _m = re.search(r"Ver\s+(\d+)\.", out)
            _major = int(_m.group(1)) if _m else 0
            if "MariaDB" not in out and _major >= 6:
                cls._BIN = path
                return path
            if not best:
                best = path
        cls._BIN = best
        return best

    #: 源库主版本缓存（host,port）→ major
    _SRV_VER: Dict[Tuple, int] = {}

    @classmethod
    def _server_major(cls, task: dict) -> int:
        key = (str(task.get("host") or ""), int(task.get("port") or 3306))
        if key in cls._SRV_VER:
            return cls._SRV_VER[key]
        major = 0
        try:
            import pymysql
            conn = pymysql.connect(host=key[0], port=key[1],
                                   user=task.get("username") or "root",
                                   password=task.get("password") or "",
                                   connect_timeout=3, read_timeout=3)
            try:
                major = int(str(conn.get_server_info() or "0").split(".")[0])
            finally:
                conn.close()
        except Exception:      # noqa: BLE001 —— 探测失败不拦截
            major = 0
        cls._SRV_VER[key] = major
        return major

    @classmethod
    def is_available(cls, task: dict) -> Tuple[bool, str]:
        """mysqlbinlog 可用 + **风味匹配** + 主机信息齐全时才可用。"""
        # 先解析（同时填充版本元信息），否则下面的风味判断拿不到 _BIN_META
        if not cls._resolve_bin():
            return False, "缺少客户端工具: mysqlbinlog"
        ok, reason = cls.check_client()
        if not ok:
            return False, reason
        if not (task or {}).get("host"):
            return False, "任务未配置数据库主机"
        want = ("mariadb" if (task.get("db_type") or "").lower() == "mariadb"
                else "mysql")
        _m = re.search(r"Ver\s+(\d+)\.", cls._BIN_META or "")
        _major = int(_m.group(1)) if _m else 0
        got = ("mariadb" if ("MariaDB" in (cls._BIN_META or "")
                             or (0 < _major < 6)) else "mysql")
        # MariaDB 客户端读 MySQL 5.7 binlog 通常可用，只有 MySQL 8.x 会因
        # 版本识别失败（"unrecognized MySQL version '8.0.42'"）→ 仅 8.x 拦截，
        # 避免把本来能用的 5.7 现场一刀切禁掉。探测失败不拦截（宁放过不误杀）。
        if want != got:
            _srv = cls._server_major(task)
            if not (want == "mysql" and got == "mariadb" and _srv and _srv >= 8):
                return True, ""
            return False, (
                "平台 mysqlbinlog 为 %s（%s），无法读取 %s 源库的 binlog；"
                "请安装 %s 官方 mysqlbinlog，或对该任务设置 "
                "extra_options.rt_transport=agent 走服务器自带 mysql 客户端通道"
                % (got, cls._BIN_META or "版本未知", want, want))
        return True, ""

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> bool:
        """拉起 mysqlbinlog 持续拉流子进程。"""
        state = {}
        try:
            state = self.repo.load_state() or {}
        except Exception:
            state = {}
        # 先清孤儿，否则源库会以「same server_id」拒绝新连接（服务重启后必现）
        try:
            self._kill_orphan_streams()
        except Exception as exc:        # noqa: BLE001
            self.logger.debug("[rt.cdc] task=%s 孤儿清理跳过: %s",
                              self.task_id, exc)
        self.resume_from(state)

        start_file = str(self.position.get("binlog_file") or "")
        if not start_file:
            src = self.source_position()
            start_file = str(src.get("binlog_file") or "")
            if src.get("binlog_pos"):
                self.position["binlog_pos"] = int(src["binlog_pos"])
        else:
            # 位点越界兜底（170 task=32 实测）：续传文件不在源库现有 binlog
            # 列表中（封存后尚未轮转出新文件，或文件已被 purge）时，
            # mysqlbinlog --stop-never 会立即报 1236
            # （Could not find first log file name in binary log index file）
            # 退出，健康灯转 red、要等下一次轮转+重试才自愈。这里直接与源库
            # SHOW BINARY LOGS 比对，越界即回退当前位点并如实记录缺口。
            src_now = self.source_position()
            cur_file = str(src_now.get("binlog_file") or "")
            if cur_file and cur_file != start_file:
                _cmp = self._binlog_file_cmp(start_file, cur_file)
                if _cmp != 0:
                    gap_note = ("续传位点 %s 已被源库越过/清理" % start_file
                                if _cmp < 0 else
                                "续传位点 %s 尚未在源库产生（等待轮转期间重启）" % start_file)
                    self.position["binlog_file"] = cur_file
                    self.position["binlog_pos"] = int(src_now.get("binlog_pos") or 4)
                    start_file = cur_file
                    self.logger.warning(
                        "[rt.cdc] task=%s %s，回退源库当前位点 %s:%s 继续（中间缺口以"
                        "既有已封存段为准，不虚构数据）",
                        self.task_id, gap_note, cur_file,
                        self.position.get("binlog_pos"))
        if not start_file:
            # 拿不到起始文件名就无法拉流，交由工厂/Supervisor 降级
            self.last_error = "无法获取源库当前 binlog 文件名（SHOW MASTER STATUS 失败）"
            self.degrade_reason = self.last_error
            self.logger.warning("[rt.cdc] task=%s %s", self.task_id, self.last_error)
            return False
        self.position["binlog_file"] = start_file

        # 续传位点若落在源库「当前正在写入、尚未封口」的文件中间（pos>4），
        # mysqlbinlog --raw 会以 <stem>.<时间戳>.<seq> 命名落盘（无法确定完整
        # 文件身份），段名污染会直接让恢复链失效。处理：先 FLUSH 让该文件封口，
        # 再从该文件头（pos=4）重拉整段——只有完整文件才能拿到标准文件名；
        # 重复内容由 _normalize_live_segment_names 去重（同 size+sha256 丢弃）。
        try:
            src_now2 = self.source_position() or {}
            cur_file2 = str(src_now2.get("binlog_file") or "")
            cur_pos = int(self.position.get("binlog_pos") or 0)
            if cur_file2 and start_file == cur_file2 and cur_pos > 4:
                self._flush_logs()
                self.position["binlog_pos"] = 4
                self.logger.info(
                    "[rt.cdc] task=%s 续传位点位于未封口文件 %s 中间（pos=%s），"
                    "已 FLUSH 使其封口并从文件头重拉，避免段名被时间戳污染",
                    self.task_id, start_file, cur_pos)
        except Exception as exc:        # noqa: BLE001
            self.logger.debug("[rt.cdc] task=%s 续传封口检查跳过: %s",
                              self.task_id, exc)

        cmd = [
            (self._resolve_bin() or "mysqlbinlog"),
            # --no-defaults 必须最前：屏蔽 /root/.my.cnf 等残留 [client]
            # password——配置文件优先级高于 MYSQL_PWD 环境变量，会导致
            # "Access denied"（与 restore_extras 同源问题）
            "--no-defaults",
            "--read-from-remote-server",
            "--raw",
            "--stop-never",
            f"--stop-never-slave-server-id={self.server_id}",
            "--host", str(self.host),
            "--port", str(self.port),
            "--user", str(self.username),
            "--result-file", "",          # 落到 cwd，占位保持前缀为空
            start_file,
        ]
        # --result-file 传空串在部分版本会报错，直接移除该对参数
        idx = cmd.index("--result-file")
        del cmd[idx:idx + 2]

        proc = self._popen(cmd, cwd=self.repo.live_dir(), env=self._auth_env())
        if proc is None:
            return False
        self.last_error = ""
        db.add_log("info", "rt.cdc",
                   f"任务 {self.task_name} 启动 binlog 流式捕获（起始 {start_file}）")
        return True

    @staticmethod
    def _binlog_file_cmp(a: str, b: str) -> int:
        """按数字后缀比较两个 binlog 文件名；无法解析时按字符串比较。"""
        import re as _re

        def _num(name):
            m = _re.search(r"(\d+)$", str(name or ""))
            return int(m.group(1)) if m else None

        na, nb = _num(a), _num(b)
        if na is not None and nb is not None:
            return (na > nb) - (na < nb)
        return (str(a) > str(b)) - (str(a) < str(b))

    def _auth_env(self) -> dict:
        """密码走 MYSQL_PWD，不进命令行。"""
        env = os.environ.copy()
        if self.password:
            env["MYSQL_PWD"] = str(self.password)
        return env

    def _kill_orphan_streams(self) -> None:
        """清理平台机上**同 server_id 的孤儿 mysqlbinlog 进程**。

        2026-12-04 真机定位：mysqlbinlog 以 ``setsid`` 启动、脱离服务会话，
        ``systemctl restart`` 不会带走它。旧进程继续以同一
        ``--stop-never-slave-server-id`` 连着源库，新守护拉起时源库直接拒绝：

            ERROR: A replica with the same server_uuid/server_id as this replica
            has connected to the source

        结果是「服务重启后实时备份再也起不来」，而失败原因只落在子进程
        stderr 里，用户侧只看到「日志流未启动」。这里在 start() 前做一次
        定向清理（只按本任务的 server_id 精确匹配，不影响其它任务）。
        """
        marker = "--stop-never-slave-server-id={}".format(self.server_id)
        me = os.getpid()
        killed = []
        try:
            pids = [p for p in os.listdir("/proc") if p.isdigit()]
        except OSError:
            return
        for pid in pids:
            if int(pid) == me:
                continue
            try:
                with open("/proc/{}/cmdline".format(pid), "rb") as fh:
                    cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace")
            except OSError:
                continue
            if "mysqlbinlog" not in cmd or marker not in cmd:
                continue
            try:
                os.kill(int(pid), signal.SIGKILL)
                killed.append(int(pid))
            except OSError:
                continue
        if killed:
            self.logger.warning(
                "[rt.cdc] task=%s 清理同 server_id 的孤儿 mysqlbinlog 进程 %s"
                "（否则源库会以「same server_uuid/server_id」拒绝新连接）",
                self.task_id, killed)
            time.sleep(1.0)     # 给源库回收 Binlog Dump 线程留一点时间

    # ------------------------------------------------------------------
    # 位点
    # ------------------------------------------------------------------
    def source_position(self) -> dict:
        """查询源库 ``SHOW MASTER STATUS`` 得到最新 binlog 位点。"""
        if config.DEMO_MODE == "on" or self.task.get("demo_only"):
            return {}
        mysql_bin = _resolve_mysql_client()
        if not mysql_bin:
            self.logger.warning(
                "[rt.cdc] task=%s 平台未找到 mysql 客户端（已尝试 PATH 与 "
                "/opt/mysql* /usr/local/mysql* 等），无法查询 binlog 位点；"
                "请确认客户端工具就绪或在插件市场安装", self.task_id)
            return {}
        env = self._auth_env()
        cmd = [mysql_bin, "--no-defaults", "-h", str(self.host), "-P", str(self.port),
               "-u", str(self.username), "-N", "-e", "SHOW MASTER STATUS"]
        try:
            out = subprocess.run(cmd, env=env, capture_output=True, text=True,
                                 timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            self.logger.warning("[rt.cdc] task=%s 查询 master status 失败: %s",
                                self.task_id, exc)
            return {}
        if out.returncode != 0:
            self.logger.warning(
                "[rt.cdc] task=%s SHOW MASTER STATUS 失败 rc=%d: %s（常见原因："
                "账号无 REPLICATION CLIENT/SLAVE 权限、连接被拒）",
                self.task_id, out.returncode,
                (out.stderr or "")[:200])
            return {}
        if not (out.stdout or "").strip():
            self.logger.warning(
                "[rt.cdc] task=%s SHOW MASTER STATUS 返回空——源库极可能未开启 "
                "log_bin（my.cnf 需配置 log_bin=mysql-bin 且重启实例）",
                self.task_id)
            return {}
        parts = out.stdout.strip().split("\t")
        try:
            return {"binlog_file": parts[0],
                    "binlog_pos": int(parts[1]) if len(parts) > 1 else 4}
        except (ValueError, IndexError):
            return {}

    def _position_for_segment(self, info: dict) -> dict:
        """由段文件名推导起止位点。

        ``mysqlbinlog --raw`` 落盘的文件名就是源端 binlog 文件名，
        因此一个段 = 一个完整 binlog 文件：起点为该文件头（pos=4），
        终点为该文件末尾（pos=文件大小）。
        """
        name = info.get("name") or ""
        size = int(info.get("size") or 0)
        pos = {
            "binlog_file": name,
            "binlog_pos": 4,
            "binlog_end_file": name,
            "binlog_end_pos": size,
        }
        self.position.update({
            "binlog_file": self._next_binlog_name(name),
            "binlog_pos": 4,
            "binlog_end_file": name,
            "binlog_end_pos": size,
        })
        return pos

    @staticmethod
    def _next_binlog_name(name: str) -> str:
        """``mysql-bin.000007`` → ``mysql-bin.000008``；无法解析时原样返回。"""
        match = _BINLOG_NAME_RE.match(name or "")
        if not match:
            return name or ""
        num = match.group("num")
        return f"{match.group('stem')}.{int(num) + 1:0{len(num)}d}"

    # ------------------------------------------------------------------
    # 段名归一（时间戳命名 → 标准 binlog 名）
    # ------------------------------------------------------------------
    @staticmethod
    def _file_digest(path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    def _normalize_live_segment_names(self) -> None:
        """把 live/ 下 ``<stem>.<时间戳>.<序号>`` 的段归一名。

        成因（2026-12-04 真机实测）：守护从「源库当前正在写入、尚未封口」的
        文件中间位点续传时，mysqlbinlog ``--raw`` 无法确定完整文件身份，
        输出名变成 ``<stem>.<unix_ts>.<seq>``（真实身份仍是 ``<stem>.<seq>``）。
        若以此名入账，恢复链连续性校验会判「binlog 文件序号不连续」而整体中止
        ——实测会让该任务的 PITR 完全不可用。

        归一策略：
          * 目标名不存在 → 直接改名；
          * 目标名已存在且内容一致（size + sha256）→ 删除重复副本；
          * 目标名已存在但内容不同 → 保留原名并告警（宁可让链校验拦下，
            也不静默覆盖已入账数据）。
        """
        live = self.repo.live_dir()
        try:
            names = sorted(os.listdir(live))
        except OSError:
            return
        for name in names:
            m = _TS_SEG_RE.match(name)
            if not m:
                continue
            src = os.path.join(live, name)
            dst_name = "{}.{}".format(m.group("stem"), m.group("seq"))
            dst = os.path.join(live, dst_name)
            try:
                if os.path.exists(dst):
                    same = (os.path.getsize(src) == os.path.getsize(dst)
                            and self._file_digest(src) == self._file_digest(dst))
                    if same:
                        os.unlink(src)
                        self.logger.info(
                            "[rt.cdc] task=%s 丢弃重复段副本 %s（与 %s 内容一致）",
                            self.task_id, name, dst_name)
                    else:
                        self.logger.warning(
                            "[rt.cdc] task=%s 段名冲突：%s 与 %s 内容不同，"
                            "保留原名待人工确认（避免覆盖已入账数据）",
                            self.task_id, name, dst_name)
                    continue
                os.rename(src, dst)
                self.logger.info("[rt.cdc] task=%s 段名归一 %s → %s",
                                 self.task_id, name, dst_name)
            except OSError as exc:      # noqa: BLE001
                self.logger.warning("[rt.cdc] task=%s 段名归一失败 %s: %s",
                                    self.task_id, name, exc)

    def seal_ready_segments(self, force: bool = False) -> List[dict]:
        """封存前先归一被时间戳污染的段名（见 _normalize_live_segment_names）。"""
        self._normalize_live_segment_names()
        return super().seal_ready_segments(force=force)

    def lag_seconds(self) -> int:
        """用「源端最新文件 vs 已捕获文件」的差值近似落后程度。

        文件序号相同 → 0；否则按每个 binlog 段约一个封存周期估算。
        """
        src = self.source_position()
        if not src:
            return super().lag_seconds()
        src_name = str(src.get("binlog_file") or "")
        cur_name = str(self.position.get("binlog_end_file") or "")
        m_src = _BINLOG_NAME_RE.match(src_name)
        m_cur = _BINLOG_NAME_RE.match(cur_name)
        if not m_src or not m_cur:
            return super().lag_seconds()
        delta = max(0, int(m_src.group("num")) - int(m_cur.group("num")))
        if delta == 0:
            return 0
        return delta * max(10, int(config.RT_DB_SEAL_INTERVAL_SEC))

    # ------------------------------------------------------------------
    # 轮转促进
    # ------------------------------------------------------------------
    def tick(self) -> dict:
        """周期驱动：必要时 FLUSH BINARY LOGS 促使轮转，再走基类封存。"""
        result = super().tick()
        if config.RT_DB_FLUSH_LOGS and result.get("alive") and not result["segments"]:
            self._maybe_flush_logs()
        return result

    def force_seal(self) -> List[dict]:
        """手动"立即封存"（真实守护路径）：FLUSH BINARY LOGS 促成轮转，
        旧文件变为完整段后立即入账。

        此前 trigger_now 的 force 仅对仿真通道生效，真实 binlog 流的活跃段
        永远封不掉——手动触发只会得到"无可封存的完整日志段"。
        """
        try:
            self._flush_logs()
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("[rt.cdc] task=%s force_seal flush 失败: %s",
                              self.task_id, exc)
        import time as _time
        segments: List[dict] = []
        # 等待 mysqlbinlog 侧完成轮转落盘（通常亚秒级），短暂重试
        for _ in range(12):
            try:
                segments = self.seal_ready_segments(force=False) or []
            except Exception:  # noqa: BLE001
                segments = []
            if segments:
                break
            _time.sleep(0.3)
        return segments

    def _flush_logs(self) -> None:
        """对源库执行 FLUSH BINARY LOGS。

        必须带 --no-defaults（/root/.my.cnf 密码毒，配置文件优先级高于
        MYSQL_PWD）且客户端走目录解析兜底（与 source_position 一致）。
        """
        mysql_bin = _resolve_mysql_client()
        if not mysql_bin:
            return
        cmd = [mysql_bin, "--no-defaults", "-h", str(self.host),
               "-P", str(self.port), "-u", str(self.username), "-N",
               "-e", "FLUSH BINARY LOGS"]
        try:
            out = subprocess.run(cmd, env=self._auth_env(), capture_output=True,
                                 text=True, timeout=15)
            if out.returncode == 0:
                self.logger.info("[rt.cdc] task=%s 已触发 FLUSH BINARY LOGS",
                                 self.task_id)
            else:
                self.logger.warning(
                    "[rt.cdc] task=%s FLUSH BINARY LOGS 失败 rc=%d: %s "
                    "（需要 RELOAD 权限）",
                    self.task_id, out.returncode, (out.stderr or "")[:150])
        except (OSError, subprocess.SubprocessError) as exc:
            self.logger.debug("[rt.cdc] task=%s FLUSH BINARY LOGS 异常: %s",
                              self.task_id, exc)

    def _maybe_flush_logs(self) -> None:
        """当 live/ 只有一个长时间不增长的段时，主动 FLUSH 促使 binlog 轮转。

        轮转后旧文件不再被写入，基类的「非最后一个文件即完整」判定就能生效，
        从而把 RPO 稳定在 ``RT_DB_SEAL_INTERVAL_SEC`` 量级。
        """
        if config.DEMO_MODE == "on" or self.task.get("demo_only"):
            return
        if not _resolve_mysql_client():
            return
        live = self.repo.live_dir()
        try:
            names = [n for n in os.listdir(live) if not n.startswith(".")]
        except OSError:
            return
        if len(names) != 1:
            return
        path = os.path.join(live, names[0])
        if not self._is_stalled(path):
            return
        self._flush_logs()

    # ------------------------------------------------------------------
    def probe_replication_lib(self) -> dict:
        """探测可选依赖 ``mysql-replication`` 是否可用（自检面板用）。"""
        reader, reason = _import_mysql_replication()
        return {"installed": reader is not None, "reason": reason,
                "hint": "" if reader else "mysql-replication 库应随平台离线包内置（部署完整安装包以启用位点精确探测）"}
