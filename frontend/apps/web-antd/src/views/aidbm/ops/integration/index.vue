<script lang="ts" setup>
/**
 * 接口对接中心（旧 /integration）。
 * 4 个标签页：对接任务（CRUD/测试/立即执行/日志）、采集日志（含 silog 对接）、
 * 运行记录、对外能力（Open API 开关/密钥/端点/示例）。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  message,
  Modal,
  Select,
  Switch,
  Table,
  Tabs,
  TabPane,
  Tag,
  Textarea,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import {
  copyText,
  downloadByUrl,
  statusColor,
} from '#/utils/aidbm';

import { failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmOpsIntegration' });

const activeTab = ref('tasks');
const loading = ref(false);
const tasks = ref<any[]>([]);
const stats = reactive<Record<string, any>>({ tasks: 0, enabled: 0, today_logs: 0, alarms: 0 });
const runs = ref<any[]>([]);
const runsLoading = ref(false);

// ---- 任务表单 ----
const taskOpen = ref(false);
const editingId = ref<number | null>(null);
const saving = ref(false);
const testing = ref(false);
const testResult = ref<Record<string, any> | null>(null);
const form = reactive<Record<string, any>>({});

// ---- 测试/结果弹窗 ----
const resultOpen = ref(false);

// ---- 日志 ----
const logTaskId = ref('');
const logLevel = ref('');
const logQ = ref('');
const logAlerted = ref(false);
const logPage = ref(1);
const logSize = 20;
const logTotal = ref(0);
const logs = ref<any[]>([]);
const logsLoading = ref(false);
const logModalOpen = ref(false);
const logModalRows = ref<any[]>([]);
const logModalLoading = ref(false);
const logModalTaskId = ref<number | null>(null);

// ---- 对外能力 ----
const openApi = reactive<Record<string, any>>({
  enabled: false,
  allow_backup: false,
  allow_restore: false,
  has_token: false,
  endpoints: [],
  base_url: '',
});
const openApiLoading = ref(false);
const tokenValue = ref('');
const tokenShown = ref(false);
const pingResult = ref('');

// ---- silog ----
const slg = reactive<Record<string, any>>({
  base_url: '',
  es_endpoint: '',
  index_prefix: '',
  interval_min: 5,
  batch: 2000,
  enabled: false,
  watermark: 0,
});
const slgHint = ref('加载中…');
const slgStats = ref<Record<string, any> | null>(null);
const slgAudit = ref<any[]>([]);
const slgTasks = ref<Record<string, any> | null>(null);
const slgBusy = ref(false);

const taskColumns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '任务名称', key: 'name' },
  { title: '方向', key: 'direction', width: 80 },
  { title: '接口地址', key: 'endpoint' },
  { title: '调度', key: 'schedule', width: 120 },
  { title: '状态', key: 'status', width: 110 },
  { title: '最近执行', key: 'last_run', width: 150 },
  { title: '成功 / 失败', key: 'counts', width: 110 },
  { title: '操作', key: 'actions', width: 300 },
];
const logColumns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '时间', dataIndex: 'ts', key: 'ts', width: 160 },
  { title: '级别', dataIndex: 'level', key: 'level', width: 100 },
  { title: '来源任务', dataIndex: 'task_name', key: 'task_name', width: 150 },
  { title: '来源', dataIndex: 'source', key: 'source', width: 110 },
  { title: '内容', dataIndex: 'message', key: 'message' },
];
const runColumns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '开始时间', dataIndex: 'started_at', key: 'started_at', width: 160 },
  { title: '任务', key: 'task', width: 180 },
  { title: '方向', key: 'direction', width: 80 },
  { title: '结果', key: 'status', width: 80 },
  { title: 'HTTP', dataIndex: 'http_status', key: 'http_status', width: 70 },
  { title: '抓取 / 入库 / 推送', key: 'counts', width: 150 },
  { title: '耗时', key: 'duration', width: 90 },
  { title: '说明', key: 'message' },
];
const endpointColumns = [
  { title: '方法', key: 'method', width: 80 },
  { title: '路径', dataIndex: 'path', key: 'path' },
  { title: '用途', dataIndex: 'desc', key: 'desc' },
];
const logModalColumns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '时间', dataIndex: 'ts', key: 'ts', width: 160 },
  { title: '级别', dataIndex: 'level', key: 'level', width: 90 },
  { title: '来源', dataIndex: 'source', key: 'source', width: 120 },
  { title: '内容', dataIndex: 'message', key: 'message' },
];
const auditColumns = [
  { title: '令牌', key: 'token', width: 140 },
  { title: '次数', dataIndex: 'count', key: 'count', width: 70 },
  { title: '条数/水位', key: 'since', width: 220 },
  { title: '最后拉取', dataIndex: 'created_at', key: 'created_at', width: 160 },
  { title: '客户端', dataIndex: 'client', key: 'client' },
];

const directionOptions = [
  { value: 'pull', label: '主动拉取（平台定时调对端接口取日志）' },
  { value: 'push', label: '主动推送（平台把本平台日志推给对端）' },
];
const authOptions = [
  { value: 'none', label: '无' },
  { value: 'basic', label: 'Basic Auth' },
  { value: 'bearer', label: 'Bearer Token' },
  { value: 'header', label: '自定义请求头' },
];
const scheduleOptions = [
  { value: 'cron', label: 'Cron' },
  { value: 'interval', label: '按间隔' },
  { value: 'manual', label: '仅手动' },
];
const methodOptions = ['GET', 'POST', 'PUT', 'PATCH'].map((v) => ({ value: v, label: v }));
const levelOptions = [
  { value: '', label: '全部级别' },
  { value: 'ERROR', label: 'ERROR' },
  { value: 'WARN', label: 'WARN' },
  { value: 'INFO', label: 'INFO' },
  { value: 'DEBUG', label: 'DEBUG' },
];

function emptyForm(): Record<string, any> {
  return {
    name: '',
    direction: 'pull',
    endpoint: '',
    method: 'GET',
    auth_type: 'none',
    auth_user: '',
    auth_header: 'X-Api-Key',
    auth_secret: '',
    timeout_sec: 20,
    verify_tls: false,
    headers: '{}',
    body: '',
    parse_type: 'json',
    json_path: '$.data.logs[*]',
    field_map: '',
    include_keywords: '',
    exclude_keywords: '',
    alarm_keywords: '',
    max_items: 500,
    schedule_type: 'cron',
    cron: '*/5 * * * *',
    interval_minutes: 5,
    enabled: true,
  };
}

const logPages = computed(() => Math.max(1, Math.ceil(logTotal.value / logSize)));
const isPush = computed(() => form.direction === 'push');
const authNeedsSecret = computed(() => form.auth_type !== 'none');

function showTotal(total: number): string {
  return `共 ${total} 条`;
}

function scheduleText(t: any): string {
  if (t.schedule_type === 'manual') return '仅手动';
  if (t.schedule_type === 'interval') return `每 ${t.interval_minutes || 0} 分钟`;
  return t.cron || '-';
}

function fmtTime(ts: any): string {
  return ts ? String(ts).replace('T', ' ').slice(0, 19) : '-';
}

// ---------------------------------------------------------------------------
// 任务
// ---------------------------------------------------------------------------
async function loadTasks(): Promise<void> {
  loading.value = true;
  try {
    const r = await api.getIntegrationSummary();
    if (failBody(r, '加载对接任务失败')) return;
    tasks.value = Array.isArray(r?.tasks) ? r.tasks : [];
    const st = r?.stats || {};
    stats.tasks = st.tasks ?? tasks.value.length;
    stats.enabled = st.enabled ?? 0;
    stats.today_logs = st.today_logs ?? 0;
    stats.alarms = st.alarms ?? 0;
  } catch (error) {
    toastError(error, '加载对接任务失败');
  } finally {
    loading.value = false;
  }
}

async function loadRuns(): Promise<void> {
  runsLoading.value = true;
  try {
    const r = await api.getIntegrationRuns();
    runs.value = Array.isArray(r?.runs) ? r.runs : [];
  } catch (error) {
    toastError(error, '加载运行记录失败');
  } finally {
    runsLoading.value = false;
  }
}

function openCreate(): void {
  editingId.value = null;
  Object.assign(form, emptyForm());
  testResult.value = null;
  taskOpen.value = true;
}

async function openEdit(row: any): Promise<void> {
  editingId.value = Number(row.id);
  Object.assign(form, emptyForm());
  testResult.value = null;
  try {
    const r = await api.getIntegrationTask(Number(row.id));
    const t = r?.task || row;
    Object.assign(form, {
      name: t.name || '',
      direction: t.direction || 'pull',
      endpoint: t.endpoint || '',
      method: t.method || 'GET',
      auth_type: t.auth_type || 'none',
      auth_user: t.auth_user || '',
      auth_header: t.auth_header || 'X-Api-Key',
      auth_secret: '',
      timeout_sec: t.timeout_sec || 20,
      verify_tls: !!t.verify_tls,
      headers: t.headers || '{}',
      body: t.body || '',
      parse_type: t.parse_type || 'json',
      json_path: t.json_path || '$.data.logs[*]',
      field_map: t.field_map || '',
      include_keywords: t.include_keywords || '',
      exclude_keywords: t.exclude_keywords || '',
      alarm_keywords: t.alarm_keywords || '',
      max_items: t.max_items || 500,
      schedule_type: t.schedule_type || 'cron',
      cron: t.cron || '*/5 * * * *',
      interval_minutes: t.interval_minutes || 5,
      enabled: t.enabled === undefined ? true : !!t.enabled,
    });
  } catch {
    Object.assign(form, emptyForm());
  }
  taskOpen.value = true;
}

function onDirectionChange(): void {
  if (isPush.value) {
    form.json_path = '';
  } else if (!form.json_path) {
    form.json_path = '$.data.logs[*]';
  }
}

function collectForm(): Record<string, any> | null {
  const name = String(form.name || '').trim();
  const endpoint = String(form.endpoint || '').trim();
  if (!name) {
    message.warning('请填写任务名称');
    return null;
  }
  if (!endpoint) {
    message.warning('请填写接口地址');
    return null;
  }
  const payload: Record<string, any> = {
    name,
    direction: form.direction,
    endpoint,
    method: form.method,
    auth_type: form.auth_type,
    auth_user: form.auth_user || '',
    auth_header: form.auth_header || '',
    headers: form.headers || '{}',
    body: form.body || '',
    timeout_sec: Number(form.timeout_sec) || 20,
    verify_tls: form.verify_tls ? 1 : 0,
    parse_type: form.parse_type,
    json_path: form.json_path || '$',
    field_map: form.field_map || '',
    include_keywords: form.include_keywords || '',
    exclude_keywords: form.exclude_keywords || '',
    alarm_keywords: form.alarm_keywords || '',
    max_items: Number(form.max_items) || 500,
    schedule_type: form.schedule_type,
    cron: form.cron || '',
    interval_minutes: Number(form.interval_minutes) || 0,
    enabled: form.enabled ? 1 : 0,
  };
  const secret = String(form.auth_secret || '').trim();
  if (secret) payload.auth_secret = secret;
  return payload;
}

async function testCurrent(): Promise<void> {
  const payload = collectForm();
  if (!payload) return;
  testing.value = true;
  testResult.value = null;
  try {
    const r = await api.testIntegrationTask(payload);
    testResult.value = r || {};
    if (r?.ok) message.success('测试通过');
    else message.warning(r?.error || '测试失败');
  } catch (error) {
    toastError(error, '测试失败');
  } finally {
    testing.value = false;
  }
}

async function saveTask(): Promise<void> {
  const payload = collectForm();
  if (!payload) return;
  saving.value = true;
  try {
    const r =
      editingId.value === null
        ? await api.createIntegrationTask(payload)
        : await api.updateIntegrationTask(editingId.value, payload);
    if (failBody(r, '保存失败')) return;
    message.success(editingId.value === null ? '已创建' : '已保存');
    taskOpen.value = false;
    await loadTasks();
  } catch (error) {
    toastError(error, '保存失败');
  } finally {
    saving.value = false;
  }
}

async function testSaved(row: any): Promise<void> {
  try {
    const r = await api.testIntegrationTask({ id: row.id });
    testResult.value = r || {};
    resultOpen.value = true;
  } catch (error) {
    toastError(error, '测试失败');
  }
}

function runTask(row: any): void {
  Modal.confirm({
    title: '立即执行',
    content: '立即执行一次对接任务（真实请求对端接口）？',
    okText: '执行',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.runIntegrationTask(Number(row.id));
        if (failBody(r, '执行失败')) return;
        message.success(
          r?.direction === 'push'
            ? `推送成功 ${r?.pushed ?? 0} 条`
            : `采集成功：抓取 ${r?.fetched ?? 0} 条，入库 ${r?.inserted ?? 0} 条`,
        );
        await Promise.all([loadTasks(), loadRuns()]);
      } catch (error) {
        toastError(error, '执行失败');
      }
    },
  });
}

function deleteTask(row: any): void {
  Modal.confirm({
    title: '删除对接任务',
    content: `删除对接任务「${row.name}」？采集到的日志也会一并删除。`,
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.deleteIntegrationTask(Number(row.id));
        if (failBody(r, '删除失败')) return;
        message.success('已删除');
        await Promise.all([loadTasks(), loadLogs(1)]);
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

async function openTaskLogs(row: any): Promise<void> {
  logModalTaskId.value = Number(row.id);
  logModalOpen.value = true;
  await reloadModalLogs();
}

async function reloadModalLogs(): Promise<void> {
  if (logModalTaskId.value === null) return;
  logModalLoading.value = true;
  try {
    const r = await api.getIntegrationTaskLogs(logModalTaskId.value, 100);
    logModalRows.value = Array.isArray(r?.logs) ? r.logs : [];
  } catch (error) {
    toastError(error, '加载任务日志失败');
  } finally {
    logModalLoading.value = false;
  }
}

// ---------------------------------------------------------------------------
// 采集日志
// ---------------------------------------------------------------------------
function logParams(): Record<string, any> {
  const params: Record<string, any> = {};
  if (logTaskId.value) params.task_id = logTaskId.value;
  if (logLevel.value) params.level = logLevel.value;
  if (logQ.value.trim()) params.q = logQ.value.trim();
  if (logAlerted.value) params.alerted = '1';
  return params;
}

async function loadLogs(page = 1): Promise<void> {
  logPage.value = page;
  logsLoading.value = true;
  try {
    const params = { ...logParams(), page: logPage.value, size: logSize };
    const r = await api.getIntegrationLogs(params);
    logs.value = Array.isArray(r?.logs) ? r.logs : [];
    logTotal.value = Number(r?.total ?? logs.value.length);
  } catch (error) {
    toastError(error, '加载采集日志失败');
  } finally {
    logsLoading.value = false;
  }
}

function exportLogs(): void {
  downloadByUrl(api.integrationExportUrl(logParams()), 'integration-logs.csv');
}

// ---------------------------------------------------------------------------
// 对外能力
// ---------------------------------------------------------------------------
async function loadOpenApi(): Promise<void> {
  openApiLoading.value = true;
  try {
    const r = await api.getOpenApiConfig();
    if (failBody(r, '加载对外能力配置失败')) return;
    openApi.enabled = !!r?.enabled;
    openApi.allow_backup = !!r?.allow_backup;
    openApi.allow_restore = !!r?.allow_restore;
    openApi.has_token = !!r?.has_token;
    openApi.endpoints = Array.isArray(r?.endpoints) ? r.endpoints : [];
    openApi.base_url = r?.base_url || '';
  } catch (error) {
    toastError(error, '加载对外能力配置失败');
  } finally {
    openApiLoading.value = false;
  }
}

async function saveOpenApi(): Promise<void> {
  try {
    const r = await api.saveOpenApiConfig({
      enabled: !!openApi.enabled,
      allow_backup: !!openApi.allow_backup,
      allow_restore: !!openApi.allow_restore,
    });
    if (failBody(r, '保存失败')) {
      await loadOpenApi();
      return;
    }
    message.success('已保存');
  } catch (error) {
    toastError(error, '保存失败');
    await loadOpenApi();
  }
}

async function genToken(): Promise<void> {
  if (tokenValue.value) {
    message.warning('本次已生成过密钥，请先保存；如需新密钥请刷新页面后再生成');
    return;
  }
  try {
    const r = await api.createApiToken(`对外开放接入 ${new Date().toISOString().slice(0, 16)}`);
    if (failBody(r, '生成失败')) return;
    tokenValue.value = r?.token || '';
    tokenShown.value = true;
    message.success('接入密钥已生成（明文只显示这一次）');
    await loadOpenApi();
  } catch (error) {
    toastError(error, '生成失败');
  }
}

async function copyToken(): Promise<void> {
  if (!tokenValue.value) return;
  const ok = await copyText(tokenValue.value);
  if (ok) message.success('已复制');
  else message.warning('复制失败，请手动复制');
}

async function ping(): Promise<void> {
  pingResult.value = '';
  try {
    const r = await api.pingOpenApi();
    const caps = r?.capabilities || {};
    pingResult.value = `连通正常：平台 ${r?.platform || ''} · 备份${caps.allow_backup ? '开' : '关'} · 恢复${caps.allow_restore ? '开' : '关'}`;
  } catch (error) {
    pingResult.value = `调用失败：${error instanceof Error ? error.message : String(error)}`;
  }
}

const openApiSample = computed(() => {
  const base = `${openApi.base_url || ''}/api`;
  return [
    '# 1) 连通性（确认地址与密钥正确）',
    `curl -s -H "Authorization: Bearer $AIDBM_TOKEN" ${base}/open/v1/ping`,
    '',
    '# 2) 触发一次全量备份（异步，返回 poll 地址）',
    `curl -s -X POST -H "Authorization: Bearer $AIDBM_TOKEN" \\`,
    "     -H 'Content-Type: application/json' \\",
    `     -d '{"task_id": 1280, "backup_type": "full"}' \\`,
    `     ${base}/open/v1/backup`,
    '',
    '# 3) 触发恢复到另一台库（需先开「允许恢复」）',
    `curl -s -X POST -H "Authorization: Bearer $AIDBM_TOKEN" \\`,
    "     -H 'Content-Type: application/json' \\",
    `     -d '{"record_id": 714, "target_db": "orders_restore", "target_host_id": 2}' \\`,
    `     ${base}/open/v1/restore`,
  ].join('\n');
});

// ---------------------------------------------------------------------------
// silog
// ---------------------------------------------------------------------------
async function refreshSilogData(): Promise<void> {
  try {
    const [stats, audit, tasksR] = await Promise.all([
      api.getSilogStats(24).catch(() => null),
      api.getSilogPullAudit(20).catch(() => null),
      api.getSilogTasks().catch(() => null),
    ]);
    slgStats.value = stats && stats.ok !== false ? stats : null;
    slgAudit.value = Array.isArray(audit?.items) ? audit.items : [];
    slgTasks.value = tasksR || null;
  } catch {
    // 忽略
  }
}

async function loadSilog(): Promise<void> {
  try {
    const c = await api.getSilogConfig();
    slg.base_url = c?.base_url || c?.endpoint || '';
    slg.es_endpoint = c?.es_endpoint || '';
    slg.index_prefix = c?.index_prefix || '';
    slg.interval_min = c?.interval_min ?? 5;
    slg.batch = c?.batch ?? 2000;
    slg.enabled = !!c?.enabled;
    slg.watermark = c?.watermark ?? 0;
  } catch {
    // 未配置时忽略
  }
  slgHint.value = '正在连接 silog…';
  try {
    const r = await api.silogProbe();
    if (r?.ok) {
      const si = r.silog || {};
      const count = (si.aidbm_tasks || []).length;
      slgHint.value = `已连接 SILOG：${r.base_url || ''}${count ? ` · 已配 ${count} 个采集任务，累计入库 ${si.aidbm_collected ?? 0} 行${si.pulling ? '（正在拉取）' : '（已停用）'}` : ' · SILOG 里还没有指向本平台的 HTTP 采集任务'}`;
    } else {
      slgHint.value = `连不上分析存储：${r?.error || ''}`;
    }
  } catch (error) {
    slgHint.value = `自检失败：${error instanceof Error ? error.message : String(error)}`;
  }
  await refreshSilogData();
}

async function saveSilog(): Promise<void> {
  slgBusy.value = true;
  try {
    const r = await api.saveSilogConfig({
      base_url: slg.base_url || '',
      es_endpoint: slg.es_endpoint || '',
      index_prefix: slg.index_prefix || '',
      interval_min: Number(slg.interval_min) || 5,
      batch: Number(slg.batch) || 2000,
      enabled: !!slg.enabled,
    });
    if (failBody(r, '保存失败')) return;
    message.success('silog 配置已保存');
    await loadSilog();
  } catch (error) {
    toastError(error, '保存失败');
  } finally {
    slgBusy.value = false;
  }
}

async function silogShipNow(): Promise<void> {
  slgBusy.value = true;
  try {
    const r = await api.silogShip();
    if (r?.ok) message.success(r.message || '外送完成');
    else message.error(r?.error || '外送失败');
    await loadSilog();
  } catch (error) {
    toastError(error, '外送失败');
  } finally {
    slgBusy.value = false;
  }
}

function silogBackfill(): void {
  Modal.confirm({
    title: '历史回补',
    content: '历史回补会连续推送若干批日志，可能较慢。继续？',
    okText: '继续',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.silogBackfill();
        if (r?.ok) message.success(r.message || '回补完成');
        else message.error(r?.error || '回补失败');
        await loadSilog();
      } catch (error) {
        toastError(error, '回补失败');
      }
    },
  });
}

function onTabChange(key: string): void {
  if (key === 'logs') void loadLogs(1);
  else if (key === 'runs') void loadRuns();
  else if (key === 'openapi') void loadOpenApi();
}

function handleTabChange(key: unknown): void {
  onTabChange(String(key));
}

async function refreshAll(): Promise<void> {
  await loadTasks();
  await loadRuns();
  await loadLogs(1);
  await loadSilog();
}

onMounted(async () => {
  await loadTasks();
  await loadOpenApi();
  await loadLogs(1);
  await loadSilog();
});
</script>

<template>
  <PageContainer
    title="接口对接中心"
    subtitle="平台主动拉取或推送日志，支持任意 HTTP(S) 接口；JSONPath 提取、关键字过滤、告警命中，保存前可先测试"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button @click="refreshAll">刷新</Button>
        <Button type="primary" @click="openCreate">新建对接任务</Button>
      </div>
    </template>

    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-4">
      <Card size="small">
        <div class="text-xs text-gray-500">对接任务</div>
        <div class="mt-1 text-2xl font-semibold">{{ stats.tasks }}</div>
      </Card>
      <Card size="small">
        <div class="text-xs text-gray-500">已启用</div>
        <div class="mt-1 text-2xl font-semibold text-green-600">{{ stats.enabled }}</div>
      </Card>
      <Card size="small">
        <div class="text-xs text-gray-500">今日采集条数</div>
        <div class="mt-1 text-2xl font-semibold">{{ stats.today_logs }}</div>
      </Card>
      <Card size="small">
        <div class="text-xs text-gray-500">累计告警命中</div>
        <div class="mt-1 text-2xl font-semibold text-red-600">{{ stats.alarms }}</div>
      </Card>
    </div>

    <Tabs v-model:activeKey="activeTab" @change="handleTabChange">
      <TabPane key="tasks" tab="对接任务">
        <Card size="small">
          <Table
            :columns="taskColumns"
            :data-source="tasks"
            :loading="loading"
            :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
            :scroll="tasks.length ? { x: 1400 } : undefined"
            row-key="id"
            size="small"
          >
            <template #bodyCell="{ column, record, index }">
              <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
              <template v-else-if="column.key === 'name'">
                <div class="font-semibold">{{ record.name }}</div>
                <div v-if="record.last_error" class="text-xs text-red-500">
                  {{ record.last_error }}
                </div>
              </template>
              <template v-else-if="column.key === 'direction'">
                <Tag :color="record.direction === 'push' ? 'warning' : 'blue'">
                  {{ record.direction === 'push' ? '推送' : '拉取' }}
                </Tag>
              </template>
              <template v-else-if="column.key === 'endpoint'">
                <span class="text-xs break-all">{{ record.endpoint }}</span>
              </template>
              <template v-else-if="column.key === 'schedule'">
                {{ scheduleText(record) }}
              </template>
              <template v-else-if="column.key === 'status'">
                <Tag
                  :color="
                    record.last_status === 'success'
                      ? 'success'
                      : record.last_status === 'failed'
                        ? 'error'
                        : 'default'
                  "
                >
                  {{
                    record.last_status === 'success'
                      ? '正常'
                      : record.last_status === 'failed'
                        ? '失败'
                        : '未运行'
                  }}
                </Tag>
                <Tag v-if="!record.enabled">停用</Tag>
              </template>
              <template v-else-if="column.key === 'last_run'">
                <div class="text-xs">{{ fmtTime(record.last_run_at) }}</div>
                <div v-if="record.direction === 'pull'" class="text-xs text-gray-500">
                  抓 {{ record.last_fetched ?? 0 }} / 入库 {{ record.last_accepted ?? 0 }}
                </div>
              </template>
              <template v-else-if="column.key === 'counts'">
                <span class="text-green-600">{{ record.success_count ?? 0 }}</span>
                /
                <span class="text-red-600">{{ record.fail_count ?? 0 }}</span>
              </template>
              <template v-else-if="column.key === 'actions'">
                <div class="flex flex-wrap gap-1">
                  <Button size="small" @click="openEdit(record)">编辑</Button>
                  <Button size="small" @click="testSaved(record)">测试</Button>
                  <Button size="small" @click="runTask(record)">立即执行</Button>
                  <Button size="small" @click="openTaskLogs(record)">日志</Button>
                  <Button size="small" danger @click="deleteTask(record)">删除</Button>
                </div>
              </template>
            </template>
          </Table>
        </Card>
      </TabPane>

      <TabPane key="logs" tab="采集日志">
        <Card size="small" class="mb-3" title="silog 日志分析对接">
          <template #extra>
            <div class="flex flex-wrap gap-2">
              <Button :loading="slgBusy" @click="loadSilog">连通自检</Button>
              <Button :loading="slgBusy" @click="silogShipNow">立即外送</Button>
              <Button :loading="slgBusy" @click="silogBackfill">历史回补</Button>
              <Button @click="downloadByUrl('/api/silog/collector', 'silog-collector')">采集器脚本</Button>
            </div>
          </template>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-6">
            <div class="md:col-span-2">
              <div class="mb-1 text-xs text-gray-500">SILOG 地址</div>
              <Input v-model:value="slg.base_url" placeholder="http://192.168.220.133:9993" />
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">外送存储（可选）</div>
              <Input v-model:value="slg.es_endpoint" placeholder="http://IP:9200" />
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">索引前缀</div>
              <Input v-model:value="slg.index_prefix" placeholder="aidbm-logs" />
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">间隔(分)</div>
              <InputNumber v-model:value="slg.interval_min" :min="1" :max="1440" class="w-full" />
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">批次</div>
              <InputNumber v-model:value="slg.batch" :min="1" :max="10000" class="w-full" />
            </div>
          </div>
          <div class="mt-2 flex flex-wrap items-center gap-3">
            <label class="flex items-center gap-2 text-xs">
              <Switch v-model:checked="slg.enabled" size="small" /> 开启自动外送
            </label>
            <Button type="primary" :loading="slgBusy" @click="saveSilog">保存配置</Button>
            <span class="text-xs text-gray-500">{{ slgHint }}</span>
          </div>
          <div v-if="slgStats" class="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
            <Card size="small">
              <div class="text-xs text-gray-500">近 24h 日志</div>
              <div class="text-lg font-semibold">{{ slgStats.total ?? 0 }}</div>
            </Card>
            <Card size="small">
              <div class="text-xs text-gray-500">ERROR</div>
              <div class="text-lg font-semibold text-red-600">
                {{ (slgStats.levels || []).find((x: any) => x.level === 'ERROR')?.count ?? 0 }}
              </div>
            </Card>
            <Card size="small">
              <div class="text-xs text-gray-500">来源数</div>
              <div class="text-lg font-semibold">{{ (slgStats.sources || []).length }}</div>
            </Card>
            <Card size="small">
              <div class="text-xs text-gray-500">趋势点</div>
              <div class="text-lg font-semibold">{{ (slgStats.trend || []).length }}</div>
            </Card>
          </div>
          <div v-if="slgStats" class="mt-2 grid grid-cols-1 gap-3 md:grid-cols-2">
            <div class="text-xs">
              <div class="mb-1 font-semibold">按级别</div>
              <div v-for="lv in slgStats.levels || []" :key="lv.level" class="mb-1 flex items-center gap-2">
                <Tag>{{ lv.level }}</Tag>
                <div class="h-2 flex-1 overflow-hidden rounded bg-gray-200">
                  <div
                    class="h-full bg-primary"
                    :style="{ width: `${slgStats.total ? Math.round((lv.count * 100) / slgStats.total) : 0}%` }"
                  ></div>
                </div>
                <span>{{ lv.count }}</span>
              </div>
            </div>
            <div class="text-xs">
              <div class="mb-1 font-semibold">Top 来源</div>
              <div v-for="src in (slgStats.sources || []).slice(0, 6)" :key="src.source" class="flex justify-between">
                <span>{{ src.source }}</span>
                <span class="text-gray-500">{{ src.count }}</span>
              </div>
            </div>
          </div>
          <div v-if="slgStats" class="mt-2 text-xs">
            <div class="mb-1 font-semibold">silog 侧最近日志</div>
            <Table
              :columns="[
                { title: '时间', key: 'ts', width: 150 },
                { title: '级别', key: 'level', width: 80 },
                { title: '内容', key: 'message' },
              ]"
              :data-source="(slgStats.recent || []).slice(0, 10)"
              :pagination="false"
              row-key="ts"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'ts'">{{ fmtTime(record.ts) }}</template>
                <template v-else-if="column.key === 'level'">{{ record.level }}</template>
                <template v-else-if="column.key === 'message'">{{ record.message }}</template>
              </template>
            </Table>
          </div>
          <div class="mt-2 text-xs">
            <div class="mb-1 font-semibold">silog 侧采集任务</div>
            <div v-if="slgTasks?.ok">
              <div v-for="t in slgTasks.aidbm_tasks || []" :key="t.id" class="mb-1 flex flex-wrap items-center gap-2">
                <span>任务 {{ t.id }} · {{ t.task_name }}</span>
                <code class="text-xs">{{ t.http_url }}</code>
                <Tag :color="Number(t.total_collect_lines || 0) > 0 ? 'success' : 'default'">
                  已入库 {{ t.total_collect_lines ?? 0 }} 行
                </Tag>
              </div>
              <div v-if="!(slgTasks.aidbm_tasks || []).length" class="text-gray-500">
                silog 侧还没有指向 AIDBM 的 HTTP 采集任务
              </div>
            </div>
            <div v-else class="text-gray-500">silog 服务未就绪或未配置</div>
          </div>
          <details class="mt-2 text-xs">
            <summary class="cursor-pointer text-gray-500">谁在拉取 AIDBM 日志</summary>
            <Table
              class="mt-1"
              :columns="auditColumns"
              :data-source="slgAudit"
              :pagination="false"
              row-key="created_at"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'token'">
                  {{ record.token_name || record.token_id }}
                </template>
                <template v-else-if="column.key === 'since'">
                  <span class="text-xs">{{ record.since || '' }} → {{ record.next_since || '' }}</span>
                </template>
              </template>
            </Table>
          </details>
        </Card>

        <Card size="small" class="mb-3">
          <div class="flex flex-wrap items-center gap-2">
            <Select
              v-model:value="logTaskId"
              :options="[
                { label: '全部任务', value: '' },
                ...tasks.map((t) => ({ label: t.name, value: String(t.id) })),
              ]"
              class="w-52"
              @change="loadLogs(1)"
            />
            <Select v-model:value="logLevel" :options="levelOptions" class="w-32" @change="loadLogs(1)" />
            <Input
              v-model:value="logQ"
              placeholder="关键字（内容 / 来源）"
              class="w-52"
              @press-enter="loadLogs(1)"
            />
            <label class="flex items-center gap-2 text-xs">
              <Switch v-model:checked="logAlerted" size="small" @change="loadLogs(1)" /> 仅告警命中
            </label>
            <Button @click="loadLogs(1)">查询</Button>
            <Button @click="exportLogs">导出 CSV</Button>
          </div>
        </Card>
        <Card size="small">
          <Table
            :columns="logColumns"
            :data-source="logs"
            :loading="logsLoading"
            :pagination="false"
            :scroll="logs.length ? { x: 1100 } : undefined"
            row-key="ts"
            size="small"
          >
            <template #bodyCell="{ column, record, index }">
              <template v-if="column.key === 'idx'">{{ (logPage - 1) * logSize + index + 1 }}</template>
              <template v-else-if="column.key === 'ts'">{{ fmtTime(record.ts) }}</template>
              <template v-else-if="column.key === 'level'">
                <Tag :color="statusColor(String(record.level || '').toLowerCase())">
                  {{ String(record.level || '').toUpperCase() || '-' }}
                </Tag>
                <Tag v-if="record.alerted" color="error">告警</Tag>
              </template>
              <template v-else-if="column.key === 'message'">
                <span class="text-xs break-all">{{ record.message }}</span>
              </template>
            </template>
          </Table>
          <div class="mt-2 flex items-center gap-2">
            <Button size="small" :disabled="logPage <= 1" @click="loadLogs(logPage - 1)">上一页</Button>
            <span class="text-xs">
              第 {{ logPage }} / {{ logPages }} 页 · 共 {{ logTotal }} 条
            </span>
            <Button size="small" :disabled="logPage >= logPages" @click="loadLogs(logPage + 1)">下一页</Button>
          </div>
        </Card>
      </TabPane>

      <TabPane key="runs" tab="运行记录">
        <Card size="small">
          <Table
            :columns="runColumns"
            :data-source="runs"
            :loading="runsLoading"
            :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
            :scroll="runs.length ? { x: 1200 } : undefined"
            row-key="started_at"
            size="small"
          >
            <template #bodyCell="{ column, record, index }">
              <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
              <template v-else-if="column.key === 'started_at'">{{ fmtTime(record.started_at) }}</template>
              <template v-else-if="column.key === 'task'">
                {{ record.task_name || `任务 ${record.task_id}` }}
              </template>
              <template v-else-if="column.key === 'direction'">
                {{ record.direction === 'push' ? '推送' : '拉取' }}
              </template>
              <template v-else-if="column.key === 'status'">
                <Tag :color="record.status === 'success' ? 'success' : 'error'">
                  {{ record.status === 'success' ? '成功' : '失败' }}
                </Tag>
              </template>
              <template v-else-if="column.key === 'counts'">
                {{ record.fetched ?? 0 }} / {{ record.accepted ?? 0 }} / {{ record.pushed ?? 0 }}
              </template>
              <template v-else-if="column.key === 'duration'">
                {{ record.duration_ms ?? 0 }} ms
              </template>
              <template v-else-if="column.key === 'message'">
                <span class="text-xs break-all">{{ record.message }}</span>
              </template>
            </template>
          </Table>
        </Card>
      </TabPane>

      <TabPane key="openapi" tab="对外能力（备份 / 恢复）">
        <Alert
          class="mb-3"
          type="info"
          show-icon
          message="第三方只需一个地址加一个请求头（Authorization: Bearer 接入密钥）即可调用备份/恢复，无需签名算法与 AppKey/Secret 配对。"
        />
        <div class="grid grid-cols-1 gap-3 xl:grid-cols-12">
          <Card size="small" class="xl:col-span-5" :loading="openApiLoading" title="能力开关与接入密钥">
            <div class="flex flex-col gap-3">
              <label class="flex items-center gap-2 text-sm">
                <Switch v-model:checked="openApi.enabled" @change="saveOpenApi" /> 启用对外接口
              </label>
              <label class="flex items-center gap-2 text-sm">
                <Switch v-model:checked="openApi.allow_backup" @change="saveOpenApi" /> 允许第三方触发备份
              </label>
              <label class="flex items-center gap-2 text-sm">
                <Switch v-model:checked="openApi.allow_restore" @change="saveOpenApi" /> 允许第三方触发恢复
              </label>
              <div class="text-xs text-gray-500">默认关闭：恢复会覆盖目标库，确认清楚后再开。</div>
              <div class="flex flex-wrap items-center gap-2">
                <Button @click="genToken">一键生成</Button>
                <Button @click="ping">试一下</Button>
                <span class="text-xs text-gray-500">
                  {{ openApi.has_token ? '已存在接入密钥（如需更换请重新生成）' : '还没有密钥，点「一键生成」' }}
                </span>
              </div>
              <div v-if="tokenShown" class="rounded border border-amber-300 bg-amber-50 p-2">
                <div class="mb-1 text-xs text-amber-700">
                  密钥明文只显示这一次，请立即复制保存（平台只存哈希）。
                </div>
                <div class="flex gap-2">
                  <Input :value="tokenValue" readonly class="font-mono" />
                  <Button @click="copyToken">复制</Button>
                </div>
              </div>
              <div v-if="pingResult" class="text-xs">{{ pingResult }}</div>
            </div>
          </Card>
          <Card size="small" class="xl:col-span-7" title="端点速查与接入示例">
            <Table
              :columns="endpointColumns"
              :data-source="openApi.endpoints"
              :pagination="false"
              row-key="path"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'method'">
                  <Tag :color="record.method === 'GET' ? 'default' : 'blue'">{{ record.method }}</Tag>
                </template>
                <template v-else-if="column.key === 'path'">
                  <code class="text-xs">{{ record.path }}</code>
                </template>
              </template>
            </Table>
            <pre class="mt-3 overflow-auto rounded bg-gray-100 p-3 text-xs dark:bg-gray-800">{{ openApiSample }}</pre>
          </Card>
        </div>
      </TabPane>
    </Tabs>

    <Modal
      v-model:open="taskOpen"
      :confirm-loading="saving"
      :title="editingId === null ? '新建对接任务' : '编辑对接任务'"
      width="960px"
      :footer="null"
    >
      <div class="grid max-h-[70vh] grid-cols-1 gap-3 overflow-auto pr-1 md:grid-cols-4">
        <div class="md:col-span-3">
          <div class="mb-1 text-xs text-gray-500">任务名称 *</div>
          <Input v-model:value="form.name" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">对接方向</div>
          <Select v-model:value="form.direction" :options="directionOptions" class="w-full" @change="onDirectionChange" />
        </div>
        <div class="md:col-span-4">
          <div class="mb-1 text-xs text-gray-500">接口地址 *</div>
          <Input v-model:value="form.endpoint" placeholder="http://10.55.144.233:8080/api/v1/logs" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">请求方法</div>
          <Select v-model:value="form.method" :options="methodOptions" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">认证类型</div>
          <Select v-model:value="form.auth_type" :options="authOptions" class="w-full" />
        </div>
        <div v-if="form.auth_type === 'basic'">
          <div class="mb-1 text-xs text-gray-500">用户名</div>
          <Input v-model:value="form.auth_user" />
        </div>
        <div v-if="form.auth_type === 'header'">
          <div class="mb-1 text-xs text-gray-500">请求头名称</div>
          <Input v-model:value="form.auth_header" placeholder="X-Api-Key" />
        </div>
        <div v-if="authNeedsSecret">
          <div class="mb-1 text-xs text-gray-500">密码 / Token（留空沿用已存）</div>
          <Input v-model:value="form.auth_secret" type="password" autocomplete="new-password" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">超时（秒）</div>
          <InputNumber v-model:value="form.timeout_sec" :min="1" :max="300" class="w-full" />
        </div>
        <div class="flex items-end pb-1">
          <label class="flex items-center gap-2 text-xs">
            <Switch v-model:checked="form.verify_tls" size="small" /> 校验 TLS 证书
          </label>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">请求头（JSON）</div>
          <Input v-model:value="form.headers" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">请求体（POST/PUT 时生效）</div>
          <Textarea v-model:value="form.body" :rows="2" placeholder="留空自动发送 JSON；可用 logs / since / limit 占位符" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">解析类型</div>
          <Select
            v-model:value="form.parse_type"
            :options="[
              { label: 'JSON', value: 'json' },
              { label: 'text（逐行）', value: 'text' },
            ]"
            class="w-full"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">JSONPath 提取路径</div>
          <Input v-model:value="form.json_path" placeholder="$.data.logs[*]" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">字段映射（JSON，可留空）</div>
          <Input v-model:value="form.field_map" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">包含关键字（逗号分隔）</div>
          <Input v-model:value="form.include_keywords" placeholder="ERROR,WARN" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">排除关键字（逗号分隔）</div>
          <Input v-model:value="form.exclude_keywords" placeholder="DEBUG,INFO" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">告警关键字（逗号分隔）</div>
          <Input v-model:value="form.alarm_keywords" placeholder="error,timeout,失败" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">单次最多条数</div>
          <InputNumber v-model:value="form.max_items" :min="1" :max="5000" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">调度方式</div>
          <Select v-model:value="form.schedule_type" :options="scheduleOptions" class="w-full" />
        </div>
        <div v-if="form.schedule_type === 'cron'">
          <div class="mb-1 text-xs text-gray-500">Cron 表达式</div>
          <Input v-model:value="form.cron" />
        </div>
        <div v-if="form.schedule_type === 'interval'">
          <div class="mb-1 text-xs text-gray-500">间隔（分钟）</div>
          <InputNumber v-model:value="form.interval_minutes" :min="1" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">任务状态</div>
          <div class="flex h-8 items-center">
            <Switch v-model:checked="form.enabled" />
            <span class="ml-2 text-xs text-gray-500">{{ form.enabled ? '启用' : '停用' }}</span>
          </div>
        </div>
      </div>

      <div class="mt-3 flex flex-wrap gap-2">
        <Button :loading="testing" @click="testCurrent">测试（不保存）</Button>
        <Button type="primary" :loading="saving" @click="saveTask">保存任务</Button>
        <Button @click="taskOpen = false">取消</Button>
      </div>

      <div v-if="testResult" class="mt-3">
        <Alert
          :type="testResult.ok ? 'success' : 'error'"
          show-icon
          :message="`${testResult.ok ? '测试通过' : '测试失败'}`"
        >
          <template #description>
            <div class="text-xs">
              <span v-if="testResult.http_status">HTTP {{ testResult.http_status }} · </span>
              <span v-if="testResult.duration_ms != null">{{ testResult.duration_ms }} ms · </span>
              <span v-if="testResult.fetched != null">解析 {{ testResult.fetched }} 条 · </span>
              <span v-if="testResult.matched != null">过滤后 {{ testResult.matched }} 条 · </span>
              <span v-if="testResult.alarm_hits">告警命中 {{ testResult.alarm_hits }} 条 · </span>
              <span v-if="testResult.pushed != null && testResult.direction === 'push'">推送 {{ testResult.pushed }} 条</span>
            </div>
            <div v-if="testResult.error" class="mt-1 text-xs text-red-600">{{ testResult.error }}</div>
            <div v-if="testResult.hint" class="mt-1 text-xs text-gray-500">{{ testResult.hint }}</div>
            <div v-if="testResult.url" class="mt-1 text-xs break-all text-gray-500">
              实际请求：{{ testResult.url }}
            </div>
          </template>
        </Alert>
        <Table
          v-if="(testResult.samples || []).length"
          class="mt-2"
          :columns="[
            { title: '时间', key: 'ts', width: 160 },
            { title: '级别', key: 'level', width: 80 },
            { title: '来源', key: 'source', width: 120 },
            { title: '内容', key: 'message' },
          ]"
          :data-source="testResult.samples"
          :pagination="false"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'ts'">{{ fmtTime(record.ts) }}</template>
            <template v-else-if="column.key === 'message'">{{ record.message }}</template>
          </template>
        </Table>
      </div>
    </Modal>

    <Modal v-model:open="resultOpen" title="接口测试结果" :footer="null" width="820px">
      <Alert
        :type="testResult?.ok ? 'success' : 'error'"
        show-icon
        :message="testResult?.ok ? `测试通过（${testResult?.http_status ?? '-'} / ${testResult?.duration_ms ?? '-'} ms）` : `测试失败：${testResult?.error || '未知错误'}`"
      />
      <pre v-if="testResult?.raw_preview" class="mt-2 max-h-80 overflow-auto rounded bg-gray-100 p-2 text-xs dark:bg-gray-800">{{ testResult.raw_preview }}</pre>
    </Modal>

    <Modal v-model:open="logModalOpen" title="采集日志" :footer="null" width="900px">
      <div class="mb-2">
        <Button @click="reloadModalLogs">刷新</Button>
      </div>
      <Table
        :columns="logModalColumns"
        :data-source="logModalRows"
        :loading="logModalLoading"
        :pagination="false"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'ts'">{{ fmtTime(record.ts) }}</template>
          <template v-else-if="column.key === 'level'">{{ record.level }}</template>
          <template v-else-if="column.key === 'message'">
            <span class="text-xs break-all">{{ record.message }}</span>
          </template>
        </template>
      </Table>
    </Modal>
  </PageContainer>
</template>
