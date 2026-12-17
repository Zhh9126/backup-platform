<script lang="ts" setup>
/**
 * SQL 导出面板（旧 sql_export_page.js + datamining.js 的 SQL 导出标签页）。
 * 被 /sql-export 隐藏页与数据挖掘的 SQL 导出标签页复用。
 * 支持：任务连接 / 手工连接、只读 SQL / 整表、CSV/TSV/SQL、批大小/最大行数/压缩，
 * 以及最近产物下载与（可选）删除。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  message,
  Modal,
  Select,
  Switch,
  Table,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import {
  asList,
  downloadByUrl,
  formatBytes,
  formatDateTime,
} from '#/utils/aidbm';

import { failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmSqlExportPanel' });

const props = withDefaults(
  defineProps<{
    /** 是否允许删除产物（旧 datamining 标签页无删除入口） */
    allowDelete?: boolean;
  }>(),
  { allowDelete: true },
);

const DB_FALLBACK = [
  'mysql', 'mariadb', 'postgresql', 'kingbase', 'opengauss', 'oracle', 'dameng',
];
const DEFAULT_PORTS: Record<string, number> = {
  mysql: 3306, mariadb: 3306, postgresql: 5432, kingbase: 54321, opengauss: 26000,
  panwei: 12800, oracle: 1521, dameng: 5236, highgo: 5866, uxdb: 5432, tidb: 4000,
  oceanbase: 2881,
};

const loading = ref(false);
const running = ref(false);
const tasks = ref<any[]>([]);
const dbTypes = ref<string[]>(DB_FALLBACK);
const items = ref<any[]>([]);
const listLoading = ref(false);
const rootDir = ref('');
const result = ref<Record<string, any> | null>(null);
const errorText = ref('');

const form = reactive<Record<string, any>>({
  source: 'task',
  task_id: undefined,
  mode: 'sql',
  fmt: 'csv',
  batch_size: 1000,
  max_rows: 0,
  compress: true,
  db_type: 'mysql',
  host: '',
  port: undefined as number | undefined,
  db: '',
  username: '',
  password: '',
  table: '',
  schema: '',
  where: '',
  order_by: '',
  columns: '',
  sql: '',
});

const dbTypeOptions = computed(() =>
  dbTypes.value.map((t) => ({ label: t, value: t })),
);
const taskOptions = computed(() =>
  tasks.value.map((t) => ({
    label: `${t.name}（${t.db_type || ''}${t.host ? ` ${t.host}` : ''}）`,
    value: t.id,
  })),
);
const isManual = computed(() => form.source === 'manual');
const isTableMode = computed(() => form.mode === 'table');

const listColumns = [
  { title: '文件', dataIndex: 'name', key: 'name' },
  { title: '大小', dataIndex: 'size_human', key: 'size_human', width: 110 },
  { title: '生成时间', dataIndex: 'created_at', key: 'created_at', width: 180 },
  { title: '操作', key: 'actions', width: 140 },
];

function showTotal(total: number): string {
  return `共 ${total} 条`;
}

function onDbTypeChange(value: any): void {
  const port = DEFAULT_PORTS[String(value)] ?? 0;
  if (port) form.port = port;
}

function onTaskChange(value: any): void {
  const t = tasks.value.find((x) => String(x.id) === String(value));
  if (!t) return;
  if (t.db_type) form.db_type = t.db_type;
}

async function loadDbTypes(): Promise<void> {
  try {
    const st = await api.getJdbcStatus();
    const list =
      (Array.isArray(st?.db_types) && st.db_types) ||
      (st?.native?.drivers ? Object.keys(st.native.drivers) : []);
    if (Array.isArray(list) && list.length > 0) {
      dbTypes.value = list.map((x: any) => String(x));
      if (!dbTypes.value.includes(form.db_type)) form.db_type = dbTypes.value[0] || 'mysql';
    }
  } catch {
    // 保持兜底列表
  }
}

async function loadTasks(): Promise<void> {
  try {
    const r = await api.getTaskList({
      db_type_exclude: 'file,vm,object_storage,synology,docker,k8s',
      limit: 300,
    });
    tasks.value = asList(r);
  } catch (error) {
    // 任务列表失败不阻塞手工模式
    console.warn('加载任务列表失败', error);
  }
}

async function loadList(): Promise<void> {
  listLoading.value = true;
  try {
    const r = await api.getSqlExportList(30);
    items.value = Array.isArray(r?.items) ? r.items : [];
    rootDir.value = String(r?.root || '');
  } catch (error) {
    toastError(error, '加载导出产物失败');
  } finally {
    listLoading.value = false;
  }
}

function collect(): Record<string, any> | null {
  const body: Record<string, any> = {
    mode: form.mode,
    fmt: form.fmt,
    batch_size: Number(form.batch_size) || 1000,
    max_rows: Number(form.max_rows) || 0,
    compress: !!form.compress,
    table: String(form.table || '').trim(),
  };
  if (form.source === 'task') {
    body.task_id = Number(form.task_id) || 0;
    if (!body.task_id) {
      message.warning('请选择备份任务');
      return null;
    }
  } else {
    body.db_type = form.db_type;
    body.host = String(form.host || '').trim();
    body.port = Number(form.port) || null;
    body.db = String(form.db || '').trim();
    body.username = String(form.username || '').trim();
    body.password = form.password || '';
    if (!body.host) {
      message.warning('请填写主机地址');
      return null;
    }
  }
  if (form.mode === 'sql') {
    body.sql = String(form.sql || '').trim();
    if (!body.sql) {
      message.warning('请填写只读 SQL');
      return null;
    }
  } else {
    body.schema = String(form.schema || '').trim();
    body.where = String(form.where || '').trim();
    body.order_by = String(form.order_by || '').trim();
    const cols = String(form.columns || '').trim();
    body.columns = cols
      ? cols.split(',').map((x) => x.trim()).filter(Boolean)
      : null;
    if (!body.table) {
      message.warning('整表导出需要填写表名');
      return null;
    }
  }
  if (form.fmt === 'sql' && !body.table) {
    message.warning('SQL（INSERT）格式必须填写目标表名');
    return null;
  }
  return body;
}

async function run(): Promise<void> {
  const body = collect();
  if (!body) return;
  running.value = true;
  errorText.value = '';
  result.value = null;
  try {
    const r = await api.runSqlExport(body);
    if (failBody(r, '导出失败')) return;
    result.value = r || {};
    message.success(`导出完成：${r?.rows ?? 0} 行`);
    await loadList();
  } catch (error) {
    toastError(error, '导出失败');
  } finally {
    running.value = false;
  }
}

function removeItem(row: any): void {
  Modal.confirm({
    title: '删除导出产物',
    content: `确认删除该导出产物「${row.name}」？`,
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.deleteSqlExport(String(row.name));
        if (failBody(r, '删除失败')) return;
        message.success('已删除');
        await loadList();
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

function download(row: any): void {
  const url = row.download_url || api.sqlExportDownloadUrl(String(row.name));
  downloadByUrl(url, String(row.name));
}

onMounted(async () => {
  loading.value = true;
  await Promise.all([loadDbTypes(), loadTasks(), loadList()]);
  loading.value = false;
});
</script>

<template>
  <div>
    <Card size="small" class="mb-3" :loading="loading" title="导出参数">
      <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-xs text-gray-500">连接来源</div>
          <Select
            v-model:value="form.source"
            :options="[
              { label: '从备份任务带入', value: 'task' },
              { label: '手工填写连接', value: 'manual' },
            ]"
            class="w-full"
          />
        </div>
        <div v-if="!isManual" class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">备份任务</div>
          <Select
            v-model:value="form.task_id"
            :options="taskOptions"
            placeholder="请选择任务"
            show-search
            option-filter-prop="label"
            class="w-full"
            @change="onTaskChange"
          />
        </div>
        <div v-if="isManual">
          <div class="mb-1 text-xs text-gray-500">库型</div>
          <Select
            v-model:value="form.db_type"
            :options="dbTypeOptions"
            class="w-full"
            @change="onDbTypeChange"
          />
        </div>
        <template v-if="isManual">
          <div>
            <div class="mb-1 text-xs text-gray-500">主机</div>
            <Input v-model:value="form.host" placeholder="127.0.0.1" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">端口</div>
            <InputNumber v-model:value="form.port" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">库 / 实例</div>
            <Input v-model:value="form.db" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">用户名</div>
            <Input v-model:value="form.username" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">密码</div>
            <Input v-model:value="form.password" type="password" autocomplete="off" />
          </div>
        </template>
      </div>

      <div class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-5">
        <div>
          <div class="mb-1 text-xs text-gray-500">导出方式</div>
          <Select
            v-model:value="form.mode"
            :options="[
              { label: '自定义 SQL（只读）', value: 'sql' },
              { label: '整表导出', value: 'table' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">格式</div>
          <Select
            v-model:value="form.fmt"
            :options="[
              { label: 'CSV', value: 'csv' },
              { label: 'TSV', value: 'tsv' },
              { label: 'SQL（INSERT）', value: 'sql' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">批大小</div>
          <InputNumber v-model:value="form.batch_size" :min="1" :max="20000" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">最大行数（0=不限）</div>
          <InputNumber v-model:value="form.max_rows" :min="0" class="w-full" />
        </div>
        <div class="flex items-end pb-1">
          <label class="flex items-center gap-2 text-xs">
            <Switch v-model:checked="form.compress" size="small" /> gzip 压缩
          </label>
        </div>
      </div>

      <div class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-xs text-gray-500">表名（整表 / INSERT 目标表）</div>
          <Input v-model:value="form.table" placeholder="orders" />
        </div>
        <template v-if="isTableMode">
          <div>
            <div class="mb-1 text-xs text-gray-500">Schema（可选）</div>
            <Input v-model:value="form.schema" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">WHERE（可选）</div>
            <Input v-model:value="form.where" placeholder="created_at > '2026-01-01'" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">ORDER BY（可选）</div>
            <Input v-model:value="form.order_by" placeholder="id" />
          </div>
          <div class="md:col-span-4">
            <div class="mb-1 text-xs text-gray-500">列（逗号分隔，可空）</div>
            <Input v-model:value="form.columns" placeholder="id,name,amount" />
          </div>
        </template>
      </div>

      <div v-if="!isTableMode" class="mt-3">
        <div class="mb-1 text-xs text-gray-500">只读 SQL（单条 SELECT / WITH / SHOW / DESCRIBE / EXPLAIN）</div>
        <Input.TextArea
          v-model:value="form.sql"
          :rows="4"
          class="font-mono"
          placeholder="SELECT id, name FROM t WHERE id < 100"
        />
        <div class="mt-1 text-xs text-gray-500">仅允许单条只读语句；写操作会被后端拒绝。</div>
      </div>

      <div class="mt-3 flex flex-wrap items-center gap-2">
        <Button type="primary" :loading="running" @click="run">开始导出</Button>
        <Button @click="loadList">刷新产物列表</Button>
        <span class="text-xs text-gray-500">
          导出使用服务端游标分批取数；大结果集可能持续一段时间，请勿关闭页面。
        </span>
      </div>

      <Alert
        v-if="errorText"
        class="mt-3"
        type="error"
        show-icon
        :message="errorText"
      />
      <Alert
        v-if="result"
        class="mt-3"
        type="success"
        show-icon
        :message="`导出完成：${result.name || ''}（${result.size_human || formatBytes(result.bytes)}，${result.rows ?? '?'} 行）`"
      >
        <template #description>
          <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs">
            <span>耗时 {{ result.elapsed_sec ?? '-' }}s</span>
            <span>批数 {{ result.batches ?? '-' }}</span>
            <span>服务端游标 {{ result.server_side ? '是' : '否（已降级）' }}</span>
            <span>截断 {{ result.truncated ? '是' : '否' }}</span>
            <span>列：{{ (result.columns || []).join(', ') || '-' }}</span>
            <Button
              type="link"
              size="small"
              @click="download({ name: result.name, download_url: result.download_url })"
            >
              立即下载
            </Button>
          </div>
        </template>
      </Alert>
    </Card>

    <Card size="small" title="最近产物">
      <template #extra>
        <span class="text-xs text-gray-500 break-all">{{ rootDir }}</span>
      </template>
      <Table
        :columns="listColumns"
        :data-source="items"
        :loading="listLoading"
        :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
        row-key="name"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'name'">
            <span class="font-mono text-xs break-all">{{ record.name }}</span>
          </template>
          <template v-else-if="column.key === 'size_human'">
            {{ record.size_human || formatBytes(record.bytes) }}
          </template>
          <template v-else-if="column.key === 'created_at'">
            {{ formatDateTime(record.created_at) }}
          </template>
          <template v-else-if="column.key === 'actions'">
            <div class="flex gap-1">
              <Button size="small" @click="download(record)">下载</Button>
              <Button v-if="props.allowDelete" size="small" danger @click="removeItem(record)">
                删除
              </Button>
            </div>
          </template>
        </template>
      </Table>
    </Card>
  </div>
</template>
