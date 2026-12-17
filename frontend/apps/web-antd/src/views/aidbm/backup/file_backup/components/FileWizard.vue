<script lang="ts" setup>
/**
 * 文件备份任务向导（旧 file_backup.html + app.js 5023–5624、5978–6001）。
 * 4 步：基本参数 → 备份源与存储 → 备份选项 → 备份计划&确认（整页向导改为大弹窗）。
 */
import { computed, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  CheckboxGroup,
  Input,
  InputNumber,
  Modal,
  Select,
  Textarea,
  message,
} from 'ant-design-vue';

import { backupApi, tasksApi } from '#/api/aidbm/backup';

defineOptions({ name: 'AidbmFileTaskWizard' });

const emit = defineEmits<{ saved: [] }>();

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
const STEPS = ['基本参数', '备份源与存储', '备份选项', '备份计划&确认'];

const open = ref(false);
const step = ref(1);
const saving = ref(false);
const sharing = ref(false);
const hosts = ref<any[]>([]);
const agents = ref<any[]>([]);
const pools = ref<any[]>([]);

const form = reactive({
  id: '' as any,
  biz_system: '',
  name: '',
  backup_type: 'full',
  transport: 'auto',
  source_type: 'local',
  remote_host: '',
  source_paths: '',
  target_type: 'local',
  target_host: '',
  target_path: '',
  exclude_patterns: '',
  mirror_mode: false,
  source_dedup: false,
  stream_to_pool: false,
  pool_target_id: '',
  mirror_full_tree: false,
  win_hash_verify: false,
  win_max_files: 50_000 as any,
  dedup_scope: 'global',
  retention_days: 30 as any,
  bandwidth_limit: 0 as any,
  compress_level: 0 as any,
  enabled: true,
  demo_only: false,
  encrypt_pool: false,
  full_days: [] as number[],
  full_time: '02:00',
  inc_days: [] as number[],
  inc_time: '02:00',
});

function resetForm() {
  Object.assign(form, {
    id: '',
    biz_system: '',
    name: '',
    backup_type: 'full',
    transport: 'auto',
    source_type: 'local',
    remote_host: '',
    source_paths: '',
    target_type: 'local',
    target_host: '',
    target_path: '',
    exclude_patterns: '',
    mirror_mode: false,
    source_dedup: false,
    stream_to_pool: false,
    pool_target_id: '',
    mirror_full_tree: false,
    win_hash_verify: false,
    win_max_files: 50_000,
    dedup_scope: 'global',
    retention_days: 30,
    bandwidth_limit: 0,
    compress_level: 0,
    enabled: true,
    demo_only: false,
    encrypt_pool: false,
    full_days: [],
    full_time: '02:00',
    inc_days: [],
    inc_time: '02:00',
  });
}

function cleanPath(path: string): string {
  let s = String(path || '').trim();
  for (const prefix of ['本地 :', '本地:', '远程 :', '远程:']) {
    if (s.startsWith(prefix)) {
      s = s.slice(prefix.length).trim();
      break;
    }
  }
  return s;
}

function daysFromCron(expr: string): number[] {
  const parts = String(expr || '').trim().split(/\s+/);
  if (parts.length < 5) return [];
  const dow = parts[4] || '*';
  if (dow === '*') return [0, 1, 2, 3, 4, 5, 6];
  const out: number[] = [];
  dow.split(',').forEach((seg) => {
    const m = /^(\d)(?:-(\d))?$/.exec(seg.trim());
    if (!m) return;
    const a = Number(m[1]);
    const b = m[2] ? Number(m[2]) : a;
    for (let i = a; i <= b && i <= 6; i += 1) out.push((i + 6) % 7);
  });
  return Array.from(new Set(out)).sort((x, y) => x - y);
}

function timeFromCron(expr: string): string {
  const p = String(expr || '').split(/\s+/);
  if (p.length >= 2 && /^\d+$/.test(p[0] || '') && /^\d+$/.test(p[1] || '')) {
    return `${String(p[1]).padStart(2, '0')}:${String(p[0]).padStart(2, '0')}`;
  }
  return '02:00';
}

function parseDays(str: any): number[] {
  return String(str || '')
    .split(',')
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n));
}

const hostOptions = computed(() => {
  const groups: Array<{ label: string; options: Array<{ label: string; value: string }> }> = [];
  if (form.transport !== 'lanfree') {
    groups.push({
      label: 'SSH 主机',
      options: hosts.value.map((h: any) => ({
        label: `${h.name} (${h.host_key})`,
        value: String(h.host_key),
      })),
    });
  }
  if (form.transport !== 'lan') {
    groups.push({
      label: 'Agent 主机（免 SSH）',
      options: agents.value
        .filter((a: any) => a && a.id && a.enabled !== 0 && a.enabled !== false)
        .map((a: any) => ({
          label: `Agent：${a.name || a.hostname} (${a.hostname}:${a.port || 8466}${
            String(a.last_status || '').startsWith('online') ? ' · 在线' : ''
          })`,
          value: `agent:${a.id}`,
        })),
    });
  }
  return groups;
});

const poolOptions = computed(() => [
  { label: '自动（第一个已启用的去重池）', value: '' },
  ...pools.value,
]);

const storeText = computed(() =>
  form.target_path ? `沿用既有落点 ${form.target_path}` : '平台默认目录（统一备份存储）',
);

const scheduleText = computed(() => {
  const names = (days: number[]) =>
    days.length ? `每周 ${days.map((d) => DAY_NAMES[d] || '').join('、')}` : '不自动调度（仅手动触发）';
  if (form.backup_type === 'mixed') {
    return `全量：${names(form.full_days)} ${form.full_time} / 增量：${names(form.inc_days)} ${form.inc_time}`;
  }
  if (form.backup_type === 'incremental') {
    return `增量：${names(form.inc_days)} ${form.inc_time}`;
  }
  return `全量：${names(form.full_days)} ${form.full_time}`;
});
const summarySourcePaths = computed(() =>
  String(form.source_paths || '')
    .split('\n')
    .filter(Boolean)
    .join(' / '),
);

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

async function loadSupport() {
  try {
    const h: any = await backupApi.hosts();
    hosts.value = Array.isArray(h) ? h : [];
  } catch {
    hosts.value = [];
  }
  try {
    const a: any = await backupApi.agents();
    agents.value = Array.isArray(a) ? a : [];
  } catch {
    agents.value = [];
  }
  try {
    const t: any = await backupApi.storageTargets();
    const list = Array.isArray(t) ? t : t?.items || t?.data || [];
    pools.value = (Array.isArray(list) ? list : [])
      .filter((x: any) => String(x.type || '') === 'dedup' && String(x.enabled ?? 1) !== '0')
      .map((x: any) => ({ label: String(x.name || x.id), value: String(x.id) }));
  } catch {
    pools.value = [];
  }
}

async function openWizard(task: any | null) {
  resetForm();
  await loadSupport();
  if (task) {
    let extra: Record<string, any> = {};
    try {
      extra = JSON.parse(task.extra_options || '{}') || {};
    } catch {
      extra = {};
    }
    Object.assign(form, {
      id: task.id,
      biz_system: task.biz_label || '',
      name: task.name || '',
      backup_type: task.backup_type || 'full',
      transport: task.backup_transport || extra.transport || 'auto',
      source_type: extra.source_type || 'local',
      remote_host: extra.source_host || '',
      source_paths: (extra.source_paths || []).map((p: string) => cleanPath(p)).join('\n'),
      target_type: extra.target_type || 'local',
      target_host: extra.target_host || '',
      target_path: cleanPath(extra.target_path || ''),
      exclude_patterns: (extra.exclude_patterns || []).join('\n'),
      mirror_mode: Boolean(extra.file_mirror),
      source_dedup: Boolean(extra.source_dedup),
      stream_to_pool: Boolean(extra.stream_to_pool),
      pool_target_id: extra.pool_target_id || '',
      dedup_scope: extra.dedup_scope || 'global',
      mirror_full_tree: Boolean(extra.mirror_full_tree),
      win_hash_verify: Boolean(extra.win_hash_verify),
      win_max_files: extra.win_max_files || 50_000,
      retention_days: task.retention_days ?? 30,
      bandwidth_limit: task.bandwidth_limit ?? 0,
      compress_level: task.compress_level ?? 0,
      enabled: Boolean(task.enabled),
      demo_only: Boolean(task.demo_only),
      encrypt_pool: Boolean(extra.encrypt_pool),
      full_days: [],
      full_time: '02:00',
      inc_days: [],
      inc_time: '02:00',
    });
    if (form.backup_type === 'full') {
      form.full_days = daysFromCron(task.cron_expr || '');
      form.full_time = timeFromCron(task.cron_expr || '');
    } else if (form.backup_type === 'incremental') {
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
  }
  step.value = 1;
  open.value = true;
}

function validateStep(): boolean {
  if (step.value === 1) {
    if (!form.biz_system.trim()) {
      message.warning('请先填写业务系统，再进入下一步');
      return false;
    }
    if (!form.name.trim()) {
      message.warning('请先填写任务名称，再进入下一步');
      return false;
    }
  }
  if (step.value === 2 && !form.source_paths.trim()) {
    message.warning('请先填写源路径，再进入下一步');
    return false;
  }
  return true;
}

function next() {
  if (!validateStep()) return;
  if (step.value < 4) step.value += 1;
}
function goStep(target: number) {
  if (target < step.value) step.value = target;
}
function prev() {
  if (step.value > 1) step.value -= 1;
}

async function discoverShares() {
  const raw = String(form.remote_host || '').trim();
  if (!form.remote_host) {
    message.warning('请先把「源类型」切换为远程主机 并选择 NAS 主机');
    return;
  }
  if (raw.startsWith('agent:')) {
    message.warning('Agent 通道暂不支持自动枚举 NAS 共享目录：请手工填写源路径，或把该主机按 SSH 纳管后再用此按钮');
    return;
  }
  let hostId = /^\d+$/.test(raw) ? raw : '';
  if (!hostId) {
    const h = hosts.value.find((x: any) => String(x.host_key) === raw);
    hostId = h ? String(h.id) : '';
  }
  if (!hostId) {
    message.warning('该主机未在「主机纳管」登记，无法枚举共享目录');
    return;
  }
  sharing.value = true;
  try {
    const r: any = await backupApi.listShares(hostId);
    const shares = r?.shares || [];
    if (!shares.length) {
      message.warning('未发现共享目录（该主机 /volume* 下没有业务目录）');
      return;
    }
    form.source_paths = shares.join('\n');
    message.success(`发现 ${shares.length} 个共享目录，已填入源路径（可删减）`);
  } catch {
    /* 请求层已提示 */
  } finally {
    sharing.value = false;
  }
}

async function save() {
  const list = (text: string) =>
    String(text || '')
      .split('\n')
      .map((s) => cleanPath(s))
      .filter(Boolean);
  const sourcePaths = list(form.source_paths);
  const sourceType = form.source_type;
  const targetType = form.target_type;
  if (!form.biz_system.trim()) {
    message.warning('请填写业务系统');
    return;
  }
  if (!form.name.trim()) {
    message.warning('请填写任务名称');
    return;
  }
  if (sourcePaths.length === 0) {
    message.warning('请至少填写一个源路径');
    return;
  }
  if (sourceType === 'remote' && !form.remote_host) {
    message.warning('请选择源远程主机');
    return;
  }
  if (targetType === 'remote' && !form.target_host) {
    message.warning('请选择目标远程主机');
    return;
  }
  const extra = {
    source_type: sourceType,
    source_paths: sourcePaths,
    source_host: sourceType === 'remote' ? form.remote_host : '',
    target_type: targetType,
    target_host: targetType === 'remote' ? form.target_host : '',
    target_path: cleanPath(form.target_path || ''),
    exclude_patterns: String(form.exclude_patterns || '')
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean),
    file_mirror: form.mirror_mode,
    source_dedup: form.source_dedup,
    stream_to_pool: form.stream_to_pool,
    pool_target_id: form.pool_target_id || '',
    dedup_scope: form.dedup_scope,
    mirror_full_tree: form.mirror_full_tree,
    win_hash_verify: form.win_hash_verify,
    win_max_files: Math.max(1, Number(form.win_max_files) || 50_000),
    follow_symlinks: false,
    encrypt_pool: form.encrypt_pool,
  };
  const fullSched = buildSub(false);
  const incSched = buildSub(true);
  const mixed = form.backup_type === 'mixed';
  let schedule_type = 'none';
  let cron_expr = '';
  if (form.backup_type === 'full') {
    schedule_type = fullSched.type;
    cron_expr = fullSched.cron;
  } else if (form.backup_type === 'incremental') {
    schedule_type = incSched.type;
    cron_expr = incSched.cron;
  }
  const payload: Record<string, any> = {
    name: form.name.trim(),
    biz_system: form.biz_system.trim(),
    db_type: 'file',
    host: sourceType === 'remote' ? form.remote_host : '本地',
    backup_transport: form.transport || 'auto',
    backup_type: form.backup_type,
    schedule_type,
    cron_expr,
    interval_minutes: null,
    mixed_backup: mixed ? 1 : 0,
    full_schedule_type: mixed ? fullSched.type : 'none',
    full_schedule_expr: mixed ? fullSched.cron : '',
    full_schedule_days: mixed ? fullSched.days : '',
    incremental_schedule_type: mixed ? incSched.type : 'none',
    incremental_schedule_expr: mixed ? incSched.cron : '',
    incremental_schedule_days: mixed ? incSched.days : '',
    bandwidth_limit: Number(form.bandwidth_limit) || 0,
    compress_level: Number(form.compress_level) || 0,
    retention_days: Number(form.retention_days || 30),
    retention_count: 50,
    storage_backend: 'local',
    extra_options: JSON.stringify(extra),
    compress: 0,
    demo_only: form.demo_only ? 1 : 0,
    enabled: form.enabled ? 1 : 0,
  };
  saving.value = true;
  try {
    if (form.id) await tasksApi.update(form.id, payload);
    else await tasksApi.create(payload);
    message.success(form.id ? '任务已更新' : '任务已创建');
    open.value = false;
    emit('saved');
  } catch {
    /* 请求层已提示，保留输入 */
  } finally {
    saving.value = false;
  }
}

defineExpose({ open: openWizard });
</script>

<template>
  <Modal
    v-model:open="open"
    :footer="null"
    :title="form.id ? '编辑任务' : '新建文件备份任务'"
    :width="960"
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

    <!-- 步骤 1 -->
    <div v-if="step === 1" class="grid grid-cols-1 gap-3 md:grid-cols-3">
      <div>
        <div class="mb-1 text-sm">业务系统 <span class="text-red-500">*</span></div>
        <Input v-model:value="form.biz_system" placeholder="如：OA 办公系统、核心交易库" />
        <div class="mt-1 text-xs text-gray-500">用于备份/恢复记录统一展示；任务名称仅用于任务管理</div>
      </div>
      <div>
        <div class="mb-1 text-sm">任务名称 <span class="text-red-500">*</span></div>
        <Input v-model:value="form.name" />
      </div>
      <div>
        <div class="mb-1 text-sm">备份类型</div>
        <Select
          v-model:value="form.backup_type"
          :options="[
            { label: '全量', value: 'full' },
            { label: '增量', value: 'incremental' },
            { label: '组合（全量+增量）', value: 'mixed' },
          ]"
          class="w-full"
        />
      </div>
    </div>

    <!-- 步骤 2 -->
    <div v-if="step === 2" class="grid grid-cols-1 gap-3 md:grid-cols-3">
      <div>
        <div class="mb-1 text-sm">备份通道</div>
        <Select
          v-model:value="form.transport"
          :options="[
            { label: '自动（有 Agent 优先）', value: 'auto' },
            { label: 'Agent 代理（LAN-Free，免 SSH）', value: 'lanfree' },
            { label: '直连（SSH）', value: 'lan' },
          ]"
          class="w-full"
        />
        <div class="mt-1 text-xs text-gray-500">Agent 代理免 SSH；直连走 SSH；自动优先用在线 Agent</div>
      </div>
      <div>
        <div class="mb-1 text-sm">源类型</div>
        <Select
          v-model:value="form.source_type"
          :options="[
            { label: '本地目录', value: 'local' },
            { label: '远程主机', value: 'remote' },
          ]"
          class="w-full"
        />
      </div>
      <div>
        <div class="mb-1 text-sm">源远程主机</div>
        <Select
          v-model:value="form.remote_host"
          :disabled="form.source_type !== 'remote'"
          :options="hostOptions"
          class="w-full"
          placeholder="源类型选「远程主机」时必选"
        />
        <div class="mt-1 text-xs text-gray-500">
          {{ form.source_type === 'remote' ? '源类型选「远程主机」时必选' : '本地目录无需远程主机' }}
        </div>
      </div>
      <div class="md:col-span-2">
        <div class="mb-1 flex items-center justify-between">
          <span class="text-sm">源路径（每行一个）</span>
          <Button :loading="sharing" size="small" @click="discoverShares">发现 NAS 共享目录</Button>
        </div>
        <Textarea
          v-model:value="form.source_paths"
          :rows="4"
          placeholder="/data/app&#10;/etc/nginx/conf.d"
        />
        <div class="mt-1 text-xs text-gray-500">
          备份 NAS 全部数据：源类型选「远程主机」，选好群晖主机后点「发现 NAS 共享目录」自动填入全部共享文件夹。
        </div>
      </div>
      <div class="rounded border bg-gray-50 p-2 text-xs text-gray-600">
        <div class="mb-1 font-medium">备份存储</div>
        <div>
          备份产物统一存放到 <b>平台备份存储</b>（可在「存储管理」配置落点 / 去重池 / 不可变锁定），当前落点：
          <code>{{ storeText }}</code>
        </div>
        <div class="mt-1 text-gray-500">
          要把数据搬到另一台主机（如旧 NAS → 新 NAS、源端对拷）？请用
          <a class="text-teal-600" href="/ui/file-migrate">数据迁移 → 文件迁移</a>，它会做逐文件一致性校验。
        </div>
      </div>
      <div class="md:col-span-3">
        <div class="mb-1 text-sm">排除规则（每行一个，支持通配符）</div>
        <Textarea
          v-model:value="form.exclude_patterns"
          :rows="2"
          placeholder="*.tmp&#10;*.log&#10;__pycache__"
        />
      </div>
      <div v-if="form.target_path" class="md:col-span-3 text-xs text-gray-500">
        存量任务沿用既有落点：{{ form.target_path }}（不在此处修改；主机间对拷请用文件迁移）
      </div>
    </div>

    <!-- 步骤 3 -->
    <div v-if="step === 3">
      <div class="space-y-2">
        <Checkbox v-model:checked="form.mirror_mode">
          镜像备份模式（备份目录与源服务器完全一致，复制文件夹即可恢复；另维护 mirror_latest 最新视图可直接挂载使用）
        </Checkbox>
        <Checkbox v-model:checked="form.source_dedup">
          源端传输去重（远程源生效：源端分块算指纹，重复块不走网络，仅传输新增数据）
        </Checkbox>
        <Checkbox v-model:checked="form.stream_to_pool">
          流式直采入去重池（推荐）：传输过程中边收边切块写入去重仓库，被备份主机不落完整暂存文件
        </Checkbox>
        <div class="max-w-[460px]">
          <div class="mb-1 text-sm">目标去重池</div>
          <Select v-model:value="form.pool_target_id" :options="poolOptions" class="w-full" />
          <div class="mt-1 text-xs text-gray-500">
            仅在目标为「内容寻址去重仓库」时生效；没有去重池时仍按普通方式落本地产物
          </div>
        </div>
        <Checkbox v-model:checked="form.mirror_full_tree">
          增量镜像也生成与源完全一致的完整目录（默认增量目录只含变化文件）
        </Checkbox>
        <Checkbox v-model:checked="form.win_hash_verify">
          Windows 精确内容指纹（PowerShell Get-FileHash SHA256；默认仅按大小 + LastWriteTimeUtc 判变化）
        </Checkbox>
        <div class="max-w-[300px]">
          <div class="mb-1 text-sm">Windows 指纹清单上限（文件数）</div>
          <InputNumber v-model:value="form.win_max_files" :min="1" class="w-full" />
        </div>
      </div>
      <div class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
        <div>
          <div class="mb-1 text-sm">重复数据删除范围</div>
          <Select
            v-model:value="form.dedup_scope"
            :options="[
              { label: '全局共享（跨任务/跨周期，最高节省率）', value: 'global' },
              { label: '周期内局部重删 · 跨周期不重删（提升数据安全）', value: 'cycle' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">保留天数</div>
          <InputNumber v-model:value="form.retention_days" :min="0" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">流量控制（限速 KB/s）</div>
          <InputNumber v-model:value="form.bandwidth_limit" :min="0" class="w-full" />
          <div class="mt-1 text-xs text-gray-500">0 = 不限速；Linux 部署机需安装 pv 才能生效</div>
        </div>
        <div>
          <div class="mb-1 text-sm">压缩级别</div>
          <InputNumber v-model:value="form.compress_level" :max="22" :min="0" class="w-full" />
          <div class="mt-1 text-xs text-gray-500">0 跟随引擎默认（zstd 10）；1~22 自定义压缩级别</div>
        </div>
        <div class="flex flex-wrap items-center gap-3 md:col-span-2">
          <Checkbox v-model:checked="form.enabled">启用</Checkbox>
          <Checkbox v-model:checked="form.demo_only">演示模式（生成仿真占位备份）</Checkbox>
          <Checkbox v-model:checked="form.encrypt_pool">存储池加密（AES-256-GCM）</Checkbox>
        </div>
      </div>
    </div>

    <!-- 步骤 4 -->
    <div v-if="step === 4">
      <div class="mb-3 rounded border p-3">
        <div class="mb-1 text-sm font-medium">按天选择调度</div>
        <div class="mb-1 text-xs text-gray-500">
          组合备份：分别设置「全量」与「增量」的运行星期与时间。不勾选任何星期 = 该子任务不自动调度（可手动触发）。
        </div>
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
      <div class="rounded border p-3 text-sm">
        <div class="mb-2 font-medium">配置摘要</div>
        <div class="grid grid-cols-1 gap-y-1 md:grid-cols-2">
          <div><span class="text-gray-500">业务系统：</span>{{ form.biz_system || '-' }}</div>
          <div><span class="text-gray-500">任务名称：</span>{{ form.name || '-' }}</div>
          <div><span class="text-gray-500">备份类型：</span>{{ form.backup_type }}</div>
          <div><span class="text-gray-500">备份通道：</span>{{ form.transport }}</div>
          <div><span class="text-gray-500">源类型：</span>{{ form.source_type }}</div>
          <div v-if="form.source_type === 'remote'">
            <span class="text-gray-500">远程主机：</span>{{ form.remote_host || '-' }}
          </div>
          <div class="md:col-span-2">
            <span class="text-gray-500">源路径：</span>{{ summarySourcePaths || '-' }}
          </div>
          <div><span class="text-gray-500">备份存储：</span>{{ storeText }}</div>
          <div><span class="text-gray-500">保留天数：</span>{{ form.retention_days || 30 }} 天</div>
          <div><span class="text-gray-500">启用状态：</span>{{ form.enabled ? '启用' : '停用' }}</div>
          <div class="md:col-span-2"><span class="text-gray-500">调度：</span>{{ scheduleText }}</div>
        </div>
      </div>
    </div>

    <div class="mt-4 flex justify-end gap-2">
      <Button @click="open = false">取消</Button>
      <Button v-if="step > 1" @click="prev">上一步</Button>
      <Button v-if="step < 4" type="primary" @click="next">下一步</Button>
      <Button v-if="step === 4" :loading="saving" type="primary" @click="save">保存</Button>
    </div>
  </Modal>
</template>
