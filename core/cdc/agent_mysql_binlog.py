# -*- coding: utf-8 -*-
"""Agent 通道 MySQL / MariaDB binlog 尾随采集（零常驻进程、字节级断点续采）。

为什么需要第二条实现
--------------------
平台侧 ``mysqlbinlog --read-from-remote-server --stop-never`` 要求两件事：
平台**能直连源库 3306**，且平台侧装了**与源库兼容的 mysqlbinlog**。
Agent 部署在数据库服务器上，天然满足「零安装、只调用服务器自带命令」，
并且是网闸 / 端口不可达 / 平台缺客户端的唯一可行通道。

为什么不直接让 Agent 跑 ``--stop-never``
---------------------------------------
Agent 的 ``exec-stream`` 是**一次请求一条命令**：连接一断就 killpg
（``agent/backup_agent.py`` 的断连处理），平台重启、网络抖动、Agent
重启都会把常驻采集杀掉，而且杀在半路会留下截断段、位点也无从续起。
因此这里采用**短请求增量拉取**：

    每个 tick：
      1. 经 Agent 执行 ``SHOW BINARY LOGS`` 拿到 binlog 列表与真实大小；
      2. 对每个文件，用 ``GET /file?offset&limit`` 把「本地已有字节之后」
         的新内容追加到 ``live/<binlog 文件名>``；
      3. 位点 = 本地段文件已落盘字节数 —— 天然断点续传，无需额外状态；
      4. 完整性判定用「源端当前 binlog 文件名」而不是"300 秒无增长"：
         严格早于源端 tail 的文件一定已轮转完毕可以封存，正在写的 tail
         永不封存（避免把仍在追加的文件搬走导致段损坏）。

诚实边界（写进 capability 自述，不虚报）
----------------------------------------
- 拉取粒度受 tick 间隔约束（默认 10s，RPO 与 SSH 通道同级）；
- 需要 Agent 能读 MySQL datadir（默认 ``--allow-dirs`` 不含 /var/lib/mysql，
  需在启动参数里加该目录，或把 datadir 放到 /data 等白名单目录下）；
- 低频写入库靠平台下发 ``FLUSH BINARY LOGS`` 促成轮转来收敛 RPO。
"""
from __future__ import annotations

import os
import shlex
from typing import Dict, List, Optional, Tuple

import config
import core.db as db

from .base import CDCDaemon
from .mysql_binlog import MySQLBinlogDaemon, _BINLOG_NAME_RE

# 单轮拉取上限（防止首次接入时一轮把几百 MB 拉完把 tick 卡死）
DEFAULT_PULL_CAP = 64 * 1024 * 1024


def _binlog_num(name: str) -> Optional[int]:
    """``mysql-bin.000007`` → 7；无法解析返回 None。"""
    match = _BINLOG_NAME_RE.match(str(name or ""))
    if not match:
        return None
    try:
        return int(match.group("num"))
    except (TypeError, ValueError):
        return None


class AgentMySQLBinlogDaemon(MySQLBinlogDaemon):
    """经 Agent 通道增量拉取 binlog 的 MySQL/MariaDB 守护。"""

    engine_key = "agent_mysql_binlog"
    display_name = "MySQL binlog（Agent 通道 · 增量拉取）"
    # 客户端在数据库服务器侧（服务器自带 mysql），平台无需 mysqlbinlog
    required_clients: List[str] = []
    is_simulated = False
    seal_all_immediately = False

    def __init__(self, task: dict, rt_config, repo, logger=None) -> None:
        super().__init__(task, rt_config, repo, logger=logger)
        self._tr = None
        self._tail: str = ""
        self._datadir: str = ""
        self._mysql_bin: str = "mysql"
        self._ok: bool = False
        self._fails: int = 0
        self._cap = int(getattr(config, "RT_AGENT_PULL_MAX_BYTES",
                                DEFAULT_PULL_CAP) or DEFAULT_PULL_CAP)

    # ------------------------------------------------------------------
    # 通道探测
    # ------------------------------------------------------------------
    @staticmethod
    def channel(task: dict) -> Optional[dict]:
        """返回 Agent 通道描述（非 Agent 通道返回 None）。"""
        try:
            from core import remote_dump
            desc = remote_dump.resolve_ssh_host(task) or {}
        except Exception:                       # noqa: BLE001
            return None
        return desc if (desc.get("transport") or "") == "agent" else None

    @classmethod
    def channel_available(cls, task: dict) -> Tuple[bool, str]:
        if cls.channel(task):
            return True, ""
        return False, ("任务未匹配到在线的 Agent 通道"
                       "（按数据库地址在「Agent 管理」纳管后可用）")

    @classmethod
    def is_available(cls, task: dict) -> Tuple[bool, str]:
        ok, reason = cls.channel_available(task)
        if not ok:
            return False, reason
        if not (task or {}).get("host"):
            return False, "任务未配置数据库主机"
        return True, ""

    @classmethod
    def check_ready(cls, task: dict) -> Dict:
        """开启实时保护前的通道预检（等价 SSH 通道的 check_binlog_ready）。

        经 Agent 实际跑一遍：定位服务器自带 mysql → 查 datadir → 查
        ``SHOW BINARY LOGS`` → stat 一个 binlog 文件（白名单/权限）。
        失败一定给出可执行原因，不返回"看起来 ok"。
        """
        desc = cls.channel(task)
        if not desc:
            return {"ok": False, "level": "fail",
                    "message": ("未匹配到在线 Agent 通道：请先在「Agent 管理」按数据库"
                                "地址纳管该主机的 Agent，或改用平台直连通道")}
        import tempfile

        from core.rt_backup.repo import LogRepository
        from core.rt_backup.types import KIND_DB_LOG

        tmp = tempfile.mkdtemp(prefix="aidbm_agentcdc_probe_")
        repo = LogRepository(int(task.get("id") or 0),
                             capture_kind=KIND_DB_LOG, root=tmp)
        daemon = cls(task, None, repo)
        try:
            ok, msg = daemon._probe()
        except Exception as exc:                # noqa: BLE001
            ok, msg = False, f"Agent 通道预检异常: {exc}"
        finally:
            daemon._close_transport()
        return {"ok": bool(ok), "level": "pass" if ok else "fail",
                "message": msg or ("Agent 通道就绪（datadir=%s）" % daemon._datadir),
                "detail": {"channel": "agent", "datadir": daemon._datadir,
                           "agent_host": desc.get("host_key") or ""}}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> bool:
        desc = self.channel(self.task)
        if not desc:
            self.last_error = "未匹配到在线 Agent 通道"
            self.degrade_reason = self.last_error
            return False
        try:
            from core.agent_client import AgentTransport
            self._tr = AgentTransport(desc["hostname"],
                                      int(desc.get("port") or 8466),
                                      desc.get("agent_token"), timeout=30)
        except Exception as exc:                # noqa: BLE001
            self.last_error = f"建立 Agent 通道失败: {exc}"
            self.degrade_reason = self.last_error
            return False

        try:
            self.resume_from(self.repo.load_state() or {})
        except Exception:                       # noqa: BLE001
            pass

        ok, msg = self._probe()
        if not ok:
            self.last_error = msg
            self.degrade_reason = msg
            self._close_transport()
            self.logger.error("[rt.cdc] task=%s Agent 通道不可用: %s",
                              self.task_id, msg)
            return False

        self._ok = True
        self._fails = 0
        self.last_error = ""
        self.degrade_reason = ""
        self.started_at = db.now_iso()
        self.logger.info("[rt.cdc] task=%s 启动 Agent 通道 binlog 采集"
                         "（datadir=%s，端口 %s）",
                         self.task_id, self._datadir, self.port)
        db.add_log("info", "rt.cdc",
                   f"任务 {self.task_name} 启动 Agent 通道 binlog 增量采集")
        # 立刻拉一轮，避免首轮恢复点要等一个 tick
        try:
            self._pull_once()
        except Exception as exc:                # noqa: BLE001
            self.logger.warning("[rt.cdc] task=%s 首轮拉取失败: %s",
                                self.task_id, exc)
        return True

    def stop(self, timeout: float = 10.0) -> None:
        """停止采集：只封存**已轮转**的完整段，绝不强封正在写的文件。"""
        try:
            self.seal_ready_segments(force=False)
        except Exception as exc:                # noqa: BLE001
            self.logger.warning("[rt.cdc] task=%s 停止时封存异常: %s",
                                self.task_id, exc)
        self._close_transport()
        self._close_stderr()
        self._ok = False

    def is_alive(self) -> bool:
        return bool(self._ok)

    def describe(self) -> dict:
        data = super().describe()
        data.update({
            "channel": "agent",
            "agent_binlog_datadir": self._datadir,
            "source_tail": self._tail,
            "pull_cap_bytes": self._cap,
            "note": "Agent 通道按字节区间增量拉取，位点=本地段已落盘字节",
        })
        return data

    # ------------------------------------------------------------------
    # 周期驱动
    # ------------------------------------------------------------------
    def tick(self) -> dict:
        err = ""
        try:
            self._pull_once()
            self._ok = True
            self._fails = 0
            self.last_error = ""
        except Exception as exc:                # noqa: BLE001
            self._fails += 1
            self._ok = False
            err = f"Agent 增量拉取失败: {exc}"
            self.last_error = err
            self.logger.warning("[rt.cdc] task=%s %s", self.task_id, err)

        # 低频写入库：只有一个还在写的 tail 时不轮转就永远封不出段，
        # 这里主动下发 FLUSH BINARY LOGS 把 RPO 收敛到一个 tick 量级。
        if self._ok and not self._busy_rotating():
            self._maybe_agent_flush()

        result = CDCDaemon.tick(self)
        if err:
            result["error"] = err
        result["position"] = self.current_position()
        return result

    def _busy_rotating(self) -> bool:
        """live/ 里是否已有多个段（说明刚发生过轮转，不必重复 FLUSH）。"""
        try:
            names = [n for n in os.listdir(self.repo.live_dir())
                     if not n.startswith(".")]
        except OSError:
            return False
        return len(names) > 1

    # ------------------------------------------------------------------
    # 完整性判定（比基类更准确）
    # ------------------------------------------------------------------
    def _seal_candidates(self, names: List[str], alive: bool,
                         force: bool = False) -> List[str]:
        """只有**严格早于源端当前 binlog** 的文件才可封存。

        基类用"300 秒无增长"猜测是否写完，对低频写入库会误封仍在追加的
        文件；Agent 通道每轮都能拿到源端真实 tail 文件名，判定是确定的。
        """
        if self.seal_all_immediately or force:
            return list(names)
        tail = self._tail
        if not tail:
            return []           # 还没探测到源端位点：本轮不封，等下一轮
        tail_num = _binlog_num(tail)
        ready: List[str] = []
        for name in names:
            num = _binlog_num(name)
            if num is None or tail_num is None:
                if name < tail:
                    ready.append(name)
                continue
            if num < tail_num:
                ready.append(name)
        return ready

    def _position_for_segment(self, info: dict) -> dict:
        """段位点=该段自身范围；守护位点由 ``_pull_once`` 按 tail 维护。

        ``binlog_end_file`` 同时作为「最近已封存段」水位：下一轮拉取据此
        跳过已经从 live/ 搬走、但仍留在源库列表里的旧段（否则会反复重拉 +
        重复封存）。
        """
        name = info.get("name") or ""
        size = int(info.get("size") or 0)
        self.position["binlog_end_file"] = name
        self.position["binlog_end_pos"] = size
        return {"binlog_file": name, "binlog_pos": 4,
                "binlog_end_file": name, "binlog_end_pos": size}

    def source_position(self) -> dict:
        """源端位点由 Agent 侧查询，不走本机 mysql 客户端。"""
        return dict(self.position)

    # ------------------------------------------------------------------
    # 拉取
    # ------------------------------------------------------------------
    def _pull_once(self) -> int:
        tr = self._ensure_transport()
        files = self._list_binlogs()
        if not files:
            raise RuntimeError("源库未返回 binlog 列表（log_bin 未开启或无权限）")
        status = self._master_status()
        tail = str(status.get("binlog_file") or files[-1][0])
        self._tail = tail

        names = {name for name, _size in files}
        tracked = str(self.position.get("binlog_file") or "")
        if tracked and tracked not in names:
            # 位点所在文件已被源库 purge：如实记缺口，不假装连续
            self.degrade_reason = (
                f"续采位点 {tracked} 已被源库清理，从现存最早日志 "
                f"{files[0][0]} 继续；该区间内的变更无法补采")
            self.logger.warning("[rt.cdc] task=%s %s", self.task_id,
                                self.degrade_reason)

        live = self.repo.live_dir()
        # 采集窗口起点：首次接入取当前 binlog（与 SSH 通道一致，不回溯历史），
        # 之后一直沿用（持久化在 position.agent_start_file）。
        first_run = not str(self.position.get("agent_start_file") or "")
        if first_run:
            self.position["agent_start_file"] = tail
            self.logger.info("[rt.cdc] task=%s 首次接入 Agent 采集，从当前 "
                             "binlog %s 开始（更早的历史段不回溯）",
                             self.task_id, tail)
        start_num = _binlog_num(str(self.position.get("agent_start_file") or ""))
        last_sealed = str(self.position.get("binlog_end_file") or "")
        last_sealed_num = _binlog_num(last_sealed)

        pulled = 0
        for name, size in files:
            if size <= 0:
                continue
            num = _binlog_num(name)
            if num is not None and start_num is not None and num < start_num:
                continue                      # 采集窗口之前的历史段
            local = os.path.join(live, name)
            exists = os.path.isfile(local)
            if not exists and num is not None and last_sealed_num is not None \
                    and num <= last_sealed_num:
                # 已封存过的段：live 里没有了，**不能**再从 0 重拉
                # （否则每轮都会重新拉一遍并重复封存，journal 被灌爆）
                continue
            off = os.path.getsize(local) if exists else 0
            if off > size:
                # 源库 binlog 被重建/截断（reset master 等）：本地内容失效
                self.logger.warning("[rt.cdc] task=%s 本地段 %s 大于源端（%d>%d），"
                                    "按新内容重拉", self.task_id, name, off, size)
                try:
                    os.remove(local)
                except OSError:
                    pass
                off = 0
            if off >= size:
                continue
            want = min(size - off, self._cap - pulled)
            if want <= 0:
                break
            got = tr.file_get_range(os.path.join(self._datadir, name),
                                    local, off, want)
            if got <= 0:
                raise RuntimeError(f"段 {name} 拉取 0 字节（Agent 白名单/读权限？）")
            pulled += got
            if pulled >= self._cap:
                break

        tail_local = os.path.join(live, tail)
        tail_off = os.path.getsize(tail_local) if os.path.isfile(tail_local) else 0
        self.position.update({"binlog_file": tail, "binlog_pos": tail_off})
        if pulled:
            self.position["last_pull_bytes"] = pulled
            self.position["last_pull_at"] = db.now_iso()
            try:
                self.repo.save_state(self.state())
            except Exception:                   # noqa: BLE001
                pass
        return pulled

    # ------------------------------------------------------------------
    # Agent 侧命令
    # ------------------------------------------------------------------
    def _ensure_transport(self):
        if self._tr is None:
            desc = self.channel(self.task)
            if not desc:
                raise RuntimeError("Agent 通道已不可用（可能离线）")
            from core.agent_client import AgentTransport
            self._tr = AgentTransport(desc["hostname"],
                                      int(desc.get("port") or 8466),
                                      desc.get("agent_token"), timeout=30)
        return self._tr

    def _close_transport(self) -> None:
        tr, self._tr = self._tr, None
        if tr is not None:
            try:
                tr.close()
            except Exception:                   # noqa: BLE001
                pass

    def _shell_sql(self, sql: str) -> str:
        """拼一条经 Agent 执行的 mysql 客户端命令（密码走环境变量）。"""
        prefix = ""
        if self.password:
            prefix = "MYSQL_PWD=%s " % shlex.quote(str(self.password))
        return ("%s%s --no-defaults -h127.0.0.1 -P%d -u%s -N -B -e %s"
                % (prefix, shlex.quote(self._mysql_bin or "mysql"),
                   int(self.port or 3306), shlex.quote(self.username or "root"),
                   shlex.quote(sql)))

    def _sql(self, sql: str, timeout: int = 30) -> str:
        tr = self._ensure_transport()
        res = tr.exec(self._shell_sql(sql), timeout=timeout)
        rc = res.get("rc")
        out = (res.get("out") or b"").decode("utf-8", "replace")
        err = (res.get("err") or b"").decode("utf-8", "replace")
        if rc not in (0, None):
            raise RuntimeError(f"执行 SQL 失败 rc={rc}: {err.strip()[:200] or out[:200]}")
        return out

    def _resolve_remote_mysql(self) -> bool:
        """在数据库服务器上定位 mysql 客户端（服务器自带，不在 PATH 也常见）。"""
        candidates = ["mysql", "/opt/mysql*/bin/mysql", "/usr/local/mysql*/bin/mysql",
                      "/usr/local/bin/mysql", "/usr/bin/mysql"]
        tr = self._ensure_transport()
        for cand in candidates:
            # glob 由远端 shell 展开；command -v 处理 PATH 内的情况
            cmd = ("command -v %s 2>/dev/null" % cand if "*" not in cand
                   else "ls -1 %s 2>/dev/null | head -1" % cand)
            try:
                res = tr.exec(cmd, timeout=15)
            except Exception:                   # noqa: BLE001
                continue
            out = (res.get("out") or b"").decode("utf-8", "replace").strip()
            if out:
                self._mysql_bin = out.splitlines()[0].strip()
                return True
        return False

    def _probe(self) -> Tuple[bool, str]:
        if not self._resolve_remote_mysql():
            return False, ("数据库服务器上未找到 mysql 客户端（Agent 通道需要服务器自带 "
                           "mysql 客户端查询 binlog 位点）；请确认实例安装目录在 PATH "
                           "或 /opt/mysql*、/usr/local/mysql* 下")
        try:
            out = self._sql("SHOW VARIABLES LIKE 'datadir'", timeout=20)
        except Exception as exc:                # noqa: BLE001
            return False, f"经 Agent 连源库失败: {exc}"
        datadir = ""
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].strip() == "datadir":
                datadir = parts[1].strip()
        if not datadir:
            return False, "取不到源库 datadir，无法定位 binlog 文件"
        self._datadir = datadir
        try:
            files = self._list_binlogs()
        except Exception as exc:                # noqa: BLE001
            return False, f"读取 binlog 列表失败: {exc}"
        if not files:
            return False, ("源库未开启 binlog（log_bin=OFF），实时备份不可用；"
                           "请配置 log_bin 并重启实例")
        # 白名单/权限预检：直接 stat 一个 binlog 文件
        probe_path = os.path.join(datadir, files[-1][0])
        try:
            st = self._ensure_transport().fs("stat", probe_path)
            if not st.get("exists"):
                return False, f"Agent 读不到 binlog 文件: {probe_path}"
        except Exception as exc:                # noqa: BLE001
            return False, (f"Agent 无权读取 {probe_path}: {exc}；请在 Agent 启动参数"
                           f"的 --allow-dirs 中加入 {datadir}（或调整文件权限）")
        return True, ""

    def _list_binlogs(self) -> List[Tuple[str, int]]:
        out = self._sql("SHOW BINARY LOGS")
        files: List[Tuple[str, int]] = []
        for line in out.splitlines():
            parts = [p for p in line.split("\t") if p != ""]
            if len(parts) < 2:
                continue
            name = parts[0].strip()
            if not name or name.lower() == "log_name":
                continue
            try:
                size = int(float(parts[1]))
            except (TypeError, ValueError):
                continue
            files.append((name, size))
        files.sort(key=lambda x: (_binlog_num(x[0]) or 0, x[0]))
        return files

    def _master_status(self) -> dict:
        out = self._sql("SHOW MASTER STATUS")
        line = (out or "").strip().splitlines()
        if not line:
            return {}
        parts = line[0].split("\t")
        try:
            return {"binlog_file": parts[0].strip(),
                    "binlog_pos": int(float(parts[1])) if len(parts) > 1 else 4}
        except (ValueError, IndexError):
            return {}

    def _maybe_agent_flush(self) -> None:
        """只有一个 tail 且长时间无增长时，让源库轮转一个新 binlog。"""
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
        try:
            self._sql("FLUSH BINARY LOGS", timeout=20)
            self.logger.info("[rt.cdc] task=%s 已下发 FLUSH BINARY LOGS（Agent 通道）",
                             self.task_id)
        except Exception as exc:                # noqa: BLE001
            self.logger.debug("[rt.cdc] task=%s FLUSH BINARY LOGS 失败: %s",
                              self.task_id, exc)
