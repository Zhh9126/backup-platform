<script lang="ts" setup>
/**
 * /reports — 报表中心：备份 / 恢复 / 校验运行报表聚合（近 N 天）。
 * 汇总卡 + 按类型聚合 + 失败任务 Top 10 + 备份明细（最近 2000 条前端分页）+ 四格式导出。
 */
import { computed, onMounted, ref } from 'vue';

import { Button, Select, Table, Tag, message } from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  downloadByUrl,
  formatDateTime,
  getErrorMessage,
} from '#/utils/aidbm';

import { tablePagination, useMetaDisplay } from '../_shared';

defineOptions({ name: 'AidbmDrReports' });

const { loadMeta, typeLabel } = useMetaDisplay();

const days = ref(7);
const loading = ref(false);
const summary = ref<any>({});
const detailRows = ref<any[]>([]);
const detailLoading = ref(false);
const detailPage = ref(1);

const cards = computed(() => {
  const d = summary.value || {};
  const b = d.backup || {};
  const r = d.restore || {};
  const v = d.verify || {};
  const mb = (x: any) => `${((Number(x) || 0) / 1024 / 1024).toFixed(1)} MB`;
  return [
    {
      name: '备份总数',
      sub: `成功 ${b.success ?? 0} / 失败 ${b.failed ?? 0}`,
      value: b.total ?? 0,
    },
    {
      name: '备份数据量',
      sub: `平均耗时 ${b.avg_duration_sec ?? 0}s`,
      value: mb(b.size_bytes),
    },
    {
      name: '恢复',
      sub: `成功 ${r.success ?? 0} / 失败 ${r.failed ?? 0}`,
      value: r.total ?? 0,
    },
    {
      name: '恢复校验',
      sub: `部分通过 ${v.partial ?? 0} / 失败 ${v.failed ?? 0}`,
      value: `${v.success ?? 0}/${v.total ?? 0}`,
    },
    {
      name: '锁定产物',
      sub: '不可变备份（保留锁定）',
      value: d.locked_records ?? 0,
    },
  ];
});
const byType = computed<any[]>(() => summary.value?.by_db_type || []);
const topFailed = computed<any[]>(() => summary.value?.top_failed_tasks || []);
const mbText = (x: any) => `${((Number(x) || 0) / 1024 / 1024).toFixed(1)} MB`;

const detailColumns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '开始时间', key: 'started_at', width: 150 },
  { title: '任务', dataIndex: 'task_name', key: 'task_name', width: 150 },
  { title: '对象 / 主机', dataIndex: 'host_ip', key: 'host_ip', width: 130 },
  { title: '类型', key: 'db_type', width: 110 },
  { title: '备份类型', key: 'backup_type', width: 90 },
  { title: '状态', key: 'status', width: 80 },
  { title: '大小', key: 'size', width: 90 },
  { title: '耗时', key: 'duration', width: 70 },
];
const detailPagination = computed(() => ({
  ...tablePagination(10),
  current: detailPage.value,
  total: detailRows.value.length,
  onChange: (p: number) => {
    detailPage.value = p;
  },
}));
const typeColumns = [
  { title: '类型', key: 'db_type' },
  { title: '总数', dataIndex: 'total', key: 'total', width: 70 },
  { title: '成功', key: 'success', width: 70 },
  { title: '失败', key: 'failed', width: 70 },
  { title: '数据量', key: 'size', width: 90 },
];
const failColumns = [
  { title: '任务', key: 'name' },
  { title: '失败次数', dataIndex: 'failed_count', key: 'failed_count', width: 80 },
  { title: '最近失败', key: 'last_failed_at', width: 150 },
];

async function loadDetail() {
  detailLoading.value = true;
  try {
    const recs = await drApi.listRecords(2000);
    detailRows.value = asList(recs);
    detailPage.value = 1;
  } catch (e) {
    detailRows.value = [];
    message.error(getErrorMessage(e, '明细加载失败'));
  } finally {
    detailLoading.value = false;
  }
}

let retried = false;
async function loadReport() {
  loading.value = true;
  try {
    const res: any = await drApi.getReportSummary(days.value);
    summary.value = res?.data || {};
    await loadDetail();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    loading.value = false;
  }
  // 首次加载失败时（如导航竞争）自动重试一次
  if (!retried && !summary.value?.backup) {
    retried = true;
    setTimeout(() => void loadReport(), 1500);
  }
}
function exportReport(fmt: 'csv' | 'docx' | 'pdf' | 'xlsx') {
  downloadByUrl(drApi.reportExportUrl(fmt, days.value));
}

onMounted(async () => {
  void loadMeta();
  await loadReport();
});
</script>

<template>
  <PageContainer
    subtitle="备份 / 恢复 / 校验运行报表聚合（P2 池）——聚合平台元数据库已有记录，如实呈现不补数"
    title="报表中心"
  >
    <template #extra>
      <Select
        v-model:value="days"
        :options="[
          { label: '近 7 天', value: 7 },
          { label: '近 30 天', value: 30 },
          { label: '近 90 天', value: 90 },
          { label: '近 365 天', value: 365 },
        ]"
        style="width: 130px"
        @change="loadReport"
      />
      <Button :loading="loading" @click="loadReport">刷新</Button>
      <Button @click="exportReport('csv')">CSV</Button>
      <Button @click="exportReport('xlsx')">Excel</Button>
      <Button @click="exportReport('docx')">Word</Button>
      <Button @click="exportReport('pdf')">PDF</Button>
    </template>

    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-5">
      <div v-for="c in cards" :key="c.name" class="rounded border p-3">
        <div class="text-xs text-muted-foreground">{{ c.name }}</div>
        <div class="text-2xl font-bold">{{ c.value }}</div>
        <div class="text-xs text-muted-foreground">{{ c.sub }}</div>
      </div>
    </div>

    <div class="mb-3 grid grid-cols-1 gap-3 lg:grid-cols-2">
      <div class="rounded border p-3">
        <div class="mb-2 text-sm font-semibold">按类型聚合（备份）</div>
        <Table
          :columns="typeColumns"
          :data-source="byType"
          :loading="loading"
          :pagination="false"
          row-key="db_type"
          size="small"
        >
          <template #emptyText>
            <div class="py-4 text-center text-sm text-muted-foreground">窗口内无备份记录</div>
          </template>
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'db_type'">{{ typeLabel(record.db_type) }}</template>
            <template v-else-if="column.key === 'success'">{{ record.success ?? 0 }}</template>
            <template v-else-if="column.key === 'failed'">{{ record.failed ?? 0 }}</template>
            <template v-else-if="column.key === 'size'">{{ mbText(record.size_bytes) }}</template>
          </template>
        </Table>
      </div>
      <div class="rounded border p-3">
        <div class="mb-2 text-sm font-semibold">失败任务 Top 10</div>
        <Table
          :columns="failColumns"
          :data-source="topFailed"
          :loading="loading"
          :pagination="false"
          row-key="task_id"
          size="small"
        >
          <template #emptyText>
            <div class="py-4 text-center text-sm text-muted-foreground">窗口内无失败记录</div>
          </template>
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'name'">
              {{ record.name || `任务 ${record.task_id}` }}
            </template>
            <template v-else-if="column.key === 'last_failed_at'">
              <span class="text-muted-foreground">{{ (record.last_failed_at || '').slice(0, 19) }}</span>
            </template>
          </template>
        </Table>
      </div>
    </div>

    <div class="rounded border p-3">
      <div class="mb-2 text-sm font-semibold">
        备份明细（导出文件含完整明细行，每页 10 条）
        <Tag v-if="detailRows.length" class="ml-2">{{ detailRows.length }} 条</Tag>
      </div>
      <Table
        :columns="detailColumns"
        :data-source="detailRows"
        :loading="detailLoading"
        :pagination="detailPagination"
        :scroll="detailRows.length ? { x: 1100 } : undefined"
        row-key="id"
        size="small"
      >
        <template #emptyText>
          <div class="py-4 text-center text-sm text-muted-foreground">无记录</div>
        </template>
        <template #bodyCell="{ column, record, index }">
          <template v-if="column.key === 'idx'">{{ (detailPage - 1) * 10 + index + 1 }}</template>
          <template v-else-if="column.key === 'started_at'">
            <span class="text-muted-foreground">{{ formatDateTime(record.started_at) }}</span>
          </template>
          <template v-else-if="column.key === 'db_type'">
            {{ record.db_type_display || typeLabel(record.db_type) }}
          </template>
          <template v-else-if="column.key === 'backup_type'">
            {{ record.backup_type_display || record.backup_type || '-' }}
          </template>
          <template v-else-if="column.key === 'status'">
            <StatusTag :status="record.status" />
          </template>
          <template v-else-if="column.key === 'size'">
            {{ record.size_human || '-' }}
          </template>
          <template v-else-if="column.key === 'duration'">
            {{ record.duration_sec ?? '-' }}
          </template>
        </template>
      </Table>
    </div>
  </PageContainer>
</template>
