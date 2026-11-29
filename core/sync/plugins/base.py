# -*- coding: utf-8 -*-
"""
同步插件基类与注册表。

设计参考 DataX：
- SourceReader 负责从数据源按批次读取记录；
- SinkWriter 负责将记录写入目标端；
- BasePlugin 同时提供 Reader 与 Writer 能力，并统一数据库类型映射。
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional


@dataclass
class SyncConfig:
    """单次同步配置。"""
    task_id: int = 0
    task_name: str = ""
    source_type: str = "manual"          # managed | manual
    source_task_id: Optional[int] = None

    # 源端连接
    src_db_type: str = ""
    src_host: str = ""
    src_port: int = 0
    src_username: str = ""
    src_password: str = ""
    src_db_name: str = ""                # database/schema
    src_schema: str = ""
    source_table: str = ""
    source_tables_list: List[str] = field(default_factory=list)
    exclude_tables: List[str] = field(default_factory=list)   # 排除表清单（对标 KDTS「排除指定表」）
    source_where: str = ""

    # 目标端连接
    tgt_db_type: str = ""
    tgt_host: str = ""
    tgt_port: int = 0
    tgt_username: str = ""
    tgt_password: str = ""
    tgt_db_name: str = ""
    tgt_schema: str = ""
    target_table: str = ""

    # 同步策略
    sync_mode: str = "full"              # full | incremental | realtime
    save_mode: str = "append"            # append | overwrite | upsert | create_if_not_exists
    column_mapping: List[Dict[str, Any]] = field(default_factory=list)
    type_mapping: Dict[str, str] = field(default_factory=dict)  # 自定义源类型→目标类型覆盖（对标 KDTS 类型映射自定义）
    field_ide: str = "origin"            # origin | upper | lower | camel | underscore
    incremental_column: str = ""
    incremental_value: str = ""
    batch_size: int = 1000
    error_threshold: int = 0
    skip_precheck: bool = False         # 跳过迁移前预校验（默认强制执行）
    precheck_sample_rows: int = 20      # 数据级预检采样行数（0=跳过试写）

    # 实时同步（Flink CDC 预留）
    realtime_enabled: bool = False
    flink_config: Dict[str, Any] = field(default_factory=dict)

    # 全库迁移 / 校验（pg2mysql 风格）
    full_db_migrate: bool = False         # 全库迁移模式（一次同步所有表）
    validate_before_run: bool = False     # 执行前做 Schema 兼容性校验
    verify_after_run: bool = False        # 执行后做迁移数据校验
    # 断点续跑（对标 influxdb2tsfile --resume）：上次迁移已成功的表跳过不重迁，
    # 只补做缺失/失败的表；由迁移计划依据 manifest 生成
    skip_tables: List[str] = field(default_factory=list)
    # 多表并行迁移（对标 KDTS/DTS 并行度）：>1 且多表时按并行度并发迁移。
    # 引擎配置实例隔离——每个 worker 独立 SyncEngine（浅拷贝 config + 独立连接），
    # 因为 _run_single_table 会改写共享 config 的 source_table/target_table。
    parallel_tables: int = 1
    # 表级完整性对象迁移（对标 DTS/KDTS）：索引（含唯一索引）与
    # 唯一/外键/CHECK 约束。默认关闭以免影响普通同步任务；迁移计划显式开启。
    migrate_indexes: bool = False
    migrate_constraints: bool = False


@dataclass
class ColumnMeta:
    """列元数据。"""
    name: str
    type: str = "STRING"
    nullable: bool = True
    default: Any = None
    max_length: Optional[int] = None
    numeric_precision: Optional[int] = None
    numeric_scale: Optional[int] = None
    # 以下两项原先靠"动态属性"承载（各源插件赋值、目标插件 getattr 读取），
    # 正规化为字段后契约清晰：目标端建表必须能还原主键与自增，
    # 否则迁移产物无主键/无自增，后续同步写入会出现重复行与主键冲突。
    is_primary: bool = False
    auto_increment: bool = False
    # 无符号整型（MySQL COLUMN_TYPE 'int unsigned' 等）。达梦/Oracle/PG 无
    # 无符号整型，映射时必须升位（TINYINT U→SMALLINT / INT U→BIGINT /
    # BIGINT U→DECIMAL(20)），否则 21 亿以上的值直接溢出。
    unsigned: bool = False


def matrix_suggest(config, tgt_db: str, type_str: str) -> Optional[str]:
    """跨源类型兜底建议：用统一类型矩阵把"异库特有类型"翻译成目标库可用类型。

    各 SinkWriter 的 _map_to_xxx_type 主要识别本库类型名；而源端列的 type 直接来自
    源库 list_columns（可能是 JSONB / XMLTYPE / ROWID / INET / HIERARCHYID 等）。
    若未命中就落到 VARCHAR(255)/NVARCHAR(4000)/VARCHAR2(4000) 兜底，会丢语义
    （数值列变字符串列、大对象被截断）。此处调用 core.sync.type_matrix 给出建议
    类型；未识别或目标库明确不支持（level=fail）时返回 None，由调用方保留兜底。
    """
    src = getattr(config, "src_db_type", "") or ""
    # 自定义类型映射覆盖（对标 KDTS）：type_mapping={"源类型base":"目标类型"} 命中即直取，
    # 大小写不敏感、支持裸类型名（decimal → NUMBER(10,2) 这种带精度的目标写法也可）
    _tm = getattr(config, "type_mapping", None) or {}
    if _tm:
        base = (type_str or "").split("(")[0].strip().lower()
        for k, v in _tm.items():
            if k.split("(")[0].strip().lower() == base:
                return v
    try:
        from core.sync.type_matrix import map_type
        r = map_type(src, tgt_db, type_str)
    except Exception:
        return None
    if r.get("level") == "fail":
        return None
    return r.get("target_type") or None


@dataclass
class ReadResult:
    """Reader 返回的一批记录。"""
    records: List[List[Any]] = field(default_factory=list)
    columns: List[str] = field(default_factory=list)
    has_more: bool = False
    next_value: Optional[Any] = None  # 增量下次起点


class SourceReader(ABC):
    """源端读取器抽象。"""

    def __init__(self, config: SyncConfig, plugin):
        self.config = config
        self.plugin = plugin

    @abstractmethod
    def connect(self) -> Any:
        """建立连接，返回 connection 对象。"""
        pass

    @abstractmethod
    def list_tables(self) -> List[str]:
        """列出数据库下所有表。"""
        pass

    @abstractmethod
    def list_columns(self, table: str) -> List[ColumnMeta]:
        """返回表列元数据。"""
        pass

    @abstractmethod
    def read_batch(self, cursor: Any) -> ReadResult:
        """读取下一批数据。"""
        pass

    def close(self, cursor: Any = None, conn: Any = None):
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass


class SinkWriter(ABC):
    """目标端写入器抽象。"""

    def __init__(self, config: SyncConfig, plugin):
        self.config = config
        self.plugin = plugin

    @abstractmethod
    def connect(self) -> Any:
        pass

    @abstractmethod
    def prepare_table(self, conn: Any, columns: List[ColumnMeta]) -> None:
        """按 save_mode 准备目标表。"""
        pass

    def finalize_table(self, conn: Any, columns: List[ColumnMeta]) -> None:
        """整表数据写入完成后的收尾钩子（默认空实现）。

        需要「数据落库后」才能做的结构修正放在这里，例如 PG 自增列的序列
        归位（setval）——建表时无法知道最终 MAX 值，只有灌完数据才能对齐。
        失败不应阻断数据迁移结论：抛异常由调用方记录为 warning。
        """
        return None

    @abstractmethod
    def write_batch(self, conn: Any, records: List[List[Any]],
                    columns: List[str]) -> int:
        """写入一批记录，返回成功写入行数。"""
        pass

    def close(self, cursor: Any = None, conn: Any = None):
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass


class BasePlugin(ABC):
    """同步插件基类。每个插件为指定数据库类型提供 Reader/Writer。"""

    db_type: str = ""
    default_ports: Dict[str, int] = {}

    @abstractmethod
    def create_reader(self, config: SyncConfig) -> SourceReader:
        pass

    @abstractmethod
    def create_writer(self, config: SyncConfig) -> SinkWriter:
        pass

    @abstractmethod
    def type_to_java(self, db_type: str, value: Any) -> Any:
        """把数据库原生值转为平台统一 Java 类型（int/float/str/bytes/None）。"""
        pass

    @abstractmethod
    def java_to_db(self, java_value: Any, target_type: str) -> Any:
        """把 Java 类型值转为目标数据库可接受的值。"""
        pass

    @abstractmethod
    def quote_identifier(self, name: str) -> str:
        pass

    def normalize_identifier(self, name: str, ide: str = "origin") -> str:
        if not name:
            return name
        if ide == "origin":
            return name
        if ide == "upper":
            return name.upper()
        if ide == "lower":
            return name.lower()
        if ide == "camel":
            parts = name.split("_")
            return parts[0] + "".join(p.capitalize() for p in parts[1:])
        if ide == "underscore":
            import re
            s = re.sub(r"([a-z])([A-Z])", r"\1_\2", name)
            return s.lower()
        return name


class PluginRegistry:
    def __init__(self):
        self._plugins: Dict[str, type] = {}

    def register(self, db_type: str, plugin_cls: type):
        self._plugins[db_type.lower()] = plugin_cls

    def get(self, db_type: str) -> Optional[type]:
        return self._plugins.get(db_type.lower())

    def available(self) -> list:
        """已注册（=可迁移/可同步）的数据库类型清单，稳定排序。

        给前端下拉与接口校验共用：新增插件只需注册，界面上自动出现，
        不会像过去那样在模板里硬编码两三个类型。
        """
        return sorted(self._plugins.keys())

    def get_plugin(self, db_type: str) -> Optional["BasePlugin"]:
        """返回插件实例（用于调用 disable_constraints 等实例方法）。"""
        cls = self.get(db_type)
        if not cls:
            raise ValueError(f"不支持的同步数据库类型: {db_type}")
        return cls()

    def create_reader(self, db_type: str, config: SyncConfig) -> SourceReader:
        cls = self.get(db_type)
        if not cls:
            raise ValueError(f"不支持的同步数据库类型: {db_type}")
        plugin = cls()
        return plugin.create_reader(config)

    def create_writer(self, db_type: str, config: SyncConfig) -> SinkWriter:
        cls = self.get(db_type)
        if not cls:
            raise ValueError(f"不支持的同步数据库类型: {db_type}")
        plugin = cls()
        return plugin.create_writer(config)
