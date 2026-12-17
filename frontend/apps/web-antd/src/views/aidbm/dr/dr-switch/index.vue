<script lang="ts" setup>
/**
 * /dr-switch — 一键容灾切换 / 回切：预检 → 确认 → 执行 → 步骤实时进度 → RTO 结果；
 * 含承载现状、切换统计与 RTO 趋势、历史、失败补偿建议与处置剧本生成。
 * 深链：?link_id=<id>、?run_id=<id>。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import {
  Alert,
  Button,
  Checkbox,
  Modal,
  Select,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import { asList, getErrorMessage } from '#/utils/aidbm';

import { rawTime } from '../_shared';

defineOptions({ name: 'AidbmDrSwitch' });

const route = useRoute();
const router = useRouter();

const links = ref<any[]>([]);
const currentLink = computed(
  () => links.value.find((x) => String(x.id) === String(linkId.value)) || null,
);
const linkId = ref<string>('');
const direction = ref<'failback' | 'failover'>('failover');
const mode = ref<'dry_run' | 'execute'>('execute');
const scope = ref<'business' | 'dns_only' | 'full'>('full');
const force = ref(false);
const confirmChecked = ref(false);
const state = ref('待预检');
const stateColor = ref('default');
const context = ref<any>(null);
const precheckResult = ref<any>(null);
const prechecking = ref(false);
const running = ref(false);
const run = ref<any>(null);
const runDetail = ref<any>(null);
const history = ref<any[]>([]);
const historyLoading = ref(false);
const stats = ref<any>({});
const statsDays = ref(30);
const compensation = ref<any>(null);
let pollTimer: ReturnType<typeof setInterval> | null = null;

const precheckDone = computed(() => !!precheckResult.value && !running.value && !run.value);
const runActive = computed(() =>
  ['running'].includes(String(run.value?.status || '')),
);
const bearerBefore = computed(() => {
  const c = context.value;
  if (!c) return '—';
  const city = (r: any) => r?.city || '';
  const a = c.active_site;
  const before =
    a === 'standby'
      ? `容灾环境「${city(c.dr_region) || c.dr_site || '-'}」承载业务`
      : a === 'primary'
        ? `生产环境「${city(c.primary_region) || c.primary_site || '-'}」承载业务`
        : '当前承载未知（主库不可达且无 DNS 判据）';
  return before;
});
const bearerAfter = computed(() => {
  const c = context.value;
  if (!c) return '选择链路后自动计算';
  const city = (r: any) => r?.city || '';
  if (direction.value === 'failover')
    return `切换后由容灾环境「${city(c.dr_region) || c.dr_site || '-'}」承载业务`;
  return `切回后由生产环境「${city(c.primary_region) || c.primary_site || '-'}」承载业务`;
});
const dnsConfigText = computed(() => {
  const dns = context.value?.dns;
  if (!dns) return 'DNS 配置：未配置（完整切换将只做业务主备切换）';
  return `DNS 配置：${dns.domain}（${dns.provider}${
    dns.container ? ` · 容器 ${dns.container}` : ''
  }${dns.conf_path ? ` · ${dns.conf_path}` : ''}）`;
});
const linkHint = computed(() => {
  const l = currentLink.value;
  if (!l) return '选择要切换的链路';
  return `主 ${l.primary_site || '-'} → 备 ${l.dr_site || '-'}${
    l.has_failover_config ? '' : ' · 该链路未配置 failover-config，无法切换'
  }`;
});

function statusPill(s: string): [string, string] {
  const m: Record<string, [string, string]> = {
    blocked: ['warning', '被预检拦截'],
    cancelled: ['warning', '已中止'],
    failed: ['error', '失败'],
    running: ['processing', '执行中'],
    success: ['success', '成功'],
  };
  return m[s] || ['default', s || '-'];
}

async function loadLinks() {
  try {
    const d = await drApi.listDrSwitchLinks();
    links.value = asList(d);
  } catch (e) {
    message.error(getErrorMessage(e, '加载链路失败'));
    links.value = [];
  }
}

async function loadContext() {
  if (!linkId.value) {
    context.value = null;
    return;
  }
  try {
    context.value = await drApi.getSwitchContext(Number(linkId.value));
  } catch {
    context.value = null;
  }
}

function onLinkChange() {
  precheckResult.value = null;
  run.value = null;
  runDetail.value = null;
  compensation.value = null;
  stopPoll();
  state.value = '待预检';
  stateColor.value = 'default';
  if (linkId.value) void loadContext();
  else context.value = null;
}

async function doPrecheck() {
  if (!linkId.value) return;
  prechecking.value = true;
  try {
    const r = await drApi.precheckSwitch(Number(linkId.value), {
      direction: direction.value,
      force: force.value,
      scope: scope.value,
    });
    precheckResult.value = r || {};
    state.value = r?.ready ? '预检通过' : '预检有阻塞';
    stateColor.value = r?.ready ? 'success' : 'warning';
  } catch (e) {
    message.error(getErrorMessage(e, '预检失败'));
  } finally {
    prechecking.value = false;
  }
}

function stopPoll() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}
function poll(runId: number) {
  stopPoll();
  pollTimer = setInterval(() => {
    void drApi
      .getSwitchRun(runId)
      .then((r) => renderRun(r))
      .catch(() => {
        /* 轮询失败忽略，下次再试 */
      });
  }, 1200);
}

function renderRun(r: any) {
  run.value = r;
  runDetail.value = r;
  if (!r) return;
  if (['success', 'failed', 'blocked', 'cancelled'].includes(String(r.status))) {
    stopPoll();
    state.value =
      r.status === 'success' ? '切换完成' : r.status === 'cancelled' ? '切换已中止' : '切换未完成';
    stateColor.value =
      r.status === 'success' ? 'success' : r.status === 'cancelled' ? 'warning' : 'error';
    void loadHistory();
    void loadStats();
    if (r.id && ['failed', 'cancelled'].includes(String(r.status))) {
      void loadCompensation(r.id);
    } else {
      compensation.value = null;
    }
  }
}

async function execute() {
  if (!confirmChecked.value) return message.warning('请先勾选二次确认');
  if (!linkId.value) return;
  running.value = true;
  try {
    const body = {
      confirm: true,
      direction: direction.value,
      force: force.value,
      mode: mode.value,
      scope: scope.value,
    };
    const r = await drApi.executeSwitch(Number(linkId.value), body);
    if (r?.status === 'blocked') {
      message.warning(r.message || '预检未通过', 5);
      if (r.precheck) precheckResult.value = r.precheck;
      running.value = false;
      return;
    }
    message.success(mode.value === 'dry_run' ? '预检完成（未执行切换）' : '切换作业已启动');
    renderRun({
      id: r.run_id,
      phase: '启动中',
      precheck: r.precheck,
      status: 'running',
      steps: [],
    });
    poll(r.run_id);
  } catch (e) {
    message.error(getErrorMessage(e, '发起失败'));
    running.value = false;
  }
}

function cancelRun() {
  const cur = run.value;
  if (!cur?.id) return;
  Modal.confirm({
    content: '确认中止本次切换？当前步骤会先执行完，随后的步骤不再执行。',
    okText: '中止',
    okType: 'danger',
    onOk: async () => {
      try {
        const r = await drApi.cancelSwitchRun(cur.id);
        message.warning(r?.message || '已发送中止请求');
      } catch (e) {
        message.error(`${getErrorMessage(e, '中止失败')}`);
      }
    },
    title: '中止切换',
  });
}

// ---------------- 统计与趋势 ----------------
const statCards = computed(() => {
  const d = stats.value || {};
  const done = d.success || 0;
  const inSlo = done ? Math.round((done * (d.slo_hit_rate || 0)) / 100) : 0;
  return [
    {
      label: '切换次数',
      value: String(d.total || 0),
      sub: `成功 ${done} · 失败 ${d.failed || 0} · 中止 ${d.cancelled || 0}`,
    },
    {
      cls: (d.success_rate || 0) >= 90 ? 'text-green-600' : 'text-amber-600',
      label: '成功率',
      sub: `SLO 达标 ${d.slo_hit_rate || 0}%`,
      value: `${d.success_rate || 0}%`,
    },
    {
      label: '平均 RTO',
      sub: `SLO 目标 ${d.slo_rto_sec || 0}s`,
      value: `${d.avg_rto || 0}s`,
    },
    {
      label: '最大 RTO',
      sub: `最快 ${d.min_rto || 0}s`,
      value: `${d.max_rto || 0}s`,
    },
    {
      label: '达标次数',
      sub: `SLO 目标内完成 ${d.slo_rto_sec || 0}s`,
      value: String(inSlo),
    },
  ];
});
const trend = computed(() => {
  const s = (stats.value?.series || []).filter((x: any) => Number(x.rto) > 0);
  const slo = Number(stats.value?.slo_rto_sec || 0);
  if (!s.length) return null;
  const W = 900;
  const H = 200;
  const PL = 48;
  const PR = 16;
  const PT = 14;
  const PB = 26;
  let maxRto = 1;
  for (const p of s) if (Number(p.rto) > maxRto) maxRto = Number(p.rto);
  if (slo > maxRto) maxRto = slo;
  const n = s.length;
  const stepX = n > 1 ? (W - PL - PR) / (n - 1) : 0;
  const points = s.map((p: any, i: number) => ({
    at: p.at,
    rto: p.rto,
    x: PL + (n > 1 ? stepX * i : (W - PL - PR) / 2),
    y: PT + (H - PT - PB) * (1 - Number(p.rto) / maxRto),
  }));
  const path = points
    .map((q: any, i: number) => `${i ? 'L' : 'M'}${q.x.toFixed(1)} ${q.y.toFixed(1)}`)
    .join(' ');
  const sloY = slo > 0 && slo <= maxRto ? PT + (H - PT - PB) * (1 - slo / maxRto) : null;
  return { H, PB, PL, PR, PT, W, points, slo, sloY, path };
});

async function loadStats() {
  try {
    stats.value = (await drApi.getSwitchStats(statsDays.value)) || {};
  } catch {
    stats.value = {};
    message.error('统计加载失败');
  }
}
async function loadHistory() {
  historyLoading.value = true;
  try {
    const d = await drApi.listSwitchRuns(30);
    history.value = asList(d);
  } catch {
    history.value = [];
  } finally {
    historyLoading.value = false;
  }
}

// ---------------- 补偿建议 ----------------
async function loadCompensation(runId: number) {
  try {
    compensation.value = await drApi.getSwitchCompensation(runId);
  } catch {
    compensation.value = null;
  }
}
function runCompensation(a: any) {
  if (!a?.executable || !linkId.value) return;
  Modal.confirm({
    content: `确认执行补偿动作：${a.label}\n${a.hint || ''}`,
    okText: '执行',
    onOk: async () => {
      try {
        const r = await drApi.executeSwitch(Number(linkId.value), {
          confirm: true,
          direction: a.direction || 'failover',
          force: false,
          mode: 'execute',
          scope: a.scope || 'dns_only',
        });
        if (r?.status === 'blocked') {
          message.warning(r.message || '预检未通过', 5);
          if (r.precheck) precheckResult.value = r.precheck;
          return;
        }
        message.success('补偿作业已启动');
        renderRun({ id: r.run_id, phase: '启动中', precheck: r.precheck, status: 'running', steps: [] });
        poll(r.run_id);
      } catch (e) {
        message.error(getErrorMessage(e, '补偿动作发起失败'));
      }
    },
    title: '执行补偿动作',
  });
}
function genRunbook() {
  const rid = run.value?.id;
  if (!rid) return;
  Modal.confirm({
    content: '剧本只生成不执行，需在「恢复剧本」页发起并逐步审批',
    okText: '生成',
    onOk: async () => {
      try {
        const r = await drApi.createCompensationRunbook(rid);
        message.success(`处置剧本已生成（剧本 ${r?.runbook_id}）`);
        void router.push('/runbook');
      } catch (e) {
        message.error(getErrorMessage(e, '生成处置剧本失败'));
      }
    },
    title: '确认生成处置剧本',
  });
}

function showRun(id: number) {
  void drApi
    .getSwitchRun(id)
    .then((r) => renderRun(r))
    .catch((e) => message.error(getErrorMessage(e, '加载明细失败')));
}

const historyColumns = [
  { title: '#', dataIndex: 'id', key: 'id', width: 56 },
  { title: '链路', key: 'link_name', width: 150 },
  { title: '方向', key: 'direction', width: 60 },
  { title: '模式', key: 'mode', width: 76 },
  { title: '范围', key: 'scope', width: 84 },
  { title: '状态', key: 'status', width: 100 },
  { title: 'RTO', key: 'rto_sec', width: 80 },
  { title: '操作人', dataIndex: 'operator', key: 'operator', width: 90 },
  { title: '开始时间', key: 'started_at', width: 150 },
  { title: '操作', key: 'actions', width: 70 },
];
const scopeName: Record<string, string> = {
  business: '仅业务',
  dns_only: '仅DNS',
  full: '业务+DNS',
};

onMounted(async () => {
  await loadLinks();
  const qLink = String(route.query.link_id || '');
  if (qLink && links.value.some((l) => String(l.id) === qLink)) {
    linkId.value = qLink;
  } else if (links.value.length > 0) {
    linkId.value = String(links.value[0]!.id);
  }
  onLinkChange();
  await loadHistory();
  void loadStats();
  const wantRun = String(route.query.run_id || '');
  if (wantRun) {
    try {
      renderRun(await drApi.getSwitchRun(Number(wantRun)));
    } catch {
      // 深链作业不存在时忽略
    }
  }
});
onUnmounted(stopPoll);
</script>

<template>
  <PageContainer
    subtitle="预检（主备可达 / 复制状态 / 延迟 / DNS）→ Fencing 冻结旧主 → 提升备库 → DNS 牵引 → 新主验证，全过程记录 RTO 与逐步耗时。"
    title="一键容灾切换"
  >
    <template #extra>
      <Tag :color="stateColor">{{ state }}</Tag>
      <Button @click="router.push('/dr')">容灾总览</Button>
      <Button @click="router.push('/dr-link')">容灾链路</Button>
    </template>

    <div class="rounded border p-3">
      <div class="grid grid-cols-2 gap-3 md:grid-cols-12">
        <div class="md:col-span-4">
          <div class="mb-1 text-sm text-muted-foreground">容灾链路 *</div>
          <Select
            v-model:value="linkId"
            :options="
              links.map((l) => ({
                label: `${l.name}${l.has_failover_config ? '' : '（未配置切换参数）'}`,
                value: String(l.id),
              }))
            "
            class="w-full"
            placeholder="（尚未创建容灾链路）"
            @change="onLinkChange"
          />
          <div class="mt-1 text-xs text-muted-foreground">{{ linkHint }}</div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm text-muted-foreground">操作</div>
          <Select
            v-model:value="direction"
            :options="[
              { label: '切换（主→备）', value: 'failover' },
              { label: '回切（备→主）', value: 'failback' },
            ]"
            class="w-full"
            @change="loadContext"
          />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm text-muted-foreground">执行方式</div>
          <Select
            v-model:value="mode"
            :options="[
              { label: '真实执行', value: 'execute' },
              { label: '仅预检（不切换）', value: 'dry_run' },
            ]"
            class="w-full"
          />
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm text-muted-foreground">切换范围</div>
          <Select
            v-model:value="scope"
            :options="[
              { label: '业务切换 + DNS 牵引（完整）', value: 'full' },
              { label: '仅业务切换（主备互换，不动 DNS）', value: 'business' },
              { label: '仅 DNS 牵引（业务切换已完成时）', value: 'dns_only' },
            ]"
            class="w-full"
          />
          <div class="mt-1 text-xs text-muted-foreground">业务一键切换依赖 DNS 牵引流量；两步可拆分执行。</div>
        </div>
      </div>

      <div class="mt-3 rounded border p-2 text-sm">
        <div class="flex flex-wrap items-center gap-3">
          <span class="font-bold text-muted-foreground">承载现状</span>
          <span>
            <Tag :color="context?.active_site === 'standby' ? 'warning' : context?.active_site === 'primary' ? 'success' : 'default'">
              {{
                context?.active_site === 'standby'
                  ? '容灾承载'
                  : context?.active_site === 'primary'
                    ? '生产承载'
                    : '承载未知'
              }}
            </Tag>
            {{ bearerBefore }}
          </span>
          <span class="text-primary">→</span>
          <span class="text-muted-foreground">{{ bearerAfter }}</span>
          <span class="ml-auto text-muted-foreground">{{ dnsConfigText }}</span>
        </div>
      </div>

      <div class="mt-3 flex flex-col gap-2">
        <Checkbox v-model:checked="force">
          强制切换（主库仍可达 / 假死时使用；会先 Fencing 冻结旧主写入）
        </Checkbox>
        <Checkbox v-model:checked="confirmChecked">
          我已知晓本次操作会造成业务连接中断，并已获授权执行
        </Checkbox>
      </div>

      <div class="mt-3 flex gap-2">
        <Button :disabled="!linkId" :loading="prechecking" @click="doPrecheck">预检</Button>
        <Button :disabled="!precheckDone" danger :loading="running" @click="execute">执行切换</Button>
      </div>
    </div>

    <!-- 预检结果 -->
    <div v-if="precheckResult" class="mt-3 rounded border p-3">
      <div class="mb-2 text-sm font-semibold">预检结果</div>
      <Alert
        :message="precheckResult.ready ? '✓ 预检通过，可以执行切换' : '✗ 预检存在阻塞项，需处理后或勾选强制切换'"
        :type="precheckResult.ready ? 'success' : 'warning'"
        class="mb-2"
        show-icon
      />
      <div v-if="(precheckResult.risks || []).length" class="mb-2">
        <div class="text-xs font-semibold text-red-600">阻塞项</div>
        <ul class="ml-4 list-disc text-xs">
          <li v-for="(x, xi) in precheckResult.risks" :key="xi">{{ x }}</li>
        </ul>
      </div>
      <div v-if="(precheckResult.warnings || []).length" class="mb-2">
        <div class="text-xs font-semibold text-amber-600">提示</div>
        <ul class="ml-4 list-disc text-xs">
          <li v-for="(x, xi) in precheckResult.warnings" :key="xi">{{ x }}</li>
        </ul>
      </div>
      <div class="grid grid-cols-1 gap-2 text-xs md:grid-cols-3">
        <div>
          主库：<b>{{ precheckResult.snapshot?.primary?.host || '-' }}:{{ precheckResult.snapshot?.primary?.port || '' }}</b>
          <Tag :color="precheckResult.snapshot?.primary?.reachable ? 'success' : 'error'">
            {{ precheckResult.snapshot?.primary?.reachable ? '可达' : '不可达' }}
          </Tag>
        </div>
        <div>
          备库：<b>{{ precheckResult.snapshot?.standby?.host || '-' }}:{{ precheckResult.snapshot?.standby?.port || '' }}</b>
          <Tag :color="precheckResult.snapshot?.standby?.reachable ? 'success' : 'error'">
            {{ precheckResult.snapshot?.standby?.reachable ? '可达' : '不可达' }}
          </Tag>
          · IO={{ precheckResult.snapshot?.standby?.io || '-' }} SQL={{ precheckResult.snapshot?.standby?.sql || '-' }}
          延迟={{ precheckResult.snapshot?.standby?.behind == null ? '-' : `${precheckResult.snapshot.standby.behind}s` }}
        </div>
        <div>
          DNS：
          <template v-if="precheckResult.snapshot?.dns?.domain">
            {{ precheckResult.snapshot.dns.domain }} → {{ precheckResult.snapshot.dns.resolved_ip || '-' }}
            <Tag :color="precheckResult.snapshot.dns.in_sync ? 'success' : 'error'">
              {{ precheckResult.snapshot.dns.in_sync ? '一致' : '不一致' }}
            </Tag>
          </template>
          <template v-else><span class="text-muted-foreground">未配置</span></template>
        </div>
      </div>
      <div
        v-if="precheckResult.replication_position?.gtid_enabled"
        class="mt-2 text-xs"
      >
        <b>复制位点（GTID）</b>：主库 {{ precheckResult.replication_position.primary_uuids || 0 }} 个 GTID 段 /
        备库 {{ precheckResult.replication_position.standby_uuids || 0 }} 个 GTID 段 ·
        主库尚未到达备库
        <b :class="(precheckResult.replication_position.primary_missing_on_standby || []).length ? 'text-red-600' : 'text-green-600'">
          {{ (precheckResult.replication_position.primary_missing_on_standby || []).length }}
        </b>
        GTID 段 · 备库领先主库
        <b :class="(precheckResult.replication_position.standby_missing_on_primary || []).length ? 'text-amber-600' : 'text-green-600'">
          {{ (precheckResult.replication_position.standby_missing_on_primary || []).length }}
        </b>
        GTID 段
      </div>
    </div>

    <!-- 执行进度 -->
    <div v-if="run" class="mt-3 rounded border p-3">
      <div class="mb-2 flex flex-wrap items-center gap-2">
        <span class="text-sm font-semibold">执行进度</span>
        <Tag :color="statusPill(run.status)[0]">{{ run.status }}</Tag>
        <span class="ml-auto text-xs text-muted-foreground">
          {{ run.rto_sec ? `RTO ${Number(run.rto_sec).toFixed(1)}s` : run.phase || '' }}
        </span>
        <Button v-if="runActive" danger @click="cancelRun">中止切换</Button>
      </div>
      <ol class="ml-2 text-sm">
        <template v-if="(run.steps || []).length">
          <li v-for="(s, si) in run.steps" :key="si" class="mb-1">
            <span :class="s.ok ? 'text-green-600' : 'text-red-600'">{{ s.ok ? '✔' : '✘' }}</span>
            {{ s.name }}
            <span class="text-muted-foreground">({{ s.ms || 0 }}ms)</span>
            <template v-if="s.detail?.error"> — {{ s.detail.error }}</template>
            <template v-else-if="s.detail && Object.keys(s.detail).length">
              — {{ JSON.stringify(s.detail).slice(0, 160) }}
            </template>
          </li>
        </template>
        <li v-else class="text-muted-foreground">等待执行…</li>
      </ol>
      <Alert v-if="run.message" class="mt-2" type="info">
        <template #message>切换后人工跟进清单</template>
        <template #description>
          <ul class="ml-4 list-disc text-xs">
            <li>{{ run.message }}</li>
            <li v-for="(w, wi) in run.precheck?.warnings || []" :key="wi">{{ w }}</li>
          </ul>
        </template>
      </Alert>
      <div v-if="compensation" class="mt-3 rounded border border-amber-300 p-2 text-sm">
        <div class="mb-1 font-semibold">失败处置建议</div>
        <div class="text-xs">{{ compensation.diagnosis || '' }}</div>
        <div v-for="(a, ai) in compensation.actions || []" :key="ai" class="mt-1">
          <Button v-if="a.executable" type="primary" @click="runCompensation(a)">
            {{ a.label }}
          </Button>
          <span class="ml-2 text-xs text-muted-foreground">{{ a.hint || '' }}</span>
        </div>
        <div class="mt-2">
          <Button @click="genRunbook">生成处置剧本</Button>
        </div>
      </div>
    </div>

    <!-- 统计与趋势 -->
    <div class="mt-3 rounded border p-3">
      <div class="mb-2 flex items-center justify-between">
        <span class="text-sm font-semibold">切换指标与 RTO 趋势</span>
        <Select
          v-model:value="statsDays"
          :options="[
            { label: '近 7 天', value: 7 },
            { label: '近 30 天', value: 30 },
            { label: '近 90 天', value: 90 },
          ]"
          style="width: 110px"
          @change="loadStats"
        />
      </div>
      <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-5">
        <div v-for="c in statCards" :key="c.label" class="rounded border p-3">
          <div class="text-xs text-muted-foreground">{{ c.label }}</div>
          <div class="text-xl font-bold" :class="c.cls || ''">{{ c.value }}</div>
          <div class="text-xs text-muted-foreground">{{ c.sub }}</div>
        </div>
      </div>
      <div v-if="!trend" class="py-4 text-center text-sm text-muted-foreground">
        暂无成功的切换作业，无法绘制 RTO 趋势
      </div>
      <template v-else>
        <svg
          :viewBox="`0 0 ${trend.W} ${trend.H}`"
          preserveAspectRatio="none"
          style="width: 100%; height: 200px"
        >
          <template v-for="g in 5" :key="g">
            <line
              :x1="trend.PL"
              :x2="trend.W - trend.PR"
              :y1="trend.PT + ((trend.H - trend.PT - trend.PB) * (g - 1)) / 4"
              :y2="trend.PT + ((trend.H - trend.PT - trend.PB) * (g - 1)) / 4"
              stroke="#e5e7eb"
              stroke-width="1"
            />
          </template>
          <line
            v-if="trend.sloY"
            :x1="trend.PL"
            :x2="trend.W - trend.PR"
            :y1="trend.sloY"
            :y2="trend.sloY"
            stroke="#f59e0b"
            stroke-dasharray="6 4"
            stroke-width="1.5"
          />
          <text
            v-if="trend.sloY"
            :x="trend.W - trend.PR - 58"
            :y="trend.sloY - 4"
            fill="#f59e0b"
            font-size="10"
          >
            SLO {{ trend.slo }}s
          </text>
          <path :d="trend.path" fill="none" stroke="#0f766e" stroke-width="2" />
          <circle
            v-for="(q, qi) in trend.points"
            :key="qi"
            :cx="q.x"
            :cy="q.y"
            fill="#0f766e"
            r="3.5"
          >
            <title>{{ String(q.at || '').slice(5, 16).replace('T', ' ') }} · RTO {{ q.rto }}s</title>
          </circle>
        </svg>
        <div class="mt-1 text-xs text-muted-foreground">
          共 {{ trend.points.length }} 次成功切换（按时间正序）
        </div>
      </template>
    </div>

    <!-- 历史 -->
    <div class="mt-3 rounded border p-3">
      <div class="mb-2 text-sm font-semibold">切换历史</div>
      <Table
        :columns="historyColumns"
        :data-source="history"
        :loading="historyLoading"
        :pagination="false"
        :scroll="history.length ? { x: 1100 } : undefined"
        row-key="id"
        size="small"
      >
        <template #emptyText>
          <div class="py-4 text-center text-sm text-muted-foreground">暂无切换作业</div>
        </template>
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'link_name'">
            {{ record.link_name || '' }}
          </template>
          <template v-else-if="column.key === 'direction'">
            {{ record.direction === 'failback' ? '回切' : '切换' }}
          </template>
          <template v-else-if="column.key === 'mode'">
            {{ record.mode === 'dry_run' ? '仅预检' : '执行' }}
          </template>
          <template v-else-if="column.key === 'scope'">
            {{ scopeName[record.scope] || '业务+DNS' }}
          </template>
          <template v-else-if="column.key === 'status'">
            <Tag :color="statusPill(record.status)[0]">{{ statusPill(record.status)[1] }}</Tag>
          </template>
          <template v-else-if="column.key === 'rto_sec'">
            {{ record.rto_sec ? `${Number(record.rto_sec).toFixed(1)}s` : '—' }}
          </template>
          <template v-else-if="column.key === 'started_at'">
            {{ rawTime(record.started_at) }}
          </template>
          <template v-else-if="column.key === 'actions'">
            <Button size="small" @click="showRun(record.id)">明细</Button>
          </template>
        </template>
      </Table>
    </div>
  </PageContainer>
</template>
