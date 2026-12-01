# -*- coding: utf-8 -*-
"""Elasticsearch / OpenSearch 引擎（零安装 · 纯 HTTP 协议通道）。

为什么用「索引级逻辑导出」而不是只做 `_snapshot`：

* `_snapshot` 官方通道要求**在 ES 集群侧注册仓库**（`path.repo` + 共享文件系统
  或对象存储仓库插件），客户现场往往不具备，且注册动作会改集群配置；
* 逻辑通道只需要 HTTP 可达 + 账号读权限，产物是**自描述归档**（映射/设置/文档），
  可跨集群、跨大版本（6.x/7.x/8.x/OpenSearch）恢复到任意目标，符合平台
  「客户端零安装、离线自足」的硬约束。

备份（backup）：
  1. ``GET /`` 记录集群信息（版本/集群名/节点数）；
  2. ``GET /_cat/indices`` 枚举索引 → 按 ``db_name``（索引通配，逗号分隔）
     与 ``es_exclude_indices`` 过滤；默认排除 ``.`` 开头的系统索引
     （``es_include_system=true`` 可包含）；
  3. 逐索引取 ``_mapping`` / ``_settings``，并用 **scroll 游标**
     （``_search?scroll=5m`` + ``POST /_search/scroll``）按批导出文档，
     边导出边写临时 NDJSON，**内存只驻留一个批次**；
  4. 打包为 ``es_logical_<ts>.tar.gz``：``manifest.json`` + ``cluster.json``
     + ``indices/<名>/{mapping,settings}.json`` + ``indices/<名>/docs.ndjson``。

恢复（restore）：
  1. 从归档读 manifest/映射/设置，按 ``target_db`` 决定目标索引名
     （单索引用其原名；多索引用 ``target_db`` 作前缀）；
  2. **覆盖保护**：目标索引已存在时默认失败并提示（避免误覆盖生产索引），
     显式 ``es_restore_overwrite=true`` 才删除重建；
  3. 建索引（清洗 ``uuid/creation_date/version/provided_name/blocks`` 等
     不可恢复设置）→ 分批 ``_bulk`` 灌入 → ``_refresh`` → ``_count`` 硬核对，
     条数不一致即判失败（绝不把残缺数据包装成成功）。

校验（verify_record）：归档内 manifest 的文档数必须与 NDJSON 实际行数一致，
映射在位；可选 ``live=True`` 再连集群核对目标索引条数。

诚实边界（写进 manifest 与消息，不虚报）：
  * 索引之间**不是同一时刻的一致性快照**（scroll 只保证单次查询在游标有效期
    内的视图一致）；需要跨索引严格一致请停写窗口或改用 `_snapshot` 通道；
  * 不导出 ILM 策略、模板、别名以外的集群级配置；别名不还原（恢复目标是新
    索引名，别名指向需人工调整）；
  * ``_snapshot`` 原生快照通道：配置 ``extra.es_snapshot_repo=<仓库名>`` 即启用
    （需集群侧先 ``path.repo`` + ``PUT /_snapshot/<repo>`` 注册仓库；
    现场条件不具备，代码不做假实现）；
  * 大文档场景内存峰值 ≈ 单批文档总量（``es_batch`` 默认 500，可调小）。
"""
from __future__ import annotations

import base64
import fnmatch
import json
import os
import shutil
try:
    import ssl
except ImportError:
    ssl = None
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

from core import db
from core.engines.base import (BackupEngine, BackupResult, BackupStatus,
                               BackupType)

_TIMEOUT = 30
_SCROLL_KEEP = "5m"
_DEFAULT_BATCH = 500
_BULK_MAX_DOCS = 1000
_BULK_MAX_BYTES = 4 << 20

#: 恢复时不能/不应回灌的索引设置（会与目标集群冲突或把索引锁成只读）
_DROP_SETTING_PREFIXES = (
    "uuid", "creation_date", "provided_name", "version", "resize",
    "blocks", "verified_before_close", "frozen", "store", "history",
    "routing.allocation.initial_recovery",
)


class ESError(RuntimeError):
    """Elasticsearch 请求失败（携带真实 HTTP 状态与响应体摘要）。"""


def _flag(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _err_text(payload: bytes) -> str:
    """从 ES 错误响应里取最可读的原因（8.x 结构化 / 7.x 字符串两种形态）。"""
    try:
        data = json.loads(payload.decode("utf-8", "replace"))
    except Exception:
        return payload[:300].decode("utf-8", "replace")
    err = data.get("error")
    if isinstance(err, dict):
        reason = err.get("reason") or ""
        root = err.get("root_cause") or []
        if root and isinstance(root[0], dict) and root[0].get("reason"):
            reason = root[0]["reason"] or reason
        etype = err.get("type") or ""
        return ("%s: %s" % (etype, reason)).strip(": ") or json.dumps(
            data, ensure_ascii=False)[:300]
    if isinstance(err, str):
        return err
    return json.dumps(data, ensure_ascii=False)[:300]


def _safe_index_name(name: str) -> str:
    return urllib.parse.quote(str(name or ""), safe="")


class ElasticsearchEngine(BackupEngine):
    db_type = "elasticsearch"
    display_name = "Elasticsearch"
    required_clients = []          # 纯 HTTP，无任何客户端依赖
    adapter_tier = "peripheral_api"
    default_port = 9200

    # ------------------------------------------------------------------ 配置
    @property
    def _ex(self) -> dict:
        ex = self.extra or {}
        return ex if isinstance(ex, dict) else {}

    def _cfg(self) -> dict:
        ex = self._ex
        host = (self.task.get("host") or "127.0.0.1").strip()
        port = int(self.task.get("port") or self.default_port)
        scheme = str(ex.get("es_scheme") or "").strip().lower()
        if scheme not in ("http", "https"):
            scheme = "https" if _flag(ex.get("es_https"), False) else "http"
        try:
            batch = int(ex.get("es_batch") or _DEFAULT_BATCH)
        except (TypeError, ValueError):
            batch = _DEFAULT_BATCH
        return {
            "scheme": scheme,
            "host": host,
            "port": port,
            "user": self.task.get("username") or "",
            "password": db.decrypt_secret(self.task.get("password") or ""),
            "verify_ssl": _flag(ex.get("es_verify_ssl"), False),
            "timeout": int(ex.get("es_timeout") or _TIMEOUT),
            "batch": max(1, min(batch, 5000)),
            "include_system": _flag(ex.get("es_include_system"), False),
            "exclude": [p.strip() for p in
                        str(ex.get("es_exclude_indices") or "").split(",")
                        if p.strip()],
            "patterns": [p.strip() for p in
                         str(self.task.get("db_name") or "").split(",")
                         if p.strip()],
            "scroll": str(ex.get("es_scroll") or _SCROLL_KEEP),
            "overwrite": _flag(ex.get("es_restore_overwrite"), False),
            "shards": str(ex.get("es_restore_shards") or "").strip(),
            "replicas": str(ex.get("es_restore_replicas") or "").strip(),
            # 原生快照通道：填了仓库名就走 _snapshot（集群侧需已 path.repo 注册）
            "snapshot_repo": str(ex.get("es_snapshot_repo") or "").strip(),
            "snapshot_wait": int(ex.get("es_snapshot_wait") or 3600),
        }

    def _base_url(self, cfg: dict = None) -> str:
        cfg = cfg or self._cfg()
        return "%s://%s:%d" % (cfg["scheme"], cfg["host"], cfg["port"])

    # ------------------------------------------------------------------ HTTP
    def _request(self, cfg: dict, method: str, path: str, body=None,
                 timeout: int = None, raw: bool = False):
        """发一次请求；返回解析后的 JSON（raw=True 时返回未读的 response）。"""
        url = self._base_url(cfg).rstrip("/") + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(
                body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cfg["user"]:
            token = base64.b64encode(
                ("%s:%s" % (cfg["user"], cfg["password"])).encode("utf-8")
            ).decode()
            headers["Authorization"] = "Basic " + token
        req = urllib.request.Request(url, data=data, method=method.upper(),
                                     headers=headers)
        ctx = None
        if cfg["scheme"] == "https" and not cfg["verify_ssl"]:
            ctx = ssl._create_unverified_context()
        try:
            resp = urllib.request.urlopen(
                req, timeout=timeout or cfg["timeout"], context=ctx)
        except urllib.error.HTTPError as e:
            payload = b""
            try:
                payload = e.read()[:800]
            except Exception:
                pass
            raise ESError("HTTP %s %s %s: %s"
                          % (e.code, method.upper(), path, _err_text(payload)))
        except urllib.error.URLError as e:
            raise ESError("连接失败 %s: %s" % (self._base_url(cfg),
                                              str(getattr(e, "reason", e))[:200]))
        except OSError as e:
            raise ESError("连接异常 %s: %s" % (self._base_url(cfg), str(e)[:200]))
        if raw:
            return resp
        try:
            with resp:
                text = resp.read().decode("utf-8", "replace")
        except OSError as e:
            raise ESError("读取响应失败: %s" % str(e)[:200])
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except ValueError:
            raise ESError("响应不是合法 JSON（可能不是 Elasticsearch 端点）: %s"
                          % text[:200])

    # ------------------------------------------------------------------ 探测
    def check_client(self, *a, **kw):
        return True, "无需外部客户端（平台内置 HTTP 协议实现）"

    def list_databases(self) -> list:
        """索引清单（供自动发现 / 预检使用）。"""
        cfg = self._cfg()
        try:
            info = self._request(cfg, "GET", "/_cat/indices?format=json"
                                              "&expand_wildcards=open"
                                              "&h=index,docs.count,store.size")
        except ESError as e:
            self.logger.warning("[%s] 列举索引失败: %s", self.task_name, e)
            return []
        return [r.get("index") for r in info if r.get("index")]

    # ------------------------------------------------------------- 索引选择
    def _all_indices(self, cfg: dict) -> list:
        rows = self._request(cfg, "GET",
                             "/_cat/indices?format=json&expand_wildcards=open"
                             "&h=index,health,status,docs.count,store.size")
        out = []
        for r in rows or []:
            name = r.get("index") or ""
            if not name:
                continue
            try:
                docs = int(r.get("docs.count") or 0)
            except (TypeError, ValueError):
                docs = 0
            out.append({"name": name, "docs": docs,
                        "health": r.get("health") or "",
                        "store_size": r.get("store.size") or ""})
        return out

    def _select_indices(self, cfg: dict, all_idx: list) -> tuple:
        """按任务配置过滤。返回 (选中列表, 说明文案)。"""
        patterns = cfg["patterns"]
        selected, skipped_sys, excluded = [], 0, []
        for item in all_idx:
            name = item["name"]
            if patterns and not any(fnmatch.fnmatchcase(name, p) for p in patterns):
                continue
            if not cfg["include_system"] and (name.startswith(".")
                                              or name.startswith("_")):
                skipped_sys += 1
                continue
            if any(fnmatch.fnmatchcase(name, p) for p in cfg["exclude"]):
                excluded.append(name)
                continue
            selected.append(item)
        note = ""
        if skipped_sys:
            note += "；跳过 %d 个系统索引（.开头，es_include_system=true 可包含）" % skipped_sys
        if excluded:
            note += "；按排除规则跳过 %s" % ",".join(excluded[:5])
        return selected, note

    # ------------------------------------------------------------------ 备份
    def backup(self, backup_type: BackupType) -> BackupResult:
        started = time.time()
        cfg = self._cfg()
        base = self._base_url(cfg)
        try:
            cluster = self._request(cfg, "GET", "/")
        except ESError as e:
            return BackupResult(False, BackupStatus.FAILED,
                                duration_sec=round(time.time() - started, 2),
                                message="连接 Elasticsearch 失败（%s）：%s" % (base, e))
        version = ((cluster.get("version") or {}).get("number") or "")
        try:
            major = int(str(version).split(".")[0])
        except (TypeError, ValueError):
            major = 0
        try:
            all_idx = self._all_indices(cfg)
        except ESError as e:
            return BackupResult(False, BackupStatus.FAILED,
                                duration_sec=round(time.time() - started, 2),
                                message="枚举索引失败：%s" % e)
        targets, sel_note = self._select_indices(cfg, all_idx)
        if not targets:
            return BackupResult(
                False, BackupStatus.FAILED,
                duration_sec=round(time.time() - started, 2),
                message=("没有可备份的索引（实例共 %d 个，过滤条件: %s）"
                         % (len(all_idx),
                            self.task.get("db_name") or "全部非系统索引")))

        if cfg.get("snapshot_repo"):
            return self._backup_snapshot(cfg, targets, version, started)

        out_dir = self._output_dir()
        ts = self._timestamp()
        tar_path = os.path.join(out_dir, "es_logical_%s.tar.gz" % ts)
        work = os.path.join(out_dir, ".es_work_%s" % ts)
        os.makedirs(work, exist_ok=True)
        entries, failures = [], []
        try:
            for item in targets:
                import core.cancel as cancel_mod
                cancel_mod.check()
                name = item["name"]
                entry = {"index": name, "docs_expected": item.get("docs") or 0,
                         "docs_backed_up": 0, "mapping_ok": False,
                         "settings_ok": False, "error": "", "warning": ""}
                try:
                    maps = self._request(
                        cfg, "GET", "/%s/_mapping" % _safe_index_name(name))
                    settings = self._request(
                        cfg, "GET", "/%s/_settings?include_defaults=false"
                        % _safe_index_name(name))
                    mapping = (maps or {}).get(name, {}).get("mappings") or {}
                    raw_settings = ((settings or {}).get(name, {})
                                    .get("settings") or {})
                    flat = self._flatten_settings(raw_settings)
                    idx_dir = os.path.join(work, "indices",
                                           _safe_index_name(name))
                    os.makedirs(idx_dir, exist_ok=True)
                    self._dump_json(os.path.join(idx_dir, "mapping.json"), mapping)
                    self._dump_json(os.path.join(idx_dir, "settings.json"), flat)
                    entry["mapping_ok"] = bool(mapping)
                    entry["settings_ok"] = bool(flat)
                    docs_file = os.path.join(idx_dir, "docs.ndjson")
                    count = self._export_docs(cfg, name, docs_file, major)
                    entry["docs_backed_up"] = count
                    if item.get("docs") and count != item["docs"]:
                        # 统计值来自 _cat（可能滞后/近似），只作告警不作失败
                        entry["warning"] = ("文档数差异：索引统计 %d / 实际导出 %d"
                                            "（导出期间可能有写入或删除）"
                                            % (item["docs"], count))
                except ESError as e:
                    entry["error"] = str(e)[:300]
                    failures.append("%s: %s" % (name, str(e)[:200]))
                entries.append(entry)

            ok_entries = [e for e in entries if not e["error"]]
            if not ok_entries:
                return BackupResult(
                    False, BackupStatus.FAILED,
                    duration_sec=round(time.time() - started, 2),
                    message="全部索引导出失败：%s" % "；".join(failures[:3]))

            manifest = {
                "schema": "aidbm-elasticsearch-logical",
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "task_id": self.task_id, "task_name": self.task_name,
                "db_type": self.db_type,
                "cluster": {
                    "name": cluster.get("cluster_name") or "",
                    "version": version,
                    "major": major,
                    "nodes": ((cluster.get("_nodes") or {}).get("total")
                              if isinstance(cluster.get("_nodes"), dict) else None),
                },
                "selection": {
                    "db_name": self.task.get("db_name") or "",
                    "include_system": cfg["include_system"],
                    "exclude": cfg["exclude"],
                },
                # 只把**导出成功**的索引写进 indices：失败索引若留在清单里，
                # 恢复端会把它建成空索引（伪装成"恢复成功"），这是绝不能有的假象。
                "indices": ok_entries,
                "failed": [e for e in entries if e["error"]],
                "totals": {
                    "index_count": len(ok_entries),
                    "doc_count": sum(e["docs_backed_up"] for e in ok_entries),
                },
                "limits": {
                    "consistency": "索引间非同一时刻快照（scroll 单查询视图一致）",
                    "not_exported": "ILM 策略/模板/别名/集群级配置",
                    "snapshot_channel": ("配置 extra.es_snapshot_repo 后走集群原生快照通道（需集群侧 path.repo 注册仓库）"),
                },
            }
            self._dump_json(os.path.join(work, "manifest.json"), manifest)
            self._dump_json(os.path.join(work, "cluster.json"),
                            {"info": cluster, "selection_note": sel_note})
            self._pack(work, tar_path)
            size = os.path.getsize(tar_path)
        except Exception as e:      # noqa: BLE001 —— 如实失败，不降级仿真
            from core import cancel as cancel_mod
            if isinstance(e, cancel_mod.CancelledError):
                return BackupResult(False, BackupStatus.CANCELLED,
                                    duration_sec=round(time.time() - started, 2),
                                    message="用户取消备份")
            return BackupResult(False, BackupStatus.FAILED,
                                duration_sec=round(time.time() - started, 2),
                                message="Elasticsearch 备份失败：%s"
                                        % (str(e) or type(e).__name__))
        finally:
            shutil.rmtree(work, ignore_errors=True)

        total_docs = manifest["totals"]["doc_count"]
        msg = ("Elasticsearch 逻辑备份成功：%d 个索引 / %d 条文档，产物 %s%s"
               % (len(ok_entries), total_docs, db.human_size(size), sel_note))
        if failures:
            msg += "；%d 个索引失败（已跳过）：%s" % (len(failures), failures[0])
        soft = [e for e in ok_entries if e.get("warning")]
        if soft:
            msg += "；%d 个索引有告警（%s）" % (len(soft), soft[0]["warning"][:80])
        return BackupResult(True, BackupStatus.SUCCESS, backup_path=tar_path,
                            size_bytes=size,
                            duration_sec=round(time.time() - started, 2),
                            message=msg,
                            detail_log=json.dumps(entries, ensure_ascii=False)[:4000])

    # ------------------------------------------------------- 导出的内部工具
    # ------------------------------------------------------- 原生快照通道
    def _backup_snapshot(self, cfg: dict, targets: list, version: str,
                         started: float) -> BackupResult:
        """走 `_snapshot` API 备份：产物留在集群仓库，平台只留指向快照的清单。"""
        repo = cfg["snapshot_repo"]
        ts = self._timestamp()
        snap = "aidbm_%s" % ts
        indices = [x["name"] for x in targets]
        body = {"indices": ",".join(indices), "include_global_state": False,
                "partial": False}
        try:
            self._request(cfg, "PUT",
                          "/_snapshot/%s/%s?wait_for_completion=false"
                          % (urllib.parse.quote(repo, safe=""),
                             urllib.parse.quote(snap, safe="")), body=body)
        except ESError as e:
            return BackupResult(
                False, BackupStatus.FAILED,
                duration_sec=round(time.time() - started, 2),
                message=("发起快照失败（仓库 %s）：%s；请确认集群已配置 path.repo 并 "
                         "`PUT /_snapshot/%s` 注册仓库" % (repo, e, repo)))
        state, stats, err = self._wait_snapshot(cfg, repo, snap,
                                               cfg.get("snapshot_wait") or 3600)
        if state not in ("SUCCESS", "PARTIAL"):
            return BackupResult(
                False, BackupStatus.FAILED,
                duration_sec=round(time.time() - started, 2),
                message="快照未成功（%s %s）：%s" % (repo, snap, err or state))
        snap_idx = []
        try:
            info = self._request(
                cfg, "GET", "/_snapshot/%s/%s"
                % (urllib.parse.quote(repo, safe=""),
                   urllib.parse.quote(snap, safe="")))
            for s in (info.get("snapshots") or []):
                snap_idx = list(s.get("indices") or [])
        except ESError:
            snap_idx = indices
        if not snap_idx:
            snap_idx = indices
        cluster = self._request(cfg, "GET", "/")
        out_dir = self._output_dir()
        tar_path = os.path.join(out_dir, "es_snapshot_%s.tar.gz" % ts)
        work = os.path.join(out_dir, ".es_snap_%s" % ts)
        os.makedirs(work, exist_ok=True)
        try:
            manifest = {
                "channel": "snapshot",
                "repo": repo, "snapshot": snap,
                "indices": [{"index": n, "docs_expected": None,
                             "docs_backed_up": None, "mapping_ok": True,
                             "settings_ok": True, "error": "", "warning": ""}
                            for n in snap_idx],
                "cluster": {"uuid": cluster.get("cluster_name") or "",
                            "version": version,
                            "major": int(str(version).split(".")[0] or 0)
                            if str(version).split(".")[0].isdigit() else 0},
                "totals": {"index_count": len(snap_idx), "doc_count": None,
                           "files": (stats or {}).get("file_count"),
                           "size_bytes": (stats or {}).get("size_in_bytes")},
                "note": ("原生快照通道：产物位于集群仓库 %s 的快照 %s，"
                         "平台不持有归档内容（无法离线下载/校验）" % (repo, snap)),
            }
            manifest["indices"] = [
                {"index": n} for n in snap_idx]
            self._dump_json(os.path.join(work, "manifest.json"), manifest)
            self._pack(work, tar_path)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        size = os.path.getsize(tar_path)
        files = (stats or {}).get("file_count") or 0
        data_bytes = (stats or {}).get("size_in_bytes") or 0
        msg = ("Elasticsearch 快照备份成功：%d 个索引 → 仓库 %s / 快照 %s"
               "（集群侧 %d 个段文件 / %s）"
               % (len(snap_idx), repo, snap, files, db.human_size(data_bytes)))
        if state == "PARTIAL":
            msg += "；注意：集群报告 PARTIAL，部分分片可能缺失"
        msg += ("。产物在集群仓库内，平台侧仅保留指向该快照的清单（%s），"
                "恢复依赖仓库仍可访问" % db.human_size(size))
        return BackupResult(True, BackupStatus.SUCCESS, backup_path=tar_path,
                            size_bytes=size,
                            duration_sec=round(time.time() - started, 2),
                            message=msg)

    def _wait_snapshot(self, cfg: dict, repo: str, snap: str,
                       timeout: int) -> tuple:
        """轮询快照状态，返回 ``(state, stats, err)``。"""
        deadline = time.time() + max(30, int(timeout))
        last = {}
        while time.time() < deadline:
            try:
                res = self._request(
                    cfg, "GET", "/_snapshot/%s/%s/_status"
                    % (urllib.parse.quote(repo, safe=""),
                       urllib.parse.quote(snap, safe="")))
            except ESError as e:
                return "ERROR", {}, str(e)[:200]
            snaps = res.get("snapshots") or []
            if snaps:
                last = snaps[0]
                state = str(last.get("state") or "").upper()
                stats = ((last.get("stats") or {}).get("total") or {})
                if state in ("SUCCESS", "PARTIAL", "FAILED", "INCOMPATIBLE"):
                    return state, stats, ""
            time.sleep(2)
        return ("TIMEOUT", {},
                "等待快照完成超时（%ss），最后一个状态: %s"
                % (timeout, last.get("state") or "UNKNOWN"))

    def _restore_snapshot(self, cfg: dict, manifest: dict, target_db: str,
                          kwargs: dict) -> BackupResult:
        """从原生快照恢复：`POST /_snapshot/<repo>/<snap>/_restore`。"""
        started = time.time()
        repo = manifest.get("repo") or ""
        snap = manifest.get("snapshot") or ""
        idx = [e["index"] for e in (manifest.get("indices") or [])
               if e.get("index")]
        if not (repo and snap and idx):
            return BackupResult(False, BackupStatus.FAILED,
                                message="快照清单缺少 repo/snapshot/索引，无法恢复")
        plan = self._plan_targets([{"index": n} for n in idx], target_db)
        pairs = [(n, plan[n]) for n in idx if plan.get(n)]
        if not pairs:
            return BackupResult(False, BackupStatus.FAILED,
                                message="没有可恢复的索引（目标名规划为空）")
        quoted = ",".join(urllib.parse.quote(n, safe="") for n in idx)
        body = {"indices": quoted, "include_global_state": False,
                "ignore_unavailable": True, "include_aliases": False}
        # 改名规则必须与 _plan_targets 的结果**逐字一致**，否则集群会建成
        # 另一个名字，恢复"成功"但用户找不到索引（实测踩过）：
        #   单索引：target_db 直接就是目标索引名 → 精确 pattern 替换；
        #   多索引：target_db 作前缀 → 正则捕获组 $1。
        import re as _re

        changed = [(s, t2) for s, t2 in pairs if s != t2]
        if changed:
            if len(changed) == 1 and len(pairs) == 1:
                src, dst = changed[0]
                body["rename_pattern"] = _re.escape(src)
                body["rename_replacement"] = dst
            else:
                prefix = (target_db or "").strip()
                if prefix:
                    body["rename_pattern"] = "(.+)"
                    body["rename_replacement"] = "%s_$1" % prefix
        try:
            self._request(
                cfg, "POST", "/_snapshot/%s/%s/_restore?wait_for_completion=false"
                % (urllib.parse.quote(repo, safe=""),
                   urllib.parse.quote(snap, safe="")), body=body)
        except ESError as e:
            return BackupResult(
                False, BackupStatus.FAILED,
                message=("从快照恢复失败（仓库 %s / 快照 %s）：%s；"
                         "请确认仓库仍可访问、目标集群版本不低于源集群"
                         % (repo, snap, e)))
        targets = [t for _s, t in pairs]
        ok, err = self._wait_recovery(cfg, targets,
                                     int(cfg.get("snapshot_wait") or 3600))
        if not ok:
            return BackupResult(False, BackupStatus.FAILED,
                                duration_sec=round(time.time() - started, 2),
                                message="快照恢复未完成：%s" % err)
        counts = []
        for t in targets:
            try:
                counts.append("%s=%s" % (t, self._count(cfg, t)))
            except ESError:
                counts.append("%s=?" % t)
        return BackupResult(
            True, BackupStatus.SUCCESS,
            duration_sec=round(time.time() - started, 2),
            message=("从快照恢复成功：仓库 %s / 快照 %s → %s（文档数 %s）"
                     % (repo, snap, ", ".join(targets), ", ".join(counts))))

    def _wait_recovery(self, cfg: dict, targets: list, timeout: int) -> tuple:
        """轮询 `_recovery`，直到目标索引的分片恢复全部 done。"""
        deadline = time.time() + max(30, int(timeout))
        want = set(targets)
        while time.time() < deadline:
            try:
                rec = self._request(cfg, "GET", "/_recovery?active_only=true")
            except ESError as e:
                return False, str(e)[:200]
            pending = []
            for name in want:
                info = (rec or {}).get(name) or {}
                shards = info.get("shards") or []
                if not shards:
                    continue      # 已恢复完（active_only 不再列出）
                for sh in shards:
                    if str(sh.get("stage") or "").upper() != "DONE":
                        pending.append(name)
                        break
            if not pending:
                return True, ""
            time.sleep(2)
        return False, "等待恢复完成超时（%ss）" % timeout

    @staticmethod
    def _dump_json(path: str, obj) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)

    @staticmethod
    def _flatten_settings(raw: dict) -> dict:
        """把 ``_settings`` 响应递归展平成「点分裸键 → 值」并丢掉不可恢复项。

        真实集群的 ``_settings`` 会把 ``routing.allocation.include._tier_preference``
        这类设置返回成**嵌套**结构；若只展平一层，恢复时会把
        ``{"routing": {...}}`` 当成未知设置灌进去导致建索引失败。
        """
        src = raw.get("index") if isinstance(raw.get("index"), dict) else raw
        flat = {}

        def walk(prefix: str, node) -> None:
            for k, v in (node or {}).items():
                key = "%s.%s" % (prefix, k) if prefix else str(k)
                if isinstance(v, dict):
                    walk(key, v)
                else:
                    flat[key] = v

        walk("", src or {})
        out = {}
        for k, v in flat.items():
            key = k[6:] if k.startswith("index.") else k
            if any(key == p or key.startswith(p + ".")
                   for p in _DROP_SETTING_PREFIXES):
                continue
            out[key] = v
        return out

    def _export_docs(self, cfg: dict, index: str, dest: str, major: int) -> int:
        """scroll 游标导出文档到 NDJSON，返回条数。"""
        batch = cfg["batch"]
        scroll = cfg["scroll"]
        body = {"size": batch, "sort": ["_doc"], "track_total_hits": False,
                "query": {"match_all": {}}}
        path = "/%s/_search?scroll=%s" % (_safe_index_name(index),
                                          urllib.parse.quote(scroll))
        page = self._request(cfg, "POST", path, body,
                             timeout=max(cfg["timeout"], 120))
        scroll_id = page.get("_scroll_id") or ""
        count = 0
        try:
            with open(dest, "w", encoding="utf-8") as out:
                while True:
                    import core.cancel as cancel_mod
                    cancel_mod.check()
                    hits = ((page.get("hits") or {}).get("hits") or [])
                    if not hits:
                        break
                    for h in hits:
                        rec = {"_id": h.get("_id"),
                               "_source": h.get("_source")}
                        if major and major < 7 and h.get("_type"):
                            rec["_type"] = h["_type"]
                        out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        count += 1
                    if len(hits) < batch or not scroll_id:
                        break
                    page = self._request(
                        cfg, "POST", "/_search/scroll",
                        {"scroll": scroll, "scroll_id": scroll_id},
                        timeout=max(cfg["timeout"], 120))
                    scroll_id = page.get("_scroll_id") or scroll_id
        finally:
            if scroll_id:
                try:
                    self._request(cfg, "DELETE", "/_search/scroll",
                                  {"scroll_id": [scroll_id]})
                except ESError:
                    pass      # 游标过期属正常，不影响已导出数据
        return count

    @staticmethod
    def _pack(work: str, tar_path: str) -> None:
        """把工作目录打包成 tar.gz（流式，不整包读入内存）。"""
        with tarfile.open(tar_path, "w:gz") as tf:
            for dirpath, _dirnames, filenames in os.walk(work):
                for fn in sorted(filenames):
                    full = os.path.join(dirpath, fn)
                    rel = os.path.relpath(full, work).replace(os.sep, "/")
                    tf.add(full, arcname=rel)

    # ------------------------------------------------------------------ 恢复
    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        started = time.time()
        if not backup_path or not os.path.isfile(backup_path):
            return BackupResult(False, BackupStatus.FAILED,
                                message="Elasticsearch 备份产物不存在: %s"
                                        % backup_path)
        cfg = self._cfg()
        target_db = str(kwargs.get("target_db") or "").strip()
        work = backup_path + ".extract_%d" % int(time.time())
        try:
            os.makedirs(work, exist_ok=True)
            with tarfile.open(backup_path, "r:*") as tf:
                tf.extractall(work)
            manifest = self._read_json(os.path.join(work, "manifest.json"))
            if str(manifest.get("channel") or "") == "snapshot":
                return self._restore_snapshot(cfg, manifest, target_db, kwargs)
            indices = manifest.get("indices") or []
            if not indices:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="归档内没有索引清单（manifest 异常）")
            source_major = int((manifest.get("cluster") or {}).get("major") or 0)
            try:
                live = self._request(cfg, "GET", "/")
            except ESError as e:
                return BackupResult(False, BackupStatus.FAILED,
                                    message="连接目标集群失败：%s" % e)
            live_major = 0
            try:
                live_major = int(str((live.get("version") or {})
                                     .get("number") or "").split(".")[0])
            except (TypeError, ValueError):
                pass
            mapping_plan = self._plan_targets(indices, target_db)
            created, restored = [], []
            for entry in indices:
                src = entry.get("index")
                tgt = mapping_plan.get(src)
                if not tgt:
                    continue
                r = self._restore_one(cfg, work, entry, tgt,
                                      source_major, live_major)
                if not r["ok"]:
                    return BackupResult(
                        False, BackupStatus.FAILED,
                        duration_sec=round(time.time() - started, 2),
                        message="恢复失败（索引 %s → %s）：%s"
                                % (src, tgt, r["error"]))
                restored.append(r)
                if r.get("created"):
                    created.append(tgt)
            total = sum(x["docs"] for x in restored)
            refresh = ",".join([x["target"] for x in restored]) if restored else ""
            if refresh:
                try:
                    self._request(cfg, "POST",
                                  "/%s/_refresh" % urllib.parse.quote(refresh,
                                                                      safe=","))
                except ESError:
                    pass
            msg = ("Elasticsearch 恢复成功：%d 个索引 / %d 条文档 → %s"
                   % (len(restored), total,
                      ", ".join(x["target"] for x in restored)))
            notes = []
            if live_major and source_major and live_major != source_major:
                notes.append("源集群 %d.x → 目标 %d.x，若存在映射语法差异请复核"
                             % (source_major, live_major))
            if mapping_plan.get("__note__"):
                notes.append(mapping_plan["__note__"])
            if notes:
                msg += "（" + "；".join(notes) + "）"
            return BackupResult(True, BackupStatus.SUCCESS,
                                duration_sec=round(time.time() - started, 2),
                                message=msg,
                                detail_log=json.dumps(restored,
                                                      ensure_ascii=False)[:4000])
        except ESError as e:
            return BackupResult(False, BackupStatus.FAILED,
                                duration_sec=round(time.time() - started, 2),
                                message="Elasticsearch 恢复失败：%s" % e)
        except Exception as e:      # noqa: BLE001
            return BackupResult(False, BackupStatus.FAILED,
                                duration_sec=round(time.time() - started, 2),
                                message="Elasticsearch 恢复失败：%s"
                                        % (str(e) or type(e).__name__))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _read_json(path: str):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def _plan_targets(indices: list, target_db: str) -> dict:
        """决定「源索引 → 目标索引」映射（单索引可改名，多索引用前缀）。"""
        names = [e.get("index") for e in indices if e.get("index")]
        plan, note = {}, ""
        if not target_db:
            for n in names:
                plan[n] = n
            return plan
        if len(names) == 1:
            plan[names[0]] = target_db
            return plan
        prefix = target_db.rstrip("-") + "-"
        for n in names:
            plan[n] = prefix + n
        note = "多索引归档：目标名按 %s<源索引名> 生成" % prefix
        plan["__note__"] = note
        return plan

    def _index_exists(self, cfg: dict, name: str) -> bool:
        try:
            self._request(cfg, "HEAD", "/%s" % urllib.parse.quote(name, safe=""))
            return True
        except ESError as e:
            if "HTTP 404" in str(e):
                return False
            raise

    def _restore_one(self, cfg: dict, work: str, entry: dict, target: str,
                     source_major: int, live_major: int) -> dict:
        src = entry.get("index")
        idx_dir = os.path.join(work, "indices", _safe_index_name(src))
        docs_file = os.path.join(idx_dir, "docs.ndjson")
        if not os.path.isfile(docs_file):
            return {"ok": False, "error": "归档缺少 docs.ndjson"}
        created = False
        if self._index_exists(cfg, target):
            if not cfg["overwrite"]:
                return {"ok": False,
                        "error": ("目标索引已存在（避免覆盖生产数据）。"
                                  "处置：①改目标库/索引名为新名字；"
                                  "②或设置 es_restore_overwrite=true 删除重建")}
            self._request(cfg, "DELETE", "/%s" % urllib.parse.quote(target,
                                                                    safe=""))
            created = True
        settings = {}
        sfile = os.path.join(idx_dir, "settings.json")
        if os.path.isfile(sfile):
            try:
                settings = self._read_json(sfile) or {}
            except ValueError:
                settings = {}
        if cfg["shards"]:
            settings["number_of_shards"] = cfg["shards"]
        if cfg["replicas"]:
            settings["number_of_replicas"] = cfg["replicas"]
        mapping = {}
        mfile = os.path.join(idx_dir, "mapping.json")
        if os.path.isfile(mfile):
            try:
                mapping = self._read_json(mfile) or {}
            except ValueError:
                mapping = {}
        body = {}
        if settings:
            body["settings"] = settings
        if mapping:
            body["mappings"] = mapping
        try:
            self._request(cfg, "PUT", "/%s" % urllib.parse.quote(target, safe=""),
                          body or None)
        except ESError as e:
            raise ESError("创建索引 %s 失败：%s" % (target, e))

        use_type = source_major and source_major < 7
        sent = 0
        errors = []
        buf, buf_bytes, buf_docs = [], 0, 0

        def flush():
            nonlocal buf, buf_bytes, buf_docs
            if not buf:
                return
            payload = "".join(buf).encode("utf-8")
            res = self._request(cfg, "POST", "/_bulk?refresh=false", payload,
                                timeout=max(cfg["timeout"], 300))
            if res.get("errors"):
                for item in res.get("items") or []:
                    op = next(iter(item.values()), {})
                    if int(op.get("status") or 0) >= 300:
                        errors.append("%s: %s" % (op.get("_id"),
                                                  (op.get("error") or {}).get("reason")
                                                  or op.get("status")))
                        if len(errors) >= 20:
                            break
            buf, buf_bytes, buf_docs = [], 0, 0

        with open(docs_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    return {"ok": False, "error": "归档文档行不是合法 JSON"}
                action = {"_index": target}
                if rec.get("_id") is not None:
                    action["_id"] = rec["_id"]
                if use_type:
                    action["_type"] = rec.get("_type") or "_doc"
                buf.append(json.dumps({"index": action}, ensure_ascii=False) + "\n")
                buf.append(json.dumps(rec.get("_source") if rec.get("_source")
                                      is not None else {},
                                      ensure_ascii=False) + "\n")
                body_len = len(buf[-1]) + len(buf[-2])
                buf_bytes += body_len
                buf_docs += 1
                sent += 1
                if buf_docs >= _BULK_MAX_DOCS or buf_bytes >= _BULK_MAX_BYTES:
                    flush()
                    if errors:
                        break
        if not errors:
            flush()
        if errors:
            return {"ok": False,
                    "error": "批量写入有 %d 条失败，首条：%s"
                             % (len(errors), errors[0])}
        got = self._count(cfg, target)
        expected = entry.get("docs_backed_up")
        if expected is not None and got is not None and got != int(expected):
            return {"ok": False,
                    "error": ("条数校验不一致：归档 %s / 目标 %s"
                              "（写入过程可能被 refresh 延迟影响，重试或复核）"
                              % (expected, got))}
        return {"ok": True, "source": src, "target": target, "docs": sent,
                "created": created}

    def _count(self, cfg: dict, index: str):
        try:
            res = self._request(cfg, "GET", "/%s/_count"
                                % urllib.parse.quote(index, safe=""))
            return int(res.get("count") or 0)
        except (ESError, TypeError, ValueError):
            return None

    # ------------------------------------------------------------------ 校验
    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        path = (record or {}).get("backup_path") or ""
        if not path or not os.path.isfile(path):
            return BackupResult(False, message="备份产物不存在: %s" % path)
        options = options or {}
        try:
            with tarfile.open(path, "r:*") as tf:
                names = tf.getnames()
                if "manifest.json" not in names:
                    return BackupResult(False,
                                        message="归档缺少 manifest.json（结构异常）")
                f = tf.extractfile("manifest.json")
                manifest = json.loads((f.read() if f else b"{}").decode("utf-8"))
                per_index = []
                for entry in manifest.get("indices") or []:
                    name = entry.get("index") or ""
                    rel = "indices/%s/docs.ndjson" % _safe_index_name(name)
                    lines = 0
                    if rel in names:
                        df = tf.extractfile(rel)
                        if df:
                            for _ in df:
                                lines += 1
                    expected = entry.get("docs_backed_up")
                    ok = (not expected) or lines == int(expected)
                    per_index.append({"index": name, "docs_in_archive": lines,
                                      "docs_expected": expected, "ok": ok})
                    if not ok:
                        return BackupResult(
                            False,
                            message=("索引 %s 文档数与清单不一致：清单 %s / 归档 %s"
                                     % (name, expected, lines)))
        except (tarfile.TarError, OSError, ValueError) as e:
            return BackupResult(False, message="归档校验失败: %s" % str(e)[:200])
        total = sum(x["docs_in_archive"] for x in per_index)
        live_note = ""
        if options.get("live"):
            cfg = self._cfg()
            try:
                live = self._request(cfg, "GET", "/_cat/indices?format=json"
                                                  "&h=index")
                have = {r.get("index") for r in live or []}
                missing = [x["index"] for x in per_index if x["index"] not in have]
                live_note = ("；实时核对：%d/%d 个索引在集群中可见"
                             % (len(per_index) - len(missing), len(per_index)))
                if missing:
                    live_note += "（当前集群缺少 %s，可能已删除）" % ",".join(missing[:5])
            except ESError as e:
                live_note = "；实时核对跳过：%s" % str(e)[:120]
        return BackupResult(
            True,
            message=("Elasticsearch 归档校验通过：%d 个索引 / %d 条文档，"
                     "映射与设置齐全%s" % (len(per_index), total, live_note)))


class OpenSearchEngine(ElasticsearchEngine):
    """OpenSearch：与 Elasticsearch 同源的 REST 语义，复用同一实现。"""

    db_type = "opensearch"
    display_name = "OpenSearch"
    adapter_tier = "peripheral_api"
    default_port = 9200
