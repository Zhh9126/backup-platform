# -*- coding: utf-8 -*-
"""备份/恢复 预检测（Precheck）。

目的：在真正发起备份/恢复**之前**，用轻量探测回答"这次操作能不能成功"，
把失败原因提前暴露（连通性 / 凭据 / 工具 / 空间 / 产物完整性 / 目标端可达），
避免排班半夜跑批才发现配置错误。

诚实边界：
- 预检是**探测**不是演练，不落盘备份产物、不改目标库数据；
- 预检通过 ≠ 备份必然成功（网络抖动/中途故障无法预知），
  只代表"以当前配置发起操作的所有已知前置条件均满足"。

复用现有能力：引擎 preflight()（工具就绪）、remote_dump（SSH/远端工具）、
native_conn（原生连通）、backup_anomaly._sniff_head（产物结构）。
零库表改动，不影响现有功能。
"""
import json
import os
import shutil

_ITEMS = ("item", "level", "message")
_LEVEL_ORDER = {"pass": 0, "skip": 0, "warn": 1, "fail": 2}


def _add(items, item, level, message):
    items.append({"item": item, "level": level, "message": message})


def _summarize(items):
    worst = "pass"
    for it in items:
        if _LEVEL_ORDER.get(it["level"], 0) > _LEVEL_ORDER.get(worst, 0):
            worst = it["level"]
    return {"ok": worst != "fail", "level": worst, "items": items}


def _disk_usage():
    import config
    root = getattr(config, "BACKUP_ROOT", None) or "/tmp"
    try:
        total, used, free = shutil.disk_usage(root)
        return total, used, free
    except Exception:
        try:
            total, used, free = shutil.disk_usage("/tmp")
            return total, used, free
        except Exception:
            return None


def _human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.1f%s" % (n, unit)
        n /= 1024.0


# 恢复侧客户端工具集（与各引擎 restore 通道一致）
_RESTORE_TOOLS = {
    "mysql": ["mysql"],
    "mariadb": ["mysql"],
    "postgresql": ["psql"],
    "kingbase": ["sys_restore", "ksql"],
    "opengauss": ["gs_restore", "gsql"],
    "dameng": ["dimp"],
    "oracle": ["impdp"],
    # 容器化负载：恢复依赖目标主机自带的 docker / kubectl（平台零安装）
    "docker": ["docker"],
    "k8s": ["kubectl"],
}


def _sample_object_readability(task: dict, sample: int = 20):
    """达梦 JDBC 逻辑通道：抽样验证「对象真的可查」。

    返回 (level, message)。level 为空串表示本项不适用。

    背景（2026-11-27 现场）：DM7 的 ``SYSDBA.SYSALERTHISTORIES`` 在
    ``all_tables`` 里有登记，但 ``SELECT`` 报 ``Invalid table or view name``
    ——旧预检只验证「能连库 / 有工具」，全绿之后备份才失败。这里把结论前置。
    """
    import config
    from core.engines.dameng_jdbc import DamengJDBCEngine

    eng = DamengJDBCEngine(task, getattr(config, "BACKUP_ROOT", "/tmp"))
    try:
        conn = eng._conn()
    except Exception as e:                           # noqa: BLE001
        return "skip", "JDBC 不可用，跳过对象可读性抽样：%s" % str(e)[:120]
    try:
        try:
            tables = eng._tables(conn)
        except Exception as e:                       # noqa: BLE001
            return "fail", ("无法读取表清单（元数据不可用，JDBC 逻辑备份必然失败）："
                            "%s" % str(e)[:160])
        if not tables:
            return "warn", "未枚举到任何业务表（库为空，或模式/表过滤过严）"
        picked = tables[:max(1, int(sample))]
        bad = []
        cur = conn.cursor()
        try:
            for t in picked:
                try:
                    cur.execute("SELECT * FROM %s WHERE 1=0" % eng._qi(t))
                except Exception as e:               # noqa: BLE001
                    bad.append("%s（%s）" % (t, str(e)[:80]))
        finally:
            try:
                cur.close()
            except Exception:                        # noqa: BLE001
                pass
        if bad:
            return "warn", ("抽样 %d/%d 张对象中 %d 张不可读，备份时将跳过：%s"
                            % (len(picked), len(tables), len(bad),
                               "；".join(bad[:3])))
        return "pass", ("抽样 %d 张对象全部可读（待导出 %d 张，元数据来源 %s）"
                        % (len(picked), len(tables),
                           getattr(eng, "_meta_source", "-") or "-"))
    finally:
        try:
            conn.close()
        except Exception:                            # noqa: BLE001
            pass


def _file_channel_probe(ref):
    """文件备份的远程主机引用探测，返回 (level, message)；level 空串 = 无引用。

    ref 可能是 host_key（root@ip:22）、主机 id 或 ``agent:<id>``。
    Agent 引用按 Agent 通道建连（免 SSH），失败如实报原因，绝不静默回退 SSH。
    """
    from core.engines import file as _fe

    ref = str(ref or "").strip()
    if not ref:
        return ("fail", "未选择远程主机（主机引用为空）")
    is_agent = _fe.is_agent_ref(ref)
    try:
        _fe._get_ssh_client(ref)          # 建连成功即写入连接池，后续备份直接复用
    except Exception as e:                # noqa: BLE001
        label = "Agent 通道不可达（%s）" if is_agent else "SSH 通道不可达（%s）"
        return ("fail", (label % ref) + ": " + (str(e) or type(e).__name__)[:120])
    if is_agent:
        addr = ""
        try:
            from core import agent_hosts as _ah
            rec = _ah.get_by_id(int(ref.split(":", 1)[1])) or {}
            if rec.get("hostname"):
                addr = " → %s:%s" % (rec.get("hostname"), rec.get("port") or 8466)
        except Exception:                 # noqa: BLE001
            addr = ""
        return ("pass", "Agent 通道连通（%s）%s" % (ref, addr))
    return ("pass", "SSH 通道连通（%s）" % ref)


def precheck_backup(task: dict) -> dict:
    """对单个备份任务做「可备份性」预检。task 为已解密（include_secret=True）行。"""
    items = []
    import config
    from core import native_conn, remote_dump
    from core.engines import get_engine
    from core.engines.base import BackupMode

    db_type = (task.get("db_type") or "").lower()
    tid = task.get("id")

    # 1) 任务配置完整性
    # 非数据库负载没有「库账号密码」：凭据走纳管 SSH 主机 / Agent 通道
    _no_db_cred = ("file", "docker", "k8s", "object_storage", "synology", "vm")
    # Redis/Qdrant/Chroma 的凭据是「口令/API Key」，**没有用户名概念**
    # （2026-11-29 170/171 真机：Redis 任务预检恒 fail「缺少 username」，
    #  用户被迫在用户名里填无意义占位值才能通过预检）。
    _no_user = _no_db_cred + ("redis", "qdrant", "chroma")
    missing = [k for k in ("host", "port")
               if not task.get(k) and db_type not in _no_db_cred]
    if db_type not in _no_user and not task.get("username"):
        missing.append("username")
    if task.get("password") is None and db_type not in _no_user:
        missing.append("password")
    if missing:
        _add(items, "task_config", "fail",
             "任务缺少必填配置: " + ", ".join(missing))
    else:
        _add(items, "task_config", "pass",
             "任务配置完整（%s %s:%s / %s）" % (
                 db_type, task.get("host"), task.get("port"),
                 task.get("username")))

    # 2) 执行通道（Agent 代理 / SSH 主机 / 本机）
    #    任务选了「连接方式 = Agent」时这里解析出的就是 Agent 通道，文案不能再写
    #    「SSH 通道」（用户明明没在用 SSH，报错会指向错误的排查方向）。
    #    文件备份的通道写在 extra_options.source_host / target_host，可能是
    #    host_key，也可能是 agent:<id>（Agent 代理，免 SSH）——不能拿任务 host
    #    去匹配纳管主机（那会把 agent:13 当主机名，误报「未找到在线 Agent」）。
    _extra = {}
    try:
        _raw = task.get("extra_options")
        _extra = _raw if isinstance(_raw, dict) else json.loads(_raw or "{}")
    except Exception:                                   # noqa: BLE001
        _extra = {}
    if db_type == "file":
        _any = False
        for _side, _typ_key, _ref_key in (("源", "source_type", "source_host"),
                                          ("目标", "target_type", "target_host")):
            if str(_extra.get(_typ_key) or "local").lower() != "remote":
                continue
            _level, _msg = _file_channel_probe(_extra.get(_ref_key))
            if _level:
                _any = True
                _add(items, "ssh_channel", _level, "%s侧 %s" % (_side, _msg))
        if not _any:
            _add(items, "ssh_channel", "skip", "源与目标均为本地目录，无需远程通道")
    else:
        ssh_host = None
        _ch_err = ""
        try:
            ssh_host = remote_dump.resolve_ssh_host(task)
        except Exception as e:                          # noqa: BLE001
            _ch_err = str(e) or type(e).__name__
        _is_agent = bool(ssh_host and ssh_host.get("transport") == "agent")
        _ch_name = "Agent 通道" if _is_agent else "SSH 通道"
        if ssh_host:
            try:
                client = remote_dump._connect(ssh_host)
                client.close()
                _add(items, "ssh_channel", "pass",
                     "%s连通（%s）" % (_ch_name, ssh_host.get("host_key")))
            except Exception as e:                      # noqa: BLE001
                _add(items, "ssh_channel", "fail",
                     "%s不可达: %s" % (_ch_name, str(e)[:120]))
        elif _ch_err:
            # 指定的 Agent 记录被删/停用等：如实报原因，不再误报成「本机通道」
            _add(items, "ssh_channel", "fail",
                 "执行通道解析失败: %s" % _ch_err[:160])
        else:
            _add(items, "ssh_channel", "skip", "未指定执行主机（本机通道）")

    # 2.5) 归档/日志健康：备份成功 ≠ 能恢复到任意时间点。归档没开时只能
    # 恢复到备份时刻，必须在这里明说（移植自 ZBackup 的 dbprobe 思路）。
    try:
        from core import dbprobe as _dbp
        _lh = _dbp.probe_log_health(task)
        if not _lh.get("supported"):
            _add(items, "log_health", "skip", _lh.get("message") or "该库型未支持日志健康探测")
        elif _lh.get("pitr_ok") is True:
            _add(items, "log_health", "pass", _lh.get("message") or "归档已开启")
        elif _lh.get("pitr_ok") is False:
            _add(items, "log_health", "warn", _lh.get("message") or "归档未开启")
        else:
            _add(items, "log_health", "skip",
                 _lh.get("message") or "日志健康探测未取得结论（不影响备份）")
    except Exception as _e:  # noqa: BLE001 - 预检项失败不阻断整体预检
        _add(items, "log_health", "skip",
             "日志健康探测执行异常（不影响备份）: %s" % str(_e)[:120])

    # 2.6) 主备角色：连到备库时提醒（备库备份可能落后/打断日志链）
    try:
        from core import dbprobe as _dbp2
        _rl = _dbp2.probe_role(task)
        if _rl.get("role") == "standby":
            _add(items, "db_role", "warn", _rl.get("message") or "当前连的是备库")
        elif _rl.get("role") == "standby_broken":
            _add(items, "db_role", "warn", _rl.get("message") or "备库复制异常")
        elif _rl.get("role") == "primary":
            _add(items, "db_role", "pass", _rl.get("message") or "主库")
        else:
            _add(items, "db_role", "skip", _rl.get("message") or "未判定主备角色")
    except Exception as _e2:  # noqa: BLE001
        _add(items, "db_role", "skip", "主备探测异常（不影响备份）: %s" % str(_e2)[:120])

    # 3) 源库连通（文件 / 容器化负载不需要数据库直连）
    if db_type == "file":
        _add(items, "source_connectivity", "skip", "文件备份无需源库连通")
    elif db_type in ("docker", "k8s"):
        _add(items, "source_connectivity", "skip",
             "%s 备份不连接数据库：连通性由「SSH 通道」与「备份工具就绪」两项"
             "真实探测（docker/kubectl 在目标主机上执行）"
             % ("Docker" if db_type == "docker" else "Kubernetes"))
    else:
        try:
            conn = native_conn.connect(
                db_type, task.get("host"), task.get("port"),
                task.get("db_name") or "", task.get("username"),
                task.get("password") or "", timeout=8)
            try:
                conn.close()
            except Exception:
                pass
            _add(items, "source_connectivity", "pass",
                 "源库连通（原生驱动直连成功）")
        except Exception as e:
            _err = str(e)
            if "暂不支持直连类型" in _err:
                # 该库型本就不走原生驱动（如 SQL Server 走 JDBC 逻辑通道），
                # 连通性由「备份工具就绪」项真实探测，不应误报 warn
                _add(items, "source_connectivity", "skip",
                     "该库型不经原生 Python 驱动直连（SQL Server 等走 JDBC/"
                     "SSH 通道），属通道差异而非能力缺失；连通性由「备份工具"
                     "就绪」项真实探测")
            elif db_type == "oracle":
                # Oracle 原生直连失败都走 JDBC 兜底真实探测，把结论坐实为
                # pass/fail，而不是停在"若走 SSH/JDBC 通道可忽略"的 warn。
                # 现场（11g + 未填 service）实测：thin 报 DPY-3010/DPY-6005，
                # 但物理备份（SSH + rman）成功——用户据此质疑预检结论粗糙。
                # 注意 JDBC 兜底本身也会重试抖动；两条通道都失败才判 fail。
                try:
                    from core import jdbc as _jdbc
                    jok, jmsg, _jinfo = _jdbc.test_connection(
                        "oracle", task.get("host"), task.get("port"),
                        task.get("db_name") or "", task.get("username"),
                        task.get("password") or "", timeout=8)
                    if jok:
                        _reason = ("11g 不支持 thin" if native_conn.thin_version_blocked(_err)
                                   else "thin 直连不可用")
                        _add(items, "source_connectivity", "pass",
                             "源库连通（Oracle %s，已自动改走 JDBC：%s）"
                             % (_reason, jmsg[:110]))
                    else:
                        _add(items, "source_connectivity", "fail",
                             "Oracle 原生直连失败，JDBC 兜底探测也失败：%s" % jmsg[:150])
                except Exception as je:
                    _add(items, "source_connectivity", "warn",
                         "Oracle 原生直连失败，JDBC 兜底探测异常（%s）——"
                         "物理备份走 SSH/rman 不受影响" % str(je)[:100])
            else:
                # 原生直连失败不代表引擎链路必然失败（某些库型走驱动器/
                # JDBC/SSH 通道），标 warn 并给出行内提示
                _add(items, "source_connectivity", "warn",
                     "原生直连失败（%s）——若该库型走 SSH/JDBC 通道可忽略此项，"
                     "但请确认凭据正确" % _err[:120])

    # 4) 备份工具就绪（复用引擎 preflight：本机 PATH / 远端 su 探测 / 自带插件）
    # engine 预置 None：构造失败时下面物理模式/归档探测不会 NameError
    engine = None
    try:
        engine = get_engine(db_type, task, getattr(config, "BACKUP_ROOT", "/tmp"))
        ok, msg = engine.preflight()
        _add(items, "backup_tools", "pass" if ok else "fail", str(msg)[:200])
    except Exception as e:
        _add(items, "backup_tools", "fail",
             "工具预检异常: %s" % str(e)[:140])

    # 4.5) 逻辑备份对象可读性抽样（目前仅达梦 JDBC 通道）
    #  2026-11-27 现场：DM7 的 SYSDBA.SYSALERTHISTORIES 在 all_tables 里有登记
    #  但 SELECT 报 "Invalid table or view name"，而预检全绿——用户直到备份
    #  失败才知道。这里把「元数据可读 / 对象可查」前置到预检。
    try:
        _mode = getattr(engine, "backup_mode", None)
    except Exception:
        _mode = None
    if db_type == "dameng" and _mode != BackupMode.PHYSICAL:
        level, msg = _sample_object_readability(task)
        if level:
            _add(items, "object_readability", level, msg)

    # 5) 物理备份附加提示
    try:
        mode = engine.backup_mode
        is_phys = mode == BackupMode.PHYSICAL
    except Exception:
        is_phys = False
    if is_phys:
        # 精细提示：按库型给出可核对的具体前置条件，而不是笼统的"请确认配置"。
        # Oracle 归档模式由下方 oracle_archivelog 项真实探测（pass/fail），
        # 此处不再重复告警；其余库型给出该库型物理备份的真实硬前提。
        _phys_hint = {
            "mysql": "MySQL 物理备份需 xtrabackup 版本与服务端匹配、datadir 可读",
            "mariadb": "MariaDB 物理备份需 mariabackup 版本匹配、datadir 可读",
            "postgresql": "PG 物理备份需 pg_basebackup 可执行、归档/replica 配置满足 PITR",
            "kingbase": "金仓物理备份需 sys_basebackup 可执行、归档配置满足 PITR",
            "opengauss": "openGauss 物理备份需 gs_basebackup 可执行",
            "dameng": "达梦物理备份需数据库处于 ARCHIVELOG（归档开启）",
            "oracle": "Oracle RMAN 备份的归档模式由下方「归档模式」项真实探测",
        }.get(db_type, "请确认该库型物理备份所需的归档/日志配置")
        _add(items, "physical_note", "warn" if db_type != "oracle" else "pass",
             "物理备份模式（%s）" % _phys_hint)
        # Oracle RMAN 临时目录预检（FIX-2026-001 P1）：自定义目录的可达性/
        # 可写性/根分区同盘风险，在提交前给出明确结论
        if db_type == "oracle":
            try:
                _eo = task.get("extra_options")
                _extra = json.loads(_eo) if isinstance(_eo, str) else (_eo or {})
                _rtd = str(_extra.get("rman_temp_dir") or "").strip()
                if not _rtd:
                    _add(items, "rman_dir", "pass",
                         "RMAN 目录未配置，使用默认 /u01/app/oracle/backup"
                         "（建议按实际挂载分区修改）")
                else:
                    _add(items, "rman_dir", "pass",
                         f"RMAN 目录（任务级）: {_rtd}；实际可写性在备份执行时"
                         f"强校验（oracle 用户 touch 探测），与根分区同盘将告警")
            except Exception as e:
                _add(items, "rman_dir", "unknown", "RMAN 目录预检异常: %s" % str(e)[:100])
            # Oracle 归档模式检测：NOARCHIVELOG 下 RMAN 无法热备活动数据文件
            # （ORA-19602，用户环境实测）——提交前阻断并给开启归档指引
            # 复用上面第 4 步已按 storage_root 正确构造的 engine：此处曾写
            # `_OE(task)` 少传 storage_root 参数，导致探测永远抛 TypeError
            # （"missing 1 required positional argument: 'storage_root'"），
            # 归档预检在 11g/19c 上全部失效——真实 bug，2026-11-23 修复。
            try:
                _eng = engine
                _arch = _eng._check_archive_mode()
                if _arch.get("mode") == "NOARCHIVELOG":
                    _add(items, "oracle_archivelog", "fail",
                         "数据库处于非归档模式，RMAN 热备将失败（ORA-19602）。"
                         "开启归档：sqlplus / as sysdba → shutdown immediate → "
                         "startup mount → alter database archivelog → alter database open；"
                         "或改用逻辑备份(expdp)")
                elif _arch.get("mode"):
                    _add(items, "oracle_archivelog", "pass",
                         "归档模式: %s" % _arch["mode"])
                else:
                    _add(items, "oracle_archivelog", "unknown",
                         "归档模式未能确认（%s）——NOARCHIVELOG 下 RMAN 会失败"
                         % (_arch.get("error") or "连接受限"))
            except Exception as e:
                _add(items, "oracle_archivelog", "unknown",
                     "归档模式预检异常: %s" % str(e)[:100])

    # 5.4) 数据目录卫生（PG 系/金仓 物理备份）：数据目录中存在不属于数据库
    # OS 用户的文件（如 root 落的 .bak）会让 pg_basebackup/sys_basebackup
    # 直接失败（170/171 实测两次命中）
    if is_phys and db_type in ("postgresql", "kingbase", "opengauss", "panwei"):
        try:
            from core import remote_dump as _rd
            _sh = _rd.resolve_ssh_host(task)
            if _sh:
                _os_user = _rd._PG_FAMILY_TOOLING[db_type]["check_user"]
                _client = _rd._connect(_sh)
                _dd_out, _e, _rc = _rd._probe_datadir(_client, db_type, _os_user)
                try:
                    _client.close()
                except Exception:
                    pass
                _dd = (_dd_out or "").strip().splitlines()
                _dd = _dd[0].strip() if _dd else ""
                if not _dd:
                    _add(items, "data_dir_hygiene", "unknown",
                         "未能定位数据目录（跳过卫生检查）")
                else:
                    _f_out, _e, _rc = _rd._probe_datadir(_client, db_type, _os_user,
                                                         foreign=True, datadir=_dd)
                    _bad = [l for l in (_f_out or "").splitlines() if l.strip()]
                    if _bad:
                        _add(items, "data_dir_hygiene", "fail",
                             f"数据目录 {_dd} 存在 {len(_bad)} 个不属于 {_os_user} "
                             f"的文件（{_bad[0]}）——将导致物理备份失败；"
                             f"请在数据库服务器 chown/chmod 或移出")
                    else:
                        _add(items, "data_dir_hygiene", "pass",
                             f"数据目录 {_dd} 属主正常")
            else:
                _add(items, "data_dir_hygiene", "skip",
                     "未绑定 SSH 主机，跳过数据目录卫生检查")
        except Exception as e:
            _add(items, "data_dir_hygiene", "unknown",
                 "数据目录卫生检查异常: %s" % str(e)[:100])

    # 5.5) 远端暂存目录（FIX-2026-001 延伸，全库型）：备份会在数据库服务器
    # 本地写入整库大小的临时产物，默认 /tmp 常在根分区
    try:
        # 达梦逻辑备份：若引擎判定会走 JDBC 通道（无 dexp/dimp），则在平台侧
        # 直接写产物，数据库服务器（可能是 Windows 的 D:\...）不需要暂存目录
        _dm_jdbc = False
        if db_type == "dameng" and not is_phys and engine is not None:
            try:
                _dm_jdbc = (engine._logical_route()[0] == "jdbc")
            except Exception:
                _dm_jdbc = False
        if db_type == "sqlserver" and not is_phys:
            # JDBC 逻辑通道在平台侧直接生成 .sql.gz，不占用数据库服务器
            # 的暂存目录，该提示不适用
            _add(items, "remote_stage", "skip",
                 "JDBC 逻辑通道产物直接写平台侧，无需数据库服务器暂存目录")
        elif _dm_jdbc:
            _add(items, "remote_stage", "skip",
                 "达梦 JDBC 逻辑导出通道产物直接写平台侧，"
                 "无需数据库服务器（含 Windows 实例）暂存目录")
        else:
            _eo2 = task.get("extra_options")
            _extra2 = json.loads(_eo2) if isinstance(_eo2, str) else (_eo2 or {})
            _bsd = str(_extra2.get("backup_stage_dir") or "").strip()
            if _bsd:
                _add(items, "remote_stage", "pass",
                     f"远端暂存目录（任务级）: {_bsd}；执行前将按上次成功备份大小"
                     f"做空间预算检查，与根分区同盘会告警")
            else:
                # 未配置时执行期会自动探测并优选非 tmpfs 数据盘（task_stage_dir），
                # 不再笼统告警，而是如实报出最终将使用的目录——判断完成后出结果。
                try:
                    from core import remote_dump as _rd
                    _stage = _rd.task_stage_dir(task)
                    _add(items, "remote_stage", "pass",
                         f"远端暂存目录未配置，执行期自动优选: {_stage}"
                         f"（避开 tmpfs/根分区；如需固定请在高级选项配置）")
                except Exception:
                    _add(items, "remote_stage", "pass",
                         "远端暂存目录未配置，执行期自动探测优选非根分区数据盘"
                         "（如需固定请在高级选项配置）")
    except Exception as e:
        _add(items, "remote_stage", "unknown", "暂存目录预检异常: %s" % str(e)[:100])

    # 5.6) 备份前坏块检测（A7 对标 DSG/鼎甲）：任务 extra.bad_block_check=1
    # 开启时在预检中真实检测源库数据块健康度，把「带病备份」风险前置暴露
    try:
        _extra3 = json.loads(_eo2) if isinstance(_eo2, str) else (_eo2 or {})
    except Exception:
        _extra3 = {}
    if _extra3.get("bad_block_check") and db_type != "file":
        try:
            from core import badblock_check as _bbc
            _mode = "full" if _extra3.get("bad_block_mode") == "full" else "fast"
            _r = _bbc.check_bad_blocks(task, mode=_mode)
            if _r.get("status") == "clean":
                _add(items, "bad_block", "pass", str(_r.get("message"))[:200])
            elif _r.get("status") == "corrupt":
                _add(items, "bad_block", "fail",
                     "%s（%s）" % (str(_r.get("message"))[:160],
                                   "; ".join(_r.get("details") or [])[:120]))
            elif _r.get("status") == "skip":
                _add(items, "bad_block", "warn", str(_r.get("message"))[:200])
            else:
                _add(items, "bad_block", "unknown", str(_r.get("message"))[:200])
        except Exception as e:
            _add(items, "bad_block", "unknown", "坏块检测异常: %s" % str(e)[:120])

    # 6) 平台存储空间
    du = _disk_usage()
    if du:
        total, used, free = du
        level = "pass" if free > 1024 ** 3 else ("warn" if free > 0 else "fail")
        _add(items, "disk_space", level,
             "平台存储可用 %s（共 %s）%s" % (
                 _human(free), _human(total),
                 "" if level == "pass" else "——空间紧张，备份可能中途失败"))
    else:
        _add(items, "disk_space", "unknown", "无法获取存储空间信息")

    return _summarize(items)


def precheck_restore(record: dict, target_host_info: dict = None,
                     target_db: str = None) -> dict:
    """对一条备份记录做「可恢复性」预检。

    record 为 backup_records 行；target_host_info 为可选的恢复目标主机
    （不传=本机恢复语义）；target_db 为可选目标库（仅做连通探测，不写数据）。
    """
    items = []
    import config
    from core import db, native_conn, remote_dump
    from core import backup_anomaly

    rec_id = record.get("id")
    db_type = (record.get("db_type") or "").lower()
    path = record.get("backup_path") or ""

    # 1) 产物存在
    if not path or not os.path.exists(path):
        _add(items, "artifact", "fail",
             "产物文件不存在（%s）——远端留存的备份请先确认已拉回平台" % (path or "空路径"))
        return _summarize(items)
    size = os.path.getsize(path)
    if size <= 0:
        _add(items, "artifact", "fail", "产物为空文件（0 B），恢复必然失败")
        return _summarize(items)
    _add(items, "artifact", "pass", "产物存在（%s，%s）" % (path, _human(size)))

    # 2) 完整性（sha256 基线比对）
    checksum = db.normalize_sha256(record.get("checksum"))
    if checksum:
        try:
            from core import db as _db
            actual = _db.sha256_file(path)
            if actual == checksum:
                _add(items, "integrity", "pass",
                     "sha256 校验一致（%s…）" % checksum[:12])
            else:
                _add(items, "integrity", "fail",
                     "sha256 不一致（记录 %s… / 实际 %s…）——产物已损坏或被改动"
                     % (checksum[:12], actual[:12]))
        except Exception as e:
            _add(items, "integrity", "unknown", "校验和计算失败: %s" % str(e)[:100])
    else:
        _add(items, "integrity", "unknown",
             "记录无 sha256 基线（历史记录），仅做结构探测")

    # 3) 结构探测（复用安全检测的嗅探：gzip/zip 首块可解 / tar 头 / 文本）
    try:
        fmt, ok, detail = backup_anomaly._sniff_head(path)
        if not ok:
            _add(items, "structure", "fail", "产物结构异常: %s" % detail)
        elif fmt == "gzip":
            _add(items, "structure", "pass", "压缩归档结构正常（%s）" % detail)
        else:
            _add(items, "structure", "pass", str(detail)[:120])
    except Exception as e:
        _add(items, "structure", "unknown", "结构探测失败: %s" % str(e)[:100])

    # 4) 恢复目标通道
    if target_host_info:
        try:
            _thi = target_host_info
            if not _thi.get("host_key"):
                # 未纳管主机（直接输入 user/host/port）没有 host_key：这里补齐，
                # 否则 _connect 抛 KeyError('host_key')，预检只会输出
                # 「不可达: 'host_key'」这种用户无法行动的信息（2026-11-27 实测）
                _thi = dict(_thi)
                _thi["host_key"] = "%s@%s:%s" % (
                    _thi.get("username") or "root",
                    _thi.get("hostname") or _thi.get("host") or "",
                    _thi.get("port") or 22)
            client = remote_dump._connect(_thi)
            client.close()
            _add(items, "target_channel", "pass",
                 "恢复目标 SSH 主机连通（%s）" % _thi.get("host_key"))
        except Exception as e:
            _add(items, "target_channel", "fail",
                 "恢复目标 SSH 主机不可达: %s（%s）"
                 % (str(e)[:100], (target_host_info.get("host_key")
                                   or target_host_info.get("hostname") or "")))
    else:
        _add(items, "target_channel", "pass",
             "恢复目标=平台本机（无需 SSH）")

    # 5) 恢复工具就绪
    tools = _RESTORE_TOOLS.get(db_type)
    if str(path).endswith(".jsonl"):
        # JDBC 逻辑产物（达梦 JDBC 通道等）：恢复在平台侧 JDBC 直连回放，
        # 不需要 dimp/impdp 客户端——按真实连接探测即可，不能误报"缺工具"。
        try:
            from core import models as _models
            _t = _models.get_task(record.get("task_id"), include_secret=True) or {}
            _t.setdefault("db_type", db_type)
            from core.engines.dameng_jdbc import DamengJDBCEngine
            ok, msg = DamengJDBCEngine(
                _t, getattr(config, "BACKUP_ROOT", "/tmp")).probe()
            _add(items, "restore_tools", "pass" if ok else "fail",
                 ("JDBC 逻辑产物恢复通道：%s（无需客户端工具）" % msg)[:200])
        except Exception as e:                       # noqa: BLE001
            _add(items, "restore_tools", "unknown",
                 "JDBC 恢复通道探测异常: %s" % str(e)[:120])
    elif not tools:
        _add(items, "restore_tools", "skip",
             "%s 无本机恢复工具要求（恢复在数据库服务器端执行）" % db_type)
    elif target_host_info:
        try:
            check_user = None
            from core.remote_dump import resolve_db_os_user
            check_user = resolve_db_os_user(None, target_host_info, db_type=db_type)
            missing, unknown = [], []
            for _tool in tools:
                if remote_dump.remote_has_tool(target_host_info, _tool,
                                               check_user=check_user):
                    continue
                # 探测本身失败（超时/连接抖动）≠ 工具缺失：给 unknown 放行，
                # 由执行阶段的真实报错决定；否则高负载库机会被误拦。
                _err = ""
                try:
                    _err = str(remote_dump.last_probe_error() or "")
                except Exception:      # noqa: BLE001
                    _err = ""
                if any(k in _err.lower() for k in
                       ("timeout", "timed out", "connection", "unavailable",
                        "socket", "reset")):
                    unknown.append("%s（探测异常: %s）" % (_tool, _err[:80]))
                else:
                    missing.append(_tool)
            if missing:
                # 2026-11-29：工具探测**不作为硬门槛**。踩到的真实场景：
                # 170 上 mysql 客户端在 /opt/mysql3306/bin（不在 root/mysql 用户
                # PATH），预检据此判"缺少工具"直接拦截，但引擎执行时有
                # resolve_remote_tool 多级解析 + 平台侧客户端可用，恢复其实能成。
                # 只对「产物损坏/主机不可达/空间不足」硬拦；工具问题给 warn。
                _add(items, "restore_tools", "warn",
                     "未在目标主机 PATH 中探测到: %s（执行时将用多级路径解析/"
                     "平台侧客户端回退，若仍失败会给出准确原因）"
                     % ", ".join(missing))
            elif unknown:
                _add(items, "restore_tools", "warn",
                     "恢复工具探测未完成（不算缺失，执行时以真实报错为准）: %s"
                     % "; ".join(unknown))
            else:
                _add(items, "restore_tools", "pass",
                     "恢复工具就绪（%s，OS 用户 %s）" % (", ".join(tools), check_user))
        except Exception as e:
            _add(items, "restore_tools", "unknown",
                 "远端工具探测失败: %s" % str(e)[:120])
    else:
        # 源实例恢复（target_host 未指定）：主流引擎恢复是 remote-first（经
        # SSH/Agent 通道在数据库服务器执行），必须先按任务解析远程通道探测
        # 远端工具——此前一律用本机 check_client，达梦/金仓/Oracle 等"平台
        # 机零安装"组合会被误报缺工具而拦截（恢复前自动校验引入时的必修项）。
        task_full = None
        ssh = None
        try:
            from core import models as _models
            task_full = _models.get_task(record.get("task_id"),
                                         include_secret=True) or {}
        except Exception:
            task_full = None
        if task_full and db_type not in ("file", "object_storage"):
            try:
                ssh = remote_dump.resolve_ssh_host(task_full)
            except Exception:
                ssh = None
        if ssh:
            try:
                check_user = None
                from core.remote_dump import resolve_db_os_user
                check_user = resolve_db_os_user(None, ssh, db_type=db_type)
                missing, unknown = [], []
                for _tool in tools:
                    if remote_dump.remote_has_tool(ssh, _tool,
                                                   check_user=check_user):
                        continue
                    _err = ""
                    try:
                        _err = str(remote_dump.last_probe_error() or "")
                    except Exception:      # noqa: BLE001
                        _err = ""
                    if any(k in _err.lower() for k in
                           ("timeout", "timed out", "connection", "unavailable",
                            "socket", "reset")):
                        unknown.append("%s（探测异常: %s）" % (_tool, _err[:80]))
                    else:
                        missing.append(_tool)
                if missing:
                    _add(items, "restore_tools", "warn",
                         "未在数据库服务器 PATH 中探测到: %s（执行时多级解析回退）"
                         % ", ".join(missing))
                elif unknown:
                    _add(items, "restore_tools", "warn",
                         "恢复工具探测未完成（不算缺失）: %s"
                         % "; ".join(unknown))
                else:
                    _add(items, "restore_tools", "pass",
                         "恢复工具就绪（%s，OS 用户 %s，通道 %s）"
                         % (", ".join(tools), check_user,
                            ssh.get("host_key") or "远程"))
            except Exception as e:
                _add(items, "restore_tools", "unknown",
                     "远端工具探测失败: %s" % str(e)[:120])
        else:
            # 无纳管 SSH/Agent 主机：真正的本机恢复，用引擎 check_client
            try:
                import config
                from core.engines import get_engine
                task = {"id": 0, "db_type": db_type, "name": "precheck",
                        "host": "127.0.0.1", "port": 0, "username": "",
                        "password": "", "db_name": target_db or ""}
                engine = get_engine(db_type, task,
                                    getattr(config, "BACKUP_ROOT", "/tmp"))
                ok, msg = engine.check_client()
                _add(items, "restore_tools", "pass" if ok else "fail",
                     str(msg)[:180])
            except Exception as e:
                _add(items, "restore_tools", "unknown",
                     "本机工具检查异常: %s" % str(e)[:120])

    # 6) 目标库连通（给出目标库时；只连不写）
    #    文件类恢复的「目标」是目录而不是数据库：此处不探测库连通，
    #    否则会给出「目标库直连失败」这种对用户完全无意义的告警。
    _target_is_path = (db_type or "").lower() in (
        "file", "object_storage", "docker", "k8s", "vm", "synology")
    if _target_is_path and target_db:
        _add(items, "target_db", "pass",
             "恢复目标为目录/对象（%s），不涉及数据库连通" % target_db)
    elif target_db and target_host_info is None:
        task_row = None
        try:
            task_row = db.query_one(
                "SELECT * FROM backup_tasks WHERE id=?", (record.get("task_id"),))
        except Exception:
            pass
        if task_row:
            try:
                from core import models
                t = models.get_task(task_row["id"], include_secret=True)
                conn = native_conn.connect(
                    db_type, t.get("host"), t.get("port"), target_db,
                    t.get("username"), t.get("password") or "", timeout=8)
                try:
                    conn.close()
                except Exception:
                    pass
                _add(items, "target_db", "pass",
                     "目标库 %s 可连通（恢复向导将在提交时做最终写入确认）" % target_db)
            except Exception as e:
                _add(items, "target_db", "warn",
                     "目标库直连失败（%s）——同库型恢复通常在源实例上执行，"
                     "此探测失败不一定阻断，请确认凭据与库名" % str(e)[:110])

    # 7) 平台存储空间（恢复解包临时空间）
    du = _disk_usage()
    if du and size > 0:
        free = du[2]
        need = size * 3  # 解包/解压经验倍数
        level = "pass" if free > need else ("warn" if free > size else "fail")
        _add(items, "restore_space", level,
             "平台可用 %s / 产物 %s（建议保留 3 倍解包空间）"
             % (_human(free), _human(size)))

    return _summarize(items)


def precheck_backup_by_id(task_id: int) -> dict:
    from core import models
    task = models.get_task(task_id, include_secret=True)
    if not task:
        raise ValueError("任务不存在: %s" % task_id)
    res = precheck_backup(task)
    res["task_id"] = task_id
    res["task_name"] = task.get("name") or ("任务 %s" % task_id)
    return res


def precheck_restore_by_id(record_id: int, target_host_id: int = None,
                           target_db: str = None) -> dict:
    from core import db, ssh_hosts
    rec = db.query_one("SELECT * FROM backup_records WHERE id=?", (record_id,))
    if not rec:
        raise ValueError("备份记录不存在: %s" % record_id)
    host_info = None
    if target_host_id:
        host_info = ssh_hosts.get_host(target_host_id, include_secret=True)
        if not host_info:
            raise ValueError("恢复目标主机不存在: %s" % target_host_id)
    res = precheck_restore(dict(rec), host_info, target_db)
    res["record_id"] = record_id
    try:
        from core import models as _m
        _t = _m.get_task(rec.get("task_id")) or {}
        res["biz_label"] = (_t.get("biz_label") or _t.get("name")
                            or ("记录 %s" % record_id))
    except Exception:
        res["biz_label"] = "记录 %s" % record_id
    return res
