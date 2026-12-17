<script lang="ts" setup>
/**
 * 文件备份归档浏览（备份记录页）：列出归档成员、预览、下载、校验 SHA256。
 */
import { ref, watch } from 'vue';

import { Alert, Button, Input, Modal, Select, Spin, message } from 'ant-design-vue';

import { downloadByUrl, getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

type Row = Record<string, any>;

const props = defineProps<{
  open: boolean;
  recordId: null | number | string;
}>();

const emit = defineEmits<{
  'update:open': [value: boolean];
}>();

const files = ref<Row[]>([]);
const prefix = ref('');
const selectedPath = ref<string>('');
const previewText = ref('选择左侧文件以预览内容（二进制以 Base64 显示）');
const verifyText = ref('');
const shaText = ref('');
const loading = ref(false);
const previewLoading = ref(false);
const verifyLoading = ref(false);
const errorText = ref('');

async function loadFiles() {
  if (!props.recordId) return;
  loading.value = true;
  errorText.value = '';
  try {
    const res: any = await recoveryApi.getRecordArchiveFiles(
      props.recordId,
      prefix.value.trim(),
    );
    files.value = Array.isArray(res?.files) ? res.files : [];
    selectedPath.value = '';
    previewText.value = '选择左侧文件以预览内容（二进制以 Base64 显示）';
    verifyText.value = '';
    shaText.value = '';
  } catch (error: any) {
    errorText.value = getErrorMessage(error, '加载归档失败');
    files.value = [];
  } finally {
    loading.value = false;
  }
}

async function loadPreview() {
  if (!props.recordId || !selectedPath.value) return;
  previewLoading.value = true;
  try {
    const res: any = await recoveryApi.getRecordArchiveFile(
      props.recordId,
      selectedPath.value,
    );
    if (res?.truncated) {
      const b64 = String(res?.content_b64 || '');
      previewText.value = `[仅预览前 ${b64.length} 字节 base64，文件较大]\n${b64.slice(0, 2000)}`;
    } else if (res?.encoding === 'base64') {
      previewText.value = String(res?.content_b64 || '');
    } else {
      previewText.value = String(res?.content || '');
    }
    shaText.value = `SHA256: ${res?.sha256 || '(截断未计算)'}`;
    verifyText.value = '';
  } catch (error: any) {
    previewText.value = `读取失败: ${getErrorMessage(error, '未知错误')}`;
  } finally {
    previewLoading.value = false;
  }
}

async function verifyFile() {
  if (!props.recordId || !selectedPath.value) {
    message.warning('请先选择文件');
    return;
  }
  verifyLoading.value = true;
  verifyText.value = '校验中…';
  try {
    const d: any = await recoveryApi.verifyRecordArchiveFile(
      props.recordId,
      selectedPath.value,
    );
    verifyText.value =
      `SHA256: ${d?.sha256 || ''} · 大小 ${d?.size ?? '-'} B` +
      (d?.match === true
        ? ' · 与期望值一致'
        : d?.match === false
          ? ' · 与期望值不一致'
          : '');
  } catch (error: any) {
    verifyText.value = `校验失败: ${getErrorMessage(error, '未知错误')}`;
  } finally {
    verifyLoading.value = false;
  }
}

function downloadFile() {
  if (!props.recordId || !selectedPath.value) {
    message.warning('请先选择文件');
    return;
  }
  downloadByUrl(
    recoveryApi.archiveDownloadUrl(props.recordId, selectedPath.value),
  );
}

function init() {
  prefix.value = '';
  selectedPath.value = '';
  files.value = [];
  previewText.value = '选择左侧文件以预览内容（二进制以 Base64 显示）';
  verifyText.value = '';
  shaText.value = '';
  errorText.value = '';
  void loadFiles();
}

watch(
  () => props.open,
  (open) => {
    if (open) init();
  },
);

watch(selectedPath, (value) => {
  if (value) void loadPreview();
});

function close() {
  emit('update:open', false);
}
</script>

<template>
  <Modal
    :open="open"
    :title="`备份归档文件浏览（记录 ${recordId ?? ''}）`"
    :width="900"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <div class="space-y-3">
      <div class="flex flex-wrap items-center gap-2">
        <Input
          v-model:value="prefix"
          class="max-w-80"
          placeholder="按目录筛选，如 docs/"
          @press-enter="loadFiles()"
        />
        <Button :loading="loading" @click="loadFiles">筛选</Button>
        <span class="text-xs text-muted-foreground">共 {{ files.length }} 个文件</span>
      </div>

      <Alert v-if="errorText" :message="errorText" show-icon type="error" />

      <Spin :spinning="loading || previewLoading">
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div>
            <Select
              v-model:value="selectedPath"
              allow-clear
              class="w-full"
              :options="
                files.map((f: any) => ({
                  label: `${f.name} (${f.size} B)`,
                  value: f.name,
                }))
              "
              placeholder="选择归档内文件"
            />
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <Button :disabled="!selectedPath" @click="downloadFile">下载</Button>
            <Button
              :disabled="!selectedPath"
              :loading="verifyLoading"
              @click="verifyFile"
            >
              校验 SHA256
            </Button>
          </div>
        </div>

        <pre
          class="mt-3 max-h-96 overflow-auto rounded bg-muted/40 p-2 text-xs whitespace-pre-wrap"
        >{{ previewText }}</pre>
        <div class="mt-2 text-xs text-muted-foreground">{{ shaText }}</div>
        <div class="mt-1 text-xs">{{ verifyText }}</div>
      </Spin>
    </div>

    <template #footer>
      <Button @click="close">关闭</Button>
    </template>
  </Modal>
</template>
