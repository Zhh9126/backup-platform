<script lang="ts" setup>
/**
 * 数据安全（旧 /ransomware，防勒索态势）。
 * 覆盖：KPI / 覆盖范围 / 6 项防护开关保存 / 可疑隔离产物重扫与解除隔离（必填原因）/
 * 补扫存量 / 物理不可变能力 / 最近安全事件。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  message,
  Modal,
  Switch,
  Table,
  Tag,
  Textarea,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import { formatDateTime } from '#/utils/aidbm';

import { failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmOpsRansomware' });

const CONFIG_KEYS = [
  { key: 'ransomware_auto_scan', label: '备份成功自动安全检测（结论落库）' },
  { key: 'ransomware_block_suspect_restore', label: '恢复前安全门（拦截可疑 / 漂移 / 隔离产物）' },
  { key: 'ransomware_auto_quarantine', label: '可疑产物自动隔离 + 取证锁定 + 告警' },
  { key: 'ransomware_keep_last_clean', label: '每任务保留最后一个可信恢复点（禁止清理）' },
  { key: 'ransomware_alert_webhook', label: '安全事件推送 Webhook / 审计日志' },
  { key: 'ransomware_fs_immutable', label: '启用内核 immutable（chattr +i，需能力可用）' },
];
const GATE_NAMES: Record<string, string> = {
  backup_auto_scan: '备份后自动检测',
  restore_gate: '恢复安全门',
  auto_quarantine: '可疑自动隔离',
  keep_last_clean: '保留最后可信点',
  alert_webhook: '事件告警推送',
  fs_immutable: '产物不可变',
};
const EVENT_NAMES: Record<string, string> = {
  ransomware_suspect: '检测到可疑特征',
  quarantine: '产物已隔离',
  quarantine_released: '解除隔离',
  integrity_drift: '完整性漂移',
  unsafe_restore_override: '强制恢复',
  unlock: '解除保留锁',
  lock: '保留锁定',
};

const loading = ref(false);
const saving = ref(false);
const scanningRecent = ref(false);
const data = ref<Record<string, any>>({});
const cfg = reactive<Record<string, boolean>>({});

const releaseOpen = ref(false);
const releaseId = ref<number | null>(null);
const releaseReason = ref('');
const releasing = ref(false);

const summary = computed(() => data.value || {});
const coverage = computed(() => summary.value.coverage || {});
const gates = computed<Record<string, any>>(() => coverage.value.gates || {});
const suspects = computed<any[]>(() =>
  Array.isArray(summary.value.suspects) ? summary.value.suspects : [],
);
const events = computed<any[]>(() =>
  Array.isArray(summary.value.recent_events) ? summary.value.recent_events : [],
);
const fsCap = computed<Record<string, any>>(() => summary.value.fs_capability || {});
const gateOn = computed(() => Object.keys(GATE_NAMES).filter((k) => gates.value[k]));
const gateOff = computed(() => Object.keys(GATE_NAMES).filter((k) => !gates.value[k]));

const kpis = computed(() => {
  const s = summary.value;
  return [
    { label: '成功备份', value: s.total ?? '-', sub: '不含演示记录' },
    { label: '保留锁定', value: s.locked ?? '-', sub: `锁定率 ${s.lock_rate ?? 0}%` },
    { label: '检测正常', value: s.clean ?? '-', sub: `${s.unscanned ?? 0} 条待检测` },
    {
      label: '可疑 / 隔离',
      value: `${s.suspect ?? 0} / ${s.quarantined ?? 0}`,
      sub: '需人工复核',
      danger: Number(s.suspect ?? 0) > 0 || Number(s.quarantined ?? 0) > 0,
    },
    {
      label: '完整性漂移',
      value: s.drift ?? '-',
      sub: 'sha256 与基线不符',
      danger: Number(s.drift ?? 0) > 0,
    },
    { label: '可信恢复点', value: s.trusted_points ?? '-', sub: '每任务至少 1 个' },
  ];
});

const suspectColumns = [
  { title: '#', dataIndex: 'id', key: 'id', width: 70 },
  { title: '任务', key: 'task', width: 130 },
  { title: '类型', dataIndex: 'db_type', key: 'db_type', width: 110 },
  { title: '检测', dataIndex: 'security_level', key: 'security_level', width: 100 },
  { title: '隔离', dataIndex: 'quarantined', key: 'quarantined', width: 90 },
  { title: '锁定', dataIndex: 'locked', key: 'locked', width: 70 },
  { title: '操作', key: 'actions' },
];
const eventColumns = [
  { title: '时间', dataIndex: 'at', key: 'at', width: 150 },
  { title: '事件', dataIndex: 'event', key: 'event', width: 130 },
  { title: '说明', dataIndex: 'detail', key: 'detail' },
];

async function load(): Promise<void> {
  loading.value = true;
  try {
    const s = await api.getRansomwareSummary();
    if (failBody(s, '加载防勒索态势失败')) return;
    data.value = s || {};
    const c = s?.config || {};
    for (const item of CONFIG_KEYS) cfg[item.key] = !!c[item.key];
  } catch (error) {
    toastError(error, '加载防勒索态势失败');
  } finally {
    loading.value = false;
  }
}

async function saveConfig(): Promise<void> {
  saving.value = true;
  try {
    const body: Record<string, number> = {};
    for (const item of CONFIG_KEYS) body[item.key] = cfg[item.key] ? 1 : 0;
    const r = await api.saveRansomwareConfig(body);
    if (failBody(r, '保存配置失败')) return;
    message.success('防护措施配置已保存，后续任务立即生效');
    await load();
  } catch (error) {
    toastError(error, '保存配置失败');
  } finally {
    saving.value = false;
  }
}

async function rescan(id: number | string): Promise<void> {
  try {
    const r = await api.scanRansomware(id);
    if (failBody(r, '重扫失败')) return;
    message.success(`记录 ${id} 检测完成：${r?.level ?? '-'}${r?.quarantined ? '（已自动隔离）' : ''}`);
    await load();
  } catch (error) {
    toastError(error, '重扫失败');
  }
}

function openRelease(row: any): void {
  releaseId.value = Number(row.id);
  releaseReason.value = '';
  releaseOpen.value = true;
}

async function submitRelease(): Promise<void> {
  if (releaseId.value === null) return;
  const reason = releaseReason.value.trim();
  if (!reason) {
    message.warning('解除隔离必须填写原因（审计必填）');
    return;
  }
  releasing.value = true;
  try {
    const r = await api.releaseRansomware(releaseId.value, reason);
    if (failBody(r, '解除隔离失败')) return;
    message.success(`记录 ${releaseId.value} 已解除隔离，请重新检测后再恢复`);
    releaseOpen.value = false;
    await load();
  } catch (error) {
    toastError(error, '解除隔离失败');
  } finally {
    releasing.value = false;
  }
}

async function scanRecent(): Promise<void> {
  scanningRecent.value = true;
  try {
    const r = await api.scanRecentRansomware(100);
    if (failBody(r, '补扫失败')) return;
    message.success(
      `补扫完成：${r?.scanned ?? 0} 条（可疑 ${r?.suspect ?? 0}，正常 ${r?.clean ?? 0}，无法判定 ${r?.unknown ?? 0}）`,
    );
    await load();
  } catch (error) {
    toastError(error, '补扫失败');
  } finally {
    scanningRecent.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <PageContainer
    title="数据安全"
    subtitle="平台级防线：备份后检测 → 可疑隔离 → 保留锁定 → 恢复安全门 → 每任务最后一个可信恢复点 → 产物不可变"
    :loading="loading"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button @click="load">刷新态势</Button>
        <Button :loading="scanningRecent" @click="scanRecent">补扫存量备份</Button>
      </div>
    </template>

    <Alert
      class="ops-alert mb-3"
      type="info"
      show-icon
      message="诚实边界：完全离线环境无病毒库，检测采用启发式（体积突变 / 熵值 / 结构嗅探）+ sha256 完整性基线，不是病毒查杀；「可疑」表示需人工复核而非确诊。应用层锁与 chmod 防误删，root 仍可强删；真正的物理不可变需内核 immutable 或 S3 Object Lock。"
    />

    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
      <Card v-for="k in kpis" :key="k.label" size="small">
        <div class="text-xs text-gray-500">{{ k.label }}</div>
        <div :class="['mt-1 text-xl font-semibold', k.danger ? 'text-red-600' : '']">
          {{ k.value }}
        </div>
        <div class="text-xs text-gray-500">{{ k.sub }}</div>
      </Card>
    </div>

    <Card size="small" class="mb-3">
      <div class="flex flex-wrap items-center gap-x-6 gap-y-2 text-xs">
        <div class="flex min-w-0 flex-1 flex-wrap items-center gap-x-6 gap-y-1">
          <span class="font-semibold">平台级生效范围</span>
          <span>任务 <b>{{ coverage.tasks ?? '-' }}</b></span>
          <span>备份记录 <b>{{ coverage.records ?? '-' }}</b></span>
          <span>已自动检测 <b>{{ coverage.scanned ?? '-' }}</b>（<b>{{ coverage.coverage_pct ?? '-' }}</b>%）</span>
          <span>最近检测 <b>{{ coverage.last_checked_at || '尚未检测' }}</b></span>
        </div>
        <div class="flex flex-wrap justify-end gap-1">
          <Tag v-for="k in gateOn" :key="k" color="success">{{ GATE_NAMES[k] }}</Tag>
          <Tag v-for="k in gateOff" :key="k">{{ GATE_NAMES[k] }}（关）</Tag>
        </div>
      </div>
    </Card>

    <div class="grid grid-cols-1 items-stretch gap-3 xl:grid-cols-12">
      <Card size="small" class="min-w-0 xl:col-span-7" title="防护措施">
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <label
            v-for="item in CONFIG_KEYS"
            :key="item.key"
            class="flex items-center gap-2 text-xs"
          >
            <Switch v-model:checked="cfg[item.key]" size="small" />
            <span>{{ item.label }}</span>
          </label>
        </div>
        <div class="mt-3 flex gap-2">
          <Button type="primary" :loading="saving" @click="saveConfig">保存配置</Button>
        </div>
        <div class="mt-2 text-xs text-gray-500">
          默认开启的能力不会影响正常备份与恢复；仅当产物被判定可疑、完整性漂移或被隔离时，才会拦截恢复与下载。
        </div>
      </Card>

      <Card size="small" class="min-w-0 xl:col-span-5" title="物理不可变能力">
        <div class="mb-1 flex items-center gap-2 text-xs">
          <Tag :color="fsCap.available ? 'success' : 'default'">
            {{ fsCap.available ? '能力可用' : '不可用' }}
          </Tag>
          <span>{{ fsCap.enabled ? '已启用' : '未启用' }}</span>
        </div>
        <div class="text-xs text-gray-500">{{ fsCap.reason || '-' }}</div>
        <div class="mt-2 text-xs text-gray-500">
          内核级 chattr +i 可阻止 root 之外的误删/改写尝试；仅在上方开关开启且文件系统支持时生效，失败会如实记录，绝不伪造成功。
        </div>
        <div class="mt-2 text-xs text-gray-500">
          尚未实现：S3 Object Lock / 合规保留；磁带是顺序介质，不等同于气隙副本编排。
        </div>
      </Card>

      <Card size="small" class="min-w-0 xl:col-span-7" title="可疑 / 已隔离产物">
        <Table
          :columns="suspectColumns"
          :data-source="suspects"
          :pagination="{ pageSize: 10, showSizeChanger: false }"
          :scroll="suspects.length ? { x: 720 } : undefined"
          row-key="id"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'task'">任务 {{ record.task_id }}</template>
            <template v-else-if="column.key === 'db_type'">
              {{ record.db_type || '-' }}
            </template>
            <template v-else-if="column.key === 'security_level'">
              <Tag>{{ record.security_level || '-' }}</Tag>
            </template>
            <template v-else-if="column.key === 'quarantined'">
              <Tag v-if="record.quarantined" color="warning">已隔离</Tag>
              <span v-else>-</span>
            </template>
            <template v-else-if="column.key === 'locked'">
              {{ record.locked ? '是' : '否' }}
            </template>
            <template v-else-if="column.key === 'actions'">
              <div class="flex items-center gap-1">
                <Button size="small" @click="rescan(record.id)">重扫</Button>
                <Button v-if="record.quarantined" size="small" @click="openRelease(record)">
                  解除隔离
                </Button>
              </div>
            </template>
          </template>
        </Table>
      </Card>

      <Card size="small" class="min-w-0 xl:col-span-5" title="最近安全事件">
        <Table
          :columns="eventColumns"
          :data-source="events"
          :pagination="{ pageSize: 10, showSizeChanger: false }"
          :scroll="events.length ? { x: 480 } : undefined"
          row-key="at"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'at'">
              {{ formatDateTime(record.at) }}
            </template>
            <template v-else-if="column.key === 'event'">
              <Tag :color="record.level === 'critical' ? 'error' : 'default'">
                {{ EVENT_NAMES[record.event] || record.event }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'detail'">
              <span class="text-xs text-gray-500">{{ record.detail || '-' }}</span>
            </template>
          </template>
        </Table>
      </Card>
    </div>

    <Modal
      v-model:open="releaseOpen"
      :confirm-loading="releasing"
      title="解除隔离"
      ok-text="确认解除"
      cancel-text="取消"
      @ok="submitRelease"
    >
      <div class="mb-1 text-xs text-gray-500">
        解除记录 {{ releaseId }} 的隔离？原因将写入审计（必填）。
      </div>
      <Textarea v-model:value="releaseReason" :rows="3" placeholder="请填写解除隔离的原因" />
    </Modal>
  </PageContainer>
</template>

<style scoped>
/* 顶部说明 Alert：增加内边距与图标间距，避免长文案贴边 */
.ops-alert {
  align-items: flex-start;
  padding: 12px 16px;
}

.ops-alert :deep(.ant-alert-icon) {
  margin-top: 3px;
  margin-inline-end: 12px;
}

.ops-alert :deep(.ant-alert-message) {
  line-height: 1.75;
  word-break: break-word;
}
</style>
