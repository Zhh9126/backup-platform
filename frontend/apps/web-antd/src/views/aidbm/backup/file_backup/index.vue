<script lang="ts" setup>
/**
 * /file_backup 文件目录（旧 file_backup.html + app.js 5023–5624、5978–6001）。
 * 文件任务列表 + 4 步整页向导（大弹窗）+ 立即备份 3s 轮询 + 导入/模板/预检/日志。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue';
import { useRouter } from 'vue-router';

import {
  Button,
  Modal,
  Popconfirm,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { backupApi, tasksApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import { downloadByUrl } from '#/utils/aidbm';

import LiveLogModal from '../components/LiveLogModal.vue';
import PrecheckModal from '../components/PrecheckModal.vue';
import VerifyGate from '../components/VerifyGate.vue';
import FileWizard from './components/FileWizard.vue';

defineOptions({ name: 'AidbmBackupFilePage' });

const router = useRouter();

const WEEK_NAMES: Record<string, string> = {
  '0': '日',
  '1': '一',
  '2': '二',
  '3': '三',
  '4': '四',
  '5': '五',
  '6': '六',
  '7': '日',
};

const columns = [
  { key: 'index', title: '#', width: 48 },
  { dataIndex: 'biz_label', key: 'biz', title: '业务系统', width: 130 },
  { key: 'name', title: '名称' },
  { key: 'src', title: '源' },
  { key: 'dst', title: '目标' },
  { key: 'ip', title: '备份 IP' },
  { key: 'type', title: '备份类型', width: 90 },
  { key: 'sched', title: '调度', width: 180 },
  { key: 'status', title: '状态', width: 100 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 300 },
];

const loading = ref(false);
const tasks = ref<any[]>([]);
const hosts = ref<any[]>([]);
const agents = ref<any[]>([]);
const currentPage = ref(1);

const wizardRef = ref<any>(null);
const liveLogRef = ref<any>(null);
const precheckRef = ref<any>(null);
const gateRef = ref<any>(null);

const importOpen = ref(false);
const importReport = ref<any>(null);

const pollers = new Map<string, ReturnType<typeof setInterval>>();

function extraOf(task: any): Record<string, any> {
  try {
    return JSON.parse(task?.extra_options || '{}') || {};
  } catch {
    return {};
  }
}

function fhostLabel(ref: any): string {
  const s = String(ref || '');
  if (!s) return '-';
  if (s.startsWith('agent:')) {
    const id = Number(s.slice(6));
    const a = agents.value.find((x: any) => Number(x.id) === id);
    return a ? `Agent：${a.name || a.hostname} (${a.hostname})` : `Agent 编号 ${id}（已删除）`;
  }
  return s;
}

function sourceText(task: any): string {
  const e = extraOf(task);
  const first = (e.source_paths || [])[0] || '';
  return e.source_type === 'remote'
    ? `${fhostLabel(e.source_host)} : ${first}`
    : `本地 : ${first}`;
}

function targetText(task: any): string {
  const e = extraOf(task);
  return e.target_type === 'remote'
    ? `${fhostLabel(e.target_host)} : ${e.target_path || ''}`
    : `本地 : ${e.target_path || ''}`;
}

function cronZh(expr: string): string {
  const s = String(expr || '').trim();
  if (!s) return '—';
  const p = s.split(/\s+/);
  if (p.length !== 5) return s;
  const [minute = '', hour = '', dom = '', month = '', dow = ''] = p;
  const hm = (h: string, m: string) => `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`;
  if (dom === '*' && month === '*' && dow === '*' && /^\d+$/.test(hour) && /^\d+$/.test(minute)) {
    return `每天 ${hm(hour, minute)} 触发`;
  }
  if (dom === '*' && month === '*' && /^\d+$/.test(dow) && /^\d+$/.test(hour) && /^\d+$/.test(minute)) {
    return `每周${WEEK_NAMES[dow] || dow} ${hm(hour, minute)} 触发`;
  }
  return `定时：${s}`;
}

function scheduleText(task: any): string {
  if (task.mixed_backup) {
    const full =
      task.full_schedule_type === 'cron'
        ? `全 ${cronZh(task.full_schedule_expr)}`
        : task.full_schedule_type === 'interval'
          ? `全 每${task.full_schedule_expr || '?'}分`
          : '全 手动';
    const inc =
      task.incremental_schedule_type === 'cron'
        ? `增 ${cronZh(task.incremental_schedule_expr)}`
        : task.incremental_schedule_type === 'interval'
          ? `增 每${task.incremental_schedule_expr || '?'}分`
          : task.schedule_type === 'cron'
            ? `增 ${cronZh(task.cron_expr)}`
            : task.schedule_type === 'interval'
              ? `增 每${task.interval_minutes || '?'}分`
              : '增 手动';
    return `组合 ${full} / ${inc}`;
  }
  if (task.schedule_type === 'cron') return cronZh(task.cron_expr);
  if (task.schedule_type === 'interval') return `每 ${task.interval_minutes || '?'} 分钟`;
  return '手动';
}

function statusOf(task: any) {
  const s = String(task?.last_status || 'never');
  return {
    color: s === 'success' ? 'success' : s === 'failed' ? 'error' : s === 'running' ? 'processing' : 'default',
    text: s === 'success' ? '成功' : s === 'failed' ? '失败' : s === 'running' ? '运行中' : '未运行',
  };
}

async function load() {
  loading.value = true;
  try {
    const t: any = await tasksApi.list({ db_type: 'file' });
    tasks.value = Array.isArray(t) ? t : [];
  } catch {
    tasks.value = [];
  } finally {
    loading.value = false;
  }
}

function onTableChange(p: any) {
  currentPage.value = p?.current || 1;
}

function openCreate() {
  void wizardRef.value?.open(null);
}
function openEdit(task: any) {
  void wizardRef.value?.open(task);
}

function stopPoll(id: any) {
  const key = String(id);
  const timer = pollers.get(key);
  if (timer) {
    clearInterval(timer);
    pollers.delete(key);
  }
}

function startPoll(id: any) {
  const key = String(id);
  stopPoll(key);
  let tries = 0;
  const timer = setInterval(async () => {
    tries += 1;
    try {
      const t: any = await tasksApi.get(id);
      const st = String(t?.last_status || '').toLowerCase();
      await load();
      if (st !== 'running' && st !== 'never') {
        stopPoll(id);
        if (st === 'success' || st === 'simulated') message.success(`备份完成：${st}`);
        else message.error(`备份完成：${st}`);
      }
    } catch {
      stopPoll(id);
    }
    if (tries >= 200) stopPoll(id);
  }, 3000);
  pollers.set(key, timer);
}

async function doRun(id: any) {
  try {
    const r: any = await tasksApi.run(id, {});
    if (r?.accepted) {
      message.info('备份任务已提交，正在后台执行...');
      await load();
      startPoll(id);
    } else {
      message.success(`备份完成：${r?.status || '-'}`);
      await load();
    }
  } catch {
    /* 请求层已提示 */
  }
}

function askRun(id: any) {
  Modal.confirm({
    cancelText: '取消',
    content: '将对文件备份任务执行一次手动备份（后台异步执行，大目录可能需要几分钟）。',
    okText: '立即备份',
    title: '确认立即备份？',
    onOk: () => doRun(id),
  });
}

function onPrecheckRun(taskId: any) {
  const key = String(taskId);
  const task = tasks.value.find((t: any) => String(t.id) === key);
  askRun(task ? task.id : taskId);
}

async function stopTask(task: any) {
  try {
    const r: any = await tasksApi.stop(task.id);
    message.warning(r?.message || '停止指令已发出');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function retryTask(task: any) {
  try {
    const r: any = await tasksApi.retry(task.id);
    message.info(
      r?.accepted ? '已提交并行执行队列，可在备份记录页查看进度' : `重试完成：${r?.status || '-'}`,
    );
    await load();
    setTimeout(load, 2000);
  } catch {
    /* 请求层已提示 */
  }
}

async function cloneTask(task: any) {
  try {
    const r: any = await tasksApi.clone(task.id);
    message.success(r?.message || '已克隆');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function removeTask(task: any) {
  const res = await gateRef.value?.run((code: string | undefined) =>
    tasksApi.remove(task.id, code, { silent: true }),
  );
  if (res !== undefined) {
    message.success('已删除');
    await load();
  }
}

function onLogFinished() {
  void load();
}

function doImport() {
  const inp = document.createElement('input');
  inp.type = 'file';
  inp.accept = '.xlsx,.xlsm,.csv';
  inp.onchange = async () => {
    if (!inp.files?.[0]) return;
    try {
      const d: any = await tasksApi.importTasks(inp.files[0]);
      importReport.value = d;
      importOpen.value = true;
      await load();
    } catch {
      /* 请求层已提示 */
    }
  };
  inp.click();
}

const importErrors = computed<string[]>(() =>
  Array.isArray(importReport.value?.errors) ? importReport.value.errors : [],
);
const importNames = computed<string[]>(() =>
  Array.isArray(importReport.value?.created_names) ? importReport.value.created_names : [],
);

onMounted(async () => {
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
  await load();
});

onUnmounted(() => {
  for (const timer of pollers.values()) clearInterval(timer);
  pollers.clear();
});
</script>

<template>
  <PageContainer
    subtitle="无需安装 Agent，基于 SSH / Agent 通道实现文件 / 目录的备份与恢复（主机凭据在「主机纳管」维护）"
    title="文件备份"
  >
    <template #extra>
      <Button @click="router.push('/hosts')">主机纳管</Button>
      <Button @click="router.push('/file-sync')">实时同步</Button>
      <Button :loading="loading" @click="load">刷新</Button>
      <Button @click="downloadByUrl(tasksApi.templateUrl('file'))">模板</Button>
      <Button @click="doImport">导入</Button>
      <Button type="primary" @click="openCreate">新建任务</Button>
    </template>

    <div class="mb-2 flex items-center justify-between">
      <span class="text-sm font-medium">文件备份任务</span>
      <span class="text-xs text-gray-500">共 {{ tasks.length }} 个任务</span>
    </div>
    <Table
      :columns="columns"
      :data-source="tasks"
      :loading="loading"
      :locale="{ emptyText: '暂无文件备份任务，点击右上角“新建任务”' }"
      :pagination="{
        current: currentPage,
        pageSize: 10,
        showSizeChanger: false,
        showTotal: (t: number) => `共 ${t} 条`,
      }"
      :row-key="(r: any) => r.id"
      :scroll="tasks.length ? { x: 1300 } : undefined"
      size="middle"
      @change="onTableChange"
    >
      <template #bodyCell="{ column, record, index }">
        <template v-if="column.key === 'index'">{{ (currentPage - 1) * 10 + index + 1 }}</template>
        <template v-else-if="column.key === 'biz'">{{ record.biz_label || '-' }}</template>
        <template v-else-if="column.key === 'name'">{{ record.name }}</template>
        <template v-else-if="column.key === 'src'">
          <span class="text-xs" :title="sourceText(record)">{{ sourceText(record) }}</span>
        </template>
        <template v-else-if="column.key === 'dst'">
          <span class="text-xs" :title="targetText(record)">{{ targetText(record) }}</span>
        </template>
        <template v-else-if="column.key === 'ip'">
          <code class="text-xs">{{ fhostLabel(extraOf(record).source_host) }}</code>
          →
          <code class="text-xs">{{ fhostLabel(extraOf(record).target_host) }}</code>
          <Tag v-if="record.backup_transport === 'lanfree'" color="blue">Agent</Tag>
          <Tag v-else-if="record.backup_transport === 'lan'" color="default">SSH</Tag>
        </template>
        <template v-else-if="column.key === 'type'">
          {{
            record.backup_type_display || record.backup_type
          }}
        </template>
        <template v-else-if="column.key === 'sched'">
          <span class="text-xs">{{ scheduleText(record) }}</span>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag v-if="!record.enabled">已停用</Tag>
          <Tag v-else :color="statusOf(record).color">{{ statusOf(record).text }}</Tag>
        </template>
        <template v-else-if="column.key === 'actions'">
          <div class="flex flex-wrap justify-end gap-1">
            <template v-if="record._running">
              <Popconfirm
                cancel-text="取消"
                ok-text="停止任务"
                title="确认停止该备份任务？停止为协作式取消，已传输的断点会保留，重新发起将从断点续传。"
                @confirm="stopTask(record)"
              >
                <Button danger size="small">停止</Button>
              </Popconfirm>
              <Button size="small" @click="liveLogRef?.open(record.id)">实时日志</Button>
            </template>
            <template v-else>
              <Button
                v-if="['success', 'failed', 'cancelled'].includes(record.last_status)"
                size="small"
                @click="liveLogRef?.open(record.id)"
              >
                日志
              </Button>
              <Button size="small" type="primary" @click="askRun(record.id)">立即备份</Button>
              <Button size="small" @click="precheckRef?.run(record.id)">预检</Button>
              <Button
                v-if="record.last_status === 'failed'"
                size="small"
                @click="retryTask(record)"
              >
                重试
              </Button>
            </template>
            <Button size="small" @click="openEdit(record)">编辑</Button>
            <Popconfirm
              cancel-text="取消"
              ok-text="克隆"
              title="确认克隆该任务？将复制该任务的全部配置，生成一个默认停用的副本，核对配置后再启用。"
              @confirm="cloneTask(record)"
            >
              <Button size="small">克隆</Button>
            </Popconfirm>
            <Popconfirm
              cancel-text="取消"
              ok-text="删除"
              title="确认删除该任务？将删除该文件备份任务及全部记录，不可恢复。"
              @confirm="removeTask(record)"
            >
              <Button danger size="small">删除</Button>
            </Popconfirm>
          </div>
        </template>
      </template>
    </Table>

    <FileWizard ref="wizardRef" @saved="load" />
    <LiveLogModal ref="liveLogRef" @finished="onLogFinished" />
    <PrecheckModal ref="precheckRef" @run="onPrecheckRun" />
    <VerifyGate ref="gateRef" />

    <Modal
      v-model:open="importOpen"
      :footer="null"
      title="文件备份任务导入结果"
      :width="720"
      @cancel="importOpen = false"
    >
      <template v-if="importReport">
        <div class="mb-3 flex flex-wrap gap-2">
          <Tag color="success">新增 {{ importReport.created || 0 }}</Tag>
          <Tag>跳过 {{ importReport.skipped || 0 }}</Tag>
          <Tag :color="importErrors.length ? 'error' : 'default'">错误 {{ importErrors.length }}</Tag>
        </div>
        <div v-if="importNames.length" class="mb-2 text-xs text-gray-500">
          已创建：{{ importNames.slice(0, 10).join('、') }}
          <template v-if="importNames.length > 10"> 等 {{ importNames.length }} 个</template>
        </div>
        <div v-if="importErrors.length" class="rounded bg-red-50 p-3 text-sm text-red-700">
          <div class="mb-1 font-medium">以下行未导入，请修正表格后重试</div>
          <div class="max-h-[280px] overflow-auto text-xs leading-6">
            <div v-for="(e, i) in importErrors" :key="i">• {{ e }}</div>
          </div>
        </div>
        <div v-else class="text-sm text-gray-500">
          全部行导入成功。任务默认为「启用」列填写的状态，请到任务列表核对后再执行。
        </div>
        <div class="mt-3 flex justify-end">
          <Button @click="importOpen = false">关闭</Button>
        </div>
      </template>
    </Modal>
  </PageContainer>
</template>
