<script lang="ts" setup>
/**
 * 数据价值挖掘（旧 /datamining）。
 * 6 个标签页：资产盘点 / 敏感发现与分级 / 价值评估与治理 / 合规概览 / 脱敏导出 / SQL 导出。
 * 脱敏导出走后端真实取数（SELECT → 脱敏 → CSV）；SQL 导出复用 SqlExportPanel。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Checkbox,
  InputNumber,
  message,
  Modal,
  Select,
  Table,
  Tabs,
  TabPane,
  Tag,
  Textarea,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  downloadByUrl,
  formatBytes,
  formatDateTime,
} from '#/utils/aidbm';

import { failBody, toastError } from '../shared';
import SqlExportPanel from '../sql-export/SqlExportPanel.vue';

defineOptions({ name: 'AidbmOpsDatamining' });

const DAYS = [7, 30, 90, 365].map((d) => ({ value: d, label: `近 ${d} 天` }));
const LEVEL_META: Record<number, { label: string; color: string }> = {
  4: { label: 'L4 重要', color: 'red' },
  3: { label: 'L3 敏感', color: 'orange' },
  2: { label: 'L2 内部', color: 'blue' },
  1: { label: 'L1 公开', color: 'green' },
  0: { label: '未识别', color: 'default' },
};
const COLD_LABEL: Record<string, string> = { hot: '热', warm: '温', cold: '冷', frozen: '冰封' };
const MASK_LABEL: Record<string, string> = {
  mask: '打码保留首尾',
  hash: '哈希映射',
  fake: '仿真替换',
  generalize: '泛化降精度',
  drop: '直接丢弃',
  none: '不处理',
};
const DM_DEFAULT_COLUMNS = [
  'id', 'name', 'phone', 'email', 'id_card', 'address', 'bank_card', 'amount', 'created_at',
];

const activeTab = ref('inventory');
const loading = ref(false);
const days = ref(30);
const updatedAt = ref('');
const inv = ref<Record<string, any>>({});
const sensors = ref<any[]>([]);
const scans = ref<any[]>([]);
const compliance = ref<Record<string, any>>({});
const scansLoading = ref(false);

const trialText = ref('');
const trialResult = ref<Record<string, any> | null>(null);
const scanTarget = ref<string | undefined>(undefined);
const scanLimit = ref(3);
const scanResult = ref<Record<string, any> | null>(null);
const scanning = ref(false);
const scanningAll = ref(false);

// 脱敏导出
const records = ref<any[]>([]);
const sourceId = ref<string | undefined>(undefined);
const schemaLabel = ref('通用');
const tables = ref<any[]>([]);
const tableName = ref<string | undefined>(undefined);
const columnCandidates = ref<string[]>([]);
const selectedColumns = ref<string[]>([]);
const templates = ref<Record<string, any>>({});
const activeTemplate = ref('strict');
const tplDesc = ref('严格（默认）：所有可能含个人信息列均脱敏；IP/Token 哈希不可逆。');
const maskRules = ref('{}');
const rulePreview = reactive<Record<string, string>>({});
const rowCount = ref(50);
const exportBusy = ref(false);
const exportsList = ref<any[]>([]);
const exportLoading = ref(false);
const previewBusy = ref(false);

const findings = computed<any[]>(() => {
  const r = scanResult.value || trialResult.value;
  return Array.isArray(r?.findings) ? r.findings : [];
});

const inventoryColumns = [
  { title: '资产名称', key: 'name' },
  { title: '类型', key: 'db_type', width: 110 },
  { title: '实例', key: 'instance', width: 150 },
  { title: '容量', key: 'size', width: 100 },
  { title: '批次', key: 'count', width: 70 },
  { title: '最近成功', key: 'last_success', width: 150 },
  { title: '价值分', key: 'value', width: 80 },
  { title: '冷热', key: 'cold', width: 80 },
  { title: '敏感', key: 'sensitive', width: 100 },
  { title: '操作', key: 'actions', width: 90 },
];
const scanColumns = [
  { title: '时间', key: 'time', width: 150 },
  { title: '资产', key: 'asset' },
  { title: '产物', key: 'path' },
  { title: '大小', key: 'size', width: 90 },
  { title: '最高等级', key: 'level', width: 100 },
  { title: '风险分', key: 'risk', width: 80 },
  { title: '命中', key: 'hits', width: 70 },
  { title: '操作', key: 'actions', width: 80 },
];
const sensorColumns = [
  { title: '类别', key: 'label' },
  { title: '分级', key: 'level', width: 100 },
  { title: '分类', dataIndex: 'category', key: 'category', width: 110 },
  { title: '合规标签', key: 'compliance', width: 170 },
  { title: '算法', key: 'algo', width: 90 },
  { title: '建议脱敏', key: 'mask', width: 120 },
];
const findingColumns = [
  { title: '类别', key: 'label' },
  { title: '分级', key: 'level', width: 100 },
  { title: '合规', key: 'compliance', width: 160 },
  { title: '命中', key: 'hits', width: 70 },
  { title: '置信度', key: 'confidence', width: 80 },
  { title: '脱敏样例', key: 'samples' },
  { title: '建议', key: 'mask', width: 110 },
];
const valueColumns = [
  { title: '资产', key: 'name', width: 180 },
  { title: '价值分', key: 'value', width: 80 },
  { title: '维度构成', key: 'dims' },
  { title: '冷热', key: 'cold', width: 80 },
  { title: '闲置天数', key: 'idle', width: 90 },
  { title: '容量', key: 'size', width: 100 },
  { title: '处置建议', key: 'advice' },
];
const complianceColumns = [
  { title: '检查项', key: 'name', width: 220 },
  { title: '标准', dataIndex: 'standard', key: 'standard', width: 120 },
  { title: '状态', key: 'status', width: 100 },
  { title: '得分', key: 'score', width: 70 },
  { title: '说明', key: 'detail' },
  { title: '建议', key: 'advice' },
];
const sensColumns = [
  { title: '资产', key: 'name' },
  { title: '类型', key: 'db_type', width: 100 },
  { title: '等级', key: 'level', width: 100 },
  { title: '风险分', key: 'risk', width: 80 },
  { title: '保护', key: 'protected', width: 90 },
  { title: '演练', key: 'drill', width: 80 },
  { title: '容量', key: 'size', width: 100 },
];
const exportColumns = [
  { title: '#', dataIndex: 'id', key: 'id', width: 60 },
  { title: '来源记录', key: 'source' },
  { title: '列', key: 'columns' },
  { title: '脱敏规则', key: 'rules' },
  { title: '行数', dataIndex: 'row_count', key: 'row_count', width: 80 },
  { title: '生成时间', key: 'created_at', width: 150 },
  { title: '操作', key: 'actions', width: 140 },
];

function levelTag(level: any): { color: string; label: string } {
  return LEVEL_META[Number(level)] || LEVEL_META[0]!;
}

function showTotal(total: number): string {
  return `共 ${total} 条`;
}

function assets(): any[] {
  return Array.isArray(inv.value?.assets) ? inv.value.assets : [];
}

function kpi(): Record<string, any> {
  return inv.value?.summary || {};
}

function scanTaskOptions(): any[] {
  return assets()
    .filter((a) => Number(a.record_count || 0) > 0)
    .map((a) => ({ label: `${a.name} · ${String(a.db_type || '').toUpperCase()}`, value: String(a.task_id) }));
}

function dbLabel(t: any): string {
  return String(t || '').toUpperCase();
}

function coldTag(a: any): string {
  return COLD_LABEL[a?.cold_level] || a?.cold_level || '-';
}

function valueAdvice(a: any): string {
  const adv: string[] = [];
  if (a.cold_level === 'frozen') adv.push('建议归档或清理');
  else if (a.cold_level === 'cold') adv.push('可降级冷存储');
  if (!a.scheduled) adv.push('补定时保护');
  if (a.record_count && !a.drill_count && !a.restore_count) adv.push('补恢复演练');
  if (Number(a.sensitive_level || 0) >= 3) adv.push('外发前必须脱敏');
  return adv.length ? adv.join(' · ') : '保持现状';
}

function checkColor(status: string): string {
  return status === 'pass' ? 'success' : status === 'warn' ? 'warning' : status === 'fail' ? 'error' : 'default';
}
function checkLabel(status: string): string {
  return status === 'pass' ? '通过' : status === 'warn' ? '待改进' : status === 'fail' ? '不合规' : '未评估';
}

// ---------------------------------------------------------------------------
// 加载
// ---------------------------------------------------------------------------
async function loadInventory(): Promise<void> {
  loading.value = true;
  try {
    const d = await api.getDmInventory(days.value);
    if (failBody(d, '加载资产盘点失败')) return;
    inv.value = d || {};
    updatedAt.value = `盘点时间 ${formatDateTime(new Date().toISOString())}`;
  } catch (error) {
    toastError(error, '加载资产盘点失败');
  } finally {
    loading.value = false;
  }
}

async function loadScans(): Promise<void> {
  scansLoading.value = true;
  try {
    const rows = await api.getDmScans();
    scans.value = Array.isArray(rows) ? rows : asList(rows);
  } catch (error) {
    toastError(error, '加载扫描历史失败');
  } finally {
    scansLoading.value = false;
  }
}

async function loadCompliance(): Promise<void> {
  try {
    const d = await api.getDmCompliance(days.value);
    if (failBody(d, '加载合规概览失败')) return;
    compliance.value = d || {};
  } catch (error) {
    toastError(error, '加载合规概览失败');
  }
}

async function loadSensors(): Promise<void> {
  try {
    const r = await api.getDmSensors();
    sensors.value = Array.isArray(r) ? r : asList(r);
  } catch (error) {
    toastError(error, '加载识别能力失败');
  }
}

async function refreshAll(): Promise<void> {
  await loadInventory();
  await loadCompliance();
  await loadScans();
}

// ---------------------------------------------------------------------------
// 敏感发现
// ---------------------------------------------------------------------------
async function trialScan(): Promise<void> {
  if (!trialText.value.trim()) {
    message.warning('请先粘贴需要试扫的文本');
    return;
  }
  scanning.value = true;
  trialResult.value = null;
  try {
    const r = await api.scanDm({ text: trialText.value });
    if (failBody(r, '试扫失败')) return;
    trialResult.value = r || {};
    scanResult.value = null;
  } catch (error) {
    toastError(error, '试扫失败');
  } finally {
    scanning.value = false;
  }
}

async function scanSelected(): Promise<void> {
  const tid = scanTarget.value;
  if (!tid) {
    message.warning('请先选择资产');
    return;
  }
  scanning.value = true;
  scanResult.value = null;
  try {
    const r = await api.scanDm({ task_id: Number(tid), limit: Number(scanLimit.value) });
    if (failBody(r, '敏感发现失败')) return;
    scanResult.value = r || {};
    trialResult.value = null;
    message.success(
      `完成 ${r?.scanned_files ?? 0}/${r?.total_files ?? 0} 份产物 · 命中 ${r?.total_hits ?? 0} 处`,
    );
    await refreshAll();
  } catch (error) {
    toastError(error, '敏感发现失败');
  } finally {
    scanning.value = false;
  }
}

async function scanFromRow(record: any): Promise<void> {
  scanTarget.value = String(record.task_id);
  activeTab.value = 'sensitive';
  scanLimit.value = 1;
  if (sensors.value.length === 0) await loadSensors();
  await scanSelected();
}

async function scanAllUncovered(): Promise<void> {
  const targets = assets().filter((a) => Number(a.record_count || 0) > 0 && !a.sensitive_level);
  if (targets.length === 0) {
    message.info('所有有数据的资产均已完成扫描');
    return;
  }
  scanningAll.value = true;
  message.info(`将依次扫描 ${targets.length} 个未覆盖资产`);
  let done = 0;
  for (const a of targets) {
    try {
      await api.scanDm({ task_id: a.task_id, limit: 1 });
      done += 1;
    } catch {
      // 单个失败不中断
    }
  }
  scanningAll.value = false;
  message.success(`批量扫描完成（成功 ${done}/${targets.length}）`);
  await refreshAll();
}

function deleteScan(row: any): void {
  Modal.confirm({
    title: '删除扫描记录',
    content: '删除该扫描记录？',
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.deleteDmScan(row.id);
        if (failBody(r, '删除失败')) return;
        message.success('已删除');
        await refreshAll();
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

function applySuggestedRules(): void {
  const r = scanResult.value || trialResult.value;
  if (!r || !Array.isArray(r.findings)) {
    message.warning('暂无可用的扫描结果');
    return;
  }
  const rules: Record<string, string> = {};
  for (const f of r.findings) {
    if (f.type) rules[f.type] = f.suggested_mask || 'mask';
  }
  maskRules.value = JSON.stringify(rules, null, 2);
  activeTab.value = 'export';
  message.success('已将建议规则带入「脱敏导出」，请按列名微调后导出');
}

// ---------------------------------------------------------------------------
// 脱敏导出
// ---------------------------------------------------------------------------
const selectedTableColumns = computed<string[]>(() => {
  const t = tables.value.find((x) => x.name === tableName.value);
  return Array.isArray(t?.columns) ? t.columns : columnCandidates.value;
});

function onColToggle(col: string, event: any): void {
  const checked = !!event?.target?.checked;
  if (checked) {
    if (!selectedColumns.value.includes(col)) selectedColumns.value = [...selectedColumns.value, col];
  } else {
    selectedColumns.value = selectedColumns.value.filter((c) => c !== col);
  }
  void recalcRules();
}

function selectAllCols(): void {
  selectedColumns.value = [...selectedTableColumns.value];
  void recalcRules();
}
function clearCols(): void {
  selectedColumns.value = [];
  void recalcRules();
}

function addColumn(): void {
  const name = window.prompt('请输入新列名：');
  if (!name) return;
  if (!selectedTableColumns.value.includes(name)) columnCandidates.value = [...selectedTableColumns.value, name];
  if (!selectedColumns.value.includes(name)) {
    selectedColumns.value = [...selectedColumns.value, name];
    void recalcRules();
  }
}

async function recalcRules(): Promise<void> {
  const cols = selectedColumns.value;
  if (cols.length === 0) {
    for (const k of Object.keys(rulePreview)) delete rulePreview[k];
    return;
  }
  let userRules: Record<string, string> = {};
  try {
    const parsed = JSON.parse(maskRules.value || '{}');
    if (parsed && typeof parsed === 'object') userRules = parsed;
  } catch {
    // 非法 JSON 时按自动识别
  }
  previewBusy.value = true;
  try {
    const r = await api.previewDmRules({ columns: cols, mask_rules: userRules });
    for (const k of Object.keys(rulePreview)) delete rulePreview[k];
    for (const it of r?.columns || []) rulePreview[it.column] = it.rule;
  } catch {
    // 后端不可用时本地 PII 兜底
    for (const k of Object.keys(rulePreview)) delete rulePreview[k];
    const pii: Record<string, string> = {
      id_card: 'mask', idcard: 'mask', bank_card: 'mask', credit_card: 'mask', card_no: 'mask',
      phone: 'mask', mobile: 'mask', email: 'mask', mail: 'mask', id_number: 'mask',
      identity: 'mask', ssn: 'mask', name: 'fake', username: 'fake', real_name: 'fake',
      address: 'fake', location: 'fake', password: 'hash', pwd: 'hash', secret: 'hash', token: 'hash',
    };
    for (const c of cols) {
      const cl = c.toLowerCase();
      let rule = 'none';
      for (const k of Object.keys(pii)) {
        if (cl.includes(k)) {
          rule = pii[k] || 'none';
          break;
        }
      }
      rulePreview[c] = rule;
    }
  } finally {
    previewBusy.value = false;
  }
}

function applyTemplate(tpl: string): void {
  activeTemplate.value = tpl;
  const tplRules = templates.value?.[tpl]?.rules || templates.value?.[tpl] || {};
  const rules: Record<string, string> = {};
  for (const c of selectedColumns.value) rules[c] = 'none';
  for (const k of Object.keys(tplRules)) {
    for (const c of selectedColumns.value) {
      if (c.toLowerCase().includes(String(k).toLowerCase())) rules[c] = tplRules[k];
    }
  }
  maskRules.value = JSON.stringify(rules, null, 2);
  tplDesc.value =
    {
      minimal: '最小：仅身份证/银行卡/密码脱敏。',
      standard: '标准：手机/邮箱/身份证/银行卡打码，姓名/地址仿真替换。',
      strict: '严格：所有可能含个人信息列均脱敏；IP/Token 哈希不可逆。',
    }[tpl] || '';
  void recalcRules();
}

function setColumnsForCols(cols: string[]): void {
  columnCandidates.value = cols;
  selectedColumns.value = [...cols];
  void recalcRules();
}

async function onSourceChange(): Promise<void> {
  const id = sourceId.value;
  if (!id) {
    schemaLabel.value = '通用';
    tables.value = [];
    tableName.value = undefined;
    setColumnsForCols(DM_DEFAULT_COLUMNS);
    return;
  }
  try {
    const sug = await api.getDmSuggest(id);
    if (failBody(sug, '加载推荐列失败')) return;
    schemaLabel.value = sug?.label || '通用（默认列）';
    tables.value = Array.isArray(sug?.tables) ? sug.tables : [];
    if (tables.value.length > 0) {
      tableName.value = tables.value[0]?.name;
      setColumnsForCols(tables.value[0]?.columns || []);
    } else {
      tableName.value = undefined;
      setColumnsForCols(Array.isArray(sug?.default) ? sug.default : DM_DEFAULT_COLUMNS);
    }
  } catch (error) {
    toastError(error, '加载推荐列失败');
  }
}

function onTableChange(): void {
  if (!tableName.value) {
    setColumnsForCols(columnCandidates.value);
    return;
  }
  const t = tables.value.find((x) => x.name === tableName.value);
  if (t) setColumnsForCols(t.columns || []);
}

async function loadRecords(): Promise<void> {
  try {
    const r = await api.getRecords();
    records.value = asList(r);
  } catch (error) {
    toastError(error, '加载备份记录失败');
  }
}

async function loadExports(): Promise<void> {
  exportLoading.value = true;
  try {
    const r = await api.getDmExports();
    exportsList.value = Array.isArray(r) ? r : asList(r);
  } catch (error) {
    toastError(error, '加载导出历史失败');
  } finally {
    exportLoading.value = false;
  }
}

async function doExport(): Promise<void> {
  if (!sourceId.value) {
    message.warning('请先选择来源备份记录');
    return;
  }
  if (!tableName.value) {
    message.warning('请先选择目标表：脱敏导出从来源库读取真实数据');
    return;
  }
  if (selectedColumns.value.length === 0) {
    message.warning('请至少选择一个导出列');
    return;
  }
  let parsedRules: Record<string, string> | undefined;
  if (maskRules.value.trim()) {
    try {
      parsedRules = JSON.parse(maskRules.value);
    } catch {
      message.warning('脱敏规则不是合法 JSON');
      return;
    }
  }
  exportBusy.value = true;
  try {
    const r = await api.exportDm({
      source_record_id: Number(sourceId.value),
      columns: selectedColumns.value,
      mask_rules: parsedRules,
      row_count: Math.max(1, Math.min(2000, Number(rowCount.value) || 50)),
      table: tableName.value,
    });
    if (failBody(r, '导出失败')) return;
    message.success(`脱敏导出成功，文件 ${r?.id ?? ''}（真实取数 ${r?.row_count ?? 0} 行，表 ${tableName.value}）`);
    await loadExports();
  } catch (error) {
    toastError(error, '导出失败');
  } finally {
    exportBusy.value = false;
  }
}

function deleteExport(row: any): void {
  Modal.confirm({
    title: '删除导出',
    content: '确认删除该脱敏导出记录及文件？',
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.deleteDmExport(row.id);
        if (failBody(r, '删除失败')) return;
        message.success('已删除');
        await loadExports();
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

function sourceRecordLabel(r: any): string {
  return `${r.task_name || r.biz_label || `备份记录 ${r.id}`}${r.db_type ? ` · ${dbLabel(r.db_type)}` : ''}`;
}

async function initExport(): Promise<void> {
  await Promise.all([loadRecords(), loadExports()]);
  try {
    const t = await api.getDmRuleTemplates();
    templates.value = t || {};
  } catch {
    templates.value = { minimal: {}, standard: {}, strict: {} };
  }
  setColumnsForCols(DM_DEFAULT_COLUMNS);
  applyTemplate('strict');
}

function onTabChange(key: unknown): void {
  const k = String(key);
  if (k === 'sensitive') {
    if (sensors.value.length === 0) void loadSensors();
    void loadScans();
  } else if (k === 'compliance') void loadCompliance();
  else if (k === 'export') void initExport();
  else if (k === 'inventory' || k === 'value') void loadInventory();
}

onMounted(async () => {
  await loadSensors();
  await refreshAll();
});
</script>

<template>
  <PageContainer
    title="数据价值挖掘"
    subtitle="把冷备份变成可治理、可评估、可合规举证的数据资产：资产盘点 → 敏感发现与分级 → 价值评估与治理 → 合规概览 → 脱敏外发"
  >
    <template #extra>
      <div class="flex flex-wrap items-center gap-2">
        <Select v-model:value="days" :options="DAYS" class="w-28" @change="refreshAll" />
        <Button type="primary" @click="refreshAll">重新盘点</Button>
        <span class="text-xs text-gray-500">{{ updatedAt }}</span>
      </div>
    </template>

    <Tabs v-model:activeKey="activeTab" @change="onTabChange">
      <!-- 资产盘点 -->
      <TabPane key="inventory" tab="资产盘点">
        <div class="mb-3 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          <Card size="small">
            <div class="text-xs text-gray-500">数据资产</div>
            <div class="text-xl font-semibold">{{ kpi().asset_count ?? '-' }}</div>
            <div class="text-xs text-gray-500">备份任务维度</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">数据库实例</div>
            <div class="text-xl font-semibold">{{ kpi().instance_count ?? '-' }}</div>
            <div class="text-xs text-gray-500">去重 host:port</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">累计备份容量</div>
            <div class="text-xl font-semibold">{{ formatBytes(kpi().total_bytes) }}</div>
            <div class="text-xs text-gray-500">成功落盘产物</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">统计周期新增</div>
            <div class="text-xl font-semibold">{{ formatBytes(kpi().recent_bytes) }}</div>
            <div class="text-xs text-gray-500">
              环比 {{ kpi().growth_pct == null ? '—' : `${kpi().growth_pct}%` }}
            </div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">受保护资产</div>
            <div class="text-xl font-semibold">{{ kpi().protected_assets ?? '-' }}/{{ kpi().asset_count ?? '-' }}</div>
            <div class="text-xs text-gray-500">已配置定时保护并启用</div>
          </Card>
          <Card size="small">
            <div class="text-xs text-gray-500">平均价值分</div>
            <div class="text-xl font-semibold">{{ kpi().avg_score ?? '-' }}</div>
            <div class="text-xs text-gray-500">0~100，六维加权</div>
          </Card>
        </div>

        <div class="mb-3 grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
          <Card size="small" title="冷热分层分布">
            <div v-for="k in ['hot', 'warm', 'cold', 'frozen']" :key="k" class="mb-1 flex items-center gap-2 text-xs">
              <span class="w-14">{{ COLD_LABEL[k] }}数据</span>
              <div class="h-2 flex-1 overflow-hidden rounded bg-gray-200">
                <div
                  class="h-full bg-primary"
                  :style="{ width: `${Math.min(100, Math.round(((inv.cold_dist?.[k] || 0) * 100) / Math.max(1, (inv.cold_dist?.hot || 0) + (inv.cold_dist?.warm || 0) + (inv.cold_dist?.cold || 0) + (inv.cold_dist?.frozen || 0))))}%` }"
                ></div>
              </div>
              <span class="w-10 text-right">{{ inv.cold_dist?.[k] ?? 0 }}</span>
            </div>
          </Card>
          <Card size="small" title="按数据库类型">
            <div v-for="t in (inv.db_type_dist || []).slice(0, 8)" :key="t.db_type" class="mb-1 flex justify-between text-xs">
              <span>{{ dbLabel(t.db_type) }} · {{ t.asset_count }} 资产</span>
              <span class="text-gray-500">{{ formatBytes(t.bytes) }}</span>
            </div>
            <div v-if="!(inv.db_type_dist || []).length" class="text-xs text-gray-500">暂无数据</div>
          </Card>
          <Card size="small" title="存储层级占用">
            <div v-for="t in inv.tier_dist || []" :key="t.label" class="mb-1 flex justify-between text-xs">
              <span>{{ t.label }}</span>
              <span class="text-gray-500">{{ formatBytes(t.bytes) }}</span>
            </div>
            <div v-if="!(inv.tier_dist || []).length" class="text-xs text-gray-500">暂无数据</div>
          </Card>
          <Card size="small" title="实例资产分布（Top 10）">
            <div v-for="i in (inv.instances || []).slice(0, 10)" :key="i.instance" class="mb-1 flex justify-between text-xs">
              <span class="truncate">{{ i.instance }} · {{ (i.db_types || []).join('/').toUpperCase() }}</span>
              <span class="text-gray-500">{{ formatBytes(i.bytes) }}</span>
            </div>
            <div v-if="!(inv.instances || []).length" class="text-xs text-gray-500">暂无数据</div>
          </Card>
        </div>

        <Card size="small" title="资产清单">
          <Table
            :columns="inventoryColumns"
            :data-source="assets()"
            :loading="loading"
            :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
            :scroll="assets().length ? { x: 1200 } : undefined"
            row-key="task_id"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'name'">
                <b>{{ record.name }}</b>
                <div v-if="record.biz_system" class="text-xs text-gray-500">{{ record.biz_system }}</div>
              </template>
              <template v-else-if="column.key === 'db_type'">
                {{ dbLabel(record.db_type) }}
                <div class="text-xs text-gray-500">{{ record.backup_type }}</div>
              </template>
              <template v-else-if="column.key === 'instance'">
                {{ record.instance || '—' }}
                <div class="text-xs text-gray-500">{{ record.database || '' }}</div>
              </template>
              <template v-else-if="column.key === 'size'">
                {{ formatBytes(record.total_bytes) }}
              </template>
              <template v-else-if="column.key === 'count'">
                {{ record.record_count }}
              </template>
              <template v-else-if="column.key === 'last_success'">
                {{ formatDateTime(record.last_success_at) }}
                <div class="text-xs text-gray-500">
                  {{ record.idle_days == null ? '无成功备份' : `${record.idle_days} 天前` }}
                </div>
              </template>
              <template v-else-if="column.key === 'value'">
                <Tag :color="record.value_score >= 75 ? 'success' : record.value_score >= 50 ? 'warning' : 'default'">
                  {{ record.value_score }}
                </Tag>
              </template>
              <template v-else-if="column.key === 'cold'">
                <Tag>{{ coldTag(record) }}</Tag>
              </template>
              <template v-else-if="column.key === 'sensitive'">
                <Tag :color="levelTag(record.sensitive_level).color">{{ levelTag(record.sensitive_level).label }}</Tag>
              </template>
              <template v-else-if="column.key === 'actions'">
                <Button size="small" @click="scanFromRow(record)">扫描</Button>
              </template>
            </template>
          </Table>
        </Card>
      </TabPane>

      <!-- 敏感发现与分级 -->
      <TabPane key="sensitive" tab="敏感发现与分级">
        <div class="grid grid-cols-1 gap-3 xl:grid-cols-12">
          <Card size="small" class="xl:col-span-7" title="识别能力清单（14 类 · 内容级识别 + 校验算法）">
            <div class="mb-2 text-xs text-gray-500">
              依据 GB/T 43697-2024 数据分类分级规则：L1 公开 / L2 内部 / L3 敏感 / L4 重要。带「校验」的类型使用国标校验位 / Luhn / 号段算法二次确认。
            </div>
            <Table
              :columns="sensorColumns"
              :data-source="sensors"
              :pagination="false"
              :scroll="sensors.length ? { x: 800 } : undefined"
              row-key="label"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'label'">
                  <b>{{ record.label }}</b>
                  <div class="text-xs text-gray-500">{{ record.why }}</div>
                </template>
                <template v-else-if="column.key === 'level'">
                  <Tag :color="LEVEL_META[Number(record.level)]?.color || 'default'">
                    {{ LEVEL_META[Number(record.level)]?.label || `L${record.level}` }}
                  </Tag>
                </template>
                <template v-else-if="column.key === 'compliance'">
                  <Tag v-for="c in record.compliance || []" :key="c">{{ c }}</Tag>
                </template>
                <template v-else-if="column.key === 'algo'">
                  <Tag :color="record.validator ? 'success' : 'default'">{{ record.validator ? '校验算法' : '正则' }}</Tag>
                </template>
                <template v-else-if="column.key === 'mask'">
                  {{ MASK_LABEL[record.mask] || record.mask || '-' }}
                </template>
              </template>
            </Table>
          </Card>

          <div class="xl:col-span-5">
            <Card size="small" class="mb-3" title="在线试扫（不落库）">
              <div class="mb-1 text-xs text-gray-500">粘贴一段真实或仿制的 SQL / JSON / 日志片段，即时验证识别效果（结果仅返回脱敏样例）。</div>
              <Textarea v-model:value="trialText" :rows="5" placeholder="INSERT INTO t_users(...) VALUES (...);" />
              <div class="mt-2 flex items-center gap-2">
                <Button type="primary" :loading="scanning" @click="trialScan">试扫</Button>
                <span class="text-xs text-gray-500">结果仅返回脱敏样例，不保留原始值</span>
              </div>
            </Card>

            <Card size="small" title="扫描备份产物">
              <div class="mb-2 flex gap-2">
                <Select
                  v-model:value="scanTarget"
                  :options="scanTaskOptions()"
                  placeholder="选择资产（备份任务）…"
                  class="flex-1"
                  show-search
                  option-filter-prop="label"
                />
                <Select
                  v-model:value="scanLimit"
                  :options="[
                    { label: '最近 1 份产物', value: 1 },
                    { label: '最近 3 份产物', value: 3 },
                    { label: '最近 5 份产物', value: 5 },
                  ]"
                  class="w-36"
                />
              </div>
              <div class="flex flex-wrap gap-2">
                <Button type="primary" :loading="scanning" @click="scanSelected">执行敏感发现</Button>
                <Button :loading="scanningAll" @click="scanAllUncovered">扫描全部未覆盖资产</Button>
              </div>
            </Card>
          </div>
        </div>

        <Card v-if="scanResult || trialResult" size="small" class="mt-3" title="扫描结果">
          <template #extra>
            <Button v-if="findings.length" @click="applySuggestedRules">生成建议脱敏规则</Button>
          </template>
          <div class="mb-2 text-xs">
            <template v-if="scanResult">
              完成 {{ scanResult.scanned_files ?? 0 }}/{{ scanResult.total_files ?? 0 }} 份产物 · 命中 {{ scanResult.total_hits ?? 0 }} 处 ·
            </template>
            <template v-else>
              扫描 {{ trialResult?.scanned_chars ?? '-' }} 字符 ·
            </template>
            最高等级 <Tag :color="levelTag(scanResult?.max_level ?? trialResult?.max_level).color">{{ levelTag(scanResult?.max_level ?? trialResult?.max_level).label }}</Tag>
            · 风险分 {{ scanResult?.risk_score ?? trialResult?.risk_score ?? '-' }}
          </div>
          <Table
            :columns="findingColumns"
            :data-source="findings"
            :pagination="false"
            :scroll="findings.length ? { x: 900 } : undefined"
            row-key="type"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'label'">
                <b>{{ record.label }}</b>
                <div class="text-xs text-gray-500">{{ record.category }}</div>
              </template>
              <template v-else-if="column.key === 'level'">
                <Tag :color="LEVEL_META[Number(record.level)]?.color || 'default'">
                  {{ LEVEL_META[Number(record.level)]?.label || `L${record.level}` }}
                </Tag>
              </template>
              <template v-else-if="column.key === 'compliance'">
                <Tag v-for="c in record.compliance || []" :key="c">{{ c }}</Tag>
              </template>
              <template v-else-if="column.key === 'confidence'">
                {{ Math.round(Number(record.confidence || 0) * 100) }}%
              </template>
              <template v-else-if="column.key === 'samples'">
                <code v-for="(s, i) in record.samples || []" :key="i" class="mr-1 text-xs">{{ s }}</code>
              </template>
              <template v-else-if="column.key === 'mask'">
                {{ MASK_LABEL[record.suggested_mask] || record.suggested_mask || '-' }}
              </template>
            </template>
          </Table>
          <div v-if="findings.length === 0" class="text-xs text-gray-500">未发现敏感数据</div>
        </Card>

        <Card size="small" class="mt-3" title="扫描历史">
          <Table
            :columns="scanColumns"
            :data-source="scans"
            :loading="scansLoading"
            :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
            :scroll="scans.length ? { x: 900 } : undefined"
            row-key="id"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'time'">{{ formatDateTime(record.scanned_at) }}</template>
              <template v-else-if="column.key === 'asset'">
                {{ record.task_name || `任务 ${record.task_id}` }}
              </template>
              <template v-else-if="column.key === 'path'">
                <span class="font-mono text-xs">{{ (record.path || '').split('/').pop() }}</span>
              </template>
              <template v-else-if="column.key === 'size'">{{ formatBytes(record.size_bytes) }}</template>
              <template v-else-if="column.key === 'level'">
                <Tag :color="levelTag(record.max_level).color">{{ levelTag(record.max_level).label }}</Tag>
              </template>
              <template v-else-if="column.key === 'risk'">{{ record.risk_score }}</template>
              <template v-else-if="column.key === 'hits'">{{ record.hit_count }}</template>
              <template v-else-if="column.key === 'actions'">
                <Button size="small" danger @click="deleteScan(record)">删除</Button>
              </template>
            </template>
          </Table>
        </Card>
      </TabPane>

      <!-- 价值评估与治理 -->
      <TabPane key="value" tab="价值评估与治理">
        <div class="grid grid-cols-1 gap-3 xl:grid-cols-12">
          <Card size="small" class="xl:col-span-4" title="价值分布与评分模型">
            <div v-for="g in ['高价值', '中价值', '低价值']" :key="g" class="mb-1 flex justify-between text-xs">
              <span>{{ g }}</span>
              <span>{{ inv.grade_dist?.[g] ?? 0 }}</span>
            </div>
            <div class="mt-2 text-xs text-gray-500">
              价值分 0~100，由六个维度加权：活跃度 25、保护完备 20、规模 15、可恢复性 15、业务辐射 15、合规敏感度 10。
            </div>
          </Card>
          <Card size="small" class="xl:col-span-8" title="可执行治理建议">
            <div
              v-for="a in inv.governance?.actions || []"
              :key="a.title"
              class="mb-2 rounded border border-gray-200 p-2 dark:border-gray-700"
            >
              <div class="text-sm font-semibold">
                {{ a.title }}
                <Tag v-if="a.impact_bytes" color="success" class="ml-1">
                  预计释放 {{ formatBytes(a.impact_bytes) }}
                </Tag>
              </div>
              <div class="text-xs text-gray-500">{{ a.reason }}</div>
              <div class="mt-1 flex flex-wrap gap-1">
                <Tag v-for="(x, i) in (a.assets || []).slice(0, 6)" :key="i">
                  {{ x.name || x.checksum || '已删除任务' }}{{ x.idle_days !== undefined ? ` · ${x.idle_days}天未更新` : '' }}
                </Tag>
              </div>
            </div>
            <div v-if="!(inv.governance?.actions || []).length" class="text-xs text-gray-500">未发现需要治理的项</div>
          </Card>
        </div>
        <Card size="small" class="mt-3" title="资产价值明细">
          <Table
            :columns="valueColumns"
            :data-source="assets()"
            :loading="loading"
            :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
            :scroll="assets().length ? { x: 1000 } : undefined"
            row-key="task_id"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'name'"><b>{{ record.name }}</b></template>
              <template v-else-if="column.key === 'value'">
                <Tag :color="record.value_score >= 75 ? 'success' : record.value_score >= 50 ? 'warning' : 'default'">
                  {{ record.value_score }}
                </Tag>
              </template>
              <template v-else-if="column.key === 'dims'">
                <div class="flex flex-wrap gap-1 text-xs">
                  <Tag v-for="d in [
                    ['活跃', record.dims?.activity, 25], ['保护', record.dims?.protection, 20],
                    ['规模', record.dims?.scale, 15], ['恢复', record.dims?.recoverability, 15],
                    ['业务', record.dims?.business, 15], ['合规', record.dims?.compliance, 10],
                  ]" :key="String(d[0])" :title="`${d[0]} ${d[1]}/${d[2]}`">
                    {{ d[0] }} {{ Math.round((Number(d[1] || 0) * 100) / Number(d[2])) }}%
                  </Tag>
                </div>
              </template>
              <template v-else-if="column.key === 'cold'"><Tag>{{ coldTag(record) }}</Tag></template>
              <template v-else-if="column.key === 'idle'">{{ record.idle_days ?? '—' }}</template>
              <template v-else-if="column.key === 'size'">{{ formatBytes(record.total_bytes) }}</template>
              <template v-else-if="column.key === 'advice'">
                <span class="text-xs">{{ valueAdvice(record) }}</span>
              </template>
            </template>
          </Table>
        </Card>
      </TabPane>

      <!-- 合规概览 -->
      <TabPane key="compliance" tab="合规概览">
        <div class="grid grid-cols-1 gap-3 xl:grid-cols-12">
          <Card size="small" class="xl:col-span-4" title="合规健康度">
            <div class="text-center">
              <div class="text-4xl font-bold">{{ compliance.score ?? '–' }}</div>
              <Tag class="mt-2">{{ compliance.grade || '–' }}</Tag>
              <div class="mt-2 text-xs text-gray-500">仅计入已识别覆盖的检查项；未扫描的资产不会被默认为合规。</div>
            </div>
          </Card>
          <Card size="small" class="xl:col-span-8" title="检查项（PIPL / GB/T 35273 / PCI-DSS / 等保 2.0）">
            <Table
              :columns="complianceColumns"
              :data-source="compliance.checks || []"
              :pagination="false"
              :scroll="(compliance.checks || []).length ? { x: 900 } : undefined"
              row-key="name"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'name'"><b>{{ record.name }}</b></template>
                <template v-else-if="column.key === 'status'">
                  <Tag :color="checkColor(record.status)">{{ checkLabel(record.status) }}</Tag>
                </template>
                <template v-else-if="column.key === 'score'">{{ record.score ?? '-' }}</template>
                <template v-else-if="column.key === 'detail'">
                  <span class="text-xs">{{ record.detail }}</span>
                </template>
                <template v-else-if="column.key === 'advice'">
                  <span class="text-xs text-gray-500">{{ record.advice }}</span>
                </template>
              </template>
            </Table>
          </Card>
        </div>
        <div class="mt-3 grid grid-cols-1 gap-3 xl:grid-cols-12">
          <Card size="small" class="xl:col-span-7" title="敏感资产清单（L3 及以上）">
            <Table
              :columns="sensColumns"
              :data-source="compliance.sensitive_assets || []"
              :pagination="false"
              :scroll="(compliance.sensitive_assets || []).length ? { x: 800 } : undefined"
              row-key="name"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'name'"><b>{{ record.name }}</b></template>
                <template v-else-if="column.key === 'db_type'">{{ dbLabel(record.db_type) }}</template>
                <template v-else-if="column.key === 'level'">
                  <Tag :color="levelTag(record.sensitive_level).color">{{ levelTag(record.sensitive_level).label }}</Tag>
                </template>
                <template v-else-if="column.key === 'protected'">
                  <Tag :color="record.protected ? 'success' : 'error'">{{ record.protected ? '已保护' : '未保护' }}</Tag>
                </template>
                <template v-else-if="column.key === 'drill'">
                  {{ record.drill_count ? `${record.drill_count} 次` : '无' }}
                </template>
                <template v-else-if="column.key === 'size'">{{ formatBytes(record.total_bytes) }}</template>
              </template>
            </Table>
          </Card>
          <Card size="small" class="xl:col-span-5" title="超保留期留存 / 宽松导出告警">
            <div class="mb-1 text-xs font-semibold">超保留期留存</div>
            <div v-for="o in compliance.overdue || []" :key="o.name" class="mb-1 flex justify-between text-xs">
              <span>{{ o.name }}</span>
              <span class="text-gray-500">超期 {{ o.overdue_count }} 份 · {{ formatBytes(o.bytes) }} · 保留 {{ o.retention_days }} 天</span>
            </div>
            <div v-if="!(compliance.overdue || []).length" class="text-xs text-gray-500">无超期留存</div>
            <div class="mt-2 mb-1 text-xs font-semibold">宽松导出告警</div>
            <div v-for="l in compliance.loose_exports || []" :key="l.export_id" class="mb-1 flex justify-between text-xs">
              <span>导出 {{ l.export_id }}</span>
              <span class="text-gray-500">{{ (l.columns || []).join('、') }}</span>
            </div>
            <div v-if="!(compliance.loose_exports || []).length" class="text-xs text-gray-500">无宽松导出规则</div>
          </Card>
        </div>
      </TabPane>

      <!-- 脱敏导出 -->
      <TabPane key="export" tab="脱敏导出">
        <Card size="small" class="mb-3" title="脱敏导出">
          <Alert
            class="mb-3"
            type="warning"
            show-icon
            message="脱敏导出从来源库读取真实数据（SELECT → 脱敏 → CSV），请按数据分级与最小必要原则使用。敏感字段按规则打码 / 哈希 / 仿真替换 / 删除。"
          />
          <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div>
              <div class="mb-1 text-xs text-gray-500">来源备份记录 *</div>
              <Select
                v-model:value="sourceId"
                :options="records.map((r) => ({ label: sourceRecordLabel(r), value: String(r.id) }))"
                placeholder="— 请选择备份记录 —"
                show-search
                option-filter-prop="label"
                class="w-full"
                @change="onSourceChange"
              />
              <div class="mt-1 text-xs text-gray-500">
                选择后系统按该记录类型（<span>{{ schemaLabel }}</span>）推荐典型列集合。
              </div>
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">目标表（可选）</div>
              <Select
                v-model:value="tableName"
                :options="tables.map((t) => ({ label: `${t.name}（${(t.columns || []).length} 列）`, value: t.name }))"
                placeholder="请先选择来源记录"
                :disabled="tables.length === 0"
                class="w-full"
                @change="onTableChange"
              />
              <div class="mt-1 text-xs text-gray-500">选择表后自动带入该表全部列；可手动增删。</div>
            </div>
          </div>

          <div class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
            <div>
              <div class="mb-1 text-xs text-gray-500">导出列（点击勾选）</div>
              <div class="flex min-h-16 flex-wrap gap-2 rounded border border-gray-200 p-2 dark:border-gray-700">
                <label
                  v-for="c in selectedTableColumns"
                  :key="c"
                  class="inline-flex cursor-pointer items-center gap-1 rounded-full border px-2 py-0.5 text-xs"
                  :class="selectedColumns.includes(c) ? 'border-primary bg-blue-50 dark:bg-blue-950' : 'border-gray-300 dark:border-gray-600'"
                >
                  <Checkbox :checked="selectedColumns.includes(c)" @change="onColToggle(c, $event)" />
                  {{ c }}
                </label>
                <span v-if="selectedTableColumns.length === 0" class="text-xs text-gray-500">
                  选择来源记录后自动带入推荐列
                </span>
              </div>
              <div class="mt-2 flex flex-wrap gap-2">
                <Button @click="addColumn">+ 添加自定义列</Button>
                <Button @click="selectAllCols">全选</Button>
                <Button @click="clearCols">清空</Button>
              </div>
            </div>
            <div>
              <div class="mb-1 text-xs text-gray-500">脱敏规则模板</div>
              <div class="flex gap-2">
                <Button
                  v-for="tpl in [
                    { key: 'minimal', label: '最小' },
                    { key: 'standard', label: '标准' },
                    { key: 'strict', label: '严格' },
                  ]"
                  :key="tpl.key"
                  :type="activeTemplate === tpl.key ? 'primary' : 'default'"
                  @click="applyTemplate(tpl.key)"
                >
                  {{ tpl.label }}
                </Button>
              </div>
              <div class="mt-1 text-xs text-gray-500">{{ tplDesc }}</div>
              <div class="mt-2">
                <div class="mb-1 text-xs text-gray-500">行数（1–2000）</div>
                <InputNumber v-model:value="rowCount" :min="1" :max="2000" />
              </div>
            </div>
          </div>

          <div class="mt-3">
            <div class="mb-1 text-xs text-gray-500">
              规则预览（每列最终脱敏含义）<span v-if="previewBusy" class="ml-1">计算中…</span>
            </div>
            <div class="flex flex-wrap gap-1 rounded border border-gray-200 p-2 dark:border-gray-700">
              <Tag v-for="c in selectedColumns" :key="c">
                {{ c }} → {{ MASK_LABEL[rulePreview[c] || 'none'] || rulePreview[c] || 'none' }}
              </Tag>
              <span v-if="selectedColumns.length === 0" class="text-xs text-gray-500">请先选择导出列…</span>
            </div>
          </div>

          <div class="mt-3">
            <div class="mb-1 text-xs text-gray-500">脱敏规则（JSON 高级编辑）</div>
            <Textarea v-model:value="maskRules" :rows="3" class="font-mono" @change="recalcRules" />
            <div class="mt-1 text-xs text-gray-500">
              mask=部分打码（138****1234）· hash=不可逆哈希 · drop=删除列 · fake=仿真替换 · none=不脱敏。
              也可先到「敏感发现与分级」用扫描结果一键生成建议规则。
            </div>
          </div>

          <div class="mt-3">
            <Button type="primary" :loading="exportBusy" @click="doExport">生成脱敏导出</Button>
          </div>
        </Card>

        <Card size="small" title="导出历史">
          <Table
            :columns="exportColumns"
            :data-source="exportsList"
            :loading="exportLoading"
            :pagination="{ pageSize: 10, showSizeChanger: false, showTotal }"
            :scroll="exportsList.length ? { x: 950 } : undefined"
            row-key="id"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'source'">
                {{ records.find((r) => String(r.id) === String(record.source_record_id))?.task_name || `备份记录 ${record.source_record_id}` }}
              </template>
              <template v-else-if="column.key === 'columns'">
                <span class="text-xs">{{ Array.isArray(record.columns) ? record.columns.join(', ') : record.columns || '-' }}</span>
              </template>
              <template v-else-if="column.key === 'rules'">
                <span class="text-xs">
                  {{ record.mask_rules && typeof record.mask_rules === 'object' ? Object.entries(record.mask_rules).map(([k, v]) => `${k}:${v}`).join(' ') : '-' }}
                </span>
              </template>
              <template v-else-if="column.key === 'created_at'">
                {{ formatDateTime(record.created_at) }}
              </template>
              <template v-else-if="column.key === 'actions'">
                <div class="flex gap-1">
                  <Button size="small" @click="downloadByUrl(api.dmExportDownloadUrl(record.id), `datamining-export-${record.id}.csv`)">
                    下载
                  </Button>
                  <Button size="small" danger @click="deleteExport(record)">删除</Button>
                </div>
              </template>
            </template>
          </Table>
        </Card>
      </TabPane>

      <!-- SQL 导出 -->
      <TabPane key="sql" tab="SQL 导出">
        <SqlExportPanel :allow-delete="false" />
      </TabPane>
    </Tabs>
  </PageContainer>
</template>
