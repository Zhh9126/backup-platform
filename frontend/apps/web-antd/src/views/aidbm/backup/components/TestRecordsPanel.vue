<script lang="ts" setup>
/**
 * 测试记录面板（旧 partials/test_records_panel.html + test-records.js）。
 * VM 页内嵌：category=vm，隐藏分类筛选，显示“查看全部测试”，15/页。
 */
import { computed, onMounted, ref, watch } from 'vue';

import {
  Alert,
  Button,
  Input,
  Modal,
  Select,
  Spin,
  Tag,
} from 'ant-design-vue';

import { testRecordsApi } from '#/api/aidbm/backup';
import { formatDateTime, getErrorMessage } from '#/utils/aidbm';

defineOptions({ name: 'BackupTestRecordsPanel' });

const props = withDefaults(
  defineProps<{
    category?: string;
    showAllLink?: boolean;
    showCategorySelect?: boolean;
  }>(),
  { category: 'vm', showAllLink: false, showCategorySelect: false },
);

const emit = defineEmits<{ total: [value: number] }>();

const STATUS_LABELS: Record<string, string> = {
  passed: '通过',
  partial: '部分通过',
  failed: '失败',
  skipped: '跳过',
  running: '进行中',
};
const STATUS_COLORS: Record<string, string> = {
  passed: 'success',
  partial: 'warning',
  failed: 'error',
  skipped: 'default',
  running: 'processing',
};
const LEVEL_LABELS: Record<string, string> = {
  external_real: '外部实机测试',
  platform_real: '平台实机测试',
  contract: '接口 / 模拟契约',
  regression: '自动化回归',
};
const STATUS_ORDER = ['passed', 'partial', 'failed', 'skipped', 'running'];

const loading = ref(false);
const errorText = ref('');
const rows = ref<any[]>([]);
const counts = ref<Record<string, number>>({});
const total = ref(0);
const pages = ref(1);
const page = ref(1);
const keyword = ref('');
const categoryFilter = ref('');
const statusFilter = ref('');

const detailOpen = ref(false);
const detailLoading = ref(false);
const detail = ref<any>(null);
const evidenceText = ref('');

let searchTimer: null | ReturnType<typeof setTimeout> = null;

const categoryValue = computed(() =>
  props.showCategorySelect ? categoryFilter.value : props.category,
);

async function load() {
  loading.value = true;
  errorText.value = '';
  try {
    const params: Record<string, any> = {
      page: page.value,
      size: 15,
      status: statusFilter.value,
      q: keyword.value,
    };
    if (categoryValue.value) params.category = categoryValue.value;
    const result: any = await testRecordsApi.list(params);
    rows.value = Array.isArray(result?.items) ? result.items : [];
    counts.value = result?.counts && typeof result.counts === 'object' ? result.counts : {};
    total.value = Number(result?.total || 0);
    pages.value = Math.max(1, Number(result?.pages || 1));
    emit('total', total.value);
  } catch (error) {
    rows.value = [];
    errorText.value = getErrorMessage(error);
  } finally {
    loading.value = false;
  }
}

function reload() {
  page.value = 1;
  void load();
}

function onKeywordInput() {
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    page.value = 1;
    void load();
  }, 250);
}

function prevPage() {
  if (page.value > 1) {
    page.value -= 1;
    void load();
  }
}

function nextPage() {
  if (page.value < pages.value) {
    page.value += 1;
    void load();
  }
}

async function openDetail(id: number | string) {
  detailOpen.value = true;
  detailLoading.value = true;
  detail.value = null;
  evidenceText.value = '';
  try {
    const res: any = await testRecordsApi.detail(id);
    detail.value = res?.record || null;
  } catch (error) {
    detail.value = { title: '读取失败', summary: getErrorMessage(error), evidence: {} };
  } finally {
    detailLoading.value = false;
  }
}

async function readEvidence(id: number | string, index: number | string) {
  try {
    const res: any = await testRecordsApi.evidence(id, index);
    evidenceText.value = `${String(res?.text || '')}${res?.truncated ? '\n[仅显示前 64 KiB]' : ''}`;
  } catch (error) {
    evidenceText.value = getErrorMessage(error);
  }
}

function recordedTime(row: any): string {
  return formatDateTime(row?.finished_at || row?.started_at || row?.recorded_at);
}

watch(
  () => props.category,
  () => reload(),
);

onMounted(load);

defineExpose({ reload });
</script>

<template>
  <div>
    <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
      <div>
        <h5 class="mb-1 text-base font-semibold">测试记录</h5>
        <div class="text-xs text-gray-500">
          实机测试与自动化回归分别标注，失败和部分通过结果保留。
        </div>
      </div>
      <a v-if="showAllLink" class="text-sm text-teal-600" href="/ui/test-records">
        查看全部测试
      </a>
    </div>
    <Alert
      class="mb-3"
      message="外部实机测试表示使用原生工具完成的真实验证，不代表已经通过平台自动纳管或调度。"
      show-icon
      type="info"
    />
    <div class="mb-3 flex flex-wrap gap-2">
      <span
        v-for="status in STATUS_ORDER"
        :key="status"
        class="inline-flex items-center gap-1 rounded border px-2 py-1 text-xs"
      >
        <Tag :color="STATUS_COLORS[status]" class="m-0">
          {{ STATUS_LABELS[status] }}
        </Tag>
        <strong>{{ counts[status] || 0 }}</strong>
      </span>
    </div>
    <div class="mb-3 flex flex-wrap gap-2">
      <Input
        v-model:value="keyword"
        allow-clear
        placeholder="搜索测试名称或对象"
        style="max-width: 320px"
        @change="onKeywordInput"
        @input="onKeywordInput"
      />
      <Select
        v-if="showCategorySelect"
        v-model:value="categoryFilter"
        :options="[
          { label: '全部分类', value: '' },
          { label: '虚拟机', value: 'vm' },
          { label: '数据库', value: 'database' },
          { label: '克隆', value: 'clone' },
          { label: '存储', value: 'storage' },
          { label: 'Agent', value: 'agent' },
          { label: '恢复', value: 'recovery' },
          { label: '系统回归', value: 'system' },
        ]"
        placeholder="全部分类"
        style="width: 150px"
        @change="reload"
      />
      <Select
        v-model:value="statusFilter"
        :options="[
          { label: '全部状态', value: '' },
          { label: '通过', value: 'passed' },
          { label: '部分通过', value: 'partial' },
          { label: '失败', value: 'failed' },
          { label: '跳过', value: 'skipped' },
          { label: '进行中', value: 'running' },
        ]"
        style="width: 150px"
        @change="reload"
      />
      <Button :loading="loading" @click="load">刷新记录</Button>
    </div>
    <div v-if="errorText" class="mb-2 text-sm text-red-500">{{ errorText }}</div>
    <div class="overflow-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="text-left text-gray-500">
            <th class="py-2 pr-3 font-normal">测试 / 对象</th>
            <th class="py-2 pr-3 font-normal">验证方式</th>
            <th class="py-2 pr-3 font-normal">状态</th>
            <th class="py-2 pr-3 font-normal">测试时间</th>
            <th class="py-2 pr-3 font-normal">结果</th>
            <th class="py-2 font-normal">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading">
            <td class="py-6 text-center text-gray-500" colspan="6"><Spin /></td>
          </tr>
          <tr v-else-if="rows.length === 0">
            <td class="py-6 text-center text-gray-500" colspan="6">暂无匹配的测试记录</td>
          </tr>
          <template v-else>
            <tr v-for="row in rows" :key="row.id" class="border-t align-top">
              <td class="py-2 pr-3">
                <div class="font-medium">{{ row.title }}</div>
                <div class="text-xs text-gray-500">{{ row.subject }}</div>
              </td>
              <td class="py-2 pr-3">{{ LEVEL_LABELS[row.evidence_level] || row.evidence_level }}</td>
              <td class="py-2 pr-3">
                <Tag :color="STATUS_COLORS[row.status] || 'default'">
                  {{ STATUS_LABELS[row.status] || row.status }}
                </Tag>
              </td>
              <td class="py-2 pr-3 text-xs">{{ recordedTime(row) }}</td>
              <td class="max-w-[360px] py-2 pr-3 text-xs whitespace-normal">{{ row.summary }}</td>
              <td class="py-2">
                <Button size="small" @click="openDetail(row.id)">查看证据</Button>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
    <div class="mt-2 flex items-center justify-between text-xs text-gray-500">
      <span>共 {{ total }} 条 · 第 {{ page }} / {{ pages }} 页</span>
      <div class="flex gap-2">
        <Button :disabled="page <= 1" size="small" @click="prevPage">上一页</Button>
        <Button :disabled="page >= pages" size="small" @click="nextPage">下一页</Button>
      </div>
    </div>

    <Modal
      v-model:open="detailOpen"
      :footer="null"
      :width="900"
      title="测试详情与证据"
      @cancel="detailOpen = false"
    >
      <div v-if="detailLoading" class="py-8 text-center"><Spin /></div>
      <div v-else-if="detail">
        <h5 class="mb-1 flex items-center gap-2 text-base font-semibold">
          {{ detail.title }}
          <Tag :color="STATUS_COLORS[detail.status] || 'default'">
            {{ STATUS_LABELS[detail.status] || detail.status }}
          </Tag>
        </h5>
        <p class="text-sm text-gray-600">{{ detail.summary }}</p>
        <Alert
          class="mb-2"
          :message="detail.boundary || LEVEL_LABELS[detail.evidence_level] || ''"
          show-icon
          type="info"
        />
        <p class="text-xs text-gray-500">
          测试时间：{{ detail.started_at }} → {{ detail.finished_at }}
          · 登记时间：{{ detail.recorded_at }}
        </p>
        <h6 class="mt-3 mb-1 font-semibold">校验项</h6>
        <div class="max-h-[340px] overflow-auto">
          <div
            v-for="(check, ci) in detail.evidence?.checks || []"
            :key="ci"
            class="border-b py-2"
          >
            <Tag :color="STATUS_COLORS[check.status] || 'default'">
              {{ STATUS_LABELS[check.status] || check.status }}
            </Tag>
            <strong>{{ check.name }}</strong>
            <div class="text-xs text-gray-500">{{ check.detail || '' }}</div>
          </div>
        </div>
        <h6 class="mt-3 mb-1 font-semibold">产物与日志</h6>
        <div
          v-for="(file, fi) in detail.evidence?.files || []"
          :key="fi"
          class="my-2 rounded border p-2 text-xs"
        >
          <div class="break-all">{{ file.path }}</div>
          <div v-if="file.sha256" class="break-all">SHA256: {{ file.sha256 }}</div>
          <div v-if="file.size_bytes">{{ file.size_bytes }} bytes</div>
          <Button
            v-if="['log', 'report'].includes(file.kind)"
            size="small"
            type="link"
            @click="readEvidence(detail.id, fi)"
          >
            读取日志 / 报告
          </Button>
        </div>
        <pre
          v-if="evidenceText"
          class="mt-2 max-h-[320px] overflow-auto rounded bg-gray-50 p-3 text-xs whitespace-pre-wrap break-all"
        >{{ evidenceText }}</pre>
      </div>
    </Modal>
  </div>
</template>
