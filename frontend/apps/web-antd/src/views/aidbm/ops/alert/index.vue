<script lang="ts" setup>
/**
 * 智能告警（旧 /alert，AI 预测告警）。
 * 规则 + 轻量统计引擎（不是机器学习）：7 个 metric 风险卡、数据验证卡片、
 * 近期预测（可展开任务级明细 / 查看依据）、立即分析、AI 告警配置。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  InputNumber,
  message,
  Modal,
  Progress,
  Select,
  Switch,
  Table,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import { formatDateTime, statusColor } from '#/utils/aidbm';

import { failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmOpsAlert' });

const METRIC_META: Record<string, string> = {
  backup_fail: '备份失败',
  verify_fail: '数据验证',
  storage_full: '存储将满',
  link_degraded: '链路劣化',
  drill_overdue: '演练超期',
  rpo_breach: 'RPO 突破',
  inspection_fail: '巡检异常',
};
const METRIC_KEYS = Object.keys(METRIC_META);

const loading = ref(false);
const running = ref(false);
const savingCfg = ref(false);
const stats = ref<Record<string, any>>({});
const predictions = ref<any[]>([]);
const filterMetric = ref('');
const verifyPred = ref<Record<string, any> | null>(null);
const expandedKeys = ref<string[]>([]);
const basisOpen = ref(false);
const basisTitle = ref('');
const basisList = ref<string[]>([]);
const basisContent = ref('');

const cfg = reactive<Record<string, any>>({
  enabled: true,
  min_risk_level_to_record: 'medium',
  notify_on: 'critical',
  ai_alert_interval_hours: 6,
});

const metricOptions = [
  { value: '', label: '全部 metric' },
  ...METRIC_KEYS.map((k) => ({ value: k, label: METRIC_META[k] || k })),
];

const metricCards = computed(() => {
  const latest = stats.value?.latest || {};
  return METRIC_KEYS.map((key) => {
    const info = latest[key] || {};
    return {
      key,
      label: METRIC_META[key] || key,
      level: info.risk_level || 'low',
      score: Math.round(Number(info.risk_score || 0)),
      has: Boolean(latest[key]),
    };
  });
});

const summaryText = computed(() => {
  const byMetric = stats.value?.by_metric || {};
  let highCrit = 0;
  for (const key of Object.keys(byMetric)) {
    highCrit += Number(byMetric[key]?.high || 0) + Number(byMetric[key]?.critical || 0);
  }
  return `近 30 天：高危/严重预测 ${highCrit} 条`;
});

const verifyDetails = computed<Record<string, any>>(() => {
  const d = verifyPred.value?.details;
  return d && typeof d === 'object' ? d : {};
});
const verifyLayers = computed<Record<string, any>>(() => verifyDetails.value.layers || {});
const verifyTaskDetails = computed<any[]>(() => {
  const td = verifyDetails.value.task_details;
  return Array.isArray(td) ? td : [];
});
const verifyStats = computed(() => {
  const l1 = verifyLayers.value.l1 || {};
  const l2 = verifyLayers.value.l2 || {};
  const checked = Number(l1.checked || 0) + Number(l2.checked || 0);
  const failed = Number(l1.failed || 0) + Number(l2.failed || 0);
  const passRate = checked > 0 ? ((checked - failed) / checked) * 100 : null;
  const ur = verifyDetails.value.unverified_ratio;
  const unverified = ur === null || ur === undefined ? null : Number(ur) * 100;
  return {
    checked,
    failed,
    passRateText: passRate === null ? '—' : `${passRate.toFixed(1)}%`,
    passSub: checked > 0 ? `抽检 ${checked} 项 · 失败 ${failed} 项` : '本周期无抽检样本',
    unverifiedText: unverified === null ? '—' : `${unverified.toFixed(1)}%`,
    unverifiedSub:
      unverified === null
        ? '后端未下发 unverified_ratio'
        : unverified >= 30
          ? '超过 30% 阈值，建议回填校验和'
          : '低于 30% 告警阈值',
    l1,
    l2,
    lastVerified: verifyDetails.value.last_verified_at
      ? formatDateTime(verifyDetails.value.last_verified_at)
      : '—',
  };
});

const columns = [
  { title: '时间', dataIndex: 'predicted_at', key: 'predicted_at', width: 160 },
  { title: '指标', dataIndex: 'metric', key: 'metric', width: 110 },
  { title: '关联任务', key: 'task', width: 170 },
  { title: '预测内容', dataIndex: 'predicted_content', key: 'predicted_content' },
  { title: '风险等级', dataIndex: 'risk_level', key: 'risk_level', width: 100 },
  { title: '评分', dataIndex: 'risk_score', key: 'risk_score', width: 70 },
  { title: '依据', key: 'basis', width: 220 },
  { title: '模型来源', key: 'model_source', width: 130 },
];
const taskColumns = [
  { title: '任务', key: 'task_name' },
  { title: '类型', dataIndex: 'db_type', key: 'db_type', width: 100 },
  { title: '近7天失败', dataIndex: 'fail_7d', key: 'fail_7d', width: 90 },
  { title: '近30天失败', dataIndex: 'fail_30d', key: 'fail_30d', width: 90 },
  { title: '最近失败', dataIndex: 'last_fail_at', key: 'last_fail_at', width: 150 },
  { title: '原因摘要', key: 'reason' },
  { title: '风险分', dataIndex: 'task_risk_score', key: 'task_risk_score', width: 80 },
  { title: '建议动作', dataIndex: 'suggestion', key: 'suggestion' },
];

function showTotal(total: number): string {
  return `共 ${total} 条`;
}

function taskDetails(details: any): any[] {
  const td = details?.task_details;
  return Array.isArray(td) ? td : [];
}

function taskDetailRows(p: any): any[] {
  return taskDetails(p?.details);
}

function riskScoreColor(score: any): string {
  const s = Number(score || 0);
  if (s >= 85) return 'red';
  if (s >= 65) return 'orange';
  if (s >= 40) return 'gold';
  return 'green';
}

function levelColor(level: any): string {
  const l = String(level || 'low');
  if (l === 'critical') return 'red';
  if (l === 'high') return 'orange';
  if (l === 'medium') return 'gold';
  return 'green';
}

function onExpand(_expanded: boolean, record: any): void {
  toggleExpand(String(record?._key ?? ''));
}

async function loadAlerts(): Promise<void> {
  loading.value = true;
  try {
    const params: Record<string, any> = {};
    if (filterMetric.value) params.metric = filterMetric.value;
    const [s, p] = await Promise.all([api.getAlertStats(30), api.getAlertPredictions(params)]);
    if (failBody(s, '加载告警统计失败')) return;
    stats.value = s || {};
    const rows = Array.isArray(p?.predictions)
      ? p.predictions
      : Array.isArray(p?.items)
        ? p.items
        : [];
    predictions.value = rows.map((row: any, i: number) => ({ ...row, _key: `${i}` }));
    // 验证卡片：取最近一条 verify_fail；筛选器过滤掉时单独补查
    let latestVerify = rows.find((x: any) => x.metric === 'verify_fail') || null;
    if (!latestVerify && filterMetric.value && filterMetric.value !== 'verify_fail') {
      try {
        const vf = await api.getAlertPredictions({ metric: 'verify_fail', limit: 1 });
        const vfRows = Array.isArray(vf?.predictions)
          ? vf.predictions
          : Array.isArray(vf?.items)
            ? vf.items
            : [];
        latestVerify = vfRows[0] || null;
      } catch {
        latestVerify = null;
      }
    }
    verifyPred.value = latestVerify;
  } catch (error) {
    toastError(error, '加载智能告警失败');
  } finally {
    loading.value = false;
  }
}

async function runAnalysis(): Promise<void> {
  running.value = true;
  try {
    const d = await api.runAlertAnalysis();
    if (failBody(d, '分析失败')) return;
    const s = d?.summary || {};
    message.success(`分析完成：记录 ${s.recorded ?? 0} 条，触发 critical ${s.critical_fired ?? 0} 条`);
    await loadAlerts();
  } catch (error) {
    toastError(error, '分析失败');
  } finally {
    running.value = false;
  }
}

function showBasis(p: any): void {
  basisTitle.value = `${METRIC_META[p.metric] || p.metric} — 预测依据`;
  basisContent.value = p.predicted_content || '';
  basisList.value = Array.isArray(p.basis) ? p.basis : [];
  basisOpen.value = true;
}

function toggleExpand(key: string): void {
  if (expandedKeys.value.includes(key)) {
    expandedKeys.value = expandedKeys.value.filter((k) => k !== key);
  } else {
    expandedKeys.value = [...expandedKeys.value, key];
  }
}

async function saveConfig(): Promise<void> {
  savingCfg.value = true;
  try {
    const payload = {
      enabled: !!cfg.enabled,
      min_risk_level_to_record: cfg.min_risk_level_to_record,
      notify_on: cfg.notify_on,
      ai_alert_interval_hours: Number(cfg.ai_alert_interval_hours) || 6,
    };
    const r = await api.saveAlertConfig(payload);
    if (failBody(r, '保存配置失败')) return;
    message.success('AI 告警配置已保存');
  } catch (error) {
    toastError(error, '保存配置失败');
  } finally {
    savingCfg.value = false;
  }
}

async function loadConfig(): Promise<void> {
  try {
    const c = await api.getAlertConfig();
    cfg.enabled = !!c?.enabled;
    cfg.min_risk_level_to_record = c?.min_risk_level_to_record || 'medium';
    cfg.notify_on = c?.notify_on || 'critical';
    cfg.ai_alert_interval_hours = c?.ai_alert_interval_hours || 6;
  } catch {
    // 配置加载失败忽略（保留默认值）
  }
}

onMounted(async () => {
  await loadConfig();
  await loadAlerts();
});
</script>

<template>
  <PageContainer
    title="AI 预测告警"
    subtitle="规则 + 轻量统计引擎：预测备份失败 / 数据验证 / 存储不足 / 链路劣化 / 演练超期 / RPO 突破"
    :loading="loading"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button type="primary" :loading="running" @click="runAnalysis">立即分析</Button>
        <Button @click="loadAlerts">刷新</Button>
        <span class="self-center text-xs text-gray-500">{{ summaryText }}</span>
      </div>
    </template>

    <Alert
      class="mb-3"
      type="info"
      show-icon
      message="预测说明：本引擎基于规则 + 轻量统计（备份记录失败率、存储用量、链路健康、演练合规）预测未来风险，不是机器学习推断。预测依据详见每条记录的「依据」列。风险评分 0–100，≥40 为 medium，≥65 为 high，≥85 为 critical。"
    />

    <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-7">
      <Card v-for="m in metricCards" :key="m.key" size="small">
        <div class="flex items-center justify-between text-xs">
          <span>{{ m.label }}</span>
          <Tag :color="levelColor(m.level)">
            {{ m.has ? m.level : 'low' }}
          </Tag>
        </div>
        <Progress
          class="mt-1"
          :percent="m.has ? m.score : 0"
          :show-info="false"
          size="small"
          :stroke-color="m.has ? riskScoreColor(m.score) : '#d9d9d9'"
        />
        <div class="mt-1 text-xs text-gray-500">
          {{ m.has ? `风险评分 ${m.score} / 100` : '风险评分 —' }}
        </div>
      </Card>
    </div>

    <Card size="small" class="mb-3" title="备份数据验证">
      <template #extra>
        <span class="text-xs text-gray-500">
          {{ verifyPred ? `最近分析：${formatDateTime(verifyPred.predicted_at)}` : '—' }}
        </span>
      </template>
      <div v-if="!verifyPred" class="py-6 text-center text-sm text-gray-500">
        暂无数据验证结果。点击上方「立即分析」执行完整性（L1）与可用性（L2）校验。
      </div>
      <template v-else>
        <div class="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Card size="small">
            <div class="text-xs text-gray-500">验证通过率</div>
            <div class="mt-1 text-xl font-semibold">{{ verifyStats.passRateText }}</div>
            <div class="text-xs text-gray-500">{{ verifyStats.passSub }}</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">未校验占比</div>
            <div class="mt-1 text-xl font-semibold">{{ verifyStats.unverifiedText }}</div>
            <div class="text-xs text-gray-500">{{ verifyStats.unverifiedSub }}</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">风险等级</div>
            <div class="mt-1">
              <Tag :color="statusColor(verifyPred.risk_level)">{{ verifyPred.risk_level || 'low' }}</Tag>
            </div>
            <div class="text-xs text-gray-500">
              风险评分 {{ Math.round(Number(verifyPred.risk_score || 0)) }} / 100
            </div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">最近成功验证</div>
            <div class="mt-1 text-sm">{{ verifyStats.lastVerified }}</div>
            <div class="text-xs text-gray-500">距今以 7 天为陈旧阈值</div>
          </Card>
        </div>
        <div class="mt-2 flex flex-wrap gap-2 text-xs">
          <Tag :color="Number(verifyStats.l1.checked || 0) > 0 ? (Number(verifyStats.l1.failed || 0) > 0 ? 'error' : 'success') : 'default'">
            L1 完整性（sha256）：{{ Number(verifyStats.l1.checked || 0) > 0 ? `抽检 ${verifyStats.l1.checked} 条 · ${Number(verifyStats.l1.failed || 0) > 0 ? `失败 ${verifyStats.l1.failed}` : '全部通过'}` : '未启用 / 无样本' }}
          </Tag>
          <Tag :color="Number(verifyStats.l2.checked || 0) > 0 ? (Number(verifyStats.l2.failed || 0) > 0 ? 'error' : 'success') : 'default'">
            L2 可用性（可解压）：{{ Number(verifyStats.l2.checked || 0) > 0 ? `抽检 ${verifyStats.l2.checked} 条 · ${Number(verifyStats.l2.failed || 0) > 0 ? `失败 ${verifyStats.l2.failed}` : '全部通过'}` : '未启用 / 无样本' }}
          </Tag>
        </div>
        <div v-if="verifyTaskDetails.length" class="mt-3">
          <div class="mb-1 text-xs text-gray-500">未通过校验的任务</div>
          <Table
            :columns="taskColumns"
            :data-source="verifyTaskDetails"
            :pagination="false"
            :scroll="verifyTaskDetails.length ? { x: 1000 } : undefined"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'task_name'">
                {{ record.task_name || `任务 ${record.task_id || '-'}` }}
              </template>
              <template v-else-if="column.key === 'last_fail_at'">
                {{ formatDateTime(record.last_fail_at) }}
              </template>
              <template v-else-if="column.key === 'reason'">
                <span class="text-xs">{{ record.last_error || record.detail || '-' }}</span>
              </template>
              <template v-else-if="column.key === 'task_risk_score'">
                <Tag :color="riskScoreColor(record.task_risk_score)">
                  {{ Math.round(Number(record.task_risk_score || 0)) }}
                </Tag>
              </template>
              <template v-else-if="column.key === 'suggestion'">
                {{ record.suggestion || '查看任务日志定位失败原因' }}
              </template>
            </template>
          </Table>
        </div>
      </template>
    </Card>

    <Card size="small" class="mb-3" title="近期预测">
      <template #extra>
        <div class="flex items-center gap-2">
          <span class="text-xs text-gray-500">带 + 的行可展开查看任务级明细</span>
          <Select
            v-model:value="filterMetric"
            :options="metricOptions"
            class="w-40"
            size="small"
            @change="loadAlerts"
          />
        </div>
      </template>
      <Table
        :columns="columns"
        :data-source="predictions"
        :loading="loading"
        :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
        :scroll="predictions.length ? { x: 1250 } : undefined"
        :expanded-row-keys="expandedKeys"
        row-key="_key"
        size="small"
        @expand="onExpand"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'predicted_at'">
            {{ formatDateTime(record.predicted_at) }}
          </template>
          <template v-else-if="column.key === 'metric'">
            <Tag color="blue">{{ METRIC_META[record.metric] || record.metric }}</Tag>
          </template>
          <template v-else-if="column.key === 'task'">
            <span class="text-xs">
              {{ taskDetailRows(record)[0]?.task_name || '—' }}
              <template v-if="taskDetailRows(record).length > 1">
                等 {{ taskDetailRows(record).length }} 个任务
              </template>
            </span>
          </template>
          <template v-else-if="column.key === 'risk_level'">
            <Tag :color="statusColor(record.risk_level)">{{ record.risk_level || 'low' }}</Tag>
          </template>
          <template v-else-if="column.key === 'risk_score'">
            {{ Math.round(Number(record.risk_score || 0)) }}
          </template>
          <template v-else-if="column.key === 'basis'">
            <span class="text-xs text-gray-500">
              {{ (Array.isArray(record.basis) && record.basis[0]) || '-' }}
              <template v-if="(record.basis || []).length > 1">…</template>
            </span>
            <Button
              v-if="(record.basis || []).length > 1"
              type="link"
              size="small"
              @click="showBasis(record)"
            >
              查看全部
            </Button>
          </template>
          <template v-else-if="column.key === 'model_source'">
            <Tag>{{ record.model_source || record.details?.model_source || '规则引擎' }}</Tag>
          </template>
        </template>
        <template #expandedRowRender="{ record }">
          <div v-if="taskDetailRows(record).length">
            <div class="mb-1 text-xs text-gray-500">
              任务级明细（Top {{ taskDetailRows(record).length }}）
            </div>
            <Table
              :columns="taskColumns"
              :data-source="taskDetailRows(record)"
              :pagination="false"
              :scroll="taskDetailRows(record).length ? { x: 1000 } : undefined"
              size="small"
            >
              <template #bodyCell="{ column, record: t }">
                <template v-if="column.key === 'task_name'">
                  {{ t.task_name || `任务 ${t.task_id || '-'}` }}
                </template>
                <template v-else-if="column.key === 'last_fail_at'">
                  {{ formatDateTime(t.last_fail_at) }}
                </template>
                <template v-else-if="column.key === 'reason'">
                  <span class="text-xs">{{ t.last_error || t.detail || '-' }}</span>
                </template>
                <template v-else-if="column.key === 'task_risk_score'">
                  <Tag :color="riskScoreColor(t.task_risk_score)">
                    {{ Math.round(Number(t.task_risk_score || 0)) }}
                  </Tag>
                </template>
                <template v-else-if="column.key === 'suggestion'">
                  {{ t.suggestion || '查看任务日志定位失败原因' }}
                </template>
              </template>
            </Table>
            <div
              v-if="(record.details?.evidence?.task_ids || []).length || (record.details?.evidence?.record_ids || []).length"
              class="mt-1 text-xs text-gray-500"
            >
              证据：任务 ID [{{ (record.details?.evidence?.task_ids || []).join(', ') }}]
              · 备份记录 ID [{{ (record.details?.evidence?.record_ids || []).slice(0, 20).join(', ') }}]
            </div>
          </div>
          <div v-else class="text-xs text-gray-500">无任务级明细</div>
        </template>
      </Table>
    </Card>

    <Card size="small" title="AI 告警配置">
      <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-xs text-gray-500">启用 AI 预测</div>
          <div class="flex h-8 items-center">
            <Switch v-model:checked="cfg.enabled" />
          </div>
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">记录阈值（最低级别）</div>
          <Select
            v-model:value="cfg.min_risk_level_to_record"
            :options="['low', 'medium', 'high'].map((v) => ({ label: v, value: v }))"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">自动通知级别</div>
          <Select
            v-model:value="cfg.notify_on"
            :options="['medium', 'high', 'critical'].map((v) => ({ label: v, value: v }))"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">分析周期（小时）</div>
          <InputNumber v-model:value="cfg.ai_alert_interval_hours" :min="1" class="w-full" />
        </div>
      </div>
      <div class="mt-3">
        <Button type="primary" :loading="savingCfg" @click="saveConfig">保存配置</Button>
      </div>
    </Card>

    <Modal v-model:open="basisOpen" :title="basisTitle" :footer="null" width="640px">
      <div v-if="basisContent" class="mb-2 text-sm">
        <strong>预测内容：</strong>{{ basisContent }}
      </div>
      <ul v-if="basisList.length" class="list-disc space-y-1 pl-5 text-sm">
        <li v-for="(b, i) in basisList" :key="i">{{ b }}</li>
      </ul>
      <div v-else class="text-sm text-gray-500">无依据记录</div>
    </Modal>
  </PageContainer>
</template>
