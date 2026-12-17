<script lang="ts" setup>
/**
 * 数据对比（/data-compare）：对比任务 + 对比报告 + 明细修复。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Modal,
  Pagination,
  Spin,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  formatDateTime,
  formatDuration,
  getErrorMessage,
} from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import {
  COMPARE_LEVEL_LABELS,
  compareScheduleLabel,
  parseMaybeJson,
} from '../_shared/labels';
import ReportModal from './components/ReportModal.vue';
import TaskFormModal from './components/TaskFormModal.vue';

type Row = Record<string, any>;

const PAGE_SIZE = 10;
const DB_ZH: Record<string, string> = {
  dameng: '达梦',
  kingbase: '金仓',
  mariadb: 'MariaDB',
  mysql: 'MySQL',
  oracle: 'Oracle',
  postgresql: 'PostgreSQL',
};

const stats = reactive<Row>({
  failed_count: 0,
  last_compare_at: '',
  running_count: 0,
  success_count: 0,
  task_count: 0,
});
const tasks = ref<Row[]>([]);
const reports = ref<Row[]>([]);
const loading = ref(false);
const errorText = ref('');
const taskPage = ref(1);
const reportPage = ref(1);

const taskModalOpen = ref(false);
const editingTaskId = ref<null | number | string>(null);

const reportOpen = ref(false);
const reportDetail = ref<null | Row>(null);
const reportLoadingId = ref<null | number | string>(null);

let pollTimer: null | ReturnType<typeof setInterval> = null;

const pagedTasks = computed(() => {
  const start = (taskPage.value - 1) * PAGE_SIZE;
  return tasks.value.slice(start, start + PAGE_SIZE);
});
const pagedReports = computed(() => {
  const start = (reportPage.value - 1) * PAGE_SIZE;
  return reports.value.slice(start, start + PAGE_SIZE);
});

const taskColumns: any[] = [
  { key: 'name', title: '任务', width: 180 },
  { key: 'source', title: '生产库（源）', width: 180 },
  { key: 'target', title: '恢复库（目标）', width: 180 },
  { key: 'scope', title: '对比范围', width: 150 },
  { key: 'schedule', title: '调度', width: 120 },
  { key: 'enabled', title: '状态', width: 80 },
  { key: 'last_run', title: '上次运行', width: 160 },
  { key: 'actions', title: '操作', width: 150 },
];

const reportColumns: any[] = [
  { key: 'task', title: '任务' },
  { key: 'status', title: '结果', width: 100 },
  { key: 'tables', title: '表(总/一致/差异/失败)', width: 180 },
  { key: 'duration', title: '耗时', width: 100 },
  { key: 'created', title: '时间', width: 165 },
  { key: 'actions', title: '操作', width: 90 },
];

function dbTypeZh(type: any): string {
  const t = String(type || '');
  return DB_ZH[t] || t || '-';
}

function endpointLabel(row: Row, side: 'source' | 'target'): string {
  return `${dbTypeZh(row[`${side}_db_type`])} ${row[`${side}_host`] || '-'}:${row[`${side}_port`] || '-'}/${row[`${side}_database`] || '-'}`;
}

function taskTables(row: Row): string[] {
  const tables = parseMaybeJson<any[]>(row?.tables, []);
  return Array.isArray(tables) ? tables : [];
}

function reportSummary(row: Row): Row {
  const s = parseMaybeJson<Row>(row?.summary_json, {});
  return s && typeof s === 'object' ? s : {};
}

async function loadAll() {
  loading.value = true;
  errorText.value = '';
  const settled = await Promise.allSettled([
    recoveryApi.getDataCompareStats(),
    recoveryApi.listDataCompareTasks(),
    recoveryApi.listDataCompareReports(),
  ]);
  const [statsRes, tasksRes, reportsRes] = settled;
  if (statsRes.status === 'fulfilled') {
    const data = (statsRes.value as any)?.data || {};
    stats.task_count = Number(data.task_count || 0);
    stats.success_count = Number(data.success_count || 0);
    stats.failed_count = Number(data.failed_count || 0);
    stats.running_count = Number(data.running_count || 0);
    stats.last_compare_at = data.last_compare_at || '';
  }
  if (tasksRes.status === 'fulfilled') {
    tasks.value = asList<Row>(tasksRes.value);
    const max = Math.max(1, Math.ceil(tasks.value.length / PAGE_SIZE));
    if (taskPage.value > max) taskPage.value = max;
  }
  if (reportsRes.status === 'fulfilled') {
    reports.value = asList<Row>(reportsRes.value);
    const max = Math.max(1, Math.ceil(reports.value.length / PAGE_SIZE));
    if (reportPage.value > max) reportPage.value = max;
  }
  if (settled.some((item) => item.status === 'rejected')) {
    errorText.value = '加载失败，请刷新重试';
  }
  loading.value = false;
}

function openCreate() {
  editingTaskId.value = null;
  taskModalOpen.value = true;
}

function openEdit(id: number | string) {
  editingTaskId.value = id;
  taskModalOpen.value = true;
}

function onSaved() {
  void loadAll();
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function deleteTask(row: Row) {
  Modal.confirm({
    content: '确认删除该对比任务及其全部报告？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res: any = await recoveryApi.deleteDataCompareTask(row.id);
        message[res?.success ? 'success' : 'error'](res?.success ? '已删除' : '删除失败');
        await loadAll();
      } catch {
        // 请求层已 toast
      }
    },
    title: '确认删除',
  });
}

async function runCompare(row: Row) {
  try {
    message.info('对比任务已启动，后台执行中...');
    const res: any = await recoveryApi.runDataCompareTask(row.id);
    if (!res?.success) {
      message.error(res?.message || '启动失败');
      return;
    }
    await loadAll();
    stopPolling();
    let polls = 0;
    pollTimer = setInterval(async () => {
      polls += 1;
      try {
        const r: any = await recoveryApi.listDataCompareTaskReports(row.id, {
          limit: 1,
        });
        const rep = (r?.data && r.data[0]) || {};
        if (rep.status !== 'running' || polls > 150) {
          stopPolling();
          if (rep.status === 'success') {
            message.success('对比完成：数据一致');
          } else {
            message.error(`对比完成：${rep.message || '发现差异或失败'}`);
          }
          await loadAll();
        }
      } catch {
        stopPolling();
      }
    }, 2000);
  } catch {
    // 请求层已 toast（如 409 正在对比中）
  }
}

async function showReport(row: Row) {
  reportLoadingId.value = row.id;
  try {
    const res: any = await recoveryApi.getDataCompareReport(row.id);
    if (!res?.success) {
      message.error(res?.message || '加载报告失败');
      return;
    }
    if (!res.data) {
      message.error('报告数据为空');
      return;
    }
    reportDetail.value = res.data;
    reportOpen.value = true;
  } catch (error: any) {
    message.error(getErrorMessage(error, '加载报告异常'));
  } finally {
    reportLoadingId.value = null;
  }
}

function onRepaired() {
  void loadAll();
}

onMounted(() => {
  void loadAll();
});

onBeforeUnmount(() => {
  stopPolling();
});
</script>

<template>
  <PageContainer title="数据对比">
    <template #subtitle>
      验证恢复后的备份数据与原生产库的一致性：表清单 → 行数 → 校验和（可选）→ 抽样行
    </template>
    <template #extra>
      <Button @click="loadAll">刷新</Button>
      <Button type="primary" @click="openCreate">新建对比任务</Button>
    </template>

    <Alert v-if="errorText" class="mb-3" :message="errorText" show-icon type="error" />

    <Spin :spinning="loading">
      <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-4">
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">对比任务</div>
          <div class="text-2xl font-semibold">{{ stats.task_count }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">对比通过</div>
          <div class="text-2xl font-semibold text-success">{{ stats.success_count }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">对比不一致/失败</div>
          <div class="text-2xl font-semibold text-danger">{{ stats.failed_count }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">最近对比</div>
          <div class="text-lg font-semibold">
            {{ stats.last_compare_at ? formatDateTime(stats.last_compare_at) : '—' }}
          </div>
        </div>
      </div>

      <Card class="mb-3" :body-style="{ padding: '16px' }" size="small" title="对比任务">
        <Table
          :columns="taskColumns"
          :data-source="pagedTasks"
          :locale="{ emptyText: '暂无对比任务，点击右上角新建' }"
          :pagination="false"
          :row-key="(row: any) => row.id"
          :scroll="pagedTasks.length > 0 ? { x: 1200 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'name'">
              <span class="font-medium">{{ record.name }}</span>
            </template>
            <template v-else-if="column.key === 'source'">
              <span class="text-xs">{{ endpointLabel(record, 'source') }}</span>
            </template>
            <template v-else-if="column.key === 'target'">
              <span class="text-xs">{{ endpointLabel(record, 'target') }}</span>
            </template>
            <template v-else-if="column.key === 'scope'">
              <div class="text-xs">
                {{
                  taskTables(record).length > 0
                    ? `${taskTables(record).length} 张指定表`
                    : '两端共有表'
                }}
              </div>
              <Tag v-if="record.enable_checksum" class="mt-1" color="processing">
                含校验和
              </Tag>
              <Tag v-if="record.compare_level" class="mt-1">
                校验级别: {{ COMPARE_LEVEL_LABELS[record.compare_level] || record.compare_level }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'schedule'">
              <span class="text-xs">{{ compareScheduleLabel(record) }}</span>
            </template>
            <template v-else-if="column.key === 'enabled'">
              <Tag :color="record.enabled ? 'success' : 'default'">
                {{ record.enabled ? '启用' : '停用' }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'last_run'">
              <template v-if="record.last_run_at">
                <div class="text-xs">{{ formatDateTime(record.last_run_at) }}</div>
                <StatusTag :status="record.last_status || 'never'" />
              </template>
              <span v-else class="text-muted-foreground">—</span>
            </template>
            <template v-else-if="column.key === 'actions'">
              <Button
                :disabled="record.last_status === 'running'"
                size="small"
                @click="runCompare(record)"
              >
                对比
              </Button>
              <Button class="ml-1" size="small" @click="openEdit(record.id)">编辑</Button>
              <Button class="ml-1" danger size="small" @click="deleteTask(record)">
                删除
              </Button>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] ?? '-' }}
            </template>
          </template>
        </Table>
        <div class="mt-3 flex justify-end">
          <Pagination
            v-model:current="taskPage"
            :page-size="PAGE_SIZE"
            :show-size-changer="false"
            :total="tasks.length"
          />
        </div>
      </Card>

      <Card :body-style="{ padding: '16px' }" size="small" title="对比报告">
        <Table
          :columns="reportColumns"
          :data-source="pagedReports"
          :locale="{ emptyText: '暂无对比报告' }"
          :pagination="false"
          :row-key="(row: any) => row.id"
          :scroll="pagedReports.length > 0 ? { x: 1000 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'task'">
              <span class="font-medium">
                {{ record.task_name || `任务 ${record.task_id}` }}
              </span>
            </template>
            <template v-else-if="column.key === 'status'">
              <StatusTag :status="record.status" />
            </template>
            <template v-else-if="column.key === 'tables'">
              <span class="text-xs">
                {{ reportSummary(record).tables_total || 0 }} /
                <span class="text-success">{{ reportSummary(record).tables_matched || 0 }}</span> /
                <span class="text-danger">{{ reportSummary(record).tables_mismatched || 0 }}</span> /
                <span class="text-warning">{{ reportSummary(record).tables_failed || 0 }}</span>
              </span>
            </template>
            <template v-else-if="column.key === 'duration'">
              {{ formatDuration(record.duration_sec) }}
            </template>
            <template v-else-if="column.key === 'created'">
              {{ record.created_at ? formatDateTime(record.created_at) : '-' }}
            </template>
            <template v-else-if="column.key === 'actions'">
              <Button
                :loading="reportLoadingId === record.id"
                size="small"
                @click="showReport(record)"
              >
                明细
              </Button>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] ?? '-' }}
            </template>
          </template>
        </Table>
        <div class="mt-3 flex justify-end">
          <Pagination
            v-model:current="reportPage"
            :page-size="PAGE_SIZE"
            :show-size-changer="false"
            :total="reports.length"
          />
        </div>
      </Card>
    </Spin>

    <TaskFormModal
      v-model:open="taskModalOpen"
      :task-id="editingTaskId"
      @saved="onSaved"
    />
    <ReportModal
      v-model:open="reportOpen"
      :report="reportDetail"
      @repaired="onRepaired"
    />
  </PageContainer>
</template>
