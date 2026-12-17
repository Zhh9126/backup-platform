<script lang="ts" setup>
/**
 * 终端防护（旧 /win-protect）：Windows 客户端 Defender 受控文件夹访问 / NTFS 拒绝删除。
 * 零安装：经 SSH 或 Agent 通道下发 Windows 自带策略；不替代备份侧不可变锁定。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  message,
  Select,
  SelectOption,
  Tag,
  Textarea,
} from 'ant-design-vue';

import { winProtectApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import { getErrorMessage } from '#/utils/aidbm';

import { confirmAction, splitByLines } from '../shared/utils';

defineOptions({ name: 'AidbmWinProtectPage' });

const hosts = ref<any[]>([]);
const rules = ref<any[]>([]);
const loading = ref(false);
const busy = ref('');
const resultTitle = ref('');
const resultText = ref('');
const resultVisible = ref(false);

const form = reactive({
  allowedApps: '',
  hostRef: '',
  mode: 'cfa',
  paths: '',
  applyNow: false,
});

const MODE_NAMES: Record<string, string> = {
  acl_deny_delete: 'NTFS 拒绝删除',
  both: '双重防护',
  cfa: '受控文件夹访问',
};

const sshHosts = computed(() => hosts.value.filter((h) => h.kind !== 'agent'));
const agentHosts = computed(() => hosts.value.filter((h) => h.kind === 'agent'));

function hostOptionLabel(h: any): string {
  const online = String(h.status || '').startsWith('online');
  const osTxt = h.os_type ? '' : ' · OS 未探测';
  return `${h.name || h.hostname}（${h.hostname}:${h.port || ''}${online ? ' · 在线' : ''}${osTxt}）`;
}

function buildBody() {
  return {
    allowed_apps: splitByLines(form.allowedApps),
    host_ref: String(form.hostRef || '').trim(),
    mode: form.mode || 'cfa',
    paths: splitByLines(form.paths),
  };
}

function validate(): null | ReturnType<typeof buildBody> {
  const body = buildBody();
  if (!body.host_ref) {
    message.warning('请先选择一台 Windows 主机（SSH 或 Agent 通道）');
    return null;
  }
  if (!body.paths.length) {
    message.warning('请至少填写一个受保护目录（每行一个）');
    return null;
  }
  return body;
}

function showResult(data: any, title: string) {
  resultTitle.value = title;
  resultText.value = JSON.stringify(data, null, 2);
  resultVisible.value = true;
}

async function loadHosts() {
  try {
    const res: any = await winProtectApi.hosts();
    hosts.value = Array.isArray(res?.items) ? res.items : [];
    if (!form.hostRef && hosts.value.length) {
      form.hostRef = hosts.value[0]?.ref ?? '';
    }
  } catch (error) {
    message.error(`加载主机失败：${getErrorMessage(error)}`);
  }
}

async function loadRules() {
  try {
    const res: any = await winProtectApi.rules();
    rules.value = Array.isArray(res?.items) ? res.items : [];
  } catch (error) {
    message.error(`加载规则失败：${getErrorMessage(error)}`);
  }
}

async function refresh() {
  loading.value = true;
  try {
    await Promise.all([loadHosts(), loadRules()]);
  } finally {
    loading.value = false;
  }
}

async function onApply() {
  const body = validate();
  if (!body) return;
  busy.value = 'apply';
  try {
    const res: any = await winProtectApi.apply(body);
    message.success('防护已下发（请在下方点「核查状态」确认主机侧生效）');
    showResult(res?.data ?? res, '下发结果');
    await loadRules();
  } catch (error) {
    message.error(`下发失败：${getErrorMessage(error)}`);
  } finally {
    busy.value = '';
  }
}

async function onRemove() {
  const body = validate();
  if (!body) return;
  const ok = await confirmAction({
    content: '确认解除这些目录的防护？解除后不再受防删除 / 防勒索保护。',
    danger: true,
    title: '解除防护',
  });
  if (!ok) return;
  busy.value = 'remove';
  try {
    await winProtectApi.remove({
      host_ref: body.host_ref,
      mode: body.mode,
      paths: body.paths,
    });
    message.warning('防护已解除');
    showResult({ ok: true }, '解除结果');
    await loadRules();
  } catch (error) {
    message.error(`解除失败：${getErrorMessage(error)}`);
  } finally {
    busy.value = '';
  }
}

async function onCheck() {
  const body = validate();
  if (!body) return;
  busy.value = 'check';
  try {
    const res: any = await winProtectApi.check({
      host_ref: body.host_ref,
      paths: body.paths,
    });
    showResult(res?.data ?? res, '主机侧真实状态');
  } catch (error) {
    message.error(`核查失败：${getErrorMessage(error)}`);
  } finally {
    busy.value = '';
  }
}

async function onSaveRule() {
  const body = validate();
  if (!body) return;
  busy.value = 'save-rule';
  try {
    await winProtectApi.saveRule({ ...body, apply_now: form.applyNow });
    message.success(form.applyNow ? '规则已保存并下发' : '规则已保存（未下发）');
    await loadRules();
  } catch (error) {
    message.error(`保存失败：${getErrorMessage(error)}`);
  } finally {
    busy.value = '';
  }
}

async function onDeleteRule(row: any) {
  const ok = await confirmAction({
    content: '主机侧防护不会自动解除。',
    danger: true,
    title: `删除规则 ${row.id}？`,
  });
  if (!ok) return;
  busy.value = `del-${row.id}`;
  try {
    await winProtectApi.deleteRule(row.id);
    await loadRules();
  } catch (error) {
    message.error(`删除失败：${getErrorMessage(error)}`);
  } finally {
    busy.value = '';
  }
}

function hostLabel(row: any): { kind: string; name: string } {
  const kind = row.host_kind === 'agent' ? 'Agent' : 'SSH';
  const ref = `${row.host_kind === 'agent' ? 'a:' : 's:'}${row.host_id}`;
  const found = hosts.value.find((h) => h.ref === ref);
  return {
    kind,
    name: found ? found.name || found.hostname : `主机 ${row.host_id || '-'}`,
  };
}

onMounted(() => {
  void refresh();
});
</script>

<template>
  <PageContainer
    subtitle="零安装：经 SSH 或 Agent 通道下发 Windows 自带策略（Defender 受控文件夹访问 / NTFS 拒绝删除），不替代备份侧不可变锁定"
    title="终端防护"
  >
    <template #extra>
      <div class="flex gap-2">
        <Button :loading="loading" @click="refresh">刷新</Button>
      </div>
    </template>

    <div class="mb-3 text-sm text-gray-500">
      通过已纳管的 Windows 主机下发 <b>Defender 受控文件夹访问</b>（防勒索加密）与
      <b>NTFS 拒绝删除</b> 策略，被管机<b>不安装任何组件</b>。支持两条通道：
      <b>SSH 通道</b>（Windows OpenSSH）与 <b>Agent 通道</b>（仅装 Agent、不开 SSH 也可下发）。
      需管理员权限的账号；下发后请点「核查状态」确认主机侧真实生效。此为源头加固，不替代备份侧不可变锁定。
    </div>

    <div class="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-4">
      <div>
        <div class="mb-1 text-sm font-medium">Windows 主机（SSH / Agent）</div>
        <Select v-model:value="form.hostRef" class="w-full" placeholder="请选择主机">
          <SelectOption v-if="!hosts.length" value="">（尚未纳管 Windows 主机）</SelectOption>
          <SelectOption v-for="h in sshHosts" :key="h.ref" :value="h.ref">
            [SSH] {{ hostOptionLabel(h) }}
          </SelectOption>
          <SelectOption v-for="h in agentHosts" :key="h.ref" :value="h.ref">
            [Agent] {{ hostOptionLabel(h) }}
          </SelectOption>
        </Select>
      </div>
      <div>
        <div class="mb-1 text-sm font-medium">防护模式</div>
        <Select v-model:value="form.mode" class="w-full">
          <SelectOption value="cfa">受控文件夹访问（推荐，防加密）</SelectOption>
          <SelectOption value="acl_deny_delete">NTFS 拒绝删除（归档目录）</SelectOption>
          <SelectOption value="both">双重防护</SelectOption>
        </Select>
      </div>
      <div>
        <div class="mb-1 text-sm font-medium">受保护目录（每行一个）</div>
        <Textarea
          v-model:value="form.paths"
          :rows="3"
          placeholder="D:\data&#10;E:\备份"
        />
      </div>
      <div>
        <div class="mb-1 text-sm font-medium">授权业务程序（可选，每行一个）</div>
        <Textarea
          v-model:value="form.allowedApps"
          :rows="3"
          placeholder="C:\Program Files\app\app.exe"
        />
      </div>
    </div>

    <div class="mt-3 flex flex-wrap items-center gap-2">
      <Button :loading="busy === 'apply'" type="primary" @click="onApply">下发防护</Button>
      <Button :loading="busy === 'check'" @click="onCheck">核查状态</Button>
      <Button :loading="busy === 'remove'" @click="onRemove">解除防护</Button>
      <Button :loading="busy === 'save-rule'" @click="onSaveRule">保存为规则</Button>
      <Checkbox v-model:checked="form.applyNow" class="ml-2">保存时立即下发</Checkbox>
    </div>

    <div v-if="resultVisible" class="mt-3">
      <div class="mb-1 text-sm font-medium">{{ resultTitle }}</div>
      <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
        <pre class="max-h-64 overflow-auto text-xs whitespace-pre-wrap">{{ resultText }}</pre>
      </div>
    </div>

    <div class="mt-4 overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="border-b border-gray-200 text-left text-gray-500 dark:border-gray-700">
            <th class="py-2 pr-3 font-medium">主机 ID</th>
            <th class="py-2 pr-3 font-medium">目录</th>
            <th class="py-2 pr-3 font-medium">模式</th>
            <th class="py-2 pr-3 font-medium">状态</th>
            <th class="py-2 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="!rules.length">
            <td class="py-4 text-center text-gray-400" colspan="5">暂无防护规则</td>
          </tr>
          <tr
            v-for="row in rules"
            :key="row.id"
            class="border-b border-gray-100 dark:border-gray-800"
          >
            <td class="py-2 pr-3">
              <Tag class="mr-1">{{ hostLabel(row).kind }}</Tag>
              {{ hostLabel(row).name }}
            </td>
            <td class="py-2 pr-3"><code>{{ row.path }}</code></td>
            <td class="py-2 pr-3">{{ MODE_NAMES[row.mode] || row.mode }}</td>
            <td class="py-2 pr-3">
              <Tag>{{ row.status || 'unknown' }}</Tag>
            </td>
            <td class="py-2 text-right">
              <Button
                :loading="busy === `del-${row.id}`"
                danger
                size="small"
                @click="onDeleteRule(row)"
              >
                删除
              </Button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </PageContainer>
</template>
