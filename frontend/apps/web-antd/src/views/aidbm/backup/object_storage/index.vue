<script lang="ts" setup>
/**
 * /object_storage 对象存储（旧 object_storage.html + object_storage.js）。
 * 配置与桶探测 → 保存为任务 → 任务列表 → 对象清单（分页/选择）→ 对象级/整包恢复。
 * 任务复用 /api/tasks（db_type=object_storage）；记录表已收敛到 /records?type=object_storage。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRoute } from 'vue-router';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import {
  objectStorageApi,
  recordsApi,
  tasksApi,
} from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import {
  formatBytes,
  formatDateTime,
  getErrorMessage,
} from '#/utils/aidbm';

import LiveLogModal from '../components/LiveLogModal.vue';

defineOptions({ name: 'AidbmBackupObjectStoragePage' });

const route = useRoute();

const DB_TYPE = 'object_storage';
const OBJ_PAGE = 50;

const loading = ref(false);
const tasks = ref<any[]>([]);
const records = ref<any[]>([]);
const currentPage = ref(1);
const tasksLoading = ref(false);

const providers = ref<any[]>([]);
const defaultProvider = ref('minio');
const providerHint = ref('—');

const editingId = ref<any>(null);
let editExtra: Record<string, any> = {};

const form = reactive({
  provider: 'minio',
  endpoint: '',
  port: null as any,
  region: '',
  addressing: '',
  accessKey: '',
  secretKey: '',
  bucket: '',
  prefix: '',
  versions: false,
  secure: false,
  verifySsl: false,
  workers: 8 as any,
  allowPartial: false,
  resume: true,
  resumeTtl: 72 as any,
  taskName: '',
  bizSystem: '',
  backupType: 'full',
  schedule: 'none',
  scheduleTime: '02:00',
  scheduleCron: '',
  retention: 30 as any,
  restoreBucketDef: '',
  restorePrefixDef: '',
  enabled: true,
});

const busy = reactive({
  test: false,
  buckets: false,
  preview: false,
  save: false,
  runId: null as any,
});

const connStatus = ref('');
const probeKind = ref<'buckets' | 'none' | 'preview' | 'text'>('none');
const probeText = ref('');
const probeBuckets = ref<string[]>([]);
const probePreview = ref<any>(null);

const liveLogRef = ref<any>(null);

// 对象清单
const objOpen = ref(false);
const objLoading = ref(false);
const objRecordId = ref<any>(null);
const objPage = ref(1);
const objTotal = ref(0);
const objHasMore = ref(false);
const objItems = ref<any[]>([]);
const objSelectedKeys = ref<string[]>([]);
const objSearch = ref('');
const objManifest = ref<any>({});

// 恢复
const restoreOpen = ref(false);
const restoreRecordId = ref<any>(null);
const restoreKeys = ref<null | string[]>(null);
const restoreTaskName = ref('');
const restoreBucket = ref('');
const restorePrefix = ref('');
const restoreOverwrite = ref('if_newer');
const restoreWorkers = ref<any>(8);
const restoreCreateBucket = ref(true);
const restoreApplyDeleted = ref(true);
const restoreRunning = ref(false);
const restoreResult = ref<any>(null);
const restoreScopeText = ref('');

const columns = [
  { key: 'task', title: '任务' },
  { key: 'bucket', title: '桶 / 前缀' },
  { key: 'endpoint', title: '端点' },
  { key: 'type', title: '类型 / 调度' },
  { key: 'last', title: '最近备份' },
  { key: 'actions', title: '操作', align: 'right' as const, width: 250 },
];

const providerOptions = computed(() =>
  providers.value.map((p: any) => ({ label: p.label || p.value, value: p.value })),
);

const scheduleOptions = [
  { label: '不调度（手动）', value: 'none' },
  { label: '每天', value: 'daily' },
  { label: '每周一', value: 'weekly' },
  { label: '自定义 cron', value: 'cron' },
];

const currentProvider = computed<any>(() => {
  const v = String(form.provider || '').toLowerCase();
  return providers.value.find((p: any) => p.value === v) || providers.value[0] || {};
});
const endpointPlaceholder = computed(() => currentProvider.value.endpoint_hint || '192.168.1.10:9000');
const portPlaceholder = computed(() => String(currentProvider.value.default_port || 9000));
const regionPlaceholder = computed(() => currentProvider.value.default_region || 'us-east-1');

const kpi = computed(() => {
  const buckets = new Set(tasks.value.map((t: any) => t.db_name).filter(Boolean));
  const last = records.value[0];
  const lastTask = last ? tasks.value.find((t: any) => Number(t.id) === Number(last.task_id)) : null;
  return {
    buckets: buckets.size,
    tasks: tasks.value.length,
    enabled: tasks.value.filter((t: any) => t.enabled).length,
    lastBackup: last ? formatDateTime(last.started_at) : '-',
    lastStatus: last?.status || '',
    lastSize: last ? last.size_human || formatBytes(last.size_bytes || 0) : '-',
    lastBucket: lastTask?.db_name || last?.task_name || '',
  };
});

function extraOf(t: any): Record<string, any> {
  const eo = t?.extra_options;
  if (typeof eo === 'string') {
    try {
      return JSON.parse(eo) || {};
    } catch {
      return {};
    }
  }
  return eo && typeof eo === 'object' ? eo : {};
}

function scheduleText(t: any): string {
  if (!t) return '手动';
  if (t.schedule_type === 'cron' && t.cron_expr) return `cron ${t.cron_expr}`;
  if (t.schedule_type === 'interval' && t.interval_minutes) return `每 ${t.interval_minutes} 分钟`;
  return '手动';
}

function statusColor(s: string): string {
  return s === 'success' ? 'success' : s === 'failed' ? 'error' : s === 'running' ? 'processing' : 'default';
}
function statusText(s: string): string {
  return (
    { success: '成功', failed: '失败', running: '运行中', simulated: '仿真', cancelled: '已停止', never: '未运行' } as Record<
      string,
      string
    >
  )[s] || s || '-';
}

async function loadTasks() {
  tasksLoading.value = true;
  try {
    const res: any = await tasksApi.list({ db_type: DB_TYPE });
    tasks.value = Array.isArray(res) ? res : res?.items || [];
  } catch {
    tasks.value = [];
  } finally {
    tasksLoading.value = false;
  }
}

async function loadRecords() {
  try {
    const res: any = await recordsApi.list({
      db_type: DB_TYPE,
      page: 1,
      size: 100,
    });
    records.value = Array.isArray(res?.items) ? res.items : [];
  } catch {
    records.value = [];
  }
}

const latestSuccessByTask = computed<Record<string, any>>(() => {
  const map: Record<string, any> = {};
  for (const r of records.value) {
    if (r.status !== 'success') continue;
    if (!map[String(r.task_id)]) map[String(r.task_id)] = r;
  }
  return map;
});

async function refreshAll() {
  loading.value = true;
  await Promise.all([loadTasks(), loadRecords()]);
  loading.value = false;
}

function onTableChange(p: any) {
  currentPage.value = p?.current || 1;
}

// ---------------- 配置卡 ----------------
function applyPreset(overwrite: boolean) {
  const p: any = currentProvider.value || {};
  let hint = p.note || '—';
  if (p.credential_hint) hint += `　${p.credential_hint}`;
  if (p.region_required) hint += '　Region 必填，否则签名不匹配。';
  providerHint.value = hint;
  if (overwrite) {
    if (!form.port) form.port = p.default_port || null;
    if (!form.region) form.region = p.default_region || '';
    if (!form.addressing && p.addressing) form.addressing = p.addressing;
    if (p.secure_default) form.secure = true;
  }
}

function resetForm() {
  editingId.value = null;
  editExtra = {};
  Object.assign(form, {
    provider: defaultProvider.value || 'minio',
    endpoint: '',
    port: null,
    region: '',
    addressing: '',
    accessKey: '',
    secretKey: '',
    bucket: '',
    prefix: '',
    versions: false,
    secure: false,
    verifySsl: false,
    workers: 8,
    allowPartial: false,
    resume: true,
    resumeTtl: 72,
    taskName: '',
    bizSystem: '',
    backupType: 'full',
    schedule: 'none',
    scheduleTime: '02:00',
    scheduleCron: '',
    retention: 30,
    restoreBucketDef: '',
    restorePrefixDef: '',
    enabled: true,
  });
  connStatus.value = '';
  probeKind.value = 'none';
  applyPreset(false);
}

function cfgFromForm() {
  return {
    provider: (form.provider || 'minio').toLowerCase(),
    endpoint: (form.endpoint || '').trim(),
    port: form.port ? Number(form.port) : null,
    region: (form.region || '').trim(),
    secure: form.secure,
    verify_ssl: form.verifySsl,
    addressing: (form.addressing || '').trim(),
    access_key: (form.accessKey || '').trim(),
    secret_key: form.secretKey || '',
  };
}

function showTextProbe(text: string) {
  probeKind.value = 'text';
  probeText.value = text;
}

async function testConnection() {
  const cfg = cfgFromForm();
  if (!cfg.endpoint && cfg.provider !== 'azure') {
    message.warning('请先填写端点 Endpoint');
    return;
  }
  busy.test = true;
  connStatus.value = `正在连接 ${
    cfg.endpoint || `${cfg.access_key || '账户'}.blob.core.windows.net`
  } …`;
  try {
    const res: any = await objectStorageApi.testConnection(cfg);
    connStatus.value = res?.message || '连接正常';
    message.success(res?.message || '连接正常');
    showTextProbe(`连通：${res?.message || '连接正常'}`);
  } catch (error) {
    const text = getErrorMessage(error);
    connStatus.value = `连接失败：${text}`;
    message.error(`连接失败：${text}`);
    showTextProbe(`失败：${text}`);
  } finally {
    busy.test = false;
  }
}

async function listBuckets() {
  const cfg = cfgFromForm();
  if (!cfg.endpoint) {
    message.warning('请先填写端点 Endpoint');
    return;
  }
  busy.buckets = true;
  try {
    const res: any = await objectStorageApi.buckets(cfg);
    const items: any[] = Array.isArray(res?.items) ? res.items : [];
    if (items.length === 0) {
      showTextProbe('账号可见桶：0 个（密钥有效但没有任何桶）');
      message.warning('该账号可见 0 个桶');
      return;
    }
    const names = items
      .map((b: any) => (typeof b === 'string' ? b : b.name || ''))
      .filter(Boolean);
    if (names.length === 1) {
      form.bucket = names[0];
      message.success(`已选用桶 ${names[0]}`);
      showTextProbe(`账号可见桶：${names.join('、')}`);
      return;
    }
    probeKind.value = 'buckets';
    probeBuckets.value = names;
    message.info(`可见 ${names.length} 个桶，请在下方点选`);
  } catch (error) {
    message.error(`列举桶失败：${getErrorMessage(error)}`);
    showTextProbe(`失败：${getErrorMessage(error)}`);
  } finally {
    busy.buckets = false;
  }
}

function pickBucket(name: string) {
  form.bucket = name;
  message.success(`已选用桶 ${name}`);
}

async function previewScan() {
  const cfg: Record<string, any> = {
    ...cfgFromForm(),
    bucket: (form.bucket || '').trim(),
    prefix: (form.prefix || '').trim(),
    include_versions: form.versions,
    limit: 0,
  };
  if (!cfg.endpoint) {
    message.warning('请先填写端点 Endpoint');
    return;
  }
  if (!cfg.bucket) {
    message.warning('请先填写桶 Bucket');
    return;
  }
  busy.preview = true;
  probeKind.value = 'preview';
  probePreview.value = null;
  try {
    const res: any = await objectStorageApi.preview(cfg);
    probePreview.value = res;
    if (res?.note) message.warning(String(res.note));
  } catch (error) {
    message.error(`预扫描失败：${getErrorMessage(error)}`);
    probeKind.value = 'text';
    probeText.value = `失败：${getErrorMessage(error)}`;
  } finally {
    busy.preview = false;
  }
}

// ---------------- 任务表单 ----------------
function taskPayload() {
  const cfg = cfgFromForm();
  const bucket = (form.bucket || '').trim();
  const name = (form.taskName || '').trim();
  const biz = (form.bizSystem || '').trim();
  if (!cfg.endpoint) {
    message.warning('请填写端点 Endpoint');
    return null;
  }
  if (!cfg.access_key) {
    message.warning('请填写 AccessKey');
    return null;
  }
  if (!editingId.value && !cfg.secret_key) {
    message.warning('新建任务必须填写 SecretKey');
    return null;
  }
  if (!bucket) {
    message.warning('请填写桶 Bucket');
    return null;
  }
  if (!name) {
    message.warning('请填写任务名称');
    return null;
  }
  if (!biz) {
    message.warning('请填写业务系统');
    return null;
  }
  let scheduleType: null | string = null;
  let cronExpr: null | string = null;
  if (form.schedule === 'cron') {
    const expr = (form.scheduleCron || '').trim();
    if (!expr) {
      message.warning('请填写 cron 表达式');
      return null;
    }
    if (expr.split(/\s+/).length !== 5) {
      message.warning('cron 表达式必须为 5 段（分 时 日 月 周）');
      return null;
    }
    scheduleType = 'cron';
    cronExpr = expr;
  } else if (form.schedule === 'daily' || form.schedule === 'weekly') {
    const parts = String(form.scheduleTime || '02:00').split(':');
    const hh = String(Number.parseInt(parts[0] || '0', 10) || 0);
    const mm = String(Number.parseInt(parts[1] || '0', 10) || 0);
    scheduleType = 'cron';
    cronExpr = `${mm} ${hh} * * ${form.schedule === 'weekly' ? '1' : '*'}`;
  }
  const osExtra = {
    os_provider: cfg.provider,
    provider: cfg.provider,
    os_endpoint: cfg.endpoint,
    os_region: cfg.region,
    os_secure: cfg.secure,
    os_verify_ssl: cfg.verify_ssl,
    os_addressing: cfg.addressing,
    os_prefix: (form.prefix || '').trim(),
    os_include_versions: form.versions,
    os_workers: Number(form.workers) || 8,
    os_allow_partial: form.allowPartial,
    os_resume: form.resume,
    os_resume_ttl_hours: Number.isNaN(Number(form.resumeTtl))
      ? 72
      : Number(form.resumeTtl),
    os_restore_bucket: (form.restoreBucketDef || '').trim(),
    os_restore_prefix: (form.restorePrefixDef || '').trim(),
  };
  const extra = { ...editExtra, ...osExtra };
  const payload: Record<string, any> = {
    name,
    biz_system: biz,
    db_type: DB_TYPE,
    host: cfg.endpoint,
    port: cfg.port,
    username: cfg.access_key,
    db_name: bucket,
    backup_mode: 'logical',
    backup_type: form.backupType || 'full',
    schedule_type: scheduleType,
    cron_expr: cronExpr,
    enabled: form.enabled ? 1 : 0,
    retention_days: Number.parseInt(String(form.retention), 10) || null,
    extra_options: JSON.stringify(extra),
  };
  if (cfg.secret_key) payload.password = cfg.secret_key;
  return payload;
}

async function saveTask() {
  const payload = taskPayload();
  if (!payload) return;
  busy.save = true;
  try {
    if (editingId.value) {
      await tasksApi.update(editingId.value, payload);
      message.success('任务已更新');
    } else {
      await tasksApi.create(payload);
      message.success('备份任务已创建');
    }
    resetForm();
    await refreshAll();
  } catch {
    /* 请求层已提示 */
  } finally {
    busy.save = false;
  }
}

function editTask(id: number) {
  const t = tasks.value.find((x: any) => Number(x.id) === id);
  if (!t) return;
  resetForm();
  editingId.value = t.id;
  editExtra = extraOf(t);
  form.provider = String(editExtra.os_provider || editExtra.provider || 'minio').toLowerCase();
  applyPreset(false);
  form.endpoint = t.host || '';
  form.port = t.port || null;
  form.region = editExtra.os_region || '';
  form.addressing = editExtra.os_addressing || '';
  form.accessKey = t.username || '';
  form.bucket = t.db_name || '';
  form.prefix = editExtra.os_prefix || '';
  form.versions = Boolean(editExtra.os_include_versions);
  form.secure = Boolean(editExtra.os_secure);
  form.verifySsl = Boolean(editExtra.os_verify_ssl);
  form.workers = editExtra.os_workers || 8;
  form.allowPartial = Boolean(editExtra.os_allow_partial);
  form.resume =
    editExtra.os_resume === undefined || editExtra.os_resume === null
      ? true
      : ['1', 'true', true, 1].includes(editExtra.os_resume);
  form.resumeTtl = editExtra.os_resume_ttl_hours != null ? editExtra.os_resume_ttl_hours : 72;
  form.restoreBucketDef = editExtra.os_restore_bucket || '';
  form.restorePrefixDef = editExtra.os_restore_prefix || '';
  form.taskName = t.name || '';
  form.bizSystem = t.biz_system || '';
  form.backupType = t.backup_type || 'full';
  form.retention = t.retention_days != null ? t.retention_days : 30;
  form.enabled = Boolean(t.enabled);
  // 调度反解
  let mode = 'none';
  const expr = String(t.cron_expr || '').trim();
  if (t.schedule_type === 'interval' && t.interval_minutes) {
    mode = 'cron';
    form.scheduleCron = `每 ${t.interval_minutes} 分钟（interval 调度，请改回 cron）`;
  } else if (t.schedule_type === 'cron' && expr) {
    const seg = expr.split(/\s+/);
    if (seg.length === 5 && seg[2] === '*' && seg[3] === '*' && seg[4] === '*') {
      mode = 'daily';
      form.scheduleTime = `${String(seg[1]).padStart(2, '0')}:${String(seg[0]).padStart(2, '0')}`;
    } else if (seg.length === 5 && seg[2] === '*' && seg[3] === '*' && seg[4] === '1') {
      mode = 'weekly';
      form.scheduleTime = `${String(seg[1]).padStart(2, '0')}:${String(seg[0]).padStart(2, '0')}`;
    } else {
      mode = 'cron';
      form.scheduleCron = expr;
    }
  }
  form.schedule = mode;
  const card = document.getElementById('osCfgCard');
  if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// ---------------- 任务操作 ----------------
async function runBackup(task: any) {
  if (busy.runId === task.id) return;
  busy.runId = task.id;
  try {
    const rec: any = await tasksApi.run(task.id, { backup_type: task.backup_type || 'full' });
    if (rec?.accepted || rec?.ok) {
      message.info('已提交后台执行，稍后可在备份记录中查看');
    } else {
      const ok = rec?.status === 'success';
      if (ok) message.success(`备份成功：${rec?.message || ''}`);
      else message.error(`备份失败：${rec?.message || rec?.error_msg || ''}`);
    }
    await refreshAll();
  } catch {
    /* 请求层已提示 */
  } finally {
    busy.runId = null;
  }
}

async function stopTask(task: any) {
  try {
    const r: any = await tasksApi.stop(task.id);
    message.warning(r?.message || '停止指令已发出');
    await refreshAll();
  } catch {
    /* 请求层已提示 */
  }
}

async function showResume(task: any) {
  let st: any;
  try {
    st = await objectStorageApi.resumeStatus(task.id);
  } catch (error) {
    message.error(`读取断点状态失败：${getErrorMessage(error)}`);
    return;
  }
  if (!st?.resume_enabled) {
    message.info('该任务未启用断点续传（编辑任务可开启）');
    return;
  }
  if (st?.expired) {
    message.warning('断点已过期，下次备份将自动从头校验重传');
    return;
  }
  if (!st?.valid || (!st?.done_count && !st?.part_count)) {
    message.info('当前没有可续传的断点：上次备份已正常完成，或从未中断');
    return;
  }
  const mb = (n: any) => `${(Number(n || 0) / 1_048_576).toFixed(2)} MB`;
  const info =
    `已完成 ${st.done_count}/${st.plan_total} 个对象（${mb(st.done_bytes)}）\n` +
    `未完成分片 ${st.part_count} 个（${mb(st.part_bytes)}）\n` +
    `断点已存在 ${st.age_hours} 小时，有效期 ${st.ttl_hours} 小时\n` +
    '重新发起备份会从断点继续，不重传已完成对象。';
  Modal.confirm({
    cancelText: '保留断点',
    content: `${info}\n\n是否清除该断点，改为下次从头全量传输？`,
    okText: '清除断点',
    title: '断点续传',
    onOk: async () => {
      try {
        await objectStorageApi.clearResume(task.id);
        message.success('断点已清除');
      } catch {
        /* 请求层已提示 */
      }
    },
  });
}

function removeTask(task: any) {
  Modal.confirm({
    cancelText: '取消',
    content: `确认删除备份任务「${task.name || `任务 ${task.id}`}」及其全部备份记录？此操作不可撤销。`,
    okText: '删除',
    title: '确认删除',
    onOk: async () => {
      try {
        await tasksApi.remove(task.id);
        message.success('任务已删除');
        if (editingId.value === task.id) resetForm();
        await refreshAll();
      } catch {
        /* 请求层已提示 */
      }
    },
  });
}

// ---------------- 对象清单 ----------------
const objFiltered = computed(() => {
  const kw = (objSearch.value || '').trim().toLowerCase();
  if (!kw) return objItems.value;
  return objItems.value.filter((o: any) => String(o.key || '').toLowerCase().includes(kw));
});
const objPages = computed(() => Math.max(1, Math.ceil(objTotal.value / OBJ_PAGE)));
const objAllChecked = computed(
  () =>
    objFiltered.value.length > 0 &&
    objFiltered.value.every((o: any) => objSelectedKeys.value.includes(String(o.key || ''))),
);

async function openObjects(recordId: number | string) {
  objRecordId.value = Number(recordId);
  objPage.value = 1;
  objSelectedKeys.value = [];
  objItems.value = [];
  objManifest.value = {};
  objSearch.value = '';
  objOpen.value = true;
  await loadObjects(1);
}

async function loadObjects(page: number) {
  objLoading.value = true;
  try {
    const res: any = await objectStorageApi.objects(Number(objRecordId.value), page, OBJ_PAGE);
    objItems.value = Array.isArray(res?.items) ? res.items : [];
    objTotal.value = Number(res?.total || 0);
    objPage.value = Number(res?.page || page);
    objHasMore.value = Boolean(res?.has_more);
    objManifest.value = res?.manifest || {};
  } catch (error) {
    objItems.value = [];
    message.error(`读取对象清单失败：${getErrorMessage(error)}`);
  } finally {
    objLoading.value = false;
  }
}

function toggleObjKey(key: string, checked: boolean) {
  const set = new Set(objSelectedKeys.value);
  if (checked) set.add(key);
  else set.delete(key);
  objSelectedKeys.value = [...set];
}

function toggleSelectAll(checked: boolean) {
  const set = new Set(objSelectedKeys.value);
  for (const o of objFiltered.value) {
    const key = String(o.key || '');
    if (checked) set.add(key);
    else set.delete(key);
  }
  objSelectedKeys.value = [...set];
}

// ---------------- 恢复 ----------------
function openRestore(recordId: number | string, keys: null | string[]) {
  const rec = records.value.find((r: any) => Number(r.id) === Number(recordId)) || {};
  const task = tasks.value.find((t: any) => Number(t.id) === Number(rec.task_id)) || {};
  const ex = extraOf(task);
  restoreRecordId.value = Number(recordId);
  restoreKeys.value = keys && keys.length ? keys : null;
  restoreTaskName.value = rec.task_name || '-';
  restoreBucket.value = ex.os_restore_bucket || '';
  restorePrefix.value = ex.os_restore_prefix || '';
  restoreWorkers.value = ex.os_workers || 8;
  restoreOverwrite.value = ex.os_restore_overwrite || 'if_newer';
  restoreCreateBucket.value = ex.os_restore_create_bucket !== false;
  restoreApplyDeleted.value = ex.os_restore_apply_deleted !== false;
  restoreResult.value = null;
  const granular = Boolean(keys && keys.length);
  restoreScopeText.value = `恢复来源：记录 ${recordId}（${rec.task_name || '-'}，${
    rec.backup_type_display || rec.backup_type || '-'
  }，${rec.size_human || '-'}）；恢复范围：${
    granular
      ? `对象级恢复（${keys?.length} 个 Key）`
      : `整包恢复（按 full → 增量链逐层回放${
          restoreApplyDeleted.value ? '，并回放删除事件' : ''
        }）`
  }`;
  restoreOpen.value = true;
}

async function runRestore() {
  if (restoreRecordId.value == null) return;
  restoreRunning.value = true;
  restoreResult.value = null;
  try {
    const body = {
      record_id: restoreRecordId.value,
      keys: restoreKeys.value && restoreKeys.value.length ? restoreKeys.value : null,
      target_bucket: (restoreBucket.value || '').trim() || null,
      target_prefix: (restorePrefix.value || '').trim() || null,
      overwrite: restoreOverwrite.value || 'if_newer',
      workers: Number(restoreWorkers.value) || 8,
      create_bucket: restoreCreateBucket.value,
      apply_deleted: restoreApplyDeleted.value,
    };
    const res: any = await objectStorageApi.restore(body);
    restoreResult.value = res || {};
    if (res?.success) {
      message.success('恢复完成');
      await loadRecords();
      await loadTasks();
    } else {
      message.error('恢复失败');
    }
  } catch (error) {
    restoreResult.value = { success: false, message: getErrorMessage(error) };
    message.error(`恢复失败：${getErrorMessage(error)}`);
  } finally {
    restoreRunning.value = false;
  }
}

function objectsForTask(task: any) {
  const rec = latestSuccessByTask.value[String(task.id)];
  if (rec) void openObjects(rec.id);
  else message.info('该任务还没有成功备份，无法查看对象清单');
}

function restoreSelected() {
  if (objRecordId.value == null) return;
  openRestore(objRecordId.value, objSelectedKeys.value);
}

function restoreAll() {
  if (objRecordId.value == null) return;
  openRestore(objRecordId.value, null);
}

// ---------------- 初始化 ----------------
async function loadProviders() {
  try {
    const res: any = await objectStorageApi.providers();
    const items: any[] = Array.isArray(res?.items) ? res.items : [];
    if (items.length > 0) {
      providers.value = items;
      defaultProvider.value = res?.default || items[0]?.value || 'minio';
    } else {
      throw new Error('empty');
    }
  } catch {
    providers.value = [
      { value: 'minio', label: 'MinIO（自建）' },
      { value: 's3', label: 'AWS S3 / S3 兼容' },
    ];
    defaultProvider.value = 'minio';
  }
}

onMounted(async () => {
  await loadProviders();
  resetForm();
  await refreshAll();
  const want = Number(
    (route.query.record as string) ||
      new URLSearchParams(window.location.search).get('record') ||
      0,
  );
  if (want) await openObjects(want);
});

// 供模板使用的标签函数
function providerChanged() {
  applyPreset(true);
}
</script>

<template>
  <PageContainer
    subtitle="桶级保护：对象级索引（manifest.json）+ 永远增量（ETag / LastModified / Size 差分）+ 版本捕获 + 对象级细粒度恢复。协议与 SigV4 签名由平台侧实现，桶侧零安装、零改造。"
    title="对象存储备份"
  >
    <template #extra>
      <Button :loading="loading" @click="refreshAll">刷新</Button>
      <Button type="primary" @click="resetForm">新建备份任务</Button>
    </template>

    <!-- KPI -->
    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-4">
      <div class="rounded border p-3">
        <div class="text-xs text-gray-500">受保护桶</div>
        <div class="text-xl font-semibold">{{ kpi.buckets }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-gray-500">备份任务</div>
        <div class="text-xl font-semibold">
          {{ kpi.tasks }} <span class="text-xs text-gray-500">（启用 {{ kpi.enabled }}）</span>
        </div>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-gray-500">最近备份</div>
        <div class="text-base font-semibold">{{ kpi.lastBackup }}</div>
        <Tag v-if="kpi.lastStatus" :color="statusColor(kpi.lastStatus)" class="mt-1">
          {{ statusText(kpi.lastStatus) }}
        </Tag>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-gray-500">最近一次产物</div>
        <div class="text-xl font-semibold">{{ kpi.lastSize }}</div>
        <div class="text-xs text-gray-500">{{ kpi.lastBucket }}</div>
      </div>
    </div>

    <!-- 接入配置与桶探测 -->
    <div id="osCfgCard" class="mb-3 rounded border p-3">
      <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div>
          <span class="text-sm font-medium">接入配置与桶探测</span>
          <span class="ml-2 text-xs text-gray-500">先在真实桶上验证端点 / 密钥，再保存为备份任务</span>
        </div>
        <Tag>{{ editingId ? `编辑任务 ${editingId}` : '新建任务' }}</Tag>
      </div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-12">
        <div class="md:col-span-4">
          <div class="mb-1 text-sm">厂商 / 兼容形态</div>
          <Select
            v-model:value="form.provider"
            :options="providerOptions"
            class="w-full"
            @change="providerChanged"
          />
          <div class="mt-1 text-xs text-gray-500">{{ providerHint }}</div>
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">端点 Endpoint <span class="text-red-500">*</span></div>
          <Input v-model:value="form.endpoint" :placeholder="endpointPlaceholder" autocomplete="off" />
          <div class="mt-1 text-xs text-gray-500">
            可写 <code>host:port</code>，也可带 <code>http(s)://</code>
          </div>
        </div>
        <div class="md:col-span-1">
          <div class="mb-1 text-sm">端口</div>
          <InputNumber
            v-model:value="form.port"
            :max="65535"
            :min="1"
            :placeholder="portPlaceholder"
            class="w-full"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">Region</div>
          <Input v-model:value="form.region" :placeholder="regionPlaceholder" autocomplete="off" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">寻址方式</div>
          <Select
            v-model:value="form.addressing"
            :options="[
              { label: '跟随厂商默认', value: '' },
              { label: 'path（MinIO / 自建网关）', value: 'path' },
              { label: 'virtual host（S3 / OSS）', value: 'virtual' },
              { label: 'auto（由客户端判定）', value: 'auto' },
            ]"
            class="w-full"
          />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">AccessKey <span class="text-red-500">*</span></div>
          <Input v-model:value="form.accessKey" autocomplete="off" />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">SecretKey <span class="text-red-500">*</span></div>
          <InputPassword v-model:value="form.secretKey" autocomplete="new-password" />
          <div class="mt-1 text-xs text-gray-500">编辑任务时留空表示沿用原密钥</div>
        </div>
        <div class="md:col-span-4">
          <div class="mb-1 text-sm">桶 Bucket <span class="text-red-500">*</span></div>
          <div class="flex flex-wrap gap-2">
            <Input v-model:value="form.bucket" placeholder="aidbm-backup" autocomplete="off" />
            <Button :loading="busy.buckets" @click="listBuckets">列举桶</Button>
          </div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">只保护前缀（可选）</div>
          <Input v-model:value="form.prefix" placeholder="logs/2026" autocomplete="off" />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">传输选项</div>
          <div class="flex flex-wrap gap-x-3 gap-y-1">
            <Checkbox v-model:checked="form.versions">捕获历史版本</Checkbox>
            <Checkbox v-model:checked="form.secure">HTTPS</Checkbox>
            <Checkbox v-model:checked="form.verifySsl">校验证书</Checkbox>
          </div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">并发传输</div>
          <InputNumber v-model:value="form.workers" :max="64" :min="1" class="w-full" />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">允许部分对象失败</div>
          <Checkbox v-model:checked="form.allowPartial">
            默认关闭：任一个对象传输失败即整次备份判失败（不把残缺数据包装成成功）
          </Checkbox>
        </div>
        <div class="md:col-span-4">
          <div class="mb-1 text-sm">断点续传</div>
          <div class="flex flex-wrap items-center gap-2">
            <Checkbox v-model:checked="form.resume">中断 / 停止后重跑接着传</Checkbox>
            <span class="text-xs text-gray-500">有效期</span>
            <InputNumber v-model:value="form.resumeTtl" :max="720" :min="0" size="small" style="width: 80px" />
            <span class="text-xs text-gray-500">小时</span>
          </div>
          <div class="mt-1 text-xs text-gray-500">
            单对象用 HTTP Range 从已下载字节续传；已完成对象按 ETag / 大小 / 修改时间 / 版本逐一校验后跳过，绝不复用错字节。
          </div>
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">任务名称 <span class="text-red-500">*</span></div>
          <Input v-model:value="form.taskName" placeholder="如：对象存储-业务附件桶" />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">业务系统 <span class="text-red-500">*</span></div>
          <Input v-model:value="form.bizSystem" placeholder="如：OA 办公系统" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">备份类型</div>
          <Select
            v-model:value="form.backupType"
            :options="[
              { label: '全量（首次必选）', value: 'full' },
              { label: '增量（只传变化对象）', value: 'incremental' },
            ]"
            class="w-full"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">调度方式</div>
          <Select v-model:value="form.schedule" :options="scheduleOptions" class="w-full" />
        </div>
        <div v-if="form.schedule === 'daily' || form.schedule === 'weekly'" class="md:col-span-2">
          <div class="mb-1 text-sm">执行时间</div>
          <Input v-model:value="form.scheduleTime" type="time" />
        </div>
        <div v-if="form.schedule === 'cron'" class="md:col-span-3">
          <div class="mb-1 text-sm">cron 表达式（分 时 日 月 周）</div>
          <Input v-model:value="form.scheduleCron" placeholder="0 2 * * *" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">保留天数</div>
          <InputNumber v-model:value="form.retention" :min="0" class="w-full" />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">任务默认恢复目标（可选）</div>
          <Input v-model:value="form.restoreBucketDef" class="mb-1" placeholder="默认恢复桶（留空=原桶）" />
          <Input v-model:value="form.restorePrefixDef" placeholder="默认恢复前缀（留空=原路径）" />
        </div>
        <div class="flex items-end md:col-span-2">
          <Checkbox v-model:checked="form.enabled">启用任务</Checkbox>
        </div>
      </div>

      <div class="mt-3 flex flex-wrap items-center gap-2">
        <Button :loading="busy.test" @click="testConnection">测试连接</Button>
        <Button :loading="busy.preview" @click="previewScan">预扫描</Button>
        <Button :loading="busy.save" type="primary" @click="saveTask">保存为备份任务</Button>
        <Button v-if="editingId" @click="resetForm">取消编辑</Button>
        <span class="ml-auto text-xs text-gray-500">{{ connStatus }}</span>
      </div>

      <div v-if="probeKind !== 'none'" class="mt-3 rounded border p-2 text-sm">
        <template v-if="probeKind === 'text'">{{ probeText }}</template>
        <template v-else-if="probeKind === 'buckets'">
          <div class="mb-1 text-xs text-gray-500">账号可见 {{ probeBuckets.length }} 个桶，点击选用：</div>
          <div class="flex flex-wrap gap-1">
            <Button
              v-for="b in probeBuckets"
              :key="b"
              size="small"
              @click="pickBucket(b)"
            >
              {{ b }}
            </Button>
          </div>
        </template>
        <template v-else-if="probeKind === 'preview' && probePreview">
          <div class="flex flex-wrap items-center gap-2">
            <Tag>对象 {{ probePreview.object_count }} 个</Tag>
            <Tag>{{ formatBytes(probePreview.total_bytes || 0) }}</Tag>
            <Tag>最大单对象 {{ formatBytes(probePreview.max_object_bytes || 0) }}</Tag>
            <span class="text-xs text-gray-500">
              桶 {{ probePreview.bucket }}{{ probePreview.prefix ? `，前缀 ${probePreview.prefix}` : '' }}
            </span>
          </div>
          <div v-if="probePreview.object_count === 0" class="mt-1 text-xs text-red-500">
            桶内没有可备份对象（请确认前缀/桶名）
          </div>
          <div v-else-if="(probePreview.sample_keys || []).length" class="mt-1 text-xs text-gray-500">
            样例：
            <code class="block">{{ (probePreview.sample_keys || []).join(' / ') }}</code>
          </div>
          <div v-if="probePreview.note" class="mt-1 text-xs text-yellow-600">{{ probePreview.note }}</div>
        </template>
      </div>
    </div>

    <!-- 备份任务 -->
    <div class="mb-3 rounded border p-3">
      <div class="mb-2 flex flex-wrap items-center justify-between">
        <span class="text-sm font-medium">备份任务</span>
        <span class="text-xs text-gray-500">共 {{ kpi.tasks }} 个任务，启用 {{ kpi.enabled }} 个</span>
      </div>
      <Table
        :columns="columns"
        :data-source="tasks"
        :loading="tasksLoading"
        :locale="{ emptyText: '还没有对象存储任务，先在上方完成连接测试，再「保存为备份任务」。' }"
        :pagination="{
          current: currentPage,
          pageSize: 10,
          showSizeChanger: false,
          showTotal: (t: number) => `共 ${t} 条`,
        }"
        :row-key="(r: any) => r.id"
        :scroll="tasks.length ? { x: 1100 } : undefined"
        size="middle"
        @change="onTableChange"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'task'">
            <div class="font-medium">{{ record.name || '未命名任务' }}</div>
            <div class="text-xs text-gray-500">
              {{ record.biz_system || '-' }}
              <Tag class="ml-1">{{ record.id }}</Tag>
              <Tag v-if="!record.enabled" class="ml-1">已停用</Tag>
            </div>
          </template>
          <template v-else-if="column.key === 'bucket'">
            {{ record.db_name || '-' }}
            <Tag v-if="extraOf(record).os_prefix" class="ml-1">
              前缀 {{ extraOf(record).os_prefix }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'endpoint'">
            <span class="text-xs">{{ record.host || '-' }}{{ record.port ? `:${record.port}` : '' }}</span>
          </template>
          <template v-else-if="column.key === 'type'">
            <Tag>{{ record.backup_type || 'full' }}</Tag>
            <div class="mt-1 text-xs text-gray-500">{{ scheduleText(record) }}</div>
            <div class="text-xs text-gray-500">
              保留 {{ record.retention_days != null ? record.retention_days : '-' }} 天
            </div>
          </template>
          <template v-else-if="column.key === 'last'">
            <template v-if="record.last_run_at">
              <div class="text-xs">{{ formatDateTime(record.last_run_at) }}</div>
              <Tag :color="statusColor(record.last_status || '')">
                {{ statusText(record.last_status || '') }}
              </Tag>
            </template>
            <span v-else class="text-xs text-gray-400">从未执行</span>
          </template>
          <template v-else-if="column.key === 'actions'">
            <div class="flex flex-wrap justify-end gap-1">
              <template v-if="record._running">
                <Button danger size="small" @click="stopTask(record)">停止</Button>
                <Button size="small" @click="liveLogRef?.open(record.id)">日志</Button>
              </template>
              <Button
                v-else
                :loading="busy.runId === record.id"
                size="small"
                type="primary"
                @click="runBackup(record)"
              >
                备份
              </Button>
              <Button size="small" @click="showResume(record)">断点</Button>
              <Button size="small" @click="objectsForTask(record)">对象</Button>
              <Button size="small" @click="editTask(record.id)">编辑</Button>
              <Popconfirm
                cancel-text="取消"
                ok-text="删除"
                title="删除该任务？"
                @confirm="removeTask(record)"
              >
                <Button danger size="small">删除</Button>
              </Popconfirm>
            </div>
          </template>
        </template>
      </Table>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2 rounded border bg-gray-50 p-3">
      <div>
        <div class="text-sm font-medium">备份记录已统一到「备份记录」页</div>
        <div class="text-xs text-gray-500">
          历史备份记录、产物大小、对象清单与恢复入口统一在「备份记录」页按类型「对象存储」查看，避免同一份记录在多处维护、状态不一致。
        </div>
      </div>
      <a class="text-sm text-teal-600" href="/ui/records?type=object_storage">去备份记录查看</a>
    </div>

    <LiveLogModal ref="liveLogRef" @finished="refreshAll" />

    <!-- 对象清单 -->
    <Modal
      v-model:open="objOpen"
      :footer="null"
      :width="1100"
      title="归档内对象清单"
      @cancel="objOpen = false"
    >
      <div class="mb-2 text-xs text-gray-500">
        记录 {{ objRecordId }}{{ objManifest.bucket ? `　桶 ${objManifest.bucket}` : '' }}
      </div>
      <div class="mb-2 grid grid-cols-2 gap-2 md:grid-cols-4">
        <div class="rounded bg-gray-50 p-2 text-sm">
          <div class="text-xs text-gray-500">备份类型</div>
          <b>{{ objManifest.backup_type || '-' }}</b>
          <Tag v-if="objManifest.parent" class="ml-1">增量链</Tag>
        </div>
        <div class="rounded bg-gray-50 p-2 text-sm">
          <div class="text-xs text-gray-500">对象数</div>
          <b>{{ objManifest.object_count ?? '-' }}</b>
          <span v-if="objManifest.deleted_count" class="text-xs text-gray-500">
            （删除 {{ objManifest.deleted_count }}）
          </span>
        </div>
        <div class="rounded bg-gray-50 p-2 text-sm">
          <div class="text-xs text-gray-500">原容量</div>
          <b>{{ formatBytes(objManifest.object_bytes || 0) }}</b>
        </div>
        <div class="rounded bg-gray-50 p-2 text-sm">
          <div class="text-xs text-gray-500">生成时间</div>
          <b>{{ formatDateTime(objManifest.created_at) }}</b>
        </div>
      </div>
      <div class="mb-2 flex flex-wrap items-center gap-2">
        <Input
          v-model:value="objSearch"
          allow-clear
          placeholder="在当前页内按 Key 过滤"
          style="width: 260px"
        />
        <Checkbox :checked="objAllChecked" @change="(e: any) => toggleSelectAll(Boolean(e?.target?.checked))">
          全选本页
        </Checkbox>
        <span class="text-xs text-gray-500">已选 {{ objSelectedKeys.length }} 个</span>
        <div class="ml-auto flex items-center gap-2">
          <Button :disabled="objPage <= 1" size="small" @click="loadObjects(objPage - 1)">上一页</Button>
          <span class="text-xs text-gray-500">
            第 {{ objPage }} / {{ objPages }} 页，共 {{ objTotal }} 个
          </span>
          <Button :disabled="!objHasMore" size="small" @click="loadObjects(objPage + 1)">下一页</Button>
        </div>
      </div>
      <div class="max-h-[52vh] overflow-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="w-9 py-1"></th>
              <th class="py-1 font-normal">对象 Key</th>
              <th class="w-24 py-1 font-normal">大小</th>
              <th class="w-36 py-1 font-normal">版本</th>
              <th class="w-40 py-1 font-normal">最后修改</th>
              <th class="w-32 py-1 font-normal">SHA256</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="objLoading">
              <td class="py-4 text-center text-gray-400" colspan="6">加载中…</td>
            </tr>
            <tr v-else-if="objFiltered.length === 0">
              <td class="py-4 text-center text-gray-400" colspan="6">
                {{ objItems.length ? '当前页没有匹配的对象' : '该备份没有对象索引' }}
              </td>
            </tr>
            <template v-else>
              <tr v-for="o in objFiltered" :key="o.key" class="border-t">
                <td class="py-1">
                  <Checkbox
                    :checked="objSelectedKeys.includes(String(o.key || ''))"
                    @change="(e: any) => toggleObjKey(String(o.key || ''), Boolean(e?.target?.checked))"
                  />
                </td>
                <td class="py-1 break-all"><code class="text-xs">{{ o.key }}</code></td>
                <td class="py-1 text-xs">{{ formatBytes(o.size || 0) }}</td>
                <td class="py-1 text-xs">
                  <template v-if="o.version_id">
                    <span :title="o.version_id">{{ String(o.version_id).slice(0, 12) }}</span>
                    <Tag v-if="o.is_latest === false" class="ml-1">历史</Tag>
                  </template>
                  <template v-else>-</template>
                </td>
                <td class="py-1 text-xs">{{ formatDateTime(o.last_modified) }}</td>
                <td class="py-1">
                  <code v-if="o.sha256" class="text-xs" :title="o.sha256">
                    {{ String(o.sha256).slice(0, 10) }}…
                  </code>
                  <span v-else>-</span>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-2">
        <span class="text-xs text-gray-500">
          勾选按对象 Key 生效：同一 Key 的全部历史版本会一起恢复，包内按「旧 → 新」串行回放。
        </span>
        <div class="ml-auto flex gap-2">
          <Button :disabled="objSelectedKeys.length === 0" @click="restoreSelected">
            恢复选中对象
          </Button>
          <Button type="primary" @click="restoreAll">整包恢复</Button>
        </div>
      </div>
    </Modal>

    <!-- 恢复参数 -->
    <Modal
      v-model:open="restoreOpen"
      :confirm-loading="restoreRunning"
      cancel-text="取消"
      ok-text="开始恢复"
      title="对象存储恢复"
      :width="640"
      @ok="runRestore"
    >
      <div class="mb-3 rounded bg-gray-50 p-2 text-sm">{{ restoreScopeText }}</div>
      <div class="mb-2">
        <div class="mb-1 text-sm">目标桶</div>
        <Input v-model:value="restoreBucket" placeholder="默认回到原桶（可填新桶做演练）" />
      </div>
      <div class="mb-2">
        <div class="mb-1 text-sm">目标前缀（可选）</div>
        <Input v-model:value="restorePrefix" placeholder="如 restore/2026-09-19，留空表示原路径" />
      </div>
      <div class="mb-2 grid grid-cols-2 gap-3">
        <div>
          <div class="mb-1 text-sm">覆盖策略</div>
          <Select
            v-model:value="restoreOverwrite"
            :options="[
              { label: 'if_newer（目标已存在且一致则跳过，推荐）', value: 'if_newer' },
              { label: 'always（强制覆盖）', value: 'always' },
              { label: 'never（只补缺失对象，不覆盖）', value: 'never' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">并发</div>
          <InputNumber v-model:value="restoreWorkers" :max="64" :min="1" class="w-full" />
        </div>
      </div>
      <div class="flex flex-wrap gap-4">
        <Checkbox v-model:checked="restoreCreateBucket">目标桶不存在时自动创建</Checkbox>
        <Checkbox v-model:checked="restoreApplyDeleted">
          回放删除事件（整包恢复时，把备份期内已删除的对象在目标桶一并删除）
        </Checkbox>
      </div>
      <div v-if="restoreResult" class="mt-3">
        <Alert
          :message="`${restoreResult.success ? '恢复完成' : '恢复失败'}　${restoreResult.message || ''}`"
          :type="restoreResult.success ? 'success' : 'error'"
          show-icon
        />
        <div v-if="restoreResult.stderr" class="mt-1 text-xs text-gray-500">
          {{ String(restoreResult.stderr).slice(0, 300) }}
        </div>
      </div>
    </Modal>
  </PageContainer>
</template>
