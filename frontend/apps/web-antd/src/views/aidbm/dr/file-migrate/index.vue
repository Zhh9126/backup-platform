<script lang="ts" setup>
/**
 * /file-migrate — 文件迁移：主机间目录对拷 + 逐文件一致性校验。
 * 列表 + 执行记录 + 后台执行轮询 + 明细日志弹窗。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Button,
  Input,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  Textarea,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  formatBytes,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { tablePagination } from '../_shared';

defineOptions({ name: 'AidbmDrFileMigrate' });

const hosts = ref<any[]>([]);
const jobs = ref<any[]>([]);
const records = ref<any[]>([]);
const jobsLoading = ref(false);
const recordsLoading = ref(false);
const jobsPage = ref(1);
const recordsPage = ref(1);
const fmRecFilter = ref(0);
let fmPollTimer: ReturnType<typeof setTimeout> | null = null;

const jobColumns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '名称', dataIndex: 'name', key: 'name', width: 180 },
  { title: '源', key: 'src', width: 220 },
  { title: '目标', key: 'dst', width: 220 },
  { title: '模式', key: 'mode', width: 70 },
  { title: '校验', key: 'verify', width: 70 },
  { title: '状态', key: 'status', width: 80 },
  { title: '最近运行', key: 'last_run_at', width: 150 },
  { title: '操作', key: 'actions', width: 260, fixed: 'right' },
];
const recordColumns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '开始时间', key: 'started_at', width: 160 },
  { title: '作业', key: 'job', width: 160 },
  { title: '状态', key: 'status', width: 84 },
  { title: '文件数', key: 'files', width: 100 },
  { title: '数据量', key: 'bytes', width: 100 },
  { title: '校验', key: 'verify', width: 130 },
  { title: '耗时', key: 'duration', width: 80 },
  { title: '操作', key: 'actions', width: 90, fixed: 'right' },
];
const jobsPagination = computed(() => ({
  ...tablePagination(10),
  current: jobsPage.value,
  total: jobs.value.length,
  onChange: (p: number) => {
    jobsPage.value = p;
  },
}));
const recordsPagination = computed(() => ({
  ...tablePagination(10),
  current: recordsPage.value,
  total: records.value.length,
  onChange: (p: number) => {
    recordsPage.value = p;
  },
}));

const VERIFY_LABELS: Record<string, string> = {
  none: '不校验',
  sha256: 'SHA256',
  size: '大小',
};
function verifyLabel(v: any) {
  return VERIFY_LABELS[String(v)] || String(v || '-');
}
function statusMeta(s: any): [string, string] {
  if (s === 'success') return ['success', '成功'];
  if (s === 'failed') return ['error', '失败'];
  if (s === 'running') return ['processing', '执行中'];
  return ['default', '未执行'];
}
function fmHostName(refv: any) {
  const r = String(refv || '');
  if (!r) return '本机';
  const h = hosts.value.find((x) => x.ref === r);
  return h ? `${h.name}（${h.channel}）` : r;
}
const hostOptions = computed(() => {
  const groups: { agent: any[]; local: any[]; ssh: any[] } = { agent: [], local: [], ssh: [] };
  for (const h of hosts.value) {
    const g = h.kind === 'local' ? groups.local : h.kind === 'agent' ? groups.agent : groups.ssh;
    g.push({ label: `${h.channel} · ${h.name}（${h.hostname}）`, value: h.ref });
  }
  const out: any[] = [];
  if (groups.local.length > 0) out.push(...groups.local);
  if (groups.ssh.length > 0) out.push({ label: 'SSH 主机', options: groups.ssh });
  if (groups.agent.length > 0) out.push({ label: 'Agent 主机（免 SSH）', options: groups.agent });
  return out;
});

async function loadHosts() {
  try {
    const r = await drApi.listFmHosts();
    hosts.value = asList(r);
  } catch {
    hosts.value = [];
  }
}

async function loadFmJobs(silent = false) {
  if (!silent) jobsLoading.value = true;
  try {
    const r = await drApi.listFmJobs();
    jobs.value = asList(r);
  } catch (e) {
    if (!silent) message.error(getErrorMessage(e));
  } finally {
    if (!silent) jobsLoading.value = false;
  }
}

async function loadFmRecords(jobId?: number, silent = false) {
  if (jobId !== undefined) {
    fmRecFilter.value = jobId || 0;
    recordsPage.value = 1;
  }
  if (!silent) recordsLoading.value = true;
  try {
    const r = await drApi.listFmRecords(fmRecFilter.value || undefined);
    records.value = asList(r);
  } catch (e) {
    if (!silent) message.error(getErrorMessage(e));
  } finally {
    if (!silent) recordsLoading.value = false;
  }
}

// ---------------- 新建 / 编辑 ----------------
const jobModalOpen = ref(false);
const jobSaving = ref(false);
const fmForm = reactive({
  dst_path: '',
  dst_ref: '',
  enabled: true,
  excludes: '',
  id: undefined as number | undefined,
  mode: 'full',
  name: '',
  note: '',
  skip_unchanged: true,
  src_path: '',
  src_ref: '',
  verify_mode: 'sha256',
});

function resetFmForm() {
  Object.assign(fmForm, {
    dst_path: '',
    dst_ref: '',
    enabled: true,
    excludes: '',
    id: undefined,
    mode: 'full',
    name: '',
    note: '',
    skip_unchanged: true,
    src_path: '',
    src_ref: '',
    verify_mode: 'sha256',
  });
}

async function openFmJob(id?: number) {
  resetFmForm();
  await loadHosts();
  if (id) {
    let job = jobs.value.find((x) => Number(x.id) === Number(id));
    if (!job) {
      try {
        job = asList(await drApi.listFmJobs()).find(
          (x) => Number(x.id) === Number(id),
        );
      } catch {
        job = undefined;
      }
    }
    if (!job) return message.error('作业不存在');
    Object.assign(fmForm, {
      dst_path: job.dst_path || '',
      dst_ref: job.dst_ref || '',
      enabled: !!job.enabled,
      excludes: job.excludes || '',
      id: job.id,
      mode: job.mode || 'full',
      name: job.name || '',
      note: job.note || '',
      skip_unchanged: !!job.skip_unchanged,
      src_path: job.src_path || '',
      src_ref: job.src_ref || '',
      verify_mode: job.verify_mode || 'sha256',
    });
  }
  jobModalOpen.value = true;
}

async function saveFmJob() {
  const data = {
    dst_path: fmForm.dst_path.trim(),
    dst_ref: fmForm.dst_ref || '',
    enabled: !!fmForm.enabled,
    excludes: fmForm.excludes || '',
    mode: fmForm.mode || 'full',
    name: fmForm.name || '',
    note: fmForm.note || '',
    skip_unchanged: !!fmForm.skip_unchanged,
    src_path: fmForm.src_path.trim(),
    src_ref: fmForm.src_ref || '',
    verify_mode: fmForm.verify_mode || 'sha256',
  };
  if (!data.name.trim()) return message.warning('请填写作业名称');
  if (!data.src_path || !data.dst_path)
    return message.warning('源目录与目标目录均为必填');
  jobSaving.value = true;
  try {
    const res = fmForm.id
      ? await drApi.updateFmJob(fmForm.id, data)
      : await drApi.createFmJob(data);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success(fmForm.id ? '作业已更新' : '作业已创建');
    jobModalOpen.value = false;
    await loadFmJobs();
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    jobSaving.value = false;
  }
}

// ---------------- 执行 / 删除 / 轮询 ----------------
function runFmJob(id: number) {
  const job = jobs.value.find((x) => Number(x.id) === Number(id)) || {};
  Modal.confirm({
    content: `将把源目录「${job.src_path || ''}」迁移到目标「${
      job.dst_path || ''
    }」；校验方式：${
      { none: '不校验', sha256: '逐文件 SHA256', size: '文件大小' }[job.verify_mode as string] || '-'
    }。迁移经平台中转，大目录请确认磁盘余量。`,
    okText: '开始迁移',
    onOk: async () => {
      try {
        const res = await drApi.runFmJob(id);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('已提交执行，正在轮询进度…');
        await loadFmRecords(id, true);
        pollFmRecords();
      } catch (e) {
        message.error(getErrorMessage(e, '执行失败'));
      }
    },
    title: '执行文件迁移？',
  });
}

function pollFmRecords() {
  if (fmPollTimer) clearTimeout(fmPollTimer);
  let n = 0;
  const tick = async () => {
    n += 1;
    await loadFmRecords(undefined, true);
    const running = records.value.some((x) => x.status === 'running');
    await loadFmJobs(true);
    if (running && n < 120) {
      fmPollTimer = setTimeout(() => {
        void tick();
      }, 2500);
    } else {
      fmPollTimer = null;
      if (!running) message.success('迁移任务已结束，可在记录里查看校验结果');
    }
  };
  fmPollTimer = setTimeout(() => {
    void tick();
  }, 1500);
}

function delFmJob(id: number) {
  Modal.confirm({
    content: '作业与其执行记录一并删除，已迁移的数据不受影响。',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.deleteFmJob(id);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('已删除');
        await loadFmJobs();
        await loadFmRecords();
      } catch (e) {
        message.error(getErrorMessage(e, '删除失败'));
      }
    },
    title: '删除该迁移作业？',
  });
}

// ---------------- 记录明细 ----------------
const detailOpen = ref(false);
const detailRow = ref<any>(null);
const detailVerify = computed(() => {
  try {
    return JSON.parse(detailRow.value?.verify_detail || '{}') || {};
  } catch {
    return {};
  }
});
function fmShowDetail(rid: number) {
  const row = records.value.find((r) => Number(r.id) === Number(rid));
  if (!row) return;
  detailRow.value = row;
  detailOpen.value = true;
}
onMounted(async () => {
  await loadHosts();
  await Promise.all([loadFmJobs(), loadFmRecords()]);
});
onUnmounted(() => {
  if (fmPollTimer) clearTimeout(fmPollTimer);
});
</script>

<template>
  <PageContainer
    subtitle="主机之间搬数据（旧 NAS → 新 NAS / 源端对拷）：源目录打包直送目标，落盘后逐文件校验一致性；无 SSH 的主机可走 Agent 通道"
    title="文件迁移"
  >
    <template #extra>
      <Button type="primary" @click="openFmJob()">新建迁移</Button>
      <Button @click="loadFmJobs()">刷新</Button>
    </template>

    <div class="mb-2 text-base font-semibold">迁移作业</div>
    <Table
      :columns="jobColumns"
      :data-source="jobs"
      :loading="jobsLoading"
      :pagination="jobsPagination"
      :scroll="jobs.length ? { x: 1400 } : undefined"
      class="mb-6"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-sm text-muted-foreground">
          还没有迁移作业，点右上角「新建迁移」
        </div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">
          {{ (jobsPage - 1) * 10 + index + 1 }}
        </template>
        <template v-else-if="column.key === 'name'">
          <div>{{ record.name }}</div>
          <div
            v-if="record.last_message"
            class="max-w-60 truncate text-xs text-muted-foreground"
            :title="record.last_message"
          >
            {{ record.last_message }}
          </div>
        </template>
        <template v-else-if="column.key === 'src'">
          <div class="text-xs">{{ fmHostName(record.src_ref) }}</div>
          <code class="text-xs">{{ record.src_path }}</code>
        </template>
        <template v-else-if="column.key === 'dst'">
          <div class="text-xs">{{ fmHostName(record.dst_ref) }}</div>
          <code class="text-xs">{{ record.dst_path }}</code>
        </template>
        <template v-else-if="column.key === 'mode'">
          {{ record.mode === 'overlay' ? '合并' : '覆盖' }}
        </template>
        <template v-else-if="column.key === 'verify'">
          {{ verifyLabel(record.verify_mode) }}
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="statusMeta(record.last_status)[0]">
            {{ statusMeta(record.last_status)[1] }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'last_run_at'">
          {{ record.last_run_at ? formatDateTime(record.last_run_at) : '-' }}
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4" wrap>
            <Button size="small" type="primary" @click="runFmJob(record.id)">执行</Button>
            <Button size="small" @click="loadFmRecords(record.id)">记录</Button>
            <Button size="small" @click="openFmJob(record.id)">编辑</Button>
            <Button danger size="small" @click="delFmJob(record.id)">删除</Button>
          </Space>
        </template>
      </template>
    </Table>

    <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
      <div>
        <span class="text-base font-semibold">执行记录</span>
        <span class="ml-2 text-sm text-muted-foreground">
          每次迁移都留记录：传输文件数 / 字节 / 校验结果 / 明细日志
        </span>
        <Tag v-if="fmRecFilter" class="ml-2" color="blue">
          仅作业 {{ fmRecFilter }}
          <a class="ml-1" @click="loadFmRecords(0)">查看全部</a>
        </Tag>
      </div>
    </div>
    <Table
      :columns="recordColumns"
      :data-source="records"
      :loading="recordsLoading"
      :pagination="recordsPagination"
      :scroll="records.length ? { x: 1000 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-muted-foreground">暂无执行记录</div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">
          {{ (recordsPage - 1) * 10 + index + 1 }}
        </template>
        <template v-else-if="column.key === 'started_at'">
          {{ formatDateTime(record.started_at) }}
        </template>
        <template v-else-if="column.key === 'job'">
          {{
            (jobs.find((j) => Number(j.id) === Number(record.job_id)) || {}).name ||
            `作业 ${record.job_id}`
          }}
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="statusMeta(record.status)[0]">
            {{ statusMeta(record.status)[1] }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'files'">
          {{ record.files_copied || 0 }}
          <span v-if="record.files_skipped" class="text-xs text-muted-foreground">
            (跳过 {{ record.files_skipped }})
          </span>
        </template>
        <template v-else-if="column.key === 'bytes'">
          {{ record.bytes_copied ? formatBytes(record.bytes_copied) : '-' }}
        </template>
        <template v-else-if="column.key === 'verify'">
          <template v-if="record.verify_mode">
            {{ verifyLabel(record.verify_mode) }}
            <Tag :color="record.verify_ok ? 'success' : 'error'">
              {{ record.verify_ok ? '通过' : '未通过' }}
            </Tag>
          </template>
          <template v-else>-</template>
        </template>
        <template v-else-if="column.key === 'duration'">
          {{ record.duration_sec != null ? `${record.duration_sec}s` : '-' }}
        </template>
        <template v-else-if="column.key === 'actions'">
          <Button size="small" @click="fmShowDetail(record.id)">明细</Button>
        </template>
      </template>
    </Table>

    <!-- 新建/编辑作业 -->
    <Modal
      v-model:open="jobModalOpen"
      :confirm-loading="jobSaving"
      :width="820"
      :title="fmForm.id ? '编辑文件迁移' : '新建文件迁移'"
      ok-text="保存"
      @ok="saveFmJob"
    >
      <div class="grid grid-cols-3 gap-4">
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">作业名称 *</div>
          <Input
            v-model:value="fmForm.name"
            placeholder="如：旧 NAS 附件目录 → 新 NAS"
          />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">迁移模式</div>
          <Select
            v-model:value="fmForm.mode"
            :options="[
              { label: '覆盖（以源为准）', value: 'full' },
              { label: '合并（保留目标多余文件）', value: 'overlay' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">一致性校验</div>
          <Select
            v-model:value="fmForm.verify_mode"
            :options="[
              { label: '逐文件 SHA256（推荐）', value: 'sha256' },
              { label: '仅比对文件大小', value: 'size' },
              { label: '不校验', value: 'none' },
            ]"
            class="w-full"
          />
        </div>
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">源主机</div>
          <Select
            v-model:value="fmForm.src_ref"
            :options="hostOptions"
            class="w-full"
            placeholder="本机 / SSH / Agent"
          />
        </div>
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">源目录（一个，绝对路径）*</div>
          <Input v-model:value="fmForm.src_path" placeholder="/volume1/attachment" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">目标主机</div>
          <Select
            v-model:value="fmForm.dst_ref"
            :options="hostOptions"
            class="w-full"
            placeholder="本机 / SSH / Agent"
          />
        </div>
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">目标目录（绝对路径）*</div>
          <Input
            v-model:value="fmForm.dst_path"
            placeholder="/volume2/attachment_migrated"
          />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">排除规则（每行一个，支持通配符）</div>
          <Textarea
            v-model:value="fmForm.excludes"
            :rows="2"
            placeholder="*.tmp&#10;*.log"
          />
        </div>
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">选项</div>
          <label class="mb-2 flex items-center gap-2">
            <input v-model="fmForm.skip_unchanged" type="checkbox" />
            跳过目标侧已一致的文件（增量传输）
          </label>
          <label class="flex items-center gap-2">
            <input v-model="fmForm.enabled" type="checkbox" />
            启用（可手动执行）
          </label>
        </div>
        <div class="col-span-3">
          <div class="mb-1 text-sm text-muted-foreground">备注</div>
          <Input
            v-model:value="fmForm.note"
            placeholder="迁移原因 / 时间窗口 / 停机说明"
          />
          <div class="mt-1 text-xs text-muted-foreground">
            迁移经平台中转（源 → 平台暂存 → 目标），暂存文件用完即删；大目录请确认平台磁盘余量。
          </div>
        </div>
      </div>
    </Modal>

    <!-- 明细 -->
    <Modal
      v-model:open="detailOpen"
      :footer="null"
      :width="820"
      title="迁移明细"
    >
      <template v-if="detailRow">
        <div class="mb-2"><b>结论：</b>{{ detailRow.message || '-' }}</div>
        <div class="mb-2">
          <b>校验：</b>{{ detailVerify.mode || detailRow.verify_mode || '-' }}，检查
          {{ detailVerify.checked || 0 }} 个文件，差异
          {{ (detailVerify.diff || []).length }} 处
        </div>
        <div v-if="(detailVerify.diff || []).length" class="mb-2">
          <b>差异：</b>
          <ul class="ml-4 list-disc text-xs">
            <li v-for="(d, di) in detailVerify.diff" :key="di">{{ d }}</li>
          </ul>
        </div>
        <pre
          class="max-h-80 overflow-auto rounded bg-muted p-2 text-xs whitespace-pre-wrap"
        >{{ detailRow.detail_log || '-' }}</pre>
      </template>
    </Modal>
  </PageContainer>
</template>
