/**
 * 站内通知中心（右上角铃铛，2026-11-29）
 *
 * 覆盖**所有功能**的站内通知：备份成功/失败、恢复成功/失败、告警、系统事件
 * 都由后端 core/notifications.py 落到同一张表，这里只负责：
 *   - 轮询未读数并显示角标（红点 + 数字）
 *   - 展开面板：列表 / 按未读筛选 / 单条已读 / 全部已读 / 置为未读 / 删除
 *   - 点条目跳转到对应页面（备份记录、恢复记录…）
 *
 * 未读数在"已读"操作后用后端返回的 summary 立即回填，不做本地猜测，
 * 避免多标签页/多账号下角标与实际不一致。
 */
(function () {
  "use strict";

  var POLL_MS = 30000;
  var state = { open: false, filter: "unread", items: [], unread: 0 };
  var timer = null;

  function $(id) { return document.getElementById(id); }
  function T(s) { return window.T ? window.T(s) : s; }
  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function apiJson(method, url, body) {
    return fetch(url, {
      method: method,
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    });
  }

  var ICON = {
    success: "bi-check-circle-fill",
    failure: "bi-x-circle-fill",
    warning: "bi-exclamation-triangle-fill",
    info: "bi-info-circle-fill"
  };

  function setBadge(n) {
    state.unread = n;
    var b = $("notifBadge");
    if (!b) return;
    if (n > 0) {
      b.textContent = n > 99 ? "99+" : String(n);
      b.classList.add("show");
    } else {
      b.classList.remove("show");
    }
    var title = $("notifFab");
    if (title) title.title = n > 0
      ? T("通知") + "（" + n + T(" 条未读）")
      : T("通知");
  }

  function refreshCount() {
    return apiJson("GET", "/api/notifications/count").then(function (r) {
      setBadge(r.unread || 0);
    }).catch(function () { /* 轮询失败静默 */ });
  }

  function render(items) {
    var box = $("notifList");
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<div class="notif-empty">' + esc(T("暂无通知")) + "</div>";
      return;
    }
    box.innerHTML = items.map(function (it) {
      var lv = ICON[it.level] ? it.level : "info";
      return '<div class="notif-item ' + (it.unread ? "unread" : "") +
        '" data-id="' + it.id + '" data-link="' + esc(it.link || "") + '">' +
        '<i class="bi ' + ICON[lv] + " notif-ico " + lv + '"></i>' +
        '<div class="notif-main">' +
        '<div class="notif-t">' + esc(it.title) + "</div>" +
        (it.body ? '<div class="notif-b">' + esc(it.body) + "</div>" : "") +
        '<div class="notif-meta"><span>' + esc(it.created_at || "") + "</span>" +
        '<span>' + esc(it.category || "") + "</span></div>" +
        "</div>" +
        '<div class="notif-act">' +
        '<button type="button" data-act="toggle">' +
        esc(it.unread ? T("标记已读") : T("标记未读")) + "</button>" +
        '<button type="button" data-act="del">' + esc(T("删除")) + "</button>" +
        "</div></div>";
    }).join("");
  }

  function loadList() {
    var url = "/api/notifications?limit=50&status=" + state.filter;
    return apiJson("GET", url).then(function (r) {
      state.items = r.items || [];
      render(state.items);
      if (r.summary) setBadge(r.summary.unread || 0);
    }).catch(function (e) {
      var box = $("notifList");
      if (box) box.innerHTML = '<div class="notif-empty">' + esc(T("加载失败")) +
        "：" + esc(e.message) + "</div>";
    });
  }

  function markItems(ids, unread) {
    var url = unread ? "/api/notifications/unread" : "/api/notifications/read";
    return apiJson("POST", url, { ids: ids }).then(function (r) {
      setBadge(r.unread || 0);
      return loadList();
    });
  }

  function togglePanel(show) {
    state.open = typeof show === "boolean" ? show : !state.open;
    var p = $("notifPanel");
    if (!p) return;
    p.classList.toggle("show", state.open);
    if (state.open) loadList();
  }

  function alignFab() {
    // 语言按钮宽度随中英文变化，按其左边界把铃铛摆到左侧，避免重叠
    var lang = $("langToggleTop");
    var fab = $("notifFab");
    var panel = $("notifPanel");
    if (!lang || !fab) return;
    var rect = lang.getBoundingClientRect();
    var right = Math.max(10, window.innerWidth - rect.left + 8);
    fab.style.right = right + "px";
    if (panel) panel.style.right = right + "px";
  }

  function bind() {
    var fab = $("notifFab");
    if (fab) {
      fab.addEventListener("click", function (e) {
        e.stopPropagation();
        togglePanel();
      });
    }
    var all = $("notifReadAll");
    if (all) {
      all.addEventListener("click", function () {
        apiJson("POST", "/api/notifications/read", { all: true }).then(function (r) {
          setBadge(r.unread || 0);
          return loadList();
        });
      });
    }
    var sel = $("notifFilter");
    if (sel) {
      sel.addEventListener("change", function () {
        state.filter = sel.value;
        loadList();
      });
    }
    var list = $("notifList");
    if (list) {
      list.addEventListener("click", function (e) {
        var btn = e.target.closest("button[data-act]");
        var item = e.target.closest(".notif-item");
        if (!item) return;
        var id = Number(item.getAttribute("data-id"));
        if (btn) {
          e.stopPropagation();
          if (btn.getAttribute("data-act") === "del") {
            apiJson("DELETE", "/api/notifications", { ids: [id] }).then(function (r) {
              setBadge(r.unread || 0);
              return loadList();
            });
          } else {
            var unread = item.classList.contains("unread");
            markItems([id], unread);
          }
          return;
        }
        // 点条目：未读则先置已读，再跳转（跳转由 link 决定）
        if (item.classList.contains("unread")) {
          apiJson("POST", "/api/notifications/read", { ids: [id] }).then(function (r) {
            setBadge(r.unread || 0);
          }).catch(function () {});
        }
        var link = item.getAttribute("data-link");
        if (link) setTimeout(function () { window.location.href = link; }, 120);
      });
    }
    document.addEventListener("click", function (e) {
      if (!state.open) return;
      var p = $("notifPanel");
      if (p && !p.contains(e.target) && e.target !== $("notifFab")) {
        togglePanel(false);
      }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && state.open) togglePanel(false);
    });
    window.addEventListener("resize", alignFab);
  }

  function start() {
    if (!document.body) return;
    if (!$("notifFab")) return;
    alignFab();
    bind();
    refreshCount();
    if (timer) clearInterval(timer);
    timer = setInterval(refreshCount, POLL_MS);
  }

  window.Notifications = { start: start, refresh: refreshCount,
                           open: function () { togglePanel(true); } };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
