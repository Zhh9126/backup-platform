/* 角色菜单分配。操作权限由现有 RBAC 权限点继续校验。 */
(function () {
  "use strict";
  const root = document.getElementById("faRoot");
  if (!root || !window.BKP) return;
  const esc = BKP.esc;
  let state, menu, selectedRole, selectedUser = "";
  const byId = id => document.getElementById(id);
  const leaves = () => state.menu_catalog.filter(m => m.path);
  const allIds = () => leaves().map(m => m.id);
  const roleIds = role => menu.roles[role] || state.role_menu_defaults[role] || [];
  const userRole = user => (state.users.find(u => u.username === user) || {}).role;
  const userIds = user => menu.users[user] || roleIds(userRole(user));
  const checked = box => Array.from(box.querySelectorAll("[data-mid]:checked")).map(c => c.dataset.mid);
  function notice(text, bad) {
    const el = byId("faMsg");
    el.textContent = text;
    el.className = "stx-alert " + (bad ? "stx-alert--danger" : "stx-alert--success");
  }
  function stash() {
    if (selectedRole && byId("faRoleMode").value === "custom") {
      menu.roles[selectedRole] = checked(byId("faRoleBox"));
    }
    if (selectedUser && byId("faUserMode").value === "custom") {
      menu.users[selectedUser] = checked(byId("faUserBox"));
    }
    menu.enabled = Object.fromEntries(allIds().map(id => [
      id, byId("faPlatform").querySelector('[data-mid="' + id + '"]').checked
    ]));
  }
  function tree(ids, disabled, scope) {
    const selected = new Set(ids);
    function leaf(m) {
      const protectedMenu = m.id === "dashboard" ||
        (scope === "role" && selectedRole === "admin" && ["settings", "users"].includes(m.id)) ||
        (scope === "user" && userRole(selectedUser) === "admin" && ["settings", "users"].includes(m.id));
      return '<label class="fa-leaf"><input class="stx-checkbox" type="checkbox" data-mid="' + esc(m.id) +
        '"' + (protectedMenu || selected.has(m.id) ? " checked" : "") +
        (disabled || protectedMenu ? " disabled" : "") + '> <span>' + esc(m.name) +
        '</span>' + (protectedMenu ? '<small>保留</small>' : "") + '</label>';
    }
    const sections = [...new Set(leaves().map(m => m.section))];
    return sections.map(section => {
      let html = '<section class="fa-section"><h6>' + esc(section) + '</h6>';
      const top = state.menu_catalog.filter(m => m.section === section && !m.parent);
      top.forEach(m => {
        if (m.path) html += leaf(m);
        else {
          const children = leaves().filter(c => c.parent === m.id);
          html += '<div class="fa-branch"><label class="fa-parent"><input class="stx-checkbox" type="checkbox" data-parent="' +
            esc(m.id) + '"' + (disabled ? " disabled" : "") + '> ' + esc(m.name) +
            '</label><div class="fa-children">' + children.map(leaf).join("") + '</div></div>';
        }
      });
      return html + '</section>';
    }).join("");
  }
  function updateParents(box) {
    box.querySelectorAll("[data-parent]").forEach(parent => {
      const children = Array.from(parent.closest(".fa-branch").querySelectorAll("[data-mid]"));
      parent.checked = children.every(c => c.checked);
      parent.indeterminate = children.some(c => c.checked) && !parent.checked;
    });
  }
  function renderTrees() {
    const active = leaves().filter(m => menu.enabled[m.id] !== false).map(m => m.id);
    byId("faPlatform").innerHTML = tree(active, false, "platform");
    const customRole = Object.hasOwn(menu.roles, selectedRole);
    byId("faRoleMode").value = customRole ? "custom" : "inherit";
    byId("faRoleBox").innerHTML = tree(roleIds(selectedRole), !customRole, "role");
    const customUser = selectedUser && Object.hasOwn(menu.users, selectedUser);
    byId("faUserMode").value = customUser ? "custom" : "inherit";
    byId("faUserMode").disabled = !selectedUser;
    byId("faUserBox").innerHTML = selectedUser ? tree(userIds(selectedUser), !customUser, "user")
      : '<p class="text-muted">选择用户后可查看其角色继承，或单独分配菜单。</p>';
    root.querySelectorAll(".fa-tree").forEach(updateParents);
    byId("faSummary").textContent = "已启用 " + active.length + " / " + leaves().length + " 个菜单";
  }
  function panel(title, controls, id) {
    return '<div class="fa-panel"><h5>' + title + '</h5>' + controls +
      '<div class="fa-tree" id="' + id + '"></div></div>';
  }
  function selectors() {
    return '<label class="stx-label" for="faRole">角色</label><select class="stx-select" id="faRole">' +
      state.roles.map(role => '<option value="' + esc(role) + '">' + esc(state.role_labels[role] || role) + '</option>').join("") +
      '</select><label class="stx-label mt-3" for="faRoleMode">分配方式</label><select class="stx-select" id="faRoleMode">' +
      '<option value="inherit">使用角色默认菜单</option><option value="custom">自定义一、二级菜单</option></select>';
  }
  function render() {
    root.innerHTML = '<p class="form-text-hint">一级菜单支持整组选择，二级菜单支持独立分配。用户可继承角色或单独分配。菜单授权控制页面与业务接口，执行操作仍需对应角色权限。</p>' +
      '<div class="stx-alert d-none" id="faMsg" role="status"></div>' +
      '<div class="fa-toolbar"><label class="stx-label" for="faSearch">查找菜单</label><input id="faSearch" class="stx-input" placeholder="输入菜单名称">' +
      '<span class="text-muted" id="faSummary"></span></div><div class="fa-layout">' +
      panel("平台菜单开关", '<p class="text-muted small">关闭后对所有普通账号生效。</p><div class="fa-actions"><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-select="faPlatform">全选</button><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-clear="faPlatform">清空可选项</button></div>', "faPlatform") +
      panel("按角色分配", selectors() + '<div class="fa-actions"><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-select="faRoleBox">全选</button><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-clear="faRoleBox">清空可选项</button></div>', "faRoleBox") +
      panel("按用户分配", '<label class="stx-label" for="faUser">用户</label><select class="stx-select" id="faUser"><option value="">请选择用户</option>' +
        state.users.map(u => '<option value="' + esc(u.username) + '">' + esc(u.username) + ' · ' + esc(state.role_labels[u.role] || u.role) + '</option>').join("") +
        '</select><label class="stx-label mt-3" for="faUserMode">分配方式</label><select class="stx-select" id="faUserMode"><option value="inherit">继承用户所属角色</option><option value="custom">单独分配菜单</option></select>' +
        '<div class="fa-actions"><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-select="faUserBox">全选</button><button type="button" class="stx-btn stx-btn--outline stx-btn--sm" data-clear="faUserBox">清空可选项</button></div>', "faUserBox") +
      '</div><div class="fa-footer"><button type="button" class="stx-btn" id="faSave">保存菜单权限</button><span class="text-muted small">角色与用户分配保存后，对已有登录会话的后续请求生效。超级管理员保留系统参数与用户管理入口。</span></div>';
    selectedRole = byId("faRole").value;
    renderTrees();
    byId("faRole").onchange = () => { stash(); selectedRole = byId("faRole").value; renderTrees(); };
    byId("faUser").onchange = () => { stash(); selectedUser = byId("faUser").value; renderTrees(); };
    byId("faRoleMode").onchange = () => {
      stash();
      if (byId("faRoleMode").value === "custom") menu.roles[selectedRole] = [...roleIds(selectedRole)];
      else delete menu.roles[selectedRole];
      renderTrees();
    };
    byId("faUserMode").onchange = () => {
      stash();
      if (byId("faUserMode").value === "custom") menu.users[selectedUser] = [...userIds(selectedUser)];
      else delete menu.users[selectedUser];
      renderTrees();
    };
    root.addEventListener("change", e => {
      if (e.target.dataset.parent) {
        e.target.closest(".fa-branch").querySelectorAll("[data-mid]").forEach(c => {
          if (!c.disabled) c.checked = e.target.checked;
        });
      }
      const box = e.target.closest(".fa-tree");
      if (box) updateParents(box);
    });
    root.addEventListener("click", e => {
      const button = e.target.closest("[data-select], [data-clear]");
      if (!button) return;
      const box = byId(button.dataset.select || button.dataset.clear);
      box.querySelectorAll("[data-mid]").forEach(c => {
        if (!c.disabled) c.checked = Boolean(button.dataset.select);
      });
      updateParents(box);
    });
    byId("faSearch").oninput = e => {
      const query = e.target.value.trim().toLowerCase();
      root.querySelectorAll(".fa-leaf").forEach(label => {
        label.hidden = !label.textContent.toLowerCase().includes(query);
      });
    };
    byId("faSave").onclick = async () => {
      stash();
      const button = byId("faSave");
      button.disabled = true;
      try {
        // 新菜单授权替代角色的旧功能项分配，平台功能开关同步到细化后的菜单。
        leaves().forEach(m => {
          const siblings = leaves().filter(x => x.feature === m.feature);
          state.config.enabled[m.feature] = siblings.some(x => menu.enabled[x.id] !== false);
        });
        state.config.menus = menu;
        const response = await BKP.api("POST", "/api/rbac/features", state.config);
        state.config = response.config;
        menu = state.config.menus;
        renderTrees();
        BKP._perms = null;
        await BKP.applyMenuPerms();
        notice("菜单权限已保存。已登录用户的后续页面和接口请求立即按新分配校验。");
      } catch (e) {
        notice("保存失败：" + e.message, true);
      } finally {
        button.disabled = false;
      }
    };
  }
  BKP.api("GET", "/api/rbac/features").then(data => {
    state = data;
    menu = state.config.menus || { enabled: {}, roles: {}, users: {} };
    if (!state.config.menus) {
      leaves().forEach(m => { menu.enabled[m.id] = state.config.enabled[m.feature] !== false; });
    }
    render();
  }).catch(e => {
    root.textContent = "加载菜单权限失败：" + e.message;
  });
})();
