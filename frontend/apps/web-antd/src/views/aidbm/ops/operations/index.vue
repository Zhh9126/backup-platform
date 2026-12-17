<script lang="ts" setup>
/**
 * 运营分析（旧 /operations）。
 *
 * 旧页 operations.js 与 /api/records/overrun-stats 当前契约存在漂移
 * （旧 JS 读数组/duration/total_records/freq_count），这里按后端真实返回实现：
 *   long_running/frequency 都是 {count, items[]}，合计在 totals.records，
 *   耗时字段 duration_sec，次数阈值字段 freq_threshold。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  InputNumber,
  message,
  Modal,
  Select,
  Table,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import {
  dbDisplayName,
  downloadBlob,
  formatBytes,
  formatDateTime,
  formatDuration,
  statusColor,
  statusLabel,
} from '#/utils/aidbm';

import { failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmOpsOperations' });

const loading = ref(false);
const saving = ref(false);
const meta = ref<Record<string, any>>({});
const stats = ref<Record<string, any>>({});
const thresholds = ref<Record<string, any>>({});
const modalOpen = ref(false);

const thForm = reactive<Record<string, any>>({
  long_rule: 'speed',
  long_minutes: 30,
  expected_speed_gb_per_hour: 500,
  speed_tolerance_pct: 20,
  freq_window_minutes: 5,
  freq_threshold: 3,
});

const longItems = computed<any[]>(() => {
  const v = stats.value?.long_running;
  return Array.isArray(v?.items) ? v.items : [];
});
const freqItems = computed<any[]>(() => {
  const v = stats.value?.frequency;
  return Array.isArray(v?.items) ? v.items : [];
});
const totalRecords = computed<number>(() => {
  const t = stats.value?.totals;
  return Number(t?.records ?? 0);
});

const longRuleText = computed(() => {
  const th = thresholds.value || {};
  const rule = String(th.long_rule || 'speed');
  const mins = Number(th.long_minutes ?? 30);
  const speed = Number(th.expected_speed_gb_per_hour ?? 500);
  const tol = Number(th.speed_tolerance_pct ?? 20);
  if (rule === 'fixed') return `固定超过 ${mins} 分钟`;
  if (rule === 'both') {
    return `固定 > ${mins} 分钟 或 实际耗时 > 数据量/${speed}GB/h × (1+${tol}%)`;
  }
  return `实际耗时 > 数据量/${speed}GB/h × (1+${tol}%)`;
});
const freqRuleText = computed(() => {
  const th = thresholds.value || {};
  return `窗口 ${Number(th.freq_window_minutes ?? 5)} 分钟内同任务备份 ≥ ${Number(th.freq_threshold ?? 3)} 次`;
});
const previewText = computed(() => {
  const rule = String(thForm.long_rule || 'speed');
  const mins = Number(thForm.long_minutes ?? 30);
  const speed = Number(thForm.expected_speed_gb_per_hour ?? 500);
  const tol = Number(thForm.speed_tolerance_pct ?? 20);
  const longText =
    rule === 'fixed'
      ? `固定超过 ${mins} 分钟`
      : rule === 'both'
        ? `固定 > ${mins} 分钟 或 实际耗时 > 数据量/${speed}GB/h × (1+${tol}%)`
        : `实际耗时 > 数据量/${speed}GB/h × (1+${tol}%)`;
  return `超长：${longText}；超频：窗口 ${Number(thForm.freq_window_minutes ?? 5)} 分钟内同任务备份 ≥ ${Number(thForm.freq_threshold ?? 3)} 次`;
});

const longColumns = [
  { title: '#', key: 'idx', width: 56 },
  { title: '备份时间', dataIndex: 'started_at', key: 'started_at', width: 170 },
  { title: '数据库类型', dataIndex: 'db_type', key: 'db_type', width: 120 },
  { title: '任务', key: 'task', width: 160 },
  { title: '备份类型', dataIndex: 'backup_type', key: 'backup_type', width: 100 },
  { title: '耗时', key: 'duration', width: 100 },
  { title: '大小', key: 'size', width: 100 },
  { title: '超长原因', dataIndex: 'reason', key: 'reason' },
  { title: '状态', dataIndex: 'status', key: 'status', width: 100 },
];
const freqColumns = [
  { title: '任务', key: 'task', width: 180 },
  { title: '数据库类型', dataIndex: 'db_type', key: 'db_type', width: 120 },
  { title: '次数', dataIndex: 'count', key: 'count', width: 90 },
  { title: '窗口开始', dataIndex: 'window_start', key: 'window_start', width: 170 },
  { title: '窗口结束', dataIndex: 'window_end', key: 'window_end', width: 170 },
  { title: '关联记录', key: 'record_ids' },
];

const ruleOptions = [
  { value: 'speed', label: '按速度（数据量 / 预期速度）' },
  { value: 'fixed', label: '按固定时长' },
  { value: 'both', label: '两者任一' },
];

function dbName(type: any): string {
  return dbDisplayName(type, meta.value?.display_names);
}

function showTotal(total: number): string {
  return `共 ${total} 条`;
}

async function loadMeta(): Promise<void> {
  try {
    const m = await api.getMeta();
    if (m && typeof m === 'object') meta.value = m;
  } catch {
    // 元信息失败不影响主数据
  }
}

async function load(): Promise<void> {
  loading.value = true;
  try {
    await loadMeta();
    const d = await api.getOverrunStats();
    if (failBody(d, '加载运营分析数据失败')) return;
    stats.value = d || {};
    thresholds.value = d?.thresholds || {};
  } catch (error) {
    toastError(error, '加载运营分析数据失败');
  } finally {
    loading.value = false;
  }
}

async function openThresholds(): Promise<void> {
  try {
    const th = await api.getQualityThresholds();
    if (failBody(th, '读取阈值失败')) return;
    thresholds.value = th || thresholds.value;
  } catch (error) {
    toastError(error, '读取阈值失败');
    message.warning('已使用当前展示的阈值，保存前请确认');
  }
  const th = thresholds.value || {};
  thForm.long_rule = th.long_rule || 'speed';
  thForm.long_minutes = Number(th.long_minutes ?? 30);
  thForm.expected_speed_gb_per_hour = Number(th.expected_speed_gb_per_hour ?? 500);
  thForm.speed_tolerance_pct = Number(th.speed_tolerance_pct ?? 20);
  thForm.freq_window_minutes = Number(th.freq_window_minutes ?? 5);
  thForm.freq_threshold = Number(th.freq_threshold ?? 3);
  modalOpen.value = true;
}

async function saveThresholds(): Promise<void> {
  saving.value = true;
  try {
    const payload = {
      long_rule: thForm.long_rule,
      long_minutes: Number(thForm.long_minutes ?? 30),
      expected_speed_gb_per_hour: Number(thForm.expected_speed_gb_per_hour ?? 500),
      speed_tolerance_pct: Number(thForm.speed_tolerance_pct ?? 0),
      freq_window_minutes: Number(thForm.freq_window_minutes ?? 5),
      // 后端字段是 freq_threshold（旧页错写成 freq_count）
      freq_threshold: Number(thForm.freq_threshold ?? 3),
    };
    const res = await api.saveQualityThresholds(payload);
    if (failBody(res, '保存阈值失败')) return;
    message.success('阈值已保存并应用');
    modalOpen.value = false;
    await load();
  } catch (error) {
    toastError(error, '保存阈值失败');
  } finally {
    saving.value = false;
  }
}

function csvCell(value: unknown): string {
  return `"${String(value ?? '').replaceAll('"', '""')}"`;
}

function exportCsv(): void {
  const lines: unknown[][] = [];
  lines.push(['指标', '数值']);
  lines.push(['超长备份数量', longItems.value.length]);
  lines.push(['超频备份数量', freqItems.value.length]);
  lines.push(['总备份记录', totalRecords.value]);
  lines.push(['超长判定规则', longRuleText.value]);
  lines.push(['超频判定规则', freqRuleText.value]);
  lines.push(['导出时间', formatDateTime(new Date().toISOString())]);
  lines.push([]);
  lines.push([
    'ID', '备份时间', '数据库类型', '任务', '备份类型', '耗时(秒)', '大小(字节)', '超长原因', '状态',
  ]);
  for (const r of longItems.value) {
    lines.push([
      r.id, formatDateTime(r.started_at), dbName(r.db_type),
      r.task_name || r.task_id || '', r.backup_type || '', r.duration_sec ?? '',
      r.size_bytes ?? '', r.reason || '', r.status || '',
    ]);
  }
  lines.push([]);
  lines.push(['任务', '数据库类型', '次数', '窗口开始', '窗口结束', '关联记录']);
  for (const g of freqItems.value) {
    lines.push([
      g.task_name || g.task_id || '', dbName(g.db_type), g.count,
      formatDateTime(g.window_start), formatDateTime(g.window_end),
      (g.record_ids || []).join(', '),
    ]);
  }
  const csv = lines.map((row) => row.map(csvCell).join(',')).join('\r\n');
  const stamp = new Date().toISOString().slice(0, 19).replaceAll(/[:T]/g, '-');
  downloadBlob(`\uFEFF${csv}`, `运维运营分析_${stamp}.csv`, 'text/csv;charset=utf-8');
  message.success('已导出运营分析数据（CSV）');
}

onMounted(() => {
  void load();
});
</script>

<template>
  <PageContainer
    title="运维运营分析"
    subtitle="超长备份 / 超频备份统计与阈值配置，支持导出"
    :loading="loading"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button @click="load">刷新</Button>
        <Button @click="openThresholds">阈值设置</Button>
        <Button type="primary" @click="exportCsv">导出 CSV</Button>
      </div>
    </template>

    <Alert
      class="mb-3"
      type="info"
      show-icon
      :message="`超长判定：${longRuleText} ｜ 超频判定：${freqRuleText}`"
    />

    <div class="mb-3 grid grid-cols-1 gap-3 sm:grid-cols-3">
      <Card size="small">
        <div class="text-sm text-gray-500">超长备份</div>
        <div class="mt-1 text-2xl font-semibold">{{ longItems.length }}</div>
      </Card>
      <Card size="small">
        <div class="text-sm text-gray-500">超频备份</div>
        <div class="mt-1 text-2xl font-semibold">{{ freqItems.length }}</div>
      </Card>
      <Card size="small">
        <div class="text-sm text-gray-500">总备份记录</div>
        <div class="mt-1 text-2xl font-semibold">{{ totalRecords }}</div>
      </Card>
    </div>

    <Card size="small" class="mb-3" title="超长备份">
      <Table
        :columns="longColumns"
        :data-source="longItems"
        :loading="loading"
        :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
        :scroll="longItems.length ? { x: 1100 } : undefined"
        row-key="id"
        size="small"
      >
        <template #bodyCell="{ column, record, index }">
          <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
          <template v-else-if="column.key === 'started_at'">
            {{ formatDateTime(record.started_at) }}
          </template>
          <template v-else-if="column.key === 'db_type'">
            {{ dbName(record.db_type) }}
          </template>
          <template v-else-if="column.key === 'task'">
            {{ record.task_name || record.task_id || '—' }}
          </template>
          <template v-else-if="column.key === 'duration'">
            {{ formatDuration(record.duration_sec) }}
          </template>
          <template v-else-if="column.key === 'size'">
            {{ formatBytes(record.size_bytes) }}
          </template>
          <template v-else-if="column.key === 'status'">
            <Tag v-if="record.status" :color="statusColor(record.status)">
              {{ statusLabel(record.status) }}
            </Tag>
            <span v-else>—</span>
          </template>
        </template>
      </Table>
    </Card>

    <Card size="small" title="超频备份">
      <Table
        :columns="freqColumns"
        :data-source="freqItems"
        :loading="loading"
        :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
        :scroll="freqItems.length ? { x: 900 } : undefined"
        row-key="task_id"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'task'">
            {{ record.task_name || record.task_id || '—' }}
          </template>
          <template v-else-if="column.key === 'db_type'">
            {{ dbName(record.db_type) }}
          </template>
          <template v-else-if="column.key === 'window_start'">
            {{ formatDateTime(record.window_start) }}
          </template>
          <template v-else-if="column.key === 'window_end'">
            {{ formatDateTime(record.window_end) }}
          </template>
          <template v-else-if="column.key === 'record_ids'">
            {{ (record.record_ids || []).join(', ') || '—' }}
          </template>
        </template>
      </Table>
    </Card>

    <Modal
      v-model:open="modalOpen"
      :confirm-loading="saving"
      title="备份质量阈值设置"
      ok-text="保存并应用"
      cancel-text="取消"
      @ok="saveThresholds"
    >
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <div>
          <div class="mb-1 text-xs text-gray-500">超长判定规则</div>
          <Select v-model:value="thForm.long_rule" :options="ruleOptions" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">固定超长阈值（分钟）</div>
          <InputNumber v-model:value="thForm.long_minutes" :min="1" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">预期速度（GB/h）</div>
          <InputNumber v-model:value="thForm.expected_speed_gb_per_hour" :min="1" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">速度浮动容忍度（%）</div>
          <InputNumber v-model:value="thForm.speed_tolerance_pct" :min="0" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">超频窗口（分钟）</div>
          <InputNumber v-model:value="thForm.freq_window_minutes" :min="1" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">窗口内触发次数</div>
          <InputNumber v-model:value="thForm.freq_threshold" :min="2" class="w-full" />
        </div>
      </div>
      <Alert class="mt-3" type="info" :message="previewText" />
    </Modal>
  </PageContainer>
</template>
