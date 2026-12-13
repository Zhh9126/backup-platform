/* ============================================================================
 * stx · 行为层 (stx.js)
 * ----------------------------------------------------------------------------
 * 设计立场：stx 是「源码」而非黑盒依赖——本文件属于项目代码，可任意改动。
 * 零外部依赖、零构建、完全离线可用（契合 AIDBM air-gapped 交付形态）。
 *
 * 公开 API（挂 window.STX）：
 *   STX.version
 *   STX.toast(msg, type='info', opts)       type: info|success|warning|danger
 *   STX.modal(target)                       → { el, show(), close(), toggle() }
 *   STX.confirm(opts)                       → Promise<boolean>（危险操作用 danger:true）
 *   STX.setLoading(btnEl, on)               按钮 loading 态（防重复提交）
 *   STX.setError(fieldEl, msg) / clearError 表单字段级校验展示
 *   STX.escape(str)                         HTML 转义
 *
 * 与既有代码的关系：检测到 window.BKP.toast 时自动委托，保证全站通知样式统一，
 * 因此引入 stx 不会产生"两套 toast"。迁移期两套体系可并存。
 * ========================================================================== */
(function (global) {
  'use strict';

  var VERSION = '1.0.0';
  var ICONS = {
    info: 'bi-info-circle-fill',
    success: 'bi-check-circle-fill',
    warning: 'bi-exclamation-triangle-fill',
    danger: 'bi-x-octagon-fill'
  };

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function el(sel) {
    if (!sel) return null;
    return typeof sel === 'string' ? document.querySelector(sel) : sel;
  }

  /* ---------------------------------------------------------------- Toast */
  function toastHost() {
    var host = document.querySelector('.stx-toast-host');
    if (host) return host;
    host = document.createElement('div');
    host.className = 'stx-toast-host';
    host.setAttribute('role', 'status');
    host.setAttribute('aria-live', 'polite');
    document.body.appendChild(host);
    return host;
  }

  function toast(msg, type, opts) {
    type = ICONS[type] ? type : 'info';
    opts = opts || {};

    // 全站通知统一：已有 BKP.toast 时委托，避免两套视觉
    if (global.BKP && typeof global.BKP.toast === 'function' && !opts.force) {
      try { global.BKP.toast(msg, type === 'danger' ? 'error' : type); return; } catch (e) { /* 落到自建实现 */ }
    }

    var host = toastHost();
    var node = document.createElement('div');
    node.className = 'stx-toast stx-toast--' + type;
    node.innerHTML =
      '<i class="bi ' + ICONS[type] + '"></i>' +
      '<div class="stx-toast-body">' + escapeHtml(msg) + '</div>' +
      '<button type="button" class="stx-toast-close" aria-label="关闭">&times;</button>';

    function close() {
      if (!node.parentNode || node.classList.contains('is-leaving')) return;
      node.classList.add('is-leaving');
      setTimeout(function () { if (node.parentNode) node.parentNode.removeChild(node); }, 180);
    }

    node.querySelector('.stx-toast-close').addEventListener('click', close);
    host.appendChild(node);

    var ms = opts.duration != null ? opts.duration : (type === 'danger' ? 7000 : 3600);
    if (ms > 0) setTimeout(close, ms);
    return { close: close, el: node };
  }

  /* ---------------------------------------------------------------- Modal */
  /* 旧结构（Bootstrap）兼容：JS 动态拼接的 div.modal.fade 无需改写字符串，
     STX.modal() 会就地升级为「宿主 div > dialog.stx-modal」，
     原变量与 host.querySelector('#id') 查询路径全部保持有效。 */
  var LEGACY_CLASS = {
    'modal-header': 'stx-modal-head',
    'modal-body': 'stx-modal-body',
    'modal-footer': 'stx-modal-foot',
    'modal-title': 'stx-modal-title'
  };
  var LEGACY_SIZE = [
    ['modal-fullscreen', 'stx-modal--full'],
    ['modal-xl', 'stx-modal--xl'],
    ['modal-lg', 'stx-modal--lg'],
    ['modal-sm', 'stx-modal--sm']
  ];

  function remapLegacyNode(node) {
    var cls = node.classList;
    if (cls) {
      for (var k in LEGACY_CLASS) {
        if (cls.contains(k)) { cls.remove(k); cls.add(LEGACY_CLASS[k]); }
      }
      if (cls.contains('btn-close')) {
        cls.remove('btn-close');
        cls.add('stx-modal-x');
        node.setAttribute('data-close', '');
        if (!node.getAttribute('aria-label')) node.setAttribute('aria-label', '关闭');
        if (!(node.innerHTML || '').trim()) node.innerHTML = '<i class="bi bi-x-lg"></i>';
        return node;
      }
      cls.remove('modal-dialog-centered');
      cls.remove('modal-dialog-scrollable');
    }
    var kids = node.children || [];
    for (var i = 0; i < kids.length; i++) remapLegacyNode(kids[i]);
    return node;
  }

  function upgradeLegacy(host) {
    if (host.__stxDlg) return host.__stxDlg;
    var content = host.querySelector('.modal-content');
    if (!content) return null;
    var layer = host.querySelector('.modal-dialog');
    var size = '';
    if (layer) {
      for (var i = 0; i < LEGACY_SIZE.length; i++) {
        if (layer.classList.contains(LEGACY_SIZE[i][0])) { size = ' ' + LEGACY_SIZE[i][1]; break; }
      }
    }
    var dlg = document.createElement('dialog');
    dlg.className = 'stx-modal' + size;
    while (content.firstChild) {
      var child = content.firstChild;
      dlg.appendChild(child.nodeType === 1 ? remapLegacyNode(child) : child);
    }
    host.innerHTML = '';
    host.className = 'stx-modal-host';
    host.removeAttribute('tabindex');
    host.removeAttribute('aria-hidden');
    host.appendChild(dlg);
    host.__stxDlg = dlg;
    dlg.__stxHost = host;
    return dlg;
  }

  function modal(target) {
    var node = el(target);
    if (!node) return null;
    var dlg = node;
    if (node.tagName !== 'DIALOG') {
      dlg = upgradeLegacy(node);
      if (!dlg) return null;
    }

    function sync() {
      document.body.classList.toggle('stx-modal-open',
        !!document.querySelector('dialog.stx-modal[open]:not([data-inline-editor])'));
    }

    function show() {
      if (dlg.hasAttribute('data-inline-editor')) {
        if (!dlg.isConnected) {
          (document.querySelector('main') || document.body).appendChild(dlg);
        }
        if (!dlg.open) {
          dlg.__stxOpener = document.activeElement;
          dlg.show();
        }
        dlg.scrollIntoView({ behavior: 'smooth', block: 'start' });
        return dlg;
      }
      // 动态弹窗可能尚未挂载（未 appendChild 就 show），showModal 会抛 InvalidStateError
      if (!dlg.isConnected) document.body.appendChild(dlg.__stxHost || dlg);
      if (typeof dlg.showModal === 'function') {
        if (!dlg.open) {
          try { dlg.showModal(); } catch (e) { dlg.setAttribute('open', ''); }
        }
      } else {
        dlg.setAttribute('open', '');   // 极老浏览器降级
      }
      sync();
      // 自动聚焦首个可交互元素：键盘用户不用 Tab 一片
      var focusable = dlg.querySelector('[autofocus], input:not([type=hidden]), select, textarea, .stx-btn');
      if (focusable && typeof focusable.focus === 'function') {
        setTimeout(function () { try { focusable.focus(); } catch (e) {} }, 30);
      }
      return dlg;
    }

    function close(value) {
      if (dlg.hasAttribute('data-inline-editor') && dlg.__stxOpener &&
          dlg.__stxOpener.isConnected) {
        dlg.__stxOpener.focus({ preventScroll: true });
      }
      if (typeof dlg.close === 'function' && dlg.open) dlg.close(value);
      else { dlg.removeAttribute('open'); closeEvent(); }
      return dlg;
    }

    // 冒泡：旧代码常把 stx:closed 绑在动态弹窗的宿主 div 或 document 上
    function closeEvent() { sync(); dlg.dispatchEvent(new Event('stx:closed', { bubbles: true })); }

    if (!dlg.__stxBound) {
      dlg.__stxBound = true;
      dlg.addEventListener('close', closeEvent);
      dlg.addEventListener('click', function (ev) {
        // 声明式关闭：任意后代带 data-close（对应 Bootstrap 的 data-bs-dismiss="modal"）
        var closer = ev.target.closest ? ev.target.closest('[data-close]') : null;
        if (closer && dlg.contains(closer)) {
          if (closer.tagName === 'A') ev.preventDefault();
          close();
          return;
        }
        // 点击遮罩关闭：命中 dialog 自身（而非内部容器）即视为遮罩
        if (ev.target === dlg) {
          var rect = dlg.getBoundingClientRect();
          var inside = ev.clientX >= rect.left && ev.clientX <= rect.right &&
                       ev.clientY >= rect.top && ev.clientY <= rect.bottom;
          if (!inside) close();
        }
      });
    }

    return { el: dlg, show: show, close: close, toggle: function () { dlg.open ? close() : show(); } };
  }

  /* -------------------------------------------------------------- Confirm */
  function confirmDialog(opts) {
    opts = opts || {};
    var danger = !!opts.danger;

    return new Promise(function (resolve) {
      var dlg = document.createElement('dialog');
      dlg.className = 'stx-modal stx-modal--sm';
      dlg.innerHTML =
        '<div class="stx-modal-head">' +
          '<h3 class="stx-modal-title"><i class="bi ' + (danger ? 'bi-exclamation-triangle' : 'bi-question-circle') + '"></i>' +
            escapeHtml(opts.title || '确认操作') + '</h3>' +
        '</div>' +
        '<div class="stx-modal-body">' + (opts.html || escapeHtml(opts.message || '')) + '</div>' +
        '<footer class="stx-modal-foot">' +
          '<button type="button" class="stx-btn stx-btn--outline" data-act="cancel">' +
            escapeHtml(opts.cancelText || '取消') + '</button>' +
          '<button type="button" class="stx-btn ' + (danger ? 'stx-btn--danger' : '') + '" data-act="ok">' +
            escapeHtml(opts.okText || '确定') + '</button>' +
        '</footer>';

      document.body.appendChild(dlg);

      function done(v) {
        try { dlg.close(); } catch (e) { dlg.removeAttribute('open'); }
        setTimeout(function () { if (dlg.parentNode) dlg.parentNode.removeChild(dlg); }, 0);
        document.body.classList.toggle('stx-modal-open', !!document.querySelector('dialog.stx-modal[open]:not([data-inline-editor])'));
        resolve(v);
      }

      dlg.querySelector('[data-act="cancel"]').addEventListener('click', function () { done(false); });
      dlg.querySelector('[data-act="ok"]').addEventListener('click', function () { done(true); });
      dlg.addEventListener('cancel', function (ev) { ev.preventDefault(); done(false); });   // ESC

      if (typeof dlg.showModal === 'function') dlg.showModal();
      else dlg.setAttribute('open', '');
      document.body.classList.add('stx-modal-open');
      setTimeout(function () {
        var btn = dlg.querySelector('[data-act="ok"]');
        if (btn) try { btn.focus(); } catch (e) {}
      }, 30);
    });
  }

  /* -------------------------------------------------------------- Loading */
  function setLoading(btn, on) {
    btn = el(btn);
    if (!btn) return;
    if (on) {
      btn.classList.add('is-loading');
      if (btn.tagName === 'BUTTON') btn.disabled = true;
    } else {
      btn.classList.remove('is-loading');
      if (btn.tagName === 'BUTTON') btn.disabled = false;
    }
  }

  /* ---------------------------------------------------------- Field error */
  function setError(field, msg) {
    var f = el(field);
    if (!f) return;
    var wrapper = f.closest ? (f.closest('.stx-field') || f) : f;
    wrapper.classList.add('is-invalid');
    wrapper.classList.remove('is-valid');
    var tip = wrapper.querySelector('.stx-error');
    if (!tip) {
      tip = document.createElement('p');
      tip.className = 'stx-error';
      wrapper.appendChild(tip);
    }
    tip.innerHTML = '<i class="bi bi-exclamation-circle"></i>' + escapeHtml(msg || '');
  }

  function clearError(field) {
    var f = el(field);
    if (!f) return;
    var wrapper = f.closest ? (f.closest('.stx-field') || f) : f;
    wrapper.classList.remove('is-invalid');
    var tip = wrapper.querySelector('.stx-error');
    if (tip && tip.parentNode) tip.parentNode.removeChild(tip);
  }

  /* ------------------------------------------------------------------ 导出 */
  global.STX = {
    version: VERSION,
    toast: toast,
    modal: modal,
    confirm: confirmDialog,
    setLoading: setLoading,
    setError: setError,
    clearError: clearError,
    escape: escapeHtml
  };
})(typeof window !== 'undefined' ? window : this);
