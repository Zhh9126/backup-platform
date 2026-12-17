<script lang="ts" setup>
/**
 * /drills — 容灾演练：演练列表 / RTO-RPO 趋势与评分基线 / 季度排程 / 新建演练 /
 * 演练报告 / 净室沙箱能力。30s 自动刷新列表。深链 ?drill_id=<id> 直接打开报告。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRoute } from 'vue-router';

import {
  Alert,
  Button,
  Checkbox,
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
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { shortDuration, tablePagination, useAutoRefresh } from '../_shared';

defineOptions({ name: 'AidbmDrDrills' });

const route = useRoute();

const tasks = ref<any[]>([]);
const drillLinks = ref<any[]>([]);
const hosts = ref<any[]>([]);
const drills = ref<any[]>([]);
const loading = ref(false);
const page = ref(1);
const sandbox = ref<any>(null);
const sandboxError = ref('');

const taskMap = computed(() => {
  const m: Record<string, string> = {};
  for (const t of tasks.value) m[String(t.id)] = t.name;
  return m;
});
const taskOptions = computed(() =>
  tasks.value.map((t) => ({ label: `${t.name} (${t.db_type})`, value: t.id })),
);

const TYPE_LABELS: Record<string, string> = {
  full_recovery: '全量检查',
  partial: '对象级',
  real_restore: '真实恢复',
  switch: '容灾切换',
  table_recovery: '单表',
};
const DRILL_TYPES = [
  { label: '真实恢复演练（真恢复到临时库+数据校验+自动销毁）', value: 'real_restore' },
  { label: '容灾切换演练（真切换 + 写入探针 + 自动回切）', value: 'switch' },
  { label: '全量恢复演练（元数据检查）', value: 'full_recovery' },
  { label: '对象级恢复演练', value: 'partial' },
  { label: '单表恢复演练', value: 'table_recovery' },
];

const columns: any[] = [
  { title: '#', key: 'idx', width: 52 },
  { title: '名称', dataIndex: 'name', key: 'name', width: 160 },
  { title: '任务', key: 'task', width: 130 },
  { title: '演练类型', key: 'drill_type', width: 100 },
  { title: '状态', key: 'status', width: 90 },
  { title: '评分', key: 'score', width: 70 },
  { title: 'RTO', key: 'rto', width: 80 },
  { title: 'RPO', key: 'rpo', width: 80 },
  { title: '完成时间', key: 'finished_at', width: 150 },
  { title: '操作', key: 'actions', width: 200, fixed: 'right' },
];
const pagination = computed(() => ({
  ...tablePagination(10),
  current: page.value,
  total: drills.value.length,
  onChange: (p: number) => {
    page.value = p;
  },
}));

function scoreMeta(score: any): [string, string] | null {
  const s = Number(score);
  if (!Number.isFinite(s) || s <= 0) return null;
  if (s >= 90) return ['success', String(s)];
  if (s >= 60) return ['warning', String(s)];
  return ['error', String(s)];
}
function drillStatus(s: string): [string, string] {
  const m: Record<string, [string, string]> = {
    failed: ['error', '失败'],
    running: ['processing', '进行中'],
    success: ['success', '成功'],
    pending: ['warning', '待执行'],
  };
  return m[s] || ['default', s || '-'];
}

async function loadDrills() {
  loading.value = true;
  try {
    drills.value = asList(await drApi.listDrills());
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    loading.value = false;
  }
}

// ---------------- 新建演练 ----------------
const drillModalOpen = ref(false);
const drillSaving = ref(false);
const drillForm = reactive({
  drill_link_id: undefined as number | undefined,
  drill_name: '',
  drill_notes: '',
  drill_scheduled: '',
  drill_target_host: undefined as number | undefined,
  drill_task_id: undefined as number | undefined,
  drill_type: 'full_recovery',
});
const isSwitchType = computed(() => drillForm.drill_type === 'switch');
const isRealType = computed(() => drillForm.drill_type === 'real_restore');
const usableLinks = computed(() =>
  drillLinks.value.filter((l) => l.has_failover_config),
);
const usableHosts = computed(() => hosts.value.filter((h) => !h.protected));

function openNewDrill() {
  drillForm.drill_name = '';
  drillForm.drill_type = 'full_recovery';
  drillForm.drill_scheduled = '';
  drillForm.drill_notes = '';
  drillForm.drill_link_id = undefined;
  drillForm.drill_task_id = undefined;
  drillForm.drill_target_host = undefined;
  drillModalOpen.value = true;
}
async function saveDrill() {
  if (!drillForm.drill_name.trim()) return message.warning('请输入演练名称');
  const data: Record<string, any> = {
    drill_type: drillForm.drill_type,
    name: drillForm.drill_name,
    notes: drillForm.drill_notes,
    scheduled_at: drillForm.drill_scheduled || null,
  };
  if (isSwitchType.value) {
    const lid = Number(drillForm.drill_link_id) || 0;
    if (!lid) return message.warning('请选择容灾链路（需已配置主备连接）');
    data.link_id = lid;
    data.task_id = null;
  } else {
    data.task_id = Number(drillForm.drill_task_id) || null;
    if (isRealType.value && drillForm.drill_target_host) {
      data.scenario = { target_host_id: Number(drillForm.drill_target_host) };
    }
  }
  drillSaving.value = true;
  try {
    const r: any = await drApi.createDrill(data);
    if (isApiError(r)) return message.error(getApiErrorText(r));
    message.success(`已创建演练 ${r?.id ?? ''}`);
    drillModalOpen.value = false;
    await loadDrills();
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    drillSaving.value = false;
  }
}
async function runDrill(id: number) {
  try {
    const r = await drApi.runDrill(id);
    if (isApiError(r)) return message.error(getApiErrorText(r));
    message.success('演练已启动');
    await loadDrills();
    setTimeout(() => void loadDrills(), 2000);
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
function delDrill(id: number) {
  Modal.confirm({
    content: '确认删除该演练及其报告？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const r = await drApi.deleteDrill(id);
        if (isApiError(r)) return message.error(getApiErrorText(r));
        message.success('已删除');
        await loadDrills();
      } catch (e) {
        message.error(getErrorMessage(e));
      }
    },
    title: '删除演练',
  });
}

// ---------------- 演练报告 ----------------
const reportOpen = ref(false);
const reportText = ref('');
const reportLoading = ref(false);
async function viewDrillReport(id: number) {
  reportOpen.value = true;
  reportLoading.value = true;
  reportText.value = '';
  try {
    const d: any = await drApi.getDrill(id);
    let report: any = null;
    if (d?.report) {
      try {
        report = typeof d.report === 'string' ? JSON.parse(d.report) : d.report;
      } catch {
        report = null;
      }
    }
    if (report) {
      reportText.value = [
        `得分：${report.score}/100 | RTO：${report.rto_sec || 0}s | RPO：${report.rpo_sec || 0}s`,
        `备份数：${report.backup_count ?? 0}（仿真 ${report.simulated_count ?? 0}）`,
        `问题：${(report.issues || []).join(' | ') || '无'}`,
        `建议：${report.recommendation || '无'}`,
      ].join('\n');
    } else {
      reportText.value = d?.issues_found || d?.report || d?.notes || '暂无演练报告';
    }
  } catch (e) {
    reportText.value = `读取失败：${getErrorMessage(e)}`;
  } finally {
    reportLoading.value = false;
  }
}

// ---------------- 趋势 ----------------
const trendTaskId = ref<number | undefined>(undefined);
const trendDays = ref(90);
const trendData = ref<any>({ points: [], summary: {} });
const trendLoading = ref(false);
const trendShape = computed(() => {
  const pts: any[] = trendData.value?.points || [];
  if (!pts.length) return null;
  const W = 680;
  const H = 240;
  const padL = 44;
  const padR = 16;
  const padT = 14;
  const padB = 26;
  const innerW = W - padL - padR;
  const innerH = H - padT - padB;
  const maxV = Math.max(1, ...pts.map((p) => Math.max(Number(p.rto || 0), Number(p.rpo || 0))));
  const n = pts.length;
  const x = (i: number) => padL + (n === 1 ? innerW / 2 : (innerW * i) / (n - 1));
  const y = (v: any) => padT + innerH * (1 - (Number(v) || 0) / maxV);
  const line = (key: string) =>
    pts.map((p, i) => `${x(i).toFixed(1)},${y(p[key]).toFixed(1)}`).join(' ');
  return {
    H,
    W,
    dots: pts.map((p, i) => ({
      rpo: { x: x(i), y: y(p.rpo) },
      rto: { x: x(i), y: y(p.rto) },
    })),
    innerH,
    maxLabel: shortDuration(maxV),
    maxV,
    padL,
    padR,
    padT,
    rpoPts: line('rpo'),
    rtoPts: line('rto'),
  };
});
const trendSummaryText = computed(() => {
  const s = trendData.value?.summary || {};
  return `样本 ${s.count || 0} 次 · 平均 RTO ${shortDuration(s.avg_rto)} · 平均 RPO ${shortDuration(
    s.avg_rpo,
  )} · 平均评分 ${s.avg_score != null ? s.avg_score : '-'}`;
});
async function loadTrend() {
  trendLoading.value = true;
  try {
    const d: any = await drApi.getDrillTrend({
      days: trendDays.value,
      ...(trendTaskId.value ? { task_id: trendTaskId.value } : {}),
    });
    trendData.value = d || { points: [], summary: {} };
  } catch (e) {
    message.error(getErrorMessage(e, '加载趋势失败'));
  } finally {
    trendLoading.value = false;
  }
}

// ---------------- 基线 ----------------
const baselineTaskId = ref<number | undefined>(undefined);
const baseline = ref<any>(null);
const baselineError = ref('');
async function loadBaseline() {
  if (!baselineTaskId.value) {
    baseline.value = null;
    return;
  }
  baselineError.value = '';
  try {
    const d: any = await drApi.getDrillBaseline(baselineTaskId.value);
    if (!d?.ok) {
      baseline.value = null;
      baselineError.value = d?.error || '无数据';
      return;
    }
    baseline.value = d;
  } catch (e) {
    baseline.value = null;
    baselineError.value = getErrorMessage(e, '加载失败');
  }
}
function verdictTag(v: string): [string, string] {
  if (v === '达标' || v === '达标(近实时)') return ['success', '达标'];
  if (v === '超标') return ['error', '超标'];
  return ['default', '无数据'];
}

// ---------------- 排程 ----------------
const schedule = reactive<any>({
  enabled: false,
  frequency: 'quarterly',
  next_run: '',
  real_mode: false,
  target_task_ids: [],
});
const scheduleSaving = ref(false);
const scheduleRunning = ref(false);
async function loadSchedule() {
  try {
    const d: any = await drApi.getDrillSchedule();
    schedule.enabled = !!d?.enabled;
    schedule.frequency = d?.frequency || 'quarterly';
    schedule.real_mode = !!d?.real_mode;
    schedule.next_run = d?.next_run || '';
    schedule.target_task_ids = Array.isArray(d?.target_task_ids)
      ? d.target_task_ids.map((x: any) => Number(x))
      : [];
  } catch (e) {
    message.error(getErrorMessage(e, '加载排程失败'));
  }
}
async function saveSchedule() {
  scheduleSaving.value = true;
  try {
    const r: any = await drApi.saveDrillSchedule({
      enabled: !!schedule.enabled,
      frequency: schedule.frequency,
      real_mode: !!schedule.real_mode,
      target_task_ids: schedule.target_task_ids || [],
    });
    if (isApiError(r)) return message.error(getApiErrorText(r));
    message.success(`排程已保存${r?.config?.enabled ? '（已启用）' : '（未启用）'}`);
    await loadSchedule();
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    scheduleSaving.value = false;
  }
}
async function runScheduleNow() {
  scheduleRunning.value = true;
  try {
    const r: any = await drApi.runDrillSchedule();
    if (isApiError(r)) return message.error(getApiErrorText(r));
    message.success(`已触发排程演练，执行 ${r?.count || 0} 个`);
    await Promise.all([loadDrills(), loadTrend(), loadBaseline()]);
  } catch (e) {
    message.error(getErrorMessage(e, '执行失败'));
  } finally {
    scheduleRunning.value = false;
  }
}

useAutoRefresh(() => loadDrills(), 30_000);

onMounted(async () => {
  const [t, l, h, sb] = await Promise.all([
    drApi.listTasks().catch(() => []),
    drApi.listDrSwitchLinks().catch(() => ({ links: [] })),
    drApi.listHosts().catch(() => []),
    drApi.getSandboxCapability().catch(() => null),
  ]);
  tasks.value = asList(t);
  drillLinks.value = (l as any)?.links || [];
  hosts.value = asList(h);
  sandbox.value = sb;
  if (!sb) sandboxError.value = '探测失败';
  await loadDrills();
  await Promise.all([loadTrend(), loadSchedule()]);
  if (tasks.value.length > 0) {
    baselineTaskId.value = tasks.value[0]!.id;
    await loadBaseline();
  }
  const did = Number(route.query.drill_id || 0);
  if (did > 0) await viewDrillReport(did);
});
</script>

<template>
  <PageContainer
    subtitle="演练—评估—改进闭环：验证备份可恢复性，发现流程漏洞"
    title="容灾演练"
  >
    <template #extra>
      <Button type="primary" @click="openNewDrill">新建演练</Button>
      <Button :loading="loading" @click="loadDrills()">刷新</Button>
    </template>

    <Table
      :columns="columns"
      :data-source="drills"
      :loading="loading"
      :pagination="pagination"
      :scroll="drills.length ? { x: 1200 } : undefined"
      class="mb-4"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-sm text-muted-foreground">暂无演练记录</div>
      </template>
      <template #bodyCell="{ column, index, record }">
        <template v-if="column.key === 'idx'">{{ (page - 1) * 10 + index + 1 }}</template>
        <template v-else-if="column.key === 'task'">
          {{ record.task_id ? taskMap[String(record.task_id)] || record.task_id : '-' }}
        </template>
        <template v-else-if="column.key === 'drill_type'">
          {{ TYPE_LABELS[record.drill_type] || record.drill_type || '-' }}
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="drillStatus(record.status)[0]">{{ drillStatus(record.status)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'score'">
          <Tag v-if="scoreMeta(record.score)" :color="scoreMeta(record.score)?.[0]">
            {{ scoreMeta(record.score)?.[1] }}
          </Tag>
          <template v-else>-</template>
        </template>
        <template v-else-if="column.key === 'rto'">
          {{ record.rto_actual_sec != null ? `${Number(record.rto_actual_sec).toFixed(1)}s` : '-' }}
        </template>
        <template v-else-if="column.key === 'rpo'">
          {{
            record.rpo_actual_sec != null
              ? record.rpo_actual_sec > 3600
                ? `${(record.rpo_actual_sec / 3600).toFixed(1)}h`
                : `${Number(record.rpo_actual_sec).toFixed(1)}s`
              : '-'
          }}
        </template>
        <template v-else-if="column.key === 'finished_at'">
          {{ formatDateTime(record.finished_at) }}
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4">
            <Button v-if="record.status === 'pending'" size="small" @click="runDrill(record.id)">
              执行
            </Button>
            <Button size="small" @click="viewDrillReport(record.id)">报告</Button>
            <Button danger size="small" @click="delDrill(record.id)">删除</Button>
          </Space>
        </template>
      </template>
    </Table>

    <!-- 趋势与基线 -->
    <div class="mb-3 rounded border p-3">
      <div class="mb-2 text-sm font-semibold">RTO/RPO趋势与评分基线</div>
      <div class="grid grid-cols-1 gap-4 lg:grid-cols-3">
        <div class="lg:col-span-2">
          <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span class="text-sm text-muted-foreground">趋势时间窗</span>
            <div class="flex flex-wrap items-center gap-2">
              <Select
                v-model:value="trendTaskId"
                :options="[{ label: '全部任务', value: undefined }, ...taskOptions]"
                style="width: 180px"
                @change="loadTrend"
              />
              <Select
                v-model:value="trendDays"
                :options="[
                  { label: '近 30 天', value: 30 },
                  { label: '近 90 天', value: 90 },
                  { label: '近 180 天', value: 180 },
                ]"
                style="width: 110px"
                @change="loadTrend"
              />
            </div>
          </div>
          <div v-if="!trendShape" class="py-10 text-center text-sm text-muted-foreground">
            暂无演练数据，执行演练后将自动生成趋势
          </div>
          <template v-else>
            <svg
              :viewBox="`0 0 ${trendShape.W} ${trendShape.H}`"
              preserveAspectRatio="none"
              style="display: block; width: 100%"
            >
              <line
                :x1="trendShape.padL"
                :x2="trendShape.padL"
                :y1="trendShape.padT"
                :y2="trendShape.padT + trendShape.innerH"
                stroke="#CBD5E1"
              />
              <line
                :x1="trendShape.padL"
                :x2="trendShape.W - trendShape.padR"
                :y1="trendShape.padT + trendShape.innerH"
                :y2="trendShape.padT + trendShape.innerH"
                stroke="#CBD5E1"
              />
              <text :x="4" :y="trendShape.padT + 8" fill="#64748B" font-size="10">
                {{ trendShape.maxLabel }}
              </text>
              <text :x="4" :y="trendShape.padT + trendShape.innerH" fill="#64748B" font-size="10">0</text>
              <polyline
                :points="trendShape.rtoPts"
                fill="none"
                stroke="#0D9488"
                stroke-width="2"
              />
              <polyline
                :points="trendShape.rpoPts"
                fill="none"
                stroke="#0F766E"
                stroke-width="2"
              />
              <circle
                v-for="(d, di) in trendShape.dots"
                :key="`rto-${di}`"
                :cx="d.rto.x"
                :cy="d.rto.y"
                fill="#0D9488"
                r="2.5"
              />
              <circle
                v-for="(d, di) in trendShape.dots"
                :key="`rpo-${di}`"
                :cx="d.rpo.x"
                :cy="d.rpo.y"
                fill="#0F766E"
                r="2.5"
              />
            </svg>
            <div class="mt-2 flex gap-3 text-xs">
              <span>■ RTO（恢复耗时）</span>
              <span>■ RPO（数据丢失窗口）</span>
            </div>
            <div class="mt-1 text-xs text-muted-foreground">{{ trendSummaryText }}</div>
          </template>
        </div>
        <div>
          <div class="mb-2 text-sm text-muted-foreground">评分基线对比（按任务 vs 保护策略目标）</div>
          <Select
            v-model:value="baselineTaskId"
            :options="taskOptions"
            class="mb-2 w-full"
            placeholder="无可分析任务"
            @change="loadBaseline"
          />
          <div v-if="baselineError" class="text-sm text-muted-foreground">{{ baselineError }}</div>
          <template v-else-if="baseline">
            <div class="mb-2 rounded border p-2 text-sm">
              <div class="flex items-center justify-between">
                <span class="text-xs text-muted-foreground">RTO 恢复耗时</span>
                <Tag :color="verdictTag(baseline.verdict?.rto)[0]">{{ verdictTag(baseline.verdict?.rto)[1] }}</Tag>
              </div>
              <div class="font-bold">
                {{ shortDuration(baseline.baseline?.rto?.mean) }}
                <span class="text-xs font-normal text-muted-foreground">
                  基线 / 目标 {{ shortDuration(baseline.rto_target_sec) }}
                </span>
              </div>
            </div>
            <div class="mb-2 rounded border p-2 text-sm">
              <div class="flex items-center justify-between">
                <span class="text-xs text-muted-foreground">RPO 数据丢失</span>
                <Tag :color="verdictTag(baseline.verdict?.rpo)[0]">{{ verdictTag(baseline.verdict?.rpo)[1] }}</Tag>
              </div>
              <div class="font-bold">
                {{ shortDuration(baseline.baseline?.rpo?.mean) }}
                <span class="text-xs font-normal text-muted-foreground">
                  基线 / 目标 {{ shortDuration(baseline.rpo_target_sec) }}
                </span>
              </div>
            </div>
            <div class="mb-2 rounded border p-2 text-sm">
              <div class="flex items-center justify-between">
                <span class="text-xs text-muted-foreground">评分基线</span>
                <Tag :color="verdictTag(baseline.verdict?.score)[0]">{{ verdictTag(baseline.verdict?.score)[1] }}</Tag>
              </div>
              <div class="font-bold">
                {{ baseline.baseline?.score?.mean ?? '—' }}
                <span class="text-xs font-normal text-muted-foreground">基线 / 目标 ≥60 分</span>
              </div>
            </div>
            <div class="text-xs text-muted-foreground">
              保护等级：{{ baseline.protection_level || '-' }} · 任务：{{ baseline.task_name || '-' }}
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- 季度演练排程 -->
    <div class="mb-3 rounded border p-3">
      <div class="mb-2 text-sm font-semibold">季度演练排程（制度化）</div>
      <div class="grid grid-cols-2 gap-3 md:grid-cols-6">
        <div>
          <div class="mb-1 text-sm text-muted-foreground">启用排程</div>
          <div class="flex h-8 items-center">
            <Checkbox v-model:checked="schedule.enabled" />
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">频率</div>
          <Select
            v-model:value="schedule.frequency"
            :options="[
              { label: '每季度', value: 'quarterly' },
              { label: '每月', value: 'monthly' },
              { label: '每周', value: 'weekly' },
            ]"
            class="w-full"
          />
        </div>
        <div class="col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">目标任务（可多选）</div>
          <Select
            v-model:value="schedule.target_task_ids"
            :options="taskOptions"
            class="w-full"
            mode="multiple"
          />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">演练模式</div>
          <Checkbox v-model:checked="schedule.real_mode">真实恢复</Checkbox>
          <div class="text-xs text-muted-foreground">
            开启后排程走真实恢复演练（真恢复+校验+销毁，当前支持 MySQL/MariaDB）
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">下次执行</div>
          <div class="text-sm text-muted-foreground">
            {{ schedule.next_run ? formatDateTime(schedule.next_run) : '—' }}
          </div>
        </div>
      </div>
      <div class="mt-2 flex flex-wrap gap-2">
        <Button :loading="scheduleSaving" type="primary" @click="saveSchedule">保存</Button>
        <Button :loading="scheduleRunning" @click="runScheduleNow">立即执行</Button>
        <span class="text-xs text-muted-foreground">
          排程到期后将自动对所选任务触发一次全量恢复演练，并自动推进下次执行时间；同时与 AI 告警的「演练超期(drill_overdue)」判定联动。
        </span>
      </div>
    </div>

    <Alert class="mb-3" type="info">
      <template #message>演练机制</template>
      <template #description>
        参考论文《标准化容灾演练体系》，核心系统建议每季度一次全流程切换演练，重要系统每半年一次。
        演练自动验证备份有效性并生成评分报告，得分＜60 需立即整改。
      </template>
    </Alert>

    <!-- 净室沙箱能力 -->
    <div class="rounded border p-3">
      <div class="mb-2 flex items-center justify-between">
        <div class="text-sm font-semibold">净室沙箱能力（只读探测）</div>
        <Tag v-if="sandbox">
          宿主能力：{{ sandbox.isolation_level || '-' }} · 当前演练：{{ sandbox.current_drill_level || '-' }}
        </Tag>
        <Tag v-else>{{ sandboxError || '探测中…' }}</Tag>
      </div>
      <p class="mb-2 text-xs text-muted-foreground">
        平台演练当前是<strong>库级/文件级隔离</strong>（恢复到临时库或临时目录，校验后销毁），不依赖下列能力；
        这里只如实展示宿主机是否具备 netns / KVM / NBD / iSCSI。
      </p>
      <Table
        :columns="[
          { title: '能力', key: 'name', width: 160 },
          { title: '状态', key: 'available', width: 90 },
          { title: '说明', key: 'reason' },
        ]"
        :data-source="sandbox?.checks || []"
        :pagination="false"
        row-key="name"
        size="small"
      >
        <template #emptyText>
          <div class="py-3 text-center text-sm text-muted-foreground">无探测项</div>
        </template>
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'available'">
            <Tag :color="record.available ? 'success' : 'default'">
              {{ record.available ? '可用' : '不可用' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'reason'">
            <span class="text-xs">{{ record.reason }}</span>
            <div class="text-xs text-muted-foreground">{{ record.hint || '' }}</div>
          </template>
        </template>
      </Table>
      <div v-if="sandbox?.note" class="mt-2 text-xs text-muted-foreground">{{ sandbox.note }}</div>
    </div>

    <!-- 新建演练 -->
    <Modal
      v-model:open="drillModalOpen"
      :confirm-loading="drillSaving"
      :width="680"
      ok-text="保存"
      title="新建容灾演练"
      @ok="saveDrill"
    >
      <div class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">演练名称 *</div>
        <Input v-model:value="drillForm.drill_name" placeholder="如 Q3 恢复演练" />
      </div>
      <div v-if="!isSwitchType" class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">关联备份任务</div>
        <Select
          v-model:value="drillForm.drill_task_id"
          :options="taskOptions"
          class="w-full"
          placeholder="请选择任务"
        />
      </div>
      <div v-if="isSwitchType" class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">容灾链路 *</div>
        <Select
          v-model:value="drillForm.drill_link_id"
          :options="
            usableLinks.length
              ? usableLinks.map((l) => ({
                  label: `${l.name}（${l.primary_site || ''} → ${l.dr_site || ''}）`,
                  value: l.id,
                }))
              : [{ label: '无可切换链路（请在容灾页配置主备连接）', value: undefined }]
          "
          class="w-full"
        />
        <div class="mt-1 text-xs text-muted-foreground">
          切换演练要求链路已配置主备连接与复制账号（当前支持 MySQL/MariaDB）；演练将真实执行「冻结旧主 → 备库追平 → 换主 → DNS 牵引 → 写入探针 → 自动回切 → 恢复原拓扑」，全程 RTO 计时与评分。
        </div>
      </div>
      <div v-if="isRealType" class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">第三台主机（可选 · 独立主机演练）</div>
        <Select
          v-model:value="drillForm.drill_target_host"
          :options="[
            { label: '不指定（在源端临时库演练）', value: undefined },
            ...usableHosts.map((h) => ({
              label: `${h.name || h.hostname}（${h.hostname}）`,
              value: h.id,
            })),
          ]"
          class="w-full"
        />
        <div class="mt-1 text-xs text-muted-foreground">
          选择纳管主机后，演练库建在该独立主机上，不触碰源端生产主机；恢复、校验、销毁均在该主机完成。仅 MySQL/MariaDB 真实恢复演练支持。
        </div>
      </div>
      <div class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">演练类型</div>
        <Select v-model:value="drillForm.drill_type" :options="DRILL_TYPES" class="w-full" />
        <div class="mt-1 text-xs text-muted-foreground">
          真实演练当前支持 MySQL/MariaDB；隔离口径为库级（drill_ 前缀临时库，不触碰生产库），演练完自动销毁。
        </div>
      </div>
      <div class="mb-3">
        <div class="mb-1 text-sm text-muted-foreground">演练时间</div>
        <Input v-model:value="drillForm.drill_scheduled" placeholder="YYYY-MM-DDTHH:mm" type="datetime-local" />
      </div>
      <div>
        <div class="mb-1 text-sm text-muted-foreground">备注</div>
        <Textarea v-model:value="drillForm.drill_notes" :rows="2" placeholder="可填写演练说明" />
      </div>
    </Modal>

    <!-- 演练报告 -->
    <Modal v-model:open="reportOpen" :footer="null" :width="820" title="演练报告">
      <div v-if="reportLoading" class="py-6 text-center text-muted-foreground">加载中…</div>
      <pre
        v-else
        class="max-h-[60vh] overflow-y-auto rounded bg-slate-800 p-4 text-sm leading-6 whitespace-pre-wrap text-slate-200"
      >{{ reportText }}</pre>
    </Modal>
  </PageContainer>
</template>
