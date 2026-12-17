<script lang="ts" setup>
/**
 * /sync — 数据同步（sync.js 迁移版）。
 * 任务列表 + 新建/编辑（连接配置 / 字段映射 / 调度）+ 预检/校验/运行/停止/详情。
 * 后端：/api/sync-tasks/*（{success, data} 信封）。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Select,
  Space,
  Table,
  TabPane,
  Tabs,
  Tag,
  Textarea,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  asObject,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { tablePagination, useMetaDisplay } from '../_shared';

defineOptions({ name: 'AidbmDrSync' });

const { loadMeta, meta, typeLabel } = useMetaDisplay();

const MODES = [
  { label: '数据迁移（一次性全量）', value: 'full' },
  { label: '全量+增量追平（一次性不停机）', value: 'full_incremental' },
  { label: '数据同步（周期增量）', value: 'incremental' },
  { label: '数据同步（实时 CDC）', value: 'realtime' },
];
const SAVE_MODES = [
  { label: '追加写入', value: 'append' },
  { label: '覆盖写入', value: 'overwrite' },
  { label: '更新插入', value: 'upsert' },
  { label: '表不存在则创建', value: 'create_if_not_exists' },
];
const IDE_OPTIONS = [
  { label: '保持原样', value: 'origin' },
  { label: '全大写', value: 'upper' },
  { label: '全小写', value: 'lower' },
  { label: '驼峰', value: 'camel' },
  { label: '下划线', value: 'underscore' },
];

const tasks = ref<any[]>([]);
const loading = ref(false);
const page = ref(1);
let listPollTimer: ReturnType<typeof setTimeout> | null = null;
let detailTimer: ReturnType<typeof setInterval> | null = null;

const columns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '任务名称', dataIndex: 'name', key: 'name', width: 170 },
  { title: '源 → 目标', key: 'link', width: 200 },
  { title: '表映射', key: 'tables', width: 180 },
  { title: '同步/写入模式', key: 'mode', width: 150 },
  { title: '状态', key: 'status', width: 110 },
  { title: '创建时间', key: 'created_at', width: 150 },
  { title: '上次运行', key: 'last_run_at', width: 150 },
  { title: '消息', key: 'message', width: 200 },
  { title: '操作', key: 'actions', fixed: 'right', width: 300 },
];
const pagination = computed(() => ({
  ...tablePagination(13),
  current: page.value,
  total: tasks.value.length,
  onChange: (p: number) => {
    page.value = p;
  },
}));

async function loadTasks(silent = false) {
  if (!silent) loading.value = true;
  try {
    const res = await drApi.listSyncTasks();
    if (isApiError(res)) {
      if (!silent) message.error(getApiErrorText(res));
      tasks.value = [];
    } else {
      tasks.value = asList(res);
    }
  } catch (e) {
    if (!silent) message.error(getErrorMessage(e));
  } finally {
    if (!silent) loading.value = false;
  }
  const running = tasks.value.some(
    (t) =>
      (t.status || t.last_status) === 'running' ||
      (t.sync_mode === 'realtime' && t.rt_running),
  );
  if (listPollTimer) clearTimeout(listPollTimer);
  if (running) {
    listPollTimer = setTimeout(() => {
      void loadTasks(true);
    }, 3000);
  }
}

function statusText(t: any): [string, string] {
  if (t.sync_mode === 'realtime' && t.rt_running) return ['processing', '实时运行中'];
  const s = t.status === 'running' ? 'running' : t.last_status || t.status;
  if (s === 'running') return ['processing', '运行中'];
  if (s === 'success') return ['success', '成功'];
  if (s === 'failed') return ['error', '失败'];
  return ['default', s || '未运行'];
}

// ---------------- 表单 ----------------
const modalOpen = ref(false);
const modalSaving = ref(false);
const activeTab = ref('conn');
const currentTaskId = ref<number | null>(null);

const form = reactive<any>({
  batch_size: 1000,
  column_mapping: [],
  cron_expr: '',
  enabled: 1,
  error_threshold: 0,
  exclude_tables: '',
  field_ide: 'origin',
  flink_config: '',
  full_db_migrate: false,
  incremental_column: '',
  incremental_value: '',
  interval_minutes: null,
  name: '',
  parallel_tables: 1,
  precheck_sample_rows: 20,
  save_mode: 'append',
  schedule_type: 'none',
  source_table: '',
  source_task_id: null,
  source_type: 'manual',
  source_where: '',
  src_db_name: '',
  src_db_type: 'mysql',
  src_host: '',
  src_password: '',
  src_port: 3306,
  src_schema: 'public',
  src_username: '',
  sync_mode: 'full',
  target_table: '',
  tgt_db_name: '',
  tgt_db_type: 'mysql',
  tgt_host: '',
  tgt_password: '',
  tgt_port: 3306,
  tgt_schema: 'public',
  tgt_username: '',
  validate_before_run: false,
  verify_after_run: false,
});

const typeOptions = computed(() => {
  const types: string[] = (meta.value?.sync_types as string[]) || [];
  return types.map((t) => ({ label: typeLabel(t), value: t }));
});
const DEFAULT_PORTS: Record<string, number> = {
  dameng: 5236,
  kingbase: 54321,
  mariadb: 3306,
  mysql: 3306,
  oracle: 1521,
  postgresql: 5432,
  sqlserver: 1433,
};
function defaultPort(t: string) {
  const m = (meta.value?.default_ports as Record<string, number>) || {};
  return m[t] ?? DEFAULT_PORTS[t] ?? 3306;
}
let srcPrevType = '';
let tgtPrevType = '';
function applyPort(target: 'src' | 'tgt') {
  const type = String(form[`${target}_db_type`] || '');
  const prev = target === 'src' ? srcPrevType : tgtPrevType;
  const cur = String(form[`${target}_port`] ?? '').trim();
  const prevDefault = prev ? String(defaultPort(prev)) : '';
  if (!cur || (prevDefault && cur === prevDefault)) {
    form[`${target}_port`] = defaultPort(type);
  }
  if (target === 'src') srcPrevType = type;
  else tgtPrevType = type;
}
function schemaNeeded(t: string) {
  return ['kingbase', 'oracle', 'postgresql'].includes(t);
}
const saveModeOptions = computed(() =>
  SAVE_MODES.map((o) => ({
    ...o,
    disabled:
      o.value === 'overwrite' &&
      !['full', 'full_incremental'].includes(String(form.sync_mode)),
  })),
);
function onSyncModeChange() {
  if (
    !['full', 'full_incremental'].includes(String(form.sync_mode)) &&
    form.save_mode === 'overwrite'
  ) {
    form.save_mode = 'upsert';
  }
}

function resetForm() {
  Object.assign(form, {
    batch_size: 1000,
    column_mapping: [],
    cron_expr: '',
    enabled: 1,
    error_threshold: 0,
    exclude_tables: '',
    field_ide: 'origin',
    flink_config: '',
    full_db_migrate: false,
    incremental_column: '',
    incremental_value: '',
    interval_minutes: null,
    name: '',
    parallel_tables: 1,
    precheck_sample_rows: 20,
    save_mode: 'append',
    schedule_type: 'none',
    source_table: '',
    source_task_id: null,
    source_type: 'manual',
    source_where: '',
    src_db_name: '',
    src_db_type: 'mysql',
    src_host: '',
    src_password: '',
    src_port: 3306,
    src_schema: 'public',
    src_username: '',
    sync_mode: 'full',
    target_table: '',
    tgt_db_name: '',
    tgt_db_type: 'mysql',
    tgt_host: '',
    tgt_password: '',
    tgt_port: 3306,
    tgt_schema: 'public',
    tgt_username: '',
    validate_before_run: false,
    verify_after_run: false,
  });
  currentTaskId.value = null;
  srcPrevType = '';
  tgtPrevType = '';
  srcColumns.value = [];
  tgtColumns.value = [];
  mapping.value = [];
  selectedSource.value = null;
  selectedTarget.value = null;
}

function fillForm(t: any) {
  currentTaskId.value = t.id;
  Object.assign(form, {
    batch_size: t.batch_size || 1000,
    column_mapping: (t.column_mapping || []).slice(),
    cron_expr: t.cron_expr || '',
    enabled: 1,
    error_threshold: t.error_threshold || 0,
    exclude_tables: (t.exclude_tables || []).join(', '),
    field_ide: t.field_ide || 'origin',
    full_db_migrate: !!t.full_db_migrate,
    incremental_column: t.incremental_column || '',
    incremental_value: t.incremental_value || '',
    interval_minutes: t.interval_minutes ?? null,
    name: t.name || '',
    parallel_tables: String(t.parallel_tables || 1),
    precheck_sample_rows:
      t.precheck_sample_rows === null || t.precheck_sample_rows === undefined
        ? 20
        : t.precheck_sample_rows,
    save_mode: t.save_mode || 'append',
    schedule_type: t.schedule_type || 'none',
    source_table: t.source_table || '',
    source_task_id: t.source_task_id || null,
    source_type: t.source_type || 'manual',
    source_where: t.source_where || '',
    src_db_name: t.src_db_name || '',
    src_db_type: t.src_db_type || 'mysql',
    src_host: t.src_host || '',
    src_password: t.src_password || '',
    src_port: Number(t.src_port) || 3306,
    src_schema: t.src_schema || 'public',
    src_username: t.src_username || '',
    sync_mode: t.sync_mode || 'full',
    target_table: t.target_table || '',
    tgt_db_name: t.tgt_db_name || '',
    tgt_db_type: t.tgt_db_type || 'mysql',
    tgt_host: t.tgt_host || '',
    tgt_password: t.tgt_password || '',
    tgt_port: Number(t.tgt_port) || 3306,
    tgt_schema: t.tgt_schema || 'public',
    tgt_username: t.tgt_username || '',
    validate_before_run: !!t.validate_before_run,
    verify_after_run: !!t.verify_after_run,
  });
  srcPrevType = form.src_db_type;
  tgtPrevType = form.tgt_db_type;
  mapping.value = (t.column_mapping || []).slice();
  srcColumns.value = [];
  tgtColumns.value = [];
  selectedSource.value = null;
  selectedTarget.value = null;
}

async function openModal(task?: any) {
  resetForm();
  activeTab.value = 'conn';
  if (task) fillForm(task);
  await loadMeta();
  if (!form.src_db_type) form.src_db_type = 'mysql';
  if (!form.tgt_db_type) form.tgt_db_type = 'mysql';
  modalOpen.value = true;
}

async function editTask(id: number) {
  try {
    const res: any = await drApi.getSyncTask(id);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    const t = asObject(res);
    if (!t || !t.id) return message.error('加载任务失败');
    await openModal(t);
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}

function gatherPayload() {
  return {
    batch_size: Number(form.batch_size) || 1000,
    column_mapping: mapping.value,
    cron_expr: String(form.cron_expr || '').trim(),
    enabled: 1,
    error_threshold: Number(form.error_threshold) || 0,
    exclude_tables: String(form.exclude_tables || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
    field_ide: form.field_ide,
    full_db_migrate: form.full_db_migrate ? 1 : 0,
    incremental_column: String(form.incremental_column || '').trim(),
    incremental_value: String(form.incremental_value || '').trim(),
    interval_minutes: form.interval_minutes
      ? Number(form.interval_minutes)
      : null,
    name: String(form.name || '').trim(),
    parallel_tables: Number(form.parallel_tables) || 1,
    precheck_sample_rows: Number(form.precheck_sample_rows) || 0,
    save_mode: form.save_mode,
    schedule_type: form.schedule_type,
    source_table: String(form.source_table || '').trim(),
    source_task_id: form.source_task_id ? Number(form.source_task_id) : null,
    source_type: form.source_type,
    source_where: String(form.source_where || '').trim(),
    src_db_name: String(form.src_db_name || '').trim(),
    src_db_type: form.src_db_type,
    src_host: String(form.src_host || '').trim(),
    src_password: form.src_password,
    src_port: Number(form.src_port) || 0,
    src_schema: String(form.src_schema || '').trim(),
    src_username: String(form.src_username || '').trim(),
    sync_mode: form.sync_mode,
    target_table: String(form.target_table || '').trim(),
    tgt_db_name: String(form.tgt_db_name || '').trim(),
    tgt_db_type: form.tgt_db_type,
    tgt_host: String(form.tgt_host || '').trim(),
    tgt_password: form.tgt_password,
    tgt_port: Number(form.tgt_port) || 0,
    tgt_schema: String(form.tgt_schema || '').trim(),
    tgt_username: String(form.tgt_username || '').trim(),
    validate_before_run: form.validate_before_run ? 1 : 0,
    verify_after_run: form.verify_after_run ? 1 : 0,
  };
}

async function saveTask() {
  const payload = gatherPayload();
  if (!payload.name) return message.warning('请输入任务名称');
  if (!payload.src_db_type || !payload.tgt_db_type)
    return message.warning('请选择源/目标数据库类型');
  if (!payload.source_table) return message.warning('请输入源表名');
  modalSaving.value = true;
  try {
    const res: any = currentTaskId.value
      ? await drApi.updateSyncTask(currentTaskId.value, payload)
      : await drApi.createSyncTask(payload);
    if (!res?.success) {
      return message.error(res?.message || '保存失败');
    }
    if (!currentTaskId.value && res.data?.id) currentTaskId.value = res.data.id;
    message.success('保存成功');
    modalOpen.value = false;
    await loadTasks();
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    modalSaving.value = false;
  }
}

// ---------------- 字段映射 ----------------
const srcColumns = ref<any[]>([]);
const tgtColumns = ref<any[]>([]);
const mapping = ref<any[]>([]);
const selectedSource = ref<string | null>(null);
const selectedTarget = ref<string | null>(null);
const colsLoading = ref(false);

function renderSelections() {
  // 触发响应式刷新（字段列表高亮/已映射状态为 computed 派生）
}
function isSrcSelected(c: any) {
  return selectedSource.value === c.name;
}
function isTgtSelected(c: any) {
  return selectedTarget.value === c.name;
}
function isMapped(col: any, side: 'source' | 'target') {
  return mapping.value.some((m) => m[side] === col.name);
}
function tryAddMapping() {
  if (!selectedSource.value || !selectedTarget.value) return;
  const src = srcColumns.value.find((c) => c.name === selectedSource.value);
  const tgt = tgtColumns.value.find((c) => c.name === selectedTarget.value);
  mapping.value = mapping.value.filter(
    (m) => m.source !== selectedSource.value && m.target !== selectedTarget.value,
  );
  mapping.value.push({
    source: selectedSource.value,
    source_type: src ? src.type : 'STRING',
    target: selectedTarget.value,
    target_type: tgt ? tgt.type : 'STRING',
  });
  selectedSource.value = null;
  selectedTarget.value = null;
  form.column_mapping = mapping.value;
}
function clickSrc(c: any) {
  selectedSource.value = c.name;
  renderSelections();
  tryAddMapping();
}
function clickTgt(c: any) {
  selectedTarget.value = c.name;
  renderSelections();
  tryAddMapping();
}
function sameNameMapping() {
  if (!srcColumns.value.length || !tgtColumns.value.length)
    return message.warning('请先加载源/目标字段');
  for (const sc of srcColumns.value) {
    const tc = tgtColumns.value.find((c) => c.name === sc.name);
    if (tc) {
      mapping.value = mapping.value.filter(
        (m) => m.source !== sc.name && m.target !== tc.name,
      );
      mapping.value.push({
        source: sc.name,
        source_type: sc.type,
        target: tc.name,
        target_type: tc.type,
      });
    }
  }
  form.column_mapping = mapping.value;
  message.success('同名映射完成');
}
function sameRowMapping() {
  if (!srcColumns.value.length || !tgtColumns.value.length)
    return message.warning('请先加载源/目标字段');
  mapping.value = [];
  const len = Math.min(srcColumns.value.length, tgtColumns.value.length);
  for (let i = 0; i < len; i++) {
    const s = srcColumns.value[i];
    const t = tgtColumns.value[i];
    mapping.value.push({
      source: s.name,
      source_type: s.type,
      target: t.name,
      target_type: t.type,
    });
  }
  form.column_mapping = mapping.value;
  message.success('同行映射完成');
}
function clearMapping() {
  mapping.value = [];
  form.column_mapping = [];
  selectedSource.value = null;
  selectedTarget.value = null;
}
function removeMapping(idx: number) {
  mapping.value.splice(idx, 1);
  form.column_mapping = mapping.value;
}
async function loadSourceColumns() {
  if (!currentTaskId.value) return message.warning('请先保存任务以获取表/列元数据');
  const table = String(form.source_table || '').trim();
  if (!table) return message.warning('请填写源表名');
  colsLoading.value = true;
  try {
    const res: any = await drApi.loadSyncColumns(currentTaskId.value, table);
    if (!res?.success) return message.error(res?.message || '加载源表列失败');
    srcColumns.value = asList(res);
  } catch (e) {
    message.error(getErrorMessage(e, '加载源表列失败'));
  } finally {
    colsLoading.value = false;
  }
}
async function loadTargetColumns() {
  if (!currentTaskId.value) return message.warning('请先保存任务以获取表/列元数据');
  const table =
    String(form.target_table || '').trim() || String(form.source_table || '').trim();
  if (!table) return message.warning('请填写目标表名');
  colsLoading.value = true;
  try {
    const res: any = await drApi.loadSyncColumns(currentTaskId.value, table);
    if (!res?.success) return message.error(res?.message || '加载目标表列失败');
    tgtColumns.value = asList(res);
  } catch (e) {
    message.error(getErrorMessage(e, '加载目标表列失败'));
  } finally {
    colsLoading.value = false;
  }
}

// ---------------- 测试连接 ----------------
async function testConnection(side: 'source' | 'target') {
  if (!currentTaskId.value) return message.warning('请先保存任务');
  try {
    const res: any = await drApi.testSyncConn(currentTaskId.value, side);
    if (res?.success) message.success(res.message || '连接成功');
    else message.error(res?.message || '连接失败');
  } catch (e) {
    message.error(getErrorMessage(e, '测试失败'));
  }
}

// ---------------- 预检 / 校验 / 运行 ----------------
const precheckOpen = ref(false);
const precheckBlocked = ref(false);
const precheck = ref<any>(null);
const precheckTitle = computed(() =>
  precheckBlocked.value ? '预校验未通过（已阻止执行）' : '预校验报告',
);
function checkKind(c: string) {
  if (c.startsWith('column_compat')) return '结构/类型兼容';
  if (c.startsWith('data_sample')) return '数据级试写';
  return (
    {
      capacity: '容量预估',
      charset: '字符集',
      fk_integrity: '外键完整性',
      incremental_column: '增量列',
      primary_key: '主键',
      task_kind: '任务性质',
    }[c] || '基础检查'
  );
}
function showPrecheckReport(pc: any, blocked: boolean) {
  precheck.value = pc || {};
  precheckBlocked.value = blocked;
  precheckOpen.value = true;
}

const resultOpen = ref(false);
const resultTitle = ref('');
const resultType = ref<'error' | 'success' | 'warning'>('success');
const resultText = ref('');
const resultRows = ref<any[]>([]);

function showResult(
  title: string,
  type: 'error' | 'success' | 'warning',
  text: string,
  rows: any[] = [],
) {
  resultTitle.value = title;
  resultType.value = type;
  resultText.value = text;
  resultRows.value = rows;
  resultOpen.value = true;
}

async function precheckTask(id: number) {
  message.info('正在预检：源/目标库连通与结构探测中，离线库型可能需要 10-30 秒…');
  try {
    const res: any = await drApi.precheckSyncTask(id);
    if (!res?.success) return message.error(res?.message || '预校验执行失败');
    showPrecheckReport(res, res.passed === false);
  } catch (e) {
    message.error(getErrorMessage(e, '预校验失败'));
  }
}

async function runTask(id: number) {
  message.info('正在启动：先执行预检探测，离线库型可能需要 10-30 秒…');
  try {
    const pc: any = await drApi.precheckSyncTask(id);
    if (pc?.success && pc.passed === false) {
      showPrecheckReport(pc, true);
      await loadTasks();
      return;
    }
    if (pc?.success && Number(pc.warn) > 0) showPrecheckReport(pc, false);
    const res: any = await drApi.runSyncTask(id);
    if (res?.success) message.success(res.message || '已启动');
    else message.error(res?.message || '启动失败');
    setTimeout(() => void loadTasks(true), 500);
  } catch (e: any) {
    const data = e?.response?.data || {};
    if (data?.precheck) {
      showPrecheckReport(data.precheck, true);
      await loadTasks();
      return;
    }
    message.error(getErrorMessage(e, '启动失败'));
  }
}

async function validateTask(id: number) {
  message.info('正在执行结构校验：探测源/目标表结构，离线库型可能较慢…');
  try {
    const res: any = await drApi.validateSyncTask(id);
    if (res?.success && res.validated) {
      if (res.passed) {
        showResult('Schema 结构校验报告', 'success', '结构校验通过：源/目标列类型兼容');
      } else {
        const rows = res.incompatible_columns || [];
        showResult(
          'Schema 结构校验报告',
          'error',
          `结构校验不通过：不兼容列 ${rows.length} 处，涉及约 ${res.incompatible_row_count || 0} 行数据`,
          rows,
        );
      }
    } else {
      showResult(
        'Schema 结构校验报告',
        'error',
        `校验执行失败：${res?.message || '未知错误'}`,
      );
    }
  } catch (e) {
    message.error(getErrorMessage(e, '校验失败'));
  }
}

async function stopTask(id: number) {
  Modal.confirm({
    content: '确定停止该实时同步任务？',
    okText: '停止',
    onOk: async () => {
      try {
        const res: any = await drApi.stopSyncTask(id);
        if (res?.success) {
          message.success(res.message || '已停止');
          await loadTasks();
        } else {
          message.error(res?.message || '停止失败');
        }
      } catch (e) {
        message.error(getErrorMessage(e, '停止失败'));
      }
    },
    title: '停止实时同步',
  });
}

function deleteTask(id: number) {
  Modal.confirm({
    content: '删除后不可恢复（执行记录一并删除）。',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res: any = await drApi.deleteSyncTask(id);
        if (!res?.success) return message.error(res?.message || '删除失败');
        message.success('删除成功');
        await loadTasks();
      } catch (e) {
        message.error(getErrorMessage(e, '删除失败'));
      }
    },
    title: '确定删除该同步任务？',
  });
}

// ---------------- 详情弹窗 ----------------
const detailOpen = ref(false);
const detailTask = ref<any>(null);
const detailRecords = ref<any[]>([]);
const detailLoading = ref(false);

async function loadDetail(id: number) {
  detailLoading.value = true;
  try {
    const res: any = await drApi.getSyncTask(id);
    if (!res?.success) return message.error(res?.message || '加载详情失败');
    detailTask.value = res.data || {};
    const rr: any = await drApi.getSyncTaskRecords(id, 50);
    detailRecords.value = (rr?.data || []).slice(0, 50);
  } catch (e) {
    message.error(getErrorMessage(e, '加载详情失败'));
  } finally {
    detailLoading.value = false;
  }
}
async function detailTaskOpen(id: number) {
  detailOpen.value = true;
  await loadDetail(id);
  if (detailTimer) clearInterval(detailTimer);
  detailTimer = setInterval(() => {
    if (!detailOpen.value) {
      if (detailTimer) clearInterval(detailTimer);
      detailTimer = null;
      return;
    }
    if (detailTask.value?.rt_running) void loadDetail(id);
  }, 5000);
}
function refreshDetail() {
  if (detailTask.value?.id) void loadDetail(detailTask.value.id);
}
const detailWmText = computed(() => {
  const wm = detailTask.value?.realtime_watermark;
  return wm && wm.col ? `${wm.col} = ${wm.value}` : '未建立';
});

onMounted(async () => {
  void loadMeta();
  await loadTasks();
});
onUnmounted(() => {
  if (listPollTimer) clearTimeout(listPollTimer);
  if (detailTimer) clearInterval(detailTimer);
});
</script>

<template>
  <PageContainer
    subtitle="源库 → 目标库的表级/全库数据迁移与周期/实时同步；保存前可测试连接与加载字段，运行前自动预检。"
    title="数据同步"
  >
    <template #extra>
      <Button @click="loadTasks()">刷新</Button>
      <Button type="primary" @click="openModal()">新建同步任务</Button>
    </template>

    <Table
      :columns="columns"
      :data-source="tasks"
      :loading="loading"
      :pagination="pagination"
      :scroll="tasks.length ? { x: 1700 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-muted-foreground">暂无同步任务</div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">
          {{ (page - 1) * 13 + index + 1 }}
        </template>
        <template v-else-if="column.key === 'name'">
          {{ record.name }}
        </template>
        <template v-else-if="column.key === 'link'">
          {{ record.src_db_display || record.src_db_type || '-' }} →
          {{ record.tgt_db_display || record.tgt_db_type || '-' }}
        </template>
        <template v-else-if="column.key === 'tables'">
          {{ record.source_table || '-' }} → {{ record.target_table || '-' }}
        </template>
        <template v-else-if="column.key === 'mode'">
          {{ record.sync_mode === 'full' ? '迁移·一次性' : '同步·持续' }} /
          {{ record.save_mode || 'append' }}
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="statusText(record)[0]">{{ statusText(record)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'created_at'">
          {{ formatDateTime(record.created_at) }}
        </template>
        <template v-else-if="column.key === 'last_run_at'">
          {{ formatDateTime(record.last_run_at) }}
        </template>
        <template v-else-if="column.key === 'message'">
          <template v-if="record.sync_mode === 'realtime'">
            <div class="text-xs">
              水位:
              {{
                record.realtime_watermark?.col
                  ? `${record.realtime_watermark.col} = ${record.realtime_watermark.value}`
                  : '未建立'
              }}
            </div>
            <div class="text-xs text-muted-foreground">{{ record.message || '' }}</div>
          </template>
          <span v-else class="text-xs">{{ record.message || '' }}</span>
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4" wrap>
            <Button size="small" @click="editTask(record.id)">编辑</Button>
            <Button
              v-if="record.sync_mode === 'realtime' && record.rt_running"
              size="small"
              @click="stopTask(record.id)"
            >
              停止
            </Button>
            <Button v-else size="small" type="primary" @click="runTask(record.id)">
              运行
            </Button>
            <Button size="small" @click="detailTaskOpen(record.id)">详情</Button>
            <Button size="small" @click="precheckTask(record.id)">预检</Button>
            <Button size="small" @click="validateTask(record.id)">校验</Button>
            <Button danger size="small" @click="deleteTask(record.id)">删除</Button>
          </Space>
        </template>
      </template>
    </Table>

    <!-- 新建 / 编辑任务 -->
    <Modal
      v-model:open="modalOpen"
      :confirm-loading="modalSaving"
      :width="1040"
      :title="currentTaskId ? '编辑同步任务' : '新建同步任务'"
      ok-text="保存"
      @ok="saveTask"
    >
      <Tabs v-model:activeKey="activeTab">
        <TabPane key="conn" tab="连接配置">
          <div class="mb-3 grid grid-cols-3 gap-3">
            <div>
              <div class="mb-1 text-sm text-muted-foreground">任务名称</div>
              <Input v-model:value="form.name" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">源类型</div>
              <Select
                v-model:value="form.source_type"
                :options="[
                  { label: '手动配置', value: 'manual' },
                  { label: '引用现有备份任务', value: 'managed' },
                ]"
                class="w-full"
              />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">源备份任务 ID（managed 时）</div>
              <InputNumber
                v-model:value="form.source_task_id"
                :min="1"
                class="w-full"
                placeholder="可选"
              />
            </div>
          </div>

          <div class="grid grid-cols-2 gap-6">
            <div>
              <div class="mb-2 font-semibold">源端（Source）</div>
              <div class="mb-2 grid grid-cols-3 gap-2">
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">数据库类型</div>
                  <Select
                    v-model:value="form.src_db_type"
                    :options="typeOptions"
                    class="w-full"
                    @change="applyPort('src')"
                  />
                </div>
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">端口</div>
                  <InputNumber v-model:value="form.src_port" class="w-full" />
                </div>
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">主机</div>
                  <Input v-model:value="form.src_host" placeholder="127.0.0.1" />
                </div>
              </div>
              <div class="mb-2 grid grid-cols-2 gap-2">
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">用户名</div>
                  <Input v-model:value="form.src_username" />
                </div>
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">密码</div>
                  <InputPassword v-model:value="form.src_password" />
                </div>
              </div>
              <div class="mb-2 grid grid-cols-2 gap-2">
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">数据库名</div>
                  <Input v-model:value="form.src_db_name" />
                </div>
                <div v-if="schemaNeeded(String(form.src_db_type))">
                  <div class="mb-1 text-sm text-muted-foreground">Schema</div>
                  <Input v-model:value="form.src_schema" />
                </div>
              </div>
              <div class="mb-2">
                <div class="mb-1 text-sm text-muted-foreground">源表</div>
                <Input v-model:value="form.source_table" />
              </div>
              <Space>
                <Button size="small" @click="testConnection('source')">测试源连接</Button>
                <Button :loading="colsLoading" size="small" @click="loadSourceColumns">
                  加载源字段
                </Button>
              </Space>
            </div>
            <div>
              <div class="mb-2 font-semibold">目标端（Target）</div>
              <div class="mb-2 grid grid-cols-3 gap-2">
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">数据库类型</div>
                  <Select
                    v-model:value="form.tgt_db_type"
                    :options="typeOptions"
                    class="w-full"
                    @change="applyPort('tgt')"
                  />
                </div>
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">端口</div>
                  <InputNumber v-model:value="form.tgt_port" class="w-full" />
                </div>
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">主机</div>
                  <Input v-model:value="form.tgt_host" placeholder="127.0.0.1" />
                </div>
              </div>
              <div class="mb-2 grid grid-cols-2 gap-2">
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">用户名</div>
                  <Input v-model:value="form.tgt_username" />
                </div>
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">密码</div>
                  <InputPassword v-model:value="form.tgt_password" />
                </div>
              </div>
              <div class="mb-2 grid grid-cols-2 gap-2">
                <div>
                  <div class="mb-1 text-sm text-muted-foreground">数据库名</div>
                  <Input v-model:value="form.tgt_db_name" />
                </div>
                <div v-if="schemaNeeded(String(form.tgt_db_type))">
                  <div class="mb-1 text-sm text-muted-foreground">Schema</div>
                  <Input v-model:value="form.tgt_schema" />
                </div>
              </div>
              <div class="mb-2">
                <div class="mb-1 text-sm text-muted-foreground">目标表</div>
                <Input v-model:value="form.target_table" />
              </div>
              <Space>
                <Button size="small" @click="testConnection('target')">测试目标连接</Button>
                <Button :loading="colsLoading" size="small" @click="loadTargetColumns">
                  加载目标字段
                </Button>
              </Space>
            </div>
          </div>

          <div class="mt-4 text-base font-semibold">同步策略</div>
          <div class="mt-2 grid grid-cols-4 gap-2">
            <div>
              <div class="mb-1 text-sm text-muted-foreground">同步模式</div>
              <Select
                v-model:value="form.sync_mode"
                :options="MODES"
                class="w-full"
                @change="onSyncModeChange"
              />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">写入模式</div>
              <Select
                v-model:value="form.save_mode"
                :options="saveModeOptions"
                class="w-full"
              />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">字段命名风格</div>
              <Select v-model:value="form.field_ide" :options="IDE_OPTIONS" class="w-full" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">批量大小</div>
              <InputNumber v-model:value="form.batch_size" :min="1" class="w-full" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">预检采样行数</div>
              <InputNumber v-model:value="form.precheck_sample_rows" :min="0" class="w-full" />
              <div class="text-xs text-muted-foreground">0=跳过数据级试写</div>
            </div>
            <template v-if="['full_incremental', 'incremental'].includes(String(form.sync_mode))">
              <div>
                <div class="mb-1 text-sm text-muted-foreground">增量列</div>
                <Input v-model:value="form.incremental_column" placeholder="如 id / update_time" />
              </div>
              <div>
                <div class="mb-1 text-sm text-muted-foreground">增量起始值</div>
                <Input v-model:value="form.incremental_value" placeholder="留空则从全量开始" />
              </div>
            </template>
            <div v-if="form.sync_mode === 'realtime'" class="col-span-2">
              <div class="mb-1 text-sm text-muted-foreground">Flink CDC 配置（JSON）</div>
              <Textarea v-model:value="form.flink_config" :rows="2" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">源端 WHERE 条件</div>
              <Input v-model:value="form.source_where" placeholder="status=1" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">容错条数（0=不容错）</div>
              <InputNumber v-model:value="form.error_threshold" :min="0" class="w-full" />
            </div>
            <div class="col-span-2">
              <div class="mb-1 text-sm text-muted-foreground">
                排除表清单（全库/多表模式生效，逗号分隔——对标 KDTS「排除指定表」）
              </div>
              <Input
                v-model:value="form.exclude_tables"
                class="font-mono"
                placeholder="如 log_2023, tmp_bak, arc_2024"
              />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">并行度（多表并行，1=串行）</div>
              <Select
                v-model:value="form.parallel_tables"
                :options="[1, 2, 4, 6, 8].map((n) => ({ label: `${n}${n === 1 ? '（串行，默认）' : ''}`, value: String(n) }))"
                class="w-full"
              />
            </div>
          </div>

          <div class="mt-4 text-base font-semibold">高级选项（pg2mysql 风格）</div>
          <div class="mt-2 flex flex-wrap gap-6">
            <Checkbox v-model:checked="form.full_db_migrate">
              全库迁移（同步所有表）
              <div class="text-xs text-muted-foreground">启用后将一次性同步源库中所有表，忽略单表配置</div>
            </Checkbox>
            <Checkbox v-model:checked="form.validate_before_run">
              执行前 Schema 校验
              <div class="text-xs text-muted-foreground">先检查列兼容性（类型/长度），不兼容则拒绝执行</div>
            </Checkbox>
            <Checkbox v-model:checked="form.verify_after_run">
              执行后数据校验
              <div class="text-xs text-muted-foreground">同步完成后逐行比对源/目标数据是否一致</div>
            </Checkbox>
          </div>
        </TabPane>

        <TabPane key="map" tab="字段映射">
          <div class="mb-2 flex flex-wrap items-center gap-2">
            <Button size="small" @click="sameNameMapping">同名映射</Button>
            <Button size="small" @click="sameRowMapping">同行映射</Button>
            <Button danger size="small" @click="clearMapping">清空映射</Button>
            <span class="text-xs text-muted-foreground">
              先点击源字段，再点击目标字段建立映射；点击右侧列表中的移除可删除
            </span>
          </div>
          <div class="grid grid-cols-5 gap-3">
            <div class="col-span-2 rounded border p-2">
              <div class="mb-1 text-sm font-semibold">来源字段</div>
              <div class="max-h-64 overflow-auto">
                <div
                  v-for="c in srcColumns"
                  :key="c.name"
                  class="mb-1 cursor-pointer rounded border p-1 text-sm"
                  :class="[
                    isSrcSelected(c) ? 'border-blue-500 bg-blue-50' : '',
                    isMapped(c, 'source') ? 'border-green-600 bg-green-50' : '',
                  ]"
                  @click="clickSrc(c)"
                >
                  {{ c.name }}
                  <span class="text-xs text-muted-foreground">{{ c.type }}</span>
                  <Tag v-if="c.is_primary" class="ml-1">PK</Tag>
                </div>
                <div v-if="!srcColumns.length" class="py-6 text-center text-xs text-muted-foreground">
                  暂无字段（先保存任务并加载源字段）
                </div>
              </div>
            </div>
            <div class="flex flex-col items-center justify-center text-xs text-muted-foreground">
              <div v-if="selectedSource">已选源：{{ selectedSource }}</div>
              <div v-if="selectedTarget">已选目标：{{ selectedTarget }}</div>
              <div>→</div>
            </div>
            <div class="col-span-2 rounded border p-2">
              <div class="mb-1 text-sm font-semibold">目标字段</div>
              <div class="max-h-64 overflow-auto">
                <div
                  v-for="c in tgtColumns"
                  :key="c.name"
                  class="mb-1 cursor-pointer rounded border p-1 text-sm"
                  :class="[
                    isTgtSelected(c) ? 'border-blue-500 bg-blue-50' : '',
                    isMapped(c, 'target') ? 'border-green-600 bg-green-50' : '',
                  ]"
                  @click="clickTgt(c)"
                >
                  {{ c.name }}
                  <span class="text-xs text-muted-foreground">{{ c.type }}</span>
                  <Tag v-if="c.is_primary" class="ml-1">PK</Tag>
                </div>
                <div v-if="!tgtColumns.length" class="py-6 text-center text-xs text-muted-foreground">
                  暂无字段（先保存任务并加载目标字段）
                </div>
              </div>
            </div>
          </div>
          <div class="mt-3">
            <div class="mb-1 text-sm font-semibold">已建立映射（{{ mapping.length }}）</div>
            <div v-for="(m, mi) in mapping" :key="`${m.source}-${m.target}`" class="mb-1 flex items-center gap-2 text-sm">
              <code>{{ m.source }}</code> → <code>{{ m.target }}</code>
              <Button danger size="small" @click="removeMapping(mi)">移除</Button>
            </div>
            <div v-if="!mapping.length" class="py-2 text-center text-xs text-muted-foreground">
              暂无映射
            </div>
          </div>
        </TabPane>

        <TabPane key="schedule" tab="调度">
          <div class="grid grid-cols-3 gap-3">
            <div>
              <div class="mb-1 text-sm text-muted-foreground">调度类型</div>
              <Select
                v-model:value="form.schedule_type"
                :options="[
                  { label: '不调度', value: 'none' },
                  { label: 'Cron 表达式', value: 'cron' },
                  { label: '间隔分钟', value: 'interval' },
                ]"
                class="w-full"
              />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">Cron 表达式</div>
              <Input v-model:value="form.cron_expr" placeholder="0 2 * * *" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">间隔分钟</div>
              <InputNumber v-model:value="form.interval_minutes" class="w-full" placeholder="60" />
            </div>
          </div>
        </TabPane>
      </Tabs>
      <div v-if="!currentTaskId" class="mt-2 text-xs text-warning">
        新任务需先保存后才能测试连接、加载字段与建映射。
      </div>
      <div v-else class="mt-2 text-xs text-muted-foreground">
        当前任务 ID：{{ currentTaskId }}（仅保存后才有；修改字段后请重新保存再测试）
      </div>
    </Modal>

    <!-- 预检报告 -->
    <Modal
      v-model:open="precheckOpen"
      :footer="null"
      :width="820"
      :title="precheckTitle"
    >
      <template v-if="precheck">
        <Alert
          :message="
            precheckBlocked
              ? '预校验未通过，迁移已被阻止'
              : `预校验通过${precheck.warn > 0 ? `（含 ${precheck.warn} 项警告，请确认风险）` : ''}`
          "
          :type="precheckBlocked ? 'error' : precheck.warn > 0 ? 'warning' : 'success'"
          class="mb-2"
          show-icon
        />
        <Table
          :columns="[
            { title: '结果', key: 'status', width: 60 },
            { title: '类别', key: 'kind', width: 150 },
            { title: '说明', key: 'message' },
          ]"
          :data-source="precheck.items || []"
          :pagination="false"
          row-key="check"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'status'">
              <span
                :class="
                  record.status === 'pass'
                    ? 'text-green-600'
                    : record.status === 'warn'
                      ? 'text-amber-600'
                      : 'text-red-600'
                "
              >
                {{ record.status === 'pass' ? '✓' : record.status === 'warn' ? '⚠' : '✗' }}
              </span>
            </template>
            <template v-else-if="column.key === 'kind'">
              {{ checkKind(record.check || '') }}
            </template>
            <template v-else-if="column.key === 'message'">
              {{ record.message || '' }}
              <div v-if="(record.detail || []).length" class="mt-1 text-xs text-muted-foreground">
                <template v-for="(d, di) in record.detail" :key="di">
                  <template v-if="d.big_tables !== undefined">
                    <div v-for="(b, bi) in d.big_tables || []" :key="bi">
                      大表: {{ b.table }}（{{ b.rows === null ? '未统计' : b.rows }} 行 /
                      {{ b.size_mb === null ? '?' : Number(b.size_mb).toFixed(1) }} MB）
                    </div>
                  </template>
                  <div v-else>
                    • {{ d.table ? `${d.table}.` : '' }}{{ d.column || '' }} {{ d.message || '' }}
                  </div>
                </template>
              </div>
            </template>
          </template>
        </Table>
      </template>
    </Modal>

    <!-- 校验/结果报告 -->
    <Modal v-model:open="resultOpen" :footer="null" :width="820" :title="resultTitle">
      <Alert :message="resultText" :type="resultType" class="mb-2" show-icon />
      <Table
        v-if="resultRows.length"
        :columns="[
          { title: '列', dataIndex: 'column', key: 'column' },
          { title: '源类型', dataIndex: 'src_type', key: 'src_type' },
          { title: '目标类型', dataIndex: 'dst_type', key: 'dst_type' },
          { title: '原因', dataIndex: 'reason', key: 'reason' },
        ]"
        :data-source="resultRows"
        :pagination="false"
        row-key="column"
        size="small"
      />
    </Modal>

    <!-- 详情 -->
    <Modal
      v-model:open="detailOpen"
      :width="920"
      title="同步详情"
      @cancel="detailOpen = false"
    >
      <template #title>
        同步详情 · {{ detailTask?.name || `任务 ${detailTask?.id || ''}` }}
        <Tag
          v-if="detailTask?.sync_mode === 'realtime' && detailTask?.rt_running"
          class="ml-2"
          color="processing"
        >
          实时运行中
        </Tag>
      </template>
      <div v-if="detailLoading" class="py-4 text-center text-muted-foreground">加载中…</div>
      <template v-if="detailTask">
        <table class="mb-3 w-full max-w-2xl text-sm">
          <tbody>
            <tr>
              <th class="w-36 py-1 text-left text-muted-foreground">链路</th>
              <td>{{ detailTask.src_db_display || detailTask.src_db_type }} → {{ detailTask.tgt_db_display || detailTask.tgt_db_type }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">表</th>
              <td>{{ detailTask.source_table || '-' }} → {{ detailTask.target_table || '-' }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">模式</th>
              <td>
                {{ detailTask.sync_mode === 'full' ? '迁移·一次性' : detailTask.sync_mode === 'realtime' ? '同步·实时 CDC' : '同步·周期增量' }}
                / {{ detailTask.save_mode || 'append' }}
              </td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">状态</th>
              <td>
                {{ detailTask.rt_running ? '实时运行中' : detailTask.last_status || detailTask.status || '-' }}
              </td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">最近运行</th>
              <td>{{ formatDateTime(detailTask.last_run_at) }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">增量/实时水位</th>
              <td>{{ detailTask.sync_mode === 'realtime' ? detailWmText : detailTask.incremental_column || '-' }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">启用</th>
              <td>{{ detailTask.enabled ? '是' : '否' }}</td>
            </tr>
          </tbody>
        </table>
        <div class="mb-2 text-base font-semibold">
          最近执行记录（{{ detailRecords.length }} 条）
        </div>
        <Table
          v-if="detailRecords.length"
          :columns="[
            { title: '#', key: 'idx', width: 48 },
            { title: '开始时间', dataIndex: 'started_at', key: 'started_at', width: 150 },
            { title: '结束时间', dataIndex: 'finished_at', key: 'finished_at', width: 150 },
            { title: '状态', key: 'status', width: 80 },
            { title: '读取', dataIndex: 'read_rows', key: 'read_rows', width: 70 },
            { title: '写入', dataIndex: 'rows_synced', key: 'rows_synced', width: 70 },
            { title: '失败行', key: 'error_rows', width: 70 },
            { title: '水位', dataIndex: 'watermark', key: 'watermark', width: 100 },
            { title: '说明', key: 'message' },
          ]"
          :data-source="detailRecords"
          :pagination="false"
          row-key="id"
          size="small"
        >
          <template #bodyCell="{ column, index, record }">
            <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
            <template v-else-if="column.key === 'started_at'">
              {{ formatDateTime(record.started_at) }}
            </template>
            <template v-else-if="column.key === 'finished_at'">
              {{ formatDateTime(record.finished_at) }}
            </template>
            <template v-else-if="column.key === 'status'">
              <StatusTag :status="record.status" />
            </template>
            <template v-else-if="column.key === 'read_rows'">
              {{ record.read_rows ?? '-' }}
            </template>
            <template v-else-if="column.key === 'rows_synced'">
              {{ record.rows_synced ?? '-' }}
            </template>
            <template v-else-if="column.key === 'error_rows'">
              <span :class="Number(record.error_rows || 0) > 0 ? 'font-bold text-red-600' : ''">
                {{ record.error_rows || 0 }}
              </span>
            </template>
            <template v-else-if="column.key === 'watermark'">
              {{ record.watermark || '-' }}
            </template>
            <template v-else-if="column.key === 'message'">
              <span class="text-xs text-muted-foreground" :title="record.message">
                {{ record.message || '-' }}
              </span>
            </template>
          </template>
        </Table>
        <div v-else class="py-3 text-center text-sm text-muted-foreground">
          暂无执行记录（点击「运行」后产生）
        </div>
      </template>
      <div v-if="detailTask?.sync_mode === 'realtime' && detailTask?.rt_running" class="mt-2 text-xs text-muted-foreground">
        实时任务运行中，每 5 秒自动刷新
      </div>
      <Button class="mt-2" @click="refreshDetail">刷新</Button>
    </Modal>
  </PageContainer>
</template>
