<script lang="ts" setup>
/**
 * 备份插件（旧 /plugins）。
 * 主机维度：插件列表/推荐/安装/卸载/批量安装 + 1.5s 安装日志轮询 +
 * 备份类型覆盖矩阵 + 版本矩阵/离线包（旧页脚本写在 title block 里不执行，此处重新实现）+
 * JDBC 驱动管理（上传/注册/解除/删除/测试连接/旧 TLS）。
 */
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  message,
  Modal,
  Progress,
  Select,
  Switch,
  Table,
  Tabs,
  TabPane,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  downloadByUrl,
  formatDateTime,
} from '#/utils/aidbm';

import { failBody, toastError, truthy } from '../shared';

defineOptions({ name: 'AidbmOpsPlugins' });

const activeTab = ref('plugins');

// ---- 插件列表 ----
const loading = ref(false);
const hostId = ref(0);
const hosts = ref<any[]>([]);
const plugins = ref<any[]>([]);
const recommendCount = ref(0);
const osInfo = reactive({ current_os: '-', package_manager: '-' });
const search = ref('');
const category = ref('all');
const meta = ref<Record<string, any>>({});

// ---- 覆盖矩阵 / 版本矩阵 / 离线包 ----
const coverage = ref<Record<string, any>>({});
const coverageMsg = ref('');
const versionMatrix = ref<Record<string, any>>({});
const versionLoading = ref(false);
const bundlePath = ref('');
const vmMsg = ref('');

// ---- 安装日志 ----
const logOpen = ref(false);
const logTitle = ref('插件日志');
const logPid = ref('');
const logBody = ref('加载中…');
const logStatus = ref('—');
const logProgress = ref(0);
const logStateStatus = ref('idle');
const logMessage = ref('');
let pollTimer: ReturnType<typeof setInterval> | null = null;

// ---- JDBC ----
const jdbcStatus = ref<Record<string, any>>({});
const jdbcDrivers = ref<any[]>([]);
const jdbcTemplates = ref<any[]>([]);
const jdbcRegistry = ref<Record<string, any>>({});
const regChoice = reactive<Record<string, string>>({});
const jdbcLoading = ref(false);
const jdbcTest = reactive<Record<string, any>>({
  db_type: 'mysql',
  host: '127.0.0.1',
  port: 0,
  db_name: '',
  username: '',
  password: '',
});
const jdbcTestResult = ref<Record<string, any> | null>(null);
const jdbcTesting = ref(false);

const TYPE_CN: Record<string, string> = {
  mysql: 'MySQL', mariadb: 'MariaDB', postgresql: 'PostgreSQL', oracle: 'Oracle',
  dameng: '达梦', kingbase: '金仓', redis: 'Redis', mongodb: 'MongoDB',
  file: '文件备份', mount: '外挂/NFS', object_storage: '对象存储',
  s3: 'S3/OSS/OBS', minio: 'MinIO', vm: '虚拟机', common: '通用增强',
};

const pluginId = (p: any): string => String(p?.id ?? p?.name ?? '');

function dbLabel(t: any): string {
  return meta.value?.display_names?.[t] || TYPE_CN[String(t)] || String(t || '');
}

const hostOptions = computed(() => [
  { label: '本机', value: 0 },
  ...hosts.value.map((h) => ({
    label: String(h.name || h.host_key || `主机 ${h.id}`),
    value: Number(h.id),
  })),
]);

const dbTypeOptions = computed(() => {
  const set = new Set<string>();
  for (const p of plugins.value) {
    for (const t of p.db_types || []) set.add(String(t));
  }
  return [
    { label: '全部', value: 'all' },
    ...[...set].sort().map((t) => ({ label: dbLabel(t), value: t })),
  ];
});

const filteredPlugins = computed(() => {
  let rows = [...plugins.value];
  if (category.value !== 'all') {
    rows = rows.filter((p) => (p.db_types || []).includes(category.value));
  }
  const kw = search.value.trim().toLowerCase();
  if (kw) {
    rows = rows.filter((p) =>
      [p.id, p.name, p.description || '', (p.tags || []).join(' '), (p.db_types || []).join(' ')]
        .join(' ')
        .toLowerCase()
        .includes(kw),
    );
  }
  return rows.sort((a, b) => {
    if (!!a.installed !== !!b.installed) return a.installed ? 1 : -1;
    if (!!a.recommended !== !!b.recommended) return a.recommended ? -1 : 1;
    return `${a.category || ''}${a.name || ''}`.localeCompare(`${b.category || ''}${b.name || ''}`);
  });
});
const installedPlugins = computed(() => filteredPlugins.value.filter((p) => p.installed));
const marketPlugins = computed(() => filteredPlugins.value.filter((p) => !p.installed));

const installedCount = computed(() => plugins.value.filter((p) => p.installed).length);
const supportedCount = computed(() => plugins.value.filter((p) => p.os_supported).length);

const coverageColumns = [
  { title: '备份类型', key: 'type', width: 150 },
  { title: '插件覆盖', key: 'cover', width: 150 },
  { title: '插件（绿=已安装 / 灰=未安装）', key: 'plugins' },
];
const vmColumns = [
  { title: '插件', key: 'name', width: 220 },
  { title: '期望版本', dataIndex: 'expected', key: 'expected', width: 120 },
  { title: '已装版本', key: 'installed', width: 120 },
  { title: '状态', dataIndex: 'status', key: 'status', width: 110 },
  { title: '建议', key: 'advice' },
];
const driverColumns = [
  { title: '驱动 jar', dataIndex: 'name', key: 'name' },
  { title: '大小', key: 'size', width: 100 },
  { title: '上传时间', dataIndex: 'mtime_h', key: 'mtime_h', width: 170 },
  { title: '注册状态', key: 'registered', width: 280 },
  { title: '操作', key: 'actions', width: 130 },
];

const vmStatusMap: Record<string, { color: string; label: string }> = {
  ok: { color: 'success', label: '正常' },
  outdated: { color: 'error', label: '需升级' },
  newer: { color: 'warning', label: '高于期望' },
  missing: { color: 'default', label: '未安装' },
  unknown: { color: 'warning', label: '待确认' },
};

function vmStatus(status: string): { color: string; label: string } {
  return vmStatusMap[status] || { color: 'default', label: status || '-' };
}

function pluginStatus(p: any): { color: string; label: string } {
  if (p.builtin) return { color: 'blue', label: '内置' };
  if (p.server_provided) return { color: 'cyan', label: '服务器自带' };
  if (p.status === 'installing') return { color: 'processing', label: '安装中' };
  if (p.status === 'failed') return { color: 'error', label: '失败' };
  if (p.installed) return { color: 'success', label: '已安装' };
  if (p.recommended) return { color: 'gold', label: '推荐' };
  if (!p.os_supported) return { color: 'default', label: '未适配' };
  return { color: 'default', label: '待安装' };
}

function logStatusInfo(): { color: string; label: string } {
  const st = logStateStatus.value;
  if (st === 'success') return { color: 'success', label: '安装成功' };
  if (st === 'success_with_warn') return { color: 'warning', label: '安装成功（有警告）' };
  if (st === 'failed') return { color: 'error', label: '安装失败' };
  if (st === 'running') return { color: 'processing', label: '正在安装' };
  if (st === 'queued') return { color: 'default', label: '已入队' };
  if (st === 'manual') return { color: 'blue', label: '需手工安装' };
  return { color: 'default', label: '空闲' };
}

async function loadMeta(): Promise<void> {
  try {
    meta.value = (await api.getMeta()) || {};
  } catch {
    // ignore
  }
}

async function loadHosts(): Promise<void> {
  try {
    const r = await api.getPluginHosts();
    hosts.value = asList(r);
  } catch (error) {
    console.warn('加载插件主机失败', error);
  }
}

async function loadPlugins(): Promise<void> {
  loading.value = true;
  try {
    const hid = hostId.value || undefined;
    const [listResp, recResp] = await Promise.all([
      api.getPlugins(hid),
      api.getPluginRecommend(hid),
    ]);
    if (failBody(listResp, '加载插件列表失败')) return;
    plugins.value = Array.isArray(listResp?.plugins) ? listResp.plugins : [];
    osInfo.current_os = listResp?.current_os || '-';
    osInfo.package_manager = listResp?.package_manager || '未检测到';
    recommendCount.value = Array.isArray(recResp?.plugins)
      ? recResp.plugins.length
      : Number(recResp?.count || 0);
  } catch (error) {
    toastError(error, '加载插件列表失败');
  } finally {
    loading.value = false;
  }
}

async function loadCoverage(): Promise<void> {
  try {
    const r = await api.getPluginCoverage();
    coverage.value = r || {};
  } catch (error) {
    console.warn('加载覆盖矩阵失败', error);
  }
}

async function loadVersionMatrix(): Promise<void> {
  versionLoading.value = true;
  try {
    const r = await api.getPluginVersionMatrix();
    versionMatrix.value = r || {};
  } catch (error) {
    toastError(error, '加载版本矩阵失败');
  } finally {
    versionLoading.value = false;
  }
}

async function loadAll(): Promise<void> {
  await Promise.all([loadPlugins(), loadCoverage()]);
}

function hostName(): string {
  if (!hostId.value) return '本机';
  const h = hosts.value.find((x) => Number(x.id) === hostId.value);
  return String(h?.name || h?.host_key || '远端主机');
}

function stopPolling(): void {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

async function refreshLog(): Promise<void> {
  if (!logPid.value) return;
  try {
    const hid = hostId.value || undefined;
    const [stateR, logR] = await Promise.all([
      api.getPluginState(logPid.value, hid),
      api.getPluginLog(logPid.value, hid),
    ]);
    const st = stateR?.state || {};
    logBody.value = logR?.log || '(无日志)';
    logStateStatus.value = st.status || 'idle';
    logMessage.value = st.message || '';
    logStatus.value = st.status || 'idle';
    logProgress.value = Number(st.progress || 0);
    if (['success', 'success_with_warn', 'failed', 'manual'].includes(logStateStatus.value)) {
      stopPolling();
      await loadPlugins();
    }
  } catch (error) {
    logBody.value = `读取失败：${error instanceof Error ? error.message : String(error)}`;
  }
}

function startPolling(): void {
  stopPolling();
  pollTimer = setInterval(() => {
    void refreshLog();
  }, 1500);
  void refreshLog();
}

async function showLog(pid: string): Promise<void> {
  const p = plugins.value.find((x) => pluginId(x) === pid);
  logTitle.value = p?.name || pid;
  logPid.value = pid;
  logBody.value = '加载中…';
  logStateStatus.value = 'idle';
  logMessage.value = '';
  logProgress.value = 0;
  logOpen.value = true;
  await refreshLog();
  if (!['success', 'success_with_warn', 'failed', 'manual'].includes(logStateStatus.value)) {
    startPolling();
  }
}

async function onInstall(p: any): Promise<void> {
  const pid = pluginId(p);
  if (!pid) return;
  try {
    const r = await api.installPlugin(pid, hostId.value || undefined);
    if (failBody(r, '安装失败')) return;
    if (r?.server_provided) {
      message.success(r.message || '该工具随数据库软件安装在被管服务器上，无需安装');
      await loadPlugins();
      return;
    }
    if (r?.installed) {
      message.success(r.message || '已安装，无需重复操作');
      await loadPlugins();
      return;
    }
    message.success(`已派发安装任务到${hostName()}：${pid}`);
    await showLog(pid);
  } catch (error) {
    toastError(error, '安装失败');
  }
}

function onUninstall(p: any): void {
  const pid = pluginId(p);
  const label = p?.name || pid;
  Modal.confirm({
    title: '卸载插件',
    content: `确认从「${hostName()}」卸载插件「${label}」？仅清理平台管理的离线安装目录与状态文件；通过系统包管理器（apt/yum）安装的二进制仍需手动卸载。`,
    okText: '卸载',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.uninstallPlugin(pid, hostId.value || undefined);
        if (failBody(r, '卸载失败')) return;
        message.success(r?.message || '卸载完成');
        await loadPlugins();
      } catch (error) {
        toastError(error, '卸载失败');
      }
    },
  });
}

async function batchInstall(): Promise<void> {
  try {
    const rec = await api.getPluginRecommend(hostId.value || undefined);
    const ids: string[] = (rec?.plugins || [])
      .map((p: any) => pluginId(p))
      .filter(Boolean);
    if (ids.length === 0) {
      message.info(`${hostName()}暂无可推荐安装的插件（已全部就绪或未配置备份任务）`);
      return;
    }
    Modal.confirm({
      title: '一键安装所需插件',
      content: `将为${hostName()}推荐安装 ${ids.length} 个插件：${ids.join('、')}。是否继续？`,
      okText: '安装',
      cancelText: '取消',
      async onOk() {
        try {
          const r = await api.batchInstallPlugins(ids, hostId.value || undefined);
          if (failBody(r, '派发失败')) return;
          const queued: string[] = Array.isArray(r?.queued) ? r.queued : [];
          const failed = Array.isArray(r?.failed) ? r.failed : [];
          message.success(`已派发 ${queued.length} 个任务${failed.length ? `，失败 ${failed.length} 个` : ''}`);
          if (queued.length > 0) await showLog(queued[0] || '');
          await loadPlugins();
        } catch (error) {
          toastError(error, '一键安装失败');
        }
      },
    });
  } catch (error) {
    toastError(error, '一键安装失败');
  }
}

async function bundleDryRun(): Promise<void> {
  coverageMsg.value = '正在按当前任务推导所需插件…';
  try {
    const tasks = asList(await api.getTaskList());
    const ids = tasks.filter((t) => truthy(t.enabled)).map((t) => t.id);
    if (ids.length === 0) {
      coverageMsg.value = '没有启用的备份任务';
      return;
    }
    const d = await api.previewPluginBundle({ task_ids: ids, dry_run: true });
    if (failBody(d, '推导失败')) {
      coverageMsg.value = '推导失败';
      return;
    }
    const plan = d?.plan || {};
    const names = (plan.plugins || []).map((p: any) => p.name || p.id);
    coverageMsg.value = plan.count
      ? `需要补齐 ${plan.count} 个插件：${names.join('、')}（点右上「一键安装所需」执行安装）`
      : '当前任务集合所需插件均已安装，无需补齐';
  } catch (error) {
    coverageMsg.value = `推导失败：${error instanceof Error ? error.message : String(error)}`;
  }
}

async function buildBundle(): Promise<void> {
  vmMsg.value = '正在打包常用组合…';
  try {
    const r = await api.buildPluginBundle({
      plugins: ['percona-xtrabackup-80', 'pgbackrest', 'zstd', 'lvm-snapshot'],
      note: '常用组合',
    });
    if (failBody(r, '打包失败')) {
      vmMsg.value = '打包失败';
      return;
    }
    bundlePath.value = r?.path || '';
    const miss = (r?.missing_packages || []).length;
    vmMsg.value = `已生成：${r?.path || ''}（含 ${r?.with_package ?? 0} 个离线安装包${miss ? `，${miss} 个插件无离线包，导入时将尝试在线安装` : ''}）`;
  } catch (error) {
    vmMsg.value = `打包失败：${error instanceof Error ? error.message : String(error)}`;
  }
}

async function importBundle(): Promise<void> {
  const path = bundlePath.value.trim();
  if (!path) {
    message.warning('请先填写或生成离线包路径');
    return;
  }
  vmMsg.value = '正在导入并安装…';
  try {
    const r = await api.importPluginBundle({ path, install: true });
    if (failBody(r, '导入失败')) {
      vmMsg.value = '导入失败';
      return;
    }
    vmMsg.value = `导入完成：安装成功 ${r?.installed ?? 0} / 共 ${r?.plugin_count ?? 0}（完整性错误 ${(r?.integrity_errors || []).length}）`;
    await Promise.all([loadVersionMatrix(), loadPlugins()]);
  } catch (error) {
    vmMsg.value = `导入失败：${error instanceof Error ? error.message : String(error)}`;
  }
}

// ---------------------------------------------------------------------------
// JDBC
// ---------------------------------------------------------------------------
async function loadJdbc(): Promise<void> {
  jdbcLoading.value = true;
  try {
    const [st, driversR, registryR] = await Promise.all([
      api.getJdbcStatus(),
      api.getJdbcDrivers(),
      api.getJdbcRegistry().catch(() => ({})),
    ]);
    jdbcStatus.value = st || {};
    jdbcDrivers.value = Array.isArray(driversR?.drivers) ? driversR.drivers : [];
    jdbcTemplates.value = Array.isArray(registryR?.templates) ? registryR.templates : [];
    jdbcRegistry.value = registryR || {};
    if (jdbcTemplates.value.length > 0) {
      if (!jdbcTemplates.value.some((t) => t.db_type === jdbcTest.db_type)) {
        jdbcTest.db_type = jdbcTemplates.value[0]?.db_type || 'mysql';
      }
    }
  } catch (error) {
    toastError(error, '加载 JDBC 状态失败');
  } finally {
    jdbcLoading.value = false;
  }
}

const jdbcTypeOptions = computed(() => {
  const list = jdbcTemplates.value.map((t) => ({ label: t.label || t.db_type, value: t.db_type }));
  if (list.length > 0) return list;
  return ['mysql', 'mariadb', 'postgresql', 'oracle', 'dameng', 'kingbase', 'sqlserver'].map(
    (v) => ({ label: v, value: v }),
  );
});

function nativeStatusText(): string {
  const nat = jdbcStatus.value?.native?.drivers;
  if (!nat || typeof nat !== 'object') return '直连状态检测中…';
  const keys = Object.keys(nat);
  const okCnt = keys.filter((k) => nat[k]?.available).length;
  return okCnt ? `原生直连就绪 ${okCnt}/${keys.length} 类驱动` : '原生直连驱动缺失';
}

const legacyTls = computed<Record<string, any>>(() => jdbcStatus.value?.legacy_tls || {});

const legacyTlsText = computed(() => {
  const lt = legacyTls.value;
  if (lt.needs_restart) return { text: '已开启，需重启平台服务生效', cls: 'text-amber-600' };
  if (lt.applied) return { text: '已生效（TLS 1.0 可用）', cls: 'text-green-600' };
  if (lt.configured) return { text: '已开启，将在下次 JDBC 启动时生效', cls: 'text-blue-600' };
  return { text: '默认关闭', cls: 'text-gray-500' };
});

function boundLabel(d: any): string {
  const bound: string[] = Array.isArray(d.bound_db_types) ? d.bound_db_types : [];
  if (bound.length === 0) return '';
  return bound
    .map((bt) => {
      const t = jdbcTemplates.value.find((x) => x.db_type === bt);
      return t?.label || bt;
    })
    .join('、');
}

function userBound(d: any): string {
  const bound: string[] = Array.isArray(d.bound_db_types) ? d.bound_db_types : [];
  const userReg = jdbcRegistry.value?.user_registry || {};
  return bound.find((bt) => userReg[bt]) || '';
}

function recommendType(name: string): string {
  const n = String(name || '').toLowerCase();
  const rules: [RegExp, string][] = [
    [/mssql|sqlserver|sql-jdbc/, 'sqlserver'], [/mariadb/, 'mariadb'], [/tidb/, 'tidb'],
    [/mysql/, 'mysql'], [/opengauss/, 'opengauss'], [/greenplum/, 'greenplum'],
    [/ivorysql/, 'ivorysql'], [/uxdb|uxsino/, 'uxdb'], [/highgo|hgdb/, 'highgo'],
    [/kingbase/, 'kingbase'], [/postgres|pgjdbc|pg-/, 'postgresql'], [/ojdbc|oracle/, 'oracle'],
    [/dmjdbc|dameng|^dm/, 'dameng'], [/yashandb|yasdb/, 'yashandb'],
    [/oceanbase/, 'oceanbase'], [/gbase8a|gbase-connector/, 'gbase8a'],
    [/gbasedbt|gbase8s/, 'gbase8s'], [/clickhouse/, 'clickhouse'], [/db2jcc|jcc|^db2/, 'db2'],
    [/taos|tdengine/, 'tdengine'],
  ];
  for (const [re, value] of rules) if (re.test(n)) return value;
  return '';
}

async function onUploadJar(ev: Event): Promise<void> {
  const input = ev.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  try {
    const r = await api.uploadJdbcDriver(file);
    if (r?.success === false) {
      message.error(r.error || r.message || '上传失败');
      return;
    }
    message.success(r?.message || '上传成功');
    input.value = '';
    await loadJdbc();
  } catch (error) {
    toastError(error, '上传失败');
  }
}

function deleteDriver(d: any): void {
  Modal.confirm({
    title: '删除驱动',
    content: `确定删除驱动 ${d.name} ？`,
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.deleteJdbcDriver(String(d.name));
        if (failBody(r, '删除失败')) return;
        message.success(`已删除驱动 ${d.name}`);
        await loadJdbc();
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

async function registerDriver(d: any): Promise<void> {
  const name = String(d.name);
  const dbType = regChoice[name] || recommendType(name) || jdbcTemplates.value[0]?.db_type || '';
  if (!dbType) {
    message.warning('请先选择要绑定的数据库类型');
    return;
  }
  try {
    const r = await api.registerJdbcDriver(name, dbType);
    if (failBody(r, '注册失败')) return;
    message.success(r?.message || '注册成功');
    await loadJdbc();
  } catch (error) {
    toastError(error, '注册失败');
  }
}

async function unregisterDriver(dbType: string): Promise<void> {
  Modal.confirm({
    title: '解除注册绑定',
    content: `解除 ${dbType} 的页面注册绑定？（内置库型将回退到内置配置）`,
    okText: '解除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.unregisterJdbcDriver(dbType);
        if (failBody(r, '解除失败')) return;
        message.success(`已解除 ${dbType} 的注册绑定`);
        await loadJdbc();
      } catch (error) {
        toastError(error, '解除失败');
      }
    },
  });
}

function downloadDriver(name: string): void {
  downloadByUrl(api.jdbcDriverDownloadUrl(name), name);
}

function onLegacyTlsChange(value: unknown): void {
  void onLegacyTls(!!value);
}

async function onLegacyTls(checked: boolean): Promise<void> {
  try {
    const r = await api.saveJdbcLegacyTls(checked);
    if (failBody(r, '设置失败')) {
      await loadJdbc();
      return;
    }
    message.success(checked ? '已开启旧版 TLS 兼容' : '已关闭旧版 TLS 兼容');
    if (r?.data?.needs_restart) message.warning('需重启平台服务后生效');
    await loadJdbc();
  } catch (error) {
    toastError(error, '设置失败');
  }
}

async function testJdbc(): Promise<void> {
  jdbcTesting.value = true;
  jdbcTestResult.value = null;
  try {
    const r = await api.testJdbcConnection({
      db_type: jdbcTest.db_type,
      host: jdbcTest.host || '127.0.0.1',
      port: Number(jdbcTest.port) || 0,
      db_name: jdbcTest.db_name,
      username: jdbcTest.username,
      password: jdbcTest.password,
    });
    jdbcTestResult.value = r || {};
    if (r?.success) message.success(r?.message || '连接成功');
    else message.error(r?.message || '连接失败');
  } catch (error) {
    toastError(error, '连接测试失败');
  } finally {
    jdbcTesting.value = false;
  }
}

watch(hostId, async () => {
  stopPolling();
  logOpen.value = false;
  search.value = '';
  category.value = 'all';
  await loadPlugins();
});

onUnmounted(() => stopPolling());

onMounted(async () => {
  await loadMeta();
  await loadHosts();
  await loadPlugins();
  await loadCoverage();
  await loadVersionMatrix();
  await loadJdbc();
});
</script>

<template>
  <PageContainer
    title="备份插件管理"
    subtitle="备份依赖的第三方独立工具（xtrabackup / mariabackup / pgbackrest / mongodump 等）与 JDBC 驱动"
  >
    <template #extra>
      <div class="flex flex-wrap items-center gap-2">
        <Select v-model:value="hostId" :options="hostOptions" class="w-40" />
        <Input v-model:value="search" placeholder="搜索插件名称 / 标签…" class="w-48" allow-clear />
        <Button @click="loadAll">刷新</Button>
        <Button type="primary" @click="batchInstall">一键安装所需</Button>
      </div>
    </template>

    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-4">
      <Card size="small">
        <div class="text-xs text-gray-500">插件总数</div>
        <div class="mt-1 text-2xl font-semibold">{{ plugins.length }}</div>
      </Card>
      <Card size="small">
        <div class="text-xs text-gray-500">已安装</div>
        <div class="mt-1 text-2xl font-semibold">{{ installedCount }}</div>
      </Card>
      <Card size="small">
        <div class="text-xs text-gray-500">推荐安装</div>
        <div class="mt-1 text-2xl font-semibold">{{ recommendCount }}</div>
      </Card>
      <Card size="small">
        <div class="text-xs text-gray-500">
          {{ hostId ? `${hostName()} 支持` : `${osInfo.current_os} 支持` }}
        </div>
        <div class="mt-1 text-2xl font-semibold">{{ supportedCount }}</div>
        <div class="text-xs text-gray-500">{{ osInfo.package_manager }}</div>
      </Card>
    </div>

    <Tabs v-model:activeKey="activeTab">
      <TabPane key="plugins" tab="插件">
        <Card size="small" class="mb-3" title="备份类型覆盖矩阵">
          <template #extra>
            <div class="flex items-center gap-2">
              <span class="text-xs text-gray-500">每类备份都可以选择「用插件增强」或「零安装通道」</span>
              <Button @click="bundleDryRun">按任务一键补齐</Button>
            </div>
          </template>
          <div class="mb-2 text-xs text-gray-500">
            插件 {{ coverage.installed_plugins ?? 0 }}/{{ coverage.total_plugins ?? 0 }}
          </div>
          <Table
            :columns="coverageColumns"
            :data-source="coverage.rows || []"
            :pagination="false"
            row-key="type"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'type'">
                <strong>{{ TYPE_CN[record.type] || record.type }}</strong>
              </template>
              <template v-else-if="column.key === 'cover'">
                <div class="text-xs">{{ record.installed }} / {{ record.total }}</div>
                <Progress
                  :percent="record.total ? Math.round((record.installed * 100) / record.total) : 0"
                  :show-info="false"
                  size="small"
                />
              </template>
              <template v-else-if="column.key === 'plugins'">
                <div class="flex flex-wrap gap-1">
                  <Tag
                    v-for="p in record.plugins || []"
                    :key="p.id || p.name"
                    :color="p.installed ? 'success' : 'default'"
                  >
                    {{ p.installed ? '✓ ' : '' }}{{ p.name || p.id }}
                  </Tag>
                  <span v-if="!(record.plugins || []).length" class="text-xs text-gray-500">
                    暂无插件（使用零安装通道）
                  </span>
                </div>
              </template>
            </template>
          </Table>
          <div v-if="coverageMsg" class="mt-2 text-xs text-gray-500">{{ coverageMsg }}</div>
        </Card>

        <Card size="small" class="mb-3">
          <div class="mb-2 text-xs text-gray-500">关联数据库：</div>
          <div class="flex flex-wrap gap-2">
            <Button
              v-for="opt in dbTypeOptions"
              :key="opt.value"
              size="small"
              :type="category === opt.value ? 'primary' : 'default'"
              @click="category = opt.value"
            >
              {{ opt.label }}
            </Button>
          </div>
        </Card>

        <Card size="small" class="mb-3" :title="`已安装（${installedPlugins.length}）`">
          <template #extra>
            <span class="text-xs text-gray-500">
              {{ hostName() }} 已具备的备份客户端，可立即用于备份任务
            </span>
          </template>
          <div v-if="installedPlugins.length === 0" class="py-6 text-center text-sm text-gray-500">
            {{ hostName() }}暂未安装任何插件。请从下方市场挑选，或点击右上角「一键安装所需」。
          </div>
          <div v-else class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
            <Card v-for="p in installedPlugins" :key="pluginId(p)" size="small">
              <div class="flex items-start justify-between gap-2">
                <div>
                  <div class="font-semibold">{{ p.name }}</div>
                  <div class="text-xs text-gray-500">{{ p.description || '—' }}</div>
                </div>
                <Tag :color="pluginStatus(p).color">{{ pluginStatus(p).label }}</Tag>
              </div>
              <div class="mt-2 flex flex-wrap gap-1">
                <Tag v-for="t in p.db_types || []" :key="t">{{ dbLabel(t) }}</Tag>
                <Tag v-for="t in (p.tags || []).slice(0, 3)" :key="t">{{ t }}</Tag>
              </div>
              <div v-if="p.last_message" class="mt-1 text-xs text-gray-500">{{ p.last_message }}</div>
              <div class="mt-2 flex flex-wrap gap-1">
                <Button size="small" @click="showLog(pluginId(p))">日志</Button>
                <Button v-if="!p.builtin && !p.server_provided" size="small" danger @click="onUninstall(p)">
                  卸载
                </Button>
                <Tag v-if="p.builtin" color="blue">内置 · 不可卸载</Tag>
                <Tag v-if="p.server_provided" color="cyan">服务器自带 · 免安装</Tag>
              </div>
            </Card>
          </div>
        </Card>

        <Card size="small" :title="`插件市场（${marketPlugins.length}）`">
          <template #extra>
            <span class="text-xs text-gray-500">
              点击「一键安装」即可在服务端拉取并安装，过程可在弹窗中查看日志
            </span>
          </template>
          <div v-if="marketPlugins.length === 0" class="py-6 text-center text-sm text-gray-500">
            当前筛选下市场无可用插件。
          </div>
          <div v-else class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
            <Card v-for="p in marketPlugins" :key="pluginId(p)" size="small">
              <div class="flex items-start justify-between gap-2">
                <div>
                  <div class="font-semibold">{{ p.name }}</div>
                  <div class="text-xs text-gray-500">{{ p.description || '—' }}</div>
                </div>
                <Tag :color="pluginStatus(p).color">{{ pluginStatus(p).label }}</Tag>
              </div>
              <div class="mt-2 flex flex-wrap gap-1">
                <Tag v-for="t in p.db_types || []" :key="t">{{ dbLabel(t) }}</Tag>
                <Tag v-for="t in (p.tags || []).slice(0, 3)" :key="t">{{ t }}</Tag>
              </div>
              <div class="mt-2 flex flex-wrap gap-1">
                <Button
                  v-if="p.status === 'installing'"
                  size="small"
                  @click="showLog(pluginId(p))"
                >
                  查看进度
                </Button>
                <template v-else-if="!p.builtin && !p.server_provided">
                  <Button
                    v-if="p.status === 'failed'"
                    size="small"
                    @click="showLog(pluginId(p))"
                  >
                    日志
                  </Button>
                  <Button
                    v-if="!p.os_supported"
                    size="small"
                    disabled
                  >
                    不支持
                  </Button>
                  <Button
                    v-else
                    size="small"
                    type="primary"
                    @click="onInstall(p)"
                  >
                    {{ p.status === 'failed' ? '重试' : hostId ? `安装到${hostName()}` : '一键安装' }}
                  </Button>
                </template>
                <Tag v-else-if="p.builtin" color="blue">内置</Tag>
                <Tag v-else color="cyan">服务器自带</Tag>
              </div>
            </Card>
          </div>
        </Card>
      </TabPane>

      <TabPane key="versions" tab="版本与离线包">
        <Card size="small" class="mb-3" title="插件版本矩阵">
          <template #extra>
            <div class="flex flex-wrap items-center gap-2">
              <Tag color="success">正常 {{ versionMatrix.summary?.ok ?? 0 }}</Tag>
              <Tag>待处理 {{ (versionMatrix.summary?.missing ?? 0) + (versionMatrix.summary?.outdated ?? 0) }}</Tag>
              <Input v-model:value="bundlePath" placeholder="离线包路径（.tar.gz）" class="w-64" />
              <Button @click="buildBundle">生成离线包</Button>
              <Button @click="importBundle">导入离线包</Button>
              <Button @click="loadVersionMatrix">刷新</Button>
            </div>
          </template>
          <Table
            :columns="vmColumns"
            :data-source="versionMatrix.rows || []"
            :loading="versionLoading"
            :pagination="false"
            row-key="plugin"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'name'">
                <strong>{{ record.name }}</strong>
                <div class="text-xs text-gray-500">{{ record.plugin }}</div>
              </template>
              <template v-else-if="column.key === 'installed'">
                {{ record.hosts?.[0]?.version || '-' }}
              </template>
              <template v-else-if="column.key === 'status'">
                <Tag :color="vmStatus(record.status).color">{{ vmStatus(record.status).label }}</Tag>
              </template>
              <template v-else-if="column.key === 'advice'">
                <span class="text-xs text-gray-500">
                  {{
                    record.status === 'missing'
                      ? '未安装：可在「备份插件」页安装，或用离线包一次导入'
                      : record.status === 'outdated'
                        ? `已装 ${record.hosts?.[0]?.version || '-'} 低于期望 ${record.expected || '-'}，建议升级`
                        : record.notes?.[0] || record.hosts?.[0]?.advice || ''
                  }}
                </span>
              </template>
            </template>
          </Table>
          <div v-if="vmMsg" class="mt-2 text-xs text-gray-500">{{ vmMsg }}</div>
        </Card>
      </TabPane>

      <TabPane key="jdbc" tab="JDBC 驱动管理">
        <Card size="small" class="mb-3" :loading="jdbcLoading">
          <div class="mb-2 flex flex-wrap items-center gap-3">
            <span class="text-xs text-gray-500">{{ nativeStatusText() }}</span>
            <span class="ml-auto flex flex-wrap gap-2">
              <label class="inline-flex h-8 cursor-pointer items-center gap-1 rounded border border-gray-300 px-3 text-sm dark:border-gray-600">
                上传驱动 jar
                <input type="file" accept=".jar" class="hidden" @change="onUploadJar" />
              </label>
              <Button @click="loadJdbc">刷新</Button>
            </span>
          </div>
          <Table
            :columns="driverColumns"
            :data-source="jdbcDrivers"
            :loading="jdbcLoading"
            :pagination="false"
            :scroll="jdbcDrivers.length ? { x: 900 } : undefined"
            row-key="name"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'name'">
                <code>{{ record.name }}</code>
              </template>
              <template v-else-if="column.key === 'size'">
                {{ record.size >= 1048576 ? `${(record.size / 1048576).toFixed(1)} MB` : `${(record.size / 1024).toFixed(1)} KB` }}
              </template>
              <template v-else-if="column.key === 'mtime_h'">
                {{ formatDateTime(record.mtime_h) }}
              </template>
              <template v-else-if="column.key === 'registered'">
                <template v-if="record.registered">
                  <Tag color="success">已注册{{ boundLabel(record) ? ` · ${boundLabel(record)}` : '' }}</Tag>
                  <Button
                    v-if="userBound(record)"
                    type="link"
                    size="small"
                    @click="unregisterDriver(userBound(record))"
                  >
                    解除
                  </Button>
                </template>
                <template v-else>
                  <Tag>未注册</Tag>
                  <Select
                    v-model:value="regChoice[record.name]"
                    :options="jdbcTemplates.map((t) => ({ label: t.label || t.db_type, value: t.db_type }))"
                    :placeholder="recommendType(record.name) ? `推荐：${recommendType(record.name)}` : '选择库型'"
                    size="small"
                    class="w-36"
                  />
                  <Button
                    type="link"
                    size="small"
                    @click="registerDriver(record)"
                  >
                    注册
                  </Button>
                </template>
              </template>
              <template v-else-if="column.key === 'actions'">
                <div class="flex gap-1">
                  <Button size="small" @click="downloadDriver(String(record.name))">
                    下载
                  </Button>
                  <Button size="small" danger @click="deleteDriver(record)">删除</Button>
                </div>
              </template>
            </template>
          </Table>
        </Card>

        <Card size="small" class="mb-3" title="JDBC 直连测试">
          <div class="grid grid-cols-1 gap-3 md:grid-cols-6">
            <Select v-model:value="jdbcTest.db_type" :options="jdbcTypeOptions" class="w-full" />
            <Input v-model:value="jdbcTest.host" placeholder="主机 127.0.0.1" />
            <InputNumber v-model:value="jdbcTest.port" placeholder="端口" class="w-full" />
            <Input v-model:value="jdbcTest.db_name" placeholder="库名(可选)" />
            <Input v-model:value="jdbcTest.username" placeholder="用户名" />
            <Input v-model:value="jdbcTest.password" type="password" placeholder="密码" />
          </div>
          <div class="mt-2 flex items-center gap-2">
            <Button type="primary" :loading="jdbcTesting" @click="testJdbc">测试连接</Button>
            <span class="text-xs text-gray-500">
              SQL Server 走 JDBC 逻辑通道（免 SSH）；库名请留空或填 master（不是用户名）。
            </span>
          </div>
          <Alert
            v-if="jdbcTestResult"
            class="mt-2"
            :type="jdbcTestResult.success ? 'success' : 'error'"
            show-icon
            :message="`${jdbcTestResult.message || (jdbcTestResult.success ? '连接成功' : '连接失败')}${jdbcTestResult.info?.latency_ms != null ? `（${jdbcTestResult.info.latency_ms}ms）` : ''}`"
          />
          <div class="mt-3 border-t pt-2">
            <div class="flex flex-wrap items-center gap-2 text-xs">
              <label class="flex items-center gap-2">
                <Switch
                  :checked="!!legacyTls.configured"
                  size="small"
                  @change="onLegacyTlsChange"
                />
                兼容旧版 TLS（SQL Server 2008 等仅支持 TLS 1.0）
              </label>
              <span :class="legacyTlsText.cls">{{ legacyTlsText.text }}</span>
            </div>
            <div class="mt-1 text-xs text-gray-500">
              开启后仅放开 JVM 的 TLS 1.0/1.1 禁用，客户端仍优先协商 TLS 1.2/1.3；若 JVM 已建立过 JDBC 连接，需重启平台服务。
            </div>
          </div>
        </Card>
      </TabPane>
    </Tabs>

    <Modal v-model:open="logOpen" :footer="null" :title="logTitle" width="820px" @cancel="stopPolling">
      <div class="mb-2 text-xs text-gray-500">
        插件ID: <code>{{ logPid }}</code>
        <span class="ml-4">状态：</span>
        <Tag :color="logStatusInfo().color">{{ logStatusInfo().label }}</Tag>
        <span v-if="logMessage" class="ml-1">{{ logMessage }}</span>
      </div>
      <Progress :percent="logProgress" size="small" :status="logStateStatus === 'failed' ? 'exception' : undefined" />
      <pre class="mt-2 max-h-96 overflow-auto rounded bg-gray-900 p-3 text-xs whitespace-pre-wrap text-gray-100">{{ logBody }}</pre>
      <div class="mt-2 text-xs text-gray-500">安装中每 1.5 秒自动刷新日志与进度；终态后停止轮询。</div>
    </Modal>
  </PageContainer>
</template>
