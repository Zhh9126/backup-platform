<script lang="ts" setup>
/**
 * 备份记录（/records）：统一备份记录目录 + 恢复入口 + 日志/锁定/完整性/安全检测/
 * 归档浏览/存储副本/池副本/PITR/对象级恢复等动作。
 *
 * 相对旧页的低风险修正：
 * - 异源 OS 行的恢复/删除使用 record_id（旧页用 `os:<id>` 字符串，onclick 语法错误）
 * - 对象弹窗每次打开清空「表改名」（旧页残留上次输入）
 * - 删除操作系统记录使用确认弹窗
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';

import { useRoute, useRouter } from 'vue-router';

import {
  Alert,
  Button,
  Input,
  Modal,
  Pagination,
  Select,
  Spin,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  copyText,
  downloadByUrl,
  formatBytes,
  formatDateTime,
  formatDuration,
  getErrorMessage,
} from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import PrecheckModal from '../_shared/PrecheckModal.vue';
import {
  categoryOfDbType,
  RECORD_TYPE_OPTIONS,
  recTypeMatch,
} from '../_shared/labels';
import { promptText } from '../_shared/verify';
import ArchiveModal from './components/ArchiveModal.vue';
import ObjectRestoreModal from './components/ObjectRestoreModal.vue';
import PitrModal from './components/PitrModal.vue';
import PoolReplicasModal from './components/PoolReplicasModal.vue';
import RemoteCopiesModal from './components/RemoteCopiesModal.vue';
import SecurityCheckModal from './components/SecurityCheckModal.vue';

type Row = Record<string, any>;

const PAGE_SIZE = 10;
const UNION_TYPES = ['os', 'vm', 'netdev', 'ai'];
const PITR_TYPES = ['mysql', 'mariadb', 'postgresql', 'oracle'];
const MYSQL_FAMILY = ['mysql', 'mariadb', 'postgresql'];

const route = useRoute();
const router = useRouter();

const rawRows = ref<Row[]>([]);
const loading = ref(false);
const errorText = ref('');
const page = ref(1);
const keyword = ref('');
const typeFilter = ref('');
const statusFilter = ref('');
const taskFilter = ref('');
const selectedKeys = ref<Array<number | string>>([]);
const sourceCounts = ref<Record<string, number>>({});
const tasks = ref<Row[]>([]);
const taskNames = reactive<Record<string, string>>({});
const policyId = ref('');
const policyName = ref('');
const policyEnabled = ref(false);
const policyError = ref('');

const logOpen = ref(false);
const logLoading = ref(false);
const logError = ref('');
const logDetail = ref<null | Row>(null);
const logPathHint = ref('');
const logPathLevel = ref('');

const pitrOpen = ref(false);
const pitrRecord = ref<null | Row>(null);
const pitrDbType = ref('');

const objectOpen = ref(false);
const objectRecord = ref<null | Row>(null);

const archiveOpen = ref(false);
const archiveId = ref<null | number | string>(null);

const remoteOpen = ref(false);
const remoteId = ref<null | number | string>(null);

const poolOpen = ref(false);
const poolId = ref<null | number | string>(null);

const securityOpen = ref(false);
const securityId = ref<null | number | string>(null);

const precheck = reactive<{
  error: string;
  loading: boolean;
  open: boolean;
  result: any;
  target: null | Row;
}>({ error: '', loading: false, open: false, result: null, target: null });

let searchTimer: null | ReturnType<typeof setTimeout> = null;

const typeOptions = computed(() =>
  RECORD_TYPE_OPTIONS.map((opt) => {
    if (
      opt.value &&
      ['ai', 'netdev', 'os', 'vm'].includes(opt.value) &&
      Number(sourceCounts.value[opt.value] || 0) > 0
    ) {
      return { ...opt, label: `${opt.label} (${sourceCounts.value[opt.value]})` };
    }
    return opt;
  }),
);

const taskOptions = computed(() => [
  { label: '全部任务', value: '' },
  ...tasks.value.map((t: Row) => ({ label: t.name, value: String(t.id) })),
]);

const sourceParam = computed(() => {
  const type = typeFilter.value;
  if (!type) return 'all';
  if (UNION_TYPES.includes(type)) return type;
  return 'backup';
});

const filteredRows = computed(() => {
  const st = statusFilter.value;
  const type = typeFilter.value;
  return rawRows.value
    .filter((row) => (st ? row.status === st : true))
    .filter((row) => recTypeMatch(row, type));
});

const pagedRows = computed(() => {
  const start = (page.value - 1) * PAGE_SIZE;
  return filteredRows.value.slice(start, start + PAGE_SIZE);
});

const rowSelection = computed<any>(() => ({
  getCheckboxProps: (record: Row) => ({ disabled: Boolean(record.is_unified) }),
  onChange: (keys: Array<number | string>) => {
    selectedKeys.value = keys;
  },
  preserveSelectedRowKeys: true,
  selectedRowKeys: selectedKeys.value,
}));

const columns: any[] = [
  { key: 'no', title: '#', width: 56 },
  { key: 'biz', title: '业务系统' },
  { key: 'host', title: '备份 IP', width: 130 },
  { key: 'dbtype', title: '数据库类型', width: 120 },
  { key: 'mode', title: '备份方式', width: 100 },
  { key: 'started', title: '备份时间', width: 165 },
  { key: 'duration', title: '耗时', width: 90 },
  { key: 'status', title: '状态', width: 170 },
  { key: 'size', title: '大小', width: 100 },
  { key: 'checksum', title: '校验', width: 120 },
  { key: 'cdc', title: 'CDC 基线', width: 150 },
  { key: 'actions', title: '操作', width: 420 },
];

function rowKey(row: Row): number | string {
  return row.is_unified ? String(row.uid || row.id) : row.id;
}

function cdcText(row: Row): string {
  if (row.binlog_file && row.binlog_pos) return `${row.binlog_file}:${row.binlog_pos}`;
  return row.wal_lsn || '-';
}

function sizeText(row: Row): string {
  const base = row.size_human || formatBytes(row.size_bytes || 0);
  return row.is_unified && row.file_count ? `${base} · ${row.file_count} 个文件` : base;
}

function canRestore(row: Row): boolean {
  return row.status === 'success' || row.status === 'simulated';
}

function isPitrSupported(row: Row): boolean {
  return PITR_TYPES.includes(String(row.db_type || ''));
}

function isMysqlFamily(row: Row): boolean {
  return MYSQL_FAMILY.includes(String(row.db_type || ''));
}

function cloneable(row: Row): boolean {
  const t = String(row.db_type || '');
  return Boolean(
    t && !['file', 'vm', 'object_storage', 'synology', 'netdev'].includes(t),
  );
}

function hasRemoteCopies(row: Row): boolean {
  return Boolean(row.remote_copies && String(row.remote_copies) !== '[]');
}

function securityBadge(row: Row): { color: string; label: string } | null {
  if (row.quarantined) return { color: 'error', label: '已隔离' };
  if (row.security_level === 'suspect') return { color: 'warning', label: '可疑' };
  if (row.locked) return { color: 'success', label: '锁定' };
  return null;
}

async function loadTasks() {
  try {
    const res = await recoveryApi.getTasks();
    tasks.value = asList<Row>(res);
    for (const t of tasks.value) taskNames[String(t.id)] = t.name || `任务 ${t.id}`;
  } catch {
    tasks.value = [];
  }
}

async function loadSourceCounts() {
  try {
    const res: any = await recoveryApi.getRecordSourceCounts();
    sourceCounts.value = res && typeof res === 'object' ? res : {};
  } catch {
    sourceCounts.value = {};
  }
}

async function loadPolicy() {
  if (!policyId.value) return;
  policyError.value = '';
  try {
    const pol: any = await recoveryApi.getPolicy(policyId.value);
    policyName.value = `${pol?.name || `策略 ${policyId.value}`}（共 ${pol?.bound_task_count || 0} 个任务）`;
    policyEnabled.value = true;
  } catch (error: any) {
    policyError.value = getErrorMessage(error, '加载保护策略信息失败');
    policyEnabled.value = false;
  }
}

async function loadRecords() {
  loading.value = true;
  errorText.value = '';
  const params: Row = {
    keyword: keyword.value.trim() || undefined,
    policy_id: policyId.value || undefined,
    source: sourceParam.value,
    task_id: !policyId.value && taskFilter.value ? taskFilter.value : undefined,
  };
  try {
    const res = await recoveryApi.getRecords(params);
    rawRows.value = asList<Row>(res);
  } catch (error: any) {
    rawRows.value = [];
    errorText.value = getErrorMessage(error, '加载备份记录失败');
  } finally {
    loading.value = false;
  }
}

function onSearchInput() {
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    void loadRecords();
  }, 300);
}

function onTypeChange() {
  selectedKeys.value = [];
  void loadRecords();
}

function onStatusChange() {
  selectedKeys.value = [];
  // 手动改状态筛选后清除 URL 的 status，刷新不再回退（旧页行为）
  if (route.query.status !== undefined) {
    const query = { ...route.query };
    delete query.status;
    void router.replace({ query });
  }
  void loadRecords();
}

function clearPolicyFilter() {
  policyId.value = '';
  policyEnabled.value = false;
  policyName.value = '';
  policyError.value = '';
  const query = { ...route.query };
  delete query.policy_id;
  void router.replace({ query });
  void loadRecords();
}

function changePage(next: number) {
  page.value = next;
}

function exportRecords(format: string) {
  downloadByUrl(recoveryApi.downloadRecordExport(format));
}

function goRestore(record: Row) {
  const cat = categoryOfDbType(record.db_type);
  void router.push({ path: `/restore/${cat}`, query: { record_id: String(record.id) } });
}

function goOsBackup(record: Row) {
  void router.push({
    path: '/os-backup',
    query: { record: String(record.record_id ?? record.id) },
  });
}

function goVmRestore(record: Row) {
  void router.push({ path: '/restore/vm', query: { rp_id: String(record.id), type: 'vm' } });
}

function goNetdev(record: Row) {
  void router.push({ path: '/netdev', query: { record: String(record.id) } });
}

function goClone(record: Row) {
  void router.push({ path: '/clone', query: { record: String(record.id) } });
}

function goObjectStorage(record: Row) {
  void router.push({ path: '/object_storage', query: { record: String(record.id) } });
}

function goContainer(record: Row) {
  void router.push({ path: '/container', query: { record: String(record.id) } });
}

function downloadRecord(record: Row) {
  downloadByUrl(recoveryApi.recordDownloadUrl(record.id));
}

function downloadNetdev(record: Row) {
  downloadByUrl(`/api/netdev/backups/${record.id}/download`);
}

async function viewLog(record: Row) {
  logOpen.value = true;
  logLoading.value = true;
  logError.value = '';
  logDetail.value = null;
  logPathHint.value = '';
  logPathLevel.value = '';
  try {
    const detail: any = await recoveryApi.getRecord(record.id);
    logDetail.value = detail;
    if (detail?.backup_path) {
      try {
        const info: any = await recoveryApi.getPathInfo(detail.backup_path);
        if (info?.success && info?.hint) {
          logPathHint.value = info.hint;
          logPathLevel.value = info.level || '';
        }
      } catch {
        // 路径提示失败不影响日志弹窗
      }
    }
  } catch (error: any) {
    logError.value = getErrorMessage(error, '加载日志失败');
  } finally {
    logLoading.value = false;
  }
}

async function copyLogMessage() {
  const ok = await copyText(String(logDetail.value?.message || ''));
  message[ok ? 'success' : 'warning'](
    ok ? '已复制到剪贴板' : '复制失败（浏览器限制），请手动选择复制',
  );
}

function lock(record: Row) {
  void promptText({
    description: '请填写原因（可留空）：',
    placeholder: '锁定原因',
    title: `对备份记录 ${record.id} 施加保留锁定（默认永久）？`,
  }).then(async (reason) => {
    if (reason === null) return;
    try {
      const res: any = await recoveryApi.lockRecord(record.id, {
        days: 0,
        reason: reason || '',
      });
      message.success(
        `已锁定：写保护 ${res?.write_protected || 0} 个文件${res?.fs_immutable ? '，内核 immutable 已生效' : ''}`,
      );
      await loadRecords();
    } catch {
      // 请求层已 toast
    }
  });
}

function unlock(record: Row) {
  void promptText({
    description: '这是抗勒索关键闸门，请填写原因（审计必填）：',
    placeholder: '解锁原因（必填）',
    title: `解除记录 ${record.id} 的保留锁定？`,
  }).then(async (reason) => {
    if (!reason || !reason.trim()) return;
    try {
      await recoveryApi.unlockRecord(record.id, { reason });
      message.success('已解除保留锁定（已留 critical 审计）');
      await loadRecords();
    } catch {
      // 请求层已 toast
    }
  });
}

async function verifyIntegrity(record: Row) {
  try {
    const res: any = await recoveryApi.verifyRecordIntegrity(record.id);
    const drift = res?.status === 'drift';
    message[drift ? 'error' : 'success'](
      `完整性复检：${res?.message || res?.status}${drift ? '（已触发防勒索隔离与告警）' : ''}`,
    );
    await loadRecords();
  } catch {
    // 请求层已 toast
  }
}

function runSecurityCheck(record: Row) {
  securityId.value = record.id;
  securityOpen.value = true;
}

async function openPrecheck(record: Row) {
  precheck.open = true;
  precheck.loading = true;
  precheck.result = null;
  precheck.error = '';
  precheck.target = record;
  try {
    precheck.result = await recoveryApi.restorePrecheck(
      record.id,
      {},
      { skipErrorMessage: true, timeout: 90_000 } as any,
    );
  } catch (error: any) {
    precheck.error = `恢复预检失败: ${getErrorMessage(error, '未知错误')}`;
  } finally {
    precheck.loading = false;
  }
}

function onPrecheckGo() {
  const target = precheck.target;
  precheck.open = false;
  if (target) goRestore(target);
}

function openObject(record: Row) {
  objectRecord.value = record;
  objectOpen.value = true;
}

function openArchive(record: Row) {
  archiveId.value = record.id;
  archiveOpen.value = true;
}

function openRemote(record: Row) {
  remoteId.value = record.id;
  remoteOpen.value = true;
}

function openPool(record: Row) {
  poolId.value = record.id;
  poolOpen.value = true;
}

function openPitr(record: Row) {
  pitrRecord.value = record;
  pitrDbType.value = String(record.db_type || '');
  pitrOpen.value = true;
}

function deleteOsRecord(record: Row) {
  Modal.confirm({
    content:
      '确认删除这条操作系统备份记录？（只删记录，归档文件保留在磁盘上；如需连产物一起删，请到操作系统备份页处理）',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      await recoveryApi.deleteOsRecord(record.record_id ?? record.id);
      message.success('记录已删除');
      await loadRecords();
    },
    title: '确认删除',
  });
}

function onPitrDone() {
  void loadRecords();
}

function onObjectDone() {
  void loadRecords();
}

watch(
  () => filteredRows.value.length,
  (len) => {
    const max = Math.max(1, Math.ceil(len / PAGE_SIZE));
    if (page.value > max) page.value = max;
  },
);

onMounted(async () => {
  const query = route.query;
  if (query.type && RECORD_TYPE_OPTIONS.some((o) => o.value === String(query.type))) {
    typeFilter.value = String(query.type);
  }
  if (query.status) statusFilter.value = String(query.status);
  if (query.policy_id) policyId.value = String(query.policy_id);
  await Promise.all([loadTasks(), loadSourceCounts(), loadPolicy()]);
  await loadRecords();
});

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer);
});
</script>

<template>
  <PageContainer title="备份记录">
    <template #subtitle>
      数据库 · 文件 · 对象存储 · 操作系统 · 虚拟化 · 网络设备 · AI 的统一备份记录目录；支持 PITR / 对象级 / 副本克隆
    </template>
    <template #extra>
      <Button @click="loadRecords">刷新</Button>
      <Button @click="exportRecords('csv')">CSV</Button>
      <Button @click="exportRecords('xlsx')">Excel</Button>
      <Button @click="exportRecords('docx')">Word</Button>
      <Button @click="exportRecords('pdf')">PDF</Button>
    </template>

    <div class="mb-3 flex flex-wrap items-center gap-2">
      <Input
        v-model:value="keyword"
        class="max-w-64"
        placeholder="搜索业务系统 / IP…"
        @input="onSearchInput"
        @press-enter="loadRecords()"
      />
      <Select
        v-model:value="typeFilter"
        class="w-40"
        :options="typeOptions"
        @change="onTypeChange"
      />
      <Select
        v-model:value="taskFilter"
        class="w-44"
        :disabled="policyEnabled"
        :options="taskOptions"
        @change="loadRecords()"
      />
      <Select
        v-model:value="statusFilter"
        class="w-36"
        :options="[
          { label: '全部状态', value: '' },
          { label: '仅成功', value: 'success' },
          { label: '仅失败', value: 'failed' },
          { label: '运行中', value: 'running' },
          { label: '已停止', value: 'cancelled' },
        ]"
        @change="onStatusChange"
      />
      <span class="text-sm text-muted-foreground">已选 {{ selectedKeys.length }} 项</span>
    </div>

    <Alert
      v-if="policyEnabled"
      class="mb-3"
      show-icon
      type="info"
    >
      <template #message>
        <span>
          当前按保护策略过滤：<strong>{{ policyName }}</strong>
        </span>
        <Button class="ml-3" size="small" @click="clearPolicyFilter">清除过滤</Button>
      </template>
    </Alert>
    <Alert v-if="policyError" class="mb-3" :message="policyError" show-icon type="error" />

    <details class="mb-3 rounded border p-2 text-sm">
      <summary class="cursor-pointer">
        「校验」列到底验了什么？——备份后自动校验原理（点开查看）
      </summary>
      <div class="mt-2 space-y-2 text-xs leading-6 text-muted-foreground">
        <p>
          每次备份成功后，平台会自动对产物做两级校验（无需人工触发），结果写入该记录的
          <code>verified</code> 与 <code>verify_msg</code>，鼠标悬停「校验✓」徽章即可看到本次结论原文。
        </p>
        <ol class="list-decimal pl-5">
          <li>
            <b>L1 完整性（校验和）</b>：计算产物 sha256 并落库（超过约 2GB 的大文件会跳过，避免全量哈希拖慢备份主流程）；再与同任务上一条成功记录的校验和比对——若完全一致，结论里会标注“与上次一致（疑似源未变更）”，用来发现“备份任务一直在跑成功、但源数据其实没变化”的假象。
          </li>
          <li>
            <b>L2 可用性（产物头探测）</b>：按数据库类型读取产物头部若干字节做格式识别——gzip / zstd 压缩魔数；MySQL 的 -- MySQL dump、CREATE、INSERT 关键字；PostgreSQL 的 PostgreSQL / pg_dump 标记等；其它类型则至少确认产物存在、非空、可读。识别失败不会把成功备份判成失败，但会如实写入结论。
          </li>
        </ol>
        <p>
          <b>它不做什么（重要）</b>：这是产物级校验，证明“备份文件生成且格式可识别”，不等于真的把数据恢复了一遍。要验证“能不能真的恢复出来”，请用恢复校验页、克隆服务或数据恢复页。校验未通过时不会删除备份，记录照常保留，只是没有绿色「校验✓」。
        </p>
      </div>
    </details>

    <Alert v-if="errorText" class="mb-3" :message="errorText" show-icon type="error" />

    <Spin :spinning="loading">
      <Table
        :columns="columns"
        :data-source="pagedRows"
        :locale="{ emptyText: '暂无记录' }"
        :pagination="false"
        :row-key="rowKey"
        :row-selection="rowSelection"
        :scroll="pagedRows.length > 0 ? { x: 1700 } : undefined"
        size="small"
      >
        <template #bodyCell="{ column, record, index }">
          <template v-if="column.key === 'no'">
            {{ (page - 1) * PAGE_SIZE + index + 1 }}
          </template>
          <template v-else-if="column.key === 'biz'">
            <div>{{ record.biz_label || '-' }}</div>
            <div class="text-xs text-muted-foreground">{{ record.host_ip || '-' }}</div>
          </template>
          <template v-else-if="column.key === 'host'">
            <code>{{ record.host_ip || '-' }}</code>
          </template>
          <template v-else-if="column.key === 'dbtype'">
            {{ record.db_type_display || record.db_type || '-' }}
            <Tag
              v-if="record.is_unified"
              class="ml-1"
              title="该记录来自其它记录表"
            >
              {{ record.src_label || '来源页' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'mode'">
            <span
              v-if="!record.is_unified"
              :title="
                record.backup_mode_inferred
                  ? '历史记录未单独存备份方式，此处按任务当前配置推断'
                  : '创建记录时落库的实际备份方式'
              "
            >
              {{ record.backup_mode_display || '-' }}
            </span>
            <span v-else>{{ record.backup_mode_display || '-' }}</span>
          </template>
          <template v-else-if="column.key === 'started'">
            <span :title="record.finished_at || ''">
              {{ formatDateTime(record.started_at) }}
            </span>
          </template>
          <template v-else-if="column.key === 'duration'">
            {{ formatDuration(record.duration_sec) }}
          </template>
          <template v-else-if="column.key === 'status'">
            <div class="flex flex-wrap items-center gap-1">
              <StatusTag :status="record.status" />
              <Tag
                v-if="record.verified"
                color="success"
                :title="`已自动校验（产物级）：${record.verify_msg || '通过'}`"
              >
                校验✓
              </Tag>
              <Tag
                v-else-if="record.verify_msg"
                :title="`自动校验未通过：${record.verify_msg}`"
                color="warning"
              >
                未校验
              </Tag>
              <Tag
                v-if="!record.is_unified && securityBadge(record)"
                :color="securityBadge(record)?.color"
                :title="
                  record.quarantined
                    ? '已被防勒索隔离：禁止恢复与下载'
                    : record.security_level === 'suspect'
                      ? '安全检测发现可疑特征，需人工复核'
                      : '保留锁定中：禁止清理/删除'
                "
              >
                {{ securityBadge(record)?.label }}
              </Tag>
            </div>
          </template>
          <template v-else-if="column.key === 'size'">
            {{ sizeText(record) }}
          </template>
          <template v-else-if="column.key === 'checksum'">
            <span :title="record.checksum || ''">
              {{ record.checksum ? String(record.checksum).slice(0, 12) : '-' }}
            </span>
          </template>
          <template v-else-if="column.key === 'cdc'">
            <code v-if="!record.is_unified" class="text-xs">{{ cdcText(record) }}</code>
            <span v-else class="text-xs" :title="record.detail || ''">
              {{ record.detail || '-' }}
            </span>
          </template>
          <template v-else-if="column.key === 'actions'">
            <div class="flex flex-wrap items-center gap-1">
              <!-- 异源行（os / vm / netdev / ai） -->
              <template v-if="record.is_unified">
                <Button
                  v-if="record.source === 'os' && record.status === 'success' && record.backup_path"
                  size="small"
                  type="link"
                  @click="goOsBackup(record)"
                >
                  恢复
                </Button>
                <Button
                  v-if="record.source === 'os'"
                  danger
                  size="small"
                  type="link"
                  @click="deleteOsRecord(record)"
                >
                  删除
                </Button>
                <Button
                  v-if="record.source === 'vm' && record.status === 'success' && record.backup_path"
                  size="small"
                  type="link"
                  @click="goVmRestore(record)"
                >
                  恢复
                </Button>
                <template
                  v-if="
                    record.source === 'netdev' &&
                    record.status === 'success' &&
                    record.backup_path
                  "
                >
                  <Button size="small" type="link" @click="goNetdev(record)">
                    查看配置
                  </Button>
                  <Button size="small" type="link" @click="downloadNetdev(record)">
                    下载
                  </Button>
                </template>
              </template>

              <!-- 普通备份记录 -->
              <template v-else>
                <Button
                  v-if="canRestore(record)"
                  size="small"
                  type="link"
                  @click="goRestore(record)"
                >
                  恢复
                </Button>
                <Button
                  v-if="
                    record.status === 'failed' ||
                    record.status === 'error' ||
                    record.message
                  "
                  size="small"
                  type="link"
                  @click="viewLog(record)"
                >
                  日志
                </Button>
                <Button
                  v-if="record.backup_path"
                  size="small"
                  type="link"
                  @click="downloadRecord(record)"
                >
                  下载
                </Button>
                <Button
                  v-if="
                    record.backup_path &&
                    record.db_type === 'file' &&
                    !record.quarantined
                  "
                  size="small"
                  type="link"
                  @click="openArchive(record)"
                >
                  浏览文件
                </Button>
                <template v-if="canRestore(record)">
                  <Button
                    v-if="record.locked"
                    size="small"
                    type="link"
                    @click="unlock(record)"
                  >
                    解锁
                  </Button>
                  <Button v-else size="small" type="link" @click="lock(record)">
                    锁定
                  </Button>
                  <Button size="small" type="link" @click="verifyIntegrity(record)">
                    完整性复检
                  </Button>
                  <Button size="small" type="link" @click="runSecurityCheck(record)">
                    安全检测
                  </Button>
                  <Button size="small" type="link" @click="openPrecheck(record)">
                    恢复预检
                  </Button>
                  <Button size="small" type="link" @click="openPool(record)">
                    副本分布
                  </Button>
                  <Button
                    v-if="hasRemoteCopies(record)"
                    size="small"
                    type="link"
                    @click="openRemote(record)"
                  >
                    存储副本
                  </Button>
                  <Button
                    v-if="cloneable(record)"
                    size="small"
                    type="link"
                    @click="goClone(record)"
                  >
                    克隆
                  </Button>
                </template>
                <Button
                  v-if="canRestore(record) && isPitrSupported(record)"
                  size="small"
                  type="link"
                  @click="openPitr(record)"
                >
                  PITR
                </Button>
                <Button
                  v-if="canRestore(record) && isMysqlFamily(record)"
                  size="small"
                  type="link"
                  @click="openObject(record)"
                >
                  对象
                </Button>
                <Button
                  v-if="
                    record.backup_path &&
                    record.db_type === 'object_storage' &&
                    !record.quarantined
                  "
                  size="small"
                  type="link"
                  @click="goObjectStorage(record)"
                >
                  对象
                </Button>
                <Button
                  v-if="
                    record.backup_path &&
                    ['docker', 'container', 'k8s'].includes(String(record.db_type || ''))
                  "
                  size="small"
                  type="link"
                  @click="goContainer(record)"
                >
                  明细
                </Button>
              </template>
            </div>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] ?? '-' }}
          </template>
        </template>
      </Table>
    </Spin>

    <div class="mt-3 flex items-center justify-between gap-2">
      <span class="text-sm text-muted-foreground">
        共 {{ filteredRows.length }} 条 · 第 {{ page }} /
        {{ Math.max(1, Math.ceil(filteredRows.length / PAGE_SIZE)) }} 页
      </span>
      <Pagination
        :current="page"
        :page-size="PAGE_SIZE"
        :show-size-changer="false"
        :total="filteredRows.length"
        @change="changePage"
      />
    </div>

    <!-- 备份任务日志 -->
    <Modal
      v-model:open="logOpen"
      title="备份任务日志"
      :width="840"
      :footer="null"
    >
      <Spin :spinning="logLoading">
        <Alert v-if="logError" :message="logError" show-icon type="error" />
        <template v-else-if="logDetail">
          <div class="grid grid-cols-2 gap-2 md:grid-cols-4">
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">任务</div>
              <div class="font-medium">
                {{ taskNames[String(logDetail.task_id)] || logDetail.task_id }}
              </div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">类型</div>
              <div class="font-medium">
                {{ logDetail.backup_type_display || logDetail.backup_type || '-' }}
              </div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">数据库</div>
              <div class="font-medium">
                {{ logDetail.db_type_display || logDetail.db_type || '-' }}
              </div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">状态</div>
              <StatusTag :status="logDetail.status" />
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">大小</div>
              <div class="font-medium">{{ logDetail.size_human || '0 B' }}</div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">开始时间</div>
              <div class="font-mono text-xs">{{ formatDateTime(logDetail.started_at) }}</div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">完成时间</div>
              <div class="font-mono text-xs">{{ formatDateTime(logDetail.finished_at) }}</div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">耗时</div>
              <div class="font-mono text-xs">
                {{ logDetail.duration_sec ? formatDuration(logDetail.duration_sec) : '-' }}
              </div>
            </div>
          </div>

          <div class="mt-3">
            <div class="mb-1 text-sm font-semibold">错误信息 / 结果说明</div>
            <pre
              class="max-h-96 overflow-auto rounded border p-2 text-xs whitespace-pre-wrap break-all"
              :class="
                logDetail.status === 'failed' || logDetail.status === 'error'
                  ? 'border-danger bg-danger/5'
                  : ''
              "
            >{{ logDetail.message || '(无 message 字段)' }}</pre>
            <Button class="mt-1" size="small" @click="copyLogMessage">复制日志</Button>
          </div>

          <div class="mt-3 rounded border p-2">
            <div class="text-xs text-muted-foreground">备份文件路径</div>
            <div class="font-mono text-xs break-all">
              {{ logDetail.backup_path || '(无)' }}
            </div>
            <div
              v-if="logPathHint"
              class="mt-1 text-xs"
              :class="logPathLevel === 'danger' ? 'font-bold text-danger' : 'text-muted-foreground'"
            >
              {{ logPathHint }}
            </div>
          </div>

          <div class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">SHA256 校验和</div>
              <div class="truncate font-mono text-xs">{{ logDetail.checksum || '-' }}</div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">CDC 基线</div>
              <div class="font-mono text-xs">{{ cdcText(logDetail) }}</div>
            </div>
            <div class="rounded border p-2">
              <div class="text-xs text-muted-foreground">耗时</div>
              <div class="font-mono text-xs">
                {{ logDetail.duration_sec ? formatDuration(logDetail.duration_sec) : '-' }}
              </div>
            </div>
          </div>
        </template>
      </Spin>
    </Modal>

    <PitrModal
      v-model:open="pitrOpen"
      :db-type="pitrDbType"
      :record="pitrRecord"
      @done="onPitrDone"
    />
    <ObjectRestoreModal
      v-model:open="objectOpen"
      :record="objectRecord"
      @done="onObjectDone"
    />
    <ArchiveModal v-model:open="archiveOpen" :record-id="archiveId" />
    <RemoteCopiesModal v-model:open="remoteOpen" :record-id="remoteId" />
    <PoolReplicasModal v-model:open="poolOpen" :record-id="poolId" />
    <SecurityCheckModal v-model:open="securityOpen" :record-id="securityId" />
    <PrecheckModal
      v-model:open="precheck.open"
      :error="precheck.error"
      go-text="去恢复"
      :loading="precheck.loading"
      :result="precheck.result"
      title="恢复预检"
      @go="onPrecheckGo"
    />
  </PageContainer>
</template>
