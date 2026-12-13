/* 特殊恢复（无备份救援）：实例发现 → 只读扫描 → 恢复单元 / 清单勾选 →
   逐文件 SFTP 拉回（sha256 对账）或整目录 tar 流式打包拉回。
   覆盖 Oracle / MySQL / PostgreSQL / 金仓 / openGauss / 达梦 / SQL Server /
   Redis / MongoDB / SQLite。零构建、零依赖（仅用全站已有的 Pager 组件）。

   2026-12-04 深度优化（真机 170 实测驱动）：
   - 恢复单元表：按实例/数据目录聚合，带上文件数与「目录整体拉回」入口；
   - 覆盖情况表：逐根目录对照「真实总文件数 / 本次采样」，被截断必须显式标红；
   - 勾选超过单次上限自动分批（旧实现直接 400，用户看着像"点了没反应"）；
   - 扫描告警（实例探测失败、配额截断、类型漏扫）原样展示，不吞。 */
(function () {
  "use strict";

  var STATE = {
    files: [], filtered: [], selected: {}, scan: null, units: [],
    pulling: false, busyTree: {}
  };
  var MAX_PER_REQ = 200;      // 拉回批大小（后端硬上限 500）
  var KIND = {
    db_data: "数据文件", db_log: "日志 / WAL / binlog", db_control: "控制文件",
    db_config: "配置文件", backup_artifact: "备份产物", file: "普通文件"
  };
  var DB_COLOR = {
    oracle: "bg-danger", mysql: "bg-primary", mariadb: "bg-primary",
    postgresql: "stx-badge--info", kingbase: "stx-badge--info",
    opengauss: "stx-badge--info", dameng: "stx-badge--warning",
    mssql: "bg-secondary", redis: "bg-danger", mongodb: "bg-success",
    sqlite: "bg-dark"
  };
  var SRC_LABEL = {
    process: "运行进程", oratab: "/etc/oratab", dir: "目录探测", scan: "扫描发现"
  };

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function human(n) {
    n = Number(n || 0);
    if (n < 0) return "-";
    var u = ["B", "KB", "MB", "GB", "TB"], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i ? n.toFixed(1) : n) + " " + u[i];
  }
  function tm(ts) {
    if (!ts) return "-";
    try { return new Date(Number(ts) * 1000).toLocaleString(); }
    catch (e) { return "-"; }
  }
  function status(msg, bad) {
    var el = $("sf_status");
    if (!el) return;
    el.textContent = msg;
    el.className = "small mb-2 " + (bad ? "text-danger"
      : (msg.indexOf("完成") >= 0 ? "text-success" : "text-muted"));
  }
  function dbBadge(dbType, label) {
    if (!dbType || dbType === "unknown") {
      return '<span class="stx-badge stx-badge--outline">未识别</span>';
    }
    return '<span class="stx-badge ' + (DB_COLOR[dbType] || "stx-badge--outline") + '">' +
      esc(label || dbType) + "</span>";
  }
  async function api(method, url, body) {
    var opt = { method: method, headers: { "Content-Type": "application/json" } };
    if (body) opt.body = JSON.stringify(body);
    var r = await fetch(url, opt);
    var d = await r.json().catch(function () { return {}; });
    if (!r.ok || d.ok === false || d.error) {
      throw new Error(d.error || d.message || ("HTTP " + r.status));
    }
    return d;
  }

  function payload() {
    var tid = $("sf_task").value;
    var body = {
      roots: ($("sf_roots").value || "").split(/[\n,]+/)
        .map(function (x) { return x.trim(); }).filter(Boolean),
      max_files: parseInt($("sf_max").value || "5000", 10) || 5000,
      include_instance_dirs: $("sf_auto") ? !!$("sf_auto").checked : true
    };
    if (tid) {
      body.task_id = parseInt(tid, 10);
    } else {
      var host = ($("sf_host").value || "").trim();
      if (!host) throw new Error("请选择备份任务，或填写主机 IP");
      body.host = host;
      body.ssh_port = parseInt($("sf_port").value || "22", 10) || 22;
      body.ssh_user = ($("sf_user").value || "root").trim();
      if ($("sf_pw").value) body.ssh_password = $("sf_pw").value;
    }
    return body;
  }

  function renderVolumes(vols) {
    var el = $("sf_vol");
    if (!el) return;
    if (!vols.length) {
      el.innerHTML = '<tr><td colspan="5" class="text-muted small">远端未返回卷信息（lsblk -J 不可用时会回退 blkid）</td></tr>';
      return;
    }
    el.innerHTML = vols.map(function (v) {
      return "<tr><td>" + esc(v.name || "-") + "</td><td>" + esc(v.type || "-") +
        "</td><td>" + esc(v.size || "-") + "</td><td>" + esc(v.fstype || v.raw || "-") +
        "</td><td>" + esc(v.mountpoint || "-") + "</td></tr>";
    }).join("");
  }

  function filesCell(u) {
    var total = u.files_total;
    var got = Number(u.sampled || 0);
    if (total == null) return '<span class="text-muted small">未知</span>';
    if (got < total) {
      return '<span class="text-danger" title="该目录未完整列举（配额截断），请用「目录整体拉回」">' +
        got + " / " + total + "</span>";
    }
    return '<span class="text-muted small">' + got + " / " + total + "</span>";
  }

  function renderUnits(units, emptyText) {
    var el = $("sf_inst");
    if (!el) return;
    if (!units || !units.length) {
      el.innerHTML = '<tr><td colspan="7" class="text-muted small">' +
        esc(emptyText || "未发现数据库实例（进程未运行且常见数据目录不存在）") + "</td></tr>";
      return;
    }
    el.innerHTML = units.map(function (u) {
      var dir = u.datadir || "";
      var op = dir
        ? '<button class="stx-btn stx-btn--sm stx-btn--outline" data-perm="backup.task.manage"' +
          ' data-dir="' + esc(dir) + '" title="整目录打包成 tar 拉回（海量小文件用这个）"' +
          ' onclick="scanFsPullTree(this.getAttribute(\'data-dir\'), this)">打包拉回</button>'
        : '<span class="text-muted small">无目录</span>';
      return "<tr><td>" + dbBadge(u.db_type, u.db_label) + "</td><td>" +
        esc(u.name || "-") + "</td><td class='small' style='word-break:break-all' title='" +
        esc(u.hint || "") + "'>" + esc(dir || "-") + "</td><td class='small text-nowrap'>" +
        esc(u.port || "-") + "</td><td class='small text-muted'>" +
        esc(SRC_LABEL[u.source] || u.source || "-") + "</td><td class='small text-nowrap'>" +
        filesCell(u) + "</td><td>" + op + "</td></tr>";
    }).join("");
  }

  function renderCover(perRoot, autoRoots) {
    var el = $("sf_cover");
    if (!el) return;
    if (!perRoot || !perRoot.length) {
      el.innerHTML = '<tr><td colspan="6" class="text-muted small">扫描后显示</td></tr>';
      return;
    }
    el.innerHTML = perRoot.map(function (r) {
      var auto = r.auto || (autoRoots || []).indexOf(r.root) >= 0;
      var st = r.count_failed
        ? '<span class="text-warning" title="' + esc(r.count_failed) + '">统计失败</span>'
        : (r.truncated
          ? '<span class="text-danger">已截断（' + r.sampled + " / " + r.total_files + "）</span>"
          : '<span class="text-success">完整</span>');
      return "<tr><td class='small' style='word-break:break-all'>" + esc(r.root) + "</td><td class='small'>" +
        (auto ? '<span class="stx-badge stx-badge--info">实例目录</span>'
          : '<span class="stx-badge stx-badge--outline">默认/指定</span>') +
        "</td><td class='small text-nowrap'>" + (r.total_files == null ? "-" : r.total_files) +
        "</td><td class='small text-nowrap'>" + r.sampled + "</td><td class='small text-nowrap'>" +
        (r.total_bytes == null ? "-" : human(r.total_bytes)) + "</td><td class='small'>" + st + "</td></tr>";
    }).join("");
  }

  function renderWarnings(list) {
    var el = $("sf_warn");
    if (!el) return;
    if (!list || !list.length) {
      el.innerHTML = "";
      el.style.display = "none";
      return;
    }
    el.style.display = "";
    el.innerHTML = '<div class="fw-bold mb-1"><i class="bi bi-exclamation-triangle me-1"></i>扫描告警</div>' +
      "<ul class='mb-0 ps-3'>" + list.map(function (w) {
        return "<li>" + esc(w) + "</li>";
      }).join("") + "</ul>";
  }

  function fillDbFilter(files) {
    var sel = $("sf_db");
    var types = {};
    (files || []).forEach(function (f) {
      if (f.db_type && f.db_type !== "unknown") {
        types[f.db_type] = f.db_label || f.db_type;
      }
    });
    var cur = sel.value;
    var opts = Object.keys(types).sort().map(function (k) {
      return '<option value="' + esc(k) + '">' + esc(types[k]) + "</option>";
    }).join("");
    sel.innerHTML = '<option value="">全部库型</option>' + opts;
    if (cur && types[cur]) sel.value = cur;
  }

  function selectedPaths() {
    return Object.keys(STATE.selected).filter(function (k) { return STATE.selected[k]; });
  }
  function updateSel() {
    var n = selectedPaths().length;
    var el = $("sf_sel");
    if (!el) return;
    var batch = n > MAX_PER_REQ ? "（将分 " + Math.ceil(n / MAX_PER_REQ) + " 批拉回）" : "";
    el.textContent = "已选 " + n + " 个对象" + batch +
      "（勾选跨页保留；拉回总量上限 2GB，结果含逐文件 sha256）";
  }

  window.scanFsRenderPage = function () {
    var rows = STATE.filtered;
    var pg = (typeof Pager !== "undefined")
      ? Pager.slice("scanFsFiles", rows, 20)
      : { list: rows, page: 1, pages: 1, total: rows.length };
    $("sf_count").textContent = rows.length;
    $("sf_files").innerHTML = pg.list.length ? pg.list.map(function (f) {
      var checked = STATE.selected[f.path] ? " checked" : "";
      var badge = f.kind === "file"
        ? '<span class="stx-badge stx-badge--outline">普通文件</span>'
        : '<span class="stx-badge ' + (f.key ? "stx-badge--warning" : "stx-badge--info") + '">' +
          esc(KIND[f.kind] || f.kind) + "</span>";
      return '<tr><td><input type="checkbox" class="sf-sel" data-path="' +
        esc(f.path) + '"' + checked + '></td>' +
        '<td class="small" style="word-break:break-all">' + esc(f.path) + "</td>" +
        "<td>" + dbBadge(f.db_type, f.db_label) + "</td>" +
        "<td>" + badge + "</td><td class='text-nowrap'>" + human(f.size) +
        "</td><td class='small text-muted text-nowrap'>" + esc(tm(f.mtime)) + "</td></tr>";
    }).join("") : '<tr><td colspan="6" class="text-muted small">无匹配对象</td></tr>';
    if (typeof Pager !== "undefined") {
      Pager.attach("scanFsFiles", $("sf_filePager"), pg.page, pg.pages,
        pg.total, window.scanFsRenderPage);
    }
    updateSel();
  };

  window.scanFsFilter = function () {
    var kw = ($("sf_kw").value || "").toLowerCase();
    var kind = $("sf_kind").value;
    var db = $("sf_db").value;
    var keyOnly = $("sf_keyonly") && $("sf_keyonly").checked;
    STATE.filtered = STATE.files.filter(function (f) {
      return (!kind || f.kind === kind) &&
        (!db || f.db_type === db) &&
        (!keyOnly || f.key) &&
        (!kw || String(f.path).toLowerCase().indexOf(kw) >= 0 ||
          String(KIND[f.kind] || "").toLowerCase().indexOf(kw) >= 0 ||
          String(f.db_label || "").toLowerCase().indexOf(kw) >= 0);
    });
    window.scanFsRenderPage();
  };

  window.scanFsToggleAll = function () {
    var all = STATE.filtered.length > 0 && STATE.filtered.every(function (f) {
      return STATE.selected[f.path];
    });
    STATE.filtered.forEach(function (f) { STATE.selected[f.path] = !all; });
    window.scanFsRenderPage();
  };

  window.scanFsRun = async function () {
    var btn = $("sf_scan_btn");
    btn.disabled = true;
    status("正在通过 SSH 只读扫描远端文件系统…");
    try {
      var body = payload();
      var r = await api("POST", "/api/scan-fs/scan", body);
      STATE.scan = r;
      STATE.files = r.files || [];
      STATE.units = r.units || [];
      STATE.selected = {};
      renderVolumes(r.volumes || []);
      renderUnits(STATE.units, "本次扫描未发现实例线索；可直接看下方对象清单");
      renderCover(r.per_root || [], r.roots_auto || []);
      renderWarnings(r.warnings || []);
      fillDbFilter(STATE.files);
      window.scanFsFilter();
      var types = r.db_types || {};
      var typeText = Object.keys(types).map(function (k) {
        return k + " " + types[k];
      }).join("、");
      var miss = (r.db_types_declared || []).filter(function (t) {
        return !(t in types);
      });
      status("扫描完成：共 " + (r.file_count || 0) + " 个文件" +
        (typeText ? "，识别到 " + typeText : "") +
        "，实例 " + (r.instance_count || 0) + " 个" +
        (r.roots_auto && r.roots_auto.length ? "，自动纳入实例目录 " + r.roots_auto.length + " 个" : "") +
        (r.truncated ? "（存在目录被截断，见覆盖情况）" : "") +
        (miss.length ? "（" + miss.join("/") + " 未见数据文件）" : "") +
        "；主机 " + (r.host || "-") + "。耗时 " + (r.scan_seconds || 0) + "s");
    } catch (e) {
      status("扫描失败：" + String(e.message || e), true);
    } finally {
      btn.disabled = false;
    }
  };

  /* 实例清单（全库型）：进程参数 + 配置文件端口 + /etc/oratab + 常见目录兜底 */
  window.scanFsInstances = async function () {
    status("正在探测本机数据库实例（全库型）…");
    try {
      var body = payload();
      var r = await api("POST", "/api/scan-fs/instances", body);
      var list = r.instances || [];
      STATE.units = list.map(function (it) {
        return {
          db_type: it.db_type, db_label: it.db_label, name: it.name,
          datadir: it.datadir, port: it.port, source: it.source,
          files_total: null, sampled: 0, hint: ""
        };
      });
      renderUnits(STATE.units, "未发现数据库实例（进程未运行且常见数据目录不存在）");
      var types = (r.db_types || []).join("、");
      status("实例清单完成：发现 " + (r.instance_count || 0) + " 个实例" +
        (types ? "（" + types + "）" : "") + "；" + (r.method || ""));
    } catch (e) {
      status("实例探测失败：" + String(e.message || e), true);
    }
  };

  function pullResultHtml(r) {
    var rows = (r.pulled || []).map(function (p) {
      return "<tr><td class='small' style='word-break:break-all'>" + esc(p.source) +
        "</td><td class='small' style='word-break:break-all'>" + esc(p.local) +
        "</td><td>" + human(p.size) + "</td><td class='small text-nowrap'>" +
        (p.cached ? '<span class="stx-badge stx-badge--outline">已存在</span>' :
          (p.resumed_from ? '<span class="stx-badge stx-badge--info">续传</span>' : "新拉回")) +
        "</td><td class='small'><code>" + esc(p.sha256) + "</code></td></tr>";
    }).join("");
    var fails = (r.failures || []).map(function (f) {
      return "<li>" + esc(f.path) + "：" + esc(f.error) + "</li>";
    }).join("");
    return '<div class="mb-2"><b>暂存目录：</b><code>' + esc(r.dest) +
      "</code> ｜ 成功 " + (r.pulled_count || 0) + " 个 ｜ 共 " + human(r.bytes) +
      (r.resumed_count ? " ｜ 续传 " + r.resumed_count + " 个" : "") +
      (r.cached_count ? " ｜ 已存在 " + r.cached_count + " 个" : "") + "</div>" +
      (rows ? '<div class="table-responsive"><table class="stx-table stx-table--compact"><thead>' +
        "<tr><th>源路径</th><th>平台暂存路径</th><th>大小</th><th>状态</th><th>sha256</th></tr></thead><tbody>" +
        rows + "</tbody></table></div>"
        : '<div class="text-muted small">无成功拉回的对象</div>') +
      (fails ? '<div class="stx-alert stx-alert--warning small mt-2 mb-0"><b>失败项</b><ul class="mb-0">' +
        fails + "</ul></div>" : "");
  }

  window.scanFsPull = async function () {
    if (STATE.pulling) { status("上一批拉回仍在进行中…", true); return; }
    var paths = selectedPaths();
    if (!paths.length) { status("请先勾选要拉回的对象", true); return; }
    STATE.pulling = true;
    var box = $("sf_pull");
    var done = [], failures = [], bytes = 0, resumed = 0, cached = 0, dest = "";
    var resp = null;
    try {
      for (var i = 0; i < paths.length; i += MAX_PER_REQ) {
        var chunk = paths.slice(i, i + MAX_PER_REQ);
        box.innerHTML = '<span class="text-primary">正在拉回 ' + paths.length +
          " 个对象，第 " + (Math.floor(i / MAX_PER_REQ) + 1) + " 批（" + chunk.length +
          " 个）… 已传 " + human(bytes) + "</span>";
        var body = payload();
        body.paths = chunk;
        body.dest_dir = "";
        body.max_bytes = 2 * 1024 * 1024 * 1024;
        resp = await api("POST", "/api/scan-fs/pull", body);
        done = done.concat(resp.pulled || []);
        failures = failures.concat(resp.failures || []);
        bytes += Number(resp.bytes || 0);
        resumed += Number(resp.resumed_count || 0);
        cached += Number(resp.cached_count || 0);
        dest = resp.dest || dest;
      }
      box.innerHTML = pullResultHtml({
        dest: dest, pulled: done, failures: failures, bytes: bytes,
        pulled_count: done.length, resumed_count: resumed, cached_count: cached
      });
      status("拉回完成：成功 " + done.length + " 个对象" +
        (failures.length ? "，失败 " + failures.length + " 个（见下方失败项）" : "") +
        "（逐文件 sha256 已对账）", failures.length > 0);
    } catch (e) {
      box.innerHTML = '<span class="text-danger">拉回失败：' + esc(String(e.message || e)) + "</span>";
      status("拉回失败：" + String(e.message || e), true);
    } finally {
      STATE.pulling = false;
    }
  };

  /* 目录整体打包拉回：PG / 金仓这类上万小文件的库型只能这么拉 */
  window.scanFsPullTree = async function (dir, btn) {
    if (!dir) { status("该条目没有数据目录可打包", true); return; }
    if (STATE.busyTree[dir]) { status("该目录正在打包中…", true); return; }
    STATE.busyTree[dir] = true;
    if (btn) { btn.disabled = true; btn.textContent = "打包中…"; }
    var box = $("sf_pull");
    box.innerHTML = '<span class="text-primary">正在远端打包目录（tar 流式）并拉回：' +
      esc(dir) + "…大目录可能要几分钟到几十分钟，请勿关闭页面。</span>";
    try {
      var body = payload();
      body.dirs = [dir];
      body.dest_dir = "";
      var r = await api("POST", "/api/scan-fs/pull-tree", body);
      var rows = (r.trees || []).map(function (t) {
        return "<tr><td class='small' style='word-break:break-all'>" + esc(t.dir) +
          "</td><td class='small' style='word-break:break-all'>" + esc(t.local) +
          "</td><td>" + human(t.bytes) + "</td><td class='small text-nowrap'>" +
          (t.members >= 0 ? t.members + " 项" : "-") +
          "</td><td class='small'><code>" + esc(t.sha256 || "-") + "</code></td></tr>";
      }).join("");
      var fails = (r.failures || []).map(function (f) {
        return "<li>" + esc(f.dir) + "：" + esc(f.error) + "</li>";
      }).join("");
      box.innerHTML = '<div class="mb-2"><b>打包输出目录：</b><code>' + esc(r.dest) +
        "</code> ｜ 成功 " + (r.tree_count || 0) + " 个</div>" +
        (rows ? '<div class="table-responsive"><table class="stx-table stx-table--compact"><thead>' +
          "<tr><th>源目录</th><th>平台 tar 路径</th><th>大小</th><th>成员</th><th>sha256</th></tr></thead><tbody>" +
          rows + "</tbody></table></div>"
          : '<div class="text-muted small">无成功打包的目录</div>') +
        (fails ? '<div class="stx-alert stx-alert--warning small mt-2 mb-0"><b>失败项</b><ul class="mb-0">' +
          fails + "</ul></div>" : "");
      status("目录打包完成：" + (r.tree_count || 0) + " 个（tar 已做结构校验）",
        (r.failed_count || 0) > 0);
    } catch (e) {
      box.innerHTML = '<span class="text-danger">目录打包失败：' + esc(String(e.message || e)) + "</span>";
      status("目录打包失败：" + String(e.message || e), true);
    } finally {
      STATE.busyTree[dir] = false;
      if (btn) { btn.disabled = false; btn.textContent = "打包拉回"; }
    }
  };

  if ($("sf_files")) {
    $("sf_files").addEventListener("change", function (e) {
      var t = e.target;
      if (!t || !t.classList || !t.classList.contains("sf-sel")) return;
      STATE.selected[t.getAttribute("data-path")] = !!t.checked;
      updateSel();
    });
  }

  (async function init() {
    try {
      var r = await fetch("/api/tasks");
      var d = await r.json().catch(function () { return []; });
      var list = Array.isArray(d) ? d : (d.items || d.data || []);
      $("sf_task").innerHTML = '<option value="">不使用任务（下方直填主机）</option>' +
        list.map(function (t) {
          return '<option value="' + esc(t.id) + '" title="任务 ID ' + esc(t.id) + '">' +
            esc(t.name || t.task_name || ("任务 " + t.id)) + " · " +
            esc(t.host || "-") + "</option>";
        }).join("");
    } catch (e) { /* 任务列表不可用仍可直填主机 */ }
  })();
})();
