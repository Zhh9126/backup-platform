<script lang="ts" setup>
/**
 * 存储介质总览（旧 /storage-media）：统一展示所有存储介质的状态 / 用量 / 最近备份。
 */
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';

import { Button, Input, message, Select, SelectOption, Tag } from 'ant-design-vue';

import { storageMediaApi } from '#/api/aidbm/storage';
import { PageContainer } from '#/components/aidbm';
import { formatBytes, formatDateTime } from '#/utils/aidbm';

defineOptions({ name: 'AidbmStorageMedia' });

const router = useRouter();

const loading = ref(false);
const rows = ref<any[]>([]);
const summary = ref<Record<string, any>>({});
const generatedAt = ref('');

const category = ref('');
const status = ref('');
const keyword = ref('');
const probing = ref('');

const STATUS: Record<string, { color: string; label: string }> = {
  error: { color: 'error', label: '异常' },
  ok: { color: 'success', label: '健康' },
  untested: { color: 'warning', label: '未测试' },
  disabled: { color: 'default', label: '已禁用' },
};

const filtered = computed(() => {
  const cat = category.value;
  const st = status.value;
  const kw = keyword.value.trim().toLowerCase();
  return rows.value.filter((r) => {
    if (cat && r.category !== cat) return false;
    if (st && r.status !== st) return false;
    if (kw) {
      const text = `${r.name || ''}${r.type_label || ''}${r.endpoint || ''}${r.bucket || ''}`.toLowerCase();
      if (!text.includes(kw)) return false;
    }
    return true;
  });
});

async function load() {
  loading.value = true;
  try {
    const res: any = await storageMediaApi.overview();
    rows.value = Array.isArray(res?.rows) ? res.rows : [];
    summary.value = res?.summary ?? {};
    generatedAt.value = res?.generated_at ?? '';
  } finally {
    loading.value = false;
  }
}

function probeTarget(row: any) {
  const btnKey = String(row.target_id);
  probing.value = btnKey;
  storageMediaApi
    .probe(row.target_id)
    .then((res: any) => {
      if (res && res.ok === false) {
        // 400 会被请求层 reject，这里只是 200 但 ok=false 的兜底
        message.error(res.message || '探测失败');
      } else {
        message.success(`探测成功：${res?.message || ''}`);
      }
      void load();
    })
    .catch(() => {
      /* 请求层已提示错误 */
    })
    .finally(() => {
      probing.value = '';
    });
}

function usagePct(row: any): number {
  const pct = Number(row.used_pct);
  return Number.isFinite(pct) ? Math.min(100, Math.max(0, pct)) : 0;
}
function usageBarColor(pct: number): string {
  if (pct >= 90) return '#dc2626';
  if (pct >= 75) return '#f59e0b';
  return '#16a34a';
}

onMounted(() => {
  void load();
});
</script>

<template>
  <PageContainer
    subtitle="所有存储介质的状态、用量与最近备份（一张表看全）"
    title="存储介质总览"
  >
    <template #tag>
      <Tag v-if="generatedAt">{{ formatDateTime(generatedAt) }}</Tag>
    </template>
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button :loading="loading" @click="load">刷新</Button>
        <Button @click="router.push('/storage')">存储池配置</Button>
      </div>
    </template>

    <div class="mb-4 grid grid-cols-2 gap-3 md:grid-cols-5">
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">介质总数</div>
        <div class="text-2xl font-semibold">{{ summary.total ?? 0 }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">健康</div>
        <div class="text-2xl font-semibold text-green-600">{{ summary.ok ?? 0 }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">异常</div>
        <div class="text-2xl font-semibold text-red-600">{{ summary.error ?? 0 }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">未测试</div>
        <div class="text-2xl font-semibold text-amber-500">{{ summary.untested ?? 0 }}</div>
      </div>
      <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
        <div class="text-xs text-gray-500">已采集用量</div>
        <div class="text-2xl font-semibold">
          {{ formatBytes(summary.total_used_bytes || 0) }}
          <span v-if="summary.total_capacity_bytes" class="text-sm font-normal text-gray-500">
            / {{ formatBytes(summary.total_capacity_bytes) }}
          </span>
        </div>
      </div>
    </div>

    <div class="mb-3 flex flex-wrap items-center gap-2">
      <Select
        v-model:value="category"
        class="w-40"
        placeholder="全部分类"
      >
        <SelectOption value="">全部分类</SelectOption>
        <SelectOption value="存储池">存储池</SelectOption>
        <SelectOption value="磁带库">磁带库</SelectOption>
      </Select>
      <Select v-model:value="status" class="w-40">
        <SelectOption value="">全部状态</SelectOption>
        <SelectOption value="ok">健康</SelectOption>
        <SelectOption value="error">异常</SelectOption>
        <SelectOption value="untested">未测试</SelectOption>
        <SelectOption value="disabled">已禁用</SelectOption>
      </Select>
      <Input
        v-model:value="keyword"
        allow-clear
        class="max-w-xs"
        placeholder="搜索名称 / 类型 / 地址"
      />
      <span class="ml-auto text-xs text-gray-500">
        显示 {{ filtered.length }} / {{ rows.length }} 个介质
      </span>
    </div>

    <div class="overflow-x-auto">
      <table class="w-full text-sm">
        <thead>
          <tr class="border-b border-gray-200 text-left text-gray-500 dark:border-gray-700">
            <th class="py-2 pr-3 font-medium">介质</th>
            <th class="py-2 pr-3 font-medium">分类</th>
            <th class="py-2 pr-3 font-medium">地址 / 桶</th>
            <th class="py-2 pr-3 font-medium">状态</th>
            <th class="min-w-44 py-2 pr-3 font-medium">用量</th>
            <th class="py-2 pr-3 font-medium">最近备份</th>
            <th class="py-2 text-right font-medium">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="loading">
            <td class="py-6 text-center text-gray-400" colspan="7">加载中…</td>
          </tr>
          <tr v-else-if="!filtered.length">
            <td class="py-6 text-center text-gray-400" colspan="7">
              {{
                rows.length
                  ? '没有符合筛选条件的介质'
                  : '尚未配置存储介质，请前往「存储池配置」新建'
              }}
            </td>
          </tr>
          <tr
            v-for="row in filtered"
            :key="row.key || row.target_id"
            class="border-b border-gray-100 align-top dark:border-gray-800"
          >
            <td class="py-2 pr-3">
              <div class="font-semibold">
                {{ row.name }}
                <Tag v-if="row.is_default" class="ml-1">默认</Tag>
              </div>
              <div class="text-xs text-gray-500">Tier {{ row.tier ?? '-' }}</div>
            </td>
            <td class="py-2 pr-3">
              <div>{{ row.category }}</div>
              <div class="text-xs text-gray-500">{{ row.type_label }}</div>
            </td>
            <td class="max-w-64 break-all py-2 pr-3 text-xs">
              {{ row.endpoint || '-' }}
              <span v-if="row.bucket"> · 桶:{{ row.bucket }}</span>
            </td>
            <td class="py-2 pr-3">
              <Tag :color="STATUS[row.status]?.color || 'default'">
                {{ row.status_text || STATUS[row.status]?.label || row.status }}
              </Tag>
            </td>
            <td class="py-2 pr-3">
              <template v-if="row.used_bytes === null || row.used_bytes === undefined">
                <span class="text-xs text-gray-500">{{ row.usage_note || '未采集' }}</span>
              </template>
              <template v-else>
                <div class="text-xs">
                  {{ formatBytes(row.used_bytes) }}
                  <span v-if="row.capacity_bytes"> / {{ formatBytes(row.capacity_bytes) }}</span>
                  <span v-if="row.used_pct !== null && row.used_pct !== undefined">
                    （{{ row.used_pct }}%）
                  </span>
                </div>
                <div
                  v-if="row.used_pct !== null && row.used_pct !== undefined"
                  class="mt-1 h-1.5 w-full overflow-hidden rounded bg-gray-200 dark:bg-gray-700"
                >
                  <div
                    class="h-full rounded"
                    :style="{
                      width: `${usagePct(row)}%`,
                      backgroundColor: usageBarColor(usagePct(row)),
                    }"
                  ></div>
                </div>
                <div class="text-[11px] text-gray-400">{{ row.usage_note || '' }}</div>
              </template>
            </td>
            <td class="py-2 pr-3">
              <template v-if="row.recent_backup && row.recent_backup.at">
                <div class="text-xs">{{ formatDateTime(row.recent_backup.at) }}</div>
                <div class="text-[11px] text-gray-500">
                  {{ row.recent_backup.task_name || '' }} ·
                  {{ formatBytes(row.recent_backup.size_bytes || 0) }}
                </div>
              </template>
              <span v-else class="text-xs text-gray-500">无记录</span>
            </td>
            <td class="whitespace-nowrap py-2 text-right">
              <Button
                class="mr-2"
                size="small"
                @click="router.push(row.detail_url || '/storage')"
              >
                配置
              </Button>
              <Button
                v-if="row.probe"
                :loading="probing === String(row.target_id)"
                size="small"
                @click="probeTarget(row)"
              >
                探测
              </Button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </PageContainer>
</template>
