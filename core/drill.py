# -*- coding: utf-8 -*-
"""容灾演练引擎：排程→执行→评估→闭环。"""
import os
import subprocess
import time
import json
import uuid
from datetime import datetime, timedelta, timezone

import core.db as db
from core import models

_logger = db.get_logger("drill")


def run_drill(drill_id: int) -> dict:
    """执行一次容灾演练，验证备份有效性并记录 RTO/RPO/评分。

    drill_type == "real_restore" 时走**真实恢复演练**通道：真恢复到演练
    专用临时库 → 行数校验 → 按结果评分 → 演练完销毁（其余类型保持原有
    元数据级检查语义）。
    """
    d = models.get_drill(drill_id)
    if not d:
        return {"ok": False, "message": "演练不存在"}

    models.update_drill(drill_id, {"status": "running", "started_at": db.now_iso()})

    if d.get("drill_type") == "real_restore":
        return _run_real_restore_drill(d, drill_id)
    if d.get("drill_type") == "switch":
        return _run_switch_drill(d, drill_id)
    _logger.info("[drill] 开始演练 %s: %s", drill_id, d.get("name"))

    rto_start = time.time()
    issues = []
    score = 100

    try:
        task = models.get_task(d.get("task_id"), include_secret=False)
        if not task:
            issues.append("任务不存在")
            score -= 50
            raise RuntimeError("任务不存在")

        # 1) 检查是否有成功备份
        records = models.list_records(task_id=d["task_id"], limit=5)
        success_recs = [r for r in records if r.get("status") in ("success", "simulated")]
        if not success_recs:
            issues.append("无可用备份记录")
            score -= 40
        else:
            latest = success_recs[0]
            path = latest.get("backup_path") or ""
            if not path or not os.path.isfile(path):
                issues.append(f"备份文件不存在: {path}")
                score -= 30
            else:
                size = os.path.getsize(path)
                if size == 0:
                    issues.append("备份文件大小为 0")
                    score -= 50

        # 2) 任务调度检查
        if not task.get("enabled"):
            issues.append("备份任务已停用")
            score -= 15
        if task.get("schedule_type") in (None, "none", ""):
            issues.append("未配置自动调度（仅手动执行）")
            score -= 10

        # 3) 连通性模拟检查
        drill_type = d.get("drill_type", "full_recovery")
        scenario_json = d.get("scenario") or "{}"
        try:
            scenario = json.loads(scenario_json)
        except Exception:
            scenario = {}

        if drill_type == "full_recovery":
            # 全恢复演练：验证备份文件完整性 + demo_count > 0
            if success_recs:
                demo_count = sum(1 for r in success_recs if r.get("is_simulated"))
                total = len(success_recs)
                if demo_count == total and total > 0:
                    issues.append("所有备份记录均为仿真（未经过真实验证）")
                    score -= 20

        elif drill_type == "partial" or drill_type == "table_recovery":
            # 对象级演练：检查是否有恢复工具可用
            obj_name = scenario.get("object_name") or scenario.get("table_name") or ""
            if not obj_name:
                issues.append("未指定验证对象名")
                score -= 25
            # 检查客户端是否存在
            db_type = task.get("db_type", "")
            clients = {
                "mysql": "mysql",
                "postgresql": "psql",
                "oracle": "sqlplus",
                "kingbase": "ksql",
                "dameng": "disql",
                "redis": "redis-cli",
                "mongodb": "mongosh",
            }
            client = clients.get(db_type, "")
            if client:
                from shutil import which
                if not which(client):
                    issues.append(f"客户端 {client} 未安装（限制自动化验证）")
                    score -= 15

        # 4) RTO 计算
        rto_end = time.time()
        rto = round(rto_end - rto_start, 1)
        if rto > 900:  # 15 分钟
            score -= 20
        elif rto > 300:
            score -= 10

        # 5) RPO 估算（基于最近备份时间）
        rpo = 0
        if success_recs:
            last_at = latest.get("finished_at") or latest.get("started_at") or ""
            try:
                last_dt = datetime.fromisoformat(last_at)
                if last_dt.tzinfo is None:
                    # 无时区信息则按本地时间处理
                    last_dt = last_dt.astimezone()
                rpo = round((datetime.now(timezone.utc).astimezone() - last_dt).total_seconds(), 1)
                if rpo < 0:
                    rpo = 0  # 时钟抖动保护
            except Exception:
                pass
        if rpo > 86400:  # 24h
            score -= 25
            issues.append(f"最近备份已在 {rpo / 3600:.0f}h 前（RPO 过长）")
        elif rpo > 14400:  # 4h
            score -= 10
            issues.append(f"RPO={rpo / 3600:.1f}h（建议 < 4h）")

        status = "success" if score >= 60 else "failed"
        report = {
            "score": score,
            "rto_sec": rto,
            "rpo_sec": rpo,
            "backup_count": len(success_recs),
            "simulated_count": sum(1 for r in success_recs if r.get("is_simulated")),
            "issues": issues,
            "recommendation": _gen_recommendation(score, issues, drill_type),
        }
        models.update_drill(drill_id, {
            "status": status, "finished_at": db.now_iso(),
            "rto_actual_sec": rto, "rpo_actual_sec": rpo,
            "score": score,
            "issues_found": json.dumps(issues, ensure_ascii=False),
            "report": json.dumps(report, ensure_ascii=False),
        })
        _logger.info("[drill] %s 完成 status=%s score=%d rto=%.1fs rpo=%.1fs",
                      drill_id, status, score, rto, rpo)
        return {"ok": True, "status": status, "score": score, "rto_sec": rto,
                "rpo_sec": rpo, "issues": issues}

    except Exception as e:
        score = max(score - 40, 0)
        issues.append(f"演练异常: {e}")
        models.update_drill(drill_id, {
            "status": "failed", "finished_at": db.now_iso(),
            "score": 0, "issues_found": json.dumps(issues, ensure_ascii=False),
        })
        return {"ok": False, "status": "failed", "score": 0,
                "message": f"演练异常: {e}", "issues": issues}


# ---------------------------------------------------------------------------
# 真实恢复演练（P0-1：真恢复 → 数据校验 → 评分 → 销毁）
# ---------------------------------------------------------------------------

def _pick_latest_restore_record(task_id: int) -> tuple:
    """选最近一次可用于恢复演练的成功备份记录。返回 (record, fail_reason)。"""
    records = models.list_records(task_id=task_id, limit=10)
    for r in records:
        if r.get("status") not in ("success",):
            continue
        path = r.get("backup_path") or ""
        if path and os.path.isfile(path):
            return r, ""
    return None, "近 10 次备份中没有产物文件可用的成功记录"


def _drill_verify_rows(task: dict, drill_db: str, password: str) -> tuple:
    """行数校验：源库 vs 演练库逐表行数。返回 (rows, match_all, issues)。"""
    import pymysql
    rows = []
    issues = []
    match_all = True
    try:
        conn = pymysql.connect(
            host=str(task.get("host") or "127.0.0.1"),
            port=int(task.get("port") or 3306),
            user=str(task.get("username") or "root"),
            password=password or "", charset="utf8mb4", connect_timeout=10)
    except Exception as e:
        return [], False, [f"校验连接失败: {e}"]
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=%s AND table_type='BASE TABLE' "
                "ORDER BY table_name", (task.get("db_name"),))
            tables = [r[0] for r in cur.fetchall()]
            for t in tables:
                def _count(dbname):
                    cur.execute(
                        "SELECT table_rows FROM information_schema.tables "
                        "WHERE table_schema=%s AND table_name=%s",
                        (dbname, t))
                    r = cur.fetchone()
                    # information_schema.table_rows 对 InnoDB 是估算值，
                    # 小表用 COUNT(*) 精确核对
                    est = int(r[0] or 0) if r else 0
                    if est <= 20000:
                        cur.execute(f"SELECT COUNT(*) FROM `{dbname}`.`{t}`")
                        return int(cur.fetchone()[0])
                    return est
                src = _count(task.get("db_name"))
                dill = _count(drill_db)
                ok = (src == dill)
                if not ok:
                    match_all = False
                rows.append({"table": t, "source": src, "drill": dill,
                             "match": ok})
    except Exception as e:
        issues.append(f"行数校验异常: {e}")
        match_all = False
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return rows, match_all, issues


def _drop_drill_db(task: dict, drill_db: str, password: str) -> bool:
    """销毁演练库（演练完即焚；失败不抛出，由报告标注）。"""
    import pymysql
    try:
        conn = pymysql.connect(
            host=str(task.get("host") or "127.0.0.1"),
            port=int(task.get("port") or 3306),
            user=str(task.get("username") or "root"),
            password=password or "", charset="utf8mb4", connect_timeout=10)
        try:
            with conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS `{drill_db}`")
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as e:
        _logger.warning("[drill] 演练库销毁失败 %s: %s", drill_db, e)
        return False


# ---------------------------------------------------------------------------
# 真实恢复演练：非 MySQL 库型的沙箱适配（2026-11-28 P0-4 扩面）
#
# 沙箱语义统一为「库 / 模式级隔离」，绝不触碰生产库名：
#   PG 系（postgresql/kingbase/opengauss/panwei/highgo/uxdb）→ CREATE DATABASE
#   Oracle（CDB 根容器需 C## 前缀）→ CREATE USER + 授权，恢复走 impdp REMAP_SCHEMA
#   达梦（无库级隔离，与 Oracle schema 克隆同构）→ CREATE SCHEMA
# 校验一律「源库 vs 演练库逐表 COUNT(*)」；用完即焚（DROP ... CASCADE）。
# ---------------------------------------------------------------------------

_PG_FAMILY_DRILL = ("postgresql", "kingbase", "opengauss", "panwei",
                    "highgo", "uxdb")
_REAL_DRILL_TYPES = ("mysql", "mariadb") + _PG_FAMILY_DRILL + ("oracle", "dameng")


def _pg_conn(task: dict, dbname: str, password: str, timeout: int = 10):
    """建一条 PG 系连接（autocommit，便于 CREATE/DROP DATABASE）。"""
    import psycopg2
    conn = psycopg2.connect(
        host=str(task.get("host") or "127.0.0.1"),
        port=int(task.get("port") or 5432),
        user=str(task.get("username") or "postgres"),
        password=password or "", dbname=dbname, connect_timeout=timeout)
    try:
        conn.autocommit = True
    except Exception:  # noqa: BLE001
        pass
    return conn


def _pg_maint_conn(task: dict, password: str):
    """探测可用的维护库（金仓 V9R1 无 postgres 库，需候选）。"""
    last = None
    for cand in ("postgres", "kingbase", "template1"):
        try:
            return _pg_conn(task, cand, password)
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError("无法连接 PG 系维护库（postgres/kingbase/template1 均失败）：%s"
                       % str(last)[:200])


def _pg_drill_tables(task: dict, password: str) -> list:
    """源库业务表清单（public schema 优先，其次任务 extra.schemas 首个）。"""
    extra = task.get("extra_options") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except Exception:  # noqa: BLE001
            extra = {}
    schemas = extra.get("schemas") or []
    if isinstance(schemas, str):
        schemas = [x.strip() for x in schemas.split(",") if x.strip()]
    out = []
    conn = _pg_conn(task, str(task.get("db_name") or "postgres"), password)
    try:
        with conn.cursor() as cur:
            for sch in (list(schemas) or ["public"]):
                cur.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname=%s "
                    "ORDER BY 1", (sch,))
                for (t,) in cur.fetchall():
                    out.append((sch, t))
    finally:
        conn.close()
    return out


def _drill_create_pg(task: dict, drill: str, pw: str) -> tuple:
    try:
        conn = _pg_maint_conn(task, pw)
        try:
            with conn.cursor() as cur:
                cur.execute('CREATE DATABASE "%s"' % drill.replace('"', '""'))
        finally:
            conn.close()
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, "创建演练库失败: %s" % str(e)[:200]


def _drill_verify_pg(task: dict, drill: str, pw: str) -> tuple:
    rows, issues = [], []
    match_all = True
    try:
        cs = _pg_conn(task, str(task.get("db_name") or "postgres"), pw)
        cd = _pg_conn(task, drill, pw)
    except Exception as e:  # noqa: BLE001
        return [], False, ["校验连接失败: %s" % str(e)[:200]]
    try:
        for sch, t in _pg_drill_tables(task, pw):
            q = 'SELECT COUNT(*) FROM "%s"."%s"' % (
                sch.replace('"', '""'), t.replace('"', '""'))
            try:
                with cs.cursor() as c1:
                    c1.execute(q)
                    src = int(c1.fetchone()[0])
                with cd.cursor() as c2:
                    c2.execute(q)
                    dst = int(c2.fetchone()[0])
            except Exception as e:  # noqa: BLE001
                issues.append("表 %s.%s 行数查询失败: %s" % (sch, t, str(e)[:120]))
                match_all = False
                continue
            ok = (src == dst)
            if not ok:
                match_all = False
            rows.append({"table": "%s.%s" % (sch, t), "source": src,
                         "drill": dst, "match": ok})
    except Exception as e:  # noqa: BLE001
        issues.append("行数校验异常: %s" % str(e)[:200])
        match_all = False
    finally:
        for c in (locals().get("cs"), locals().get("cd")):
            try:
                if c:
                    c.close()
            except Exception:  # noqa: BLE001
                pass
    return rows, match_all, issues


def _drill_drop_pg(task: dict, drill: str, pw: str) -> bool:
    try:
        conn = _pg_maint_conn(task, pw)
        try:
            with conn.cursor() as cur:
                # 先把残留连接踢掉（金仓不支持 DROP DATABASE ... WITH (FORCE)）
                try:
                    cur.execute(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname=%s AND pid<>pg_backend_pid()", (drill,))
                except Exception:  # noqa: BLE001
                    pass
                cur.execute('DROP DATABASE IF EXISTS "%s"'
                            % drill.replace('"', '""'))
        finally:
            conn.close()
        return True
    except Exception as e:  # noqa: BLE001
        _logger.warning("[drill] PG 系演练库销毁失败 %s: %s", drill, e)
        return False


def _drill_oracle_sql(task: dict, statements: list,
                      timeout: int = 600) -> tuple:
    """以 sysdba 在 Oracle 服务器执行一组 SQL（SFTP 写文件，避免引号嵌套）。"""
    from core import remote_dump
    from core.engines.file import _ssh_exec_pipe
    import shlex as _shlex
    ssh = remote_dump.resolve_ssh_host(task)
    if not ssh:
        raise RuntimeError("Oracle 恢复演练需要在数据库服务器执行，任务未纳管 SSH 主机")
    os_user = str(((task.get("extra_options") or {}) if isinstance(
        task.get("extra_options"), dict) else {}).get("db_os_user") or "oracle")
    client = remote_dump._connect(ssh)
    # 演练 SQL 落任务脚本目录（/tmp 常挂 noexec，且失败后残留）
    rf = remote_dump.script_dir(client, task, "drill") + \
        "/.aidbm_drill_%s.sql" % uuid.uuid4().hex[:8]
    try:
        # 普通 SQL 必须自带 `;`，否则 sqlplus 停在续行等待、读到 exit 后
        # 直接退出且**没有任何输出**（2026-11-28 实测：查询"成功"但结果空）。
        lines = []
        for s in statements:
            s = str(s).rstrip()
            low = s.lower()
            # 只给 DML/DDL 开头且缺分号的补；PL/SQL 块（declare/begin/end）
            # 与 set/whenever 指令绝不能补分号
            if s and not s.endswith((";", "/")) and low.startswith(
                    ("select", "insert", "update", "delete", "create",
                     "drop", "grant", "alter", "truncate", "merge")):
                s += ";"
            lines.append(s)
        sftp = client.open_sftp()
        try:
            with sftp.open(rf, "w") as f:
                f.write("set pagesize 0 feedback off heading off\n"
                        + "\n".join(lines) + "\nexit\n")
        finally:
            sftp.close()
        # -L（登录失败不重试）+ stdin 重定向 + 外层 timeout：sqlplus 在
        # 恢复刚结束时可能停在「等待输入」，没有这三样会挂到 SSH 超时
        # （2026-11-28 真机：600s 已收 0 字节）。
        inner = ("timeout %d sqlplus -s -L / as sysdba @%s < /dev/null"
                 % (max(int(timeout) - 20, 60), rf))
        shell = remote_dump._wrap_login(
            "su - %s -c %s" % (_shlex.quote(os_user), _shlex.quote(inner)))
        out, err, rc = _ssh_exec_pipe(client, shell, timeout=timeout)
        txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
        return txt, err, rc
    finally:
        try:
            client.exec_command("rm -f %s" % rf)
        except Exception:  # noqa: BLE001
            pass
        client.close()


def _oracle_drill_user(task: dict, base: str) -> str:
    """演练 schema 名：CDB 根容器必须 C## 前缀（复用引擎的探测）。"""
    import config
    name = str(base or "").upper()
    try:
        from core.engines import get_engine
        eng = get_engine("oracle", task, config.BACKUP_ROOT)
        return str(eng.clone_target_schema(name) or name).upper()
    except Exception:  # noqa: BLE001
        return name


def _drill_create_oracle(task: dict, drill: str, pw: str) -> tuple:
    user = _oracle_drill_user(task, drill)
    sql = [
        "whenever sqlerror continue",
        "declare n number;",
        "begin",
        "  select count(*) into n from all_users where username='%s';" % user,
        "  if n = 0 then",
        "    execute immediate 'create user %s identified by \"Aidbm_Drill_2026\"';"
        % user,
        "    execute immediate 'grant create session, create table to %s';" % user,
        "    execute immediate 'grant unlimited tablespace to %s';" % user,
        "  end if;",
        "end;",
        "/",
    ]
    try:
        txt, _err, _rc = _drill_oracle_sql(task, sql)
        if "ORA-" in (txt or "").upper():
            bad = [x for x in (txt or "").splitlines() if "ORA-" in x.upper()]
            return False, "创建演练用户失败: %s" % (bad[0][:160] if bad else "")
        return True, user
    except Exception as e:  # noqa: BLE001
        return False, "创建演练用户异常: %s" % str(e)[:200]


def _drill_verify_oracle(task: dict, drill_user: str, pw: str) -> tuple:
    src = str(task.get("db_name") or "").upper()
    # db_name 是服务名（连接）时，源 schema 取 extra.schemas / username
    extra = task.get("extra_options") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except Exception:  # noqa: BLE001
            extra = {}
    schemas = extra.get("schemas") or []
    if isinstance(schemas, str):
        schemas = [x.strip() for x in schemas.split(",") if x.strip()]
    src_schema = str((schemas or [extra.get("schema")
                                  or task.get("username") or src])[0]).upper()
    rows, issues, match_all = [], [], True
    try:
        tbl_txt, _e, _rc = _drill_oracle_sql(task, [
            "select table_name from all_tables where owner='%s' "
            "and nested='NO' order by 1" % src_schema])
        tables = [x.strip() for x in (tbl_txt or "").splitlines()
                  if x.strip() and not x.strip().startswith(("ORA-", "SP2-",
                                                             "no rows"))]
        if not tables:
            return [], False, ["源 schema %s 没有业务表" % src_schema]

        def _counts(owner: str) -> dict:
            """一条 UNION ALL 查完所有表——逐表各起一次 sqlplus 会在 CDB 上
            直接超时（实测 1 张表就 300s+，2026-11-28 真机命中）。"""
            parts = [
                "select '%s'||'|'||count(*) from \"%s\".\"%s\""
                % (t.replace("'", "''"), owner, t) for t in tables]
            txt, _e1, _r1 = _drill_oracle_sql(
                task, [" union all ".join(parts) + ";"], timeout=900)
            out = {}
            for line in (txt or "").splitlines():
                line = line.strip()
                if "|" not in line:
                    continue
                key, val = line.rsplit("|", 1)
                if val.strip().isdigit():
                    out[key.strip()] = int(val.strip())
            return out

        s_map = _counts(src_schema)
        d_map = _counts(drill_user)
        for t in tables:
            s = s_map.get(t, -1)
            d = d_map.get(t, -1)
            ok = (s == d and s >= 0)
            if not ok:
                match_all = False
            rows.append({"table": t, "source": s, "drill": d, "match": ok})
    except Exception as e:  # noqa: BLE001
        issues.append("Oracle 行数校验异常: %s" % str(e)[:200])
        match_all = False
    return rows, match_all, issues


def _drill_drop_oracle(task: dict, drill_user: str, pw: str) -> bool:
    try:
        txt, _e, _rc = _drill_oracle_sql(task, [
            "whenever sqlerror continue",
            'drop user "%s" cascade;' % drill_user])
        if "ORA-01918" in (txt or "").upper():     # 用户本就不存在 = 已清理
            return True
        return "ORA-" not in (txt or "").upper()
    except Exception as e:  # noqa: BLE001
        _logger.warning("[drill] Oracle 演练用户销毁失败 %s: %s", drill_user, e)
        return False


def _drill_create_dm(task: dict, drill: str, pw: str) -> tuple:
    """达梦：DM8 无库级隔离，用独立 schema 作沙箱。

    **schema 名必须大写**：DM8 默认 CASE_SENSITIVE=1，带引号的小写标识符与
    未加引号（自动大写）的不是同一个；dimp 的 REMAP_SCHEMA 目标按大写处理，
    建小写沙箱会得到「恢复 rc=0 但目标 schema 空」的假成功（2026-11-28 实测）。
    """
    sch = str(drill).upper()
    try:
        import dmPython
        conn = dmPython.connect(user="SYSDBA", password=pw or "",
                                server=str(task.get("host") or "127.0.0.1"),
                                port=int(task.get("port") or 5236),
                                login_timeout=10)
        try:
            cur = conn.cursor()
            try:
                cur.execute('CREATE SCHEMA "%s" AUTHORIZATION "SYSDBA"' % sch)
            except Exception as e:  # noqa: BLE001
                if "-2103" not in str(e) and "-2108" not in str(e):
                    raise
            cur.close()
        finally:
            conn.close()
        return True, sch
    except Exception as e:  # noqa: BLE001
        return False, "创建演练 schema 失败: %s" % str(e)[:200]


def _drill_verify_dm(task: dict, drill: str, pw: str) -> tuple:
    rows, issues, match_all = [], [], True
    # 达梦的 db_name 是「库名（DAMENG）」，源 schema 必须取任务 extra.schemas/
    # schema/owner —— 拿库名当 owner 查 dba_tables 恒 0 行，会让演练误判
    # 「恢复产物为空」（2026-11-28 真机命中）。
    _extra = task.get("extra_options") or {}
    if isinstance(_extra, str):
        try:
            _extra = json.loads(_extra)
        except Exception:  # noqa: BLE001
            _extra = {}
    _schemas = _extra.get("schemas") or []
    if isinstance(_schemas, str):
        _schemas = [x.strip() for x in _schemas.split(",") if x.strip()]
    src = str((_schemas or [_extra.get("schema") or _extra.get("owner")
                            or task.get("username") or task.get("db_name")
                            or "SYSDBA"])[0]).upper()
    try:
        import dmPython
        conn = dmPython.connect(user="SYSDBA", password=pw or "",
                                server=str(task.get("host") or "127.0.0.1"),
                                port=int(task.get("port") or 5236),
                                login_timeout=10)
    except Exception as e:  # noqa: BLE001
        return [], False, ["校验连接失败: %s" % str(e)[:200]]
    try:
        cur = conn.cursor()
        cur.execute("select table_name from dba_tables where owner=? order by 1",
                    (src,))
        tables = [r[0] for r in cur.fetchall() if r and r[0]
                  and not str(r[0]).startswith("##")]
        for t in tables:
            def _cnt(owner):
                cur.execute('select count(*) from "%s"."%s"' % (owner, t))
                r = cur.fetchone()
                return int(r[0]) if r else -1
            try:
                s = _cnt(src)
                d = _cnt(drill.upper())
            except Exception as e:  # noqa: BLE001
                issues.append("表 %s 行数查询失败: %s" % (t, str(e)[:120]))
                match_all = False
                continue
            ok = (s == d)
            if not ok:
                match_all = False
            rows.append({"table": t, "source": s, "drill": d, "match": ok})
        cur.close()
    except Exception as e:  # noqa: BLE001
        issues.append("达梦行数校验异常: %s" % str(e)[:200])
        match_all = False
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return rows, match_all, issues


def _drill_drop_dm(task: dict, drill: str, pw: str) -> bool:
    try:
        import dmPython
        conn = dmPython.connect(user="SYSDBA", password=pw or "",
                                server=str(task.get("host") or "127.0.0.1"),
                                port=int(task.get("port") or 5236),
                                login_timeout=10)
        try:
            cur = conn.cursor()
            try:
                cur.execute('DROP SCHEMA "%s" CASCADE' % drill.upper())
            except Exception as e:  # noqa: BLE001
                if "-2103" not in str(e) and "-2108" not in str(e):
                    raise
            cur.close()
        finally:
            conn.close()
        return True
    except Exception as e:  # noqa: BLE001
        _logger.warning("[drill] 达梦演练 schema 销毁失败 %s: %s", drill, e)
        return False


# ---------------------------------------------------------------------------
# 第三台主机恢复演练（容灾一体机需求：恢复到独立主机验证一致性，不碰生产源）
# ---------------------------------------------------------------------------

def _remote_mysql_exec(host_info: dict, sql: str, timeout: int = 30) -> tuple:
    """在纳管主机上经 SSH 执行 mysql SQL（零安装：用目标机自带客户端）。

    SQL 经 SFTP 写临时文件再重定向输入，避免多层引号嵌套（历史教训：
    SSH 远端 SQL 引号嵌套必翻车）。返回 (stdout, stderr, rc)。
    """
    from core import remote_dump
    from core.engines.file import _ssh_exec_pipe
    import shlex as _shlex
    client = remote_dump._connect_isolated(host_info)
    # 临时 SQL 落任务脚本目录（此处可能没有 task 上下文，走 host 维度兜底）
    _task_ctx = {"id": 0, "ssh_host_key": (host_info or {}).get("host_key")
                 or (host_info or {}).get("hostname") or "local"}
    try:
        _sdir = remote_dump.script_dir(client, _task_ctx, "drill")
    except Exception:      # noqa: BLE001
        _sdir = "/var/tmp/aidbm_drill"
    rf = "%s/.aidbm_drill_%d.sql" % (_sdir, int(time.time() * 1000) % 100000000)
    try:
        sftp = client.open_sftp()
        try:
            with sftp.open(rf, "w") as f:
                f.write(sql)
        finally:
            sftp.close()
        shell = ("bash -lc 'MYSQL=$(command -v mysql || ls /opt/mysql*/bin/mysql 2>/dev/null | head -1); "
                 "\"$MYSQL\" --no-defaults -u%s -p%s < %s 2>&1'"
                 % (_shlex.quote(str(host_info.get("username") or "root")),
                    _shlex.quote(str(host_info.get("password") or "")), rf))
        return _ssh_exec_pipe(client, shell, timeout=timeout)
    finally:
        try:
            client.exec_command("rm -f %s" % rf)
        except Exception:
            pass
        client.close()


def _drill_verify_rows_remote(task: dict, host_info: dict, drill_db: str,
                              password: str) -> tuple:
    """跨主机演练校验：源库在源主机查、演练库在第三台主机查，逐表行数比对。"""
    import pymysql
    rows, issues = [], []
    match_all = True
    try:
        conn = pymysql.connect(
            host=str(task.get("host") or "127.0.0.1"),
            port=int(task.get("port") or 3306),
            user=str(task.get("username") or "root"),
            password=password or "", charset="utf8mb4", connect_timeout=10)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=%s AND table_type='BASE TABLE' ORDER BY table_name",
                (task.get("db_name"),))
            tables = [r[0] for r in cur.fetchall()]
        with conn.cursor() as cur:
            src_counts = {}
            for t in tables:
                cur.execute("SELECT COUNT(*) FROM `%s`.`%s`" % (
                    task.get("db_name").replace("`", "``"), t.replace("`", "``")))
                src_counts[t] = int(cur.fetchone()[0])
        conn.close()

        # 第三台主机：一次性 SQL 输出演练库逐表行数（按表名 TSV）
        sql = ("SELECT table_name, table_rows FROM information_schema.tables "
               "WHERE table_schema='%s' AND table_type='BASE TABLE';\n"
               % drill_db.replace("'", "''"))
        for t in tables:
            sql += "SELECT '%s', COUNT(*) FROM `%s`.`%s`;\n" % (
                t.replace("'", "''"), drill_db.replace("`", "``"),
                t.replace("`", "``"))
        out, err, rc = _remote_mysql_exec(host_info, sql, timeout=60)
        text = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
        counts = {}
        for line in text.splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2 and parts[0]:
                try:
                    counts[parts[0]] = int(parts[1])
                except ValueError:
                    pass
        for t in tables:
            dcount = counts.get(t)
            ok = (dcount == src_counts.get(t))
            if not ok:
                match_all = False
            rows.append({"table": t, "source": src_counts.get(t),
                         "drill": dcount if dcount is not None else "missing",
                         "match": ok})
    except Exception as e:
        issues.append("跨主机行数校验异常: %s" % str(e)[:150])
        match_all = False
    return rows, match_all, issues


def _run_real_restore_drill(d: dict, drill_id: int) -> dict:
    """真实恢复演练：真恢复到演练专用临时库 → 行数校验 → 评分 → 销毁。

    隔离边界（诚实口径）：库级隔离（drill_ 前缀临时库，不触碰生产库），
    不是 VM/网络级沙箱；当前支持 MySQL/MariaDB，其余库型明确拒绝并
    引导使用恢复校验（restore_verify）通道。
    """
    rto_start = time.time()
    issues = []
    score = 100
    task = models.get_task(d.get("task_id"), include_secret=True)
    report_extra = {"mode": "real"}
    status = "failed"
    pw_plain = ""
    # 第三台主机演练：scenario.target_host_id（纳管主机 ID）在 try 内解析
    target_host_id = 0
    target_host_info = None
    # 必须在外层 try 之前初始化：_pick_latest_restore_record / import scheduler
    # 等任一步抛异常都会走 except 兜底，那里要读 created_ok 决定是否销毁临时库。
    # 此前只在内层赋初值，早异常触发 UnboundLocalError 使演练永久 running（P1-11）。
    created_ok = False

    def _finish(score_, status_, issues_, report_):
        rto = round(time.time() - rto_start, 1)
        report_.update({"score": score_, "rto_sec": rto, "issues": issues_,
                        "recommendation": _gen_recommendation(
                            score_, issues_, "real_restore")})
        models.update_drill(drill_id, {
            "status": status_, "finished_at": db.now_iso(),
            "rto_actual_sec": rto, "score": score_,
            "issues_found": json.dumps(issues_, ensure_ascii=False),
            "report": json.dumps(report_, ensure_ascii=False),
        })
        _logger.info("[drill] 真实演练 %s 完成 status=%s score=%s rto=%.1fs",
                     drill_id, status_, score_, rto)
        return {"ok": status_ == "success", "status": status_,
                "score": score_, "rto_sec": rto, "issues": issues_}

    try:
        if not task:
            return _finish(0, "failed", ["任务不存在"], report_extra)
        db_type = (task.get("db_type") or "").lower()
        if db_type not in _REAL_DRILL_TYPES:
            return _finish(
                0, "failed",
                [f"真实恢复演练暂不支持 {db_type}（已支持 MySQL 系 / PG 系 / "
                 f"Oracle / 达梦）；其它库型请使用恢复校验通道"],
                report_extra)
        if not task.get("db_name"):
            return _finish(0, "failed", ["任务未指定源库（db_name）"], report_extra)

        # 第三台主机演练：scenario.target_host_id=纳管主机 ID（独立于源端）
        _scenario = d.get("scenario") or {}
        if isinstance(_scenario, str):
            try:
                _scenario = json.loads(_scenario)
            except Exception:
                _scenario = {}
        target_host_id = int(_scenario.get("target_host_id") or 0)
        if target_host_id:
            from core import ssh_hosts as _ssh_hosts
            target_host_info = _ssh_hosts.get_host(target_host_id, include_secret=True)
            if not target_host_info:
                report_extra["mode"] = "real_remote"
                return _finish(0, "failed",
                               ["第三台主机（ID=%s）不存在" % target_host_id],
                               report_extra)
            if target_host_info.get("protected"):
                return _finish(0, "failed",
                               ["第三台主机已被标记为受保护资源，禁止作为演练目标"],
                               report_extra)
            report_extra.update({
                "mode": "real_remote", "target_host_id": target_host_id,
                "target_host": "%s:%s" % (target_host_info.get("hostname"),
                                          target_host_info.get("port", 22))})

        rec, reason = _pick_latest_restore_record(task["id"])
        if not rec:
            return _finish(0, "failed", [reason], report_extra)
        report_extra["restore_record_id"] = rec.get("id")
        report_extra["restore_record_path"] = rec.get("backup_path")

        # RPO：备份完成距演练开始的时长（真实恢复链路的 RPO 上界）
        rpo = 0
        try:
            last_at = rec.get("finished_at") or rec.get("started_at") or ""
            last_dt = datetime.fromisoformat(last_at)
            if last_dt.tzinfo is None:
                last_dt = last_dt.astimezone()
            rpo = round(max((datetime.now(timezone.utc).astimezone()
                             - last_dt).total_seconds(), 0), 1)
        except Exception:
            pass
        report_extra["rpo_sec"] = rpo

        # 1) 演练专用临时库（drill_ 前缀，绝不触碰生产库名）
        from core import scheduler
        # 库名带随机后缀：秒级时间戳在并发/重试时会撞名，撞名后 CREATE 失败
        # 且 finally 仍会 DROP → 可能删掉另一场演练正在使用的库。
        import uuid as _uuid
        drill_db = (f"drill_t{task['id']}_{time.strftime('%Y%m%d%H%M%S')}_"
                    f"{_uuid.uuid4().hex[:8]}")
        report_extra["drill_db"] = drill_db
        cleanup_ok = False
        created_ok = False   # 只有本次真正建成功的库才允许在收尾时销毁
        try:
            import pymysql
            pw_plain = db.decrypt_secret(str(task.get("password") or ""))
            if target_host_info and db_type not in ("mysql", "mariadb"):
                issues.append("第三台主机（独立主机）演练当前仅支持 MySQL 系；"
                              "其它库型的跨主机通道暂未开放")
                return _finish(0, "failed", issues, report_extra)
            if target_host_info:
                # 第三台主机通道：演练库建在独立主机，源端生产主机零触碰
                _create_sql = ("CREATE DATABASE IF NOT EXISTS `%s` "
                               "DEFAULT CHARSET utf8mb4;\n" % drill_db)
                _out, _err, _rc = _remote_mysql_exec(
                    target_host_info, _create_sql, timeout=30)
                if _rc != 0 and b"ERROR" in (_err or b""):
                    issues.append("第三台主机建演练库失败: %s" % str(_err)[:150])
                    return _finish(0, "failed", issues, report_extra)
                created_ok = True
            elif db_type in ("mysql", "mariadb"):
                conn = pymysql.connect(
                    host=str(task.get("host") or "127.0.0.1"),
                    port=int(task.get("port") or 3306),
                    user=str(task.get("username") or "root"),
                    password=pw_plain or "", charset="utf8mb4", connect_timeout=10)
                try:
                    with conn.cursor() as cur:
                        cur.execute(f"CREATE DATABASE `{drill_db}` "
                                    "DEFAULT CHARSET utf8mb4")
                    conn.commit()
                    created_ok = True
                finally:
                    conn.close()
            elif db_type in _PG_FAMILY_DRILL:
                _ok, _msg = _drill_create_pg(task, drill_db, pw_plain)
                if not _ok:
                    issues.append(_msg)
                    return _finish(0, "failed", issues, report_extra)
                created_ok = True
            elif db_type == "oracle":
                _ok, _info = _drill_create_oracle(task, drill_db, pw_plain)
                if not _ok:
                    issues.append(_info)
                    return _finish(0, "failed", issues, report_extra)
                # Oracle 返回实际 schema 名（CDB 根容器会加 C## 前缀）
                drill_db = _info or drill_db
                report_extra["drill_db"] = drill_db
                created_ok = True
            elif db_type == "dameng":
                _ok, _msg = _drill_create_dm(task, drill_db, pw_plain)
                if not _ok:
                    issues.append(_msg)
                    return _finish(0, "failed", issues, report_extra)
                # 返回实际 schema 名（达梦统一大写），后续恢复/校验/销毁都用它
                drill_db = _msg or drill_db
                report_extra["drill_db"] = drill_db
                created_ok = True

            # 2) 真实恢复（复用生产恢复通道，走 backup_records 审计）
            # drill_mode：禁止引擎执行 RESET MASTER / GTID 清理——演练恢复
            # 到临时库时不能把生产实例的 binlog 与主从状态一起清掉。
            _restore_kw = dict(operator="drill-real", drill_mode=True)
            if db_type == "oracle":
                # Oracle 语义：target_db 是**服务名**（连接用），异名 schema 必须
                # 走 target_schema（引擎生成 REMAP_SCHEMA）。此前把沙箱 schema
                # 当服务名传，impdp 实际没 REMAP，演练库查无表（真机命中）。
                _restore_kw["target_db"] = str(task.get("db_name") or "")
                _restore_kw["target_schema"] = drill_db
            else:
                _restore_kw["target_db"] = drill_db
            if target_host_id:
                _restore_kw["target_host_id"] = target_host_id
            result = scheduler.run_restore_now(rec["id"], **_restore_kw)
            rto = round(time.time() - rto_start, 1)
            restore_ok = bool(result) and result.get("status") == "success"
            report_extra["restore"] = {
                "ok": restore_ok,
                "message": (result or {}).get("message", "")[:300],
            }
            if not restore_ok:
                issues.append(f"真实恢复失败: "
                              f"{(result or {}).get('message', '')[:150]}")
                return _finish(0, "failed", issues, report_extra)

            # 3) 数据校验（源库 vs 演练库逐表行数）
            if target_host_info:
                rows, match_all, v_issues = _drill_verify_rows_remote(
                    task, target_host_info, drill_db, pw_plain)
            elif db_type in ("mysql", "mariadb"):
                rows, match_all, v_issues = _drill_verify_rows(
                    task, drill_db, pw_plain)
            elif db_type in _PG_FAMILY_DRILL:
                rows, match_all, v_issues = _drill_verify_pg(
                    task, drill_db, pw_plain)
            elif db_type == "oracle":
                rows, match_all, v_issues = _drill_verify_oracle(
                    task, drill_db, pw_plain)
            else:
                rows, match_all, v_issues = _drill_verify_dm(
                    task, drill_db, pw_plain)
            issues.extend(v_issues)
            report_extra["verify"] = {"match_all": match_all, "rows": rows}
            if not rows:
                issues.append("演练库没有任何业务表（恢复产物疑似为空）")
                score -= 60
            elif not match_all:
                # 行数差异通常源于"备份后源库又有写入"（预期内），轻度扣分
                score -= 10
                issues.append("部分表行数与源库不一致（多为备份后源库新写入，"
                              "详见报告明细）")
            else:
                report_extra["verify_note"] = "全部表行数与源库一致"
        finally:
            # 4) 演练完销毁（无论成败，finally 兜底）——但只销毁本次真正
            #    创建成功的库：CREATE 失败时该库可能属于另一场演练
            if created_ok and target_host_info:
                _drop_sql = "DROP DATABASE IF EXISTS `%s`;\n" % drill_db
                try:
                    _o, _e, _rc = _remote_mysql_exec(
                        target_host_info, _drop_sql, timeout=30)
                    cleanup_ok = (_rc == 0 and b"ERROR" not in (_e or b""))
                except Exception as _ce:
                    _logger.warning("[drill] 第三台主机演练库销毁失败 %s: %s",
                                    drill_db, _ce)
                    cleanup_ok = False
            elif created_ok and db_type in ("mysql", "mariadb"):
                cleanup_ok = _drop_drill_db(task, drill_db, pw_plain)
            elif created_ok and db_type in _PG_FAMILY_DRILL:
                cleanup_ok = _drill_drop_pg(task, drill_db, pw_plain)
            elif created_ok and db_type == "oracle":
                cleanup_ok = _drill_drop_oracle(task, drill_db, pw_plain)
            elif created_ok:
                cleanup_ok = _drill_drop_dm(task, drill_db, pw_plain)
            else:
                cleanup_ok = True
            report_extra["cleanup_ok"] = cleanup_ok
        if not cleanup_ok:
            score -= 10
            issues.append(f"演练库 {drill_db} 自动销毁失败，请手动清理")

        # 5) RTO/RPO 阈值扣分（与既有评分体系同源）
        if rpo > 86400:
            score -= 25
            issues.append(f"最近备份已在 {rpo / 3600:.0f}h 前（RPO 过长）")
        elif rpo > 14400:
            score -= 10
            issues.append(f"RPO={rpo / 3600:.1f}h（建议 < 4h）")

        status = "success" if score >= 60 else "failed"
        return _finish(max(score, 0), status, issues, report_extra)

    except Exception as e:
        _logger.exception("[drill] 真实演练 %s 异常", drill_id)
        issues.append(f"演练异常: {e}")
        # 演练库兜底销毁（异常路径）——同样只处理本次建成功的库
        try:
            if created_ok and report_extra.get("drill_db"):
                _dbn = report_extra["drill_db"]
                _dt = locals().get("db_type") or ""
                if target_host_info:
                    _remote_mysql_exec(
                        target_host_info,
                        "DROP DATABASE IF EXISTS `%s`;\n" % _dbn, timeout=30)
                elif _dt in ("mysql", "mariadb"):
                    _drop_drill_db(task or {}, _dbn, pw_plain)
                elif _dt in _PG_FAMILY_DRILL:
                    _drill_drop_pg(task or {}, _dbn, pw_plain)
                elif _dt == "oracle":
                    _drill_drop_oracle(task or {}, _dbn, pw_plain)
                else:
                    _drill_drop_dm(task or {}, _dbn, pw_plain)
        except Exception:
            pass
        return _finish(0, "failed", issues, report_extra)


def _gen_recommendation(score: int, issues: list, drill_type: str) -> str:
    if score >= 90:
        return "演练合格，灾备能力达标。建议保持现有策略。"
    recs = []
    for issue in issues:
        if "仿真" in issue:
            recs.append("建议启用至少一台非仿真备份任务进行真实验证")
        elif "客户端" in issue:
            recs.append(f"在管理节点安装对应的数据库客户端")
        elif "RPO" in issue:
            recs.append("缩短备份周期（建议核心系统≤4h）")
        elif "调度" in issue:
            recs.append("为任务配置自动调度策略")
        elif "停用" in issue:
            recs.append("请重新启用该备份任务")
        elif "不存在" in issue:
            recs.append("备份文件缺失，请立即检查备份存储")
        elif "大小为 0" in issue:
            recs.append("系统仅生成空文件，可能为备份失败复位导致")
    if not recs:
        recs.append("请定期执行容灾演练，每季度至少一次")
    return "; ".join(recs)


def _run_switch_drill(d: dict, drill_id: int) -> dict:
    """容灾切换演练：计划性切换（优雅换主）→ 新主写入探针 → 自动回切
    → 探针闭环核对 → 拓扑终态核对。

    与真实恢复演练的区别：恢复演练验证的是「备份能不能恢复」；
    切换演练验证的是「主备架构能不能真的换主」——RTO/RPO/复制闭环/
    DNS 牵引全链路真执行，演练结束自动回到原拓扑（零残留）。

    当前支持 MySQL/MariaDB 主备链路（failover_config + replication_user），
    其他库型如实拒绝。scenario: {"link_id": N}（兼容直接把链路 ID 填在
    task_id 字段的旧用法）。
    """
    from core import dr_failover

    rto_start = time.time()
    issues = []
    score = 100

    def _finish(score_, status_, issues_, report_):
        rto = round(time.time() - rto_start, 1)
        report_.update({"score": score_, "rto_sec": rto, "issues": issues_,
                        "recommendation": _gen_recommendation(
                            score_, issues_, "switch")})
        models.update_drill(drill_id, {
            "status": status_, "finished_at": db.now_iso(),
            "rto_actual_sec": rto, "score": score_,
            "issues_found": json.dumps(issues_, ensure_ascii=False),
            "report": json.dumps(report_, ensure_ascii=False),
        })
        _logger.info("[drill] 切换演练 %s 完成 status=%s score=%s rto=%.1fs",
                     drill_id, status_, score_, rto)
        return {"ok": status_ == "success", "status": status_,
                "score": score_, "rto_sec": rto, "issues": issues_}

    try:
        scenario = {}
        try:
            scenario = json.loads(d.get("scenario") or "{}")
        except Exception:
            scenario = {}
        link_id = int(scenario.get("link_id") or d.get("task_id") or 0)
        if not link_id:
            return _finish(0, "failed",
                           ["切换演练未指定容灾链路（scenario.link_id）"],
                           {"mode": "switch"})
        link = models.get_disaster_link(link_id)
        if not link:
            return _finish(0, "failed", ["容灾链路不存在: %s" % link_id],
                           {"mode": "switch"})
        cfg = dr_failover._load_config(dict(link))
        if not (cfg.get("primary_conn") and cfg.get("standby_conn")):
            return _finish(0, "failed",
                           ["链路缺少切换参数（primary_conn/standby_conn），"
                            "请先在容灾页「配置」中完成主备连接配置"],
                           {"mode": "switch", "link_id": link_id})

        report = {"mode": "switch", "link_id": link_id,
                  "link_name": link.get("name")}
        res = dr_failover.run_switch_drill(link_id)

        if not res.get("ok"):
            failed_steps = [s.get("name") for s in (res.get("steps") or [])
                            if not s.get("ok")]
            issues = [res.get("error") or "切换演练失败"]
            if failed_steps:
                issues.append("失败步骤: %s" % "、".join(failed_steps))
            report.update({"steps": res.get("steps") or [],
                           "snapshot": res.get("snapshot") or {}})
            return _finish(0, "failed", issues, report)

        sw = res.get("switch") or {}
        sb = res.get("switchback") or {}
        report.update({
            "marker": res.get("marker"),
            "rto_switch_sec": res.get("rto_switch_sec"),
            "rto_switchback_sec": res.get("rto_switchback_sec"),
            "total_sec": res.get("total_sec"),
            "switch_steps": sw.get("steps") or [],
            "switchback_steps": sb.get("steps") or [],
        })
        # RTO 阈值扣分（>120s 扣 10，>300s 扣 20）
        for k in ("rto_switch_sec", "rto_switchback_sec"):
            v = res.get(k) or 0
            if v > 300:
                score -= 20
            elif v > 120:
                score -= 10
        return _finish(score, "success" if score >= 60 else "failed",
                       issues, report)
    except Exception as e:
        return _finish(0, "failed", [str(e)[:300]], {"mode": "switch"})


def run_drill_async(drill_id: int) -> None:
    """后台线程执行演练。"""
    import threading
    t = threading.Thread(target=run_drill, args=(drill_id,), daemon=True,
                         name=f"drill-{drill_id}")
    t.start()


# ------------------------- Phase 4：演练制度化 -------------------------
def _quarter_label(dt: datetime) -> str:
    q = (dt.month - 1) // 3 + 1
    return f"{dt.year}Q{q}"


def _advance_next_run(frequency: str, now: datetime) -> str:
    """根据频率计算下一次执行时间（ISO）。"""
    if frequency == "weekly":
        nxt = now + timedelta(days=7)
    elif frequency == "monthly":
        # 下月同日（避免跨月溢出，简单 +32 后回到月初）
        nxt = now.replace(day=1) + timedelta(days=32)
        nxt = nxt.replace(day=1)
    else:  # quarterly
        m = ((now.month - 1) // 3 + 1) * 3 + 1
        year = now.year + (m - 1) // 12
        month = (m - 1) % 12 + 1
        nxt = now.replace(year=year, month=month, day=1)
    return nxt.isoformat(timespec="seconds")


def get_drill_schedule() -> dict:
    """读取 drill_schedule 配置（缺省返回默认值）。"""
    raw = db.get_system_config("drill_schedule")
    if raw:
        try:
            cfg = json.loads(raw)
            cfg.setdefault("enabled", False)
            cfg.setdefault("frequency", "quarterly")
            cfg.setdefault("next_run", None)
            cfg.setdefault("target_task_ids", [])
            cfg.setdefault("auto_score", True)
            cfg.setdefault("real_mode", False)
            return cfg
        except (json.JSONDecodeError, TypeError):
            pass
    return {"enabled": False, "frequency": "quarterly", "next_run": None,
            "target_task_ids": [], "auto_score": True, "real_mode": False}


def save_drill_schedule(data: dict) -> dict:
    """保存/更新 drill_schedule 配置（与既有 system_config 读写保持一致）。"""
    cfg = get_drill_schedule()
    for k in ("enabled", "frequency", "next_run", "target_task_ids",
              "auto_score", "real_mode"):
        if k in (data or {}):
            cfg[k] = data[k]
    if not isinstance(cfg.get("target_task_ids"), list):
        cfg["target_task_ids"] = []
    db.set_system_config("drill_schedule", json.dumps(cfg, ensure_ascii=False))
    return cfg


def run_scheduled_drill(force: bool = False) -> dict:
    """按 drill_schedule 配置执行周期/季度演练排程。

    读取 system_config.drill_schedule，对 target_task_ids 逐个触发演练（复用 run_drill），
    记录 triggered_by='schedule' 标记，并在完成后推进 next_run。受 enabled 与 next_run 控制；
    只有真正到期（或 force=True）才执行。

    Returns:
        {"ok", "ran": [drill_id...], "count", "next_run", "skipped"?, "reason"?}
    """
    cfg = get_drill_schedule()
    enabled = bool(cfg.get("enabled", False))
    if not enabled and not force:
        return {"ok": True, "skipped": True, "reason": "排程未启用", "ran": []}
    target_ids = list(cfg.get("target_task_ids") or [])
    if not target_ids:
        # force 也不能把空目标推进 next_run——那会静默跳过本次演练（P2-23）
        return {"ok": True, "skipped": True, "reason": "未配置目标任务", "ran": []}

    now = datetime.now(timezone.utc).astimezone()
    next_run = cfg.get("next_run")
    if next_run and not force:
        try:
            ndt = datetime.fromisoformat(next_run)
        except Exception:
            ndt = None
        if ndt and now < ndt:
            return {"ok": True, "skipped": True, "reason": "未到下次执行时间",
                    "next_run": next_run, "ran": []}

    ran = []
    for tid in target_ids:
        try:
            tid = int(tid)
        except (TypeError, ValueError):
            continue
        task = models.get_task(tid, include_secret=False)
        if not task:
            _logger.warning("[drill] 目标任务不存在，跳过: task_id=%s", tid)
            continue
        name = f"季度演练 {_quarter_label(now)} · {task.get('name')}"
        real_mode = bool(cfg.get("real_mode"))
        drill_id = models.create_drill({
            "name": name,
            "task_id": tid,
            "drill_type": ("real_restore" if real_mode else "full_recovery"),
            "triggered_by": "schedule",
            "scheduled_at": db.now_iso(),
            "notes": ("由季度演练排程自动触发（真实恢复模式：真恢复+校验+销毁）"
                      if real_mode else "由季度演练排程自动触发"),
        })
        # 同步执行（自测友好；生产环境可改 run_drill_async 异步）
        run_drill(drill_id)
        ran.append(drill_id)

    # 推进下一次执行时间
    new_next = _advance_next_run(cfg.get("frequency", "quarterly"), now)
    cfg["next_run"] = new_next
    db.set_system_config("drill_schedule", json.dumps(cfg, ensure_ascii=False))
    _logger.info("[drill] 排程演练完成，执行 %d 个，下次 %s", len(ran), new_next)
    return {"ok": True, "ran": ran, "count": len(ran), "next_run": new_next}


def get_trend(task_id: int = None, days: int = 90) -> dict:
    """返回 RTO/RPO/评分时间序列，供前端趋势图。

    Returns:
        {"days", "task_id", "points":[{id, task_id, name, date, rto, rpo, score}],
         "summary": {count, avg_rto, avg_rpo, avg_score, max_rto, max_rpo}}
    """
    cutoff = (datetime.now(timezone.utc).astimezone() - timedelta(days=days)).isoformat()
    sql = ("SELECT id, task_id, name, drill_type, status, rto_actual_sec, "
           "rpo_actual_sec, score, finished_at, created_at FROM drills "
           "WHERE finished_at IS NOT NULL AND finished_at >= ?")
    params: list = [cutoff]
    if task_id:
        sql += " AND task_id=?"
        params.append(task_id)
    sql += " ORDER BY finished_at ASC"
    rows = db.query(sql, tuple(params))

    points = []
    for r in rows:
        fa = r.get("finished_at") or r.get("created_at") or ""
        # RTO/RPO 物理量非负，清洗异常（如旧数据的时区误差）避免趋势图失真
        rto = r.get("rto_actual_sec")
        rpo = r.get("rpo_actual_sec")
        rto = max(0.0, float(rto)) if isinstance(rto, (int, float)) else None
        rpo = max(0.0, float(rpo)) if isinstance(rpo, (int, float)) else None
        points.append({
            "id": r["id"],
            "task_id": r.get("task_id"),
            "name": r.get("name"),
            "date": fa[:10],
            "rto": rto,
            "rpo": rpo,
            "score": r.get("score"),
        })

    rto_list = [p["rto"] for p in points if p["rto"] is not None]
    rpo_list = [p["rpo"] for p in points if p["rpo"] is not None]
    sc_list = [p["score"] for p in points if p["score"] is not None]

    def _avg(xs):
        return round(sum(xs) / len(xs), 1) if xs else None

    summary = {
        "count": len(points),
        "avg_rto": _avg(rto_list),
        "avg_rpo": _avg(rpo_list),
        "avg_score": _avg(sc_list),
        "max_rto": max(rto_list) if rto_list else None,
        "max_rpo": max(rpo_list) if rpo_list else None,
    }
    return {"days": days, "task_id": task_id, "points": points, "summary": summary}


def get_baseline(task_id: int) -> dict:
    """基于历史均值/中位数计算 RTO/RPO 基线，并与保护策略目标对比（达标/超标）。"""
    task = models.get_task(task_id, include_secret=False)
    if not task:
        return {"ok": False, "error": "任务不存在"}

    # 目标 RPO/RTO（秒）：来自保护策略（ProtectionPolicy）
    from core.policy import policy_service
    rpo_min, rto_min = policy_service.resolve_rpo_rto(task)
    rpo_target = int(rpo_min) * 60
    rto_target = int(rto_min) * 60

    rows = db.query(
        "SELECT rto_actual_sec, rpo_actual_sec, score FROM drills "
        "WHERE task_id=? AND finished_at IS NOT NULL", (task_id,))
    rto_vals = [r["rto_actual_sec"] for r in rows if r["rto_actual_sec"] is not None]
    rpo_vals = [r["rpo_actual_sec"] for r in rows if r["rpo_actual_sec"] is not None]
    sc_vals = [r["score"] for r in rows if r["score"] is not None]

    def _stats(vals):
        if not vals:
            return None
        s = sorted(vals)
        n = len(s)
        mean = sum(s) / n
        median = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2
        return {"mean": round(mean, 1), "median": round(median, 1),
                "min": round(min(s), 1), "max": round(max(s), 1), "count": n}

    base_rto = _stats(rto_vals)
    base_rpo = _stats(rpo_vals)
    base_sc = _stats(sc_vals)

    def _verdict(base, target):
        if base is None:
            return "无数据"
        if target <= 0:
            return "达标(近实时)"
        return "达标" if base["mean"] <= target else "超标"

    return {
        "ok": True,
        "task_id": task_id,
        "task_name": task.get("name"),
        "protection_level": task.get("protection_level"),
        "rpo_target_sec": rpo_target,
        "rto_target_sec": rto_target,
        "baseline": {"rto": base_rto, "rpo": base_rpo, "score": base_sc},
        "verdict": {
            "rto": _verdict(base_rto, rto_target),
            "rpo": _verdict(base_rpo, rpo_target),
            "score": ("达标" if (base_sc and (base_sc["mean"] or 0) >= 60)
                      else "无数据" if not base_sc else "需改进"),
        },
    }
