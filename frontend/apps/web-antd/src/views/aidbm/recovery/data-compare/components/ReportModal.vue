<script lang="ts" setup>
/**
 * 数据对比报告明细 + 两步修复（dry-run 生成 SQL → 确认后在目标库执行）。
 */
import { computed, ref, watch } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Modal,
  Spin,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { downloadByUrl, formatDuration, getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import { DIFF_OP_LABELS } from '../../_shared/labels';

type Row = Record<string, any>;

const props = defineProps<{
  open: boolean;
  report: null | Row;
}>();

const emit = defineEmits<{
  repaired: [];
  'update:open': [value: boolean];
}>();

const selected = ref<Record<string, boolean>>({});
const repairPreview = ref<Array<Row> | null>(null);
const repairResult = ref<null | Row>(null);
const repairBusy = ref(false);

const tables = computed<Row[]>(() => {
  const raw = props.report?.tables_json;
  if (Array.isArray(raw)) return raw;
  if (typeof raw === 'string' && raw.trim()) {
    try {
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  }
  return [];
});

const summary = computed<Row>(() => {
  const raw = props.report?.summary_json;
  if (raw && typeof raw === 'object') return raw;
  if (typeof raw === 'string' && raw.trim()) {
    try {
      const parsed = JSON.parse(raw);
      return parsed && typeof parsed === 'object' ? parsed : {};
    } catch {
      return {};
    }
  }
  return {};
});

const diffRows = computed<Array<{ diff: Row; table: string }>>(() => {
  const out: Array<{ diff: Row; table: string }> = [];
  for (const t of tables.value) {
    const diffs = Array.isArray(t.diffs) ? t.diffs : [];
    for (const d of diffs) {
      if (d.repair && !String(d.repair).trim().startsWith('--')) {
        out.push({ diff: d, table: String(t.table || '') });
      }
    }
  }
  return out;
});

const selCount = computed(
  () => Object.values(selected.value).filter(Boolean).length,
);

const allSelected = computed(
  () =>
    diffRows.value.length > 0 &&
    diffRows.value.every(({ diff, table }) =>
      Boolean(selected.value[selKey(table, diff.pk)]),
    ),
);

const repairStatements = computed<Row[]>(() =>
  (repairPreview.value || []).flatMap((g: Row) =>
    Array.isArray(g.statements) ? g.statements : [],
  ),
);

const tableColumns: any[] = [
  { key: 'table', title: '表', width: 150 },
  { key: 'source_rows', title: '源行数', width: 80 },
  { key: 'target_rows', title: '目标行数', width: 80 },
  { key: 'rows', title: '行数', width: 80 },
  { key: 'checksum', title: '校验和', width: 80 },
  { key: 'diff', title: '差异', width: 70 },
  { key: 'detail', title: '说明' },
];

function selKey(table: string, pk: any): string {
  return `${table}|${pk}`;
}

function toggle(key: string) {
  selected.value = { ...selected.value, [key]: !selected.value[key] };
}

function selectAll() {
  const next: Record<string, boolean> = {};
  if (!allSelected.value) {
    for (const { diff, table } of diffRows.value) {
      next[selKey(table, diff.pk)] = true;
    }
  }
  selected.value = next;
}

function rowStr(row: any): string {
  if (!row) return '（无此行）';
  return `[${Array.isArray(row) ? row.join(', ') : String(row)}]`;
}

function diffInfo(op: any): { color: string; label: string } {
  return (
    DIFF_OP_LABELS[String(op)] || { color: 'default', label: String(op || '-') }
  );
}

function collectGroups(): Array<{ pks: string[]; table: string }> {
  const groups: Record<string, string[]> = {};
  for (const { diff, table } of diffRows.value) {
    if (selected.value[selKey(table, diff.pk)]) {
      (groups[table] = groups[table] || []).push(String(diff.pk));
    }
  }
  return Object.entries(groups).map(([table, pks]) => ({ pks, table }));
}

async function askRepair() {
  if (!props.report?.id) return;
  const groups = collectGroups();
  if (groups.length === 0) {
    message.warning('请先勾选要修复的差异行');
    return;
  }
  repairBusy.value = true;
  try {
    const out: Row[] = [];
    for (const g of groups) {
      const res: any = await recoveryApi.repairDataCompareReport(props.report.id, {
        confirm: false,
        pks: g.pks,
        table: g.table,
      });
      if (res?.success) {
        out.push({
          pks: g.pks,
          statements: res.data?.statements || [],
          table: g.table,
        });
      } else {
        message.error(res?.message || '获取修复 SQL 失败');
        return;
      }
    }
    repairPreview.value = out;
  } catch (error: any) {
    message.error(getErrorMessage(error, '请求异常'));
  } finally {
    repairBusy.value = false;
  }
}

async function doRepair() {
  if (!props.report?.id || !repairPreview.value) return;
  repairBusy.value = true;
  try {
    let executed = 0;
    let failed = 0;
    let ok = true;
    let msg = '';
    for (const g of repairPreview.value) {
      const res: any = await recoveryApi.repairDataCompareReport(props.report.id, {
        confirm: true,
        pks: g.pks,
        table: g.table,
      });
      if (res?.data) {
        executed += Number(res.data.executed || 0);
        failed += Number(res.data.failed || 0);
      }
      if (!res?.success) ok = false;
      msg = res?.message || msg;
    }
    repairResult.value = {
      executed,
      failed,
      message: msg,
      success: ok && failed === 0,
    };
    emit('repaired');
  } catch (error: any) {
    message.error(getErrorMessage(error, '执行异常'));
  } finally {
    repairBusy.value = false;
  }
}

function close() {
  emit('update:open', false);
}

function closeRepairPreview() {
  repairPreview.value = null;
}

function closeRepairResult() {
  repairResult.value = null;
  repairPreview.value = null;
}

function resetState() {
  selected.value = {};
  repairPreview.value = null;
  repairResult.value = null;
  repairBusy.value = false;
}

watch(
  () => [props.open, props.report?.id],
  ([open]) => {
    if (open) resetState();
  },
);

function exportReport(format: string) {
  if (!props.report?.id) return;
  downloadByUrl(recoveryApi.dataCompareExportUrl(props.report.id, format));
}
</script>

<template>
  <Modal
    :open="open"
    title="对比报告明细"
    :width="1000"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <Spin :spinning="repairBusy">
      <template v-if="report">
        <div class="mb-3 flex flex-wrap items-center gap-2">
          <Button @click="exportReport('xlsx')">导出 Excel</Button>
          <Button @click="exportReport('csv')">导出 CSV</Button>
          <Tag :color="report.status === 'success' ? 'success' : 'error'">
            {{ report.status }}
          </Tag>
          <span class="text-sm text-muted-foreground">{{ report.message || '' }}</span>
        </div>

        <div class="mb-3 grid grid-cols-2 gap-2 text-center md:grid-cols-5">
          <div class="rounded border p-2">
            <div class="text-lg font-semibold">{{ summary.tables_total || 0 }}</div>
            <div class="text-xs text-muted-foreground">对比表数</div>
          </div>
          <div class="rounded border p-2 text-success">
            <div class="text-lg font-semibold">{{ summary.tables_matched || 0 }}</div>
            <div class="text-xs text-muted-foreground">一致</div>
          </div>
          <div class="rounded border p-2 text-danger">
            <div class="text-lg font-semibold">{{ summary.tables_mismatched || 0 }}</div>
            <div class="text-xs text-muted-foreground">不一致</div>
          </div>
          <div class="rounded border p-2 text-warning">
            <div class="text-lg font-semibold">{{ summary.tables_failed || 0 }}</div>
            <div class="text-xs text-muted-foreground">失败</div>
          </div>
          <div class="rounded border p-2">
            <div class="text-lg font-semibold">{{ formatDuration(report.duration_sec) }}</div>
            <div class="text-xs text-muted-foreground">耗时</div>
          </div>
        </div>

        <div
          v-if="diffRows.length > 0"
          class="mb-2 flex flex-wrap items-center justify-between gap-2"
        >
          <div class="text-xs text-muted-foreground">
            已定位 {{ diffRows.length }} 处差异，勾选需修复的行
          </div>
          <div class="flex items-center gap-2">
            <Button @click="selectAll">
              {{ allSelected ? '全不选' : '全选' }}
            </Button>
            <Button
              :disabled="selCount === 0 || repairBusy"
              :loading="repairBusy"
              @click="askRepair"
            >
              修复选中差异（{{ selCount }}）…
            </Button>
          </div>
        </div>

        <Table
          :columns="tableColumns"
          :data-source="tables"
          :locale="{ emptyText: '暂无表级明细' }"
          :pagination="false"
          :row-key="(row: any) => row.table"
          :scroll="tables.length > 0 ? { x: 900 } : undefined"
          size="small"
        >
          <template #bodyCell="{ column, record }">
            <template v-if="column.key === 'table'">
              <span class="font-medium">{{ record.table }}</span>
            </template>
            <template v-else-if="column.key === 'source_rows'">
              {{ record.source_rows === null || record.source_rows === undefined ? '—' : record.source_rows }}
            </template>
            <template v-else-if="column.key === 'target_rows'">
              {{ record.target_rows === null || record.target_rows === undefined ? '—' : record.target_rows }}
            </template>
            <template v-else-if="column.key === 'rows'">
              <span v-if="record.rows_match === null || record.rows_match === undefined">—</span>
              <span v-else :class="record.rows_match ? 'text-success' : 'text-danger'">
                {{ record.rows_match ? '一致' : '不一致' }}
              </span>
            </template>
            <template v-else-if="column.key === 'checksum'">
              <span
                v-if="record.checksum_match === null || record.checksum_match === undefined"
              >—</span>
              <span v-else :class="record.checksum_match ? 'text-success' : 'text-danger'">
                {{ record.checksum_match ? '一致' : '不一致' }}
              </span>
            </template>
            <template v-else-if="column.key === 'diff'">
              {{ record.diff_count || (record.diffs && record.diffs.length) || record.sample_diff_count || 0 }}
            </template>
            <template v-else-if="column.key === 'detail'">
              <Tag :color="record.status === 'success' ? 'success' : record.status === 'failed' ? 'error' : 'warning'">
                {{ record.status }}
              </Tag>
              <span class="text-xs break-all">{{ record.message || '' }}</span>

              <details
                v-if="record.diffs && record.diffs.length > 0"
                class="mt-1"
                open
              >
                <summary class="cursor-pointer text-xs font-medium text-primary">
                  差异行明细（{{ record.diffs.length }} 条）
                </summary>
                <table class="mt-1 w-full border-collapse text-xs">
                  <thead>
                    <tr>
                      <th class="border p-1"></th>
                      <th class="border p-1">类型</th>
                      <th class="border p-1">主键</th>
                      <th class="border p-1">源端行</th>
                      <th class="border p-1">目标端行</th>
                      <th class="border p-1">修复 SQL</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr
                      v-for="(d, di) in record.diffs"
                      :key="`${record.table}-${d.pk}-${di}`"
                    >
                      <td class="border p-1 text-center">
                        <Checkbox
                          v-if="d.repair && !String(d.repair).trim().startsWith('--')"
                          :checked="Boolean(selected[selKey(record.table, d.pk)])"
                          @change="toggle(selKey(record.table, d.pk))"
                        />
                      </td>
                      <td class="border p-1">
                        <Tag :color="diffInfo(d.op).color">{{ diffInfo(d.op).label }}</Tag>
                      </td>
                      <td class="border p-1">{{ d.pk }}</td>
                      <td class="border p-1 break-all">{{ rowStr(d.source) }}</td>
                      <td class="border p-1 break-all">{{ rowStr(d.target) }}</td>
                      <td class="border p-1">
                        <code class="break-all">{{ d.repair || '—' }}</code>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </details>

              <details
                v-if="(!record.diffs || record.diffs.length === 0) && record.sample_diffs && record.sample_diffs.length > 0"
                class="mt-1"
              >
                <summary class="cursor-pointer text-xs text-primary">
                  抽样差异（前 {{ record.sample_diffs.length }}）
                </summary>
                <div class="mt-1 text-xs">
                  <div
                    v-for="(d, si) in record.sample_diffs"
                    :key="si"
                    class="break-all"
                  >
                    差异 {{ Number(si) + 1 }} 源: {{ rowStr(d.source) }} / 目标: {{ rowStr(d.target) }}
                  </div>
                </div>
              </details>
            </template>
            <template v-else>
              {{ record[column.dataIndex as string] ?? '-' }}
            </template>
          </template>
        </Table>

        <div class="mt-2 text-xs text-muted-foreground">
          修复仅作用于目标库（恢复端）；执行前会二次确认，修复后建议重新对比验证。
        </div>
      </template>
    </Spin>

    <template #footer>
      <Button @click="close">关闭</Button>
    </template>

    <!-- 修复确认（第二步） -->
    <Modal
      :open="Boolean(repairPreview) && !repairResult"
      :footer="null"
      ok-text="确认执行"
      title="修复确认（第二步）"
      :width="900"
      @cancel="closeRepairPreview"
    >
      <Alert
        class="mb-2"
        show-icon
        type="warning"
      >
        <template #message>
          即将在<b>目标库（恢复端）</b>执行 <b>{{ repairStatements.length }}</b> 条修复 SQL，源端（生产端）只读不受影响。请逐条核对后再确认。
        </template>
      </Alert>
      <Table
        :columns="[
          { dataIndex: 'table', key: 'table', title: '表', width: 140 },
          { dataIndex: 'pk', key: 'pk', title: '主键', width: 100 },
          { key: 'op', title: '类型', width: 90 },
          { dataIndex: 'sql', key: 'sql', title: '修复 SQL' },
        ]"
        :data-source="repairStatements"
        :pagination="false"
        :row-key="(row: any) => `${row.table}-${row.pk}-${row.sql}`"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'op'">
            <Tag :color="diffInfo(record.op).color">{{ diffInfo(record.op).label }}</Tag>
          </template>
          <template v-else-if="column.key === 'sql'">
            <code class="text-xs break-all">{{ record.sql }}</code>
          </template>
          <template v-else>
            {{ record[column.dataIndex as string] ?? '-' }}
          </template>
        </template>
      </Table>
      <div class="mt-3 flex justify-end gap-2">
        <Button @click="closeRepairPreview">取消</Button>
        <Button
          :disabled="repairStatements.length === 0"
          :loading="repairBusy"
          danger
          @click="doRepair"
        >
          确认执行（{{ repairStatements.length }} 条）
        </Button>
      </div>
    </Modal>

    <!-- 修复执行结果 -->
    <Modal
      :open="Boolean(repairResult)"
      :footer="null"
      title="修复执行结果"
      :width="720"
      @cancel="closeRepairResult"
    >
      <template v-if="repairResult">
        <Alert
          class="mb-2"
          :message="
            repairResult.message ||
            (repairResult.success ? '修复完成' : '修复存在失败项')
          "
          show-icon
          :type="repairResult.success ? 'success' : 'error'"
        />
        <div class="mb-3 text-sm">
          成功 {{ repairResult.executed || 0 }} 条 ｜ 失败 {{ repairResult.failed || 0 }} 条
        </div>
        <div class="flex justify-end">
          <Button type="primary" @click="closeRepairResult">关闭</Button>
        </div>
      </template>
    </Modal>
  </Modal>
</template>
