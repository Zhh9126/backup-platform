<script lang="ts" setup>
/**
 * 文件实时同步（旧 /file-sync）：源端零安装指纹轮询 / Agent 事件流，
 * 仅拉取变更文件、版本化保留。
 */
import { onMounted, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  Input,
  InputNumber,
  message,
  Modal,
  Select,
  SelectOption,
  Tag,
  Textarea,
} from 'ant-design-vue';

import { fileSyncApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import {
  formatBytes,
  formatDateTime,
  getErrorMessage,
  isApiError,
  getApiErrorText,
} from '#/utils/aidbm';

import { confirmAction, splitByComma, splitByLines } from '../shared/utils';

defineOptions({ name: 'AidbmFileSyncPage' });

const loading = ref(false);
const tasks = ref<any[]>([]);
const hosts = ref<any[]>([]);

const modalOpen = ref(false);
const editingId = ref<null | number>(null);
const saving = ref(false);
const form = reactive({
  enabled: true,
  excludes: '*.tmp,*.log',
  hostId: '',
  intervalSec: 60,
  keepVersions: 10,
  mode: 'poll',
  name: '',
  paths: '',
});

const versionsOpen = ref(false);
const versions = ref<any[]>([]);
const versionsTaskId = ref<null | number>(null);

const runningId = ref<null | number>(null);

function hostName(id: any): string {
  if (!id) return '本机(SSH)';
  const found = hosts.value.find((h) => Number(h.id) === Number(id));
  return found ? found.name : '主机已删除';
}

function statusTag(status: string): { color: string; label: string } {
  switch (status) {
    case 'failed': {
      return { color: 'error', label: '失败' };
    }
    case 'no_change': {
      return { color: 'default', label: '无变更' };
    }
    case 'running': {
      return { color: 'processing', label: '运行中' };
    }
    case 'synced': {
      return { color: 'success', label: '已同步' };
    }
    default: {
      return { color: 'default', label: '未运行' };
    }
  }
}

async function loadHosts() {
  try {
    const res: any = await fileSyncApi.hosts();
    hosts.value = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
  } catch {
    hosts.value = [];
  }
}

async function load() {
  loading.value = true;
  try {
    const res: any = await fileSyncApi.list();
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '加载失败'));
      tasks.value = [];
    } else {
      tasks.value = Array.isArray(res?.tasks) ? res.tasks : [];
    }
  } finally {
    loading.value = false;
  }
}

function resetForm() {
  form.name = '';
  form.hostId = '';
  form.paths = '';
  form.mode = 'poll';
  form.intervalSec = 60;
  form.keepVersions = 10;
  form.excludes = '*.tmp,*.log';
  form.enabled = true;
}

async function openModal(id?: number) {
  let task: any = null;
  if (id) {
    try {
      const res: any = await fileSyncApi.list();
      task = (res?.tasks || []).find((t: any) => Number(t.id) === Number(id));
    } catch (error) {
      message.error(`读取失败: ${getErrorMessage(error)}`);
      return;
    }
    if (!task) {
      message.error('任务不存在');
      return;
    }
  }
  resetForm();
  editingId.value = id ?? null;
  if (task) {
    form.name = task.name || '';
    form.hostId = task.ssh_host_id ? String(task.ssh_host_id) : '';
    form.paths = (task.src_paths || []).join('\n');
    form.mode = task.mode === 'event' ? 'event' : 'poll';
    form.intervalSec = Number(task.interval_sec) || 60;
    form.keepVersions = Number(task.keep_versions) || 10;
    form.excludes = (task.excludes || []).join(',');
    form.enabled = Boolean(task.enabled);
  }
  modalOpen.value = true;
}

async function save() {
  if (!form.name.trim()) {
    message.warning('请填写任务名称');
    return;
  }
  const srcPaths = splitByLines(form.paths);
  if (!srcPaths.length) {
    message.warning('请填写至少一个源路径');
    return;
  }
  const body = {
    enabled: form.enabled,
    excludes: splitByComma(form.excludes),
    interval_sec: Number(form.intervalSec) || 60,
    keep_versions: Number(form.keepVersions) || 10,
    mode: form.mode,
    name: form.name.trim(),
    src_paths: srcPaths,
    ssh_host_id: form.hostId ? Number(form.hostId) : null,
  };
  saving.value = true;
  try {
    const saved: any = editingId.value
      ? await fileSyncApi.update(editingId.value, body)
      : await fileSyncApi.create(body);
    if (isApiError(saved)) {
      message.error(getApiErrorText(saved, '保存失败'));
      return;
    }
    message.success('已保存');
    modalOpen.value = false;
    await load();
    if (body.mode === 'event') {
      const nid = editingId.value ?? saved?.id;
      if (nid) {
        try {
          const cap: any = await fileSyncApi.eventCapability(nid);
          if (cap?.supported) {
            message.success('事件模式已就绪（Agent 支持 inotify）');
          } else {
            message.warning(`事件模式暂不可用，将回退指纹轮询：${cap?.reason || ''}`);
          }
        } catch {
          /* 能力探测失败不影响已保存的配置 */
        }
      }
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    saving.value = false;
  }
}

async function runTask(row: any) {
  runningId.value = row.id;
  try {
    const res: any = await fileSyncApi.run(row.id);
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '同步失败'));
    } else if (res?.ok) {
      const r = res?.result || {};
      if (r.status === 'no_change') {
        message.success(`同步完成：无变更（共 ${r.total_files ?? 0} 文件）`);
      } else {
        message.success(
          `同步完成：拉取 ${r.new ?? 0} 文件 / ${formatBytes(r.bytes || 0)}${r.failed ? `，失败 ${r.failed}` : ''}`,
        );
      }
    } else {
      message.error('同步失败');
    }
    await load();
  } catch {
    /* 请求层已提示 */
  } finally {
    runningId.value = null;
  }
}

async function toggleTask(row: any) {
  try {
    const enabled = !row.enabled;
    await fileSyncApi.update(row.id, { enabled });
    message.success(enabled ? '已启用' : '已停用');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function showVersions(row: any) {
  versionsTaskId.value = row.id;
  try {
    const res: any = await fileSyncApi.versions(row.id);
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '读取失败'));
      return;
    }
    versions.value = Array.isArray(res?.versions) ? res.versions : [];
    versionsOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

async function removeTask(row: any) {
  const ok = await confirmAction({
    content: '仅删除任务配置；已同步的版本目录保留在磁盘。',
    danger: true,
    title: '删除同步任务？',
  });
  if (!ok) return;
  try {
    await fileSyncApi.remove(row.id);
    message.success('已删除');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

onMounted(async () => {
  await loadHosts();
  await load();
});
</script>

<template>
  <PageContainer
    subtitle="源端零安装：平台周期指纹扫描（或 Agent 事件流），仅拉取变更文件，版本化保留，可回滚到任一版本"
    title="文件实时同步"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button type="primary" @click="openModal()">新建同步任务</Button>
        <Button :loading="loading" @click="load">刷新</Button>
      </div>
    </template>

    <div class="mb-3 text-sm text-gray-500">
      文件实时同步（指纹轮询 · 零 Agent）—— 轮询间隔内的多次改写只保留最后状态；需要逐次捕获可选择 Agent 事件流。
    </div>

    <div class="overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="border-b border-gray-200 text-left text-gray-500 dark:border-gray-700">
            <th class="py-2 pr-3 font-medium">#</th>
            <th class="py-2 pr-3 font-medium">名称</th>
            <th class="py-2 pr-3 font-medium">源主机</th>
            <th class="py-2 pr-3 font-medium">源路径</th>
            <th class="py-2 pr-3 font-medium">间隔</th>
            <th class="py-2 pr-3 font-medium">版本保留</th>
            <th class="py-2 pr-3 font-medium">状态</th>
            <th class="py-2 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading">
            <td class="py-6 text-center text-gray-400" colspan="8">加载中…</td>
          </tr>
          <tr v-else-if="!tasks.length">
            <td class="py-6 text-center text-gray-400" colspan="8">
              暂无同步任务——源端零安装，平台周期指纹扫描仅拉取变更文件。
            </td>
          </tr>
          <tr
            v-for="(t, i) in tasks"
            :key="t.id"
            class="border-b border-gray-100 dark:border-gray-800"
          >
            <td class="py-2 pr-3">{{ i + 1 }}</td>
            <td class="py-2 pr-3">
              <b>{{ t.name }}</b>
              <Tag v-if="!t.enabled" class="ml-1">停用</Tag>
            </td>
            <td class="py-2 pr-3 text-xs">{{ hostName(t.ssh_host_id) }}</td>
            <td class="max-w-56 truncate py-2 pr-3 text-xs" :title="(t.src_paths || []).join('\n')">
              {{ (t.src_paths || []).join(', ') }}
            </td>
            <td class="py-2 pr-3 text-xs">
              <Tag :color="t.mode === 'event' ? 'processing' : 'default'">
                {{ t.mode === 'event' ? '事件流' : '轮询' }}
              </Tag>
              <div>{{ t.interval_sec }}s</div>
            </td>
            <td class="py-2 pr-3 text-xs">{{ t.keep_versions }} 版</td>
            <td class="py-2 pr-3 text-xs">
              <Tag :color="statusTag(t.last_status || 'never').color">
                {{ statusTag(t.last_status || 'never').label }}
              </Tag>
              <div class="text-gray-500">
                {{ t.last_run_at ? formatDateTime(t.last_run_at) : '' }}
              </div>
            </td>
            <td class="whitespace-nowrap py-2 text-right">
              <Button
                :loading="runningId === t.id"
                class="mr-1"
                size="small"
                @click="runTask(t)"
              >
                同步
              </Button>
              <Button class="mr-1" size="small" @click="showVersions(t)">版本</Button>
              <Button class="mr-1" size="small" @click="toggleTask(t)">
                {{ t.enabled ? '停用' : '启用' }}
              </Button>
              <Button class="mr-1" size="small" @click="openModal(t.id)">编辑</Button>
              <Button danger size="small" @click="removeTask(t)">删除</Button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <Modal
      v-model:open="modalOpen"
      :confirm-loading="saving"
      :title="editingId ? '编辑文件实时同步' : '新建文件实时同步'"
      cancel-text="取消"
      ok-text="保存"
      width="720px"
      @ok="save"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">任务名称 *</div>
          <Input v-model:value="form.name" placeholder="如 业务附件目录容灾同步" />
        </div>
        <div>
          <div class="mb-1 text-sm">源主机（纳管；不选=本机 SSH）</div>
          <Select v-model:value="form.hostId" class="w-full">
            <SelectOption value="">本机（SSH 127.0.0.1 密钥）</SelectOption>
            <SelectOption v-for="h in hosts" :key="h.id" :value="String(h.id)">
              {{ h.name }}（{{ h.host_key || '' }}）
            </SelectOption>
          </Select>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">源路径（绝对路径，每行一个）*</div>
          <Textarea
            v-model:value="form.paths"
            :rows="3"
            placeholder="/data/app/attachments&#10;/etc/myapp"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">捕获方式</div>
          <Select v-model:value="form.mode" class="w-full">
            <SelectOption value="poll">指纹轮询（无需 Agent）</SelectOption>
            <SelectOption value="event">Agent 事件流（真 CDC）</SelectOption>
          </Select>
          <div class="mt-1 text-xs text-gray-500">
            {{
              form.mode === 'event'
                ? '事件流：间隔内每次变更都捕获（需目标机 Agent 1.5+）。'
                : '轮询：间隔内的多次改写只留最后状态。'
            }}
          </div>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div>
            <div class="mb-1 text-sm">同步间隔（秒）</div>
            <InputNumber v-model:value="form.intervalSec" :min="30" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">版本保留</div>
            <InputNumber v-model:value="form.keepVersions" :min="1" class="w-full" />
          </div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">排除（glob，逗号分隔，可空）</div>
          <Input v-model:value="form.excludes" />
        </div>
        <div class="md:col-span-2">
          <Checkbox v-model:checked="form.enabled">
            启用（调度器按间隔自动同步）
          </Checkbox>
        </div>
      </div>
      <div class="mt-3 text-xs text-gray-500">
        {{
          form.mode === 'event'
            ? '事件模式由目标机 Agent 用 inotify 记录每一次文件事件，平台按事件增量拉取（真 CDC 语义）；首次订阅或 Agent 重启时会自动做一次全量基线兜底；Agent 不可用时如实回退轮询并在任务状态里说明原因。'
            : '首轮为全量基线，之后每轮只拉取新增/变更文件（sha256+size+mtime 指纹比对），删除文件记入版本 .deleted.txt。'
        }}
      </div>
    </Modal>

    <Modal
      v-model:open="versionsOpen"
      :footer="null"
      :title="`同步版本（任务 ${versionsTaskId ?? ''}）`"
      width="560px"
    >
      <table v-if="versions.length" class="w-full text-sm">
        <thead>
          <tr class="text-left text-gray-500">
            <th class="py-1 pr-2">版本</th>
            <th class="py-1 pr-2">文件数</th>
            <th class="py-1 pr-2">大小</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="v in versions" :key="v.version" class="border-t border-gray-100 dark:border-gray-800">
            <td class="py-1 pr-2"><code>{{ v.version }}</code></td>
            <td class="py-1 pr-2">{{ v.files }}</td>
            <td class="py-1 pr-2">{{ formatBytes(v.size_bytes || 0) }}</td>
          </tr>
        </tbody>
      </table>
      <div v-else class="py-4 text-center text-sm text-gray-500">暂无版本（尚未执行同步）</div>
    </Modal>
  </PageContainer>
</template>
