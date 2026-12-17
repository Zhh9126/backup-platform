<script lang="ts" setup>
/**
 * 卷级持续保护（旧 /volume_cdp）：周期快照（CDC 差分）与 IO 级（dm-thin）两种模式。
 * RPO = 捕获周期；恢复统一输出新文件，不覆盖正在使用的卷，恢复后校验 SHA-256；恢复走验证码闸门。
 */
import { onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  message,
  Modal,
  Select,
  SelectOption,
  Tag,
} from 'ant-design-vue';

import { volumeCdpApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import {
  formatBytes,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { confirmAction, withVerifyCode } from '../shared/utils';

defineOptions({ name: 'AidbmVolumeCdpPage' });

const loading = ref(false);
const volumes = ref<any[]>([]);
const hosts = ref<any[]>([]);
const currentVid = ref<null | number>(null);
const points = ref<any[]>([]);
const pointsLoading = ref(false);
const actionBusy = ref('');

// 新增保护卷
const createOpen = ref(false);
const preflightBlocked = ref(false);
const preflightResult = ref('');
const preflightOk = ref(false);
const submitting = ref(false);
const form = reactive({
  captureMode: 'cdc',
  host: '',
  intervalSec: 60,
  keepPoints: 48,
  name: '',
  snapshot: 'auto',
  source: '',
  storeRoot: '',
});

// 日志
const logOpen = ref(false);
const logLoading = ref(false);
const logData = reactive({
  capturing: false,
  lastError: '',
  logPath: '',
  status: '',
  text: '',
});
const logVid = ref<null | number>(null);

// 恢复
const restoreOpen = ref(false);
const restoreBusy = ref(false);
const restoreForm = reactive({
  at: '',
  pointId: '',
  target: '',
  verify: true,
});

let autoTimer: ReturnType<typeof setTimeout> | null = null;
const capTimers = new Map<number, ReturnType<typeof setInterval>>();

function statusInfo(v: any): { color: string; label: string; spinner?: boolean } {
  if (v.capturing) return { color: 'processing', label: '捕获中', spinner: true };
  if (v.running && v.status === 'error') return { color: 'error', label: '捕获异常' };
  if (v.running) return { color: 'success', label: '持续捕获中' };
  if (v.status === 'running') return { color: 'warning', label: '未在运行' };
  if (v.status === 'error') return { color: 'error', label: '捕获异常' };
  return { color: 'default', label: '已停止' };
}

async function loadHosts() {
  try {
    const res: any = await volumeCdpApi.hosts();
    hosts.value = Array.isArray(res) ? res : Array.isArray(res?.items) ? res.items : [];
  } catch {
    hosts.value = [];
  }
}

async function loadVolumes() {
  if (autoTimer) {
    clearTimeout(autoTimer);
    autoTimer = null;
  }
  try {
    const res: any = await volumeCdpApi.list();
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '加载保护卷失败'));
      return;
    }
    volumes.value = Array.isArray(res?.items) ? res.items : [];
    if (volumes.value.some((v) => v.capturing)) {
      autoTimer = setTimeout(() => {
        void loadVolumes();
      }, 3000);
    }
  } catch {
    /* 请求层已提示 */
  }
}

async function refreshAll() {
  loading.value = true;
  try {
    await loadVolumes();
  } finally {
    loading.value = false;
  }
}

function resetPreflight() {
  preflightBlocked.value = false;
  preflightResult.value = '';
  preflightOk.value = false;
}

async function openCreate() {
  form.name = '';
  form.host = '';
  form.source = '';
  form.captureMode = 'cdc';
  form.snapshot = 'auto';
  form.intervalSec = 60;
  form.keepPoints = 48;
  form.storeRoot = '';
  resetPreflight();
  await loadHosts();
  createOpen.value = true;
}

function onModeChange() {
  resetPreflight();
  if (form.captureMode === 'io_thin') {
    if (Number(form.intervalSec) < 1) form.intervalSec = 1;
    form.snapshot = 'auto';
  } else if (Number(form.intervalSec) < 5) {
    form.intervalSec = 5;
  }
}

async function preflight() {
  if (!form.source.trim()) {
    preflightResult.value = '请先填写卷路径';
    preflightOk.value = false;
    return;
  }
  preflightResult.value = '正在探测目标主机…';
  try {
    const r: any = await volumeCdpApi.preflight({
      capture_mode: form.captureMode,
      host: form.host,
      snapshot_mode: form.snapshot,
      source: form.source.trim(),
    });
    if (isApiError(r) || !r?.ok) {
      preflightBlocked.value = true;
      preflightOk.value = false;
      preflightResult.value =
        r?.error || r?.blocking_reason || r?.plan || '预检不通过：该捕获模式在当前卷上不可用';
      return;
    }
    preflightBlocked.value = false;
    preflightOk.value = true;
    const p = r.probe || {};
    const snap = p.snapshot || {};
    const lines: string[] = [];
    lines.push(`卷：${p.path || '-'}（${p.kind || '-'}，${p.size_human || '-'}）`);
    lines.push(`文件系统：${p.fs_type || '-'}`);
    lines.push(`快照方案：${r.plan || '-'}`);
    lines.push(`首轮传输：${r.first_push_human || '-'}（之后仅传变化块）`);
    if (snap.method && snap.method !== 'none') {
      lines.push(
        snap.method === 'lvm' || snap.method === 'thin'
          ? `快照空间：VG 空闲 ${snap.free_mb || 0} MB / 需要 ${snap.need_mb || 0} MB`
          : '快照空间：零预分配（写时复制）',
      );
    }
    for (const w of r.warnings || []) lines.push(`⚠ ${w}`);
    if (r.big_volume) {
      lines.push('卷较大：首轮需完整传输一次，建议先评估带宽或错峰。');
    }
    preflightResult.value = lines.join('\n');
  } catch (error: any) {
    preflightBlocked.value = true;
    preflightOk.value = false;
    const data = error?.response?.data;
    preflightResult.value = `预检失败：${data?.error || getErrorMessage(error)}`;
  }
}

async function submitCreate() {
  if (!form.source.trim()) {
    message.warning('请填写卷路径');
    return;
  }
  if (preflightBlocked.value) {
    message.warning('预检未通过：当前捕获模式在该卷上不可用，请改「周期快照（CDC）」后重新预检');
    return;
  }
  const body: Record<string, any> = {
    capture_mode: form.captureMode,
    host: form.host,
    interval_sec: Number(form.intervalSec) || 60,
    keep_points: Number(form.keepPoints) || 48,
    name: form.name.trim(),
    snapshot_mode: form.snapshot,
    source: form.source.trim(),
    store_root: form.storeRoot.trim(),
  };
  if (form.captureMode === 'io_thin') {
    body.interval_sec = Math.max(1, Number(body.interval_sec) || 1);
  }
  submitting.value = true;
  try {
    const r: any = await volumeCdpApi.create(body);
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '添加保护卷失败'));
      return;
    }
    const vol = r?.volume || {};
    createOpen.value = false;
    message.success(`已添加保护卷${vol.name ? `：${vol.name}` : ''}`);
    await loadVolumes();
    if (vol.id) {
      try {
        await volumeCdpApi.start(vol.id);
      } catch {
        /* 失败在下一次刷新可见 */
      }
      await loadVolumes();
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    submitting.value = false;
  }
}

function pollCapture(vid: number) {
  if (capTimers.has(vid)) return;
  const timer = setInterval(async () => {
    try {
      const r: any = await volumeCdpApi.detail(vid);
      const v = r?.volume || {};
      await loadVolumes();
      if (v.capturing) return;
      clearInterval(timer);
      capTimers.delete(vid);
      if (v.last_error) {
        message.error(
          `捕获失败：${String(v.last_error).slice(0, 200)}（点该行「日志」查看完整原因）`,
        );
      } else {
        message.success('恢复点已生成');
      }
      if (currentVid.value === vid) void loadPoints(vid);
    } catch {
      /* 轮询失败下一轮再试 */
    }
  }, 2000);
  capTimers.set(vid, timer);
}

async function action(row: any, act: 'capture' | 'start' | 'stop') {
  actionBusy.value = `${row.id}-${act}`;
  try {
    const r: any = await volumeCdpApi[act](row.id);
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '操作失败'));
    } else if (act === 'capture') {
      if (r?.accepted === false) {
        message.warning(r.message || '该卷正在捕获中');
      } else if (r?.accepted) {
        message.success(r.message || '已开始捕获（后台执行）');
        await loadVolumes();
        pollCapture(row.id);
      } else {
        message.success(
          `已生成恢复点 序号 ${r?.seq ?? ''}（变化块 ${r?.changed_blocks ?? 0} / 新增块 ${r?.new_blocks ?? 0}）${r?.note ? `；${r.note}` : ''}`,
        );
        if (currentVid.value === row.id) void loadPoints(row.id);
      }
    } else {
      message.success(r?.message || '操作完成');
    }
  } catch (error: any) {
    const data = error?.response?.data;
    message.error(data?.detail || data?.error || getErrorMessage(error));
  } finally {
    actionBusy.value = '';
    await loadVolumes();
  }
}

async function showLog(row: any) {
  logVid.value = row.id;
  logOpen.value = true;
  logLoading.value = true;
  logData.text = '加载中…';
  logData.lastError = '';
  logData.logPath = '';
  logData.status = '';
  logData.capturing = false;
  try {
    const r: any = await volumeCdpApi.log(row.id);
    logData.text = r?.text || '暂无日志';
    logData.logPath = r?.log_path || '';
    logData.status = r?.status || '-';
    logData.capturing = Boolean(r?.capturing);
    logData.lastError = r?.last_error || '';
  } catch (error) {
    logData.text = `加载日志失败：${getErrorMessage(error)}`;
  } finally {
    logLoading.value = false;
  }
}

function captureFromLog() {
  const vid = logVid.value;
  logOpen.value = false;
  if (vid) {
    const row = volumes.value.find((v) => Number(v.id) === Number(vid));
    if (row) void action(row, 'capture');
  }
}

async function loadPoints(vid: number | string) {
  const id = Number(vid);
  if (!id) return;
  currentVid.value = id;
  pointsLoading.value = true;
  try {
    const r: any = await volumeCdpApi.points(id, 200);
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '加载恢复点失败'));
      points.value = [];
    } else {
      points.value = Array.isArray(r?.points) ? r.points : [];
    }
  } finally {
    pointsLoading.value = false;
  }
}

function openRestore(vid: number | string, pointId?: number, at?: string) {
  const id = Number(vid || currentVid.value || 0);
  if (!id) {
    message.warning('请先选择保护卷');
    return;
  }
  currentVid.value = id;
  restoreForm.pointId = pointId ? String(pointId) : '';
  restoreForm.at = at ? String(at).replace(' ', 'T') : '';
  restoreForm.target = '';
  restoreForm.verify = true;
  restoreOpen.value = true;
}

async function submitRestore() {
  const vid = currentVid.value;
  if (!vid) {
    message.warning('请先选择保护卷');
    return;
  }
  const body: Record<string, any> = {
    at: (restoreForm.at || '').replace('T', ' '),
    point_id: Number(restoreForm.pointId || 0),
    target_path: restoreForm.target.trim(),
    verify: restoreForm.verify,
  };
  restoreBusy.value = true;
  try {
    const r: any = await withVerifyCode((code) =>
      volumeCdpApi.restore(vid, { ...body, ...(code ? { verify_code: code } : {}) }),
    );
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '恢复失败'));
      return;
    }
    restoreOpen.value = false;
    message.success(
      `已恢复到恢复点 序号 ${r?.seq ?? ''}：${r?.target ?? ''}（${formatBytes(r?.bytes || 0)}${r?.sha256_match ? '，SHA-256 校验通过' : ''}）`,
    );
    await loadPoints(vid);
  } catch (error: any) {
    const data = error?.response?.data;
    message.error(data?.error || getErrorMessage(error));
  } finally {
    restoreBusy.value = false;
  }
}

async function removeVolume(row: any) {
  const ok = await confirmAction({
    content:
      '只删除台账与恢复点记录，已入库的块由内容寻址库回收（可在存储页执行 GC）。',
    danger: true,
    title: `确认删除保护卷${row.name ? `「${row.name}」` : ''}？`,
  });
  if (!ok) return;
  try {
    await volumeCdpApi.remove(row.id);
    message.success('已删除');
    if (currentVid.value === Number(row.id)) {
      currentVid.value = null;
      points.value = [];
    }
    await loadVolumes();
  } catch (error) {
    message.error(getErrorMessage(error));
  }
}

onMounted(() => {
  void refreshAll();
});

onUnmounted(() => {
  if (autoTimer) clearTimeout(autoTimer);
  for (const timer of capTimers.values()) clearInterval(timer);
  capTimers.clear();
});
</script>

<template>
  <PageContainer
    subtitle="整卷（块设备 / 磁盘镜像）按周期持续捕获，恢复到任意时间点；只存变化块"
    title="卷级持续保护"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button type="primary" @click="openCreate">添加保护卷</Button>
        <Button :loading="loading" @click="refreshAll">刷新</Button>
      </div>
    </template>

    <Alert class="mb-3" type="warning">
      <template #message>
        <div class="text-sm leading-6">
          <div>
            <b>周期快照（CDC 差分）</b>：每周期读一遍整卷，按内容分块只存变化块（跨恢复点天然去重），RPO = 周期（最小 5 秒，默认 60 秒）。任何块设备/镜像文件可用，无内核依赖。
          </div>
          <div class="mt-1">
            <b>IO 级（dm-thin 快照 + 块差异）</b>：每周期只建一个 thin 快照，用 thin_delta 精确取出两个快照之间变化的块并只传这些块，RPO 可到 1 秒。依赖被保护主机已装 Agent（或纳管 SSH，root 执行 lvm2）、被保护卷为 thin LV、主机装有 thin-provisioning-tools。
          </div>
          <div class="mt-1">
            两种模式都不捕获「周期内被覆盖的历史」；恢复统一输出到新文件，不会就地覆盖正在使用的卷，恢复后自动校验 SHA-256。
          </div>
        </div>
      </template>
    </Alert>

    <div class="overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="border-b border-gray-200 text-left text-gray-500 dark:border-gray-700">
            <th class="py-2 pr-3 font-medium">#</th>
            <th class="py-2 pr-3 font-medium">名称</th>
            <th class="py-2 pr-3 font-medium">卷 / 镜像</th>
            <th class="py-2 pr-3 font-medium">周期</th>
            <th class="py-2 pr-3 font-medium">保留点</th>
            <th class="py-2 pr-3 font-medium">恢复点</th>
            <th class="py-2 pr-3 font-medium">最近恢复点</th>
            <th class="py-2 pr-3 font-medium">状态</th>
            <th class="py-2 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading">
            <td class="py-6 text-center text-gray-400" colspan="9">加载中…</td>
          </tr>
          <tr v-else-if="!volumes.length">
            <td class="py-6 text-center text-gray-400" colspan="9">
              暂无保护卷：点击右上角「添加保护卷」选择要持续保护的整卷或磁盘镜像
            </td>
          </tr>
          <tr
            v-for="(v, i) in volumes"
            :key="v.id"
            class="border-b border-gray-100 dark:border-gray-800"
          >
            <td class="py-2 pr-3">{{ i + 1 }}</td>
            <td class="py-2 pr-3">{{ v.name }}</td>
            <td class="py-2 pr-3 text-xs"><code>{{ v.source }}</code></td>
            <td class="py-2 pr-3">{{ v.interval_sec }}s</td>
            <td class="py-2 pr-3">{{ v.keep_points }}</td>
            <td class="py-2 pr-3">{{ v.points || 0 }}</td>
            <td class="py-2 pr-3 text-xs">{{ formatDateTime(v.last_point_at) }}</td>
            <td class="py-2 pr-3">
              <Tag :color="statusInfo(v).color" :title="v.last_message || ''">
                {{ statusInfo(v).label }}
              </Tag>
              <div v-if="v.last_error" class="mt-1 max-w-56 truncate text-xs text-red-600" :title="v.last_error">
                {{ String(v.last_error).slice(0, 120) }}
              </div>
              <div v-else-if="v.capturing && v.last_message" class="mt-1 text-xs text-gray-500">
                {{ v.last_message }}
              </div>
            </td>
            <td class="whitespace-nowrap py-2 text-right">
              <Button
                v-if="v.running"
                :loading="actionBusy === `${v.id}-stop`"
                class="mr-1"
                size="small"
                @click="action(v, 'stop')"
              >
                停止
              </Button>
              <Button
                v-else
                :loading="actionBusy === `${v.id}-start`"
                class="mr-1"
                size="small"
                @click="action(v, 'start')"
              >
                开始
              </Button>
              <Button
                :loading="actionBusy === `${v.id}-capture`"
                class="mr-1"
                size="small"
                @click="action(v, 'capture')"
              >
                抓点
              </Button>
              <Button class="mr-1" size="small" @click="showLog(v)">日志</Button>
              <Button class="mr-1" size="small" @click="loadPoints(v.id)">恢复点</Button>
              <Button danger size="small" @click="removeVolume(v)">删除</Button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="currentVid" class="mt-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div class="font-medium">
          恢复点时间轴 <span class="text-xs text-gray-500">#{{ currentVid }}</span>
        </div>
        <div class="flex flex-wrap gap-2">
          <Button @click="loadPoints(currentVid)">刷新</Button>
          <Button type="primary" @click="openRestore(currentVid, 0, '')">
            恢复到任意时间点
          </Button>
        </div>
      </div>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-3">恢复点</th>
              <th class="py-1 pr-3">捕获时间</th>
              <th class="py-1 pr-3">卷大小</th>
              <th class="py-1 pr-3">变化块</th>
              <th class="py-1 pr-3">新增块</th>
              <th class="py-1 pr-3">耗时</th>
              <th class="py-1 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="pointsLoading">
              <td class="py-4 text-center text-gray-400" colspan="7">加载中…</td>
            </tr>
            <tr v-else-if="!points.length">
              <td class="py-4 text-center text-gray-400" colspan="7">
                暂无恢复点：启动持续捕获或点击「立即抓一个恢复点」
              </td>
            </tr>
            <tr v-for="p in points" :key="p.id" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-1 pr-3">
                {{ p.seq }}
                <div v-if="p.message" class="text-xs text-amber-600">{{ p.message }}</div>
              </td>
              <td class="py-1 pr-3 text-xs">{{ formatDateTime(p.captured_at) }}</td>
              <td class="py-1 pr-3">{{ formatBytes(p.size_bytes || 0) }}</td>
              <td class="py-1 pr-3">{{ p.changed_blocks || 0 }}</td>
              <td class="py-1 pr-3">{{ p.new_blocks || 0 }}</td>
              <td class="py-1 pr-3">{{ p.elapsed_sec || 0 }}s</td>
              <td class="py-1 text-right">
                <Button size="small" @click="openRestore(currentVid, p.id, p.captured_at)">
                  恢复到此刻
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 添加保护卷 -->
    <Modal
      v-model:open="createOpen"
      :confirm-loading="submitting"
      ok-text="添加并开始保护"
      cancel-text="取消"
      title="添加保护卷"
      width="720px"
      @ok="submitCreate"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">名称</div>
          <Input v-model:value="form.name" placeholder="如：数据盘 /data 卷" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">被保护主机 *</div>
          <Select v-model:value="form.host" class="w-full">
            <SelectOption value="">平台本机（仅保护平台自己的卷）</SelectOption>
            <SelectOption v-for="h in hosts" :key="h.host_key" :value="h.host_key">
              {{ h.name || h.host_key }}（{{ h.hostname }}:{{ h.port || 22 }}）
            </SelectOption>
          </Select>
          <div class="text-xs text-gray-500">
            选择纳管主机即可保护其他机器的卷：平台经 SSH 读取（零客户端安装），LVM 逻辑卷会先建只读快照再读。
          </div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">卷路径 *</div>
          <Input v-model:value="form.source" placeholder="/dev/loop0 或 /data/disk.img" />
          <div class="text-xs text-gray-500">
            块设备（/dev/sdX、/dev/loopN、LVM 逻辑卷）或磁盘镜像文件；路径按被保护主机的视角填写。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">捕获模式</div>
          <Select v-model:value="form.captureMode" class="w-full" @change="onModeChange">
            <SelectOption value="cdc">周期快照（CDC 差分）—— RPO = 周期，最小 5 秒</SelectOption>
            <SelectOption value="io_thin">IO 级（dm-thin 快照 + 块差异）—— RPO 最小 1 秒</SelectOption>
          </Select>
          <div class="text-xs text-gray-500">
            {{
              form.captureMode === 'io_thin'
                ? '检测项：thin LV + thin_delta 可用性 + 池空间；不满足会在注册时直接报错（不会静默降级）。'
                : 'IO 级要求：被保护卷为 thin LV、主机已装 Agent/SSH（root）与 thin-provisioning-tools。'
            }}
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">快照方式（仅周期快照模式生效）</div>
          <Select
            v-model:value="form.snapshot"
            :disabled="form.captureMode === 'io_thin'"
            class="w-full"
          >
            <SelectOption value="auto">自动（LVM 逻辑卷先建只读快照，其它直读）</SelectOption>
            <SelectOption value="none">不建快照（直读原设备，写入期间可能非原子）</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">捕获周期（秒）</div>
          <InputNumber
            v-model:value="form.intervalSec"
            :min="form.captureMode === 'io_thin' ? 1 : 5"
            class="w-full"
          />
          <div class="text-xs text-gray-500">
            {{ form.captureMode === 'io_thin' ? 'IO 级模式周期可到 1 秒。' : '最小值 5，RPO 即该周期。' }}
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">保留恢复点数</div>
          <InputNumber v-model:value="form.keepPoints" :min="2" class="w-full" />
          <div class="text-xs text-gray-500">超出后自动丢弃最旧恢复点。</div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">存储根目录（可选）</div>
          <Input v-model:value="form.storeRoot" placeholder="留空 = 备份根目录/cdpstore" />
        </div>
      </div>

      <div class="mt-3">
        <div class="mb-2 flex items-center gap-2">
          <Button size="small" @click="preflight">预检</Button>
          <span class="text-xs text-gray-500">
            注册前先确认：卷多大、快照能不能建、首轮要传多少。
          </span>
        </div>
        <Alert
          v-if="preflightResult"
          :message="preflightResult"
          :type="preflightOk ? 'success' : 'warning'"
          show-icon
        />
      </div>
    </Modal>

    <!-- 捕获详细日志 -->
    <Modal
      v-model:open="logOpen"
      :footer="null"
      title="捕获详细日志"
      width="760px"
    >
      <div class="mb-2 text-xs text-gray-500">
        {{ logData.logPath ? `日志文件：${logData.logPath} · ` : '' }}状态：{{ logData.status || '-' }}
        {{ logData.capturing ? ' · 正在捕获' : '' }}
      </div>
      <Alert
        v-if="logData.lastError"
        :message="`最近一次失败原因：${logData.lastError}`"
        class="mb-2"
        show-icon
        type="error"
      />
      <pre
        class="max-h-[60vh] overflow-auto rounded border border-gray-200 p-2 text-xs whitespace-pre-wrap dark:border-gray-700"
      >{{ logLoading ? '加载中…' : logData.text }}</pre>
      <div class="mt-3 text-right">
        <Button :loading="false" type="primary" @click="captureFromLog">重新捕获</Button>
      </div>
    </Modal>

    <!-- 恢复到任意时间点 -->
    <Modal
      v-model:open="restoreOpen"
      :confirm-loading="restoreBusy"
      ok-text="开始恢复"
      cancel-text="取消"
      title="恢复到任意时间点"
      width="600px"
      @ok="submitRestore"
    >
      <Alert
        class="mb-3"
        message="恢复会把该时间点（或之前最近一个）恢复点重组为新文件，不会覆盖正在使用的卷；恢复后自动校验 SHA-256。"
        show-icon
        type="info"
      />
      <div class="mb-3">
        <div class="mb-1 text-sm">恢复到时间点</div>
        <input
          v-model="restoreForm.at"
          class="w-full rounded border border-gray-300 px-2 py-1 text-sm dark:border-gray-600 dark:bg-transparent"
          step="1"
          type="datetime-local"
        />
        <div class="text-xs text-gray-500">留空则取最新恢复点；早于所有恢复点则取最早一个。</div>
      </div>
      <div class="mb-3">
        <div class="mb-1 text-sm">指定恢复点（可选，优先于时间点）</div>
        <Input v-model:value="restoreForm.pointId" placeholder="恢复点编号，如 12" />
      </div>
      <div class="mb-3">
        <div class="mb-1 text-sm">输出文件路径（可选）</div>
        <Input
          v-model:value="restoreForm.target"
          placeholder="留空 = 备份根目录/cdp_restore/源名_编号.img"
        />
      </div>
      <Checkbox v-model:checked="restoreForm.verify">恢复后校验 SHA-256（推荐）</Checkbox>
    </Modal>
  </PageContainer>
</template>
