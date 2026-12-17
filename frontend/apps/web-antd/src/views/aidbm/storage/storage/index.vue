<script lang="ts" setup>
/**
 * 存储设备纳管（旧 /storage）：本地落点、三级存储目标、池复制（两地三中心）、
 * 冷热分级生命周期、主机诊断、带宽仲裁、分块去重测算。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import {
  Alert,
  Button,
  InputNumber,
  message,
  Select,
  SelectOption,
  Switch,
  Tag,
} from 'ant-design-vue';

import { storageApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import {
  formatBytes,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { confirmAction, promptAction } from '../shared/utils';
import LocalRootModal from './components/LocalRootModal.vue';
import PoolChainModal from './components/PoolChainModal.vue';
import ReplicaImportModal from './components/ReplicaImportModal.vue';
import ReplicationConfigModal from './components/ReplicationConfigModal.vue';
import TargetModal from './components/TargetModal.vue';

defineOptions({ name: 'AidbmStoragePage' });

const route = useRoute();
const router = useRouter();

const KIND_META: Record<
  string,
  { addLabel: string; label: string; preset: string }
> = {
  dedup: { addLabel: '新增去重池', label: '去重池', preset: 'dedup' },
  file: { addLabel: '新增文件存储', label: '文件存储（NFS / CIFS / SFTP）', preset: 'mount' },
  ftp: { addLabel: '新增 FTP 存储目标', label: 'FTP 存储', preset: 'ftp' },
  local: { addLabel: '新增本地存储', label: '本地磁盘', preset: 'local' },
  mount: { addLabel: '新增外挂存储目标', label: '外挂存储', preset: 'mount' },
  nfs: { addLabel: '新增 NFS 挂载点', label: 'NFS 挂载', preset: 'mount' },
  object: { addLabel: '新增对象存储', label: '对象存储（S3 / MinIO）', preset: 's3' },
  tape: { addLabel: '新增磁带库', label: '磁带库', preset: 'tape' },
};

const KIND_CHIPS = [
  { key: '', label: '全部' },
  { key: 'object', label: '对象存储' },
  { key: 'file', label: '文件存储' },
  { key: 'ftp', label: 'FTP' },
  { key: 'local', label: '本地磁盘' },
  { key: 'tape', label: '磁带' },
  { key: 'dedup', label: '去重池' },
];

const kind = computed(() => {
  const raw = String(route.query.kind || '').toLowerCase();
  return raw && KIND_META[raw] ? raw : '';
});
const kindMeta = computed(() => (kind.value ? KIND_META[kind.value]! : null));

const loading = ref(false);
const targetsLoading = ref(false);
const localRoot = ref<Record<string, any>>({});
const pathInfo = ref<Record<string, any>>({});
const usage = ref<Record<string, any>>({});
const targets = ref<any[]>([]);
const deps = ref<Record<string, any>>({});
const dedupStats = ref<Record<string, any>>({});
const chains = ref<any[]>([]);
const poolsLoading = ref(false);
const lifecycleLoading = ref(false);
const lifecycleStatus = ref<Record<string, any>>({});
const lifecycleMsg = ref('');
const hostTuning = ref<Record<string, any>>({});
const tuningLoading = ref(false);
const bw = ref<Record<string, any>>({});
const bwLoading = ref(false);
const tasks = ref<any[]>([]);
const dedupTaskId = ref<number | string>('');
const dedupMsg = ref('');
const dedupResult = ref('');
const chunkStats = ref<Record<string, any>>({});
const estimateBusy = ref(false);
const actionBusy = ref('');

const lifecycleForm = reactive({
  cap: 85,
  enabled: true,
  expiry: true,
  l1l2: 7,
  l2l3: 30,
  retain: 90,
});

// ---------------- 弹窗状态 ----------------
const targetModal = reactive<{
  open: boolean;
  presetType: string;
  targetId: null | number;
}>({ open: false, presetType: '', targetId: null });
const localRootOpen = ref(false);
const replicationOpen = ref(false);
const poolModal = reactive<{ chainId: null | number; open: boolean }>({
  chainId: null,
  open: false,
});
const importOpen = ref(false);

function filterByKind(list: any[]): any[] {
  if (!kind.value) return list;
  const typ = (t: any) => String(t?.type || '').toLowerCase();
  switch (kind.value) {
    case 'dedup': {
      return list.filter((t) => typ(t) === 'dedup');
    }
    case 'file': {
      return list.filter((t) => ['mount', 'sftp'].includes(typ(t)));
    }
    case 'ftp': {
      return list.filter((t) => typ(t) === 'ftp');
    }
    case 'local': {
      return list.filter((t) => typ(t) === 'local');
    }
    case 'mount': {
      return list.filter((t) => typ(t) === 'mount');
    }
    case 'nfs': {
      return list.filter((t) => typ(t) === 'mount' && mountMedium(t) === 'nfs');
    }
    case 'object': {
      return list.filter((t) => ['minio', 's3'].includes(typ(t)));
    }
    case 'tape': {
      return list.filter((t) => typ(t) === 'tape');
    }
    default: {
      return list;
    }
  }
}

function mountMedium(t: any): string {
  const ex = t?.extra_options;
  const obj = typeof ex === 'object' && ex ? ex : {};
  return String(obj.medium || '').toLowerCase();
}

const filteredTargets = computed(() => filterByKind(targets.value));
const tierTargets = (tier: number) =>
  filteredTargets.value.filter((t) => Number(t.tier) === tier);

const depMissing = computed(
  () => !deps.value.minio || !deps.value.s3,
);

function statusPill(t: any): { color: string; label: string } {
  if (!t.enabled) return { color: 'default', label: '已禁用' };
  if (t.last_error) return { color: 'error', label: '异常' };
  if (t.last_test_at) return { color: 'success', label: '已连接' };
  return { color: 'warning', label: '未测试' };
}

function poolKindLabel(t: any): string {
  const m: Record<string, string> = {
    archive: '归档冷池',
    dedup: '重删池',
    synthetic: '合成池',
  };
  return m[String(t.pool_kind || '')] || '';
}

function fromNow(iso: any): string {
  if (!iso) return '尚未测试';
  const t = new Date(String(iso).includes('T') ? iso : String(iso).replace(' ', 'T'));
  if (Number.isNaN(t.getTime())) return '已测试';
  const diff = (Date.now() - t.getTime()) / 1000;
  if (diff < 0 || diff < 60) return '刚刚检查';
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前检查`;
  if (diff < 86_400) return `${Math.floor(diff / 3600)} 小时前检查`;
  return `${Math.floor(diff / 86_400)} 天前检查`;
}

function sourceBadge(source: string): { color: string; label: string } {
  if (source === 'ui') return { color: 'processing', label: '界面配置' };
  if (source === 'env') return { color: 'default', label: '环境变量 / config.json' };
  return { color: 'warning', label: '默认路径（未配置）' };
}

// ---------------- 加载 ----------------
async function loadLocalRoot() {
  try {
    const d: any = await storageApi.localRoot();
    localRoot.value = d || {};
    pathInfo.value = {};
    if (d?.path) {
      try {
        const pi: any = await storageApi.pathInfo(d.path);
        if (pi?.success && pi?.hint) pathInfo.value = pi;
      } catch {
        /* ignore */
      }
    }
  } catch {
    /* 请求层已提示 */
  }
}

async function loadUsage() {
  try {
    usage.value = (await storageApi.usage()) || {};
  } catch {
    usage.value = { error: true };
  }
}

async function loadDeps() {
  try {
    const d: any = await storageApi.types();
    deps.value = d?.dependencies || {};
  } catch {
    deps.value = {};
  }
}

async function loadDedupStats() {
  const ids = targets.value.filter((t) => t.type === 'dedup').map((t) => t.id);
  await Promise.all(
    ids.map(async (id) => {
      try {
        const d: any = await storageApi.dedupStats(id);
        dedupStats.value = { ...dedupStats.value, [id]: d?.stats || {} };
      } catch {
        /* ignore */
      }
    }),
  );
}

async function loadTargets() {
  targetsLoading.value = true;
  try {
    const res: any = await storageApi.targets();
    targets.value = Array.isArray(res?.targets) ? res.targets : [];
    void loadDedupStats();
  } catch {
    /* 请求层已提示 */
  } finally {
    targetsLoading.value = false;
  }
}

async function loadPools() {
  poolsLoading.value = true;
  try {
    const res: any = await storageApi.poolChains();
    chains.value = Array.isArray(res?.chains) ? res.chains : [];
  } catch {
    chains.value = [];
  } finally {
    poolsLoading.value = false;
  }
}

async function loadLifecycle() {
  lifecycleLoading.value = true;
  try {
    const d: any = await storageApi.lifecycle();
    if (isApiError(d)) {
      message.error(getApiErrorText(d, '加载生命周期状态失败'));
      return;
    }
    const cfg = d?.config || {};
    lifecycleForm.l1l2 = cfg.l1_to_l2_days ?? 7;
    lifecycleForm.l2l3 = cfg.l2_to_l3_days ?? 30;
    lifecycleForm.cap = cfg.capacity_threshold_pct ?? 85;
    lifecycleForm.retain = cfg.retention_days ?? 90;
    lifecycleForm.enabled = Boolean(cfg.enabled);
    lifecycleForm.expiry = Boolean(cfg.enable_expiry);
    lifecycleStatus.value = d?.status || {};
    const st = d?.status || {};
    const types = Object.keys(st.set_types || {})
      .map((k) => `${k}:${st.set_types[k]}`)
      .join(' / ');
    lifecycleMsg.value = `共 ${st.total_sets || 0} 个备份集（${types || '—'}）`;
  } catch {
    /* 请求层已提示 */
  } finally {
    lifecycleLoading.value = false;
  }
}

async function loadTuning() {
  tuningLoading.value = true;
  try {
    hostTuning.value = (await storageApi.hostTuning()) || {};
  } catch {
    hostTuning.value = {};
  } finally {
    tuningLoading.value = false;
  }
}

async function loadBw() {
  bwLoading.value = true;
  try {
    bw.value = (await storageApi.bwBroker()) || {};
  } catch {
    bw.value = {};
  } finally {
    bwLoading.value = false;
  }
}

async function loadDedupTools() {
  try {
    const d: any = await storageApi.tasks(200);
    tasks.value = Array.isArray(d) ? d : Array.isArray(d?.items) ? d.items : [];
    if (!dedupTaskId.value && tasks.value.length) {
      dedupTaskId.value = tasks.value[0]?.id ?? '';
    }
  } catch {
    tasks.value = [];
  }
  try {
    const c: any = await storageApi.chunkStoreStats();
    if (c?.ok) chunkStats.value = c.stats || {};
  } catch {
    chunkStats.value = {};
  }
}

async function init() {
  loading.value = true;
  try {
    await Promise.all([
      loadUsage(),
      loadLocalRoot(),
      loadTargets(),
      loadDeps(),
      loadPools(),
      loadLifecycle(),
      loadTuning(),
      loadBw(),
      loadDedupTools(),
    ]);
  } finally {
    loading.value = false;
  }
}

// ---------------- 目标操作 ----------------
function openTargetModal(id: null | number, presetType = '') {
  targetModal.targetId = id;
  targetModal.presetType = presetType;
  targetModal.open = true;
}

function openAdd() {
  openTargetModal(null, kindMeta.value?.preset || '');
}

async function onTargetSaved() {
  await Promise.all([loadTargets(), loadDeps()]);
}

async function testTarget(row: any) {
  actionBusy.value = `test-${row.id}`;
  try {
    const r: any = await storageApi.testTarget(row.id);
    if (r?.ok) message.success(`连接成功: ${r.message || ''}`);
    else message.error(`连接失败: ${r.message || ''}`);
    await loadTargets();
  } catch {
    /* 请求层已提示 */
  } finally {
    actionBusy.value = '';
  }
}

async function setDefaultTarget(row: any) {
  try {
    await storageApi.setDefaultTarget(row.id);
    message.success('已设为默认');
    await loadTargets();
  } catch {
    /* 请求层已提示 */
  }
}

async function deleteTarget(row: any) {
  const ok = await confirmAction({
    content: '此操作不可逆。',
    danger: true,
    title: `确定删除存储目标「${row.name}」？`,
  });
  if (!ok) return;
  try {
    await storageApi.deleteTarget(row.id);
    message.success(`已删除: ${row.name}`);
    await loadTargets();
  } catch {
    /* 请求层已提示 */
  }
}

async function dedupGc(row: any) {
  try {
    const d: any = await storageApi.dedupGc(row.id);
    const r = d?.result || {};
    message.success(
      `压实完成：回收 ${r.orphan_chunks || 0} 块 / 释放 ${formatBytes(r.freed_bytes || 0)}`,
    );
    await loadTargets();
  } catch {
    /* 请求层已提示 */
  }
}

async function dedupVerify(row: any) {
  actionBusy.value = `verify-${row.id}`;
  message.info('仓库自检中（逐块校验，大库需要时间）…');
  try {
    const d: any = await storageApi.dedupVerify(row.id);
    const r = d?.result || {};
    if (r.ok) {
      message.success(`自检通过：${r.checked_chunks || 0} 块 / ${r.snapshots || 0} 个快照均完好`);
    } else {
      const first = (r.issues || [])[0] || {};
      message.error(`自检发现 ${(r.issues || []).length} 项问题，首个：${first.type || '-'}`);
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    actionBusy.value = '';
  }
}

async function dedupReplicate(row: any) {
  const peers = targets.value.filter(
    (t) => String(t.type) === 'dedup' && String(t.id) !== String(row.id),
  );
  if (!peers.length) {
    message.warning('没有其它去重池可作为复制目标（需先新建一个 dedup 类型存储池）');
    return;
  }
  let peer = peers[0];
  if (peers.length > 1) {
    const lines = peers.map((p, i) => `${i + 1}. ${p.name}（${p.id}）`).join('\n');
    const ans = await promptAction({
      content: `可选去重池：\n${lines}`,
      initialValue: '1',
      title: '块级复制到哪个去重池？（输入编号）',
    });
    if (!ans) return;
    const idx = Number.parseInt(ans, 10) - 1;
    if (!peers[idx]) {
      message.warning('编号无效');
      return;
    }
    peer = peers[idx]!;
  }
  try {
    message.info('块级复制中（只传目标缺失块，不重压缩）…');
    const r2: any = await storageApi.dedupReplicate(row.id, { target_id: peer.id });
    const x = r2?.result || {};
    message.success(
      `块级复制完成：传输 ${x.chunks_transferred || 0} 块 / ${formatBytes(x.bytes_transferred || 0)}，跳过（目标已有）${x.chunks_skipped || 0} 块`,
    );
    await loadTargets();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 池复制 ----------------
async function runPool(row: any) {
  const rid = await promptAction({
    placeholder: '输入备份记录 ID',
    required: true,
    title: `对哪条备份记录执行该链复制？`,
  });
  if (!rid) return;
  try {
    const d: any = await storageApi.runPoolChain(row.id, { record_id: Number(rid) });
    const r = d?.result || {};
    const sites = (r.sites || []).map((s: any) => `站点${s.seq}=${s.status}`).join(' ');
    message[r.ok ? 'success' : 'error'](
      r.ok ? `池复制完成：${sites}` : `池复制存在失败：${sites}`,
    );
    await loadPools();
  } catch {
    /* 请求层已提示 */
  }
}

async function deletePool(row: any) {
  const ok = await confirmAction({
    content: '仅删除链编排，存储目标与已有副本不受影响。',
    danger: true,
    title: '删除复制作业链？',
  });
  if (!ok) return;
  try {
    await storageApi.deletePoolChain(row.id);
    message.success('已删除');
    await loadPools();
  } catch {
    /* 请求层已提示 */
  }
}

function openPoolModal(id: null | number) {
  poolModal.chainId = id;
  poolModal.open = true;
}

// ---------------- 生命周期 ----------------
async function saveLifecycle() {
  const cfg = {
    capacity_threshold_pct: Number(lifecycleForm.cap) || 0,
    enable_expiry: lifecycleForm.expiry ? 1 : 0,
    enabled: lifecycleForm.enabled ? 1 : 0,
    l1_to_l2_days: Number(lifecycleForm.l1l2) || 0,
    l2_to_l3_days: Number(lifecycleForm.l2l3) || 0,
    retention_days: Number(lifecycleForm.retain) || 0,
  };
  try {
    const res: any = await storageApi.saveLifecycle(cfg);
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '保存失败'));
      return;
    }
    message.success('生命周期策略已保存');
    await loadLifecycle();
  } catch {
    /* 请求层已提示 */
  }
}

async function runLifecycle() {
  try {
    const d: any = await storageApi.runLifecycle();
    if (isApiError(d)) {
      message.error(getApiErrorText(d, '执行失败'));
      return;
    }
    const s = d?.summary || {};
    message.success(`生命周期执行完成：流转 ${s.moved || 0}，清理 ${s.expired || 0}，异常 ${s.errors || 0}`);
    await loadLifecycle();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 去重测算 ----------------
async function doEstimate() {
  if (!dedupTaskId.value) return;
  dedupMsg.value = '测算中…';
  dedupResult.value = '';
  estimateBusy.value = true;
  try {
    const d: any = await storageApi.dedupEstimate({ task_id: Number(dedupTaskId.value) });
    dedupMsg.value = '';
    if (d?.ok === false || d?.error) {
      dedupResult.value = d?.error || '测算失败';
      return;
    }
    dedupResult.value =
      `固定块复用率 ${(Number(d.fixed?.reuse || 0) * 100).toFixed(1)}%（${d.fixed?.chunks_a ?? 0} 块） · ` +
      `可变长块复用率 ${(Number(d.cdc?.reuse || 0) * 100).toFixed(1)}%（${d.cdc?.chunks_a ?? 0} 块，平均 ${d.cdc?.avg_chunk_kb ?? 0} KB） · ` +
      `扫描 ${(Number(d.scanned_bytes || 0) / 1_048_576).toFixed(1)} MB`;
  } catch (error: any) {
    const data = error?.response?.data;
    dedupMsg.value = '';
    dedupResult.value = `测算失败: ${data?.error || getErrorMessage(error)}`;
  } finally {
    estimateBusy.value = false;
  }
}

function lifecycleTierText(tier: string): string {
  const t = lifecycleStatus.value?.tiers?.[tier];
  return t ? `${t.count} 个 · ${t.human || '0 B'}` : '0 个';
}

function onKindChange(k: string) {
  void router.push(k ? { path: '/storage', query: { kind: k } } : { path: '/storage' });
}

onMounted(() => {
  void init();
});
</script>

<template>
  <PageContainer
    subtitle="统一纳管常见备份落点：本地磁盘(DAS) · NFS/CIFS/SFTP 文件存储 · S3/MinIO 对象存储 · FTP/FTPS · 磁带库 · 去重池。iSCSI / FC 光纤盘阵请在主机侧挂载成目录后按「文件存储」纳管。"
    title="存储设备纳管"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button :loading="loading" @click="init">刷新</Button>
      </div>
    </template>

    <!-- 类型筛选（替代侧栏重复入口；?kind= 深链） -->
    <div class="mb-3 flex flex-wrap gap-2">
      <Button
        v-for="c in KIND_CHIPS"
        :key="c.key"
        :type="kind === c.key ? 'primary' : 'default'"
        size="small"
        @click="onKindChange(c.key)"
      >
        {{ c.label }}
      </Button>
    </div>

    <div
      v-if="kindMeta"
      class="mb-3 flex flex-wrap items-center gap-2 rounded border border-blue-200 bg-blue-50 px-3 py-2 text-sm dark:border-blue-800 dark:bg-blue-950"
    >
      <Tag color="processing">筛选</Tag>
      <span>当前按介质筛选：<b>{{ kindMeta.label }}</b> · 共 {{ filteredTargets.length }} 项</span>
      <Button size="small" @click="onKindChange('')">显示全部介质</Button>
      <Button class="ml-auto" size="small" type="primary" @click="openAdd">
        {{ kindMeta.addLabel }}
      </Button>
    </div>

    <!-- 本地备份存储位置 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex flex-wrap items-start justify-between gap-2">
        <div>
          <div class="font-medium">
            本地备份存储位置 <Tag class="ml-1">备份第一落点</Tag>
          </div>
          <div class="text-xs text-gray-500">
            备份文件先落盘到该目录，再按策略复制到 MinIO / S3。未配置对象存储时，这里是备份的唯一存放位置。
          </div>
        </div>
        <Button @click="localRootOpen = true">修改存储位置</Button>
      </div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
        <div class="md:col-span-2">
          <div class="text-xs text-gray-500">当前存储路径</div>
          <div class="break-all font-mono text-sm">{{ localRoot.path || '加载中...' }}</div>
          <div class="mt-1">
            <Tag
              v-if="localRoot.source"
              :color="sourceBadge(localRoot.source).color"
            >
              {{ sourceBadge(localRoot.source).label }}
            </Tag>
            <span v-if="localRoot.source !== 'ui' && localRoot.env_path" class="ml-1 text-xs text-gray-500">
              BACKUP_ROOT={{ localRoot.env_path }}
            </span>
            <span v-else-if="localRoot.source === 'default'" class="ml-1 text-xs text-gray-500">
              默认为程序安装目录下 backups
            </span>
            <Tag v-if="localRoot.writable === false" class="ml-1" color="error">不可写</Tag>
            <div
              v-if="pathInfo.hint"
              class="mt-1 text-xs"
              :class="pathInfo.level === 'danger' ? 'font-bold text-red-600' : 'text-gray-500'"
            >
              {{ pathInfo.hint }}
            </div>
          </div>
        </div>
        <div>
          <div class="text-xs text-gray-500">该目录已存放备份</div>
          <div class="text-sm">
            <b>{{ formatBytes(localRoot.data?.bytes || 0) }}</b>
            <span class="text-xs text-gray-500">
              / {{ localRoot.data?.files || 0 }} 个文件{{ localRoot.data?.approximate ? '（近似）' : '' }}
            </span>
          </div>
        </div>
        <div>
          <div class="text-xs text-gray-500">所在磁盘可用</div>
          <div class="text-sm">
            <template v-if="localRoot.disk?.total_bytes">
              <b>{{ formatBytes(localRoot.disk.free_bytes || 0) }}</b>
              <span class="text-xs text-gray-500"> / {{ formatBytes(localRoot.disk.total_bytes || 0) }}</span>
            </template>
            <span v-else class="text-gray-500">-</span>
          </div>
        </div>
      </div>
      <div v-if="localRoot.disk?.total_bytes" class="mt-2">
        <div class="h-1.5 w-full overflow-hidden rounded bg-gray-200 dark:bg-gray-700">
          <div
            class="h-full rounded"
            :class="
              (localRoot.disk.used_percent || 0) >= 95
                ? 'bg-red-500'
                : (localRoot.disk.used_percent || 0) >= 85
                  ? 'bg-amber-500'
                  : 'bg-green-500'
            "
            :style="{ width: `${Math.min(100, localRoot.disk.used_percent || 0)}%` }"
          ></div>
        </div>
        <div class="text-xs text-gray-500">磁盘已用 {{ localRoot.disk.used_percent || 0 }}%</div>
      </div>
      <Alert
        v-if="localRoot.persistence?.level === 'warn'"
        :message="localRoot.persistence.message"
        class="mt-2"
        show-icon
        type="warning"
      />
      <Alert
        v-if="localRoot.object_storage_configured === false"
        class="mt-2"
        show-icon
        type="info"
      >
        <template #message>
          尚未配置 MinIO / S3 对象存储，备份文件只保存在本地：<code>{{ localRoot.path }}</code>
          （布局 <code>{{ localRoot.layout || '' }}</code>）。请确认该目录磁盘容量充足，并做好持久化或定期向离线介质转移。
        </template>
      </Alert>
    </div>

    <!-- 三级架构 -->
    <div class="mb-4 grid grid-cols-1 gap-3 md:grid-cols-3">
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="mb-2 flex items-center justify-between">
          <span class="font-medium">L1 MinIO 热数据</span>
          <Tag>热数据</Tag>
        </div>
        <div class="text-sm">
          <template v-if="tierTargets(1).filter((t) => t.enabled).length">
            <span class="text-green-600">
              {{ tierTargets(1).filter((t) => t.enabled).length }} 个目标
            </span>
            <span
              v-if="tierTargets(1).filter((t) => t.enabled && t.last_error).length"
              class="ml-1 text-red-600"
            >
              {{ tierTargets(1).filter((t) => t.enabled && t.last_error).length }} 个异常
            </span>
          </template>
          <span v-else class="text-gray-400">未配置</span>
        </div>
        <div v-if="usage && usage.error === undefined && usage.used_percent !== undefined" class="mt-2">
          <div class="h-1.5 w-full overflow-hidden rounded bg-gray-200 dark:bg-gray-700">
            <div
              class="h-full rounded"
              :class="
                usage.used_percent >= 95
                  ? 'bg-red-500'
                  : usage.used_percent >= 85
                    ? 'bg-amber-500'
                    : 'bg-green-500'
              "
              :style="{ width: `${usage.used_percent || 0}%` }"
            ></div>
          </div>
          <div class="text-xs text-gray-500">
            已用 {{ usage.used_percent || 0 }}% · {{ formatBytes(usage.used_bytes) }}/{{ formatBytes(usage.total_bytes) }}
          </div>
          <div
            v-if="!tierTargets(1).some((t) => t.enabled && t.type === 'minio') && usage.path"
            class="mt-1 truncate text-xs text-gray-500"
            :title="usage.path"
          >
            未配 MinIO，本地落盘：<code>{{ usage.path }}</code>
          </div>
        </div>
        <div class="mt-2 text-xs text-gray-500">高频访问对象存储，所有备份先写入此处（第一落点）</div>
        <div class="mt-2 space-y-2">
          <div v-if="!tierTargets(1).length" class="text-center text-xs text-gray-400">暂无配置</div>
          <div
            v-for="t in tierTargets(1)"
            :key="t.id"
            class="rounded border border-gray-200 p-2 dark:border-gray-700"
            :class="{ 'opacity-50': !t.enabled }"
          >
            <div class="flex flex-wrap items-center gap-1">
              <b class="truncate">{{ t.name }}</b>
              <Tag v-if="t.is_default" color="processing">默认</Tag>
              <Tag v-if="poolKindLabel(t)">{{ poolKindLabel(t) }}</Tag>
              <Tag :color="statusPill(t).color" :title="t.last_error || ''">
                {{ statusPill(t).label }}
              </Tag>
            </div>
            <div v-if="t.endpoint" class="truncate text-xs text-gray-500">{{ t.endpoint }}</div>
            <div v-if="t.bucket" class="truncate text-xs text-gray-500">{{ t.bucket }}</div>
            <div v-if="t.last_test_at" class="text-[11px] text-gray-400">{{ fromNow(t.last_test_at) }}</div>
            <div v-if="t.type === 'dedup'" class="text-xs text-cyan-700">
              去重：逻辑 {{ formatBytes(dedupStats[t.id]?.logical_bytes || 0) }} · 物理
              {{ formatBytes(dedupStats[t.id]?.physical_bytes || 0) }} · 节省
              {{ dedupStats[t.id]?.saved_pct || 0 }}%
              <Button size="small" type="link" @click="dedupGc(t)">压实</Button>
              <Button :loading="actionBusy === `verify-${t.id}`" size="small" type="link" @click="dedupVerify(t)">自检</Button>
              <Button size="small" type="link" @click="dedupReplicate(t)">块级复制</Button>
            </div>
            <div class="mt-1 flex flex-wrap gap-1">
              <Button size="small" @click="openTargetModal(t.id)">编辑</Button>
              <Button :loading="actionBusy === `test-${t.id}`" size="small" @click="testTarget(t)">测试连接</Button>
              <Button v-if="!t.is_default" size="small" @click="setDefaultTarget(t)">设为默认</Button>
              <Button danger size="small" @click="deleteTarget(t)">删除</Button>
            </div>
          </div>
        </div>
      </div>

      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="mb-2 flex items-center justify-between">
          <span class="font-medium">L2 S3 冷数据</span>
          <Tag>冷归档</Tag>
        </div>
        <div class="text-sm">
          <template v-if="tierTargets(2).filter((t) => t.enabled).length">
            <span class="text-green-600">{{ tierTargets(2).filter((t) => t.enabled).length }} 个目标</span>
          </template>
          <span v-else class="text-gray-400">未配置</span>
        </div>
        <div class="mt-2 text-xs text-gray-500">长期归档存储，由 L1 实时推送，异地容灾兜底</div>
        <div class="mt-2 space-y-2">
          <div v-if="!tierTargets(2).length" class="text-center text-xs text-gray-400">暂无配置</div>
          <div
            v-for="t in tierTargets(2)"
            :key="t.id"
            class="rounded border border-gray-200 p-2 dark:border-gray-700"
            :class="{ 'opacity-50': !t.enabled }"
          >
            <div class="flex flex-wrap items-center gap-1">
              <b class="truncate">{{ t.name }}</b>
              <Tag v-if="t.is_default" color="processing">默认</Tag>
              <Tag v-if="poolKindLabel(t)">{{ poolKindLabel(t) }}</Tag>
              <Tag :color="statusPill(t).color" :title="t.last_error || ''">{{ statusPill(t).label }}</Tag>
            </div>
            <div v-if="t.endpoint" class="truncate text-xs text-gray-500">{{ t.endpoint }}</div>
            <div v-if="t.bucket" class="truncate text-xs text-gray-500">{{ t.bucket }}</div>
            <div v-if="t.last_test_at" class="text-[11px] text-gray-400">{{ fromNow(t.last_test_at) }}</div>
            <div class="mt-1 flex flex-wrap gap-1">
              <Button size="small" @click="openTargetModal(t.id)">编辑</Button>
              <Button :loading="actionBusy === `test-${t.id}`" size="small" @click="testTarget(t)">测试连接</Button>
              <Button v-if="!t.is_default" size="small" @click="setDefaultTarget(t)">设为默认</Button>
              <Button danger size="small" @click="deleteTarget(t)">删除</Button>
            </div>
          </div>
        </div>
      </div>

      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="mb-2 flex items-center justify-between">
          <span class="font-medium">L3 源端本地路径</span>
          <Tag>离线导出</Tag>
        </div>
        <div class="text-sm">
          <template v-if="tierTargets(3).filter((t) => t.enabled).length">
            <span class="text-green-600">{{ tierTargets(3).filter((t) => t.enabled).length }} 个目标</span>
          </template>
          <span v-else class="text-gray-400">未配置</span>
        </div>
        <div class="mt-2 text-xs text-gray-500">服务端本地目录，备份可导出至此供离线转移</div>
        <div class="mt-2 space-y-2">
          <div v-if="!tierTargets(3).length" class="text-center text-xs text-gray-400">暂无配置</div>
          <div
            v-for="t in tierTargets(3)"
            :key="t.id"
            class="rounded border border-gray-200 p-2 dark:border-gray-700"
            :class="{ 'opacity-50': !t.enabled }"
          >
            <div class="flex flex-wrap items-center gap-1">
              <b class="truncate">{{ t.name }}</b>
              <Tag v-if="t.is_default" color="processing">默认</Tag>
              <Tag v-if="poolKindLabel(t)">{{ poolKindLabel(t) }}</Tag>
              <Tag :color="statusPill(t).color" :title="t.last_error || ''">{{ statusPill(t).label }}</Tag>
            </div>
            <div v-if="t.endpoint" class="truncate text-xs text-gray-500">{{ t.endpoint }}</div>
            <div v-if="t.last_test_at" class="text-[11px] text-gray-400">{{ fromNow(t.last_test_at) }}</div>
            <div class="mt-1 flex flex-wrap gap-1">
              <Button size="small" @click="openTargetModal(t.id)">编辑</Button>
              <Button :loading="actionBusy === `test-${t.id}`" size="small" @click="testTarget(t)">测试连接</Button>
              <Button v-if="!t.is_default" size="small" @click="setDefaultTarget(t)">设为默认</Button>
              <Button danger size="small" @click="deleteTarget(t)">删除</Button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <Alert v-if="depMissing" class="mb-3" show-icon type="warning">
      <template #message>
        MinIO/S3 SDK 未安装，MinIO 和 S3 存储功能不可用。请执行：<code>pip install minio</code>
      </template>
    </Alert>

    <!-- 操作栏 -->
    <div class="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="flex flex-wrap gap-2">
        <Button type="primary" @click="openAdd">新增存储目标</Button>
        <Button :loading="targetsLoading" @click="loadTargets">刷新</Button>
      </div>
      <Button @click="replicationOpen = true">复制策略</Button>
    </div>

    <!-- 空状态 -->
    <div
      v-if="!targetsLoading && !filteredTargets.length"
      class="mb-4 rounded-lg border border-dashed p-8 text-center"
    >
      <template v-if="kindMeta">
        <div class="mb-2 text-base font-medium">还没有{{ kindMeta.label }}目标</div>
        <p class="mb-3 text-sm text-gray-500">
          当前按介质筛选：<b>{{ kindMeta.label }}</b>，暂无匹配的存储目标。<br />
          点击下方按钮新增一个，或返回 <a class="text-primary underline" href="/storage" @click.prevent="onKindChange('')">全部介质</a> 查看已配置的存储池。
        </p>
        <Button type="primary" @click="openAdd">{{ kindMeta.addLabel }}</Button>
      </template>
      <template v-else>
        <div class="mb-2 text-base font-medium">还没有任何存储目标</div>
        <p class="mb-3 text-sm text-gray-500">
          存储目标是备份文件的落点：MinIO 热数据(L1) → S3 冷归档(L2) → 源端本地路径(L3)。<br />
          建议先添加至少一个 MinIO 或 S3 目标。
        </p>
        <Button type="primary" @click="openAdd">立即添加第一个存储目标</Button>
      </template>
    </div>

    <!-- 池复制 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div class="font-medium">池复制（两地三中心）</div>
        <div class="flex flex-wrap gap-2">
          <Button @click="importOpen = true">从副本清单导入</Button>
          <Button type="primary" @click="openPoolModal(null)">新建复制作业链</Button>
          <Button :loading="poolsLoading" @click="loadPools">刷新</Button>
        </div>
      </div>
      <p class="mb-2 text-xs text-gray-500">
        把存储目标组织成「生产中心 → 同城灾备 → 异地灾备」站点点位链：serial 逐级级联（上游成功才向下游复制）、parallel 扇出并行；备份成功后自动执行，副本分布可查、异地副本可取回。
      </p>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-3">链路</th>
              <th class="py-1 pr-3">站点拓扑</th>
              <th class="py-1 pr-3">模式</th>
              <th class="py-1 pr-3">最近执行</th>
              <th class="py-1 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!chains.length">
              <td class="py-4 text-center text-gray-400" colspan="5">
                暂无复制作业链——点击「新建复制作业链」把存储目标组织成两地三中心链路。
              </td>
            </tr>
            <tr v-for="ch in chains" :key="ch.id" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-2 pr-3">
                <b>{{ ch.name }}</b>
                <Tag v-if="!ch.enabled" class="ml-1">停用</Tag>
              </td>
              <td class="py-2 pr-3 text-xs">
                <template v-for="(s, i) in ch.sites || []" :key="i">
                  <span :title="`${s.site_role_cn || ''} · ${s.target_type || ''}`">
                    {{ s.name || s.target_name }}
                  </span>
                  <span v-if="i !== (ch.sites || []).length - 1" class="mx-1 text-gray-400">→</span>
                </template>
              </td>
              <td class="py-2 pr-3 text-xs">
                {{ ch.mode === 'parallel' ? '扇出并行' : '逐级级联' }}
              </td>
              <td class="py-2 pr-3 text-xs">
                <template v-if="ch.last_run_at">
                  {{ formatDateTime(ch.last_run_at) }} ·
                  <Tag :color="ch.last_result?.ok ? 'success' : 'error'">
                    {{ ch.last_result?.ok ? '全站成功' : '存在失败' }}
                  </Tag>
                  （备份记录 {{ ch.last_result?.record_id || '-' }}）
                </template>
                <span v-else class="text-gray-400">未执行</span>
              </td>
              <td class="whitespace-nowrap py-2 text-right">
                <Button class="mr-1" size="small" @click="runPool(ch)">执行</Button>
                <Button class="mr-1" size="small" @click="openPoolModal(ch.id)">编辑</Button>
                <Button danger size="small" @click="deletePool(ch)">删除</Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 生命周期 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="font-medium">冷热分级生命周期</div>
          <div class="text-xs text-gray-500">
            按年龄 / 容量在 L1 MinIO → L2 S3 间自动流转与到期清理
          </div>
        </div>
        <div class="flex flex-wrap gap-2">
          <Button :loading="lifecycleLoading" @click="loadLifecycle">刷新</Button>
          <Button type="primary" @click="runLifecycle">立即执行</Button>
        </div>
      </div>
      <div class="mb-3 grid grid-cols-1 gap-2 md:grid-cols-3">
        <div class="rounded border border-gray-200 p-2 text-sm dark:border-gray-700">
          <b>L1 MinIO 热数据</b>：{{ lifecycleTierText('1') }}
        </div>
        <div class="rounded border border-gray-200 p-2 text-sm dark:border-gray-700">
          <b>L2 S3 冷数据</b>：{{ lifecycleTierText('2') }}
        </div>
        <div class="rounded border border-gray-200 p-2 text-sm dark:border-gray-700">
          <b>L3 源端导出</b>：{{ lifecycleTierText('3') }}
        </div>
      </div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-xs">L1→L2 年龄阈值（天）</div>
          <InputNumber v-model:value="lifecycleForm.l1l2" :min="0" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs">L2 冷归档保留（天）</div>
          <InputNumber v-model:value="lifecycleForm.l2l3" :min="0" class="w-full" />
          <div class="text-xs text-gray-500">L3 源端本地路径为复制终态导出，不参与自动生命周期流转。</div>
        </div>
        <div>
          <div class="mb-1 text-xs">L1 容量触发阈值（%）</div>
          <InputNumber v-model:value="lifecycleForm.cap" :max="100" :min="0" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs">保留天数（到期清理）</div>
          <InputNumber v-model:value="lifecycleForm.retain" :min="0" class="w-full" />
        </div>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-4">
        <div class="flex items-center gap-2">
          <Switch v-model:checked="lifecycleForm.enabled" />
          <span class="text-sm">启用生命周期</span>
        </div>
        <div class="flex items-center gap-2">
          <Switch v-model:checked="lifecycleForm.expiry" />
          <span class="text-sm">启用到期清理</span>
        </div>
        <Button class="ml-auto" @click="saveLifecycle">保存策略</Button>
      </div>
      <div class="mt-2 text-xs text-gray-500">{{ lifecycleMsg }}</div>
    </div>

    <!-- 主机诊断 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div class="font-medium">主机内核 / IO 调优诊断</div>
        <div class="flex items-center gap-2">
          <Tag :color="hostTuning.summary?.advice ? 'warning' : 'success'">
            {{ hostTuning.summary?.verdict || '-' }}（{{ hostTuning.summary?.ok || 0 }}/{{ hostTuning.summary?.total || 0 }}）
          </Tag>
          <Button :loading="tuningLoading" @click="loadTuning">重新检测</Button>
        </div>
      </div>
      <p class="mb-2 text-xs text-gray-500">
        只读检查：脏页回写、swappiness、IO 调度器、io_uring、挂载选项。平台不会自动修改系统参数，命令由运维在维护窗口执行。
      </p>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-2">检查项</th>
              <th class="py-1 pr-2">当前值</th>
              <th class="py-1 pr-2">推荐</th>
              <th class="py-1 pr-2">状态</th>
              <th class="py-1 pr-2">说明 / 执行命令</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!hostTuning.checks?.length">
              <td class="py-4 text-center text-gray-400" colspan="5">
                {{ tuningLoading ? '检测中…' : '暂无检查项' }}
              </td>
            </tr>
            <tr v-for="c in hostTuning.checks || []" :key="c.item" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-1 pr-2">{{ c.item }}</td>
              <td class="py-1 pr-2 font-mono text-xs">{{ c.actual }}</td>
              <td class="py-1 pr-2 font-mono text-xs">{{ c.recommend }}</td>
              <td class="py-1 pr-2">
                <Tag :color="c.ok === true ? 'success' : c.ok === false ? 'warning' : 'default'">
                  {{ c.ok === true ? '符合' : c.ok === false ? '建议调整' : '未知' }}
                </Tag>
              </td>
              <td class="py-1 pr-2 text-xs">
                {{ c.hint }}
                <div v-if="c.apply_cmd" class="mt-1 font-mono text-gray-400">{{ c.apply_cmd }}</div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 带宽仲裁 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div class="font-medium">并发带宽分配（Max-Min 公平仲裁）</div>
        <div class="flex items-center gap-2">
          <Tag :color="bw.enabled ? 'success' : 'default'">
            {{ bw.enabled ? `已启用 · 配额 ${bw.global_quota_kbps} KB/s` : '未启用（按任务限速）' }}
          </Tag>
          <Button :loading="bwLoading" @click="loadBw">刷新</Button>
        </div>
      </div>
      <p class="mb-2 text-xs text-gray-500">
        配置 global_bandwidth_kbps 后，多任务并发时按权重公平分配总出口配额：需求低于份额的任务先满足，剩余额度留在池中。未配置时按各任务自身的限速执行。
      </p>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-2">任务</th>
              <th class="py-1 pr-2">任务限速 (KB/s)</th>
              <th class="py-1 pr-2">实得额度 (KB/s)</th>
              <th class="py-1 pr-2">空闲 (s)</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!bw.active?.length">
              <td class="py-4 text-center text-gray-400" colspan="4">暂无活跃备份任务</td>
            </tr>
            <tr v-for="r in bw.active || []" :key="r.task_id" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-1 pr-2">{{ r.task_id }}</td>
              <td class="py-1 pr-2 font-mono text-xs">{{ r.task_limit_kbps }}</td>
              <td class="py-1 pr-2 font-mono text-xs">{{ r.allocated_kbps }}</td>
              <td class="py-1 pr-2 text-xs">{{ r.idle_sec }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="mt-2 text-xs text-gray-500">{{ bw.note || '' }}</div>
    </div>

    <!-- 分块去重测算 -->
    <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 font-medium">分块去重测算（可变长 vs 固定块）</div>
      <p class="mb-2 text-xs text-gray-500">
        选一个任务，测算它最近两次成功备份产物之间的可复用块占比。可变长分块命中率明显更高，说明启用分块去重能真正省下带宽与存储；压缩产物因字节整体移位，固定块命中率通常极低。
      </p>
      <div class="flex flex-wrap items-center gap-2">
        <Select v-model:value="dedupTaskId" class="w-72" placeholder="选择任务">
          <SelectOption v-for="t in tasks" :key="t.id" :value="t.id">{{ t.name }}</SelectOption>
        </Select>
        <Button :loading="estimateBusy" @click="doEstimate">测算</Button>
        <span class="text-xs text-gray-500">{{ dedupMsg }}</span>
      </div>
      <div v-if="dedupResult" class="mt-2 text-sm">{{ dedupResult }}</div>
      <div class="mt-2 text-xs text-gray-500">
        分块存储：{{ chunkStats.blocks || 0 }} 个块 · {{ chunkStats.manifests || 0 }} 份清单 · 占用 {{ chunkStats.physical_human || '0 B' }}
      </div>
    </div>

    <!-- 弹窗 -->
    <TargetModal
      v-model:open="targetModal.open"
      :preset-type="targetModal.presetType"
      :target-id="targetModal.targetId"
      @saved="onTargetSaved"
    />
    <LocalRootModal
      v-model:open="localRootOpen"
      @saved="() => { loadLocalRoot(); loadUsage(); loadTargets(); }"
    />
    <ReplicationConfigModal v-model:open="replicationOpen" />
    <PoolChainModal
      v-model:open="poolModal.open"
      :chain-id="poolModal.chainId"
      @saved="loadPools"
    />
    <ReplicaImportModal v-model:open="importOpen" @saved="loadTargets" />
  </PageContainer>
</template>
