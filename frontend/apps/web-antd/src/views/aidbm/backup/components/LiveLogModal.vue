<script lang="ts" setup>
/**
 * 备份实时日志弹窗（旧 liveLog）：2.5 秒轮询 /api/tasks/{id}/live-log，
 * 任务终态后停止轮询并通知父组件刷新列表。通过 ref.open(taskId) 打开。
 */
import { onUnmounted, ref } from 'vue';

import { Button, Modal, Progress, Tag } from 'ant-design-vue';

import { tasksApi } from '#/api/aidbm/backup';
import { getErrorMessage, statusColor, statusLabel } from '#/utils/aidbm';

defineOptions({ name: 'BackupLiveLogModal' });

const emit = defineEmits<{ finished: [] }>();

const open = ref(false);
const logText = ref('');
const status = ref('running');
const progress = ref(0);
const stage = ref('');
const errorText = ref('');

let timer: null | ReturnType<typeof setInterval> = null;
let currentId: null | number | string = null;
let finishedNotified = false;

function stop() {
  if (timer) {
    clearInterval(timer);
    timer = null;
  }
}

async function pull() {
  if (currentId === null) return;
  try {
    const r: any = await tasksApi.liveLog(currentId, { silent: true });
    status.value = r.status || 'running';
    logText.value = r.log_tail || '（暂无日志输出）';
    progress.value = Number(r.progress || 0);
    stage.value = r.stage || '';
    errorText.value = '';
    if (status.value !== 'running' && !finishedNotified) {
      finishedNotified = true;
      stop();
      emit('finished');
    }
  } catch (error) {
    if (!errorText.value) errorText.value = getErrorMessage(error);
  }
}

async function openLog(taskId: number | string) {
  currentId = taskId;
  finishedNotified = false;
  open.value = true;
  logText.value = '加载中…';
  errorText.value = '';
  status.value = 'running';
  progress.value = 0;
  stage.value = '';
  stop();
  await pull();
  if (status.value === 'running') {
    timer = setInterval(pull, 2500);
  }
}

function close() {
  open.value = false;
  stop();
}

onUnmounted(stop);
defineExpose({ open: openLog });
</script>

<template>
  <Modal
    v-model:open="open"
    :footer="null"
    :width="960"
    title="备份实时日志"
    @cancel="close"
  >
    <div class="mb-2 flex flex-wrap items-center gap-2">
      <Tag :color="statusColor(status)">{{ statusLabel(status) }}</Tag>
      <span v-if="stage" class="text-xs text-gray-500">{{ stage }}</span>
    </div>
    <div v-if="status === 'running' && progress > 0" class="mb-2">
      <Progress :percent="progress" :show-info="true" :stroke-color="'#0D9488'" />
    </div>
    <div v-if="errorText" class="mb-2 text-sm text-red-500">{{ errorText }}</div>
    <pre
      class="mb-2 max-h-[60vh] overflow-auto rounded p-3 text-xs leading-5"
      style="background: #0b1220; color: #d1e3ff"
    >{{ logText }}</pre>
    <div class="flex items-center justify-between">
      <span class="text-xs text-gray-500">每 2.5 秒自动刷新；任务结束后停止刷新。</span>
      <Button @click="close">关闭</Button>
    </div>
  </Modal>
</template>
