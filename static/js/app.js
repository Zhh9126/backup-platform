// -*- coding: utf-8 -*-
// AIDBM（AI 原生智能数据库灾备管理平台）- 前端逻辑（原生 JS + Fetch + Bootstrap）
// UI 遵循 UI_DESIGN_SPEC：Slate + Teal 专业克制体系
// 依赖 bkp-core.js，核心工具函数通过全局 BKP 命名空间提供
(function () {
  "use strict";

  // ---- 引用 BKP 核心工具（已由 bkp-core.js 加载）----
  var $ = BKP.$;
  var $safe = BKP.$safe;
  var api = BKP.api;
  var esc = BKP.esc;
  var fmtTime = BKP.fmtTime;
  var fmtDuration = BKP.fmtDuration;
  var statusBadge = BKP.statusBadge;
  var toast = BKP.toast;
  var fillDbTypeSelect = BKP.fillDbTypeSelect;
  var META = BKP.META;
  var taskModal = null;

  // ---- 任务多选（跨分页保留选中集合；一键备份按勾选清单并行提交）----
  window.taskSel = window.taskSel || new Set();
  function _updateTaskSelCount() {
    const el = document.getElementById("taskSelCount");
    if (el) el.textContent = window.taskSel.size ? `已选 ${window.taskSel.size} 项` : "";
    const all = document.getElementById("taskSelAll");
    if (all) {
      const boxes = Array.from(document.querySelectorAll("#taskTable .task-sel"));
      all.checked = boxes.length > 0 && boxes.every(b => b.checked);
      all.indeterminate = !all.checked && boxes.some(b => b.checked);
    }
  }
  // 事件委托：表格重渲染/翻页后依然有效（不能绑在行上）
  document.addEventListener("change", function (e) {
    const t = e.target;
    if (!t || !t.matches) return;
    if (t.id === "taskSelAll") {
      document.querySelectorAll("#taskTable .task-sel").forEach(b => {
        const tid = Number(b.getAttribute("data-task-id"));
        b.checked = t.checked;
        if (t.checked) window.taskSel.add(tid); else window.taskSel.delete(tid);
      });
      _updateTaskSelCount();
    } else if (t.matches(".task-sel")) {
      const tid = Number(t.getAttribute("data-task-id"));
      if (t.checked) window.taskSel.add(tid); else window.taskSel.delete(tid);
      _updateTaskSelCount();
    }
  });

  // ---- 备份记录统一展示（四要素）：业务系统 + IP + 备份类型 + 备份时间 ----
  var fmtRecordLabel = function (r) {
    if (!r) return "-";
    var name = r.biz_label || "-";
    var ip = r.host_ip || "-";
    var dt = r.db_type_display || r.db_type || "-";
    var t = fmtTime(r.started_at);
    return esc(name) + " @ " + esc(ip) + " · " + esc(dt) + " · " + t;
  };

  // ---- 表格「业务系统」列：业务系统（带 #任务ID）+ IP 双行 ----
  var fmtBizCell = function (r) {
    if (!r) return "-";
    var name = r.biz_label || "-";
    var ip = r.host_ip || "-";
    // 2026-12-04 用户要求：业务系统列不要加粗、不要底色（保持普通正文观感）
    return '<div>' + esc(name) + '</div>' +
           '<div class="small text-muted">' + esc(ip) + '</div>';
  };

  // ---- cron 表达式 → 中文友好描述 ----
  // 支持 5 段：分 时 日 月 周
  var cronZh = function (expr) {
    var s = (expr || "").trim();
    if (!s) return "—";
    var parts = s.split(/\s+/);
    if (parts.length !== 5) return esc(s);
    var minute = parts[0], hour = parts[1], dom = parts[2], month = parts[3], dow = parts[4];
    var WEEK_MAP = { "0": "日", "7": "日", "1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六" };
    var pad2 = function (n) { n = String(n); return n.length < 2 ? "0" + n : n; };
    var hm = function (h, m) { return pad2(h) + ":" + pad2(m); };
    // 每天 HH:MM
    if (dom === "*" && month === "*" && dow === "*" && /^\d+$/.test(hour) && /^\d+$/.test(minute)) {
      return "每天 " + hm(hour, minute) + " 触发";
    }
    // 每 N 分钟
    if (dom === "*" && month === "*" && dow === "*" && hour === "*" && minute.indexOf("/") === 0) {
      return "每 " + minute.slice(1) + " 分钟";
    }
    // 每 N 小时（m=0）
    if (dom === "*" && month === "*" && dow === "*" && hour.indexOf("/") === 0 && minute === "0") {
      return "每 " + hour.slice(1) + " 小时";
    }
    // 每周某天 HH:MM
    if (dom === "*" && month === "*" && /^\d+$/.test(dow) && /^\d+$/.test(hour) && /^\d+$/.test(minute)) {
      return "每周" + (WEEK_MAP[dow] || dow) + " " + hm(hour, minute) + " 触发";
    }
    // 兜底：原样显示（仅中文说明去掉 cron 字符）
    return "定时：" + esc(s);
  };

  // ---- 调度列显示 ----
  var scheduleCell = function (t) {
    if (t.mixed_backup) {
      const full = t.full_schedule_type === "cron" ? "全 " + cronZh(t.full_schedule_expr)
        : t.full_schedule_type === "interval" ? "全 每" + (t.full_schedule_expr || "?") + "分"
        : "全 手动";
      const inc = t.incremental_schedule_type === "cron" ? "增 " + cronZh(t.incremental_schedule_expr)
        : t.incremental_schedule_type === "interval" ? "增 每" + (t.incremental_schedule_expr || "?") + "分"
        : (t.schedule_type === "cron" ? "增 " + cronZh(t.cron_expr)
          : t.schedule_type === "interval" ? "增 每" + (t.interval_minutes || "?") + "分"
          : "增 手动");
      return '<span class="stx-badge stx-badge--primary me-1">组合</span><small class="text-muted">' + esc(full + " / " + inc) + '</small>';
    }
    if (t.schedule_type === "cron") {
      var cronText = cronZh(t.cron_expr);
      // 空 cron 表达式：仅显示"定时"徽标，不显示占位 —
      if (cronText === "—") {
        return '<span class="stx-badge stx-badge--info">定时</span>';
      }
      return '<span class="stx-badge stx-badge--info me-1">定时</span>' +
        '<small class="text-muted">' + cronText + '</small>';
    }
    if (t.schedule_type === "interval") {
      return '<span class="stx-badge stx-badge--info me-1">定时</span>' +
        '<small class="text-muted">每 ' + (t.interval_minutes || "?") + ' 分钟</small>';
    }
    return '<span class="stx-badge stx-badge--neutral">手动</span>';
  };

  // 填充 SSH 主机下拉（数据库任务：优先远程执行 dump）
  const fillSshHostSelect = (sel, hosts = []) => {
    const opts = ['<option value="">— 自动（按数据库地址匹配已纳管主机；远端失败后回退本机）—</option>'];
    (hosts || []).forEach((h) => {
      const label = h.name ? `${esc(h.name)} (${esc(h.host_key)})` : esc(h.host_key);
      opts.push(`<option value="${h.id}">${label}</option>`);
    });
    sel.innerHTML = opts.join("");
  };

  // ------------------------- 二次确认弹窗（7.3） -------------------------
  let confirmModalInst = null;
  let confirmResolver = null;

  function confirmDialog({ title, message, confirmText = "确认", danger = true, warnIcon = true }) {
    return new Promise((resolve) => {
      confirmResolver = resolve;
      $("confirmTitle").innerHTML = (warnIcon ? '<i class="bi bi-exclamation-triangle-fill modal-warn-icon"></i> ' : "") + esc(title);
      $("confirmBody").textContent = message;
      const okBtn = $("confirmOk");
      okBtn.textContent = confirmText;
      okBtn.className = "btn " + (danger ? "btn-danger" : "btn-primary");
      if (!confirmModalInst) {
        const cmEl = document.getElementById("confirmModal");
        if (cmEl) confirmModalInst = STX.modal(cmEl);
      }
      confirmModalInst.show();
    });
  }

  function bindConfirmModal() {
    const modal = $("confirmModal");
    if (!modal) return;
    $("confirmOk").onclick = () => {
      const r = confirmResolver; confirmResolver = null;
      confirmModalInst.close();
      if (r) r(true);
    };
    $("confirmCancel").onclick = () => {
      const r = confirmResolver; confirmResolver = null;
      confirmModalInst.close();
      if (r) r(false);
    };
    // 遮罩 / Esc 关闭视为取消
    modal.addEventListener("stx:closed", () => {
      if (confirmResolver) { const r = confirmResolver; confirmResolver = null; r(false); }
    });
  }

  // 剪贴板降级：HTTP 环境 navigator.clipboard 为 undefined（安全上下文限制），
  // 复制日志等按钮统一走 copyText（clipboard API → execCommand 回退）
  window.copyText = function (text) {
    return new Promise((resolve, reject) => {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(resolve)
          .catch(() => { try { _execCopy(text) ? resolve() : reject(new Error("copy failed")); } catch (e) { reject(e); } });
        return;
      }
      try { _execCopy(text) ? resolve() : reject(new Error("copy failed")); } catch (e) { reject(e); }
    });
    function _execCopy(t) {
      const ta = document.createElement("textarea");
      ta.value = t; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      return ok;
    }
  };

  // ------------------------- 侧边栏（7.1） -------------------------
  function bindSidebar() {
    const layout = $("layout");
    const toggle = $("sidebarToggle");
    if (!layout || !toggle) return;

    const isNarrow = () => window.matchMedia("(max-width: 992px)").matches;

    // 折叠记忆（v2 键：作废旧的 sidebar-collapsed 值——默认展开，
    // 仅用户手动点汉堡折叠才记忆）
    if (!isNarrow() && localStorage.getItem("sidebar-collapsed-v2") === "1") {
      layout.classList.add("sidebar-collapsed");
    }

    toggle.onclick = () => {
      if (isNarrow()) {
        // 窄屏：抽屉模式——唤起/收起 + 遮罩
        layout.classList.toggle("sidebar-open");
        return;
      }
      const collapsed = layout.classList.toggle("sidebar-collapsed");
      localStorage.setItem("sidebar-collapsed-v2", collapsed ? "1" : "0");
    };

    // 遮罩点击 → 收起抽屉
    const overlay = $("sidebarOverlay");
    if (overlay) {
      overlay.addEventListener("click", () => layout.classList.remove("sidebar-open"));
    }

    // 点菜单后：高亮即时切换（跳转前视觉反馈）；侧边栏保持展开不动
    //（宽屏不折叠、窄屏抽屉随整页跳转自然复位）。
    // 跳转后的滚动定位见下方 nav 定位逻辑（active 居中）。
    layout.addEventListener("click", (ev) => {
      const a = ev.target.closest(".nav-link");
      if (!a) return;
      layout.querySelectorAll(".nav-link.active").forEach((el) => el.classList.remove("active"));
      a.classList.add("active");
    });

    // 窗口尺寸切换时清理另一模式的残留状态
    window.addEventListener("resize", () => {
      if (isNarrow()) {
        layout.classList.remove("sidebar-collapsed");
      } else {
        layout.classList.remove("sidebar-open");
      }
    });

    // 侧边栏菜单长于视口：nav 是独立滚动容器（品牌区常驻）。
    // 每次页面加载都把当前激活项滚动到可视区（居中）——菜单很长，
    // 点底部的菜单后不用再手动下拉找当前项在哪。
    try {
      const nav = document.querySelector(".sidebar .nav");
      if (!nav) return;
      const active = nav.querySelector(".nav-link.active");
      if (active) {
        const top = active.offsetTop;
        const bottom = top + active.offsetHeight;
        if (top < nav.scrollTop || bottom > nav.scrollTop + nav.clientHeight) {
          nav.scrollTop = Math.max(0, top - nav.clientHeight / 2 + active.offsetHeight / 2);
        }
      }
    } catch (e) { /* 不影响主流程 */ }
  }

  // ------------------------- 仪表盘 -------------------------
  // 仪表盘 4 维分项（与后端 _calc_health 输出顺序/标签一致）
  const HEALTH_KEYS = [
    { key: "保护覆盖",   max: 25, icon: "bi-shield-check" },
    { key: "备份成功率", max: 30, icon: "bi-check2-circle" },
    { key: "调度完备",   max: 15, icon: "bi-calendar-event" },
    { key: "RPO 合规",   max: 20, icon: "bi-stopwatch" },
    { key: "备份时效",   max: 10, icon: "bi-arrow-repeat" },
  ];
  // 状态键 -> 颜色（与 badge-ok/badge-fail/badge-sim/badge-run 协调）
  const STATUS_COLOR = {
    success:   "#10b981",  // 绿
    simulated: "#3b82f6",  // 蓝
    running:   "#f59e0b",  // 黄
    failed:    "#ef4444",  // 红
    never:     "#94a3b8",  // 灰
  };

  function _parseHealthItem(line) {
    // 形如: "任务覆盖: 30/30 (11 个任务)"
    const m = String(line || "").match(/^([^:]+):\s*(\d+)\/(\d+)(?:\s*\((.+)\))?/);
    if (!m) return null;
    return { label: m[1].trim(), got: +m[2], max: +m[3], tail: m[4] || "" };
  }

  function _healthItemHtml(item) {
    const pct = item.max > 0 ? Math.round((item.got / item.max) * 100) : 0;
    const cls = pct >= 80 ? "hd-good" : pct >= 50 ? "hd-warn" : "hd-bad";
    const meta = item.max
      ? `<div class="hd-meta"><b>${item.got}<span class="text-muted" style="font-size:12px">/${item.max}</span></b>` +
        `<span class="text-muted">${pct}%</span></div>`
      : "";
    return `
      <div class="health-item">
        <div class="hd-label"><i class="bi ${item.icon || 'bi-bar-chart'}"></i>${esc(item.label)}${item.tail ? ` <span class="text-muted">(${esc(item.tail)})</span>` : ""}</div>
        <div class="hd-bar"><span class="${cls}" style="width:${pct}%"></span></div>
        ${meta}
      </div>`;
  }

  function _distRow(name, value, total, color, href) {
    const pct = total > 0 ? Math.round((value / total) * 100) : 0;
    const click = href
      ? ` style="cursor:pointer" title="点击查看明细" onclick="location.href='${href}'"`
      : "";
    return `
      <div class="dist-row"${click}>
        <span class="dr-name">${esc(name)}</span>
        <div class="dr-bar"><span style="width:${pct}%; background:${color}"></span></div>
        <span class="dr-val"><b>${value}</b> <span class="text-muted">(${pct}%)</span></span>
      </div>`;
  }

  // -------------------- 仪表盘态势（保护 / 合规 / 趋势 / 风险） --------------------
  // 说明：全部用内联 SVG + CSS 绘制，不引入任何 CDN 图表库（离线部署要求）。

  /** 近 7 天备份趋势：绿=成功，红=失败（堆叠柱状，纯 SVG）。 */
  function _trendChart(trend) {
    if (!trend || !trend.length) return '<div class="dist-empty">暂无趋势数据</div>';
    const max = Math.max(1, ...trend.map((b) => b.total || 0));
    const H = 110, gap = 3, n = trend.length, bw = (100 - gap * (n - 1)) / n;
    let bars = "";
    trend.forEach((b, i) => {
      const okH = ((b.success || 0) / max) * H;
      const badH = ((b.failed || 0) / max) * H;
      const x = i * (bw + gap);
      if (okH > 0) {
        bars += `<rect x="${x.toFixed(2)}" y="${(H - okH).toFixed(2)}" width="${bw.toFixed(2)}" height="${okH.toFixed(2)}" fill="var(--stx-success, #10b981)" rx="1"><title>${esc(b.date)} 成功 ${b.success}</title></rect>`;
      }
      if (badH > 0) {
        bars += `<rect x="${x.toFixed(2)}" y="${(H - okH - badH).toFixed(2)}" width="${bw.toFixed(2)}" height="${badH.toFixed(2)}" fill="var(--stx-danger, #ef4444)" rx="1"><title>${esc(b.date)} 失败 ${b.failed}</title></rect>`;
      }
      if (!b.total) {
        bars += `<rect x="${x.toFixed(2)}" y="${H - 2}" width="${bw.toFixed(2)}" height="2" fill="var(--stx-border, #e2e8f0)" rx="1"><title>${esc(b.date)} 无备份</title></rect>`;
      }
      // 柱顶数值：让人不用悬停就能看到当天总量（成功/失败分色标注）
      if (b.total) {
        const txtY = Math.max(4, H - okH - badH - 1.5);
        const col = (b.failed || 0) > (b.success || 0) ? "var(--stx-danger, #ef4444)" : "var(--stx-primary, #0f766e)";
        bars += `<text x="${(x + bw / 2).toFixed(2)}" y="${txtY.toFixed(2)}" font-size="3.4" fill="${col}" text-anchor="middle">${b.total}</text>`;
      }
    });
    const labels = trend.map((b) => `<span>${esc(String(b.date).slice(5))}</span>`).join("");
    return `<div class="trend-wrap">
      <svg viewBox="0 0 100 ${H}" preserveAspectRatio="none" class="trend-svg">${bars}</svg>
      <div class="trend-labels">${labels}</div>
      <div class="trend-legend">
        <span><i style="background:#10b981"></i>成功</span>
        <span><i style="background:#ef4444"></i>失败</span>
        <span class="text-muted">峰值 ${max} 次/天</span>
      </div>
    </div>`;
  }

  const SEV_CLS = { high: "sev-high", medium: "sev-medium", low: "sev-low" };
  const SEV_ICON = { high: "bi-exclamation-octagon", medium: "bi-exclamation-triangle", low: "bi-info-circle" };

  /** 需要关注的风险清单（逾期 / 从未备份 / 最近失败 / 缺调度）。 */
  function _attentionList(items) {
    if (!items || !items.length) {
      return '<div class="att-empty"><i class="bi bi-check2-circle"></i> 暂无需要关注的事项</div>';
    }
    return items.map((a) => {
      const sev = SEV_CLS[a.severity] || "sev-low";
      const icon = SEV_ICON[a.severity] || "bi-info-circle";
      const link = a.task_id ? `data-goto-task="${esc(a.task_id)}"` : "";
      return `<div class="att-row ${sev}" ${link} title="点击跳转到该任务">
        <i class="bi ${icon}"></i>
        <div class="att-body">
          <div class="att-title">${esc(a.title || "-")}</div>
          <div class="att-detail">${esc(a.detail || "")}</div>
        </div>
      </div>`;
    }).join("");
  }

  /** 容量与增长：磁盘占用 + 近 7 天备份增量 + 按当前增速的可用天数预测。 */
  function _capacityHtml(cap) {
    if (!cap || cap.total_bytes == null) return '<div class="dist-empty">暂无容量数据</div>';
    const pct = cap.used_pct || 0;
    const cls = pct >= 90 ? "hd-bad" : pct >= 70 ? "hd-warn" : "hd-good";
    const eta = cap.eta_days != null
      ? (cap.eta_days > 3650 ? "> 10 年" : `${cap.eta_days} 天`)
      : "—";
    return `<div class="cap-block">
      <div class="hd-label"><i class="bi bi-hdd"></i> 备份目录所在磁盘</div>
      <div class="hd-bar"><span class="${cls}" style="width:${Math.min(pct, 100)}%"></span></div>
      <div class="hd-meta"><b>${pct}%</b><span class="text-muted">已用 ${esc(cap.used_human || "-")} / 可用 ${esc(cap.free_human || "-")}</span></div>
    </div>
    <div class="cap-grid">
      <div><span class="text-muted">备份产物</span><b>${esc(cap.backup_human || "-")}</b></div>
      <div><span class="text-muted">近 7 天增量</span><b>${esc(cap.growth_7d_human || "-")}</b></div>
      <div><span class="text-muted">预计可用</span><b>${esc(eta)}</b></div>
    </div>`;
  }

  /** 实时保护（CDP / 日志流）运行状态。 */
  function _rtHtml(rt) {
    if (!rt || !rt.total) return '<div class="dist-empty">未启用实时保护任务</div>';
    return `<div class="rt-head">
        <span class="rt-pill ok"><i class="bi bi-broadcast"></i> 正常 ${rt.running || 0}</span>
        <span class="rt-pill bad"><i class="bi bi-exclamation-circle"></i> 异常 ${rt.degraded || 0}</span>
        <span class="text-muted">共 ${rt.total} 个</span>
      </div>` +
      (rt.items || []).map((it) => `<div class="rt-row">
          <span class="rt-dot ${it.status === "running" ? "ok" : "bad"}"></span>
          <span class="rt-name">${esc(it.name)}</span>
          <span class="text-muted rt-reason" title="${esc(it.reason || "")}">${esc((it.reason || it.status || "").slice(0, 28))}</span>
        </div>`).join("");
  }

  /** 相对时间：把"下次执行时间"变成「x 分钟后 / 明天 02:00」。 */
  function _relTime(iso) {
    if (!iso) return "";
    const t = new Date(String(iso).replace(" ", "T"));
    if (isNaN(t.getTime())) return fmtTime(iso);
    const diff = Math.round((t.getTime() - Date.now()) / 60000);
    if (diff <= 0) return "即将执行";
    if (diff < 60) return diff + " 分钟后";
    if (diff < 1440) return Math.floor(diff / 60) + " 小时后";
    return Math.floor(diff / 1440) + " 天后";
  }

  /** 已运行时长（秒 → 人话）。 */
  function _durText(sec) {
    if (sec == null) return "";
    if (sec < 60) return sec + " 秒";
    if (sec < 3600) return Math.floor(sec / 60) + " 分钟";
    return (sec / 3600).toFixed(1) + " 小时";
  }

  /** 「正在执行 / 即将执行」两段式渲染。 */
  function _nextRunsHtml(rows, running) {
    const run = running || [];
    const plan = rows || [];
    let html = "";

    // ---- 正在执行 ----
    html += '<div class="small text-muted mb-1">正在执行 ' +
      '<span class="stx-badge stx-badge--primary">' + run.length + '</span></div>';
    if (!run.length) {
      html += '<div class="dist-empty">当前没有正在执行的备份</div>';
    } else {
      html += run.map((r) => `<div class="nr-row">
          <span class="rt-dot ok"></span>
          <span class="nr-name" title="${esc(((window.__dbTypeNames || {})[r.db_type] || r.db_type || "") + " " + (r.host || ""))}">${esc(r.name)}</span>
          <span class="nr-time text-primary">${esc(_durText(r.elapsed_sec))}</span>
        </div>`).join("");
    }

    // ---- 即将执行 ----
    html += '<div class="small text-muted mt-2 mb-1">即将执行 ' +
      '<span class="stx-badge stx-badge--neutral">' + plan.length + '</span></div>';
    if (!plan.length) {
      html += '<div class="dist-empty">暂无已排程任务（任务未配置 cron/间隔，或未绑定策略）</div>';
    } else {
      html += plan.map((r) => {
        const badge = r.source === "scheduler" ? ""
          : (r.source === "policy"
            ? '<span class="stx-badge stx-badge--info ms-1">策略</span>' : "");
        return `<div class="nr-row">
          <span class="nr-name">${esc(r.name)}${badge}</span>
          <span class="nr-time" title="${esc(fmtTime(r.next_at))}">${esc(_relTime(r.next_at))}</span>
        </div>`;
      }).join("");
    }
    return html;
  }

  // 备份落点安全横幅：容器未挂卷 / 程序目录内且已有产物 → 容器重建即丢备份
  // 口径：同一个「严重级别 + 目录」只提示一次（用户点「知道了」后记住），
  // 目录变了或风险升级（warning→critical）会重新提示一次。
  const STORAGE_BANNER_KEY = "aidbm_storage_banner_acked_v1";
  // 「知道了」= 永久不再提示（2026-12-01 用户口径：提示一次即可，不再反复出现）
  const STORAGE_BANNER_OFF_KEY = "aidbm_storage_banner_off_v1";
  let _storageBannerKey = "";

  function _storageAcked() {
    try { return JSON.parse(localStorage.getItem(STORAGE_BANNER_KEY) || "[]") || []; }
    catch (e) { return []; }
  }

  function _storageBannerOff() {
    try { return localStorage.getItem(STORAGE_BANNER_OFF_KEY) === "1"; }
    catch (e) { return false; }
  }

  window.dismissStorageSafetyBanner = function () {
    const box = $("storageSafetyBanner");
    if (box) box.classList.add("d-none");
    try {
      // 永久关闭：目录/风险级别再变化也不弹（设置页可"重新开启"）
      localStorage.setItem(STORAGE_BANNER_OFF_KEY, "1");
      if (_storageBannerKey) {
        const acked = _storageAcked().filter((k) => k !== _storageBannerKey);
        acked.push(_storageBannerKey);
        localStorage.setItem(STORAGE_BANNER_KEY, JSON.stringify(acked.slice(-10)));
      }
    } catch (e) { /* 隐私模式下存不了就每次提示，不阻断 */ }
    const state = $("ssBannerState");
    if (state) state.textContent = "已永久关闭仪表盘安全提示";
  };

  window.resetStorageSafetyBanner = function () {
    try {
      localStorage.removeItem(STORAGE_BANNER_OFF_KEY);
      localStorage.removeItem(STORAGE_BANNER_KEY);
    } catch (e) { /* 忽略 */ }
    const state = $("ssBannerState");
    if (state) state.textContent = "已重新开启：下次进入仪表盘会再次提示（若仍有风险）";
    if (typeof toast === "function") toast("已重新开启仪表盘安全提示", "success");
  };

  async function checkStorageSafetyBanner() {
    const box = $("storageSafetyBanner");
    if (!box) return;
    // 已点过「知道了」→ 永久不再提示（设置页可重新开启）
    if (_storageBannerOff()) return;
    try {
      const r = await api("GET", "/api/system/storage-safety");
      const sev = r.severity || "ok";
      if (sev !== "critical" && sev !== "warning") return;
      _storageBannerKey = sev + "|" + (r.path || "");
      if (_storageAcked().indexOf(_storageBannerKey) >= 0) return;
      setTxt("storageSafetyText", r.message || "");
      box.classList.remove("d-none");
      if (sev === "warning") {
        box.classList.remove("alert-danger");
        box.classList.add("alert-warning");
      }
    } catch (e) { /* 评估失败不打扰用户 */ }
  }

  async function initDashboard() {
    checkStorageSafetyBanner();
    const d = await api("GET", "/api/dashboard");

    // 顶部 4 卡
    $("st_db_tasks").textContent = d.db_task_count ?? 0;
    const sr = d.success_rate_24h || {};
    $("st_success_rate").textContent = sr.rate == null ? "-" : sr.rate + "%";
    $("st_success_detail").textContent = sr.total
      ? `成功 ${sr.success} / 共 ${sr.total} 次（失败 ${sr.failed}）`
      : "近 24h 无备份执行";
    // 备份对象全景（对象存储 / 虚拟机）
    setTxt("st_os_tasks", d.os_task_count ?? 0);
    setTxt("st_os_sub", "MinIO / OSS / COS / S3 兼容 · 点击配置任务");
    const vm = d.vm_summary || {};
    setTxt("st_vm_protected", vm.protected ?? 0);
    setTxt("st_vm_sub", vm.protected
      ? `已纳管平台 ${vm.hypervisors ?? 0} · 恢复点 ${vm.recovery_points ?? 0}`
      : "尚未纳管虚拟化平台 · 点击配置");
    $("st_file_tasks").textContent = d.file_task_count ?? 0;
    $("st_size").textContent = (d.total_size_human && d.total_size_human !== "0 B")
      ? d.total_size_human
      : ((d.total_size_gb != null ? d.total_size_gb.toFixed(2) : "0.00") + " GB");
    const health = d.health_score != null ? d.health_score : 0;
    const healthColor = health >= 80 ? "var(--success)" : health >= 50 ? "var(--warning)" : "var(--error)";
    $("st_health").innerHTML = `<span style="color:${healthColor}">${health}</span><span class="text-muted" style="font-size:14px">/100</span>`;

    // 存储池加密任务数（来自 dashboard 返回）
    $("st_encrypt_enabled").textContent = d.encrypt_pool_tasks != null ? d.encrypt_pool_tasks : "-";

    // 全局重删统计（参照白皮书 §2.4 全局重删）
    try {
      const ds = await api("GET", "/api/dedup/stats");
      const s = ds.stats || {};
      $("st_dedup_ratio").textContent = (s.dedup_ratio_pct != null ? s.dedup_ratio_pct : 0) + "%";
      $("st_dedup_saved").textContent = s.saved_bytes_human != null ? s.saved_bytes_human : "-";
      // 口径说明：该比例按 (逻辑量-物理量)/逻辑量 计算，含压缩收益；
      // 样本块数很少时（如刚启用）比例不可外推，需明示，避免误读。
      const blocks = s.unique_blocks || s.total_references || 0;
      const $dt = $("st_dedup_tail");
      if ($dt) {
        $dt.textContent = blocks
          ? `压缩+重删，基于 ${blocks} 个块样本`
          : "暂无重删样本";
      }
    } catch (e) {
      $("st_dedup_ratio").textContent = "-";
      $("st_dedup_saved").textContent = "-";
    }

    // 健康详情（4 维分项进度条）
    const healthLines = (d.health_details || []).map(_parseHealthItem).filter(Boolean);
    const $hd = $("healthDetails");
    if (healthLines.length) {
      $hd.innerHTML = healthLines.map((it) => {
        // 根据 label 找 icon
        const conf = HEALTH_KEYS.find((k) => k.key === it.label);
        return _healthItemHtml(Object.assign({}, it, { icon: conf ? conf.icon : "bi-bar-chart" }));
      }).join("");
    } else {
      $hd.innerHTML = '<div class="text-muted">暂无健康分项数据</div>';
    }

    // 最近备份记录（中文展示 + 新列顺序）
    const recent = d.recent_records || [];
    $("recentRecords").innerHTML = recent.length
      ? recent.map((r) => {
          const mode = r.backup_mode_display || r.backup_mode || "-";
          const modeCls = r.backup_mode === "physical" ? "mode-chip physical" : "mode-chip";
          return `<tr>
            <td class="col-name" title="备份记录 ${esc(r.task_id ?? "")}">${esc(r.task_name || "-")}</td>
            <td>${esc(r.biz_system || "-")}</td>
            <td><span class="stx-badge stx-badge--outline">${esc(r.backup_type_display || r.backup_type || "-")}</span></td>
            <td><code>${esc(r.host_ip || "-")}</code></td>
            <td><span class="${modeCls}">${esc(mode)}</span></td>
            <td>${esc(fmtDuration(r.duration_sec))}</td>
            <td>${esc(r.size_human || "-")}</td>
            <td>${statusBadge(r.status)}</td>
            <td class="col-time">${esc(fmtTime(r.started_at))}</td>
          </tr>`;
        }).join("")
      : '<tr><td colspan="9" class="text-muted text-center py-4">暂无备份记录</td></tr>';

    // 数据库类型分布（中文名 + 百分比条）
    const dbMap = d.db_counter_display || {};
    const dbTotal = Object.values(d.db_counter || {}).reduce((a, b) => a + b, 0) || 1;
    const dbEntries = Object.entries(dbMap);
    $("dbDist").innerHTML = dbEntries.length
      ? dbEntries.map(([k, v]) => _distRow(v, d.db_counter[k], dbTotal, "#3b82f6",
          "/tasks?db_type=" + encodeURIComponent(k))).join("")
      : '<div class="dist-empty">暂无数据</div>';

    // 备份状态分布（中文名 + 颜色按状态）
    const stMap = d.status_counter_display || {};
    const stTotal = Object.values(d.status_counter || {}).reduce((a, b) => a + b, 0) || 1;
    const stEntries = Object.entries(stMap);
    $("statusDist").innerHTML = stEntries.length
      ? stEntries.map(([k, v]) => {
          // v 是中文展示名；原值在 d.status_counter[k]
          return _distRow(v, d.status_counter[k], stTotal, STATUS_COLOR[k] || "#94a3b8",
            "/records?status=" + encodeURIComponent(k));
        }).join("")
      : '<div class="dist-empty">暂无数据</div>';

    // ---- 保护态势 & RPO 合规（第二排卡片） ----
    const prot = d.protection || {};
    setTxt("st_protected", `${prot.protected ?? 0}/${prot.enabled ?? 0}`);
    setTxt("st_coverage", `${prot.coverage_pct ?? 0}%`);
    const rpo = d.rpo || {};
    setTxt("st_rpo_rate", `${rpo.rate_pct ?? 0}%`);
    setTxt("st_rpo_tail", `${rpo.violated ?? 0} 个任务超出 RPO`);
    const att = d.attention || [];
    const highN = att.filter((a) => a.severity === "high").length;
    setTxt("st_risk", highN);
    setTxt("st_risk_tail", highN ? "需立即处理" : "无高危项");
    const rec = d.recovery || {};
    setTxt("st_recovery", rec.points ?? 0);
    setTxt("st_recovery_tail", rec.latest_at ? `最新 ${fmtTime(rec.latest_at)}` : "暂无恢复点");

    // ---- 近 7 天趋势 ----
    const $trend = $("trendChart");
    if ($trend) $trend.innerHTML = _trendChart(d.trend);

    // ---- AI 风险告警概览（点击进 /alert 页看明细） ----
    const al = d.alerts || {};
    setHtml("alertSummary", (al.total || al.critical || al.high)
      ? `<a href="/alert" class="rt-pill ${(al.critical || al.high) ? "bad" : "ok"}"
           title="AI 风险预测：严重 ${al.critical || 0} / 高 ${al.high || 0} / 中 ${al.medium || 0}">
           <i class="bi bi-robot"></i> 告警 ${al.critical || 0}/${al.high || 0}
         </a>`
      : "");

    // ---- 需要关注（每页 3 条分页，避免长列表挤压首页版面） ----
    window.renderAttention = function () {
      const $att = $("attentionList");
      if (!$att) return;
      const pgAtt = Pager.slice("attention", att, 3);
      $att.innerHTML = _attentionList(pgAtt.list);
      // 分页条挂独立容器（卡内列表下方），与列表内容分离，杜绝溢出遮挡
      Pager.attach("attention", $("attentionPager"), pgAtt.page, pgAtt.pages, pgAtt.total, window.renderAttention);
      $att.querySelectorAll("[data-goto-task]").forEach((el) => {
        el.addEventListener("click", () => {
          const tid = el.getAttribute("data-goto-task");
          if (tid) location.href = `/tasks?focus=${encodeURIComponent(tid)}`;
        });
      });
    };
    window.renderAttention();

    // ---- 容量 / 实时 / 即将执行 ----
    setHtml("capacityBox", _capacityHtml(d.capacity));
    setHtml("rtBox", _rtHtml(d.rt));
    setHtml("nextRunsBox", _nextRunsHtml(d.next_runs, d.running));

    // ---- 可信度四指标（演练通过率 / 副本复制成功率 / 环比 / 保护对象覆盖率） ----
    _renderTrustMetrics(d);
    document.querySelectorAll("[data-metric]").forEach(function (el) {
      el.addEventListener("click", function () {
        _showMetricDetail(el.getAttribute("data-metric"), d);
      });
    });
  }

  /** 可信度四指标卡片渲染（数值全部来自后端真实统计）。 */
  function _renderTrustMetrics(d) {
    // ① 恢复演练通过率
    const dr = d.drills || {};
    setTxt("st_drill_rate", dr.pass_rate_pct == null ? "暂无演练" : dr.pass_rate_pct + "%");
    const dTail = $("st_drill_tail");
    if (dTail) {
      const parts = [];
      if (dr.finished) parts.push((dr.passed || 0) + "/" + dr.finished + " 次通过");
      if (dr.last_at) parts.push("最近 " + fmtTime(dr.last_at));
      if (dr.is_overdue) parts.push(dr.overdue_days == null ? "从未演练" : "超期 " + dr.overdue_days + " 天");
      dTail.textContent = parts.join(" · ") || "尚无演练记录";
      dTail.className = "stx-stat-meta stat-sub " + (dr.is_overdue ? "risk" : (dr.finished ? "ok" : ""));
    }

    // ② 副本 / 异地复制成功率
    const rp = d.replication || {};
    setTxt("st_rep_rate", rp.rate_pct == null ? (rp.has_remote_target ? "-" : "未配置") : rp.rate_pct + "%");
    const rTail = $("st_rep_tail");
    if (rTail) {
      if (!rp.has_remote_target) {
        rTail.textContent = "未启用远端存储目标";
        rTail.className = "stx-stat-meta stat-sub warn";
      } else {
        rTail.textContent = "近 " + (rp.window_days || 7) + " 天 " + (rp.replicated || 0) + "/" + (rp.total || 0) + " 已复制"
          + (rp.not_replicated ? "，" + rp.not_replicated + " 未复制" : "");
        rTail.className = "stx-stat-meta stat-sub " + (rp.not_replicated ? "risk" : "ok");
      }
    }

    // ③ 环比（本周 vs 上周）
    const wow = d.wow || {};
    const cur = wow.current || {}, prev = wow.previous || {};
    const delta = wow.delta_pp;
    const $wow = $("st_wow");
    if ($wow) {
      if (delta == null) {
        $wow.textContent = cur.rate_pct == null ? "-" : cur.rate_pct + "%";
      } else {
        const col = delta > 0 ? "var(--success)" : (delta < 0 ? "var(--error)" : "#334155");
        const ico = delta > 0 ? "arrow-up" : (delta < 0 ? "arrow-down" : "dash");
        $wow.innerHTML = '<span style="color:' + col + '"><i class="bi bi-' + ico + '"></i> '
          + (delta >= 0 ? "+" : "") + delta + "pp</span>";
      }
    }
    const wTail = $("st_wow_tail");
    if (wTail) {
      wTail.textContent = "本周 " + (cur.rate_pct == null ? "-" : cur.rate_pct + "%")
        + " · 上周 " + (prev.rate_pct == null ? "-" : prev.rate_pct + "%");
      wTail.className = "stx-stat-meta stat-sub " + (delta == null ? "" : (delta > 0 ? "ok" : (delta < 0 ? "risk" : "")));
    }

    // ④ 保护对象覆盖率（实例级为主口径，库级见明细）
    const ob = d.objects || {};
    const dbL = ob.db || {}, inL = ob.instance || {};
    setTxt("st_obj_cov", inL.rate_pct == null ? "-" : inL.rate_pct + "%");
    const oTail = $("st_obj_tail");
    if (oTail) {
      oTail.textContent = "实例 " + (inL.covered || 0) + "/" + (inL.total || 0)
        + " · 库 " + (dbL.covered || 0) + "/" + (dbL.total || 0);
      oTail.className = "stx-stat-meta stat-sub " + ((inL.uncovered || dbL.uncovered) ? "risk" : "ok");
    }
  }

  const METRIC_TITLES = {
    drills: "恢复演练通过率 · 明细",
    replication: "副本/异地复制成功率 · 明细",
    wow: "成功率环比 · 近两周对比",
    objects: "保护对象覆盖率 · 未覆盖清单",
  };

  /** 打开指标明细弹窗。 */
  function _showMetricDetail(metric, d) {
    const titleEl = $("metricModalTitle"), bodyEl = $("metricModalBody");
    if (!titleEl || !bodyEl) return;
    titleEl.textContent = METRIC_TITLES[metric] || "指标明细";
    bodyEl.innerHTML = _metricDetailHtml(metric, d);
    const el = document.getElementById("metricModal");
    if (el && window.STX) window.STX.modal(el).show();
  }

  /** 指标明细内容（全部取后端真实统计，不做前端推算）。 */
  function _metricDetailHtml(metric, d) {
    if (metric === "drills") {
      const dr = d.drills || {};
      const over = dr.is_overdue
        ? (dr.overdue_days == null ? "，从未演练" : "，已超期 " + dr.overdue_days + " 天")
        : "，周期内正常";
      const rows = (dr.items || []).map(function (it) {
        return "<tr><td>" + esc(it.name || "-") + "</td><td>" + statusBadge(it.status) + "</td><td>"
          + (it.score == null ? "-" : esc(String(it.score))) + "</td><td class=\"col-time\">"
          + esc(fmtTime(it.finished_at)) + "</td></tr>";
      }).join("");
      return '<div class="metric-kv">'
        + '<div><span>通过率</span><b>' + (dr.pass_rate_pct == null ? "-" : dr.pass_rate_pct + "%") + "</b></div>"
        + '<div><span>通过 / 已出结果</span><b>' + (dr.passed || 0) + " / " + (dr.finished || 0) + "</b></div>"
        + '<div><span>平均得分</span><b>' + (dr.avg_score == null ? "-" : dr.avg_score) + "</b></div>"
        + '<div><span>最近演练</span><b>' + (dr.last_at ? esc(fmtTime(dr.last_at)) : "无") + "</b></div>"
        + "</div>"
        + '<div class="metric-hint">演练周期目标 ' + (dr.interval_days || 90) + " 天" + over
        + "；待执行 " + Math.max((dr.total || 0) - (dr.finished || 0), 0) + " 次不计入通过率分母。</div>"
        + '<table class="stx-table stx-table--compact metric-table mb-0"><thead><tr><th>演练名称</th><th>状态</th><th>得分</th><th>完成时间</th></tr></thead><tbody>'
        + (rows || '<tr><td colspan="4" class="text-muted text-center py-3">暂无演练记录</td></tr>')
        + "</tbody></table>";
    }
    if (metric === "replication") {
      const rp = d.replication || {};
      const failRows = (rp.failed_targets || []).map(function (t) {
        return "<tr><td>" + esc(t.name || "-") + "</td><td><code>" + esc(t.type || "-") + "</code></td>"
          + '<td class="text-danger">' + esc(t.last_error || "-") + "</td></tr>";
      }).join("");
      const rows = (rp.unreplicated_items || []).map(function (it) {
        return "<tr><td>" + esc(it.task_name || "-") + "</td><td class=\"col-time\">"
          + esc(fmtTime(it.started_at)) + "</td><td>" + esc(it.size_human || "-") + "</td><td><code>"
          + esc(it.storage_tier || "local") + "</code></td></tr>";
      }).join("");
      const tgtList = (rp.targets || []).map(function (t) {
        return esc(t.name || t.type || "-") + "(" + esc(t.type || "") + ")";
      }).join("、") || "无";
      return '<div class="metric-kv">'
        + '<div><span>成功率</span><b>' + (rp.rate_pct == null ? "未配置远端目标" : rp.rate_pct + "%") + "</b></div>"
        + '<div><span>近 ' + (rp.window_days || 7) + " 天成功备份</span><b>" + (rp.total || 0) + " 份</b></div>"
        + '<div><span>已复制到远端</span><b>' + (rp.replicated || 0) + "</b></div>"
        + '<div><span>仅本地未复制</span><b>' + (rp.not_replicated || 0) + "</b></div>"
        + "</div>"
        + '<div class="metric-hint">启用中的存储目标：' + tgtList
        + "；判定依据为备份记录的 storage_tier（含 minio/s3/tape 视为已复制）。</div>"
        + (failRows ? '<h6 class="mb-2 text-danger">存储目标最近错误</h6>'
          + '<table class="stx-table stx-table--compact metric-table"><thead><tr><th>目标</th><th>类型</th><th>最近错误</th></tr></thead><tbody>'
          + failRows + "</tbody></table>" : "")
        + '<h6 class="mb-2">未复制到二级存储的备份（最新 10 条）</h6>'
        + '<table class="stx-table stx-table--compact metric-table mb-0"><thead><tr><th>任务</th><th>备份时间</th><th>大小</th><th>存储层级</th></tr></thead><tbody>'
        + (rows || '<tr><td colspan="4" class="text-muted text-center py-3">无未复制记录</td></tr>')
        + "</tbody></table>";
    }
    if (metric === "wow") {
      const wow = d.wow || {}, c = wow.current || {}, p = wow.previous || {};
      const cmp = function (label, w) {
        return "<tr><td>" + esc(label) + "</td><td class=\"col-time\">"
          + esc(w.rate_pct == null ? "-" : w.rate_pct + "%") + "</td><td>" + (w.ok || 0)
          + '</td><td class="text-danger">' + (w.bad || 0) + "</td><td>" + (w.total || 0) + "</td></tr>";
      };
      const delta = wow.delta_pp;
      const dcol = delta == null ? "#334155" : (delta > 0 ? "#047857" : (delta < 0 ? "#b91c1c" : "#334155"));
      return '<div class="metric-kv">'
        + '<div><span>本周成功率</span><b>' + (c.rate_pct == null ? "-" : c.rate_pct + "%") + "</b></div>"
        + '<div><span>上周成功率</span><b>' + (p.rate_pct == null ? "-" : p.rate_pct + "%") + "</b></div>"
        + '<div><span>环比变化</span><b style="color:' + dcol + '">'
        + (delta == null ? "-" : ((delta >= 0 ? "+" : "") + delta + "pp")) + "</b></div>"
        + '<div><span>本周窗口</span><b>' + esc(wow.current_label || "-") + "</b></div>"
        + "</div>"
        + '<table class="stx-table stx-table--compact metric-table mb-0"><thead><tr><th>窗口</th><th>成功率</th><th>成功</th><th>失败</th><th>总记录</th></tr></thead><tbody>'
        + cmp("本周（" + (wow.current_label || "") + "）", c)
        + cmp("上周（" + (wow.previous_label || "") + "）", p)
        + "</tbody></table>";
    }
    if (metric === "objects") {
      const ob = d.objects || {}, dbL = ob.db || {}, inL = ob.instance || {};
      const instRows = (inL.items || []).map(function (it) {
        return '<tr><td><code>' + esc(it.host || "-") + "</code></td><td>" + (it.tasks || 0)
          + "</td><td>" + (it.databases || 0) + "</td></tr>";
      }).join("");
      const dbRows = (dbL.items || []).map(function (it) {
        return '<tr><td><code>' + esc(it.host || "-") + "</code></td><td>" + esc(it.db_name || "-")
          + "</td><td>" + (it.tasks || 0) + "</td></tr>";
      }).join("");
      return '<div class="metric-kv">'
        + '<div><span>实例覆盖率</span><b>' + (inL.rate_pct == null ? "-" : inL.rate_pct + "%")
        + "（" + (inL.covered || 0) + "/" + (inL.total || 0) + "）</b></div>"
        + '<div><span>库覆盖率</span><b>' + (dbL.rate_pct == null ? "-" : dbL.rate_pct + "%")
        + "（" + (dbL.covered || 0) + "/" + (dbL.total || 0) + "）</b></div>"
        + '<div><span>未保护实例</span><b>' + (inL.uncovered || 0) + "</b></div>"
        + '<div><span>未保护库</span><b>' + (dbL.uncovered || 0) + "</b></div>"
        + "</div>"
        + '<div class="metric-hint">按（主机, 库名）归并为库级对象、按主机归并为实例对象——同一库多任务只算一个对象，避免重复计数虚高覆盖率。</div>'
        + '<h6 class="mb-2">未保护实例</h6>'
        + '<table class="stx-table stx-table--compact metric-table"><thead><tr><th>主机</th><th>任务数</th><th>库数</th></tr></thead><tbody>'
        + (instRows || '<tr><td colspan="3" class="text-muted text-center py-3">全部实例均有成功备份</td></tr>')
        + "</tbody></table>"
        + '<h6 class="mb-2">未保护库（最新 10 个）</h6>'
        + '<table class="stx-table stx-table--compact metric-table mb-0"><thead><tr><th>主机</th><th>库名</th><th>任务数</th></tr></thead><tbody>'
        + (dbRows || '<tr><td colspan="3" class="text-muted text-center py-3">全部库均有成功备份</td></tr>')
        + "</tbody></table>";
    }
    return '<div class="metric-hint">暂无明细</div>';
  }

  /** 安全写文本（容器可能在新旧模板间缺失）。 */
  function setTxt(id, val) {
    const el = $(id);
    if (el) el.textContent = val;
  }
  function setHtml(id, html) {
    const el = $(id);
    if (el) el.innerHTML = html;
  }

  // ------------------------- 任务管理 -------------------------
  // 切换备份类型：按天调度区始终显示，根据 full/incremental/mixed 显示对应子区
  function refreshScheduleByDayBox() {
    const type = $("t_backup_type")?.value || "full";
    const box = $("t_mixed_schedule_box");
    const fullCol = $("t_full_schedule_col");
    const incCol = $("t_incremental_schedule_col");
    const tip = $("t_schedule_tip");
    if (box) {
      box.style.display = "";
      box.classList.remove("d-none");
    }
    if (fullCol) fullCol.classList.toggle("d-none", type === "incremental");
    if (incCol) incCol.classList.toggle("d-none", type === "full");
    if (tip) {
      if (type === "mixed") {
        tip.textContent = "组合备份：分别设置「全量」与「增量」的运行星期与时间。不勾选任何星期 = 该子任务不自动调度（可手动触发）。";
      } else if (type === "full") {
        tip.textContent = "全量备份：勾选运行星期并设置时间。不勾选任何星期 = 不自动调度（可手动触发）。";
      } else {
        tip.textContent = "增量备份：勾选运行星期并设置时间。不勾选任何星期 = 不自动调度（可手动触发）。";
      }
    }
  }

  function bindTaskFormEvents() {
    // 切换数据库类型时自动填默认端口
    const dbTypeEl = $("t_db_type");
    if (dbTypeEl) {
      dbTypeEl.onchange = () => {
        const p = META.default_ports[dbTypeEl.value];
        if (p) $("t_port").value = p;
      };
    }
    // 切换备份类型：按天调度区显隐由顶层 refreshScheduleByDayBox 处理
    const backupTypeEl = $("t_backup_type");
    if (backupTypeEl) {
      backupTypeEl.onchange = () => {
        refreshScheduleByDayBox();
        refreshDbPickerVisibility();
      };
      refreshScheduleByDayBox();
    }
  }

  // ---------- 组合调度：按天勾选 + 时间 ⇄ cron/days ----------
  // 【组合任务无法编辑的根因（已修）】页面实际元素 ID 是 t_incremental_days /
  // t_incremental_time，而旧代码按前缀拼成了 t_inc_days / t_inc_time；缺失元素时
  // BKP.$ 返回的是"万能代理对象"（真值），旧代码的 if (box) 判定为真，随后的
  // querySelectorAll(...).forEach 拿到 undefined 抛 TypeError，直接打断
  // openTaskModal → 编辑弹窗打不开且无任何提示（表现为"点了没反应"）。
  // 修复三层：①用真实 DOM 的 getElementById 做候选 ID 解析（不碰代理对象）；
  // ②对查询结果做类型保护；③打开弹窗的入口加 try/catch + toast。
  // 候选 ID：前缀 t_inc / f_inc 同时容错了 xxx_inc_days 与 xxx_incremental_days 两种写法。
  function _mixedIds(prefix, suffix) {
    const alt = String(prefix || "").replace(/_inc$/, "_incremental");
    return [prefix + "_" + suffix, alt + "_" + suffix];
  }

  /** 按候选 ID 取真实元素（缺失返回 null，绝不使用 BKP.$ 的代理对象）。 */
  function _firstRealEl(ids) {
    for (let i = 0; i < (ids || []).length; i++) {
      try {
        const el = document.getElementById(String(ids[i]).replace(/^#/, ""));
        if (el) return el;
      } catch (_) { /* 忽略，继续下一个候选 */ }
    }
    return null;
  }

  /** 取容器内所有 checkbox（永远返回真数组）。 */
  function _checkboxesOf(el) {
    try {
      const nodes = el && el.querySelectorAll
        ? el.querySelectorAll('input[type="checkbox"]') : null;
      return (nodes && typeof nodes.length === "number")
        ? Array.prototype.slice.call(nodes) : [];
    } catch (_) {
      return [];
    }
  }

  function _collectDays(prefix) {
    // prefix: "t_full" / "t_inc" / "f_full" / "f_inc"，返回数字数组（0=周一 ... 6=周日）
    const box = _firstRealEl(_mixedIds(prefix, "days"));
    const out = [];
    _checkboxesOf(box).forEach((n) => {
      if (!n || !n.checked) return;
      const v = Number(n.value);
      if (!Number.isNaN(v)) out.push(v);
    });
    return out.sort((a, b) => a - b);
  }

  /** cron 第 5 段（星期）→ 平台天序（0=周一）。用于无 days 列的存量任务回填。 */
  function _daysFromCron(expr) {
    const parts = String(expr || "").trim().split(/\s+/);
    if (parts.length < 5) return [];
    const dow = parts[4];
    if (!dow || dow === "*") return [0, 1, 2, 3, 4, 5, 6];
    const nums = [];
    dow.split(",").forEach((seg) => {
      const m = /^(\d)(?:-(\d))?$/.exec(String(seg).trim());
      if (!m) return;
      const a = Number(m[1]), b = m[2] ? Number(m[2]) : a;
      for (let i = a; i <= b && i <= 6; i++) nums.push(i);
    });
    // cron: 0=周日 1=周一 ... 6=周六 → 平台: 0=周一 ... 6=周日
    return Array.from(new Set(nums.map((d) => (d + 6) % 7))).sort((a, b) => a - b);
  }

  function _buildMixedSub(prefix) {
    // 从「星期勾选 + 时间」生成子调度：type=cron, cron_expr="分 时 * * *", days="0,1,..."
    const days = _collectDays(prefix);
    const timeEl = _firstRealEl(_mixedIds(prefix, "time"));
    const time = (timeEl && timeEl.value) || "02:00";
    const [hh, mm] = time.split(":").map((x) => x.padStart(2, "0"));
    if (!days.length) {
      return { type: "none", cron_expr: "", interval_minutes: null, days: "" };
    }
    return {
      type: "cron",
      cron_expr: `${mm} ${hh} * * *`,
      interval_minutes: null,
      days: days.join(","),
    };
  }

  function _fillMixedSub(prefix, task) {
    // 回填：把 full_schedule_days / incremental_schedule_days 还原为星期勾选 + 时间
    const isFull = String(prefix || "").indexOf("full") >= 0;
    const daysKey = isFull ? "full_schedule_days" : "incremental_schedule_days";
    const exprKey = isFull ? "full_schedule_expr" : "incremental_schedule_expr";
    let daysStr = String((task && task[daysKey]) || "").trim();
    const expr = String((task && task[exprKey]) || "").trim();
    // 存量任务可能只有 cron_expr 而没有 days 列（如 CSV 导入 / 旧版本创建）：
    // 从 cron 的星期段反推勾选，避免编辑后子调度被静默改成"手动"。
    if (!daysStr && expr) daysStr = _daysFromCron(expr).join(",");
    const days = daysStr ? daysStr.split(",").map((s) => s.trim()).filter(Boolean) : [];
    const box = _firstRealEl(_mixedIds(prefix, "days"));
    _checkboxesOf(box).forEach((c) => { c.checked = days.includes(String(c.value)); });
    // 从 cron_expr "分 时 * * *" 解析时间（5 段 cron）
    const timeEl = _firstRealEl(_mixedIds(prefix, "time"));
    if (!timeEl) return;
    const parts = expr.split(/\s+/);
    if (parts.length >= 2 && /^\d+$/.test(parts[0]) && /^\d+$/.test(parts[1])) {
      timeEl.value = `${parts[1].padStart(2, "0")}:${parts[0].padStart(2, "0")}`;
    } else {
      timeEl.value = "02:00";
    }
  }

  function openTaskModal(task) {
    // 防御式入口：任何元素缺失 / 数据结构异常都必须让用户"看得见"（toast），
    // 而不是静默无响应（组合任务无法编辑的根因就是这样被掩盖的）。
    try {
      _openTaskModalInner(task);
    } catch (e) {
      console.error("[openTaskModal]", e);
      toast("打开任务编辑框失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  }

  function _openTaskModalInner(task) {
    if ($("taskForm")) $("taskForm").reset();
    $("t_password").value = "";
    if (task) {
      $("taskModalTitle").textContent = "编辑任务";
      $("t_id").value = task.id;
      // 预填展示值 biz_label（存量任务 biz_system 为空时后端已回退为任务名），
      // 使存量任务在必填约束下仍可直接保存（设计 D2 / D-3 死锁解除）
      $("t_biz_system").value = task.biz_label || "";
      $("t_name").value = task.name || "";
      // 数据库类型下拉只列真数据库：若存量任务的类型不在选项里（如历史文件/
      // 群晖/对象存储任务），补一个选项再选中，避免 value 赋不上导致保存时类型丢失。
      if (task.db_type) {
        const _sel = $("t_db_type");
        if (_sel && !Array.prototype.some.call(_sel.options, (o) => o.value === task.db_type)) {
          const opt = document.createElement("option");
          opt.value = task.db_type;
          opt.textContent = task.db_display_name || task.db_type;
          _sel.appendChild(opt);
        }
        if (_sel) _sel.value = task.db_type;
      }
      $("t_host").value = task.host || "";
      $("t_port").value = task.port || "";
      $("t_username").value = task.username || "";
      $("t_db_name").value = task.db_name || "";
      $("t_backup_type").value = task.backup_type || "full";
      $("t_backup_mode").value = task.backup_mode || "logical";
      // 按天调度回填：单任务主 schedule 映射到对应子区；mixed 同时回填两套
      const bt = task.backup_type || "full";
      if (bt === "full") {
        const fake = Object.assign({}, task, { full_schedule_days: "", full_schedule_expr: task.cron_expr || "" });
        _fillMixedSub("t_full", fake);
      } else if (bt === "incremental") {
        const fake = Object.assign({}, task, { incremental_schedule_days: "", incremental_schedule_expr: task.cron_expr || "" });
        _fillMixedSub("t_inc", fake);
      } else {
        _fillMixedSub("t_full", task);
        _fillMixedSub("t_inc", task);
      }
      // 限速 / 压缩级别 / 保留天数 / 加密
      $("t_bandwidth_limit").value = task.bandwidth_limit ?? 0;
      $("t_compress_level").value = task.compress_level ?? 0;
      $("t_retention_days").value = task.retention_days ?? 30;
      $("t_encrypt_pwd").value = task.encrypt_pwd || "";
      $("t_extra_options").value = task.extra_options || "";
      $("t_enabled").checked = !!task.enabled;
      // 恢复 SSH 备份机选择
      try {
        const eo = JSON.parse(task.extra_options || "{}");
        if ($("t_ssh_host")) $("t_ssh_host").value = eo.ssh_host_id || "";
        if ($("t_encrypt_pool")) $("t_encrypt_pool").checked = !!eo.encrypt_pool;
        // 任务级 SSH 凭据回填（免纳管执行通道）
        fillSshCred(eo.ssh_cred, task);
        // 任务级工具路径回填（手动兜底）
        fillToolPath(task.extra_options, task);
        // 备份产物导出格式回填（extra_options.dump_format）
        if ($("t_dump_format")) $("t_dump_format").value = eo.dump_format || "";
        // 限速时段回填（extra_options.rate_limit_window）
        if ($("t_rate_start")) {
          const rw = eo.rate_limit_window || {};
          $("t_rate_start").value = rw.start || "";
          $("t_rate_end").value = rw.end || "";
        }
        // 自定义脚本回填
        if ($("t_custom_script")) $("t_custom_script").value = eo.custom_script || "";
        if ($("t_custom_restore")) $("t_custom_restore").value = eo.custom_restore_script || "";
        if ($("t_custom_artifact_dir")) $("t_custom_artifact_dir").value = eo.custom_artifact_dir || "";
        if ($("t_custom_timeout")) $("t_custom_timeout").value = eo.custom_timeout || "";
        // 自定义备份范围（全库/单表/全实例）与表名
        if ($("t_custom_scope")) $("t_custom_scope").value = eo.custom_scope || "full_database";
        if ($("t_custom_tables")) $("t_custom_tables").value = eo.custom_tables || "";
        if (window.toggleCustomTables) window.toggleCustomTables();
        // 任务级环境变量回填（支持 dict 或字符串两种存储形态）
        if ($("t_env_vars")) {
          const ev = eo.env_vars;
          if (ev && typeof ev === "object") {
            $("t_env_vars").value = Object.entries(ev).map(([k, v]) => `${k}=${v}`).join("\n");
          } else {
            $("t_env_vars").value = ev || "";
          }
        }
        // LAN-Free（SAN 直连磁带）字段回填
        if ($("t_backup_transport")) {
          $("t_backup_transport").value = task.backup_transport || eo.transport || "auto";
        }
        // 连接方式 = Agent：回填所选 Agent 主机（列表加载完成后回填，避免被重建的
        // option 列表清掉已选值）
        if ($("t_agent_host")) {
          const savedAgentId = eo.agent_host_id;
          loadAgentOptions().then(function () {
            if (savedAgentId) $("t_agent_host").value = String(savedAgentId);
            applyAgentHost();
          });
        }
        if ($("t_san_block_kb")) $("t_san_block_kb").value = eo.san_block_kb || 256;
        if ($("t_san_verify")) {
          $("t_san_verify").checked = eo.san_verify === undefined ? true : !!eo.san_verify;
        }
        toggleCustomBox();
      } catch (e) {
        if ($("t_ssh_host")) $("t_ssh_host").value = "";
        if ($("t_encrypt_pool")) $("t_encrypt_pool").checked = false;
      }
    } else {
      $("taskModalTitle").textContent = "新建备份任务";
      $("t_id").value = "";
      $("t_backup_mode").value = "logical";
      const p = META.default_ports[$("t_db_type").value];
      if (p) $("t_port").value = p;
      if ($("t_encrypt_pool")) $("t_encrypt_pool").checked = false;
      // 重置自定义脚本字段
      if ($("t_custom_script")) $("t_custom_script").value = "";
      if ($("t_custom_restore")) $("t_custom_restore").value = "";
      if ($("t_custom_artifact_dir")) $("t_custom_artifact_dir").value = "";
      if ($("t_custom_timeout")) $("t_custom_timeout").value = "";
      if ($("t_custom_scope")) $("t_custom_scope").value = "full_database";
      if ($("t_custom_tables")) $("t_custom_tables").value = "";
      if (window.toggleCustomTables) window.toggleCustomTables();
      if ($("t_env_vars")) $("t_env_vars").value = "";
      resetSshCred();
    }
    toggleCustomBox();
    // 连接方式联动（Agent 代理 / 直连）——编辑回填与新建都要按当前选择生效
    toggleAgentFields();
    // 数据库选择器（schema/table 多选）：mysql/mariadb/postgresql/kingbase/oracle/dameng 显示
    // 注：oracle/dameng 引擎 list_databases() 返回空（需用户手工指定 schema），
    //     故展示选择器但拉取结果为空属预期，不影响 CDC 守护配置。
    refreshDbPickerVisibility();
    // 不支持物理备份的类型（如 Neo4j）自动禁用「物理备份」下拉项
    refreshBackupModeOptions();
    // 容器化负载（docker/k8s）切换字段语义与提示（编辑回填时也要生效）
    refreshContainerFields();
    // 若是编辑任务，加载 schemas/tables 复选
    if (task && task.id && ["mysql", "mariadb", "postgresql", "kingbase", "oracle", "dameng"].includes(task.db_type)) {
      loadPickerFromExtra(task.extra_options);
    } else {
      resetPicker();
    }
    // 切回第一个 tab（Bootstrap 5 标准用法）
    try {
      const tabsEl = $("taskTabs");
      if (tabsEl) {
        const firstTab = tabsEl.querySelector('a[data-bs-toggle="tab"]');
        if (firstTab && window.bootstrap && bootstrap.Tab) {
          bootstrap.Tab.getOrCreateInstance(firstTab).show();
        }
      }
    } catch (e) { /* ignore */ }
    // 根据备份类型切换按天调度区显示
    refreshScheduleByDayBox();
    // 防御：确保向导入口可用（自愈；taskModal 已整页化，不再使用 bootstrap Modal）
    if (!taskModal) {
      taskModal = { show: openTaskWizardPage, hide: closeTaskWizardPage };
    }
    taskWizShow(1); // 向导复位到第一步（对标英方：每次打开都从基本参数开始）
    if (taskModal) taskModal.show();
    else console.error("[openTaskModal] taskModal 实例缺失，无法打开向导");
  }

  // 数据库选择器（schema/table 多选）：mysql/mariadb/postgresql/kingbase/oracle/dameng 显示
  // 与 STREAMABLE_ENGINES 保持一致（T06 信创库 CDC 补齐）。
  function refreshDbPickerVisibility() {
    const t = $("t_db_type")?.value;
    const visible = ["mysql", "mariadb", "postgresql", "kingbase", "oracle", "dameng"].includes(t);
    const div = $("t_db_picker");
    if (div) div.style.display = visible ? "" : "none";
  }

  /** 容器化负载（docker/k8s）：字段语义换成「宿主机/管理节点 + 容器名/命名空间」。 */
  function refreshContainerFields() {
    const t = $("t_db_type")?.value;
    const isC = CONTAINER_TYPES.includes(t);
    const lb = $("t_db_name_label");
    const nm = $("t_db_name");
    if (lb) {
      lb.textContent = (t === "docker" ? T("容器名（逗号分隔多个）")
        : t === "k8s" ? T("命名空间（逗号分隔多个）") : "数据库 / 实例名");
    }
    if (nm) {
      nm.placeholder = (t === "docker"
        ? T("容器名，逗号分隔多个；留空 = 该宿主机上全部运行中的容器")
        : t === "k8s"
          ? T("命名空间，逗号分隔多个（如 default,prod）")
          : "留空 = 全实例备份（备份实例内全部业务库；无业务库时自动含系统库）");
    }
    const hint = $("t_container_hint");
    if (hint) hint.style.display = isC ? "" : "none";
  }
  window.refreshContainerFields = refreshContainerFields;

  // 仅支持逻辑备份的类型（无数据文件级物理通道）。
  // 与后端 core/engines/__init__.py 的 _ENGINE_META_OVERRIDE.backup_modes 保持一致。
  // docker/k8s：容器化负载整体打包（镜像+运行配置+卷/对象），没有「物理/逻辑」之分，
  // 后端 create_task 会把 backup_mode 归一成 db_type 本身。
  // san（LAN-Free）同样没有物理/逻辑之分：数据直接写磁带，后端 backup_mode 归一
  const LOGICAL_ONLY_TYPES = ["neo4j", "docker", "k8s", "san"];
  // 容器化负载：字段语义与数据库完全不同（宿主机/管理节点 + 容器名/命名空间）
  const CONTAINER_TYPES = ["docker", "k8s"];

  /** 切换数据库类型时预填默认端口（仅新建任务，编辑态不动用户已保存的端口）。 */
  function fillDefaultPort() {
    const t = $("t_db_type")?.value;
    if (!t) return;
    if ($("t_id") && $("t_id").value) return;
    const p = META.default_ports && META.default_ports[t];
    if (p && $("t_port")) $("t_port").value = p;
  }

  /** openGauss/磐维：物理备份工具（gs_probackup）选项区可见性。 */
  function refreshProbackupVisibility() {
    const t = $("t_db_type")?.value;
    const row = $("t_probackup_row");
    if (row) row.style.display = (t === "opengauss" || t === "panwei") ? "" : "none";
  }

  /** 逻辑-only 类型（Neo4j）禁用「物理备份」，避免选中不支持的备份方式。 */
  function refreshBackupModeOptions() {
    const sel = $("t_backup_mode");
    if (!sel) return;
    const t = $("t_db_type")?.value;
    refreshProbackupVisibility();
    const phys = Array.prototype.find.call(sel.options, (o) => o.value === "physical");
    if (!phys) return;
    phys.disabled = LOGICAL_ONLY_TYPES.includes(t);
    if (phys.disabled && sel.value === "physical") {
      sel.value = "logical";
      if (typeof toast === "function") toast("该数据库类型不支持物理备份，已切换为逻辑备份");
    }
    // SQL Server 双通道文案：物理=SSH+sqlcmd（BACKUP DATABASE，完整对象/
    // 差异/日志）；逻辑=JDBC 拉取（免安装免 SSH，表结构+数据）
    // 先还原通用文案，避免上次选中 sqlserver/容器 后的定制文案残留
    const loOpt = Array.prototype.find.call(sel.options, (o) => o.value === "logical");
    if (loOpt) loOpt.textContent = "逻辑备份 (推荐)";
    if (phys) phys.textContent = "物理备份";
    if (t === "sqlserver") {
      if (loOpt) loOpt.textContent = "逻辑备份（JDBC · 免 SSH）";
      if (phys) phys.textContent = "物理备份（SSH · 完整对象/差异/日志）";
    }
    // 容器化负载：整体打包语义，没有物理/逻辑之分（后端 backup_mode 归一为 db_type）
    if (CONTAINER_TYPES.includes(t)) {
      if (loOpt) {
        loOpt.textContent = (t === "docker"
          ? T("容器整包（镜像 + 运行配置 + 命名卷）")
          : T("命名空间整包（资源对象 + PVC 数据）"));
      }
      if (phys) phys.textContent = T("物理备份（容器化负载不适用）");
      if (sel.value === "physical" || sel.value === "hot_copy") sel.value = "logical";
    }
    // LAN-Free（SAN 直连磁带）：数据直写磁带，没有逻辑/物理之分
    if (t === "san") {
      if (loOpt) loOpt.textContent = T("LAN-Free 直写磁带（全量）");
      if (phys) phys.textContent = T("物理备份（LAN-Free 不适用）");
      if (sel.value !== "logical") sel.value = "logical";
    }
    // hot_copy 仅 Oracle 支持非归档应急热备
    const hc = Array.prototype.find.call(sel.options, (o) => o.value === "hot_copy");
    if (hc) {
      hc.disabled = t !== "oracle";
      if (hc.disabled && sel.value === "hot_copy") {
        sel.value = "logical";
        if (typeof toast === "function") toast("在线热备仅支持 Oracle，已切换为逻辑备份");
      }
    }
    if (typeof toggleCustomBox === "function") toggleCustomBox();
  }
  window.refreshBackupModeOptions = refreshBackupModeOptions;

  // 重置 picker
  function resetPicker() {
    if ($("t_pick_list")) $("t_pick_list").innerHTML = "";
    if ($("t_pick_count")) $("t_pick_count").textContent = "0";
    if ($("t_pick_mode")) $("t_pick_mode").value = "single";
    if ($("t_schema_only")) $("t_schema_only").checked = false;
    if ($("t_data_only")) $("t_data_only").checked = false;
    if ($("t_include_sys")) $("t_include_sys").checked = false;
    if ($("t_db_picker_status")) $("t_db_picker_status").textContent = "点击「拉取库列表」按当前表单连接数据库";
  }

  // 从 extra_options JSON 加载 picker 状态
  function loadPickerFromExtra(extraStr) {
    resetPicker();
    if (!extraStr) return;
    let eo = {};
    try { eo = typeof extraStr === "string" ? JSON.parse(extraStr) : extraStr; } catch (e) { return; }
    if (eo.schemas && Array.isArray(eo.schemas) && eo.schemas.length) {
      $("t_pick_mode").value = "schemas";
    } else if (eo.tables && Array.isArray(eo.tables) && eo.tables.length) {
      $("t_pick_mode").value = "tables";
    } else if (eo.use_all_db || eo.all_databases) {
      $("t_pick_mode").value = "all";
    } else {
      $("t_pick_mode").value = "single";
    }
    $("t_schema_only").checked = !!eo.schema_only;
    $("t_data_only").checked = !!eo.data_only;
    if ($("t_include_sys")) $("t_include_sys").checked = !!eo.include_system_dbs;
    // openGauss/磐维：gs_probackup 物理备份工具回填
    if ($("t_physical_tool")) $("t_physical_tool").value = eo.physical_tool || "";
    if ($("t_probackup_dir")) $("t_probackup_dir").value = eo.probackup_dir || "";
    if ($("t_probackup_pgdata")) $("t_probackup_pgdata").value = eo.probackup_pgdata || "";
  }

  // 拉取数据库列表（按当前表单参数探测，新建任务无需先保存）
  async function fetchDatabases() {
    const btn = $("t_db_picker_btn");
    const status = $("t_db_picker_status");
    const body = {
      db_type: ($("t_db_type") || {}).value || "",
      // 备份通道（与库型正交）：auto / lanfree / lan
      backup_transport: ($("t_backup_transport") || {}).value || "auto",
      host: ($("t_host") || {}).value || "",
      port: ($("t_port") || {}).value || "",
      username: ($("t_username") || {}).value || "",
      password: ($("t_password") || {}).value || "",
      db_name: ($("t_db_name") || {}).value || "",
    };
    const taskId = ($("t_id") || {}).value || "";
    if (taskId) body.task_id = taskId; // 编辑态密码留空时由后端沿用已存凭据
    if (!body.db_type || !body.host) {
      status.textContent = "请先在第 1 步填写数据库类型和主机地址";
      status.className = "stx-input stx-input--sm text-warning";
      return;
    }
    btn.disabled = true;
    status.textContent = "连接中...";
    status.className = "stx-input stx-input--sm text-info";
    try {
      const r = await api("POST", "/api/tasks/list-databases", body);
      const list = r.databases || [];
      const sel = $("t_pick_list");
      sel.innerHTML = list.map(d => `<option value="${esc(d)}">${esc(d)}</option>`).join("");
      const viaJdbc = !!r.via_jdbc;
      const isSchema = r.type === "schemas";
      status.textContent = list.length
        ? (isSchema
          ? `拉取到 ${list.length} 个 schema（已过滤系统 schema${viaJdbc ? "，经 JDBC 兜底连接" : ""}）`
          : `拉取到 ${list.length} 个数据库（已过滤系统库${viaJdbc ? "，经 JDBC 兜底连接" : ""}）`)
        : "未获取到库列表：请核对连接参数，或在「数据库/实例名」中手工填写";
      status.className = "stx-input stx-input--sm" + (list.length ? "text-success" : "text-warning");
      // 若有 eo.schemas/tables，恢复选中
      try {
        const eo = JSON.parse($("t_extra_options").value || "{}");
        const want = new Set((eo.schemas || eo.tables || []));
        if (want.size) {
          Array.from(sel.options).forEach(o => { if (want.has(o.value)) o.selected = true; });
          updatePickCount();
        }
      } catch (e) { /* ignore */ }
    } catch (e) {
      status.textContent = "拉取失败: " + (e.message || e);
      status.className = "stx-input stx-input--sm text-danger";
    } finally {
      btn.disabled = false;
    }
  }

  // JDBC 连接测试（不依赖 SSH/客户端，通过 JDBC 驱动直连）
  async function jdbcTestConnection() {
    const btn = $("t_jdbc_test_btn");
    const box = $("t_jdbc_test_result");
    const msg = $("t_jdbc_test_msg");
    if (!btn || !box || !msg) return;
    const body = {
      db_type: ($("t_db_type") || {}).value || "",
      host: ($("t_host") || {}).value || "",
      port: ($("t_port") || {}).value || "",
      username: ($("t_username") || {}).value || "",
      password: ($("t_password") || {}).value || "",
      db_name: ($("t_db_name") || {}).value || "",
    };
    box.classList.remove("d-none");
    msg.title = "";
    if (!body.db_type || !body.host) {
      msg.className = "stx-alert stx-alert--warning small py-2 mb-0 conn-msg";
      msg.innerHTML = '<i class="bi bi-exclamation-triangle"></i> <span>请先填写数据库类型、主机地址（端口）后再测试。</span>';
      return;
    }
    btn.disabled = true;
    msg.className = "stx-alert stx-alert--info small py-2 mb-0 conn-msg";
    msg.innerHTML = '<i class="bi bi-plug"></i> <span>JDBC 连接测试中...</span>';
    try {
      const r = await api("POST", "/api/jdbc/test-connection", body);
      const ok = !!r.success;
      msg.className = `alert ${ok ? "alert-success" : "alert-danger"} small py-2 mb-0 conn-msg`;
      const icon = ok ? "bi-check-circle" : "bi-x-circle";
      const ms = r.info && r.info.latency_ms != null ? `（${r.info.latency_ms} ms）` : "";
      msg.title = (r.message || "") + ms;
      msg.innerHTML = `<i class="bi ${icon}"></i> <span>${esc(r.message || "")}${ms}</span>`;
    } catch (e) {
      const jm = String(e.message || e);
      msg.className = "stx-alert stx-alert--danger small py-2 mb-0 conn-msg";
      msg.title = "JDBC 测试请求失败: " + jm;
      msg.innerHTML = `<i class="bi bi-x-circle"></i> <span>JDBC 测试请求失败: ${esc(jm)}</span>`;
    } finally {
      btn.disabled = false;
    }
  }

  // 通用测试连接（任务表单，全数据库类型：原生驱动探测优先，JDBC 兜底）
  async function testTaskConnection() {
    const btn = $("t_test_conn_btn");
    const msg = $("t_test_conn_msg");
    if (!btn || !msg) return;
    const body = {
      db_type: ($("t_db_type") || {}).value || "",
      host: ($("t_host") || {}).value || "",
      port: ($("t_port") || {}).value || "",
      username: ($("t_username") || {}).value || "",
      password: ($("t_password") || {}).value || "",
      db_name: ($("t_db_name") || {}).value || "",
      task_id: ($("t_id") || {}).value || "",
    };
    msg.style.display = "";
    msg.title = "";
    if (!body.db_type || !body.host) {
      msg.className = "stx-hint conn-msg text-warning";
      msg.innerHTML = '<i class="bi bi-exclamation-triangle"></i> 请先选择数据库类型并填写主机地址后再测试。';
      return;
    }
    btn.disabled = true;
    msg.className = "stx-hint conn-msg text-info";
    msg.innerHTML = '<i class="bi bi-plug"></i> 正在连接 ' + esc(body.host) + ":" + esc(String(body.port || "")) + " ...";
    try {
      const r = await api("POST", "/api/tasks/test-connection", body);
      const ok = !!r.ok;
      const text = r.message || r.detail || (ok ? "连接成功" : "连接失败");
      msg.className = "stx-hint conn-msg " + (ok ? "text-success" : "text-danger");
      const icon = ok ? "bi-check-circle-fill" : "bi-x-circle-fill";
      msg.title = text;                     /* 悬浮可看完整原文（含换行） */
      msg.innerHTML = '<i class="bi ' + icon + '"></i> ' + esc(text);
    } catch (e) {
      const em = String(e.message || e);
      msg.className = "stx-hint conn-msg text-danger";
      msg.title = "测试请求失败: " + em;
      msg.innerHTML = '<i class="bi bi-x-circle-fill"></i> 测试请求失败: ' + esc(em);
    } finally {
      btn.disabled = false;
    }
  }

  // 更新已选数
  function updatePickCount() {
    const sel = $("t_pick_list");
    const cnt = sel ? Array.from(sel.selectedOptions).length : 0;
    if ($("t_pick_count")) $("t_pick_count").textContent = cnt;
  }

  // 把 picker 状态写回 extra_options JSON
  function syncExtraFromPicker() {
    if (!$("t_pick_list") || !$("t_pick_list").options.length) return; // 没拉取过库就不动
    const sel = $("t_pick_list");
    const selected = Array.from(sel.selectedOptions).map(o => o.value);
    const mode = $("t_pick_mode")?.value || "single";
    // 解析现有 JSON
    let eo = {};
    try { eo = JSON.parse($("t_extra_options").value || "{}"); } catch (e) { eo = {}; }
    // 清掉旧字段
    delete eo.schemas; delete eo.tables; delete eo.use_all_db; delete eo.all_databases;
    if ($("t_schema_only").checked) eo.schema_only = true; else delete eo.schema_only;
    if ($("t_data_only").checked) eo.data_only = true; else delete eo.data_only;
    if ($("t_include_sys") && $("t_include_sys").checked) eo.include_system_dbs = true;
    else delete eo.include_system_dbs;
    // openGauss/磐维：gs_probackup 物理备份工具（空值清理，保持 JSON 干净）
    const pt = $("t_physical_tool");
    if (pt && pt.value) eo.physical_tool = pt.value; else delete eo.physical_tool;
    const pdir = $("t_probackup_dir");
    if (pdir && pdir.value.trim()) eo.probackup_dir = pdir.value.trim(); else delete eo.probackup_dir;
    const ppd = $("t_probackup_pgdata");
    if (ppd && ppd.value.trim()) eo.probackup_pgdata = ppd.value.trim(); else delete eo.probackup_pgdata;
    if (mode === "schemas" && selected.length) eo.schemas = selected;
    else if (mode === "tables" && selected.length) eo.tables = selected;
    else if (mode === "all") eo.use_all_db = true;
    $("t_extra_options").value = JSON.stringify(eo, null, 2);
  }

  // 绑定 picker 按钮（db_picker 模块的事件）
  function bindDbPickerEvents() {
    const btn = $("t_db_picker_btn");
    if (btn && !btn._bound) {
      btn._bound = true;
      btn.onclick = fetchDatabases;
    }
    const jdbcBtn = $("t_jdbc_test_btn");
    if (jdbcBtn && !jdbcBtn._bound) {
      jdbcBtn._bound = true;
      jdbcBtn.onclick = jdbcTestConnection;
    }
    const tcBtn = $("t_test_conn_btn");
    if (tcBtn && !tcBtn._bound) {
      tcBtn._bound = true;
      tcBtn.onclick = testTaskConnection;
    }
    const allBtn = $("t_pick_all");
    if (allBtn && !allBtn._bound) {
      allBtn._bound = true;
      allBtn.onclick = () => {
        const sel = $("t_pick_list");
        if (sel) Array.from(sel.options).forEach(o => o.selected = true);
        updatePickCount();
        syncExtraFromPicker();
      };
    }
    const noneBtn = $("t_pick_none");
    if (noneBtn && !noneBtn._bound) {
      noneBtn._bound = true;
      noneBtn.onclick = () => {
        const sel = $("t_pick_list");
        if (sel) Array.from(sel.options).forEach(o => o.selected = false);
        updatePickCount();
        syncExtraFromPicker();
      };
    }
    const listSel = $("t_pick_list");
    if (listSel && !listSel._bound) {
      listSel._bound = true;
      listSel.onchange = () => { updatePickCount(); syncExtraFromPicker(); };
    }
    const modeSel = $("t_pick_mode");
    if (modeSel && !modeSel._bound) {
      modeSel._bound = true;
      modeSel.onchange = () => syncExtraFromPicker();
    }
    const so = $("t_schema_only");
    if (so && !so._bound) { so._bound = true; so.onchange = () => syncExtraFromPicker(); }
    const dox = $("t_data_only");
    if (dox && !dox._bound) { dox._bound = true; dox.onchange = () => syncExtraFromPicker(); }
    const dbTypeEl = $("t_db_type");
    if (dbTypeEl && !dbTypeEl._pickerBound) {
      dbTypeEl._pickerBound = true;
      const orig = dbTypeEl.onchange;
      dbTypeEl.addEventListener("change", () => refreshDbPickerVisibility());
      // 数据库类型变化 → 重新渲染「备份文件格式」候选（各库支持的格式不同）
      dbTypeEl.addEventListener("change", () => refreshDumpFormatOptions());
      // 数据库类型变化 → 预填默认端口（Neo4j 7687 等）+ 刷新备份方式可选项
      dbTypeEl.addEventListener("change", () => {
        fillDefaultPort();
        refreshBackupModeOptions();
        refreshContainerFields();
      });
      // 备份方式（逻辑/物理/自定义）变化同样影响格式可选性
      const bmEl = $("t_backup_mode");
      if (bmEl && !bmEl._fmtBound) {
        bmEl._fmtBound = true;
        bmEl.addEventListener("change", () => refreshDumpFormatOptions());
      }
      const dfEl = $("t_dump_format");
      if (dfEl && !dfEl._fmtBound) {
        dfEl._fmtBound = true;
        dfEl.addEventListener("change", () => updateDumpFormatTip());
      }
    }
  }

  // ===================================================================
  // 备份产物导出格式（extra_options.dump_format）
  // 与后端 core/dump_format.py 的 DUMP_FORMATS 一一对应，改动请两边同步
  // ===================================================================
  const DUMP_FORMATS = {
    mysql: [
      { v: "sql", label: "SQL 文本（.sql，默认）",
        note: "mysqldump 标准输出：建表 + INSERT，可直接用 mysql 客户端回放，兼容性最好。" },
      { v: "xml", label: "XML（.xml，仅导出/交换）",
        note: "mysqldump --xml：用于数据交换、人工审阅；MySQL 客户端无法回放，平台不提供自动恢复。" },
    ],
    mariadb: [
      { v: "sql", label: "SQL 文本（.sql，默认）",
        note: "mariadb-dump 标准输出，可直接用 mysql 客户端回放。" },
      { v: "xml", label: "XML（.xml，仅导出/交换）",
        note: "XML 形态导出，用于交换/审阅；平台不提供自动恢复。" },
    ],
    postgresql: [
      { v: "auto", label: "跟随压缩设置（默认）",
        note: "开压缩 → -Fc 自定义格式 .dump（体积小、可选择性恢复）；未开压缩 → -Fp 纯文本 .sql。" },
      { v: "custom", label: "自定义格式 -Fc（.dump）",
        note: "二进制归档，自带压缩，体积最小；支持 pg_restore 按表选择性恢复与并行回放，推荐生产使用。" },
      { v: "plain", label: "纯文本 SQL -Fp（.sql）",
        note: "可读 SQL 脚本，可人工审阅/改造，用 psql 回放；体积较大、不支持选择性恢复。" },
      { v: "tar", label: "tar 归档 -Ft（.tar）",
        note: "tar 归档（每表一个成员），可用 pg_restore 选择性恢复；不支持压缩且单表有 8GB 限制。" },
      { v: "directory", label: "目录格式 -Fd（打包 .tar.gz）",
        note: "目录归档，天然支持并行导出与并行恢复，最适合超大库；平台打包 tar.gz 拉回，恢复自动解开。" },
    ],
    kingbase: [
      { v: "auto", label: "跟随压缩设置（默认）",
        note: "开压缩 → sys_dump -Fc（.dump）；未开压缩 → -Fp（.sql）。" },
      { v: "custom", label: "自定义格式 -Fc（.dump）",
        note: "自带压缩、体积最小，可用 sys_restore 选择性/并行恢复，推荐。" },
      { v: "plain", label: "纯文本 SQL -Fp（.sql）",
        note: "可读 SQL 脚本，用 ksql 回放；体积较大。" },
      { v: "tar", label: "tar 归档 -Ft（.tar）",
        note: "tar 归档，可用 sys_restore 选择性恢复。" },
      { v: "directory", label: "目录格式 -Fd（打包 .tar.gz）",
        note: "目录归档，支持并行；平台打包 tar.gz 拉回，恢复时解开后回放。" },
    ],
    mongodb: [
      { v: "archive", label: "单文件归档 --archive（.archive，默认）",
        note: "单文件归档流，便于落地存储与跨主机传输，恢复用 mongorestore --archive。" },
      { v: "gzip", label: "压缩归档 --archive --gzip（.archive.gz）",
        note: "mongodump 自带 gzip 压缩，体积最小；恢复需 mongorestore --gzip --archive。" },
      { v: "directory", label: "目录导出 --out（.tar.gz）",
        note: "每库每集合一个 BSON 文件，便于单集合恢复与人工检查；平台打包 tar.gz 保存。" },
    ],
    oracle: [
      { v: "dmp", label: "Data Pump 转储文件（.dmp，原生唯一）", native: true,
        note: "Oracle 逻辑备份走 expdp，产物固定为 .dmp，恢复用 impdp；如需别的形态请用物理备份或自定义脚本。" },
    ],
    dameng: [
      { v: "dmp", label: "dexp 转储文件（.dmp，原生唯一）", native: true,
        note: "达梦逻辑备份走 dexp，产物固定 .dmp，恢复用 dimp。" },
    ],
    sqlserver: [
      { v: "bak", label: "SQL Server 备份集（.bak/.diff/.trn）", native: true,
        note: "走 BACKUP DATABASE/LOG TO DISK，产物由备份类型决定：全量 .bak、差异 .diff、日志 .trn。" },
    ],
    redis: [
      { v: "rdb", label: "RDB 快照（.rdb，原生唯一）", native: true,
        note: "Redis 备份走 redis-cli --rdb（或复制线上 dump.rdb），产物固定为 RDB 快照。" },
    ],
    neo4j: [
      { v: "dump", label: "官方离线导出（.dump，社区版/企业版）",
        note: "neo4j-admin database dump：官方归档、体积最小，要求数据库离线。社区版只能停整个服务/容器释放数据目录锁（STOP DATABASE 为企业版专属）；Docker 部署时平台自动「docker stop → 临时容器 dump → docker start」。" },
      { v: "backup", label: "企业版在线备份（.backup.tar.gz，不停机/可增量）",
        note: "neo4j-admin database backup：不停库，支持永久增量（--type=DIFF）；社区版执行会失败，平台自动回退离线 dump。" },
      { v: "apoc_cypher", label: "APOC 在线导出 Cypher（.cypher，跨版本迁移）",
        note: "apoc.export.cypher.all：在线导出可回灌的 Cypher 脚本，需安装 APOC 插件并开启文件导出权限。" },
      { v: "apoc_json", label: "APOC 在线导出 JSON（.json）",
        note: "apoc.export.json.all：在线导出 JSON，便于外部系统对接与审计。" },
      { v: "apoc_csv", label: "APOC 在线导出 CSV（.csv.zip）",
        note: "apoc.export.csv.all：在线导出 CSV 压缩包，便于 Excel/数仓侧处理。" },
    ],
  };

  /** 按数据库类型 + 备份方式刷新「备份文件格式」下拉与说明。 */
  function refreshDumpFormatOptions() {
    const sel = $("t_dump_format");
    if (!sel) return;
    const tip = $("t_dump_format_tip");
    const dbType = ($("t_db_type") && $("t_db_type").value) || "";
    const mode = ($("t_backup_mode") && $("t_backup_mode").value) || "logical";
    const items = DUMP_FORMATS[dbType] || [];
    const prev = sel.value;

    // 物理备份/自定义脚本不走数据库导出工具，格式选择无意义
    if (mode !== "logical" || !items.length) {
      sel.innerHTML = '<option value="">（当前备份方式由数据库原生工具决定）</option>';
      sel.disabled = true;
      if (tip) {
        tip.innerHTML = mode === "physical"
          ? "物理备份直接复制数据文件/备份集，不经过导出工具，故不可选格式。"
          : (mode === "custom"
            ? "自定义脚本模式：产物格式完全由你的脚本决定（请写入 $PLATFORM_BACKUP_DIR）。"
            : "该数据库类型暂无可选格式。");
      }
      return;
    }

    sel.disabled = false;
    sel.innerHTML = items.map(
      (it) => `<option value="${it.v}">${esc(it.label)}</option>`).join("");
    sel.value = items.some((i) => i.v === prev) ? prev : (items[0].v || "");
    updateDumpFormatTip();
  }

  /** 展示当前所选格式的说明（原理/用途/恢复方式）。 */
  function updateDumpFormatTip() {
    const sel = $("t_dump_format");
    const tip = $("t_dump_format_tip");
    if (!sel || !tip || sel.disabled) return;
    const dbType = ($("t_db_type") && $("t_db_type").value) || "";
    const it = (DUMP_FORMATS[dbType] || []).find((x) => x.v === sel.value);
    tip.innerHTML = it ? esc(it.note) : "";
  }

  window.refreshDumpFormatOptions = refreshDumpFormatOptions;
  window.updateDumpFormatTip = updateDumpFormatTip;

  // 自定义脚本区块显隐（备份方式 = custom 时展示）
  function toggleCustomBox() {
    const box = $("t_custom_box");
    const sel = $("t_backup_mode");
    if (box && sel) {
      const isCustom = sel.value === "custom";
      box.style.display = isCustom ? "" : "none";
      // 选中「自定义脚本」时定位到脚本编辑区，避免用户找不到输入框
      if (isCustom && box.offsetParent !== null) {
        box.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }
    // SSH 通道开关绑定（一次性）
    const sc = $("t_ssh_same");
    if (sc && !sc._bound) { sc._bound = true; sc.onchange = toggleSshFields; }
    // 备份方式变化会影响「备份文件格式」是否可选（物理/自定义不走导出工具）
    refreshDumpFormatOptions();
  }
  window.toggleCustomBox = toggleCustomBox;

  // ---- 自定义备份：范围（全库 / 单表 / 全实例）与表名 ----
  function toggleCustomTables() {
    const scopeEl = $("t_custom_scope");
    const wrap = $("t_custom_tables_wrap");
    if (scopeEl && wrap) {
      wrap.style.display = scopeEl.value === "single_table" ? "" : "none";
    }
  }
  window.toggleCustomTables = toggleCustomTables;

  // 按「数据库类型 + 范围」拉取脚本模板并填充到脚本框
  async function fillCustomTemplate() {
    const dbType = ($("t_db_type") && $("t_db_type").value) || "mysql";
    const scope = ($("t_custom_scope") && $("t_custom_scope").value) || "full_database";
    const hasScript = ($("t_custom_script") && $("t_custom_script").value.trim()) || "";
    if (hasScript && !window.confirm("将用模板覆盖当前脚本内容，是否继续？")) return;
    try {
      const r = await fetch(`/api/custom-script/template?db_type=${encodeURIComponent(dbType)}&scope=${encodeURIComponent(scope)}`);
      const t = await r.json();
      if (t.error) { toast(t.error, "danger"); return; }
      if ($("t_custom_script")) $("t_custom_script").value = t.backup || "";
      if ($("t_custom_restore")) $("t_custom_restore").value = t.restore || "";
      toast("已填充脚本模板（" + (t.scope_label || scope) + "），请按需微调");
    } catch (e) {
      toast("模板获取失败: " + e.message, "danger");
    }
  }
  window.fillCustomTemplate = fillCustomTemplate;

  // 单表备份：按当前表单参数从库中挑选表名（新建任务无需先保存）
  async function openTablePicker() {
    const dbName = ($("t_db_name") || {}).value || "";
    const body = {
      db_type: ($("t_db_type") || {}).value || "",
      host: ($("t_host") || {}).value || "",
      port: ($("t_port") || {}).value || "",
      username: ($("t_username") || {}).value || "",
      password: ($("t_password") || {}).value || "",
      db_name: dbName,
      db: dbName,
    };
    const id = ($("t_id") && $("t_id").value) || "";
    if (id) body.task_id = id;
    if (!body.db_type || !body.host) { toast("请先在第 1 步填写数据库类型和主机地址", "danger"); return; }
    const modalEl = $("tablePickModal");
    STX.modal(modalEl).show();
    const hint = $("tblPickHint"), list = $("tblPickList");
    hint.textContent = "加载中…"; list.innerHTML = "";
    if (!dbName.trim()) {
      hint.textContent = "请先在「数据库 / 实例名」填写要选表的库名（也可直接手工填写表名）";
      return;
    }
    try {
      const r = await fetch("/api/tasks/list-tables", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const d = await r.json();
      if (d.error) { hint.innerHTML = '<span class="text-danger">' + esc(d.error) + "</span>"; return; }
      const tables = d.tables || [];
      if (!tables.length) { hint.textContent = "未获取到表（可直接手工填写表名）"; return; }
      hint.textContent = `共 ${tables.length} 张表（库: ${esc(d.db || "-")}）`;
      const selected = (($("t_custom_tables") && $("t_custom_tables").value) || "")
        .split(",").map((s) => s.trim()).filter(Boolean);
      list.innerHTML = tables.map((t) => `<label class="stx-check" for="tp_${esc(t)}"><input class="tbl-pick" type="checkbox" value="${esc(t)}" id="tp_${esc(t)}"
            ${selected.includes(t) ? "checked" : ""}>${esc(t)}</label>`).join("");
    } catch (e) {
      hint.innerHTML = '<span class="text-danger">加载失败: ' + esc(e.message) + "</span>";
    }
  }
  window.openTablePicker = openTablePicker;

  document.addEventListener("DOMContentLoaded", () => {
    const fillBtn = $("btnFillTpl");
    if (fillBtn) fillBtn.onclick = fillCustomTemplate;
    const pickBtn = $("btnPickTables");
    if (pickBtn) pickBtn.onclick = openTablePicker;
    const okBtn = $("btnTblPickOk");
    if (okBtn) okBtn.onclick = () => {
      const vals = Array.from(document.querySelectorAll(".tbl-pick:checked")).map((c) => c.value);
      if ($("t_custom_tables")) $("t_custom_tables").value = vals.join(",");
      STX.modal($("tablePickModal")).close();
    };
    if ($("t_custom_scope")) toggleCustomTables();
  });

  // ===================================================================
  // 任务级 SSH 执行通道（免纳管）：凭据写入 extra_options.ssh_cred
  // ===================================================================
  function toggleSshFields() {
    const chkEl = $("t_ssh_same");
    const box = $("t_ssh_fields");
    if (chkEl && box) box.style.display = chkEl.checked ? "" : "none";
  }
  window.toggleSshFields = toggleSshFields;

  // ===================================================================
  // 连接方式：Agent 代理（选已注册 Agent，免填数据库 IP / SSH 凭据）
  //   与「直连」的区别只在执行通道；数据库账号仍是数据库自己的账号。
  // ===================================================================
  function isAgentMode() {
    const tp = $("t_backup_transport");
    return !!(tp && tp.value === "lanfree");
  }
  window.isAgentMode = isAgentMode;

  function fillAgentSelect(items) {
    const sel = $("t_agent_host");
    if (!sel) return;
    const cur = sel.value;
    let html = '<option value="">请选择 Agent 主机</option>';
    (items || []).forEach(function (a) {
      if (!a || !a.id) return;
      if (a.enabled === 0 || a.enabled === false) return;   // 停用的不列出
      const online = String(a.last_status || "").indexOf("online") === 0;
      const name = a.name || a.hostname || ("Agent " + a.id);
      const label = name + " · " + (a.hostname || "") + ":" + (a.port || 8466) +
                    (online ? "（在线）" : "（离线）");
      html += '<option value="' + esc(a.id) + '" data-hostname="' + esc(a.hostname || "") +
              '" data-dbtype="' + esc(a.db_type || "") + '">' + esc(label) + "</option>";
    });
    sel.innerHTML = html;
    if (cur) sel.value = cur;
  }

  // 拉取 Agent 主机列表（模块级缓存 window.AGENT_HOSTS）：
  // 数据库任务表单的「Agent 主机」下拉与文件任务的远程主机下拉共用同一份数据。
  async function loadAgentHosts(force) {
    if (!force && window.AGENT_HOSTS) return window.AGENT_HOSTS;
    try {
      const r = await api("GET", "/api/agents");
      window.AGENT_HOSTS = Array.isArray(r) ? r : (r.items || r.data || []);
    } catch (e) {
      window.AGENT_HOSTS = [];
    }
    return window.AGENT_HOSTS;
  }
  window.loadAgentHosts = loadAgentHosts;

  // 拉取 Agent 列表并填充下拉（重复打开弹窗零请求）
  async function loadAgentOptions(force) {
    const sel = $("t_agent_host");
    if (!sel) { await loadAgentHosts(force); return; }
    if (!force && window.AGENT_HOSTS) {
      if (sel.options.length <= 1) fillAgentSelect(window.AGENT_HOSTS);
      return;
    }
    await loadAgentHosts(true);
    fillAgentSelect(window.AGENT_HOSTS);
  }
  window.loadAgentOptions = loadAgentOptions;

  // 选中 Agent → 数据库地址即该主机（Agent 就装在数据库服务器上）
  function applyAgentHost() {
    const sel = $("t_agent_host");
    if (!sel) return;
    const opt = sel.selectedOptions && sel.selectedOptions[0];
    const hostname = (opt && opt.getAttribute("data-hostname")) || "";
    const hint = $("t_agent_hint");
    if (!hostname) {
      if (hint) {
        hint.innerHTML = '<i class="bi bi-exclamation-triangle text-warning me-1"></i>' +
          '请选择一个已注册且启用的 Agent 主机（未注册？' +
          '<a href="/agentless" target="_blank">Agent 管理 · 一键安装</a>）';
      }
      return;
    }
    if ($("t_host")) $("t_host").value = hostname;
    const agentType = String(opt.getAttribute("data-dbtype") || "").toLowerCase();
    const taskType = String(($("t_db_type") || {}).value || "").toLowerCase();
    const warn = (agentType && taskType && agentType !== taskType)
      ? ' <span class="text-warning">（该 Agent 登记库型为 ' + esc(agentType) +
        "，与当前数据库类型 " + esc(taskType) + " 不一致，请核对）</span>"
      : "";
    if (hint) {
      hint.innerHTML = '<i class="bi bi-hdd-network text-success me-1"></i>命令将在 <b>' +
        esc(hostname) + "</b> 上的 Agent 执行（数据库地址 = 该主机，免填 IP 与 SSH 凭据）" + warn;
    }
  }
  window.applyAgentHost = applyAgentHost;

  // 连接方式联动：Agent 模式隐藏「数据库 IP」、显示「Agent 主机」
  function toggleAgentFields() {
    const agent = isAgentMode();
    const ab = $("t_agent_box");
    const hb = $("t_host_box");
    if (ab) ab.classList.toggle("d-none", !agent);
    if (hb) hb.classList.toggle("d-none", agent);
    const credHint = $("t_agent_cred_hint");
    if (credHint) credHint.classList.toggle("d-none", !agent);
    if (!agent) return;
    if (window.AGENT_HOSTS) {
      const sel = $("t_agent_host");
      if (sel && sel.options.length <= 1) fillAgentSelect(window.AGENT_HOSTS);
    } else {
      loadAgentOptions();
    }
    applyAgentHost();
  }
  window.toggleAgentFields = toggleAgentFields;

  function resetSshCred() {
    if ($("t_ssh_same")) $("t_ssh_same").checked = false;
    if ($("t_ssh_addr")) $("t_ssh_addr").value = "";
    if ($("t_ssh_port")) $("t_ssh_port").value = 22;
    if ($("t_ssh_user")) $("t_ssh_user").value = "";
    if ($("t_ssh_pwd")) $("t_ssh_pwd").value = "";
    if ($("t_ssh_state")) $("t_ssh_state").textContent = "";
    if ($("t_tool_path")) $("t_tool_path").value = "";
    if ($("t_db_os_user")) $("t_db_os_user").value = "";
    if ($("t_rman_temp_dir")) $("t_rman_temp_dir").value = "";
    if ($("t_rman_channels")) $("t_rman_channels").value = "";
    if ($("t_engine_parallel")) $("t_engine_parallel").value = "";
    if ($("t_stream_direct")) $("t_stream_direct").checked = true;
    if ($("t_parallel_pull")) $("t_parallel_pull").checked = false;
    if ($("t_chunk_store")) $("t_chunk_store").checked = false;
    if ($("t_backup_stage_dir")) $("t_backup_stage_dir").value = "";
    if ($("t_auto_discover")) $("t_auto_discover").checked = false;
    if ($("t_logical_channel")) $("t_logical_channel").value = "";
    toggleSshFields();
  }

  // 任务级工具路径：编辑回填（extra_options.tool_path）
  function fillToolPath(extraOptionsStr) {
    let eo = {};
    try {
      eo = (typeof extraOptionsStr === "string")
        ? JSON.parse(extraOptionsStr || "{}")
        : (extraOptionsStr || {});
    } catch (e) { eo = {}; }
    if ($("t_tool_path")) $("t_tool_path").value = eo.tool_path || "";
    if ($("t_db_os_user")) $("t_db_os_user").value = eo.db_os_user || "";
    if ($("t_rman_temp_dir")) $("t_rman_temp_dir").value = eo.rman_temp_dir || "";
    if ($("t_rman_channels")) $("t_rman_channels").value = eo.rman_channels ? String(eo.rman_channels) : "";
    if ($("t_engine_parallel")) $("t_engine_parallel").value = (eo.engine_parallel !== undefined && eo.engine_parallel !== null && eo.engine_parallel !== "") ? String(eo.engine_parallel) : "";
    // stream_direct 缺省 true（流式直采默认开）；仅显式 false 时取消勾选
    if ($("t_stream_direct")) {
      const _sd = eo.stream_direct;
      const _sdOff = _sd !== undefined && _sd !== null && _sd !== ""
        && ["0", "false", "no", "off"].indexOf(String(_sd).trim().toLowerCase()) >= 0;
      $("t_stream_direct").checked = !_sdOff;
    }
    if ($("t_parallel_pull")) $("t_parallel_pull").checked = !!eo.parallel_pull;
    if ($("t_chunk_store")) $("t_chunk_store").checked = !!eo.chunk_store_enabled;
    if ($("t_backup_stage_dir")) $("t_backup_stage_dir").value = eo.backup_stage_dir || "";
    if ($("t_auto_discover")) $("t_auto_discover").checked = !!eo.auto_discover_new_dbs;
    if ($("t_hot_copy_tablespaces")) $("t_hot_copy_tablespaces").value = eo.hot_copy_tablespaces || "";
    if ($("t_bad_block_check")) $("t_bad_block_check").checked = !!eo.bad_block_check;
    if ($("t_bad_block_mode")) $("t_bad_block_mode").value = eo.bad_block_mode || "fast";
    // 达梦逻辑导出通道：auto / tool / jdbc（留空=auto）
    if ($("t_logical_channel")) $("t_logical_channel").value = eo.logical_channel || "";
  }

  // 备份产物导出格式：保存收集（写入 extra_options.dump_format）
  function collectDumpFormat(eo) {
    const sel = $("t_dump_format");
    if (!sel) return;
    // 未选（下拉禁用 = 物理/自定义模式，或该类型无可选格式）→ 不写入，保持引擎默认
    if (!sel.disabled && sel.value) eo.dump_format = sel.value;
    else delete eo.dump_format;
  }

  // openGauss/磐维：gs_probackup 物理备份工具（保存收集；控件不存在时不动 JSON）
  function collectProbackup(eo) {
    const pt = $("t_physical_tool");
    if (!pt) return;
    if (pt.value) eo.physical_tool = pt.value; else delete eo.physical_tool;
    const pdir = $("t_probackup_dir");
    if (pdir && pdir.value.trim()) eo.probackup_dir = pdir.value.trim(); else delete eo.probackup_dir;
    const ppd = $("t_probackup_pgdata");
    if (ppd && ppd.value.trim()) eo.probackup_pgdata = ppd.value.trim(); else delete eo.probackup_pgdata;
  }

  // 任务级工具路径：保存收集（填写则写入 extra_options.tool_path）
  function collectToolPath(eo) {
    const v = ($("t_tool_path") && $("t_tool_path").value.trim()) || "";
    if (v) eo.tool_path = v;
    else delete eo.tool_path;
    // 数据库 OS 用户（标准变量：任务 > 纳管主机 > 库型默认）
    const u = ($("t_db_os_user") && $("t_db_os_user").value.trim()) || "";
    if (u) eo.db_os_user = u;
    else delete eo.db_os_user;
    // RMAN 临时备份目录（仅 Oracle 物理备份；留空 = 平台默认）
    const rtd = ($("t_rman_temp_dir") && $("t_rman_temp_dir").value.trim()) || "";
    if (rtd) eo.rman_temp_dir = rtd;
    else delete eo.rman_temp_dir;
    // 达梦逻辑导出通道：auto（默认）/ tool（仅 dexp、dimp）/ jdbc（免客户端）
    const dmch = ($("t_logical_channel") && $("t_logical_channel").value) || "";
    if (dmch) eo.logical_channel = dmch;
    else delete eo.logical_channel;
    // 远端暂存目录（全库型；整库大小临时产物的落盘位置）
    const bsd = ($("t_backup_stage_dir") && $("t_backup_stage_dir").value.trim()) || "";
    if (bsd) eo.backup_stage_dir = bsd;
    else delete eo.backup_stage_dir;
    // 新建库自动纳管（备新建库）
    if ($("t_auto_discover") && $("t_auto_discover").checked) eo.auto_discover_new_dbs = true;
    else delete eo.auto_discover_new_dbs;
    // P1-5：RMAN 通道数（仅 Oracle 物理备份；空 = 单连接）
    const rch = ($("t_rman_channels") && $("t_rman_channels").value) || "";
    if (rch) eo.rman_channels = parseInt(rch, 10);
    else delete eo.rman_channels;
    // 单任务引擎并行度（空 = 自动按平台并发上限推算；1 = 强制串行）
    const ep = ($("t_engine_parallel") && $("t_engine_parallel").value) || "";
    if (ep !== "") eo.engine_parallel = parseInt(ep, 10);
    else delete eo.engine_parallel;
    // 流式直采：默认开，取消勾选才写 false（保持老任务 extra 干净）
    if ($("t_stream_direct") && !$("t_stream_direct").checked) eo.stream_direct = false;
    else delete eo.stream_direct;
    // P1-5：备份片并行拉回
    if ($("t_parallel_pull") && $("t_parallel_pull").checked) eo.parallel_pull = true;
    else delete eo.parallel_pull;
    // 分块存储转存（产物被保留策略清理后可自动回填）
    if ($("t_chunk_store") && $("t_chunk_store").checked) {
      eo.chunk_store_enabled = true;
      eo.chunk_store_mode = "container";
    } else {
      delete eo.chunk_store_enabled;
      delete eo.chunk_store_mode;
    }
    // Oracle 非归档应急热备（hot_copy）：表空间清单（空 = 全库）
    const hct = ($("t_hot_copy_tablespaces") && $("t_hot_copy_tablespaces").value.trim()) || "";
    if (hct) eo.hot_copy_tablespaces = hct;
    else delete eo.hot_copy_tablespaces;
    // A7 备份前坏块检测
    if ($("t_bad_block_check") && $("t_bad_block_check").checked) eo.bad_block_check = true;
    else delete eo.bad_block_check;
    const bbm = ($("t_bad_block_mode") && $("t_bad_block_mode").value) || "";
    if (bbm && bbm !== "fast") eo.bad_block_mode = bbm;
    else delete eo.bad_block_mode;
  }

  function fillSshCred(sc, task) {
    resetSshCred();
    if (!sc) return;
    if ($("t_ssh_same")) $("t_ssh_same").checked = true;
    // 地址与数据库同机时留空（保存时自动带出任务 host）
    const sameHost = !sc.host || sc.host === (task && task.host || "");
    if ($("t_ssh_addr") && !sameHost) $("t_ssh_addr").value = sc.host;
    if ($("t_ssh_port")) $("t_ssh_port").value = sc.port || 22;
    if ($("t_ssh_user")) $("t_ssh_user").value = sc.username || "";
    if ($("t_ssh_state")) {
      $("t_ssh_state").textContent = sc._enc
        ? "已保存加密凭据（密码留空 = 不修改）" : "";
    }
    toggleSshFields();
  }

  // 注意：val/num 此前是在 saveTask() 内部用 const 声明的，而本函数在其之前被
  // 调用 → 命中 TDZ（暂时性死区），抛 "num is not defined"，表现为「保存失败」。
  // 这里改为自带兜底 helper（调用方也可传入自己的实现），彻底切断该耦合。
  function collectSshCred(eo, helpers) {
    const val = (helpers && helpers.val) || function (id, fb) {
      const e = $(id);
      return (e && e.value != null) ? e.value : (fb === undefined ? "" : fb);
    };
    const num = (helpers && helpers.num) || function (v) {
      return (v === "" || v == null) ? null : Number(v);
    };
    if (!$("t_ssh_same")) return;
    if ($("t_ssh_same").checked) {
      const prev = eo.ssh_cred || {};
      const pwd = ($("t_ssh_pwd") && $("t_ssh_pwd").value) || "";
      const addr = ($("t_ssh_addr") && $("t_ssh_addr").value.trim())
        || val("t_host") || "";
      eo.ssh_cred = {
        host: addr,
        port: num($("t_ssh_port") ? $("t_ssh_port").value : 22) || 22,
        username: ($("t_ssh_user") && $("t_ssh_user").value.trim()) || "root",
        // 密码留空且之前已加密保存 → 原样保留密文（API 层按 _enc 识别）
        password: pwd || (prev._enc ? prev.password : ""),
      };
      if (!pwd && prev._enc) eo.ssh_cred._enc = 1;
    } else if (eo.ssh_cred) {
      delete eo.ssh_cred;
    }
  }

  // ---------- 任务向导（对标英方：①基本参数 → ②备份内容&对象 → ③高级设置 → ④确认&提交） ----------
  const TASK_WIZ = [
    { step: 1, pane: "tab_basic" },
    { step: 2, pane: "tab_extra" },
    { step: 3, pane: "tab_advanced" },
    { step: 4, pane: "tab_confirm" },
  ];
  let taskWizCur = 1;

  function taskWizShow(step) {
    taskWizCur = Math.min(4, Math.max(1, step));
    TASK_WIZ.forEach((s) => {
      const pane = document.getElementById(s.pane);
      if (pane) pane.classList.toggle("show", s.step === taskWizCur), pane.classList.toggle("active", s.step === taskWizCur), pane.classList.toggle("d-none", s.step !== taskWizCur);
      const dot = document.querySelector('#taskWizSteps .wiz-step[data-step="' + s.step + '"]');
      if (dot) {
        dot.classList.toggle("active", s.step === taskWizCur);
        dot.classList.toggle("done", s.step < taskWizCur);
      }
    });
    const prev = document.getElementById("taskWizPrev");
    const next = document.getElementById("taskWizNext");
    const save = document.getElementById("taskSaveBtn");
    if (prev) prev.style.display = taskWizCur > 1 ? "" : "none";
    if (next) next.style.display = taskWizCur < 4 ? "" : "none";
    if (save) save.style.display = taskWizCur === 4 ? "" : "none";
    if (taskWizCur === 4) taskWizRenderSummary();
  }

  function taskWizValidate(step) {
    if (step !== 1) return true;
    const need = [
      ["t_biz_system", "业务系统"],
      ["t_name", "任务名称"],
    ];
    // 连接方式决定必填项：Agent 代理选 Agent 主机（IP 自动取该主机），直连填数据库 IP
    if (isAgentMode()) need.push(["t_agent_host", "Agent 主机"]);
    else need.push(["t_host", "数据库 IP 地址"]);
    need.push(["t_port", "端口"]);
    for (const [id, label] of need) {
      const el = document.getElementById(id);
      if (!el || !String(el.value || "").trim()) {
        toast("请先填写" + label + "，再进入下一步", "danger");
        if (el) { try { el.focus(); } catch (e) { /* ignore */ } }
        return false;
      }
    }
    return true;
  }

  function _wizRow(k, v) {
    return '<div class="k">' + esc(k) + '</div><div class="v">' + (v === "" || v == null ? "-" : v) + "</div>";
  }
  function _wizSection(title) {
    return '<div class="wiz-confirm-section"><i class="bi bi-bookmark-check"></i> ' + esc(title) + "</div>";
  }

  function taskWizRenderSummary() {
    const box = document.getElementById("taskConfirmBody");
    if (!box) return;
    const val = (id) => { const el = document.getElementById(id); return el ? String(el.value || "").trim() : ""; };
    const sel = (id) => { const el = document.getElementById(id); return el && el.selectedOptions[0] ? el.selectedOptions[0].textContent.trim() : ""; };
    const dbType = val("t_db_type");
    // 类型显示名统一走服务端下发的 __dbTypeNames（config.DB_DISPLAY_NAMES），
    // 避免这里的手写映射漏掉 docker/k8s/san/opengauss 等新类型时显示原始英文键。
    const dbNames = window.__dbTypeNames || {};
    const btNames = { full: "全量备份", incremental: "增量备份", mixed: "组合（全量+增量）" };
    const bmNames = { logical: "逻辑备份", physical: "物理备份", custom: "自定义脚本", hot_copy: "在线热备（Oracle 非归档应急）" };
    const daysSel = (cbBase, timeId) => {
      const names = ["一", "二", "三", "四", "五", "六", "日"];
      const picked = [];
      for (let d = 0; d < 7; d++) {
        const c = document.getElementById(cbBase + d);
        if (c && c.checked) picked.push(names[d]);
      }
      const t = timeId ? (val(timeId) || "") : "";
      return picked.length ? "每周 " + picked.join("、") + " " + t + "（不勾选星期 = 不自动调度，仅手动）" : "不自动调度（仅手动触发）";
    };
    const mixed = val("t_backup_type") === "mixed";
    let html = "";
    html += _wizSection("基本参数");
    html += _wizRow("业务系统", esc(val("t_biz_system")));
    html += _wizRow("任务名称", esc(val("t_name")));
    html += _wizRow("数据库类型", esc(dbNames[dbType] || dbType || "-"));
    html += _wizRow("备份方式", esc(bmNames[val("t_backup_mode")] || val("t_backup_mode") || "-"));
    html += _wizRow("备份类型", esc(btNames[val("t_backup_type")] || val("t_backup_type") || "-"));
    html += _wizRow("备份文件格式", esc(sel("t_dump_format")));
    html += _wizSection("连接与对象");
    html += _wizRow("连接方式", esc(sel("t_backup_transport")));
    if (isAgentMode()) {
      html += _wizRow("Agent 主机", esc(sel("t_agent_host")));
      html += _wizRow("数据库 IP 地址", esc(val("t_host")) + ' <span class="text-muted">（= Agent 主机）</span>');
    } else {
      html += _wizRow("数据库 IP 地址 / 端口", esc(val("t_host")) + " : " + esc(val("t_port")));
    }
    html += _wizRow("数据库用户名", esc(val("t_username")));
    html += _wizRow("数据库 / 实例名", val("t_db_name") ? esc(val("t_db_name")) : '<span class="text-muted">留空 = 全实例备份</span>');
    html += _wizRow("密码", val("t_password") ? "已填写" : (val("t_id") ? "沿用已存密码" : '<span class="text-danger">未填写</span>'));
    html += _wizSection("备份计划");
    const bType = val("t_backup_type");
    if (mixed) {
      html += _wizRow("全量调度", daysSel("t_full_d", "t_full_time"));
      html += _wizRow("增量调度", daysSel("t_inc_d", "t_incremental_time"));
    } else if (bType === "incremental") {
      html += _wizRow("调度方式", daysSel("t_inc_d", "t_incremental_time"));
    } else {
      html += _wizRow("调度方式", daysSel("t_full_d", "t_full_time"));
    }
    html += _wizSection("高级设置");
    const eo = val("t_extra_options");
    html += _wizRow("类型参数 (JSON)", eo ? '<code class="small">' + esc(eo.length > 200 ? eo.slice(0, 200) + "…" : eo) + "</code>" : "默认");
    html += _wizRow("启用状态", document.getElementById("t_enabled") && document.getElementById("t_enabled").checked ? "启用" : "停用");
    box.innerHTML = '<div class="wiz-confirm-grid">' + html + "</div>";
  }

  window.taskWizGo = function (delta) {
    const target = taskWizCur + delta;
    if (delta > 0 && !taskWizValidate(taskWizCur)) return;
    taskWizShow(target);
  };

  async function saveTask() {
    // 全面防御：编辑/新建时，模态框的某些字段可能不在当前 tab/不存在，
    // 任何 $(id) 为 null 都会让 .value 抛 TypeError，导致点保存完全无反应。
    // 这里把整个函数包进 try/catch（错误用 toast 显示，不再静默），
    // 并对所有字段读取做 null 安全。涉及类型 / 业务系统 / 任务名等核心
    // 字段若缺失仍在校验处拦截。
    try {
      const val = (id, fb = "") => {
        const e = $(id);
        return (e && e.value != null) ? e.value : fb;
      };
      const chk = (id) => {
        const e = $(id);
        return !!(e && e.checked);
      };
      const num = (v) => (v === "" || v == null ? null : Number(v));
      const id = val("t_id");
      const backupType = val("t_backup_type", "full");
      const mixed = backupType === "mixed";
      const fullSched = _buildMixedSub("t_full") || { type: "none", cron_expr: "", days: "" };
      const incSched  = _buildMixedSub("t_inc")  || { type: "none", cron_expr: "", days: "" };
      let schedule_type = "none", cron_expr = "", interval_minutes = null;
      const _ivEl = $("t_interval_minutes");
      if (_ivEl && _ivEl.value) interval_minutes = Math.max(1, parseInt(_ivEl.value, 10) || 1);
      if (backupType === "full") {
        schedule_type = fullSched.type || "none";
        cron_expr = fullSched.cron_expr || "";
      } else if (backupType === "incremental") {
        schedule_type = incSched.type || "none";
        cron_expr = incSched.cron_expr || "";
      }
      let eo = {};
      try { eo = JSON.parse(val("t_extra_options", "{}")); } catch (_) { eo = {}; }
      collectSshCred(eo, { val: val, num: num });
      collectToolPath(eo);
      collectDumpFormat(eo);
      collectProbackup(eo);
      const sshId = val("t_ssh_host");
      if (sshId) eo.ssh_host_id = Number(sshId); else delete eo.ssh_host_id;
      // 连接方式 = Agent 代理：落库所选 Agent 主机 id（后端按 id 直接解析通道，
      // 不再依赖用数据库地址去匹配 Agent/SSH），并忽略 SSH 通道配置（Agent 免 SSH）。
      if (isAgentMode()) {
        const agentId = val("t_agent_host");
        if (!agentId) {
          toast("连接方式为「Agent 代理」时，请先选择 Agent 主机", "danger");
          return;
        }
        applyAgentHost();                 // 幂等：确保 host = 所选 Agent 主机
        eo.agent_host_id = Number(agentId);
        delete eo.ssh_cred;
        delete eo.ssh_host_id;
      } else {
        delete eo.agent_host_id;
      }
      // 限速时段（仅填写了起止时间才生效；与带宽=0 互斥无意义自动忽略）
      if ($("t_rate_start") && $("t_rate_end")) {
        const rs = $("t_rate_start").value, re = $("t_rate_end").value;
        if (rs && re) eo.rate_limit_window = { start: rs, end: re };
        else delete eo.rate_limit_window;
      }
      if (chk("t_encrypt_pool")) eo.encrypt_pool = true; else delete eo.encrypt_pool;
      // 自定义脚本（备份方式 = custom 时必填脚本内容）
      const customMode = val("t_backup_mode") === "custom";
      const customScript = ($("t_custom_script") && $("t_custom_script").value) || "";
      if (customMode && !customScript.trim()) {
        toast("自定义脚本模式必须填写备份脚本", "danger"); return;
      }
      if (customScript.trim()) {
        eo.custom_script = customScript;
        // 备份范围与表名（全库 / 单表 / 全实例）
        const scope = ($("t_custom_scope") && $("t_custom_scope").value) || "full_database";
        const tables = (($("t_custom_tables") && $("t_custom_tables").value) || "").trim();
        eo.custom_scope = scope;
        if (scope === "single_table") {
          if (!tables) { toast("自定义备份范围为单表/多表时，请填写表名", "danger"); return; }
          eo.custom_tables = tables;
        } else {
          delete eo.custom_tables;
        }
        if ($("t_custom_restore") && $("t_custom_restore").value.trim())
          eo.custom_restore_script = $("t_custom_restore").value;
        else delete eo.custom_restore_script;
        if ($("t_custom_artifact_dir") && $("t_custom_artifact_dir").value.trim())
          eo.custom_artifact_dir = $("t_custom_artifact_dir").value.trim();
        else delete eo.custom_artifact_dir;
        if ($("t_custom_timeout") && Number($("t_custom_timeout").value))
          eo.custom_timeout = Number($("t_custom_timeout").value);
        else delete eo.custom_timeout;
      } else {
        delete eo.custom_script;
        delete eo.custom_restore_script;
        delete eo.custom_artifact_dir;
        delete eo.custom_timeout;
        delete eo.custom_scope;
        delete eo.custom_tables;
      }
      // 任务级环境变量（所有数据库类型通用；KEY=VALUE 每行一条）
      const envRaw = ($("t_env_vars") && $("t_env_vars").value) || "";
      const envLines = envRaw.split(/\n|;/).map(s => s.trim())
        .filter(s => s && !s.startsWith("#") && s.includes("="));
      if (envLines.length) eo.env_vars = envLines.join("\n");
      else delete eo.env_vars;
      // 大流量传输参数（大库备份的可完成性：超时 / 重试 / 断点续传）
      const _numOr = (id, fallback) => {
        const el = $(id);
        if (!el) return fallback;
        const v = Number(el.value);
        return Number.isFinite(v) ? v : fallback;
      };
      const cmdTimeout = _numOr("t_cmd_timeout", 0);
      if (cmdTimeout > 0) eo.cmd_timeout = cmdTimeout; else delete eo.cmd_timeout;
      const idleTimeout = _numOr("t_idle_timeout", 0);
      if (idleTimeout > 0) eo.idle_timeout = idleTimeout; else delete eo.idle_timeout;
      const retryInterval = _numOr("t_retry_interval", 60);
      if (Number.isFinite(retryInterval) && retryInterval >= 0) eo.retry_interval = retryInterval;
      else delete eo.retry_interval;
      const retryMax = _numOr("t_retry_max", 3);
      if (Number.isFinite(retryMax) && retryMax >= 0) eo.retry_max = retryMax;
      else delete eo.retry_max;
      if ($("t_resume_enabled")) {
        if ($("t_resume_enabled").checked) delete eo.resume_enabled;
        else eo.resume_enabled = false;
      }
      const data = {
        name: val("t_name"),
        biz_system: val("t_biz_system").trim(),
        db_type: val("t_db_type"),
        host: val("t_host"),
        port: num(val("t_port")),
        username: val("t_username"),
        password: val("t_password"),
        db_name: val("t_db_name"),
        backup_type: backupType,
        backup_mode: val("t_backup_mode") || "logical",
        schedule_type: schedule_type,
        cron_expr: cron_expr,
        interval_minutes: interval_minutes,
        mixed_backup: mixed ? 1 : 0,
        full_schedule_type: mixed ? (fullSched.type || "none") : "none",
        full_schedule_expr: mixed ? (fullSched.cron_expr || "") : "",
        full_schedule_days: mixed ? (fullSched.days || "") : "",
        incremental_schedule_type: mixed ? (incSched.type || "none") : "none",
        incremental_schedule_expr: mixed ? (incSched.cron_expr || "") : "",
        incremental_schedule_days: mixed ? (incSched.days || "") : "",
        bandwidth_limit: num(val("t_bandwidth_limit")) || 0,
        compress_level: num(val("t_compress_level")) || 0,
        retention_days: Number(val("t_retention_days") || 30),
        encrypt_pwd: val("t_encrypt_pwd"),
        extra_options: JSON.stringify(eo),
        enabled: chk("t_enabled") ? 1 : 0,
      };
      if (!data.biz_system) { toast("请填写业务系统", "danger"); return; }
      if (!data.name.trim()) { toast("请填写任务名称", "danger"); return; }
      if (id) { await api("PUT", `/api/tasks/${id}`, data); toast("任务已更新"); }
      else    { await api("POST", "/api/tasks", data); toast("任务已创建"); }
      if (taskModal) taskModal.close();
      // 注意：刷新列表的失败不应覆盖"已保存"的成功事实。
      // 否则用户明明看到"任务已创建"却立即被"保存失败"覆盖，
      // 而且 DB 里任务其实已经在了。这是误导性错误，必须分离。
      try { await loadTasks(); }
      catch (e) { console.warn("[saveTask] 刷新列表失败（任务已保存）:", e); }
    } catch (e) {
      console.error("[saveTask]", e);
      toast("保存失败: " + (e && e.message ? e.message : e), "danger");
    }
  }

  async function loadTasks() {
    // 下钻支持：/tasks?db_type=mysql 只看该类型任务（首页分布下钻）；
    // 常规视图 = 纯数据库任务（文件任务独立在「文件备份」页管理，不混排）。
    const qDbType = new URLSearchParams(location.search).get("db_type");
    // 容器/K8s 视图复用本页（同一套任务表单与操作），页头标题跟随视图切换，
    // 否则用户从「容器/K8s备份」菜单进来看到标题还是「数据库备份」。
    const _ttl = document.querySelector(".page-title");
    if (_ttl && qDbType && /(^|,)(docker|k8s)(,|$)/.test(qDbType)) {
      _ttl.removeAttribute("data-i18n");
      _ttl.textContent = T("容器/K8s备份");
    }
    // 常规视图 = 纯数据库任务：文件/虚拟机/对象存储/NAS 备份各有独立页面，
    // 一律不混排进「数据库备份」（否则列表里会冒出 NAS、对象存储任务）。
    // 容器化负载（docker/k8s）同样有独立入口（侧栏「容器/K8s备份」），不混进数据库任务
    // 注意：san（LAN-Free）虽然按 file 配额计量，但任务是在**本页**创建与查看的
    // （下拉「LAN-Free（SAN 直连磁带）」），所以这里刻意不排除，否则建完就看不见。
    const NON_DB_TYPES = "file,vm,object_storage,synology,docker,k8s";
    const url = qDbType
      ? "/api/tasks?db_type=" + encodeURIComponent(qDbType)
      : "/api/tasks?db_type_exclude=" + NON_DB_TYPES;
    const tasks = (await api("GET", url)) || [];
    const pg = Pager.slice("tasks", tasks);
    $("taskTable").innerHTML = pg.list.map((t, ti) =>
      `<tr data-task-id="${t.id}">
        <td><input type="checkbox" class="task-sel" data-task-id="${t.id}" ${window.taskSel.has(t.id) ? "checked" : ""}></td>
        <td>${pg.startNo + ti}</td>
        <td>${esc(t.biz_label || "-")}</td>
        <td>${esc(t.name)}</td>
        <td>${esc(t.db_display_name || t.db_type)}</td>
        <td><code>${esc(t.host || "-")}</code></td>
        <td>${esc(t.port || "-")}/${esc(t.db_name || "")}</td>
        <td>${esc(t.backup_type_display || t.backup_type)}</td>
        <td>${esc(t.backup_mode_display || (t.backup_mode === "physical" ? "物理备份" : "逻辑备份"))}</td>
        <td>${scheduleCell(t)}</td>
        <td>${t.enabled ? statusBadge(t.last_status || "never") : '<span class="stx-badge stx-badge--neutral">' + T("已停用") + '</span>'}${t._running && t._progress != null
          ? `<div class="progress mt-1" style="height:6px;min-width:96px"><div class="progress-bar progress-bar-striped progress-bar-animated" style="width:${t._progress}%;background:#0d9488"></div></div><div class="small text-muted mt-1" style="font-size:11px">${esc(t._stage || "")} ${t._progress}%</div>`
          : ""}</td>
        <td>${fmtTime(t.last_run_at) || "-"}</td>
        <td>${t.next_run_at ? esc(t.next_run_at) : "-"}</td>
        <td>${fmtTime(t.last_success_at) || "-"}</td>
        <td class="text-end" style="white-space:nowrap">
          ${t._running
            ? `<button class="btn-row btn-row-danger" onclick="stopTask(${t.id})" title="停止运行中的备份（协作式取消：传输块边界生效，断点保留可续传）"><i class="bi bi-stop-circle"></i> ${T("停止")}</button>
          <button class="btn-row" onclick="liveLog(${t.id})" title="实时查看本次备份的操作日志（2.5s 自动刷新）"><i class="bi bi-terminal"></i> ${T("实时日志")}</button>`
            : `${(t.last_status === "success" || t.last_status === "failed" || t.last_status === "cancelled")
          ? `<button class="btn-row" onclick="liveLog(${t.id})" title="查看最近一次备份的操作日志与结论"><i class="bi bi-terminal"></i> ${T("日志")}</button>` : ""}
          <button class="btn-row btn-row-primary" onclick="runTask(${t.id})" title="${T("立即备份")}"><i class="bi bi-play-circle"></i> ${T("立即备份")}</button>
          <button class="btn-row" onclick="BKP.runBackupPrecheck(${t.id})" title="备份预检：先探测配置/通道/源库/工具/空间能否支持本次备份"><i class="bi bi-clipboard-check"></i> ${T("预检")}</button>`}
          ${(t.last_status === "failed" && !t._running)
            ? `<button class="btn-row" onclick="retryTask(${t.id})" title="重跑最近一次失败的备份（沿用原备份类型，失败记录保留）"><i class="bi bi-arrow-clockwise"></i> ${T("重试")}</button>` : ""}
          <button class="btn-row" onclick="editTask(${t.id})" title="${T("编辑")}"><i class="bi bi-pencil"></i> ${T("编辑")}</button>
          <button class="btn-row" onclick="cloneTask(${t.id})" title="克隆任务：复制全部配置，默认停用，核对后启用"><i class="bi bi-copy"></i> ${T("克隆")}</button>
          <button class="btn-row btn-row-danger" onclick="delTask(${t.id})" title="${T("删除")}"><i class="bi bi-trash"></i> ${T("删除")}</button>
        </td>
      </tr>`).join("") ||
      '<tr><td colspan="14"><div class="empty-state"><i class="bi bi-inboxes"></i>'
      + '<div class="empty-title">' + T("还没有备份任务") + '</div>'
      + T('点击右上角「新建任务」，一分钟配置第一个数据库备份') + '</div></td></tr>';
    renderTaskKpi(tasks);
    Pager.attach("tasks", $("taskTable"), pg.page, pg.pages, pg.total, loadTasks);
    _updateTaskSelCount();
    _focusTaskRow();
  }

  /** 页头健康度统计卡（结论前置：首屏回答"备份体系健康吗"）。 */
  function renderTaskKpi(tasks) {
    const el = document.getElementById("taskKpi");
    if (!el) return;
    if (!tasks.length) { el.classList.add("d-none"); return; }
    const enabled = tasks.filter((t) => t.enabled).length;
    const failed = tasks.filter((t) => (t.last_status || "") === "failed").length;
    const running = tasks.filter((t) => ["running", "pending"].indexOf(t.last_status || "") >= 0).length;
    const ok = tasks.filter((t) => (t.last_status || "") === "success").length;
    const card = (icon, num, label, cls) =>
      `<div class="stat-card ${cls || ""}">
         <div class="stat-icon"><i class="bi ${icon}"></i></div>
         <div><div class="stat-num ${cls || ""}">${num}</div>
         <div class="stat-label">${T(label)}</div></div>
       </div>`;
    el.innerHTML =
      card("bi-list-check", tasks.length, "任务总数")
      + card("bi-toggle-on", enabled, "已启用")
      + card("bi-check2-circle", ok, "最近成功", "stat-ok")
      + (failed ? card("bi-x-octagon", failed, "最近失败", "stat-bad") : "")
      + (running ? card("bi-arrow-repeat", running, "执行中", "stat-run") : "");
    el.classList.remove("d-none");
  }

  /** 从首页「需要关注」跳转过来时（/tasks?focus=<任务id>）滚动并高亮该行。 */
  function _focusTaskRow() {
    try {
      // 只保留数字，避免任意字符串拼进选择器
      const tid = (new URLSearchParams(location.search).get("focus") || "").replace(/\D/g, "");
      if (!tid) return;
      const row = document.querySelector(`#taskTable tr[data-task-id="${tid}"]`);
      if (!row) return;
      row.scrollIntoView({ behavior: "smooth", block: "center" });
      row.style.transition = "background-color .2s ease";
      row.style.backgroundColor = "#fff3cd";
      setTimeout(() => { row.style.backgroundColor = ""; }, 3000);
    } catch (e) { /* 定位失败不影响列表本身 */ }
  }

  window.runTask = async (id) => {
    const ok = await confirmDialog({
      title: "确认立即备份？",
      message: "将把该任务提交到并行执行队列，可连续对多个任务发起备份，确认继续？",
      confirmText: "立即备份",
      danger: false,
    });
    if (!ok) return;
    try {
      // 统一走异步队列：不再同步等待整个备份跑完，多任务可同时发起
      const r = await api("POST", `/api/tasks/${id}/run`, { async: true });
      toast(r && r.accepted
        ? "已提交并行执行队列，可在备份记录页查看进度"
        : "备份完成：" + ((r && r.status) || "-"));
      await loadTasks();
      setTimeout(loadTasks, 2000);
    } catch (e) { toast(e.message, "danger"); }
  };
  window.retryTask = async (id) => {
    const ok = await confirmDialog({
      title: "重试失败的备份？",
      message: "将沿用最近一条失败记录的备份类型重新发起一次备份；原失败记录保留用于审计。",
      confirmText: "重新发起",
      danger: false,
    });
    if (!ok) return;
    try {
      const r = await api("POST", `/api/tasks/${id}/retry`);
      toast(r && r.accepted
        ? "已提交并行执行队列，可在备份记录页查看进度"
        : "重试完成：" + ((r && r.status) || "-"));
      await loadTasks();
      setTimeout(loadTasks, 2000);
    } catch (e) { toast(e.message, "danger"); }
  };
  window.editTask = async (id) => {
    try {
      const t = await api("GET", `/api/tasks/${id}`);
      if (!t || t.error) {
        toast("加载任务失败：" + ((t && t.error) || "任务不存在"), "danger");
        return;
      }
      openTaskModal(t);
      const _ivBack = $("t_interval_minutes");
      if (_ivBack) _ivBack.value = t.interval_minutes || 60;
    } catch (e) {
      console.error("[editTask]", e);
      toast("打开编辑失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  };
  // ---------- 任务向导整页切换（列表 ⇄ 向导，对标英方跳转体验） ----------
  const _TASK_LIST_IDS = ["tasksTabs", "tasksTabsContent", "taskListToolbar"];
  function openTaskWizardPage() {
    _TASK_LIST_IDS.forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.add("d-none");
    });
    const pg = document.getElementById("taskModal");
    if (pg) pg.classList.remove("d-none");
    window.scrollTo({ top: 0 });
  }
  window.closeTaskWizard = closeTaskWizardPage;
  function closeTaskWizardPage() {
    const pg = document.getElementById("taskModal");
    if (pg) pg.classList.add("d-none");
    _TASK_LIST_IDS.forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.remove("d-none");
    });
  }

  /** 任务增删改后刷新当前页面列表：文件备份页刷文件任务，其它页刷数据库任务。
   *  克隆/删除在两类任务榜上共用同一入口，避免各写一份造成"克隆成功但列表没变"。 */
  async function refreshTaskListAfterMutation() {
    if ($("fileTaskTable")) { await loadFileTasks(); return; }
    await loadTasks();
  }
  window.refreshTaskListAfterMutation = refreshTaskListAfterMutation;

  window.cloneTask = async (id) => {
    const ok = await confirmDialog({
      title: "确认克隆该任务？",
      message: "将复制该任务的全部配置（连接/备份方式/调度/高级选项），生成一个默认停用的副本，核对配置后再启用。",
      confirmText: "克隆",
      danger: false,
    });
    if (!ok) return;
    try {
      const r = await api("POST", `/api/tasks/${id}/clone`);
      toast(r.message || "已克隆", "success");
      await refreshTaskListAfterMutation();
    } catch (e) {
      toast("克隆失败: " + e.message, "danger", 5000);
    }
  };

  window.delTask = async (id) => {
    const ok = await confirmDialog({
      title: "确认删除该任务？",
      message: "将删除该任务及其全部备份记录，此操作不可恢复。"
        + "（若任务正在运行，会先自动发出停止指令）",
      confirmText: "删除",
      danger: true,
    });
    if (!ok) return;
    try {
      await verifyGate((code) =>
        api("DELETE", `/api/tasks/${id}`, code ? { verify_code: code } : undefined));
      toast("已删除"); await refreshTaskListAfterMutation();
    } catch (e) { toast(e.message, "danger"); }
  };
  window.stopTask = async (id) => {
    const ok = await confirmDialog({
      title: "确认停止该备份任务？",
      message: "停止为协作式取消：在传输块边界生效，已传输的断点会保留，"
        + "重新发起备份将从断点续传（不浪费已传字节）。",
      confirmText: "停止任务",
      danger: true,
    });
    if (!ok) return;
    try {
      const r = await api("POST", `/api/tasks/${id}/stop`);
      toast(r.message || "停止指令已发出", "warning");
      await loadTasks();
    } catch (e) { toast(e.message, "danger"); }
  };
  let _liveLogTimer = null;
  window.liveLog = async (id) => {
    // 实时日志弹窗：2.5s 轮询，任务终态后停止轮询
    // BKP.$ 对缺失元素返回万能 Proxy（真值），不能用它判断 DOM 存在与否：
    // 否则动态弹窗永不插入，STX.modal(Proxy) 静默失败 → 点击日志无反应。
    const byId = (x) => document.getElementById(x);
    let modal = byId("liveLogModal");
    if (!modal) {
      document.body.insertAdjacentHTML("beforeend", `
      <dialog class="stx-modal stx-modal--xl" id="liveLogModal">
        
          
            <div class="stx-modal-head">
              <h5 class="stx-modal-title"><i class="bi bi-terminal"></i> 备份实时日志
                <span class="stx-badge stx-badge--warning ms-2" id="liveLogStatus">running</span></h5>
              <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button>
            </div>
            <div class="stx-modal-body">
              <div id="liveLogProgressWrap" style="display:none" class="mb-2">
                <div class="d-flex justify-content-between small text-muted mb-1">
                  <span id="liveLogStage">-</span><span id="liveLogPct">0%</span>
                </div>
                <div class="progress" style="height:8px">
                  <div id="liveLogBar" class="progress-bar progress-bar-striped progress-bar-animated" style="width:0%;background:#0d9488"></div>
                </div>
              </div>
              <pre id="liveLogPre" style="max-height:60vh;overflow:auto;background:#0b1220;color:#d1e3ff;"
                   class="p-3 rounded small font-monospace mb-0">加载中…</pre>
              <div class="small text-muted mt-2">每 2.5 秒自动刷新；任务结束后停止刷新。</div>
            </div>
          
        
      </dialog>`);
      modal = byId("liveLogModal");
      modal.addEventListener("stx:closed", () => {
        if (_liveLogTimer) { clearInterval(_liveLogTimer); _liveLogTimer = null; }
      });
    }
    try {
      STX.modal(modal).show();
    } catch (e) {
      toast("日志弹窗打开失败: " + (e && e.message ? e.message : e), "danger");
      return;
    }
    const pull = async () => {
      try {
        const r = await api("GET", `/api/tasks/${id}/live-log`);
        const badge = byId("liveLogStatus"), pre = byId("liveLogPre");
        if (!badge || !pre) return;
        badge.textContent = r.status;
        badge.className = "badge ms-2 " + (
          r.status === "running" ? "stx-badge--warning" :
          r.status === "success" ? "bg-success" :
          r.status === "cancelled" ? "bg-secondary" : "bg-danger");
        pre.textContent = r.log_tail || "（暂无日志输出）";
        pre.scrollTop = pre.scrollHeight;
        const wrap = byId("liveLogProgressWrap");
        if (wrap) {
          const p = Number(r.progress || 0);
          if (r.status === "running" && p > 0) {
            wrap.style.display = "block";
            byId("liveLogBar").style.width = p + "%";
            byId("liveLogPct").textContent = p + "%";
            byId("liveLogStage").textContent = r.stage || "-";
          } else { wrap.style.display = "none"; }
        }
        if (r.status !== "running" && _liveLogTimer) {
          clearInterval(_liveLogTimer); _liveLogTimer = null;
          await loadTasks();
        }
      } catch (e) {
        const pre2 = byId("liveLogPre");
        if (pre2 && !pre2.textContent.trim()) pre2.textContent = "日志加载失败: " + (e && e.message ? e.message : e) + "（2.5 秒后自动重试）";
      }
    };
    await pull();
    if (_liveLogTimer) clearInterval(_liveLogTimer);
    _liveLogTimer = setInterval(pull, 2500);
  };

  async function initTasks() {
    // 全面防御：任何元素都可能为 null，全部加保护
    try {
      const dbTypeSel = $("t_db_type");
      // 「数据库备份」任务的类型下拉只能是真的数据库类型：
      // file / vm / object_storage / synology 有各自独立入口（文件备份、虚拟机备份、
      // 对象存储备份、NAS 存储），混进这里会让人以为"数据库里能选 NAS"，语义就错了。
      if (dbTypeSel) {
        fillDbTypeSelect(dbTypeSel, ["file", "vm", "object_storage", "synology"]);
      }
      bindTaskFormEvents();
      bindDbPickerEvents();  // 绑定库选择器按钮
      // 任务向导整页化：taskModal 不再是 bootstrap Modal，而是页内区块。
      // 用同签名 dummy 对象接管 show/hide，全部既有调用点（openTaskModal/
      // saveTask/editTask）零改动。
      const modalEl = $("taskModal");
      if (modalEl) {
        taskModal = {
          show: openTaskWizardPage,
          hide: closeTaskWizardPage,
        };
      }
      const saveBtn = $("taskSaveBtn");
      if (saveBtn) saveBtn.onclick = saveTask;
      const wizPrev = $("taskWizPrev");
      if (wizPrev) wizPrev.onclick = () => taskWizGo(-1);
      const wizNext = $("taskWizNext");
      if (wizNext) wizNext.onclick = () => taskWizGo(1);
      // 步骤条可直接跳转（含前进到「确认&提交」使用保存按钮）；前进前校验第 1 步必填
      const wizBar = document.getElementById("taskWizSteps");
      if (wizBar && !wizBar._bound) {
        wizBar._bound = true;
        wizBar.addEventListener("click", (ev) => {
          const item = ev.target.closest(".wiz-step");
          if (!item) return;
          const target = Number(item.dataset.step);
          if (!target || target === taskWizCur) return;
          if (target > taskWizCur && !taskWizValidate(1)) return;
          taskWizShow(target);
        });
      }
      const newBtn = $("newTaskBtn");
      if (newBtn) newBtn.onclick = () => openTaskModal(null);
      try { window.DB_HOSTS = await api("GET", "/api/hosts"); } catch (e) { window.DB_HOSTS = []; }
      if ($("t_ssh_host")) fillSshHostSelect($("t_ssh_host"), window.DB_HOSTS);
      bindCleanupPanel();
    } catch (e) {
      console.error("[initTasks] 错误:", e);
      const box = document.getElementById("jsErrorBox");
      if (box) {
        box.style.display = "block";
        box.textContent = "⚠ initTasks 错误: " + e.message;
      }
    }
    await loadTasks();
  }
  // 页面级刷新
  window.refreshTasks = () => { loadTasks(); };

  // ------------------------- 备份产物定期清理 -------------------------
  // 按每个任务的「备份保留天数 / 保留份数」扫描并清理过期备份产物。
  // 入口按钮：任务列表页工具栏「定期清理」；也可由调度器每日自动执行。
  let cleanupModal = null;

  function _cleanupModal() {
    if (!cleanupModal && window.STX) cleanupModal = STX.modal($("cleanupModal"));
    return cleanupModal;
  }

  function bindCleanupPanel() {
    if ($("cleanupBtn")) $("cleanupBtn").onclick = openCleanupPanel;
    if ($("cl_scan_btn")) $("cl_scan_btn").onclick = () => cleanupPlan();
    if ($("cl_run_btn")) $("cl_run_btn").onclick = cleanupRun;
    if ($("cl_save_btn")) $("cl_save_btn").onclick = cleanupSaveConfig;
    // 一键备份（对标中科热备）：勾选则并行提交勾选任务，未勾选则全部启用任务
    if ($("quickBackupBtn")) {
      $("quickBackupBtn").onclick = () => {
        const ids = Array.from(window.taskSel || []);
        const title = ids.length
          ? `一键备份：立即对勾选的 ${ids.length} 个任务并行执行全量备份？`
          : "一键备份：立即对全部启用任务并行执行全量备份？";
        if (!confirm(title +
            "\n任务将同时提交并行执行队列，可在备份记录页查看进度。")) return;
        apiFetch("/api/tasks/quick-backup", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(ids.length ? { task_ids: ids } : {}),
        }).then(r => {
          if (!r.ok && !r.body) throw new Error(r.error || "HTTP " + r.status);
          const d = r.body || {};
          toast((d.message || "一键备份已触发") +
                (d.triggered === d.total ? "" : `（${d.triggered}/${d.total}）`),
                d.triggered > 0 ? "success" : "warning");
          setTimeout(refreshTasks, 1500);
        }).catch(e => toast("一键备份失败: " + e.message, "danger"));
      };
    }
  }

  function _cleanupParams() {
    const km = Number($("cl_keep_min").value);
    return { keep_min: Number.isFinite(km) ? km : 1 };
  }

  // ---- P0-2 高危操作验证码 ----
  // 用法：await verifyGate((code) => api(..., code ? {...body, verify_code: code} : body))
  // 开关关闭时 action(null) 直接执行（零破坏）；服务端 403 verify_code_required
  // 时取码弹窗二次确认后重试。
  window.verifyGate = async function (action) {
    try { return await action(null); }
    catch (e) {
      if (!(e && e.data && e.data.verify_code_required)) throw e;
    }
    let vc;
    try { vc = await api("GET", "/api/verify-code"); }
    catch (e2) { throw new Error("获取操作验证码失败：" + e2.message); }
    const code = await promptOpVerifyCode(vc.code || "");
    if (!code) throw new Error("已取消操作（未输入验证码）");
    return await action(code);
  };

  function promptOpVerifyCode(displayCode) {
    return new Promise((resolve) => {
      const wrap = document.createElement("dialog");
      wrap.className = "stx-modal stx-modal--sm";
      wrap.innerHTML = `
          <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-shield-lock"></i> 高危操作确认</h3>
            <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
          <div class="stx-modal-body">
            <p class="small text-muted mb-2">该操作影响备份产物或恢复目标，请输入下方验证码确认执行。验证码 5 分钟内有效。</p>
            <div class="text-center mb-3"><span style="font-size:28px;letter-spacing:8px;font-weight:700;font-family:monospace" class="text-primary">${esc(displayCode)}</span></div>
            <input class="stx-input text-center" id="opvc_input" maxlength="4" placeholder="输入 4 位验证码" autocomplete="off">
          </div>
          <footer class="stx-modal-foot">
            <button type="button" class="stx-btn stx-btn--outline" data-close>取消</button>
            <button type="button" class="stx-btn stx-btn--danger-outline" id="opvc_ok">确认执行</button>
          </footer>`;
      document.body.appendChild(wrap);
      const modal = STX.modal(wrap);
      let settled = false;
      const done = (val) => {
        if (settled) return;
        settled = true;
        modal.close();
        setTimeout(() => { try { wrap.remove(); } catch (e) { /* noop */ } }, 400);
        resolve(val);
      };
      wrap.querySelector("#opvc_ok").onclick = () =>
        done((wrap.querySelector("#opvc_input").value || "").trim());
      wrap.querySelector("#opvc_input").addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") done((ev.target.value || "").trim());
      });
      wrap.addEventListener("stx:closed", () => done(null));
      modal.show();
      setTimeout(() => { const inp = wrap.querySelector("#opvc_input"); inp && inp.focus(); }, 300);
    });
  }

  async function openCleanupPanel() {
    const m = _cleanupModal();
    if (!m) { toast("页面尚未就绪，请刷新后重试", "danger"); return; }
    try {
      const d = await api("GET", "/api/backup-cleanup");
      const cfg = d.config || {};
      $("cl_enabled").checked = !!cfg.enabled;
      $("cl_cron").value = cfg.cron || "10 3 * * *";
      $("cl_keep_min").value = (cfg.keep_min === null || cfg.keep_min === undefined) ? 1 : cfg.keep_min;
      $("cl_purge").checked = !!cfg.purge_records;
      const ls = cfg.last_summary || {};
      $("cl_last_run").textContent = cfg.last_run_at
        ? `上次执行：${cfg.last_run_at.slice(0, 16).replace("T", " ")}，清理 ${ls.records ?? 0} 条 / 释放 ${BKP.humanSize(ls.freed_bytes || 0)}`
        : "上次执行：—";
      $("cl_plan_body").innerHTML =
        '<tr><td colspan="6" class="text-muted">正在扫描…</td></tr>';
      $("cl_summary").textContent = "";
      m.show();
      await cleanupPlan();
    } catch (e) {
      console.error("[cleanup] 打开面板失败", e);
      toast("加载清理配置失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  }

  async function cleanupPlan() {
    try {
      const d = await api("POST", "/api/backup-cleanup/preview", _cleanupParams());
      const plans = d.plans || [];
      if (!plans.length) {
        $("cl_plan_body").innerHTML =
          '<tr><td colspan="6" class="text-muted">没有需要清理的备份（所有任务都在保留策略范围内）</td></tr>';
        $("cl_summary").textContent = "";
        return;
      }
      $("cl_plan_body").innerHTML = plans.map((p) => {
        const policy = [];
        if (p.retention_days > 0) policy.push(`保留 ${p.retention_days} 天`);
        if (p.retention_count > 0) policy.push(`保留 ${p.retention_count} 份`);
        return `<tr>
          <td>${esc(p.task_name || ("任务 " + p.task_id))}</td>
          <td>${esc((window.__dbTypeNames || {})[p.db_type] || p.db_type || "-")}</td>
          <td class="small">${esc(policy.join(" / ") || "-")}</td>
          <td>${p.total}</td>
          <td><span class="stx-badge stx-badge--danger">${p.clean_count}</span> <span class="text-muted small">保留 ${p.keep}</span></td>
          <td>${esc(BKP.humanSize(p.free_bytes || 0))}${(p.ghost_bytes ? ` <span class="text-muted small" title="另有 ${BKP.humanSize(p.ghost_bytes)} 的备份产物已不在磁盘（幽灵记录），本次只标记清理">(+${p.items.filter((i) => !i.has_file).length} 条产物已丢失)</span>` : "")}</td>
        </tr>`;
      }).join("");
      const s = d.summary || {};
      const ghost = s.missing_files
        ? `，其中 ${s.missing_files} 条产物已不在磁盘（只标记、不释放空间）` : "";
      $("cl_summary").textContent =
        `共 ${s.tasks || 0} 个任务 / ${s.records || 0} 条待清理 / 可释放 ${BKP.humanSize(s.free_bytes || 0)}${ghost}`;
    } catch (e) {
      console.error("[cleanup] 扫描预览失败", e);
      toast("扫描预览失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  }

  async function cleanupRun() {
    const sum = $("cl_summary").textContent || "";
    if (!confirm("确认立即按保留策略清理过期备份？\n\n" + (sum || "建议先点「扫描预览」确认范围。") +
      "\n\n被清理记录的产物文件会被删除且不可恢复。")) return;
    try {
      const d = await verifyGate((code) => api("POST", "/api/backup-cleanup/run",
        Object.assign({ dry_run: false }, _cleanupParams(),
          { purge_records: !!$("cl_purge").checked }, code ? { verify_code: code } : {})));
      const r = d.report || {};
      toast(`清理完成：${r.tasks} 个任务 / ${r.records} 条记录，删除文件 ${r.deleted_files} 个，释放 ${BKP.humanSize(r.freed_bytes || 0)}`, "success");
      await cleanupPlan();
    } catch (e) {
      console.error("[cleanup] 执行失败", e);
      toast("清理执行失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  }

  async function cleanupSaveConfig() {
    try {
      const d = await api("POST", "/api/backup-cleanup/config", {
        enabled: !!$("cl_enabled").checked,
        cron: $("cl_cron").value,
        keep_min: _cleanupParams().keep_min,
        purge_records: !!$("cl_purge").checked,
      });
      const cfg = d.config || {};
      toast("清理设置已保存" + (cfg.enabled ? `，每日 cron=${cfg.cron} 自动执行` : "，自动清理已关闭"), "success");
    } catch (e) {
      console.error("[cleanup] 保存配置失败", e);
      toast("保存失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  }

  // 批量导入（Excel / CSV）
  // 导入结果必须「看得见」：逐行错误在 toast 里一闪而过等于没有，
  // 这里用弹窗列出错误行号与原因，用户能照着改表格再导一次。
  function showImportReport(title, d) {
    const errs = d.errors || [];
    const names = d.created_names || [];
    const wrap = document.createElement("dialog");
    wrap.className = "stx-modal stx-modal--lg";
    wrap.innerHTML = `
        <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-upload"></i>${esc(title)}</h3>
          <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
        <div class="stx-modal-body">
          <div class="d-flex gap-2 flex-wrap mb-3">
            <span class="stx-badge stx-badge--success-outline">新增 ${d.created || 0}</span>
            <span class="stx-badge stx-badge--neutral">跳过 ${d.skipped || 0}</span>
            <span class="stx-badge ${errs.length ? "stx-badge--danger" : "stx-badge--outline"}">错误 ${errs.length}</span>
          </div>
          ${names.length ? '<div class="small text-muted mb-2">已创建：' + esc(names.slice(0, 10).join("、")) + (names.length > 10 ? ` 等 ${names.length} 个` : "") + "</div>" : ""}
          ${errs.length ? '<div class="stx-alert stx-alert--danger"><div class="stx-alert-body"><b>以下行未导入，请修正表格后重试</b>' +
            '<div style="max-height:280px;overflow:auto;font-size:12px;line-height:1.7">' +
            errs.map((e) => "• " + esc(e)).join("<br>") + "</div></div></div>"
            : '<div class="small text-muted">全部行导入成功。任务默认为「启用」列填写的状态，请到任务列表核对后再执行。</div>'}
        </div>
        <footer class="stx-modal-foot"><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-close>关闭</button></footer>`;
    document.body.appendChild(wrap);
    const modal = STX.modal(wrap);
    wrap.addEventListener("stx:closed", () => setTimeout(() => { try { wrap.remove(); } catch (e) { /* noop */ } }, 400));
    wrap.querySelectorAll("[data-close]").forEach((b) => {
      b.addEventListener("click", (ev) => { ev.preventDefault(); modal.close(); });
    });
    modal.show();
  }
  window.showImportReport = showImportReport;

  window.importTasksCsv = () => {
    const inp = document.createElement("input");
    inp.type = "file"; inp.accept = ".xlsx,.xlsm,.csv";
    inp.onchange = async () => {
      if (!inp.files[0]) return;
      const fd = new FormData(); fd.append("file", inp.files[0]);
      try {
        const res = await fetch("/api/tasks/import", { method: "POST", body: fd });
        const d = await res.json();
        if (!res.ok) { toast(d.error || "导入失败", "danger"); return; }
        showImportReport("数据库备份任务导入结果", d);
        await loadTasks();
      } catch (e) { toast("导入失败: " + e.message, "danger"); }
    };
    inp.click();
  };

  // ------------------------- 备份记录 -------------------------
  // ---- 备份记录「类型」筛选（2026-12-04）----
  // 用户要求：对象存储/网络存储/网络设备/操作系统/虚机平台/容器集群/AI 模型/知识库
  // 的备份记录统一到「备份记录」页按类型查看。这里按 db_type 归组，
  // 兼容历史命名（ai/ai_backup、rag/rag_backup、container/docker/k8s、synology/ndmp）。
  const REC_TYPE_GROUPS = {
    // hdfs 走的是「文件系统/目录」备份语义，放进文件目录；否则它会被算进「库表数据」
    file: ["file", "hdfs"],
    object_storage: ["object_storage"],
    nas: ["synology", "ndmp"],
    netdev: ["netdev"],
    os: ["os"],
    vm: ["vm"],
    container: ["container", "docker", "k8s"],
    ai: ["ai", "ai_backup"],
    rag: ["rag", "rag_backup"],
    // LAN-Free 磁带（san）：历史上不归任何专类，导致记录只能从「全部类型」里翻
    tape: ["san", "tape"],
  };
  // 非「库表数据」的专类集合（含 LAN-Free 磁带 san，它不归任何专类下拉项）
  const REC_SPECIAL_TYPES = (function () {
    const out = ["san"];
    Object.keys(REC_TYPE_GROUPS).forEach((k) =>
      REC_TYPE_GROUPS[k].forEach((x) => out.push(x)));
    return out;
  })();

  function recTypeMatch(r, typeKey) {
    if (!typeKey) return true;
    const dt = String((r && r.db_type) || "").toLowerCase();
    if (typeKey === "db") return REC_SPECIAL_TYPES.indexOf(dt) < 0;
    return (REC_TYPE_GROUPS[typeKey] || []).indexOf(dt) >= 0;
  }
  window.recTypeMatch = recTypeMatch;

  // 异源记录行（操作系统 / 虚机平台 / 网络设备 / AI 模型）的降级渲染。
  // 这些行的主键属于各自的表，不能拿去调 backup_records 的接口（锁定/校验/克隆/
  // 恢复预检/副本…），所以这里只给「去原页」与「恢复入口」，并如实标明来源。
  function renderUnifiedRow(r, no) {
    const srcLabel = r.src_label || "来源页";
    const st = String(r.status || "");
    const sizeTxt = (r.size_human || BKP.humanSize(r.size_bytes || 0) || "-")
      + (r.file_count ? ` · ${r.file_count} ${T("个文件")}` : "");
    const ck = r.checksum
      ? `<code class="small" title="${esc(r.checksum)}">${esc(String(r.checksum).slice(0, 12))}</code>`
      : '<span class="text-muted small">-</span>';
    const acts = [];
    // 各来源的专属动作：所属页面的记录表已全部收敛到本页，所以这里必须保留
    // 各自可用的动作，否则「记录搬过来、事办不了」。
    if (r.source === "os" && st === "success" && r.backup_path) {
      acts.push(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/os-backup?record=${r.id}" title="到操作系统备份页执行整机恢复（已自动选中该记录）">${T("恢复")}</a>`);
    }
    if (r.source === "os") {
      acts.push(`<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="deleteOsRecord(${r.id})" title="删除该条操作系统备份记录（默认只删记录，归档文件保留）"><i class="bi bi-trash"></i></button>`);
    }
    if (r.source === "vm" && st === "success" && r.backup_path) {
      acts.push(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/restore?rp_id=${r.id}&type=vm" title="到统一恢复中心：原位还原 / 克隆为新虚机 / 隔离网络验证">${T("恢复")}</a>`);
    }
    if (r.source === "netdev" && st === "success" && r.backup_path) {
      acts.push(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/netdev?record=${r.id}" title="在线查看该设备的配置文件内容（配置版本比对也在网络设备页）"><i class="bi bi-eye"></i> ${T("查看配置")}</a>`);
      acts.push(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/api/netdev/backups/${r.id}/download" title="下载该设备的配置文件"><i class="bi bi-download"></i> ${T("下载")}</a>`);
    }
    return `<tr>
      <td><input type="checkbox" class="stx-checkbox" disabled title="${T("来自其它记录表，不能参与本页批量操作")}"></td>
      <td>${no}</td>
      <td>${esc(r.biz_label || r.task_name || "-")}</td>
      <td><code>${esc(r.host_ip || "-")}</code></td>
      <td>${esc(r.db_type_display || r.db_type || "-")} <span class="stx-badge stx-badge--outline" title="${T("该记录来自")} ${esc(srcLabel)}">${esc(srcLabel)}</span></td>
      <td>${esc(r.backup_mode_display || "-")}</td>
      <td title="${esc(r.finished_at || "")}">${esc(fmtTime(r.started_at))}</td>
      <td>${esc(fmtDuration(r.duration_sec))}</td>
      <td>${statusBadge(r.status)}${r.verified ? ` <span class="stx-badge stx-badge--success" title="${esc(r.verify_msg || T("已校验"))}">${T("校验✓")}</span>` : ""}</td>
      <td>${esc(sizeTxt)}</td>
      <td>${ck}</td>
      <td class="text-truncate" style="max-width:170px" title="${esc(r.detail || "")}">${esc(r.detail || "-")}</td>
      <td class="text-end">${acts.join(" ")}</td>
    </tr>`;
  }

  // 删除一条操作系统备份记录（操作系统页的记录表已收敛到本页，删除入口保留在这里）。
  // 默认只删记录、保留归档产物——与操作系统页原逻辑一致，避免误删取证材料。
  window.deleteOsRecord = async function (id) {
    if (!confirm(`确认删除这条操作系统备份记录？（只删记录，归档文件保留在磁盘上；如需连产物一起删，请到操作系统备份页处理）`)) return;
    try {
      await api("DELETE", `/api/os-backup/records/${id}`);
      toast("记录已删除", "success");
      loadRecords();
    } catch (e) {
      toast("删除失败: " + (e.message || e), "danger");
    }
  };

  async function loadRecords() {
    const tid = $("filterTask").value;
    const kw = ($("recordSearch")?.value || "").trim();
    const urlParams = new URLSearchParams(location.search);
    const pid = urlParams.get("policy_id");
    // 下钻：/records?type=object_storage 等直接预置类型筛选（只应用一次，
    // 否则用户手动改下拉会被 URL 反复改回去）
    if (!window._recordTypeFromUrl) {
      window._recordTypeFromUrl = true;
      const qType = urlParams.get("type");
      if (qType && $("recordTypeFilter")) $("recordTypeFilter").value = qType;
    }
    const typeKey = ($("recordTypeFilter")?.value || "");
    // 下钻支持：/records?status=failed 直接预置状态筛选。
    // 只应用一次——否则用户把下拉切回「全部状态」触发 loadRecords 时，
    // URL 参数又把它重置回 failed，表现为"筛选清不掉"。
    if (!window._recordStatusFromUrl) {
      window._recordStatusFromUrl = true;
      const qStatus = urlParams.get("status");
      if (qStatus != null && $("recordStatusFilter")) {
        $("recordStatusFilter").value = qStatus;
      }
    }
    const q = [];
    if (tid) q.push("task_id=" + encodeURIComponent(tid));
    if (kw) q.push("keyword=" + encodeURIComponent(kw));
    if (pid) q.push("policy_id=" + encodeURIComponent(pid));
    // 记录来源：操作系统 / 虚机平台 / 网络设备 / AI 模型的记录各在自己的表里，
    // 「全部类型」必须 source=all 才会合并进来（2026-12-04 用户要求：这些记录统一在
    // 「备份记录」一级菜单里看）。其它类型仍只查 backup_records，避免无谓扫四张表。
    const _UNION_TYPES = ["os", "vm", "netdev", "ai"];
    let _src = "backup";
    if (!typeKey) _src = "all";
    else if (_UNION_TYPES.indexOf(typeKey) >= 0) _src = typeKey;
    q.push("source=" + _src);
    const url = "/api/records" + (q.length ? "?" + q.join("&") : "");
    const recs0 = await api("GET", url);
    const stFilter = ($("recordStatusFilter")?.value || "");
    const recs = (stFilter ? recs0.filter((r) => r.status === stFilter) : recs0)
      .filter((r) => recTypeMatch(r, typeKey));
    window.recordSel = window.recordSel || new Set();
    const pg = Pager.slice("records", recs);
    $("recordTable").innerHTML = pg.list.map((r, ri) => {
      // 异源行（操作系统/虚机/网络设备/AI）走降级渲染，不套用 backup_records 的操作按钮
      if (r && r.is_unified) return renderUnifiedRow(r, pg.startNo + ri);
      // CDC 基线（binlog / wal_lsn）
      let cdc = '-';
      if (r.binlog_file && r.binlog_pos) cdc = `<code class="small">${esc(r.binlog_file)}:${r.binlog_pos}</code>`;
      else if (r.wal_lsn) cdc = `<code class="small">${esc(r.wal_lsn)}</code>`;
      // 校验徽章：title 显示本次自动校验的结论原文（L1 校验和 + L2 产物格式探测）
      const verifyBadge = r.verified
        ? `<span class="stx-badge stx-badge--success" title="已自动校验（产物级：sha256 完整性 + 产物格式头探测；不等于真实恢复验证）。结论：${esc(r.verify_msg || '通过')}">校验✓</span>`
        : (r.verify_msg
          ? `<span class="stx-badge stx-badge--warning" title="自动校验未通过：${esc(r.verify_msg)}">未校验</span>`
          : '');
      // 操作按钮（仅 success 状态可恢复）
      const canRestore = (r.status === "success" || r.status === "simulated");
      const dbType = r.db_type || '';
      // PITR 回放按钮仅对 MySQL/MariaDB/PostgreSQL 开放；kingbase/oracle/dameng 本期不支持
      const isMysqlFamily = dbType === 'mysql' || dbType === 'mariadb' || dbType === 'postgresql';
      // PITR：MySQL/PG 走日志回放；Oracle 走 RMAN RESTORE/RECOVER（时间点或 SCN）
      const pitrSupported = isMysqlFamily || dbType === 'oracle';
      const actions = r.backup_path ? [
        `<a class="stx-btn stx-btn--sm stx-btn--outline" href="/api/records/${r.id}/download">下载</a>`,
      ] : [];
      // 文件备份产物支持归档内单文件浏览/下载/校验（对照容灾一体机需求）
      if (r.backup_path && dbType === "file" && !r.quarantined) {
        actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openArchiveModal(${r.id})" title="浏览备份归档内的单个文件：查看/下载/校验 SHA256"><i class="bi bi-folder2-open"></i> 浏览文件</button>`);
      }
      // 通用恢复入口：跳到「数据恢复」页并预选本条记录（对象存储/文件/库表同一通道）。
      // 统一记录目录要能直接办事，否则用户还得去各专页重新找记录（2026-12-04 用户要求）。
      if (canRestore && (r.status === "success" || r.status === "simulated")) {
        actions.unshift(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/restore?record_id=${r.id}" title="到数据恢复页恢复该备份（已预选本条记录）">${T("恢复")}</a>`);
      }
      if (r.status === "failed" || r.status === "error") {
        actions.unshift(`<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="viewRecordLog(${r.id})" title="查看失败详情"><i class="bi bi-exclamation-triangle"></i> 日志</button>`);
      } else if (r.message && r.message.length > 0) {
        actions.unshift(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="viewRecordLog(${r.id})" title="查看详细日志"><i class="bi bi-file-text"></i></button>`);
      }
      if (canRestore) {
        if (r.locked) {
          actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="unlockRecord(${r.id})" title="解除保留锁定（需安全权限并填写原因，留 critical 审计）"><i class="bi bi-unlock"></i></button>`);
        } else {
          actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="lockRecord(${r.id})" title="施加保留锁定（WORM，禁止清理/删除产物）"><i class="bi bi-lock"></i></button>`);
        }
        actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="verifyRecordIntegrity(${r.id})" title="完整性复检：重算 sha256 与基线比对，漂移将触发防勒索隔离"><i class="bi bi-fingerprint"></i></button>`);
        actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runSecurityCheck(${r.id})" title="恢复点安全检测（体积突变/熵值/结构嗅探，启发式，非病毒查杀；结论落库）"><i class="bi bi-shield-check"></i></button>`);
        actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="BKP.runRestorePrecheck(${r.id})" title="恢复预检：先探测产物/完整性/目标端/工具/空间能否支持恢复"><i class="bi bi-clipboard2-check"></i></button>`);
        actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openPoolReplicas(${r.id})" title="副本分布：该备份在两地三中心各池的副本与取回"><i class="bi bi-collection"></i></button>`);
        // 存储副本：备份产物已复制到存储目标（MinIO/S3/SFTP/dedup/NFS…）才显示，
        // 点开可看对象键并从存储取回——本地被清理或磁盘损坏时仍能恢复。
        if (r.remote_copies && String(r.remote_copies) !== "[]") {
          actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openRemoteCopies(${r.id})" title="存储副本：该备份在各存储目标上的对象位置，可一键取回（校验 SHA256）"><i class="bi bi-cloud-check"></i></button>`);
        }
        // 克隆入口挂在记录（文件）下：直达克隆页并预填该记录
        const _cloneable = dbType && ["file", "vm", "object_storage", "synology", "netdev"].indexOf(dbType) < 0;
        if (_cloneable) {
          actions.push(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/clone?record=${r.id}" title="克隆服务：从该备份产物拉起隔离克隆库（VDB）"><i class="bi bi-layers"></i></a>`);
        }
      }
      if (actions.length === 0) actions.push('<span class="text-muted">-</span>');
      if (canRestore && pitrSupported) {
        actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openPitrModal(${r.id}, '${dbType}')" title="${dbType === 'oracle' ? 'Oracle PITR：RMAN 恢复到指定时间点或 SCN（含可恢复性校验 dry-run）' : '任意时间点恢复'}">PITR</button>`);
      }
      if (canRestore && isMysqlFamily) {
        actions.push(`<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openObjectModal(${r.id})" title="表级/对象级精准恢复（从备份产物勾选单表直接恢复）">对象</button>`);
      }
      // 对象存储：对象级细粒度恢复的清单弹窗在对象存储页（记录表已收敛到本页，
      // 这里保留直达入口，打开该记录的归档内对象清单）
      if (r.backup_path && dbType === "object_storage" && !r.quarantined) {
        actions.push(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/object_storage?record=${r.id}" title="打开该备份的归档内对象清单，可按对象细粒度恢复"><i class="bi bi-list-ul"></i> ${T("对象")}</a>`);
      }
      // 容器集群：产物清单（MANIFEST/成员/命名空间）在容器页，记录表收敛后保留直达入口
      if (r.backup_path && ["docker", "container", "k8s"].indexOf(dbType) >= 0) {
        actions.push(`<a class="stx-btn stx-btn--sm stx-btn--outline" href="/container?record=${r.id}" title="查看该备份的产物清单（MANIFEST / 成员 / 命名空间）"><i class="bi bi-list-ul"></i> ${T("明细")}</a>`);
      }
      const secBadge = r.quarantined
        ? '<span class="stx-badge stx-badge--danger" title="已被防勒索隔离：禁止恢复与下载">已隔离</span>'
        : (r.security_level === "suspect"
          ? '<span class="stx-badge stx-badge--warning" title="安全检测发现可疑特征，需人工复核">可疑</span>'
          : (r.locked ? '<span class="stx-badge stx-badge--success" title="保留锁定中：禁止清理/删除">锁定</span>' : ""));
      const checked = window.recordSel.has(r.id) ? " checked" : "";
      // 备份方式（物理/逻辑/自定义/文件…）：物理 vs 逻辑用不同底色区分，
      // 历史记录该列为空时后端按任务配置推断，title 标注“推断”不冒充事实。
      // 备份方式：纯文本（2026-12-04 用户要求去掉背景色/加粗，只用 title 说明来源）
      const _modeTxt = r.backup_mode_display || "-";
      const modeCell = r.backup_mode
        ? `<span title="${r.backup_mode_inferred
          ? '历史记录未单独存备份方式，此处按任务当前配置推断' : '创建记录时落库的实际备份方式'}">${esc(_modeTxt)}</span>`
        : "-";
      return `<tr>
        <td><input type="checkbox" class="stx-checkbox rec-sel" data-id="${r.id}"${checked}></td>
        <td>${pg.startNo + ri}</td>
        <td>${fmtBizCell(r)}</td>
        <td><code>${esc(r.host_ip || "-")}</code></td>
        <td>${esc(r.db_type_display || r.db_type || "-")}</td>
        <td>${modeCell}</td>
        <td>${fmtTime(r.started_at)}</td>
        <td>${esc(fmtDuration(r.duration_sec))}</td>
        <td>${statusBadge(r.status)} ${verifyBadge} ${secBadge}</td>
        <td>${esc(r.size_human || "")}</td>
        <td class="text-truncate" style="max-width:150px" title="${esc(r.checksum || "")}">${esc((r.checksum || "").slice(0, 12) || "-")}</td>
        <td>${cdc}</td>
        <td class="text-end">${actions.join(' ')}</td>
      </tr>`;
    }).join("") ||
      '<tr><td colspan="13" class="text-muted text-center">暂无记录</td></tr>';
    Pager.attach("records", $("recordTable"), pg.page, pg.pages, pg.total, loadRecords);
    const rcnt = $("recordSelCount");
    if (rcnt) rcnt.textContent = "已选 " + window.recordSel.size + " 项";
    const rtb = $("recordTable");
    if (rtb && !rtb._selWired) {
      rtb._selWired = true;
      rtb.addEventListener("change", (ev) => {
        const cb = ev.target.closest(".rec-sel");
        if (!cb) return;
        const id = Number(cb.dataset.id);
        if (cb.checked) window.recordSel.add(id);
        else window.recordSel.delete(id);
        if (rcnt) rcnt.textContent = "已选 " + window.recordSel.size + " 项";
      });
    }
    const rhead = $("recordSelAll");
    if (rhead && !rhead._wired) {
      rhead._wired = true;
      rhead.addEventListener("change", () => {
        document.querySelectorAll("#recordTable .rec-sel").forEach((cb) => {
          const id = Number(cb.dataset.id);
          if (rhead.checked) window.recordSel.add(id);
          else window.recordSel.delete(id);
          cb.checked = rhead.checked;
        });
        if (rcnt) rcnt.textContent = "已选 " + window.recordSel.size + " 项";
      });
    }
    const rsf = $("recordStatusFilter");
    if (rsf && !rsf._wired) {
      rsf._wired = true;
      rsf.addEventListener("change", () => {
        // 用户手动改筛选：清掉下钻带来的 ?status=，避免刷新后被重新覆盖
        try {
          const u = new URL(location.href);
          if (u.searchParams.has("status")) {
            u.searchParams.delete("status");
            history.replaceState(null, "", u.pathname + (u.search || "") + u.hash);
          }
        } catch (e) { /* 老浏览器忽略 */ }
        window._recordStatusFromUrl = true;
        loadRecords();
      });
    }
  }

  // ===== 备份日志查看 =====
  let recordLogModal = null;

  // Docker 路径透明化：容器内路径显示宿主机映射/未挂载风险（核心平台诉求：
  // 「容器里备份成功、宿主机找不到文件」必须在 UI 里直接讲清楚）
  window.renderPathHint = async (p) => {
    const el = document.getElementById("rl_path_hint");
    if (!el) return;
    el.classList.add("d-none");
    if (!p) return;
    try {
      const j = await api("GET", "/api/path-info?p=" + encodeURIComponent(p));
      if (!j || !j.success || !j.hint) return;
      el.textContent = j.hint;
      el.className = "small mt-1 " + (j.level === "danger"
        ? "text-danger fw-bold" : "text-muted");
      el.classList.remove("d-none");
    } catch (e) { /* 提示失败不影响弹窗 */ }
  };
  window.viewRecordLog = async (id) => {
    try {
      const r = await api("GET", `/api/records/${id}`);
      if (!r || r.error) { toast("记录不存在", "danger"); return; }
      $("rl_task").textContent = window._taskNames?.[r.task_id] || r.task_id;
      $("rl_backup_type").textContent = r.backup_type_display || r.backup_type || "-";
      $("rl_db_type").textContent = r.db_type_display || r.db_type || "-";
      $("rl_status").innerHTML = statusBadge(r.status);
      $("rl_size").textContent = r.size_human || "0 B";
      $("rl_started_at").textContent = fmtTime(r.started_at) || "-";
      $("rl_finished_at").textContent = fmtTime(r.finished_at) || "-";
      // 错误/结果信息（关键）：失败时显示红色标题
      const msg = r.message || "(无 message 字段)";
      const msgEl = $("rl_message");
      msgEl.textContent = msg;
      // 失败时给 message 区域加红色背景
      if (r.status === "failed" || r.status === "error") {
        msgEl.classList.add("border-danger");
        msgEl.style.backgroundColor = "#fef2f2";
      } else {
        msgEl.classList.remove("border-danger");
        msgEl.style.backgroundColor = "#f8f9fa";
      }
      $("rl_backup_path").textContent = r.backup_path || "(无)";
      renderPathHint(r.backup_path);
      $("rl_checksum").textContent = r.checksum || "-";
      // CDC 基线
      let cdc = "-";
      if (r.binlog_file && r.binlog_pos) cdc = `${r.binlog_file}:${r.binlog_pos}`;
      else if (r.wal_lsn) cdc = r.wal_lsn;
      $("rl_cdc").textContent = cdc;
      $("rl_duration").textContent = r.duration_sec ? fmtDuration(r.duration_sec) : "-";
      if (!document.getElementById("recordLogModal")) {
        toast("日志详情弹窗未加载，请刷新页面后重试", "danger");
        return;
      }
      if (!recordLogModal) {
        recordLogModal = STX.modal(document.getElementById("recordLogModal"));
      }
      recordLogModal.show();
    } catch (e) {
      toast("加载日志失败: " + e.message, "danger");
    }
  };

  // ---- 防勒索：保留锁定 / 解锁 / 完整性复检 ----
  window.lockRecord = async (id) => {
    const reason = prompt(`对备份记录 ${id} 施加保留锁定（默认永久）？\n请填写原因（可留空）：`);
    if (reason === null) return;
    try {
      const r = await api("POST", `/api/records/${id}/lock`,
        { days: 0, reason: reason || "" });
      toast(`已锁定：写保护 ${r.write_protected || 0} 个文件` +
        (r.fs_immutable ? "，内核 immutable 已生效" : ""));
      await loadRecords();
    } catch (e) { toast("锁定失败: " + e.message, "danger"); }
  };
  window.unlockRecord = async (id) => {
    const reason = prompt(`解除记录 ${id} 的保留锁定？\n这是抗勒索关键闸门，请填写原因（审计必填）：`);
    if (!reason || !reason.trim()) return;
    try {
      await api("POST", `/api/records/${id}/unlock`, { reason });
      toast("已解除保留锁定（已留 critical 审计）");
      await loadRecords();
    } catch (e) { toast("解锁失败: " + e.message, "danger"); }
  };
  window.verifyRecordIntegrity = async (id) => {
    try {
      const r = await api("POST", `/api/records/${id}/verify-integrity`, {});
      const drift = r.status === "drift";
      toast(`完整性复检：${r.message || r.status}` +
        (drift ? "（已触发防勒索隔离与告警）" : ""),
        drift ? "danger" : "success");
      await loadRecords();
    } catch (e) { toast("复检失败: " + e.message, "danger"); }
  };

  // ---- 恢复点安全检测（启发式：体积/熵值/结构，非病毒查杀）----
  let secModal;
  // ---- 存储副本：查看远端副本位置 + 从存储取回（本地删了也能恢复）----
  window.openRemoteCopies = async (id) => {
    let res;
    try {
      res = await api("GET", `/api/records/${id}/remote-copies`);
    } catch (e) { toast("查询副本失败: " + e.message, "danger"); return; }
    const copies = res.copies || [];
    const localTip = res.local_exists
      ? `<span class="text-success fw-semibold">本地产物在位</span>
         <div class="small text-muted font-code text-break mt-1">${esc(res.local_path || "")}</div>`
      : (copies.length
        ? `<span class="text-danger fw-semibold">本地产物已不在</span>
           <span class="small text-muted">（恢复时平台会自动从下列副本取回并校验；也可手动取回）</span>`
        : `<span class="text-danger fw-semibold">本地产物已不在，且无远端副本</span>
           <span class="small text-muted">（备份时未启用存储目标，或复制失败）</span>`);
    const rows = copies.length ? copies.map((c) => {
      const st = !c.target_exists
        ? '<span class="stx-badge stx-badge--neutral">目标已删除</span>'
        : (!c.target_enabled
          ? '<span class="stx-badge stx-badge--warning">已停用</span>'
          : '<span class="stx-badge stx-badge--success">可用</span>');
      const disabled = (c.target_exists && c.target_enabled) ? "" : "disabled";
      return `<tr>
        <td class="small">${esc(c.target_name || "-")}</td>
        <td><span class="stx-badge stx-badge--outline">${esc(c.type || "-")}</span></td>
        <td class="small font-code text-break" style="max-width:320px">${esc(c.object_key || "-")}</td>
        <td class="small">${c.size ? BKP.humanSize(c.size) : "-"}</td>
        <td class="small">${fmtTime(c.at)}</td>
        <td>${st}</td>
        <td><button class="stx-btn stx-btn--sm stx-btn--outline" ${disabled}
             onclick="fetchFromStorage(${id}, ${c.target_id})">
             <i class="bi bi-cloud-arrow-down me-1"></i>取回</button></td>
      </tr>`;
    }).join("") : `<tr><td colspan="7" class="text-center text-muted py-3">
        没有远端副本。到「存储管理」新增并启用存储目标后，新的备份会自动复制过去。</td></tr>`;
    const html = `
      <dialog class="stx-modal stx-modal--xl" id="remoteCopiesModal">
            <div class="stx-modal-head">
              <h3 class="stx-modal-title">存储副本（记录 ${id}）</h3>
              <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button>
            </div>
            <div class="stx-modal-body">
              <div class="mb-3">${localTip}</div>
              <table class="stx-table stx-table--compact align-middle mb-2">
                <thead><tr>
                  <th>存储目标</th><th>类型</th><th>对象键</th><th>大小</th>
                  <th>复制时间</th><th>状态</th><th>操作</th>
                </tr></thead>
                <tbody>${rows}</tbody>
              </table>
              <div class="stx-alert stx-alert--info small py-2 mb-0">
                <i class="bi bi-info-circle me-1"></i>
                取回会把对象下载到 <code>BACKUP_ROOT/fetched/</code> 并核对 SHA256，
                校验一致才算成功；恢复流程在本地找不到产物时也会自动走这条通道。
              </div>
              <div id="remoteCopiesMsg" class="small mt-2"></div>
            </div>
      </dialog>`;
    document.getElementById("remoteCopiesModal")?.remove();
    document.body.insertAdjacentHTML("beforeend", html);
    STX.modal(document.getElementById("remoteCopiesModal")).show();
  };

  window.fetchFromStorage = async (recId, targetId) => {
    const box = document.getElementById("remoteCopiesMsg");
    if (box) box.innerHTML = '<span class="text-muted">取回中…（大文件可能需要一段时间）</span>';
    try {
      const r = await api("POST", `/api/records/${recId}/fetch-from-storage`,
        { target_id: targetId });
      const okMsg = r.checksum_match
        ? `<span class="text-success">已从「${esc(r.target_name || "")}」取回并校验通过：</span>`
        : `<span class="text-warning">已取回（记录无校验基线，未比对）：</span>`;
      if (box) box.innerHTML = okMsg +
        ` <span class="font-code text-break">${esc(r.path || "")}</span>
           <span class="text-muted">（${BKP.humanSize(r.size || 0)}）</span>`;
      toast("取回成功", "success");
    } catch (e) {
      const detail = (e.data && e.data.details) ? "；" + e.data.details.join("；") : "";
      if (box) box.innerHTML = `<span class="text-danger">取回失败：${esc(e.message)}${esc(detail)}</span>`;
      toast("取回失败：" + e.message, "danger");
    }
  };

  window.runSecurityCheck = async (id) => {
    toast("安全检测中…", "secondary");
    let res;
    try {
      res = await api("POST", `/api/records/${id}/security-check`);
    } catch (e) {
      toast("安全检测失败: " + e.message, "danger");
      return;
    }
    const badge = {
      clean: '<span class="stx-badge stx-badge--success">未发现异常</span>',
      suspect: '<span class="stx-badge stx-badge--danger">发现可疑特征</span>',
      unknown: '<span class="stx-badge stx-badge--neutral">无法判定</span>',
    }[res.level] || esc(res.level);
    const rows = (res.checks || []).map((c) => {
      const b = {
        clean: '<span class="stx-badge stx-badge--success">正常</span>',
        suspect: '<span class="stx-badge stx-badge--danger">可疑</span>',
        unknown: '<span class="stx-badge stx-badge--neutral">不判定</span>',
      }[c.level] || esc(c.level);
      return `<tr><td>${esc(c.item)}</td><td>${b}</td><td class="small">${esc(c.message)}</td></tr>`;
    }).join("");
    const html = `
      <dialog class="stx-modal stx-modal--lg" id="secCheckModal">
            <div class="stx-modal-head">
              <h3 class="stx-modal-title">恢复点安全检测（记录 ${id}）${badge}</h3>
              <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button>
            </div>
            <div class="stx-modal-body">
              <div class="stx-alert stx-alert--warning small mb-2 py-2">
                启发式检测（体积突变 / 熵值 / 结构嗅探）。离线环境无病毒库，<b>不做病毒查杀</b>；
                「可疑」仅提示风险并留审计日志，不拦截恢复——是否信任该恢复点请结合业务判断。
              </div>
              <table class="stx-table stx-table--compact small mb-0">
                <thead><tr><th>检测项</th><th>结果</th><th>说明</th></tr></thead>
                <tbody>${rows}</tbody>
              </table>
            </div>
      </dialog>`;
    document.getElementById("secCheckModal")?.remove();
    document.body.insertAdjacentHTML("beforeend", html);
    secModal = STX.modal(document.getElementById("secCheckModal"));
    secModal.show();
  };

  // ---- PITR / 对象级 / 克隆 模态框 ----
  let pitrModal, objectModal, cloneModal;

  // 加载 SSH 主机到下拉框
  async function fillPitrObjectHostSelects() {
    let hosts = [];
    try { hosts = await api("GET", "/api/hosts"); } catch (e) { hosts = []; }
    const opts = '<option value="">— 选择已纳管 SSH 主机 —</option>' +
      hosts.map(h => `<option value="${esc(h.host_key)}">${esc(h.name || h.host_key)} (${esc(h.hostname)}:${esc(h.port || 22)})</option>`).join("");
    if ($("pitr_target_host")) $("pitr_target_host").innerHTML = opts;
    if ($("object_target_host")) $("object_target_host").innerHTML = opts;
  }
  window.fillPitrObjectHostSelects = fillPitrObjectHostSelects;

  // 解析目标主机：支持纳管主机 + 4 字段直接输入（IP/端口/用户/密码）
  function _resolveTargetHost(modalPrefix) {
    const sel = $(modalPrefix + "_target_host").value;
    const directHost = $(modalPrefix + "_direct_host") ? $(modalPrefix + "_direct_host").value.trim() : "";
    if (directHost) {
      // 直接输入模式：收集所有 4 个字段
      return {
        mode: "direct",
        host: directHost,
        port: Number($(modalPrefix + "_direct_port").value) || 22,
        user: $(modalPrefix + "_direct_user").value.trim() || "root",
        password: $(modalPrefix + "_direct_password").value || "",
      };
    }
    if (sel) return { mode: "managed", host_key: sel };
    return null;
  }

  window.openPitrModal = (id, dbType) => {
    const rid = $("pitr_record_id");
    rid.value = id;
    rid.dataset.dbType = dbType || "";
    const isOra = String(dbType || "") === "oracle";
    // Oracle 专属控件（SCN / 仅校验 / 破坏性确认）按库型显隐
    document.querySelectorAll("#pitrModal .ora-only").forEach((el) => {
      el.style.display = isOra ? "" : "none";
    });
    if ($("pitr_until_scn")) $("pitr_until_scn").value = "";
    if ($("pitr_dryrun")) $("pitr_dryrun").checked = true;
    if ($("pitr_confirm")) $("pitr_confirm").checked = false;
    if ($("pitrHint")) {
      $("pitrHint").innerHTML = isOra
        ? '<small>Oracle PITR：<strong>RMAN RESTORE/RECOVER</strong> 到指定时间点或 SCN。默认勾选「仅校验」= 只执行 <code>RESTORE DATABASE VALIDATE</code>（不停库），用于上线前确认备份与归档链是否足够；取消勾选才会真正回退整库。</small>'
        : 'PITR 流程：<strong>全量恢复</strong> + 调用 <code>mysqlbinlog</code> replay 到目标时间';
    }
    $("pitr_target_time").value = new Date().toISOString().slice(0, 16);
    $("pitr_target_host").value = "";
    $("pitr_direct_host").value = ""; $("pitr_direct_port").value = "22";
    $("pitr_direct_user").value = "root"; $("pitr_direct_password").value = "";
    $("pitr_target_db").value = "";
    fillPitrObjectHostSelects();
    pitrModal.show();
  };

  // ---- 备份归档单文件浏览/下载/校验（文件备份 tar.gz）----
  let archiveModal;
  window.openArchiveModal = async (recordId) => {
    const html = `
      <dialog class="stx-modal stx-modal--xl" id="archiveModal">
            <div class="stx-modal-head">
              <h3 class="stx-modal-title"><i class="bi bi-folder2-open"></i>备份归档文件浏览（记录 ${recordId}）</h3>
              <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button>
            </div>
            <div class="stx-modal-body">
              <div class="d-flex align-items-center gap-2 mb-2">
                <input type="text" class="stx-input stx-input--sm" id="archivePrefix" placeholder="按目录筛选，如 docs/">
                <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="loadArchiveFiles(${recordId})">筛选</button>
                <span class="text-muted small" id="archiveCount"></span>
              </div>
              <div class="row" style="min-height:240px">
                <div class="col-md-5"><select class="stx-select" id="archiveFileList" size="14" onchange="previewArchiveFile(${recordId})"></select></div>
                <div class="col-md-7">
                  <div class="d-flex gap-2 mb-2">
                    <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="downloadArchiveFile(${recordId})"><i class="bi bi-download me-1"></i>下载</button>
                    <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="verifyArchiveFile(${recordId})"><i class="bi bi-fingerprint me-1"></i>校验 SHA256</button>
                  </div>
                  <pre id="archivePreview" class="bg-light p-2 small" style="max-height:360px;overflow:auto">选择左侧文件以预览内容（二进制以 Base64 显示）</pre>
                  <div id="archiveVerify" class="small mt-2"></div>
                </div>
              </div>
            </div>
      </dialog>`;
    document.getElementById("archiveModal")?.remove();
    document.body.insertAdjacentHTML("beforeend", html);
    archiveModal = STX.modal(document.getElementById("archiveModal"));
    archiveModal.show();
    await loadArchiveFiles(recordId);
  };

  window.loadArchiveFiles = async (recordId) => {
    const prefix = ($("archivePrefix")?.value || "").trim();
    const sel = $("archiveFileList");
    if (!sel) return;
    sel.innerHTML = "";
    try {
      const d = await api("GET", `/api/records/${recordId}/archive/files?prefix=${encodeURIComponent(prefix)}`);
      (d.files || []).forEach((f) => {
        const opt = document.createElement("option");
        opt.value = f.name;
        opt.textContent = `${f.name} (${f.size} B)`;
        sel.appendChild(opt);
      });
      if ($("archiveCount")) $("archiveCount").textContent = `共 ${d.total || 0} 个文件`;
    } catch (e) {
      toast("加载归档失败: " + (e.message || e), "danger");
    }
  };

  window.previewArchiveFile = async (recordId) => {
    const name = $("archiveFileList")?.value;
    if (!name) return;
    const pre = $("archivePreview");
    if (pre) pre.textContent = "读取中…";
    try {
      const d = await api("GET", `/api/records/${recordId}/archive/file?path=${encodeURIComponent(name)}`);
      if (pre) pre.textContent = d.truncated
        ? `[仅预览前 ${d.content_b64.length} 字节 base64，文件较大]\n` + d.content_b64.slice(0, 2000)
        : (d.encoding === "base64" ? d.content_b64 : d.content);
      if ($("archiveVerify")) $("archiveVerify").textContent = `SHA256: ${d.sha256 || "(截断未计算)"}`;
    } catch (e) {
      if (pre) pre.textContent = "读取失败: " + (e.message || e);
    }
  };

  window.downloadArchiveFile = (recordId) => {
    const name = $("archiveFileList")?.value;
    if (!name) { toast("请先选择文件", "warning"); return; }
    location.href = `/api/records/${recordId}/archive/download?path=${encodeURIComponent(name)}`;
  };

  window.verifyArchiveFile = async (recordId) => {
    const name = $("archiveFileList")?.value;
    if (!name) { toast("请先选择文件", "warning"); return; }
    const box = $("archiveVerify");
    if (box) box.textContent = "校验中…";
    try {
      const d = await api("GET", `/api/records/${recordId}/archive/verify?path=${encodeURIComponent(name)}`);
      if (box) box.innerHTML = `SHA256: <code>${esc(d.sha256)}</code> · 大小 ${d.size} B`
        + (d.match === true ? ' · <span class="text-success">与期望值一致</span>'
          : d.match === false ? ' · <span class="text-danger">与期望值不一致</span>' : '');
    } catch (e) {
      if (box) box.textContent = "校验失败: " + (e.message || e);
    }
  };

  window.openObjectModal = (id) => {
    $("object_record_id").value = id;
    $("object_name").value = "";
    $("object_target_host").value = "";
    $("object_direct_host").value = ""; $("object_direct_port").value = "22";
    $("object_direct_user").value = "root"; $("object_direct_password").value = "";
    $("object_target_db").value = "";
    fillPitrObjectHostSelects();
    objectModal.show();
    _loadObjectTableList(id);
  };

  // P0-1：拉取产物表清单（tar/单库 dump 切片目录），渲染多选
  async function _loadObjectTableList(recordId) {
    const box = $("object_table_list");
    if (!box) return;
    box.innerHTML = '<div class="text-muted">正在扫描产物表清单…</div>';
    try {
      const rows = await api("GET", `/api/records/${recordId}/tables`);
      const tables = (rows || []).filter((r) => r.obj_type === "TABLE");
      if (!tables.length) {
        box.innerHTML = '<div class="text-muted">未能识别产物内表清单（可手填对象名走旧通道）</div>';
        return;
      }
      box.innerHTML = tables.map((t) => {
        const val = t.schema ? `${t.schema}.${t.obj_name}` : t.obj_name;
        const label = t.schema ? `${t.schema}.${t.obj_name}` : t.obj_name;
        return `<label class="stx-check" for="otc_${esc(val)}"><input class="obj-table-cb" type="checkbox" value="${esc(val)}" id="otc_${esc(val)}">${esc(label)}</label>`;
      }).join("") + '<div class="text-muted mt-1">共 ' + tables.length + " 张表</div>";
    } catch (e) {
      box.innerHTML = '<div class="text-danger">表清单加载失败: ' + esc(e.message) + "</div>";
    }
  }

  $("pitrAddHostBtn").onclick = () => { window.open("/file_backup", "_blank"); };
  $("objectAddHostBtn").onclick = () => { window.open("/file_backup", "_blank"); };

  $("pitrSubmitBtn").onclick = async () => {
    const id = $("pitr_record_id").value;
    const dbType = String(($("pitr_record_id").dataset || {}).dbType || "");
    if (dbType === "oracle") {
      const scn = ($("pitr_until_scn") ? $("pitr_until_scn").value : "").trim();
      const target_time = $("pitr_target_time").value;
      const dry = !!($("pitr_dryrun") && $("pitr_dryrun").checked);
      if (!scn && !target_time) {
        toast("Oracle PITR 需要「目标时间」或「SCN」至少一个", "warning"); return;
      }
      if (!dry && !($("pitr_confirm") && $("pitr_confirm").checked)) {
        toast("破坏性回退必须勾选「我确认执行破坏性回退」", "warning"); return;
      }
      pitrModal.close();
      const body = { record_id: Number(id), dry_run: dry, confirm: !dry };
      if (scn) body.until_scn = Number(scn); else body.target_time = target_time;
      try {
        const r = await verifyGate((code) => api("POST", "/api/restores/pitr",
          code ? Object.assign({}, body, { verify_code: code }) : body));
        toast(r.message || (r.success ? "PITR 完成" : "PITR 失败"),
              r.success ? "success" : "danger");
      } catch (e) { toast("Oracle PITR 失败: " + e.message, "danger"); }
      return;
    }
    const target_time = $("pitr_target_time").value;
    if (!target_time) { toast("请选择目标时间", "warning"); return; }
    const target = _resolveTargetHost("pitr");
    if (!target) { toast("请选择目标主机或直接输入 IP/账号/密码", "warning"); return; }
    pitrModal.close();
    try {
      const r = await api("POST", "/api/restores/pitr", {
        record_id: Number(id), target_time: target_time,
        target_host: target,
        target_db: $("pitr_target_db").value,
      });
      toast(r.message || (r.ok ? "PITR 成功" : "PITR 失败"), r.ok ? "success" : "danger");
      if (r.needs_manual_step || r.skipped_replay) console.warn("PITR 详情:", r);
    } catch (e) { toast("PITR 失败: " + e.message, "danger"); }
  };

  // 表改名映射：单表直接填新表名；多表用「源表=新表」逗号分隔。
  function _parseTableRenames(raw, picked) {
    const s = String(raw || "").trim();
    if (!s) return {};
    if (/[=:]/.test(s)) {
      const out = {};
      s.split(/[,，;；\n]/).forEach((part) => {
        const m = part.trim().split(/[=:]/);
        if (m.length >= 2 && m[0].trim() && m[1].trim()) {
          out[m[0].trim().split(".").pop()] = m[1].trim();
        }
      });
      if (!Object.keys(out).length) {
        toast("表改名格式应为「源表=新表」，多表用逗号分隔", "warning");
        return null;
      }
      return out;
    }
    if (picked.length === 1) {
      return { [String(picked[0]).split(".").pop()]: s };
    }
    toast("多表改名请写成「源表=新表,源表2=新表2」", "warning");
    return null;
  }

  $("objectSubmitBtn").onclick = async () => {
    const id = $("object_record_id").value;
    // P0-1：勾选了表 → 统一恢复通道（/api/restores，切片+审计+验证码闸）
    const picked = Array.from(document.querySelectorAll("#object_table_list .obj-table-cb:checked"))
      .map((cb) => cb.value);
    const target = _resolveTargetHost("object");
    if (!target) { toast("请选择目标主机或直接输入 IP/账号/密码", "warning"); return; }
    if (picked.length) {
      const renames = _parseTableRenames(
        ($("object_table_renames") || {}).value, picked);
      if (renames === null) return;
      const body = { record_id: Number(id), tables: picked,
        target_db: ($("object_target_db").value || "").trim(),
        table_renames: renames };
      if (target.mode === "managed") body.target_host_id = Number(target.host_key);
      else {
        body.target_host = `${target.user}@${target.host}:${target.port}`;
        body.target_host_user = target.user;
        body.target_host_password = target.password;
      }
      objectModal.close();
      toast("表级恢复已提交…");
      try {
        const r = await verifyGate((code) =>
          api("POST", "/api/restores", code ? Object.assign({}, body, { verify_code: code }) : body)) || {};
        const st = String(r.status || "");
        toast((st === "failed" ? "表级恢复失败：" : "表级恢复完成：")
          + (r.message || ""), st === "failed" ? "danger" : "success", 6000);
      } catch (e) { toast("表级恢复失败: " + e.message, "danger"); }
      return;
    }
    // 未勾选：手填对象名走旧通道（兼容保留）
    const name = $("object_name").value;
    if (!name) { toast("请勾选要恢复的表，或手填对象名", "warning"); return; }
    objectModal.close();
    try {
      const r = await api("POST", "/api/restores/object", {
        record_id: Number(id), object_name: name,
        target_host: target,
        target_db: $("object_target_db").value,
      });
      toast(r.message || (r.ok ? "对象恢复成功" : "对象恢复失败"), r.ok ? "success" : "danger");
    } catch (e) { toast("对象恢复失败: " + e.message, "danger"); }
  };

  $("cloneSubmitBtn").onclick = async () => {
    const id = $("clone_record_id").value;
    const name = $("clone_name").value;
    if (!name) { toast("请输入实例名", "warning"); return; }
    cloneModal.close();
    try {
      const r = await api("POST", "/api/vdb/clone", {
        record_id: Number(id), name: name,
        ttl_hours: Number($("clone_ttl").value) || 24,
        note: $("clone_note").value,
      });
      toast(r.message || (r.ok ? "克隆成功" : "克隆失败"), r.ok ? "success" : "danger");
      if (r.ok) setTimeout(() => loadVdbs(), 500);
    } catch (e) { toast("克隆失败: " + e.message, "danger"); }
  };

  // 类型下拉显示各来源真实条数（操作系统(6) / 虚机平台(1)…）。
  // 目的：这些来源的记录在各自页面的表里，用户在本页选了类型看到空表就会以为功能没做。
  async function decorateRecordTypeCounts() {
    const sel = $("recordTypeFilter");
    if (!sel) return;
    let counts = null;
    try { counts = await api("GET", "/api/records/source-counts"); } catch (e) { return; }
    if (!counts) return;
    Array.prototype.forEach.call(sel.options, (opt) => {
      const src = opt.value;
      if (!src || src === "db") return;
      if (!(src in counts)) return;
      if (!opt.dataset.base) opt.dataset.base = opt.textContent;
      const n = Number(counts[src] || 0);
      opt.textContent = n > 0 ? `${opt.dataset.base} (${n})` : opt.dataset.base;
    });
  }

  async function initRecords() {
    const tasks = await api("GET", "/api/tasks");
    window._taskNames = Object.fromEntries(tasks.map((t) => [t.id, t.name]));
    window._recordDbTypes = Object.fromEntries(tasks.map((t) => [t.id, t.db_type]));
    $("filterTask").innerHTML = '<option value="">全部任务</option>' +
      tasks.map((t) => `<option value="${t.id}">${esc(t.name)}</option>`).join("");
    // 初始化模态框（直接用 getElementById，避免被 Proxy 替换后传给 Bootstrap）
    const pitrEl = document.getElementById("pitrModal");
    const objectEl = document.getElementById("objectModal");
    const cloneEl = document.getElementById("cloneModal");
    if (pitrEl) pitrModal = STX.modal(pitrEl);
    if (objectEl) objectModal = STX.modal(objectEl);
    if (cloneEl) cloneModal = STX.modal(cloneEl);
    $("filterTask").onchange = loadRecords;
    const rtSel = $("recordTypeFilter");
    if (rtSel) rtSel.onchange = loadRecords;
    decorateRecordTypeCounts();
    const rsEl = $("recordSearch");
    if (rsEl) rsEl.addEventListener("input", () => {
      clearTimeout(window._recSearchTimer);
      window._recSearchTimer = setTimeout(loadRecords, 300);
    });

    // 保护策略下钻：若 URL 携带 policy_id，显示过滤条并禁用任务下拉框
    const urlParams = new URLSearchParams(location.search);
    const pid = urlParams.get("policy_id");
    if (pid) {
      try {
        const pol = await api("GET", "/api/policy/" + pid);
        const bar = $("policyFilterBar");
        const nameEl = $("policyFilterName");
        if (bar && nameEl) {
          nameEl.textContent = (pol.name || ("策略 " + pid)) + "（共 " + (pol.bound_task_count || 0) + " 个任务）";
          bar.classList.remove("d-none");
        }
        $("filterTask").disabled = true;
      } catch (e) {
        toast("加载保护策略信息失败: " + e.message, "danger");
      }
    }
    await loadRecords();

    window.clearPolicyFilter = function () {
      const url = new URL(location.href);
      url.searchParams.delete("policy_id");
      history.replaceState({}, "", url);
      $("filterTask").disabled = false;
      const bar = $("policyFilterBar");
      if (bar) bar.classList.add("d-none");
      loadRecords();
    };
  }
  window.refreshRecords = () => { loadRecords(); };
  window.exportRecords = (fmt) => { window.open("/api/records/export?format=" + (fmt || "csv"), "_blank"); };

  // ------------------------- 数据恢复 -------------------------
  /**
   * 恢复数据量单元格：两个口径并列，缺一不猜。
   * - 实测口径：恢复完成后到目标库实测（体积/表数/行数，行数为统计估算值）；
   * - 产物口径：本次恢复所用备份产物的落盘体积（压缩后）。
   */
  function restoreVolumeTitle(r) {
    const base = T("恢复数据量：实测=恢复后目标库统计（体积/表数/行数，行数为统计估算值）；产物=备份文件落盘体积（压缩后）");
    const note = r && r.restored_measure_note ? ("；" + r.restored_measure_note) : "";
    return base + note;
  }
  function restoreVolumeText(r) {
    const has = (v) => v !== undefined && v !== null && v !== "";
    const measured = has(r.restored_tables) || has(r.restored_rows) || has(r.restored_size_human);
    if (measured) {
      const parts = [];
      if (has(r.restored_size_human)) parts.push(r.restored_size_human);
      if (has(r.restored_tables)) parts.push(r.restored_tables + " 表");
      if (has(r.restored_rows)) parts.push(r.restored_rows + " 行");
      return "实测 " + (parts.length ? parts.join(" · ") : "-");
    }
    const art = (r.restore_size_human && r.restore_size_human !== "-") ? r.restore_size_human : "";
    return art ? ("产物 " + art) : "";
  }
  function restoreVolumeCell(r) {
    const text = restoreVolumeText(r);
    return `<td title="${esc(restoreVolumeTitle(r))}">${esc(text || "-")}</td>`;
  }
  /**
   * 渲染恢复记录表。
   * @param {number} highlightId 需要高亮的恢复记录 ID（本次刚提交的记录），0 表示不高亮。
   */
  async function loadRestores(highlightId) {
    const rs = await api("GET", "/api/restores");
    const hl = Number(highlightId || 0);
    const pg = Pager.slice("restoreList", rs);
    $("restoreTable").innerHTML = pg.list.map((r, ri) => {
      const cls = (hl && Number(r.id) === hl) ? ' class="restore-row-new"' : "";
      // 收编为统一 fmtBizCell：R2 回退与 #id 语义只维护一处；
      // 同时修复此处原内联拼装把 #id 渲染成「恢复记录 ID」的历史缺陷（现为任务 ID）
      return `<tr${cls}>
        <td>${pg.startNo + ri}</td><td>${r.record_id}</td>
        <td>${fmtBizCell(r)}</td>
        <td>${esc(r.db_type_display || r.db_type || "-")}</td>
        <td>${fmtTime(r.backup_started_at)}</td>
        ${restoreVolumeCell(r)}
        <td>${esc(r.target_host || "-")}</td><td>${esc(r.target_db || "-")}</td>
        <td>${fmtTime(r.started_at)}</td><td>${statusBadge(r.status)}</td>
        <td>${esc(r.operator || "-")}</td><td>${esc(r.message || "")}</td>
      </tr>`;
    }).join("") ||
      '<tr><td colspan="12" class="text-muted text-center">暂无恢复记录</td></tr>';
    Pager.attach("restoreList", $("restoreTable"), pg.page, pg.pages, pg.total, () => loadRestores(highlightId));
  }

  // ------------------------- VDB 测试库管理 -------------------------
  async function loadVdbs() {
    const vdbs = await api("GET", "/api/vdb");
    const pgv = Pager.slice("vdbs", vdbs);
    $("vdbTable").innerHTML = pgv.list.map((v, vi) => {
      const conn = `${v.username || 'root'}@${v.host || '127.0.0.1'}:${v.port || 3306}/${v.database_name || ''}`;
      const expiresIn = v.expires_at ? Math.max(0, Math.floor((new Date(v.expires_at) - new Date()) / 1000 / 3600)) : null;
      const expiresBadge = expiresIn === null ? '-' :
        expiresIn <= 0 ? '<span class="stx-badge stx-badge--danger">已过期</span>' :
        expiresIn < 24 ? `<span class="stx-badge stx-badge--warning">${expiresIn}h 后过期</span>` :
        `<span class="stx-badge stx-badge--neutral">${expiresIn}h 后过期</span>`;
      const statusBadge = v.status === "ready" ? '<span class="stx-badge stx-badge--success">运行中</span>'
                        : v.status === "creating" ? '<span class="stx-badge stx-badge--info">创建中</span>'
                        : v.status === "error" ? '<span class="stx-badge stx-badge--danger">异常</span>'
                        : `<span class="stx-badge stx-badge--neutral">${esc(v.status)}</span>`;
      return `<tr>
        <td>${pgv.startNo + vi}</td>
        <td><code>${esc(v.name)}</code></td>
        <td>${esc((window.__dbTypeNames || {})[v.db_type] || v.db_type)}</td>
        <td>${v.source_record_id ? ("备份记录 " + v.source_record_id) : '-'}</td>
        <td>${v.port || '-'}</td>
        <td><code class="small">${esc(conn)}</code></td>
        <td>${statusBadge}</td>
        <td>${fmtTime(v.created_at)}</td>
        <td>${v.expires_at || '-'} ${expiresBadge}</td>
        <td class="text-end">
          <button class="stx-btn stx-btn--sm stx-btn--outline me-1" onclick="openVdbSnapshots(${v.id}, ${JSON.stringify(v.name || '')})" title="快照">
            <i class="bi bi-camera"></i></button>
          <button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="dropVdb(${v.id})">删除</button>
        </td>
      </tr>`;
    }).join("") || '<tr><td colspan="10" class="text-muted text-center">暂无 VDB，请到【备份记录】页克隆</td></tr>';
    Pager.attach("vdbs", $("vdbTable"), pgv.page, pgv.pages, pgv.total, loadVdbs);
  }

  // ------------------------- VDB 快照（实例维度） -------------------------
  var vdbSnapId = null;
  const SNAP_KIND_LABEL = { native: "标准备份产物", logical: "数据级快照" };

  window.openVdbSnapshots = function (id, name) {
    vdbSnapId = id;
    $("vdbSnapLabel").textContent = name || ("快照 " + id);
    $("vdbSnapName").value = "";
    STX.modal($("vdbSnapModal")).show();
    loadVdbSnapshots();
  };

  async function loadVdbSnapshots() {
    if (!vdbSnapId) return;
    let rows = [];
    try {
      rows = await api("GET", "/api/vdb/" + vdbSnapId + "/snapshots");
    } catch (e) {
      toast("加载快照失败: " + e.message, "danger");
      return;
    }
    rows = rows || [];
    $("vdbSnapTable").innerHTML = rows.map((s, i) => {
      const kind = SNAP_KIND_LABEL[s.snap_kind] || (s.snap_kind || "-");
      const kb = (s.size_bytes || 0) / 1024;
      const size = kb > 1024 ? (kb / 1024).toFixed(1) + " MB"
        : (s.size_bytes ? kb.toFixed(1) + " KB" : "-");
      const note = s.note ? `<div class="small text-muted">${esc(s.note)}</div>` : "";
      return `<tr>
        <td>${i + 1}</td>
        <td><b class="small">${esc(s.name || "")}</b>${note}</td>
        <td><span class="stx-badge ${s.snap_kind ==="native" ? "badge-ok" : "bg-secondary"}">${esc(kind)}</span></td>
        <td>${s.table_count || 0}</td>
        <td>${size}</td>
        <td class="small text-muted">${fmtTime(s.created_at)}</td>
        <td class="text-end">
          <button class="stx-btn stx-btn--sm stx-btn--outline me-1" onclick="rollbackVdbSnap(${vdbSnapId}, ${s.id})" title="把 VDB 回滚到该快照点（需操作验证）">
            <i class="bi bi-arrow-counterclockwise"></i></button>
          <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="purgeVdbSnap(${vdbSnapId}, ${s.id})" title="清理产物文件">
            <i class="bi bi-trash"></i></button>
        </td>
      </tr>`;
    }).join("") || '<tr><td colspan="7" class="text-muted text-center">暂无快照</td></tr>';
  }

  window.rollbackVdbSnap = async function (vdbId, snapId) {
    const ok = await confirmDialog({
      title: "恢复 VDB 快照",
      message: "确认把该 VDB 回滚到快照 " + snapId + "？快照之后的变更将被清除（建议先为当前状态建快照）。",
      confirmText: "恢复", danger: true
    });
    if (!ok) return;
    try {
      const r = await verifyGate((code) =>
        api("POST", `/api/vdb/${vdbId}/snapshots/${snapId}/rollback`,
          code ? { verify_code: code } : {}));
      toast("已回滚：" + (r.message || "完成"), "success");
      await loadVdbSnapshots();
    } catch (e) { toast(e.message, "danger", 7000); }
  };

  window.purgeVdbSnap = async function (vdbId, snapId) {
    const ok = await confirmDialog({
      title: "清理快照产物",
      message: "将物理删除该快照的产物文件（元数据与审计记录保留）。确认？",
      confirmText: "清理", danger: true
    });
    if (!ok) return;
    try {
      const r = await api("POST", `/api/vdb/${vdbId}/snapshots/${snapId}/purge`, {});
      toast(r.ok ? "产物已清理" : "清理未完成", r.ok ? "success" : "warning");
      await loadVdbSnapshots();
    } catch (e) { toast(e.message, "danger"); }
  };

  async function createVdbSnap() {
    if (!vdbSnapId) return;
    const kind = $("vdbSnapKind").value;
    const name = ($("vdbSnapName").value || "").trim();
    const btn = $("vdbSnapCreate");
    btn.disabled = true;
    try {
      const r = await api("POST", "/api/vdb/" + vdbSnapId + "/snapshots",
        { name: name, kind: kind });
      const s = r.snapshot || {};
      toast("快照已创建：" + (s.snap_kind === "native" ? "标准备份产物" : "数据级快照"),
        "success");
      $("vdbSnapName").value = "";
      await loadVdbSnapshots();
    } catch (e) {
      toast("创建快照失败: " + e.message, "danger", 7000);
    } finally {
      btn.disabled = false;
    }
  }

  window.dropVdb = async (id) => {
    const ok = await confirmDialog({title:"确认销毁测试库",message:"将立即删除该测试库实例（不可恢复），确认？",confirmText:"删除",danger:true});
    if (!ok) return;
    try {
      const r = await api("DELETE", `/api/vdb/${id}`);
      toast(r.message || (r.ok ? "已删除" : "删除失败"), r.ok ? "success" : "warning");
      await loadVdbs();
    } catch (e) { toast(e.message, "danger"); }
  };
  window.loadVdbs = loadVdbs;

  async function initVdb() {
    await loadVdbs();
    const cb = $("vdbSnapCreate");
    const rb = $("vdbSnapRefresh");
    if (cb && !cb.dataset.bound) {
      cb.dataset.bound = "1";
      cb.addEventListener("click", createVdbSnap);
    }
    if (rb && !rb.dataset.bound) {
      rb.dataset.bound = "1";
      rb.addEventListener("click", loadVdbSnapshots);
    }
  }

  async function initRestore() {
    if (window.RestoreCenter) return window.RestoreCenter.init();
    // 加载所有备份记录 + 任务信息 + SSH 纳管主机
    // /api/records/enriched 不下发 storage_tier / checksum，额外拉一次 /api/records 补齐
    // （两者同源于 backup_records，按 id 建索引即可，无需改后端）
    const [recs, tasks, hosts] = await Promise.all([
      api("GET", "/api/records/enriched"),
      api("GET", "/api/tasks"),
      api("GET", "/api/hosts"),
    ]);
    let rawRecords = [];
    try { rawRecords = await api("GET", "/api/records"); } catch (e) { rawRecords = []; }
    window.RESTORE_RAW = Object.fromEntries((rawRecords || []).map(r => [r.id, r]));
    window.RESTORE_HOSTS = hosts;
    window.RESTORE_TASKS = Object.fromEntries(tasks.map(t => [t.id, t]));
    // 过滤成功的记录
    const ok = recs.filter((r) => r.status === "success" || r.status === "simulated");
    window.RESTORE_RECORDS = ok;
    // 更新统计（三类互不相交：数据库 / 文件 / 对象存储）
    const isFile = r => r.db_type === 'file';
    const isObj = r => r.db_type === 'object_storage';
    const dbCount = ok.filter(r => !isFile(r) && !isObj(r)).length;
    const fileCount = ok.filter(isFile).length;
    const objCount = ok.filter(isObj).length;
    if ($("r_db_count")) $("r_db_count").textContent = dbCount;
    if ($("r_file_count")) $("r_file_count").textContent = fileCount;
    if ($("r_obj_count")) $("r_obj_count").textContent = objCount;

    // 填充纳管主机下拉
    const hostOpts = '<option value="">— 选择已纳管 SSH 主机 —</option>' +
      hosts.map(h => `<option value="${h.id}">${esc(h.name||h.host_key)} (${esc(h.hostname)}:${h.port||22})</option>`).join("");
    if ($("r_db_target_host_sel")) $("r_db_target_host_sel").innerHTML = hostOpts;
    if ($("r_file_target_host_sel")) $("r_file_target_host_sel").innerHTML = hostOpts;

    // 填充记录下拉
    renderRestoreRecords();
    onRestoreTypeChange();

    // 记录页/预检弹窗「去恢复」跳转携带 record_id：切到对应类型并选中该记录
    const wantId = Number(new URLSearchParams(location.search).get("record_id") || 0);
    const wantRec = wantId
      ? (window.RESTORE_RECORDS || []).find(r => Number(r.id) === wantId)
      : null;
    if (wantRec) {
      const wantType = wantRec.db_type === "file" ? "file"
        : (wantRec.db_type === "object_storage" ? "obj" : "db");
      const radio = document.querySelector(`input[name="r_type"][value="${wantType}"]`);
      if (radio) radio.checked = true;
      onRestoreTypeChange();
      if ($("r_record")) $("r_record").value = String(wantId);
      onRecordChange();
      const sec = document.getElementById("r_sec2");
      if (sec && sec.scrollIntoView) sec.scrollIntoView({ behavior: "smooth", block: "center" });
    }

    $("restoreForm").onsubmit = null; // 清除旧绑定
    $("restoreForm").onsubmit = (e) => {
      e.preventDefault();
      submitRestore();
    };
    await loadRestores();
  }

  // ===== 提交恢复 =====
  async function submitRestore() {
    const recordId = Number($("r_record").value);
    if (!recordId) { toast("请选择备份记录", "warning"); return; }
    const recType = document.querySelector('input[name="r_type"]:checked')?.value || 'db';

    // 重置上一次的结果状态条
    const resultBar = $("r_result_bar");
    if (resultBar && resultBar.classList) resultBar.classList.add("d-none");

    const body = { record_id: recordId, operator: ($("r_operator")?.value || "").trim() };

    if (recType === 'file') {
      // ---- 文件恢复：总是需要目标主机 + 目标目录 ----
      const dir = ($("r_target_dir")?.value || "").trim();
      if (!dir) { toast("请输入目标恢复目录", "warning"); return; }
      body.target_db = dir;

      const th = _resolveRestoreHost("r_file");
      if (!th) { toast("请选择纳管主机或直接输入 IP/端口/用户/密码", "warning"); return; }
      if (th.mode === "managed") {
        body.target_host_id = Number(th.host_key);
      } else {
        // 直接输入模式：构建 target_host 字符串 + 密码透传
        body.target_host = `${th.user}@${th.host}:${th.port}`;
        body.target_host_user = th.user;
        body.target_host_password = th.password;
      }
    } else if (recType === 'obj') {
      // ---- 对象存储恢复：目标是"桶 + 前缀"，与主机/目录无关 ----
      const bucket = ($("r_obj_bucket")?.value || "").trim();
      if (bucket) body.target_bucket = bucket;   // 留空=回写源桶
      const prefix = ($("r_obj_prefix")?.value || "").trim();
      if (prefix) body.target_prefix = prefix;
      body.overwrite = $("r_obj_overwrite")?.value || "if_newer";
      body.apply_deleted = !!($("r_obj_apply_deleted")?.checked);
      const keys = ($("r_obj_keys")?.value || "").trim();
      if (keys) body.restore_keys = keys;        // 颗粒级：只回放这些 key
    } else {
      // ---- 数据库恢复：分"恢复到源任务"和"跨主机恢复" ----
      const mode = document.querySelector('input[name="r_mode"]:checked')?.value || 'same';
      if (mode === "same") {
        // 恢复到源任务，目标库可选
        const tdb = ($("r_target_db_same")?.value || "").trim();
        body.target_db = tdb;
        // 目标库留空 = 引擎按源库名原位覆盖恢复（生产库会被直接覆盖，不可撤销）。
        // 必须让用户显式确认一次，后端也会要求 confirm_same_db 才放行。
        if (!tdb) {
          const okSame = await confirmDialog({
            title: "未指定目标库：将原位覆盖源库",
            message: "未填写目标库时，本次恢复会按源库名原位覆盖，现有数据将被覆盖且不可撤销。如需保留现网数据，请填写一个不同的目标库名。",
            confirmText: "确认覆盖恢复",
            danger: true,
          });
          if (!okSame) return;
          body.confirm_same_db = true;
        }
        // 达梦 PITR：物理备份集 + 时点（留空=恢复到最新）
        const tt = ($("r_target_time")?.value || "").trim();
        if (tt) body.target_time = tt;
      } else {
        // 跨主机恢复
        const dbName = ($("r_target_db_remote")?.value || "").trim();
        body.target_db = dbName;
        const th = _resolveRestoreHost("r_db");
        if (!th) { toast("请选择纳管主机或直接输入 IP/端口/用户/密码", "warning"); return; }
        if (th.mode === "managed") {
          body.target_host_id = Number(th.host_key);
        } else {
          body.target_host = `${th.user}@${th.host}:${th.port}`;
          body.target_host_user = th.user;
          body.target_host_password = th.password;
        }
      }
    }

    // 提交即禁用按钮 + 显示不确定态进度条，避免重复提交
    const btn = $("r_submit_btn");
    const oldHtml = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>恢复中…';
    const prog = $("r_progress_wrap");
    if (prog && prog.classList) prog.classList.remove("d-none");
    $("r_progress_text").textContent = "正在提交恢复请求，请勿关闭页面…";

    try {
      // POST /api/restores 同步执行并回传整条 restore_records 行（含 id / status / message）
      // P0-2：开关开启时先返回 403 要求验证码，弹窗确认后携带 verify_code 重试
      const r = await verifyGate((code) =>
        api("POST", "/api/restores", code ? Object.assign({}, body, { verify_code: code }) : body)) || {};
      const newId = Number(r.id || 0);
      const st = String(r.status || "");
      const okMsg = r.message || "恢复任务已提交，结果见下方恢复记录表";
      const barType = st === "failed" ? "danger" : st === "simulated" ? "warning" : "success";
      const prefix = st === "failed" ? "恢复失败：" : st === "simulated" ? "[仿真] " : "恢复完成：";
      // 恢复成功后把实测的恢复数据量一并透出（实测口径优先，缺则退产物口径）
      const _vol = restoreVolumeText(r);
      const volSuffix = (_vol && st !== "failed") ? ("，恢复数据量 " + _vol) : "";
      toast(prefix + okMsg + volSuffix, barType === "danger" ? "danger" : "success", 6000);
      restoreResultBar(barType, prefix + okMsg + (newId ? "（恢复记录 " + newId + "）" : "") + volSuffix);
      if (resultBar && resultBar.classList) resultBar.classList.remove("d-none");
      await loadRestores(newId);
    } catch (e2) {
      // 防勒索安全门拒绝：给出风险明细，并允许管理员显式二次确认强制恢复
      if (e2 && e2.data && e2.data.security_blocked) {
        const reasons = (e2.data.reasons || []).join("\n- ");
        const ok = confirm(
          "恢复安全门拒绝\n\n" + (e2.data.error || "") + "\n\n" +
          (reasons ? "风险项：\n- " + reasons + "\n\n" : "") +
          "仅在你已确认该产物未被勒索加密、且确实需要恢复时选择「确定」。\n" +
          "继续将留 critical 审计并推送安全告警。是否强制恢复？");
        if (!ok) {
          toast("已取消恢复（产物仍处于安全拦截状态）", "secondary");
        } else {
          try {
            const forced = Object.assign({}, body, {
              force_unsafe_restore: true, confirm_unsafe: true });
            const r2 = await verifyGate((code) =>
              api("POST", "/api/restores",
                code ? Object.assign({}, forced, { verify_code: code }) : forced)) || {};
            toast("强制恢复已提交（已留 critical 审计）", "warning", 6000);
            restoreResultBar("warning", "强制恢复：" + (r2.message || r2.status || "已提交"));
            if (resultBar && resultBar.classList) resultBar.classList.remove("d-none");
            await loadRestores(Number(r2.id || 0));
          } catch (e3) {
            toast("强制恢复失败: " + e3.message, "danger");
            restoreResultBar("danger", "恢复失败：" + e3.message);
            if (resultBar && resultBar.classList) resultBar.classList.remove("d-none");
          }
        }
      } else if (e2 && e2.data && e2.data.precheck) {
        // 恢复前自动预检拦截（P0-3）：弹完整预检报告（阻断项一目了然）
        toast(e2.message, "danger", 6000);
        restoreResultBar("danger", "恢复预检未通过，已拦截本次恢复");
        if (resultBar && resultBar.classList) resultBar.classList.remove("d-none");
        if (window.BKP && typeof window.BKP.renderPrecheckModal === "function") {
          window.BKP.renderPrecheckModal(
            '恢复前校验 <span class="stx-badge stx-badge--danger fs-6">未通过，已拦截</span>',
            e2.data.precheck);
        }
      } else {
        toast(e2.message, "danger");
        restoreResultBar("danger", "恢复失败：" + e2.message);
        if (resultBar && resultBar.classList) resultBar.classList.remove("d-none");
      }
    } finally {
      btn.disabled = false;
      btn.innerHTML = oldHtml;
      if (prog && prog.classList) prog.classList.add("d-none");
    }
  }

  // 解析目标主机（恢复页专用）：优先直接输入，回退到纳管主机下拉
  function _resolveRestoreHost(prefix) {
    const sel = $(prefix + "_target_host_sel");
    const selVal = sel ? sel.value : "";
    const directHost = ($(prefix + "_direct_host")?.value || "").trim();
    if (directHost) {
      return {
        mode: "direct",
        host: directHost,
        port: Number($(prefix + "_direct_port")?.value) || 22,
        user: ($(prefix + "_direct_user")?.value || "").trim() || "root",
        password: $(prefix + "_direct_password")?.value || "",
      };
    }
    if (selVal) return { mode: "managed", host_key: selVal };
    return null;
  }

  // 渲染备份记录下拉（带类型过滤 + 关键字搜索）
  function renderRestoreRecords() {
    const records = window.RESTORE_RECORDS || [];
    const recType = document.querySelector('input[name="r_type"]:checked')?.value || 'db';
    // 统一搜索：业务系统名称 / IP 合并为一个搜索框，二者任一匹配即可
    const search = ($("r_search")?.value || "").toLowerCase().trim();
    // 按类型过滤
    let filtered = records.filter(r => {
      const t = r.db_type;
      if (recType === 'db') return t !== 'file' && t !== 'object_storage';
      if (recType === 'file') return t === 'file';
      if (recType === 'obj') return t === 'object_storage';
      return true;
    });
    // 按关键字过滤（业务系统 / IP，使用后端归一化后的 host_ip，避免「本地」被吞）
    if (search) {
      filtered = filtered.filter(r => {
        const name = (r.biz_label || "").toLowerCase();
        const ip = (r.host_ip || "").toLowerCase();
        return name.includes(search) || ip.includes(search);
      });
    }
    const html = filtered.length === 0
      ? '<option value="">无可用备份记录</option>'
      : filtered.map(r => `<option value="${r.id}">${fmtRecordLabel(r)}</option>`).join("");
    if ($("r_record")) $("r_record").innerHTML = html;
  }

  window.filterRestoreRecords = renderRestoreRecords;

  // 切换备份类型（数据库 ↔ 文件 ↔ 对象存储）
  window.onRestoreTypeChange = () => {
    const recType = document.querySelector('input[name="r_type"]:checked')?.value || 'db';
    const show = (id, on) => { if ($(id)) $(id).style.display = on ? "" : "none"; };
    // 先全部收起，再按类型展开——三类目标参数互不通用（主机目录 / 桶前缀）
    show("r_mode_db_row", false);
    show("r_db_same_row", false);
    show("r_db_remote_row", false);
    show("r_file_row", false);
    show("r_obj_row", false);
    if (recType === 'db') {
      show("r_mode_db_row", true);
      onRestoreModeChange(); // 刷新 isSame/isRemote
    } else if (recType === 'file') {
      show("r_file_row", true);
    } else if (recType === 'obj') {
      show("r_obj_row", true);
    }
    renderRestoreRecords();
    onRecordChange();
  };

  // 切换恢复模式（仅在数据库类型时有效）
  window.onRestoreModeChange = () => {
    const mode = document.querySelector('input[name="r_mode"]:checked')?.value || 'same';
    if (mode === "same") {
      if ($("r_db_same_row")) $("r_db_same_row").style.display = "";
      if ($("r_db_remote_row")) $("r_db_remote_row").style.display = "none";
    } else {
      if ($("r_db_same_row")) $("r_db_same_row").style.display = "none";
      if ($("r_db_remote_row")) $("r_db_remote_row").style.display = "";
    }
  };

  // 存储层展示映射（backup_records.storage_tier: local | minio | s3 | multi）
  const RESTORE_TIER_LABELS = {
    local: "L1 本地", minio: "L2 热数据 (MinIO)", s3: "L3 冷归档 (S3)", multi: "多层副本",
  };

  /** 人类可读大小。0 / 缺失时返回 "-"。 */
  function restoreSize(bytes) {
    const v = Number(bytes || 0);
    if (v <= 0) return "-";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0, x = v;
    while (x >= 1024 && i < units.length - 1) { x /= 1024; i += 1; }
    return (i === 0 ? String(x) : x.toFixed(2)) + " " + units[i];
  }

  /** 选中记录后以卡片展示 5 项关键信息（任务名 / 时间 / 大小 / 校验状态 / 存储层）。 */
  window.onRecordChange = () => {
    const row = $("r_record_info_row");
    const id = Number($("r_record")?.value);
    if (!id) { if (row) row.style.display = "none"; return; }
    const rec = (window.RESTORE_RECORDS || []).find(x => x.id === id);
    if (!rec) { if (row) row.style.display = "none"; return; }

    const raw = (window.RESTORE_RAW || {})[id] || {};
    // 直接使用后端归一化后的 host_ip（规则 R1），不再用正则二次提取——
    // 旧正则只匹配 IPv4，会把「本地」类任务显示为空（P1-1）。
    const ip = rec.host_ip || "-";

    // 四要素对齐：业务系统 + 备份类型 badge（已移除备份方式 badge）
    $("rs_title").innerHTML = esc(rec.biz_label || "未知任务") +
      ' <span class="stx-badge stx-badge--neutral">' + esc(rec.db_type_display || rec.db_type || "-") + '</span>';

    // 校验状态：verified=1 已校验；有 checksum 但未校验 → 未校验；两者皆无 → 无校验和
    const verified = Number(rec.verified || raw.verified || 0) === 1;
    const hasChecksum = !!(raw.checksum || "");
    const vmsg = rec.verify_msg || raw.verify_msg || "";
    $("rs_verified").innerHTML = verified
      ? '<span class="stx-badge badge-ok" title="' + esc(vmsg) + '"><i class="bi bi-shield-check"></i> 已校验</span>'
      : (hasChecksum
        ? '<span class="stx-badge badge-sim" title="' + esc(vmsg) + '"><i class="bi bi-shield-exclamation"></i> 未校验</span>'
        : '<span class="stx-badge stx-badge--neutral"><i class="bi bi-shield-slash"></i> 无校验和</span>');

    $("rs_time").textContent = fmtTime(rec.started_at);
    $("rs_size").textContent = raw.size_human || restoreSize(rec.size_bytes || raw.size_bytes);
    const tier = String(raw.storage_tier || "local");
    $("rs_tier").textContent = RESTORE_TIER_LABELS[tier] || tier;
    $("rs_source").innerHTML = '<code>' + esc(ip || "-") + '</code>' +
      (rec.source_db ? " / " + esc(rec.source_db) : "");
    $("rs_recno").innerHTML = '<code>' + rec.id + '</code>';

    if (row) row.style.display = "";
  };

  /** 结果状态条：type = success | danger | warning。 */
  function restoreResultBar(type, msg) {
    const bar = $("r_result_bar");
    if (!bar || !bar.classList) return;
    bar.className = "alert py-2 mt-3 alert-" + (type === "success" ? "success" : type === "danger" ? "danger" : "warning");
    const icon = type === "success" ? "bi-check-circle-fill"
      : type === "danger" ? "bi-x-circle-fill" : "bi-exclamation-triangle-fill";
    bar.innerHTML = '<i class="bi ' + icon + ' me-1"></i>' + esc(msg);
  }

  window.loadRestoreForm = async () => { await initRestore(); };
  // restore.html 的表单内联 onsubmit="submitRestore()" 需要全局可解析；
  // 此前只有 IIFE 内绑定生效，一旦 initRestore 的首次请求失败（会话过期等），
  // 内联处理器就保留生效 → 点「执行恢复」报 submitRestore is not defined。
  window.submitRestore = submitRestore;

  // ------------------------- 系统设置 -------------------------
  async function initSettings() {
    const sched = await api("GET", "/api/scheduler");
    $("schedInfo").innerHTML = `状态：<b>${sched.running ? "运行中" : "已停止"}</b>　任务数：<b>${sched.jobs.length}</b>` +
      (sched.jobs || []).map((j) =>
        `<div class="text-muted">${esc(j.id)}　下次：${esc(j.next_run || "-")}</div>`).join("");
    $("metaInfo").innerHTML =
      `演示模式 DEMO_MODE：<b>${esc(META.demo_mode)}</b><br>` +
      `调度启用：<b>${META.scheduler_enabled}</b><br>` +
      `支持数据库：${META.db_types.map((t) => esc(META.display_names[t] || t)).join("、")}`;
    $("reloadSchedBtn").onclick = async () => {
      await api("POST", "/api/scheduler/reload");
      toast("调度已重新加载");
      initSettings();
    };
    // 系统日志已迁出到独立菜单「系统日志」页面（/logs）
    // 此处不再加载日志，设置页与日志完全解耦

    // 通知配置
    try {
      const nc = await api("GET", "/api/notify-config");
      $("n_enabled").checked = !!nc.enabled;
      $("n_on_success").checked = !!nc.on_success;
      $("n_on_failure").checked = !!nc.on_failure;
      const email = (nc.channels || []).find((c) => c.type === "email") || {};
      $("n_smtp_host").value = email.smtp_host || "";
      $("n_smtp_port").value = email.smtp_port || 25;
      $("n_smtp_user").value = email.smtp_user || "";
      $("n_from_addr").value = email.from_addr || "";
      $("n_to").value = (email.to || []).join(", ");
      $("n_use_tls").checked = !!email.use_tls;
      // 短信渠道（通用 HTTP 网关）
      const sms = (nc.channels || []).find((c) => c.type === "sms") || {};
      $("n_sms_url").value = sms.gateway_url || "";
      $("n_sms_method").value = (sms.method || "GET").toUpperCase();
      $("n_sms_phones").value = Array.isArray(sms.phones) ? sms.phones.join(", ") : (sms.phones || "");
      $("n_sms_params").value = sms.params ? JSON.stringify(sms.params) : "";
      $("n_sms_headers").value = sms.headers ? JSON.stringify(sms.headers) : "";
      // 密码字段提示：已保存 vs 正在修改
      const pwInput = $("n_smtp_password");
      const pwStatus = $("n_pw_status");
      const hasSavedPw = email.smtp_host && email.smtp_user;
      if (pwStatus) {
        pwStatus.textContent = hasSavedPw
          ? "已保存（页面不回显明文，留在 DB 加密）"
          : "尚未保存";
      }
      if (pwInput && pwStatus) {
        pwInput.addEventListener("input", () => {
          if (pwInput.value) {
            pwStatus.textContent = "已修改，保存后生效";
            pwStatus.classList.remove("text-muted");
            pwStatus.classList.add("text-warning");
          } else if (hasSavedPw) {
            pwStatus.textContent = "已保存（页面不回显明文，留在 DB 加密）";
            pwStatus.classList.remove("text-warning");
            pwStatus.classList.add("text-muted");
          }
        });
      }
      const _collectNotifyChannels = () => {
        const channels = [{
          type: "email",
          smtp_host: $("n_smtp_host").value,
          smtp_port: Number($("n_smtp_port").value || 25),
          smtp_user: $("n_smtp_user").value,
          smtp_password: $("n_smtp_password").value,
          from_addr: $("n_from_addr").value,
          to: $("n_to").value,
          use_tls: $("n_use_tls").checked,
        }];
        // 短信渠道：填了网关地址才提交（避免空渠道覆盖已存配置）
        const smsUrl = $("n_sms_url").value.trim();
        if (smsUrl) {
          const _pj = (id) => {
            const v = $(id).value.trim();
            if (!v) return {};
            try { return JSON.parse(v); }
            catch (e) { throw new Error("短信参数/请求头 JSON 格式错误: " + e.message); }
          };
          channels.push({
            type: "sms",
            gateway_url: smsUrl,
            method: $("n_sms_method").value,
            phones: $("n_sms_phones").value,
            params: _pj("n_sms_params"),
            headers: _pj("n_sms_headers"),
          });
        }
        return channels;
      };
      $("saveNotifyBtn").onclick = async () => {
        try {
          const data = {
            enabled: $("n_enabled").checked,
            on_success: $("n_on_success").checked,
            on_failure: $("n_on_failure").checked,
            channels: _collectNotifyChannels(),
          };
          await api("POST", "/api/notify-config", data);
          toast("通知配置已保存");
        } catch (e) { toast(e.message, "danger"); }
      };
      // 发送测试邮件
      const testBtn = $("testNotifyBtn");
      if (testBtn) {
        testBtn.onclick = async () => {
          const host = $("n_smtp_host").value.trim();
          const user = $("n_smtp_user").value.trim();
          const to = $("n_to").value.trim();
          const pw = $("n_smtp_password").value;
          const smsUrl = $("n_sms_url").value.trim();
          const hasEmail = host && user && to;
          const hasSms = !!smsUrl;
          if (!hasEmail && !hasSms) {
            toast("请先填写邮件（SMTP 主机/用户/收件人）或短信（网关 URL+手机号）配置", "warning");
            return;
          }
          if (hasEmail && (!host.includes(".") || /\s/.test(host))) {
            toast("SMTP 主机格式不对，应为 smtp.xxx.com 形式（不是邮箱地址）", "warning");
            return;
          }
          testBtn.disabled = true;
          const oldText = testBtn.innerHTML;
          testBtn.innerHTML = '<i class="bi bi-hourglass-split"></i> 发送中...';
          try {
            // 先把当前表单内容存一次（确保后端拿到的是用户当前填的）
            await api("POST", "/api/notify-config", {
              enabled: $("n_enabled").checked,
              on_success: $("n_on_success").checked,
              on_failure: $("n_on_failure").checked,
              channels: _collectNotifyChannels(),
            });
            const r = await api("POST", "/api/notify-config/test", {});
            if (r.ok) {
              const per = (r.results || []).map((x) =>
                x.type + (x.ok ? " ✓" : " ✗")).join(" / ");
              toast((r.message || "测试通知已发送") + (per ? "  [" + per + "]" : ""),
                "success", 8000);
            } else {
              toast("发送失败: " + (r.error || r.message || "未知错误"), "danger", 10000);
            }
          } catch (e) {
            const msg = (e && e.message) ? e.message : "发送失败";
            toast("发送失败: " + msg, "danger", 8000);
          } finally {
            testBtn.disabled = false;
            testBtn.innerHTML = oldText;
          }
        };
      }
    } catch (e) { /* 忽略加载失败 */ }

    // AI 预测告警配置
    try {
      const aiCfg = await api("GET", "/api/alerts/config");
      $("ai_cfg_enabled").checked = !!aiCfg.enabled;
      $("ai_cfg_min_level").value = aiCfg.min_risk_level_to_record || "medium";
      $("ai_cfg_notify_on").value = aiCfg.notify_on || "critical";
      $("ai_cfg_interval").value = aiCfg.ai_alert_interval_hours || 6;

      // AI 模型接入配置
      const aiModel = aiCfg.ai_model || {};
      $("ai_model_enabled").checked = !!aiModel.enabled;
      $("ai_model_provider").value = aiModel.provider || "openai";
      $("ai_model_endpoint").value = aiModel.endpoint || "";
      $("ai_model_model_name").value = aiModel.model_name || "";
      $("ai_model_api_key").value = "";  // 不回显密钥
      $("ai_model_local_path").value = aiModel.local_model_path || "";
      $("ai_model_timeout").value = Math.max(Number(aiModel.request_timeout_sec || 30), 10);
      $("ai_model_max_chars").value = aiModel.max_input_chars || 8000;
      $("ai_model_prompt_template").value = aiModel.prompt_template || "";
      // 内网直连：默认 auto（勾选），显式 false 才取消
      if ($("ai_model_bypass_proxy")) {
        const bp = aiModel.bypass_proxy;
        $("ai_model_bypass_proxy").checked = !(bp === false || bp === "false" || bp === 0 || bp === "0");
      }
      // 密钥状态提示
      $("aiApiKeyStatus").textContent = aiModel.api_key_set ? "已设置（不回显明文）" : "未设置";
      // 厂商切换显示/隐藏
      toggleAiModelProviderFields();
      // 加载模型状态徽章
      try {
        const modelStatus = await api("GET", "/api/alerts/model/status");
        updateAiModelStatusBadge(modelStatus);
        // 缓存 provider_presets 用于快速选择和端点自动填充
        if (modelStatus.provider_presets) {
          window.__AI_PROVIDER_PRESETS = modelStatus.provider_presets;
        }
        // 渲染快速选择链接；presets 此时才可用，再跑一次自动填充
        renderAiModelQuickSelect();
        toggleAiModelProviderFields();
      } catch (e2) { /* 忽略 */ }
    } catch (e) { /* AI 配置加载失败忽略 */ }

    $("saveAiConfigBtn").onclick = async function () {
      const payload = {
        enabled: $("ai_cfg_enabled").checked ? true : false,
        min_risk_level_to_record: $("ai_cfg_min_level").value,
        notify_on: $("ai_cfg_notify_on").value,
        ai_alert_interval_hours: Number($("ai_cfg_interval").value) || 6,
      };
      try {
        await api("POST", "/api/alerts/config", payload);
        toast("AI 告警配置已保存", "success");
        $("aiCfgError").classList.add("d-none");
      } catch (e) {
        $("aiCfgError").textContent = e.message;
        $("aiCfgError").classList.remove("d-none");
      }
    };

    // 保存模型配置
    $("saveAiModelConfigBtn").onclick = async function () {
      const payload = {
        ai_model: {
          enabled: $("ai_model_enabled").checked,
          provider: $("ai_model_provider").value,
          endpoint: $("ai_model_endpoint").value,
          api_key: $("ai_model_api_key").value,  // 留空表示不改
          model_name: $("ai_model_model_name").value,
          local_model_path: $("ai_model_local_path").value,
          request_timeout_sec: Number($("ai_model_timeout").value) || 30,
          max_input_chars: Number($("ai_model_max_chars").value) || 8000,
          prompt_template: $("ai_model_prompt_template").value,
          // 勾选=auto（内网/明文端点直连），取消=强制走系统代理
          bypass_proxy: $("ai_model_bypass_proxy")
            ? ($("ai_model_bypass_proxy").checked ? "auto" : "false") : "auto",
        },
      };
      try {
        await api("POST", "/api/alerts/config", payload);
        toast("AI 模型配置已保存", "success");
        $("aiModelCfgError").classList.add("d-none");
        $("ai_model_api_key").value = "";  // 保存后清空密钥输入框
        // 重新加载配置以更新状态
        const aiCfg2 = await api("GET", "/api/alerts/config");
        const aiModel2 = aiCfg2.ai_model || {};
        $("aiApiKeyStatus").textContent = aiModel2.api_key_set ? "已设置（不回显明文）" : "未设置";
        // 更新模型状态徽章
        try {
          const ms = await api("GET", "/api/alerts/model/status");
          updateAiModelStatusBadge(ms);
        } catch (e3) { /* 忽略 */ }
      } catch (e) {
        $("aiModelCfgError").textContent = e.message;
        $("aiModelCfgError").classList.remove("d-none");
      }
    };

    // 测试模型连接
    $("testAiModelBtn").onclick = async function () {
      $("testAiModelBtn").disabled = true;
      const oldHtml = $("testAiModelBtn").innerHTML;
      $("testAiModelBtn").innerHTML = '<i class="bi bi-hourglass-split me-1"></i>测试中...';
      $("aiModelTestResult").classList.add("d-none");
      try {
        const override = {
          endpoint: $("ai_model_endpoint").value,
          model_name: $("ai_model_model_name").value,
          provider: $("ai_model_provider").value,
          request_timeout_sec: Number($("ai_model_timeout").value) || 30,
          max_input_chars: Number($("ai_model_max_chars").value) || 8000,
          bypass_proxy: $("ai_model_bypass_proxy")
            ? ($("ai_model_bypass_proxy").checked ? "auto" : "false") : "auto",
        };
        // 只有用户输入了新密钥才覆盖，否则后端保留已保存的密钥
        const inputKey = $("ai_model_api_key").value;
        if (inputKey) {
          override.api_key = inputKey;
        }
        const result = await api("POST", "/api/alerts/model/test", override);
        if (result.ok) {
          const okHint = $("aiModelTestHint");
          if (okHint) {
            okHint.textContent = (result.uri ? "实际请求：" + result.uri + "；" : "")
              + "测试使用页面当前参数；请点击【保存模型配置】使其对 AI 助手与告警推理生效。";
            okHint.classList.remove("d-none");
          }
          $("aiModelTestResult").textContent = "连接成功！延迟: " + result.latency_ms + "ms，模型返回: " + (result.sample_response || "(无响应内容)").substring(0, 100);
          $("aiModelTestResult").classList.remove("d-none", "alert-danger", "alert-warning");
          $("aiModelTestResult").classList.add("alert-success");
        } else {
          // 错误分类展示
          const category = result.error_category || "";
          const hint = result.hint || (result.details && result.details.hint) || "";
          let icon = "";
          let alertClass = "alert-danger";
          if (category === "auth" || category === "forbidden") {
            icon = "\uD83D\uDD11 ";  // 🔑
            alertClass = "alert-danger";
          } else if (category === "rate_limit" || category === "provider_full") {
            icon = "\u23F3 ";  // ⏳
            alertClass = "alert-warning";
          } else if (category === "timeout") {
            icon = "\u23F1 ";  // ⏱
            alertClass = "alert-warning";
          } else if (category === "network" || category === "endpoint") {
            icon = "\uD83C\uDF10 ";  // 🌐
            alertClass = "alert-danger";
          } else if (category === "server_error") {
            icon = "\uD83D\uDEE1 ";  // 🛡
            alertClass = "alert-warning";
          }
          let msg = icon + "连接失败: " + result.error;
          if (result.latency_ms) msg += "，延迟: " + result.latency_ms + "ms";
          $("aiModelTestResult").textContent = msg;
          $("aiModelTestResult").classList.remove("d-none", "alert-success", "alert-danger", "alert-warning");
          $("aiModelTestResult").classList.add(alertClass);
          // hint 提示行
          const hintEl = $("aiModelTestHint");
          if (hint && hintEl) {
            hintEl.textContent = "\uD83D\uDCA1 " + hint;
            hintEl.classList.remove("d-none");
          } else if (hintEl) {
            hintEl.classList.add("d-none");
          }
        }
        // 保存测试结果到状态徽章
        try {
          const ms = await api("GET", "/api/alerts/model/status");
          updateAiModelStatusBadge(ms);
        } catch (e4) { /* 忽略 */ }
      } catch (e) {
        $("aiModelTestResult").textContent = "测试异常: " + e.message;
        $("aiModelTestResult").classList.remove("d-none", "alert-success");
        $("aiModelTestResult").classList.add("alert-danger");
      } finally {
        $("testAiModelBtn").disabled = false;
        $("testAiModelBtn").innerHTML = oldHtml;
      }
    };
    // 存储池加密密钥 (KMS)
    try { await initPoolCrypto(); } catch (e) { /* 忽略 */ }
  }

  // ------------------------- 存储池加密密钥 (KMS) -------------------------
  window.togglePoolCryptoFields = function () {
    const mode = $("pc_mode") ? $("pc_mode").value : "local";
    if ($("pc_local_fields")) $("pc_local_fields").classList.toggle("d-none", mode !== "local");
    if ($("pc_kms_fields")) $("pc_kms_fields").classList.toggle("d-none", mode !== "kms");
  };

  async function initPoolCrypto() {
    if (!$("pc_mode")) return;
    togglePoolCryptoFields();
    // 加载当前配置
    try {
      const cfg = await api("GET", "/api/pool-crypto");
      $("pc_mode").value = cfg.mode || "local";
      togglePoolCryptoFields();
      if (cfg.mode === "kms") {
        $("pc_kms_provider").value = cfg.kms_provider || "custom";
        $("pc_kms_endpoint").value = cfg.kms_endpoint || "";
        $("pc_kms_key_id").value = cfg.kms_key_id || "";
        $("pc_kms_access_key").value = cfg.kms_access_key || "";
      }
      const badge = $("poolCryptoStatusBadge");
      if (badge) {
        if (cfg.active) {
          badge.textContent = "已启用";
          badge.className = "badge ms-2 bg-success";
        } else {
          badge.textContent = "未启用";
          badge.className = "badge ms-2 bg-secondary";
        }
      }
      const ls = $("pc_local_status");
      if (ls) ls.textContent = cfg.local_key_set ? "已保存主密钥（不回显明文）" : "尚未保存";
    } catch (e) { /* 忽略 */ }

    // 保存
    $("pcSaveBtn").onclick = async () => {
      const mode = $("pc_mode").value;
      const payload = { mode };
      if (mode === "local") {
        payload.pool_key = $("pc_pool_key").value;
      } else {
        payload.kms_provider = $("pc_kms_provider").value;
        payload.kms_endpoint = $("pc_kms_endpoint").value;
        payload.kms_key_id = $("pc_kms_key_id").value;
        payload.kms_access_key = $("pc_kms_access_key").value;
        payload.kms_secret = $("pc_kms_secret").value;
        payload.local_fallback_key = $("pc_local_fallback_key").value;
      }
      const res = $("pc_save_result");
      const errEl = $("pcError");
      try {
        const r = await api("POST", "/api/pool-crypto", payload);
        res.textContent = r.message || "已保存";
        res.className = "stx-hint ms-2 text-success";
        errEl.classList.add("d-none");
        const badge = $("poolCryptoStatusBadge");
        if (badge) { badge.textContent = "已启用"; badge.className = "badge ms-2 bg-success"; }
        if (r.self_test && !r.self_test.ok) {
          errEl.textContent = "自检提示: " + (r.self_test.error || "未知");
          errEl.classList.remove("d-none");
        }
        // 保存后清空密钥输入框
        $("pc_pool_key").value = "";
        $("pc_kms_secret").value = "";
        $("pc_local_fallback_key").value = "";
      } catch (e) {
        res.textContent = "";
        errEl.textContent = e.message;
        errEl.classList.remove("d-none");
      }
    };

    // 测试 KMS 连通性
    const testBtn = $("pcTestKmsBtn");
    if (testBtn) {
      testBtn.onclick = async () => {
        const out = $("pc_kms_test_result");
        try {
          const r = await api("POST", "/api/pool-crypto/test", {
            kms_provider: $("pc_kms_provider").value,
            kms_endpoint: $("pc_kms_endpoint").value,
            kms_key_id: $("pc_kms_key_id").value,
            kms_access_key: $("pc_kms_access_key").value,
            kms_secret: $("pc_kms_secret").value,
          });
          out.textContent = r.message || "KMS 连通成功";
          out.className = "stx-hint ms-2 text-success";
        } catch (e) {
          out.textContent = (e.message || "KMS 测试失败");
          out.className = "stx-hint ms-2 text-danger";
        }
      };
    }
  }
  if (typeof window.initPoolCrypto === "undefined") {
    window.initPoolCrypto = initPoolCrypto;
  }

  // 模型厂商切换：local 隐藏远程字段，其他隐藏本地路径
  // 同时：非 custom/local 自动填充 endpoint，渲染快速选择链接
  window.toggleAiModelProviderFields = function () {
    const provider = $("ai_model_provider") ? $("ai_model_provider").value : "openai";
    const isLocal = provider === "local";
    document.querySelectorAll(".ai-model-remote-field").forEach((el) =>
      el.classList.toggle("d-none", isLocal));
    document.querySelectorAll(".ai-model-local-field").forEach((el) =>
      el.classList.toggle("d-none", !isLocal));
    // 端点自动填充（custom/local 不填充）。
    // 只在输入框为空、或当前值本来就是别家预设时覆盖：
    // 用户手填的自定义网关地址不能被切换厂商时悄悄改掉。
    if (!isLocal && provider !== "custom") {
      const presets = window.__AI_PROVIDER_PRESETS || {};
      const preset = presets[provider];
      const input = $("ai_model_endpoint");
      if (preset && preset.endpoint && input) {
        const cur = (input.value || "").trim();
        const isOtherPreset = Object.keys(presets).some((k) =>
          presets[k] && presets[k].endpoint && presets[k].endpoint === cur);
        if (!cur || isOtherPreset) input.value = preset.endpoint;
      }
    }
    // 渲染快速选择
    renderAiModelQuickSelect();
  };

  // 渲染快速选择：根据当前 provider 显示 model_examples 链接
  window.renderAiModelQuickSelect = function () {
    const container = $("aiModelQuickSelect");
    if (!container) return;
    const provider = $("ai_model_provider") ? $("ai_model_provider").value : "openai";
    const presets = window.__AI_PROVIDER_PRESETS || {};
    const preset = presets[provider];
    const examples = (preset && preset.model_examples) || [];
    if (examples.length === 0 || provider === "local") {
      container.innerHTML = '<span class="text-muted small">快速选择：无可用示例</span>';
      return;
    }
    let html = '<span class="text-muted small">快速选择：</span> ';
    examples.forEach((m) => {
      html += '<a href="#" class="small me-2 text-primary" onclick="event.preventDefault(); document.getElementById(\'ai_model_model_name\').value=\'' + m + '\'">' + m + '</a>';
    });
    container.innerHTML = html;
  };

  // 更新模型状态徽章
  function updateAiModelStatusBadge(ms) {
    const badge = $("aiModelStatusBadge");
    if (!badge) return;
    if (!ms) return;
    if (!ms.configured) {
      badge.textContent = "未配置";
      badge.className = "badge bg-secondary ms-2";
    } else if (!ms.enabled) {
      badge.textContent = "已配置(未启用)";
      badge.className = "badge bg-info ms-2";
    } else {
      // 上次测试结论（历史结论，不代表此刻状态，悬停看时间与原因）
      const lastTest = ms.last_test;
      if (lastTest && lastTest.ok) {
        badge.textContent = "已连通";
        badge.className = "badge bg-success ms-2";
        badge.title = "上次测试：" + (lastTest.at || "") + "，延迟 " + (lastTest.latency_ms || "-") + "ms";
      } else if (lastTest && !lastTest.ok) {
        badge.textContent = "上次测试失败";
        badge.className = "badge bg-danger ms-2";
        badge.title = "上次测试：" + (lastTest.at || "") + "\n原因：" + (lastTest.error || "未知")
          + (lastTest.uri ? "\n请求：" + lastTest.uri : "")
          + "\n（改动配置后此结论会自动失效；点【测试连接】重新验证）";
      } else {
        badge.textContent = "已启用（未验证）";
        badge.className = "badge bg-warning ms-2";
        badge.title = "尚未测试过当前配置，点【测试连接】验证端点可达性";
      }
    }
  }

  // ------------------------- 文件备份（无 Agent） -------------------------
  let fileTaskModal = null;
  let hostModal = null;
  let FILE_HOSTS = [];

  // ---------- 文件任务向导（整页 4 步：基本参数→源与目标→备份选项→计划&确认） ----------
  const _FILE_LIST_IDS = ["fileToolbar", "fileHostsCard", "fileTasksCard", "fileSyncCard"];
  function openFileWizardPage() {
    _FILE_LIST_IDS.forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.add("d-none");
    });
    const pg = document.getElementById("fileTaskModal");
    if (pg) pg.classList.remove("d-none");
    window.scrollTo({ top: 0 });
  }
  window.closeFileTaskWizard = closeFileWizardPage;
  function closeFileWizardPage() {
    const pg = document.getElementById("fileTaskModal");
    if (pg) pg.classList.add("d-none");
    _FILE_LIST_IDS.forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.remove("d-none");
    });
  }

  let fileWizCur = 1;
  function fileWizShow(step) {
    fileWizCur = Math.min(4, Math.max(1, step));
    document.querySelectorAll("#fileTaskModal .fwiz-pane").forEach((pane) => {
      pane.classList.toggle("d-none", Number(pane.dataset.step) !== fileWizCur);
    });
    document.querySelectorAll("#fileWizSteps .wiz-step").forEach((dot) => {
      const s = Number(dot.dataset.step);
      dot.classList.toggle("active", s === fileWizCur);
      dot.classList.toggle("done", s < fileWizCur);
    });
    const prev = document.getElementById("fileWizPrev");
    const next = document.getElementById("fileWizNext");
    const save = document.getElementById("fileTaskSaveBtn");
    if (prev) prev.style.display = fileWizCur > 1 ? "" : "none";
    if (next) next.style.display = fileWizCur < 4 ? "" : "none";
    if (save) save.style.display = fileWizCur === 4 ? "" : "none";
    if (fileWizCur === 4) fileWizRenderSummary();
  }
  function fileWizValidate(step) {
    const need = step === 1
      ? [["f_biz_system", "业务系统"], ["f_name", "任务名称"]]
      : step === 2
        // 备份产物统一进平台存储，不再要求填目标路径（存量任务的自定义落点
        // 仍由隐藏字段保留，见 f_legacy_target_box）
        ? [["f_source_paths", "源路径"]]
        : [];
    for (const [id, label] of need) {
      const el = document.getElementById(id);
      if (!el || !String(el.value || "").trim()) {
        toast("请先填写" + label + "，再进入下一步", "danger");
        if (el) { try { el.focus(); } catch (e) { /* ignore */ } }
        return false;
      }
    }
    return true;
  }
  function fileWizRenderSummary() {
    const box = document.getElementById("fileWizSummary");
    if (!box) return;
    const val = (id) => { const el = document.getElementById(id); return el ? String(el.value || "").trim() : ""; };
    const selText = (id) => { const el = document.getElementById(id); return el && el.selectedOptions[0] ? el.selectedOptions[0].textContent.trim() : ""; };
    const chk = (id) => { const el = document.getElementById(id); return !!(el && el.checked); };
    const rows = (k, v) => '<div class="k">' + esc(k) + '</div><div class="v">' + (v || "-") + "</div>";
    const srcType = val("f_source_type");
    let html = "";
    html += '<div class="wiz-confirm-section"><i class="bi bi-bookmark-check"></i> 基本参数</div>';
    html += rows("业务系统", esc(val("f_biz_system")));
    html += rows("任务名称", esc(val("f_name")));
    html += rows("备份类型", esc(selText("f_backup_type")));
    html += '<div class="wiz-confirm-section"><i class="bi bi-bookmark-check"></i> 备份源与存储</div>';
    html += rows("源类型", esc(selText("f_source_type")));
    if (srcType === "remote") html += rows("远程主机", esc(selText("f_remote_host")));
    html += rows("源路径", val("f_source_paths").split("\n").map((s) => esc(s)).join(" / "));
    const _tpath = val("f_target_path");
    html += rows("备份存储", _tpath
      ? '<span class="text-muted">沿用既有落点：</span>' + esc(_tpath)
      : '<span class="text-muted">平台备份存储（统一落点）</span>');
    html += rows("排除规则", val("f_exclude_patterns") ? esc(val("f_exclude_patterns").split("\n").join(", ")) : '<span class="text-muted">无</span>');
    html += '<div class="wiz-confirm-section"><i class="bi bi-bookmark-check"></i> 备份选项</div>';
    html += rows("镜像备份模式", chk("f_mirror_mode") ? "开启" : '<span class="text-muted">关闭</span>');
    if (srcType === "remote") html += rows("源端传输去重", chk("f_source_dedup") ? "开启" : '<span class="text-muted">关闭</span>');
    html += rows("保留天数", esc(val("f_retention_days") || "30") + " 天");
    html += rows("流量控制", val("f_bandwidth_limit") === "0" || !val("f_bandwidth_limit") ? "不限速" : esc(val("f_bandwidth_limit")) + " KB/s");
    html += rows("压缩级别", val("f_compress_level") === "0" || !val("f_compress_level") ? "跟随引擎默认" : esc(val("f_compress_level")));
    html += rows("存储池加密", chk("f_encrypt_pool") ? "开启（AES-256-GCM）" : '<span class="text-muted">关闭</span>');
    html += rows("启用状态", chk("f_enabled") ? "启用" : "停用");
    html += '<div class="wiz-confirm-section"><i class="bi bi-bookmark-check"></i> 备份计划</div>';
    const daysSel = (boxId, timeId) => {
      const names = ["一", "二", "三", "四", "五", "六", "日"];
      const boxEl = document.getElementById(boxId);
      const picked = [];
      if (boxEl) Array.from(boxEl.querySelectorAll("input[type=checkbox]")).forEach((c) => {
        if (c.checked) picked.push(names[Number(c.value)] || "");
      });
      return picked.length ? "每周 " + picked.filter(Boolean).join("、") + " " + (val(timeId) || "") + "（不勾选 = 不自动调度）" : "不自动调度（仅手动触发）";
    };
    const bt = val("f_backup_type");
    if (bt === "mixed") {
      html += rows("全量调度", daysSel("f_full_days", "f_full_time"));
      html += rows("增量调度", daysSel("f_incremental_days", "f_incremental_time"));
    } else if (bt === "incremental") {
      html += rows("调度方式", daysSel("f_incremental_days", "f_incremental_time"));
    } else {
      html += rows("调度方式", daysSel("f_full_days", "f_full_time"));
    }
    box.innerHTML = html;
  }
  function bindFileWizard() {
    const prev = document.getElementById("fileWizPrev");
    if (prev) prev.onclick = () => fileWizShow(fileWizCur - 1);
    const next = document.getElementById("fileWizNext");
    if (next) next.onclick = () => {
      if (!fileWizValidate(fileWizCur)) return;
      fileWizShow(fileWizCur + 1);
    };
    const bar = document.getElementById("fileWizSteps");
    if (bar && !bar._bound) {
      bar._bound = true;
      bar.addEventListener("click", (ev) => {
        const item = ev.target.closest(".wiz-step.done");
        if (item) fileWizShow(Number(item.dataset.step));
      });
    }
  }

  // 一键发现 NAS（群晖 DSM/通用 Linux）共享目录并填入源路径
  window.discoverShares = async function () {
    const btn = document.getElementById("f_discover_shares_btn");
    const hostSel = $("f_remote_host");
    if (!hostSel || !String(hostSel.value || "").trim()) {
      toast("请先把「源类型」切换为远程主机 并选择 NAS 主机", "warning", 5000);
      return;
    }
    // 下拉 value 可能是 host_key / 主机 id / agent:<id>：统一解析成纳管主机 id
    // （旧实现把 host_key 直接拼进 URL，路由是 <int:host_id>，必然 404）
    const raw = String(hostSel.value || "").trim();
    if (raw.indexOf("agent:") === 0) {
      toast("Agent 通道暂不支持自动枚举 NAS 共享目录：请手工填写源路径，或把该主机按 SSH 纳管后再用此按钮", "warning", 6500);
      return;
    }
    let hostId = /^\d+$/.test(raw) ? raw : "";
    if (!hostId) {
      const h = (FILE_HOSTS || []).find((x) => String(x.host_key) === raw);
      hostId = h ? String(h.id) : "";
    }
    if (!hostId) {
      toast("该主机未在「主机纳管」登记，无法枚举共享目录", "warning", 6000);
      return;
    }
    if (btn) { btn.disabled = true; btn.innerHTML = '<i class="bi bi-hourglass-split"></i> 枚举中…'; }
    try {
      const r = await api("POST", "/api/hosts/" + hostId + "/list-shares");
      const shares = r.shares || [];
      if (!shares.length) {
        toast("未发现共享目录（该主机 /volume* 下没有业务目录）", "warning", 5000);
        return;
      }
      $("f_source_paths").value = shares.join("\n");
      toast("发现 " + shares.length + " 个共享目录，已填入源路径（可删减）", "success", 6000);
    } catch (e) {
      toast("枚举失败: " + e.message, "danger", 6000);
    } finally {
      if (btn) { btn.disabled = false; btn.innerHTML = '<i class="bi bi-search"></i> 发现 NAS 共享目录'; }
    }
  };

  function bindFileTaskFormEvents() {
    // 源主机下拉**始终占位**（本地目录时置灰），否则该行只剩 8 栅格、
    // 右侧留一条空档（用户反馈"周围留白"）。禁用态仍可读值，保存逻辑不变。
    $("f_source_type").onchange = () => {
      const remote = $("f_source_type").value === "remote";
      document.querySelectorAll(".f-remote-only").forEach((el) => {
        el.classList.remove("d-none");
        el.classList.toggle("opacity-50", !remote);
        const sel = el.querySelector("select");
        if (sel) sel.disabled = !remote;
      });
      const tip = $("f_remote_host_tip");
      if (tip) {
        tip.innerHTML = remote
          ? "源类型选「远程主机」时必选"
          : '<span class="text-muted">本地目录无需远程主机</span>';
      }
    };
    $("f_target_type").onchange = () => {
      document.querySelectorAll(".f-target-remote").forEach((el) =>
        el.classList.toggle("d-none", $("f_target_type").value !== "remote"));
    };
    // 按天选择调度：根据 full/incremental/mixed 显示对应子区
    function refreshFileScheduleByDayBox() {
      const type = $("f_backup_type")?.value || "full";
      const box = $("f_mixed_schedule_box");
      const fullCol = $("f_full_schedule_col");
      const incCol = $("f_incremental_schedule_col");
      const tip = $("f_schedule_tip");
      if (box) {
        box.style.display = "";
        box.classList.remove("d-none");
      }
      if (fullCol) fullCol.classList.toggle("d-none", type === "incremental");
      if (incCol) incCol.classList.toggle("d-none", type === "full");
      if (tip) {
        if (type === "mixed") {
          tip.textContent = "组合备份：分别设置「全量」与「增量」的运行星期与时间。不勾选任何星期 = 该子任务不自动调度（可手动触发）。";
        } else if (type === "full") {
          tip.textContent = "全量备份：勾选运行星期并设置时间。不勾选任何星期 = 不自动调度（可手动触发）。";
        } else {
          tip.textContent = "增量备份：勾选运行星期并设置时间。不勾选任何星期 = 不自动调度（可手动触发）。";
        }
      }
    }
    $("f_backup_type").onchange = () => {
      refreshFileScheduleByDayBox();
    };
    refreshFileScheduleByDayBox();
  }

  /**
   * 文件任务的「远程主机」下拉：SSH 纳管主机 + Agent 主机（免 SSH）分组列出。
   * 备份通道决定候选：lanfree 只列 Agent、lan 只列 SSH、auto 两组都列。
   * Agent 的 value 用 `agent:<id>`，后端 file 引擎按前缀解析成 Agent 通道。
   */
  function fillHostSelect(sel, hosts, includeEmpty, agents) {
    if (!sel) return;
    const keep = sel.value;
    const mode = (($("f_backup_transport") || {}).value) || "auto";
    const list = agents || window.AGENT_HOSTS || [];
    let opts = includeEmpty ? '<option value="">（请选择远程主机）</option>' : "";
    if (mode !== "lanfree" && (hosts || []).length) {
      opts += '<optgroup label="SSH 主机">' + (hosts || []).map((h) =>
        `<option value="${esc(h.host_key)}">${esc(h.name)} (${esc(h.host_key)})</option>`).join("") + "</optgroup>";
    }
    if (mode !== "lan") {
      const alive = (list || []).filter((a) => a && a.id && a.enabled !== 0 && a.enabled !== false);
      if (alive.length) {
        opts += '<optgroup label="Agent 主机（免 SSH）">' + alive.map((a) => {
          const online = String(a.last_status || "").indexOf("online") === 0;
          return `<option value="agent:${esc(a.id)}">Agent：${esc(a.name || a.hostname)} (${esc(a.hostname)}:${esc(a.port || 8466)}${online ? " · 在线" : ""})</option>`;
        }).join("") + "</optgroup>";
      }
    }
    if (!opts) {
      opts = '<option value="">（无可用主机：请到「主机纳管」或「Agent 管理」登记）</option>';
    }
    sel.innerHTML = opts;
    // 尽量保留原选择（切换通道后若该项被过滤掉则回到空）
    if (keep) {
      sel.value = keep;
      if (!sel.value) sel.selectedIndex = 0;
    }
  }

  /** 备份通道变化 → 重新枚举源/目标远程主机候选（保留已选值）。 */
  function refreshFileHostSelects() {
    fillHostSelect($("f_remote_host"), FILE_HOSTS, true);
    fillHostSelect($("f_target_host"), FILE_HOSTS, true);
  }
  window.refreshFileHostSelects = refreshFileHostSelects;

  let _pendingFileHosts = null;   // 编辑文件任务时待回填的源/目标主机（选通道后再赋值）

  function openFileTaskModal(task) {
    // 与 openTaskModal 同款防御式入口：失败必须 toast 可见，不能静默无响应。
    try {
      _openFileTaskModalInner(task);
    } catch (e) {
      console.error("[openFileTaskModal]", e);
      toast("打开文件备份编辑框失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  }

  // 流式直采的目标池下拉：只列「内容寻址去重仓库」类型且已启用的存储目标
  async function _fillDedupPoolSelect() {
    const sel = $("f_pool_target_id");
    if (!sel) return;
    const keep = sel.value;
    try {
      const rows = await api("GET", "/api/storage/targets");
      const list = (rows && (rows.items || rows.data || rows)) || [];
      const pools = (Array.isArray(list) ? list : []).filter(
        (t) => String(t.type || "") === "dedup" && String(t.enabled ?? 1) !== "0");
      sel.innerHTML = '<option value="">自动（第一个已启用的去重池）</option>' +
        pools.map((t) => `<option value="${esc(String(t.id))}">${esc(t.name || t.id)}</option>`).join("");
      if (keep) sel.value = keep;
      if (!pools.length) {
        sel.innerHTML += '<option value="" disabled>（存储管理里还没有去重池）</option>';
      }
    } catch (e) {
      /* 池列表失败不阻塞建任务：后端会退化为「仅落本地产物」并如实提示 */
    }
  }

  function _openFileTaskModalInner(task) {
    $("fileTaskForm").reset();
    _fillDedupPoolSelect();
    if (task) {
      $("fileTaskModalTitle").textContent = "编辑任务";
      $("f_id").value = task.id;
      // 同 openTaskModal：预填展示值，存量任务可直接保存（设计 D2）
      $("f_biz_system").value = task.biz_label || "";
      $("f_name").value = task.name || "";
      $("f_backup_type").value = task.backup_type || "full";
      let extra = {};
      try { extra = JSON.parse(task.extra_options || "{}"); } catch (e) { extra = {}; }
      $("f_source_type").value = extra.source_type || "local";
      $("f_source_paths").value = (extra.source_paths || []).map((p) => cleanFilePath(p)).join("\n");
      $("f_target_type").value = extra.target_type || "local";
      $("f_target_path").value = cleanFilePath(extra.target_path || "");
      $("f_exclude_patterns").value = (extra.exclude_patterns || []).join("\n");
      if ($("f_mirror_mode")) $("f_mirror_mode").checked = !!extra.file_mirror;
      if ($("f_source_dedup")) $("f_source_dedup").checked = !!extra.source_dedup;
      if ($("f_stream_to_pool")) $("f_stream_to_pool").checked = !!extra.stream_to_pool;
      if ($("f_pool_target_id")) $("f_pool_target_id").value = extra.pool_target_id || "";
      if ($("f_dedup_scope")) $("f_dedup_scope").value = extra.dedup_scope || "global";
      if ($("f_mirror_full_tree")) $("f_mirror_full_tree").checked = !!extra.mirror_full_tree;
      if ($("f_win_hash_verify")) $("f_win_hash_verify").checked = !!extra.win_hash_verify;
      if ($("f_win_max_files")) $("f_win_max_files").value = extra.win_max_files || 50000;
      // 按天调度回填：单任务主 schedule 映射到对应子区；mixed 同时回填两套
      const bt = task.backup_type || "full";
      if (bt === "full") {
        const fake = Object.assign({}, task, { full_schedule_days: "", full_schedule_expr: task.cron_expr || "" });
        _fillMixedSub("f_full", fake);
      } else if (bt === "incremental") {
        const fake = Object.assign({}, task, { incremental_schedule_days: "", incremental_schedule_expr: task.cron_expr || "" });
        _fillMixedSub("f_inc", fake);
      } else {
        _fillMixedSub("f_full", task);
        _fillMixedSub("f_inc", task);
      }
      // 限速 / 压缩级别 / 保留天数
      $("f_bandwidth_limit").value = task.bandwidth_limit ?? 0;
      $("f_compress_level").value = task.compress_level ?? 0;
      $("f_retention_days").value = task.retention_days ?? 30;
      $("f_enabled").checked = !!task.enabled;
      $("f_demo_only").checked = !!task.demo_only;
      try {
        const feo = JSON.parse(task.extra_options || "{}");
        if ($("f_encrypt_pool")) $("f_encrypt_pool").checked = !!feo.encrypt_pool;
      } catch (e) {
        if ($("f_encrypt_pool")) $("f_encrypt_pool").checked = false;
      }
      // 备份通道（Agent / 直连 / 自动）+ 远程主机回填（值为 host_key 或 agent:<id>）
      if ($("f_backup_transport")) {
        $("f_backup_transport").value = task.backup_transport || extra.transport || "auto";
      }
      _pendingFileHosts = { src: extra.source_host || "", dst: extra.target_host || "" };
    } else {
      $("fileTaskModalTitle").textContent = "新建文件备份任务";
      $("f_id").value = "";
      $("f_source_type").value = "local";
      $("f_target_type").value = "local";
      $("f_backup_type").value = "full";
      if ($("f_backup_transport")) $("f_backup_transport").value = "auto";
      _pendingFileHosts = null;
    }
    fillHostSelect($("f_remote_host"), FILE_HOSTS, true);
    fillHostSelect($("f_target_host"), FILE_HOSTS, true);
    // 「备份存储」只读落点说明：存量任务显示既有落点，新任务显示平台默认
    if ($("f_store_now")) {
      const _tp = ($("f_target_path") || {}).value || "";
      $("f_store_now").textContent = _tp ? ("沿用既有落点 " + _tp) : "平台默认目录（统一备份存储）";
    }
    // 按通道重建候选后再回填已选主机：旧任务若指向已删除的 Agent，值会落空并在保存时提示重选
    if (_pendingFileHosts) {
      if (_pendingFileHosts.src) $("f_remote_host").value = _pendingFileHosts.src;
      if (_pendingFileHosts.dst) $("f_target_host").value = _pendingFileHosts.dst;
      if (_pendingFileHosts.src && !$("f_remote_host").value) {
        $("f_remote_host").innerHTML += `<option value="${esc(_pendingFileHosts.src)}">${esc(_pendingFileHosts.src)}（已失效）</option>`;
        $("f_remote_host").value = _pendingFileHosts.src;
      }
      if (_pendingFileHosts.dst && !$("f_target_host").value) {
        $("f_target_host").innerHTML += `<option value="${esc(_pendingFileHosts.dst)}">${esc(_pendingFileHosts.dst)}（已失效）</option>`;
        $("f_target_host").value = _pendingFileHosts.dst;
      }
      _pendingFileHosts = null;
    }
    $("f_source_type").dispatchEvent(new Event("change"));
    $("f_target_type").dispatchEvent(new Event("change"));
    $("f_backup_type").dispatchEvent(new Event("change"));
    fileWizShow(1); // 向导复位第一步（每次打开从基本参数开始）
    // 防御：确保向导入口可用（自愈，避免 fileTaskModal 为 null 时抛错）
    if (!fileTaskModal) {
      fileTaskModal = { show: openFileWizardPage, hide: closeFileWizardPage };
      bindFileWizard();
    }
    if (fileTaskModal) fileTaskModal.show();
    else console.error("[openFileTaskModal] fileTaskModal 实例缺失，无法打开向导");
  }

  function cleanFilePath(path) {
    if (!path) return path;
    let s = path.trim();
    for (const prefix of ["本地 :", "本地:", "远程 :", "远程:"]) {
      if (s.startsWith(prefix)) { s = s.slice(prefix.length).trim(); break; }
    }
    return s;
  }

  async function saveFileTask() {
    const id = $("f_id").value;
    const num = (v) => (v === "" || v == null ? null : Number(v));
    const sourceType = $("f_source_type").value;
    const targetType = $("f_target_type").value;
    const extra = {
      source_type: sourceType,
      source_paths: $("f_source_paths").value.split("\n").map((s) => cleanFilePath(s)).filter(Boolean),
      source_host: sourceType === "remote" ? $("f_remote_host").value : "",
      target_type: targetType,
      target_host: targetType === "remote" ? $("f_target_host").value : "",
      target_path: cleanFilePath($("f_target_path").value),
      exclude_patterns: $("f_exclude_patterns").value.split("\n").map((s) => s.trim()).filter(Boolean),
      file_mirror: !!($("f_mirror_mode") && $("f_mirror_mode").checked),
      source_dedup: !!($("f_source_dedup") && $("f_source_dedup").checked),
      // 流式直采：传输过程中边收边切块写入去重池（不落完整中间产物）
      stream_to_pool: !!($("f_stream_to_pool") && $("f_stream_to_pool").checked),
      pool_target_id: ($("f_pool_target_id") ? ($("f_pool_target_id").value || "") : ""),
      dedup_scope: ($("f_dedup_scope") ? $("f_dedup_scope").value : "global"),
      mirror_full_tree: !!($("f_mirror_full_tree") && $("f_mirror_full_tree").checked),
      win_hash_verify: !!($("f_win_hash_verify") && $("f_win_hash_verify").checked),
      win_max_files: Math.max(1, parseInt(($("f_win_max_files") || {}).value, 10) || 50000),
      follow_symlinks: false,
      encrypt_pool: !!($("f_encrypt_pool")?.checked),
    };
    const backupType = $("f_backup_type").value;
    const fMixed = backupType === "mixed";
    const fFull = _buildMixedSub("f_full");
    const fInc = _buildMixedSub("f_inc");
    let schedule_type = "none", cron_expr = "", interval_minutes = null;
    if (backupType === "full") {
      schedule_type = fFull.type;
      cron_expr = fFull.cron_expr;
    } else if (backupType === "incremental") {
      schedule_type = fInc.type;
      cron_expr = fInc.cron_expr;
    }
    const data = {
      name: $("f_name").value,
      biz_system: $("f_biz_system").value.trim(),
      db_type: "file",
      host: sourceType === "remote" ? extra.source_host : "本地",
      // 备份通道：auto / lanfree(Agent 代理) / lan(SSH 直连)；与数据库任务同字段同语义
      backup_transport: ($("f_backup_transport") || {}).value || "auto",
      backup_type: backupType,
      schedule_type: schedule_type,
      cron_expr: cron_expr,
      interval_minutes: interval_minutes,
      mixed_backup: fMixed ? 1 : 0,
      full_schedule_type: fMixed ? fFull.type : "none",
      full_schedule_expr: fMixed ? fFull.cron_expr : "",
      full_schedule_days: fMixed ? fFull.days : "",
      incremental_schedule_type: fMixed ? fInc.type : "none",
      incremental_schedule_expr: fMixed ? fInc.cron_expr : "",
      incremental_schedule_days: fMixed ? fInc.days : "",
      bandwidth_limit: num($("f_bandwidth_limit").value) || 0,
      compress_level: num($("f_compress_level").value) || 0,
      retention_days: Number($("f_retention_days").value || 30),
      retention_count: 50,
      storage_backend: "local",
      extra_options: JSON.stringify(extra),
      compress: 0,
      demo_only: $("f_demo_only").checked ? 1 : 0,
      enabled: $("f_enabled").checked ? 1 : 0,
    };
    if (!data.biz_system) { toast("请填写业务系统", "danger"); return; }
    if (!data.name) { toast("请填写任务名称", "danger"); return; }
    if (!extra.source_paths.length) { toast("请至少填写一个源路径", "danger"); return; }
    // 目标路径留空 = 产物进平台统一备份存储（推荐）；存量任务的既有落点由隐藏字段沿用
    if (sourceType === "remote" && !extra.source_host) { toast("请选择源远程主机", "danger"); return; }
    if (targetType === "remote" && !extra.target_host) { toast("请选择目标远程主机", "danger"); return; }
    try {
      if (id) { await api("PUT", `/api/tasks/${id}`, data); toast("任务已更新"); }
      else { await api("POST", "/api/tasks", data); toast("任务已创建"); }
      if (fileTaskModal) fileTaskModal.close();
      await loadFileTasks();
    } catch (e) { toast(e.message, "danger"); }
  }

  /** 文件任务主机引用的人话：agent:<id> → Agent：名称(IP)，SSH 保持 host_key。 */
  function fhostLabel(ref) {
    const s = String(ref || "");
    if (!s) return "-";
    if (s.indexOf("agent:") === 0) {
      const id = Number(s.slice(6));
      const a = (window.AGENT_HOSTS || []).find((x) => Number(x.id) === id);
      return a ? ("Agent：" + (a.name || a.hostname) + " (" + a.hostname + ")") : ("Agent 编号 " + id + "（已删除）");
    }
    return s;
  }
  window.fhostLabel = fhostLabel;

  async function loadFileTasks() {
    if (!$("fileTaskTable")) return;      // 非文件备份页（如 /hosts）调用时静默跳过
    if (!window.AGENT_HOSTS) { try { await loadAgentHosts(); } catch (e) { /* 列表渲染不因 Agent 拉取失败中断 */ } }
    const tasks = await api("GET", "/api/tasks?db_type=file");
    const pg = Pager.slice("fileTasks", tasks);
    $("fileTaskTable").innerHTML = pg.list.map((t, fi) => {
      let extra = {};
      try { extra = JSON.parse(t.extra_options || "{}"); } catch (e) { extra = {}; }
      const src = extra.source_type === "remote"
        ? `${esc(fhostLabel(extra.source_host))} : ${esc((extra.source_paths || [])[0] || "")}`
        : `本地 : ${esc((extra.source_paths || [])[0] || "")}`;
      const dst = extra.target_type === "remote"
        ? `${esc(fhostLabel(extra.target_host))} : ${esc(extra.target_path || "")}`
        : `本地 : ${esc(extra.target_path || "")}`;
      const chBadge = t.backup_transport === "lanfree"
        ? '<span class="stx-badge stx-badge--info" title="Agent 代理通道（LAN-Free）：数据流经被备份主机 Agent，免 SSH">Agent</span>'
        : (t.backup_transport === "lan"
            ? '<span class="stx-badge stx-badge--outline" title="SSH 直连通道">SSH</span>' : "");
      return `<tr>
        <td>${pg.startNo + fi}</td>
        <td>${esc(t.biz_label || "-")}</td>
        <td>${esc(t.name)}</td>
        <td class="text-truncate" style="max-width:200px">${src}</td>
        <td class="text-truncate" style="max-width:200px">${dst}</td>
        <td><code>${esc(fhostLabel(extra.source_host))}</code> → <code>${esc(fhostLabel(extra.target_host))}</code> ${chBadge}</td>
        <td>${esc(t.backup_type_display || t.backup_type)}</td>
        <td>${scheduleCell(t)}</td>
        <td>${t.enabled ? statusBadge(t.last_status || "never") : '<span class="stx-badge stx-badge--neutral">' + T("已停用") + '</span>'}</td>
        <td class="text-end" style="white-space:nowrap">
          ${t._running
            ? `<button class="btn-row btn-row-danger" onclick="stopTask(${t.id})" title="停止运行中的备份（协作式取消，断点保留可续传）"><i class="bi bi-stop-circle"></i> ${T("停止")}</button>
          <button class="btn-row" onclick="liveLog(${t.id})" title="实时查看本次备份的操作日志（2.5s 自动刷新）"><i class="bi bi-terminal"></i> ${T("实时日志")}</button>`
            : `${(t.last_status === "success" || t.last_status === "failed" || t.last_status === "cancelled")
          ? `<button class="btn-row" onclick="liveLog(${t.id})" title="查看最近一次备份的操作日志与结论"><i class="bi bi-terminal"></i> ${T("日志")}</button>` : ""}
          <button class="btn-row btn-row-primary" onclick="runFileTask(${t.id})" title="${T("立即备份")}"><i class="bi bi-play-circle"></i> ${T("立即备份")}</button>
          <button class="btn-row" onclick="BKP.runBackupPrecheck(${t.id})" title="备份预检：先探测配置/通道/源路径/工具/空间能否支持本次备份"><i class="bi bi-clipboard-check"></i> ${T("预检")}</button>`}
          ${(t.last_status === "failed" && !t._running)
            ? `<button class="btn-row" onclick="retryTask(${t.id})" title="重跑最近一次失败的备份（沿用原备份类型，失败记录保留）"><i class="bi bi-arrow-clockwise"></i> ${T("重试")}</button>` : ""}
          <button class="btn-row" onclick="editFileTask(${t.id})" title="${T("编辑")}"><i class="bi bi-pencil"></i> ${T("编辑")}</button>
          <button class="btn-row" onclick="cloneTask(${t.id})" title="克隆任务：复制全部配置，默认停用，核对后启用"><i class="bi bi-copy"></i> ${T("克隆")}</button>
          <button class="btn-row btn-row-danger" onclick="delTask(${t.id})" title="${T("删除")}"><i class="bi bi-trash"></i> ${T("删除")}</button>
        </td>
      </tr>`;
    }).join("") ||
      '<tr><td colspan="9" class="text-muted text-center">暂无文件备份任务，点击右上角"新建任务"</td></tr>';
    Pager.attach("fileTasks", $("fileTaskTable"), pg.page, pg.pages, pg.total, loadFileTasks);
  }

  window.runFileTask = async (id) => {
    const ok = await confirmDialog({
      title: "确认立即备份？", message: "将对文件备份任务执行一次手动备份（后台异步执行，大目录可能需要几分钟）。",
      confirmText: "立即备份", danger: false,
    });
    if (!ok) return;
    try {
      const r = await api("POST", `/api/tasks/${id}/run`);
      if (r.accepted) {
        toast("备份任务已提交，正在后台执行...", "dark");
        // 立即刷新一次显示 running 状态
        await loadFileTasks();
        // 轮询：每 3 秒查一次，直到状态不再是 running
        const poll = setInterval(async () => {
          try {
            const t = await api("GET", `/api/tasks/${id}`);
            const st = (t.last_status || "").toLowerCase();
            await loadFileTasks(); // 刷新列表
            if (st !== "running" && st !== "never") {
              clearInterval(poll);
              toast("备份完成：" + st, st === "success" || st === "simulated" ? "success" : "danger");
            }
          } catch (e) {
            clearInterval(poll);
          }
        }, 3000);
        // 最多轮询 10 分钟后自动停止
        setTimeout(() => clearInterval(poll), 600000);
      } else {
        toast("备份完成：" + r.status);
        await loadFileTasks();
      }
    } catch (e) { toast(e.message, "danger"); }
  };
  window.editFileTask = async (id) => {
    try {
      const t = await api("GET", `/api/tasks/${id}`);
      if (!t || t.error) {
        toast("加载任务失败：" + ((t && t.error) || "任务不存在"), "danger");
        return;
      }
      openFileTaskModal(t);
    } catch (e) {
      console.error("[editFileTask]", e);
      toast("打开编辑失败：" + (e && e.message ? e.message : String(e)), "danger");
    }
  };
  window.delFileTask = async (id) => {
    const ok = await confirmDialog({
      title: "确认删除该任务？", message: "将删除该文件备份任务及全部记录，不可恢复。",
      confirmText: "删除", danger: true,
    });
    if (!ok) return;
    try { await api("DELETE", `/api/tasks/${id}`); toast("已删除"); await loadFileTasks(); }
    catch (e) { toast(e.message, "danger"); }
  };

  // ---------------- 主机纳管（独立页面 /hosts） ----------------
  function bindHostFormEvents() {
    const authSel = $("h_auth_type");
    if (!authSel) return;                 // /file_backup 等页面不再内嵌主机表单
    authSel.onchange = () => {
      const v = authSel.value;
      document.querySelectorAll(".h-pwd-only").forEach((el) => el.classList.toggle("d-none", v !== "password"));
      document.querySelectorAll(".h-key-only").forEach((el) => el.classList.toggle("d-none", v !== "key"));
    };
  }

  async function initHosts() {
    const hmEl = document.getElementById("hostModal");
    if (hmEl) hostModal = STX.modal(hmEl);
    bindHostFormEvents();
    const hsBtn = $("hostSaveBtn");
    if (hsBtn) hsBtn.onclick = saveHost;
    const nhBtn = $("newHostBtn");
    if (nhBtn) nhBtn.onclick = () => openHostModal(null);
    await loadHosts();
  }
  window.initHosts = initHosts;
  // 页面内联 onclick（如工具栏「刷新」）直接调这些函数：必须挂到 window，
  // 否则 ReferenceError 静默无响应（历史踩过的 loadPools 同类缺陷）。
  window.openHostModal = (h) => openHostModal(h);
  window.saveHost = () => saveHost();

  function openHostModal(host) {
    $("hostForm").reset();
    if (host) {
      $("hostModalTitle").textContent = "编辑主机";
      $("h_id").value = host.id;
      $("h_name").value = host.name || "";
      $("h_os_type").value = host.os_type || "linux";
      $("h_hostname").value = host.hostname || "";
      $("h_port").value = host.port || 22;
      $("h_username").value = host.username || "root";
      $("h_auth_type").value = host.auth_type || "password";
      $("h_password").value = "";
      $("h_private_key").value = "";
      $("h_db_os_user").value = host.db_os_user || "";
      $("h_db_type").value = host.db_type || "";
      $("h_remark").value = host.remark || "";
    } else {
      $("hostModalTitle").textContent = "纳管主机";
      $("h_id").value = "";
      $("h_os_type").value = "linux";
      $("h_port").value = 22;
      $("h_username").value = "root";
      $("h_auth_type").value = "password";
    }
    $("h_auth_type").dispatchEvent(new Event("change"));
    hostModal.show();
  }

  async function saveHost() {
    const id = $("h_id").value;
    const data = {
      name: $("h_name").value,
      os_type: $("h_os_type").value,
      hostname: $("h_hostname").value,
      port: Number($("h_port").value || 22),
      username: $("h_username").value || "root",
      auth_type: $("h_auth_type").value,
      password: $("h_password").value,
      private_key: $("h_private_key").value,
      db_os_user: ($("h_db_os_user").value || "").trim(),
      db_type: ($("h_db_type") && $("h_db_type").value) || "",
      remark: $("h_remark").value,
    };
    if (!data.name) { toast("请填写主机名称", "danger"); return; }
    if (!data.hostname) { toast("请填写主机地址", "danger"); return; }
    try {
      if (id) { await api("PUT", `/api/hosts/${id}`, data); toast("主机已更新"); }
      else { await api("POST", "/api/hosts", data); toast("主机已纳管"); }
      hostModal.close();
      await loadHosts();
      await loadFileTasks();
    } catch (e) { toast(e.message, "danger"); }
  }

  async function loadHosts() {
    FILE_HOSTS = await api("GET", "/api/hosts");
    const hostTb = $("hostTable");
    if (!hostTb) return;              // 主机纳管已独立成 /hosts 页，其它页面只刷新缓存
    const pgh = Pager.slice("hosts", FILE_HOSTS);
    hostTb.innerHTML = pgh.list.map((h, hi) => {
      const status = h.last_status || "unknown";
      const dotCls = status === "ok" ? "ok" : (status === "failed" ? "fail" : "unknown");
      const statusText = status === "ok" ? "正常" : (status === "failed" ? "失败" : "未探测");
      const statusBadge = status === "ok"
        ? '<span class="stx-badge stx-badge--success">正常</span>'
        : (status === "failed"
            ? '<span class="stx-badge stx-badge--danger">失败</span>'
            : '<span class="stx-badge stx-badge--neutral">未探测</span>');
      const dot = `<span class="host-dot ${dotCls}"></span>`;
      const DBT = {oracle: "Oracle", dameng: "达梦", mysql: "MySQL", mariadb: "MariaDB",
        postgresql: "PG", kingbase: "金仓", opengauss: "openGauss", panwei: "磐维",
        sqlserver: "SQLServer", redis: "Redis", mongodb: "MongoDB"};
      const dbtBadge = h.db_type
        ? `<span class="stx-badge stx-badge--info" title="该记录服务的数据库类型">${esc(DBT[h.db_type] || h.db_type)}</span>`
        : '<span class="stx-badge stx-badge--outline" title="通用 SSH 备份机">通用</span>';
      const protBadge = h.protected
        ? '<span class="stx-badge stx-badge--warning" title="受保护资源：禁止作为恢复/演练目标"><i class="bi bi-shield-lock"></i> 受保护</span>'
        : '';
      return `<tr>
        <td>${pgh.startNo + hi}</td>
        <td>${esc(h.name)} ${dbtBadge} ${protBadge}</td>
        <td><code>${esc(h.host_key)}</code></td>
        <td>${esc(h.hostname)}:${esc(h.port || 22)}</td>
        <td>${esc(h.auth_type === "key" ? "私钥" : "密码")}</td>
        <td>${dot}${statusBadge}${h.protected ? ' <span class="stx-badge stx-badge--warning" title="受保护主机禁止作为恢复/演练目标">受保护</span>' : ""}<br><small class="text-muted">${h.last_check_at ? "最近测试 " + esc(fmtTime(h.last_check_at)) : ""}</small></td>
        <td class="text-end">
          <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="testHost(${h.id})">测试</button>
          <button class="stx-btn stx-btn--sm ${h.protected ?"btn-warning" : "btn-outline-warning"}" onclick="toggleProtectHost(${h.id}, ${h.protected ? 1 : 0})" title="受保护主机禁止作为恢复/演练目标（防误恢复覆盖生产数据）">${h.protected ? "解除保护" : "保护"}</button>
          <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="editHost(${h.id})">编辑</button>
          <button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delHost(${h.id})">删除</button>
        </td>
      </tr>`;
    }).join("") ||
      '<tr><td colspan="7" class="text-muted text-center">暂无纳管主机，点击右上角"纳管主机"</td></tr>';
    Pager.attach("hosts", $("hostTable"), pgh.page, pgh.pages, pgh.total, loadHosts);
  }
  window.loadHosts = () => loadHosts();

  window.testHost = async (id) => {
    toast("正在测试连接…");
    try {
      const r = await api("POST", `/api/hosts/${id}/test`);
      if (r.ok) toast("连接成功：" + (r.banner || ""));
      else toast("连接失败：" + (r.message || ""), "danger");
      await loadHosts();
    } catch (e) { toast(e.message, "danger"); }
  };
  window.editHost = async (id) => {
    const h = await api("GET", `/api/hosts/${id}`);
    openHostModal(h);
  };
  window.delHost = async (id) => {
    const ok = await confirmDialog({
      title: "确认移除该主机？", message: "将从纳管列表移除该主机，已关联的任务不受影响但可能失去远程连接。",
      confirmText: "移除", danger: true,
    });
    if (!ok) return;
    try {
      await verifyGate((code) =>
        api("DELETE", `/api/hosts/${id}`, code ? { verify_code: code } : undefined));
      toast("已移除"); await loadHosts(); await loadFileTasks();
    } catch (e) { toast(e.message, "danger"); }
  };
  window.toggleProtectHost = async (id) => {
    try {
      const r = await api("POST", `/api/hosts/${id}/protect`, {});
      toast(r.protected
        ? "已标记为受保护：该主机将禁止作为恢复/演练目标"
        : "已解除保护", r.protected ? "warning" : "success");
      await loadHosts();
    } catch (e) { toast(e.message, "danger"); }
  };

  // ---- P1-4：文件推送式实时同步 ----
  window.loadFileSync = async function () {
    const tb = $("fsTaskTable");
    if (!tb) return;
    try {
      const d = await api("GET", "/api/file-sync");
      const tasks = d.tasks || [];
      const hosts = FILE_HOSTS || [];
      const hostName = (hid) => {
        const h = hosts.find((x) => Number(x.id) === Number(hid));
        return h ? h.name : (hid ? "主机已删除" : "本机(SSH)");
      };
      tb.innerHTML = tasks.map((t, i) => {
        const st = t.last_status || "never";
        const badge = st === "synced" ? '<span class="stx-badge badge-ok">已同步</span>'
          : st === "no_change" ? '<span class="stx-badge stx-badge--neutral">无变更</span>'
          : st === "running" ? '<span class="stx-badge badge-run">运行中</span>'
          : st === "failed" ? '<span class="stx-badge badge-fail" title="' + esc(t.last_error || "") + '">失败</span>'
          : '<span class="stx-badge stx-badge--neutral">未运行</span>';
        return `<tr>
          <td>${i + 1}</td>
          <td><strong>${esc(t.name)}</strong>${t.enabled ? "" : ' <span class="stx-badge stx-badge--neutral">停用</span>'}</td>
          <td class="small">${esc(hostName(t.ssh_host_id))}</td>
          <td class="small text-truncate" style="max-width:220px" title="${esc((t.src_paths || []).join("\n"))}">${esc((t.src_paths || []).join(", "))}</td>
          <td class="small">${(t.mode || "poll") === "event"
            ? '<span class="stx-badge stx-badge--info" title="Agent inotify 事件流：间隔内每次变更都被捕获">事件流</span>'
            : '<span class="stx-badge stx-badge--outline" title="平台定时指纹扫描：间隔内多次改写只保留最后状态">轮询</span>'}
            <br>${t.interval_sec}s</td>
          <td class="small">${t.keep_versions} 版</td>
          <td class="small">${badge}<br><span class="text-muted">${t.last_run_at ? esc(t.last_run_at.slice(0, 19).replace("T", " ")) : ""}</span></td>
          <td class="text-end text-nowrap">
            <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runFileSync(${t.id})">同步</button>
            <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="fsShowVersions(${t.id})">版本</button>
            <button class="stx-btn stx-btn--sm ${t.enabled ?"btn-outline-warning" : "btn-outline-success"}" onclick="toggleFileSync(${t.id}, ${t.enabled ? 0 : 1})">${t.enabled ? "停用" : "启用"}</button>
            <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="editFileSync(${t.id})">编辑</button>
            <button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delFileSync(${t.id})">删除</button>
          </td></tr>`;
      }).join("") || '<tr><td colspan="8" class="text-center text-muted">暂无同步任务——源端零安装，平台周期指纹扫描仅拉取变更文件。</td></tr>';
    } catch (e) {
      tb.innerHTML = '<tr><td colspan="8" class="text-center text-danger">加载失败: ' + esc(e.message) + "</td></tr>";
    }
  }

  window.openFileSyncModal = async function (id) {
    let task = null;
    if (id) {
      try { task = (await api("GET", "/api/file-sync")).tasks.filter((t) => t.id === id)[0]; }
      catch (e) { toast("读取失败: " + e.message, "danger"); return; }
      if (!task) { toast("任务不存在", "danger"); return; }
    }
    const hosts = FILE_HOSTS || [];
    const wrap = document.createElement("dialog");
    wrap.className = "stx-modal stx-modal--lg";
    wrap.setAttribute("data-inline-editor", "");
    wrap.innerHTML = `
        <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-broadcast-pin"></i> ${id ? "编辑" : "新建"}文件实时同步</h3>
          <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
        <div class="stx-modal-body">
          <div class="row g-3">
            <div class="col-md-6"><label class="stx-label">任务名称 *</label>
              <input class="stx-input" id="fsm_name" value="${task ? esc(task.name) : ""}" placeholder="如 业务附件目录容灾同步"></div>
            <div class="col-md-6"><label class="stx-label">源主机（纳管；不选=本机 SSH）</label>
              <select class="stx-select" id="fsm_host">
                <option value="">本机（SSH 127.0.0.1 密钥）</option>
                ${hosts.map((h) => `<option value="${h.id}" ${task && Number(task.ssh_host_id) === Number(h.id) ? "selected" : ""}>${esc(h.name)}（${esc(h.host_key || "")}）</option>`).join("")}
              </select></div>
            <div class="col-12"><label class="stx-label">源路径（绝对路径，每行一个）*</label>
              <textarea class="stx-textarea" id="fsm_paths" rows="3" placeholder="/data/app/attachments&#10;/etc/myapp">${task ? esc((task.src_paths || []).join("\n")) : ""}</textarea></div>
            <div class="col-md-4"><label class="stx-label">捕获方式</label>
              <select class="stx-select" id="fsm_mode">
                <option value="poll" ${(!task || (task.mode || "poll") === "poll") ? "selected" : ""}>指纹轮询（无需 Agent）</option>
                <option value="event" ${task && task.mode === "event" ? "selected" : ""}>Agent 事件流（真 CDC）</option>
              </select>
              <div class="stx-hint" id="fsm_mode_hint">轮询：间隔内的多次改写只留最后状态。</div></div>
            <div class="col-md-4"><label class="stx-label">同步间隔（秒）</label>
              <input class="stx-input" id="fsm_interval" type="number" min="30" value="${task ? task.interval_sec : 60}"></div>
            <div class="col-md-4"><label class="stx-label">版本保留</label>
              <input class="stx-input" id="fsm_keep" type="number" min="1" value="${task ? task.keep_versions : 10}"></div>
            <div class="col-12"><label class="stx-label">排除（glob，逗号分隔，可空）</label>
              <input class="stx-input" id="fsm_ex" value="${task ? esc((task.excludes || []).join(",")) : "*.tmp,*.log"}"></div>
            <div class="col-12"><label class="stx-check" for="fsm_enabled"><input class="stx-switch" type="checkbox" id="fsm_enabled" ${!task || task.enabled ? "checked" : ""}>启用（调度器按间隔自动同步）</label></div>
          </div>
          <div class="stx-hint mt-2" id="fsm_mode_tip">首轮为全量基线，之后每轮只拉取新增/变更文件（sha256+size+mtime 指纹比对），删除文件记入版本 .deleted.txt。</div>
        </div>
        <footer class="stx-modal-foot">
          <button type="button" class="stx-btn stx-btn--outline" data-close>取消</button>
          <button type="button" class="stx-btn" id="fsm_save">保存</button>
        </footer>`;
    (document.querySelector('main') || document.body).appendChild(wrap);
    const modal = STX.modal(wrap);
    wrap.addEventListener("stx:closed", () => { try { wrap.remove(); } catch (e) { /* noop */ } });
    const modeSel = wrap.querySelector("#fsm_mode");
    const syncModeTip = () => {
      const event = modeSel.value === "event";
      wrap.querySelector("#fsm_mode_hint").textContent = event
        ? "事件流：间隔内每次变更都捕获（需目标机 Agent 1.5+）。"
        : "轮询：间隔内的多次改写只留最后状态。";
      wrap.querySelector("#fsm_mode_tip").innerHTML = event
        ? "事件模式由目标机 <b>Agent</b> 用 inotify 记录每一次文件事件，平台按事件增量拉取"
          + "（真 CDC 语义）；首次订阅或 Agent 重启时会自动做一次全量基线兜底；"
          + "Agent 不可用时如实回退轮询并在任务状态里说明原因。"
        : "首轮为全量基线，之后每轮只拉取新增/变更文件（sha256+size+mtime 指纹比对），"
          + "删除文件记入版本 <code>.deleted.txt</code>。";
    };
    modeSel.addEventListener("change", syncModeTip);
    syncModeTip();

    wrap.querySelector("#fsm_save").onclick = async () => {
      const body = {
        name: wrap.querySelector("#fsm_name").value.trim(),
        ssh_host_id: wrap.querySelector("#fsm_host").value || null,
        src_paths: wrap.querySelector("#fsm_paths").value.split("\n").map((s) => s.trim()).filter(Boolean),
        excludes: wrap.querySelector("#fsm_ex").value.split(",").map((s) => s.trim()).filter(Boolean),
        interval_sec: Number(wrap.querySelector("#fsm_interval").value) || 60,
        keep_versions: Number(wrap.querySelector("#fsm_keep").value) || 10,
        enabled: wrap.querySelector("#fsm_enabled").checked,
        mode: modeSel.value,
      };
      try {
        const saved = id ? await api("PUT", "/api/file-sync/" + id, body)
                         : await api("POST", "/api/file-sync", body);
        toast("已保存", "success");
        modal.close();
        await loadFileSync();
        // 事件模式保存后立刻探测能力：不支持就当场说清原因，别等跑起来才回退
        if (body.mode === "event") {
          const nid = id || (saved && saved.id);
          if (nid) {
            try {
              const cap = await api("GET", `/api/file-sync/${nid}/event-capability`);
              if (cap.supported) {
                toast("事件模式已就绪（Agent 支持 inotify）", "success");
              } else {
                toast("事件模式暂不可用，将回退指纹轮询：" + (cap.reason || ""), "warning");
              }
            } catch (e) { /* 能力探测失败不影响已保存的配置 */ }
          }
        }
      } catch (e) { toast("保存失败: " + e.message, "danger"); }
    };
    modal.show();
  };

  window.editFileSync = (id) => window.openFileSyncModal(id);

  window.runFileSync = async function (id) {
    toast("同步执行中…", "warning");
    try {
      const d = await api("POST", `/api/file-sync/${id}/run`, {});
      const r = d.result || {};
      toast(d.ok
        ? `同步完成：${r.status === "no_change" ? "无变更（共 " + r.total_files + " 文件）" : "拉取 " + (r.new || 0) + " 文件 / " + BKP.humanSize(r.bytes || 0) + (r.failed ? "，失败 " + r.failed : "")}`
        : "同步失败", d.ok ? "success" : "danger", 6000);
      await loadFileSync();
    } catch (e) { toast("同步失败: " + e.message, "danger"); }
  };

  window.toggleFileSync = async function (id, enabled) {
    try {
      await api("PUT", `/api/file-sync/${id}`, { enabled: !!enabled });
      toast(enabled ? "已启用" : "已停用");
      await loadFileSync();
    } catch (e) { toast(e.message, "danger"); }
  };

  window.delFileSync = async function (id) {
    const ok = await confirmDialog({ title: "删除同步任务？", message: "仅删除任务配置；已同步的版本目录保留在磁盘。", confirmText: "删除", danger: true });
    if (!ok) return;
    try { await api("DELETE", `/api/file-sync/${id}`); toast("已删除"); await loadFileSync(); }
    catch (e) { toast(e.message, "danger"); }
  };

  window.fsShowVersions = async function (id) {
    try {
      const d = await api("GET", `/api/file-sync/${id}/versions`);
      const vs = d.versions || [];
      const wrap = document.createElement("dialog");
      wrap.className = "stx-modal";
      wrap.innerHTML = `
          <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-layers"></i> 同步版本（任务 ${id}）</h3>
            <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
          <div class="stx-modal-body">
            ${vs.length ? '<table class="stx-table stx-table--compact"><thead><tr><th>版本</th><th>文件数</th><th>大小</th></tr></thead><tbody>' +
              vs.map((v) => `<tr><td><code>${esc(v.version)}</code></td><td>${v.files}</td><td>${BKP.humanSize(v.size_bytes || 0)}</td></tr>`).join("") + "</tbody></table>"
            : '<div class="text-muted small">暂无版本（尚未执行同步）</div>'}
          </div>`;
      document.body.appendChild(wrap);
      const modal = STX.modal(wrap);
      wrap.addEventListener("stx:closed", () => { try { wrap.remove(); } catch (e) { /* noop */ } });
      modal.show();
    } catch (e) { toast(e.message, "danger"); }
  };

  async function initFileBackup() {
    const ftmEl = document.getElementById("fileTaskModal");
    if (ftmEl) {
      fileTaskModal = { show: openFileWizardPage, hide: closeFileWizardPage };
      bindFileWizard();
    }
    const hmEl = document.getElementById("hostModal");
    if (hmEl) hostModal = STX.modal(hmEl);
    bindFileTaskFormEvents();
    bindHostFormEvents();
    await loadAgentHosts();   // Agent 主机候选（文件任务远程主机下拉的「免 SSH」分组）
    if ($("fsTaskTable")) loadFileSync();   // 旧版内嵌文件同步卡片（已独立成 /file-sync 页）
    const ftsBtn = $("fileTaskSaveBtn");
    if (ftsBtn) ftsBtn.onclick = saveFileTask;
    const hsBtn = $("hostSaveBtn");
    if (hsBtn) hsBtn.onclick = saveHost;
    const nftBtn = $("newFileTaskBtn");
    if (nftBtn) nftBtn.onclick = () => openFileTaskModal(null);
    const nhBtn = $("newHostBtn");
    if (nhBtn) nhBtn.onclick = () => openHostModal(null);
    await loadHosts();
    await loadFileTasks();
  }
  window.refreshFileBackup = async () => { await loadHosts(); await loadFileTasks(); };

  /** 「实时备份 → 文件」独立页面：同步任务列表 + 弹窗所需的纳管主机数据。 */
  async function initFileSync() {
    try { await loadHosts(); }        // 弹窗源主机下拉用 FILE_HOSTS（本页无主机表格，只刷新缓存）
    catch (e) { console.warn("[initFileSync] 主机列表加载失败:", e); }
    await loadFileSync();
  }
  window.initFileSync = initFileSync;

  // ===================================================================
  // 文件迁移（「数据迁移 → 文件迁移」）：主机间目录对拷 + 校验
  // ===================================================================
  let fmHosts = null;
  let fmModal = null;
  let fmJobs = [];
  let fmPollTimer = null;

  async function loadFmHosts(force) {
    if (!force && fmHosts) return fmHosts;
    try {
      const r = await api("GET", "/api/file-migrate/hosts");
      fmHosts = r.items || [];
    } catch (e) { fmHosts = []; }
    return fmHosts;
  }

  function fmHostName(ref) {
    const r = String(ref || "");
    if (!r) return "本机";
    const h = (fmHosts || []).find((x) => x.ref === r);
    if (h) return h.name + "（" + h.channel + "）";
    return r;
  }

  function fillFmHostSelect(sel, cur) {
    if (!sel) return;
    const items = fmHosts || [];
    const opt = (h) => `<option value="${esc(h.ref)}">${esc(h.channel)} · ${esc(h.name)}（${esc(h.hostname)}）</option>`;
    const groups = { local: [], ssh: [], agent: [] };
    items.forEach((h) => (groups[h.kind] || groups.ssh).push(h));
    let html = "";
    if (groups.local.length) html += groups.local.map(opt).join("");
    if (groups.ssh.length) html += '<optgroup label="SSH 主机">' + groups.ssh.map(opt).join("") + "</optgroup>";
    if (groups.agent.length) html += '<optgroup label="Agent 主机（免 SSH）">' + groups.agent.map(opt).join("") + "</optgroup>";
    sel.innerHTML = html || '<option value="">（无可选主机）</option>';
    if (cur !== undefined && cur !== null && cur !== "") sel.value = cur;
  }

  function fmBadge(status) {
    const s = String(status || "");
    if (s === "success") return '<span class="stx-badge stx-badge--success">成功</span>';
    if (s === "failed") return '<span class="stx-badge stx-badge--danger">失败</span>';
    if (s === "running") return '<span class="stx-badge stx-badge--primary"><i class="bi bi-arrow-repeat"></i> 执行中</span>';
    return '<span class="stx-badge stx-badge--neutral">未执行</span>';
  }

  async function loadFmJobs() {
    const tb = $("fmJobTable");
    if (!tb) return;
    await loadFmHosts();
    try {
      const r = await api("GET", "/api/file-migrate/jobs");
      fmJobs = r.items || [];
    } catch (e) { fmJobs = []; }
    const pg = Pager.slice("fmJobs", fmJobs);
    tb.innerHTML = pg.list.map((j, i) => {
      const verify = { sha256: "SHA256", size: "大小", none: "不校验" }[j.verify_mode] || j.verify_mode;
      return `<tr>
        <td>${pg.startNo + i}</td>
        <td>${esc(j.name)}${j.last_message ? `<div class="small text-muted text-truncate" style="max-width:260px" title="${esc(j.last_message)}">${esc(j.last_message)}</div>` : ""}</td>
        <td class="small">${esc(fmHostName(j.src_ref))}<br><code>${esc(j.src_path)}</code></td>
        <td class="small">${esc(fmHostName(j.dst_ref))}<br><code>${esc(j.dst_path)}</code></td>
        <td>${j.mode === "overlay" ? "合并" : "覆盖"}</td>
        <td>${esc(verify)}</td>
        <td>${fmBadge(j.last_status)}</td>
        <td class="small">${j.last_run_at ? esc(fmtTime(j.last_run_at)) : "-"}</td>
        <td class="text-end" style="white-space:nowrap">
          <button class="btn-row btn-row-primary" onclick="runFmJob(${j.id})" title="立即执行一次迁移（后台运行，进度见下方记录）"><i class="bi bi-play-circle"></i> 执行</button>
          <button class="btn-row" onclick="loadFmRecords(${j.id})" title="只看该作业的执行记录"><i class="bi bi-clock-history"></i> 记录</button>
          <button class="btn-row" onclick="openFmJob(${j.id})" title="编辑"><i class="bi bi-pencil"></i> 编辑</button>
          <button class="btn-row btn-row-danger" onclick="delFmJob(${j.id})" title="删除作业（记录一并删除）"><i class="bi bi-trash"></i> 删除</button>
        </td>
      </tr>`;
    }).join("") || '<tr><td colspan="9" class="text-center text-muted">还没有迁移作业，点右上角「新建迁移」</td></tr>';
    Pager.attach("fmJobs", tb, pg.page, pg.pages, pg.total, loadFmJobs);
  }
  window.loadFmJobs = loadFmJobs;

  window.openFmJob = async (id) => {
    const form = $("fmJobForm");
    if (form) form.reset();
    await loadFmHosts();
    const modalEl = document.getElementById("fmJobModal");
    if (modalEl && !fmModal) fmModal = STX.modal(modalEl);
    let job = null;
    if (id) {
      job = (fmJobs || []).find((x) => Number(x.id) === Number(id)) ||
            ((await api("GET", "/api/file-migrate/jobs")).items || []).find((x) => Number(x.id) === Number(id));
      if (!job) { toast("作业不存在", "danger"); return; }
      $("fmJobModalTitle").textContent = "编辑文件迁移";
      $("fm_id").value = job.id;
      $("fm_name").value = job.name || "";
      $("fm_mode").value = job.mode || "full";
      $("fm_verify").value = job.verify_mode || "sha256";
      $("fm_src_path").value = job.src_path || "";
      $("fm_dst_path").value = job.dst_path || "";
      $("fm_excludes").value = job.excludes || "";
      $("fm_note").value = job.note || "";
      $("fm_skip_unchanged").checked = !!job.skip_unchanged;
      $("fm_enabled").checked = !!job.enabled;
    } else {
      $("fmJobModalTitle").textContent = "新建文件迁移";
      $("fm_id").value = "";
      $("fm_mode").value = "full";
      $("fm_verify").value = "sha256";
      $("fm_skip_unchanged").checked = true;
      $("fm_enabled").checked = true;
      $("fm_name").value = "";
      $("fm_src_path").value = "";
      $("fm_dst_path").value = "";
      $("fm_excludes").value = "";
      $("fm_note").value = "";
    }
    fillFmHostSelect($("fm_src_ref"), job ? job.src_ref : "");
    fillFmHostSelect($("fm_dst_ref"), job ? job.dst_ref : "");
    if (fmModal) fmModal.show();
  };

  window.saveFmJob = async () => {
    const id = ($("fm_id") || {}).value || "";
    const data = {
      name: ($("fm_name") || {}).value || "",
      mode: ($("fm_mode") || {}).value || "full",
      verify_mode: ($("fm_verify") || {}).value || "sha256",
      src_ref: ($("fm_src_ref") || {}).value || "",
      src_path: (($("fm_src_path") || {}).value || "").trim(),
      dst_ref: ($("fm_dst_ref") || {}).value || "",
      dst_path: (($("fm_dst_path") || {}).value || "").trim(),
      excludes: ($("fm_excludes") || {}).value || "",
      note: ($("fm_note") || {}).value || "",
      skip_unchanged: !!($("fm_skip_unchanged") || {}).checked,
      enabled: !!($("fm_enabled") || {}).checked,
    };
    if (!data.name.trim()) { toast("请填写作业名称", "danger"); return; }
    if (!data.src_path || !data.dst_path) { toast("源目录与目标目录均为必填", "danger"); return; }
    try {
      if (id) { await api("PUT", `/api/file-migrate/jobs/${id}`, data); toast("作业已更新"); }
      else { await api("POST", "/api/file-migrate/jobs", data); toast("作业已创建"); }
      if (fmModal) fmModal.close();
      await loadFmJobs();
    } catch (e) { toast("保存失败: " + (e.message || e), "danger"); }
  };

  window.runFmJob = async (id) => {
    const job = (fmJobs || []).find((x) => Number(x.id) === Number(id)) || {};
    const ok = await confirmDialog({
      title: "执行文件迁移？",
      message: "将把源目录「" + (job.src_path || "") + "」迁移到目标「" + (job.dst_path || "") +
               "」；校验方式：" + ({ sha256: "逐文件 SHA256", size: "文件大小", none: "不校验" }[job.verify_mode] || "-") +
               "。迁移经平台中转，大目录请确认磁盘余量。",
      confirmText: "开始迁移", danger: false,
    });
    if (!ok) return;
    try {
      await api("POST", `/api/file-migrate/jobs/${id}/run`);
      toast("已提交执行，正在轮询进度…");
      await loadFmRecords(id);
      pollFmRecords();
    } catch (e) { toast("执行失败: " + (e.message || e), "danger"); }
  };

  window.delFmJob = async (id) => {
    const ok = await confirmDialog({
      title: "删除该迁移作业？", message: "作业与其执行记录一并删除，已迁移的数据不受影响。",
      confirmText: "删除", danger: true,
    });
    if (!ok) return;
    try { await api("DELETE", `/api/file-migrate/jobs/${id}`); toast("已删除"); await loadFmJobs(); await loadFmRecords(); }
    catch (e) { toast("删除失败: " + (e.message || e), "danger"); }
  };

  let fmRecFilter = 0;
  async function loadFmRecords(jobId) {
    const tb = $("fmRecTable");
    if (!tb) return;
    fmRecFilter = jobId || 0;
    try {
      const r = await api("GET", "/api/file-migrate/records" + (jobId ? "?job_id=" + jobId : ""));
      const rows = r.items || [];
      const pg = Pager.slice("fmRecords", rows);
      window.__fmRecords = rows;
      tb.innerHTML = pg.list.map((x, i) => {
        const job = (fmJobs || []).find((j) => Number(j.id) === Number(x.job_id)) || {};
        const verify = x.verify_mode ? (({ sha256: "SHA256", size: "大小", none: "不校验" }[x.verify_mode]) || x.verify_mode) : "-";
        const vOk = x.verify_ok ? '<span class="stx-badge stx-badge--success">通过</span>' : '<span class="stx-badge stx-badge--danger">未通过</span>';
        return `<tr>
          <td>${pg.startNo + i}</td>
          <td class="small">${esc(fmtTime(x.started_at))}</td>
          <td>${esc(job.name || ("作业 " + x.job_id))}</td>
          <td>${fmBadge(x.status)}</td>
          <td>${x.files_copied || 0}${x.files_skipped ? ` <span class="text-muted small">(跳过 ${x.files_skipped})</span>` : ""}</td>
          <td>${x.bytes_copied ? esc(BKP.humanSize(x.bytes_copied)) : "-"}</td>
          <td>${verify !== "-" ? verify + " " + vOk : "-"}</td>
          <td>${x.duration_sec != null ? esc(x.duration_sec) + "s" : "-"}</td>
          <td class="text-end">
            <button class="btn-row" onclick="fmShowDetail(${x.id})" title="查看迁移明细日志与校验差异"><i class="bi bi-terminal"></i> 明细</button>
          </td>
        </tr>`;
      }).join("") || '<tr><td colspan="9" class="text-center text-muted">暂无执行记录</td></tr>';
      Pager.attach("fmRecords", tb, pg.page, pg.pages, pg.total, () => loadFmRecords(fmRecFilter));
    } catch (e) { tb.innerHTML = `<tr><td colspan="9" class="text-center text-danger">加载失败: ${esc(e.message || e)}</td></tr>`; }
  }
  window.loadFmRecords = loadFmRecords;

  function pollFmRecords() {
    if (fmPollTimer) clearTimeout(fmPollTimer);
    let n = 0;
    const tick = async () => {
      n += 1;
      await loadFmRecords(fmRecFilter);
      const rows = window.__fmRecords || [];
      const running = rows.some((x) => x.status === "running");
      await loadFmJobs();
      if (running && n < 120) fmPollTimer = setTimeout(tick, 2500);
      else { fmPollTimer = null; if (!running) toast("迁移任务已结束，可在记录里查看校验结果", "success"); }
    };
    fmPollTimer = setTimeout(tick, 1500);
  }

  window.fmShowDetail = async (rid) => {
    const rows = window.__fmRecords || [];
    const x = rows.find((r) => Number(r.id) === Number(rid));
    if (!x) return;
    let vres = {};
    try { vres = JSON.parse(x.verify_detail || "{}"); } catch (e) { vres = {}; }
    const diffs = (vres.diff || []).map((d) => `<li>${esc(d)}</li>`).join("");
    const wrap = document.createElement("dialog");
    wrap.className = "stx-modal stx-modal--lg";
    wrap.innerHTML = `
        <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-terminal"></i> 迁移明细</h3>
          <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
        <div class="stx-modal-body">
          <div class="mb-2"><b>结论：</b>${esc(x.message || "-")}</div>
          <div class="mb-2"><b>校验：</b>${esc(vres.mode || x.verify_mode || "-")}，
            检查 ${vres.checked || 0} 个文件，差异 ${(vres.diff || []).length} 处</div>
          ${diffs ? `<div class="mb-2"><b>差异：</b><ul class="small">${diffs}</ul></div>` : ""}
          <pre class="small bg-light p-2 rounded" style="max-height:320px;overflow:auto">${esc(x.detail_log || "-")}</pre>
        </div>
        <footer class="stx-modal-foot"><button type="button" class="stx-btn stx-btn--outline" data-close>关闭</button></footer>`;
    document.body.appendChild(wrap);
    const m = STX.modal(wrap);
    wrap.addEventListener("stx:closed", () => { try { wrap.remove(); } catch (e) { /* noop */ } });
    m.show();
  };

  async function initFileMigrate() {
    const el = document.getElementById("fmJobModal");
    if (el) fmModal = STX.modal(el);
    const btn = $("newFmJobBtn");
    if (btn) btn.onclick = () => openFmJob(null);
    const saveBtn = $("fmJobSaveBtn");
    if (saveBtn) saveBtn.onclick = saveFmJob;
    await loadFmHosts(true);
    await loadFmJobs();
    await loadFmRecords();
  }
  window.initFileMigrate = initFileMigrate;
  window.importFileTasksCsv = () => {
    const inp = document.createElement("input");
    inp.type = "file"; inp.accept = ".xlsx,.xlsm,.csv";
    inp.onchange = async () => {
      if (!inp.files[0]) return;
      const fd = new FormData(); fd.append("file", inp.files[0]);
      try {
        const res = await fetch("/api/tasks/import", { method: "POST", body: fd });
        const d = await res.json();
        if (!res.ok) { toast(d.error || "导入失败", "danger"); return; }
        if (window.showImportReport) window.showImportReport("文件备份任务导入结果", d);
        await loadFileTasks();
      } catch (e) { toast("导入失败: " + e.message, "danger"); }
    };
    inp.click();
  };

  // ------------------------- 数据同步 -------------------------
  let syncModal = null;

  async function loadSyncTasks() {
    const tasks = await api("GET", "/api/sync/tasks");
    const pg = Pager.slice("syncTasks", tasks);
    $("syncTaskTable").innerHTML = pg.list.map((t, mi) => {
      const src = t.source_type === "managed"
        ? `托管任务：${esc(t.source_task_name || "已删除任务")}`
        : `${esc(t.src_db_display || t.src_db_type)} : ${esc(t.src_host || "")}`;
      const dst = `${esc(t.tgt_db_display || t.tgt_db_type)} : ${esc(t.tgt_host || "")}`;
      return `<tr>
        <td>${pg.startNo + mi}</td><td>${esc(t.name)}</td>
        <td class="text-truncate" style="max-width:180px">${src}</td>
        <td class="text-truncate" style="max-width:180px">${dst}</td>
        <td>${scheduleCell(t)}</td>
        <td>${t.enabled ? statusBadge(t.last_status || "never") : '<span class="stx-badge stx-badge--neutral">' + T("已停用") + '</span>'}</td>
        <td>${fmtTime(t.last_run_at) || "-"}</td>
        <td class="text-end">
          <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runSync(${t.id})">同步</button>
          <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="editSync(${t.id})">编辑</button>
          <button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delSync(${t.id})">删除</button>
        </td>
      </tr>`;
    }).join("") ||
      '<tr><td colspan="8" class="text-muted text-center">暂无同步任务，点击右上角"新建同步任务"</td></tr>';
    Pager.attach("syncTasks", $("syncTaskTable"), pg.page, pg.pages, pg.total, loadSyncTasks);
  }

  async function loadSyncRecords() {
    const recs = await api("GET", "/api/sync/records");
    const pg = Pager.slice("syncRecords", recs);
    $("syncRecordTable").innerHTML = pg.list.map((r, ri) =>
      `<tr><td>${pg.startNo + ri}</td><td>${esc(r.sync_name || r.sync_task_id)}</td>
       <td>${fmtTime(r.started_at)}</td><td>${fmtTime(r.finished_at)}</td>
       <td>${statusBadge(r.status)}</td><td>${esc(r.message || "")}</td></tr>`).join("") ||
      '<tr><td colspan="6" class="text-muted text-center">暂无同步记录</td></tr>';
    Pager.attach("syncRecords", $("syncRecordTable"), pg.page, pg.pages, pg.total, loadSyncRecords);
  }

  function bindSyncFormEvents() {
    $("s_source_type").onchange = () => {
      const v = $("s_source_type").value;
      document.querySelectorAll(".s-managed-only").forEach((el) => el.classList.toggle("d-none", v !== "managed"));
      document.querySelectorAll(".s-manual-only").forEach((el) => el.classList.toggle("d-none", v !== "manual"));
    };
    $("s_schedule_type").onchange = () => {
      const v = $("s_schedule_type").value;
      $("s_cron_wrap").classList.toggle("d-none", v !== "cron");
      $("s_interval_wrap").classList.toggle("d-none", v !== "interval");
    };
  }

  async function openSyncModal(task) {
    $("syncForm").reset();
    // 同步任务的类型必须是同步插件注册表里的库型（sync_types）：原先用
    // db_types（备份引擎全集）会列出 redis/mongodb/neo4j/opengauss 等
    // 无法同步的类型，选了之后任务必然失败。
    if (window.BKP && BKP.ensureMeta) {
      try { await BKP.ensureMeta(); } catch (e) { /* 内部已兜底 */ }
    }
    const syncTypeOpts = { typesKey: "sync_types" };
    fillDbTypeSelect($("s_src_db_type"), [], syncTypeOpts);
    fillDbTypeSelect($("s_tgt_db_type"), [], syncTypeOpts);
    const dbTasks = await api("GET", "/api/tasks?db_type_exclude=file");
    $("s_source_task_id").innerHTML = dbTasks.map((t) =>
      `<option value="${t.id}">${esc(t.name)} (${esc(t.db_display_name || t.db_type)})</option>`).join("") ||
      '<option value="">无可用已纳管数据库</option>';
    if (task) {
      $("syncModalTitle").textContent = "编辑同步任务";
      $("s_id").value = task.id;
      $("s_name").value = task.name || "";
      $("s_source_type").value = task.source_type || "managed";
      $("s_source_task_id").value = task.source_task_id || "";
      $("s_src_db_type").value = task.src_db_type || "";
      $("s_src_host").value = task.src_host || "";
      $("s_src_port").value = task.src_port || "";
      $("s_src_username").value = task.src_username || "";
      $("s_src_db_name").value = task.src_db_name || "";
      $("s_tgt_db_type").value = task.tgt_db_type || "";
      $("s_tgt_host").value = task.tgt_host || "";
      $("s_tgt_port").value = task.tgt_port || "";
      $("s_tgt_username").value = task.tgt_username || "";
      $("s_tgt_db_name").value = task.tgt_db_name || "";
      $("s_schedule_type").value = task.schedule_type || "none";
      $("s_cron_expr").value = task.cron_expr || "";
      $("s_interval_minutes").value = task.interval_minutes || 60;
      $("s_enabled").checked = !!task.enabled;
      if ($("s_exclude_tables")) $("s_exclude_tables").value =
        (task.exclude_tables || []).join(", ");
    } else {
      $("syncModalTitle").textContent = "新建同步任务";
      $("s_id").value = "";
      $("s_source_type").value = "managed";
      $("s_schedule_type").value = "none";
      $("s_enabled").checked = true;
      $("s_src_db_type").value = "mysql";
      $("s_tgt_db_type").value = "mysql";
      if ($("s_exclude_tables")) $("s_exclude_tables").value = "";
    }
    $("s_source_type").dispatchEvent(new Event("change"));
    $("s_schedule_type").dispatchEvent(new Event("change"));
    syncModal.show();
  }

  async function saveSync() {
    const id = $("s_id").value;
    const num = (v) => (v === "" || v == null ? null : Number(v));
    const stype = $("s_source_type").value;
    const data = {
      name: $("s_name").value,
      source_type: stype,
      source_task_id: stype === "managed" ? num($("s_source_task_id").value) : null,
      src_db_type: stype === "manual" ? $("s_src_db_type").value : null,
      src_host: stype === "manual" ? $("s_src_host").value : null,
      src_port: stype === "manual" ? num($("s_src_port").value) : null,
      src_username: stype === "manual" ? $("s_src_username").value : null,
      src_password: stype === "manual" ? $("s_src_password").value : null,
      src_db_name: stype === "manual" ? $("s_src_db_name").value : null,
      tgt_db_type: $("s_tgt_db_type").value,
      tgt_host: $("s_tgt_host").value,
      tgt_port: num($("s_tgt_port").value),
      tgt_username: $("s_tgt_username").value,
      tgt_password: $("s_tgt_password").value,
      tgt_db_name: $("s_tgt_db_name").value,
      schedule_type: $("s_schedule_type").value,
      cron_expr: $("s_cron_expr").value,
      interval_minutes: num($("s_interval_minutes").value),
      enabled: $("s_enabled").checked ? 1 : 0,
      exclude_tables: ($("s_exclude_tables") && $("s_exclude_tables").value || "")
        .split(",").map((s) => s.trim()).filter(Boolean),
    };
    if (!data.name) { toast("请填写同步任务名称", "danger"); return; }
    if (stype === "manual" && (!data.src_db_type || !data.src_host)) { toast("请填写源数据库类型与主机", "danger"); return; }
    if (!data.tgt_db_type || !data.tgt_host) { toast("请填写目标数据库类型与主机", "danger"); return; }
    try {
      let resp;
      if (id) { resp = await api("PUT", `/api/sync/tasks/${id}`, data); toast("同步任务已更新"); }
      else {
        resp = await api("POST", "/api/sync/tasks", data);
        toast("同步任务已创建");
        // 后端对未识别字段的告警（字段名写错会被静默忽略，必须提示）
        if (resp && resp.warnings && resp.warnings.length) {
          toast(resp.warnings.join("；"), "warning");
        }
      }
      syncModal.close();
      await loadSyncTasks(); await loadSyncRecords();
    } catch (e) { toast(e.message, "danger"); }
  }

  window.runSync = async (id) => {
    const ok = await confirmDialog({ title: "确认立即同步？", message: "将对源库执行一次数据同步到目标库。", confirmText: "立即同步", danger: false });
    if (!ok) return;
    try { const r = await api("POST", `/api/sync/tasks/${id}/run`); toast("同步完成：" + r.status); await loadSyncTasks(); await loadSyncRecords(); }
    catch (e) { toast(e.message, "danger"); }
  };
  window.editSync = async (id) => { const t = await api("GET", `/api/sync/tasks/${id}`); openSyncModal(t); };
  window.delSync = async (id) => {
    const ok = await confirmDialog({ title: "确认删除该同步任务？", message: "将删除该同步任务及全部同步记录，不可恢复。", confirmText: "删除", danger: true });
    if (!ok) return;
    try { await api("DELETE", `/api/sync/tasks/${id}`); toast("已删除"); await loadSyncTasks(); await loadSyncRecords(); }
    catch (e) { toast(e.message, "danger"); }
  };

  async function initSync() {
    const smEl = document.getElementById("syncModal");
    if (smEl) syncModal = STX.modal(smEl);
    bindSyncFormEvents();
    const ssBtn = $("syncSaveBtn");
    if (ssBtn) ssBtn.onclick = saveSync;
    const nsBtn = $("newSyncBtn");
    if (nsBtn) nsBtn.onclick = () => openSyncModal(null);
    await loadSyncTasks();
    await loadSyncRecords();
  }

  // ------------------------- 恢复记录 -------------------------
  window.restoreSel = window.restoreSel || new Set();
  async function initRestoreRecords() {
    const kw = ($("restoreRecordSearch")?.value || "").trim();
    const st = ($("restoreStatusFilter")?.value || "");
    // 类型筛选：与「备份记录」页共用一套分组（recTypeMatch / REC_TYPE_GROUPS）
    if (!window._restoreTypeFromUrl) {
      window._restoreTypeFromUrl = true;
      const qType = new URLSearchParams(location.search).get("type");
      if (qType && $("restoreTypeFilter")) $("restoreTypeFilter").value = qType;
    }
    const typeKey = ($("restoreTypeFilter")?.value || "");
    // source=all：把操作系统恢复作业（os_backup_records.kind='restore'）一并纳入，
    // 否则这些恢复轨迹在记录表收敛后无处可查。
    let url = kw ? "/api/restores?source=all&keyword=" + encodeURIComponent(kw)
      : "/api/restores?source=all";
    const rs0 = await api("GET", url);
    // 状态筛选（成功/失败）+ 类型筛选 + 保存到全局，方便"查看日志"按钮快速读取
    const rs = (st ? rs0.filter((r) => r.status === st) : rs0)
      .filter((r) => recTypeMatch(r, typeKey));
    window.RESTORE_RECORD_ROWS = rs;
    const pg = Pager.slice("restores", rs);
    $("restoreRecordsTable").innerHTML = pg.list.map((r, ri) => {
      // 异源行（操作系统恢复作业）：id 是 "os:<n>" 字符串，不能参与本页批量操作，
      // 「查看」走操作系统记录日志接口。
      if (r && r.is_unified) {
        return `<tr>
          <td><input type="checkbox" class="stx-checkbox" disabled title="来自操作系统记录表，不能参与本页批量操作"></td>
          <td>${pg.startNo + ri}</td>
          <td>${esc(String(r.record_id || "-"))}</td>
          <td>${esc(r.biz_label || r.task_name || "-")}</td>
          <td><code>${esc(r.host_ip || "-")}</code></td>
          <td>${esc(r.db_type_display || "-")}</td>
          <td>-</td>
          ${restoreVolumeCell(r)}
          <td>${esc(r.target_host || "-")}</td><td>${esc(r.target_db || "-")}</td>
          <td>${fmtTime(r.started_at)}</td><td>${statusBadge(r.status)}</td>
          <td>-</td><td class="text-truncate" style="max-width:260px" title="${esc(r.message || "")}">${esc(r.message || "")}</td>
          <td><button class="stx-btn stx-btn--sm stx-btn--outline" onclick="showOsRestoreLog(${Number(r.record_id)})">查看</button></td></tr>`;
      }
      // 收编为统一 fmtBizCell（原为内联拼装，缺 #id 且不走 R2）
      const checked = window.restoreSel.has(r.id) ? " checked" : "";
      return `<tr><td><input type="checkbox" class="stx-checkbox rs-sel" data-id="${r.id}"${checked}></td><td>${pg.startNo + ri}</td><td>${r.record_id}</td>
       <td>${fmtBizCell(r)}</td>
       <td><code>${esc(r.host_ip || "-")}</code></td>
       <td>${esc(r.db_type_display || r.db_type || "-")}</td>
       <td>${fmtTime(r.backup_started_at)}</td>
       ${restoreVolumeCell(r)}
       <td>${esc(r.target_host || "-")}</td><td>${esc(r.target_db || "-")}</td>
       <td>${fmtTime(r.started_at)}</td><td>${statusBadge(r.status)}</td>
       <td>${esc(r.operator || "-")}</td><td>${esc(r.message || "")}</td>
       <td><button class="stx-btn stx-btn--sm stx-btn--outline" onclick="showRestoreLog(${r.id})">查看</button></td></tr>`;
    }).join("") ||
      '<tr><td colspan="15" class="text-muted text-center">暂无恢复记录</td></tr>';
    Pager.attach("restores", $("restoreRecordsTable"), pg.page, pg.pages, pg.total, initRestoreRecords);
    const cnt = $("restoreSelCount");
    if (cnt) cnt.textContent = "已选 " + window.restoreSel.size + " 项";

    const sb = $("restoreRecordSearch");
    if (sb && !sb._wired) {
      sb._wired = true;
      sb.addEventListener("input", () => {
        clearTimeout(window._rrSearchTimer);
        window._rrSearchTimer = setTimeout(initRestoreRecords, 300);
      });
    }
    // 状态筛选
    const sf = $("restoreStatusFilter");
    if (sf && !sf._wired) {
      sf._wired = true;
      sf.addEventListener("change", initRestoreRecords);
    }
    // 类型筛选
    const tf = $("restoreTypeFilter");
    if (tf && !tf._wired) {
      tf._wired = true;
      tf.addEventListener("change", initRestoreRecords);
    }
    // 行选择（事件委托，翻页后仍有效）
    const tb = $("restoreRecordsTable");
    if (tb && !tb._selWired) {
      tb._selWired = true;
      tb.addEventListener("change", (ev) => {
        const cb = ev.target.closest(".rs-sel");
        if (!cb) return;
        const id = Number(cb.dataset.id);
        if (cb.checked) window.restoreSel.add(id);
        else window.restoreSel.delete(id);
        const cnt = $("restoreSelCount");
        if (cnt) cnt.textContent = "已选 " + window.restoreSel.size + " 项";
      });
    }
    // 全选/全不选（只作用于当前页展示的行）
    const head = $("restoreSelAll");
    if (head && !head._wired) {
      head._wired = true;
      head.addEventListener("change", () => {
        const boxes = document.querySelectorAll("#restoreRecordsTable .rs-sel");
        boxes.forEach((cb) => {
          const id = Number(cb.dataset.id);
          if (head.checked) window.restoreSel.add(id);
          else window.restoreSel.delete(id);
          cb.checked = head.checked;
        });
        const cnt = $("restoreSelCount");
        if (cnt) cnt.textContent = "已选 " + window.restoreSel.size + " 项";
      });
    }
  }

  // 弹窗展示恢复详细日志
  // 操作系统恢复作业的日志（记录在 os_backup_records，日志走专用接口）
  window.showOsRestoreLog = async (id) => {
    const el = $("restoreLogContent");
    const modalEl = $("restoreLogModal");
    if (el) el.textContent = "加载中…";
    if (modalEl) { try { STX.modal(modalEl).show(); } catch (e) { /* 弹窗不可用则退回 alert */ } }
    try {
      const d = await api("GET", `/api/os-backup/records/${id}/log`);
      const txt = d.text || d.message || "暂无详细日志";
      if (el) el.textContent = txt;
      else alert(txt);
    } catch (e) {
      const msg = "读取日志失败: " + (e.message || e);
      if (el) el.textContent = msg; else alert(msg);
    }
  };

  window.showRestoreLog = (id) => {
    const r = (window.RESTORE_RECORD_ROWS || []).find(x => x.id === id);
    const content = r?.detail_log || r?.message || "暂无详细日志";
    const el = $("restoreLogContent");
    if (el) el.textContent = content;
    const modalEl = $("restoreLogModal");
    if (modalEl) {
      const modal = STX.modal(modalEl);
      modal.show();
    }
  };

  // ------------------------- 巡检 -------------------------
  const inspBadge = (s) => {
    const m = { pass: ["badge-ok", "正常"], warn: ["badge-sim", "警告"], fail: ["badge-fail", "异常"] };
    const [c, t] = m[s] || ["bg-secondary", s || "-"];
    return `<span class="stx-badge ${c}">${t}</span>`;
  };

  async function loadInspections() {
    const rs = await api("GET", "/api/inspection/records");
    const pg = Pager.slice("inspections", rs);
    $("inspectionTable").innerHTML = pg.list.map((r, ri) => {
      const trig = r.triggered_by || "-";
      const trigBadge = trig === "schedule"
        ? '<span class="stx-badge stx-badge--info">定时</span>'
        : (trig === "manual" ? '<span class="stx-badge stx-badge--neutral">手动</span>' : esc(trig));
      return `<tr><td>${pg.startNo + ri}</td><td>${esc(r.task_name || r.task_id)}</td>
       <td>${esc((window.__dbTypeNames || {})[r.db_type] || r.db_type || "-")}</td><td>${inspBadge(r.status)}</td>
       <td class="text-truncate" style="max-width:360px" title="${esc(r.detail || "")}">${esc(r.detail || "")}</td>
       <td>${trigBadge}</td><td>${fmtTime(r.started_at)}</td></tr>`;
    }).join("") ||
      '<tr><td colspan="7" class="text-muted text-center">暂无巡检记录，点击右上角"立即巡检"</td></tr>';
    Pager.attach("inspections", $("inspectionTable"), pg.page, pg.pages, pg.total, loadInspections);
  }

  window.runInspection = async () => {
    try {
      const s = await api("POST", "/api/inspection/run", { triggered_by: "manual" });
      toast(`巡检完成：共 ${s.total} 项，异常 ${s.fail} 项，警告 ${s.warn} 项` +
            (s.fail ? "，已发送告警通知" : ""), s.fail ? "danger" : "dark");
      await loadInspections();
    } catch (e) { toast(e.message, "danger"); }
  };

  // 加载并渲染定时巡检配置
  async function loadInspectionSchedule() {
    try {
      const cfg = await api("GET", "/api/inspection/schedule");
      $("ins_enabled").checked = !!cfg.enabled;
      $("ins_cron").value = cfg.cron || "";
      const nr = cfg.next_run;
      $("ins_next_run").innerHTML = cfg.enabled
        ? (nr ? `<span class="text-success">${fmtTime(nr)}</span>` : '<span class="text-muted">已启用，等待首次触发</span>')
        : '<span class="text-muted">未启用</span>';
    } catch (e) { /* 忽略 */ }
  }

  async function initInspection() {
    $("runInspectionBtn").onclick = window.runInspection;
    const saveBtn = $("insSaveBtn");
    if (saveBtn) {
      saveBtn.onclick = async () => {
        const enabled = $("ins_enabled").checked;
        const cron = $("ins_cron").value.trim();
        try {
          const r = await api("POST", "/api/inspection/schedule", { enabled, cron });
          if (r.ok) {
            toast(r.enabled
              ? `定时巡检已启用，下一次：${fmtTime(r.next_run) || "稍后"}`
              : "已停用定时巡检", "success");
            await loadInspectionSchedule();
          }
        } catch (e) { toast(e.message || "保存失败", "danger", 6000); }
      };
    }
    await loadInspectionSchedule();
    await loadInspections();
  }
  window.refreshInspection = () => { loadInspections(); };
  window.exportInspection = (fmt) => { window.open("/api/inspection/records/export?format=" + (fmt || "csv"), "_blank"); };

  // ------------------------- 数据库部署 -------------------------
  let deployModal, deployLogModal;

  async function loadDeployments() {
    const deps = await api("GET", "/api/deploy");
    const pg = Pager.slice("deploys", deps);
    $("deployTable").innerHTML = pg.list.map((d, di) =>
      `<tr>
        <td>${pg.startNo + di}</td><td>${esc(d.name)}</td><td>${esc((window.__dbTypeNames || {})[d.db_type] || d.db_type || '-')}</td>
        <td>${esc(d.host_display || (d.host_id ? "主机 " + d.host_id : d.direct_host) || '-')}</td>
        <td class="text-truncate" style="max-width:150px" title="${esc(d.base_dir||'')}">${esc(d.base_dir || '-')}</td>
        <td>${d.port || '-'}</td>
        <td>${d.progress_pct ? `<div class="progress" style="height:6px"><div class="progress-bar bg-teal" style="width:${d.progress_pct}%"></div></div><small>${d.progress_pct}%</small>` : '-'}</td>
        <td>${statusBadge(d.status)}</td>
        <td>${fmtTime(d.started_at) || '-'}</td>
        <td class="text-end">
          ${d.status === 'running' ? '' : `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runDeploy(${d.id})">部署</button>`}
          <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="viewDeployLog(${d.id},'${esc(d.name)}')">日志</button>
          <button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delDeploy(${d.id})">删除</button>
        </td>
      </tr>`).join("") ||
      '<tr><td colspan="10" class="text-muted text-center">暂无部署，点击右上角"新建部署"</td></tr>';
    Pager.attach("deploys", $("deployTable"), pg.page, pg.pages, pg.total, loadDeployments);
  }
  window.loadDeployments = loadDeployments;

  window.viewDeployLog = async (id, name) => {
    $("logTitle").textContent = name;
    const el = $("deployLogContent");
    if (!el.dataset.deployId || Number(el.dataset.deployId) !== Number(id)) {
      el.textContent = "加载中...";
      el.dataset.deployId = id;
      el.dataset.lastLogLen = "0";
    }
    try {
      const d = await api("GET", `/api/deploy/${id}/log`);
      const logText = d.log || "(暂无日志)";
      const lastLen = parseInt(el.dataset.lastLogLen || "0", 10);
      if (logText.length !== lastLen) {
        // 只追加新增内容，避免全量替换导致闪烁/滚动复位
        if (lastLen > 0 && logText.startsWith(el.textContent)) {
          const appended = logText.slice(el.textContent.length);
          el.appendChild(document.createTextNode(appended));
        } else {
          el.textContent = logText;
        }
        el.dataset.lastLogLen = String(logText.length);
        // 保持滚动在底部
        el.scrollTop = el.scrollHeight;
      }
      deployLogModal.show();
      // 持续轮询直到状态不再是 running
      clearTimeout(window._deployLogTimer);
      if (d.status === "running") {
        window._deployLogTimer = setTimeout(() => window.viewDeployLog(id, name), 2000);
      } else {
        // 结束后 2 秒再拉一次最终日志
        window._deployLogTimer = setTimeout(() => window.viewDeployLog(id, name), 2000);
      }
    } catch (e) {
      el.textContent = "加载日志失败: " + e.message;
    }
  };

  window.runDeploy = async (id) => {
    const ok = await confirmDialog({title:"确认执行部署",message:"将通过 SSH 在目标主机上安装数据库，可能耗时较长，确认执行？",confirmText:"开始部署",danger:false,warnIcon:true});
    if (!ok) return;
    try {
      const r = await api("POST", `/api/deploy/${id}/run`);
      if (r.accepted) {
        toast("部署已开始，请查看日志监控进度", "success");
        await loadDeployments();
        setTimeout(() => window.viewDeployLog(id, "部署中"), 1000);
      }
    } catch (e) { toast(e.message, "danger"); }
  };

  window.delDeploy = async (id) => {
    const ok = await confirmDialog({title:"确认删除",message:"将删除该部署记录，已安装的数据库实例不会受影响。确认？",confirmText:"删除",danger:true});
    if (!ok) return;
    try { await api("DELETE", `/api/deploy/${id}`); toast("已删除"); await loadDeployments(); }
    catch (e) { toast(e.message, "danger"); }
  };

  function openDeployModal(dep) {
    // 隐藏所有扩展参数面板
    document.querySelectorAll(".d-extra-params").forEach(el => el.style.display = "none");
    if (!dep) {
      $("deployModalTitle").textContent = "新建部署";
      $("d_id").value = ""; $("d_name").value = ""; $("d_host_id").value = "";
      $("d_hostname").value = ""; $("d_root_password").value = "";
      $("d_version").value = "";
      $("d_package_path").value = ""; $("d_package_path_remote").value = "";
      $("d_package_file").value = ""; $("pkgFileInfo").textContent = "";
      _resetPkgProgress();
      $("d_db_type").value = "mysql";
      $("pkgSrcUpload").checked = true;
      $("hostModeManaged").checked = true;
      $("d_direct_host").value = ""; $("d_direct_port").value = 22;
      $("d_direct_user").value = "root"; $("d_direct_password").value = "";
      togglePkgSource();
      toggleHostMode();
      loadDefaultParams();  // 预填所有默认参数
    } else {
      $("deployModalTitle").textContent = "编辑部署";
      $("d_id").value = dep.id; $("d_name").value = dep.name || "";
      $("d_db_type").value = dep.db_type;
      if (dep.direct_host) {
        $("hostModeDirect").checked = true;
        $("d_direct_host").value = dep.direct_host || "";
        $("d_direct_port").value = dep.direct_port || 22;
        $("d_direct_user").value = dep.direct_user || "root";
        $("d_direct_password").value = dep.direct_password || "";
        $("d_host_id").value = "";
      } else {
        $("hostModeManaged").checked = true;
        $("d_host_id").value = dep.host_id || "";
        $("d_direct_host").value = ""; $("d_direct_port").value = 22;
        $("d_direct_user").value = "root"; $("d_direct_password").value = "";
      }
      toggleHostMode();
      $("d_base_dir").value = dep.base_dir || ""; $("d_data_dir").value = dep.data_dir || "";
      $("d_port").value = dep.port || ""; $("d_password").value = "";
      const pp = dep.package_path || "";
      if (pp.startsWith("/tmp/")) {
        $("pkgSrcRemote").checked = true;
        $("d_package_path_remote").value = pp;
        $("d_package_path").value = "";
        $("d_package_file").value = ""; $("pkgFileInfo").textContent = "";
      } else if (pp) {
        $("pkgSrcUpload").checked = true;
        $("d_package_path").value = pp;
        $("d_package_path_remote").value = "";
      } else {
        $("pkgSrcUpload").checked = true;
        $("d_package_path").value = ""; $("d_package_path_remote").value = "";
        $("d_package_file").value = ""; $("pkgFileInfo").textContent = "";
      }
      _resetPkgProgress();
      togglePkgSource();
      // 回填扩展参数
      let cfg = {};
      try { cfg = JSON.parse(dep.config_json || "{}"); } catch (e) {}
      $("d_version").value = cfg.version || "";
      $("d_hostname").value = cfg.hostname || "";
      $("d_root_password").value = "";
      // MYSQL
      $("d_mysql_charset").value = cfg.mysql_charset || "utf8mb4";
      $("d_mysql_max_conn").value = cfg.mysql_max_conn || 200;
      $("d_mysql_buffer").value = cfg.mysql_buffer || 512;
      $("d_mysql_server_id").value = cfg.mysql_server_id || 1;
      $("d_mysql_binlog").value = cfg.mysql_binlog !== undefined ? cfg.mysql_binlog : 1;
      // PG
      $("d_pg_encoding").value = cfg.pg_encoding || "UTF8";
      $("d_pg_max_conn").value = cfg.pg_max_conn || 100;
      $("d_pg_shared_buf").value = cfg.pg_shared_buf || "128MB";
      $("d_pg_wal").value = cfg.pg_wal || "replica";
      $("d_pg_locale").value = cfg.pg_locale || "zh_CN.UTF-8";
      // Oracle
      $("d_ora_sid").value = cfg.ora_sid || "orcl";
      $("d_ora_charset").value = cfg.ora_charset || "AL32UTF8";
      $("d_ora_ncharset").value = cfg.ora_ncharset || "AL16UTF16";
      $("d_ora_mem").value = cfg.ora_mem || 40;
      $("d_ora_cdb").value = cfg.ora_cdb !== undefined ? cfg.ora_cdb : 1;
      $("d_ora_pdb").value = cfg.ora_pdb || "pdb";
      $("d_ora_os_pwd").value = "";
      // Kingbase
      $("d_kb_mode").value = cfg.kb_mode || "pg";
      $("d_kb_encoding").value = cfg.kb_encoding || "UTF8";
      $("d_kb_max_conn").value = cfg.kb_max_conn || 200;
      $("d_kb_shared_buf").value = cfg.kb_shared_buf || "256MB";
      // Dameng
      $("d_dm_instance").value = cfg.dm_instance || "DMSERVER";
      $("d_dm_charset").value = cfg.dm_charset || 1;
      $("d_dm_page").value = cfg.dm_page || 32;
      $("d_dm_case").value = cfg.dm_case !== undefined ? cfg.dm_case : 1;
      $("d_dm_sysdba").value = cfg.dm_sysdba || "Dameng123";
      // Redis
      $("d_redis_maxmem").value = cfg.redis_maxmem || "1gb";
      $("d_redis_evict").value = cfg.redis_evict || "allkeys-lru";
      $("d_redis_aof").value = cfg.redis_aof || "yes";
      $("d_redis_cluster").value = cfg.redis_cluster || "";
      // MongoDB
      $("d_mongo_repl").value = cfg.mongo_repl || "";
      $("d_mongo_cache").value = cfg.mongo_cache || 1;
      $("d_mongo_auth").value = cfg.mongo_auth !== undefined ? cfg.mongo_auth : 1;
      onDeployTypeChange();
    }
    deployModal.show();
  }

  window.loadDefaultParams = () => {
    $("d_id").value && ($("d_id").value = ""); // 重置编辑状态
    const t = $("d_db_type").value;
    const defs = {
      mysql:    {base:"/usr/local/mysql",data:"/data/mysql",port:3306,version:"9.3.0",
                 mysql_charset:"utf8mb4",mysql_max_conn:"200",mysql_buffer:"512",mysql_server_id:"1",mysql_binlog:"1"},
      postgresql:{base:"/usr/local/pgsql",data:"/data/pgsql",port:5432,version:"16",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      oracle:   {base:"/u01/app/oracle",data:"/u01/oradata",port:1521,version:"19C",
                 ora_sid:"orcl",ora_charset:"AL32UTF8",ora_ncharset:"AL16UTF16",ora_mem:"40",ora_cdb:"1",ora_pdb:"pdb",ora_os_pwd:"oracle"},
      kingbase: {base:"/opt/Kingbase/ES/V9",data:"/data/kingbase",port:54321,version:"V9",
                 kb_mode:"pg",kb_encoding:"UTF8",kb_max_conn:"200",kb_shared_buf:"256MB"},
      dameng:   {base:"/opt/dmdbms",data:"/data/dmdbms",port:5236,version:"8",
                 dm_instance:"DMSERVER",dm_charset:"1",dm_page:"32",dm_case:"1",dm_sysdba:"Dameng123"},
      redis:    {base:"/usr/local/redis",data:"/data/redis",port:6379,version:"7.2",
                 redis_maxmem:"1gb",redis_evict:"allkeys-lru",redis_aof:"yes",redis_cluster:""},
      mongodb:  {base:"/usr/local/mongodb",data:"/data/mongodb",port:27017,version:"7.0",
                 mongo_repl:"",mongo_cache:"1",mongo_auth:"1"},
      opengauss:{base:"/opt/gaussdb5",data:"/data/gaussdb5/data/db1",port:26000,version:"6.0.0",
                 og_os_user:"omm",og_app_user:"gaussadmin",og_init_pwd:"Gauss@123"},
      // ---- 同族扩展（2026-11-29）：与上面同内核，默认值只是合理起点 ----
      mariadb:  {base:"/usr/local/mariadb",data:"/data/mariadb",port:3307,version:"10.11",
                 mysql_charset:"utf8mb4",mysql_max_conn:"200",mysql_buffer:"512",
                 mysql_server_id:"1",mysql_binlog:"1"},
      percona:  {base:"/usr/local/percona",data:"/data/percona",port:3308,version:"8.0",
                 mysql_charset:"utf8mb4",mysql_max_conn:"200",mysql_buffer:"512",
                 mysql_server_id:"1",mysql_binlog:"1"},
      tdsql_mysql:{base:"/usr/local/tdsql",data:"/data/tdsql",port:3309,version:"8.0",
                 mysql_charset:"utf8mb4",mysql_max_conn:"200",mysql_buffer:"512",
                 mysql_server_id:"1",mysql_binlog:"1"},
      gbase:    {base:"/opt/gbase",data:"/data/gbase",port:5258,version:"8a",
                 mysql_charset:"utf8mb4",mysql_max_conn:"200",mysql_buffer:"512",
                 mysql_server_id:"1",mysql_binlog:"1"},
      polardb_mysql:{base:"/usr/local/polardb",data:"/data/polardb",port:3310,version:"8.0",
                 mysql_charset:"utf8mb4",mysql_max_conn:"200",mysql_buffer:"512",
                 mysql_server_id:"1",mysql_binlog:"1"},
      hotdb:    {base:"/usr/local/hotdb",data:"/data/hotdb",port:3323,version:"8.0",
                 mysql_charset:"utf8mb4",mysql_max_conn:"200",mysql_buffer:"512",
                 mysql_server_id:"1",mysql_binlog:"1"},
      highgo:   {base:"/opt/highgo",data:"/data/highgo",port:5866,version:"9",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      vastbase: {base:"/opt/vastbase",data:"/data/vastbase",port:5432,version:"V2",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      uxdb:     {base:"/opt/uxdb",data:"/data/uxdb",port:5432,version:"V6",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      antdb:    {base:"/opt/antdb",data:"/data/antdb",port:5432,version:"7",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      fusiondb: {base:"/opt/fusiondb",data:"/data/fusiondb",port:5432,version:"9",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      sgrbdpg:  {base:"/opt/sgrdb",data:"/data/sgrdb",port:5432,version:"7",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      polardb_pg:{base:"/usr/local/polardbpg",data:"/data/polardbpg",port:1921,version:"11",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      tdsql_pg: {base:"/usr/local/tdsqlpg",data:"/data/tdsqlpg",port:11345,version:"10",
                 pg_encoding:"UTF8",pg_max_conn:"100",pg_shared_buf:"128MB",
                 pg_wal:"replica",pg_locale:"zh_CN.UTF-8"},
      mogdb:    {base:"/opt/mogdb",data:"/data/mogdb/data/db1",port:26000,version:"5.0",
                 og_os_user:"omm",og_app_user:"gaussadmin",og_init_pwd:"Gauss@123"},
    };
    const d = defs[t] || defs.mysql;
    // 核心参数
    $("d_base_dir").value = d.base; $("d_data_dir").value = d.data;
    $("d_port").value = d.port; $("d_version").value = d.version;
    // 高级参数（按类型填充）
    for (const k of Object.keys(d)) {
      if (k === "base" || k === "data" || k === "port" || k === "version") continue;
      const el = $("d_" + k);
      if (el) el.value = d[k];
    }
    onDeployTypeChange();
    toast("已加载 " + t + " 默认参数", "info");
  };

  function _resetPkgProgress() {
    const wrap = $("pkgUploadProgressWrap");
    if (wrap) wrap.classList.add("d-none");
    const bar = $("pkgUploadProgressBar");
    if (bar) { bar.style.width = "0%"; bar.setAttribute("aria-valuenow", "0"); }
    const txt = $("pkgUploadProgressText");
    if (txt) txt.textContent = "上传准备中...";
    const pct = $("pkgUploadProgressPct");
    if (pct) pct.textContent = "0%";
  }
  function _setPkgProgress(pct, text) {
    const wrap = $("pkgUploadProgressWrap");
    if (wrap) wrap.classList.remove("d-none");
    const bar = $("pkgUploadProgressBar");
    if (bar) { bar.style.width = pct + "%"; bar.setAttribute("aria-valuenow", String(pct)); }
    const t = $("pkgUploadProgressText");
    if (t) t.textContent = text || ("已上传 " + pct + "%");
    const p = $("pkgUploadProgressPct");
    if (p) p.textContent = pct + "%";
  }

  window.togglePkgSource = () => {
    const isUpload = $("pkgSrcUpload").checked;
    $("pkgUploadBlock").style.display = isUpload ? "" : "none";
    $("pkgRemoteBlock").style.display = isUpload ? "none" : "";
    _resetPkgProgress();
    if (isUpload) { $("d_package_path_remote").value = ""; }
    else { $("d_package_file").value = ""; $("pkgFileInfo").textContent = ""; $("d_package_path").value = ""; }
  };

  // 切换节点配置：纳管主机 vs 直接输入 IP
  window.toggleHostMode = () => {
    const managed = $("hostModeManaged").checked;
    $("hostManagedGroup").style.display = managed ? "" : "none";
    $("hostDirectGroup").style.display = managed ? "none" : "";
  };

  window.onDeployTypeChange = () => {
    const t = $("d_db_type").value;
    document.querySelectorAll(".d-extra-params").forEach(el => el.style.display = "none");
    // MariaDB 与 MySQL 部署参数基本一致，复用同一参数区
    const map = {mysql:"d_extra_mysql",mariadb:"d_extra_mysql",postgresql:"d_extra_pg",oracle:"d_extra_oracle",
                 kingbase:"d_extra_kingbase",dameng:"d_extra_dameng",
                 redis:"d_extra_redis",mongodb:"d_extra_mongo"};
    const el = document.getElementById(map[t]);
    if (el) el.style.display = "";
  };

  function _collectConfig() {
    // 收集所有扩展参数到 config_json
    return {
      version: $("d_version").value,
      hostname: $("d_hostname").value,
      root_password: $("d_root_password").value,
      // MySQL
      mysql_charset: $("d_mysql_charset").value,
      mysql_max_conn: $("d_mysql_max_conn").value,
      mysql_buffer: $("d_mysql_buffer").value,
      mysql_server_id: $("d_mysql_server_id").value,
      mysql_binlog: $("d_mysql_binlog").value,
      // PG
      pg_encoding: $("d_pg_encoding").value,
      pg_max_conn: $("d_pg_max_conn").value,
      pg_shared_buf: $("d_pg_shared_buf").value,
      pg_wal: $("d_pg_wal").value,
      pg_locale: $("d_pg_locale").value,
      // Oracle
      ora_sid: $("d_ora_sid").value,
      ora_charset: $("d_ora_charset").value,
      ora_ncharset: $("d_ora_ncharset").value,
      ora_mem: $("d_ora_mem").value,
      ora_cdb: $("d_ora_cdb").value,
      ora_pdb: $("d_ora_pdb").value,
      ora_os_pwd: $("d_ora_os_pwd").value,
      // Kingbase
      kb_mode: $("d_kb_mode").value,
      kb_encoding: $("d_kb_encoding").value,
      kb_max_conn: $("d_kb_max_conn").value,
      kb_shared_buf: $("d_kb_shared_buf").value,
      // Dameng
      dm_instance: $("d_dm_instance").value,
      dm_charset: $("d_dm_charset").value,
      dm_page: $("d_dm_page").value,
      dm_case: $("d_dm_case").value,
      dm_sysdba: $("d_dm_sysdba").value,
      // Redis
      redis_maxmem: $("d_redis_maxmem").value,
      redis_evict: $("d_redis_evict").value,
      redis_aof: $("d_redis_aof").value,
      redis_cluster: $("d_redis_cluster").value,
      // MongoDB
      mongo_repl: $("d_mongo_repl").value,
      mongo_cache: $("d_mongo_cache").value,
      mongo_auth: $("d_mongo_auth").value,
    };
  }

  async function initDeploy() {
    try {
      const dmEl = document.getElementById("deployModal");
      if (dmEl) deployModal = STX.modal(dmEl);
      const dlmEl = document.getElementById("deployLogModal");
      if (dlmEl) {
        deployLogModal = STX.modal(dlmEl);
        dlmEl.addEventListener("stx:closed", () => {
          clearTimeout(window._deployLogTimer);
          window._deployLogTimer = null;
          const el = $("deployLogContent");
          if (el) {
            delete el.dataset.deployId;
            delete el.dataset.lastLogLen;
          }
        });
      }
      const ndbBtn = $("newDeployBtn");
      if (ndbBtn) ndbBtn.onclick = () => openDeployModal(null);
    } catch (e) {
      console.error("[initDeploy]", e);
    }
    const dFile = $("d_package_file");
    if (dFile) dFile.onchange = () => {
      const file = dFile.files[0];
      const info = $("pkgFileInfo");
      _resetPkgProgress();
      if (!file) { info.textContent = ""; return; }
      const sz = file.size >= 1073741824 ? (file.size/1073741824).toFixed(2)+" GB" :
                   file.size >= 1048576 ? (file.size/1048576).toFixed(2)+" MB" :
                   file.size >= 1024 ? (file.size/1024).toFixed(1)+" KB" : file.size+" B";
      info.textContent = `已选文件: ${file.name} (${sz})`;
      $("d_package_path").value = "";
    };
    // 依赖包上传（如 gcc 离线 RPM）
    const depFile = $("d_dependency_file");
    if (depFile) depFile.onchange = () => {
      const f = depFile.files[0];
      const hint = $("depUploadHint");
      $("d_dependency_path").value = "";
      if (!f) { if (hint) hint.textContent = "支持 .tar.gz/.tgz/.zip 离线依赖包；内容含 *.rpm 时自动 rpm -Uvh 安装"; return; }
      const sz = f.size >= 1073741824 ? (f.size/1073741824).toFixed(2)+" GB" :
                   f.size >= 1048576 ? (f.size/1048576).toFixed(2)+" MB" :
                   (f.size/1024).toFixed(1)+" KB";
      if (hint) hint.textContent = `已选依赖包: ${f.name} (${sz})，点击「上传」暂存`;
    };
    const depUpBtn = $("depUploadBtn");
    if (depUpBtn) depUpBtn.onclick = () => {
      const f = $("d_dependency_file").files[0];
      if (!f) { toast("请先选择依赖包文件", "warning"); return; }
      const fd = new FormData(); fd.append("file", f);
      const xhr = new XMLHttpRequest();
      xhr.onload = () => {
        if (xhr.status === 200) {
          const r = JSON.parse(xhr.responseText);
          $("d_dependency_path").value = r.path || r.url || "";
          const hint = $("depUploadHint");
          if (hint) hint.textContent = `依赖包已暂存: ${f.name}`;
          toast("依赖包已上传暂存", "success");
        } else {
          toast("依赖包上传失败", "danger");
        }
      };
      xhr.onerror = () => toast("依赖包上传失败", "danger");
      xhr.open("POST", "/api/deploy/upload");
      xhr.send(fd);
    };
    const dsbBtn = $("deploySaveBtn");
    if (dsbBtn) dsbBtn.onclick = async () => {
      const id = $("d_id").value;
      if (!$("d_name").value) { toast("请输入部署名称", "warning"); return; }
      const managedMode = $("hostModeManaged").checked;
      if (managedMode) {
        if (!$("d_host_id").value) { toast("请选择目标主机", "warning"); return; }
      } else {
        if (!$("d_direct_host").value.trim()) { toast("请输入目标主机 IP", "warning"); return; }
        if (!$("d_direct_user").value.trim()) { toast("请输入 SSH 用户", "warning"); return; }
      }
      // 1) 如果选择本地上传，先上传到平台暂存（进度显示在安装包区域）
      let pkgPath = $("d_package_path").value;
      if ($("pkgSrcUpload").checked) {
        const file = $("d_package_file").files[0];
        if (!file) { toast("请选择安装包文件", "warning"); return; }
        pkgPath = await new Promise((resolve, reject) => {
          const fd = new FormData(); fd.append("file", file);
          const xhr = new XMLHttpRequest();
          $("deploySaveBtn").disabled = true;
          $("deploySaveBtn").innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>上传中...';
          _setPkgProgress(0, "准备上传...");
          xhr.upload.onprogress = (e) => {
            if (e.lengthComputable) {
              const pct = Math.min(100, Math.round(e.loaded / e.total * 100));
              _setPkgProgress(pct, pct < 100 ? "正在上传安装包..." : "上传完成，准备部署...");
            }
          };
          xhr.onload = () => {
            $("deploySaveBtn").disabled = false;
            $("deploySaveBtn").innerHTML = '保存并部署';
            if (xhr.status >= 200 && xhr.status < 300) {
              try { const d = JSON.parse(xhr.responseText); resolve(d.path); }
              catch (e) { reject(new Error("上传响应解析失败")); }
            } else {
              _setPkgProgress(0, "上传失败");
              try { const d = JSON.parse(xhr.responseText); reject(new Error(d.error || `上传失败 ${xhr.status}`)); }
              catch (e) { reject(new Error(`上传失败 ${xhr.status}`)); }
            }
          };
          xhr.onerror = () => {
            $("deploySaveBtn").disabled = false; $("deploySaveBtn").innerHTML = "保存并部署";
            _setPkgProgress(0, "网络错误");
            reject(new Error("网络错误"));
          };
          xhr.ontimeout = () => {
            $("deploySaveBtn").disabled = false; $("deploySaveBtn").innerHTML = "保存并部署";
            _setPkgProgress(0, "上传超时");
            reject(new Error("上传超时"));
          };
          xhr.open("POST", "/api/deploy/upload");
          xhr.send(fd);
        });
        $("d_package_path").value = pkgPath;
        toast(`安装包已上传: ${file.name} 已暂存`, "success");
      } else {
        pkgPath = $("d_package_path_remote").value.trim();
        if (!pkgPath) { toast("请填写目标主机上的安装包路径", "warning"); return; }
      }

      // 依赖包：若已选文件但未点「上传」，这里自动上传
      let depPath = $("d_dependency_path").value;
      const depFileEl = $("d_dependency_file");
      if (!depPath && depFileEl && depFileEl.files[0]) {
        depPath = await new Promise((resolve) => {
          const fd = new FormData(); fd.append("file", depFileEl.files[0]);
          const xhr = new XMLHttpRequest();
          xhr.onload = () => {
            if (xhr.status === 200) {
              const r = JSON.parse(xhr.responseText);
              $("d_dependency_path").value = r.path || r.url || "";
              resolve($("d_dependency_path").value);
            } else { resolve(""); }
          };
          xhr.onerror = () => resolve("");
          xhr.open("POST", "/api/deploy/upload");
          xhr.send(fd);
        });
      }

      const data = {
        name: $("d_name").value, db_type: $("d_db_type").value,
        host_id: managedMode ? (Number($("d_host_id").value) || null) : null,
        direct_host: managedMode ? null : ($("d_direct_host").value.trim() || null),
        direct_port: Number($("d_direct_port").value) || 22,
        direct_user: $("d_direct_user").value.trim() || "root",
        direct_password: $("d_direct_password").value || "",
        hostname: $("d_hostname").value,
        root_password: $("d_root_password").value,
        base_dir: $("d_base_dir").value, data_dir: $("d_data_dir").value,
        port: Number($("d_port").value) || null,
        password: $("d_password").value,
        package_path: pkgPath,
        dependency_path: depPath || null,
        config_json: JSON.stringify(_collectConfig()),
      };
      if (!data.name) { toast("请输入部署名称", "warning"); return; }
      if (!data.host_id && !data.direct_host) {
        toast("请选择已纳管主机或直接输入 IP/账号/密码", "warning"); return;
      }
      try {
        let depId = id ? Number(id) : null;
        $("deploySaveBtn").disabled = true;
        $("deploySaveBtn").innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>保存中...';
        if (depId) {
          await api("PUT", `/api/deploy/${depId}`, data);
          toast("已更新", "success");
        } else {
          const r = await api("POST", "/api/deploy", data);
          depId = r.id;
          toast("部署创建成功 " + depId, "success");
        }
        // 保存后立即启动部署
        $("deploySaveBtn").innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>启动部署...';
        const runRes = await api("POST", `/api/deploy/${depId}/run`);
        if (runRes.accepted) {
          toast("部署已开始，请查看日志监控进度", "success");
        }
        deployModal.close();
        await loadDeployments();
        setTimeout(() => window.viewDeployLog(depId, $("d_name").value || "部署中"), 800);
      } catch (e) {
        toast(e.message, "danger");
      } finally {
        $("deploySaveBtn").disabled = false;
        $("deploySaveBtn").innerHTML = '保存并部署';
      }
    };
    try { window.DEPLOY_HOSTS = await api("GET", "/api/hosts"); } catch (e) { window.DEPLOY_HOSTS = []; }
    $("d_host_id").innerHTML = '<option value="">— 请选择 —</option>' +
      (window.DEPLOY_HOSTS || []).map(h => `<option value="${h.id}">${esc(h.name||h.host_key)} (${esc(h.hostname)})</option>`).join("");
    await loadDeployments();
  }

  // ======================= 实时备份 · PITR 时间轴 (T05) =======================
  const RT = {
    tasks: [],          // 实时保护任务列表
    taskId: 0,          // 当前选中任务
    dbType: "",         // 当前任务引擎（file / mysql / postgresql ...）
    timeline: null,     // 最近一次时间轴聚合结果
    window: null,       // 可恢复窗口
    cursorTs: "",       // 已选时间点
    plan: null,         // 已选时间点的恢复计划
    selectedIdx: -1,    // 已选桶下标
    modal: null,        // 恢复确认模态框
    refreshTimer: null, // 状态轮询定时器
    createModal: null,  // 「创建实时保护任务」模态框（T07）
    candidates: [],     // 可开启实时保护的候选备份任务（rt_enabled != 1）
    deepLinkId: 0,      // ?task_id= 深链带入的任务 ID
  };

  // 本地时区 ISO8601（与后端 datetime.astimezone().isoformat(timespec="seconds") 对齐）
  const rtIso = (d) => {
    const p = (n) => String(n).padStart(2, "0");
    const off = -d.getTimezoneOffset();
    const sign = off >= 0 ? "+" : "-";
    const oh = p(Math.floor(Math.abs(off) / 60));
    const om = p(Math.abs(off) % 60);
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + "T" +
      p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds()) + sign + oh + ":" + om;
  };

  const rtBytes = (n) => {
    const v = Number(n || 0);
    if (v <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0, x = v;
    while (x >= 1024 && i < units.length - 1) { x /= 1024; i += 1; }
    return (i === 0 ? String(x) : x.toFixed(1)) + " " + units[i];
  };

  const rtDur = (sec) => {
    const s = Math.max(0, Math.floor(Number(sec || 0)));
    if (s < 60) return s + " 秒";
    if (s < 3600) return Math.floor(s / 60) + " 分 " + (s % 60) + " 秒";
    if (s < 86400) return Math.floor(s / 3600) + " 时 " + Math.floor((s % 3600) / 60) + " 分";
    return Math.floor(s / 86400) + " 天 " + Math.floor((s % 86400) / 3600) + " 时";
  };

  const rtKindLabel = (k) => ({
    "base-full": "基准全量", "file-inc": "文件增量",
    "db-full": "库全量", "db-log": "日志段",
  }[k] || k || "-");

  const rtDot = (h) => '<span class="rt-dot ' + esc(h || "unknown") + '"></span>';

  // ---------- 守护状态 ----------
  /**
   * 守护 stopped 兜底提示条显隐（T06）。
   * running === false 时显形；true 或 null（状态未知）时隐藏。
   */
  function rtSyncStoppedHint(running) {
    const bar = document.getElementById("rtStoppedHint");
    if (bar) bar.classList.toggle("d-none", running !== false);
  }

  /** 探测守护进程是否在跑；接口不可用时返回 null（未知，不做降级提示）。 */
  async function rtProbeDaemonRunning() {
    try {
      const st = await api("GET", "/api/rt/status");
      return st ? !!st.running : null;
    } catch (e) { return null; }
  }

  /** 启动守护进程（守护条「启动」与 stopped 提示条「启动守护」共用）。 */
  async function rtStartDaemon() {
    try {
      const res = await api("POST", "/api/rt/control", { action: "start" });
      toast(res.message || "已启动", res.ok ? "dark" : "danger");
    } catch (e) { toast("启动失败：" + e.message, "danger"); }
    await rtLoadDaemon();
  }

  /** 清理孤儿实时保护数据：备份任务已删除，但 rt_task / 状态 / 日志段残留。 */
  async function rtPurgeOrphans() {
    try {
      const scan = await api("GET", "/api/rt/orphans");
      const d = (scan && scan.data) || {};
      const n = d.orphan_task_count || 0;
      if (!n) { toast("没有需要清理的孤儿数据", "dark"); return; }
      const msg = "发现 " + n + " 个孤儿任务（" + (d.rt_tasks_rows || 0) + " 条记录 + " +
        (d.segment_dirs || 0) + " 个日志段目录，约 " + (d.segment_human || "0") +
        "）。清理后不可恢复，确认继续？";
      if (!confirm(msg)) return;
      const res = await api("POST", "/api/rt/orphans/purge", { dry_run: false, purge_logs: true });
      const r = (res && res.data) || {};
      toast("已清理：记录 " + ((r.rt_tasks_deleted || 0) + (r.capture_state_deleted || 0)) +
        " 条，日志段 " + (r.segment_dirs_deleted || 0) + " 个（" +
        (r.segment_bytes_freed_human || "0") + "）", "success");
      if (window.rtLoadTasks) window.rtLoadTasks();
      if (window.rtLoadDaemon) window.rtLoadDaemon();
    } catch (e) { toast("清理失败：" + e.message, "danger"); }
  }
  window.rtPurgeOrphans = rtPurgeOrphans;

  async function rtLoadDaemon() {
    let st = null;
    try { st = await api("GET", "/api/rt/status"); } catch (e) { st = null; }
    if (!st) {
      $("rtDaemonState").textContent = "不可用";
      rtSyncStoppedHint(null);
      return;
    }
    rtSyncStoppedHint(!!st.running);
    $("rtDaemonState").textContent = st.running
      ? "运行中" : (st.enabled ? "已停止" : "总开关关闭 (RT_BACKUP_ENABLED=0)");
    $("rtDaemonDriver").textContent = st.driver || "-";
    $("rtDaemonWorkers").textContent = String(st.worker_count || 0) +
      (st.breach_count ? "（" + st.breach_count + " 个 RPO 超标）" : "");
    $("rtDaemonTick").textContent = String(st.tick_count || 0) + " 次 / " +
      (st.tick_interval_sec || 0) + "s";
    $("rtDaemonHeartbeat").textContent = fmtTime(st.last_tick_at);
  }

  // ---------- 健康统计 ----------
  async function rtLoadHealth() {
    let res = null;
    try { res = await api("GET", "/api/rt/health"); } catch (e) { res = null; }
    if (!res || !res.summary) return;
    const s = res.summary;
    $("rtStatTotal").textContent = String(s.total || 0);
    $("rtStatDist").innerHTML = rtDot("green") + (s.green || 0) + " 绿 &nbsp;" +
      rtDot("yellow") + (s.yellow || 0) + " 黄 &nbsp;" +
      rtDot("red") + (s.red || 0) + " 红 &nbsp;" +
      rtDot("unknown") + (s.unknown || 0) + " 未知";
    $("rtStatCompliance").textContent = (s.rpo_compliance_pct || 0) + "%";
    $("rtStatBreach").textContent = s.breach ? (s.breach + " 个任务 RPO 超标") : "全部达标";
    $("rtStatPoints").textContent = String(s.rp_count_today || 0);
    $("rtStatBytes").textContent = "今日产出 " + (s.bytes_today_human || "0 B");

    const items = res.items || [];
    let cur = null;
    for (let i = 0; i < items.length; i += 1) {
      if (Number(items[i].task_id) === Number(RT.taskId)) { cur = items[i]; break; }
    }
    if (cur) {
      $("rtStatRpo").innerHTML = rtDot(cur.health) + rtDur(cur.rpo_actual_sec);
      $("rtStatRpoTarget").textContent = "目标 " + rtDur(cur.rpo_target_sec) +
        " · 守护 " + (cur.daemon_status || "-") +
        (cur.degrade_reason ? "（" + cur.degrade_reason + "）" : "");
    } else {
      $("rtStatRpo").textContent = "-";
      $("rtStatRpoTarget").textContent = RT.taskId ? "该任务暂无实时状态" : "请选择任务";
    }
  }

  // ---------- 任务分组（T07） ----------
  // 分组规则（设计文档 §2 B）：db_type ∈ {mysql, mariadb, postgresql}
  // 且 rt_mode ∈ {db_cdc, auto, ""} → 数据库·秒级日志 PITR；其余 → 文件·分钟级变更捕获。
  const RT_DB_ENGINES = ["mysql", "mariadb", "postgresql"];
  const RT_GROUP_DB = "数据库 · 秒级日志 PITR";
  const RT_GROUP_FILE = "文件 · 分钟级变更捕获";

  /** 判定任务属于「数据库日志」组还是「文件变更」组。 */
  function rtGroupOf(task) {
    const dbType = String((task && task.db_type) || "").toLowerCase();
    const mode = String((task && task.rt_mode) || "").toLowerCase();
    const isDbEngine = RT_DB_ENGINES.indexOf(dbType) >= 0;
    const isDbMode = mode === "" || mode === "db_cdc" || mode === "auto";
    return (isDbEngine && isDbMode) ? RT_GROUP_DB : RT_GROUP_FILE;
  }

  /** 把 options 数组按 optgroup 标签拼成 select 内容，空组不输出。 */
  function rtBuildOptGroups(groups) {
    return Object.keys(groups).map(function (label) {
      const opts = groups[label];
      if (!opts.length) return "";
      return '<optgroup label="' + esc(label) + '">' + opts.join("") + "</optgroup>";
    }).join("");
  }

  /** 空状态与主体区互斥显隐；同时联动任务级按钮可用性。 */
  function rtToggleEmptyState(isEmpty) {
    // 守护状态条（rtDaemonBar）不隐藏：空态下用户仍可能需要启停守护进程
    const ids = ["rtStatRow", "rtTimelineCard", "rtDetailRow"];
    ids.forEach(function (id) {
      const el = document.getElementById(id);
      if (el) el.classList.toggle("d-none", !!isEmpty);
    });
    const empty = document.getElementById("rtEmptyState");
    if (empty) empty.classList.toggle("d-none", !isEmpty);
    rtSyncTaskButtons();
  }

  /** 未选中任务时禁用任务级操作按钮（立即捕获 / 恢复到此刻）。 */
  function rtSyncTaskButtons() {
    const hasTask = Number(RT.taskId) > 0;
    const trigger = document.getElementById("rtTriggerBtn");
    if (trigger) {
      trigger.disabled = !hasTask;
      trigger.title = hasTask ? "对当前任务立即捕获一次" : "请先选择一个实时保护任务";
    }
    const recover = document.getElementById("rtRecoverBtn");
    if (recover && !hasTask) recover.disabled = true;
    const delBtn = document.getElementById("rtDeleteBtn");
    if (delBtn) {
      delBtn.disabled = !hasTask;
      delBtn.title = hasTask ? "删除当前选中的实时保护任务（连同其备份记录，不可恢复）" : "请先选择一个实时保护任务";
    }
  }

  // ---------- 任务列表 ----------
  async function rtLoadTasks() {
    let res = null;
    try { res = await api("GET", "/api/rt/tasks"); } catch (e) { res = null; }
    RT.tasks = (res && res.items) || [];
    const sel = $("rtTaskSelect");
    if (!RT.tasks.length) {
      sel.innerHTML = '<option value="">— 暂无开启实时保护的任务 —</option>';
      RT.taskId = 0;
      RT.dbType = "";
      rtToggleEmptyState(true);
      return;
    }
    rtToggleEmptyState(false);

    // 分组下拉：optgroup + 实际 RPO 标注
    const groups = {};
    groups[RT_GROUP_DB] = [];
    groups[RT_GROUP_FILE] = [];
    RT.tasks.forEach(function (t) {
      const h = t.health || {};
      const flag = h.health === "green" ? "●"
        : (h.health === "yellow" ? "▲" : (h.health === "red" ? "■" : "○"));
      const rpo = (h.rpo_actual_sec === null || h.rpo_actual_sec === undefined)
        ? "RPO 未知" : ("实际 RPO " + rtDur(h.rpo_actual_sec));
      const label = flag + " " + t.name + "（" + ((window.__dbTypeNames || {})[t.db_type] || t.db_type || "file") +
        (t.rt_mode ? " · " + t.rt_mode : "") + " · " + rpo + "）";
      groups[rtGroupOf(t)].push(
        '<option value="' + t.id + '">' + esc(label) + "</option>"
      );
    });
    sel.innerHTML = rtBuildOptGroups(groups);

    if (!RT.taskId || !RT.tasks.some((t) => Number(t.id) === Number(RT.taskId))) {
      RT.taskId = Number(RT.tasks[0].id);
    }
    sel.value = String(RT.taskId);
    const picked = RT.tasks.filter((t) => Number(t.id) === Number(RT.taskId))[0];
    RT.dbType = (picked && picked.db_type) || "file";
    rtSyncTaskButtons();
  }

  // ---------- 创建实时保护任务（T07） ----------
  // 后端契约：候选列表复用 GET /api/tasks（前端筛 rt_enabled != 1），
  // 开启动作复用 PUT /api/rt/tasks/<id>/config（T06 在该接口内补 rt_tasks upsert）。
  /** 拉取候选备份任务并填充分组下拉。返回候选条数。 */
  async function rtFillCreateCandidates(preferTaskId) {
    let tasks = [];
    try {
      const res = await api("GET", "/api/tasks");
      tasks = Array.isArray(res) ? res : ((res && res.items) || []);
    } catch (e) { tasks = []; }

    const candidates = tasks.filter(function (t) {
      const enabled = t.enabled === undefined ? true : !!Number(t.enabled);
      return enabled && !Number(t.rt_enabled);
    });
    RT.candidates = candidates;

    const noneEl = $("rtCreateNoCandidate");
    const fieldsEl = $("rtCreateFields");
    const submitBtn = $("rtCreateSubmitBtn");
    if (!candidates.length) {
      $("rtCreateNoCandidateMsg").textContent = tasks.length
        ? "所有备份任务均已开启实时保护，无新的可选任务。"
        : "暂无可开启实时保护的备份任务。";
      noneEl.classList.remove("d-none");
      fieldsEl.classList.add("d-none");
      submitBtn.disabled = true;
      return 0;
    }
    noneEl.classList.add("d-none");
    fieldsEl.classList.remove("d-none");
    submitBtn.disabled = false;

    const groups = {};
    groups[RT_GROUP_DB] = [];
    groups[RT_GROUP_FILE] = [];
    candidates.forEach(function (t) {
      const rpoRaw = t.rt_rpo_target_sec;
      const rpo = (rpoRaw === null || rpoRaw === undefined || rpoRaw === "")
        ? "目标 RPO 未设定" : ("目标 RPO " + rtDur(rpoRaw));
      const addr = t.host ? (t.host + (t.port ? ":" + t.port : "")) : "";
      const label = t.name + "（" + ((window.__dbTypeNames || {})[t.db_type] || t.db_type || "file") +
        (addr ? " · " + addr : "") + " · " + rpo + "）";
      groups[rtGroupOf(t)].push(
        '<option value="' + t.id + '">' + esc(label) + "</option>"
      );
    });
    $("rtCreateTaskSel").innerHTML = rtBuildOptGroups(groups);

    // 深链或调用方指定了任务时优先选中
    const want = Number(preferTaskId || 0);
    if (want && candidates.some(function (t) { return Number(t.id) === want; })) {
      $("rtCreateTaskSel").value = String(want);
    }
    rtSyncCreateMode();
    return candidates.length;
  }

  /** 按所选任务的引擎类型给捕获模式/间隔一个合理默认值。 */
  function rtSyncCreateMode() {
    const id = Number($("rtCreateTaskSel").value || 0);
    const t = (RT.candidates || []).filter(function (x) { return Number(x.id) === id; })[0];
    if (!t) return;
    const isDb = rtGroupOf(t) === RT_GROUP_DB;
    $("rtCreateMode").value = isDb ? "db_cdc" : "file_polling";
    $("rtCreateInterval").value = String(isDb ? 60 : 180);
    const rpoRaw = t.rt_rpo_target_sec;
    $("rtCreateRpo").value = String(
      (rpoRaw === null || rpoRaw === undefined || rpoRaw === "") ? (isDb ? 120 : 300) : rpoRaw
    );
  }

  /** 打开创建弹窗。preferTaskId 支持从备份任务页深链带入。 */
  async function rtOpenCreateModal(preferTaskId) {
    $("rtCreateError").classList.add("d-none");
    $("rtCreateError").textContent = "";
    await rtFillCreateCandidates(preferTaskId);
    if (!RT.createModal) {
      const el = document.getElementById("rtCreateModal");
      if (el && window.STX) RT.createModal = STX.modal(el);
    }
    // 回填该任务已保存的采集通道（extra_options.rt_transport）
    (function fillTransport() {
      const el = $("rtCreateTransport");
      if (!el) return;
      const sel = $("rtCreateTaskSel");
      const tid = Number((sel && sel.value) || 0);
      const picked = (RT.tasks || []).filter(function (t) { return Number(t.id) === tid; })[0];
      let tp = "auto";
      try {
        const eo = picked && picked.extra_options;
        const obj = typeof eo === "string" ? JSON.parse(eo || "{}") : (eo || {});
        tp = String((obj && obj.rt_transport) || "auto").toLowerCase();
      } catch (e) { tp = "auto"; }
      el.value = (tp === "agent" || tp === "platform") ? tp : "auto";
    })();
    if (RT.createModal) RT.createModal.show();
  }

  /** 提交开启：PUT /api/rt/tasks/<id>/config，成功后自动选中并加载时间轴（无需刷新页面）。 */
  async function rtSubmitCreate() {
    const taskId = Number($("rtCreateTaskSel").value || 0);
    const errEl = $("rtCreateError");
    errEl.classList.add("d-none");
    if (!taskId) {
      errEl.textContent = "请先选择一个备份任务";
      errEl.classList.remove("d-none");
      return;
    }
    const interval = Number($("rtCreateInterval").value) || 180;
    const rpo = Number($("rtCreateRpo").value) || 0;
    const payload = {
      rt_enabled: 1,
      rt_mode: $("rtCreateMode").value || "file_polling",
      rt_interval_sec: interval,
    };
    // 日志采集通道：平台直连 / Agent / 自动（仅 MySQL 系列 binlog 生效）
    const transportEl = $("rtCreateTransport");
    if (transportEl && transportEl.value) payload.rt_transport = transportEl.value;
    if (rpo > 0) payload.rt_rpo_target_sec = rpo;

    const btn = $("rtCreateSubmitBtn");
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span> 开启中…';
    try {
      await api("PUT", "/api/rt/tasks/" + taskId + "/config", payload);
      if (RT.createModal) RT.createModal.close();
      // T06：守护 stopped 时任务虽已置 rt_enabled=1，但 worker 不会拉起，
      // 不产出恢复点 —— 此处降级为 warning 并显形常驻提示条，杜绝静默成功。
      const daemonRunning = await rtProbeDaemonRunning();
      rtSyncStoppedHint(daemonRunning);
      if (daemonRunning === false) {
        toast("已开启实时保护，但守护进程未启动，暂不会产生恢复点", "warning", 6000);
      } else {
        toast("已开启实时保护，正在加载时间轴…", "success");
      }
      RT.taskId = taskId;
      RT.cursorTs = "";
      RT.plan = null;
      await rtLoadTasks();
      RT.taskId = taskId;
      const sel = $("rtTaskSelect");
      if (sel) sel.value = String(taskId);
      const picked = RT.tasks.filter(function (t) { return Number(t.id) === taskId; })[0];
      RT.dbType = (picked && picked.db_type) || "file";
      await rtLoadHealth();
      await rtLoadTimeline();
    } catch (e) {
      errEl.textContent = "开启失败：" + e.message;
      errEl.classList.remove("d-none");
    } finally {
      btn.disabled = false;
      btn.innerHTML = old;
    }
  }

  // ---------- 时间轴 ----------
  async function rtLoadTimeline() {
    if (!RT.taskId) {
      $("rtAxis").innerHTML = '<div class="text-muted small p-3">请先选择一个实时保护任务</div>';
      $("rtPointTable").innerHTML =
        '<tr><td colspan="6" class="text-center text-muted py-4">请选择任务</td></tr>';
      return;
    }
    try { RT.window = await api("GET", "/api/rt/window?task_id=" + RT.taskId); }
    catch (e) { RT.window = null; }
    const coverage = $("rtCoverage");
    if (coverage) {
      const win = RT.window || {};
      const segments = win.coverage_segments || [];
      coverage.innerHTML = '<b>恢复链覆盖区间</b> · ' +
        (segments.length ? segments.map((segment) => esc(segment.start) + ' → ' + esc(segment.end)).join('<br>') : '尚无完整基准备份链') +
        '<div>区间来自恢复点元数据；执行前仍会校验产物和日志连续性。</div>' +
        ((win.coverage_gaps || []).length ? '<div class="text-danger">存在日志缺口，请先补齐日志或选择其他区间。</div>' : '') +
        (win.coverage_truncated ? '<div class="text-warning">恢复点较多，仅展示前 10000 条的覆盖分析。</div>' : '');
    }

    const range = Number($("rtRangeSelect").value || 86400);
    const buckets = Number($("rtBucketSelect").value || 120);
    let qs = "task_id=" + RT.taskId + "&buckets=" + buckets;
    if (range > 0) {
      const end = new Date();
      const start = new Date(end.getTime() - range * 1000);
      qs += "&start=" + encodeURIComponent(rtIso(start)) +
        "&end=" + encodeURIComponent(rtIso(end));
    } else if (RT.window && RT.window.earliest) {
      qs += "&start=" + encodeURIComponent(RT.window.earliest) +
        "&end=" + encodeURIComponent(RT.window.latest || rtIso(new Date()));
    }

    let data = null;
    try { data = await api("GET", "/api/rt/timeline?" + qs); }
    catch (e) { toast("加载时间轴失败：" + e.message, "danger"); return; }
    RT.timeline = data;
    RT.selectedIdx = -1;
    rtRenderAxis(data);
    rtRenderPoints(data.points || []);
  }

  function rtRenderAxis(data) {
    const axis = $("rtAxis");
    const buckets = (data && data.buckets) || [];
    $("rtAxisStart").textContent = fmtTime(data && data.start);
    $("rtAxisEnd").textContent = fmtTime(data && data.end);
    $("rtAxisMid").textContent = "共 " + ((data && data.total) || 0) + " 个恢复点 · " +
      rtBytes(data && data.total_bytes) +
      (data && data.gaps && data.gaps.length ? " · " + data.gaps.length + " 处缺口" : "");

    if (!buckets.length) {
      axis.innerHTML = '<div class="text-muted small p-3">该时间范围内没有恢复点</div>';
      return;
    }
    let max = 1;
    for (let i = 0; i < buckets.length; i += 1) {
      max = Math.max(max, Number(buckets[i].count || 0));
    }
    axis.innerHTML = buckets.map((b, i) => {
      const c = Number(b.count || 0);
      const h = c > 0 ? Math.max(6, Math.round((c * 100) / max)) : 0;
      const cls = "rt-bucket" + (b.has_gap ? " gap" : "") + (c > 0 ? "" : " empty");
      const title = fmtTime(b.ts) + " | 恢复点 " + c + " 个 | " + rtBytes(b.bytes);
      return '<div class="' + cls + '" data-idx="' + i + '" title="' + esc(title) +
        '"><i style="height:' + h + '%"></i></div>';
    }).join("");

    const els = axis.querySelectorAll(".rt-bucket");
    Array.prototype.forEach.call(els, (el) => {
      el.addEventListener("click", () => rtSelectBucket(Number(el.dataset.idx)));
    });
    if (RT.selectedIdx >= 0) rtHighlight(RT.selectedIdx);
  }

  function rtHighlight(idx) {
    const els = $("rtAxis").querySelectorAll(".rt-bucket");
    Array.prototype.forEach.call(els, (el) => el.classList.remove("selected"));
    if (idx >= 0 && idx < els.length) els[idx].classList.add("selected");
  }

  function rtSelectBucket(idx) {
    const buckets = (RT.timeline && RT.timeline.buckets) || [];
    if (idx < 0 || idx >= buckets.length) return;
    RT.selectedIdx = idx;
    RT.cursorTs = buckets[idx].ts;
    rtHighlight(idx);
    rtPreview();
  }

  function rtRenderPoints(points) {
    const rows = (points || []).slice().reverse();
    if (!rows.length) {
      $("rtPointTable").innerHTML =
        '<tr><td colspan="6" class="text-center text-muted py-4">该时间范围内没有恢复点</td></tr>';
      return;
    }
    const pgRT = Pager.slice("rtPoints", rows);
    $("rtPointTable").innerHTML = pgRT.list.map((p) => {      const badge = '<span class="rt-chip">' + rtKindLabel(p.rp_kind) + "</span>";
      const sim = p.is_simulated ? ' <span class="rt-chip warn">仿真</span>' : "";
      const verify = p.verified
        ? '<span class="rt-chip">已校验</span>'
        : '<span class="text-muted">-</span>';
      return "<tr>" +
        '<td class="rt-mono">' + fmtTime(p.pit_at) + "</td>" +
        "<td>" + badge + sim + "</td>" +
        '<td class="rt-mono">' + esc(p.position_label || "-") + "</td>" +
        "<td>" + rtBytes(p.size_bytes) + "</td>" +
        "<td>" + verify + "</td>" +
        '<td class="text-end"><button class="stx-btn stx-btn--outline stx-btn--sm" data-ts="' +
        esc(p.pit_at) + '" type="button">选此点</button></td>' +
        "</tr>";
    }).join("");
    Pager.attach("rtPoints", $("rtPointTable"), pgRT.page, pgRT.pages, pgRT.total, () => rtLoadTimeline());
    const btns = $("rtPointTable").querySelectorAll("button[data-ts]");
    Array.prototype.forEach.call(btns, (b) => {
      b.addEventListener("click", () => {
        RT.cursorTs = b.dataset.ts;
        RT.selectedIdx = rtIdxOfTs(RT.cursorTs);
        rtHighlight(RT.selectedIdx);
        rtPreview();
      });
    });
  }

  function rtIdxOfTs(ts) {
    const buckets = (RT.timeline && RT.timeline.buckets) || [];
    const target = new Date(ts).getTime();
    let best = -1, bestDiff = Infinity;
    for (let i = 0; i < buckets.length; i += 1) {
      const diff = Math.abs(new Date(buckets[i].ts).getTime() - target);
      if (diff < bestDiff) { bestDiff = diff; best = i; }
    }
    return best;
  }

  // ---------- 恢复计划预览 ----------
  async function rtPreview() {
    if (!RT.taskId || !RT.cursorTs) return;
    $("rtCursorTs").textContent = fmtTime(RT.cursorTs);
    $("rtPlanSummary").textContent = "正在生成恢复计划…";
    $("rtPlanChain").textContent = "";
    $("rtPlanGap").textContent = "";
    $("rtRecoverBtn").disabled = true;

    let res = null;
    try {
      res = await api("POST", "/api/rt/preview",
        { task_id: RT.taskId, target_ts: RT.cursorTs });
    } catch (e) {
      RT.plan = null;
      $("rtPlanSummary").innerHTML =
        '<span class="rt-chip err">计划生成失败</span> ' + esc(e.message);
      return;
    }
    const plan = (res && res.plan) || null;
    RT.plan = plan;
    if (!plan) {
      $("rtPlanSummary").innerHTML = '<span class="rt-chip err">无可用恢复计划</span>';
      return;
    }
    $("rtPlanSummary").innerHTML = (plan.complete
      ? '<span class="rt-chip">链完整</span> '
      : '<span class="rt-chip err">链不完整</span> ') + esc(plan.summary || "");
    $("rtPlanChain").innerHTML = "恢复链 " + (plan.chain_length || 0) + " 个节点 · 合计 " +
      rtBytes(plan.total_bytes) +
      (plan.stop_binlog_file
        ? ' · 停止位点 <span class="rt-mono">' + esc(plan.stop_binlog_file) + ":" +
          (plan.stop_binlog_pos || 0) + "</span>"
        : (plan.stop_lsn
          ? ' · 停止 LSN <span class="rt-mono">' + esc(plan.stop_lsn) + "</span>" : ""));
    $("rtPlanGap").innerHTML = plan.gap_reason
      ? '<span class="rt-chip warn">' + esc(plan.gap_reason) + "</span>" : "";
    $("rtRecoverBtn").disabled = false;
  }

  // ---------- 恢复 ----------
  function rtOpenRecoverModal() {
    if (!RT.plan) { toast("请先在时间轴上选择恢复时间点", "danger"); return; }
    $("rtModalTs").textContent = fmtTime(RT.cursorTs);
    $("rtModalSummary").innerHTML = (RT.plan.complete
      ? '<span class="rt-chip">链完整</span> '
      : '<span class="rt-chip err">链不完整：' + esc(RT.plan.gap_reason || "") + "</span> ") +
      esc(RT.plan.summary || "");
    const isFile = RT.plan.kind === "file";
    $("rtModalFileFields").style.display = isFile ? "" : "none";
    $("rtModalDbFields").style.display = isFile ? "none" : "";
    const chain = RT.plan.chain || [];
    $("rtModalChain").textContent = chain.length
      ? chain.map((p, i) => (i + 1) + ". [" + rtKindLabel(p.rp_kind) + "] " +
          fmtTime(p.pit_at) + "  " + (p.position_label || "") + "  " +
          rtBytes(p.size_bytes)).join("\n") +
        (RT.plan.chain_truncated
          ? "\n…（中间节点已省略，共 " + RT.plan.chain_length + " 个）" : "")
      : "（空）";
    if (RT.modal) RT.modal.show();
  }

  function rtCollectTarget() {
    if (RT.plan && RT.plan.kind === "file") {
      return { target_dir: String($("rtTargetDir").value || "").trim() };
    }
    const t = {};
    const host = String($("rtTargetHost").value || "").trim();
    const port = String($("rtTargetPort").value || "").trim();
    const dbn = String($("rtTargetDb").value || "").trim();
    const user = String($("rtTargetUser").value || "").trim();
    const pwd = String($("rtTargetPwd").value || "");
    const dataDir = String($("rtTargetDataDir").value || "").trim();
    if (host) t.host = host;
    if (port) t.port = Number(port);
    if (dbn) t.db = dbn;
    if (user) t.user = user;
    if (pwd) t.password = pwd;
    if (dataDir) t.data_dir = dataDir;
    return t;
  }

  async function rtDoRecover(dryRun) {
    if (!RT.plan) return;
    const target = rtCollectTarget();
    if (RT.plan.kind === "file" && !dryRun && !target.target_dir) {
      toast("请填写目标目录", "danger");
      return;
    }
    const btn = dryRun ? $("rtDryRunBtn") : $("rtConfirmRecoverBtn");
    const old = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm"></span> ' +
      (dryRun ? "校验中…" : "恢复中…");
    try {
      const res = await api("POST", "/api/rt/recover", {
        task_id: RT.taskId,
        target_ts: RT.cursorTs,
        target: target,
        dry_run: !!dryRun,
        force: $("rtForceChk").checked,
      });
      toast((res.simulated ? "[仿真] " : "") + (res.message || "恢复完成"),
        res.ok ? "dark" : "danger", 6000);
      if (res.ok && !dryRun && RT.modal) RT.modal.close();
    } catch (e) {
      toast("恢复失败：" + e.message, "danger", 6000);
    } finally {
      btn.disabled = false;
      btn.innerHTML = old;
    }
  }

  // ---------- 初始化 ----------
  async function initRtTimeline() {
    const modalEl = document.getElementById("rtRecoverModal");
    if (modalEl && window.STX) RT.modal = STX.modal(modalEl);
    const createEl = document.getElementById("rtCreateModal");
    if (createEl && window.STX) RT.createModal = STX.modal(createEl);

    // ?task_id= 深链：从告警页 / 备份任务页跳转直达（T07）
    try {
      const qs = new URLSearchParams(window.location.search);
      const deepId = Number(qs.get("task_id") || 0);
      if (deepId > 0) {
        RT.deepLinkId = deepId;
        RT.taskId = deepId;
      }
    } catch (e) { RT.deepLinkId = 0; }

    // 创建实时保护任务入口（工具栏按钮 + 空状态按钮 + 弹窗内联动）
    $("rtCreateBtn").addEventListener("click", () => rtOpenCreateModal(RT.deepLinkId));
    $("rtEmptyCreateBtn").addEventListener("click", () => rtOpenCreateModal(RT.deepLinkId));
    $("rtCreateTaskSel").addEventListener("change", () => rtSyncCreateMode());
    $("rtCreateSubmitBtn").addEventListener("click", () => rtSubmitCreate());

    $("rtTaskSelect").addEventListener("change", async (ev) => {
      RT.taskId = Number(ev.target.value || 0);
      const picked = RT.tasks.filter((t) => Number(t.id) === Number(RT.taskId))[0];
      RT.dbType = (picked && picked.db_type) || "file";
      RT.cursorTs = "";
      RT.plan = null;
      $("rtCursorTs").textContent = "尚未选点";
      $("rtPlanSummary").textContent = "在时间轴上点击任意位置以生成恢复计划。";
      $("rtPlanChain").textContent = "";
      $("rtPlanGap").textContent = "";
      $("rtRecoverBtn").disabled = true;
      rtSyncTaskButtons();
      await rtLoadTimeline();
      await rtLoadHealth();
    });
    $("rtRangeSelect").addEventListener("change", () => rtLoadTimeline());
    $("rtBucketSelect").addEventListener("change", () => rtLoadTimeline());
    $("rtRefreshBtn").addEventListener("click", async () => {
      await rtLoadDaemon();
      await rtLoadTasks();
      await rtLoadHealth();
      await rtLoadTimeline();
      toast("已刷新");
    });
    $("rtReconcileBtn").addEventListener("click", async () => {
      try {
        const res = await api("POST", "/api/rt/control", { action: "reconcile" });
        toast(res.message || "对账完成");
        await rtLoadDaemon();
        await rtLoadHealth();
      } catch (e) { toast("对账失败：" + e.message, "danger"); }
    });
    const orphanBtn = document.getElementById("rtOrphanBtn");
    if (orphanBtn) orphanBtn.addEventListener("click", () => rtPurgeOrphans());
    $("rtStartBtn").addEventListener("click", () => rtStartDaemon());
    const stoppedStartBtn = document.getElementById("rtStoppedHintStartBtn");
    if (stoppedStartBtn) stoppedStartBtn.addEventListener("click", () => rtStartDaemon());
    $("rtStopBtn").addEventListener("click", async () => {
      try {
        const res = await api("POST", "/api/rt/control", { action: "stop" });
        toast(res.message || "已停止");
      } catch (e) { toast("停止失败：" + e.message, "danger"); }
      await rtLoadDaemon();
    });
    $("rtTriggerBtn").addEventListener("click", async () => {
      if (!RT.taskId) { toast("请先选择任务", "danger"); return; }
      try {
        const res = await api("POST", "/api/rt/tasks/" + RT.taskId + "/trigger",
          { reason: "manual" });
        toast(res.message || "已触发一次捕获", res.ok ? "dark" : "danger", 5000);
      } catch (e) { toast("触发失败：" + e.message, "danger"); }
      await rtLoadTimeline();
      await rtLoadHealth();
    });
    $("rtDeleteBtn").addEventListener("click", async () => {
      const tid = Number(RT.taskId);
      if (!tid) { toast("请先选择任务", "danger"); return; }
      const picked = (RT.tasks || []).filter(function (t) { return Number(t.id) === tid; })[0] || {};
      const ok = await confirmDialog({
        title: "确认删除该实时保护任务？",
        message: "任务「" + esc(picked.name || ("任务 " + tid)) + "」将被删除，连同其全部备份记录与实时恢复点，此操作不可恢复。",
        confirmText: "删除",
        danger: true,
      });
      if (!ok) return;
      try {
        await verifyGate((code) =>
          api("DELETE", "/api/tasks/" + tid, code ? { verify_code: code } : undefined));
        toast("任务已删除");
        RT.taskId = 0; RT.cursorTs = ""; RT.plan = null;
        await rtLoadDaemon();
        await rtLoadTasks();
        await rtLoadHealth();
        await rtLoadTimeline();
      } catch (e) { toast("删除失败：" + e.message, "danger", 5000); }
    });
    $("rtRecoverBtn").addEventListener("click", () => rtOpenRecoverModal());
    $("rtTxnBtn").addEventListener("click", () => rtOpenTxnModal());
    $("rtLatestBtn").addEventListener("click", () => {
      const buckets = (RT.timeline && RT.timeline.buckets) || [];
      for (let i = buckets.length - 1; i >= 0; i -= 1) {
        if (Number(buckets[i].count || 0) > 0) { rtSelectBucket(i); return; }
      }
      toast("当前范围内没有恢复点", "danger");
    });
    $("rtDryRunBtn").addEventListener("click", () => rtDoRecover(true));
    $("rtConfirmRecoverBtn").addEventListener("click", () => rtDoRecover(false));

    // ---- P1-2：Oracle 事务级精准还原（事务浏览 → UNDO 回滚） ----
    window.rtOpenTxnModal = async function () {
      if (!RT.taskId) { toast("请先选择实时任务", "warning"); return; }
      const wrap = document.createElement("dialog");
      wrap.className = "stx-modal stx-modal--xl";
      wrap.innerHTML = `
          <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-hourglass-split"></i> 事务级精准还原（Oracle LogMiner）</h3>
            <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
          <div class="stx-modal-body">
            <div class="row g-2 align-items-end mb-2">
              <div class="col-md-8"><label class="stx-label small mb-1">捕获段</label>
                <select class="stx-select stx-select--sm" id="rtx_seg"></select></div>
              <div class="col-md-4 text-end"><button class="stx-btn stx-btn--sm stx-btn--outline" id="rtx_reload">加载事务</button></div>
            </div>
            <div id="rtx_txn_box" class="small">选择段后点「加载事务」。</div>
            <div id="rtx_detail_box" class="small mt-3"></div>
          </div>`;
      document.body.appendChild(wrap);
      const modal = STX.modal(wrap);
      wrap.addEventListener("stx:closed", () => { try { wrap.remove(); } catch (e) { /* noop */ } });
      const $w = (id) => wrap.querySelector("#" + id);
      const loadSegs = async () => {
        $w("rtx_seg").innerHTML = '<option value="">加载中…</option>';
        try {
          const d = await api("GET", "/api/oracle-txn/segments?task_id=" + RT.taskId);
          const segs = d.segments || [];
          if (!segs.length) { $w("rtx_seg").innerHTML = '<option value="">暂无捕获段（Oracle 实时捕获未产生数据）</option>'; return; }
          $w("rtx_seg").innerHTML = segs.map((s) =>
            `<option value="${esc(s.name)}">${esc(s.dir)}/${esc(s.name)}（${BKP.humanSize(s.size_bytes || 0)}）</option>`).join("");
        } catch (e) { $w("rtx_seg").innerHTML = `<option value="">${esc(e.message)}</option>`; }
      };
      const loadTxns = async () => {
        const seg = $w("rtx_seg").value;
        if (!seg) { toast("请先选择捕获段", "warning"); return; }
        $w("rtx_txn_box").innerHTML = '<div class="text-muted">聚合同…</div>';
        $w("rtx_detail_box").innerHTML = "";
        try {
          const d = await api("GET", `/api/oracle-txn/transactions?task_id=${RT.taskId}&seg=${encodeURIComponent(seg)}`);
          const txns = d.transactions || [];
          if (!txns.length) { $w("rtx_txn_box").innerHTML = '<div class="text-muted">该段没有捕获到已提交事务</div>'; return; }
          $w("rtx_txn_box").innerHTML = '<table class="stx-table stx-table--compact align-middle"><thead><tr><th>事务 XID</th><th>时间</th><th>SCN</th><th>操作</th><th>对象表</th><th></th></tr></thead><tbody>' +
            txns.map((t) => {
              const ops = [`插${t.n_insert}`, `改${t.n_update}`, `删${t.n_delete}`].join(" / ")
                + (t.n_ddl ? ` / DDL ${t.n_ddl}` : "");
              const tables = (t.tables || []).slice(0, 3).map(esc).join(", ") + ((t.tables || []).length > 3 ? " 等" + t.tables.length + "表" : "");
              return `<tr>
                <td><code>${esc(t.xid)}</code>${t.xid === "-" ? ' <span class="text-muted small">(旧段无XID)</span>' : ""}</td>
                <td class="small">${esc((t.start_ts || "").slice(0, 19))}</td>
                <td class="small">${esc(String(t.first_scn || "-"))}</td>
                <td class="small">${esc(ops)}</td>
                <td class="small">${tables}</td>
                <td class="text-end text-nowrap">
                  <button class="stx-btn stx-btn--sm stx-btn--outline" data-xid="${esc(t.xid)}" data-act="detail">明细</button>
                  <button class="stx-btn stx-btn--sm stx-btn--danger-outline" data-xid="${esc(t.xid)}" data-act="rollback">回滚</button>
                </td></tr>`;
            }).join("") + "</tbody></table>" +
            `<div class="text-muted">共 ${txns.length} 个事务，按 SCN 降序（最新在前）</div>`;
          $w("rtx_txn_box").querySelectorAll("button[data-act]").forEach((btn) => {
            btn.onclick = () => btn.dataset.act === "detail"
              ? rtTxnDetail(RT.taskId, seg, btn.dataset.xid, $w("rtx_detail_box"))
              : rtTxnRollback(RT.taskId, seg, btn.dataset.xid, $w("rtx_detail_box"));
          });
        } catch (e) { $w("rtx_txn_box").innerHTML = '<div class="text-danger">' + esc(e.message) + "</div>"; }
      };
      $w("rtx_reload").onclick = loadTxns;
      modal.show();
      await loadSegs();
      if ($w("rtx_seg").value) await loadTxns();
    };

    async function rtTxnDetail(taskId, seg, xid, box) {
      box.innerHTML = '<div class="text-muted">读取事务明细…</div>';
      try {
        const d = await api("GET", `/api/oracle-txn/transaction?task_id=${taskId}&seg=${encodeURIComponent(seg)}&xid=${encodeURIComponent(xid)}`);
        const evs = d.events || [];
        box.innerHTML = `<h6 class="small">事务 <code>${esc(xid)}</code> 时间轴（SCN 升序，共 ${evs.length} 条）</h6>` +
          '<table class="stx-table stx-table--compact align-middle"><thead><tr><th>SCN</th><th>时间</th><th>表</th><th>操作</th><th>SQL_REDO</th></tr></thead><tbody>' +
          evs.slice(0, 200).map((e) => `<tr>
            <td class="small">${esc(String(e.scn || ""))}</td>
            <td class="small">${esc((e.ts || "").slice(0, 19))}</td>
            <td class="small">${esc(e.owner || "")}.${esc(e.table || "")}</td>
            <td class="small">${esc(e.op || "")}</td>
            <td style="max-width:420px"><code class="small" style="white-space:pre-wrap;word-break:break-all">${esc((e.redo || "").slice(0, 300))}</code></td>
          </tr>`).join("") + "</tbody></table>" +
          (evs.length > 200 ? `<div class="text-muted">仅显示前 200 条 / 共 ${evs.length} 条</div>` : "");
      } catch (e) { box.innerHTML = '<div class="text-danger">' + esc(e.message) + "</div>"; }
    }

    async function rtTxnRollback(taskId, seg, xid, box) {
      box.innerHTML = '<div class="text-muted">生成回滚计划…</div>';
      try {
        const d = await api("POST", "/api/oracle-txn/rollback",
          { task_id: taskId, segment: seg, xid: xid, preview: true });
        const p = d.plan || {};
        const stmts = (p.statements || []).slice(0, 100).map((s) =>
          `<tr><td>${s.seq}</td><td class="small">${esc(s.table)}</td><td class="small">${esc(s.op)}</td>
           <td><code class="small" style="white-space:pre-wrap;word-break:break-all">${esc((s.undo_sql || "").slice(0, 260))}</code></td></tr>`).join("");
        const skips = (p.skipped || []).map((s) =>
          `<div class="small text-muted">SCN ${esc(String(s.scn))} ${esc(s.table)} ${esc(s.op)}：${esc(s.reason)}</div>`).join("");
        box.innerHTML = `<div class="stx-alert stx-alert--warning small py-2">
            事务 <code>${esc(xid)}</code> 回滚计划：<b>${p.n_undo} 条 UNDO</b>（${esc(p.order)}），
            ${p.n_skip} 条不可撤销（DDL 等无 SQL_UNDO，将跳过）。
            执行将<b>直接修改生产库</b>，每条 UNDO 独立提交。
          </div>` +
          (stmts ? '<table class="stx-table stx-table--compact"><thead><tr><th>#</th><th>表</th><th>操作</th><th>SQL_UNDO</th></tr></thead><tbody>' + stmts + "</tbody></table>" : "") +
          skips +
          '<div class="text-end mt-2"><button class="stx-btn stx-btn--danger-outline stx-btn--sm" id="rtx_exec">确认执行回滚</button></div>';
        const execBtn = box.querySelector("#rtx_exec");
        if (execBtn) execBtn.onclick = async () => {
          if (!window.confirm(`确认回滚事务 ${xid}？（${p.n_undo} 条 UNDO 将直接在生产库执行）`)) return;
          execBtn.disabled = true;
          try {
            const r = await verifyGate((code) => api("POST", "/api/oracle-txn/rollback", Object.assign(
              { task_id: taskId, segment: seg, xid: xid, preview: false, confirm: true },
              code ? { verify_code: code } : {})));
            const res = r.result || {};
            const fails = (res.results || []).filter((x) => !x.ok);
            box.innerHTML = `<div class="stx-alert ${r.ok ? "stx-alert--success" : "stx-alert--danger"} small py-2">
                回滚完成：执行 ${res.executed} 条 / 失败 ${res.failed} 条 · 耗时 ${res.duration_sec}s</div>` +
              (fails.length ? '<div class="small text-danger">' + fails.slice(0, 10).map((f) => `第${f.seq}项 ${esc(f.table)}: ${esc(f.error || "")}`).join("<br>") + "</div>" : "");
          } catch (e) {
            box.innerHTML = '<div class="stx-alert stx-alert--danger small py-2">执行失败: ' + esc(e.message) + "</div>";
            execBtn.disabled = false;
          }
        };
      } catch (e) { box.innerHTML = '<div class="text-danger">' + esc(e.message) + "</div>"; }
    }

    // 键盘微调选点（← / →）
    document.addEventListener("keydown", (ev) => {
      const rtPage = document.body.dataset.page;
      if (rtPage !== "rt_timeline" && rtPage !== "realtime") return;
      // 合并页（/realtime）中 CDC 标签页激活时，时间轴选点快捷键不生效
      const rtPane = document.getElementById("tabRt");
      if (rtPane && rtPane.offsetParent === null) return;
      if (RT.selectedIdx < 0) return;
      const tag = (ev.target && ev.target.tagName) || "";
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
      if (ev.key === "ArrowLeft") { ev.preventDefault(); rtSelectBucket(RT.selectedIdx - 1); }
      else if (ev.key === "ArrowRight") { ev.preventDefault(); rtSelectBucket(RT.selectedIdx + 1); }
    });

    await rtLoadDaemon();
    await rtLoadTasks();
    await rtLoadHealth();
    await rtLoadTimeline();

    // 深链任务尚未开启实时保护 → 直接弹出创建向导并预选该任务
    if (RT.deepLinkId > 0 &&
        !RT.tasks.some((t) => Number(t.id) === Number(RT.deepLinkId))) {
      await rtOpenCreateModal(RT.deepLinkId);
    }

    RT.refreshTimer = setInterval(() => {
      rtLoadDaemon();
      rtLoadHealth();
    }, 15000);
  }

  // ------------------------- 启动 -------------------------
  const page = document.body.dataset.page;
  window.addEventListener("DOMContentLoaded", async () => {
    bindSidebar();
    bindConfirmModal();
    try {
      const meta = await api("GET", "/api/meta");
      // 同步到 BKP.META（fillDbTypeSelect 等函数依赖此全局）
      BKP.META = Object.assign(BKP.META, meta);
      META = BKP.META;
    } catch (e) { /* 未登录等 */ }
    try {
      if (page === "dashboard") await initDashboard();
      else if (page === "tasks") await initTasks();
      else if (page === "records") await initRecords();
      else if (page === "hosts") await initHosts();
      else if (page === "file_backup") await initFileBackup();
      else if (page === "file_sync") await initFileSync();
      else if (page === "file_migrate") await initFileMigrate();
      // sync 页面由独立的 static/js/sync.js 管理，不再调用 app.js 中的旧版 initSync，
      // 避免请求 /api/sync/tasks、/api/sync/records 等旧路径造成 404。
      else if (page === "restore_records") await initRestoreRecords();
      else if (page === "restore") await initRestore();
      else if (page === "inspection") await initInspection();
      else if (page === "deploy") await initDeploy();
      else if (page === "vdb") await initVdb();
      else if (page === "drills") await initDrills();
      else if (page === "settings") await initSettings();
      else if (page === "storage") await initStorage();
      else if (page === "protection") await initProtection();
      else if (page === "migration") { await initMigration(); await initDbMigrate(); }
      else if (page === "clone") await initClone();
      else if (page === "dr-link") await initDrLink();
      else if (page === "alert") await initAlert();
      else if (page === "agent" && typeof window.__AIAgentInit === "function") await window.__AIAgentInit();
      else if (page === "datamining") await initDataMining();
      // 实时备份（CDC + CDP 合一）：/realtime 为新入口；rt_timeline 为旧入口兼容
      else if (page === "rt_timeline" || page === "realtime") await initRtTimeline();
    } catch (e) { toast(e.message, "danger"); }
  });

  // 显示"JS 加载成功"指示器（右下角小条）
  setTimeout(() => {
    const box = document.getElementById("jsLoadedBox");
    if (box) box.style.display = "block";
  }, 100);
  console.log("[app.js] DOMContentLoaded handler registered");

  // =======================  (V) =======================
  window.loadDrills = async () => {
    const d = await api("GET", "/api/drills");
    const pg = Pager.slice("drills", d);
    $("drillTable").innerHTML = pg.list.map((dr, dri) => {
      const scoreBadge = dr.score >= 90 ? '<span class="stx-badge stx-badge--success">' + dr.score + '</span>'
                       : dr.score >= 60 ? '<span class="stx-badge stx-badge--warning">' + dr.score + '</span>'
                       : dr.score > 0 ? '<span class="stx-badge stx-badge--danger">' + dr.score + '</span>'
                       : '-';
      return '<tr>' +
        '<td>' + (pg.startNo + dri) + '</td>' +
        '<td>' + esc(dr.name) + '</td>' +
        '<td>' + (dr.task_id ? esc(window._taskNames[dr.task_id] || dr.task_id) : '-') + '</td>' +
        '<td>' + esc(dr.drill_type === 'real_restore' ? '真实恢复' : dr.drill_type === 'switch' ? '容灾切换' : dr.drill_type === 'full_recovery' ? '全量检查' : dr.drill_type === 'partial' ? '对象级' : '单表') + '</td>' +
        '<td>' + statusBadge(dr.status) + '</td>' +
        '<td>' + scoreBadge + '</td>' +
        '<td>' + (dr.rto_actual_sec != null ? dr.rto_actual_sec.toFixed(1) + 's' : '-') + '</td>' +
        '<td>' + (dr.rpo_actual_sec != null ? (dr.rpo_actual_sec > 3600 ? (dr.rpo_actual_sec/3600).toFixed(1)+'h' : dr.rpo_actual_sec.toFixed(1)+'s') : '-') + '</td>' +
        '<td>' + (fmtTime(dr.finished_at) || '-') + '</td>' +
        '<td class="text-end">' +
          (dr.status === 'pending' ? '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runDrill(' + dr.id + ')">...</button>' : '') +
          '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="viewDrillReport(' + dr.id + ')">...</button>' +
          '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delDrill(' + dr.id + ')">...</button>' +
        '</td></tr>';
    }).join("") || '<tr><td colspan="10" class="text-muted text-center">...</td></tr>';
    Pager.attach("drills", $("drillTable"), pg.page, pg.pages, pg.total, window.loadDrills);
  };

  window.runDrill = async (id) => {
    try { await api("POST", "/api/drills/" + id + "/run"); toast("..."); await loadDrills(); setTimeout(loadDrills, 2000); }
    catch (e) { toast(e.message, "danger"); }
  };

  window.viewDrillReport = async (id) => {
    const d = await api("GET", "/api/drills/" + id);
    const report = d.report ? JSON.parse(d.report) : null;
    $("drillReportContent").textContent = report
      ? ':: ' + report.score + '/100 | RTO: ' + (report.rto_sec||0) + 's | RPO: ' + (report.rpo_sec||0)
        + 's\n' + report.backup_count + '  (' + report.simulated_count + ' )\n: ' + (report.issues||[]).join(' | ')
        + '\n: ' + (report.recommendation || '')
      : (d.issues_found || d.report || d.notes || '...');
    const drmEl = document.getElementById("drillReportModal");
    if (drmEl) STX.modal(drmEl).show();
  };

  window.delDrill = async (id) => {
    const ok = await confirmDialog({title:"...",message:"...?",confirmText:"...",danger:true});
    if (!ok) return;
    try { await api("DELETE", "/api/drills/" + id); toast("..."); await loadDrills(); }
    catch (e) { toast(e.message, "danger"); }
  };

  let drillModal;
  function drillTypeToggle() {
    const isSwitch = $("drill_type").value === "switch";
    const isReal = $("drill_type").value === "real_restore";
    if ($("drillTaskRow")) $("drillTaskRow").style.display = isSwitch ? "none" : "";
    if ($("drillLinkRow")) $("drillLinkRow").style.display = isSwitch ? "" : "none";
    if ($("drillTargetHostRow")) $("drillTargetHostRow").style.display = isReal ? "" : "none";
  }
  async function initDrills() {
    const dmEl = document.getElementById("drillModal");
    if (dmEl) drillModal = STX.modal(dmEl);
    const tasks = await api("GET", "/api/tasks");
    window._taskNames = Object.fromEntries(tasks.map(t => [t.id, t.name]));
    const taskOpts = tasks.map(t => '<option value="' + t.id + '">' + esc(t.name) + ' (' + esc(t.db_type) + ')</option>').join("");
    $("drill_task_id").innerHTML = taskOpts;
    // 切换演练的容灾链路下拉（只列已配置切换参数的链路）
    try {
      const links = (await api("GET", "/api/dr/links")).links || [];
      const usable = links.filter(l => l.has_failover_config);
      $("drill_link_id").innerHTML = usable.length
        ? usable.map(l => '<option value="' + l.id + '">' + esc(l.name) + '（' + esc(l.primary_site || '') + ' → ' + esc(l.dr_site || '') + '）</option>').join("")
        : '<option value="">无可切换链路（请在容灾页配置主备连接）</option>';
    } catch (e) { $("drill_link_id").innerHTML = '<option value="">容灾链路加载失败</option>'; }
    // 第三台主机演练：加载纳管 SSH 主机（排除受保护主机）
    try {
      const hosts = await api("GET", "/api/hosts");
      const hs = Array.isArray(hosts) ? hosts : (hosts.hosts || hosts.data || []);
      const usable = hs.filter(h => !h.protected);
      if ($("drill_target_host")) {
        $("drill_target_host").innerHTML = '<option value="">不指定（在源端临时库演练）</option>' +
          usable.map(h => '<option value="' + h.id + '">' + esc(h.name || h.hostname) +
            '（' + esc(h.hostname) + '）</option>').join("");
      }
    } catch (e) { /* 主机列表加载失败不阻断演练创建 */ }
    $("drill_type").onchange = drillTypeToggle;
    // 趋势/基线/排程 的任务下拉
    const tf = $("trendTaskFilter"), bt = $("baselineTask"), st = $("schTargets");
    if (tf) tf.innerHTML = '<option value="">全部任务</option>' + taskOpts;
    if (bt) bt.innerHTML = tasks.length ? taskOpts : '<option value="">无可分析任务</option>';
    if (st) st.innerHTML = taskOpts;
    $("newDrillBtn").onclick = () => {
      $("drill_name").value = ""; $("drill_type").value = "full_recovery";
      $("drill_scheduled").value = ""; $("drill_notes").value = "";
      drillTypeToggle();
      drillModal.show();
    };
    $("drillSaveBtn").onclick = async () => {
      const isSwitch = $("drill_type").value === "switch";
      const data = {
        name: $("drill_name").value,
        drill_type: $("drill_type").value,
        scheduled_at: $("drill_scheduled").value || null,
        notes: $("drill_notes").value,
      };
      if (isSwitch) {
        const lid = Number($("drill_link_id").value) || null;
        if (!lid) { toast("请选择容灾链路（需已配置主备连接）", "warning"); return; }
        data.link_id = lid; data.task_id = null;
      } else {
        data.task_id = Number($("drill_task_id").value) || null;
        // 真实恢复演练可指定第三台独立主机（容灾一体机需求）
        if ($("drill_type").value === "real_restore" && $("drill_target_host")) {
          const thid = Number($("drill_target_host").value) || null;
          if (thid) data.scenario = { target_host_id: thid };
        }
      }
      if (!data.name) { toast("请输入演练名称", "warning"); return; }
      try { const r = await api("POST", "/api/drills", data); toast("已创建演练 " + r.id); drillModal.close(); await loadDrills(); }
      catch (e) { toast(e.message, "danger"); }
    };
    // 绑定排程按钮
    const saveBtn = $("schSaveBtn"), runBtn = $("schRunBtn");
    if (saveBtn) saveBtn.onclick = saveDrillSchedule;
    if (runBtn) runBtn.onclick = runDrillScheduleNow;
    // 加载趋势 / 基线 / 排程
    await loadDrills();
    loadDrillTrend();
    if (tasks.length) { $("baselineTask").value = tasks[0].id; loadDrillBaseline(); }
    loadDrillSchedule();
  }

  // 格式化时长（秒 → 人类可读）
  function fmtDurShort(sec) {
    if (sec == null) return "-";
    sec = Number(sec);
    if (sec >= 86400) return (sec / 86400).toFixed(1) + "d";
    if (sec >= 3600) return (sec / 3600).toFixed(1) + "h";
    if (sec >= 60) return (sec / 60).toFixed(1) + "m";
    return sec.toFixed(1) + "s";
  }

  window.loadDrillTrend = async () => {
    try {
      const taskId = $("trendTaskFilter") ? ($("trendTaskFilter").value || "") : "";
      const days = $("trendDays") ? ($("trendDays").value || 90) : 90;
      const url = "/api/drills/trend?days=" + encodeURIComponent(days) +
        (taskId ? "&task_id=" + encodeURIComponent(taskId) : "");
      const d = await api("GET", url);
      renderTrendChart(d.points || []);
      const s = d.summary || {};
      $("trendSummary").innerHTML = "样本 " + (s.count || 0) + " 次 · 平均 RTO " +
        fmtDurShort(s.avg_rto) + " · 平均 RPO " + fmtDurShort(s.avg_rpo) +
        " · 平均评分 " + (s.avg_score != null ? s.avg_score : "-");
    } catch (e) { toast("加载趋势失败: " + e.message, "danger"); }
  };

  function renderTrendChart(points) {
    const host = $("trendChart");
    if (!host) return;
    if (!points || !points.length) {
      host.innerHTML = '<div class="text-muted text-center py-5">暂无演练数据，执行演练后将自动生成趋势</div>';
      return;
    }
    const W = 680, H = 240, padL = 44, padR = 16, padT = 14, padB = 26;
    const innerW = W - padL - padR, innerH = H - padT - padB;
    const maxV = Math.max(1, ...points.map(p => Math.max(p.rto || 0, p.rpo || 0)));
    const n = points.length;
    const x = i => padL + (n === 1 ? innerW / 2 : innerW * i / (n - 1));
    const y = v => padT + innerH * (1 - (v || 0) / maxV);
    const line = (key, color) => {
      const pts = points.map((p, i) => x(i).toFixed(1) + "," + y(p[key]).toFixed(1)).join(" ");
      const dots = points.map((p, i) => `<circle cx="${x(i).toFixed(1)}" cy="${y(p[key]).toFixed(1)}" r="2.5" fill="${color}"/>`).join("");
      return `<polyline fill="none" stroke="${color}" stroke-width="2" points="${pts}"/>${dots}`;
    };
    const svg = `<svg viewBox="0 0 ${W} ${H}" width="100%" preserveAspectRatio="none" style="display:block">` +
      `<line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + innerH}" stroke="#CBD5E1"/>` +
      `<line x1="${padL}" y1="${padT + innerH}" x2="${W - padR}" y2="${padT + innerH}" stroke="#CBD5E1"/>` +
      `<text x="4" y="${padT + 8}" font-size="10" fill="#64748B">${fmtDurShort(maxV)}</text>` +
      `<text x="4" y="${padT + innerH}" font-size="10" fill="#64748B">0</text>` +
      line("rto", "#0D9488") + line("rpo", "#0F766E") +
      `</svg>`;
    host.innerHTML = svg;
  }

  window.loadDrillBaseline = async () => {
    const host = $("baselineCards");
    if (!host) return;
    const tid = $("baselineTask") ? ($("baselineTask").value || "") : "";
    if (!tid) { host.innerHTML = '<div class="text-muted small">请先选择任务</div>'; return; }
    try {
      const d = await api("GET", "/api/drills/baseline?task_id=" + encodeURIComponent(tid));
      if (!d.ok) { host.innerHTML = '<div class="text-muted small">' + esc(d.error || "无数据") + '</div>'; return; }
      const b = d.baseline || {};
      const verdictBadge = (v) => v === "达标" || v === "达标(近实时)"
        ? '<span class="stx-badge stx-badge--success">达标</span>'
        : v === "超标" ? '<span class="stx-badge stx-badge--danger">超标</span>'
        : '<span class="stx-badge stx-badge--neutral">无数据</span>';
      const card = (title, baseVal, target, unit, verdict) =>
        '<div class="border rounded p-2 mb-2" style="border-color:var(--primary-light)">' +
          '<div class="d-flex justify-content-between align-items-center">' +
            '<span class="small text-muted">' + title + '</span>' + verdictBadge(verdict) +
          '</div>' +
          '<div class="fw-bold" style="color:var(--primary)">' + (baseVal != null ? baseVal : "—") +
            ' <span class="small fw-normal text-muted">基线 / 目标 ' + (target != null ? target : "—") + unit + '</span></div>' +
        '</div>';
      host.innerHTML =
        card("RTO 恢复耗时", fmtDurShort(b.rto ? b.rto.mean : null), fmtDurShort(d.rto_target_sec), "", d.verdict.rto) +
        card("RPO 数据丢失", fmtDurShort(b.rpo ? b.rpo.mean : null), fmtDurShort(d.rpo_target_sec), "", d.verdict.rpo) +
        card("评分基线", b.score ? b.score.mean : "—", "≥60", " 分", d.verdict.score) +
        '<div class="small text-muted">保护等级：' + esc(d.protection_level || "-") + ' · 任务：' + esc(d.task_name || "-") + '</div>';
    } catch (e) { host.innerHTML = '<div class="text-muted small">加载失败: ' + esc(e.message) + '</div>'; }
  };

  window.loadDrillSchedule = async () => {
    try {
      const d = await api("GET", "/api/drills/schedule");
      const en = $("schEnabled"), fr = $("schFrequency"), nr = $("schNextRun"), st = $("schTargets");
      if (en) en.checked = !!d.enabled;
      if (fr) fr.value = d.frequency || "quarterly";
      if ($("schRealMode")) $("schRealMode").checked = !!d.real_mode;
      if (nr) nr.textContent = d.next_run ? fmtTime(d.next_run) : "未设置";
      if (st && Array.isArray(d.target_task_ids)) {
        Array.from(st.options).forEach(o => { o.selected = d.target_task_ids.includes(Number(o.value)); });
      }
    } catch (e) { toast("加载排程失败: " + e.message, "danger"); }
  };

  async function saveDrillSchedule() {
    try {
      const st = $("schTargets");
      const targetIds = st ? Array.from(st.selectedOptions).map(o => Number(o.value)) : [];
      const payload = {
        enabled: $("schEnabled") ? $("schEnabled").checked : false,
        frequency: $("schFrequency") ? $("schFrequency").value : "quarterly",
        target_task_ids: targetIds,
        real_mode: !!($("schRealMode") && $("schRealMode").checked),
      };
      const r = await api("POST", "/api/drills/schedule", payload);
      toast("排程已保存" + (r.config && r.config.enabled ? "（已启用）" : "（未启用）"));
      loadDrillSchedule();
    } catch (e) { toast("保存失败: " + e.message, "danger"); }
  }

  async function runDrillScheduleNow() {
    try {
      const r = await api("POST", "/api/drills/schedule/run");
      toast("已触发排程演练，执行 " + (r.count || 0) + " 个");
      await loadDrills(); loadDrillTrend(); loadDrillBaseline();
    } catch (e) { toast("执行失败: " + e.message, "danger"); }
  }

  // ==================== 数据价值挖掘（脱敏导出） ====================
  const DM_DEFAULT_COLUMNS = ["id", "name", "phone", "email", "id_card",
    "address", "bank_card", "amount", "created_at"];

  // 运行时状态：记录 / 候选表 / 规则模板 / 当前最终规则
  const DM = {
    sources: [], dbType: "", dbLabel: "",
    tables: [], activeTable: "",
    templates: { minimal: {}, standard: {}, strict: {} },
    activeTemplate: "strict",
    currentRules: {},
  };

  function _dmRuleBadgeHtml(rule) {
    const color = {
      mask: "stx-badge--warning", hash: "bg-danger",
      fake: "stx-badge--info", drop: "bg-secondary",
    }[rule] || "stx-badge--outline";
    return '<span class="stx-badge ' + color + '">' + esc(rule) + '</span>';
  }

  function _dmRenderRulePreview() {
    const box = $("dmRulePreview");
    if (!box) return;
    const cols = _dmSelectedColumns();
    if (!cols.length) {
      box.innerHTML = '<span class="text-muted">请先选择导出列。</span>';
      return;
    }
    const desc = {
      mask: "部分打码（138****1234）",
      hash: "不可逆哈希（sha256 前16位）",
      drop: "删除该列",
      fake: "仿真替换（保留可读，去除真实信息）",
      none: "不脱敏（保留原值）",
    };
    box.innerHTML = cols.map((c) => {
      const r = DM.currentRules[c] || "none";
      return '<div class="d-flex align-items-center gap-2 border-bottom py-1">' +
        '<code class="text-truncate" style="max-width:160px">' + esc(c) + '</code>' +
        _dmRuleBadgeHtml(r) +
        '<span class="text-muted small">' + (desc[r] || "") + '</span>' +
      '</div>';
    }).join("");
  }

  async function _dmRecalcRules() {
    const cols = _dmSelectedColumns();
    if (!cols.length) { DM.currentRules = {}; _dmRenderRulePreview(); return; }
    let userRules = {};
    try {
      const ta = $("dmMaskRules");
      if (ta && ta.value.trim()) userRules = JSON.parse(ta.value);
    } catch (e) { /* 解析失败忽略，走自动 */ }
    try {
      const r = await api("POST", "/api/datamining/preview-rules",
                          { columns: cols, mask_rules: userRules });
      DM.currentRules = {};
      (r.columns || []).forEach((it) => { DM.currentRules[it.column] = it.rule; });
    } catch (e) {
      // 后端不可用时退化为本地 PII 识别
      const pii = { id_card: "mask", idcard: "mask", bank_card: "mask",
        credit_card: "mask", card_no: "mask", phone: "mask", mobile: "mask",
        email: "mask", mail: "mask", id_number: "mask", identity: "mask",
        ssn: "mask", name: "fake", username: "fake", real_name: "fake",
        address: "fake", location: "fake", password: "hash", pwd: "hash",
        secret: "hash", token: "hash" };
      DM.currentRules = {};
      cols.forEach((c) => {
        const cl = c.toLowerCase();
        let r = "none";
        for (const k in pii) { if (cl.indexOf(k) >= 0) { r = pii[k]; break; } }
        DM.currentRules[c] = r;
      });
    }
    _dmRenderRulePreview();
  }

  function _dmApplyTemplate(tpl) {
    const tplRules = DM.templates[tpl] || {};
    const cols = _dmSelectedColumns();
    const rules = {};
    cols.forEach((c) => { rules[c] = "none"; });
    Object.keys(tplRules).forEach((k) => {
      const matched = cols.filter((c) => c.toLowerCase().indexOf(k) >= 0);
      matched.forEach((c) => { rules[c] = tplRules[k]; });
    });
    const ta = $("dmMaskRules");
    if (ta) ta.value = JSON.stringify(rules, null, 2);
    DM.activeTemplate = tpl;
    document.querySelectorAll("#dmRuleTemplates button").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-tpl") === tpl);
    });
    const desc = {
      minimal: "最小：仅身份证/银行卡/密码脱敏。",
      standard: "标准：手机/邮箱/身份证/银行卡打码，姓名/地址仿真替换。",
      strict: "严格：所有可能含个人信息列均脱敏；IP/Token 哈希不可逆。",
    }[tpl] || "";
    const descEl = $("dmTplDesc");
    if (descEl) descEl.textContent = desc;
    _dmRecalcRules();
  }

  function _dmRenderTables() {
    const sel = $("dmTable");
    if (!sel) return;
    if (!DM.tables.length) {
      sel.innerHTML = '<option value="">该类型暂无推荐表（可手动添加列）</option>';
      sel.disabled = true;
      return;
    }
    sel.disabled = false;
    sel.innerHTML = '<option value="">— 请选择目标表 —</option>' +
      DM.tables.map((t) => '<option value="' + esc(t.name) + '">' + esc(t.name) +
        '（' + t.columns.length + ' 列）</option>').join("");
  }

  function _dmRenderColumns(columns) {
    const box = $("dmColumnsBox");
    if (!box) return;
    box.innerHTML = (columns || []).map((c) =>
      '<label class="dm-chip on"><input type="checkbox" value="' + esc(c) +
      '" checked><span>' + esc(c) + '</span></label>').join("");
  }

  function _dmSelectedColumns() {
    const box = $("dmColumnsBox");
    if (!box) return [];
    return Array.from(box.querySelectorAll("input[type=checkbox]:checked"))
      .map((c) => c.value);
  }

  async function _dmOnSourceChange() {
    const src = $("dmSource");
    const id = src && src.value;
    const label = $("dmSchemaLabel");
    if (!id) {
      if (label) label.textContent = "通用";
      DM.tables = []; DM.dbType = ""; DM.dbLabel = "";
      _dmRenderTables();
      return;
    }
    try {
      const sug = await api("GET", "/api/datamining/records/" + id + "/suggest");
      DM.dbType = sug.db_type || "";
      DM.dbLabel = sug.label || "通用（默认列）";
      DM.tables = sug.tables || [];
      if (label) label.textContent = DM.dbLabel;
      _dmRenderTables();
      if (DM.tables.length) {
        $("dmTable").value = DM.tables[0].name;
        _dmRenderColumns(DM.tables[0].columns);
      } else {
        _dmRenderColumns(sug.default || []);
      }
      _dmRecalcRules();
    } catch (e) {
      if (label) label.textContent = "加载失败";
      toast("加载推荐列失败: " + e.message, "danger");
    }
  }

  async function initDataMining() {
    const src = $("dmSource");
    if (src) {
      try {
        const recs = await api("GET", "/api/records");
        DM.sources = recs || [];
        src.innerHTML = '<option value="">— 请选择备份记录 —</option>' +
          DM.sources.map((r) => '<option value="' + r.id + '">' + fmtRecordLabel(r) + '</option>').join("");
      } catch (e) { src.innerHTML = '<option value="">加载失败</option>'; }
    }
    // 加载规则模板
    try {
      const t = await api("GET", "/api/datamining/rule-templates");
      DM.templates = {};
      Object.keys(t || {}).forEach((k) => { DM.templates[k] = (t[k] || {}).rules || {}; });
    } catch (e) { DM.templates = { minimal: {}, standard: {}, strict: {} }; }
    // 绑定交互
    if (src) src.onchange = _dmOnSourceChange;
    const tbl = $("dmTable");
    if (tbl) tbl.onchange = () => {
      const t = DM.tables.find((x) => x.name === tbl.value);
      if (t) _dmRenderColumns(t.columns);
      _dmRecalcRules();
    };
    const colBox = $("dmColumnsBox");
    if (colBox) colBox.addEventListener("change", (ev) => {
      const chip = ev.target.closest(".dm-chip");
      if (chip) chip.classList.toggle("on", ev.target.checked);
      _dmRecalcRules();
    });
    const ta = $("dmMaskRules");
    if (ta) ta.oninput = _dmRecalcRules;
    const addBtn = $("dmAddColumn");
    if (addBtn) addBtn.onclick = () => {
      const name = prompt("请输入新列名：");
      if (!name) return;
      const box = $("dmColumnsBox");
      if (!box) return;
      const label = document.createElement("label");
      label.className = "dm-chip on";
      label.innerHTML = '<input type="checkbox" value="' + esc(name) +
        '" checked><span>' + esc(name) + "</span>";
      box.appendChild(label);
      _dmRecalcRules();
    };
    const allBtn = $("dmSelectAll");
    if (allBtn) allBtn.onclick = () => {
      const box = $("dmColumnsBox");
      if (!box) return;
      box.querySelectorAll("input[type=checkbox]").forEach((c) => {
        c.checked = true; c.closest(".dm-chip").classList.add("on");
      });
      _dmRecalcRules();
    };
    const clrBtn = $("dmClearColumns");
    if (clrBtn) clrBtn.onclick = () => {
      const box = $("dmColumnsBox");
      if (!box) return;
      box.querySelectorAll("input[type=checkbox]").forEach((c) => {
        c.checked = false; c.closest(".dm-chip").classList.remove("on");
      });
      _dmRecalcRules();
    };
    document.querySelectorAll("#dmRuleTemplates button").forEach((b) => {
      b.onclick = () => _dmApplyTemplate(b.getAttribute("data-tpl"));
    });
    const exportBtn = $("dmExportBtn");
    if (exportBtn) exportBtn.onclick = dmExport;
    // 初始化：默认列与"严格"模板
    _dmRenderColumns(DM_DEFAULT_COLUMNS);
    _dmApplyTemplate("strict");
    await loadExports();
  }

  // 保留 genDefaultRules 兼容（部分旧代码可能引用）
  window.genDefaultRules = () => _dmRecalcRules();

  async function dmExport() {
    const src = $("dmSource");
    if (!src || !src.value) { toast("请先选择来源备份记录", "warning"); return; }
    const table = ($("dmTable") && $("dmTable").value || "").trim();
    if (!table) { toast("请先选择目标表：脱敏导出从来源库读取真实数据（不再产出仿真行）", "warning"); return; }
    const columns = _dmSelectedColumns();
    if (!columns.length) { toast("请至少选择一个导出列", "warning"); return; }
    let mask_rules = undefined;
    const ta = $("dmMaskRules");
    if (ta && ta.value.trim()) {
      try { mask_rules = JSON.parse(ta.value); }
      catch (e) { toast("脱敏规则不是合法 JSON", "warning"); return; }
    }
    const rowCount = Math.max(1, Math.min(2000, Number($("dmRowCount").value) || 50));
    const payload = { source_record_id: Number(src.value), columns, mask_rules, row_count: rowCount, table };
    try {
      const r = await api("POST", "/api/datamining/export", payload);
      // 2026-12-01：本通道已是真实取数（源实例 SELECT → 脱敏 → CSV）
      toast("脱敏导出成功，文件 " + r.id + "（真实取数 " + r.row_count + " 行，表 " + table + "）");
      await loadExports();
    } catch (e) { toast("导出失败: " + e.message, "danger"); }
  }

  window.loadExports = async () => {
    const tb = $("dmExportTable");
    if (!tb) return;
    try {
      const list = await api("GET", "/api/datamining/exports");
      if (!list.length) {
        tb.innerHTML = '<tr><td colspan="7" class="text-muted text-center">暂无导出记录</td></tr>';
        return;
      }
      tb.innerHTML = list.map(e => {
        const cols = Array.isArray(e.columns) ? e.columns.join(", ") : (e.columns || "-");
        const rules = e.mask_rules && typeof e.mask_rules === "object"
          ? Object.entries(e.mask_rules).map(([k, v]) => k + ":" + v).join(" ") : "-";
        // 来源记录显示任务名（去掉裸 #编号——与全站 #编号清理口径一致）；
        // 记录号保留在 title 悬停里供追溯
        const srcRec = (DM.sources || []).find(
          (s) => String(s.id) === String(e.source_record_id));
        const srcName = srcRec
          ? (srcRec.task_name || srcRec.biz_label || ("备份记录 " + e.source_record_id))
          : ("备份记录 " + e.source_record_id);
        return '<tr>' +
          '<td>' + e.id + '</td>' +
          '<td title="备份记录 ' + esc(e.source_record_id) + '">' + esc(srcName) + '</td>' +
          '<td><span class="text-truncate d-inline-block" style="max-width:220px">' + esc(cols) + '</span></td>' +
          '<td><span class="text-truncate d-inline-block" style="max-width:200px">' + esc(rules) + '</span></td>' +
          '<td>' + (e.row_count != null ? e.row_count : '-') + '</td>' +
          '<td>' + (fmtTime(e.created_at) || '-') + '</td>' +
          '<td class="text-end">' +
            '<a class="stx-btn stx-btn--sm stx-btn--outline me-1" href="/api/datamining/exports/' + e.id + '/download"><i class="bi bi-download"></i> 下载</a>' +
            '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delExport(' + e.id + ')"><i class="bi bi-trash"></i></button>' +
          '</td></tr>';
      }).join("");
    } catch (e) { tb.innerHTML = '<tr><td colspan="7" class="text-danger">加载失败: ' + esc(e.message) + '</td></tr>'; }
  };

  window.delExport = async (id) => {
    const ok = await confirmDialog({ title: "删除导出", message: "确认删除该脱敏导出记录及文件？", confirmText: "删除", danger: true });
    if (!ok) return;
    try { await api("DELETE", "/api/datamining/exports/" + id); toast("已删除"); await loadExports(); }
    catch (e) { toast("删除失败: " + e.message, "danger"); }
  };

  // ==================== 存储管理（三级备份体系） ====================
  const TYPE_ICONS = {
    local: "bi-hdd", minio: "bi-cloud-arrow-up", s3: "bi-cloud-check",
    sftp: "bi-hdd-network", tape: "bi-cassette",
    ftp: "bi-server", mount: "bi-usb-drive",
  };
  const TYPE_BADGES = { local: "bg-secondary", minio: "stx-badge--warning", s3: "bg-info" };
  const TIER_LABELS = { 1: "L1 本地", 2: "L2 热数据", 3: "L3 冷归档" };
  let storageModal;
  let editingStorageId = null;
  let storageUsage = null;
  let localRootModal = null;
  let localRootInfo = null;

  // 字节可读化（未配置对象存储时需要向用户明确展示本地落点容量）
  const fmtBytes = (n) => {
    if (n == null || isNaN(n)) return "-";
    const u = ["B", "KB", "MB", "GB", "TB", "PB"];
    let i = 0, v = Number(n);
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v : v.toFixed(v >= 100 ? 0 : 1)) + " " + u[i];
  };

  // ---- 本地备份存储位置（L1 落点）：展示实际路径 + 修改 ----
  async function loadLocalRoot() {
    try {
      const d = await api("GET", "/api/storage/local-root");
      localRootInfo = d;
      $("lrPath").textContent = d.path || "-";
      const badge = d.source === "ui"
        ? '<span class="stx-badge stx-badge--primary">界面配置</span>'
        : (d.source === "env"
          ? '<span class="stx-badge stx-badge--neutral">环境变量 / config.json</span>'
          : '<span class="stx-badge stx-badge--warning">默认路径（未配置）</span>');
      let extra = "";
      if (d.source !== "ui" && d.env_path) extra = ' <small class="text-muted">BACKUP_ROOT=' + esc(d.env_path) + '</small>';
      else if (d.source === "default") extra = ' <small class="text-muted">默认为程序安装目录下 backups</small>';
      if (!d.writable) extra += ' <span class="stx-badge stx-badge--danger">不可写</span>';
      $("lrSource").innerHTML = badge + extra;
      // Docker 部署：展示容器内路径对应的宿主机路径 / 未挂载风险
      if (d.path) {
        api("GET", "/api/path-info?p=" + encodeURIComponent(d.path)).then((pi) => {
          if (!pi || !pi.success || !pi.hint) return;
          $("lrSource").innerHTML += '<div class="small mt-1 ' +
            (pi.level === "danger" ? "text-danger fw-bold" : "text-muted") + '">'
            + esc(pi.hint) + '</div>';
        }).catch(() => {});
      }

      const data = d.data || {};
      $("lrData").innerHTML = '<strong>' + fmtBytes(data.bytes) + '</strong>'
        + ' <small class="text-muted">/ ' + (data.files || 0) + ' 个文件'
        + (data.approximate ? '（近似）' : '') + '</small>';

      const disk = d.disk || {};
      $("lrDisk").innerHTML = disk.total_bytes
        ? '<strong>' + fmtBytes(disk.free_bytes) + '</strong> <small class="text-muted">/ ' + fmtBytes(disk.total_bytes) + '</small>'
        : '<span class="text-muted">-</span>';

      if (disk.total_bytes) {
        const pct = disk.used_percent || 0;
        const cls = pct >= 95 ? "bg-danger" : (pct >= 85 ? "bg-warning" : "bg-success");
        $("lrUsage").innerHTML = '<div class="progress" style="height:6px">'
          + '<div class="progress-bar ' + cls + '" style="width:' + pct + '%"></div></div>'
          + '<small class="text-muted">磁盘已用 ' + pct + '%</small>';
      } else {
        $("lrUsage").innerHTML = "";
      }

      const per = d.persistence || {};
      if (per.level === "warn") {
        $("lrWarn").classList.remove("d-none");
        $("lrWarnMsg").textContent = per.message;
      } else {
        $("lrWarn").classList.add("d-none");
      }

      if (!d.object_storage_configured) {
        $("lrNoObject").classList.remove("d-none");
        $("lrNoObjectMsg").innerHTML = '尚未配置 MinIO / S3 对象存储，备份文件只保存在本地：<code>'
          + esc(d.path) + '</code>（布局 <code>' + esc(d.layout || "") + '</code>）。请确认该目录磁盘容量充足，'
          + '并做好持久化或定期向离线介质转移。';
      } else {
        $("lrNoObject").classList.add("d-none");
      }
    } catch (e) {
      $("lrPath").textContent = "加载失败: " + e.message;
    }
  }
  window.loadLocalRoot = loadLocalRoot;

  window.openLocalRootModal = () => {
    if (!localRootInfo) return;
    $("lr_path_input").value = localRootInfo.path || "";
    $("lr_migrate").checked = false;
    $("lr_save_msg").textContent = "";
    let tip = '当前来源：' + (localRootInfo.source_label || "-") + '。';
    if (localRootInfo.source !== "ui") {
      tip += '保存后将写入界面配置（优先级高于环境变量）。';
    }
    $("lr_modal_tip").textContent = tip;
    if (!localRootModal) {
      const el = document.getElementById("localRootModal");
      if (el) localRootModal = STX.modal(el);
    }
    if (localRootModal) localRootModal.show();
  };

  window.saveLocalRoot = async () => {
    const path = ($("lr_path_input").value || "").trim();
    if (!path) {
      $("lr_save_msg").innerHTML = '<span class="text-danger">请填写目录路径</span>';
      return;
    }
    const btn = $("lrSaveBtn");
    const orig = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>保存中...';
    $("lr_save_msg").textContent = "";
    try {
      const r = await api("PUT", "/api/storage/local-root",
        { path: path, migrate: $("lr_migrate").checked });
      toast("本地备份存储位置已更新", "success");
      const mv = r.migrated;
      if (mv && mv.moved && mv.moved.length) {
        toast("已迁移 " + mv.moved.length + " 项历史备份", "success");
      }
      if (mv && mv.failed && mv.failed.length) {
        $("lr_save_msg").innerHTML = '<span class="text-warning">部分未迁移：' + esc(mv.failed.join("；")) + '</span>';
      }
      if (localRootModal) localRootModal.close();
      try { storageUsage = await api("GET", "/api/storage/usage"); } catch (e) { /* ignore */ }
      await loadLocalRoot();
      await loadTargets();
    } catch (e) {
      $("lr_save_msg").innerHTML = '<span class="text-danger">' + esc(e.message) + '</span>';
    } finally {
      btn.disabled = false;
      btn.innerHTML = orig;
    }
  };

  // 相对时间（"3 分钟前检查"），借鉴 Databasus 的健康检查时间展示
  const fromNow = (iso) => {
    if (!iso) return "尚未测试";
    const t = new Date(iso.includes("T") ? iso : iso.replace(" ", "T"));
    if (isNaN(t.getTime())) return "已测试";
    const diff = (Date.now() - t.getTime()) / 1000;
    if (diff < 0) return "刚刚检查";
    if (diff < 60) return "刚刚检查";
    if (diff < 3600) return Math.floor(diff / 60) + " 分钟前检查";
    if (diff < 86400) return Math.floor(diff / 3600) + " 小时前检查";
    return Math.floor(diff / 86400) + " 天前检查";
  };

  // 存储卡片状态徽章
  const statusPill = (t) => {
    if (!t.enabled) return '<span class="stx-badge stx-badge--neutral">已禁用</span>';
    if (t.last_error) return '<span class="stx-badge stx-badge--danger" title="' + esc(t.last_error) + '">异常</span>';
    if (t.last_test_at) return '<span class="stx-badge stx-badge--success">已连接</span>';
    return '<span class="stx-badge stx-badge--warning">未测试</span>';
  };

  window.toggleReveal = (id) => {
    const i = $(id);
    i.type = i.type === "password" ? "text" : "password";
  };

  // ---- P1-3：池复制两地三中心 ----
  window.openReplicaImport = async function () {
    try {
      const [targetData, taskData] = await Promise.all([
        api("GET", "/api/storage/targets"), api("GET", "/api/tasks")]);
      const targets = (targetData.targets || []).filter((target) => target.enabled);
      const tasks = Array.isArray(taskData) ? taskData : (taskData.data || taskData.tasks || []);
      const wrap = document.createElement("dialog");
      wrap.className = "stx-modal";
      wrap.innerHTML = '<form>' +
        '<div class="stx-modal-head"><h3 class="stx-modal-title">从副本清单导入</h3>' +
        '<button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>' +
        '<div class="stx-modal-body"><p class="small text-muted">源平台不可用时，可将完整副本校验后登记到本平台。增量副本需先补齐恢复链。</p>' +
        '<label class="stx-label">存储目标</label><select class="stx-select mb-3" name="target" required>' +
        '<option value="">请选择存储目标</option>' + targets.map((target) => '<option value="' + target.id + '">' + esc(target.name) + '</option>').join('') + '</select>' +
        '<label class="stx-label">关联备份任务</label><select class="stx-select mb-3" name="task" required>' +
        '<option value="">请选择备份任务</option>' + tasks.map((task) => '<option value="' + task.id + '">' + esc(task.name + ' (' + task.db_type + ')') + '</option>').join('') + '</select>' +
        '<label class="stx-label">副本清单对象键</label><input class="stx-input mb-3" name="manifest" required placeholder="pool/...aidbm-replica.json">' +
        '<label class="stx-label">可信 SHA256（可选）</label><input class="stx-input" name="checksum" pattern="[a-fA-F0-9]{64}">' +
        '</div><footer class="stx-modal-foot"><button type="button" class="stx-btn stx-btn--outline" data-close>取消</button>' +
        '<button type="submit" class="stx-btn">校验并导入</button></footer></form>';
      document.body.appendChild(wrap);
      const modal = STX.modal(wrap);
      wrap.addEventListener("stx:closed", () => wrap.remove());
      wrap.querySelector("form").addEventListener("submit", async (event) => {
        event.preventDefault();
        const form = event.currentTarget;
        const button = form.querySelector('[type="submit"]');
        button.disabled = true;
        try {
          const result = await api("POST", "/api/pool/import", {
            target_id: Number(form.elements.target.value), task_id: Number(form.elements.task.value),
            manifest_key: form.elements.manifest.value.trim(), expected_checksum: form.elements.checksum.value.trim()});
          toast("副本已导入，备份记录编号：" + result.record_id, "success", 6000);
          modal.close();
        } catch (error) { toast(error.message || "导入失败", "danger"); }
        finally { button.disabled = false; }
      });
      modal.show();
    } catch (error) { toast(error.message || "加载失败", "danger"); }
  };

  window.loadPools = async function () {
    const box = $("poolList");
    if (!box) return;
    try {
      const d = await api("GET", "/api/pool/chains");
      const chains = d.chains || [];
      if (!chains.length) {
        box.innerHTML = '<div class="text-muted small">暂无复制作业链——点击「新建复制作业链」把存储目标组织成两地三中心链路。</div>';
        return;
      }
      const arrow = ' <i class="bi bi-arrow-right text-muted"></i> ';
      box.innerHTML = '<div class="table-responsive"><table class="stx-table stx-table--compact align-middle mb-0"><thead><tr>' +
        '<th>链路</th><th>站点拓扑</th><th>模式</th><th>最近执行</th><th class="text-end">操作</th></tr></thead><tbody>' +
        chains.map((ch) => {
          const sites = (ch.sites || []).map((s) =>
            `<span title="${esc(s.site_role_cn || "")} · ${esc(s.target_type || "")}">${esc(s.name || s.target_name)}</span>`).join(arrow);
          const lr = ch.last_result;
          const lastRun = ch.last_run_at
            ? `${esc(ch.last_run_at.slice(0, 16).replace("T", " "))} · ` +
              (lr && lr.ok ? '<span class="stx-badge badge-ok">全站成功</span>'
                : '<span class="stx-badge badge-fail">存在失败</span>') +
              `（备份记录 ${(lr && lr.record_id) || "-"}）`
            : '<span class="text-muted">未执行</span>';
          return `<tr>
            <td><strong>${esc(ch.name)}</strong>${ch.enabled ? "" : ' <span class="stx-badge stx-badge--neutral">停用</span>'}</td>
            <td class="small">${sites}</td>
            <td class="small">${ch.mode === "parallel" ? "扇出并行" : "逐级级联"}</td>
            <td class="small">${lastRun}</td>
            <td class="text-end text-nowrap">
              <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runPool(${ch.id})">执行</button>
              <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openPoolModal(${ch.id})">编辑</button>
              <button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delPool(${ch.id})">删除</button>
            </td></tr>`;
        }).join("") + "</tbody></table></div>";
    } catch (e) {
      box.innerHTML = '<div class="text-danger small">加载失败: ' + esc(e.message) + "</div>";
    }
  }

  window.runPool = async function (id) {
    const rid = window.prompt("对哪条备份记录执行该链复制？输入备份记录 ID：");
    if (!rid) return;
    try {
      const d = await api("POST", `/api/pool/chains/${id}/run`, { record_id: Number(rid) });
      const r = d.result || {};
      const sites = (r.sites || []).map((s) => `站点${s.seq}=${s.status}`).join(" ");
      toast(r.ok ? "池复制完成：" + sites : "池复制存在失败：" + sites, r.ok ? "success" : "danger", 6000);
      await loadPools();
    } catch (e) { toast("执行失败: " + e.message, "danger"); }
  };

  window.delPool = async function (id) {
    const ok = await confirmDialog({ title: "删除复制作业链？", message: "仅删除链编排，存储目标与已有副本不受影响。", confirmText: "删除", danger: true });
    if (!ok) return;
    try { await api("DELETE", `/api/pool/chains/${id}`); toast("已删除"); await loadPools(); }
    catch (e) { toast(e.message, "danger"); }
  };

  window.openPoolModal = async function (id) {
    let chain = null;
    if (id) {
      try { chain = (await api("GET", `/api/pool/chains/${id}`)).chain; }
      catch (e) { toast("读取链失败: " + e.message, "danger"); return; }
    }
    let targets = [];
    try { targets = (await api("GET", "/api/storage/targets")).targets || []; }
    catch (e) { /* 忽略 */ }
    const wrap = document.createElement("dialog");
    wrap.className = "stx-modal stx-modal--lg";
    wrap.innerHTML = `
        <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-diagram-3"></i> ${id ? "编辑" : "新建"}池复制作业链</h3>
          <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
        <div class="stx-modal-body">
          <div class="row g-3">
            <div class="col-md-6"><label class="stx-label">链名称 *</label>
              <input class="stx-input" id="pl_name" placeholder="如 北京-上海-两地三中心" value="${chain ? esc(chain.name) : ""}"></div>
            <div class="col-md-3"><label class="stx-label">复制模式</label>
              <select class="stx-select" id="pl_mode">
                <option value="serial">逐级级联（serial）</option>
                <option value="parallel">扇出并行（parallel）</option>
              </select></div>
            <div class="col-md-3"><label class="stx-label">重试</label>
              <div class="input-group input-group-sm">
                <input class="stx-input" id="pl_retries" type="number" min="1" value="3" title="最大重试次数">
                <span class="input-group-text">次 /</span>
                <input class="stx-input" id="pl_retry_iv" type="number" min="1" value="30" title="重试间隔秒">
                <span class="input-group-text">s</span>
              </div></div>
          </div>
          <div class="mt-3"><label class="stx-label">站点点位（按序构成 A → B → C 拓扑）</label>
            <div id="pl_sites"></div>
            <button class="stx-btn stx-btn--sm stx-btn--outline mt-1" id="pl_add_site">+ 添加站点</button>
          </div>
        </div>
        <footer class="stx-modal-foot">
          <button type="button" class="stx-btn stx-btn--outline" data-close>取消</button>
          <button type="button" class="stx-btn" id="pl_save">保存</button>
        </footer>`;
    document.body.appendChild(wrap);
    const modal = STX.modal(wrap);
    wrap.addEventListener("stx:closed", () => { try { wrap.remove(); } catch (e) { /* noop */ } });
    const $w = (s) => wrap.querySelector(s);
    $w("pl_mode").value = chain ? chain.mode : "serial";
    const siteRow = (site) => {
      const div = document.createElement("div");
      div.className = "row g-2 align-items-center mb-2 pl-site-row";
      div.innerHTML = `
        <div class="col-md-1 text-center"><span class="stx-badge stx-badge--neutral">S${div.dataset ? "" : ""}</span></div>
        <div class="col-md-3"><select class="stx-select stx-select--sm pl-t">
          <option value="">— 选择存储目标 —</option>
          ${targets.map((t) => `<option value="${t.id}">${esc(t.name)}（${esc(t.type)}）</option>`).join("")}
        </select></div>
        <div class="col-md-3"><select class="stx-select stx-select--sm pl-role">
          <option value="production">生产中心</option>
          <option value="same_city">同城灾备</option>
          <option value="remote">异地灾备</option>
        </select></div>
        <div class="col-md-4"><input class="stx-input stx-input--sm pl-n" placeholder="站点名称（留空用目标名）"></div>
        <div class="col-md-1 text-end"><button class="stx-btn stx-btn--sm stx-btn--danger-outline pl-del">×</button></div>`;
      div.querySelector(".pl-del").onclick = () => div.remove();
      if (site) {
        div.querySelector(".pl-t").value = site.target_id;
        div.querySelector(".pl-role").value = site.site_role || "production";
        div.querySelector(".pl-n").value = site.name || "";
      }
      return div;
    };
    const renumber = () => wrap.querySelectorAll(".pl-site-row").forEach((row, i) => {
      const tag = row.querySelector(".stx-badge");
      if (tag) tag.textContent = "S" + (i + 1);
    });
    $w("pl_add_site").onclick = () => { wrap.querySelector("#pl_sites").appendChild(siteRow()); renumber(); };
    const sites0 = (chain && chain.sites && chain.sites.length) ? chain.sites : [{}];
    sites0.forEach((s) => wrap.querySelector("#pl_sites").appendChild(siteRow(s)));
    renumber();
    $w("pl_save").onclick = async () => {
      const sites = [];
      wrap.querySelectorAll(".pl-site-row").forEach((row) => {
        const tid = Number(row.querySelector(".pl-t").value || 0);
        if (tid) sites.push({
          target_id: tid,
          site_role: row.querySelector(".pl-role").value,
          name: row.querySelector(".pl-n").value.trim(),
        });
      });
      const body = {
        name: $w("pl_name").value.trim(),
        mode: $w("pl_mode").value,
        policy: { max_retries: Number($w("pl_retries").value) || 3,
                  retry_interval: Number($w("pl_retry_iv").value) || 30 },
        sites: sites,
        enabled: chain ? chain.enabled : true,
      };
      try {
        if (id) await api("PUT", `/api/pool/chains/${id}`, body);
        else await api("POST", "/api/pool/chains", body);
        toast("已保存", "success");
        modal.close();
        await loadPools();
      } catch (e) { toast("保存失败: " + e.message, "danger"); }
    };
    modal.show();
  };

  /** 副本分布视图（记录页「副本」按钮 / 池复制入口共用）。 */
  window.openPoolReplicas = async function (recordId) {
    const wrap = document.createElement("dialog");
    wrap.className = "stx-modal stx-modal--lg";
    wrap.innerHTML = `
        <div class="stx-modal-head"><h3 class="stx-modal-title"><i class="bi bi-collection"></i> 副本分布（备份记录 ${recordId}）</h3>
          <button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>
        <div class="stx-modal-body"><div class="text-muted">加载中…</div></div>`;
    document.body.appendChild(wrap);
    const modal = STX.modal(wrap);
    wrap.addEventListener("stx:closed", () => { try { wrap.remove(); } catch (e) { /* noop */ } });
    try {
      const d = await api("GET", "/api/pool/replicas?record_id=" + recordId);
      const rs = d.replicas || [];
      const box = wrap.querySelector(".stx-modal-body");
      if (!rs.length) {
        box.innerHTML = '<div class="text-muted">该记录暂无池副本（未配置启用的复制作业链，或配置链之前备份）。</div>';
      } else {
        box.innerHTML = '<table class="stx-table stx-table--compact align-middle"><thead><tr><th>链路</th><th>站点</th><th>状态</th><th>对象</th><th>大小</th><th>时间</th><th></th></tr></thead><tbody>' +
          rs.map((r) => `<tr>
            <td class="small">${esc(r.chain_name)}</td>
            <td class="small">S${r.seq} ${esc(r.target_name)}<br><span class="text-muted">${esc({ production: "生产中心", same_city: "同城灾备", remote: "异地灾备" }[r.site_role] || r.site_role || "")}</span></td>
            <td>${r.status === "success" ? (r.recoverable ? '<span class="stx-badge badge-ok">副本已校验</span>' : '<span class="stx-badge stx-badge--warning">副本待校验</span>') : r.status === "skipped" ? '<span class="stx-badge stx-badge--neutral">跳过</span>' : '<span class="stx-badge badge-fail">失败</span>'}</td>
            <td class="small text-break" style="max-width:220px"><code>${esc(r.object_key || "-")}</code><div class="text-muted">${esc(r.manifest_key || "")}</div></td>
            <td class="small">${BKP.humanSize(r.size_bytes || 0)}</td>
            <td class="small">${esc((r.created_at || "").slice(0, 19))}</td>
            <td>${r.fetchable ? `<button class="stx-btn stx-btn--sm stx-btn--outline" data-log="${r.chain_id}" data-lid="${r.id || ""}" onclick="fetchPoolBack(${recordId}, this.dataset.lid)">取回</button>` : ""}</td>
          </tr>`).join("") + "</tbody></table>" +
          `<div class="text-muted">本地一层：${esc(d.local_backup_path || "-")} · tier=${esc(d.storage_tier || "-")}</div>`;
      }
    } catch (e) {
      const box = wrap.querySelector(".stx-modal-body");
      if (box) box.innerHTML = '<div class="text-danger">' + esc(e.message) + "</div>";
    }
    modal.show();
  };

  window.fetchPoolBack = async function (recordId, logId) {
    if (!logId) { toast("副本记录无效", "warning"); return; }
    toast("正在从异地池取回…", "warning");
    try {
      const d = await api("POST", "/api/pool/fetch", { record_id: Number(recordId), log_id: Number(logId) });
      const r = d.result || {};
      toast(d.ok ? `已取回：${r.dest}（${BKP.humanSize(r.size_bytes || 0)}）`
        : "取回失败", d.ok ? "success" : "danger", 8000);
    } catch (e) { toast("取回失败: " + e.message, "danger"); }
  };

  // 存储介质筛选（左侧菜单「FTP 存储 / NFS 挂载 / 外挂存储」→ /storage?kind=xxx）
  // kind → {label, 新建预置类型, 匹配函数}
  const STORAGE_KIND_META = {
    // 统一分类（2026-12-01 菜单去重后，全部类型都从「存储设备纳管」一页进入）
    object: { label: "对象存储（S3 / MinIO）", preset: "s3", addLabel: "新增对象存储" },
    file: { label: "文件存储（NFS / CIFS / SFTP）", preset: "mount", addLabel: "新增文件存储" },
    local: { label: "本地磁盘", preset: "local", addLabel: "新增本地存储" },
    tape: { label: "磁带库", preset: "tape", addLabel: "新增磁带库" },
    dedup: { label: "去重池", preset: "dedup", addLabel: "新增去重池" },
    ftp: { label: "FTP 存储", preset: "ftp", addLabel: "新增 FTP 存储目标" },
    // 兼容旧深链（历史书签/外链 still work）
    nfs: { label: "NFS 挂载", preset: "mount", addLabel: "新增 NFS 挂载点", medium: ["nfs"] },
    mount: { label: "外挂存储", preset: "mount", addLabel: "新增外挂存储目标" },
  };

  function _storageKind() {
    let kind = "";
    try { kind = (new URLSearchParams(location.search).get("kind") || "").toLowerCase(); } catch (e) { /* 忽略 */ }
    return STORAGE_KIND_META[kind] ? kind : "";
  }

  function _mountMedium(t) {
    // mount 类目标的介质类型存在 extra_options.medium（nfs/cifs/usb/disk/other）
    const ex = (t && typeof t.extra_options === "object" && t.extra_options) ? t.extra_options
      : (t && typeof t.extra_options === "string" ? (() => { try { return JSON.parse(t.extra_options); } catch (e) { return {}; } })() : {});
    return String((ex && ex.medium) || "").toLowerCase();
  }

  // 按介质筛选：ftp → type=ftp；nfs → type=mount 且 medium=nfs（老数据无 medium 视为未分类，不进 NFS 视图）；
  // mount（外挂存储）→ 所有 type=mount（含 NFS，外挂是统称）。
  function filterTargetsByKind(list, kind) {
    if (!kind) return list;
    const typ = (t) => String((t && t.type) || "").toLowerCase();
    if (kind === "object") return list.filter(t => ["minio", "s3"].indexOf(typ(t)) >= 0);
    // 文件存储：主机侧挂载点（NFS/CIFS/iSCSI/FC）+ SFTP 远端
    if (kind === "file") return list.filter(t => ["mount", "sftp"].indexOf(typ(t)) >= 0);
    if (kind === "local") return list.filter(t => typ(t) === "local");
    if (kind === "tape") return list.filter(t => typ(t) === "tape");
    if (kind === "dedup") return list.filter(t => typ(t) === "dedup");
    if (kind === "ftp") return list.filter(t => typ(t) === "ftp");
    if (kind === "nfs") return list.filter(t => typ(t) === "mount" && _mountMedium(t) === "nfs");
    if (kind === "mount") return list.filter(t => typ(t) === "mount");
    return list;
  }

  function renderKindFilterBar(kind, count) {
    if (!kind) return;
    const meta = STORAGE_KIND_META[kind];
    const bar = $("kindFilterBar");
    const msg = $("kindFilterMsg");
    const addLabel = $("kindAddLabel");
    if (!bar || !msg) return;
    msg.innerHTML = "当前按介质筛选：<b>" + esc(meta.label) + "</b> · 共 " + count + " 项";
    if (addLabel) addLabel.textContent = meta.addLabel;
    bar.classList.remove("d-none");
  }

  async function loadTargets() {
    try {
      const data = await api("GET", "/api/storage/targets");
      const all = data.targets || [];
      window.__refreshStorage = loadTargets;   // 全局刷新钩子（dedupGc 等 window 函数用）
      const kind = _storageKind();
      const list = filterTargetsByKind(all, kind);
      renderKindFilterBar(kind, list.length);
      renderTargetList(list, kind);
      updateTierOverview(list);
    } catch (e) {
      toast("加载存储目标失败: " + e.message, "danger");
    }
    // 加载依赖状态
    try {
      const dep = await api("GET", "/api/storage/types");
      if (!dep.dependencies.minio || !dep.dependencies.s3) {
        $("depWarning").classList.remove("d-none");
        $("depMsg").textContent = "MinIO/S3 SDK 未安装，MinIO 和 S3 存储功能不可用。请执行：pip install minio";
      } else {
        $("depWarning").classList.add("d-none");
      }
    } catch (e) { /* ignore */ }
  }

  // 将目标卡片渲染到对应层级内部（不再有独立列表区）
  function renderTargetList(targets, kind) {
    const emptyEl = $("emptyState");
    if (!targets.length) {
      // 清空各层级的目标区
      for (let tier = 1; tier <= 3; tier++) {
        const tEl = $("tier" + tier + "Targets");
        if (tEl) tEl.innerHTML = "";
      }
      // 介质筛选下空列表 → 空态给出「按该介质新增」的明确入口，避免看起来点了没反应
      if (emptyEl) {
        const meta = kind ? STORAGE_KIND_META[kind] : null;
        const h = emptyEl.querySelector("h6");
        const p = emptyEl.querySelector("p");
        const btn = emptyEl.querySelector("button");
        if (meta) {
          if (h) h.textContent = "还没有" + meta.label + "目标";
          if (p) p.innerHTML = "当前按介质筛选：<b>" + esc(meta.label) + "</b>，暂无匹配的存储目标。"
            + "<br>点击下方按钮新增一个，或返回 <a href=\"/storage\">全部介质</a> 查看已配置的存储池。";
          if (btn) btn.innerHTML = '<i class="bi bi-plus-lg me-1"></i>' + meta.addLabel;
        } else {
          if (h) h.textContent = "还没有任何存储目标";
          if (p) p.innerHTML = "存储目标是备份文件的落点：MinIO 热数据(L1) → S3 冷归档(L2) → 源端本地路径(L3)。<br>建议先添加至少一个 MinIO 或 S3 目标。";
          if (btn) btn.innerHTML = '<i class="bi bi-plus-lg me-1"></i>立即添加第一个存储目标';
        }
        emptyEl.classList.remove("d-none");
      }
      return;
    }
    if (emptyEl) emptyEl.classList.add("d-none");

    // 按tier分组渲染到对应层级的 tierNTargets 容器
    for (let tier = 1; tier <= 3; tier++) {
      const container = $("tier" + tier + "Targets");
      if (!container) continue;
      const tierTargets = targets.filter(t => Number(t.tier) === tier);
      if (!tierTargets.length) {
        container.innerHTML = '<div class="text-muted small text-center py-2">暂无配置</div>';
        continue;
      }
      container.innerHTML = '<div class="tier-target-list">' +
        tierTargets.map(t => {
          const icon = TYPE_ICONS[t.type] || "bi-hdd";
          const statusOk = t.enabled && !t.last_error;
          const POOL_BADGES = { dedup: "bg-info", synthetic: "stx-badge--warning", archive: "bg-secondary" };
          const poolBadge = t.pool_kind && t.pool_kind !== "local"
            ? ' <span class="stx-badge ' + (POOL_BADGES[t.pool_kind] ||"bg-secondary") + '" style="font-size:0.6em" title="池类型">' + esc(t.pool_kind_name || t.pool_kind) + '</span>'
            : '';
          return '<div class="tier-target-item' + (!t.enabled ? ' opacity-50' : '') + '">' +
            '<div class="d-flex justify-content-between align-items-start">' +
              '<div class="flex-grow-1 min-w-0">' +
                '<div class="d-flex align-items-center gap-1 mb-1">' +
                  '<strong class="text-truncate">' + esc(t.name) + '</strong>' +
                  (t.is_default ? ' <span class="stx-badge stx-badge--primary" style="font-size:0.6em">默认</span>' : '') +
                  poolBadge +
                  statusPill(t) +
                '</div>' +
                (t.endpoint ? '<div class="small text-muted text-truncate"><i class="bi bi-link-45deg me-1"></i>' + esc(t.endpoint) + '</div>' : '') +
                (t.bucket ? '<div class="small text-muted text-truncate"><i class="bi bi-bucket me-1"></i>' + esc(t.bucket) + '</div>' : '') +
                (t.type === "dedup" ? '<div class="small text-info dedup-stat-line" data-dedup-tid="' + t.id + '"><i class="bi bi-box-seam me-1"></i>' + window.T("去重统计加载中…") + '</div>' : '') +
                '<div class="d-flex justify-content-between mt-1">' +
                  (t.last_test_at ? '<small class="text-muted">' + fromNow(t.last_test_at) + '</small>' : '') +
                '</div>' +
              '</div>' +
              '<div class="dropdown ms-2 flex-shrink-0">' +
                '<button type="button" class="stx-btn stx-btn--sm stx-btn--link text-muted p-0" data-bs-toggle="dropdown" aria-expanded="false"><i class="bi bi-three-dots-vertical"></i></button>' +
                '<ul class="dropdown-menu dropdown-menu-end">' +
                  '<li><a class="dropdown-item" href="#" onclick="editStorage(' + t.id + ');return false;"><i class="bi bi-pencil me-1"></i>编辑</a></li>' +
                  '<li><a class="dropdown-item" href="#" onclick="testStorageById(' + t.id + ');return false;"><i class="bi bi-plug me-1"></i>测试连接</a></li>' +
                  (!t.is_default ? '<li><a class="dropdown-item" href="#" onclick="setDefaultStorage(' + t.id + ');return false;"><i class="bi bi-star me-1"></i>设为默认</a></li>' : '') +
                  '<li><hr class="dropdown-divider"></li>' +
                  '<li><a class="dropdown-item text-danger" href="#" onclick="deleteStorage(' + t.id + ',\'' + esc(t.name) + '\');return false;"><i class="bi bi-trash me-1"></i>删除</a></li>' +
                '</ul>' +
              '</div>' +
            '</div>' +
          '</div>';
        }).join("") +
      '</div>';
    }
    // 去重仓库统计（异步填充，不阻塞卡片渲染）
    document.querySelectorAll("[data-dedup-tid]").forEach(function (el) {
      const tid = el.getAttribute("data-dedup-tid");
      api("GET", "/api/storage/targets/" + tid + "/dedup-stats").then(function (d) {
        const s = d.stats || {};
        el.innerHTML = '<i class="bi bi-box-seam me-1"></i>' + window.T("去重：逻辑") + ' ' + BKP.humanSize(s.logical_bytes || 0) +
          ' · ' + window.T("物理") + ' ' + BKP.humanSize(s.physical_bytes || 0) +
          ' <span class="text-success fw-semibold">' + window.T("节省") + ' ' + (s.saved_pct || 0) + '%</span>' +
          ' <a href="#" class="text-muted ms-1" onclick="dedupGc(' + tid + ');return false;" title="' + window.T("压实回收孤儿块（快照已删除的块）") + '">' + window.T("压实") + '</a>' +
          ' <a href="#" class="text-muted ms-1" onclick="dedupVerify(' + tid + ');return false;" title="' + window.T("仓库自检：块可达性 + 快照引用 + 逐块 SHA-256 内容校验") + '">' + window.T("自检") + '</a>' +
          ' <a href="#" class="text-muted ms-1" onclick="dedupReplicate(' + tid + ');return false;" title="' + window.T("块级复制到另一个去重池：只传缺失块且不重新压缩") + '">' + window.T("块级复制") + '</a>';
      }).catch(function () { el.innerHTML = ""; });
    });
  }

  window.dedupGc = async function (tid) {
    try {
      const d = await api("POST", "/api/storage/targets/" + tid + "/dedup-gc", {});
      const r = d.result || {};
      toast(window.T("压实完成：回收") + " " + (r.orphan_chunks || 0) + " " + window.T("块") + " / " + window.T("释放") + " " + BKP.humanSize(r.freed_bytes || 0), "success");
      if (window.__refreshStorage) window.__refreshStorage();
    } catch (e) { toast(window.T("压实失败") + ": " + e.message, "danger"); }
  };

  window.dedupVerify = async function (tid) {
    try {
      toast(window.T("仓库自检中（逐块校验，大库需要时间）…"), "info");
      const d = await api("POST", "/api/storage/targets/" + tid + "/dedup-verify", { deep: true });
      const r = d.result || {};
      if (r.ok) {
        toast(window.T("自检通过：") + (r.checked_chunks || 0) + " " + window.T("块 /") + " " +
              (r.snapshots || 0) + " " + window.T("个快照均完好"), "success");
      } else {
        const first = (r.issues || [{}])[0] || {};
        toast(window.T("自检发现") + " " + (r.issues || []).length + " " + window.T("项问题，首个：") +
              (first.type || "-"), "danger");
      }
    } catch (e) { toast(window.T("自检失败") + ": " + e.message, "danger"); }
  };

  window.dedupReplicate = async function (tid) {
    try {
      const d = await api("GET", "/api/storage/targets");
      const all = d.items || d.targets || d.data || [];
      const peers = all.filter(function (t) {
        return String(t.type || "").toLowerCase() === "dedup" && String(t.id) !== String(tid);
      });
      if (!peers.length) {
        toast(window.T("没有其它去重池可作为复制目标（需先新建一个 dedup 类型存储池）"), "warning");
        return;
      }
      let peerId = peers[0].id;
      if (peers.length > 1) {
        const lines = peers.map(function (p, i) { return (i + 1) + ". " + p.name + "（" + p.id + "）"; }).join("\n");
        const ans = prompt(window.T("块级复制到哪个去重池？（输入编号）") + "\n" + lines,
                           window.T("1"));
        if (!ans) return;
        const idx = parseInt(ans, 10) - 1;
        if (!peers[idx]) { toast(window.T("编号无效"), "warning"); return; }
        peerId = peers[idx].id;
      }
      toast(window.T("块级复制中（只传目标缺失块，不重压缩）…"), "info");
      const r2 = await api("POST", "/api/storage/targets/" + tid + "/dedup-replicate", { target_id: peerId });
      const x = r2.result || {};
      toast(window.T("块级复制完成：传输") + " " + (x.chunks_transferred || 0) + " " + window.T("块") +
            " / " + BKP.humanSize(x.bytes_transferred || 0) + window.T("，跳过（目标已有）") + " " +
            (x.chunks_skipped || 0) + " " + window.T("块"), "success");
      if (window.__refreshStorage) window.__refreshStorage();
    } catch (e) { toast(window.T("块级复制失败") + ": " + e.message, "danger"); }
  };

  function updateTierOverview(targets) {
    for (let tier = 1; tier <= 3; tier++) {
      const el = $("tier" + tier + "Stat");
      if (!el) continue;
      const tierTargets = targets.filter(t => Number(t.tier) === tier);
      const enabled = tierTargets.filter(t => t.enabled).length;
      const errors = tierTargets.filter(t => t.enabled && t.last_error).length;
      el.innerHTML = enabled > 0
        ? '<span class="text-success"><i class="bi bi-check-circle-fill me-1"></i>' + enabled + ' 个目标</span>'
          + (errors ? ' <span class="text-danger"><i class="bi bi-exclamation-triangle me-1"></i>' + errors + ' 个异常</span>' : '')
        : '<span class="text-muted"><i class="bi bi-dash-circle me-1"></i>未配置</span>';
    }
    // L1 本地磁盘用量可视化（未配 MinIO 时同步显示实际本地落点）
    const uEl = $("tier1Usage");
    if (uEl) {
      if (storageUsage && !storageUsage.error) {
        const pct = storageUsage.used_percent || 0;
        const barCls = pct >= 95 ? "bg-danger" : (pct >= 85 ? "bg-warning" : "bg-success");
        const hasMinio = targets.some(t => t.enabled && t.type === "minio");
        uEl.innerHTML = '<div class="progress" style="height:6px">' +
          '<div class="progress-bar ' + barCls + '" style="width:' + pct + '%"></div></div>' +
          '<small class="text-muted">已用 ' + pct + '% · ' + fmtBytes(storageUsage.used_bytes) + '/' + fmtBytes(storageUsage.total_bytes) + '</small>' +
          (!hasMinio && storageUsage.path
            ? '<div class="small text-muted mt-1 text-truncate" title="' + esc(storageUsage.path) + '">未配 MinIO，本地落盘：<code>' + esc(storageUsage.path) + '</code></div>'
            : '');
      } else {
        uEl.innerHTML = storageUsage && storageUsage.error ? '<small class="text-muted">容量获取失败</small>' : '';
      }
    }
  }

  window.loadTargets = loadTargets;
  window.openStorageModal = (preType) => {
    editingStorageId = null;
    const kind = _storageKind();
    const preset = (typeof preType === "string" && preType)
      || (kind ? STORAGE_KIND_META[kind].preset : "");
    $("storageModalTitle").textContent = "新增存储目标";
    $("storageForm").reset();
    $("st_id").value = "";
    $("stTestBtn").classList.add("d-none");
    $("stTestResult").innerHTML = "";
    if (preset) {
      $("st_type").value = preset;
      // 介质筛选进入时按该介质预置介质类型，减少一次手工选择
      if (preset === "mount" && kind === "nfs") $("st_medium_mount").value = "nfs";
    }
    onStorageTypeChange();
    storageModal.show();
  };

  window.editStorage = async (id) => {
    try {
      $("stTestResult").innerHTML = "";
      const d = await api("GET", "/api/storage/targets/" + id);
      editingStorageId = id;
      $("storageModalTitle").textContent = "编辑存储目标 - " + d.name;
      $("st_id").value = d.id;
      $("st_name").value = d.name || "";
      $("st_type").value = d.type || "";
      $("st_remark").value = d.remark || "";
      $("st_enabled").checked = !!d.enabled;
      $("st_default").checked = !!d.is_default;
      $("st_pool_kind").value = d.pool_kind || "local";
      const pol = (d.pool_policy && typeof d.pool_policy === "object") ? d.pool_policy : {};
      $("st_pool_retention").value = pol.retention_days || 0;
      $("st_pool_lock").value = pol.lock_days || 0;
      // 密码不回显，留空表示不修改
      $("st_secret_key").value = "";
      // 按类型填充字段
      onStorageTypeChange();
      if (d.type === "local") $("st_endpoint_local").value = d.endpoint || "./backups";
      else if (d.type === "tape") {
        $("st_endpoint_tape").value = d.endpoint || "";
        if (d.extra_options && typeof d.extra_options === "object") {
          $("st_tape_max_gb").value = d.extra_options.max_tape_gb || 0;
          $("st_tape_changer").value = d.extra_options.changer_device || "";
          $("st_tape_block_kb").value = d.extra_options.block_kb || 64;
          $("st_tape_staging").value = d.extra_options.staging_dir || "";
        }
      }
      else if (d.type === "sftp") {
        $("st_endpoint_sftp").value = d.endpoint || "";
        $("st_user_sftp").value = d.username || d.access_key || "root";
        $("st_bucket_sftp").value = d.bucket || "";
        $("st_prefix_sftp").value = d.prefix || "";
        const ex = (d.extra_options && typeof d.extra_options === "object") ? d.extra_options : {};
        $("st_port_sftp").value = ex.port || 22;
      }
      else if (d.type === "ftp") {
        const ex = (d.extra_options && typeof d.extra_options === "object") ? d.extra_options : {};
        $("st_endpoint_ftp").value = d.endpoint || "";
        $("st_port_ftp").value = ex.port || 21;
        $("st_user_ftp").value = d.username || d.access_key || "anonymous";
        $("st_pass_ftp").value = "";   // 密码不回显，留空=不修改
        $("st_remote_ftp").value = ex.remote_path || "";
        $("st_timeout_ftp").value = ex.timeout || 30;
        $("st_passive_ftp").checked = ex.passive !== false;
        $("st_tls_ftp").checked = !!ex.tls;
      }
      else if (d.type === "mount") {
        $("st_endpoint_mount").value = d.endpoint || "";
        $("st_medium_mount").value = _mountMedium(d) || "other";
      }
      else {
        $("st_endpoint_s3").value = d.endpoint || "";
        $("st_region").value = d.region || "";
        $("st_access_key").value = d.access_key || "";
        $("st_bucket").value = d.bucket || "";
        $("st_prefix").value = d.prefix || "";
        // 传输协议回填：endpoint 前缀优先，其次历史 extra_options.insecure
        const _ep = String(d.endpoint || "").toLowerCase();
        const _exObj = (d.extra_options && typeof d.extra_options === "object") ? d.extra_options : {};
        if ($("st_s3_scheme")) {
          $("st_s3_scheme").value = (_ep.startsWith("http://") || _exObj.insecure)
            ? "http" : (_ep.startsWith("https://") ? "https" : "auto");
        }
        if (_exObj.storage_class) $("st_storage_class").value = _exObj.storage_class;
      }
      $("stTestBtn").classList.remove("d-none");
      storageModal.show();
    } catch (e) { toast(e.message, "danger"); }
  };

  window.onStorageTypeChange = () => {
    const type = $("st_type").value;
    document.querySelectorAll(".storage-type-fields").forEach(el => el.classList.add("d-none"));
    if (type === "local") $("st_fields_local").classList.remove("d-none");
    else if (type === "tape") $("st_fields_tape").classList.remove("d-none");
    else if (type === "sftp") $("st_fields_sftp").classList.remove("d-none");
    else if (type === "ftp") $("st_fields_ftp").classList.remove("d-none");
    else if (type === "mount") $("st_fields_mount").classList.remove("d-none");
    else if (type === "minio" || type === "s3") {
      $("st_fields_s3_compat").classList.remove("d-none");
      if (type === "s3") $("st_fields_s3_extra").classList.remove("d-none");
    }
  };

  window.saveStorage = async () => {
    const name = $("st_name").value.trim();
    const type = $("st_type").value;
    if (!name || !type) { toast("名称和类型为必填项", "warning"); return; }

    // tier 由后端依据 TYPE_META 统一推导（minio=L1 / s3=L2 / local=L3），
    // 此处不再前端硬编码，避免前后端分层不一致。
    const data = { name, type };
    data.remark = $("st_remark").value.trim();
    data.enabled = $("st_enabled").checked ? 1 : 0;
    data.is_default = $("st_default").checked ? 1 : 0;
    // D3 池类型与池级策略
    data.pool_kind = $("st_pool_kind").value || "local";
    data.pool_policy = {
      retention_days: parseInt($("st_pool_retention").value || "0", 10) || 0,
      lock_days: parseInt($("st_pool_lock").value || "0", 10) || 0,
    };

    if (type === "local") {
      data.endpoint = $("st_endpoint_local").value.trim() || "./backups";
    } else if (type === "sftp") {
      data.endpoint = $("st_endpoint_sftp").value.trim();
      data.username = $("st_user_sftp").value.trim() || "root";
      data.bucket = $("st_bucket_sftp").value.trim();
      data.prefix = $("st_prefix_sftp").value.trim();
      data.secret_key = $("st_secret_key").value;  // 留空=不修改
      data.extra_options = { port: parseInt($("st_port_sftp").value || "22", 10) || 22 };
    } else if (type === "ftp") {
      data.endpoint = $("st_endpoint_ftp").value.trim();
      if (!data.endpoint) { toast("请填写 FTP 主机地址", "warning"); return; }
      data.username = $("st_user_ftp").value.trim() || "anonymous";
      data.access_key = data.username;            // 表无 username 列，用户名落 access_key
      data.secret_key = $("st_pass_ftp").value;   // 留空=不修改（新建时留空=匿名）
      data.extra_options = {
        port: parseInt($("st_port_ftp").value || "21", 10) || 21,
        remote_path: $("st_remote_ftp").value.trim(),
        timeout: parseInt($("st_timeout_ftp").value || "30", 10) || 30,
        passive: $("st_passive_ftp").checked ? 1 : 0,
        tls: $("st_tls_ftp").checked ? 1 : 0,
      };
    } else if (type === "mount") {
      data.endpoint = $("st_endpoint_mount").value.trim();
      if (!data.endpoint) { toast("请填写挂载路径", "warning"); return; }
      data.extra_options = { medium: $("st_medium_mount").value || "other" };
    } else {
      let _epVal = $("st_endpoint_s3").value.trim();
      // 传输协议：显式选择优先（统一落到 endpoint 前缀，minio/s3 两个后端
      // 都按前缀判定 secure；只写进 s3 的 extra_options 时 minio 目标不生效，
      // 这正是内网 HTTP MinIO 一律连不上的原因）。auto = 保留用户原样。
      const _scheme = ($("st_s3_scheme") || {}).value || "auto";
      if (_scheme === "http" || _scheme === "https") {
        _epVal = _epVal.replace(/^https?:\/\//i, "");
        _epVal = _scheme + "://" + _epVal;
      }
      data.endpoint = _epVal;
      data.region = $("st_region").value.trim();
      data.access_key = $("st_access_key").value.trim();
      data.bucket = $("st_bucket").value.trim();
      data.prefix = $("st_prefix").value.trim();
      data.secret_key = $("st_secret_key").value;  // 留空=不修改

      const extraOpts = {};
      if (type === "s3") extraOpts.storage_class = $("st_storage_class").value;
      // minio 与 s3 都写一份 insecure，兼容后端与历史数据
      if (_scheme === "http") extraOpts.insecure = true;
      if (type === "tape") {
        extraOpts.max_tape_gb = Number($("st_tape_max_gb").value) || 0;
        extraOpts.changer_device = $("st_tape_changer").value.trim();
        extraOpts.block_kb = Number($("st_tape_block_kb").value) || 64;
        extraOpts.staging_dir = $("st_tape_staging").value.trim();
        extraOpts.verify_after_write = 1;
      }
      data.extra_options = extraOpts;
    }

    try {
      if (editingStorageId) {
        await api("PUT", "/api/storage/targets/" + editingStorageId, data);
        toast("已更新: " + name);
      } else {
        // 新建时 secret_key 必填（MinIO/S3/SFTP 类型）；磁带/本地/外挂无需，FTP 允许匿名登录
        if (["minio", "s3", "sftp"].indexOf(type) >= 0 && !data.secret_key) {
          toast("新建 MinIO/S3/SFTP 存储需填写密码或 Secret Key", "warning");
          return;
        }
        const r = await api("POST", "/api/storage/targets", data);
        editingStorageId = r.id;
        $("st_id").value = r.id;
        $("stTestBtn").classList.remove("d-none");
        toast("已创建: " + name + " " + r.id);
      }
      storageModal.close();
      await loadTargets();
    } catch (e) { toast(e.message, "danger"); }
  };

  window.testStorageConn = async () => {
    const btn = $("stTestBtn");
    const orig = btn.innerHTML;
    const resEl = $("stTestResult");
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>测试中...';
    resEl.innerHTML = '<span class="text-muted">正在测试连接...</span>';
    try {
      const body = {};
      const sk = $("st_secret_key").value;
      if (sk) body.secret_key = sk;
      const targetId = $("st_id").value;
      const url = targetId ? "/api/storage/targets/" + targetId + "/test" : null;
      if (!url) { toast("请先保存再测试", "warning"); return; }
      const r = await api("POST", url, body);
      if (r.ok) {
        resEl.innerHTML = '<span class="text-success"><i class="bi bi-check-circle-fill me-1"></i>连接成功' +
          (r.message ? '：' + esc(r.message) : '') + (r.ms != null ? ' · ' + r.ms + 'ms' : '') + '</span>';
        toast("连接成功", "success");
      } else {
        resEl.innerHTML = '<span class="text-danger"><i class="bi bi-x-circle-fill me-1"></i>连接失败：' + esc(r.message) + '</span>';
        toast("连接失败: " + r.message, "danger");
      }
    } catch (e) {
      resEl.innerHTML = '<span class="text-danger"><i class="bi bi-x-circle-fill me-1"></i>测试异常：' + esc(e.message) + '</span>';
      toast(e.message, "danger");
    }
    finally { btn.disabled = false; btn.innerHTML = orig; }
  };

  window.testStorageById = async (id) => {
    try {
      const r = await api("POST", "/api/storage/targets/" + id + "/test");
      toast(r.ok ? "连接成功: " + r.message : "连接失败: " + r.message, r.ok ? "success" : "danger");
      await loadTargets();
    } catch (e) { toast(e.message, "danger"); }
  };

  window.setDefaultStorage = async (id) => {
    try { await api("POST", "/api/storage/targets/" + id + "/default"); toast("已设为默认"); await loadTargets(); }
    catch (e) { toast(e.message, "danger"); }
  };

  window.deleteStorage = async (id, name) => {
    const ok = await confirmDialog({ title: "删除存储目标", message: "确定删除存储目标「" + name + "」？此操作不可逆。", confirmText: "确认删除", danger: true });
    if (!ok) return;
    try { await api("DELETE", "/api/storage/targets/" + id); toast("已删除: " + name); await loadTargets(); }
    catch (e) { toast(e.message, "danger"); }
  };

  window.showInstallHint = () => {
    alert("安装 MinIO SDK 命令：\n\npip install minio\n\n安装后重启平台即可启用 MinIO 和 S3 存储。");
  };

  // ========== 复制策略配置 ==========
  let replicateConfigModal = null;

  window.openReplicateConfig = async () => {
    if (!replicateConfigModal) {
      const el = document.getElementById("replicateConfigModal");
      if (el) replicateConfigModal = STX.modal(el);
    }
    // 加载当前配置
    try {
      const cfg = await api("GET", "/api/storage/replication-config");
      $("rep_l1_minio").checked = !!cfg.push_l1_minio;
      $("rep_l2_s3").checked = !!cfg.push_l2_s3;
      $("rep_l3_local").checked = !!cfg.push_l3_local;
      $("rep_timing").value = cfg.timing || "immediate";
      $("rep_max_retries").value = cfg.max_retries || 3;
      $("rep_retry_interval").value = cfg.retry_interval || 30;
    } catch (e) {
      // 使用默认值（默认三级全开）
      $("rep_l1_minio").checked = true;
      $("rep_l2_s3").checked = true;
      $("rep_l3_local").checked = true;
      $("rep_timing").value = "immediate";
      $("rep_max_retries").value = 3;
      $("rep_retry_interval").value = 30;
    }
    if (replicateConfigModal) replicateConfigModal.show();
  };

  window.saveReplicateConfig = async () => {
    const cfg = {
      push_l1_minio: $("rep_l1_minio").checked ? 1 : 0,
      push_l2_s3: $("rep_l2_s3").checked ? 1 : 0,
      push_l3_local: $("rep_l3_local").checked ? 1 : 0,
      timing: $("rep_timing").value,
      max_retries: Number($("rep_max_retries").value) || 3,
      retry_interval: Number($("rep_retry_interval").value) || 30,
    };
    try {
      await api("POST", "/api/storage/replication-config", cfg);
      toast("复制策略已保存", "success");
      if (replicateConfigModal) replicateConfigModal.close();
    } catch (e) { toast(e.message, "danger"); }
  };

  async function initStorage() {
    const smEl = document.getElementById("storageModal");
    if (smEl) storageModal = STX.modal(smEl);
    const rcEl = document.getElementById("replicateConfigModal");
    if (rcEl) replicateConfigModal = STX.modal(rcEl);
    loadPools();   // P1-3 池复制作业链
    try {
      storageUsage = await api("GET", "/api/storage/usage");
    } catch (e) {
      storageUsage = { error: String(e.message) };
    }
    await loadLocalRoot();
    await loadTargets();
    try { await loadLifecycle(); } catch (e) { /* 生命周期模块未就绪时忽略 */ }
  }

  // =======================  冷热分级生命周期  =======================
  async function loadLifecycle() {
    try {
      const d = await api("GET", "/api/lifecycle");
      const cfg = d.config || {};
      $("lcL1L2").value = cfg.l1_to_l2_days != null ? cfg.l1_to_l2_days : 7;
      $("lcL2L3").value = cfg.l2_to_l3_days != null ? cfg.l2_to_l3_days : 30;
      $("lcCap").value = cfg.capacity_threshold_pct != null ? cfg.capacity_threshold_pct : 85;
      $("lcRetain").value = cfg.retention_days != null ? cfg.retention_days : 90;
      $("lcEnabled").checked = !!cfg.enabled;
      $("lcExpiry").checked = !!cfg.enable_expiry;
      const st = d.status || {};
      const tiers = st.tiers || {};
      const setT = st.set_types || {};
      const fmt = (t) => (t ? (t.count + " 个 · " + (t.human || "0 B")) : "0 个");
      $("lcTier1").innerHTML = '<i class="bi bi-cloud-arrow-up me-1"></i><strong>L1 MinIO 热数据</strong>：' + fmt(tiers["1"]);
      $("lcTier2").innerHTML = '<i class="bi bi-cloud-check me-1"></i><strong>L2 S3 冷数据</strong>：' + fmt(tiers["2"]);
      $("lcTier3").innerHTML = '<i class="bi bi-hdd me-1"></i><strong>L3 源端导出</strong>：' + fmt(tiers["3"]);
      const types = Object.keys(setT).map(k => k + ":" + setT[k]).join(" / ") || "—";
      const msgEl = $("lcMsg");
      if (msgEl) msgEl.innerHTML = '<span class="text-muted">共 ' + (st.total_sets || 0) + ' 个备份集（' + types + '）</span>';
    } catch (e) {
      toast("加载生命周期状态失败: " + e.message, "danger");
    }
  }

  window.loadLifecycle = loadLifecycle;

  window.saveLifecycle = async () => {
    const cfg = {
      enabled: $("lcEnabled").checked ? 1 : 0,
      enable_expiry: $("lcExpiry").checked ? 1 : 0,
      l1_to_l2_days: Number($("lcL1L2").value) || 0,
      l2_to_l3_days: Number($("lcL2L3").value) || 0,
      capacity_threshold_pct: Number($("lcCap").value) || 0,
      retention_days: Number($("lcRetain").value) || 0,
    };
    try {
      await api("POST", "/api/lifecycle/config", cfg);
      toast("生命周期策略已保存", "success");
      await loadLifecycle();
    } catch (e) { toast(e.message, "danger"); }
  };

  window.runLifecycle = async () => {
    try {
      const d = await api("POST", "/api/lifecycle/run");
      const s = (d.summary || {});
      toast("生命周期执行完成：流转 " + (s.moved || 0) + "，清理 " + (s.expired || 0) + "，异常 " + (s.errors || 0), "success");
      await loadLifecycle();
    } catch (e) { toast(e.message, "danger"); }
  };

  // =======================  保护策略 (Protection)  =======================
  let policyModalInst = null, bindModalInst = null, currentPolicyId = null, bindPolicyId = null;

  // 各等级默认策略（与 core/policy.py ProtectionPolicyService.DEFAULTS 保持一致）
  const LEVEL_DEFAULTS = {
    core: {
      rpo: 0, rto: 15,
      backup_strategy: { type: "full", mode: "physical", frequency: "PT15M", incremental: true, parallel: 4, sync_mode: "strong" },
      link_strategy: { replication: "sync", cross_site: true, consistency: "strong" },
      retention: { days: 90, count: 200, lifecycle: { l1_to_l2_days: 1, l2_to_l3_days: 7 } },
    },
    important: {
      rpo: 15, rto: 60,
      backup_strategy: { type: "full", mode: "logical", frequency: "PT1H", incremental: true, parallel: 2, sync_mode: "async" },
      link_strategy: { replication: "async", cross_site: true, consistency: "eventual" },
      retention: { days: 30, count: 100, lifecycle: { l1_to_l2_days: 3, l2_to_l3_days: 15 } },
    },
    general: {
      rpo: 240, rto: 240,
      backup_strategy: { type: "full", mode: "logical", frequency: "P1D", incremental: false, parallel: 1, sync_mode: "async" },
      link_strategy: { replication: "async", cross_site: false, consistency: "eventual" },
      retention: { days: 14, count: 50, lifecycle: { l1_to_l2_days: 7, l2_to_l3_days: 30 } },
    },
  };

  function levelBadge(level) {
    const map = {
      core: ["var(--primary)", "核心"],
      important: ["var(--warning)", "重要"],
      general: ["var(--text-muted)", "一般"],
    };
    const m = map[level] || ["var(--text-muted)", level || "-"];
    return '<span class="stx-badge" style="background:' + m[0] + ';color:var(--text-on-dark)">' + m[1] + '</span>';
  }

  function rpoText(min) {
    min = Number(min) || 0;
    return min === 0 ? "近实时 (0 分)" : (min + " 分钟");
  }

  function rtoText(min) {
    min = Number(min) || 0;
    if (min === 0) return "—";
    if (min >= 60) return (min / 60) + " 小时";
    return min + " 分钟";
  }

  function backupModeText(strategy) {
    if (!strategy || typeof strategy !== "object") return "—";
    const parts = [];
    if (strategy.mode) parts.push(strategy.mode === "physical" ? "物理" : "逻辑");
    if (strategy.type) parts.push(strategy.type);
    return parts.join(" · ") || "—";
  }

  function showPolicyError(msg) {
    const el = $("pFormError");
    el.textContent = msg;
    el.classList.remove("d-none");
  }

  window.loadPolicies = async function () {
    const rows = await api("GET", "/api/policy");
    const tbody = $("policyTable");
    if (!rows || !rows.length) {
      $("emptyState").classList.remove("d-none");
      $("policyCard").classList.add("d-none");
      return;
    }
    $("emptyState").classList.add("d-none");
    $("policyCard").classList.remove("d-none");
    tbody.innerHTML = rows.map(function (p) {
      return '<tr>' +
        '<td>' + p.id + '</td>' +
        '<td>' + esc(p.name) + '</td>' +
        '<td>' + levelBadge(p.level) + '</td>' +
        '<td>' + rpoText(p.rpo_target_min) + '</td>' +
        '<td>' + rtoText(p.rto_target_min) + '</td>' +
        '<td class="small" title="' + esc((p.next_runs || []).join(' / ')) + '">' + esc(p.schedule_summary || backupModeText(p.backup_strategy)) + '</td>' +
        '<td>' + (p.enabled ? '<span class="stx-badge badge-ok">已启用</span>' : '<span class="stx-badge stx-badge--neutral">' + T("已停用") + '</span>') + '</td>' +
        '<td>' + (p.bound_task_count || 0) + ' 个</td>' +
        '<td class="text-end">' +
          '<button class="stx-btn stx-btn--sm stx-btn--outline me-1" onclick="viewPolicyRecords(' + p.id + ')">备份记录</button>' +
          '<button class="stx-btn stx-btn--sm stx-btn--outline me-1" onclick="editPolicy(' + p.id + ')">编辑</button>' +
          '<button class="stx-btn stx-btn--sm stx-btn--outline me-1" onclick="openBindModal(' + p.id + ')">绑定</button>' +
          '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="deletePolicy(' + p.id + ')">删除</button>' +
        '</td>' +
      '</tr>';
    }).join("");
  }

  async function initProtection() {
    const pmEl = document.getElementById("policyModal");
    if (pmEl) policyModalInst = STX.modal(pmEl);
    const bmEl = document.getElementById("bindModal");
    if (bmEl) bindModalInst = STX.modal(bmEl);

    // ---- 调度表单 ↔ 结构化 backup_strategy（2026-11-13 重构）----
    function collectSchedule() {
      const unit = $("p_sched_interval_unit").value;
      const mult = unit === "days" ? 1440 : (unit === "hours" ? 60 : 1);
      const val = Number($("p_sched_interval_value").value) || 1;
      const days = Array.from(document.querySelectorAll(".p-full-day:checked"))
        .map(function (x) { return Number(x.value); });
      return {
        enabled: true,
        type: $("p_sched_type").value,
        cron_expr: $("p_sched_cron").value.trim(),
        interval_minutes: Math.max(1, Math.round(val * mult)),
        full_mode: $("p_sched_mode").value,
        full_type: $("p_full_type").value,
        full_days: days,
        full_time: $("p_full_time").value || "02:00",
        full_cron_expr: $("p_full_cron").value.trim(),
        backup_mode: $("p_backup_mode").value,
      };
    }

    function collectRetention() {
      return {
        days: Number($("p_ret_days").value) || 0,
        count: Number($("p_ret_count").value) || 0,
        lock_days: Number($("p_ret_lock").value) || 0,
      };
    }

    function applyScheduleToForm(bs) {
      const b = bs || {};
      $("p_sched_mode").value = b.full_mode === "mixed" ? "mixed" : "full_only";
      $("p_sched_type").value = b.type === "cron" ? "cron" : "interval";
      $("p_sched_cron").value = b.cron_expr || "";
      const mins = Number(b.interval_minutes || 1440);
      let unit = "minutes", val = mins;
      if (mins % 1440 === 0) { unit = "days"; val = mins / 1440; }
      else if (mins % 60 === 0) { unit = "hours"; val = mins / 60; }
      $("p_sched_interval_unit").value = unit;
      $("p_sched_interval_value").value = val;
      $("p_full_type").value = b.full_type === "cron" ? "cron" : "week";
      const days = (b.full_days && b.full_days.length)
        ? b.full_days.map(Number) : [6];
      document.querySelectorAll(".p-full-day").forEach(function (cb) {
        cb.checked = days.indexOf(Number(cb.value)) >= 0;
      });
      $("p_full_time").value = b.full_time || "02:00";
      $("p_full_cron").value = b.full_cron_expr || "";
      $("p_backup_mode").value = b.backup_mode || "";
      window.onSchedTypeChange();
      window.onFullTypeChange();
    }

    window.onSchedTypeChange = function () {
      const cron = $("p_sched_type").value === "cron";
      $("p_interval_box").classList.toggle("d-none", cron);
      $("p_cron_box").classList.toggle("d-none", !cron);
    };

    window.onFullTypeChange = function () {
      const cron = $("p_full_type").value === "cron";
      $("p_full_days_box").classList.toggle("d-none", cron);
      $("p_full_time_box").classList.toggle("d-none", cron);
      $("p_full_cron_box").classList.toggle("d-none", !cron);
    };

    window.previewPolicy = async function () {
      try {
        const pv = await api("POST", "/api/policy/preview", {
          backup_strategy: collectSchedule(),
          retention: collectRetention(),
        });
        let html = "<b>" + esc(pv.summary || "") + "</b>";
        if (pv.next_runs && pv.next_runs.length) {
          html += "　下次执行：" + esc(pv.next_runs.join(" / "));
        }
        const f = pv.task_fields || {};
        const bits = [];
        if (f.schedule_type) bits.push("主调度 " + (f.schedule_type === "cron" ? f.cron_expr : f.interval_minutes + " 分钟"));
        if (f.mixed_backup) bits.push("组合备份开启（全量 " + (f.full_schedule_days ? "周" + f.full_schedule_days : f.full_schedule_expr) + "）");
        if (f.retention_days) bits.push("保留 " + f.retention_days + " 天");
        if (f.retention_count) bits.push(f.retention_count + " 份");
        if (bits.length) html += "<div class=\"text-muted mt-1\">下发到任务：" + esc(bits.join(" · ")) + "</div>";
        $("pPreviewText").innerHTML = html;
      } catch (e) { showPolicyError("预览失败: " + e.message); }
    };

    window.openPolicyModal = function () {
      currentPolicyId = null;
      $("policyModalTitle").textContent = "新建保护策略";
      $("p_id").value = "";
      $("p_name").value = "";
      $("p_level").value = "general";
      $("p_rpo").value = 240;
      $("p_rto").value = 240;
      $("p_link_strategy").value = "";
      $("p_ret_days").value = 14;
      $("p_ret_count").value = 50;
      $("p_ret_lock").value = 0;
      applyScheduleToForm({ type: "interval", interval_minutes: 1440, full_mode: "full_only" });
      $("pPreviewText").textContent = "填写后点「预览生效效果」查看摘要与下次执行时间";
      $("p_enabled").checked = true;
      $("pFormError").classList.add("d-none");
      policyModalInst.show();
    };

    window.onLevelChange = function () {
      const level = $("p_level").value;
      const d = LEVEL_DEFAULTS[level] || LEVEL_DEFAULTS.general;
      $("p_rpo").value = d.rpo;
      $("p_rto").value = d.rto;
    };

    window.fillPolicyDefaults = function () {
      const level = $("p_level").value;
      const d = LEVEL_DEFAULTS[level] || LEVEL_DEFAULTS.general;
      $("p_rpo").value = d.rpo;
      $("p_rto").value = d.rto;
      if (d.backup_strategy) applyScheduleToForm(d.backup_strategy);
      $("p_link_strategy").value = JSON.stringify(d.link_strategy, null, 2);
      const r = d.retention || {};
      $("p_ret_days").value = r.days || 0;
      $("p_ret_count").value = r.count || 0;
      if (!r.lock_days) $("p_ret_lock").value = 0;
    };

    window.savePolicy = async function () {
      const name = $("p_name").value.trim();
      if (!name) { showPolicyError("策略名称为必填"); return; }
      const payload = {
        name: name,
        level: $("p_level").value,
        rpo_target_min: Number($("p_rpo").value) || 0,
        rto_target_min: Number($("p_rto").value) || 0,
        enabled: $("p_enabled").checked ? 1 : 0,
        backup_strategy: collectSchedule(),
        retention: collectRetention(),
      };
      const rawLink = $("p_link_strategy").value.trim();
      if (rawLink) {
        try { payload.link_strategy = JSON.parse(rawLink); }
        catch (e) { showPolicyError("容灾链路策略不是合法 JSON: " + e.message); return; }
      }
      try {
        let resp;
        if (currentPolicyId) {
          resp = await api("PUT", "/api/policy/" + currentPolicyId, payload);
          toast("策略已更新", "success");
        } else {
          resp = await api("POST", "/api/policy", payload);
          toast("策略已创建", "success");
        }
        const n = (resp && resp.sync && resp.sync.updated) || 0;
        if (n) toast("已同步 " + n + " 个绑定任务的调度与保留", "info", 4000);
        policyModalInst.close();
        await loadPolicies();
      } catch (e) { showPolicyError(e.message); }
    };

    window.editPolicy = async function (id) {
      const p = await api("GET", "/api/policy/" + id);
      currentPolicyId = id;
      $("policyModalTitle").textContent = "编辑保护策略";
      $("p_id").value = id;
      $("p_name").value = p.name || "";
      $("p_level").value = p.level || "general";
      $("p_rpo").value = p.rpo_target_min != null ? p.rpo_target_min : 0;
      $("p_rto").value = p.rto_target_min != null ? p.rto_target_min : 0;
      applyScheduleToForm(p.backup_strategy || {});
      $("p_link_strategy").value = p.link_strategy ? JSON.stringify(p.link_strategy, null, 2) : "";
      const r = p.retention || {};
      $("p_ret_days").value = r.days || 0;
      $("p_ret_count").value = r.count || 0;
      $("p_ret_lock").value = r.lock_days || 0;
      $("p_enabled").checked = !!p.enabled;
      $("pFormError").classList.add("d-none");
      policyModalInst.show();
      previewPolicy();
    };

    window.deletePolicy = async function (id) {
      const ok = await confirmDialog({
        title: "删除保护策略",
        message: "确定删除该策略？关联任务将自动解绑（保护列清空），此操作不可恢复。",
        confirmText: "删除", danger: true,
      });
      if (!ok) return;
      try {
        await api("DELETE", "/api/policy/" + id);
        toast("策略已删除", "success");
        await loadPolicies();
      } catch (e) { toast(e.message, "danger"); }
    };

    window.viewPolicyRecords = function (id) {
      location.href = "/records?policy_id=" + id;
    };

    // ---- 绑定任务：覆盖平台全部备份类型（数据库/文件/对象存储/容器/虚拟机/OS） ----
    // 这些类型任务没有「逻辑/物理」之分，策略只下发调度与保留（后端按库型能力过滤）
    let bindTasks = [];
    let bindChecked = new Set();
    const BIND_TYPE_CN = {
      mysql: "MySQL", mariadb: "MariaDB", oracle: "Oracle", postgresql: "PostgreSQL",
      kingbase: "人大金仓", opengauss: "openGauss", panwei: "磐维", highgo: "瀚高",
      uxdb: "优炫", dameng: "达梦", sqlserver: "SQL Server", redis: "Redis",
      mongodb: "MongoDB", neo4j: "Neo4j", tidb: "TiDB", oceanbase: "OceanBase",
      file: "文件备份", synology: "群晖 NAS", object_storage: "对象存储",
      docker: "Docker", k8s: "Kubernetes", vm: "虚拟机", os: "操作系统",
    };
    const BIND_CATEGORIES = [
      { key: "obj", label: "对象存储 / 容器", types: ["object_storage", "docker", "k8s"] },
      { key: "file", label: "文件/NAS", types: ["file", "synology"] },
      { key: "vm", label: "虚拟机 / 操作系统", types: ["vm", "os"] },
      { key: "db", label: "数据库", types: [
        "mysql", "mariadb", "oracle", "postgresql", "kingbase", "opengauss",
        "panwei", "highgo", "uxdb", "dameng", "sqlserver", "redis", "mongodb",
        "neo4j", "tidb", "oceanbase"] },
    ];
    function bindCategory(dbType) {
      const t = String(dbType || "").toLowerCase();
      for (const c of BIND_CATEGORIES) if (c.types.indexOf(t) >= 0) return c;
      return { key: "other", label: "其它类型", types: [] };
    }

    window.renderBindList = function () {
      const flt = ($("bindTypeFilter") || {}).value || "";
      const tbody = $("bindTable");
      if (!tbody) return;
      const rows = bindTasks.filter(function (t) {
        return !flt || String(t.db_type || "").toLowerCase() === flt;
      });
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="4" class="text-muted text-center">' +
          esc(flt ? "该类型下暂无备份任务" : "暂无备份任务") + "</td></tr>";
      } else {
        // 按类别分组渲染：数据库 / 文件 / 对象存储·容器 / 虚拟机·OS / 其它
        const groups = {};
        rows.forEach(function (t) {
          const c = bindCategory(t.db_type);
          (groups[c.key] = groups[c.key] || { label: c.label, items: [] }).items.push(t);
        });
        const order = ["obj", "file", "vm", "db", "other"];
        tbody.innerHTML = order.filter(function (k) { return groups[k]; }).map(function (k) {
          const g = groups[k];
          const head = '<tr class="is-muted"><td colspan="4" class="small fw-semibold">' +
            esc(g.label) + '（' + g.items.length + '）</td></tr>';
          const body = g.items.map(function (t) {
            const checked = bindChecked.has(Number(t.id)) ? "checked" : "";
            const cur = t.policy_id
              ? (t.policy_id === bindPolicyId ? '<span class="stx-badge badge-ok">本策略</span>'
                                              : '<span class="stx-badge stx-badge--neutral">其他</span>')
              : '<span class="text-muted">未绑定</span>';
            const cn = BIND_TYPE_CN[String(t.db_type || "").toLowerCase()] || t.db_type;
            return '<tr>' +
              '<td><input class="stx-checkbox bind-check" type="checkbox" value="' + t.id +
              '" ' + checked + ' onchange="onBindCheck(this)"></td>' +
              '<td>' + esc(t.name) + '</td>' +
              '<td><span class="stx-badge stx-badge--info">' + esc(cn) + '</span></td>' +
              '<td>' + cur + '</td>' +
            '</tr>';
          }).join("");
          return head + body;
        }).join("");
      }
      const stats = $("bindStats");
      if (stats) {
        const cats = {};
        bindTasks.forEach(function (t) {
          const c = bindCategory(t.db_type).key;
          cats[c] = (cats[c] || 0) + 1;
        });
        stats.textContent = "共 " + bindTasks.length + " 个任务可绑定（已勾选 " +
          bindChecked.size + " 个）：对象存储/容器 " + (cats.obj || 0) +
          " · 文件/NAS " + (cats.file || 0) + " · 虚拟机/OS " + (cats.vm || 0) +
          " · 数据库 " + (cats.db || 0) + (cats.other ? " · 其它 " + cats.other : "");
      }
    };

    window.onBindCheck = function (cb) {
      const id = Number(cb.value);
      if (cb.checked) bindChecked.add(id); else bindChecked.delete(id);
      const stats = $("bindStats");
      if (stats) {
        const tail = stats.textContent.replace(/已勾选 \d+ 个/, "已勾选 " + bindChecked.size + " 个");
        stats.textContent = tail;
      }
    };

    window.openBindModal = async function (id) {
      bindPolicyId = id;
      const [policy, tasks] = await Promise.all([
        api("GET", "/api/policy/" + id),
        api("GET", "/api/tasks?limit=1000"),
      ]);
      const boundIds = new Set((policy.bound_tasks || []).map(function (t) { return Number(t.id); }));
      bindTasks = tasks || [];
      bindChecked = new Set(boundIds);
      $("bindHint").textContent = "勾选要绑定到「" + policy.name +
        "」的备份任务（数据库 / 文件 / 对象存储 / 容器 / 虚拟机 / 操作系统 全部类型）：";
      // 类型筛选下拉：按实际存在的类型填充，带中文名与数量
      const sel = $("bindTypeFilter");
      if (sel) {
        const counts = {};
        bindTasks.forEach(function (t) {
          const k = String(t.db_type || "").toLowerCase();
          counts[k] = (counts[k] || 0) + 1;
        });
        const keys = Object.keys(counts).sort(function (a, b) { return counts[b] - counts[a]; });
        sel.innerHTML = '<option value="">全部备份类型（' + bindTasks.length + '）</option>' +
          keys.map(function (k) {
            return '<option value="' + esc(k) + '">' +
              esc((BIND_TYPE_CN[k] || k) + "（" + counts[k] + "）") + "</option>";
          }).join("");
      }
      window.renderBindList();
      $("bindSelectAll").checked = false;
      bindModalInst.show();
    };

    window.toggleBindAll = function (checked) {
      const flt = ($("bindTypeFilter") || {}).value || "";
      bindTasks.forEach(function (t) {
        if (!flt || String(t.db_type || "").toLowerCase() === flt) {
          const id = Number(t.id);
          if (checked) bindChecked.add(id); else bindChecked.delete(id);
        }
      });
      window.renderBindList();
    };

    window.saveBind = async function () {
      const checked = Array.from(bindChecked);
      try {
        const policy = await api("GET", "/api/policy/" + bindPolicyId);
        const prevBound = new Set((policy.bound_tasks || []).map(function (t) { return Number(t.id); }));
        const checkedSet = new Set(checked);
        const toUnbind = [];
        prevBound.forEach(function (id) { if (!checkedSet.has(id)) toUnbind.push(id); });
        if (checked.length) {
          await api("POST", "/api/policy/" + bindPolicyId + "/bind", { task_ids: checked });
        }
        if (toUnbind.length) {
          await api("DELETE", "/api/policy/" + bindPolicyId + "/bind", { task_ids: toUnbind });
        }
        toast("绑定已保存", "success");
        bindModalInst.close();
        await loadPolicies();
      } catch (e) { toast(e.message, "danger"); }
    };

    await loadPolicies();
  }

  // ======================= 迁移保护（Phase 2） =======================
  async function initMigration() {
    const migrationModalEl = document.getElementById("migrationModal");
    const migrationModalInst = migrationModalEl ? STX.modal(migrationModalEl) : null;

    async function loadTasksInto(sel) {
      try {
        const tasks = await api("GET", "/api/tasks");
        sel.innerHTML = '<option value="">请选择备份任务</option>' + (tasks || []).map(function (t) {
          return '<option value="' + t.id + '">' + esc(t.name) + ' (' + esc(t.db_type) + ')</option>';
        }).join("");
      } catch (e) {
        sel.innerHTML = '<option value="">加载任务失败</option>';
      }
    }

    window.loadMigrations = async function () {
      const rows = await api("GET", "/api/migration");
      const pg = Pager.slice("migrations", rows);
      $("migrationTable").innerHTML = pg.list.map(function (p, pi) {
        const verified = p.verified
          ? '<span class="stx-badge badge-ok">已校验</span>'
          : '<span class="stx-badge stx-badge--neutral">未校验</span>';
        const golden = p.golden_backup_record_id ? String(p.golden_backup_record_id) : '-';
        const taskLabel = p.task_id ? (esc(p.task_name || ("任务 " + p.task_id))) : '-';
        return '<tr>' +
          '<td>' + (pg.startNo + pi) + '</td>' +
          '<td>' + taskLabel + '</td>' +
          '<td><span class="stx-badge stx-badge--info">' + esc(p.stage || '-') + '</span></td>' +
          '<td>' + golden + '</td>' +
          '<td>' + verified + '</td>' +
          '<td>' + (p.old_retention_days != null ? p.old_retention_days : '-') + '</td>' +
          '<td>' + statusBadge(p.status) + '</td>' +
          '<td>' + esc(p.note || '') + '</td>' +
          '<td class="text-end">' +
            '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="verifyMigration(' + p.id + ')">' +
            '<i class="bi bi-check2-circle"></i> 验证</button>' +
          '</td>' +
        '</tr>';
      }).join("") || '<tr><td colspan="9" class="text-muted text-center">暂无迁移计划</td></tr>';
    Pager.attach("migrations", $("migrationTable"), pg.page, pg.pages, pg.total, window.loadMigrations);
    };

    window.verifyMigration = async function (id) {
      try {
        const r = await api("POST", "/api/migration/" + id + "/verify");
        toast(r.message || ("校验" + (r.verified ? "通过" : "未通过")),
              r.verified ? "success" : "warning");
        await loadMigrations();
      } catch (e) { toast(e.message, "danger"); }
    };

    window.openMigrationModal = async function () {
      await loadTasksInto($("m_task_id"));
      $("m_stage").value = "pre";
      $("m_note").value = "";
      $("m_old_retention_days").value = 30;
      $("m_old_retention_wrap").style.display = "none";
      if (migrationModalInst) migrationModalInst.show();
    };

    window.saveMigration = async function () {
      const task_id = Number($("m_task_id").value);
      if (!task_id) { toast("请选择备份任务", "warning"); return; }
      const payload = {
        task_id: task_id,
        stage: $("m_stage").value,
        old_retention_days: Number($("m_old_retention_days").value) || null,
        note: $("m_note").value,
      };
      try {
        await api("POST", "/api/migration", payload);
        toast("迁移计划已创建并触发 " + payload.stage, "success");
        if (migrationModalInst) migrationModalInst.close();
        await loadMigrations();
      } catch (e) { toast(e.message, "danger"); }
    };

    // 阶段联动：post 才显示旧库保留天数
    $("m_stage").addEventListener("change", function () {
      $("m_old_retention_wrap").style.display = this.value === "post" ? "" : "none";
    });

    $("newMigrationBtn").addEventListener("click", window.openMigrationModal);
    $("migrationSaveBtn").addEventListener("click", window.saveMigration);

    await loadMigrations();
  }

  // ======================= 一站式数据迁移计划（DTS 对标） =======================
  async function initDbMigrate() {
    const dmModalEl = document.getElementById("dbMigrateModal");
    const dmModalInst = dmModalEl ? STX.modal(dmModalEl) : null;
    const dmDetailEl = document.getElementById("dbMigrateDetailModal");
    const dmDetailInst = dmDetailEl ? STX.modal(dmDetailEl) : null;

    // 迁移计划的类型下拉：按平台真实支持的类型全量填充（源/目标各一个）。
    // 历史实现是模板里硬编码 mysql/postgresql 两个 option，用户看不到
    // MariaDB、金仓、达梦、Oracle、SQL Server 等同样支持迁移的类型。
    const DM_TGT_AUTO_CREATE = ["mysql", "mariadb"];   // 只有这两种支持自动建库
    async function dmFillTypeSelects() {
      if (window.BKP && BKP.ensureMeta) {
        try { await BKP.ensureMeta(); } catch (e) { /* 内部已兜底 */ }
      }
      [["dm_src_db_type", "dm_src_port"], ["dm_tgt_db_type", "dm_tgt_port"]]
        .forEach(function (pair) {
          const sel = $(pair[0]);
          if (!sel) return;
          const needFill = !sel.options || !sel.options.length;
          const afterFill = function (el, types) {
            // 默认 MySQL/MariaDB（与模板默认端口 3306 一致）
            if (!el.value && types.indexOf("mysql") >= 0) el.value = "mysql";
            if (pair[0] === "dm_tgt_db_type") dmUpdateTgtDbHint();
          };
          if (needFill) {
            // 迁移复用同步引擎执行，因此类型清单取 sync_types
            // （= 同步插件注册表；不列 file 等非数据库类型）
            fillDbTypeSelect(sel, [], { typesKey: "sync_types", onReady: afterFill });
          } else {
            afterFill(sel, [sel.value]);
          }
          if (!sel.dataset.dmPortBound) {
            sel.dataset.dmPortBound = "1";
            sel.addEventListener("change", function () {
              const p = (META.default_ports || {})[sel.value];
              if (p) $(pair[1]).value = p;
              if (pair[0] === "dm_tgt_db_type") dmUpdateTgtDbHint();
            });
          }
        });
    }

    // 目标库能否自动创建，直接写在标签上，避免用户误以为所有类型都会建库
    function dmUpdateTgtDbHint() {
      const el = document.getElementById("dm_tgt_db_name_label");
      if (!el) return;
      const t = $("dm_tgt_db_type").value;
      el.textContent = DM_TGT_AUTO_CREATE.indexOf(t) >= 0
        ? "数据库 *（不存在将自动创建）"
        : "数据库 *（需已存在）";
    }

    function statusBadgeDbMigrate(s) {
      const m = {
        created: ["bg-secondary", "已创建"],
        checking: ["badge-run", "预检查中"],
        migrating: ["badge-run", "迁移中"],
        verifying: ["badge-run", "校验中"],
        completed: ["badge-ok", "已完成"],
        failed: ["badge-fail", "失败"],
      };
      const pair = m[s] || ["bg-secondary", s || "-"];
      return '<span class="stx-badge ' + pair[0] + '">' + pair[1] + '</span>';
    }

    function phaseChips(phases, types) {
      const order = ["precheck", "migrate", "verify"];
      const names = { precheck: "预检查", migrate: "结构+全量", verify: "数据校验" };
      return order.map(function (ph) {
        if ((types || []).indexOf(ph === "migrate" ? (ph === "migrate" && types.indexOf("structure") >= 0 ? "structure" : "full") : ph) < 0
            && !(ph === "migrate" && (types || []).indexOf("full") >= 0)
            && !(ph === "migrate" && (types || []).indexOf("structure") >= 0)
            && !(ph === "verify" && (types || []).indexOf("verify") >= 0)
            && !(ph === "precheck")) return "";
        const p = (phases || {})[ph];
        const ok = p && p.ok;
        const cls = !p ? "bg-secondary" : (ok ? "badge-ok" : "badge-fail");
        return '<span class="stx-badge ' + cls + '" style="margin-right:4px">' + names[ph] + '</span>';
      }).join("");
    }

    window.loadDbMigrations = async function () {
      const rows = await api("GET", "/api/db-migrate");
      let running = false;
      const pg = Pager.slice("dbMigrations", rows);
      $("dbMigrateTable").innerHTML = pg.list.map(function (p, pi) {
        if (["checking", "migrating", "verifying"].indexOf(p.status) >= 0) running = true;
        const link = '<span class="stx-badge stx-badge--info">' + esc(p.src_db_type) + '</span> ' +
          esc(p.src_host + ':' + (p.src_port || '-') + '/' + p.src_db_name) +
          ' <i class="bi bi-arrow-right"></i> ' +
          '<span class="stx-badge stx-badge--success">' + esc(p.tgt_db_type) + '</span> ' +
          esc(p.tgt_host + ':' + (p.tgt_port || '-') + '/' + p.tgt_db_name);
        const types = (p.migrate_types || []).map(function (t) {
          return { structure: "结构", full: "全量", verify: "校验" }[t] || t;
        }).join("+");
        const detail = '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="showDbMigrateDetail(' + p.id + ')">' +
          '<i class="bi bi-card-list"></i> 详情/报告</button> ';
        const rerun = '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="rerunDbMigrate(' + p.id + ')">' +
          '<i class="bi bi-arrow-repeat"></i> 重新执行</button> ';
        const del = '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="deleteDbMigrate(' + p.id + ')">' +
          '<i class="bi bi-trash"></i> 删除</button>';
        return '<tr>' +
          '<td>' + (pg.startNo + pi) + '</td>' +
          '<td>' + esc(p.name) + '</td>' +
          '<td style="max-width:380px">' + link + '</td>' +
          '<td>' + esc(types) + '</td>' +
          '<td>' + statusBadgeDbMigrate(p.status) + '</td>' +
          '<td>' + esc(p.current_phase || '-') + '</td>' +
          '<td class="small text-nowrap">' + (fmtTime(p.created_at) || '-') + '</td>' +
          '<td class="small text-nowrap">' + (fmtTime(p.finished_at) || '-') + '</td>' +
          '<td>' + phaseChips(p.phases_json, p.migrate_types) + '</td>' +
          '<td class="text-end">' + detail + rerun + del + '</td>' +
        '</tr>';
      }).join("") || '<tr><td colspan="10" class="text-muted text-center">暂无迁移计划</td></tr>';
      Pager.attach("dbMigrations", $("dbMigrateTable"), pg.page, pg.pages, pg.total, window.loadDbMigrations);
      if (running) {
        clearTimeout(loadDbMigrations._timer);
        loadDbMigrations._timer = setTimeout(function () {
          if (document.getElementById("dbMigrateTable")) loadDbMigrations();
        }, 3000);
      }
    };

    window.showDbMigrateDetail = async function (id) {
      try {
        const p = await api("GET", "/api/db-migrate/" + id);
        const phases = p.phases_json || {};
        let html = '<div class="mb-2"><span class="stx-badge stx-badge--info">' + esc(p.src_db_type) + '</span> ' +
          esc(p.src_host + ':' + (p.src_port || '-') + '/' + p.src_db_name) +
          ' <i class="bi bi-arrow-right"></i> ' +
          '<span class="stx-badge stx-badge--success">' + esc(p.tgt_db_type) + '</span> ' +
          esc(p.tgt_host + ':' + (p.tgt_port || '-') + '/' + p.tgt_db_name) +
          '　' + statusBadgeDbMigrate(p.status) + '</div>';
        if (p.error_msg) {
          html += '<div class="stx-alert stx-alert--danger py-2 small">' + esc(p.error_msg) + '</div>';
        }
        const names = { precheck: "① 预检查", migrate: "② 结构迁移 + 全量迁移", objects: "②.5 迁移对象（视图/序列/注释/同义词/程序包/类型/例程/触发器）", verify: "③ 数据校验" };
        ["precheck", "migrate", "objects", "verify"].forEach(function (ph) {
          const d = phases[ph];
          if (!d) return;
          html += '<div class="border rounded p-2 mb-2 small">' +
            '<div class="fw-bold mb-1">' + names[ph] + ' ' +
            (d.ok === undefined ? '' : '<span class="stx-badge ' + (d.ok ? 'badge-ok' : 'badge-fail') + '">' + (d.ok ? '通过' : '失败') + '</span>') +
            '</div>';
          if (ph === "precheck") {
            (d.checks || []).forEach(function (c) {
              html += '<div>' + (c.ok ? '✅' : '❌') + ' ' + esc(c.item) + '：' + esc(c.message || '') + '</div>';
            });
            html += '<div>源对象统计：表 ' + (d.source_tables || 0) + ' 张 / 约 ' + (d.source_rows || 0) + ' 行</div>';
          } else if (ph === "migrate") {
            html += '<div>结构迁移：' + esc(d.structure || '-') + '</div>' +
              '<div>读取 ' + (d.total_read || 0) + ' 行 / 写入 ' + (d.total_write || 0) + ' 行，耗时 ' + (d.duration_sec || 0) + 's</div>' +
              (d.excluded_tables && d.excluded_tables.length ? '<div>排除表：' + esc(d.excluded_tables.join(', ')) + '</div>' : '') +
              '<div class="text-muted">' + esc(d.message || '') + '</div>';
          } else if (ph === "objects") {
            if (d.executed === false) {
              html += '<div class="text-muted">' + esc(d.reason || d.error || '未启用') + '</div>';
            } else {
              html += '<div>' + esc(d.summary || '') + '（同族直通=' + (d.same_family ? '是' : '否') + '，耗时 ' + (d.duration_sec || 0) + 's）</div>';
              ["views", "sequences", "comments", "synonyms", "packages", "types"].forEach(function (sec) {
                (d[sec] || []).forEach(function (it) {
                  const st = it.status === "ok" ? '✅' : (it.status === "skipped" ? '⏭' : (it.status === "export" ? '📄' : '❌'));
                  html += '<div>' + st + ' ' + esc(sec.replace(/s$/, '')) + ' ' + esc(it.object) +
                    (it.error ? '：' + esc(it.error.slice(0, 90)) : '') + '</div>';
                });
              });
              if (d.note) html += '<div class="text-muted">' + esc(d.note) + '</div>';
              (d.routines || []).forEach(function (r) {
                const st = r.status === "ok" ? '✅' : '📄';
                html += '<div>' + st + ' 例程 ' + esc(r.object) + '（' + esc(r.kind) + '）</div>';
              });
              (d.routines_export || []).forEach(function (r) {
                html += '<div>📄 导出待人工适配：' + esc(r.object) + '（' + esc(r.kind) + '）</div>';
              });
              (d.objects_export || []).forEach(function (r) {
                html += '<div>📄 导出待人工适配：' + esc(r.object) + '（' + esc(r.kind) + '）</div>';
              });
            }
          } else if (ph === "verify") {
            html += '<div>' + esc(d.message || '') + '（一致 ' + (d.tables_matched || 0) + '/' + (d.tables_total || 0) + ' 张）</div>';
            (d.tables || []).forEach(function (t) {
              html += '<div>' + (t.match ? '✅' : '❌') + ' ' + esc(t.table) + '：源 ' + t.source_rows + ' 行 / 目标 ' + t.target_rows + ' 行</div>';
            });
          } else if (ph === "report") {
            html += '<div>迁移耗时 ' + (d.duration_sec || 0) + 's，完成于 ' + esc(d.generated_at || '') + '</div>';
          }
          html += '</div>';
        });
        if (!Object.keys(phases).length) html += '<div class="text-muted">尚未执行</div>';
        $("dbMigrateDetailBody").innerHTML = html;
        if (dmDetailInst) dmDetailInst.show();
      } catch (e) { toast(e.message, "danger"); }
    };

    window.rerunDbMigrate = async function (id) {
      try {
        await api("POST", "/api/db-migrate/" + id + "/run");
        toast("迁移计划已重新执行", "success");
        await loadDbMigrations();
      } catch (e) { toast(e.message, "danger"); }
    };

    window.deleteDbMigrate = async function (id) {
      const ok = await confirmDialog({ title: "删除迁移计划", message: "确认删除该迁移计划？", confirmText: "删除", danger: true });
      if (!ok) return;
      try {
        await api("DELETE", "/api/db-migrate/" + id);
        toast("已删除", "success");
        await loadDbMigrations();
      } catch (e) { toast(e.message, "danger"); }
    };

    window.openDbMigrateModal = function () {
      $("dm_name").value = "";
      $("dm_src_host").value = ""; $("dm_src_port").value = 3306;
      $("dm_src_username").value = "root"; $("dm_src_password").value = "";
      $("dm_src_db_name").value = "";
      $("dm_tgt_host").value = ""; $("dm_tgt_port").value = 3306;
      $("dm_tgt_username").value = "root"; $("dm_tgt_password").value = "";
      $("dm_tgt_db_name").value = "";
      $("dm_note").value = "";
      ["dm_t_structure", "dm_t_full", "dm_t_verify"].forEach(function (id) { $("#" + id).checked = true; });
      if ($("dm_t_incremental")) $("dm_t_incremental").checked = false;
      if ($("dm_inc_column")) $("dm_inc_column").value = "";
      if ($("dmIncWrap")) $("dmIncWrap").style.display = "none";
      // 保险：类型下拉若仍是空的（首次进入/接口异常后重进）立刻补齐
      dmFillTypeSelects();
      if (dmModalInst) dmModalInst.show();
    };

    window.saveDbMigrate = async function () {
      const payload = {
        name: $("dm_name").value.trim(),
        src_db_type: $("dm_src_db_type").value,
        src_host: $("dm_src_host").value.trim(),
        src_port: Number($("dm_src_port").value) || 0,
        src_username: $("dm_src_username").value.trim(),
        src_password: $("dm_src_password").value,
        src_db_name: $("dm_src_db_name").value.trim(),
        tgt_db_type: $("dm_tgt_db_type").value,
        tgt_host: $("dm_tgt_host").value.trim(),
        tgt_port: Number($("dm_tgt_port").value) || 0,
        tgt_username: $("dm_tgt_username").value.trim(),
        tgt_password: $("dm_tgt_password").value,
        tgt_db_name: $("dm_tgt_db_name").value.trim(),
        migrate_types: [],
        note: $("dm_note").value.trim(),
      };
      if ($("dm_t_structure").checked) payload.migrate_types.push("structure");
      if ($("dm_t_full").checked) payload.migrate_types.push("full");
      if ($("dm_t_verify").checked) payload.migrate_types.push("verify");
      const dmInc = $("dm_t_incremental") && $("dm_t_incremental").checked;
      if (dmInc) payload.migrate_types.push("incremental");
      // 迁移对象（表之外）+ 排除表（对标 KDTS）
      const mo = { views: $("dm_o_views").checked, sequences: $("dm_o_sequences").checked,
        comments: $("dm_o_comments").checked, routines: $("dm_o_routines").checked,
        triggers: $("dm_o_triggers").checked,
        synonyms: $("dm_o_synonyms") ? $("dm_o_synonyms").checked : false,
        packages: $("dm_o_packages") ? $("dm_o_packages").checked : false,
        types: $("dm_o_types") ? $("dm_o_types").checked : false };
      const excl = ($("dm_exclude_tables").value || "").split(",")
        .map((s) => s.trim()).filter(Boolean);
      const dmParallel = parseInt($("dm_parallel").value) || 1;
      let typeMapping = null;
      try {
        if ($("dm_type_mapping") && ($("dm_type_mapping").value || "").trim())
          typeMapping = JSON.parse($("dm_type_mapping").value);
      } catch (e) { toast("类型映射不是合法 JSON", "warning"); return; }
      const sIndexes = $("dm_s_indexes") ? $("dm_s_indexes").checked : true;
      const sConstraints = $("dm_s_constraints") ? $("dm_s_constraints").checked : true;
      const incCol = $("dm_inc_column") ? $("dm_inc_column").value.trim() : "";
      if (Object.values(mo).some(Boolean) || excl.length || typeMapping || dmParallel > 1
          || !sIndexes || !sConstraints || (dmInc && incCol)) {
        payload.extra_options = {};
        if (Object.values(mo).some(Boolean)) payload.extra_options.migrate_objects = mo;
        if (excl.length) payload.extra_options.exclude_tables = excl;
        if (typeMapping) payload.extra_options.type_mapping = typeMapping;
        if (dmParallel > 1) payload.extra_options.parallel_tables = dmParallel;
        if (dmInc && incCol) payload.extra_options.incremental_column = incCol;
        if (!sIndexes || !sConstraints)
          payload.extra_options.migrate_structure =
            { indexes: sIndexes, constraints: sConstraints };
      }
      if (!payload.name) { toast("请填写计划名称", "warning"); return; }
      if (!payload.src_host || !payload.src_db_name) { toast("请填写源端主机与数据库", "warning"); return; }
      if (!payload.tgt_host || !payload.tgt_db_name) { toast("请填写目标端主机与数据库", "warning"); return; }
      try {
        await api("POST", "/api/db-migrate", payload);
        toast("迁移计划已创建并开始执行", "success");
        if (dmModalInst) dmModalInst.close();
        await loadDbMigrations();
      } catch (e) { toast(e.message, "danger"); }
    };

    if ($("dm_t_incremental")) {
      $("dm_t_incremental").addEventListener("change", function () {
        if ($("dmIncWrap")) $("dmIncWrap").style.display = this.checked ? "block" : "none";
      });
    }
    $("newDbMigrateBtn").addEventListener("click", window.openDbMigrateModal);
    $("dbMigrateSaveBtn").addEventListener("click", window.saveDbMigrate);

    await dmFillTypeSelects();
    await loadDbMigrations();
  }

  // ======================= 克隆服务（Phase 2） =======================
  async function initClone() {
    const cloneModalEl = document.getElementById("cloneModal");
    const cloneModalInst = cloneModalEl ? STX.modal(cloneModalEl) : null;
    // 校验结果内存缓存：{cloneId: {ok, message, ts}}，行刷新后仍可回显
    const VERIFY_RESULTS = {};

    function statusBadgeClone(s, title) {
      const m = {
        pending: ["stx-badge--warning", "排队中"],
        approved: ["badge-run", "拉起中"],
        rejected: ["bg-secondary", "已取消"],
        creating: ["badge-run", "拉起中"],
        failed: ["badge-fail", "拉起失败"],
        ready: ["badge-ok", "就绪"],
        expired: ["bg-secondary", "已过期"],
        deleted: ["bg-secondary", "已销毁"],
      };
      const pair = m[s] || ["bg-secondary", s || "-"];
      return '<span class="stx-badge ' + pair[0] + '"' +
        (title ? ' title="' + esc(title) + '"' : '') + '>' + pair[1] + '</span>';
    }

    api("GET", "/api/clone/capabilities").then(function (caps) {
      const el = $("cloneCapabilities");
      if (el) el.innerHTML = (caps.items || []).map(function (c) {
        return '<div class="mb-1"><strong>' + esc(c.name) + '</strong> · ' +
          (c.clone ? '已接入克隆流程' : '待接入') + ' · ' + esc(c.message) + '</div>';
      }).join("");
    }).catch(function (e) {
      const el = $("cloneCapabilities");
      if (el) el.textContent = "能力读取失败：" + e.message;
    });

    // ---- 源备份记录：可搜索下拉 ----
    let CLONE_RECORDS = [];
    let CLONE_CAPABILITIES = [];

    async function loadRecordsInto() {
      const input = $("c_source_search"), list = $("c_source_list"),
        hidden = $("c_source_record_id");
      try {
        const caps = await api("GET", "/api/clone/capabilities");
        CLONE_CAPABILITIES = caps.items || [];
        const capEl = $("cloneCapabilities");
        if (capEl) capEl.innerHTML = CLONE_CAPABILITIES.map(function (c) {
          return '<div class="mb-1"><strong>' + esc(c.name) + '</strong> · ' +
            (c.clone ? '已接入克隆流程' : '待接入') + ' · ' + esc(c.message) + '</div>';
        }).join("");

        const recs = await api("GET", "/api/records");
        CLONE_RECORDS = (recs || []).filter(function (r) {
          return r.status === "success" && CLONE_CAPABILITIES.some(function (c) {
            return c.db_type === r.db_type && c.clone;
          });
        }).map(function (r) {
          return { id: r.id, label: fmtRecordLabel(r), dbt: r.db_type || "", raw: (r.task_name || "") + " " + (r.db_type || "") + " " + r.id };
        });
      } catch (e) { CLONE_RECORDS = []; }
      hidden.value = "";
      input.value = "";
      renderSourceList("");
    }
    function renderSourceList(kw) {
      const list = $("c_source_list");
      kw = (kw || "").trim().toLowerCase();
      const items = CLONE_RECORDS.filter(function (r) {
        return !kw || r.label.toLowerCase().indexOf(kw) >= 0 || r.raw.toLowerCase().indexOf(kw) >= 0;
      }).slice(0, 80);
      list.innerHTML = items.length ? items.map(function (r) {
        return '<button type="button" class="list-group-item list-group-item-action py-1" ' +
          'style="font-size:.86rem" data-id="' + r.id + '" data-label="' + esc(r.label) + '">' +
          esc(r.label) + '</button>';
      }).join("") : '<span class="list-group-item text-muted py-1" style="font-size:.86rem">无匹配记录</span>';
      list.style.display = "block";
    }
    // 选中源记录后按库型显示克隆方式提示（此前弹窗信息杂乱、用户不知道 Oracle 会怎么克隆）
    function updateCloneHint(dbt) {
      const el = $("c_mode_hint");
      if (!el) return;
      const M = {
        oracle: "Oracle：将从备份产物导入为新 schema（clone_N，与源同实例）。",
        dameng: "达梦：将在源实例上创建独立 schema（clone_N）完成克隆。",
        mysql: "MySQL：将流式导入为独立克隆库 clone_N。",
        mariadb: "MariaDB：将流式导入为独立克隆库 clone_N。",
        postgresql: "PostgreSQL：将导入为独立克隆库 clone_N。",
        kingbase: "金仓：将导入为独立克隆库 clone_N。"
      };
      const capability = CLONE_CAPABILITIES.find(function (c) { return c.db_type === dbt; });
      el.textContent = M[dbt] || (capability ? capability.message : "请选择可用的源备份记录。");
    }
    function bindSourceSearch() {
      const input = $("c_source_search"), list = $("c_source_list"),
        hidden = $("c_source_record_id");
      input.addEventListener("input", function () {
        hidden.value = "";
        renderSourceList(input.value);
      });
      input.addEventListener("focus", function () { renderSourceList(input.value); });
      input.addEventListener("blur", function () {
        setTimeout(function () { list.style.display = "none"; }, 180);
      });
      list.addEventListener("mousedown", function (ev) {
        const btn = ev.target.closest("button[data-id]");
        if (!btn) return;
        hidden.value = btn.dataset.id;
        input.value = btn.dataset.label;
        list.style.display = "none";
        const hit = CLONE_RECORDS.find(function (r) { return Number(r.id) === Number(btn.dataset.id); });
        updateCloneHint(hit ? hit.dbt : "");
      });
    }

    // ---- 目标主机候选：从任务实例 host 聚合 ----
    let CLONE_HOSTS = [];
    let CLONE_PREFLIGHT = null;      // 最近一次预检票据（提交时复用以省掉二次预检）

    function syncCloneHostCred() {
      // 选中纳管主机时：密码框禁用并提示"用平台已保存的凭据"，用户不用再填
      const inp = $("c_target_host"), pw = $("c_target_password");
      if (!inp || !pw) return;
      const v = inp.value.trim();
      const hit = (CLONE_HOSTS || []).find(function (h) { return (h.hostname || "") === v; });
      if (hit) {
        pw.value = "";
        pw.disabled = true;
        pw.placeholder = "使用纳管主机「" + (hit.name || hit.hostname) + "」已保存的凭据（无需填写）";
      } else {
        pw.disabled = false;
        pw.placeholder = "可空：沿用源任务密码";
      }
    }
    async function loadHostOptions() {
      const dl = $("c_target_host_options");
      if (!dl) return;
      const hosts = [];
      const add = function (h, label) {
        const v = String(h || "").trim();
        if (!v) return;
        if (hosts.some(function (x) { return x.value === v; })) return;
        hosts.push({ value: v, label: label || v });
      };
      // 纳管主机优先（走 SSH/Agent 通道解析工具，零安装）：这是异机克隆的推荐落点
      CLONE_HOSTS = [];
      try {
        const hs = await api("GET", "/api/hosts");
        (hs || []).forEach(function (h) {
          if (!h.hostname) return;
          CLONE_HOSTS.push(h);
          add(h.hostname, (h.name || h.hostname) + "（纳管主机）");
        });
      } catch (e) { /* 无纳管主机列表也不阻塞 */ }
      // 默认落在第一台纳管主机：不用手打 IP，凭据也用平台里保存的
      if (!document.getElementById("c_target_host").value && CLONE_HOSTS.length) {
        document.getElementById("c_target_host").value = CLONE_HOSTS[0].hostname || "";
      }
      try {
        const tasks = await api("GET", "/api/tasks");
        (tasks || []).forEach(function (t) { add(t.host, t.host); });
      } catch (e) { /* 忽略 */ }
      add("127.0.0.1", "本机 (127.0.0.1)");
      dl.innerHTML = hosts.map(function (h) {
        return '<option value="' + esc(h.value) + '">' + esc(h.label) + '</option>';
      }).join("");
      const th = document.getElementById("c_target_host");
      if (th && !th.__boundCred) {
        th.__boundCred = true;
        th.addEventListener("change", syncCloneHostCred);
        th.addEventListener("blur", syncCloneHostCred);
      }
      syncCloneHostCred();
    }

    // ---- 克隆来源切换：备份记录 / 数据库任务（直连克隆）----
    let CLONE_TASKS = [];
    window.cloneSourceKindChanged = function () {
      const kind = (document.querySelector('input[name="c_source_kind"]:checked') || {}).value || "record";
      const rb = $("c_record_box"), tb = $("c_task_box");
      if (rb) rb.style.display = kind === "record" ? "" : "none";
      if (tb) tb.style.display = kind === "task" ? "" : "none";
      const pf = $("c_preflight");
      if (pf) {
        pf.innerHTML = kind === "task"
          ? "直连克隆：先对源库做一次即时快照（复用备份通道），再拉起克隆库；产物类预检在快照后自动进行。"
          : "提交前可先做只读预检：源产物 / 目标端口 / 磁盘余量 / 凭据 / 安全隔离态（不创建申请、不拉起 VDB）。";
      }
    };

    window.cloneTaskChanged = function () {
      const sel = $("c_source_task");
      const hint = $("c_task_hint");
      if (!sel || !hint) return;
      const t = CLONE_TASKS.find(function (x) { return String(x.id) === String(sel.value); });
      if (!t) {
        hint.textContent = "直连克隆：不要求先有备份，平台先抓一份当前数据快照，再拉起克隆库；过程逐步写入「日志」。";
        return;
      }
      hint.textContent = "源库：" + (t.name || "") + "（" + (t.db_type || "") + " @ " +
        (t.host || "") + ":" + (t.port || "-") + "）——直连克隆会先抓当前数据快照，再拉起克隆库。";
    };

    async function loadCloneTasksInto() {
      const sel = $("c_source_task");
      if (!sel) return;
      try {
        const d = await api("GET", "/api/tasks?limit=500");
        CLONE_TASKS = (Array.isArray(d) ? d : (d.items || d.data || []));
      } catch (e) { CLONE_TASKS = []; }
      // 只列真正可克隆的数据库任务（文件/对象存储等走各自入口）
      const skip = ["file", "vm", "object_storage", "synology", "netdev", "container", "k8s"];
      const opts = CLONE_TASKS.filter(function (t) { return skip.indexOf(t.db_type) < 0; })
        .map(function (t) {
          return '<option value="' + t.id + '">' + t.id + ' · ' + esc(t.name || "") +
            ' [' + esc(t.db_type || "") + ' @ ' + esc(t.host || "") + ':' + esc(t.port || "-") + ']</option>';
        }).join("");
      sel.innerHTML = '<option value="">— 请选择数据库任务 —</option>' + opts;
    }

    // 克隆前容量视图（数据量口径 + 目标端空间需求）
  function cloneEstimateHtml(est) {
    if (!est) return "";
    const items = [
      ["源备份产物占用", est.source_artifact_human || "-"],
      ["源库原始体量（未压缩）", est.source_original_human || "-"],
      ["克隆件逻辑数据量（估算）", est.estimated_data_human || "-"],
      ["目标端预计占用", est.estimated_disk_human || "-"]
    ];
    if (est.target_free_human) items.push(["目标端可用空间", est.target_free_human]);
    return '<div class="mt-2 pt-2 border-top"><div class="small fw-semibold mb-1">' +
      '克隆容量视图（提交前评估）</div><div class="row g-2 small">' +
      items.map(it => '<div class="col-6"><span class="text-muted">' + esc(it[0]) +
        '：</span><b>' + esc(it[1]) + '</b></div>').join("") +
      '</div></div>';
  }

  // ---- 克隆件容量/有效期视图（对标国际先进克隆服务的克隆实例容量视图） ----
  function cloneSizeCell(c) {
    const measured = Number(c.data_size_bytes || 0);
    const src = Number(c.source_size_bytes || 0);
    const orig = Number(c.source_original_size_bytes || 0);
    const tip = [
      '实测口径：克隆完成后对目标库实测的数据量',
      '源备份产物占用（压缩后）：' + (c.source_size_human || '-'),
      '源库原始体量（未压缩）：' + (c.source_original_size_human || '-'),
      c.data_note ? ('实测说明：' + c.data_note) : ''
    ].filter(Boolean).join('\n');
    if (measured > 0) {
      return '<div style="font-weight:600" title="' + esc(tip) + '">' + esc(c.data_size_human || '-') + '</div>' +
        '<div class="text-muted" style="font-size:.72rem">实测 · 源产物 ' + esc(c.source_size_human || '-') + '</div>';
    }
    if (Number(c.data_tables || 0) > 0 || Number(c.data_rows || 0) > 0) {
      // 体积统计为 0（小库/InnoDB 统计未刷新）时，如实给出表/行数，不冒充字节数
      return '<div style="font-weight:600" title="' + esc(tip) + '">' +
        esc(c.data_tables || 0) + ' 表 / ' + esc(c.data_rows || 0) + ' 行</div>' +
        '<div class="text-muted" style="font-size:.72rem">实测 · 体积统计未刷新</div>';
    }
    if (orig > 0) {
      return '<div style="font-weight:600" title="' + esc(tip) + '">' + esc(c.source_original_size_human || '-') + '</div>' +
        '<div class="text-muted" style="font-size:.72rem">估算 · 源库原始体量</div>';
    }
    if (src > 0) {
      return '<div style="font-weight:600" title="' + esc(tip) + '">' + esc(c.source_size_human || '-') + '</div>' +
        '<div class="text-muted" style="font-size:.72rem">源备份产物占用</div>';
    }
    return '<span class="text-muted" title="' + esc(tip) + '">-</span>';
  }

  function ttlBadge(c) {
    const h = c.ttl_hours;
    if (h === null || h === undefined) return '';
    if (h <= 0) return ' <span class="stx-badge stx-badge--neutral" title="已超过自动销毁时间，等待回收">已过期</span>';
    if (h <= 24) return ' <span class="stx-badge stx-badge--warning" title="' + Math.round(h) + ' 小时后自动销毁">剩 ' + Math.round(h) + 'h</span>';
    return ' <span class="stx-badge stx-badge--info" title="' + Math.round(h / 24) + ' 天后自动销毁">剩 ' + Math.round(h / 24) + '天</span>';
  }

  window.openCloneDetail = async function (id) {
    let c = null;
    try {
      const res = await api("GET", "/api/clone/" + id);
      c = res && res.id ? res : (res && res.clone ? res.clone : null);
    } catch (e) { window.BKP.toast("读取克隆详情失败: " + e.message, "danger"); return; }
    if (!c) { window.BKP.toast("未找到克隆请求", "danger"); return; }
    const rows = [
      ['克隆编号', c.id],
      ['状态', c.status + (c.vdb_status ? '（实例 ' + c.vdb_status + '）' : '')],
      ['源备份记录', (c.task_name || '-') + (c.source_record_id ? '（记录 ' + c.source_record_id + '）' : '')],
      ['源库类型', c.source_db_type || '-'],
      ['目标环境 / 用途', (c.target_env || '-') + (c.purpose ? ' / ' + c.purpose : '')],
      ['目标主机', c.target_host || '127.0.0.1'],
      ['VDB 连接', (c.vdb_host || '127.0.0.1') + ':' + (c.vdb_port || '-') + '/' + (c.vdb_dbname || '-')],
      ['数据量（实测）', (c.data_size_human || '-') + (Number(c.data_tables || 0) > 0
        ? ('（' + (c.data_tables || 0) + ' 表 / ' + (c.data_rows || 0) + ' 行）') : '')],
      ['数据量实测时间', c.data_measured_at || '-'],
      ['源备份产物占用', c.source_size_human || '-'],
      ['源库原始体量（未压缩）', c.source_original_size_human || '-'],
      ['有效期至', c.expires_at || '不自动回收'],
      ['申请人 / 审批人', (c.requested_by || '-') + ' / ' + (c.approved_by || '-')],
      ['创建时间', c.created_at || '-'],
      ['完成时间', c.updated_at || '-'],
      ['失败原因 / 备注', (c.note || '-')]
    ];
    const body = rows.map(function (r) {
      // 备注/失败原因可能多行：转义后保留换行，避免全糊成一行
      const val = esc(r[1]).replace(/\n/g, '<br>');
      return '<tr><td class="text-muted" style="width:190px">' + esc(r[0]) + '</td><td>' + val + '</td></tr>';
    }).join('');
    const note = c.data_note ? ('<div class="stx-alert stx-alert--info py-2 mt-2 mb-0" style="font-size:.8rem">' + esc(c.data_note) + '</div>') : '';
    const m = $("cloneDetailModal");
    $("cloneDetailBody").innerHTML = '<table class="stx-table stx-table--compact mb-0">' + body + '</table>' + note;
    $("cloneDetailMeasureBtn").onclick = async function () {
      try {
        const res = await api("POST", "/api/clone/" + id + "/measure", {});
        window.BKP.toast(res.message || "已实测", "dark");
        $("cloneDetailBody").innerHTML = '<div class="text-center py-3"><div class="spinner-border spinner-border-sm"></div> 正在实测…</div>';
        await openCloneDetail(id);
        window.loadClones();
      } catch (e) { window.BKP.toast("实测失败: " + e.message, "danger"); }
    };
    STX.modal(m).show();
  };

  // 克隆时间列：紧凑显示 MM-DD HH:mm，完整时间在 title（列表宽度有限，
  // 2026-11-26 用户反馈"克隆服务时间都没有"→ 补申请时间/完成时间两列）
  window.cloneTimeCell = function (iso, label) {
    if (!iso) return '<span class="text-muted">-</span>';
    var full = window.BKP.fmtTime(iso);
    var short = (full.length >= 16) ? full.slice(5, 16) : full;
    return '<span title="' + esc(label) + '：' + esc(full) + '">' + esc(short) + '</span>';
  };

  window.loadClones = async function () {
      const rows = await api("GET", "/api/clone");
      let provisioning = false;
      const pg = Pager.slice("clones", rows, 15);
      $("cloneTable").innerHTML = pg.list.map(function (c, cii) {
        // VDB 连接信息：就绪时展示可直接使用的连接串
        let vdb = '-';
        if (c.status === 'ready' && c.vdb_dbname) {
          // 整实例克隆：库名是 clone_N，实际库为 clone_N__<原库>（note 里带 scope 标记）
          const _full = String(c.note || '').indexOf('scope=full_instance') >= 0;
          const _tag = _full
            ? ' <span class="stx-badge stx-badge--info" style="font-size:.62em" title="整实例 VDB：按库拆分为 ' +
              esc(c.vdb_dbname) + '__&lt;原库名&gt;，校验可看库数/表数">整实例</span>'
            : '';
          vdb = '<code title="' + esc((c.vdb_username || '') + '@' + (c.vdb_host || '127.0.0.1') + ':' + (c.vdb_port || '-') + '/' + c.vdb_dbname) + '">' +
            esc((c.vdb_host || '127.0.0.1') + ':' + (c.vdb_port || '-') + '/' + c.vdb_dbname) + '</code>' + _tag;
        } else if (c.vdb_instance_id) {
          vdb = "实例 " + c.vdb_instance_id;
        }
        const actions = [];
        // 任何状态都能看执行日志（含 creating 中途、ready 成功链路）
        actions.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openCloneLog(' + c.id + ')" title="查看克隆执行日志（逐步动作，可复制）">' +
          '<i class="bi bi-journal-text"></i> 日志</button>');
        if (c.status === 'failed') {
          // 失败必须能点开看原因与平台日志（现场反馈：只有徽章、无日志可查）
          actions.push('<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="openCloneDiagnose(' + c.id + ')" title="查看失败原因、平台日志与处置建议">' +
            '<i class="bi bi-clipboard-pulse"></i> 失败诊断</button>');
          actions.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="retryClone(' + c.id + ')">' +
            '<i class="bi bi-arrow-clockwise"></i> 重试拉起</button>');
        }
        if (c.status === 'ready') {
          actions.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="verifyClone(' + c.id + ')">' +
            '<i class="bi bi-shield-check"></i> 校验</button>');
          // VDB 快照（快照式备份/恢复）：仅快照引擎支持的库型展示
          if (SNAP_SUPPORT.indexOf(c.source_db_type) >= 0) {
            actions.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openSnapModal(' + c.id + ')" title="VDB 快照：数据级备份，可随时恢复到该时间点">' +
              '<i class="bi bi-camera"></i> 快照</button>');
          }
          if (c.source_record_id) {
            // 2026-11-29：此前只有一个「去恢复」链接，用户找不到"恢复/异机恢复"入口。
            // 现在直接在本页完成：选目标主机（纳管主机或手工填异机）+ 目标库。
            actions.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="restoreCloneToHost(' +
              c.id + ',' + JSON.stringify(c.source_db_type || '') + ',' +
              JSON.stringify(c.target_env || '') + ')" title="把该克隆对应的备份数据恢复到目标主机（支持异机）/目标库">' +
              '<i class="bi bi-box-arrow-in-right"></i> 恢复到异机</button>');
            actions.push('<a class="stx-btn stx-btn--sm stx-btn--outline" href="/restore?record_id=' +
              c.source_record_id + '" title="打开恢复向导（可做表级/时点等高级恢复）">恢复向导</a>');
          }
          actions.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openCloneDetail(' + c.id + ')" title="克隆件详情：数据量口径、来源链路、有效期与空间占用">' +
            '<i class="bi bi-info-circle"></i> 详情</button>');
          // B3 应急接管：emergency 用途的克隆给「接管检查」按钮
          actions.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="takeoverCheck(' + c.id + ')" title="应急接管就绪检查：直连/表数量/行数抽样">' +
            '<i class="bi bi-lightning-charge"></i> 接管检查</button>');
        }
        if (['ready', 'creating', 'failed', 'expired'].indexOf(c.status) >= 0) {
          actions.push('<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="destroyClone(' + c.id + ')">' +
            '<i class="bi bi-trash"></i> 销毁</button>');
        }
        // 失败原因/备注透出到状态徽章 tooltip
        const note = (c.note || '').trim();
        const badge = statusBadgeClone(c.status,
          c.status === 'failed' && note ? note.split('\n').pop() : (note || ''));
        // 校验结果小字（内存缓存回显）
        const vr = VERIFY_RESULTS[c.id];
        const verifyHtml = vr
          ? '<div style="font-size:.72rem" class="' + (vr.ok ? 'text-success' : 'text-danger') + '">' +
            (vr.ok ? '✓ ' : '✗ ') + esc(vr.message) + '</div>'
          : '';
        if (c.status === 'creating') provisioning = true;
        // 终态（ready/failed/expired/deleted）才有完成时间；否则显示进行中
        const TERMINAL = ['ready', 'failed', 'expired', 'deleted'].indexOf(c.status) >= 0;
        const doneCell = TERMINAL
          ? cloneTimeCell(c.updated_at, window.T("完成时间"))
          : '<span class="text-muted" title="' + window.T("尚未完成") + '">' + window.T("进行中") + '</span>';
        return '<tr>' +
          '<td>' + (pg.startNo + cii) + '</td>' +
          '<td>' + (c.source_record_id
            ? (c.task_name ? esc(c.task_name) + ' <span class="text-muted">(记录 ' + c.source_record_id + ')</span>'
                           : String(c.source_record_id))
            : (c.source_task_id
                ? esc(c.source_task_name || ('任务 ' + c.source_task_id)) +
                  ' <span class="stx-badge stx-badge--neutral" style="font-size:.68em" title="直连克隆：对数据库任务即时快照后拉起">直连</span>'
                : '-')) + '</td>' +
          '<td>' + (c.source_db_type ? '<span class="stx-badge stx-badge--info">' + esc(c.source_db_type) + '</span>' : '-') + '</td>' +
          '<td>' + esc(c.target_env || '') + (c.purpose === 'emergency' ? ' <span class="stx-badge stx-badge--danger" title="应急接管">应急</span>' : '') + '</td>' +
          '<td>' + esc(c.target_host || '127.0.0.1') + '</td>' +
          '<td>' + badge + verifyHtml + '</td>' +
          '<td>' + esc(c.requested_by || '-') + '</td>' +
          '<td>' + cloneTimeCell(c.created_at, window.T("申请时间")) + '</td>' +
          '<td>' + doneCell + '</td>' +
          '<td>' + esc(c.expires_at || '-') + ttlBadge(c) + '</td>' +
          '<td>' + vdb + '</td>' +
          '<td>' + cloneSizeCell(c) + '</td>' +
          '<td class="text-end">' + (actions.join(' ') || '-') + '</td>' +
        '</tr>';
      }).join("") || '<tr><td colspan="13" class="text-muted text-center">暂无克隆请求</td></tr>';
      Pager.attach("clones", $("cloneTable"), pg.page, pg.pages, pg.total, window.loadClones);
      // 有克隆正在拉起时每 3 秒自动刷新，直到终态
      if (provisioning) {
        clearTimeout(loadClones._timer);
        loadClones._timer = setTimeout(function () {
          if (document.getElementById("cloneTable")) loadClones();
        }, 3000);
      }
    };

    // 克隆失败诊断弹窗：失败原因 + 平台日志 + 处置建议（一次看全，不用去翻日志页）
    window.openCloneDiagnose = async function (id) {
      let d = {};
      try {
        d = await api("GET", "/api/clone/" + id + "/diagnose");
      } catch (e) {
        window.BKP.toast("读取失败诊断: " + (e.message || e), "danger");
        return;
      }
      const logs = (d.logs || []).map(function (l) {
        const cls = (l.level === "ERROR") ? "text-danger"
          : (l.level === "WARNING" ? "text-warning" : "text-muted");
        return '<div class="' + cls + '" style="font-size:.78rem;white-space:pre-wrap">' +
          esc((l.ts || "").replace("T", " ").slice(5, 19)) + "  [" + esc(l.source || "-") + "] " +
          esc(l.message || "") + "</div>";
      }).join("") || '<div class="text-muted small">暂无该请求的平台日志（可能失败在审批前）</div>';
      const hints = (d.hints || []).map(function (h) {
        return '<div class="mb-1"><i class="bi bi-lightbulb text-warning"></i> ' + esc(h) + "</div>";
      }).join("");
      const html =
        '<div class="stx-modal-head"><h3 class="stx-modal-title">克隆失败诊断 · 请求 ' + esc(String(d.id || id)) + '</h3>' +
        '<button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>' +
        '<div class="stx-modal-body">' +
        '<div class="mb-2"><b>失败原因</b><div class="text-danger" style="white-space:pre-wrap">' +
        esc(d.reason || "-") + "</div></div>" +
        '<div class="mb-2 small text-muted">源记录 ' + esc(String(d.source_record_id || "-")) +
        " · 库型 " + esc(d.source_db_type || "-") + " · 目标 " +
        esc((d.target_host || "") + " " + (d.target_env || "")) + "</div>" +
        '<div class="mb-2"><b>处置建议</b>' + hints + "</div>" +
        '<div class="mb-1"><b>平台日志（最近 60 条）</b></div>' +
        '<div class="border rounded p-2" style="max-height:300px;overflow:auto;background:#fafafa">' +
        logs + "</div>" +
        '<div class="mt-2 small text-muted">完整日志：<a href="/logs" target="_blank">系统日志</a></div>' +
        "</div>" +
        '<footer class="stx-modal-foot"><button type="button" class="stx-btn stx-btn--outline" data-close>关闭</button>' +
        '<button type="button" class="stx-btn" onclick="retryClone(' + id +
        ')"><i class="bi bi-arrow-clockwise"></i> 重试拉起</button></footer>';
      // 弹窗升级为 <dialog> 后 .modal-content 不再存在，统一「先销毁再重建」避免二次打开失效
      const stale = document.getElementById("cloneDiagnoseModal");
      if (stale) stale.remove();
      const m = document.createElement("dialog");
      m.id = "cloneDiagnoseModal";
      m.className = "stx-modal stx-modal--lg";
      m.innerHTML = html;
      document.body.appendChild(m);
      STX.modal(m).show();
    };

    window.verifyClone = async function (id) {
      try {
        const res = await api("POST", "/api/clone/" + id + "/verify");
        VERIFY_RESULTS[id] = { ok: !!res.ok, message: res.message || (res.ok ? "连接正常" : "校验失败"), ts: Date.now() };
        toast((res.ok ? "校验通过：" : "校验失败：") + (res.message || ""), res.ok ? "success" : "danger");
      } catch (e) {
        VERIFY_RESULTS[id] = { ok: false, message: e.message, ts: Date.now() };
        toast(e.message, "danger");
      }
      await loadClones();
    };
    // failed 重试拉起（复用后端幂等的 approve 直通通道）
    window.takeoverCheck = async function (id) {
      try {
        const res = await api("POST", "/api/clone/" + id + "/takeover-check");
        const checks = res.checks || [];
        const rowsHtml = checks.map(function (c) {
          return '<div class="d-flex gap-2 align-items-start mb-1">' +
            (c.pass ? '<span class="text-success fw-bold">✓</span>'
                    : '<span class="text-danger fw-bold">✗</span>') +
            '<span class="small">' + esc(c.message || '') + '</span></div>';
        }).join('') || '<div class="text-muted small">后端未返回检查项</div>';
        const m = document.createElement("dialog");
        m.className = "stx-modal";
        m.innerHTML =
          '<div class="stx-modal-head"><h3 class="stx-modal-title">' +
          '<i class="bi bi-lightning-charge"></i>应急接管检查（克隆 ' + id + '）</h3>' +
          '<button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>' +
          '<div class="stx-modal-body">' +
          '<div class="stx-alert ' + (res.ok ? 'stx-alert--success' : 'stx-alert--warning') +
          ' py-2 small mb-3"><div class="stx-alert-body">' + esc(res.summary || (res.ok ? '具备接管条件' : '尚未具备接管条件')) +
          '</div></div>' + rowsHtml +
          '<div class="stx-hint mt-2">通过 = 克隆库可承载业务「读」流量；写流量切换需应用侧改连接串/域名。</div>' +
          '</div><footer class="stx-modal-foot">' +
          '<button type="button" class="stx-btn stx-btn--sm stx-btn--outline" data-close>关闭</button>' +
          '</footer>';
        document.body.appendChild(m);
        STX.modal(m).show();
        m.addEventListener('stx:closed', function () { m.remove(); });
      } catch (e) { toast(e.message, "danger"); }
      await loadClones();
    };
    window.retryClone = async function (id) {
      try {
        await api("POST", "/api/clone/" + id + "/approve");
        toast("重新拉起中（列表自动刷新）", "success");
        await loadClones();
      } catch (e) { toast(e.message, "danger"); }
    };
    /** 恢复到异机：克隆对应的备份数据 → 目标主机/目标库（后台执行） */
    window.restoreCloneToHost = async function (id, dbType, defaultTag) {
      let hosts = [];
      try { hosts = await api("GET", "/api/hosts") || []; } catch (e) { hosts = []; }
      const defaultDb = ((defaultTag || "clone_" + id) + "_restore").replace(/[^\w\-]/g, "_");
      const hostOpts = ['<option value="">— 手工填写异机（下方）—</option>']
        .concat((hosts || []).map(function (h) {
          return '<option value="' + esc(h.id) + '">' + esc(h.host_key ||
            (h.username + "@" + (h.hostname || h.host))) + "</option>";
        })).join("");
      const m = document.createElement("dialog");
      m.className = "stx-modal stx-modal--lg";
      m.innerHTML =
        '<div class="stx-modal-head"><h3 class="stx-modal-title">' +
        '<i class="bi bi-box-arrow-in-right"></i>恢复到目标主机（克隆 ' + id + '）</h3>' +
        '<button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>' +
        '<div class="stx-modal-body">' +
        '<div class="stx-alert stx-alert--info py-2 small">克隆是隔离副本（用于验证/查询）；本操作把它对应的' +
        '备份数据<b>正式恢复到目标库</b>，可落到其它主机。恢复在后台执行，结果见「恢复记录」。</div>' +
        '<div class="row g-2">' +
        '<div class="col-md-6"><label class="stx-label">纳管主机</label>' +
        '<select class="stx-select" id="crHostId">' + hostOpts + '</select></div>' +
        '<div class="col-md-3"><label class="stx-label">异机地址</label>' +
        '<input class="stx-input" id="crHost" placeholder="192.168.220.171"></div>' +
        '<div class="col-md-3"><label class="stx-label">端口</label>' +
        '<input class="stx-input" id="crPort" type="number" placeholder="默认"></div>' +
        '<div class="col-md-4"><label class="stx-label">目标库 <span class="text-danger">*</span></label>' +
        '<input class="stx-input" id="crDb" value="' + esc(defaultDb) + '"></div>' +
        '<div class="col-md-4"><label class="stx-label">主机用户名</label>' +
        '<input class="stx-input" id="crUser" placeholder="root"></div>' +
        '<div class="col-md-4"><label class="stx-label">主机密码</label>' +
        '<input class="stx-input" id="crPass" type="password" autocomplete="off"></div>' +
        '<div class="col-md-6"><label class="stx-label">覆盖策略</label>' +
        '<select class="stx-select" id="crOverwrite">' +
        '<option value="always">覆盖（always）</option>' +
        '<option value="if_newer">较新才覆盖（if_newer）</option>' +
        '<option value="never">已存在则跳过（never）</option></select></div>' +
        '<div class="col-md-6"><label class="stx-label">仅部分表（可选，逗号分隔）</label>' +
        '<input class="stx-input" id="crTables" placeholder="t1,t2"></div>' +
        '</div>' +
        '<label class="stx-check small mt-3"><input type="checkbox" id="crSameDb">' +
        '目标库留空＝原位覆盖源库（危险，需勾选）</label>' +
        '<div id="crMsg" class="small mt-2"></div>' +
        '</div>' +
        '<footer class="stx-modal-foot">' +
        '<button type="button" class="stx-btn stx-btn--sm stx-btn--outline" data-close>取消</button>' +
        '<button type="button" class="stx-btn stx-btn--sm" id="crSubmit">' +
        '<i class="bi bi-play-fill"></i> 开始恢复</button>' +
        '</footer>';
      document.body.appendChild(m);
      STX.modal(m).show();
      m.addEventListener("stx:closed", function () { m.remove(); });
      const btn = m.querySelector("#crSubmit");
      btn.addEventListener("click", async function () {
        const hostId = m.querySelector("#crHostId").value;
        const body = {
          target_host_id: hostId ? Number(hostId) : null,
          target_host: (m.querySelector("#crHost").value || "").trim() || null,
          target_port: Number(m.querySelector("#crPort").value) || null,
          target_db: (m.querySelector("#crDb").value || "").trim(),
          target_host_user: (m.querySelector("#crUser").value || "").trim() || null,
          target_host_password: m.querySelector("#crPass").value || null,
          overwrite: m.querySelector("#crOverwrite").value,
          tables: (m.querySelector("#crTables").value || "").trim() || null,
          confirm_same_db: !!m.querySelector("#crSameDb").checked
        };
        if (!body.target_host_id && !body.target_host) {
          m.querySelector("#crMsg").innerHTML = '<span class="text-danger">请选择纳管主机，或填写异机地址</span>';
          return;
        }
        if (!body.target_db && !body.confirm_same_db) {
          m.querySelector("#crMsg").innerHTML = '<span class="text-danger">请填写目标库；若确要原位覆盖源库请勾选下方确认</span>';
          return;
        }
        btn.disabled = true;
        try {
          const r = await api("POST", "/api/clone/" + id + "/restore-to-host", body);
          m.querySelector("#crMsg").innerHTML = '<span class="text-success">' +
            esc(r.message || "已提交") + ' <a href="' + esc(r.restore_url || "/restore-records") +
            '">查看恢复记录</a></span>';
          toast(r.message || "已提交恢复", "success");
        } catch (e) {
          m.querySelector("#crMsg").innerHTML = '<span class="text-danger">' + esc(e.message) + '</span>';
        } finally {
          btn.disabled = false;
        }
      });
    };

    window.destroyClone = async function (id) {
      const ok = await confirmDialog({ title: "销毁克隆", message: "确认销毁该克隆实例？VDB 将被释放。", confirmText: "销毁", danger: true });
      if (!ok) return;
      try {
        await api("POST", "/api/clone/" + id + "/destroy");
        toast("已销毁", "success");
        await loadClones();
      } catch (e) { toast(e.message, "danger"); }
    };

    // ---- VDB 快照（快照式备份/恢复：创建 / 恢复回滚 / 再克隆 / 删除）----
    // 与后端 core/vdb_snapshot.py SUPPORTED 保持一致
    const SNAP_SUPPORT = ["mysql", "mariadb", "postgresql", "kingbase"];
    let snapModalInst = null, snapCloneId = 0;
    function _snapHsz(b) {
      b = Number(b) || 0;
      if (b < 1024) return b + " B";
      const u = ["KB", "MB", "GB", "TB"]; let i = -1;
      do { b /= 1024; i++; } while (b >= 1024 && i < u.length - 1);
      return b.toFixed(1) + " " + u[i];
    }
    window.openSnapModal = async function (id) {
      snapCloneId = id;
      $("snapCloneLabel").textContent = "克隆 " + id;
      const _n = $("snapName"); if (_n) _n.value = "";
      if (!snapModalInst) snapModalInst = STX.modal($("snapModal"));
      snapModalInst.show();
      await loadSnapshots(id);
    };
    window.loadSnapshots = async function (id) {
      let rows = [];
      try { rows = await api("GET", "/api/clone/" + id + "/snapshots") || []; }
      catch (e) { toast(e.message, "danger"); }
      $("snapTable").innerHTML = (rows || []).length ? rows.map(function (s, si) {
        const acts = [];
        if (s.status === "ready") {
          acts.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="rollbackVdbSnap(' + id + ',' + s.id + ')" title="恢复：把 VDB 数据回滚到该快照点（需操作验证）"><i class="bi bi-arrow-counterclockwise"></i> 恢复</button>');
          acts.push('<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="recloneVdbSnap(' + id + ',' + s.id + ')" title="从该快照再克隆一个新 VDB"><i class="bi bi-layers"></i> 再克隆</button>');
        }
        acts.push('<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="deleteVdbSnap(' + id + ',' + s.id + ')" title="删除快照点（产物文件保留审计）"><i class="bi bi-trash"></i></button>');
        const kindLabel = s.snap_kind === "native" ? "标准备份产物" : "数据级";
        const kindBadge = s.snap_kind === "native"
          ? '<span class="stx-badge badge-ok">标准备份产物</span>'
          : '<span class="stx-badge stx-badge--neutral">数据级</span>';
        const noteLine = s.note ? '<div class="small text-muted">' + esc(s.note) + '</div>' : '';
        return '<tr>' +
          '<td>' + (si + 1) + '</td>' +
          '<td>' + esc(s.name || '-') + '<div>' + kindBadge + '</div>' + noteLine + '</td>' +
          '<td class="small text-muted">' + esc(s.created_at || '-') + '</td>' +
          '<td class="small">' + (s.table_count == null ? '-' : s.table_count) + ' 表 / ' + (s.row_count == null ? '-' : s.row_count) + ' 行</td>' +
          '<td class="small">' + _snapHsz(s.size_bytes) + '</td>' +
          '<td>' + (s.status === "ready" ? '<span class="stx-badge stx-badge--success">就绪</span>' : '<span class="stx-badge stx-badge--neutral">' + esc(s.status || '-') + '</span>') + '</td>' +
          '<td class="text-end">' + acts.join(' ') + '</td>' +
        '</tr>';
      }).join("") : '<tr><td colspan="7" class="text-muted text-center">暂无快照 —— 点击上方「创建快照」为该 VDB 做一次备份</td></tr>';
    };
    window.purgeCloneSnapFiles = async function (cloneId) {
      const ok = await confirmDialog({ title: "清理快照产物", message: "将物理删除该克隆下已删除/已过期快照遗留的产物文件（元数据保留）。确认？", confirmText: "清理", danger: true });
      if (!ok) return;
      try {
        const r = await api("POST", "/api/clone/" + cloneId + "/snapshots/purge", {});
        toast("已清理 " + (r.count || 0) + " 个产物文件", "success");
        await loadSnapshots(cloneId);
      } catch (e) { toast(e.message, "danger"); }
    };
    window.rollbackVdbSnap = async function (cloneId, snapId) {
      const ok = await confirmDialog({ title: "恢复 VDB 快照", message: "确认把该 VDB 数据恢复到快照 " + snapId + "？快照之后的变更将被清除（可先创建当前状态的新快照）。", confirmText: "恢复", danger: true });
      if (!ok) return;
      try {
        const r = await verifyGate((code) =>
          api("POST", "/api/clone/" + cloneId + "/snapshots/" + snapId + "/rollback",
              code ? { verify_code: code } : {}));
        toast("已恢复到快照：" + (r.message || "完成"), "success");
      } catch (e) { toast(e.message, "danger"); }
      await loadSnapshots(cloneId);
    };
    window.recloneVdbSnap = async function (cloneId, snapId) {
      try {
        await api("POST", "/api/clone/" + cloneId + "/snapshots/" + snapId + "/reclone", {});
        toast("已从快照发起新克隆（列表自动刷新）", "success");
        await loadClones();
      } catch (e) { toast(e.message, "danger"); }
    };
    window.deleteVdbSnap = async function (cloneId, snapId) {
      const ok = await confirmDialog({ title: "删除快照", message: "确认删除快照 " + snapId + "？该快照点将不可再用于恢复（产物文件保留审计）。", confirmText: "删除", danger: true });
      if (!ok) return;
      try {
        await api("DELETE", "/api/clone/" + cloneId + "/snapshots/" + snapId);
        toast("已删除", "success");
      } catch (e) { toast(e.message, "danger"); }
      await loadSnapshots(cloneId);
    };

    window.openCloneModal = async function (prefillId) {
      await Promise.all([loadRecordsInto(), loadHostOptions(), loadCloneTasksInto()]);
      $("c_target_env").value = "clone";
      // 不再默认 127.0.0.1：平台本机没有对应实例时克隆必然失败（现场截图即此因），
      // 必须让用户明确选择目标主机（纳管主机或对方机器 IP）。
      $("c_target_host").value = "";
      $("c_target_password").value = "";
      CLONE_PREFLIGHT = null;
      $("c_requested_by").value = "";
      $("c_note").value = "";
      const _rb = $("c_sk_record");
      if (_rb) _rb.checked = true;
      cloneSourceKindChanged();
      updateCloneHint("");
      // 深链预填：/clone?record=N（备份记录页「克隆」入口直达）
      if (prefillId) {
        const hit = CLONE_RECORDS.find(function (r) { return Number(r.id) === Number(prefillId); });
        if (hit) {
          $("c_source_record_id").value = hit.id;
          $("c_source_search").value = hit.label;
          updateCloneHint(hit.dbt);
        } else {
          toast("备份记录 " + prefillId + " 不存在或不可克隆", "warning");
        }
      }
      const _pf = $("c_preflight");
      if (_pf) _pf.innerHTML = "提交前可先做只读预检：源产物 / 目标端口 / 磁盘余量 / 凭据 / 安全隔离态（不创建申请、不拉起 VDB）。";
      if (cloneModalInst) cloneModalInst.show();
    };
    window.saveClone = async function () {
      const kind = (document.querySelector('input[name="c_source_kind"]:checked') || {}).value || "record";
      const payload = {
        target_env: $("c_target_env").value.trim(),
        target_host: $("c_target_host").value.trim(),
        target_password: $("c_target_password").value,
        requested_by: $("c_requested_by").value.trim(),
        note: $("c_note").value,
        purpose: $("c_purpose") ? $("c_purpose").value : "test",
      };
      if (kind === "task") {
        // 直连克隆：源=数据库任务（不要求先有备份）
        const tid = Number($("c_source_task").value);
        if (!tid) { toast("请选择源数据库任务", "warning"); return; }
        payload.task_id = tid;
      } else {
        const rid = Number($("c_source_record_id").value);
        if (!rid) { toast("请选择源备份记录", "warning"); return; }
        payload.source_record_id = rid;
      }
      // 整实例备份：可按库白名单克隆（留空=归档内全部库）
      const _dbs = ($("c_databases") ? $("c_databases").value : "").split(/[,，\s]+/)
        .map(s => s.trim()).filter(Boolean);
      if (_dbs.length) payload.databases = _dbs;
      if (!payload.target_env) { toast("请填写目标环境", "warning"); return; }
      if (!payload.target_host) {
        toast("请填写目标主机（克隆库拉起位置）；本机请填 127.0.0.1，"
          + "并确保本机有对应实例", "warning");
        return;
      }
      // 命中纳管主机 → 带上主机 id：后端直接用平台保存的主机名与密码
      const _hitHost = (CLONE_HOSTS || []).find(function (h) {
        return (h.hostname || "") === payload.target_host;
      });
      if (_hitHost) { payload.target_host_id = _hitHost.id; payload.target_password = ""; }
      // 刚做过预检 → 带票据跳过复检（最多 10 分钟内有效）
      if (CLONE_PREFLIGHT && CLONE_PREFLIGHT.token
          && (!payload.source_record_id || Number(CLONE_PREFLIGHT.rid) === Number(payload.source_record_id))) {
        payload.preflight_token = CLONE_PREFLIGHT.token;
      }
      const _btn = $("cloneSaveBtn");
      const _oldTxt = _btn ? _btn.innerHTML : "";
      if (_btn) { _btn.disabled = true; _btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>提交中…'; }
      try {
        await api("POST", "/api/clone", payload);
        toast("克隆已提交，正在后台拉起；点列表「日志」可看逐步执行过程", "success");
        if (cloneModalInst) cloneModalInst.close();
        await loadClones();
      } catch (e) { toast(e.message, "danger"); }
      finally {
        if (_btn) { _btn.disabled = false; _btn.innerHTML = _oldTxt; }
      }
    };

    // ---- 克隆执行日志（落盘持久化，任何状态可查）----
    window.openCloneLog = async function (id) {
      if (!id) return;
      window.__cloneLogId = id;
      const txt = $("cloneLogText");
      const meta = $("cloneLogMeta");
      const pathEl = $("cloneLogPath");
      if (txt) txt.textContent = "加载中…";
      if (meta) meta.textContent = "";
      const el = $("cloneLogModal");
      if (el) STX.modal(el).show();
      try {
        const d = await api("GET", "/api/clone/" + id + "/log");
        if (meta) {
          meta.textContent = "· 请求 " + id + " · " + (d.status || "-") +
            " · 目标 " + (d.target_host || "-") + " · 来源 " +
            (d.source === "file" ? "执行日志文件" : "请求备注（无日志文件）");
        }
        if (pathEl) pathEl.textContent = d.log_path ? ("日志文件：" + d.log_path) : "";
        if (txt) {
          const lines = d.lines || [];
          txt.textContent = lines.length ? lines.join("\n")
            : "（暂无日志：该请求可能在日志功能上线前创建，可看「失败诊断」）";
          txt.scrollTop = txt.scrollHeight;
        }
      } catch (e) {
        if (txt) txt.textContent = "读取日志失败：" + e.message;
      }
    };

    window.copyCloneLog = function () {
      const txt = $("cloneLogText");
      if (!txt) return;
      if (window.copyText) { window.copyText(txt.textContent); return; }
      try { navigator.clipboard.writeText(txt.textContent); toast("已复制"); }
      catch (e) { toast("复制失败，请手动选择文本", "warning"); }
    };

    window.preflightClone = async function () {
      const box = $("c_preflight");
      const kind = (document.querySelector('input[name="c_source_kind"]:checked') || {}).value || "record";
      if (kind === "task") {
        if (box) {
          box.innerHTML = '<span class="text-muted">直连克隆：当前还没有产物，平台会在提交后先抓即时快照，'
            + '再按目标通道做校验（过程见「日志」）。</span>';
        }
        return;
      }
      const rid = Number($("c_source_record_id").value);
      if (!rid) { toast("请先选择源备份记录", "warning"); return; }
      box.innerHTML = '<span class="text-primary">正在做只读预检…</span>';
      const payload = {
        source_record_id: rid,
        target_host: $("c_target_host").value.trim() || "127.0.0.1",
        target_password: $("c_target_password").value,
        note: $("c_note").value,
      };
      try {
        const r = await api("POST", "/api/clone/preflight", payload);
        // 票据：提交克隆时带上，后端跳过一次重复预检（否则点「立即克隆」要干等）
        CLONE_PREFLIGHT = { token: r.preflight_token || "", rid: rid };
        const LV = { pass: "success", warn: "warning", fail: "danger" };
        box.innerHTML = '<div class="mb-2"><b>预检结论：</b>' +
          (r.ok ? '<span class="stx-badge stx-badge--success">通过，可提交克隆</span>'
                : '<span class="stx-badge stx-badge--danger">未通过，请先处理下列失败项</span>') +
          '</div><ul class="list-unstyled mb-0 small">' +
          (r.checks || []).map(c => `<li class="mb-1"><span class="stx-badge bg-${LV[c.level] ||"secondary"}">${esc(c.level)}</span> <b>${esc(c.item)}</b>：${esc(c.message)}</li>`).join("") +
          '</ul>' + ((r.warnings || []).length
            ? `<div class="stx-alert stx-alert--warning small mt-2 mb-0">提示：${(r.warnings || []).map(esc).join("<br>")}</div>` : "") +
          cloneEstimateHtml(r.estimate);
      } catch (e) {
        box.innerHTML = '<span class="text-danger">预检失败：' + esc(e.message) + "</span>";
      }
    };

    bindSourceSearch();
    $("newCloneBtn").addEventListener("click", function () { window.openCloneModal(); });
    $("cloneSaveBtn").addEventListener("click", window.saveClone);
    $("snapCreateBtn").addEventListener("click", async function () {
      if (!snapCloneId) return;
      const kind = $("snapKind") ? $("snapKind").value : "auto";
      try {
        const r = await api("POST", "/api/clone/" + snapCloneId + "/snapshots",
                  { name: ($("snapName") ? $("snapName").value : "").trim(),
                    kind: kind });
        const s = r.snapshot || {};
        toast("快照已创建（" +
          (s.snap_kind === "native" ? "标准备份产物" : "数据级快照") + "）",
          "success");
        await loadSnapshots(snapCloneId);
      } catch (e) { toast(e.message, "danger", 7000); }
    });

    const _snapPurgeBtn = $("snapPurgeBtn");
    if (_snapPurgeBtn) {
      _snapPurgeBtn.addEventListener("click", function () {
        if (snapCloneId) window.purgeCloneSnapFiles(snapCloneId);
      });
    }

    // 深链：/clone?record=N —— 备份记录页「克隆」入口直达并预填弹窗
    const _qRec = Number(new URLSearchParams(location.search).get("record") || 0);
    if (_qRec > 0) await window.openCloneModal(_qRec);

    await loadClones();
    // 2026-11-27 合并：克隆库（VDB）列表并入本页，原「克隆库」菜单已移除
    await initVdb();
  }

  // ======================= 容灾链路 HA（Phase 3 / T10） =======================
  let linkModalInst = null;
  let drAutoModalInst = null, drWizardModalInst = null;   // P1-1 自动策略/切换向导
  let drFailCfgModalInst = null;                          // P1-1 切换引擎配置
  // 数据源缓存：{kind, id, name, status, primary_site, dr_site, db_type, rt_mode, rpo_sec}
  let LINK_SOURCES = [];
  let LINK_SELECTED_SRC = null;

  /**
   * 拉取可用数据源。
   * 优先走后端 T09 的 GET /api/disaster-links/sources；该端点未就绪（404/500）时
   * 退化为前端聚合 /api/sync/tasks + /api/rt/tasks，保证 UI 在后端上线前可联调。
   */
  async function loadLinkSources() {
    try {
      const res = await api("GET", "/api/disaster-links/sources");
      const items = (res && res.items) || [];
      LINK_SOURCES = items;
      return items;
    } catch (e) { /* 后端未就绪，走前端降级聚合 */ }

    const items = [];
    try {
      const syncs = await api("GET", "/api/sync/tasks");
      (Array.isArray(syncs) ? syncs : []).forEach(function (s) {
        if (s.enabled !== undefined && !Number(s.enabled)) return;
        items.push({
          kind: "sync_task",
          id: Number(s.id),
          name: s.name || ("同步任务 " + s.id),
          status: s.last_status || s.status || "never",
          primary_site: (s.src_host || "") + (s.src_port ? ":" + s.src_port : ""),
          dr_site: (s.tgt_host || "") + (s.tgt_port ? ":" + s.tgt_port : ""),
          db_type: s.src_db_type || s.db_type || "",
        });
      });
    } catch (e) { /* 同步任务不可用则跳过该类源 */ }
    try {
      const rt = await api("GET", "/api/rt/tasks");
      ((rt && rt.items) || []).forEach(function (t) {
        const h = t.health || {};
        items.push({
          kind: "rt_task",
          id: Number(t.id),
          name: t.name || ("实时任务 " + t.id),
          status: h.health || "unknown",
          primary_site: "",
          dr_site: "",
          db_type: t.db_type || "",
          rt_mode: t.rt_mode || "",
          rpo_sec: h.rpo_actual_sec,
        });
      });
    } catch (e) { /* 实时任务不可用则跳过该类源 */ }
    LINK_SOURCES = items;
    return items;
  }

  /** 源任务状态徽章：failed 标红但仍可选（设计裁决⑥）。 */
  function linkSrcStatusBadge(status) {
    const s = String(status || "").toLowerCase();
    if (s === "failed" || s === "red") return '<span class="stx-badge badge-fail">' + esc(status) + '</span>';
    if (s === "running" || s === "success" || s === "green") return '<span class="stx-badge badge-ok">' + esc(status) + '</span>';
    if (s === "yellow" || s === "warn") return '<span class="stx-badge badge-sim">' + esc(status) + '</span>';
    return '<span class="stx-badge stx-badge--neutral">' + esc(status || "-") + '</span>';
  }

  /** 根据源生成默认路由策略（单条，端点取源目标地址）。 */
  function linkDefaultRoutePolicy(src) {
    const endpoint = src.dr_site || src.primary_site || "";
    if (!endpoint) return [];
    return [{ provider: "默认专线", endpoint: endpoint, priority: 1, enabled: true }];
  }

  /** 渲染第一步的数据源单选列表；按 sync_task / rt_task 分组。 */
  function renderLinkSourceList() {
    const wrap = $("linkSourceList");
    const noSrc = $("linkNoSource");
    const nextBtn = $("linkNextBtn");
    const saveBtn = $("saveLinkBtn");
    const manual = $("l_manual_mode").checked;

    if (!LINK_SOURCES.length) {
      wrap.innerHTML = "";
      noSrc.classList.remove("d-none");
      // 无源且未勾选手工模式 → 禁用下一步与保存（PRD：不允许无源建链路）
      nextBtn.disabled = !manual;
      saveBtn.disabled = !manual;
      return;
    }
    noSrc.classList.add("d-none");
    nextBtn.disabled = false;
    saveBtn.disabled = false;

    const groups = [
      { kind: "sync_task", label: "数据同步任务", icon: "bi-arrow-left-right" },
      { kind: "rt_task", label: "实时保护任务", icon: "bi-broadcast" },
    ];
    let html = "";
    groups.forEach(function (g) {
      const list = LINK_SOURCES.filter(function (s) { return s.kind === g.kind; });
      if (!list.length) return;
      html += '<div class="src-group-title"><i class="bi ' + g.icon + ' me-1"></i>' +
        esc(g.label) + '（' + list.length + '）</div>';
      html += list.map(function (s) {
        const key = s.kind + ":" + s.id;
        const sel = (LINK_SELECTED_SRC && (LINK_SELECTED_SRC.kind + ":" + LINK_SELECTED_SRC.id) === key)
          ? " selected" : "";
        const rpo = (s.rpo_sec === null || s.rpo_sec === undefined) ? "" : (" · RPO " + rtDur(s.rpo_sec));
        const sites = (s.primary_site || s.dr_site)
          ? '<code>' + esc(s.primary_site || "—") + '</code> <i class="bi bi-arrow-right"></i> <code>' +
            esc(s.dr_site || "（需手工填写）") + '</code>'
          : '<span class="text-muted">该源未提供备站点地址，需在第二步手工填写</span>';
        return '<label class="src-option' + sel + '" data-src-key="' + esc(key) + '" ' +
          'onclick="pickLinkSource(\'' + esc(s.kind) + '\', ' + Number(s.id) + ')">' +
          '<div class="d-flex align-items-center gap-2">' +
            '<input class="stx-checkbox mt-0" type="radio" name="l_src_radio" ' +
              (sel ? "checked" : "") + ' value="' + esc(key) + '">' +
            '<span class="src-name">' + esc(s.name) + '</span>' +
            linkSrcStatusBadge(s.status) +
            '<span class="ms-auto text-muted" style="font-size:var(--font-size-xs)">' +
              esc(s.db_type || "-") + (s.rt_mode ? " · " + esc(s.rt_mode) : "") + esc(rpo) +
            '</span>' +
          '</div>' +
          '<div class="src-meta">' + sites + '</div>' +
        '</label>';
      }).join("");
    });
    wrap.innerHTML = html;
  }

  /** 选中数据源 → 记录引用 + 快照回填主/备站点与路由策略（设计裁决②：引用+快照双轨）。 */
  window.pickLinkSource = function (kind, id) {
    const src = LINK_SOURCES.filter(function (s) {
      return s.kind === kind && Number(s.id) === Number(id);
    })[0];
    if (!src) return;
    LINK_SELECTED_SRC = src;
    $("l_source_kind").value = kind;
    $("l_source_id").value = String(id);
    $("l_manual_mode").checked = false;

    // 快照回填（用户仍可在第二步手工改）
    if (!$("l_name").value.trim()) $("l_name").value = src.name + " 容灾链路";
    $("l_primary_site").value = src.primary_site || "";
    $("l_dr_site").value = src.dr_site || "";
    const rp = linkDefaultRoutePolicy(src);
    $("l_route_policy").value = rp.length ? JSON.stringify(rp, null, 2) : "";
    renderLinkSourceList();
  };

  /** 第二步顶部的源摘要条。 */
  function renderLinkSrcSummary() {
    const box = $("linkSrcSummary");
    const kind = $("l_source_kind").value;
    if (!LINK_SELECTED_SRC || kind === "manual") {
      box.innerHTML = '<div class="stx-alert py-2 mb-0" style="font-size:var(--font-size-xs)">' +
        '<i class="bi bi-pencil-square"></i> 手工模式：本链路不关联任何数据源，所有字段需手工填写。</div>';
      return;
    }
    const s = LINK_SELECTED_SRC;
    const kindLabel = s.kind === "sync_task" ? "数据同步任务" : "实时保护任务";
    box.innerHTML = '<div class="stx-alert stx-alert--info py-2 mb-0" style="font-size:var(--font-size-xs)">' +
      '<i class="bi bi-link-45deg"></i> 数据源：<strong>' + esc(s.name) + '</strong>' +
      '（' + esc(kindLabel) + ' ' + s.id + '）' + linkSrcStatusBadge(s.status) +
      '<button type="button" class="stx-btn stx-btn--link stx-btn--sm p-0 ms-2" onclick="pickLinkSource(\'' +
        esc(s.kind) + '\', ' + Number(s.id) + ')">↻ 重新回填站点与路由</button>' +
      '</div>';
  }

  /** 步骤切换。step=1 选源；step=2 参数确认。 */
  window.linkGotoStep = function (step) {
    const s1 = $("linkStep1"), s2 = $("linkStep2");
    const chip1 = $("linkStepChip1"), chip2 = $("linkStepChip2");
    const prevBtn = $("linkPrevBtn"), nextBtn = $("linkNextBtn"), saveBtn = $("saveLinkBtn");
    const errEl = $("linkFormError");
    errEl.classList.add("d-none");

    if (step === 2) {
      const manual = $("l_manual_mode").checked;
      if (!manual && !LINK_SELECTED_SRC) {
        errEl.textContent = "请先选择一个数据源，或勾选「手工模式」";
        errEl.classList.remove("d-none");
        return;
      }
      if (manual) { $("l_source_kind").value = "manual"; $("l_source_id").value = ""; LINK_SELECTED_SRC = null; }
      renderLinkSrcSummary();
      s1.classList.add("d-none"); s2.classList.remove("d-none");
      chip1.className = "link-step-chip done"; chip2.className = "link-step-chip active";
      prevBtn.classList.remove("d-none"); nextBtn.classList.add("d-none"); saveBtn.classList.remove("d-none");
    } else {
      s1.classList.remove("d-none"); s2.classList.add("d-none");
      chip1.className = "link-step-chip active"; chip2.className = "link-step-chip";
      prevBtn.classList.add("d-none"); nextBtn.classList.remove("d-none"); saveBtn.classList.add("d-none");
    }
  };

  function linkStatusBadge(status) {
    const m = {
      active: ["badge-ok", "active 主用"],
      standby: ["bg-secondary", "standby 待命"],
      filling: ["badge-run", "filling 补传中"],
      broken: ["badge-fail", "broken 中断"],
    };
    const pair = m[status] || ["bg-secondary", status || "-"];
    return '<span class="stx-badge ' + pair[0] + '">' + pair[1] + '</span>';
  }

  /**
   * 链路卡片的数据源行。
   * source_kind/source_id 为后端 T09 新增字段；缺失（老库 / 后端未就绪）时整块不渲染。
   * 快照(primary_site/dr_site)与源当前地址不一致时给出「源已变更 ↻重新回填」提示。
   */
  function linkSourceLine(l) {
    const kind = l.source_kind || "manual";
    if (kind === "manual" || !l.source_id) return "";
    const icon = kind === "sync_task" ? "bi-hdd-network" : "bi-broadcast";
    const kindLabel = kind === "sync_task" ? "同步任务" : "实时任务";
    // 优先用后端联查下发的 source_name / source_last_status，缺失时回落本地源缓存
    const cached = LINK_SOURCES.filter(function (s) {
      return s.kind === kind && Number(s.id) === Number(l.source_id);
    })[0] || null;
    const name = l.source_name || (cached && cached.name) || "数据源已删除";
    const st = l.source_last_status || (cached && cached.status) || "";

    let html = '<div class="link-src-line"><i class="bi ' + icon + ' me-1"></i>' +
      '数据源：' + esc(name) + ' <span class="text-muted">(' + esc(kindLabel) + ')</span> ' +
      (st ? linkSrcStatusBadge(st) : "") + '</div>';

    // 差异检测：源当前地址 ≠ 建链路时的快照
    if (cached) {
      const drift = (cached.primary_site && cached.primary_site !== (l.primary_site || "")) ||
        (cached.dr_site && cached.dr_site !== (l.dr_site || ""));
      if (drift) {
        html += '<div class="link-src-stale"><i class="bi bi-exclamation-triangle"></i>源已变更' +
          '<button type="button" onclick="rebindLinkSource(' + Number(l.id) + ')">↻ 重新回填</button></div>';
      }
    }
    return html;
  }

  /** 「源已变更」→ 打开编辑弹窗并直接用源当前地址重新回填第二步。 */
  window.rebindLinkSource = async function (id) {
    await window.editLink(id);
    const kind = $("l_source_kind").value;
    const sid = Number($("l_source_id").value || 0);
    if (kind && kind !== "manual" && sid) {
      window.pickLinkSource(kind, sid);
      window.linkGotoStep(2);
      toast("已按数据源当前地址重新回填，确认后点击保存", "success");
    }
  };

  // ---- P1-1：自动切换策略 + 可视化切换向导 ----
  let DR_MONITOR_STATE = {};
  let DR_LINKS = [];            // 链路列表缓存（拓扑/详情弹窗使用）
  let drTopoModalInst = null;   // 拓扑与详情弹窗
  let drTopoTimer = null;       // 实时探测定时器
  let DR_TOPO_LINK_ID = null;   // 当前弹窗展示的链路

  /** 卡片上的自动策略状态徽章：开启且告警中→红色；开启正常→绿色；未开→无。 */
  function drAutoBadge(l, states) {
    const st = states[String(l.id)];
    if (!st) return '';
    if (st.alerted) return ' <span class="stx-badge stx-badge--danger" title="主库连续探测失败，已告警待人工确认"><i class="bi bi-exclamation-triangle"></i> 告警中</span>';
    if (st.auto_running) return ' <span class="stx-badge badge-run" title="正在自动执行容灾切换">自动切换中</span>';
    if (st.auto_failover_error) return ' <span class="stx-badge badge-fail" title="自动切换失败: ' + esc(st.auto_failover_error) + '">自动失败</span>';
    return ' <span class="stx-badge badge-ok" title="自动探测开启 · ' + esc(st.last_check_at || '') + '"><i class="bi bi-activity"></i> 自动</span>';
  }

  // 切换引擎配置：主备连接 / 复制账号 / DNS（密码加密存储，回显掩码）
  window.openFailCfg = async function (id) {
    $("dfc_link_id").value = id;
    try {
      const d = await api("GET", `/api/disaster-links/${id}/failover-config`);
      const p = d.primary_conn || {}, s = d.standby_conn || {};
      $("dfc_p_host").value = p.host || "";
      $("dfc_p_port").value = p.port || 3306;
      $("dfc_p_user").value = p.user || "";
      $("dfc_p_password").value = "";
      $("dfc_p_password").placeholder = p.has_password ? "已保存（留空保留）" : "密码";
      $("dfc_s_host").value = s.host || "";
      $("dfc_s_port").value = s.port || 3306;
      $("dfc_s_user").value = s.user || "";
      $("dfc_s_password").value = "";
      $("dfc_s_password").placeholder = s.has_password ? "已保存（留空保留）" : "密码";
      $("dfc_repl_user").value = d.replication_user || "";
      $("dfc_dns_domain").value = (d.dns || {}).domain || "";
      $("dfc_dns_provider").value = (d.dns || {}).provider || "";
      $("dfc_slo").value = d.slo_rto_sec || "";
    } catch (e) { toast("读取配置失败: " + e.message, "danger"); return; }
    if (drFailCfgModalInst) drFailCfgModalInst.show();
  };

  window.saveFailCfg = async function () {
    const id = Number($("dfc_link_id").value);
    const body = {
      primary_conn: {
        host: $("dfc_p_host").value.trim(), port: Number($("dfc_p_port").value) || 3306,
        user: $("dfc_p_user").value.trim(), password: $("dfc_p_password").value,
      },
      standby_conn: {
        host: $("dfc_s_host").value.trim(), port: Number($("dfc_s_port").value) || 3306,
        user: $("dfc_s_user").value.trim(), password: $("dfc_s_password").value,
      },
      replication_user: $("dfc_repl_user").value.trim(),
      dns: { domain: $("dfc_dns_domain").value.trim(), provider: $("dfc_dns_provider").value },
    };
    const slo = Number($("dfc_slo").value);
    if (slo > 0) body.slo_rto_sec = slo;
    if (!body.primary_conn.host) { toast("主库地址必填", "warning"); return; }
    try {
      await api("PUT", `/api/disaster-links/${id}/failover-config`, body);
      toast("切换引擎配置已保存", "success");
      if (drFailCfgModalInst) drFailCfgModalInst.close();
      await loadLinks();
    } catch (e) { toast("保存失败: " + e.message, "danger"); }
  };

  window.openDrAuto = async function (id) {
    $("dra_link_id").value = id;
    try {
      const d = await api("GET", `/api/disaster-links/${id}/auto-policy`);
      const p = d.policy || {};
      $("dra_enabled").checked = !!p.enabled;
      $("dra_interval").value = p.check_interval_sec || 30;
      $("dra_threshold").value = p.consecutive_failures || 3;
      $("dra_mode").value = p.require_manual_confirm ? "alert" : "auto";
      $("dra_no_cfg").classList.toggle("d-none", !!d.has_failover_config);
    } catch (e) { toast("读取策略失败: " + e.message, "danger"); return; }
    if (drAutoModalInst) drAutoModalInst.show();
  };

  window.saveDrAuto = async function () {
    const id = Number($("dra_link_id").value);
    const body = {
      enabled: !!$("dra_enabled").checked,
      check_interval_sec: Number($("dra_interval").value) || 30,
      consecutive_failures: Number($("dra_threshold").value) || 3,
      require_manual_confirm: $("dra_mode").value === "alert",
    };
    try {
      await api("PUT", `/api/disaster-links/${id}/auto-policy`, body);
      toast("自动切换策略已保存", "success");
      if (drAutoModalInst) drAutoModalInst.close();
      await loadLinks();
    } catch (e) { toast("保存失败: " + e.message, "danger"); }
  };

  // 切换向导：step1 预检快照 → step2 确认（主库可达提示 force）→ step3 执行报告
  let DRW_SNAPSHOT = null;
  window.openFailoverWizard = async function (id) {
    $("drw_link_id").value = id;
    DRW_SNAPSHOT = null;
    drwGoto(1);
    $("drwStep1").innerHTML = '<div class="text-muted small">正在探测主库/备库/DNS…</div>';
    $("drwGoBtn").classList.add("d-none");
    $("drwRecheckBtn").classList.add("d-none");
    if (drWizardModalInst) drWizardModalInst.show();
    await drwPrecheck();
  };

  function drwGoto(step) {
    ["drwStep1", "drwStep2", "drwStep3"].forEach((sid, i) => {
      const el = $(sid);
      if (el) el.classList.toggle("d-none", (i + 1) !== step);
    });
    [1, 2, 3].forEach((n) => {
      const chip = $("drwChip" + n);
      if (chip) chip.className = "link-step-chip" + (n === step ? " active" : (n < step ? " done" : ""));
    });
  }

  window.drwPrecheck = async function () {
    const id = $("drw_link_id").value;
    drwGoto(1);
    try {
      const d = await api("GET", `/api/disaster-links/${id}/health`);
      DRW_SNAPSHOT = d.snapshot || {};
    } catch (e) {
      $("drwStep1").innerHTML = '<div class="stx-alert stx-alert--danger small">预检失败: ' + esc(e.message) + '</div>';
      return;
    }
    const s = DRW_SNAPSHOT;
    const p = s.primary || {};
    const sb = s.standby || {};
    const dns = s.dns || {};
    const row = (name, ok, text) =>
      '<tr><td>' + name + '</td><td>' +
      (ok === null ? '<span class="stx-badge stx-badge--neutral">未知</span>' :
        (ok ? '<span class="stx-badge badge-ok">正常</span>' : '<span class="stx-badge badge-fail">异常</span>')) +
      '</td><td class="small">' + esc(text || '') + '</td></tr>';
    const behind = sb.behind === null || sb.behind === undefined ? '-' : sb.behind + 's';
    $("drwStep1").innerHTML = '<table class="stx-table stx-table--compact align-middle mb-0"><thead><tr><th>检测项</th><th>状态</th><th>详情</th></tr></thead><tbody>' +
      row('主库连通 ' + esc((p.host || '-') + ':' + (p.port || '-')), p.reachable, p.error || '') +
      (sb.host ? row('备库复制 IO/SQL', sb.io === 'Yes' && sb.sql === 'Yes', 'IO=' + esc(sb.io) + ' SQL=' + esc(sb.sql) + ' 延迟=' + esc(behind) + (sb.error ? ' · ' + esc(sb.error) : '')) : row('备库', null, '未配置 standby_conn，跳过')) +
      (dns.domain ? row('DNS 解析一致性', dns.in_sync, esc(dns.domain) + ' → ' + esc(dns.resolved_ip || '(无解析)') + '，主库 IP=' + esc(dns.expected_ip || '-')) : '') +
      '</tbody></table>' +
      '<div class="text-muted small mt-2">探测时间: ' + esc(s.checked_at || '-') + '</div>';
    // 确认步骤文案
    const needForce = p.reachable;
    $("drwForceWarn").classList.toggle("d-none", !needForce);
    if (needForce) $("drwForceWarn").textContent = "主库当前仍可达！对生产主库执行切换属于高危操作（可能造成双主/数据分歧），确认后将以强制模式执行。";
    $("drwConfirmText").innerHTML = '即将对链路执行容灾切换：<b>主库冻结(fencing) → 备库提升为主 → DNS 流量切换 → 新主验证</b>。请确认以上预检结果。';
    $("drwGoBtn").classList.remove("d-none");
    $("drwRecheckBtn").classList.remove("d-none");
  };

  window.drwExecute = async function () {
    const id = $("drw_link_id").value;
    const p = (DRW_SNAPSHOT || {}).primary || {};
    const force = !!p.reachable;
    if (force && !window.confirm("主库仍可达，确认强制切换？（可能造成双主/数据分歧）")) return;
    $("drwGoBtn").disabled = true;
    toast("容灾切换执行中…", "warning");
    try {
      const res = await api("POST", "/api/disaster-links/" + id + "/failover", { force: force });
      const r = res.result || {};
      const stepsHtml = (r.steps || []).map((s) => {
        const ok = String(s.result || '').indexOf('ok') === 0 || s.ok === true;
        const ms = s.ms != null ? ' <span class="text-muted">(' + s.ms + 'ms)</span>' : '';
        return '<li><b>' + esc(s.name || '') + '</b>' + ms + (ok ? '' : ' <span class="stx-badge badge-fail">异常</span>') +
          (s.detail ? '<div class="text-muted small">' + esc(String(s.detail).slice(0, 200)) + '</div>' : '') + '</li>';
      }).join('');
      $("drwReport").innerHTML =
        '<div class="stx-alert ' + (r.success ? 'stx-alert--success' : 'stx-alert--danger') + ' small">切换' +
        (r.success ? '成功' : '失败') + ' · RTO <b>' + esc(String(r.rto_sec != null ? r.rto_sec : '-')) + 's</b> · 切换到 ' + esc(r.to || '-') + '</div>' +
        (stepsHtml ? '<ol class="small">' + stepsHtml + '</ol>' : '<div class="text-muted small">' + esc(r.error || '') + '</div>');
      drwGoto(3);
      $("drwGoBtn").classList.add("d-none");
      await loadLinks();
    } catch (e) {
      $("drwReport").innerHTML = '<div class="stx-alert stx-alert--danger small">切换失败: ' + esc(e.message) + '</div>';
      drwGoto(3);
      $("drwGoBtn").classList.add("d-none");
    } finally {
      $("drwGoBtn").disabled = false;
    }
  };

  // 一键容灾切换 / 回切（核心切换引擎 core/dr_failover.py）
  window.runFailover = async function (id) {
    if (!window.confirm("确认执行容灾切换？\n流程：主库故障探测 → 备库提升为主 → DNS 切换 → 新主验证。\n主库仍可达时将被拒绝（防误操作，需强制请在确认后再次点击并允许 force）。")) return;
    toast("容灾切换执行中…", "warning");
    try {
      const res = await api("POST", "/api/disaster-links/" + id + "/failover", {});
      const r = res.result || {};
      toast("切换成功 ✓ RTO " + r.rto_sec + "s，已切换到 " + (r.to || "-") + "（" + (r.steps || []).length + " 步）", "success");
    } catch (e) {
      if (e.message && e.message.indexOf("仍可达") >= 0) {
        if (window.confirm("主库仍可达！确认要强制切换吗？（可能造成双主/数据分歧）")) {
          try {
            const res = await api("POST", "/api/disaster-links/" + id + "/failover", { force: true });
            toast("强制切换成功 ✓ RTO " + (res.result || {}).rto_sec + "s", "success");
          } catch (e2) { toast("强制切换失败: " + e2.message, "danger"); }
        }
        return;
      }
      toast("切换失败: " + e.message, "danger");
    }
    await loadLinks();
  };
  window.runFailback = async function (id) {
    if (!window.confirm("确认执行回切？\n流程：旧主追平增量 → 提升为主 → 现主转从 → DNS 切回。")) return;
    toast("回切执行中…", "warning");
    try {
      const res = await api("POST", "/api/disaster-links/" + id + "/failback", {});
      toast("回切成功 ✓ RTO " + (res.result || {}).rto_sec + "s，已切回 " + (res.result || {}).to, "success");
    } catch (e) { toast("回切失败: " + e.message, "danger"); }
    await loadLinks();
  };

  // ---------------- DNS 记录管理（容灾流量牵引底座） ----------------
  window.dnsLoad = async function () {
    const tb = $("dnsRecordsTb");
    if (!tb) return;
    try {
      const res = await api("GET", "/api/dr-dns/records");
      if (!res.ok) throw new Error(res.error || "加载失败");
      $("dnsConfPath").textContent = "配置: " + (res.conf_path || "-");
      if (!res.records.length) {
        tb.innerHTML = '<tr><td colspan="5" class="text-center text-muted py-3">暂无 A 记录，点击「新增记录」添加容灾域名</td></tr>';
        return;
      }
      tb.innerHTML = res.records.map(function (r) {
        const st = r.in_sync === true
          ? '<span class="stx-badge stx-badge--success">解析一致</span>'
          : r.in_sync === false
            ? '<span class="stx-badge stx-badge--danger">解析不一致</span>'
            : '<span class="stx-badge stx-badge--neutral">无法解析</span>';
        return '<tr><td><code>' + esc(r.domain) + '</code></td>' +
          '<td><code>' + esc(r.ip) + '</code></td>' +
          '<td><code class="small">' + esc(r.resolved_ip || "-") + '</code></td>' +
          '<td>' + st + '</td>' +
          '<td class="text-end"><button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="dnsDel(\'' + esc(r.domain) + '\')">删除</button></td></tr>';
      }).join("");
    } catch (e) {
      tb.innerHTML = '<tr><td colspan="5" class="text-center text-danger py-3">加载失败: ' + esc(e.message) + '</td></tr>';
    }
  };
  window.dnsShowAdd = function () {
    const domain = window.prompt("新增/更新 A 记录\n域名（如 dr-mysql.test）：", "dr-mysql.test");
    if (!domain) return;
    const ip = window.prompt("指向 IP（容灾切换时由平台自动改写此记录）：", "192.168.220.140");
    if (!ip) return;
    window.dnsSave(domain.trim(), ip.trim());
  };
  window.dnsSave = async function (domain, ip) {
    try {
      const res = await api("POST", "/api/dr-dns/records", { domain: domain, ip: ip });
      if (!res.ok) throw new Error(res.error || "保存失败");
      toast("已保存 ✓ 解析验证: " + (res.resolved || "-") + (res.verified ? "（一致）" : "（不一致，请检查）"),
            res.verified ? "success" : "warning");
      await window.dnsLoad();
    } catch (e) { toast("保存失败: " + e.message, "danger"); }
  };
  window.dnsDel = async function (domain) {
    if (!window.confirm("确认删除记录 " + domain + "？（该域名将不再解析）")) return;
    try {
      await api("DELETE", "/api/dr-dns/records/" + encodeURIComponent(domain));
      toast("已删除", "success");
      await window.dnsLoad();
    } catch (e) { toast("删除失败: " + e.message, "danger"); }
  };

  window.loadLinks = async function () {
    // 数据源缓存供卡片展示源名 / 状态 / 差异检测使用；失败不阻塞链路列表渲染
    try { await loadLinkSources(); } catch (e) { LINK_SOURCES = []; }
    // P1-1：自动监控状态（失败则空对象，不阻塞链路渲染）
    DR_MONITOR_STATE = {};
    try {
      const mon = await api("GET", "/api/disaster-links/auto-monitor");
      DR_MONITOR_STATE = mon.states || {};
    } catch (e) { /* 忽略 */ }
    const links = await api("GET", "/api/disaster-links");
    const list = links.links || [];
    DR_LINKS = list;
    const container = $("linkList");
    const empty = $("linkEmpty");
    if (!list.length) {
      container.innerHTML = "";
      empty.classList.remove("d-none");
    } else {
      empty.classList.add("d-none");
      container.innerHTML = list.map(function (l) {
        const routes = Array.isArray(l.route_policy) ? l.route_policy : [];
        const routeRows = routes.map(function (r) {
          return '<tr>' +
            '<td>' + esc(r.provider || '-') + '</td>' +
            '<td><code class="small">' + esc(r.endpoint || '-') + '</code></td>' +
            '<td>' + (r.priority != null ? r.priority : '-') + '</td>' +
            '<td>' + (r.enabled ? '<span class="stx-badge badge-ok">启用</span>' : '<span class="stx-badge stx-badge--neutral">停用</span>') + '</td>' +
            '</tr>';
        }).join("") || '<tr><td colspan="4" class="text-muted text-center">未配置专线</td></tr>';
        const consistency = l.consistency_result
          ? '<span class="stx-badge ' +
            (l.consistency_result === 'pass' ? 'badge-ok' : l.consistency_result === 'warn' ? 'badge-sim' : 'badge-fail') +
            '">' + l.consistency_result + '</span>'
          : '<span class="text-muted">未校验</span>';
        return '<div class="col-md-6 col-xl-4">' +
          '<div class="page-card link-card h-100">' +
            '<div class="d-flex justify-content-between align-items-center">' +
              '<strong>' + esc(l.name) + '</strong>' + linkStatusBadge(l.status) + (drAutoBadge(l, DR_MONITOR_STATE) || '') +
            '</div>' +
            '<div class="link-sites mt-2">' +
              '<span><i class="bi bi-hdd-network me-1"></i>' + esc(l.primary_site || '主站点') + '</span>' +
              '<i class="bi bi-arrow-right site-arrow"></i>' +
              '<span><i class="bi bi-hdd-rack me-1"></i>' + esc(l.dr_site || '备站点') + '</span>' +
            '</div>' +
            linkSourceLine(l) +
            '<div class="link-meta">一致性: ' + consistency +
              ' · 最近校验: ' + esc(l.last_consistency_check || '-') + '</div>' +
            '<div class="table-responsive mt-2">' +
              '<table class="stx-table route-table align-middle">' +
                '<thead><tr><th>专线</th><th>端点</th><th>优先级</th><th>状态</th></tr></thead>' +
                '<tbody>' + routeRows + '</tbody>' +
              '</table>' +
            '</div>' +
            '<div class="link-actions">' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openDrTopo(' + l.id + ')" title="拓扑图与健康详情：主备拓扑可视化 / 实时探测 / 切换历史"><i class="bi bi-diagram-3 me-1"></i>拓扑</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openFailoverWizard(' + l.id + ')" title="切换向导：预检→确认→执行→RTO 报告"><i class="bi bi-arrow-left-right me-1"></i>切换</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openDrAuto(' + l.id + ')" title="自动切换策略：连续 N 次探测失败告警/自动切换"><i class="bi bi-activity me-1"></i>策略</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openFailCfg(' + l.id + ')" title="切换引擎配置：主备连接 / 复制账号 / DNS"><i class="bi bi-diagram-3 me-1"></i>配置</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openDrCandidates(' + l.id + ')" title="站点与候选备机池：按优先级多级接管 / RTO·RPO 目标"><i class="bi bi-diagram-2 me-1"></i>候选池</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runFailback(' + l.id + ')" title="一键回切：旧主追平→提升→现主转从→DNS 切回"><i class="bi bi-arrow-counterclockwise me-1"></i>回切</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="selectRoute(' + l.id + ')"><i class="bi bi-signpost-split me-1"></i>选路</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="fillGap(' + l.id + ')"><i class="bi bi-arrow-down-up me-1"></i>填补</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="checkConsistency(' + l.id + ')"><i class="bi bi-shield-check me-1"></i>校验</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="editLink(' + l.id + ')"><i class="bi bi-pencil me-1"></i>编辑</button>' +
              '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="deleteLink(' + l.id + ')"><i class="bi bi-trash me-1"></i>删除</button>' +
            '</div>' +
          '</div>' +
        '</div>';
      }).join("");
    }
    const active = list.filter(function (l) { return l.status === 'active'; }).length;
    const broken = list.filter(function (l) { return l.status === 'broken'; }).length;
    $("linkSummary").textContent = '共 ' + list.length + ' 条链路 · 主用 ' + active + ' · 中断 ' + broken;
  }

  // ==================== 链路拓扑与详情（2026-11-04 用户反馈：没地方看具体信息和进度，拓扑图也没有） ====================
  function _dlJson(v, fallback) {
    if (v == null || v === "") return fallback;
    if (typeof v === "object") return v;
    try { return JSON.parse(v); } catch (e) { return fallback; }
  }

  // 站点与候选备机池（对标英方多对多池化接管 / 航天云网节点故障重调度）
  window.openDrCandidates = async function (id) {
    let box = document.getElementById("drCandModal");
    if (!box) {
      box = document.createElement("dialog");
      box.className = "stx-modal stx-modal--xl";
      box.id = "drCandModal";
      box.innerHTML = '<div class="stx-modal-head"><h3 class="stx-modal-title">站点与候选备机池 · 多级接管</h3>' +
        '<button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>' +
        '<div class="stx-modal-body" id="drCandBody"></div>' +
        '<footer class="stx-modal-foot"><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-close>关闭</button></footer>';
      document.body.appendChild(box);
    }
    STX.modal(box).show();
    await window.renderDrCandidates(id);
  };

  window.renderDrCandidates = async function (id) {
    const body = document.getElementById("drCandBody");
    if (!body) return;
    body.innerHTML = '<div class="text-center text-muted py-4"><span class="spinner-border spinner-border-sm me-2"></span>加载中…</div>';
    try {
      const [cands, targets, sites] = await Promise.all([
        api("GET", "/api/dr/links/" + id + "/candidates"),
        api("GET", "/api/dr/links/" + id + "/targets"),
        api("GET", "/api/dr/sites"),
      ]);
      const ci = (cands && cands.candidates) || [];
      const si = (sites && sites.sites) || [];
      let h = '<div class="stx-alert stx-alert--info py-2 small">' +
        '候选池按优先级（数字小者优先）尝试接管：第一台不具备条件时由下一台接管（英方池化思路）。' +
        '探测只判健康不执行切换；站点为配置实体，不代表生产可切换承诺。</div>';
      h += '<div class="stx-card mb-3"><div class="stx-card-head py-2 small"><b>RTO / RPO 目标</b></div><div class="stx-card-body py-2">' +
        '<div class="row g-2"><div class="col-md-4"><label class="stx-label small mb-0">RTO 目标（秒）</label>' +
        '<input class="stx-input stx-input--sm" id="drCandRto" type="number" min="1" value="' + esc(String(targets.rto_target_sec || 300)) + '"></div>' +
        '<div class="col-md-4"><label class="stx-label small mb-0">RPO 目标（分钟）</label>' +
        '<input class="stx-input stx-input--sm" id="drCandRpo" type="number" min="0" value="' + esc(String(targets.rpo_target_min == null ? 15 : targets.rpo_target_min)) + '"></div>' +
        '<div class="col-md-4 d-flex align-items-end"><button class="stx-btn stx-btn--sm" onclick="saveDrTargets(' + id + ')">保存目标</button></div></div>' +
        '<div class="small text-muted mt-1">来源：' + esc(targets.source === "link_column" ? "链路目标字段" : "配置默认值") + '</div></div></div>';
      h += '<div class="stx-card mb-3"><div class="stx-card-head py-2 d-flex justify-content-between align-items-center"><b class="small">候选备机（' + ci.length + '）</b>' +
        '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="showDrCandAdd(' + id + ')">新增候选</button></div><div class="stx-card-body py-2">';
      h += ci.length ? '<table class="stx-table stx-table--compact mb-0"><thead><tr><th>优先级</th><th>名称</th><th>主机</th><th>站点</th><th>账号</th><th>操作</th></tr></thead><tbody>' :
        '<div class="text-muted small">暂无候选——新增后可在预检中看到多级接管备选</div>';
      ci.forEach(function (c) {
        const site = si.find((s) => s.id === c.site_id);
        h += '<tr><td>' + esc(String(c.priority)) + '</td><td>' + esc(c.name || "-") + '</td><td>' +
          esc(c.host) + ':' + esc(String(c.port)) + '</td><td>' + esc(site ? site.name : "-") + '</td><td>' +
          esc(c.username || "-") + (c.has_password ? ' <i class="bi bi-key" title="已配置密码"></i>' : '') +
          '</td><td><button class="stx-btn stx-btn--sm stx-btn--outline" onclick="probeDrCand(' + c.id + ')">探测</button> ' +
          '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delDrCand(' + c.id + ',' + id + ')">删除</button></td></tr>' +
          '<tr id="drCandProbe' + c.id + '"><td colspan="6" class="small text-muted p-1"></td></tr>';
      });
      h += ci.length ? '</tbody></table>' : '';
      h += '</div></div>';
      h += '<div class="stx-card"><div class="stx-card-head py-2 small"><b>站点台账（' + si.length + '）</b></div><div class="stx-card-body py-2">' +
        (si.length ? '<table class="stx-table stx-table--compact mb-0"><thead><tr><th>名称</th><th>角色</th><th>类型</th><th>城市</th><th>主机</th></tr></thead><tbody>' +
          si.map((s) => '<tr><td>' + esc(s.name) + '</td><td>' + esc(s.site_role) + '</td><td>' + esc(s.site_type) +
            '</td><td>' + esc(s.city || "-") + '</td><td>' + esc(s.host || "-") + '</td></tr>').join("") + '</tbody></table>' :
          '<div class="text-muted small">暂无站点。可在下方新增主/备站点。</div>') +
        '<div class="row g-2 mt-2"><div class="col-md-3"><input class="stx-input stx-input--sm" id="drSiteName" placeholder="站点名称"></div>' +
        '<div class="col-md-2"><select class="stx-select stx-select--sm" id="drSiteRole"><option value="primary">主</option><option value="standby" selected>备</option><option value="tertiary">三级</option></select></div>' +
        '<div class="col-md-2"><input class="stx-input stx-input--sm" id="drSiteCity" placeholder="城市"></div>' +
        '<div class="col-md-3"><input class="stx-input stx-input--sm" id="drSiteHost" placeholder="主机 IP"></div>' +
        '<div class="col-md-2"><button class="stx-btn stx-btn--sm stx-btn--outline" onclick="addDrSite()">新增站点</button></div></div></div></div>';
      body.innerHTML = h;
    } catch (e) {
      body.innerHTML = '<div class="stx-alert stx-alert--danger">加载失败：' + esc(e.message || String(e)) + '</div>';
    }
  };

  window.saveDrTargets = async function (id) {
    const rto = document.getElementById("drCandRto").value;
    const rpo = document.getElementById("drCandRpo").value;
    try {
      await api("PUT", "/api/dr/links/" + id + "/targets", {rto_target_sec: Number(rto), rpo_target_min: Number(rpo)});
      toast("目标已保存", "success");
    } catch (e) { toast("保存失败：" + (e.message || ""), "error"); }
  };

  window.addDrSite = async function () {
    const name = document.getElementById("drSiteName").value.trim();
    if (!name) { toast("请填写站点名称", "warning"); return; }
    try {
      await api("POST", "/api/dr/sites", {
        name: name, site_role: document.getElementById("drSiteRole").value,
        city: document.getElementById("drSiteCity").value.trim(),
        host: document.getElementById("drSiteHost").value.trim()});
      toast("站点已新增", "success");
      const link = (DR_LINKS || [])[0];
      await window.renderDrCandidates(link ? link.id : 1);
    } catch (e) { toast("新增失败：" + (e.message || ""), "error"); }
  };

  window.showDrCandAdd = async function (id) {
    const sites = await api("GET", "/api/dr/sites");
    const si = (sites && sites.sites) || [];
    const opts = si.map((s) => '<option value="' + s.id + '">' + esc(s.name) + '</option>').join("");
    const html = '<dialog class="stx-modal" id="drCandAddModal">' +
      '<div class="stx-modal-head"><h6 class="stx-modal-title">新增候选备机</h6><button type="button" class="stx-modal-x" data-close aria-label="关闭"><i class="bi bi-x-lg"></i></button></div>' +
      '<div class="stx-modal-body">' +
      '<div class="mb-2"><label class="stx-label small">名称</label><input class="stx-input stx-input--sm" id="dcaName" placeholder="如 上海备机"></div>' +
      '<div class="mb-2"><label class="stx-label small">站点</label><select class="stx-select stx-select--sm" id="dcaSite"><option value="">不关联</option>' + opts + '</select></div>' +
      '<div class="row g-2 mb-2"><div class="col-8"><label class="stx-label small">主机 IP</label><input class="stx-input stx-input--sm" id="dcaHost"></div>' +
      '<div class="col-4"><label class="stx-label small">端口</label><input class="stx-input stx-input--sm" id="dcaPort" type="number" value="3306"></div></div>' +
      '<div class="row g-2 mb-2"><div class="col-6"><label class="stx-label small">用户</label><input class="stx-input stx-input--sm" id="dcaUser" value="root"></div>' +
      '<div class="col-6"><label class="stx-label small">密码</label><input class="stx-input stx-input--sm" id="dcaPass" type="password"></div></div>' +
      '<div class="mb-2"><label class="stx-label small">优先级（小者优先）</label><input class="stx-input stx-input--sm" id="dcaPrio" type="number" value="100"></div>' +
      '</div><footer class="stx-modal-foot"><button class="stx-btn stx-btn--outline stx-btn--sm" data-close>取消</button>' +
      '<button class="stx-btn stx-btn--sm" onclick="saveDrCand(' + id + ')">保存</button></footer></dialog>';
    let m = document.getElementById("drCandAddModal");
    if (m) m.remove();
    document.body.insertAdjacentHTML("beforeend", html);
    STX.modal(document.getElementById("drCandAddModal")).show();
  };

  window.saveDrCand = async function (id) {
    const payload = {
      site_id: document.getElementById("dcaSite").value || null,
      name: document.getElementById("dcaName").value.trim(),
      host: document.getElementById("dcaHost").value.trim(),
      port: Number(document.getElementById("dcaPort").value),
      username: document.getElementById("dcaUser").value.trim(),
      password: document.getElementById("dcaPass").value,
      priority: Number(document.getElementById("dcaPrio").value),
    };
    if (!payload.host) { toast("请填写主机 IP", "warning"); return; }
    try {
      await api("POST", "/api/dr/links/" + id + "/candidates", payload);
      const bm = STX.modal(document.getElementById("drCandAddModal"));
      if (bm) bm.close();
      toast("候选已新增", "success");
      await window.renderDrCandidates(id);
    } catch (e) { toast("新增失败：" + (e.message || ""), "error"); }
  };

  window.probeDrCand = async function (cid) {
    const td = document.getElementById("drCandProbe" + cid);
    if (!td) return;
    td.innerHTML = '<span class="spinner-border spinner-border-sm"></span> 探测中…';
    try {
      const r = await api("POST", "/api/dr/candidates/" + cid + "/probe", {check_replica: true});
      td.innerHTML = (r && r.healthy ? '<span class="text-success">具备接管条件</span>' :
        '<span class="text-danger">不具备接管条件</span>') + ' · ' + esc(r && r.reason ? r.reason : "—") +
        (r && r.io ? ' · IO=' + esc(String(r.io)) + ' SQL=' + esc(String(r.sql)) : '');
    } catch (e) { td.innerHTML = '<span class="text-danger">探测失败：' + esc(e.message || "") + '</span>'; }
  };

  window.delDrCand = async function (cid, linkId) {
    try {
      await api("DELETE", "/api/dr/candidates/" + cid);
      toast("候选已删除", "success");
      await window.renderDrCandidates(linkId);
    } catch (e) { toast("删除失败：" + (e.message || ""), "error"); }
  };

  window.openDrTopo = async function (id) {
    DR_TOPO_LINK_ID = id;
    const link = (DR_LINKS || []).find((l) => l.id === id);
    if (!link) { toast("链路数据未加载，请刷新后重试", "warning"); return; }
    if (!drTopoModalInst) drTopoModalInst = STX.modal($("drTopoModal"));
    $("drTopoName").textContent = "· " + (link.name || ("链路 " + id));
    drTopoModalInst.show();
    $("drTopoBody").innerHTML = '<div class="text-muted small py-4 text-center">' +
      '<span class="spinner-border spinner-border-sm me-2"></span>正在探测主库/备库/DNS…</div>';
    await window.renderDrTopo();
    // 实时探测定时器（默认关，勾选后 10s 刷新健康状态）
    clearInterval(drTopoTimer);
    drTopoTimer = setInterval(function () {
      const open = !!$("drTopoModal").open;
      if (!open) { clearInterval(drTopoTimer); return; }
      if ($("drTopoLive") && $("drTopoLive").checked) window.renderDrTopo();
    }, 10000);
  };

  window.renderDrTopo = async function () {
    const link = (DR_LINKS || []).find((l) => l.id === DR_TOPO_LINK_ID);
    if (!link) return;
    const cfg = _dlJson(link.failover_config, {});
    const pc = cfg.primary_conn || {};
    const sc = cfg.standby_conn || {};
    const dnsCfg = cfg.dns || {};
    const hist = _dlJson(link.failover_history, []);
    // 健康快照（实时探测，可能失败——失败降级为纯配置拓扑）
    let snap = null, snapErr = "";
    try {
      const resp = await api("GET", "/api/disaster-links/" + link.id + "/health");
      if (resp && resp.snapshot) snap = resp.snapshot;
      else if (resp && resp.error) snapErr = resp.error;
    } catch (e) { snapErr = e.message || "探测失败"; }
    const p = (snap && snap.primary) || null;
    const s = (snap && snap.standby) || null;
    const d = (snap && snap.dns) || null;
    $("drTopoCheckedAt").textContent = snap ? ("最近探测: " + (snap.checked_at || "").replace("T", " ")) : "";

    const box = (x, y, w, h, cls) =>
      '<rect class="dr-topo-node ' + cls + '" x="' + x + '" y="' + y +
      '" width="' + w + '" height="' + h + '" rx="10"/>';
    const txt = (x, y, sTxt, cls, anchor) =>
      '<text class="' + (cls || "dr-topo-label") + '" x="' + x + '" y="' + y + '"' +
      (anchor ? ' text-anchor="' + anchor + '"' : "") + ">" + esc(sTxt) + "</text>";

    // 节点状态
    const pOk = p ? !!p.reachable : null;
    const sRep = s ? !!s.is_replica : null;
    const sIo = s ? s.io === "Yes" : null;
    const sSql = s ? s.sql === "Yes" : null;
    const sBehind = s ? s.behind : null;
    const pClass = pOk === null ? "" : (pOk ? "primary" : "bad");
    const sClass = s ? (sIo && sSql ? "standby" : (sRep ? "standby" : "bad")) : "";

    let svg = '<svg class="dr-topo-svg" viewBox="0 0 920 330" xmlns="http://www.w3.org/2000/svg">' +
      '<defs><marker id="drArrow" markerWidth="9" markerHeight="7" refX="8" refY="3.5" orient="auto">' +
      '<polygon points="0 0, 9 3.5, 0 7" fill="#0d9488"/></marker>' +
      '<marker id="drArrowAmber" markerWidth="9" markerHeight="7" refX="8" refY="3.5" orient="auto">' +
      '<polygon points="0 0, 9 3.5, 0 7" fill="#f59e0b"/></marker></defs>';
    // 应用接入层（DNS）
    svg += box(360, 18, 200, 58, d && d.in_sync ? "primary" : "");
    svg += txt(460, 42, "应用接入 · " + (dnsCfg.domain || "未配置 DNS"), "dr-topo-label", "middle");
    svg += txt(460, 60, d ? ("解析 → " + (d.resolved_ip || "?") + (d.in_sync ? "（与主库一致）" : "（与主库不一致！）")) : "业务通过域名接入，切换时自动牵引", "dr-topo-sub", "middle");
    // 数据源（捕获流）
    const srcName = link.source_name || (link.source_kind === "rt_task" ? "实时备份任务" : link.source_kind === "sync_task" ? "数据同步任务" : "手工链路（无数据源）");
    svg += box(30, 248, 250, 58, link.source_kind === "manual" ? "" : "standby");
    svg += txt(155, 272, "数据源：" + srcName, "dr-topo-sub", "middle");
    svg += txt(155, 290, link.source_kind === "manual" ? "一致性校验需绑定实时/同步任务" : "状态: " + (link.source_last_status || "-"), "dr-topo-sub", "middle");
    // 主库
    svg += box(140, 140, 260, 92, pClass);
    svg += txt(270, 165, "主库 PRIMARY", "dr-topo-label", "middle");
    svg += txt(270, 186, (pc.host || esc(link.primary_site || "-")) + ":" + (pc.port || ""), "dr-topo-sub", "middle");
    svg += txt(270, 206, p ? (pOk
      ? "可达 · 可写" + (p.version ? " · " + p.version : "")
      : "不可达 · " + (p.error || "").slice(0, 30)) : "未探测（缺主库连接配置）", "dr-topo-sub", "middle");
    // 备库
    svg += box(540, 140, 260, 92, sClass);
    svg += txt(670, 165, "备库 STANDBY", "dr-topo-label", "middle");
    svg += txt(670, 186, (sc.host || esc(link.dr_site || "-")) + ":" + (sc.port || ""), "dr-topo-sub", "middle");
    svg += txt(670, 206, s ? ("复制: IO=" + (s.io || "?") + " SQL=" + (s.sql || "?") +
      (s.behind != null ? " · 延迟 " + s.behind + "s" : "")) : "未探测（缺备库连接配置）", "dr-topo-sub", "middle");
    // 箭头：应用 → 主库；主 → 备（复制流）；数据源 → 主库
    svg += '<path class="dr-topo-arrow dns" d="M 380 76 Q 260 100 270 140" marker-end="url(#drArrowAmber)" fill="none"/>';
    svg += (s && s.io === "Yes" ? '<path class="dr-topo-arrow" d="M 400 186 L 540 186" marker-end="url(#drArrow)"/>' :
      '<path class="dr-topo-arrow dashed" d="M 400 186 L 540 186" marker-end="url(#drArrow)"/>');
    svg += txt(470, 178, "复制流" + (cfg.replication_user ? " · " + cfg.replication_user : ""), "dr-topo-sub", "middle");
    svg += '<path class="dr-topo-arrow dashed" d="M 155 248 L 200 232" marker-end="url(#drArrow)" fill="none"/>';
    svg += "</svg>";

    // 下方信息区
    const monState = (DR_MONITOR_STATE || {})[String(link.id)] || (DR_MONITOR_STATE || {})[link.id] || {};
    let html = '<div class="row g-3">' +
      '<div class="col-lg-7">' + svg + "</div>" +
      '<div class="col-lg-5">';
    // 健康快照明细
    html += '<div class="card-section-title"><i class="bi bi-heart-pulse"></i> 健康快照</div>';
    if (snapErr && !snap) {
      html += '<div class="stx-alert stx-alert--warning py-2 small mb-2">探测失败：' + esc(snapErr) +
        "（请在「配置」中完善主备连接后重试）</div>";
    }
    html += '<table class="stx-table stx-table--compact mb-3"><tbody>' +
      "<tr><th style='width:110px'>主库</th><td>" +
      (p ? (pOk ? '<span class="stx-badge badge-ok">可达</span>' : '<span class="stx-badge badge-fail">不可达</span>') +
        ' <span class="small text-muted">' + esc(p.host) + ":" + esc(p.port) + "</span>" : "未配置") + "</td></tr>" +
      "<tr><th>备库复制</th><td>" +
      (s ? (sRep
        ? '<span class="stx-badge badge-ok">复制中</span> IO=' + esc(s.io) + " SQL=" + esc(s.sql) +
          (s.behind != null ? " · 延迟 " + esc(s.behind) + "s" : "")
        : '<span class="stx-badge badge-fail">未在复制</span>' + (s.error ? ' <span class="small text-muted">' + esc(String(s.error)).slice(0, 60) + "</span>" : ""))
        : "未配置") + "</td></tr>" +
      "<tr><th>DNS 一致性</th><td>" +
      (d ? (d.in_sync ? '<span class="stx-badge badge-ok">一致</span> ' : '<span class="stx-badge badge-fail">不一致</span> ') +
        '<span class="small">' + esc(d.domain) + " → " + esc(d.resolved_ip || "?") + "</span>" : "未配置") + "</td></tr>" +
      "<tr><th>自动监控</th><td>" +
      (monState && monState.enabled
        ? '<span class="stx-badge badge-run">运行中</span> 连续失败 ' + esc(monState.consecutive_failures || 0) + " 次"
        : '<span class="text-muted">未开启</span>（可在「策略」中开启自动切换）') + "</td></tr>" +
      "</tbody></table>";
    html += "</div></div>";

    // 切换历史时间线（进度信息）
    html += '<div class="card-section-title mt-2"><i class="bi bi-clock-history"></i> 切换历史（' + hist.length + ' 次）</div>';
    if (hist.length) {
      html += '<div class="p-2">';
      hist.slice(0, 10).forEach(function (h) {
        const ok = (h.steps || []).every((st) => st.ok);
        html += '<div class="dr-flow-item">' +
          '<span class="dr-flow-dot ' + (ok ? "ok" : "bad") + '"></span>' +
          '<div class="flex-grow-1">' +
          '<div><strong>' + esc(h.direction === "failover" ? "故障切换" : h.direction === "failback" ? "回切" : (h.direction || "-")) +
          '</strong> → ' + esc(h.to || "-") +
          ' <span class="stx-badge ' + (ok ?"badge-ok" : "badge-fail") + ' ms-2">RTO ' + (h.rto_sec != null ? h.rto_sec + "s" : "-") + "</span></div>" +
          '<div class="small text-muted">' + esc((h.at || "").replace("T", " ")) + " · 步骤: " +
          (h.steps || []).map((st) => (st.ok ? "✓" : "✗") + st.name).join(" → ") + "</div>" +
          "</div></div>";
      });
      html += "</div>";
    } else {
      html += '<div class="text-muted small py-2">暂无切换记录（执行「切换」或「回切」后在此展示每一步进度与 RTO）</div>';
    }
    $("drTopoBody").innerHTML = html;
  };

  async function initDrLink() {
    await window.dnsLoad();
    const el = document.getElementById("linkModal");
    if (el) linkModalInst = STX.modal(el);
    const draEl = document.getElementById("drAutoModal");
    if (draEl) drAutoModalInst = STX.modal(draEl);
    const dfcEl = document.getElementById("drFailCfgModal");
    if (dfcEl) drFailCfgModalInst = STX.modal(dfcEl);
    const drwEl = document.getElementById("drWizardModal");
    if (drwEl) drWizardModalInst = STX.modal(drwEl);

    // 手工模式勾选联动：勾上后无源也可进入第二步
    $("l_manual_mode").addEventListener("change", function () {
      if (this.checked) {
        LINK_SELECTED_SRC = null;
        $("l_source_kind").value = "manual";
        $("l_source_id").value = "";
      }
      renderLinkSourceList();
    });

    /** 清空表单到「新增」初态。 */
    // 地域输入 ⇆ JSON：文本 "成都,30.57,104.06" ⇆ {city:"成都",lat:30.57,lon:104.06}
    function _regionInputToJson(text) {
      const s = (text || "").trim();
      if (!s) return null;
      const parts = s.split(",").map(x => x.trim());
      if (parts.length < 2) return { city: parts[0] || "", lat: null, lon: null };
      const lat = parseFloat(parts[1]);
      const lon = parseFloat(parts[2] || "");
      return { city: parts[0], lat: isNaN(lat) ? null : lat, lon: isNaN(lon) ? null : lon };
    }
    function _regionJsonToInput(obj) {
      if (!obj || typeof obj !== "object") return "";
      const city = obj.city || "";
      if (!city) return "";
      return (obj.lat != null && obj.lon != null)
        ? city + "," + obj.lat + "," + obj.lon : city;
    }

    function resetLinkForm() {
      $("l_id").value = "";
      $("l_name").value = "";
      $("l_status").value = "standby";
      $("l_enabled").value = "1";
      $("l_primary_site").value = "";
      $("l_dr_site").value = "";
      $("l_primary_region").value = "";
      $("l_dr_region").value = "";
      $("l_route_policy").value = "";
      $("l_note").value = "";
      $("l_source_kind").value = "manual";
      $("l_source_id").value = "";
      $("l_manual_mode").checked = false;
      LINK_SELECTED_SRC = null;
      $("linkFormError").classList.add("d-none");
    }

    window.openLinkModal = async function () {
      $("linkModalTitle").textContent = "新增容灾链路";
      resetLinkForm();
      $("linkSteps").classList.remove("d-none");
      window.linkGotoStep(1);
      $("linkSourceList").innerHTML =
        '<div class="text-muted small py-2"><span class="spinner-border spinner-border-sm me-1"></span>正在加载可用数据源…</div>';
      if (linkModalInst) linkModalInst.show();
      await loadLinkSources();
      renderLinkSourceList();
    };

    window.saveLink = async function () {
      const errEl = $("linkFormError");
      const name = $("l_name").value.trim();
      if (!name) { errEl.textContent = "链路名称为必填"; errEl.classList.remove("d-none"); return; }
      let routePolicy = null;
      const rpRaw = $("l_route_policy").value.trim();
      if (rpRaw) {
        try { routePolicy = JSON.parse(rpRaw); }
        catch (e) { errEl.textContent = "路由策略不是合法 JSON: " + e.message; errEl.classList.remove("d-none"); return; }
      }
      const sourceKind = $("l_source_kind").value || "manual";
      const sourceId = Number($("l_source_id").value || 0);
      if (sourceKind !== "manual" && !sourceId) {
        errEl.textContent = "已选择数据源类型但缺少源 ID，请返回第一步重新选择";
        errEl.classList.remove("d-none");
        return;
      }
      const payload = {
        name: name,
        status: $("l_status").value,
        enabled: $("l_enabled").value === "1" ? 1 : 0,
        primary_site: $("l_primary_site").value.trim(),
        dr_site: $("l_dr_site").value.trim(),
        primary_region: _regionInputToJson($("l_primary_region").value),
        dr_region: _regionInputToJson($("l_dr_region").value),
        note: $("l_note").value.trim(),
        // T09 后端新增字段；后端未就绪时会被忽略（白名单写入），不影响既有字段落库
        source_kind: sourceKind,
        source_id: sourceKind === "manual" ? null : sourceId,
      };
      if (routePolicy) payload.route_policy = routePolicy;
      const id = $("l_id").value;
      const btn = $("saveLinkBtn");
      const old = btn.innerHTML;
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>保存中…';
      try {
        if (id) { await api("PUT", "/api/disaster-links/" + id, payload); toast("链路已更新", "success"); }
        else { await api("POST", "/api/disaster-links", payload); toast("链路已创建", "success"); }
        if (linkModalInst) linkModalInst.close();
        await loadLinks();
      } catch (e) { errEl.textContent = e.message; errEl.classList.remove("d-none"); }
      finally { btn.disabled = false; btn.innerHTML = old; }
    };

    window.editLink = async function (id) {
      const l = await api("GET", "/api/disaster-links/" + id);
      $("linkModalTitle").textContent = "编辑容灾链路";
      resetLinkForm();
      $("l_id").value = id;
      $("l_name").value = l.name || "";
      $("l_status").value = l.status || "standby";
      $("l_enabled").value = l.enabled ? "1" : "0";
      $("l_primary_site").value = l.primary_site || "";
      $("l_dr_site").value = l.dr_site || "";
      $("l_primary_region").value = _regionJsonToInput(l.primary_region);
      $("l_dr_region").value = _regionJsonToInput(l.dr_region);
      $("l_route_policy").value = l.route_policy ? JSON.stringify(l.route_policy, null, 2) : "";
      $("l_note").value = l.note || "";

      const kind = l.source_kind || "manual";
      $("l_source_kind").value = kind;
      $("l_source_id").value = l.source_id ? String(l.source_id) : "";
      if (linkModalInst) linkModalInst.show();

      if (kind === "manual" || !l.source_id) {
        // 存量 manual 链路：跳过第一步，直接进参数页（兼容 P2 手工模式）
        $("l_manual_mode").checked = true;
        $("linkSteps").classList.add("d-none");
        window.linkGotoStep(2);
        return;
      }
      $("linkSteps").classList.remove("d-none");
      await loadLinkSources();
      LINK_SELECTED_SRC = LINK_SOURCES.filter(function (s) {
        return s.kind === kind && Number(s.id) === Number(l.source_id);
      })[0] || {
        kind: kind, id: Number(l.source_id),
        name: l.source_name || "数据源已删除",
        status: l.source_last_status || "",
        primary_site: l.primary_site || "", dr_site: l.dr_site || "", db_type: "",
      };
      renderLinkSourceList();
      window.linkGotoStep(2);
    };

    window.deleteLink = async function (id) {
      const ok = await confirmDialog({ title: "删除容灾链路", message: "确认删除该容灾链路？此操作不可恢复。", confirmText: "删除", danger: true });
      if (!ok) return;
      try { await api("DELETE", "/api/disaster-links/" + id); toast("链路已删除", "success"); await loadLinks(); }
      catch (e) { toast(e.message, "danger"); }
    };

    window.selectRoute = async function (id) {
      try {
        const r = await api("POST", "/api/disaster-links/" + id + "/select-route");
        if (r.ok) toast("已选路 → " + (r.selected ? r.selected.provider : '-') + " (" + (r.selected ? r.selected.latency_ms : 0) + "ms)", "success");
        else toast(r.error || "选路失败", "warning");
      } catch (e) { toast(e.message, "danger"); }
    };

    window.fillGap = async function (id) {
      try {
        const r = await api("POST", "/api/disaster-links/" + id + "/fill-gap");
        toast("日志填补: " + (r.message || r.result || "完成"), "success");
      } catch (e) { toast(e.message, "danger"); }
    };

    window.checkConsistency = async function (id) {
      try {
        const r = await api("POST", "/api/disaster-links/" + id + "/check-consistency");
        const res = r.result || "-";
        const type = res === "pass" ? "success" : res === "warn" ? "warning" : "danger";
        toast("一致性校验: " + res + (r.match_rate != null ? " (匹配 " + r.match_rate + "%)" : ""), type);
      } catch (e) { toast(e.message, "danger"); }
    };

    await loadLinks();
  }

  // ======================= AI 预测告警（Phase 3 / T05） =======================
  const METRIC_META = {
    backup_fail: "备份失败",
    verify_fail: "数据验证",
    storage_full: "存储将满",
    link_degraded: "链路劣化",
    drill_overdue: "演练超期",
    rpo_breach: "RPO 突破",
    inspection_fail: "巡检异常",
  };

  function levelBadgeEl(level) {
    const lvl = level || "low";
    return '<span class="stx-badge level-badge level-' + lvl + '">' + lvl + '</span>';
  }

  // ---------- T05 任务级明细 ----------
  // 后端契约（core/ai_alert.py，T02/T03 产出）：
  //   details.task_details[] 固定 9 键：task_id / task_name / db_type / fail_7d /
  //   fail_30d / last_fail_at / last_error / task_risk_score / suggestion
  //   details.evidence = {task_ids:[int], record_ids:[int]}
  // 老记录 / 后端未就绪时 task_details 缺失 → 不渲染展开钮，整表零回归。

  /** 安全读取某条预测的任务级明细数组。缺失或类型不符时返回空数组。 */
  function predTaskDetails(p) {
    const d = p && p.details;
    if (!d || typeof d !== "object") return [];
    const td = d.task_details;
    return Array.isArray(td) ? td : [];
  }

  /** 数值缺省显示：null/undefined → "-"，0 正常显示。 */
  const numOrDash = (v) => (v === null || v === undefined || v === "" ? "-" : String(v));

  /** 任务风险分着色：复用 RISK_LEVELS 阈值（0-40 low / 40-65 medium / 65-85 high / 85+ critical）。 */
  function taskScoreBadge(score) {
    const s = Number(score || 0);
    const lvl = s >= 85 ? "critical" : s >= 65 ? "high" : s >= 40 ? "medium" : "low";
    return '<span class="stx-badge level-badge level-' + lvl + '">' + Math.round(s) + '</span>';
  }

  /** 渲染任务级明细子表（backup_fail 与 verify_fail 同构，共用此渲染器）。 */
  function taskDetailRowsHtml(details) {
    if (!details.length) {
      return '<tr><td colspan="8" class="text-muted text-center">无任务级明细</td></tr>';
    }
    return details.map(function (t) {
      const err = t.last_error ? String(t.last_error)
        : (t.detail ? String(t.detail) : "");   // 巡检指标的任务明细用 detail 字段
      return '<tr>' +
        '<td><strong>' + esc(t.task_name || ("任务 " + numOrDash(t.task_id))) + '</strong></td>' +
        '<td><span class="stx-badge stx-badge--neutral">' + esc(t.db_type_display || (window.__dbTypeNames || {})[t.db_type] || t.db_type || "-") + '</span></td>' +
        '<td>' + numOrDash(t.fail_7d) + '</td>' +
        '<td>' + numOrDash(t.fail_30d) + '</td>' +
        '<td>' + (t.last_fail_at ? fmtTime(t.last_fail_at) : "-") + '</td>' +
        '<td>' + (err
          ? '<span class="err-text" title="' + esc(err) + '">' + esc(err) + '</span>'
          : '<span class="text-muted">-</span>') + '</td>' +
        '<td>' + taskScoreBadge(t.task_risk_score) + '</td>' +
        '<td>' + esc(t.suggestion || "查看任务日志定位失败原因") + '</td>' +
        '</tr>';
    }).join("");
  }

  /** 展开行（默认 d-none），承载子表 + evidence 机器可读 ID。 */
  function predDetailRowHtml(p, idx, colspan) {
    const details = predTaskDetails(p);
    const ev = (p.details && p.details.evidence) || {};
    const recIds = Array.isArray(ev.record_ids) ? ev.record_ids : [];
    const taskIds = Array.isArray(ev.task_ids) ? ev.task_ids : [];
    const evLine = (recIds.length || taskIds.length)
      ? '<div class="pred-evidence">证据：任务 ID [' + esc(taskIds.join(", ")) + ']' +
        ' · 备份记录 ID [' + esc(recIds.slice(0, 20).join(", ")) +
        (recIds.length > 20 ? " …共 " + recIds.length + " 条" : "") + ']</div>'
      : "";
    return '<tr class="pred-detail-row d-none" id="predDetail_' + idx + '">' +
      '<td colspan="' + colspan + '" class="pred-detail-cell">' +
        '<div class="pred-detail-title"><i class="bi bi-diagram-2 me-1"></i>任务级明细（Top ' +
          details.length + '）</div>' +
        '<div class="table-responsive">' +
          '<table class="stx-table stx-table--compact pred-subtable">' +
            '<thead><tr><th>任务</th><th>类型</th><th>近7天失败</th><th>近30天失败</th>' +
            '<th>最近失败</th><th>原因摘要</th><th>风险分</th><th>建议动作</th></tr></thead>' +
            '<tbody>' + taskDetailRowsHtml(details) + '</tbody>' +
          '</table>' +
        '</div>' + evLine +
      '</td>' +
    '</tr>';
  }

  /** 展开 / 折叠任务级明细。绑定在 alert.html 渲染出的 onclick 上。 */
  window.togglePredDetail = function (idx) {
    const row = document.getElementById("predDetail_" + idx);
    const btn = document.getElementById("predToggle_" + idx);
    if (!row) return;
    const opened = !row.classList.contains("d-none");
    row.classList.toggle("d-none");
    if (btn) {
      btn.classList.toggle("open", !opened);
      btn.setAttribute("aria-expanded", opened ? "false" : "true");
      btn.setAttribute("title", opened ? "展开任务明细" : "折叠任务明细");
    }
  };

  // ---------- T05 数据验证卡片区 ----------
  /** 校验层徽章：checked/failed 为 0 或缺失时降级为「未启用」。 */
  function verifyLayerChip(label, layer) {
    const l = layer || {};
    const checked = Number(l.checked || 0);
    const failed = Number(l.failed || 0);
    if (!checked) {
      return '<span class="verify-layer off"><i class="bi bi-dash-circle"></i>' +
        esc(label) + ' 未启用 / 无样本</span>';
    }
    const cls = failed > 0 ? "badge-fail" : "badge-ok";
    const icon = failed > 0 ? "bi-x-octagon" : "bi-check2-circle";
    return '<span class="verify-layer"><i class="bi ' + icon + '"></i>' +
      esc(label) + ' 抽检 <strong>' + checked + '</strong> 条 · ' +
      '<span class="stx-badge ' + cls + '">' + (failed > 0 ? ("失败 " + failed) : "全部通过") + '</span></span>';
  }

  /** 渲染「备份数据验证」卡片区。pred 为最近一条 verify_fail 预测，null 时显示空态。 */
  function renderVerifyPanel(pred) {
    const emptyEl = $("verifyEmpty");
    const bodyEl = $("verifyBody");
    if (!pred) {
      emptyEl.classList.remove("d-none");
      bodyEl.classList.add("d-none");
      $("verifyUpdatedAt").textContent = "—";
      return;
    }
    emptyEl.classList.add("d-none");
    bodyEl.classList.remove("d-none");
    $("verifyUpdatedAt").textContent = "最近分析：" + fmtTime(pred.predicted_at);

    const d = (pred.details && typeof pred.details === "object") ? pred.details : {};
    const layers = d.layers || {};
    const l1 = layers.l1 || {};
    const l2 = layers.l2 || {};
    const checked = Number(l1.checked || 0) + Number(l2.checked || 0);
    const failed = Number(l1.failed || 0) + Number(l2.failed || 0);
    const passRate = checked > 0 ? ((checked - failed) / checked) * 100 : null;

    $("vfPassRate").textContent = passRate === null ? "—" : passRate.toFixed(1) + "%";
    $("vfPassSub").textContent = checked > 0
      ? ("抽检 " + checked + " 项 · 失败 " + failed + " 项")
      : "本周期无抽检样本";

    const ur = d.unverified_ratio;
    const urPct = (ur === null || ur === undefined) ? null : Number(ur) * 100;
    $("vfUnverified").textContent = urPct === null ? "—" : urPct.toFixed(1) + "%";
    $("vfUnverifiedSub").textContent = urPct === null
      ? "后端未下发 unverified_ratio"
      : (urPct >= 30 ? "超过 30% 阈值，建议回填校验和" : "低于 30% 告警阈值");

    const level = pred.risk_level || "low";
    $("vfLevel").innerHTML = levelBadgeEl(level);
    $("vfScore").textContent = "风险评分 " + Math.round(Number(pred.risk_score || 0)) + " / 100";

    $("vfLastVerified").textContent = d.last_verified_at ? fmtTime(d.last_verified_at) : "—";
    $("vfStale").textContent = d.last_verified_at ? "距今以 7 天为陈旧阈值" : "尚无成功验证记录";

    $("vfLayers").innerHTML =
      verifyLayerChip("L1 完整性（sha256）", l1) +
      verifyLayerChip("L2 可用性（可解压）", l2);

    const td = predTaskDetails(pred);
    $("vfTaskTable").innerHTML = taskDetailRowsHtml(td);
    $("vfTaskWrap").classList.toggle("d-none", td.length === 0);
  }

  async function loadAlerts() {
    const metric = $("predMetricFilter") ? $("predMetricFilter").value : "";
    const params = metric ? ("?metric=" + encodeURIComponent(metric)) : "";
    const [stats, preds] = await Promise.all([
      api("GET", "/api/alerts/stats?days=30"),
      api("GET", "/api/alerts/predictions" + params),
    ]);
    const latest = (stats && stats.latest) || {};
    Object.keys(METRIC_META).forEach(function (m) {
      const info = latest[m];
      const bl = $("bl_" + m), pb = $("pb_" + m), sc = $("sc_" + m);
      if (!info) {
        if (bl) bl.outerHTML = '<span class="stx-badge level-badge level-low" id="bl_' + m + '">low</span>';
        if (pb) { pb.style.width = "0%"; pb.className = "progress-bar pb-low"; }
        if (sc) sc.textContent = "风险评分 —";
        return;
      }
      const level = info.risk_level || "low";
      const score = Math.round(Number(info.risk_score || 0));
      if (bl) bl.outerHTML = '<span class="stx-badge level-badge level-' + level + '" id="bl_' + m + '">' + level + '</span>';
      if (pb) { pb.style.width = score + "%"; pb.className = "progress-bar pb-" + level; }
      if (sc) sc.textContent = "风险评分 " + score + " / 100";
    });
    const rows = (preds && preds.predictions) || [];
    const tbody = $("predTable");
    const COLSPAN = 9; // 展开钮 + 时间/指标/关联任务/预测内容/等级/评分/依据/模型来源
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="' + COLSPAN + '" class="text-muted text-center">暂无预测记录</td></tr>';
    } else {
      const pgPred = Pager.slice("preds", rows);
      tbody.innerHTML = pgPred.list.map(function (p, idx) {
        const pc = p.predicted_content || "";
        const basis = Array.isArray(p.basis) ? p.basis : [];
        const basisPreview = basis.length > 0
          ? esc(basis[0]) + (basis.length > 1 ? ' …' : '')
          : '-';
        const modelSource = p.model_source || (p.details && p.details.model_source) || "规则引擎";
        const modelBadgeClass = modelSource === "规则引擎" ? "bg-secondary"
          : modelSource.includes("降级") ? "stx-badge--warning"
          : modelSource.includes("本地") ? "bg-info"
          : "bg-primary";

        // 「关联任务」列：有 task_details 时给展开钮 + 任务数摘要，否则降级为「—」
        const tds = predTaskDetails(p);
        const hasDetail = tds.length > 0;
        const toggleCell = hasDetail
          ? '<td><button type="button" class="pred-toggle" id="predToggle_' + idx + '"' +
              ' aria-expanded="false" title="展开任务明细"' +
              ' onclick="togglePredDetail(' + idx + ')"><i class="bi bi-chevron-right"></i></button></td>'
          : '<td></td>';
        const topName = hasDetail ? (tds[0].task_name || ("任务 " + numOrDash(tds[0].task_id))) : "";
        const taskCell = hasDetail
          ? '<td class="small"><a href="#" class="text-decoration-none" ' +
              'onclick="togglePredDetail(' + idx + '); return false;">' +
              esc(topName) + (tds.length > 1 ? ' 等 <strong>' + tds.length + '</strong> 个任务' : '') +
            '</a></td>'
          : '<td class="small text-muted">—</td>';

        const mainRow = '<tr>' +
          toggleCell +
          '<td>' + fmtTime(p.predicted_at) + '</td>' +
          '<td><span class="stx-badge stx-badge--info">' + esc(METRIC_META[p.metric] || p.metric) + '</span></td>' +
          taskCell +
          '<td class="small">' + esc(pc || '-') + '</td>' +
          '<td>' + levelBadgeEl(p.risk_level) + '</td>' +
          '<td>' + Math.round(Number(p.risk_score || 0)) + '</td>' +
          '<td class="small">' +
            (basis.length > 1
              ? '<span class="text-muted">' + basisPreview + '</span> ' +
                '<a href="#" class="text-primary" onclick="showBasis(' + idx + '); return false;">查看全部</a>'
              : '<span class="text-muted">' + basisPreview + '</span>') +
          '</td>' +
          '<td><span class="stx-badge ' + modelBadgeClass + '">' + esc(modelSource) + '</span></td>' +
        '</tr>';
        return hasDetail ? (mainRow + predDetailRowHtml(p, idx, COLSPAN)) : mainRow;
      }).join("");
      Pager.attach("preds", tbody, pgPred.page, pgPred.pages, pgPred.total, window.loadAlerts);
    }
    // 保存当前 predictions 以供模态框使用
    window._currentPreds = rows;

    // 数据验证卡片区：取最近一条 verify_fail 预测（列表已按时间倒序）。
    // 当筛选器过滤掉了 verify_fail 时单独补一次查询，保证卡片区不受筛选影响。
    let latestVerify = null;
    for (let i = 0; i < rows.length; i += 1) {
      if (rows[i].metric === "verify_fail") { latestVerify = rows[i]; break; }
    }
    if (!latestVerify && metric && metric !== "verify_fail") {
      try {
        const vf = await api("GET", "/api/alerts/predictions?metric=verify_fail&limit=1");
        latestVerify = ((vf && vf.predictions) || [])[0] || null;
      } catch (e) { latestVerify = null; }
    }
    renderVerifyPanel(latestVerify);
    const byMetric = (stats && stats.by_metric) || {};
    let highCrit = 0;
    Object.keys(byMetric).forEach(function (m) {
      highCrit += (byMetric[m].high || 0) + (byMetric[m].critical || 0);
    });
    $("alertSummary").textContent = "近 30 天：高危/严重预测 " + highCrit + " 条";
  }

  window.showBasis = function (idx) {
    const p = (window._currentPreds || [])[idx];
    if (!p) return;
    const pc = p.predicted_content || "";
    const basis = Array.isArray(p.basis) ? p.basis : [];
    $("basisModalTitle").textContent = METRIC_META[p.metric] || p.metric + " — 预测依据";
    $("basisModalBody").innerHTML =
      (pc ? '<p class="mb-2"><strong>预测内容：</strong>' + esc(pc) + '</p>' : '') +
      (basis.length > 0
        ? '<ul class="mb-0">' + basis.map(function (b) { return '<li>' + esc(b) + '</li>'; }).join("") + '</ul>'
        : '<p class="text-muted">无依据记录</p>');
    var modal = STX.modal(document.getElementById("basisModal"));
    modal.show();
  };

  async function initAlert() {
    try {
      const cfg = await api("GET", "/api/alerts/config");
      $("cfg_enabled").checked = !!cfg.enabled;
      $("cfg_min_level").value = cfg.min_risk_level_to_record || "medium";
      $("cfg_notify_on").value = cfg.notify_on || "critical";
      $("cfg_interval").value = cfg.ai_alert_interval_hours || 6;
    } catch (e) { /* 配置加载失败忽略 */ }

    window.runAnalysis = async function () {
      try {
        const d = await api("POST", "/api/alerts/run");
        const s = (d.summary || {});
        toast("分析完成：记录 " + (s.recorded || 0) + " 条，触发 critical " + (s.critical_fired || 0) + " 条", "success");
        await loadAlerts();
      } catch (e) { toast(e.message, "danger"); }
    };

    window.saveAlertConfig = async function () {
      const payload = {
        enabled: $("cfg_enabled").checked ? true : false,
        min_risk_level_to_record: $("cfg_min_level").value,
        notify_on: $("cfg_notify_on").value,
        ai_alert_interval_hours: Number($("cfg_interval").value) || 6,
      };
      try {
        await api("POST", "/api/alerts/config", payload);
        toast("AI 告警配置已保存", "success");
      } catch (e) { $("alertCfgError").textContent = e.message; $("alertCfgError").classList.remove("d-none"); }
    };

    await loadAlerts();

    // 暴露给 alert.html inline onclick 使用
    window.loadAlerts = loadAlerts;
  }

  // AI 智能助手：可选模块（static/js/ai-agent.js，剥离版无此文件）
  window.__AIAgentDeps = { api, toast, esc };

  // ---- AI 模型备份：跨层一致性保护计划 ----
  const AI_LAYERS = [
    ["weights", "模型权重与检查点"], ["dataset", "训练与微调数据集"],
    ["vector_index", "向量索引"], ["rdb_metadata", "关系型元数据与对象存储"],
    ["orchestration", "编排与运行时配置"], ["lineage", "版本指针与数据血缘"],
    ["agent_state", "Agent 执行状态与工具配置"],
  ];
  window.loadAiPlans = async function () {
    const box = $("aiPlanTable");
    if (!box) return;
    try {
      const d = await api("GET", "/api/ai-plans");
      const plans = d.plans || [];
      if (!plans.length) {
        box.innerHTML = '<div class="empty-state"><i class="bi bi-cpu"></i>' +
          '<div class="empty-title">还没有 AI 保护计划</div>' +
          '把模型权重、向量索引、关系元数据等资产编入同一恢复单元——点击「新建保护计划」</div>';
        return;
      }
      box.innerHTML = '<table class="stx-table stx-table--compact align-middle mb-0"><thead><tr>' +
        '<th>#</th><th>计划</th><th>成员（层）</th><th>偏差阈值</th><th>上次组恢复点</th><th class="text-end">操作</th>' +
        '</tr></thead><tbody>' + plans.map((p, i) => {
          const lr = p.last_result;
          const lastCell = lr
            ? `<div>${esc(lr.run_at || "")}</div>` +
              `<span class="stx-badge ${lr.ok && lr.drift_ok ?"badge-ok" : "badge-fail"}">${esc(lr.consistency || "")}</span>` +
              `<div class="small text-muted">epoch ${esc(lr.epoch || "-")} · 偏差 ${lr.drift_sec}s/${lr.max_drift_sec}s</div>`
            : '<span class="text-muted">未运行</span>';
          const members = (p.members || []).map((m) =>
            `<span class="stx-badge stx-badge--outline me-1" title="${esc(m.layer_cn || m.layer)}">${esc(m.task_name)}<span class="text-muted small"> · ${esc(m.layer_cn || m.layer)}</span></span>`).join(" ");
          return `<tr>
            <td>${i + 1}</td>
            <td><strong>${esc(p.name)}</strong>${p.enabled ? "" : ' <span class="stx-badge stx-badge--neutral">停用</span>'}
              ${p.running ? ' <span class="stx-badge stx-badge--info">运行中</span>' : ""}
              ${p.cron ? `<div class="small text-muted">cron ${esc(p.cron)}</div>` : ""}</td>
            <td class="small">${members || "-"}</td>
            <td class="small">${p.max_drift_sec}s</td>
            <td class="small">${lastCell}</td>
            <td class="text-end text-nowrap">
              <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="runAiPlan(${p.id})"${p.running ? " disabled" : ""}>${p.running ? "运行中…" : "运行"}</button>
              ${lr ? `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick='showAiReport(${JSON.stringify(lr).replace(/'/g, "&#39;")})'>报告</button>` : ""}
              <button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openAiPlanModal(${p.id})">编辑</button>
              <button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delAiPlan(${p.id})">删除</button>
            </td></tr>`;
        }).join("") + "</tbody></table>";
    } catch (e) { toast(e.message, "danger"); }
  };

  // ---- AI 保护计划：任务缓存 / 编辑定位 / 状态层推荐 ----
  let AI_TASKS = null;        // 任务列表缓存（打开弹窗加载一次，避免每加一行请求一次）
  let AI_EDITING_ID = null;   // 正在编辑的计划 id（此前按"名称"反查，改名后会改错计划）
  const AI_LAYER_HINT = {     // 任务库型 → 推荐状态层（选中任务后自动带出，仍可手改）
    file: "weights", object_storage: "dataset",
    qdrant: "vector_index", chroma: "vector_index",
    mysql: "rdb_metadata", mariadb: "rdb_metadata", postgresql: "rdb_metadata",
    oracle: "rdb_metadata", dameng: "rdb_metadata", kingbase: "rdb_metadata",
    opengauss: "rdb_metadata", mssql: "rdb_metadata", redis: "rdb_metadata",
    mongodb: "rdb_metadata",
  };

  async function loadAiTasks(force) {
    if (AI_TASKS && !force) return AI_TASKS;
    try {
      const d = await api("GET", "/api/tasks");
      AI_TASKS = Array.isArray(d) ? d : ((d && (d.data || d.items)) || []);
    } catch (e) { AI_TASKS = []; }
    return AI_TASKS;
  }
  function aiTaskOptions() {
    return (AI_TASKS || []).map((t) =>
      `<option value="${t.id}">${esc(t.name)}（${esc(t.db_display_name || t.db_type)}）</option>`).join("");
  }
  window.aiReloadTaskOptions = async function () {
    await loadAiTasks(true);
    document.querySelectorAll("#aiMemberRows .ai-m-task").forEach((sel) => {
      const cur = sel.value;
      sel.innerHTML = '<option value="">请选择备份任务…</option>' + aiTaskOptions();
      if (cur) sel.value = cur;
    });
  };

  window.aiAddMemberRow = function (taskId, layer) {
    const tb = $("aiMemberRows");
    if (!tb) return;
    const tasks = AI_TASKS || [];
    const tr = document.createElement("tr");
    tr.innerHTML =
      '<td><select class="stx-select stx-select--sm ai-m-task">' +
      '<option value="">' + (tasks.length ? "请选择备份任务…" : "暂无备份任务，请先新建") + "</option>" +
      aiTaskOptions() + "</select></td>" +
      '<td><select class="stx-select stx-select--sm ai-m-layer">' +
      AI_LAYERS.map(([k, v]) => `<option value="${k}" ${layer === k ? "selected" : ""}>${v}</option>`).join("") +
      '</select></td>' +
      '<td><button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="this.closest(\'tr\').remove()">删</button></td>';
    tb.appendChild(tr);
    const sel = tr.querySelector(".ai-m-task");
    if (taskId) sel.value = String(taskId);
    // 选中任务后按库型推荐状态层（避免"达梦库任务标成模型权重"这类错配）
    sel.addEventListener("change", () => {
      const t = tasks.find((x) => String(x.id) === sel.value);
      const layerSel = tr.querySelector(".ai-m-layer");
      if (t && layerSel && AI_LAYER_HINT[t.db_type]) {
        layerSel.value = AI_LAYER_HINT[t.db_type];
      }
    });
  };

  /* 弹窗内直接创建一个文件类资产备份任务（模型权重 / 数据集 / 配置目录），
     解决"必须先到别的页面建任务再回来选"的逻辑倒置 */
  window.aiQuickCreateAssetTask = async function () {
    const msg = $("ai_quick_msg");
    if (!msg) return;
    const name = ($("ai_q_name").value || "").trim();
    const host = ($("ai_q_host").value || "127.0.0.1").trim() || "127.0.0.1";
    const paths = ($("ai_q_paths").value || "").split(/[\n,]+/)
      .map((s) => s.trim()).filter(Boolean);
    if (!name) { msg.textContent = "请填写任务名称"; return; }
    if (!paths.length) { msg.textContent = "请填写至少一个资产路径"; return; }
    if (paths.some((p) => !p.startsWith("/"))) {
      msg.textContent = "路径须为绝对路径（以 / 开头）"; return;
    }
    msg.textContent = "创建中…";
    try {
      const r = await api("POST", "/api/tasks", {
        name: name, db_type: "file", host: host, port: 0,
        username: "", password: "", db_name: paths[0],
        backup_mode: "logical", backup_type: "full", enabled: 1,
        biz_system: "AI 资产",
        extra_options: { source_paths: paths },
      });
      const newId = r && (r.id || (r.data || {}).id);
      msg.textContent = "";
      await loadAiTasks(true);
      const tip = $("aiNoTaskTip");
      if (tip) tip.classList.add("d-none");
      window.aiAddMemberRow(newId, "weights");
      toast("资产备份任务已创建并加入成员", "success");
    } catch (e) {
      msg.textContent = "创建失败：" + e.message;
    }
  };

  window.openAiPlanModal = async function (id) {
    $("ai_plan_msg").textContent = "";
    $("aiMemberRows").innerHTML = "";
    AI_EDITING_ID = id || null;
    let plan = null;
    if (id) {
      try { plan = await api("GET", `/api/ai-plans/${id}`); }
      catch (e) { toast(e.message, "danger"); return; }
      $("aiPlanTitle").textContent = "编辑保护计划";
    } else {
      $("aiPlanTitle").textContent = "新建保护计划";
    }
    await loadAiTasks(true);   // 一次加载，成员行复用（原来每行一次请求）
    $("ai_name").value = plan ? plan.name : "";
    $("ai_drift").value = plan ? plan.max_drift_sec : 300;
    $("ai_cron").value = plan ? (plan.cron || "") : "";
    $("ai_remark").value = plan ? (plan.remark || "") : "";
    if ($("ai_enabled")) $("ai_enabled").checked = plan ? !!plan.enabled : true;
    (plan && plan.members || []).forEach((m) => window.aiAddMemberRow(m.task_id, m.layer));
    if (!plan || !(plan.members || []).length) window.aiAddMemberRow();
    // 平台还没有任何备份任务时，明确给出"先建资产任务"的入口
    const tip = $("aiNoTaskTip");
    if (tip) tip.classList.toggle("d-none", (AI_TASKS || []).length > 0);
    STX.modal($("aiPlanModal")).show();
  };

  window.saveAiPlan = async function () {
    const msg = $("ai_plan_msg");
    msg.textContent = "";
    const rows = [...document.querySelectorAll("#aiMemberRows tr")];
    const members = [];
    const seen = new Set();
    let dup = false;
    rows.forEach((tr) => {
      const tid = parseInt(tr.querySelector(".ai-m-task").value, 10) || null;
      if (!tid) return;
      if (seen.has(tid)) { dup = true; return; }   // 同一任务重复编入无意义
      seen.add(tid);
      members.push({ task_id: tid, layer: tr.querySelector(".ai-m-layer").value });
    });
    const name = $("ai_name").value.trim();
    if (!name) { msg.textContent = "请填写计划名称"; return; }
    if (!members.length) {
      msg.textContent = "请至少选择一个成员资产（可先在下方新建资产备份任务）";
      return;
    }
    const payload = {
      name: name,
      max_drift_sec: parseInt($("ai_drift").value, 10) || 300,
      cron: $("ai_cron").value.trim(),
      remark: $("ai_remark").value.trim(),
      enabled: $("ai_enabled") ? $("ai_enabled").checked : true,
      members,
    };
    try {
      if (AI_EDITING_ID) {
        await api("PUT", `/api/ai-plans/${AI_EDITING_ID}`, payload);
      } else {
        await api("POST", "/api/ai-plans", payload);
      }
      toast(dup ? "保护计划已保存（已忽略重复成员）" : "保护计划已保存", "success");
      STX.modal($("aiPlanModal")).close();
      AI_EDITING_ID = null;
      await loadAiPlans();
    } catch (e) { msg.textContent = e.message; }
  };

  window.runAiPlan = async function (id) {
    try {
      const r = await api("POST", `/api/ai-plans/${id}/run`, {});
      toast(r.message || "计划已开始运行（按序驱动成员备份）…", "info");
      await loadAiPlans();
      // 异步执行：轮询计划列表，跑完自动弹出组恢复点报告（最长约 10 分钟）
      let tries = 0;
      const timer = setInterval(async () => {
        tries += 1;
        try {
          const d = await api("GET", "/api/ai-plans");
          const p = (d.plans || []).find((x) => x.id === id);
          await loadAiPlans();
          if (p && !p.running) {
            clearInterval(timer);
            if (p.last_result) window.showAiReport(p.last_result);
            else toast("计划运行结束，但未产出组恢复点报告", "warning");
          }
        } catch (e) { /* 单次轮询失败忽略，下一轮继续 */ }
        if (tries > 120) {
          clearInterval(timer);
          toast("计划仍在运行（成员备份较慢），请稍后刷新查看报告", "info");
        }
      }, 5000);
    } catch (e) { toast(e.message, "danger"); }
  };

  window.showAiReport = function (r) {
    if (!r) return;
    const okBadge = r.ok && r.drift_ok
      ? '<span class="stx-badge badge-ok">跨层一致</span>'
      : '<span class="stx-badge badge-fail">' + esc(r.consistency || "存在偏差") + '</span>';
    const rows = (r.members || []).map((m) =>
      `<tr><td>${esc(m.task_name)}</td><td>${esc(m.layer_cn || m.layer || "")}</td>` +
      `<td>${m.status === "success" ? '<span class="stx-badge badge-ok">成功</span>' : '<span class="stx-badge badge-fail">' + esc(m.status) + '</span>'}</td>` +
      `<td class="small">${esc(m.at || "-")}（记录 ${m.record_id || "-"}）</td>` +
      `<td class="small text-muted">${esc((m.message || "").slice(0, 80))}</td></tr>`).join("");
    $("aiReportBody").innerHTML =
      `<div class="mb-2">${okBadge} ` +
      `<span class="text-muted small">运行于 ${esc(r.run_at || "")} · 耗时 ${r.duration_sec}s</span></div>` +
      `<div class="stx-alert ${r.drift_ok ? "stx-alert--success" : "stx-alert--warning"} py-2 small">` +
      `组恢复点 epoch：<b>${esc(r.epoch || "无成功成员")}</b> · 层间偏差 <b>${r.drift_sec}s</b> / 阈值 ${r.max_drift_sec}s` +
      (r.ok && r.drift_ok ? "" : "——偏差超过阈值时，各层单独可恢复但合在一起可能状态不一致，请检查未对齐的成员或收紧备份窗口") +
      `</div>` +
      `<table class="stx-table stx-table--compact"><thead><tr><th>任务</th><th>层</th><th>状态</th><th>恢复点</th><th>说明</th></tr></thead><tbody>${rows}</tbody></table>`;
    STX.modal($("aiReportModal")).show();
  };

  window.delAiPlan = async function (id) {
    if (!confirm("删除该保护计划？（成员备份任务不受影响）")) return;
    try { await api("DELETE", `/api/ai-plans/${id}`); toast("已删除"); await loadAiPlans(); }
    catch (e) { toast(e.message, "danger"); }
  };

  // ---- RAG 知识库备份：embedding 配置指纹 + 检索质量基线 ----
  window.loadRagKbs = async function () {
    const box = $("ragKbTable");
    if (!box) return;
    try {
      const d = await api("GET", "/api/rag-kb");
      const kbs = d.kbs || [];
      if (!kbs.length) {
        box.innerHTML = '<div class="empty-state"><i class="bi bi-diagram-3"></i>' +
          '<div class="empty-title">还没有 RAG 知识库</div>' +
          '锁定 embedding 模型版本/维度/分块规则，固化检索质量基线后再恢复</div>';
        return;
      }
      box.innerHTML = '<table class="stx-table stx-table--compact align-middle mb-0"><thead><tr>' +
        '<th>#</th><th>知识库</th><th>向量任务 / 文档任务</th><th>向量库 / 异机目标</th>' +
        '<th>Embedding 配置</th>' +
        '<th>配置指纹</th><th>基线 / 复核</th><th class="text-end">操作</th></tr></thead><tbody>' +
        kbs.map((k, i) => {
          const vt = k.vector_task || {};
          const vTask = (vt.name || "").trim() || (k.vector_task_id || "-");
          const dTask = k.doc_task_id || "-";
          const eng = k.engine || {};
          const engCell = `<span class="stx-badge badge-run">${esc(eng.label || eng.db_type || "未知库型")}</span>` +
            `<div class="small text-muted">${eng.meta ? "可直读索引元数据" : "快照级 / 库内核对"}</div>` +
            (k.target_host
              ? `<div class="small">异机 <b>${esc(k.target_host)}${k.target_port ? ":" + esc(k.target_port) : ""}</b></div>` +
                (k.target_path ? `<div class="small text-muted">${esc(k.target_path)}</div>` : "")
              : `<div class="small text-muted">恢复到源主机</div>`);
          const cfg = k.config || {};
          const cfgText = [cfg.embed_model, cfg.embed_version,
            cfg.embed_dim ? cfg.embed_dim + "维" : "",
            cfg.distance_metric,
            cfg.chunk_size ? `chunk=${cfg.chunk_size}/${cfg.chunk_overlap || 0}` : ""
          ].filter(Boolean).map(esc).join(" · ");
          const base = k.baseline;
          const baseCell = base
            ? `<div class="small">基线 ${esc((base.built_at || "").slice(0, 16))}</div>` +
              `<span class="stx-badge badge-ok">fp ${esc((base.fingerprint || "").slice(0, 10))}</span>`
            : '<span class="stx-badge badge-run">未固化基线</span>';
          return `<tr><td>${i + 1}</td><td><b>${esc(k.name)}</b>` +
            (k.strict_version ? '<div class="small text-muted">严格版本校验</div>' : "") + '</td>' +
            `<td class="small">向量任务 ${esc(vTask)}<br>文档任务 ${esc(dTask)}</td>` +
            `<td class="small">${engCell}</td>` +
            `<td class="small">${cfgText || '<span class="text-muted">未配置</span>'}</td>` +
            `<td class="small"><code>${esc((k.fingerprint || "").slice(0, 14))}</code></td>` +
            `<td>${baseCell}</td>` +
            `<td class="text-end"><div class="btn-row">` +
            `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="ragProbe(${k.id})" title="探测当前 collection 元数据">探测</button>` +
            `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="ragTargetProbe(${k.id})" title="探测异机目标（纳管 SSH 通道优先）">目标探测</button>` +
            `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="ragBaseline(${k.id})">固化基线</button>` +
            `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="ragPrecheck(${k.id})" title="恢复前配置漂移校验">恢复校验</button>` +
            `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="ragVerify(${k.id})">质量复核</button>` +
            `<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openRagKbModal(${k.id})">编辑</button>` +
            `<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="delRagKb(${k.id})">删除</button>` +
            `</div></td></tr>`;
        }).join("") + '</tbody></table>';
    } catch (e) { toast(e.message, "danger"); }
  };

  const RAG_ENGINES = { list: [], byType: {} };
  let RAG_TASKS = [];

  window.ragLoadEngines = async function () {
    if (RAG_ENGINES.list.length) return RAG_ENGINES;
    try {
      const d = await api("GET", "/api/rag-kb/engines");
      RAG_ENGINES.list = d.engines || [];
    } catch (e) {
      // 接口不可用时不阻塞页面：退化为内置清单（与后端注册表同源）
      RAG_ENGINES.list = [
        { db_type: "qdrant", label: "Qdrant", meta: true, default_port: 6333, doc: "REST 读取 collection 元数据" },
        { db_type: "milvus", label: "Milvus", meta: true, default_port: 19530, doc: "REST v2 collections/list" },
        { db_type: "weaviate", label: "Weaviate", meta: true, default_port: 8080, doc: "REST /v1/schema" },
        { db_type: "elasticsearch", label: "Elasticsearch", meta: true, default_port: 9200, doc: "索引清单" },
        { db_type: "chroma", label: "Chroma", meta: false, default_port: 8000, path_based: true, doc: "目录级快照" },
        { db_type: "pgvector", label: "PostgreSQL + pgvector", meta: false, default_port: 5432, doc: "库内扩展，需 SQL 核对" },
      ];
    }
    RAG_ENGINES.byType = {};
    RAG_ENGINES.list.forEach(e => { RAG_ENGINES.byType[e.db_type] = e; });
    return RAG_ENGINES;
  };

  window.ragOnVectorTaskChange = function () {
    const hint = $("rag_engine_hint");
    const sel = $("rag_vector_task");
    if (!hint || !sel) return;
    const t = RAG_TASKS.find(x => String(x.id) === String(sel.value));
    if (!t) {
      hint.textContent = "选择任务后显示库型能力（能否读取索引元数据）";
      return;
    }
    const e = RAG_ENGINES.byType[t.db_type];
    if (!e) {
      hint.textContent = `库型「${t.db_type}」未纳入向量库清单：仅记录配置，不做元数据探测`;
      return;
    }
    hint.textContent = `${e.label}：${e.meta ? "可直读索引元数据" : "无元数据 API（按快照 / 库内核对）"} · ${e.doc || ""}`;
    const p = $("rag_target_port");
    if (p && !p.value) p.placeholder = String(e.default_port || "");
  };

  window.ragPickTargetHost = function () {
    const sel = $("rag_target_host_sel");
    const inp = $("rag_target_host");
    if (sel && inp && sel.value) inp.value = sel.value;
  };

  window.openRagKbModal = async function (id) {
    const msg = $("rag_kb_msg"); if (msg) msg.textContent = "";
    await ragLoadEngines();
    let tasks = [], hosts = [];
    try {
      const d = await api("GET", "/api/tasks?limit=500");
      tasks = (Array.isArray(d) ? d : (d.items || d.data || []));
    } catch (e) { /* 任务列表失败仍允许手工输入 ID */ }
    RAG_TASKS = tasks;
    try { hosts = (await api("GET", "/api/hosts")) || []; } catch (e) { hosts = []; }
    const fill = (elId, filter, selected) => {
      const el = $(elId); if (!el) return;
      const opts = tasks.filter(filter).map(t =>
        `<option value="${t.id}" ${String(t.id) === String(selected) ? "selected" : ""}>${t.id} · ${esc(t.name || "")} [${esc(t.db_type || "")}]</option>`).join("");
      el.innerHTML = '<option value="">— 无 —</option>' + opts;
    };
    const supported = RAG_ENGINES.list.map(e => e.db_type);
    fill("rag_vector_task", t => supported.indexOf(t.db_type) >= 0, 0);
    fill("rag_doc_task", t => ["file", "object_storage"].includes(t.db_type), 0);
    if (!tasks.some(t => supported.indexOf(t.db_type) >= 0)) {
      const h0 = $("rag_engine_hint");
      if (h0) h0.textContent = "暂无向量库备份任务：请先在「备份任务」新建一条 " +
        RAG_ENGINES.list.map(e => e.label).join(" / ") + " 任务";
    }
    const hsel = $("rag_target_host_sel");
    if (hsel) {
      hsel.innerHTML = '<option value="">— 留空：恢复到源主机 —</option>' +
        hosts.map(h => {
          const val = h.host_key || h.hostname || "";
          return `<option value="${esc(val)}">${esc(h.name || "")} · ${esc(h.hostname || "")}` +
            `${h.os_type ? " [" + esc(h.os_type) + "]" : ""}</option>`;
        }).join("");
      hsel.value = "";
    }
    if (id) {
      const k = await api("GET", `/api/rag-kb/${id}`);
      $("rag_name").value = k.name || "";
      $("rag_vector_task").value = k.vector_task_id || "";
      $("rag_doc_task").value = k.doc_task_id || "";
      $("rag_embed_model").value = k.embed_model || "";
      $("rag_embed_version").value = k.embed_version || "";
      $("rag_embed_dim").value = k.embed_dim || "";
      $("rag_distance").value = k.distance_metric || "";
      $("rag_chunk_size").value = k.chunk_size || "";
      $("rag_chunk_overlap").value = k.chunk_overlap || "";
      $("rag_chunk_strategy").value = k.chunk_strategy || "";
      $("rag_top_k").value = k.top_k || "";
      $("rag_strict").checked = !!k.strict_version;
      if ($("rag_target_host")) $("rag_target_host").value = k.target_host || "";
      if ($("rag_target_port")) $("rag_target_port").value = k.target_port || "";
      if ($("rag_target_path")) $("rag_target_path").value = k.target_path || "";
      // 目标主机若是已纳管主机，回填为下拉选中，避免用户重复手工填
      if (hsel && k.target_host) {
        const hit = hosts.find(h => [h.host_key, h.hostname].indexOf(k.target_host) >= 0);
        if (hit) { hsel.value = hit.host_key || hit.hostname || ""; $("rag_target_host").value = ""; }
      }
    } else {
      ["rag_name", "rag_embed_model", "rag_embed_version", "rag_embed_dim",
       "rag_distance", "rag_chunk_size", "rag_chunk_overlap",
       "rag_chunk_strategy", "rag_top_k", "rag_target_host",
       "rag_target_port", "rag_target_path"].forEach(x => { const el = $(x); if (el) el.value = ""; });
      $("rag_strict").checked = true;
    }
    ragOnVectorTaskChange();
    $("ragKbTitle").textContent = id ? "编辑知识库" : "新建知识库";
    $("ragKbModal").dataset.kbId = id || "";
    STX.modal($("ragKbModal")).show();
  };

  window.saveRagKb = async function () {
    const id = $("ragKbModal").dataset.kbId;
    const payload = {
      name: $("rag_name").value.trim(),
      vector_task_id: $("rag_vector_task").value,
      doc_task_id: $("rag_doc_task").value,
      embed_model: $("rag_embed_model").value.trim(),
      embed_version: $("rag_embed_version").value.trim(),
      embed_dim: $("rag_embed_dim").value,
      distance_metric: $("rag_distance").value.trim(),
      chunk_size: $("rag_chunk_size").value,
      chunk_overlap: $("rag_chunk_overlap").value,
      chunk_strategy: $("rag_chunk_strategy").value.trim(),
      top_k: $("rag_top_k").value,
      strict_version: $("rag_strict").checked,
      // 异机恢复目标（留空 = 恢复到源主机）：纳管主机下拉优先，其次自定义地址
      target_host: (($("rag_target_host_sel") && $("rag_target_host_sel").value) ||
                    ($("rag_target_host") ? $("rag_target_host").value.trim() : "")),
      target_port: $("rag_target_port") ? $("rag_target_port").value : "",
      target_path: $("rag_target_path") ? $("rag_target_path").value.trim() : "",
    };
    const _vt = RAG_TASKS.find(x => String(x.id) === String($("rag_vector_task").value));
    const _eng = _vt ? RAG_ENGINES.byType[_vt.db_type] : null;
    if (_eng && _eng.path_based && payload.target_host && !payload.target_path) {
      const m0 = $("rag_kb_msg");
      if (m0) m0.textContent = "目录型向量库（" + _eng.label + "）的异机恢复需要填写目标目录";
      return;
    }
    try {
      if (id) await api("PUT", `/api/rag-kb/${id}`, payload);
      else await api("POST", "/api/rag-kb", payload);
      STX.modal($("ragKbModal")).close();
      toast("已保存"); await loadRagKbs();
    } catch (e) { const m = $("rag_kb_msg"); if (m) m.textContent = e.message; }
  };

  window.delRagKb = async function (id) {
    if (!confirm("删除该 RAG 知识库配置？（底层备份任务不受影响）")) return;
    try { await api("DELETE", `/api/rag-kb/${id}`); toast("已删除"); await loadRagKbs(); }
    catch (e) { toast(e.message, "danger"); }
  };

  window.ragProbe = async function (id) {
    try { const d = await api("POST", `/api/rag-kb/${id}/probe`);
      const label = (d.engine && d.engine.label) || d.db_type || "";
      toast(`${label} 探测到 ${(d.collections || []).length} 个条目${d.note ? " · " + d.note.slice(0, 80) : ""}`);
    } catch (e) { toast(e.message, "danger"); }
  };

  window.ragTargetProbe = async function (id) {
    try {
      const d = await api("POST", `/api/rag-kb/${id}/target-probe`);
      const via = d.channel === "ssh" ? "SSH 本机通道" : (d.channel === "direct" ? "平台直连" : "未建通道");
      if (d.reachable === true) {
        toast(`目标可达（${via}）：${(d.note || "").slice(0, 120)}`, "success");
      } else if (d.reachable === false) {
        toast(`目标不可达（${via}）：${(d.note || "").slice(0, 140)}`, "danger");
      } else {
        toast(d.note || "未配置异机目标（按恢复到源主机处理）", "primary");
      }
      if (d.hint) setTimeout(() => toast(d.hint, "secondary"), 300);
    } catch (e) { toast(e.message, "danger"); }
  };

  window.ragBaseline = async function (id) {
    try { await api("POST", `/api/rag-kb/${id}/baseline`);
      toast("基线已固化（配置指纹 + 当前元数据）"); await loadRagKbs();
    } catch (e) { toast(e.message, "danger"); }
  };

  window.ragPrecheck = async function (id) {
    try {
      const d = await api("POST", `/api/rag-kb/${id}/precheck`);
      if (d.ok) toast("恢复校验通过：配置指纹一致，可继续恢复");
      else toast("恢复校验未通过：" + (d.reason || "配置漂移"), "danger");
    } catch (e) {
      // 409 = strict 模式漂移拦截，后端 reason 在 e.data 里
      const reason = (e.data && (e.data.reason || e.data.error)) || e.message;
      toast("已拦截：" + reason, "danger");
    }
  };

  window.ragVerify = async function (id) {
    try {
      const d = await api("POST", `/api/rag-kb/${id}/verify`);
      toast(d.ok ? "质量复核通过（结构/规模与基线一致）" :
        `发现 ${(d.diffs || []).length} 处偏差，详见列表`, d.ok ? "success" : "warning");
      await loadRagKbs();
    } catch (e) { toast(e.message, "danger"); }
  };

  // ---- 首次登录口令治理：强制改密 / 出厂弱口令提示 ----
  (function initPasswordGate() {
    if (typeof fetch !== "function") return;
    fetch("/api/rbac/me", { credentials: "same-origin" })
      .then(r => r.ok ? r.json() : null)
      .then(d => {
        if (!d) return;
        const required = !!d.password_change_required;
        const weak = !!d.default_password_in_use && d.role === "admin";
        if (!required && !weak) return;
        if (!required && sessionStorage.getItem("aidbmPwdGateSkipped")) return;
        const box = document.createElement("div");
        box.id = "pwdGate";
        box.style.cssText = "position:fixed;inset:0;z-index:1080;background:rgba(15,23,42,.55);display:flex;align-items:center;justify-content:center;padding:16px";
        box.innerHTML =
          '<div class="stx-card shadow" style="max-width:440px;width:100%"><div class="stx-card-body">' +
          `<h5 class="mb-2"><i class="bi bi-shield-lock"></i> ${required ? "首次登录请先修改默认口令" : "安全提示：仍在使用出厂默认口令"}</h5>` +
          `<p class="small text-muted mb-3">${required ? "当前账号使用出厂口令，修改完成后即可正常使用平台（此时其它操作会被暂时拦截）。" : "内置超管仍在使用 admin/admin123，建议立即修改；此提示不会影响当前操作。"}</p>` +
          '<div class="mb-2"><label class="stx-label small">原密码</label><input type="password" class="stx-input stx-input--sm" id="pgOld" autocomplete="current-password"></div>' +
          '<div class="mb-3"><label class="stx-label small">新密码（至少 6 位）</label><input type="password" class="stx-input stx-input--sm" id="pgNew" autocomplete="new-password"></div>' +
          '<div id="pgErr" class="small text-danger mb-2"></div>' +
          '<div class="d-flex gap-2 justify-content-end">' +
          (required ? "" : '<button type="button" class="stx-btn stx-btn--outline stx-btn--sm" id="pgSkip">稍后再说</button>') +
          '<button type="button" class="stx-btn stx-btn--sm" id="pgSave">修改密码</button>' +
          '</div></div></div>';
        document.body.appendChild(box);
        const close = () => box.remove();
        const skip = box.querySelector("#pgSkip");
        if (skip) skip.onclick = () => {
          sessionStorage.setItem("aidbmPwdGateSkipped", "1");
          close();
        };
        box.addEventListener("click", e => { if (e.target === box && !required) close(); });
        box.querySelector("#pgSave").onclick = async () => {
          const err = box.querySelector("#pgErr");
          const oldPassword = box.querySelector("#pgOld").value;
          const newPassword = box.querySelector("#pgNew").value;
          err.textContent = "";
          if (!oldPassword || !newPassword) { err.textContent = "请填写原密码与新密码"; return; }
          try {
            await api("POST", "/api/rbac/me/password",
              { old_password: oldPassword, new_password: newPassword });
            toast("密码已修改", "success");
            close();
            if (required) setTimeout(() => location.reload(), 400);
          } catch (e) {
            err.textContent = (e && e.message) || "修改失败";
          }
        };
      })
      .catch(() => {});
  })();

  // ---------------- 统一自动刷新（列表 / 定时任务数据） ----------------
  // 此前只有实时面板、监控等少数页面自带轮询；任务列表里的「下次执行」、
  // 备份记录、克隆/VDB 状态等定时数据必须手动点刷新才能看到变化。
  // 这里按 body[data-page] 注册各页的刷新函数，统一 30 秒刷新一次：
  //  - 页面切到后台（document.hidden）自动暂停，回来立即补一次；
  //  - 有弹窗打开时跳过，避免打断用户正在编辑的表单；
  //  - 右上角开关可随时关闭并记住选择（localStorage）。
  (function initAutoRefresh() {
    const LS_KEY = "aidbm-auto-refresh";
    const INTERVAL_MS = 30000;
    const TARGETS = {
      tasks: () => (typeof loadTasks === "function" ? loadTasks() : null),
      records: () => (typeof loadRecords === "function" ? loadRecords() : null),
      restore_records: () => (typeof loadRestores === "function" ? loadRestores() : null),
      // 克隆服务页已合并克隆库（VDB）列表：一次刷新两个表
      clone: () => {
        if (window.loadClones) window.loadClones();
        if (window.loadVdbs) window.loadVdbs();
      },
      vdb: () => (window.loadVdbs ? window.loadVdbs() : null),
      drills: () => (window.loadDrills ? window.loadDrills() : null),
      file_backup: () => (typeof loadFileTasks === "function" ? loadFileTasks() : null),
      // 数据对比页是 Preact 组件，自身导出 window.dcRefresh（任务+报告一起刷）
      "data-compare": () => (window.dcRefresh ? window.dcRefresh() : null),
    };
    const page = (document.body && document.body.dataset.page) || "";
    const refresh = TARGETS[page];
    const fab = document.getElementById("autoRefreshFab");
    if (!refresh || !fab) return;

    let enabled = localStorage.getItem(LS_KEY) !== "off";
    let timer = null;
    let lastAt = null;
    const labelEl = document.getElementById("autoRefreshLabel");

    function paint(spin) {
      fab.classList.toggle("is-off", !enabled);
      fab.classList.remove("d-none");
      if (labelEl) labelEl.textContent = enabled ? "自动刷新" : "已暂停";
      const when = lastAt ? "　上次 " + lastAt.toLocaleTimeString() : "";
      fab.title = enabled
        ? "自动刷新：开（每 30 秒，定时任务数据自动更新）" + when
        : "自动刷新：已关闭（点击开启）";
      if (spin) {
        fab.classList.remove("is-spin");
        void fab.offsetWidth;           // 强制重排以重启动画
        fab.classList.add("is-spin");
      }
    }

    function tick(manual) {
      if (!enabled && !manual) return;
      if (document.hidden) return;
      // 弹窗打开时不刷新：避免覆盖用户正在填写的表单/丢失勾选
      if (document.querySelector("dialog.stx-modal[open]")) return;
      try {
        const r = refresh();
        if (r && typeof r.catch === "function") r.catch(() => {});
      } catch (e) {
        console.warn("[auto-refresh] 刷新失败", e);
      }
      lastAt = new Date();
      paint(true);
    }

    function start() {
      stop();
      timer = setInterval(tick, INTERVAL_MS);
    }
    function stop() {
      if (timer) { clearInterval(timer); timer = null; }
    }

    fab.addEventListener("click", () => {
      enabled = !enabled;
      try { localStorage.setItem(LS_KEY, enabled ? "on" : "off"); } catch (e) { /* 隐私模式 */ }
      if (enabled) { start(); tick(true); } else { stop(); }
      paint(false);
      if (window.BKP && BKP.toast) {
        BKP.toast(enabled ? "已开启自动刷新（每 30 秒）" : "已关闭自动刷新", "secondary");
      }
    });

    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stop();
      } else if (enabled) {
        start();
        tick(true);                      // 回到前台立即补一次，避免看到陈旧数据
      }
    });

    paint(false);
    if (enabled) start();
  })();

})();
