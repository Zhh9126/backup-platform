<script lang="ts" setup>
/**
 * /screen 运维大屏（旧 screen.html，独立页面、深色全屏）。
 * 每 5 秒并行刷新：/api/dashboard?fresh=1、/api/screen/board、/api/dr/overview?light=1；
 * 页面隐藏时暂停；请求失败保留上次数据并显示“已 N 秒未更新”。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';

import { screenApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';

defineOptions({ name: 'AidbmBackupScreenPage' });

const REFRESH_MS = 5000;

const dash = ref<any>({});
const board = ref<any>(null);
const dr = ref<any>({ links: [] });

const liveState = ref<'err' | 'ok'>('ok');
const liveText = ref('数据连接中…');
const lastOkAt = ref(0);
const now = ref(new Date());

let pollTimer: null | ReturnType<typeof setInterval> = null;
let clockTimer: null | ReturnType<typeof setInterval> = null;
let loading = false;
let fullscreenSupported = false;

const pad = (n: number) => String(n).padStart(2, '0');
const hhmmss = (d: Date) => `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
const WEEK = ['日', '一', '二', '三', '四', '五', '六'];

const clockText = computed(() => hhmmss(now.value));
const dateText = computed(
  () =>
    `${now.value.getFullYear()}-${pad(now.value.getMonth() + 1)}-${pad(now.value.getDate())} 周${
      WEEK[now.value.getDay()]
    }`,
);

const k = computed<any>(() => board.value?.kpi || {});
const totals = computed<any>(() => board.value?.totals || {});
const dashData = computed<any>(() => dash.value || {});

const healthScore = computed<null | number>(() => {
  const n = Number(dashData.value?.health_score);
  return Number.isFinite(n) ? n : null;
});
const rpoPct = computed<null | number>(() => {
  const r = dashData.value?.rpo || {};
  const v =
    r.compliance_rate ?? r.rate ?? (r.enabled ? Math.round(((r.compliant || 0) * 100) / r.enabled) : null);
  return v === null || v === undefined || Number.isNaN(Number(v)) ? null : Number(v);
});

const idx = computed<null | number>(() => {
  const v = k.value?.index;
  if (v !== null && v !== undefined && Number.isFinite(Number(v))) return Number(v);
  const sr = dashData.value?.success_rate_24h?.rate;
  if (sr === null || sr === undefined || !Number.isFinite(Number(sr))) return null;
  return Number(sr);
});
const idxPct = computed(() => (idx.value == null ? 0 : Math.max(0, Math.min(100, idx.value))));

const ringCards = computed(() => {
  const kk = k.value || {};
  const d = dashData.value || {};
  const s24 = d.success_rate_24h || {};
  const sr = kk.success_rate ?? s24.rate;
  const enabled = kk.enabled_tasks ?? totals.value.enabled ?? 0;
  const covered = kk.covered_tasks;
  return [
    {
      color: '#2FE6FF',
      label: '保护覆盖率',
      pct: kk.protect_rate,
      sub: `${enabled} 个启用任务 / ${covered != null ? `${covered} 有成功` : '近 7 天'}`,
    },
    {
      color: '#38E8A8',
      label: '24h 成功率',
      pct: sr,
      sub: `成功 ${kk.success_24h ?? s24.success ?? 0} / 总 ${kk.jobs_24h ?? s24.total ?? 0}`,
    },
    {
      color: '#8B7BFF',
      label: 'RPO 达标',
      pct: kk.rpo_pass_rate,
      sub: kk.rpo_pass_rate == null ? '无实时保护任务' : `实时 ${kk.rt_total ?? 0} 个`,
    },
    {
      color: '#FF6B6B',
      label: '24h 失败率',
      pct: kk.fail_rate,
      sub: `失败 ${kk.failed_24h ?? s24.failed ?? 0} 次`,
      badWhenHigh: true,
    },
  ];
});

function ringColor(pct: any, badWhenHigh = false): string {
  if (pct === null || pct === undefined || Number.isNaN(Number(pct))) return '#5F7E9C';
  const p = Number(pct);
  if (badWhenHigh) return p > 20 ? '#FF6B6B' : p > 5 ? '#FBBF24' : '#38E8A8';
  return p >= 90 ? '#38E8A8' : p >= 70 ? '#FBBF24' : '#FF6B6B';
}

const trend = computed<any[]>(() => (Array.isArray(dashData.value?.trend) ? dashData.value.trend : []));
const trendMax = computed(() => Math.max(1, ...trend.value.map((b: any) => Number(b.total || 0))));
const trendBars = computed(() =>
  trend.value.map((b: any) => ({
    date: String(b.date || '').slice(5),
    failPct: (Number(b.failed || 0) / trendMax.value) * 100,
    okPct: (Number(b.success || 0) / trendMax.value) * 100,
    total: Number(b.total || 0),
  })),
);

const failGroups = computed<any[]>(() => {
  const rows = Array.isArray(board.value?.fail_by_group) ? board.value.fail_by_group : [];
  const max = Math.max(1, ...rows.map((x: any) => Number(x.count || 0)));
  const total = rows.reduce((s: number, x: any) => s + Number(x.count || 0), 0);
  return rows.map((x: any) => ({
    ...x,
    width: Math.max(Number(x.count || 0) > 0 ? 4 : 0, Math.round((Number(x.count || 0) / max) * 100)),
    total,
  }));
});
const failTotal = computed(() =>
  (board.value?.fail_by_group || []).reduce((s: number, x: any) => s + Number(x.count || 0), 0),
);

const groups = computed<any[]>(() => board.value?.groups || []);
const failedJobs = computed<any[]>(() => (board.value?.failed_jobs || []).slice(0, 9));
const alerts = computed<any[]>(() => (board.value?.alerts || []).slice(0, 11));
const rtItems = computed<any[]>(() => dashData.value?.rt?.items || []);
const rtOk = computed(
  () => rtItems.value.filter((it: any) => it.status === 'running' || it.status === 'ok').length,
);
const drLinks = computed<any[]>(() => dr.value?.links || []);

const donut = computed(() => {
  const counter = dashData.value?.db_counter || {};
  const names = dashData.value?.db_counter_display || {};
  const palette = ['#2FE6FF', '#3B82F6', '#A78BFA', '#34D399', '#FBBF24', '#F472B6'];
  const all = Object.keys(counter)
    .map((key) => ({ key, label: String(names[key] ?? key), value: Number(counter[key] || 0) }))
    .filter((x) => x.value > 0)
    .sort((a, b) => b.value - a.value);
  const entries = all.slice(0, 6);
  const rest = all.slice(6).reduce((s, x) => s + x.value, 0);
  if (rest > 0) entries.push({ key: '其他', label: '其他', value: rest });
  const total = entries.reduce((s, x) => s + x.value, 0) || 1;
  let acc = 0;
  const parts: string[] = [];
  const legend = entries.map((e, i) => {
    const start = (acc / total) * 100;
    acc += e.value;
    const end = (acc / total) * 100;
    const color = e.key === '其他' ? '#64748B' : palette[i % palette.length] || '#2FE6FF';
    parts.push(`${color} ${start.toFixed(2)}% ${end.toFixed(2)}%`);
    return { ...e, color, pct: Math.round((e.value / total) * 100) };
  });
  return {
    background: `conic-gradient(${parts.join(', ') || '#1e293b 0 100%'})`,
    legend,
    total: entries.reduce((s, x) => s + x.value, 0),
  };
});

const todayMetrics = computed(() => ({
  objects: dashData.value?.task_count ?? totals.value.total ?? 0,
  jobs: (Number(k.value.success_today) || 0) + (Number(k.value.failed_today) || 0),
  ok: k.value.success_today ?? 0,
  bad: k.value.failed_today ?? 0,
  running: totals.value.running ?? 0,
}));

const tickerText = computed(() => {
  const parts: string[] = [];
  (board.value?.failed_jobs || []).slice(0, 4).forEach((f: any) => {
    parts.push(
      `✖ 备份失败 · ${f.task_name || '-'}${f.host && f.host !== '-' ? ` [${f.host}]` : ''} · ${String(
        f.reason || '',
      ).slice(0, 34)}`,
    );
  });
  (dashData.value?.recent_records || []).slice(0, 10).forEach((r: any) => {
    const ok = r.status === 'success';
    parts.push(
      `${String(r.started_at || '').slice(5, 16)} · ${r.task_name || '-'}${
        r.host_ip && r.host_ip !== '-' ? ` [${r.host_ip}]` : ''
      } ${ok ? '备份成功' : r.status === 'running' ? '执行中' : '失败'} · ${r.size_human || '-'}`,
    );
  });
  (dashData.value?.attention || []).slice(0, 4).forEach((a: any) => {
    parts.push(`⚠ ${a.title || a.kind || '风险'} ${String(a.message || '').slice(0, 40)}`);
  });
  return parts.join('　　') || '暂无动态';
});

function shortTime(s: any): string {
  const t = String(s || '');
  return t ? t.replace('T', ' ').slice(5, 16) : '-';
}

function setLive(state: 'err' | 'ok', msg: string) {
  liveState.value = state;
  liveText.value = msg;
}

async function load() {
  if (loading) return;
  loading = true;
  try {
    const [a, b, c] = await Promise.allSettled([
      screenApi.dashboardFresh(),
      screenApi.board(),
      screenApi.drOverviewLight(),
    ]);
    if (a.status === 'fulfilled') {
      dash.value = a.value || {};
      lastOkAt.value = Date.now();
      setLive('ok', '实时 · 每 5s · 更新 ' + hhmmss(new Date()));
    } else {
      const err: any = a.reason;
      if (err?.response?.status === 401) {
        setLive('err', '会话已过期 · 即将返回登录页');
        return;
      }
      const stale = lastOkAt.value
        ? Math.round((Date.now() - lastOkAt.value) / 1000)
        : null;
      setLive(
        'err',
        `数据获取失败（${err?.message || '网络异常'}）${
          stale != null ? ` · 已 ${stale}s 未更新` : ''
        } · 自动重试中`,
      );
    }
    if (b.status === 'fulfilled') {
      const v: any = b.value;
      board.value = v && v.data ? v.data : v || null;
    }
    if (c.status === 'fulfilled') {
      dr.value = c.value || { links: [] };
    }
  } finally {
    loading = false;
  }
}

async function toggleFullscreen() {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch {
    setLive('ok', liveText.value);
  }
}

function healthColor(): string {
  if (healthScore.value == null) return '#7C8FA8';
  return healthScore.value >= 90 ? '#34D399' : healthScore.value >= 70 ? '#FBBF24' : '#F87171';
}
function rpoColor(): string {
  if (rpoPct.value == null) return '#7C8FA8';
  return rpoPct.value >= 95 ? '#34D399' : rpoPct.value >= 80 ? '#FBBF24' : '#F87171';
}
function linkOk(l: any): boolean {
  return l.status === 'healthy' || l.status === 'active' || l.health === 'ok' || Boolean(l.healthy);
}
function siteName(s: any): string {
  if (s === null || s === undefined || s === '') return '-';
  if (typeof s === 'string') return s;
  if (typeof s === 'object') return s.city || s.name || s.label || s.region || '-';
  return String(s);
}
function siteText(l: any): string {
  const from = siteName(l.primary_site || l.primary_region);
  const to = siteName(l.dr_site || l.dr_region);
  return from === '-' && to === '-' ? '未配置站点' : `${from} → ${to}`;
}

onMounted(() => {
  fullscreenSupported = Boolean(document.fullscreenEnabled);
  void load();
  pollTimer = setInterval(() => {
    if (!document.hidden) void load();
  }, REFRESH_MS);
  clockTimer = setInterval(() => {
    now.value = new Date();
  }, 1000);
});

onUnmounted(() => {
  if (pollTimer) clearInterval(pollTimer);
  if (clockTimer) clearInterval(clockTimer);
});
</script>

<template>
  <PageContainer :card="false" content-class="-m-4">
    <div
      class="min-h-[calc(100vh-96px)] p-4 text-slate-100"
      style="background: radial-gradient(circle at 50% 0%, #0b1e3a 0%, #050b18 60%, #030712 100%)"
    >
      <!-- 顶栏 -->
      <div class="mb-3 flex flex-wrap items-center justify-between gap-3">
        <div class="flex items-center gap-3">
          <div class="text-right leading-tight">
            <div class="text-2xl font-bold tracking-wider text-cyan-100 tabular-nums">
              {{ clockText }}
            </div>
            <div class="text-xs text-slate-400">{{ dateText }}</div>
          </div>
          <button
            v-if="fullscreenSupported"
            class="rounded border border-slate-600 px-2 py-1 text-xs text-slate-300"
            @click="toggleFullscreen"
          >
            全屏显示
          </button>
        </div>
        <div class="text-center">
          <div class="text-[10px] tracking-[0.3em] text-cyan-500">DATA PROTECTION · COMMAND CENTER</div>
          <div class="text-xl font-bold tracking-widest text-white">数据保护指挥中心</div>
        </div>
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <span
            class="rounded-full border px-2 py-1"
            :class="liveState === 'ok' ? 'border-emerald-500 text-emerald-300' : 'border-red-500 text-red-300'"
          >
            <i
              class="mr-1 inline-block h-2 w-2 rounded-full"
              :style="{ background: liveState === 'ok' ? '#34D399' : '#F87171' }"
            ></i>
            {{ liveText }}
          </span>
          <span class="rounded-full border border-slate-600 px-2 py-1">
            <i
              class="mr-1 inline-block h-2 w-2 rounded-full"
              :style="{ background: healthColor() }"
            ></i>
            健康度 {{ healthScore == null ? '--' : Math.round(healthScore) }}
          </span>
          <span class="rounded-full border border-slate-600 px-2 py-1">
            <i
              class="mr-1 inline-block h-2 w-2 rounded-full"
              :style="{ background: rpoColor() }"
            ></i>
            RPO 达标 {{ rpoPct == null ? '--' : `${rpoPct}%` }}
          </span>
        </div>
      </div>

      <div class="grid grid-cols-1 gap-3 xl:grid-cols-12">
        <!-- 左列 -->
        <div class="space-y-3 xl:col-span-3">
          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 text-xs font-semibold text-cyan-300">保护效能</div>
            <div class="grid grid-cols-2 gap-2">
              <div
                v-for="(c, ci) in ringCards"
                :key="ci"
                class="rounded border border-slate-700/60 bg-slate-950/40 p-2"
              >
                <div class="text-[11px] text-slate-400">{{ c.label }}</div>
                <div class="text-xl font-bold" :style="{ color: ringColor(c.pct, c.badWhenHigh) }">
                  {{ c.pct == null ? '—' : `${Math.round(Number(c.pct))}%` }}
                </div>
                <div class="truncate text-[10px] text-slate-500">{{ c.sub }}</div>
              </div>
            </div>
          </div>

          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 flex justify-between text-xs">
              <span class="font-semibold text-cyan-300">备份失败分布</span>
              <span class="text-slate-400">近 7 天 {{ failTotal }} 次</span>
            </div>
            <div v-if="failGroups.length" class="space-y-1.5">
              <div v-for="(x, i) in failGroups" :key="i" class="flex items-center gap-2 text-xs">
                <span class="w-14 text-slate-300">{{ x.label || x.key }}</span>
                <div class="h-1.5 flex-1 overflow-hidden rounded bg-slate-800">
                  <div class="h-full rounded bg-red-400" :style="{ width: `${x.width}%` }"></div>
                </div>
                <span class="w-8 text-right text-slate-400">{{ x.count || 0 }}</span>
              </div>
            </div>
            <div v-else class="text-xs text-emerald-400">暂无失败</div>
          </div>

          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 flex justify-between text-xs">
              <span class="font-semibold text-cyan-300">任务运行态势</span>
              <span class="text-slate-400">
                运行 {{ totals.running || 0 }} · 异常 {{ totals.failed || 0 }}
              </span>
            </div>
            <div v-if="groups.length" class="space-y-1.5">
              <div v-for="g in groups" :key="g.key" class="flex items-center gap-2 text-xs">
                <span class="w-14 text-slate-300">{{ g.label || g.key }}</span>
                <span class="w-8 text-right">{{ g.total || 0 }}</span>
                <span class="w-8 text-right" :class="g.running ? 'text-cyan-300' : 'text-slate-500'">
                  {{ g.running || 0 }}
                </span>
                <span class="w-8 text-right" :class="g.failed ? 'text-red-400' : 'text-slate-500'">
                  {{ g.failed || 0 }}
                </span>
              </div>
            </div>
            <div v-else class="text-xs text-slate-500">暂无任务数据</div>
          </div>

          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-1 flex justify-between text-xs">
              <span class="font-semibold text-cyan-300">备份趋势</span>
              <span class="text-slate-400">{{ trend.length ? `近 ${trend.length} 天` : '' }}</span>
            </div>
            <template v-if="trendBars.length">
              <div class="flex h-[120px] items-end gap-1">
                <div
                  v-for="(b, bi) in trendBars"
                  :key="bi"
                  class="flex h-full flex-1 flex-col items-center justify-end gap-0.5"
                >
                  <div class="flex h-[88px] w-full max-w-[18px] flex-col-reverse">
                    <div :style="{ height: `${b.okPct}%`, background: '#2FE6FF' }"></div>
                    <div :style="{ height: `${b.failPct}%`, background: '#F87171' }"></div>
                  </div>
                  <div class="text-[9px] text-slate-500">{{ b.date }}</div>
                </div>
              </div>
              <div class="mt-1 flex gap-3 text-[10px] text-slate-500">
                <span><i class="mr-1 inline-block h-1.5 w-1.5 bg-cyan-400"></i>成功</span>
                <span><i class="mr-1 inline-block h-1.5 w-1.5 bg-red-400"></i>失败</span>
                <span>峰值 {{ trendMax }} 次/天</span>
              </div>
            </template>
            <div v-else class="py-4 text-center text-xs text-slate-500">暂无趋势数据</div>
          </div>
        </div>

        <!-- 中列 -->
        <div class="space-y-3 xl:col-span-6">
          <div class="rounded-lg border border-cyan-700/50 bg-slate-900/60 p-3">
            <div class="mb-2 text-xs font-semibold text-cyan-300">全域保护指数</div>
            <div class="flex flex-wrap items-center justify-center gap-6 py-2">
              <div class="relative flex h-40 w-40 items-center justify-center">
                <svg class="absolute inset-0 h-full w-full -rotate-90" viewBox="0 0 160 160">
                  <circle cx="80" cy="80" fill="none" r="70" stroke="rgba(255,255,255,.08)" stroke-width="8" />
                  <circle
                    cx="80"
                    cy="80"
                    fill="none"
                    pathLength="100"
                    r="70"
                    stroke="#2FE6FF"
                    stroke-linecap="round"
                    stroke-width="8"
                    :style="{ strokeDasharray: `${idxPct} 100` }"
                  />
                </svg>
                <div class="text-center">
                  <div class="text-4xl font-bold text-cyan-100">
                    {{ idx == null ? '--' : Math.round(idx) }}
                    <span class="text-base">%</span>
                  </div>
                  <div class="text-[11px] text-slate-400">综合保护指数</div>
                </div>
              </div>
              <div class="max-w-[360px] text-xs text-slate-400">
                <div class="mb-2">
                  {{
                    idx == null
                      ? '等待保护数据'
                      : k.success_24h != null
                        ? `成功率 ${k.success_rate == null ? '-' : `${k.success_rate}%`} × 60% + 覆盖率 ${
                            k.protect_rate == null ? '-' : `${k.protect_rate}%`
                          } × 40%`
                        : '成功率 × 60% + 覆盖率 × 40%'
                  }}
                </div>
                <div class="grid grid-cols-2 gap-2">
                  <div class="rounded bg-slate-950/50 p-2">
                    <div class="text-lg font-bold text-cyan-200">{{ rtItems.length }}</div>
                    <div class="text-[10px] text-slate-500">实时保护任务</div>
                  </div>
                  <div class="rounded bg-slate-950/50 p-2">
                    <div class="text-lg font-bold text-cyan-200">{{ dashData.record_count ?? 0 }}</div>
                    <div class="text-[10px] text-slate-500">可用恢复点</div>
                  </div>
                  <div class="rounded bg-slate-950/50 p-2">
                    <div class="text-lg font-bold text-emerald-300">{{ k.success_today ?? 0 }}</div>
                    <div class="text-[10px] text-slate-500">今日成功</div>
                  </div>
                  <div class="rounded bg-slate-950/50 p-2">
                    <div class="text-lg font-bold" :class="Number(k.failed_today) > 0 ? 'text-red-400' : 'text-slate-300'">
                      {{ k.failed_today ?? 0 }}
                    </div>
                    <div class="text-[10px] text-slate-500">今日失败</div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 flex justify-between text-xs">
              <span class="font-semibold text-cyan-300">实时保护 / 容灾链路</span>
              <span class="text-slate-400">实时 {{ rtItems.length }} · 容灾 {{ drLinks.length }}</span>
            </div>
            <div class="mb-2 flex gap-4 text-xs text-slate-400">
              <span>实时任务 <b class="text-slate-100">{{ rtItems.length }}</b></span>
              <span>
                运行 / 异常
                <b :class="rtItems.length - rtOk ? 'text-red-400' : 'text-emerald-300'">
                  {{ rtOk }}<template v-if="rtItems.length - rtOk"> / {{ rtItems.length - rtOk }}</template>
                </b>
              </span>
              <span>容灾链路 <b class="text-purple-300">{{ drLinks.length }}</b></span>
            </div>
            <div class="max-h-[150px] space-y-1 overflow-auto">
              <div
                v-for="(it, i) in rtItems.slice(0, 6)"
                :key="i"
                class="flex items-center gap-2 rounded bg-slate-950/40 px-2 py-1 text-xs"
              >
                <span
                  class="rounded px-1.5 py-0.5 text-[10px]"
                  :class="
                    it.status === 'running' || it.status === 'ok'
                      ? 'bg-emerald-900 text-emerald-300'
                      : it.status === 'degraded'
                        ? 'bg-yellow-900 text-yellow-300'
                        : 'bg-red-900 text-red-300'
                  "
                >
                  {{
                    it.status === 'running' || it.status === 'ok'
                      ? '运行中'
                      : it.status === 'degraded'
                        ? '降级'
                        : '异常'
                  }}
                </span>
                <span class="text-slate-200">{{ it.name }}</span>
                <span class="ml-auto truncate text-[10px] text-slate-500">
                  {{ [it.host_ip, it.biz_system].filter((x: any) => x && x !== '-').join(' · ') }}
                </span>
              </div>
              <div
                v-for="(l, i) in drLinks.slice(0, 3)"
                :key="`l-${i}`"
                class="flex items-center gap-2 rounded bg-slate-950/40 px-2 py-1 text-xs"
              >
                <span
                  class="rounded px-1.5 py-0.5 text-[10px]"
                  :class="linkOk(l) ? 'bg-cyan-900 text-cyan-300' : 'bg-red-900 text-red-300'"
                >
                  容灾
                </span>
                <span class="text-slate-200">{{ l.name || l.link_name || '-' }}</span>
                <span class="ml-auto truncate text-[10px] text-slate-500">{{ siteText(l) }}</span>
              </div>
              <div v-if="rtItems.length === 0 && drLinks.length === 0" class="py-3 text-center text-xs text-slate-500">
                暂无实时保护任务
              </div>
            </div>
          </div>

          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 flex justify-between text-xs">
              <span class="font-semibold text-cyan-300">备份失败作业</span>
              <span :class="failedJobs.length ? 'text-red-400' : 'text-emerald-400'">
                {{ failedJobs.length ? `未恢复 ${failedJobs.length} 条` : '无失败' }}
              </span>
            </div>
            <div class="max-h-[190px] overflow-auto">
              <table class="w-full text-xs">
                <thead>
                  <tr class="text-left text-slate-500">
                    <th class="py-1 font-normal">时间</th>
                    <th class="py-1 font-normal">任务</th>
                    <th class="py-1 font-normal">主机</th>
                    <th class="py-1 font-normal">类型</th>
                    <th class="py-1 font-normal">失败原因</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="failedJobs.length === 0">
                    <td class="py-3 text-center text-emerald-400" colspan="5">暂无未恢复的失败作业</td>
                  </tr>
                  <tr v-for="(r, i) in failedJobs" :key="i" class="border-t border-slate-800">
                    <td class="py-1 pr-1 text-slate-400">{{ shortTime(r.started_at) }}</td>
                    <td class="py-1 pr-1 text-slate-200">{{ r.task_name || '-' }}</td>
                    <td class="py-1 pr-1 text-slate-400">{{ r.host || '-' }}</td>
                    <td class="py-1 pr-1 text-slate-400">{{ r.group || '-' }}</td>
                    <td class="py-1 text-red-300" :title="r.reason || ''">{{ r.reason || '未返回失败原因' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <!-- 右列 -->
        <div class="space-y-3 xl:col-span-3">
          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 text-xs font-semibold text-cyan-300">今日作业概览</div>
            <div class="mb-2 grid grid-cols-2 gap-2 text-center">
              <div class="rounded bg-slate-950/40 p-2">
                <div class="text-xl font-bold text-cyan-200">{{ todayMetrics.objects }}</div>
                <div class="text-[10px] text-slate-500">保护对象</div>
              </div>
              <div class="rounded bg-slate-950/40 p-2">
                <div class="text-xl font-bold text-cyan-200">{{ todayMetrics.jobs }}</div>
                <div class="text-[10px] text-slate-500">今日作业（成功+失败）</div>
              </div>
            </div>
            <div class="grid grid-cols-3 gap-2 text-center text-xs">
              <div class="rounded bg-slate-950/40 p-1.5">
                <div class="font-bold text-emerald-300">{{ todayMetrics.ok }}</div>
                <div class="text-[10px] text-slate-500">今日成功</div>
              </div>
              <div class="rounded bg-slate-950/40 p-1.5">
                <div class="font-bold text-red-400">{{ todayMetrics.bad }}</div>
                <div class="text-[10px] text-slate-500">今日失败</div>
              </div>
              <div class="rounded bg-slate-950/40 p-1.5">
                <div class="font-bold text-cyan-300">{{ todayMetrics.running }}</div>
                <div class="text-[10px] text-slate-500">运行中</div>
              </div>
            </div>
          </div>

          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 flex justify-between text-xs">
              <span class="font-semibold text-cyan-300">保护对象分布</span>
              <span class="text-slate-500">按维度</span>
            </div>
            <div class="flex items-center gap-4">
              <div class="relative h-28 w-28 shrink-0">
                <div class="h-full w-full rounded-full" :style="{ background: donut.background }"></div>
                <div
                  class="absolute inset-[22%] flex flex-col items-center justify-center rounded-full"
                  style="background: #0b1220"
                >
                  <div class="text-lg font-bold text-slate-100">{{ donut.total }}</div>
                  <div class="text-[10px] text-slate-500">对象</div>
                </div>
              </div>
              <div class="min-w-0 flex-1 space-y-1">
                <div v-for="(e, i) in donut.legend" :key="i" class="flex items-center gap-1.5 text-[11px]">
                  <i class="inline-block h-2 w-2 shrink-0 rounded-sm" :style="{ background: e.color }"></i>
                  <span class="truncate text-slate-300">{{ e.label }}</span>
                  <span class="ml-auto text-slate-400">{{ e.value }}</span>
                  <span class="w-8 text-right text-slate-500">{{ e.pct }}%</span>
                </div>
                <div v-if="!donut.legend.length" class="text-xs text-slate-500">暂无保护对象</div>
              </div>
            </div>
          </div>

          <div class="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3">
            <div class="mb-2 flex justify-between text-xs">
              <span class="font-semibold text-cyan-300">实时告警</span>
              <span :class="alerts.length ? 'text-red-400' : 'text-emerald-400'">
                {{ alerts.length ? `${alerts.length} 条` : '正常' }}
              </span>
            </div>
            <div class="max-h-[220px] overflow-auto">
              <table class="w-full text-xs">
                <thead>
                  <tr class="text-left text-slate-500">
                    <th class="py-1 font-normal">发生时间</th>
                    <th class="py-1 font-normal">范围</th>
                    <th class="py-1 font-normal">地点</th>
                    <th class="py-1 font-normal">告警类型</th>
                    <th class="py-1 font-normal">状态</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-if="alerts.length === 0">
                    <td class="py-3 text-center text-emerald-400" colspan="5">当前暂无告警</td>
                  </tr>
                  <tr v-for="(a, i) in alerts" :key="i" class="border-t border-slate-800">
                    <td class="py-1 pr-1 text-slate-400">{{ shortTime(a.time) }}</td>
                    <td class="py-1 pr-1 text-slate-200">{{ a.scope || '-' }}</td>
                    <td class="py-1 pr-1 text-slate-400">{{ a.location || '-' }}</td>
                    <td class="py-1 pr-1 text-slate-300" :title="a.detail || ''">{{ a.type || '-' }}</td>
                    <td class="py-1">
                      <span
                        class="rounded px-1 py-0.5 text-[10px]"
                        :class="a.level === 'high' ? 'bg-red-900 text-red-300' : 'bg-yellow-900 text-yellow-300'"
                      >
                        {{ a.status || '-' }}
                      </span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>

      <!-- 底部跑马灯 -->
      <div class="mt-3 flex items-center gap-2 overflow-hidden rounded-lg border border-slate-700/60 bg-slate-900/70 px-3 py-1.5 text-xs">
        <span class="shrink-0 rounded bg-cyan-900/60 px-1.5 py-0.5 text-cyan-300">实时动态</span>
        <div class="min-w-0 flex-1 truncate text-slate-400">{{ tickerText }}</div>
      </div>
    </div>
  </PageContainer>
</template>
