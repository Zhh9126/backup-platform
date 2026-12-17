<script lang="ts" setup>
/**
 * 存储副本：查看该备份在各存储目标上的对象位置，可一键取回（核对 SHA256）。
 */
import { computed, ref, watch } from 'vue';

import { Alert, Button, Modal, Spin, Table, Tag, message } from 'ant-design-vue';

import { formatBytes, formatDateTime, getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

type Row = Record<string, any>;

const props = defineProps<{
  open: boolean;
  recordId: null | number | string;
}>();

const emit = defineEmits<{
  'update:open': [value: boolean];
}>();

const copies = ref<Row[]>([]);
const localPath = ref('');
const localExists = ref(false);
const loading = ref(false);
const errorText = ref('');
const fetchingId = ref<null | number | string>(null);
const msg = ref('');

const columns: any[] = [
  { dataIndex: 'target_name', key: 'target_name', title: '存储目标' },
  { dataIndex: 'type', key: 'type', title: '类型', width: 90 },
  { dataIndex: 'object_key', key: 'object_key', title: '对象键' },
  { key: 'size', title: '大小', width: 90 },
  { key: 'at', title: '复制时间', width: 160 },
  { key: 'state', title: '状态', width: 100 },
  { key: 'action', title: '操作', width: 90 },
];

const localTip = computed(() =>
  localExists.value
    ? '本地产物在位'
    : copies.value.length > 0
      ? '本地产物已不在（恢复时平台会自动从下列副本取回并校验；也可手动取回）'
      : '本地产物已不在，且无远端副本（备份时未启用存储目标，或复制失败）',
);

async function load() {
  if (!props.recordId) return;
  loading.value = true;
  errorText.value = '';
  msg.value = '';
  try {
    const res: any = await recoveryApi.getRecordRemoteCopies(props.recordId);
    copies.value = Array.isArray(res?.copies) ? res.copies : [];
    localPath.value = res?.local_path || '';
    localExists.value = Boolean(res?.local_exists);
  } catch (error: any) {
    errorText.value = getErrorMessage(error, '查询副本失败');
    copies.value = [];
  } finally {
    loading.value = false;
  }
}

async function fetchCopy(row: Row) {
  if (!props.recordId || !(row.target_exists && row.target_enabled)) return;
  fetchingId.value = row.target_id;
  msg.value = '取回中…（大文件可能需要一段时间）';
  try {
    const r: any = await recoveryApi.fetchFromStorage(props.recordId, row.target_id);
    const okMsg = r?.checksum_match
      ? `已从「${r?.target_name || ''}」取回并校验通过：${r?.path || ''}（${formatBytes(r?.size || 0)}）`
      : `已取回（记录无校验基线，未比对）：${r?.path || ''}（${formatBytes(r?.size || 0)}）`;
    msg.value = okMsg;
    message.success('取回成功');
  } catch (error: any) {
    const details = error?.response?.data?.details;
    const extra = Array.isArray(details) ? `；${details.join('；')}` : '';
    msg.value = `取回失败：${getErrorMessage(error, '取回失败')}${extra}`;
    message.error('取回失败');
  } finally {
    fetchingId.value = null;
  }
}

function statusText(row: Row): string {
  if (!row.target_exists) return '目标已删除';
  if (!row.target_enabled) return '已停用';
  return '可用';
}

function statusColor(row: Row): string {
  if (!row.target_exists) return 'default';
  if (!row.target_enabled) return 'warning';
  return 'success';
}

watch(
  () => props.open,
  (open) => {
    if (open) void load();
  },
);

function close() {
  emit('update:open', false);
}
</script>

<template>
  <Modal
    :open="open"
    :title="`存储副本（记录 ${recordId ?? ''}）`"
    :width="860"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <Spin :spinning="loading">
      <Alert
        v-if="errorText"
        class="mb-2"
        :message="errorText"
        show-icon
        type="error"
      />
      <div class="mb-2 text-sm">
        <Tag :color="localExists ? 'success' : 'warning'">{{ localTip }}</Tag>
        <div v-if="localExists && localPath" class="mt-1 font-mono text-xs text-muted-foreground">
          {{ localPath }}
        </div>
      </div>
      <Table
        :columns="columns"
        :data-source="copies"
        :locale="{ emptyText: '没有远端副本。到「存储管理」新增并启用存储目标后，新的备份会自动复制过去。' }"
        :pagination="false"
        :row-key="(row: any) => `${row.target_id}-${row.object_key}`"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'type'">
            <Tag>{{ record.type || '-' }}</Tag>
          </template>
          <template v-else-if="column.key === 'object_key'">
            <span class="font-mono text-xs break-all">{{ record.object_key || '-' }}</span>
          </template>
          <template v-else-if="column.key === 'size'">
            {{ record.size ? formatBytes(record.size) : '-' }}
          </template>
          <template v-else-if="column.key === 'at'">
            {{ formatDateTime(record.at) }}
          </template>
          <template v-else-if="column.key === 'state'">
            <Tag :color="statusColor(record)">{{ statusText(record) }}</Tag>
          </template>
          <template v-else-if="column.key === 'action'">
            <Button
              v-if="record.target_exists && record.target_enabled"
              :loading="fetchingId === record.target_id"
              size="small"
              @click="fetchCopy(record)"
            >
              取回
            </Button>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] ?? '-' }}
          </template>
        </template>
      </Table>
      <Alert
        class="mt-3"
        message="取回会把对象下载到 BACKUP_ROOT/fetched/ 并核对 SHA256，校验一致才算成功；恢复流程在本地找不到产物时也会自动走这条通道。"
        show-icon
        type="info"
      />
      <div v-if="msg" class="mt-2 text-sm">{{ msg }}</div>
    </Spin>

    <template #footer>
      <Button @click="close">关闭</Button>
    </template>
  </Modal>
</template>
