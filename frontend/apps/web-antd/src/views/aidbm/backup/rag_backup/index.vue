<script lang="ts" setup>
/**
 * /rag_backup 知识库（旧 rag_backup.html + app.js 13270–13537）。
 * embedding 配置指纹、质量基线、恢复前漂移校验、异机目标探测。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  Input,
  Modal,
  Popconfirm,
  Select,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { ragApi, tasksApi, backupApi } from '#/api/aidbm/backup';
import { PageContainer } from '#/components/aidbm';
import { getErrorMessage } from '#/utils/aidbm';

defineOptions({ name: 'AidbmBackupRagPage' });

const FALLBACK_ENGINES = [
  { db_type: 'qdrant', label: 'Qdrant', meta: true, default_port: 6333, doc: 'REST 读取 collection 元数据' },
  { db_type: 'milvus', label: 'Milvus', meta: true, default_port: 19530, doc: 'REST v2 collections/list' },
  { db_type: 'weaviate', label: 'Weaviate', meta: true, default_port: 8080, doc: 'REST /v1/schema' },
  { db_type: 'elasticsearch', label: 'Elasticsearch', meta: true, default_port: 9200, doc: '索引清单' },
  { db_type: 'chroma', label: 'Chroma', meta: false, default_port: 8000, path_based: true, doc: '目录级快照' },
  { db_type: 'pgvector', label: 'PostgreSQL + pgvector', meta: false, default_port: 5432, doc: '库内扩展，需 SQL 核对' },
];

const columns = [
  { key: 'index', title: '#', width: 48 },
  { key: 'kb', title: '知识库' },
  { key: 'tasks', title: '向量任务 / 文档任务' },
  { key: 'engine', title: '向量库 / 异机目标' },
  { key: 'config', title: 'Embedding 配置' },
  { key: 'fingerprint', title: '配置指纹' },
  { key: 'baseline', title: '基线 / 复核' },
  { key: 'actions', title: '操作', align: 'right' as const, width: 420 },
];

const loading = ref(false);
const kbs = ref<any[]>([]);
const engines = ref<any[]>([]);
const tasks = ref<any[]>([]);
const hosts = ref<any[]>([]);

const modalOpen = ref(false);
const saving = ref(false);
const editingId = ref<any>(null);
const kbMsg = ref('');
const engineHint = ref('选择任务后显示库型能力（能否读取索引元数据）');

const form = reactive({
  name: '',
  vector_task_id: '',
  doc_task_id: '',
  embed_model: '',
  embed_version: '',
  embed_dim: '',
  distance_metric: '',
  chunk_size: '',
  chunk_overlap: '',
  chunk_strategy: '',
  top_k: '',
  strict_version: true,
  target_host_sel: '',
  target_host: '',
  target_port: '',
  target_path: '',
});

const engineByType = computed<Record<string, any>>(() => {
  const map: Record<string, any> = {};
  for (const e of engines.value) map[e.db_type] = e;
  return map;
});

const vectorTaskOptions = computed(() => {
  const supported = engines.value.map((e) => e.db_type);
  return [
    { label: '— 无 —', value: '' },
    ...tasks.value
      .filter((t: any) => supported.includes(t.db_type))
      .map((t: any) => ({
        label: `${t.id} · ${t.name || ''} [${t.db_type || ''}]`,
        value: String(t.id),
      })),
  ];
});

const docTaskOptions = computed(() => [
  { label: '— 无 —', value: '' },
  ...tasks.value
    .filter((t: any) => ['file', 'object_storage'].includes(t.db_type))
    .map((t: any) => ({
      label: `${t.id} · ${t.name || ''} [${t.db_type || ''}]`,
      value: String(t.id),
    })),
]);

const hostOptions = computed(() => [
  { label: '— 留空：恢复到源主机 —', value: '' },
  ...hosts.value.map((h: any) => {
    const val = h.host_key || h.hostname || '';
    return {
      label: `${h.name || ''} · ${h.hostname || ''}${h.os_type ? ` [${h.os_type}]` : ''}`,
      value: val,
    };
  }),
]);

async function loadEngines() {
  if (engines.value.length > 0) return;
  try {
    const d: any = await ragApi.engines();
    engines.value = Array.isArray(d?.engines) && d.engines.length > 0 ? d.engines : FALLBACK_ENGINES;
  } catch {
    engines.value = FALLBACK_ENGINES;
  }
}

async function load() {
  loading.value = true;
  try {
    const d: any = await ragApi.kbs();
    kbs.value = Array.isArray(d?.kbs) ? d.kbs : [];
  } catch {
    kbs.value = [];
  } finally {
    loading.value = false;
  }
}

function configText(k: any): string {
  const cfg = k?.config || {};
  return [
    cfg.embed_model,
    cfg.embed_version,
    cfg.embed_dim ? `${cfg.embed_dim}维` : '',
    cfg.distance_metric,
    cfg.chunk_size ? `chunk=${cfg.chunk_size}/${cfg.chunk_overlap || 0}` : '',
  ]
    .filter(Boolean)
    .join(' · ');
}

function updateEngineHint() {
  const t = tasks.value.find((x: any) => String(x.id) === String(form.vector_task_id));
  if (!t) {
    engineHint.value = '选择任务后显示库型能力（能否读取索引元数据）';
    return;
  }
  const e = engineByType.value[t.db_type];
  if (!e) {
    engineHint.value = `库型「${t.db_type}」未纳入向量库清单：仅记录配置，不做元数据探测`;
    return;
  }
  engineHint.value = `${e.label}：${e.meta ? '可直读索引元数据' : '无元数据 API（按快照 / 库内核对）'} · ${e.doc || ''}`;
}

function onVectorTaskChange() {
  updateEngineHint();
}

function onTargetHostPick() {
  if (form.target_host_sel) form.target_host = form.target_host_sel;
}

async function openModal(id?: number) {
  kbMsg.value = '';
  await loadEngines();
  try {
    const d: any = await tasksApi.list({ limit: 500 });
    tasks.value = Array.isArray(d) ? d : [];
  } catch {
    tasks.value = [];
  }
  try {
    const h: any = await backupApi.hosts();
    hosts.value = Array.isArray(h) ? h : [];
  } catch {
    hosts.value = [];
  }
  editingId.value = id ?? null;
  Object.assign(form, {
    name: '',
    vector_task_id: '',
    doc_task_id: '',
    embed_model: '',
    embed_version: '',
    embed_dim: '',
    distance_metric: '',
    chunk_size: '',
    chunk_overlap: '',
    chunk_strategy: '',
    top_k: '',
    strict_version: true,
    target_host_sel: '',
    target_host: '',
    target_port: '',
    target_path: '',
  });
  if (id) {
    try {
      const k: any = await ragApi.kb(id);
      Object.assign(form, {
        name: k.name || '',
        vector_task_id: k.vector_task_id ? String(k.vector_task_id) : '',
        doc_task_id: k.doc_task_id ? String(k.doc_task_id) : '',
        embed_model: k.embed_model || '',
        embed_version: k.embed_version || '',
        embed_dim: k.embed_dim ?? '',
        distance_metric: k.distance_metric || '',
        chunk_size: k.chunk_size ?? '',
        chunk_overlap: k.chunk_overlap ?? '',
        chunk_strategy: k.chunk_strategy || '',
        top_k: k.top_k ?? '',
        strict_version: Boolean(k.strict_version),
        target_host_sel: '',
        target_host: k.target_host || '',
        target_port: k.target_port ?? '',
        target_path: k.target_path || '',
      });
      if (k.target_host) {
        const hit = hosts.value.find(
          (h: any) => [h.host_key, h.hostname].includes(k.target_host),
        );
        if (hit) {
          form.target_host_sel = hit.host_key || hit.hostname || '';
          form.target_host = '';
        }
      }
    } catch {
      return;
    }
  }
  updateEngineHint();
  modalOpen.value = true;
}

async function save() {
  kbMsg.value = '';
  const payload = {
    name: form.name.trim(),
    vector_task_id: form.vector_task_id,
    doc_task_id: form.doc_task_id,
    embed_model: form.embed_model.trim(),
    embed_version: form.embed_version.trim(),
    embed_dim: form.embed_dim,
    distance_metric: form.distance_metric.trim(),
    chunk_size: form.chunk_size,
    chunk_overlap: form.chunk_overlap,
    chunk_strategy: form.chunk_strategy.trim(),
    top_k: form.top_k,
    strict_version: form.strict_version,
    target_host: form.target_host_sel || form.target_host.trim(),
    target_port: form.target_port,
    target_path: form.target_path.trim(),
  };
  const vt = tasks.value.find((x: any) => String(x.id) === String(form.vector_task_id));
  const eng = vt ? engineByType.value[vt.db_type] : undefined;
  if (eng?.path_based && payload.target_host && !payload.target_path) {
    kbMsg.value = `目录型向量库（${eng.label}）的异机恢复需要填写目标目录`;
    return;
  }
  if (!payload.name) {
    kbMsg.value = '请填写知识库名称';
    return;
  }
  saving.value = true;
  try {
    if (editingId.value) await ragApi.update(editingId.value, payload);
    else await ragApi.create(payload);
    message.success('已保存');
    modalOpen.value = false;
    await load();
  } catch (error) {
    kbMsg.value = getErrorMessage(error);
  } finally {
    saving.value = false;
  }
}

async function probe(k: any) {
  try {
    const d: any = await ragApi.probe(k.id);
    const label = d?.engine?.label || d?.db_type || '';
    message.info(
      `${label} 探测到 ${(d?.collections || []).length} 个条目${d?.note ? ` · ${String(d.note).slice(0, 80)}` : ''}`,
    );
  } catch {
    /* 请求层已提示 */
  }
}

async function targetProbe(k: any) {
  try {
    const d: any = await ragApi.targetProbe(k.id);
    const via =
      d?.channel === 'ssh'
        ? 'SSH 本机通道'
        : d?.channel === 'direct'
          ? '平台直连'
          : '未建通道';
    if (d?.reachable === true) {
      message.success(`目标可达（${via}）：${String(d.note || '').slice(0, 120)}`);
    } else if (d?.reachable === false) {
      message.error(`目标不可达（${via}）：${String(d.note || '').slice(0, 140)}`);
    } else {
      message.info(d?.note || '未配置异机目标（按恢复到源主机处理）');
    }
    if (d?.hint) setTimeout(() => message.info(String(d.hint)), 300);
  } catch {
    /* 请求层已提示 */
  }
}

async function makeBaseline(k: any) {
  try {
    await ragApi.baseline(k.id);
    message.success('基线已固化（配置指纹 + 当前元数据）');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function precheck(k: any) {
  try {
    const d: any = await ragApi.precheck(k.id);
    if (d?.ok) message.success('恢复校验通过：配置指纹一致，可继续恢复');
    else message.error(`恢复校验未通过：${d?.reason || '配置漂移'}`);
  } catch (error: any) {
    const reason = error?.response?.data?.reason || error?.response?.data?.error || getErrorMessage(error);
    message.error(`已拦截：${reason}`);
  }
}

async function verify(k: any) {
  try {
    const d: any = await ragApi.verify(k.id);
    if (d?.ok) message.success('质量复核通过（结构/规模与基线一致）');
    else message.warning(`发现 ${(d?.diffs || []).length} 处偏差，详见列表`);
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function remove(k: any) {
  try {
    await ragApi.remove(k.id);
    message.success('已删除');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

onMounted(load);
</script>

<template>
  <PageContainer
    subtitle="向量库不止 Qdrant/Chroma：Qdrant / Milvus / Weaviate / Elasticsearch 可真实读取索引元数据，Chroma（目录型）与 pgvector（库内扩展）如实标注能力边界。本页额外锁定 embedding 模型版本 / 向量维度 / 分块规则，恢复前拦截配置漂移；异机恢复优先走纳管 SSH 通道（零安装、零 Agent）。"
    title="RAG备份"
  >
    <template #extra>
      <Button :loading="loading" @click="load">刷新</Button>
      <Button type="primary" @click="openModal()">新建知识库</Button>
    </template>

    <div class="mb-3 rounded border bg-gray-50 p-3 text-sm text-gray-600">
      <b>怎么备份 RAG：</b>①向量索引任务保住向量库快照；②原始文档任务（文件/对象存储）保住可重建源；
      ③<b>本页锁定 embedding 配置指纹</b>——模型版本/维度/分块任一漂移，恢复后检索结果会变。
      备份前点「固化基线」，恢复前点「恢复校验」，异机场景先点「目标探测」确认通道。
    </div>

    <Table
      :columns="columns"
      :data-source="kbs"
      :loading="loading"
      :locale="{ emptyText: '还没有 RAG 知识库。锁定 embedding 模型版本/维度/分块规则，固化检索质量基线后再恢复' }"
      :pagination="false"
      :row-key="(r: any) => r.id"
      :scroll="kbs.length ? { x: 1280 } : undefined"
      size="middle"
    >
      <template #bodyCell="{ column, record, index }">
        <template v-if="column.key === 'index'">{{ index + 1 }}</template>
        <template v-else-if="column.key === 'kb'">
          <div class="font-medium">{{ record.name }}</div>
          <div v-if="record.strict_version" class="text-xs text-gray-500">严格版本校验</div>
        </template>
        <template v-else-if="column.key === 'tasks'">
          <div class="text-xs">
            向量任务
            {{ (record.vector_task && record.vector_task.name) || record.vector_task_id || '-' }}
          </div>
          <div class="text-xs">文档任务 {{ record.doc_task_id || '-' }}</div>
        </template>
        <template v-else-if="column.key === 'engine'">
          <Tag color="processing">
            {{ record.engine?.label || record.engine?.db_type || '未知库型' }}
          </Tag>
          <div class="text-xs text-gray-500">
            {{ record.engine?.meta ? '可直读索引元数据' : '快照级 / 库内核对' }}
          </div>
          <template v-if="record.target_host">
            <div class="text-xs">
              异机 <b>{{ record.target_host }}{{ record.target_port ? `:${record.target_port}` : '' }}</b>
            </div>
            <div v-if="record.target_path" class="text-xs text-gray-500">{{ record.target_path }}</div>
          </template>
          <div v-else class="text-xs text-gray-500">恢复到源主机</div>
        </template>
        <template v-else-if="column.key === 'config'">
          <span class="text-xs">{{ configText(record) || '未配置' }}</span>
        </template>
        <template v-else-if="column.key === 'fingerprint'">
          <code class="text-xs">{{ String(record.fingerprint || '').slice(0, 14) }}</code>
        </template>
        <template v-else-if="column.key === 'baseline'">
          <template v-if="record.baseline">
            <div class="text-xs">基线 {{ String(record.baseline.built_at || '').slice(0, 16) }}</div>
            <Tag color="success">fp {{ String(record.baseline.fingerprint || '').slice(0, 10) }}</Tag>
          </template>
          <Tag v-else color="processing">未固化基线</Tag>
        </template>
        <template v-else-if="column.key === 'actions'">
          <div class="flex flex-wrap justify-end gap-1">
            <Button size="small" @click="probe(record)">探测</Button>
            <Button size="small" @click="targetProbe(record)">目标探测</Button>
            <Button size="small" @click="makeBaseline(record)">固化基线</Button>
            <Button size="small" @click="precheck(record)">恢复校验</Button>
            <Button size="small" @click="verify(record)">质量复核</Button>
            <Button size="small" @click="openModal(record.id)">编辑</Button>
            <Popconfirm
              cancel-text="取消"
              ok-text="删除"
              title="删除该 RAG 知识库配置？（底层备份任务不受影响）"
              @confirm="remove(record)"
            >
              <Button danger size="small">删除</Button>
            </Popconfirm>
          </div>
        </template>
      </template>
    </Table>

    <Modal
      v-model:open="modalOpen"
      :confirm-loading="saving"
      :title="editingId ? '编辑知识库' : '新建知识库'"
      :width="920"
      cancel-text="取消"
      ok-text="保存"
      @ok="save"
    >
      <div class="mb-2">
        <div class="mb-1 text-sm">知识库名称 <span class="text-red-500">*</span></div>
        <Input v-model:value="form.name" placeholder="如：客服知识库-prod" />
      </div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">向量索引备份任务 <span class="text-red-500">*</span></div>
          <Select
            v-model:value="form.vector_task_id"
            :options="vectorTaskOptions"
            class="w-full"
            show-search
            option-filter-prop="label"
            @change="onVectorTaskChange"
          />
          <div class="mt-1 text-xs text-gray-500">{{ engineHint }}</div>
        </div>
        <div>
          <div class="mb-1 text-sm">原始文档备份任务（文件/对象存储，可选）</div>
          <Select
            v-model:value="form.doc_task_id"
            :options="docTaskOptions"
            class="w-full"
            show-search
            option-filter-prop="label"
          />
        </div>
      </div>
      <div class="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-sm">Embedding 模型</div>
          <Input v-model:value="form.embed_model" placeholder="如 text-embedding-3-large" />
        </div>
        <div>
          <div class="mb-1 text-sm">模型版本</div>
          <Input v-model:value="form.embed_version" placeholder="如 v2 / 2024-01" />
        </div>
        <div>
          <div class="mb-1 text-sm">向量维度</div>
          <Input v-model:value="form.embed_dim" placeholder="1536" />
        </div>
        <div>
          <div class="mb-1 text-sm">距离度量</div>
          <Input v-model:value="form.distance_metric" placeholder="Cosine / Euclid / Dot" />
        </div>
      </div>
      <div class="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-sm">分块大小(chunk_size)</div>
          <Input v-model:value="form.chunk_size" placeholder="512" />
        </div>
        <div>
          <div class="mb-1 text-sm">重叠(overlap)</div>
          <Input v-model:value="form.chunk_overlap" placeholder="64" />
        </div>
        <div>
          <div class="mb-1 text-sm">分块策略</div>
          <Input v-model:value="form.chunk_strategy" placeholder="recursive / fixed" />
        </div>
        <div>
          <div class="mb-1 text-sm">top-k</div>
          <Input v-model:value="form.top_k" placeholder="5" />
        </div>
      </div>
      <div class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-sm">恢复目标主机（异机，留空=源主机）</div>
          <Select
            v-model:value="form.target_host_sel"
            :options="hostOptions"
            class="w-full"
            @change="onTargetHostPick"
          />
        </div>
        <div>
          <div class="mb-1 text-sm">自定义地址（IP 或 user@ip:port）</div>
          <Input v-model:value="form.target_host" placeholder="不选上方主机时填这里" />
        </div>
        <div>
          <div class="mb-1 text-sm">端口</div>
          <Input v-model:value="form.target_port" placeholder="6333" />
        </div>
        <div>
          <div class="mb-1 text-sm">目标目录（目录型）</div>
          <Input v-model:value="form.target_path" placeholder="/data/chroma" />
        </div>
      </div>
      <div class="mt-1 text-xs text-gray-500">
        异机连接<b>优先走纳管 SSH 通道</b>：平台在目标机本机执行探测与恢复，不受「向量库只监听 127.0.0.1」或防火墙限制，目标机无需安装任何 Agent；未纳管时回落到平台直连 IP:端口。Chroma 等目录型库用「目标目录」确认落点。
      </div>
      <div class="mt-2">
        <Checkbox v-model:checked="form.strict_version">
          严格版本校验（配置漂移时拒绝恢复，强烈建议开启）
        </Checkbox>
      </div>
      <div v-if="kbMsg" class="mt-2 text-sm text-red-500">{{ kbMsg }}</div>
    </Modal>
  </PageContainer>
</template>
