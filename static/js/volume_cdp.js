/* 卷级持续保护（Volume-level CDP）前端。
 *
 * 数据源：/api/volume-cdp（core/volume_cdp.py）
 * 诚实口径：RPO = 捕获周期，非内核 IO 拦截式 CDP；恢复只产出新文件。
 */
(function () {
  "use strict";

  var api = window.BKP.api;
  var esc = window.BKP.esc;
  function T(s) { return window.T ? window.T(s) : s; }

  function fmtTime(v) { return v ? window.BKP.fmtTime(v) : "-"; }
  function human(n) {
    n = Number(n || 0);
    if (!n) return "-";
    if (n >= 1024 * 1024 * 1024) return (n / 1073741824).toFixed(2) + " GB";
    if (n >= 1024 * 1024) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
    return n + " B";
  }

  function statusCell(v) {
    if (v.capturing) {
      /* 后台抓点：整卷读取+分块可能几分钟到几小时，页面必须显示"正在捕获"
         而不是让用户对着没变化的表格等（2026-12-02 现场：点了没反应）。 */
      return '<span class="stx-badge stx-badge--outline" title="' + esc(v.last_message || "") +
        '"><span class="spinner-border spinner-border-sm me-1"></span>' +
        esc(T("捕获中")) + '</span>';
    }
    if (v.running && v.status === "error") {
      /* 线程还在、但连续失败：状态必须如实显示异常，不能显示「持续捕获中」 */
      return '<span class="stx-badge stx-badge--danger stx-badge--dot" title="' + esc(v.last_message || "") + '">' +
        esc(T("捕获异常")) + '</span>';
    }
    if (v.running) {
      return '<span class="stx-badge stx-badge--success stx-badge--dot"><i class="bi bi-record-circle"></i> ' +
        esc(T("持续捕获中")) + '</span>';
    }
    if (v.status === "running") {
      /* 台账写着 running 但本进程没有线程：进程重启后未恢复，需人工/自动拉起 */
      return '<span class="stx-badge badge-warn">' + esc(T("未在运行")) + '</span>';
    }
    if (v.status === "error") {
      return '<span class="stx-badge stx-badge--danger stx-badge--dot" title="' + esc(v.last_message || "") + '">' +
        esc(T("捕获异常")) + '</span>';
    }
    return '<span class="stx-badge badge-muted">' + esc(T("已停止")) + '</span>';
  }

  window.loadVcdpVolumes = async function () {
    var tb = document.getElementById("vcdpVolTable");
    if (!tb) return;
    try {
      var r = await api("GET", "/api/volume-cdp");
      var list = (r && r.items) || [];
      if (!list.length) {
        tb.innerHTML = '<tr><td colspan="9" class="text-center text-muted py-3">' +
          esc(T("暂无保护卷：点击右上角「添加保护卷」选择要持续保护的整卷或磁盘镜像")) + '</td></tr>';
        return;
      }
      tb.innerHTML = list.map(function (v, i) {
        return "<tr>" +
          "<td>" + (i + 1) + "</td>" +
          "<td>" + esc(v.name) + "</td>" +
          '<td class="font-monospace small">' + esc(v.source) + "</td>" +
          "<td>" + esc(String(v.interval_sec || "")) + "s</td>" +
          "<td>" + esc(String(v.keep_points || "")) + "</td>" +
          "<td>" + esc(String(v.points || 0)) + "</td>" +
          "<td>" + esc(fmtTime(v.last_point_at)) + "</td>" +
          "<td>" + statusCell(v) +
          (v.last_error
            ? '<div class="small text-danger" title="' + esc(v.last_error) + '">' +
              esc(String(v.last_error).slice(0, 120)) + "</div>"
            : (v.capturing && v.last_message
                ? '<div class="small text-muted">' + esc(v.last_message) + "</div>"
                : "")) + "</td>" +
          '<td class="text-end"><div class="btn-row">' +
          (v.running
            ? '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="vcdpAction(' + v.id + ',\'stop\')" title="' + esc(T("停止持续捕获")) + '"><i class="bi bi-stop-fill"></i></button>'
            : '<button class="stx-btn stx-btn--sm" onclick="vcdpAction(' + v.id + ',\'start\')" title="' + esc(T("开始持续捕获")) + '"><i class="bi bi-play-fill"></i></button>') +
          '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="vcdpAction(' + v.id + ',\'capture\')" title="' + esc(T("立即抓一个恢复点")) + '"><i class="bi bi-camera"></i></button>' +
          '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="vcdpShowLog(' + v.id + ')" title="' + esc(T("查看捕获日志（失败原因/进度）")) + '"><i class="bi bi-file-text"></i></button>' +
          '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="loadVcdpPoints(' + v.id + ')" title="' + esc(T("恢复点时间轴")) + '"><i class="bi bi-clock-history"></i></button>' +
          '<button class="stx-btn stx-btn--sm stx-btn--danger-outline" onclick="vcdpDelete(' + v.id + ",'" + esc(String(v.name || "").replace(/'/g, "")) + "')\" title=\"" + esc(T("删除保护卷（不删已入库块）")) + '"><i class="bi bi-trash"></i></button>' +
          "</div></td></tr>";
      }).join("");
      /* 有卷在捕获：自动刷新（进度/失败原因会变化），否则用户会以为页面卡死 */
      var anyCapturing = list.some(function (v) { return v.capturing; });
      if (anyCapturing) {
        clearTimeout(_autoTimer);
        _autoTimer = setTimeout(function () { window.loadVcdpVolumes(); }, 3000);
      }
    } catch (e) {
      tb.innerHTML = '<tr><td colspan="9" class="text-center text-danger py-3">' +
        esc(T("加载失败") + "：" + (e.message || e)) + "</td></tr>";
    }
  };
  var _autoTimer = null;

  // 被保护主机下拉：空 = 平台本机；选纳管主机 = 保护其他机器的卷（SSH 零安装）
  async function _fillVcdpHosts() {
    var sel = document.getElementById("vcdpHost");
    if (!sel) return;
    var hosts = [];
    try { hosts = (await api("GET", "/api/hosts")) || []; } catch (e) { hosts = []; }
    sel.innerHTML = '<option value="">' + esc(T("平台本机（仅保护平台自己的卷）")) + "</option>" +
      hosts.map(function (h) {
        return '<option value="' + esc(h.host_key) + '">' + esc(h.name || h.host_key) +
          " (" + esc(h.hostname) + ":" + esc(h.port || 22) + ")</option>";
      }).join("");
  }

  window.openVcdpModal = async function () {
    document.getElementById("vcdpName").value = "";
    document.getElementById("vcdpSource").value = "";
    document.getElementById("vcdpInterval").value = "60";
    var _cm = document.getElementById("vcdpCaptureMode");
    if (_cm) { _cm.value = "cdc"; window.vcdpOnModeChange(); }
    document.getElementById("vcdpKeep").value = "48";
    document.getElementById("vcdpStore").value = "";
    if (document.getElementById("vcdpSnapshot")) {
      document.getElementById("vcdpSnapshot").value = "auto";
    }
    await _fillVcdpHosts();
    STX.modal(document.getElementById("vcdpModal")).show();
  };

  // 注册预检：提前告诉用户快照方案/所需空间/首轮传输量（避免点了才发现降级）
  window.vcdpPreflight = async function () {
    var box = document.getElementById("vcdpPreflightResult");
    var src = (document.getElementById("vcdpSource") || {}).value || "";
    var host = (document.getElementById("vcdpHost") || {}).value || "";
    var mode = (document.getElementById("vcdpSnapshot") || {}).value || "auto";
    var capMode = (document.getElementById("vcdpCaptureMode") || {}).value || "cdc";
    if (!src.trim()) {
      box.innerHTML = '<div class="stx-alert stx-alert--warning py-1 px-2 mb-0">请先填写卷路径</div>';
      return;
    }
    box.innerHTML = '<span class="text-muted">正在探测目标主机…</span>';
    var r = {};
    try {
      r = await api("POST", "/api/volume-cdp/preflight",
        { host: host, source: src.trim(), snapshot_mode: mode,
          capture_mode: capMode }) || {};
    } catch (e) {
      box.innerHTML = '<div class="stx-alert stx-alert--danger py-1 px-2 mb-0">预检失败：' +
        esc(String((e && e.message) || e)) + "</div>";
      return;
    }
    window.__vcdpPreflightBlocked = !!(r.blocked || !r.ok);
    var btn = document.getElementById("vcdpSubmitBtn");
    if (btn) btn.disabled = window.__vcdpPreflightBlocked;
    if (!r.ok) {
      box.innerHTML = '<div class="stx-alert stx-alert--danger py-1 px-2 mb-0">' +
        esc(r.error || r.blocking_reason || r.plan ||
            "预检不通过：该捕获模式在当前卷上不可用") +
        (r.blocked ? '<div class="mt-1">把「捕获模式」改为「周期快照（CDC）」后重新预检即可。</div>' : "") +
        "</div>";
      return;
    }
    var p = r.probe || {};
    var snap = p.snapshot || {};
    var rows = [
      ["卷", (p.path || "-") + "（" + (p.kind || "-") + "，" + (p.size_human || "-") + "）"],
      ["文件系统", p.fs_type || "-"],
      ["快照方案", r.plan || "-"],
      ["首轮传输", r.first_push_human + "（之后仅传变化块）"],
    ];
    if (snap.method && snap.method !== "none") {
      rows.push(["快照空间",
        snap.method === "lvm" || snap.method === "thin"
          ? ("VG 空闲 " + (snap.free_mb || 0) + " MB / 需要 " + (snap.need_mb || 0) + " MB")
          : "零预分配（写时复制）"]);
    }
    var html = '<div class="border rounded p-2">' + rows.map(function (kv) {
      return '<div class="d-flex gap-2"><span class="text-muted" style="min-width:72px">' +
        esc(kv[0]) + "</span><span>" + esc(String(kv[1])) + "</span></div>";
    }).join("");
    (r.warnings || []).forEach(function (w) {
      html += '<div class="text-warning mt-1"><i class="bi bi-exclamation-triangle"></i> ' +
        esc(w) + "</div>";
    });
    if (r.big_volume) {
      html += '<div class="text-muted mt-1">卷较大：首轮需完整传输一次，建议先评估带宽或错峰。</div>';
    }
    box.innerHTML = html + "</div>";
  };

  /** 捕获模式联动：IO 级把周期下限降到 1s，并说明依赖 */
  window.vcdpOnModeChange = function () {
    // 换模式即清掉上一次预检的阻断结论，避免按钮一直灰着
    window.__vcdpPreflightBlocked = false;
    var sbtn = document.getElementById("vcdpSubmitBtn");
    if (sbtn) sbtn.disabled = false;
    var mode = (document.getElementById("vcdpCaptureMode") || {}).value || "cdc";
    var iv = document.getElementById("vcdpInterval");
    var hint = document.getElementById("vcdpIntervalHint");
    var snap = document.getElementById("vcdpSnapshot");
    var capHint = document.getElementById("vcdpCaptureHint");
    if (mode === "io_thin") {
      if (iv) { iv.min = 1; if (Number(iv.value) < 1) iv.value = 1; }
      if (hint) hint.textContent = "IO 级模式周期可到 1 秒（thin 快照为毫秒级元数据操作），RPO 即该周期。";
      if (snap) { snap.disabled = true; }
      if (capHint) capHint.textContent = "检测项：thin LV + thin_delta 可用性 + 池空间；" +
        "不满足会在注册时直接报错（不会静默降级）。";
    } else {
      if (iv) { iv.min = 5; if (Number(iv.value) < 5) iv.value = 5; }
      if (hint) hint.textContent = "最小值 5，RPO 即该周期。";
      if (snap) { snap.disabled = false; }
      if (capHint) capHint.textContent = "IO 级要求：被保护卷为 thin LV、" +
        "主机已装 Agent/SSH（root）与 thin-provisioning-tools。";
    }
  };

  window.submitVcdpVolume = async function () {
    var body = {
      name: document.getElementById("vcdpName").value.trim(),
      source: document.getElementById("vcdpSource").value.trim(),
      interval_sec: Number(document.getElementById("vcdpInterval").value || 60),
      keep_points: Number(document.getElementById("vcdpKeep").value || 48),
      store_root: document.getElementById("vcdpStore").value.trim(),
      host: (document.getElementById("vcdpHost") || {}).value || "",
      snapshot_mode: (document.getElementById("vcdpSnapshot") || {}).value || "auto",
      capture_mode: (document.getElementById("vcdpCaptureMode") || {}).value || "cdc"
    };
    if (body.capture_mode === "io_thin") {
      // IO 级：周期按最小值 1s 夹取，且不弹"快照方式"的误导说明
      body.interval_sec = Math.max(1, Number(body.interval_sec) || 1);
    }
    if (!body.source) { window.BKP.toast(T("请填写卷路径"), "danger"); return; }
    if (window.__vcdpPreflightBlocked) {
      window.BKP.toast(T("预检未通过：当前捕获模式在该卷上不可用，请改「周期快照（CDC）」后重新预检"),
                       "danger");
      return;
    }
    try {
      var r = await api("POST", "/api/volume-cdp", body);
      var vol = (r && r.volume) || {};
      STX.modal(document.getElementById("vcdpModal")).close();
      window.BKP.toast(T("已添加保护卷") + (vol.name ? "：" + vol.name : ""), "success");
      await window.loadVcdpVolumes();
      /* 注册即开始保护：用户点「添加并开始保护」的语义 */
      if (vol.id) {
        try { await api("POST", "/api/volume-cdp/" + vol.id + "/start"); } catch (e2) { /* 失败在下一次刷新可见 */ }
        window.loadVcdpVolumes();
      }
    } catch (e) {
      window.BKP.toast((e.message || e), "danger");
    }
  };

  /* 后台抓点的轮询：捕获中 → 每 2s 刷新卷列表；结束后刷新恢复点并报结果/失败原因 */
  var _capTimers = {};
  function pollCapture(vid) {
    if (_capTimers[vid]) return;
    _capTimers[vid] = setInterval(async function () {
      try {
        var r = await api("GET", "/api/volume-cdp/" + vid);
        var v = (r && r.volume) || {};
        await window.loadVcdpVolumes();
        if (v.capturing) return;
        clearInterval(_capTimers[vid]); delete _capTimers[vid];
        if (v.last_error) {
          window.BKP.toast(T("捕获失败") + "：" + String(v.last_error).slice(0, 200) +
            "（" + T("点该行「日志」查看完整原因") + "）", "danger");
        } else {
          window.BKP.toast(T("恢复点已生成"), "success");
        }
        if (window.__vcdpVid === vid) window.loadVcdpPoints(vid);
      } catch (e) { /* 轮询失败下一轮再试 */ }
    }, 2000);
  }

  window.vcdpAction = async function (vid, action) {
    try {
      var r = await api("POST", "/api/volume-cdp/" + vid + "/" + action);
      if (action === "capture") {
        if (r && r.accepted === false) {
          window.BKP.toast(r.message || T("该卷正在捕获中"), "warning");
        } else if (r && r.accepted) {
          window.BKP.toast(r.message || T("已开始捕获（后台执行）"), "success");
          await window.loadVcdpVolumes();
          pollCapture(vid);
        } else {
          /* 同步返回（测试/兼容路径） */
          window.BKP.toast(T("已生成恢复点") + " " + T("序号") + " " + (r.seq || "") +
            "（" + T("变化块") + " " + (r.changed_blocks || 0) + " / " + T("新增块") + " " +
            (r.new_blocks || 0) + "）" + (r.note ? "；" + r.note : ""), "success");
          if (window.__vcdpVid === vid) window.loadVcdpPoints(vid);
        }
      } else {
        window.BKP.toast(r.message || T("操作完成"), "success");
      }
    } catch (e) {
      var detail = (e && e.data && (e.data.detail || e.data.error)) || e.message || e;
      window.BKP.toast(String(detail), "danger");
    }
    window.loadVcdpVolumes();
  };

  /* 捕获详细日志：失败原因 + 操作日志全文（失败时能看到卡在哪一步/哪条命令） */
  window.vcdpShowLog = async function (vid) {
    var modalEl = document.getElementById("vcdpLogModal");
    if (!modalEl) return;
    var txt = document.getElementById("vcdpLogText");
    var err = document.getElementById("vcdpLogErr");
    var meta = document.getElementById("vcdpLogMeta");
    window.__vcdpLogVid = vid;
    txt.textContent = T("加载中…");
    err.classList.add("d-none");
    meta.textContent = "";
    STX.modal(modalEl).show();
    try {
      var r = await api("GET", "/api/volume-cdp/" + vid + "/log");
      txt.textContent = (r && r.text) || T("暂无日志");
      meta.textContent = (r.log_path ? (T("日志文件") + "：" + r.log_path + " · ") : "") +
        (T("状态") + "：" + (r.status || "-")) +
        (r.capturing ? " · " + T("正在捕获") : "");
      if (r && r.last_error) {
        err.textContent = T("最近一次失败原因") + "：" + r.last_error;
        err.classList.remove("d-none");
      }
    } catch (e) {
      txt.textContent = T("加载日志失败") + "：" + ((e && e.message) || e);
    }
  };

  window.vcdpCaptureFromLog = function () {
    var vid = window.__vcdpLogVid;
    var modalEl = document.getElementById("vcdpLogModal");
    if (modalEl) {
      var ins = STX.modal(modalEl);
      if (ins) ins.close();
    }
    if (vid) window.vcdpAction(vid, "capture");
  };

  window.vcdpDelete = async function (vid, name) {
    if (!confirm(T("确认删除保护卷") + (name ? "「" + name + "」" : "") + "？\n" +
                 T("只删除台账与恢复点记录，已入库的块由内容寻址库回收（可在存储页执行 GC）"))) return;
    try {
      await api("DELETE", "/api/volume-cdp/" + vid);
      window.BKP.toast(T("已删除"), "success");
      if (window.__vcdpVid === vid) {
        document.getElementById("vcdpPointCard").style.display = "none";
        window.__vcdpVid = null;
      }
      window.loadVcdpVolumes();
    } catch (e) {
      window.BKP.toast((e.message || e), "danger");
    }
  };

  window.loadVcdpPoints = async function (vid) {
    if (!vid) return;
    window.__vcdpVid = vid;
    var card = document.getElementById("vcdpPointCard");
    var tb = document.getElementById("vcdpPointTable");
    card.style.display = "";
    document.getElementById("vcdpPointTitle").textContent = "#" + vid;
    try {
      var r = await api("GET", "/api/volume-cdp/" + vid + "/points?limit=200");
      var pts = (r && r.points) || [];
      if (!pts.length) {
        tb.innerHTML = '<tr><td colspan="7" class="text-center text-muted py-3">' +
          esc(T("暂无恢复点：启动持续捕获或点击「立即抓一个恢复点」")) + '</td></tr>';
        return;
      }
      tb.innerHTML = pts.map(function (p) {
        return "<tr>" +
          "<td>" + esc(String(p.seq)) +
          (p.message ? '<div class="small text-warning">' + esc(p.message) + "</div>" : "") +
          "</td>" +
          "<td>" + esc(fmtTime(p.captured_at)) + "</td>" +
          "<td>" + esc(human(p.size_bytes)) + "</td>" +
          "<td>" + esc(String(p.changed_blocks || 0)) + "</td>" +
          "<td>" + esc(String(p.new_blocks || 0)) + "</td>" +
          "<td>" + esc(String(p.elapsed_sec || 0)) + "s</td>" +
          '<td class="text-end"><div class="btn-row">' +
          '<button class="stx-btn stx-btn--sm stx-btn--outline" onclick="openVcdpRestore(' + vid + "," + p.id + ",'" + esc(p.captured_at || "") + "')\" title=\"" + esc(T("恢复到此刻")) + '"><i class="bi bi-arrow-counterclockwise"></i> ' + esc(T("恢复到此刻")) + "</button>" +
          "</div></td></tr>";
      }).join("");
    } catch (e) {
      tb.innerHTML = '<tr><td colspan="7" class="text-center text-danger py-3">' +
        esc(T("加载失败") + "：" + (e.message || e)) + "</td></tr>";
    }
  };

  window.openVcdpRestore = function (vid, pointId, at) {
    window.__vcdpVid = vid || window.__vcdpVid;
    document.getElementById("vcdpPointId").value = pointId ? String(pointId) : "";
    var atInput = document.getElementById("vcdpAt");
    /* datetime-local 只接受 2026-11-28T10:00[:SS] */
    atInput.value = at ? String(at).replace(" ", "T") : "";
    document.getElementById("vcdpTarget").value = "";
    document.getElementById("vcdpVerify").checked = true;
    STX.modal(document.getElementById("vcdpRestoreModal")).show();
  };

  window.submitVcdpRestore = async function () {
    var vid = window.__vcdpVid;
    if (!vid) { window.BKP.toast(T("请先选择保护卷"), "danger"); return; }
    var body = {
      point_id: Number(document.getElementById("vcdpPointId").value || 0),
      at: (document.getElementById("vcdpAt").value || "").replace("T", " "),
      target_path: document.getElementById("vcdpTarget").value.trim(),
      verify: document.getElementById("vcdpVerify").checked
    };
    try {
      var r = await api("POST", "/api/volume-cdp/" + vid + "/restore", body);
      STX.modal(document.getElementById("vcdpRestoreModal")).close();
      window.BKP.toast(T("已恢复到恢复点") + " " + T("序号") + " " + r.seq + "：" + r.target +
        "（" + human(r.bytes) + (r.sha256_match ? "，" + T("SHA-256 校验通过") : "") + "）",
        r.sha256_match ? "success" : "warning");
      if (window.__vcdpVid === vid) window.loadVcdpPoints(vid);
    } catch (e) {
      window.BKP.toast((e.message || e), "danger");
    }
  };

  document.addEventListener("DOMContentLoaded", function () {
    window.loadVcdpVolumes();
  });
})();
