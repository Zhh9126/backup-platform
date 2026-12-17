# AIDBM 前端重构 · 交付说明（vue-vben-admin v5 → /ui/ SPA）

> 状态：SPA 已迁移到 vue-vben-admin v5，生产产物已落盘 `backup-platform/static/spa`，Flask 在 `/ui/` 同源托管；旧 Flask/Jinja2/stx 前端与全部 `/api` 端点保持不变。  
> 2026-12-17 已完成界面优化（多页签、菜单图标、中英文切换、品牌/版本徽章、全量布局/按钮扫描），并清理了过程文档、测试脚本、截图与 QA 日志；本文件为交付说明。

## 1. 架构总览

```
浏览器
  ├─ /ui/**                    → Flask: static/spa（SPA history 回退）
  ├─ /api/**                   → Flask 既有 REST API（未改）
  ├─ /login /logout /brand/**  → Flask 既有登录/品牌端点（未改）
  └─ 旧页面 /、/tasks、/records … → Flask 既有 Jinja2 页面（保留，可回退）

SPA（backup-platform/frontend/apps/web-antd，@vben/web-antd）
  ├─ 认证：POST /login（cookie session）→ 占位 accessToken → GET /api/rbac/me
  ├─ 菜单：accessMode=backend；menus + menu_catalog → section/parent 树 → 动态路由
  ├─ 组件映射：src/aidbm/manifests/clusters/*.ts（menuId → views/aidbm/**）
  ├─ 请求：src/api/request.ts（cookie session，无 Bearer；401/428/403 统一处理）
  └─ 主题：Ant Design Vue + Vben 布局；中文默认、可切换 English；主色 #0D9488；明暗切换
```

- Flask 侧只新增 SPA 托管路由（`app.py`：`/ui` 302→`/ui/`、`/ui/`、`/ui/<path:asset>`），只读 `static/spa`；带扩展名的缺失资源返回 404，其余（前端路由/深链）回退 `index.html`。**未改任何 `/api` 端点/逻辑，未改旧模板与旧 static 页面。**
- SPA 与旧页面按路径共存：`/ui/*` 是新 SPA；`/`、`/tasks` 等仍是旧页面；`/login` 仍是旧登录页（SPA 登录页是 `/ui/login`）。

## 2. 目录结构

```
backup-platform/
  app.py                                  # 新增 /ui 托管（仅此改动）
  static/spa/                             # 构建产物（由 pnpm build:spa 生成，勿手改）
  docs/frontend-refactor/
    README.md                             # 本交付说明
  frontend/                               # 裁剪后的 vue-vben-admin v5 monorepo（业务应用为 web-antd；其他示例 app 不参与构建）
    package.json                          # build:spa / build:antd / check:manifests(:strict) / dev:antd
    scripts/copy-spa.mjs                  # dist → static/spa
    scripts/check-spa-manifests.mjs       # 清单/路由覆盖检查
    apps/web-antd/
      .env .env.development .env.production
      vite.config.ts                      # base /ui/、端口 5666、代理 8090（changeOrigin:false）
      public/                             # aidbm-logo.svg / aidbm-avatar.svg / maps/china.json
      src/
        aidbm/                            # 共享适配层
          constants/                      # display.ts（DB/状态显示名）、paths.ts
          icons/                          # lucide-subset.json（122 本地图标）
          manifests/clusters/             # backup/storage/recovery/dr/ops/foundation.ts
          menus.ts                        # 菜单+路由生成、隐藏别名守卫、函数式 redirect
          session.ts types.ts icons.ts
        api/
          request.ts                      # requestClient(base /api) / rootRequestClient(base '')
          core/{auth,user,menu}.ts        # 登录/退出、/api/rbac/me、菜单
          aidbm/<domain>/index.ts         # 各域 API 薄封装
        components/aidbm/                 # PageContainer/PageHeader/StatusTag/TimeText
        utils/aidbm/                      # response/format/download/polling/display
        layouts/{basic,auth}.vue          # 精简外壳（无通知/外链/远程头像）
        router/                           # core routes、guard、backend access
        store/auth.ts                     # 登录/退出/用户信息
        views/
          _core/                          # login、change-password、403/404、placeholder
          aidbm/<domain>/**               # 57 菜单页 + 3 隐藏别名页
    packages/                             # vben 内部包（@core、effects 等）
```

## 3. 启动与构建

### 3.1 开发（Vite 5666 + 后端 8090）

```bash
# 后端（WSL，源码必须是当前工作区路径；venv 仅复用依赖）
cd /mnt/d/aiproject/AIDBM/backup-platform && /root/backup-platform/.venv/bin/python run.py
# 浏览器访问 http://127.0.0.1:8090/ （旧页面）或待构建后访问 /ui/

# 前端 dev（Windows / 任意终端）
cd D:/aiproject/AIDBM/backup-platform/frontend
pnpm dev:antd          # http://localhost:5666/ui/
```

- Vite：`base=/ui/`、端口 5666；代理 `/api`、`/login`、`/logout`、`/brand`、`/static` → `http://127.0.0.1:8090`，`changeOrigin:false`（保留 Host，Flask CSRF 同源校验才能通过）。
- 开发时访问 `http://localhost:5666/ui/`（不要用 127.0.0.1 混用，cookie 按主机隔离）。

### 3.2 生产构建与落盘

```bash
cd D:/aiproject/AIDBM/backup-platform/frontend
pnpm check:manifests:strict     # 57 菜单 + 3 隐藏页 + 59 旧页面路由全覆盖（缺失即失败）
pnpm --filter @vben/web-antd run typecheck
pnpm build:spa                  # vite build --mode production（约 25-40s）+ copy-spa.mjs → ../static/spa
```

- `build:spa` 直接在 `apps/web-antd` 执行 `vite build --mode production`，然后 `scripts/copy-spa.mjs` 清空并拷贝 `static/spa`（366 个文件，约 6.7 MB）。
- `build:antd` 走 turbo 全量构建（已带 `--force`）。**注意**：turbo 仅哈希 git 已跟踪文件，而 `frontend/` 目前尚未 `git add`，不加 `--force` 会出现「全部 cached」的陈旧产物；日常请用 `build:spa`。
- 构建并发注意：不要同时跑多个 build/typecheck/vue-tsc（内存/CPU 竞争；曾出现 turbo 构建 `@vben-core/design` 内存分配失败）。`pnpm check:manifests:strict` 与 typecheck 串行执行。
- 已修复的构建阻塞：`internal/tailwind-config/src/theme.css` 的 `@source '../../../packages/'` 会在 pnpm 嵌套 `node_modules` 符号链接上环状扫描（读盘数 GB、构建无限卡住）。已加 `@source not '../../../packages/**/node_modules'` 等排除项（另排除 `apps/**/node_modules`、`packages/**/dist`、`apps/**/dist`）。

### 3.3 访问

| 入口 | 说明 |
|---|---|
| `http://127.0.0.1:8090/ui/` | SPA 根 → 重定向 `/ui/dashboard`（未登录先到 `/ui/login`） |
| `http://127.0.0.1:8090/ui/login` | 新 SPA 登录页（`admin / admin123`，勿改密码） |
| `http://127.0.0.1:8090/ui/<path>` | SPA 深链，直接刷新可用（Flask 回退 `index.html`） |
| `http://127.0.0.1:8090/` 等旧路径 | 旧 Flask 页面（保留；登录/会话与 SPA 共用） |

## 4. 登录 / 会话 / 权限

- **登录**：`POST /login`，JSON `{username, password}`（`credentials: include`）。成功返回 `{ok,user,must_change_password,password_change_required}` 并写入 Flask session cookie；失败 401 `{error}`、锁定 429。SPA 写入占位 accessToken（`aidbm-session`）维持 Vben guard，并立即 `GET /api/rbac/me`。
- **当前用户/菜单**：`GET /api/rbac/me` 返回 `username、display_name、role、permissions[]、features[]、menus[]（允许的菜单 id）、menu_catalog[]（全量菜单真源）、must_change_password、password_change_required 等`。SPA 据此生成菜单/路由；**未新增后端 API**。
- **退出**：用户下拉「退出登录」→ 确认 → `GET /logout`（fetch `redirect:'manual'`，后端 `session.clear()` + 302）→ 清空 pinia/localStorage → `/ui/login`。实测退出后 `GET /api/rbac/me` 返回 401。
- **首次改密**：`password_change_required=true` 或接口返回 428 时进入 `/ui/change-password`（独立页，不显示侧边栏）；提交 `POST /api/rbac/me/password`（`old_password/new_password`），成功后回 `/ui/dashboard`。`must_change_password` 但未强制时仅 toast 提示，用户下拉「修改口令」可主动修改。
- **权限**：菜单级由 `menus` 决定（未授权菜单不生成路由）；隐藏别名按 `requiresMenuId`（`/screen`→dashboard、`/sql-export`→datamining、`/test-records`→restore_verify、`/remote-pull`→storage、`/cdc`/`/rt-timeline`→realtime、`/vdb`→clone、`/db-adapters`→plugins）过滤，无权限渲染 `/ui/403`；API 级权限仍由后端校验（写操作/菜单/功能项 403）。
- **401 处理**：`requestClient` 拦截 401 → 清 store/占位 token → `window.location.replace('/ui/login?redirect=<当前SPA路径>')`；登录接口自身 401 只 toast，不跳转。
- **响应形状**：请求层返回原始 body（不拆包）；页面用 `#/utils/aidbm` 的 `asList/getTotal/unwrapData/isApiError/getApiErrorText` 解析裸数组、`{success,data}`、`{items,total}`、`{code,message,details}`、`{error}` 等形状。HTTP 200 的业务失败不会 reject。

## 5. 路由与菜单

- **结构**：`section`（系统概览/备份管理/恢复管理/记录管理/灾备管理/运维设置）→ `parent` 分组（存储管理/实时备份/数据恢复/数据迁移/容灾管理/运维监控/系统设置）→ 叶子页面。
- **路径归一化**：`/` → `/dashboard`；`/restore?cat=x` → `/restore/x`；其余保持。
- **菜单归属**（唯一，57 叶子）：backup 10、storage 10、recovery 13、dr 13、ops 11；隐藏页 `/screen`（backup）、`/test-records`（recovery）、`/sql-export`（ops）。
- **共享重定向**（函数式 redirect，保留/覆盖 query 语义对齐旧 302）：
  - `/restore` → `/restore?cat=x` 合法且已授权则 `/restore/x`（保留 record_id 等 query）；否则 `/restore/db`；指定 cat 无权限或 `?cat=x` 不合法按旧 for_page 处理（`/403` 或 db 兜底）。
  - `/vdb` → `/clone`；`/remote-pull` → `/dr-link?tab=remote-pull`（保留其余 query）；`/cdc` → `/realtime?tab=cdc`（保留其余 query）；`/rt-timeline` → `/realtime?tab=rt`（缺省补 tab，入参 tab 优先，保留 task_id）；`/db-adapters` → `/tasks?tab=dbtypes`（保留其余 query）。
- **错误页**：未知路径 → 404（`views/_core/fallback/not-found.vue`）；无权限隐藏别名/`/ui/403` → 403；菜单缺组件时显示「页面建设中」占位页（最终清单已全覆盖，无占位）。
- **根路径**：`/ui/` → `/dashboard`（`preferences.app.defaultHomePath`）。

## 6. 环境变量（`apps/web-antd`）

| 变量 | 值 | 说明 |
|---|---|---|
| `VITE_APP_TITLE` | `AIDBM 智能灾备管理平台` | 标题/加载页/动态 title |
| `VITE_APP_NAMESPACE` | `aidbm-web-antd` | store/偏好缓存命名空间 |
| `VITE_APP_STORE_SECURE_KEY` | 固定值（`.env`） | localStorage 加密密钥（AIDBM 独占命名空间） |
| `VITE_BASE` | `/ui/` | 与 Flask `/ui` 托管一致（dev/prod 相同） |
| `VITE_PORT` | `5666` | dev 端口 |
| `VITE_GLOB_API_URL` | `/api` | 供 Vben 运行时配置（实际请求 base 在 `api/request.ts` 中固定为 `/api`） |
| `VITE_NITRO_MOCK` | `false` | 关闭 mock |
| `VITE_ROUTER_HISTORY` | `history` | Flask history 回退 |
| `VITE_ARCHIVER` / `VITE_PWA` / `VITE_COMPRESS` | `false` / `false` / `none` | 不生成 zip/PWA/额外压缩文件 |

## 7. 离线与主题

- **零外部请求**（已验证：页面加载 156 个资源全部来自 `http://127.0.0.1:8090`）：
  - 移除 `index.html` 百度统计；favicon → `/ui/aidbm-logo.svg`；logo/头像 → `public/aidbm-logo.svg`、`public/aidbm-avatar.svg`。
  - 删除基本布局的通知示例/远程头像（avatar.vercel.sh）/Vben 外链（文档/GitHub）；用户下拉只保留「修改口令」「退出登录」。
  - `@vben-core/icons` 改用 `@iconify/vue/offline` + 本地 `lucide` 子集（122 图标，`src/aidbm/icons/lucide-subset.json`）；`listIcons` 为本地注册表实现；图标选择器的 `fetchIconsData` 改为只读本地集合（不再 fetch `api.iconify.design`）。
  - Vben 偏好默认值中的远程 logo/avatar（原 unpkg）已改为本地 `/ui/aidbm-logo.svg`、`/ui/aidbm-avatar.svg`，项目 `src/preferences.ts` 同样指向本地；`enableCheckUpdates/enablePreferences/notification/timezone/lockScreen` 已关闭，`languageToggle` 已开启。
- **主题**：中文默认、可切换 English；主色 `#0D9488`（`hsl(174.67 71.8% 31.57%)`）、明暗切换（头部主题按钮）、面包屑、多标签页、侧边栏折叠保持可用；偏好面板/更新检查关闭。
- **界面能力**：多页签（仪表看板固定，页签刷新后恢复）；菜单/分组全部图标；左上角品牌区（Logo + AIDBM + 平台副标题 + `/api/meta` 版本徽章）；中英文离线词典（旧 `i18n.js` 词条 + 业务补充词条/动态模式，含地图省名）；英文模式 65 条 SPA 路由 DOM 中文残留为 0。
- **ECharts**：`echarts@6.1.0` 已加入 `apps/web-antd` 依赖（catalog，本地安装）；`/dr` 地图使用本地 `public/maps/china.json`（`/ui/maps/china.json`）。
- **DB 显示名**：本地 `DB_DISPLAY_NAMES`（与 `config.py` 对齐）优先/兜底，合并 `/api/meta.display_names`；`dbDisplayName()` 统一取值。

## 8. 页面清单（59 旧页面路由 → SPA）

> SPA 路径均省略 `/ui` 前缀。

### 备份域（builder-backup，`views/aidbm/backup/**`，11 路由）

`/dashboard`（旧 `/`）、`/screen`（隐藏别名）、`/hosts`、`/tasks`（含「数据库类型」标签页）、`/file_backup`、`/os-backup`、`/vm`、`/container`、`/ai_backup`、`/rag_backup`、`/object_storage`。

### 存储与实时保护域（builder-storage，`views/aidbm/storage/**`，11 路由）

`/storage-media`、`/storage`、`/tape`、`/protection`、`/realtime`（含 CDC/实时 tab）、`/file-sync`、`/win-protect`、`/volume_cdp`、`/synology`、`/netdev`；`/remote-pull` 为共享重定向（→ `/dr-link?tab=remote-pull`）。

### 恢复与记录域（builder-recovery，`views/aidbm/recovery/**`，9 旧路由 → 15 SPA 条目）

`/restore/db`、`/restore/file`、`/restore/obj`、`/restore/vm`、`/restore/os`、`/restore/ai`、`/restore/netdev`（共享 `RestoreWorkbench.vue`；旧 `/restore?cat=x` 重定向）；`/restore_records`、`/restore-verify`、`/scan-fs`、`/test-records`（隐藏别名）、`/data-compare`、`/records`、`/deploy`；`/cdc` 为共享重定向（→ `/realtime?tab=cdc`）。

### 灾备迁移与监控域（builder-dr，`views/aidbm/dr/**`，14 路由）

`/migration`、`/file-migrate`、`/sync`、`/clone`、`/dr`（ECharts 地图）、`/dr-link`（含「异地容灾拉取」Tab）、`/dr-switch`、`/dr-inspection`、`/drills`、`/runbook`、`/reports`、`/inspection`、`/monitor`、`/vdb`（共享重定向 → `/clone`）。

### 运维与系统管理域（builder-ops，`views/aidbm/ops/**`，14 路由）

`/agent`、`/operations`、`/alert`、`/datamining`、`/sql-export`（隐藏别名）、`/settings`、`/ransomware`、`/integration`、`/agentless`、`/plugins`、`/users`、`/logs`、`/rt-timeline`（共享重定向 → `/realtime?tab=rt`）、`/db-adapters`（共享重定向 → `/tasks?tab=dbtypes`）。

## 9. 旧 UI 回退说明

- 旧 Flask 页面与 API 全部保留：`/`、`/tasks`、`/records`、`/settings` 等仍走 Jinja2 模板 + 旧 static/js；`/login`、`/logout` 仍是旧端点。
- 新旧共用同一个 Flask session cookie：在 SPA 登录后访问旧页面仍是已登录状态；在旧页面登录后访问 `/ui/` 也视为已登录（SPA 用占位 token + cookie 校验）。
- SPA 页面头部未提供跳旧页面的入口；占位页（仅清单缺组件时出现）和直接改地址可访问旧页面。若需整体回退：不访问 `/ui/` 即可；删除 `static/spa` 后 `/ui/` 返回「前端尚未构建」提示，不影响旧 UI。
- 旧页面上的 `/restore`、`/vdb`、`/remote-pull`、`/cdc`、`/rt-timeline`、`/db-adapters` 仍按旧 302 行为工作（后端未改）；SPA 内对应路径由共享重定向语义等价处理。

## 10. 验证记录（t13，2026-12-17）

| 验证 | 命令/方法 | 结果 |
|---|---|---|
| 清单/路由覆盖 | `node ./scripts/check-spa-manifests.mjs --strict` | 通过：菜单 57/57、隐藏别名 3/3、旧页面 59/59（含 6 个共享重定向）；QA 独立 `route_coverage` 亦 PASS（65/65 SPA 条目） |
| 类型检查 | `pnpm --filter @vben/web-antd run typecheck` | 通过（exit 0，0 errors，约 53s） |
| 生产构建（直接 Vite） | `cd apps/web-antd && pnpm exec vite build --mode production` | 通过（约 25-37s） |
| 生产构建与落盘 | `pnpm build:spa` | 通过（最终清理后 311 文件 7.12 MB → `static/spa`） |
| Flask /ui 托管 | `curl` | `/ui` 302→`/ui/`；`/ui/`、`/ui/login`、`/ui/tasks`（深链）200 text/html；`/ui/xxx.js` 404；旧 `/login` 200；旧 `/` 302→`/login`（未登录） |
| 浏览器（ego-browser） | `http://127.0.0.1:8090/ui/` | 未登录自动跳 `/ui/login`；`admin/admin123` 登录成功 → `/ui/dashboard`（标题「仪表看板 - AIDBM」）；侧边栏 6 个 section、57 个菜单项正常展开/点击；`/ui/tasks` 渲染「数据库备份」真实页面；`/ui/remote-pull?source_id=7` → `/ui/dr-link?source_id=7&tab=remote-pull`；`/ui/rt-timeline?task_id=5&tab=cdc` → `/ui/realtime?tab=cdc&task_id=5`；`/ui/restore` → `/ui/restore/db`；`/ui/screen` 隐藏大屏可访问；`/ui/settings` 直接刷新正常（标题「系统参数 - AIDBM」，渲染系统设置内容）；未知路径 `/ui/nonexistent-xyz` → 404 页；`/ui/403` → 403 页；`/ui/change-password` 正常；用户下拉「退出登录」→ 确认 → `/ui/login`，退出后 `/api/rbac/me` 返回 401 |
| 离线 | 浏览器 `performance.getEntriesByType('resource')` | 156 个资源全部来自 `http://127.0.0.1:8090`；产物中无 `api.iconify.design`；index.html 无外链 |
| 旧页面/API | `git status` / curl | `app.py` 仅新增 `/ui` 托管路由；`api/`、`templates/`、旧 `static/`（除构建产物 `static/spa/`）未改 |
| 界面优化验收（最终） | 浏览器 / 自动审计 | 英文模式 65 路由中文/属性残留 0；UI 一致性审计 0 横向溢出、0 空表滚动条、0 按钮高度不一致；QA 核心回归 30 PASS / 0 FAIL / 12 路由 PASS；手工验收语言切换、页签、品牌徽章、菜单图标、恢复/数据安全页布局、地图英文省名均通过 |

**t13 修复的共享/构建问题**：

1. Tailwind `@source` 扫描 pnpm 嵌套 node_modules 导致 build 无限卡死 → `theme.css` 增加 `@source not` 排除。
2. `build:spa` turbo 缓存误判（frontend 未 git add，turbo 只哈希已跟踪文件）→ `build:spa` 改为直接 Vite 构建；`build:antd` 加 `--force`。
3. `/restore` 重定向保留 `record_id` 等 query；`/restore?cat=x` 合法但无权限 → `/403`（对齐旧 `for_page`）。
4. 图标选择器 `fetchIconsData` 移除远程 Iconify API 请求，改读本地集合。

## 11. 已知缺口 / 后续建议

- **页面业务简化**：`/screen` 省略装饰性球体动画；dashboard 不迁已死的 dedup/加密卡片；`/sync` 字段映射用「映射对列表+高亮」替代旧 SVG 连线；`/operations` 导出为 CSV（非 xlsx）；`/datamining` 图表为数值/条形（未用 ECharts 趋势图）；`/settings` 角色菜单树为简化版（无查找/父子联动）；`/agent` 为纯文本气泡（未接 Markdown 富文本）；`/integration` 未做对端说明弹窗与快速填充；`/runbook` 执行/审批/停止与 `/clone` restore-to-host 仍依赖后端 `restore.run` 权限；`/agentless` 仍按旧页。
- `/restore` 预检（POST）受后端 `records` 菜单约束（旧有耦合，未改后端）；`/restore` 的 `record_id` 深链已保留但页面需消费（恢复域已处理）。
- 首次登录强制改密：后端默认关闭该策略；开启后 SPA 自动进入 `/ui/change-password`（已实现，未在默认配置下做端到端开启验证）。
- 旧页面与新 SPA 共存；未做旧链接到 `/ui/` 的自动跳转（按需求保留旧页面）。
- 含真实写操作（任务创建、备份/恢复执行）的端到端验证不在本交付记录范围内。
