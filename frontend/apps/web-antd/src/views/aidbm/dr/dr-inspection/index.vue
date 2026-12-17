<script lang="ts" setup>
/**
 * /dr-inspection — 容灾巡检：环境健康 / 数据复制状态 / DNS 运行状态。
 * 定时配置、立即巡检、记录列表、详情弹窗、CSV/XLSX 报表导出。深链 ?rid=<id>。
 */
import { computed, onMounted, reactive, ref } from 'vue';
import { useRoute } from 'vue-router';

import {
  Alert,
  Button,
  Input,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import * as drApi from '#/api/aidbm/dr';
import { PageContainer } from '#/components/aidbm';
import {
  asList,
  downloadByUrl,
  formatDateTime,
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { tablePagination } from '../_shared';

defineOptions({ name: 'AidbmDrInspection' });

const route = useRoute();

const cfgForm = reactive({ cron: '', enabled: '1' });
const cfgSaving = ref(false);
const cfgSaved = ref('');
const running = ref(false);
const records = ref<any[]>([]);
const listLoading = ref(false);
const page = ref(1);

const columns = [
  { title: '#', key: 'idx', width: 56 },
  { title: '结论', key: 'overall', width: 86 },
  { title: '链路', dataIndex: 'links_total', key: 'links_total', width: 70 },
  { title: '正常 / 警告 / 异常', key: 'counts', width: 150 },
  { title: '摘要', key: 'summary' },
  { title: '触发方式', key: 'triggered_by', width: 90 },
  { title: '时间', key: 'created_at', width: 150 },
  { title: '操作', key: 'actions', width: 130 },
];
const pagination = computed(() => ({
  ...tablePagination(10),
  current: page.value,
  total: records.value.length,
  onChange: (p: number) => {
    page.value = p;
  },
}));

function statusMeta(s: string): [string, string] {
  const m: Record<string, [string, string]> = {
    fail: ['error', '异常'],
    ok: ['success', '正常'],
    warn: ['warning', '警告'],
  };
  return m[s] || ['default', s || '-'];
}

async function loadCfg() {
  try {
    const d = await drApi.getDrInspectionConfig();
    cfgForm.enabled = d?.enabled ? '1' : '0';
    cfgForm.cron = d?.cron || '';
  } catch (e) {
    message.error(getErrorMessage(e));
  }
}
async function saveCfg() {
  cfgSaving.value = true;
  try {
    const res: any = await drApi.saveDrInspectionConfig({
      cron: cfgForm.cron.trim(),
      enabled: cfgForm.enabled === '1',
    });
    if (isApiError(res)) return message.error(getApiErrorText(res));
    cfgSaved.value = '已保存（调度已重载）';
    message.success('巡检配置已保存');
    setTimeout(() => {
      cfgSaved.value = '';
    }, 4000);
  } catch (e) {
    message.error(getErrorMessage(e, '保存失败'));
  } finally {
    cfgSaving.value = false;
  }
}

async function loadList() {
  listLoading.value = true;
  try {
    const d = await drApi.listDrInspections(100);
    records.value = asList(d);
  } catch (e) {
    message.error(getErrorMessage(e));
  } finally {
    listLoading.value = false;
  }
}

// 详情
const detailOpen = ref(false);
const detail = ref<any>(null);
const detailLoading = ref(false);
async function showDetail(rid: number) {
  detailOpen.value = true;
  detailLoading.value = true;
  detail.value = null;
  try {
    const d: any = await drApi.getDrInspection(rid);
    detail.value = d?.item || null;
  } catch (e) {
    message.error(getErrorMessage(e, '加载详情失败'));
  } finally {
    detailLoading.value = false;
  }
}
async function runNow() {
  running.value = true;
  try {
    const d: any = await drApi.runDrInspection();
    message.success(`巡检完成：${d?.item?.summary || ''}`);
    await loadList();
    if (d?.item?.id) await showDetail(d.item.id);
  } catch (e) {
    message.error(getErrorMessage(e, '巡检失败'));
  } finally {
    running.value = false;
  }
}
function removeRecord(rid: number) {
  Modal.confirm({
    content: '确认删除该巡检记录？',
    okText: '删除',
    okType: 'danger',
    onOk: async () => {
      try {
        const res = await drApi.deleteDrInspection(rid);
        if (isApiError(res)) return message.error(getApiErrorText(res));
        message.success('已删除');
        await loadList();
      } catch (e) {
        message.error(getErrorMessage(e, '删除失败'));
      }
    },
    title: '删除巡检记录',
  });
}
function exportDetail(format: 'csv' | 'xlsx') {
  if (detail.value?.id) downloadByUrl(drApi.drInspectionExportUrl(detail.value.id, format));
}
function activeSiteLabel(s: string) {
  if (s === 'standby') return '容灾环境';
  if (s === 'primary') return '生产环境';
  return '未知';
}
function triggerLabel(t: string) {
  if (t === 'schedule') return '定时';
  if (t === 'manual') return '手动';
  return t || '-';
}

onMounted(async () => {
  await Promise.all([loadCfg(), loadList()]);
  const rid = Number(route.query.rid || 0);
  if (rid > 0) await showDetail(rid);
});
</script>

<template>
  <PageContainer
    subtitle="巡检三块（重点容灾环境）：环境健康（生产可达 / 容灾可达）、数据复制状态（IO / SQL / 延迟）、DNS 运行状态（记录一致性）。支持定时自动巡检与报表导出。巡检=只读探测，不改任何配置。"
    title="容灾巡检"
  >
    <template #extra>
      <Button @click="$router.push('/dr')">容灾总览</Button>
      <Button :loading="running" type="primary" @click="runNow">立即巡检</Button>
    </template>

    <div class="mb-3 rounded border p-3">
      <div class="grid grid-cols-1 items-end gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-sm text-muted-foreground">定时自动巡检</div>
          <Select
            v-model:value="cfgForm.enabled"
            :options="[
              { label: '启用', value: '1' },
              { label: '停用', value: '0' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-sm text-muted-foreground">巡检周期（cron）</div>
          <Input v-model:value="cfgForm.cron" placeholder="0 8 * * *" />
        </div>
        <div>
          <Button :loading="cfgSaving" class="w-full" @click="saveCfg">保存配置</Button>
        </div>
        <div class="flex h-8 items-center text-xs text-muted-foreground">{{ cfgSaved }}</div>
      </div>
      <div class="mt-1 text-xs text-muted-foreground">5 段：分 时 日 月 周，默认每日 08:00。</div>
    </div>

    <div class="mb-2 text-sm font-semibold">巡检记录</div>
    <Table
      :columns="columns"
      :data-source="records"
      :loading="listLoading"
      :pagination="pagination"
      :scroll="records.length ? { x: 1000 } : undefined"
      row-key="id"
      size="small"
    >
      <template #emptyText>
        <div class="py-6 text-center text-sm text-muted-foreground">
          暂无巡检记录，点击「立即巡检」开始第一轮巡检
        </div>
      </template>
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'idx'">{{ record.id }}</template>
        <template v-else-if="column.key === 'overall'">
          <Tag :color="statusMeta(record.overall)[0]">{{ statusMeta(record.overall)[1] }}</Tag>
        </template>
        <template v-else-if="column.key === 'counts'">
          <span class="text-green-600">{{ record.ok_count }}</span> /
          <span class="text-amber-600">{{ record.warn_count }}</span> /
          <span class="text-red-600">{{ record.fail_count }}</span>
        </template>
        <template v-else-if="column.key === 'summary'">
          {{ record.summary || '-' }}
        </template>
        <template v-else-if="column.key === 'triggered_by'">
          {{ triggerLabel(record.triggered_by) }}
        </template>
        <template v-else-if="column.key === 'created_at'">
          {{ formatDateTime(record.created_at) }}
        </template>
        <template v-else-if="column.key === 'actions'">
          <Space :size="4">
            <Button size="small" @click="showDetail(record.id)">详情</Button>
            <Button danger size="small" @click="removeRecord(record.id)">删除</Button>
          </Space>
        </template>
      </template>
    </Table>

    <Modal v-model:open="detailOpen" :footer="null" :width="920" title="巡检详情">
      <template #title>
        巡检详情
        <span v-if="detail" class="ml-2 text-xs text-muted-foreground">
          巡检 {{ detail.id }} · {{ formatDateTime(detail.created_at) }}
        </span>
      </template>
      <div class="mb-2 flex justify-end gap-2">
        <Button @click="exportDetail('csv')">导出 CSV</Button>
        <Button @click="exportDetail('xlsx')">导出 Excel</Button>
      </div>
      <div v-if="detailLoading" class="py-6 text-center text-muted-foreground">加载中…</div>
      <template v-else-if="detail">
        <div class="mb-2 text-sm">
          <Tag :color="statusMeta(detail.overall)[0]">{{ statusMeta(detail.overall)[1] }}</Tag>
          <span class="ml-2 text-muted-foreground">
            {{ detail.summary || '' }} · 触发 {{ triggerLabel(detail.triggered_by) }}
          </span>
        </div>
        <div v-if="!(detail.detail || []).length" class="py-2 text-center text-sm text-muted-foreground">
          本轮无链路巡检明细
        </div>
        <div
          v-for="(lk, li) in detail.detail || []"
          :key="li"
          class="mb-2 rounded border p-2 text-sm"
        >
          <div class="mb-1 flex flex-wrap items-center gap-2">
            <b class="text-xs">{{ lk.name }}</b>
            <Tag :color="statusMeta(lk.overall)[0]">{{ statusMeta(lk.overall)[1] }}</Tag>
            <span class="ml-auto text-xs text-muted-foreground">
              承载：{{ activeSiteLabel(lk.active_site) }}
            </span>
          </div>
          <ul class="ml-4 list-disc text-xs">
            <li v-for="(c, ci) in lk.checks || []" :key="ci">
              <Tag :color="statusMeta(c.status)[0]">{{ statusMeta(c.status)[1] }}</Tag>
              {{ c.item }}
              <span v-if="c.message" class="text-muted-foreground">— {{ c.message }}</span>
            </li>
          </ul>
          <div v-if="lk.error" class="mt-1 text-xs text-red-600">{{ lk.error }}</div>
        </div>

        <div class="mt-3 mb-1 text-sm font-semibold">DNS 服务巡检</div>
        <div v-if="detail.dns_summary">
          <div class="mb-1 text-xs">
            服务状态：
            <Tag :color="detail.dns_summary.ok ? 'success' : 'error'">
              {{ detail.dns_summary.ok ? '正常' : '异常' }}
            </Tag>
            <span v-if="!(detail.dns_summary.records || []).length" class="text-muted-foreground">
              （无 A 记录或未部署 DNS）
            </span>
          </div>
          <Table
            v-if="(detail.dns_summary.records || []).length"
            :columns="[
              { title: '域名', dataIndex: 'domain', key: 'domain' },
              { title: '配置 IP', dataIndex: 'ip', key: 'ip' },
              { title: '实际解析', key: 'resolved' },
              { title: '一致', key: 'consistent', width: 80 },
            ]"
            :data-source="detail.dns_summary.records"
            :pagination="false"
            row-key="domain"
            size="small"
          >
            <template #bodyCell="{ column, record }">
              <template v-if="column.key === 'resolved'">
                {{ record.resolved || '解析失败' }}
              </template>
              <template v-else-if="column.key === 'consistent'">
                <Tag :color="record.consistent ? 'success' : 'error'">
                  {{ record.consistent ? '正常' : '异常' }}
                </Tag>
              </template>
            </template>
          </Table>
          <div v-if="(detail.dns_summary.errors || []).length" class="mt-1 text-xs text-red-600">
            <div v-for="(e, ei) in detail.dns_summary.errors" :key="ei">{{ e }}</div>
          </div>
        </div>
        <div v-else class="py-2 text-center text-xs text-muted-foreground">无 DNS 巡检数据</div>
      </template>
      <Alert v-else class="mt-2" message="未能获取巡检详情" type="warning" />
    </Modal>
  </PageContainer>
</template>
