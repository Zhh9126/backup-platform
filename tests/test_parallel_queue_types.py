# -*- coding: utf-8 -*-
"""文件级备份必须走异步并行队列（否则「立即备份」HTTP 请求会挂到传输完成）。"""
import inspect

import config
from core import scheduler as sch


def test_file_level_types_use_parallel_queue():
    for dt in ("file", "synology", "docker", "k8s", "san"):
        assert dt in config.FILE_LEVEL_BACKUP_TYPES, dt
        assert sch._should_use_parallel_queue({"db_type": dt}) is True, dt


def test_database_types_stay_synchronous():
    for dt in ("mysql", "mariadb", "postgresql", "oracle", "dameng",
               "kingbase", "sqlserver", "vm", "object_storage"):
        assert sch._should_use_parallel_queue({"db_type": dt}) is False, dt


def test_missing_db_type_is_safe():
    assert sch._should_use_parallel_queue({}) is False
    assert sch._should_use_parallel_queue({"db_type": None}) is False


def test_run_task_now_uses_shared_helper():
    """防止有人把判断改回写死 db_type == "file"。"""
    src = inspect.getsource(sch.run_task_now)
    assert "_should_use_parallel_queue(task)" in src
    assert 'db_type") == "file"' not in src
