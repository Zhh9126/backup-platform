/* SQL 导出页（/sql-export）：连接来源 + 只读 SQL/整表导出 + 产物下载。 */
(function () {
  const $ = (id) => document.getElementById(id);
  const T = (s) => (window.T ? window.T(s) : s);
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const toast = (m, t) => { try { if (window.BKP && BKP.toast) BKP.toast(m, t || "info"); } catch (e) {} };
  let TASKS = [];

  async function api(path, opt) {
    const r = await fetch(path, Object.assign({ credentials: "same-origin", headers: { "Content-Type": "application/json" } }, opt || {}));
    let d = {};
    try { d = await r.json(); } catch (e) {}
    if (!r.ok || d.ok === false) throw Error(d.error || T("请求失败（HTTP ") + r.status + "）");
    return d;
  }
  const listOf = (d) => (Array.isArray(d) ? d : (d.items || d.data || []));

  async function loadDbTypes() {
    let types = [];
    try {
      const st = await api("/api/jdbc/status");
      types = (st && st.db_types) || (st && st.native && Object.keys(st.native.drivers || {})) || [];
    } catch (e) { types = []; }
    if (!types.length) types = ["mysql", "mariadb", "postgresql", "kingbase", "opengauss", "oracle", "dameng"];
    $("seDbType").innerHTML = types.map((t) => '<option value="' + esc(t) + '">' + esc(t) + "</option>").join("");
    fillPort();
  }

  function fillPort() {
    const d = { mysql: 3306, mariadb: 3306, postgresql: 5432, kingbase: 54321,
      opengauss: 26000, panwei: 12800, oracle: 1521, dameng: 5236,
      highgo: 5866, uxdb: 5432, tidb: 4000, oceanbase: 2881 }[$("seDbType").value];
    if (d && !$("sePort").value) $("sePort").value = d;
  }

  async function loadTasks() {
    try {
      const d = await api("/api/tasks?db_type_exclude=file,vm,object_storage,synology,docker,k8s");
      TASKS = listOf(d);
      $("seTask").innerHTML = '<option value="">' + T("请选择任务") + "</option>" +
        TASKS.map((t) => '<option value="' + t.id + '">' + esc(t.name) + "（" + esc(t.db_type) + " " + esc(t.host || "") + "）</option>").join("");
    } catch (e) { /* 任务列表失败不阻塞手工模式 */ }
  }

  function syncVisibility() {
    const src = $("seSource").value;
    $("seTaskWrap").style.display = src === "task" ? "" : "none";
    $("seManualFields").style.display = src === "manual" ? "" : "none";
    const mode = $("seMode").value;
    $("seSqlWrap").style.display = mode === "sql" ? "" : "none";
    $("seTableWrap").style.display = mode === "table" ? "" : "none";
  }

  async function run() {
    const src = $("seSource").value;
    const body = {
      mode: $("seMode").value,
      fmt: $("seFmt").value,
      batch_size: Number($("seBatch").value || 1000),
      max_rows: Number($("seMaxRows").value || 0),
      compress: $("seCompress").checked,
    };
    if (src === "task") {
      body.task_id = Number($("seTask").value || 0);
      if (!body.task_id) { toast(T("请选择备份任务"), "warning"); return; }
    } else {
      body.db_type = $("seDbType").value;
      body.host = $("seHost").value.trim();
      body.port = Number($("sePort").value || 0);
      body.db = $("seDb").value.trim();
      body.username = $("seUser").value.trim();
      body.password = $("sePass").value;
      if (!body.host) { toast(T("请填写主机地址"), "warning"); return; }
    }
    // 表名始终可见：整表导出必填；SQL 格式（INSERT 语句）也必须给目标表
    body.table = ($("seTable").value || "").trim();
    if (body.mode === "sql") {
      body.sql = $("seSql").value.trim();
      if (!body.sql) { toast(T("请填写 SQL"), "warning"); return; }
    } else {
      body.schema = $("seSchema").value.trim();
      body.where = $("seWhere").value.trim();
      const cols = $("seColumns").value.trim();
      body.columns = cols ? cols.split(",").map((x) => x.trim()).filter(Boolean) : null;
      if (!body.table) { toast(T("请填写表名"), "warning"); return; }
    }
    if (body.fmt === "sql" && !body.table) {
      // 不再用 "query" 兜底（会产出 INSERT INTO "query" 这种无法回放的产物）
      toast(T("SQL 格式需要目标表名（决定 INSERT INTO 哪张表）"), "warning");
      return;
    }
    $("seHint").textContent = T("导出中（大结果集会持续一段时间，请勿关闭页面）…");
    $("seRun").disabled = true;
    try {
      const r = await api("/api/sql-export", { method: "POST", body: JSON.stringify(body) });
      renderResult(r);
      toast(T("导出完成：") + (r.rows || 0) + " " + T("行"), "success");
      await loadList();
    } catch (e) {
      $("seResultCard").style.display = "";
      $("seResult").innerHTML = '<div class="stx-alert stx-alert--danger mb-0">' + esc(String(e.message || e)) + "</div>";
      toast(String(e.message || e), "danger");
    } finally {
      $("seRun").disabled = false;
      $("seHint").textContent = "";
    }
  }

  function renderResult(r) {
    $("seResultCard").style.display = "";
    const cols = (r.columns || []).join(", ");
    $("seResult").innerHTML =
      '<div class="row g-2 mb-2">' +
      '<div class="col-md-2"><div class="text-muted small">' + T("行数") + '</div><div class="fw-bold">' + esc(r.rows) + "</div></div>" +
      '<div class="col-md-2"><div class="text-muted small">' + T("大小") + '</div><div class="fw-bold">' + esc(r.size_human) + "</div></div>" +
      '<div class="col-md-2"><div class="text-muted small">' + T("耗时") + '</div><div class="fw-bold">' + esc(r.elapsed_sec) + "s</div></div>" +
      '<div class="col-md-2"><div class="text-muted small">' + T("批数") + '</div><div class="fw-bold">' + esc(r.batches) + "</div></div>" +
      '<div class="col-md-2"><div class="text-muted small">' + T("服务端游标") + '</div><div class="fw-bold">' + (r.server_side ? T("是") : T("否（已降级）")) + "</div></div>" +
      '<div class="col-md-2"><div class="text-muted small">' + T("截断") + '</div><div class="fw-bold">' + (r.truncated ? T("是") : T("否")) + "</div></div>" +
      "</div>" +
      '<div class="small text-muted mb-2">' + T("列") + "：" + esc(cols || "-") + "</div>" +
      '<a class="stx-btn stx-btn--sm" href="' + esc(r.download_url) + '"><i class="bi bi-download me-1"></i>' + T("下载产物") + "</a>" +
      ' <code class="small ms-2">' + esc(r.name) + "</code>";
  }

  async function loadList() {
    try {
      const d = await api("/api/sql-export/list?limit=50");
      $("seRoot").textContent = d.root || "";
      const rows = d.items || [];
      if (!rows.length) {
        $("seList").innerHTML = '<tr><td colspan="5" class="text-center text-muted py-3">' + T("暂无导出产物") + "</td></tr>";
        return;
      }
      $("seList").innerHTML = rows.map((x, i) =>
        "<tr><td>" + (i + 1) + "</td><td><code class=\"small\">" + esc(x.name) + "</code></td>" +
        "<td>" + esc(x.size_human) + "</td><td class=\"small\">" + esc(x.created_at) + "</td>" +
        '<td><div class="btn-row"><a class="btn-row" href="' + esc(x.download_url) + '"><i class="bi bi-download"></i> ' + T("下载") + "</a>" +
        '<button class="btn-row btn-row-danger" onclick="seDel(\'' + esc(x.name) + '\')"><i class="bi bi-trash"></i> ' + T("删除") + "</button></div></td></tr>").join("");
    } catch (e) { toast(String(e.message || e), "danger"); }
  }

  window.seDel = async (name) => {
    if (!confirm(T("确认删除该导出产物？"))) return;
    try {
      await api("/api/sql-export/" + encodeURIComponent(name), { method: "DELETE" });
      toast(T("已删除"), "success");
      await loadList();
    } catch (e) { toast(String(e.message || e), "danger"); }
  };

  document.addEventListener("DOMContentLoaded", async () => {
    $("seSource").onchange = syncVisibility;
    $("seMode").onchange = syncVisibility;
    $("seDbType").onchange = () => { $("sePort").value = ""; fillPort(); };
    $("seRun").onclick = run;
    $("seRefresh").onclick = loadList;
    $("seTask").onchange = () => {
      const t = TASKS.find((x) => String(x.id) === $("seTask").value);
      if (t) $("seHint").textContent = t.db_type + " · " + (t.host || "") + " · " + (t.db_name || T("全部库"));
    };
    await loadDbTypes();
    await Promise.all([loadTasks(), loadList()]);
    syncVisibility();
  });
})();
