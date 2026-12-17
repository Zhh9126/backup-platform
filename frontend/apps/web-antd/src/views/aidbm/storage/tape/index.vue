<script lang="ts" setup>
/**
 * 磁带库与介质管理（旧 /tape）：设备识别 → 机械手 → 介质台账 → 写入目录与写后校验。
 * 真实硬件不可用时如实显示，不仿真设备。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';

import {
  Alert,
  Button,
  InputNumber,
  Select,
  SelectOption,
  Tag,
} from 'ant-design-vue';

import { storageApi, tapeApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import { asList, formatBytes, formatDateTime, getErrorMessage } from '#/utils/aidbm';

import { confirmAction, promptAction } from '../shared/utils';

defineOptions({ name: 'AidbmTapePage' });

const loading = ref(false);
const devices = ref<Record<string, any>>({});
const summary = ref<Record<string, any>>({});
const targets = ref<any[]>([]);
const targetId = ref<number | string>('');
const library = ref<Record<string, any> | null>(null);
const libraryError = ref('');
const media = ref<any[]>([]);
const jobs = ref<any[]>([]);
const slot = ref<number>(0);
const drive = ref<number>(0);
const notice = ref<{ text: string; type: 'error' | 'success' | 'warning' } | null>(null);
const busy = ref('');

let noticeTimer: ReturnType<typeof setTimeout> | null = null;

const TAPE_STATES: Record<string, { color: string; label: string }> = {
  in_drive: { color: 'processing', label: '驱动器中' },
  in_library: { color: 'success', label: '在库' },
  offsite: { color: 'warning', label: '离线保管' },
  retired: { color: 'default', label: '已退役' },
};

function showNotice(
  text: string,
  type: 'danger' | 'error' | 'success' | 'warning' = 'success',
) {
  notice.value = { text, type: type === 'danger' ? 'error' : type };
  if (noticeTimer) clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {
    notice.value = null;
  }, 7000);
}

const kpiCards = computed(() => {
  const s = summary.value || {};
  return [
    {
      label: '介质总数',
      sub: `在库 ${s.in_library ?? 0} · 驱动器 ${s.in_drive ?? 0}`,
      value: s.media_total ?? 0,
    },
    { label: '离线保管', sub: '气隙 / 异地介质', value: s.offsite ?? 0 },
    {
      label: '写保护 / WORM',
      sub: '防误写标记',
      value: `${s.write_protected ?? 0} / ${s.worm ?? 0}`,
    },
    {
      label: '写入作业',
      sub: `成功 ${s.jobs_success ?? 0} · 失败 ${s.jobs_failed ?? 0}`,
      value: s.jobs_total ?? 0,
    },
    { label: '已校验', sub: '回读 sha256 一致', value: s.jobs_verified ?? 0 },
    {
      label: '累计写入',
      sub: '按写入目录统计',
      value: formatBytes(s.bytes_written || 0),
    },
  ];
});

const toolList = computed(() => {
  const tools = devices.value.tools || {};
  const need = ['mt', 'mtx', 'lsscsi', 'tar'];
  const list = need.map((k) => ({
    available: Boolean(tools[k]?.available),
    name: k,
  }));
  if (tools.mbuffer?.available) {
    list.push({ available: true, name: 'mbuffer(缓冲可选)' });
  }
  return list;
});

const deviceRows = computed(() => {
  const rows: Array<Record<string, any>> = [];
  for (const d of devices.value.drives || []) {
    rows.push({
      generic: d.generic || '-',
      identity: d.identity || '-',
      node: d.node,
      type: '磁带机',
    });
  }
  for (const c of devices.value.changers || []) {
    rows.push({
      generic: 'mtx 目标',
      identity: c.identity || '-',
      node: c.generic || c.node,
      type: '机械手',
    });
  }
  return rows;
});

const slotRows = computed(() => {
  const lib = library.value;
  if (!lib) return [];
  const slots = (lib.slots || []).map((s: any) => ({ ...s, kind: '槽位' }));
  const ie = (lib.import_export || []).map((s: any) => ({ ...s, kind: 'I/E 口' }));
  return [...slots, ...ie];
});

async function loadDevices() {
  try {
    const res: any = await tapeApi.devices();
    devices.value = res && typeof res === 'object' ? res : {};
  } catch (error) {
    showNotice(`设备发现失败: ${getErrorMessage(error)}`, 'danger');
  }
}

async function loadSummary() {
  try {
    const res: any = await tapeApi.summary();
    summary.value = res && typeof res === 'object' ? res : {};
  } catch (error) {
    showNotice(`统计加载失败: ${getErrorMessage(error)}`, 'danger');
  }
}

async function loadTargets() {
  try {
    const res: any = await storageApi.targets();
    const list = asList(res);
    targets.value = list.filter((t: any) => String(t.type) === 'tape');
    if (targets.value.length && !targetId.value) {
      targetId.value = targets.value[0]?.id ?? '';
    }
  } catch (error) {
    showNotice(`加载磁带目标失败: ${getErrorMessage(error)}`, 'danger');
  }
}

async function loadLibrary() {
  libraryError.value = '';
  const tid = Number(targetId.value || 0);
  if (!tid) {
    library.value = null;
    return;
  }
  try {
    const res: any = await tapeApi.library(tid);
    library.value = res?.library ?? null;
    await loadMedia();
  } catch (error: any) {
    library.value = null;
    const data = error?.response?.data;
    libraryError.value =
      data?.error || error?.message || '未配置 changer 或 mtx 不可用时如实显示';
  }
}

async function loadMedia() {
  try {
    const res: any = await tapeApi.media();
    media.value = Array.isArray(res?.items) ? res.items : [];
  } catch (error) {
    showNotice(`加载介质台账失败: ${getErrorMessage(error)}`, 'danger');
  }
}

async function loadJobs() {
  try {
    const res: any = await tapeApi.jobs();
    jobs.value = Array.isArray(res?.items) ? res.items : [];
  } catch (error) {
    showNotice(`加载写入目录失败: ${getErrorMessage(error)}`, 'danger');
  }
}

async function refreshAll() {
  loading.value = true;
  try {
    await Promise.all([loadDevices(), loadSummary(), loadMedia(), loadJobs()]);
    await loadTargets();
    await loadLibrary();
  } finally {
    loading.value = false;
  }
}

async function changerOp(op: 'load' | 'unload') {
  const tid = Number(targetId.value || 0);
  if (!tid) {
    showNotice('请先选择磁带目标', 'danger');
    return;
  }
  if (!slot.value) {
    showNotice('请输入槽位号', 'danger');
    return;
  }
  const ok = await confirmAction({
    content: `确认对磁带库执行 ${op}（槽位 ${slot.value}）？这会真实操作机械手。`,
    danger: true,
    title: '机械手操作确认',
  });
  if (!ok) return;
  busy.value = `changer-${op}`;
  try {
    const res: any = await tapeApi.changerAction(tid, {
      drive: Number(drive.value || 0),
      op,
      slot: Number(slot.value || 0),
    });
    showNotice(`机械手 ${op} 已执行`, 'success');
    if (res?.out) console.info('[tape]', res.out);
    await Promise.all([loadLibrary(), loadMedia()]);
  } catch (error: any) {
    const data = error?.response?.data;
    showNotice(`机械手操作失败: ${data?.error || getErrorMessage(error)}`, 'danger');
  } finally {
    busy.value = '';
  }
}

async function mediaAction(row: any, action: 'offsite' | 'retire' | 'return') {
  let note = '';
  if (action === 'offsite' || action === 'retire') {
    const entered = await promptAction({
      content:
        action === 'offsite'
          ? '出库去向 / 经办人（审计必填）'
          : '退役原因（审计必填）',
      required: true,
      title: action === 'offsite' ? '介质出库' : '介质退役',
    });
    if (!entered) return;
    note = entered;
  }
  busy.value = `media-${row.id}-${action}`;
  try {
    await tapeApi.mediaAction(row.id, { action, note });
    showNotice(`介质 ${row.id} ${action} 已记录`, 'success');
    await Promise.all([loadMedia(), loadSummary()]);
  } catch (error: any) {
    const data = error?.response?.data;
    showNotice(`操作失败: ${data?.error || getErrorMessage(error)}`, 'danger');
  } finally {
    busy.value = '';
  }
}

async function verifyJob(row: any) {
  const tid = Number(targetId.value || 0);
  if (!tid) {
    showNotice('请先选择磁带目标', 'danger');
    return;
  }
  const ok = await confirmAction({
    content: '写后校验会回读磁带（可能 rewind / 顺序扫描带位），确认继续？',
    danger: true,
    title: '写后校验',
  });
  if (!ok) return;
  busy.value = `verify-${row.object_key}`;
  try {
    await tapeApi.verify({ object_key: row.object_key, target_id: tid });
    showNotice(`校验通过：${row.object_key}`, 'success');
    await loadJobs();
  } catch (error: any) {
    const data = error?.response?.data;
    showNotice(
      `校验失败: ${data?.error || data?.message || getErrorMessage(error)}`,
      'danger',
    );
  } finally {
    busy.value = '';
  }
}

async function onTargetChange() {
  await loadLibrary();
}

onMounted(() => {
  void refreshAll();
});

onUnmounted(() => {
  if (noticeTimer) clearTimeout(noticeTimer);
});
</script>

<template>
  <PageContainer
    subtitle="设备识别 → 机械手控制 → 介质轮换 → 写入目录与写后校验（D2T / 离线长期保存层）"
    title="磁带库与介质管理"
  >
    <template #extra>
      <Button :loading="loading" @click="refreshAll">刷新</Button>
    </template>

    <Alert
      class="mb-3"
      message="容器接入：真实带库需把宿主机设备用 --device 透传给容器（同时创建节点并放行设备 cgroup，单纯 -v /dev:/dev 不够），镜像需自带 mt-st / mtx / lsscsi。机械手 mtx 只作用于 /dev/sgN，建议用 /dev/tape/by-id/... 持久化命名避免重启后节点漂移。无硬件时本页如实显示“未发现设备”，可用目录模拟目标做全流程演练。"
      show-icon
      type="info"
    />

    <Alert
      v-if="notice"
      :message="notice.text"
      :type="notice.type"
      class="mb-3"
      closable
      show-icon
      @close="notice = null"
    />

    <div class="mb-4 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
      <div
        v-for="card in kpiCards"
        :key="card.label"
        class="rounded-lg border border-gray-200 p-3 dark:border-gray-700"
      >
        <div class="text-xs text-gray-500">{{ card.label }}</div>
        <div class="mt-1 text-xl font-bold">{{ card.value }}</div>
        <div class="text-xs text-gray-500">{{ card.sub }}</div>
      </div>
    </div>

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <div class="flex flex-col gap-4">
        <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
          <div class="mb-2 font-medium">设备识别与接入检查</div>
          <div class="mb-2 text-xs">
            工具链：
            <Tag
              v-for="t in toolList"
              :key="t.name"
              :color="t.available ? 'success' : 'default'"
            >
              {{ t.name }}
            </Tag>
          </div>
          <div class="mb-2 text-xs">
            运行形态：<b>{{ devices.container ? '容器内' : '宿主机进程' }}</b> ·
            持久化链接 {{ (devices.persistent_links || []).length }} 个
          </div>
          <div v-if="deviceRows.length" class="overflow-x-auto">
            <table class="w-full text-xs">
              <thead>
                <tr class="text-left text-gray-500">
                  <th class="py-1 pr-2">类型</th>
                  <th class="py-1 pr-2">节点</th>
                  <th class="py-1 pr-2">识别信息</th>
                  <th class="py-1 pr-2">通用节点</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(d, i) in deviceRows" :key="i" class="border-t border-gray-100 dark:border-gray-800">
                  <td class="py-1 pr-2">{{ d.type }}</td>
                  <td class="py-1 pr-2"><code>{{ d.node }}</code></td>
                  <td class="py-1 pr-2">{{ d.identity }}</td>
                  <td class="py-1 pr-2">{{ d.generic }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <Alert
            v-else
            class="mb-2"
            message="未发现磁带机 / 机械手设备节点（无硬件时可用目录模拟目标演练）。"
            show-icon
            type="warning"
          />
          <div class="my-2">
            <Tag :color="devices.runtime?.ready ? 'success' : 'warning'">
              {{ devices.runtime?.ready ? '接入就绪' : '接入未就绪' }}
            </Tag>
          </div>
          <ul class="list-inside list-disc text-xs text-gray-500">
            <li v-for="(h, i) in devices.runtime?.hints || []" :key="i">{{ h }}</li>
          </ul>
          <div v-if="devices.lsscsi_note" class="mt-1 text-xs text-gray-500">
            {{ devices.lsscsi_note }}
          </div>
          <div class="mt-2">
            <template v-if="devices.runtime?.docker_run_args">
              <div class="mb-1 text-xs text-gray-500">
                建议的容器设备透传参数（按实际节点核对后再用）
              </div>
              <pre class="rounded bg-gray-50 p-2 text-xs whitespace-pre-wrap dark:bg-gray-800">{{ devices.runtime.docker_run_args }}</pre>
            </template>
            <div v-else class="text-xs text-gray-500">
              未检测到可透传设备节点，故不生成 --device 参数。
            </div>
          </div>
        </div>

        <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
          <div class="mb-2 font-medium">带库库存（mtx status）</div>
          <div class="mb-2 flex flex-wrap items-center gap-2">
            <Select
              v-model:value="targetId"
              class="w-64"
              placeholder="（未配置磁带目标）"
              @change="onTargetChange"
            >
              <SelectOption v-for="t in targets" :key="t.id" :value="t.id">
                {{ t.name || t.id }} · {{ t.endpoint || '' }}
              </SelectOption>
            </Select>
            <Button :loading="busy.startsWith('changer')" @click="loadLibrary">
              读取库存
            </Button>
          </div>
          <div class="mb-2 flex flex-wrap items-center gap-2">
            <InputNumber v-model:value="slot" :min="0" class="w-28" placeholder="槽位" />
            <InputNumber v-model:value="drive" :min="0" class="w-32" placeholder="驱动器号" />
            <Button
              :loading="busy === 'changer-load'"
              @click="changerOp('load')"
            >
              装载
            </Button>
            <Button
              :loading="busy === 'changer-unload'"
              @click="changerOp('unload')"
            >
              卸载
            </Button>
          </div>
          <div class="max-h-72 overflow-auto">
            <table class="w-full text-xs">
              <thead>
                <tr class="text-left text-gray-500">
                  <th class="py-1 pr-2">驱动器</th>
                  <th class="py-1 pr-2">状态</th>
                  <th class="py-1 pr-2">来自槽位</th>
                  <th class="py-1 pr-2">条码</th>
                </tr>
              </thead>
              <tbody>
                <tr v-if="!library || !(library.drives || []).length">
                  <td class="py-2 text-center text-gray-400" colspan="4">
                    {{ libraryError || '未读取' }}
                  </td>
                </tr>
                <tr
                  v-for="d in library?.drives || []"
                  :key="d.drive"
                  class="border-t border-gray-100 dark:border-gray-800"
                >
                  <td class="py-1 pr-2">{{ d.drive }}</td>
                  <td class="py-1 pr-2">
                    <Tag :color="d.state === 'full' ? 'processing' : 'default'">
                      {{ d.state === 'full' ? '已装带' : '空' }}
                    </Tag>
                  </td>
                  <td class="py-1 pr-2">{{ d.loaded_slot ?? '-' }}</td>
                  <td class="py-1 pr-2">{{ d.barcode || '-' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="mt-2 max-h-64 overflow-auto">
            <table class="w-full text-xs">
              <thead>
                <tr class="text-left text-gray-500">
                  <th class="py-1 pr-2">槽位</th>
                  <th class="py-1 pr-2">状态</th>
                  <th class="py-1 pr-2">条码</th>
                  <th class="py-1 pr-2">类型</th>
                </tr>
              </thead>
              <tbody>
                <tr v-if="!slotRows.length">
                  <td class="py-2 text-center text-gray-400" colspan="4">
                    {{ libraryError || '未读取' }}
                  </td>
                </tr>
                <tr
                  v-for="(s, i) in slotRows"
                  :key="i"
                  class="border-t border-gray-100 dark:border-gray-800"
                >
                  <td class="py-1 pr-2">{{ s.slot }}</td>
                  <td class="py-1 pr-2">
                    <Tag :color="s.state === 'full' ? 'success' : 'default'">
                      {{ s.state === 'full' ? '有介质' : '空' }}
                    </Tag>
                  </td>
                  <td class="py-1 pr-2">{{ s.barcode || '-' }}</td>
                  <td class="py-1 pr-2">{{ s.kind }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <div class="flex flex-col gap-4">
        <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
          <div class="mb-2 font-medium">介质台账</div>
          <div class="max-h-80 overflow-auto">
            <table class="w-full text-xs">
              <thead>
                <tr class="text-left text-gray-500">
                  <th class="py-1 pr-2">条码</th>
                  <th class="py-1 pr-2">槽位</th>
                  <th class="py-1 pr-2">状态</th>
                  <th class="py-1 pr-2">保护</th>
                  <th class="py-1 pr-2">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-if="!media.length">
                  <td class="py-2 text-center text-gray-400" colspan="5">
                    暂无介质台账（读取带库库存后自动登记）
                  </td>
                </tr>
                <tr
                  v-for="m in media"
                  :key="m.id"
                  class="border-t border-gray-100 dark:border-gray-800"
                >
                  <td class="py-1 pr-2">{{ m.barcode || '-' }}</td>
                  <td class="py-1 pr-2">{{ m.slot ?? '-' }}</td>
                  <td class="py-1 pr-2">
                    <Tag :color="TAPE_STATES[m.state]?.color || 'default'">
                      {{ TAPE_STATES[m.state]?.label || m.state }}
                    </Tag>
                    <Tag v-if="m.worm">WORM</Tag>
                    <Tag v-if="m.write_protected">写保护</Tag>
                  </td>
                  <td class="py-1 pr-2">
                    {{ m.offsite_since ? formatDateTime(m.offsite_since).slice(0, 10) : '-' }}
                  </td>
                  <td class="whitespace-nowrap py-1 pr-2">
                    <Button
                      :loading="busy === `media-${m.id}-offsite`"
                      size="small"
                      @click="mediaAction(m, 'offsite')"
                    >
                      出库
                    </Button>
                    <Button
                      :loading="busy === `media-${m.id}-return`"
                      class="mx-1"
                      size="small"
                      @click="mediaAction(m, 'return')"
                    >
                      归库
                    </Button>
                    <Button
                      :loading="busy === `media-${m.id}-retire`"
                      danger
                      size="small"
                      @click="mediaAction(m, 'retire')"
                    >
                      退役
                    </Button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-2 text-xs text-gray-500">
            「出库」用于离线/异地保管（气隙副本），需填写去向经办人；「退役」用于介质整体回收。顺序介质不支持随机删除，任何退役都需人工确认。
          </p>
        </div>

        <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
          <div class="mb-2 font-medium">写入目录与写后校验</div>
          <div class="max-h-80 overflow-auto">
            <table class="w-full text-xs">
              <thead>
                <tr class="text-left text-gray-500">
                  <th class="py-1 pr-2">对象</th>
                  <th class="py-1 pr-2">大小</th>
                  <th class="py-1 pr-2">校验和</th>
                  <th class="py-1 pr-2">状态</th>
                  <th class="py-1 pr-2">操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-if="!jobs.length">
                  <td class="py-2 text-center text-gray-400" colspan="5">暂无写入作业</td>
                </tr>
                <tr
                  v-for="j in jobs"
                  :key="j.object_key"
                  class="border-t border-gray-100 dark:border-gray-800"
                >
                  <td class="max-w-52 truncate py-1 pr-2" :title="j.object_key">
                    {{ j.object_key }}
                  </td>
                  <td class="py-1 pr-2">{{ formatBytes(j.size_bytes || 0) }}</td>
                  <td class="py-1 pr-2"><code>{{ String(j.checksum || '').slice(0, 10) }}</code></td>
                  <td class="py-1 pr-2">
                    <Tag
                      :color="
                        j.status === 'success'
                          ? 'success'
                          : j.status === 'failed'
                            ? 'error'
                            : 'default'
                      "
                    >
                      {{ j.status }}
                    </Tag>
                    <Tag v-if="j.verified">已校验</Tag>
                  </td>
                  <td class="py-1 pr-2">
                    <Button
                      :loading="busy === `verify-${j.object_key}`"
                      size="small"
                      @click="verifyJob(j)"
                    >
                      校验
                    </Button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  </PageContainer>
</template>
