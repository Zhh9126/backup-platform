# -*- coding: utf-8 -*-
"""批量导入模板（数据库 / 文件）与导入解析的回归测试。

覆盖两层：
  * `core.task_template` 生成的 Excel 结构与内容（3 个 sheet、必填星号、
    Agent 通道列、示例行标记）；
  * `core.task_importer` 的解析能力（中英双语表头、中文枚举归一、Agent 主机、
    免纳管 SSH 凭据、错误带行号），以及 HTTP 端点端到端（下载的模板能被
    导入接口原样吃下）。
"""
import io
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="task_tpl_")
os.environ["META_DB_PATH"] = os.path.join(_TMP, "meta.db")
os.environ["BACKUP_ROOT"] = os.path.join(_TMP, "backups")
os.environ["INSTANCE_DIR"] = os.path.join(_TMP, "instance")
os.environ["LOG_DIR"] = os.path.join(_TMP, "logs")
os.environ["SCHEDULER_ENABLED"] = "0"
os.environ["AIDBM_TESTING"] = "1"

import csv  # noqa: E402

import pytest  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

from core import task_importer, task_template  # noqa: E402


# ---------------------------------------------------------------- 模板结构

def test_workbook_has_guide_data_reference_sheets():
    for kind in ("db", "file"):
        data = task_template.build_workbook(kind)
        assert data[:2] == b"PK"
        wb = load_workbook(io.BytesIO(data))
        names = wb.sheetnames
        assert names[0] == "填写说明", names
        assert "备份任务清单" in names
        assert "取值参考" in names

        ws = wb["备份任务清单"]
        heads = [c.value for c in ws[1]]
        assert heads[0].startswith("任务名称")
        assert "执行通道" in heads, "缺少 Agent/SSH 通道列：%s" % heads
        assert "启用" in heads and "保留天数" in heads
        # 必填列带星号
        assert "数据库类型*" in heads if kind == "db" else "源路径*" in heads
        # 示例行以「示例-」开头（导入时自动跳过）
        assert str(ws.cell(row=2, column=1).value).startswith("示例-")
        # 下拉校验至少覆盖枚举列
        assert len(ws.data_validations.dataValidation) >= 3


def test_reference_sheet_lists_db_ports_and_agent_semantics():
    data = task_template.build_workbook("db")
    wb = load_workbook(io.BytesIO(data))
    text = "\n".join(str(c.value) for row in wb["取值参考"].iter_rows()
                     for c in row if c.value)
    assert "mysql" in text and "3306" in text
    assert "达梦" in text
    assert "lanfree" in text, "取值参考未解释 Agent 代理通道"

    fdata = task_template.build_workbook("file")
    ftext = "\n".join(str(c.value) for row in load_workbook(io.BytesIO(fdata))["取值参考"].iter_rows()
                      for c in row if c.value)
    assert "agent:编号" in ftext, "文件模板未说明 agent:<id> 引用语法"


def test_csv_export_matches_excel_headers():
    for kind in ("db", "file"):
        text = task_template.build_csv(kind)
        rows = list(csv.reader(io.StringIO(text)))
        heads = rows[0]
        wb = load_workbook(io.BytesIO(task_template.build_workbook(kind)))
        assert heads == [c.value for c in wb["备份任务清单"][1]]
        assert all(r[0].startswith("示例-") for r in rows[1:] if r)


# ---------------------------------------------------------------- 解析：示例行

def test_template_example_rows_are_skipped():
    for kind in ("db", "file"):
        tasks, skipped, errors = task_importer.build_tasks(
            task_template.build_workbook(kind), "%s.xlsx" % kind)
        assert tasks == []
        assert skipped == 3
        assert errors == []


# ---------------------------------------------------------------- 解析：数据库

def _csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    for r in rows:
        w.writerow(r)
    return buf.getvalue().encode("utf-8-sig")


def test_chinese_headers_and_enum_values_are_normalized():
    head = ["任务名称", "业务系统", "数据库类型", "主机IP", "端口", "数据库用户", "数据库密码",
            "数据库名/服务名", "备份粒度", "模式名(Schema)", "备份类型", "备份方式",
            "执行通道", "Agent主机编号", "SSH地址", "SSH端口", "SSH用户", "SSH密码",
            "调度类型", "Cron表达式", "间隔分钟", "启用", "保留天数", "备注"]
    row = ["达梦-财务库", "财务", "达梦", "192.168.1.30", "5236", "SYSDBA", "Pwd@123",
           "FIN", "单库", "FIN", "全量", "逻辑",
           "Agent代理", "7", "192.168.1.30", "22", "root", "sshPwd",
           "定时", "0 2 * * *", "", "是", "15", "备注忽略"]
    tasks, skipped, errors = task_importer.build_tasks(_csv([head, row]), "x.csv")
    assert errors == [] and skipped == 0
    t = tasks[0]
    assert t["name"] == "达梦-财务库"
    assert t["db_type"] == "dameng", "中文库型未归一"
    assert t["backup_type"] == "full" and t["backup_mode"] == "logical"
    assert t["backup_transport"] == "lanfree", "Agent 通道未识别"
    assert t["schedule_type"] == "cron" and t["cron_expr"] == "0 2 * * *"
    assert t["enabled"] == 1 and t["retention_days"] == 15
    assert t["scope"] == "database" and t["schema"] == "FIN"
    extra = json.loads(t["extra_options"])
    assert extra["agent_host_id"] == 7
    assert extra["ssh_cred"] == {"host": "192.168.1.30", "port": 22,
                                 "username": "root", "password": "sshPwd"}


def test_english_headers_stay_backward_compatible():
    head = ["name", "db_type", "host", "port", "username", "password", "db_name",
            "backup_type", "backup_mode", "schedule_type", "cron_expr",
            "enabled", "retention_days", "extra_options", "备注说明"]
    row = ["旧模板-MySQL", "mysql", "192.168.1.21", "3306", "root", "p",
           "oa", "full", "logical", "none", "", "0", "30",
           '{"stream_to_pool": 1}', "老 CSV 仍可导入"]
    tasks, _skipped, errors = task_importer.build_tasks(_csv([head, row]), "old.csv")
    assert errors == []
    t = tasks[0]
    assert t["db_type"] == "mysql" and t["enabled"] == 0
    assert json.loads(t["extra_options"])["stream_to_pool"] == 1


def test_port_from_excel_number_cell_is_supported():
    # Excel 里端口常被存成数字（3306.0），必须容错
    data = task_template.build_workbook("db")
    wb = load_workbook(io.BytesIO(data))
    ws = wb["备份任务清单"]
    ws.cell(row=2, column=1, value="数字端口-MySQL")
    ws.cell(row=2, column=3, value="mysql")
    ws.cell(row=2, column=4, value="192.168.1.21")
    ws.cell(row=2, column=5, value=3306)   # 数字单元格
    buf = io.BytesIO()
    wb.save(buf)
    tasks, _skipped, errors = task_importer.build_tasks(buf.getvalue(), "n.xlsx")
    assert errors == []
    assert tasks[0]["port"] == 3306


# ---------------------------------------------------------------- 解析：文件

def test_file_rows_build_extra_options():
    head = ["任务名称", "业务系统", "源类型", "源路径", "源主机", "目标类型",
            "排除规则", "备份类型", "执行通道", "镜像备份", "流式直采入去重池",
            "调度类型", "间隔分钟", "启用", "保留天数"]
    row = ["日志-Agent增量", "日志平台", "远程", "/opt/app/logs|/opt/app/conf",
           "agent:3", "本地", "*.tmp|*/cache/*", "增量", "Agent代理", "是", "是",
           "间隔", "30", "1", "7"]
    tasks, _skipped, errors = task_importer.build_tasks(_csv([head, row]), "f.csv")
    assert errors == []
    t = tasks[0]
    assert t["db_type"] == "file"
    assert t["backup_type"] == "incremental"
    assert t["host"] == "agent:3"
    assert t["interval_minutes"] == 30
    extra = json.loads(t["extra_options"])
    assert extra["source_type"] == "remote"
    assert extra["source_paths"] == ["/opt/app/logs", "/opt/app/conf"]
    assert extra["source_host"] == "agent:3"
    assert extra["exclude_patterns"] == ["*.tmp", "*/cache/*"]
    assert extra["file_mirror"] is True and extra["stream_to_pool"] is True
    assert extra["target_type"] == "local"


# ---------------------------------------------------------------- 错误可读性

def test_errors_carry_row_number_and_reason():
    head = ["任务名称", "数据库类型", "主机IP", "端口", "高级选项(JSON)",
            "执行通道", "调度类型", "Cron表达式"]
    rows = [
        ["坏JSON", "mysql", "1.1.1.1", "3306", "{oops", "自动", "手动", ""],
        ["坏端口", "mysql", "1.1.1.1", "abc", "", "自动", "手动", ""],
        ["缺Cron", "mysql", "1.1.1.1", "3306", "", "自动", "定时", ""],
        ["坏通道", "mysql", "1.1.1.1", "3306", "", "火线", "手动", ""],
        ["Agent缺编号", "mysql", "1.1.1.1", "3306", "", "Agent代理", "手动", ""],
    ]
    tasks, _skipped, errors = task_importer.build_tasks(_csv([head] + rows), "e.csv")
    joined = "\n".join(errors)
    assert tasks == []
    assert "第2行" in joined and "JSON" in joined
    assert "第3行" in joined and "端口" in joined
    assert "第4行" in joined and "Cron" in joined
    assert "第5行" in joined and "执行通道" in joined
    assert "第6行" in joined and "Agent主机编号" in joined


def test_unsupported_db_type_is_reported():
    tasks, _skipped, errors = task_importer.build_tasks(
        _csv([["任务名称", "数据库类型"], ["未知库", "notadb"]]), "u.csv")
    assert tasks == []
    assert errors and "notadb" in errors[0]


# ---------------------------------------------------------------- HTTP 端到端

@pytest.fixture(scope="module")
def client():
    from app import create_app
    application = create_app()
    application.config.update(TESTING=True)
    with application.test_client() as c:
        ok = False
        for pwd in ("admin123", "CMict@2026"):
            c.post("/login", data={"username": "admin", "password": pwd})
            with c.session_transaction() as sess:
                if sess.get("user"):
                    ok = True
                    break
        if not ok:
            with c.session_transaction() as sess:
                sess["user"] = {"username": "admin", "role": "admin"}
        yield c


def test_download_endpoint_returns_importable_xlsx(client):
    for kind in ("db", "file"):
        r = client.get("/api/tasks/template?type=%s" % kind)
        assert r.status_code == 200
        assert r.data[:2] == b"PK", "模板不是 xlsx"
        assert "attachment" in r.headers["Content-Disposition"]
        # 下载到的文件必须能被解析（示例行全跳过 = 0 条任务、0 报错）
        tasks, skipped, errors = task_importer.build_tasks(r.data, "tpl.xlsx")
        assert tasks == [] and skipped == 3 and errors == []


def test_import_endpoint_creates_task_with_agent_channel(client):
    head = ["任务名称", "业务系统", "数据库类型", "主机IP", "端口", "数据库用户",
            "数据库密码", "数据库名/服务名", "备份粒度", "备份类型", "备份方式",
            "执行通道", "Agent主机编号", "调度类型", "Cron表达式", "启用", "保留天数",
            "高级选项(JSON)"]
    row = ["导入测试-PG-Agent", "导入验证", "postgresql", "192.168.1.41", "5432",
           "postgres", "Pwd@123", "app", "单库", "全量", "逻辑",
           "Agent代理", "9", "定时", "0 4 * * *", "0", "21",
           '{"retention_lock_days":7}']
    body = _csv([head, row])
    r = client.post("/api/tasks/import",
                    data={"file": (io.BytesIO(body), "t.xlsx")},
                    content_type="multipart/form-data")
    assert r.status_code == 200, r.data
    out = r.get_json()
    assert out["created"] == 1, out
    assert out["errors"] == []
    assert out["created_names"] == ["导入测试-PG-Agent"]

    lst = client.get("/api/tasks").get_json()
    items = lst.get("items") if isinstance(lst, dict) else lst
    hit = [t for t in items if t.get("name") == "导入测试-PG-Agent"]
    assert hit, "导入的任务未出现在任务列表"
    t = hit[0]
    assert t["db_type"] == "postgresql"
    assert t["backup_transport"] == "lanfree"
    assert t["enabled"] == 0
    assert t["retention_days"] == 21
    extra = t["extra_options"]
    extra = json.loads(extra) if isinstance(extra, str) else extra
    assert extra["agent_host_id"] == 9
    assert extra["retention_lock_days"] == 7
    assert extra["use_all_db"] is False, "备份粒度未生效"


def test_import_endpoint_reports_row_errors(client):
    head = ["任务名称", "数据库类型", "主机IP", "端口", "高级选项(JSON)"]
    body = _csv([head, ["导入坏行", "mysql", "1.1.1.1", "3306", "{bad"]])
    r = client.post("/api/tasks/import",
                    data={"file": (io.BytesIO(body), "bad.csv")},
                    content_type="multipart/form-data")
    assert r.status_code == 200
    out = r.get_json()
    assert out["created"] == 0
    assert out["errors"] and "第2行" in out["errors"][0]
