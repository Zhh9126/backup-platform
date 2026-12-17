<script lang="ts" setup>
/** 修改本地备份存储位置（旧 storage.html #localRootModal）。 */
import { reactive, ref, watch } from 'vue';

import {
  Alert,
  Checkbox,
  Input,
  message,
  Modal,
} from 'ant-design-vue';

import { storageApi } from '#/api/aidbm/storage';
import { getApiErrorText, getErrorMessage, isApiError } from '#/utils/aidbm';

defineOptions({ name: 'StorageLocalRootModal' });

const props = defineProps<{ open: boolean }>();
const emit = defineEmits<{ 'update:open': [value: boolean]; saved: [] }>();

const info = ref<Record<string, any>>({});
const saving = ref(false);
const saveMsg = ref('');
const form = reactive({ migrate: false, path: '' });

async function init() {
  saveMsg.value = '';
  try {
    const d: any = await storageApi.localRoot();
    info.value = d || {};
    form.path = d?.path || '';
    form.migrate = false;
  } catch {
    /* 请求层已提示 */
  }
}

async function save() {
  const path = form.path.trim();
  if (!path) {
    saveMsg.value = '请填写目录路径';
    return;
  }
  saving.value = true;
  saveMsg.value = '';
  try {
    const r: any = await storageApi.updateLocalRoot({ migrate: form.migrate, path });
    if (isApiError(r)) {
      saveMsg.value = getApiErrorText(r, '保存失败');
      return;
    }
    message.success('本地备份存储位置已更新');
    const mv = r?.migrated;
    if (mv?.moved?.length) {
      message.success(`已迁移 ${mv.moved.length} 项历史备份`);
    }
    if (mv?.failed?.length) {
      saveMsg.value = `部分未迁移：${mv.failed.join('；')}`;
    }
    emit('update:open', false);
    emit('saved');
  } catch (error) {
    const data = (error as any)?.response?.data;
    saveMsg.value = data?.error || getErrorMessage(error);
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
    title="修改本地备份存储位置"
    cancel-text="取消"
    ok-text="保存"
    width="620px"
    @cancel="emit('update:open', false)"
    @ok="save"
  >
    <div class="mb-3">
      <div class="mb-1 text-sm font-medium">存储目录（绝对路径）</div>
      <Input v-model:value="form.path" placeholder="/data/backups" />
      <div class="mt-1 text-xs text-gray-500">
        当前来源：{{ info.source_label || '-' }}。
        <template v-if="info.source !== 'ui'">
          保存后将写入界面配置（优先级高于环境变量）。
        </template>
      </div>
    </div>
    <div class="mb-3">
      <div class="mb-1 text-sm font-medium">目录布局</div>
      <div class="font-mono text-xs text-gray-500">
        &lt;该路径&gt;/&lt;数据库类型&gt;/&lt;任务ID_任务名&gt;/
      </div>
    </div>
    <Checkbox v-model:checked="form.migrate" class="mb-2">
      同时迁移旧目录中的历史备份（同名文件跳过）
    </Checkbox>
    <Alert
      message="请填写持久化目录：容器部署必须使用已挂载卷内的路径（如 /data/backups），否则重建容器会丢失备份；修改后新的备份立即写入新目录。"
      show-icon
      type="warning"
    />
    <div v-if="saveMsg" class="mt-2 text-sm text-red-600">{{ saveMsg }}</div>
  </Modal>
</template>
