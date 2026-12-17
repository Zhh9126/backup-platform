<script lang="ts" setup>
/**
 * 恢复工作台（共享核心）：
 * db / file / obj / vm / os / ai / netdev 七类入口共用本组件，行为与旧 restore-center.js 对齐。
 *
 * 低风险修正（见 t10 报告）：
 * - file 类恢复提交 only_paths（后端 /api/restores 支持；旧页输入框被忽略）
 * - 恢复预检仅对 db/file/obj 开放（os/ai/netdev 的 source_id 不属于 backup_records；
 *   vm 本来就没有预检）
 * - os 选择「其他主机」时显示主机字段并转 ssh_cred（旧页主机字段从不显示）
 * - ai/netdev 仅展示目标目录（后端接口不接受主机/路径筛选参数）
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue';

import { useRoute, useRouter } from 'vue-router';

import {
  Alert,
  Button,
  Card,
  Checkbox,
  Input,
  InputNumber,
  Modal,
  Pagination,
  Radio,
  RadioGroup,
  Select,
  Spin,
  Table,
  Tag,
  Tooltip,
  message,
} from 'ant-design-vue';

import { PageContainer, StatusTag } from '#/components/aidbm';
import {
  asList,
  dbDisplayName,
  formatBytes,
  formatDateTime,
  getErrorMessage,
} from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import PrecheckModal from '../_shared/PrecheckModal.vue';
import {
  CATEGORY_BACKUP_ROUTE,
  CATEGORY_LABELS,
  restoreModeLabel,
} from '../_shared/labels';
import { useAidbmMeta } from '../_shared/useAidbmMeta';
import { runWithVerifyCode } from '../_shared/verify';

type Row = Record<string, any>;

interface Plan {
  body: Row;
  destination: string;
  detail: string;
  endpoint: 'ai' | 'netdev' | 'os' | 'restores' | 'vm';
  sourceId: number | string;
  vmClone?: boolean;
}

const props = defineProps<{ category: string }>();

const route = useRoute();
const router = useRouter();
const meta = useAidbmMeta();

const PAGE_SIZE = 8;
const PG_FAMILY = ['postgresql', 'kingbase', 'opengauss', 'panwei', 'highgo', 'uxdb'];

const activeCategory = ref(props.category);
const items = ref<Row[]>([]);
const counts = ref<Record<string, number>>({});
const total = ref(0);
const page = ref(1);
const pages = ref(1);
const keyword = ref('');
const loading = ref(false);
const loadError = ref('');
const selected = ref<null | Row>(null);
const tasks = ref<Row[]>([]);
const hosts = ref<Row[]>([]);
const optionsWarning = ref('');
const busy = ref(false);
const confirmOpen = ref(false);
const pendingPlan = ref<null | Plan>(null);
const vmCaps = ref<null | Row>(null);
const vmPending = ref(false);
const vmCapabilityText = ref('正在读取平台能力…');
const result = reactive<{ text: string; type: 'error' | 'info' | 'success' | 'warning' }>({
  text: '',
  type: 'info',
});
const hasResult = ref(false);
const history = ref<Row[]>([]);
const historyLoading = ref(false);
const precheck = reactive<{
  error: string;
  loading: boolean;
  open: boolean;
  result: null | Row;
}>({ error: '', loading: false, open: false, result: null });

const vmJobId = ref<null | number | string>(null);
let pollTimer: null | ReturnType<typeof setTimeout> = null;
let searchTimer: null | ReturnType<typeof setTimeout> = null;
let seq = 0;

function blankForm(): Row {
  return {
    applyDeleted: false,
    bucket: '',
    createBucket: false,
    dbMode: 'same',
    directory: '',
    fileMode: 'local',
    hostAddress: '',
    hostId: '',
    hostPassword: '',
    hostPort: 22,
    hostUser: '',
    logsOnly: false,
    objectConnection: '',
    onlyKeys: '',
    onlyPaths: '',
    overwrite: 'never',
    prefix: '',
    targetDb: '',
    targetTime: '',
    vmIsolate: true,
    vmMode: 'clone',
    vmName: '',
    vmNetwork: '',
    vmNode: '',
    vmStart: false,
    walTargetDir: '',
  };
}

const form = reactive<Row>(blankForm());

const category = computed(() => activeCategory.value);
const categoryLabel = computed(() => CATEGORY_LABELS[category.value] || category.value);
const currentCount = computed(() =>
  counts.value?.[category.value] === undefined || counts.value?.[category.value] === null
    ? ''
    : ` · ${counts.value[category.value]}`,
);

const isDb = computed(() => category.value === 'db');
const isFile = computed(() => category.value === 'file');
const isOs = computed(() => category.value === 'os');
const isAi = computed(() => category.value === 'ai');
const isNetdev = computed(() => category.value === 'netdev');
const isObj = computed(() => category.value === 'obj');
const isVm = computed(() => category.value === 'vm');
const isSynology = computed(() => selected.value?.db_type === 'synology');

const fileModeOptions = computed(() =>
  isSynology.value
    ? [
        { label: '平台本机', value: 'local' },
        { label: '原 NAS 共享', value: 'nas' },
      ]
    : [
        { label: '平台本机', value: 'local' },
        { label: '其他主机', value: 'remote' },
      ],
);

const showDbFields = computed(() => isDb.value);
const showFileFields = computed(
  () => isFile.value || isOs.value || isAi.value || isNetdev.value,
);
const showFileMode = computed(() => isFile.value || isOs.value);
const showHostFields = computed(
  () =>
    (isDb.value && form.dbMode === 'remote') ||
    ((isFile.value || isOs.value) && form.fileMode === 'remote'),
);
const showPitrFields = computed(
  () =>
    isDb.value &&
    selected.value?.db_type === 'dameng' &&
    selected.value?.mode === 'physical',
);
const showWalFields = computed(
  () =>
    isDb.value &&
    selected.value?.mode === 'physical' &&
    PG_FAMILY.includes(String(selected.value?.db_type || '')),
);
const showObjectFields = computed(() => isObj.value);
const showVmFields = computed(() => isVm.value);
const showVmCloneFields = computed(() => isVm.value && form.vmMode === 'clone');
const canPrecheck = computed(
  () => Boolean(selected.value) && ['db', 'file', 'obj'].includes(category.value),
);
const precheckTip = computed(() =>
  canPrecheck.value ? '' : '恢复预检仅支持数据库 / 文件 / 对象存储恢复（vm/os/ai/netdev 无可用预检接口）',
);

const hostOptions = computed(() =>
  hosts.value.map((host: Row) => ({
    label: host.name || host.host_key || host.hostname,
    value: String(host.id),
  })),
);
const objectConnectionOptions = computed(() =>
  tasks.value
    .filter((task: Row) => task.db_type === 'object_storage')
    .map((task: Row) => ({
      label: `${task.name || task.task_name || '任务'} · ${task.host || '-'}`,
      value: String(task.id),
    })),
);

const selectedSummary = computed(() => {
  const rec = selected.value;
  if (!rec) return '';
  return `${rec.name || rec.task_name || '恢复点'} · ${rec.source_id}`;
});

const submitDisabled = computed(
  () => !selected.value || busy.value || vmPending.value,
);

const historyColumns = [
  { dataIndex: 'name', ellipsis: true, key: 'name', title: '恢复对象' },
  { dataIndex: 'type', key: 'type', title: '类型', width: 110 },
  { dataIndex: 'target', key: 'target', title: '目标位置' },
  { dataIndex: 'started', key: 'started', title: '开始时间', width: 170 },
  { dataIndex: 'status', key: 'status', title: '状态', width: 100 },
  { key: 'message', title: '执行结果' },
];

function showResult(type: 'error' | 'info' | 'success' | 'warning', text: string) {
  result.type = type;
  result.text = text;
  hasResult.value = true;
}

function resetForm() {
  Object.assign(form, blankForm());
}

function stopVmPolling() {
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

async function loadOptions() {
  const settled = await Promise.allSettled([
    recoveryApi.getTasks(),
    recoveryApi.getHosts(),
  ]);
  tasks.value = settled[0].status === 'fulfilled' ? asList<Row>(settled[0].value) : [];
  hosts.value = settled[1].status === 'fulfilled' ? asList<Row>(settled[1].value) : [];
  optionsWarning.value = settled.some((item) => item.status === 'rejected')
    ? '部分目标配置未能加载，可刷新后重试。'
    : '';
}

function recordTags(record: Row) {
  if (record.category === 'vm') return record.provider || 'VM';
  if (record.category === 'obj') return String(record.provider || 'S3').toUpperCase();
  return dbDisplayName(record.db_type, meta.value?.display_names);
}

function selectRecord(record: Row) {
  selected.value = record;
  vmCaps.value = null;
  vmPending.value = false;
  stopVmPolling();
  vmJobId.value = null;
  resetForm();
  if (record.category === 'obj') form.bucket = record.source_db || '';
  if (record.category === 'vm') void loadVmCapabilities(record);
}

function clearSelection() {
  selected.value = null;
  vmCaps.value = null;
  vmPending.value = false;
  stopVmPolling();
  vmJobId.value = null;
}

async function loadVmCapabilities(record: Row) {
  vmPending.value = true;
  vmCapabilityText.value = '正在读取平台能力…';
  try {
    const vm = await recoveryApi.getVmProtected(record.vm_id);
    if (selected.value?.key !== record.key) return;
    const caps =
      vm?.caps && typeof vm.caps.clone_to_new_vm === 'boolean' ? vm.caps : null;
    if (!caps) {
      throw new Error(vm?.caps?.notes || '请先确认虚拟化平台能力可用');
    }
    vmCaps.value = caps;
    if (!caps.clone_to_new_vm) form.vmMode = 'restore';
    vmCapabilityText.value = caps.notes || '恢复方式按虚拟化平台能力提供。';
  } catch (error: any) {
    if (selected.value?.key !== record.key) return;
    vmCapabilityText.value = `平台能力读取失败：${getErrorMessage(error, '未知错误')}`;
    vmCaps.value = null;
  } finally {
    if (selected.value?.key === record.key) vmPending.value = false;
  }
}

async function loadCatalog(deep?: { recordId?: string; rpId?: string }) {
  const mySeq = ++seq;
  loading.value = true;
  loadError.value = '';
  const params: Row = {
    category: props.category,
    page: page.value,
    q: keyword.value.trim(),
    size: PAGE_SIZE,
  };
  if (deep?.recordId) params.record_id = deep.recordId;
  if (deep?.rpId) params.rp_id = deep.rpId;
  try {
    const data = await recoveryApi.getRecoveryCatalog(params);
    if (mySeq !== seq) return;
    if (data?.ok === false) throw new Error(data?.error || '读取恢复点失败');
    activeCategory.value = data?.category || props.category;
    items.value = Array.isArray(data?.items) ? data.items : [];
    counts.value = data?.counts || {};
    total.value = Number(data?.total || 0);
    pages.value = Math.max(1, Number(data?.pages || 1));
    page.value = Math.min(Math.max(1, Number(data?.page || 1)), pages.value);
    if (selected.value && !items.value.some((row) => row.key === selected.value?.key)) {
      clearSelection();
    }
    if ((deep?.recordId || deep?.rpId) && items.value.length > 0) {
      selectRecord(items.value[0]!);
    }
  } catch (error: any) {
    if (mySeq !== seq) return;
    loadError.value = `读取恢复点失败：${getErrorMessage(error, '未知错误')}`;
    items.value = [];
    total.value = 0;
    pages.value = 1;
    clearSelection();
  } finally {
    if (mySeq === seq) loading.value = false;
  }
}

async function loadHistory() {
  historyLoading.value = true;
  try {
    const calls: Array<Promise<any>> = [
      recoveryApi.getRestores({ category: category.value }),
    ];
    if (category.value === 'vm') calls.push(recoveryApi.getVmJobs({ limit: 30 }));
    const settled = await Promise.allSettled(calls);
    const [restoreRes, jobsRes] = settled;
    const restores =
      restoreRes?.status === 'fulfilled'
        ? asList<Row>(restoreRes.value).map((row: Row) => ({
            message: row.message,
            name: row.task_name || row.db_name || `记录 ${row.record_id}`,
            started: row.started_at,
            status: row.status,
            target: row.target_host || row.target_db || '—',
            type: row.db_type || '—',
          }))
        : [];
    const jobs =
      category.value === 'vm' && jobsRes?.status === 'fulfilled'
        ? asList<Row>(jobsRes.value).map((row: Row) => ({
            message: row.message,
            name: row.vm_name || row.target_name || `VM ${row.vm_id}`,
            started: row.started_at || row.created_at,
            status: row.status === 'ready' ? 'success' : row.status,
            target: row.target_name || row.target_node || '原虚拟机',
            type: 'VM',
          }))
        : [];
    history.value = restores
      .concat(jobs)
      .sort((a, b) =>
        String(b.started || '')
          .replace(' ', 'T')
          .localeCompare(String(a.started || '').replace(' ', 'T')),
      )
      .slice(0, 8);
  } catch {
    history.value = [];
  } finally {
    historyLoading.value = false;
  }
}

function splitOnlyPaths(value: string): string[] {
  return String(value || '')
    .split(/[\r\n,;]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function hostBody(body: Row): boolean {
  if (form.hostId) {
    body.target_host_id = Number(form.hostId);
    return true;
  }
  const address = String(form.hostAddress || '').trim();
  const user = String(form.hostUser || '').trim();
  if (!address || !user) {
    message.warning('请填写目标主机地址和 SSH 用户');
    return false;
  }
  const port = Number(form.hostPort);
  if (!Number.isInteger(port) || port < 1 || port > 65_535) {
    message.warning('SSH 端口无效');
    return false;
  }
  body.target_host = `${user}@${address}:${port}`;
  body.target_host_user = user;
  body.target_host_password = String(form.hostPassword || '');
  return true;
}

function buildPlan(): null | Plan {
  const rec = selected.value;
  if (!rec) {
    message.warning('请选择恢复点');
    return null;
  }
  const body: Row = { record_id: rec.source_id };
  const sourceId = rec.source_id;
  let endpoint: Plan['endpoint'] = 'restores';
  let destination = '';
  let detail = '';
  let vmClone = false;

  if (isDb.value) {
    const logsOnly = showWalFields.value && Boolean(form.logsOnly);
    const targetDb = String(form.targetDb || '').trim();
    body.target_db = targetDb;
    body.confirm_same_db =
      !logsOnly && (!targetDb || targetDb === rec.source_db);
    if (logsOnly) {
      body.logs_only = true;
      const walDir = String(form.walTargetDir || '').trim();
      if (walDir) body.wal_target_dir = walDir;
    }
    if (form.dbMode === 'remote' && !hostBody(body)) return null;
    if (showPitrFields.value && String(form.targetTime || '').trim()) {
      body.target_time = String(form.targetTime).trim();
    }
    destination = logsOnly
      ? `仅还原日志文件 / ${body.wal_target_dir || '暂存目录'}`
      : `${body.target_host || (body.target_host_id ? `纳管主机 ${body.target_host_id}` : '源数据库实例')} / ${targetDb || rec.source_db || '源库'}`;
    detail = logsOnly
      ? '只把 WAL/归档取到目标机，不启动实例、不做 recovery。'
      : body.confirm_same_db
        ? '本次将按源库名恢复，可能覆盖目标数据库的现有数据。'
        : '请确认目标实例和数据库名称，以及所需的原生恢复工具。';
  } else if (isOs.value) {
    const dir = String(form.directory || '').trim();
    if (!dir) {
      message.warning('请输入目标恢复目录');
      return null;
    }
    endpoint = 'os';
    body.archive_path = rec.backup_path || '';
    body.target_root = dir;
    body.dry_run = false;
    const only = splitOnlyPaths(String(form.onlyPaths || ''));
    if (only.length > 0) body.only_paths = only;
    if (form.fileMode === 'remote') {
      if (!hostBody(body)) return null;
      if (body.target_host_id) body.host_id = body.target_host_id;
      if (body.target_host) {
        const hp = String(body.target_host).split('@');
        const ipp = (hp[1] || hp[0] || '').split(':');
        body.ssh_cred = {
          hostname: ipp[0],
          password: body.target_host_password || '',
          port: Number(ipp[1]) || 22,
          username: body.target_host_user || hp[0] || 'root',
        };
      } else if (rec.source_db) {
        body.host_key = rec.source_db;
      }
    } else if (rec.source_db && !body.target_host_id) {
      // 回到备份来源主机（旧页 host_key 仅在非 remote 且未构造 ssh_cred 时设置）
      body.host_key = rec.source_db;
    }
    destination = `${body.ssh_cred ? body.ssh_cred.hostname : body.host_key || '原备份主机'} / ${body.target_root}`;
    detail =
      '整机归档将解包到目标目录。Windows 归档可恢复到 Windows 主机（tar.exe），也可跨 OS 迁移到 Linux（盘符 C: → C/、反斜杠转正斜杠、非法字符替换为 _、大小写撞名自动加 ~N 后缀）。';
  } else if (isAi.value) {
    const dir = String(form.directory || '').trim();
    if (!dir) {
      message.warning('请输入目标恢复目录');
      return null;
    }
    endpoint = 'ai';
    body.target_dir = dir;
    destination = `组恢复点 ${sourceId} → ${dir}`;
    detail =
      '按组恢复点恢复权重/数据集/索引等文件类层；数据库类成员请到「数据库恢复」按记录恢复。';
  } else if (isNetdev.value) {
    const dir = String(form.directory || '').trim();
    if (!dir) {
      message.warning('请输入目标恢复目录');
      return null;
    }
    endpoint = 'netdev';
    body.target_dir = dir;
    destination = `${rec.name || '网络设备'} → ${dir}`;
    detail =
      '导出该设备当次配置文本到目录；回灌设备需用厂商工具（不自动下发）。';
  } else if (isFile.value) {
    const dir = String(form.directory || '').trim();
    if (!dir) {
      message.warning('请输入目标恢复目录');
      return null;
    }
    endpoint = 'restores';
    body.target_db = dir;
    if (isSynology.value) {
      body.restore_to_nas = form.fileMode === 'nas';
      if (body.restore_to_nas) {
        body.target_nas_path = body.target_db;
        body.target_db = '';
      }
    }
    const only = splitOnlyPaths(String(form.onlyPaths || ''));
    if (only.length > 0) body.only_paths = only;
    if (form.fileMode === 'remote' && !hostBody(body)) return null;
    destination = `${
      body.target_host ||
      (body.target_host_id ? `纳管主机 ${body.target_host_id}` : '平台本机')
    } / ${body.target_nas_path || body.target_db}`;
    if (body.target_nas_path) destination = `原 NAS 共享 / ${body.target_nas_path}`;
    detail = '同名文件可能被覆盖，建议恢复到独立目录。';
  } else if (isObj.value) {
    const bucket = String(form.bucket || '').trim();
    if (!bucket) {
      message.warning('请输入目标桶名称');
      return null;
    }
    endpoint = 'restores';
    body.target_bucket = bucket;
    body.target_prefix = String(form.prefix || '').trim();
    body.overwrite = form.overwrite || 'never';
    body.apply_deleted = Boolean(form.applyDeleted);
    body.create_bucket = Boolean(form.createBucket);
    if (form.objectConnection) body.target_task_id = Number(form.objectConnection);
    const keys = String(form.onlyKeys || '')
      .split(/\r?\n|,/)
      .map((key) => key.trim())
      .filter(Boolean);
    if (keys.length > 0) body.restore_keys = keys;
    destination = `${body.target_bucket} / ${body.target_prefix || '原始对象路径'}`;
    detail = body.apply_deleted
      ? '本次会回放删除标记，请核对目标桶和对象范围。'
      : '对象将按所选覆盖策略写入目标桶，未勾选时不会回放删除标记。';
  } else if (isVm.value) {
    if (!vmCaps.value) {
      message.warning('请先确认虚拟化平台能力可用');
      return null;
    }
    vmClone = form.vmMode === 'clone';
    if (vmClone && !vmCaps.value.clone_to_new_vm) {
      message.warning('当前平台不支持克隆为新虚拟机');
      return null;
    }
    if (vmClone && !String(form.vmName || '').trim()) {
      message.warning('请输入新虚拟机名称');
      return null;
    }
    endpoint = 'vm';
    delete body.record_id;
    if (vmClone) {
      Object.assign(body, {
        auto_start: Boolean(form.vmStart),
        isolate_network: Boolean(form.vmIsolate),
        live: false,
        network_name: String(form.vmNetwork || '').trim(),
        regenerate_mac: true,
        target_name: String(form.vmName).trim(),
        target_node: String(form.vmNode || '').trim(),
      });
      destination = `${body.target_name}${body.target_node ? ` @ ${body.target_node}` : ''}`;
      detail = form.vmIsolate
        ? '新虚拟机使用隔离网络，启动行为按所选配置执行。请核对网络配置。'
        : '未启用网络隔离，请避免与生产虚拟机发生地址冲突。';
    } else {
      destination = rec.name || '原虚拟机';
      detail = '原位还原将覆盖原虚拟机，请确认相关业务已停止。';
    }
  }

  return { body, destination, detail, endpoint, sourceId, vmClone };
}

function askConfirm() {
  if (busy.value) return;
  const plan = buildPlan();
  if (!plan) return;
  pendingPlan.value = plan;
  confirmOpen.value = true;
}

function handleResponse(response: any) {
  if (response?.job_id) {
    vmJobId.value = response.job_id;
    showResult('info', `虚拟机恢复作业已提交，正在等待后端结果。（作业 ${response.job_id}）`);
    scheduleVmPolling();
    return;
  }
  if (
    response?.status === 'failed' ||
    response?.status === 'simulated' ||
    response?.success === false
  ) {
    showResult('error', response?.message || '恢复未完成，请查看执行结果。');
    return;
  }
  if (response?.status === 'running' || response?.status === 'pending') {
    showResult('info', response?.message || '恢复正在执行');
    return;
  }
  showResult('success', response?.message || '恢复完成');
}

function executePlan() {
  const plan = pendingPlan.value;
  if (!plan || busy.value) return;
  confirmOpen.value = false;
  busy.value = true;
  showResult('info', '正在执行恢复，请勿重复提交。');
  void (async () => {
    try {
      const response = await runWithVerifyCode((code?: string) => {
        const payload = code ? { ...plan.body, verify_code: code } : plan.body;
        switch (plan.endpoint) {
          case 'ai':
            return recoveryApi.aiGroupRestore(
              plan.sourceId,
              payload,
              recoveryApi.LONG_QUIET_CONFIG,
            );
          case 'netdev':
            return recoveryApi.netdevRestore(
              plan.sourceId,
              payload,
              recoveryApi.LONG_QUIET_CONFIG,
            );
          case 'os':
            return recoveryApi.osRestore(payload, recoveryApi.LONG_QUIET_CONFIG);
          case 'vm':
            return plan.vmClone
              ? recoveryApi.vmClone(plan.sourceId, payload, recoveryApi.LONG_QUIET_CONFIG)
              : recoveryApi.vmRestore(plan.sourceId, payload, recoveryApi.LONG_QUIET_CONFIG);
          default:
            return recoveryApi.createRestore(payload, recoveryApi.LONG_QUIET_CONFIG);
        }
      });
      handleResponse(response);
      await loadHistory();
    } catch (error: any) {
      const data = error?.response?.data;
      if (data?.precheck) {
        precheck.error = '';
        precheck.loading = false;
        precheck.result = data.precheck;
        precheck.open = true;
        showResult('error', '恢复预检未通过，已拦截本次恢复');
      } else if (data?.security_blocked) {
        const reasons = Array.isArray(data.reasons) ? data.reasons.join('；') : '';
        showResult(
          'error',
          `恢复安全门拒绝：${data.error || '产物存在风险'}${reasons ? `（${reasons}）` : ''}。如需强制恢复请联系管理员。`,
        );
      } else {
        showResult('error', getErrorMessage(error, '恢复失败'));
      }
    } finally {
      busy.value = false;
      pendingPlan.value = null;
    }
  })();
}

function scheduleVmPolling() {
  stopVmPolling();
  if (vmJobId.value === null) return;
  pollTimer = setTimeout(async () => {
    try {
      const job = await recoveryApi.getVmJob(vmJobId.value as number | string);
      const status = job?.status;
      if (status === 'ready' || status === 'success') {
        showResult('success', job?.message || '虚拟机恢复完成');
        vmJobId.value = null;
      } else if (['failed', 'expired', 'deleted', 'cancelled'].includes(status)) {
        showResult('error', job?.message || '虚拟机恢复未完成');
        vmJobId.value = null;
      } else {
        showResult('info', `${job?.message || '虚拟机恢复正在执行'} · ${job?.progress || 0}%`);
      }
      await loadHistory();
      if (vmJobId.value !== null) scheduleVmPolling();
    } catch {
      showResult('info', '暂时无法获取作业状态，请刷新恢复作业列表。');
      vmJobId.value = null;
    }
  }, 2000);
}

async function openPrecheck() {
  if (!selected.value || !canPrecheck.value) return;
  precheck.open = true;
  precheck.loading = true;
  precheck.result = null;
  precheck.error = '';
  try {
    const res = await recoveryApi.restorePrecheck(
      selected.value.source_id,
      {},
      { skipErrorMessage: true, timeout: 90_000 } as any,
    );
    precheck.result = res;
  } catch (error: any) {
    precheck.error = `恢复预检失败: ${getErrorMessage(error, '未知错误')}`;
  } finally {
    precheck.loading = false;
  }
}

function onKeywordInput() {
  if (searchTimer) clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    page.value = 1;
    void loadCatalog();
  }, 250);
}

function clearKeyword() {
  keyword.value = '';
  page.value = 1;
  void loadCatalog();
}

function changePage(next: number) {
  if (next < 1 || next > pages.value) return;
  page.value = next;
  void loadCatalog();
}

async function refreshAll() {
  await loadOptions();
  await loadCatalog();
  await loadHistory();
}

function openBackupPage() {
  void router.push(CATEGORY_BACKUP_ROUTE[category.value] || '/tasks');
}

function formattedHistoryMessage(message: any): string {
  const text = String(message || '—');
  return text.length > 90 ? `${text.slice(0, 90)}…` : text;
}

onMounted(async () => {
  // 直接读取 route.query（兼容 record_id / rp_id 深链）
  const recordId = route.query.record_id ? String(route.query.record_id) : undefined;
  const rpId = route.query.rp_id ? String(route.query.rp_id) : undefined;
  await loadOptions();
  await loadCatalog({ recordId, rpId });
  await loadHistory();
});

onBeforeUnmount(() => {
  stopVmPolling();
  if (searchTimer) clearTimeout(searchTimer);
});
</script>

<template>
  <PageContainer :card="false" title="恢复工作台">
    <template #subtitle>选择恢复点，确认目标，让数据与业务重新就绪。</template>
    <template #tag>
      <Tag class="m-0">{{ categoryLabel }}{{ currentCount }}</Tag>
    </template>
    <template #extra>
      <Button @click="router.push('/restore-verify')">恢复校验</Button>
      <Button @click="refreshAll">刷新</Button>
    </template>

    <Alert
      v-if="optionsWarning"
      class="mb-3"
      :message="optionsWarning"
      show-icon
      type="warning"
    />

    <div class="grid grid-cols-1 gap-4 lg:grid-cols-2">
      <!-- 01 选择恢复点 -->
      <Card
        class="flex h-full flex-col"
        :body-style="{
          display: 'flex',
          flexDirection: 'column',
          flex: '1',
          padding: '16px',
        }"
        size="small"
      >
        <div class="mb-3 flex items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <span
              class="inline-flex h-6 w-6 items-center justify-center rounded-full bg-primary/10 text-xs font-bold text-primary"
            >01</span>
            <h3 class="m-0 text-base font-semibold">选择恢复点</h3>
          </div>
          <span class="text-sm text-muted-foreground">
            {{ loading ? '正在加载…' : `${total} 个恢复点` }}
          </span>
        </div>

        <div class="mb-3 flex gap-2">
          <Input
            v-model:value="keyword"
            aria-label="搜索恢复点"
            placeholder="搜索任务、主机、数据库或记录编号"
            @input="onKeywordInput"
            @press-enter="loadCatalog()"
          />
          <Button :disabled="!keyword" @click="clearKeyword">清空</Button>
        </div>

        <Alert v-if="loadError" class="mb-3" :message="loadError" show-icon type="error" />

        <Spin :spinning="loading">
          <div v-if="!loading && !loadError && items.length === 0" class="py-10 text-center">
            <div class="text-base font-medium text-foreground">
              {{ keyword ? '没有匹配的恢复点' : '暂无可用恢复点' }}
            </div>
            <div class="mt-1 text-sm text-muted-foreground">
              先完成一次成功备份，再回到这里选择恢复点。
            </div>
            <Button class="mt-3" type="primary" @click="openBackupPage">前往备份管理</Button>
          </div>

          <div v-else class="flex flex-col gap-3">
            <button
              v-for="record in items"
              :key="record.key"
              type="button"
              class="w-full rounded-md border p-3 text-left transition-colors"
              :class="
                selected && selected.key === record.key
                  ? 'border-primary bg-primary/5'
                  : 'border-border hover:border-primary/60'
              "
              :aria-pressed="Boolean(selected && selected.key === record.key)"
              @click="selectRecord(record)"
            >
              <div class="flex items-center justify-between gap-2">
                <div class="flex min-w-0 flex-wrap items-center gap-2">
                  <span class="truncate font-medium text-foreground">
                    {{ record.name || record.task_name || '已删除任务' }}
                  </span>
                  <Tag class="m-0">{{ recordTags(record) }}</Tag>
                </div>
                <span class="shrink-0 text-sm text-muted-foreground">
                  {{ formatBytes(record.size_bytes) }}
                </span>
              </div>
              <div class="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
                <span>{{ formatDateTime(record.created_at) }}</span>
                <span>{{ record.source || record.source_db || '—' }}</span>
              </div>
              <div class="mt-2 flex flex-wrap items-center gap-2">
                <Tag
                  class="m-0"
                  :title="
                    record.mode_inferred ? '历史记录，备份方式按任务配置推断' : ''
                  "
                >
                  {{ restoreModeLabel(record.mode || record.backup_type) }}
                </Tag>
                <Tag
                  class="m-0"
                  :color="Number(record.verified) ? 'success' : 'default'"
                >
                  {{
                    Number(record.verified)
                      ? '产物已校验'
                      : record.checksum_present
                        ? '摘要待校验'
                        : '无摘要基线'
                  }}
                </Tag>
                <span class="ml-auto text-xs text-muted-foreground">#{{ record.source_id }}</span>
              </div>
            </button>
          </div>
        </Spin>

        <div class="mt-3 flex items-center justify-between gap-2">
          <span class="text-xs text-muted-foreground">
            {{ page }} / {{ pages }}
          </span>
          <Pagination
            :current="page"
            :page-size="PAGE_SIZE"
            :show-size-changer="false"
            :total="total"
            size="small"
            @change="changePage"
          />
        </div>

        <div class="mt-3 rounded border border-dashed p-3 text-xs text-muted-foreground">
          产物校验表示文件完整性检查，不等同于数据库或虚拟机已完成恢复验证。
        </div>
      </Card>

      <!-- 02 配置恢复目标 -->
      <Card
        class="flex h-full flex-col"
        :body-style="{
          display: 'flex',
          flexDirection: 'column',
          flex: '1',
          padding: '16px',
        }"
        size="small"
      >
        <div class="mb-3 flex items-center gap-2">
          <span
            class="inline-flex h-6 w-6 items-center justify-center rounded-full bg-primary/10 text-xs font-bold text-primary"
          >02</span>
          <h3 class="m-0 text-base font-semibold">配置恢复目标</h3>
        </div>

        <div
          v-if="!selected"
          class="flex min-h-48 flex-1 flex-col items-center justify-center gap-1 py-10 text-center"
        >
          <div class="text-base font-medium text-foreground">先选择一个恢复点</div>
          <div class="text-sm text-muted-foreground">
            目标参数会根据备份类型自动展示。
          </div>
        </div>

        <form v-else @submit.prevent="askConfirm">
          <div class="mb-3 rounded border bg-muted/40 p-3">
            <div class="font-medium">{{ selectedSummary }}</div>
            <div class="mt-1 text-xs text-muted-foreground">
              {{ formatDateTime(selected.created_at) }} ·
              {{ formatBytes(selected.size_bytes) }}
            </div>
          </div>

          <!-- 数据库恢复 -->
          <template v-if="showDbFields">
            <div class="mb-3">
              <label class="mb-1 block text-sm">恢复位置</label>
              <RadioGroup v-model:value="form.dbMode">
                <Radio value="same">源数据库实例</Radio>
                <Radio value="remote">其他主机</Radio>
              </RadioGroup>
            </div>
            <div class="mb-3">
              <label class="mb-1 block text-sm">目标数据库 / 实例</label>
              <Input v-model:value="form.targetDb" placeholder="留空表示恢复到源库" />
              <div class="mt-1 text-xs text-muted-foreground">
                请核对目标库名，原位恢复可能覆盖现有数据。
              </div>
            </div>
            <div v-if="showPitrFields" class="mb-3">
              <label class="mb-1 block text-sm">目标时间（PITR）</label>
              <Input
                v-model:value="form.targetTime"
                placeholder="YYYY-MM-DD HH:MM:SS"
              />
              <div class="mt-1 text-xs text-muted-foreground">
                留空恢复到最新；时间点须在备份日志覆盖范围内。
              </div>
            </div>
            <div v-if="showWalFields" class="mb-3 space-y-3 rounded border p-3">
              <Checkbox v-model:checked="form.logsOnly">
                仅还原日志文件（只下载 WAL/归档，不应用）
              </Checkbox>
              <Input
                v-model:value="form.walTargetDir"
                class="font-mono"
                placeholder="目标机日志目录（留空放暂存目录）"
              />
              <div class="text-xs text-muted-foreground">
                不启动实例、不做 recovery，交给 DBA 手工接续。
              </div>
            </div>
          </template>

          <!-- 文件 / OS / AI / 网络设备 -->
          <template v-if="showFileFields">
            <div v-if="showFileMode" class="mb-3">
              <label class="mb-1 block text-sm">恢复位置</label>
              <Select
                v-model:value="form.fileMode"
                class="w-full"
                :options="fileModeOptions"
              />
            </div>
            <div class="mb-3">
              <label class="mb-1 block text-sm">目标恢复目录</label>
              <Input
                v-model:value="form.directory"
                class="font-mono"
                placeholder="/data/restore"
              />
              <div class="mt-1 text-xs text-muted-foreground">
                建议使用独立目录，避免与现有文件混用。
              </div>
            </div>
            <div v-if="isFile || isOs" class="mb-3">
              <label class="mb-1 block text-sm">仅恢复指定路径（可选）</label>
              <textarea
                v-model="form.onlyPaths"
                class="ant-input font-mono"
                placeholder="dir/subdir&#10;dir/*/subdir&#10;dir/a/b/file.txt"
                rows="2"
              ></textarea>
              <div class="mt-1 text-xs text-muted-foreground">
                留空表示整份恢复；填写后只恢复命中的条目，并保留原多级目录层级（不会拍平到目标根）。
              </div>
            </div>
          </template>

          <!-- 对象存储恢复 -->
          <template v-if="showObjectFields">
            <div class="mb-3">
              <label class="mb-1 block text-sm">目标存储连接</label>
              <Select
                v-model:value="form.objectConnection"
                allow-clear
                class="w-full"
                :options="objectConnectionOptions"
                placeholder="使用备份任务的连接"
              />
            </div>
            <div class="mb-3">
              <label class="mb-1 block text-sm">目标桶</label>
              <Input
                v-model:value="form.bucket"
                class="font-mono"
                placeholder="输入目标桶名称"
              />
            </div>
            <div class="mb-3">
              <label class="mb-1 block text-sm">目标前缀</label>
              <Input
                v-model:value="form.prefix"
                class="font-mono"
                placeholder="例如 restored/"
              />
              <div class="mt-1 text-xs text-muted-foreground">
                留空保留原始对象路径；可用独立前缀进行恢复演练。
              </div>
            </div>
            <div class="mb-3">
              <label class="mb-1 block text-sm">已有对象处理</label>
              <Select
                v-model:value="form.overwrite"
                class="w-full"
                :options="[
                  { label: '保留目标已存在的对象', value: 'never' },
                  { label: '按对象时间与内容判断', value: 'if_newer' },
                  { label: '覆盖目标已存在的对象', value: 'always' },
                ]"
              />
            </div>
            <details class="mb-3 rounded border p-3">
              <summary class="cursor-pointer text-sm">对象范围与高级选项</summary>
              <div class="mt-3 space-y-3">
                <label class="block text-sm">仅恢复指定对象</label>
                <textarea
                  v-model="form.onlyKeys"
                  class="ant-input font-mono"
                  placeholder="留空恢复全部对象；每行一个对象 key"
                  rows="3"
                ></textarea>
                <Checkbox v-model:checked="form.createBucket">
                  目标桶不存在时尝试创建
                </Checkbox>
                <Checkbox v-model:checked="form.applyDeleted">
                  同时回放备份中的删除标记
                </Checkbox>
              </div>
            </details>
          </template>

          <!-- 虚拟机恢复 -->
          <template v-if="showVmFields">
            <div class="mb-3">
              <label class="mb-1 block text-sm">恢复方式</label>
              <Select
                v-model:value="form.vmMode"
                class="w-full"
                :options="[
                  {
                    disabled: vmCaps ? !vmCaps.clone_to_new_vm : false,
                    label: '恢复为新虚拟机',
                    value: 'clone',
                  },
                  { label: '还原原虚拟机', value: 'restore' },
                ]"
              />
            </div>
            <div v-if="showVmCloneFields" class="space-y-3">
              <div>
                <label class="mb-1 block text-sm">新虚拟机名称</label>
                <Input v-model:value="form.vmName" placeholder="例如 recovery-app-01" />
              </div>
              <div>
                <label class="mb-1 block text-sm">目标节点</label>
                <Input v-model:value="form.vmNode" placeholder="留空使用原节点" />
              </div>
              <div>
                <label class="mb-1 block text-sm">网络名称 / 端口组</label>
                <Input
                  v-model:value="form.vmNetwork"
                  placeholder="按虚拟化平台填写"
                />
              </div>
              <Checkbox v-model:checked="form.vmIsolate">
                隔离网络，避免影响生产虚拟机
              </Checkbox>
              <Checkbox v-model:checked="form.vmStart">恢复完成后启动</Checkbox>
            </div>
            <div class="mt-3 text-xs text-muted-foreground">
              {{ vmCapabilityText }}
            </div>
          </template>

          <!-- 目标主机 -->
          <template v-if="showHostFields">
            <div class="mt-3 rounded border p-3">
              <label class="mb-1 block text-sm">目标主机</label>
              <Select
                v-model:value="form.hostId"
                allow-clear
                class="w-full"
                :options="hostOptions"
                placeholder="直接输入主机信息"
              />
              <div v-if="!form.hostId" class="mt-3 grid grid-cols-2 gap-3">
                <Input
                  v-model:value="form.hostAddress"
                  aria-label="主机地址"
                  placeholder="IP / 主机名"
                />
                <InputNumber
                  v-model:value="form.hostPort"
                  :max="65535"
                  :min="1"
                  aria-label="SSH 端口"
                  class="w-full"
                />
                <Input
                  v-model:value="form.hostUser"
                  aria-label="SSH 用户"
                  placeholder="SSH 用户"
                />
                <Input
                  v-model:value="form.hostPassword"
                  aria-label="SSH 密码"
                  autocomplete="off"
                  placeholder="SSH 密码"
                  type="password"
                />
              </div>
            </div>
          </template>

          <div class="mt-4 flex flex-wrap items-center gap-2">
            <Tooltip :title="precheckTip">
              <Button
                :disabled="!canPrecheck"
                :loading="precheck.loading"
                @click="openPrecheck"
              >
                恢复预检
              </Button>
            </Tooltip>
            <Button
              :disabled="submitDisabled"
              html-type="submit"
              :loading="busy"
              type="primary"
            >
              确认恢复方案
            </Button>
            <span v-if="vmPending" class="text-xs text-muted-foreground">
              正在读取虚拟化平台能力…
            </span>
          </div>
          <p class="mt-2 text-xs text-muted-foreground">
            执行前将展示恢复点、目标和覆盖范围，请核对后确认。
          </p>
        </form>
      </Card>
    </div>

    <Alert
      v-if="hasResult"
      class="mt-3"
      :message="result.text"
      show-icon
      :type="result.type"
    />

    <Card class="mt-3" :body-style="{ padding: '16px' }" size="small">
      <div class="mb-3 flex items-center justify-between gap-2">
        <h3 class="m-0 text-base font-semibold">最近恢复作业</h3>
        <Button @click="loadHistory">刷新</Button>
      </div>
      <Table
        :columns="historyColumns"
        :data-source="history"
        :loading="historyLoading"
        :locale="{ emptyText: '暂无恢复作业。执行后可在这里查看结果。' }"
        :pagination="false"
        :row-key="(row: any) => `${row.type}-${row.name}-${row.started}`"
        :scroll="history.length > 0 ? { x: 760 } : undefined"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'started'">
            {{ formatDateTime(record.started) }}
          </template>
          <template v-else-if="column.key === 'status'">
            <StatusTag :status="record.status" />
          </template>
          <template v-else-if="column.key === 'message'">
            <span :title="record.message || ''">
              {{ formattedHistoryMessage(record.message) }}
            </span>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] ?? '-' }}
          </template>
        </template>
      </Table>
    </Card>

    <!-- 确认恢复方案 -->
    <Modal
      v-model:open="confirmOpen"
      :confirm-loading="busy"
      cancel-text="返回修改"
      ok-text="开始恢复"
      title="核对恢复方案"
      @ok="executePlan"
    >
      <template v-if="pendingPlan">
        <div class="rounded border bg-muted/40 p-3">
          <div class="font-medium">{{ selectedSummary }}</div>
          <div class="mt-1 text-sm">
            恢复时间：{{ formatDateTime(selected?.created_at) }}
          </div>
          <div class="mt-1 text-sm">目标位置：{{ pendingPlan.destination }}</div>
        </div>
        <p class="mt-3 text-sm">{{ pendingPlan.detail }}</p>
        <p v-if="pendingPlan.body.confirm_same_db" class="mt-1 text-xs text-warning">
          未填写目标库或与源库同名：将原位覆盖，现有数据可能被覆盖且不可撤销。
        </p>
      </template>
    </Modal>

    <PrecheckModal
      v-model:open="precheck.open"
      :error="precheck.error"
      :loading="precheck.loading"
      :result="precheck.result"
      title="恢复预检"
    />
  </PageContainer>
</template>
