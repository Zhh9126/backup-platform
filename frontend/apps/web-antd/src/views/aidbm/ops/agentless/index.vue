<script lang="ts" setup>
/**
 * Agent 管理（旧 /agentless，无 Agent / 有 Agent 双模式）。
 * 覆盖：任务通道/侵入等级、只读取证、执行器列表/探活/删除/远程安装（预检/暂存/安装）、
 * 安装命令、发布包、平台回连地址、统一插件能力、Agent 版本与自动升级、
 * 备份插件能力自报与传输协商、通道清单与红线。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  message,
  Modal,
  Select,
  Table,
  Tabs,
  TabPane,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  copyText,
  downloadByUrl,
  formatDateTime,
} from '#/utils/aidbm';

import { failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmOpsAgentless' });

const PKG_ACK_KEY = 'aidbm_agent_pkg_ack_v1';
const LEVEL_COLOR: Record<string, string> = {
  A0: 'success', A1: 'success', A2: 'gold', A3: 'blue', X: 'error',
};

const activeTab = ref('overview');
const loading = ref(false);
const tasks = ref<any[]>([]);
const summary = reactive<Record<string, any>>({});
const caps = ref<Record<string, any>>({});

const hosts = ref<any[]>([]);
const auditHost = ref<string | undefined>(undefined);
const auditLoading = ref(false);
const auditReport = ref<Record<string, any> | null>(null);

const agents = ref<any[]>([]);
const agentPlugins = ref<any[]>([]);
const remote = reactive<Record<string, any>>({ host_id: undefined, port: 8466 });
const remoteBusy = ref(false);
const remoteResult = ref<Record<string, any> | null>(null);
const remoteError = ref('');
const remotePhase = ref('');

const platformUrl = ref('');
const platformDetected = ref('');
const packages = ref<any[]>([]);
const pkgReason = ref('');
const pkgAck = ref(false);
const pkgLoading = ref(false);

const cmdOpen = ref(false);
const cmdAgent = ref<string | undefined>(undefined);
const cmdOs = ref('linux');
const cmdScript = ref('');
const cmdTip = ref('');
const cmdLoading = ref(false);

const capAgent = ref<string | undefined>(undefined);
const capLoading = ref(false);
const capResult = ref<Record<string, any> | null>(null);

const upCfg = reactive<Record<string, any>>({ mode: 'off', window: '', batch: 3 });
const upMeta = reactive<Record<string, any>>({ latest: '', inWindow: false });
const upPlan = ref<Record<string, any>>({});
const upHistory = ref<any[]>([]);
const upLoading = ref(false);
const upBusy = ref(false);
const upWithPlugins = ref(true);

const precheckLoading = ref<number | null>(null);
const precheckOpen = ref(false);
const precheckTaskName = ref('');
const precheckResult = ref<Record<string, any> | null>(null);

const agentColumns = [
  { title: '主机', dataIndex: 'hostname', key: 'hostname' },
  { title: '端口', dataIndex: 'port', key: 'port', width: 80 },
  { title: '通道模式', key: 'transport', width: 100 },
  { title: '状态', key: 'status', width: 200 },
  { title: '版本/加密', key: 'version', width: 160 },
  { title: '能力', key: 'caps', width: 180 },
  { title: '最后检查', key: 'last_check', width: 160 },
  { title: '操作', key: 'actions', width: 140 },
];
const taskColumns = [
  { title: '任务', key: 'task', width: 180 },
  { title: '类型 / 模式', key: 'type', width: 150 },
  { title: '目标', dataIndex: 'target', key: 'target' },
  { title: '本次通道', key: 'channels', width: 220 },
  { title: '最高等级', key: 'level', width: 100 },
  { title: '目标端前置配置', key: 'requires' },
  { title: '操作', key: 'actions', width: 90 },
];
const upPlanColumns = [
  { title: 'Agent', dataIndex: 'name', key: 'name' },
  { title: '主机', key: 'host', width: 170 },
  { title: '当前版本', key: 'current', width: 110 },
  { title: '最新版本', key: 'latest', width: 100 },
  { title: '状态', key: 'status', width: 150 },
  { title: '操作', key: 'actions', width: 100 },
];
const upHistoryColumns = [
  { title: '时间', dataIndex: 'created_at', key: 'created_at', width: 160 },
  { title: 'Agent', key: 'agent', width: 140 },
  { title: '版本变化', key: 'version', width: 150 },
  { title: '结果', key: 'result', width: 80 },
  { title: '操作人', dataIndex: 'operator', key: 'operator', width: 90 },
  { title: '说明', key: 'message' },
];

function showTotal(total: number): string {
  return `共 ${total} 条`;
}

function levelColor(level: any): string {
  return LEVEL_COLOR[String(level)] || 'default';
}

function capText(m: any): string {
  if (!m || !m.total) return '未采集';
  return `${m.ok ?? 0}/${m.total} 能力`;
}

function capColor(m: any): string {
  if (!m || !m.total) return 'default';
  if (m.ok >= m.total) return 'success';
  return m.ok > 0 ? 'warning' : 'error';
}

function agentStatus(a: any): { color: string; label: string; detail: string } {
  const raw = String(a.last_status || '');
  if (raw.startsWith('online')) return { color: 'success', label: '在线', detail: '' };
  if (/refused|Errno 111|连接失败|timed out/i.test(raw)) {
    return { color: 'default', label: '服务未启动', detail: raw.slice(0, 80) };
  }
  if (raw) return { color: 'default', label: '离线/未知', detail: raw.slice(0, 80) };
  return { color: 'default', label: '未检查', detail: '' };
}

function agentLabel(a: any): string {
  return `${a.name || a.hostname || `Agent ${a.id}`}（${a.hostname}:${a.port}）`;
}

const hostOptions = computed(() =>
  hosts.value.map((h) => ({
    label: String(h.host_key || h.name || `主机 ${h.id}`),
    value: Number(h.id),
  })),
);
const agentOptions = computed(() =>
  agents.value.map((a) => ({ label: agentLabel(a), value: String(a.id) })),
);

function downloadPkg(p: any): void {
  downloadByUrl(
    api.agentPackageDownloadUrl(String(p.arch || '')),
    `aidbm-agent-${p.version || 'latest'}-${p.arch || 'unknown'}`,
  );
}

async function refreshAll(): Promise<void> {
  await loadHosts();
  await loadOverview();
  await loadAgents();
  await loadPlatformInfo();
  await loadAgentPlugins();
}

// ---------------------------------------------------------------------------
// 概览 / 任务
// ---------------------------------------------------------------------------
async function loadOverview(): Promise<void> {
  loading.value = true;
  try {
    const [t, c] = await Promise.all([api.getAgentlessTasks(), api.getCapabilities()]);
    if (failBody(t, '加载任务通道失败')) return;
    tasks.value = Array.isArray(t?.items) ? t.items : [];
    const s = t?.summary || {};
    summary.total = s.total ?? tasks.value.length;
    summary.worst_level = s.worst_level || '-';
    summary.worst_level_desc = s.worst_level_desc || '';
    summary.temp_binary_tasks = s.temp_binary_tasks ?? 0;
    caps.value = c || {};
  } catch (error) {
    toastError(error, '加载 Agent 管理数据失败');
  } finally {
    loading.value = false;
  }
}

async function loadHosts(): Promise<void> {
  try {
    hosts.value = asList(await api.getHosts());
  } catch (error) {
    console.warn('加载主机列表失败', error);
  }
}

async function runAudit(): Promise<void> {
  const id = auditHost.value;
  if (!id) {
    message.warning('请选择纳管主机');
    return;
  }
  auditLoading.value = true;
  auditReport.value = null;
  try {
    const rep = await api.auditTarget(id, 60);
    auditReport.value = rep || {};
  } catch (error) {
    toastError(error, '取证失败');
    auditReport.value = { verdict: 'FAIL', findings: [], error: true };
  } finally {
    auditLoading.value = false;
  }
}

// ---------------------------------------------------------------------------
// 执行器 / 远程安装 / 安装命令 / 发布包 / 插件能力
// ---------------------------------------------------------------------------
async function loadAgents(): Promise<void> {
  try {
    agents.value = asList(await api.getAgents());
  } catch (error) {
    toastError(error, '加载执行器列表失败');
  }
}

async function loadAgentPlugins(): Promise<void> {
  try {
    const r = await api.getAgentPlugins();
    agentPlugins.value = Array.isArray(r?.agents) ? r.agents : [];
  } catch (error) {
    toastError(error, '加载插件能力失败');
  }
}

function installPhase(phase: string): void {
  const hostId = remote.host_id;
  if (!hostId) {
    message.warning('请选择纳管主机');
    return;
  }
  const run = async (): Promise<void> => {
    remoteBusy.value = true;
    remotePhase.value = phase;
    remoteError.value = '';
    remoteResult.value = null;
    try {
      const r = await api.remoteInstallAgent({
        host_id: Number(hostId),
        phase,
        agent_port: Number(remote.port) || 8466,
      });
      remoteResult.value = r || {};
      if (r?.ok) {
        const text: Record<string, string> = {
          precheck: '预检通过，可暂存或安装。',
          stage: '暂存完成，可在维护窗口安装。',
          install: '安装成功，探活在线。',
        };
        message.success(text[phase] || '完成');
      } else {
        remoteError.value = r?.error || '安装失败';
      }
      await loadAgents();
    } catch (error) {
      remoteError.value = error instanceof Error ? error.message : String(error);
      toastError(error, '部署失败');
    } finally {
      remoteBusy.value = false;
    }
  };
  if (phase === 'install') {
    Modal.confirm({
      title: '安装并启动 Agent',
      content: '将向目标主机推送并启动执行器（需要该主机已纳管且 SSH 可用）。继续？',
      okText: '安装',
      cancelText: '取消',
      onOk: run,
    });
  } else {
    void run();
  }
}

function openInstallCmd(): void {
  if (agents.value.length === 0) {
    message.warning('尚未注册 Agent：请先新增/安装一条记录，再生成安装命令');
    return;
  }
  cmdAgent.value = String(agents.value[0]?.id ?? '');
  cmdOs.value = 'linux';
  cmdScript.value = '';
  cmdTip.value =
    'Linux 输出 systemd 部署脚本（需 root）；Windows 输出可直接粘贴到管理员 PowerShell 的脚本。';
  cmdOpen.value = true;
}

async function genInstallCmd(): Promise<void> {
  if (!cmdAgent.value) {
    message.warning('请选择 Agent 记录');
    return;
  }
  cmdLoading.value = true;
  try {
    const r = await api.getAgentInstallCmd(cmdAgent.value, cmdOs.value);
    if (failBody(r, '生成失败')) return;
    cmdScript.value = r?.script || '';
    if (r?.instructions) cmdTip.value = r.instructions;
  } catch (error) {
    toastError(error, '生成失败');
  } finally {
    cmdLoading.value = false;
  }
}

async function copyCmd(): Promise<void> {
  if (!cmdScript.value) return;
  const ok = await copyText(cmdScript.value);
  if (ok) message.success('已复制到剪贴板');
  else message.warning('复制失败，请手动选中后复制');
}

async function probeOne(a: any): Promise<void> {
  try {
    const r = await api.probeAgent(a.id);
    if (r?.ok) {
      message.success(`探活在线 · 版本 ${r?.caps?.version || '-'} · 签名 ${r?.caps?.algo || '-'}`);
    } else {
      message.error(`探活失败：${r?.error || r?.hint || '目标机 Agent 端口未监听'}`);
    }
    await loadAgents();
  } catch (error) {
    toastError(error, '探活失败');
  }
}

function deleteOne(a: any): void {
  Modal.confirm({
    title: '删除执行器注册记录',
    content: '删除该执行器注册记录？（主机上的服务不受影响，可重新安装）',
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.deleteAgent(a.id);
        if (failBody(r, '删除失败')) return;
        message.success('已删除');
        await loadAgents();
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

async function savePlatformUrl(): Promise<void> {
  try {
    const r = await api.saveAgentPlatformUrl(platformUrl.value.trim());
    if (failBody(r, '保存失败')) return;
    message.success('已保存。下次一键安装时生效（已装的 Agent 可重新安装以刷新回连地址）。');
  } catch (error) {
    toastError(error, '保存失败');
  }
}

function dismissPkg(): void {
  pkgAck.value = true;
  try {
    localStorage.setItem(PKG_ACK_KEY, pkgReason.value);
  } catch {
    // ignore
  }
}

async function loadPlatformInfo(): Promise<void> {
  try {
    const r = await api.getAgentUpgradeConfig();
    if (r && typeof r === 'object') {
      upCfg.mode = r.mode || 'off';
      upCfg.window = r.window || '';
      upCfg.batch = r.batch ?? 3;
      upMeta.inWindow = !!r.in_window;
      upMeta.latest = r.latest?.version || '';
    }
  } catch {
    // 配置读不到不影响计划展示
  }
  try {
    const pu = await api.getAgentPlatformUrl();
    platformUrl.value = pu?.platform_url || '';
    platformDetected.value = pu?.detected || '';
  } catch {
    // ignore
  }
  pkgLoading.value = true;
  try {
    const r = await api.getAgentPackages();
    packages.value = Array.isArray(r?.packages) ? r.packages : [];
    pkgReason.value = r?.reason || '';
    try {
      pkgAck.value = pkgReason.value !== '' && localStorage.getItem(PKG_ACK_KEY) === pkgReason.value;
    } catch {
      pkgAck.value = false;
    }
  } catch (error) {
    console.warn('加载发布包失败', error);
  } finally {
    pkgLoading.value = false;
  }
}

async function loadCaps(): Promise<void> {
  const id = capAgent.value;
  if (!id) {
    message.warning('请先选择已注册执行器');
    return;
  }
  capLoading.value = true;
  capResult.value = null;
  try {
    const r = await api.getAgentCapabilities(id);
    if (failBody(r, '读取能力自报失败')) return;
    capResult.value = r || {};
  } catch (error) {
    toastError(error, '读取能力自报失败');
  } finally {
    capLoading.value = false;
  }
}

const capNegotiation = computed<Record<string, any>>(() => capResult.value?.negotiation || {});

function flag(value: any, yes: string, no: string): string {
  return value ? yes : no;
}

// ---------------------------------------------------------------------------
// 升级
// ---------------------------------------------------------------------------
async function loadUpgrade(): Promise<void> {
  upLoading.value = true;
  try {
    const [cfg, plan, hist] = await Promise.all([
      api.getAgentUpgradeConfig().catch(() => null),
      api.getAgentUpgradePlan().catch(() => null),
      api.getAgentUpgradeHistory(20).catch(() => null),
    ]);
    if (cfg) {
      upCfg.mode = cfg.mode || 'off';
      upCfg.window = cfg.window || '';
      upCfg.batch = cfg.batch ?? 3;
      upMeta.inWindow = !!cfg.in_window;
      upMeta.latest = cfg.latest?.version || '';
    }
    if (plan) {
      upPlan.value = plan;
      if (plan.ok === false) message.warning(plan.error || '读取版本计划失败');
    }
    upHistory.value = Array.isArray(hist?.items) ? hist.items : [];
  } catch (error) {
    toastError(error, '加载升级信息失败');
  } finally {
    upLoading.value = false;
  }
}

async function saveUpgradeCfg(): Promise<void> {
  upBusy.value = true;
  try {
    const r = await api.saveAgentUpgradeConfig({
      mode: upCfg.mode,
      window: (upCfg.window || '').trim(),
      batch: Number(upCfg.batch) || 3,
    });
    if (failBody(r, '保存失败')) return;
    message.success('升级策略已保存');
    await loadUpgrade();
  } catch (error) {
    toastError(error, '保存失败');
  } finally {
    upBusy.value = false;
  }
}

function upgradeOne(item: any): void {
  Modal.confirm({
    title: '升级 Agent',
    content: `升级会重启该主机上的 Agent（备份执行期间请避开）。确认升级 ${item.name}？`,
    okText: '升级',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.upgradeAgents({
          agent_ids: [item.agent_id],
          with_plugins: upWithPlugins.value,
        });
        if (failBody(r, '升级失败')) return;
        const one = (r?.results || [])[0] || {};
        if (one.ok) message.success(one.to ? `已升级到 ${one.to}` : '升级完成');
        else message.error(`升级失败：${one.message || '未知错误'}`);
        await loadUpgrade();
      } catch (error) {
        toastError(error, '升级失败');
      }
    },
  });
}

function upgradeAll(): void {
  const pending = Number(upPlan.value?.pending || 0);
  if (pending <= 0) {
    message.info('没有待升级的 Agent');
    return;
  }
  Modal.confirm({
    title: '批量升级 Agent',
    content: `将升级所有待升级的 Agent（共 ${pending} 台，每台重启一次）。继续？`,
    okText: '升级',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.upgradeAgents({ all: true, with_plugins: upWithPlugins.value });
        if (failBody(r, '批量升级失败')) return;
        message.success(r?.message || `升级完成：成功 ${r?.success ?? 0} 台`);
        await loadUpgrade();
      } catch (error) {
        toastError(error, '批量升级失败');
      }
    },
  });
}

// ---------------------------------------------------------------------------
// 任务预检
// ---------------------------------------------------------------------------
async function precheck(task: any): Promise<void> {
  precheckLoading.value = Number(task.task_id);
  precheckTaskName.value = String(task.task_name || `任务 ${task.task_id}`);
  precheckResult.value = null;
  try {
    const r = await api.precheckTask(task.task_id);
    precheckResult.value = r || {};
    precheckOpen.value = true;
  } catch (error) {
    toastError(error, '预检失败');
  } finally {
    precheckLoading.value = null;
  }
}

function onAgentTab(key: unknown): void {
  const k = String(key);
  if (k === 'upgrade') void loadUpgrade();
  else if (k === 'caps') void loadAgentPlugins();
  else if (k === 'tasks') void loadOverview();
}

onMounted(async () => {
  await loadHosts();
  await loadOverview();
  await loadAgents();
  await loadPlatformInfo();
  await loadAgentPlugins();
});
</script>

<template>
  <PageContainer
    title="Agent 管理（无 Agent / 有 Agent 双模式）"
    subtitle="无 Agent（SSH 通道，目标端零安装零残留）与有 Agent（执行器插件本地执行）；按任务推导通道与侵入等级，并可对纳管主机做只读取证"
    :loading="loading"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button @click="refreshAll">刷新</Button>
      </div>
    </template>

    <Tabs v-model:activeKey="activeTab" @change="onAgentTab">
      <TabPane key="overview" tab="执行器与安装">
        <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-4">
          <Card size="small">
            <div class="text-xs text-gray-500">任务总数</div>
            <div class="mt-1 text-2xl font-semibold">{{ summary.total ?? '-' }}</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">最高侵入等级（全部任务）</div>
            <div class="mt-1">
              <Tag :color="levelColor(summary.worst_level)">{{ summary.worst_level || '-' }}</Tag>
            </div>
            <div class="text-xs text-gray-500">{{ summary.worst_level_desc }}</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">含临时二进制（A2）的任务</div>
            <div class="mt-1 text-2xl font-semibold">{{ summary.temp_binary_tasks ?? 0 }}</div>
            <div class="text-xs text-gray-500">执行期推送、用完即删</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">目标端零残留取证</div>
            <div class="mt-1 flex gap-2">
              <Select v-model:value="auditHost" :options="hostOptions" placeholder="选择纳管主机" class="flex-1" />
              <Button :loading="auditLoading" @click="runAudit">取证</Button>
            </div>
          </Card>
        </div>

        <Card v-if="auditReport" size="small" class="mb-3" title="取证结论">
          <template #extra>
            <Tag :color="auditReport.verdict === 'PASS' ? 'success' : auditReport.verdict === 'WARN' ? 'warning' : 'error'">
              {{ auditReport.verdict }}
            </Tag>
          </template>
          <div class="text-xs text-gray-500">
            {{ auditReport.host }} · {{ formatDateTime(auditReport.checked_at) }} · 已检查 {{ (auditReport.checked_sections || []).join(', ') }}
          </div>
          <div v-if="(auditReport.findings || []).length" class="mt-2 space-y-2 text-xs">
            <div v-for="(f, i) in auditReport.findings" :key="i" class="rounded border border-gray-200 p-2 dark:border-gray-700">
              [{{ f.severity }}] {{ f.category }}（等级 {{ f.invasion_level }}）
              <pre class="mt-1 whitespace-pre-wrap text-gray-500">{{ f.evidence }}</pre>
            </div>
          </div>
          <div v-else class="mt-2 text-xs text-gray-500">
            {{
              auditReport.error
                ? '取证执行失败（不可采信为 PASS）'
                : '未发现可归因于本平台的目标端残留：无进程、无计划任务、无自启服务、无遗留临时文件。'
            }}
          </div>
        </Card>

        <Card size="small" class="mb-3" title="执行器插件（有 Agent 模式）">
          <template #extra>
            <span class="text-xs text-gray-500">
              数据库备份依赖插件见「备份插件」菜单
            </span>
          </template>
          <div class="grid grid-cols-1 gap-3 xl:grid-cols-12">
            <div class="xl:col-span-7">
              <Table
                :columns="agentColumns"
                :data-source="agents"
                :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
                :scroll="agents.length ? { x: 1000 } : undefined"
                row-key="id"
                size="small"
              >
                <template #bodyCell="{ column, record }">
                  <template v-if="column.key === 'transport'">
                    <Tag>{{ String(record.transport || 'auto').toUpperCase() }}</Tag>
                  </template>
                  <template v-else-if="column.key === 'status'">
                    <Tag :color="agentStatus(record).color">{{ agentStatus(record).label }}</Tag>
                    <div v-if="agentStatus(record).detail" class="text-xs text-gray-500 break-all">
                      {{ agentStatus(record).detail }}
                    </div>
                  </template>
                  <template v-else-if="column.key === 'version'">
                    {{ record.agent_version || '-' }} / {{ record.enc_algo || '-' }}
                  </template>
                  <template v-else-if="column.key === 'caps'">
                    <Tag :color="capColor(record.cap_matrix)">{{ capText(record.cap_matrix) }}</Tag>
                  </template>
                  <template v-else-if="column.key === 'last_check'">
                    {{ formatDateTime(record.last_check_at) }}
                  </template>
                  <template v-else-if="column.key === 'actions'">
                    <div class="flex gap-1">
                      <Button size="small" @click="probeOne(record)">探活</Button>
                      <Button size="small" danger @click="deleteOne(record)">删除</Button>
                    </div>
                  </template>
                </template>
              </Table>
              <div class="mt-2 flex flex-wrap gap-2">
                <Button @click="loadAgents">刷新列表</Button>
                <Button @click="openInstallCmd">安装命令</Button>
              </div>
            </div>

            <div class="xl:col-span-5">
              <div class="rounded border border-gray-200 p-3 dark:border-gray-700">
                <div class="mb-2 font-semibold">一键安装插件到主机</div>
                <div class="mb-2 flex items-center gap-2">
                  <span class="text-xs text-gray-500">纳管主机</span>
                  <Select v-model:value="remote.host_id" :options="hostOptions" placeholder="选择纳管主机" class="flex-1" />
                </div>
                <div class="mb-2 flex flex-wrap items-center gap-2">
                  <span class="text-xs text-gray-500">Agent 端口</span>
                  <InputNumber v-model:value="remote.port" :min="1" :max="65535" class="w-28" />
                  <Button :loading="remoteBusy && remotePhase === 'precheck'" @click="installPhase('precheck')">预检</Button>
                  <Button :loading="remoteBusy && remotePhase === 'stage'" @click="installPhase('stage')">暂存</Button>
                  <Button type="primary" :loading="remoteBusy && remotePhase === 'install'" @click="installPhase('install')">
                    安装并启动
                  </Button>
                  <Button @click="openInstallCmd">安装命令</Button>
                </div>
                <Alert v-if="remoteError" type="error" show-icon :message="remoteError" class="mb-2" />
                <Alert v-if="remoteResult?.ok" type="success" show-icon :message="`${remotePhase === 'install' ? '安装成功，探活在线。' : remotePhase === 'stage' ? '暂存完成，可在维护窗口安装。' : '预检通过，可暂存或安装。'}${remoteResult?.mode === 'python' ? '（研发调试源码包）' : ''}`" class="mb-2">
                  <template #description>
                    <div class="text-xs text-gray-500">
                      {{ remoteResult.package?.version }} · {{ remoteResult.package?.arch }} ·
                      {{ remoteResult.package?.version ? '二进制单文件 ELF（目标机零依赖、零源码）' : '' }}
                    </div>
                    <div v-if="remoteResult.target?.ARCH" class="text-xs text-gray-500">
                      目标机：{{ remoteResult.target.ARCH || '-' }} · glibc {{ remoteResult.target.GLIBC || '-' }} · python {{ remoteResult.target.PY || '-' }}
                    </div>
                    <div v-if="remoteResult.platform_url" class="text-xs text-gray-500">
                      Agent 回连平台地址：{{ remoteResult.platform_url }}
                    </div>
                    <div v-if="(remoteResult.firewall?.actions || []).length" class="text-xs text-green-600">
                      {{ (remoteResult.firewall.actions || []).join('；') }}
                    </div>
                    <div v-if="(remoteResult.firewall?.warnings || []).length" class="text-xs text-amber-600">
                      {{ (remoteResult.firewall.warnings || []).join('；') }}
                    </div>
                  </template>
                </Alert>
                <pre
                  v-if="remoteResult && !remoteResult.ok && remoteResult.install?.diagnostics"
                  class="mt-2 max-h-64 overflow-auto rounded bg-gray-900 p-2 text-xs whitespace-pre-wrap text-gray-100"
                >{{ remoteResult.install.diagnostics }}</pre>

                <div class="mt-3 flex flex-wrap items-center gap-2">
                  <span class="text-xs text-gray-500">回连平台地址</span>
                  <Input
                    v-model:value="platformUrl"
                    :placeholder="platformDetected ? `留空=自动探测（当前 ${platformDetected}）` : '留空=自动探测平台出口 IP'"
                    class="min-w-40 flex-1"
                  />
                  <Button @click="savePlatformUrl">保存</Button>
                </div>

                <div class="mt-2 text-xs">
                  <div class="mb-1 font-semibold">平台发布包</div>
                  <div v-if="pkgLoading" class="text-gray-500">加载中…</div>
                  <template v-else-if="packages.length">
                    <div v-for="p in packages" :key="`${p.version}-${p.arch}`" class="mb-1">
                      {{ p.version }} · {{ p.arch }} · 二进制单文件 ·
                      <Button type="link" size="small" @click="downloadPkg(p)">下载</Button>
                      <div class="break-all text-gray-500">SHA256 {{ p.sha256 }}</div>
                    </div>
                  </template>
                  <template v-else>
                    <Alert
                      v-if="!pkgAck"
                      type="warning"
                      show-icon
                      :message="`平台暂无 Agent 二进制发布包。${pkgReason || '请在同架构 Linux 构建机运行 scripts/build_agent.py 后重启平台。'}`"
                    >
                      <template #action>
                        <Button size="small" @click="dismissPkg">知道了</Button>
                      </template>
                    </Alert>
                    <span v-else class="text-gray-500">平台暂无 Agent 二进制发布包（提示已忽略；状态变化时会重新提示）</span>
                  </template>
                </div>
              </div>
            </div>
          </div>

          <div class="mt-3 border-t pt-2">
            <div class="mb-2 flex items-center justify-between">
              <div class="font-semibold">统一插件能力（一个 Agent 支撑多块能力）</div>
              <Button @click="loadAgentPlugins">刷新插件能力</Button>
            </div>
            <div v-if="agentPlugins.length === 0" class="text-xs text-gray-500">尚未纳管 Agent。</div>
            <div v-for="a in agentPlugins" :key="a.name || a.hostname" class="mb-2 rounded border border-gray-200 p-2 text-xs dark:border-gray-700">
              <div class="font-semibold">
                {{ a.name || a.hostname }}
                <span class="text-gray-500">{{ a.hostname }}:{{ a.port }} · v{{ a.agent_version }}</span>
              </div>
              <div v-if="a.error" class="text-red-600">{{ a.error }}</div>
              <div v-for="p in a.plugins || []" :key="p.name" class="mt-1">
                <Tag :color="p.supported ? 'success' : 'default'">
                  {{ p.supported ? '支持' : '不支持' }}
                </Tag>
                <b>{{ p.name }}</b> v{{ p.version }}
                <span class="text-gray-500">({{ (p.actions || []).join(', ') }})</span>
                <span v-if="!p.supported" class="text-gray-500">{{ p.reason }}</span>
              </div>
            </div>
          </div>
        </Card>

        <Card v-if="!loading && !tasks.length" size="small">
          <Alert type="info" show-icon message="暂无任务通道数据（需要已有备份任务；或当前账号缺少任务/主机菜单权限）" />
        </Card>
      </TabPane>

      <TabPane key="upgrade" tab="Agent 升级">
        <Card size="small" class="mb-3" :loading="upLoading">
          <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div class="font-semibold">Agent 版本与自动升级</div>
            <div class="flex gap-2">
              <Button @click="loadUpgrade">检查版本</Button>
              <Button type="primary" :loading="upBusy" :disabled="Number(upPlan.pending || 0) <= 0" @click="upgradeAll">
                升级全部待升级
              </Button>
            </div>
          </div>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-5">
            <div>
              <div class="mb-1 text-xs text-gray-500">自动升级</div>
              <Select
                v-model:value="upCfg.mode"
                :options="[
                  { label: '关闭（只手动）', value: 'off' },
                  { label: '只检查不升级', value: 'manual' },
                  { label: '窗口内自动升级', value: 'auto' },
                ]"
                class="w-full"
              />
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">维护窗口</div>
              <Input v-model:value="upCfg.window" placeholder="02:00-05:00" />
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">每批台数</div>
              <InputNumber v-model:value="upCfg.batch" :min="1" :max="20" class="w-full" />
            </div>
            <div class="flex items-end pb-1">
              <label class="flex items-center gap-2 text-xs">
                <input v-model="upWithPlugins" type="checkbox" /> 同时升级依赖插件
              </label>
            </div>
            <div class="flex items-end gap-2 pb-1">
              <Button :loading="upBusy" @click="saveUpgradeCfg">保存策略</Button>
              <span class="text-xs text-gray-500">
                最新包 {{ upMeta.latest || '未知' }} · {{ upMeta.inWindow ? '在维护窗口内' : '不在维护窗口内' }}
              </span>
            </div>
          </div>
          <div class="mt-2 text-xs text-gray-500">
            {{ Number(upPlan.plugins_pending || 0) > 0 ? `依赖插件缺口：${upPlan.plugins_pending} 项（xtrabackup / percona / mariabackup 等），升级 Agent 时一并处理` : '依赖插件均已就绪（版本满足要求）' }}
          </div>
          <Table
            class="mt-2"
            :columns="upPlanColumns"
            :data-source="upPlan.items || []"
            :pagination="false"
            :scroll="(upPlan.items || []).length ? { x: 900 } : undefined"
            row-key="agent_id"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'host'">
                <span class="font-mono text-xs">{{ record.hostname }}:{{ record.port }}</span>
              </template>
              <template v-else-if="column.key === 'current'">
                {{ record.current || '未知' }}
              </template>
              <template v-else-if="column.key === 'latest'">
                {{ record.latest }}
              </template>
              <template v-else-if="column.key === 'status'">
                <span
                  :class="
                    record.need_upgrade && record.upgradable
                      ? 'text-amber-600'
                      : record.need_upgrade
                        ? 'text-red-600'
                        : 'text-green-600'
                  "
                >
                  {{ record.need_upgrade && record.upgradable ? '待升级' : record.need_upgrade ? '待升级（缺 SSH 通道）' : '已最新' }}
                </span>
                <div v-if="record.reason" class="text-xs text-gray-500">{{ record.reason }}</div>
              </template>
              <template v-else-if="column.key === 'actions'">
                <Button
                  v-if="record.need_upgrade && record.upgradable"
                  size="small"
                  @click="upgradeOne(record)"
                >
                  升级
                </Button>
                <span v-else>—</span>
              </template>
            </template>
          </Table>
          <details class="mt-3 text-xs">
            <summary class="cursor-pointer text-gray-500">升级历史（最近 20 条）</summary>
            <Table
              class="mt-2"
              :columns="upHistoryColumns"
              :data-source="upHistory"
              :pagination="false"
              :scroll="upHistory.length ? { x: 850 } : undefined"
              row-key="created_at"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'agent'">
                  {{ record.agent_name || record.agent_id }}
                </template>
                <template v-else-if="column.key === 'version'">
                  {{ record.from_version || '?' }} → {{ record.to_version || '?' }}
                </template>
                <template v-else-if="column.key === 'result'">
                  <span :class="record.status === 'success' ? 'text-green-600' : 'text-red-600'">
                    {{ record.status === 'success' ? '成功' : '失败' }}
                  </span>
                </template>
                <template v-else-if="column.key === 'message'">
                  <span class="text-xs text-gray-500">{{ (record.message || '').slice(0, 120) }}</span>
                </template>
              </template>
            </Table>
          </details>
        </Card>
      </TabPane>

      <TabPane key="caps" tab="能力自报与协商">
        <Card size="small" class="mb-3">
          <div class="flex flex-wrap items-center gap-2">
            <Select v-model:value="capAgent" :options="agentOptions" placeholder="选择已注册执行器" class="w-72" />
            <Button type="primary" :loading="capLoading" @click="loadCaps">读取能力自报</Button>
          </div>
          <div class="mt-2 text-xs text-gray-500">
            平台按插件实际自报的能力决定是否启用 gzip 传输压缩、断点续传与端到端 sha256 对账；未自报的能力不会被乐观假设。
          </div>
        </Card>
        <Card v-if="capResult" size="small" title="传输协商">
          <div class="grid grid-cols-1 gap-3 text-xs md:grid-cols-4">
            <div>
              <div class="text-gray-500">插件版本 / 目标平台</div>
              <b>{{ capNegotiation.version || '-' }}</b>
              <div>{{ capNegotiation.os || '-' }} / {{ capNegotiation.arch || '-' }} · {{ capNegotiation.distribution || '未自报运行形态' }}</div>
            </div>
            <div>
              <div class="text-gray-500">传输加密</div>
              <b>{{ capNegotiation.encryption || '-' }}</b>
            </div>
            <div>
              <div class="text-gray-500">传输块大小</div>
              <b>{{ capNegotiation.chunk ?? '-' }}</b> 字节
            </div>
            <div>
              <div class="text-gray-500">文件白名单目录</div>
              <span>{{ (capNegotiation.allow_dirs || []).join('、') || '-' }}</span>
            </div>
          </div>
          <div class="mt-2 flex flex-wrap gap-1 text-xs">
            <span class="text-gray-500">自报特性：</span>
            <Tag v-for="f in capNegotiation.features || []" :key="f">{{ f }}</Tag>
            <span v-if="!(capNegotiation.features || []).length">-</span>
          </div>
          <Table
            class="mt-3"
            :columns="[
              { title: '能力', key: 'name', width: 120 },
              { title: '插件自报', key: 'self', width: 220 },
              { title: '平台实际决策', key: 'decision' },
            ]"
            :data-source="[
              { key: 'gzip', name: '传输压缩', self: (capNegotiation.compress || []).join(', ') || '-', decision: flag(capNegotiation.transport_gzip, '全新下载启用 gzip', '不启用') + '（断点续传时自动关闭）' },
              { key: 'resume', name: '断点续传', self: (capNegotiation.features || []).includes('resume') ? 'resume' : '未自报', decision: flag(capNegotiation.resume, '按本地偏移续传', '每次全量重传') },
              { key: 'integrity', name: '产物完整性', self: capNegotiation.integrity_algo || '-', decision: flag(capNegotiation.integrity_check, '端到端 sha256 对账 + 落盘字节数硬校验', '仅落盘字节数硬校验（老插件诚实降级）') },
            ]"
            :pagination="false"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'decision'">
                <span class="text-xs">{{ record.decision }}</span>
              </template>
            </template>
          </Table>
          <div class="mt-2 text-xs text-gray-500">
            超过 {{ Math.round(Number(capNegotiation.digest_max_bytes || 0) / 1024 / 1024) }}MB 的产物如实跳过哈希，只做大小校验。
          </div>
        </Card>
      </TabPane>

      <TabPane key="tasks" tab="任务通道">
        <Card size="small">
          <Table
            :columns="taskColumns"
            :data-source="tasks"
            :loading="loading"
            :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
            :scroll="tasks.length ? { x: 1250 } : undefined"
            row-key="task_id"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'task'">
                <div>{{ record.task_name }}</div>
                <div class="text-xs text-gray-500">任务 ID {{ record.task_id }}</div>
              </template>
              <template v-else-if="column.key === 'type'">
                {{ record.db_type }} / {{ record.backup_mode }}
                <Tag v-if="record.realtime" color="blue">实时</Tag>
              </template>
              <template v-else-if="column.key === 'channels'">
                <Tag
                  v-for="(c, i) in record.channels || []"
                  :key="i"
                  :title="c.reason"
                >
                  {{ c.name }} · {{ c.invasiveness }}
                </Tag>
                <span v-if="!(record.channels || []).length">-</span>
              </template>
              <template v-else-if="column.key === 'level'">
                <Tag :color="levelColor(record.max_level)">{{ record.max_level }}</Tag>
                <div v-if="record.temp_binary" class="text-xs text-amber-600">临时二进制</div>
              </template>
              <template v-else-if="column.key === 'requires'">
                <span class="text-xs">
                  {{ (record.requires_target_config || []).map((x: any) => x.item).join('；') || (record.realtime ? '（实时链路已启用，见该库型 CDC 前置要求）' : '无') }}
                </span>
              </template>
              <template v-else-if="column.key === 'actions'">
                <Button size="small" :loading="precheckLoading === Number(record.task_id)" @click="precheck(record)">
                  预检
                </Button>
              </template>
            </template>
          </Table>
        </Card>
      </TabPane>
    </Tabs>

    <Modal v-model:open="cmdOpen" title="安装命令（手工部署）" width="860px" :footer="null">
      <div class="mb-2 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">Agent 记录</div>
          <Select v-model:value="cmdAgent" :options="agentOptions" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">目标系统</div>
          <Select
            v-model:value="cmdOs"
            :options="[
              { label: 'Linux（systemd 托管）', value: 'linux' },
              { label: 'Windows（计划任务托管）', value: 'windows' },
            ]"
            class="w-full"
          />
        </div>
        <div class="flex items-end">
          <Button type="primary" :loading="cmdLoading" class="w-full" @click="genInstallCmd">生成命令</Button>
        </div>
      </div>
      <Alert type="info" :message="cmdTip" class="mb-2" />
      <pre class="max-h-96 overflow-auto rounded bg-gray-900 p-3 text-xs whitespace-pre-wrap text-gray-100">{{ cmdScript || '点击「生成命令」' }}</pre>
      <div class="mt-2">
        <Button :disabled="!cmdScript" @click="copyCmd">复制脚本</Button>
      </div>
    </Modal>

    <Modal v-model:open="precheckOpen" :title="`备份预检：${precheckTaskName}`" :footer="null" width="720px">
      <Alert
        :type="precheckResult?.ok === false ? 'error' : 'success'"
        show-icon
        :message="precheckResult?.message || precheckResult?.error || (precheckResult?.ok === false ? '预检未通过' : '预检完成')"
      />
      <pre v-if="precheckResult" class="mt-2 max-h-96 overflow-auto rounded bg-gray-100 p-2 text-xs whitespace-pre-wrap dark:bg-gray-800">{{ JSON.stringify(precheckResult, null, 2) }}</pre>
    </Modal>
  </PageContainer>
</template>
