<script lang="ts" setup>
/**
 * 特殊恢复（/scan-fs）：无备份目录救援 —— 实例发现 → 只读扫描 → 恢复单元/清单勾选 →
 * 逐文件 SFTP 拉回（sha256 对账）或整目录 tar 流式打包拉回。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import { useAccessStore } from '@vben/stores';

import {
  Alert,
  Button,
  Card,
  Checkbox,
  Input,
  InputNumber,
  Pagination,
  Select,
  Spin,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { PageContainer } from '#/components/aidbm';
import { asList, formatBytes, formatDateTime, getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

type Row = Record<string, any>;

const FILE_PAGE_SIZE = 20;
const MAX_PER_REQ = 200;

const accessStore = useAccessStore();
const canManage = computed(() =>
  (accessStore.accessCodes || []).includes('backup.task.manage'),
);

const tasks = ref<Row[]>([]);
const taskId = ref('');
const host = ref('');
const port = ref(22);
const user = ref('root');
const password = ref('');
const roots = ref(
  '/u01, /opt/oracle, /oradata, /data, /var/lib/mysql, /var/lib/postgresql, /opt/Kingbase, /dm/data, /var/opt/mssql, /var/lib/redis, /var/lib/mongo',
);
const maxFiles = ref(5000);
const includeInstanceDirs = ref(true);

const scanning = ref(false);
const instancesLoading = ref(false);
const statusInfo = reactive<{ kind: string; text: string }>({
  kind: 'muted',
  text: '尚未扫描。',
});
const warnings = ref<string[]>([]);
const volumes = ref<Row[]>([]);
const units = ref<Row[]>([]);
const cover = ref<Row[]>([]);
const files = ref<Row[]>([]);

const keyword = ref('');
const kindFilter = ref('');
const keyOnly = ref(false);
const dbFilter = ref('');
const filePage = ref(1);
const selectedPaths = ref<string[]>([]);

const pulling = ref(false);
const pullProgress = ref('');
const pullError = ref('');
const pullResult = ref<null | Row>(null);
const treeResult = ref<null | Row>(null);
const treeError = ref('');
const busyTree = reactive<Record<string, boolean>>({});

const KIND: Record<string, string> = {
  backup_artifact: '备份产物',
  db_config: '配置文件',
  db_control: '控制文件',
  db_data: '数据文件',
  db_log: '日志 / WAL / binlog',
  file: '普通文件',
};

const SRC_LABEL: Record<string, string> = {
  process: '运行进程',
  oratab: '/etc/oratab',
  dir: '目录探测',
  scan: '扫描发现',
};

const DB_COLOR: Record<string, string> = {
  oracle: 'error',
  mysql: 'processing',
  mariadb: 'processing',
  postgresql: 'cyan',
  kingbase: 'blue',
  opengauss: 'blue',
  dameng: 'warning',
  mssql: 'default',
  redis: 'error',
  mongodb: 'success',
  sqlite: 'default',
};

const taskOptions = computed(() => [
  { label: '不使用任务（下方直填主机）', value: '' },
  ...tasks.value.map((t: Row) => ({
    label: `${t.name || t.task_name || `任务 ${t.id}`} · ${t.host || '-'}`,
    value: String(t.id),
  })),
]);

const dbOptions = computed(() => {
  const types: Record<string, string> = {};
  for (const f of files.value) {
    if (f.db_type && f.db_type !== 'unknown') {
      types[f.db_type] = f.db_label || f.db_type;
    }
  }
  return [
    { label: '全部库型', value: '' },
    ...Object.keys(types)
      .sort()
      .map((k) => ({ label: types[k] || k, value: k })),
  ];
});

const filteredFiles = computed(() => {
  const kw = keyword.value.toLowerCase();
  const kind = kindFilter.value;
  const db = dbFilter.value;
  return files.value.filter(
    (f: Row) =>
      (!kind || f.kind === kind) &&
      (!db || f.db_type === db) &&
      (!keyOnly.value || f.key) &&
      (!kw ||
        String(f.path || '').toLowerCase().includes(kw) ||
        String(KIND[f.kind] || '').toLowerCase().includes(kw) ||
        String(f.db_label || '').toLowerCase().includes(kw)),
  );
});

const pagedFiles = computed(() => {
  const start = (filePage.value - 1) * FILE_PAGE_SIZE;
  return filteredFiles.value.slice(start, start + FILE_PAGE_SIZE);
});

const fileColumns: any[] = [
  { key: 'path', title: '路径' },
  { key: 'db_type', title: '库型', width: 120 },
  { key: 'kind', title: '识别类型', width: 150 },
  { key: 'size', title: '大小', width: 100 },
  { key: 'mtime', title: '修改时间', width: 170 },
];

const volumeColumns: any[] = [
  { dataIndex: 'name', key: 'name', title: '设备' },
  { dataIndex: 'type', key: 'type', title: '类型', width: 90 },
  { dataIndex: 'size', key: 'size', title: '容量', width: 100 },
  { key: 'fstype', title: '文件系统', width: 100 },
  { dataIndex: 'mountpoint', key: 'mountpoint', title: '挂载点' },
];

const unitColumns: any[] = [
  { key: 'db_type', title: '库型', width: 110 },
  { dataIndex: 'name', key: 'name', title: '实例', width: 110 },
  { key: 'datadir', title: '数据目录 / 安装目录' },
  { dataIndex: 'port', key: 'port', title: '端口', width: 80 },
  { key: 'source', title: '线索', width: 100 },
  { key: 'files', title: '采样 / 总文件', width: 120 },
  { key: 'action', title: '操作', width: 100 },
];

const coverColumns: any[] = [
  { dataIndex: 'root', key: 'root', title: '扫描根目录' },
  { key: 'source', title: '来源', width: 110 },
  { key: 'total_files', title: '真实文件总数', width: 120 },
  { dataIndex: 'sampled', key: 'sampled', title: '本次采样', width: 100 },
  { key: 'total_bytes', title: '目录大小', width: 110 },
  { key: 'complete', title: '完整性', width: 160 },
];

const rowSelection = computed<any>(() => ({
  onChange: (keys: Array<number | string>) => {
    selectedPaths.value = keys.map(String);
  },
  preserveSelectedRowKeys: true,
  selectedRowKeys: selectedPaths.value,
}));

function setStatus(text: string, bad = false) {
  statusInfo.text = text;
  statusInfo.kind = bad
    ? 'danger'
    : text.includes('完成')
      ? 'success'
      : 'muted';
}

function buildPayload(): null | Row {
  const body: Row = {
    include_instance_dirs: includeInstanceDirs.value,
    max_files: Number(maxFiles.value) || 5000,
    roots: String(roots.value || '')
      .split(/[\n,]+/)
      .map((x) => x.trim())
      .filter(Boolean),
  };
  if (taskId.value) {
    body.task_id = Number.parseInt(taskId.value, 10);
  } else {
    const h = host.value.trim();
    if (!h) {
      message.warning('请选择备份任务，或填写主机 IP');
      return null;
    }
    body.host = h;
    body.ssh_port = Number(port.value) || 22;
    body.ssh_user = user.value.trim() || 'root';
    if (password.value) body.ssh_password = password.value;
  }
  return body;
}

async function loadTasks() {
  try {
    const res = await recoveryApi.getTasks({ skipErrorMessage: true } as any);
    tasks.value = asList<Row>(res);
  } catch {
    tasks.value = [];
  }
}

async function scan() {
  if (scanning.value) return;
  const body = buildPayload();
  if (!body) return;
  scanning.value = true;
  setStatus('正在通过 SSH 只读扫描远端文件系统…');
  try {
    const res: any = await recoveryApi.scanFsScan(body, {
      skipErrorMessage: true,
      timeout: 0,
    } as any);
    if (res?.ok === false || res?.error) throw new Error(res?.error || '扫描失败');
    volumes.value = Array.isArray(res?.volumes) ? res.volumes : [];
    units.value = Array.isArray(res?.units) ? res.units : [];
    cover.value = Array.isArray(res?.per_root) ? res.per_root : [];
    warnings.value = Array.isArray(res?.warnings) ? res.warnings : [];
    files.value = Array.isArray(res?.files) ? res.files : [];
    selectedPaths.value = [];
    filePage.value = 1;
    dbFilter.value = '';
    keyword.value = '';
    kindFilter.value = '';
    keyOnly.value = false;

    const types = res?.db_types || {};
    const typeText = Object.keys(types)
      .map((k) => `${k} ${types[k]}`)
      .join('、');
    const miss = (res?.db_types_declared || []).filter(
      (t: string) => !(t in types),
    );
    const parts = [
      `扫描完成：共 ${res?.file_count || 0} 个文件`,
      typeText ? `识别到 ${typeText}` : '',
      `实例 ${res?.instance_count || 0} 个`,
      res?.roots_auto?.length ? `自动纳入实例目录 ${res.roots_auto.length} 个` : '',
      res?.truncated ? '（存在目录被截断，见覆盖情况）' : '',
      miss.length ? `（${miss.join('/')} 未见数据文件）` : '',
      `主机 ${res?.host || '-'}`,
      `耗时 ${res?.scan_seconds || 0}s`,
    ].filter(Boolean);
    setStatus(parts.join('，').replace('，主机', '；主机').replace('，耗时', '。耗时'));
  } catch (error: any) {
    setStatus(`扫描失败：${getErrorMessage(error, '未知错误')}`, true);
  } finally {
    scanning.value = false;
  }
}

async function loadInstances() {
  if (instancesLoading.value) return;
  const body = buildPayload();
  if (!body) return;
  instancesLoading.value = true;
  setStatus('正在探测本机数据库实例（全库型）…');
  try {
    const res: any = await recoveryApi.scanFsInstances(body);
    if (res?.ok === false || res?.error) throw new Error(res?.error || '实例探测失败');
    const list = Array.isArray(res?.instances) ? res.instances : [];
    units.value = list.map((it: Row) => ({
      datadir: it.datadir,
      db_label: it.db_label,
      db_type: it.db_type,
      files_total: null,
      hint: '',
      name: it.name,
      port: it.port,
      sampled: 0,
      source: it.source,
    }));
    const types = (res?.db_types || []).join('、');
    setStatus(
      `实例清单完成：发现 ${res?.instance_count || 0} 个实例${types ? `（${types}）` : ''}；${res?.method || ''}`,
    );
  } catch (error: any) {
    setStatus(`实例探测失败：${getErrorMessage(error, '未知错误')}`, true);
  } finally {
    instancesLoading.value = false;
  }
}

function selectAllFiltered() {
  const paths = filteredFiles.value.map((f: Row) => String(f.path));
  const allSelected =
    paths.length > 0 && paths.every((p) => selectedPaths.value.includes(p));
  if (allSelected) {
    const remove = new Set(paths);
    selectedPaths.value = selectedPaths.value.filter((p) => !remove.has(p));
  } else {
    selectedPaths.value = Array.from(new Set([...selectedPaths.value, ...paths]));
  }
}

async function pullSelected() {
  if (pulling.value) {
    setStatus('上一批拉回仍在进行中…', true);
    return;
  }
  const paths = [...selectedPaths.value];
  if (paths.length === 0) {
    setStatus('请先勾选要拉回的对象', true);
    return;
  }
  pulling.value = true;
  pullError.value = '';
  treeResult.value = null;
  pullResult.value = null;
  const done: Row[] = [];
  const failures: Row[] = [];
  let bytes = 0;
  let resumed = 0;
  let cached = 0;
  let dest = '';
  try {
    for (let i = 0; i < paths.length; i += MAX_PER_REQ) {
      const chunk = paths.slice(i, i + MAX_PER_REQ);
      pullProgress.value = `正在拉回 ${paths.length} 个对象，第 ${Math.floor(i / MAX_PER_REQ) + 1} 批（${chunk.length} 个）… 已传 ${formatBytes(bytes)}`;
      const body = buildPayload();
      if (!body) throw new Error('缺少任务或主机信息');
      body.paths = chunk;
      body.dest_dir = '';
      body.max_bytes = 2 * 1024 * 1024 * 1024;
      const res: any = await recoveryApi.scanFsPull(body, {
        skipErrorMessage: true,
        timeout: 0,
      } as any);
      if (res?.ok === false || res?.error) {
        throw new Error(res?.error || '拉回失败');
      }
      done.push(...(Array.isArray(res?.pulled) ? res.pulled : []));
      failures.push(...(Array.isArray(res?.failures) ? res.failures : []));
      bytes += Number(res?.bytes || 0);
      resumed += Number(res?.resumed_count || 0);
      cached += Number(res?.cached_count || 0);
      if (res?.dest) dest = res.dest;
    }
    pullProgress.value = '';
    pullResult.value = {
      bytes,
      cached_count: cached,
      dest,
      failures,
      pulled: done,
      pulled_count: done.length,
      resumed_count: resumed,
    };
    setStatus(
      `拉回完成：成功 ${done.length} 个对象${failures.length ? `，失败 ${failures.length} 个（见下方失败项）` : ''}（逐文件 sha256 已对账）`,
      failures.length > 0,
    );
  } catch (error: any) {
    pullProgress.value = '';
    pullError.value = `拉回失败：${getErrorMessage(error, '未知错误')}`;
    setStatus(pullError.value, true);
  } finally {
    pulling.value = false;
  }
}

async function pullTree(dir: string) {
  if (!dir) {
    setStatus('该条目没有数据目录可打包', true);
    return;
  }
  if (busyTree[dir]) {
    setStatus('该目录正在打包中…', true);
    return;
  }
  busyTree[dir] = true;
  treeResult.value = null;
  treeError.value = '';
  pullError.value = '';
  setStatus(`正在远端打包目录（tar 流式）并拉回：${dir}…大目录可能要几分钟到几十分钟，请勿关闭页面。`);
  try {
    const body = buildPayload();
    if (!body) throw new Error('缺少任务或主机信息');
    body.dirs = [dir];
    body.dest_dir = '';
    const res: any = await recoveryApi.scanFsPullTree(body, {
      skipErrorMessage: true,
      timeout: 0,
    } as any);
    if (res?.ok === false || res?.error) throw new Error(res?.error || '目录打包失败');
    treeResult.value = res;
    setStatus(
      `目录打包完成：${res?.tree_count || 0} 个（tar 已做结构校验）`,
      Number(res?.failed_count || 0) > 0,
    );
  } catch (error: any) {
    treeError.value = `目录打包失败：${getErrorMessage(error, '未知错误')}`;
    setStatus(treeError.value, true);
  } finally {
    delete busyTree[dir];
  }
}

function dbTagColor(dbType: string): string {
  return DB_COLOR[dbType] || 'default';
}

function dbBadgeLabel(u: Row): string {
  if (!u.db_type || u.db_type === 'unknown') return '未识别';
  return u.db_label || u.db_type;
}

function filesCell(u: Row): string {
  if (u.files_total === null || u.files_total === undefined) return '未知';
  return `${Number(u.sampled || 0)} / ${u.files_total}`;
}

function filesCellClass(u: Row): string {
  if (u.files_total === null || u.files_total === undefined) return 'text-muted-foreground';
  return Number(u.sampled || 0) < u.files_total ? 'text-danger font-medium' : 'text-muted-foreground';
}

function coverSource(r: Row): string {
  return r.auto ? '实例目录' : '默认/指定';
}

function coverComplete(r: Row): { color: string; label: string } {
  if (r.count_failed) return { color: 'warning', label: '统计失败' };
  if (r.truncated) {
    return { color: 'error', label: `已截断（${r.sampled} / ${r.total_files}）` };
  }
  return { color: 'success', label: '完整' };
}

function mtimeText(ts: any): string {
  if (!ts) return '-';
  return formatDateTime(Number(ts) * 1000);
}

onMounted(() => {
  void loadTasks();
});
</script>

<template>
  <PageContainer title="特殊恢复">
    <template #subtitle>
      常规恢复不可用时的最后手段：只读扫描目标主机，把残留的原始数据文件 / 日志 / 控制文件拉回平台，交由人工或既有工具装载；已覆盖 Oracle、MySQL / MariaDB、PostgreSQL、金仓、openGauss、达梦、SQL Server、Redis、MongoDB、SQLite。
    </template>

    <Alert class="mb-3" show-icon type="error">
      <template #message>
        <div class="font-semibold">这是「特殊恢复」，不属于常规恢复链路</div>
        <div class="mt-1 grid grid-cols-1 gap-2 text-sm md:grid-cols-2">
          <div>
            <b>能做</b>
            <ul class="mb-0 list-disc pl-5">
              <li>SSH 只读扫描（lsblk / blkid / find / ps / oratab），零安装、零 agent</li>
              <li>按库型识别残留的数据文件、WAL / redo / binlog、控制文件与配置文件</li>
              <li>列出本机运行中的数据库实例（含数据目录与端口），进程已退出时按常见目录兜底</li>
              <li>勾选后经 SFTP 拉回平台并逐文件计算 sha256（可核对完整性）</li>
            </ul>
          </div>
          <div>
            <b>不能做</b>
            <ul class="mb-0 list-disc pl-5">
              <li>不读裸块设备、不做扇区级数据雕刻，已覆盖的块无法找回</li>
              <li><b>不自动修复数据库一致性</b>：需按库型各自前滚（Oracle RMAN、MySQL redo/binlog、PG/金仓/openGauss WAL、达梦 dmrman、SQL Server 事务日志、Redis RDB/AOF）</li>
              <li>不会在目标主机写入或删除任何东西（只有「拉回」动作会落平台侧）</li>
            </ul>
          </div>
        </div>
      </template>
    </Alert>

    <Alert
      v-if="!canManage"
      class="mb-3"
      message="当前账号缺少 backup.task.manage 权限：可查看页面，但扫描 / 实例清单 / 拉回 / 打包操作不可用（后端同样会拒绝）。"
      show-icon
      type="warning"
    />

    <Card class="mb-3" :body-style="{ padding: '16px' }" size="small" title="1. 选择扫描来源">
      <div class="grid grid-cols-1 gap-3 md:grid-cols-12">
        <div class="md:col-span-4">
          <label class="mb-1 block text-sm">复用备份任务凭据</label>
          <Select
            v-model:value="taskId"
            class="w-full"
            :options="taskOptions"
            placeholder="不使用任务（下方直填主机）"
          />
          <div class="mt-1 text-xs text-muted-foreground">
            选中后 SSH 凭据复用该任务；「实例清单」也基于所选任务。
          </div>
        </div>
        <div class="md:col-span-3">
          <label class="mb-1 block text-sm">主机 IP</label>
          <Input v-model:value="host" placeholder="不选任务时必填" />
        </div>
        <div class="md:col-span-1">
          <label class="mb-1 block text-sm">SSH 端口</label>
          <InputNumber v-model:value="port" class="w-full" :max="65535" :min="1" />
        </div>
        <div class="md:col-span-2">
          <label class="mb-1 block text-sm">SSH 用户</label>
          <Input v-model:value="user" />
        </div>
        <div class="md:col-span-2">
          <label class="mb-1 block text-sm">SSH 密码</label>
          <Input
            v-model:value="password"
            autocomplete="off"
            placeholder="仅本次请求使用"
            type="password"
          />
        </div>
      </div>

      <div class="mt-3 grid grid-cols-1 items-end gap-3 md:grid-cols-12">
        <div class="md:col-span-7">
          <label class="mb-1 block text-sm">
            扫描根目录（逗号或换行分隔，须为绝对路径）
          </label>
          <textarea v-model="roots" class="ant-input" rows="2"></textarea>
          <div class="mt-1 text-xs text-muted-foreground">
            最多 20 个；禁止 <code>..</code> 与 shell 元字符。不存在的目录会被跳过（已预置主流库型的默认数据目录）。
          </div>
        </div>
        <div class="md:col-span-2">
          <label class="mb-1 block text-sm">最大文件数</label>
          <InputNumber v-model:value="maxFiles" class="w-full" :min="1" />
          <Checkbox v-model:checked="includeInstanceDirs" class="mt-2">
            纳入实例数据目录
          </Checkbox>
        </div>
        <div class="flex flex-wrap gap-2 md:col-span-3">
          <Button
            v-if="canManage"
            :loading="scanning"
            type="primary"
            @click="scan"
          >
            只读扫描
          </Button>
          <Button
            v-if="canManage"
            :loading="instancesLoading"
            @click="loadInstances"
          >
            实例清单
          </Button>
        </div>
      </div>
    </Card>

    <div
      class="mb-3 text-sm"
      :class="{
        'text-danger': statusInfo.kind === 'danger',
        'text-success': statusInfo.kind === 'success',
        'text-muted-foreground': statusInfo.kind === 'muted',
      }"
    >
      {{ statusInfo.text }}
    </div>

    <Alert v-if="warnings.length > 0" class="mb-3" show-icon type="warning">
      <template #message>
        <div class="font-semibold">扫描告警</div>
        <ul class="mb-0 list-disc pl-5">
          <li v-for="(w, i) in warnings" :key="i">{{ w }}</li>
        </ul>
      </template>
    </Alert>

    <div class="mb-3 grid grid-cols-1 gap-3 lg:grid-cols-12">
      <Card
        class="lg:col-span-5"
        :body-style="{ padding: '16px' }"
        size="small"
        title="2. 卷 / 挂载点"
      >
        <Table
          :columns="volumeColumns"
          :data-source="volumes"
          :locale="{
            emptyText: '远端未返回卷信息（lsblk -J 不可用时会回退 blkid）',
          }"
          :pagination="false"
          :row-key="(row: any) => `${row.name}-${row.mountpoint}`"
          :scroll="volumes.length > 0 ? { x: 520 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'fstype'">
              {{ record.fstype || record.raw || '-' }}
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] || '-' }}
            </template>
          </template>
        </Table>
      </Card>

      <Card
        class="lg:col-span-7"
        :body-style="{ padding: '16px' }"
        size="small"
        title="恢复单元（实例 / 数据目录）"
      >
        <Table
          :columns="unitColumns"
          :data-source="units"
          :locale="{
            emptyText: '点「实例清单」或「只读扫描」查询（未发现数据库实例）',
          }"
          :pagination="false"
          :row-key="(row: any) => `${row.db_type}-${row.name}-${row.datadir}`"
          :scroll="units.length > 0 ? { x: 900 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'db_type'">
              <Tag :color="dbTagColor(record.db_type)">{{ dbBadgeLabel(record) }}</Tag>
            </template>
            <template v-else-if="column.key === 'name'">
              {{ record.name || '-' }}
            </template>
            <template v-else-if="column.key === 'datadir'">
              <span class="break-all" :title="record.hint || ''">
                {{ record.datadir || '-' }}
              </span>
            </template>
            <template v-else-if="column.key === 'port'">
              {{ record.port || '-' }}
            </template>
            <template v-else-if="column.key === 'source'">
              {{ SRC_LABEL[record.source] || record.source || '-' }}
            </template>
            <template v-else-if="column.key === 'files'">
              <span
                :class="filesCellClass(record)"
                :title="
                  record.files_total !== null &&
                  record.files_total !== undefined &&
                  Number(record.sampled || 0) < record.files_total
                    ? '该目录未完整列举（配额截断），请用「目录整体拉回」'
                    : ''
                "
              >
                {{ filesCell(record) }}
              </span>
            </template>
            <template v-else-if="column.key === 'action'">
              <Button
                v-if="record.datadir && canManage"
                :loading="Boolean(busyTree[record.datadir])"
                size="small"
                @click="pullTree(record.datadir)"
              >
                打包拉回
              </Button>
              <span v-else-if="record.datadir" class="text-xs text-muted-foreground">
                无权限
              </span>
              <span v-else class="text-xs text-muted-foreground">无目录</span>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] || '-' }}
            </template>
          </template>
        </Table>
      </Card>
    </div>

    <Card
      class="mb-3"
      :body-style="{ padding: '16px' }"
      size="small"
      title="扫描覆盖情况"
    >
      <Table
        :columns="coverColumns"
        :data-source="cover"
        :locale="{
          emptyText: '扫描后显示（被截断的目录必须用「打包拉回」，清单本身不完整）',
        }"
        :pagination="false"
        :row-key="(row: any) => row.root"
        :scroll="cover.length > 0 ? { x: 760 } : undefined"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'source'">
            <Tag :color="record.auto ? 'processing' : 'default'">
              {{ coverSource(record) }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'total_files'">
            {{ record.total_files === null || record.total_files === undefined ? '-' : record.total_files }}
          </template>
          <template v-else-if="column.key === 'sampled'">
            {{ record.sampled }}
          </template>
          <template v-else-if="column.key === 'total_bytes'">
            {{ record.total_bytes === null || record.total_bytes === undefined ? '-' : formatBytes(record.total_bytes) }}
          </template>
          <template v-else-if="column.key === 'complete'">
            <Tag
              :color="coverComplete(record).color"
              :title="record.count_failed ? String(record.count_failed) : ''"
            >
              {{ coverComplete(record).label }}
            </Tag>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] || '-' }}
          </template>
        </template>
      </Table>
    </Card>

    <Card
      class="mb-3"
      :body-style="{ padding: '16px' }"
      size="small"
    >
      <template #title>
        3. 可恢复对象清单
        <Tag class="ml-2">{{ filteredFiles.length }}</Tag>
      </template>
      <template #extra>
        <div class="flex flex-wrap items-center gap-2">
          <Input
            v-model:value="keyword"
            class="max-w-48"
            placeholder="过滤路径 / 类型"
            style="width: 190px"
          />
          <Select
            v-model:value="dbFilter"
            class="w-36"
            :options="dbOptions"
          />
          <Select
            v-model:value="kindFilter"
            class="w-36"
            :options="[
              { label: '全部类型', value: '' },
              { label: '数据文件', value: 'db_data' },
              { label: '日志 / WAL / binlog', value: 'db_log' },
              { label: '控制文件', value: 'db_control' },
              { label: '配置文件', value: 'db_config' },
              { label: '备份产物', value: 'backup_artifact' },
              { label: '普通文件', value: 'file' },
            ]"
          />
          <Checkbox v-model:checked="keyOnly">只看关键文件</Checkbox>
          <Button @click="selectAllFiltered">全选 / 清空</Button>
          <Button
            v-if="canManage"
            :loading="pulling"
            type="primary"
            @click="pullSelected"
          >
            拉回选中对象
          </Button>
        </div>
      </template>

      <Spin :spinning="pulling">
        <div v-if="pullProgress" class="mb-2 text-sm text-primary">{{ pullProgress }}</div>
        <Table
          :columns="fileColumns"
          :data-source="pagedFiles"
          :locale="{ emptyText: '无匹配对象（扫描后显示）' }"
          :pagination="false"
          :row-key="(row: any) => row.path"
          :row-selection="rowSelection"
          :scroll="pagedFiles.length > 0 ? { x: 900 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'path'">
              <span class="break-all text-xs">{{ record.path }}</span>
            </template>
            <template v-else-if="column.key === 'db_type'">
              <Tag :color="dbTagColor(record.db_type)">
                {{ record.db_type && record.db_type !== 'unknown' ? record.db_label || record.db_type : '未识别' }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'kind'">
              <Tag :color="record.kind === 'file' ? 'default' : record.key ? 'warning' : 'processing'">
                {{ KIND[record.kind] || record.kind }}
              </Tag>
            </template>
            <template v-else-if="column.key === 'size'">
              {{ formatBytes(record.size || 0) }}
            </template>
            <template v-else-if="column.key === 'mtime'">
              {{ mtimeText(record.mtime) }}
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] || '-' }}
            </template>
          </template>
        </Table>
      </Spin>

      <div class="mt-3 flex items-center justify-between gap-2">
        <span class="text-xs text-muted-foreground">
          已选 {{ selectedPaths.length }} 个对象{{
            selectedPaths.length > MAX_PER_REQ
              ? `（将分 ${Math.ceil(selectedPaths.length / MAX_PER_REQ)} 批拉回）`
              : ''
          }}（勾选跨页保留；拉回总量上限 2GB，结果含逐文件 sha256）
        </span>
        <Pagination
          v-model:current="filePage"
          :page-size="FILE_PAGE_SIZE"
          :show-size-changer="false"
          :total="filteredFiles.length"
        />
      </div>
    </Card>

    <Card class="mb-3" :body-style="{ padding: '16px' }" size="small" title="4. 拉回结果（sha256 对账）">
      <div v-if="!pullResult && !treeResult && !pullError && !treeError" class="text-sm text-muted-foreground">
        尚未拉回。
      </div>
      <Alert v-if="pullError" :message="pullError" show-icon type="error" />
      <Alert v-if="treeError" class="mt-2" :message="treeError" show-icon type="error" />

      <template v-if="pullResult">
        <div class="mb-2 text-sm">
          暂存目录：<code>{{ pullResult.dest }}</code> ｜ 成功
          {{ pullResult.pulled_count || 0 }} 个 ｜ 共 {{ formatBytes(pullResult.bytes || 0) }}
          <span v-if="pullResult.resumed_count"> ｜ 续传 {{ pullResult.resumed_count }} 个</span>
          <span v-if="pullResult.cached_count"> ｜ 已存在 {{ pullResult.cached_count }} 个</span>
        </div>
        <Table
          v-if="(pullResult.pulled || []).length > 0"
          :columns="[
            { dataIndex: 'source', key: 'source', title: '源路径' },
            { dataIndex: 'local', key: 'local', title: '平台暂存路径' },
            { key: 'size', title: '大小', width: 100 },
            { key: 'state', title: '状态', width: 100 },
            { dataIndex: 'sha256', key: 'sha256', title: 'sha256' },
          ]"
          :data-source="pullResult.pulled"
          :pagination="false"
          :row-key="(row: any) => `${row.source}-${row.local}`"
          :scroll="{ x: 900 }"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'source' || column.key === 'local'">
              <span class="text-xs break-all">{{ record[column.key] }}</span>
            </template>
            <template v-else-if="column.key === 'size'">
              {{ formatBytes(record.size || 0) }}
            </template>
            <template v-else-if="column.key === 'state'">
              <Tag v-if="record.cached" color="default">已存在</Tag>
              <Tag v-else-if="record.resumed_from" color="processing">续传</Tag>
              <span v-else>新拉回</span>
            </template>
            <template v-else-if="column.key === 'sha256'">
              <code class="text-xs">{{ record.sha256 }}</code>
            </template>
          </template>
        </Table>
        <div v-else class="text-sm text-muted-foreground">无成功拉回的对象</div>
        <Alert
          v-if="(pullResult.failures || []).length > 0"
          class="mt-2"
          show-icon
          type="warning"
        >
          <template #message>
            <div class="font-semibold">失败项</div>
            <ul class="mb-0 list-disc pl-5">
              <li v-for="(f, i) in pullResult.failures" :key="i">
                {{ f.path }}：{{ f.error }}
              </li>
            </ul>
          </template>
        </Alert>
      </template>

      <template v-if="treeResult">
        <div class="mb-2 text-sm">
          打包输出目录：<code>{{ treeResult.dest }}</code> ｜ 成功
          {{ treeResult.tree_count || 0 }} 个
        </div>
        <Table
          v-if="(treeResult.trees || []).length > 0"
          :columns="[
            { dataIndex: 'dir', key: 'dir', title: '源目录' },
            { dataIndex: 'local', key: 'local', title: '平台 tar 路径' },
            { key: 'bytes', title: '大小', width: 100 },
            { key: 'members', title: '成员', width: 90 },
            { dataIndex: 'sha256', key: 'sha256', title: 'sha256' },
          ]"
          :data-source="treeResult.trees"
          :pagination="false"
          :row-key="(row: any) => row.dir"
          :scroll="{ x: 900 }"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'dir' || column.key === 'local'">
              <span class="text-xs break-all">{{ record[column.key] }}</span>
            </template>
            <template v-else-if="column.key === 'bytes'">
              {{ formatBytes(record.bytes || 0) }}
            </template>
            <template v-else-if="column.key === 'members'">
              {{ record.members >= 0 ? `${record.members} 项` : '-' }}
            </template>
            <template v-else-if="column.key === 'sha256'">
              <code class="text-xs">{{ record.sha256 || '-' }}</code>
            </template>
          </template>
        </Table>
        <div v-else class="text-sm text-muted-foreground">无成功打包的目录</div>
        <Alert
          v-if="(treeResult.failures || []).length > 0"
          class="mt-2"
          show-icon
          type="warning"
        >
          <template #message>
            <div class="font-semibold">失败项</div>
            <ul class="mb-0 list-disc pl-5">
              <li v-for="(f, i) in treeResult.failures" :key="i">
                {{ f.dir }}：{{ f.error }}
              </li>
            </ul>
          </template>
        </Alert>
      </template>
    </Card>
  </PageContainer>
</template>
