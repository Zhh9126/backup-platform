<script lang="ts" setup>
/**
 * /hosts 主机纳管（旧 hosts.html + app.js 5625–5784）。
 * 列表/新建/编辑/测试连通/保护/删除（验证码门）；分页 10/页（客户端）。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRouter } from 'vue-router';

import {
  Button,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tag,
  Textarea,
  message,
} from 'ant-design-vue';

import { backupApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import { getErrorMessage } from '#/utils/aidbm';

import VerifyGate from '../components/VerifyGate.vue';

defineOptions({ name: 'AidbmBackupHostsPage' });

const router = useRouter();

const DBT: Record<string, string> = {
  oracle: 'Oracle',
  dameng: '达梦',
  mysql: 'MySQL',
  mariadb: 'MariaDB',
  postgresql: 'PG',
  kingbase: '金仓',
  opengauss: 'openGauss',
  panwei: '磐维',
  sqlserver: 'SQLServer',
  redis: 'Redis',
  mongodb: 'MongoDB',
};

const DB_TYPE_OPTIONS = [
  { label: '通用（SSH 备份机）', value: '' },
  { label: 'Oracle', value: 'oracle' },
  { label: '达梦', value: 'dameng' },
  { label: 'MySQL', value: 'mysql' },
  { label: 'MariaDB', value: 'mariadb' },
  { label: 'PostgreSQL', value: 'postgresql' },
  { label: '金仓', value: 'kingbase' },
  { label: 'openGauss', value: 'opengauss' },
  { label: '磐维', value: 'panwei' },
  { label: 'SQL Server', value: 'sqlserver' },
  { label: 'Redis', value: 'redis' },
  { label: 'MongoDB', value: 'mongodb' },
];

const columns = [
  { key: 'index', title: '#', width: 56 },
  { dataIndex: 'name', key: 'name', title: '名称' },
  { dataIndex: 'host_key', key: 'host_key', title: '连接标识' },
  { key: 'addr', title: '地址' },
  { key: 'auth', title: '认证', width: 80 },
  { key: 'status', title: '状态', width: 220 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 300 },
];

const loading = ref(false);
const rows = ref<any[]>([]);
const currentPage = ref(1);
const modalOpen = ref(false);
const saving = ref(false);
const editingId = ref<any>(null);
const gateRef = ref<any>(null);

const form = reactive({
  name: '',
  os_type: 'linux',
  hostname: '',
  port: 22 as any,
  username: 'root',
  auth_type: 'password',
  db_type: '',
  db_os_user: '',
  password: '',
  private_key: '',
  remark: '',
});

const modalTitle = computed(() => (editingId.value ? '编辑主机' : '纳管主机'));

function resetForm() {
  Object.assign(form, {
    name: '',
    os_type: 'linux',
    hostname: '',
    port: 22,
    username: 'root',
    auth_type: 'password',
    db_type: '',
    db_os_user: '',
    password: '',
    private_key: '',
    remark: '',
  });
}

async function load() {
  loading.value = true;
  try {
    const res: any = await backupApi.hosts();
    rows.value = Array.isArray(res) ? res : [];
  } catch {
    // 请求层已 toast
    rows.value = [];
  } finally {
    loading.value = false;
  }
}

function openCreate() {
  editingId.value = null;
  resetForm();
  modalOpen.value = true;
}

async function openEdit(row: any) {
  resetForm();
  editingId.value = Number(row.id);
  try {
    const h: any = await backupApi.host(row.id);
    Object.assign(form, {
      name: h.name || '',
      os_type: h.os_type || 'linux',
      hostname: h.hostname || '',
      port: h.port ?? 22,
      username: h.username || 'root',
      auth_type: h.auth_type || 'password',
      db_type: h.db_type || '',
      db_os_user: h.db_os_user || '',
      password: '',
      private_key: '',
      remark: h.remark || '',
    });
    modalOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

async function save() {
  if (!form.name.trim()) {
    message.warning('请填写主机名称');
    return;
  }
  if (!form.hostname.trim()) {
    message.warning('请填写主机地址');
    return;
  }
  const body = {
    name: form.name,
    os_type: form.os_type,
    hostname: form.hostname,
    port: Number(form.port || 22),
    username: form.username || 'root',
    auth_type: form.auth_type,
    password: form.password,
    private_key: form.private_key,
    db_os_user: (form.db_os_user || '').trim(),
    db_type: form.db_type || '',
    remark: form.remark,
  };
  saving.value = true;
  try {
    if (editingId.value) {
      await backupApi.updateHost(editingId.value, body);
      message.success('主机已更新');
    } else {
      await backupApi.createHost(body);
      message.success('主机已纳管');
    }
    modalOpen.value = false;
    await load();
  } catch {
    /* 请求层已提示，保留用户输入 */
  } finally {
    saving.value = false;
  }
}

async function testHost(row: any) {
  const hide = message.loading('正在测试连接…', 0);
  try {
    const res: any = await backupApi.testHost(row.id);
    if (res?.ok) message.success(`连接成功：${res.banner || ''}`);
    else message.error(`连接失败：${res?.message || ''}`);
    await load();
  } catch (error) {
    // 失败时也刷新（last_status 可能已更新）
    message.error(getErrorMessage(error));
  } finally {
    hide();
  }
}

async function toggleProtect(row: any) {
  try {
    const res: any = await backupApi.protectHost(row.id);
    message.success(
      res?.protected
        ? '已标记为受保护：该主机将禁止作为恢复/演练目标'
        : '已解除保护',
    );
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function removeHost(row: any) {
  const res = await gateRef.value?.run((code: string | undefined) =>
    backupApi.deleteHost(row.id, code),
  );
  if (res !== undefined) {
    message.success('已移除');
    await load();
  }
}

function statusTag(row: any) {
  const s = row?.last_status || 'unknown';
  if (s === 'ok') return { color: 'success', text: '正常' };
  if (s === 'failed') return { color: 'error', text: '失败' };
  return { color: 'default', text: '未探测' };
}

function onTableChange(p: any) {
  currentPage.value = p?.current || 1;
}

onMounted(load);
</script>

<template>
  <PageContainer
    subtitle="无需在被管主机安装任何组件：登记 SSH 凭据后，数据库备份 / 文件备份 / 操作系统备份共用同一执行通道（已装 Agent 的主机可免 SSH）"
    title="主机纳管"
  >
    <template #extra>
      <Button @click="router.push('/agentless')">Agent 管理</Button>
      <Button :loading="loading" @click="load">刷新</Button>
      <Button type="primary" @click="openCreate">纳管主机</Button>
    </template>

    <div class="mb-2 text-sm font-medium text-gray-600">已纳管主机</div>
    <Table
      :columns="columns"
      :data-source="rows"
      :loading="loading"
      :locale="{ emptyText: '暂无纳管主机，点击右上角“纳管主机”' }"
      :pagination="{
        current: currentPage,
        pageSize: 10,
        showSizeChanger: false,
        showTotal: (t: number) => `共 ${t} 条`,
      }"
      :row-key="(r: any) => r.id"
      size="middle"
      @change="onTableChange"
    >
      <template #bodyCell="{ column, record, index }">
        <template v-if="column.key === 'index'">
          {{ (currentPage - 1) * 10 + index + 1 }}
        </template>
        <template v-else-if="column.key === 'name'">
          <span class="font-medium">{{ record.name }}</span>
          <Tag class="ml-1" :color="record.db_type ? 'blue' : 'default'">
            {{ record.db_type ? DBT[record.db_type] || record.db_type : '通用' }}
          </Tag>
          <Tag v-if="record.protected" color="warning">受保护</Tag>
        </template>
        <template v-else-if="column.key === 'host_key'">
          <code class="text-xs">{{ record.host_key }}</code>
        </template>
        <template v-else-if="column.key === 'addr'">
          {{ record.hostname }}:{{ record.port || 22 }}
        </template>
        <template v-else-if="column.key === 'auth'">
          {{ record.auth_type === 'key' ? '私钥' : '密码' }}
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="statusTag(record).color">{{ statusTag(record).text }}</Tag>
          <div v-if="record.last_check_at" class="mt-1 text-xs text-gray-500">
            最近测试 {{ record.last_check_at }}
          </div>
        </template>
        <template v-else-if="column.key === 'actions'">
          <div class="flex flex-wrap justify-end gap-1">
            <Button size="small" @click="testHost(record)">测试</Button>
            <Button size="small" @click="toggleProtect(record)">
              {{ record.protected ? '解除保护' : '保护' }}
            </Button>
            <Button size="small" @click="openEdit(record)">编辑</Button>
            <Popconfirm
              cancel-text="取消"
              ok-text="移除"
              title="确认移除该主机？将从纳管列表移除该主机，已关联的任务不受影响但可能失去远程连接。"
              @confirm="removeHost(record)"
            >
              <Button danger size="small">删除</Button>
            </Popconfirm>
          </div>
        </template>
      </template>
    </Table>

    <Modal
      v-model:open="modalOpen"
      :confirm-loading="saving"
      :title="modalTitle"
      :width="720"
      cancel-text="取消"
      ok-text="保存"
      @ok="save"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">主机名称 <span class="text-red-500">*</span></div>
          <Input v-model:value="form.name" />
        </div>
        <div>
          <div class="mb-1 text-sm">系统类型</div>
          <Select
            v-model:value="form.os_type"
            :options="[
              { label: 'Linux', value: 'linux' },
              { label: 'Windows', value: 'windows' },
              { label: '群晖 NAS (DSM/Linux)', value: 'synology' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">主机地址 <span class="text-red-500">*</span></div>
          <Input v-model:value="form.hostname" placeholder="192.168.1.100" />
        </div>
        <div>
          <div class="mb-1 text-sm">端口</div>
          <InputNumber v-model:value="form.port" :min="1" :max="65535" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">用户名</div>
          <Input v-model:value="form.username" />
        </div>
        <div>
          <div class="mb-1 text-sm">数据库类型</div>
          <Select
            v-model:value="form.db_type"
            :options="DB_TYPE_OPTIONS"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">认证方式</div>
          <Select
            v-model:value="form.auth_type"
            :options="[
              { label: '密码', value: 'password' },
              { label: '私钥', value: 'key' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">数据库 OS 用户</div>
          <Input
            v-model:value="form.db_os_user"
            placeholder="留空 = 按数据库类型默认（oracle/dmdba/omm…）"
          />
        </div>
        <div v-if="form.auth_type === 'password'">
          <div class="mb-1 text-sm">密码</div>
          <InputPassword
            v-model:value="form.password"
            placeholder="留空表示不修改"
          />
        </div>
        <div v-else class="md:col-span-2">
          <div class="mb-1 text-sm">私钥（PEM）</div>
          <Textarea
            v-model:value="form.private_key"
            :rows="4"
            placeholder="-----BEGIN RSA PRIVATE KEY-----"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">备注</div>
          <Input v-model:value="form.remark" placeholder="可选" />
        </div>
      </div>
    </Modal>

    <VerifyGate ref="gateRef" />
  </PageContainer>
</template>
