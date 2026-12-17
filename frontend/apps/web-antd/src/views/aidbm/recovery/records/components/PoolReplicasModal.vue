<script lang="ts" setup>
/**
 * 副本分布（两地三中心各池的副本与取回）。
 */
import { ref, watch } from 'vue';

import { Alert, Button, Modal, Spin, Table, Tag, message } from 'ant-design-vue';

import { formatBytes, getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

type Row = Record<string, any>;

const props = defineProps<{
  open: boolean;
  recordId: null | number | string;
}>();

const emit = defineEmits<{
  'update:open': [value: boolean];
}>();

const loading = ref(false);
const errorText = ref('');
const replicas = ref<Row[]>([]);
const localPath = ref('');
const storageTier = ref('');
const fetchingId = ref<null | number | string>(null);
const msg = ref('');

const columns: any[] = [
  { dataIndex: 'chain_name', key: 'chain_name', title: '链路' },
  { key: 'site', title: '站点' },
  { key: 'status', title: '状态' },
  { key: 'object', title: '对象' },
  { key: 'size', title: '大小', width: 90 },
  { key: 'created_at', title: '时间', width: 170 },
  { key: 'action', title: '', width: 80 },
];

const SITE_LABELS: Record<string, string> = {
  production: '生产中心',
  same_city: '同城灾备',
  remote: '异地灾备',
};

async function load() {
  if (!props.recordId) return;
  loading.value = true;
  errorText.value = '';
  msg.value = '';
  try {
    const res: any = await recoveryApi.getPoolReplicas(props.recordId);
    replicas.value = Array.isArray(res?.replicas) ? res.replicas : [];
    localPath.value = res?.local_backup_path || '';
    storageTier.value = res?.storage_tier || '';
  } catch (error: any) {
    errorText.value = getErrorMessage(error, '加载副本失败');
    replicas.value = [];
  } finally {
    loading.value = false;
  }
}

async function fetchBack(row: Row) {
  if (!row?.id) {
    message.warning('副本记录无效');
    return;
  }
  fetchingId.value = row.id;
  msg.value = '正在从异地池取回…';
  try {
    const res: any = await recoveryApi.fetchPoolBack({
      log_id: Number(row.id),
      record_id: Number(props.recordId),
    });
    const result = res?.result || {};
    msg.value = res?.ok
      ? `已取回：${result.dest || ''}（${formatBytes(result.size_bytes || 0)}）`
      : '取回失败';
    message[res?.ok ? 'success' : 'error'](msg.value);
  } catch (error: any) {
    msg.value = `取回失败：${getErrorMessage(error, '取回失败')}`;
    message.error(msg.value);
  } finally {
    fetchingId.value = null;
  }
}

function statusLabel(row: Row): string {
  if (row.status === 'success') {
    return row.recoverable ? '副本已校验' : '副本待校验';
  }
  if (row.status === 'skipped') return '跳过';
  return '失败';
}

function statusColor(row: Row): string {
  if (row.status === 'success') return row.recoverable ? 'success' : 'warning';
  if (row.status === 'skipped') return 'default';
  return 'error';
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
    :title="`副本分布（备份记录 ${recordId ?? ''}）`"
    :width="900"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <Spin :spinning="loading">
      <Alert v-if="errorText" :message="errorText" show-icon type="error" />
      <template v-else>
        <div v-if="replicas.length === 0" class="text-sm text-muted-foreground">
          该记录暂无池副本（未配置启用的复制作业链，或配置链之前备份）。
        </div>
        <Table
          v-else
          :columns="columns"
          :data-source="replicas"
          :pagination="false"
          :row-key="(row: any) => `${row.chain_id}-${row.id ?? row.object_key}`"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'site'">
              <span class="text-sm">S{{ record.seq }} {{ record.target_name }}</span>
              <div class="text-xs text-muted-foreground">
                {{ SITE_LABELS[record.site_role] || record.site_role || '' }}
              </div>
            </template>
            <template v-else-if="column.key === 'status'">
              <Tag :color="statusColor(record)">{{ statusLabel(record) }}</Tag>
            </template>
            <template v-else-if="column.key === 'object'">
              <span class="font-mono text-xs break-all">{{ record.object_key || '-' }}</span>
              <div class="text-xs text-muted-foreground">{{ record.manifest_key || '' }}</div>
            </template>
            <template v-else-if="column.key === 'size'">
              {{ formatBytes(record.size_bytes || 0) }}
            </template>
            <template v-else-if="column.key === 'created_at'">
              {{ String(record.created_at || '').slice(0, 19) }}
            </template>
            <template v-else-if="column.key === 'action'">
              <Button
                v-if="record.fetchable"
                :loading="fetchingId === record.id"
                size="small"
                @click="fetchBack(record)"
              >
                取回
              </Button>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] ?? '-' }}
            </template>
          </template>
        </Table>
        <div class="mt-2 text-xs text-muted-foreground">
          本地一层：{{ localPath || '-' }} · tier={{ storageTier || '-' }}
        </div>
        <div v-if="msg" class="mt-1 text-sm">{{ msg }}</div>
      </template>
    </Spin>

    <template #footer>
      <Button @click="close">关闭</Button>
    </template>
  </Modal>
</template>
