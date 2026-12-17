<script lang="ts" setup>
/**
 * /dr-link 第二 Tab：异地容灾 · 出站拉取（/api/remote-pull/*）。
 * 旧逻辑来自 static/js/remote_pull.js + templates/_remote_pull_panel.html。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import { useAccessStore } from '@vben/stores';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import {
  asList,
  formatBytes,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { tablePagination } from '../_shared';

defineOptions({ name: 'AidbmDrRemotePullPanel' });

const accessStore = useAccessStore();
const canManage = computed(
  () => ((accessStore.accessCodes || []) as string[]).includes('backup.task.manage'),
);

const sources = ref<any[]>([]);
const logs = ref<any[]>([]);
const scenarios = ref<any>(null);
const scenariosError = ref('');
const scenarioOpen = ref(false);
const loading = ref(false);
const opSourceId = ref<number | undefined>(undefined);
const recordId = ref<number | undefined>(undefined);
const result = ref<any>(null);
const opLoading = ref(false);
const probeOpen = ref(false);
const probeOut = ref<any>(null);

const sourceColumns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '名称', key: 'name', width: 200 },
  { title: '端点 / 桶', key: 'endpoint', width: 260 },
  { title: '周期', key: 'interval', width: 110 },
  { title: '状态', key: 'status', width: 160 },
  { title: '操作', key: 'actions', width: 300 },
];
const logColumns = [
  { title: '#', key: 'idx', width: 52 },
  { title: '来源', dataIndex: 'source_id', key: 'source_id', width: 70 },
  { title: '对象键', key: 'object_key' },
  { title: '状态', key: 'status', width: 90 },
  { title: '说明', key: 'message', width: 200 },
  { title: '记录', key: 'record_id', width: 80 },
  { title: '时间', key: 'created_at', width: 150 },
];
const sourcePagination = computed(() => ({
  ...tablePagination(10),
  total: sources.value.length,
}));
const logPagination = computed(() => ({
  ...tablePagination(10),
  total: logs.value.length,
}));

const kpi = computed(() => {
  const success = logs.value.filter((l) => l.status === 'success').length;
  const failed = logs.value.filter((l) => l.status === 'failed').length;
  return {
    failed,
    last: logs.value.length > 0 ? formatDateTime(logs.value[0]?.created_at) : '-',
    pulled: success,
    sources: sources.value.length,
  };
});
const opSourceOptions = computed(() =>
  sources.value.length > 0
    ? sources.value.map((s) => ({ label: s.name, value: s.id }))
    : [{ label: '（请先配置来源）', value: undefined }],
);

function srcStatus(s: any): [string, string] {
  if (s.last_status === 'online') return ['success', '正常'];
  if (s.last_status === 'error') return ['error', '异常'];
  return ['default', '未探测'];
}

async function loadSources() {
  try {
    sources.value = asList(await drApi.listRemotePullSources());
    if (
      !opSourceId.value ||
      !sources.value.some((s) => Number(s.id) === Number(opSourceId.value))
    ) {
      opSourceId.value = sources.value[0]?.id;
    }
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
async function loadLogs() {
  try {
    logs.value = asList(await drApi.listRemotePullLogs(200));
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
async function loadScenarios() {
  try {
    scenarios.value = await drApi.getRemotePullScenarios();
    scenariosError.value = '';
  } catch (e) {
    scenariosError.value = getErrorMessage(e);
  }
}
async function refreshAll() {
  loading.value = true;
  try {
    await Promise.all([loadSources(), loadLogs()]);
  } finally {
    loading.value = false;
  }
}

// ---------------- 来源表单 ----------------
const formOpen = ref(false);
const formSaving = ref(false);
const formTesting = ref(false);
const form = reactive<any>({
  access_key: '',
  bucket: '',
  delete_after_pull: false,
  enabled: true,
  endpoint: '',
  id: undefined as number | undefined,
  interval_minutes: 30,
  name: '',
  port: null as number | null,
  prefix: '',
  provider: 'minio',
  region: 'us-east-1',
  remark: '',
  secret_key: '',
  secure: false,
  verify_ssl: false,
});

const PROVIDERS = [
  { label: 'MinIO / S3 兼容', value: 'minio' },
  { label: 'AWS S3', value: 's3' },
  { label: '阿里云 OSS', value: 'oss' },
  { label: '腾讯云 COS', value: 'cos' },
];

function bool(v: any) {
  return v === 1 || v === true || v === '1';
}
function openSourceModal(s?: any) {
  Object.assign(form, {
    access_key: s ? s.access_key || '' : '',
    bucket: s ? s.bucket || '' : '',
    delete_after_pull: s ? bool(s.delete_after_pull) : false,
    enabled: s ? bool(s.enabled) : true,
    endpoint: s ? s.endpoint || '' : '',
    id: s ? s.id : undefined,
    interval_minutes: s ? s.interval_minutes || 30 : 30,
    name: s ? s.name || '' : '',
    port: s ? s.port || null : null,
    prefix: s ? s.prefix || '' : '',
    provider: s ? s.provider || 'minio' : 'minio',
    region: s ? s.region || 'us-east-1' : 'us-east-1',
    remark: s ? s.remark || '' : '',
    secret_key: '',
    secure: s ? bool(s.secure) : false,
    verify_ssl: s ? bool(s.verify_ssl) : false,
  });
  formOpen.value = true;
}
function formPayload() {
  return {
    access_key: form.access_key.trim(),
    bucket: form.bucket.trim(),
    delete_after_pull: !!form.delete_after_pull,
    enabled: !!form.enabled,
    endpoint: form.endpoint.trim(),
    interval_minutes: Number(form.interval_minutes) || 30,
    name: form.name.trim(),
    port: Number(form.port) || null,
    prefix: form.prefix.trim(),
    provider: form.provider,
    region: form.region.trim(),
    remark: form.remark.trim(),
    secret_key: form.secret_key,
    secure: !!form.secure,
    verify_ssl: !!form.verify_ssl,
  };
}
async function saveSource() {
  const p = formPayload();
  if (!p.name || !p.endpoint || !p.bucket)
    return message.error('名称 / 端点 / 桶名必填');
  formSaving.value = true;
  try {
    const res: any = form.id
      ? await drApi.updateRemotePullSource(form.id, p)
      : await drApi.createRemotePullSource(p);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    formOpen.value = false;
    message.success('拉取来源已保存');
    await loadSources();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    formSaving.value = false;
  }
}

// ---------------- 探活 / 预览 / 拉取 / 推送 ----------------
function showProbe(out: any) {
  probeOut.value = out || {};
  probeOpen.value = true;
}
function probeRow(out: any, key: string): string {
  if (key === 'conclusion') return out.ok ? '出站可达' : '失败';
  if (key === 'bucket_exists')
    return out.bucket_exists === undefined ? '-' : out.bucket_exists ? '存在' : '不存在';
  return String(out[key] ?? '-');
}
async function testSource(id?: number, unsaved?: any) {
  try {
    const out = unsaved
      ? await drApi.testRemotePullUnsaved(unsaved)
      : await drApi.testRemotePullSource(id as number);
    showProbe(out);
    if (!unsaved) await loadSources();
  } catch (e: any) {
    const data = e?.response?.data;
    if (data && data.ok === false) showProbe(data);
    else message.error(getErrorMessage(e));
  }
}
async function testFormSource() {
  const p = formPayload();
  if (!p.endpoint) return message.error('请先填写端点');
  formTesting.value = true;
  try {
    if (form.id && !p.secret_key) await testSource(form.id);
    else await testSource(undefined, p);
  } finally {
    formTesting.value = false;
  }
}
function delSource(id: number) {
  Modal.confirm({
    content: '确定删除该拉取来源？已登记的异地副本记录不受影响。',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.deleteRemotePullSource(id);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('已删除');
        await loadSources();
      } catch (e) {
        message.error(getErrorMessage(e));
      }
    },
    title: '删除拉取来源',
  });
}
async function preview(id?: number) {
  const sid = id ?? opSourceId.value;
  if (!sid) return message.error('请先选择来源');
  opLoading.value = true;
  try {
    const out = await drApi.previewRemotePullSource(Number(sid), 50);
    result.value = { kind: 'preview', data: out };
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    opLoading.value = false;
  }
}
async function pull(id?: number) {
  const sid = id ?? opSourceId.value;
  if (!sid) return message.error('请先选择来源');
  opLoading.value = true;
  try {
    const out = await drApi.pullRemotePullSource(Number(sid), 50);
    result.value = { kind: 'pull', data: out };
    message.success('拉取完成');
    await loadLogs();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    opLoading.value = false;
  }
}
async function pushRecord() {
  const sid = opSourceId.value;
  const rid = Number(recordId.value);
  if (!sid || !rid) return message.error('请选择来源并填写备份记录 ID');
  opLoading.value = true;
  try {
    const out = await drApi.pushRemotePullRecord(Number(sid), rid);
    result.value = { kind: 'push', data: out };
    message.success('云侧推送完成');
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    opLoading.value = false;
  }
}

const failedDetails = computed(() => {
  if (result.value?.kind !== 'pull') return [];
  return (result.value.data?.details || []).filter((d: any) => d.status === 'failed');
});

onMounted(async () => {
  await Promise.all([loadSources(), loadLogs(), loadScenarios()]);
});
</script>

<template>
  <div>
    <div class="mb-3 flex flex-wrap items-start justify-between gap-2">
      <div>
        <h4 class="mb-1 text-base font-semibold">异地容灾 · 出站拉取</h4>
        <div class="text-xs text-muted-foreground">
          云侧把备份产物推到对象存储，平台<strong>主动出站拉取</strong>并登记为异地副本。
          不需要公网 IP、不需要 P2P 反向隧道、不需要云侧被反向连入；S3 协议由平台标准库实现，
          <strong>完全离线可用</strong>。包格式与摆渡盘一致，两种介质可互换。
        </div>
      </div>
      <Space>
        <Button :loading="loading" @click="refreshAll">刷新</Button>
        <Button v-if="canManage" type="primary" @click="openSourceModal()">
          新增拉取来源
        </Button>
      </Space>
    </div>

    <div class="mb-3 grid grid-cols-2 gap-3 lg:grid-cols-4">
      <div class="rounded border p-3">
        <div class="text-xs text-muted-foreground">拉取来源</div>
        <div class="text-lg font-semibold">{{ kpi.sources }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-muted-foreground">已登记异地副本</div>
        <div class="text-lg font-semibold">{{ kpi.pulled }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-muted-foreground">失败包</div>
        <div class="text-lg font-semibold">{{ kpi.failed }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-muted-foreground">最近一轮</div>
        <div class="text-base font-semibold">{{ kpi.last }}</div>
      </div>
    </div>

    <div class="mb-3 rounded border">
      <button
        class="flex w-full items-center justify-between px-3 py-2 text-left"
        type="button"
        @click="scenarioOpen = !scenarioOpen"
      >
        <span class="text-sm font-semibold">链路说明与能力边界</span>
        <span class="text-xs text-muted-foreground">
          点击展开：前提 / 不承诺项 / 离线定位
        </span>
      </button>
      <div v-if="scenarioOpen" class="border-t px-3 py-2 text-sm">
        <div v-if="scenariosError" class="text-red-600">{{ scenariosError }}</div>
        <template v-else-if="scenarios">
          <div class="mb-2 text-xs">
            <strong>链路：</strong><code>{{ scenarios.route }}</code>
          </div>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div>
              <div class="text-xs font-semibold">前提条件</div>
              <ul class="ml-4 list-disc text-xs text-muted-foreground">
                <li v-for="(x, xi) in scenarios.requires || []" :key="xi">{{ x }}</li>
              </ul>
            </div>
            <div>
              <div class="text-xs font-semibold">不承诺</div>
              <ul class="ml-4 list-disc text-xs text-muted-foreground">
                <li v-for="(x, xi) in scenarios.not_promised || []" :key="xi">{{ x }}</li>
              </ul>
            </div>
          </div>
          <Alert class="mt-2" :message="`${scenarios.offline || ''}；本通道不是 P2P 反向隧道。`" type="info" />
        </template>
        <div v-else class="text-xs text-muted-foreground">加载中…</div>
      </div>
    </div>

    <div class="mb-2 text-sm font-semibold">
      对象存储拉取来源
      <span class="ml-2 text-xs font-normal text-muted-foreground">凭据 SM4 加密入库；列表不回显密钥</span>
    </div>
    <Table
      :columns="sourceColumns"
      :data-source="sources"
      :loading="loading"
      :pagination="sourcePagination"
      :scroll="sources.length ? { x: 1100 } : undefined"
      class="mb-4"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-4 text-center text-sm text-muted-foreground">
          尚未配置拉取来源，点右上角「新增拉取来源」开始
        </div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
        <template v-else-if="column.key === 'name'">
          <strong>{{ record.name }}</strong>
          <div v-if="record.remark" class="text-xs text-muted-foreground">{{ record.remark }}</div>
          <Tag v-if="!record.enabled" color="warning">已停用</Tag>
        </template>
        <template v-else-if="column.key === 'endpoint'">
          <code class="text-xs">{{ record.endpoint }}</code>
          <div class="text-xs text-muted-foreground">
            桶 {{ record.bucket }}{{ record.prefix ? ` / ${record.prefix}` : '' }}
            {{ bool(record.secure) ? ' · HTTPS' : ' · HTTP' }}
            {{ record.has_secret_key ? ' · 密钥已配置' : ' · 未配置密钥' }}
          </div>
        </template>
        <template v-else-if="column.key === 'interval'">
          每 {{ record.interval_minutes || 30 }} 分钟
          <div v-if="bool(record.delete_after_pull)" class="text-xs text-muted-foreground">
            拉取后删远端
          </div>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="srcStatus(record)[0]">{{ srcStatus(record)[1] }}</Tag>
          <div v-if="record.last_error" class="truncate text-xs text-muted-foreground" :title="record.last_error">
            {{ String(record.last_error).slice(0, 32) }}
          </div>
          <div v-if="record.last_run_at" class="text-xs text-muted-foreground">
            {{ formatDateTime(record.last_run_at) }}
          </div>
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4" wrap>
            <Button size="small" @click="testSource(record.id)">探活</Button>
            <Button size="small" @click="opSourceId = record.id; preview(record.id)">预览</Button>
            <Button v-if="canManage" size="small" @click="opSourceId = record.id; pull(record.id)">
              拉取
            </Button>
            <Button size="small" @click="openSourceModal(record)">编辑</Button>
            <Button danger size="small" @click="delSource(record.id)">删除</Button>
          </Space>
        </template>
      </template>
    </Table>

    <div class="mb-3 rounded border p-3">
      <div class="mb-2 text-sm font-semibold">拉取 / 推送操作</div>
      <div class="flex flex-wrap items-end gap-2">
        <div>
          <div class="mb-1 text-xs text-muted-foreground">选择来源</div>
          <Select
            v-model:value="opSourceId"
            :options="opSourceOptions"
            style="width: 200px"
          />
        </div>
        <Button :loading="opLoading" @click="preview()">预览待拉取</Button>
        <Button v-if="canManage" :loading="opLoading" type="primary" @click="pull()">
          立即拉取并登记
        </Button>
        <div>
          <div class="mb-1 text-xs text-muted-foreground">备份记录 ID（推送）</div>
          <InputNumber v-model:value="recordId" :min="1" placeholder="如 7302" style="width: 140px" />
        </div>
        <Button v-if="canManage" :loading="opLoading" @click="pushRecord">
          推送到远端对象存储
        </Button>
      </div>
      <div v-if="result" class="mt-3 text-sm">
        <template v-if="result.kind === 'preview'">
          <Alert
            :message="`待拉取 ${result.data.count} 个包（已处理跳过 ${result.data.skipped_done} 个）`"
            type="info"
          >
            <template #description>
              <ul v-if="(result.data.pending || []).length" class="ml-4 list-disc text-xs">
                <li v-for="(p, pi) in result.data.pending" :key="pi">
                  <code>{{ p.package_key }}</code>
                </li>
              </ul>
              <div class="text-xs text-muted-foreground">仅列举对象，未下载、未登记。</div>
            </template>
          </Alert>
        </template>
        <template v-else-if="result.kind === 'pull'">
          <Alert
            :message="`发现 ${result.data.found} 个包：成功登记 ${result.data.pulled} 条，跳过已处理 ${result.data.skipped} 个，失败 ${result.data.failed} 个。`"
            :type="result.data.failed ? 'warning' : 'success'"
          >
            <template #description>
              <div v-if="(result.data.record_ids || []).length" class="text-xs">
                新记录 ID：{{ (result.data.record_ids || []).join(', ') }}
              </div>
              <div v-if="failedDetails.length" class="text-xs text-red-600">
                {{ failedDetails.map((d: any) => `${d.key}: ${d.message}`).join('；').slice(0, 400) }}
              </div>
            </template>
          </Alert>
        </template>
        <template v-else-if="result.kind === 'push'">
          <Alert message="已推送到远端" type="success">
            <template #description>
              <div class="text-xs"><code>{{ result.data.package_key }}</code></div>
              <div class="text-xs"><code>{{ result.data.manifest_key }}</code></div>
              <div class="text-xs text-muted-foreground">
                SHA256 {{ String(result.data.sha256 || '').slice(0, 16) }}… ·
                {{ formatBytes(result.data.size_bytes) }}；另一端用「立即拉取并登记」接收。
              </div>
            </template>
          </Alert>
        </template>
      </div>
    </div>

    <div class="mb-2 text-sm font-semibold">拉取记录</div>
    <Table
      :columns="logColumns"
      :data-source="logs"
      :pagination="logPagination"
      :scroll="logs.length ? { x: 1000 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-4 text-center text-sm text-muted-foreground">暂无拉取记录</div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
        <template v-else-if="column.key === 'object_key'">
          <code class="text-xs">{{ String(record.object_key || '').slice(-56) }}</code>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="record.status === 'success' ? 'success' : 'error'">
            {{ record.status === 'success' ? '已登记' : '失败' }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'message'">
          {{ record.message || '-' }}
        </template>
        <template v-else-if="column.key === 'record_id'">
          {{ record.record_id || '-' }}
        </template>
        <template v-else-if="column.key === 'created_at'">
          {{ formatDateTime(record.created_at) }}
        </template>
      </template>
    </Table>

    <!-- 来源表单 -->
    <Modal
      v-model:open="formOpen"
      :confirm-loading="formSaving"
      :width="760"
      :title="form.id ? `编辑拉取来源 ${form.id}` : '新增拉取来源'"
      ok-text="保存"
      @ok="saveSource"
    >
      <div class="grid grid-cols-2 gap-3">
        <div>
          <div class="mb-1 text-sm text-muted-foreground">名称 *</div>
          <Input v-model:value="form.name" placeholder="如：异地机房 MinIO" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">提供方</div>
          <Select v-model:value="form.provider" :options="PROVIDERS" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">端点 *</div>
          <Input v-model:value="form.endpoint" placeholder="10.10.0.5:9000 或 https://s3.example.com" />
        </div>
        <div class="grid grid-cols-2 gap-2">
          <div>
            <div class="mb-1 text-sm text-muted-foreground">端口</div>
            <InputNumber v-model:value="form.port" class="w-full" placeholder="9000" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">Region</div>
            <Input v-model:value="form.region" />
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">Access Key</div>
          <Input v-model:value="form.access_key" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">Secret Key（留空保留已存）</div>
          <InputPassword v-model:value="form.secret_key" autocomplete="new-password" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">桶名 *</div>
          <Input v-model:value="form.bucket" placeholder="aidbm-offsite" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">前缀</div>
          <Input v-model:value="form.prefix" placeholder="dr/siteB/" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">拉取周期（分钟）</div>
          <InputNumber v-model:value="form.interval_minutes" :min="1" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">备注</div>
          <Input v-model:value="form.remark" placeholder="链路 / 责任人 / 专线说明" />
        </div>
        <div class="col-span-2 flex flex-wrap gap-4">
          <Checkbox v-model:checked="form.secure">使用 HTTPS</Checkbox>
          <Checkbox v-model:checked="form.verify_ssl">校验证书（自签名环境留空）</Checkbox>
          <Checkbox v-model:checked="form.enabled">启用周期拉取</Checkbox>
          <Checkbox v-model:checked="form.delete_after_pull">拉取后删除远端对象（默认保留异地副本）</Checkbox>
        </div>
      </div>
      <div class="mt-3">
        <Button :loading="formTesting" @click="testFormSource">测试连接</Button>
      </div>
    </Modal>

    <!-- 探活结果 -->
    <Modal v-model:open="probeOpen" :footer="null" title="出站探活结果">
      <template v-if="probeOut">
        <table class="w-full text-sm">
          <tbody>
            <tr>
              <th class="w-28 py-1 text-left text-muted-foreground">结论</th>
              <td>
                <Tag :color="probeOut.ok ? 'success' : 'error'">
                  {{ probeOut.ok ? '出站可达' : '失败' }}
                </Tag>
              </td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">目标桶</th>
              <td>{{ probeOut.bucket || '-' }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">说明</th>
              <td>{{ probeOut.message || probeOut.error || '-' }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">桶是否存在</th>
              <td>{{ probeRow(probeOut, 'bucket_exists') }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left text-muted-foreground">时间</th>
              <td>{{ probeOut.checked_at || '-' }}</td>
            </tr>
            <tr v-if="probeOut.warning">
              <th class="py-1 text-left text-muted-foreground">提示</th>
              <td class="text-amber-600">{{ probeOut.warning }}</td>
            </tr>
          </tbody>
        </table>
      </template>
    </Modal>
  </div>
</template>
