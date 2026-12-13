# -*- coding: utf-8 -*-
"""块级备份插件（文件 / 操作系统 / 虚拟机·虚拟化）。

设计意图（对应"备份要依靠插件完成"）：
- 备份引擎不再各自实现"怎么打包"，统一通过本模块的插件执行块级入库；
- 插件是**可注册、可启停、可列举**的，配置存 ``system_config.block_plugins``；
- 每个插件只负责两件事：**从任务里推导备份源**、**调用块级编排层**，
  分块/去重/增量/校验全部复用 ``core.block_backup`` 与 ``core.chunk_store``。

三类插件的差异只在源与排除规则：
- ``block_file``：目录/文件（跳过伪文件系统、socket/fifo）；
- ``block_os``：整机（``/`` 或指定磁盘/分区），块设备走设备直读；
- ``block_vm``：虚拟磁盘文件（raw/qcow2/vmdk/vhd），以及虚拟化平台导出的
  磁盘产物；块级化后同一虚机的多次备份只存变化块。
"""
import json
import logging
import os
from typing import Any, Dict, List, Optional

from core import block_backup
from core import db

logger = logging.getLogger(__name__)

CONFIG_KEY = "block_plugins"


# --------------------------------------------------------------------------- 配置
def _raw_config() -> dict:
    try:
        raw = db.get_system_config(CONFIG_KEY)
        if isinstance(raw, str) and raw.strip():
            return json.loads(raw)
        if isinstance(raw, dict):
            return raw
    except Exception as exc:                  # noqa: BLE001
        logger.warning("[block] 读取插件配置失败（按默认全启用）: %s", exc)
    return {}


def _cfg(plugin_id: str) -> dict:
    return (_raw_config().get(plugin_id) or {})


def set_enabled(plugin_id: str, enabled: bool) -> dict:
    cfg = _raw_config()
    item = cfg.get(plugin_id) or {}
    item["enabled"] = bool(enabled)
    cfg[plugin_id] = item
    db.set_system_config(CONFIG_KEY, json.dumps(cfg, ensure_ascii=False))
    return {"plugin": plugin_id, "enabled": bool(enabled)}


# --------------------------------------------------------------------------- 契约
class BlockPlugin:
    """块级备份插件基类。"""

    id: str = ""
    scope: str = ""
    name: str = ""
    description: str = ""
    #: 该插件支持哪些备份类型
    levels = ("full", "incremental")

    # ---- 配置 ----
    def enabled(self) -> bool:
        return bool(_cfg(self.id).get("enabled", True))

    def default_store_root(self) -> str:
        import config
        return _cfg(self.id).get("store_root") or os.path.join(
            config.BACKUP_ROOT, "blockstore")

    # ---- 源推导（子类实现）----
    def sources(self, task: dict) -> List[str]:
        raise NotImplementedError

    def excludes(self, task: dict) -> List[str]:
        opts = _opts(task)
        ex = opts.get("block_excludes") or opts.get("excludes") or []
        return [str(x) for x in ex if x]

    def job_name(self, task: dict) -> str:
        return str(task.get("name") or task.get("db_name") or self.scope)

    # ---- 执行 ----
    def preflight(self, task: dict) -> dict:
        """开跑前检查：插件启用、源存在、可达。"""
        if not self.enabled():
            return {"ok": False, "message": "块级插件 %s 已被停用" % self.id}
        try:
            srcs = self.sources(task)
        except Exception as exc:              # noqa: BLE001
            return {"ok": False, "message": "推导备份源失败: %s" % exc}
        if not srcs:
            return {"ok": False, "message": "未配置块级备份源"
                                            "（extra_options.block_sources）"}
        missing = [s for s in srcs if not os.path.exists(str(s))]
        if missing:
            return {"ok": False, "message": "备份源不存在: %s" % ", ".join(missing[:3])}
        return {"ok": True, "sources": srcs,
                "message": "块级源就绪（%d 个）" % len(srcs)}

    def run(self, task: dict, backup_type: str = "full",
            parent_job: Optional[int] = None, **kw) -> dict:
        chk = self.preflight(task)
        if not chk.get("ok"):
            raise ValueError(chk.get("message") or "块级预检未通过")
        parent = parent_job
        if parent is None and str(backup_type).lower() != "full":
            prev = block_backup.last_job(self.scope, self.job_name(task))
            parent = prev.get("id") if prev else None
        return block_backup.run(
            self.scope, chk["sources"],
            store_root=self.default_store_root(),
            excludes=self.excludes(task),
            name=self.job_name(task), parent_id=parent,
            chunk_opts=_opts(task).get("chunk_opts") or None,
            **(kw or {}))

    def restore(self, job_id: int, target: str = "", verify: bool = True) -> dict:
        return block_backup.restore(job_id, target_root=target, verify=verify)


# --------------------------------------------------------------------------- 内置插件
class FileBlockPlugin(BlockPlugin):
    id = "block_file"
    scope = "file"
    name = "文件块级备份"
    description = ("目录/文件按内容定义分块入库，天然去重；增量只写变化块，"
                   "恢复按清单精确重建并逐成员校验 sha256。")

    def sources(self, task: dict) -> List[str]:
        opts = _opts(task)
        srcs = opts.get("block_sources") or opts.get("source_paths")
        if srcs:
            return [str(x) for x in srcs]
        # 兜底：任务里配置的备份路径（file 引擎的 backup_path / db_name）
        for key in ("backup_path", "db_name", "source_root"):
            if task.get(key):
                return [str(task[key])]
        return []


class OsBlockPlugin(BlockPlugin):
    id = "block_os"
    scope = "os"
    name = "操作系统块级备份"
    description = ("整机/分区级保护：目录走文件级块化，块设备（/dev/sdX、/dev/loopX）"
                   "直读字节流后分块入库；恢复为镜像文件或（显式允许时）写回设备。")

    def sources(self, task: dict) -> List[str]:
        opts = _opts(task)
        srcs = opts.get("block_sources") or opts.get("source_root")
        if isinstance(srcs, str):
            return [srcs]
        if srcs:
            return [str(x) for x in srcs]
        return ["/"]

    def excludes(self, task: dict) -> List[str]:
        base = super().excludes(task)
        # 整机备份默认跳过运行时伪文件系统与缓存目录（备份它们没有意义）
        # 目录语义排除（不带通配符 → 命中整棵子树）。不用 "/tmp/*" 这类写法：
        # * 若跨目录会把 /tmp 下的业务目录一并排除（真机复现）。
        default = ["/proc", "/sys", "/dev", "/run", "/tmp",
                   "/var/cache", "*/__pycache__"]
        # 平台自身的备份目录/块存储不能进整机镜像：那会把"备份自身"再备份
        # 一遍（数据翻倍、且块存储边写边读永远在变）。只在源覆盖到它时排除。
        try:
            import config as _cfg
            root = str(getattr(_cfg, "BACKUP_ROOT", "") or "").rstrip("/")
            srcs = self.sources(task) or []
            if root and any(str(s).rstrip("/") in ("", "/") or
                            root.startswith(str(s).rstrip("/") + "/")
                            for s in srcs):
                default.append(root)
        except Exception:                     # noqa: BLE001
            pass
        return base + default


class VmBlockPlugin(BlockPlugin):
    id = "block_vm"
    scope = "vm"
    name = "虚拟机块级备份"
    description = ("虚拟磁盘（raw/qcow2/vmdk/vhd）按块入库，同一虚机多次备份只存"
                   "变化块；配合虚拟化平台导出的磁盘产物可直接形成块级恢复点。")

    def sources(self, task: dict) -> List[str]:
        opts = _opts(task)
        for key in ("disk_paths", "block_sources", "vm_disks"):
            val = opts.get(key)
            if isinstance(val, str):
                return [val]
            if val:
                return [str(x) for x in val]
        # 平台导出目录（vm 引擎把磁盘落到 artifact 目录）
        for key in ("vm_artifact_dir", "artifact_path", "backup_path"):
            if opts.get(key):
                return [str(opts[key])]
            if task.get(key):
                return [str(task[key])]
        return []


PLUGINS: Dict[str, BlockPlugin] = {
    p.id: p for p in (FileBlockPlugin(), OsBlockPlugin(), VmBlockPlugin())
}


# --------------------------------------------------------------------------- 便捷入口
def _opts(task: dict) -> dict:
    eo = (task or {}).get("extra_options")
    if isinstance(eo, str):
        try:
            eo = json.loads(eo or "{}")
        except Exception:                     # noqa: BLE001
            eo = {}
    return eo if isinstance(eo, dict) else {}


def get(plugin_id: str) -> Optional[BlockPlugin]:
    return PLUGINS.get(str(plugin_id or "").lower())


def for_scope(scope: str) -> Optional[BlockPlugin]:
    for p in PLUGINS.values():
        if p.scope == scope:
            return p
    return None


def catalog() -> List[dict]:
    """插件清单（供 /api 页面展示与启停）。"""
    out = []
    for p in PLUGINS.values():
        out.append({"id": p.id, "scope": p.scope, "name": p.name,
                    "description": p.description,
                    "enabled": p.enabled(), "levels": list(p.levels),
                    "store_root": p.default_store_root()})
    return out


def run_via_plugin(plugin_id: str, task: dict, backup_type: str = "full",
                   **kw) -> dict:
    """引擎侧统一入口：按插件执行块级备份。"""
    p = get(plugin_id)
    if not p:
        raise ValueError("未知的块级插件: %s" % plugin_id)
    return p.run(task, backup_type=backup_type, **kw)


def uses_block_engine(task: dict) -> bool:
    """任务是否要按块级执行。

    优先级：``extra_options.backup_engine`` 显式指定 > 插件开关。
    只在显式开启时启用，避免改变既有 tar 备份的默认行为。
    """
    opts = _opts(task)
    engine = str(opts.get("backup_engine") or "").strip().lower()
    if engine in ("block", "chunk", "cdc-block"):
        return True
    if engine in ("tar", "stream", "export"):
        return False
    # 未显式指定时**一律按既有实现**（tar / 虚拟化平台导出）。
    # 不能因为"块级插件默认启用"就自动切块级：那会让既有任务的产物语义、
    # 恢复路径、增量基线全部变化（真机回归：Windows 增量备份被切成块级）。
    # 需要块级请在任务 extra_options 里显式写 backup_engine=block。
    return False
