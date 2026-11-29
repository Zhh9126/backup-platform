// -*- coding: utf-8 -*-
// 数据对比页面（Preact + htm 免构建试点版）：
// - Preact/htm ESM 已本地化（static/vendor/preact/），配合 import map，零构建、离线可用
// - 与原 vanilla 版（data_compare.js）API 完全一致，可随时回退
import { h, render, Component } from "preact";
import { useState, useEffect, useRef, useCallback } from "preact/hooks";
import htm from "htm";

const html = htm.bind(h);
const { api, toast, fmtTime, fmtDuration, statusBadge } = BKP;

// 错误边界：弹窗渲染若抛异常，此前表现为「点了没反应」（Preact 抛错后
// DOM 停在旧状态，用户完全看不到任何反馈）。这里捕获并显式提示，
// 避免静默失败，也便于排查具体错误。
class ModalBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { err: null };
  }
  componentDidCatch(err) {
    try { console.error("[data-compare] 弹窗渲染异常", err); } catch (e) { /* ignore */ }
    this.setState({ err: err || new Error("未知渲染异常") });
    toast("弹窗渲染异常：" + ((err && err.message) || err), "danger");
  }
  render(props, state) {
    if (state.err) {
      return html`<div class="alert alert-danger mb-0">
        报告弹窗渲染失败：${String((state.err && state.err.message) || state.err)}
      </div>`;
    }
    return props.children;
  }
}

// ---------- 工具 ----------
const cronZh = (expr) => {
  const s = (expr || "").trim();
  if (!s) return "—";
  const p = s.split(/\s+/);
  if (p.length !== 5) return s;
  const [minute, hour, dom, month, dow] = p;
  const WEEK = { "0": "日", "7": "日", "1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六" };
  const pad2 = (n) => String(n).padStart(2, "0");
  const hm = (h2, m) => pad2(h2) + ":" + pad2(m);
  if (dom === "*" && month === "*" && dow === "*" && /^\d+$/.test(hour) && /^\d+$/.test(minute))
    return "每天 " + hm(hour, minute) + " 触发";
  if (dom === "*" && month === "*" && dow === "*" && hour === "*" && minute.indexOf("/") === 0)
    return "每 " + minute.slice(1) + " 分钟";
  if (dom === "*" && month === "*" && dow === "*" && hour.indexOf("/") === 0 && minute === "0")
    return "每 " + hour.slice(1) + " 小时";
  if (dom === "*" && month === "*" && /^\d+$/.test(dow) && /^\d+$/.test(hour) && /^\d+$/.test(minute))
    return "每周" + (WEEK[dow] || dow) + " " + hm(hour, minute) + " 触发";
  return "定时：" + s;
};

const scheduleLabel = (t) => {
  const type = t.schedule_type;
  if (type === "manual" || !type) return "手动";
  if (type === "cron") return cronZh(t.cron_expr);
  if (type === "interval") return "每 " + (t.interval_minutes || "?") + " 分钟";
  return "—";
};

const dbTypeZh = (t) => ({ mysql: "MySQL", mariadb: "MariaDB", postgresql: "PostgreSQL", kingbase: "金仓", oracle: "Oracle" }[t] || t || "-");

const StatusBadge = ({ s }) =>
  html`<span dangerouslySetInnerHTML=${{ __html: statusBadge(s || "running") }} />`;

const LastStatus = ({ s }) => !s
  ? html`<span class="badge bg-secondary">未运行</span>`
  : html`<${StatusBadge} s=${s} />`;

const EnableBadge = ({ on }) => on
  ? html`<span class="badge badge-ok">启用</span>`
  : html`<span class="badge bg-secondary">停用</span>`;

const endpointLabel = (t, side) =>
  dbTypeZh(t[side + "_db_type"]) + " " + (t[side + "_host"] || "-") + ":" +
  (t[side + "_port"] || "-") + "/" + (t[side + "_database"] || "-");

const rowStr = (row) => !row ? "（无此行）" : "[" + row.join(", ") + "]";

// 先让 Bootstrap 完成 hide 动画再卸载组件，避免过渡中断
const hideThen = (ref, then) => {
  const el = ref && ref.current;
  const inst = el && window.bootstrap ? bootstrap.Modal.getInstance(el) : null;
  if (inst) {
    el.addEventListener("hidden.bs.modal", () => then(), { once: true });
    inst.hide();
  } else {
    then();
  }
};

// ---------- 分页（每页 10 条，与全站 pager.js 规范一致） ----------
// Preact 页不使用 Pager.attach：那是命令式 appendChild + onclick，
// 会把节点插进 VDOM 管理的卡片里，重渲染后残留。这里只复用同一套
// 切片口径，分页条由组件自绘。
const PAGE_SIZE = (window.Pager && window.Pager.PAGE_SIZE) || 10;

function pageSlice(arr, page, size) {
  const ps = Number(size) > 0 ? Number(size) : PAGE_SIZE;
  const rows = Array.isArray(arr) ? arr : [];
  const total = rows.length;
  const pages = Math.max(1, Math.ceil(total / ps));
  const p = Math.min(Math.max(1, Number(page) || 1), pages);
  const start = (p - 1) * ps;
  return {
    list: rows.slice(start, start + ps),
    page: p,
    pages,
    total,
    pageSize: ps,
    startNo: start + 1,
  };
}

function pageNums(page, pages) {
  if (pages <= 7) return Array.from({ length: pages }, (_, i) => i + 1);
  const set = new Set([1, 2, page - 1, page, page + 1, pages - 1, pages]);
  const nums = [...set].filter((n) => n >= 1 && n <= pages).sort((a, b) => a - b);
  const out = [];
  let prev = 0;
  for (const n of nums) {
    if (n - prev > 1) out.push("…");
    out.push(n);
    prev = n;
  }
  return out;
}

const PagerBar = ({ pg, onGo }) => html`
  <div class="d-flex align-items-center justify-content-between flex-wrap gap-2 px-3 py-2 border-top">
    <span class="text-muted small">共 ${pg.total} 条 · 第 ${pg.page}/${pg.pages} 页 · 每页 ${pg.pageSize} 条</span>
    ${pg.pages > 1 && html`
      <div class="btn-group btn-group-sm" role="group">
        <button type="button" class="btn btn-outline-secondary" disabled=${pg.page <= 1}
                onClick=${() => onGo(pg.page - 1)}>‹ 上一页</button>
        ${pageNums(pg.page, pg.pages).map((n, i) => n === "…"
          ? html`<span key=${"e" + i} class="btn btn-outline-secondary border-0 disabled">…</span>`
          : html`<button type="button" key=${"p" + n}
                   class="btn ${n === pg.page ? "btn-primary" : "btn-outline-secondary"}"
                   onClick=${() => onGo(n)}>${n}</button>`)}
        <button type="button" class="btn btn-outline-secondary" disabled=${pg.page >= pg.pages}
                onClick=${() => onGo(pg.page + 1)}>下一页 ›</button>
      </div>`}
  </div>`;

// ---------- KPI 卡片 ----------
const StatCard = ({ icon, color, num, label }) => html`
  <div class="col-md-3">
    <div class="card-stat">
      <div class=${"stat-icon " + color}><i class=${"bi bi-" + icon}></i></div>
      <div class="stat-num">${num}</div>
      <div class="stat-label">${label}</div>
    </div>
  </div>`;

// ---------- 任务表 ----------
function TaskTable({ tasks, onRun, onEdit, onDelete }) {
  if (!tasks.length)
    return html`<tbody><tr><td colspan="8" class="text-center text-muted py-3">暂无对比任务，点击右上角新建</td></tr></tbody>`;
  return html`
    <tbody>
      ${tasks.map((t) => {
        const tables = Array.isArray(t.tables) && t.tables.length ? t.tables.length + " 张指定表" : "两端共有表";
        const running = t.last_status === "running";
        return html`
          <tr key=${t.id}>
            <td class="fw-bold">${t.name}</td>
            <td class="small">${endpointLabel(t, "source")}</td>
            <td class="small">${endpointLabel(t, "target")}</td>
            <td class="small">
              ${tables}
              ${t.enable_checksum && html`<div><span class="badge bg-info bg-opacity-10 text-info">含校验和</span></div>`}
              ${t.compare_level && html`<div><span class="badge bg-secondary bg-opacity-10 text-secondary">校验级别: ${LV_NAMES[t.compare_level] || t.compare_level}</span></div>`}
            </td>
            <td class="small">${scheduleLabel(t)}</td>
            <td><${EnableBadge} on=${!!t.enabled} /></td>
            <td>
              ${t.last_run_at
                ? html`<div>${fmtTime(t.last_run_at)}</div><${LastStatus} s=${t.last_status} />`
                : html`<span class="text-muted">—</span>`}
            </td>
            <td class="text-end">
              <button class="btn btn-sm btn-outline-primary me-1" disabled=${running}
                      onClick=${() => onRun(t.id)} title="立即对比">
                <i class="bi bi-play-fill"></i> 对比
              </button>
              <button class="btn btn-sm btn-outline-secondary me-1" onClick=${() => onEdit(t.id)} title="编辑">
                <i class="bi bi-pencil"></i>
              </button>
              <button class="btn btn-sm btn-outline-danger" onClick=${() => onDelete(t.id)} title="删除">
                <i class="bi bi-trash"></i>
              </button>
            </td>
          </tr>`;
      })}
    </tbody>`;
}

// ---------- 报告表 ----------
function ReportTable({ reports, onShow, loadingId }) {
  if (!reports.length)
    return html`<tbody><tr><td colspan="6" class="text-center text-muted py-3">暂无对比报告</td></tr></tbody>`;
  return html`
    <tbody>
      ${reports.map((r) => {
        const s = r.summary_json || {};
        return html`
          <tr key=${r.id}>
            <td class="fw-bold">${r.task_name || "任务 " + r.task_id}</td>
            <td><${StatusBadge} s=${r.status} /></td>
            <td>
              ${(s.tables_total || 0)} /
              <span class="text-success">${s.tables_matched || 0}</span> /
              <span class="text-danger">${s.tables_mismatched || 0}</span> /
              <span class="text-warning">${s.tables_failed || 0}</span>
            </td>
            <td>${fmtDuration(r.duration_sec)}</td>
            <td>${r.created_at ? fmtTime(r.created_at) : "-"}</td>
            <td class="text-end">
              <button class="btn btn-sm btn-outline-primary" disabled=${loadingId === r.id}
                      onClick=${() => onShow(r.id)}>
                <i class="bi bi-eye"></i> ${loadingId === r.id ? "加载中…" : "明细"}
              </button>
            </td>
          </tr>`;
      })}
    </tbody>`;
}

// ---------- 任务表单模态框 ----------
function TaskModal({ state, onSave, onClose }) {
  const [f, setF] = useState(state.values);
  const ref = useRef(null);
  useEffect(() => {
    if (ref.current) new bootstrap.Modal(ref.current).show();
  }, []);
  const set = (k) => (e) => setF({ ...f, [k]: e.target.type === "checkbox" ? e.target.checked : e.target.value });
  const sides = ["source", "target"];
  const submit = () => {
    const payload = { ...f, tables: (f.tables || "").split(",").map((s) => s.trim()).filter(Boolean) };
    payload.sample_rows = parseInt(payload.sample_rows, 10) || 0;
    ["source", "target"].forEach((side) => {
      payload[side + "_port"] = parseInt(payload[side + "_port"], 10) || null;
      if (!payload[side + "_password"]) delete payload[side + "_password"];
    });
    if (!payload.source_host || !payload.target_host) { toast("请填写源/目标主机", "danger"); return; }
    hideThen(ref, () => onSave(payload));
  };
  return html`
    <div class="modal fade" id="dcTaskModal" tabindex="-1" ref=${ref}>
      <div class="modal-dialog modal-xl">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">${state.id ? "编辑对比任务" : "新建对比任务"}</h5>
            <button type="button" class="btn-close" data-bs-dismiss="modal" onClick=${() => hideThen(ref, onClose)}></button>
          </div>
          <div class="modal-body">
            <div class="row g-3">
              <div class="col-md-4">
                <label class="form-label">任务名称 *</label>
                <input class="form-control" value=${f.name} onInput=${set("name")} placeholder="例如：恢复库 vs 生产库（每日）" />
              </div>
              <div class="col-md-4">
                <label class="form-label">表清单（逗号分隔，留空=两端共有表）</label>
                <input class="form-control" value=${f.tables} onInput=${set("tables")} placeholder="t1,t2,t3" />
              </div>
              <div class="col-md-2">
                <label class="form-label">校验级别</label>
                <select class="form-select" value=${f.compare_level || "standard"} onChange=${set("compare_level")}>
                  <option value="quick">快检（行数+结构）</option>
                  <option value="standard">标准（行数+结构+校验和+随机抽样）</option>
                  <option value="deep">深度（行数+结构+主键全量归并）</option>
                </select>
              </div>
              <div class="col-md-2">
                <label class="form-label">抽样行数</label>
                <input class="form-control" type="number" min="0" value=${f.sample_rows} onInput=${set("sample_rows")} />
              </div>
              <div class="col-md-2 d-flex align-items-end pb-1">
                <div class="form-check form-switch">
                  <input class="form-check-input" type="checkbox" id="dc_ck" checked=${f.enable_checksum} onClick=${set("enable_checksum")} />
                  <label class="form-check-label" for="dc_ck">全表校验和</label>
                </div>
              </div>
            </div>
            ${sides.map((side) => html`
              <div key=${side} class=${"row g-3 mt-1 " + (side === "source" ? "border-end" : "")}>
                <div class="col-md-6 border-end">
                  <div class="fw-bold mb-2"><i class=${"bi bi-" + (side === "source" ? "database-fill-gear" : "database-fill-check") + " me-1"}></i>
                    ${side === "source" ? "生产库（源）" : "恢复库（目标）"}</div>
                </div>
                <div class="col-md-6"></div>
                <div class="col-md-3">
                  <label class="form-label">类型 *</label>
                  <select class="form-select" value=${f[side + "_db_type"]} onChange=${set(side + "_db_type")}>
                    <optgroup label="MySQL 协议族">
                      <option value="mysql">MySQL</option>
                      <option value="mariadb">MariaDB</option>
                      <option value="tidb">TiDB</option>
                      <option value="oceanbase">OceanBase（MySQL 租户）</option>
                    </optgroup>
                    <optgroup label="PostgreSQL 协议族">
                      <option value="postgresql">PostgreSQL</option>
                      <option value="kingbase">金仓 KingbaseES</option>
                      <option value="opengauss">openGauss</option>
                      <option value="panwei">磐维 PanWeiDB</option>
                      <option value="highgo">瀚高 HighGo</option>
                      <option value="uxdb">优炫 UXDB</option>
                    </optgroup>
                    <optgroup label="Oracle 协议族">
                      <option value="oracle">Oracle</option>
                      <option value="dameng">达梦 DM8</option>
                    </optgroup>
                    <optgroup label="Microsoft SQL Server">
                      <option value="sqlserver">SQL Server</option>
                    </optgroup>
                  </select>
                </div>
                <div class="col-md-3">
                  <label class="form-label">主机 *</label>
                  <input class="form-control" value=${f[side + "_host"]} onInput=${set(side + "_host")} />
                </div>
                <div class="col-md-2">
                  <label class="form-label">端口</label>
                  <input class="form-control" type="number" value=${f[side + "_port"]} onInput=${set(side + "_port")} />
                </div>
                <div class="col-md-2">
                  <label class="form-label">用户名</label>
                  <input class="form-control" value=${f[side + "_username"]} onInput=${set(side + "_username")} />
                </div>
                <div class="col-md-2">
                  <label class="form-label">密码</label>
                  <input class="form-control" type="password" value=${f[side + "_password"]} onInput=${set(side + "_password")} placeholder="留空不修改" />
                </div>
                <div class="col-md-3">
                  <label class="form-label">数据库 / 服务名</label>
                  <input class="form-control" value=${f[side + "_database"]} onInput=${set(side + "_database")} />
                </div>
                <div class="col-md-3">
                  <label class="form-label">Schema（PG/Oracle）</label>
                  <input class="form-control" value=${f[side + "_schema"]} onInput=${set(side + "_schema")} />
                </div>
              </div>`)}
            <div class="row g-3 mt-1">
              <div class="col-md-4">
                <label class="form-label">调度类型</label>
                <select class="form-select" value=${f.schedule_type} onChange=${set("schedule_type")}>
                  <option value="manual">手动</option>
                  <option value="cron">Cron 表达式</option>
                  <option value="interval">固定间隔(分钟)</option>
                </select>
              </div>
              ${f.schedule_type === "cron" && html`
                <div class="col-md-4">
                  <label class="form-label">Cron 表达式</label>
                  <input class="form-control" value=${f.cron_expr} onInput=${set("cron_expr")} placeholder="0 3 * * 1" />
                </div>`}
              ${f.schedule_type === "interval" && html`
                <div class="col-md-4">
                  <label class="form-label">间隔分钟数</label>
                  <input class="form-control" type="number" min="5" value=${f.interval_minutes} onInput=${set("interval_minutes")} />
                </div>`}
              <div class="col-md-4 d-flex align-items-end pb-1">
                <div class="form-check form-switch">
                  <input class="form-check-input" type="checkbox" id="dc_en" checked=${f.enabled} onClick=${set("enabled")} />
                  <label class="form-check-label" for="dc_en">启用任务</label>
                </div>
              </div>
            </div>
          </div>
          <div class="modal-footer">
            <button class="btn btn-secondary" data-bs-dismiss="modal" onClick=${() => hideThen(ref, onClose)}>取消</button>
            <button class="btn btn-primary" onClick=${submit}>保存</button>
          </div>
        </div>
      </div>
    </div>`;
}

// ---------- 差异类型徽标 ----------
const OP_ZH = {
  missing_in_target: ["目标缺行", "bg-danger"],
  extra_in_target: ["目标多行", "bg-warning text-dark"],
  changed: ["数据不同", "bg-primary"],
};
const DiffBadge = ({ op }) => {
  const [txt, cls] = OP_ZH[op] || [op || "-", "bg-secondary"];
  return html`<span class=${"badge " + cls}>${txt}</span>`;
};

// ---------- 修复二次确认模态框 ----------
function RepairModal({ reportId, groups, busy, result, onConfirm, onClose }) {
  const ref = useRef(null);
  useEffect(() => { if (ref.current) new bootstrap.Modal(ref.current).show(); }, []);
  const stmts = (preview) => (preview || []).flatMap((g) => g.statements || []);
  const list = result ? (result.data && result.data.results || []) : stmts(groups);
  const total = result ? (result.data && result.data.executed || 0) + (result.data && result.data.failed || 0) : list.length;
  return html`
    <div class="modal fade" id="dcRepairModal" tabindex="-1" ref=${ref}
         style=${result ? "" : "z-index:1075"}>
      <div class="modal-dialog modal-lg">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">
              <i class="bi bi-wrench-adjustable me-1"></i>
              ${result ? "修复执行结果" : "修复确认（第二步）"}
            </h5>
            <button type="button" class="btn-close" data-bs-dismiss="modal" onClick=${onClose}></button>
          </div>
          <div class="modal-body">
            ${!result && html`
              <div class="alert alert-warning py-2 small mb-2">
                <i class="bi bi-exclamation-triangle me-1"></i>
                即将在<b>目标库（恢复端）</b>执行 <b>${total}</b> 条修复 SQL，源端（生产端）只读不受影响。
                请逐条核对后再确认。
              </div>`}
            ${result && html`
              <div class=${"alert py-2 small mb-2 " + (result.success ? "alert-success" : "alert-danger")}>
                ${result.message || (result.success ? "修复完成" : "修复存在失败项")}
              </div>`}
            <div class="table-responsive" style="max-height:50vh; overflow:auto">
              <table class="table table-sm table-bordered align-middle mb-0">
                <thead><tr>
                  ${result && html`<th>结果</th>`}
                  <th>表</th><th>主键</th><th>类型</th><th>修复 SQL</th>
                </tr></thead>
                <tbody>
                  ${list.map((s, i) => html`
                    <tr key=${i}>
                      ${result && html`<td>${s.ok
                        ? html`<span class="badge badge-ok">成功</span>`
                        : html`<span class="badge bg-danger">失败</span><div class="small text-danger">${s.error || ""}</div>`}</td>`}
                      <td class="small">${s.table}</td>
                      <td>${s.pk}</td>
                      <td><${DiffBadge} op=${s.op} /></td>
                      <td><code class="small text-break">${s.sql}</code></td>
                    </tr>`)}
                </tbody>
              </table>
            </div>
          </div>
          <div class="modal-footer">
            ${!result && html`
              <button class="btn btn-secondary" data-bs-dismiss="modal" onClick=${onClose}>取消</button>
              <button class="btn btn-danger" disabled=${busy || !total} onClick=${onConfirm}>
                <i class="bi bi-check2-circle me-1"></i>确认执行（${total} 条）
              </button>`}
            ${result && html`
              <button class="btn btn-primary" data-bs-dismiss="modal" onClick=${onClose}>关闭</button>`}
          </div>
        </div>
      </div>
    </div>`;
}

// ---------- 报告明细模态框 ----------
function ReportModal({ report, onClose, onRepaired }) {
  const ref = useRef(null);
  const [sel, setSel] = useState({});          // "table|pk" -> true
  const [repairPreview, setRepairPreview] = useState(null); // [{table, statements}]
  const [repairResult, setRepairResult] = useState(null);
  const [busy, setBusy] = useState(false);
  // getOrCreateInstance 避免重复实例；监听 hidden 清状态，否则 ESC / 点遮罩
  // 关闭后 detail 仍非 null、组件不卸载，再点「明细」时 useEffect([])
  // 不会重跑 show()，表现为「点了没反应」。
  useEffect(() => {
    const el = ref.current;
    if (!el) {
      toast("报告弹窗节点未就绪，请重试", "danger");
      return;
    }
    let inst = null;
    try {
      inst = bootstrap.Modal.getOrCreateInstance(el);
      // 防御：Bootstrap 实例可能残留「已显示」标记而 DOM 实际是关闭的
      //（上次 hide 动画被打断时会发生）。此时 show() 会被直接 return，
      // 用户表现就是「点了没反应」——先复位实例状态。
      if (inst._isShown && !el.classList.contains("show")) {
        inst._isShown = false;
        inst._isTransitioning = false;
      }
      inst.show();
    } catch (e) {
      // 兜底：Bootstrap 实例不可用时手动显示，保证「点明细一定有反应」
      try {
        el.style.display = "block";
        el.classList.add("show");
        el.removeAttribute("aria-hidden");
        document.body.classList.add("modal-open");
        if (!document.querySelector('.modal-backdrop[data-dc-fallback="1"]')) {
          const bd = document.createElement("div");
          bd.className = "modal-backdrop fade show";
          bd.setAttribute("data-dc-fallback", "1");
          document.body.appendChild(bd);
        }
      } catch (e2) { /* 兜底本身失败则仅提示 */ }
      toast("报告弹窗降级显示：" + ((e && e.message) || e), "warning");
    }
    const onHidden = () => {
      // 兜底模式下必须手动清理遮罩，否则残留 backdrop 会拦截整页点击
      const bd = document.querySelector('.modal-backdrop[data-dc-fallback="1"]');
      if (bd && bd.parentNode) bd.parentNode.removeChild(bd);
      document.body.classList.remove("modal-open");
      if (onClose) onClose();
    };
    el.addEventListener("hidden.bs.modal", onHidden);
    return () => {
      el.removeEventListener("hidden.bs.modal", onHidden);
      try { if (inst) inst.hide(); } catch (e) { /* 实例已销毁 */ }
      const bd = document.querySelector('.modal-backdrop[data-dc-fallback="1"]');
      if (bd && bd.parentNode) bd.parentNode.removeChild(bd);
    };
  }, []);
  if (!report) return null;
  const s = report.summary_json || {};
  const tables = Array.isArray(report.tables_json) ? report.tables_json : [];

  const diffRows = [];   // [{table, diff}]
  tables.forEach((t) => (Array.isArray(t.diffs) ? t.diffs : []).forEach((d) => {
    if (d.repair && !d.repair.trim().startsWith("--")) diffRows.push({ table: t.table, diff: d });
  }));
  const selKey = (tb, pk) => tb + "|" + pk;
  const selCount = Object.values(sel).filter(Boolean).length;
  const toggle = (k) => setSel((p) => ({ ...p, [k]: !p[k] }));
  const selectAll = () => {
    const all = diffRows.every(({ table, diff }) => sel[selKey(table, diff.pk)]);
    const next = {};
    if (!all) diffRows.forEach(({ table, diff }) => { next[selKey(table, diff.pk)] = true; });
    setSel(next);
  };

  const collectGroups = () => {
    const groups = {};
    diffRows.forEach(({ table, diff }) => {
      if (sel[selKey(table, diff.pk)]) {
        (groups[table] = groups[table] || []).push(String(diff.pk));
      }
    });
    return Object.entries(groups).map(([table, pks]) => ({ table, pks }));
  };

  const askRepair = async () => {
    const groups = collectGroups();
    if (!groups.length) { toast("请先勾选要修复的差异行", "warning"); return; }
    setBusy(true);
    try {
      const out = [];
      for (const g of groups) {
        const res = await api("POST", `/api/data-compare-reports/${report.id}/repair`,
          { table: g.table, pks: g.pks, confirm: false });
        if (res.success) out.push({ table: g.table, statements: (res.data.statements || []) });
        else { toast(res.message || "获取修复 SQL 失败", "danger"); return; }
      }
      setRepairPreview(out);
    } catch (e) { toast("请求异常", "danger"); }
    finally { setBusy(false); }
  };

  const doRepair = async () => {
    setBusy(true);
    try {
      let executed = 0, failed = 0, ok = true, msg = "";
      for (const g of (repairPreview || [])) {
        const res = await api("POST", `/api/data-compare-reports/${report.id}/repair`,
          { table: g.table, pks: g.pks, confirm: true });
        if (res.data) { executed += res.data.executed || 0; failed += res.data.failed || 0; }
        if (!res.success) ok = false;
        msg = res.message || msg;
      }
      setRepairResult({ success: ok && failed === 0, message: msg,
        data: { executed, failed, results: [] } });
      if (onRepaired) onRepaired();
    } catch (e) { toast("执行异常", "danger"); }
    finally { setBusy(false); }
  };

  return html`
    <div class="modal fade" id="dcReportModal" tabindex="-1" ref=${ref}>
      <div class="modal-dialog modal-xl">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">对比报告明细</h5>
            <div class="ms-auto d-flex gap-1">
              <a class="btn btn-sm btn-outline-success" title="导出 Excel（概要/表级/差异三工作表）"
                 href=${"/api/data-compare-reports/" + report.id + "/export?format=xlsx"}>
                <i class="bi bi-file-earmark-excel me-1"></i>导出 Excel
              </a>
              <a class="btn btn-sm btn-outline-secondary" title="导出 CSV（差异优先）"
                 href=${"/api/data-compare-reports/" + report.id + "/export?format=csv"}>
                <i class="bi bi-filetype-csv me-1"></i>导出 CSV
              </a>
              <button type="button" class="btn-close align-self-center" data-bs-dismiss="modal" onClick=${() => hideThen(ref, onClose)}></button>
            </div>
          </div>
          <div class="modal-body">
            <div class="mb-2">
              <span class=${"badge " + (report.status === "success" ? "badge-ok" : "bg-danger")}>${report.status}</span>
              <span class="text-muted ms-2">${report.message || ""}</span>
            </div>
            <div class="row g-2 mb-3 text-center">
              <div class="col"><div class="border rounded py-2"><div class="fs-5 fw-bold">${s.tables_total || 0}</div><div class="small text-muted">对比表数</div></div></div>
              <div class="col"><div class="border rounded py-2 text-success"><div class="fs-5 fw-bold">${s.tables_matched || 0}</div><div class="small text-muted">一致</div></div></div>
              <div class="col"><div class="border rounded py-2 text-danger"><div class="fs-5 fw-bold">${s.tables_mismatched || 0}</div><div class="small text-muted">不一致</div></div></div>
              <div class="col"><div class="border rounded py-2 text-warning"><div class="fs-5 fw-bold">${s.tables_failed || 0}</div><div class="small text-muted">失败</div></div></div>
              <div class="col"><div class="border rounded py-2"><div class="fs-5 fw-bold">${fmtDuration(report.duration_sec)}</div><div class="small text-muted">耗时</div></div></div>
            </div>
            ${diffRows.length > 0 && html`
              <div class="d-flex justify-content-between align-items-center mb-1">
                <div class="small text-muted">已定位 ${diffRows.length} 处差异，勾选需修复的行</div>
                <div>
                  <button class="btn btn-sm btn-outline-secondary me-1" onClick=${selectAll}>
                    ${diffRows.every(({ table, diff }) => sel[selKey(table, diff.pk)]) ? "全不选" : "全选"}
                  </button>
                  <button class="btn btn-sm btn-warning" disabled=${selCount === 0 || busy} onClick=${askRepair}>
                    <i class="bi bi-wrench-adjustable me-1"></i>修复选中差异（${selCount}）…
                  </button>
                </div>
              </div>`}
            <table class="table table-sm table-bordered align-middle mb-2">
              <thead><tr>
                <th>表</th><th>源行数</th><th>目标行数</th><th>行数</th><th>校验和</th><th>差异</th><th>说明</th>
              </tr></thead>
              <tbody>
                ${tables.map((t) => html`
                  <tr key=${t.table} class=${t.status === "mismatch" ? "table-danger" : (t.status === "failed" ? "table-warning" : "")}>
                    <td class="fw-bold">${t.table}</td>
                    <td>${t.source_rows === null ? "—" : t.source_rows}</td>
                    <td>${t.target_rows === null ? "—" : t.target_rows}</td>
                    <td>${t.rows_match === null ? "—" : (t.rows_match
                      ? html`<span class="text-success">一致</span>`
                      : html`<span class="text-danger">不一致</span>`)}</td>
                    <td>${t.checksum_match === null ? "—" : (t.checksum_match
                      ? html`<span class="text-success">一致</span>`
                      : html`<span class="text-danger">不一致</span>`)}</td>
                    <td>${(t.diff_count || (t.diffs && t.diffs.length) || t.sample_diff_count || 0)}</td>
                    <td>
                      <${StatusBadge} s=${t.status} />
                      <div class="small text-muted text-break">${t.message || ""}
                        ${t.diffs && t.diffs.length > 0 && html`
                          <details open class="mt-1">
                            <summary class="text-primary small fw-bold">差异行明细（${t.diffs.length} 条）</summary>
                            <table class="table table-sm table-bordered mt-1 mb-0">
                              <thead><tr><th style="width:2em"></th><th>类型</th><th>主键</th><th>源端行</th><th>目标端行</th><th>修复 SQL</th></tr></thead>
                              <tbody>
                                ${t.diffs.map((d) => {
                                  const k = selKey(t.table, d.pk);
                                  return html`
                                    <tr key=${k}>
                                      <td class="text-center">${d.repair && !d.repair.trim().startsWith("--") && html`
                                        <input type="checkbox" checked=${!!sel[k]} onClick=${() => toggle(k)} />`}</td>
                                      <td><${DiffBadge} op=${d.op} /></td>
                                      <td>${d.pk}</td>
                                      <td class="small text-break">${rowStr(d.source)}</td>
                                      <td class="small text-break">${rowStr(d.target)}</td>
                                      <td><code class="small text-break">${d.repair || "—"}</code></td>
                                    </tr>`;
                                })}
                              </tbody>
                            </table>
                          </details>`}
                        ${(!t.diffs || !t.diffs.length) && t.sample_diffs && t.sample_diffs.length > 0 && html`
                          <details class="mt-1">
                            <summary class="text-primary small">抽样差异（前 ${t.sample_diffs.length}）</summary>
                            <div class="small">
                              ${t.sample_diffs.map((d, i) => html`
                                <div class="text-break" key=${i}>差异 ${i + 1} 源: ${rowStr(d.source)} / 目标: ${rowStr(d.target)}</div>`)}
                            </div>
                          </details>`}
                      </div>
                    </td>
                  </tr>`)}
              </tbody>
            </table>
            <div class="small text-muted">
              <i class="bi bi-info-circle me-1"></i>修复仅作用于目标库（恢复端）；执行前会二次确认，修复后建议重新对比验证。
            </div>
          </div>
        </div>
      </div>
      ${repairPreview && !repairResult && html`
        <${RepairModal} reportId=${report.id} groups=${repairPreview} busy=${busy}
          onConfirm=${doRepair}
          onClose=${() => setRepairPreview(null)} />`}
      ${repairResult && html`
        <${RepairModal} reportId=${report.id} groups=${repairPreview} busy=${false} result=${repairResult}
          onClose=${() => { setRepairResult(null); setRepairPreview(null); }} />`}
    </div>`;
}

const LV_NAMES = { quick: "快检", standard: "标准", deep: "深度" };

// ---------- 主应用 ----------
const emptyForm = {
  name: "", tables: "", sample_rows: 100, enable_checksum: false, compare_level: "standard",
  schedule_type: "manual", cron_expr: "", interval_minutes: "", enabled: true,
  source_db_type: "mysql", source_host: "", source_port: "", source_username: "",
  source_password: "", source_database: "", source_schema: "",
  target_db_type: "mysql", target_host: "", target_port: "", target_username: "",
  target_password: "", target_database: "", target_schema: "",
};

function App() {
  const [stats, setStats] = useState({});
  const [tasks, setTasks] = useState([]);
  const [reports, setReports] = useState([]);
  const [formState, setFormState] = useState(null);   // null | {id, values}
  const [detail, setDetail] = useState(null);
  const [detailLoading, setDetailLoading] = useState(null);
  const [taskPage, setTaskPage] = useState(1);
  const [reportPage, setReportPage] = useState(1);

  const refreshAll = useCallback(async () => {
    try {
      const [s, t, r] = await Promise.all([
        api("GET", "/api/data-compare-stats"),
        api("GET", "/api/data-compare-tasks"),
        api("GET", "/api/data-compare-reports"),
      ]);
      setStats(s.success ? s.data : {});
      setTasks(t.success ? t.data : []);
      setReports(r.success ? r.data : []);
    } catch (e) { toast("加载失败", "danger"); }
  }, []);

  useEffect(() => { refreshAll(); }, [refreshAll]);

  // toolbar 静态按钮入口（模板 onclick）
  useEffect(() => {
    window.dcRefresh = refreshAll;
    window.dcCreate = () => setFormState({ id: null, values: { ...emptyForm } });
  }, [refreshAll]);

  const openCreate = () => setFormState({ id: null, values: { ...emptyForm } });
  const openEdit = async (id) => {
    const res = await api("GET", "/api/data-compare-tasks/" + id);
    if (!res.success) { toast("加载任务失败", "danger"); return; }
    const t = res.data;
    const values = { ...emptyForm };
    Object.keys(values).forEach((k) => { if (t[k] !== undefined && t[k] !== null) values[k] = t[k]; });
    values.tables = Array.isArray(t.tables) ? t.tables.join(",") : "";
    values.source_password = "";
    values.target_password = "";
    setFormState({ id, values });
  };

  const saveTask = async (payload) => {
    const id = formState && formState.id;
    const res = id
      ? await api("PUT", "/api/data-compare-tasks/" + id, payload)
      : await api("POST", "/api/data-compare-tasks", payload);
    if (res.success) {
      toast(id ? "已更新" : "已创建", "success");
      setFormState(null);
      refreshAll();
    } else {
      toast(res.message || "保存失败", "danger");
    }
  };

  const runCompare = async (id) => {
    toast("对比任务已启动，后台执行中...", "info");
    const res = await api("POST", "/api/data-compare-tasks/" + id + "/run");
    if (!res.success) { toast(res.message || "启动失败", "danger"); return; }
    let polls = 0;
    const timer = setInterval(async () => {
      polls += 1;
      const r = await api("GET", "/api/data-compare-tasks/" + id + "/reports?limit=1");
      const rep = (r.data && r.data[0]) || {};
      if (rep.status !== "running" || polls > 150) {
        clearInterval(timer);
        toast(rep.status === "success" ? "对比完成：数据一致"
          : "对比完成：" + (rep.message || "发现差异或失败"),
          rep.status === "success" ? "success" : "danger");
        refreshAll();
      }
    }, 2000);
    refreshAll();
  };

  const deleteTask = async (id) => {
    if (!confirm("确认删除该对比任务及其全部报告？")) return;
    const res = await api("DELETE", "/api/data-compare-tasks/" + id);
    toast(res.success ? "已删除" : "删除失败", res.success ? "success" : "danger");
    refreshAll();
  };

  const showReport = async (id) => {
    // BKP.api 对非 2xx 会抛 Error：这里必须兜住，否则点击后是
    // Unhandled Promise Rejection，页面零反馈（表现为「没反应」）。
    setDetailLoading(id);          // 按钮立即进入「加载中…」，明确回应点击
    try {
      const res = await api("GET", "/api/data-compare-reports/" + id);
      if (!res || !res.success) {
        toast((res && res.message) || "加载报告失败", "danger");
        return;
      }
      if (!res.data) { toast("报告数据为空", "danger"); return; }
      setDetail(res.data);
    } catch (e) {
      toast("加载报告异常：" + ((e && e.message) || e), "danger");
    } finally {
      setDetailLoading(null);
    }
  };

  const taskPg = pageSlice(tasks, taskPage);
  const reportPg = pageSlice(reports, reportPage);

  return html`
    <div>
      <div class="row g-3 mb-3">
        <${StatCard} icon="clipboard-data" color="bg-primary bg-opacity-10 text-primary" num=${stats.task_count || 0} label="对比任务" />
        <${StatCard} icon="check-circle" color="bg-success bg-opacity-10 text-success" num=${stats.success_count || 0} label="对比通过" />
        <${StatCard} icon="x-circle" color="bg-danger bg-opacity-10 text-danger" num=${stats.failed_count || 0} label="对比不一致/失败" />
        <${StatCard} icon="clock-history" color="bg-info bg-opacity-10 text-info" num=${stats.last_compare_at ? fmtTime(stats.last_compare_at) : "—"} label="最近对比" />
      </div>

      <div class="page-card mb-3">
        <div class="d-flex justify-content-between align-items-center px-3 py-2 border-bottom">
          <div class="fw-bold"><i class="bi bi-list-check me-1"></i>对比任务</div>
        </div>
        <div class="table-responsive" style="flex:1">
          <table class="table table-hover align-middle mb-0">
            <thead><tr>
              <th>任务</th><th>生产库（源）</th><th>恢复库（目标）</th><th>对比范围</th>
              <th>调度</th><th>状态</th><th>上次运行</th><th class="text-end">操作</th>
            </tr></thead>
            <${TaskTable} tasks=${taskPg.list} onRun=${runCompare} onEdit=${openEdit} onDelete=${deleteTask} />
          </table>
        </div>
        <${PagerBar} pg=${taskPg} onGo=${setTaskPage} />
      </div>

      <div class="page-card">
        <div class="d-flex justify-content-between align-items-center px-3 py-2 border-bottom">
          <div class="fw-bold"><i class="bi bi-file-earmark-diff me-1"></i>对比报告</div>
        </div>
        <div class="table-responsive" style="flex:1">
          <table class="table table-hover align-middle mb-0">
            <thead><tr>
              <th>任务</th><th>结果</th><th>表(总/一致/差异/失败)</th><th>耗时</th><th>时间</th><th class="text-end">操作</th>
            </tr></thead>
            <${ReportTable} reports=${reportPg.list} onShow=${showReport} loadingId=${detailLoading} />
          </table>
        </div>
        <${PagerBar} pg=${reportPg} onGo=${setReportPage} />
      </div>

      ${formState && html`<${TaskModal} state=${formState} onSave=${saveTask} onClose=${() => setFormState(null)} />`}
      ${detail && html`<${ModalBoundary} key=${"dcb" + detail.id}>
        <${ReportModal} key=${"dcr" + detail.id} report=${detail}
          onClose=${() => setDetail(null)} onRepaired=${refreshAll} />
      </${ModalBoundary}>`}
    </div>`;
}

render(html`<${App} />`, document.getElementById("dc-root"));
