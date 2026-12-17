<script lang="ts" setup>
/**
 * /runbook — 恢复剧本（Runbook）：备份 → 恢复 → 校验 → 通知 → 切换 的可复用编排。
 * 剧本列表 / 步骤编辑器（类型 + 参数 + 审批闸 + 失败继续 + 依赖）/ 一键执行 /
 * 运行记录（审批放行、停止、3s 自动刷新与详情轮询）。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

defineOptions({ name: 'AidbmDrRunbook' });

type StepField = {
  def?: any;
  k: string;
  label: string;
  opts?: string[];
  type?: 'check' | 'number' | 'select' | 'text';
};

const TYPE_LABELS: Record<string, string> = {
  clone: '测试克隆',
  dr_compensate: '失败补偿',
  failback: '容灾回切',
  failover: '容灾切换',
  notify: '事件通知',
  restore_latest: '恢复最近备份',
  run_backup: '执行备份',
  verify_rows: '行数校验',
  wait: '等待',
};
const TYPE_ORDER = [
  'run_backup',
  'restore_latest',
  'verify_rows',
  'wait',
  'notify',
  'failover',
  'failback',
  'clone',
  'dr_compensate',
];
const PARAM_FIELDS: Record<string, StepField[]> = {
  clone: [
    { k: 'record_id', label: '备份记录 ID（见 /records）', type: 'number' },
    { def: 'test', k: 'purpose', label: '用途', opts: ['test', 'emergency', 'dev', 'staging'], type: 'select' },
  ],
  dr_compensate: [
    { k: 'run_id', label: '失败的切换作业 ID（见 /dr-switch）', type: 'number' },
    { k: 'action_id', label: '补偿动作 ID（dns_only=仅 DNS 牵引）' },
    { k: 'scope', label: '切换范围（dns_only=仅 DNS 牵引）' },
    { k: 'direction', label: '方向（failover=切换 / failback=回切）' },
  ],
  failback: [{ k: 'link_id', label: '容灾链路 ID', type: 'number' }],
  failover: [
    { k: 'link_id', label: '容灾链路 ID（见 /dr-link）', type: 'number' },
    { k: 'force', label: '强制切换（主库假死时）', type: 'check' },
  ],
  notify: [
    { k: 'title', label: '标题' },
    { k: 'message', label: '内容' },
  ],
  restore_latest: [
    { k: 'task_id', label: '备份任务 ID', type: 'number' },
    { k: 'target_db', label: '目标库名（异名恢复）' },
    { k: 'target_host_id', label: '目标主机 ID（可选，见 /hosts）', type: 'number' },
  ],
  run_backup: [{ k: 'task_id', label: '备份任务 ID（见 /tasks）', type: 'number' }],
  verify_rows: [
    { k: 'task_id', label: '任务 ID（取连接凭据）', type: 'number' },
    { k: 'db', label: '校验库名（默认任务库）' },
    { k: 'tables', label: '表名清单（逗号分隔）' },
    { def: 1, k: 'min_rows', label: '行数下限', type: 'number' },
  ],
  wait: [{ def: 10, k: 'seconds', label: '等待秒数（上限 600）', type: 'number' }],
};
const TYPE_OPTIONS = TYPE_ORDER.map((t) => ({ label: TYPE_LABELS[t], value: t }));

function blankStep(type: string) {
  const params: Record<string, any> = {};
  for (const f of PARAM_FIELDS[type] || []) params[f.k] = f.def !== undefined ? f.def : '';
  return {
    continue_on_fail: false,
    depends_on: [] as number[],
    name: TYPE_LABELS[type] || type,
    params,
    require_confirm: false,
    type,
  };
}

const runbooks = ref<any[]>([]);
const listLoading = ref(false);
const runs = ref<any[]>([]);
const runsLoading = ref(false);
const auto = ref(true);

function statusMeta(s: string): [string, string] {
  const m: Record<string, [string, string]> = {
    failed: ['error', '失败'],
    pending: ['default', '排队中'],
    running: ['processing', '执行中'],
    stopped: ['default', '已停止'],
    success: ['success', '成功'],
    waiting_approval: ['warning', '等待审批'],
  };
  return m[s] || ['default', s || '-'];
}

async function loadList() {
  listLoading.value = true;
  try {
    const d: any = await drApi.listRunbooks();
    runbooks.value = asList(d);
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    listLoading.value = false;
  }
}
async function loadRuns() {
  runsLoading.value = true;
  try {
    const d: any = await drApi.listRunbookRuns(100);
    runs.value = asList(d);
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    runsLoading.value = false;
  }
}
const busy = computed(() =>
  runs.value.some((r) =>
    ['pending', 'running', 'waiting_approval'].includes(String(r.status)),
  ),
);

// ---------------- 编辑器 ----------------
const editOpen = ref(false);
const editId = ref<number | null>(null);
const editSaving = ref(false);
const editForm = reactive({ description: '', enabled: true, name: '' });
const steps = ref<any[]>([]);

function openEditor(rb?: any) {
  editId.value = rb ? rb.id : null;
  editForm.name = rb ? rb.name : '';
  editForm.description = rb ? rb.description || '' : '';
  editForm.enabled = rb ? !!rb.enabled : true;
  steps.value = rb ? JSON.parse(JSON.stringify(rb.steps || [])) : [];
  editOpen.value = true;
}
function addStep() {
  steps.value.push(blankStep(TYPE_ORDER[0]!));
}
function removeStep(i: number) {
  steps.value.splice(i, 1);
}
function moveStep(i: number, dir: -1 | 1) {
  const j = i + dir;
  if (j < 0 || j >= steps.value.length) return;
  const arr = steps.value;
  const a = arr[i];
  const b = arr[j];
  arr[i] = b;
  arr[j] = a;
}
function changeStepType(i: number, value: any) {
  const old = steps.value[i];
  if (!old) return;
  const type = String(value);
  const fresh: any = blankStep(type);
  fresh.name = old.name && old.name !== TYPE_LABELS[old.type] ? old.name : TYPE_LABELS[type];
  fresh.require_confirm = old.require_confirm;
  fresh.continue_on_fail = old.continue_on_fail;
  fresh.depends_on = old.depends_on || [];
  steps.value[i] = fresh;
}
function setDeps(i: number, raw: any) {
  const s = steps.value[i];
  const arr = String(raw?.target?.value ?? '')
    .split(/[,\s]+/)
    .map((x) => Number.parseInt(x, 10))
    .filter((n) => Number.isFinite(n) && n > 0 && n !== i + 1);
  if (s) s.depends_on = arr;
}
async function saveRunbook() {
  if (!editForm.name.trim()) return message.error('剧本名称不能为空');
  if (!steps.value.length) return message.error('至少需要一个步骤');
  for (let i = 0; i < steps.value.length; i++) {
    const s = steps.value[i];
    const p = s.params || {};
    if (['restore_latest', 'run_backup', 'verify_rows'].includes(s.type) && !(Number(p.task_id) > 0))
      return message.error(`步骤 ${i + 1}：请填写备份任务 ID`);
    if (['failback', 'failover'].includes(s.type) && !(Number(p.link_id) > 0))
      return message.error(`步骤 ${i + 1}：请填写容灾链路 ID`);
    if (s.type === 'clone' && !(Number(p.record_id) > 0))
      return message.error(`步骤 ${i + 1}：请填写备份记录 ID`);
    if (s.type === 'verify_rows' && !String(p.tables || '').trim())
      return message.error(`步骤 ${i + 1}：请填写校验表名`);
  }
  const payload = {
    description: editForm.description.trim(),
    enabled: editForm.enabled ? 1 : 0,
    name: editForm.name.trim(),
    steps: steps.value,
  };
  editSaving.value = true;
  try {
    const res: any = editId.value
      ? await drApi.updateRunbook(editId.value, payload)
      : await drApi.createRunbook(payload);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('剧本已保存');
    editOpen.value = false;
    await loadList();
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    editSaving.value = false;
  }
}
function deleteRunbook(id: number) {
  Modal.confirm({
    content: '确认删除该剧本及其全部运行记录？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.deleteRunbook(id);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('剧本已删除');
        await loadList();
      } catch (e) {
        message.error(getErrorMessage(e, '删除失败'));
      }
    },
    title: '删除剧本',
  });
}
async function runRunbook(id: number) {
  try {
    const res: any = await drApi.runRunbook(id);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    const runId = res?.run?.id;
    message.success(`剧本已启动执行（运行 ${runId}）`);
    await loadRuns();
    if (runId) await showRun(runId);
  } catch (e) {
    message.error(getErrorMessage(e, '启动失败'));
  }
}
function stopRun(runId: number) {
  Modal.confirm({
    content: '确认停止该运行？当前步骤跑完后中止。',
    okText: '停止',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.stopRunbookRun(runId);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('已发送停止指令');
        await loadRuns();
      } catch (e) {
        message.error(getErrorMessage(e, '停止失败'));
      }
    },
    title: '停止运行',
  });
}
async function approveRun(runId: number, seq: number) {
  try {
    const res = await drApi.approveRunbookRun(runId, seq);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success(`步骤 ${seq} 已放行`);
    await loadRuns();
    if (runId === openRunId.value) setTimeout(() => void renderRun(), 1500);
  } catch (e) {
    message.error(getErrorMessage(e, '审批失败'));
  }
}

// ---------------- 运行详情 ----------------
const runOpen = ref(false);
const openRunId = ref<number | null>(null);
const runDetail = ref<any>(null);
const runLoading = ref(false);
let detailTimer: ReturnType<typeof setTimeout> | null = null;

async function renderRun() {
  if (!openRunId.value) return;
  runLoading.value = true;
  try {
    const d: any = await drApi.getRunbookRun(openRunId.value);
    runDetail.value = d?.item || null;
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    runLoading.value = false;
  }
  const r = runDetail.value;
  if (r && ['pending', 'running', 'waiting_approval'].includes(String(r.status))) {
    if (detailTimer) clearTimeout(detailTimer);
    detailTimer = setTimeout(() => {
      if (runOpen.value && openRunId.value) void renderRun();
    }, 3000);
  }
}
async function showRun(runId: number) {
  openRunId.value = runId;
  runOpen.value = true;
  runDetail.value = null;
  await renderRun();
}
function closeRun() {
  runOpen.value = false;
  openRunId.value = null;
  if (detailTimer) {
    clearTimeout(detailTimer);
    detailTimer = null;
  }
}
function stepIcon(status: string) {
  const m: Record<string, string> = {
    fail: '✗',
    fail_cont: '!',
    ok: '✓',
    skipped: '−',
    timeout: '◷',
  };
  return m[status] || '·';
}

const runColumns: any[] = [
  { title: '#', dataIndex: 'id', key: 'id', width: 56 },
  { title: '剧本', dataIndex: 'runbook_name', key: 'runbook_name', width: 160 },
  { title: '状态', key: 'status', width: 100 },
  { title: '当前步骤', key: 'current_seq', width: 90 },
  { title: 'RTO', key: 'rto_sec', width: 80 },
  { title: '操作人', dataIndex: 'operator', key: 'operator', width: 90 },
  { title: '开始时间', key: 'started_at', width: 150 },
  { title: '操作', key: 'actions', width: 240 },
];
const rbColumns: any[] = [
  { title: '#', dataIndex: 'id', key: 'id', width: 56 },
  { title: '名称', dataIndex: 'name', key: 'name', width: 170 },
  { title: '描述', dataIndex: 'description', key: 'description' },
  { title: '步骤', key: 'steps', width: 260 },
  { title: '状态', key: 'enabled', width: 80 },
  { title: '更新时间', key: 'updated_at', width: 150 },
  { title: '操作', key: 'actions', width: 200, fixed: 'right' },
];

onMounted(async () => {
  await loadList();
  await loadRuns();
});
onUnmounted(() => {
  if (detailTimer) clearTimeout(detailTimer);
});
// 运行中每 3s 刷新运行列表（受开关控制）
const tickTimer = setInterval(() => {
  if (auto.value && busy.value) void loadRuns();
}, 3000);
onUnmounted(() => clearInterval(tickTimer));
</script>

<template>
  <PageContainer
    subtitle="把「备份 → 恢复 → 校验 → 通知 → 切换」串成可复用的恢复剧本：一键执行、RTO 计时、高危步骤审批闸、失败如实中止。等待类步骤用于复制追平 / 应用重启窗口。"
    title="恢复剧本（Runbook）"
  >
    <template #extra>
      <Button @click="$router.push('/dr')">容灾总览</Button>
      <Button @click="$router.push('/drills')">切换演练</Button>
      <Button type="primary" @click="openEditor()">新建剧本</Button>
    </template>

    <Table
      :columns="rbColumns"
      :data-source="runbooks"
      :loading="listLoading"
      :pagination="false"
      :scroll="runbooks.length ? { x: 1100 } : undefined"
      class="mb-4"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-sm text-muted-foreground">
          暂无剧本，点击右上角「新建剧本」开始编排
        </div>
      </template>
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'description'">
          <span class="text-muted-foreground">{{ record.description || '-' }}</span>
        </template>
        <template v-else-if="column.key === 'steps'">
          <Tag v-for="(s, si) in record.steps || []" :key="si" class="mb-1">
            {{ TYPE_LABELS[s.type] || s.type }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'enabled'">
          <Tag :color="record.enabled ? 'success' : 'default'">
            {{ record.enabled ? '启用' : '停用' }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'updated_at'">
          <span class="text-muted-foreground">{{ formatDateTime(record.updated_at) }}</span>
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4">
            <Button size="small" type="primary" @click="runRunbook(record.id)">执行</Button>
            <Button size="small" @click="openEditor(record)">编辑</Button>
            <Button danger size="small" @click="deleteRunbook(record.id)">删除</Button>
          </Space>
        </template>
      </template>
    </Table>

    <div class="mb-2 flex items-center justify-between">
      <span class="text-sm font-semibold">运行记录</span>
      <Checkbox v-model:checked="auto">自动刷新（3s）</Checkbox>
    </div>
    <Table
      :columns="runColumns"
      :data-source="runs"
      :loading="runsLoading"
      :pagination="false"
      :scroll="runs.length ? { x: 1100 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-sm text-muted-foreground">暂无运行记录</div>
      </template>
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'status'">
          <Tag :color="statusMeta(record.status)[0]">{{ statusMeta(record.status)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'current_seq'">
          {{ record.current_seq ? `第 ${record.current_seq} 步` : '-' }}
        </template>
        <template v-else-if="column.key === 'rto_sec'">
          {{ record.rto_sec != null ? `${record.rto_sec}s` : '-' }}
        </template>
        <template v-else-if="column.key === 'started_at'">
          <span class="text-muted-foreground">{{ formatDateTime(record.started_at || record.created_at) }}</span>
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4" wrap>
            <Button size="small" @click="showRun(record.id)">详情</Button>
            <Button
              v-if="record.status === 'waiting_approval'"
              size="small"
              type="primary"
              @click="approveRun(record.id, record.current_seq || 1)"
            >
              审批放行 {{ record.current_seq || 1 }}
            </Button>
            <Button
              v-if="['pending', 'running', 'waiting_approval'].includes(String(record.status))"
              danger
              size="small"
              @click="stopRun(record.id)"
            >
              停止
            </Button>
          </Space>
        </template>
      </template>
    </Table>

    <!-- 剧本编辑 -->
    <Modal
      v-model:open="editOpen"
      :confirm-loading="editSaving"
      :footer="null"
      :width="1040"
      :title="editId ? `编辑剧本 ${editId}` : '新建剧本'"
    >
      <div class="mb-2 grid grid-cols-1 gap-3 md:grid-cols-12">
        <div class="md:col-span-4">
          <div class="mb-1 text-sm text-muted-foreground">名称 *</div>
          <Input v-model:value="editForm.name" :maxlength="60" />
        </div>
        <div class="md:col-span-6">
          <div class="mb-1 text-sm text-muted-foreground">描述</div>
          <Input v-model:value="editForm.description" :maxlength="200" />
        </div>
        <div class="flex h-8 items-center md:col-span-2 md:mt-6">
          <Checkbox v-model:checked="editForm.enabled">启用</Checkbox>
        </div>
      </div>
      <div class="mb-2 flex items-center justify-between">
        <span class="text-xs text-muted-foreground">
          执行步骤（按顺序执行；高危步骤可勾选「需审批」）
        </span>
        <Button size="small" @click="addStep">添加步骤</Button>
      </div>

      <div v-if="!steps.length" class="rounded border p-3 text-center text-sm text-muted-foreground">
        还没有步骤，点击「添加步骤」开始编排（建议：执行备份 → 恢复最近备份 → 行数校验）
      </div>
      <div v-for="(s, i) in steps" :key="i" class="mb-2 rounded border p-2">
        <div class="mb-2 flex flex-wrap items-center gap-2">
          <Tag>步骤 {{ i + 1 }}</Tag>
          <Select
            :options="TYPE_OPTIONS"
            :value="s.type"
            size="small"
            style="width: 150px"
            @change="changeStepType(i, $event)"
          />
          <Input
            v-model:value="s.name"
            placeholder="步骤名称"
            size="small"
            style="width: 180px"
          />
          <Checkbox v-model:checked="s.require_confirm">需审批</Checkbox>
          <Checkbox v-model:checked="s.continue_on_fail">失败继续</Checkbox>
          <Input
            :value="(s.depends_on || []).join(',')"
            placeholder="依赖 #"
            size="small"
            style="width: 110px"
            title="依赖的步骤号（逗号分隔）；留空=无依赖。配置后按依赖图推进，上游失败则本步跳过"
            @change="setDeps(i, $event)"
          />
          <div class="ml-auto flex gap-1">
            <Button :disabled="i === 0" size="small" @click="moveStep(i, -1)">↑</Button>
            <Button :disabled="i === steps.length - 1" size="small" @click="moveStep(i, 1)">↓</Button>
            <Button danger size="small" @click="removeStep(i)">×</Button>
          </div>
        </div>
        <div class="flex flex-wrap items-end gap-3">
          <template v-for="f in PARAM_FIELDS[s.type] || []" :key="f.k">
            <div v-if="f.type === 'check'">
              <Checkbox v-model:checked="s.params[f.k]">{{ f.label }}</Checkbox>
            </div>
            <div v-else-if="f.type === 'select'">
              <div class="mb-1 text-xs text-muted-foreground">{{ f.label }}</div>
              <Select
                v-model:value="s.params[f.k]"
                :options="(f.opts || []).map((o: string) => ({ label: o, value: o }))"
                size="small"
                style="width: 150px"
              />
            </div>
            <div v-else>
              <div class="mb-1 text-xs text-muted-foreground">{{ f.label }}</div>
              <InputNumber
                v-if="f.type === 'number'"
                v-model:value="s.params[f.k]"
                size="small"
                style="width: 150px"
              />
              <Input v-else v-model:value="s.params[f.k]" size="small" style="width: 180px" />
            </div>
          </template>
        </div>
      </div>
      <div class="mt-3 flex justify-end gap-2">
        <Button @click="editOpen = false">取消</Button>
        <Button :loading="editSaving" type="primary" @click="saveRunbook">保存剧本</Button>
      </div>
    </Modal>

    <!-- 运行详情 -->
    <Modal v-model:open="runOpen" :footer="null" :width="900" title="运行详情" @cancel="closeRun">
      <template #title>
        运行详情
        <span v-if="runDetail" class="ml-2 text-xs text-muted-foreground">
          运行 {{ runDetail.id }} · {{ runDetail.runbook_name || '' }}
        </span>
      </template>
      <div v-if="runLoading && !runDetail" class="py-6 text-center text-muted-foreground">加载中…</div>
      <template v-if="runDetail">
        <div class="mb-2 text-sm">
          <Tag :color="statusMeta(runDetail.status)[0]">{{ statusMeta(runDetail.status)[1] }}</Tag>
          <span class="ml-2 text-muted-foreground">
            RTO {{ runDetail.rto_sec != null ? `${runDetail.rto_sec}s` : '-' }} · 操作人
            {{ runDetail.operator || '-' }} · 开始 {{ formatDateTime(runDetail.started_at) }}
            <template v-if="runDetail.finished_at">
              · 结束 {{ formatDateTime(runDetail.finished_at) }}
            </template>
          </span>
        </div>
        <Alert
          v-if="runDetail.error"
          class="mb-2"
          :message="runDetail.error"
          type="error"
        />
        <div v-if="!runDetail.steps_log?.length" class="py-2 text-center text-sm text-muted-foreground">
          尚无步骤日志
        </div>
        <ol class="ml-2 text-sm">
          <li
            v-for="(sl, si) in runDetail.steps_log || []"
            :key="si"
            class="flex items-center justify-between border-b py-2"
          >
            <span>
              <span
                class="mr-1"
                :class="
                  sl.status === 'ok'
                    ? 'text-green-600'
                    : ['fail', 'fail_cont'].includes(sl.status)
                      ? sl.status === 'fail'
                        ? 'text-red-600'
                        : 'text-amber-600'
                      : 'text-muted-foreground'
                "
              >
                {{ stepIcon(sl.status) }}
              </span>
              <b>{{ sl.name || sl.type }}</b>
              <span class="ml-2 text-xs text-muted-foreground">{{ sl.message || '' }}</span>
            </span>
            <span class="text-xs text-muted-foreground">
              {{ sl.duration_sec != null ? `${sl.duration_sec}s` : '' }}
            </span>
          </li>
        </ol>
        <div class="mt-3 flex justify-end gap-2">
          <Button
            v-if="runDetail.status === 'waiting_approval'"
            type="primary"
            @click="approveRun(runDetail.id, runDetail.current_seq || 1)"
          >
            审批放行步骤 {{ runDetail.current_seq || 1 }}
          </Button>
          <Button @click="closeRun">关闭</Button>
        </div>
      </template>
    </Modal>
  </PageContainer>
</template>
