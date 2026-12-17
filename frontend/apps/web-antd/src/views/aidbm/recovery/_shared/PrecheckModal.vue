<script lang="ts" setup>
/**
 * 恢复预检报告弹窗（等价旧 precheck.js 的预检结果渲染）。
 */
import { computed } from 'vue';

import { Alert, Button, Modal, Spin, Table, Tag } from 'ant-design-vue';

import {
  PRECHECK_HEAD_LABELS,
  PRECHECK_ITEM_NAMES,
  PRECHECK_LEVEL_COLORS,
  PRECHECK_LEVEL_LABELS,
} from './labels';

defineOptions({ name: 'RecoveryPrecheckModal' });

const props = withDefaults(
  defineProps<{
    error?: string;
    goText?: string;
    loading?: boolean;
    open: boolean;
    result?: any;
    title?: string;
  }>(),
  { error: '', goText: '', loading: false, result: null, title: '恢复预检' },
);

const emit = defineEmits<{
  go: [];
  'update:open': [value: boolean];
}>();

const items = computed<any[]>(() =>
  Array.isArray(props.result?.items) ? props.result.items : [],
);

const columns = [
  { dataIndex: 'item', key: 'item', title: '检测项', width: 130 },
  { dataIndex: 'level', key: 'level', title: '结果', width: 70 },
  { dataIndex: 'message', key: 'message', title: '说明' },
];

const level = computed(() => String(props.result?.level || 'unknown'));
const levelColor = computed(() => PRECHECK_LEVEL_COLORS[level.value] || 'default');
const headLabel = computed(() => PRECHECK_HEAD_LABELS[level.value] || level.value);

function close() {
  emit('update:open', false);
}

function go() {
  emit('go');
}
</script>

<template>
  <Modal
    :open="open"
    :title="title"
    :width="760"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <Spin v-if="loading" tip="正在探测：任务配置 / 目标端 / 产物 / 工具 / 空间，请稍候…">
      <div class="h-32"></div>
    </Spin>
    <Alert v-else-if="error" :message="error" show-icon type="error" />
    <template v-else-if="result">
      <div class="mb-3 flex flex-wrap items-center gap-2">
        <Tag :color="levelColor">{{ headLabel }}</Tag>
        <span class="text-sm text-muted-foreground">
          预检=探测非演练：不落盘产物、不写目标库；通过代表当前配置的已知前置条件均满足。
        </span>
      </div>
      <Table
        :columns="columns"
        :data-source="items"
        :pagination="false"
        :row-key="(row: any) => row.item + '|' + row.message"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'item'">
            {{ PRECHECK_ITEM_NAMES[record.item] || record.item }}
          </template>
          <template v-else-if="column.key === 'level'">
            <Tag :color="PRECHECK_LEVEL_COLORS[record.level] || 'default'">
              {{ PRECHECK_LEVEL_LABELS[record.level] || record.level }}
            </Tag>
          </template>
          <template v-else>
            <span class="text-sm">{{ record.message }}</span>
          </template>
        </template>
      </Table>
    </template>
    <template #footer>
      <Button @click="close">关闭</Button>
      <Button v-if="goText && result?.ok" type="primary" @click="go">
        {{ goText }}
      </Button>
    </template>
  </Modal>
</template>
