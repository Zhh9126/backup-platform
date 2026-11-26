# zBackup 对标与吸收（2026-11-26）

对标对象：zBackup（github.com/zbackup/zbackup，开源全局去重备份工具）。
调研来源：官方 README / Debian 源码说明 / 社区介绍（同日 web 检索核实）。

## 一、zBackup 能力清单 vs AIDBM 现状

| # | zBackup 能力 | AIDBM 原状 | 本轮动作 |
|---|---|---|---|
| 1 | **CDC 内容定义分块**（64 位滚动哈希，变长块） | 部分：core/fastcdc.py 已有 FastCDC（Gear-hash），仅用于测算对比 | ✅ **吸收**：dedup 仓库切块直接复用 fastcdc（真 CDC） |
| 2 | **SHA-256 内容寻址 + 全局去重存储**（相同块只存一次，跨备份集） | ❌ 缺：产物全量落盘（源端去重只省带宽；global_dedup 只做块级**记账**不改存储布局）——2026-10-26 明确欠账「v2 清单化存储」 | ✅ **吸收（本轮核心）**：core/dedup_repo.py 内容寻址仓库（bundle+idx+快照） |
| 3 | **快照=轻量块引用清单**（备份集非独立产物） | 部分：manifest 已有逐文件 sha256 | ✅ **吸收**：snapshots/<id>.json（文件→块哈希序列），逻辑占用 vs 物理占用分口径统计 |
| 4 | 增量备份只存新块 | ❌ 每轮全量落盘 | ✅ 吸收：同上（尾部追加实测命中 95.5%，局部修改 89.5%） |
| 5 | 块打包 bundle（减少小文件、适合对象存储） | ❌ | ✅ 吸收：64MB 封口 bundle + JSONL 索引（append-only） |
| 6 | 库文件不可更改（append-only、防篡改） | ✅ 已有更强版：不可变备份四层（immutability.py 锁定/写保护/完整性复检） | ➖ 不重复做（仓库 bundle 封口后只读，与既有不可变锁互补） |
| 7 | AES-256 静态加密 | ✅ 已有 SM4（国密）/凭据加密 | ➖ 不跟随 AES（政企场景国密优先）；仓库目录可配加密盘，如实标注 |
| 8 | 并行 LZMA/LZO 压缩 | ✅ 已有 zstd（更优） | ➖ 不跟随 |
| 9 | 删除旧备份 + 存储回收 | ✅ 已有保留策略（backup_cleanup） | ✅ 补齐缺口：仓库 GC（孤儿块两阶段压实回收） |
| 10 | 备份库间数据交换（无需重压缩） | 部分：池复制（pool_chains）已有 | 📋 P1：池复制走块引用（同库免传），本轮未做 |
| 11 | tar 流管道集成 | ✅ 引擎产物即 tar/dump 流 | ➖ 不适用（平台 GUI/API 形态） |
| 12 | 64 位滚动哈希零软碰撞 | ✅ SHA-256 全量（更强） | ➖ |
| 13 | CLI 工具 | — | ➖ 不跟随（平台化产品，离线 GUI/API 形态） |

## 二、本轮交付（P0：内容寻址去重仓库）

- `core/dedup_repo.py`：CDC 切块（复用 fastcdc）→ zstd 独立压缩块 → SHA-256
  寻址 → bundle/idx（append-only）→ 快照清单 → 字节精确重组（重组后
  sha256 必须与入库一致否则报错）→ 统计（去重/压缩分口径）→ GC 两阶段压实。
- `core/storage_backends/dedup.py`：storage 类型 `dedup`——池复制
  （pool_chains）、分层复制（TierReplicate）、取回（fetch_back）、保留清理
  全部经既有 get_backend 接口自动继承，零新挂接。
- API：`GET /api/storage/targets/<id>/dedup-stats`（分口径统计）、
  `POST /api/storage/targets/<id>/dedup-gc`（压实回收）。
- UI：存储卡片「去重：逻辑 X · 物理 Y · 节省 Z% + 压实」；存储类型下拉
  「去重仓库 (Dedup)」。

## 三、实测数据（E2E，2026-11-26）

| 场景 | 结果 |
|---|---|
| 全量 4MB SQL dump 入库 → 同内容再入库 | 二轮新块 0 B（100% 命中） |
| 尾部追加 5%（真实 INSERT 追加） | 命中 95.5% |
| 局部修改 2000 行 | 命中 89.5% |
| 均匀散布 5% 行变更 | 命中 0%（块级去重固有特性，zbackup/restic/borg 同） |
| 26MB 多快照合计 | 物理 172KB（去重+压缩合计节省 99.3%，API 分口径拆列） |
| 重组 | sha256 字节精确（含 GC 后重组） |
| 入库吞吐 | 4~142MB/s（fastcdc 纯 Python 齿轮哈希 ~4MB/s 为下限，crc32 采样路径 142MB/s） |

## 四、诚实边界

1. **均匀散布变更去重率低**：块级去重（含 zbackup）对「全文件随机改 N%」
   场景天然失效——变更落在每一块内。真实备份的变更有局部性（追加/改表），
   去重才有意义。
2. **入库吞吐**：fastcdc 纯 Python 实现 ~4-30MB/s，GB 级产物入库需分钟级
   （适合后台批处理，不适合在线同步路径）。
3. **仓库本身不做块级加密**：沿用平台既有产物加密与受控目录；zbackup 的
   内置 AES 未跟随（国密 SM4 优先），如需静态加密请配加密盘。
4. **删除快照≠立即回收**：块留给 GC（`dedup-gc` 压实），压实期间单写者。
5. 与 global_dedup（块级记账）并存不冲突：记账是统计口径，本仓库是真实
   存储布局；两者数据不互通（如实）。
6. 备份库间块级交换（zbackup 特性 10）列为 P1 未做。

## 五、不跟随清单

CLI 工具形态、AES-256（用国密 SM4）、LZMA/LZO（用 zstd）、C++ 实现
（离线 PyInstaller 纯 Python 约束）。
