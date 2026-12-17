<script lang="ts" setup>
/**
 * 数据库备份任务向导（旧 tasks.html + app.js 901–2794）。
 * 4 步：基本参数 → 备份内容&对象 → 高级设置 → 确认&提交。
 * 字段/extra_options 键名与旧实现一致（见 audit/backup.md §2.4）。
 */
import { computed, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  CheckboxGroup,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Select,
  Tag,
  Textarea,
  message,
} from 'ant-design-vue';

import { backupApi, tasksApi } from '#/api/aidbm/backup';
import { dbDisplayName, getErrorMessage } from '#/utils/aidbm';

import { ensureMeta, taskTypeList, useMeta } from '../../shared/meta';

defineOptions({ name: 'AidbmTaskWizard' });

const emit = defineEmits<{ saved: [] }>();

const meta = useMeta();

const STEPS = ['基本参数', '备份内容&对象', '高级设置', '确认&提交'];
const DAY_OPTIONS = [
  { label: '一', value: 0 },
  { label: '二', value: 1 },
  { label: '三', value: 2 },
  { label: '四', value: 3 },
  { label: '五', value: 4 },
  { label: '六', value: 5 },
  { label: '日', value: 6 },
];
const DAY_NAMES = ['一', '二', '三', '四', '五', '六', '日'];

const LOGICAL_ONLY_TYPES = ['neo4j', 'docker', 'k8s', 'san'];
const CONTAINER_TYPES = ['docker', 'k8s'];
const PICKER_TYPES = ['mysql', 'mariadb', 'postgresql', 'kingbase', 'oracle', 'dameng'];

const DUMP_FORMATS: Record<string, Array<{ label: string; note: string; v: string }>> = {
  mysql: [
    { label: 'SQL 文本（.sql，默认）', note: 'mysqldump 标准输出：建表 + INSERT，可直接用 mysql 客户端回放，兼容性最好。', v: 'sql' },
    { label: 'XML（.xml，仅导出/交换）', note: 'mysqldump --xml：用于数据交换、人工审阅；MySQL 客户端无法回放，平台不提供自动恢复。', v: 'xml' },
  ],
  mariadb: [
    { label: 'SQL 文本（.sql，默认）', note: 'mariadb-dump 标准输出，可直接用 mysql 客户端回放。', v: 'sql' },
    { label: 'XML（.xml，仅导出/交换）', note: 'XML 形态导出，用于交换/审阅；平台不提供自动恢复。', v: 'xml' },
  ],
  postgresql: [
    { label: '跟随压缩设置（默认）', note: '开压缩 → -Fc 自定义格式 .dump；未开压缩 → -Fp 纯文本 .sql。', v: 'auto' },
    { label: '自定义格式 -Fc（.dump）', note: '二进制归档，自带压缩，体积最小；支持 pg_restore 按表选择性恢复与并行回放，推荐生产使用。', v: 'custom' },
    { label: '纯文本 SQL -Fp（.sql）', note: '可读 SQL 脚本，可人工审阅/改造，用 psql 回放；体积较大、不支持选择性恢复。', v: 'plain' },
    { label: 'tar 归档 -Ft（.tar）', note: 'tar 归档（每表一个成员），可用 pg_restore 选择性恢复；不支持压缩且单表有 8GB 限制。', v: 'tar' },
    { label: '目录格式 -Fd（打包 .tar.gz）', note: '目录归档，天然支持并行导出与并行恢复，最适合超大库；平台打包 tar.gz 拉回，恢复自动解开。', v: 'directory' },
  ],
  kingbase: [
    { label: '跟随压缩设置（默认）', note: '开压缩 → sys_dump -Fc（.dump）；未开压缩 → -Fp（.sql）。', v: 'auto' },
    { label: '自定义格式 -Fc（.dump）', note: '自带压缩、体积最小，可用 sys_restore 选择性/并行恢复，推荐。', v: 'custom' },
    { label: '纯文本 SQL -Fp（.sql）', note: '可读 SQL 脚本，用 ksql 回放；体积较大。', v: 'plain' },
    { label: 'tar 归档 -Ft（.tar）', note: 'tar 归档，可用 sys_restore 选择性恢复。', v: 'tar' },
    { label: '目录格式 -Fd（打包 .tar.gz）', note: '目录归档，支持并行；平台打包 tar.gz 拉回，恢复时解开后回放。', v: 'directory' },
  ],
  mongodb: [
    { label: '单文件归档 --archive（.archive，默认）', note: '单文件归档流，便于落地存储与跨主机传输，恢复用 mongorestore --archive。', v: 'archive' },
    { label: '压缩归档 --archive --gzip（.archive.gz）', note: 'mongodump 自带 gzip 压缩，体积最小；恢复需 mongorestore --gzip --archive。', v: 'gzip' },
    { label: '目录导出 --out（.tar.gz）', note: '每库每集合一个 BSON 文件，便于单集合恢复与人工检查；平台打包 tar.gz 保存。', v: 'directory' },
  ],
  oracle: [
    { label: 'Data Pump 转储文件（.dmp，原生唯一）', note: 'Oracle 逻辑备份走 expdp，产物固定为 .dmp，恢复用 impdp；如需别的形态请用物理备份或自定义脚本。', v: 'dmp' },
  ],
  dameng: [
    { label: 'dexp 转储文件（.dmp，原生唯一）', note: '达梦逻辑备份走 dexp，产物固定 .dmp，恢复用 dimp。', v: 'dmp' },
  ],
  sqlserver: [
    { label: 'SQL Server 备份集（.bak/.diff/.trn）', note: '走 BACKUP DATABASE/LOG TO DISK，产物由备份类型决定：全量 .bak、差异 .diff、日志 .trn。', v: 'bak' },
  ],
  redis: [
    { label: 'RDB 快照（.rdb，原生唯一）', note: 'Redis 备份走 redis-cli --rdb（或复制线上 dump.rdb），产物固定为 RDB 快照。', v: 'rdb' },
  ],
  neo4j: [
    { label: '官方离线导出（.dump，社区版/企业版）', note: 'neo4j-admin database dump：官方归档、体积最小，要求数据库离线。', v: 'dump' },
    { label: '企业版在线备份（.backup.tar.gz，不停机/可增量）', note: 'neo4j-admin database backup：不停库，支持永久增量；社区版执行会失败，平台自动回退离线 dump。', v: 'backup' },
    { label: 'APOC 在线导出 Cypher（.cypher，跨版本迁移）', note: 'apoc.export.cypher.all：在线导出可回灌的 Cypher 脚本。', v: 'apoc_cypher' },
    { label: 'APOC 在线导出 JSON（.json）', note: 'apoc.export.json.all：在线导出 JSON，便于外部系统对接与审计。', v: 'apoc_json' },
    { label: 'APOC 在线导出 CSV（.csv.zip）', note: 'apoc.export.csv.all：在线导出 CSV 压缩包，便于 Excel/数仓侧处理。', v: 'apoc_csv' },
  ],
};

const open = ref(false);
const step = ref(1);
const saving = ref(false);

const agents = ref<any[]>([]);
const hosts = ref<any[]>([]);
const agentHostHint = ref('');
const hostChannelHint = ref('');

const form = reactive({
  id: '' as any,
  biz_system: '',
  name: '',
  db_type: 'mysql',
  backup_transport: 'auto',
  backup_mode: 'logical',
  backup_type: 'full',
  dump_format: '',
  db_name: '',
  enabled: true,
  agent_host_id: '',
  host: '',
  port: 3306 as any,
  username: 'root',
  password: '',
  // 调度
  full_days: [] as number[],
  full_time: '02:00',
  inc_days: [] as number[],
  inc_time: '02:00',
  // 自定义脚本
  custom_scope: 'full_database',
  custom_tables: '',
  custom_script: '',
  custom_artifact_dir: '',
  custom_timeout: null as any,
  custom_restore: '',
  // 第 2 步
  pick_mode: 'single',
  pick_selected: [] as string[],
  schema_only: false,
  data_only: false,
  include_sys: false,
  physical_tool: '',
  probackup_dir: '',
  probackup_pgdata: '',
  extra_text: '{}',
  // 第 3 步
  ssh_same: false,
  ssh_addr: '',
  ssh_port: 22 as any,
  ssh_user: '',
  ssh_pwd: '',
  ssh_state: '',
  ssh_host: '',
  tool_path: '',
  logical_channel: '',
  db_os_user: '',
  rman_temp_dir: '',
  rman_channels: '',
  engine_parallel: '',
  hot_copy_tablespaces: '',
  bad_block_check: false,
  bad_block_mode: 'fast',
  stream_direct: true,
  parallel_pull: false,
  chunk_store: false,
  backup_stage_dir: '',
  auto_discover: false,
  retention_days: 30 as any,
  encrypt_pwd: '',
  encrypt_pool: false,
  bandwidth_limit: 0 as any,
  rate_start: '09:00',
  rate_end: '21:00',
  compress_level: 0 as any,
  cmd_timeout: 0 as any,
  idle_timeout: 0 as any,
  retry_interval: 60 as any,
  interval_minutes: 60 as any,
  retry_max: 3 as any,
  resume_enabled: true,
  env_vars: '',
});

// picker / 选择表 / 测试连接 / JDBC
const pickOptions = ref<string[]>([]);
const pickStatus = ref('点击「拉取库列表」按当前表单连接数据库');
const pickStatusKind = ref<'info' | 'ok' | 'warn' | 'err'>('info');
const jdbcMsg = ref('');
const jdbcOk = ref(false);
const testConnMsg = ref('');
const testConnOk = ref(false);
const tablePickOpen = ref(false);
const tablePickHint = ref('');
const tablePickRows = ref<Array<{ checked: boolean; name: string }>>([]);

const dbTypeOptions = computed(() =>
  taskTypeList(meta).map((t) => ({
    label: dbDisplayName(t, meta.displayNames),
    value: t,
  })),
);

const isAgent = computed(() => form.backup_transport === 'lanfree');
const isContainer = computed(() => CONTAINER_TYPES.includes(form.db_type));
const isProbackup = computed(() => ['opengauss', 'panwei'].includes(form.db_type));
const pickerVisible = computed(() => PICKER_TYPES.includes(form.db_type));
const isCustom = computed(() => form.backup_mode === 'custom');

const dbNameLabel = computed(() => {
  if (form.db_type === 'docker') return '容器名（逗号分隔多个）';
  if (form.db_type === 'k8s') return '命名空间（逗号分隔多个）';
  return '数据库 / 实例名';
});
const dbNamePlaceholder = computed(() => {
  if (form.db_type === 'docker') return '容器名，逗号分隔多个；留空 = 该宿主机上全部运行中的容器';
  if (form.db_type === 'k8s') return '命名空间，逗号分隔多个（如 default,prod）';
  return '留空 = 全实例备份（备份实例内全部业务库；无业务库时自动含系统库）';
});

const agentOptions = computed(() => [
  { label: '请选择 Agent 主机', value: '' },
  ...agents.value
    .filter((a: any) => a && a.id && a.enabled !== 0 && a.enabled !== false)
    .map((a: any) => ({
      label: `${a.name || a.hostname || `Agent ${a.id}`} · ${a.hostname || ''}:${a.port || 8466}${
        String(a.last_status || '').startsWith('online') ? '（在线）' : '（离线）'
      }`,
      value: String(a.id),
    })),
]);

const sshHostOptions = computed(() => [
  { label: '— 自动（按数据库地址匹配已纳管主机；远端失败后回退本机）—', value: '' },
  ...hosts.value.map((h: any) => ({
    label: h.name ? `${h.name} (${h.host_key})` : String(h.host_key),
    value: String(h.id),
  })),
]);

const backupModeOptions = computed(() => {
  const t = form.db_type;
  const logicalOnly = LOGICAL_ONLY_TYPES.includes(t);
  let logicalLabel = '逻辑备份 (推荐)';
  let physicalLabel = '物理备份';
  if (t === 'sqlserver') {
    logicalLabel = '逻辑备份（JDBC · 免 SSH）';
    physicalLabel = '物理备份（SSH · 完整对象/差异/日志）';
  }
  if (CONTAINER_TYPES.includes(t)) {
    logicalLabel = t === 'docker' ? '容器整包（镜像 + 运行配置 + 命名卷）' : '命名空间整包（资源对象 + PVC 数据）';
    physicalLabel = '物理备份（容器化负载不适用）';
  }
  if (t === 'san') {
    logicalLabel = 'LAN-Free 直写磁带（全量）';
    physicalLabel = '物理备份（LAN-Free 不适用）';
  }
  const physicalDisabled = logicalOnly || CONTAINER_TYPES.includes(t) || t === 'san';
  return [
    { disabled: false, label: logicalLabel, value: 'logical' },
    { disabled: physicalDisabled, label: physicalLabel, value: 'physical' },
    { disabled: false, label: '自定义脚本', value: 'custom' },
    { disabled: t !== 'oracle', label: '在线热备（Oracle 非归档应急）', value: 'hot_copy' },
  ];
});

const dumpFormatOptions = computed(() => {
  if (form.backup_mode !== 'logical') return [];
  return DUMP_FORMATS[form.db_type] || [];
});
const dumpFormatDisabled = computed(
  () => form.backup_mode !== 'logical' || dumpFormatOptions.value.length === 0,
);
const dumpFormatTip = computed(() => {
  if (dumpFormatDisabled.value) {
    if (form.backup_mode === 'physical') {
      return '物理备份直接复制数据文件/备份集，不经过导出工具，故不可选格式。';
    }
    if (form.backup_mode === 'custom') {
      return '自定义脚本模式：产物格式完全由你的脚本决定（请写入 $PLATFORM_BACKUP_DIR）。';
    }
    return '该数据库类型暂无可选格式。';
  }
  const hit = dumpFormatOptions.value.find((x) => x.v === form.dump_format);
  return hit ? hit.note : '';
});

const scheduleTip = computed(() => {
  if (form.backup_type === 'mixed') {
    return '组合备份：分别设置「全量」与「增量」的运行星期与时间。不勾选任何星期 = 该子任务不自动调度（可手动触发）。';
  }
  if (form.backup_type === 'incremental') {
    return '增量备份：勾选运行星期并设置时间。不勾选任何星期 = 不自动调度（可手动触发）。';
  }
  return '全量备份：勾选运行星期并设置时间。不勾选任何星期 = 不自动调度（可手动触发）。';
});

const pickerOptions = computed(() =>
  pickOptions.value.map((d) => ({ label: d, value: d })),
);

const pickerHasData = computed(() => pickOptions.value.length > 0);

function resetForm() {
  Object.assign(form, {
    id: '',
    biz_system: '',
    name: '',
    db_type: dbTypeOptions.value[0]?.value || 'mysql',
    backup_transport: 'auto',
    backup_mode: 'logical',
    backup_type: 'full',
    dump_format: '',
    db_name: '',
    enabled: true,
    agent_host_id: '',
    host: '',
    port: meta.defaultPorts[dbTypeOptions.value[0]?.value || 'mysql'] || 3306,
    username: 'root',
    password: '',
    full_days: [],
    full_time: '02:00',
    inc_days: [],
    inc_time: '02:00',
    custom_scope: 'full_database',
    custom_tables: '',
    custom_script: '',
    custom_artifact_dir: '',
    custom_timeout: null,
    custom_restore: '',
    pick_mode: 'single',
    pick_selected: [],
    schema_only: false,
    data_only: false,
    include_sys: false,
    physical_tool: '',
    probackup_dir: '',
    probackup_pgdata: '',
    extra_text: '{}',
    ssh_same: false,
    ssh_addr: '',
    ssh_port: 22,
    ssh_user: '',
    ssh_pwd: '',
    ssh_state: '',
    ssh_host: '',
    tool_path: '',
    logical_channel: '',
    db_os_user: '',
    rman_temp_dir: '',
    rman_channels: '',
    engine_parallel: '',
    hot_copy_tablespaces: '',
    bad_block_check: false,
    bad_block_mode: 'fast',
    stream_direct: true,
    parallel_pull: false,
    chunk_store: false,
    backup_stage_dir: '',
    auto_discover: false,
    retention_days: 30,
    encrypt_pwd: '',
    encrypt_pool: false,
    bandwidth_limit: 0,
    rate_start: '09:00',
    rate_end: '21:00',
    compress_level: 0,
    cmd_timeout: 0,
    idle_timeout: 0,
    retry_interval: 60,
    interval_minutes: 60,
    retry_max: 3,
    resume_enabled: true,
    env_vars: '',
  });
  pickOptions.value = [];
  pickStatus.value = '点击「拉取库列表」按当前表单连接数据库';
  jdbcMsg.value = '';
  testConnMsg.value = '';
  hostChannelHint.value = '';
  agentHostHint.value = '';
}

function parseDays(str: any): number[] {
  return String(str || '')
    .split(',')
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n));
}

function daysFromCron(expr: string): number[] {
  const parts = String(expr || '').trim().split(/\s+/);
  if (parts.length < 5) return [];
  const dow = parts[4] || '*';
  if (dow === '*') return [0, 1, 2, 3, 4, 5, 6];
  const nums: number[] = [];
  dow.split(',').forEach((seg) => {
    const m = /^(\d)(?:-(\d))?$/.exec(seg.trim());
    if (!m) return;
    const a = Number(m[1]);
    const b = m[2] ? Number(m[2]) : a;
    for (let i = a; i <= b && i <= 6; i += 1) nums.push((i + 6) % 7);
  });
  return Array.from(new Set(nums)).sort((x, y) => x - y);
}

function timeFromCron(expr: string): string {
  const p = String(expr || '').split(/\s+/);
  if (p.length >= 2 && /^\d+$/.test(p[0] || '') && /^\d+$/.test(p[1] || '')) {
    return `${String(p[1]).padStart(2, '0')}:${String(p[0]).padStart(2, '0')}`;
  }
  return '02:00';
}

function buildSub(useInc: boolean) {
  const days = useInc ? form.inc_days : form.full_days;
  const time = useInc ? form.inc_time : form.full_time;
  if (!days.length) return { cron: '', days: '', type: 'none' };
  const [hh = '02', mm = '00'] = String(time || '02:00').split(':');
  return {
    cron: `${mm.padStart(2, '0')} ${hh.padStart(2, '0')} * * *`,
    days: [...days].sort((a, b) => a - b).join(','),
    type: 'cron',
  };
}

function setExtraFlag(eo: Record<string, any>, key: string, on: boolean, value: any = true) {
  if (on) eo[key] = value;
  else delete eo[key];
}

function syncExtraFromPicker() {
  if (pickOptions.value.length === 0) return;
  let eo: Record<string, any> = {};
  try {
    eo = JSON.parse(form.extra_text || '{}') || {};
  } catch {
    eo = {};
  }
  delete eo.schemas;
  delete eo.tables;
  delete eo.use_all_db;
  delete eo.all_databases;
  setExtraFlag(eo, 'schema_only', form.schema_only);
  setExtraFlag(eo, 'data_only', form.data_only);
  setExtraFlag(eo, 'include_system_dbs', form.include_sys);
  if (form.physical_tool) eo.physical_tool = form.physical_tool;
  else delete eo.physical_tool;
  if (form.probackup_dir.trim()) eo.probackup_dir = form.probackup_dir.trim();
  else delete eo.probackup_dir;
  if (form.probackup_pgdata.trim()) eo.probackup_pgdata = form.probackup_pgdata.trim();
  else delete eo.probackup_pgdata;
  if (form.pick_mode === 'schemas' && form.pick_selected.length) eo.schemas = [...form.pick_selected];
  else if (form.pick_mode === 'tables' && form.pick_selected.length) eo.tables = [...form.pick_selected];
  else if (form.pick_mode === 'all') eo.use_all_db = true;
  form.extra_text = JSON.stringify(eo, null, 2);
}

function onModeChange() {
  syncExtraFromPicker();
}

function onPickChange() {
  syncExtraFromPicker();
}

function applyPickFromExtra(eo: Record<string, any>) {
  if (Array.isArray(eo.schemas) && eo.schemas.length) {
    form.pick_mode = 'schemas';
    form.pick_selected = eo.schemas.map((x: any) => String(x));
  } else if (Array.isArray(eo.tables) && eo.tables.length) {
    form.pick_mode = 'tables';
    form.pick_selected = eo.tables.map((x: any) => String(x));
  } else if (eo.use_all_db || eo.all_databases) {
    form.pick_mode = 'all';
    form.pick_selected = [];
  }
}

function applyExtraToForm(eo: Record<string, any>) {
  const str = (v: any) => (v === null || v === undefined ? '' : String(v));
  form.ssh_same = Boolean(eo.ssh_cred);
  if (eo.ssh_cred) {
    const sc = eo.ssh_cred || {};
    const sameHost = !sc.host || sc.host === (form.id ? form.host : '');
    form.ssh_addr = sameHost ? '' : str(sc.host);
    form.ssh_port = sc.port || 22;
    form.ssh_user = sc.username || '';
    form.ssh_pwd = '';
    form.ssh_state = sc._enc ? '已保存加密凭据（密码留空 = 不修改）' : '';
  }
  form.ssh_host = eo.ssh_host_id ? String(eo.ssh_host_id) : '';
  form.encrypt_pool = Boolean(eo.encrypt_pool);
  form.tool_path = str(eo.tool_path);
  form.db_os_user = str(eo.db_os_user);
  form.rman_temp_dir = str(eo.rman_temp_dir);
  form.rman_channels = str(eo.rman_channels);
  form.engine_parallel =
    eo.engine_parallel !== undefined && eo.engine_parallel !== null && eo.engine_parallel !== ''
      ? String(eo.engine_parallel)
      : '';
  form.logical_channel = eo.logical_channel || '';
  form.backup_stage_dir = str(eo.backup_stage_dir);
  form.auto_discover = Boolean(eo.auto_discover_new_dbs);
  form.parallel_pull = Boolean(eo.parallel_pull);
  form.chunk_store = Boolean(eo.chunk_store_enabled);
  form.hot_copy_tablespaces = str(eo.hot_copy_tablespaces);
  form.bad_block_check = Boolean(eo.bad_block_check);
  form.bad_block_mode = eo.bad_block_mode || 'fast';
  form.stream_direct =
    !(eo.stream_direct !== undefined && eo.stream_direct !== null && eo.stream_direct !== '' &&
      ['0', 'false', 'no', 'off'].includes(String(eo.stream_direct).trim().toLowerCase()));
  form.dump_format = eo.dump_format || '';
  form.physical_tool = eo.physical_tool || '';
  form.probackup_dir = str(eo.probackup_dir);
  form.probackup_pgdata = str(eo.probackup_pgdata);
  if (eo.rate_limit_window) {
    form.rate_start = eo.rate_limit_window.start || '';
    form.rate_end = eo.rate_limit_window.end || '';
  }
  form.custom_script = str(eo.custom_script);
  form.custom_restore = str(eo.custom_restore_script);
  form.custom_artifact_dir = str(eo.custom_artifact_dir);
  form.custom_timeout = eo.custom_timeout || null;
  form.custom_scope = eo.custom_scope || 'full_database';
  form.custom_tables = str(eo.custom_tables);
  if (eo.env_vars && typeof eo.env_vars === 'object') {
    form.env_vars = Object.entries(eo.env_vars)
      .map(([k, v]) => `${k}=${v}`)
      .join('\n');
  } else {
    form.env_vars = str(eo.env_vars);
  }
  form.schema_only = Boolean(eo.schema_only);
  form.data_only = Boolean(eo.data_only);
  form.include_sys = Boolean(eo.include_system_dbs);
  applyPickFromExtra(eo);
  const agentId = eo.agent_host_id ? String(eo.agent_host_id) : '';
  form.agent_host_id = agentId;
}

async function loadSupport() {
  await ensureMeta();
  try {
    const a: any = await backupApi.agents();
    agents.value = Array.isArray(a) ? a : [];
  } catch {
    agents.value = [];
  }
  try {
    const h: any = await backupApi.hosts();
    hosts.value = Array.isArray(h) ? h : [];
  } catch {
    hosts.value = [];
  }
}

async function openWizard(task: any | null) {
  resetForm();
  await loadSupport();
  if (!form.db_type || !dbTypeOptions.value.some((o) => o.value === form.db_type)) {
    form.db_type = dbTypeOptions.value[0]?.value || 'mysql';
  }
  if (task) {
    Object.assign(form, {
      id: task.id,
      biz_system: task.biz_label || '',
      name: task.name || '',
      db_type: dbTypeOptions.value.some((o) => o.value === task.db_type)
        ? task.db_type
        : task.db_type || form.db_type,
      backup_transport: task.backup_transport || 'auto',
      backup_mode: task.backup_mode || 'logical',
      backup_type: task.backup_type || 'full',
      db_name: task.db_name || '',
      enabled: Boolean(task.enabled),
      host: task.host || '',
      port: task.port ?? 3306,
      username: task.username || '',
      retention_days: task.retention_days ?? 30,
      encrypt_pwd: task.encrypt_pwd || '',
      bandwidth_limit: task.bandwidth_limit ?? 0,
      compress_level: task.compress_level ?? 0,
      interval_minutes: task.interval_minutes ?? 60,
      extra_text: task.extra_options || '{}',
    });
    if (task.backup_type === 'full') {
      form.full_days = daysFromCron(task.cron_expr || '');
      form.full_time = timeFromCron(task.cron_expr || '');
    } else if (task.backup_type === 'incremental') {
      form.inc_days = daysFromCron(task.cron_expr || '');
      form.inc_time = timeFromCron(task.cron_expr || '');
    } else {
      form.full_days = parseDays(task.full_schedule_days);
      if (!form.full_days.length) form.full_days = daysFromCron(task.full_schedule_expr || '');
      form.full_time = timeFromCron(task.full_schedule_expr || '');
      form.inc_days = parseDays(task.incremental_schedule_days);
      if (!form.inc_days.length) {
        form.inc_days = daysFromCron(task.incremental_schedule_expr || task.cron_expr || '');
      }
      form.inc_time = timeFromCron(task.incremental_schedule_expr || task.cron_expr || '');
    }
    let eo: Record<string, any> = {};
    try {
      eo = JSON.parse(task.extra_options || '{}') || {};
    } catch {
      eo = {};
    }
    applyExtraToForm(eo);
    if (form.agent_host_id) applyAgentHost();
    await onTypeChange(false);
    if (form.dump_format && dumpFormatOptions.value.some((x) => x.v === form.dump_format)) {
      // keep
    } else if (!dumpFormatDisabled.value) {
      form.dump_format = dumpFormatOptions.value[0]?.v || '';
    }
  } else {
    form.db_type = dbTypeOptions.value[0]?.value || 'mysql';
    form.port = meta.defaultPorts[form.db_type] || 3306;
    form.dump_format = dumpFormatOptions.value[0]?.v || '';
  }
  step.value = 1;
  open.value = true;
}

async function onTypeChange(clearPort = true) {
  enforceBackupMode();
  if (clearPort && !form.id) {
    const p = meta.defaultPorts[form.db_type];
    if (p) form.port = p;
  }
  if (!dumpFormatDisabled.value) {
    if (!dumpFormatOptions.value.some((x) => x.v === form.dump_format)) {
      form.dump_format = dumpFormatOptions.value[0]?.v || '';
    }
  }
  if (form.db_type === 'sqlserver' && form.backup_transport === 'lanfree') {
    /* 无特殊处理：通道与库型正交 */
  }
}

function enforceBackupMode() {
  const t = form.db_type;
  if (['neo4j', 'docker', 'k8s', 'san'].includes(t) && form.backup_mode === 'physical') {
    form.backup_mode = 'logical';
    message.info('该数据库类型不支持物理备份，已切换为逻辑备份');
  }
  if (CONTAINER_TYPES.includes(t) && ['physical', 'hot_copy'].includes(form.backup_mode)) {
    form.backup_mode = 'logical';
  }
  if (t === 'san' && form.backup_mode !== 'logical') {
    form.backup_mode = 'logical';
  }
  if (t !== 'oracle' && form.backup_mode === 'hot_copy') {
    form.backup_mode = 'logical';
    message.info('在线热备仅支持 Oracle，已切换为逻辑备份');
  }
  if (form.db_type === 'neo4j' && form.backup_mode === 'physical') {
    form.backup_mode = 'logical';
  }
}

function applyAgentHost() {
  const a = agents.value.find((x: any) => String(x.id) === String(form.agent_host_id));
  if (!a) {
    agentHostHint.value = '请选择一个已注册且启用的 Agent 主机';
    return;
  }
  form.host = a.hostname || '';
  const mismatch = a.db_type && a.db_type !== form.db_type;
  agentHostHint.value = `命令将在 ${a.hostname} 上的 Agent 执行（数据库地址 = 该主机，免填 IP 与 SSH 凭据）${
    mismatch ? `（该 Agent 登记库型为 ${a.db_type}，与当前数据库类型 ${form.db_type} 不一致，请核对）` : ''
  }`;
}

async function onHostBlur() {
  const host = (form.host || '').trim();
  if (!host) return;
  try {
    const list: any = await backupApi.agentsV1();
    const arr: any[] = Array.isArray(list) ? list : [];
    const hit = arr.find((a: any) => a.hostname === host && a.enabled);
    if (hit && String(hit.last_status || '').startsWith('online')) {
      hostChannelHint.value = '该主机已安装执行器插件（在线）——备份/恢复将自动走 Agent 通道（本地执行、加密传输）';
    } else if (hit) {
      hostChannelHint.value = '该主机已注册执行器但当前不在线，将回退 SSH 通道；可到 Agent 管理 探活';
    } else {
      hostChannelHint.value = '该主机未安装执行器插件，将走 SSH（无 Agent）通道。如需 Agent 本地执行：Agent 管理 · 一键安装';
    }
  } catch {
    hostChannelHint.value = '';
  }
}

function validateStep1(): boolean {
  const need: Array<[string, string]> = [
    ['业务系统', form.biz_system.trim()],
    ['任务名称', form.name.trim()],
  ];
  for (const [label, value] of need) {
    if (!value) {
      message.warning(`请先填写${label}，再进入下一步`);
      return false;
    }
  }
  if (isAgent.value) {
    if (!form.agent_host_id) {
      message.warning('请先填写Agent 主机，再进入下一步');
      return false;
    }
  } else if (!String(form.host || '').trim()) {
    message.warning('请先填写数据库 IP 地址，再进入下一步');
    return false;
  }
  if (!form.port) {
    message.warning('请先填写端口，再进入下一步');
    return false;
  }
  return true;
}

function next() {
  if (step.value === 1 && !validateStep1()) return;
  if (step.value < 4) step.value += 1;
}
function prev() {
  if (step.value > 1) step.value -= 1;
}
function goStep(target: number) {
  if (target === step.value) return;
  if (target > step.value && !validateStep1()) return;
  step.value = target;
}

async function testConn() {
  const body = {
    db_type: form.db_type,
    host: form.host,
    port: form.port,
    username: form.username,
    password: form.password,
    db_name: form.db_name,
    task_id: form.id || '',
  };
  testConnMsg.value = '';
  if (!body.db_type || !String(body.host || '').trim()) {
    testConnMsg.value = '请先选择数据库类型并填写主机地址后再测试。';
    testConnOk.value = false;
    return;
  }
  try {
    const r: any = await tasksApi.testConnection(body);
    testConnOk.value = Boolean(r?.ok);
    testConnMsg.value = r?.message || r?.detail || (testConnOk.value ? '连接成功' : '连接失败');
  } catch (error) {
    testConnOk.value = false;
    testConnMsg.value = `测试请求失败: ${getErrorMessage(error)}`;
  }
}

async function jdbcTest() {
  const body = {
    db_type: form.db_type,
    host: form.host,
    port: form.port,
    username: form.username,
    password: form.password,
    db_name: form.db_name,
  };
  jdbcMsg.value = 'JDBC 连接测试中...';
  jdbcOk.value = false;
  if (!body.db_type || !String(body.host || '').trim()) {
    jdbcMsg.value = '请先填写数据库类型、主机地址（端口）后再测试。';
    return;
  }
  try {
    const r: any = await tasksApi.jdbcTest(body);
    jdbcOk.value = Boolean(r?.success);
    const ms = r?.info?.latency_ms != null ? `（${r.info.latency_ms} ms）` : '';
    jdbcMsg.value = `${r?.message || ''}${ms}`;
  } catch (error) {
    jdbcMsg.value = `JDBC 测试请求失败: ${getErrorMessage(error)}`;
  }
}

async function fetchDatabases() {
  const body: Record<string, any> = {
    db_type: form.db_type,
    backup_transport: form.backup_transport,
    host: form.host,
    port: form.port,
    username: form.username,
    password: form.password,
    db_name: form.db_name,
  };
  if (form.id) body.task_id = form.id;
  if (!body.db_type || !String(body.host || '').trim()) {
    pickStatus.value = '请先在第 1 步填写数据库类型和主机地址';
    pickStatusKind.value = 'warn';
    return;
  }
  pickStatus.value = '连接中...';
  pickStatusKind.value = 'info';
  try {
    const r: any = await tasksApi.listDatabases(body);
    const list: string[] = Array.isArray(r?.databases) ? r.databases : [];
    pickOptions.value = list;
    const isSchema = r?.type === 'schemas';
    const viaJdbc = Boolean(r?.via_jdbc);
    pickStatus.value = list.length
      ? isSchema
        ? `拉取到 ${list.length} 个 schema（已过滤系统 schema${viaJdbc ? '，经 JDBC 兜底连接' : ''}）`
        : `拉取到 ${list.length} 个数据库（已过滤系统库${viaJdbc ? '，经 JDBC 兜底连接' : ''}）`
      : '未获取到库列表：请核对连接参数，或在「数据库/实例名」中手工填写';
    pickStatusKind.value = list.length ? 'ok' : 'warn';
    if (!form.pick_selected.length) {
      let eo: Record<string, any> = {};
      try {
        eo = JSON.parse(form.extra_text || '{}') || {};
      } catch {
        eo = {};
      }
      const want: string[] = eo.schemas || eo.tables || [];
      if (want.length) {
        form.pick_selected = want.map((x: any) => String(x));
      }
    }
  } catch (error) {
    pickStatus.value = `拉取失败: ${getErrorMessage(error)}`;
    pickStatusKind.value = 'err';
  }
}

async function fillTemplate() {
  const hasScript = Boolean(form.custom_script.trim());
  if (hasScript) {
    const ok = await new Promise<boolean>((resolve) => {
      Modal.confirm({
        cancelText: '取消',
        content: '将用模板覆盖当前脚本内容，是否继续？',
        okText: '覆盖',
        title: '填充脚本模板',
        onCancel: () => resolve(false),
        onOk: () => resolve(true),
      });
    });
    if (!ok) return;
  }
  try {
    const r: any = await tasksApi.customScriptTemplate(form.db_type || 'mysql', form.custom_scope || 'full_database');
    if (r?.error) {
      message.error(r.error);
      return;
    }
    form.custom_script = r?.backup || '';
    form.custom_restore = r?.restore || '';
    message.success(`已填充脚本模板（${r?.scope_label || form.custom_scope}），请按需微调`);
  } catch {
    /* 请求层已提示 */
  }
}

async function openTablePicker() {
  const dbName = (form.db_name || '').trim();
  const body: Record<string, any> = {
    db_type: form.db_type,
    host: form.host,
    port: form.port,
    username: form.username,
    password: form.password,
    db_name: dbName,
    db: dbName,
  };
  if (form.id) body.task_id = form.id;
  if (!body.db_type || !String(body.host || '').trim()) {
    message.warning('请先在第 1 步填写数据库类型和主机地址');
    return;
  }
  tablePickOpen.value = true;
  tablePickHint.value = '加载中…';
  tablePickRows.value = [];
  if (!dbName) {
    tablePickHint.value = '请先在「数据库 / 实例名」填写要选表的库名（也可直接手工填写表名）';
    return;
  }
  try {
    const d: any = await tasksApi.listTables(body);
    if (d?.error) {
      tablePickHint.value = d.error;
      return;
    }
    const tables: string[] = Array.isArray(d?.tables) ? d.tables : [];
    if (!tables.length) {
      tablePickHint.value = '未获取到表（可直接手工填写表名）';
      return;
    }
    tablePickHint.value = `共 ${tables.length} 张表（库: ${d.db || '-'}）`;
    const selected = (form.custom_tables || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    tablePickRows.value = tables.map((t) => ({ checked: selected.includes(t), name: t }));
  } catch (error) {
    tablePickHint.value = `加载失败: ${getErrorMessage(error)}`;
  }
}

function confirmTablePick() {
  form.custom_tables = tablePickRows.value
    .filter((r) => r.checked)
    .map((r) => r.name)
    .join(',');
  tablePickOpen.value = false;
}

function toggleCustomTables() {
  // 模板中按 custom_scope 控制显示
}

function validateCustom(): boolean {
  if (isCustom.value && !form.custom_script.trim()) {
    message.warning('自定义脚本模式必须填写备份脚本');
    return false;
  }
  if (isCustom.value && form.custom_scope === 'single_table' && !form.custom_tables.trim()) {
    message.warning('自定义备份范围为单表/多表时，请填写表名');
    return false;
  }
  return true;
}

async function save() {
  if (!validateCustom()) return;
  let eo: Record<string, any> = {};
  try {
    eo = JSON.parse(form.extra_text || '{}') || {};
  } catch {
    eo = {};
  }
  // 任务级 SSH 凭据
  if (form.ssh_same) {
    const prev = eo.ssh_cred || {};
    const pwd = form.ssh_pwd || '';
    eo.ssh_cred = {
      host: form.ssh_addr.trim() || form.host || '',
      port: Number(form.ssh_port) || 22,
      username: form.ssh_user.trim() || 'root',
      password: pwd || (prev._enc ? prev.password : ''),
    };
    if (!pwd && prev._enc) eo.ssh_cred._enc = 1;
  } else {
    delete eo.ssh_cred;
  }
  if (form.ssh_host) eo.ssh_host_id = Number(form.ssh_host);
  else delete eo.ssh_host_id;
  if (isAgent.value) {
    if (!form.agent_host_id) {
      message.warning('连接方式为「Agent 代理」时，请先选择 Agent 主机');
      return;
    }
    applyAgentHost();
    eo.agent_host_id = Number(form.agent_host_id);
    delete eo.ssh_cred;
    delete eo.ssh_host_id;
  } else {
    delete eo.agent_host_id;
  }
  const setStr = (key: string, value: string) => {
    if (value) eo[key] = value;
    else delete eo[key];
  };
  setStr('tool_path', form.tool_path.trim());
  setStr('db_os_user', form.db_os_user.trim());
  setStr('rman_temp_dir', form.rman_temp_dir.trim());
  setStr('logical_channel', form.logical_channel);
  setStr('backup_stage_dir', form.backup_stage_dir.trim());
  setStr('hot_copy_tablespaces', form.hot_copy_tablespaces.trim());
  if (form.rman_channels) eo.rman_channels = Number.parseInt(String(form.rman_channels), 10);
  else delete eo.rman_channels;
  if (form.engine_parallel !== '') eo.engine_parallel = Number.parseInt(String(form.engine_parallel), 10);
  else delete eo.engine_parallel;
  setExtraFlag(eo, 'auto_discover_new_dbs', form.auto_discover);
  setExtraFlag(eo, 'parallel_pull', form.parallel_pull);
  setExtraFlag(eo, 'stream_direct', !form.stream_direct, false);
  if (form.chunk_store) {
    eo.chunk_store_enabled = true;
    eo.chunk_store_mode = 'container';
  } else {
    delete eo.chunk_store_enabled;
    delete eo.chunk_store_mode;
  }
  setExtraFlag(eo, 'bad_block_check', form.bad_block_check);
  if (form.bad_block_check && form.bad_block_mode && form.bad_block_mode !== 'fast') {
    eo.bad_block_mode = form.bad_block_mode;
  } else {
    delete eo.bad_block_mode;
  }
  setExtraFlag(eo, 'encrypt_pool', form.encrypt_pool);
  if (form.rate_start && form.rate_end) eo.rate_limit_window = { start: form.rate_start, end: form.rate_end };
  else delete eo.rate_limit_window;
  // picker 状态
  syncExtraFromPicker();
  // 格式
  if (!dumpFormatDisabled.value && form.dump_format) eo.dump_format = form.dump_format;
  else delete eo.dump_format;
  if (form.physical_tool) eo.physical_tool = form.physical_tool;
  else delete eo.physical_tool;
  if (form.probackup_dir.trim()) eo.probackup_dir = form.probackup_dir.trim();
  else delete eo.probackup_dir;
  if (form.probackup_pgdata.trim()) eo.probackup_pgdata = form.probackup_pgdata.trim();
  else delete eo.probackup_pgdata;
  // 自定义脚本
  if (form.custom_script.trim()) {
    eo.custom_script = form.custom_script;
    eo.custom_scope = form.custom_scope || 'full_database';
    if (form.custom_scope === 'single_table') eo.custom_tables = form.custom_tables.trim();
    else delete eo.custom_tables;
    if (form.custom_restore.trim()) eo.custom_restore_script = form.custom_restore;
    else delete eo.custom_restore_script;
    if (form.custom_artifact_dir.trim()) eo.custom_artifact_dir = form.custom_artifact_dir.trim();
    else delete eo.custom_artifact_dir;
    if (Number(form.custom_timeout)) eo.custom_timeout = Number(form.custom_timeout);
    else delete eo.custom_timeout;
  } else {
    delete eo.custom_script;
    delete eo.custom_restore_script;
    delete eo.custom_artifact_dir;
    delete eo.custom_timeout;
    delete eo.custom_scope;
    delete eo.custom_tables;
  }
  // 环境变量
  const envLines = String(form.env_vars || '')
    .split(/\n|;/)
    .map((s) => s.trim())
    .filter((s) => s && !s.startsWith('#') && s.includes('='));
  if (envLines.length) eo.env_vars = envLines.join('\n');
  else delete eo.env_vars;
  // 大流量参数
  const cmdTimeout = Number(form.cmd_timeout) || 0;
  if (cmdTimeout > 0) eo.cmd_timeout = cmdTimeout;
  else delete eo.cmd_timeout;
  const idleTimeout = Number(form.idle_timeout) || 0;
  if (idleTimeout > 0) eo.idle_timeout = idleTimeout;
  else delete eo.idle_timeout;
  const retryInterval = Number(form.retry_interval);
  if (Number.isFinite(retryInterval) && retryInterval >= 0) eo.retry_interval = retryInterval;
  else delete eo.retry_interval;
  const retryMax = Number(form.retry_max);
  if (Number.isFinite(retryMax) && retryMax >= 0) eo.retry_max = retryMax;
  else delete eo.retry_max;
  if (form.resume_enabled) delete eo.resume_enabled;
  else eo.resume_enabled = false;

  const backupType = form.backup_type;
  const mixed = backupType === 'mixed';
  const fullSched = buildSub(false);
  const incSched = buildSub(true);
  let schedule_type = 'none';
  let cron_expr = '';
  if (backupType === 'full') {
    schedule_type = fullSched.type || 'none';
    cron_expr = fullSched.cron;
  } else if (backupType === 'incremental') {
    schedule_type = incSched.type || 'none';
    cron_expr = incSched.cron;
  }
  const data: Record<string, any> = {
    name: form.name,
    biz_system: form.biz_system.trim(),
    db_type: form.db_type,
    host: form.host,
    port: form.port == null || form.port === undefined || (form.port as any) === '' ? null : Number(form.port),
    username: form.username,
    password: form.password,
    db_name: form.db_name,
    backup_type: backupType,
    backup_mode: form.backup_mode || 'logical',
    schedule_type,
    cron_expr,
    interval_minutes: form.interval_minutes
      ? Math.max(1, Number.parseInt(String(form.interval_minutes), 10) || 1)
      : null,
    mixed_backup: mixed ? 1 : 0,
    full_schedule_type: mixed ? fullSched.type || 'none' : 'none',
    full_schedule_expr: mixed ? fullSched.cron : '',
    full_schedule_days: mixed ? fullSched.days : '',
    incremental_schedule_type: mixed ? incSched.type || 'none' : 'none',
    incremental_schedule_expr: mixed ? incSched.cron : '',
    incremental_schedule_days: mixed ? incSched.days : '',
    bandwidth_limit: Number(form.bandwidth_limit) || 0,
    compress_level: Number(form.compress_level) || 0,
    retention_days: Number(form.retention_days || 30),
    encrypt_pwd: form.encrypt_pwd,
    extra_options: JSON.stringify(eo),
    enabled: form.enabled ? 1 : 0,
  };
  if (!data.biz_system) {
    message.warning('请填写业务系统');
    return;
  }
  if (!String(data.name || '').trim()) {
    message.warning('请填写任务名称');
    return;
  }
  saving.value = true;
  try {
    if (form.id) await tasksApi.update(form.id, data);
    else await tasksApi.create(data);
    message.success(form.id ? '任务已更新' : '任务已创建');
    open.value = false;
    emit('saved');
  } catch {
    /* 请求层已提示，保留输入 */
  } finally {
    saving.value = false;
  }
}

const summary = computed(() => {
  const dbNames = meta.displayNames || {};
  const bt: Record<string, string> = { full: '全量备份', incremental: '增量备份', mixed: '组合（全量+增量）' };
  const bm: Record<string, string> = {
    logical: '逻辑备份',
    physical: '物理备份',
    custom: '自定义脚本',
    hot_copy: '在线热备（Oracle 非归档应急）',
  };
  const daysText = (days: number[], time: string) =>
    days.length
      ? `每周 ${days.map((d) => DAY_NAMES[d] || '').join('、')} ${time}（不勾选星期 = 不自动调度，仅手动）`
      : '不自动调度（仅手动触发）';
  const rows: Array<[string, string]> = [
    ['业务系统', form.biz_system || '-'],
    ['任务名称', form.name || '-'],
    ['数据库类型', dbDisplayName(form.db_type, dbNames)],
    ['备份方式', bm[form.backup_mode] || form.backup_mode],
    ['备份类型', bt[form.backup_type] || form.backup_type],
    ['连接方式', isAgent.value ? 'Agent 代理' : form.backup_transport === 'lan' ? '直连（TCP/IP）' : '自动'],
  ];
  if (isAgent.value) rows.push(['Agent 主机', form.agent_host_id || '-']);
  rows.push(['数据库 IP / 端口', `${form.host || '-'} : ${form.port ?? '-'}`]);
  rows.push(['数据库用户名', form.username || '-']);
  rows.push(['数据库/实例名', form.db_name || '留空 = 全实例备份']);
  rows.push(['密码', form.password ? '已填写' : form.id ? '沿用已存密码' : '未填写']);
  if (form.backup_type === 'mixed') {
    rows.push(['全量调度', daysText(form.full_days, form.full_time)]);
    rows.push(['增量调度', daysText(form.inc_days, form.inc_time)]);
  } else if (form.backup_type === 'incremental') {
    rows.push(['调度方式', daysText(form.inc_days, form.inc_time)]);
  } else {
    rows.push(['调度方式', daysText(form.full_days, form.full_time)]);
  }
  rows.push(['类型参数 (JSON)', form.extra_text.length > 200 ? `${form.extra_text.slice(0, 200)}…` : form.extra_text]);
  rows.push(['启用状态', form.enabled ? '启用' : '停用']);
  return rows;
});

function onCustomScopeChange() {
  toggleCustomTables();
}

defineExpose({ open: openWizard });
</script>

<template>
  <Modal
    v-model:open="open"
    :footer="null"
    :title="form.id ? '编辑任务' : '新建备份任务'"
    :width="1040"
    @cancel="open = false"
  >
    <div class="mb-4 flex flex-wrap items-center gap-2">
      <template v-for="(s, i) in STEPS" :key="i">
        <button
          class="flex items-center gap-1 rounded px-2 py-1 text-sm"
          :class="step === i + 1 ? 'bg-teal-600 text-white' : step > i + 1 ? 'text-teal-600' : 'text-gray-400'"
          type="button"
          @click="goStep(i + 1)"
        >
          <span class="inline-flex h-5 w-5 items-center justify-center rounded-full border text-xs">
            {{ i + 1 }}
          </span>
          {{ s }}
        </button>
        <span v-if="i < STEPS.length - 1" class="text-gray-300">→</span>
      </template>
    </div>

    <div class="max-h-[68vh] overflow-auto pr-1">
      <!-- 第 1 步 -->
      <div v-if="step === 1">
        <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
          <div>
            <div class="mb-1 text-sm">业务系统 <span class="text-red-500">*</span></div>
            <Input v-model:value="form.biz_system" placeholder="如：OA 办公系统、核心交易库" />
          </div>
          <div>
            <div class="mb-1 text-sm">任务名称 <span class="text-red-500">*</span></div>
            <Input v-model:value="form.name" />
          </div>
          <div>
            <div class="mb-1 text-sm">数据库类型 <span class="text-red-500">*</span></div>
            <Select
              v-model:value="form.db_type"
              :options="dbTypeOptions"
              class="w-full"
              show-search
              option-filter-prop="label"
              @change="onTypeChange()"
            />
          </div>
          <div>
            <div class="mb-1 text-sm">连接方式</div>
            <Select
              v-model:value="form.backup_transport"
              :options="[
                { label: '自动（有 Agent 优先走 Agent）', value: 'auto' },
                { label: 'Agent 代理（选 Agent 主机，免填主机 IP）', value: 'lanfree' },
                { label: '直连（TCP/IP，不用 Agent）', value: 'lan' },
              ]"
              class="w-full"
            />
          </div>
          <div>
            <div class="mb-1 text-sm">备份方式 <span class="text-red-500">*</span></div>
            <Select
              v-model:value="form.backup_mode"
              :options="backupModeOptions"
              class="w-full"
              @change="enforceBackupMode"
            />
          </div>
          <div>
            <div class="mb-1 text-sm">备份类型 <span class="text-red-500">*</span></div>
            <Select
              v-model:value="form.backup_type"
              :options="[
                { label: '全量备份', value: 'full' },
                { label: '增量备份', value: 'incremental' },
                { label: '组合（全量+增量）', value: 'mixed' },
              ]"
              class="w-full"
            />
          </div>
          <div>
            <div class="mb-1 text-sm">备份文件格式</div>
            <Select
              v-model:value="form.dump_format"
              :disabled="dumpFormatDisabled"
              :options="dumpFormatOptions.map((x) => ({ label: x.label, value: x.v }))"
              class="w-full"
              :placeholder="dumpFormatDisabled ? '（当前备份方式由数据库原生工具决定）' : ''"
            />
            <div class="mt-1 text-xs text-gray-500">{{ dumpFormatTip }}</div>
          </div>
          <div class="flex items-end pb-1">
            <Checkbox v-model:checked="form.enabled">启用</Checkbox>
          </div>
          <div class="md:col-span-2">
            <div class="mb-1 text-sm">{{ dbNameLabel }}</div>
            <div class="flex flex-wrap gap-2">
              <Input v-model:value="form.db_name" :placeholder="dbNamePlaceholder" />
              <Button @click="testConn">测试连接</Button>
            </div>
            <div
              v-if="testConnMsg"
              class="mt-1 text-xs"
              :class="testConnOk ? 'text-green-600' : 'text-red-500'"
            >
              {{ testConnMsg }}
            </div>
            <div class="mt-1 text-xs text-gray-500">
              全实例 = 不填库名；只备份单个库请填库名。系统库默认排除，可在「高级选项」勾选包含。
            </div>
            <div v-if="isContainer" class="mt-1 text-xs text-yellow-600">
              容器化负载：目标地址填 Docker 宿主机 / K8s 管理节点（走纳管 SSH 主机或任务内 SSH 凭据）；目标端零安装；数据库用户名/密码对该类型无意义，可留空；容器化负载没有通用块级增量，增量/差异会如实回退为全量。
            </div>
          </div>
          <template v-if="isAgent">
            <div class="md:col-span-2">
              <div class="mb-1 text-sm">Agent 主机 <span class="text-red-500">*</span></div>
              <Select
                v-model:value="form.agent_host_id"
                :options="agentOptions"
                class="w-full"
                @change="applyAgentHost"
              />
              <div class="mt-1 text-xs text-gray-500">{{ agentHostHint }}</div>
            </div>
          </template>
          <template v-else>
            <div class="md:col-span-2">
              <div class="mb-1 text-sm">数据库 IP 地址 <span class="text-red-500">*</span></div>
              <Input v-model:value="form.host" placeholder="数据库服务器 IP 或主机名（如 192.168.1.10）" @blur="onHostBlur" />
              <div v-if="hostChannelHint" class="mt-1 text-xs text-gray-500">{{ hostChannelHint }}</div>
            </div>
          </template>
          <div>
            <div class="mb-1 text-sm">端口 <span class="text-red-500">*</span></div>
            <InputNumber v-model:value="form.port" :max="65535" :min="1" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">数据库用户名</div>
            <Input v-model:value="form.username" />
          </div>
          <div>
            <div class="mb-1 text-sm">数据库密码</div>
            <InputPassword v-model:value="form.password" placeholder="留空表示不修改" />
          </div>
        </div>

        <!-- 按天调度 -->
        <div class="mt-3 rounded border p-3">
          <div class="mb-1 text-xs text-gray-500">{{ scheduleTip }}</div>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div v-show="form.backup_type !== 'incremental'">
              <div class="mb-1 text-sm text-teal-600">全量调度（按天）</div>
              <CheckboxGroup v-model:value="form.full_days" :options="DAY_OPTIONS" class="mb-2" />
              <Input v-model:value="form.full_time" style="max-width: 160px" type="time" />
            </div>
            <div v-show="form.backup_type !== 'full'">
              <div class="mb-1 text-sm text-green-600">增量调度（按天）</div>
              <CheckboxGroup v-model:value="form.inc_days" :options="DAY_OPTIONS" class="mb-2" />
              <Input v-model:value="form.inc_time" style="max-width: 160px" type="time" />
            </div>
          </div>
        </div>

        <!-- 自定义脚本 -->
        <div v-if="isCustom" class="mt-3 rounded border p-3">
          <div class="mb-2 text-sm font-medium">自定义备份脚本（在数据库服务器上以 bash 执行）</div>
          <div class="mb-2 text-xs text-gray-500">
            平台注入环境变量：PLATFORM_DB_HOST / PORT / USER / PASSWORD / NAME / TYPE / BACKUP_TYPE / BACKUP_SCOPE / TABLES / BACKUP_DIR。
            脚本退出码 0 = 成功；必须把备份产物写入 $PLATFORM_BACKUP_DIR，平台自动拉回并计算大小与 sha256。
          </div>
          <div class="mb-2 grid grid-cols-1 gap-2 md:grid-cols-3">
            <div>
              <div class="mb-1 text-sm">备份范围</div>
              <Select
                v-model:value="form.custom_scope"
                :options="[
                  { label: '全库（单库全部表）', value: 'full_database' },
                  { label: '单表 / 多表', value: 'single_table' },
                  { label: '全实例（所有库）', value: 'full_instance' },
                ]"
                class="w-full"
                @change="onCustomScopeChange"
              />
            </div>
            <div v-if="form.custom_scope === 'single_table'">
              <div class="mb-1 text-sm">表名（逗号分隔）</div>
              <div class="flex flex-wrap gap-2">
                <Input v-model:value="form.custom_tables" placeholder="t_order,t_user" />
                <Button @click="openTablePicker">选择表</Button>
              </div>
            </div>
            <div class="flex items-end">
              <Button @click="fillTemplate">按范围填充脚本模板</Button>
            </div>
          </div>
          <div class="mb-1 text-sm">备份脚本 (bash)</div>
          <Textarea v-model:value="form.custom_script" :rows="7" placeholder="#!/bin/bash&#10;mysqldump -h $PLATFORM_DB_HOST ... > $PLATFORM_BACKUP_DIR/mybackup.sql.gz" />
          <div class="mt-2 grid grid-cols-1 gap-2 md:grid-cols-2">
            <div>
              <div class="mb-1 text-sm">产物目录（可选，默认平台自动分配）</div>
              <Input v-model:value="form.custom_artifact_dir" placeholder="/var/tmp/platform_backup/..." />
            </div>
            <div>
              <div class="mb-1 text-sm">超时秒数（可选，默认 7200）</div>
              <InputNumber v-model:value="form.custom_timeout" :min="60" class="w-full" />
            </div>
          </div>
          <div class="mt-2 mb-1 text-sm">恢复脚本 (bash，可选)</div>
          <Textarea v-model:value="form.custom_restore" :rows="3" placeholder="#!/bin/bash&#10;gunzip -c $PLATFORM_BACKUP_FILE | mysql ... $PLATFORM_RESTORE_DB" />
        </div>
      </div>

      <!-- 第 2 步 -->
      <div v-else-if="step === 2">
        <Alert
          class="mb-3"
          message="根据所选数据库类型显示对应参数。MySQL/PG 可在下方可视化选择库/表；其他类型或高级参数请用右侧 JSON 编辑。无需先保存任务：「拉取库列表」「选择表」「测试连接」「JDBC 测试」都直接按第 1 步填写的连接参数探测。"
          show-icon
          type="info"
        />
        <div v-if="pickerVisible" class="mb-3 rounded border p-3">
          <div class="mb-2 flex flex-wrap items-center gap-2">
            <Button @click="fetchDatabases">拉取库列表</Button>
            <Button @click="jdbcTest">JDBC 测试</Button>
            <span
              class="text-xs"
              :class="
                pickStatusKind === 'ok'
                  ? 'text-green-600'
                  : pickStatusKind === 'err'
                    ? 'text-red-500'
                    : pickStatusKind === 'warn'
                      ? 'text-yellow-600'
                      : 'text-gray-500'
              "
            >
              {{ pickStatus }}
            </span>
          </div>
          <div
            v-if="jdbcMsg"
            class="mb-2 text-xs"
            :class="jdbcOk ? 'text-green-600' : 'text-red-500'"
          >
            {{ jdbcMsg }}
          </div>
          <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
            <div>
              <div class="mb-1 text-sm">备份范围</div>
              <Select
                v-model:value="form.pick_mode"
                :options="[
                  { label: '单库（用「数据库/实例名」）', value: 'single' },
                  { label: '多库（从下面多选）', value: 'schemas' },
                  { label: '单库指定表（库和表都选）', value: 'tables' },
                  { label: '全实例（备份所有库）', value: 'all' },
                ]"
                class="w-full"
                @change="onModeChange"
              />
            </div>
            <div class="md:col-span-2">
              <div class="mb-1 text-sm">已选 <Tag>{{ form.pick_selected.length }}</Tag></div>
              <Select
                v-model:value="form.pick_selected"
                :disabled="!pickerHasData || form.pick_mode === 'single' || form.pick_mode === 'all'"
                :options="pickerOptions"
                class="w-full"
                mode="multiple"
                placeholder="点击「拉取库列表」后选择"
                @change="onPickChange"
              />
              <div class="mt-1 flex gap-2">
                <Button
                  :disabled="!pickerHasData"
                  size="small"
                  @click="form.pick_selected = [...pickOptions]; onPickChange()"
                >
                  全选
                </Button>
                <Button size="small" @click="form.pick_selected = []; onPickChange()">清空</Button>
              </div>
            </div>
          </div>
          <div class="mt-2 flex flex-wrap gap-4">
            <Checkbox v-model:checked="form.schema_only" @change="onModeChange">仅结构（不要数据）</Checkbox>
            <Checkbox v-model:checked="form.data_only" @change="onModeChange">仅数据（不要建表语句）</Checkbox>
            <Checkbox v-model:checked="form.include_sys" @change="onModeChange">全实例时包含系统库（默认仅业务库）</Checkbox>
          </div>
          <div v-if="isProbackup" class="mt-2 grid grid-cols-1 gap-2 md:grid-cols-3">
            <div>
              <div class="mb-1 text-sm">物理备份工具（openGauss/磐维）</div>
              <Select
                v-model:value="form.physical_tool"
                :options="[
                  { label: '默认（gs_basebackup，仅全量）', value: '' },
                  { label: 'gs_probackup（全量+增量）', value: 'gs_probackup' },
                ]"
                class="w-full"
                @change="onModeChange"
              />
            </div>
            <div>
              <div class="mb-1 text-sm">probackup 目录（数据库服务器侧）</div>
              <Input v-model:value="form.probackup_dir" placeholder="/data/gs_probackup（留空=默认）" @blur="onModeChange" />
            </div>
            <div>
              <div class="mb-1 text-sm">数据目录 PGDATA（可留空自动发现）</div>
              <Input v-model:value="form.probackup_pgdata" placeholder="多实例主机必须显式指定" @blur="onModeChange" />
            </div>
          </div>
          <div class="mt-2 text-xs text-gray-500">
            提示：MySQL/MariaDB 单库 = mysqldump &lt;db&gt;，全实例 = --all-databases；PostgreSQL/Kingbase 单库 = pg_dump/sys_dump -d &lt;db&gt;，<b>库名留空 = 全实例</b>（逐库导出 + 全局对象打包为 .tar.gz，恢复时自动建缺失的库）。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">类型参数 (JSON)</div>
          <Textarea
            v-model:value="form.extra_text"
            :rows="8"
            class="font-mono"
            placeholder='{"key": "value"}'
          />
          <div class="mt-1 text-xs text-gray-500">
            高级 / 透传参数，例如 <code>--set-gtid-purged=OFF</code> 填 <code>{&quot;extra_args&quot;: &quot;--set-gtid-purged=OFF&quot;}</code>；自定义脚本的环境变量在「高级设置」页填写。
          </div>
        </div>
      </div>

      <!-- 第 3 步 -->
      <div v-else-if="step === 3">
        <div class="rounded border p-3">
          <Checkbox v-model:checked="form.ssh_same">数据库服务器 SSH 执行通道（可选，推荐开启）</Checkbox>
          <div class="mt-1 mb-2 text-xs text-gray-500">
            开启后优先通过 SSH 在数据库服务器上执行备份/恢复——无需纳管主机、无需安装 agent。SSH 地址留空 = 与上方数据库主机同机；凭据加密存储。
          </div>
          <div v-if="form.ssh_same" class="mb-2 grid grid-cols-1 gap-2 md:grid-cols-4">
            <div>
              <div class="mb-1 text-sm">SSH 地址</div>
              <Input v-model:value="form.ssh_addr" placeholder="留空 = 与数据库同机" />
            </div>
            <div>
              <div class="mb-1 text-sm">SSH 端口</div>
              <InputNumber v-model:value="form.ssh_port" :max="65535" :min="1" class="w-full" />
            </div>
            <div>
              <div class="mb-1 text-sm">SSH 用户名</div>
              <Input v-model:value="form.ssh_user" placeholder="root" />
            </div>
            <div>
              <div class="mb-1 text-sm">SSH 密码</div>
              <InputPassword v-model:value="form.ssh_pwd" placeholder="留空表示不修改" />
              <div class="text-xs text-gray-500">{{ form.ssh_state }}</div>
            </div>
          </div>
          <div class="mb-2">
            <div class="mb-1 text-sm">已纳管 SSH 备份机（可选）</div>
            <Select v-model:value="form.ssh_host" :options="sshHostOptions" class="w-full" />
            <div class="mt-1 text-xs text-gray-500">
              指定在已纳管主机上执行备份 / 恢复；留空 = 自动按数据库地址匹配纳管主机，匹配不到时再使用上方 SSH 凭据（未纳管也能执行）。
            </div>
          </div>
          <div class="mb-2">
            <div class="mb-1 text-sm">备份命令所在目录（可选，手动兜底，全数据库类型生效）</div>
            <Input v-model:value="form.tool_path" placeholder="Linux 冒号分隔，如 /opt/mssql-tools/bin；Windows 分号分隔，如 D:\dmdbms\bin" />
          </div>
          <div class="mb-2">
            <div class="mb-1 text-sm">逻辑导出通道（仅达梦）</div>
            <Select
              v-model:value="form.logical_channel"
              :options="[
                { label: '自动（优先 dexp / dimp，探测不到时改用 JDBC 逻辑导出）', value: '' },
                { label: '仅客户端工具（dexp / dimp）', value: 'tool' },
                { label: '仅 JDBC 逻辑导出（无需 dexp/dimp）', value: 'jdbc' },
              ]"
              class="w-full"
            />
          </div>
          <div class="mb-2 grid grid-cols-1 gap-2 md:grid-cols-2">
            <div>
              <div class="mb-1 text-sm">数据库 OS 用户（可选，环境适配）</div>
              <Input v-model:value="form.db_os_user" placeholder="留空 = 按纳管主机或数据库类型默认（oracle / dmdba / omm / kingbase / postgres）" />
            </div>
            <div>
              <div class="mb-1 text-sm">RMAN 临时备份目录（可选，仅 Oracle 物理备份）</div>
              <Input v-model:value="form.rman_temp_dir" placeholder="如 /data/oracle_backup（留空 = 默认 /u01/app/oracle/backup）" />
            </div>
            <div>
              <div class="mb-1 text-sm">RMAN 通道数（可选，仅 Oracle 物理备份）</div>
              <Select
                v-model:value="form.rman_channels"
                :options="[
                  { label: '默认（单连接）', value: '' },
                  { label: '2 通道', value: '2' },
                  { label: '4 通道', value: '4' },
                  { label: '6 通道', value: '6' },
                  { label: '8 通道', value: '8' },
                ]"
                class="w-full"
              />
            </div>
            <div>
              <div class="mb-1 text-sm">引擎并行度（可选，单任务内部并行）</div>
              <Select
                v-model:value="form.engine_parallel"
                :options="[
                  { label: '自动（按平台并发上限推算）', value: '' },
                  { label: '1 路（强制串行）', value: '1' },
                  { label: '2 路', value: '2' },
                  { label: '4 路', value: '4' },
                  { label: '6 路', value: '6' },
                  { label: '8 路', value: '8' },
                ]"
                class="w-full"
              />
            </div>
            <div>
              <div class="mb-1 text-sm">在线热备表空间（可选，仅 Oracle 在线热备模式）</div>
              <Input v-model:value="form.hot_copy_tablespaces" placeholder="留空=全库；如：USERS 或 USERS,EXAMPLE" />
            </div>
            <div>
              <div class="mb-1 text-sm">备份前坏块检测（A7）</div>
              <div class="flex items-center gap-2">
                <Checkbox v-model:checked="form.bad_block_check">启用</Checkbox>
                <Select
                  v-model:value="form.bad_block_mode"
                  :options="[
                    { label: '快速模式（SQL/CHECK QUICK，秒级）', value: 'fast' },
                    { label: '全库校验（Oracle RMAN VALIDATE，读全库）', value: 'full' },
                  ]"
                  style="width: 260px"
                />
              </div>
            </div>
          </div>
          <div class="mb-2 flex flex-wrap gap-x-4 gap-y-1">
            <Checkbox v-model:checked="form.stream_direct">流式直采（客户端零落盘，默认开启）</Checkbox>
            <Checkbox v-model:checked="form.parallel_pull">备份片并行拉回（多产物文件时生效）</Checkbox>
            <Checkbox v-model:checked="form.chunk_store">备份产物块化入库（产物被清理后仍可回填恢复）</Checkbox>
            <Checkbox v-model:checked="form.auto_discover">新建库自动纳管（防止新建库后忘记加入备份计划）</Checkbox>
          </div>
          <div class="mb-2">
            <div class="mb-1 text-sm">远端暂存目录（可选，全数据库类型生效）</div>
            <Input v-model:value="form.backup_stage_dir" placeholder="如 /data/aidbm_stage（留空 = 数据库服务器 /tmp/bk_stage）" />
          </div>
        </div>

        <div class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-4">
          <div>
            <div class="mb-1 text-sm">保留天数</div>
            <InputNumber v-model:value="form.retention_days" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">加密密码</div>
            <InputPassword v-model:value="form.encrypt_pwd" placeholder="可选" />
          </div>
          <div class="flex items-end pb-1">
            <Checkbox v-model:checked="form.encrypt_pool">启用 AES-256-GCM 存储池加密</Checkbox>
          </div>
          <div>
            <div class="mb-1 text-sm">压缩级别</div>
            <InputNumber v-model:value="form.compress_level" :max="22" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">流量控制（限速 KB/s）</div>
            <InputNumber v-model:value="form.bandwidth_limit" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">限速时段开始</div>
            <Input v-model:value="form.rate_start" type="time" />
          </div>
          <div>
            <div class="mb-1 text-sm">限速时段结束</div>
            <Input v-model:value="form.rate_end" type="time" />
          </div>
          <div>
            <div class="mb-1 text-sm">执行超时（秒，0=不限时）</div>
            <InputNumber v-model:value="form.cmd_timeout" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">空闲超时（秒，0=默认 1800s）</div>
            <InputNumber v-model:value="form.idle_timeout" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">失败重试间隔（秒）</div>
            <InputNumber v-model:value="form.retry_interval" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">失败重试次数（0=不重试）</div>
            <InputNumber v-model:value="form.retry_max" :min="0" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">调度间隔（分钟）</div>
            <InputNumber v-model:value="form.interval_minutes" :min="1" class="w-full" />
          </div>
          <div class="flex items-end pb-1 md:col-span-2">
            <Checkbox v-model:checked="form.resume_enabled">断点续传：中断后从已传字节继续</Checkbox>
          </div>
          <div class="md:col-span-4">
            <div class="mb-1 text-sm">自定义环境变量（可选，所有数据库类型生效）</div>
            <Textarea
              v-model:value="form.env_vars"
              :rows="3"
              placeholder="每行一条 KEY=VALUE，例如：&#10;NLS_LANG=AMERICAN_AMERICA.AL32UTF8&#10;PGOPTIONS=-c statement_timeout=0"
            />
            <div class="mt-1 text-xs text-gray-500">
              随任务注入备份/恢复执行环境：本机命令、远程 SSH 命令、自定义脚本均生效；PATH 会以「前缀」合并而非覆盖。
            </div>
          </div>
        </div>
      </div>

      <!-- 第 4 步 -->
      <div v-else>
        <Alert
          class="mb-3"
          message="请核对以下配置摘要，确认无误后点击「保存」。带 * 为必填项，返回对应步骤可修改。"
          show-icon
          type="info"
        />
        <div class="rounded border p-3">
          <table class="w-full text-sm">
            <tbody>
              <tr v-for="(row, ri) in summary" :key="ri" class="border-b last:border-b-0">
                <th class="w-36 py-1.5 text-left font-normal text-gray-500">{{ row[0] }}</th>
                <td class="py-1.5 break-all">{{ row[1] }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <div class="mt-4 flex justify-end gap-2">
      <Button @click="open = false">取消</Button>
      <Button v-if="step > 1" @click="prev">上一步</Button>
      <Button v-if="step < 4" type="primary" @click="next">下一步</Button>
      <Button v-if="step === 4" :loading="saving" type="primary" @click="save">保存</Button>
    </div>

    <Modal
      v-model:open="tablePickOpen"
      cancel-text="取消"
      ok-text="确定"
      title="选择要备份的表"
      :width="560"
      @ok="confirmTablePick"
    >
      <div class="mb-2 text-xs text-gray-500">{{ tablePickHint }}</div>
      <div class="max-h-[380px] overflow-auto">
        <label
          v-for="row in tablePickRows"
          :key="row.name"
          class="flex cursor-pointer items-center gap-2 border-b py-1 text-sm"
        >
          <Checkbox v-model:checked="row.checked" />
          {{ row.name }}
        </label>
      </div>
    </Modal>
  </Modal>
</template>
