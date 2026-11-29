# 客户端资源紧张场景优化（2026-11-27）

> 现场问题：被备份的数据库服务器「磁盘小 + 数据量大」时，AIDBM 备份会把客户端拖垮
> ——客户端 `/tmp` 被整份产物写满（甚至 `/tmp` 是 tmpfs 时直接吃内存），备份进程
> 与业务抢 CPU/IO，影响生产。

## 一、调研结论（代码事实）

| 分类 | 通道 | 客户端落盘 | 峰值 | 说明 |
|---|---|---|---|---|
| 已流式 | 文件/目录备份、OS 备份（Linux/Windows）、容器备份（产物直出） | 0 | 0 | `_ssh_exec_pipe_to_file` |
| 已流式（**本轮改为默认**） | MySQL / MariaDB / TiDB / OceanBase 逻辑（mysqldump）；PG / 金仓 / openGauss / 磐维 / 瀚高 / 优炫 逻辑（pg_dump / gs_dump / sys_dump） | 0 | 0 | 旧默认先落客户端 `/tmp/bk_stage` 再增量拉回 |
| 仍落盘（可回退） | MySQL 全实例逐库 tar；Redis（`redis-cli --rdb` 必须写文件）、MongoDB（可改 `--archive` 到 stdout） | 1 份 | 1 | 需逐引擎改造，见待办 |
| 本质必须落盘 | xtrabackup `--target-dir`、Oracle expdp/RMAN、达梦 dexp/dmrman、SQL Server `BACKUP DATABASE` | 1 份（达梦/OpenGauss 打包曾有 2 份峰值） | 1–2 | 数据库自带工具限制，只能控位置/优先级/并发 |

其它事实（改造前）：
- 远端暂存目录：`config.BACKUP_REMOTE_STAGE`（默认 `/tmp/bk_stage`），任务级 `extra_options.backup_stage_dir`；已有 tmpfs 规避（`resolve_stage_dir`）但覆盖面不全。
- **没有任何 nice/ionice**：备份进程与业务同优先级抢 CPU/IO。
- **没有按客户端主机的并发限制**：全局并发缺省 2，同一台小盘主机可能同时跑 2 个整库备份，各自写一份暂存 → ENOSPC 的典型触发方式。

## 二、本轮改动

1. **流式直采默认开启**（`core/engines/base.py`、`core/engines/mysql.py`）
   - MySQL 系与 PG 系逻辑备份默认把 dump 的 stdout 直接流到平台，**被备份主机零中间文件**；
   - 需要断点续传时在任务高级选项取消「流式直采」（写 `extra_options.stream_direct=false`），回退「远端落盘 + 增量拉回」；
   - 真机验证：MySQL 2000 行、PG 1500 行，`stream=1 / stage=0`；取消勾选时 `stage=1`（对照成立）。

2. **远端命令统一降优先级**（`core/remote_dump.py::_wrap_login`）
   - 所有远端命令（mysqldump / pg_dump / xtrabackup / RMAN / expdp / dexp / tar / kubectl …）自动包成 `nice -n 19 ionice -c 3`；
   - `ionice` 不存在时 shell 内自动退回只 `nice`（不失败）；任务级 `extra_options.remote_nice=false` 可关；
   - 真机验证：远端 `nice=19`、`ionice=idle`；关闭后 `nice=0`。

3. **按客户端主机的并发闸**（`core/scheduler.py::_ConcurrencyController`）
   - 同一台客户端主机同时只允许 1 个备份（全局并发闸保留）；
   - 优先级：`AIDBM_MAX_CONCURRENT_PER_HOST` > `system_config.max_concurrent_per_host` > 缺省 1；`0` = 关闭该闸；
   - 平台本机（host 为空/回环）不参与——本机多实例串行化会明显降低吞吐；
   - 单测：同主机串行、跨主机并行、0=不限、平台本机不限。

4. **消失的 tmpfs 隐患**（`core/remote_dump.py`）
   - `-Fd` 目录格式、`gs_dumpall`、openGauss `-f` 三处原先把中间产物写死 `/tmp`，改走任务暂存目录 `resolve_stage_dir()`（会探测 tmpfs 并换到数据盘）。

## 三、诚实边界与已关闭项（2026-11-28 更新）

- **本质必须落盘的通道**：`xtrabackup --target-dir`、`expdp/dexp`、`RMAN`、`BACKUP DATABASE`、`dmrman`，客户端一定需要一份等量空间；这类场景的正确做法是「把暂存目录指到独立数据盘 + 预检空间 + 单机并发 1」（本轮已做后两者），做不到零落盘。
- **全实例逐库 tar（MySQL/PG 系）** 是「逐库 dump 落 tmpdir + 单条 `tar -czf -` 直出」——第二份整包已消除，但逐库 .sql/.dump 本身仍要落盘（工具只能写文件）。
- **压缩仍在服务端**（zstd / `-Z`）：客户端 CPU 占用未消除。若客户端 CPU 紧张，可在任务里关闭压缩（网络换 CPU），平台侧去重池仍会块级压缩。

### 以下三条已于 2026-11-28 关闭（真机验证）

1. **Oracle 在线热备 2 份峰值 → 1 份**：脚本改为 `tar -czf -` 直出 stdout
   （状态行 `HOTCOPY_OK` 走 stderr，不污染字节流），平台 `stream_cmd_to_file`
   边收边落盘；`hot_copy_stream=false` 保留「落 tar.gz + 断点续传」回退通道。
   顺带修两处：备份目录改 `resolve_stage_dir`（tmpfs 规避）+ **root 预建并
   `chown` 给数据库 OS 用户**（`su - oracle` 在 root 建的 755 目录下 mkdir 会失败）；
   `finally` 清理 work/tar.gz/`hc_*` 脚本（此前列表推导里调 `locals()` 取不到
   外层变量，`_end.sql` 永久残留）。
   真机 171（19c ARCHIVELOG）：`/root/e2e/e2e_oracle_hotcopy_1128.py` **8/8**
   （流式 + 回退双通道产物 101KB/4 成员、`v$backup ACTIVE=0`、远端零残留）。
2. **Windows 全部改走任务暂存目录**：新增 `remote_dump.windows_stage_dir()` /
   `ensure_win_stage_ok()` / `prepare_stage_win()`，默认
   `%ProgramData%\AIDBM\stage`（普通用户可建，不需要提权），可用
   `extra_options.backup_stage_dir` 覆盖，写盘前按盘可用空间预检。
   已接入三处：Windows 文件备份打包、Windows 跨主机恢复包、Windows 操作系统
   备份恢复包（`os_backup.restore_to_windows`）。
   真机 192.168.1.24：`/root/e2e/e2e_win_stage_1128.py` **5/5**
   （打包/恢复包均落 `C:\ProgramData\AIDBM\stage`，`C:/Windows/Temp` 零 aidbm 残留，
   恢复 9 个文件 bigfile.bin 落地）。
   同轮还修了一个真缺陷：Windows 恢复包**解包后删不掉**——清理走 cmd
   `del`，包名含任务名（中文）经 SSH 传过去按 GBK 解析匹配不到，导致整包
   永久留在目标机（实测积了 2 个）。改走 SFTP `remove()`（UTF-8），复跑后
   stage 目录零残留。
3. **「本质必须落盘」通道核实（不是消除落盘，而是消除第二份 + 零残留）**：
   - `xtrabackup --target-dir`：默认 `tar cf -` 直出（1 份 target-dir），用完
     `rm -rf` 回收；`stream_to_pool` 关闭时才回退「落 tar + 断点续传」（主动选择）。
   - Oracle expdp：dmp 必须在 DATA_PUMP_DIR（工具限制），拉回走流式直拉**不再
     二次打包**，成功后 `cleanup_remote_artifacts` 删 dmp/log/marker/expdp 脚本。
   - Oracle RMAN：备份片必须落盘；拉回逐片流式 + 并行，成功后清理片与 marker。
   - **达梦 dexp 修了一个真缺陷**：此前拉回后**从不清理远端 dmp/log 与临时目录**
     （每跑一次就在数据库服务器永久留一份整库产物），现已加 best-effort 清理。
   真机 171：`/root/e2e/e2e_oracle_expdp_1128.py` **4/4**（356KB 原生 dmp 头
   `\x05\x01`、无 gzip/tar、DATA_PUMP_DIR 与 backup 目录零残留）。

**仍存的诚实边界**：Windows 的 `tar.exe` 解包需要随机访问，**解包目标目录**本身
必然落盘（这不是暂存包，是恢复结果）；`xtrabackup`/`expdp`/`dexp`/`RMAN` 各自
必须有 1 份工具产物落盘，物理上无法消除。

## 四、待办（按收益排序）— 2026-11-28 已全部关闭

| # | 待办 | 状态 |
|---|---|---|
| 1 | MySQL 全实例逐库 tar 改单流 tar | ✅ `_mysql_full_instance_script` 用 `tar -czf -`，第二份整包消除 |
| 2 | MongoDB 逻辑改 `--archive` 直出 | ✅ `remote_db_dump_to_file` 默认 `stream_cmd_to_file`（`remote_stage_pull=true` 才落远端 stage） |
| 3 | 达梦/openGauss `tar czf` 二次打包改直出 | ✅ 达梦 dexp 备份集、PG 系 `base.tar.gz` 均 `tar -czf -` |
| 4 | 恢复方向临时包改任务暂存目录 + 预检 | ✅ MySQL/PG 全实例恢复包走 `prepare_stage`，预算按包体积 ×2.2 |
| 5 | Redis 逻辑备份 | ✅ `--rdb -` stdout 直连平台（默认零落盘），`remote_stage_pull=true` 可回退断点续传 |

## 五、2026-11-28 收口（统一入口 + 真机验证）

### 5.1 `remote_dump.prepare_stage()` 统一入口

此前 12 个调用点各自写「resolve → mkdir → 空间预检 → 打日志」，漏任一步就会
重新出现「写客户机 /tmp」「跑到中途 ENOSPC」「无告警」。本轮收敛为：

```python
stage_dir, warn = remote_dump.prepare_stage(
    client, task, kind, label="...", need_bytes=..., need_factor=1.5)
```

已接入：MySQL 全实例（bytes 与流式两条通道）、mysqldump stage 通道、MySQL/PG
全实例恢复包、文件跨主机恢复链、自定义脚本恢复包、Chroma 快照恢复、PG 系表级
恢复归档、达梦 dexp / dimp 恢复 / 产物校验 / PITR、跨主机恢复包。

### 5.2 修掉的真实缺陷

1. **tmpfs 规避首次使用失效**（真机 171 抓到）：`resolve_stage_dir` 直接
   `stat -f` 一个**还不存在**的暂存目录 → 输出为空 → 判成"非 tmpfs" → 返回
   `/tmp/bk_stage`，并把这条错结果缓存 30 分钟。171 的 `/tmp` 是 1.5G tmpfs，
   实测前三次调用全部拿到 `/tmp/bk_stage`。修法：探测前 `mkdir -p`，且
   **只在探测成功时写缓存**。
2. **`fixed_remote_path` 漏传 client**（三处）：Redis/MongoDB/PG 系远端 stage、
   PG 系物理 `target-dir`、`pg_probackup` 目录、openGauss 恢复推送目录此前都
   退回 `task_stage_dir`（不做 tmpfs 规避）——xtrabackup 的 target-dir 恰恰是
   整条链路里最大的一份产物。
3. **远端凭据文件固定同名**：`/tmp/bk_rdump.cnf`、`/tmp/bk_xtrabackup.cnf`、
   `bp_mysql_restore.cnf` 在**同一台数据库服务器并发跑两个任务时互相覆盖**
   （后写者用自己的账号跑别人的任务）。改为 `t<task_id>_<pid>` 唯一名，并落到
   任务暂存目录。
4. **MySQL 物理恢复校验缺空间预检**：prepare 后数据目录上传 + 解包 ≈2 份，此前
   没有任何预检，客户机空间不足要等到 gzip 截断才暴露。现按 2.2 倍预算前置拦截。

### 5.3 真机验证（192.168.220.171，/tmp=1.5G tmpfs、/ 剩 4.9G）

脚本 `/root/e2e/e2e_stage_1128.py`（5/5）与 `/root/e2e/e2e_stage_restore_1128.py`（4/4）：

| 验证点 | 结果 |
|---|---|
| tmpfs 规避 | `resolve_stage_dir` → `/var/tmp/aidbm_stage`（首次调用即生效） |
| Redis 流式备份 | 60006 B、产物头 `REDIS`、客户端 `/tmp` 无新增 |
| MySQL 逻辑 stage 通道 | 2229 B，远端凭据文件跑完零残留 |
| 空间预检 | 1TB 预算 → `RuntimeError`（不降级继续写盘） |
| 恢复方向 pre stage | 正常返回 + 同分区告警 |
| MySQL 全实例 tar 恢复 | 2.8s、3 行中文硬核对一致、远端零 `bp_mysql_restore*` 残留 |

回归：`test_remote_stage / backup_precheck / restore_precheck_gate / stream_pool /
stream_resume / dedup_source / bugfix_20261113 / backup_cleanup / os_backup*`
108 passed；克隆与工具族相关 6 文件另跑一遍全绿。

## 五、补充交付（同日第二轮）

### 5.1 达梦 DM7 兼容收口（真机不可达时的替代验证）

DM7 现场实例（10.2.24.12）网络不可达、本地无达梦实例，无法真机复跑；因此把
DM7 的**已知差异**全部前置，而不是靠现场试错：

1. **元数据三级降级**（`core/engines/dameng_jdbc.py`）
   - 表清单：`all_tables` → `SYSOBJECTS`（`SUBTYPE$='UTAB'`，DM7/DM8 都有）→ JDBC `getTables`；
   - 列元数据：`all_tab_columns` → `SYSCOLUMNS`（`TYPE$`/`LENGTH$`/`PREC`/`SCALE`/`NULLABLE$`）→ JDBC `getColumns`；
   - 三条链路全失败才报错，错误里列出每条链路的原因（可排障）。
2. **预检新增「对象可读性」抽样**（`core/backup_precheck.py`）
   - 达梦逻辑任务：连库 → 枚举表 → 抽 20 张跑 `SELECT ... WHERE 1=0`；
   - 不可读对象在预检阶段列名（warn），元数据整体不可用则 fail——不再"预检全绿、备份才失败"。
3. 单表不可读时跳过并写入产物 `summary`（前一轮已交付），不整包失败。

单测 33 passed（含元数据降级 8 条、预检抽样 3 条）。

### 5.2 备份落点安全（容器未挂卷 = 容器重建即丢备份）

`core/storage_safety.py`：

- `assess()`：容器内 + 路径未在 mountinfo 挂载点下 + **已有产物** → `critical`；空目录 → `warning`；
  非容器但在程序安装目录内（非 `data/`）且已有产物 → `warning`；已挂载 → `ok`。
- `candidates()`：容器内已挂载、可写、非系统目录的目录（带可用空间），供一键迁移。
- `migrate(target, move=True)`：校验（禁止系统目录/已存在文件/同路径/不可写）→ 搬移产物（冲突不覆盖）→
  持久化 `system_config.backup_root` + 运行时生效。
- `startup_check()`：启动时把 `critical`/`warning` 写入 `system_logs`（日志中心可见）。

入口：`GET /api/system/storage-safety`、`POST /api/system/storage-safety/migrate`；
UI：首页红色横幅（critical/warning 时出现，按钮跳设置页）+ 设置页「备份存储安全」卡片
（容器内路径 / 宿主机映射 / 现有产物量 / 候选目录下拉 / 一并搬移 / 推荐 `-v` 参数）。

验证：
- 单测 12 passed（分级、程序目录内、候选过滤、迁移搬移/冲突/拒绝系统目录、启动写日志）；
- **真实容器内验证**：未挂卷空目录 → warning；可写层放 1 个产物 → critical 且消息含
  `docker run -v /opt/aidbm/data/backups:/data/backups`；`in_docker=True / mounted=False` 判定正确。
