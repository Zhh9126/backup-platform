<script lang="ts" setup>
/**
 * 数据部署（/deploy）：在新建空机器上部署数据库实例（用于恢复演练）。
 *
 * 旧模板注入的 deploy_type_groups / deploy_type_labels 无等价 API：
 * 分组/顺序按旧 app.py 常量保留，标签用 /api/meta.display_names 兜底为类型原值。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue';

import {
  Alert,
  Button,
  Input,
  InputNumber,
  Modal,
  Pagination,
  Progress,
  Radio,
  RadioGroup,
  Select,
  Spin,
  Table,
  message,
} from 'ant-design-vue';

import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  formatBytes,
  formatDateTime,
  getErrorMessage,
} from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import { useAidbmMeta } from '../_shared/useAidbmMeta';

type Row = Record<string, any>;

const PAGE_SIZE = 10;

const DEPLOY_GROUPS: Array<{ label: string; types: string[] }> = [
  {
    label: 'MySQL 系',
    types: ['mysql', 'mariadb', 'percona', 'tdsql_mysql', 'gbase', 'polardb_mysql', 'hotdb'],
  },
  {
    label: 'PostgreSQL 系',
    types: [
      'postgresql',
      'highgo',
      'vastbase',
      'uxdb',
      'antdb',
      'fusiondb',
      'sgrbdpg',
      'polardb_pg',
      'tdsql_pg',
    ],
  },
  { label: 'openGauss 系', types: ['opengauss', 'mogdb'] },
  { label: '国产/商业库', types: ['oracle', 'kingbase', 'dameng'] },
  { label: 'NoSQL', types: ['redis', 'mongodb'] },
];

const DEFAULT_PARAMS: Record<string, Row> = {
  mysql: {
    base: '/usr/local/mysql',
    data: '/data/mysql',
    port: 3306,
    version: '9.3.0',
    mysql_charset: 'utf8mb4',
    mysql_max_conn: '200',
    mysql_buffer: '512',
    mysql_server_id: '1',
    mysql_binlog: '1',
  },
  postgresql: {
    base: '/usr/local/pgsql',
    data: '/data/pgsql',
    port: 5432,
    version: '16',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  oracle: {
    base: '/u01/app/oracle',
    data: '/u01/oradata',
    port: 1521,
    version: '19C',
    ora_sid: 'orcl',
    ora_charset: 'AL32UTF8',
    ora_ncharset: 'AL16UTF16',
    ora_mem: '40',
    ora_cdb: '1',
    ora_pdb: 'pdb',
    ora_os_pwd: 'oracle',
  },
  kingbase: {
    base: '/opt/Kingbase/ES/V9',
    data: '/data/kingbase',
    port: 54321,
    version: 'V9',
    kb_mode: 'pg',
    kb_encoding: 'UTF8',
    kb_max_conn: '200',
    kb_shared_buf: '256MB',
  },
  dameng: {
    base: '/opt/dmdbms',
    data: '/data/dmdbms',
    port: 5236,
    version: '8',
    dm_instance: 'DMSERVER',
    dm_charset: '1',
    dm_page: '32',
    dm_case: '1',
    dm_sysdba: 'Dameng123',
  },
  redis: {
    base: '/usr/local/redis',
    data: '/data/redis',
    port: 6379,
    version: '7.2',
    redis_maxmem: '1gb',
    redis_evict: 'allkeys-lru',
    redis_aof: 'yes',
    redis_cluster: '',
  },
  mongodb: {
    base: '/usr/local/mongodb',
    data: '/data/mongodb',
    port: 27017,
    version: '7.0',
    mongo_repl: '',
    mongo_cache: '1',
    mongo_auth: '1',
  },
  opengauss: {
    base: '/opt/gaussdb5',
    data: '/data/gaussdb5/data/db1',
    port: 26000,
    version: '6.0.0',
    og_os_user: 'omm',
    og_app_user: 'gaussadmin',
    og_init_pwd: 'Gauss@123',
  },
  mariadb: {
    base: '/usr/local/mariadb',
    data: '/data/mariadb',
    port: 3307,
    version: '10.11',
    mysql_charset: 'utf8mb4',
    mysql_max_conn: '200',
    mysql_buffer: '512',
    mysql_server_id: '1',
    mysql_binlog: '1',
  },
  percona: {
    base: '/usr/local/percona',
    data: '/data/percona',
    port: 3308,
    version: '8.0',
    mysql_charset: 'utf8mb4',
    mysql_max_conn: '200',
    mysql_buffer: '512',
    mysql_server_id: '1',
    mysql_binlog: '1',
  },
  tdsql_mysql: {
    base: '/usr/local/tdsql',
    data: '/data/tdsql',
    port: 3309,
    version: '8.0',
    mysql_charset: 'utf8mb4',
    mysql_max_conn: '200',
    mysql_buffer: '512',
    mysql_server_id: '1',
    mysql_binlog: '1',
  },
  gbase: {
    base: '/opt/gbase',
    data: '/data/gbase',
    port: 5258,
    version: '8a',
    mysql_charset: 'utf8mb4',
    mysql_max_conn: '200',
    mysql_buffer: '512',
    mysql_server_id: '1',
    mysql_binlog: '1',
  },
  polardb_mysql: {
    base: '/usr/local/polardb',
    data: '/data/polardb',
    port: 3310,
    version: '8.0',
    mysql_charset: 'utf8mb4',
    mysql_max_conn: '200',
    mysql_buffer: '512',
    mysql_server_id: '1',
    mysql_binlog: '1',
  },
  hotdb: {
    base: '/usr/local/hotdb',
    data: '/data/hotdb',
    port: 3323,
    version: '8.0',
    mysql_charset: 'utf8mb4',
    mysql_max_conn: '200',
    mysql_buffer: '512',
    mysql_server_id: '1',
    mysql_binlog: '1',
  },
  highgo: {
    base: '/opt/highgo',
    data: '/data/highgo',
    port: 5866,
    version: '9',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  vastbase: {
    base: '/opt/vastbase',
    data: '/data/vastbase',
    port: 5432,
    version: 'V2',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  uxdb: {
    base: '/opt/uxdb',
    data: '/data/uxdb',
    port: 5432,
    version: 'V6',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  antdb: {
    base: '/opt/antdb',
    data: '/data/antdb',
    port: 5432,
    version: '7',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  fusiondb: {
    base: '/opt/fusiondb',
    data: '/data/fusiondb',
    port: 5432,
    version: '9',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  sgrbdpg: {
    base: '/opt/sgrdb',
    data: '/data/sgrdb',
    port: 5432,
    version: '7',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  polardb_pg: {
    base: '/usr/local/polardbpg',
    data: '/data/polardbpg',
    port: 1921,
    version: '11',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  tdsql_pg: {
    base: '/usr/local/tdsqlpg',
    data: '/data/tdsqlpg',
    port: 11345,
    version: '10',
    pg_encoding: 'UTF8',
    pg_max_conn: '100',
    pg_shared_buf: '128MB',
    pg_wal: 'replica',
    pg_locale: 'zh_CN.UTF-8',
  },
  mogdb: {
    base: '/opt/mogdb',
    data: '/data/mogdb/data/db1',
    port: 26000,
    version: '5.0',
    og_os_user: 'omm',
    og_app_user: 'gaussadmin',
    og_init_pwd: 'Gauss@123',
  },
};

const meta = useAidbmMeta();

const deployments = ref<Row[]>([]);
const loading = ref(false);
const errorText = ref('');
const page = ref(1);

const modalOpen = ref(false);
const saving = ref(false);
const uploading = ref(false);
const uploadPct = ref(0);
const uploadText = ref('');
const formError = ref('');
const hosts = ref<Row[]>([]);
const packageFile = ref<File | null>(null);
const dependencyFile = ref<File | null>(null);
const packageInput = ref<HTMLInputElement | null>(null);
const dependencyInput = ref<HTMLInputElement | null>(null);
const packageInfoText = ref('');
const depInfoText = ref('');

const form = reactive<Row>({
  base_dir: '',
  data_dir: '',
  db_type: 'mysql',
  dependency_path: '',
  direct_host: '',
  direct_password: '',
  direct_port: 22,
  direct_user: 'root',
  host_id: '',
  hostname: '',
  hostMode: 'managed',
  kb_encoding: 'UTF8',
  kb_max_conn: '200',
  kb_mode: 'pg',
  kb_shared_buf: '256MB',
  mongo_auth: '1',
  mongo_cache: '1',
  mongo_repl: '',
  mysql_binlog: '1',
  mysql_buffer: '512',
  mysql_charset: 'utf8mb4',
  mysql_max_conn: '200',
  mysql_server_id: '1',
  name: '',
  ora_cdb: '1',
  ora_charset: 'AL32UTF8',
  ora_mem: '40',
  ora_ncharset: 'AL16UTF16',
  ora_os_pwd: 'oracle',
  ora_pdb: 'pdb',
  ora_sid: 'orcl',
  package_path: '',
  package_path_remote: '',
  password: '',
  pg_encoding: 'UTF8',
  pg_locale: 'zh_CN.UTF-8',
  pg_max_conn: '100',
  pg_shared_buf: '128MB',
  pg_wal: 'replica',
  pkg_source: 'upload',
  port: 3306,
  redis_aof: 'yes',
  redis_cluster: '',
  redis_evict: 'allkeys-lru',
  redis_maxmem: '1gb',
  root_password: '',
  version: '',
  dm_case: '1',
  dm_charset: '1',
  dm_instance: 'DMSERVER',
  dm_page: '32',
  dm_sysdba: 'Dameng123',
});

const logOpen = ref(false);
const logTitle = ref('');
const logContent = ref('');
const logId = ref<null | number | string>(null);
const logLoading = ref(false);
let logTimer: null | ReturnType<typeof setTimeout> = null;

const typeOptions = computed(() =>
  DEPLOY_GROUPS.map((group) => ({
    label: group.label,
    options: group.types.map((t) => ({
      label: meta.value?.display_names?.[t] || t,
      value: t,
    })),
  })),
);

const hostOptions = computed(() =>
  hosts.value.map((h: Row) => ({
    label: `${h.name || h.host_key} (${h.hostname})`,
    value: String(h.id),
  })),
);

const extraBlock = computed(() => {
  const t = form.db_type;
  if (t === 'mysql' || t === 'mariadb') return 'mysql';
  if (t === 'postgresql') return 'pg';
  if (['oracle', 'kingbase', 'dameng', 'redis', 'mongodb'].includes(t)) return t;
  return '';
});

const pagedDeployments = computed(() => {
  const start = (page.value - 1) * PAGE_SIZE;
  return deployments.value.slice(start, start + PAGE_SIZE);
});

const columns: any[] = [
  { dataIndex: 'id', key: 'no', title: '#', width: 56 },
  { dataIndex: 'name', key: 'name', title: '名称', width: 160 },
  { key: 'db_type', title: '类型', width: 120 },
  { key: 'host', title: '主机', width: 150 },
  { key: 'base_dir', title: '版本', width: 150 },
  { key: 'port', title: '端口/SID', width: 90 },
  { key: 'progress', title: '进度', width: 110 },
  { key: 'status', title: '状态', width: 100 },
  { key: 'started_at', title: '开始', width: 165 },
  { key: 'actions', title: '操作', width: 160 },
];

function typeLabel(type: any): string {
  const t = String(type || '');
  return meta.value?.display_names?.[t] || t || '-';
}

function clearFiles() {
  packageFile.value = null;
  dependencyFile.value = null;
  packageInfoText.value = '';
  depInfoText.value = '';
  form.package_path = '';
  form.package_path_remote = '';
  form.dependency_path = '';
  uploadPct.value = 0;
  uploadText.value = '';
  if (packageInput.value) packageInput.value.value = '';
  if (dependencyInput.value) dependencyInput.value.value = '';
}

function applyDefaults() {
  const t = form.db_type;
  const d = DEFAULT_PARAMS[t] || DEFAULT_PARAMS.mysql;
  if (!d) return;
  form.base_dir = d.base;
  form.data_dir = d.data;
  form.port = d.port;
  form.version = d.version;
  for (const key of Object.keys(d)) {
    if (['base', 'data', 'port', 'version'].includes(key)) continue;
    form[key] = d[key];
  }
  message.info(`已加载 ${t} 默认参数`);
}

function resetForm() {
  Object.assign(form, {
    base_dir: '',
    data_dir: '',
    db_type: 'mysql',
    dependency_path: '',
    direct_host: '',
    direct_password: '',
    direct_port: 22,
    direct_user: 'root',
    host_id: '',
    hostname: '',
    hostMode: 'managed',
    name: '',
    package_path: '',
    package_path_remote: '',
    password: '',
    pkg_source: 'upload',
    port: null,
    root_password: '',
    version: '',
  });
  clearFiles();
  formError.value = '';
  applyDefaults();
}

async function loadHosts() {
  try {
    const res = await recoveryApi.getHosts();
    hosts.value = asList<Row>(res);
  } catch {
    hosts.value = [];
  }
}

async function loadDeployments() {
  loading.value = true;
  errorText.value = '';
  try {
    const res = await recoveryApi.listDeployments();
    deployments.value = asList<Row>(res);
    const max = Math.max(1, Math.ceil(deployments.value.length / PAGE_SIZE));
    if (page.value > max) page.value = max;
  } catch (error: any) {
    deployments.value = [];
    errorText.value = getErrorMessage(error, '加载部署列表失败');
  } finally {
    loading.value = false;
  }
}

function openCreate() {
  resetForm();
  modalOpen.value = true;
}

function onPackageChange(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0] || null;
  packageFile.value = file;
  form.package_path = '';
  uploadPct.value = 0;
  uploadText.value = '';
  if (file) {
    packageInfoText.value = `已选文件: ${file.name} (${formatBytes(file.size)})`;
  } else {
    packageInfoText.value = '';
  }
}

function onDependencyChange(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0] || null;
  dependencyFile.value = file;
  form.dependency_path = '';
  depInfoText.value = file
    ? `已选依赖包: ${file.name} (${formatBytes(file.size)})，点击「上传」暂存`
    : '支持 .tar.gz/.tgz/.zip 离线依赖包；内容含 *.rpm 时自动 rpm -Uvh 安装';
}

async function uploadDependency() {
  if (!dependencyFile.value) {
    message.warning('请先选择依赖包文件');
    return;
  }
  const fd = new FormData();
  fd.append('file', dependencyFile.value);
  try {
    const res: any = await recoveryApi.uploadDeploymentFile(fd, {
      timeout: 0,
    } as any);
    form.dependency_path = res?.path || res?.url || '';
    depInfoText.value = `依赖包已暂存: ${dependencyFile.value.name}`;
    message.success('依赖包已上传暂存');
  } catch {
    // 请求层已 toast
  }
}

async function uploadPackage(): Promise<null | string> {
  const file = packageFile.value;
  if (!file) {
    message.warning('请选择安装包文件');
    return null;
  }
  const fd = new FormData();
  fd.append('file', file);
  uploading.value = true;
  uploadPct.value = 0;
  uploadText.value = '正在上传安装包...';
  try {
    const res: any = await recoveryApi.uploadDeploymentFile(fd, {
      onUploadProgress: (event: any) => {
        if (event?.total) {
          const pct = Math.min(100, Math.round((event.loaded / event.total) * 100));
          uploadPct.value = pct;
          uploadText.value = pct < 100 ? '正在上传安装包...' : '上传完成，准备部署...';
        }
      },
      timeout: 0,
    } as any);
    const pkgPath = res?.path;
    if (!pkgPath) throw new Error('上传响应解析失败');
    form.package_path = pkgPath;
    uploadText.value = '上传完成';
    message.success(`安装包已上传: ${file.name} 已暂存`);
    return pkgPath;
  } catch (error: any) {
    uploadText.value = '上传失败';
    message.error(getErrorMessage(error, '上传失败'));
    return null;
  } finally {
    uploading.value = false;
  }
}

function collectConfig(): Row {
  return {
    dm_case: form.dm_case,
    dm_charset: form.dm_charset,
    dm_instance: form.dm_instance,
    dm_page: form.dm_page,
    dm_sysdba: form.dm_sysdba,
    hostname: form.hostname,
    kb_encoding: form.kb_encoding,
    kb_max_conn: form.kb_max_conn,
    kb_mode: form.kb_mode,
    kb_shared_buf: form.kb_shared_buf,
    mongo_auth: form.mongo_auth,
    mongo_cache: form.mongo_cache,
    mongo_repl: form.mongo_repl,
    mysql_binlog: form.mysql_binlog,
    mysql_buffer: form.mysql_buffer,
    mysql_charset: form.mysql_charset,
    mysql_max_conn: form.mysql_max_conn,
    mysql_server_id: form.mysql_server_id,
    ora_cdb: form.ora_cdb,
    ora_charset: form.ora_charset,
    ora_mem: form.ora_mem,
    ora_ncharset: form.ora_ncharset,
    ora_os_pwd: form.ora_os_pwd,
    ora_pdb: form.ora_pdb,
    ora_sid: form.ora_sid,
    pg_encoding: form.pg_encoding,
    pg_locale: form.pg_locale,
    pg_max_conn: form.pg_max_conn,
    pg_shared_buf: form.pg_shared_buf,
    pg_wal: form.pg_wal,
    redis_aof: form.redis_aof,
    redis_cluster: form.redis_cluster,
    redis_evict: form.redis_evict,
    redis_maxmem: form.redis_maxmem,
    root_password: form.root_password,
    version: form.version,
  };
}

async function saveAndDeploy() {
  if (saving.value) return;
  const name = String(form.name || '').trim();
  if (!name) {
    message.warning('请输入部署名称');
    return;
  }
  const managed = form.hostMode === 'managed';
  if (managed) {
    if (!form.host_id) {
      message.warning('请选择目标主机');
      return;
    }
  } else {
    if (!String(form.direct_host || '').trim()) {
      message.warning('请输入目标主机 IP');
      return;
    }
    if (!String(form.direct_user || '').trim()) {
      message.warning('请输入 SSH 用户');
      return;
    }
  }

  saving.value = true;
  formError.value = '';
  try {
    let pkgPath = '';
    if (form.pkg_source === 'upload') {
      const uploaded = await uploadPackage();
      if (!uploaded) return;
      pkgPath = uploaded;
    } else {
      pkgPath = String(form.package_path_remote || '').trim();
      if (!pkgPath) {
        message.warning('请填写目标主机上的安装包路径');
        return;
      }
    }

    // 依赖包：已选文件但未点「上传」时自动上传
    if (!form.dependency_path && dependencyFile.value) {
      try {
        const fd = new FormData();
        fd.append('file', dependencyFile.value);
        const up: any = await recoveryApi.uploadDeploymentFile(fd, {
          timeout: 0,
        } as any);
        form.dependency_path = up?.path || up?.url || '';
      } catch {
        form.dependency_path = '';
      }
    }

    const data: Row = {
      base_dir: form.base_dir,
      config_json: JSON.stringify(collectConfig()),
      data_dir: form.data_dir,
      db_type: form.db_type,
      dependency_path: form.dependency_path || null,
      direct_host: managed ? null : String(form.direct_host || '').trim() || null,
      direct_password: form.direct_password || '',
      direct_port: Number(form.direct_port) || 22,
      direct_user: String(form.direct_user || '').trim() || 'root',
      host_id: managed ? Number(form.host_id) || null : null,
      hostname: form.hostname,
      name,
      package_path: pkgPath,
      password: form.password,
      port: Number(form.port) || null,
      root_password: form.root_password,
    };
    if (!data.host_id && !data.direct_host) {
      message.warning('请选择已纳管主机或直接输入 IP/账号/密码');
      return;
    }

    const res: any = await recoveryApi.createDeployment(data);
    const depId = res?.id;
    message.success(`部署创建成功 ${depId}`);
    const runRes: any = await recoveryApi.runDeployment(depId);
    if (runRes?.accepted) {
      message.success('部署已开始，请查看日志监控进度');
    }
    modalOpen.value = false;
    await loadDeployments();
    setTimeout(() => openLog(depId, name), 800);
  } catch (error: any) {
    formError.value = getErrorMessage(error, '部署失败');
  } finally {
    saving.value = false;
    uploading.value = false;
  }
}

function stopLogPolling() {
  if (logTimer) {
    clearTimeout(logTimer);
    logTimer = null;
  }
}

async function pollLog() {
  if (logId.value === null) return;
  logLoading.value = true;
  try {
    const d: any = await recoveryApi.getDeploymentLog(logId.value);
    logContent.value = d?.log || '(暂无日志)';
  } catch (error: any) {
    logContent.value = `加载日志失败: ${getErrorMessage(error, '未知错误')}`;
    logLoading.value = false;
    return;
  }
  logLoading.value = false;
  if (logOpen.value) {
    logTimer = setTimeout(() => {
      void pollLog();
    }, 2000);
  }
}

function openLog(id: number | string, name: string) {
  stopLogPolling();
  logId.value = id;
  logTitle.value = name;
  logContent.value = '加载中...';
  logOpen.value = true;
  void pollLog();
}

function viewDeployLog(row: Row) {
  openLog(row.id, row.name || '部署');
}

function runDeploy(row: Row) {
  Modal.confirm({
    content: '将通过 SSH 在目标主机上安装数据库，可能耗时较长，确认执行？',
    okText: '开始部署',
    onOk: async () => {
      try {
        const r: any = await recoveryApi.runDeployment(row.id);
        if (r?.accepted) {
          message.success('部署已开始，请查看日志监控进度');
          await loadDeployments();
          setTimeout(() => openLog(row.id, '部署中'), 1000);
        }
      } catch {
        // 请求层已 toast（运行中 409 等）
      }
    },
    title: '确认执行部署',
  });
}

function delDeploy(row: Row) {
  Modal.confirm({
    content: '将删除该部署记录，已安装的数据库实例不会受影响。确认？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        await recoveryApi.deleteDeployment(row.id);
        message.success('已删除');
        await loadDeployments();
      } catch {
        // 请求层已 toast
      }
    },
    title: '确认删除',
  });
}

watch(logOpen, (open) => {
  if (!open) {
    stopLogPolling();
    logId.value = null;
  }
});

onMounted(async () => {
  await loadHosts();
  await loadDeployments();
});

onBeforeUnmount(() => {
  stopLogPolling();
});
</script>

<template>
  <PageContainer title="数据库部署" subtitle="在新建空机器上部署数据库实例（用于恢复演练）">
    <template #extra>
      <Button type="primary" @click="openCreate">新建部署</Button>
      <Button @click="loadDeployments">刷新</Button>
    </template>

    <Alert
      class="mb-3"
      show-icon
      type="info"
    >
      <template #message>
        <b>使用说明</b>：本功能用于在<b>全新安装的 Linux 主机</b>上部署空数据库实例供恢复演练使用。目标主机需提前安装好 OpenSSH 服务，并配置 root 账号免密或密码认证。所有默认参数已预填，请根据实际需要调整后开始部署。
      </template>
    </Alert>

    <Alert v-if="errorText" class="mb-3" :message="errorText" show-icon type="error" />

    <Spin :spinning="loading">
      <Table
        :columns="columns"
        :data-source="pagedDeployments"
        :locale="{ emptyText: '暂无部署，点击右上角「新建部署」' }"
        :pagination="false"
        :row-key="(row: any) => row.id"
        :scroll="pagedDeployments.length > 0 ? { x: 1300 } : undefined"
        size="small"
      >
        <template #bodyCell="{ column, record, index }">
          <template v-if="column.key === 'no'">
            {{ (page - 1) * PAGE_SIZE + index + 1 }}
          </template>
          <template v-else-if="column.key === 'name'">
            {{ record.name }}
          </template>
          <template v-else-if="column.key === 'db_type'">
            {{ typeLabel(record.db_type) }}
          </template>
          <template v-else-if="column.key === 'host'">
            {{ record.host_display || (record.host_id ? `主机 ${record.host_id}` : record.direct_host) || '-' }}
          </template>
          <template v-else-if="column.key === 'base_dir'">
            <span :title="record.base_dir || ''">{{ record.base_dir || '-' }}</span>
          </template>
          <template v-else-if="column.key === 'port'">
            {{ record.port || '-' }}
          </template>
          <template v-else-if="column.key === 'progress'">
            <template v-if="record.progress_pct">
              <Progress :percent="Number(record.progress_pct) || 0" size="small" />
            </template>
            <span v-else>-</span>
          </template>
          <template v-else-if="column.key === 'status'">
            <StatusTag :status="record.status" />
          </template>
          <template v-else-if="column.key === 'started_at'">
            {{ record.started_at ? formatDateTime(record.started_at) : '-' }}
          </template>
          <template v-else-if="column.key === 'actions'">
            <Button
              v-if="record.status !== 'running'"
              size="small"
              @click="runDeploy(record)"
            >
              部署
            </Button>
            <Button class="ml-1" size="small" @click="viewDeployLog(record)">日志</Button>
            <Button class="ml-1" danger size="small" @click="delDeploy(record)">删除</Button>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] ?? '-' }}
          </template>
        </template>
      </Table>
    </Spin>

    <div class="mt-3 flex items-center justify-between gap-2">
      <span class="text-sm text-muted-foreground">共 {{ deployments.length }} 条</span>
      <Pagination
        v-model:current="page"
        :page-size="PAGE_SIZE"
        :show-size-changer="false"
        :total="deployments.length"
      />
    </div>

    <!-- 新建部署 -->
    <Modal
      v-model:open="modalOpen"
      :footer="null"
      title="新建部署"
      :width="980"
      @cancel="modalOpen = false"
    >
      <div class="max-h-[70vh] space-y-3 overflow-auto pr-1">
        <h4 class="border-b pb-1 text-sm font-semibold">基本信息</h4>
        <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
          <div class="md:col-span-2">
            <label class="mb-1 block text-sm">部署名称 *</label>
            <Input v-model:value="form.name" placeholder="例如: MySQL 9.3 恢复演练库" />
          </div>
          <div>
            <label class="mb-1 block text-sm">数据库类型 *</label>
            <Select v-model:value="form.db_type" class="w-full" :options="typeOptions" />
          </div>
          <div class="flex items-end">
            <Button class="w-full" @click="applyDefaults">重置为默认参数</Button>
          </div>
        </div>

        <h4 class="border-b pb-1 text-sm font-semibold">
          节点配置（<span class="text-danger">目标应为新装 Linux 主机</span>）
        </h4>
        <RadioGroup v-model:value="form.hostMode">
          <Radio value="managed">纳管主机</Radio>
          <Radio value="direct">直接输入 IP / 账号 / 密码</Radio>
        </RadioGroup>
        <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
          <div v-if="form.hostMode === 'managed'">
            <label class="mb-1 block text-sm">目标主机（SSH 纳管）*</label>
            <Select
              v-model:value="form.host_id"
              class="w-full"
              :options="hostOptions"
              placeholder="— 请选择已纳管的 SSH 主机 —"
            />
          </div>
          <div v-else class="grid grid-cols-2 gap-3 md:col-span-2 md:grid-cols-4">
            <div>
              <label class="mb-1 block text-sm">主机 IP *</label>
              <Input v-model:value="form.direct_host" placeholder="例如: 192.168.1.100" />
            </div>
            <div>
              <label class="mb-1 block text-sm">SSH 端口</label>
              <InputNumber v-model:value="form.direct_port" class="w-full" :min="1" />
            </div>
            <div>
              <label class="mb-1 block text-sm">SSH 用户 *</label>
              <Input v-model:value="form.direct_user" />
            </div>
            <div>
              <label class="mb-1 block text-sm">SSH 密码 *</label>
              <Input
                v-model:value="form.direct_password"
                autocomplete="off"
                placeholder="root 密码"
                type="password"
              />
            </div>
          </div>
          <div>
            <label class="mb-1 block text-sm">主机名（hostname）</label>
            <Input v-model:value="form.hostname" placeholder="db-node01" />
          </div>
          <div>
            <label class="mb-1 block text-sm">系统 root 密码</label>
            <Input
              v-model:value="form.root_password"
              autocomplete="off"
              placeholder="用于 sudo 操作（直接输入模式下自动用 SSH 密码）"
              type="password"
            />
          </div>
        </div>

        <h4 class="border-b pb-1 text-sm font-semibold">安装包</h4>
        <RadioGroup v-model:value="form.pkg_source">
          <Radio value="upload">本地上传（推荐）</Radio>
          <Radio value="remote">目标主机已有</Radio>
        </RadioGroup>
        <div v-if="form.pkg_source === 'upload'" class="grid grid-cols-1 gap-3 md:grid-cols-4">
          <div class="md:col-span-3">
            <label class="mb-1 block text-sm">
              选择安装包文件（.tar.gz/.zip/.iso 等）
            </label>
            <input
              ref="packageInput"
              accept=".tar.gz,.tgz,.tar.xz,.zip,.iso,.bin,.run,.tar,.tar.bz2"
              class="block w-full text-sm"
              type="file"
              @change="onPackageChange"
            />
            <div class="mt-1 min-h-5 text-xs text-muted-foreground">{{ packageInfoText }}</div>
            <div v-if="uploading || uploadPct > 0" class="mt-1">
              <Progress :percent="uploadPct" size="small" />
              <div class="text-xs text-muted-foreground">{{ uploadText }}</div>
            </div>
            <div class="mt-1 text-xs text-muted-foreground">
              文件将上传到本平台暂存，部署时由平台 SFTP 推送至目标主机。上传大文件请耐心等待。
            </div>
          </div>
          <div>
            <label class="mb-1 block text-sm">数据库版本</label>
            <Input v-model:value="form.version" placeholder="例如: 9.3.0" />
          </div>
        </div>
        <div v-else class="grid grid-cols-1 gap-3 md:grid-cols-4">
          <div class="md:col-span-3">
            <label class="mb-1 block text-sm">安装包路径（目标主机上的完整路径）</label>
            <Input
              v-model:value="form.package_path_remote"
              placeholder="/tmp/mysql-9.3.0-linux-glibc2.17-x86_64.tar.xz"
            />
            <div class="mt-1 text-xs text-muted-foreground">
              请提前将安装包上传到目标主机的 /tmp 目录
            </div>
          </div>
          <div>
            <label class="mb-1 block text-sm">数据库版本</label>
            <Input v-model:value="form.version" placeholder="例如: 9.3.0" />
          </div>
        </div>

        <h4 class="border-b pb-1 text-sm font-semibold">
          数据库核心参数（默认值已预填，可调整）
        </h4>
        <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
          <div>
            <label class="mb-1 block text-sm">安装目录（BASE_DIR）</label>
            <Input v-model:value="form.base_dir" placeholder="/usr/local/mysql" />
          </div>
          <div>
            <label class="mb-1 block text-sm">数据目录（DATA_DIR）</label>
            <Input v-model:value="form.data_dir" placeholder="/data/mysql" />
          </div>
          <div>
            <label class="mb-1 block text-sm">服务端口</label>
            <InputNumber v-model:value="form.port" class="w-full" :min="1" :max="65535" />
          </div>
          <div>
            <label class="mb-1 block text-sm">管理员密码</label>
            <Input v-model:value="form.password" placeholder="默认见脚本" />
          </div>
        </div>

        <!-- MySQL / MariaDB -->
        <div v-if="extraBlock === 'mysql'" class="space-y-2">
          <h4 class="text-sm font-semibold">MySQL 参数</h4>
          <div class="grid grid-cols-2 gap-3 md:grid-cols-5">
            <div>
              <label class="mb-1 block text-xs">字符集</label>
              <Select
                v-model:value="form.mysql_charset"
                class="w-full"
                :options="[
                  { label: 'utf8mb4', value: 'utf8mb4' },
                  { label: 'utf8', value: 'utf8' },
                  { label: 'gbk', value: 'gbk' },
                  { label: 'latin1', value: 'latin1' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">最大连接数</label>
              <Input v-model:value="form.mysql_max_conn" />
            </div>
            <div>
              <label class="mb-1 block text-xs">InnoDB buffer (MB)</label>
              <Input v-model:value="form.mysql_buffer" />
            </div>
            <div>
              <label class="mb-1 block text-xs">server-id</label>
              <Input v-model:value="form.mysql_server_id" />
            </div>
            <div>
              <label class="mb-1 block text-xs">是否开启 binlog</label>
              <Select
                v-model:value="form.mysql_binlog"
                class="w-full"
                :options="[
                  { label: '是', value: '1' },
                  { label: '否', value: '0' },
                ]"
              />
            </div>
          </div>
        </div>

        <!-- PostgreSQL -->
        <div v-if="extraBlock === 'pg'" class="space-y-2">
          <h4 class="text-sm font-semibold">PostgreSQL 参数</h4>
          <div class="grid grid-cols-2 gap-3 md:grid-cols-5">
            <div>
              <label class="mb-1 block text-xs">编码</label>
              <Select
                v-model:value="form.pg_encoding"
                class="w-full"
                :options="[
                  { label: 'UTF8', value: 'UTF8' },
                  { label: 'LATIN1', value: 'LATIN1' },
                  { label: 'GBK', value: 'GBK' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">最大连接数</label>
              <Input v-model:value="form.pg_max_conn" />
            </div>
            <div>
              <label class="mb-1 block text-xs">shared_buffers</label>
              <Select
                v-model:value="form.pg_shared_buf"
                class="w-full"
                :options="[
                  { label: '128MB', value: '128MB' },
                  { label: '256MB', value: '256MB' },
                  { label: '512MB', value: '512MB' },
                  { label: '1GB', value: '1GB' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">WAL 级别</label>
              <Select
                v-model:value="form.pg_wal"
                class="w-full"
                :options="[
                  { label: 'replica', value: 'replica' },
                  { label: 'minimal', value: 'minimal' },
                  { label: 'logical', value: 'logical' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">初始化本地化</label>
              <Input v-model:value="form.pg_locale" />
            </div>
          </div>
        </div>

        <!-- Oracle -->
        <div v-if="extraBlock === 'oracle'" class="space-y-2">
          <h4 class="text-sm font-semibold">Oracle 参数</h4>
          <div class="grid grid-cols-2 gap-3 md:grid-cols-4">
            <div>
              <label class="mb-1 block text-xs">SID / 服务名</label>
              <Input v-model:value="form.ora_sid" />
            </div>
            <div>
              <label class="mb-1 block text-xs">字符集</label>
              <Select
                v-model:value="form.ora_charset"
                class="w-full"
                :options="[
                  { label: 'AL32UTF8', value: 'AL32UTF8' },
                  { label: 'ZHS16GBK', value: 'ZHS16GBK' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">国家字符集</label>
              <Select
                v-model:value="form.ora_ncharset"
                class="w-full"
                :options="[
                  { label: 'AL16UTF16', value: 'AL16UTF16' },
                  { label: 'UTF8', value: 'UTF8' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">内存百分比</label>
              <InputNumber v-model:value="form.ora_mem" class="w-full" :max="90" :min="10" />
            </div>
            <div>
              <label class="mb-1 block text-xs">是否 CDB</label>
              <Select
                v-model:value="form.ora_cdb"
                class="w-full"
                :options="[
                  { label: '是', value: '1' },
                  { label: '否', value: '0' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">PDB 名称（CDB=是时需填）</label>
              <Input v-model:value="form.ora_pdb" />
            </div>
            <div>
              <label class="mb-1 block text-xs">OS 用户密码</label>
              <Input v-model:value="form.ora_os_pwd" type="password" />
            </div>
          </div>
        </div>

        <!-- Kingbase -->
        <div v-if="extraBlock === 'kingbase'" class="space-y-2">
          <h4 class="text-sm font-semibold">Kingbase 参数</h4>
          <div class="grid grid-cols-2 gap-3 md:grid-cols-4">
            <div>
              <label class="mb-1 block text-xs">兼容模式</label>
              <Select
                v-model:value="form.kb_mode"
                class="w-full"
                :options="[
                  { label: 'pg', value: 'pg' },
                  { label: 'oracle', value: 'oracle' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">编码</label>
              <Select
                v-model:value="form.kb_encoding"
                class="w-full"
                :options="[
                  { label: 'UTF8', value: 'UTF8' },
                  { label: 'GBK', value: 'GBK' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">最大连接数</label>
              <Input v-model:value="form.kb_max_conn" />
            </div>
            <div>
              <label class="mb-1 block text-xs">shared_buffers</label>
              <Select
                v-model:value="form.kb_shared_buf"
                class="w-full"
                :options="[
                  { label: '256MB', value: '256MB' },
                  { label: '1GB', value: '1GB' },
                  { label: '2GB', value: '2GB' },
                ]"
              />
            </div>
          </div>
        </div>

        <!-- Dameng -->
        <div v-if="extraBlock === 'dameng'" class="space-y-2">
          <h4 class="text-sm font-semibold">达梦参数</h4>
          <div class="grid grid-cols-2 gap-3 md:grid-cols-5">
            <div>
              <label class="mb-1 block text-xs">实例名</label>
              <Input v-model:value="form.dm_instance" />
            </div>
            <div>
              <label class="mb-1 block text-xs">字符集</label>
              <Select
                v-model:value="form.dm_charset"
                class="w-full"
                :options="[
                  { label: 'GB18030', value: '0' },
                  { label: 'UTF-8', value: '1' },
                  { label: 'EUC-KR', value: '2' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">页大小(KB)</label>
              <Select
                v-model:value="form.dm_page"
                class="w-full"
                :options="[
                  { label: '8', value: '8' },
                  { label: '16', value: '16' },
                  { label: '32', value: '32' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">大小写敏感</label>
              <Select
                v-model:value="form.dm_case"
                class="w-full"
                :options="[
                  { label: '是', value: '1' },
                  { label: '否', value: '0' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">SYSDBA 密码</label>
              <Input v-model:value="form.dm_sysdba" />
            </div>
          </div>
        </div>

        <!-- Redis -->
        <div v-if="extraBlock === 'redis'" class="space-y-2">
          <h4 class="text-sm font-semibold">Redis 参数</h4>
          <div class="grid grid-cols-2 gap-3 md:grid-cols-4">
            <div>
              <label class="mb-1 block text-xs">最大内存</label>
              <Input v-model:value="form.redis_maxmem" />
            </div>
            <div>
              <label class="mb-1 block text-xs">淘汰策略</label>
              <Select
                v-model:value="form.redis_evict"
                class="w-full"
                :options="[
                  { label: 'allkeys-lru', value: 'allkeys-lru' },
                  { label: 'volatile-lru', value: 'volatile-lru' },
                  { label: 'noeviction', value: 'noeviction' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">AOF 持久化</label>
              <Select
                v-model:value="form.redis_aof"
                class="w-full"
                :options="[
                  { label: '开启', value: 'yes' },
                  { label: '关闭', value: 'no' },
                ]"
              />
            </div>
            <div>
              <label class="mb-1 block text-xs">集群模式端口（多实例）</label>
              <Input v-model:value="form.redis_cluster" placeholder="留空=单机模式" />
            </div>
            <div class="md:col-span-4">
              <label class="mb-1 block text-xs">
                依赖包（如 gcc 离线 RPM 包，源码编译必需）
              </label>
              <div class="flex flex-wrap items-center gap-2">
                <input
                  ref="dependencyInput"
                  accept=".tar.gz,.tgz,.zip,.tar"
                  class="text-sm"
                  type="file"
                  @change="onDependencyChange"
                />
                <Button :loading="uploading" @click="uploadDependency">上传</Button>
              </div>
              <div class="mt-1 text-xs text-muted-foreground">{{ depInfoText }}</div>
            </div>
          </div>
        </div>

        <!-- MongoDB -->
        <div v-if="extraBlock === 'mongodb'" class="space-y-2">
          <h4 class="text-sm font-semibold">MongoDB 参数</h4>
          <div class="grid grid-cols-2 gap-3 md:grid-cols-3">
            <div>
              <label class="mb-1 block text-xs">副本集名称</label>
              <Input v-model:value="form.mongo_repl" placeholder="留空=单机模式" />
            </div>
            <div>
              <label class="mb-1 block text-xs">WiredTiger 缓存(GB)</label>
              <Input v-model:value="form.mongo_cache" />
            </div>
            <div>
              <label class="mb-1 block text-xs">开启认证</label>
              <Select
                v-model:value="form.mongo_auth"
                class="w-full"
                :options="[
                  { label: '是', value: '1' },
                  { label: '否', value: '0' },
                ]"
              />
            </div>
          </div>
        </div>

        <Alert v-if="formError" :message="formError" show-icon type="error" />
      </div>

      <template #footer>
        <Button @click="modalOpen = false">取消</Button>
        <Button :loading="saving" type="primary" @click="saveAndDeploy">保存并部署</Button>
      </template>
    </Modal>

    <!-- 部署日志 -->
    <Modal
      v-model:open="logOpen"
      :footer="null"
      :title="`部署日志 - ${logTitle}`"
      :width="960"
    >
      <Spin :spinning="logLoading">
        <pre
          class="max-h-[60vh] overflow-auto rounded p-4 text-xs leading-6 whitespace-pre-wrap"
          style="background: #1e293b; color: #e2e8f0"
        >{{ logContent }}</pre>
      </Spin>
    </Modal>
  </PageContainer>
</template>
