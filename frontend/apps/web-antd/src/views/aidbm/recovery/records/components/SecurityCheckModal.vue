<script lang="ts" setup>
/**
 * 恢复点安全检测（启发式：体积突变/熵值/结构嗅探；非病毒查杀）。
 */
import { computed, ref, watch } from 'vue';

import { Alert, Button, Modal, Spin, Table, Tag } from 'ant-design-vue';

import { getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

const props = defineProps<{
  open: boolean;
  recordId: null | number | string;
}>();

const emit = defineEmits<{
  'update:open': [value: boolean];
}>();

const loading = ref(false);
const result = ref<any>(null);
const errorText = ref('');

const columns: any[] = [
  { dataIndex: 'item', key: 'item', title: '检测项', width: 180 },
  { dataIndex: 'level', key: 'level', title: '结果', width: 100 },
  { dataIndex: 'message', key: 'message', title: '说明' },
];

const levelInfo = computed(() => {
  const level = String(result.value?.level || '');
  const map: Record<string, { color: string; label: string }> = {
    clean: { color: 'success', label: '未发现异常' },
    suspect: { color: 'error', label: '发现可疑特征' },
    unknown: { color: 'default', label: '无法判定' },
  };
  return map[level] || { color: 'default', label: level || '检测结果' };
});

async function run() {
  if (!props.recordId) return;
  loading.value = true;
  errorText.value = '';
  result.value = null;
  try {
    result.value = await recoveryApi.securityCheckRecord(props.recordId);
  } catch (error: any) {
    errorText.value = getErrorMessage(error, '安全检测失败');
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) void run();
  },
);

function close() {
  emit('update:open', false);
}

function checkColor(level: any): string {
  return { clean: 'success', suspect: 'error', unknown: 'default' }[String(level)] || 'default';
}

function checkLabel(level: any): string {
  return { clean: '正常', suspect: '可疑', unknown: '不判定' }[String(level)] || String(level);
}
</script>

<template>
  <Modal
    :open="open"
    :title="`恢复点安全检测（记录 ${recordId ?? ''}）`"
    :width="760"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <Spin :spinning="loading" tip="安全检测中…">
      <Alert v-if="errorText" :message="errorText" show-icon type="error" />
      <template v-else-if="result">
        <Alert
          class="mb-2"
          message="启发式检测（体积突变 / 熵值 / 结构嗅探）。离线环境无病毒库，不做病毒查杀；「可疑」仅提示风险并留审计日志，是否信任该恢复点请结合业务判断。"
          show-icon
          type="warning"
        />
        <div class="mb-2">
          <Tag :color="levelInfo.color">{{ levelInfo.label }}</Tag>
          <span class="text-sm text-muted-foreground">检测完成</span>
        </div>
        <Table
          :columns="columns"
          :data-source="Array.isArray(result.checks) ? result.checks : []"
          :pagination="false"
          row-key="item"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'level'">
              <Tag :color="checkColor(record.level)">{{ checkLabel(record.level) }}</Tag>
            </template>
            <template v-else-if="column.key === 'message'">
              <span class="text-sm">{{ record.message }}</span>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] ?? '-' }}
            </template>
          </template>
        </Table>
      </template>
    </Spin>
    <template #footer>
      <Button :loading="loading" @click="run">重新检测</Button>
      <Button type="primary" @click="close">关闭</Button>
    </template>
  </Modal>
</template>
