<script lang="ts" setup>
/**
 * /dr-link — 容灾链路 HA（DNS 记录、链路卡片与两步向导、切换引擎配置、自动策略、
 * 切换向导、拓扑与健康快照、候选备机池/站点/RTO-RPO 目标）。
 * 第二 Tab：异地容灾拉取（RemotePullPanel，直接调 /api/remote-pull/*）。
 * 深链：?tab=remote-pull|pull 切到拉取 Tab。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';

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
  Textarea,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  escapeHtml,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import RemotePullPanel from './RemotePullPanel.vue';

defineOptions({ name: 'AidbmDrLink' });

const route = useRoute();
const router = useRouter();
function go(path: string) {
  void router.push(path);
}

const activeTab = ref<'link' | 'remote-pull'>(
  ['pull', 'remote-pull'].includes(String(route.query.tab || '')) ? 'remote-pull' : 'link',
);

// ---------------- DNS 记录 ----------------
const dnsRecords = ref<any[]>([]);
const dnsConfPath = ref('');
const dnsLoading = ref(false);
const dnsAddOpen = ref(false);
const dnsSaving = ref(false);
const dnsForm = reactive({ domain: 'dr-mysql.test', ip: '192.168.220.140' });

async function dnsLoad() {
  dnsLoading.value = true;
  try {
    const res = await drApi.listDrDnsRecords();
    if (res?.ok === false) return message.error(res.error || '加载失败');
    dnsRecords.value = res?.records || [];
    dnsConfPath.value = res?.conf_path ? `配置: ${res.conf_path}` : '';
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    dnsLoading.value = false;
  }
}
function dnsShowAdd() {
  dnsForm.domain = 'dr-mysql.test';
  dnsForm.ip = '192.168.220.140';
  dnsAddOpen.value = true;
}
async function dnsSave() {
  const domain = dnsForm.domain.trim();
  const ip = dnsForm.ip.trim();
  if (!domain || !ip) return message.warning('请填写域名与 IP');
  dnsSaving.value = true;
  try {
    const res: any = await drApi.saveDrDnsRecord({ domain, ip });
    if (res?.ok === false) return message.error(res.error || '保存失败');
    message[res?.verified ? 'success' : 'warning'](
      `已保存 ✓ 解析验证: ${res?.resolved || '-'}${res?.verified ? '（一致）' : '（不一致，请检查）'}`,
    );
    dnsAddOpen.value = false;
    await dnsLoad();
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    dnsSaving.value = false;
  }
}
function dnsDel(domain: string) {
  Modal.confirm({
    content: `确认删除记录 ${domain}？（该域名将不再解析）`,
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.deleteDrDnsRecord(domain);
        if (res?.ok === false) return message.error(res.error || '删除失败');
        message.success('已删除');
        await dnsLoad();
      } catch (e) {
        message.error(getErrorMessage(e, '删除失败'));
      }
    },
    title: '删除 DNS 记录',
  });
}
function dnsSyncMeta(r: any): [string, string] {
  if (r.in_sync === true) return ['success', '解析一致'];
  if (r.in_sync === false) return ['error', '解析不一致'];
  return ['default', '无法解析'];
}
const dnsColumns = [
  { title: '域名', key: 'domain', width: 200 },
  { title: '指向 IP', key: 'ip', width: 160 },
  { title: '实时解析', key: 'resolved', width: 180 },
  { title: '状态', key: 'status', width: 120 },
  { title: '操作', key: 'actions', width: 90 },
];

// ---------------- 链路列表 ----------------
const links = ref<any[]>([]);
const linksLoading = ref(false);
const linkSources = ref<any[]>([]);
const monitorStates = ref<Record<string, any>>({});
const linkSummary = ref('—');

function parseJson(v: any, fallback: any) {
  if (v === null || v === undefined || v === '') return fallback;
  if (typeof v === 'object') return v;
  try {
    return JSON.parse(v);
  } catch {
    return fallback;
  }
}
function srcStatusMeta(status: any): [string, string] {
  const s = String(status || '').toLowerCase();
  if (s === 'failed' || s === 'red') return ['error', String(status)];
  if (['green', 'running', 'success'].includes(s)) return ['success', String(status)];
  if (['warn', 'yellow'].includes(s)) return ['warning', String(status)];
  return ['default', String(status || '-')];
}
function linkStatusMeta(status: string): [string, string] {
  const m: Record<string, [string, string]> = {
    active: ['success', 'active 主用'],
    broken: ['error', 'broken 中断'],
    filling: ['processing', 'filling 补传中'],
    standby: ['default', 'standby 待命'],
  };
  return m[status] || ['default', status || '-'];
}
function consistencyMeta(v: any): [string, string] {
  if (!v) return ['default', '未校验'];
  return v === 'pass' ? ['success', 'pass'] : v === 'warn' ? ['warning', 'warn'] : ['error', String(v)];
}
function autoState(l: any): { color: string; title: string; label: string } | null {
  const st = monitorStates.value[String(l.id)];
  if (!st) return null;
  if (st.alerted)
    return { color: 'error', label: '告警中', title: '主库连续探测失败，已告警待人工确认' };
  if (st.auto_running) return { color: 'processing', label: '自动切换中', title: '正在自动执行容灾切换' };
  if (st.auto_failover_error)
    return { color: 'error', label: '自动失败', title: `自动切换失败: ${st.auto_failover_error}` };
  return { color: 'success', label: '自动', title: `自动探测开启 · ${st.last_check_at || ''}` };
}
function sourceName(l: any) {
  const kind = l.source_kind || 'manual';
  if (kind === 'manual' || !l.source_id) return '';
  const cached = linkSources.value.find(
    (s) => s.kind === kind && Number(s.id) === Number(l.source_id),
  );
  return l.source_name || cached?.name || '数据源已删除';
}
function sourceStatus(l: any) {
  const kind = l.source_kind || 'manual';
  const cached = linkSources.value.find(
    (s) => s.kind === kind && Number(s.id) === Number(l.source_id),
  );
  return l.source_last_status || cached?.status || '';
}
function sourceDrift(l: any) {
  const kind = l.source_kind || 'manual';
  const cached = linkSources.value.find(
    (s) => s.kind === kind && Number(s.id) === Number(l.source_id),
  );
  if (!cached) return false;
  return Boolean(
    (cached.primary_site && cached.primary_site !== (l.primary_site || '')) ||
      (cached.dr_site && cached.dr_site !== (l.dr_site || '')),
  );
}
function linkSourceKindLabel(kind: string) {
  return kind === 'sync_task' ? '同步任务' : '实时任务';
}
const groupedSources = computed(() => {
  const groups = [
    { icon: '⇄', kind: 'sync_task', label: '数据同步任务' },
    { icon: '◉', kind: 'rt_task', label: '实时保护任务' },
  ];
  return groups
    .map((g) => ({ ...g, items: linkSources.value.filter((s) => s.kind === g.kind) }))
    .filter((g) => g.items.length > 0);
});

async function loadLinkSources() {
  try {
    const res = await drApi.listLinkSources();
    linkSources.value = asList(res);
    return;
  } catch {
    // 降级：前端聚合旧同步/实时任务
  }
  const items: any[] = [];
  try {
    for (const s of asList(await drApi.listLegacySyncTasks())) {
      if (s.enabled !== undefined && !Number(s.enabled)) continue;
      const st = String(s.src_host || '');
      const dt = String(s.tgt_host || '');
      items.push({
        db_type: s.src_db_type || s.db_type || '',
        dr_site: dt + (s.tgt_port ? `:${s.tgt_port}` : ''),
        id: Number(s.id),
        kind: 'sync_task',
        name: s.name || `同步任务 ${s.id}`,
        primary_site: st + (s.src_port ? `:${s.src_port}` : ''),
        status: s.last_status || s.status || 'never',
      });
    }
  } catch {
    // 跳过
  }
  try {
    const rt: any = await drApi.listRtTasks();
    for (const t of rt?.items || []) {
      const h = t.health || {};
      items.push({
        db_type: t.db_type || '',
        dr_site: '',
        id: Number(t.id),
        kind: 'rt_task',
        name: t.name || `实时任务 ${t.id}`,
        primary_site: '',
        rpo_sec: h.rpo_actual_sec,
        rt_mode: t.rt_mode || '',
        status: h.health || 'unknown',
      });
    }
  } catch {
    // 跳过
  }
  linkSources.value = items;
}

async function loadLinkMonitor() {
  monitorStates.value = {};
  try {
    const mon = await drApi.getLinkMonitorStates();
    monitorStates.value = mon?.states || {};
  } catch {
    // 忽略
  }
}

async function loadLinks() {
  linksLoading.value = true;
  try {
    await loadLinkSources();
    await loadLinkMonitor();
    const res = await drApi.listDisasterLinks();
    links.value = asList(res);
    const active = links.value.filter((l) => l.status === 'active').length;
    const broken = links.value.filter((l) => l.status === 'broken').length;
    linkSummary.value = `共 ${links.value.length} 条链路 · 主用 ${active} · 中断 ${broken}`;
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    linksLoading.value = false;
  }
}

// ---------------- 新建 / 编辑链路（两步向导） ----------------
const linkModalOpen = ref(false);
const linkSaving = ref(false);
const linkStep = ref(1);
const linkError = ref('');
const linkSourcesLoading = ref(false);
const selectedSource = ref<any>(null);
const linkForm = reactive({
  dr_region: '',
  dr_site: '',
  enabled: '1',
  id: '',
  manual_mode: false,
  name: '',
  note: '',
  primary_region: '',
  primary_site: '',
  route_policy: '',
  source_id: '',
  source_kind: 'manual',
  status: 'standby',
});
const linkModalTitle = computed(() => (linkForm.id ? '编辑容灾链路' : '新增容灾链路'));

function regionInputToJson(text: string) {
  const s = (text || '').trim();
  if (!s) return null;
  const parts = s.split(',').map((x) => x.trim());
  if (parts.length < 2) return { city: parts[0] || '', lat: null, lon: null };
  const lat = Number.parseFloat(parts[1] ?? '');
  const lon = Number.parseFloat(parts[2] ?? '');
  return {
    city: parts[0],
    lat: Number.isNaN(lat) ? null : lat,
    lon: Number.isNaN(lon) ? null : lon,
  };
}
function regionJsonToInput(obj: any) {
  if (!obj || typeof obj !== 'object') return '';
  const city = obj.city || '';
  if (!city) return '';
  return obj.lat !== null && obj.lat !== undefined && obj.lon !== null && obj.lon !== undefined
    ? `${city},${obj.lat},${obj.lon}`
    : city;
}
function resetLinkForm() {
  Object.assign(linkForm, {
    dr_region: '',
    dr_site: '',
    enabled: '1',
    id: '',
    manual_mode: false,
    name: '',
    note: '',
    primary_region: '',
    primary_site: '',
    route_policy: '',
    source_id: '',
    source_kind: 'manual',
    status: 'standby',
  });
  linkError.value = '';
  selectedSource.value = null;
}
function defaultRoutePolicy(src: any) {
  const endpoint = src?.dr_site || src?.primary_site || '';
  if (!endpoint) return [];
  return [{ enabled: true, endpoint, priority: 1, provider: '默认专线' }];
}
function pickSource(kind: string, id: number) {
  const src = linkSources.value.find(
    (s) => s.kind === kind && Number(s.id) === Number(id),
  );
  if (!src) return;
  selectedSource.value = src;
  linkForm.source_kind = kind;
  linkForm.source_id = String(id);
  linkForm.manual_mode = false;
  if (!linkForm.name.trim()) linkForm.name = `${src.name} 容灾链路`;
  linkForm.primary_site = src.primary_site || '';
  linkForm.dr_site = src.dr_site || '';
  const rp = defaultRoutePolicy(src);
  linkForm.route_policy = rp.length > 0 ? JSON.stringify(rp, null, 2) : '';
}
function gotoStep(step: number) {
  linkError.value = '';
  if (step === 2) {
    if (!linkForm.manual_mode && !selectedSource.value) {
      linkError.value = '请先选择一个数据源，或勾选「手工模式」';
      return;
    }
    if (linkForm.manual_mode) {
      linkForm.source_kind = 'manual';
      linkForm.source_id = '';
      selectedSource.value = null;
    }
    linkStep.value = 2;
  } else {
    linkStep.value = 1;
  }
}
async function openLinkModal() {
  resetLinkForm();
  linkStep.value = 1;
  linkModalOpen.value = true;
  linkSourcesLoading.value = true;
  try {
    await loadLinkSources();
  } finally {
    linkSourcesLoading.value = false;
  }
}
async function editLink(id: number, thenRebind = false) {
  try {
    const l: any = await drApi.getDisasterLink(id);
    resetLinkForm();
    linkModalOpen.value = true;
    linkForm.id = String(id);
    linkForm.name = l.name || '';
    linkForm.status = l.status || 'standby';
    linkForm.enabled = l.enabled ? '1' : '0';
    linkForm.primary_site = l.primary_site || '';
    linkForm.dr_site = l.dr_site || '';
    linkForm.primary_region = regionJsonToInput(l.primary_region);
    linkForm.dr_region = regionJsonToInput(l.dr_region);
    linkForm.route_policy = l.route_policy ? JSON.stringify(l.route_policy, null, 2) : '';
    linkForm.note = l.note || '';
    const kind = l.source_kind || 'manual';
    linkForm.source_kind = kind;
    linkForm.source_id = l.source_id ? String(l.source_id) : '';
    if (kind === 'manual' || !l.source_id) {
      linkForm.manual_mode = true;
      linkStep.value = 2;
      return;
    }
    linkSourcesLoading.value = true;
    try {
      await loadLinkSources();
    } finally {
      linkSourcesLoading.value = false;
    }
    selectedSource.value =
      linkSources.value.find(
        (s) => s.kind === kind && Number(s.id) === Number(l.source_id),
      ) || {
        dr_site: l.dr_site || '',
        id: Number(l.source_id),
        kind,
        name: l.source_name || '数据源已删除',
        primary_site: l.primary_site || '',
        status: l.source_last_status || '',
      };
    linkStep.value = 2;
    if (thenRebind) {
      pickSource(kind, Number(l.source_id));
      message.success('已按数据源当前地址重新回填，确认后点击保存');
    }
  } catch (e) {
    message.error(getErrorMessage(e, '读取链路失败'));
  }
}
function rebindLinkSource(l: any) {
  void editLink(Number(l.id), true);
}
async function saveLink() {
  linkError.value = '';
  const name = linkForm.name.trim();
  if (!name) {
    linkError.value = '链路名称为必填';
    return;
  }
  let routePolicy: any = null;
  const rpRaw = linkForm.route_policy.trim();
  if (rpRaw) {
    try {
      routePolicy = JSON.parse(rpRaw);
    } catch (e: any) {
      linkError.value = `路由策略不是合法 JSON: ${e.message}`;
      return;
    }
  }
  const sourceKind = linkForm.source_kind || 'manual';
  const sourceId = Number(linkForm.source_id || 0);
  if (sourceKind !== 'manual' && !sourceId) {
    linkError.value = '已选择数据源类型但缺少源 ID，请返回第一步重新选择';
    return;
  }
  const payload: Record<string, any> = {
    dr_region: regionInputToJson(linkForm.dr_region),
    dr_site: linkForm.dr_site.trim(),
    enabled: linkForm.enabled === '1' ? 1 : 0,
    name,
    note: linkForm.note.trim(),
    primary_region: regionInputToJson(linkForm.primary_region),
    primary_site: linkForm.primary_site.trim(),
    source_id: sourceKind === 'manual' ? null : sourceId,
    source_kind: sourceKind,
    status: linkForm.status,
  };
  if (routePolicy) payload.route_policy = routePolicy;
  linkSaving.value = true;
  try {
    const res: any = linkForm.id
      ? await drApi.updateDisasterLink(Number(linkForm.id), payload)
      : await drApi.createDisasterLink(payload);
    if (isApiError(res)) {
      linkError.value = getApiErrorText(res);
      return;
    }
    message.success(linkForm.id ? '链路已更新' : '链路已创建');
    linkModalOpen.value = false;
    await loadLinks();
  } catch (e) {
    linkError.value = getErrorMessage(e);
  } finally {
    linkSaving.value = false;
  }
}
function deleteLink(id: number) {
  Modal.confirm({
    content: '确认删除该容灾链路？此操作不可恢复。',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.deleteDisasterLink(id);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('链路已删除');
        await loadLinks();
      } catch (e) {
        message.error(getErrorMessage(e));
      }
    },
    title: '删除容灾链路',
  });
}

// ---------------- 切换引擎配置 ----------------
const fcfgOpen = ref(false);
const fcfgSaving = ref(false);
const fcfgLinkId = ref(0);
const fcfgForm = reactive({
  dns_domain: '',
  dns_provider: 'dnsmasq',
  p_has_password: false,
  p_host: '',
  p_password: '',
  p_port: 3306,
  p_user: '',
  repl_user: '',
  s_has_password: false,
  s_host: '',
  s_password: '',
  s_port: 3306,
  s_user: '',
  slo: undefined as number | undefined,
});
async function openFailCfg(id: number) {
  fcfgLinkId.value = id;
  try {
    const d: any = await drApi.getFailoverConfig(id);
    const p = d?.primary_conn || {};
    const s = d?.standby_conn || {};
    Object.assign(fcfgForm, {
      dns_domain: d?.dns?.domain || '',
      dns_provider: d?.dns?.provider || '',
      p_has_password: !!p.has_password,
      p_host: p.host || '',
      p_password: '',
      p_port: p.port || 3306,
      p_user: p.user || '',
      repl_user: d?.replication_user || '',
      s_has_password: !!s.has_password,
      s_host: s.host || '',
      s_password: '',
      s_port: s.port || 3306,
      s_user: s.user || '',
      slo: d?.slo_rto_sec || undefined,
    });
    fcfgOpen.value = true;
  } catch (e) {
    message.error(getErrorMessage(e, '读取配置失败'));
  }
}
async function saveFailCfg() {
  const body: Record<string, any> = {
    dns: { domain: fcfgForm.dns_domain.trim(), provider: fcfgForm.dns_provider },
    primary_conn: {
      host: fcfgForm.p_host.trim(),
      password: fcfgForm.p_password,
      port: Number(fcfgForm.p_port) || 3306,
      user: fcfgForm.p_user.trim(),
    },
    replication_user: fcfgForm.repl_user.trim(),
    standby_conn: {
      host: fcfgForm.s_host.trim(),
      password: fcfgForm.s_password,
      port: Number(fcfgForm.s_port) || 3306,
      user: fcfgForm.s_user.trim(),
    },
  };
  const slo = Number(fcfgForm.slo);
  if (slo > 0) body.slo_rto_sec = slo;
  if (!body.primary_conn.host) return message.warning('主库地址必填');
  fcfgSaving.value = true;
  try {
    const res: any = await drApi.saveFailoverConfig(fcfgLinkId.value, body);
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('切换引擎配置已保存');
    fcfgOpen.value = false;
    await loadLinks();
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    fcfgSaving.value = false;
  }
}

// ---------------- 自动切换策略 ----------------
const autoOpen = ref(false);
const autoSaving = ref(false);
const autoLinkId = ref(0);
const autoNoCfg = ref(false);
const autoForm = reactive({
  check_interval_sec: 30,
  consecutive_failures: 3,
  enabled: false,
  mode: 'alert' as 'alert' | 'auto',
});
async function openDrAuto(id: number) {
  autoLinkId.value = id;
  try {
    const d: any = await drApi.getAutoPolicy(id);
    const p = d?.policy || {};
    autoForm.enabled = !!p.enabled;
    autoForm.check_interval_sec = p.check_interval_sec || 30;
    autoForm.consecutive_failures = p.consecutive_failures || 3;
    autoForm.mode = p.require_manual_confirm ? 'alert' : 'auto';
    autoNoCfg.value = !d?.has_failover_config;
    autoOpen.value = true;
  } catch (e) {
    message.error(getErrorMessage(e, '读取策略失败'));
  }
}
async function saveDrAuto() {
  autoSaving.value = true;
  try {
    const res: any = await drApi.saveAutoPolicy(autoLinkId.value, {
      check_interval_sec: Number(autoForm.check_interval_sec) || 30,
      consecutive_failures: Number(autoForm.consecutive_failures) || 3,
      enabled: !!autoForm.enabled,
      require_manual_confirm: autoForm.mode === 'alert',
    });
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('自动切换策略已保存');
    autoOpen.value = false;
    await loadLinks();
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    autoSaving.value = false;
  }
}

// ---------------- 切换向导 ----------------
const wizOpen = ref(false);
const wizStep = ref(1);
const wizLinkId = ref(0);
const wizSnapshot = ref<any>(null);
const wizForce = ref(false);
const wizRunning = ref(false);
const wizResult = ref<any>(null);
const wizError = ref('');

async function wizPrecheck() {
  wizStep.value = 1;
  wizError.value = '';
  wizResult.value = null;
  try {
    const d: any = await drApi.getLinkHealth(wizLinkId.value);
    wizSnapshot.value = d?.snapshot || {};
    wizForce.value = !!wizSnapshot.value?.primary?.reachable;
    wizStep.value = 2;
  } catch (e) {
    wizError.value = getErrorMessage(e, '预检失败');
  }
}
async function openFailoverWizard(id: number) {
  wizLinkId.value = id;
  wizSnapshot.value = null;
  wizForce.value = false;
  wizResult.value = null;
  wizOpen.value = true;
  await wizPrecheck();
}
async function wizExecute() {
  const doExec = async () => {
    wizRunning.value = true;
    try {
      const res: any = await drApi.linkFailover(wizLinkId.value, { force: wizForce.value });
      wizResult.value = { ok: true, result: res?.result || {} };
      wizStep.value = 3;
      await loadLinks();
    } catch (e) {
      wizResult.value = { error: getErrorMessage(e), ok: false };
      wizStep.value = 3;
    } finally {
      wizRunning.value = false;
    }
  };
  if (wizForce.value) {
    Modal.confirm({
      content: '主库仍可达，确认强制切换？（可能造成双主/数据分歧）',
      okText: '强制切换',
      okType: 'danger',
      onOk: doExec,
      title: '强制切换确认',
    });
  } else {
    await doExec();
  }
}

// ---------------- 拓扑与健康快照 ----------------
const topoOpen = ref(false);
const topoLinkId = ref(0);
const topoName = ref('');
const topoLive = ref(false);
const topoHtml = ref('');
const topoCheckedAt = ref('');
const topoError = ref('');
let topoTimer: ReturnType<typeof setInterval> | null = null;

function esc(s: any) {
  return escapeHtml(s == null ? '' : s);
}
function buildTopoHtml(link: any, snap: any, cfg: any, hist: any[]) {
  const pc = cfg.primary_conn || {};
  const sc = cfg.standby_conn || {};
  const dnsCfg = cfg.dns || {};
  const p = snap?.primary || null;
  const s = snap?.standby || null;
  const d = snap?.dns || null;
  const pOk = p ? !!p.reachable : null;
  const sRep = s ? !!s.is_replica : null;
  const sIo = s ? s.io === 'Yes' : null;
  const sSql = s ? s.sql === 'Yes' : null;
  const pClass = pOk === null ? '' : pOk ? 'primary' : 'bad';
  const sClass = s ? (sIo && sSql ? 'standby' : sRep ? 'standby' : 'bad') : '';
  const srcName =
    link.source_name ||
    (link.source_kind === 'rt_task'
      ? '实时备份任务'
      : link.source_kind === 'sync_task'
        ? '数据同步任务'
        : '手工链路（无数据源）');
  let svg =
    '<svg class="h-auto w-full" viewBox="0 0 920 330" xmlns="http://www.w3.org/2000/svg">' +
    '<defs><marker id="drArrow" markerWidth="9" markerHeight="7" refX="8" refY="3.5" orient="auto">' +
    '<polygon points="0 0, 9 3.5, 0 7" fill="#0d9488"/></marker>' +
    '<marker id="drArrowAmber" markerWidth="9" markerHeight="7" refX="8" refY="3.5" orient="auto">' +
    '<polygon points="0 0, 9 3.5, 0 7" fill="#f59e0b"/></marker></defs>';
  const rect = (x: number, y: number, w: number, h: number, cls: string) =>
    `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="10" fill="#fff" stroke="${
      cls === 'primary' ? '#0d9488' : cls === 'standby' ? '#3b82f6' : cls === 'bad' ? '#ef4444' : '#cbd5e1'
    }" stroke-width="${cls === 'bad' || cls === 'primary' ? 2.5 : 1.5}"/>`;
  const txt = (x: number, y: number, text: string, cls: string, anchor?: string) =>
    `<text x="${x}" y="${y}" font-size="${cls === 'label' ? 13 : 11}" font-weight="${
      cls === 'label' ? 600 : 400
    }" fill="${cls === 'label' ? '#1e293b' : '#64748b'}"${anchor ? ` text-anchor="${anchor}"` : ''}>${esc(
      text,
    )}</text>`;
  svg += rect(360, 18, 200, 58, d && d.in_sync ? 'primary' : '');
  svg += txt(460, 42, `应用接入 · ${dnsCfg.domain || '未配置 DNS'}`, 'label', 'middle');
  svg += txt(
    460,
    60,
    d
      ? `解析 → ${d.resolved_ip || '?'}${d.in_sync ? '（与主库一致）' : '（与主库不一致！）'}`
      : '业务通过域名接入，切换时自动牵引',
    'sub',
    'middle',
  );
  svg += rect(30, 248, 250, 58, link.source_kind === 'manual' ? '' : 'standby');
  svg += txt(155, 272, `数据源：${srcName}`, 'sub', 'middle');
  svg += txt(
    155,
    290,
    link.source_kind === 'manual'
      ? '一致性校验需绑定实时/同步任务'
      : `状态: ${link.source_last_status || '-'}`,
    'sub',
    'middle',
  );
  svg += rect(140, 140, 260, 92, pClass);
  svg += txt(270, 165, '主库 PRIMARY', 'label', 'middle');
  svg += txt(270, 186, `${pc.host || link.primary_site || '-'}:${pc.port || ''}`, 'sub', 'middle');
  svg += txt(
    270,
    206,
    p
      ? pOk
        ? `可达 · 可写${p.version ? ` · ${p.version}` : ''}`
        : `不可达 · ${String(p.error || '').slice(0, 30)}`
      : '未探测（缺主库连接配置）',
    'sub',
    'middle',
  );
  svg += rect(540, 140, 260, 92, sClass);
  svg += txt(670, 165, '备库 STANDBY', 'label', 'middle');
  svg += txt(670, 186, `${sc.host || link.dr_site || '-'}:${sc.port || ''}`, 'sub', 'middle');
  svg += txt(
    670,
    206,
    s
      ? `复制: IO=${s.io || '?'} SQL=${s.sql || '?'}${s.behind != null ? ` · 延迟 ${s.behind}s` : ''}`
      : '未探测（缺备库连接配置）',
    'sub',
    'middle',
  );
  svg +=
    '<path d="M 380 76 Q 260 100 270 140" fill="none" stroke="#f59e0b" stroke-width="2" marker-end="url(#drArrowAmber)"/>';
  svg += s && s.io === 'Yes'
    ? '<path d="M 400 186 L 540 186" fill="none" stroke="#0d9488" stroke-width="2" marker-end="url(#drArrow)"/>'
    : '<path d="M 400 186 L 540 186" fill="none" stroke="#0d9488" stroke-width="2" stroke-dasharray="5 4" marker-end="url(#drArrow)"/>';
  svg += txt(470, 178, `复制流${cfg.replication_user ? ` · ${cfg.replication_user}` : ''}`, 'sub', 'middle');
  svg +=
    '<path d="M 155 248 L 200 232" fill="none" stroke="#0d9488" stroke-width="2" stroke-dasharray="5 4" marker-end="url(#drArrow)"/>';
  svg += '</svg>';

  let html = `<div class="grid grid-cols-1 gap-3 lg:grid-cols-12"><div class="lg:col-span-7">${svg}</div><div class="lg:col-span-5">`;
  html += '<div class="mb-1 text-sm font-semibold">健康快照</div>';
  const monState = monitorStates.value[String(link.id)] || monitorStates.value[link.id] || {};
  html += '<table class="mb-3 w-full text-sm"><tbody>';
  html += `<tr><th class="w-28 py-1 text-left text-muted-foreground">主库</th><td>${
    p
      ? `<span class="font-semibold ${pOk ? 'text-green-600' : 'text-red-600'}">${pOk ? '可达' : '不可达'}</span> <span class="text-xs text-muted-foreground">${esc(p.host)}:${esc(p.port)}</span>`
      : '未配置'
  }</td></tr>`;
  html += `<tr><th class="py-1 text-left text-muted-foreground">备库复制</th><td>${
    s
      ? sRep
        ? `<span class="font-semibold text-green-600">复制中</span> IO=${esc(s.io)} SQL=${esc(s.sql)}${s.behind != null ? ` · 延迟 ${esc(s.behind)}s` : ''}`
        : `<span class="font-semibold text-red-600">未在复制</span>${s.error ? ` <span class="text-xs text-muted-foreground">${esc(String(s.error).slice(0, 60))}</span>` : ''}`
      : '未配置'
  }</td></tr>`;
  html += `<tr><th class="py-1 text-left text-muted-foreground">DNS 一致性</th><td>${
    d
      ? `<span class="font-semibold ${d.in_sync ? 'text-green-600' : 'text-red-600'}">${d.in_sync ? '一致' : '不一致'}</span> <span class="text-xs">${esc(d.domain)} → ${esc(d.resolved_ip || '?')}</span>`
      : '未配置'
  }</td></tr>`;
  html += `<tr><th class="py-1 text-left text-muted-foreground">自动监控</th><td>${
    monState?.enabled
      ? `<span class="font-semibold text-blue-600">运行中</span> 连续失败 ${esc(monState.consecutive_failures || 0)} 次`
      : '<span class="text-muted-foreground">未开启</span>（可在「策略」中开启自动切换）'
  }</td></tr>`;
  html += '</tbody></table></div></div>';
  html += `<div class="mt-2 text-sm font-semibold">切换历史（${hist.length} 次）</div>`;
  if (hist.length > 0) {
    for (const h of hist.slice(0, 10)) {
      const ok = (h.steps || []).every((st: any) => st.ok);
      html += `<div class="flex items-start gap-2 border-b py-1 text-xs"><span class="mt-1 inline-block size-2 flex-none rounded-full ${ok ? 'bg-green-500' : 'bg-red-500'}"></span><div><b>${
        h.direction === 'failover' ? '故障切换' : h.direction === 'failback' ? '回切' : h.direction || '-'
      }</b> → ${esc(h.to || '-')} <span class="ml-2">RTO ${h.rto_sec != null ? `${esc(h.rto_sec)}s` : '-'}</span><div class="text-muted-foreground">${esc((h.at || '').replace('T', ' '))} · 步骤: ${(h.steps || [])
        .map((st: any) => `${st.ok ? '✓' : '✗'}${esc(st.name)}`)
        .join(' → ')}</div></div></div>`;
    }
  } else {
    html += '<div class="py-2 text-xs text-muted-foreground">暂无切换记录（执行「切换」或「回切」后在此展示每一步进度与 RTO）</div>';
  }
  return html;
}

async function renderTopo() {
  const link = links.value.find((l) => Number(l.id) === Number(topoLinkId.value));
  if (!link) return;
  const cfg = parseJson(link.failover_config, {});
  const hist = parseJson(link.failover_history, []);
  let snap: any = null;
  topoError.value = '';
  try {
    const resp: any = await drApi.getLinkHealth(link.id);
    if (resp?.snapshot) snap = resp.snapshot;
    else if (resp?.error) topoError.value = resp.error;
  } catch (e) {
    topoError.value = getErrorMessage(e, '探测失败');
  }
  topoCheckedAt.value = snap ? `最近探测: ${String(snap.checked_at || '').replace('T', ' ')}` : '';
  let html = '';
  if (topoError.value && !snap) {
    html += `<div class="mb-2 rounded border border-amber-300 bg-amber-50 p-2 text-xs">探测失败：${esc(topoError.value)}（请在「配置」中完善主备连接后重试）</div>`;
  }
  html += buildTopoHtml(link, snap, cfg, hist);
  topoHtml.value = html;
}
async function openDrTopo(id: number) {
  const link = links.value.find((l) => Number(l.id) === Number(id));
  if (!link) return message.warning('链路数据未加载，请刷新后重试');
  topoLinkId.value = id;
  topoName.value = `· ${link.name || `链路 ${id}`}`;
  topoOpen.value = true;
  topoHtml.value = '<div class="py-4 text-center text-sm text-muted-foreground">正在探测主库/备库/DNS…</div>';
  await renderTopo();
  if (topoTimer) clearInterval(topoTimer);
  topoTimer = setInterval(() => {
    if (!topoOpen.value) {
      if (topoTimer) clearInterval(topoTimer);
      topoTimer = null;
      return;
    }
    if (topoLive.value) void renderTopo();
  }, 10_000);
}

// ---------------- 候选备机池 / 站点 / 目标 ----------------
const candOpen = ref(false);
const candLoading = ref(false);
const candLinkId = ref(0);
const cands = ref<any[]>([]);
const candSites = ref<any[]>([]);
const candTargets = reactive({ rto_target_sec: 300, rpo_target_min: 15, source: '' });
const candProbe = reactive<Record<number, { ok: boolean; text: string }>>({});
const siteForm = reactive({ city: '', host: '', name: '', site_role: 'standby' });
const addCandOpen = ref(false);
const candForm = reactive({
  host: '',
  name: '',
  password: '',
  port: 3306,
  priority: 100,
  site_id: undefined as number | undefined,
  username: 'root',
});

async function loadCandData(id: number) {
  candLoading.value = true;
  try {
    const [c, t, s] = await Promise.all([
      drApi.listLinkCandidates(id),
      drApi.getLinkTargets(id),
      drApi.listDrSites(),
    ]);
    cands.value = (c as any)?.candidates || [];
    candSites.value = (s as any)?.sites || [];
    candTargets.rto_target_sec = Number((t as any)?.rto_target_sec || 300);
    candTargets.rpo_target_min = Number((t as any)?.rpo_target_min ?? 15);
    candTargets.source = (t as any)?.source || '';
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    candLoading.value = false;
  }
}
async function openDrCandidates(id: number) {
  candLinkId.value = id;
  candOpen.value = true;
  await loadCandData(id);
}
async function saveTargets() {
  try {
    const res = await drApi.saveLinkTargets(candLinkId.value, {
      rpo_target_min: Number(candTargets.rpo_target_min),
      rto_target_sec: Number(candTargets.rto_target_sec),
    });
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('目标已保存');
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  }
}
async function addSite() {
  if (!siteForm.name.trim()) return message.warning('请填写站点名称');
  try {
    const res = await drApi.createDrSite({
      city: siteForm.city.trim(),
      host: siteForm.host.trim(),
      name: siteForm.name.trim(),
      site_role: siteForm.site_role,
    });
    if (isApiError(res)) return message.error(getApiErrorText(res));
    message.success('站点已新增');
    siteForm.name = '';
    siteForm.city = '';
    siteForm.host = '';
    await loadCandData(candLinkId.value);
  } catch (e) {
    message.error(getErrorMessage(e, '新增失败'));
  }
}
function showDrCandAdd() {
  Object.assign(candForm, {
    host: '',
    name: '',
    password: '',
    port: 3306,
    priority: 100,
    site_id: undefined,
    username: 'root',
  });
  addCandOpen.value = true;
}
async function saveCand() {
  if (!candForm.host.trim()) return message.warning('请填写主机 IP');
  try {
    const res = await drApi.createLinkCandidate(candLinkId.value, {
      host: candForm.host.trim(),
      name: candForm.name.trim(),
      password: candForm.password,
      port: Number(candForm.port),
      priority: Number(candForm.priority),
      site_id: candForm.site_id || null,
      username: candForm.username.trim(),
    });
    if (isApiError(res)) return message.error(getApiErrorText(res));
    addCandOpen.value = false;
    message.success('候选已新增');
    await loadCandData(candLinkId.value);
  } catch (e) {
    message.error(getErrorMessage(e, '新增失败'));
  }
}
async function probeCand(cid: number) {
  candProbe[cid] = { ok: false, text: '探测中…' };
  try {
    const r: any = await drApi.probeLinkCandidate(cid);
    candProbe[cid] = {
      ok: !!r?.healthy,
      text:
        `${r?.healthy ? '具备接管条件' : '不具备接管条件'} · ${r?.reason || '—'}` +
        (r?.io ? ` · IO=${r.io} SQL=${r.sql}` : ''),
    };
  } catch (e) {
    candProbe[cid] = { ok: false, text: `探测失败：${getErrorMessage(e)}` };
  }
}
function delCand(cid: number) {
  Modal.confirm({
    content: '确认删除该候选备机？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.deleteLinkCandidate(cid);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('候选已删除');
        await loadCandData(candLinkId.value);
      } catch (e) {
        message.error(getErrorMessage(e, '删除失败'));
      }
    },
    title: '删除候选',
  });
}
function siteNameOf(id: any) {
  return candSites.value.find((s) => s.id === id)?.name || '-';
}

// ---------------- 卡片快捷操作 ----------------
function runFailback(l: any) {
  Modal.confirm({
    content: '确认执行回切？\n流程：旧主追平增量 → 提升为主 → 现主转从 → DNS 切回。',
    okText: '回切',
    okType: 'danger',
    onOk: async () => {
      try {
        const res: any = await drApi.linkFailback(Number(l.id));
        message.success(
          `回切成功 ✓ RTO ${res?.result?.rto_sec ?? '-'}s，已切回 ${res?.result?.to ?? '-'}`,
        );
        await loadLinks();
      } catch (e) {
        message.error(getErrorMessage(e, '回切失败'));
      }
    },
    title: '确认执行回切',
  });
}
async function selectRoute(l: any) {
  try {
    const r: any = await drApi.selectLinkRoute(Number(l.id));
    if (r?.ok)
      message.success(
        `已选路 → ${r.selected?.provider || '-'} (${r.selected?.latency_ms || 0}ms)`,
      );
    else message.warning(r?.error || '选路失败');
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
async function fillGap(l: any) {
  try {
    const r: any = await drApi.fillLinkGap(Number(l.id));
    message.success(`日志填补: ${r?.message || r?.result || '完成'}`);
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
async function checkConsistency(l: any) {
  try {
    const r: any = await drApi.checkLinkConsistency(Number(l.id));
    const res = r?.result || '-';
    const type = res === 'pass' ? 'success' : res === 'warn' ? 'warning' : 'error';
    message[type](
      `一致性校验: ${res}${r?.match_rate != null ? ` (匹配 ${r.match_rate}%)` : ''}`,
    );
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}

onMounted(async () => {
  await dnsLoad();
  await loadLinks();
});
onUnmounted(() => {
  if (topoTimer) clearInterval(topoTimer);
});
</script>

<template>
  <PageContainer
    subtitle="双运营商专线智能选路 · 日志间隙自动填补 · 备端只读一致性校验"
    title="容灾链路 HA"
  >
    <div class="mb-3 flex gap-2 border-b">
      <button
        class="border-b-2 px-3 py-2 text-sm"
        :class="activeTab === 'link' ? 'border-primary font-semibold text-primary' : 'border-transparent text-muted-foreground'"
        type="button"
        @click="activeTab = 'link'"
      >
        容灾链路
      </button>
      <button
        class="border-b-2 px-3 py-2 text-sm"
        :class="activeTab === 'remote-pull' ? 'border-primary font-semibold text-primary' : 'border-transparent text-muted-foreground'"
        type="button"
        @click="activeTab = 'remote-pull'"
      >
        异地容灾拉取
      </button>
    </div>

    <template v-if="activeTab === 'link'">
      <!-- DNS -->
      <div class="mb-3 rounded border p-3">
        <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div class="text-sm font-semibold">
            DNS 记录管理
            <span class="ml-2 text-xs font-normal text-muted-foreground">{{ dnsConfPath }}</span>
          </div>
          <Space>
            <Button type="primary" @click="dnsShowAdd">新增记录</Button>
            <Button :loading="dnsLoading" @click="dnsLoad">刷新</Button>
          </Space>
        </div>
        <Table
          :columns="dnsColumns"
          :data-source="dnsRecords"
          :loading="dnsLoading"
          :pagination="false"
          row-key="domain"
          size="small"
        >
          <template #emptyText>
            <div class="py-4 text-center text-sm text-muted-foreground">
              暂无 A 记录，点击「新增记录」添加容灾域名
            </div>
          </template>
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'domain'"><code>{{ record.domain }}</code></template>
            <template v-else-if="column.key === 'ip'"><code>{{ record.ip }}</code></template>
            <template v-else-if="column.key === 'resolved'">
              <code class="text-xs">{{ record.resolved_ip || '-' }}</code>
            </template>
            <template v-else-if="column.key === 'status'">
              <Tag :color="dnsSyncMeta(record)[0]">{{ dnsSyncMeta(record)[1] }}</Tag>
            </template>
            <template v-else-if="column.key === 'actions'">
              <Button danger size="small" @click="dnsDel(record.domain)">删除</Button>
            </template>
          </template>
        </Table>
        <div class="mt-2 text-xs text-muted-foreground">
          容灾切换时平台自动改写此处 A 记录完成流量牵引（业务走域名访问，IP 解耦）。
          客户端 /etc/resolv.conf 需指向本 DNS 服务器。支持 dnsmasq（容器 / systemd）。
        </div>
      </div>

      <!-- 操作栏 -->
      <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
        <Space>
          <Button type="primary" @click="openLinkModal">新增容灾链路</Button>
          <Button :loading="linksLoading" @click="loadLinks">刷新</Button>
        </Space>
        <span class="text-xs text-muted-foreground">{{ linkSummary }}</span>
      </div>

      <div
        v-if="!links.length"
        class="mb-3 rounded border py-8 text-center text-sm text-muted-foreground"
      >
        暂无容灾链路，点击「新增容灾链路」开始配置
      </div>

      <div class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
        <div v-for="l in links" :key="l.id" class="rounded border p-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <strong>{{ l.name }}</strong>
            <div class="flex items-center gap-1">
              <Tag :color="linkStatusMeta(l.status)[0]">{{ linkStatusMeta(l.status)[1] }}</Tag>
              <Tag v-if="autoState(l)" :color="autoState(l)?.color" :title="autoState(l)?.title">
                {{ autoState(l)?.label }}
              </Tag>
            </div>
          </div>
          <div class="mt-2 flex items-center gap-2 text-sm">
            <span>{{ l.primary_site || '主站点' }}</span>
            <span>→</span>
            <span>{{ l.dr_site || '备站点' }}</span>
          </div>
          <div v-if="sourceName(l)" class="mt-1 text-xs text-muted-foreground">
            数据源：{{ sourceName(l) }}（{{ linkSourceKindLabel(l.source_kind) }}）
            <Tag :color="srcStatusMeta(sourceStatus(l))[0]">{{ srcStatusMeta(sourceStatus(l))[1] }}</Tag>
          </div>
          <div v-if="sourceDrift(l)" class="mt-1 text-xs text-amber-600">
            源已变更
            <a @click="rebindLinkSource(l)">↻ 重新回填</a>
          </div>
          <div class="mt-1 text-xs text-muted-foreground">
            一致性:
            <Tag :color="consistencyMeta(l.consistency_result)[0]">
              {{ consistencyMeta(l.consistency_result)[1] }}
            </Tag>
            · 最近校验: {{ l.last_consistency_check || '-' }}
          </div>
          <table class="mt-2 w-full text-xs">
            <thead>
              <tr class="text-muted-foreground">
                <th class="text-left">专线</th>
                <th class="text-left">端点</th>
                <th class="text-left">优先级</th>
                <th class="text-left">状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, ri) in Array.isArray(l.route_policy) ? l.route_policy : []" :key="ri">
                <td>{{ r.provider || '-' }}</td>
                <td><code>{{ r.endpoint || '-' }}</code></td>
                <td>{{ r.priority ?? '-' }}</td>
                <td>
                  <Tag :color="r.enabled ? 'success' : 'default'">{{ r.enabled ? '启用' : '停用' }}</Tag>
                </td>
              </tr>
              <tr v-if="!(Array.isArray(l.route_policy) ? l.route_policy : []).length">
                <td class="py-1 text-center text-muted-foreground" colspan="4">未配置专线</td>
              </tr>
            </tbody>
          </table>
          <div class="mt-2 flex flex-wrap gap-2">
            <Button size="small" @click="openDrTopo(l.id)">拓扑</Button>
            <Button size="small" @click="openFailoverWizard(l.id)">切换</Button>
            <Button size="small" @click="openDrAuto(l.id)">策略</Button>
            <Button size="small" @click="openFailCfg(l.id)">配置</Button>
            <Button size="small" @click="openDrCandidates(l.id)">候选池</Button>
            <Button size="small" @click="runFailback(l)">回切</Button>
            <Button size="small" @click="selectRoute(l)">选路</Button>
            <Button size="small" @click="fillGap(l)">填补</Button>
            <Button size="small" @click="checkConsistency(l)">校验</Button>
            <Button size="small" @click="editLink(l.id)">编辑</Button>
            <Button danger size="small" @click="deleteLink(l.id)">删除</Button>
          </div>
        </div>
      </div>

      <!-- DNS 新增 -->
      <Modal
        v-model:open="dnsAddOpen"
        :confirm-loading="dnsSaving"
        title="新增 / 更新 A 记录"
        ok-text="保存"
        @ok="dnsSave"
      >
        <div class="mb-2">
          <div class="mb-1 text-sm text-muted-foreground">域名（如 dr-mysql.test）</div>
          <Input v-model:value="dnsForm.domain" />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">指向 IP（容灾切换时由平台自动改写此记录）</div>
          <Input v-model:value="dnsForm.ip" />
        </div>
      </Modal>

      <!-- 新建/编辑链路 -->
      <Modal
        v-model:open="linkModalOpen"
        :confirm-loading="linkSaving"
        :footer="null"
        :width="900"
        :title="linkModalTitle"
      >
        <div class="mb-3 flex flex-wrap items-center gap-2 text-xs">
          <Tag :color="linkStep === 1 ? 'processing' : 'success'">1 选择数据源</Tag>
          <span>→</span>
          <Tag :color="linkStep === 2 ? 'processing' : 'default'">2 确认链路参数</Tag>
        </div>
        <Alert v-if="linkError" class="mb-2" :message="linkError" type="error" />

        <template v-if="linkStep === 1">
          <p class="mb-2 text-sm text-muted-foreground">
            选择一个已有的<strong>数据同步任务</strong>或<strong>实时保护任务</strong>作为链路数据源，
            主站点 / 备站点 / 路由策略将自动回填（回填后仍可在第二步手工调整）。
          </p>
          <Alert v-if="!linkSources.length && !linkSourcesLoading" class="mb-2" type="warning" show-icon>
            <template #message>
              暂无可用数据源，无法创建容灾链路。
              <Button size="small" @click="go('/sync')">去创建数据同步任务 →</Button>
              <Button size="small" class="ml-2" @click="go('/realtime')">去开启实时保护 →</Button>
            </template>
          </Alert>
          <div v-if="linkSourcesLoading" class="py-3 text-sm text-muted-foreground">正在加载可用数据源…</div>
          <template v-for="g in groupedSources" :key="g.kind">
            <div class="mt-2 mb-1 text-xs text-muted-foreground">
              {{ g.icon }} {{ g.label }}（{{ g.items.length }}）
            </div>
            <div
              v-for="s in g.items"
              :key="`${s.kind}:${s.id}`"
              class="mb-1 cursor-pointer rounded border p-2 text-sm"
              :class="selectedSource && selectedSource.kind === s.kind && Number(selectedSource.id) === Number(s.id) ? 'border-primary bg-blue-50' : ''"
              @click="pickSource(s.kind, s.id)"
            >
              <div class="flex flex-wrap items-center gap-2">
                <span>{{ s.name }}</span>
                <Tag :color="srcStatusMeta(s.status)[0]">{{ srcStatusMeta(s.status)[1] }}</Tag>
                <span class="ml-auto text-xs text-muted-foreground">
                  {{ s.db_type || '-' }}{{ s.rt_mode ? ` · ${s.rt_mode}` : '' }}
                  {{ s.rpo_sec == null ? '' : ` · RPO ${s.rpo_sec}` }}
                </span>
              </div>
              <div class="mt-1 text-xs text-muted-foreground">
                <template v-if="s.primary_site || s.dr_site">
                  <code>{{ s.primary_site || '—' }}</code> → <code>{{ s.dr_site || '（需手工填写）' }}</code>
                </template>
                <template v-else>该源未提供备站点地址，需在第二步手工填写</template>
              </div>
            </div>
          </template>
          <label class="mt-2 flex items-center gap-2 text-xs text-muted-foreground">
            <input v-model="linkForm.manual_mode" type="checkbox" />
            手工模式（不关联数据源，全部字段手工填写；仅用于兼容存量链路）
          </label>
        </template>

        <template v-else>
          <div class="mb-2 rounded border p-2 text-xs">
            <template v-if="!selectedSource || linkForm.source_kind === 'manual'">
              手工模式：本链路不关联任何数据源，所有字段需手工填写。
            </template>
            <template v-else>
              数据源：<strong>{{ selectedSource.name }}</strong>
              （{{ linkSourceKindLabel(selectedSource.kind) }} {{ selectedSource.id }}）
              <Tag :color="srcStatusMeta(selectedSource.status)[0]">{{ srcStatusMeta(selectedSource.status)[1] }}</Tag>
              <Button size="small" @click="pickSource(selectedSource.kind, selectedSource.id)">
                ↻ 重新回填站点与路由
              </Button>
            </template>
          </div>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-12">
            <div class="md:col-span-6">
              <div class="mb-1 text-sm text-muted-foreground">链路名称 *</div>
              <Input v-model:value="linkForm.name" placeholder="如 北京-上海核心交易库容灾" />
            </div>
            <div class="md:col-span-3">
              <div class="mb-1 text-sm text-muted-foreground">状态</div>
              <Select
                v-model:value="linkForm.status"
                :options="[
                  { label: 'standby 待命', value: 'standby' },
                  { label: 'active 主用', value: 'active' },
                  { label: 'filling 补传中', value: 'filling' },
                  { label: 'broken 中断', value: 'broken' },
                ]"
                class="w-full"
              />
            </div>
            <div class="md:col-span-3">
              <div class="mb-1 text-sm text-muted-foreground">启用</div>
              <Select
                v-model:value="linkForm.enabled"
                :options="[
                  { label: '启用', value: '1' },
                  { label: '停用', value: '0' },
                ]"
                class="w-full"
              />
            </div>
            <div class="md:col-span-6">
              <div class="mb-1 text-sm text-muted-foreground">主站点</div>
              <Input v-model:value="linkForm.primary_site" placeholder="如 北京 IDC-A" />
            </div>
            <div class="md:col-span-6">
              <div class="mb-1 text-sm text-muted-foreground">备站点</div>
              <Input v-model:value="linkForm.dr_site" placeholder="如 上海 IDC-B" />
            </div>
            <div class="md:col-span-6">
              <div class="mb-1 text-sm text-muted-foreground">主站点地域（容灾地图定位）</div>
              <Input
                v-model:value="linkForm.primary_region"
                list="regionCityList"
                placeholder="成都,30.57,104.06"
              />
              <div class="mt-1 text-xs text-muted-foreground">
                格式：城市,纬度,经度（可从下拉选常用城市）；配置后显示在容灾总览地图上。
              </div>
            </div>
            <div class="md:col-span-6">
              <div class="mb-1 text-sm text-muted-foreground">备站点地域（容灾地图定位）</div>
              <Input
                v-model:value="linkForm.dr_region"
                list="regionCityList"
                placeholder="贵阳,26.65,106.63"
              />
              <div class="mt-1 text-xs text-muted-foreground">格式：城市,纬度,经度（可从下拉选常用城市）。</div>
            </div>
            <datalist id="regionCityList">
              <option value="北京,39.90,116.40"></option>
              <option value="上海,31.23,121.47"></option>
              <option value="广州,23.13,113.26"></option>
              <option value="深圳,22.54,114.06"></option>
              <option value="成都,30.57,104.06"></option>
              <option value="重庆,29.56,106.55"></option>
              <option value="武汉,30.59,114.31"></option>
              <option value="西安,34.34,108.94"></option>
              <option value="贵阳,26.65,106.63"></option>
              <option value="昆明,25.04,102.71"></option>
              <option value="杭州,30.27,120.16"></option>
              <option value="南京,32.06,118.80"></option>
              <option value="郑州,34.75,113.63"></option>
              <option value="长沙,28.23,112.94"></option>
              <option value="沈阳,41.81,123.43"></option>
              <option value="哈尔滨,45.80,126.53"></option>
              <option value="乌鲁木齐,43.83,87.62"></option>
              <option value="拉萨,29.65,91.14"></option>
              <option value="兰州,36.06,103.83"></option>
              <option value="呼和浩特,40.84,111.75"></option>
              <option value="福州,26.07,119.30"></option>
              <option value="南宁,22.82,108.32"></option>
              <option value="海口,20.04,110.20"></option>
              <option value="济南,36.65,117.12"></option>
              <option value="合肥,31.82,117.23"></option>
              <option value="天津,39.13,117.20"></option>
              <option value="西宁,36.62,101.78"></option>
              <option value="银川,38.49,106.23"></option>
              <option value="太原,37.87,112.55"></option>
              <option value="石家庄,38.04,114.51"></option>
            </datalist>
            <div class="md:col-span-12">
              <div class="mb-1 text-sm text-muted-foreground">多专线路由策略（JSON）</div>
              <Textarea
                v-model:value="linkForm.route_policy"
                :rows="6"
                placeholder='[{"provider":"联通专线","endpoint":"10.20.0.1:3306","priority":1,"enabled":true}]'
              />
              <div class="mt-1 text-xs text-muted-foreground">
                留空则使用默认双运营商专线（联通/电信）。字段：provider / endpoint / priority / enabled。
              </div>
            </div>
            <div class="md:col-span-12">
              <div class="mb-1 text-sm text-muted-foreground">备注</div>
              <Input v-model:value="linkForm.note" placeholder="可选" />
            </div>
          </div>
        </template>

        <div class="mt-3 flex justify-end gap-2">
          <Button @click="linkModalOpen = false">取消</Button>
          <Button v-if="linkStep === 2" @click="gotoStep(1)">上一步</Button>
          <Button v-if="linkStep === 1" type="primary" @click="gotoStep(2)">下一步</Button>
          <Button v-if="linkStep === 2" :loading="linkSaving" type="primary" @click="saveLink">
            保存
          </Button>
        </div>
      </Modal>

      <!-- 切换引擎配置 -->
      <Modal
        v-model:open="fcfgOpen"
        :confirm-loading="fcfgSaving"
        :width="840"
        ok-text="保存配置"
        title="切换引擎配置（主备连接 / DNS）"
        @ok="saveFailCfg"
      >
        <div class="grid grid-cols-2 gap-4">
          <div>
            <div class="mb-1 text-sm font-semibold">主库（当前主）</div>
            <Input v-model:value="fcfgForm.p_host" class="mb-2" placeholder="主机 IP" />
            <div class="mb-2 grid grid-cols-3 gap-2">
              <InputNumber v-model:value="fcfgForm.p_port" class="w-full" placeholder="端口" />
              <Input
                v-model:value="fcfgForm.p_user"
                class="col-span-2"
                placeholder="用户（如 root）"
              />
            </div>
            <InputPassword
              v-model:value="fcfgForm.p_password"
              :placeholder="fcfgForm.p_has_password ? '已保存（留空保留）' : '密码'"
            />
          </div>
          <div>
            <div class="mb-1 text-sm font-semibold">备库（待提升）</div>
            <Input v-model:value="fcfgForm.s_host" class="mb-2" placeholder="主机 IP" />
            <div class="mb-2 grid grid-cols-3 gap-2">
              <InputNumber v-model:value="fcfgForm.s_port" class="w-full" placeholder="端口" />
              <Input
                v-model:value="fcfgForm.s_user"
                class="col-span-2"
                placeholder="用户（如 root）"
              />
            </div>
            <InputPassword
              v-model:value="fcfgForm.s_password"
              :placeholder="fcfgForm.s_has_password ? '已保存（留空保留）' : '密码'"
            />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">复制账号（回切 rejoin 用）</div>
            <Input v-model:value="fcfgForm.repl_user" placeholder="如 repl" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">业务域名（DNS 牵引）</div>
            <Input v-model:value="fcfgForm.dns_domain" placeholder="如 dr-mysql.test" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">DNS 提供方</div>
            <Select
              v-model:value="fcfgForm.dns_provider"
              :options="[
                { label: 'dnsmasq', value: 'dnsmasq' },
                { label: '未配置', value: '' },
              ]"
              class="w-full"
            />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">RTO 目标（秒）</div>
            <InputNumber
              v-model:value="fcfgForm.slo"
              :min="1"
              class="w-full"
              placeholder="如 300（留空用默认 300）"
            />
          </div>
        </div>
        <div class="mt-2 text-xs text-muted-foreground">
          密码加密存储、回显只显示是否已设置。自动探测/切换/向导预检均使用此配置。
        </div>
      </Modal>

      <!-- 自动切换策略 -->
      <Modal
        v-model:open="autoOpen"
        :confirm-loading="autoSaving"
        ok-text="保存策略"
        title="自动切换策略"
        @ok="saveDrAuto"
      >
        <Alert
          v-if="autoNoCfg"
          class="mb-2"
          message="该链路尚未配置 failover_config（主备连接），自动策略不生效。请先完成容灾切换配置。"
          type="warning"
        />
        <Checkbox v-model:checked="autoForm.enabled" class="mb-3">启用主库自动探测</Checkbox>
        <div class="grid grid-cols-3 gap-3">
          <div>
            <div class="mb-1 text-sm text-muted-foreground">探测间隔（秒）</div>
            <InputNumber v-model:value="autoForm.check_interval_sec" :min="10" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">连续失败阈值</div>
            <InputNumber v-model:value="autoForm.consecutive_failures" :min="1" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">达到阈值后</div>
            <Select
              v-model:value="autoForm.mode"
              :options="[
                { label: '告警待人工确认（推荐）', value: 'alert' },
                { label: '自动执行容灾切换', value: 'auto' },
              ]"
              class="w-full"
            />
          </div>
        </div>
        <div class="mt-2 text-xs text-muted-foreground">
          探测内容：主库连通性；恢复（成功探测）后自动重置计数。自动切换复用完整切换引擎
          （fencing→提升→DNS→验证），不跳步。切换与回切仍可随时手动执行。
        </div>
      </Modal>

      <!-- 切换向导 -->
      <Modal v-model:open="wizOpen" :footer="null" :width="860" title="容灾切换向导">
        <div class="mb-3 flex gap-2 text-xs">
          <Tag :color="wizStep === 1 ? 'processing' : wizStep > 1 ? 'success' : 'default'">1 预检</Tag>
          <Tag :color="wizStep === 2 ? 'processing' : wizStep > 2 ? 'success' : 'default'">2 确认</Tag>
          <Tag :color="wizStep === 3 ? 'processing' : 'default'">3 执行报告</Tag>
        </div>
        <Alert v-if="wizError" :message="wizError" type="error" />
        <template v-if="wizStep === 1 && !wizError">
          <div class="text-sm text-muted-foreground">正在探测主库/备库/DNS…</div>
        </template>
        <template v-if="wizStep === 2 && wizSnapshot">
          <Alert
            v-if="wizForce"
            class="mb-2"
            message="主库当前仍可达！对生产主库执行切换属于高危操作（可能造成双主/数据分歧），确认后将以强制模式执行。"
            type="error"
          />
          <table class="mb-2 w-full text-sm">
            <thead>
              <tr class="text-muted-foreground">
                <th class="text-left">检测项</th>
                <th class="text-left">状态</th>
                <th class="text-left">详情</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>主库连通 {{ wizSnapshot.primary?.host || '-' }}:{{ wizSnapshot.primary?.port || '-' }}</td>
                <td>
                  <Tag v-if="wizSnapshot.primary?.reachable !== null" :color="wizSnapshot.primary?.reachable ? 'success' : 'error'">
                    {{ wizSnapshot.primary?.reachable ? '正常' : '异常' }}
                  </Tag>
                  <Tag v-else>未知</Tag>
                </td>
                <td class="text-xs">{{ wizSnapshot.primary?.error || '' }}</td>
              </tr>
              <tr v-if="wizSnapshot.standby?.host">
                <td>备库复制 IO/SQL</td>
                <td>
                  <Tag :color="wizSnapshot.standby?.io === 'Yes' && wizSnapshot.standby?.sql === 'Yes' ? 'success' : 'error'">
                    {{ wizSnapshot.standby?.io === 'Yes' && wizSnapshot.standby?.sql === 'Yes' ? '正常' : '异常' }}
                  </Tag>
                </td>
                <td class="text-xs">
                  IO={{ wizSnapshot.standby?.io }} SQL={{ wizSnapshot.standby?.sql }} 延迟={{
                    wizSnapshot.standby?.behind == null ? '-' : `${wizSnapshot.standby.behind}s`
                  }}
                  {{ wizSnapshot.standby?.error ? ` · ${wizSnapshot.standby.error}` : '' }}
                </td>
              </tr>
              <tr v-else>
                <td>备库</td>
                <td><Tag>未知</Tag></td>
                <td class="text-xs">未配置 standby_conn，跳过</td>
              </tr>
              <tr v-if="wizSnapshot.dns?.domain">
                <td>DNS 解析一致性</td>
                <td>
                  <Tag :color="wizSnapshot.dns?.in_sync ? 'success' : 'error'">
                    {{ wizSnapshot.dns?.in_sync ? '正常' : '异常' }}
                  </Tag>
                </td>
                <td class="text-xs">
                  {{ wizSnapshot.dns?.domain }} → {{ wizSnapshot.dns?.resolved_ip || '(无解析)' }}，主库 IP={{ wizSnapshot.dns?.expected_ip || '-' }}
                </td>
              </tr>
            </tbody>
          </table>
          <div class="text-xs text-muted-foreground">探测时间: {{ wizSnapshot.checked_at || '-' }}</div>
          <div class="mt-2 text-sm">
            即将对链路执行容灾切换：<b>主库冻结(fencing) → 备库提升为主 → DNS 流量切换 → 新主验证</b>。请确认以上预检结果。
          </div>
        </template>
        <template v-if="wizStep === 3">
          <Alert
            v-if="wizResult?.ok"
            :message="`切换${wizResult.result?.success ? '成功' : '失败'} · RTO ${wizResult.result?.rto_sec ?? '-'}s · 切换到 ${wizResult.result?.to || '-'}`"
            :type="wizResult.result?.success ? 'success' : 'error'"
            class="mb-2"
          />
          <Alert v-else :message="`切换失败: ${wizResult?.error || '未知错误'}`" type="error" class="mb-2" />
          <ol v-if="(wizResult?.result?.steps || []).length" class="ml-4 list-decimal text-sm">
            <li v-for="(s, si) in wizResult.result.steps" :key="si">
              <b>{{ s.name }}</b>
              <span v-if="s.ms != null" class="text-muted-foreground"> ({{ s.ms }}ms)</span>
              <Tag v-if="!(String(s.result || '').startsWith('ok') || s.ok === true)" color="error" class="ml-1">异常</Tag>
              <div v-if="s.detail" class="text-xs text-muted-foreground">
                {{ String(s.detail).slice(0, 200) }}
              </div>
            </li>
          </ol>
          <div v-else-if="wizResult?.result?.error" class="text-sm text-muted-foreground">
            {{ wizResult.result.error }}
          </div>
        </template>
        <div class="mt-3 flex justify-end gap-2">
          <Button @click="wizOpen = false">关闭</Button>
          <Button v-if="wizStep === 2" @click="wizPrecheck">重新预检</Button>
          <Button v-if="wizStep === 2" :loading="wizRunning" danger type="primary" @click="wizExecute">
            确认切换
          </Button>
        </div>
      </Modal>

      <!-- 拓扑与详情 -->
      <Modal
        v-model:open="topoOpen"
        :footer="null"
        :width="1040"
        title="链路拓扑与详情"
        @cancel="topoOpen = false"
      >
        <template #title>
          链路拓扑与详情 <span class="text-xs text-muted-foreground">{{ topoName }}</span>
          <Checkbox v-model:checked="topoLive" class="ml-3">实时探测（10s）</Checkbox>
        </template>
        <div v-html="topoHtml"></div>
        <div class="mt-2 flex items-center justify-between">
          <span class="text-xs text-muted-foreground">{{ topoCheckedAt }}</span>
          <Button @click="topoOpen = false">关闭</Button>
        </div>
      </Modal>

      <!-- 候选备机池 -->
      <Modal
        v-model:open="candOpen"
        :footer="null"
        :width="1040"
        title="站点与候选备机池 · 多级接管"
      >
        <Alert
          class="mb-3"
          message="候选池按优先级（数字小者优先）尝试接管：第一台不具备条件时由下一台接管（英方池化思路）。探测只判健康不执行切换；站点为配置实体，不代表生产可切换承诺。"
          type="info"
        />
        <div class="mb-3 rounded border p-3">
          <div class="mb-2 text-sm font-semibold">RTO / RPO 目标</div>
          <div class="flex flex-wrap items-end gap-3">
            <div>
              <div class="mb-1 text-xs text-muted-foreground">RTO 目标（秒）</div>
              <InputNumber v-model:value="candTargets.rto_target_sec" :min="1" />
            </div>
            <div>
              <div class="mb-1 text-xs text-muted-foreground">RPO 目标（分钟）</div>
              <InputNumber v-model:value="candTargets.rpo_target_min" :min="0" />
            </div>
            <Button type="primary" @click="saveTargets">保存目标</Button>
            <span class="text-xs text-muted-foreground">
              来源：{{ candTargets.source === 'link_column' ? '链路目标字段' : '配置默认值' }}
            </span>
          </div>
        </div>
        <div class="mb-3 rounded border p-3">
          <div class="mb-2 flex items-center justify-between">
            <span class="text-sm font-semibold">候选备机（{{ cands.length }}）</span>
            <Button @click="showDrCandAdd">新增候选</Button>
          </div>
          <Table
            v-if="cands.length"
            :columns="[
              { title: '优先级', key: 'priority', width: 70 },
              { title: '名称', key: 'name', width: 130 },
              { title: '主机', key: 'host', width: 160 },
              { title: '站点', key: 'site', width: 120 },
              { title: '账号', key: 'username', width: 120 },
              { title: '操作', key: 'actions', width: 150 },
            ]"
            :data-source="cands"
            :loading="candLoading"
            :pagination="false"
            row-key="id"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'priority'">{{ record.priority }}</template>
              <template v-else-if="column.key === 'name'">{{ record.name || '-' }}</template>
              <template v-else-if="column.key === 'host'">
                {{ record.host }}:{{ record.port }}
              </template>
              <template v-else-if="column.key === 'site'">{{ siteNameOf(record.site_id) }}</template>
              <template v-else-if="column.key === 'username'">
                {{ record.username || '-' }}
                <span v-if="record.has_password" title="已配置密码"> · 已配置密码</span>
                <div v-if="candProbe[record.id]" class="text-xs" :class="candProbe[record.id]?.ok ? 'text-green-600' : 'text-red-600'">
                  {{ candProbe[record.id]?.text }}
                </div>
              </template>
              <template v-else-if="column.key === 'actions'">
                <Space :size="4">
                  <Button size="small" @click="probeCand(record.id)">探测</Button>
                  <Button danger size="small" @click="delCand(record.id)">删除</Button>
                </Space>
              </template>
            </template>
          </Table>
          <div v-else class="py-4 text-center text-xs text-muted-foreground">
            暂无候选——新增后可在预检中看到多级接管备选
          </div>
        </div>
        <div class="rounded border p-3">
          <div class="mb-2 text-sm font-semibold">站点台账（{{ candSites.length }}）</div>
          <Table
            v-if="candSites.length"
            :columns="[
              { title: '名称', dataIndex: 'name', key: 'name' },
              { title: '角色', dataIndex: 'site_role', key: 'site_role', width: 80 },
              { title: '类型', dataIndex: 'site_type', key: 'site_type', width: 100 },
              { title: '城市', dataIndex: 'city', key: 'city', width: 100 },
              { title: '主机', dataIndex: 'host', key: 'host', width: 140 },
            ]"
            :data-source="candSites"
            :pagination="false"
            row-key="id"
            size="small"
          />
          <div v-else class="py-4 text-center text-xs text-muted-foreground">
            暂无站点。可在下方新增主/备站点。
          </div>
          <div class="mt-2 flex flex-wrap items-end gap-2">
            <Input v-model:value="siteForm.name" placeholder="站点名称" style="width: 140px" />
            <Select
              v-model:value="siteForm.site_role"
              :options="[
                { label: '主', value: 'primary' },
                { label: '备', value: 'standby' },
                { label: '三级', value: 'tertiary' },
              ]"
              style="width: 90px"
            />
            <Input v-model:value="siteForm.city" placeholder="城市" style="width: 100px" />
            <Input v-model:value="siteForm.host" placeholder="主机 IP" style="width: 150px" />
            <Button @click="addSite">新增站点</Button>
          </div>
        </div>
      </Modal>

      <!-- 新增候选 -->
      <Modal
        v-model:open="addCandOpen"
        title="新增候选备机"
        ok-text="保存"
        @ok="saveCand"
      >
        <div class="grid grid-cols-2 gap-3">
          <div>
            <div class="mb-1 text-sm text-muted-foreground">名称</div>
            <Input v-model:value="candForm.name" placeholder="如 上海备机" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">站点</div>
            <Select
              v-model:value="candForm.site_id"
              :options="[
                { label: '不关联', value: undefined },
                ...candSites.map((s) => ({ label: s.name, value: s.id })),
              ]"
              class="w-full"
            />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">主机 IP</div>
            <Input v-model:value="candForm.host" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">端口</div>
            <InputNumber v-model:value="candForm.port" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">用户</div>
            <Input v-model:value="candForm.username" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">密码</div>
            <InputPassword v-model:value="candForm.password" />
          </div>
          <div>
            <div class="mb-1 text-sm text-muted-foreground">优先级（小者优先）</div>
            <InputNumber v-model:value="candForm.priority" class="w-full" />
          </div>
        </div>
      </Modal>
    </template>

    <RemotePullPanel v-else />
  </PageContainer>
</template>
