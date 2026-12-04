<div align="center">

# AIDBM

<img width="2048" height="2048" alt="数据备份管理平台介绍" src="https://github.com/user-attachments/assets/dd47aa03-e36c-4381-9533-6d13cf4327d6" />


**AI 原生智能数据库灾备管理平台**（AI-Native Database Backup & Disaster Recovery Management）

区别于传统备份工具，**AIDBM** 是国内少有的 AI 原生智能数据库灾备管理平台，以 AI 技术赋能传统数据备份、迁移、容灾场景，
解决**人工运维效率低、备份失效难发现、故障排查慢、异构数据适配难**等行业痛点，
真正实现数据灾备的**智能化、自动化、安全化、全域化**。

Oracle · MySQL · MariaDB · PostgreSQL · Kingbase（金仓） · DM（达梦） · SQL Server · openGauss · 磐维 · Redis · MongoDB · Neo4j · 向量库（Qdrant/Chroma） · 文件 · 虚拟机（KVM/PVE/ESXi/Hyper-V） · 自定义适配器（TDengine/CouchDB 已实证）

**备份 · 恢复 · PITR · 数据迁移 · 数据同步 · 数据对比 · 容灾切换 · 恢复演练 · 预校验 · 克隆（VDB） · 不可变备份 · 巡检 · 监控 · AI 告警**

[![Version](https://img.shields.io/badge/Version-v4.2.0-0D9488)](#更新日志)
[![License](https://img.shields.io/badge/License-MIT-green)](#许可证)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-ghcr.io-2496ED)](#docker-部署含离线运行)
[![Framework](https://img.shields.io/badge/Framework-Flask-black)](https://flask.palletsprojects.com/)

</div>

---

> **v4.2.0（2026-11-29，本次发布）**：一次大版本，新增 9 项能力 + 治理类改造 ——
> **站内通知中心**（备份/恢复终态自动入箱、未读角标、点击跳转、分类筛选）、
> **对外 Open API**（7 端点 + 单个 Bearer 头，备份/恢复异步 202 + 轮询，恢复能力默认关闭）、
> **Agent 版本检查与自动升级**（维护窗口 + 每批台数 + 复用幂等部署自动回滚 + 依赖插件一并升级 + 升级历史）、
> **NDMP v4 控制面协议栈**（XDR/连接/认证/设备画像/磁带操作，可直连 NAS 探测；数据面明确未实现）、
> **IO 级 CDP**（dm-thin 快照 + `thin_delta` 块差异，RPO 1s，只传变化块）、
> **多级目录选择性恢复**（`only_paths` 支持精确/目录前缀/通配，保留原层级；对象侧同语义）、
> **克隆服务「恢复到异机」**、**卷级 CDP 双模式**、**SILOG 日志分析系统对接**
> （HTTP 拉取 + 分析结果回显 + 拉取审计，可复用到其他环境）；
> 另含 **主机磁盘保护**（大产物走任务暂存目录，tmpfs 自动规避 + 开写前空间预检 + 残留清理）、
> **ES 原生 `_snapshot` 通道**、**NAS 通用快照目录差量**。

> **当前能力要点（v4.2.0）**：在 v3.0.1 基础上，重点是「可交付性」与「少踩坑」——
> **传输级 CDC 去重**（对标 zbackup：Gear 滚动哈希内容定义分块 + 内容寻址全局块库，
> 远端临时推 python3 分块脚本只拉缺失块，实测 20MB 改 512KB 实传 524KB、节省 97.4%，零安装用完即删）；
> **文件形态保真**（稀疏文件 `tar --sparse` 保洞、uid/gid/inode/硬链接/空目录/软链元数据、目录 mtime）；
> **对外接口化**（Open API/Bearer 单头接入、SILOG 日志对接、通知中心统一出口）；
> **磁盘安全**（暂存目录集中治理 + 开写前预检 + 客户机 `/tmp` 零落点 + 残留自动清理）；
> **Agent 全生命周期**（版本比对 → 维护窗口自动升级 → 依赖插件同步 → 失败回滚 → 历史可查）；
> 并修掉一批真机暴露的缺陷（HDFS 并行拉取 0 字节假成功、达梦物理备份假增量、
> 物理恢复卡死、升级后版本不回填导致无限重启、去重块损坏仍计节省等）。
>
> **最新动态**：v4.2.0（2026-11-29，本次发布）—— 通知中心 / 对外 Open API / Agent 自动升级 / NDMP 控制面 / IO 级 CDP / 选择性恢复 / 异机克隆 / SILOG 对接 + 主机磁盘治理，全量回归 2900+ 通过；
> v3.0.1（2026-11-26）——zbackup 式 CDC 去重 + 稀疏/元数据保真 + 文件备份多源全量增量修复 + SSH 断连续传，AI 助手模块随私有仓库与镜像一并分发；
> v3.0.0（2026-11-24）——从零全量离线镜像发布（含 AI 助手模块），关键修复 **SQL Server 2005 JDBC 逻辑备份兼容**（元数据改走 `INFORMATION_SCHEMA`/`sys.*`，不再依赖 2008 才有的 `sp_columns_100`）；
> v2.4.6（2026-11-23）在私有仓库增量之上补齐**容灾 P0/P1 缺陷修复**（切换后 active_role 翻转使自动监控跟随当前主、failover/failback 双向 fencing、提升失败硬中止、链路锁互斥、候选池判定与探测修复、审计操作人/权限分立）与**达梦 DM7 连接兼容**（旧版 dmPython 位置参数、`SELECT 1 FROM DUAL` 候选、双通道错误摘要）；
> v2.4.6（2026-11-20）已发布标签并产出离线包（VDB 快照 native 通道 + 恢复实测数据量 + 容灾域第二轮）；
> v2.4.3 / v2.4.4 / v2.4.6 tag 均已打；
> v2.4.0（2026-11-13）已发布（22 项业务/系统缺陷修复：保留链安全 / 拒绝假成功 / 恢复安全加固 / 演练隔离 / 并发去重 / 口令脱敏 / 离线包自动发布）；
> v2.3.11（2026-11-12）已发布（SQL Server 旧版 TLS/JDBC 兼容 / AI 模型超时与存储容量可读化 / 克隆服务小库真机验证 / 离线发布链路修复）；
> v2.3.10（2026-11-12）已发布（170/171 五库型迁移同步全面真机验收 / 6 个真实缺陷修复 / 离线镜像包交付）；
> v2.3.9（2026-11-12）完成功能项按需启用与权限分离 / AI 结果与模型接入修复 / 迁移同步 P0；
> v2.3.8（2026-11-11）完成三粒度统一 / VDB 快照 / 应用级容灾 HA；
> v2.3.7 完成防勒索闭环 / 磁带库接入 / 安全审计整改；
> 上一版本完成群晖 DSM 全面纳管、Windows 文件增量、异地容灾出站拉取、授权服务器数计量，
> 并修复离线包全新部署时 SQL Server JDBC 逻辑备份不可用；
> 2026-11-07 四库型（Oracle/PostgreSQL/金仓/达梦）全功能深度测试收官——
> 每库覆盖「预检 → 逻辑备份 → 恢复（硬核对）→ 数据对比 → 物理备份 → 恢复校验 → 实时备份闭环」，
> 其中 SQL Server 双通道（物理 SSH+sqlcmd / 逻辑 JDBC 免 SSH）、Windows 文件备份（内置 tar.exe 打包 + SFTP 拉取，零插件）、
> 五库互对比矩阵 10/10 配对一致与对比报告导出（Excel/CSV）
> 已在 Windows 真机（中文文件名/中文数据逐项核对）实证；实时备份全引擎支持触发式立即封存（force_seal）。
v2.2.0（2026-11-05）——近两个月主线：AI 大模型数据备份（v2.0.0 起版）、多表并行迁移与对象迁移三批（v2.1.0）、池复制两地三中心、容灾自动切换与真实恢复演练、不可变备份四层防护、坏块检测与应急接管、数据对比银行校验体系、自定义适配器双实证（TDengine/CouchDB）、虚拟机备份 libvirt 真机验证。历史动态归档：[readme_20261015.md](readme_20261015.md)。

> **部署到离线环境（不可联网、不可随意改代码）前请先阅读**：
> [产品功能固化清单](docs/feature_manifest_20260917.md)（功能全集、各引擎真实验证状态、能力边界）
> · [离线交付与运维手册](docs/offline_ops_manual_20260917.md)（安装、上线检查清单、排障地图、不改代码可调整项）
> · [产品设计说明书](docs/product_design_spec_20260916.md)（领域模型与产品化差距清单 G1–G13）

> **二次开发 / 排障前先读**：[代码图谱](docs/code_graph.md)（由 `scripts/gen_code_graph.py` 自动生成，零第三方依赖）——分层架构与模块依赖、枢纽模块与循环/越层依赖体检、**332 条 REST 路由索引**、页面→JS→接口链路、元数据库表访问热点、关键业务链路，以及「想改 X 先看哪些文件」。重生成：`python scripts/gen_code_graph.py`（结构漂移用 `--diff`，CI 卡口用 `--strict`）。

## 能力全景（白皮书速览）

| 能力域 | 覆盖范围 | 验证口径 |
|---|---|---|
| 数据库备份 | 26 种内置引擎（含文件/对象存储/群晖 NAS）+ 虚拟机：MySQL/MariaDB/PostgreSQL/Oracle/Kingbase/openGauss/磐维/瀚高/优炫/TiDB/OceanBase/GaussDB/Vastbase/GreatDB/GoldenDB/达梦/SQL Server/Redis/MongoDB/Neo4j/向量库（Qdrant/Chroma）+ 通用 JDBC 兜底 + 自定义适配器无限扩展 | 多库型真机矩阵（170/171 双机、129/168 Oracle/openGauss） |
| 数据恢复 | 异名库/异主机恢复、单表切片、PITR（binlog/WAL/LogMiner/dmrman）、事务级精准还原、应急接管 | 恢复后中文数据逐值硬核对，impdp/RMAN 真实校验 |
| 数据迁移与同步 | 一站式迁移（预检→结构→全量→对象→校验）、多表并行、非表对象三批、实时轮询 CDC 水位续传 | 170/171 双机 7 条迁移链 + 6 条同步链 + realtime 闭环 |
| 容灾（DR） | failover/failback 引擎（Fencing/GTID 分叉拦截/DNS 牵引）、自动切换策略、两地三中心池复制、真实恢复演练 | 三机真机 RTO 15s 级，切换期写入零丢失 |
| 数据安全 | 不可变备份四层防护、恢复点安全检测（勒索启发式）、AES-256-GCM/SM4 加密、高危操作验证码、主机保护硬闸 | 删除路径四路拦截测试、篡改产物检出实证 |
| 数据质量 | 恢复校验（策略化真恢复）、备份后自动校验、数据对比（银行校验体系）、坏块检测、克隆 VDB 秒级验证 | 三级别对比 9/9、坏块真机检测 |
| 虚拟机 | KVM/PVE/ESXi/Hyper-V 整机备份、克隆、原位还原、TTL 回收 | libvirt 通道真机端到端（业务无停机） |
| 智能运维 | 任务监控分诊、报表中心、巡检、数据价值挖掘（GB/T 43697 分级）、AI 助手（自然语言驱动）、AI 告警 | 失败分诊真机检出、报表导出三格式 |
| 平台化 | RBAC（25 权限点/6 角色，含三员分立）、可插拔元数据库（SQLite/PG/MySQL）、完全离线交付、外部 API、Webhook 事件中心 | 全站冒烟 0 命中 5xx |
| 执行与资源治理（私有仓库增量） | 跨实例持久化任务队列（租约领取/重复合并/崩溃回收）、每任务执行租约防并发、统一内存与备份盘准入闸、SQL Server 原生 CDC、能力真实就绪探测 API | 队列 enqueue→claim→done 全链路实测；170/171 全库型 48/48 全绿 |

## 平台特色

- **AI 原生**：AI 助手可自然语言驱动备份/巡检/查询，自动做根因分析、修复建议与告警降噪；预校验与类型映射由 AI 辅助，把"备份失效"和"异构不兼容"挡在发生之前。
  > **版本说明（如实标注）**：AI 智能助手随**商业/私有交付版**内置（离线镜像开箱即用，v3.0.1 起随私有仓库与镜像一并分发）；页面入口随能力探测自动收敛，不影响其余功能。
- **恢复点安全检测（勒索防护）**：对标 Veeam Secure Restore——备份产物三查（体积突变 vs 历史中位数 / 熵值≈8.0 疑似勒索二次加密 / 结构嗅探+压缩可解性），离线无病毒库，**诚实标注"启发式检测、非病毒查杀"**；检测结论落库，可疑产物自动隔离并阻断恢复/下载，强制恢复需显式二次确认并留 critical 审计。
- **备份/恢复预检**：发起前先探测"能不能成功"——备份预检（配置/SSH 通道/源库直连/备份工具/存储空间），恢复预检（产物 sha256 基线/结构/目标端可达/恢复工具/解包空间），逐项 pass/warn/fail，问题挡在执行前。
- **服务端插件化，客户端零安装**：所有驱动/插件/工具只装在平台服务端；用户客户端机器与被管理的数据库服务器**什么都不安装**、无需任何 Agent。
- **完全离线运行**：所有依赖随平台包自带（JDBC 驱动、JRE、原生驱动、备份工具离线包），运行时零联网。部署后运行 `python scripts/check_offline.py` 自检。
- **真实执行，如实失败**：所有备份/恢复/同步均为真实操作，连接失败或依赖缺失时任务**如实失败**并给出明确原因与修复指引，不做任何仿真兜底。
  > **唯一的例外（如实说明）**：CDC 链路保留了仿真降级通道（`core/cdc/simulated.py`），仅在 ① `DEMO_MODE=on`、② 任务标记 `demo_only`、③ `rt_mode=sample` 三种**用户显式要求演示**的情况下被选中；因能力不足（引擎未注册 / 依赖缺失 / 客户端缺失）的自动降级自 v1.4.10 起**默认禁止**（`RT_ALLOW_SIMULATED_FALLBACK`，默认 false），此类情况任务直接置 FAILED 并写 error 日志，不再产出仿真数据。
- **迁移前预校验**：类型映射矩阵、数据级试写、字符集冲突、容量预估、主键/外键检查——结构或数据不合适在启动前拦截。
- **可插拔数据库类型**：除内置 26 种引擎外，界面就能"新增一种数据库"——填脚本模板 + 能力声明，即刻获得与内置引擎同等的备份/恢复/调度/存储能力，无需改代码。
- **多用户与权限管控**：25 个权限点 × 3 档内置角色（admin / operator / viewer）+ 三员分立角色（系统管理员 / 安全保密管理员 / 审计管理员），菜单按权限自动收敛，API 层二次校验，适配多人协作与运维审计要求。
- **容灾切换与自动监控**：failover/failback 全流程引擎（Fencing 防双写 → 备库提升 → DNS 牵引 → 解析回读验证 → 旧主以从库身份重加入），GTID 分叉检测拦截数据丢失风险；健康探测连续失败自动触发切换（可人工确认闸），RTO 实测 15s 级；两地三中心池复制编排（serial 级联 / parallel 扇出 / 逐站重试 / 副本分布视图 / 异地取回）。
- **真实恢复演练**：不止元数据评估——真恢复到临时库 → 逐表行数校验 → 评分（100 分制，RPO 阈值扣分）→ 兜底销毁，支持 weekly/monthly/quarterly 排程；克隆服务可把备份拉起为可查询的虚拟数据库（VDB）。
- **不可变备份（防勒索纵深）**：保留锁定（只许延长不许缩短、强制审计）→ 产物 chmod 写保护 → sha256 基线周期复检 → 删除路径四路拦截；叠加恢复点安全检测三查（体积突变/熵值/结构嗅探）。
- **自定义适配器（无限扩展库型）**：界面新增数据库类型 + 脚本模板即刻获得与内置引擎同等的备份/恢复/调度能力——已以 TDengine（时序库，taosdump/REST 双通道）与 CouchDB（文档库，_bulk_docs 回放）完成端到端实证；平台同机（回环）任务免 SSH 直接执行。
- **跨实例持久执行队列与资源准入（私有仓库增量）**：`submit_task_now` / 显式 `async` / 一键备份进入 `task_execution_queue`——带租约领取（owner = 主机:PID）、同任务重复提交合并、崩溃后 24h 租约回收，任一实例均可 claim 执行；每任务持久化执行租约防止重复触发；`core/resource_budget` 统一检查可用内存与备份盘空闲（`AIDBM_MIN_FREE_MEMORY_MB` 默认 512、`AIDBM_MIN_FREE_DISK_GB` 默认 5，环境变量可调），不足时任务如实 `blocked` 而非带病运行。`run_task_now` 保持同步语义兼容既有 API/调度契约。
  > **诚实边界**：队列为**单元数据库上的多实例租约模型**，不是分布式消息中间件；元数据库为 SQLite 时多机共享需挂在共享存储上才生效。磁盘准入默认值高（5GB），小容量环境需通过环境变量下调，否则备份会被阻断。
- **能力真实就绪探测（私有仓库增量）**：`GET /api/system/p1-capabilities` 返回运行时/依赖/OS Agent/群晖/VM Live Mount 的实际探测结果，**只报真实状态**——VMDK DirectSAN、VSS/BMR、Live Mount、mTLS 插件等未落地能力如实标 `false`，UI 可据此收敛入口，不把规划能力呈现为可用。
- **SQL Server 原生 CDC（私有仓库增量）**：`core/cdc/rowlevel.py` 基于 `cdc.change_tables` + `cdc.fn_cdc_get_all_changes_*` 拉取行级变更，校验库级 CDC 开启与捕获实例，LSN 位点持久化、表过滤后写入统一行事件。
  > **前置条件**：需 `pymssql` 驱动、目标库开启 CDC 且至少有一个捕获实例；缺失时如实失败，不降级仿真。

---

## 主机磁盘保护：暂存目录（stage）策略

备份/恢复过程中的整库中间产物（逐库 `.sql`、xtrabackup 目录、恢复包、解包目录）可达 GB 级。
客户机磁盘往往很小，`/tmp` 常常是 **tmpfs（内存盘）或根分区**——直接写 `/tmp` 会把数据库服务器撑爆
（本平台实测过远端可用内存掉到 48MB、sshd 连 banner 都不发的场景）。因此大产物统一走「任务暂存目录」：

| 机制 | 实现 | 行为 |
|---|---|---|
| 目录解析 | `core/remote_dump.resolve_stage_dir(client, task)` | 优先级 `extra_options.backup_stage_dir` > `BACKUP_REMOTE_STAGE`（默认 `/tmp/bk_stage`）；**探测到 tmpfs 自动改投非 tmpfs 数据盘**（`/var/tmp`→`/data`→`/opt`→`$HOME/.aidbm_stage`，取可用最大），结果按主机缓存 30 分钟（**只缓存探测成功的结果**——目录不存在时先 `mkdir -p` 再 `stat`，否则首次使用规避不生效） |
| 空间预检 | `core/remote_dump.ensure_remote_stage_ok(client, task, dir, label, need_bytes=)` | 开写前检查：空闲 < 预算 → **任务直接失败并给处置指引**（不跑到中途 ENOSPC）；与根分区同盘、空闲 < 2GB → 告警并入任务消息。`need_bytes` 由恢复链路按待写入字节数精确给出 |
| 统一入口（推荐） | `core/remote_dump.prepare_stage(client, task, kind, label, need_bytes=, need_factor=)` | 一次完成「解析 → 建目录 → 空间预检 → 告警回传」，返回 `(stage_dir, warn)`；空间不足抛 `RuntimeError`。**新代码一律用它**，避免漏掉其中任何一步（12 处调用点已于 2026-11-28 收敛） |
| 用后清理 | 远端脚本 `trap 'rm -rf "$WORK"' EXIT` + 调用方 `finally` | 工作目录、恢复包、临时 cnf/脚本不残留 |

**已改造**（2026-11-27 ~ 11-28，逐项标注验证状态）：

| 落点 | 改造 | 验证 |
|---|---|---|
| MySQL/MariaDB 全实例恢复：恢复包、远端 cnf、解包工作目录 | 全部落暂存目录 + 上传前预检 | 仅代码/回归，**未真机复跑该恢复通道** |
| 跨主机恢复（`core/cross_host.py`）：恢复包上传路径、全实例解包 `WORK`、结束清理恢复包与解压中间件 | 上传前按包体积 3 倍预检；`file` 单包恢复未指定目标目录时改暂存目录旁 `restore` | **真机**（本机 SSH 通道）：上传落 `bk_stage`、返回后包已删除、文件解出正确 |
| 自定义脚本恢复：恢复包 + 恢复脚本 | 落暂存目录，执行后 `rm -f`（此前永久留在 `/tmp`） | **真机**：脚本读到 `PLATFORM_BACKUP_FILE` 为暂存路径，返回后文件已清理 |
| 文件跨主机恢复链（全量 + 增量）推送归档 | 落暂存目录，按整链体积预检 | **真机**：推送落 `bk_stage`，解出中文文件正确 |
| PG / 金仓 / openGauss 全实例备份：逐库 dump 工作目录 | `stage` 参数注入 + 脚本首部 `mkdir -p` | **真机**：PG 5785 全实例 1.8MB/40 成员，生产分发入口实跑；无残留 |
| MySQL/MariaDB 全实例备份：逐库 `.sql` 工作目录（流式通道 + 旧 bytes 通道） | 同上 | **真机**：MySQL 3307 全实例 104MB/67 成员；父目录不存在时自动创建；无残留 |
| Oracle 在线热备（原 `cp` 一份 + `tar czf` 一份 = **2 倍峰值**） | `tar -czf -` 直出 stdout（状态行走 stderr），平台流式落盘；`hot_copy_stream=false` 保留可续传回退；目录改 `resolve_stage_dir` 并由 root 预建 + `chown` 给数据库 OS 用户 | **真机 171 19c** 8/8：流式与回退双通道各 101KB/4 成员、`v$backup ACTIVE=0`、work/tar.gz/`hc_*` 零残留 |
| **Windows 全部暂存**（文件备份打包、跨主机恢复包、OS 备份恢复包，原 `C:/Windows/Temp`） | 新增 `windows_stage_dir()`/`ensure_win_stage_ok()`/`prepare_stage_win()`：默认 `%ProgramData%\AIDBM\stage`（普通用户可建），可被 `backup_stage_dir` 覆盖，写前按盘空间预检 | **真机 192.168.1.24** 5/5：打包/恢复包均落 `C:\ProgramData\AIDBM\stage`，`C:/Windows/Temp` 零 aidbm 残留，恢复 9 文件 |
| 达梦 dexp 远端 dmp/log 与临时目录 | 拉回成功后补 `cleanup_remote_artifacts`（此前**从不清理**，每跑一次永久留一份整库产物） | 代码/回归（无在线达梦实例，未真机） |
| Oracle expdp 产物 | dmp 必须在 DATA_PUMP_DIR（工具限制），拉回流式直拉**不二次打包**，成功后清 dmp/log/marker/脚本 | **真机 171** 4/4：356KB 原生 dmp 头、无 tar.gz、DATA_PUMP_DIR 零残留 |
| MySQL 物理恢复校验 prepare 目录（原 `/tmp/xb_verify_*`） | 落暂存目录 + 按 2.2 倍预算预检 | 仅代码/回归，**未真机复跑该校验** |
| Redis 恢复临时 rdb（原 `/tmp/dump_restore.rdb`） | 改数据目录旁的临时名（与最终 rdb 同分区），替换后删除 | 仅代码/回归，**未真机复跑 Redis 恢复** |
| Chroma 恢复、PG 系远端表级恢复、达梦 PITR 备份集 | 已改暂存目录 + 预检 | 仅代码/回归，**未真机复跑** |

**尚未改造（仍写死 `/tmp`，如实标注）**：

| 位置 | 现状 | 影响 |
|---|---|---|
| `core/engines/file.py` 引擎侧**链式**跨主机恢复（`_try_file_cross_host_restore`）未填目标目录 | 仍默认 `/tmp/restore` | 用户数据静默落 `/tmp`，建议后续改为强制显式指定目标目录 |
| `core/engines/neo4j.py` / `core/engines/container.py` | 默认 stage 为 `/tmp/neo4j_bk_stage` / `/tmp/aidbm_container_stage` | 可通过 `extra_options` 覆盖，但默认仍在 `/tmp` |
| `core/remote_dump.py` PG 系自定义格式恢复中转归档 | `/tmp/bp_custom_rst_*.dump` | 整库归档写客户机 `/tmp` |
| 平台侧本地临时包（如 `/tmp/xb_verify_*.tar.gz`） | 平台机 `/tmp` | 客户机已不受影响，但**平台机磁盘小同样会满** |
| 控制类小文件（`bk_rdump.cnf`、socket、dimp/dmrman 日志、badblock 临时 SQL/RMAN） | 保持 `/tmp` | KB 级，不占容量，无需改造 |

> **使用建议**：默认暂存目录仍是 `/tmp/bk_stage`，与根分区同盘时**只告警不拦截**。客户机根分区小
> （常见 20~40G 且跑着数据库）请在任务高级选项配置「远端暂存目录」`backup_stage_dir` 指向独立数据盘，
> 预检才能真正兜住「空间不够」。

---

## 备份架构（数据面怎么走）

平台把「控制面」与「数据面」分开：控制面（策略、调度、预检、审计、通知）永远在平台侧；
数据面按环境选最合适的通道，同一套任务/记录/校验/告警语义不变。

| 架构 | 数据面路径 | 适用场景 | 前提/边界 |
|---|---|---|---|
| **无代理（Agentless，SSH）** | 平台 → SSH → 目标机执行 DBMS 自带工具（mysqldump/xtrabackup/pg_basebackup/dexp…）→ SFTP 回传 | 绝大多数数据库；目标机**零安装、用完即清** | 需纳管 SSH 主机（root 或 sudo） |
| **有代理（Agent + 插件）** | 目标机常驻轻量 Agent 本地执行，平台只下发指令与收结果 | 目标机在隔离网段、或需块级/CDP 能力 | 装一个统一 Agent（多能力由插件提供），支持**版本检查与自动升级** |
| **LAN-Free（SAN 直连磁带）** | 挂载共享 SAN 存储的备份代理机直接经 **FC HBA → 磁带库 `/dev/nst*`** 写带，**备份数据不经 IP 网络** | 大容量库（TB 级）夜间窗口紧、LAN 成为瓶颈 | 代理机需 FC HBA 且能看到 SAN 挂载点与带机；平台只走控制面 |
| **NDMP（NAS 带外）** | 平台/备份机 → NDMP（默认 10000）→ NAS 自行读文件系统写带库 | NetApp / EMC Isilon / 华为 / 群晖等 NAS | 控制面已实现（连接/认证/设备画像/磁带操作），**数据面搬运需真机联调**；实际备份当前走 `ndmjob` |
| **CDP · 周期快照** | 按周期读整卷 + 内容分块去重（可跨文件去重） | 任意块设备/镜像文件、虚拟机磁盘 | RPO = 采集周期（最小 5s）；读放大会占用源端 IO |
| **CDP · IO 级（dm-thin）** | 每周期建 **thin 快照**（毫秒级元数据）→ `thin_delta` 取变化块 → 只传这些块 | LVM thin 卷、要求秒级 RPO | 需 thin LV + `thin-provisioning-tools`；粒度=chunk（默认 64KiB），RPO 可到 **1s** |
| **对象存储 / 文件/NAS** | 平台直连对象 API 或 SFTP/FileStation 拉取；支持多级目录与按路径选择性恢复 | 文件服务器、对象桶、群晖 DSM | 文件/NAS 支持 `only_paths`（精确/前缀/通配），恢复保留原目录层级 |

**LAN-Free 典型拓扑**

```
                        ┌────────────── 控制面（IP）──────────────┐
   平台（调度/策略/审计） │  SSH：下发任务、读进度、收校验结果        │
                        └───────────────┬────────────────────────┘
                                        │ SSH
                          ┌─────────────▼─────────────┐
                          │ 备份代理主机               │
                          │  · 挂载 SAN 共享存储       │  ← 数据从这里读
                          │  · FC HBA                 │
                          └─────────────┬─────────────┘
                                        │ FC / SCSI（数据面，不经 IP 网络）
                                ┌───────▼────────┐
                                │ 磁带库 /dev/nst*│
                                └────────────────┘
```

数据面在 FC 上跑意味着：业务 LAN 不被备份流量挤占、可跑满带机吞吐；
代价是必须有一台能同时看到 SAN 与带机的代理主机（引擎：`core/engines/san.py`，
任务里填 SAN 挂载点与磁带设备即可，平台不读裸 LUN）。

**选型建议**：库小、追求零安装 → 无代理；隔离网段或要块级 → Agent；
TB 级且带机就位 → LAN-Free；NAS 原生带库 → NDMP；要求分钟级以内 RPO → IO 级 CDP。

---

## 功能总览

### 1. 备份能力

| 能力 | 说明 |
|---|---|
| 26 种内置引擎 + 虚拟机 | MySQL / MariaDB / PostgreSQL / Kingbase / DM / SQL Server / Oracle / openGauss / 磐维 / 瀚高 / 优炫 / TiDB / OceanBase / GaussDB / Vastbase / GreatDB / GoldenDB / Redis / MongoDB / Neo4j / 向量库（Qdrant/Chroma）/ 群晖 NAS / 文件（本地 + 远程 SSH 无 Agent）/ 对象存储 + 通用 JDBC 兜底 |
| **Windows 支持（零插件）** | Windows 文件备份：系统内置 OpenSSH + tar.exe 打包 → SFTP 断点续传拉取，恢复时 SFTP 推回 + tar.exe 解包，中文文件名全程保真（真机实证）；SQL Server on Windows：物理备份走 SSH（cmd + sqlcmd），逻辑备份走 JDBC 1433 直连免 SSH，真机双通道实证 |
| 备份类型 | 全量 / 增量 / 差异（SQL Server）/ 快照 / 合成全量 / 组合（全量+增量双调度）|
| MySQL 物理增量备份与增量链恢复 | XtraBackup 增量备份；恢复时基备 prepare → 逐层合并增量 → 临时实例校验，自动处理压缩产物与增量链 |
| 达梦物理增量备份 | 联机 `BACKUP INCREMENT BACKUPSET`，增量备份集自动拉回 |
| 调度 | cron 表达式 / 固定间隔（APScheduler）|
| 保留策略 | 按天数 + 按份数双重清理（GFS）|
| **不可变备份四层防护** | 保留锁定（0=永久、只许延长、强制审计）→ 产物写保护 → sha256 基线周期复检 → 清理/保留/删除四路硬拦截；任务级 `retention_lock_days` 备份成功自动上锁，存储池级 `pool_policy.lock_days` 兜底 |
| **池复制（两地三中心）** | 多站点编排（serial 级联中断 / parallel 扇出），逐站重试与副本日志；本地/MinIO/S3/磁带零新增通道；备份成功自动触发、副本分布视图、异地副本取回 |
| **源端去重 + 传输级 CDC** | 文件级指纹（远端 sha256 清单）只传变更，实测第二轮节省 95.5%；**传输级 CDC**（zbackup 式 Gear 滚动哈希内容定义分块 + 全局块库）：大文件内部变化只传变化块，实测 20MB 改 512KB 节省 97.4%（远端临时推 python3 分块脚本，零安装用完即删，无 python3 回退整文件）；rsync delta 增量拉取（DB 单文件通道）；失败安全回退流式 |
| **文件形态保真** | 稀疏文件 `tar --sparse` 保洞（归档 200B 级）+ 恢复系统 tar 解包保稀疏语义；清单 v2 保真 uid/gid/inode/硬链接/空目录/软链/目录 mtime；多源路径全量+增量快照同构（布局变更自动回退全量），恢复目录树与源一致 |
| **备份前坏块检测** | MySQL/MariaDB CHECK TABLE、Oracle fast（视图级）/full（RMAN VALIDATE CHECK LOGICAL）；corrupt 阻断备份，failed=检测失败如实区分 |
| **Oracle 非归档应急热备** | sqlplus BEGIN/END BACKUP 热拷贝数据文件（SSH 通道，失败兜底 END BACKUP 防悬挂）|
| **SQL 图表化监控** | 自定义 SQL 指标定时采集（多列结果智能取值），折线图呈现 |
| 自定义备份/恢复脚本 | 全数据库类型通用，平台注入 `PLATFORM_*` 环境变量，SFTP 拉回产物并计算 sha256 |
| 三级存储 | L1 MinIO（热）/ L2 S3（冷）/ L3 本地导出，备份后自动并行复制 |
| 生命周期 | L1→L2 按龄/按容量下沉、到期清理 |
| 全局重删 | 内容 sha256 索引 + 引用计数 |
| 存储池加密 | AES-256-GCM 信封式，密钥来源：环境变量 / 系统设置托管 / 外部 KMS |
| **备份并行预算** | 平台并发上限 × 单任务引擎并行 ≈ 8 路（`AIDBM_BACKUP_PARALLEL_TARGET` 可调，0=关）。平台并发被压到 1~2 路时单任务自动提升内部并行，成员排队与 drift 随之下降；记录消息标注「排队等待 Xs（平台并发上限 N 路）」与并行口径，drift 可归因 |
| **单任务引擎并行** | MySQL 物理备份 XtraBackup `--parallel`（本机/远端）；PostgreSQL/金仓/openGauss `pg_dump -j`（自动切目录格式 -Fd 并打包单文件，恢复通道自建库）；全实例逻辑备份逐库并发 dump（manifest 记 `parallel_dump`）。任务级 `extra_options.engine_parallel`（0=强制串行）覆盖，默认受保护策略并行度约束（core 4 / important 2 / general 1）|
| **LAN-Free（SAN 直连磁带）** | 挂载共享 SAN 存储的备份代理机经 **FC HBA → 磁带库 `/dev/nst*`** 写带，**备份数据不经 IP 网络**（`core/engines/san.py`）；平台只走控制面（SSH 下发 + 校验），不读裸 LUN；详见[备份架构](#备份架构数据面怎么走) |
| **NDMP（NAS 带外）** | 已实现 **NDMP v4 控制面协议栈**：XDR 编解码、`CONNECT_OPEN`、认证（NONE/PLAINTEXT/MD5）、`CONFIG_GET_HOST_INFO/SERVER/BUTYPE/FS/TAPE/SCSI`、`TAPE_OPEN/CLOSE/MTIO`，可直连 NAS 做连接测试与**设备画像**（主机名/系统/版本/认证方式）；数据面搬运（`DATA_START`）明确提示需真机联调，当前实际备份走 `ndmjob` |
| **IO 级 CDP（秒级 RPO）** | dm-thin 快照（毫秒级元数据）+ `thin_delta` 精确取「两快照间变化的块」，只传变化块；实测 256MB 卷单次改动只传 **1 块 / 64KiB**、RPO 可到 **1s**；基线 + 增量块顺序回放即可恢复到任意恢复点 |
| **Agent 版本自动升级** | 平台包版本 vs 主机自报版本逐台比对 → 一键/批量升级（复用幂等部署，**失败自动回滚**）→ 支持 `off/manual/auto` + **维护窗口**（可跨零点）+ 每批台数，避免高峰重启；**依赖插件（XtraBackup 等）可一并升级**；升级历史可查 |
| 备份插件 | 服务端插件市场（XtraBackup / MariaDB Backup / pgBackRest / MongoDB Tools 等），支持离线包安装 |
| 虚拟机备份（整机） | PVE / KVM(libvirt) / ESXi / Hyper-V 纳管 → 保护策略 → 恢复点 → 原地还原 / 克隆新 VM（新 UUID/MAC/隔离网络/TTL 回收）/ 自动恢复验证；libvirt 通道已真机端到端验证（外部快照→convert→blockcommit 回切业务无停机、克隆、原位还原），libvirt ≥6.0 支持真块级增量，低版本诚实回退全量；复用平台既有调度、保留、存储分层与告警 |
| 可插拔数据库类型 | 「数据库类型」页界面新增：填脚本模板（备份/增量/全实例/恢复/校验/列库/连通性）+ 能力声明，运行时渲染为 `CustomDBEngine` 注入引擎注册表，与内置引擎同一调度链路；`{{KEY}}` 占位渲染为 `${PLATFORM_KEY}`，脚本不落明文密码 |
| 远端工具动态发现 | 数据库服务用户 profile → 登录 shell → 常见目录枚举 → find，不写死路径；支持 `tool_path` 手动兜底 |
| 零安装执行 | SSH 远程优先（用数据库自带工具）→ 平台推送临时副本（/tmp 执行即清理）→ 回退平台服务端执行 |

### 2. 恢复能力

| 能力 | 说明 |
|---|---|
| 一键恢复 | 备份记录 → 目标实例（库级）或目标目录（文件级）|
| 恢复预检 | 发起前逐项探测产物完整性（sha256 基线）/结构/目标端可达/恢复工具/解包空间，问题挡在执行前 |
| 恢复包落盘与空间预检 | 恢复包与解包目录落**任务暂存目录**（不再写死 `/tmp`，tmpfs 自动规避），上传前按包体积预检，空间不足在执行前拦截（详见[主机磁盘保护](#主机磁盘保护暂存目录stage策略)）|
| 恢复点安全检测 | 启发式三查（体积突变/熵值/结构嗅探）识别勒索加密等可疑恢复点；结论落库、自动隔离、阻断恢复/下载，强制恢复留 critical 审计（离线无病毒库，如实标注非查杀）|
| 表级并行导入 | MySQL 逻辑备份恢复自动拆分 dump 并行导入（`RESTORE_PARALLEL` 可调）|
| 物理恢复并行化 | XtraBackup `--prepare` 附带 `--parallel` |
| 增量链物理恢复 | 自动识别增量产物，定位全量基备，逐层应用后临时实例校验 |
| Redis 全自动恢复 | SFTP 推送 rdb → 停库 → 替换数据文件 → 自动重启加载 → PING 验证 |
| 恢复校验 | 策略化对最近成功备份做可恢复性校验（Oracle 走 impdp SQLFILE / RMAN RESTORE VALIDATE），生成报告 |
| 文件增量恢复 | 自动构建恢复链（最近全量 → 按时间应用增量）|
| PITR 时间点恢复 | MySQL binlog / PostgreSQL WAL 持续捕获；达梦 dmrman RESTORE/RECOVER（还原到指定目录，自动对齐源实例页大小/簇大小）|
| **单表/逻辑表直接恢复** | 从全实例 tar / 单库 dump 中按表锚点切片直接恢复到异名库（头部净化剔除 USE/CREATE DATABASE 防误灌回源库），不必整库恢复；PG -Fc 走 pg_restore --table |
| **Oracle 事务级精准还原** | LogMiner 捕获（含 XID）→ 事务时间轴浏览 → UNDO 反向回滚计划 → 验证码双闸执行，逐条独立提交错误隔离 |
| **应急接管检查** | 克隆/恢复目标一键「接管检查」：连通性 → 表数量 → 首表行数抽样，通过即具备承载业务读流量条件（写切换需应用侧换连接串，如实标注）|
| **数据对比（银行校验体系）** | 结构/元数据校验（列类型归一/可空/主键逐列比对）+ 行数 + checksum + 随机抽样 PK 定位核验 + PK 分块归并；quick/standard/deep 三级校验；行数不一致自动路由精确 missing 定位 |

管理服务器的 SQLite 元数据库与平台密钥可在线生成加密灾备包，并在服务停机时独立校验和恢复。操作步骤见[平台目录灾备](docs/catalog_disaster_recovery.md)。

| **多级目录选择性恢复** | 文件 / NAS / 对象存储支持 `only_paths`：精确文件、目录前缀（取整棵子树）、通配（`dir/*/子目录`）三种写法；**恢复时保留原多级目录层级**（不拍平），跨主机（Linux）同样支持；对象恢复到文件树时中文 key 按原样还原目录名 |
| **克隆服务 → 恢复到异机** | 克隆（VDB）列表每行提供「恢复到异机」：目标可选纳管主机或手填异机、可选目标库/覆盖策略/部分表；复用既有恢复通道（安全门/预检/审计/通知一致），同步返回真实结果与预检报告 |


### 2.1 备份后自动校验（记录列表的「校验✓」验的是什么）

每次备份成功后平台自动执行**产物级**两级校验（无需人工触发），结果写入 `backup_records.verified` / `verify_msg`，
在「备份记录」页以「校验✓」徽章展示，鼠标悬停可看本次结论原文：

| 级别 | 验什么 | 说明 |
|---|---|---|
| **L1 完整性** | sha256 校验和 + 历史比对 | 计算产物 sha256 并落库（>2GB 跳过以免拖慢主流程）；与同任务上一条成功记录比对，一致则标注「与上次一致（疑似源未变更）」，用于发现"任务一直成功但数据没变"的假象 |
| **L2 可用性** | 产物格式头探测 | 按库型读产物头部识别：gzip/zstd 魔数、MySQL `-- MySQL dump`/`CREATE`/`INSERT`、PG `PostgreSQL`/`pg_dump` 等；其他类型至少确认存在、非空、可读 |

**注意**：这是"产物级"校验，证明备份文件已生成且格式可识别，**不等于真的恢复了一遍**。
要验证"能不能真的恢复出来"，请用：

- **恢复校验**页：按策略定期把备份真实恢复到临时库/临时实例并比对，产出恢复测试报告；
- **克隆服务**：把备份拉起为虚拟数据库（VDB）供真实查询验证；
- **数据恢复**页：直接恢复到指定目标库并核对行数。

对应实现：`core/scheduler.py::_verify_backup`（L1+L2 判定）与各引擎 `verify_record()`（深度校验，
如 Oracle `impdp SQLFILE`、`RMAN RESTORE VALIDATE`）。校验未通过不会删除备份，记录照常保留。

### 3. 数据迁移（一站式：预检查 → 结构迁移 → 全量迁移 → 数据校验）

| 能力 | 说明 |
|---|---|
| 支持链路 | MySQL / MariaDB / PostgreSQL / DM（达梦）/ Oracle 互为源目标（含异构跨库：MySQL→达梦、PG→达梦、MySQL→PG、达梦→PG、MySQL→Oracle、Oracle→MySQL 等）|
| 全库迁移模式 | 源库所有表一次性迁移到目标库 |
| 数据校验 | 逐表行数比对（源 vs 目标），逐表明细 |
| 迁移报告 | 各阶段结果/行数/耗时汇总 |
| 连接通道 | 原生 Python 驱动优先（pymysql / psycopg2 / oracledb thin / dmPython），JDBC 兜底（驱动 jar 随包分发）|

### 4. 数据同步（实时/增量/离线）

| 能力 | 说明 |
|---|---|
| 支持链路 | 与数据迁移一致（MySQL / MariaDB / PostgreSQL / DM / Oracle 互为源目标，原生驱动 + JDBC 双通道）|
| 同步模式 | full（数据迁移·一次性）/ incremental（周期增量）/ realtime（实时轮询）|
| 写入模式 | append / overwrite（仅迁移可用）/ upsert / create_if_not_exists |
| 增量同步 | 指定增量列 + 起始值，watermark 断点记录 |
| 字段映射 | 同名映射 / 手动映射 / 可视化连线；列名归一 origin/upper/lower/camel/underscore |
| 统一类型系统 | 源端类型 → 平台中间类型 → 目标端类型，读写两侧一致转换 |
| 概念区分 | 迁移=一次性任务（支持覆盖写入）；同步=持续性任务（禁用覆盖写入），引擎/预校验/前端四层强制执行 |

**Oracle 异构链路真机验证（129 / Oracle 19c）**：mysql→oracle 17/17 行 PASS、oracle→mysql 25/25 行 PASS。
深度测试命中并修复 Oracle 异构迁移典型坑：oracledb 占位符方言、`_` 开头标识符非法（ORA-00911）、
试写临时表 schema 前缀、datetime 字符串 NLS 转换（ORA-01843，会话级对齐 + 原生绑定）、
`varchar2(n)` 精度解析、空 ORDER BY（ORA-00936）、连接自动重试（跨虚拟机 1521 偶发重置）。

### 5. 迁移前预校验

| 检查项 | 说明 |
|---|---|
| 连通性 / 表存在性 | 源目标连接、源表可读、目标表存在性（overwrite 自动建表提示）|
| 异构类型映射矩阵 | 对标 DTS 结构初始化映射：UNSIGNED 升位、精度降级、ENUM/SET/JSON/BIT 特殊类型、TIME/空间类型目标不支持判定，逐列输出建表类型建议。覆盖 7 个源库 × 7 个目标库的偏门类型（数组 / JSONB / jsonpath / RANGE / ENUM / SET / RAW / ROWID / XMLTYPE / SDO_GEOMETRY / UNIQUEIDENTIFIER / HIERARCHYID / SQL_VARIANT / ROWVERSION / ST_GEOMETRY / VECTOR 等），每列给出 `ok` / `warn` / `fail` 级别与原因（`fail` 为预校验直接拦截项）|
| 主键检查 | upsert/实时同步要求目标表单列主键 |
| 增量列检查 | 增量列存在性与类型（数值/时间）|
| 数据级试写 | 源端采样 N 行 → 目标端按映射建议 DDL 建临时表试写 → 对账 → 清理（采样行数可配，0=跳过）|
| 大表容量预估 | 行数/体积统计、按带宽估时、大表告警 |
| 字符集冲突检测 | 跨库字符集家族判定（utf8mb4/utf8/GB18030/UTF8），4 字节→3 字节告警，不兼容拦截 |
| 外键父表完整性 | 子表依赖的父表不在同步列表 → 告警 |
| 接入点 | 引擎层强制拦截 + REST API + 前端结构化报告（运行前自动弹出）|

### 6. 数据对比

| 能力 | 说明 |
|---|---|
| 主键归并对比 | 对标 pt-table-checksum：keyset 分页双指针归并，O(单页)内存，千万级表可对比 |
| 差异行级定位 | missing_in_target / extra_in_target / changed 三类精确定位，附修复 SQL 指引 |
| 跨名表映射 | tables 支持 {"source": "...", "target": "..."} 跨名对比 |
| 同库/异库对比 | MySQL、PostgreSQL、DM（达梦）、Oracle、Kingbase 互为源目标 |
| 多库型校验和 | MySQL CRC32 / PG hashtext / Oracle·达梦 ORA_HASH / SQL Server CHECKSUM_AGG |
| 大小写不敏感 | 表清单与列名自动归一匹配 |
| 三级校验级别 | quick（行数+结构）/ standard（校验和+随机抽样）/ deep（主键全量归并）；行数不等自动路由 pk_chunk 精确 missing |
| 真机深度验证 | 备份→恢复→对比闭环：MySQL170/Oracle171/金仓170/达梦170 源库 vs 恢复库全部一致；篡改检出（changed 含改后值）、删行检出（missing_in_target）|
| **五库互对比矩阵** | MySQL↔PostgreSQL↔金仓↔达梦↔Oracle 两两跨库对比 **10/10 配对一致**（2026-11-07 真机矩阵，跨名表映射 + 跨库类型族归一：oracle number ↔ int/decimal 等）|
| **报告导出** | 报告明细一键导出 **Excel**（概要/表级明细/差异明细三工作表）或 **CSV**（差异优先，UTF-8 BOM），页面「对比报告明细」弹窗直接下载 |

### 7. 实时备份（RT / CDP）

| 能力 | 说明 |
|---|---|
| MySQL binlog 流式捕获 + PITR | `mysqlbinlog --read-from-remote-server --raw --stop-never`；位点越界自动回退当前位点（不虚构数据） |
| PostgreSQL WAL 流式捕获 | `pg_receivewal`；**客户端版本须 ≥ 服务端大版本**（PG16 服务器需 16 版 pg_receivewal，平台已部署并真机验证） |
| Oracle LogMiner / 达梦 LogMNR | 日志解析轨道；达梦需 `RLOG_APPEND_LOGIC=2`（平台自动探测并提示） |
| Kingbase WAL | `pg_receivewal` 流式接收（金仓 V9 兼容 PG 协议），真机封存 16MB WAL 段实证 |
| 触发式立即封存（force_seal） | 全引擎支持：MySQL FLUSH binlog / PG·金仓 `pg_switch_wal()` / 达梦·Oracle 日志切换，手动触发立即产出完整段与恢复点，不再等段填满 |
| 真机闭环验证 | MySQL170 / PG170 / Oracle171（LogMiner）/ 金仓170 / 达梦170 五引擎「变更 → 轮转 → 封存 → 恢复点」闭环真机实证 |
| 能力边界（如实） | SQL Server 暂无 CDC 日志流通道，开启实时保护会如实报错（不降级仿真）；文件实时捕获 watchdog / polling 双模式 |

### 8. 数据库部署

| 能力 | 说明 |
|---|---|
| 支持部署 | MySQL 8.0 / PostgreSQL / MongoDB（副本集+认证）/ Kingbase / Redis / DM / Oracle / openGauss |
| 部署流程 | 上传安装包 → 创建部署任务 → 异步执行（SFTP 推送 + 远程脚本）→ 实时日志 |
| Redis 部署 | 源码编译安装，启动脚本含 --daemonize，环境变量写入 profile.d |
| Kingbase 静默安装 | ISO 挂载 → InstallAnywhere 静默安装（自动处理临时目录/非 root/授权文件/家目录空间检查）|
| 参数配置 | base_dir / data_dir / 端口 / 密码 / 字符集 / 模式等，均由任务配置 |

### 9. 克隆服务（VDB）

| 能力 | 说明 |
|---|---|
| 免审批直通 | `CLONE_AUTO_APPROVE=true` 默认；可切回 ITSM 审批流 |
| 逻辑导入克隆 | mysql / mariadb / postgresql（备份产物流式导入到目标实例新库）|
| **PostgreSQL 秒级克隆（COW）** | `clone_mode=template`：`CREATE DATABASE ... TEMPLATE` 写时复制，实测 0.28s 完成整库克隆 |
| **MySQL 快照克隆（COW）** | `clone_mode=snapshot`：LVM 快照 + 独立端口实例；VG 空间预检，非 LVM 明确报错不降级 |
| **Oracle schema 克隆** | `clone_mode=schema`：在线 expdp 源 schema → impdp REMAP_SCHEMA 到新 schema（129 真机验证 44s）|
| TTL 到期自动销毁 | 默认 7 天，可配置；Oracle 克隆清理走 DROP USER CASCADE |

### 10. 运维运营

| 能力 | 说明 |
|---|---|
| 巡检 | 连通性/调度/上次状态三维体检，fail 即告警；巡检记录可导出、可调度 |
| 恢复演练 | 元数据级 RTO/RPO 评估（趋势/基线/季度排程）+ **真实恢复演练**（真恢复到临时库→逐表行数校验→评分→销毁，MySQL/MariaDB）|
| **容灾切换（DR 引擎）** | failover（Fencing 冻结旧主→备库提升→DNS 牵引→解析回读验证）/ failback（旧主追平重加入→现主降级从）；GTID 分叉如实拦截；健康快照 + SVG 拓扑 + 切换历史时间线；RTO 实测 15s 级 |
| **自动切换策略** | 主备健康探测（连续 N 次失败触发）+ 告警/自动 failover 双模式（可人工确认闸）；30s 轮询持久化状态 |
| **任务监控** | 今日执行概览 + 失败任务分诊（连续失败/调度逾期/启用未跑/长期未成功四类原因）+ 最近执行流 |
| **报表中心** | 备份/恢复/同步/迁移全景统计 + 备份明细分页（拉 2000 条前端分页）+ 数据库 IP 列，导出 CSV/DOCX/PDF |
| **高危操作防护** | 恢复/清理/删除验证码二次确认（一次性 4 位码 5 分钟有效防重放）；主机「受保护」标记，恢复到受保护主机硬闸拦截 |
| 通知告警 | Webhook/钉钉/企微/飞书/邮件，成功失败分别开关 |
| AI 智能助手 | 对话式运维助手，支持平台内工具调用（查任务/查报告/触发操作），LLM 不可用时本地规则兜底 |
| AI 智能告警 | 规则分析 + 故障归因，降低告警噪音 |
| 备份质量监控 | 超长/超频判定，阈值可配 |
| 容灾链路 | binlog 位点一致性校验/日志缺口检测，健康灯（red/yellow/green）|
| ITSM 工单对接 | 内置适配器，可插拔；克隆/迁移审批工单联动 |
| 保护策略 | 策略 CRUD + 任务绑定（等级/并行度/RPO/RTO 目标）|
| 生命周期管理 | 冷热分级存储：状态概览 / 策略配置 / 手动触发归档降级 |
| 多租户 / RBAC | 已实现|
| 集群化 / 高可用 | ❌ 未实现（单机架构）|

### 11. 主机纳管与数据库部署

| 能力 | 说明 |
|---|---|
| SSH 主机纳管 | 增删改查 + 连接测试；备份/恢复/同步/克隆的远端执行通道 |
| 数据库一键部署 | 达梦/金仓/Redis/MySQL/PG/Oracle 静默安装：挂载 ISO → 安装 → 初始化 → 启动 → 验证 |
| 依赖插件管理 | 备份依赖客户端（xtrabackup/dexp 等）一键安装/卸载/查询 |
| 环境自检 | `tools/check_env.py` 一键核对驱动/JDBC/JRE（服务端集中安装，客户端零安装）|

### 12. 数据服务与高级能力

| 能力 | 说明 |
|---|---|
| 数据价值挖掘 | 资产盘点 → 敏感发现与国标分级（GB/T 43697-2024）→ 价值评估与冷数据治理 → 合规概览（PIPL/等保）→ 脱敏导出，把冷备份变成可治理、可举证、可外发的数据资产 |
| **AI 大模型数据备份** | 向量数据库备份/恢复（Qdrant / Chroma）：快照导出 + 集合级恢复（v2.0.0 起版能力）|
| 全局重删 | 参照鼎甲迪备全局重删：块级去重，节省存储 |
| 自动合成全量 | 增量链自动合并为合成全量（永久增量体系）|
| 对象级恢复 | 从备份中精准提取指定表/对象，不必整库恢复 |
| 存储目标管理 | 多存储后端 CRUD + 连接测试 + 三级复制（本地/二级/三级）|

### 13. 可插拔数据库类型

| 能力 | 说明 |
|---|---|
| 界面新增数据库类型 | 「数据库类型」页填写 `db_type` / 显示名 / 默认端口 / 分类 / 图标 / 支持模式，保存即生效（无需重启）|
| 脚本模板 | 备份（全量 / 增量 / 全实例）、恢复、校验、列库、连通性测试共 7 个模板位；`{{KEY}}` 占位渲染为 `${PLATFORM_KEY}`，密码等敏感值经 `PLATFORM_PARAM_<KEY>` 环境变量注入，**脚本文件不落明文** |
| 能力声明 | `backup_modes` / `supports_incremental` / `supports_full_instance` / `supports_sync` / `client_tools` / `skip_client_check`，驱动前端表单与调度行为 |
| 同一调度链路 | 渲染为 `CustomDBEngine` 实例注入引擎注册表，cron 调度、保留策略、三级存储、全局重删、恢复校验、告警全部自动复用 |
| 动态类型发现 | `/api/meta` 的 `db_types` / `db_type_meta` / `default_ports` 运行时合并自定义类型，任务表单下拉无需改代码 |
| 安全与治理 | 删除被备份任务引用的适配器会被拒绝（提示引用任务数）；支持停用/启用、远端连通性测试、从内置模板复制 |
| **同机任务免 SSH** | 数据库与平台同机（回环地址）时本机 bash 直接执行脚本，与 SSH 通道同一套 PLATFORM_* 注入与产物拉回语义 |
| **真机实证** | TDengine（时序库）：taosdump 官方通道 + REST（taosAdapter 6041）兜底双通道，恢复异名库中文逐值一致，重复恢复幂等；CouchDB（文档库）：`_all_docs` 导出 / `_bulk_docs` 回放，多库 `r_` 前缀，conflict 幂等跳过——两种范式完全不同的库型在同一契约下跑通全链路 |

### 14. 用户与角色管理（RBAC）

| 能力 | 说明 |
|---|---|
| 多用户登录 | `users` 表 + PBKDF2-HMAC-SHA256（20 万次迭代，标准库实现，无第三方依赖，可离线打包）|
| 权限点 | 25 个，覆盖概览 / 备份 / 恢复 / 数据对比 / 部署 / 灾备 / 运维 / 系统 |
| 内置角色 | `admin`（全部）/ `operator`（备份·恢复·同步·克隆·对比·部署·巡检·告警·日志·运维分析，21 项）/ `viewer`（只读，4 项）|
| 三员分立角色 | `sys_admin`（系统管理员）/ `sec_admin`（安全保密管理员）/ `audit_admin`（审计管理员），满足等保三员管理要求 |
| 附加权限 | 单用户可在角色基础上叠加权限点（`permissions` 字段，逗号分隔）|
| 菜单按权限显示 | 侧边栏 25 个菜单带 `data-perm`，登录后按 `hasPerm()` 自动隐藏；API 层 `permission_required()` 二次校验，前端绕过仍返回 403 |
| 账号治理 | 管理员重置密码 / 停用 / 删除（拒绝删除内置 admin 与最后一个启用的 admin）；用户自助改密（校验旧密码）；`must_change_password` 首登改密 |
| 兼容升级 | `users` 表为空时自动用 `config.WEB_USERNAME/WEB_PASSWORD` 种子首个 admin；旧会话与外部 API Token 调用方均不受影响 |

---

## 快速开始

```bash
# 1. 初始化元数据数据库
python init_db.py

# 2. 启动平台（同时启动后台调度器）
python run.py
```

浏览器访问 `http://<服务器IP>:8080`，默认账号 `admin / admin123`（**请立即修改**）。

> 首次启动会用 `config.WEB_USERNAME/WEB_PASSWORD` 自动创建首个 `admin` 用户（标记 `must_change_password`，建议登录后立即在「用户管理」改密）。
> 需要多人协作时，在「用户管理」新增账号并分配角色（admin / operator / viewer），菜单会按权限自动收敛。

> 备份任务执行前，请先在「系统设置 → SSH 主机」纳管数据库服务器（或使用任务级 SSH 凭据）。

---

## 离线环境部署

平台面向**完全离线环境**设计：运行时不安装任何东西，一切依赖随离线包自带。

1. **构建离线包**：PyInstaller 打包（Python 依赖全内置）+ `drivers/`（JDBC 驱动 jar）+ `jdk/`（JRE，达梦/Oracle JDBC 通道必需）+ 备份工具离线包。
2. **部署后自检**：`python scripts/check_offline.py` —— 五层检查（Python 依赖 / JDBC jar / JVM / dmPython / 外部工具），缺失项给出处置指引。
3. **备份工具**：仅支持离线包上传安装（备份插件页 SFTP 上传），不依赖在线源。

---

## 外部 API 调用（对外能力：备份 / 恢复）

「接口对接中心 → **对外能力（备份 / 恢复）**」把备份与恢复**对外开放**，配置只有三件事：
**一个地址** + **一个请求头** + **两个能力开关**。不需要签名算法，不需要 AppKey/Secret 配对。

### 三步接入

1. 页面点「**一键生成**」拿接入密钥（明文只显示一次，平台只存哈希）；
2. 勾选「允许第三方触发备份」（**恢复默认关闭**，避免误覆盖生产库）；
3. 用下面的 curl 打通：`ping → tasks → backup → 轮询记录`。

### 端点（7 个）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/open/v1/ping` | 连通性 + 当前能力开关自检 |
| GET | `/api/open/v1/tasks` | 可执行任务列表（id/名称/库型/模式/上次结果/来源库） |
| POST | `/api/open/v1/backup` | 触发备份 `{task_id 或 task_name, backup_type: full/incremental}` |
| GET | `/api/open/v1/records?task_id=` | **按任务查最近备份结果**（备份是异步入队，这是正确轮询口） |
| GET | `/api/open/v1/records/{id}` | 查单条备份结果 |
| POST | `/api/open/v1/restore` | 触发恢复 `{record_id, target_db, target_host_id 或 target_host…}` |
| GET | `/api/open/v1/restores?record_id=` | 查恢复进度/结果 |

统一返回 `{"ok":true,...}` / `{"ok":false,"error":"..."}`；备份与恢复都是 **202 + poll 地址**。

### 调用示例

```bash
BASE=http://<服务器IP>:8080/api
TOKEN="<一键生成的那串密钥>"

# 1) 连通性
curl -s -H "Authorization: Bearer $TOKEN" $BASE/open/v1/ping

# 2) 有哪些任务可跑
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/open/v1/tasks"

# 3) 触发全量备份（异步）
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_id":1291,"backup_type":"full"}' $BASE/open/v1/backup
# → {"ok":true,"accepted":true,"queue_id":34,"poll":"/api/open/v1/records?task_id=1291&limit=1"}

# 4) 轮询结果
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/open/v1/records?task_id=1291&limit=1"

# 5) 触发恢复（需先开启「允许触发恢复」）
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"record_id":717,"target_db":"e2e_restore"}' $BASE/open/v1/restore
```

> 内部管理 API（`/api/tasks`、`/api/records` 等，见下方历史示例）仍然可用且更全，
> 适合深度集成；对外 Open API 是面向第三方系统的**稳定子集**，字段精简、行为可预期。

<details>
<summary>历史内部 API 示例（Bearer Token，功能更全）</summary>

```bash
TOKEN="bk_xxxxxxxx"
curl -s -H "Authorization: Bearer $TOKEN" http://<服务器IP>:8080/api/tasks
curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"backup_type":"full"}' \
  http://<服务器IP>:8080/api/tasks/22/run
curl -s -H "Authorization: Bearer $TOKEN" "http://<服务器IP>:8080/api/records?limit=10"
curl -s -X POST -H "Authorization: Bearer $TOKEN" http://<服务器IP>:8080/api/inspection/run
curl -s -X POST -H "Authorization: Bearer $TOKEN" http://<服务器IP>:8080/api/sync-tasks/9/precheck
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"plan_id":1}' http://<服务器IP>:8080/api/migration/run
```

</details>

---

## Docker 部署（含离线运行）

### ⭐ 标准启动命令（**每次升级都用这一条，不要改容器名/镜像名**）

```bash
docker pull ghcr.io/zhh9126/backup-platform:latest
docker run -d --name backup-platform -p 8080:8080 -v backup-data:/data \
  -e BACKUP_ROOT=/data/backups --restart unless-stopped \
  ghcr.io/zhh9126/backup-platform:latest
```

> **镜像名 = 你 pull 的那个完整名字**（`ghcr.io/zhh9126/backup-platform:latest`）。
> `aidbm:x.y.z` / `aidbm:latest` **只存在于两种场景**：① 本机自己 `docker build`；
> ② 离线包 `docker load` 之后。**`docker pull` 不会产生 `aidbm:*`**，所以
> `docker run ... aidbm:latest` 必然报 `Unable to find image 'aidbm:latest' locally`。
> 想用短名启动就先补别名：`docker tag ghcr.io/zhh9126/backup-platform:latest aidbm:latest`。
> 一个镜像多名字很正常，`docker images` 看实际 tag 再敲命令，别凭记忆写。

> **v4.2.0 离线镜像**：`aidbm_4.2.0_full_offline.tar.gz`（Docker save + gzip 产物，**约 1.9G**，附 `.sha256`）。
> 包内含 4 个 tag（`aidbm:4.2.0` / `aidbm:latest` / `ghcr.io/zhh9126/backup-platform:v4.2.0` / `ghcr.io/zhh9126/backup-platform:latest`），**工具链最全 + AI 模块**：MySQL 8.0.42 客户端+mysqld、Percona XtraBackup 8.0.35 与 2.4、mariabackup、mongodump/mongorestore 100.9.4、redis-cli、OpenJDK 17 与 JDBC 驱动全套。
> 导入：`docker load -i aidbm_4.2.0_full_offline.tar.gz`；
> 运行：`docker run -d --name backup-platform -p 8080:8080 -v /data/backup-platform:/data ghcr.io/zhh9126/backup-platform:v4.2.0`
> 镜像自带 `HEALTHCHECK`，`/login` 返回 200 即就绪；**镜像内已烘焙**全部备份/恢复工具
> （MySQL 一族客户端 + Percona XtraBackup 2.4/8.0 + mariabackup + mongodump/restore +
> JRE/JDBC 驱动），运行时零联网、零外部安装。

> v1.4.4 起镜像已内置全部运行依赖与备份工具（Python 原生驱动 / JDBC+JRE / xtrabackup / mariabackup 等），`docker run` 开箱即用，无需再外部挂载任何工具目录。

### 在线拉取（公网环境）

```bash
docker pull ghcr.io/zhh9126/backup-platform:latest        # 或指定版本 :v4.2.0
docker run -d --name backup-platform -p 8080:8080 -v backup-data:/data \
  -e BACKUP_ROOT=/data/backups --restart unless-stopped \
  ghcr.io/zhh9126/backup-platform:latest
```

> **镜像名就是拉取名**：`docker pull` 得到的镜像叫
> `ghcr.io/zhh9126/backup-platform:latest`（或 `:v4.2.0`），**不会**自动变成
> `aidbm:4.2.0` 之类的短名——`docker run aidbm:4.2.0` 会报
> `Unable to find image 'aidbm:4.2.0' locally` 然后去公网拉（离线/被墙就卡住）。
> 想用短名启动，先补一条 tag（同一镜像 ID，不改内容）：
>
> ```bash
> docker tag ghcr.io/zhh9126/backup-platform:latest aidbm:latest
> # 或指定版本：docker tag ghcr.io/zhh9126/backup-platform:v4.2.0 aidbm:4.2.0
> ```
>
> 用 `docker images` 看实际 tag 再决定 run 什么名字；版本号以**容器内
> `config.PLATFORM_VERSION` 与登录页页脚**为准，不要按记忆猜。

### 服务端环境自检（部署后先跑一遍）

```bash
python tools/check_env.py
# 一键核对：Python 直连驱动（8 项）/ JDBC 驱动包 / JRE，输出缺失项与离线安装指引
# 按"服务端集中安装、客户端零安装"设计，所有数据库驱动都在镜像内预装
```

### 国内加速

```json
// /etc/docker/daemon.json
{"registry-mirrors": ["https://docker.m.daocloud.io", "https://dockerproxy.com"]}
```

> **离线交付包版本说明**：当前交付包 **`aidbm_4.2.0_full_offline.tar.gz`**（约 1.9G，gzip 压缩完整镜像，
> 含全部运行依赖与备份工具 + AI 模块；随包 `.sha256` 校验文件，导入前可 `sha256sum -c` 核对）。
> 包内已带 **4 个 tag**：`aidbm:4.2.0` / `aidbm:latest` /
> `ghcr.io/zhh9126/backup-platform:v4.2.0` / `ghcr.io/zhh9126/backup-platform:latest`，
> `docker load` 后**用任意一个名字都能启动**（不必再手动 `docker tag`）。
> **历史产物保留策略**：每个离线包约 1GB+，发布流程在新包产出后清理历史版本包，
> **git tag 一律保留**，旧版本仍可用源码回溯，需要旧离线包请在清理前自行归档。

### 离线导入

```bash
# 交付包：aidbm_4.2.0_full_offline.tar.gz（gzip 压缩的完整镜像，含全部运行依赖与备份工具）
sha256sum -c aidbm_4.2.0_full_offline.tar.gz.sha256     # 可选：先核对完整性
docker load -i aidbm_4.2.0_full_offline.tar.gz

# 导入后确认镜像名（离线环境不会自动去公网拉取）
docker images | grep -E 'backup-platform|aidbm'
# 应看到 4 个 tag 指向同一 IMAGE ID，任选其一启动即可（全程零联网）：
docker run -d --name backup-platform -p 8080:8080 -v backup-data:/data \
  -e BACKUP_ROOT=/data/backups --restart unless-stopped \
  ghcr.io/zhh9126/backup-platform:latest
```

> 离线包内 `aidbm:4.2.0` 与 `ghcr.io/zhh9126/backup-platform:v4.2.0` 是**同一个镜像 ID**
> 的不同名字，用哪个都行；但**在线 pull 只会有 ghcr 名**，请按标准命令走。
> 若包内只有一个 tag（自己 `docker save` 时没打齐），才需要手工补：
> `docker tag aidbm:4.2.0 aidbm:latest`。

> 若遇到 `Unable to find image 'xxx' locally` 后跟着
> `Get "https://registry-1.docker.io/v2/": context deadline exceeded`，
> 说明**启动命令用的镜像名不在包内 tag 里**（Docker 找不到本地镜像就会去公网），
> 不是包损坏。先 `docker images` 查实际 tag，或补一条：
> ```bash
> docker tag aidbm:4.2.0 aidbm:latest
> ```

自行导出（有网机器上**先打齐 tag 再 save**，否则包内只带单个 tag）：

```bash
docker pull ghcr.io/zhh9126/backup-platform:v4.2.0
docker tag ghcr.io/zhh9126/backup-platform:v4.2.0 ghcr.io/zhh9126/backup-platform:latest
docker tag ghcr.io/zhh9126/backup-platform:v4.2.0 aidbm:4.2.0
docker tag ghcr.io/zhh9126/backup-platform:v4.2.0 aidbm:latest
docker save ghcr.io/zhh9126/backup-platform:v4.2.0 ghcr.io/zhh9126/backup-platform:latest aidbm:4.2.0 aidbm:latest | gzip > aidbm_4.2.0_full_offline.tar.gz
gzip -t aidbm_4.2.0_full_offline.tar.gz    # 必须输出 OK，否则包被截断不可交付
sha256sum aidbm_4.2.0_full_offline.tar.gz > aidbm_4.2.0_full_offline.tar.gz.sha256
```

### 磁带库 / 可移动介质接入（离线容器部署）

镜像已内置 `mt-st`（`mt`）、`mtx`、`lsscsi`、`sg3-utils`、`tar`，运行时零安装。
真实设备要**先在宿主机识别，再透传给容器**；无硬件时可用目录模拟目标做全流程演练。

**1) 物理连接与系统识别（宿主机）**：SAS/FC 接 HBA 并做 Zoning，iSCSI 配 Initiator/Target；
建议先启动带库再启动服务器，避免识别顺序问题。确认 HBA 驱动正常后扫描 SCSI 总线：

```bash
rescan-scsi-bus.sh                                   # sg3_utils 提供
# 或：for h in /sys/class/scsi_host/host*; do echo "- - -" > "$h/scan"; done
lsscsi -g | grep -E 'tape|mediumx'
# [1:0:0:0] mediumx ATL 1500 3.01  /dev/sch0 /dev/sg2   ← 机械手，mtx 用 /dev/sg2
# [1:0:0:1] tape    HP  Ultrium    /dev/st0  /dev/sg3   ← 磁带机，写入用 /dev/nst1
dmesg | grep -i scsi                                 # 未识别时查内核日志
```

> `mtx` 只作用于 **generic SCSI `/dev/sgN`**，`/dev/sch0` 不是它的目标。
> 优先使用 udev 持久化命名 `/dev/tape/by-id/...-nst`，避免 `/dev/nst0` 在重启/换 HBA 后漂移；
> 写入必须用**非回绕**设备，否则每段 tar 结束自动倒带覆盖前一段。

**2) 验证设备与控制（宿主机）**：

```bash
mtx -f /dev/sg2 status        # Storage Changer ... 2 Drives, 10 Slots；含槽位/条码
mt  -f /dev/nst0 status       # 确认 ONLINE、未 WR_PROT
mt  -f /dev/nst0 rewind && tar cvf /dev/nst0 /etc/hostname \
  && mt -f /dev/nst0 rewind && tar tvf /dev/nst0
```

> 读写测试会覆盖磁带内容，仅在空白/可废弃介质上执行。

**3) 让容器访问设备**：`--device` 同时创建设备节点并放行设备 cgroup，
单纯 `-v /dev:/dev` 会被 cgroup 拦截。

```bash
docker run -d --name backup-platform -p 8080:8080 \
  --device /dev/tape/by-id/scsi-XXXX-nst:/dev/tape/by-id/scsi-XXXX-nst:rwm \
  --device /dev/sg2:/dev/sg2:rwm \
  -v /opt/backup-platform/data:/data \
  -e BACKUP_ROOT=/data/backups -e TZ=Asia/Shanghai \
  ghcr.io/zhh9126/backup-platform:latest
```

离线安装脚本支持 `TAPE_DEVICES="/dev/tape/by-id/scsi-XXXX-nst /dev/sg2" ./install.sh`，
自动生成 compose 的 `devices:` 段；未设置时零影响。

**4) 平台侧配置**：「存储管理 → 磁带库」填设备节点、机械手 `/dev/sgN`、
流式块大小（LTO 建议 256KB 对齐，减少 shoeshining）、暂存目录、单盘容量上限。
「磁带库」页可查看设备识别与容器接入就绪度、读取 `mtx status` 库存（槽位/驱动器/条码）、
装载/卸载、介质出库（气隙保管）/归库/退役、写入目录与写后校验。

**工程口径**：同一设备写入按独占锁串行（防分层复制与池复制双线程 `rewind/eod` 互踩），
大块流式 `tar`；目录模拟模式写后立即回读比对 sha256，真实带库写后校验走显式「校验」
作业（自动全带 rewind 扫描会扰动带位，故不默认自动执行）。顺序介质不支持随机删除，
到期清理遇到删不掉的介质会**保留元数据并告警**，不产生无人知晓的孤儿副本。

**诚实边界**：仓库内为目录模拟带库的完整自动化验证（写/列/回迁/校验/台账/退役），
**尚无真实磁带库、机械手、多驱动并行、LTO WORM 介质的真机验证报告**；
现场首次接入请先用上述 1–2 步核验设备，再以小额测试备份走一遍平台全链路。

### 运行

```bash
docker run -d --name backup-platform \
  -p 8080:8080 \
  -v backup-data:/data \
  -e BACKUP_ROOT=/data/backups \
  --restart unless-stopped \
  ghcr.io/zhh9126/backup-platform:latest
```

> 离线环境请用**固定版本 tag**（如 `ghcr.io/zhh9126/backup-platform:v4.2.0`，
> 不要用 `:latest` 指代"从公网拉最新"）。
> 离线包内的 `aidbm:4.2.0` / `aidbm:latest` 与上面这个镜像名指向**同一个镜像 ID**，
> 替换使用完全等效；但在线 `docker pull` 只会产生 ghcr 名。

> **备份文件存在哪？** 镜像默认把备份产物写到容器内 `/data/backups`（布局 `<该路径>/<数据库类型>/<任务ID_任务名>/`）。
> **必须把 `/data` 挂载到宿主机持久化卷**，否则备份会写进容器可写层（`docker inspect` 的 UpperDir 里能看到，重建容器即丢失）。
> 平台「备份存储管理」页顶部的**本地备份存储位置**卡片会显示实际路径、磁盘用量与持久化风险提示，并支持在线修改（界面配置优先级高于环境变量，重启后仍生效）。

### 升级（旧版本 → 新版本）

```bash
# 1. 导入新版本镜像（把交付包拷入离线机器）
docker load -i aidbm_4.2.0_full_offline.tar.gz

# 2. 停止并删除旧容器（备份数据在 backup-data 卷中，不受影响）
docker stop backup-platform
docker rm backup-platform

# 3. 用新版本镜像启动（命令与首次部署完全一致，仅换镜像 tag）
docker run -d --name backup-platform   -p 8080:8080   -v backup-data:/data   -e BACKUP_ROOT=/data/backups   --restart unless-stopped   ghcr.io/zhh9126/backup-platform:v4.2.0

# 4.（可选）删除旧版本镜像释放空间
docker rmi ghcr.io/zhh9126/backup-platform:v4.2.0
```

> 升级不丢数据：元数据库、备份产物、日志都在 `backup-data` 卷（`/data`），
> 换容器不影响。**删除旧镜像前确认容器已停止并移除**，否则会报
> `conflict: unable to remove ... container is using`。

### 卸载

```bash
# 1. 停止并删除容器
docker stop backup-platform
docker rm backup-platform

# 2. 删除镜像
docker rmi aidbm:4.2.0

# 3.（谨慎）删除数据卷 —— 会清掉全部备份产物与元数据，操作前务必
#    先把备份文件拷贝转移！
docker volume inspect backup-data      # 先查看卷在宿主机的实际位置
docker volume rm backup-data           # 确认不再需要数据后再执行
```

> 卷的实际宿主机路径可用 `docker volume inspect backup-data`（Mountpoint 字段）查看，
> 离线环境建议直接从该目录 tar 备份后再做删除操作。

### Docker Compose（推荐生产）

```yaml
services:
  backup-platform:
    image: ghcr.io/zhh9126/backup-platform:latest
    ports: ["8080:8080"]
    environment:
      - BACKUP_ROOT=/data/backups
    volumes:
      - ./data:/data          # 元数据库 / 备份产物 / 日志统一持久化
    restart: unless-stopped
```

### 手动构建镜像

```bash
docker build -t backup-platform:local .
```

---

## 配置

| 环境变量 | 说明 | 默认 |
|---|---|---|
| `WEB_HOST` / `WEB_PORT` | 监听地址 / 端口 | `0.0.0.0` / `8080` |
| `BACKUP_ROOT` | 备份产物根目录（界面「备份存储管理 → 本地备份存储位置」可实时修改并持久化，**界面配置优先级更高**） | `./backups` |
| `SCHEDULER_ENABLED` | 是否启用定时调度 | `true` |
| `DEFAULT_RETENTION_DAYS` / `DEFAULT_RETENTION_COUNT` | 默认保留天数 / 份数 | `30` / `50` |
| `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL` | AI 智能体模型端点（不可达时自动本地兜底） | 见 `config.py` |

---

## 支持的数据库与所需客户端

> 以下工具装在**数据库服务器**上即可（数据库自带），平台经 SSH 远程执行并动态发现工具路径；平台机自身装有客户端时也可本机执行（零安装回退）。

| 数据库 | 备份 | 恢复 | 说明 |
|---|---|---|---|
| MySQL / MariaDB | mysqldump、xtrabackup | mysql、xtrabackup | 密码经临时选项文件注入；物理恢复在平台侧 prepare + 临时实例校验 |
| PostgreSQL | pg_dump、pg_basebackup | pg_restore / psql | PGPASSWORD 环境变量传密码 |
| Oracle | expdp / RMAN | impdp / RMAN | 数据泵 DIRECTORY；RMAN 支持增量 |
| Kingbase 金仓 | sys_dump、sys_basebackup | sys_restore / ksql | 兼容 PG 协议，默认端口 54321 |
| openGauss / 磐维 | gs_dump、gs_basebackup | gs_restore / gsql | 兼容 PG 协议族，默认端口 26000（磐维 12800）；sha256 认证须 `-W` 显式传密，`gs_dump` 进度输出走落盘文件防污染 |
| DM 达梦 | dexp、disql(联机 BACKUP) | dimp、dmrman(PITR) | 原生驱动缺失时自动降级 JDBC 通道（驱动随包） |
| SQL Server | 逻辑：JDBC 免 SSH（纯 1433）；物理/差异/日志：sqlcmd BACKUP DATABASE（SSH） | sqlcmd / JDBC 逻辑回放 | 双通道二选一；**2005 兼容**：元数据走 `INFORMATION_SCHEMA`/`sys.*`，不依赖 2008 才有的 `sp_columns_100`；SQLCMDPASSWORD 注入 |
| Redis | redis-cli --rdb | （替换 rdb + 自动重启） | REDISCLI_AUTH 传密码 |
| MongoDB | mongodump | mongorestore | --archive 流式拉回 |
| Neo4j | neo4j-admin database dump / backup、APOC 导出 | neo4j-admin database load / restore、apoc.import.* | 三通道：离线 dump、企业版在线 backup（不停机、可增量）、APOC 在线导出（Cypher/JSON/CSV）；默认端口 7687 |
| 瀚高 HighGo / 优炫 UXDB | 复用 PG 工具族（pg_dump/pg_basebackup） | pg_restore / psql | PG 内核国产库，按协议兼容层接入，默认端口 5866 / 5432 |
| TiDB / OceanBase / GreatDB / GoldenDB | 复用 MySQL 工具族（mysqldump） | mysql | MySQL 协议兼容层；分布式存储层物理备份如实拒绝（xtrabackup 不适用于分布式层） |
| GaussDB / Vastbase | 复用 PG 工具族 | 复用 PG 工具族 | 协议兼容层接入 |
| 向量库 Qdrant / Chroma | 快照导出 | 集合级恢复 | 向量数据备份/恢复（v2.0.0 起版） |
| 群晖 NAS（Synology） | 群晖备份通道 | 恢复 | NAS 数据保护场景 |
| 通用 JDBC 兜底 | JDBC 元数据 + SELECT 导出 | INSERT 回放 | 长尾库型无 CLI 时的通用通道（Db2/ClickHouse 等），仅保证同方言恢复 |

> **诚实边界（协议兼容层引擎）**：瀚高 / 优炫 / TiDB / OceanBase / GaussDB / Vastbase / GreatDB / GoldenDB 为**协议兼容层接入**（复用 PG/MySQL 引擎与工具族），**未逐库真机验证**；现场首次使用请先跑「预检 + 小库备份」确认。向量库、Redis、MongoDB 不支持增量（`supports_incremental=False`，如实回退全量）。

### 虚拟机备份支持矩阵（/vm）

| 虚拟化平台 | 接入方式 | 备份通道 | 增量能力 | 克隆新 VM |
|---|---|---|---|---|
| Proxmox VE | HTTPS API（账号密码 / API Token） | `vzdump`；PBS 存储时走 PBS 备份 | 备份存储为 PBS 时支持块级增量，否则按全量执行（如实说明，不伪造增量） | 支持（可隔离网络、改 MAC、自动开机、TTL 自动销毁） |
| KVM / libvirt | SSH + `virsh` | 快照/检查点 + 磁盘镜像导出 | 支持增量（`virsh backup-begin` 可用时） | 支持 |
| VMware ESXi | SSH + `vim-cmd` | 关机/快照后打包 VM 目录（vmdk） | 依赖快照链，不支持时回退全量 | 支持 |
| Hyper-V | SSH + PowerShell | `Export-VM` / 检查点导出 | 依赖检查点，不支持时回退全量 | 支持 |

> **诚实边界**：oVirt / OpenStack / XenServer 三个 provider 仅实现**控制面（探活 + 资产发现）**，数据面备份未真机验证、**明确不支持备份**；ESXi/Hyper-V 无块级变更跟踪（CBT）时如实回退全量。KVM/libvirt 通道已真机端到端验证（外部快照 → blockcommit 回切业务无停机）。

设计要点：**不新建平行调度体系**——每台受保护 VM 对应一条 `backup_tasks(db_type='vm')`，复用平台调度、保留策略、三级存储、生命周期与告警；恢复点（PIT）单独建链（全量 / 增量 / 合成全量），支持按时间点选择还原，并可对恢复点做自动恢复验证（拉起隔离 VM 后销毁）。

**数据迁移/同步连接通道**：原生 Python 驱动优先（pymysql / psycopg2 / oracledb thin），JDBC 兜底（驱动 jar 随包，达梦/金仓/Oracle 全覆盖）。部署后运行 `python tools/check_env.py` 一键自检（服务端集中安装、客户端零安装）。

**以上不是上限——数据库类型可插拔**：除内置引擎外，可在「数据库类型」页界面新增任意一种数据库（GaussDB / OceanBase / TiDB / 自研库等），只需提供备份/恢复脚本模板与能力声明，即可获得与内置引擎**完全相同的**调度、保留策略、三级存储、重删、告警与恢复校验能力；脚本经 SSH 在数据库服务器执行，**客户端零安装**约束不变。

---

## 使用说明（导航结构）

- **概览**：仪表盘（任务数、累计备份体积、成功失败统计、四维健康度、近 7 天趋势）
- **备份管理**：数据库备份、文件备份、对象存储备份（MinIO / OSS / COS / S3 兼容）、NAS 备份、网络设备备份、操作系统备份、虚拟机备份（PVE / KVM / ESXi / Hyper-V）、容器/K8s 备份、AI 模型备份、存储管理（三级存储 + 合成全量）、备份策略、实时备份（CDC / PITR）、卷级持续保护（CDC / IO 级 CDP 双模式）
- **数据恢复管理**：数据恢复、数据库恢复、文件/NAS恢复、对象存储恢复、虚拟机恢复、操作系统恢复、AI 大模型恢复、恢复校验、特殊恢复、数据对比
- **记录**：备份记录、恢复记录
- **灾备管理**：数据迁移、数据同步、克隆服务（含「恢复到异机」）、容灾总览 / 链路 / 一键切换 / 巡检 / 切换演练 / 恢复剧本
- **运维监控**：运维运营分析、任务巡检、任务监控、报表中心、智能告警、数据价值挖掘（含 SQL 导出）、AI智能助手
- **系统设置**：系统参数、数据安全、接口对接中心（含**对外能力：备份/恢复**）、Agent管理（含**版本与自动升级**）、备份插件、用户管理、系统日志
- **右上角通知中心**：所有备份/恢复终态自动入箱，未读角标、已读/未读、点击跳转对应记录

> 菜单按当前账号权限自动收敛：`viewer` 仅见只读入口，`operator` 不见系统设置 / 用户管理 / 数据库类型，`admin` 全量可见。

典型操作：

1. **数据库备份**：在「数据库备份」新建任务，填写连接、备份类型、调度、保留策略与存储目标。
2. **文件备份**：在「文件备份」先纳管远程主机，再建文件任务（支持多源路径）；全量生成 `*_full.tar.gz`，增量基于源快照仅打包变化文件；大文件自动走传输级 CDC 分块去重（只传变化块），稀疏文件/硬链接/空目录等形态保真。
3. **数据同步**：新建同步任务（源/目标连接 + 表 + 字段映射 + 写入模式 + 同步模式），运行前自动执行迁移前预校验，也可点「预检」单独查看报告。
4. **数据对比**：在「数据对比」新建对比任务（源/目标连接 + 表清单，支持跨名映射），报告逐行展示差异定位与修复指引。
5. **数据库部署**：在「数据库部署」上传安装包，选择目标主机一键部署，实时查看安装日志。
6. **克隆服务**：选择备份记录一键克隆（免审批直通），就绪后展示连接串，到期自动销毁。
7. **恢复校验**：配置策略定期对最近成功备份做可恢复性校验，查看报告与成功率 KPI。
8. **巡检**：点击"立即巡检"或配置定时巡检，查看 pass/warn/fail 明细。
9. **AI 智能体**：对话式助手支持查询任务/记录/存储用量、执行备份/巡检（需确认）、知识库问答。
10. **新增数据库类型**：在「数据库类型」页点「新增」，填 `db_type` / 显示名 / 默认端口与 7 个脚本模板（可从内置模板复制改），保存后到「数据库备份」新建任务即可选到该类型；右上「测试」可先做远端连通性验证。
11. **新增用户**：在「用户管理」页点「新增用户」，选角色（admin / operator / viewer）并勾选附加权限；保存后该用户登录即按权限看到对应菜单。

---

## 生产部署建议

- 使用 `gunicorn` 运行：`gunicorn -w 2 -b 0.0.0.0:8080 run:app`
- 元数据 SQLite 建议定期备份（`instance/meta.db`）
- 备份产物目录与数据库服务器网络隔离，配置三级存储异地容灾
- 离线环境部署完成后**首先运行** `python scripts/check_offline.py` 自检

## 安全说明

- 密码 AES 加密存储（元数据库中不含明文）
- 备份密码通过临时选项文件 / 环境变量注入，不出现在命令行（防 ps 泄露）
- 平台登录密码 PBKDF2-HMAC-SHA256 加盐哈希（20 万次迭代），元数据库不存明文
- 多用户权限双层校验：菜单按权限隐藏 + API 层 `permission_required()` 强制校验（前端绕过仍 403）
- 可插拔适配器脚本模板不落明文密码：敏感参数经 `${PLATFORM_PARAM_*}` 环境变量注入
- API Token 仅存哈希；会话 Cookie HttpOnly
- 默认账号请立即修改（首登会标记 `must_change_password`）；生产环境建议限制来源 IP

## 更新日志

### v4.2.0（2026-12-04）

> 本版主线：**国产私有云虚拟化平台接入**（华为 / 深信服 / 新华三），以及一个影响
> 所有 REST 型 Provider 的地址解析缺陷修复。

- **新增三家国产私有云 Provider（控制面）**：华为 FusionCompute、深信服 HCI / aCloud、
  新华三 CAS / UIS。三者都是「登录换 token 或 cookie，再调业务接口」的会话式 API，
  与 PVE / ESXi 的凭据式调用形态不同，因此抽出通用基类 `SessionAuthRestProvider`
  统一处理登录握手、会话透传与候选路径探测。
  - 华为：`POST /service/session`（密码 **sha256** 后提交）→ `X-Auth-Token` →
    `/service/sites` → `{site}/vms`，REST 端口 **7443**（不是 Web 的 8443）。
  - 深信服 `/vapi/extjs`：主机分组的两层结构自动拍平，Session Cookie 透传。
  - 新华三 `/api/v1` + JSESSIONID：该平台**没有 URL 版本路由**、跨版本存在隐性断裂，
    因此按候选路径逐个探测并锁定命中项。
- **端点现场可覆盖**：三家接口路径都存在版本差异，失败时不再只说一句「连接失败」，
  而是列出**每个候选路径的 HTTP 状态**（401=账号密码、403=权限、404=版本路径差异），
  并提示用 `extra_config` 的 `api_base` / `session_path` / `list_path` / `auth_mode`
  就地覆盖，**不需要改代码**。
- **修复 REST 型 Provider 取不到连接地址的缺陷**：`vm_hypervisors` 表只有 `endpoint`
  列，而 Provider 取的是 `host`/`port` 字段，导致界面填的地址根本读不到。现在支持
  `10.0.0.1` / `https://10.0.0.1` / `https://10.0.0.1:8443` / `admin@ip:443` /
  `https://host/path` 五种形态，缺端口时按平台补默认值。
- **能力边界如实呈现**：三家均为 `data_plane=False`，能力矩阵显示「仅纳管」，
  备份/恢复调用直接拒绝并说明原因——快照/导出/克隆参数尚无真机环境，不写假支持。
- 验证：12 条 Provider 契约单测（mock 严格按公开资料构造响应）+ 13 项端到端
  （真实走平台 HTTP 接口：纳管探活 → 资产发现返回中文名/CPU/内存/电源状态 →
  能力矩阵标注 → 清理）+ VM 域 53 项回归全绿。
- 诚实边界：华为依据公开接口资料、深信服依据社区实测结构、新华三依据公开资料，
  **三家均未真机验证**；深信服与新华三的登录端点需现场核对（失败信息会直接指出
  该覆盖哪个配置项）。浪潮 InCloud Sphere / ZStack 仍未接入。
### v4.1.5（2026-12-04）

> **本次标准启动命令（与历史版本完全一致，只换 tag）**：
>
> ```bash
> docker pull ghcr.io/zhh9126/backup-platform:latest
> docker run -d --name backup-platform -p 8080:8080 -v backup-data:/data \
>   -e BACKUP_ROOT=/data/backups --restart unless-stopped \
>   ghcr.io/zhh9126/backup-platform:latest
> ```
>
> 容器名固定 `backup-platform`；镜像名固定用 **pull 下来的完整名**。
> `aidbm:*` 只有本地构建或离线包 `docker load` 后才有，直接 `docker run aidbm:latest`
> 必然 `Unable to find image ... locally`（老问题，已在本版 README 全面纠正）。

- **恢复校验新增「自动恢复测试」**：此前校验只查产物、要人工去克隆页建好副本才能做实启
  验证，报告长期停在"部分通过（没有就绪隔离副本）"。现在策略可开**自动恢复测试**
  （`auto_restore_test`，默认开启）：没有就绪副本时自动用最新备份拉起演练副本 →
  等待就绪（上限 `auto_test_timeout_min`，默认 30 分钟）→ 实启查询校验 →
  **自动销毁**演练副本，报告升级为 `runtime` 级"通过"；起不来/查询失败则如实判
  `failed` 并给出根因，且副本照样清理不留残留。定时策略与「立即校验」都生效。
  报告列表会显示"自动恢复测试（演练副本已清理）· 等待 Ns"。
- 真机验证：真实 MySQL 业务库备份 → 自动拉起演练副本（5s 就绪）→ 实启查询通过 →
  自动清理，报告 `success/runtime`；关闭开关后回到 `partial`（不擅自拉起克隆）。

### v4.1.4（2026-12-04）

- **整机/操作系统备份不再被 7200s 硬超时砍死**：现场"已收 7.9 GB 仍在正常打包"被判
  「SSH 命令超时（7200s）」失败。现在总时长默认**不限**（`OS_BACKUP_TIMEOUT_SEC`，
  0 = 不限），改由**停滞判定**兜底（`OS_BACKUP_IDLE_TIMEOUT_SEC`，默认 900s 无任何
  数据/心跳才失败）；流式通道新增进度回调，每 20s 把「已收 X / 速率」写回备份记录，
  运行中即可见进度；超时/停滞的失败信息明确告知**断点已保存、重试从断点继续**，
  并提示排查阻塞源（网络挂载/FIFO/设备节点）或改用块级模式。
- **AI 模型「不可达」诊断与状态纠偏**：①徽章不再显示孤立的"不可达"，改为
  「已连通 / 上次测试失败（含时间、原因、实际请求 URI）/ 已启用（未验证）」，
  保存模型配置会清除陈旧测试结论；②**内网端点默认直连**——系统若配了
  `HTTP_PROXY/HTTPS_PROXY`，内网大模型端点（如 `http://moma.hq.cmcc/…`）常被代理
  拦截，正是"同一配置其他机器可用、这台不可达"的根因；外网 https 仍走系统代理，
  设置页新增「内网端点直连」开关可关；③网络类报错会点名系统代理并给出下一步。
- **RAG 知识库备份/恢复真机回归**：在真实 Qdrant 1.20.3 + 真文件目录上完成 31 项
  断言（探测/基线/快照备份与远端清理/快照恢复到新 collection/文档本地与跨主机恢复
  sha256 全等/恢复前漂移 409 拦截/恢复后 verify 如实报告偏差），全部通过。

### v4.1.3（2026-12-03）

- **网络设备配置备份三处现场修复**：①编辑设备时密码留空点「测试 SSH 连接」被误报
  "认证失败"——现在自动回退使用该设备/令牌已保存的凭据（表单重填则以表单为准）；
  ②华为/H3C 的 `---- More ----` 分页没关导致配置**只抓到第一屏**（页面预览与下载都
  残缺）——采集器现在自动翻页、产物不再残留分页提示符，没配关闭分页命令时按厂商
  预设兜底，真到上限时在产物里明确标注"可能不完整"（不静默截断）；已抓残的旧备份
  无法补救，**请重新备份一次**；③配置弹窗「复制到剪贴板」在 HTTP 环境报
  `Cannot read properties of undefined (reading 'writeText')`——统一走剪贴板降级链。
- **Docker 在线拉取说明纠偏**：`docker pull ghcr.io/zhh9126/backup-platform` 得到的
  镜像名就是拉取名，不会自动变成 `aidbm:x.y.z`——README 明确 `docker run` 应用拉取
  名（或先 `docker tag` 补短名），避免 `Unable to find image` 后卡在公网拉取。

### v4.1.2（2026-12-02）

- **克隆服务新增「直连克隆」+ 执行日志**：可以不先做备份，直接把某个数据库任务当前数据
  抓一份即时快照再拉起克隆库（`POST /api/clone` 传 `task_id`）；克隆全过程（申请 → 即时
  快照 → 拉起 → 就绪/失败）逐步写入 `clone_logs/<id>.log`，列表「日志」按钮**任何状态
  都可用**（进行中可看进度、失败可查根因、成功后留档）；老请求没有日志文件时回退显示
  当时备注并标注来源，不再是一片空白。
- **块级整机备份支持远程主机（SSH / 已装 Agent 两种通道）**：此前只允许本机/直连，
  远端一律拒绝（"块级整机备份当前仅支持本机/代理直连"）。现在远端走**流式入库**——
  远端 `tar -cf -` 直出 stdout，平台边收边做内容定义分块去重，被保护主机不落任何临时
  产物、平台也不留整份归档（大目录/整机不会把任一端磁盘写满）。恢复时平台按清单重组
  归档后推到目标机用自带 `tar` 解包（目标机零安装）。真机 171 实测：3.0MB 目录 →
  3 个新块 → 恢复到 `/tmp/blk_e2e_restore`，中文文件名/内容与 3MB 二进制 SHA256 硬核对一致。
- **本机块级整机备份"一直在 running 没反应"**：整机 30GB 级别按实测 4.9MB/s 需要
  约 2 小时，此前**没有任何进度**（永远显示"已处理 0 个文件"）。现在每完成一个成员、
  大文件每 32MB 把「已处理 N/M 个成员 · 已读 X GB」写回记录；提交时就返回源体积与
  预计耗时。另加两处护栏：①整机源覆盖到平台自身备份目录/块存储时自动排除（避免把
  备份再备份一遍）；②启动清道把进程重启后僵尸停在 `running` 的 OS 备份记录/块级作业
  修正为 failed（附中断原因），不再永远转圈。
- **操作系统备份记录支持删除**：记录行新增删除按钮（默认只删台账、归档保留；
  二次确认可同时删除归档或块级作业台账，带路径护栏——只允许删平台备份目录内自己
  生成的产物）。
- **卷级持续保护「立即抓一个恢复点」改后台执行**：整卷读取+分块原来是同步 HTTP 请求，
  几百 GB 必然被浏览器/反代超时掐断（现场：点了没反应，最后报错，也没有详细日志）。
  现在立即返回 202「已开始捕获」，页面状态列显示「捕获中 · 已读取 X GB（N%）」，
  失败原因写入卷记录的 `last_error` 并落系统日志（页面常驻显示）。
- **保护策略「启用策略」保存后仍显示已停用**：`enabled` 被 `_normalize_policy_payload`
  误搬进 `backup_strategy` JSON，策略表的开关永远存不进去（弹窗再打开也是未勾选）。
  修复后 PUT `{"enabled":1}` → 回读为 True，列表状态与弹窗勾选一致。

### v4.1.1（2026-12-01 热修）

- Windows 远程安装真机三轮修复：①PS5.1 在 `$ErrorActionPreference=Stop` 下把 schtasks 的
  stderr 转终止性错误（首次安装任务不存在即 rc=1）——schtasks 全部收敛到 `Invoke-Schtasks`
  封装；②跨行相邻字符串字面量（C# 风格）导致整脚本解析失败——改单行；③`Expand-Archive`
  按扩展名识别格式，临时包改 `.zip`；④脚本输出统一 UTF-8（平台侧诊断不再乱码）。
- 平台侧 PowerShell 输出解码 UTF-8 优先、GBK 回退。
- **192.168.1.24 真机验证通过**：便携包部署 → Agent 1.5.0 计划任务托管 → 探活/命令执行硬核对。

### v4.1.0（2026-12-01）

- **Windows Agent 全链路**：平台机可直接构建 Windows 便携包（embeddable Python + 编译字节码，
  目标机零安装零源码）；`/api/v1/agents/download?os=windows` 与远程一键安装（SSH → SFTP 推包 →
  计划任务 SYSTEM 托管 → 探活）全链路打通；SSH 连接失败按超时/拒绝/认证给出结构化中文指引。
- **占位清除（真实化）**：脱敏导出改为真实取数（源实例直连 SELECT 指定表 → 脱敏 → CSV）；
  异构转换不再产出假 manifest；AI 告警外部 ML 骨架拒绝假"低风险"结论；L3 可恢复性以真实
  恢复校验报告为证据；恢复向导扫描失败显式标注缓存清单。
- 另含 v4.0.0 之后工作区累积的全部修复与增强（克隆/流式直采/接口对接中心/插件目录等）。

### v4.0.0（2026-11-27 ~ 11-30）

> **状态如实标注**：本节改动**未提交 git、未打 tag、未构建镜像、未打进离线包**。
> 现网 `ghcr.io/zhh9126/backup-platform:v3.0.1` 与 `aidbm_3.0.1_offline.tar.gz` **不含**这些修复，
> 行为仍是旧版（大产物写客户机 `/tmp`）。要生效需重新构建镜像并交付。

- **主机磁盘保护（主题）**：备份/恢复的大产物统一改走「任务暂存目录」——不再写死 `/tmp`，
  tmpfs 自动规避、开写前空间预检（`need_bytes` 精确预算）、用后清理。逐点覆盖与未覆盖清单见
  [主机磁盘保护：暂存目录（stage）策略](#主机磁盘保护暂存目录stage策略)。
- **备份侧**：PG/金仓/openGauss 全实例逐库 dump、MySQL/MariaDB 全实例逐库 `.sql`（流式与旧 bytes 双通道）
  的工作目录改暂存目录；脚本首部补 `mkdir -p`（`mktemp -d` 不自建父目录，配置到未创建的挂载点会直接失败）。
- **恢复侧**：跨主机恢复（恢复包/解包目录/结束清理）、自定义脚本恢复（包与脚本落暂存目录并清理，
  此前永久留在 `/tmp`）、文件跨主机恢复链、Chroma 恢复、PG 系远端表级恢复、达梦 PITR 备份集、
  MySQL 物理恢复校验 prepare 目录、Redis 恢复临时 rdb（改数据目录旁同分区并删除）全部改暂存目录。
- **Oracle 非归档应急热备**：默认备份目录 `/tmp/hotcopy` → 任务暂存目录 `/hotcopy`（`extra.backup_dir` 仍优先）。
- **验证（真实库，非桩）**：MySQL 3307 全实例备份 104MB/67 成员、PG 5785 全实例 1.8MB/40 成员，
  工作目录均落在指定暂存目录、父目录自动创建、结束后暂存目录与 `/tmp` 均无 `bp_*` 残留；
  PG 全实例走**生产分发入口** `remote_db_dump_to_file` 实跑通过；跨主机恢复/自定义脚本恢复/文件链恢复
  以本机 SSH 通道真实执行（上传落 `bk_stage`、包已清理、数据解出正确）。
  回归 185 passed（含 remote_stage / custom_backup / file_transfer / stream_pool / mysql_pitr / restore_precheck 等域）。
- **未真机验证（不得视为已验收）**：MySQL 全实例**恢复**、Chroma 恢复、PG 表级恢复、达梦 PITR、
  Oracle 热备、MySQL 物理恢复校验、Redis 恢复——代码与回归已过，但未在真实库上复跑该通道。
- **仍写死 `/tmp`（未改造）**：`file.py` 跨主机恢复未填目标目录时默认 `/tmp/restore`（用户数据静默落 `/tmp`，
  计划改为强制显式指定）；Neo4j / 容器引擎默认 stage；PG 自定义格式恢复中转归档 `/tmp/bp_custom_rst_*.dump`；
  平台机本地临时包 `/tmp/xb_verify_*.tar.gz`。控制类小文件（cnf/socket/日志）保持 `/tmp`，不占容量。
- **后续计划**：把「resolve_stage_dir + ensure_remote_stage_ok + 日志」收成单一 `prepare_stage()` 助手替换
  现有多处各自调用（防漏点）；再按上表逐项清剩余 `/tmp` 落点并逐通道真机复跑。

### v4.0.0（2026-11-29，本次发布）

> 大版本：新增 9 项能力 + 一轮「少踩坑」治理。离线镜像 `aidbm:4.0.0-local`。

**新增能力**

- **站内通知中心**：所有备份/恢复终态自动入箱（`dedupe_key` 去重），右上角铃铛未读角标、已读/未读、点击跳转、分类筛选；`/api/notifications/*` 全流程 + 真机验证。
- **对外 Open API**（接口对接中心 → 对外能力）：`ping/tasks/backup/records/restore/restores` 共 7 端点 + **单个 Bearer 头**，备份/恢复异步 `202 + poll`；恢复能力**默认关闭**，页面三开关 + 一键生成密钥（平台只存哈希）。
- **Agent 版本检查与自动升级**：平台包版本 vs Agent 自报版本 → 一键/批量（复用**幂等部署**，自带备份目录与失败回滚）→ `off/manual/auto` + **维护窗口**（支持跨零点）+ 每批台数 + **依赖插件一并升级**（xtrabackup/percona/mariabackup）+ 升级历史；真机 1.4.0→1.5.0 耗时 7.8s，版本正确回填、不重复升级。
- **NDMP v4 控制面协议栈**（`core/ndmp_protocol.py`）：XDR 编解码、消息头/序号配对、`CONNECT_OPEN`、认证（NONE/PLAINTEXT/MD5）、`CONFIG_*` 设备画像、`TAPE_*` 操作；**数据面 `DATA_START` 明确未实现**（不假装成功），内置 MockNdmpServer 做报文级回归，可直连真实 NAS 探测。
- **IO 级 CDP**：dm-thin 快照 + `thin_delta` 块差异，RPO 1s，只传变化块；与卷级 CDP（周期整卷）双模式并存。
- **多级目录选择性恢复**：文件与对象统一 `only_paths`（精确文件 / 目录前缀 / glob），**保留原多级层级不拍平**；对象→文件树按**原始 key** 还原目录名（修掉中文被 URL 编码成 `%E6%8A%A5` 的问题）。
- **克隆服务「恢复到异机」**：纳管主机或手填异机，可选目标库/覆盖策略/部分表。
- **ES 原生 `_snapshot` 通道**：配置仓库名即改走段文件级快照（比 scroll 全量导出快一个量级），恢复 rename 规则与目标索引名逐字一致。
- **NAS 通用快照目录差量**：只读两棵快照树的大小+mtime 算 added/modified/deleted，不依赖厂商私有 API；厂商 API（SnapDiff/Changelist）仍诚实报 501。
- **SILOG 日志分析系统对接**：SILOG（9993）通过 HTTP 拉取本平台 `/api/v1/logs`（`format=lines` 一行一条 + 令牌水位续传），平台侧提供拉取审计（谁在拉/拉多少）、分析结果回显与采集任务巡检；配置可复用到其他环境（`docs/SILOG-AIDBM-对接配置.md`）。

**治理与缺陷修复**

- **主机磁盘保护（暂存目录）**：备份/恢复大产物统一走 `prepare_stage()`（tmpfs 自动规避 + 开写前空间预检 + 用后清理），新增 `script_dir()` 归置控制文件；**客户机 `/tmp` 落点全部清零**（含 Oracle 热备脚本、expdp 目录、MySQL 凭据 cnf、推送的 xtrabackup 二进制等），并用静态扫描测试守住回潮。
- **暂存残留清理（janitor）**：`/api/stage/*` 扫描与清理客户机残留（白名单模式 + 越界双重校验 + 默认 dry-run），周期任务默认关闭。
- 修 **HDFS 并行拉取用池化共享连接**导致 0 字节产物却报成功；`check_client` 查本机而非远端；`restore_to_hdfs` 参数 bool/路径语义冲突；通用恢复入口 `target_db` 被 HDFS 拒绝。
- 修 **达梦物理备份**失败原因为空、dmrman CTLFILE 不可用、增量清空基备、假增量。
- 修 **物理恢复卡死**（pkill 无超时）、恢复预检把工具超时误判为缺工具硬拦。
- 修 **升级后 Agent 版本不回填**导致无限重复升级；任务入队异常未兜底（500 + 僵尸 running）。
- 修 **去重块损坏重建仍计入节省**（节省率虚高）、权限映射/功能开关归属/文件级类型缺口。
- 修 **MongoDB SSH 备份缺 `--authenticationDatabase`**、跨主机 mongorestore 不带凭据且误加 `--gzip`、恢复失败不回显 stderr。

**测试**：新增通知中心/Open API/Agent 升级/NDMP 协议/文件·对象选择恢复/暂存治理/SILOG 等用例；全量回归 **2900+ 通过**（剩余为需要真实数据库实例或特定设备的环境依赖用例，已逐条标注）。

### v3.0.1（2026-11-26，已打 tag）

> 对标 zbackup 的传输级 CDC 去重 + 文件形态保真 + 文件备份全链路修复；AI 助手模块随私有仓库与镜像一并分发。离线包 `aidbm_3.0.1_offline.tar.gz`（978M）。

- **传输级 CDC 去重（对标 zbackup）**：新增 `core/cdc_chunk.py`——Gear 滚动哈希内容定义分块（2K/8K/64K）+ 内容寻址全局块库 + 块级校验重组（远端分块脚本与平台逐块一致，单测锁定）。备份拉取时远端临时推 python3 分块脚本（零安装，用完即删），只拉块库缺失的块回平台重组：大文件内部变化只传变化块，实测 20MB 改 512KB 实传 524KB、命中 1504/1551 块、**节省 97.4%**；远端无 python3 自动回退整文件 SFTP。
- **文件形态保真**：稀疏文件 `tar --sparse` 打包保洞（远端 tar 不识别该选项自动去掉重试）+ 恢复优先系统 tar 解包保稀疏语义（10MB 稀疏文件归档仅 200B）；清单 v2 补 uid/gid/inode/链接数、目录 mtime/mode、空目录、软链元数据、硬链接（恢复后同 inode）。
- **文件备份修复**：多源路径（快照/增量/删除清单同构，恢复目录树与源一致；布局变更自动回退全量）；SSH 握手并发治理（同主机串行化 + 指数退避带抖动 + 可执行错误文案）；传输中断自愈（重连续传 + rc=-1 断连识别）；隐藏文件前导点 bug（`lstrip('./')` 误剥，全仓 5 处）；Windows 主机探测 cmd 语法。
- **平台治理**：克隆失败 500→400 结构化；克隆预检补目标端客户端检查（本机目标缺 impdp/mysql 等时 fail 并给两条处置路径）；克隆列表补申请/完成时间列、申请人取当前登录用户；错误日志归因分析器多行堆栈归并 + 时间分布章节 + 4 类新特征；CDC 错误可执行化降噪；paramiko 全包静音。
- **AI 助手模块纳入交付**：`.gitignore` 移除 AI 排除段，AI 智能助手随私有仓库与镜像一并分发（2026-11-26 起）。
- **构建**：`.dockerignore` 瘦身（排除 `.docker-bake/`/`.venv314/` 等，镜像 1.91G）；`start.sh` 自适应定位项目目录。
- **测试**：新增 `test_cdc_chunk` / `test_file_multisource` / `test_manifest_hidden` / `test_ssh_connect_backoff` / `test_ssh_probe_windows` / `test_clone_preflight_tools`；CDC 块一致性、多源增量、稀疏保真 E2E 实测通过。

### v3.0.0（2026-11-24，已打 tag）

> 从零全量离线镜像发布（python:3.11-slim-bookworm → apt/pip → 应用层），镜像与离线包均含 AI 助手模块。

- **SQL Server 2005 JDBC 逻辑备份兼容**：元数据链路改走 `INFORMATION_SCHEMA` / `sys.identity_columns` / `sys.key_constraints`，不再调用 JDBC `DatabaseMetaData.getColumns()`——微软 mssql-jdbc 13.x 驱动对 getColumns 无条件执行 2008 才有的 `sp_columns_100`，导致 2005 实例备份报「找不到存储过程 sp_columns_100」。修复后 2005 与 2008+ 走同一条路径；物理备份 `COMPRESSION` 按版本自适应（major>=10 才启用）。
- **版本号 2.4.6 → 3.0.0**：`config.PLATFORM_VERSION` 升级。
- **从零全量构建**：镜像 1.7GB（含 AI 四件套 + 烘焙备份工具 + dmPython + JDBC 驱动 + JRE），`docker load` 回拉镜像 ID 一致，离线包 `aidbm_3.0.0_offline.tar.gz`（847M）。
- 双仓推送：GitHub 公网 + Gitee（main + tag v3.0.0）；GHCR `v3.0.0` + `latest` 双推（digest `sha256:e84e1b481472…`）。

### v2.4.6（2026-11-23，已打 tag）

> 本版在 v2.4.5 之上整合私有仓库 8 项工程化提交（2db8278 → 29ec144）与 2026-11-23 容灾/连接兼容修复，已产出离线包并推送公开镜像仓库。

- **跨实例持久化执行队列**：新增 `core/task_queue.py`（`task_execution_queue` 表）与 `core/scheduler._queue_loop` worker——`submit_task_now` / 显式 `async` / 一键备份投递后由任一实例带租约领取，同一任务重复提交合并，崩溃任务 24h 租约回收后重投；`run_task_now` 仍走同步通道，兼容既有 API/调度/E2E 契约。实测 `enqueue → claim(slave:PID) → done` 全链路，备份记录正常落库。
- **每任务执行租约**：异步备份提交先在元数据库获取 `task_leases` 租约，worker `finally` 释放，防止多实例重复执行同一任务。
- **统一资源准入**：新增 `core/resource_budget.py`，备份执行前检查可用内存与备份盘空闲空间，低于阈值如实 `blocked`（不写假成功记录）；阈值经 `AIDBM_MIN_FREE_MEMORY_MB`（默认 512）/ `AIDBM_MIN_FREE_DISK_GB`（默认 5）配置。
- **SQL Server 原生 CDC**：`core/cdc/rowlevel.py` 增加基于 `cdc.change_tables` / `cdc.fn_cdc_get_all_changes_*` 的轮询 worker，校验库级 CDC 与捕获实例、LSN 位点持久化、表过滤后写统一行事件；真实链路需 `pymssql` + 库级 CDC，缺失如实失败。
- **能力真实就绪探测**：新增 `GET /api/system/p1-capabilities`（`core/p1_capabilities.snapshot`），返回运行时/依赖/OS Agent/群晖/VM 能力实际探测结果，未落地项如实 `false`，供 UI 收敛入口。
- **安全加固**：`core/plugin_installer.py` / `core/sandbox_probe.py` / 元数据平台等处 `shell=True` 收敛为显式 `/bin/bash -c` 参数执行（可信内部模板）；FTP 后端注册与工厂访问需 `AIDBM_ENABLE_INSECURE_FTP=true` 显式开启；管理员首次口令轮换并标记 `must_change_password`。详见 `SECURITY_SCAN_20261122.md` / `SECURITY_SCAN_20261123.md`。
- **真实验收（2026-11-23）**：170/171 全库型走生产 API 端到端 **48/48 全绿**——MySQL170 / PG170 / 金仓170 / 金仓171 / 达梦170 / Oracle171 / Redis（备份 + 异名恢复 + 中文硬核对）、MySQL170→PG170 数据迁移 completed + 硬核对、MySQL170→PG170 数据同步读 3 写 3 错 0 + 硬核对；现网 DR 拓扑未扰动（MySQL170 主可写、171 从只读）。日志：`/root/e2e/e2e_live_170171_full_1123_rerun.log`。
- **容灾管理 P0/P1 修复（2026-11-23 深度审查后）**：新增 `core/dr_topology.py` + `api/dr_topology.py`（站点/候选备机池/RTO·RPO 目标/就绪度，对标航天云网 V5.0 与英方 i2Availability）；修复切换后主备角色不翻转导致自动监控探测旧主（`active_role` 原子翻转、健康快照跟随当前主）、failover/failback 双向 fencing（不可达须人工 force 确认、提升失败硬中止、现主先冻结再提升）、编排层绕过链路锁、自动切换计数不清零、候选池"未知当可用"/探测用掩码密码/编辑永远新增、Runbook 执行权限被模块映射击穿、切换审计操作人恒为空、演练早异常卡 running。容灾域专项 **134 passed**，全量 `53 failed / 2017 passed`（失败均为既有 UI/VM 类，与本次改动无关）。
- **达梦 DM7 连接兼容**：原生直连旧版 dmPython 位置参数兜底、探活 SQL 候选 `SELECT 1 → SELECT 1 FROM DUAL`（原生/JDBC/T06 三通道）、`-2501/-7002` 双通道错误摘要与可执行提示；DM8 170:5236 三通道回归无退化，DM7 mock 单测 9 条。
- **已知边界**：功能差距审计 `FUNCTIONAL_GAP_ANALYSIS_20261123.md` 如实列出——OS Agent 块级 CBT/BMR、群晖 DSM 插件与 ACL、VM Live Mount、统一即时恢复、CDC 真值闸门仍为规划/部分实现；磁盘准入默认值 5GB 在小容量环境需下调，否则备份被阻断（本轮 4.7GB 环境临时设 2GB 完成测试）；DM7 真机（非 DM8）尚未提供实例，兼容修复为代码级+ mock 验证。候选池多级接管在预检层给出严格判定与提示，未做静默自动换机切换。

### v2.4.5（2026-11-20，已打 tag）

- 版本演进 v2.4.0 → v2.4.2 → v2.4.3 → v2.4.4 → v2.4.5 均已打 tag；离线包 `aidbm_2.4.5_offline.tar.gz`（1.2G）已产出。
- 期间能力：VDB 快照 native 通道（数据库原生工具产物、客户端版本匹配服务端、生命周期治理与回滚）、恢复记录实测数据量列、容灾时间线主动告警与补偿建议一键生成可审批恢复剧本、全量+增量一体化（同步追平模式 + 迁移追平阶段）、表级完整性对象迁移（索引/唯一/外键/CHECK）、迁移同步变量化与前序缺陷修复。
- 上述能力细节见本仓库对应提交与 `readme_20261114.md` 等历史归档；本节仅作版本对齐，不重复虚构验证结论。

### v2.4.0（2026-11-13，已发布）

- **备份保留链安全**：定期清理回落到界面配置的最少保留份数；新增增量/合成链基备护栏（`backup_sets.parent_set_id` 存的是 set id，用记录 id 比对导致护栏永不命中）；保留位改按“产物仍在磁盘”计数，避免幽灵记录把最后一个可用备份清掉；GFS 侧同款修复。
- **拒绝假成功**：Redis 恢复 rdb 替换失败不再凭 PING=PONG 报成功，写盘文件名跟随实例 `dbfilename`；MySQL 物理产物校验在平台缺 xtrabackup 时如实失败（原先返回 `verified=True`）。
- **恢复安全加固**：跨主机恢复目标库名白名单 + `shlex.quote`（命令注入）；达梦 PITR 还原目录校验与转义；文件恢复增量删除清单越界护栏（`.deleted.txt` 含 `..` 不再删到目录外）；目标库留空必须显式 `confirm_same_db`（原位覆盖源库二次确认）。
- **演练与生产隔离**：真实恢复演练临时库名随机后缀 + `created_ok` 守卫（撞名后不再误删其他演练库）；`drill_mode` 禁止引擎执行 `RESET MASTER`/GTID 清理，演练不再破坏生产实例 binlog 与主从复制。
- **并发与多实例**：同步备份通道补齐进程内去重（重复触发返回 409）；新增 `core/runtime_registry` 心跳，多 worker/多容器部署下启动自愈只修正“已消亡进程”的遗留记录。
- **合规**：新增 `core/redact`，远端命令口令（`-p/-P/-W/-a`、`PGPASSWORD`、`USERID`、`disql`、`mysql://u:pw@h`）在系统日志与操作日志统一脱敏；新增 SSH 主机指纹严格模式开关 `ssh_strict_host_key`。
- **配额口径**：群晖任务计入 file 配额（此前创建时扣 file、统计时不计 file，可无限绕过并白占数据库名额）。
- **前端修复**：复制日志回调未定义 `toast`；预检弹窗「去恢复」调用未定义函数（现跳转 `/restore?record_id=` 并预选记录）；记录状态筛选被 URL 参数反复覆盖；恢复表单内联 `submitRestore` 未挂 window。
- **发版链路**：`v*` tag 自动构建 GHCR 镜像并导出 `aidbm_2.4.0_offline.tar.gz` + `.sha256` 上传 GitHub Release，同时清理历史 Release 附件。
- **回归**：新增 `tests/test_bugfix_20261113.py` 23 项；cleanup / immutability / license / ransomware / op_guard / i18n / 文件传输 / API 契约等模块 130+ 用例全绿；全站静态扫描未定义名 0 命中。

### v2.3.11（2026-11-12，已发布）

- **SQL Server 旧版 TLS/JDBC 兼容**：补齐 SQL Server 2008/2012 旧 TLS 协议探测与 JDBC 连接参数兼容，真实环境连接通过后回归通过。
- **AI 模型与存储容量可读性**：修复模型测试超时状态与保存状态不一致；`/api/storage/usage`、`/api/storage/local-root`、仪表盘容量统一输出 `*_human`，AI 助手主回答、明细、原始结果与历史会话不再暴露裸字节和内部英文键。
- **存储与克隆健壮性**：BACKUP_ROOT 缺失时容量统计回退最近存在目录且返回完整降级字段；SFTP/NAS 目标真正参与 L2 复制；克隆服务用 `fulltest_db`（1 表 / 16 KB）完成真实预检、创建、就绪、校验、销毁闭环。
- **离线发布链路修复**：GHCR 同时发布 `vX.Y.Z` 与 `X.Y.Z` tag；`v*` tag 自动触发离线包导出，等待 GHCR 就绪后生成 4 RepoTag 的 `aidbm_2.3.11_offline.tar.gz` 与 `.sha256`，并上传 GitHub Release。
- **回归**：qa_storage 20 passed；AI 模型 / i18n / 静态缓存戳门禁 68 passed；真实系统页面与 API 深度冒烟 51/51；克隆服务小库端到端 PASS。

### v2.3.10（2026-11-12，已发布）

- **170/171 五库型迁移与同步全面真机验收**：MySQL170（主）/ MySQL171（备，只读源）/ PG170 / 金仓170 V9R1 / 金仓171 V9R3 / 达梦170 / Oracle171，全部走生产 8080 API 与正式元库，逐链路中文与金额硬核对。迁移矩阵 7 条 + 修复复跑 5/5、同步矩阵 22/22、深度 P0 24/24、辅助端点 33/33、UI 可见性 12/12、组合回归 76 passed、全站冒烟 34 端点 0 个 5xx。
- **界面记录落地**：迁移计划 12 条、同步任务 27 条、执行记录 26 条，均落在正式 `instance/meta.db`；并用真实 API 数据在 Node 最小 DOM 中执行 `sync.js` 列表渲染，确认表格行与任务名真实生成。
- **修复 6 个真实缺陷**：①金仓 V9R1 无 `concat()`、V9R3 把 `||` 当逻辑 OR 导致列元数据预检必崩（改为 SQL 取原始列、Python 侧拼类型）；②MySQL/PG 插件增量同步首轮 SQL 占位符多于参数，`not enough arguments for format string` 首轮必崩；③`validate`/`verify`/`test`/`tables`/`columns` 五个入口读脱敏任务致口令为空、HTTP 200 假成功；④跨库校验把 PG 库名当 schema 拼出不存在的 `"库名"."表"`；⑤Oracle/达梦源校验走 psycopg2 方言抛 `DPY-4009`/`ORA-00942`（降级行数对账 + 未支持方言如实标注）；⑥`varchar(100) → TEXT` 被误判长度不兼容。
- **离线交付**：GHCR 三 tag（`v2.3.10` / `v2.3.10-20261112` / `latest`）与 `aidbm_2.3.10_offline.tar.gz` 离线镜像包。
- **诚实边界**：MySQL171 复制 IO 实测已断，仅作只读源、未写从库、未扰动 DR；PG171:5432 未启动未纳入；Oracle/达梦源的 Schema 兼容性校验尚未实现（结构化标注跳过），其 `verify` 为行数对账而非逐行比对；迁移仍无增量追平 / 割接 / 回退；AI 收费模块按约定不进开源仓库、随镜像交付。

### v2.3.9（2026-11-12，已发布）

- **功能项与权限分离**：新增 `core/features.py`（21 个功能项注册表）与「系统设置 → 功能项与权限」界面；平台可按需启用/停用模块，再按角色或单个用户分配。页面与 API（含 GET）双层服务端拦截，防自锁、未配置时零破坏。
- **AI 智能助手结果明细**：NL 动作层与 ReAct 路径统一渲染真实结果表格（字段中文名、敏感字段过滤、原始结果脱敏），补筛选条件平台侧复核与问答式结论；刷新历史可重建工具结果轨迹。
- **AI 模型接入修复**：补齐 MoMA 等厂商、支持未保存先测试、多行 SSE 响应归一化、测试状态落库、DNS 失败处置指引；并修「修改非密钥字段导致 API Key 明文落库」。
- **异地容灾拉取并入容灾链路**：侧栏去重、旧路由 302 深链兼容、页面片段单一来源；后端 API / 表 / 调度零改动。
- **Agent 执行器离线可用**：黑盒载荷改为零第三方依赖（HMAC-SHA256 认证流加密），修复 systemd 退出码未校验、失败不回滚注册记录、探活异常吞掉；171 真机 8466 在线。
- **数据对比**：任务与报告两个列表各 10 行/页；报告明细弹窗修复异常吞掉与关闭后状态不清理。
- **裸编号批量治理 + 门禁**：73 文件 272 行去掉面向用户的 `#+编号`，新增 `tests/test_no_bare_hash_id.py` 防复发。
- **迁移 / 同步 P0 修复**：同步分批翻页死循环、轮询水位丢数、binlog 位点零持久化、手动运行并发护栏、停止超时误报、Flink 明文口令；迁移并发串库、重复触发、僵尸状态、取消端点、对象假成功、verify/dry-run 权限绕过。
- **真实验证**：迁移/同步真机 E2E 19/19（真实 MySQL3307 建库建表 + 生产 API）、权限分离 39/39、AI 25/25 + 18/18、数据对比 14/14、全站冒烟 21/21、路由 0 BAD、组合回归 236 passed。
- **诚实边界**：迁移仍无增量追平 / 割接 / 回退；容灾切换与同步方向、位点尚未联动；全库 full 模式无增量列时仅有防死循环护栏；三套同步实现未收敛；AI 收费模块按约定不进开源仓库、随镜像交付。

### v2.3.8（2026-11-11，已发布）

- **全库 / 单库 / 单表统一入口**：顶层 `scope=full_instance|database|table`（含中文别名）与 `schema/tables` 归一进 `extra_options`，非法参数前置 400；Oracle/达梦按 `SCHEMAS=` / `TABLES=schema.table` 语义处理，杜绝「选单库却静默跑 `FULL=Y`」。PG/金仓本机 `pg_dump -t` 单表真修复；协议兼容层白名单与全实例对象清单补齐。
- **克隆服务 VDB 快照**：`vdb_snapshots` 版本链 + 平台侧逻辑快照（gzip JSON + sha256，零客户端安装），支持创建 / 回滚（篡改即拒）/ 从快照再克隆 / 软删；回滚接高危验证码闸。顺带统一 VDB 密码口径、补 `vdb_instances.service` 列。
- **应用级容灾 HA（第一批）**：新增 `core/dr_app_ha.py` —— 出站应用 HTTP 探活（SSRF 防护、零 Agent）与切换后业务验证（SQL 仅 SELECT + HTTP 断言）；`health_snapshot` 增 `app` 段，切换入口加链路级并发锁，自动监控把应用故障单独告警而不误触发数据库切换。产品边界纠正为「容灾 = 应用级，数据级由实时同步承担」。
- **11-11 质量门禁与缺陷修复**：i18n 覆盖 / 静态缓存戳 / 启动无模块级 IO / 物理增量链恢复校验 / 网络设备配额 403 五道门禁，及对应真实缺陷。
- **真实验证**：5 库型三粒度矩阵 58 项全绿（MySQL170/金仓170/PG170/Oracle171/达梦170）、VDB 快照 E2E 17/17、应用级容灾影子 E2E 9/9、组合回归 107 passed、`route_smoke` 0 UNAUTH / 0 BAD、`full_smoke` 21/21。
- **诚实边界**：VDB 快照是数据级非 DDL 快照、全量、再克隆依赖源备份产物；应用级容灾尚无真实 VIP/代理与多站点验证；两块新能力目前只有 API、暂无页面入口；切换引擎仍仅 MySQL。

### v2.3.7（2026-11-10，已发布）

- **防勒索保护闭环**：新增 `core/ransomware_guard.py`，把恢复点安全检测结论落库、
  可疑自动隔离、恢复/下载安全门、可信恢复点与定期清理护栏、全流程审计及强制恢复二次确认
  串成一条链；`/ransomware` 态势页 + `api/ransomware.py`。修复 `trusted_point_ids()`
  把产物已丢失的幽灵记录当作可信恢复点、导致清理计划被整体跳过的回归缺陷。
- **磁带库 / 可移动介质工程化接入**：`core/tape_library.py`（`lsscsi -g` 设备发现、
  `/dev/tape/by-id` 持久化命名、`mtx` 库存与机械手装载、介质台账 / 出库归库 / 退役）、
  `core/storage_backends/tape.py` 重写（设备白名单防 `/dev/sda` 被当磁带覆写、非回绕设备、
  可配流式块、写后 sha256 校验、每设备独占锁、唯一暂存目录）、`/tape` 管理页、
  `api/tape.py` 十二端点、Dockerfile 内置 `mt-st / mtx / lsscsi / sg3-utils`、
  离线安装脚本 `TAPE_DEVICES` 设备透传。
- **存储可靠性**：分层复制多磁带目标结果不再互相覆盖、`timing=manual` 真实生效、
  状态视图补 `tape`、SFTP 目标补选；`core/lifecycle.py` 删不掉顺序介质时保留元数据并告警，
  不再产生孤儿副本；修复磁带后端 `config_json` / `extra_options` 配置断链。
- **全站安全审计整改**：RCE / SSRF / 注入 / 路径穿越及 5 类运行时缺陷修复、
  口令治理、API 权限映射（`api/perm_map.py`）与并发一致性。
- **真实验证**：磁带专项 28/28、防勒索专项 11/11、组合回归 144 passed、
  发版回归 97 passed、365 条 GET 路由冒烟 0 个 5xx。
- **诚实边界**：真实磁带库 / 机械手 / 多驱动并行 / LTO WORM 介质尚无真机验证报告；
  顺序介质不支持随机删除；真实设备不默认自动全带 rewind 校验（会扰动带位）。

### v2.3.6（2026-11-10，已发布）

- **群晖 DSM 全面纳管**：`synology_devices` 设备表（凭据 SM4 加密、OTP 不落库）、
  CRUD / 真实探活 / 共享文件夹资产 / 递归清单、`/synology` 页面、一键生成
  `mixed_backup` 全量+增量任务；场景矩阵 S1–S11 覆盖 SMB/NFS/WebDAV 与 iSCSI 差异、
  SAN Manager Target/LUN/CHAP/3260、三类 Initiator、单 LUN 多主机集群红线与交付信息模板。
- **群晖全量+增量备份引擎**（`db_type=synology`）：FileStation Web API 文件级差分、
  HTTP Range 断点续传、删除事件回放、恢复链逐文件 SHA256 硬核对；不承诺块级增量/CBT。
- **Windows 文件增量**：PowerShell 指纹清单（UTF-8→Base64 绕开代码页），
  可选 SHA256 内容指纹；清单失败/超限诚实回退全量且不保存空快照；删除清单 PowerShell 回放。
- **异地容灾出站拉取**：`/remote-pull` 页 + `core/remote_pull.py`，云侧推摆渡包到对象存储、
  平台出站拉取校验并登记 `backup_records`，幂等、可预览、周期调度；`push_record()` 为云侧参考实现。
  明确不是 P2P 反向隧道，需双方都能出站访问同一对象存储。
- **按授权服务器数计量**：`distinct host` 视图（5 类实体归一去重、平台自身不计入），
  `/api/system/license/servers` 与设置页；可选强校验默认关闭，存量部署零破坏。
- **AXUS 17 项对齐补齐**：Windows 客户端防勒索/防删除（零安装）、周期内局部重删、
  备份结束通知默认启用且异步、最小间隔 60 秒、增量镜像完整树、排除规则真实生效。
- **对象存储断点续传**：`.aidbm_part` + checkpoint TTL + scope digest + sha256 复验，
  真实 HTTP S3 协议 E2E 36/36。
- **真实验证**：Windows 192.168.41.3 真机 9/9（SSH/PowerShell、ACL 防护闭环、
  SQL Server 2022 sa 登录与库清单、1433 直连）；真实 HTTP S3 推→拉闭环 12/12
  （含中文逐字节硬核对）；跨模块回归 205 passed。
- **诚实边界**：Defender CFA 在该真机上报 `0x800106ba`（服务未运行/第三方接管），
  平台如实返回 `cfa=unknown`，ACL 通道独立可用；群晖/Windows 增量尚未跑各自真机全链路，
  快照与块级增量未实现。
- **离线交付包重打（2026-11-10）**：修复 `docker load` 后执行
  `docker run ... aidbm:2.3.6` 报 `Unable to find image 'aidbm:2.3.6' locally` 并访问公网超时——
  根因是旧包 `manifest.json` 的 `RepoTags` 只有 `ghcr.io/zhh9126/backup-platform:v2.3.6`，
  与启动命令所用镜像名不一致（**包未损坏**）。现包一次导出 4 个 tag
  （`ghcr.io/...:v2.3.6` / `ghcr.io/...:latest` / `aidbm:2.3.6` / `aidbm:latest`），
  `gzip -t` 通过；实测撤销全部 tag 后重新 `docker load` 自动恢复 4 个 tag，
  按用户原命令形态启动容器 `/login` 返回 200、调度器注册 17 个任务、镜像内版本 2.3.6。
  README 的离线导入 / 运行 / 升级命令已统一到 `aidbm_2.3.6_offline.tar.gz` 与固定版本 tag。

### v2.3.4（2026-11-09，已发布）

修复离线交付包的阻断缺陷：全新部署（`instance/` 无 JDBC 用户注册表）时，
SQL Server 逻辑备份报「暂不支持 JDBC 连接类型: sqlserver」，而物理备份需 SSH
通道，导致两条备份通道都不可用。

- `core/jdbc.py`：`DRIVER_CONFIG` 内置 sqlserver（mssql-jdbc jar 本就随镜像交付），
  全新部署无需页面注册即可使用 JDBC 逻辑备份；用户注册表仍可覆盖内置绑定。
- `core/backup_precheck.py`：SQL Server 逻辑模式的「原生直连失败」「远端暂存目录」
  两条不适用提示改为 skip，预检结论不再误导。
- 新增回归单测 `tests/test_jdbc_builtin_sqlserver.py`（5 项，含空注册表回退）。
- 真机验证：SQL Server 逻辑备份（1 表 3 行）→ 异名库恢复 → 中文 3 行硬核对一致；
  打包容器（无注册表）同样真实备份成功，生产服务预检从 warn 收敛为 pass。

### v2.3.3（2026-11-07，已发布）

**数据对比多库矩阵 + 报告导出 + 实时全引擎触发式封存**：

- 数据对比报告一键导出 **Excel**（概要/表级明细/差异明细三工作表）与 **CSV**（差异优先，UTF-8 BOM）——页面「对比报告明细」弹窗直接下载。
- **五库互对比矩阵**：MySQL/PostgreSQL/金仓/达梦/Oracle 两两跨库对比 10/10 配对一致（跨名表映射 + 跨库类型族归一：oracle `number` ↔ 各家 `int`）；修复 Oracle/达梦标识符大小写引用（ORA-00904/00942）。
- **实时备份 force_seal 全引擎覆盖**：PG/金仓（`pg_switch_wal()`）、达梦（`SWITCH LOGFILE`）、Oracle（`SWITCH LOGFILE + ARCHIVE LOG CURRENT`）触发式立即封存；修复 pg_wal 客户端解析、pg_receivewal libpq 版本对齐（SCRAM）、rt 配置 `rt_enabled→enabled` 同步、MySQL binlog 位点越界回退、封存后健康灯复位。
- **Windows 能力**：文件备份（内置 tar.exe 打包 + SFTP 断点续传拉取，中文保真）、SQL Server 物理（SSH+sqlcmd）与逻辑（JDBC 免 SSH）双通道，真机实证。
- 170/171 全量+增量真实备份恢复收尾：MySQL 真 LSN 增量链（62.4MB 全量 + 69.3KB 增量）合并恢复 9 行中文硬核对；Oracle RMAN `impdp`/SQLFILE 恢复补 `/ as sysdba` 兜底（口令含 @ 场景）；金仓远端增量回退如实说明。

### v2.3.2（2026-11-06，已发布）

**SQL Server 双通道优化**：

- 物理备份走 SSH（cmd + sqlcmd `BACKUP DATABASE`），逻辑备份走 **JDBC 1433 直连免 SSH**（表结构 + 数据整库 .sql.gz，单引号状态机解析 GO 分段恢复），Windows 真机（笔记本 192.168.1.x）6/6 端到端：种子库 → 备份 → 删库 → 异名恢复 → 中文硬核对。
- 预检双通道探测（SSH 物理通道 / JDBC 逻辑通道状态都透出、不静默降级）；备份方式选项按 SQL Server 专属文案区分。

### 四库型与 Windows 深度测试（2026-11-06 ~ 11-07）

- **四库型全功能矩阵**（Oracle 171 / PostgreSQL 170 / 金仓 170 / 达梦 170）：每库覆盖「预检（6 项 0 fail）→ 逻辑备份 → 恢复（中文硬核对）→ 数据对比（源 vs 恢复库一致）→ 物理备份 → 恢复校验 → 实时备份闭环」，共 29+ 项通过；唯一如实失败为达梦物理备份（170 磁盘余量不足达梦自身 4.4G 备份预算）。
- **实时备份全引擎触发式封存（force_seal）**：新增 PG/金仓（`pg_switch_wal()`）、达梦（`SWITCH LOGFILE`）、Oracle（`SWITCH LOGFILE + ARCHIVE LOG CURRENT`）触发式立即封存，与 MySQL FLUSH binlog 对齐；五引擎「变更 → 轮转 → 封存 → 恢复点」闭环真机实证。
- **修复 6 个实时/对比真缺陷**：① pg_wal 客户端解析只查 PATH；② pg_receivewal 16 链接老 libpq 报 SCRAM（`_auth_env` 对齐 libpq 版本，**PG 流式客户端大版本必须 ≥ 服务端**）；③ rt 配置映射缺 `rt_enabled→enabled` 导致守护永不启动（rt 任务要求备份任务 enabled=1）；④ MySQL binlog 续传位点越界 1236 崩溃（回退当前位点，不虚构数据）；⑤ 触发封存后健康灯不复位；⑥ 新增四个守护的 force_seal。
- **数据对比深度验证**：篡改检出（changed 含改后值）、删行检出（pk_chunk missing_in_target）、异构对比（MySQL↔PG）全部命中；对比任务字段为 `source_database/target_database`。
- **Windows 真机**：文件备份（中文文件名/3MB 二进制逐项核对一致）+ SQL Server 物理与逻辑双通道备份恢复（数据逐值一致）。
- 环境配套：达梦 `RLOG_APPEND_LOGIC=2`、Oracle system 解锁 + 登录失败不锁定、金仓/PG 流复制授权（pg_hba/sys_hba）。

### v2.3.1（2026-11-06，已发布）

- 池复制修复（`api/pool.py` 自动解析 record_id 产物路径）；镜像三 tag 与离线包均已发布。

### v2.3.0（2026-11-04 ~ 11-05，已发布）

**（2026-11-04 ~ 11-05）**——对齐 DSG/鼎甲/银行校验体系的收官轮：

- **数据对比升级为银行校验体系**：结构/元数据校验（列类型同族归一/可空/主键逐列比对，MySQL·PG·Oracle·达梦三分支）+ **随机抽样 PK 定位核验**（异构时间列归一防误报）+ **分层校验级别** quick/standard/deep + 场景路由（行数不一致自动走 PK 分块精确 missing 定位）；E2E 9/9（一致/篡改/删行三场景）。
- **备份前坏块检测**：MySQL/MariaDB `CHECK TABLE QUICK` 逐表抽样、Oracle fast（视图级）/full（RMAN VALIDATE CHECK LOGICAL，171 真机 3.5GB 21s）；预检联动 corrupt 阻断备份。
- **应急接管检查（对标鼎甲一键激活）**：克隆用途标记（emergency/test/dev/staging）+ 接管检查（连通性/表数量/行数抽样）+ 应急徽章；修复克隆 VDB 密码丢失、克隆目标端口写死 3306/5432 两个真缺陷。
- **Oracle 非归档应急热备（hot_copy）**：sqlplus BEGIN/END BACKUP 热拷贝数据文件/控制文件，SSH 通道拉回，失败兜底 END BACKUP 防悬挂（171 真机两轮验证）。
- **任务监控改造**：今日概览 + 失败任务分诊（连续失败/调度逾期/启用未跑/长期未成功）+ 最近执行流。
- **JDBC 驱动页面注册**：上传 jar 页面选库型注册/替换/解除（无需改代码），按文件名智能推荐库型。
- **自定义适配器真机实证 ×2**：TDengine（taosdump/REST 双通道）与 CouchDB（REST 导出/回放）端到端跑通；**修复平台同机（回环）任务强制要求 SSH 的缺口**。
- **虚拟机备份 libvirt 真机验证**：全量（快照→convert→blockcommit 回切业务无停机）/增量诚实回退/克隆新 VM/原位还原全链路通过；**修复 3 个磁盘泄漏真缺陷**（overlay 孤儿文件永不清理、恢复/克隆回推副本不清理、失败 stage 目录残留）与 pivot 失败误删在用 overlay 的危险逻辑。
- **MySQL binlog 实时完善 + 分区表全库型支持**：rt 开启前 binlog 预检、trigger_now 真实轮转封存、PITR 多段回放与 zstd 产物、Oracle 分区级 expdp/impdp（129 真机 7/7）。
- 其余：报表中心备份明细 2000 条分页 + 数据库 IP 列、存储池类型抽象 + 池级锁定策略、克隆 Oracle 校验通道、i18n 第四批、全站 HTML no-cache 根治「改了没生效」。

### v2.2.0（2026-11-05）

- **池复制修复**：`api/pool.py` 自动解析 `record_id` 产物路径（修复池复制作业在记录维度触发时找不到产物文件）。
- 镜像 ghcr.io/zhh9126/backup-platform 三 tag（v2.2.0 / v2.2.0-20261105 / latest，回拉容器实测 version 与修复在位）；离线包 `aidbm_2.2.0_offline.tar.gz`（923MB）。

### v2.1.0（2026-11-04）

- **多表并行迁移**：`SyncConfig.parallel_tables`（1-8），全库迁移 + 多表 full 同步双路径，每 worker 独立配置隔离；单表失败如实不阻断；170 真机 120 行中文保真。
- **对象迁移第三批**：同义词 / 程序包 / 自定义类型（Oracle↔达梦同族直通重建，异构导出源码进报告标注人工适配）；修复 Oracle 对象 owner 语义。
- **报表中心**：/reports 全景统计 + 导出（CSV/DOCX/PDF）。
- 修复：`sync_tasks.type_mapping` 列缺失；任务级限速时段窗口 `rate_limit_window`（窗口内限速窗外全速，支持跨零点）。

### v2.0.1（2026-11-04）

- **自定义类型映射覆盖（对标金仓 KDTS）**：`SyncConfig.type_mapping`（源类型→目标类型直取，大小写不敏感/裸类型名匹配）+ 迁移向导 JSON 输入 + 同步任务存储/解析全链路。

### v2.0.0（2026-11-03）

**起版大版本：AI 大模型数据备份支持。**

- **向量数据库备份/恢复**：Qdrant / Chroma 引擎接入（快照导出 + 集合级恢复），Qdrant HTTP 层改标准库 urllib（零 requests 依赖，离线自足）。
- 元数据可插拔后端、迁移兼容性顾问（DM8 七坑）、物理备份 openEuler 修复等 v1.4.x 能力全部延续。

### v1.4.20（2026-11-03）

> 说明：v1.4.19 未发布（版本号直接从 v1.4.18 跳到 v1.4.20，与 Git Tags 一致）。

- **170/171 双机全库型真实 E2E**：数据迁移一站式（MySQL→PG）、数据同步（full→增量→水位续传）、容灾 failover/failback 全步骤（RTO 15.2s/15.6s）。
- **容灾引擎两真缺陷修复**：failback 复制账号密码未解密（密文入 CHANGE SOURCE 报 3056）；追平判定把 `Seconds_Behind=NULL` 误判为已追平（切换期写入丢失）——改必须 IO/SQL=Yes 且 behind=0。
- 环境修复：170 MySQL systemd unit 配置错误导致每 ~2 分钟杀一次 mysqld（累计 666 次）。

### v1.4.18（2026-10-27，main 已合入，离线镜像已随包交付）

**（2026-10-15）**：

- **数据对比 3 个真缺陷修复（E2E 8/8 真机闭环）**：对比任务建表缺 `force_pk_compare/chunk_rows/chunk_threshold`（全新部署创建任务必炸 no such column）；datetime 归一化 `isoformat(sep='T')` 与驱动空格格式不一致 → 异构对比时间列全部误报（统一空格格式 + 字符串 T 归一）；达梦 `ORA_HASH` 不可用（COMPATIBLE_MODE 非 Oracle，实测 CODE:-2207）改 MD5 前 8 位转数值求和 + **异构库型 checksum 算法互异必误报 → 仅同库型比较**（异构一致性由行数 + 抽样/主键归并判定）。
- **巡检抽测**：真连库完整巡检（连通性/调度/上次运行三项真实检查）。
- **AI 智能助手版本策略（2026-10-15 起生效）**：助手功能从本开源仓库移除（历史提交仍含，彻底清除需改写历史），**离线交付镜像内置完整助手**；仓库检出时页面自动隐藏 AI 入口（`has_ai_agent` 探测 `api/ai_agent.py` + `templates/agent.html` 同时存在），其余全部功能不受影响。
- **离线交付**：`aidbm:1.4.17` 镜像（1.6GB）随附离线包 `aidbm-v1.4.17-offline.tar.gz`（784MB，含 AI 助手 + 全部备份工具烘焙），容器烟测通过（/agent 200、版本号、菜单、AI 文件齐全）；Dockerfile apt/pip 换国内源加速。
- **UI/工程**：侧边栏品牌区徽标化（渐变徽标 + 主名副标题）+ 虚拟机备份菜单归组备份管理 + 登录页版本号动态注入（与 `PLATFORM_VERSION` 同步）+ 本 readme（readme_20261015.md）。
- **137 磁盘治理**：达梦 PITR 演练残留 17G 清理（100% → 52%）。

> 两天完整说明见 **[readme_20261015.md](readme_20261015.md)**（10-14 + 10-15 全部新增/修复/实测记录）。

### v1.4.17（2026-10-14）

- **标准化分页体系**：全站 25+ 列表统一分页组件（任务/记录/日志/迁移/同步/克隆/巡检/对象存储/虚拟机/恢复校验等，每页 10 条），需要关注 3 条/页；分页条防遮挡。
- **备份/恢复预检测（Precheck）**：任务级备份预检（配置/SSH 通道/源库连通/工具/空间）与记录级恢复预检（产物/完整性/结构/目标端/恢复工具/空间），逐项通过/警告/阻断；诚实边界=探测非演练。
- **恢复点安全检测**：体积突变 / 熵值（勒索二次加密启发式）/ 结构嗅探；suspect 仅提示+审计不拦截。
- **数据库 OS 用户标准变量**：任务 > 纳管主机 > 库型默认 三级覆盖链（oracle/dmdba/omm/kingbase/postgres…），Oracle/达梦/openGauss/金仓 等工具链用户不再写死。
- **首页信息架构重构**：24h 备份成功率卡片、全量数据下钻（状态分布/类型分布/对象全景）、趋势图数值标签、需要关注分页；裁剪低频指标排。
- **记录页增强**：恢复数据量列（GB）、成功/失败筛选、全选与已选计数；迁移/同步列表时间列。
- **兼容性修复**：sync 达梦插件 dmPython 连接参数（database=/loginTimeout= 不支持）；precheck 增量列类型判定阻断所有增量同步；达梦 dimp 恢复 TABLE_EXISTS_ACTION=REPLACE 语义；Oracle impdp rc=5（completed with errors）误判；本机/远端工具解析兜底（宽目录+进程定位）；远端空产物守卫。
- **深度实测背书**：MySQL/PG/达梦/金仓/Oracle 五库型在线备份+恢复 E2E 全通（含真机硬核对）；迁移/同步/自定义脚本/容器镜像内全矩阵。

### v1.4.16（2026-09-24）

- **openEuler 物理备份兼容（现场反馈修复）**：根因是平台推送的 xtrabackup（CentOS7 构建）依赖 `libssl.so.10` 而 openEuler 缺失，且其报错格式 `version 'xxx' not found`（不带 `=>`）被旧 ldd 分类器漏判。修复：① 28 个非 glibc 依赖库打包进镜像 `/opt/xtrabackup_libs`（`XB_BUNDLED_LIB_DIR` 可覆盖）；② ldd 分类器泛化——GLIBC_/GCC_/CXXABI_/LIBC_ 版本缺失判致命，其余 soname 缺失可推补；③ 推送前 ELF 架构预检。
- **页面"改了没变化"根因修复**：`base.html` 静态资源缓存版本号未升级导致浏览器拿旧 JS/CSS；此后改前端资源必同步升缓存戳。顺带修复空状态 `${T(...)}` 原文显示与弹窗标题冗余记录号。

### v1.4.15（2026-09-24）

- **科技感视觉层 v2**：teal 光晕背景、统计卡、卡片品牌渐变线、主按钮渐变、表头吸顶、状态徽章 pill 化与运行中呼吸动画。
- **i18n 中英文切换 v1**：右上角切换按钮 + 侧边栏/页面文案/状态徽章自动翻译，`localStorage` 记忆语言。

### v1.4.14（2026-09-24）

- **元数据库可插拔后端**：系统设置「元数据库」面板填 PG/MySQL 账号密码即可从 SQLite 无缝切换（`core/db.py` 适配层 + 方言翻译 + `core/meta_migrate.py` 迁移引擎 + 行数校验/序列归位），PG 14 全生命周期实测通过；回切携带数据。
- **迁移兼容性顾问（达梦七坑内置）**：`core/sync/compat_advisor.py`——达梦 VARCHAR 字节语义自动放大（UTF-8 ×3）、零日期消毒、无符号整型升位、NLS/大小写/兼容模式预检探测；非 MySQL 目标整型升位误判修复。
- **MySQL 物理备份远端推送三修复**：远端 glibc 过低误判为缺库、版本不匹配的旧工具误用（三级版本探测：端口横幅 → 服务二进制 → 平台客户端查 VERSION）、多服务机器版本误判；ELF 架构预检。**Docker 路径透明化**：容器内备份的宿主机映射在日志弹窗与存储页明示。全实例无业务库自动兜底含系统库。
- **插件内置守卫 + 离线包源**：镜像内置插件（xtrabackup 2.4/8.0 等）标记 builtin 不可卸载；插件市场支持 `core/plugins/offline_packages/` 离线包安装（完全离线环境可用）。
- **交付物治理**：`.dockerignore`/`.gitignore` 排除 `packages/`；前端设计约束文档与视觉现代化层第一版。

### v1.4.13（2026-09-22）

- **「组合 / 增量任务保存后无法编辑」根因修复（用户反馈，本次重点）**
  - **现象**：任务是「组合（全量+增量）」或「增量」类型时，点「编辑」页面**毫无反应**、也不报错；全量任务正常。
  - **根因三层叠加**：① 页面真实元素 id 是 `t_incremental_days` / `t_incremental_time`，旧 JS 按前缀拼成 `t_inc_days`；② `BKP.$` 对不存在的元素返回**万能代理对象**，参与 `if (el)` 判断恒为真，代码继续往下走；③ 该代理对象上调用 `querySelectorAll(...).forEach(...)` 得到 `undefined` → 抛 `TypeError`，而这条链路**没有任何 try/catch**，静默打断 `openTaskModal` —— 用户侧就是"点了没反应"。
  - **修复**：`bkp-core.js` 让代理对象对 `querySelectorAll` 返回 `[]`、`querySelector` 返回 `null`（源头止血）；`app.js` 新增 `_mixedIds` / `_firstRealEl` / `_checkboxesOf` / `_daysFromCron`，用 `document.getElementById` 逐个取候选 id（含 `_inc_` → `_incremental_` 兼容），缺失时**从 cron 星期段反推按天勾选**；`OpenTaskModal` / `openFileTaskModal` / `editTask` / `editFileTask` **全部加 try/catch + toast**（同类问题今后会弹红色提示而非静默）。顺带补齐 `tasks.html` 缺失的 `t_ssh_host`（高级选项里"指定纳管主机"此前不生效）。
- **新增「备份产物定期清理」**：备份一直积累会占满磁盘，而手工删风险极大。现在支持按**每个任务自己的保留天数/份数**自动回收，并提供 **dry-run 预览**。
  - **安全设计（三层护栏）**：① **keep_min 兜底**——每任务最后 N 份成功备份无条件保留，永远不会清空最后一个可用备份；② **`_is_managed_path` 路径护栏**——只允许删备份根目录之内的文件，越界一律拒绝；③ **未配置保留天数的任务不会被清理**（不会被误伤）。
  - **审计友好**：清理后默认把记录标记为 `expired_cleanup`（**保留审计轨迹**），可选才物理删行；"产物已不在磁盘"的幽灵记录只对齐账本，**不虚报释放空间**。
  - **落地**：`core/backup_cleanup.py` + `api/backup_cleanup.py`（配置 / preview / preview\-\<id\> / run）+ `core/scheduler.py` 新增 `_register_cleanup()`（job `backup_cleanup`，cron 默认 `10 3 * * *`，**start 与 reload 两条路径均已注册**，顺带修掉此前 reload 会丢 gfs/ferry job 的缺陷）+ 数据库备份页工具栏黄色按钮「定期清理」与弹窗（开关 / cron / 最少保留 / 是否删记录 / 扫描预览 / 立即清理）+ `expired_cleanup`、`expired_gfs` 状态徽章。
  - **验证**：`tests/test_backup_cleanup.py` **13 passed**（含 UI 契约静态回归）；本机手工跑过一次真实清理（24 条记录标记 `expired_cleanup`，其中 2 条真实删除了文件）。
  - 默认：开关 **开启**、每任务最少保留 **1 份**、cron `10 3 * * *`；任务表单「保留天数」默认 30 天（`retention_count` 字段当前未在表单开放，需由管理员经接口设置）。
- **交付《AIDBM 用户操作指导手册（详细版）》**（`docs/AIDBM_用户操作指导手册_详细版_20260922.md`，1668 行 / 26 章 + 4 附录）：逐 UI 事实编写（表单按**元素 id → 中文标签**抽取、取值范围取自 `<select>` option），覆盖全部 26 个功能页；含 **12 个场景剧本**（新库首日保护、误删单表、整库误 UPDATE 回到 10 分钟前、可停机/不停机搬迁、磁盘占满、交审计材料、季度演练、克隆测试库、备份失败怎么查、外包脱敏数据、值班例行清单）、11 类错误排障对照表、20 条 FAQ、cron 与关键字段 id 速查。快速版 `docs/AIDBM_用户操作指导手册_20260922.md` 保留给新人首日上手。
- **完整说明见 [readme_20260922.md](readme_20260922.md)**。

### v1.4.12（2026-09-19）

- **批量修复「引用了但从未导入/定义」的运行时崩溃（9 组、11 处）**
  - **背景**：用户连续反馈两处 `NameError`（AI 助手页 `needs_confirm`、操作日志页 `contract`），属同一类"用了但没导入"缺陷。本轮改为新增基于 `symtable` 的全仓静态检查（186 个文件）一次扫出全部同类隐患，逐个核实后修复，检查器复跑 **0 处残留**。
  - **用户可见崩溃**：① 操作日志页 `contract` 未导入（`api/logs.py`）；② AI 告警页 `contract` 未导入（`api/ai_alert.py`，同一隐患尚未爆出）；③ AI 助手按自然语言点名执行任务时 `_apply_intent_tiebreak` **全项目从未定义**（必崩）——已按 `_INTENT_TOKENS` 既有设计补齐：命中"物理/逻辑/增量/全量/实时"等强意图词的任务整体前移，命中唯一时可直接执行，命中多个或只有"备份"这类弱词则交回用户澄清。
  - **功能级致命（此前 100% 失败）**：① 跨主机全实例恢复（PG/金仓）脚本里 `{db}` 被当成 Python 变量，构造命令即 `NameError`；② MySQL/MariaDB 全实例 tar 引用未定义的 `task`（且调用方未传真实风味），GTID 跳过分支必崩；③ PG 系远端 `dumpall` 全实例函数签名缺 `tool_path`，调用方传了该参数 → `TypeError`，函数体又引用它 → `NameError`，两条路都断。
  - **其余**：金仓 JDBC 探测兜底参数名笔误、实时同步轮询缺 `os`/`traceback`、MongoDB 恢复解压缺 `subprocess`、自定义引擎恢复校验把 `shlex.quote` 写成 `shlex_quote`、巡检报告详情缺 `json`。
  - **验证**：静态检查 186 文件 0 隐患；10 个改动模块导入冒烟通过；`test_ai_agent`/`test_ai_alert`/`test_ai_alert_taskdetail`/`test_api_contract`/`test_custom_backup` **145 passed / 8 failed**（8 项与改动前完全同一批旧断言，零回归）；新增意图消歧用例 6/6 通过。
- **两天完整说明见 [readme_20260919.md](readme_20260919.md)**（含 v1.4.11 同期入库的对象存储备份、无 Agent 能力体系、API 契约与离线文档、代码图谱生成器、质量门禁五项新增能力）。

### v1.4.11（2026-09-19）

- **文件备份：单个文件源「备份失败 + 原因空白」（用户反馈，问题 1）**
  - **根因**：源路径填单个文件时，引擎仍按目录处理（`cd` + `tar -C` 目录），且远端打包的 stderr 被 `2>/dev/null` 吞掉，导致失败消息是「源打包失败: 」——冒号后面什么都没有，无法定位。
  - **修复**：新增源路径**真实探测**（一次 SSH 用 `-d/-f/-e` 判定目录/文件/其它/不存在）；单文件源改用 `-C <父目录> <文件名>` 打包并在归档内独立存根；打包失败必带 **rc + 真实 stderr + 实际执行的命令**（stderr 为空时显式说明「命令未输出任何错误信息」并打印命令原文），杜绝空白原因。
  - **顺带修掉三个同类隐患**：① 源路径不存在/不支持时**提前失败**，不再产出「成功但空包」的假备份；② `exclude_patterns`（排除规则）此前界面有、代码从未生效，现已贯通本地/远端四种传输组合；且快照会记录当次规则，规则变更后不再把"规则变了"误判成"文件被删除"而静默漏备；③ 远端打包改为**流式落盘**，不再把整个归档攒进内存（大目录会 `MemoryError`，而 `MemoryError` 的报错文本是空的）。
- **MySQL 全实例备份：`mysqldump: Got errno 28 on write` 且失败文案误导（用户反馈，问题 2）**
  - **磁盘写满不再只看得见一句天书**：逐库 dump 失败时识别 ENOSPC，直接给出**哪个路径满了、各自还剩多少、怎么处置**（清理分区 / 改产物根目录 / 用 `BP_WORK_DIR` 指定更大的临时工作目录）；关键错误行会自动从 mysqldump 的无关警告（如 `column statistics not supported`）中挑出来，不再被噪声盖住。
  - **不再默认用 `/tmp` 当中转**：临时工作目录改到**产物所在分区**的 `.bp_work`（`/tmp` 常是小分区或 tmpfs，大实例一写就满），可用 `BP_WORK_DIR` 环境变量指定。
  - **备份前空间预检（真实生效）**：用数据库自身数据估算本次落盘量，明显不够就**在动手前终止**，不让用户跑几分钟才失败。估算口径为「逻辑统计 vs InnoDB 物理文件大小逐库取大者」——只用 `information_schema` 的 `DATA_LENGTH` 会严重低估（InnoDB 统计是采样值且刷新滞后，实测刚灌 4MB 的表只报 16KB）；物理大小按版本兼容查询（MySQL 8.0+ 用 `innodb_tablespaces`，5.6/5.7 与 MariaDB 用 `innodb_sys_tablespaces`，PG 系用 `pg_database_size()` 本身就是真实占用）。
  - **第二道防线**：逐库 dump 之间检查磁盘余量，若已放不下下一个库就**就地终止并说明进度**（已完成 n/N 个库），而不是把设备写满才炸。
  - **失败文案按原因分流**：未纳管 SSH 时的兜底提示不再一律写「请纳管 SSH 备份机」——磁盘满给出清空间指引、客户端缺失给出工具安装/`tool_path` 指引、连接认证失败给出地址端口账号口令核对指引，其余才提 SSH。
- **新增开发者工具：代码图谱生成器**（`scripts/gen_code_graph.py`，纯标准库、零第三方依赖、只 `ast.parse` 不执行被分析代码）：一次扫描产出 `docs/code_graph.md`（人读）+ `docs/code_graph.json`（机器读），覆盖分层架构与模块依赖、枢纽模块、循环/越层依赖体检、332 条 REST 路由索引（METHOD+URL+handler）、页面→JS→接口链路、元数据库表访问热点、关键业务链路与「想改 X 先看哪些文件」。人工注解（链路/指引）每次生成都做存在性校验，失效即标 ⚠；`--diff` 看结构漂移，`--strict` 可在 CI 中拦截不可信数据（当前 ERROR 0）。用于替代"改一个功能要先通读几万行代码"。
- **可重复执行的回归脚本**：新增 `tests/e2e_v1411_fixes.py`（真实执行、不仿真，10 项断言：单文件源 / 目录源 / 排除规则生效 / 源不存在提前失败且原因非空 / 目标分区写满报真实 Errno 28；MySQL 全实例成功产物校验含中文 / 2MB 工作目录**备份前**终止 / 连接失败原因分流 / 估算失效时第二道防线），实测 **10/10 通过**（免密 MySQL 实例 + tmpfs 真实制造 ENOSPC）。运行：`.venv/bin/python tests/e2e_v1411_fixes.py`（可用 `--mysql-host/--mysql-port/--mysql-pwd` 指定实例）。
- **回归**：文件备份端到端 **13/13 通过**（单文件→远端、目录+排除规则、源不存在、单文件→本地、打包前文件被删五类场景，真实 SSH 环境 192.168.220.137）；全实例端到端 **12/12 通过**（含 2MB tmpfs 上真实制造的 ENOSPC，验证「备份前终止」与写满时的诊断均生效）。全量 pytest 与 `git archive HEAD` 快照同命令基线对比 **170 failed / 292 passed / 1 skipped / 30 errors，与基线完全一致，零回归**（failed 项均为既有用例间共享临时库导致的存量冲突）。
- **完整说明见 [readme_20260919.md](readme_20260919.md)**（同批入库的还有对象存储备份、无 Agent 能力体系、API 契约与代码图谱生成器）。

### v1.4.10（2026-09-17）

- **MySQL 本机（备份平台与数据库同机）全实例备份失败——四个真实缺陷修复（用户反馈，本次重点）**
  - **根因（内存）**：本机全实例备份用 `capture_output=True` 把**整个** mysqldump 产物读进内存后才写盘。平台与数据库同机时内存被数据库占用，Python 抛 `MemoryError`——而 `MemoryError` 的 `str()` **是空字符串**，最终上报成「MySQL 全实例备份失败: 」这种看不到任何原因的消息；用户侧表现就是"备份跑了 5 分多钟，最后突然失败，产物 0 字节"。已改为 **stdout 直连文件流式落盘**，内存占用恒为管道缓冲大小、与产物大小无关。真实 122MB 库实测：平台 RSS 160→182MB（**仅 +22MB**），4.2 秒成功，包内 `.sql` 未压缩 128,006,222 字节。
  - **凭据被本机配置覆盖**：平台机的 `/root/.my.cnf` 优先级高于 `MYSQL_PWD`，导致任务里密码填错也能"备份成功"（实际连的是 my.cnf 里的账号）。全实例的枚举库 / mysqldump / 恢复灌入三处已统一加 `--no-defaults`，密码错误现在会**如实失败**并提示 `ERROR 1045 Access denied`。
  - **失败文案误导**：未纳管 SSH 时旧消息写「请在数据库服务器上纳管 SSH 主机」，而同机场景本机客户端才是正解。现在数据库地址即平台本机（或 SSH 目标即本机）时**直接走本机**，失败只报本机真实原因。
  - **空原因消息兜底**：异常统一用 `str(e) or type(e).__name__`，杜绝「失败: 」后面一片空白；枚举库失败时透出真实的连接/认证 stderr。
- **Oracle 11g 端到端真实测试通过**（192.168.220.168，实例 orcl11g）：逻辑备份 expdp、物理备份 RMAN（294MB 备份片）、恢复（impdp 真实导入，数据状态真实回退）、实时（LogMiner 真实捕获 redo/undo SQL）、恢复校验（RMAN VALIDATE + 真实抽取数据文件 / impdp SQLFILE）五类全通过，报告见 `docs/oracle_11g_e2e_report_20260917.md`。配套修复：11g 不能用 oracledb thin（DPY-3010）改走 JDBC 兜底、SSH 握手抖动重试（"Error reading SSH protocol banner" 不再直接判失败）、`rt_supervisor` 陈旧锁只判心跳不判进程存活导致守护静默不启动。
- **实时保护链路去仿真**：CDC 因"能力不足 / 客户端缺失"（如金仓缺 `sys_receivewal`、达梦缺 dmPython）**不再静默降级为仿真日志流**——仿真恢复点不能作为 RPO/RTO 依据，现默认置 FAILED 并写 error 日志（开关 `RT_ALLOW_SIMULATED_FALLBACK`，默认 false）。仅 `DEMO_MODE=on` / `demo_only` / `rt_mode=sample` 三种**用户显式要求**的演示场景仍允许仿真。
- **对象存储密钥解密**：`storage_targets.secret_key` 落库为密文（`enc:`），此前直连 MinIO/S3 未解密导致 `AccessDenied`；统一在存储后端工厂入口解密，覆盖生命周期、分层复制与手工复制等全部调用方。
- **文档同步**：`feature_manifest` §3.2 / §9、`offline_ops_manual` §5.3、`product_design_spec` 按真实状态更新（含远程通道大实例产物仍会进内存的已知边界）。
- **回归**：`test_backup_restore_all` 18 failed（既有基线，与改动前一致）、`test_rt_journal` 48 passed，零回归。

### v1.4.9（2026-09-16）

- **数据迁移 / 同步真实端到端测试与六个缺陷修复（本次重点）**：对 MySQL 8.0.40 / MySQL 5.7.44 / MariaDB 10.11.19 / PostgreSQL 14.12 四实例实跑 **9 条真实链路**（4 条迁移 + 5 条同步，含单表与全库 `full_db_migrate`）。核验口径为直接查目标库行数、样本值与 `information_schema` 的主键 / 自增 / 列类型 / 默认值，**不采信平台状态**。
  - **自增丢失**：MySQL/MariaDB 源的自增只存在于 `INFORMATION_SCHEMA.EXTRA`（`COLUMN_DEFAULT` 为 NULL），目标表因此丢自增，后续写入主键冲突；改为还原 `AUTO_INCREMENT`，非主键自增列补 `UNIQUE KEY`。
  - **PG → MySQL 整表建表失败**：PG serial 的 `nextval('seq'::regclass)` 被直接拼进 MySQL DDL 报 1064；新增 `_mysql_default()`，序列默认值转自增、函数默认值换算、`'x'::type` 字面量剥除类型转换，无法换算的原生表达式不生成 DEFAULT（宁可缺默认值也不让整表建不起来）。
  - **时间默认值精度**：`DATETIME(6) DEFAULT CURRENT_TIMESTAMP` 报 1067，改为与列精度一致的 `CURRENT_TIMESTAMP(6)`。
  - **跨源类型名归一化缺失**：PG 的 `CHARACTER VARYING` 取首词后匹配不到分支而落到兜底 `TEXT`，`varchar(50)/(100)` 长度丢失；新增异源类型名归一化表。
  - **"假成功"掩盖失败**：全库迁移 success 只看行级错误数，整表建表失败时"读 0 写 0 错误 0"被判成功，直到校验阶段才抛难定位的错误；改为有失败表一律判失败。
  - **元数据契约**：`ColumnMeta` 的 `is_primary` / `auto_increment` 由插件间动态属性正规化为字段。
  - **目标侧保真实测**：`id int(11) auto_increment`（真实插入得 id=6）、`varchar(50)`、`decimal(12,3) DEFAULT 0.000`、`datetime DEFAULT CURRENT_TIMESTAMP`、主键 `PRIMARY KEY (id)` 全部保留。
- **首页运营态势补齐四项此前标注未实现的指标**：恢复演练通过率（只计已出结果的演练，pending/running 不计入分母）、副本异地复制成功率、失败率环比、保护对象覆盖率；`_insights()` 的保护态势与近 7 天趋势改为 **SQL 全表聚合**，避免"最近 500 条采样"把多数任务误判为从未备份。
- **备份恢复链路稳健性**：跨主机恢复支持 zstd/gzip 产物解压（目标机无解压工具时在平台侧解压，遵守数据库服务器零安装）、远端 mysql 绝对路径注入、剥离 `mysqldump --databases` 自带 `CREATE DATABASE/USE`（否则数据被写回源库名）、导入前清 GTID 避免 1840、远端真实错误回传；新增 `_run_with_stdin` 保证 BLOB 与二进制列无损；Oracle 连接串口令加引号与 expdp `DIRECTORY` 必填（ORA-39145）；SQL Server `RESTORE ... WITH MOVE` 位置修正；分层复制支持目录型产物打包。
- **新增 `scripts/api_audit.py`**：自动发现全部 `/api` 路由并逐个真实请求，抓 5xx、非 JSON 响应、200 但业务失败、写接口错误处理不当与鉴权缺失五类缺陷（与压测脚本互补：压测看并发吞吐，本脚本看正确性）。
- **文档**：新增设计思想、产品设计说明书（含 G1–G13 产品化差距清单）与 Acronis / Yak Ops 两份对标分析。
- **回归**：`test_link_sources_contract` + `test_rt_journal` **59 passed**；全量 pytest 用 `git archive HEAD` 快照做同命令基线对比，**171 failed / 291 passed → 170 failed / 292 passed**，零回归且净修复 1 条（`/rt-timeline` 用例过期，已改为断言跳转目标的承载页）。

> 完整测试矩阵、缺陷根因与核验记录见 [readme_20260916.md](readme_20260916.md) 第八章。

### v1.4.8（2026-09-16）

- **Neo4j 图数据库备份引擎（第 10 个数据库引擎）**：三通道真实备份——官方离线 `dump`（社区版/企业版，Docker 场景按官方做法 `docker stop` → 临时容器 dump → `docker start`，避免抢 `database_lock`）、企业版在线 `backup`（不停机、`--type=DIFF` 永久增量，只拉回新增产物）、APOC 在线导出（Cypher / JSON / CSV，跨版本迁移与审计）；恢复通道一一对应（`load` / `restore` / `apoc.import.*`）。连接探测 cypher-shell 优先、回退官方 HTTP 事务接口；能力按**真实情况**声明（无物理备份通道、不支持全实例与同步）。
- **虚拟机备份（整机，/vm）**：新增 `core/vm` 子系统——PVE / KVM(libvirt) / ESXi / Hyper-V 四种平台纳管 → 保护策略 → 恢复点（PITR，全量/增量/合成全量 + change_token 永久增量）→ 原地还原 / 克隆新 VM（隔离网络、改 MAC、TTL 自动销毁）/ **SureBackup 式自动恢复验证**（隔离网络真实拉起 VM 做心跳·端口·HTTP 健康检查，不通过不罢休）→ RPO 偏离报告。复用平台既有调度、记录、保留、存储分层与告警，虚拟化平台侧零安装零 agent。
  > **注意：本模块尚未在真实虚拟化环境做端到端验证（无可用 PVE/ESXi/Hyper-V/libvirt 环境），暂不建议生产使用，待测试优化。**
- **页面结构收敛**：「实时备份（PITR 准 CDP）」与「CDC 变更捕获与回放」合并为 `/realtime` 一个入口（页内标签页）；「数据库类型」并入「数据库备份」页标签页；`/cdc`、`/rt-timeline`、`/db-adapters` 旧入口保留 302 重定向并带深链参数。
- **修复**：数据库类型面板按钮全部失效（面板内联脚本早于 `bkp-core.js` 执行，`BKP` 未定义导致初始化中断）；CDC 面板 `BKP.api` 调用签名误用与按钮选择器串绑；Neo4j 无 JDBC 通道被误判为连接故障；静态资源版本号更新。

> 本次更新的完整说明（含三通道对比、VM 数据模型与支持矩阵、缺陷排查记录与后续计划）见 [readme_20260916.md](readme_20260916.md)。

### v1.4.7（2026-09-15）

- **大库备份提速 + 断点续传（本次重点）**：10GB 级库备份从"必然超时重跑"变为可稳定完成。
  - **根因定位**：SSH 数据通道旧实现 `out += sess.recv(65536)`——bytes 不可变，每轮追加都要把已有全部数据 memcpy 一遍（O(n²)）。累积到 1.4GB 时单次追加要复制 1.4GB，实测吞吐掉到约 600KB/s（与现场现象吻合）；叠加"每轮最多 64KB + 无数据固定 sleep 50ms"（等效限速约 1.3MB/s）。
  - **修复**：统一重写为 `_ssh_exec_stream`——流式接收、256KB 块、仅在无数据时 sleep 2ms、SSH 窗口 2MB→16MB / 单包 32KB→128KB；新增 `_ssh_exec_pipe_to_file()` 边收边写盘（内存恒定，不再把 10GB 产物攒在内存里）。
  - **服务端零安装提速**：限速改由平台侧实现（`rate_kbps`），不再依赖数据库服务器安装 `pv`。
  - **实测**：300MB 数据流旧实现 17 分钟仍未传完，新实现秒级完成（详见 `docs/backup_perf_20260915.md`）。
- **断点续传（大库必备）**：MySQL/MariaDB 逻辑备份改为两段式——远端后台 dump 落盘（`setsid nohup`，SSH 断开也继续）+ 平台按 offset 增量拉取（边导出边传）。中断 / 超时 / 平台重启后**从已传字节继续，不重跑 dump**；断点元数据默认保留 12h，成功后自动清理远端暂存与本地半成品。实测：`kill -9` 中断在 208KB，重跑自动续传完成，产物解压 270MB / 52 万行完整一致。
- **任务级高级选项（超时 / 重试 / 续传）**：新增 5 个字段（执行超时、空闲超时、失败重试间隔、失败重试次数、断点续传开关），存 `extra_options`。
  - **执行超时默认 0 = 不限**（旧版写死 3600s，10GB 库必然被砍掉后从头重跑）。
  - **空闲超时默认 1800s**：连续这么久没有任何数据才判失败，区分"大表读得慢"与"真卡死"。
  - **失败重试间隔默认 60s**、重试次数默认 3（旧版 5s 指数退避，且重试＝从头重跑）。
  - 全局默认可用环境变量覆盖：`BACKUP_CMD_TIMEOUT` / `BACKUP_IDLE_TIMEOUT` / `BACKUP_RETRY_INTERVAL` / `BACKUP_RESUME_ENABLED` / `BACKUP_RESUME_TTL` / `BACKUP_REMOTE_STAGE`。
- **断点续传扩展到全部产物形态（固定产物）**：物理备份 tar / Oracle Data Pump `.dmp` / SQL Server `.bak` / 达梦备份集 / 自定义脚本产物，此前因"不产生 rc 标记文件"而未接入，现按同一模式打通：
  - **结束判定差异**：逻辑备份有 rc 标记；固定产物改用**「远端文件连续 N 秒不再增长」**判定写盘结束（`BACKUP_STABLE_SECS`）。
  - **不重跑昂贵备份**：远端路径改为**确定性**（按任务固定）+ `.bkdone` 完成标记 → 拉回中断后重试**跳过备份执行**（xtrabackup / pg_basebackup / RMAN 可能跑数小时）直接从断点续传；成功拉回后仍照原规则清理，数据库服务器**零残留**。
  - 覆盖：MySQL/MariaDB 物理（xtrabackup / mariabackup）、PG 系与金仓 `*_basebackup`、Oracle RMAN 备份片与 expdp、SQL Server FULL/DIFF/LOG、达梦联机/dmrman、自定义脚本产物（详见 `readme_20260915.md` §3.4）。
- **可观测性**：SSH 传输与 SFTP 拉取每 30s 输出进度（已传大小 + 速率 MB/s）到操作日志，大库备份不再"黑屏干等"。
- **修复**：`_sftp_pull_incremental` 中 `has_rc` / `stable_secs` 两个变量未定义（上一轮中断留下的半成品，必然 `NameError`），随本次续传改造一并补齐并参数化。
- **修复**：`remote_has_tool` 另起 SSH 连接失败时会被误判成"没装 zstd"→ 改用当前连接 `command -v zstd` 探测，避免大库备份白白丢掉压缩。

> 本次更新的完整说明（含 O(n²) 根因分析、逐项实测数据、任务级参数表与已知边界）见 [readme_20260915.md](readme_20260915.md)。

### v1.4.6（2026-09-15）

- **全面压力测试与高并发加固（本次重点）**：新增 `scripts/stress_test_full.py` 一键全链路压测（6 阶段：批量建任务 → 批量触发备份 → 落库对账 → 全接口压测 → 数据返回校验 → 混合读写 + 写接口并发，结果可落盘 JSON）。**1200 个备份任务 / 并发 150 实测：全程 0 个 5xx、0 条平台 ERROR 日志、无 SQLite "database is locked"、无请求超时**（详见 `docs/stress_test_report_20260915.md`）。
  - 压测数据：批量建任务 QPS 159.5 / P95 1298ms；批量触发备份 1200 次全部 success；全接口（自动发现 112 个 GET）× 5 轮 QPS 81.8、P95 1271ms；混合读写 30s、2637 次请求 QPS 84.2；写接口并发 QPS 208.4；数据返回校验 18/18 通过；平台 RSS 峰值 360MB、线程峰值 172。
  - 落库对账（B2 阶段）：每条触发都留记录，success 记录 `size_bytes > 0`、`sha256` 齐全、产物文件真实存在，杜绝"假成功"。
- **修复压测暴露的 5 个并发缺陷**：
  1. **调度器 reload 并发竞态（最严重）**：`reload_scheduler()` 遍历 job 快照后逐个 `remove_job()`，并发建/删任务必抛 `JobLookupError` → **HTTP 500**（60 并发即触发 11 次）。改为「序号 + 执行锁」**请求合并**（并发 N 次 reload 只真正重建 1~2 次）并对 `remove_job` 容错。
  2. **内置 Web 服务未开多线程**：`app.run` 缺 `threaded`，批量提交排队超时。新增 `config.WEB_THREADED`（默认开，环境变量 `WEB_THREADED=0` 可关）。
  3. **SQLite 无 busy 超时**：并发写元库风险。`get_conn()` 增加 `timeout=30` + `PRAGMA busy_timeout=30000` + `synchronous=NORMAL`。
  4. `GET /api/tasks/{id}/list-tables` 目标库连不上时返回 500 → 改为 **400 + error 文案**（属配置/环境问题，不再误报为服务端异常）。
  5. `GET /api/records` 不支持分页（固定 500 条）→ 支持 `limit`（上限 500 保护）。
- **性能调优结论**：备份执行吞吐约 13~15 个/秒，瓶颈是单次备份固定开销（元库写锁 / 日志 / 产物复制与 sha256），**非并发度**（`max_concurrent_backups` 2→16 后 QPS 仍 14.5，无提升），生产建议 `gunicorn -w 4 --threads 8` 承载。
- **全类型自定义备份/恢复脚本 + 行级 CDC**（详见 `docs/custom_backup_guide.md`）：任务 `backup_mode=custom` 可自定义脚本（经 SSH/SFTP 在数据库服务器执行，产物拉回并计算真实 size/sha256），统一入口 `base.py run_backup()/run_restore()`；新增行级变更数据捕获（`core/cdc/rowlevel.py`、`api/cdc.py`）与对应页面/单测 `tests/test_custom_backup.py`。

### v1.4.5（2026-09-12）

- **可插拔数据库类型**：新增「数据库类型」页，界面即可新增/编辑/停用/删除一种数据库（填脚本模板 + 能力声明即可用于备份/恢复）。适配器 → `db_adapters` 表 → 运行时渲染为 `CustomDBEngine` 注入引擎注册表，与 10 个内置引擎走**完全相同的调度链路**（cron/保留策略/三级存储/重删/告警全部复用）；`/api/meta` 动态返回类型与端口，任务表单无需改代码即可选到新类型。
  - 脚本模板 `{{KEY}}` 占位统一渲染为 `${PLATFORM_KEY}` shell 变量引用，**脚本文件不落明文密码**；`PLATFORM_*` 由任务参数注入
  - 删除被备份任务引用的适配器会被拒绝并提示任务数；支持「从模板复制」与远端连通性测试
- **用户与角色管理（RBAC）**：新增「用户管理」页，多用户登录 + 24 个权限点 + 3 档内置角色（`admin` / `operator` / `viewer`）。
  - 密码 PBKDF2-HMAC-SHA256（20 万次迭代，标准库实现，无第三方依赖，离线可打包），格式 `pbkdf2_sha256$<iter>$<salt>$<hash>`
  - 侧边栏 25 个菜单按权限自动隐藏；`permission_required()` 装饰器在 API 层二次校验（前端隐藏失败仍会 403 兜底）
  - 用户可叠加附加权限（`permissions` 字段）；支持管理员重置密码、用户自助改密、`must_change_password` 首登改密提醒
  - 兼容升级：`users` 表为空时自动用 `config.WEB_USERNAME/WEB_PASSWORD` 种子首个 admin；旧会话（字符串 user）自动兼容；外部 API Token 调用方不受影响
- **本地备份存储位置（L1 落点）可见可配置**：生效优先级「界面配置（`system_config.backup_root`）> 环境变量 `BACKUP_ROOT` / `config.json` > 程序目录 `backups` 兜底」，实时日志与实时文件目录跟随根目录；存储管理页新增卡片展示实际路径、来源与磁盘用量，`GET/PUT /api/storage/local-root` 支持在线改路径（路径校验 + 写探测 + 可选迁移历史备份）；启动与运维日志明确提示持久化风险（安装目录内 / 容器未挂卷告警）。
- **失败可定位的日志体系**：日志目录可写性兜底（配置目录不可写时降级并标识来源）、`platform.log` / `error.log` 大小轮转（20MB × 10）、`faulthandler` 段错误兜底（`crash.log`）、启动横幅打印运行形态 / PID / 日志 / 备份 / 元数据库路径；全链路脱敏（口令、令牌、连接串）；每次备份 / 恢复 / 校验生成**独立详细日志**（`logs/oper/`，含完整执行命令与输出）。
- **数据迁移与同步：全库字段类型保真映射（本次重点）**：类型映射升级为三层架构——预检矩阵（`core/sync/type_matrix.py`）→ 列元数据真实精度（各插件 `list_columns`）→ 建表 DDL 方言。覆盖 **7 种数据库（PostgreSQL / 金仓 / MySQL / MariaDB / Oracle / 达梦 / SQL Server）× 7 个目标库** 的偏门类型：
  - PG 系：数组 `integer[]` / `text[]`、`jsonb` / `json` / `jsonpath`、RANGE 族、`hstore` / `tsvector` / `citext` / `ltree`、`inet` / `cidr` / `macaddr`、`character varying`、`timestamp with time zone`、`interval`
  - MySQL 系：`ENUM` / `SET`（同库原写法透传）、`YEAR`、`BIT(n)`、空间族、`VECTOR(n)`、`TINYINT(1)`、无符号整数升位
  - Oracle：`RAW` / `LONG RAW` / `LONG`、`ROWID` / `UROWID`、`XMLTYPE`、`SDO_GEOMETRY`、`ANYDATA` 族、`BFILE`、`PLS_INTEGER` / `BINARY_INTEGER`、`INTERVAL YEAR TO MONTH / DAY TO SECOND`
  - SQL Server：`UNIQUEIDENTIFIER`、`HIERARCHYID`、`GEOGRAPHY` / `GEOMETRY`、`SQL_VARIANT`、`ROWVERSION` / `TIMESTAMP`、`DATETIME2` / `DATETIMEOFFSET` / `SMALLDATETIME`、`MONEY` / `SMALLMONEY`
  - 达梦 / 金仓：`TEXT` / `LONGVARCHAR`、`IMAGE`、`ST_GEOMETRY`、`BIGDATETIME`、`SERIAL` / `INT2` / `INT4` / `INT8`
  - 修复阻断型缺陷：带修饰类型名（`decimal(12,3)` / `varchar(100)`）精确比较失败导致全部落兜底 `VARCHAR(255)`（数值列退化为字符串列）；TEXT 与 BLOB 共用协议类型码 252 被误判为二进制（中文数据损坏）；多词类型（`character varying` / `timestamp with time zone` / `long raw`）被截断；`integer[]` 数组映射落空返回 `None`；SQL Server 的 `TIMESTAMP`（ROWVERSION 别名）覆盖全局时间戳语义；`PLS_INTEGER` / `int2` / `serial` 别名触发 KeyError；`DATETIMEOFFSET` / `BIGDATETIME` / `INT4RANGE` 等源类型名被原样输出到目标库（建表直接失败）
  - 建表端新增跨源兜底 `matrix_suggest()`：异库特有类型经统一矩阵翻译，不再一律落 `VARCHAR(255)` / `NVARCHAR(4000)` / `VARCHAR2(4000)`；MySQL 侧修正 `INT UNSIGNED`、`INT4RANGE`、`TIMESTAMP WITH TIME ZONE` 三处会生成非法 DDL 的路径
  - 冒烟验证：**1281 组映射组合，目标方言语义违规 0**；长度与精度保真断言全通过（`varchar(100)→VARCHAR(100)`、`decimal(12,3)→DECIMAL(12,3)` / `NUMBER(12,3)` / `NUMERIC(12,3)`）
- **MariaDB 打通**：连通性探测注册 `mariadb`（协议兼容复用 MySQL 实现，此前 `src_db_type=mariadb` 预检查直接失败「未知数据库类型」）；迁移计划与数据同步（含全库迁移 `full_db_migrate`）双向真机实测通过，中文与二进制数据逐值一致；`db_adapters` 表迁移（存量库幂等补齐）；实时同步（Binlog CDC）已支持 MySQL / MariaDB 源。
- **遗留问题优化（5 项闭环，真实环境验证）**：
  - **MariaDB 源实时同步放开**：Binlog CDC 源库判定由「仅 `mysql`」扩为 `mysql` / `mariadb`（同协议族：`SHOW MASTER STATUS`、ROW 事件、CRC32 校验、TableMap 事件兼容）；MariaDB 10.11 → MySQL 8.0 端到端实测通过（快照 3 行 + 源插入 1 行 + 目标内容一致 + 任务 `success`）。顺带修复**停止响应**：原先 `for event in stream` 阻塞读要等源库产生下一个事件才回到停止检查点（实测 40s+），现停止信号置位后由看门狗线程 `shutdown(SHUT_RDWR)` 打断底层 socket（pymysql 的 `close()` 不 `shutdown`，Linux 下无法唤醒已阻塞的 `recv`）——MariaDB 源停止响应 **0.0s**
  - **预检查先自动建库**：`target_database` 检查项前置到连通性检查之前（MySQL / MariaDB 目标库不存在时自动建库），不再以 `1049 Unknown database` 提前判失败（与「数据迁移」页行为对齐）；非 MySQL 目标给出明确的人工建库诊断
  - **同步任务状态显示修正**：`status` / `last_status` 双写 + 列表「终态优先」归一 + 运行态每 3s 自动刷新，不再长期显示 `never`
  - **原 fail 组合改为可落地方案**：带时区时间戳 → `DATETIME(6)`（按 UTC 归一、保留微秒、规避 `TIMESTAMP` 的 2038 上限）、`INTERVAL` → `VARCHAR(64)`、`TIME` → `VARCHAR2(16)`、`ENUM` / `SET` → `VARCHAR2(最长枚举值)`；MySQL / Oracle 建表端同步跟随，类型矩阵无解项由 **32 → 7**（其余为自定义类型并提示人工确认）
  - **空间类型跨库提示补全**：统一为「需人工确认」的 warn，并在映射说明中给出目标库扩展与转换要求（PG / 金仓 PostGIS、达梦 DMGEO、Oracle Spatial）及 SRID、几何结构确认项
- **物理备份与恢复加固**：
  - **目录形态产物校验**：物理备份（xtrabackup / mariabackup / pg_basebackup）未打包时产物是**目录**，此前按「文件」校验会被误报「文件不存在」（MariaDB / MySQL 物理全量与增量均命中）；现按目录级校验，空目录 / 零字节直接判失败，并以备份标志文件（`xtrabackup_checkpoints` / `mariabackup_checkpoints` / `backup-my.cnf` / `backup_label` / `PG_VERSION`）作为「数据库可识别的可恢复产物」证据，指纹（文件数 / 总字节 / 标志文件）写入校验说明
  - **空增量层清理**：增量基不存在时自动退化为全量，残留的空增量目录会被恢复链识别为增量层并导致 apply 报 `cannot open .../xtrabackup_checkpoints`；现自动清理空目录，且恢复链构建时剔除无效增量层（空目录 / 无 checkpoints）
  - **物理恢复校验改为整实例级**：物理恢复是数据目录级，任务表单的 `target_db` 属逻辑恢复语义常不成立；校验改为先查目标库、不存在则回退实例级（库数 + 业务表数），业务表数为 0 时如实判失败，消除「查不到表仍报通过」的假通过

> 本次更新的完整说明（含逐库类型映射对照表、验证记录与已知边界）见 [readme_20260912.md](readme_20260912.md)。

### v1.4.4（2026-09-09）

- **Docker 镜像自足**：备份工具（xtrabackup / mariabackup 等）烘焙进镜像，启动即用、零外部挂载
- **fix(db)**：新建数据同步任务时 `sync_tasks` 缺 `precheck_sample_rows` 列，导致全新目标库预检失败

### v1.4.3（2026-09-09）

- **fix(probe)**：MySQL / PostgreSQL / Redis / MongoDB 连通性探测改为原生驱动优先
- **fix(mysql)**：8.0 dump 跨版本恢复兼容——目标为 5.7 / MariaDB 时自动降级 `utf8mb4_0900_*` 排序规则

> 更早版本（v1.0.0 ~ v1.4.2）发布历史见仓库 Git Tags。

## 许可证

MIT（社区版免费供个人学习、内部部署与中小规模生产环境使用。企业级增强请联系作者：📧 `1547358466@qq.com`）
