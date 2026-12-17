<script lang="ts" setup>
/**
 * /dashboard 仪表看板（旧 dashboard.html + app.js 268–900）。
 * 数据源：GET /api/dashboard、GET /api/system/storage-safety（落点安全横幅）。
 */
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';

import { Alert, Button, Modal, Progress, Tag } from 'ant-design-vue';

import { backupApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import { formatDateTime, formatDuration } from '#/utils/aidbm';

defineOptions({ name: 'AidbmBackupDashboardPage' });

const router = useRouter();

const loading = ref(false);
const dash = ref<any>({});

// ---- 落点安全横幅（按 severity|path 只提示一次；可永久关闭，设置页可重置） ----
const BANNER_KEY = 'aidbm_storage_banner_acked_v1';
const BANNER_OFF_KEY = 'aidbm_storage_banner_off_v1';
const bannerVisible = ref(false);
const bannerText = ref('');
const bannerSeverity = ref<'critical' | 'warning'>('warning');
let bannerKey = '';

function readAcked(): string[] {
  try {
    const v = JSON.parse(localStorage.getItem(BANNER_KEY) || '[]');
    return Array.isArray(v) ? v : [];
  } catch {
    return [];
  }
}

function dismissBanner() {
  bannerVisible.value = false;
  try {
    localStorage.setItem(BANNER_OFF_KEY, '1');
    if (bannerKey) {
      const acked = readAcked().filter((k) => k !== bannerKey);
      acked.push(bannerKey);
      localStorage.setItem(BANNER_KEY, JSON.stringify(acked.slice(-10)));
    }
  } catch {
    /* 隐私模式下存不了就每次提示，不阻断 */
  }
}

async function checkStorageSafety() {
  try {
    if (localStorage.getItem(BANNER_OFF_KEY) === '1') return;
  } catch {
    /* ignore */
  }
  try {
    const r: any = await backupApi.storageSafety();
    const sev = r?.severity || 'ok';
    if (sev !== 'critical' && sev !== 'warning') return;
    bannerKey = `${sev}|${r?.path || ''}`;
    if (readAcked().includes(bannerKey)) return;
    bannerSeverity.value = sev;
    bannerText.value = r?.message || '';
    bannerVisible.value = true;
  } catch {
    /* 评估失败不打扰用户 */
  }
}

async function load() {
  loading.value = true;
  try {
    dash.value = (await backupApi.dashboard()) || {};
    attPage.value = 1;
  } catch {
    /* 请求层已提示 */
  } finally {
    loading.value = false;
  }
  void checkStorageSafety();
}

// ---- 顶部 KPI ----
const healthColor = computed(() => {
  const h = Number(dash.value?.health_score || 0);
  return h >= 80 ? '#10b981' : h >= 50 ? '#f59e0b' : '#ef4444';
});
const sizeText = computed(() => {
  const d = dash.value || {};
  return d.total_size_human && d.total_size_human !== '0 B'
    ? d.total_size_human
    : `${Number(d.total_size_gb || 0).toFixed(2)} GB`;
});
const sr24 = computed(() => dash.value?.success_rate_24h || {});
const prot = computed(() => dash.value?.protection || {});
const rpo = computed(() => dash.value?.rpo || {});
const rec = computed(() => dash.value?.recovery || {});
const attentionAll = computed<any[]>(() => dash.value?.attention || []);
const highRisk = computed(
  () => attentionAll.value.filter((a: any) => a.severity === 'high').length,
);

// ---- 需要关注：每页 3 条 ----
const attPage = ref(1);
const ATT_PAGE_SIZE = 3;
const attPages = computed(() =>
  Math.max(1, Math.ceil(attentionAll.value.length / ATT_PAGE_SIZE)),
);
const attPageItems = computed(() => {
  const start = (attPage.value - 1) * ATT_PAGE_SIZE;
  return attentionAll.value.slice(start, start + ATT_PAGE_SIZE);
});
const SEV_CLS: Record<string, string> = {
  high: 'border-l-4 border-l-red-500',
  medium: 'border-l-4 border-l-yellow-500',
  low: 'border-l-4 border-l-gray-300',
};

function prevAttention() {
  if (attPage.value > 1) attPage.value -= 1;
}
function nextAttention() {
  if (attPage.value < attPages.value) attPage.value += 1;
}

function severityText(sev: string) {
  return sev === 'high' ? '高' : sev === 'medium' ? '中' : '低';
}
function severityColor(sev: string) {
  return sev === 'high' ? 'error' : sev === 'medium' ? 'warning' : 'default';
}

function gotoAttention(a: any) {
  if (a?.task_id) router.push({ path: '/tasks', query: { focus: a.task_id } });
}

// ---- 趋势 ----
const trend = computed<any[]>(() => dash.value?.trend || []);
const trendMax = computed(() =>
  Math.max(1, ...trend.value.map((b: any) => Number(b.total || 0))),
);
function trendHeight(v: any) {
  const n = Number(v || 0);
  if (n <= 0) return '0%';
  return `${Math.max(2, Math.round((n / trendMax.value) * 100))}%`;
}

// ---- 分布 ----
const dbEntries = computed(() => {
  const counter = dash.value?.db_counter || {};
  const names = dash.value?.db_counter_display || {};
  const total = Object.values(counter).reduce(
    (sum: number, v: any) => sum + Number(v || 0),
    0,
  );
  return Object.entries(names).map(([key, label]) => {
    const value = Number(counter[key] || 0);
    return {
      key,
      label: String(label),
      value,
      pct: total > 0 ? Math.round((value / total) * 100) : 0,
    };
  });
});
const STATUS_COLOR: Record<string, string> = {
  success: '#10b981',
  simulated: '#3b82f6',
  running: '#f59e0b',
  failed: '#ef4444',
  never: '#94a3b8',
};
const statusEntries = computed(() => {
  const counter = dash.value?.status_counter || {};
  const names = dash.value?.status_counter_display || {};
  const total = Object.values(counter).reduce(
    (sum: number, v: any) => sum + Number(v || 0),
    0,
  );
  return Object.entries(names).map(([key, label]) => {
    const value = Number(counter[key] || 0);
    return {
      key,
      label: String(label),
      value,
      pct: total > 0 ? Math.round((value / total) * 100) : 0,
      color: STATUS_COLOR[key] || '#94a3b8',
    };
  });
});

function gotoDbType(key: string) {
  router.push({ path: '/tasks', query: { db_type: key } });
}
function gotoStatus(key: string) {
  router.push({ path: '/records', query: { status: key } });
}

function scrollToAttention() {
  document
    .getElementById('attentionCard')
    ?.scrollIntoView({ behavior: 'smooth' });
}

// ---- 健康分项 ----
const healthItems = computed(() => {
  const lines: string[] = Array.isArray(dash.value?.health_details)
    ? dash.value.health_details
    : [];
  return lines
    .map((line) => {
      const m = String(line).match(/^([^:]+):\s*(\d+)\/(\d+)(?:\s*\((.+)\))?/);
      if (!m) return null;
      const got = Number(m[2]);
      const max = Number(m[3]);
      return {
        label: String(m[1]).trim(),
        got,
        max,
        tail: m[4] || '',
        pct: max > 0 ? Math.round((got / max) * 100) : 0,
      };
    })
    .filter(Boolean) as Array<{
    got: number;
    label: string;
    max: number;
    pct: number;
    tail: string;
  }>;
});
function healthStroke(pct: number) {
  return pct >= 80 ? '#10b981' : pct >= 50 ? '#f59e0b' : '#ef4444';
}

// ---- 可信度指标 ----
const trust = computed(() => {
  const d = dash.value || {};
  const dr = d.drills || {};
  const rp = d.replication || {};
  const wow = d.wow || {};
  const ob = d.objects || {};
  const inL = ob.instance || {};
  const dbL = ob.db || {};
  const cur = wow.current || {};
  const prev = wow.previous || {};

  const drillTail: string[] = [];
  if (dr.finished) drillTail.push(`${dr.passed || 0}/${dr.finished} 次通过`);
  if (dr.last_at) drillTail.push(`最近 ${formatDateTime(dr.last_at)}`);
  if (dr.is_overdue)
    drillTail.push(dr.overdue_days == null ? '从未演练' : `超期 ${dr.overdue_days} 天`);

  let repTail = '';
  if (!rp.has_remote_target) repTail = '未启用远端存储目标';
  else {
    repTail = `近 ${rp.window_days || 7} 天 ${rp.replicated || 0}/${rp.total || 0} 已复制${
      rp.not_replicated ? `，${rp.not_replicated} 未复制` : ''
    }`;
  }

  const delta = wow.delta_pp;
  const wowTail = `本周 ${cur.rate_pct == null ? '-' : `${cur.rate_pct}%`} · 上周 ${
    prev.rate_pct == null ? '-' : `${prev.rate_pct}%`
  }`;

  return {
    drillRate: dr.pass_rate_pct == null ? '暂无演练' : `${dr.pass_rate_pct}%`,
    drillTail: drillTail.join(' · ') || '尚无演练记录',
    drillRisk: Boolean(dr.is_overdue),
    repRate: rp.rate_pct == null ? (rp.has_remote_target ? '-' : '未配置') : `${rp.rate_pct}%`,
    repTail,
    repRisk: Boolean(rp.not_replicated) || !rp.has_remote_target,
    wowText:
      delta == null
        ? cur.rate_pct == null
          ? '-'
          : `${cur.rate_pct}%`
        : `${delta >= 0 ? '+' : ''}${delta}pp`,
    wowDelta: delta as any,
    wowTail,
    wowRisk: delta != null && delta < 0,
    objCov: inL.rate_pct == null ? '-' : `${inL.rate_pct}%`,
    objTail: `实例 ${inL.covered || 0}/${inL.total || 0} · 库 ${dbL.covered || 0}/${dbL.total || 0}`,
    objRisk: Boolean(inL.uncovered || dbL.uncovered),
  };
});

// ---- 指标明细弹窗 ----
const metricOpen = ref(false);
const metricKind = ref('');
const METRIC_TITLES: Record<string, string> = {
  drills: '恢复演练通过率 · 明细',
  replication: '副本/异地复制成功率 · 明细',
  wow: '成功率环比 · 近两周对比',
  objects: '保护对象覆盖率 · 未覆盖清单',
};
const metricTitle = computed(() => METRIC_TITLES[metricKind.value] || '指标明细');
function openMetric(kind: string) {
  if (!METRIC_TITLES[kind]) return;
  metricKind.value = kind;
  metricOpen.value = true;
}

function relTime(iso: any): string {
  if (!iso) return '';
  const t = new Date(String(iso).replace(' ', 'T'));
  if (Number.isNaN(t.getTime())) return formatDateTime(iso);
  const diff = Math.round((t.getTime() - Date.now()) / 60_000);
  if (diff <= 0) return '即将执行';
  if (diff < 60) return `${diff} 分钟后`;
  if (diff < 1440) return `${Math.floor(diff / 60)} 小时后`;
  return `${Math.floor(diff / 1440)} 天后`;
}

function shortDur(sec: any): string {
  const n = Number(sec);
  if (!Number.isFinite(n)) return '';
  if (n < 60) return `${n} 秒`;
  if (n < 3600) return `${Math.floor(n / 60)} 分钟`;
  return `${(n / 3600).toFixed(1)} 小时`;
}

const recentColumns = [
  '任务名称',
  '业务系统',
  '备份类型',
  '备份 IP',
  '备份模式',
  '备份时长',
  '备份量大小',
  '状态',
  '备份时间',
];

function statusTagColor(s: string) {
  return s === 'success'
    ? 'success'
    : s === 'failed'
      ? 'error'
      : s === 'running'
        ? 'processing'
        : s === 'simulated'
          ? 'warning'
          : 'default';
}
function statusText(s: string) {
  return (
    {
      success: '成功',
      failed: '失败',
      running: '运行中',
      simulated: '仿真',
      cancelled: '已停止',
      never: '未运行',
    } as Record<string, string>
  )[s] || s;
}

onMounted(load);
</script>

<template>
  <PageContainer :card="false" subtitle="备份任务与记录总览" title="仪表看板">
    <template #extra>
      <Button :loading="loading" @click="load">刷新</Button>
      <Button @click="router.push('/tasks')">新建备份任务</Button>
      <Button @click="router.push('/restore')">发起恢复</Button>
      <Button @click="router.push('/drills')">恢复演练</Button>
      <a
        class="inline-flex h-8 items-center rounded border px-3 text-sm"
        href="/ui/screen"
        rel="noopener"
        target="_blank"
      >
        进入大屏
      </a>
    </template>

    <Alert
      v-if="bannerVisible"
      class="mb-3"
      :message="bannerText"
      show-icon
      :type="bannerSeverity === 'critical' ? 'error' : 'warning'"
    >
      <template #action>
        <a class="mr-2 text-sm" href="/ui/settings#storageSafetyCard">立即处理</a>
        <Button size="small" @click="dismissBanner">知道了</Button>
      </template>
    </Alert>

    <!-- 顶部 5 张 KPI 卡 -->
    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-5">
      <div class="cursor-pointer rounded border p-3" @click="router.push('/tasks')">
        <div class="text-xs text-gray-500">数据库备份任务</div>
        <div class="text-2xl font-semibold">{{ dash.db_task_count ?? 0 }}</div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="router.push('/file_backup')">
        <div class="text-xs text-gray-500">文件备份任务</div>
        <div class="text-2xl font-semibold">{{ dash.file_task_count ?? 0 }}</div>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-gray-500">累计备份体积</div>
        <div class="text-2xl font-semibold">{{ sizeText }}</div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="router.push('/records?status=failed')">
        <div class="text-xs text-gray-500">近 24h 备份成功率</div>
        <div class="text-2xl font-semibold">
          {{ sr24.rate == null ? '-' : `${sr24.rate}%` }}
        </div>
        <div class="text-xs text-gray-500">
          {{
            sr24.total
              ? `成功 ${sr24.success} / 共 ${sr24.total} 次（失败 ${sr24.failed}）`
              : '近 24h 无备份执行'
          }}
        </div>
      </div>
      <div class="rounded border p-3">
        <div class="text-xs text-gray-500">综合健康评分</div>
        <div class="text-2xl font-semibold" :style="{ color: healthColor }">
          {{ dash.health_score ?? 0 }}<span class="text-sm text-gray-400">/100</span>
        </div>
      </div>
    </div>

    <!-- 保护对象 + 保护态势 -->
    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-5">
      <div class="cursor-pointer rounded border p-3" @click="router.push('/object_storage')">
        <div class="text-xs text-gray-500">对象存储备份任务</div>
        <div class="text-2xl font-semibold">{{ dash.os_task_count ?? 0 }}</div>
        <div class="text-xs text-gray-500">MinIO / OSS / COS / S3 兼容 · 点击配置任务</div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="router.push('/vm')">
        <div class="text-xs text-gray-500">虚拟机备份（受保护）</div>
        <div class="text-2xl font-semibold">{{ dash.vm_summary?.protected ?? 0 }}</div>
        <div class="text-xs text-gray-500">
          {{
            dash.vm_summary?.protected
              ? `已纳管平台 ${dash.vm_summary?.hypervisors ?? 0} · 恢复点 ${dash.vm_summary?.recovery_points ?? 0}`
              : '尚未纳管虚拟化平台 · 点击配置'
          }}
        </div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="router.push('/tasks')">
        <div class="text-xs text-gray-500">已保护 / 启用任务</div>
        <div class="text-2xl font-semibold">
          {{ prot.protected ?? 0 }}/{{ prot.enabled ?? 0 }}
        </div>
        <div class="text-xs text-gray-500">{{ prot.coverage_pct ?? 0 }}%</div>
      </div>
      <div
        class="cursor-pointer rounded border p-3"
        @click="scrollToAttention"
      >
        <div class="text-xs text-gray-500">RPO 合规率</div>
        <div class="text-2xl font-semibold">{{ rpo.rate_pct ?? 0 }}%</div>
        <div class="text-xs text-gray-500">{{ rpo.violated ?? 0 }} 个任务超出 RPO</div>
      </div>
      <div
        class="cursor-pointer rounded border p-3"
        @click="scrollToAttention"
      >
        <div class="text-xs text-gray-500">待处理风险</div>
        <div class="text-2xl font-semibold">{{ highRisk }}</div>
        <div class="text-xs text-gray-500">{{ highRisk ? '需立即处理' : '无高危项' }}</div>
      </div>
    </div>

    <!-- 可信度与恢复能力 -->
    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-5">
      <div class="cursor-pointer rounded border p-3" @click="router.push('/restore_records')">
        <div class="text-xs text-gray-500">可用恢复点</div>
        <div class="text-2xl font-semibold">{{ rec.points ?? 0 }}</div>
        <div class="text-xs text-gray-500">
          {{ rec.latest_at ? `最新 ${formatDateTime(rec.latest_at)}` : '暂无恢复点' }}
        </div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="openMetric('drills')">
        <div class="text-xs text-gray-500">恢复演练通过率</div>
        <div class="text-2xl font-semibold">{{ trust.drillRate }}</div>
        <div class="text-xs" :class="trust.drillRisk ? 'text-red-500' : 'text-gray-500'">
          {{ trust.drillTail }}
        </div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="openMetric('replication')">
        <div class="text-xs text-gray-500">副本/异地复制成功率</div>
        <div class="text-2xl font-semibold">{{ trust.repRate }}</div>
        <div class="text-xs" :class="trust.repRisk ? 'text-red-500' : 'text-gray-500'">
          {{ trust.repTail }}
        </div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="openMetric('wow')">
        <div class="text-xs text-gray-500">成功率环比（本周 vs 上周）</div>
        <div
          class="text-2xl font-semibold"
          :class="
            trust.wowDelta == null
              ? ''
              : trust.wowDelta > 0
                ? 'text-green-600'
                : trust.wowDelta < 0
                  ? 'text-red-500'
                  : ''
          "
        >
          {{ trust.wowText }}
        </div>
        <div class="text-xs text-gray-500">{{ trust.wowTail }}</div>
      </div>
      <div class="cursor-pointer rounded border p-3" @click="openMetric('objects')">
        <div class="text-xs text-gray-500">保护对象覆盖率（实例/库）</div>
        <div class="text-2xl font-semibold">{{ trust.objCov }}</div>
        <div class="text-xs" :class="trust.objRisk ? 'text-red-500' : 'text-gray-500'">
          {{ trust.objTail }}
        </div>
      </div>
    </div>

    <!-- 趋势 + 需要关注 -->
    <div class="mb-3 grid grid-cols-1 gap-3 md:grid-cols-3">
      <div class="rounded border p-3 md:col-span-2">
        <div class="mb-2 flex items-center justify-between">
          <span class="text-sm font-semibold">近 7 天备份趋势</span>
          <span class="text-xs text-gray-500">按开始时间统计</span>
        </div>
        <div v-if="trend.length" class="flex items-end gap-2" style="height: 150px">
          <div
            v-for="b in trend"
            :key="b.date"
            class="flex h-full flex-1 flex-col items-center justify-end gap-1"
          >
            <div class="text-[10px] text-gray-500">{{ b.total || '' }}</div>
            <div class="flex w-full max-w-[24px] flex-col-reverse" style="height: 100px">
              <div :style="{ height: trendHeight(b.success), background: '#10b981' }"></div>
              <div :style="{ height: trendHeight(b.failed), background: '#ef4444' }"></div>
            </div>
            <div class="text-[10px] text-gray-400">{{ String(b.date || '').slice(5) }}</div>
          </div>
        </div>
        <div v-else class="py-8 text-center text-sm text-gray-400">暂无趋势数据</div>
        <div class="mt-2 flex gap-3 text-xs text-gray-500">
          <span><i class="mr-1 inline-block h-2 w-2" style="background: #10b981"></i>成功</span>
          <span><i class="mr-1 inline-block h-2 w-2" style="background: #ef4444"></i>失败</span>
          <span>峰值 {{ trendMax }} 次/天</span>
        </div>
      </div>
      <div class="rounded border p-3">
        <div class="mb-2 flex items-center justify-between">
          <span id="attentionCard" class="text-sm font-semibold">需要关注</span>
          <span class="flex items-center gap-2 text-xs">
            <a
              v-if="(dash.alerts?.total || dash.alerts?.critical || dash.alerts?.high) > 0"
              class="text-red-500"
              href="/ui/alert"
            >
              告警 {{ dash.alerts?.critical || 0 }}/{{ dash.alerts?.high || 0 }}
            </a>
            <a class="text-teal-600" href="/ui/tasks">任务管理 →</a>
          </span>
        </div>
        <div v-if="attPageItems.length" class="space-y-2">
          <div
            v-for="(a, ai) in attPageItems"
            :key="ai"
            class="cursor-pointer rounded border p-2"
            :class="SEV_CLS[a.severity] || SEV_CLS.low"
            @click="gotoAttention(a)"
          >
            <div class="flex items-center gap-2 text-sm font-medium">
              <Tag :color="severityColor(a.severity)" class="m-0">
                {{ severityText(a.severity) }}
              </Tag>
              {{ a.title || '-' }}
            </div>
            <div class="mt-1 text-xs text-gray-500">{{ a.detail || '' }}</div>
          </div>
        </div>
        <div v-else class="py-6 text-center text-sm text-green-600">暂无需要关注的事项</div>
        <div
          v-if="attentionAll.length > ATT_PAGE_SIZE"
          class="mt-2 flex items-center justify-between text-xs text-gray-500"
        >
          <span>共 {{ attentionAll.length }} 条 · 第 {{ attPage }} / {{ attPages }} 页</span>
          <div class="flex gap-1">
            <Button :disabled="attPage <= 1" size="small" @click="prevAttention">上一页</Button>
            <Button :disabled="attPage >= attPages" size="small" @click="nextAttention">下一页</Button>
          </div>
        </div>
      </div>
    </div>

    <!-- 容量 / 实时 / 即将执行 -->
    <div class="mb-3 grid grid-cols-1 gap-3 md:grid-cols-3">
      <div class="rounded border p-3">
        <div class="mb-2 text-sm font-semibold">容量与增长</div>
        <template v-if="dash.capacity && dash.capacity.total_bytes != null">
          <div class="mb-1 text-xs text-gray-500">备份目录所在磁盘</div>
          <Progress
            :percent="Number(dash.capacity.used_pct || 0)"
            :show-info="false"
            :stroke-color="
              (dash.capacity.used_pct || 0) >= 90
                ? '#ef4444'
                : (dash.capacity.used_pct || 0) >= 70
                  ? '#f59e0b'
                  : '#10b981'
            "
          />
          <div class="mb-2 flex justify-between text-xs text-gray-500">
            <b>{{ dash.capacity.used_pct || 0 }}%</b>
            <span>
              已用 {{ dash.capacity.used_human || '-' }} / 可用 {{ dash.capacity.free_human || '-' }}
            </span>
          </div>
          <div class="grid grid-cols-3 gap-2 text-xs">
            <div>
              <div class="text-gray-500">备份产物</div>
              <b>{{ dash.capacity.backup_human || '-' }}</b>
            </div>
            <div>
              <div class="text-gray-500">近 7 天增量</div>
              <b>{{ dash.capacity.growth_7d_human || '-' }}</b>
            </div>
            <div>
              <div class="text-gray-500">预计可用</div>
              <b>
                {{
                  dash.capacity.eta_days == null
                    ? '—'
                    : dash.capacity.eta_days > 3650
                      ? '> 10 年'
                      : `${dash.capacity.eta_days} 天`
                }}
              </b>
            </div>
          </div>
        </template>
        <div v-else class="py-6 text-center text-sm text-gray-400">暂无容量数据</div>
      </div>
      <div class="rounded border p-3">
        <div class="mb-2 flex items-center justify-between">
          <span class="text-sm font-semibold">实时保护</span>
          <a class="text-xs text-teal-600" href="/ui/realtime">详情 →</a>
        </div>
        <template v-if="dash.rt && dash.rt.total">
          <div class="mb-2 text-xs text-gray-500">
            正常 {{ dash.rt.running || 0 }} · 异常 {{ dash.rt.degraded || 0 }} · 共 {{ dash.rt.total }} 个
          </div>
          <div
            v-for="(it, ri) in dash.rt.items || []"
            :key="ri"
            class="flex items-center gap-2 border-b py-1 text-sm last:border-b-0"
          >
            <span
              class="inline-block h-2 w-2 rounded-full"
              :style="{ background: it.status === 'running' ? '#10b981' : '#ef4444' }"
            ></span>
            <span class="font-medium">{{ it.name }}</span>
            <span class="ml-auto max-w-[46%] truncate text-xs text-gray-500" :title="it.reason || ''">
              {{ String(it.reason || it.status || '').slice(0, 28) }}
            </span>
          </div>
        </template>
        <div v-else class="py-6 text-center text-sm text-gray-400">未启用实时保护任务</div>
      </div>
      <div class="rounded border p-3">
        <div class="mb-2 flex items-center justify-between">
          <span class="text-sm font-semibold">正在执行 / 即将执行</span>
          <a class="text-xs text-teal-600" href="/ui/tasks">任务 →</a>
        </div>
        <div class="mb-1 text-xs text-gray-500">
          正在执行 <Tag class="m-0">{{ (dash.running || []).length }}</Tag>
        </div>
        <template v-if="(dash.running || []).length">
          <div
            v-for="(r, ri) in dash.running || []"
            :key="ri"
            class="flex items-center gap-2 border-b py-1 text-sm"
          >
            <span class="inline-block h-2 w-2 rounded-full bg-green-500"></span>
            <span class="font-medium">{{ r.name }}</span>
            <span class="ml-auto text-xs text-teal-600">{{ shortDur(r.elapsed_sec) }}</span>
          </div>
        </template>
        <div v-else class="py-2 text-center text-xs text-gray-400">当前没有正在执行的备份</div>
        <div class="mt-2 mb-1 text-xs text-gray-500">
          即将执行 <Tag class="m-0">{{ (dash.next_runs || []).length }}</Tag>
        </div>
        <template v-if="(dash.next_runs || []).length">
          <div
            v-for="(r, ri) in dash.next_runs || []"
            :key="ri"
            class="flex items-center justify-between gap-2 border-b py-1 text-sm last:border-b-0"
          >
            <span class="font-medium">
              {{ r.name }}
              <Tag v-if="r.source === 'policy'" class="ml-1">策略</Tag>
            </span>
            <span class="text-xs text-gray-500" :title="formatDateTime(r.next_at)">
              {{ relTime(r.next_at) }}
            </span>
          </div>
        </template>
        <div v-else class="py-2 text-center text-xs text-gray-400">
          暂无已排程任务（任务未配置 cron/间隔，或未绑定策略）
        </div>
      </div>
    </div>

    <!-- 健康详情 -->
    <div class="mb-3 rounded border p-3">
      <div class="mb-2 flex items-center justify-between">
        <span class="text-sm font-semibold">健康详情</span>
        <span class="text-xs text-gray-500">分项评分相加 = 综合健康分</span>
      </div>
      <div v-if="healthItems.length" class="grid grid-cols-1 gap-2 sm:grid-cols-2 md:grid-cols-5">
        <div v-for="(it, hi) in healthItems" :key="hi" class="rounded border p-2">
          <div class="mb-1 flex items-center gap-1 text-xs text-gray-600">
            {{ it.label }}
            <span v-if="it.tail" class="text-gray-400">({{ it.tail }})</span>
          </div>
          <Progress
            :percent="it.pct"
            :show-info="false"
            :stroke-color="healthStroke(it.pct)"
            size="small"
          />
          <div class="mt-1 flex items-baseline justify-between text-xs">
            <b class="text-base">{{ it.got }}<span class="text-gray-400">/{{ it.max }}</span></b>
            <span class="text-gray-500">{{ it.pct }}%</span>
          </div>
        </div>
      </div>
      <div v-else class="py-4 text-center text-sm text-gray-400">暂无健康分项数据</div>
    </div>

    <!-- 最近记录 + 分布 -->
    <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
      <div class="rounded border p-3 md:col-span-2">
        <div class="mb-2 flex items-center justify-between">
          <span class="text-sm font-semibold">最近备份记录</span>
          <a class="text-xs text-teal-600" href="/ui/records">查看全部 →</a>
        </div>
        <div class="overflow-auto">
          <table class="w-full text-xs">
            <thead>
              <tr class="text-left text-gray-500">
                <th v-for="c in recentColumns" :key="c" class="py-1 pr-2 font-normal whitespace-nowrap">
                  {{ c }}
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!(dash.recent_records || []).length">
                <td class="py-4 text-center text-gray-400" colspan="9">暂无备份记录</td>
              </tr>
              <tr
                v-for="(r, ri) in dash.recent_records || []"
                :key="ri"
                class="border-t whitespace-nowrap"
              >
                <td class="py-1 pr-2">{{ r.task_name || '-' }}</td>
                <td class="py-1 pr-2">{{ r.biz_system || '-' }}</td>
                <td class="py-1 pr-2">
                  <Tag>{{ r.backup_type_display || r.backup_type || '-' }}</Tag>
                </td>
                <td class="py-1 pr-2">{{ r.host_ip || '-' }}</td>
                <td class="py-1 pr-2">{{ r.backup_mode_display || r.backup_mode || '-' }}</td>
                <td class="py-1 pr-2">{{ formatDuration(r.duration_sec) }}</td>
                <td class="py-1 pr-2">{{ r.size_human || '-' }}</td>
                <td class="py-1 pr-2">
                  <Tag :color="statusTagColor(r.status)">{{ statusText(r.status) }}</Tag>
                </td>
                <td class="py-1 pr-2">{{ formatDateTime(r.started_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      <div class="space-y-3">
        <div class="rounded border p-3">
          <div class="mb-2 text-sm font-semibold">数据库类型分布</div>
          <template v-if="dbEntries.length">
            <div
              v-for="e in dbEntries"
              :key="e.key"
              class="flex cursor-pointer items-center gap-2 border-b border-dashed py-1.5 last:border-b-0"
              @click="gotoDbType(e.key)"
            >
              <span class="w-20 truncate text-xs">{{ e.label }}</span>
              <div class="h-1.5 flex-1 overflow-hidden rounded bg-gray-100">
                <div class="h-full rounded" :style="{ width: `${e.pct}%`, background: '#3b82f6' }"></div>
              </div>
              <span class="w-16 text-right text-xs text-gray-500">
                <b>{{ e.value }}</b> ({{ e.pct }}%)
              </span>
            </div>
          </template>
          <div v-else class="py-4 text-center text-sm text-gray-400">暂无数据</div>
        </div>
        <div class="rounded border p-3">
          <div class="mb-2 text-sm font-semibold">备份状态分布</div>
          <template v-if="statusEntries.length">
            <div
              v-for="e in statusEntries"
              :key="e.key"
              class="flex cursor-pointer items-center gap-2 border-b border-dashed py-1.5 last:border-b-0"
              @click="gotoStatus(e.key)"
            >
              <span class="w-20 truncate text-xs">{{ e.label }}</span>
              <div class="h-1.5 flex-1 overflow-hidden rounded bg-gray-100">
                <div class="h-full rounded" :style="{ width: `${e.pct}%`, background: e.color }"></div>
              </div>
              <span class="w-16 text-right text-xs text-gray-500">
                <b>{{ e.value }}</b> ({{ e.pct }}%)
              </span>
            </div>
          </template>
          <div v-else class="py-4 text-center text-sm text-gray-400">暂无数据</div>
        </div>
      </div>
    </div>

    <!-- 指标明细 -->
    <Modal
      v-model:open="metricOpen"
      :footer="null"
      :title="metricTitle"
      :width="860"
      @cancel="metricOpen = false"
    >
      <template v-if="metricKind === 'drills'">
        <div class="mb-2 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">通过率</div>
            <b>{{ dash.drills?.pass_rate_pct == null ? '-' : `${dash.drills.pass_rate_pct}%` }}</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">通过 / 已出结果</div>
            <b>{{ dash.drills?.passed || 0 }} / {{ dash.drills?.finished || 0 }}</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">平均得分</div>
            <b>{{ dash.drills?.avg_score == null ? '-' : dash.drills.avg_score }}</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">最近演练</div>
            <b>{{ dash.drills?.last_at ? formatDateTime(dash.drills.last_at) : '无' }}</b>
          </div>
        </div>
        <div class="mb-2 text-xs text-gray-500">
          演练周期目标 {{ dash.drills?.interval_days || 90 }} 天{{
            dash.drills?.is_overdue
              ? dash.drills?.overdue_days == null
                ? '，从未演练'
                : `，已超期 ${dash.drills.overdue_days} 天`
              : '，周期内正常'
          }}；待执行 {{ Math.max((dash.drills?.total || 0) - (dash.drills?.finished || 0), 0) }} 次不计入通过率分母。
        </div>
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 font-normal">演练名称</th>
              <th class="py-1 font-normal">状态</th>
              <th class="py-1 font-normal">得分</th>
              <th class="py-1 font-normal">完成时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(it, i) in dash.drills?.items || []" :key="i" class="border-t">
              <td class="py-1.5">{{ it.name || '-' }}</td>
              <td class="py-1.5">
                <Tag :color="statusTagColor(it.status)">{{ statusText(it.status) }}</Tag>
              </td>
              <td class="py-1.5">{{ it.score == null ? '-' : it.score }}</td>
              <td class="py-1.5">{{ formatDateTime(it.finished_at) }}</td>
            </tr>
            <tr v-if="!(dash.drills?.items || []).length">
              <td class="py-3 text-center text-gray-400" colspan="4">暂无演练记录</td>
            </tr>
          </tbody>
        </table>
      </template>

      <template v-else-if="metricKind === 'replication'">
        <div class="mb-2 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">成功率</div>
            <b>
              {{
                dash.replication?.rate_pct == null
                  ? '未配置远端目标'
                  : `${dash.replication.rate_pct}%`
              }}
            </b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">近 {{ dash.replication?.window_days || 7 }} 天成功备份</div>
            <b>{{ dash.replication?.total || 0 }} 份</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">已复制到远端</div>
            <b>{{ dash.replication?.replicated || 0 }}</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">仅本地未复制</div>
            <b>{{ dash.replication?.not_replicated || 0 }}</b>
          </div>
        </div>
        <div class="mb-2 text-xs text-gray-500">
          启用中的存储目标：{{
            (dash.replication?.targets || [])
              .map((t: any) => `${t.name || t.type || '-'}(${t.type || ''})`)
              .join('、') || '无'
          }}；判定依据为备份记录的 storage_tier（含 minio/s3/tape 视为已复制）。
        </div>
        <template v-if="(dash.replication?.failed_targets || []).length">
          <h6 class="mb-1 text-sm font-semibold text-red-500">存储目标最近错误</h6>
          <table class="mb-2 w-full text-sm">
            <thead>
              <tr class="text-left text-gray-500">
                <th class="py-1 font-normal">目标</th>
                <th class="py-1 font-normal">类型</th>
                <th class="py-1 font-normal">最近错误</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(t, i) in dash.replication.failed_targets" :key="i" class="border-t">
                <td class="py-1">{{ t.name || '-' }}</td>
                <td class="py-1"><code>{{ t.type || '-' }}</code></td>
                <td class="py-1 text-red-500">{{ t.last_error || '-' }}</td>
              </tr>
            </tbody>
          </table>
        </template>
        <h6 class="mb-1 text-sm font-semibold">未复制到二级存储的备份（最新 10 条）</h6>
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 font-normal">任务</th>
              <th class="py-1 font-normal">备份时间</th>
              <th class="py-1 font-normal">大小</th>
              <th class="py-1 font-normal">存储层级</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(it, i) in dash.replication?.unreplicated_items || []" :key="i" class="border-t">
              <td class="py-1">{{ it.task_name || '-' }}</td>
              <td class="py-1">{{ formatDateTime(it.started_at) }}</td>
              <td class="py-1">{{ it.size_human || '-' }}</td>
              <td class="py-1"><code>{{ it.storage_tier || 'local' }}</code></td>
            </tr>
            <tr v-if="!(dash.replication?.unreplicated_items || []).length">
              <td class="py-3 text-center text-gray-400" colspan="4">无未复制记录</td>
            </tr>
          </tbody>
        </table>
      </template>

      <template v-else-if="metricKind === 'wow'">
        <div class="mb-2 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">本周成功率</div>
            <b>{{ dash.wow?.current?.rate_pct == null ? '-' : `${dash.wow.current.rate_pct}%` }}</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">上周成功率</div>
            <b>{{ dash.wow?.previous?.rate_pct == null ? '-' : `${dash.wow.previous.rate_pct}%` }}</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">环比变化</div>
            <b>
              {{
                dash.wow?.delta_pp == null
                  ? '-'
                  : `${dash.wow.delta_pp >= 0 ? '+' : ''}${dash.wow.delta_pp}pp`
              }}
            </b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">本周窗口</div>
            <b>{{ dash.wow?.current_label || '-' }}</b>
          </div>
        </div>
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 font-normal">窗口</th>
              <th class="py-1 font-normal">成功率</th>
              <th class="py-1 font-normal">成功</th>
              <th class="py-1 font-normal">失败</th>
              <th class="py-1 font-normal">总记录</th>
            </tr>
          </thead>
          <tbody>
            <tr class="border-t">
              <td class="py-1">本周（{{ dash.wow?.current_label || '' }}）</td>
              <td class="py-1">{{ dash.wow?.current?.rate_pct == null ? '-' : `${dash.wow.current.rate_pct}%` }}</td>
              <td class="py-1">{{ dash.wow?.current?.ok || 0 }}</td>
              <td class="py-1 text-red-500">{{ dash.wow?.current?.bad || 0 }}</td>
              <td class="py-1">{{ dash.wow?.current?.total || 0 }}</td>
            </tr>
            <tr class="border-t">
              <td class="py-1">上周（{{ dash.wow?.previous_label || '' }}）</td>
              <td class="py-1">{{ dash.wow?.previous?.rate_pct == null ? '-' : `${dash.wow.previous.rate_pct}%` }}</td>
              <td class="py-1">{{ dash.wow?.previous?.ok || 0 }}</td>
              <td class="py-1 text-red-500">{{ dash.wow?.previous?.bad || 0 }}</td>
              <td class="py-1">{{ dash.wow?.previous?.total || 0 }}</td>
            </tr>
          </tbody>
        </table>
      </template>

      <template v-else-if="metricKind === 'objects'">
        <div class="mb-2 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">实例覆盖率</div>
            <b>
              {{ dash.objects?.instance?.rate_pct == null ? '-' : `${dash.objects.instance.rate_pct}%` }}
              （{{ dash.objects?.instance?.covered || 0 }}/{{ dash.objects?.instance?.total || 0 }}）
            </b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">库覆盖率</div>
            <b>
              {{ dash.objects?.db?.rate_pct == null ? '-' : `${dash.objects.db.rate_pct}%` }}
              （{{ dash.objects?.db?.covered || 0 }}/{{ dash.objects?.db?.total || 0 }}）
            </b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">未保护实例</div>
            <b>{{ dash.objects?.instance?.uncovered || 0 }}</b>
          </div>
          <div class="rounded bg-gray-50 p-2">
            <div class="text-xs text-gray-500">未保护库</div>
            <b>{{ dash.objects?.db?.uncovered || 0 }}</b>
          </div>
        </div>
        <div class="mb-2 text-xs text-gray-500">
          按（主机, 库名）归并为库级对象、按主机归并为实例对象——同一库多任务只算一个对象，避免重复计数虚高覆盖率。
        </div>
        <h6 class="mb-1 text-sm font-semibold">未保护实例</h6>
        <table class="mb-2 w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 font-normal">主机</th>
              <th class="py-1 font-normal">任务数</th>
              <th class="py-1 font-normal">库数</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(it, i) in dash.objects?.instance?.items || []" :key="i" class="border-t">
              <td class="py-1"><code>{{ it.host || '-' }}</code></td>
              <td class="py-1">{{ it.tasks || 0 }}</td>
              <td class="py-1">{{ it.databases || 0 }}</td>
            </tr>
            <tr v-if="!(dash.objects?.instance?.items || []).length">
              <td class="py-3 text-center text-gray-400" colspan="3">全部实例均有成功备份</td>
            </tr>
          </tbody>
        </table>
        <h6 class="mb-1 text-sm font-semibold">未保护库（最新 10 个）</h6>
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 font-normal">主机</th>
              <th class="py-1 font-normal">库名</th>
              <th class="py-1 font-normal">任务数</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(it, i) in dash.objects?.db?.items || []" :key="i" class="border-t">
              <td class="py-1"><code>{{ it.host || '-' }}</code></td>
              <td class="py-1">{{ it.db_name || '-' }}</td>
              <td class="py-1">{{ it.tasks || 0 }}</td>
            </tr>
            <tr v-if="!(dash.objects?.db?.items || []).length">
              <td class="py-3 text-center text-gray-400" colspan="3">全部库均有成功备份</td>
            </tr>
          </tbody>
        </table>
      </template>
    </Modal>
  </PageContainer>
</template>
