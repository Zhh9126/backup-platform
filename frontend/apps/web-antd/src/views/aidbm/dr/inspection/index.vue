<script lang="ts" setup>
/**
 * /inspection — 任务巡检（备份任务健康度巡检：成功/失败、连续失败、未按计划执行、RPO 逾期）。
 * 定时巡检配置 + 立即巡检 + 记录列表 + CSV/Excel/Word/PDF 导出。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  Input,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  downloadByUrl,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { tablePagination, useMetaDisplay } from '../_shared';

defineOptions({ name: 'AidbmDrInspectionTasks' });

const { loadMeta, typeLabel } = useMetaDisplay();

const cfg = reactive({ cron: '', enabled: false });
const nextRun = ref('');
const cfgLoading = ref(false);
const cfgSaving = ref(false);
const running = ref(false);
const records = ref<any[]>([]);
const loading = ref(false);
const page = ref(1);

const columns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '任务', key: 'task', width: 200 },
  { title: '类型', key: 'db_type', width: 120 },
  { title: '状态', key: 'status', width: 90 },
  { title: '明细', key: 'detail' },
  { title: '触发', key: 'triggered_by', width: 80 },
  { title: '时间', key: 'started_at', width: 150 },
];
const pagination = computed(() => ({
  ...tablePagination(10),
  current: page.value,
  total: records.value.length,
  onChange: (p: number) => {
    page.value = p;
  },
}));

function inspBadge(s: string): [string, string] {
  const m: Record<string, [string, string]> = {
    fail: ['error', '异常'],
    pass: ['success', '正常'],
    warn: ['warning', '警告'],
  };
  return m[s] || ['default', s || '-'];
}
function triggerTag(t: string): [string, string] {
  if (t === 'schedule') return ['processing', '定时'];
  if (t === 'manual') return ['default', '手动'];
  return ['default', t || '-'];
}

async function loadSchedule() {
  cfgLoading.value = true;
  try {
    const d: any = await drApi.getInspectionSchedule();
    cfg.enabled = !!d?.enabled;
    cfg.cron = d?.cron || '';
    nextRun.value = d?.enabled
      ? d?.next_run
        ? formatDateTime(d.next_run)
        : '已启用，等待首次触发'
      : '未启用';
  } catch {
    // 读取失败不阻断
  } finally {
    cfgLoading.value = false;
  }
}
async function saveSchedule() {
  cfgSaving.value = true;
  try {
    const r: any = await drApi.saveInspectionSchedule({
      cron: cfg.cron.trim(),
      enabled: !!cfg.enabled,
    });
    if (r?.ok) {
      message.success(
        r.enabled
          ? `定时巡检已启用，下一次：${formatDateTime(r.next_run) || '稍后'}`
          : '已停用定时巡检',
      );
      await loadSchedule();
    } else if (isApiError(r)) {
      message.error(getApiErrorText(r));
    }
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'), 5);
  } finally {
    cfgSaving.value = false;
  }
}

async function loadRecords() {
  loading.value = true;
  try {
    records.value = asList(await drApi.listInspectionRecords());
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    loading.value = false;
  }
}
async function runNow() {
  running.value = true;
  try {
    const s: any = await drApi.runInspection();
    message[s?.fail ? 'error' : 'success'](
      `巡检完成：共 ${s?.total ?? 0} 项，异常 ${s?.fail ?? 0} 项，警告 ${s?.warn ?? 0} 项${
        s?.fail ? '，已发送告警通知' : ''
      }`,
    );
    await loadRecords();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    running.value = false;
  }
}
function exportRecords(format: 'csv' | 'docx' | 'pdf' | 'xlsx') {
  downloadByUrl(drApi.inspectionExportUrl(format));
}

onMounted(async () => {
  void loadMeta();
  await loadSchedule();
  await loadRecords();
});
</script>

<template>
  <PageContainer
    subtitle="覆盖平台支持的全部备份类型（数据库 / 文件 / 容器与 K8s / 虚拟机 / 对象存储 / NAS / LAN-Free / 网络设备），按各类型专项探测连通性、目标端工具与介质，并检查调度与最近运行状态；发现异常第一时间通知"
    title="任务巡检"
  >
    <template #extra>
      <Button :loading="running" type="primary" @click="runNow">立即巡检</Button>
      <Button @click="loadRecords()">刷新</Button>
      <Button @click="exportRecords('csv')">CSV</Button>
      <Button @click="exportRecords('xlsx')">Excel</Button>
      <Button @click="exportRecords('docx')">Word</Button>
      <Button @click="exportRecords('pdf')">PDF</Button>
    </template>

    <div class="mb-3 rounded border p-3">
      <div class="mb-1 text-sm font-semibold">定时巡检</div>
      <p class="mb-2 text-xs text-muted-foreground">
        配置后由后台调度器按 cron 表达式自动巡检（与「立即巡检」并存，定时结果也会记录到下方表格，触发方式标记为 schedule）。
      </p>
      <div class="grid grid-cols-1 items-end gap-3 md:grid-cols-4">
        <div class="flex h-8 items-center">
          <Checkbox v-model:checked="cfg.enabled">启用定时巡检</Checkbox>
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">Cron 表达式</div>
          <Input v-model:value="cfg.cron" class="font-mono" placeholder="0 9 * * *" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">下次执行</div>
          <div
            class="flex h-8 items-center text-sm"
            :class="cfg.enabled ? 'text-green-600' : 'text-muted-foreground'"
          >
            {{ nextRun || '—' }}
          </div>
        </div>
        <div class="text-right">
          <Button :loading="cfgSaving" type="primary" @click="saveSchedule">保存并生效</Button>
        </div>
      </div>
      <div class="mt-2 text-xs text-muted-foreground">
        每日 9 点：0 9 * * * | 每 6 小时：0 */6 * * * | 每周一 8 点：0 8 * * 1
      </div>
      <div v-if="cfgLoading" class="mt-1 text-xs text-muted-foreground">读取配置中…</div>
    </div>

    <Table
      :columns="columns"
      :data-source="records"
      :loading="loading"
      :pagination="pagination"
      :scroll="records.length ? { x: 1000 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-sm text-muted-foreground">
          暂无巡检记录，点击右上角「立即巡检」
        </div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">{{ (page - 1) * 10 + index + 1 }}</template>
        <template v-else-if="column.key === 'task'">
          {{ record.task_name || record.task_id }}
        </template>
        <template v-else-if="column.key === 'db_type'">
          {{ typeLabel(record.db_type) }}
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="inspBadge(record.status)[0]">{{ inspBadge(record.status)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'detail'">
          <span class="block max-w-90 truncate text-xs" :title="record.detail || ''">
            {{ record.detail || '' }}
          </span>
        </template>
        <template v-else-if="column.key === 'triggered_by'">
          <Tag :color="triggerTag(record.triggered_by)[0]">{{ triggerTag(record.triggered_by)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'started_at'">
          {{ formatDateTime(record.started_at) }}
        </template>
      </template>
    </Table>
  </PageContainer>
</template>
