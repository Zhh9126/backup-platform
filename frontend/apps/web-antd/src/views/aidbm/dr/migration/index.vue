<script lang="ts" setup>
/**
 * /migration — 数据库迁移。
 * 上部：一站式迁移计划（预检查 → 结构迁移 → 全量迁移 → 数据校验 → 报告）
 * 下部：迁移全流程保护（pre / mid / post 阶段）
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Textarea,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { tablePagination, useMetaDisplay } from '../_shared';

defineOptions({ name: 'AidbmDrMigration' });

const { loadMeta, meta, typeLabel } = useMetaDisplay();

// ---------------- 一站式迁移计划 ----------------
const dbPlans = ref<any[]>([]);
const dbLoading = ref(false);
const dbPage = ref(1);
const dbColumns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '名称', dataIndex: 'name', key: 'name', width: 160 },
  { title: '链路', key: 'link', width: 280 },
  { title: '迁移内容', key: 'types', width: 110 },
  { title: '状态', key: 'status', width: 100 },
  { title: '阶段', dataIndex: 'current_phase', key: 'current_phase', width: 100 },
  { title: '创建时间', key: 'created_at', width: 160 },
  { title: '完成时间', key: 'finished_at', width: 160 },
  { title: '明细', key: 'phases', width: 190 },
  { title: '操作', key: 'actions', width: 220, fixed: 'right' },
];
const dbPagination = computed(() => ({
  ...tablePagination(10),
  current: dbPage.value,
  total: dbPlans.value.length,
  onChange: (p: number) => {
    dbPage.value = p;
  },
}));

const DB_STATUS: Record<string, [string, string]> = {
  checking: ['processing', '预检查中'],
  completed: ['success', '已完成'],
  created: ['default', '已创建'],
  failed: ['error', '失败'],
  migrating: ['processing', '迁移中'],
  verifying: ['processing', '校验中'],
};
function dbStatus(s: string) {
  return DB_STATUS[s] ?? ['default', s || '-'];
}
function typesText(types: string[] | undefined) {
  return (types || [])
    .map((t) => ({ full: '全量', structure: '结构', verify: '校验' })[t] || t)
    .join('+');
}
const PHASE_NAMES: Record<string, string> = {
  migrate: '结构+全量',
  precheck: '预检查',
  verify: '数据校验',
};
function phaseChips(row: any) {
  const types: string[] = row.migrate_types || [];
  const phases = row.phases_json || {};
  const out: Array<{ key: string; label: string; color: string }> = [];
  for (const ph of ['precheck', 'migrate', 'verify']) {
    if (ph === 'migrate' && !types.includes('structure') && !types.includes('full')) continue;
    if (ph === 'verify' && !types.includes('verify')) continue;
    const p = phases[ph];
    out.push({
      key: ph,
      label: PHASE_NAMES[ph] || ph,
      color: !p ? 'default' : p.ok ? 'success' : 'error',
    });
  }
  return out;
}
let dbPollTimer: ReturnType<typeof setTimeout> | null = null;

async function loadDbMigrations() {
  dbLoading.value = true;
  try {
    dbPlans.value = asList(await drApi.listDbMigrations());
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    dbLoading.value = false;
  }
  const running = dbPlans.value.some((p) =>
    ['checking', 'migrating', 'verifying'].includes(String(p.status)),
  );
  if (dbPollTimer) clearTimeout(dbPollTimer);
  if (running) {
    dbPollTimer = setTimeout(() => {
      void loadDbMigrations();
    }, 3000);
  }
}

// 新建迁移计划弹窗
const dmOpen = ref(false);
const dmSubmitting = ref(false);
const dmForm = reactive({
  name: '',
  src_db_type: 'mysql',
  src_host: '',
  src_port: 3306 as number | string,
  src_username: 'root',
  src_password: '',
  src_db_name: '',
  tgt_db_type: 'mysql',
  tgt_host: '',
  tgt_port: 3306 as number | string,
  tgt_username: 'root',
  tgt_password: '',
  tgt_db_name: '',
  structure: true,
  full: true,
  verify: true,
  incremental: false,
  inc_column: '',
  indexes: true,
  constraints: true,
  objects: {
    comments: false,
    packages: false,
    routines: false,
    sequences: false,
    synonyms: false,
    triggers: false,
    types: false,
    views: false,
  },
  parallel: 1,
  exclude_tables: '',
  type_mapping: '',
  note: '',
});
const typeOptions = computed(() => {
  const types: string[] = (meta.value?.sync_types as string[]) || [];
  return types.map((t) => ({ label: typeLabel(t), value: t }));
});
const DEFAULT_PORTS: Record<string, number> = {
  dameng: 5236,
  kingbase: 54321,
  mariadb: 3306,
  mysql: 3306,
  oracle: 1521,
  postgresql: 5432,
  sqlserver: 1433,
};
function defaultPort(t: string) {
  const m = (meta.value?.default_ports as Record<string, number>) || {};
  return m[t] ?? DEFAULT_PORTS[t] ?? 3306;
}
const tgtAutoCreate = computed(() =>
  ['mariadb', 'mysql'].includes(dmForm.tgt_db_type),
);
function onSrcTypeChange(v: any) {
  const p = defaultPort(String(v));
  if (p) dmForm.src_port = p;
}
function onTgtTypeChange(v: any) {
  const p = defaultPort(String(v));
  if (p) dmForm.tgt_port = p;
}

function openDmModal() {
  Object.assign(dmForm, {
    name: '',
    src_db_type: 'mysql',
    src_host: '',
    src_port: 3306,
    src_username: 'root',
    src_password: '',
    src_db_name: '',
    tgt_db_type: 'mysql',
    tgt_host: '',
    tgt_port: 3306,
    tgt_username: 'root',
    tgt_password: '',
    tgt_db_name: '',
    structure: true,
    full: true,
    verify: true,
    incremental: false,
    inc_column: '',
    indexes: true,
    constraints: true,
    objects: {
      comments: false,
      packages: false,
      routines: false,
      sequences: false,
      synonyms: false,
      triggers: false,
      types: false,
      views: false,
    },
    parallel: 1,
    exclude_tables: '',
    type_mapping: '',
    note: '',
  });
  dmOpen.value = true;
}

async function saveDbMigration() {
  if (!dmForm.name.trim()) return message.warning('请填写计划名称');
  if (!dmForm.src_host.trim() || !dmForm.src_db_name.trim())
    return message.warning('请填写源端主机与数据库');
  if (!dmForm.tgt_host.trim() || !dmForm.tgt_db_name.trim())
    return message.warning('请填写目标端主机与数据库');

  const migrate_types: string[] = [];
  if (dmForm.structure) migrate_types.push('structure');
  if (dmForm.full) migrate_types.push('full');
  if (dmForm.verify) migrate_types.push('verify');
  if (dmForm.incremental) migrate_types.push('incremental');

  let typeMapping: any = null;
  const rawMapping = dmForm.type_mapping.trim();
  if (rawMapping) {
    try {
      typeMapping = JSON.parse(rawMapping);
    } catch {
      return message.warning('类型映射不是合法 JSON');
    }
  }
  const mo = dmForm.objects;
  const excl = dmForm.exclude_tables
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  const parallel = Number(dmForm.parallel) || 1;
  const incCol = dmForm.inc_column.trim();
  const payload: Record<string, any> = {
    name: dmForm.name.trim(),
    migrate_types,
    note: dmForm.note.trim(),
    src_db_name: dmForm.src_db_name.trim(),
    src_db_type: dmForm.src_db_type,
    src_host: dmForm.src_host.trim(),
    src_password: dmForm.src_password,
    src_port: Number(dmForm.src_port) || 0,
    src_username: dmForm.src_username.trim(),
    tgt_db_name: dmForm.tgt_db_name.trim(),
    tgt_db_type: dmForm.tgt_db_type,
    tgt_host: dmForm.tgt_host.trim(),
    tgt_password: dmForm.tgt_password,
    tgt_port: Number(dmForm.tgt_port) || 0,
    tgt_username: dmForm.tgt_username.trim(),
  };
  if (
    Object.values(mo).some(Boolean) ||
    excl.length > 0 ||
    typeMapping ||
    parallel > 1 ||
    !dmForm.indexes ||
    !dmForm.constraints ||
    (dmForm.incremental && incCol)
  ) {
    payload.extra_options = {};
    if (Object.values(mo).some(Boolean)) payload.extra_options.migrate_objects = { ...mo };
    if (excl.length > 0) payload.extra_options.exclude_tables = excl;
    if (typeMapping) payload.extra_options.type_mapping = typeMapping;
    if (parallel > 1) payload.extra_options.parallel_tables = parallel;
    if (dmForm.incremental && incCol) payload.extra_options.incremental_column = incCol;
    if (!dmForm.indexes || !dmForm.constraints)
      payload.extra_options.migrate_structure = {
        constraints: dmForm.constraints,
        indexes: dmForm.indexes,
      };
  }
  dmSubmitting.value = true;
  try {
    const res = await drApi.createDbMigration(payload);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('迁移计划已创建并开始执行');
    dmOpen.value = false;
    await loadDbMigrations();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    dmSubmitting.value = false;
  }
}

// 迁移详情
const dmDetailOpen = ref(false);
const dmDetail = ref<any>(null);
const dmDetailLoading = ref(false);
const phaseOrder = ['precheck', 'migrate', 'objects', 'verify'] as const;
const PHASE_TITLES: Record<string, string> = {
  migrate: '② 结构迁移 + 全量迁移',
  objects: '②.5 迁移对象（视图/序列/注释/同义词/程序包/类型/例程/触发器）',
  precheck: '① 预检查',
  verify: '③ 数据校验',
};
async function showDbDetail(id: number) {
  dmDetailOpen.value = true;
  dmDetailLoading.value = true;
  dmDetail.value = null;
  try {
    const res = await drApi.getDbMigration(id);
    dmDetail.value = res || {};
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    dmDetailLoading.value = false;
  }
}
function objItems(d: any, key: string): any[] {
  return Array.isArray(d?.[key]) ? d[key] : [];
}
async function rerunDbMigration(id: number) {
  try {
    const res = await drApi.rerunDbMigration(id);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('迁移计划已重新执行');
    await loadDbMigrations();
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
async function removeDbMigration(id: number) {
  try {
    const res = await drApi.deleteDbMigration(id);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('已删除');
    await loadDbMigrations();
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}

// ---------------- 迁移全流程保护 ----------------
const plans = ref<any[]>([]);
const plansLoading = ref(false);
const plansPage = ref(1);
const planColumns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '任务', key: 'task', width: 180 },
  { title: '阶段', key: 'stage', width: 90 },
  { title: '黄金点记录', key: 'golden', width: 110 },
  { title: '校验', key: 'verified', width: 90 },
  { title: '旧库保留(天)', key: 'retention', width: 110 },
  { title: '状态', key: 'status', width: 90 },
  { title: '备注', dataIndex: 'note', key: 'note' },
  { title: '操作', key: 'actions', width: 100, fixed: 'right' },
];
const plansPagination = computed(() => ({
  ...tablePagination(10),
  current: plansPage.value,
  total: plans.value.length,
  onChange: (p: number) => {
    plansPage.value = p;
  },
}));

async function loadPlans() {
  plansLoading.value = true;
  try {
    plans.value = asList(await drApi.listMigrationPlans());
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    plansLoading.value = false;
  }
}
async function verifyPlan(id: number) {
  try {
    const r = await drApi.verifyMigrationPlan(id);
    if (isApiError(r)) return message.error(getApiErrorText(r));
    message[r.verified ? 'success' : 'warning'](
      r.message || `校验${r.verified ? '通过' : '未通过'}`,
    );
    await loadPlans();
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}

// 新建保护计划弹窗
const mOpen = ref(false);
const mSubmitting = ref(false);
const tasks = ref<any[]>([]);
const mForm = reactive({
  note: '',
  old_retention_days: 30 as number | string,
  stage: 'pre',
  task_id: undefined as number | undefined,
});
async function openMModal() {
  mForm.stage = 'pre';
  mForm.note = '';
  mForm.old_retention_days = 30;
  mForm.task_id = undefined;
  mOpen.value = true;
  try {
    tasks.value = asList(await drApi.listTasks());
  } catch {
    tasks.value = [];
  }
}
async function savePlan() {
  const task_id = Number(mForm.task_id);
  if (!task_id) return message.warning('请选择备份任务');
  const payload = {
    note: mForm.note,
    old_retention_days: Number(mForm.old_retention_days) || null,
    stage: mForm.stage,
    task_id,
  };
  mSubmitting.value = true;
  try {
    const r = await drApi.createMigrationPlan(payload);
    if (isApiError(r)) return message.error(getApiErrorText(r));
    message.success(`迁移计划已创建并触发 ${payload.stage}`);
    mOpen.value = false;
    await loadPlans();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    mSubmitting.value = false;
  }
}

function refreshAll() {
  void loadDbMigrations();
  void loadPlans();
}

onMounted(async () => {
  void loadMeta();
  await Promise.all([loadDbMigrations(), loadPlans()]);
});
onUnmounted(() => {
  if (dbPollTimer) clearTimeout(dbPollTimer);
});
</script>

<template>
  <PageContainer
    subtitle="一站式迁移链路：预检查 → 结构迁移 → 全量迁移 → 数据校验 → 迁移报告（增量/不停机由「数据同步」承接）"
    title="数据迁移"
  >
    <template #extra>
      <Button type="primary" @click="openDmModal">新建迁移计划</Button>
      <Button @click="refreshAll">刷新</Button>
    </template>

    <div class="mb-6">
      <div class="mb-2 text-base font-semibold">迁移计划</div>
      <Table
        :columns="dbColumns"
        :data-source="dbPlans"
        :loading="dbLoading"
        :pagination="dbPagination"
        :scroll="dbPlans.length ? { x: 1500 } : undefined"
        row-key="id"
        size="small"
      >
        <template #emptyText>
          <div class="py-6 text-center text-muted-foreground">暂无迁移计划</div>
        </template>
        <template #bodyCell="{ column, index, record }">
          <template v-if="column.key === 'idx'">
            {{ (dbPage - 1) * 10 + index + 1 }}
          </template>
          <template v-else-if="column.key === 'name'">
            {{ record.name }}
          </template>
          <template v-else-if="column.key === 'link'">
            <Tag color="blue">{{ record.src_db_type }}</Tag>
            {{ record.src_host }}:{{ record.src_port || '-' }}/{{ record.src_db_name }}
            →
            <Tag color="green">{{ record.tgt_db_type }}</Tag>
            {{ record.tgt_host }}:{{ record.tgt_port || '-' }}/{{ record.tgt_db_name }}
          </template>
          <template v-else-if="column.key === 'types'">
            {{ typesText(record.migrate_types) || '-' }}
          </template>
          <template v-else-if="column.key === 'status'">
            <Tag :color="dbStatus(record.status)[0]">{{ dbStatus(record.status)[1] }}</Tag>
          </template>
          <template v-else-if="column.key === 'created_at'">
            {{ formatDateTime(record.created_at) }}
          </template>
          <template v-else-if="column.key === 'finished_at'">
            {{ formatDateTime(record.finished_at) }}
          </template>
          <template v-else-if="column.key === 'phases'">
            <Space :size="4" wrap>
              <Tag v-for="c in phaseChips(record)" :key="c.key" :color="c.color">
                {{ c.label }}
              </Tag>
            </Space>
          </template>
          <template v-else-if="column.key === 'actions'">
            <Space :size="4">
              <Button size="small" @click="showDbDetail(record.id)">详情/报告</Button>
              <Button size="small" @click="rerunDbMigration(record.id)">重新执行</Button>
              <Popconfirm
                title="确认删除该迁移计划？"
                @confirm="removeDbMigration(record.id)"
              >
                <Button danger size="small">删除</Button>
              </Popconfirm>
            </Space>
          </template>
        </template>
      </Table>
    </div>

    <div class="mb-6">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="text-base font-semibold">迁移全流程保护（迁移期间备份接管）</div>
          <div class="text-sm text-muted-foreground">
            黄金回退点 + 恢复验证 / 高频增量 / 重心切换与旧库保留
          </div>
        </div>
        <Button @click="openMModal">新建迁移保护计划</Button>
      </div>
      <Table
        :columns="planColumns"
        :data-source="plans"
        :loading="plansLoading"
        :pagination="plansPagination"
        :scroll="plans.length ? { x: 1100 } : undefined"
        row-key="id"
        size="small"
      >
      <template #emptyText>
        <div class="py-6 text-center text-muted-foreground">暂无迁移计划</div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">
          {{ (plansPage - 1) * 10 + index + 1 }}
        </template>
        <template v-else-if="column.key === 'task'">
          {{ record.task_id ? record.task_name || `任务 ${record.task_id}` : '-' }}
        </template>
        <template v-else-if="column.key === 'stage'">
          <Tag color="blue">{{ record.stage || '-' }}</Tag>
        </template>
        <template v-else-if="column.key === 'golden'">
          {{ record.golden_backup_record_id || '-' }}
        </template>
        <template v-else-if="column.key === 'verified'">
          <Tag :color="record.verified ? 'success' : 'default'">
            {{ record.verified ? '已校验' : '未校验' }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'retention'">
          {{ record.old_retention_days ?? '-' }}
        </template>
        <template v-else-if="column.key === 'status'">
          <StatusTag :status="record.status" />
        </template>
        <template v-else-if="column.key === 'note'">
          {{ record.note || '' }}
        </template>
        <template v-else-if="column.key === 'actions'">
          <Button size="small" @click="verifyPlan(record.id)">验证</Button>
        </template>
      </template>
      </Table>
    </div>

    <Alert
      class="mt-3"
      message="迁移全流程保护"
      show-icon
      type="info"
    >
      <template #description>
        <code>pre</code> 对源端生产库做全量备份作为「黄金回退点」，并做恢复验证；
        <code>mid</code> 对两端库做高频增量/日志备份；<code>post</code>
        稳定后将备份重心切到新体系，旧系统备份按设定天数保留后清理。
      </template>
    </Alert>

    <!-- 新建迁移计划 -->
    <Modal
      v-model:open="dmOpen"
      :confirm-loading="dmSubmitting"
      :width="920"
      ok-text="创建并执行"
      title="新建迁移计划（预检查 → 结构 → 全量 → 校验）"
      @ok="saveDbMigration"
    >
      <div class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">计划名称 *</div>
        <Input
          v-model:value="dmForm.name"
          placeholder="如：OA 系统 MySQL 133 → 140 迁移"
        />
      </div>
      <div class="grid grid-cols-2 gap-4">
        <div>
          <div class="mb-2 font-semibold text-primary">源端（生产库）</div>
          <div class="mb-2">
            <div class="mb-1 text-sm text-muted-foreground">类型</div>
            <Select
              v-model:value="dmForm.src_db_type"
              :options="typeOptions"
              class="w-full"
              @change="onSrcTypeChange"
            />
          </div>
          <div class="mb-2 grid grid-cols-3 gap-2">
            <div class="col-span-2">
              <div class="mb-1 text-sm text-muted-foreground">主机 *</div>
              <Input v-model:value="dmForm.src_host" placeholder="IP" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">端口</div>
              <InputNumber v-model:value="dmForm.src_port" class="w-full" />
            </div>
          </div>
          <div class="mb-2 grid grid-cols-3 gap-2">
            <div>
              <div class="mb-1 text-sm text-muted-foreground">用户名</div>
              <Input v-model:value="dmForm.src_username" />
            </div>
            <div class="col-span-2">
              <div class="mb-1 text-sm text-muted-foreground">密码</div>
              <InputPassword v-model:value="dmForm.src_password" />
            </div>
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">数据库 *</div>
            <Input v-model:value="dmForm.src_db_name" placeholder="如 bpm1" />
          </div>
        </div>
        <div>
          <div class="mb-2 font-semibold text-green-700">目标端（新库）</div>
          <div class="mb-2">
            <div class="mb-1 text-sm text-muted-foreground">类型</div>
            <Select
              v-model:value="dmForm.tgt_db_type"
              :options="typeOptions"
              class="w-full"
              @change="onTgtTypeChange"
            />
          </div>
          <div class="mb-2 grid grid-cols-3 gap-2">
            <div class="col-span-2">
              <div class="mb-1 text-sm text-muted-foreground">主机 *</div>
              <Input v-model:value="dmForm.tgt_host" placeholder="IP" />
            </div>
            <div>
              <div class="mb-1 text-sm text-muted-foreground">端口</div>
              <InputNumber v-model:value="dmForm.tgt_port" class="w-full" />
            </div>
          </div>
          <div class="mb-2 grid grid-cols-3 gap-2">
            <div>
              <div class="mb-1 text-sm text-muted-foreground">用户名</div>
              <Input v-model:value="dmForm.tgt_username" />
            </div>
            <div class="col-span-2">
              <div class="mb-1 text-sm text-muted-foreground">密码</div>
              <InputPassword v-model:value="dmForm.tgt_password" />
            </div>
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">
              数据库 *{{ tgtAutoCreate ? '（不存在将自动创建）' : '（需已存在）' }}
            </div>
            <Input v-model:value="dmForm.tgt_db_name" placeholder="如 bpm1_new" />
          </div>
        </div>
      </div>

      <div class="mt-4">
        <div class="mb-1 text-sm text-muted-foreground">迁移内容</div>
        <Space wrap>
          <Checkbox v-model:checked="dmForm.structure">结构迁移（按源端 schema 重建表）</Checkbox>
          <Checkbox v-model:checked="dmForm.full">全量数据迁移</Checkbox>
          <Checkbox v-model:checked="dmForm.verify">数据校验（逐表行数比对）</Checkbox>
          <Checkbox v-model:checked="dmForm.incremental">增量追平（全量后自动追至最新）</Checkbox>
        </Space>
        <div class="mt-1 text-xs text-muted-foreground">
          提交后立即执行：预检查 → 所选阶段顺序编排，进度与报告实时展示。勾选增量追平后，
          在全量开始前记录源端水位、全量完成后追平其间新增变更（DTS 不停机迁移语义）。
        </div>
        <div v-if="dmForm.incremental" class="mt-2">
          <div class="mb-1 text-sm text-muted-foreground">
            增量列（时间戳列如 update_time 或自增列 id）
          </div>
          <Input
            v-model:value="dmForm.inc_column"
            placeholder="id"
            style="max-width: 260px"
          />
        </div>
      </div>

      <div class="mt-4">
        <div class="mb-1 text-sm text-muted-foreground">表级完整性对象（结构迁移补齐）</div>
        <Space wrap>
          <Checkbox v-model:checked="dmForm.indexes">索引（含唯一索引）</Checkbox>
          <Checkbox v-model:checked="dmForm.constraints">唯一 / 外键 / CHECK 约束</Checkbox>
        </Space>
        <div class="mt-1 text-xs text-muted-foreground">
          数据写入完成后建索引与约束；单个对象失败只提示不阻断迁移。Oracle/达梦仅抽取对象清单，需复核目标 DDL。
        </div>
      </div>

      <div class="mt-4">
        <div class="mb-1 text-sm text-muted-foreground">
          迁移对象（表之外，对标金仓 KDTS 对象覆盖）
        </div>
        <Space wrap>
          <Checkbox v-model:checked="dmForm.objects.views">视图</Checkbox>
          <Checkbox v-model:checked="dmForm.objects.sequences">序列</Checkbox>
          <Checkbox v-model:checked="dmForm.objects.comments">表/列注释</Checkbox>
          <Checkbox v-model:checked="dmForm.objects.synonyms">同义词</Checkbox>
          <Checkbox v-model:checked="dmForm.objects.packages">程序包</Checkbox>
          <Checkbox v-model:checked="dmForm.objects.types">自定义类型</Checkbox>
          <Checkbox v-model:checked="dmForm.objects.routines">函数/存储过程</Checkbox>
          <Checkbox v-model:checked="dmForm.objects.triggers">触发器</Checkbox>
        </Space>
        <div class="mt-1 text-xs text-muted-foreground">
          同构/同族目标直通重建（同义词/程序包/类型支持 Oracle↔达梦 同族互迁）；
          异构目标视图/序列/注释做方言适配，其余对象导出源码待人工适配（不伪装成功）。
          MySQL 目标无序列/同义词/程序包对象。
        </div>
      </div>

      <div class="mt-3">
        <div class="mb-1 text-sm text-muted-foreground">
          并行度（可选，多表并行迁移，对标 DTS 迁移并行度）
        </div>
        <Select
          v-model:value="dmForm.parallel"
          :options="[1, 2, 4, 6, 8].map((n) => ({ label: `${n}${n === 1 ? '（串行，默认）' : ''}`, value: n }))"
          style="max-width: 200px"
        />
        <div class="mt-1 text-xs text-muted-foreground">
          每张表独立引擎实例并发迁移（连接互不共享）；并行度受目标端写入能力约束，小表集建议串行。
        </div>
      </div>

      <div class="mt-3">
        <div class="mb-1 text-sm text-muted-foreground">
          排除表清单（可选，逗号分隔，对标 KDTS「排除指定表」）
        </div>
        <Input
          v-model:value="dmForm.exclude_tables"
          class="font-mono"
          placeholder="如 log_2023, tmp_bak, arc_2024"
        />
      </div>

      <div class="mt-3">
        <div class="mb-1 text-sm text-muted-foreground">
          自定义类型映射（可选，JSON——源类型→目标类型，对标 KDTS 类型映射自定义）
        </div>
        <Input
          v-model:value="dmForm.type_mapping"
          class="font-mono"
          placeholder='如 {"decimal":"NUMBER(10,2)", "varchar":"CLOB"}'
        />
        <div class="mt-1 text-xs text-muted-foreground">
          命中即覆盖默认类型矩阵；类型名大小写不敏感、匹配裸类型名（不含精度）。
        </div>
      </div>

      <div class="mt-3">
        <div class="mb-1 text-sm text-muted-foreground">备注</div>
        <Input v-model:value="dmForm.note" placeholder="迁移原因 / 时间窗口等" />
      </div>
    </Modal>

    <!-- 迁移详情 -->
    <Modal
      v-model:open="dmDetailOpen"
      :footer="null"
      :width="900"
      title="迁移计划详情与报告"
    >
      <div v-if="dmDetailLoading" class="py-8 text-center text-muted-foreground">
        加载中…
      </div>
      <template v-else-if="dmDetail">
        <div class="mb-2">
          <Tag color="blue">{{ dmDetail.src_db_type }}</Tag>
          {{ dmDetail.src_host }}:{{ dmDetail.src_port || '-' }}/{{ dmDetail.src_db_name }}
          →
          <Tag color="green">{{ dmDetail.tgt_db_type }}</Tag>
          {{ dmDetail.tgt_host }}:{{ dmDetail.tgt_port || '-' }}/{{ dmDetail.tgt_db_name }}
          <Tag class="ml-2" :color="dbStatus(dmDetail.status)[0]">
            {{ dbStatus(dmDetail.status)[1] }}
          </Tag>
        </div>
        <Alert
          v-if="dmDetail.error_msg"
          class="mb-2"
          :message="dmDetail.error_msg"
          type="error"
        />
        <div
          v-if="!dmDetail.phases_json || Object.keys(dmDetail.phases_json).length === 0"
          class="py-2 text-center text-muted-foreground"
        >
          尚未执行
        </div>
        <template v-for="ph in phaseOrder" :key="ph">
          <div v-if="dmDetail.phases_json?.[ph]" class="mb-2 rounded border p-2 text-sm">
            <div class="mb-1 font-semibold">
              {{ PHASE_TITLES[ph] }}
              <Tag
                v-if="dmDetail.phases_json[ph].ok !== undefined"
                :color="dmDetail.phases_json[ph].ok ? 'success' : 'error'"
              >
                {{ dmDetail.phases_json[ph].ok ? '通过' : '失败' }}
              </Tag>
            </div>
            <template v-if="ph === 'precheck'">
              <div v-for="(c, ci) in dmDetail.phases_json[ph].checks || []" :key="ci">
                {{ c.ok ? '✅' : '❌' }} {{ c.item }}：{{ c.message || '' }}
              </div>
              <div>
                源对象统计：表 {{ dmDetail.phases_json[ph].source_tables || 0 }} 张 / 约
                {{ dmDetail.phases_json[ph].source_rows || 0 }} 行
              </div>
            </template>
            <template v-else-if="ph === 'migrate'">
              <div>结构迁移：{{ dmDetail.phases_json[ph].structure || '-' }}</div>
              <div>
                读取 {{ dmDetail.phases_json[ph].total_read || 0 }} 行 / 写入
                {{ dmDetail.phases_json[ph].total_write || 0 }} 行，耗时
                {{ dmDetail.phases_json[ph].duration_sec || 0 }}s
              </div>
              <div v-if="(dmDetail.phases_json[ph].excluded_tables || []).length">
                排除表：{{ (dmDetail.phases_json[ph].excluded_tables || []).join(', ') }}
              </div>
              <div class="text-muted-foreground">{{ dmDetail.phases_json[ph].message || '' }}</div>
            </template>
            <template v-else-if="ph === 'objects'">
              <template v-if="dmDetail.phases_json[ph].executed === false">
                <div class="text-muted-foreground">
                  {{ dmDetail.phases_json[ph].reason || dmDetail.phases_json[ph].error || '未启用' }}
                </div>
              </template>
              <template v-else>
                <div>
                  {{ dmDetail.phases_json[ph].summary || '' }}（同族直通={{
                    dmDetail.phases_json[ph].same_family ? '是' : '否'
                  }}，耗时 {{ dmDetail.phases_json[ph].duration_sec || 0 }}s）
                </div>
                <template
                  v-for="sec in ['views', 'sequences', 'comments', 'synonyms', 'packages', 'types']"
                  :key="sec"
                >
                  <div v-for="(it, ii) in objItems(dmDetail.phases_json[ph], sec)" :key="`${sec}-${ii}`">
                    {{ it.status === 'ok' ? '✅' : it.status === 'skipped' ? '⏭' : it.status === 'export' ? '📄' : '❌' }}
                    {{ sec.replace(/s$/, '') }} {{ it.object }}
                    <template v-if="it.error">：{{ String(it.error).slice(0, 90) }}</template>
                  </div>
                </template>
                <div v-if="dmDetail.phases_json[ph].note" class="text-muted-foreground">
                  {{ dmDetail.phases_json[ph].note }}
                </div>
                <div v-for="(r, ri) in objItems(dmDetail.phases_json[ph], 'routines')" :key="`r-${ri}`">
                  {{ r.status === 'ok' ? '✅' : '📄' }} 例程 {{ r.object }}（{{ r.kind }}）
                </div>
                <div
                  v-for="(r, ri) in objItems(dmDetail.phases_json[ph], 'routines_export')"
                  :key="`re-${ri}`"
                >
                  📄 导出待人工适配：{{ r.object }}（{{ r.kind }}）
                </div>
                <div
                  v-for="(r, ri) in objItems(dmDetail.phases_json[ph], 'objects_export')"
                  :key="`oe-${ri}`"
                >
                  📄 导出待人工适配：{{ r.object }}（{{ r.kind }}）
                </div>
              </template>
            </template>
            <template v-else-if="ph === 'verify'">
              <div>
                {{ dmDetail.phases_json[ph].message || '' }}（一致
                {{ dmDetail.phases_json[ph].tables_matched || 0 }}/{{
                  dmDetail.phases_json[ph].tables_total || 0
                }} 张）
              </div>
              <div v-for="(t, ti) in dmDetail.phases_json[ph].tables || []" :key="ti">
                {{ t.match ? '✅' : '❌' }} {{ t.table }}：源 {{ t.source_rows }} 行 / 目标
                {{ t.target_rows }} 行
              </div>
            </template>
          </div>
        </template>
      </template>
    </Modal>

    <!-- 新建迁移保护计划 -->
    <Modal
      v-model:open="mOpen"
      :confirm-loading="mSubmitting"
      ok-text="保存并触发"
      title="新建迁移保护计划"
      @ok="savePlan"
    >
      <div class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">关联备份任务（迁移源端生产库）*</div>
        <Select
          v-model:value="mForm.task_id"
          :options="tasks.map((t) => ({ label: `${t.name} (${t.db_type})`, value: t.id }))"
          class="w-full"
          placeholder="请选择备份任务"
        />
      </div>
      <div class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">触发阶段</div>
        <Select
          v-model:value="mForm.stage"
          :options="[
            { label: 'pre · 黄金回退点（全量备份）', value: 'pre' },
            { label: 'mid · 高频增量保护', value: 'mid' },
            { label: 'post · 重心切换 + 旧库保留', value: 'post' },
          ]"
          class="w-full"
        />
      </div>
      <div v-if="mForm.stage === 'post'" class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">旧系统备份保留天数（post 阶段生效）</div>
        <InputNumber v-model:value="mForm.old_retention_days" class="w-full" />
      </div>
      <div>
        <div class="mb-1 text-sm text-muted-foreground">备注</div>
        <Textarea
          v-model:value="mForm.note"
          :rows="2"
          placeholder="可填写迁移说明"
        />
      </div>
    </Modal>
  </PageContainer>
</template>
