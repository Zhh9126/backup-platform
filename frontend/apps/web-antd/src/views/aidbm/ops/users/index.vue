<script lang="ts" setup>
/**
 * 用户与角色管理（旧 /users，RBAC）。
 * 覆盖：用户 CRUD、附加权限字符串、重置密码、启用/停用、首次登录改密标记、
 * 角色说明与权限点提示。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  message,
  Modal,
  Select,
  Switch,
  Table,
  Tag,
  Textarea,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import { asList, formatDateTime } from '#/utils/aidbm';

import { failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmOpsUsers' });

const ROLE_DEFAULTS: Record<string, string> = {
  admin: '全部权限（三员合一，内置账号不可删除）',
  sys_admin: '系统管理员：业务运维全权，不能管用户与安全配置',
  sec_admin: '安全保密管理员：用户管理 · 系统设置 · 安全配置',
  audit_admin: '审计管理员：全站只读 + 日志审计',
  operator: '操作员：备份 · 恢复 · 同步 · 克隆 · 对比 · 部署',
  viewer: '只读：仅查看，不可执行任何操作',
};

const loading = ref(false);
const users = ref<any[]>([]);
const permKeys = ref<string[]>([]);
const roleLabels = ref<Record<string, string>>({});
const roles = ref<string[]>([]);
const passwordPolicyEnabled = ref(false);
const guideOpen = ref(true);

const editOpen = ref(false);
const saving = ref(false);
const editingId = ref<number | null>(null);
const form = reactive<Record<string, any>>({
  username: '',
  display_name: '',
  email: '',
  password: '',
  role: 'viewer',
  enabled: true,
  must_change_password: false,
  permissions: '',
});

const pwdOpen = ref(false);
const pwdSaving = ref(false);
const pwdUserId = ref<number | null>(null);
const pwdUsername = ref('');
const newPassword = ref('');

const roleOptions = computed(() =>
  (roles.value.length > 0 ? roles.value : Object.keys(ROLE_DEFAULTS)).map((r) => ({
    label: `${r}（${roleLabels.value[r] || ROLE_DEFAULTS[r] || r}）`,
    value: r,
  })),
);

const permHint = computed(() => permKeys.value.join(' · '));

const columns = [
  { title: 'ID', key: 'idx', width: 60 },
  { title: '用户名', dataIndex: 'username', key: 'username', width: 160 },
  { title: '显示名', dataIndex: 'display_name', key: 'display_name' },
  { title: '角色', dataIndex: 'role', key: 'role', width: 180 },
  { title: '邮箱', dataIndex: 'email', key: 'email' },
  { title: '状态', dataIndex: 'enabled', key: 'enabled', width: 90 },
  { title: '最近登录', dataIndex: 'last_login_at', key: 'last_login_at', width: 170 },
  { title: '操作', key: 'actions', width: 230 },
];

function showTotal(total: number): string {
  return `共 ${total} 条`;
}

function roleLabel(role: string): string {
  return roleLabels.value[role] || ROLE_DEFAULTS[role] || role;
}

function loadGuideState(): void {
  try {
    const saved = localStorage.getItem('aidbm_users_guide');
    guideOpen.value = saved !== '0';
  } catch {
    guideOpen.value = true;
  }
}

function toggleGuide(next: boolean): void {
  guideOpen.value = next;
  try {
    localStorage.setItem('aidbm_users_guide', next ? '1' : '0');
  } catch {
    // ignore
  }
}

async function loadMeta(): Promise<void> {
  try {
    const r = await api.getRbacPermissions();
    permKeys.value = Array.isArray(r?.permissions)
      ? r.permissions.map((p: any) => p.key).filter(Boolean)
      : [];
    if (Array.isArray(r?.roles)) roles.value = r.roles;
    if (r?.role_labels && typeof r.role_labels === 'object') {
      roleLabels.value = r.role_labels;
    }
    passwordPolicyEnabled.value = !!r?.password_policy_enabled;
  } catch {
    // 权限点提示加载失败不阻塞用户列表
  }
}

async function load(): Promise<void> {
  loading.value = true;
  try {
    await loadMeta();
    const r = await api.getUsers();
    if (failBody(r, '加载用户列表失败')) return;
    users.value = asList(r);
  } catch (error) {
    toastError(error, '加载用户列表失败');
  } finally {
    loading.value = false;
  }
}

function openCreate(): void {
  editingId.value = null;
  form.username = '';
  form.display_name = '';
  form.email = '';
  form.password = '';
  form.role = 'viewer';
  form.enabled = true;
  form.must_change_password = false;
  form.permissions = '';
  editOpen.value = true;
}

function openEdit(row: any): void {
  editingId.value = Number(row.id);
  form.username = row.username || '';
  form.display_name = row.display_name || '';
  form.email = row.email || '';
  form.password = '';
  form.role = row.role || 'viewer';
  form.enabled = !!row.enabled;
  form.must_change_password = !!row.must_change_password;
  form.permissions = row.permissions || '';
  editOpen.value = true;
}

async function saveUser(): Promise<void> {
  const username = String(form.username || '').trim();
  if (!username) {
    message.warning('用户名必填');
    return;
  }
  const password = String(form.password || '');
  if (editingId.value === null && password.length < 6) {
    message.warning('密码至少 6 位');
    return;
  }
  if (editingId.value !== null && password && password.length < 6) {
    message.warning('密码至少 6 位');
    return;
  }
  const payload = {
    username,
    display_name: form.display_name || '',
    email: form.email || '',
    password,
    role: form.role,
    enabled: form.enabled ? 1 : 0,
    must_change_password: form.must_change_password ? 1 : 0,
    permissions: form.permissions || '',
  };
  saving.value = true;
  try {
    const res =
      editingId.value === null
        ? await api.createUser(payload)
        : await api.updateUser(editingId.value, payload);
    if (failBody(res, '保存失败')) return;
    message.success('保存成功');
    editOpen.value = false;
    await load();
  } catch (error) {
    toastError(error, '保存失败');
  } finally {
    saving.value = false;
  }
}

function openPassword(row: any): void {
  pwdUserId.value = Number(row.id);
  pwdUsername.value = row.username || '';
  newPassword.value = '';
  pwdOpen.value = true;
}

async function savePassword(): Promise<void> {
  if (pwdUserId.value === null) return;
  const pwd = newPassword.value || '';
  if (pwd.length < 6) {
    message.warning('密码至少 6 位');
    return;
  }
  pwdSaving.value = true;
  try {
    const res = await api.resetUserPassword(pwdUserId.value, pwd);
    if (failBody(res, '重置密码失败')) return;
    message.success('密码已重置');
    pwdOpen.value = false;
  } catch (error) {
    toastError(error, '重置密码失败');
  } finally {
    pwdSaving.value = false;
  }
}

function confirmDelete(row: any): void {
  Modal.confirm({
    title: '删除用户',
    content: `确认删除用户「${row.username}」？内置 admin 或最后一个启用 admin 会被后端拒绝。`,
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const res = await api.deleteUser(Number(row.id));
        if (failBody(res, '删除失败')) return;
        message.success('已删除');
        await load();
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

onMounted(() => {
  loadGuideState();
  void load();
});
</script>

<template>
  <PageContainer
    title="用户与角色管理"
    :subtitle="`${users.length} 个用户 · RBAC 三员分立`"
    :loading="loading"
  >
    <template #extra>
      <div class="flex gap-2">
        <Button @click="load">刷新</Button>
        <Button type="primary" @click="openCreate">新增用户</Button>
      </div>
    </template>

    <Card size="small" class="mb-3" title="角色与权限说明">
      <template #extra>
        <Button @click="toggleGuide(!guideOpen)">
          {{ guideOpen ? '收起' : '展开' }}
        </Button>
      </template>
      <div v-if="guideOpen">
        <div class="mb-3 grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
          <div
            v-for="role in ['admin', 'sys_admin', 'sec_admin', 'audit_admin', 'operator', 'viewer']"
            :key="role"
            class="rounded border border-gray-200 p-2 dark:border-gray-700"
          >
            <code class="text-xs font-semibold">{{ role }}</code>
            <div class="mt-1 text-sm">{{ roleLabel(role) }}</div>
          </div>
        </div>
        <ul class="list-disc space-y-1 pl-5 text-xs text-gray-500">
          <li>可勾选「附加权限」（permissions）覆盖角色默认权限。</li>
          <li>删除内置 admin，或删除最后一个启用的 admin，会被拒绝。</li>
          <li>首次部署的 admin 来自配置，登录后强制改密（可在系统参数中开关）。</li>
          <li>
            强口令策略：{{ passwordPolicyEnabled ? '已开启（≥8 位 + 大小写 + 数字）' : '未开启（仅校验 ≥6 位）' }}
          </li>
        </ul>
      </div>
      <Alert
        v-else
        type="info"
        :message="`当前展开已收起；${users.length} 个用户`"
      />
    </Card>

    <Card size="small">
      <Table
        :columns="columns"
        :data-source="users"
        :loading="loading"
        :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
        :scroll="users.length ? { x: 1050 } : undefined"
        row-key="id"
        size="small"
      >
        <template #bodyCell="{ column, record, index }">
          <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
          <template v-else-if="column.key === 'username'">
            <code>{{ record.username }}</code>
            <Tag v-if="record.must_change_password" color="warning" class="ml-1">须改密</Tag>
          </template>
          <template v-else-if="column.key === 'role'">
            <Tag>{{ roleLabel(record.role) }}</Tag>
          </template>
          <template v-else-if="column.key === 'enabled'">
            <Tag :color="record.enabled ? 'success' : 'default'">
              {{ record.enabled ? '启用' : '停用' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'last_login_at'">
            {{ formatDateTime(record.last_login_at) }}
          </template>
          <template v-else-if="column.key === 'actions'">
            <div class="flex gap-1">
              <Button size="small" @click="openEdit(record)">编辑</Button>
              <Button size="small" @click="openPassword(record)">密码</Button>
              <Button size="small" danger @click="confirmDelete(record)">删除</Button>
            </div>
          </template>
        </template>
      </Table>
    </Card>

    <Modal
      v-model:open="editOpen"
      :confirm-loading="saving"
      :title="editingId === null ? '新增用户' : `编辑用户：${form.username}`"
      width="720px"
      ok-text="保存"
      cancel-text="取消"
      @ok="saveUser"
    >
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <div class="mb-1 text-xs text-gray-500">用户名 *</div>
          <Input v-model:value="form.username" :disabled="editingId !== null" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">显示名</div>
          <Input v-model:value="form.display_name" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">邮箱</div>
          <Input v-model:value="form.email" type="email" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">
            密码 {{ editingId === null ? '*' : '（留空则不修改）' }}
          </div>
          <Input
            v-model:value="form.password"
            type="password"
            :placeholder="editingId === null ? '≥6 位' : '留空则不修改密码'"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">角色</div>
          <Select v-model:value="form.role" :options="roleOptions" class="w-full" />
        </div>
        <div class="flex items-end gap-4 pb-2">
          <label class="flex items-center gap-2">
            <Switch v-model:checked="form.enabled" /> 启用
          </label>
          <label class="flex items-center gap-2">
            <Switch v-model:checked="form.must_change_password" /> 首次登录须改密
          </label>
        </div>
        <div class="sm:col-span-2">
          <div class="mb-1 text-xs text-gray-500">附加权限（逗号分隔，可覆盖角色默认）</div>
          <Textarea
            v-model:value="form.permissions"
            :rows="2"
            placeholder="例如 backup.policy.manage, dr.clone.manage"
            class="font-mono"
          />
          <div class="mt-1 text-xs text-gray-500 break-all">可选权限点：{{ permHint }}</div>
        </div>
      </div>
    </Modal>

    <Modal
      v-model:open="pwdOpen"
      :confirm-loading="pwdSaving"
      :title="`重置密码${pwdUsername ? `：${pwdUsername}` : ''}`"
      ok-text="保存"
      cancel-text="取消"
      @ok="savePassword"
    >
      <div class="mb-1 text-xs text-gray-500">新密码（≥6 位）</div>
      <Input v-model:value="newPassword" type="password" autocomplete="new-password" />
    </Modal>
  </PageContainer>
</template>
