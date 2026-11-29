# -*- coding: utf-8 -*-
"""远端命令辅助函数的回归（2026-11-27 171 真机暴露的两个缺陷）。

1. `as_name_list`：tables/schemas 若是字符串，**不能逐字符迭代**——
   实测 tables="e2e_rt_kb" 让 sys_dump 生成 `-t e -t 2 -t e ...`，备份 0 字节。
2. nice/ionice 前缀：不能拼在命令最前面（`ionice -c 3 set -o pipefail` 会报
   "执行 set 失败"），改为对 shell 自身降优先级、由子进程继承。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import remote_dump as rd  # noqa: E402


def test_as_name_list_string_is_one_name():
    assert rd.as_name_list("e2e_rt_kb") == ["e2e_rt_kb"]
    assert rd.as_name_list(" a.T1, b.T2 ") == ["a.T1", "b.T2"]
    assert rd.as_name_list("a.T1;b.T2") == ["a.T1", "b.T2"]
    assert rd.as_name_list("a.T1 b.T2") == ["a.T1", "b.T2"]


def test_as_name_list_sequences_and_empty():
    assert rd.as_name_list(["a.T1", " ", "b.T2"]) == ["a.T1", "b.T2"]
    assert rd.as_name_list(("x",)) == ["x"]
    assert rd.as_name_list(None) == []
    assert rd.as_name_list("") == []
    assert rd.as_name_list([]) == []


def test_nice_prefix_does_not_break_shell_builtin_commands():
    """前缀必须是「给 shell 自己降优先级」，不能是可执行文件前缀。"""
    rd.set_task_env_export("", remote_nice=True)
    try:
        wrapped = rd._wrap_login("set -o pipefail; echo ok")
        assert "set -o pipefail" in wrapped
        # 关键：不能出现 `ionice ... set` 这种把内建当可执行文件的形态
        idx_prio = wrapped.find("ionice")
        idx_set = wrapped.find("set -o pipefail")
        assert idx_prio < idx_set
        assert "ionice -c 3 -p $$" in wrapped
        assert "renice 19 -p $$" in wrapped
        assert "|| true;" in wrapped
    finally:
        rd.set_task_env_export("", remote_nice=False)


def test_nice_can_be_disabled():
    rd.set_task_env_export("", remote_nice=False)
    assert rd._wrap_login("echo ok") == "bash -lc 'echo ok'"


def test_nice_from_task_flag():
    assert rd.remote_nice_from_task({}) is True
    assert rd.remote_nice_from_task({"extra_options": '{"remote_nice": false}'}) is False
    assert rd.remote_nice_from_task({"extra_options": {"remote_nice": "0"}}) is False
    assert rd.remote_nice_from_task({"extra_options": {"remote_nice": "true"}}) is True
