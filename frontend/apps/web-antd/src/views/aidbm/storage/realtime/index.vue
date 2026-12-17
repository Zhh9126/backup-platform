<script lang="ts" setup>
/**
 * 实时备份（旧 /realtime）：数据库日志级捕获（PITR 时间轴）+ 同一条日志的行级变更下钻。
 * 支持 ?tab=rt|cdc（默认 rt）与 ?task_id= 深链；/cdc、/rt-timeline 由共享层重定向到本页。
 */
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  message,
  Modal,
  Pagination,
  Select,
  SelectOption,
  Tag,
} from 'ant-design-vue';

import { oracleTxnApi, rtApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import {
  dbDisplayName,
  formatBytes,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { confirmAction, withVerifyCode } from '../shared/utils';
import CdcPanel from './CdcPanel.vue';

defineOptions({ name: 'AidbmRealtimePage' });

const route = useRoute();
const router = useRouter();

const PAGE_SIZE = 10;

// ---------------- 标签切换（rt / cdc） ----------------
const activeTab = computed({
  get() {
    return route.query.tab === 'cdc' ? 'cdc' : 'rt';
  },
  set(value: string) {
    const nextQuery = { ...route.query, tab: value };
    void router.replace({ path: '/realtime', query: nextQuery });
  },
});

// ---------------- 守护 / 健康 ----------------
const daemonRunning = ref<boolean | null>(null);
const daemon = ref<Record<string, any>>({});
const health = ref<Record<string, any>>({});
const rtTasks = ref<any[]>([]);
const selTaskId = ref<number>(0);
const loading = ref(false);
const actionBusy = ref('');

// ---------------- 时间轴 ----------------
const rangeSec = ref(86400);
const bucketCount = ref(120);
const timeline = ref<Record<string, any>>({});
const windowInfo = ref<Record<string, any>>({});
const selectedIdx = ref(-1);
const cursorTs = ref('');
const plan = ref<Record<string, any> | null>(null);
const planLoading = ref(false);
const pointsPage = ref(1);

const points = computed(() => {
  const list = Array.isArray(timeline.value.points) ? [...timeline.value.points] : [];
  return list.reverse();
});
const pagedPoints = computed(() =>
  points.value.slice((pointsPage.value - 1) * PAGE_SIZE, pointsPage.value * PAGE_SIZE),
);
const buckets = computed(() =>
  Array.isArray(timeline.value.buckets) ? timeline.value.buckets : [],
);
const maxBucketCount = computed(() => {
  let max = 1;
  for (const b of buckets.value) max = Math.max(max, Number(b.count || 0));
  return max;
});
const coverageText = computed(() => {
  const win = windowInfo.value || {};
  const segments = Array.isArray(win.coverage_segments) ? win.coverage_segments : [];
  const parts: string[] = [];
  parts.push(
    `恢复链覆盖区间 · ${segments.length ? segments.map((s: any) => `${s.start} → ${s.end}`).join('；') : '尚无完整基准备份链'}`,
  );
  parts.push('区间来自恢复点元数据；执行前仍会校验产物和日志连续性。');
  if (win.coverage_gaps?.length) parts.push('存在日志缺口，请先补齐日志或选择其他区间。');
  if (win.coverage_truncated) parts.push('恢复点较多，仅展示前 10000 条的覆盖分析。');
  return parts.join(' | ');
});

const currentHealth = computed(() => {
  const items = Array.isArray(health.value.items) ? health.value.items : [];
  return items.find((i: any) => Number(i.task_id) === Number(selTaskId.value)) || null;
});

const emptyTasks = computed(() => !loading.value && !rtTasks.value.length);

const axisEndTs = computed(() => {
  const bucketsList = buckets.value;
  const last = bucketsList[bucketsList.length - 1];
  return last?.ts || '';
});

const kindLabels: Record<string, string> = {
  'base-full': '基准全量',
  'db-full': '库全量',
  'db-log': '日志段',
  'file-inc': '文件增量',
};
function kindLabel(k: any): string {
  return kindLabels[String(k)] || String(k || '-');
}

const planSummary = computed(() => {
  const p = plan.value;
  if (!p) return '在时间轴上点击任意位置以生成恢复计划。';
  return `${p.complete ? '链完整' : '链不完整'} ${p.summary || ''}`;
});
const planChainText = computed(() => {
  const p = plan.value;
  if (!p) return '';
  let text = `恢复链 ${p.chain_length || 0} 个节点 · 合计 ${formatBytes(p.total_bytes || 0)}`;
  if (p.stop_binlog_file) text += ` · 停止位点 ${p.stop_binlog_file}:${p.stop_binlog_pos || 0}`;
  else if (p.stop_lsn) text += ` · 停止 LSN ${p.stop_lsn}`;
  return text;
});
const planGapText = computed(() => plan.value?.gap_reason || '');
const recoverChainText = computed(() => {
  const p = plan.value;
  if (!p) return '';
  const chain = Array.isArray(p.chain) ? p.chain : [];
  if (!chain.length) return '（空）';
  return (
    chain
      .map(
        (x: any, i: number) =>
          `${i + 1}. [${kindLabel(x.rp_kind)}] ${formatDateTime(x.pit_at)}  ${x.position_label || ''}  ${formatBytes(x.size_bytes || 0)}`,
      )
      .join('\n') + (p.chain_truncated ? `\n…（中间节点已省略，共 ${p.chain_length} 个）` : '')
  );
});

function taskLabel(t: any): string {
  const h = t.health || {};
  const flag =
    h.health === 'green'
      ? '●'
      : h.health === 'yellow'
        ? '▲'
        : h.health === 'red'
          ? '■'
          : '○';
  const rpo =
    h.rpo_actual_sec === null || h.rpo_actual_sec === undefined
      ? 'RPO 未知'
      : `实际 RPO ${formatDurationText(h.rpo_actual_sec)}`;
  return `${flag} ${t.name}（${dbDisplayName(t.db_type)}${t.rt_mode ? ` · ${t.rt_mode}` : ''} · ${rpo}）`;
}

function formatDurationText(sec: any): string {
  const s = Math.max(0, Math.floor(Number(sec || 0)));
  if (s < 60) return `${s} 秒`;
  if (s < 3600) return `${Math.floor(s / 60)} 分 ${s % 60} 秒`;
  if (s < 86_400) return `${Math.floor(s / 3600)} 时 ${Math.floor((s % 3600) / 60)} 分`;
  return `${Math.floor(s / 86_400)} 天 ${Math.floor((s % 86_400) / 3600)} 时`;
}

// ---------------- API 操作 ----------------
async function loadDaemon() {
  try {
    const st: any = await rtApi.status();
    if (!st || typeof st !== 'object') {
      daemon.value = {};
      daemonRunning.value = null;
      return;
    }
    daemon.value = st;
    daemonRunning.value = Boolean(st.running);
  } catch {
    daemon.value = {};
    daemonRunning.value = null;
  }
}

async function loadHealth() {
  try {
    const res: any = await rtApi.health();
    if (res && res.summary) health.value = res;
  } catch {
    /* 忽略：健康接口不可用时不阻塞页面 */
  }
}

async function loadTasks() {
  try {
    const res: any = await rtApi.tasks();
    rtTasks.value = Array.isArray(res?.items) ? res.items : [];
  } catch {
    rtTasks.value = [];
  }
  if (!rtTasks.value.length) {
    selTaskId.value = 0;
    timeline.value = {};
    plan.value = null;
    cursorTs.value = '';
    return;
  }
  if (!selTaskId.value || !rtTasks.value.some((t) => Number(t.id) === Number(selTaskId.value))) {
    selTaskId.value = Number(rtTasks.value[0]?.id || 0);
  }
}

function buildTimelineQuery(): string {
  const params: string[] = [
    `task_id=${selTaskId.value}`,
    `buckets=${bucketCount.value}`,
  ];
  if (Number(rangeSec.value) > 0) {
    const end = new Date();
    const start = new Date(end.getTime() - Number(rangeSec.value) * 1000);
    params.push(`start=${encodeURIComponent(localIso(start))}`);
    params.push(`end=${encodeURIComponent(localIso(end))}`);
  } else if (windowInfo.value?.earliest) {
    params.push(`start=${encodeURIComponent(windowInfo.value.earliest)}`);
    params.push(`end=${encodeURIComponent(windowInfo.value.latest || localIso(new Date()))}`);
  }
  return params.join('&');
}

function localIso(d: Date): string {
  const p = (n: number) => String(n).padStart(2, '0');
  const off = -d.getTimezoneOffset();
  const sign = off >= 0 ? '+' : '-';
  const oh = p(Math.floor(Math.abs(off) / 60));
  const om = p(Math.abs(off) % 60);
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}${sign}${oh}:${om}`;
}

async function loadTimeline() {
  if (!selTaskId.value) {
    timeline.value = {};
    return;
  }
  try {
    windowInfo.value = (await rtApi.window(selTaskId.value)) || {};
  } catch {
    windowInfo.value = {};
  }
  try {
    const data: any = await rtApi.timeline(buildTimelineQuery());
    timeline.value = data && typeof data === 'object' ? data : {};
    selectedIdx.value = -1;
    pointsPage.value = 1;
  } catch {
    /* 请求层已提示 */
  }
}

async function loadAll(silent = false) {
  if (!silent) loading.value = true;
  try {
    await Promise.all([loadDaemon(), loadTasks(), loadHealth()]);
    await loadTimeline();
  } finally {
    loading.value = false;
  }
}

function selectBucket(idx: number) {
  const list = buckets.value;
  const b = list[idx];
  if (!b) return;
  selectedIdx.value = idx;
  cursorTs.value = b.ts;
  void preview();
}

function selectPoint(ts: string) {
  cursorTs.value = ts;
  const target = new Date(ts).getTime();
  let best = -1;
  let bestDiff = Number.POSITIVE_INFINITY;
  buckets.value.forEach((b: any, i: number) => {
    const diff = Math.abs(new Date(b.ts).getTime() - target);
    if (diff < bestDiff) {
      bestDiff = diff;
      best = i;
    }
  });
  selectedIdx.value = best;
  void preview();
}

async function preview() {
  if (!selTaskId.value || !cursorTs.value) return;
  planLoading.value = true;
  try {
    const res: any = await rtApi.preview({
      target_ts: cursorTs.value,
      task_id: selTaskId.value,
    });
    if (isApiError(res)) {
      plan.value = null;
      message.error(getApiErrorText(res, '计划生成失败'));
      return;
    }
    plan.value = res?.plan || null;
  } catch {
    plan.value = null;
  } finally {
    planLoading.value = false;
  }
}

function jumpLatest() {
  const list = buckets.value;
  for (let i = list.length - 1; i >= 0; i -= 1) {
    if (Number(list[i]?.count || 0) > 0) {
      selectBucket(i);
      return;
    }
  }
  message.warning('当前范围内没有恢复点');
}

function onTaskChange() {
  cursorTs.value = '';
  plan.value = null;
  selectedIdx.value = -1;
  void loadTimeline();
  void loadHealth();
}

// ---------------- 守护控制 ----------------
async function startDaemon() {
  actionBusy.value = 'start';
  try {
    const res: any = await rtApi.control('start');
    message.success(res?.message || '已启动');
  } catch {
    /* 请求层已提示 */
  } finally {
    actionBusy.value = '';
    await loadDaemon();
  }
}

async function stopDaemon() {
  actionBusy.value = 'stop';
  try {
    const res: any = await rtApi.control('stop');
    message.success(res?.message || '已停止');
  } catch {
    /* 请求层已提示 */
  } finally {
    actionBusy.value = '';
    await loadDaemon();
  }
}

async function reconcile() {
  actionBusy.value = 'reconcile';
  try {
    const res: any = await rtApi.control('reconcile');
    message.success(res?.message || '对账完成');
    await loadDaemon();
    await loadHealth();
  } catch {
    /* 请求层已提示 */
  } finally {
    actionBusy.value = '';
  }
}

async function triggerNow() {
  if (!selTaskId.value) {
    message.warning('请先选择任务');
    return;
  }
  actionBusy.value = 'trigger';
  try {
    const res: any = await rtApi.trigger(selTaskId.value);
    if (isApiError(res)) message.error(getApiErrorText(res, '触发失败'));
    else message.success(res?.message || '已触发一次捕获');
  } catch {
    /* 请求层已提示 */
  } finally {
    actionBusy.value = '';
  }
  await loadTimeline();
  await loadHealth();
}

async function purgeOrphans() {
  try {
    const scan: any = await rtApi.orphans();
    const d = scan?.data || {};
    const n = Number(d.orphan_task_count || 0);
    if (!n) {
      message.info('没有需要清理的孤儿数据');
      return;
    }
    const ok = await confirmAction({
      content: `发现 ${n} 个孤儿任务（${d.rt_tasks_rows || 0} 条记录 + ${d.segment_dirs || 0} 个日志段目录，约 ${d.segment_human || '0'}）。清理后不可恢复，确认继续？`,
      danger: true,
      title: '清理孤儿数据',
    });
    if (!ok) return;
    actionBusy.value = 'orphans';
    const res: any = await rtApi.purgeOrphans({ dry_run: false, purge_logs: true });
    const r = res?.data || {};
    message.success(
      `已清理：记录 ${(r.rt_tasks_deleted || 0) + (r.capture_state_deleted || 0)} 条，日志段 ${r.segment_dirs_deleted || 0} 个（${r.segment_bytes_freed_human || '0'}）`,
    );
    await loadDaemon();
    await loadTasks();
    await loadHealth();
  } catch {
    /* 请求层已提示 */
  } finally {
    actionBusy.value = '';
  }
}

// ---------------- 创建实时保护任务 ----------------
const createOpen = ref(false);
const createSaving = ref(false);
const createError = ref('');
const createCandidates = ref<any[]>([]);
const createForm = reactive({
  interval: 180,
  mode: 'db_cdc',
  rpo: 300,
  taskId: '',
  transport: 'auto',
});

function candidateGroup(t: any): 'db' | 'file' {
  const dbType = String(t.db_type || '').toLowerCase();
  const mode = String(t.rt_mode || '').toLowerCase();
  const isDbMode = mode === '' || mode === 'auto' || mode === 'db_cdc';
  return ['mysql', 'mariadb', 'postgresql'].includes(dbType) && isDbMode ? 'db' : 'file';
}

function syncCreateMode() {
  const t = createCandidates.value.find((x) => String(x.id) === String(createForm.taskId));
  if (!t) return;
  const isDb = candidateGroup(t) === 'db';
  createForm.mode = isDb ? 'db_cdc' : 'file_polling';
  createForm.interval = isDb ? 60 : 180;
  const rpoRaw = t.rt_rpo_target_sec;
  createForm.rpo =
    rpoRaw === null || rpoRaw === undefined || rpoRaw === ''
      ? isDb
        ? 120
        : 300
      : Number(rpoRaw);
  let tp = 'auto';
  try {
    const eo = t.extra_options;
    const obj = typeof eo === 'string' ? JSON.parse(eo || '{}') : eo || {};
    tp = String(obj.rt_transport || 'auto').toLowerCase();
  } catch {
    tp = 'auto';
  }
  createForm.transport = tp === 'agent' || tp === 'platform' ? tp : 'auto';
}

async function openCreate() {
  createError.value = '';
  try {
    const res: any = await rtApi.tasksForCreate();
    const all = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
    createCandidates.value = all.filter((t: any) => {
      const enabled = t.enabled === undefined ? true : Boolean(Number(t.enabled));
      return enabled && !Number(t.rt_enabled);
    });
  } catch {
    createCandidates.value = [];
  }
  const deepTask = Number(route.query.task_id || 0);
  createForm.taskId = '';
  if (createCandidates.value.length) {
    const prefer = createCandidates.value.find((t) => Number(t.id) === deepTask);
    createForm.taskId = String((prefer || createCandidates.value[0]).id);
    syncCreateMode();
  }
  createOpen.value = true;
}

async function submitCreate() {
  createError.value = '';
  const taskId = Number(createForm.taskId || 0);
  if (!taskId) {
    createError.value = '请先选择一个备份任务';
    return;
  }
  const payload: Record<string, any> = {
    rt_enabled: 1,
    rt_interval_sec: Number(createForm.interval) || 180,
    rt_mode: createForm.mode || 'file_polling',
    rt_transport: createForm.transport || 'auto',
  };
  if (Number(createForm.rpo) > 0) payload.rt_rpo_target_sec = Number(createForm.rpo);
  createSaving.value = true;
  try {
    const res: any = await rtApi.updateConfig(taskId, payload);
    if (isApiError(res)) {
      createError.value = getApiErrorText(res, '开启失败');
      return;
    }
    createOpen.value = false;
    const st: any = await rtApi.status().catch(() => null);
    const running = st ? Boolean(st.running) : null;
    daemonRunning.value = running;
    if (running === false) {
      message.warning('已开启实时保护，但守护进程未启动，暂不会产生恢复点');
    } else {
      message.success('已开启实时保护，正在加载时间轴…');
    }
    selTaskId.value = taskId;
    cursorTs.value = '';
    plan.value = null;
    await loadTasks();
    selTaskId.value = taskId;
    await loadHealth();
    await loadTimeline();
  } catch (error: any) {
    const data = error?.response?.data;
    createError.value = `开启失败：${data?.error || data?.message || getErrorMessage(error)}`;
  } finally {
    createSaving.value = false;
  }
}

// ---------------- 恢复 ----------------
const recoverOpen = ref(false);
const recoverBusy = ref(false);
const recoverForm = reactive({
  dataDir: '',
  db: '',
  force: false,
  host: '',
  password: '',
  port: '',
  targetDir: '/tmp/rt_restore',
  user: '',
});

function openRecover() {
  if (!plan.value) {
    message.error('请先在时间轴上选择恢复时间点');
    return;
  }
  recoverOpen.value = true;
}

async function doRecover(dryRun: boolean) {
  if (!plan.value) return;
  const isFile = plan.value.kind === 'file';
  let target: Record<string, any> = {};
  if (isFile) {
    if (!dryRun && !recoverForm.targetDir.trim()) {
      message.error('请填写目标目录');
      return;
    }
    target = { target_dir: recoverForm.targetDir.trim() };
  } else {
    if (recoverForm.host.trim()) target.host = recoverForm.host.trim();
    if (recoverForm.port.trim()) target.port = Number(recoverForm.port);
    if (recoverForm.db.trim()) target.db = recoverForm.db.trim();
    if (recoverForm.user.trim()) target.user = recoverForm.user.trim();
    if (recoverForm.password) target.password = recoverForm.password;
    if (recoverForm.dataDir.trim()) target.data_dir = recoverForm.dataDir.trim();
  }
  recoverBusy.value = true;
  try {
    const res: any = await rtApi.recover({
      dry_run: dryRun,
      force: recoverForm.force,
      target,
      target_ts: cursorTs.value,
      task_id: selTaskId.value,
    });
    if (isApiError(res) || res?.ok === false) {
      message.error(`${res?.simulated ? '[仿真] ' : ''}${res?.message || getApiErrorText(res, '恢复失败')}`);
      return;
    }
    message.success(`${res?.simulated ? '[仿真] ' : ''}${res?.message || '恢复完成'}`);
    if (!dryRun) recoverOpen.value = false;
  } catch (error: any) {
    const data = error?.response?.data;
    message.error(`恢复失败：${data?.error || data?.message || getErrorMessage(error)}`);
  } finally {
    recoverBusy.value = false;
  }
}

// ---------------- 删除任务 ----------------
async function deleteTask() {
  const tid = Number(selTaskId.value);
  if (!tid) {
    message.warning('请先选择任务');
    return;
  }
  const picked = rtTasks.value.find((t) => Number(t.id) === tid) || {};
  const ok = await confirmAction({
    content: `任务「${picked.name || `任务 ${tid}`}」将被删除，连同其全部备份记录与实时恢复点，此操作不可恢复。`,
    danger: true,
    title: '确认删除该实时保护任务？',
  });
  if (!ok) return;
  actionBusy.value = 'delete';
  try {
    await withVerifyCode((code) =>
      rtApi.deleteTask(tid, code ? { verify_code: code } : undefined),
    );
    message.success('任务已删除');
    selTaskId.value = 0;
    cursorTs.value = '';
    plan.value = null;
    await loadDaemon();
    await loadTasks();
    await loadHealth();
    await loadTimeline();
  } catch (error: any) {
    const data = error?.response?.data;
    if (!data) message.error(`删除失败：${getErrorMessage(error)}`);
  } finally {
    actionBusy.value = '';
  }
}

// ---------------- Oracle 事务级精准还原 ----------------
const txnOpen = ref(false);
const txnLoading = ref(false);
const txnSegs = ref<any[]>([]);
const txnSeg = ref('');
const txnRows = ref<any[]>([]);
const txnDetail = ref<any[]>([]);
const txnDetailXid = ref('');
const txnPlan = ref<Record<string, any> | null>(null);
const txnPlanXid = ref('');
const txnBusy = ref('');

async function openTxn() {
  if (!selTaskId.value) {
    message.warning('请先选择实时任务');
    return;
  }
  txnOpen.value = true;
  txnSegs.value = [];
  txnRows.value = [];
  txnDetail.value = [];
  txnPlan.value = null;
  txnSeg.value = '';
  txnLoading.value = true;
  try {
    const d: any = await oracleTxnApi.segments(selTaskId.value);
    txnSegs.value = Array.isArray(d?.segments) ? d.segments : [];
    const first = txnSegs.value[0];
    if (first) {
      txnSeg.value = first.name;
      await loadTxns();
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    txnLoading.value = false;
  }
}

async function loadTxns() {
  if (!txnSeg.value) {
    message.warning('请先选择捕获段');
    return;
  }
  txnBusy.value = 'txns';
  txnDetail.value = [];
  txnPlan.value = null;
  try {
    const d: any = await oracleTxnApi.transactions(selTaskId.value, txnSeg.value);
    txnRows.value = Array.isArray(d?.transactions) ? d.transactions : [];
  } catch {
    txnRows.value = [];
  } finally {
    txnBusy.value = '';
  }
}

async function loadTxnDetail(xid: string) {
  txnDetailXid.value = xid;
  txnPlanXid.value = '';
  txnPlan.value = null;
  txnBusy.value = 'detail';
  try {
    const d: any = await oracleTxnApi.transaction(selTaskId.value, txnSeg.value, xid);
    txnDetail.value = Array.isArray(d?.events) ? d.events : [];
  } catch {
    txnDetail.value = [];
  } finally {
    txnBusy.value = '';
  }
}

async function previewRollback(xid: string) {
  txnPlanXid.value = xid;
  txnDetailXid.value = '';
  txnDetail.value = [];
  txnBusy.value = 'rollback-preview';
  try {
    const d: any = await oracleTxnApi.rollback({
      preview: true,
      segment: txnSeg.value,
      task_id: selTaskId.value,
      xid,
    });
    txnPlan.value = d?.plan || null;
  } catch {
    txnPlan.value = null;
  } finally {
    txnBusy.value = '';
  }
}

async function execRollback() {
  const xid = txnPlanXid.value;
  if (!xid || !txnPlan.value) return;
  const ok = await confirmAction({
    content: `${txnPlan.value.n_undo ?? 0} 条 UNDO 将直接在生产库执行（每条独立提交）。`,
    danger: true,
    title: `确认回滚事务 ${xid}？`,
  });
  if (!ok) return;
  txnBusy.value = 'rollback-exec';
  try {
    const r: any = await withVerifyCode((code) =>
      oracleTxnApi.rollback({
        confirm: true,
        preview: false,
        segment: txnSeg.value,
        task_id: selTaskId.value,
        xid,
        ...(code ? { verify_code: code } : {}),
      }),
    );
    const res = r?.result || {};
    const fails = (res.results || []).filter((x: any) => !x.ok);
    message.success(
      `回滚完成：执行 ${res.executed ?? 0} 条 / 失败 ${res.failed ?? 0} 条 · 耗时 ${res.duration_sec ?? 0}s`,
    );
    if (fails.length) {
      message.error(
        fails
          .slice(0, 5)
          .map((f: any) => `第${f.seq}项 ${f.table}: ${f.error || ''}`)
          .join('；'),
      );
    }
  } catch (error: any) {
    const data = error?.response?.data;
    message.error(`执行失败: ${data?.error || getErrorMessage(error)}`);
  } finally {
    txnBusy.value = '';
  }
}

// ---------------- 键盘选点 ----------------
function onKeydown(ev: KeyboardEvent) {
  if (activeTab.value !== 'rt') return;
  if (selectedIdx.value < 0) return;
  const tag = (ev.target as HTMLElement | null)?.tagName || '';
  if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
  if (ev.key === 'ArrowLeft') {
    ev.preventDefault();
    selectBucket(selectedIdx.value - 1);
  } else if (ev.key === 'ArrowRight') {
    ev.preventDefault();
    selectBucket(Math.min(selectedIdx.value + 1, buckets.value.length - 1));
  }
}

let refreshTimer: ReturnType<typeof setInterval> | null = null;

watch(
  () => route.query.tab,
  () => {
    /* activeTab 计算属性会自动响应；无需额外处理 */
  },
);

onMounted(async () => {
  const deepId = Number(route.query.task_id || 0);
  if (deepId > 0) selTaskId.value = deepId;
  await loadAll();
  if (deepId > 0 && !rtTasks.value.some((t) => Number(t.id) === deepId)) {
    await openCreate();
  }
  window.addEventListener('keydown', onKeydown);
  refreshTimer = setInterval(() => {
    void loadDaemon();
    void loadHealth();
  }, 15_000);
});

onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown);
  if (refreshTimer) clearInterval(refreshTimer);
});
</script>

<template>
  <PageContainer
    subtitle="持续捕获数据库日志与文件变更：按恢复点整库恢复到任意时刻，也可下钻到行级变更做精细化回滚"
    title="实时备份"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button type="primary" @click="openCreate">创建实时保护任务</Button>
        <Button :loading="actionBusy === 'reconcile'" @click="reconcile">对账</Button>
        <Button :loading="actionBusy === 'orphans'" @click="purgeOrphans">清理孤儿数据</Button>
        <Button :loading="loading" @click="loadAll()">刷新</Button>
      </div>
    </template>

    <Tabs v-model:activeKey="activeTab" class="aidbm-rt-tabs">
      <TabPane key="rt" tab="实时备份">
        <!-- 空状态 -->
        <div
          v-if="emptyTasks"
          class="rounded-lg border border-dashed p-8 text-center"
        >
          <div class="mb-2 text-base font-medium">尚未开启任何实时保护任务</div>
          <p class="mx-auto mb-4 max-w-2xl text-sm text-gray-500">
            实时保护在常规备份之外持续捕获变更，把 RPO 从「小时级」压缩到「秒级 / 分钟级」，并生成可任意选点的恢复点时间轴。
          </p>
          <div class="mb-4 grid grid-cols-1 gap-3 text-left md:grid-cols-3">
            <div class="rounded border border-gray-200 p-3 dark:border-gray-700">
              <div class="text-sm font-medium">1 挑一个已有备份任务</div>
              <div class="mt-1 text-xs text-gray-500">
                实时保护不新建任务，而是在已有备份任务上开启开关，沿用其连接信息与凭据。
              </div>
            </div>
            <div class="rounded border border-gray-200 p-3 dark:border-gray-700">
              <div class="text-sm font-medium">2 选择捕获模式</div>
              <div class="mt-1 text-xs text-gray-500">
                数据库走 db_cdc 日志流（秒级 PITR）；文件走 file_polling 变更轮询（分钟级）。
              </div>
            </div>
            <div class="rounded border border-gray-200 p-3 dark:border-gray-700">
              <div class="text-sm font-medium">3 守护进程持续产出恢复点</div>
              <div class="mt-1 text-xs text-gray-500">
                恢复点自动落入时间轴，可点选任意时刻做 PITR 恢复，并实时监控 RPO 达标率。
              </div>
            </div>
          </div>
          <div class="flex flex-wrap justify-center gap-2">
            <Button type="primary" @click="openCreate">创建实时保护任务</Button>
            <Button @click="router.push('/tasks')">去备份任务页</Button>
          </div>
          <div class="mt-3 text-xs text-gray-500">
            若备份任务列表也为空，请先到「数据库备份 / 文件备份」页创建一个备份任务。
          </div>
        </div>

        <!-- 守护状态 -->
        <div
          class="mb-3 flex flex-wrap items-center gap-4 rounded-lg border border-teal-200 bg-teal-50 px-3 py-2 text-sm dark:border-teal-800 dark:bg-teal-950"
        >
          <span>守护状态：<b>{{ daemon.running ? '运行中' : daemon.enabled ? '已停止' : '总开关关闭 (RT_BACKUP_ENABLED=0)' }}</b></span>
          <span>驱动：<b>{{ daemon.driver || '-' }}</b></span>
          <span>
            在管任务：<b>{{ daemon.worker_count || 0 }}{{ daemon.breach_count ? `（${daemon.breach_count} 个 RPO 超标）` : '' }}</b>
          </span>
          <span>Tick：<b>{{ daemon.tick_count || 0 }} 次 / {{ daemon.tick_interval_sec || 0 }}s</b></span>
          <span>最近心跳：<b>{{ formatDateTime(daemon.last_tick_at) }}</b></span>
          <span class="ml-auto flex gap-2">
            <Button :loading="actionBusy === 'start'" type="primary" @click="startDaemon">启动</Button>
            <Button :loading="actionBusy === 'stop'" @click="stopDaemon">停止</Button>
          </span>
        </div>

        <Alert
          v-if="daemonRunning === false"
          class="mb-3"
          message="守护进程未启动，实时保护暂不产生恢复点"
          show-icon
          type="warning"
        >
          <template #action>
            <Button size="small" @click="startDaemon">启动守护</Button>
          </template>
        </Alert>

        <template v-if="!emptyTasks">
          <!-- 健康统计 -->
          <div class="mb-3 grid grid-cols-2 gap-3 lg:grid-cols-4">
            <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
              <div class="text-xs text-gray-500">受保护任务</div>
              <div class="text-2xl font-semibold">{{ health.summary?.total ?? 0 }}</div>
              <div class="text-xs text-gray-500">
                绿 {{ health.summary?.green ?? 0 }} · 黄 {{ health.summary?.yellow ?? 0 }} · 红
                {{ health.summary?.red ?? 0 }} · 未知 {{ health.summary?.unknown ?? 0 }}
              </div>
            </div>
            <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
              <div class="text-xs text-gray-500">RPO 达标率</div>
              <div class="text-2xl font-semibold">{{ health.summary?.rpo_compliance_pct ?? 0 }}%</div>
              <div class="text-xs text-gray-500">
                {{ health.summary?.breach ? `${health.summary.breach} 个任务 RPO 超标` : '全部达标' }}
              </div>
            </div>
            <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
              <div class="text-xs text-gray-500">今日恢复点</div>
              <div class="text-2xl font-semibold">{{ health.summary?.rp_count_today ?? 0 }}</div>
              <div class="text-xs text-gray-500">今日产出 {{ health.summary?.bytes_today_human || '0 B' }}</div>
            </div>
            <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
              <div class="text-xs text-gray-500">当前任务实际 RPO</div>
              <div class="text-2xl font-semibold">
                {{ currentHealth ? formatDurationText(currentHealth.rpo_actual_sec) : '-' }}
              </div>
              <div class="text-xs text-gray-500">
                {{
                  currentHealth
                    ? `目标 ${formatDurationText(currentHealth.rpo_target_sec)} · 守护 ${currentHealth.daemon_status || '-'}${currentHealth.degrade_reason ? `（${currentHealth.degrade_reason}）` : ''}`
                    : selTaskId
                      ? '该任务暂无实时状态'
                      : '请选择任务'
                }}
              </div>
            </div>
          </div>

          <!-- 时间轴 -->
          <div class="mb-3 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
            <div class="mb-2 font-medium">恢复点时间轴</div>
            <div class="mb-2 grid grid-cols-1 items-end gap-3 md:grid-cols-5">
              <div class="md:col-span-2">
                <div class="mb-1 text-sm">实时保护任务</div>
                <Select v-model:value="selTaskId" class="w-full" @change="onTaskChange">
                  <SelectOption v-for="t in rtTasks" :key="t.id" :value="Number(t.id)">
                    {{ taskLabel(t) }}
                  </SelectOption>
                </Select>
              </div>
              <div>
                <div class="mb-1 text-sm">时间范围</div>
                <Select v-model:value="rangeSec" class="w-full" @change="loadTimeline">
                  <SelectOption :value="3600">最近 1 小时</SelectOption>
                  <SelectOption :value="21600">最近 6 小时</SelectOption>
                  <SelectOption :value="86400">最近 24 小时</SelectOption>
                  <SelectOption :value="259200">最近 3 天</SelectOption>
                  <SelectOption :value="604800">最近 7 天</SelectOption>
                  <SelectOption :value="0">全部可恢复窗口</SelectOption>
                </Select>
              </div>
              <div>
                <div class="mb-1 text-sm">分桶精度</div>
                <Select v-model:value="bucketCount" class="w-full" @change="loadTimeline">
                  <SelectOption :value="60">60 格（粗）</SelectOption>
                  <SelectOption :value="120">120 格</SelectOption>
                  <SelectOption :value="240">240 格（细）</SelectOption>
                </Select>
              </div>
              <div class="flex flex-wrap gap-2">
                <Button
                  :disabled="!selTaskId"
                  :loading="actionBusy === 'trigger'"
                  class="flex-1"
                  @click="triggerNow"
                >
                  立即捕获
                </Button>
                <Button :disabled="!selTaskId" class="flex-1" danger @click="deleteTask">
                  删除
                </Button>
              </div>
            </div>

            <div class="mb-1 text-xs text-gray-500">{{ coverageText }}</div>
            <div class="flex h-32 items-end gap-px overflow-hidden rounded border border-gray-200 bg-gradient-to-t from-gray-50 to-white px-1 dark:border-gray-700 dark:from-gray-900 dark:to-gray-800">
              <div v-if="!buckets.length" class="w-full self-center text-center text-xs text-gray-400">
                该时间范围内没有恢复点
              </div>
              <div
                v-for="(b, i) in buckets"
                :key="i"
                class="relative flex h-full flex-1 cursor-pointer items-end"
                :class="{
                  'bg-amber-100 dark:bg-amber-900': b.has_gap,
                  'ring-2 ring-red-500': selectedIdx === i,
                }"
                :title="`${formatDateTime(b.ts)} | 恢复点 ${b.count || 0} 个 | ${formatBytes(b.bytes || 0)}`"
                @click="selectBucket(i)"
              >
                <div
                  class="w-full rounded-t"
                  :class="Number(b.count || 0) > 0 ? 'bg-teal-600' : 'bg-gray-300'"
                  :style="{
                    height:
                      Number(b.count || 0) > 0
                        ? `${Math.max(6, Math.round((Number(b.count || 0) * 100) / maxBucketCount))}%`
                        : '2px',
                  }"
                ></div>
              </div>
            </div>
            <div class="mt-1 flex justify-between text-xs text-gray-500">
              <span>{{ formatDateTime(timeline.start) }}</span>
              <span>
                共 {{ timeline.total || 0 }} 个恢复点 · {{ formatBytes(timeline.total_bytes || 0) }}{{ timeline.gaps?.length ? ` · ${timeline.gaps.length} 处缺口` : '' }}
              </span>
              <span>{{ formatDateTime(timeline.end || axisEndTs) }}</span>
            </div>
            <div class="mt-2 flex flex-wrap gap-4 text-xs text-gray-500">
              <span><i class="mr-1 inline-block h-2.5 w-2.5 rounded-sm bg-teal-600"></i>恢复点密度</span>
              <span><i class="mr-1 inline-block h-2.5 w-2.5 rounded-sm bg-amber-200"></i>缺口区间（该时段无有效恢复点）</span>
              <span><i class="mr-1 inline-block h-2.5 w-2.5 rounded-sm bg-gray-300"></i>无数据</span>
              <span class="ml-auto">点击柱体选点 · 支持键盘 ← → 微调</span>
            </div>
          </div>

          <!-- 选点详情 + 恢复 -->
          <div class="grid grid-cols-1 gap-3 lg:grid-cols-12">
            <div class="rounded-lg border border-gray-200 p-3 lg:col-span-5 dark:border-gray-700">
              <div class="mb-2 font-medium">已选恢复时间点</div>
              <div class="mb-2 font-mono text-base font-semibold text-teal-700">
                {{ cursorTs ? formatDateTime(cursorTs) : '尚未选点' }}
              </div>
              <div class="mb-1 text-sm text-gray-600">{{ planSummary }}</div>
              <div class="mb-1 text-sm text-gray-500">{{ planChainText }}</div>
              <div class="mb-3 text-sm">
                <Tag v-if="planGapText" color="warning">{{ planGapText }}</Tag>
              </div>
              <div class="flex flex-wrap gap-2">
                <Button
                  :disabled="!plan || planLoading"
                  :loading="planLoading"
                  type="primary"
                  @click="openRecover"
                >
                  恢复到此刻
                </Button>
                <Button @click="jumpLatest">跳到最新</Button>
                <Button :disabled="!selTaskId" @click="openTxn">事务浏览</Button>
              </div>
            </div>
            <div class="rounded-lg border border-gray-200 p-3 lg:col-span-7 dark:border-gray-700">
              <div class="mb-2 font-medium">恢复点明细（最近 200 条）</div>
              <div class="max-h-96 overflow-auto">
                <table class="w-full text-sm">
                  <thead>
                    <tr class="text-left text-gray-500">
                      <th class="py-1 pr-2">时间</th>
                      <th class="py-1 pr-2">类型</th>
                      <th class="py-1 pr-2">位点 / 变更</th>
                      <th class="py-1 pr-2">大小</th>
                      <th class="py-1 pr-2">校验</th>
                      <th class="py-1 text-right">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-if="!points.length">
                      <td class="py-4 text-center text-gray-400" colspan="6">
                        {{ selTaskId ? '该时间范围内没有恢复点' : '请选择任务' }}
                      </td>
                    </tr>
                    <tr v-for="p in pagedPoints" :key="p.pit_at" class="border-t border-gray-100 dark:border-gray-800">
                      <td class="py-1 pr-2 font-mono text-xs">{{ formatDateTime(p.pit_at) }}</td>
                      <td class="py-1 pr-2">
                        <Tag>{{ kindLabel(p.rp_kind) }}</Tag>
                        <Tag v-if="p.is_simulated" color="warning">仿真</Tag>
                      </td>
                      <td class="py-1 pr-2 font-mono text-xs">{{ p.position_label || '-' }}</td>
                      <td class="py-1 pr-2 text-xs">{{ formatBytes(p.size_bytes || 0) }}</td>
                      <td class="py-1 pr-2 text-xs">{{ p.verified ? '已校验' : '-' }}</td>
                      <td class="py-1 text-right">
                        <Button
                          size="small"
                          @click="selectPoint(p.pit_at)"
                        >
                          选此点
                        </Button>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div v-if="points.length > PAGE_SIZE" class="mt-2 flex justify-end">
                <Pagination
                  v-model:current="pointsPage"
                  :page-size="PAGE_SIZE"
                  :show-size-changer="false"
                  :total="points.length"
                  size="small"
                />
              </div>
            </div>
          </div>
        </template>
      </TabPane>

      <TabPane key="cdc" tab="CDC 变更明细">
        <CdcPanel v-if="activeTab === 'cdc'" />
      </TabPane>
    </Tabs>

    <!-- 创建实时保护任务 -->
    <Modal
      v-model:open="createOpen"
      :confirm-loading="createSaving"
      ok-text="开启实时保护"
      cancel-text="取消"
      title="创建实时保护任务"
      width="720px"
      @ok="submitCreate"
    >
      <Alert
        class="mb-3"
        type="info"
      >
        <template #message>
          实时保护<strong>不会新建备份任务</strong>，而是在已有备份任务上置 <code>rt_enabled=1</code> 并创建实时扩展行，沿用其连接信息。
        </template>
      </Alert>
      <Alert
        v-if="!createCandidates.length"
        class="mb-3"
        message="暂无可开启实时保护的备份任务。可前往「库表数据」或「文件目录」页创建备份任务。"
        show-icon
        type="warning"
      />
      <template v-if="createCandidates.length">
        <div class="mb-3">
          <div class="mb-1 text-sm">选择备份任务 *</div>
          <Select v-model:value="createForm.taskId" class="w-full" @change="syncCreateMode">
            <SelectOption v-for="t in createCandidates" :key="t.id" :value="String(t.id)">
              {{ t.name }}（{{ dbDisplayName(t.db_type) }}{{ t.host ? ` · ${t.host}${t.port ? `:${t.port}` : ''}` : '' }} · 目标 RPO {{ t.rt_rpo_target_sec ? formatDurationText(t.rt_rpo_target_sec) : '未设定' }}）
            </SelectOption>
          </Select>
          <div class="mt-1 text-xs text-gray-500">
            按「数据库 · 秒级日志 PITR」与「文件 · 分钟级变更捕获」分组；括号内为该任务的目标 RPO。
          </div>
        </div>
        <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
          <div>
            <div class="mb-1 text-sm">捕获模式 *</div>
            <Select v-model:value="createForm.mode" class="w-full">
              <SelectOption value="db_cdc">db_cdc · 数据库日志流</SelectOption>
              <SelectOption value="file_polling">file_polling · 文件变更轮询</SelectOption>
              <SelectOption value="auto">auto · 按引擎自动选择</SelectOption>
            </Select>
          </div>
          <div>
            <div class="mb-1 text-sm">捕获间隔（秒）</div>
            <InputNumber v-model:value="createForm.interval" :min="5" :step="5" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">目标 RPO（秒）</div>
            <InputNumber v-model:value="createForm.rpo" :min="5" :step="5" class="w-full" />
          </div>
        </div>
        <div class="mt-3">
          <div class="mb-1 text-sm">日志采集通道</div>
          <Select v-model:value="createForm.transport" class="w-full">
            <SelectOption value="auto">自动（平台直连优先，不可用转 Agent）</SelectOption>
            <SelectOption value="platform">平台直连（需平台侧有 mysqlbinlog）</SelectOption>
            <SelectOption value="agent">Agent 通道（源端 Agent 代采，平台免装客户端）</SelectOption>
          </Select>
          <div class="mt-1 text-xs text-gray-500">
            仅 MySQL/MariaDB 的 binlog 采集生效；其它库型走各自的原生日志通道。
          </div>
        </div>
      </template>
      <Alert v-if="createError" class="mt-3" :message="createError" show-icon type="error" />
    </Modal>

    <!-- 恢复确认 -->
    <Modal
      v-model:open="recoverOpen"
      :confirm-loading="recoverBusy"
      title="按时间点恢复（PITR）"
      width="760px"
    >
      <Alert
        class="mb-3"
        message="恢复会覆盖目标端数据，请确认目标信息无误。演示模式（DEMO_MODE=on）下仅做仿真校验，不写目标端。"
        show-icon
        type="warning"
      />
      <div class="mb-3">
        <div class="text-xs text-gray-500">恢复目标时间点</div>
        <div class="font-mono text-base font-semibold text-teal-700">
          {{ cursorTs ? formatDateTime(cursorTs) : '-' }}
        </div>
        <div class="text-sm text-gray-600">{{ planSummary }}</div>
      </div>
      <template v-if="plan?.kind === 'file'">
        <div class="mb-2">
          <div class="mb-1 text-sm">目标目录 *</div>
          <Input v-model:value="recoverForm.targetDir" placeholder="/tmp/rt_restore" />
          <div class="text-xs text-gray-500">
            恢复链将按「基准全量 → 增量（时间升序）」顺序解包到该目录。
          </div>
        </div>
      </template>
      <template v-else>
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div>
            <div class="mb-1 text-sm">目标主机</div>
            <Input v-model:value="recoverForm.host" placeholder="留空=原地恢复" />
          </div>
          <div>
            <div class="mb-1 text-sm">端口</div>
            <Input v-model:value="recoverForm.port" placeholder="3306" />
          </div>
          <div>
            <div class="mb-1 text-sm">数据库</div>
            <Input v-model:value="recoverForm.db" placeholder="留空=沿用任务配置" />
          </div>
          <div>
            <div class="mb-1 text-sm">用户名</div>
            <Input v-model:value="recoverForm.user" placeholder="留空=沿用任务配置" />
          </div>
          <div>
            <div class="mb-1 text-sm">密码</div>
            <Input v-model:value="recoverForm.password" placeholder="留空=沿用任务配置" type="password" />
          </div>
          <div>
            <div class="mb-1 text-sm">PG 数据目录（data_dir）</div>
            <Input v-model:value="recoverForm.dataDir" placeholder="仅 PostgreSQL PITR 需要" />
          </div>
        </div>
      </template>
      <div class="mt-3">
        <Checkbox v-model:checked="recoverForm.force">
          恢复链不完整时强制恢复（尽力而为，可能得到不一致的数据）
        </Checkbox>
      </div>
      <div class="mt-3">
        <div class="mb-1 text-sm">恢复链预览</div>
        <pre class="max-h-48 overflow-auto rounded bg-gray-50 p-2 font-mono text-xs whitespace-pre-wrap dark:bg-gray-800">{{ recoverChainText }}</pre>
      </div>
      <div class="mt-3 flex justify-end gap-2">
        <Button @click="recoverOpen = false">取消</Button>
        <Button :loading="recoverBusy" @click="doRecover(true)">仅校验（Dry Run）</Button>
        <Button :loading="recoverBusy" type="primary" @click="doRecover(false)">确认恢复</Button>
      </div>
    </Modal>

    <!-- Oracle 事务级精准还原 -->
    <Modal
      v-model:open="txnOpen"
      :footer="null"
      title="事务级精准还原（Oracle LogMiner）"
      width="960px"
    >
      <div class="mb-3 flex flex-wrap items-end gap-2">
        <div class="min-w-80 flex-1">
          <div class="mb-1 text-xs">捕获段</div>
          <Select v-model:value="txnSeg" class="w-full">
            <SelectOption value="">暂无捕获段（Oracle 实时捕获未产生数据）</SelectOption>
            <SelectOption v-for="s in txnSegs" :key="s.name" :value="s.name">
              {{ s.dir }}/{{ s.name }}（{{ formatBytes(s.size_bytes || 0) }}）
            </SelectOption>
          </Select>
        </div>
        <Button :loading="txnBusy === 'txns'" @click="loadTxns">加载事务</Button>
      </div>

      <div class="max-h-72 overflow-auto">
        <table v-if="txnRows.length" class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-2">事务 XID</th>
              <th class="py-1 pr-2">时间</th>
              <th class="py-1 pr-2">SCN</th>
              <th class="py-1 pr-2">操作</th>
              <th class="py-1 pr-2">对象表</th>
              <th class="py-1 text-right"></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="t in txnRows" :key="t.xid" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-1 pr-2 text-xs">
                <code>{{ t.xid }}</code>
                <span v-if="t.xid === '-'" class="ml-1 text-gray-400">(旧段无XID)</span>
              </td>
              <td class="py-1 pr-2 text-xs">{{ String(t.start_ts || '').slice(0, 19) }}</td>
              <td class="py-1 pr-2 text-xs">{{ t.first_scn ?? '-' }}</td>
              <td class="py-1 pr-2 text-xs">
                插{{ t.n_insert ?? 0 }} / 改{{ t.n_update ?? 0 }} / 删{{ t.n_delete ?? 0 }}{{ t.n_ddl ? ` / DDL ${t.n_ddl}` : '' }}
              </td>
              <td class="py-1 pr-2 text-xs">
                {{ (t.tables || []).slice(0, 3).join(', ') }}{{ (t.tables || []).length > 3 ? ` 等${t.tables.length}表` : '' }}
              </td>
              <td class="whitespace-nowrap py-1 text-right">
                <Button class="mr-1" size="small" @click="loadTxnDetail(t.xid)">明细</Button>
                <Button danger size="small" @click="previewRollback(t.xid)">回滚</Button>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-else class="py-3 text-center text-xs text-gray-500">
          {{ txnLoading || txnBusy === 'txns' ? '加载中…' : '选择段后点「加载事务」。' }}
        </div>
      </div>

      <div v-if="txnDetail.length" class="mt-3 max-h-64 overflow-auto">
        <div class="mb-1 text-sm font-medium">
          事务 <code>{{ txnDetailXid }}</code> 时间轴（SCN 升序，共 {{ txnDetail.length }} 条）
        </div>
        <table class="w-full text-xs">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-2">SCN</th>
              <th class="py-1 pr-2">时间</th>
              <th class="py-1 pr-2">表</th>
              <th class="py-1 pr-2">操作</th>
              <th class="py-1 pr-2">SQL_REDO</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(e, i) in txnDetail.slice(0, 200)" :key="i" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-1 pr-2">{{ e.scn }}</td>
              <td class="py-1 pr-2">{{ String(e.ts || '').slice(0, 19) }}</td>
              <td class="py-1 pr-2">{{ e.owner }}.{{ e.table }}</td>
              <td class="py-1 pr-2">{{ e.op }}</td>
              <td class="max-w-96 break-all py-1 pr-2"><code>{{ String(e.redo || '').slice(0, 300) }}</code></td>
            </tr>
          </tbody>
        </table>
        <div v-if="txnDetail.length > 200" class="mt-1 text-xs text-gray-500">
          仅显示前 200 条 / 共 {{ txnDetail.length }} 条
        </div>
      </div>

      <div v-if="txnPlan" class="mt-3">
        <Alert
          class="mb-2"
          :message="`事务 ${txnPlanXid} 回滚计划：${txnPlan.n_undo ?? 0} 条 UNDO（${txnPlan.order || ''}），${txnPlan.n_skip ?? 0} 条不可撤销（DDL 等无 SQL_UNDO，将跳过）。执行将直接修改生产库，每条 UNDO 独立提交。`"
          show-icon
          type="warning"
        />
        <div class="max-h-56 overflow-auto">
          <table class="w-full text-xs">
            <thead>
              <tr class="text-left text-gray-500">
                <th class="py-1 pr-2">#</th>
                <th class="py-1 pr-2">表</th>
                <th class="py-1 pr-2">操作</th>
                <th class="py-1 pr-2">SQL_UNDO</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="s in (txnPlan.statements || []).slice(0, 100)" :key="s.seq" class="border-t border-gray-100 dark:border-gray-800">
                <td class="py-1 pr-2">{{ s.seq }}</td>
                <td class="py-1 pr-2">{{ s.table }}</td>
                <td class="py-1 pr-2">{{ s.op }}</td>
                <td class="max-w-96 break-all py-1 pr-2"><code>{{ String(s.undo_sql || '').slice(0, 260) }}</code></td>
              </tr>
            </tbody>
          </table>
        </div>
        <div
          v-for="s in txnPlan.skipped || []"
          :key="`skip-${s.scn}`"
          class="mt-1 text-xs text-gray-500"
        >
          SCN {{ s.scn }} {{ s.table }} {{ s.op }}：{{ s.reason }}
        </div>
        <div class="mt-2 text-right">
          <Button
            :loading="txnBusy === 'rollback-exec'"
            danger
            @click="execRollback"
          >
            确认执行回滚
          </Button>
        </div>
      </div>
    </Modal>
  </PageContainer>
</template>
