/* silog 日志分析对接（2026-11-29）
 *
 * 页面职责：
 *  - 配置 silog 地址/索引前缀/外送开关与间隔；
 *  - 连通自检、立即外送、历史回补；
 *  - 展示 silog 侧的分析结果（级别分布 / Top 来源 / 24h 趋势 / 最近日志）；
 *  - 展示「谁在拉取 AIDBM 日志」（Token 维度审计）与 silog 侧采集任务。
 *
 * 数据面：silog 通过 HTTP 拉 AIDBM 的 GET /api/v1/logs（Token 水位续传）；
 * 本页外送是反方向兜底通道（AIDBM → 分析存储），保证分析视图立刻有数据。
 */
(function () {
  "use strict";

  var SLG = {};

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/&/g, "&amp;")
      .replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }
  function toast(msg, kind) {
    if (window.BKP && BKP.toast) BKP.toast(msg, kind || "success");
    else if (kind === "danger") alert(msg);
  }
  function api(method, url, body) {
    if (window.BKP && BKP.api) return BKP.api(method, url, body);
    return fetch(url, {
      method: method, credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) { return r.json(); });
  }

  SLG.load = async function () {
    try {
      var c = await api("GET", "/api/silog/config");
      if ($("slgEndpoint")) $("slgEndpoint").value = c.base_url || c.endpoint || "";
      if ($("slgEs")) $("slgEs").value = c.es_endpoint || "";
      if ($("slgPrefix")) $("slgPrefix").value = c.index_prefix || "";
      if ($("slgInterval")) $("slgInterval").value = c.interval_min || 5;
      if ($("slgBatch")) $("slgBatch").value = c.batch || 2000;
      if ($("slgEnabled")) $("slgEnabled").checked = !!c.enabled;
      var st = $("silogState");
      if (st) {
        st.textContent = c.enabled ? "外送已开启" : "外送已关闭";
        st.className = "badge ms-1 " + (c.enabled ? "bg-success" : "bg-secondary");
      }
      var hint = $("slgHint");
      if (hint) {
        hint.innerHTML = "外送水位（system_logs.id）：<code>" + esc(c.watermark || 0) +
          "</code>　silog 侧通过 <code>GET /api/v1/logs</code>（Bearer 令牌）拉取，" +
          "AIDBM 按令牌水位自动续传。";
      }
    } catch (e) { /* 未配置时忽略 */ }
    await SLG.probe(true);
    await SLG.stats();
    await SLG.audit();
    await SLG.tasks();
  };

  SLG.probe = async function (silent) {
    try {
      var r = await api("POST", "/api/silog/probe", {});
      var hint = $("slgHint");
      if (!r.ok) {
        if (!silent) toast("连接失败：" + (r.error || ""), "danger");
        if (hint) {
          hint.innerHTML = '<span class="text-danger">连不上分析存储：' +
            esc(r.error || "") + "</span>";
        }
        return;
      }
      if (hint) {
        var si = r.silog || {};
        var tasks = si.aidbm_tasks || [];
        var tk = tasks.length
          ? ("已配 <b>" + tasks.length + "</b> 个采集任务，累计入库 <b>" +
             esc(si.aidbm_collected || 0) + "</b> 行" +
             (si.pulling ? "（正在拉取）" : "（已停用）"))
          : '<span class="text-warning">SILOG 里还没有指向本平台的 HTTP 采集任务</span>';
        var es = r.es
          ? ("　外送存储：" + (r.es.ok ? ("ES " + esc(r.es.version || "") + " / " +
             esc(r.es.docs || 0) + " 条") : ('<span class="text-danger">不可用</span>')))
          : "";
        hint.innerHTML = "已连接 SILOG：<b>" + esc(r.base_url || "") + "</b>　" + tk + es;
      }
      if (!silent) toast("连接正常（" + (r.cluster || "") + "）");
    } catch (e) {
      if (!silent) toast("自检失败：" + (e.message || e), "danger");
    }
  };

  SLG.save = async function () {
    var body = {
      base_url: ($("slgEndpoint") || {}).value || "",
      es_endpoint: ($("slgEs") || {}).value || "",
      index_prefix: ($("slgPrefix") || {}).value || "",
      interval_min: Number(($("slgInterval") || {}).value || 5),
      batch: Number(($("slgBatch") || {}).value || 2000),
      enabled: !!($("slgEnabled") || {}).checked
    };
    try {
      await api("POST", "/api/silog/config", body);
      toast("silog 配置已保存");
      await SLG.load();
    } catch (e) {
      toast("保存失败：" + (e.message || e), "danger");
    }
  };

  SLG.ship = async function () {
    try {
      var r = await api("POST", "/api/silog/ship", {});
      toast(r.ok ? (r.message || "外送完成") : ("外送失败：" + (r.error || "")),
        r.ok ? "success" : "danger");
      await SLG.load();
    } catch (e) {
      toast("外送失败：" + (e.message || e), "danger");
    }
  };

  SLG.backfill = async function () {
    if (!confirm("历史回补会连续推送若干批日志，可能较慢。继续？")) return;
    try {
      var r = await api("POST", "/api/silog/backfill", { batches: 20 });
      toast(r.message || "回补完成", r.ok ? "success" : "danger");
      await SLG.load();
    } catch (e) {
      toast("回补失败：" + (e.message || e), "danger");
    }
  };

  SLG.stats = async function () {
    try {
      var s = await api("GET", "/api/silog/stats?hours=24");
      if (!s.ok) {
        if ($("slgKpi")) {
          $("slgKpi").innerHTML = '<div class="col-12 small text-danger">分析不可用：' +
            esc(s.error || "") + "</div>";
        }
        return;
      }
      var err = (s.levels || []).filter(function (x) { return x.level === "ERROR"; })[0];
      if ($("slgKpi")) {
        $("slgKpi").innerHTML =
          '<div class="col-md-3"><div class="border rounded p-2"><div class="small text-muted">近 24h 日志</div>' +
          '<div class="fs-5 fw-bold">' + esc(s.total) + "</div></div></div>" +
          '<div class="col-md-3"><div class="border rounded p-2"><div class="small text-muted">ERROR</div>' +
          '<div class="fs-5 fw-bold text-danger">' + esc(err ? err.count : 0) + "</div></div></div>" +
          '<div class="col-md-3"><div class="border rounded p-2"><div class="small text-muted">来源数</div>' +
          '<div class="fs-5 fw-bold">' + esc((s.sources || []).length) + "</div></div></div>" +
          '<div class="col-md-3"><div class="border rounded p-2"><div class="small text-muted">趋势点</div>' +
          '<div class="fs-5 fw-bold">' + esc((s.trend || []).length) + "</div></div></div>";
      }
      if ($("slgLevels")) {
        $("slgLevels").innerHTML = (s.levels || []).map(function (x) {
          var cls = x.level === "ERROR" ? "bg-danger" : x.level === "WARNING"
            ? "bg-warning" : "bg-secondary";
          var pct = s.total ? Math.round(x.count * 100 / s.total) : 0;
          return '<div class="d-flex align-items-center gap-2 mb-1">' +
            '<span class="stx-badge ' + cls + '" style="width:74px">' + esc(x.level) + "</span>" +
            '<div class="progress flex-grow-1" style="height:8px"><div class="progress-bar ' +
            cls + '" style="width:' + pct + '%"></div></div>' +
            "<span>" + esc(x.count) + "</span></div>";
        }).join("") || '<span class="text-muted">暂无数据</span>';
      }
      if ($("slgSources")) {
        $("slgSources").innerHTML = (s.sources || []).slice(0, 6).map(function (x) {
          return '<div class="d-flex justify-content-between"><span class="text-truncate">' +
            esc(x.source) + "</span><span class='text-muted'>" + esc(x.count) + "</span></div>";
        }).join("") || '<span class="text-muted">暂无数据</span>';
      }
      if ($("slgTrend")) {
        var max = 1;
        (s.trend || []).forEach(function (b) { if (b.count > max) max = b.count; });
        $("slgTrend").innerHTML = (s.trend || []).slice(-24).map(function (b) {
          var h = Math.max(2, Math.round((b.count / max) * 66));
          return '<div class="bg-primary rounded-top" style="width:10px;height:' + h +
            'px" title="' + esc(b.ts) + "：" + esc(b.count) + ' 条"></div>';
        }).join("") || '<span class="text-muted small">暂无数据</span>';
      }
      if ($("slgRecent")) {
        $("slgRecent").innerHTML = (s.recent || []).slice(0, 10).map(function (x) {
          return '<tr><td class="small text-muted" style="width:130px">' +
            esc((x.ts || "").replace("T", " ").slice(0, 19)) + "</td>" +
            '<td class="small" style="width:70px">' + esc(x.level) + "</td>" +
            '<td class="small text-truncate">' + esc(x.message) + "</td></tr>";
        }).join("") || '<tr><td class="small text-muted">暂无数据</td></tr>';
      }
    } catch (e) { /* 分析失败不影响配置 */ }
  };

  SLG.audit = async function () {
    var tb = $("slgAudit");
    if (!tb) return;
    try {
      var r = await api("GET", "/api/silog/pull-audit?limit=20");
      var items = r.items || [];
      tb.innerHTML = items.length ? items.map(function (x) {
        return "<tr><td class='small'>" + esc(x.token_name || x.token_id) +
          "</td><td class='small'>" + esc(x.count) + "</td>" +
          "<td class='small text-muted'>" + esc((x.since || "") + "→" +
            (x.next_since || "")) + "</td>" +
          "<td class='small'>" + esc(x.created_at) + "</td>" +
          "<td class='small text-truncate' style='max-width:220px'>" +
          esc(x.client || "-") + "</td></tr>";
      }).join("") : '<tr><td colspan="5" class="small text-muted">还没有外部系统来拉取日志</td></tr>';
    } catch (e) { /* 忽略 */ }
  };

  // silog 侧采集任务巡检（确认「AIDBM 日志」任务在跑）
  SLG.tasks = async function () {
    var box = $("slgTasks");
    if (!box) return;
    try {
      var r = await api("GET", "/api/silog/tasks");
      if (!r.ok) {
        box.innerHTML = '<span class="text-warning">silog 服务未就绪：' +
          esc(r.error || "") + "</span>";
        return;
      }
      var list = r.aidbm_tasks || [];
      var a = r.analysis || {};
      var head = list.length ? list.map(function (t) {
        var ok = Number(t.total_collect_lines || 0) > 0;
        return '<div class="d-flex justify-content-between align-items-center">' +
          '<span class="text-truncate">任务 ' + esc(t.id) + " · " + esc(t.task_name) +
          '　<span class="text-muted font-monospace" style="font-size:.72rem">' +
          esc(t.http_url) + "</span></span>" +
          '<span class="stx-badge ' + (ok ?"bg-success" : "bg-secondary") + '">已入库 ' +
          esc(t.total_collect_lines || 0) + " 行</span></div>";
      }).join("") : '<span class="text-muted">silog 侧还没有指向 AIDBM 的 HTTP 采集任务</span>';

      var ana = "";
      if (a && a.ok) {
        var lv = (a.levels || []).map(function (x) {
          var cls = x.level === "ERROR" ? "bg-danger" : x.level === "WARNING"
            ? "bg-warning" : "bg-secondary";
          return '<span class="stx-badge ' + cls + ' me-1">' + esc(x.level) + " " +
            esc(x.count) + "</span>";
        }).join("");
        ana = '<div class="mt-2 small"><span class="fw-semibold">silog 侧分析：</span>' +
          "累计入库 <b>" + esc(a.total) + "</b> 条（最近 50 条分布：" + lv + "）</div>" +
          '<div class="table-responsive mt-1" style="max-height:150px;overflow:auto">' +
          '<table class="stx-table stx-table--compact mb-0">' +
          (a.recent || []).slice(0, 8).map(function (x) {
            return '<tr><td class="small text-muted" style="width:120px">' +
              esc((x.time || "").slice(5, 19)) + "</td>" +
              '<td class="small text-truncate">' + esc(x.content) + "</td></tr>";
          }).join("") + "</table></div>";
      } else if (a && a.error) {
        ana = '<div class="small text-warning mt-1">silog 侧分析读取失败：' +
          esc(a.error) + "</div>";
      }
      box.innerHTML = head + ana;
    } catch (e) { /* 忽略 */ }
  };

  window.SLG = SLG;
  document.addEventListener("DOMContentLoaded", function () {
    if (!$("silogCard")) return;
    SLG.load().catch(function () {});
  });
})();
