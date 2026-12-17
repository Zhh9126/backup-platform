<script lang="ts" setup>
/**
 * /container 容器集群（旧 container.html + container.js）。
 * 任务列表 + KPI + 新建/编辑弹窗 + 恢复点产物明细；记录表已收敛到 /records?type=container，
 * 保留 ?record=<id> 深链打开产物明细。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRoute } from 'vue-router';

import {
  Button,
  Checkbox,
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

import { backupApi, containerApi, recordsApi, tasksApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import { formatDateTime, getErrorMessage } from '#/utils/aidbm';

defineOptions({ name: 'AidbmBackupContainerPage' });

const route = useRoute();

const TYPE_LABEL: Record<string, string> = { docker: 'Docker', k8s: 'Kubernetes' };

const columns = [
  { key: 'index', title: '#', width: 48 },
  { key: 'task', title: '任务' },
  { key: 'type', title: '类型', width: 100 },
  { key: 'host', title: '目标主机' },
  { key: 'obj', title: '备份对象' },
  { key: 'sched', title: '调度' },
  { key: 'status', title: '最近状态', width: 120 },
  { key: 'last', title: '最近成功', width: 170 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 240 },
];

const loading = ref(false);
const tasks = ref<any[]>([]);
const records = ref<any[]>([]);
const hosts = ref<any[]>([]);
const currentPage = ref(1);

const modalOpen = ref(false);
const saving = ref(false);
const editingId = ref<any>(null);

const form = reactive({
  name: '',
  biz: '',
  type: 'docker',
  hostSel: '',
  host: '',
  port: 22 as any,
  user: 'root',
  pass: '',
  obj: '',
  sched: 'interval',
  interval: 1440 as any,
  cron: '',
  retention: 30 as any,
  enabled: true,
  saveImage: true,
  stopFirst: false,
  pvcData: true,
  kubeconfig: '',
});

const manifestOpen = ref(false);
const manifestLoading = ref(false);
const manifestError = ref('');
const manifestData = ref<any>(null);

const kpi = computed(() => {
  const list = records.value || [];
  const ok = list.filter((r: any) => r.status === 'success').length;
  const failed = list.filter((r: any) => r.status === 'failed').length;
  const last = list.find((r: any) => r.status === 'success');
  return {
    total: tasks.value.length,
    enabled: tasks.value.filter((t: any) => Number(t.enabled) === 1).length,
    records: list.length,
    ok,
    failed,
    lastSuccess: last ? formatDateTime(last.started_at) : '-',
  };
});

const hostOptions = computed(() => [
  { label: '手工填写连接地址', value: '' },
  ...hosts.value.map((h: any) => ({
    label: `${h.name}（${h.host_key || ''}）`,
    value: String(h.id),
  })),
]);

const objHint = computed(() =>
  form.type === 'docker'
    ? '容器名，逗号分隔；留空 = 该宿主机上全部运行中的容器'
    : '命名空间，逗号分隔；留空 = 无法确定目标，请显式填写',
);

function extraOf(t: any): Record<string, any> {
  const eo = t?.extra_options;
  if (typeof eo === 'string') {
    try {
      return JSON.parse(eo) || {};
    } catch {
      return {};
    }
  }
  return eo && typeof eo === 'object' ? eo : {};
}

function scheduleText(t: any): string {
  if ((t.schedule_type || '') === 'cron') return `cron: ${t.cron_expr || '-'}`;
  if ((t.schedule_type || '') === 'manual') return '仅手动';
  return `每 ${t.interval_minutes || '-'} 分钟`;
}

function onHostSelect() {
  const h = hosts.value.find((x: any) => String(x.id) === form.hostSel);
  if (!h) return;
  const hk = String(h.host_key || '');
  const m = hk.match(/@([^:]+)(?::(\d+))?/);
  if (m) {
    form.host = m[1] || '';
    form.port = Number(m[2] || 22);
  }
  const user = hk.split('@')[0];
  if (user) form.user = user;
}

async function loadAll() {
  loading.value = true;
  try {
    const [t, r, h] = await Promise.allSettled([
      tasksApi.list({ db_type: 'docker,k8s' }),
      recordsApi.list({ db_type: 'docker,k8s', limit: 200 }),
      backupApi.hosts(),
    ]);
    tasks.value = t.status === 'fulfilled' && Array.isArray(t.value) ? t.value : [];
    if (r.status === 'fulfilled') {
      const rv: any = r.value;
      records.value = Array.isArray(rv) ? rv : rv?.items || rv?.data || [];
    } else {
      records.value = [];
    }
    hosts.value = h.status === 'fulfilled' && Array.isArray(h.value) ? h.value : [];
  } finally {
    loading.value = false;
  }
}

function onTableChange(p: any) {
  currentPage.value = p?.current || 1;
}

function resetForm() {
  Object.assign(form, {
    name: '',
    biz: '',
    type: 'docker',
    hostSel: '',
    host: '',
    port: 22,
    user: 'root',
    pass: '',
    obj: '',
    sched: 'interval',
    interval: 1440,
    cron: '',
    retention: 30,
    enabled: true,
    saveImage: true,
    stopFirst: false,
    pvcData: true,
    kubeconfig: '',
  });
}

function openCreate() {
  editingId.value = null;
  resetForm();
  modalOpen.value = true;
}

function openEdit(task: any) {
  const eo = extraOf(task);
  editingId.value = task.id;
  Object.assign(form, {
    name: task.name || '',
    biz: task.biz_system || '',
    type: task.db_type || 'docker',
    hostSel: eo.ssh_host_id ? String(eo.ssh_host_id) : '',
    host: task.host || '',
    port: task.port || 22,
    user: task.username || 'root',
    pass: '',
    obj: task.db_name || '',
    sched: task.schedule_type || 'interval',
    interval: task.interval_minutes || 1440,
    cron: task.cron_expr || '',
    retention: task.retention_days || 30,
    enabled: Number(task.enabled) === 1,
    saveImage: eo.docker_save_image === undefined ? true : Boolean(eo.docker_save_image),
    stopFirst: Boolean(eo.docker_stop_during_backup),
    pvcData: eo.k8s_pvc_data === undefined ? true : Boolean(eo.k8s_pvc_data),
    kubeconfig: eo.k8s_kubeconfig || '',
  });
  modalOpen.value = true;
}

function collectBody() {
  const type = form.type;
  const eo: Record<string, any> = {};
  if (type === 'docker') {
    eo.docker_save_image = form.saveImage;
    eo.docker_stop_during_backup = form.stopFirst;
  } else {
    eo.k8s_pvc_data = form.pvcData;
    if (form.kubeconfig.trim()) eo.k8s_kubeconfig = form.kubeconfig.trim();
  }
  if (form.hostSel) eo.ssh_host_id = Number(form.hostSel);
  const sched = form.sched;
  const body: Record<string, any> = {
    name: form.name.trim(),
    biz_system: form.biz.trim(),
    db_type: type,
    backup_type: 'full',
    backup_mode: type,
    host: form.host.trim(),
    port: Number(form.port || 22),
    username: form.user.trim(),
    db_name: form.obj.trim(),
    schedule_type: sched,
    enabled: form.enabled ? 1 : 0,
    retention_days: Number(form.retention || 0),
    extra_options: eo,
  };
  if (sched === 'interval') body.interval_minutes = Number(form.interval || 1440);
  if (sched === 'cron') body.cron_expr = form.cron.trim();
  if (form.pass) body.password = form.pass;
  else if (!editingId.value) body.password = '';
  return body;
}

async function save() {
  const body = collectBody();
  if (!body.name) {
    message.warning('任务名称必填');
    return;
  }
  if (!body.biz_system) {
    message.warning('业务系统必填');
    return;
  }
  if (!body.host && !form.hostSel) {
    message.warning('请填写主机地址或选择纳管主机');
    return;
  }
  saving.value = true;
  try {
    if (editingId.value) await tasksApi.update(editingId.value, body);
    else await tasksApi.create(body);
    message.success('已保存');
    modalOpen.value = false;
    await loadAll();
  } catch {
    /* 请求层已提示，保留输入 */
  } finally {
    saving.value = false;
  }
}

async function runTask(task: any) {
  try {
    const r: any = await tasksApi.run(task.id, { async: true });
    message.success(`已触发备份${r?.message ? `：${r.message}` : ''}`);
    setTimeout(loadAll, 3000);
  } catch {
    /* 请求层已提示 */
  }
}

async function removeTask(task: any) {
  try {
    await tasksApi.remove(task.id);
    message.success('已删除');
    await loadAll();
  } catch {
    /* 请求层已提示 */
  }
}

async function openManifest(recordId: number | string) {
  manifestOpen.value = true;
  manifestLoading.value = true;
  manifestData.value = null;
  manifestError.value = '';
  try {
    manifestData.value = await containerApi.manifest(recordId);
  } catch (error) {
    manifestError.value = getErrorMessage(error);
  } finally {
    manifestLoading.value = false;
  }
}

onMounted(async () => {
  await loadAll();
  const want = Number(new URLSearchParams(window.location.search).get('record') || 0);
  const queryRecord = Number((route.query.record as string) || 0);
  const rid = want || queryRecord;
  if (rid) await openManifest(rid);
});
</script>

<template>
  <PageContainer
    subtitle="Docker 容器（镜像 + 运行配置 + 命名卷）/ Kubernetes 命名空间（资源对象 + PVC 数据）· 宿主机与管理节点零安装"
    title="容器/K8s备份"
  >
    <template #extra>
      <Button :loading="loading" @click="loadAll">刷新</Button>
      <Button type="primary" @click="openCreate">新建任务</Button>
    </template>

    <div class="mb-3 grid grid-cols-2 gap-2 md:grid-cols-5">
      <div class="rounded border p-2 text-center">
        <div class="text-xs text-gray-500">保护任务</div>
        <div class="text-lg font-semibold">{{ kpi.total }}</div>
      </div>
      <div class="rounded border p-2 text-center">
        <div class="text-xs text-gray-500">已启用</div>
        <div class="text-lg font-semibold">{{ kpi.enabled }}</div>
      </div>
      <div class="rounded border p-2 text-center">
        <div class="text-xs text-gray-500">恢复点</div>
        <div class="text-lg font-semibold">{{ kpi.records }}</div>
      </div>
      <div class="rounded border p-2 text-center">
        <div class="text-xs text-gray-500">成功 / 失败</div>
        <div class="text-lg font-semibold">{{ kpi.ok }} / {{ kpi.failed }}</div>
      </div>
      <div class="rounded border p-2 text-center">
        <div class="text-xs text-gray-500">最近成功</div>
        <div class="text-sm font-semibold">{{ kpi.lastSuccess }}</div>
      </div>
    </div>

    <div class="mb-3 rounded border bg-gray-50 p-2 text-xs text-gray-600">
      容器化负载走 SSH / Agent 通道在宿主机执行 docker、在管理节点执行 kubectl，目标端零安装；卷与 PVC 数据为文件级拷贝，需要强一致请在任务里开启「备份期间停容器」；容器化负载没有通用块级增量，增量/差异会如实回退为全量。
    </div>

    <div class="mb-2 flex items-center justify-between">
      <span class="text-sm font-medium">保护任务</span>
      <span class="text-xs text-gray-500">{{ tasks.length }} 个任务</span>
    </div>
    <Table
      :columns="columns"
      :data-source="tasks"
      :loading="loading"
      :locale="{ emptyText: '暂无容器化负载任务，点右上角「新建任务」开始' }"
      :pagination="{
        current: currentPage,
        pageSize: 10,
        showSizeChanger: false,
        showTotal: (t: number) => `共 ${t} 条`,
      }"
      :row-key="(r: any) => r.id"
      :scroll="tasks.length ? { x: 1100 } : undefined"
      size="middle"
      @change="onTableChange"
    >
      <template #bodyCell="{ column, record, index }">
        <template v-if="column.key === 'index'">{{ (currentPage - 1) * 10 + index + 1 }}</template>
        <template v-else-if="column.key === 'task'">
          <div class="font-medium">{{ record.name }}</div>
          <div class="text-xs text-gray-500">{{ record.biz_label || '-' }}</div>
        </template>
        <template v-else-if="column.key === 'type'">
          <Tag>{{ TYPE_LABEL[record.db_type] || record.db_type }}</Tag>
        </template>
        <template v-else-if="column.key === 'host'">
          <code class="text-xs">{{ record.host || '-' }}:{{ record.port || '-' }}</code>
        </template>
        <template v-else-if="column.key === 'obj'">
          {{ record.db_name || '全部运行中容器' }}
        </template>
        <template v-else-if="column.key === 'sched'">
          <span class="text-xs">{{ scheduleText(record) }}</span>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag v-if="Number(record.enabled) !== 1">已停用</Tag>
          <Tag
            v-else
            :color="
              record.last_status === 'success'
                ? 'success'
                : record.last_status === 'failed'
                  ? 'error'
                  : record.last_status === 'running'
                    ? 'processing'
                    : 'default'
            "
          >
            {{
              record.last_status === 'success'
                ? '成功'
                : record.last_status === 'failed'
                  ? '失败'
                  : record.last_status === 'running'
                    ? '执行中'
                    : '未执行'
            }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'last'">
          <span class="text-xs">{{ formatDateTime(record.last_success_at) }}</span>
        </template>
        <template v-else-if="column.key === 'actions'">
          <div class="flex flex-wrap justify-end gap-1">
            <Button
              :disabled="Boolean(record._running) || record.last_status === 'running'"
              size="small"
              type="primary"
              @click="runTask(record)"
            >
              立即备份
            </Button>
            <Button size="small" @click="openEdit(record)">编辑</Button>
            <Popconfirm
              cancel-text="取消"
              ok-text="删除"
              title="确认删除该备份任务？其备份记录会一并删除。"
              @confirm="removeTask(record)"
            >
              <Button danger size="small">删除</Button>
            </Popconfirm>
          </div>
        </template>
      </template>
    </Table>

    <div class="mt-4 flex flex-wrap items-center justify-between gap-2 rounded border bg-gray-50 p-3">
      <div>
        <div class="text-sm font-medium">恢复点已统一到「备份记录」页</div>
        <div class="text-xs text-gray-500">
          容器集群的历史恢复点（产物大小/状态/下载/恢复）都在「备份记录」页按类型「容器集群」查看。
        </div>
      </div>
      <a class="text-sm text-teal-600" href="/ui/records?type=container">去备份记录查看</a>
    </div>

    <Modal
      v-model:open="modalOpen"
      :confirm-loading="saving"
      :title="editingId ? '编辑容器备份任务' : '新建容器备份任务'"
      :width="860"
      cancel-text="取消"
      ok-text="保存"
      @ok="save"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">任务名称</div>
          <Input v-model:value="form.name" placeholder="例如：生产容器每日备份" />
        </div>
        <div>
          <div class="mb-1 text-sm">业务系统</div>
          <Input v-model:value="form.biz" placeholder="例如：订单系统" />
        </div>
        <div>
          <div class="mb-1 text-sm">负载类型</div>
          <Select
            v-model:value="form.type"
            :options="[
              { label: 'Docker 容器', value: 'docker' },
              { label: 'Kubernetes 命名空间', value: 'k8s' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">SSH 主机（纳管）</div>
          <Select
            v-model:value="form.hostSel"
            :options="hostOptions"
            class="w-full"
            @change="onHostSelect"
          />
          <div class="mt-1 text-xs text-gray-500">
            Docker：填宿主机；K8s：填管理节点。选「已纳管主机」则复用其 SSH 凭据。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">主机地址</div>
          <Input v-model:value="form.host" placeholder="127.0.0.1" />
        </div>
        <div class="grid grid-cols-3 gap-2">
          <div>
            <div class="mb-1 text-sm">SSH 端口</div>
            <InputNumber v-model:value="form.port" :min="1" :max="65535" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">SSH 用户</div>
            <Input v-model:value="form.user" />
          </div>
          <div>
            <div class="mb-1 text-sm">SSH 密码</div>
            <InputPassword v-model:value="form.pass" placeholder="留空表示不修改" />
          </div>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">备份对象（容器名 / 命名空间，逗号分隔）</div>
          <Input
            v-model:value="form.obj"
            :placeholder="form.type === 'docker' ? '例如：nginx,redis' : '例如：default,prod'"
          />
          <div class="mt-1 text-xs text-gray-500">{{ objHint }}</div>
        </div>
        <div>
          <div class="mb-1 text-sm">调度方式</div>
          <Select
            v-model:value="form.sched"
            :options="[
              { label: '按间隔（分钟）', value: 'interval' },
              { label: '按 Cron 表达式', value: 'cron' },
              { label: '仅手动', value: 'manual' },
            ]"
            class="w-full"
          />
        </div>
        <div class="grid grid-cols-2 gap-2">
          <div>
            <div class="mb-1 text-sm">间隔（分钟）</div>
            <InputNumber v-model:value="form.interval" :min="1" class="w-full" />
          </div>
          <div>
            <div class="mb-1 text-sm">Cron 表达式</div>
            <Input v-model:value="form.cron" placeholder="10 2 * * *" />
          </div>
        </div>
        <div class="grid grid-cols-2 gap-2">
          <div>
            <div class="mb-1 text-sm">保留天数</div>
            <InputNumber v-model:value="form.retention" :min="0" class="w-full" />
          </div>
          <div class="flex items-end pb-1">
            <Checkbox v-model:checked="form.enabled">启用</Checkbox>
          </div>
        </div>
      </div>
      <hr class="my-3" />
      <div class="mb-2 text-sm font-medium">容器化负载选项</div>
      <div class="grid grid-cols-1 gap-2 md:grid-cols-2">
        <Checkbox v-if="form.type === 'docker'" v-model:checked="form.saveImage">
          保存镜像（docker save，恢复时可重建）
        </Checkbox>
        <Checkbox v-if="form.type === 'docker'" v-model:checked="form.stopFirst">
          备份期间停容器（卷数据强一致）
        </Checkbox>
        <Checkbox v-if="form.type === 'k8s'" v-model:checked="form.pvcData">
          打包 PVC 数据（需有 Pod 挂载）
        </Checkbox>
        <div v-if="form.type === 'k8s'">
          <div class="mb-1 text-sm">kubeconfig 路径（留空用默认）</div>
          <Input v-model:value="form.kubeconfig" placeholder="/root/.kube/config" />
        </div>
      </div>
    </Modal>

    <Modal
      v-model:open="manifestOpen"
      :footer="null"
      :width="960"
      title="恢复点明细"
      @cancel="manifestOpen = false"
    >
      <div v-if="manifestLoading" class="py-8 text-center text-gray-500">
        解析产物的 MANIFEST.json 与成员清单…
      </div>
      <div v-else-if="manifestError" class="rounded bg-red-50 p-3 text-sm text-red-600">
        {{ manifestError }}
      </div>
      <template v-else-if="manifestData">
        <table class="mb-3 w-full text-sm">
          <tbody>
            <tr>
              <th class="w-28 py-1 text-left font-normal text-gray-500">类型</th>
              <td>{{ TYPE_LABEL[manifestData.db_type] || manifestData.db_type }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left font-normal text-gray-500">产物</th>
              <td class="break-all">{{ manifestData.path }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left font-normal text-gray-500">产物大小</th>
              <td>{{ manifestData.size_human }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left font-normal text-gray-500">成员数</th>
              <td>
                {{ manifestData.members }}{{ manifestData.members_truncated ? '（已截断）' : '' }}
              </td>
            </tr>
            <tr>
              <th class="py-1 text-left font-normal text-gray-500">清单版本</th>
              <td>{{ manifestData.manifest?.manifest_version || '-' }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left font-normal text-gray-500">创建时间</th>
              <td>{{ manifestData.manifest?.created_at || '-' }}</td>
            </tr>
            <tr>
              <th class="py-1 text-left font-normal text-gray-500">备份对象</th>
              <td>{(manifestData.manifest?.targets || []).join(', ') || '-'}</td>
            </tr>
          </tbody>
        </table>

        <template v-if="manifestData.db_type === 'docker'">
          <h6 class="mb-1 font-semibold">镜像（{{ (manifestData.images || []).length }}）</h6>
          <table class="mb-2 w-full text-sm">
            <thead>
              <tr class="text-left text-gray-500">
                <th class="py-1 font-normal">名称</th>
                <th class="py-1 font-normal">文件数</th>
                <th class="py-1 font-normal">大小</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(x, i) in manifestData.images || []" :key="i" class="border-t">
                <td class="py-1">{{ x.name }}</td>
                <td class="py-1">{{ x.files }}</td>
                <td class="py-1">{{ x.bytes_human }}</td>
              </tr>
              <tr v-if="!(manifestData.images || []).length">
                <td class="py-2 text-gray-400" colspan="3">无</td>
              </tr>
            </tbody>
          </table>
          <h6 class="mb-1 font-semibold">命名卷（{{ (manifestData.volumes || []).length }}）</h6>
          <table class="mb-2 w-full text-sm">
            <thead>
              <tr class="text-left text-gray-500">
                <th class="py-1 font-normal">名称</th>
                <th class="py-1 font-normal">文件数</th>
                <th class="py-1 font-normal">大小</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(x, i) in manifestData.volumes || []" :key="i" class="border-t">
                <td class="py-1">{{ x.name }}</td>
                <td class="py-1">{{ x.files }}</td>
                <td class="py-1">{{ x.bytes_human }}</td>
              </tr>
              <tr v-if="!(manifestData.volumes || []).length">
                <td class="py-2 text-gray-400" colspan="3">无</td>
              </tr>
            </tbody>
          </table>
          <h6 class="mb-1 font-semibold">容器配置（{{ (manifestData.containers || []).length }}）</h6>
          <table class="mb-2 w-full text-sm">
            <thead>
              <tr class="text-left text-gray-500">
                <th class="py-1 font-normal">名称</th>
                <th class="py-1 font-normal">文件数</th>
                <th class="py-1 font-normal">大小</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(x, i) in manifestData.containers || []" :key="i" class="border-t">
                <td class="py-1">{{ x.name }}</td>
                <td class="py-1">{{ x.files }}</td>
                <td class="py-1">{{ x.bytes_human }}</td>
              </tr>
              <tr v-if="!(manifestData.containers || []).length">
                <td class="py-2 text-gray-400" colspan="3">无</td>
              </tr>
            </tbody>
          </table>
          <div class="text-xs text-gray-500">
            一致性：{{ manifestData.manifest?.consistency === 'stopped' ? '停容器拷贝' : '运行中文件级拷贝' }}
            · 保存镜像：{{ manifestData.manifest?.options?.save_image ? '是' : '否' }}
          </div>
          <div v-if="(manifestData.image_refs || []).length" class="text-xs text-gray-500">
            镜像引用：{{ manifestData.image_refs.join(', ') }}
          </div>
        </template>
        <template v-else>
          <h6 class="mb-1 font-semibold">命名空间（{{ (manifestData.namespaces || []).length }}）</h6>
          <div class="mb-2 flex flex-wrap gap-2 text-sm">
            <Tag v-for="(x, i) in manifestData.namespaces || []" :key="i">{{ x.name }}</Tag>
            <span v-if="!(manifestData.namespaces || []).length" class="text-gray-400">无</span>
          </div>
          <h6 class="mb-1 font-semibold">PVC 数据（{{ (manifestData.pvc_details || []).length }}）</h6>
          <table class="mb-2 w-full text-sm">
            <thead>
              <tr class="text-left text-gray-500">
                <th class="py-1 font-normal">命名空间</th>
                <th class="py-1 font-normal">名称</th>
                <th class="py-1 font-normal">文件数</th>
                <th class="py-1 font-normal">大小</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(x, i) in manifestData.pvc_details || []" :key="i" class="border-t">
                <td class="py-1">{{ x.namespace }}</td>
                <td class="py-1">{{ x.name }}</td>
                <td class="py-1">{{ x.files }}</td>
                <td class="py-1">{{ x.bytes_human }}</td>
              </tr>
              <tr v-if="!(manifestData.pvc_details || []).length">
                <td class="py-2 text-gray-400" colspan="4">无</td>
              </tr>
            </tbody>
          </table>
          <template v-if="(manifestData.skipped || []).length">
            <h6 class="mb-1 font-semibold">未打包的 PVC（需有 Pod 挂载）</h6>
            <pre class="max-h-[200px] overflow-auto rounded bg-gray-50 p-2 text-xs">{{
              (manifestData.skipped || []).join('\n')
            }}</pre>
          </template>
        </template>
      </template>
    </Modal>
  </PageContainer>
</template>
