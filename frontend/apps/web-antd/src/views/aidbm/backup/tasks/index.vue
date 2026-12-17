<script lang="ts" setup>
/**
 * /tasks 库表数据（旧 tasks.html + app.js 901–3036 + _db_adapters_panel.html）。
 * 两个标签：备份任务（列表/批量/向导/清理/预检/日志/导入）与数据库类型（可插拔适配器）。
 * 支持深链：?db_type=<类型>、?focus=<任务id>、?tab=dbtypes；tab 变化同步到路由 query。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import {
  Button,
  Modal,
  Popconfirm,
  Table,
  TabPane,
  Tabs,
  Tag,
  message,
} from 'ant-design-vue';

import { tasksApi } from '#/api/aidbm/backup';
import { fetchMe } from '#/aidbm/session';
import { PageContainer } from '#/components/aidbm';
import { downloadByUrl, formatDateTime } from '#/utils/aidbm';

import LiveLogModal from '../components/LiveLogModal.vue';
import PrecheckModal from '../components/PrecheckModal.vue';
import VerifyGate from '../components/VerifyGate.vue';
import CleanupModal from './components/CleanupModal.vue';
import DbAdaptersPanel from './components/DbAdaptersPanel.vue';
import TaskWizard from './components/TaskWizard.vue';

defineOptions({ name: 'AidbmBackupTasksPage' });

const route = useRoute();
const router = useRouter();

const loading = ref(false);
const tasks = ref<any[]>([]);
const currentPage = ref(1);
const selectedRowKeys = ref<Array<number | string>>([]);
const focusId = ref<any>(null);
const activeTab = ref('tasks');
const canManageDbTypes = ref(false);

const wizardRef = ref<any>(null);
const cleanupRef = ref<any>(null);
const liveLogRef = ref<any>(null);
const precheckRef = ref<any>(null);
const gateRef = ref<any>(null);

const importOpen = ref(false);
const importReport = ref<any>(null);

const columns = [
  { key: 'index', title: '#', width: 54 },
  { key: 'biz', title: '业务系统', width: 130 },
  { key: 'name', title: '名称' },
  { key: 'type', title: '类型', width: 110 },
  { key: 'host', title: '备份 IP', width: 140 },
  { key: 'portdb', title: '端口/库', width: 120 },
  { key: 'btype', title: '备份类型', width: 90 },
  { key: 'bmode', title: '备份模式', width: 110 },
  { key: 'sched', title: '调度', width: 190 },
  { key: 'status', title: '状态', width: 150 },
  { key: 'last', title: '上次运行', width: 160 },
  { key: 'next', title: '下次备份时间', width: 160 },
  { key: 'lastok', title: '上次成功执行', width: 160 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 320 },
];

const qDbType = computed(() => {
  const v = route.query.db_type;
  return typeof v === 'string' ? v : '';
});

const pageTitle = computed(() =>
  qDbType.value && /(^|,)(docker|k8s)(,|$)/.test(qDbType.value) ? '容器/K8s备份' : '数据库备份',
);

const selectedCount = computed(() => selectedRowKeys.value.length);

const kpi = computed(() => {
  const list = tasks.value || [];
  return {
    total: list.length,
    enabled: list.filter((t: any) => t.enabled).length,
    ok: list.filter((t: any) => (t.last_status || '') === 'success').length,
    failed: list.filter((t: any) => (t.last_status || '') === 'failed').length,
    running: list.filter((t: any) => ['running', 'pending'].includes(t.last_status || '')).length,
  };
});

const rowSelection = computed(() => ({
  preserveSelectedRowKeys: true,
  selectedRowKeys: selectedRowKeys.value,
  onChange: (keys: Array<number | string>) => {
    selectedRowKeys.value = keys;
  },
}));

const focusKey = computed(() => {
  const v = route.query.focus;
  const s = typeof v === 'string' ? v.replace(/\D/g, '') : '';
  return s ? Number(s) : null;
});

function scheduleText(task: any): string {
  if (task.mixed_backup) {
    const part = (label: string, type: string, expr: string, interval: any) =>
      type === 'cron'
        ? `${label} ${expr || '-'}`
        : type === 'interval'
          ? `${label} 每 ${interval || '?'} 分钟`
          : `${label} 手动`;
    return `组合 ${part('全', task.full_schedule_type, task.full_schedule_expr, task.full_schedule_expr)} / ${part(
      '增',
      task.incremental_schedule_type,
      task.incremental_schedule_expr,
      task.incremental_schedule_expr,
    )}`;
  }
  if (task.schedule_type === 'cron') return `cron ${task.cron_expr || '-'}`;
  if (task.schedule_type === 'interval') return `每 ${task.interval_minutes || '?'} 分钟`;
  return '手动';
}

function statusOf(task: any) {
  const s = String(task?.last_status || 'never');
  return {
    color: s === 'success' ? 'success' : s === 'failed' ? 'error' : s === 'running' ? 'processing' : 'default',
    text: s === 'success' ? '成功' : s === 'failed' ? '失败' : s === 'running' ? '运行中' : s === 'simulated' ? '仿真' : s === 'cancelled' ? '已停止' : '未运行',
  };
}

async function load() {
  loading.value = true;
  try {
    const params: Record<string, any> = qDbType.value
      ? { db_type: qDbType.value }
      : { db_type_exclude: 'file,vm,object_storage,synology,docker,k8s' };
    const list: any = await tasksApi.list(params);
    tasks.value = Array.isArray(list) ? list : [];
    if (focusKey.value != null) {
      focusId.value = focusKey.value;
      const idx = tasks.value.findIndex((t: any) => Number(t.id) === focusKey.value);
      if (idx >= 0) currentPage.value = Math.floor(idx / 10) + 1;
      setTimeout(() => {
        focusId.value = null;
      }, 3000);
    }
  } catch {
    tasks.value = [];
  } finally {
    loading.value = false;
  }
}

function onTableChange(p: any) {
  currentPage.value = p?.current || 1;
}

function customRow(record: any) {
  return {
    'data-task-id': String(record.id),
    style:
      focusId.value != null && Number(record.id) === focusId.value
        ? { backgroundColor: '#fff3cd' }
        : {},
  };
}

function openCreate() {
  void wizardRef.value?.open(null);
}

async function openEdit(task: any) {
  try {
    const t: any = await tasksApi.get(task.id);
    if (!t || t.error) {
      message.error(`加载任务失败：${t?.error || '任务不存在'}`);
      return;
    }
    await wizardRef.value?.open(t);
  } catch {
    /* 请求层已提示 */
  }
}

async function doRun(id: any) {
  try {
    const r: any = await tasksApi.run(id, { async: true });
    message.info(
      r?.accepted ? '已提交并行执行队列，可在备份记录页查看进度' : `备份完成：${r?.status || '-'}`,
    );
    await load();
    setTimeout(load, 2000);
  } catch {
    /* 请求层已提示 */
  }
}

function askRun(id: any) {
  Modal.confirm({
    cancelText: '取消',
    content: '将把该任务提交到并行执行队列，可连续对多个任务发起备份，确认继续？',
    okText: '立即备份',
    title: '确认立即备份？',
    onOk: () => doRun(id),
  });
}

function onPrecheckRun(taskId: any) {
  askRun(taskId);
}

async function stopTask(task: any) {
  try {
    const r: any = await tasksApi.stop(task.id);
    message.warning(r?.message || '停止指令已发出');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function retryTask(task: any) {
  try {
    const r: any = await tasksApi.retry(task.id);
    message.info(
      r?.accepted ? '已提交并行执行队列，可在备份记录页查看进度' : `重试完成：${r?.status || '-'}`,
    );
    await load();
    setTimeout(load, 2000);
  } catch {
    /* 请求层已提示 */
  }
}

async function cloneTask(task: any) {
  try {
    const r: any = await tasksApi.clone(task.id);
    message.success(r?.message || '已克隆');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function removeTask(task: any) {
  const res = await gateRef.value?.run((code: string | undefined) =>
    tasksApi.remove(task.id, code, { silent: true }),
  );
  if (res !== undefined) {
    message.success('已删除');
    await load();
  }
}

function quickBackup() {
  const ids = selectedRowKeys.value;
  Modal.confirm({
    cancelText: '取消',
    content: `${
      ids.length ? `立即对勾选的 ${ids.length} 个任务并行执行全量备份？` : '立即对全部启用任务并行执行全量备份？'
    }\n任务将同时提交并行执行队列，可在备份记录页查看进度。`,
    okText: '一键备份',
    title: '一键备份',
    onOk: async () => {
      try {
        const d: any = await tasksApi.quickBackup(ids);
        if (d?.triggered > 0) {
          message.success(
            `${d?.message || '一键备份已触发'}${
              d.triggered === d.total ? '' : `（${d.triggered}/${d.total}）`
            }`,
          );
        } else {
          message.warning(
            `${d?.message || '一键备份已触发'}${
              d.triggered === d.total ? '' : `（${d.triggered}/${d.total}）`
            }`,
          );
        }
        setTimeout(load, 1500);
      } catch {
        /* 请求层已提示 */
      }
    },
  });
}

function doImport() {
  const inp = document.createElement('input');
  inp.type = 'file';
  inp.accept = '.xlsx,.xlsm,.csv';
  inp.onchange = async () => {
    if (!inp.files?.[0]) return;
    try {
      const d: any = await tasksApi.importTasks(inp.files[0]);
      importReport.value = d;
      importOpen.value = true;
      await load();
    } catch {
      /* 请求层已提示 */
    }
  };
  inp.click();
}

const importErrors = computed<string[]>(() =>
  Array.isArray(importReport.value?.errors) ? importReport.value.errors : [],
);
const importNames = computed<string[]>(() =>
  Array.isArray(importReport.value?.created_names) ? importReport.value.created_names : [],
);

// ---------------- 标签与路由同步 ----------------
function setTabFromRoute() {
  const t = route.query.tab;
  activeTab.value = t === 'dbtypes' && canManageDbTypes.value ? 'dbtypes' : 'tasks';
}

function onTabChange(key: string | number) {
  const next = String(key);
  activeTab.value = next;
  const q: Record<string, any> = { ...route.query };
  if (next === 'dbtypes') q.tab = 'dbtypes';
  else delete q.tab;
  void router.replace({ path: route.path, query: q });
}

watch(
  () => route.query.tab,
  () => setTabFromRoute(),
);

watch(
  () => route.query.db_type,
  () => {
    currentPage.value = 1;
    void load();
  },
);

watch(
  () => route.query.focus,
  () => {
    void load();
  },
);

let autoTimer: null | ReturnType<typeof setInterval> = null;

function anyModalOpen(): boolean {
  const wraps = Array.from(document.querySelectorAll('.ant-modal-wrap'));
  return wraps.some((el) => (el as HTMLElement).style.display !== 'none');
}

function startAutoRefresh() {
  if (autoTimer) return;
  autoTimer = setInterval(() => {
    if (document.hidden) return;
    if (anyModalOpen()) return;
    void load();
  }, 30_000);
}

onMounted(async () => {
  try {
    const me: any = await fetchMe();
    const perms: string[] = Array.isArray(me?.permissions) ? me.permissions : [];
    canManageDbTypes.value = perms.includes('backup.dbtypes.manage');
  } catch {
    canManageDbTypes.value = false;
  }
  setTabFromRoute();
  await load();
  startAutoRefresh();
});

onUnmounted(() => {
  if (autoTimer) clearInterval(autoTimer);
});
</script>

<template>
  <PageContainer subtitle="配置数据库连接、备份类型与调度策略" :title="pageTitle">
    <template #extra>
      <Button @click="cleanupRef?.open()">定期清理</Button>
      <Button @click="quickBackup">
        一键备份
        <span v-if="selectedCount" class="ml-1 text-xs text-gray-500">（{{ selectedCount }}）</span>
      </Button>
      <Button :loading="loading" @click="load">刷新</Button>
      <Button @click="doImport">导入</Button>
      <Button @click="downloadByUrl(tasksApi.templateUrl('db'))">模板</Button>
      <Button type="primary" @click="openCreate">新建任务</Button>
    </template>

    <Tabs :active-key="activeTab" @change="onTabChange">
      <TabPane key="tasks" tab="备份任务">
        <div v-if="tasks.length" class="mb-3 grid grid-cols-2 gap-2 md:grid-cols-5">
          <div class="rounded border p-2">
            <div class="text-xs text-gray-500">任务总数</div>
            <div class="text-xl font-semibold">{{ kpi.total }}</div>
          </div>
          <div class="rounded border p-2">
            <div class="text-xs text-gray-500">已启用</div>
            <div class="text-xl font-semibold">{{ kpi.enabled }}</div>
          </div>
          <div class="rounded border p-2">
            <div class="text-xs text-gray-500">最近成功</div>
            <div class="text-xl font-semibold text-green-600">{{ kpi.ok }}</div>
          </div>
          <div v-if="kpi.failed" class="rounded border p-2">
            <div class="text-xs text-gray-500">最近失败</div>
            <div class="text-xl font-semibold text-red-500">{{ kpi.failed }}</div>
          </div>
          <div v-if="kpi.running" class="rounded border p-2">
            <div class="text-xs text-gray-500">执行中</div>
            <div class="text-xl font-semibold text-teal-600">{{ kpi.running }}</div>
          </div>
        </div>

        <Table
          :columns="columns"
          :custom-row="customRow"
          :data-source="tasks"
          :loading="loading"
          :locale="{
            emptyText: '还没有备份任务。点击右上角「新建任务」，一分钟配置第一个数据库备份',
          }"
          :pagination="{
            current: currentPage,
            pageSize: 10,
            showSizeChanger: false,
            showTotal: (t: number) => `共 ${t} 条`,
          }"
          :row-key="(r: any) => r.id"
          :row-selection="rowSelection"
          :scroll="tasks.length ? { x: 1650 } : undefined"
          size="middle"
          @change="onTableChange"
        >
          <template #bodyCell="{ column, record, index }">
            <template v-if="column.key === 'index'">
              {{ (currentPage - 1) * 10 + index + 1 }}
            </template>
            <template v-else-if="column.key === 'biz'">{{ record.biz_label || '-' }}</template>
            <template v-else-if="column.key === 'name'">{{ record.name }}</template>
            <template v-else-if="column.key === 'type'">
              {{ record.db_display_name || record.db_type }}
            </template>
            <template v-else-if="column.key === 'host'">
              <code class="text-xs">{{ record.host || '-' }}</code>
            </template>
            <template v-else-if="column.key === 'portdb'">
              {{ record.port || '-' }}/{{ record.db_name || '' }}
            </template>
            <template v-else-if="column.key === 'btype'">
              {{ record.backup_type_display || record.backup_type }}
            </template>
            <template v-else-if="column.key === 'bmode'">
              {{ record.backup_mode_display || (record.backup_mode === 'physical' ? '物理备份' : '逻辑备份') }}
            </template>
            <template v-else-if="column.key === 'sched'">
              <span class="text-xs">{{ scheduleText(record) }}</span>
            </template>
            <template v-else-if="column.key === 'status'">
              <Tag v-if="!record.enabled">已停用</Tag>
              <Tag v-else :color="statusOf(record).color">{{ statusOf(record).text }}</Tag>
              <template v-if="record._running && record._progress != null">
                <div class="mt-1 h-1.5 w-24 overflow-hidden rounded bg-gray-100">
                  <div
                    class="h-full bg-teal-600"
                    :style="{ width: `${record._progress}%` }"
                  ></div>
                </div>
                <div class="text-[11px] text-gray-500">
                  {{ record._stage || '' }} {{ record._progress }}%
                </div>
              </template>
            </template>
            <template v-else-if="column.key === 'last'">
              <span class="text-xs">{{ formatDateTime(record.last_run_at) }}</span>
            </template>
            <template v-else-if="column.key === 'next'">
              <span class="text-xs">{{ record.next_run_at || '-' }}</span>
            </template>
            <template v-else-if="column.key === 'lastok'">
              <span class="text-xs">{{ formatDateTime(record.last_success_at) }}</span>
            </template>
            <template v-else-if="column.key === 'actions'">
              <div class="flex flex-wrap justify-end gap-1">
                <template v-if="record._running">
                  <Popconfirm
                    cancel-text="取消"
                    ok-text="停止任务"
                    title="确认停止该备份任务？停止为协作式取消：在传输块边界生效，已传输的断点会保留，重新发起备份将从断点续传。"
                    @confirm="stopTask(record)"
                  >
                    <Button danger size="small">停止</Button>
                  </Popconfirm>
                  <Button size="small" @click="liveLogRef?.open(record.id)">实时日志</Button>
                </template>
                <template v-else>
                  <Button
                    v-if="['success', 'failed', 'cancelled'].includes(record.last_status)"
                    size="small"
                    @click="liveLogRef?.open(record.id)"
                  >
                    日志
                  </Button>
                  <Button size="small" type="primary" @click="askRun(record.id)">立即备份</Button>
                  <Button size="small" @click="precheckRef?.run(record.id)">预检</Button>
                </template>
                <Button
                  v-if="record.last_status === 'failed' && !record._running"
                  size="small"
                  @click="retryTask(record)"
                >
                  重试
                </Button>
                <Button size="small" @click="openEdit(record)">编辑</Button>
                <Popconfirm
                  cancel-text="取消"
                  ok-text="克隆"
                  title="确认克隆该任务？将复制该任务的全部配置（连接/备份方式/调度/高级选项），生成一个默认停用的副本，核对配置后再启用。"
                  @confirm="cloneTask(record)"
                >
                  <Button size="small">克隆</Button>
                </Popconfirm>
                <Popconfirm
                  cancel-text="取消"
                  ok-text="删除"
                  title="确认删除该任务？将删除该任务及其全部备份记录，此操作不可恢复。（若任务正在运行，会先自动发出停止指令）"
                  @confirm="removeTask(record)"
                >
                  <Button danger size="small">删除</Button>
                </Popconfirm>
              </div>
            </template>
          </template>
        </Table>
      </TabPane>

      <TabPane v-if="canManageDbTypes" key="dbtypes" tab="数据库类型">
        <DbAdaptersPanel v-if="activeTab === 'dbtypes'" />
      </TabPane>
    </Tabs>

    <TaskWizard ref="wizardRef" @saved="load" />
    <CleanupModal ref="cleanupRef" />
    <LiveLogModal ref="liveLogRef" @finished="load" />
    <PrecheckModal ref="precheckRef" @run="onPrecheckRun" />
    <VerifyGate ref="gateRef" />

    <Modal
      v-model:open="importOpen"
      :footer="null"
      title="数据库备份任务导入结果"
      :width="720"
      @cancel="importOpen = false"
    >
      <template v-if="importReport">
        <div class="mb-3 flex flex-wrap gap-2">
          <Tag color="success">新增 {{ importReport.created || 0 }}</Tag>
          <Tag>跳过 {{ importReport.skipped || 0 }}</Tag>
          <Tag :color="importErrors.length ? 'error' : 'default'">错误 {{ importErrors.length }}</Tag>
        </div>
        <div v-if="importNames.length" class="mb-2 text-xs text-gray-500">
          已创建：{{ importNames.slice(0, 10).join('、') }}
          <template v-if="importNames.length > 10"> 等 {{ importNames.length }} 个</template>
        </div>
        <div v-if="importErrors.length" class="rounded bg-red-50 p-3 text-sm text-red-700">
          <div class="mb-1 font-medium">以下行未导入，请修正表格后重试</div>
          <div class="max-h-[280px] overflow-auto text-xs leading-6">
            <div v-for="(e, i) in importErrors" :key="i">• {{ e }}</div>
          </div>
        </div>
        <div v-else class="text-sm text-gray-500">
          全部行导入成功。任务默认为「启用」列填写的状态，请到任务列表核对后再执行。
        </div>
        <div class="mt-3 flex justify-end">
          <Button @click="importOpen = false">关闭</Button>
        </div>
      </template>
    </Modal>
  </PageContainer>
</template>
