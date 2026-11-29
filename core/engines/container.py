# -*- coding: utf-8 -*-
"""容器化负载备份/恢复引擎（Docker 单机 / Kubernetes 集群）。

设计定位
--------
数据库引擎保护的是"库"，本引擎保护的是**容器化负载**：

* ``docker`` —— 以「容器」为保护对象：镜像（``docker save``）+ 容器运行时配置
  （``docker inspect``）+ 命名卷数据（``tar`` 宿主机卷目录）三者一起打成一份
  自包含产物；恢复时 ``docker load`` 回镜像、回灌卷数据、按备份时的运行时配置
  重建容器（端口/环境变量/挂载/网络/重启策略）。
* ``k8s`` —— 以「命名空间」为保护对象：命名空间内全部资源对象
  （``kubectl get all,cm,secret,ingress,pvc,sa,role,rolebinding,networkpolicy,hpa``）
  + 声明式命名空间定义 + PVC 数据（经挂载该 PVC 的 Pod 用 ``tar`` 导出）；
  恢复时清洗服务端注入字段后 ``kubectl apply`` 重建，并按需回灌 PVC 数据。

零安装 / 离线
-------------
目标主机上**不安装任何东西**：docker / kubectl 是容器宿主机与 K8s 管理节点
自带的客户端，平台只通过 SSH 通道执行它们（与数据库引擎同一套 SSH/Agent 通道）。
平台侧不落远端暂存产物（除非镜像 ``docker save`` 本身需要一份临时文件）。

执行通道
--------
脚本以本地文件 SFTP 上传到远端后 ``bash <file>`` 执行（避免多层引号嵌套，
命令构造全部在脚本里），产物通过 ``_ssh_exec_pipe_to_file`` 从 stdout
**流式直落平台磁盘**，内存恒定与产物大小无关。

诚实边界
--------
1. 增量：Docker/K8s 没有通用的块级增量通道，``incremental/differential``
   一律**如实回退为全量**并在消息中说明（不伪造增量）。
2. 一致性：卷数据是**文件级拷贝**。容器运行中拷贝可能拿到不一致快照，
   需强一致时请开 ``docker_stop_during_backup``（备份期间停容器，完成后拉起）。
3. 容器重建：还原的是常用运行时配置（镜像/命令/环境变量/端口/挂载/网络/
   重启策略/用户/工作目录），``devices`` / ``security_opt`` / ``sysctls`` /
   ``ulimits`` / ``cgroupns`` 等高级 HostConfig 项**不还原**，恢复结果里会
   列出 ``not_restored`` 供人工补齐。
4. K8s：PVC 数据依赖「有 Pod 正挂载该 PVC」才能导出；无 Pod 挂载的 PVC 会
   记入 ``k8s/skipped.txt`` 如实跳过（不用临时 Pod 拉取镜像，离线环境不可靠）。
   集群级对象（CRD、ClusterRole、StorageClass、PV 本体）不在命名空间备份范围。
5. 恢复目标：Docker 支持恢复到另一台宿主机（目标端需已存在该镜像或产物内含
   镜像）；K8s 支持恢复到另一命名空间/另一集群（目标集群需有同名 StorageClass）。

任务字段语义
------------
``host`` / ``port``   容器宿主机 / K8s 管理节点的 SSH 地址（可走纳管主机或 Agent）
``db_name``           Docker：容器名（逗号分隔多个）；K8s：命名空间（逗号分隔多个）
``extra_options``
    ``container_stage_dir``    远端暂存目录（默认 /tmp/aidbm_container_stage）
    ``container_timeout``      单次执行超时秒数（默认 7200）
    ``docker_save_image``      是否保存镜像（默认 true；false 只备份配置+卷）
    ``docker_stop_during_backup`` 备份期间停容器（默认 false）
    ``docker_volumes``         额外要备份的命名卷（逗号分隔，默认取容器挂载的全部命名卷）
    ``docker_include_bind``    是否一并备份 bind mount 的宿主机目录（默认 false）
    ``k8s_kubeconfig``         远端 kubeconfig 路径（默认用当前用户默认配置）
    ``k8s_context``            kubectl context（默认当前 context）
    ``k8s_pvc_data``           是否打包 PVC 数据（默认 true）
    ``k8s_pod_ready_timeout``  恢复后等待 Pod Ready 的秒数（默认 180）
"""
import json
import os
import re
import shlex
import subprocess
import time
import uuid

import config
import core.db as db
from core.engines.base import (
    BackupEngine, BackupType, BackupMode, BackupStatus, BackupResult,
)

# 容器名 / 命名空间名 / 卷名的常见合法字符集（同时用于防路径与命令注入）
_DOCKER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_K8S_NS_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

# 恢复时需要人工补齐的高级 HostConfig 项（如实告知，不静默丢弃）
_NOT_RESTORED_KEYS = (
    "Devices", "DeviceRequests", "SecurityOpt", "Sysctls", "Ulimits",
    "CgroupParent", "CgroupnsMode", "PidMode", "IpcMode", "UTSMode",
    "UsernsMode", "Runtime", "Annotations",
)


def _slug(name: str) -> str:
    """把对象名转成安全的文件名片段（保留可读性）。"""
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name or "")).strip("._-")
    return s or "object"


def _bool_opt(value, default=False) -> bool:
    if value in (None, ""):
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off")


class ContainerEngineBase(BackupEngine):
    """容器化负载引擎公共实现（Docker / K8s 共用通道、产物、校验逻辑）。"""

    required_clients = []
    object_kind = "container"     # container | namespace
    # 产物后缀：外层是**裸 tar**（内部成员各自已压缩），与物理备份流式通道一致
    artifact_ext = ".tar"

    # ------------------------------------------------------------------ #
    # 配置读取
    # ------------------------------------------------------------------ #
    def _opt(self, key: str, default=None):
        v = self._parse_task_extra().get(key)
        return default if v in (None, "") else v

    def _timeout(self) -> int:
        try:
            return int(self._opt("container_timeout") or 7200)
        except Exception:
            return 7200

    def _stage(self) -> str:
        """容器层/镜像暂存目录。

        容器层 tar 可能有 GB 级：不再默认 /tmp（tmpfs 会吃内存、noexec 会让
        解包出的二进制跑不起来），默认走任务暂存目录，用户仍可用
        ``container_stage_dir`` 显式指定。
        """
        explicit = str(self._opt("container_stage_dir") or "").strip()
        if explicit:
            base = explicit.rstrip("/")
        else:
            from core import remote_dump
            base = remote_dump.task_stage_dir(self.task or {}).rstrip("/")
        return "%s/%s_%s" % (base, self.db_type, self.task_id or 0)

    def _resolved_mode(self) -> str:
        """备份方式：容器负载只支持逻辑/文件级通道，物理模式如实拒绝。"""
        return "logical"

    # ------------------------------------------------------------------ #
    # 目标对象解析与校验
    # ------------------------------------------------------------------ #
    def _raw_targets(self) -> list:
        raw = ""
        if self.db_type == "docker":
            raw = self.task.get("db_name") or self._opt("docker_containers") or ""
        else:
            raw = self.task.get("db_name") or self._opt("k8s_namespaces") or ""
        out = []
        for item in re.split(r"[,;\s]+", str(raw)):
            t = item.strip()
            if t and t not in out:
                out.append(t)
        return out

    def _validate_name(self, name: str) -> str:
        """校验对象名；不合法直接抛 ValueError（永不把用户输入拼进 shell）。"""
        if not name:
            raise ValueError("%s 名称不能为空" % ("容器" if self.db_type == "docker" else "命名空间"))
        pat = _DOCKER_NAME_RE if self.db_type == "docker" else _K8S_NS_RE
        if not pat.match(name):
            raise ValueError(
                "非法的%s名称「%s」：只允许 %s"
                % ("容器" if self.db_type == "docker" else "命名空间", name,
                   "字母/数字/下划线/点/中划线" if self.db_type == "docker"
                   else "小写字母/数字/中划线，且首尾不能是中划线"))
        return name

    def _targets(self) -> list:
        raw = self._raw_targets()
        if not raw:
            raise ValueError(
                "未指定备份对象：%s 请在任务「%s」字段填写%s，多个用逗号分隔"
                % ("Docker" if self.db_type == "docker" else "Kubernetes",
                   "数据库 / 实例名",
                   "容器名（例如 nginx,redis-cache）" if self.db_type == "docker"
                   else "命名空间（例如 default,production）"))
        return [self._validate_name(x) for x in raw]

    # ------------------------------------------------------------------ #
    # 通道判定与执行
    # ------------------------------------------------------------------ #
    def _ssh_host(self):
        """解析执行通道；返回 None 表示在平台本机执行。"""
        from core import remote_dump
        try:
            host = remote_dump.resolve_ssh_host(self.task)
        except Exception:
            host = None
        if not host:
            return None
        from core.engines.base import _is_platform_self
        if _is_platform_self(host.get("host")):
            return None
        return host

    def _run_local_script(self, script_text: str, timeout: int = None,
                          out_path: str = None) -> dict:
        """本机执行脚本；out_path 不为空时 stdout 直接落盘（流式，不占内存）。"""
        timeout = timeout or self._timeout()
        fd, path = tempfile_mkstemp(suffix=".sh")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(script_text)
            env = self._env_with_tool_path()
            if out_path:
                parent = os.path.dirname(out_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(out_path, "wb") as of:
                    proc = subprocess.Popen(["bash", path], stdout=of,
                                            stderr=subprocess.PIPE, env=env)
                    try:
                        _, err = proc.communicate(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                        return {"returncode": 124, "stdout": "",
                                "stderr": "脚本执行超时（%ss）" % timeout}
                return {"returncode": proc.returncode,
                        "stdout": "",
                        "stderr": (err or b"").decode("utf-8", "replace")}
            proc = subprocess.Popen(["bash", path], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=env)
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
                return {"returncode": 124,
                        "stdout": (out or b"").decode("utf-8", "replace"),
                        "stderr": "脚本执行超时（%ss）" % timeout}
            return {"returncode": proc.returncode,
                    "stdout": (out or b"").decode("utf-8", "replace"),
                    "stderr": (err or b"").decode("utf-8", "replace")}
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _exec_script(self, ssh_host, script_text: str, out_path: str = None,
                     timeout: int = None, label: str = "", uploads: list = None) -> dict:
        """在远端（或本机）执行脚本。

        out_path 不为空 → stdout 流式落盘；否则捕获 stdout/stderr 文本。
        uploads：[(本地路径, 远端路径)]，执行前先 SFTP 上传（恢复时推送产物/清单用）。
        """
        timeout = timeout or self._timeout()
        if ssh_host is None:
            # 本机通道：uploads 的目标路径就是本机路径，拷贝一次即可
            for local, remote in (uploads or []):
                try:
                    if os.path.abspath(local) != os.path.abspath(remote):
                        os.makedirs(os.path.dirname(remote) or ".", exist_ok=True)
                        shutil_copy(local, remote)
                except Exception as e:  # noqa: BLE001
                    return {"returncode": -1, "stdout": "",
                            "stderr": "准备本机恢复输入失败: %s" % e}
            r = self._run_local_script(script_text, timeout=timeout, out_path=out_path)
            r.setdefault("cost", 0)
            return r

        from core import remote_dump
        from core.engines import file as file_engine
        stage = self._stage()
        remote_script = "%s/run_%s.sh" % (stage.rstrip("/"), uuid.uuid4().hex[:8])
        local_tmp = None
        client = None
        try:
            r0 = remote_dump.remote_exec_capture(
                ssh_host, "mkdir -p %s" % shlex.quote(stage), timeout=120)
            if r0.get("returncode") != 0:
                return {"returncode": r0.get("returncode") or -1, "stdout": "",
                        "stderr": "远端创建暂存目录失败: %s"
                                  % (r0.get("stderr") or r0.get("stdout") or "")[:300]}
            fd, local_tmp = tempfile_mkstemp(suffix=".sh")
            with open(local_tmp, "w", encoding="utf-8") as f:
                f.write(script_text)
            client = remote_dump._connect(ssh_host)
            sftp = client.open_sftp()
            try:
                # 恢复输入先上传（断点续传 + 原子改名，大产物友好）
                for local, remote in (uploads or []):
                    try:
                        sftp.close()
                    except Exception:
                        pass
                    remote_dump.sftp_put_resumable(
                        client, local, remote, ssh_host=ssh_host,
                        label=os.path.basename(remote))
                    sftp = client.open_sftp()
                sftp.put(local_tmp, remote_script)
                try:
                    sftp.chmod(remote_script, 0o700)
                except Exception:
                    pass
            finally:
                try:
                    sftp.close()
                except Exception:
                    pass
            cmd = remote_dump._wrap_login("bash %s" % shlex.quote(remote_script))
            if out_path:
                t0 = time.time()
                rr = file_engine._ssh_exec_pipe_to_file(
                    client, cmd, out_path, timeout=timeout, idle_timeout=0,
                    label=label or "容器备份", resume=False)
                rr["cost"] = round(time.time() - t0, 3)
                rr["stdout"] = ""
                return rr
            out, err, rc = file_engine._ssh_exec_pipe(client, cmd, timeout=timeout)
            return {"returncode": rc,
                    "stdout": out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or ""),
                    "stderr": err or ""}
        except Exception as e:  # noqa: BLE001 - 通道异常统一结构化返回
            return {"returncode": -1, "stdout": "", "stderr": "通道执行失败: %s" % e}
        finally:
            if client is not None:
                try:
                    remote_dump.remote_exec_capture(
                        ssh_host, "rm -f %s" % shlex.quote(remote_script), timeout=60)
                except Exception:
                    pass
                try:
                    client.close()
                except Exception:
                    pass
            if local_tmp:
                try:
                    os.unlink(local_tmp)
                except OSError:
                    pass

    # ------------------------------------------------------------------ #
    # 备份入口
    # ------------------------------------------------------------------ #
    def backup(self, backup_type: BackupType) -> BackupResult:
        if self.task.get("demo_only"):
            return self._simulate_backup(backup_type, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_backup(backup_type, "DEMO_MODE=on 强制仿真")

        try:
            targets = self._targets()
        except ValueError as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=str(e))

        note = ""
        if backup_type in (BackupType.INCREMENTAL, BackupType.DIFFERENTIAL):
            note = ("%s 没有通用块级增量通道，本次已按**全量**备份执行"
                    "（全量产物可直接用于恢复，语义不丢失）。"
                    % ("Docker" if self.db_type == "docker" else "Kubernetes"))

        t0 = time.time()
        try:
            if self.db_type == "docker":
                res = self._backup_docker(targets, backup_type, t0)
            else:
                res = self._backup_k8s(targets, backup_type, t0)
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="%s 备份异常: %s" % (self.display_name, e))
        if note and res.success:
            res.message = (note + " " + res.message).strip()
        return res

    # ------------------------------------------------------------------ #
    # 校验
    # ------------------------------------------------------------------ #
    def verify_record(self, record: dict, options: dict = None) -> BackupResult:
        """真实解包校验产物结构（MANIFEST + 成员 + 内容可解析）。"""
        options = options or {}
        base = super().verify_record(record, options)
        if not base.success:
            return base
        path = record.get("backup_path") or ""
        import tarfile
        mmap = {}
        try:
            with tarfile.open(path, "r:*") as tar:
                mmap = _member_map(tar.getnames())
                names = list(mmap.keys())
                manifest = None
                if "MANIFEST.json" in mmap:
                    fh = tar.extractfile(mmap["MANIFEST.json"])
                    if fh is not None:
                        manifest = json.loads(fh.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                verified=False,
                                message="产物解包失败（不是有效的容器备份包）: %s" % e)
        if not manifest:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                verified=False,
                                message="产物缺少 MANIFEST.json，无法确认备份完整性")
        kind = manifest.get("kind") or ""
        if kind not in ("docker", "k8s"):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                verified=False,
                                message="MANIFEST 类型异常: %r（应为 docker / k8s）" % kind)
        if self.db_type == "docker":
            images = [n for n in names if n.startswith("docker/images/") and n.endswith(".tar.gz")]
            vols = [n for n in names if n.startswith("docker/volumes/") and n.endswith(".tar.gz")]
            cfs = [n for n in names if n.startswith("docker/container_") and n.endswith(".json")]
            if not cfs:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    verified=False,
                                    message="产物缺少容器运行时配置（docker/container_*.json）")
            # 逐份 container json 必须可解析
            bad = []
            try:
                with tarfile.open(path, "r:*") as tar:
                    for n in cfs:
                        fh = tar.extractfile(mmap.get(n, n))
                        if fh is None:
                            bad.append(n)
                            continue
                        try:
                            json.loads(fh.read().decode("utf-8", "replace"))
                        except Exception:
                            bad.append(n)
            except Exception:
                pass
            if bad:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    verified=False,
                                    message="容器配置损坏: %s" % ", ".join(bad[:3]))
            msg = ("Docker 备份产物结构完整：%d 个容器配置 / %d 个镜像包 / %d 个卷数据"
                   "（MANIFEST %s，共 %d 个成员）"
                   % (len(cfs), len(images), len(vols),
                      manifest.get("manifest_version") or "-", len(names)))
        else:
            objs = [n for n in names if n.startswith("k8s/objects_") and n.endswith(".yaml")]
            pvcs = [n for n in names if n.startswith("k8s/pvc/") and n.endswith(".tar")]
            if not objs:
                return BackupResult(success=False, status=BackupStatus.FAILED,
                                    verified=False,
                                    message="产物缺少资源对象清单（k8s/objects_*.yaml）")
            msg = ("Kubernetes 备份产物结构完整：%d 个命名空间清单 / %d 份 PVC 数据"
                   "（MANIFEST %s，共 %d 个成员）"
                   % (len(objs), len(pvcs), manifest.get("manifest_version") or "-",
                      len(names)))
        return BackupResult(success=True, status=BackupStatus.SUCCESS, verified=True,
                            size_bytes=base.size_bytes, message=msg)

    # ------------------------------------------------------------------ #
    # 公共小工具
    # ------------------------------------------------------------------ #
    def _manifest_json(self, targets: list, extra: dict = None) -> str:
        """生成 MANIFEST.json 内容（值全部来自已校验的名称与固定枚举）。"""
        data = {
            "manifest_version": "aidbm-container-1",
            "kind": self.db_type,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "task_id": self.task_id,
            "task_name": self.task_name,
            "targets": targets,
            "tool": ("docker" if self.db_type == "docker" else "kubectl"),
        }
        if extra:
            data.update(extra)
        return json.dumps(data, ensure_ascii=False, indent=2)

    @staticmethod
    def _heredoc(tag: str, content: str) -> str:
        """把文本内容写成远端文件（用不可出现的分隔标签，避免内容被 shell 展开）。"""
        return "cat > \"$STAGE\"/%s <<'%s'\n%s\n%s\n" % (tag, tag, content, tag)

    def _ok_result(self, path: str, t0: float, label: str, summary: dict) -> BackupResult:
        size = os.path.getsize(path) if os.path.exists(path) else 0
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            backup_path=path, size_bytes=size,
            duration_sec=round(time.time() - t0, 3),
            checksum=db.sha256_file(path) if os.path.exists(path) else "",
            compress_algo="tar(成员已压缩)",
            simulated=False,
            message="%s 成功 | %s | %s" % (label, db.human_size(size),
                                           self._summary_text(summary)),
        )

    @staticmethod
    def _summary_text(summary: dict) -> str:
        parts = []
        if summary.get("containers"):
            parts.append("%d 个容器" % summary["containers"])
        if summary.get("namespaces"):
            parts.append("%d 个命名空间" % summary["namespaces"])
        if summary.get("images"):
            parts.append("%d 个镜像包" % summary["images"])
        if summary.get("volumes"):
            parts.append("%d 个卷" % summary["volumes"])
        if summary.get("pvcs"):
            parts.append("%d 份 PVC 数据" % summary["pvcs"])
        return " / ".join(parts) or "无统计"

    @staticmethod
    def _parse_summary(stderr_text: str) -> dict:
        """从脚本 stderr 的 AIDBM_SUMMARY 行提取统计。"""
        out = {}
        for line in (stderr_text or "").splitlines():
            line = line.strip()
            if not line.startswith("AIDBM_SUMMARY:"):
                continue
            try:
                out = json.loads(line[len("AIDBM_SUMMARY:"):].strip())
            except Exception:
                out = {}
        return out or {}

    def _fail_from(self, r: dict, label: str) -> BackupResult:
        err = (r.get("stderr") or r.get("stdout") or "").strip()
        if len(err) > 1500:
            err = err[-1500:]
        return BackupResult(
            success=False, status=BackupStatus.FAILED,
            message="%s 失败(rc=%s): %s" % (label, r.get("returncode"), err or "无输出"),
            stderr=err)


def tempfile_mkstemp(suffix: str = ""):
    """在平台临时目录创建文件并返回 (fd, path)。"""
    import tempfile
    return tempfile.mkstemp(prefix="aidbm_ct_", suffix=suffix)


def shutil_copy(src: str, dst: str) -> None:
    """本机通道的"上传"：拷贝文件到目标路径（若已存在则覆盖）。"""
    import shutil
    parent = os.path.dirname(dst)
    if parent:
        os.makedirs(parent, exist_ok=True)
    shutil.copyfile(src, dst)


def _member_map(names) -> dict:
    """tar 成员名归一：`tar -cf - .` 产出的成员带 `./` 前缀。

    返回 {归一化名: 真实成员名}，既用于结构判断，也用于 extractfile
    （extractfile 必须传真实成员名）。不归一会让 `docker/container_0.json`
    这类判断全部落空——产物看着"缺文件"，其实是前缀差异。
    """
    out = {}
    for n in names:
        key = n[2:] if n.startswith("./") else n
        out.setdefault(key, n)
    return out


def _parse_restored_status(stderr: str) -> list:
    """解析恢复脚本回的「AIDBM_RESTORED <name> status=<st>」，返回非 running 的项。

    `docker run -d` 返回 0 只代表容器对象建好了，容器可能立刻崩成
    restarting/exited（典型：Entrypoint 参数丢了）。不把这些状态透出来，
    用户会以为恢复成功，实际服务没起来。
    """
    bad = []
    for line in (stderr or "").splitlines():
        s = line.strip()
        if not s.startswith("AIDBM_RESTORED "):
            continue
        body = s[len("AIDBM_RESTORED "):]
        name, _sep, st = body.rpartition(" status=")
        st = (st or "").strip()
        if name and st and st != "running":
            bad.append((name.strip(), st))
    return bad


# ====================================================================== #
# Docker
# ====================================================================== #
class DockerEngine(ContainerEngineBase):
    """Docker 宿主机容器级备份/恢复（镜像 + 运行时配置 + 命名卷）。"""

    db_type = "docker"
    display_name = "Docker 容器"
    required_clients = ["docker"]
    object_kind = "container"

    # ------------------------------------------------------------------ #
    # 预检
    # ------------------------------------------------------------------ #
    def preflight(self) -> (bool, str):
        if self.backup_mode == BackupMode.PHYSICAL:
            return False, ("Docker 容器保护没有物理备份模式：请选择「逻辑备份」"
                           "（平台会导出镜像 + 容器配置 + 命名卷数据）。")
        try:
            targets = self._targets()
        except ValueError as e:
            return False, str(e)
        ssh = self._ssh_host()
        probe = self._probe(ssh, targets)
        if probe.get("error"):
            return False, probe["error"]
        missing = [c for c in targets if c not in probe.get("found", {})]
        if missing:
            return False, ("目标主机上找不到容器：%s。请确认容器名正确，"
                           "或用 `docker ps -a` 核对（当前主机：%s）"
                           % (", ".join(missing),
                              (ssh or {}).get("host_key", "平台本机")))
        return True, ("Docker 通道就绪：%d 个容器（%s），docker %s"
                      % (len(targets), ", ".join(targets),
                         probe.get("server_version") or "版本未知"))

    def _probe(self, ssh, targets: list) -> dict:
        """探测 docker 可用性与目标容器元数据（一次往返，错误如实返回）。"""
        lines = ["set -u", "echo 'AIDBM_PROBE_BEGIN'",
                 "echo \"AIDBM_SERVER $(docker version --format '{{.Server.Version}}' 2>&1 || echo NA)\""]
        for i, c in enumerate(targets):
            q = shlex.quote(c)
            lines.append("echo 'AIDBM_META_%d'" % i)
            lines.append("docker inspect %s 2>/dev/null || echo 'AIDBM_MISSING'" % q)
        lines.append("echo 'AIDBM_PROBE_END'")
        text = "\n".join(lines) + "\n"
        r = self._exec_script(ssh, text, timeout=120, label="docker 探测")
        out = r.get("stdout") or ""
        err = r.get("stderr") or ""
        if r.get("returncode") not in (0, None) and "AIDBM_PROBE_BEGIN" not in out:
            return {"error": "无法在目标主机执行 docker：%s"
                             % ((err or out).strip()[:400] or "无输出")}
        found, sections = {}, re.split(r"^AIDBM_META_(\d+)$", out, flags=re.M)
        # sections: [前导, idx, 内容, idx, 内容, ...]
        for i in range(1, len(sections) - 1, 2):
            try:
                idx = int(sections[i])
            except ValueError:
                continue
            body = (sections[i + 1] or "").split("AIDBM_PROBE_END")[0].strip()
            if idx >= len(targets) or not body or "AIDBM_MISSING" in body:
                continue
            start, end = body.find("["), body.rfind("]")
            if start < 0 or end <= start:
                continue
            try:
                data = json.loads(body[start:end + 1])
            except Exception:
                continue
            if isinstance(data, list) and data:
                found[targets[idx]] = data[0]
        server = ""
        m = re.search(r"^AIDBM_SERVER (.+)$", out, flags=re.M)
        if m:
            server = m.group(1).strip()
        if server in ("NA", ""):
            return {"error": "目标主机上没有可用的 docker 守护进程"
                             "（docker version 失败：%s）"
                             % ((err or out).strip()[:300] or "未知原因")}
        return {"found": found, "server_version": server}

    # ------------------------------------------------------------------ #
    # 备份
    # ------------------------------------------------------------------ #
    def _collect_volumes(self, meta: dict) -> list:
        """从容器 Mounts 收集命名卷（可选追加任务指定卷）。"""
        vols = []
        include_bind = _bool_opt(self._opt("docker_include_bind"), False)
        for m in (meta.get("Mounts") or []):
            tp = m.get("Type")
            if tp == "volume" and m.get("Name"):
                v = m["Name"]
                if _VOLUME_RE.match(v) and v not in vols:
                    vols.append(v)
        if include_bind:
            for m in (meta.get("Mounts") or []):
                if m.get("Type") == "bind" and str(m.get("Source") or "").startswith("/"):
                    v = "bind:%s" % m["Source"]
                    if v not in vols:
                        vols.append(v)
        extra = str(self._opt("docker_volumes") or "")
        for item in re.split(r"[,;\s]+", extra):
            t = item.strip()
            if t and _VOLUME_RE.match(t) and t not in vols:
                vols.append(t)
        return vols

    def _backup_docker(self, targets: list, backup_type: BackupType,
                       t0: float) -> BackupResult:
        ssh = self._ssh_host()
        probe = self._probe(ssh, targets)
        if probe.get("error"):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=probe["error"])
        found = probe.get("found") or {}
        missing = [c for c in targets if c not in found]
        if missing:
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="目标主机上找不到容器：%s（主机 %s）"
                        % (", ".join(missing),
                           (ssh or {}).get("host_key", "平台本机")))

        save_image = _bool_opt(self._opt("docker_save_image"), True)
        stop_first = _bool_opt(self._opt("docker_stop_during_backup"), False)
        volumes, volume_owner = [], {}
        for c in targets:
            for v in self._collect_volumes(found[c]):
                if v not in volumes:
                    volumes.append(v)
                    volume_owner[v] = c

        script = self._build_docker_backup_script(
            targets, found, volumes, save_image=save_image, stop_first=stop_first)

        out_path = self._new_dump_path(backup_type, self.artifact_ext)
        r = self._exec_script(ssh, script, out_path=out_path,
                              timeout=self._timeout(), label="Docker 容器备份")
        rc = r.get("returncode")
        if rc not in (0, None):
            _discard(out_path)
            res = self._fail_from(r, "Docker 容器备份")
            res.message += ("\n排查建议：①确认目标主机 docker 可用（docker ps）；"
                            "②镜像较大时确认 %s 所在分区空间充足"
                            "（docker save 需一份临时文件）；"
                            "③如需一致性快照请开启「备份期间停容器」。"
                            % self._stage())
            return res
        if not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
            _discard(out_path)
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="Docker 备份产物为空或过小（%s 字节）：%s"
                        % (os.path.getsize(out_path) if os.path.exists(out_path) else 0,
                           (r.get("stderr") or "")[-600:] or "脚本无输出"))
        summary = self._parse_summary(r.get("stderr") or "")
        if not summary:
            summary = {"containers": len(targets), "volumes": len(volumes),
                       "images": len(targets) if save_image else 0}
        res = self._ok_result(out_path, t0, "Docker 容器备份", summary)
        extra_notes = []
        if not stop_first:
            extra_notes.append("卷数据为运行中文件级拷贝（需强一致请开启「备份期间停容器」）")
        if not save_image:
            extra_notes.append("未保存镜像（恢复目标主机需已存在该镜像）")
        if extra_notes:
            res.message += " | " + "；".join(extra_notes)
        return res

    def _build_docker_backup_script(self, targets: list, found: dict,
                                    volumes: list, save_image: bool,
                                    stop_first: bool) -> str:
        """生成 Docker 备份脚本（远端 bash 执行，stdout = 裸 tar 流）。"""
        stage = self._stage()
        manifest = self._manifest_json(targets, {
            "docker_server_version_hint": "见 docker/inspect_version.txt",
            "options": {
                "save_image": bool(save_image),
                "stop_during_backup": bool(stop_first),
                "volumes": volumes,
            },
            "consistency": ("stopped" if stop_first else "online_copy"),
        })
        L = []
        L.append("#!/bin/bash")
        L.append("set -o pipefail")
        L.append("export LC_ALL=C")
        L.append("STAGE=%s" % shlex.quote(stage))
        L.append("rm -rf \"$STAGE\"; mkdir -p \"$STAGE/docker/images\" \"$STAGE/docker/volumes\" || "
                 "{ echo 'AIDBM_ERROR: 无法创建暂存目录' >&2; exit 91; }")
        L.append("_fail() { echo \"AIDBM_ERROR: $*\" >&2; exit 91; }")
        # 异常/正常退出都要把停掉的容器拉起来（volumes 数据已 tar 完后才退出）
        L.append("STOPPED=''")
        L.append("trap 'for _c in $STOPPED; do docker start \"$_c\" >/dev/null 2>&1 || true; done' EXIT")
        L.append(self._heredoc("MANIFEST.json", manifest))
        L.append("docker version --format '{{.Server.Version}}' > \"$STAGE/docker/server_version.txt\" "
                 "2>/dev/null || true")

        # 1) 容器运行时配置（打包时刻重新 inspect，确保与产物一致）
        for i, c in enumerate(targets):
            q = shlex.quote(c)
            L.append("docker inspect %s > \"$STAGE/docker/container_%d.json\" 2>/dev/null "
                     "|| _fail 'docker inspect %s 失败（容器可能已被删除）'" % (q, i, c))

        # 2) 镜像（docker save）
        if save_image:
            seen_images = set()
            for c in targets:
                img = ((found.get(c) or {}).get("Config") or {}).get("Image") or ""
                if not img or img in seen_images:
                    continue
                seen_images.add(img)
                L.append("docker inspect --format '{{.Config.Image}}' %s > \"$STAGE/docker/image_ref_%s.txt\" "
                         "2>/dev/null || true" % (shlex.quote(c), _slug(img)))
                L.append("docker save %s | gzip -1 > \"$STAGE/docker/images/%s.tar.gz\" "
                         "|| _fail 'docker save %s 失败（镜像层缺失或无磁盘空间）'"
                         % (shlex.quote(img), _slug(img), img))

        # 3) 停容器（可选，保证卷一致）
        if stop_first:
            for c in targets:
                L.append("docker stop %s >/dev/null 2>&1 || true; STOPPED=\"$STOPPED %s\""
                         % (shlex.quote(c), shlex.quote(c)))

        # 4) 卷数据
        for v in volumes:
            if v.startswith("bind:"):
                mp = v[len("bind:"):]
                fname = _slug(mp)
                L.append("[ -d %s ] || _fail 'bind 目录不存在: %s'" % (shlex.quote(mp), mp))
                L.append("tar -C %s -cf - . | gzip -1 > \"$STAGE/docker/volumes/bind_%s.tar.gz\" "
                         "|| _fail '打包 bind 目录 %s 失败'"
                         % (shlex.quote(mp), fname, mp))
                continue
            q = shlex.quote(v)
            L.append("_MP=$(docker volume inspect --format '{{.Mountpoint}}' %s 2>/dev/null) "
                     "|| _fail '卷 %s 不存在'" % (q, v))
            L.append("[ -d \"$_MP\" ] || _fail '卷 %s 的挂载点不存在: '$_MP" % v)
            L.append("tar -C \"$_MP\" -cf - . | gzip -1 > \"$STAGE/docker/volumes/%s.tar.gz\" "
                     "|| _fail '打包卷 %s 失败'" % (v, v))

        # 5) 统计 + 直出裸 tar（printf 格式串用 %s 接收 shell 变量，避免 Python % 冲突）
        L.append("{"
                 " _nimg=$(ls -1 \"$STAGE/docker/images\" 2>/dev/null | wc -l);"
                 " _nvol=$(ls -1 \"$STAGE/docker/volumes\" 2>/dev/null | wc -l);"
                 " printf 'AIDBM_SUMMARY: {\"containers\": %s, \"images\": %s, \"volumes\": %s}\\n' "
                 "'" + str(len(targets)) + "' \"$_nimg\" \"$_nvol\" >&2; }")
        # 显式列顶层成员：`tar -cf - .` 会给每个成员加 `./` 前缀，产物成员名
        # 变成 ./docker/container_0.json，所有按标准名消费的地方（校验、恢复
        # 规划、外部脚本）都得额外归一，徒增出错面。
        L.append("cd \"$STAGE\" && tar -cf - MANIFEST.json docker ")
        L.append("RC=$?")
        L.append("rm -rf \"$STAGE\"")
        L.append("exit $RC")
        return "\n".join(L) + "\n"

    # ------------------------------------------------------------------ #
    # 恢复
    # ------------------------------------------------------------------ #
    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        if self.task.get("demo_only"):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="备份产物不存在: %s" % backup_path)
        t0 = time.time()
        try:
            bundle = _read_docker_bundle(backup_path)
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="读取 Docker 备份产物失败: %s" % e)

        opts = kwargs.get("restore_options") or {}
        if not opts:
            # scheduler 把白名单参数平铺进 kwargs
            opts = {k: kwargs.get(k) for k in
                    ("target_container", "container_name", "overwrite",
                     "target_namespace") if kwargs.get(k) not in (None, "")}
        target_host_info = kwargs.get("target_host_info")
        ssh = self._ssh_host()
        if target_host_info:
            ssh = dict(target_host_info)
            ssh["password"] = db.decrypt_secret(ssh.get("password") or "")
            if not ssh.get("host_key"):
                ssh["host_key"] = "%s@%s:%s" % (
                    ssh.get("username") or "root",
                    ssh.get("hostname") or ssh.get("host") or "",
                    ssh.get("port") or 22)

        overwrite = _bool_opt(opts.get("overwrite"), False)
        want_name = (opts.get("target_container") or opts.get("container_name")
                     or kwargs.get("target_db") or "").strip()
        containers = bundle.get("containers") or []
        if not containers:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="产物内没有容器配置，无法重建容器")

        plan = []
        for item in containers:
            orig = item.get("name") or ""
            new_name = want_name if (want_name and len(containers) == 1) else (
                "%s_restore_%s" % (orig, time.strftime("%m%d%H%M"))
                if not want_name else "%s_%s" % (want_name, _slug(orig)))
            if not _DOCKER_NAME_RE.match(new_name):
                return BackupResult(
                    success=False, status=BackupStatus.FAILED,
                    message="目标容器名「%s」非法（只允许字母/数字/下划线/点/中划线）"
                            % new_name)
            plan.append({"orig": orig, "new": new_name, "json": item.get("json") or {}})

        remote_tar = "%s/payload_%s.tar" % (self._stage(), uuid.uuid4().hex[:8])
        try:
            script = self._build_docker_restore_script(
                remote_tar, plan, overwrite=overwrite,
                include_images=bool(bundle.get("images")),
                bind_map=bundle.get("bind_map") or {})
        except ValueError as e:
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message=str(e))
        r = self._exec_script(ssh, script, timeout=self._timeout(),
                              label="Docker 容器恢复",
                              uploads=[(backup_path, remote_tar)])
        if r.get("returncode") not in (0, None):
            res = self._fail_from(r, "Docker 容器恢复")
            res.message += ("\n排查建议：①目标主机 docker 可用；②若提示同名容器已存在，"
                            "可设置恢复参数 overwrite=true（会删除同名容器后重建）；"
                            "③历史容器的高级配置（devices/sysctls 等）需人工补齐。")
            return res
        not_restored = []
        for p in plan:
            hc = (p["json"].get("HostConfig") or {})
            for k in _NOT_RESTORED_KEYS:
                v = hc.get(k)
                if v not in (None, "", [], {}, 0, False):
                    not_restored.append(k)
        msg = ("Docker 容器恢复成功：%s | 目标主机 %s"
               % ("、".join("%s→%s" % (p["orig"], p["new"]) for p in plan),
                  (ssh or {}).get("host_key", "平台本机")))
        if not_restored:
            msg += ("；未还原的高级配置项（需人工补齐）：%s"
                    % ", ".join(sorted(set(not_restored))))
        bad_status = _parse_restored_status(r.get("stderr") or "")
        if bad_status:
            msg += ("；⚠ 以下容器重建后未处于 running 状态（%s），"
                    "数据与配置已还原但服务未起来，请用 docker logs 复核"
                    % ", ".join("%s=%s" % (n, st) for n, st in bad_status))
        return BackupResult(success=True, status=BackupStatus.SUCCESS,
                            duration_sec=round(time.time() - t0, 3),
                            target_name=",".join(p["new"] for p in plan),
                            message=msg)

    def _build_docker_restore_script(self, remote_tar: str, plan: list,
                                     overwrite: bool, include_images: bool,
                                     bind_map: dict = None) -> str:
        stage = self._stage()
        work = "%s/restore_%s" % (stage, uuid.uuid4().hex[:8])
        bind_map = bind_map or {}
        L = ["#!/bin/bash", "set -e -o pipefail", "export LC_ALL=C"]
        L.append("WORK=%s" % shlex.quote(work))
        L.append("TARBALL=%s" % shlex.quote(remote_tar))
        L.append("OVERWRITE=%s" % ("1" if overwrite else "0"))
        L.append("_fail() { echo \"AIDBM_ERROR: $*\" >&2; exit 91; }")
        L.append("rm -rf \"$WORK\"; mkdir -p \"$WORK\"")
        L.append("tar -C \"$WORK\" -xf \"$TARBALL\" || _fail '解包备份产物失败'")
        L.append("[ -f \"$WORK/MANIFEST.json\" ] || _fail '备份产物缺少 MANIFEST.json'")
        if include_images:
            L.append("for _f in \"$WORK\"/docker/images/*.tar.gz; do")
            L.append("  [ -e \"$_f\" ] || continue")
            L.append("  gzip -dc \"$_f\" | docker load >/dev/null || _fail \"docker load 失败: $_f\"")
            L.append("done")
        L.append("for _f in \"$WORK\"/docker/volumes/*.tar.gz; do")
        L.append("  [ -e \"$_f\" ] || continue")
        L.append("  _b=$(basename \"$_f\" .tar.gz)")
        if bind_map:
            L.append("  case \"$_b\" in")
            for fname, path in sorted(bind_map.items()):
                base = fname[:-len(".tar.gz")] if fname.endswith(".tar.gz") else fname
                L.append("    %s) _mp=%s ;;" % (shlex.quote(base), shlex.quote(path)))
            L.append("    *) _mp=$(docker volume inspect --format '{{.Mountpoint}}' \"$_b\" 2>/dev/null) "
                     "|| { docker volume create \"$_b\" >/dev/null || _fail \"创建卷 $_b 失败\"; "
                     "_mp=$(docker volume inspect --format '{{.Mountpoint}}' \"$_b\"); } ;;")
            L.append("  esac")
        else:
            L.append("  _mp=$(docker volume inspect --format '{{.Mountpoint}}' \"$_b\" 2>/dev/null) "
                     "|| { docker volume create \"$_b\" >/dev/null || _fail \"创建卷 $_b 失败\"; "
                     "_mp=$(docker volume inspect --format '{{.Mountpoint}}' \"$_b\"); }")
        L.append("  [ -n \"$_mp\" ] || _fail \"无法确定卷 $_b 的挂载点\"")
        L.append("  mkdir -p \"$_mp\" || _fail \"无法创建卷目录: $_mp\"")
        L.append("  if [ \"$OVERWRITE\" = \"1\" ]; then "
                 "find \"$_mp\" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true; fi")
        L.append("  tar -C \"$_mp\" -xzf \"$_f\" || _fail \"恢复卷 $_b 数据失败\"")
        L.append("done")
        for p in plan:
            name = p["new"]
            q = shlex.quote(name)
            L.append("if docker inspect %s >/dev/null 2>&1; then" % q)
            L.append("  if [ \"$OVERWRITE\" = \"1\" ]; then docker rm -f %s >/dev/null || _fail '删除同名容器失败'; "
                     "else _fail '同名容器已存在：%s（如需替换请设置恢复参数 overwrite=true）'; fi" % (q, name))
            L.append("fi")
            run_cmd = self._docker_run_command(p["json"], name)
            L.append(run_cmd + " || _fail '容器重建失败: %s'" % name)
            L.append("_st=$(docker inspect --format '{{.State.Status}}' %s 2>/dev/null || echo unknown)" % q)
            L.append("echo \"AIDBM_RESTORED %s status=$_st\" >&2" % name)
        L.append("rm -rf \"$WORK\" \"$TARBALL\"")
        L.append("echo 'AIDBM_RESTORE_DONE' >&2")
        return "\n".join(L) + "\n"

    def _docker_run_command(self, cj: dict, name: str) -> str:
        """从 docker inspect JSON 生成等价 docker run 命令（只还原常用配置）。"""
        cfg = cj.get("Config") or {}
        hc = cj.get("HostConfig") or {}
        a = ["docker", "run", "-d", "--name", name]

        image = cfg.get("Image") or ""
        if not image:
            raise ValueError("容器 %s 的备份里没有镜像名，无法重建" % name)
        hostname = (cfg.get("Hostname") or "").strip()
        if hostname and not re.match(r"^[0-9a-f]{12}$", hostname):
            a += ["--hostname", hostname]
        if cfg.get("User"):
            a += ["-u", str(cfg["User"])]
        if cfg.get("WorkingDir"):
            a += ["-w", str(cfg["WorkingDir"])]
        for k, v in (cfg.get("Labels") or {}).items():
            a += ["--label", "%s=%s" % (k, v)]
        for e in (cfg.get("Env") or []):
            a += ["-e", str(e)]
        # 挂载统一走 Mounts（HostConfig.Binds 与 Mounts 内容重叠，重复传会让 docker run 报错）
        net = str(hc.get("NetworkMode") or "")
        if net and net not in ("default", "bridge"):
            a += ["--network", net]
        ports = hc.get("PortBindings") or {}
        for cport, binds in ports.items():
            if not binds:
                a += ["--expose", str(cport)]
                continue
            for b in binds:
                hp = b.get("HostPort") or ""
                if hp:
                    ip = b.get("HostIp") or ""
                    a += ["-p", ("%s:%s:%s" % (ip, hp, cport)) if ip and ip not in ("0.0.0.0", "::")
                          else ("%s:%s" % (hp, cport))]
        rp = (hc.get("RestartPolicy") or {})
        rname = rp.get("Name") or ""
        if rname and rname != "no":
            val = rname
            if rname == "on-failure" and rp.get("MaximumRetryCount"):
                val = "on-failure:%d" % int(rp["MaximumRetryCount"])
            a += ["--restart", val]
        for m in (cj.get("Mounts") or []):
            dest = m.get("Destination") or ""
            if not dest:
                continue
            ro = "" if m.get("RW") else ":ro"
            if m.get("Type") == "volume" and m.get("Name"):
                a += ["-v", "%s:%s%s" % (m["Name"], dest, ro)]
            elif m.get("Type") == "bind" and m.get("Source"):
                a += ["-v", "%s:%s%s" % (m["Source"], dest, ro)]
            elif m.get("Type") == "tmpfs":
                a += ["--tmpfs", dest]
        if hc.get("Privileged"):
            a.append("--privileged")
        # docker CLI 的 --entrypoint 只能接一个可执行文件，Entrypoint 列表的
        # 其余元素必须当命令参数传：`--entrypoint webproc img --config x -- dnsmasq`
        # 否则 webproc 收不到参数，重建后容器起不来（restarting / Too few arguments）。
        ep = cfg.get("Entrypoint")
        args = []
        if isinstance(ep, list) and ep:
            a += ["--entrypoint", str(ep[0])]
            args = [str(x) for x in ep[1:]]
        a.append(image)
        cmd = cfg.get("Cmd")
        if isinstance(cmd, list):
            args += [str(x) for x in cmd]
        a += args
        return " ".join(shlex.quote(str(x)) for x in a)

    # ------------------------------------------------------------------ #
    # 对象枚举
    # ------------------------------------------------------------------ #
    def list_databases(self) -> list:
        """列出宿主机上的容器（供前端"选择备份对象"）。"""
        ssh = self._ssh_host()
        r = self._exec_script(
            ssh, "set -u\ndocker ps -a --format '{{.Names}}\\t{{.Image}}\\t{{.Status}}'\n",
            timeout=120, label="docker 容器列表")
        out = r.get("stdout") or ""
        names = []
        for line in out.splitlines():
            line = line.strip()
            if not line or "\t" not in line:
                continue
            n = line.split("\t")[0].strip()
            if n and _DOCKER_NAME_RE.match(n) and n not in names:
                names.append(n)
        return names


def _discard(path: str) -> None:
    """删除失败/无效产物（不留在备份目录里被误认为可用备份）。"""
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def _read_docker_bundle(backup_path: str) -> dict:
    """读取产物内的 MANIFEST 与各容器配置（恢复前规划用）。"""
    import tarfile
    containers, images, manifest = [], 0, {}
    with tarfile.open(backup_path, "r:*") as tar:
        # 兼容历史产物（成员带 `./` 前缀）：判断用归一化名，读取用真实成员名
        mmap = _member_map(tar.getnames())
        names = list(mmap.keys())
        images = len([n for n in names
                      if n.startswith("docker/images/") and n.endswith(".tar.gz")])
        if "MANIFEST.json" in mmap:
            fh = tar.extractfile(mmap["MANIFEST.json"])
            if fh is not None:
                try:
                    manifest = json.loads(fh.read().decode("utf-8", "replace"))
                except Exception:
                    manifest = {}
        cfiles = sorted(n for n in names
                        if n.startswith("docker/container_") and n.endswith(".json"))
        for n in cfiles:
            fh = tar.extractfile(mmap.get(n, n))
            if fh is None:
                continue
            data = json.loads(fh.read().decode("utf-8", "replace"))
            if isinstance(data, list):
                data = data[0] if data else {}
            containers.append({"name": (data.get("Name") or "").lstrip("/"),
                               "json": data})
    # bind 目录映射：备份时文件名 = bind_<slug>，恢复时必须还原到原宿主机路径
    bind_map = {}
    for v in ((manifest.get("options") or {}).get("volumes") or []):
        if isinstance(v, str) and v.startswith("bind:"):
            bind_map["bind_" + _slug(v[len("bind:"):]) + ".tar.gz"] = v[len("bind:"):]
    return {"containers": containers, "images": images,
            "manifest": manifest, "bind_map": bind_map}


# ====================================================================== #
# Kubernetes
# ====================================================================== #
# 备份的资源类型集合。
# 刻意**不用 `all`**：all 含 Pod / ReplicaSet 这类由控制器派生的对象，把它们
# 一起备份再 apply 回去会出现"孤立 Pod + 控制器又建一份"的重复负载。
_K8S_RESOURCES = ("deploy,sts,ds,job,cronjob,svc,cm,secret,ingress,pvc,"
                  "sa,role,rolebinding,networkpolicy,hpa,limitrange,resourcequota")

# 恢复时的 apply 顺序（先声明后工作负载）
_K8S_APPLY_ORDER = (
    ("00_namespace", ("Namespace",)),
    ("10_pvc", ("PersistentVolumeClaim",)),
    ("20_config", ("ConfigMap", "Secret", "ServiceAccount", "LimitRange", "ResourceQuota")),
    ("30_rbac", ("Role", "RoleBinding")),
    ("40_service", ("Service",)),
    ("50_workload", ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet",
                     "ReplicationController", "Job", "CronJob", "Pod")),
    ("60_ingress", ("Ingress",)),
    ("70_other", ("NetworkPolicy", "HorizontalPodAutoscaler")),
)


class KubernetesEngine(ContainerEngineBase):
    """Kubernetes 命名空间级备份/恢复（资源对象 + PVC 数据）。"""

    db_type = "k8s"
    display_name = "Kubernetes"
    required_clients = ["kubectl"]
    object_kind = "namespace"

    # ------------------------------------------------------------------ #
    # kubectl 前缀
    # ------------------------------------------------------------------ #
    def _kubectl(self) -> str:
        parts = ["kubectl"]
        kc = str(self._opt("k8s_kubeconfig") or "").strip()
        if kc:
            parts += ["--kubeconfig", shlex.quote(kc)]
        ctx = str(self._opt("k8s_context") or "").strip()
        if ctx:
            parts += ["--context", shlex.quote(ctx)]
        return " ".join(parts)

    def preflight(self) -> (bool, str):
        if self.backup_mode == BackupMode.PHYSICAL:
            return False, ("Kubernetes 保护没有物理备份模式：请选择「逻辑备份」"
                           "（平台导出资源对象 + PVC 数据）。")
        try:
            targets = self._targets()
        except ValueError as e:
            return False, str(e)
        ssh = self._ssh_host()
        k = self._kubectl()
        probe = ("set -u\n"
                 "%s version --client=true --output=yaml 2>&1 | head -5\n"
                 "echo '---NS---'\n"
                 "%s get ns -o jsonpath='{range .items[*]}{.metadata.name}{\"\\n\"}{end}' 2>&1\n"
                 % (k, k))
        r = self._exec_script(ssh, probe, timeout=120, label="kubectl 探测")
        out = r.get("stdout") or ""
        err = r.get("stderr") or ""
        if "---NS---" not in out:
            return False, ("无法在目标主机执行 kubectl：%s"
                           % ((err or out).strip()[:400] or "无输出"))
        ns_block = out.split("---NS---", 1)[1]
        if "the server could not find the requested resource" in ns_block \
                or "Unable to connect" in ns_block or "connection refused" in ns_block.lower():
            return False, ("kubectl 已安装但连不上集群：%s（请检查 "
                           "k8s_kubeconfig / k8s_context 或管理节点上的 kubeconfig）"
                           % ns_block.strip()[:300])
        existing = [x.strip() for x in ns_block.splitlines() if x.strip()]
        missing = [n for n in targets if n not in existing]
        if missing:
            return False, ("集群中找不到命名空间：%s（可用命名空间：%s）"
                           % (", ".join(missing), ", ".join(existing[:20]) or "无"))
        return True, ("Kubernetes 通道就绪：%d 个命名空间（%s），PVC 数据%s"
                      % (len(targets), ", ".join(targets),
                         "将一并打包" if _bool_opt(self._opt("k8s_pvc_data"), True)
                         else "不打包"))

    # ------------------------------------------------------------------ #
    # 备份
    # ------------------------------------------------------------------ #
    def _backup_k8s(self, targets: list, backup_type: BackupType,
                    t0: float) -> BackupResult:
        ssh = self._ssh_host()
        script = self._build_k8s_backup_script(targets)
        out_path = self._new_dump_path(backup_type, self.artifact_ext)
        r = self._exec_script(ssh, script, out_path=out_path,
                              timeout=self._timeout(), label="Kubernetes 备份")
        if r.get("returncode") not in (0, None):
            _discard(out_path)
            res = self._fail_from(r, "Kubernetes 备份")
            res.message += ("\n排查建议：①管理节点 kubectl 可连集群（kubectl get ns）；"
                            "②命名空间拼写正确；③如 PVC 数据导出失败请看 k8s/skipped.txt "
                            "记录（需要有 Pod 正挂载该 PVC）。")
            return res
        if not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
            _discard(out_path)
            return BackupResult(
                success=False, status=BackupStatus.FAILED,
                message="Kubernetes 备份产物为空或过小：%s"
                        % ((r.get("stderr") or "")[-600:] or "脚本无输出"))
        summary = self._parse_summary(r.get("stderr") or "")
        if not summary:
            summary = {"namespaces": len(targets)}
        res = self._ok_result(out_path, t0, "Kubernetes 备份", summary)
        skipped = [x for x in (r.get("stderr") or "").splitlines()
                   if x.strip().startswith("AIDBM_SKIP_PVC")]
        if skipped:
            res.message += (" | %d 个 PVC 未打包数据（详见产物 k8s/skipped.txt）：%s"
                            % (len(skipped), "; ".join(x.strip()[:60] for x in skipped[:3])))
        return res

    def _build_k8s_backup_script(self, targets: list) -> str:
        stage = self._stage()
        k = self._kubectl()
        pvc_data = _bool_opt(self._opt("k8s_pvc_data"), True)
        exclude = str(self._opt("k8s_exclude_kinds") or "")
        res = _K8S_RESOURCES
        if exclude:
            drop = {x.strip().lower() for x in re.split(r"[,;\s]+", exclude) if x.strip()}
            res = ",".join(x for x in res.split(",") if x.lower() not in drop) or "all"
        manifest = self._manifest_json(targets, {
            "kubectl": k,
            "resources": res,
            "pvc_data": bool(pvc_data),
        })
        L = ["#!/bin/bash", "set -o pipefail", "export LC_ALL=C"]
        L.append("STAGE=%s" % shlex.quote(stage))
        L.append("K=%s" % shlex.quote(k))
        L.append("rm -rf \"$STAGE\"; mkdir -p \"$STAGE/k8s/pvc\" \"$STAGE/k8s/meta\" || "
                 "{ echo 'AIDBM_ERROR: 无法创建暂存目录' >&2; exit 91; }")
        L.append("_fail() { echo \"AIDBM_ERROR: $*\" >&2; exit 91; }")
        L.append(self._heredoc("MANIFEST.json", manifest))
        L.append("$K version --client=true > \"$STAGE/k8s/meta/kubectl.txt\" 2>&1 || true")
        L.append("$K config current-context > \"$STAGE/k8s/meta/context.txt\" 2>&1 || true")
        L.append("$K version > \"$STAGE/k8s/meta/cluster.txt\" 2>&1 || true")
        L.append("_npvc=0")
        for ns in targets:
            q = shlex.quote(ns)
            L.append("$K get ns %s -o yaml > \"$STAGE/k8s/ns_%s.yaml\" 2>/dev/null "
                     "|| _fail '读取命名空间 %s 失败'" % (q, ns, ns))
            L.append("$K -n %s get %s -o yaml > \"$STAGE/k8s/objects_%s.yaml\" 2>/dev/null "
                     "|| _fail '导出命名空间 %s 的资源对象失败'"
                     % (q, shlex.quote(res), ns, ns))
            if not pvc_data:
                continue
            # 收集「PVC → 挂载它的 Pod / volume 名 / mountPath」
            L.append("_PVCS=$($K -n %s get pvc -o jsonpath='{range .items[*]}{.metadata.name}{\"\\n\"}{end}' 2>/dev/null || true)" % q)
            L.append("_PODS=$($K -n %s get pods -o jsonpath='{range .items[*]}{.metadata.name}{\"|\"}{range .spec.volumes[*]}{.name}{\"=\"}{.persistentVolumeClaim.claimName}{\",\"}{end}{\"\\n\"}{end}' 2>/dev/null || true)" % q)
            L.append("for _pvc in $_PVCS; do")
            L.append("  _pod=$(printf '%s\\n' \"$_PODS\" | awk -F'|' -v p=\"$_pvc\" "
                     "'{n=split($2,a,\",\"); for(i=1;i<=n;i++){split(a[i],kv,\"=\"); "
                     "if(kv[2]==p){print $1; exit}}}')")
            L.append("  if [ -z \"$_pod\" ]; then "
                     "echo \"AIDBM_SKIP_PVC %s/$_pvc no-pod-mounted\" >&2; continue; fi" % ns)
            L.append("  _vn=$(printf '%s\\n' \"$_PODS\" | awk -F'|' -v p=\"$_pvc\" "
                     "'{n=split($2,a,\",\"); for(i=1;i<=n;i++){split(a[i],kv,\"=\"); "
                     "if(kv[2]==p){print kv[1]; exit}}}')")
            L.append("  _mounts=$($K -n %s get pod \"$_pod\" -o jsonpath='{range .spec.containers[*]}{range .volumeMounts[*]}{.name}{\"|\"}{.mountPath}{\"\\n\"}{end}{end}' 2>/dev/null || true)" % q)
            L.append("  _mp=$(printf '%s\\n' \"$_mounts\" | awk -F'|' -v v=\"$_vn\" '$1==v{print $2; exit}')")
            L.append("  if [ -z \"$_mp\" ]; then "
                     "echo \"AIDBM_SKIP_PVC %s/$_pvc no-mount-path\" >&2; continue; fi" % ns)
            L.append("  if $K -n %s exec \"$_pod\" -- tar -cf - -C \"$_mp\" . "
                     "> \"$STAGE/k8s/pvc/%s__${_pvc}.tar\" 2>/dev/null; then "
                     "_npvc=$((_npvc+1)); else rm -f \"$STAGE/k8s/pvc/%s__${_pvc}.tar\"; "
                     "echo \"AIDBM_SKIP_PVC %s/$_pvc tar-failed\" >&2; fi"
                     % (q, ns, ns, ns))
            L.append("done")
        L.append("{ _nimg=0; printf 'AIDBM_SUMMARY: {\"namespaces\": %d, \"pvcs\": %%d, \"images\": 0}\\n' "
                 "\"$_npvc\" >&2; }" % len(targets))
        L.append("cd \"$STAGE\" && tar -cf - MANIFEST.json k8s ")
        L.append("RC=$?")
        L.append("rm -rf \"$STAGE\"")
        L.append("exit $RC")
        return "\n".join(L) + "\n"

    # ------------------------------------------------------------------ #
    # 恢复
    # ------------------------------------------------------------------ #
    def restore(self, backup_path: str, **kwargs) -> BackupResult:
        if self.task.get("demo_only"):
            return self._simulate_restore(backup_path, "任务标记为演示(demo_only)")
        if config.DEMO_MODE == "on":
            return self._simulate_restore(backup_path, "DEMO_MODE=on 强制仿真")
        if not backup_path or not os.path.exists(backup_path):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="备份产物不存在: %s" % backup_path)
        opts = kwargs.get("restore_options") or {}
        if not opts:
            opts = {k: kwargs.get(k) for k in
                    ("target_namespace", "overwrite", "pvc_data") 
                    if kwargs.get(k) not in (None, "")}
        target_ns = str(opts.get("target_namespace") or kwargs.get("target_db") or "").strip()
        if target_ns and not _K8S_NS_RE.match(target_ns):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="目标命名空间「%s」非法（小写字母/数字/中划线）"
                                        % target_ns)
        t0 = time.time()
        ssh = self._ssh_host()
        if kwargs.get("target_host_info"):
            ssh = dict(kwargs["target_host_info"])
            ssh["password"] = db.decrypt_secret(ssh.get("password") or "")
            if not ssh.get("host_key"):
                ssh["host_key"] = "%s@%s:%s" % (
                    ssh.get("username") or "root",
                    ssh.get("hostname") or ssh.get("host") or "",
                    ssh.get("port") or 22)
        try:
            bundle = _build_k8s_restore_bundle(
                backup_path, target_ns=target_ns,
                with_pvc=_bool_opt(opts.get("pvc_data"), True))
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="准备 Kubernetes 恢复清单失败: %s" % e)
        if not bundle.get("files"):
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="产物内没有可恢复的资源清单（k8s/objects_*.yaml）")

        remote_tar = "%s/payload_%s.tar" % (self._stage(), uuid.uuid4().hex[:8])
        remote_bundle = "%s/bundle_%s.tar" % (self._stage(), uuid.uuid4().hex[:8])
        bundle_tar = None
        try:
            bundle_tar = _pack_k8s_bundle(bundle, target_ns)
            script = self._build_k8s_restore_script(
                remote_tar, remote_bundle, target_ns=target_ns)
            r = self._exec_script(ssh, script, timeout=self._timeout(),
                                  label="Kubernetes 恢复",
                                  uploads=[(backup_path, remote_tar),
                                           (bundle_tar, remote_bundle)])
        except Exception as e:  # noqa: BLE001
            return BackupResult(success=False, status=BackupStatus.FAILED,
                                message="Kubernetes 恢复执行异常: %s" % e)
        finally:
            if bundle_tar:
                try:
                    os.unlink(bundle_tar)
                except OSError:
                    pass
        if r.get("returncode") not in (0, None):
            res = self._fail_from(r, "Kubernetes 恢复")
            res.message += ("\n排查建议：①目标集群 kubectl 可连；②目标命名空间不存在时平台会自动创建；"
                            "③PVC 需要目标集群存在同名 StorageClass 才能绑定。")
            return res
        return BackupResult(
            success=True, status=BackupStatus.SUCCESS,
            duration_sec=round(time.time() - t0, 3),
            target_name=target_ns or "原命名空间",
            message=("Kubernetes 恢复成功：%d 份清单已 apply（命名空间 %s），"
                     "%d 份 PVC 数据已回灌%s"
                     % (len(bundle.get("files") or []),
                        target_ns or "（原命名空间）",
                        bundle.get("pvc_count") or 0,
                        "；Pod 就绪等待超时属常见情况，请用 kubectl get pods 复核"
                        if bundle.get("pvc_count") else "")))

    def _build_k8s_restore_script(self, remote_tar: str, remote_bundle: str,
                                  target_ns: str) -> str:
        stage = self._stage()
        work = "%s/restore_%s" % (stage, uuid.uuid4().hex[:8])
        k = self._kubectl()
        wait_s = int(self._opt("k8s_pod_ready_timeout") or 180)
        L = ["#!/bin/bash", "set -o pipefail", "export LC_ALL=C"]
        L.append("WORK=%s" % shlex.quote(work))
        L.append("TARBALL=%s" % shlex.quote(remote_tar))
        L.append("BUNDLE=%s" % shlex.quote(remote_bundle))
        L.append("K=%s" % shlex.quote(k))
        L.append("TNS=%s" % shlex.quote(target_ns or ""))
        L.append("_fail() { echo \"AIDBM_ERROR: $*\" >&2; exit 91; }")
        L.append("rm -rf \"$WORK\"; mkdir -p \"$WORK/payload\" \"$WORK/bundle\"")
        L.append("tar -C \"$WORK/payload\" -xf \"$TARBALL\" || _fail '解包备份产物失败'")
        L.append("tar -C \"$WORK/bundle\" -xf \"$BUNDLE\" || _fail '解包恢复清单失败'")
        L.append("_NS=\"$TNS\"")
        L.append("if [ -z \"$_NS\" ]; then "
                 "_NS=$(ls -1 \"$WORK/bundle\" | sed -n 's/^ns__\\(.*\\)\\.yaml$/\\1/p' | head -1); fi")
        L.append("[ -n \"$_NS\" ] || _fail '无法确定目标命名空间'")
        L.append("if ! $K get ns \"$_NS\" >/dev/null 2>&1; then "
                 "$K create ns \"$_NS\" >/dev/null || _fail \"创建命名空间 $_NS 失败\"; fi")
        L.append("for _f in \"$WORK/bundle\"/*.yaml; do")
        L.append("  [ -e \"$_f\" ] || continue")
        L.append("  $K apply -f \"$_f\" || _fail \"apply 失败: $(basename \"$_f\")\"")
        L.append("done")
        # PVC 数据回灌：等 Pod 起来后再 exec tar -x
        L.append("for _f in \"$WORK/payload\"/k8s/pvc/*.tar; do")
        L.append("  [ -e \"$_f\" ] || continue")
        L.append("  _b=$(basename \"$_f\" .tar)")
        L.append("  _pvc=${_b#*__}")
        L.append("  _pod=''")
        L.append("  for _i in $(seq 1 %d); do" % max(6, wait_s // 5))
        L.append("    _PODS=$($K -n \"$_NS\" get pods -o jsonpath='{range .items[*]}{.metadata.name}{\"|\"}"
                 "{range .spec.volumes[*]}{.name}{\"=\"}{.persistentVolumeClaim.claimName}{\",\"}{end}{\"\\n\"}{end}' 2>/dev/null || true)")
        L.append("    _pod=$(printf '%s\\n' \"$_PODS\" | awk -F'|' -v p=\"$_pvc\" "
                 "'{n=split($2,a,\",\"); for(i=1;i<=n;i++){split(a[i],kv,\"=\"); "
                 "if(kv[2]==p){print $1; exit}}}')")
        L.append("    [ -n \"$_pod\" ] && break; sleep 5")
        L.append("  done")
        L.append("  if [ -z \"$_pod\" ]; then echo \"AIDBM_SKIP_PVC $_pvc no-pod\" >&2; continue; fi")
        L.append("  _vn=$(printf '%s\\n' \"$_PODS\" | awk -F'|' -v p=\"$_pvc\" "
                 "'{n=split($2,a,\",\"); for(i=1;i<=n;i++){split(a[i],kv,\"=\"); "
                 "if(kv[2]==p){print kv[1]; exit}}}')")
        L.append("  _mounts=$($K -n \"$_NS\" get pod \"$_pod\" -o jsonpath='{range .spec.containers[*]}"
                 "{range .volumeMounts[*]}{.name}{\"|\"}{.mountPath}{\"\\n\"}{end}{end}' 2>/dev/null || true)")
        L.append("  _mp=$(printf '%s\\n' \"$_mounts\" | awk -F'|' -v v=\"$_vn\" '$1==v{print $2; exit}')")
        L.append("  if [ -z \"$_mp\" ]; then echo \"AIDBM_SKIP_PVC $_pvc no-mount\" >&2; continue; fi")
        L.append("  if $K -n \"$_NS\" exec -i \"$_pod\" -- tar -xf - -C \"$_mp\" < \"$_f\"; then "
                 "echo \"AIDBM_PVC_RESTORED $_pvc\" >&2; else "
                 "echo \"AIDBM_SKIP_PVC $_pvc restore-failed\" >&2; fi")
        L.append("done")
        L.append("rm -rf \"$WORK\" \"$TARBALL\" \"$BUNDLE\"")
        L.append("echo 'AIDBM_RESTORE_DONE' >&2")
        return "\n".join(L) + "\n"

    # ------------------------------------------------------------------ #
    # 对象枚举
    # ------------------------------------------------------------------ #
    def list_databases(self) -> list:
        ssh = self._ssh_host()
        k = self._kubectl()
        r = self._exec_script(
            ssh, "set -u\n%s get ns -o jsonpath='{range .items[*]}{.metadata.name}{\"\\n\"}{end}'\n" % k,
            timeout=120, label="k8s 命名空间列表")
        out = r.get("stdout") or ""
        return [x.strip() for x in out.splitlines()
                if x.strip() and _K8S_NS_RE.match(x.strip())]


def _build_k8s_restore_bundle(backup_path: str, target_ns: str = "",
                              with_pvc: bool = True) -> dict:
    """从产物读取 objects_*.yaml，清洗服务端字段后按 apply 顺序切成多份清单。

    清洗项（apply 会因这些字段失败或产生错误语义）：
      metadata.uid/resourceVersion/creationTimestamp/generation/selfLink/
      managedFields/ownerReferences、status、Service 的 clusterIP(es) 与 NodePort、
      PVC 的 volumeName。
    """
    import tarfile
    try:
        import yaml
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("平台缺少 PyYAML，无法清洗 Kubernetes 清单: %s" % e)

    groups = {name: [] for name, _kinds in _K8S_APPLY_ORDER}
    groups.setdefault("70_other", [])
    namespaces = []
    with tarfile.open(backup_path, "r:*") as tar:
        # 兼容历史产物（成员带 `./` 前缀）：判断用归一化名，读取用真实成员名
        mmap = _member_map(tar.getnames())
        names = list(mmap.keys())
        for n in sorted(x for x in names if x.startswith("k8s/objects_") and x.endswith(".yaml")):
            src_ns = n[len("k8s/objects_"):-len(".yaml")]
            fh = tar.extractfile(mmap.get(n, n))
            if fh is None:
                continue
            text = fh.read().decode("utf-8", "replace")
            for doc in yaml.safe_load_all(text):
                if not isinstance(doc, dict) or not doc.get("kind"):
                    continue
                # `kubectl get a,b,c -o yaml` 的产物是 kind: List（或 --- 分隔多文档），
                # 必须展开成单个对象再 apply——List 本身不能 kubectl apply。
                docs = doc.get("items") if doc.get("kind") == "List" else [doc]
                for obj in (docs or []):
                    if not isinstance(obj, dict) or not obj.get("kind"):
                        continue
                    if obj.get("kind") == "List":
                        continue
                    _clean_k8s_object(obj, src_ns=src_ns, target_ns=target_ns)
                    kind = obj.get("kind")
                    placed = False
                    for gname, kinds in _K8S_APPLY_ORDER:
                        if kind in kinds:
                            groups[gname].append(obj)
                            placed = True
                            break
                    if not placed:
                        groups["70_other"].append(obj)
        # 命名空间定义（独立文件）
        for n in sorted(x for x in names if x.startswith("k8s/ns_") and x.endswith(".yaml")):
            fh = tar.extractfile(mmap.get(n, n))
            if fh is None:
                continue
            try:
                doc = yaml.safe_load(fh.read().decode("utf-8", "replace"))
            except Exception:
                continue
            if isinstance(doc, dict) and doc.get("kind") == "Namespace":
                orig = ((doc.get("metadata") or {}).get("name")) or ""
                namespaces.append(orig)
                _clean_k8s_object(doc, src_ns=orig, target_ns=target_ns)
                groups["00_namespace"].append(doc)

    files = {}
    for gname, _kinds in _K8S_APPLY_ORDER:
        docs = groups.get(gname) or []
        if not docs:
            continue
        files["%s.yaml" % gname] = yaml.safe_dump_all(
            docs, allow_unicode=True, sort_keys=False, default_flow_style=False)
    pvc_count = 0
    if with_pvc:
        with tarfile.open(backup_path, "r:*") as tar:
            pvc_count = len([x for x in _member_map(tar.getnames())
                             if x.startswith("k8s/pvc/") and x.endswith(".tar")])
    return {"files": files, "namespaces": namespaces, "pvc_count": pvc_count}


def _pack_k8s_bundle(bundle: dict, target_ns: str = "") -> str:
    """把清洗后的清单打成 tar（供 SFTP 上传到管理节点再 apply）。

    tar 内额外放一份 ``ns__<目标命名空间>.yaml``，恢复脚本在未显式指定
    目标命名空间时靠它推断。
    """
    import tarfile
    import tempfile
    files = bundle.get("files") or {}
    fd, tar_path = tempfile.mkstemp(prefix="aidbm_k8s_bundle_", suffix=".tar")
    os.close(fd)
    with tarfile.open(tar_path, "w") as tar:
        for fname, content in files.items():
            data = content.encode("utf-8")
            info = tarfile.TarInfo(name=fname)
            info.size = len(data)
            info.mtime = int(time.time())
            info.mode = 0o600
            import io
            tar.addfile(info, io.BytesIO(data))
        if target_ns:
            marker = ("# AIDBM restore marker：目标命名空间 %s\n"
                      "# 该文件仅用于恢复脚本推断目标命名空间，可安全忽略。\n"
                      % target_ns)
            data = marker.encode("utf-8")
            info = tarfile.TarInfo(name="ns__%s.yaml" % target_ns)
            info.size = len(data)
            info.mtime = int(time.time())
            info.mode = 0o600
            import io
            tar.addfile(info, io.BytesIO(data))
    return tar_path


def _clean_k8s_object(doc: dict, src_ns: str = "", target_ns: str = "") -> None:
    """就地清洗一个 K8s 对象，便于在另一集群/命名空间 apply。"""
    meta = doc.get("metadata")
    if isinstance(meta, dict):
        for k in ("uid", "resourceVersion", "creationTimestamp", "generation",
                  "selfLink", "managedFields", "ownerReferences", "finalizers"):
            meta.pop(k, None)
        if meta.get("namespace") and target_ns:
            meta["namespace"] = target_ns
        elif src_ns and meta.get("namespace") == src_ns and target_ns:
            meta["namespace"] = target_ns
    doc.pop("status", None)
    kind = doc.get("kind")
    spec = doc.get("spec")
    if isinstance(spec, dict):
        if kind == "Service":
            for k in ("clusterIP", "clusterIPs"):
                spec.pop(k, None)
            for p in (spec.get("ports") or []):
                if isinstance(p, dict):
                    p.pop("nodePort", None)
        if kind == "PersistentVolumeClaim":
            spec.pop("volumeName", None)


__all__ = ["DockerEngine", "KubernetesEngine", "ContainerEngineBase"]
