<script lang="ts" setup>
/**
 * /os-backup 操作系统备份与恢复（旧 os_backup.html + os-backup.js）。
 * 备份表单 / 支持矩阵与目标系统检测 / 块级作业（3s 轮询）/ 整机恢复准备 / 恢复作业单；
 * 记录表已收敛到 /records?type=os，保留 ?record=<id> 深链打开恢复弹窗。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';
import { useRoute } from 'vue-router';

import {
  Alert,
  Button,
  Input,
  InputNumber,
  InputPassword,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { backupApi, osApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import {
  formatBytes,
  formatDateTime,
  getErrorMessage,
} from '#/utils/aidbm';

defineOptions({ name: 'AidbmBackupOsPage' });

const route = useRoute();

const form = reactive({
  hostValue: '',
  remoteHost: '',
  remotePort: 22 as any,
  remoteUser: 'root',
  remotePassword: '',
  sourceRoot: '/',
  label: 'linux-system',
  engine: 'tar',
});

const loading = ref(false);
const backing = ref(false);
const detecting = ref(false);
const hosts = ref<any[]>([]);
const agents = ref<any[]>([]);
const records = ref<any[]>([]);
const matrix = ref<any[]>([]);
const blockRows = ref<any[]>([]);
const detectResult = ref<any>(null);
const detectError = ref('');

const blockTimer = ref<null | ReturnType<typeof setTimeout>>(null);
const deepDone = ref(false);

const matrixColumns = [
  { dataIndex: 'group', key: 'group', title: '系统分组', width: 140 },
  { dataIndex: 'items', key: 'items', title: '覆盖版本' },
  { dataIndex: 'archiver', key: 'archiver', title: '使用的归档器' },
  { dataIndex: 'verified', key: 'verified', title: '验证状态', width: 160 },
];

const blockColumns = [
  { key: 'id', title: '#', width: 48 },
  { key: 'level', title: '级别', width: 64 },
  { key: 'name', title: '名称' },
  { key: 'progress', title: '进度', width: 160 },
  { key: 'raw', title: '原始大小', width: 96 },
  { key: 'comp', title: '去重后', width: 96 },
  { key: 'newb', title: '新增块', width: 76 },
  { key: 'reuse', title: '复用块', width: 76 },
  { key: 'status', title: '状态', width: 160 },
  { key: 'time', title: '时间', width: 150 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 200 },
];

const hostOptions = computed(() => [
  { label: '本机', value: '' },
  { label: '其他机器', value: 'direct' },
  ...hosts.value.map((h: any) => ({
    label: `已纳管：${h.name || h.host_key}`,
    value: String(h.id),
  })),
  ...agents.value
    .filter((a: any) => a?.hostname)
    .map((a: any) => ({
      label: `Agent：${a.name || a.hostname} (${a.hostname})`,
      value: `agent:${a.hostname}`,
    })),
]);

const isRemote = computed(() => form.hostValue === 'direct');

const restoreOpen = ref(false);
const curRecord = ref<any>(null);
const restoreArchive = ref('');
const restoreTarget = ref('/tmp/aidbm-os-restore');
const planText = ref('');

const jobOpen = ref(false);
const jobPlan = ref<any>(null);
const jobScript = ref('');

const logOpen = ref(false);
const logTitle = ref('');
const logMeta = ref('');
const logText = ref('');

const blockRestoreOpen = ref(false);
const blockRestoreTarget = ref('/tmp/aidbm-block-restore');
const blockRestoreJob = ref<any>(null);

function buildHostBody(): Record<string, any> {
  const hv = form.hostValue || '';
  if (hv === 'direct') {
    return {
      ssh_cred: {
        hostname: form.remoteHost,
        port: Number(form.remotePort) || 22,
        username: form.remoteUser,
        password: form.remotePassword,
      },
    };
  }
  if (hv.startsWith('agent:')) return { agent_hostname: hv.slice(6) };
  return { host_id: hv || null };
}

async function loadHosts() {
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
}

async function loadMatrix() {
  try {
    const d: any = await osApi.supportMatrix();
    matrix.value = Array.isArray(d?.items) ? d.items : [];
  } catch {
    matrix.value = [];
  }
}

async function loadRecords() {
  try {
    const d: any = await osApi.records();
    records.value = Array.isArray(d?.items) ? d.items : [];
    if (!deepDone.value) {
      deepDone.value = true;
      const want = Number(
        (route.query.record as string) ||
          new URLSearchParams(window.location.search).get('record') ||
          0,
      );
      if (want) {
        const rec = records.value.find((x: any) => Number(x.id) === want);
        if (rec && rec.status === 'success' && rec.archive_path) {
          openRestoreModal(rec);
        } else if (!rec) {
          message.warning('该记录不在最近 100 条内或已删除，请到「备份记录」页查找');
        } else {
          message.warning('该记录没有可用的归档产物，无法恢复');
        }
      }
    }
  } catch {
    records.value = [];
  }
}

async function loadBlock() {
  try {
    const d: any = await osApi.blockJobs('os', 30);
    blockRows.value = Array.isArray(d?.items) ? d.items : [];
  } catch {
    blockRows.value = [];
  }
  if (blockTimer.value) {
    clearTimeout(blockTimer.value);
    blockTimer.value = null;
  }
  if (blockRows.value.some((x: any) => x.status === 'running')) {
    blockTimer.value = setTimeout(loadBlock, 3000);
  }
}

function refreshAll() {
  void loadRecords();
  void loadBlock();
}

async function doBackup() {
  backing.value = true;
  try {
    const body: Record<string, any> = {
      source_root: (form.sourceRoot || '/').trim() || '/',
      label: form.label,
      mode: form.engine,
      ...buildHostBody(),
    };
    const d: any = await osApi.backup(body);
    message.success(d?.message || '备份任务已提交');
    await loadRecords();
  } catch {
    /* 请求层已提示 */
  } finally {
    backing.value = false;
  }
}

function startBackup() {
  if (form.engine === 'block') {
    Modal.confirm({
      cancelText: '取消',
      content:
        '块级备份按内容分块入库，整机数据量大时会持续较长时间（期间记录会显示已处理成员数与字节数）。确认开始？',
      okText: '开始',
      title: '确认块级备份',
      onOk: () => doBackup(),
    });
    return;
  }
  void doBackup();
}

async function detectPlatform() {
  detecting.value = true;
  detectError.value = '';
  detectResult.value = null;
  try {
    const d: any = await osApi.detect(buildHostBody());
    detectResult.value = d?.platform || {};
  } catch (error) {
    detectError.value = getErrorMessage(error);
  } finally {
    detecting.value = false;
  }
}

function openRestoreModal(rec: any) {
  curRecord.value = rec;
  restoreArchive.value = rec?.archive_path || '';
  planText.value = '';
  const isWin = String(rec?.platform || '').toLowerCase() === 'windows';
  restoreTarget.value = isWin ? 'C:\\aidbm-restore' : '/tmp/aidbm-os-restore';
  restoreOpen.value = true;
}

async function previewRestore() {
  try {
    const d: any = await osApi.restore({
      archive_path: restoreArchive.value,
      target_root: restoreTarget.value,
      dry_run: true,
      host_key: curRecord.value?.host_key || '',
    });
    const r = d?.result || {};
    planText.value = `校验通过：共 ${r.file_count || 0} 个文件，目标目录 ${r.target_root || '-'}`;
    message.success('校验通过');
  } catch (error) {
    planText.value = getErrorMessage(error);
  }
}

async function runRestore() {
  try {
    const d: any = await osApi.restore({
      archive_path: restoreArchive.value,
      target_root: restoreTarget.value,
      dry_run: false,
      confirm: true,
      host_key: curRecord.value?.host_key || '',
    });
    message.success(d?.message || '恢复任务已提交');
    planText.value = `恢复任务已提交（记录 ${d?.id || '-'}），完成后可在下方记录列表查看结果。`;
    await loadRecords();
  } catch (error) {
    planText.value = getErrorMessage(error);
  }
}

async function openJobPlan() {
  try {
    const d: any = await osApi.restorePlan(restoreArchive.value);
    jobPlan.value = d?.plan || {};
    jobScript.value = d?.script || '';
    jobOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

async function copyScript() {
  try {
    await navigator.clipboard.writeText(jobScript.value || '');
    message.success('恢复脚本已复制');
  } catch {
    const ta = document.createElement('textarea');
    ta.value = jobScript.value || '';
    document.body.append(ta);
    ta.select();
    try {
      document.execCommand('copy');
      message.success('恢复脚本已复制');
    } catch {
      message.error('复制失败');
    }
    ta.remove();
  }
}

function openBlockRestore(job: any) {
  blockRestoreJob.value = job;
  blockRestoreTarget.value = '/tmp/aidbm-block-restore';
  blockRestoreOpen.value = true;
}

async function doBlockRestore() {
  const job = blockRestoreJob.value;
  if (!job) return;
  try {
    const d: any = await osApi.blockRestore(job.id, blockRestoreTarget.value);
    const r = d?.result || {};
    message.success(`块级恢复完成：${r.restored || 0} 个成员`);
    blockRestoreOpen.value = false;
  } catch {
    /* 请求层已提示 */
  }
}

async function openBlockLog(job: any) {
  try {
    const d: any = await osApi.blockLog(job.id);
    logTitle.value = `块级作业日志：作业 ${job.id}`;
    logMeta.value = `${d?.log_path ? `日志文件：${d.log_path} · ` : ''}状态：${d?.status || '-'}${
      d?.member_count
        ? ` · 成员 ${d?.progress_members || 0}/${d.member_count}`
        : ''
    }`;
    logText.value = d?.text || '暂无日志';
    logOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

async function removeBlockJob(job: any) {
  const running = job.status === 'running';
  try {
    const d: any = await osApi.deleteBlockJob(job.id, running);
    message.success(d?.message || '作业记录已删除');
    await loadBlock();
  } catch {
    /* 请求层已提示 */
  }
}

onMounted(() => {
  void loadMatrix();
  void loadHosts();
  void loadRecords();
  void loadBlock();
});

onUnmounted(() => {
  if (blockTimer.value) clearTimeout(blockTimer.value);
});
</script>

<template>
  <PageContainer
    subtitle="Agentless Linux / Windows 整机系统保护 · 系统盘/引导/配置元数据 · 安全恢复准备"
    title="操作系统备份与恢复"
  >
    <template #extra>
      <Button :loading="loading" @click="refreshAll">刷新</Button>
    </template>

    <!-- 备份任务 -->
    <div class="mb-4 rounded border p-3">
      <Alert
        class="mb-3"
        message="整机保护默认排除 proc、sys、dev、run、tmp 等运行时目录，同时保存磁盘布局、引导配置和系统清单。完整裸机恢复需要启动恢复介质并按恢复方案执行。"
        show-icon
        type="info"
      />
      <div class="grid grid-cols-1 gap-3 md:grid-cols-12">
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">备份主机</div>
          <Select
            v-model:value="form.hostValue"
            :options="hostOptions"
            class="w-full"
          />
        </div>
        <div v-if="isRemote" class="grid grid-cols-2 gap-2 md:col-span-12 md:grid-cols-4">
          <div>
            <div class="mb-1 text-sm">远程 IP / 主机名</div>
            <Input v-model:value="form.remoteHost" placeholder="例如 192.168.109.130" />
          </div>
          <div>
            <div class="mb-1 text-sm">SSH 端口</div>
            <InputNumber v-model:value="form.remotePort" :min="1" :max="65535" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">SSH 用户</div>
            <Input v-model:value="form.remoteUser" />
          </div>
          <div>
            <div class="mb-1 text-sm">SSH 密码</div>
            <InputPassword v-model:value="form.remotePassword" />
          </div>
        </div>
        <div class="md:col-span-4">
          <div class="mb-1 text-sm">保护范围</div>
          <Input v-model:value="form.sourceRoot" />
          <div class="mt-1 text-xs text-gray-500">
            Linux 整机填 /；Windows 主机填 C:\ 或 D:\data（用系统自带 tar.exe 打包，无需安装任何组件）。
          </div>
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">名称</div>
          <Input v-model:value="form.label" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">备份引擎</div>
          <Select
            v-model:value="form.engine"
            :options="[
              { label: '标准归档（tar，整包）', value: 'tar' },
              { label: '块级（CDC 分块 + 去重 + 增量）', value: 'block' },
            ]"
            class="w-full"
          />
        </div>
      </div>
      <div class="mt-3 flex items-center gap-3">
        <Button :loading="backing" type="primary" @click="startBackup">立即备份</Button>
        <span class="text-xs text-gray-500">
          块级：按内容分块，重复数据只存一份；同一源再次备份只写变化块，恢复按清单精确重建并校验。
        </span>
      </div>
    </div>

    <!-- 支持的操作系统 -->
    <div class="mb-4 rounded border p-3">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h5 class="mb-1 text-base font-semibold">支持的操作系统</h5>
          <div class="text-xs text-gray-500">
            归档器按目标系统自动探测：Linux 用 GNU tar 或 bsdtar；AIX / Solaris / HP-UX 用 POSIX pax（无 pax 时用系统 tar）；Windows 用系统自带 tar.exe。选好目标主机后点「检测目标系统」，可看到实际识别结果与本次要用的归档器。
          </div>
        </div>
        <Button :loading="detecting" @click="detectPlatform">检测目标系统</Button>
      </div>
      <div v-if="detectError" class="mb-2 text-sm text-red-500">{{ detectError }}</div>
      <div v-if="detectResult" class="mb-2 text-sm">
        <div>
          <b>{{ detectResult.family_label || detectResult.family || '-' }}</b>
          <template v-if="detectResult.distro_label"> · {{ detectResult.distro_label }}</template>
          <template v-if="detectResult.version"> {{ detectResult.version }}</template>
          <template v-if="detectResult.kernel"> · 内核 {{ detectResult.kernel }}</template>
          <template v-if="detectResult.arch"> · {{ detectResult.arch }}</template>
        </div>
        <div class="mt-1">
          归档器：<code>{{ detectResult.archiver || '-' }}</code>
          · {{ detectResult.archiver_label || '' }}
        </div>
        <div class="mt-1">
          整机元数据（分区 / 引导 / LVM）：
          <span v-if="detectResult.metadata_supported" class="text-green-600">支持</span>
          <span v-else class="text-yellow-600">仅部分采集，换盘恢复需人工确认引导</span>
        </div>
        <div
          v-for="(n, ni) in detectResult.notes || []"
          :key="ni"
          class="mt-1 text-xs text-yellow-600"
        >
          {{ n }}
        </div>
      </div>
      <Table
        :columns="matrixColumns"
        :data-source="matrix"
        :locale="{ emptyText: '加载中…' }"
        :pagination="false"
        :row-key="(r: any) => r.group"
        size="small"
      />
    </div>

    <!-- 块级作业 -->
    <div class="mb-4 rounded border p-3">
      <div class="mb-2 flex items-center justify-between">
        <h5 class="mb-0 text-base font-semibold">块级备份作业</h5>
        <Button :loading="loading" @click="loadBlock">刷新</Button>
      </div>
      <div class="mb-2 text-xs text-gray-500">
        内容定义分块（CDC）+ 内容寻址去重：同一份数据多次备份只存变化块。可在这里按作业恢复。
      </div>
      <div class="max-h-[320px] overflow-auto">
        <Table
          :columns="blockColumns"
          :data-source="blockRows"
          :locale="{ emptyText: '还没有块级作业：把上面的「备份引擎」选为块级后执行一次备份' }"
          :pagination="false"
          :row-key="(r: any) => r.id"
          :scroll="blockRows.length ? { x: 1200 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'id'">{{ record.id }}</template>
            <template v-else-if="column.key === 'level'">
              <Tag>{{ record.level === 'incremental' ? '增量' : '全量' }}</Tag>
            </template>
            <template v-else-if="column.key === 'name'">{{ record.name || '-' }}</template>
            <template v-else-if="column.key === 'progress'">
              <span class="text-xs">
                <template v-if="record.member_count">
                  {{ record.progress_members || 0 }} / {{ record.member_count }}
                </template>
                <template v-else>{{ record.member_count || 0 }}</template>
              </span>
            </template>
            <template v-else-if="column.key === 'raw'">{{ formatBytes(record.total_bytes || 0) }}</template>
            <template v-else-if="column.key === 'comp'">{{ formatBytes(record.comp_bytes || 0) }}</template>
            <template v-else-if="column.key === 'newb'">{{ record.new_blocks || 0 }}</template>
            <template v-else-if="column.key === 'reuse'">{{ record.reused_blocks || 0 }}</template>
            <template v-else-if="column.key === 'status'">
              <template v-if="record.status === 'running'">
                <Tag color="processing">执行中</Tag>
                <div class="text-xs text-gray-500">
                  {{ record.progress_members || 0 }}/{{ record.member_count || '?' }} 个成员
                  · {{ formatBytes(record.progress_bytes || 0) }}
                </div>
                <div
                  v-if="record.current_member"
                  class="max-w-[220px] truncate text-xs text-gray-500"
                  :title="record.current_member"
                >
                  {{ record.current_member }}
                </div>
              </template>
              <Tag v-else-if="record.status === 'success'" color="success">成功</Tag>
              <template v-else>
                <Tag color="error">失败</Tag>
                <div
                  v-if="record.error_detail || record.message"
                  class="max-w-[240px] truncate text-xs text-red-500"
                  :title="record.error_detail || record.message"
                >
                  {{ record.error_detail || record.message }}
                </div>
              </template>
            </template>
            <template v-else-if="column.key === 'time'">
              <span class="text-xs">{{ formatDateTime(record.created_at) }}</span>
            </template>
            <template v-else-if="column.key === 'actions'">
              <div class="flex flex-wrap justify-end gap-1">
                <Button
                  v-if="record.status === 'success'"
                  size="small"
                  @click="openBlockRestore(record)"
                >
                  恢复
                </Button>
                <Button size="small" @click="openBlockLog(record)">日志</Button>
                <Popconfirm
                  :title="`删除块级作业记录 #${record.id}？`"
                  :description="`只删除作业台账，已入库的块由内容寻址库共享（删除记录不影响其它作业恢复）。${
                    record.status === 'running' ? '该作业仍在执行：强制删除会中断记录跟踪。' : ''
                  }`"
                  cancel-text="取消"
                  ok-text="删除"
                  @confirm="removeBlockJob(record)"
                >
                  <Button danger size="small">删除</Button>
                </Popconfirm>
              </div>
            </template>
          </template>
        </Table>
      </div>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2 rounded border bg-gray-50 p-3">
      <div>
        <div class="text-sm font-medium">备份记录已统一到「备份记录」页</div>
        <div class="text-xs text-gray-500">
          操作系统备份/恢复的历史记录、产物大小与 SHA256 都在「备份记录」页按类型「操作系统」查看；在记录行点「恢复」可回到本页执行整机恢复（自动选中该记录）。
        </div>
      </div>
      <a class="text-sm text-teal-600" href="/ui/records?type=os">去备份记录查看</a>
    </div>

    <!-- 整机恢复 -->
    <Modal
      v-model:open="restoreOpen"
      :footer="null"
      title="整机系统恢复准备"
      :width="680"
      @cancel="restoreOpen = false"
    >
      <div class="mb-1 text-sm">目标系统根目录</div>
      <Input v-model:value="restoreTarget" />
      <div class="mt-1 mb-2 text-xs text-gray-500">
        先预览校验，确认后恢复到目标目录。Windows 归档会推送到目标机由 tar.exe 解包（目标填 Windows 目录，如 C:\aidbm-restore）。
      </div>
      <pre
        v-if="planText"
        class="mb-2 rounded bg-gray-50 p-2 text-xs whitespace-pre-wrap"
      >{{ planText }}</pre>
      <div class="flex flex-wrap justify-end gap-2">
        <Button @click="previewRestore">预览校验</Button>
        <Button @click="openJobPlan">恢复作业单</Button>
        <Popconfirm
          cancel-text="取消"
          ok-text="确认恢复"
          title="确认恢复到指定目标目录？"
          @confirm="runRestore"
        >
          <Button type="primary">确认恢复</Button>
        </Popconfirm>
      </div>
    </Modal>

    <!-- 恢复作业单 -->
    <Modal
      v-model:open="jobOpen"
      :footer="null"
      title="整机恢复作业单"
      :width="860"
      @cancel="jobOpen = false"
    >
      <template v-if="jobPlan">
        <Alert class="mb-2" type="info">
          <div class="mb-1"><strong>平台自动完成</strong></div>
          <div v-for="(x, i) in jobPlan.platform_scope || []" :key="i">✓ {{ x }}</div>
          <hr class="my-2" />
          <div class="mb-1"><strong>平台不提供</strong></div>
          <div v-for="(x, i) in jobPlan.not_supported || []" :key="i">✗ {{ x }}</div>
        </Alert>
        <table class="mb-3 w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="w-16 py-1 font-normal">步骤</th>
              <th class="py-1 font-normal">内容</th>
              <th class="w-[42%] py-1 font-normal">命令模板</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(s, i) in jobPlan.steps || []" :key="i" class="border-t align-top">
              <td class="py-1.5">{{ Number(i) + 1 }}</td>
              <td class="py-1.5 pr-2">
                <strong>{{ s.title }}</strong>
                <Tag v-if="s.manual" class="ml-1">需人工</Tag>
                <div class="text-xs text-gray-500">{{ s.detail || '' }}</div>
              </td>
              <td class="py-1.5">
                <code class="text-xs">{{ s.command || '在救援介质中按说明执行' }}</code>
              </td>
            </tr>
          </tbody>
        </table>
        <h6 class="mb-1 font-semibold">可执行脚本骨架</h6>
        <pre class="max-h-[260px] overflow-auto rounded bg-gray-50 p-2 text-xs">{{ jobScript }}</pre>
        <div class="mt-2 flex justify-end gap-2">
          <Button @click="copyScript">复制脚本</Button>
          <Button @click="jobOpen = false">关闭</Button>
        </div>
      </template>
    </Modal>

    <!-- 日志 -->
    <Modal
      v-model:open="logOpen"
      :footer="null"
      :title="logTitle"
      :width="860"
      @cancel="logOpen = false"
    >
      <div class="mb-2 text-xs text-gray-500">{{ logMeta }}</div>
      <pre class="max-h-[60vh] overflow-auto rounded bg-gray-50 p-3 text-xs whitespace-pre-wrap">{{
        logText
      }}</pre>
    </Modal>

    <!-- 块级恢复目标目录 -->
    <Modal
      v-model:open="blockRestoreOpen"
      cancel-text="取消"
      ok-text="开始恢复"
      title="块级恢复"
      @ok="doBlockRestore"
    >
      <div class="mb-1 text-sm">恢复到目标目录（留空则恢复到默认恢复目录）</div>
      <Input v-model:value="blockRestoreTarget" />
    </Modal>
  </PageContainer>
</template>
