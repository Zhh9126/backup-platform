/* Agent 版本与自动升级（2026-11-29）
 *
 * 页面职责：展示每台纳管 Agent 的当前/最新版本，手动或批量升级；
 * 配置自动升级策略（off / manual / auto + 维护窗口 + 每批台数）。
 * 升级执行在后端复用幂等部署（失败自动回滚），本页只负责发起与呈现。
 */
(function () {
  "use strict";

  var AU = {};
  var META = { latest: "", inWindow: false };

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

  AU.load = async function () {
    try {
      var cfg = await api("GET", "/api/agents/upgrade/config");
      if ($("auMode")) $("auMode").value = cfg.mode || "off";
      if ($("auWindow")) $("auWindow").value = cfg.window || "";
      if ($("auBatch")) $("auBatch").value = cfg.batch || 3;
      META.inWindow = !!cfg.in_window;
      META.latest = (cfg.latest || {}).version || "";
      var hint = $("auCfgHint");
      if (hint) {
        hint.innerHTML = "平台最新包 <code>" + esc(META.latest || "未知") + "</code>" +
          "　当前" + (META.inWindow ? "<span class='text-success'>在维护窗口内</span>"
            : "<span class='text-muted'>不在维护窗口内</span>");
      }
    } catch (e) { /* 配置读不到不影响计划展示 */ }

    var r = await api("GET", "/api/agents/upgrade/plan");
    var rows = $("auRows");
    if (!rows) return;
    if (!r.ok) {
      rows.innerHTML = '<tr><td colspan="6" class="text-danger small">' +
        esc(r.error || "读取版本计划失败") + "</td></tr>";
      return;
    }
    var items = r.items || [];
    if (!items.length) {
      rows.innerHTML = '<tr><td colspan="6" class="text-muted small">' +
        "还没有纳管 Agent</td></tr>";
      return;
    }
    rows.innerHTML = items.map(function (it) {
      var st, cls;
      if (it.need_upgrade && it.upgradable) { st = "待升级"; cls = "text-warning"; }
      else if (it.need_upgrade) { st = "待升级（缺 SSH 通道）"; cls = "text-danger"; }
      else { st = "已最新"; cls = "text-success"; }
      var btn = (it.need_upgrade && it.upgradable)
        ? '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="AU.upgradeOne(' +
          it.agent_id + ')"><i class="bi bi-cloud-arrow-up"></i> 升级</button>'
        : "—";
      return "<tr><td>" + esc(it.name) + "</td><td class='font-monospace small'>" +
        esc(it.hostname) + ":" + esc(it.port) + "</td><td class='font-monospace small'>" +
        esc(it.current || "未知") + "</td><td class='font-monospace small'>" +
        esc(it.latest) + "</td><td class='" + cls + " small'>" + esc(st) +
        (it.reason ? '<div class="text-muted" style="font-size:.72rem">' +
          esc(it.reason) + "</div>" : "") +
        "</td><td class='text-end'>" + btn + "</td></tr>";
    }).join("");

    var ph = $("auPluginHint");
    if (ph) {
      var pn = r.plugins_pending || 0;
      ph.innerHTML = pn > 0
        ? ("依赖插件缺口：<b class='text-warning'>" + pn +
           "</b> 项（xtrabackup / percona / mariabackup 等），升级 Agent 时一并处理")
        : "依赖插件均已就绪（版本满足要求）";
    }
    var all = $("auUpgradeAllBtn");
    if (all) {
      all.disabled = !(r.pending > 0);
      all.title = r.pending > 0 ? ("有 " + r.pending + " 台待升级") : "没有待升级";
    }
    await AU.loadHistory();
  };

  AU.loadHistory = async function () {
    var tb = $("auHistRows");
    if (!tb) return;
    try {
      var r = await api("GET", "/api/agents/upgrade/history?limit=20");
      var items = r.items || [];
      tb.innerHTML = items.length ? items.map(function (h) {
        var ok = h.status === "success";
        return "<tr><td class='small'>" + esc(h.created_at) + "</td><td class='small'>" +
          esc(h.agent_name || h.agent_id) + "</td><td class='small font-monospace'>" +
          esc((h.from_version || "?") + " → " + (h.to_version || "?")) +
          "</td><td class='small " + (ok ? "text-success" : "text-danger") + "'>" +
          esc(ok ? "成功" : "失败") + "</td><td class='small'>" + esc(h.operator || "-") +
          "</td><td class='small text-muted'>" + esc((h.message || "").slice(0, 120)) +
          "</td></tr>";
      }).join("") : '<tr><td colspan="6" class="text-muted small">暂无升级记录</td></tr>';
    } catch (e) {
      tb.innerHTML = '<tr><td colspan="6" class="text-muted small">历史读取失败</td></tr>';
    }
  };

  AU.saveCfg = async function () {
    var body = {
      mode: $("auMode") ? $("auMode").value : "off",
      window: $("auWindow") ? $("auWindow").value.trim() : "",
      batch: $("auBatch") ? Number($("auBatch").value) : 3
    };
    try {
      await api("POST", "/api/agents/upgrade/config", body);
      toast("升级策略已保存");
      await AU.load();
    } catch (e) {
      toast("保存失败：" + (e.message || e), "danger");
    }
  };

  AU.upgradeOne = async function (id) {
    if (!confirm("升级会重启该主机上的 Agent（备份执行期间请避开）。继续？")) return;
    try {
      var wp = !!($("auWithPlugins") || {}).checked;
      var r = await api("POST", "/api/agents/upgrade",
        { agent_ids: [id], with_plugins: wp });
      var one = (r.results || [])[0] || {};
      toast(one.ok ? ("已升级到 " + (one.to || "")) : ("升级失败：" + (one.message || "")),
        one.ok ? "success" : "danger");
      await AU.load();
    } catch (e) {
      toast("升级失败：" + (e.message || e), "danger");
    }
  };

  AU.upgradeAll = async function () {
    if (!confirm("将升级所有待升级的 Agent（每台重启一次）。继续？")) return;
    try {
      var wp = !!($("auWithPlugins") || {}).checked;
      var r = await api("POST", "/api/agents/upgrade",
        { all: true, with_plugins: wp });
      toast(r.message || ("成功 " + (r.success || 0) + " 台"),
        r.ok ? "success" : "warning");
      await AU.load();
    } catch (e) {
      toast("批量升级失败：" + (e.message || e), "danger");
    }
  };

  window.AU = AU;
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () { AU.load().catch(function () {}); });
  } else {
    AU.load().catch(function () {});
  }
})();
