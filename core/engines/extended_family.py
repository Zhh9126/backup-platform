# -*- coding: utf-8 -*-
"""长尾数据库扩充（2026-11-28，对齐 ZBackup / 鼎甲清单）。

原则：**能复用就复用，不能复用就如实说明通道**。
- 协议兼容的（GBase 8a / Percona / TDSQL-PG）直接继承同族引擎，零新代码；
- 其余走已有的 **JDBC 逻辑导出**通道（`JDBCLogicalEngine` + `core.jdbc.DRIVER_CONFIG`），
  备份/恢复/校验都是平台既有实现，只需登记驱动与端口；
- 每个类型都在元数据里标明「通道 + 驱动要求」，不假装是原生物理备份。

诚实边界：这批类型**没有实例可跑真机**，只做到「能选、能走通既有通道、
缺驱动时如实报错」；现场接入前请先点「连接测试」。
"""
from core.engines.jdbc_logical import JDBCLogicalEngine
from core.engines.mysql import MySQLEngine
from core.engines.postgresql import PostgreSQLEngine


# ------------------------- 协议兼容：复用同族引擎 -------------------------
class GBaseEngine(MySQLEngine):
    """GBase 8a（南大通用，MySQL 协议）：复用 mysqldump/xtrabackup 通道。"""

    db_type = "gbase"
    display_name = "GBase 8a（南大通用）"
    default_port = 5258


class PerconaEngine(MySQLEngine):
    """Percona Server for MySQL：与 MySQL 完全兼容。"""

    db_type = "percona"
    display_name = "Percona Server（MySQL 兼容）"
    default_port = 3306


class TDSQLPGEngine(PostgreSQLEngine):
    """TDSQL-PG（原 TBase）：PG 协议兼容。"""

    db_type = "tdsql_pg"
    display_name = "TDSQL-PG（腾讯云，原 TBase）"
    default_port = 5432


# ------------------------- 长尾：走 JDBC 逻辑导出 -------------------------
class _JDBCFamily(JDBCLogicalEngine):
    """长尾库基类：标记通道来源，避免被误当原生物理备份。"""

    adapter_tier = "peripheral_api"
    backup_channel = "jdbc_logical"


class DB2Engine(_JDBCFamily):
    db_type = "db2"
    display_name = "IBM Db2"
    default_port = 50000


class ClickHouseEngine(_JDBCFamily):
    db_type = "clickhouse"
    display_name = "ClickHouse"
    default_port = 8123


class TDengineEngine(_JDBCFamily):
    db_type = "tdengine"
    display_name = "TDengine"
    default_port = 6041


class SAPHANAEngine(_JDBCFamily):
    db_type = "sap_hana"
    display_name = "SAP HANA"
    default_port = 30015


class InformixEngine(_JDBCFamily):
    db_type = "informix"
    display_name = "IBM Informix"
    default_port = 9088


class CacheEngine(_JDBCFamily):
    db_type = "cache"
    display_name = "InterSystems Caché"
    default_port = 1972


class ShenTongEngine(_JDBCFamily):
    """神通 ShenTong：官方提供 JDBC 驱动；物理备份需其自有工具，本轮走 JDBC。"""

    db_type = "shentong"
    display_name = "神通数据库（ShenTong）"
    default_port = 2003


class SinoDBEngine(_JDBCFamily):
    """SinoDB 星瑞格（Informix 系）。"""

    db_type = "sinodb"
    display_name = "SinoDB（星瑞格）"
    default_port = 9088


class KBaseEngine(_JDBCFamily):
    db_type = "kbase"
    display_name = "KBase"
    default_port = 5432


