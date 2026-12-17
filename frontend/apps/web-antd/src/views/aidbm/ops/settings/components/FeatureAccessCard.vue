<script lang="ts" setup>
/**
 * 系统设置 · 角色与菜单权限（按需启用 + 权限分离）。
 * 平台菜单开关 / 按角色分配 / 按用户分配；保存后对已登录用户的后续请求生效。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Button,
  Card,
  Checkbox,
  message,
  Select,
  Tabs,
  TabPane,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';

import { failBody, toastError } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsFeatureAccess' });

const state = ref<Record<string, any>>({});
const loading = ref(false);
const saving = ref(false);
const msg = ref('');
const msgOk = ref(true);
const activeTab = ref('platform');

const menu = reactive<Record<string, any>>({ enabled: {}, roles: {}, users: {} });

const selectedRole = ref('');
const roleMode = ref('inherit');
const roleChecked = ref<string[]>([]);
const selectedUser = ref<string | undefined>(undefined);
const userMode = ref('inherit');
const userChecked = ref<string[]>([]);

const leafMenus = computed<any[]>(() => {
  const catalog = Array.isArray(state.value.menu_catalog) ? state.value.menu_catalog : [];
  return catalog.filter((m: any) => m.path);
});
const sections = computed<string[]>(() => {
  const out: string[] = [];
  for (const m of leafMenus.value) {
    const s = m.section || '其他';
    if (!out.includes(s)) out.push(s);
  }
  return out;
});
const roleOptions = computed(() =>
  (state.value.roles || []).map((r: string) => ({
    label: `${state.value.role_labels?.[r] || r}（${r}）`,
    value: r,
  })),
);
const userOptions = computed(() =>
  (state.value.users || []).map((u: any) => ({
    label: `${u.username}（${u.role}）`,
    value: u.username,
  })),
);
const summaryText = computed(() => {
  const enabled = leafMenus.value.filter((m) => menu.enabled[m.id] !== false).length;
  return `已启用 ${enabled} / ${leafMenus.value.length} 个菜单`;
});

function menuIdsBySection(section: string): any[] {
  return leafMenus.value.filter((m) => (m.section || '其他') === section);
}

function roleMenuIds(role: string): string[] {
  if (Array.isArray(menu.roles?.[role])) return menu.roles[role];
  const defs = state.value.role_menu_defaults?.[role];
  return Array.isArray(defs) ? defs : [];
}

function userRole(username: string): string {
  const u = (state.value.users || []).find((x: any) => x.username === username);
  return u?.role || '';
}

function userMenuIds(username: string): string[] {
  if (Array.isArray(menu.users?.[username])) return menu.users[username];
  return roleMenuIds(userRole(username));
}

function protectedMenu(id: string, scope: 'role' | 'user'): boolean {
  if (id === 'dashboard') return true;
  if (scope === 'role' && selectedRole.value === 'admin' && ['settings', 'users'].includes(id)) return true;
  if (scope === 'user' && userRole(String(selectedUser.value || '')) === 'admin' && ['settings', 'users'].includes(id)) return true;
  return false;
}

function platformToggle(id: string, event: any): void {
  menu.enabled[id] = !!event?.target?.checked;
}

function loadRoleSelection(): void {
  const role = selectedRole.value;
  if (!role) return;
  if (Object.hasOwn(menu.roles || {}, role)) {
    roleMode.value = 'custom';
    roleChecked.value = [...roleMenuIds(role)];
  } else {
    roleMode.value = 'inherit';
    roleChecked.value = roleMenuIds(role);
  }
}

function loadUserSelection(): void {
  const user = selectedUser.value;
  if (!user) {
    userMode.value = 'inherit';
    userChecked.value = [];
    return;
  }
  if (Object.hasOwn(menu.users || {}, user)) {
    userMode.value = 'custom';
    userChecked.value = [...userMenuIds(user)];
  } else {
    userMode.value = 'inherit';
    userChecked.value = userMenuIds(user);
  }
}

function stashRole(): void {
  const role = selectedRole.value;
  if (!role) return;
  if (roleMode.value === 'custom') menu.roles[role] = [...roleChecked.value];
}

function stashUser(): void {
  const user = selectedUser.value;
  if (!user) return;
  if (userMode.value === 'custom') menu.users[user] = [...userChecked.value];
}

function onRoleChange(): void {
  loadRoleSelection();
}
function onRoleModeChange(value: unknown): void {
  const mode = String(value);
  roleMode.value = mode;
  const role = selectedRole.value;
  if (!role) return;
  if (mode === 'custom') {
    if (!Array.isArray(menu.roles[role])) menu.roles[role] = [...roleMenuIds(role)];
    roleChecked.value = [...(menu.roles[role] || [])];
  } else {
    delete menu.roles[role];
    roleChecked.value = roleMenuIds(role);
  }
}
function onUserChange(): void {
  loadUserSelection();
}
function onUserModeChange(value: unknown): void {
  const mode = String(value);
  userMode.value = mode;
  const user = selectedUser.value;
  if (!user) return;
  if (mode === 'custom') {
    if (!Array.isArray(menu.users[user])) menu.users[user] = [...userMenuIds(user)];
    userChecked.value = [...(menu.users[user] || [])];
  } else {
    delete menu.users[user];
    userChecked.value = userMenuIds(user);
  }
}

function onRoleCheck(id: string, event: any): void {
  const checked = !!event?.target?.checked;
  if (checked) {
    if (!roleChecked.value.includes(id)) roleChecked.value = [...roleChecked.value, id];
  } else {
    roleChecked.value = roleChecked.value.filter((x) => x !== id);
  }
}
function onUserCheck(id: string, event: any): void {
  const checked = !!event?.target?.checked;
  if (checked) {
    if (!userChecked.value.includes(id)) userChecked.value = [...userChecked.value, id];
  } else {
    userChecked.value = userChecked.value.filter((x) => x !== id);
  }
}

function roleIsChecked(id: string): boolean {
  return protectedMenu(id, 'role') || roleChecked.value.includes(id);
}
function userIsChecked(id: string): boolean {
  return protectedMenu(id, 'user') || userChecked.value.includes(id);
}

function selectAll(target: 'platform' | 'role' | 'user'): void {
  if (target === 'platform') {
    for (const m of leafMenus.value) menu.enabled[m.id] = true;
  } else if (target === 'role') {
    roleChecked.value = leafMenus.value
      .filter((m) => !protectedMenu(m.id, 'role'))
      .map((m) => m.id);
  } else {
    userChecked.value = leafMenus.value
      .filter((m) => !protectedMenu(m.id, 'user'))
      .map((m) => m.id);
  }
}

function clearAll(target: 'platform' | 'role' | 'user'): void {
  if (target === 'platform') {
    for (const m of leafMenus.value) {
      if (m.id !== 'dashboard') menu.enabled[m.id] = false;
    }
  } else if (target === 'role') {
    roleChecked.value = leafMenus.value
      .filter((m) => protectedMenu(m.id, 'role'))
      .map((m) => m.id);
  } else {
    userChecked.value = leafMenus.value
      .filter((m) => protectedMenu(m.id, 'user'))
      .map((m) => m.id);
  }
}

async function save(): Promise<void> {
  stashRole();
  stashUser();
  saving.value = true;
  msg.value = '';
  try {
    const cfg: Record<string, any> = JSON.parse(JSON.stringify(state.value.config || {}));
    cfg.enabled = cfg.enabled || {};
    cfg.roles = cfg.roles || {};
    cfg.users = cfg.users || {};
    // 同 feature 的叶子菜单全关才算该功能项关闭
    for (const m of leafMenus.value) {
      const siblings = leafMenus.value.filter((x) => x.feature === m.feature);
      if (m.feature) {
        cfg.enabled[m.feature] = siblings.some((x) => menu.enabled[x.id] !== false);
      }
    }
    cfg.menus = {
      enabled: { ...menu.enabled },
      roles: JSON.parse(JSON.stringify(menu.roles || {})),
      users: JSON.parse(JSON.stringify(menu.users || {})),
    };
    const r = await api.saveFeatureAccess(cfg);
    if (failBody(r, '保存失败')) {
      msgOk.value = false;
      msg.value = '保存失败';
      return;
    }
    state.value.config = r?.config || cfg;
    await load(true);
    msgOk.value = true;
    msg.value = '菜单权限已保存。已登录用户的后续页面和接口请求立即按新分配校验（刷新页面后菜单生效）。';
    message.success('菜单权限已保存');
  } catch (error) {
    msgOk.value = false;
    msg.value = `保存失败：${(error as Error).message}`;
    toastError(error, '保存失败');
  } finally {
    saving.value = false;
  }
}

async function load(keepMessage = false): Promise<void> {
  loading.value = true;
  if (!keepMessage) msg.value = '';
  try {
    const data = await api.getFeatureAccess();
    if (failBody(data, '加载菜单权限失败')) return;
    state.value = data || {};
    const cfg = data?.config || {};
    const menus = cfg.menus || { enabled: {}, roles: {}, users: {} };
    menu.enabled = { ...(menus.enabled || {}) };
    menu.roles = { ...(menus.roles || {}) };
    menu.users = { ...(menus.users || {}) };
    const leaves: any[] = Array.isArray(data?.menu_catalog)
      ? data.menu_catalog.filter((m: any) => m.path)
      : [];
    if (!cfg.menus) {
      for (const m of leaves) {
        menu.enabled[m.id] = cfg.enabled ? cfg.enabled[m.feature] !== false : true;
      }
    }
    if (!selectedRole.value) selectedRole.value = state.value.roles?.[0] || '';
    loadRoleSelection();
    loadUserSelection();
  } catch (error) {
    msgOk.value = false;
    msg.value = `加载菜单权限失败：${(error as Error).message}`;
    toastError(error, '加载菜单权限失败');
  } finally {
    loading.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <Card size="small" :loading="loading" title="角色与菜单权限">
    <div class="text-xs text-gray-500">
      一级菜单支持整组选择，二级菜单支持独立分配。用户可继承角色或单独分配。菜单授权控制页面与业务接口，执行操作仍需对应角色权限。
      <span class="ml-2">· {{ summaryText }}</span>
    </div>
    <div class="mt-2 flex flex-wrap items-center gap-2">
      <Button type="primary" :loading="saving" @click="save">保存菜单权限</Button>
      <Button @click="load()">重新加载</Button>
      <span :class="['text-xs', msgOk ? 'text-green-600' : 'text-red-600']">{{ msg }}</span>
    </div>

    <Tabs v-model:activeKey="activeTab" class="mt-2">
      <TabPane key="platform" tab="平台菜单开关">
        <div class="mb-2 flex items-center gap-2">
          <Button @click="selectAll('platform')">全选</Button>
          <Button @click="clearAll('platform')">清空可选项</Button>
          <span class="text-xs text-gray-500">关闭后对所有普通账号生效（dashboard 恒开）。</span>
        </div>
        <div class="space-y-2">
          <div v-for="s in sections" :key="s">
            <div class="mb-1 text-xs font-semibold">{{ s }}</div>
            <div class="flex flex-wrap gap-x-4 gap-y-1">
              <label v-for="m in menuIdsBySection(s)" :key="m.id" class="flex items-center gap-1 text-xs">
                <Checkbox
                  :checked="menu.enabled[m.id] !== false || m.id === 'dashboard'"
                  :disabled="m.id === 'dashboard'"
                  @change="platformToggle(m.id, $event)"
                />
                {{ m.name }}
                <span v-if="m.id === 'dashboard'" class="text-gray-400">保留</span>
              </label>
            </div>
          </div>
        </div>
      </TabPane>

      <TabPane key="role" tab="按角色分配">
        <div class="mb-2 flex flex-wrap items-center gap-2">
          <span class="text-xs text-gray-500">角色</span>
          <Select v-model:value="selectedRole" :options="roleOptions" class="w-64" @change="onRoleChange" />
          <span class="text-xs text-gray-500">分配方式</span>
          <Select
            v-model:value="roleMode"
            :options="[
              { label: '使用角色默认菜单', value: 'inherit' },
              { label: '自定义一、二级菜单', value: 'custom' },
            ]"
            class="w-48"
            @change="onRoleModeChange"
          />
          <Button :disabled="roleMode !== 'custom'" @click="selectAll('role')">全选</Button>
          <Button :disabled="roleMode !== 'custom'" @click="clearAll('role')">清空可选项</Button>
        </div>
        <div class="space-y-2">
          <div v-for="s in sections" :key="s">
            <div class="mb-1 text-xs font-semibold">{{ s }}</div>
            <div class="flex flex-wrap gap-x-4 gap-y-1">
              <label v-for="m in menuIdsBySection(s)" :key="m.id" class="flex items-center gap-1 text-xs">
                <Checkbox
                  :checked="roleIsChecked(m.id)"
                  :disabled="roleMode !== 'custom' || protectedMenu(m.id, 'role')"
                  @change="onRoleCheck(m.id, $event)"
                />
                {{ m.name }}
                <span v-if="protectedMenu(m.id, 'role')" class="text-gray-400">保留</span>
              </label>
            </div>
          </div>
        </div>
      </TabPane>

      <TabPane key="user" tab="按用户分配">
        <div class="mb-2 flex flex-wrap items-center gap-2">
          <span class="text-xs text-gray-500">用户</span>
          <Select
            v-model:value="selectedUser"
            :options="userOptions"
            placeholder="请选择用户"
            show-search
            option-filter-prop="label"
            class="w-56"
            @change="onUserChange"
          />
          <span class="text-xs text-gray-500">分配方式</span>
          <Select
            v-model:value="userMode"
            :options="[
              { label: '继承用户所属角色', value: 'inherit' },
              { label: '单独分配菜单', value: 'custom' },
            ]"
            class="w-44"
            :disabled="!selectedUser"
            @change="onUserModeChange"
          />
          <Button :disabled="!selectedUser || userMode !== 'custom'" @click="selectAll('user')">全选</Button>
          <Button :disabled="!selectedUser || userMode !== 'custom'" @click="clearAll('user')">清空可选项</Button>
        </div>
        <div v-if="!selectedUser" class="text-xs text-gray-500">选择用户后可查看其角色继承，或单独分配菜单。</div>
        <div v-else class="space-y-2">
          <div v-for="s in sections" :key="s">
            <div class="mb-1 text-xs font-semibold">{{ s }}</div>
            <div class="flex flex-wrap gap-x-4 gap-y-1">
              <label v-for="m in menuIdsBySection(s)" :key="m.id" class="flex items-center gap-1 text-xs">
                <Checkbox
                  :checked="userIsChecked(m.id)"
                  :disabled="userMode !== 'custom' || protectedMenu(m.id, 'user')"
                  @change="onUserCheck(m.id, $event)"
                />
                {{ m.name }}
                <span v-if="protectedMenu(m.id, 'user')" class="text-gray-400">保留</span>
              </label>
            </div>
          </div>
        </div>
      </TabPane>
    </Tabs>
  </Card>
</template>
