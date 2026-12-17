<script lang="ts" setup>
/**
 * /vm 虚机平台（旧 vm.html + vm.js）。
 * 虚拟化平台纳管/覆盖矩阵 → 资产发现与建立保护 → 受保护虚拟机 → 作业/验证 → 测试记录。
 * 恢复点统一在 /records?type=vm；本页不再展示恢复点表。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Popconfirm,
  Select,
  Table,
  TabPane,
  Tabs,
  Tag,
  message,
} from 'ant-design-vue';

import { backupApi, testRecordsApi, vmApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import { formatBytes, formatDateTime, getErrorMessage } from '#/utils/aidbm';

import TestRecordsPanel from '../components/TestRecordsPanel.vue';

defineOptions({ name: 'AidbmBackupVmPage' });

const loading = ref(false);
const activeTab = ref('hv');
const testTotal = ref(0);

const providers = ref<any[]>([]);
const capabilities = ref<any>({});
const hypervisors = ref<any[]>([]);
const protectedVms = ref<any[]>([]);
const jobs = ref<any[]>([]);
const sshHosts = ref<any[]>([]);

const hvColumns = [
  { key: 'index', title: '#', width: 48 },
  { key: 'name', title: '名称' },
  { key: 'provider', title: '类型', width: 140 },
  { key: 'endpoint', title: '连接地址' },
  { key: 'version', title: '版本', width: 100 },
  { key: 'status', title: '状态', width: 110 },
  { key: 'last', title: '最近检查', width: 170 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 260 },
];

const capColumns = [
  { dataIndex: 'name', key: 'name', title: '平台', width: 160 },
  { dataIndex: 'platforms', key: 'platforms', title: '覆盖版本' },
  { dataIndex: 'backup', key: 'backup', title: '备份能力' },
  { key: 'verified', title: '验证状态', width: 220 },
];

const vmColumns = [
  { key: 'index', title: '#', width: 48 },
  { key: 'vm', title: '虚拟机' },
  { key: 'hv', title: '平台' },
  { key: 'power', title: '电源', width: 90 },
  { key: 'disk', title: '磁盘/容量' },
  { key: 'interval', title: '频率' },
  { key: 'consistency', title: '一致性', width: 90 },
  { key: 'rp', title: '恢复点', width: 70 },
  { key: 'lastRp', title: '最近恢复点', width: 160 },
  { key: 'status', title: '状态', width: 90 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 220 },
];

const jobColumns = [
  { key: 'index', title: '#', width: 48 },
  { key: 'vm', title: '虚拟机' },
  { key: 'mode', title: '模式', width: 110 },
  { key: 'target', title: '目标' },
  { key: 'status', title: '状态', width: 100 },
  { key: 'iso', title: '隔离网络', width: 90 },
  { key: 'ttl', title: 'TTL', width: 80 },
  { key: 'message', title: '说明' },
  { key: 'actions', title: '操作', align: 'right' as const, width: 150 },
];

const MODE_NAME: Record<string, string> = {
  restore_in_place: '原位还原',
  clone: '克隆新 VM',
  verify: '恢复验证',
  delete: '销毁',
};

let jobPoller: null | ReturnType<typeof setInterval> = null;

// ---------------- 平台纳管弹窗 ----------------
const hvModalOpen = ref(false);
const hvSaving = ref(false);
const hvEditingId = ref<any>(null);
const hvForm = reactive({
  name: '',
  provider: '',
  endpoint: '',
  username: '',
  password: '',
  verify_ssl: '0',
  ssh_host_id: '',
  isolate_network: '',
  work_dir: '',
  storage: '',
  library_dirs: '',
  vmrun_path: '',
});
const providerOptions = computed(() =>
  providers.value.map((p: any) => ({
    label: `${p.name}${p.data_plane === false ? '（仅纳管 / 不可备份）' : ''} — ${p.desc || ''}`,
    value: p.id,
  })),
);
const isWorkstation = computed(() => hvForm.provider === 'workstation_ssh');
const sshHostOptions = computed(() => [
  { label: '手工填写连接地址', value: '' },
  ...sshHosts.value.map((h: any) => ({
    label: `${h.name || h.host_key} · ${h.hostname || ''}`,
    value: String(h.id),
  })),
]);

function resetHvForm() {
  hvEditingId.value = null;
  Object.assign(hvForm, {
    name: '',
    provider: providers.value[0]?.id || '',
    endpoint: '',
    username: '',
    password: '',
    verify_ssl: '0',
    ssh_host_id: '',
    isolate_network: '',
    work_dir: '',
    storage: '',
    library_dirs: '',
    vmrun_path: '',
  });
}

async function openHvCreate() {
  resetHvForm();
  hvModalOpen.value = true;
}

async function openHvEdit(row: any) {
  try {
    const rows: any = await vmApi.hypervisors();
    const target = (Array.isArray(rows) ? rows : []).find(
      (r: any) => String(r.id) === String(row.id),
    );
    if (!target) {
      message.error('未找到该虚拟化平台');
      return;
    }
    let ex: any = {};
    try {
      ex = typeof target.extra_config === 'string'
        ? JSON.parse(target.extra_config || '{}') || {}
        : target.extra_config || {};
    } catch {
      ex = {};
    }
    hvEditingId.value = target.id;
    Object.assign(hvForm, {
      name: target.name || '',
      provider: target.provider || '',
      endpoint: target.endpoint || '',
      username: target.username || '',
      password: '',
      verify_ssl: target.verify_ssl ? '1' : '0',
      ssh_host_id: target.ssh_host_id ? String(target.ssh_host_id) : '',
      isolate_network: ex.isolate_network || '',
      work_dir: ex.work_dir || '',
      storage: ex.storage || ex.uri || '',
      library_dirs: ex.library_dirs || '',
      vmrun_path: ex.vmrun_path || '',
    });
    hvModalOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

async function onSshHostChange() {
  const h = sshHosts.value.find((x: any) => String(x.id) === hvForm.ssh_host_id);
  if (!h) return;
  try {
    const detail: any = await backupApi.host(h.id);
    const httpsPort: Record<string, string> = {
      pve: '8006',
      fusioncompute: '7443',
      h3c_cas: '443',
      sangfor_hci: '443',
    };
    const port = httpsPort[hvForm.provider];
    hvForm.endpoint = port
      ? `https://${detail.hostname}:${port}`
      : detail.hostname || '';
    hvForm.username = detail.username || '';
    hvForm.password = '';
  } catch {
    /* 请求层已提示 */
  }
}

function buildExtra() {
  const extra: Record<string, any> = {};
  if (hvForm.isolate_network) extra.isolate_network = hvForm.isolate_network;
  if (hvForm.work_dir) extra.work_dir = hvForm.work_dir;
  if (hvForm.storage) {
    if (hvForm.provider === 'libvirt_ssh') extra.uri = hvForm.storage;
    else extra.storage = hvForm.storage;
  }
  if (hvForm.provider === 'workstation_ssh') {
    if (hvForm.library_dirs) extra.library_dirs = hvForm.library_dirs;
    if (hvForm.vmrun_path) extra.vmrun_path = hvForm.vmrun_path;
  }
  return extra;
}

function buildHvPayload() {
  const payload: Record<string, any> = {
    name: hvForm.name,
    provider: hvForm.provider,
    endpoint: hvForm.endpoint,
    username: hvForm.username,
    verify_ssl: hvForm.verify_ssl === '1',
    extra_config: JSON.stringify(buildExtra()),
    ssh_host_id: hvForm.ssh_host_id || null,
  };
  if (hvForm.password) payload.password = hvForm.password;
  else if (!hvEditingId.value) payload.password = '';
  return payload;
}

async function saveHv() {
  hvSaving.value = true;
  try {
    if (hvEditingId.value) {
      await vmApi.updateHypervisor(hvEditingId.value, buildHvPayload());
      message.success('已保存修改');
    } else {
      await vmApi.createHypervisor(buildHvPayload());
      message.success('已纳管');
    }
    hvModalOpen.value = false;
    resetHvForm();
    await loadAll();
  } catch {
    /* 请求层已提示 */
  } finally {
    hvSaving.value = false;
  }
}

async function testHv() {
  try {
    const res: any = await vmApi.testHypervisor({
      provider: hvForm.provider,
      endpoint: hvForm.endpoint,
      username: hvForm.username,
      password: hvForm.password,
      verify_ssl: hvForm.verify_ssl === '1',
      ssh_host_id: hvForm.ssh_host_id || null,
      extra_config: JSON.stringify(buildExtra()),
    });
    if (res?.ok) message.success(`连接成功：${res.message || ''}`);
    else message.error(`连接失败：${res.message || ''}`);
  } catch {
    /* 请求层已提示 */
  }
}

async function removeHv(row: any) {
  try {
    await vmApi.deleteHypervisor(row.id);
    message.success('已删除');
    await loadAll();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 资产发现与保护 ----------------
const discoverOpen = ref(false);
const discoverLoading = ref(false);
const discoverHvId = ref<any>(null);
const discoverRows = ref<any[]>([]);
const discoverCaps = ref('正在探测平台能力…');
const protectForm = reactive({
  interval: 1440 as any,
  consistency: 'crash',
  rpo: 1440 as any,
  days: 30 as any,
  count: 60 as any,
});

async function openDiscover(row: any) {
  discoverHvId.value = row.id;
  discoverOpen.value = true;
  discoverLoading.value = true;
  discoverRows.value = [];
  discoverCaps.value = '正在探测平台能力…';
  try {
    const rows: any = await vmApi.hypervisorVms(row.id);
    const list = Array.isArray(rows) ? rows : [];
    discoverRows.value = list.map((v: any) => ({ ...v, _checked: false }));
    const caps =
      list[0] && list[0].provider_supports_incremental !== undefined
        ? list[0].provider_supports_incremental
        : null;
    discoverCaps.value = `平台能力：${
      caps === null ? '未知' : caps ? '支持块级增量（永久增量）' : '不支持块级增量（每次全量）'
    }`;
  } catch (error) {
    discoverCaps.value = `扫描失败：${getErrorMessage(error)}`;
  } finally {
    discoverLoading.value = false;
  }
}

async function protectVms() {
  const refs = discoverRows.value
    .filter((v: any) => v._checked)
    .map((v: any) => v.ref);
  if (refs.length === 0) {
    message.warning('请先勾选要保护的虚拟机');
    return;
  }
  try {
    const res: any = await vmApi.protect({
      hypervisor_id: discoverHvId.value,
      vm_refs: refs,
      backup_interval_min: Number(protectForm.interval) || 1440,
      consistency: protectForm.consistency,
      rpo_target_min: Number(protectForm.rpo) || 1440,
      retention_days: Number(protectForm.days) || 30,
      retention_count: Number(protectForm.count) || 60,
    });
    message.success(res?.message || '已建立保护');
    discoverOpen.value = false;
    await loadAll();
  } catch {
    /* 请求层已提示 */
  }
}

async function backupVm(vm: any, type: 'full' | 'incremental') {
  try {
    const res: any = await vmApi.backupVm(vm.id, type);
    message.success(res?.message || '备份完成');
    await loadAll();
  } catch {
    /* 请求层已提示 */
  }
}

async function unprotectVm(vm: any) {
  try {
    await vmApi.unprotectVm(vm.id);
    message.success('已取消保护');
    await loadAll();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 作业 ----------------
async function loadJobs() {
  try {
    const rows: any = await vmApi.jobs();
    jobs.value = Array.isArray(rows) ? rows : [];
  } catch {
    jobs.value = [];
  }
  const running = jobs.value.some((j: any) => j.status === 'running');
  if (!running && jobPoller) {
    clearInterval(jobPoller);
    jobPoller = null;
  }
}

function startJobPolling() {
  if (jobPoller) return;
  jobPoller = setInterval(loadJobs, 3000);
}

async function destroyJob(job: any) {
  try {
    const res: any = await vmApi.destroyJob(job.id);
    message.success(res?.message || '已销毁');
    await loadJobs();
  } catch {
    /* 请求层已提示 */
  }
}

async function reapJobs() {
  try {
    const res: any = await vmApi.reapJobs();
    message.success(
      `回收完成：${(res?.reaped || []).length} 个，失败 ${(res?.failed || []).length} 个`,
    );
    await loadJobs();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 加载 ----------------
async function loadAll() {
  loading.value = true;
  try {
    const [p, c, h, v, j] = await Promise.allSettled([
      vmApi.providers(),
      vmApi.capabilities(),
      vmApi.hypervisors(),
      vmApi.protectedVms(),
      vmApi.jobs(),
    ]);
    providers.value = p.status === 'fulfilled' && Array.isArray(p.value) ? p.value : [];
    capabilities.value = c.status === 'fulfilled' ? c.value || {} : {};
    hypervisors.value = h.status === 'fulfilled' && Array.isArray(h.value) ? h.value : [];
    protectedVms.value = v.status === 'fulfilled' && Array.isArray(v.value) ? v.value : [];
    jobs.value = j.status === 'fulfilled' && Array.isArray(j.value) ? j.value : [];
    if (jobs.value.some((x: any) => x.status === 'running')) startJobPolling();
  } finally {
    loading.value = false;
  }
}

function onTestTotal(value: number) {
  testTotal.value = value;
}

function hvStatusTag(status: any) {
  const s = String(status || 'unknown');
  if (s === 'online') return { color: 'success', text: '在线' };
  if (s === 'offline') return { color: 'error', text: '离线' };
  if (s === 'error') return { color: 'error', text: '异常' };
  return { color: 'default', text: '未探测' };
}

function powerTag(status: any) {
  const s = String(status || '');
  if (s === 'running') return { color: 'processing', text: '运行中' };
  if (s === 'stopped') return { color: 'default', text: '已停止' };
  if (s === 'paused') return { color: 'warning', text: '已暂停' };
  return { color: 'default', text: s || '未探测' };
}

function jobStatusTag(status: any) {
  const s = String(status || '');
  if (s === 'success') return { color: 'success', text: '成功' };
  if (s === 'failed') return { color: 'error', text: '失败' };
  if (s === 'running') return { color: 'processing', text: '运行中' };
  if (s === 'pending') return { color: 'warning', text: '排队中' };
  if (s === 'deleted') return { color: 'default', text: '已销毁' };
  if (s === 'expired') return { color: 'warning', text: '已到期' };
  if (s === 'ready') return { color: 'success', text: '就绪' };
  return { color: 'default', text: s || '-' };
}

function vmStatusTag(status: any) {
  const s = String(status || 'never');
  if (s === 'success') return { color: 'success', text: '成功' };
  if (s === 'failed') return { color: 'error', text: '失败' };
  if (s === 'running') return { color: 'processing', text: '运行中' };
  return { color: 'default', text: '未运行' };
}

onMounted(async () => {
  try {
    const hosts: any = await backupApi.hosts();
    sshHosts.value = Array.isArray(hosts) ? hosts : [];
  } catch {
    sshHosts.value = [];
  }
  await loadAll();
  // 旧模板 evidence_default：有 VM 测试记录且未纳管任何平台时默认看“测试记录”
  try {
    const tr: any = await testRecordsApi.list({ category: 'vm', page: 1, size: 1 });
    const total = Number(tr?.total || 0);
    testTotal.value = total;
    if (total > 0 && hypervisors.value.length === 0) activeTab.value = 'tests';
  } catch {
    /* 忽略，保持默认标签 */
  }
});

onUnmounted(() => {
  if (jobPoller) clearInterval(jobPoller);
});
</script>

<template>
  <PageContainer
    subtitle="整机级CEP：恢复点（PITR）· 永久增量 · 合成全量 · 原位还原 · 克隆为新 VM · 自动恢复验证"
    title="虚拟机备份"
  >
    <template #extra>
      <Button :loading="loading" @click="loadAll">刷新</Button>
      <Button type="primary" @click="openHvCreate">纳管虚拟化平台</Button>
    </template>

    <Tabs v-model:activeKey="activeTab">
      <TabPane key="hv" tab="虚拟化平台">
        <Table
          :columns="hvColumns"
          :data-source="hypervisors"
          :loading="loading"
          :locale="{ emptyText: '尚未纳管虚拟化平台' }"
          :pagination="false"
          :row-key="(r: any) => r.id"
          :scroll="hypervisors.length ? { x: 1050 } : undefined"
          size="middle"
        >
          <template #bodyCell="{ column, record, index }">
            <template v-if="column.key === 'index'">{{ index + 1 }}</template>
            <template v-else-if="column.key === 'name'">{{ record.name }}</template>
            <template v-else-if="column.key === 'provider'">
              {{ record.provider_name || record.provider }}
            </template>
            <template v-else-if="column.key === 'endpoint'">
              <span class="text-xs">{{ record.endpoint }}</span>
            </template>
            <template v-else-if="column.key === 'version'">
              {{ record.version || '-' }}
            </template>
            <template v-else-if="column.key === 'status'">
              <Tag :color="hvStatusTag(record.status).color">
                {{ hvStatusTag(record.status).text }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'last'">
              <span class="text-xs">{{ formatDateTime(record.last_check_at) }}</span>
            </template>
            <template v-else-if="column.key === 'actions'">
              <div class="flex flex-wrap justify-end gap-1">
                <Button size="small" @click="openDiscover(record)">资产发现</Button>
                <Button size="small" @click="openHvEdit(record)">编辑</Button>
                <Popconfirm
                  cancel-text="取消"
                  ok-text="删除"
                  title="删除该虚拟化平台？已建立的保护任务将保留但无法再备份。"
                  @confirm="removeHv(record)"
                >
                  <Button danger size="small">删除</Button>
                </Popconfirm>
              </div>
            </template>
          </template>
        </Table>

        <div class="mt-4 rounded border p-3">
          <h6 class="mb-1 font-semibold">虚拟化平台覆盖</h6>
          <div class="mb-2 text-xs text-gray-500">
            只有标「可备份」的平台才有真实数据面（快照/导出/恢复）；标「仅纳管」的只做连通探测与资产发现，备份会如实拒绝。未接入的平台列出接入路线，需现场接口文档与联调。
          </div>
          <Table
            :columns="capColumns"
            :data-source="capabilities.providers || []"
            :locale="{ emptyText: '暂无' }"
            :pagination="false"
            :row-key="(r: any) => r.name"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'name'">
                <b>{{ record.name }}</b>
              </template>
              <template v-else-if="column.key === 'platforms'">
                <span class="text-xs">{{ record.platforms || '-' }}</span>
              </template>
              <template v-else-if="column.key === 'backup'">
                <span class="text-xs">{{ record.backup || record.desc || '-' }}</span>
              </template>
              <template v-else-if="column.key === 'verified'">
                <Tag :color="record.data_plane !== false ? 'success' : 'default'">
                  {{ record.data_plane !== false ? '可备份' : '仅纳管' }}
                </Tag>
                <span class="text-xs">{{ record.verified || '-' }}</span>
              </template>
            </template>
          </Table>
          <div v-if="(capabilities.planned || []).length" class="mt-2 text-xs text-gray-500">
            未接入：
            <span v-for="(x, i) in capabilities.planned" :key="i">
              {{ x.name }}（{{ x.route }} · {{ x.status }}）
            </span>
          </div>
        </div>
      </TabPane>

      <TabPane key="protected" tab="受保护虚拟机">
        <Table
          :columns="vmColumns"
          :data-source="protectedVms"
          :loading="loading"
          :locale="{ emptyText: '尚无受保护的虚拟机' }"
          :pagination="false"
          :row-key="(r: any) => r.id"
          :scroll="protectedVms.length ? { x: 1200 } : undefined"
          size="middle"
        >
          <template #bodyCell="{ column, record, index }">
            <template v-if="column.key === 'index'">{{ index + 1 }}</template>
            <template v-else-if="column.key === 'vm'">
              <div>{{ record.vm_name || record.vm_ref }}</div>
              <div class="text-xs text-gray-500">{{ record.guest_os || '' }}</div>
            </template>
            <template v-else-if="column.key === 'hv'">
              <span class="text-xs">{{ record.hypervisor_name || '-' }}</span>
            </template>
            <template v-else-if="column.key === 'power'">
              <Tag :color="powerTag(record.power_state).color">
                {{ powerTag(record.power_state).text }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'disk'">
              <span class="text-xs">
                {{ record.disk_count || 0 }} 块 / {{ formatBytes(record.total_size_bytes || 0) }}
              </span>
            </template>
            <template v-else-if="column.key === 'interval'">
              <span class="text-xs">每 {{ record.backup_interval_min || '-' }} 分钟</span>
            </template>
            <template v-else-if="column.key === 'consistency'">
              <span class="text-xs">{{ record.consistency || 'crash' }}</span>
            </template>
            <template v-else-if="column.key === 'rp'">{{ record.rp_count || 0 }}</template>
            <template v-else-if="column.key === 'lastRp'">
              <span class="text-xs">{{ formatDateTime(record.last_rp) }}</span>
            </template>
            <template v-else-if="column.key === 'status'">
              <Tag :color="vmStatusTag(record.last_status).color">
                {{ vmStatusTag(record.last_status).text }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'actions'">
              <div class="flex flex-wrap justify-end gap-1">
                <Button size="small" @click="backupVm(record, 'full')">全量</Button>
                <Button size="small" @click="backupVm(record, 'incremental')">增量</Button>
                <Popconfirm
                  cancel-text="取消"
                  ok-text="取消保护"
                  title="取消保护？原有恢复点将一并删除（不可恢复）。"
                  @confirm="unprotectVm(record)"
                >
                  <Button danger size="small">取消保护</Button>
                </Popconfirm>
              </div>
            </template>
          </template>
        </Table>

        <div class="mt-4 flex flex-wrap items-center justify-between gap-2 rounded border bg-gray-50 p-3">
          <div>
            <div class="text-sm font-medium">恢复点已统一到「备份记录」页</div>
            <div class="text-xs text-gray-500">
              虚拟机的全部恢复点（含时刻/一致性/校验/大小）都在「备份记录」页按类型「虚机平台」查看；在记录行点「恢复」可进入统一恢复中心做原位还原、克隆为新虚机或隔离网络验证。
            </div>
          </div>
          <a class="text-sm text-teal-600" href="/ui/records?type=vm">去备份记录查看</a>
        </div>
      </TabPane>

      <TabPane key="jobs" tab="作业 / 验证">
        <div class="mb-2 flex flex-wrap gap-2">
          <Button :loading="loading" @click="loadJobs">刷新</Button>
          <Button @click="reapJobs">回收到期克隆</Button>
        </div>
        <Table
          :columns="jobColumns"
          :data-source="jobs"
          :loading="loading"
          :locale="{ emptyText: '暂无作业' }"
          :pagination="false"
          :row-key="(r: any) => r.id"
          :scroll="jobs.length ? { x: 1100 } : undefined"
          size="middle"
        >
          <template #bodyCell="{ column, record, index }">
            <template v-if="column.key === 'index'">{{ index + 1 }}</template>
            <template v-else-if="column.key === 'vm'">
              {{ record.vm_name || `VM${record.vm_id}` }}
            </template>
            <template v-else-if="column.key === 'mode'">
              {{ MODE_NAME[record.mode] || record.mode }}
            </template>
            <template v-else-if="column.key === 'target'">
              <span class="text-xs">{{ record.target_name || record.target_ref || '-' }}</span>
            </template>
            <template v-else-if="column.key === 'status'">
              <Tag :color="jobStatusTag(record.status).color">
                {{ jobStatusTag(record.status).text }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'iso'">
              <Tag :color="record.isolate_network ? 'success' : 'warning'">
                {{ record.isolate_network ? '是' : '否' }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'ttl'">
              <span class="text-xs">{{ record.ttl_hours ? `${record.ttl_hours} 小时` : '-' }}</span>
            </template>
            <template v-else-if="column.key === 'message'">
              <span class="text-xs">{{ record.message || '-' }}</span>
            </template>
            <template v-else-if="column.key === 'actions'">
              <Button
                v-if="record.target_ref && record.status !== 'deleted'"
                danger
                size="small"
                @click="destroyJob(record)"
              >
                销毁目标 VM
              </Button>
            </template>
          </template>
        </Table>
      </TabPane>

      <TabPane key="tests">
        <template #tab>
          测试记录
          <span class="ml-1 text-xs text-gray-500">{{ testTotal }}</span>
        </template>
        <TestRecordsPanel
          category="vm"
          :show-all-link="true"
          @total="onTestTotal"
        />
      </TabPane>
    </Tabs>

    <!-- 纳管/编辑虚拟化平台 -->
    <Modal
      v-model:open="hvModalOpen"
      :confirm-loading="hvSaving"
      :title="hvEditingId ? `编辑虚拟化平台 · ${hvForm.name}` : '纳管虚拟化平台'"
      :width="860"
      cancel-text="取消"
      ok-text="保存并纳管"
      @ok="saveHv"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">名称 <span class="text-red-500">*</span></div>
          <Input v-model:value="hvForm.name" placeholder="如 PVE-生产集群" />
        </div>
        <div>
          <div class="mb-1 text-sm">平台类型 <span class="text-red-500">*</span></div>
          <Select
            v-model:value="hvForm.provider"
            :options="providerOptions"
            class="w-full"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">连接地址 <span class="text-red-500">*</span></div>
          <Input
            v-model:value="hvForm.endpoint"
            placeholder="PVE: https://10.0.0.5:8006 | KVM: root@10.0.0.6 | ESXi: 10.0.0.7 | Hyper-V: 10.0.0.8"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">已纳管 SSH 主机（可选）</div>
          <Select
            v-model:value="hvForm.ssh_host_id"
            :options="sshHostOptions"
            class="w-full"
            @change="onSshHostChange"
          />
          <div class="mt-1 text-xs text-gray-500">
            选择后会自动带入远程 IP、SSH 用户和密码；PVE 默认生成 https://IP:8006，其他平台按 SSH 主机连接。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">用户名 / Token ID</div>
          <Input v-model:value="hvForm.username" placeholder="root 或 root@pam!token" />
        </div>
        <div>
          <div class="mb-1 text-sm">密码 / Token Secret</div>
          <InputPassword v-model:value="hvForm.password" />
        </div>
        <div>
          <div class="mb-1 text-sm">校验 SSL 证书</div>
          <Select
            v-model:value="hvForm.verify_ssl"
            :options="[
              { label: '不校验（自签名证书）', value: '0' },
              { label: '校验', value: '1' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">隔离网络 / 端口组</div>
          <Input v-model:value="hvForm.isolate_network" placeholder="vmbr_iso / vSwitch-iso" />
        </div>
        <div>
          <div class="mb-1 text-sm">备份暂存目录（数据源侧）</div>
          <Input v-model:value="hvForm.work_dir" placeholder="/var/tmp/vmbk 或 C:\vmbk" />
        </div>
        <div>
          <div class="mb-1 text-sm">PVE 备份存储 / libvirt URI</div>
          <Input
            v-model:value="hvForm.storage"
            placeholder="PVE 填 PBS/本地存储名；KVM 可填 qemu+ssh://host/system"
          />
        </div>
        <template v-if="isWorkstation">
          <div>
            <div class="mb-1 text-sm">Workstation 虚拟机库目录</div>
            <Input
              v-model:value="hvForm.library_dirs"
              placeholder="D:\Users\xxx\Documents\Virtual Machines（多个用逗号分隔，留空自动扫描）"
            />
          </div>
          <div>
            <div class="mb-1 text-sm">vmrun.exe 路径（可选）</div>
            <Input v-model:value="hvForm.vmrun_path" placeholder="留空自动从注册表探测" />
          </div>
          <div class="rounded bg-blue-50 p-2 text-xs text-blue-700 md:col-span-2">
            VMware Workstation 说明：桌面级虚拟化，无 vCenter/CBT 接口。本平台通过 vmrun（控制面）+ 安装目录自带 7za（数据面打包）实现目录级全量备份，被管主机无需安装任何 agent；一致性为崩溃一致（不含内存态），不支持块级增量（增量任务会如实回退全量）。
          </div>
        </template>
      </div>
      <div class="mt-3 flex gap-2">
        <Button @click="testHv">测试连接</Button>
      </div>
    </Modal>

    <!-- 资产发现与保护 -->
    <Modal
      v-model:open="discoverOpen"
      :footer="null"
      title="资产发现与保护"
      :width="1100"
      @cancel="discoverOpen = false"
    >
      <div class="mb-2 rounded bg-gray-50 p-2 text-sm">{{ discoverCaps }}</div>
      <Table
        :columns="[
          { key: 'pick', title: '', width: 44 },
          { key: 'name', title: '名称' },
          { key: 'ref', title: '标识' },
          { key: 'power', title: '状态', width: 90 },
          { key: 'spec', title: 'CPU/内存' },
          { key: 'disks', title: '磁盘', width: 60 },
          { key: 'size', title: '容量' },
          { key: 'excluded', title: '不支持的盘' },
        ]"
        :data-source="discoverRows"
        :loading="discoverLoading"
        :locale="{ emptyText: '未发现虚拟机' }"
        :pagination="false"
        :row-key="(r: any) => r.ref"
        :scroll="discoverRows.length ? { x: 1000 } : undefined"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'pick'">
            <Checkbox v-model:checked="record._checked" />
          </template>
          <template v-else-if="column.key === 'name'">{{ record.name }}</template>
          <template v-else-if="column.key === 'ref'">
            <span class="text-xs">{{ record.ref }}</span>
          </template>
          <template v-else-if="column.key === 'power'">
            <Tag :color="powerTag(record.power_state).color">
              {{ powerTag(record.power_state).text }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'spec'">
            <span class="text-xs">{{ record.cpu || '-' }}C / {{ record.memory_mb || 0 }}MB</span>
          </template>
          <template v-else-if="column.key === 'disks'">
            {{ (record.disks || []).length }}
          </template>
          <template v-else-if="column.key === 'size'">
            {{ formatBytes(record.total_size_bytes || 0) }}
          </template>
          <template v-else-if="column.key === 'excluded'">
            <span class="text-xs text-red-500">
              {{
                (record.excluded_disks || []).length
                  ? (record.excluded_disks || []).map((d: any) => `${d.key}:${d.reason}`).join('；')
                  : '-'
              }}
            </span>
          </template>
        </template>
      </Table>
      <div class="mt-3 grid grid-cols-2 gap-3 md:grid-cols-5">
        <div>
          <div class="mb-1 text-sm">备份间隔（分钟）</div>
          <InputNumber v-model:value="protectForm.interval" :min="5" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">一致性</div>
          <Select
            v-model:value="protectForm.consistency"
            :options="[
              { label: '崩溃一致', value: 'crash' },
              { label: '文件系统一致（需 guest tools）', value: 'fs' },
              { label: '应用一致（VSS/静默脚本）', value: 'app' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">RPO 目标（分钟）</div>
          <InputNumber v-model:value="protectForm.rpo" :min="1" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">保留天数</div>
          <InputNumber v-model:value="protectForm.days" :min="0" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">保留个数</div>
          <InputNumber v-model:value="protectForm.count" :min="0" class="w-full" />
        </div>
      </div>
      <div class="mt-3 flex justify-end">
        <Button type="primary" @click="protectVms">建立保护</Button>
      </div>
    </Modal>
  </PageContainer>
</template>
