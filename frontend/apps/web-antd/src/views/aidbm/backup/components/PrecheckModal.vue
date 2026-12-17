<script lang="ts" setup>
/**
 * 备份预检弹窗（旧 BKP.runBackupPrecheck）。
 *   precheckRef.value?.run(taskId)
 * 结果：{ ok, level, task_name, items:[{item, level, message}] }。
 */
import { computed, ref } from 'vue';

import { Alert, Button, Modal, Spin, Tag } from 'ant-design-vue';

import { tasksApi } from '#/api/aidbm/backup';
import { getErrorMessage } from '#/utils/aidbm';

defineOptions({ name: 'BackupPrecheckModal' });

const emit = defineEmits<{ run: [taskId: number | string] }>();

const ITEM_NAMES: Record<string, string> = {
  task_config: '任务配置',
  ssh_channel: 'SSH 通道',
  source_connectivity: '源库连通',
  backup_tools: '备份工具',
  object_readability: '对象可读性',
  physical_note: '物理模式提示',
  rman_dir: 'RMAN 备份目录',
  remote_stage: '远端暂存目录',
  data_dir_hygiene: '数据目录卫生',
  bad_block: '坏块检测',
  disk_space: '存储空间',
  artifact: '备份产物',
  integrity: '完整性校验',
  structure: '结构探测',
  target_channel: '恢复目标',
  restore_tools: '恢复工具',
  target_db: '目标库连通',
  restore_space: '恢复空间',
};

const LEVELS: Record<string, { color: string; label: string }> = {
  pass: { color: 'success', label: '通过' },
  warn: { color: 'warning', label: '警告' },
  fail: { color: 'error', label: '阻断' },
  skip: { color: 'default', label: '跳过' },
  unknown: { color: 'default', label: '未知' },
};

const HEAD_LABELS: Record<string, string> = {
  pass: '可以执行',
  warn: '有风险，可尝试执行',
  fail: '存在阻断项，请先修复',
  unknown: '无法判定',
};

const open = ref(false);
const loading = ref(false);
const result = ref<any>(null);
const errorText = ref('');
const taskId = ref<null | number | string>(null);

const level = computed(() => String(result.value?.level || ''));
const head = computed(() => ({
  color: LEVELS[level.value]?.color || 'default',
  label: HEAD_LABELS[level.value] || level.value || '结果',
}));
const items = computed<any[]>(() =>
  Array.isArray(result.value?.items) ? result.value.items : [],
);

async function run(id: number | string) {
  taskId.value = id;
  open.value = true;
  loading.value = true;
  result.value = null;
  errorText.value = '';
  try {
    result.value = await tasksApi.precheck(id);
  } catch (error) {
    errorText.value = getErrorMessage(error);
  } finally {
    loading.value = false;
  }
}

function goRun() {
  if (taskId.value !== null) {
    emit('run', taskId.value);
    open.value = false;
  }
}

defineExpose({ run });
</script>

<template>
  <Modal
    v-model:open="open"
    :footer="null"
    :width="780"
    title="备份预检"
    @cancel="open = false"
  >
    <div v-if="loading" class="py-8 text-center">
      <Spin />
      <div class="mt-2 text-sm text-gray-500">
        正在探测：任务配置 / SSH 通道 / 源库连通 / 备份工具 / 存储空间（通常 5~30 秒）
      </div>
    </div>
    <div v-else-if="errorText">
      <Alert :message="`预检失败：${errorText}`" show-icon type="error" />
    </div>
    <div v-else-if="result">
      <div class="mb-2 flex flex-wrap items-center gap-2">
        <Tag :color="head.color">{{ head.label }}</Tag>
        <span class="font-medium">{{ result.task_name || `任务 ${taskId}` }}</span>
        <span class="text-xs text-gray-500">
          预检=探测非演练：不落盘产物、不写目标库；通过代表当前配置的已知前置条件均满足。
        </span>
      </div>
      <table class="w-full text-sm">
        <thead>
          <tr class="text-left text-gray-500">
            <th class="w-32 py-1 font-normal">检测项</th>
            <th class="w-20 py-1 font-normal">结果</th>
            <th class="py-1 font-normal">说明</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(it, idx) in items" :key="idx" class="border-t">
            <td class="py-1.5 pr-2 align-top">{{ ITEM_NAMES[it.item] || it.item }}</td>
            <td class="py-1.5 pr-2 align-top">
              <Tag :color="LEVELS[it.level]?.color || 'default'">
                {{ LEVELS[it.level]?.label || it.level }}
              </Tag>
            </td>
            <td class="py-1.5 align-top text-gray-600">{{ it.message }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="mt-4 flex justify-end gap-2">
      <Button @click="open = false">关闭</Button>
      <Button v-if="result?.ok" type="primary" @click="goRun">立即备份</Button>
    </div>
  </Modal>
</template>
