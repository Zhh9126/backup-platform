# -*- coding: utf-8 -*-
"""国产 / 云数据库「同族适配」（2026-11-28 兼容性矩阵扩展）。

鼎甲兼容性清单里有大量国产库其实与 PostgreSQL / openGauss / MySQL 协议兼容，
工具族（pg_dump/pg_basebackup、gs_dump/gs_basebackup、mysqldump/xtrabackup）
完全一致，差别只在显示名、默认端口与个别参数。这里用**薄子类**复用同族引擎，
既能立刻在任务里选到，又不复制一份备份逻辑。

诚实边界：
- 这些适配**未逐家真机验证**（没有对应实例），默认端口取自各家公开文档；
- 现场接入前请先点「连接测试」，确认工具族与端口；
- 若某家改动了协议/工具（如自研导出工具），应改走 `jdbc_generic` 通道或
  在 db_adapters 里建自定义适配器，而不是硬塞进同族。
"""
from core.engines.mysql import MySQLEngine
from core.engines.opengauss import OpenGaussEngine
from core.engines.postgresql import PostgreSQLEngine


# ------------------------------ PostgreSQL 系 ------------------------------
class AntDBEngine(PostgreSQLEngine):
    """AntDB（亚信科技，PG 系）。"""

    db_type = "antdb"
    display_name = "AntDB（亚信，PG 系）"
    default_port = 5432


class FusionDBEngine(PostgreSQLEngine):
    """FusionDB（太极/华为生态，PG 系）。"""

    db_type = "fusiondb"
    display_name = "FusionDB（PG 系）"
    default_port = 5432


class SGRDBPGEngine(PostgreSQLEngine):
    """SG-RDB-PG（神舟通用，PG 系）。"""

    db_type = "sgrbdpg"
    display_name = "SG-RDB-PG（神舟通用）"
    default_port = 5432


class PolarDBPGEngine(PostgreSQLEngine):
    """阿里云 PolarDB PostgreSQL 版（兼容 PG 协议）。"""

    db_type = "polardb_pg"
    display_name = "PolarDB PostgreSQL 版（阿里云）"
    default_port = 1921


# ------------------------------ openGauss 系 ------------------------------
class MogDBEngine(OpenGaussEngine):
    """MogDB（云和恩墨，openGauss 系）。"""

    db_type = "mogdb"
    display_name = "MogDB（云和恩墨）"
    default_port = 5432


# -------------------------------- MySQL 系 --------------------------------
class TDSQLMySQL(MySQLEngine):
    """腾讯 TDSQL（MySQL 版，通过代理/网关连接）。"""

    db_type = "tdsql_mysql"
    display_name = "TDSQL（腾讯云 MySQL 版）"
    default_port = 3306


class HotDBEngine(MySQLEngine):
    """HotDB（热璞，MySQL 分布式中间件）。"""

    db_type = "hotdb"
    display_name = "HotDB（分布式 MySQL）"
    default_port = 3323


class PolarDBMySQL(MySQLEngine):
    """阿里云 PolarDB MySQL 版（兼容 MySQL 协议）。"""

    db_type = "polardb_mysql"
    display_name = "PolarDB MySQL 版（阿里云）"
    default_port = 3306
