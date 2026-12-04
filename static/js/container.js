/* 容器/K8s备份页（/container）：
 * 任务列表 + 恢复点（产物明细：镜像/命名卷/PVC）+ 精简的任务编辑弹窗。
 * 数据全部来自既有 API：/api/tasks?db_type=docker,k8s、/api/records?db_type=docker,k8s、
 * /api/container/records/<id>/manifest（产物 MANIFEST.json 解析）。 */
(function () {
  const $ = (id) => document.getElementById(id);
  const T = (s) => (window.T ? window.T(s) : s);
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const toast = (m, t) => { try { if (window.BKP && BKP.toast) BKP.toast(m, t || "info"); } catch (e) {} };
  const size = (n) => { try { return BKP.humanSize ? BKP.humanSize(n || 0) : ((n || 0) + " B"); } catch (e) { return (n || 0) + " B"; } };
  const tm = (v) => { try { return BKP.fmtTime ? BKP.fmtTime(v) : (v || "-"); } catch (e) { return v || "-"; } };
  const dur = (v) => { try { return BKP.fmtDuration ? BKP.fmtDuration(v) : (v || "-"); } catch (e) { return v || "-"; } };

  let TASKS = [], RECORDS = [], HOSTS = [];
  const TYPE_LABEL = { docker: "Docker", k8s: "Kubernetes" };

  async function api(path, opt) {
    const r = await fetch(path, Object.assign({ credentials: "same-origin", headers: { "Content-Type": "application/json" } }, opt || {}));
    let d = {};
    try { d = await r.json(); } catch (e) { /* 非 JSON（下载类）忽略 */ }
    if (!r.ok || d.ok === false) throw Error(d.error || T("请求失败（HTTP ") + r.status + "）");
    return d;
  }
  const listOf = (d) => (Array.isArray(d) ? d : (d.items || d.data || []));

  function badge(s) {
    if (s === "running") return '<span class="stx-badge stx-badge--outline">' + T("执行中") + "</span>";
    if (s === "success") return '<span class="stx-badge stx-badge--success-outline">' + T("成功") + "</span>";
    if (s === "failed") return '<span class="stx-badge stx-badge--outline">' + T("失败") + "</span>";
    if (s === "never") return '<span class="stx-badge stx-badge--outline">' + T("未执行") + "</span>";
    return '<span class="stx-badge stx-badge--outline">' + esc(s || "-") + "</span>";
  }

  function schedText(t) {
    if ((t.schedule_type || "") === "cron") return "cron: " + esc(t.cron_expr || "-");
    if ((t.schedule_type || "") === "manual") return T("仅手动");
    return T("每") + " " + esc(t.interval_minutes || "-") + " " + T("分钟");
  }

  function extraOf(t) {
    let eo = t && t.extra_options;
    if (typeof eo === "string") { try { eo = JSON.parse(eo); } catch (e) { eo = {}; } }
    return eo && typeof eo === "object" ? eo : {};
  }

  function renderKpi() {
    const enabled = TASKS.filter((t) => Number(t.enabled) === 1).length;
    const ok = RECORDS.filter((r) => r.status === "success").length;
    const failed = RECORDS.filter((r) => r.status === "failed").length;
    const last = RECORDS.find((r) => r.status === "success");
    const cards = [
      ["保护任务", TASKS.length, "bi-boxes"],
      ["已启用", enabled, "bi-toggle-on"],
      ["恢复点", RECORDS.length, "bi-clock-history"],
      ["成功 / 失败", ok + " / " + failed, "bi-check2-square"],
      ["最近成功", last ? tm(last.started_at) : "-", "bi-calendar-check"],
    ];
    $("ctKpi").innerHTML = cards.map((c) =>
      '<div class="col"><div class="page-card p-2 text-center"><div class="text-muted small">' + esc(T(c[0])) +
      '</div><div class="fw-bold"><i class="bi ' + c[2] + ' me-1"></i>' + esc(c[1]) + "</div></div></div>").join("");
  }

  function renderTasks() {
    $("ctTaskCount").textContent = TASKS.length + " " + T("个任务");
    if (!TASKS.length) {
      $("ctTasks").innerHTML = '<tr><td colspan="9" class="text-center text-muted py-4">' +
        T("暂无容器化负载任务，点右上角「新建任务」开始") + "</td></tr>";
      return;
    }
    $("ctTasks").innerHTML = TASKS.map((t, i) => {
      const running = t._running || t.last_status === "running";
      return "<tr>" +
        "<td>" + (i + 1) + "</td>" +
        "<td>" + esc(t.name) + '<div class="small text-muted">' + esc(t.biz_label || "-") + "</div></td>" +
        '<td><span class="stx-badge stx-badge--outline">' + esc(TYPE_LABEL[t.db_type] || t.db_type) + "</span></td>" +
        '<td><code class="small">' + esc(t.host || "-") + ":" + esc(t.port || "-") + "</code></td>" +
        "<td>" + esc(t.db_name || T("全部运行中容器")) + "</td>" +
        '<td class="small">' + schedText(t) + "</td>" +
        "<td>" + (Number(t.enabled) === 1 ? badge(t.last_status || "never") : '<span class="stx-badge stx-badge--outline">' + T("已停用") + "</span>") + "</td>" +
        '<td class="small">' + esc(t.last_success_at ? tm(t.last_success_at) : "-") + "</td>" +
        '<td><div class="btn-row"><button class="btn-row btn-row-primary" onclick="ctRun(' + t.id + ')"' + (running ? " disabled" : "") + '><i class="bi bi-play-circle"></i> ' + T("立即备份") + "</button>" +
        '<button class="btn-row" onclick="ctEdit(' + t.id + ')"><i class="bi bi-pencil"></i> ' + T("编辑") + "</button>" +
        '<button class="btn-row btn-row-danger" onclick="ctDel(' + t.id + ')"><i class="bi bi-trash"></i> ' + T("删除") + "</button></div></td>" +
        "</tr>";
    }).join("");
  }

  function renderRecords() {
    // 恢复点表已统一到「备份记录」页（2026-12-04 用户要求），本页不再渲染；
    // 元素不存在时直接返回，避免写 null 打断后续初始化。
    if (!$("ctRps")) return;
    const _cnt = $("ctRpCount");
    if (_cnt) _cnt.textContent = RECORDS.length + " " + T("个恢复点");
    if (!RECORDS.length) {
      $("ctRps").innerHTML = '<tr><td colspan="9" class="text-center text-muted py-4">' +
        T("暂无恢复点：先执行一次备份") + "</td></tr>";
      return;
    }
    $("ctRps").innerHTML = RECORDS.map((r, i) =>
      "<tr>" +
      "<td>" + (i + 1) + "</td>" +
      "<td>" + esc(r.task_name || ("任务 " + r.task_id)) + "</td>" +
      '<td><span class="stx-badge stx-badge--outline">' + esc(TYPE_LABEL[r.db_type] || r.db_type) + "</span></td>" +
      '<td class="small">' + esc(r.db_name || "-") + "</td>" +
      '<td class="small">' + esc(tm(r.started_at)) + "</td>" +
      '<td class="small">' + esc(dur(r.duration_sec)) + "</td>" +
      '<td class="small">' + esc(r.size_human || size(r.size_bytes)) + "</td>" +
      "<td>" + badge(r.status) + "</td>" +
      '<td><div class="btn-row">' +
      (r.status === "success"
        ? '<button class="btn-row" onclick="ctManifest(' + r.id + ')"><i class="bi bi-list-ul"></i> ' + T("明细") + "</button>" +
          '<button class="btn-row btn-row-primary" onclick="ctRestore(' + r.id + ')"><i class="bi bi-arrow-counterclockwise"></i> ' + T("恢复") + "</button>" +
          '<a class="btn-row" href="/api/records/' + r.id + '/download"><i class="bi bi-download"></i> ' + T("下载") + "</a>"
        : '<span class="text-muted small">-</span>') +
      "</div></td></tr>").join("");
  }

  async function loadAll() {
    try {
      const [t, r, h] = await Promise.all([
        api("/api/tasks?db_type=docker,k8s"),
        api("/api/records?db_type=docker,k8s&limit=200"),
        api("/api/hosts").catch(() => []),
      ]);
      TASKS = listOf(t); RECORDS = listOf(r); HOSTS = listOf(h);
      renderKpi(); renderTasks(); renderRecords(); fillHosts();
    } catch (e) {
      toast(String(e.message || e), "danger");
    }
  }

  function fillHosts() {
    const sel = $("ctHostSel");
    if (!sel || sel._filled) return;
    sel.innerHTML = '<option value="">' + T("手工填写连接地址") + "</option>" +
      HOSTS.map((h) => '<option value="' + h.id + '">' + esc(h.name) + "（" + esc(h.host_key || "") + "）</option>").join("");
    sel._filled = true;
  }

  function syncObjHint() {
    const t = $("ctType").value;
    $("ctObj").placeholder = t === "docker" ? "nginx,redis" : "default,prod";
    $("ctObjHint").textContent = t === "docker"
      ? T("容器名，逗号分隔；留空 = 该宿主机上全部运行中的容器")
      : T("命名空间，逗号分隔；留空 = 无法确定目标，请显式填写");
    $("ctSaveImage").closest(".stx-check, .form-check").style.display = t === "docker" ? "" : "none";
    $("ctStopFirst").closest(".stx-check, .form-check").style.display = t === "docker" ? "" : "none";
    $("ctPvcData").closest(".stx-check, .form-check").style.display = t === "k8s" ? "" : "none";
  }

  function openTask(task) {
    const eo = extraOf(task || {});
    $("ctId").value = task ? task.id : "";
    $("ctTaskTitle").textContent = task ? T("编辑容器备份任务") : T("新建容器备份任务");
    $("ctName").value = task ? (task.name || "") : "";
    $("ctBiz").value = task ? (task.biz_system || "") : "";
    $("ctType").value = task ? (task.db_type || "docker") : "docker";
    $("ctHostSel").value = eo.ssh_host_id ? String(eo.ssh_host_id) : "";
    $("ctHost").value = task ? (task.host || "") : "";
    $("ctPort").value = task ? (task.port || 22) : 22;
    $("ctUser").value = task ? (task.username || "root") : "root";
    $("ctPass").value = "";
    $("ctObj").value = task ? (task.db_name || "") : "";
    $("ctSched").value = task ? (task.schedule_type || "interval") : "interval";
    $("ctInterval").value = task ? (task.interval_minutes || 1440) : 1440;
    $("ctCron").value = task ? (task.cron_expr || "") : "";
    $("ctRetention").value = task ? (task.retention_days || 30) : 30;
    $("ctEnabled").checked = task ? Number(task.enabled) === 1 : true;
    $("ctSaveImage").checked = eo.docker_save_image === undefined ? true : !!eo.docker_save_image;
    $("ctStopFirst").checked = !!eo.docker_stop_during_backup;
    $("ctPvcData").checked = eo.k8s_pvc_data === undefined ? true : !!eo.k8s_pvc_data;
    $("ctKubeconfig").value = eo.k8s_kubeconfig || "";
    syncObjHint();
    STX.modal($("ctTaskModal")).show();
  }

  function collect() {
    const type = $("ctType").value;
    const eo = {};
    if (type === "docker") {
      eo.docker_save_image = $("ctSaveImage").checked;
      eo.docker_stop_during_backup = $("ctStopFirst").checked;
    } else {
      eo.k8s_pvc_data = $("ctPvcData").checked;
      if ($("ctKubeconfig").value.trim()) eo.k8s_kubeconfig = $("ctKubeconfig").value.trim();
    }
    const hid = $("ctHostSel").value;
    if (hid) eo.ssh_host_id = Number(hid);
    const sched = $("ctSched").value;
    const body = {
      name: $("ctName").value.trim(),
      biz_system: $("ctBiz").value.trim(),
      db_type: type,
      backup_type: "full",
      backup_mode: type,
      host: $("ctHost").value.trim(),
      port: Number($("ctPort").value || 22),
      username: $("ctUser").value.trim(),
      db_name: $("ctObj").value.trim(),
      schedule_type: sched,
      enabled: $("ctEnabled").checked ? 1 : 0,
      retention_days: Number($("ctRetention").value || 0),
      extra_options: eo,
    };
    if (sched === "interval") body.interval_minutes = Number($("ctInterval").value || 1440);
    if (sched === "cron") body.cron_expr = $("ctCron").value.trim();
    if ($("ctPass").value) body.password = $("ctPass").value;
    else if (!$("ctId").value) body.password = "";
    return body;
  }

  async function save() {
    const body = collect();
    if (!body.name) { toast(T("任务名称必填"), "warning"); return; }
    if (!body.biz_system) { toast(T("业务系统必填"), "warning"); return; }
    if (!body.host && !($("ctHostSel").value)) { toast(T("请填写主机地址或选择纳管主机"), "warning"); return; }
    try {
      const id = $("ctId").value;
      if (id) await api("/api/tasks/" + id, { method: "PUT", body: JSON.stringify(body) });
      else await api("/api/tasks", { method: "POST", body: JSON.stringify(body) });
      toast(T("已保存"), "success");
      STX.modal($("ctTaskModal")).close();
      await loadAll();
    } catch (e) { toast(String(e.message || e), "danger"); }
  }

  window.ctRun = async (id) => {
    try {
      const r = await api("/api/tasks/" + id + "/run", { method: "POST", body: JSON.stringify({ async: true }) });
      toast(T("已触发备份") + (r && r.message ? "：" + r.message : ""), "success");
      setTimeout(loadAll, 3000);
    } catch (e) { toast(String(e.message || e), "danger"); }
  };

  window.ctEdit = (id) => {
    const t = TASKS.find((x) => Number(x.id) === Number(id));
    if (!t) return;
    // 列表接口不含密码；编辑时密码留空 = 不修改
    openTask(t);
  };

  window.ctDel = async (id) => {
    if (!confirm(T("确认删除该备份任务？其备份记录会一并删除。"))) return;
    try {
      await api("/api/tasks/" + id, { method: "DELETE", body: JSON.stringify({}) });
      toast(T("已删除"), "success");
      await loadAll();
    } catch (e) { toast(String(e.message || e), "danger"); }
  };

  window.ctRestore = (recordId) => { window.location.href = "/restore?record=" + recordId; };

  window.ctManifest = async (recordId) => {
    const body = $("ctManifestBody");
    body.innerHTML = '<div class="text-muted">' + T("解析产物的 MANIFEST.json 与成员清单…") + "</div>";
    STX.modal($("ctManifestModal")).show();
    try {
      const d = await api("/api/container/records/" + recordId + "/manifest");
      const m = d.manifest || {};
      const kv = [
        ["类型", TYPE_LABEL[d.db_type] || d.db_type],
        ["产物", d.path],
        ["产物大小", d.size_human],
        ["成员数", d.members + (d.members_truncated ? T("（已截断）") : "")],
        ["清单版本", m.manifest_version || "-"],
        ["创建时间", m.created_at || "-"],
        ["备份对象", (m.targets || []).join(", ") || "-"],
      ];
      let html = '<table class="stx-table stx-table--compact mb-3"><tbody>' +
        kv.map((x) => '<tr><th style="width:120px">' + esc(x[0]) + "</th><td>" + esc(x[1]) + "</td></tr>").join("") +
        "</tbody></table>";
      const opt = m.options || {};
      if (d.db_type === "docker") {
        html += '<h6>' + T("镜像") + "（" + (d.images || []).length + "）</h6>" + tbl(d.images, ["name", "files", "bytes_human"]);
        html += '<h6 class="mt-3">' + T("命名卷") + "（" + (d.volumes || []).length + "）</h6>" + tbl(d.volumes, ["name", "files", "bytes_human"]);
        html += '<h6 class="mt-3">' + T("容器配置") + "（" + (d.containers || []).length + "）</h6>" + tbl(d.containers, ["name", "files", "bytes_human"]);
        html += '<div class="small text-muted mt-2">' + T("一致性") + "：" + esc(m.consistency === "stopped" ? T("停容器拷贝") : T("运行中文件级拷贝")) +
          " · " + T("保存镜像") + "：" + (opt.save_image ? T("是") : T("否")) + "</div>";
        if ((d.image_refs || []).length) {
          html += '<div class="small text-muted">' + T("镜像引用") + "：" + esc(d.image_refs.join(", ")) + "</div>";
        }
      } else {
        html += '<h6>' + T("命名空间") + "（" + (d.namespaces || []).length + "）</h6>" + tbl(d.namespaces, ["name"]);
        html += '<h6 class="mt-3">' + T("PVC 数据") + "（" + (d.pvc_details || []).length + "）</h6>" +
          tbl(d.pvc_details, ["namespace", "name", "files", "bytes_human"]);
        if ((d.skipped || []).length) {
          html += '<h6 class="mt-3">' + T("未打包的 PVC（需有 Pod 挂载）") + "</h6><pre class=\"small bg-light p-2\" style=\"max-height:200px;overflow:auto\">" +
            esc(d.skipped.join("\n")) + "</pre>";
        }
      }
      body.innerHTML = html;
    } catch (e) {
      body.innerHTML = '<div class="stx-alert stx-alert--danger mb-0">' + esc(String(e.message || e)) + "</div>";
    }
  };

  function tbl(rows, cols) {
    if (!rows || !rows.length) return '<div class="text-muted small">' + T("无") + "</div>";
    const head = { name: T("名称"), files: T("文件数"), bytes_human: T("大小"), namespace: T("命名空间") };
    return '<div class="table-responsive"><table class="stx-table stx-table--compact mb-0"><thead><tr>' +
      cols.map((c) => "<th>" + esc(head[c] || c) + "</th>").join("") + "</tr></thead><tbody>" +
      rows.map((r) => "<tr>" + cols.map((c) => "<td>" + esc(r[c] == null ? "-" : r[c]) + "</td>").join("") + "</tr>").join("") +
      "</tbody></table></div>";
  }

  document.addEventListener("DOMContentLoaded", () => {
    $("ctRefresh").onclick = loadAll;
    $("ctNew").onclick = () => openTask(null);
    $("ctSave").onclick = save;
    $("ctType").onchange = syncObjHint;
    $("ctHostSel").onchange = () => {
      const h = HOSTS.find((x) => String(x.id) === $("ctHostSel").value);
      if (h) {
        const hk = String(h.host_key || "");
        const m = hk.match(/@([^:]+)(?::(\d+))?/);
        if (m) { $("ctHost").value = m[1]; $("ctPort").value = m[2] || 22; }
        if (hk.split("@")[0]) $("ctUser").value = hk.split("@")[0];
      }
    };
    loadAll().then(() => {
      // 深链：/container?record=<id> —— 从「备份记录」页点「明细」进来时直接打开产物清单
      const want = Number(new URLSearchParams(location.search).get("record") || 0);
      if (want) window.ctManifest(want);
    });
  });
})();
