<script lang="ts" setup>
/**
 * 群晖 NAS 全面纳管（旧 /synology）：设备 CRUD / 探活 / 共享文件夹资产 /
 * 一键生成全量+增量备份任务 / 场景矩阵。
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
  Pagination,
  Select,
  SelectOption,
  Switch,
  Tag,
  Textarea,
} from 'ant-design-vue';

import { synologyApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import {
  formatBytes,
  getApiErrorText,
  getErrorMessage,
  isApiError,
  statusColor,
  statusLabel,
} from '#/utils/aidbm';

import { confirmAction, splitByComma, withVerifyCode } from '../shared/utils';

defineOptions({ name: 'AidbmSynologyPage' });

const router = useRouter();

const loading = ref(false);
const devices = ref<any[]>([]);
const shares = ref<any[]>([]);
const sharesLoading = ref(false);
const tasks = ref<any[]>([]);
const scenarios = ref<Record<string, any>>({});
const selectedDeviceId = ref('');
const selectedPaths = ref<Set<string>>(new Set());
const assetDevice = ref('');

const devPage = ref(1);
const taskPage = ref(1);
const PAGE_SIZE = 10;

const pagedDevices = computed(() =>
  devices.value.slice((devPage.value - 1) * PAGE_SIZE, devPage.value * PAGE_SIZE),
);
const pagedTasks = computed(() =>
  tasks.value.slice((taskPage.value - 1) * PAGE_SIZE, taskPage.value * PAGE_SIZE),
);

const onlineCount = computed(
  () => devices.value.filter((d) => d.last_status === 'online').length,
);

// ---------------- 设备表单 ----------------
const deviceModalOpen = ref(false);
const deviceSaving = ref(false);
const deviceTesting = ref(false);
const deviceForm = reactive({
  enabled: true,
  hostname: '',
  id: '',
  name: '',
  otp: '',
  password: '',
  port: 5000,
  remark: '',
  secure: false,
  timeout: 15,
  username: '',
  verifySsl: false,
});

// ---------------- 探测结果 ----------------
const probeOpen = ref(false);
const probeData = ref<Record<string, any>>({});

// ---------------- 一键任务表单 ----------------
const quickForm = reactive({
  biz: '',
  enabled: true,
  excludes: '',
  fullCron: '0 2 * * 0',
  incMin: 60,
  name: '',
  retention: 30,
  runNow: false,
  strategy: 'mixed',
});
const quickRunning = ref(false);
const quickResult = ref('');
const statRunning = ref(false);

function boolVal(v: any): boolean {
  return v === 1 || v === true || v === '1';
}

function deviceProtocol(d: any): string {
  return boolVal(d.secure) ? 'HTTPS' : 'HTTP';
}

function deviceStatus(d: any): { color: string; label: string } {
  if (d.last_status === 'online') return { color: 'success', label: '在线' };
  if (d.last_status === 'error') return { color: 'error', label: '异常' };
  return { color: 'default', label: '未探测' };
}

function deviceCaps(d: any): Array<{ color: string; text: string }> {
  const c = d.capabilities || {};
  const out: Array<{ color: string; text: string }> = [];
  if (!Object.keys(c).length) return out;
  out.push({
    color: c.filestation ? 'success' : 'error',
    text: c.filestation ? 'FileStation ✓' : 'FileStation ✗',
  });
  if (c.public_apis?.length) {
    out.push({ color: 'processing', text: `公开 API ${c.public_apis.length}` });
  }
  if (c.unofficial?.length) {
    out.push({
      color: 'warning',
      text: `非公开命中 ${c.unofficial.length}（不调用）`,
    });
  }
  return out;
}

async function loadDevices() {
  try {
    const res: any = await synologyApi.devices();
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '加载设备失败'));
      devices.value = [];
    } else {
      devices.value = Array.isArray(res) ? res : [];
    }
    const current = selectedDeviceId.value;
    if (!current || !devices.value.some((d) => String(d.id) === String(current))) {
      const first = devices.value[0];
      selectedDeviceId.value = first ? String(first.id) : '';
      assetDevice.value = selectedDeviceId.value;
    }
  } catch {
    /* 请求层已提示 */
  }
}

async function loadShares(keepSelection = false) {
  const id = assetDevice.value;
  if (!id) {
    shares.value = [];
    if (!keepSelection) selectedPaths.value = new Set();
    return;
  }
  if (!keepSelection) selectedPaths.value = new Set();
  sharesLoading.value = true;
  try {
    const res: any = await synologyApi.shares(id);
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '加载共享文件夹失败'));
      shares.value = [];
      return;
    }
    shares.value = Array.isArray(res?.shares) ? res.shares : [];
  } catch {
    shares.value = [];
  } finally {
    sharesLoading.value = false;
  }
}

async function loadTasks() {
  try {
    const res: any = await synologyApi.tasks();
    tasks.value = Array.isArray(res) ? res : [];
  } catch {
    /* 请求层已提示 */
  }
}

async function loadScenarios() {
  try {
    const res: any = await synologyApi.scenarios();
    if (!isApiError(res)) scenarios.value = res || {};
  } catch {
    /* 请求层已提示 */
  }
}

async function refreshAll() {
  loading.value = true;
  try {
    await loadDevices();
    await Promise.all([loadShares(true), loadTasks(), loadScenarios()]);
  } finally {
    loading.value = false;
  }
}

function onAssetDeviceChange() {
  selectedDeviceId.value = assetDevice.value;
  void loadShares(false);
}

function toggleShare(path: string, checked: boolean) {
  const next = new Set(selectedPaths.value);
  if (checked) next.add(path);
  else next.delete(path);
  selectedPaths.value = next;
}

// ---------------- 设备表单 ----------------
function resetDeviceForm() {
  deviceForm.id = '';
  deviceForm.name = '';
  deviceForm.hostname = '';
  deviceForm.port = 5000;
  deviceForm.timeout = 15;
  deviceForm.secure = false;
  deviceForm.verifySsl = false;
  deviceForm.username = '';
  deviceForm.password = '';
  deviceForm.otp = '';
  deviceForm.remark = '';
  deviceForm.enabled = true;
}

function openDeviceModal(device?: any) {
  resetDeviceForm();
  if (device) {
    deviceForm.id = String(device.id);
    deviceForm.name = device.name || '';
    deviceForm.hostname = device.hostname || '';
    deviceForm.port = Number(device.port) || 5000;
    deviceForm.timeout = Number(device.timeout) || 15;
    deviceForm.secure = boolVal(device.secure);
    deviceForm.verifySsl = boolVal(device.verify_ssl);
    deviceForm.username = device.username || '';
    deviceForm.remark = device.remark || '';
    deviceForm.enabled = boolVal(device.enabled);
  }
  deviceModalOpen.value = true;
}

function devicePayload() {
  return {
    enabled: deviceForm.enabled,
    hostname: deviceForm.hostname.trim(),
    name: deviceForm.name.trim(),
    otp_code: deviceForm.otp.trim(),
    password: deviceForm.password,
    port: Number(deviceForm.port) || (deviceForm.secure ? 5001 : 5000),
    remark: deviceForm.remark.trim(),
    secure: deviceForm.secure,
    timeout: Number(deviceForm.timeout) || 15,
    username: deviceForm.username.trim(),
    verify_ssl: deviceForm.verifySsl,
  };
}

async function saveDevice() {
  const p = devicePayload();
  if (!p.name || !p.hostname) {
    message.warning('设备名称与 DSM 地址必填');
    return;
  }
  if (!deviceForm.id && !p.password) {
    message.warning('新建设备请填写密码');
    return;
  }
  const body = { ...p };
  delete (body as any).otp_code;
  deviceSaving.value = true;
  try {
    const res: any = deviceForm.id
      ? await synologyApi.updateDevice(deviceForm.id, body)
      : await synologyApi.createDevice(body);
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '保存设备失败'));
      return;
    }
    deviceModalOpen.value = false;
    message.success('设备已保存');
    await loadDevices();
    await loadShares(true);
  } catch {
    /* 请求层已提示 */
  } finally {
    deviceSaving.value = false;
  }
}

function openProbe(out: any) {
  probeData.value = out || {};
  probeOpen.value = true;
}

async function probe(id: string, unsaved?: Record<string, any>) {
  deviceTesting.value = true;
  try {
    const out: any = unsaved
      ? await synologyApi.testUnsaved(unsaved)
      : await synologyApi.testSaved(id);
    openProbe(out);
    if (!unsaved) await loadDevices();
  } catch (error: any) {
    const data = error?.response?.data;
    if (data && data.ok === false) {
      openProbe(data);
    } else {
      message.error(getErrorMessage(error));
    }
  } finally {
    deviceTesting.value = false;
  }
}

function testFromForm() {
  const p = devicePayload();
  if (!p.hostname || !p.username) {
    message.warning('请先填写 DSM 地址与账号');
    return;
  }
  if (deviceForm.id && !p.password) {
    void probe(deviceForm.id);
  } else {
    void probe('', p);
  }
}

async function removeDevice(device: any) {
  const ok = await confirmAction({
    content: '引用它的备份任务会阻止删除。',
    danger: true,
    title: '确定移除该 DSM 纳管记录？',
  });
  if (!ok) return;
  try {
    await withVerifyCode((code) =>
      synologyApi.deleteDevice(device.id, code ? { verify_code: code } : undefined),
    );
    message.success('设备已移除');
    await loadDevices();
    await loadShares(true);
  } catch (error: any) {
    const data = error?.response?.data;
    // 409（被任务引用）等由请求层已 toast；验证码取消/取码失败在这里补一条
    if (!data) message.error(getErrorMessage(error));
  }
}

async function statAssets() {
  const id = assetDevice.value;
  const paths = Array.from(selectedPaths.value);
  if (!id || !paths.length) {
    message.warning('请先勾选至少一个共享文件夹');
    return;
  }
  statRunning.value = true;
  try {
    const out: any = await synologyApi.assets(id, {
      max_files: 200_000,
      path: paths[0],
    });
    if (isApiError(out)) {
      message.error(getApiErrorText(out, '统计失败'));
      return;
    }
    quickResult.value =
      `${out.root}：${out.files} 个文件 / ${out.dirs} 个目录 / ${formatBytes(out.bytes || 0)}` +
      (out.unreadable ? ` · ${out.unreadable} 个目录无权限已跳过` : '') +
      (out.truncated ? ' · 已达枚举上限，实际文件更多' : '') +
      '（只读枚举，不下载文件体；增量判据为 size + mtime；仅统计首个勾选路径）';
  } catch {
    /* 请求层已提示 */
  } finally {
    statRunning.value = false;
  }
}

async function quickTask() {
  const id = assetDevice.value;
  const paths = Array.from(selectedPaths.value);
  if (!id) {
    message.warning('请先选择设备');
    return;
  }
  if (!paths.length) {
    message.warning('请勾选要保护的共享文件夹');
    return;
  }
  const payload = {
    biz_system: quickForm.biz.trim(),
    enabled: quickForm.enabled,
    excludes: splitByComma(quickForm.excludes),
    full_cron: quickForm.fullCron.trim() || '0 2 * * 0',
    incremental_minutes: Number(quickForm.incMin) || 60,
    name: quickForm.name.trim(),
    paths,
    retention_days: Number(quickForm.retention) || 30,
    run_now: quickForm.runNow,
    strategy: quickForm.strategy,
  };
  quickRunning.value = true;
  try {
    const out: any = await synologyApi.quickTask(id, payload);
    if (isApiError(out)) {
      message.error(getApiErrorText(out, '生成任务失败'));
      return;
    }
    quickResult.value =
      `已创建备份任务 ${out.id}（` +
      (out.strategy === 'mixed'
        ? `全量 ${out.full_cron} + 每 ${out.incremental_minutes} 分钟增量`
        : '仅全量') +
      `）：${(out.paths || []).join('、')}。` +
      `${out.note || ''}${out.run?.error ? ` · 立即执行失败：${out.run.error}` : ''}`;
    message.success('备份任务已生成');
    await loadTasks();
  } catch {
    /* 请求层已提示 */
  } finally {
    quickRunning.value = false;
  }
}

const scenarioStatus: Record<string, { color: string; label: string }> = {
  boundary: { color: 'warning', label: '明确边界' },
  implemented: { color: 'success', label: '已落地' },
  planned: { color: 'processing', label: '待立项/仅探测' },
};

onMounted(() => {
  quickForm.name = '';
  quickForm.biz = '';
  void refreshAll();
});
</script>

<template>
  <PageContainer
    subtitle="DSM 设备集中纳管 → 真实探活与能力发现 → 共享文件夹资产 → 一键生成全量 + 增量备份任务。只调用 DSM 自带 Web API，DSM 侧零安装、零 Agent；凭据集中在设备表（SM4 加密），备份任务按 ID 引用。"
    title="群晖 NAS 全面纳管"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button :loading="loading" @click="refreshAll">刷新</Button>
        <Button type="primary" @click="openDeviceModal()">纳管 DSM 设备</Button>
      </div>
    </template>

    <div class="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">已纳管设备</div>
        <div class="text-xl font-semibold">{{ devices.length }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">在线 / 探活通过</div>
        <div class="text-xl font-semibold">{{ onlineCount }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">共享文件夹（当前设备）</div>
        <div class="text-xl font-semibold">{{ shares.length }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">群晖备份任务</div>
        <div class="text-xl font-semibold">{{ tasks.length }}</div>
      </div>
    </div>

    <!-- 设备 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex items-center justify-between">
        <div class="font-medium">
          已纳管 DSM 设备
          <span class="ml-2 text-xs font-normal text-gray-500">
            探测状态与能力来自真实 DSM Web API，非公开接口只展示命中情况
          </span>
        </div>
        <Tag>{{ devices.length }}</Tag>
      </div>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="w-10 py-1 pr-2">#</th>
              <th class="py-1 pr-2">名称</th>
              <th class="py-1 pr-2">地址 / 协议</th>
              <th class="py-1 pr-2">DSM 版本 / 型号</th>
              <th class="py-1 pr-2">能力</th>
              <th class="py-1 pr-2">状态</th>
              <th class="py-1 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="loading">
              <td class="py-4 text-center text-gray-400" colspan="7">加载中…</td>
            </tr>
            <tr v-else-if="!devices.length">
              <td class="py-4 text-center text-gray-400" colspan="7">
                尚未纳管 DSM 设备，点右上角「纳管 DSM 设备」开始
              </td>
            </tr>
            <tr
              v-for="(d, i) in pagedDevices"
              :key="d.id"
              class="border-t border-gray-100 dark:border-gray-800"
            >
              <td class="py-2 pr-2">{{ (devPage - 1) * PAGE_SIZE + i + 1 }}</td>
              <td class="py-2 pr-2">
                <b>{{ d.name }}</b>
                <div v-if="d.remark" class="text-xs text-gray-500">{{ d.remark }}</div>
              </td>
              <td class="py-2 pr-2 text-xs">
                <code>{{ d.hostname }}:{{ d.port }}</code>
                <div class="text-gray-500">
                  {{ deviceProtocol(d) }}{{ boolVal(d.verify_ssl) ? ' · 校验证书' : '' }} ·
                  {{ d.username || '-' }}
                </div>
              </td>
              <td class="py-2 pr-2 text-xs">
                {{ [d.dsm_version, d.model].filter(Boolean).join(' / ') || '-' }}
              </td>
              <td class="max-w-60 py-2 pr-2">
                <Tag v-if="!deviceCaps(d).length" class="text-xs">未探测</Tag>
                <Tag v-for="c in deviceCaps(d)" :key="c.text" :color="c.color" class="mb-1">
                  {{ c.text }}
                </Tag>
              </td>
              <td class="py-2 pr-2 text-xs">
                <Tag :color="deviceStatus(d).color">{{ deviceStatus(d).label }}</Tag>
                <div v-if="d.last_error" class="truncate text-gray-500" :title="d.last_error">
                  {{ String(d.last_error).slice(0, 40) }}
                </div>
                <div v-if="d.last_check_at" class="text-gray-400">
                  {{ d.last_check_at.slice(0, 19).replace('T', ' ') }}
                </div>
              </td>
              <td class="whitespace-nowrap py-2 text-right">
                <Button :loading="deviceTesting" class="mr-1" size="small" @click="probe(String(d.id))">
                  探测
                </Button>
                <Button
                  class="mr-1"
                  size="small"
                  @click="
                    assetDevice = String(d.id);
                    selectedDeviceId = String(d.id);
                    loadShares(false);
                  "
                >
                  资产
                </Button>
                <Button class="mr-1" size="small" @click="openDeviceModal(d)">编辑</Button>
                <Button danger size="small" @click="removeDevice(d)">删除</Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="devices.length > PAGE_SIZE" class="mt-2 flex justify-end">
        <Pagination
          v-model:current="devPage"
          :page-size="PAGE_SIZE"
          :show-size-changer="false"
          :total="devices.length"
          size="small"
        />
      </div>
    </div>

    <!-- 资产 + 一键保护 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 font-medium">
        共享文件夹资产与一键保护
        <span class="ml-2 text-xs font-normal text-gray-500">
          SYNO.FileStation.List（官方公开 API）；勾选路径后生成全量 + 增量任务
        </span>
      </div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
        <div>
          <div class="mb-1 text-sm">选择设备</div>
          <Select
            v-model:value="assetDevice"
            class="w-full"
            placeholder="（请先纳管设备）"
            @change="onAssetDeviceChange"
          >
            <SelectOption v-for="d in devices" :key="d.id" :value="String(d.id)">
              {{ d.name }}（{{ d.hostname }}）
            </SelectOption>
          </Select>
          <div class="text-xs text-gray-500">切换设备会重新拉取共享文件夹清单</div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">
            共享文件夹
            <span class="text-xs text-gray-500">
              {{ sharesLoading ? '加载中…' : `${shares.length} 个 · 官方 FileStation API` }}
            </span>
          </div>
          <div class="max-h-56 overflow-auto rounded border border-gray-200 p-2 dark:border-gray-700">
            <div v-if="!shares.length && !sharesLoading" class="py-2 text-center text-xs text-gray-500">
              {{ assetDevice ? '该账号看不到任何共享文件夹，请检查 DSM 权限' : '请先选择设备并加载资产' }}
            </div>
            <div v-for="s in shares" :key="s.path" class="mb-1">
              <Checkbox
                :checked="selectedPaths.has(s.path)"
                @update:checked="(v: any) => toggleShare(s.path, Boolean(v))"
              >
                <code>{{ s.path }}</code>
                <span v-if="s.real_path" class="text-xs text-gray-500"> → {{ s.real_path }}</span>
                <span v-if="s.size" class="text-xs text-gray-500"> · {{ formatBytes(s.size) }}</span>
              </Checkbox>
            </div>
          </div>
          <div class="text-xs text-gray-500">
            勾选要保护的目录；路径为 DSM 内部绝对路径，备份按 size + mtime 做文件级增量。
          </div>
        </div>
      </div>
      <div class="my-3 border-t"></div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-sm">任务名称</div>
          <Input v-model:value="quickForm.name" placeholder="群晖-共享目录保护" />
        </div>
        <div>
          <div class="mb-1 text-sm">业务系统 *</div>
          <Input v-model:value="quickForm.biz" placeholder="默认取设备名称" />
        </div>
        <div>
          <div class="mb-1 text-sm">备份策略</div>
          <Select v-model:value="quickForm.strategy" class="w-full">
            <SelectOption value="mixed">全量 + 增量（组合策略，推荐）</SelectOption>
            <SelectOption value="full">仅全量</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">全量 cron</div>
          <Input v-model:value="quickForm.fullCron" />
          <div class="text-xs text-gray-500">默认每周日 02:00</div>
        </div>
        <div>
          <div class="mb-1 text-sm">增量间隔（分钟）</div>
          <InputNumber v-model:value="quickForm.incMin" :min="1" class="w-full" />
          <div class="text-xs text-gray-500">平台下限 60 秒（1 分钟）</div>
        </div>
        <div>
          <div class="mb-1 text-sm">保留天数</div>
          <InputNumber v-model:value="quickForm.retention" :min="1" class="w-full" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">排除规则</div>
          <Textarea
            v-model:value="quickForm.excludes"
            :rows="1"
            placeholder="逗号分隔，如 *.tmp, backup/@tmp（匹配文件名或 DSM 相对路径及其子目录）"
          />
          <div class="text-xs text-gray-500">命中规则的整棵子目录会被跳过，统计写入产物 manifest</div>
        </div>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-4">
        <Checkbox v-model:checked="quickForm.enabled">创建后启用调度</Checkbox>
        <Checkbox v-model:checked="quickForm.runNow">立即跑一次全量</Checkbox>
        <Button :loading="quickRunning" type="primary" @click="quickTask">
          一键生成备份任务
        </Button>
        <Button :loading="statRunning" @click="statAssets">递归统计选中目录</Button>
      </div>
      <div v-if="quickResult" class="mt-2 rounded border border-gray-200 p-2 text-sm dark:border-gray-700">
        {{ quickResult }}
      </div>
    </div>

    <!-- 任务 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 font-medium">
        群晖备份任务
        <span class="ml-2 text-xs font-normal text-gray-500">
          结果统一在
          <a class="text-primary underline" href="/records?type=nas" @click.prevent="router.push({ path: '/records', query: { type: 'nas' } })">
            「备份记录」
          </a>
          页按类型查看与恢复
        </span>
      </div>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="w-10 py-1 pr-2">#</th>
              <th class="py-1 pr-2">任务</th>
              <th class="py-1 pr-2">业务系统</th>
              <th class="py-1 pr-2">保护路径</th>
              <th class="py-1 pr-2">策略</th>
              <th class="py-1 pr-2">状态</th>
              <th class="py-1 pr-2">最近运行</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="!tasks.length">
              <td class="py-4 text-center text-gray-400" colspan="7">
                尚无群晖备份任务，在上方勾选共享文件夹后一键生成
              </td>
            </tr>
            <tr v-for="(t, i) in pagedTasks" :key="t.id" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-2 pr-2">{{ (taskPage - 1) * PAGE_SIZE + i + 1 }}</td>
              <td class="py-2 pr-2">
                <a
                  class="text-primary font-bold underline"
                  href="/tasks"
                  @click.prevent="router.push({ path: '/tasks', query: { focus: t.id } })"
                >
                  {{ t.name }}
                </a>
                <div class="text-xs text-gray-500">任务 ID {{ t.id }}</div>
              </td>
              <td class="py-2 pr-2">{{ t.biz_system || '-' }}</td>
              <td class="py-2 pr-2 text-xs"><code>{{ (t.paths || []).join('、') || '-' }}</code></td>
              <td class="py-2 pr-2">
                <Tag :color="t.mixed_backup ? 'processing' : 'default'">
                  {{ t.mixed_backup ? '全量+增量' : '仅全量' }}
                </Tag>
                <Tag v-if="!t.enabled" color="warning">已停用</Tag>
              </td>
              <td class="py-2 pr-2">
                <Tag :color="statusColor(t.last_status || 'never')">
                  {{ statusLabel(t.last_status || 'never') }}
                </Tag>
              </td>
              <td class="py-2 pr-2 text-xs">
                {{ t.last_run_at ? String(t.last_run_at).slice(0, 19).replace('T', ' ') : '-' }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="tasks.length > PAGE_SIZE" class="mt-2 flex justify-end">
        <Pagination
          v-model:current="taskPage"
          :page-size="PAGE_SIZE"
          :show-size-changer="false"
          :total="tasks.length"
          size="small"
        />
      </div>
    </div>

    <!-- 场景矩阵 -->
    <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 font-medium">
        场景矩阵与能力边界
        <span class="ml-2 text-xs font-normal text-gray-500">
          iSCSI / SAN Manager / Initiator / 集群红线 / 文件协议差异 / 交付信息模板
        </span>
      </div>
      <div class="grid grid-cols-1 gap-2 md:grid-cols-2">
        <div
          v-for="s in scenarios.channels || []"
          :key="s.id"
          class="rounded border border-gray-200 p-2 text-sm dark:border-gray-700"
        >
          <div class="mb-1 flex items-start justify-between gap-2">
            <b>{{ s.id }} · {{ s.name }}</b>
            <Tag :color="scenarioStatus[s.status]?.color || 'default'">
              {{ scenarioStatus[s.status]?.label || s.status }}
            </Tag>
          </div>
          <div class="text-xs text-gray-500">{{ s.kind }}</div>
          <div class="mt-1 text-xs">{{ s.summary }}</div>
          <ul class="mt-1 list-inside list-disc text-xs text-gray-500">
            <li v-for="(n, i) in s.notes || []" :key="i">{{ n }}</li>
          </ul>
        </div>
      </div>
      <div v-if="!scenarios.channels?.length" class="text-xs text-gray-500">加载中…</div>
      <div v-if="scenarios.delivery_template?.length" class="mt-3">
        <div class="mb-1 text-sm font-medium">iSCSI / SAN 交付信息模板</div>
        <div class="rounded border border-gray-200 p-2 text-xs dark:border-gray-700">
          <div v-for="(x, i) in scenarios.delivery_template" :key="i">{{ x }}</div>
        </div>
      </div>
      <Alert v-if="scenarios.note" class="mt-3" :message="scenarios.note" type="info" />
    </div>

    <!-- 设备表单 -->
    <Modal
      v-model:open="deviceModalOpen"
      :confirm-loading="deviceSaving"
      :title="deviceForm.id ? `编辑 DSM 设备 ${deviceForm.id}` : '纳管 DSM 设备'"
      cancel-text="取消"
      ok-text="保存"
      width="760px"
      @ok="saveDevice"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">设备名称 *</div>
          <Input v-model:value="deviceForm.name" placeholder="如：机房 A - DS3622xs+" />
        </div>
        <div>
          <div class="mb-1 text-sm">DSM 地址 *</div>
          <Input v-model:value="deviceForm.hostname" placeholder="192.168.1.10 或 nas.example.com" />
          <div class="text-xs text-gray-500">只填 IP / 域名，不要带 http://</div>
        </div>
        <div>
          <div class="mb-1 text-sm">端口</div>
          <InputNumber v-model:value="deviceForm.port" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">超时（秒）</div>
          <InputNumber v-model:value="deviceForm.timeout" class="w-full" />
        </div>
        <div class="flex flex-col justify-center gap-1">
          <div class="flex items-center gap-2 text-sm">
            <Switch v-model:checked="deviceForm.secure" />
            <span>使用 HTTPS（端口通常为 5001）</span>
          </div>
          <div class="flex items-center gap-2 text-sm">
            <Switch v-model:checked="deviceForm.verifySsl" />
            <span>校验证书（自签名环境请留空）</span>
          </div>
        </div>
        <div class="md:col-span-1"></div>
        <div>
          <div class="mb-1 text-sm">DSM 账号 *</div>
          <Input v-model:value="deviceForm.username" placeholder="建议专用最小权限账号" />
          <div class="text-xs text-gray-500">不要用默认 admin；自动化任务请用未开启 2FA 的专用账号</div>
        </div>
        <div>
          <div class="mb-1 text-sm">密码</div>
          <Input
            v-model:value="deviceForm.password"
            autocomplete="new-password"
            placeholder="编辑时留空表示不修改"
            type="password"
          />
          <div class="text-xs text-gray-500">SM4-GCM 加密入库，列表/详情不回显</div>
        </div>
        <div>
          <div class="mb-1 text-sm">两步验证码（仅本次探测用）</div>
          <Input v-model:value="deviceForm.otp" placeholder="OTP 不落库" />
          <div class="text-xs text-gray-500">一次性验证码，绝不写入数据库</div>
        </div>
        <div>
          <div class="mb-1 text-sm">备注</div>
          <Input v-model:value="deviceForm.remark" placeholder="机型 / 用途 / 责任人" />
        </div>
        <div class="md:col-span-2">
          <Checkbox v-model:checked="deviceForm.enabled">启用该设备</Checkbox>
        </div>
      </div>
      <Alert
        class="mt-3"
        message="能力边界：FileStation 为官方公开 API；Storage / Snapshot / SAN Manager 属非公开接口，仅如实展示命中情况，不调用、不承诺可编排。SAN Manager 输出的是裸 LUN，平台不直接读裸块、不做块级增量/CBT；iSCSI 场景请纳管挂载 LUN 的业务主机并备份其挂载点。"
        type="info"
      />
      <div class="mt-3">
        <Button :loading="deviceTesting" @click="testFromForm">先测试连接</Button>
      </div>
    </Modal>

    <!-- 探测结果 -->
    <Modal v-model:open="probeOpen" :footer="null" title="DSM 探测结果" width="720px">
      <table class="w-full text-sm">
        <tbody>
          <tr class="border-b border-gray-100 dark:border-gray-800">
            <th class="w-40 py-1 pr-2 text-left font-medium">结论</th>
            <td class="py-1">
              <Tag :color="probeData.ok ? 'success' : 'error'">
                {{ probeData.ok ? '探活通过' : '失败' }}
              </Tag>
            </td>
          </tr>
          <tr class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">目标</th>
            <td class="py-1">{{ probeData.host || '-' }}:{{ probeData.port || '-' }} {{ probeData.secure ? '(HTTPS)' : '(HTTP)' }}</td>
          </tr>
          <tr class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">DSM 版本 / 型号</th>
            <td class="py-1">{{ [probeData.dsm_version, probeData.model].filter(Boolean).join(' / ') || '-' }}</td>
          </tr>
          <tr class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">发现 API 数</th>
            <td class="py-1">{{ probeData.api_count ?? '-' }}</td>
          </tr>
          <tr class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">官方公开 API</th>
            <td class="py-1">
              <code v-for="x in probeData.public_apis || []" :key="x" class="mr-2">{{ x }}</code>
              <span v-if="!(probeData.public_apis || []).length">-</span>
            </td>
          </tr>
          <tr class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">非公开命中</th>
            <td class="py-1">
              <Tag v-for="x in probeData.unofficial || []" :key="x" color="warning">{{ x }}</Tag>
              <span v-if="!(probeData.unofficial || []).length">无</span>
            </td>
          </tr>
          <tr class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">共享文件夹</th>
            <td class="py-1">
              {{ probeData.share_count ?? '-' }}
              <span v-if="(probeData.shares || []).length">
                （{{ (probeData.shares || []).slice(0, 8).join('、') }}）
              </span>
            </td>
          </tr>
          <tr v-if="probeData.error" class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">错误</th>
            <td class="py-1 text-red-600">
              {{ probeData.error }}{{ probeData.error_code ? ` · code=${probeData.error_code}` : '' }}
            </td>
          </tr>
          <tr v-if="probeData.note" class="border-b border-gray-100 dark:border-gray-800">
            <th class="py-1 pr-2 text-left font-medium">边界说明</th>
            <td class="py-1 text-gray-500">{{ probeData.note }}</td>
          </tr>
          <tr v-if="probeData.warning">
            <th class="py-1 pr-2 text-left font-medium">提示</th>
            <td class="py-1 text-amber-600">{{ probeData.warning }}</td>
          </tr>
        </tbody>
      </table>
      <Alert
        class="mt-3"
        message="探测走的是真实 DSM Web API。「非公开命中」只表示 API 名称出现在能力发现结果里，平台未调用、不承诺可用；SAN Manager 裸 LUN 不做块级备份。"
        type="info"
      />
    </Modal>
  </PageContainer>
</template>
