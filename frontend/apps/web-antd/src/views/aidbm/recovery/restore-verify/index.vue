<script lang="ts" setup>
/**
 * 恢复校验（/restore-verify）：KPI、校验策略管理、恢复测试报告、立即校验、标记清理。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  Modal,
  Pagination,
  Select,
  Spin,
  Switch,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  formatDateTime,
  formatDuration,
} from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import {
  verifyEvidenceTitle,
  verifyScheduleLabel,
} from '../_shared/labels';

type Row = Record<string, any>;

const PAGE_SIZE = 10;

const stats = reactive({
  failed_count: 0,
  last_test_at: '',
  partial_count: 0,
  policy_count: 0,
  success_count: 0,
});
const policies = ref<Row[]>([]);
const reports = ref<Row[]>([]);
const tasks = ref<Row[]>([]);
const loading = ref(false);
const errorText = ref('');
const policyPage = ref(1);
const reportPage = ref(1);

const modalOpen = ref(false);
const editingId = ref<null | number | string>(null);
const saving = ref(false);
const form = reactive<Row>({
  auto_restore_test: true,
  auto_test_timeout_min: 30,
  clone_retention_min: 30,
  cron_expr: '',
  enabled: true,
  id: '',
  interval_minutes: 60,
  name: '',
  recovery_pool: '',
  schedule_type: 'manual',
  task_id: '',
});

const taskOptions = computed(() =>
  tasks.value.map((t: Row) => ({
    label: `${t.instance_name || t.name || '任务'}${t.db_type ? ` (${t.db_type})` : ''}`,
    value: String(t.id),
  })),
);

const modalTitle = computed(() =>
  editingId.value ? '编辑校验策略' : '新建校验策略',
);

const pagedPolicies = computed(() => {
  const start = (policyPage.value - 1) * PAGE_SIZE;
  return policies.value.slice(start, start + PAGE_SIZE);
});
const pagedReports = computed(() => {
  const start = (reportPage.value - 1) * PAGE_SIZE;
  return reports.value.slice(start, start + PAGE_SIZE);
});

const policyColumns: any[] = [
  { dataIndex: 'instance', key: 'instance', title: '数据库实例' },
  { key: 'recovery_pool', title: '恢复池', width: 140 },
  { key: 'schedule', title: '调度周期', width: 150 },
  { key: 'clone_retention_min', title: '克隆保留(分钟)', width: 130 },
  { key: 'enabled', title: '状态', width: 90 },
  { key: 'last_run', title: '上次运行', width: 170 },
  { key: 'actions', title: '操作', width: 190 },
];

const reportColumns: any[] = [
  { key: 'instance', title: '实例' },
  { key: 'status', title: '结果', width: 210 },
  { key: 'duration', title: '耗时', width: 100 },
  { key: 'cleaned', title: '已清理', width: 90 },
  { key: 'created_at', title: '时间', width: 165 },
  { key: 'message', title: '说明' },
];

function resetForm() {
  Object.assign(form, {
    auto_restore_test: true,
    auto_test_timeout_min: 30,
    clone_retention_min: 30,
    cron_expr: '',
    enabled: true,
    id: '',
    interval_minutes: 60,
    name: '',
    recovery_pool: '',
    schedule_type: 'manual',
    task_id: '',
  });
}

function instanceName(row: Row): string {
  return row.instance_name || row.task_name || `任务 ${row.task_id}`;
}

async function loadTasks() {
  try {
    const res = await recoveryApi.getTasks();
    tasks.value = asList<Row>(res);
  } catch {
    tasks.value = [];
  }
}

async function loadStats() {
  const res: any = await recoveryApi.getRestoreVerifyStats();
  const d = res?.data || {};
  stats.policy_count = Number(d.policy_count || 0);
  stats.success_count = Number(d.success_count || 0);
  stats.partial_count = Number(d.partial_count || 0);
  stats.failed_count = Number(d.failed_count || 0);
  stats.last_test_at = d.last_test_at || '';
}

async function loadPolicies() {
  const res = await recoveryApi.listRestoreVerifyPolicies();
  policies.value = asList<Row>(res);
  const max = Math.max(1, Math.ceil(policies.value.length / PAGE_SIZE));
  if (policyPage.value > max) policyPage.value = max;
}

async function loadReports() {
  const res = await recoveryApi.listRestoreTestReports();
  reports.value = asList<Row>(res);
  const max = Math.max(1, Math.ceil(reports.value.length / PAGE_SIZE));
  if (reportPage.value > max) reportPage.value = max;
}

async function refreshAll() {
  loading.value = true;
  errorText.value = '';
  const settled = await Promise.allSettled([loadStats(), loadPolicies(), loadReports()]);
  if (settled.some((item) => item.status === 'rejected')) {
    errorText.value = '加载失败，请刷新重试';
  }
  loading.value = false;
}

function openPolicyModal(id?: number | string) {
  resetForm();
  editingId.value = id ?? null;
  modalOpen.value = true;
  void (async () => {
    if (tasks.value.length === 0) await loadTasks();
    if (!id) return;
    try {
      const res: any = await recoveryApi.getRestoreVerifyPolicy(id);
      if (!res?.success) {
        message.error('加载策略失败');
        return;
      }
      const p = res.data || {};
      const autoFlag = p.auto_restore_test;
      Object.assign(form, {
        auto_restore_test: !(
          autoFlag === 0 ||
          autoFlag === '0' ||
          autoFlag === false
        ),
        auto_test_timeout_min: Number(p.auto_test_timeout_min || 30),
        clone_retention_min: Number(p.clone_retention_min ?? 30),
        cron_expr: p.cron_expr || '',
        enabled: Boolean(p.enabled),
        id: p.id,
        interval_minutes: p.interval_minutes ? Number(p.interval_minutes) : 60,
        name: p.name || '',
        recovery_pool: p.recovery_pool || '',
        schedule_type: p.schedule_type || 'manual',
        task_id: p.task_id ? String(p.task_id) : '',
      });
    } catch {
      // 请求层已 toast
    }
  })();
}

async function savePolicy() {
  if (saving.value) return;
  const taskId = Number.parseInt(String(form.task_id), 10) || 0;
  if (!taskId) {
    message.warning('请选择备份任务');
    return;
  }
  const payload: Row = {
    auto_restore_test: form.auto_restore_test ? 1 : 0,
    auto_test_timeout_min: Number.parseInt(String(form.auto_test_timeout_min), 10) || 30,
    clone_retention_min: Number.parseInt(String(form.clone_retention_min), 10) || 0,
    cron_expr: form.schedule_type === 'cron' ? String(form.cron_expr || '').trim() : '',
    enabled: Boolean(form.enabled),
    interval_minutes:
      form.schedule_type === 'interval'
        ? Number.parseInt(String(form.interval_minutes), 10) || null
        : null,
    name: String(form.name || '').trim(),
    recovery_pool: String(form.recovery_pool || '').trim(),
    schedule_type: form.schedule_type,
    task_id: taskId,
  };
  saving.value = true;
  try {
    const res: any = editingId.value
      ? await recoveryApi.updateRestoreVerifyPolicy(editingId.value, payload)
      : await recoveryApi.createRestoreVerifyPolicy(payload);
    if (res?.success) {
      message.success(editingId.value ? '已更新' : '已创建');
      modalOpen.value = false;
      await refreshAll();
    } else {
      message.error(res?.message || '保存失败');
    }
  } catch {
    // 请求层已 toast
  } finally {
    saving.value = false;
  }
}

async function runVerify(id: number | string) {
  message.info('正在执行恢复校验...');
  try {
    const res: any = await recoveryApi.testRestoreVerifyPolicy(id);
    const d = res?.data || {};
    if (d.status === 'partial') {
      message.warning({ content: d.message || '部分通过', duration: 8 });
    } else if (d.status === 'success') {
      message.success(d.message || '隔离恢复副本查询通过');
    } else {
      message.error(d.message || res?.message || '校验失败');
    }
    await refreshAll();
  } catch {
    // 请求层已 toast（409 等）
  }
}

function deletePolicy(row: Row) {
  Modal.confirm({
    content: '确认删除该恢复校验策略及其测试报告？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      const res: any = await recoveryApi.deleteRestoreVerifyPolicy(row.id);
      message[res?.success ? 'success' : 'error'](res?.success ? '已删除' : '删除失败');
      await refreshAll();
    },
    title: '确认删除',
  });
}

async function cleanReport(row: Row) {
  try {
    const res: any = await recoveryApi.cleanRestoreTestReport(row.id);
    message[res?.success ? 'success' : 'error'](res?.success ? '已标记清理' : '失败');
    await loadReports();
  } catch {
    // 请求层已 toast
  }
}

onMounted(async () => {
  await loadTasks();
  await refreshAll();
});
</script>

<template>
  <PageContainer title="恢复校验">
    <template #subtitle>
      制定自动恢复校验策略，定期验证备份可恢复性，并查看恢复测试报告
    </template>
    <template #extra>
      <Button @click="refreshAll">刷新</Button>
      <Button type="primary" @click="openPolicyModal()">新建校验策略</Button>
    </template>

    <Alert v-if="errorText" class="mb-3" :message="errorText" show-icon type="error" />

    <Spin :spinning="loading">
      <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-5">
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">校验策略</div>
          <div class="text-2xl font-semibold">{{ stats.policy_count }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">测试通过</div>
          <div class="text-2xl font-semibold text-success">{{ stats.success_count }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">部分通过</div>
          <div class="text-2xl font-semibold text-warning">{{ stats.partial_count }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">测试失败</div>
          <div class="text-2xl font-semibold text-danger">{{ stats.failed_count }}</div>
        </div>
        <div class="rounded border p-3">
          <div class="text-xs text-muted-foreground">最近测试</div>
          <div class="text-lg font-semibold">
            {{ stats.last_test_at ? formatDateTime(stats.last_test_at) : '—' }}
          </div>
        </div>
      </div>

      <Alert
        class="mb-3"
        message="文件、摘要与工具检查通过后显示“部分通过”。只有同一备份恢复出的隔离副本当前可查询，才显示“通过”。系统会自动检查该备份的就绪测试副本；可在克隆服务中创建隔离副本后重新校验。"
        show-icon
        type="info"
      />

      <Card class="mb-3" :body-style="{ padding: '16px' }" size="small" title="恢复校验策略">
        <Table
          :columns="policyColumns"
          :data-source="pagedPolicies"
          :locale="{ emptyText: '暂无恢复校验策略，点击右上角新建' }"
          :pagination="false"
          :row-key="(row: any) => row.id"
          :scroll="pagedPolicies.length > 0 ? { x: 900 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'instance'">
              <div class="font-medium">{{ instanceName(record) }}</div>
              <div class="text-xs text-muted-foreground">{{ record.db_type || '-' }}</div>
            </template>
            <template v-else-if="column.key === 'recovery_pool'">
              {{ record.recovery_pool || '—' }}
            </template>
            <template v-else-if="column.key === 'schedule'">
              {{ verifyScheduleLabel(record) }}
            </template>
            <template v-else-if="column.key === 'clone_retention_min'">
              {{ record.clone_retention_min || 0 }}
            </template>
            <template v-else-if="column.key === 'enabled'">
              <Tag :color="record.enabled ? 'success' : 'default'">
                {{ record.enabled ? '启用' : '停用' }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'last_run'">
              <template v-if="record.last_run_at">
                <div>{{ formatDateTime(record.last_run_at) }}</div>
                <StatusTag :status="record.last_status || 'never'" />
              </template>
              <span v-else class="text-muted-foreground">—</span>
            </template>
            <template v-else-if="column.key === 'actions'">
              <Button size="small" @click="runVerify(record.id)">校验</Button>
              <Button class="ml-1" size="small" @click="openPolicyModal(record.id)">
                编辑
              </Button>
              <Button
                class="ml-1"
                danger
                size="small"
                @click="deletePolicy(record)"
              >
                删除
              </Button>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] ?? '-' }}
            </template>
          </template>
        </Table>
        <div class="mt-3 flex justify-end">
          <Pagination
            v-model:current="policyPage"
            :page-size="PAGE_SIZE"
            :show-size-changer="false"
            :total="policies.length"
          />
        </div>
      </Card>

      <Card :body-style="{ padding: '16px' }" size="small" title="恢复测试报告">
        <Table
          :columns="reportColumns"
          :data-source="pagedReports"
          :locale="{ emptyText: '暂无恢复测试报告' }"
          :pagination="false"
          :row-key="(row: any) => row.id"
          :scroll="pagedReports.length > 0 ? { x: 1000 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'instance'">
              <div class="font-medium">{{ instanceName(record) }}</div>
              <div class="text-xs text-muted-foreground">
                {{ record.policy_name || '-' }}
              </div>
            </template>
            <template v-else-if="column.key === 'status'">
              <StatusTag :status="record.status" />
              <div class="text-xs text-muted-foreground">
                {{ verifyEvidenceTitle(record) }}
              </div>
            </template>
            <template v-else-if="column.key === 'duration'">
              {{ formatDuration(record.duration_sec) }}
            </template>
            <template v-else-if="column.key === 'cleaned'">
              <Tag :color="record.cleaned ? 'success' : 'default'">
                {{ record.cleaned ? '已清理' : '待清理' }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'created_at'">
              {{ record.created_at ? formatDateTime(record.created_at) : '-' }}
            </template>
            <template v-else-if="column.key === 'message'">
              <span class="break-all">{{ record.message || '-' }}</span>
              <Button
                v-if="!record.cleaned"
                class="ml-1"
                size="small"
                type="link"
                @click="cleanReport(record)"
              >
                标记清理
              </Button>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] ?? '-' }}
            </template>
          </template>
        </Table>
        <div class="mt-3 flex justify-end">
          <Pagination
            v-model:current="reportPage"
            :page-size="PAGE_SIZE"
            :show-size-changer="false"
            :total="reports.length"
          />
        </div>
      </Card>
    </Spin>

    <Modal
      v-model:open="modalOpen"
      :title="modalTitle"
      :width="760"
      @cancel="modalOpen = false"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <label class="mb-1 block text-sm">策略名称 *</label>
          <Input v-model:value="form.name" placeholder="例如：MySQL 每日恢复校验" />
        </div>
        <div>
          <label class="mb-1 block text-sm">备份任务 *</label>
          <Select
            v-model:value="form.task_id"
            class="w-full"
            :options="taskOptions"
            placeholder="请选择备份任务"
          />
        </div>
        <div>
          <label class="mb-1 block text-sm">恢复池 / 恢复目录</label>
          <Input
            v-model:value="form.recovery_pool"
            placeholder="用于存放临时恢复文件的目录"
          />
        </div>
        <div>
          <label class="mb-1 block text-sm">调度类型 *</label>
          <Select
            v-model:value="form.schedule_type"
            class="w-full"
            :options="[
              { label: '手动', value: 'manual' },
              { label: 'Cron 表达式', value: 'cron' },
              { label: '固定间隔(分钟)', value: 'interval' },
            ]"
          />
        </div>
        <div v-if="form.schedule_type === 'cron'">
          <label class="mb-1 block text-sm">Cron 表达式</label>
          <Input v-model:value="form.cron_expr" placeholder="0 2 * * 1" />
        </div>
        <div v-if="form.schedule_type === 'interval'">
          <label class="mb-1 block text-sm">间隔分钟数</label>
          <InputNumber
            v-model:value="form.interval_minutes"
            :min="5"
            class="w-full"
            placeholder="60"
          />
        </div>
        <div>
          <label class="mb-1 block text-sm">克隆保留（分钟）</label>
          <InputNumber
            v-model:value="form.clone_retention_min"
            :min="0"
            class="w-full"
          />
        </div>
        <div>
          <label class="mb-1 block text-sm">自动演练等待上限（分钟）</label>
          <InputNumber
            v-model:value="form.auto_test_timeout_min"
            :min="5"
            class="w-full"
          />
        </div>
        <div class="flex items-center gap-2 md:col-span-2">
          <Switch v-model:checked="form.auto_restore_test" />
          <span class="text-sm">
            自动恢复测试（无就绪副本时自动拉起演练副本并实启校验，完成后自动清理）
          </span>
        </div>
        <div class="flex items-center gap-2">
          <Switch v-model:checked="form.enabled" />
          <span class="text-sm">启用策略</span>
        </div>
      </div>

      <template #footer>
        <Button @click="modalOpen = false">取消</Button>
        <Button :loading="saving" type="primary" @click="savePolicy">保存</Button>
      </template>
    </Modal>
  </PageContainer>
</template>
