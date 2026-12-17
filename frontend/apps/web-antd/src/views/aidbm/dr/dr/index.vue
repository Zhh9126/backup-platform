<script lang="ts" setup>
/**
 * /dr — 容灾总览：KPI、合规、业务清单、省级地图（离线 ECharts + 本地 china.json）、
 * 最近切换、容灾事件时间线。30s 自动刷新（先 light 秒回，再完整探测）。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useRouter } from 'vue-router';

import { Button, Select, Spin, Table, Tag, message } from 'ant-design-vue';
import * as echarts from 'echarts';

import { preferences } from '@vben/preferences';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import { translateAidbmText } from '#/aidbm/i18n';
import {
  downloadByUrl,
  escapeHtml,
  formatDateTime,
  getErrorMessage,
} from '#/utils/aidbm';

import { useAutoRefresh } from '../_shared';

defineOptions({ name: 'AidbmDrOverview' });

const router = useRouter();

const links = ref<any[]>([]);
const runs = ref<any[]>([]);
const generatedAt = ref('');
const compliance = ref<any>({});
const timeline = ref<any[]>([]);
const timelineLoading = ref(false);
const tlKind = ref('');
const tlDays = ref<number>(14);
const selectedId = ref<number | null>(null);
const loading = ref(false);

const TL_FILTERS = [
  { label: '全部', value: '' },
  { label: '切换', value: 'switch' },
  { label: '演练', value: 'drill' },
  { label: '巡检', value: 'inspection' },
  { label: '告警', value: 'alert' },
  { label: '目标', value: 'gap' },
];
const TL_COLORS: Record<string, string> = {
  alert: '#dc2626',
  drill: '#7c3aed',
  gap: '#b45309',
  inspection: '#0369a1',
  switch: '#0f766e',
};

function healthOf(l: any): { label: string; level: 'bad' | 'ok' | 'warn' } {
  if (l.health_skipped) return { label: '未探测', level: 'warn' };
  const h = l.health || {};
  const p = h.primary || {};
  const s = h.standby || {};
  if (l.health_error || !h.primary) return { label: '探测失败', level: 'warn' };
  if (!p.reachable) return { label: '生产不可达', level: 'bad' };
  if (s.host) {
    if (!s.reachable) return { label: '容灾不可达', level: 'bad' };
    const io = String(s.io || '').toLowerCase();
    const sq = String(s.sql || '').toLowerCase();
    const yes = (v: string) => ['1', 'on', 'true', 'yes'].includes(v);
    if (s.is_replica && !yes(io)) return { label: '复制异常', level: 'bad' };
    if (s.is_replica && !yes(sq)) return { label: '复制异常', level: 'bad' };
    if (s.is_replica && Number.parseInt(s.behind || 0, 10) > 60)
      return { label: `延迟 ${s.behind}s`, level: 'warn' };
    if (!s.is_replica) return { label: '非复制角色', level: 'warn' };
  }
  if (h.dns && h.dns.domain && h.dns.in_sync === false)
    return { label: 'DNS 不一致', level: 'warn' };
  return { label: '健康', level: 'ok' };
}
function colorOf(level: string) {
  return level === 'ok' ? '#22c55e' : level === 'warn' ? '#f59e0b' : '#ef4444';
}
function activeLabel(a: string) {
  return a === 'primary' ? '生产承载' : a === 'standby' ? '容灾承载' : '承载未知';
}
function activeColor(a: string) {
  return a === 'standby' ? 'warning' : a === 'primary' ? 'success' : 'default';
}
function cityName(r: any) {
  return (r && r.city) || '—';
}
function regionPos(r: any): [number, number] | null {
  return r && typeof r.lat === 'number' && typeof r.lon === 'number'
    ? [r.lon, r.lat]
    : null;
}
const kpi = computed(() => {
  let ok = 0;
  let bad = 0;
  let pri = 0;
  let std = 0;
  for (const l of links.value) {
    const h = healthOf(l);
    if (h.level === 'ok') ok += 1;
    else if (h.level === 'bad') bad += 1;
    if (l.active_site === 'primary') pri += 1;
    else if (l.active_site === 'standby') std += 1;
  }
  const last = (runs.value || []).find((r) => r.status === 'success');
  return {
    bad,
    healthy: ok,
    lastRto: last ? `${Number(last.rto_sec || 0).toFixed(1)}s` : '—',
    links: links.value.length,
    primary: pri,
    standby: std,
  };
});
const drillLink = computed(
  () => links.value.find((l) => l.id === selectedId.value) || null,
);
const runScopeName: Record<string, string> = {
  business: '仅业务',
  dns_only: '仅DNS',
  full: '业务+DNS',
};
const runColumns = [
  { title: '#', key: 'id', width: 56 },
  { title: '链路', key: 'link', width: 160 },
  { title: '方向', key: 'direction', width: 70 },
  { title: '范围', key: 'scope', width: 90 },
  { title: '状态', key: 'status', width: 90 },
  { title: 'RTO', key: 'rto', width: 80 },
  { title: '时间', key: 'started_at', width: 160 },
  { title: '明细', key: 'actions', width: 70 },
];
function runStatusColor(s: string) {
  if (s === 'success') return 'success';
  if (s === 'failed') return 'error';
  if (s === 'running') return 'processing';
  return 'default';
}

// ---------------- 地图 ----------------
const mapEl = ref<HTMLDivElement | null>(null);
let chart: echarts.ECharts | null = null;
let mapReady: Promise<boolean> | null = null;
let geoFeatures: any[] = [];
let provStats: Record<string, any> = {};
let lastPrimData: any[] = [];
let lastDrData: any[] = [];
const mapHint = ref('点击站点或清单行可下钻业务明细 · 支持缩放/拖拽');
const mapEmpty = ref(false);
const mapError = ref('');

const SHORT: Record<string, string> = {
  上海市: '上海', 云南省: '云南', 内蒙古自治区: '内蒙古', 北京市: '北京',
  台湾省: '台湾', 吉林省: '吉林', 四川省: '四川', 天津市: '天津',
  宁夏回族自治区: '宁夏', 安徽省: '安徽', 山东省: '山东', 山西省: '山西',
  广东省: '广东', 广西壮族自治区: '广西', 新疆维吾尔自治区: '新疆',
  江苏省: '江苏', 江西省: '江西', 河北省: '河北', 河南省: '河南',
  浙江省: '浙江', 海南省: '海南', 湖北省: '湖北', 湖南省: '湖南',
  澳门特别行政区: '澳门', 甘肃省: '甘肃', 福建省: '福建', 西藏自治区: '西藏',
  贵州省: '贵州', 辽宁省: '辽宁', 重庆市: '重庆', 陕西省: '陕西',
  青海省: '青海', 香港特别行政区: '香港', 黑龙江省: '黑龙江',
};
// ECharts 的 label/tooltip 由 Canvas/自定义 HTML 渲染，DOM 词典翻译覆盖不到，
// 英文模式下在图表配置里直接使用英文省名与英文状态词。
const MAP_EN: Record<string, string> = {
  上海市: 'Shanghai', 云南省: 'Yunnan', 内蒙古自治区: 'Inner Mongolia', 北京市: 'Beijing',
  台湾省: 'Taiwan', 吉林省: 'Jilin', 四川省: 'Sichuan', 天津市: 'Tianjin',
  宁夏回族自治区: 'Ningxia', 安徽省: 'Anhui', 山东省: 'Shandong', 山西省: 'Shanxi',
  广东省: 'Guangdong', 广西壮族自治区: 'Guangxi', 新疆维吾尔自治区: 'Xinjiang',
  江苏省: 'Jiangsu', 江西省: 'Jiangxi', 河北省: 'Hebei', 河南省: 'Henan',
  浙江省: 'Zhejiang', 海南省: 'Hainan', 湖北省: 'Hubei', 湖南省: 'Hunan',
  澳门特别行政区: 'Macao', 甘肃省: 'Gansu', 福建省: 'Fujian', 西藏自治区: 'Tibet',
  贵州省: 'Guizhou', 辽宁省: 'Liaoning', 重庆市: 'Chongqing', 陕西省: 'Shaanxi',
  青海省: 'Qinghai', 香港特别行政区: 'Hong Kong', 黑龙江省: 'Heilongjiang',
  南海诸岛: 'South China Sea Islands',
};
function drIsEnglish(): boolean {
  return String(preferences.app.locale || '').toLowerCase().startsWith('en');
}
function drProvinceName(name: string): string {
  if (!name) return '';
  if (drIsEnglish()) return MAP_EN[name] || SHORT[name] || name;
  return SHORT[name] || name;
}
const HIDE_LABEL = new Set([
  '北京市', '天津市', '上海市', '重庆市', '宁夏回族自治区', '海南省', '香港特别行政区', '澳门特别行政区',
]);
function geoLabel(p: any) {
  return HIDE_LABEL.has(p.name) ? '' : drProvinceName(p.name);
}
function pip(ring: number[][], x: number, y: number) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const a = ring[i]!;
    const b = ring[j]!;
    const xi = a[0]!;
    const yi = a[1]!;
    const xj = b[0]!;
    const yj = b[1]!;
    if (yi > y !== yj > y && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) inside = !inside;
  }
  return inside;
}
function provinceOf(lon: number, lat: number): null | string {
  for (const f of geoFeatures) {
    const g = f?.geometry;
    if (!g) continue;
    const polys = g.type === 'Polygon' ? [g.coordinates] : g.coordinates || [];
    for (const poly of polys) {
      if (poly && poly[0] && pip(poly[0], lon, lat)) return f.properties?.name || null;
    }
  }
  return null;
}
const TINT: Record<string, string> = {
  bad: '#fbdcdc',
  ok: '#d9f2e3',
  warn: '#fdeecb',
};
const LVL: Record<string, number> = { bad: 3, ok: 1, warn: 2 };

function loadMap(): Promise<boolean> {
  if (mapReady) return mapReady;
  mapReady = fetch(`${import.meta.env.BASE_URL}maps/china.json`)
    .then((r) => r.json())
    .then((geojson) => {
      echarts.registerMap('china', geojson);
      geoFeatures = geojson?.features || [];
      if (mapEl.value) {
        chart = echarts.init(mapEl.value);
        chart.on('click', (params: any) => {
          if (params.data?.linkId) selectLink(params.data.linkId);
        });
        window.addEventListener('resize', resizeChart);
      }
      return true;
    })
    .catch((e) => {
      mapError.value = String(e?.message || e);
      mapReady = null;
      return false;
    });
  return mapReady;
}
function resizeChart() {
  chart?.resize();
}
function selectLink(linkId: number) {
  if (!links.value.some((l) => Number(l.id) === Number(linkId))) return;
  selectedId.value = Number(linkId);
}
function setProvince(prov: null | string, level: string, tag: string, name: string, label: string, city: string, n: number) {
  if (!prov) return;
  if (!provStats[prov]) provStats[prov] = { items: [], level: 'ok' };
  const st = provStats[prov];
  if ((LVL[level] || 0) > (LVL[st.level] || 0)) st.level = level;
  st.items.push({ city, label, name, n, tag });
}
function renderMap() {
  if (!chart) return;
  const primData: any[] = [];
  const drData: any[] = [];
  const flows: any[] = [];
  provStats = {};
  links.value.forEach((l, i) => {
    const n = i + 1;
    const pr = regionPos(l.primary_region);
    const dr = regionPos(l.dr_region);
    const h = healthOf(l);
    const hp = (l.health || {}).primary || {};
    const pColor = l.health_error || !l.health ? colorOf('warn') : hp.reachable ? colorOf('ok') : colorOf('bad');
    const pLevel = l.health_error || !l.health ? 'warn' : hp.reachable ? 'ok' : 'bad';
    if (pr) setProvince(provinceOf(pr[0], pr[1]), pLevel, '生产', l.name, h.label, cityName(l.primary_region), n);
    if (dr) setProvince(provinceOf(dr[0], dr[1]), h.level, '容灾', l.name, h.label, cityName(l.dr_region), n);
    const tip = (tag: string) => ({
      extraCssText: 'max-width:320px;white-space:normal;',
      formatter:
        `<b>[${n}] ${escapeHtml(l.name || '')}</b><br/>${tag}：` +
        `${escapeHtml((l.primary_region && l.primary_region.city) || l.primary_site || '-')} → ` +
        `${escapeHtml((l.dr_region && l.dr_region.city) || l.dr_site || '-')}<br/>状态：${escapeHtml(h.label)} · ${escapeHtml(activeLabel(l.active_site))}`,
    });
    if (pr) {
      primData.push({
        emphasis: { scale: 1.6 },
        itemStyle: { borderColor: '#fff', borderWidth: 1.5, color: pColor },
        label: { color: '#1e293b' },
        linkId: l.id,
        name: `[${n}] ${cityName(l.primary_region)}`,
        tag: '■ 生产',
        tooltip: tip('生产'),
        value: pr,
      });
    }
    if (dr) {
      drData.push({
        emphasis: { scale: 1.6 },
        itemStyle: { borderColor: '#fff', borderWidth: 1.5, color: colorOf(h.level) },
        label: { color: '#1e293b' },
        linkId: l.id,
        name: `[${n}] ${cityName(l.dr_region)}`,
        tag: '▲ 容灾',
        tooltip: tip('容灾'),
        value: dr,
      });
    }
    if (pr && dr) {
      flows.push({
        coords: [pr, dr],
        lineStyle: { color: h.level === 'bad' ? '#ef4444' : '#0ea5e9' },
        linkId: l.id,
      });
    }
  });
  lastPrimData = primData;
  lastDrData = drData;
  const provRegions = Object.keys(provStats).map((name) => ({
    itemStyle: { areaColor: TINT[provStats[name]?.level] || TINT.ok },
    name,
  }));
  const option: any = {
    geo: {
      emphasis: {
        itemStyle: { areaColor: '#d7e5f2' },
        label: {
          color: '#334155',
          fontSize: 11,
          formatter: (p: any) => drProvinceName(p.name),
          show: true,
        },
      },
      itemStyle: { areaColor: '#eef4fa', borderColor: '#7c8ea3', borderWidth: 0.7 },
      label: {
        color: '#6b7f95',
        fontSize: 10,
        formatter: geoLabel,
        show: true,
        textBorderColor: '#fff',
        textBorderWidth: 2,
      },
      layoutCenter: ['50%', '48%'],
      layoutSize: '94%',
      map: 'china',
      regions: provRegions,
      roam: true,
      select: { disabled: true },
    },
    series: [
      {
        coordinateSystem: 'geo',
        data: flows,
        effect: {
          color: '#0ea5e9',
          period: 5,
          show: flows.length > 0,
          symbol: 'arrow',
          symbolSize: 7,
          trailLength: 0.5,
        },
        lineStyle: { curveness: 0.35, opacity: 0.8, type: 'dashed', width: 2.5 },
        type: 'lines',
        zlevel: 2,
      },
      {
        coordinateSystem: 'geo',
        data: primData,
        label: {
          backgroundColor: 'rgba(255,255,255,.85)',
          borderRadius: 3,
          fontSize: 11,
          fontWeight: 'bold',
          formatter: '{b}',
          padding: [1, 4],
          position: 'top',
          show: true,
        },
        symbol: 'rect',
        symbolSize: 16,
        type: 'scatter',
        zlevel: 3,
      },
      {
        coordinateSystem: 'geo',
        data: drData,
        label: {
          backgroundColor: 'rgba(255,255,255,.85)',
          borderRadius: 3,
          fontSize: 11,
          fontWeight: 'bold',
          formatter: '{b}',
          padding: [1, 4],
          position: 'bottom',
          show: true,
        },
        symbol: 'triangle',
        symbolSize: 16,
        type: 'scatter',
        zlevel: 3,
      },
    ],
    tooltip: {
      extraCssText: 'max-width:340px;white-space:normal;',
      formatter: (p: any) => {
        if (p.componentType === 'geo') {
          const st = provStats[p.name];
          if (!st) return escapeHtml(drProvinceName(p.name));
          let html = `<b>${escapeHtml(drProvinceName(p.name))}</b>`;
          const leftParen = drIsEnglish() ? '(' : '（';
          const rightParen = drIsEnglish() ? ')' : '）';
          for (const it of st.items) {
            const tag = drIsEnglish() ? translateAidbmText(it.tag) : it.tag;
            const label = drIsEnglish() ? translateAidbmText(it.label) : it.label;
            html += `<br/>${escapeHtml(tag)} · [${it.n}] ${escapeHtml(it.name)}${leftParen}${escapeHtml(it.city)}${rightParen} · ${escapeHtml(label)}`;
          }
          return html;
        }
        if (p.componentSubType === 'lines') return '';
        return escapeHtml(p.name);
      },
      trigger: 'item',
    },
  };
  try {
    chart.setOption(option, true);
  } catch (e: any) {
    mapError.value = String(e?.message || e);
    return;
  }
  const marked = links.value.filter(
    (l) => regionPos(l.primary_region) || regionPos(l.dr_region),
  ).length;
  mapHint.value = `站点标注 ${marked}/${links.value.length} 条链路 · 点击站点可下钻 · 支持缩放/拖拽`;
  mapEmpty.value = links.value.length > 0 && marked === 0;
  highlightSelected();
}
function highlightSelected() {
  if (!chart) return;
  try {
    chart.dispatchAction({ seriesIndex: [1, 2], type: 'downplay' });
    if (selectedId.value !== null) {
      [lastPrimData, lastDrData].forEach((arr, si) => {
        const idxs = arr
          .map((d, i) => (Number(d.linkId) === Number(selectedId.value) ? i : -1))
          .filter((i) => i >= 0);
        if (idxs.length > 0) {
          chart!.dispatchAction({ dataIndex: idxs, seriesIndex: si + 1, type: 'highlight' });
        }
      });
    }
  } catch {
    // 高亮失败不影响主流程
  }
}
function selectLinkAndRender(id: number) {
  selectedId.value = id;
  highlightSelected();
}
function closeDrill() {
  selectedId.value = null;
  highlightSelected();
}

// ---------------- 数据加载 ----------------
async function loadCompliance() {
  try {
    compliance.value = (await drApi.getDrCompliance(30)) || {};
  } catch {
    // 合规指标失败不阻塞总览
  }
}
async function load(full: boolean) {
  try {
    const d = await drApi.getDrOverview(!full);
    links.value = d?.links || [];
    runs.value = d?.recent_runs || [];
    generatedAt.value = String(d?.generated_at || '').slice(11, 19);
    renderMap();
    await loadCompliance();
  } catch (e) {
    message.error(getErrorMessage(e, '加载容灾总览失败'));
  }
}
async function loadTimeline() {
  timelineLoading.value = true;
  try {
    const d = await drApi.getDrTimeline({
      days: tlDays.value,
      ...(tlKind.value ? { kinds: tlKind.value } : {}),
    });
    timeline.value = d?.events || [];
  } catch {
    message.error('时间线加载失败');
    timeline.value = [];
  } finally {
    timelineLoading.value = false;
  }
}
function drillEvent(e: any) {
  if (e.kind === 'switch') void router.push({ path: '/dr-switch', query: { run_id: e.id } });
  else if (e.kind === 'drill') void router.push({ path: '/drills', query: { drill_id: e.id } });
  else if (e.kind === 'inspection') void router.push({ path: '/dr-inspection', query: { rid: e.id } });
  else if (e.kind === 'gap' && e.detail?.task_id)
    void router.push({ path: '/tasks', query: { focus: e.detail.task_id } });
}
function exportSwitch(format: 'csv' | 'xlsx') {
  downloadByUrl(drApi.switchRunsExportUrl(format, 30));
}
function go(path: string) {
  void router.push(path);
}

useAutoRefresh(() => load(true), 30_000);

onMounted(async () => {
  loading.value = true;
  try {
    await loadMap();
    await load(false);
    await loadTimeline();
    void loadCompliance();
    setTimeout(() => void load(true), 400);
  } finally {
    loading.value = false;
  }
});
onUnmounted(() => {
  window.removeEventListener('resize', resizeChart);
  chart?.dispose();
  chart = null;
});
</script>

<template>
  <PageContainer
    subtitle="链路健康 / 备库延迟 / 最近切换 RTO / 演练合规（近 30 天）"
    title="容灾总览"
  >
    <template #extra>
      <Tag>{{ generatedAt ? `更新 ${generatedAt}` : '—' }}</Tag>
      <Button @click="go('/dr-link')">容灾链路</Button>
      <Button @click="go('/dr-inspection')">容灾巡检</Button>
      <Button type="primary" @click="go('/dr-switch')">一键切换</Button>
    </template>

    <Spin :spinning="loading">
      <div class="grid grid-cols-2 gap-3 md:grid-cols-6">
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">容灾业务</div>
          <div class="text-2xl">{{ kpi.links }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">复制正常</div>
          <div class="text-2xl text-green-600">{{ kpi.healthy }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">异常链路</div>
          <div class="text-2xl" :class="kpi.bad ? 'text-red-600' : 'text-green-600'">{{ kpi.bad }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">生产承载</div>
          <div class="text-2xl">{{ kpi.primary }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">容灾承载</div>
          <div class="text-2xl">{{ kpi.standby }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">最近切换 RTO</div>
          <div class="text-2xl">{{ kpi.lastRto }}</div>
        </div>
      </div>

      <div class="mt-3 grid grid-cols-2 gap-3 md:grid-cols-3">
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">演练合规率（近 30 天）</div>
          <div
            class="text-2xl"
            :class="compliance.drill_total ? (compliance.drill_rate >= 60 ? 'text-green-600' : 'text-amber-600') : ''"
          >
            {{ compliance.drill_total ? `${compliance.drill_rate || 0}%` : '—' }}
          </div>
          <div class="text-xs text-muted-foreground">
            {{
              compliance.drill_total
                ? `${compliance.drill_pass} / ${compliance.drill_total} 次演练达标（60 分及格）`
                : '近 30 天无已完成演练'
            }}
          </div>
        </div>
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">切换成功率（近 30 天）</div>
          <div
            class="text-2xl"
            :class="compliance.switch_total ? (compliance.switch_rate >= 90 ? 'text-green-600' : 'text-amber-600') : ''"
          >
            {{ compliance.switch_total ? `${compliance.switch_rate || 0}%` : '—' }}
          </div>
          <div class="text-xs text-muted-foreground">
            {{
              compliance.switch_total
                ? `${compliance.switch_ok} / ${compliance.switch_total} 次切换成功（不含试运行）`
                : '近 30 天无切换作业'
            }}
          </div>
        </div>
        <div class="rounded border p-3">
          <div class="text-sm text-muted-foreground">平均 RTO（近 30 天）</div>
          <div class="text-2xl">{{ compliance.avg_rto ? `${compliance.avg_rto}s` : '—' }}</div>
          <div class="text-xs text-muted-foreground">
            {{ compliance.avg_rto ? '按成功切换作业统计' : '暂无成功切换记录' }}
          </div>
        </div>
      </div>

      <div class="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-3">
        <div class="rounded border p-3 lg:col-span-2">
          <div class="mb-1 flex flex-wrap items-center justify-between gap-2">
            <span class="text-sm font-semibold">生产 / 容灾站点分布（省级地图，按链路配置的城市经纬度定位）</span>
            <span class="text-xs text-muted-foreground">{{ mapHint }}</span>
          </div>
          <div class="relative">
            <div ref="mapEl" style="height: 520px"></div>
            <div
              v-if="mapEmpty"
              class="pointer-events-none absolute inset-0 flex items-center justify-center"
            >
              <div class="max-w-md rounded border bg-white/90 p-3 text-center text-sm text-muted-foreground">
                <b>尚未配置站点地域</b><br />
                到「容灾链路」编辑链路，填写生产 / 容灾站点的城市（或经纬度）后，地图会自动标注站点、按健康状态着色省份并绘制复制流
              </div>
            </div>
            <div v-if="mapError" class="absolute top-3 left-3 text-sm text-red-600">
              地图加载失败: {{ mapError }}
            </div>
            <div
              v-if="drillLink"
              class="absolute top-3 right-3 z-10 w-80 rounded border bg-white p-3 shadow-lg"
            >
              <div class="mb-1 flex items-center justify-between">
                <span class="text-sm font-bold">
                  [{{ links.indexOf(drillLink) + 1 }}] {{ drillLink.name }}
                </span>
                <Button size="small" @click="closeDrill">关闭</Button>
              </div>
              <div class="text-xs">
                <div class="flex justify-between border-b py-1">
                  <span class="text-muted-foreground">生产环境</span>
                  <span>
                    {{ (drillLink.health?.primary?.host || drillLink.primary_site || '—') }}
                    {{ drillLink.health?.primary ? (drillLink.health.primary.reachable ? '（可达）' : '（不可达）') : '' }}
                  </span>
                </div>
                <div class="flex justify-between border-b py-1">
                  <span class="text-muted-foreground">容灾环境</span>
                  <span>
                    <template v-if="drillLink.health?.standby?.host">
                      {{ drillLink.health.standby.host }}
                      {{ drillLink.health.standby.reachable ? '（可达）' : '（不可达）' }}
                    </template>
                    <template v-else>未配置</template>
                  </span>
                </div>
                <div class="flex justify-between border-b py-1">
                  <span class="text-muted-foreground">复制状态</span>
                  <span v-if="drillLink.health?.standby?.is_replica">
                    IO {{ drillLink.health.standby.io || '-' }} / SQL
                    {{ drillLink.health.standby.sql || '-' }} / 延迟
                    {{ drillLink.health.standby.behind == null ? '-' : `${drillLink.health.standby.behind}s` }}
                  </span>
                  <span v-else>—</span>
                </div>
                <div class="flex justify-between border-b py-1">
                  <span class="text-muted-foreground">DNS</span>
                  <span>
                    <template v-if="drillLink.health?.dns?.domain">
                      {{ drillLink.health.dns.domain }} → {{ drillLink.health.dns.resolved_ip || '解析失败' }}
                      {{ drillLink.health.dns.in_sync ? '（一致）' : '（不一致）' }}
                    </template>
                    <template v-else>未配置</template>
                  </span>
                </div>
                <div class="flex justify-between border-b py-1">
                  <span class="text-muted-foreground">当前承载</span>
                  <span>{{ activeLabel(drillLink.active_site) }}</span>
                </div>
              </div>
              <div class="mt-2 flex gap-2">
                <Button size="small" @click="go(`/dr-switch?link_id=${drillLink.id}`)">去切换</Button>
                <Button size="small" @click="go('/dr-link')">链路详情</Button>
              </div>
              <div v-if="drillLink.health_error" class="mt-1 text-xs text-red-600">
                {{ drillLink.health_error }}
              </div>
            </div>
          </div>
          <div class="mt-1 flex flex-wrap gap-3 text-xs text-muted-foreground">
            <span><span class="inline-block size-2 rounded-full bg-green-500"></span> 健康</span>
            <span><span class="inline-block size-2 rounded-full bg-amber-500"></span> 警告</span>
            <span><span class="inline-block size-2 rounded-full bg-red-500"></span> 异常</span>
            <span>■=生产中心　▲=容灾中心</span>
            <span>→ 数据复制流（流向容灾中心）</span>
          </div>
        </div>

        <div class="rounded border p-3">
          <div class="mb-2 flex items-center gap-2">
            <span class="text-sm font-semibold">容灾业务清单</span>
            <Tag>{{ links.length }}</Tag>
          </div>
          <div class="max-h-[560px] overflow-y-auto">
            <div v-if="!links.length" class="py-6 text-center text-sm text-muted-foreground">
              尚未创建容灾链路，请前往「容灾链路」新建并配置站点地域
            </div>
            <div
              v-for="(l, i) in links"
              :key="l.id"
              class="mb-2 cursor-pointer rounded border p-2 text-sm hover:border-blue-400"
              :class="selectedId === l.id ? 'border-sky-500 ring-2 ring-sky-100' : ''"
              @click="selectLinkAndRender(l.id)"
            >
              <div class="flex flex-wrap items-center gap-1">
                <span class="mr-1 inline-flex size-5 items-center justify-center rounded bg-muted text-xs">
                  {{ i + 1 }}
                </span>
                <b>{{ l.name }}</b>
                <Tag :color="activeColor(l.active_site)">{{ activeLabel(l.active_site) }}</Tag>
                <span
                  class="ml-auto text-xs font-semibold"
                  :class="
                    healthOf(l).level === 'ok'
                      ? 'text-green-700'
                      : healthOf(l).level === 'warn'
                        ? 'text-amber-700'
                        : 'text-red-700'
                  "
                >
                  <span
                    class="mr-1 inline-block size-2 rounded-full"
                    :style="{ background: colorOf(healthOf(l).level) }"
                  ></span>
                  {{ healthOf(l).label }}
                </span>
              </div>
              <div class="mt-1 text-xs text-muted-foreground">
                <template v-if="(l.primary_region && l.primary_region.city) || (l.dr_region && l.dr_region.city)">
                  {{ cityName(l.primary_region) }} → {{ cityName(l.dr_region) }}
                </template>
                <template v-else>未配置站点地域</template>
                <span class="mx-1">|</span>
                <template v-if="l.primary_site || l.dr_site">
                  {{ l.primary_site || '—' }} → {{ l.dr_site || '—' }}
                </template>
                <template v-else>未填写主备站点</template>
              </div>
              <div class="mt-1 text-right">
                <Button size="small" @click.stop="go(`/dr-switch?link_id=${l.id}`)">切换</Button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="mt-3 rounded border p-3">
        <div class="mb-2 text-sm font-semibold">最近切换作业</div>
        <Table
          :columns="runColumns"
          :data-source="runs"
          :pagination="false"
          row-key="id"
          size="small"
        >
          <template #emptyText>
            <div class="py-4 text-center text-sm text-muted-foreground">暂无切换记录</div>
          </template>
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'direction'">
              {{ record.direction === 'failback' ? '回切' : '切换' }}
            </template>
            <template v-else-if="column.key === 'scope'">
              {{ runScopeName[record.scope] || '业务+DNS' }}
            </template>
            <template v-else-if="column.key === 'status'">
              <Tag :color="runStatusColor(record.status)">{{ record.status }}</Tag>
            </template>
            <template v-else-if="column.key === 'rto'">
              {{ record.rto_sec ? `${Number(record.rto_sec).toFixed(1)}s` : '—' }}
            </template>
            <template v-else-if="column.key === 'started_at'">
              {{ formatDateTime(record.started_at) }}
            </template>
            <template v-else-if="column.key === 'actions'">
              <Button size="small" @click="go(`/dr-switch?run_id=${record.id}`)">查看</Button>
            </template>
          </template>
        </Table>
        <div class="mt-2 flex gap-2">
          <Button @click="exportSwitch('csv')">导出 CSV</Button>
          <Button @click="exportSwitch('xlsx')">导出 Excel</Button>
        </div>
      </div>

      <div class="mt-3 rounded border p-3">
        <div class="mb-2 flex flex-wrap items-center gap-2">
          <span class="text-sm font-semibold">容灾事件时间线</span>
          <div class="ml-auto flex flex-wrap gap-2">
            <Button
              v-for="f in TL_FILTERS"
              :key="f.value"
              :type="tlKind === f.value ? 'primary' : 'default'"
              @click="tlKind = f.value; loadTimeline()"
            >
              {{ f.label }}
            </Button>
          </div>
          <Select
            v-model:value="tlDays"
            :options="[
              { label: '近 7 天', value: 7 },
              { label: '近 14 天', value: 14 },
              { label: '近 30 天', value: 30 },
            ]"
            style="width: 110px"
            @change="loadTimeline"
          />
        </div>
        <Spin :spinning="timelineLoading">
          <div v-if="!timeline.length" class="py-4 text-center text-sm text-muted-foreground">
            近 14 天无容灾事件
          </div>
          <div
            v-for="(e, ei) in timeline"
            :key="`${e.kind}-${e.id}-${ei}`"
            class="flex items-start gap-2 border-b py-2"
          >
            <span
              class="mt-2 inline-block size-2 flex-none rounded-full"
              :style="{ background: TL_COLORS[e.kind] || '#64748b' }"
            ></span>
            <div class="flex-grow-1 min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <Tag :color="TL_COLORS[e.kind] || 'default'" class="flex-none">{{ e.kind_label }}</Tag>
                <b class="text-sm">{{ e.title }}</b>
                <span v-if="e.link_name" class="text-xs text-muted-foreground">{{ e.link_name }}</span>
                <Tag v-if="e.snapshot" class="flex-none" color="warning">当前评估</Tag>
                <Tag v-if="e.detail?.slo_breached" class="flex-none" color="error">超出 RTO 目标</Tag>
                <span class="ml-auto text-xs text-muted-foreground">
                  {{ e.snapshot ? `评估于 ${e.at || ''}` : e.at || '' }}
                </span>
              </div>
              <div class="mt-1 text-xs text-muted-foreground">
                <span
                  :class="
                    e.severity === 'error'
                      ? 'text-red-600'
                      : e.severity === 'warn'
                        ? 'text-amber-600'
                        : 'text-green-600'
                  "
                >
                  {{ e.severity === 'error' ? '!' : e.severity === 'warn' ? '⚠' : '✓' }}
                </span>
                {{ e.summary || '' }}
              </div>
            </div>
            <Button
              v-if="['switch', 'drill', 'inspection'].includes(e.kind) || (e.kind === 'gap' && e.detail?.task_id)"
              class="flex-none"
              size="small"
              @click="drillEvent(e)"
            >
              查看
            </Button>
          </div>
        </Spin>
      </div>
    </Spin>
  </PageContainer>
</template>
