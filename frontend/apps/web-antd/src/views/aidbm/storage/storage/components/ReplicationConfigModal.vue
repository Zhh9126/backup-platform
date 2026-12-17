<script lang="ts" setup>
/** 复制策略配置（旧 storage.html #replicateConfigModal）。 */
import { reactive, ref, watch } from 'vue';

import {
  Checkbox,
  InputNumber,
  message,
  Modal,
  Select,
  SelectOption,
} from 'ant-design-vue';

import { storageApi } from '#/api/aidbm/storage';
import { getApiErrorText, isApiError } from '#/utils/aidbm';

defineOptions({ name: 'StorageReplicationConfigModal' });

const props = defineProps<{ open: boolean }>();
const emit = defineEmits<{ 'update:open': [value: boolean]; saved: [] }>();

const saving = ref(false);
const form = reactive({
  l1: true,
  l2: true,
  l3: true,
  maxRetries: 3,
  retryInterval: 30,
  timing: 'immediate',
});

async function init() {
  try {
    const cfg: any = await storageApi.replicationConfig();
    form.l1 = Boolean(cfg?.push_l1_minio);
    form.l2 = Boolean(cfg?.push_l2_s3);
    form.l3 = Boolean(cfg?.push_l3_local);
    form.timing = cfg?.timing || 'immediate';
    form.maxRetries = cfg?.max_retries || 3;
    form.retryInterval = cfg?.retry_interval || 30;
  } catch {
    // 使用默认值（默认三级全开）
    form.l1 = true;
    form.l2 = true;
    form.l3 = true;
    form.timing = 'immediate';
    form.maxRetries = 3;
    form.retryInterval = 30;
  }
}

async function save() {
  saving.value = true;
  try {
    const res: any = await storageApi.saveReplicationConfig({
      max_retries: Number(form.maxRetries) || 3,
      push_l1_minio: form.l1 ? 1 : 0,
      push_l2_s3: form.l2 ? 1 : 0,
      push_l3_local: form.l3 ? 1 : 0,
      retry_interval: Number(form.retryInterval) || 30,
      timing: form.timing,
    });
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '保存失败'));
      return;
    }
    message.success('复制策略已保存');
    emit('update:open', false);
    emit('saved');
  } catch {
    /* 请求层已提示 */
  } finally {
    saving.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) void init();
  },
);
</script>

<template>
  <Modal
    :open="open"
    :confirm-loading="saving"
    title="复制策略配置"
    cancel-text="取消"
    ok-text="保存策略"
    width="560px"
    @cancel="emit('update:open', false)"
    @ok="save"
  >
    <div class="mb-3 text-sm text-gray-500">
      配置备份完成后数据的级联复制方向与时机。修改后立即生效。
    </div>
    <div class="mb-3">
      <div class="mb-1 text-sm font-medium">复制到以下层级</div>
      <div class="flex flex-col gap-1">
        <Checkbox v-model:checked="form.l1">L1 · MinIO 热数据</Checkbox>
        <Checkbox v-model:checked="form.l2">L2 · S3 冷数据</Checkbox>
        <Checkbox v-model:checked="form.l3">L3 · 源端本地路径导出</Checkbox>
      </div>
      <div class="mt-1 text-xs text-gray-500">
        备份完成后，本地备份文件将按勾选项并行复制到对应层级存储目标。
      </div>
    </div>
    <div class="mb-3">
      <div class="mb-1 text-sm font-medium">复制时机</div>
      <Select v-model:value="form.timing" class="w-full">
        <SelectOption value="immediate">实时（备份完成后立即执行）</SelectOption>
        <SelectOption value="delay_5min">延迟 5 分钟</SelectOption>
        <SelectOption value="delay_30min">延迟 30 分钟</SelectOption>
        <SelectOption value="delay_1hour">延迟 1 小时</SelectOption>
        <SelectOption value="manual">仅手动触发</SelectOption>
      </Select>
    </div>
    <div class="mb-1 text-sm font-medium">失败处理</div>
    <div class="grid grid-cols-2 gap-3">
      <div>
        <div class="mb-1 text-xs text-gray-500">最大重试次数</div>
        <InputNumber v-model:value="form.maxRetries" :max="10" :min="0" class="w-full" />
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">重试间隔(秒)</div>
        <InputNumber v-model:value="form.retryInterval" :max="300" :min="5" class="w-full" />
      </div>
    </div>
  </Modal>
</template>
