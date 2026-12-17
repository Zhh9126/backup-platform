<script lang="ts" setup>
/** 从副本清单导入（旧 openReplicaImport 动态弹窗）。 */
import { reactive, ref, watch } from 'vue';

import {
  Input,
  message,
  Modal,
  Select,
  SelectOption,
} from 'ant-design-vue';

import { policyApi, storageApi } from '#/api/aidbm/storage';
import { getApiErrorText, isApiError } from '#/utils/aidbm';

defineOptions({ name: 'StorageReplicaImportModal' });

const props = defineProps<{ open: boolean }>();
const emit = defineEmits<{ 'update:open': [value: boolean]; saved: [] }>();

const saving = ref(false);
const targets = ref<any[]>([]);
const tasks = ref<any[]>([]);
const form = reactive({
  checksum: '',
  manifestKey: '',
  taskId: '',
  targetId: '',
});

async function init() {
  form.targetId = '';
  form.taskId = '';
  form.manifestKey = '';
  form.checksum = '';
  try {
    const [targetData, taskData]: any[] = await Promise.all([
      storageApi.targets(),
      policyApi.tasks(1000),
    ]);
    targets.value = (Array.isArray(targetData?.targets) ? targetData.targets : []).filter(
      (t: any) => Boolean(t.enabled),
    );
    tasks.value = Array.isArray(taskData)
      ? taskData
      : Array.isArray(taskData?.items)
        ? taskData.items
        : Array.isArray(taskData?.data)
          ? taskData.data
          : [];
  } catch {
    /* 请求层已提示 */
  }
}

async function submit() {
  if (!form.targetId || !form.taskId || !form.manifestKey.trim()) {
    message.warning('请选择存储目标、关联备份任务并填写副本清单对象键');
    return;
  }
  saving.value = true;
  try {
    const res: any = await storageApi.importReplica({
      expected_checksum: form.checksum.trim(),
      manifest_key: form.manifestKey.trim(),
      target_id: Number(form.targetId),
      task_id: Number(form.taskId),
    });
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '导入失败'));
      return;
    }
    message.success(`副本已导入，备份记录编号：${res?.record_id ?? '-'}`);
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
    title="从副本清单导入"
    cancel-text="取消"
    ok-text="校验并导入"
    width="560px"
    @cancel="emit('update:open', false)"
    @ok="submit"
  >
    <div class="mb-3 text-sm text-gray-500">
      源平台不可用时，可将完整副本校验后登记到本平台。增量副本需先补齐恢复链。
    </div>
    <div class="flex flex-col gap-3">
      <div>
        <div class="mb-1 text-sm">存储目标</div>
        <Select v-model:value="form.targetId" class="w-full">
          <SelectOption value="">请选择存储目标</SelectOption>
          <SelectOption v-for="t in targets" :key="t.id" :value="String(t.id)">
            {{ t.name }}
          </SelectOption>
        </Select>
      </div>
      <div>
        <div class="mb-1 text-sm">关联备份任务</div>
        <Select v-model:value="form.taskId" class="w-full">
          <SelectOption value="">请选择备份任务</SelectOption>
          <SelectOption v-for="t in tasks" :key="t.id" :value="String(t.id)">
            {{ t.name }} ({{ t.db_type }})
          </SelectOption>
        </Select>
      </div>
      <div>
        <div class="mb-1 text-sm">副本清单对象键</div>
        <Input v-model:value="form.manifestKey" placeholder="pool/...aidbm-replica.json" />
      </div>
      <div>
        <div class="mb-1 text-sm">可信 SHA256（可选）</div>
        <Input v-model:value="form.checksum" placeholder="64 位十六进制" />
      </div>
    </div>
  </Modal>
</template>
