<script lang="ts" setup>
/**
 * 恢复记录（/restore_records）：统一恢复历史（含操作系统恢复作业异源行）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';

import { useRoute } from 'vue-router';

import {
  Alert,
  Button,
  Input,
  Modal,
  Pagination,
  Select,
  Spin,
  Table,
} from 'ant-design-vue';

import { PageContainer, StatusTag } from '#/components/aidbm';
import { asList, formatDateTime, getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import {
  RESTORE_RECORD_TYPE_OPTIONS,
  recTypeMatch,
  restoreVolumeText,
  restoreVolumeTitle,
} from '../_shared/labels';

type Row = Record<string, any>;

const PAGE_SIZE = 10;
const route = useRoute();

const rawRows = ref<Row[]>([]);
const loading = ref(false);
const errorText = ref('');
const keyword = ref('');
const typeFilter = ref('');
const statusFilter = ref('');
const page = ref(1);
const selectedKeys = ref<Array<number | string>>([]);

const logOpen = ref(false);
const logLoading = ref(false);
const logContent = ref('');
const logTitle = ref('恢复详细日志');

let searchTimer: null | ReturnType<typeof setTimeout> = null;

const filteredRows = computed(() => {
  const st = statusFilter.value;
  const type = typeFilter.value;
  return rawRows.value
    .filter((row) => (st ? row.status === st : true))
    .filter((row) => recTypeMatch(row, type));
});

const pagedRows = computed(() => {
  const start = (page.value - 1) * PAGE_SIZE;
  return filteredRows.value.slice(start, start + PAGE_SIZE);
});

const rowSelection = computed<any>(() => ({
  getCheckboxProps: (record: Row) => ({ disabled: Boolean(record.is_unified) }),
  onChange: (keys: Array<number | string>) => {
    selectedKeys.value = keys;
  },
  preserveSelectedRowKeys: true,
  selectedRowKeys: selectedKeys.value,
}));

const columns: any[] = [
  { key: 'no', title: '#', width: 56 },
  { key: 'record_id', title: '备份记录', width: 90 },
  { key: 'biz', title: '业务系统' },
  { key: 'host', title: '备份 IP', width: 130 },
  { key: 'dbtype', title: '备份类型', width: 110 },
  { key: 'backup_started', title: '备份时间', width: 165 },
  { key: 'volume', title: '恢复数据量', width: 170 },
  { key: 'target_host', title: '目标主机', width: 140 },
  { key: 'target_db', title: '目标库', width: 140 },
  { key: 'started', title: '恢复开始', width: 165 },
  { key: 'status', title: '状态', width: 100 },
  { key: 'operator', title: '操作人', width: 90 },
  { key: 'message', title: '说明', width: 220 },
  { key: 'actions', title: '详细日志', width: 90 },
];

function rowKey(row: Row): number | string {
  return row.is_unified ? String(row.uid || row.id) : row.id;
}

async function loadRecords() {
  loading.value = true;
  errorText.value = '';
  const params: Row = { source: 'all' };
  if (keyword.value.trim()) params.keyword = keyword.value.trim();
  try {
    const res = await recoveryApi.getRestores(params);
    rawRows.value = asList<Row>(res);
  } catch (error: any) {
    rawRows.value = [];
    errorText.value = getErrorMessage(error, '加载恢复记录失败');
  } finally {
    loading.value = false;
  }
}

function onSearchInput() {
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    void loadRecords();
  }, 300);
}

async function viewLog(record: Row) {
  logTitle.value = '恢复详细日志';
  logOpen.value = true;
  if (record.is_unified) {
    logLoading.value = true;
    logContent.value = '加载中…';
    try {
      const d: any = await recoveryApi.getOsRecordLog(Number(record.record_id));
      logContent.value = d?.text || d?.message || '暂无详细日志';
    } catch (error: any) {
      logContent.value = `读取日志失败: ${getErrorMessage(error, '未知错误')}`;
    } finally {
      logLoading.value = false;
    }
    return;
  }
  logContent.value = record.detail_log || record.message || '暂无详细日志';
}

watch(
  () => filteredRows.value.length,
  (len) => {
    const max = Math.max(1, Math.ceil(len / PAGE_SIZE));
    if (page.value > max) page.value = max;
  },
);

onMounted(async () => {
  // ?type= 深链只应用一次
  const qType = route.query.type ? String(route.query.type) : '';
  if (qType) typeFilter.value = qType;
  await loadRecords();
});

onBeforeUnmount(() => {
  if (searchTimer) clearTimeout(searchTimer);
});
</script>

<template>
  <PageContainer title="恢复记录" subtitle="查看与追溯历次数据恢复操作结果">
    <div class="mb-3 flex flex-wrap items-center gap-2">
      <Input
        v-model:value="keyword"
        class="max-w-64"
        placeholder="搜索业务系统 / IP…"
        @input="onSearchInput"
        @press-enter="loadRecords()"
      />
      <Select
        v-model:value="typeFilter"
        class="w-40"
        :options="RESTORE_RECORD_TYPE_OPTIONS"
      />
      <Select
        v-model:value="statusFilter"
        class="w-36"
        :options="[
          { label: '全部状态', value: '' },
          { label: '仅成功', value: 'success' },
          { label: '仅失败', value: 'failed' },
        ]"
      />
      <span class="text-sm text-muted-foreground">已选 {{ selectedKeys.length }} 项</span>
    </div>

    <Alert v-if="errorText" class="mb-3" :message="errorText" show-icon type="error" />

    <Spin :spinning="loading">
      <Table
        :columns="columns"
        :data-source="pagedRows"
        :locale="{ emptyText: '暂无恢复记录' }"
        :pagination="false"
        :row-key="rowKey"
        :row-selection="rowSelection"
        :scroll="pagedRows.length > 0 ? { x: 1850 } : undefined"
        size="small"
      >
        <template #bodyCell="{ column, record, index }">
          <template v-if="column.key === 'no'">
            {{ (page - 1) * PAGE_SIZE + index + 1 }}
          </template>
          <template v-else-if="column.key === 'record_id'">
            {{ record.record_id || '-' }}
          </template>
          <template v-else-if="column.key === 'biz'">
            <div>{{ record.biz_label || record.task_name || '-' }}</div>
            <div v-if="!record.is_unified" class="text-xs text-muted-foreground">
              {{ record.host_ip || '-' }}
            </div>
          </template>
          <template v-else-if="column.key === 'host'">
            <code>{{ record.host_ip || '-' }}</code>
          </template>
          <template v-else-if="column.key === 'dbtype'">
            {{ record.db_type_display || record.db_type || '-' }}
          </template>
          <template v-else-if="column.key === 'backup_started'">
            {{ record.is_unified ? '-' : formatDateTime(record.backup_started_at) }}
          </template>
          <template v-else-if="column.key === 'volume'">
            <span :title="restoreVolumeTitle(record)">
              {{ restoreVolumeText(record) || '-' }}
            </span>
          </template>
          <template v-else-if="column.key === 'target_host'">
            {{ record.target_host || '-' }}
          </template>
          <template v-else-if="column.key === 'target_db'">
            {{ record.target_db || '-' }}
          </template>
          <template v-else-if="column.key === 'started'">
            {{ formatDateTime(record.started_at) }}
          </template>
          <template v-else-if="column.key === 'status'">
            <StatusTag :status="record.status" />
          </template>
          <template v-else-if="column.key === 'operator'">
            {{ record.is_unified ? '-' : record.operator || '-' }}
          </template>
          <template v-else-if="column.key === 'message'">
            <span :title="record.message || ''">{{ record.message || '' }}</span>
          </template>
          <template v-else-if="column.key === 'actions'">
            <Button size="small" type="link" @click="viewLog(record)">查看</Button>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] ?? '-' }}
          </template>
        </template>
      </Table>
    </Spin>

    <div class="mt-3 flex items-center justify-between gap-2">
      <span class="text-sm text-muted-foreground">
        共 {{ filteredRows.length }} 条 · 第 {{ page }} /
        {{ Math.max(1, Math.ceil(filteredRows.length / PAGE_SIZE)) }} 页
      </span>
      <Pagination
        v-model:current="page"
        :page-size="PAGE_SIZE"
        :show-size-changer="false"
        :total="filteredRows.length"
      />
    </div>

    <Modal
      v-model:open="logOpen"
      :footer="null"
      :title="logTitle"
      :width="900"
    >
      <Spin :spinning="logLoading">
        <pre
          class="max-h-[60vh] overflow-auto rounded bg-muted/40 p-3 text-xs whitespace-pre-wrap"
        >{{ logContent }}</pre>
      </Spin>
    </Modal>
  </PageContainer>
</template>
