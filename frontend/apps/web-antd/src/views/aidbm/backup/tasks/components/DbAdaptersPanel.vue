<script lang="ts" setup>
/**
 * 数据库类型（可插拔适配器）面板（旧 _db_adapters_panel.html）。
 * 列表 / 新增 / 编辑 / 启停 / 删除 / 模板目录（批量导入 / 套用）/ 渲染预览 / 测试。
 * 由 /tasks 页「数据库类型」标签页首次显示时才挂载即加载数据。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Button,
  Checkbox,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Table,
  TabPane,
  Tabs,
  Tag,
  Textarea,
  message,
} from 'ant-design-vue';

import { dbAdaptersApi } from '#/api/aidbm/backup';
import { getErrorMessage } from '#/utils/aidbm';

defineOptions({ name: 'AidbmDbAdaptersPanel' });

const loading = ref(false);
const rows = ref<any[]>([]);
const placeholderKey = '{{KEY}}';

const columns = [
  { key: 'db_type', title: 'db_type', width: 150 },
  { key: 'name', title: '显示名称' },
  { key: 'category', title: '分类', width: 100 },
  { key: 'port', title: '默认端口', width: 90 },
  { key: 'caps', title: '能力', width: 230 },
  { key: 'source', title: '来源', width: 90 },
  { key: 'status', title: '状态', width: 80 },
  { key: 'using', title: '引用', width: 70 },
  { key: 'actions', title: '操作', align: 'right' as const, width: 260 },
];

const editorOpen = ref(false);
const editorTab = ref('basic');
const editingId = ref<any>(null);
const saving = ref(false);
const editorMsg = ref('');
const previewText = ref('');
const previewWarnings = ref<string[]>([]);

const f = reactive({
  db_type: '',
  display_name: '',
  default_port: null as any,
  category: 'custom',
  icon: 'bi-box-seam',
  description: '',
  enabled: true,
  skip_client_check: false,
  client_tools: '',
  supports_incremental: false,
  supports_full_instance: false,
  supports_sync: false,
  backup_modes: 'logical',
  script_backup_full: '',
  script_backup_incremental: '',
  script_backup_full_instance: '',
  script_restore: '',
  script_verify: '',
  script_list_dbs: '',
  script_test_conn: '',
  artifact_dir: '',
  timeout_sec: 7200 as any,
  params: '{}',
});

// 模板目录
const tplOpen = ref(false);
const tplLoading = ref(false);
const tplGroups = ref<any[]>([]);
const tplSearch = ref('');
const tplSelected = ref<string[]>([]);

// 测试
const testOpen = ref(false);
const testId = ref<any>(null);
const testHostId = ref<any>(null);
const testRunning = ref(false);
const testResult = ref<any>(null);

const filteredTemplates = computed(() => {
  const kw = (tplSearch.value || '').trim().toLowerCase();
  return tplGroups.value
    .map((g: any) => ({
      group: g.group,
      label: g.label,
      templates: (g.templates || []).filter(
        (t: any) =>
          !kw ||
          `${t.label || ''}${t.key || ''}${t.description || ''}${t.db_type_hint || ''}`
            .toLowerCase()
            .includes(kw),
      ),
    }))
    .filter((g: any) => g.templates.length > 0);
});
const tplCount = computed(() =>
  filteredTemplates.value.reduce((s: number, g: any) => s + g.templates.length, 0),
);

async function load() {
  loading.value = true;
  try {
    const d: any = await dbAdaptersApi.list();
    rows.value = Array.isArray(d?.adapters) ? d.adapters : [];
  } catch {
    rows.value = [];
  } finally {
    loading.value = false;
  }
}

function resetForm() {
  Object.assign(f, {
    db_type: '',
    display_name: '',
    default_port: null,
    category: 'custom',
    icon: 'bi-box-seam',
    description: '',
    enabled: true,
    skip_client_check: false,
    client_tools: '',
    supports_incremental: false,
    supports_full_instance: false,
    supports_sync: false,
    backup_modes: 'logical',
    script_backup_full: '',
    script_backup_incremental: '',
    script_backup_full_instance: '',
    script_restore: '',
    script_verify: '',
    script_list_dbs: '',
    script_test_conn: '',
    artifact_dir: '',
    timeout_sec: 7200,
    params: '{}',
  });
}

function fillFrom(a: any, fromTemplate = false) {
  resetForm();
  editingId.value = fromTemplate ? null : a?.id || null;
  Object.assign(f, {
    db_type: fromTemplate ? '' : a?.db_type || '',
    display_name: a?.display_name || '',
    default_port: a?.default_port || null,
    category: a?.category || 'custom',
    icon: a?.icon || 'bi-box-seam',
    description: a?.description || '',
    enabled: a ? Boolean(a.enabled) : true,
    skip_client_check: Boolean(a?.skip_client_check),
    client_tools: (a?.client_tools || []).join(','),
    supports_incremental: Boolean(a?.supports_incremental),
    supports_full_instance: Boolean(a?.supports_full_instance),
    supports_sync: Boolean(a?.supports_sync),
    backup_modes: (a?.backup_modes || ['logical']).join(','),
    script_backup_full: a?.script_backup_full || '',
    script_backup_incremental: a?.script_backup_incremental || '',
    script_backup_full_instance: a?.script_backup_full_instance || '',
    script_restore: a?.script_restore || '',
    script_verify: a?.script_verify || '',
    script_list_dbs: a?.script_list_dbs || '',
    script_test_conn: a?.script_test_conn || '',
    artifact_dir: a?.artifact_dir || '',
    timeout_sec: a?.timeout_sec || 7200,
    params: JSON.stringify(a?.params || {}, null, 2),
  });
  previewText.value = '';
  previewWarnings.value = [];
  editorMsg.value = '';
  editorTab.value = 'basic';
}

function openCreate() {
  fillFrom(null);
  editorOpen.value = true;
}

function openEdit(a: any) {
  fillFrom(a);
  editorOpen.value = true;
}

function openFromTemplate(t: any) {
  fillFrom(
    {
      display_name: t.display_name || t.label || '',
      default_port: t.default_port || null,
      category: t.category || 'custom',
      icon: t.icon || 'bi-box-seam',
      description: t.description || '',
      enabled: 1,
      backup_modes: t.backup_modes || ['logical'],
      supports_incremental: t.supports_incremental ? 1 : 0,
      supports_full_instance: t.supports_full_instance ? 1 : 0,
      supports_sync: t.supports_sync ? 1 : 0,
      client_tools: t.client_tools || [],
      script_backup_full: t.script_backup_full || '',
      script_restore: t.script_restore || '',
      script_test_conn: t.script_test_conn || '',
      script_list_dbs: t.script_list_dbs || '',
      params: t.params_hint || {},
    },
    true,
  );
  editorOpen.value = true;
  tplOpen.value = false;
}

function parseParams(): Record<string, any> {
  try {
    return JSON.parse(f.params || '{}') || {};
  } catch {
    return {};
  }
}

function collect() {
  return {
    db_type: (f.db_type || '').trim(),
    display_name: (f.display_name || '').trim(),
    category: f.category,
    default_port: f.default_port ? Number(f.default_port) : null,
    icon: f.icon || 'bi-box-seam',
    description: f.description || '',
    enabled: f.enabled ? 1 : 0,
    skip_client_check: f.skip_client_check ? 1 : 0,
    client_tools: (f.client_tools || '')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
    supports_incremental: f.supports_incremental ? 1 : 0,
    supports_full_instance: f.supports_full_instance ? 1 : 0,
    supports_sync: f.supports_sync ? 1 : 0,
    backup_modes: (f.backup_modes || 'logical')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
    script_backup_full: f.script_backup_full || '',
    script_backup_incremental: f.script_backup_incremental || '',
    script_backup_full_instance: f.script_backup_full_instance || '',
    script_restore: f.script_restore || '',
    script_verify: f.script_verify || '',
    script_list_dbs: f.script_list_dbs || '',
    script_test_conn: f.script_test_conn || '',
    artifact_dir: f.artifact_dir || '',
    timeout_sec: Number(f.timeout_sec) || 7200,
    params: parseParams(),
  };
}

async function save() {
  const data = collect();
  if (!data.db_type) {
    message.warning('db_type 必填');
    return;
  }
  if (!data.display_name) {
    message.warning('显示名称必填');
    return;
  }
  saving.value = true;
  editorMsg.value = '';
  try {
    if (editingId.value) await dbAdaptersApi.update(editingId.value, data);
    else await dbAdaptersApi.create(data);
    message.success('保存成功');
    editorOpen.value = false;
    await load();
  } catch (error) {
    editorMsg.value = getErrorMessage(error);
  } finally {
    saving.value = false;
  }
}

async function toggle(a: any) {
  try {
    await dbAdaptersApi.toggle(a.id, !a.enabled);
    message.success('已更新');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function remove(a: any) {
  try {
    await dbAdaptersApi.remove(a.id);
    message.success('已删除');
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

async function preview() {
  try {
    const d: any = await dbAdaptersApi.preview({
      script: f.script_backup_full,
      params: parseParams(),
    });
    previewText.value = d?.rendered || '';
    previewWarnings.value = Array.isArray(d?.warnings) ? d.warnings : [];
  } catch {
    /* 请求层已提示 */
  }
}

async function loadTemplates() {
  tplOpen.value = true;
  tplLoading.value = true;
  tplSearch.value = '';
  tplSelected.value = [];
  try {
    const d: any = await dbAdaptersApi.templates();
    tplGroups.value = Array.isArray(d?.groups)
      ? d.groups
      : (d?.templates || []).map((t: any) => ({
          group: 'all',
          label: '全部模板',
          templates: [t],
        }));
  } catch {
    tplGroups.value = [];
  } finally {
    tplLoading.value = false;
  }
}

function tplKeyOf(t: any): string {
  return String(t.key || '');
}

function toggleTemplate(key: string, checked: boolean) {
  const set = new Set(tplSelected.value);
  if (checked) set.add(key);
  else set.delete(key);
  tplSelected.value = [...set];
}

function selectAllTemplates() {
  const keys: string[] = [];
  for (const g of filteredTemplates.value) {
    for (const t of g.templates) keys.push(tplKeyOf(t));
  }
  tplSelected.value = Array.from(new Set([...tplSelected.value, ...keys]));
}

function clearTemplates() {
  tplSelected.value = [];
}

async function importTemplates() {
  if (tplSelected.value.length === 0) {
    message.warning('请先勾选要导入的库型');
    return;
  }
  try {
    const d: any = await dbAdaptersApi.importTemplates(tplSelected.value);
    const c = (d?.created || []).length;
    const s = (d?.skipped || []).length;
    const fail = (d?.failed || []).length;
    if (fail) message.warning(`导入完成：新增 ${c} 项，跳过 ${s} 项，失败 ${fail} 项`);
    else message.success(`导入完成：新增 ${c} 项，跳过 ${s} 项，失败 ${fail} 项`);
    tplOpen.value = false;
    await load();
  } catch {
    /* 请求层已提示 */
  }
}

function openTest(a: any) {
  testId.value = a.id;
  testHostId.value = null;
  testResult.value = null;
  testOpen.value = true;
}

async function doTest() {
  if (testId.value == null) return;
  testRunning.value = true;
  testResult.value = null;
  try {
    testResult.value = await dbAdaptersApi.test(testId.value, testHostId.value);
  } catch (error) {
    testResult.value = { error: getErrorMessage(error), ok: false };
  } finally {
    testRunning.value = false;
  }
}

onMounted(load);
</script>

<template>
  <div>
    <div class="mb-3 flex flex-wrap items-center gap-2">
      <h4 class="m-0 text-base font-semibold">数据库类型（可插拔适配器）</h4>
      <Tag>{{ rows.length }} 项</Tag>
      <div class="ml-auto flex gap-2">
        <Button @click="loadTemplates">从模板复制</Button>
        <Button type="primary" @click="openCreate">新增适配器</Button>
        <Button :loading="loading" @click="load">刷新</Button>
      </div>
    </div>

    <div class="mb-2 rounded border bg-gray-50 p-2 text-xs text-gray-600">
      内置引擎（MySQL / Oracle / PG / …）由代码静态注册；本页面让你通过一段 bash 脚本模板在界面新增任意数据库类型。脚本在数据库服务器（SSH 主机）以 root 执行，平台注入
      <code>PLATFORM_DB_HOST/PORT/USER/PASSWORD/NAME/BACKUP_TYPE/BACKUP_DIR</code>
      等环境变量；<code>{{ placeholderKey }}</code> 占位渲染为 <code>${PLATFORM_KEY}</code>（不写明文）。
    </div>

    <Table
      :columns="columns"
      :data-source="rows"
      :loading="loading"
      :locale="{ emptyText: '暂无数据库类型' }"
      :pagination="false"
      :row-key="(r: any) => r.id"
      :scroll="rows.length ? { x: 1100 } : undefined"
      size="small"
    >
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'db_type'">
          <code class="text-xs">{{ record.db_type }}</code>
        </template>
        <template v-else-if="column.key === 'name'">
          {{ record.display_name || '' }}
        </template>
        <template v-else-if="column.key === 'category'">
          <Tag>{{ record.category || '' }}</Tag>
        </template>
        <template v-else-if="column.key === 'port'">
          {{ record.default_port || '' }}
        </template>
        <template v-else-if="column.key === 'caps'">
          <Tag v-for="m in record.backup_modes || []" :key="m" class="mb-1">{{ m }}</Tag>
          <Tag v-if="record.supports_incremental" color="blue" class="mb-1">增量</Tag>
          <Tag v-if="record.supports_full_instance" color="blue" class="mb-1">全实例</Tag>
          <Tag v-if="record.supports_sync" color="blue" class="mb-1">同步</Tag>
        </template>
        <template v-else-if="column.key === 'source'">
          <Tag :color="record.source === 'builtin' ? 'default' : 'processing'">
            {{ record.source === 'builtin' ? '内置' : '自定义' }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag :color="record.enabled ? 'success' : 'default'">
            {{ record.enabled ? '启用' : '停用' }}
          </Tag>
        </template>
        <template v-else-if="column.key === 'using'">
          {{ record.using_tasks || 0 }}
        </template>
        <template v-else-if="column.key === 'actions'">
          <span v-if="record.source === 'builtin'" class="text-xs text-gray-400">只读</span>
          <div v-else class="flex flex-wrap justify-end gap-1">
            <Button size="small" @click="openEdit(record)">编辑</Button>
            <Button size="small" @click="openTest(record)">测试</Button>
            <Button size="small" @click="toggle(record)">
              {{ record.enabled ? '停用' : '启用' }}
            </Button>
            <Popconfirm
              cancel-text="取消"
              ok-text="删除"
              :title="`删除适配器 ${record.db_type}?（被任务引用时会拒绝）`"
              @confirm="remove(record)"
            >
              <Button danger size="small">删除</Button>
            </Popconfirm>
          </div>
        </template>
      </template>
    </Table>

    <!-- 编辑/新增 -->
    <Modal
      v-model:open="editorOpen"
      :confirm-loading="saving"
      :title="editingId ? `编辑适配器：${f.db_type}` : '新增适配器'"
      :width="1000"
      cancel-text="取消"
      ok-text="保存"
      @ok="save"
    >
      <Tabs v-model:activeKey="editorTab">
        <TabPane key="basic" tab="基础">
          <div class="grid grid-cols-1 gap-3 md:grid-cols-12">
            <div class="md:col-span-4">
              <div class="mb-1 text-sm">db_type <span class="text-red-500">*</span></div>
              <Input v-model:value="f.db_type" :disabled="Boolean(editingId)" placeholder="例如 dmdb / tdengine" />
            </div>
            <div class="md:col-span-4">
              <div class="mb-1 text-sm">显示名称 <span class="text-red-500">*</span></div>
              <Input v-model:value="f.display_name" />
            </div>
            <div class="md:col-span-2">
              <div class="mb-1 text-sm">默认端口</div>
              <InputNumber v-model:value="f.default_port" :max="65535" :min="1" class="w-full" />
            </div>
            <div class="md:col-span-2">
              <div class="mb-1 text-sm">分类</div>
              <Select
                v-model:value="f.category"
                :options="[
                  { label: 'custom', value: 'custom' },
                  { label: 'relational', value: 'relational' },
                  { label: 'nosql', value: 'nosql' },
                  { label: 'timeseries', value: 'timeseries' },
                  { label: 'file', value: 'file' },
                ]"
                class="w-full"
              />
            </div>
            <div class="md:col-span-3">
              <div class="mb-1 text-sm">图标 (bi-* )</div>
              <Input v-model:value="f.icon" />
            </div>
            <div class="md:col-span-9">
              <div class="mb-1 text-sm">描述</div>
              <Input v-model:value="f.description" />
            </div>
            <div class="flex flex-wrap items-center gap-4 md:col-span-12">
              <Checkbox v-model:checked="f.enabled">启用</Checkbox>
              <Checkbox v-model:checked="f.skip_client_check">跳过客户端检查</Checkbox>
              <Checkbox v-model:checked="f.supports_incremental">支持增量</Checkbox>
              <Checkbox v-model:checked="f.supports_full_instance">支持全实例</Checkbox>
              <Checkbox v-model:checked="f.supports_sync">支持数据同步</Checkbox>
            </div>
            <div class="md:col-span-8">
              <div class="mb-1 text-sm">客户端工具（逗号分隔，可空）</div>
              <Input v-model:value="f.client_tools" placeholder="例如 dexp,dmrman" />
            </div>
            <div class="md:col-span-4">
              <div class="mb-1 text-sm">备份模式 (logical/physical,逗号分隔)</div>
              <Input v-model:value="f.backup_modes" />
            </div>
          </div>
        </TabPane>
        <TabPane key="script" tab="脚本模板">
          <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div>
              <div class="mb-1 text-sm">script_backup_full <span class="text-red-500">*</span></div>
              <Textarea v-model:value="f.script_backup_full" :rows="9" class="font-mono" />
            </div>
            <div>
              <div class="mb-1 text-sm">script_backup_incremental</div>
              <Textarea v-model:value="f.script_backup_incremental" :rows="9" class="font-mono" />
            </div>
            <div>
              <div class="mb-1 text-sm">script_backup_full_instance</div>
              <Textarea v-model:value="f.script_backup_full_instance" :rows="6" class="font-mono" />
            </div>
            <div>
              <div class="mb-1 text-sm">script_restore</div>
              <Textarea v-model:value="f.script_restore" :rows="6" class="font-mono" />
            </div>
            <div>
              <div class="mb-1 text-sm">script_verify（可选，留空走基类文件校验）</div>
              <Textarea v-model:value="f.script_verify" :rows="5" class="font-mono" />
            </div>
            <div>
              <div class="mb-1 text-sm">script_list_dbs（每行一个库名，可空）</div>
              <Textarea v-model:value="f.script_list_dbs" :rows="5" class="font-mono" />
            </div>
            <div>
              <div class="mb-1 text-sm">script_test_conn（测试连接/连通性）</div>
              <Textarea v-model:value="f.script_test_conn" :rows="5" class="font-mono" />
            </div>
          </div>
          <div class="mt-2">
            <Button size="small" @click="preview">渲染预览（当前 backup_full）</Button>
            <div v-if="previewWarnings.length" class="mt-2 text-xs text-yellow-600">
              <div v-for="(w, wi) in previewWarnings" :key="wi">⚠ {{ w }}</div>
            </div>
            <pre
              v-if="previewText"
              class="mt-2 max-h-[240px] overflow-auto rounded bg-gray-50 p-2 text-xs whitespace-pre-wrap"
            >{{ previewText }}</pre>
          </div>
        </TabPane>
        <TabPane key="advanced" tab="高级/参数">
          <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
            <div>
              <div class="mb-1 text-sm">artifact_dir（远端产物目录，空=平台默认）</div>
              <Input v-model:value="f.artifact_dir" />
            </div>
            <div>
              <div class="mb-1 text-sm">timeout_sec</div>
              <InputNumber v-model:value="f.timeout_sec" class="w-full" />
            </div>
            <div class="md:col-span-3">
              <div class="mb-1 text-sm">params（JSON）— 注入 PLATFORM_PARAM_&lt;KEY&gt;</div>
              <Textarea v-model:value="f.params" :rows="4" class="font-mono" />
            </div>
          </div>
        </TabPane>
      </Tabs>
      <div v-if="editorMsg" class="mt-2 text-sm text-red-500">{{ editorMsg }}</div>
    </Modal>

    <!-- 模板目录 -->
    <Modal
      v-model:open="tplOpen"
      :footer="null"
      :width="1000"
      title="数据库类型模板目录"
      @cancel="tplOpen = false"
    >
      <div class="mb-2 flex flex-wrap items-center gap-2">
        <Tag>{{ tplCount }} 项</Tag>
        <Input
          v-model:value="tplSearch"
          allow-clear
          placeholder="搜索数据库名称 / db_type（如 db2、时序、国产）"
          style="width: 300px"
        />
        <Button @click="selectAllTemplates">全选</Button>
        <Button @click="clearTemplates">清空</Button>
        <span class="ml-auto text-xs text-gray-500">已选 {{ tplSelected.length }} 项</span>
      </div>
      <div class="mb-2 rounded border bg-gray-50 p-2 text-xs text-gray-600">
        <div>协议兼容：与已验证引擎同族工具（pg_dump / mysqldump / exp-imp），参数基本一致。</div>
        <div>需现场核对：厂商专有工具或 API 导出，命令骨架按官方文档给出，首次使用请先点「测试」核对工具路径。</div>
        <div>勾选后点右下「批量导入」即可一次性创建这些库型。</div>
      </div>
      <div class="max-h-[50vh] overflow-auto">
        <div v-if="tplLoading" class="py-6 text-center text-gray-400">加载中…</div>
        <template v-else-if="filteredTemplates.length > 0">
          <template v-for="g in filteredTemplates" :key="g.group">
            <div class="mb-1 mt-2 flex items-center gap-2 bg-gray-50 px-2 py-1 text-sm font-medium">
              {{ g.label || g.group }}
              <Tag>{{ g.templates.length }}</Tag>
            </div>
            <div
              v-for="t in g.templates"
              :key="tplKeyOf(t)"
              class="flex items-start gap-2 border-b px-2 py-2 text-sm"
            >
              <Checkbox
                :checked="tplSelected.includes(tplKeyOf(t))"
                @change="(e: any) => toggleTemplate(tplKeyOf(t), Boolean(e?.target?.checked))"
              />
              <div class="min-w-0 flex-1">
                <div class="font-medium">
                  {{ t.label || t.key }}
                  <Tag :color="t.verification === 'protocol' ? 'blue' : 'warning'">
                    {{ t.verification === 'protocol' ? '协议兼容' : '需现场核对' }}
                  </Tag>
                </div>
                <div class="text-xs text-gray-500">{{ t.description || '' }}</div>
                <div class="text-xs text-gray-500">
                  db_type=<code>{{ t.db_type_hint || t.key }}</code>
                  <template v-if="t.default_port"> · 端口 {{ t.default_port }}</template>
                </div>
              </div>
              <Button size="small" @click="openFromTemplate(t)">套用</Button>
            </div>
          </template>
        </template>
        <div v-else class="py-6 text-center text-gray-400">暂无模板</div>
      </div>
      <div class="mt-3 flex items-center justify-end gap-2">
        <Button @click="tplOpen = false">取消</Button>
        <Button :disabled="tplSelected.length === 0" type="primary" @click="importTemplates">
          批量导入选中
        </Button>
      </div>
    </Modal>

    <!-- 测试 -->
    <Modal
      v-model:open="testOpen"
      :footer="null"
      title="测试连接"
      :width="760"
      @cancel="testOpen = false"
    >
      <div class="mb-3 flex flex-wrap items-end gap-2">
        <div>
          <div class="mb-1 text-sm">SSH 主机（host_id，留空用任务解析或本机）</div>
          <InputNumber v-model:value="testHostId" placeholder="例如 1" style="width: 200px" />
        </div>
        <Button :loading="testRunning" type="primary" @click="doTest">执行</Button>
      </div>
      <template v-if="testResult">
        <div
          class="mb-2 rounded p-2 text-sm"
          :class="testResult.ok ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700'"
        >
          <b>{{ testResult.ok ? '✓ 成功' : '✗ 失败' }}</b>
          &nbsp; rc={{ testResult.rc }} &nbsp; {{ testResult.duration_sec }}s &nbsp; ssh={{ testResult.ssh_host || '' }}
        </div>
        <div v-if="testResult.error" class="mb-2 rounded bg-yellow-50 p-2 text-sm text-yellow-700">
          {{ testResult.error }}
        </div>
        <div class="mb-1 text-xs text-gray-500">stdout</div>
        <pre class="mb-2 max-h-[240px] overflow-auto rounded bg-gray-50 p-2 text-xs">{{ testResult.stdout || '' }}</pre>
        <div class="mb-1 text-xs text-gray-500">stderr</div>
        <pre class="max-h-[180px] overflow-auto rounded bg-gray-50 p-2 text-xs">{{ testResult.stderr || '' }}</pre>
      </template>
    </Modal>
  </div>
</template>
