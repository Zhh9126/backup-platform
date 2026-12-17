<script lang="ts" setup>
/**
 * 备份策略（旧 /protection）：分层分级保护策略 CRUD、调度预览、任务绑定。
 * 等级默认值与 core/policy.py DEFAULTS 对齐；保存后后端会级联下发到绑定任务。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRouter } from 'vue-router';

import {
  Alert,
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

import { policyApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import {
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { confirmAction } from '../shared/utils';

defineOptions({ name: 'AidbmProtectionPage' });

const router = useRouter();

interface LevelDefault {
  backup_strategy: Record<string, any>;
  link_strategy: Record<string, any>;
  retention: Record<string, any>;
  rpo: number;
  rto: number;
}

const LEVEL_DEFAULTS: Record<string, LevelDefault> = {
  core: {
    backup_strategy: {
      frequency: 'PT15M',
      incremental: true,
      mode: 'physical',
      parallel: 4,
      sync_mode: 'strong',
      type: 'full',
    },
    link_strategy: { consistency: 'strong', cross_site: true, replication: 'sync' },
    retention: {
      count: 200,
      days: 90,
      lifecycle: { l1_to_l2_days: 1, l2_to_l3_days: 7 },
    },
    rpo: 0,
    rto: 15,
  },
  general: {
    backup_strategy: {
      frequency: 'P1D',
      incremental: false,
      mode: 'logical',
      parallel: 1,
      sync_mode: 'async',
      type: 'full',
    },
    link_strategy: { consistency: 'eventual', cross_site: false, replication: 'async' },
    retention: {
      count: 50,
      days: 14,
      lifecycle: { l1_to_l2_days: 7, l2_to_l3_days: 30 },
    },
    rpo: 240,
    rto: 240,
  },
  important: {
    backup_strategy: {
      frequency: 'PT1H',
      incremental: true,
      mode: 'logical',
      parallel: 2,
      sync_mode: 'async',
      type: 'full',
    },
    link_strategy: { consistency: 'eventual', cross_site: true, replication: 'async' },
    retention: {
      count: 100,
      days: 30,
      lifecycle: { l1_to_l2_days: 3, l2_to_l3_days: 15 },
    },
    rpo: 15,
    rto: 60,
  },
};

const BIND_TYPE_CN: Record<string, string> = {
  dameng: '达梦',
  docker: 'Docker',
  file: '文件备份',
  highgo: '瀚高',
  k8s: 'Kubernetes',
  kingbase: '人大金仓',
  mariadb: 'MariaDB',
  mongodb: 'MongoDB',
  mysql: 'MySQL',
  neo4j: 'Neo4j',
  object_storage: '对象存储',
  oceanbase: 'OceanBase',
  opengauss: 'openGauss',
  oracle: 'Oracle',
  os: '操作系统',
  panwei: '磐维',
  postgresql: 'PostgreSQL',
  redis: 'Redis',
  sqlserver: 'SQL Server',
  synology: '群晖 NAS',
  tidb: 'TiDB',
  uxdb: '优炫',
  vm: '虚拟机',
};

const BIND_CATEGORIES = [
  { key: 'obj', label: '对象存储 / 容器', types: ['object_storage', 'docker', 'k8s'] },
  { key: 'file', label: '文件/NAS', types: ['file', 'synology'] },
  { key: 'vm', label: '虚拟机 / 操作系统', types: ['vm', 'os'] },
  {
    key: 'db',
    label: '数据库',
    types: [
      'mysql',
      'mariadb',
      'oracle',
      'postgresql',
      'kingbase',
      'opengauss',
      'panwei',
      'highgo',
      'uxdb',
      'dameng',
      'sqlserver',
      'redis',
      'mongodb',
      'neo4j',
      'tidb',
      'oceanbase',
    ],
  },
];

const loading = ref(false);
const policies = ref<any[]>([]);

// ---------------- 策略表单 ----------------
const modalOpen = ref(false);
const editingId = ref<null | number>(null);
const saving = ref(false);
const formError = ref('');
const previewText = ref('填写后点「预览生效效果」查看摘要与下次执行时间');

const form = reactive({
  backupMode: '',
  enabled: true,
  fullCron: '',
  fullDays: [6] as number[],
  fullTime: '02:00',
  fullType: 'week',
  level: 'general',
  linkStrategy: '',
  name: '',
  retCount: 50,
  retDays: 14,
  retLock: 0,
  rpo: 240,
  rto: 240,
  schedCron: '',
  schedIntervalUnit: 'days',
  schedIntervalValue: 1,
  schedMode: 'full_only',
  schedType: 'interval',
});

// ---------------- 绑定任务 ----------------
const bindOpen = ref(false);
const bindPolicy = ref<any>(null);
const bindSaving = ref(false);
const bindTasks = ref<any[]>([]);
const bindChecked = ref<Set<number>>(new Set());
const bindTypeFilter = ref('');
const bindHint = ref('');
const bindTypeOptions = ref<Array<{ count: number; key: string; label: string }>>([]);
const bindStats = ref('');

const levelLabels: Record<string, string> = {
  core: '核心',
  general: '一般',
  important: '重要',
};
const levelColors: Record<string, string> = {
  core: 'success',
  general: 'default',
  important: 'warning',
};

function rpoText(value: any): string {
  const min = Number(value) || 0;
  return min === 0 ? '近实时 (0 分)' : `${min} 分钟`;
}
function rtoText(value: any): string {
  const min = Number(value) || 0;
  if (min === 0) return '—';
  if (min >= 60) return `${min / 60} 小时`;
  return `${min} 分钟`;
}
function backupModeText(strategy: any): string {
  if (!strategy || typeof strategy !== 'object') return '—';
  const parts: string[] = [];
  if (strategy.mode) parts.push(strategy.mode === 'physical' ? '物理' : '逻辑');
  if (strategy.type) parts.push(strategy.type);
  return parts.join(' · ') || '—';
}

function collectSchedule() {
  const unit = form.schedIntervalUnit;
  const mult = unit === 'days' ? 1440 : unit === 'hours' ? 60 : 1;
  const val = Number(form.schedIntervalValue) || 1;
  return {
    backup_mode: form.backupMode,
    cron_expr: form.schedCron.trim(),
    enabled: true,
    full_cron_expr: form.fullCron.trim(),
    full_days: [...form.fullDays],
    full_mode: form.schedMode,
    full_time: form.fullTime || '02:00',
    full_type: form.fullType,
    interval_minutes: Math.max(1, Math.round(val * mult)),
    type: form.schedType,
  };
}
function collectRetention() {
  return {
    count: Number(form.retCount) || 0,
    days: Number(form.retDays) || 0,
    lock_days: Number(form.retLock) || 0,
  };
}
function applyScheduleToForm(bs: any) {
  const b = bs || {};
  form.schedMode = b.full_mode === 'mixed' ? 'mixed' : 'full_only';
  form.schedType = b.type === 'cron' ? 'cron' : 'interval';
  form.schedCron = b.cron_expr || '';
  const mins = Number(b.interval_minutes || 1440);
  let unit = 'minutes';
  let val = mins;
  if (mins % 1440 === 0) {
    unit = 'days';
    val = mins / 1440;
  } else if (mins % 60 === 0) {
    unit = 'hours';
    val = mins / 60;
  }
  form.schedIntervalUnit = unit;
  form.schedIntervalValue = val;
  form.fullType = b.full_type === 'cron' ? 'cron' : 'week';
  const days = b.full_days && b.full_days.length ? b.full_days.map(Number) : [6];
  form.fullDays = days;
  form.fullTime = b.full_time || '02:00';
  form.fullCron = b.full_cron_expr || '';
  form.backupMode = b.backup_mode || '';
}

async function load() {
  loading.value = true;
  try {
    const res: any = await policyApi.list();
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '加载策略失败'));
      policies.value = [];
    } else {
      policies.value = Array.isArray(res) ? res : [];
    }
  } finally {
    loading.value = false;
  }
}

function openCreate() {
  editingId.value = null;
  formError.value = '';
  form.name = '';
  form.level = 'general';
  form.rpo = 240;
  form.rto = 240;
  form.linkStrategy = '';
  form.retDays = 14;
  form.retCount = 50;
  form.retLock = 0;
  form.enabled = true;
  applyScheduleToForm({ full_mode: 'full_only', interval_minutes: 1440, type: 'interval' });
  previewText.value = '填写后点「预览生效效果」查看摘要与下次执行时间';
  modalOpen.value = true;
}

function onLevelChange() {
  const d = LEVEL_DEFAULTS[form.level] || LEVEL_DEFAULTS.general!;
  form.rpo = d.rpo;
  form.rto = d.rto;
}

function fillPolicyDefaults() {
  const d = LEVEL_DEFAULTS[form.level] || LEVEL_DEFAULTS.general!;
  form.rpo = d.rpo;
  form.rto = d.rto;
  if (d.backup_strategy) applyScheduleToForm(d.backup_strategy);
  form.linkStrategy = JSON.stringify(d.link_strategy, null, 2);
  form.retDays = d.retention.days || 0;
  form.retCount = d.retention.count || 0;
  if (!d.retention.lock_days) form.retLock = 0;
}

async function previewPolicy() {
  try {
    const pv: any = await policyApi.preview({
      backup_strategy: collectSchedule(),
      retention: collectRetention(),
    });
    if (isApiError(pv)) {
      formError.value = getApiErrorText(pv, '预览失败');
      return;
    }
    let text = `${pv?.summary || ''}`;
    if (pv?.next_runs?.length) {
      text += `\n下次执行：${(pv.next_runs || []).join(' / ')}`;
    }
    const f = pv?.task_fields || {};
    const bits: string[] = [];
    if (f.schedule_type) {
      bits.push(
        `主调度 ${f.schedule_type === 'cron' ? f.cron_expr : `${f.interval_minutes} 分钟`}`,
      );
    }
    if (f.mixed_backup) {
      bits.push(
        `组合备份开启（全量 ${f.full_schedule_days ? `周${f.full_schedule_days}` : f.full_schedule_expr}）`,
      );
    }
    if (f.retention_days) bits.push(`保留 ${f.retention_days} 天`);
    if (f.retention_count) bits.push(`${f.retention_count} 份`);
    if (bits.length) text += `\n下发到任务：${bits.join(' · ')}`;
    previewText.value = text;
    formError.value = '';
  } catch (error) {
    formError.value = `预览失败: ${getErrorMessage(error)}`;
  }
}

async function savePolicy() {
  const name = form.name.trim();
  if (!name) {
    formError.value = '策略名称为必填';
    return;
  }
  const payload: Record<string, any> = {
    backup_strategy: collectSchedule(),
    enabled: form.enabled ? 1 : 0,
    level: form.level,
    name,
    retention: collectRetention(),
    rpo_target_min: Number(form.rpo) || 0,
    rto_target_min: Number(form.rto) || 0,
  };
  const rawLink = form.linkStrategy.trim();
  if (rawLink) {
    try {
      payload.link_strategy = JSON.parse(rawLink);
    } catch (error: any) {
      formError.value = `容灾链路策略不是合法 JSON: ${error?.message ?? ''}`;
      return;
    }
  }
  saving.value = true;
  try {
    let resp: any;
    if (editingId.value) {
      resp = await policyApi.update(editingId.value, payload);
      if (!isApiError(resp)) message.success('策略已更新');
    } else {
      resp = await policyApi.create(payload);
      if (!isApiError(resp)) message.success('策略已创建');
    }
    if (isApiError(resp)) {
      formError.value = getApiErrorText(resp, '保存失败');
      return;
    }
    const n = resp?.sync?.updated || 0;
    if (n) message.info(`已同步 ${n} 个绑定任务的调度与保留`);
    modalOpen.value = false;
    await load();
  } catch (error) {
    formError.value = getErrorMessage(error);
  } finally {
    saving.value = false;
  }
}

async function editPolicy(id: number) {
  try {
    const p: any = await policyApi.get(id);
    if (isApiError(p)) {
      message.error(getApiErrorText(p, '读取策略失败'));
      return;
    }
    editingId.value = id;
    form.name = p.name || '';
    form.level = p.level || 'general';
    form.rpo = p.rpo_target_min ?? 0;
    form.rto = p.rto_target_min ?? 0;
    applyScheduleToForm(p.backup_strategy || {});
    form.linkStrategy = p.link_strategy ? JSON.stringify(p.link_strategy, null, 2) : '';
    const r = p.retention || {};
    form.retDays = r.days || 0;
    form.retCount = r.count || 0;
    form.retLock = r.lock_days || 0;
    form.enabled = Boolean(p.enabled);
    formError.value = '';
    modalOpen.value = true;
    await previewPolicy();
  } catch {
    /* 请求层已提示 */
  }
}

async function deletePolicy(row: any) {
  const ok = await confirmAction({
    content: '确定删除该策略？关联任务将自动解绑（保护列清空），此操作不可恢复。',
    danger: true,
    title: '删除保护策略',
  });
  if (!ok) return;
  try {
    await policyApi.remove(row.id);
    message.success('策略已删除');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 绑定 ----------------
function bindCategory(dbType: any): { key: string; label: string } {
  const t = String(dbType || '').toLowerCase();
  for (const c of BIND_CATEGORIES) {
    if (c.types.includes(t)) return c;
  }
  return { key: 'other', label: '其它类型' };
}

const bindGroups = computed(() => {
  const flt = bindTypeFilter.value;
  const rows = bindTasks.value.filter(
    (t) => !flt || String(t.db_type || '').toLowerCase() === flt,
  );
  const groups: Record<string, { items: any[]; label: string }> = {};
  for (const t of rows) {
    const c = bindCategory(t.db_type);
    if (!groups[c.key]) groups[c.key] = { items: [], label: c.label };
    groups[c.key]!.items.push(t);
  }
  const order = ['obj', 'file', 'vm', 'db', 'other'];
  return order
    .filter((k) => groups[k])
    .map((k) => ({ items: groups[k]!.items, key: k, label: groups[k]!.label }));
});

function updateBindStats() {
  const cats: Record<string, number> = {};
  for (const t of bindTasks.value) {
    const c = bindCategory(t.db_type).key;
    cats[c] = (cats[c] || 0) + 1;
  }
  bindStats.value =
    `共 ${bindTasks.value.length} 个任务可绑定（已勾选 ${bindChecked.value.size} 个）：` +
    `对象存储/容器 ${cats.obj || 0} · 文件/NAS ${cats.file || 0} · 虚拟机/OS ${cats.vm || 0} · 数据库 ${cats.db || 0}` +
    (cats.other ? ` · 其它 ${cats.other}` : '');
}

function onBindToggle(taskId: number, checked: boolean) {
  const next = new Set(bindChecked.value);
  if (checked) next.add(Number(taskId));
  else next.delete(Number(taskId));
  bindChecked.value = next;
  updateBindStats();
}

async function openBindModal(row: any) {
  try {
    const [policy, tasksRes]: any[] = await Promise.all([
      policyApi.get(row.id),
      policyApi.tasks(),
    ]);
    if (isApiError(policy)) {
      message.error(getApiErrorText(policy, '读取策略失败'));
      return;
    }
    const boundIds = new Set<number>(
      (policy?.bound_tasks || []).map((t: any) => Number(t.id)),
    );
    const taskList = Array.isArray(tasksRes)
      ? tasksRes
      : Array.isArray(tasksRes?.items)
        ? tasksRes.items
        : [];
    bindPolicy.value = policy;
    bindTasks.value = taskList;
    bindChecked.value = boundIds;
    bindTypeFilter.value = '';
    bindHint.value = `勾选要绑定到「${policy.name}」的备份任务（数据库 / 文件 / 对象存储 / 容器 / 虚拟机 / 操作系统 全部类型）：`;
    const counts: Record<string, number> = {};
    for (const t of taskList) {
      const k = String(t.db_type || '').toLowerCase();
      counts[k] = (counts[k] || 0) + 1;
    }
    bindTypeOptions.value = Object.keys(counts)
      .sort((a, b) => (counts[b] || 0) - (counts[a] || 0))
      .map((k) => ({
        count: counts[k] || 0,
        key: k,
        label: BIND_TYPE_CN[k] || k,
      }));
    updateBindStats();
    bindOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

function toggleBindAll(checked: boolean) {
  const next = new Set(bindChecked.value);
  const flt = bindTypeFilter.value;
  for (const t of bindTasks.value) {
    if (!flt || String(t.db_type || '').toLowerCase() === flt) {
      if (checked) next.add(Number(t.id));
      else next.delete(Number(t.id));
    }
  }
  bindChecked.value = next;
  updateBindStats();
}

async function saveBind() {
  const policyId = bindPolicy.value?.id;
  if (!policyId) return;
  bindSaving.value = true;
  try {
    const latest: any = await policyApi.get(policyId);
    const prevBound = new Set<number>(
      (latest?.bound_tasks || []).map((t: any) => Number(t.id)),
    );
    const checked = Array.from(bindChecked.value);
    const checkedSet = new Set<number>(checked);
    const toUnbind: number[] = [];
    for (const id of prevBound) {
      if (!checkedSet.has(id)) toUnbind.push(id);
    }
    if (checked.length) {
      await policyApi.bind(policyId, { task_ids: checked });
    }
    if (toUnbind.length) {
      await policyApi.unbind(policyId, { task_ids: toUnbind });
    }
    message.success('绑定已保存');
    bindOpen.value = false;
    await load();
  } catch {
    /* 请求层已提示 */
  } finally {
    bindSaving.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <PageContainer
    subtitle="分层分级数据保护：核心（近实时）/ 重要（分钟级）/ 一般（小时级）RPO-RTO SLA"
    title="保护策略"
  >
    <template #extra>
      <div class="flex items-center gap-2">
        <Button type="primary" @click="openCreate">新建策略</Button>
        <Button :loading="loading" @click="load">刷新</Button>
      </div>
    </template>

    <div class="mb-3 text-sm text-gray-500">
      策略绑定到任务后，其等级 / 适配层 / RPO / RTO 自动写入任务。
    </div>

    <div v-if="!loading && !policies.length" class="rounded-lg border border-dashed p-10 text-center">
      <div class="mb-2 text-base font-medium">还没有任何保护策略</div>
      <p class="mb-4 text-sm text-gray-500">
        保护策略定义不同业务等级的数据保护强度（RPO/RTO）、备份方式与复制链路。<br />
        建议先创建「核心 / 重要 / 一般」三级策略，再绑定到相应任务。
      </p>
      <Button type="primary" @click="openCreate">立即创建第一个保护策略</Button>
    </div>

    <div v-else class="overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="border-b border-gray-200 text-left text-gray-500 dark:border-gray-700">
            <th class="py-2 pr-3 font-medium">#</th>
            <th class="py-2 pr-3 font-medium">策略名称</th>
            <th class="py-2 pr-3 font-medium">保护等级</th>
            <th class="py-2 pr-3 font-medium">RPO 目标</th>
            <th class="py-2 pr-3 font-medium">RTO 目标</th>
            <th class="py-2 pr-3 font-medium">调度与频次</th>
            <th class="py-2 pr-3 font-medium">状态</th>
            <th class="py-2 pr-3 font-medium">已绑定任务</th>
            <th class="py-2 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading">
            <td class="py-6 text-center text-gray-400" colspan="9">加载中…</td>
          </tr>
          <tr v-else-if="!policies.length">
            <td class="py-6 text-center text-gray-400" colspan="9">暂无保护策略</td>
          </tr>
          <tr
            v-for="p in policies"
            :key="p.id"
            class="border-b border-gray-100 dark:border-gray-800"
          >
            <td class="py-2 pr-3">{{ p.id }}</td>
            <td class="py-2 pr-3">{{ p.name }}</td>
            <td class="py-2 pr-3">
              <Tag :color="levelColors[p.level] || 'default'">
                {{ levelLabels[p.level] || p.level }}
              </Tag>
            </td>
            <td class="py-2 pr-3">{{ rpoText(p.rpo_target_min) }}</td>
            <td class="py-2 pr-3">{{ rtoText(p.rto_target_min) }}</td>
            <td
              class="py-2 pr-3 text-xs"
              :title="(p.next_runs || []).join(' / ')"
            >
              {{ p.schedule_summary || backupModeText(p.backup_strategy) }}
            </td>
            <td class="py-2 pr-3">
              <Tag :color="p.enabled ? 'success' : 'default'">
                {{ p.enabled ? '已启用' : '已停用' }}
              </Tag>
            </td>
            <td class="py-2 pr-3">{{ p.bound_task_count || 0 }} 个</td>
            <td class="whitespace-nowrap py-2 text-right">
              <Button
                class="mr-1"
                size="small"
                @click="router.push({ path: '/records', query: { policy_id: p.id } })"
              >
                备份记录
              </Button>
              <Button class="mr-1" size="small" @click="editPolicy(p.id)">编辑</Button>
              <Button class="mr-1" size="small" @click="openBindModal(p)">绑定</Button>
              <Button danger size="small" @click="deletePolicy(p)">删除</Button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 新建 / 编辑策略 -->
    <Modal
      v-model:open="modalOpen"
      :confirm-loading="saving"
      :title="editingId ? '编辑保护策略' : '新建保护策略'"
      cancel-text="取消"
      ok-text="保存"
      width="860px"
      @ok="savePolicy"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div class="md:col-span-1">
          <div class="mb-1 text-sm">策略名称 *</div>
          <Input v-model:value="form.name" placeholder="如 核心交易库保护策略" />
        </div>
        <div>
          <div class="mb-1 text-sm">保护等级 *</div>
          <Select v-model:value="form.level" class="w-full" @change="onLevelChange">
            <SelectOption value="core">核心（近实时 RPO≈0）</SelectOption>
            <SelectOption value="important">重要（分钟级 RPO）</SelectOption>
            <SelectOption value="general">一般（小时级 RPO）</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">RPO 目标（分钟）</div>
          <InputNumber v-model:value="form.rpo" :min="0" class="w-full" />
          <div class="text-xs text-gray-500">0 表示近实时（强同步 / 准同步）。</div>
        </div>
        <div>
          <div class="mb-1 text-sm">RTO 目标（分钟）</div>
          <InputNumber v-model:value="form.rto" :min="0" class="w-full" />
        </div>
      </div>

      <div class="my-3 border-t pt-3">
        <div class="mb-2 flex items-center justify-between">
          <div class="text-sm font-medium">备份频次与周期（绑定任务后由策略托管）</div>
          <Button size="small" @click="fillPolicyDefaults">按等级填充默认</Button>
        </div>
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div>
            <div class="mb-1 text-sm">调度模式</div>
            <Select v-model:value="form.schedMode" class="w-full">
              <SelectOption value="full_only">单一周期（每次都是全量）</SelectOption>
              <SelectOption value="mixed">组合策略（增量节奏 + 周期全量）</SelectOption>
            </Select>
          </div>
          <div>
            <div class="mb-1 text-sm">主调度方式</div>
            <Select v-model:value="form.schedType" class="w-full">
              <SelectOption value="interval">按间隔（每 N 小时/天）</SelectOption>
              <SelectOption value="cron">按 cron 表达式</SelectOption>
            </Select>
          </div>
          <div v-if="form.schedType === 'interval'">
            <div class="mb-1 text-sm">执行间隔</div>
            <div class="flex gap-2">
              <InputNumber v-model:value="form.schedIntervalValue" :min="1" class="w-32" />
              <Select v-model:value="form.schedIntervalUnit" class="flex-1">
                <SelectOption value="minutes">分钟</SelectOption>
                <SelectOption value="hours">小时</SelectOption>
                <SelectOption value="days">天</SelectOption>
              </Select>
            </div>
          </div>
          <div v-else>
            <div class="mb-1 text-sm">cron 表达式</div>
            <Input v-model:value="form.schedCron" placeholder="0 2 * * *" />
            <div class="text-xs text-gray-500">分 时 日 月 周，例如 0 2 * * * 每天 02:00。</div>
          </div>
          <div class="md:col-span-2">
            <div class="mb-1 text-sm">全量周期</div>
            <div class="flex flex-wrap items-start gap-3">
              <Select v-model:value="form.fullType" class="w-28">
                <SelectOption value="week">按周</SelectOption>
                <SelectOption value="cron">按 cron</SelectOption>
              </Select>
              <template v-if="form.fullType === 'week'">
                <CheckboxGroup v-model:value="form.fullDays">
                  <Checkbox :value="0">周一</Checkbox>
                  <Checkbox :value="1">周二</Checkbox>
                  <Checkbox :value="2">周三</Checkbox>
                  <Checkbox :value="3">周四</Checkbox>
                  <Checkbox :value="4">周五</Checkbox>
                  <Checkbox :value="5">周六</Checkbox>
                  <Checkbox :value="6">周日</Checkbox>
                </CheckboxGroup>
                <Input v-model:value="form.fullTime" class="w-28" type="time" />
              </template>
              <Input
                v-else
                v-model:value="form.fullCron"
                class="w-64"
                placeholder="0 2 * * 0"
              />
            </div>
          </div>
          <div>
            <div class="mb-1 text-sm">保留天数</div>
            <InputNumber v-model:value="form.retDays" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">保留份数</div>
            <InputNumber v-model:value="form.retCount" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">锁定天数（不可删）</div>
            <InputNumber v-model:value="form.retLock" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">备份模式（空=随任务）</div>
            <Select v-model:value="form.backupMode" class="w-full">
              <SelectOption value="">随任务既有设置</SelectOption>
              <SelectOption value="logical">逻辑备份</SelectOption>
              <SelectOption value="physical">物理备份</SelectOption>
            </Select>
          </div>
        </div>
      </div>

      <Alert class="mb-2" :message="previewText" show-icon type="info" />
      <Button class="mb-3" size="small" @click="previewPolicy">预览生效效果</Button>

      <div class="mb-1 text-sm">高级：容灾链路策略（JSON）</div>
      <Textarea
        v-model:value="form.linkStrategy"
        :rows="3"
        placeholder='{"replication":"async","cross_site":false,"consistency":"eventual"}'
      />
      <div class="mt-3">
        <Checkbox v-model:checked="form.enabled">启用策略</Checkbox>
      </div>
      <Alert
        v-if="formError"
        :message="formError"
        class="mt-2"
        show-icon
        type="error"
      />
    </Modal>

    <!-- 绑定任务 -->
    <Modal
      v-model:open="bindOpen"
      :confirm-loading="bindSaving"
      title="绑定任务到策略"
      cancel-text="取消"
      ok-text="保存绑定"
      width="760px"
      @ok="saveBind"
    >
      <div class="mb-2 text-xs text-gray-500">{{ bindHint }}</div>
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div class="text-xs text-gray-500">{{ bindStats }}</div>
        <div class="flex items-center gap-2">
          <Select v-model:value="bindTypeFilter" class="w-48">
            <SelectOption value="">
              全部备份类型（{{ bindTasks.length }}）
            </SelectOption>
            <SelectOption v-for="o in bindTypeOptions" :key="o.key" :value="o.key">
              {{ o.label }}（{{ o.count }}）
            </SelectOption>
          </Select>
          <Checkbox @update:checked="(v: any) => toggleBindAll(Boolean(v))">
            全选当前筛选
          </Checkbox>
        </div>
      </div>
      <div class="max-h-[50vh] overflow-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="w-10 py-1"></th>
              <th class="py-1 pr-2">任务</th>
              <th class="py-1 pr-2">类型</th>
              <th class="py-1 pr-2">当前策略</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!bindGroups.length">
              <td class="py-4 text-center text-gray-400" colspan="4">
                {{ bindTypeFilter ? '该类型下暂无备份任务' : '暂无备份任务' }}
              </td>
            </tr>
            <template v-for="g in bindGroups" :key="g.key">
              <tr>
                <td class="py-2 text-xs font-semibold text-gray-500" colspan="4">
                  {{ g.label }}（{{ g.items.length }}）
                </td>
              </tr>
              <tr
                v-for="t in g.items"
                :key="t.id"
                class="border-t border-gray-100 dark:border-gray-800"
              >
                <td class="py-1">
                  <Checkbox
                    :checked="bindChecked.has(Number(t.id))"
                    @update:checked="(v: any) => onBindToggle(t.id, Boolean(v))"
                  />
                </td>
                <td class="py-1 pr-2">{{ t.name }}</td>
                <td class="py-1 pr-2">
                  <Tag>{{ BIND_TYPE_CN[String(t.db_type || '').toLowerCase()] || t.db_type }}</Tag>
                </td>
                <td class="py-1 pr-2">
                  <template v-if="t.policy_id">
                    <Tag :color="Number(t.policy_id) === Number(bindPolicy?.id) ? 'success' : 'default'">
                      {{ Number(t.policy_id) === Number(bindPolicy?.id) ? '本策略' : '其他' }}
                    </Tag>
                  </template>
                  <span v-else class="text-xs text-gray-400">未绑定</span>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
    </Modal>
  </PageContainer>
</template>
