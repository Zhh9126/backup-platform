<script lang="ts" setup>
/**
 * 备份产物定期清理（旧 tasks.html #cleanupModal + app.js 2795–2984）。
 * 保留策略审计 / 配置 / 扫描预览 / 立即清理（验证码门）/ 保存设置。
 */
import { computed, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  Modal,
  message,
} from 'ant-design-vue';

import { cleanupApi } from '#/api/aidbm/backup';
import { formatBytes, getErrorMessage } from '#/utils/aidbm';

import VerifyGate from '../../components/VerifyGate.vue';

defineOptions({ name: 'AidbmCleanupModal' });

const open = ref(false);
const loading = ref(false);
const plans = ref<any[]>([]);
const summary = ref<any>({});
const gateRef = ref<any>(null);

const cfg = reactive({
  enabled: false,
  cron: '10 3 * * *',
  keep_min: 1 as any,
  purge_records: false,
});
const lastRunText = ref('上次执行：—');

const audit = ref<any>(null);
const auditDays = ref<any>(30);
const auditCount = ref<any>(5);

const auditVisible = computed(() => Number(audit.value?.tasks_without_policy || 0) > 0);
const auditText = computed(() => {
  const a = audit.value || {};
  const mb = (Number(a.no_policy_bytes || 0) / 1_048_576).toFixed(0);
  return `${a.tasks_without_policy || 0} / ${a.tasks_total || 0} 个任务没有配置保留策略（这些备份永不自动清理），其产物占用 ${mb} MB；可立即清理 ${
    a.cleanable_records || 0
  } 条 / ${(Number(a.cleanable_bytes || 0) / 1_048_576).toFixed(0)} MB。`;
});

const previewSummary = computed(() => {
  const s = summary.value || {};
  const ghost = s.missing_files ? `，其中 ${s.missing_files} 条产物已不在磁盘（只标记、不释放空间）` : '';
  return `共 ${s.tasks || 0} 个任务 / ${s.records || 0} 条待清理 / 可释放 ${formatBytes(s.free_bytes || 0)}${ghost}`;
});

function keepMin(): number {
  const n = Number(cfg.keep_min);
  return Number.isFinite(n) ? n : 1;
}

async function loadAudit() {
  try {
    const a: any = await cleanupApi.retentionAudit();
    audit.value = a || {};
    const sg = a?.suggested || {};
    if (sg.days) auditDays.value = sg.days;
    if (sg.count !== undefined) auditCount.value = sg.count;
  } catch {
    audit.value = null;
  }
}

async function preview() {
  loading.value = true;
  try {
    const d: any = await cleanupApi.preview({ keep_min: keepMin() });
    plans.value = Array.isArray(d?.plans) ? d.plans : [];
    summary.value = d?.summary || {};
  } catch {
    plans.value = [];
    summary.value = {};
  } finally {
    loading.value = false;
  }
}

async function openPanel() {
  open.value = true;
  plans.value = [];
  summary.value = {};
  try {
    const d: any = await cleanupApi.get();
    const c = d?.config || {};
    cfg.enabled = Boolean(c.enabled);
    cfg.cron = c.cron || '10 3 * * *';
    cfg.keep_min = c.keep_min === null || c.keep_min === undefined ? 1 : c.keep_min;
    cfg.purge_records = Boolean(c.purge_records);
    const ls = c.last_summary || {};
    lastRunText.value = c.last_run_at
      ? `上次执行：${String(c.last_run_at).slice(0, 16).replace('T', ' ')}，清理 ${
          ls.records ?? 0
        } 条 / 释放 ${formatBytes(ls.freed_bytes || 0)}`
      : '上次执行：—';
    await preview();
  } catch (error) {
    message.error(`加载清理配置失败：${getErrorMessage(error)}`);
  }
  void loadAudit();
}

async function applyAudit() {
  const days = Number(auditDays.value) || 0;
  const count = Number(auditCount.value) || 0;
  if (!days && !count) {
    message.warning('保留天数与份数至少填一个');
    return;
  }
  Modal.confirm({
    cancelText: '取消',
    content: `将给所有未配置保留策略的任务设置：${days} 天 / ${count} 份。已有的策略不会被覆盖，是否继续？`,
    okText: '继续',
    title: '按建议值设置保留策略',
    onOk: async () => {
      try {
        const r: any = await cleanupApi.retentionApply({ days, count });
        message.success(`已设置 ${r?.updated || 0} 个任务的保留策略（${days} 天 / ${count} 份）`);
        await loadAudit();
      } catch {
        /* 请求层已提示 */
      }
    },
  });
}

async function doRun() {
  const res = await gateRef.value?.run((code: string | undefined) =>
    cleanupApi.run({
      dry_run: false,
      keep_min: keepMin(),
      purge_records: cfg.purge_records,
      ...(code ? { verify_code: code } : {}),
    }),
  );
  if (res === undefined) return;
  const r: any = res?.report || {};
  message.success(
    `清理完成：${r.tasks || 0} 个任务 / ${r.records || 0} 条记录，删除文件 ${
      r.deleted_files || 0
    } 个，释放 ${formatBytes(r.freed_bytes || 0)}`,
  );
  await preview();
}

function runCleanup() {
  Modal.confirm({
    cancelText: '取消',
    content: `确认立即按保留策略清理过期备份？\n\n${
      previewSummary.value || '建议先点「扫描预览」确认范围。'
    }\n\n被清理记录的产物文件会被删除且不可恢复。`,
    okText: '立即清理',
    title: '执行清理',
    onOk: () => doRun(),
  });
}

async function saveConfig() {
  try {
    const d: any = await cleanupApi.saveConfig({
      enabled: cfg.enabled,
      cron: cfg.cron,
      keep_min: keepMin(),
      purge_records: cfg.purge_records,
    });
    const c = d?.config || {};
    message.success(
      `清理设置已保存${c.enabled ? `，每日 cron=${c.cron} 自动执行` : '，自动清理已关闭'}`,
    );
  } catch {
    /* 请求层已提示 */
  }
}

defineExpose({ open: openPanel });
</script>

<template>
  <Modal
    v-model:open="open"
    :footer="null"
    title="备份产物定期清理"
    :width="960"
    @cancel="open = false"
  >
    <Alert
      v-if="auditVisible"
      class="mb-3"
      type="warning"
    >
      <div class="text-sm">{{ auditText }}</div>
      <div class="mt-2 flex flex-wrap items-center gap-2">
        <span class="text-sm">建议：</span>
        <InputNumber v-model:value="auditDays" :min="1" size="small" style="width: 80px" />
        <span class="text-sm">天 /</span>
        <InputNumber v-model:value="auditCount" :min="0" size="small" style="width: 80px" />
        <span class="text-sm">份</span>
        <Button size="small" @click="applyAudit">按建议值设置到未配置任务</Button>
      </div>
    </Alert>

    <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
      <div>
        <div class="mb-1 text-sm">每日自动清理</div>
        <Checkbox v-model:checked="cfg.enabled">启用</Checkbox>
        <div class="mt-1 text-xs text-gray-500">{{ lastRunText }}</div>
      </div>
      <div>
        <div class="mb-1 text-sm">清理时间（cron）</div>
        <Input v-model:value="cfg.cron" placeholder="10 3 * * *" />
        <div class="mt-1 text-xs text-gray-500">5 段：分 时 日 月 周</div>
      </div>
      <div>
        <div class="mb-1 text-sm">每任务最少保留</div>
        <InputNumber v-model:value="cfg.keep_min" :min="0" class="w-full" />
        <div class="mt-1 text-xs text-gray-500">兜底份数，低于它一律不删</div>
      </div>
      <div>
        <div class="mb-1 text-sm">清理后处理</div>
        <Checkbox v-model:checked="cfg.purge_records">同时删除备份记录</Checkbox>
        <div class="mt-1 text-xs text-gray-500">
          不勾选则记录标记为「已清理（过期）」，保留审计轨迹
        </div>
      </div>
    </div>

    <div class="mt-3 rounded bg-yellow-50 p-2 text-xs text-yellow-700">
      判定依据：每个任务的<b>备份保留天数</b>（默认 30 天）与<b>保留份数</b>；两者都为空的任务<b>不会</b>被清理。每任务最近的「最少保留」份成功备份无条件保留，<b>永远不会把最后一个可用备份删掉</b>。
    </div>

    <div class="mt-3 mb-2 flex flex-wrap items-center gap-2">
      <Button :loading="loading" @click="preview">扫描预览（不删数据）</Button>
      <Button danger @click="runCleanup">立即清理</Button>
      <Button @click="saveConfig">保存设置</Button>
      <span class="ml-auto text-xs text-gray-500">{{ previewSummary }}</span>
    </div>
    <div class="max-h-[300px] overflow-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="text-left text-gray-500">
            <th class="py-1 font-normal">任务</th>
            <th class="py-1 font-normal">类型</th>
            <th class="py-1 font-normal">策略</th>
            <th class="py-1 font-normal">现有成功备份</th>
            <th class="py-1 font-normal">待清理</th>
            <th class="py-1 font-normal">可释放</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading">
            <td class="py-4 text-center text-gray-400" colspan="6">正在扫描…</td>
          </tr>
          <tr v-else-if="plans.length === 0">
            <td class="py-4 text-center text-gray-400" colspan="6">
              没有需要清理的备份（所有任务都在保留策略范围内）
            </td>
          </tr>
          <template v-else>
            <tr v-for="p in plans" :key="p.task_id" class="border-t">
              <td class="py-1.5">{{ p.task_name || `任务 ${p.task_id}` }}</td>
              <td class="py-1.5 text-xs">
                {{ p.db_type || '-' }}
              </td>
              <td class="py-1.5 text-xs">
                {{
                  [
                    p.retention_days > 0 ? `保留 ${p.retention_days} 天` : '',
                    p.retention_count > 0 ? `保留 ${p.retention_count} 份` : '',
                  ]
                    .filter(Boolean)
                    .join(' / ') || '-'
                }}
              </td>
              <td class="py-1.5">{{ p.total }}</td>
              <td class="py-1.5">
                <span class="rounded bg-red-100 px-1 text-red-600">{{ p.clean_count }}</span>
                <span class="ml-1 text-xs text-gray-500">保留 {{ p.keep }}</span>
              </td>
              <td class="py-1.5 text-xs">
                {{ formatBytes(p.free_bytes || 0) }}
                <span v-if="p.ghost_bytes" class="text-gray-500">
                  （+{{ formatBytes(p.ghost_bytes) }} 产物已不在磁盘，只标记清理）
                </span>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>

    <div class="mt-3 flex justify-end">
      <Button @click="open = false">关闭</Button>
    </div>
    <VerifyGate ref="gateRef" />
  </Modal>
</template>
