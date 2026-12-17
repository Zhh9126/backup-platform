<script lang="ts" setup>
/**
 * /clone — 克隆服务（克隆请求 + 已拉起的克隆库 VDB 区块）。
 * 能力：立即克隆（备份记录 / 数据库任务直连）、预检、执行日志、失败诊断、校验、
 * 接管检查、恢复到异机、克隆快照、VDB 列表与快照、销毁。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';
import { useRouter } from 'vue-router';

import {
  Alert,
  AutoComplete,
  Button,
  Checkbox,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  copyText,
  formatBytes,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import {
  tablePagination,
  useAutoRefresh,
  useMetaDisplay,
} from '../_shared';

defineOptions({ name: 'AidbmDrClone' });

const router = useRouter();
const { loadMeta, typeLabel } = useMetaDisplay();

const SNAP_SUPPORT = ['mariadb', 'mysql', 'postgresql', 'kingbase'];

// ---------------- 列表 ----------------
const clones = ref<any[]>([]);
const clonesLoading = ref(false);
const clonesPage = ref(1);
const vdbs = ref<any[]>([]);
const vdbsLoading = ref(false);
const vdbsPage = ref(1);
const capabilities = ref<any[]>([]);
const autoRefresh = ref(true);
let clonePollTimer: ReturnType<typeof setTimeout> | null = null;

const cloneColumns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '源备份记录', key: 'source', width: 170 },
  { title: '源库类型', key: 'db_type', width: 100 },
  { title: '目标环境', key: 'target_env', width: 110 },
  { title: '目标主机', dataIndex: 'target_host', key: 'target_host', width: 130 },
  { title: '状态', key: 'status', width: 120 },
  { title: '申请人', dataIndex: 'requested_by', key: 'requested_by', width: 90 },
  { title: '申请时间', key: 'created_at', width: 130 },
  { title: '完成时间', key: 'updated_at', width: 130 },
  { title: '到期', key: 'expires_at', width: 170 },
  { title: 'VDB 连接', key: 'vdb', width: 200 },
  { title: '数据量', key: 'size', width: 140 },
  { title: '操作', key: 'actions', fixed: 'right', width: 300 },
];
const vdbColumns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '实例名', key: 'name', width: 150 },
  { title: '类型', key: 'db_type', width: 110 },
  { title: '源记录', key: 'source_record_id', width: 110 },
  { title: '端口', dataIndex: 'port', key: 'port', width: 70 },
  { title: '连接串', key: 'conn', width: 240 },
  { title: '状态', key: 'status', width: 90 },
  { title: '创建时间', key: 'created_at', width: 150 },
  { title: '过期时间', key: 'expires_at', width: 190 },
  { title: '操作', key: 'actions', width: 150, fixed: 'right' },
];
const clonesPagination = computed(() => ({
  ...tablePagination(15),
  current: clonesPage.value,
  total: clones.value.length,
  onChange: (p: number) => {
    clonesPage.value = p;
  },
}));
const vdbsPagination = computed(() => ({
  ...tablePagination(10),
  current: vdbsPage.value,
  total: vdbs.value.length,
  onChange: (p: number) => {
    vdbsPage.value = p;
  },
}));

const CLONE_STATUS: Record<string, [string, string]> = {
  approved: ['processing', '拉起中'],
  creating: ['processing', '拉起中'],
  deleted: ['default', '已销毁'],
  expired: ['default', '已过期'],
  failed: ['error', '拉起失败'],
  pending: ['warning', '排队中'],
  ready: ['success', '就绪'],
  rejected: ['default', '已取消'],
};
function cloneStatus(s: string) {
  return CLONE_STATUS[s] ?? ['default', s || '-'];
}
function cloneStatusTitle(c: any) {
  const note = String(c.note || '').trim();
  return c.status === 'failed' && note ? note.split('\n').pop() || '' : note;
}
function isFullInstance(c: any) {
  return String(c.note || '').includes('scope=full_instance');
}
function verifyResults() {
  return VERIFY_RESULTS;
}
const VERIFY_RESULTS: Record<string, { message: string; ok: boolean }> = reactive({});
function vdbConn(c: any) {
  if (c.status === 'ready' && c.vdb_dbname) {
    return `${c.vdb_host || '127.0.0.1'}:${c.vdb_port || '-'}/${c.vdb_dbname}`;
  }
  if (c.vdb_instance_id) return `实例 ${c.vdb_instance_id}`;
  return '-';
}
function sizeCell(c: any): { main: string; sub: string; tip: string } | null {
  const measured = Number(c.data_size_bytes || 0);
  const src = Number(c.source_size_bytes || 0);
  const orig = Number(c.source_original_size_bytes || 0);
  const tip = [
    '实测口径：克隆完成后对目标库实测的数据量',
    `源备份产物占用（压缩后）：${c.source_size_human || '-'}`,
    `源库原始体量（未压缩）：${c.source_original_size_human || '-'}`,
    c.data_note ? `实测说明：${c.data_note}` : '',
  ]
    .filter(Boolean)
    .join('\n');
  if (measured > 0)
    return {
      main: c.data_size_human || '-',
      sub: `实测 · 源产物 ${c.source_size_human || '-'}`,
      tip,
    };
  if (Number(c.data_tables || 0) > 0 || Number(c.data_rows || 0) > 0)
    return {
      main: `${c.data_tables || 0} 表 / ${c.data_rows || 0} 行`,
      sub: '实测 · 体积统计未刷新',
      tip,
    };
  if (orig > 0)
    return {
      main: c.source_original_size_human || '-',
      sub: '估算 · 源库原始体量',
      tip,
    };
  if (src > 0) return { main: c.source_size_human || '-', sub: '源备份产物占用', tip };
  return null;
}
function ttlCell(c: any): { color: string; label: string } | null {
  const h = c.ttl_hours;
  if (h === null || h === undefined) return null;
  if (h <= 0) return { color: 'default', label: '已过期' };
  if (h <= 24) return { color: 'warning', label: `剩 ${Math.round(h)}h` };
  return { color: 'blue', label: `剩 ${Math.round(h / 24)}天` };
}

async function loadCapabilities() {
  try {
    const res = await drApi.getCloneCapabilities();
    capabilities.value = asList(res);
  } catch {
    capabilities.value = [];
  }
}

async function loadClones(silent = false) {
  if (!silent) clonesLoading.value = true;
  try {
    clones.value = asList(await drApi.listClones());
  } catch (e) {
    if (!silent) message.error(getErrorMessage(e));
  } finally {
    if (!silent) clonesLoading.value = false;
  }
  if (clonePollTimer) clearTimeout(clonePollTimer);
  if (clones.value.some((c) => c.status === 'creating')) {
    clonePollTimer = setTimeout(() => {
      void loadClones(true);
    }, 3000);
  }
}

async function loadVdbs(silent = false) {
  if (!silent) vdbsLoading.value = true;
  try {
    vdbs.value = asList(await drApi.listVdbs());
  } catch (e) {
    if (!silent) message.error(getErrorMessage(e));
  } finally {
    if (!silent) vdbsLoading.value = false;
  }
}

// ---------------- 克隆弹窗 ----------------
const cloneOpen = ref(false);
const cloneSaving = ref(false);
const cloneForm = reactive({
  databases: '',
  note: '',
  purpose: 'test',
  requested_by: '',
  source_kind: 'record',
  source_record_id: undefined as number | undefined,
  source_search: '',
  source_task_id: undefined as number | undefined,
  target_env: 'clone',
  target_host: '',
  target_password: '',
});
const cloneRecords = ref<any[]>([]);
const cloneTasks = ref<any[]>([]);
const hostList = ref<any[]>([]);
const preflightResult = ref<any>(null);
const preflightLoading = ref(false);
let preflightToken = '';
let preflightRid = 0;

const cloneableRecords = computed(() =>
  cloneRecords.value
    .filter(
      (r) =>
        r.status === 'success' &&
        capabilities.value.some((c) => c.db_type === r.db_type && c.clone),
    )
    .map((r) => ({
      label: `${r.biz_label || '-'} @ ${r.host_ip || '-'} · ${
        r.db_type_display || r.db_type || '-'
      } · ${formatDateTime(r.started_at)}`,
      value: r.id,
    })),
);
const cloneTaskOptions = computed(() => {
  const skip = ['container', 'file', 'k8s', 'netdev', 'object_storage', 'synology', 'vm'];
  return cloneTasks.value
    .filter((t) => !skip.includes(t.db_type))
    .map((t) => ({
      label: `${t.id} · ${t.name || ''} [${t.db_type || ''} @ ${t.host || ''}:${t.port || '-'}]`,
      value: t.id,
    }));
});
const hostOptions = computed(() =>
  hostList.value
    .filter((h) => h.hostname)
    .map((h) => ({ label: `${h.name || h.hostname}（纳管主机）`, value: h.hostname })),
);
const modeHint = computed(() => {
  if (cloneForm.source_kind === 'task') return '';
  const rec = cloneRecords.value.find(
    (r) => Number(r.id) === Number(cloneForm.source_record_id),
  );
  if (!rec) return '请选择可用的源备份记录。';
  const M: Record<string, string> = {
    dameng: '达梦：将在源实例上创建独立 schema（clone_N）完成克隆。',
    kingbase: '金仓：将导入为独立克隆库 clone_N。',
    mariadb: 'MariaDB：将流式导入为独立克隆库 clone_N。',
    mysql: 'MySQL：将流式导入为独立克隆库 clone_N。',
    oracle: 'Oracle：将从备份产物导入为新 schema（clone_N，与源同实例）。',
    postgresql: 'PostgreSQL：将导入为独立克隆库 clone_N。',
  };
  const cap = capabilities.value.find((c) => c.db_type === rec.db_type);
  return M[rec.db_type] || cap?.message || '请选择可用的源备份记录。';
});
const taskHint = computed(() => {
  const t = cloneTasks.value.find(
    (x) => String(x.id) === String(cloneForm.source_task_id),
  );
  if (!t)
    return '直连克隆：不要求先有备份，平台先抓一份当前数据快照，再拉起克隆库；过程逐步写入「日志」。';
  return `源库：${t.name || ''}（${t.db_type || ''} @ ${t.host || ''}:${t.port || '-'}）——直连克隆会先抓当前数据快照，再拉起克隆库。`;
});

async function openCloneModal(prefillId?: number) {
  cloneForm.source_kind = 'record';
  cloneForm.source_record_id = prefillId;
  cloneForm.source_task_id = undefined;
  cloneForm.target_env = 'clone';
  cloneForm.purpose = 'test';
  cloneForm.target_host = '';
  cloneForm.target_password = '';
  cloneForm.databases = '';
  cloneForm.requested_by = '';
  cloneForm.note = '';
  preflightResult.value = null;
  preflightToken = '';
  preflightRid = 0;
  cloneOpen.value = true;
  try {
    const [recs, hs, ts] = await Promise.all([
      drApi.listRecords(),
      drApi.listHosts(),
      drApi.listTasks(),
    ]);
    cloneRecords.value = asList(recs);
    hostList.value = asList(hs);
    cloneTasks.value = asList(ts);
  } catch {
    // 单个数据源失败不阻断弹窗
  }
  if (prefillId) {
    const hit = cloneableRecords.value.find((r) => Number(r.value) === Number(prefillId));
    if (!hit) message.warning(`备份记录 ${prefillId} 不存在或不可克隆`);
  }
}

async function preflightClone() {
  if (cloneForm.source_kind === 'task') {
    message.info('直连克隆：当前还没有产物，平台会在提交后先抓即时快照，再按目标通道做校验（过程见「日志」）。');
    return;
  }
  const rid = Number(cloneForm.source_record_id);
  if (!rid) return message.warning('请先选择源备份记录');
  preflightLoading.value = true;
  preflightResult.value = null;
  try {
    const r = await drApi.preflightClone({
      note: cloneForm.note,
      source_record_id: rid,
      target_host: cloneForm.target_host.trim() || '127.0.0.1',
      target_password: cloneForm.target_password,
    });
    preflightResult.value = r || {};
    preflightToken = r?.preflight_token || '';
    preflightRid = rid;
  } catch (e) {
    message.error(getErrorMessage(e, '预检失败'));
  } finally {
    preflightLoading.value = false;
  }
}

async function saveClone() {
  const payload: Record<string, any> = {
    note: cloneForm.note,
    purpose: cloneForm.purpose,
    requested_by: cloneForm.requested_by.trim(),
    target_env: cloneForm.target_env.trim(),
    target_host: cloneForm.target_host.trim(),
    target_password: cloneForm.target_password,
  };
  if (cloneForm.source_kind === 'task') {
    const tid = Number(cloneForm.source_task_id);
    if (!tid) return message.warning('请选择源数据库任务');
    payload.task_id = tid;
  } else {
    const rid = Number(cloneForm.source_record_id);
    if (!rid) return message.warning('请选择源备份记录');
    payload.source_record_id = rid;
  }
  const dbs = cloneForm.databases
    .split(/[,，\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (dbs.length > 0) payload.databases = dbs;
  if (!payload.target_env) return message.warning('请填写目标环境');
  if (!payload.target_host)
    return message.warning('请填写目标主机（克隆库拉起位置）；本机请填 127.0.0.1，并确保本机有对应实例');
  const hitHost = hostList.value.find((h) => (h.hostname || '') === payload.target_host);
  if (hitHost) {
    payload.target_host_id = hitHost.id;
    payload.target_password = '';
  }
  if (
    preflightToken &&
    (!payload.source_record_id ||
      Number(preflightRid) === Number(payload.source_record_id))
  ) {
    payload.preflight_token = preflightToken;
  }
  cloneSaving.value = true;
  try {
    const res: any = await drApi.createClone(payload);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('克隆已提交，正在后台拉起；点列表「日志」可看逐步执行过程');
    cloneOpen.value = false;
    await loadClones();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    cloneSaving.value = false;
  }
}

// ---------------- 日志 / 诊断 / 校验 / 接管 / 详情 ----------------
const logOpen = ref(false);
const logData = ref<any>(null);
const logLines = ref<string[]>([]);
async function openCloneLog(id: number) {
  logOpen.value = true;
  logLines.value = [];
  logData.value = null;
  try {
    const d = await drApi.getCloneLog(id);
    logData.value = d || {};
    logLines.value = Array.isArray(d?.lines) ? d.lines : [];
  } catch (e) {
    message.error(getErrorMessage(e, '读取日志失败'));
  }
}
async function copyLog() {
  const ok = await copyText(logLines.value.join('\n'));
  message[ok ? 'success' : 'warning'](ok ? '已复制' : '复制失败，请手动选择文本');
}

const diagnoseOpen = ref(false);
const diagnose = ref<any>(null);
async function openCloneDiagnose(id: number) {
  diagnoseOpen.value = true;
  diagnose.value = null;
  try {
    diagnose.value = await drApi.getCloneDiagnose(id);
  } catch (e) {
    message.error(getErrorMessage(e, '读取失败诊断'));
  }
}

const verifyLoading = ref<number | null>(null);
async function verifyClone(id: number) {
  verifyLoading.value = id;
  try {
    const res = await drApi.verifyClone(id);
    VERIFY_RESULTS[id] = {
      message: res?.message || (res?.ok ? '连接正常' : '校验失败'),
      ok: !!res?.ok,
    };
    message[res?.ok ? 'success' : 'error'](
      `${res?.ok ? '校验通过：' : '校验失败：'}${res?.message || ''}`,
    );
    await loadClones();
  } catch (e) {
    VERIFY_RESULTS[id] = { message: getErrorMessage(e), ok: false };
    message.error(getErrorMessage(e));
  } finally {
    verifyLoading.value = null;
  }
}

const takeoverOpen = ref(false);
const takeoverData = ref<any>(null);
const takeoverCloneId = ref(0);
async function openTakeover(id: number) {
  takeoverCloneId.value = id;
  takeoverOpen.value = true;
  takeoverData.value = null;
  try {
    takeoverData.value = await drApi.takeoverCheckClone(id);
    await loadClones(true);
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}

const detailOpen = ref(false);
const detail = ref<any>(null);
const detailId = ref(0);
async function openCloneDetail(id: number) {
  detailId.value = id;
  detailOpen.value = true;
  detail.value = null;
  try {
    const res = await drApi.getClone(id);
    detail.value = res?.id ? res : res?.clone || null;
  } catch (e) {
    message.error(getErrorMessage(e, '读取克隆详情失败'));
  }
}
async function measureDetail() {
  if (!detailId.value) return;
  try {
    const res = await drApi.measureClone(detailId.value);
    message.info(res?.message || '已实测');
    await openCloneDetail(detailId.value);
    await loadClones(true);
  } catch (e) {
    message.error(getErrorMessage(e, '实测失败'));
  }
}

async function retryClone(id: number) {
  try {
    const res = await drApi.retryClone(id);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('重新拉起中（列表自动刷新）');
    await loadClones();
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
function destroyClone(id: number) {
  Modal.confirm({
    content: '确认销毁该克隆实例？VDB 将被释放。',
    okText: '销毁',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.destroyClone(id);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('已销毁');
        await loadClones();
      } catch (e) {
        message.error(getErrorMessage(e));
      }
    },
    title: '销毁克隆',
  });
}

// ---------------- 恢复到异机 ----------------
const restoreOpen = ref(false);
const restoreSaving = ref(false);
const restoreCloneId = ref(0);
const restoreMsg = ref<{ text: string; type: 'error' | 'success' } | null>(null);
const restoreForm = reactive({
  confirm_same_db: false,
  overwrite: 'always',
  tables: '',
  target_db: '',
  target_host: '',
  target_host_id: undefined as number | undefined,
  target_host_password: '',
  target_host_user: '',
  target_port: undefined as number | undefined,
});
async function restoreCloneToHost(id: number, defaultTag: string) {
  restoreCloneId.value = id;
  restoreMsg.value = null;
  try {
    hostList.value = asList(await drApi.listHosts());
  } catch {
    // 主机列表加载失败不阻断手填异机
  }
  const defaultDb = `${defaultTag || `clone_${id}`}_restore`.replace(/[^\w-]/g, '_');
  restoreForm.confirm_same_db = false;
  restoreForm.overwrite = 'always';
  restoreForm.tables = '';
  restoreForm.target_db = defaultDb;
  restoreForm.target_host = '';
  restoreForm.target_host_id = undefined;
  restoreForm.target_host_password = '';
  restoreForm.target_host_user = '';
  restoreForm.target_port = undefined;
  restoreOpen.value = true;
}
async function submitRestore() {
  const body: Record<string, any> = {
    confirm_same_db: restoreForm.confirm_same_db,
    overwrite: restoreForm.overwrite,
    tables: restoreForm.tables.trim() || null,
    target_db: restoreForm.target_db.trim(),
    target_host: restoreForm.target_host.trim() || null,
    target_host_id: restoreForm.target_host_id
      ? Number(restoreForm.target_host_id)
      : null,
    target_host_password: restoreForm.target_host_password || null,
    target_host_user: restoreForm.target_host_user.trim() || null,
    target_port: restoreForm.target_port ? Number(restoreForm.target_port) : null,
  };
  if (!body.target_host_id && !body.target_host) {
    restoreMsg.value = { text: '请选择纳管主机，或填写异机地址', type: 'error' };
    return;
  }
  if (!body.target_db && !body.confirm_same_db) {
    restoreMsg.value = {
      text: '请填写目标库；若确要原位覆盖源库请勾选下方确认',
      type: 'error',
    };
    return;
  }
  restoreSaving.value = true;
  try {
    const r = await drApi.restoreCloneToHost(restoreCloneId.value, body);
    restoreMsg.value = { text: r?.message || '已提交', type: 'success' };
    message.success(r?.message || '已提交恢复');
  } catch (e) {
    restoreMsg.value = { text: getErrorMessage(e), type: 'error' };
  } finally {
    restoreSaving.value = false;
  }
}
function goRestoreWizard(sourceRecordId: number) {
  void router.push({ path: '/restore/db', query: { record_id: sourceRecordId } });
}

// ---------------- 验证码闸 ----------------
const verifyOpen = ref(false);
const verifyInput = ref('');
const verifyDisplay = ref('');
let verifyResolve: ((v: string | null) => void) | null = null;
function promptOpVerifyCode(display: string): Promise<string | null> {
  verifyDisplay.value = display;
  verifyInput.value = '';
  verifyOpen.value = true;
  return new Promise((resolve) => {
    verifyResolve = resolve;
  });
}
function finishVerify(val: string | null) {
  verifyOpen.value = false;
  const r = verifyResolve;
  verifyResolve = null;
  r?.(val);
}
async function verifyGate<T>(action: (code: null | string) => Promise<T>): Promise<T> {
  try {
    return await action(null);
  } catch (e: any) {
    if (!e?.response?.data?.verify_code_required) throw e;
  }
  const vc = await drApi.getVerifyCode();
  const code = await promptOpVerifyCode(vc?.code || '');
  if (!code) throw new Error('已取消操作（未输入验证码）');
  return action(code);
}

// ---------------- 克隆快照 ----------------
const snapOpen = ref(false);
const snapCloneId = ref(0);
const snapName = ref('');
const snapKind = ref('auto');
const snapshots = ref<any[]>([]);
const snapLoading = ref(false);
async function loadSnapshots(id: number) {
  snapLoading.value = true;
  try {
    snapshots.value = asList(await drApi.listCloneSnapshots(id));
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    snapLoading.value = false;
  }
}
async function openSnapModal(id: number) {
  snapCloneId.value = id;
  snapName.value = '';
  snapKind.value = 'auto';
  snapOpen.value = true;
  await loadSnapshots(id);
}
async function createSnapshot() {
  if (!snapCloneId.value) return;
  try {
    const r = await drApi.createCloneSnapshot(snapCloneId.value, {
      kind: snapKind.value,
      name: snapName.value.trim(),
    });
    const s = r?.snapshot || {};
    message.success(`快照已创建（${s.snap_kind === 'native' ? '标准备份产物' : '数据级快照'}）`);
    snapName.value = '';
    await loadSnapshots(snapCloneId.value);
  } catch (e) {
    message.error(getErrorMessage(e), 5);
  }
}
function purgeCloneSnapFiles() {
  if (!snapCloneId.value) return;
  Modal.confirm({
    content: '将物理删除该克隆下已删除/已过期快照遗留的产物文件（元数据保留）。确认？',
    okText: '清理',
    okType: 'danger',
    onOk: async () => {
      try {
        const r = await drApi.purgeCloneSnapshots(snapCloneId.value);
        message.success(`已清理 ${r?.count || 0} 个产物文件`);
        await loadSnapshots(snapCloneId.value);
      } catch (e) {
        message.error(getErrorMessage(e));
      }
    },
    title: '清理快照产物',
  });
}
async function rollbackCloneSnap(cloneId: number, snapId: number) {
  Modal.confirm({
    content: `确认把该 VDB 数据恢复到快照 ${snapId}？快照之后的变更将被清除（可先创建当前状态的新快照）。`,
    okText: '恢复',
    okType: 'danger',
    onOk: async () => {
      try {
        const r: any = await verifyGate((code) =>
          drApi.rollbackCloneSnapshot(cloneId, snapId, code ? { verify_code: code } : {}),
        );
        message.success(`已恢复到快照：${r?.message || '完成'}`);
      } catch (e: any) {
        message.error(getErrorMessage(e));
      }
      await loadSnapshots(cloneId);
    },
    title: '恢复 VDB 快照',
  });
}
async function recloneCloneSnap(cloneId: number, snapId: number) {
  try {
    await drApi.recloneCloneSnapshot(cloneId, snapId);
    message.success('已从快照发起新克隆（列表自动刷新）');
    await loadClones();
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
function deleteCloneSnap(cloneId: number, snapId: number) {
  Modal.confirm({
    content: `确认删除快照 ${snapId}？该快照点将不可再用于恢复（产物文件保留审计）。`,
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        await drApi.deleteCloneSnapshot(cloneId, snapId);
        message.success('已删除');
      } catch (e) {
        message.error(getErrorMessage(e));
      }
      await loadSnapshots(cloneId);
    },
    title: '删除快照',
  });
}

// ---------------- VDB 列表与快照 ----------------
const vdbSnapOpen = ref(false);
const vdbSnapId = ref(0);
const vdbSnapLabel = ref('');
const vdbSnapName = ref('');
const vdbSnapKind = ref('auto');
const vdbSnapshotList = ref<any[]>([]);
const vdbSnapLoading = ref(false);

async function loadVdbSnapshots() {
  if (!vdbSnapId.value) return;
  vdbSnapLoading.value = true;
  try {
    vdbSnapshotList.value = asList(await drApi.listVdbSnapshots(vdbSnapId.value));
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    vdbSnapLoading.value = false;
  }
}
function openVdbSnapshots(id: number, name: string) {
  vdbSnapId.value = id;
  vdbSnapLabel.value = name || `快照 ${id}`;
  vdbSnapName.value = '';
  vdbSnapKind.value = 'auto';
  vdbSnapOpen.value = true;
  void loadVdbSnapshots();
}
async function createVdbSnapshot() {
  if (!vdbSnapId.value) return;
  try {
    const r = await drApi.createVdbSnapshot(vdbSnapId.value, {
      kind: vdbSnapKind.value,
      name: vdbSnapName.value.trim(),
    });
    const s = r?.snapshot || {};
    message.success(`快照已创建：${s.snap_kind === 'native' ? '标准备份产物' : '数据级快照'}`);
    vdbSnapName.value = '';
    await loadVdbSnapshots();
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
function rollbackVdbSnap(vdbId: number, snapId: number) {
  Modal.confirm({
    content: `确认把该 VDB 回滚到快照 ${snapId}？快照之后的变更将被清除（建议先为当前状态建快照）。`,
    okText: '恢复',
    okType: 'danger',
    onOk: async () => {
      try {
        const r: any = await verifyGate((code) =>
          drApi.rollbackVdbSnapshot(vdbId, snapId, code ? { verify_code: code } : {}),
        );
        message.success(`已回滚：${r?.message || '完成'}`);
        await loadVdbSnapshots();
      } catch (e: any) {
        message.error(getErrorMessage(e));
      }
    },
    title: '恢复 VDB 快照',
  });
}
function purgeVdbSnap(vdbId: number, snapId: number) {
  Modal.confirm({
    content: '将物理删除该快照的产物文件（元数据与审计记录保留）。确认？',
    okText: '清理',
    okType: 'danger',
    onOk: async () => {
      try {
        const r: any = await drApi.purgeVdbSnapshot(vdbId, snapId);
        message[r?.ok ? 'success' : 'warning'](r?.ok ? '产物已清理' : '清理未完成');
        await loadVdbSnapshots();
      } catch (e) {
        message.error(getErrorMessage(e));
      }
    },
    title: '清理快照产物',
  });
}
function dropVdb(id: number) {
  Modal.confirm({
    content: '将立即删除该测试库实例（不可恢复），确认？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const r: any = await drApi.deleteVdb(id);
        message[r?.ok === false ? 'warning' : 'success'](r?.message || '已删除');
        await loadVdbs();
      } catch (e) {
        message.error(getErrorMessage(e));
      }
    },
    title: '确认销毁测试库',
  });
}
function vdbStatus(s: string) {
  if (s === 'ready') return ['success', '运行中'];
  if (s === 'creating') return ['processing', '创建中'];
  if (s === 'error') return ['error', '异常'];
  return ['default', s || '-'];
}
function vdbExpires(v: any): string {
  if (!v.expires_at) return '-';
  const h = Math.max(0, Math.floor((new Date(v.expires_at).getTime() - Date.now()) / 3_600_000));
  if (h <= 0) return '已过期';
  return h < 24 ? `${h}h 后过期` : `${h}h 后过期`;
}
function vdbExpiresColor(v: any): string {
  if (!v.expires_at) return 'default';
  const h = Math.floor((new Date(v.expires_at).getTime() - Date.now()) / 3_600_000);
  if (h <= 0) return 'error';
  return h < 24 ? 'warning' : 'default';
}

const anyModalOpen = computed(
  () =>
    cloneOpen.value ||
    logOpen.value ||
    diagnoseOpen.value ||
    takeoverOpen.value ||
    detailOpen.value ||
    restoreOpen.value ||
    snapOpen.value ||
    vdbSnapOpen.value ||
    verifyOpen.value,
);
useAutoRefresh(
  async () => {
    if (!autoRefresh.value || anyModalOpen.value) return;
    await Promise.all([loadClones(true), loadVdbs(true)]);
  },
  30_000,
);

async function createVdbSnapshotFromButton() {
  await createVdbSnapshot();
}

onMounted(async () => {
  void loadMeta();
  await Promise.all([loadCapabilities(), loadClones(), loadVdbs()]);
});
onUnmounted(() => {
  if (clonePollTimer) clearTimeout(clonePollTimer);
});
</script>

<template>
  <PageContainer
    subtitle="选择备份记录 → 免审批拉起隔离克隆库（VDB）→ 校验使用 → 恢复到目标主机（含异机） / 快照 / 到期自动销毁"
    title="克隆服务"
  >
    <template #extra>
      <label class="flex items-center gap-1 text-sm">
        <Checkbox v-model:checked="autoRefresh" /> 30 秒自动刷新
      </label>
      <Button type="primary" @click="openCloneModal()">立即克隆</Button>
      <Button @click="loadClones()">刷新</Button>
    </template>

    <Table
      :columns="cloneColumns"
      :data-source="clones"
      :loading="clonesLoading"
      :pagination="clonesPagination"
      :scroll="clones.length ? { x: 1800 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-muted-foreground">暂无克隆请求</div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">
          {{ (clonesPage - 1) * 15 + index + 1 }}
        </template>
        <template v-else-if="column.key === 'source'">
          <template v-if="record.source_record_id">
            <template v-if="record.task_name">
              {{ record.task_name }}
              <span class="text-muted-foreground">(记录 {{ record.source_record_id }})</span>
            </template>
            <template v-else>{{ record.source_record_id }}</template>
          </template>
          <template v-else-if="record.source_task_id">
            {{ record.source_task_name || `任务 ${record.source_task_id}` }}
            <Tag>直连</Tag>
          </template>
          <template v-else>-</template>
        </template>
        <template v-else-if="column.key === 'db_type'">
          <Tag v-if="record.source_db_type" color="blue">{{ record.source_db_type }}</Tag>
          <template v-else>-</template>
        </template>
        <template v-else-if="column.key === 'target_env'">
          {{ record.target_env || '' }}
          <Tag v-if="record.purpose === 'emergency'" color="error">应急</Tag>
        </template>
        <template v-else-if="column.key === 'target_host'">
          {{ record.target_host || '127.0.0.1' }}
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="cloneStatus(record.status)[0]" :title="cloneStatusTitle(record)">
            {{ cloneStatus(record.status)[1] }}
          </Tag>
          <div
            v-if="verifyResults()[record.id]"
            class="text-xs"
            :class="verifyResults()[record.id]?.ok ? 'text-green-600' : 'text-red-600'"
          >
            {{ verifyResults()[record.id]?.ok ? '✓ ' : '✗ ' }}{{ verifyResults()[record.id]?.message }}
          </div>
        </template>
        <template v-else-if="column.key === 'created_at'">
          {{ formatDateTime(record.created_at) }}
        </template>
        <template v-else-if="column.key === 'updated_at'">
          <template v-if="['ready', 'failed', 'expired', 'deleted'].includes(record.status)">
            {{ formatDateTime(record.updated_at) }}
          </template>
          <span v-else class="text-muted-foreground">进行中</span>
        </template>
        <template v-else-if="column.key === 'expires_at'">
          {{ record.expires_at || '-' }}
          <Tag v-if="ttlCell(record)" :color="ttlCell(record)?.color">
            {{ ttlCell(record)?.label }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'vdb'">
          <code v-if="vdbConn(record) !== '-'" class="text-xs">{{ vdbConn(record) }}</code>
          <span v-else>-</span>
          <Tag v-if="isFullInstance(record)" color="blue">整实例</Tag>
        </template>
        <template v-else-if="column.key === 'size'">
          <template v-if="sizeCell(record)">
            <div class="font-semibold">{{ sizeCell(record)?.main }}</div>
            <div class="text-xs text-muted-foreground">{{ sizeCell(record)?.sub }}</div>
          </template>
          <span v-else class="text-muted-foreground">-</span>
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4" wrap>
            <Button size="small" @click="openCloneLog(record.id)">日志</Button>
            <template v-if="record.status === 'failed'">
              <Button danger size="small" @click="openCloneDiagnose(record.id)">失败诊断</Button>
              <Button size="small" @click="retryClone(record.id)">重试拉起</Button>
            </template>
            <template v-if="record.status === 'ready'">
              <Button size="small" :loading="verifyLoading === record.id" @click="verifyClone(record.id)">
                校验
              </Button>
              <Button
                v-if="SNAP_SUPPORT.includes(record.source_db_type)"
                size="small"
                @click="openSnapModal(record.id)"
              >
                快照
              </Button>
              <template v-if="record.source_record_id">
                <Button
                  size="small"
                  @click="restoreCloneToHost(record.id, record.target_env || `clone_${record.id}`)"
                >
                  恢复到异机
                </Button>
                <Button size="small" @click="goRestoreWizard(record.source_record_id)">
                  恢复向导
                </Button>
              </template>
              <Button size="small" @click="openCloneDetail(record.id)">详情</Button>
              <Button size="small" @click="openTakeover(record.id)">接管检查</Button>
            </template>
            <Button
              v-if="['ready', 'creating', 'failed', 'expired'].includes(record.status)"
              danger
              size="small"
              @click="destroyClone(record.id)"
            >
              销毁
            </Button>
          </Space>
        </template>
      </template>
    </Table>

    <div class="mt-6 mb-2 flex items-center justify-between">
      <div>
        <span class="text-base font-semibold">已拉起的克隆库（VDB）</span>
        <span class="ml-2 text-sm text-muted-foreground">
          隔离副本，可直接连接使用；支持快照与一键回滚，到期自动销毁
        </span>
      </div>
      <Button @click="loadVdbs()">刷新</Button>
    </div>
    <Table
      :columns="vdbColumns"
      :data-source="vdbs"
      :loading="vdbsLoading"
      :pagination="vdbsPagination"
      :scroll="vdbs.length ? { x: 1200 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-muted-foreground">
          暂无 VDB，请到【备份记录】页克隆
        </div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">
          {{ (vdbsPage - 1) * 10 + index + 1 }}
        </template>
        <template v-else-if="column.key === 'name'">
          <code>{{ record.name }}</code>
        </template>
        <template v-else-if="column.key === 'db_type'">
          {{ typeLabel(record.db_type) }}
        </template>
        <template v-else-if="column.key === 'source_record_id'">
          {{ record.source_record_id ? `备份记录 ${record.source_record_id}` : '-' }}
        </template>
        <template v-else-if="column.key === 'conn'">
          <code class="text-xs">
            {{ record.username || 'root' }}@{{ record.host || '127.0.0.1' }}:{{
              record.port || 3306
            }}/{{ record.database_name || '' }}
          </code>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="vdbStatus(record.status)[0]">{{ vdbStatus(record.status)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'created_at'">
          {{ formatDateTime(record.created_at) }}
        </template>
        <template v-else-if="column.key === 'expires_at'">
          {{ record.expires_at || '-' }}
          <Tag :color="vdbExpiresColor(record)">{{ vdbExpires(record) }}</Tag>
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4">
            <Button size="small" @click="openVdbSnapshots(record.id, record.name || '')">
              快照
            </Button>
            <Button danger size="small" @click="dropVdb(record.id)">删除</Button>
          </Space>
        </template>
      </template>
    </Table>

    <Alert class="mt-3" show-icon type="info">
      <template #message>克隆服务</template>
      <template #description>
        选择备份记录 → 按目标主机拉起隔离克隆库（真实导入，支持本机与其他机器） → 就绪后可校验连接并直接使用 →
        每行提供「恢复到异机」：把该克隆对应的备份数据正式恢复到纳管主机或手填异机（可选目标库/覆盖策略/部分表），
        恢复在既有恢复通道执行，结果见「恢复记录」并进站内通知 → 也可对 VDB 创建快照、一键回滚到快照时间点 → 到期自动销毁。
      </template>
    </Alert>

    <!-- 立即克隆 -->
    <Modal
      v-model:open="cloneOpen"
      :confirm-loading="cloneSaving"
      :width="880"
      ok-text="立即克隆"
      title="立即克隆"
      @ok="saveClone"
    >
      <div class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">克隆来源 *</div>
        <Space>
          <label class="flex items-center gap-1">
            <input v-model="cloneForm.source_kind" type="radio" value="record" />
            备份记录（历史备份产物）
          </label>
          <label class="flex items-center gap-1">
            <input v-model="cloneForm.source_kind" type="radio" value="task" />
            数据库任务（直连克隆当前数据）
          </label>
        </Space>
      </div>
      <div v-if="cloneForm.source_kind === 'record'" class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">源备份记录 *</div>
        <Select
          v-model:value="cloneForm.source_record_id"
          :options="cloneableRecords"
          class="w-full"
          option-filter-prop="label"
          placeholder="输入关键字搜索：任务名 / 实例 / ID / 类型"
          show-search
        />
        <div class="mt-1 text-xs text-muted-foreground">{{ modeHint }}</div>
      </div>
      <div v-else class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">源数据库任务 *</div>
        <Select
          v-model:value="cloneForm.source_task_id"
          :options="cloneTaskOptions"
          class="w-full"
          placeholder="— 请选择数据库任务 —"
        />
        <div class="mt-1 text-xs text-muted-foreground">{{ taskHint }}</div>
      </div>
      <div class="mb-3 grid grid-cols-3 gap-3">
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">目标环境 *</div>
          <Input v-model:value="cloneForm.target_env" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">用途</div>
          <Select
            v-model:value="cloneForm.purpose"
            :options="[
              { label: '测试环境', value: 'test' },
              { label: '开发环境', value: 'dev' },
              { label: '预发布', value: 'staging' },
              { label: '应急接管', value: 'emergency' },
            ]"
            class="w-full"
          />
        </div>
      </div>
      <div class="mb-2 text-xs text-muted-foreground">
        选「应急接管」时，就绪后可做接管就绪检查（直连 / 表数量 / 行数抽样）。
      </div>
      <div class="rounded border p-3">
        <div class="mb-2 font-semibold">高级选项</div>
        <div class="mb-3">
          <div class="mb-1 text-sm text-muted-foreground">目标主机</div>
          <AutoComplete
            v-model:value="cloneForm.target_host"
            :options="hostOptions"
            class="w-full"
            placeholder="必填：纳管主机 IP / 其他机器 IP；本机填 127.0.0.1"
          />
          <div class="mt-1 text-xs text-muted-foreground">
            克隆库拉起位置。<b>必填</b>：本机没有对应数据库实例时填 127.0.0.1 必然失败（这是最常见的克隆失败原因）。
            想克隆到其他机器就填那台机器 IP，并确保已纳管 SSH（零安装）；Oracle 用服务器自带的 impdp，平台侧无需客户端。
          </div>
        </div>
        <div class="mb-3 grid grid-cols-2 gap-3">
          <div>
            <div class="mb-1 text-sm text-muted-foreground">目标实例密码（选中纳管主机时无需填写）</div>
            <InputPassword
              v-model:value="cloneForm.target_password"
              placeholder="可空：沿用源任务密码"
            />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">
              要克隆的库（整实例备份用，留空=全部库）
            </div>
            <Input v-model:value="cloneForm.databases" placeholder="如 aidbm_t, aidbm_flash（逗号分隔）" />
            <div class="text-xs text-muted-foreground">
              整实例备份按库逐个恢复为 clone_N__原库名；库多时建议只填需要的库。
            </div>
          </div>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div>
            <div class="mb-1 text-sm text-muted-foreground">申请人</div>
            <Input v-model:value="cloneForm.requested_by" placeholder="留空 = 当前登录用户" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">备注</div>
            <Input v-model:value="cloneForm.note" placeholder="可填写用途说明" />
          </div>
        </div>
      </div>
      <div class="mt-3 rounded border p-2 text-sm">
        <div v-if="!preflightResult" class="text-muted-foreground">
          提交前可先做只读预检：源产物 / 目标端口 / 磁盘余量 / 凭据 / 安全隔离态（不创建申请、不拉起 VDB）。
        </div>
        <template v-else>
          <div class="mb-1">
            <b>预检结论：</b>
            <Tag :color="preflightResult.ok ? 'success' : 'error'">
              {{ preflightResult.ok ? '通过，可提交克隆' : '未通过，请先处理下列失败项' }}
            </Tag>
          </div>
          <ul class="mb-0 list-none p-0 text-xs">
            <li v-for="(c, ci) in preflightResult.checks || []" :key="ci" class="mb-1">
              <Tag :color="c.level === 'pass' ? 'success' : c.level === 'warn' ? 'warning' : 'error'">
                {{ c.level }}
              </Tag>
              <b>{{ c.item }}</b>：{{ c.message }}
            </li>
          </ul>
          <Alert
            v-if="(preflightResult.warnings || []).length"
            class="mt-2"
            :message="`提示：${(preflightResult.warnings || []).join('；')}`"
            type="warning"
          />
          <div v-if="preflightResult.estimate" class="mt-2 grid grid-cols-2 gap-1 text-xs">
            <div>源备份产物占用：<b>{{ preflightResult.estimate.source_artifact_human || '-' }}</b></div>
            <div>源库原始体量（未压缩）：<b>{{ preflightResult.estimate.source_original_human || '-' }}</b></div>
            <div>克隆件逻辑数据量（估算）：<b>{{ preflightResult.estimate.estimated_data_human || '-' }}</b></div>
            <div>目标端预计占用：<b>{{ preflightResult.estimate.estimated_disk_human || '-' }}</b></div>
            <div v-if="preflightResult.estimate.target_free_human">
              目标端可用空间：<b>{{ preflightResult.estimate.target_free_human }}</b>
            </div>
          </div>
        </template>
      </div>
      <div class="mt-2">
        <Button :loading="preflightLoading" @click="preflightClone">克隆预检</Button>
      </div>
    </Modal>

    <!-- 日志 -->
    <Modal v-model:open="logOpen" :footer="null" :width="900" title="克隆执行日志">
      <template #title>
        克隆执行日志
        <span v-if="logData" class="ml-2 text-xs text-muted-foreground">
          请求 · {{ logData.status || '-' }} · 目标 {{ logData.target_host || '-' }} · 来源
          {{ logData.source === 'file' ? '执行日志文件' : '请求备注（无日志文件）' }}
        </span>
      </template>
      <div class="mb-2 flex flex-wrap items-center gap-2">
        <span v-if="logData?.log_path" class="text-xs text-muted-foreground">
          日志文件：{{ logData.log_path }}
        </span>
      </div>
      <pre
        class="max-h-[60vh] min-h-32 overflow-auto rounded bg-slate-900 p-3 text-xs break-all whitespace-pre-wrap text-slate-200"
      >{{ logLines.length ? logLines.join('\n') : '（暂无日志：该请求可能在日志功能上线前创建，可看「失败诊断」）' }}</pre>
      <div class="mt-2">
        <Button @click="copyLog">复制</Button>
      </div>
    </Modal>

    <!-- 失败诊断 -->
    <Modal v-model:open="diagnoseOpen" :footer="null" :width="880" title="克隆失败诊断">
      <template v-if="diagnose">
        <div class="mb-2">
          <b>失败原因</b>
          <div class="whitespace-pre-wrap text-red-600">{{ diagnose.reason || '-' }}</div>
        </div>
        <div class="mb-2 text-xs text-muted-foreground">
          源记录 {{ diagnose.source_record_id || '-' }} · 库型 {{ diagnose.source_db_type || '-' }} ·
          目标 {{ diagnose.target_host || '' }} {{ diagnose.target_env || '' }}
        </div>
        <div class="mb-2">
          <b>处置建议</b>
          <div v-for="(h, hi) in diagnose.hints || []" :key="hi" class="mb-1 text-sm">
            💡 {{ h }}
          </div>
        </div>
        <div class="mb-1 font-semibold">平台日志（最近 60 条）</div>
        <div class="max-h-72 overflow-auto rounded border bg-muted/40 p-2 text-xs">
          <div
            v-for="(l, li) in diagnose.logs || []"
            :key="li"
            class="whitespace-pre-wrap"
            :class="l.level === 'ERROR' ? 'text-red-600' : l.level === 'WARNING' ? 'text-amber-600' : 'text-muted-foreground'"
          >
            {{ String(l.ts || '').replace('T', ' ').slice(5, 19) }} [{{ l.source || '-' }}] {{ l.message || '' }}
          </div>
          <div v-if="!(diagnose.logs || []).length" class="text-muted-foreground">
            暂无该请求的平台日志（可能失败在审批前）
          </div>
        </div>
      </template>
    </Modal>

    <!-- 接管检查 -->
    <Modal v-model:open="takeoverOpen" :footer="null" :width="640" :title="`应急接管检查（克隆 ${takeoverCloneId}）`">
      <template v-if="takeoverData">
        <Alert
          :message="takeoverData.summary || (takeoverData.ok ? '具备接管条件' : '尚未具备接管条件')"
          :type="takeoverData.ok ? 'success' : 'warning'"
          class="mb-3"
          show-icon
        />
        <div v-for="(c, ci) in takeoverData.checks || []" :key="ci" class="mb-1 flex items-start gap-2 text-sm">
          <span :class="c.pass ? 'text-green-600' : 'text-red-600'">{{ c.pass ? '✓' : '✗' }}</span>
          <span>{{ c.message || '' }}</span>
        </div>
        <div class="mt-2 text-xs text-muted-foreground">
          通过 = 克隆库可承载业务「读」流量；写流量切换需应用侧改连接串/域名。
        </div>
      </template>
    </Modal>

    <!-- 详情 -->
    <Modal v-model:open="detailOpen" :width="820" title="克隆件详情">
      <template v-if="detail">
        <table class="w-full text-sm">
          <tbody>
            <tr>
              <td class="w-48 py-1 text-muted-foreground">克隆编号</td>
              <td>{{ detail.id }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">状态</td>
              <td>{{ detail.status }}{{ detail.vdb_status ? `（实例 ${detail.vdb_status}）` : '' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">源备份记录</td>
              <td>
                {{ detail.task_name || '-' }}
                {{ detail.source_record_id ? `（记录 ${detail.source_record_id}）` : '' }}
              </td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">源库类型</td>
              <td>{{ detail.source_db_type || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">目标环境 / 用途</td>
              <td>{{ detail.target_env || '-' }}{{ detail.purpose ? ` / ${detail.purpose}` : '' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">目标主机</td>
              <td>{{ detail.target_host || '127.0.0.1' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">VDB 连接</td>
              <td>{{ detail.vdb_host || '127.0.0.1' }}:{{ detail.vdb_port || '-' }}/{{ detail.vdb_dbname || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">数据量（实测）</td>
              <td>
                {{ detail.data_size_human || '-' }}
                <template v-if="Number(detail.data_tables || 0) > 0">
                  （{{ detail.data_tables || 0 }} 表 / {{ detail.data_rows || 0 }} 行）
                </template>
              </td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">数据量实测时间</td>
              <td>{{ detail.data_measured_at || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">源备份产物占用</td>
              <td>{{ detail.source_size_human || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">源库原始体量（未压缩）</td>
              <td>{{ detail.source_original_size_human || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">有效期至</td>
              <td>{{ detail.expires_at || '不自动回收' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">申请人 / 审批人</td>
              <td>{{ detail.requested_by || '-' }} / {{ detail.approved_by || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">创建时间</td>
              <td>{{ detail.created_at || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">完成时间</td>
              <td>{{ detail.updated_at || '-' }}</td>
            </tr>
            <tr>
              <td class="py-1 text-muted-foreground">失败原因 / 备注</td>
              <td class="whitespace-pre-wrap">{{ detail.note || '-' }}</td>
            </tr>
          </tbody>
        </table>
        <Alert v-if="detail.data_note" class="mt-2" :message="detail.data_note" type="info" />
      </template>
      <template #footer>
        <Button :loading="false" @click="measureDetail">重新实测数据量</Button>
        <Button @click="detailOpen = false">关闭</Button>
      </template>
    </Modal>

    <!-- 恢复到异机 -->
    <Modal
      v-model:open="restoreOpen"
      :confirm-loading="restoreSaving"
      :width="760"
      ok-text="开始恢复"
      title="恢复到目标主机"
      @ok="submitRestore"
    >
      <Alert
        class="mb-3"
        message="克隆是隔离副本（用于验证/查询）；本操作把它对应的备份数据正式恢复到目标库，可落到其它主机。恢复在后台执行，结果见「恢复记录」。"
        show-icon
        type="info"
      />
      <div class="grid grid-cols-4 gap-2">
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">纳管主机</div>
          <Select
            v-model:value="restoreForm.target_host_id"
            :options="[
              { label: '— 手工填写异机（下方）—', value: undefined },
              ...hostList.map((h) => ({
                label: h.host_key || `${h.username || ''}@${h.hostname || h.host || ''}`,
                value: h.id,
              })),
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">异机地址</div>
          <Input v-model:value="restoreForm.target_host" placeholder="192.168.220.171" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">端口</div>
          <InputNumber v-model:value="restoreForm.target_port" class="w-full" placeholder="默认" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">目标库 *</div>
          <Input v-model:value="restoreForm.target_db" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">主机用户名</div>
          <Input v-model:value="restoreForm.target_host_user" placeholder="root" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">主机密码</div>
          <InputPassword v-model:value="restoreForm.target_host_password" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">覆盖策略</div>
          <Select
            v-model:value="restoreForm.overwrite"
            :options="[
              { label: '覆盖（always）', value: 'always' },
              { label: '较新才覆盖（if_newer）', value: 'if_newer' },
              { label: '已存在则跳过（never）', value: 'never' },
            ]"
            class="w-full"
          />
        </div>
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">仅部分表（可选，逗号分隔）</div>
          <Input v-model:value="restoreForm.tables" placeholder="t1,t2" />
        </div>
      </div>
      <Checkbox v-model:checked="restoreForm.confirm_same_db" class="mt-3">
        目标库留空＝原位覆盖源库（危险，需勾选）
      </Checkbox>
      <div v-if="restoreMsg" class="mt-2 text-sm" :class="restoreMsg.type === 'error' ? 'text-red-600' : 'text-green-600'">
        {{ restoreMsg.text }}
      </div>
    </Modal>

    <!-- 克隆快照 -->
    <Modal v-model:open="snapOpen" :footer="null" :width="920" title="VDB 快照管理">
      <template #title>
        VDB 快照管理 <span class="text-xs text-muted-foreground">克隆 {{ snapCloneId }}</span>
      </template>
      <div class="mb-2 flex flex-wrap items-center gap-2">
        <Input v-model:value="snapName" placeholder="快照名称（可空）" style="max-width: 220px" />
        <Select
          v-model:value="snapKind"
          :options="[
            { label: '自动（优先标准备份产物）', value: 'auto' },
            { label: '标准备份产物（含 DDL）', value: 'native' },
            { label: '数据级快照（不含 DDL）', value: 'logical' },
          ]"
          style="width: 230px"
        />
        <Button type="primary" @click="createSnapshot">创建快照</Button>
        <Button danger @click="purgeCloneSnapFiles">清理产物</Button>
        <span class="text-xs text-muted-foreground">
          快照 = VDB 的时间点副本（含 sha256 对账）；「标准备份产物」由数据库自带工具生成，含表结构与一致性快照。
        </span>
      </div>
      <Table
        :columns="[
          { title: '#', key: 'idx', width: 48 },
          { title: '名称', key: 'name' },
          { title: '创建时间', key: 'created_at', width: 160 },
          { title: '表 / 行', key: 'counts', width: 110 },
          { title: '大小', key: 'size', width: 90 },
          { title: '状态', key: 'status', width: 80 },
          { title: '操作', key: 'actions', width: 220 },
        ]"
        :data-source="snapshots"
        :loading="snapLoading"
        :pagination="false"
        row-key="id"
        size="small"
      >
        <template #emptyText>
          <div class="py-4 text-center text-muted-foreground">
            暂无快照 —— 点击上方「创建快照」为该 VDB 做一次备份
          </div>
        </template>
        <template #bodyCell="{ column, index, record }">
          <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
          <template v-else-if="column.key === 'name'">
            {{ record.name || '-' }}
            <Tag :color="record.snap_kind === 'native' ? 'success' : 'default'">
              {{ record.snap_kind === 'native' ? '标准备份产物' : '数据级' }}
            </Tag>
            <div v-if="record.note" class="text-xs text-muted-foreground">{{ record.note }}</div>
          </template>
          <template v-else-if="column.key === 'created_at'">
            {{ record.created_at || '-' }}
          </template>
          <template v-else-if="column.key === 'counts'">
            {{ record.table_count ?? '-' }} 表 / {{ record.row_count ?? '-' }} 行
          </template>
          <template v-else-if="column.key === 'size'">
            {{ formatBytes(record.size_bytes) }}
          </template>
          <template v-else-if="column.key === 'status'">
            <Tag :color="record.status === 'ready' ? 'success' : 'default'">
              {{ record.status === 'ready' ? '就绪' : record.status || '-' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'actions'">
            <Space :size="4">
              <Button
                v-if="record.status === 'ready'"
                size="small"
                @click="rollbackCloneSnap(snapCloneId, record.id)"
              >
                恢复
              </Button>
              <Button
                v-if="record.status === 'ready'"
                size="small"
                @click="recloneCloneSnap(snapCloneId, record.id)"
              >
                再克隆
              </Button>
              <Button danger size="small" @click="deleteCloneSnap(snapCloneId, record.id)">
                删除
              </Button>
            </Space>
          </template>
        </template>
      </Table>
    </Modal>

    <!-- VDB 快照 -->
    <Modal v-model:open="vdbSnapOpen" :footer="null" :width="860" title="克隆库快照">
      <template #title>
        克隆库快照 <span class="text-xs text-muted-foreground">{{ vdbSnapLabel }}</span>
      </template>
      <div class="mb-2 flex flex-wrap items-end gap-2">
        <div>
          <div class="mb-1 text-xs text-muted-foreground">快照名称</div>
          <Input v-model:value="vdbSnapName" placeholder="留空自动命名" style="width: 180px" />
        </div>
        <div>
          <div class="mb-1 text-xs text-muted-foreground">快照类型</div>
          <Select
            v-model:value="vdbSnapKind"
            :options="[
              { label: '自动（优先标准备份产物）', value: 'auto' },
              { label: '标准备份产物（含 DDL）', value: 'native' },
              { label: '数据级快照（不含 DDL）', value: 'logical' },
            ]"
            style="width: 230px"
          />
        </div>
        <Button type="primary" @click="createVdbSnapshotFromButton">创建快照</Button>
        <Button @click="loadVdbSnapshots">刷新</Button>
      </div>
      <div class="mb-2 text-xs text-muted-foreground">
        <i class="bi bi-info-circle"></i>
        标准备份产物由数据库自带导出工具生成（含表结构与一致性快照，可被恢复引擎直接消费）；
        数据级快照是平台自研的 gzip JSON（仅数据，不含表结构）。
      </div>
      <Table
        :columns="[
          { title: '#', key: 'idx', width: 48 },
          { title: '名称', key: 'name' },
          { title: '类型', key: 'kind', width: 130 },
          { title: '表数', key: 'tables', width: 70 },
          { title: '大小', key: 'size', width: 90 },
          { title: '创建时间', key: 'created_at', width: 150 },
          { title: '操作', key: 'actions', width: 130 },
        ]"
        :data-source="vdbSnapshotList"
        :loading="vdbSnapLoading"
        :pagination="false"
        row-key="id"
        size="small"
      >
        <template #emptyText>
          <div class="py-4 text-center text-muted-foreground">暂无快照</div>
        </template>
        <template #bodyCell="{ column, index, record }">
          <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
          <template v-else-if="column.key === 'name'">
            <b class="text-sm">{{ record.name || '' }}</b>
            <div v-if="record.note" class="text-xs text-muted-foreground">{{ record.note }}</div>
          </template>
          <template v-else-if="column.key === 'kind'">
            <Tag :color="record.snap_kind === 'native' ? 'success' : 'default'">
              {{ record.snap_kind === 'native' ? '标准备份产物' : '数据级快照' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'tables'">
            {{ record.table_count || 0 }}
          </template>
          <template v-else-if="column.key === 'size'">
            {{ record.size_bytes ? formatBytes(record.size_bytes) : '-' }}
          </template>
          <template v-else-if="column.key === 'created_at'">
            {{ formatDateTime(record.created_at) }}
          </template>
          <template v-else-if="column.key === 'actions'">
            <Space :size="4">
              <Button size="small" @click="rollbackVdbSnap(vdbSnapId, record.id)">回滚</Button>
              <Button danger size="small" @click="purgeVdbSnap(vdbSnapId, record.id)">清理</Button>
            </Space>
          </template>
        </template>
      </Table>
    </Modal>

    <!-- 验证码闸 -->
    <Modal
      v-model:open="verifyOpen"
      :mask-closable="false"
      title="高危操作确认"
      @cancel="finishVerify(null)"
    >
      <p class="mb-2 text-sm text-muted-foreground">
        该操作影响备份产物或恢复目标，请输入下方验证码确认执行。验证码 5 分钟内有效。
      </p>
      <div class="mb-3 text-center text-3xl font-bold tracking-widest text-primary">
        {{ verifyDisplay }}
      </div>
      <Input
        v-model:value="verifyInput"
        :maxlength="4"
        class="text-center"
        placeholder="输入 4 位验证码"
        @press-enter="finishVerify(verifyInput.trim())"
      />
      <template #footer>
        <Button @click="finishVerify(null)">取消</Button>
        <Button danger @click="finishVerify(verifyInput.trim())">确认执行</Button>
      </template>
    </Modal>
  </PageContainer>
</template>
