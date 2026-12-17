<script lang="ts" setup>
/**
 * 测试记录（/test-records，隐藏别名）：备份、恢复、克隆、存储及系统测试的执行结果与验收证据。
 * 只读；服务端分页 size=15；详情弹窗查看证据与日志/报告（最多 64KiB）。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Input,
  Modal,
  Pagination,
  Select,
  Spin,
  Table,
  Tag,
} from 'ant-design-vue';

import { PageContainer } from '#/components/aidbm';
import { formatDateTime, getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import {
  TEST_CATEGORY_OPTIONS,
  TEST_LEVEL_LABELS,
  TEST_STATUS_COLORS,
  TEST_STATUS_LABELS,
} from '../_shared/labels';

type Row = Record<string, any>;

const PAGE_SIZE = 15;
const STATUS_ORDER = ['passed', 'partial', 'failed', 'skipped', 'running'];

const items = ref<Row[]>([]);
const counts = reactive<Record<string, number>>({
  failed: 0,
  partial: 0,
  passed: 0,
  running: 0,
  skipped: 0,
});
const total = ref(0);
const page = ref(1);
const keyword = ref('');
const category = ref('');
const statusFilter = ref('');
const loading = ref(false);
const errorText = ref('');

const detailOpen = ref(false);
const detailLoading = ref(false);
const detailError = ref('');
const detail = ref<null | Row>(null);
const logText = ref('');
const logLoading = ref(false);

let searchTimer: null | ReturnType<typeof setTimeout> = null;

const columns: any[] = [
  { key: 'title', title: '测试 / 对象' },
  { key: 'level', title: '验证方式', width: 130 },
  { key: 'status', title: '状态', width: 100 },
  { key: 'time', title: '测试时间', width: 170 },
  { key: 'summary', title: '结果' },
  { key: 'actions', title: '操作', width: 100 },
];

const statusOptions = computed(() => [
  { label: '全部状态', value: '' },
  ...STATUS_ORDER.map((s) => ({ label: TEST_STATUS_LABELS[s], value: s })),
]);

const evidence = computed<Row>(() => detail.value?.evidence || {});
const checks = computed<Row[]>(() =>
  Array.isArray(evidence.value.checks) ? evidence.value.checks : [],
);
const evidenceFiles = computed<Row[]>(() =>
  Array.isArray(evidence.value.files) ? evidence.value.files : [],
);

async function load() {
  loading.value = true;
  errorText.value = '';
  try {
    const res: any = await recoveryApi.listTestRecords({
      category: category.value,
      page: page.value,
      q: keyword.value,
      size: PAGE_SIZE,
      status: statusFilter.value,
    });
    if (res?.ok === false) throw new Error(res?.error || '读取失败');
    items.value = Array.isArray(res?.items) ? res.items : [];
    total.value = Number(res?.total || 0);
    const pages = Math.max(1, Number(res?.pages || 1));
    if (page.value > pages) page.value = pages;
    for (const s of STATUS_ORDER) {
      counts[s] = Number(res?.counts?.[s] || 0);
    }
  } catch (error: any) {
    items.value = [];
    errorText.value = getErrorMessage(error, '读取失败');
  } finally {
    loading.value = false;
  }
}

function onSearchInput() {
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    page.value = 1;
    void load();
  }, 250);
}

function onFilterChange() {
  page.value = 1;
  void load();
}

function changePage(next: number) {
  page.value = next;
  void load();
}

function statusLabel(status: any): string {
  return TEST_STATUS_LABELS[String(status)] || String(status || '-');
}

function statusColor(status: any): string {
  return TEST_STATUS_COLORS[String(status)] || 'default';
}

function levelLabel(level: any): string {
  return TEST_LEVEL_LABELS[String(level)] || String(level || '-');
}

async function openDetail(row: Row) {
  detailOpen.value = true;
  detailLoading.value = true;
  detailError.value = '';
  detail.value = null;
  logText.value = '';
  try {
    const res: any = await recoveryApi.getTestRecord(row.id);
    if (res?.ok === false) throw new Error(res?.error || '读取失败');
    detail.value = res?.record || null;
  } catch (error: any) {
    detailError.value = getErrorMessage(error, '读取测试记录失败');
  } finally {
    detailLoading.value = false;
  }
}

async function readEvidence(index: number) {
  if (!detail.value) return;
  logLoading.value = true;
  logText.value = '正在读取日志 / 报告…';
  try {
    const res: any = await recoveryApi.getTestRecordEvidence(detail.value.id, index);
    if (res?.ok === false) throw new Error(res?.error || '读取失败');
    logText.value = `${res?.text || ''}${res?.truncated ? '\n[仅显示前 64 KiB]' : ''}`;
  } catch (error: any) {
    logText.value = getErrorMessage(error, '读取失败');
  } finally {
    logLoading.value = false;
  }
}

function closeDetail() {
  detailOpen.value = false;
}

onMounted(() => {
  void load();
});

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer);
});
</script>

<template>
  <PageContainer title="测试记录">
    <template #subtitle>
      备份、恢复、克隆、存储及系统测试的执行结果与验收证据
    </template>

    <div class="mb-3 flex flex-wrap items-center gap-2">
      <span class="text-sm text-muted-foreground">
        实机测试与自动化回归分别标注，失败和部分通过结果保留。
      </span>
    </div>

    <Alert
      class="mb-3"
      message="外部实机测试表示使用原生工具完成的真实验证，不代表已经通过平台自动纳管或调度。"
      show-icon
      type="info"
    />

    <div class="mb-3 flex flex-wrap gap-3">
      <div
        v-for="s in STATUS_ORDER"
        :key="s"
        class="flex items-center gap-2 rounded border px-3 py-2 text-sm"
      >
        <Tag :color="statusColor(s)" class="m-0">{{ statusLabel(s) }}</Tag>
        <strong>{{ counts[s] || 0 }}</strong>
      </div>
    </div>

    <div class="mb-3 flex flex-wrap items-center gap-2">
      <Input
        v-model:value="keyword"
        class="max-w-80"
        placeholder="搜索测试名称或对象"
        @input="onSearchInput"
        @press-enter="load()"
      />
      <Select
        v-model:value="category"
        class="w-36"
        :options="TEST_CATEGORY_OPTIONS"
        @change="onFilterChange"
      />
      <Select
        v-model:value="statusFilter"
        class="w-36"
        :options="statusOptions"
        @change="onFilterChange"
      />
      <Button :loading="loading" @click="load">刷新记录</Button>
    </div>

    <Alert v-if="errorText" class="mb-3" :message="errorText" show-icon type="error" />

    <Spin :spinning="loading">
      <Table
        :columns="columns"
        :data-source="items"
        :locale="{ emptyText: '暂无匹配的测试记录' }"
        :pagination="false"
        :row-key="(row: any) => row.id"
        :scroll="items.length > 0 ? { x: 1050 } : undefined"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'title'">
            <div class="font-medium">{{ record.title }}</div>
            <div class="text-xs text-muted-foreground">{{ record.subject }}</div>
          </template>
          <template v-else-if="column.key === 'level'">
            {{ levelLabel(record.evidence_level) }}
          </template>
          <template v-else-if="column.key === 'status'">
            <Tag :color="statusColor(record.status)">{{ statusLabel(record.status) }}</Tag>
          </template>
          <template v-else-if="column.key === 'time'">
            {{ formatDateTime(record.finished_at || record.started_at || record.recorded_at) }}
          </template>
          <template v-else-if="column.key === 'summary'">
            <span class="text-sm break-words">{{ record.summary }}</span>
          </template>
          <template v-else-if="column.key === 'actions'">
            <Button size="small" @click="openDetail(record)">查看证据</Button>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] ?? '-' }}
          </template>
        </template>
      </Table>
    </Spin>

    <div class="mt-3 flex items-center justify-between gap-2">
      <span class="text-sm text-muted-foreground">
        共 {{ total }} 条 · 第 {{ page }} / {{ Math.max(1, Math.ceil(total / PAGE_SIZE)) }} 页
      </span>
      <Pagination
        :current="page"
        :page-size="PAGE_SIZE"
        :show-size-changer="false"
        :total="total"
        @change="changePage"
      />
    </div>

    <Modal
      v-model:open="detailOpen"
      :footer="null"
      title="测试详情与证据"
      :width="900"
      @cancel="closeDetail"
    >
      <Spin :spinning="detailLoading">
        <Alert v-if="detailError" :message="detailError" show-icon type="error" />
        <template v-else-if="detail">
          <h4 class="mb-1 text-base font-semibold">
            {{ detail.title }}
            <Tag class="ml-1" :color="statusColor(detail.status)">
              {{ statusLabel(detail.status) }}
            </Tag>
          </h4>
          <p class="mb-2 text-sm">{{ detail.summary }}</p>
          <Alert
            class="mb-2"
            :message="detail.boundary || levelLabel(detail.evidence_level)"
            show-icon
            type="info"
          />
          <p class="mb-2 text-xs text-muted-foreground">
            测试时间：{{ formatDateTime(detail.started_at) }} → {{ formatDateTime(detail.finished_at) }}
            · 登记时间：{{ formatDateTime(detail.recorded_at) }}
          </p>

          <h5 class="mb-1 text-sm font-semibold">校验项</h5>
          <div class="max-h-80 overflow-auto">
            <div v-if="checks.length === 0" class="text-sm text-muted-foreground">暂无校验项</div>
            <div
              v-for="(check, i) in checks"
              :key="i"
              class="border-b py-2"
            >
              <Tag :color="statusColor(check.status)">{{ statusLabel(check.status) }}</Tag>
              <strong>{{ check.name }}</strong>
              <div class="text-xs text-muted-foreground">{{ check.detail || '' }}</div>
            </div>
          </div>

          <h5 class="mt-3 mb-1 text-sm font-semibold">产物与日志</h5>
          <div v-if="evidenceFiles.length === 0" class="text-sm text-muted-foreground">
            暂无产物与日志
          </div>
          <div
            v-for="(file, index) in evidenceFiles"
            :key="index"
            class="my-2 rounded border p-2 text-xs"
          >
            <div class="break-all">{{ file.path }}</div>
            <div v-if="file.sha256" class="break-all">SHA256: {{ file.sha256 }}</div>
            <div v-if="file.size_bytes">{{ file.size_bytes }} bytes</div>
            <Button
              v-if="['log', 'report'].includes(file.kind)"
              :loading="logLoading"
              class="mt-1"
              size="small"
              type="link"
              @click="readEvidence(index)"
            >
              读取日志 / 报告
            </Button>
          </div>
          <pre
            v-if="logText"
            class="mt-2 max-h-80 overflow-auto rounded bg-muted/40 p-3 text-xs whitespace-pre-wrap break-all"
          >{{ logText }}</pre>
        </template>
      </Spin>
    </Modal>
  </PageContainer>
</template>
