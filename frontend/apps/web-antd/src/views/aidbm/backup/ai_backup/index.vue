<script lang="ts" setup>
/**
 * /ai_backup AI 模型备份（旧 ai_backup.html + app.js 13007–13269）。
 * 跨层一致性保护计划：列表/新建/编辑/运行（5s 轮询）/报告/删除；成员任务快速创建。
 */
import { onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { aiApi, tasksApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import { getErrorMessage } from '#/utils/aidbm';

defineOptions({ name: 'AidbmBackupAiPage' });

const AI_LAYERS: Array<[string, string]> = [
  ['weights', '模型权重与检查点'],
  ['dataset', '训练与微调数据集'],
  ['vector_index', '向量索引'],
  ['rdb_metadata', '关系型元数据与对象存储'],
  ['orchestration', '编排与运行时配置'],
  ['lineage', '版本指针与数据血缘'],
  ['agent_state', 'Agent 执行状态与工具配置'],
];
const LAYER_OPTIONS = AI_LAYERS.map(([value, label]) => ({ label, value }));
const AI_LAYER_HINT: Record<string, string> = {
  file: 'weights',
  object_storage: 'dataset',
  qdrant: 'vector_index',
  chroma: 'vector_index',
  mysql: 'rdb_metadata',
  mariadb: 'rdb_metadata',
  postgresql: 'rdb_metadata',
  oracle: 'rdb_metadata',
  dameng: 'rdb_metadata',
  kingbase: 'rdb_metadata',
  opengauss: 'rdb_metadata',
  mssql: 'rdb_metadata',
  redis: 'rdb_metadata',
  mongodb: 'rdb_metadata',
};

const columns = [
  { key: 'index', title: '#', width: 48 },
  { key: 'plan', title: '计划' },
  { key: 'members', title: '成员（层）' },
  { key: 'drift', title: '偏差阈值', width: 100 },
  { key: 'last', title: '上次组恢复点' },
  { key: 'actions', title: '操作', align: 'right' as const, width: 300 },
];

const loading = ref(false);
const plans = ref<any[]>([]);
const tasks = ref<any[]>([]);
const runningId = ref<any>(null);
const pollTimer = ref<null | ReturnType<typeof setInterval>>(null);

const modalOpen = ref(false);
const saving = ref(false);
const editingId = ref<any>(null);
const planMsg = ref('');
const members = ref<Array<{ layer: string; task_id: any }>>([]);
const form = reactive({
  name: '',
  max_drift_sec: 300,
  cron: '',
  remark: '',
  enabled: true,
});

const quick = reactive({ host: '127.0.0.1', name: '', paths: '' });
const quickMsg = ref('');
const showQuick = ref(false);

const reportOpen = ref(false);
const report = ref<any>(null);

const taskOptions = () => {
  const list = Array.isArray(tasks.value) ? tasks.value : [];
  return [
    { label: '请选择备份任务…', value: '' },
    ...list.map((t: any) => ({
      label: `${t.name}（${t.db_display_name || t.db_type}）`,
      value: t.id,
    })),
  ];
};

function stopPoll() {
  if (pollTimer.value) {
    clearInterval(pollTimer.value);
    pollTimer.value = null;
  }
}

async function loadPlans() {
  loading.value = true;
  try {
    const d: any = await aiApi.plans();
    plans.value = Array.isArray(d?.plans) ? d.plans : [];
  } catch {
    plans.value = [];
  } finally {
    loading.value = false;
  }
}

async function loadTasks() {
  try {
    const d: any = await tasksApi.list();
    tasks.value = Array.isArray(d) ? d : [];
  } catch {
    tasks.value = [];
  }
}

async function openCreate() {
  editingId.value = null;
  planMsg.value = '';
  Object.assign(form, {
    name: '',
    max_drift_sec: 300,
    cron: '',
    remark: '',
    enabled: true,
  });
  members.value = [{ layer: 'weights', task_id: '' }];
  await loadTasks();
  modalOpen.value = true;
}

async function openEdit(id: number) {
  planMsg.value = '';
  editingId.value = id;
  try {
    const plan: any = await aiApi.plan(id);
    Object.assign(form, {
      name: plan.name || '',
      max_drift_sec: plan.max_drift_sec ?? 300,
      cron: plan.cron || '',
      remark: plan.remark || '',
      enabled: plan.enabled === undefined ? true : Boolean(plan.enabled),
    });
    members.value = (plan.members || []).map((m: any) => ({
      layer: m.layer || 'weights',
      task_id: m.task_id,
    }));
    if (members.value.length === 0) {
      members.value = [{ layer: 'weights', task_id: '' }];
    }
    await loadTasks();
    modalOpen.value = true;
  } catch {
    /* 请求层已提示 */
  }
}

function addMember() {
  members.value.push({ layer: 'weights', task_id: '' });
}

function removeMember(index: number) {
  members.value.splice(index, 1);
}

function onTaskChange(row: { layer: string; task_id: any }) {
  const task = (tasks.value || []).find(
    (x: any) => String(x.id) === String(row.task_id),
  );
  const hint = task ? AI_LAYER_HINT[task.db_type] : undefined;
  if (hint) row.layer = hint;
}

async function quickCreateAssetTask() {
  quickMsg.value = '';
  const name = quick.name.trim();
  const host = quick.host.trim() || '127.0.0.1';
  const paths = quick.paths
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (!name) {
    quickMsg.value = '请填写任务名称';
    return;
  }
  if (paths.length === 0) {
    quickMsg.value = '请填写至少一个资产路径';
    return;
  }
  if (paths.some((p) => !p.startsWith('/'))) {
    quickMsg.value = '路径须为绝对路径（以 / 开头）';
    return;
  }
  quickMsg.value = '创建中…';
  try {
    const r: any = await tasksApi.create({
      name,
      db_type: 'file',
      host,
      port: 0,
      username: '',
      password: '',
      db_name: paths[0],
      backup_mode: 'logical',
      backup_type: 'full',
      enabled: 1,
      biz_system: 'AI 资产',
      extra_options: { source_paths: paths },
    });
    const newId = r?.id ?? r?.data?.id;
    quickMsg.value = '';
    await loadTasks();
    members.value.push({ layer: 'weights', task_id: newId });
    quick.name = '';
    quick.paths = '';
    message.success('资产备份任务已创建并加入成员');
  } catch (error) {
    quickMsg.value = `创建失败：${getErrorMessage(error)}`;
  }
}

async function savePlan() {
  planMsg.value = '';
  const seen = new Set<any>();
  const validMembers: Array<{ layer: string; task_id: number }> = [];
  let dup = false;
  for (const row of members.value) {
    const tid = Number.parseInt(String(row.task_id), 10) || 0;
    if (!tid) continue;
    if (seen.has(tid)) {
      dup = true;
      continue;
    }
    seen.add(tid);
    validMembers.push({ layer: row.layer || 'weights', task_id: tid });
  }
  const name = form.name.trim();
  if (!name) {
    planMsg.value = '请填写计划名称';
    return;
  }
  if (validMembers.length === 0) {
    planMsg.value = '请至少选择一个成员资产（可先新建资产备份任务）';
    return;
  }
  const payload = {
    name,
    max_drift_sec: Number(form.max_drift_sec) || 300,
    cron: (form.cron || '').trim(),
    remark: (form.remark || '').trim(),
    enabled: form.enabled,
    members: validMembers,
  };
  saving.value = true;
  try {
    if (editingId.value) await aiApi.update(editingId.value, payload);
    else await aiApi.create(payload);
    message.success(dup ? '保护计划已保存（已忽略重复成员）' : '保护计划已保存');
    modalOpen.value = false;
    await loadPlans();
  } catch (error) {
    planMsg.value = getErrorMessage(error);
  } finally {
    saving.value = false;
  }
}

function openReport(r: any) {
  report.value = r;
  reportOpen.value = true;
}

async function runPlan(plan: any) {
  try {
    const r: any = await aiApi.run(plan.id);
    message.info(r?.message || '计划已开始运行（按序驱动成员备份）…');
    runningId.value = plan.id;
    await loadPlans();
    stopPoll();
    let tries = 0;
    pollTimer.value = setInterval(async () => {
      tries += 1;
      try {
        const d: any = await aiApi.plans();
        const p = (d?.plans || []).find((x: any) => x.id === plan.id);
        await loadPlans();
        if (p && !p.running) {
          stopPoll();
          runningId.value = null;
          if (p.last_result) openReport(p.last_result);
          else message.warning('计划运行结束，但未产出组恢复点报告');
        }
      } catch {
        /* 单次轮询失败忽略 */
      }
      if (tries > 120) {
        stopPoll();
        runningId.value = null;
        message.info('计划仍在运行（成员备份较慢），请稍后刷新查看报告');
      }
    }, 5000);
  } catch {
    /* 请求层已提示 */
  }
}

async function removePlan(plan: any) {
  try {
    await aiApi.remove(plan.id);
    message.success('已删除');
    await loadPlans();
  } catch {
    /* 请求层已提示 */
  }
}

onMounted(loadPlans);
onUnmounted(stopPoll);
</script>

<template>
  <PageContainer
    subtitle="面向 AI 工作负载的跨层一致性保护：模型权重/检查点 · 训练数据集 · 向量索引（Qdrant / Chroma）· 关系元数据 · 编排配置 —— 七层状态作为一个恢复单元对待"
    title="AI模型备份"
  >
    <template #extra>
      <Button :loading="loading" @click="loadPlans">刷新</Button>
      <Button type="primary" @click="openCreate">新建保护计划</Button>
    </template>

    <div class="mb-3 rounded border bg-gray-50 p-3 text-sm text-gray-600">
      <b>为什么需要“跨层一致性”：</b>
      向量索引、嵌入模型版本、关系元数据与对象存储若不在同一恢复点，系统会“看似启动、实则输出错误”。
      保护计划把多层资产编入同一恢复单元，一次运行产出<b>组恢复点（epoch）</b>与<b>层间偏差（drift）</b>报告——偏差超过阈值即如实告警。
    </div>

    <Table
      :columns="columns"
      :data-source="plans"
      :loading="loading"
      :locale="{ emptyText: '还没有 AI 保护计划。把模型权重、向量索引、关系元数据等资产编入同一恢复单元——点击「新建保护计划」' }"
      :pagination="false"
      :row-key="(r: any) => r.id"
      size="middle"
    >
      <template #bodyCell="{ column, record, index }">
        <template v-if="column.key === 'index'">{{ index + 1 }}</template>
        <template v-else-if="column.key === 'plan'">
          <div class="font-medium">
            {{ record.name }}
            <Tag v-if="!record.enabled">停用</Tag>
            <Tag v-if="record.running" color="processing">运行中</Tag>
          </div>
          <div v-if="record.cron" class="text-xs text-gray-500">cron {{ record.cron }}</div>
        </template>
        <template v-else-if="column.key === 'members'">
          <span
            v-for="(m, i) in record.members || []"
            :key="i"
            class="mr-1 mb-1 inline-flex items-center rounded border px-1.5 py-0.5 text-xs"
          >
            {{ m.task_name }}
            <span class="ml-1 text-gray-400">· {{ m.layer_cn || m.layer }}</span>
          </span>
          <span v-if="!(record.members || []).length">-</span>
        </template>
        <template v-else-if="column.key === 'drift'">
          {{ record.max_drift_sec }}s
        </template>
        <template v-else-if="column.key === 'last'">
          <template v-if="record.last_result">
            <div class="text-xs">{{ record.last_result.run_at || '' }}</div>
            <Tag :color="record.last_result.ok && record.last_result.drift_ok ? 'success' : 'error'">
              {{ record.last_result.consistency || '' }}
            </Tag>
            <div class="text-xs text-gray-500">
              epoch {{ record.last_result.epoch || '-' }} · 偏差
              {{ record.last_result.drift_sec }}s/{{ record.last_result.max_drift_sec }}s
            </div>
          </template>
          <span v-else class="text-gray-400">未运行</span>
        </template>
        <template v-else-if="column.key === 'actions'">
          <div class="flex flex-wrap justify-end gap-1">
            <Button
              :disabled="Boolean(record.running) || runningId === record.id"
              size="small"
              @click="runPlan(record)"
            >
              {{ record.running || runningId === record.id ? '运行中…' : '运行' }}
            </Button>
            <Button v-if="record.last_result" size="small" @click="openReport(record.last_result)">
              报告
            </Button>
            <Button size="small" @click="openEdit(record.id)">编辑</Button>
            <Popconfirm
              cancel-text="取消"
              ok-text="删除"
              title="删除该保护计划？（成员备份任务不受影响）"
              @confirm="removePlan(record)"
            >
              <Button danger size="small">删除</Button>
            </Popconfirm>
          </div>
        </template>
      </template>
    </Table>

    <!-- 新建/编辑计划 -->
    <Modal
      v-model:open="modalOpen"
      :confirm-loading="saving"
      :title="editingId ? '编辑保护计划' : '新建保护计划'"
      :width="900"
      cancel-text="取消"
      ok-text="保存"
      @ok="savePlan"
    >
      <div class="mb-2">
        <div class="mb-1 text-sm">计划名称 <span class="text-red-500">*</span></div>
        <Input v-model:value="form.name" placeholder="如：RAG 知识库生产保护（索引+元数据+文档）" />
      </div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
        <div>
          <div class="mb-1 text-sm">层间偏差阈值（秒）</div>
          <InputNumber v-model:value="form.max_drift_sec" :min="0" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">周期执行 cron（可选，空=手动）</div>
          <Input v-model:value="form.cron" placeholder="如 0 3 * * *" />
        </div>
        <div>
          <div class="mb-1 text-sm">备注</div>
          <Input v-model:value="form.remark" />
        </div>
      </div>
      <div class="mt-2">
        <Checkbox v-model:checked="form.enabled">
          启用（停用后仅保留配置，不参与 cron 周期执行）
        </Checkbox>
      </div>

      <div class="mt-3 mb-1 text-sm">成员资产（把多层资产编入同一恢复单元）</div>
      <table class="mb-1 w-full text-sm">
        <thead>
          <tr class="text-left text-gray-500">
            <th class="w-[44%] py-1 font-normal">备份任务</th>
            <th class="w-[34%] py-1 font-normal">所属状态层</th>
            <th class="py-1"></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(row, idx) in members" :key="idx">
            <td class="py-1 pr-2">
              <Select
                v-model:value="row.task_id"
                :options="taskOptions()"
                class="w-full"
                show-search
                option-filter-prop="label"
                @change="onTaskChange(row)"
              />
            </td>
            <td class="py-1 pr-2">
              <Select v-model:value="row.layer" :options="LAYER_OPTIONS" class="w-full" />
            </td>
            <td class="py-1">
              <Button danger size="small" @click="removeMember(idx)">删</Button>
            </td>
          </tr>
        </tbody>
      </table>
      <div class="mt-1 flex flex-wrap gap-2">
        <Button size="small" @click="addMember">添加成员</Button>
        <Button size="small" @click="showQuick = !showQuick">新建资产备份任务</Button>
      </div>
      <div v-if="!(tasks || []).length" class="mt-2 rounded bg-yellow-50 p-2 text-xs text-yellow-700">
        平台还没有任何备份任务。AI 资产（模型权重目录、训练数据集、配置清单）可直接在这里建一个文件类备份任务（填写下方名称与路径）；数据库 / 向量库资产请先到「数据库备份」创建任务，再回来编组。
      </div>
      <div v-if="showQuick" class="mt-2 rounded border bg-gray-50 p-3">
        <div class="mb-2 text-sm font-medium">新建资产备份任务（文件类）</div>
        <div class="grid grid-cols-1 gap-2 md:grid-cols-3">
          <div>
            <div class="mb-1 text-xs text-gray-500">任务名称</div>
            <Input v-model:value="quick.name" placeholder="如：Qwen2.5-7B 权重" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">所在主机</div>
            <Input v-model:value="quick.host" placeholder="本机填 127.0.0.1" />
          </div>
          <div>
            <div class="mb-1 text-xs text-gray-500">资产路径（逗号或换行分隔，须为绝对路径）</div>
            <Input v-model:value="quick.paths" placeholder="/data/models/qwen2.5-7b, /data/lora" />
          </div>
        </div>
        <div class="mt-2 flex items-center gap-2">
          <Button size="small" type="primary" @click="quickCreateAssetTask">创建并加入成员</Button>
          <span class="text-xs text-gray-500">创建的是「文件备份」任务；远程主机需在任务高级选项里配置 SSH 凭据。</span>
        </div>
        <div v-if="quickMsg" class="mt-1 text-xs text-red-500">{{ quickMsg }}</div>
      </div>
      <div class="mt-2 text-xs text-gray-500">
        层次建议：模型权重/LoRA → <b>模型权重与检查点</b>；语料/标注 → <b>训练数据集</b>；
        Qdrant/Chroma 任务 → <b>向量索引</b>；用户/会话/审计库 → <b>关系型元数据</b>；
        K8s 清单/推理配置 → <b>编排与运行时配置</b>；DVC 指针/实验 run → <b>版本指针与血缘</b>。
      </div>
      <div v-if="planMsg" class="mt-2 text-sm text-red-500">{{ planMsg }}</div>
    </Modal>

    <!-- 组恢复点报告 -->
    <Modal
      v-model:open="reportOpen"
      :footer="null"
      :width="900"
      title="组恢复点报告"
      @cancel="reportOpen = false"
    >
      <template v-if="report">
        <div class="mb-2 flex flex-wrap items-center gap-2">
          <Tag :color="report.ok && report.drift_ok ? 'success' : 'error'">
            {{ report.ok && report.drift_ok ? '跨层一致' : report.consistency || '存在偏差' }}
          </Tag>
          <span class="text-xs text-gray-500">
            运行于 {{ report.run_at || '' }} · 耗时 {{ report.duration_sec }}s
          </span>
        </div>
        <div
          class="mb-2 rounded p-2 text-sm"
          :class="report.drift_ok ? 'bg-green-50 text-green-700' : 'bg-yellow-50 text-yellow-700'"
        >
          组恢复点 epoch：<b>{{ report.epoch || '无成功成员' }}</b> · 层间偏差
          <b>{{ report.drift_sec }}s</b> / 阈值 {{ report.max_drift_sec }}s
          <template v-if="!(report.ok && report.drift_ok)">
            ——偏差超过阈值时，各层单独可恢复但合在一起可能状态不一致，请检查未对齐的成员或收紧备份窗口
          </template>
        </div>
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 font-normal">任务</th>
              <th class="py-1 font-normal">层</th>
              <th class="py-1 font-normal">状态</th>
              <th class="py-1 font-normal">恢复点</th>
              <th class="py-1 font-normal">说明</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(m, mi) in report.members || []" :key="mi" class="border-t">
              <td class="py-1.5 pr-2">{{ m.task_name }}</td>
              <td class="py-1.5 pr-2">{{ m.layer_cn || m.layer || '' }}</td>
              <td class="py-1.5 pr-2">
                <Tag :color="m.status === 'success' ? 'success' : 'error'">
                  {{ m.status === 'success' ? '成功' : m.status }}
                </Tag>
              </td>
              <td class="py-1.5 pr-2 text-xs">{{ m.at || '-' }}（记录 {{ m.record_id || '-' }}）</td>
              <td class="py-1.5 text-xs text-gray-500">{{ String(m.message || '').slice(0, 80) }}</td>
            </tr>
          </tbody>
        </table>
      </template>
    </Modal>
  </PageContainer>
</template>
