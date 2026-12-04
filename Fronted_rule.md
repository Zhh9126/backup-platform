# 前端开发规范（Fronted_rule.md）

> 本文件是 AIDBM 前端开发的**强制性规范**，与 `docs/frontend_design_constraints_20260923.md`（视觉设计约束）配套使用。
> **规范冲突时以本文件为准**；新增前端代码不按本规范执行，评审不通过。

- 适用范围：`templates/`、`static/css/`、`static/js/`、`static/vendor/stx/`
- 生效日期：2026-12-04
- 组件库版本：`stx 1.0.0`（`static/vendor/stx/`）

---

## 1. 组件库形态：源码进项目（copy-in）

### 1.1 设计范式

`stx` 全套底层遵循 **shadcn/ui** 范式，其核心特征只有一条，也是必须遵守的前提：

> **组件以「源码」形式直接存在于本项目内，而不是通过包管理器安装的黑盒依赖。**
> 引入即加载源码，可任意改写、可深度定制，不存在"库升级覆盖你的改动"。

因此本项目：

| 允许 | 禁止 |
| --- | --- |
| 直接修改 `static/vendor/stx/**` 下的任意文件 | ~~`npm install stx` / CDN 引入~~ |
| 复制组件源码到业务目录再改 | ~~把它当不可改的第三方黑盒~~ |
| 按需只引入用到的组件 CSS | ~~整包引入未使用的组件~~ |

同样属于这一范式的组件库（`arcui` 等）若后续引入，**接入方式必须一致**：源码落到 `static/vendor/<name>/`，纳入本规范管辖，禁止走 npm / CDN / 构建产物。

### 1.2 为什么必须离线自足

AIDBM 的交付形态是**完全离线（air-gapped）部署**：不依赖公网 npm、不依赖构建链、由 PyInstaller / Docker 打包后独立运行。
所以：

- 组件库**不得**引入任何需要 `npm install`、`vite`、`webpack`、编译步骤的依赖；
- 所有 JS/CSS 必须是浏览器可直接执行的静态文件；
- 字体、图标、地图等资源同样本地化（现有 `bootstrap-icons-inline.css` 已内联 woff2，是范例）；
- 遵循 **零客户端安装** 红线：前端资源只允许存放在平台侧。

---

## 2. 目录结构与职责

```
static/vendor/stx/
├── core/
│   ├── tokens.css        # 设计令牌（颜色/圆角/阴影/字号/间距/交互）—— 改这里=改全站皮肤
│   └── base.css          # 最小 reset + 无障碍基线 + 布局工具类
├── components/
│   ├── button.css        # .stx-btn（6 变体 / 3 尺寸 / loading / group）
│   ├── form.css          # input / select / textarea / field / switch / check / 校验态
│   ├── card.css          # .stx-card（含 head/body/foot）+ .stx-stat 指标卡
│   ├── badge.css         # .stx-badge（状态 pill / dot / pulse）
│   ├── table.css         # .stx-table（吸顶表头 / 数字列 / 操作列 / 选中态）
│   ├── modal.css         # .stx-modal（原生 <dialog>，零 JS 依赖）
│   └── feedback.css      # alert / empty / skeleton / toast
└── stx.js                # 行为层：STX.toast / modal / confirm / setLoading / setError
```

规则：

1. **新增组件** = 在 `components/` 新建一个 `.css` 文件，文件名与组件同名，禁止把新组件塞进已有文件。
2. **一层一个关注点**：token 只在 `core/tokens.css` 定义；组件文件内**不得**出现硬编码色值/圆角/阴影（见 §4）。
3. `stx.js` 只放**跨组件通用行为**；单组件专属交互写在组件自己的 `<script>` 或页面 JS 内。

---

## 3. 引入方式与缓存戳

### 3.1 引入顺序（必须遵守）

CSS 层叠有依赖关系，顺序错了样式会被覆盖：

```html
<!-- 1. 第三方基线 -->
<link href="/static/css/bootstrap.min.css?v=..." rel="stylesheet">
<!-- 2. 图标 -->
<link href="/static/vendor/bootstrap-icons/bootstrap-icons-inline.css?v=..." rel="stylesheet">
<!-- 3. 设计令牌（必须早于 app.css 与所有组件） -->
<link href="/static/vendor/stx/core/tokens.css?v=..." rel="stylesheet">
<link href="/static/vendor/stx/core/base.css?v=..." rel="stylesheet">
<!-- 4. 组件（按需引入，用不到的不引） -->
<link href="/static/vendor/stx/components/button.css?v=..." rel="stylesheet">
<link href="/static/vendor/stx/components/form.css?v=..." rel="stylesheet">
<!-- 5. 站点样式（可覆盖组件，须在组件之后） -->
<link href="/static/css/app.css?v=..." rel="stylesheet">
```

```html
<!-- JS：stx.js 应在页面业务脚本之前，且不依赖任何库 -->
<script src="/static/vendor/stx/stx.js?v=..."></script>
```

### 3.2 缓存戳（硬性要求）

改动任何 `static/**` 资源后，**必须同步递增引用处的 `?v=` 版本号**，否则用户浏览器继续使用旧文件（历史事故高发点）。

- 版本号格式：`YYYYMMDDNN`，同一天多次改动递增 `NN`；
- 只需改**被改文件 + 其依赖入口**的戳，不必全站统一；
- 模板（`templates/*.html`）改动需**重启服务**才生效（Flask 非 debug 模式模板缓存）。
  修改后必须验证「服务端输出已包含新内容」再交付，不能只看 `HTTP 200`。

**验证方式**：`curl` 拉页面 HTML，`grep` 新类名/新戳命中数为 1（而非 0）。

---

## 4. 设计令牌使用规范

### 4.1 唯一原则：颜色只来自变量

```css
/* 正确 */
color: var(--stx-fg);
background: var(--stx-primary);
border: 1px solid var(--stx-border);

/* 禁止 —— 硬编码色值会破坏明暗双主题 */
color: #0f172a;
background: #0d9488;
```

`--stx-*` 令牌全部回落 `var(--语义变量, 兜底值)`，因此：

- 页面引入了 `app.css` → 自动继承其明/暗主题（`app.css` 的 dark 块改语义变量即可，无需改 stx）；
- 页面未引入 `app.css`（如独立登录页）→ 使用兜底值，同样支持 `[data-theme="dark"]`。

### 4.2 常用令牌速查

| 分类 | 令牌 | 说明 |
| --- | --- | --- |
| 背景 | `--stx-bg` / `--stx-bg-subtle` | 卡片 / 页面底 |
| 文字 | `--stx-fg` / `--stx-fg-muted` / `--stx-fg-subtle` | 主 / 次 / 弱 |
| 边框 | `--stx-border` / `--stx-border-strong` | 分割线 / 控件描边 |
| 品牌 | `--stx-primary` / `--stx-primary-hover` / `--stx-primary-subtle` | 主色三态 |
| 语义 | `--stx-success` / `--stx-warning` / `--stx-danger`（及 `-subtle`） | 成功/警告/危险 |
| 形状 | `--stx-radius` / `-lg` / `-xl` / `--stx-radius-pill` | 6 / 8 / 12 / 全圆 |
| 间距 | `--stx-gap-1` … `--stx-gap-6` | 4 / 8 / 12 / 16 / 24 / 32 |
| 控件高 | `--stx-control-h` / `-sm` / `-lg` | 38 / 30 / 44 |
| 动效 | `--stx-transition` | 统一 140ms 曲线 |

### 4.3 修改令牌的流程

改 `core/tokens.css` 属于**全站高影响变更**：

1. 说明影响范围（哪些页面/组件的视觉会变）；
2. 必须同时验证**浅色 + 深色**两种主题；
3. 必须检查登录页（无 `app.css` 场景）是否仍可读；
4. 提交信息需注明 `style(tokens):` 前缀。

---

## 5. 组件用法速查

> 完整注释见各组件 CSS 文件头部；以下为最常用的最小示例。

### 5.1 按钮

```html
<button class="stx-btn">主要操作</button>
<button class="stx-btn stx-btn--outline">次要操作</button>
<button class="stx-btn stx-btn--ghost stx-btn--icon" title="刷新">
  <i class="bi bi-arrow-clockwise"></i>
</button>
<button class="stx-btn stx-btn--danger stx-btn--sm">删除</button>
<a class="stx-btn stx-btn--link" href="/records">查看详情</a>
```

- 变体：`--primary`(默认) / `--secondary` / `--outline` / `--ghost` / `--danger` / `--danger-outline` / `--warning-outline` / `--link`
- 尺寸：`--sm` / 默认 / `--lg` / `--icon`
- 状态：`[disabled]` / `.is-disabled` / `.is-loading` / `.is-active`；满宽：`--block`
- **一个操作区只允许一个 primary**，其余用 outline/ghost。
- 危险/警示语义的三档用法（不要混用）：
  | 变体 | 用于 | 例子 |
  | --- | --- | --- |
  | `--danger` | 用户已明确意图的终态破坏动作 | 二次确认弹窗的「确认」 |
  | `--danger-outline` | 列表行内的删除/销毁入口 | 删除任务、销毁克隆 |
  | `--warning-outline` | 降低防护等级但非破坏 | 解除保护、停用任务 |

### 5.2 表单

```html
<div class="stx-field">
  <label class="stx-label" for="f-user">用户名<span class="stx-req">*</span></label>
  <div class="stx-input-wrap">
    <i class="bi bi-person stx-input-icon"></i>
    <input id="f-user" class="stx-input" autocomplete="username" placeholder="请输入用户名">
  </div>
  <p class="stx-hint">平台管理员账号</p>
</div>

<div class="stx-field">
  <label class="stx-switch-row">
    <input type="checkbox" class="stx-switch" id="f-on">
    <span>启用该任务</span>
  </label>
</div>
```

校验（JS）：

```js
STX.setError('#f-user', '用户名或密码错误');   // 自动挂红描边 + 错误文案
STX.clearError('#f-user');
STX.setLoading('#btn-login', true);            // 防重复提交
```

### 5.3 卡片与指标卡

```html
<section class="stx-card stx-card--accent">
  <header class="stx-card-head">
    <h3 class="stx-card-title"><i class="bi bi-database"></i>备份任务</h3>
    <div class="stx-card-actions">
      <button class="stx-btn stx-btn--sm stx-btn--outline">刷新</button>
    </div>
  </header>
  <div class="stx-card-body">…</div>
</section>

<a class="stx-stat stx-stat--ok" href="/tasks">
  <span class="stx-stat-label">已保护任务</span>
  <span class="stx-stat-value">128</span>
  <span class="stx-stat-meta">较昨日 +3</span>
</a>
```

指标卡配色语义：`--ok`(成功) / `--warn`(待处理) / `--bad`(失败)，与全站状态色一致。

### 5.4 表格

```html
<div class="stx-table-wrap">
  <table class="stx-table stx-table--compact">
    <thead>
      <tr><th>#</th><th>名称</th><th class="stx-td-num">行数</th><th></th></tr>
    </thead>
    <tbody>
      <tr>
        <td>1</td>
        <td class="stx-td-strong">每日全量备份</td>
        <td class="stx-td-num">20000</td>
        <td class="stx-td-actions">
          <div class="stx-row-actions">
            <button class="stx-btn stx-btn--sm stx-btn--ghost">详情</button>
          </div>
        </td>
      </tr>
    </tbody>
  </table>
</div>
```

- 序号列必须是**连续行号**（跨页递增），禁止直接显示数据库主键 ID；
- 数字列统一 `stx-td-num`（等宽 + 右对齐 + `tabular-nums`）；
- 列表分页统一用 `static/js/pager.js`（`Pager.slice` + `Pager.attach`），不要另写一套。

### 5.5 弹窗

```html
<dialog class="stx-modal stx-modal--lg" id="detailModal">
  <div class="stx-modal-head">
    <h3 class="stx-modal-title"><i class="bi bi-info-circle"></i>任务详情</h3>
    <button class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button>
  </div>
  <div class="stx-modal-body">…</div>
  <footer class="stx-modal-foot">
    <button class="stx-btn stx-btn--outline" data-close>关闭</button>
    <button class="stx-btn" id="saveBtn">保存</button>
  </footer>
</dialog>
```

```js
STX.modal('#detailModal').show();
STX.modal('#detailModal').close();

// 危险操作二次确认（返回 Promise<boolean>）
const ok = await STX.confirm({
  title: '删除备份任务',
  message: '该操作会同时删除其备份记录，且不可恢复。',
  okText: '确认删除',
  danger: true
});
```

基于原生 `<dialog>`，**ESC 关闭、焦点陷阱、背景 inert 均由浏览器提供**，不需要手写。

### 5.6 状态与提示

```html
<span class="stx-badge stx-badge--success stx-badge--dot">成功</span>
<span class="stx-badge stx-badge--danger stx-badge--dot">失败</span>
<span class="stx-badge stx-badge--primary stx-badge--pulse">运行中</span>

<div class="stx-alert stx-alert--warning">
  <i class="bi bi-exclamation-triangle"></i>
  <div class="stx-alert-body">
    <b>该主机未纳管 SSH</b>
    <p>备份将走平台本机通道，请确认平台已安装对应客户端。</p>
  </div>
</div>

<div class="stx-empty">
  <i class="bi bi-inbox"></i>
  <p class="stx-empty-title">暂无备份任务</p>
  <p>点击右上角「新建任务」开始配置。</p>
  <button class="stx-btn">新建任务</button>
</div>
```

JS：`STX.toast('保存成功', 'success')`
（若页面已加载 `BKP.toast`，`STX.toast` 自动委托，不会出现两套提示。）

---

## 6. 与既有体系的关系

| 既有资产 | 关系 | 说明 |
| --- | --- | --- |
| `static/css/bootstrap.min.css` | **保留** | 栅格/布局类继续可用；但**控件外观**（按钮/输入/卡片）不再新增 Bootstrap 用法 |
| `static/css/app.css` | **保留** | 站点级样式与布局，可为组件做局部覆盖；新组件样式优先落 stx |
| `static/js/bkp-core.js` | **保留** | `BKP.api` / `BKP.$` / `BKP.toast` 等继续使用，stx 与之互通不冲突 |
| `static/js/pager.js` | **保留** | 列表分页唯一实现 |
| `static/vendor/preact/` | **保留** | 复杂交互页（如数据对比）可继续用 Preact + htm，样式同样只引用 stx token |
| `static/vendor/antd.*` / `vue.global.prod.js` | **冻结** | 历史遗留，**禁止新增使用**；纳入后续清理清单 |

### 禁止事项（评审一票否决）

1. **禁止引入第二套 UI 组件体系**（新的 UI 库/设计系统）。新增 UI 能力一律扩展 `stx`。
2. **禁止 npm / CDN / 构建工具**引入前端依赖（离线交付红线）。
3. **禁止在业务代码里硬编码颜色/圆角/阴影**，必须用 token。
4. **禁止在 `templates/*.html` 里写大段内联 `<style>`** 实现可复用组件——样式应落到 stx 组件文件；页面级微调允许少量内联。
5. **禁止绕过 `?v=` 缓存戳** 发布静态资源。
6. **禁止直接展示数据库主键/内部编号**（列头与弹窗标题统一用业务名称，序号用连续行号）。
7. **禁止新增中文文案而不补 i18n 词条**（见 `tests/test_i18n_coverage.py` 门禁）。

---

## 7. 新增组件的标准流程

1. **先查再建**：`grep` 一遍 `static/vendor/stx/components/` 与 `app.css`，确认不重复造轮子。
2. 在 `components/` 新建 `<name>.css`，文件头写清：用途、用法示例、变体、修饰、禁止事项。
3. 只使用 `--stx-*` 令牌；组件内部类名一律 `stx-<组件>[-<元素>][--<变体>]`。
4. 支持 `:focus-visible`（键盘可达）与 `@media (prefers-reduced-motion: reduce)` 降级。
5. 在本文 §5 补充示例，并记录到 §9 变更记录。
6. 页面按需 `<link>` 引入，递增 `?v=`。
7. 验证：浅色 + 深色 + 窄屏（≤768px）三种场景截图/核对。

---

## 8. 质量基线

| 项目 | 要求 |
| --- | --- |
| 无障碍 | 所有可交互元素键盘可达；图标按钮必须有 `title` 或 `aria-label`；状态不仅靠颜色区分（配文字/图标） |
| 性能 | 单个 CSS 文件 < 20KB；避免 `@import` 串行加载；不做全站统一的 JS 框架打包 |
| 兼容 | Chrome/Edge 90+ 为基线；`color-mix()`/`:has()` 等新特性必须有降级（`@supports`） |
| 主题 | 任何新增样式必须同时在 `[data-theme="dark"]` 下可读 |
| 响应式 | 宽度 ≤768px 时表单单列、表格可横向滚动、操作列不折行 |
| 文案 | 中文为主，英文经 i18n 覆盖；不留 `TODO`/`占位` 文案上线 |

---

## 9. 变更记录

| 日期 | 版本 | 变更 |
| --- | --- | --- |
| 2026-12-04 | stx 1.0.2 | 完成表单控件批次（`form-control`/`form-select` 清零→`stx-input`/`stx-select`/`stx-textarea`）；完成表格批次（168 个 `<table>` → `.stx-table`，app.css 追加 24 条 `.stx-table` 视觉等价桥接规则）；徽章配色统一（`bg-*`/`text-dark` 两套写法收口为 `--success/--danger/…` 变体，共 237 行）；修复深色主题 `text-dark` 无兜底的可读性缺陷（105 处清零） |
| 2026-12-04 | stx 1.0.1 | 主按钮视觉对齐 app.css 品牌渐变+光晕；补 `--warning-outline`；完成全站按钮/提示条类名迁移（55 模板 + 26 JS + 分页组件） |
| 2026-12-04 | stx 1.0.0 | 建立组件库（tokens/base/button/form/card/badge/table/modal/feedback + stx.js）；确立 copy-in 范式与本规范 |

---

## 10. 迁移现状与后续批次

### 10.1 已完成（2026-12-04）

| 范围 | 内容 |
| --- | --- |
| 登录页 | 全量重构为 stx 组件（字段/按钮/错误提示/密码显隐），并补前端必填校验 |
| 55 个模板 | 按钮 `.btn/.btn-*` → `.stx-btn` 全族；提示条 `.alert-*` → `.stx-alert*`；`.btn-group` → `.stx-btn-group` |
| 26 个 JS 文件 | 动态渲染的按钮类名同步迁移（含 `app.js` 通用确认弹窗、`data_compare_preact.js` 分页） |
| `pager.js` | 全站分页条按钮迁移（25+ 列表共用，手工精确改） |
| 表单控件 | `.form-control/.form-select` 全站清零（按标签分别映射 `stx-input`/`stx-select`/`stx-textarea`，含 `--sm` 变体与 `select multiple`） |
| 表格 | 168 个 `<table>` 全部带 `.stx-table`（`table-sm`→`--compact`、`table-hover`→内置、`table-striped`→`--striped`）；`app.css` 末尾生成 24 条视觉等价桥接规则，替换后观感不变 |
| 徽章 | `.badge.bg-*`/`text-dark` 两套写法收口为 `stx-badge--success/danger/warning/info/primary/neutral/outline`；`badge.css` 追加 `.stx-badge.bg-*` 兼容映射，兜住 JS 里残留的单令牌配色 |

保留未动（有意为之）：`.btn-close`（模态框关闭 X）、`.btn-check`（单选按钮组）、`.btn-row`（表格行内幽灵按钮，自有设计）。

**同日修复的两个系统性视觉缺陷（改迁移代码前务必读）**：

1. **`.stx-alert` 布局由 flex 改回 block**。约 90 处 alert 的真实结构是「裸文本 + `<b>` + `<code>`」，
   在 flex 容器里每段文本 / 每个内联元素都成为独立 flex item（各自建立 BFC），文字被拆成碎片、行高互相挤压
   ——现场表现就是一坨完全看不清的说明文字（用户与角色管理页的角色说明即此）。
   现在的实现：`.stx-alert` 为 block；图标 `float:left`；`.stx-alert-body` 用 `overflow:hidden` 建 BFC 防止文字绕到图标下方；
   `.stx-alert::after{clear:both}` 防止「只有图标+短文案」时容器高度塌陷。**变体只染左边框与图标，正文保持中性色**
   （整块彩字在长文案里对比度不足）。
   连带后果：`migrate_stx.py` 对 `*.js` 的 alert 跳过**已取消**（原先跳过的唯一理由就是 flex 语义）。
2. **`.stx-badge.bg-*` 的兼容映射必须带 `!important`**。Bootstrap 的 `.bg-*` 自身就是
   `background-color: … !important`，不带 `!important` 的映射会被击穿：底色留在 Bootstrap 深灰、
   文字仍是 stx 的 muted 灰 → 「灰底灰字」（容灾总览「承载未知」徽章看不清即此）。
   `app.css` 里旧 `.badge.bg-*`（JS 动态拼接、无法静态迁移的那批）同理补了 `!important`。

### 10.2 后续批次

1. ~~**表单控件**~~ / ~~**表格**~~ / ~~**徽章配色**~~ —— **已于 stx 1.0.2 完成**（见 10.1）。
2. ~~**卡片**~~ —— **已完成**（`migrate_stx_card.py`，149 个 token）：`.card/.card-body/.card-header/.card-footer/.card-title` → `.stx-card/.stx-card-body/.stx-card-head/.stx-card-foot/.stx-card-title`。**`.stx-card` 必须 `overflow: visible`**（app.css 覆盖组件默认值）——卡片内常含下拉/浮层，`overflow:hidden` 会裁掉（历史坑：`.page-card` 裁切恢复页长表单）。`.page-card`（布局契约容器）保持不动，二者分工：`page-card` = 页面级区块，`stx-card` = 内容卡；
3. ~~**弹窗**~~ —— **已完成全站迁移**（`migrate_stx_modal.py`，85 个静态弹窗 + 3 个 Preact JSX 弹窗）：模板与 JS 中的 `div.modal.fade` 结构改写为 `<dialog class="stx-modal">`，`new bootstrap.Modal(...)`/`getInstance(...)` → `STX.modal()`，`.hide()` → `.close()`，`hidden.bs.modal` → `stx:closed`，`data-bs-dismiss="modal"` → `data-close`。**JS 动态拼接的旧结构不必改字符串**：`STX.modal()` 会就地升级为「宿主 div > dialog」（`remapLegacyNode`/`upgradeLegacy`），宿主保留 `id` 与 `querySelector` 路径，`stx:closed` 冒泡到宿主；
4. ~~**KPI 卡**~~ —— **已完成**（仪表盘 15 张 + operations 3 + plugins 4 + restore-verify 5 + 数据对比 4）：`.card-stat/.stat-num/.stat-label/.stat-sub` → `.stx-stat/.stx-stat-value/.stx-stat-label/.stx-stat-meta`，语义色用 `--ok/--warn/--bad` 左强调条；`app.css` 补 `.stx-stat .stat-icon` 与 `.stx-stat-meta.risk|ok|warn`；
5. **复选框 / 开关（下一批，未做）**：`.form-check/.form-check-input/.form-check-label/.form-switch` 约 766 个 token、30+ 页，DOM 结构需从 `div.form-check > input + label` 改为 `label.stx-check > input + 文本`，属结构级改动，**必须逐页浏览器验证**；当前已用 app.css 桥接层（尺寸 15px / 开关 38×21 / 选中色 `--stx-primary`）统一外观；
6. ~~**JS 动态渲染的 `.badge` / `.alert`**~~ —— **已完成（2026-12-04）**：JS 里静态 `class="badge …"` 改成 `stx-badge …`
   （206 处，`sed` 批量替换后对 26 个 JS 文件逐个 `node --check`）；`migrate_stx.py` 批量把 `alert alert-X`
   迁成 `stx-alert stx-alert--X`（18 个 JS 文件 + `partials/test_records_panel.html` 5 处）。体检数字：`badge 209 → 4`、`alert 114 → 18`。
   剩余的是**动态拼接**（`'badge bg-' + 变量`、`'alert ' + (cond ? 'alert-success' : 'alert-danger')`），
   无法静态迁移，已由 CSS 兼容层兜住（`.stx-badge.bg-*` / `.badge.bg-*` 的 `!important` 映射）。

自检命令（每次改完跑一次）：`python3 scripts/frontend/audit_stx_coverage.py`

### 10.3 迁移工具

```bash
# 按钮 / 提示条（模板与 JS 都适用：JS 的 alert 已可迁移，见 10.1 的 flex→block 修复）
python3 scripts/frontend/migrate_stx.py --dry-run templates/xxx.html static/js/xxx.js
python3 scripts/frontend/migrate_stx.py templates/xxx.html static/js/xxx.js

# 表单控件（按标签区分 input/select/textarea，含 --sm 与 multiple）
python3 scripts/frontend/migrate_stx_form.py templates/xxx.html

# 徽章配色（bg-*/text-dark → stx-badge--*；模板内联脚本与 JS 配色表一并处理）
python3 scripts/frontend/migrate_stx_badge.py templates/xxx.html static/js/xxx.js

# 表格（必须先跑桥接，才能保证视觉等价）
python3 scripts/frontend/bridge_stx_table.py   # 幂等，可重复执行
python3 scripts/frontend/migrate_stx_table.py templates/xxx.html static/js/xxx.js

# 弹窗（Bootstrap modal → <dialog class="stx-modal">，模板 + JS 一并处理）
python3 scripts/frontend/migrate_stx_modal.py --dry-run templates/xxx.html static/js/xxx.js
python3 scripts/frontend/migrate_stx_modal.py templates/xxx.html static/js/xxx.js
# 含 ${…} 的 Preact/JSX 弹窗默认跳过（运行时升级），确认 node --check 通过后可显式放开：
python3 scripts/frontend/migrate_stx_modal.py --allow-interpolation static/js/xxx_preact.js

# 卡片（.card 家族 → .stx-card 家族，结构不动）
python3 scripts/frontend/migrate_stx_card.py --dry-run templates/xxx.html static/js/xxx.js
python3 scripts/frontend/migrate_stx_card.py templates/xxx.html static/js/xxx.js

# 全站完成度体检（token 级，排除 stx-* 与无 stx 等价的组件）
python3 scripts/frontend/audit_stx_coverage.py            # 模板 + JS
python3 scripts/frontend/audit_stx_coverage.py templates  # 只看模板
```

弹窗迁移脚本边界：自动跳过 `*.min.js` 与 `vendor/`；尺寸取 `.modal-dialog` 上的 `modal-xl/lg/sm`；
根节点属性除 `class/tabindex/aria-hidden` 外保留（`aria-labelledby`、`ref=${ref}` 等）；
关闭按钮只改类名与 `data-close`，保留 `onClick` 等既有属性。

脚本边界（**必须知道**）：

- 只做类名等价替换，不动 id / onclick / data-* / 结构，因此不改变页面行为；
- 自动跳过 `btn-row` / `btn-close` / `btn-check` / `btn-group-toggle`；
- **嵌套引号是已知盲区**：形如 `class="stx-btn ${cond ? "btn-primary" : "btn-outline"}"` 的三元表达式，
  正则只匹配到第一个引号，需**人工复核**。迁移后务必执行以下两项检查：

```bash
# 1) 残留的裸 bootstrap 按钮类（含三元内部）
grep -rhoE '["'"'"'](btn|btn-[a-z-]+)["'"'"']' static/js/*.js templates/*.html | sort | uniq -c
# 2) JS 语法（脚本改完必做）
node --check static/js/app.js
```

- 每批迁移后必须：①全模板 Jinja 解析通过；②全站页面冒烟；③`tests/test_i18n_coverage.py` 与
  `tests/test_templates_integrity.py` 等前端回归全绿；④统一升 `?v=` 缓存戳。

各脚本额外边界：

- `migrate_stx_badge.py`：**跨行 `class="..."` 一律跳过**（`split()` 重建会把换行压成空格，
  导致整文件行错位——曾出现「dry-run 显示全文件改动」的假象）；仅替换含 `text-dark` 的
  引号内配色串，避免误伤进度条的 `"bg-success"` 单令牌。
- `migrate_stx_table.py`：只改 `<table ...>` 标签内的 class，不动 `.table-responsive` 容器；
  `table-bordered` 保留（Bootstrap 独立类，不依赖 `.table`）；`thead` 上的 `table-light`
  需一并清掉（否则会与桥接的表头底色规则冲突）。
- `bridge_stx_table.py`：**幂等**，重复执行只重建末尾标记块；改动 `app.css` 内 `.table`
  规则后需重跑一次，否则 `.stx-table` 会与 `.table` 出现视觉差异。
