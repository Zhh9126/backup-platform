# -*- coding: utf-8 -*-
"""数据库部署：可部署类型扩充（2026-11-29）。

用户要求「部署弹窗支持的数据库类型也增加，参考已实现的」。

原则：**只加真的能装起来的类型** —— 与已支持类型同内核、复用同一套初始化命令：

| 新类型 | 归一族 | 依据 |
|---|---|---|
| mariadb / percona / tdsql_mysql / gbase / polardb_mysql / hotdb | mysql | `mysqld` + `mysql_install_db`（MariaDB 走后者，脚本自动探测） |
| highgo / vastbase / uxdb / antdb / fusiondb / sgrbdpg / polardb_pg / tdsql_pg | postgresql | PG 内核，`initdb` + `pg_ctl` |
| mogdb | opengauss | openGauss 内核，`gs_initdb` + `gs_ctl` |

不做的：Sybase / Informix / Caché / ClickHouse / Elasticsearch 等**没有安装配方**
的类型不出现在部署下拉（不是把下拉撑大就算支持）。

诚实边界：本环境没有这些库的安装包，**未做真机部署**；验证的是
「类型可选 + 生成正确的安装脚本 + 命令前缀兜底」。
"""
import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["CODEBUDDY_SAFE_DELETE_ENABLED"] = "0"
sys.path.insert(0, _ROOT)

from core import deploy  # noqa: E402


def _src(rel):
    return open(os.path.join(_ROOT, rel), encoding="utf-8").read()


def test_deployable_types_cover_families():
    ts = set(deploy.deployable_types())
    for t in ("mysql", "mariadb", "percona", "tdsql_mysql", "gbase",
              "postgresql", "highgo", "vastbase", "uxdb", "antdb",
              "fusiondb", "sgrbdpg", "polardb_pg", "tdsql_pg",
              "opengauss", "mogdb", "oracle", "kingbase", "dameng",
              "redis", "mongodb"):
        assert t in ts, "缺可部署类型: %s" % t
    assert len(ts) >= 21


def test_no_recipe_types_excluded():
    """没有安装配方的类型不应出现在部署清单里（不能把下拉撑大就算支持）。"""
    ts = set(deploy.deployable_types())
    for t in ("sybase", "informix", "cache", "clickhouse", "elasticsearch"):
        assert t not in ts, "%s 没有安装配方，不应允许部署" % t


def test_mariadb_reuses_mysql_script():
    # 键名是 base_dir/data_dir（与前端提交字段一致），不是 base/data
    base = {"base_dir": "/usr/local/mariadb", "data_dir": "/data/mariadb",
            "port": "3307", "version": "10.11"}
    s = deploy._build_install_script("mariadb", dict(base))
    assert "mysqld" in s and "/data/mariadb" in s
    # MariaDB 没有 --initialize-insecure 的版本用 mysql_install_db，脚本要探测两者
    assert "mysql_install_db" in s and "initialize-insecure" in s


def test_pg_family_initdb_prefix_fallback():
    """国产 PG 内核库常用带前缀命令（hg_initdb/vb_initdb/ux_initdb）。"""
    s = deploy._build_install_script("highgo", {"base_dir": "/opt/highgo",
                                                "data_dir": "/data/highgo",
                                                "port": "5866", "version": "9"})
    assert "*initdb" in s, "应有带前缀 initdb 的兜底查找"
    # 回归：曾把 {base}/bin/initdb 全替换成 $INITDB，产生 `INITDB=$INITDB` 自引用
    assert "INITDB=$INITDB" not in s, "INITDB 不能自引用（会取到空值）"
    m = re.search(r"^INITDB=(.+)$", s, re.M)
    assert m and "initdb" in m.group(1)
    m2 = re.search(r"^PG_CTL=(.+)$", s, re.M)
    assert m2 and "pg_ctl" in m2.group(1)


def test_mogdb_uses_opengauss_path():
    s = deploy._build_install_script("mogdb", {"base_dir": "/opt/mogdb",
                                               "data_dir": "/data/mogdb/data/db1",
                                               "port": "26000", "version": "5.0"})
    assert "gs_initdb" in s or "gs_ctl" in s


def test_original_type_preserved_for_script():
    """归一族后仍要能拿到原始类型（用于日志/差异化分支）。"""
    s = deploy._build_install_script("mariadb", {"base_dir": "/b", "data_dir": "/d",
                                                 "port": "3307", "version": "10"})
    assert s  # 至少生成脚本不抛错
    src = _src("core/deploy.py")
    assert '_orig_type' in src, "应保留原始类型"


def test_deploy_template_and_defs_extended():
    html = _src("templates/deploy.html")
    assert "deploy_type_groups" in html, "下拉应由后端渲染，不再写死"
    js = _src("static/js/app.js")
    for t in ("mariadb:", "percona:", "highgo:", "vastbase:", "mogdb:",
              "tdsql_pg:", "polardb_pg:", "antdb:"):
        assert t in js, "默认参数缺 %s" % t
