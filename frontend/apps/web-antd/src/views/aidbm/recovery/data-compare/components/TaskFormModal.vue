<script lang="ts" setup>
/**
 * 数据对比任务新建/编辑弹窗（源库 vs 恢复库）。
 */
import { computed, reactive, ref, watch } from 'vue';

import {
  Button,
  Checkbox,
  Input,
  InputNumber,
  Modal,
  Select,
  message,
} from 'ant-design-vue';

import * as recoveryApi from '#/api/aidbm/recovery';

type Row = Record<string, any>;

const props = defineProps<{
  open: boolean;
  taskId: null | number | string;
}>();

const emit = defineEmits<{
  saved: [];
  'update:open': [value: boolean];
}>();

const form = reactive<Row>({});
const loading = ref(false);
const saving = ref(false);
const errorText = ref('');

const DB_TYPE_GROUPS = [
  {
    label: 'MySQL 协议族',
    options: [
      { label: 'MySQL', value: 'mysql' },
      { label: 'MariaDB', value: 'mariadb' },
      { label: 'TiDB', value: 'tidb' },
      { label: 'OceanBase（MySQL 租户）', value: 'oceanbase' },
    ],
  },
  {
    label: 'PostgreSQL 协议族',
    options: [
      { label: 'PostgreSQL', value: 'postgresql' },
      { label: '金仓 KingbaseES', value: 'kingbase' },
      { label: 'openGauss', value: 'opengauss' },
      { label: '磐维 PanWeiDB', value: 'panwei' },
      { label: '瀚高 HighGo', value: 'highgo' },
      { label: '优炫 UXDB', value: 'uxdb' },
    ],
  },
  {
    label: 'Oracle 协议族',
    options: [
      { label: 'Oracle', value: 'oracle' },
      { label: '达梦 DM8', value: 'dameng' },
    ],
  },
  {
    label: 'Microsoft SQL Server',
    options: [{ label: 'SQL Server', value: 'sqlserver' }],
  },
];

const title = computed(() => (props.taskId ? '编辑对比任务' : '新建对比任务'));

function blankForm(): Row {
  return {
    compare_level: 'standard',
    cron_expr: '',
    enable_checksum: false,
    enabled: true,
    interval_minutes: '',
    name: '',
    sample_rows: 100,
    schedule_type: 'manual',
    source_database: '',
    source_db_type: 'mysql',
    source_host: '',
    source_password: '',
    source_port: '',
    source_schema: '',
    source_username: '',
    tables: '',
    target_database: '',
    target_db_type: 'mysql',
    target_host: '',
    target_password: '',
    target_port: '',
    target_schema: '',
    target_username: '',
  };
}

function resetForm() {
  Object.keys(form).forEach((key) => {
    delete form[key];
  });
  Object.assign(form, blankForm());
}

async function loadTask(id: number | string) {
  loading.value = true;
  errorText.value = '';
  try {
    const res: any = await recoveryApi.getDataCompareTask(id);
    if (!res?.success) {
      throw new Error(res?.message || '加载任务失败');
    }
    const t = res.data || {};
    resetForm();
    for (const key of Object.keys(form)) {
      if (t[key] !== undefined && t[key] !== null) form[key] = t[key];
    }
    form.tables = Array.isArray(t.tables) ? t.tables.join(',') : '';
    form.source_password = '';
    form.target_password = '';
  } catch (error: any) {
    errorText.value = error?.message || '加载任务失败';
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    if (!open) return;
    resetForm();
    errorText.value = '';
    if (props.taskId) void loadTask(props.taskId);
  },
);

function close() {
  emit('update:open', false);
}

async function submit() {
  if (saving.value) return;
  if (!form.source_host || !form.target_host) {
    message.warning('请填写源/目标主机');
    return;
  }
  const payload: Row = {
    ...form,
    enable_checksum: Boolean(form.enable_checksum),
    enabled: Boolean(form.enabled),
    interval_minutes:
      form.interval_minutes === '' || form.interval_minutes === null
        ? null
        : Number.parseInt(String(form.interval_minutes), 10) || null,
    sample_rows: Number.parseInt(String(form.sample_rows), 10) || 0,
    source_port:
      form.source_port === '' || form.source_port === null
        ? null
        : Number.parseInt(String(form.source_port), 10) || null,
    tables: String(form.tables || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
    target_port:
      form.target_port === '' || form.target_port === null
        ? null
        : Number.parseInt(String(form.target_port), 10) || null,
  };
  if (!payload.source_password) delete payload.source_password;
  if (!payload.target_password) delete payload.target_password;
  saving.value = true;
  errorText.value = '';
  try {
    const res: any = props.taskId
      ? await recoveryApi.updateDataCompareTask(props.taskId, payload)
      : await recoveryApi.createDataCompareTask(payload);
    if (res?.success) {
      message.success(props.taskId ? '已更新' : '已创建');
      emit('saved');
      close();
    } else {
      errorText.value = res?.message || '保存失败';
      message.error(errorText.value);
    }
  } catch (error: any) {
    errorText.value = error?.message || '保存失败';
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <Modal
    :open="open"
    :title="title"
    :width="920"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <div class="space-y-3">
      <div class="grid grid-cols-2 gap-3 md:grid-cols-6">
        <div class="md:col-span-2">
          <label class="mb-1 block text-sm">任务名称 *</label>
          <Input
            v-model:value="form.name"
            placeholder="例如：恢复库 vs 生产库（每日）"
          />
        </div>
        <div class="md:col-span-2">
          <label class="mb-1 block text-sm">表清单（逗号分隔，留空=两端共有表）</label>
          <Input v-model:value="form.tables" placeholder="t1,t2,t3" />
        </div>
        <div>
          <label class="mb-1 block text-sm">校验级别</label>
          <Select
            v-model:value="form.compare_level"
            class="w-full"
            :options="[
              { label: '快检（行数+结构）', value: 'quick' },
              { label: '标准（行数+结构+校验和+随机抽样）', value: 'standard' },
              { label: '深度（行数+结构+主键全量归并）', value: 'deep' },
            ]"
          />
        </div>
        <div>
          <label class="mb-1 block text-sm">抽样行数</label>
          <InputNumber v-model:value="form.sample_rows" :min="0" class="w-full" />
        </div>
      </div>

      <div class="flex items-center gap-2">
        <Checkbox v-model:checked="form.enable_checksum">全表校验和</Checkbox>
        <span class="text-xs text-muted-foreground">
          校验级别说明：快检=行数+结构；标准=行数+结构+校验和+随机抽样；深度=行数+结构+主键全量归并
        </span>
      </div>

      <div
        v-for="side in (['source', 'target'] as const)"
        :key="side"
        class="rounded border p-3"
      >
        <div class="mb-2 text-sm font-semibold">
          {{ side === 'source' ? '生产库（源）' : '恢复库（目标）' }}
        </div>
        <div class="grid grid-cols-2 gap-2 md:grid-cols-6">
          <div class="md:col-span-2">
            <label class="mb-1 block text-xs">类型 *</label>
            <Select
              v-model:value="form[side + '_db_type']"
              class="w-full"
              :options="DB_TYPE_GROUPS"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs">主机 *</label>
            <Input v-model:value="form[side + '_host']" />
          </div>
          <div>
            <label class="mb-1 block text-xs">端口</label>
            <InputNumber
              v-model:value="form[side + '_port']"
              class="w-full"
              :min="1"
            />
          </div>
          <div>
            <label class="mb-1 block text-xs">用户名</label>
            <Input v-model:value="form[side + '_username']" />
          </div>
          <div>
            <label class="mb-1 block text-xs">密码</label>
            <Input
              v-model:value="form[side + '_password']"
              autocomplete="off"
              placeholder="留空不修改"
              type="password"
            />
          </div>
          <div class="md:col-span-2">
            <label class="mb-1 block text-xs">数据库 / 服务名</label>
            <Input v-model:value="form[side + '_database']" />
          </div>
          <div class="md:col-span-2">
            <label class="mb-1 block text-xs">Schema（PG/Oracle）</label>
            <Input v-model:value="form[side + '_schema']" />
          </div>
        </div>
      </div>

      <div class="grid grid-cols-2 gap-3 md:grid-cols-4">
        <div>
          <label class="mb-1 block text-sm">调度类型</label>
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
          <Input v-model:value="form.cron_expr" placeholder="0 3 * * 1" />
        </div>
        <div v-if="form.schedule_type === 'interval'">
          <label class="mb-1 block text-sm">间隔分钟数</label>
          <InputNumber
            v-model:value="form.interval_minutes"
            :min="5"
            class="w-full"
          />
        </div>
        <div class="flex items-center gap-2">
          <Checkbox v-model:checked="form.enabled">启用任务</Checkbox>
        </div>
      </div>

      <div v-if="loading" class="text-sm text-muted-foreground">正在加载任务…</div>
      <div v-if="errorText" class="text-sm text-danger">{{ errorText }}</div>
    </div>

    <template #footer>
      <Button @click="close">取消</Button>
      <Button :loading="saving" type="primary" @click="submit">保存</Button>
    </template>
  </Modal>
</template>
