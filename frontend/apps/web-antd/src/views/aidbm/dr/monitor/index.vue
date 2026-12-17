<script lang="ts" setup>
/**
 * /monitor — 备份任务监控：作业健康总览、失败任务分诊（连续失败/未按计划执行/RPO 逾期）、最近执行流。
 * 30 秒自动刷新（可关闭）。立即备份 = POST /api/tasks/<id>/run。
 */
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';

import {
  Button,
  Checkbox,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import {
  formatBytes,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { tablePagination, useAutoRefresh } from '../_shared';

defineOptions({ name: 'AidbmDrMonitor' });

const router = useRouter();

const data = ref<any>({
  attention: [],
  enabled_total: 0,
  recent: [],
  task_total: 0,
  today: { failed: 0, running: 0, success: 0 },
});
const loading = ref(false);
const auto = ref(true);
const attPage = ref(1);
const recPage = ref(1);
const runningTaskId = ref<number | null>(null);

const attention = computed<any[]>(() => data.value?.attention || []);
const recent = computed<any[]>(() => data.value?.recent || []);
const today = computed(() => data.value?.today || {});

const attColumns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '任务', key: 'task', width: 180 },
  { title: '目标', key: 'target', width: 200 },
  { title: '最近执行', key: 'last_run_at', width: 140 },
  { title: '最近成功', key: 'last_success_at', width: 140 },
  { title: '关注原因', key: 'reasons' },
  { title: '操作', key: 'actions', width: 100, fixed: 'right' },
];
const recentColumns: any[] = [
  { title: '任务', key: 'task', width: 180 },
  { title: '状态', key: 'status', width: 90 },
  { title: '开始时间', key: 'started_at', width: 150 },
  { title: '耗时', key: 'duration', width: 80 },
  { title: '大小', key: 'size', width: 90 },
  { title: '说明', key: 'message' },
];
const attPagination = computed(() => ({
  ...tablePagination(10),
  current: attPage.value,
  total: attention.value.length,
  onChange: (p: number) => {
    attPage.value = p;
  },
}));
const recPagination = computed(() => ({
  ...tablePagination(10),
  current: recPage.value,
  total: recent.value.length,
  onChange: (p: number) => {
    recPage.value = p;
  },
}));

const KIND: Record<string, [string, string]> = {
  consecutive_fail: ['error', '连续失败'],
  missed: ['warning', '未按计划执行'],
  never_ran: ['default', '从未执行'],
  stale: ['warning', '长期未成功'],
};
function kindMeta(k: string): [string, string] {
  return KIND[k] || ['default', k];
}
function statusPill(s: string): [string, string] {
  const m: Record<string, [string, string]> = {
    failed: ['error', '失败'],
    running: ['processing', '运行中'],
    success: ['success', '成功'],
  };
  return m[s] || ['default', s || '-'];
}

async function loadMonitor() {
  loading.value = true;
  try {
    const res: any = await drApi.getJobMonitorSummary();
    if (res?.success) data.value = res.data || data.value;
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    loading.value = false;
  }
}
async function jmRun(taskId: number) {
  runningTaskId.value = taskId;
  try {
    const res: any = await drApi.runTaskNow(taskId);
    if (res?.success) message.success('已发起备份');
    else if (isApiError(res)) message.error(getApiErrorText(res));
    else message.warning('发起失败');
    await loadMonitor();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    runningTaskId.value = null;
  }
}
function goTasks(taskId: number) {
  void router.push({ path: '/tasks', query: { focus: taskId } });
}
function recentRowKey(r: any) {
  return `${r.task_name}-${r.started_at}-${r.message}`;
}

useAutoRefresh(() => loadMonitor(), 30_000, () => auto.value);

onMounted(loadMonitor);
</script>

<template>
  <PageContainer
    subtitle="作业健康总览 · 失败任务分诊（连续失败/未按计划执行/RPO 逾期）· 最近执行流"
    title="备份任务监控"
  >
    <template #extra>
      <label class="flex items-center gap-1 text-sm">
        <Checkbox v-model:checked="auto" /> 30 秒自动刷新
      </label>
      <Button :loading="loading" @click="loadMonitor()">刷新</Button>
    </template>

    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-5">
      <div class="rounded border p-3">
        <div class="text-sm text-muted-foreground">今日成功</div>
        <div class="text-2xl font-bold text-green-600">{{ today.success ?? '-' }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-sm text-muted-foreground">今日失败</div>
        <div class="text-2xl font-bold text-red-600">{{ today.failed ?? '-' }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-sm text-muted-foreground">执行中任务</div>
        <div class="text-2xl font-bold text-sky-600">{{ today.running ?? '-' }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-sm text-muted-foreground">需要关注</div>
        <div class="text-2xl font-bold text-amber-600">{{ attention.length }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-sm text-muted-foreground">任务总数（启用/全部）</div>
        <div class="text-xl font-bold">{{ data.enabled_total ?? '-' }} / {{ data.task_total ?? '-' }}</div>
      </div>
    </div>

    <div class="mb-2 text-sm font-semibold">需要关注的任务（失败分诊）</div>
    <Table
      :columns="attColumns"
      :data-source="attention"
      :loading="loading"
      :pagination="attPagination"
      :scroll="attention.length ? { x: 1100 } : undefined"
      class="mb-5"
      row-key="task_id"
      size="small"
    >
      <template #emptyText>
        <div class="py-4 text-center text-sm text-muted-foreground">所有任务运行正常，无需关注</div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">{{ (attPage - 1) * 10 + index + 1 }}</template>
        <template v-else-if="column.key === 'task'">
          <a @click="goTasks(record.task_id)">{{ record.name }}</a>
        </template>
        <template v-else-if="column.key === 'target'">
          <span class="text-xs">
            {{ record.db_type }} @ {{ record.host }}:{{ record.port
            }}{{ record.db_name ? `/${record.db_name}` : '' }}
          </span>
        </template>
        <template v-else-if="column.key === 'last_run_at'">
          <span class="text-xs text-muted-foreground">{{ record.last_run_at || '-' }}</span>
        </template>
        <template v-else-if="column.key === 'last_success_at'">
          <span class="text-xs text-muted-foreground">{{ record.last_success_at || '从未成功' }}</span>
        </template>
        <template v-else-if="column.key === 'reasons'">
          <Tag
            v-for="(r, ri) in record.reasons || []"
            :key="ri"
            :color="kindMeta(r.kind)[0]"
            :title="r.note"
          >
            {{ kindMeta(r.kind)[1] }}{{ r.kind === 'consecutive_fail' ? `×${record.consecutive_fail}` : '' }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'actions'">
          <Button
            :loading="runningTaskId === record.task_id"
            size="small"
            @click="jmRun(record.task_id)"
          >
            立即备份
          </Button>
        </template>
      </template>
    </Table>

    <div class="mb-2 text-sm font-semibold">最近执行流</div>
    <Table
      :columns="recentColumns"
      :data-source="recent"
      :loading="loading"
      :pagination="recPagination"
      :scroll="recent.length ? { x: 900 } : undefined"
      :row-key="recentRowKey"
      size="small"
    >
      <template #emptyText>
        <div class="py-4 text-center text-sm text-muted-foreground">暂无执行记录</div>
      </template>
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'task'">
          <span class="text-xs">{{ record.task_name }}</span>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="statusPill(record.status)[0]">{{ statusPill(record.status)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'started_at'">
          <span class="text-xs text-muted-foreground">{{ formatDateTime(record.started_at) }}</span>
        </template>
        <template v-else-if="column.key === 'duration'">
          <span class="text-xs">
            {{ record.duration_sec != null ? `${Number(record.duration_sec).toFixed(1)}s` : '-' }}
          </span>
        </template>
        <template v-else-if="column.key === 'size'">
          <span class="text-xs">{{ record.size_bytes ? formatBytes(record.size_bytes) : '-' }}</span>
        </template>
        <template v-else-if="column.key === 'message'">
          <span class="block max-w-80 truncate text-xs text-muted-foreground" :title="record.message">
            {{ record.message || '-' }}
          </span>
        </template>
      </template>
    </Table>
  </PageContainer>
</template>
