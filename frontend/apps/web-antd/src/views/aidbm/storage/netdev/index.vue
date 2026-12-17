<script lang="ts" setup>
/**
 * 网络设备配置备份（旧 /netdev）：设备纳管 / 统一凭据令牌 / 配置版本比对。
 * 只有 SSH 连接成功的设备允许备份；支持 Excel 批量导入、自定义指令、定时排程、远程 FTP。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  message,
  Modal,
  Radio,
  RadioGroup,
  Select,
  SelectOption,
  Switch,
  TabPane,
  Tabs,
  Tag,
  Textarea,
} from 'ant-design-vue';

import { netdevApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import {
  copyText,
  downloadByUrl,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { confirmAction } from '../shared/utils';

defineOptions({ name: 'AidbmNetdevPage' });

const route = useRoute();
const router = useRouter();

const activeTab = ref('devices');
const loading = ref(false);
const devices = ref<any[]>([]);
const tokens = ref<any[]>([]);
const backups = ref<any[]>([]);
const presets = ref<Record<string, any>>({});
const keyword = ref('');
const selectedIds = ref<Set<number>>(new Set());
const busyId = ref('');
const testResultText = ref('');
const testResultOk = ref(false);

const filteredDevices = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  if (!kw) return devices.value;
  return devices.value.filter(
    (d) =>
      String(d.name || '').toLowerCase().includes(kw) ||
      String(d.host || '').toLowerCase().includes(kw),
  );
});

const connectedCount = computed(
  () => devices.value.filter((d) => d.status === 'connected').length,
);
const disconnectedCount = computed(
  () => devices.value.filter((d) => d.status === 'disconnected').length,
);

// ---------------- 设备表单 ----------------
const deviceModalOpen = ref(false);
const savingDevice = ref(false);
const deviceForm = reactive({
  authMode: 'password',
  backupCommands: '',
  deviceType: 'switch',
  enablePassword: '',
  ftpHost: '',
  ftpPassword: '',
  ftpPath: '/netdev_backups/',
  ftpPort: 21,
  ftpUser: '',
  host: '',
  id: '',
  initCommands: '',
  name: '',
  password: '',
  port: 22,
  privateKey: '',
  remark: '',
  scheduleEnabled: false,
  scheduleExpr: '02:00',
  scheduleType: 'daily',
  targetPath: '',
  targetType: 'local',
  tokenId: '',
  username: '',
  vendor: 'huawei',
});

// ---------------- 令牌表单 ----------------
const tokenModalOpen = ref(false);
const savingToken = ref(false);
const tokenForm = reactive({
  authMode: 'password',
  enablePassword: '',
  id: '',
  name: '',
  password: '',
  privateKey: '',
  remark: '',
  username: '',
});

// ---------------- 定时设置 ----------------
const scheduleModalOpen = ref(false);
const savingSchedule = ref(false);
const scheduleForm = reactive({
  cronExpr: '0 2 * * *',
  enabled: false,
  lastRun: '',
  scheduleTime: '02:00',
  scheduleType: 'daily',
});
const triggerLoading = ref(false);

// ---------------- Excel 导入 ----------------
const importModalOpen = ref(false);
const importing = ref(false);
const importAutoTest = ref(true);
const importFile = ref<File | null>(null);
const importResult = reactive<{ ok: boolean; text: string }>({ ok: true, text: '' });

// ---------------- 配置查看 ----------------
const configOpen = ref(false);
const configLoading = ref(false);
const configData = reactive({
  backupId: 0,
  content: '',
  createdAt: '',
  deviceName: '',
  fileName: '',
});

// ---------------- 配置比对 ----------------
const diffDeviceId = ref('');
const diffBackup1 = ref('');
const diffBackup2 = ref('');
const diffText = ref('');
const diffShow = ref(false);
const diffLoading = ref(false);

const diffDevices = computed(() => devices.value);
const diffBackups = computed(() => {
  if (!diffDeviceId.value) return [];
  return backups.value.filter(
    (b) => String(b.device_id) === String(diffDeviceId.value) && b.status === 'success',
  );
});

function boolVal(v: any): boolean {
  return v === true || v === 1 || v === '1' || v === 'true';
}

function deviceTypeLabel(d: any): string {
  return d.device_type_label || '交换机';
}

// ---------------- 加载 ----------------
async function loadPresets() {
  try {
    const res: any = await netdevApi.presets();
    presets.value = res && typeof res === 'object' ? res : {};
  } catch {
    presets.value = {};
  }
}

async function loadTokens() {
  try {
    const res: any = await netdevApi.tokens();
    tokens.value = Array.isArray(res) ? res : [];
  } catch {
    tokens.value = [];
  }
}

async function loadDevices() {
  try {
    const res: any = await netdevApi.devices();
    devices.value = Array.isArray(res) ? res : [];
  } catch {
    devices.value = [];
  }
}

async function loadBackups() {
  try {
    const res: any = await netdevApi.backups();
    backups.value = Array.isArray(res) ? res : [];
  } catch {
    backups.value = [];
  }
}

async function refreshAll() {
  loading.value = true;
  try {
    await Promise.all([loadTokens(), loadDevices(), loadBackups()]);
  } finally {
    loading.value = false;
  }
}

async function maybeOpenDeepLink() {
  const want = Number(route.query.record || 0);
  if (want && configData.backupId !== want) {
    await viewConfig(want);
  }
}

// ---------------- 选择/批量 ----------------
function toggleDevice(id: number, checked: boolean) {
  const next = new Set(selectedIds.value);
  if (checked) next.add(Number(id));
  else next.delete(Number(id));
  selectedIds.value = next;
}

function toggleAll(checked: boolean) {
  const next = new Set(selectedIds.value);
  for (const d of filteredDevices.value) {
    if (checked) next.add(Number(d.id));
    else next.delete(Number(d.id));
  }
  selectedIds.value = next;
}

function clearSelection() {
  selectedIds.value = new Set();
}

async function batchBackup() {
  const ids = Array.from(selectedIds.value);
  if (!ids.length) return;
  const selected = devices.value.filter((d) => ids.includes(Number(d.id)));
  const online = selected.filter((d) => d.status === 'connected');
  const offline = selected.filter((d) => d.status !== 'connected');
  const content =
    offline.length > 0
      ? `已选中 ${ids.length} 台设备。其中有 ${offline.length} 台处于离线/未测试状态，系统将仅对 ${online.length} 台在线设备执行备份。确认立即开始吗？`
      : `所有选中的 ${ids.length} 台设备均为在线状态，确认立即开始批量备份吗？`;
  const ok = await confirmAction({ content, title: '批量配置备份' });
  if (!ok) return;
  if (!online.length) {
    message.warning('所选设备均未连接成功，无法执行备份！请先进行 SSH 连接探测。');
    return;
  }
  busyId.value = 'batch-backup';
  try {
    const res: any = await netdevApi.batchBackup(online.map((d) => Number(d.id)));
    if (res?.ok) {
      message.success(
        `批量备份完成：共提交 ${res.total} 台，成功 ${res.success_count} 台，失败 ${res.failed_count} 台`,
      );
      clearSelection();
      await refreshAll();
    } else {
      message.error(getApiErrorText(res, '批量备份异常'));
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    busyId.value = '';
  }
}

async function batchTest() {
  const ids = Array.from(selectedIds.value);
  if (!ids.length) return;
  busyId.value = 'batch-test';
  try {
    const res: any = await netdevApi.batchTest(ids);
    if (res?.ok) {
      message.success(
        `批量连通性探测完成：探测总数 ${res.total} 台，连通在线 ${res.connected_count} 台，离线失败 ${res.total - res.connected_count} 台`,
      );
      await loadDevices();
    } else {
      message.error(getApiErrorText(res, '探测失败'));
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    busyId.value = '';
  }
}

async function testAllDevices() {
  if (!devices.value.length) {
    message.warning('暂无可探测的设备');
    return;
  }
  busyId.value = 'test-all';
  let okCount = 0;
  for (const d of devices.value) {
    try {
      const res: any = await netdevApi.testDevice(d.id);
      if (res?.ok) okCount += 1;
    } catch {
      /* 单台失败继续 */
    }
  }
  busyId.value = '';
  await loadDevices();
  message.info(
    `探测完成！在线连通: ${okCount} 台，离线/失败: ${devices.value.length - okCount} 台`,
  );
}

async function testDevice(row: any) {
  busyId.value = `test-${row.id}`;
  try {
    const res: any = await netdevApi.testDevice(row.id);
    if (res?.ok) message.success(`SSH 连接成功：${res.message || ''}`);
    else message.error(`SSH 连接失败：${res?.message || ''}`);
  } catch (error: any) {
    const data = error?.response?.data;
    message.error(`探测失败：${data?.message || data?.error || getErrorMessage(error)}`);
  } finally {
    busyId.value = '';
    await loadDevices();
  }
}

async function runBackup(row: any) {
  const ok = await confirmAction({
    content: '系统将自动通过 SSH 采集配置指令输出并保存。',
    title: `确认立即对网络设备 [${row.name}] 执行配置备份吗？`,
  });
  if (!ok) return;
  busyId.value = `backup-${row.id}`;
  try {
    const res: any = await netdevApi.backup(row.id);
    if (res?.ok) {
      message.success(
        `配置备份成功：设备 ${row.name}，文件名 ${res.file_name}，大小 ${res.file_size_human}，目标 ${res.target_type}，耗时 ${res.duration_sec} 秒`,
      );
    } else {
      message.error(`备份失败：${res?.error || '未知错误'}`);
    }
    await loadDevices();
    await loadBackups();
  } catch (error: any) {
    const data = error?.response?.data;
    message.error(`备份失败：${data?.error || getErrorMessage(error)}`);
  } finally {
    busyId.value = '';
  }
}

async function removeDevice(row: any) {
  const ok = await confirmAction({
    content: '此操作无法撤销！',
    danger: true,
    title: `确认彻底删除网络设备 [${row.name}] 及其所有备份历史记录吗？`,
  });
  if (!ok) return;
  try {
    await netdevApi.deleteDevice(row.id);
    clearSelection();
    await loadDevices();
    await loadBackups();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 设备表单 ----------------
function resetDeviceForm() {
  deviceForm.id = '';
  deviceForm.name = '';
  deviceForm.deviceType = 'switch';
  deviceForm.vendor = 'huawei';
  deviceForm.host = '';
  deviceForm.port = 22;
  deviceForm.tokenId = '';
  deviceForm.username = '';
  deviceForm.password = '';
  deviceForm.enablePassword = '';
  deviceForm.authMode = 'password';
  deviceForm.privateKey = '';
  deviceForm.backupCommands = '';
  deviceForm.initCommands = '';
  deviceForm.targetType = 'local';
  deviceForm.targetPath = '';
  deviceForm.ftpHost = '';
  deviceForm.ftpPort = 21;
  deviceForm.ftpUser = '';
  deviceForm.ftpPassword = '';
  deviceForm.ftpPath = '/netdev_backups/';
  deviceForm.scheduleEnabled = false;
  deviceForm.scheduleType = 'daily';
  deviceForm.scheduleExpr = '02:00';
  deviceForm.remark = '';
  testResultText.value = '';
}

function applyVendorPreset() {
  const vendorPresets = presets.value.vendor_presets || {};
  const p = vendorPresets[deviceForm.vendor];
  if (p) {
    deviceForm.backupCommands = p.backup_commands || '';
    deviceForm.initCommands = p.init_commands || '';
  }
}

function onVendorChange() {
  applyVendorPreset();
}

function onTokenSelectChange() {
  if (deviceForm.tokenId) {
    const tok = tokens.value.find((t) => String(t.id) === String(deviceForm.tokenId));
    if (tok && !deviceForm.username) deviceForm.username = tok.username || '';
  }
}

function openDeviceModal(row?: any) {
  resetDeviceForm();
  if (row) {
    deviceForm.id = String(row.id);
    deviceForm.name = row.name || '';
    deviceForm.deviceType = row.device_type || 'switch';
    deviceForm.vendor = row.vendor || 'custom';
    deviceForm.host = row.host || '';
    deviceForm.port = Number(row.port) || 22;
    deviceForm.tokenId = row.token_id ? String(row.token_id) : '';
    deviceForm.username = row.username || '';
    deviceForm.authMode = row.auth_mode || 'password';
    deviceForm.privateKey = row.private_key || '';
    deviceForm.backupCommands = row.backup_commands || '';
    deviceForm.initCommands = row.init_commands || '';
    deviceForm.remark = row.remark || '';
    deviceForm.targetPath = row.target_path || '';
    deviceForm.ftpHost = row.ftp_host || '';
    deviceForm.ftpPort = Number(row.ftp_port) || 21;
    deviceForm.ftpUser = row.ftp_user || '';
    deviceForm.ftpPath = row.ftp_path || '/';
    deviceForm.scheduleEnabled = boolVal(row.schedule_enabled);
    deviceForm.scheduleType = row.schedule_type || 'daily';
    deviceForm.scheduleExpr = row.schedule_expr || '02:00';
    deviceForm.targetType = row.target_type === 'ftp' ? 'ftp' : 'local';
  } else {
    deviceForm.vendor = 'huawei';
    applyVendorPreset();
  }
  deviceModalOpen.value = true;
}

async function testModalSsh() {
  const host = deviceForm.host.trim();
  if (!host) {
    message.warning('请先填写主机 IP！');
    return;
  }
  if (!deviceForm.username.trim() && !deviceForm.tokenId) {
    message.warning('请填写 SSH 用户名或选择已有凭据令牌！');
    return;
  }
  testResultText.value = '测试中…';
  try {
    const res: any = await netdevApi.testSsh({
      auth_mode: deviceForm.authMode,
      device_id: Number(deviceForm.id) || null,
      host,
      password: deviceForm.password,
      port: Number(deviceForm.port) || 22,
      private_key: deviceForm.privateKey,
      token_id: deviceForm.tokenId ? Number(deviceForm.tokenId) : null,
      username: deviceForm.username.trim(),
    });
    testResultOk.value = Boolean(res?.ok);
    testResultText.value = res?.message || (res?.ok ? '连接成功' : '连接失败');
  } catch (error: any) {
    testResultOk.value = false;
    testResultText.value = error?.response?.data?.message || getErrorMessage(error);
  }
}

async function testModalFtp() {
  const ftpHost = deviceForm.ftpHost.trim();
  if (!ftpHost) {
    message.warning('请先填写 FTP 服务器地址！');
    return;
  }
  try {
    const res: any = await netdevApi.testFtp({
      ftp_host: ftpHost,
      ftp_password: deviceForm.ftpPassword,
      ftp_path: deviceForm.ftpPath.trim() || '/',
      ftp_port: Number(deviceForm.ftpPort) || 21,
      ftp_user: deviceForm.ftpUser.trim(),
    });
    if (res?.ok) message.success(`FTP 连接成功：${res.message || ''}`);
    else message.error(`FTP 连接失败：${res?.message || ''}`);
  } catch (error: any) {
    message.error(
      `测试异常：${error?.response?.data?.message || getErrorMessage(error)}`,
    );
  }
}

async function saveDevice() {
  const name = deviceForm.name.trim();
  const host = deviceForm.host.trim();
  if (!name || !host) {
    message.warning('设备名称和主机 IP 为必填项！');
    return;
  }
  if (!deviceForm.username.trim() && !deviceForm.tokenId) {
    message.warning('请填写 SSH 用户名或绑定凭据令牌！');
    return;
  }
  if (!deviceForm.backupCommands.trim()) {
    message.warning('请至少填写一条备份指令！');
    return;
  }
  const payload = {
    auth_mode: deviceForm.authMode,
    auto_test: true,
    backup_commands: deviceForm.backupCommands.trim(),
    device_type: deviceForm.deviceType,
    enable_password: deviceForm.enablePassword,
    ftp_host: deviceForm.ftpHost.trim(),
    ftp_password: deviceForm.ftpPassword,
    ftp_path: deviceForm.ftpPath.trim() || '/',
    ftp_port: Number(deviceForm.ftpPort) || 21,
    ftp_user: deviceForm.ftpUser.trim(),
    host,
    init_commands: deviceForm.initCommands.trim(),
    name,
    password: deviceForm.password,
    port: Number(deviceForm.port) || 22,
    private_key: deviceForm.privateKey,
    remark: deviceForm.remark.trim(),
    schedule_enabled: deviceForm.scheduleEnabled,
    schedule_expr: deviceForm.scheduleExpr.trim(),
    schedule_type: deviceForm.scheduleType,
    target_path: deviceForm.targetPath.trim(),
    target_type: deviceForm.targetType,
    token_id: deviceForm.tokenId ? Number(deviceForm.tokenId) : null,
    username: deviceForm.username.trim(),
    vendor: deviceForm.vendor,
  };
  savingDevice.value = true;
  try {
    const res: any = deviceForm.id
      ? await netdevApi.updateDevice(deviceForm.id, payload)
      : await netdevApi.createDevice(payload);
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '保存失败'));
      return;
    }
    deviceModalOpen.value = false;
    await loadDevices();
    message.success('设备信息保存成功！已自动更新 SSH 连通性状态。');
  } catch (error: any) {
    const data = error?.response?.data;
    if (data?.quota_exceeded) {
      const go = await confirmAction({
        content: `${data.error || ''} 是否立即前往【系统设置】进行永久商业授权激活？`,
        title: '社区版纳管配额已达上限',
      });
      if (go) void router.push('/settings');
    }
  } finally {
    savingDevice.value = false;
  }
}

// ---------------- 令牌 ----------------
function resetTokenForm() {
  tokenForm.id = '';
  tokenForm.name = '';
  tokenForm.authMode = 'password';
  tokenForm.username = '';
  tokenForm.password = '';
  tokenForm.enablePassword = '';
  tokenForm.privateKey = '';
  tokenForm.remark = '';
}

function openTokenModal(row?: any) {
  resetTokenForm();
  if (row) {
    tokenForm.id = String(row.id);
    tokenForm.name = row.name || '';
    tokenForm.authMode = row.auth_mode || 'password';
    tokenForm.username = row.username || '';
    tokenForm.remark = row.remark || '';
    tokenForm.privateKey = row.private_key || '';
  }
  tokenModalOpen.value = true;
}

async function saveToken() {
  const name = tokenForm.name.trim();
  const username = tokenForm.username.trim();
  if (!name || !username) {
    message.warning('令牌名称和 SSH 用户名为必填项！');
    return;
  }
  const payload = {
    auth_mode: tokenForm.authMode,
    enable_password: tokenForm.enablePassword,
    name,
    password: tokenForm.password,
    private_key: tokenForm.privateKey,
    remark: tokenForm.remark.trim(),
    username,
  };
  savingToken.value = true;
  try {
    const res: any = tokenForm.id
      ? await netdevApi.updateToken(tokenForm.id, payload)
      : await netdevApi.createToken(payload);
    if (isApiError(res)) {
      message.error(`保存失败: ${getApiErrorText(res, '未知错误')}`);
      return;
    }
    tokenModalOpen.value = false;
    await loadTokens();
    message.success('凭据令牌保存成功！');
  } catch {
    /* 请求层已提示 */
  } finally {
    savingToken.value = false;
  }
}

async function removeToken(row: any) {
  const ok = await confirmAction({
    content: '已绑定该令牌的设备将自动解除关联。',
    danger: true,
    title: `确认删除凭据令牌 [${row.name}] 吗？`,
  });
  if (!ok) return;
  try {
    await netdevApi.deleteToken(row.id);
    await loadTokens();
    await loadDevices();
  } catch {
    /* 请求层已提示 */
  }
}

// ---------------- 定时设置 ----------------
async function openScheduleModal() {
  try {
    const cfg: any = await netdevApi.scheduleConfig();
    scheduleForm.enabled = boolVal(cfg?.enabled);
    scheduleForm.scheduleType = cfg?.schedule_type || 'daily';
    scheduleForm.scheduleTime = cfg?.schedule_time || '02:00';
    scheduleForm.cronExpr = cfg?.cron_expr || '0 2 * * *';
    scheduleForm.lastRun = cfg?.last_run
      ? String(cfg.last_run).slice(0, 19).replace('T', ' ')
      : '从未执行';
    scheduleModalOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

async function saveScheduleConfig() {
  savingSchedule.value = true;
  try {
    const res: any = await netdevApi.saveScheduleConfig({
      cron_expr: scheduleForm.cronExpr.trim(),
      enabled: scheduleForm.enabled,
      schedule_time: scheduleForm.scheduleTime,
      schedule_type: scheduleForm.scheduleType,
    });
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '保存失败'));
      return;
    }
    scheduleModalOpen.value = false;
    message.success('定时自动备份配置保存成功！系统调度器将按计划自动执行备份。');
  } catch {
    /* 请求层已提示 */
  } finally {
    savingSchedule.value = false;
  }
}

async function triggerScheduledNow() {
  const ok = await confirmAction({
    content: '系统将对所有连通设备执行备份。',
    title: '确认立即执行一次定时自动备份排程检查吗？',
  });
  if (!ok) return;
  triggerLoading.value = true;
  try {
    const res: any = await netdevApi.triggerSchedule();
    if (res?.ok) {
      message.success(`排程检查完成！共触发 ${res.triggered} 台设备备份。`);
      await loadDevices();
      await loadBackups();
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    triggerLoading.value = false;
  }
}

// ---------------- 导入 ----------------
function openImportModal() {
  importFile.value = null;
  importResult.ok = true;
  importResult.text = '';
  importModalOpen.value = true;
}

function onFileChange(event: Event) {
  const input = event.target as HTMLInputElement;
  importFile.value = input.files?.[0] ?? null;
}

async function doImportExcel() {
  if (!importFile.value) {
    message.warning('请先选择要上传的 Excel 文件 (.xlsx)！');
    return;
  }
  const formData = new FormData();
  formData.append('file', importFile.value);
  formData.append('auto_test', importAutoTest.value ? 'true' : 'false');
  importing.value = true;
  try {
    const data: any = await netdevApi.importExcel(formData);
    if (data?.ok) {
      let text = `【导入成功】已导入 ${data.imported} 台设备，跳过 ${data.skipped} 条。`;
      if (data.errors?.length) {
        text += ` 部分提示：${data.errors.slice(0, 5).join('；')}`;
      }
      importResult.ok = true;
      importResult.text = text;
      await loadDevices();
    } else {
      importResult.ok = false;
      importResult.text = `导入失败: ${data?.error || '未知错误'}`;
    }
  } catch (error: any) {
    importResult.ok = false;
    const data = error?.response?.data;
    importResult.text = `导入失败: ${data?.error || getErrorMessage(error)}`;
  } finally {
    importing.value = false;
  }
}

// ---------------- 配置查看 / 比对 ----------------
async function viewConfig(backupId: number) {
  configLoading.value = true;
  try {
    const data: any = await netdevApi.content(backupId);
    if (!data?.ok) {
      message.error(data?.error || '读取配置失败');
      return;
    }
    configData.backupId = backupId;
    configData.content = data.content || '';
    configData.fileName = data.file_name || '配置文件';
    configData.deviceName = data.device_name || '-';
    configData.createdAt = data.created_at || '';
    configOpen.value = true;
  } catch {
    /* 请求层已提示 */
  } finally {
    configLoading.value = false;
  }
}

async function copyConfig() {
  const ok = await copyText(configData.content);
  if (ok) message.success('已复制配置内容到剪贴板！');
  else message.error('复制失败，请手动选择复制。');
}

function downloadConfig() {
  if (configData.backupId) {
    downloadByUrl(`/api/netdev/backups/${configData.backupId}/download`);
  }
}

async function doDiff() {
  if (!diffBackup1.value || !diffBackup2.value) {
    message.warning('请选择需要对比的两个备份记录！');
    return;
  }
  if (String(diffBackup1.value) === String(diffBackup2.value)) {
    message.warning('所选的两个备份为同一版本，内容完全一致！');
    return;
  }
  diffLoading.value = true;
  try {
    const data: any = await netdevApi.diff(diffBackup1.value, diffBackup2.value);
    if (!data?.ok) {
      message.error(`比对失败: ${data?.error || '未知错误'}`);
      return;
    }
    diffText.value = data.diff?.trim()
      ? data.diff
      : '【两份配置完全相同，没有任何变更】';
    diffShow.value = true;
  } catch {
    /* 请求层已提示 */
  } finally {
    diffLoading.value = false;
  }
}

onMounted(async () => {
  await loadPresets();
  await refreshAll();
  void maybeOpenDeepLink();
});
</script>

<template>
  <PageContainer
    subtitle="纳管交换机、路由器等网络设备，支持凭据令牌复用、Excel 批量导入、自定义指令、定时自动备份与远程 FTP 存储"
    title="网络设备配置备份"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button :loading="busyId === 'test-all'" @click="testAllDevices">探测连接</Button>
        <Button :loading="loading" @click="refreshAll">刷新</Button>
        <Button type="primary" @click="openDeviceModal()">添加网络设备</Button>
      </div>
    </template>

    <div class="mb-3 flex flex-wrap gap-2">
      <Button @click="openScheduleModal">定时备份设置</Button>
      <Button @click="openImportModal">Excel 导入</Button>
    </div>

    <div class="mb-4 grid grid-cols-2 gap-3 md:grid-cols-4">
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">纳管设备总数</div>
        <div class="text-xl font-bold">{{ devices.length }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">SSH 在线 (已连接)</div>
        <div class="text-xl font-bold text-green-600">{{ connectedCount }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">SSH 离线 (连接失败)</div>
        <div class="text-xl font-bold text-red-600">{{ disconnectedCount }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">累计备份配置</div>
        <div class="text-xl font-bold text-cyan-600">{{ backups.length }}</div>
      </div>
    </div>

    <Tabs v-model:activeKey="activeTab">
      <TabPane key="devices" tab="网络设备纳管">
        <div
          v-if="selectedIds.size"
          class="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-blue-200 bg-blue-50 p-2 text-sm dark:border-blue-800 dark:bg-blue-950"
        >
          <div>
            已选择 <b>{{ selectedIds.size }}</b> 台设备
            <span class="ml-2 text-xs text-gray-500">
              （系统自动过滤未连通的设备，保障备份可靠性）
            </span>
          </div>
          <div class="flex flex-wrap gap-2">
            <Button
              :loading="busyId === 'batch-backup'"
              type="primary"
              @click="batchBackup"
            >
              批量执行备份
            </Button>
            <Button :loading="busyId === 'batch-test'" @click="batchTest">
              批量测试连接
            </Button>
            <Button @click="clearSelection">取消选择</Button>
          </div>
        </div>

        <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div class="text-xs text-gray-500">
            说明：<b>只有 SSH 远程连接测试成功的设备才允许触发备份</b>。勾选左侧复选框可进行批量备份。
          </div>
          <Input
            v-model:value="keyword"
            allow-clear
            class="max-w-xs"
            placeholder="按设备名/IP过滤..."
          />
        </div>

        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="border-b border-gray-200 text-left text-gray-500 dark:border-gray-700">
                <th class="w-10 py-2 pr-2">
                  <Checkbox
                    :checked="
                      filteredDevices.length > 0 &&
                      filteredDevices.every((d) => selectedIds.has(Number(d.id)))
                    "
                    @update:checked="(v: any) => toggleAll(Boolean(v))"
                  />
                </th>
                <th class="py-2 pr-3 font-medium">设备名称</th>
                <th class="py-2 pr-3 font-medium">类型 / 厂商</th>
                <th class="py-2 pr-3 font-medium">IP 地址 &amp; 端口</th>
                <th class="py-2 pr-3 font-medium">认证凭据 / 令牌</th>
                <th class="py-2 pr-3 font-medium">SSH 连接状态</th>
                <th class="py-2 pr-3 font-medium">备份存储目标</th>
                <th class="py-2 pr-3 font-medium">定时排程</th>
                <th class="py-2 pr-3 font-medium">最近备份状态</th>
                <th class="py-2 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="loading">
                <td class="py-6 text-center text-gray-400" colspan="10">加载中…</td>
              </tr>
              <tr v-else-if="!filteredDevices.length">
                <td class="py-6 text-center text-gray-400" colspan="10">
                  暂无网络设备数据，请点击上方「添加网络设备」或「Excel 导入」
                </td>
              </tr>
              <tr
                v-for="d in filteredDevices"
                :key="d.id"
                class="border-b border-gray-100 dark:border-gray-800"
              >
                <td class="py-2 pr-2">
                  <Checkbox
                    :checked="selectedIds.has(Number(d.id))"
                    @update:checked="(v: any) => toggleDevice(d.id, Boolean(v))"
                  />
                </td>
                <td class="py-2 pr-3">
                  <b>{{ d.name }}</b>
                  <div v-if="d.remark" class="text-xs text-gray-500">{{ d.remark }}</div>
                </td>
                <td class="py-2 pr-3">
                  <Tag>{{ deviceTypeLabel(d) }}</Tag>
                  <div class="mt-1 text-xs text-gray-500">{{ d.vendor_label || d.vendor || '' }}</div>
                </td>
                <td class="py-2 pr-3"><code>{{ d.host }}:{{ d.port || 22 }}</code></td>
                <td class="py-2 pr-3">
                  <template v-if="d.token_name">
                    <Tag color="warning">{{ d.token_name }}</Tag>
                    <div class="text-xs text-gray-500">{{ d.username || d.token_username || '' }}</div>
                  </template>
                  <span v-else>{{ d.username || '-' }}</span>
                </td>
                <td class="py-2 pr-3">
                  <Tag
                    :color="
                      d.status === 'connected'
                        ? 'success'
                        : d.status === 'disconnected'
                          ? 'error'
                          : 'default'
                    "
                    :title="d.last_status_msg || ''"
                  >
                    {{
                      d.status === 'connected'
                        ? '已连接 (在线)'
                        : d.status === 'disconnected'
                          ? '连接失败 (离线)'
                          : '未测试'
                    }}
                  </Tag>
                </td>
                <td class="py-2 pr-3">
                  <Tag v-if="d.target_type === 'ftp'" color="processing" :title="`FTP: ${d.ftp_host}`">
                    远程 FTP
                  </Tag>
                  <Tag v-else :title="d.target_path || '默认本地路径'">本地路径</Tag>
                </td>
                <td class="py-2 pr-3 text-xs">
                  <template v-if="d.schedule_enabled">
                    <Tag color="success">{{ d.schedule_expr || '每天' }}</Tag>
                  </template>
                  <span v-else class="text-gray-500">未开启</span>
                </td>
                <td class="py-2 pr-3 text-xs">
                  <template v-if="d.last_backup_at">
                    <span :class="d.last_backup_status === 'success' ? 'text-green-600' : 'text-red-600'">
                      {{ formatDateTime(d.last_backup_at) }}
                    </span>
                  </template>
                  <span v-else class="text-gray-500">从未备份</span>
                </td>
                <td class="whitespace-nowrap py-2 text-right">
                  <Button
                    :loading="busyId === `test-${d.id}`"
                    class="mr-1"
                    size="small"
                    @click="testDevice(d)"
                  >
                    测试
                  </Button>
                  <Button
                    :disabled="d.status !== 'connected'"
                    :loading="busyId === `backup-${d.id}`"
                    :title="
                      d.status === 'connected'
                        ? '立即执行配置备份'
                        : '只有 SSH 远程连接成功的设备才可执行备份，请先点击「测试」验证连通！'
                    "
                    class="mr-1"
                    size="small"
                    @click="runBackup(d)"
                  >
                    备份
                  </Button>
                  <Button class="mr-1" size="small" @click="openDeviceModal(d)">编辑</Button>
                  <Button danger size="small" @click="removeDevice(d)">删除</Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </TabPane>

      <TabPane key="tokens" tab="统一凭据令牌管理">
        <div class="mb-2 flex items-center justify-between">
          <div class="text-xs text-gray-500">
            通过统一凭据令牌，无需在每台交换机/路由器上重复输入用户名与密码。新增设备时直接选择对应令牌即可继承。
          </div>
          <Button type="primary" @click="openTokenModal()">添加凭据令牌</Button>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead>
              <tr class="text-left text-gray-500">
                <th class="w-10 py-1 pr-2">#</th>
                <th class="py-1 pr-2">令牌名称</th>
                <th class="py-1 pr-2">认证方式</th>
                <th class="py-1 pr-2">SSH 用户名</th>
                <th class="py-1 pr-2">特权/Enable 密码</th>
                <th class="py-1 pr-2">备注说明</th>
                <th class="py-1 pr-2">更新时间</th>
                <th class="py-1 text-right">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-if="!tokens.length">
                <td class="py-4 text-center text-gray-400" colspan="8">
                  暂无凭据令牌，点击上方「添加凭据令牌」创建。
                </td>
              </tr>
              <tr v-for="(t, i) in tokens" :key="t.id" class="border-t border-gray-100 dark:border-gray-800">
                <td class="py-2 pr-2">{{ i + 1 }}</td>
                <td class="py-2 pr-2"><b>{{ t.name }}</b></td>
                <td class="py-2 pr-2">
                  <Tag>{{ t.auth_mode === 'key' ? '私钥认证' : '密码认证' }}</Tag>
                </td>
                <td class="py-2 pr-2"><code>{{ t.username }}</code></td>
                <td class="py-2 pr-2">
                  <Tag v-if="t.has_enable_password" color="success">已配置</Tag>
                  <span v-else class="text-xs text-gray-400">无</span>
                </td>
                <td class="py-2 pr-2 text-xs text-gray-500">{{ t.remark || '-' }}</td>
                <td class="py-2 pr-2 text-xs text-gray-500">
                  {{ formatDateTime(t.updated_at || t.created_at) }}
                </td>
                <td class="py-2 text-right">
                  <Button class="mr-1" size="small" @click="openTokenModal(t)">编辑</Button>
                  <Button danger size="small" @click="removeToken(t)">删除</Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </TabPane>

      <TabPane key="diff" tab="配置版本比对 (Diff)">
        <div class="mb-3 rounded border border-gray-200 p-3 dark:border-gray-700">
          <div class="grid grid-cols-1 items-end gap-3 md:grid-cols-4">
            <div>
              <div class="mb-1 text-xs font-bold">选择网络设备</div>
              <Select v-model:value="diffDeviceId" class="w-full" placeholder="-- 请选择设备 --">
                <SelectOption value="">-- 请选择设备 --</SelectOption>
                <SelectOption v-for="d in diffDevices" :key="d.id" :value="String(d.id)">
                  {{ d.name }} ({{ d.host }})
                </SelectOption>
              </Select>
            </div>
            <div>
              <div class="mb-1 text-xs font-bold">基准备份版本 (旧)</div>
              <Select v-model:value="diffBackup1" class="w-full">
                <SelectOption value="">-- 请选择备份 --</SelectOption>
                <SelectOption v-for="b in diffBackups" :key="b.id" :value="String(b.id)">
                  {{ b.id }} - {{ formatDateTime(b.created_at) }} ({{ b.file_size_human }})
                </SelectOption>
              </Select>
            </div>
            <div>
              <div class="mb-1 text-xs font-bold">对比备份版本 (新)</div>
              <Select v-model:value="diffBackup2" class="w-full">
                <SelectOption value="">-- 请选择备份 --</SelectOption>
                <SelectOption v-for="b in diffBackups" :key="b.id" :value="String(b.id)">
                  {{ b.id }} - {{ formatDateTime(b.created_at) }} ({{ b.file_size_human }})
                </SelectOption>
              </Select>
            </div>
            <div>
              <Button :loading="diffLoading" block type="primary" @click="doDiff">
                开始比对配置差异
              </Button>
            </div>
          </div>
        </div>
        <div v-if="diffShow">
          <div class="mb-2 flex items-center justify-between">
            <span class="text-xs font-bold text-gray-500">差异对比结果</span>
            <Tag>Unified Diff</Tag>
          </div>
          <pre class="max-h-[520px] overflow-auto rounded bg-gray-900 p-3 text-xs break-all whitespace-pre-wrap text-gray-100">{{ diffText }}</pre>
        </div>
      </TabPane>
    </Tabs>

    <!-- 设备弹窗 -->
    <Modal
      v-model:open="deviceModalOpen"
      :confirm-loading="savingDevice"
      :title="deviceForm.id ? '编辑网络设备' : '添加网络设备'"
      cancel-text="取消"
      ok-text="保存设备"
      width="860px"
      @ok="saveDevice"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">设备名称 *</div>
          <Input v-model:value="deviceForm.name" placeholder="如：核心交换机-A01" />
        </div>
        <div>
          <div class="mb-1 text-sm">设备类型 *</div>
          <Select v-model:value="deviceForm.deviceType" class="w-full">
            <SelectOption value="switch">交换机 (Switch)</SelectOption>
            <SelectOption value="router">路由器 (Router)</SelectOption>
            <SelectOption value="firewall">防火墙 (Firewall)</SelectOption>
            <SelectOption value="other">其他网络设备 (Other)</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">厂商系统预设</div>
          <Select v-model:value="deviceForm.vendor" class="w-full" @change="onVendorChange">
            <SelectOption value="huawei">华为 (Huawei VRP)</SelectOption>
            <SelectOption value="h3c">华三 (H3C Comware)</SelectOption>
            <SelectOption value="cisco">思科 (Cisco IOS / NX-OS)</SelectOption>
            <SelectOption value="ruijie">锐捷 (Ruijie RGOS)</SelectOption>
            <SelectOption value="juniper">瞻博 (Juniper Junos)</SelectOption>
            <SelectOption value="linux">Linux 网关 / 软路由</SelectOption>
            <SelectOption value="custom">自定义设备</SelectOption>
          </Select>
          <div class="text-xs text-gray-500">切换厂商将自动填充对应推荐的终端初始化与备份指令</div>
        </div>
        <div>
          <div class="mb-1 text-sm">备注信息</div>
          <Input v-model:value="deviceForm.remark" placeholder="如：机房 A 区 102 机柜" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">选择凭据令牌 (Token)</div>
          <div class="flex flex-wrap gap-2">
            <Select v-model:value="deviceForm.tokenId" class="flex-1" @change="onTokenSelectChange">
              <SelectOption value="">-- 独立凭据（手动输入账号密码） --</SelectOption>
              <SelectOption v-for="t in tokens" :key="t.id" :value="String(t.id)">
                [令牌] {{ t.name }} ({{ t.username }})
              </SelectOption>
            </Select>
            <Button @click="openTokenModal()">新建令牌</Button>
          </div>
          <div class="text-xs text-gray-500">
            {{
              deviceForm.tokenId
                ? '已绑定令牌：下方账号密码可留空直接继承（密码变更无需逐台修改）。'
                : '选择已有令牌后，设备将自动继承该令牌的 SSH 用户名、密码及特权密码。'
            }}
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">主机 IP / 地址 *</div>
          <Input v-model:value="deviceForm.host" placeholder="如：192.168.1.1" />
        </div>
        <div>
          <div class="mb-1 text-sm">SSH 端口 *</div>
          <InputNumber v-model:value="deviceForm.port" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">认证模式</div>
          <Select v-model:value="deviceForm.authMode" class="w-full">
            <SelectOption value="password">用户名 / 密码认证</SelectOption>
            <SelectOption value="key">SSH 私钥认证</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">SSH 用户名</div>
          <Input v-model:value="deviceForm.username" placeholder="如：admin" />
        </div>
        <div v-if="deviceForm.authMode === 'password'">
          <div class="mb-1 text-sm">SSH 登录密码</div>
          <Input v-model:value="deviceForm.password" placeholder="若不修改留空" type="password" />
        </div>
        <div>
          <div class="mb-1 text-sm">特权/Enable 密码 (可选)</div>
          <Input
            v-model:value="deviceForm.enablePassword"
            placeholder="某些厂商提权需要，可选"
            type="password"
          />
        </div>
        <div v-if="deviceForm.authMode === 'key'" class="md:col-span-2">
          <div class="mb-1 text-sm">SSH 私钥内容 (PEM 格式)</div>
          <Textarea
            v-model:value="deviceForm.privateKey"
            :rows="3"
            placeholder="-----BEGIN RSA PRIVATE KEY-----..."
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">自定义备份指令 * (支持多行，每行一条指令)</div>
          <Textarea
            v-model:value="deviceForm.backupCommands"
            :rows="3"
            placeholder="display current-configuration"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">终端交互前置指令 (如禁用分页，可选)</div>
          <Textarea
            v-model:value="deviceForm.initCommands"
            :rows="2"
            placeholder="screen-length 0 temporary"
          />
        </div>
        <div class="md:col-span-2">
          <div class="flex items-center gap-2">
            <Switch v-model:checked="deviceForm.scheduleEnabled" />
            <span class="text-sm">开启该设备的独立定时自动备份</span>
          </div>
        </div>
        <template v-if="deviceForm.scheduleEnabled">
          <div>
            <div class="mb-1 text-sm">定时排程模式</div>
            <Select v-model:value="deviceForm.scheduleType" class="w-full">
              <SelectOption value="daily">每天指定时间备份 (Daily)</SelectOption>
              <SelectOption value="interval">固定间隔备份 (Interval)</SelectOption>
            </Select>
          </div>
          <div>
            <div class="mb-1 text-sm">
              {{ deviceForm.scheduleType === 'daily' ? '每日执行时间 (HH:MM)' : '间隔周期 (分钟数)' }}
            </div>
            <Input v-model:value="deviceForm.scheduleExpr" />
          </div>
        </template>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">备份存储目标 (本地路径 / 远程 FTP)</div>
          <RadioGroup v-model:value="deviceForm.targetType">
            <Radio value="local">备份到本地目标路径</Radio>
            <Radio value="ftp">备份到远程 FTP 服务器</Radio>
          </RadioGroup>
        </div>
        <div v-if="deviceForm.targetType === 'local'" class="md:col-span-2">
          <div class="mb-1 text-sm">指定本地目标存储路径 (可选)</div>
          <Input
            v-model:value="deviceForm.targetPath"
            placeholder="留空则使用默认路径 backups/netdev/{设备名称}/"
          />
        </div>
        <div v-else class="grid grid-cols-1 gap-3 md:col-span-2 md:grid-cols-3">
          <div>
            <div class="mb-1 text-sm">FTP 服务器地址 *</div>
            <Input v-model:value="deviceForm.ftpHost" placeholder="如：192.168.10.200" />
          </div>
          <div>
            <div class="mb-1 text-sm">FTP 端口 *</div>
            <InputNumber v-model:value="deviceForm.ftpPort" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">FTP 用户名</div>
            <Input v-model:value="deviceForm.ftpUser" placeholder="如：ftpuser" />
          </div>
          <div>
            <div class="mb-1 text-sm">FTP 密码</div>
            <Input v-model:value="deviceForm.ftpPassword" placeholder="若不修改留空" type="password" />
          </div>
          <div>
            <div class="mb-1 text-sm">FTP 远程目录路径</div>
            <Input v-model:value="deviceForm.ftpPath" />
          </div>
          <div class="flex items-end">
            <Button block @click="testModalFtp">测试 FTP 连接</Button>
          </div>
        </div>
      </div>
      <div class="mt-3 flex items-center gap-3">
        <Button :loading="testResultText === '测试中…'" @click="testModalSsh">测试 SSH 连接</Button>
        <span v-if="testResultText" :class="testResultOk ? 'text-green-600' : 'text-red-600'" class="text-sm">
          {{ testResultText }}
        </span>
      </div>
    </Modal>

    <!-- 令牌弹窗 -->
    <Modal
      v-model:open="tokenModalOpen"
      :confirm-loading="savingToken"
      :title="tokenForm.id ? '编辑凭据令牌' : '添加凭据令牌'"
      cancel-text="取消"
      ok-text="保存令牌"
      width="600px"
      @ok="saveToken"
    >
      <div class="flex flex-col gap-3">
        <div>
          <div class="mb-1 text-sm">令牌名称 *</div>
          <Input v-model:value="tokenForm.name" placeholder="如：核心机房华为交换机统一凭据" />
        </div>
        <div>
          <div class="mb-1 text-sm">认证模式</div>
          <Select v-model:value="tokenForm.authMode" class="w-full">
            <SelectOption value="password">用户名 / 密码认证</SelectOption>
            <SelectOption value="key">SSH 私钥认证</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">SSH 用户名 *</div>
          <Input v-model:value="tokenForm.username" placeholder="如：admin" />
        </div>
        <div v-if="tokenForm.authMode === 'password'">
          <div class="mb-1 text-sm">SSH 登录密码</div>
          <Input v-model:value="tokenForm.password" placeholder="若不修改留空" type="password" />
        </div>
        <div>
          <div class="mb-1 text-sm">特权/Enable 密码 (可选)</div>
          <Input
            v-model:value="tokenForm.enablePassword"
            placeholder="某些厂商提权需要，可选"
            type="password"
          />
        </div>
        <div v-if="tokenForm.authMode === 'key'">
          <div class="mb-1 text-sm">SSH 私钥内容 (PEM 格式)</div>
          <Textarea v-model:value="tokenForm.privateKey" :rows="3" />
        </div>
        <div>
          <div class="mb-1 text-sm">备注说明</div>
          <Input v-model:value="tokenForm.remark" placeholder="如：适用所有 192.168.1.0/24 网段交换机" />
        </div>
      </div>
    </Modal>

    <!-- 定时设置 -->
    <Modal
      v-model:open="scheduleModalOpen"
      :confirm-loading="savingSchedule"
      title="全局网络设备自动备份设置"
      cancel-text="取消"
      ok-text="保存配置"
      width="600px"
      @ok="saveScheduleConfig"
    >
      <Alert
        class="mb-3"
        message="开启后，平台后台调度器将在指定时间自动对所有已连接成功的网络设备执行配置采集与备份归档。"
        type="info"
      />
      <div class="mb-3 flex items-center gap-2">
        <Switch v-model:checked="scheduleForm.enabled" />
        <span class="text-sm">启用全局网络设备定时自动备份</span>
      </div>
      <div class="mb-3">
        <div class="mb-1 text-sm">定时排程类型</div>
        <Select v-model:value="scheduleForm.scheduleType" class="w-full">
          <SelectOption value="daily">每天指定时间执行 (Daily)</SelectOption>
          <SelectOption value="cron">自定义 Cron 表达式 (Cron)</SelectOption>
        </Select>
      </div>
      <div v-if="scheduleForm.scheduleType === 'daily'" class="mb-3">
        <div class="mb-1 text-sm">每日备份时间 (HH:MM)</div>
        <input
          v-model="scheduleForm.scheduleTime"
          class="w-full rounded border border-gray-300 px-2 py-1 text-sm dark:border-gray-600 dark:bg-transparent"
          type="time"
        />
      </div>
      <div v-else class="mb-3">
        <div class="mb-1 text-sm">Cron 表达式</div>
        <Input v-model:value="scheduleForm.cronExpr" />
      </div>
      <div class="text-xs text-gray-500">
        上次全局自动备份触发时间：<b>{{ scheduleForm.lastRun || '-' }}</b>
      </div>
      <div class="mt-3">
        <Button :loading="triggerLoading" @click="triggerScheduledNow">立即测试触发</Button>
      </div>
    </Modal>

    <!-- Excel 导入 -->
    <Modal
      v-model:open="importModalOpen"
      :confirm-loading="importing"
      ok-text="开始导入"
      cancel-text="取消"
      title="Excel 批量导入网络设备"
      width="600px"
      @ok="doImportExcel"
    >
      <div class="mb-3 flex items-center justify-between rounded border border-gray-200 p-3 dark:border-gray-700">
        <div>
          <div class="text-sm font-bold">标准模板下载</div>
          <div class="text-xs text-gray-500">包含格式规范、示例数据及厂商预设说明</div>
        </div>
        <Button @click="downloadByUrl('/api/netdev/template/excel')">下载 Excel 模板</Button>
      </div>
      <div class="mb-3">
        <div class="mb-1 text-sm font-bold">选择填写好的 Excel 文件 (.xlsx) *</div>
        <input accept=".xlsx, .xls" class="text-sm" type="file" @change="onFileChange" />
      </div>
      <Checkbox v-model:checked="importAutoTest" class="mb-3">
        导入后立即对设备进行 SSH 连通性测试并标记状态
      </Checkbox>
      <Alert
        v-if="importResult.text"
        :message="importResult.text"
        :type="importResult.ok ? 'success' : 'error'"
        show-icon
      />
    </Modal>

    <!-- 配置查看 -->
    <Modal
      v-model:open="configOpen"
      :footer="null"
      :title="`配置备份内容 - ${configData.fileName}`"
      width="900px"
    >
      <div class="mb-2 text-xs text-gray-500">
        设备: {{ configData.deviceName }} | 备份时间: {{ formatDateTime(configData.createdAt) }}
      </div>
      <pre
        class="max-h-[70vh] min-h-96 overflow-auto rounded bg-gray-900 p-3 text-xs break-all whitespace-pre-wrap text-gray-100"
      >{{ configLoading ? '加载中…' : configData.content }}</pre>
      <div class="mt-2 flex items-center justify-between">
        <span class="text-xs text-gray-500">字符数: {{ configData.content.length.toLocaleString() }}</span>
        <div class="flex flex-wrap gap-2">
          <Button @click="copyConfig">复制到剪贴板</Button>
          <Button type="primary" @click="downloadConfig">下载配置文件</Button>
        </div>
      </div>
    </Modal>
  </PageContainer>
</template>
