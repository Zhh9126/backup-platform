<script lang="ts" setup>
/**
 * 系统设置（旧 /settings，重页）。
 * 分组标签页：基础与品牌 / 通知与安全 / AI 与加密 / 集成与运维。
 * 覆盖：调度器与平台信息、品牌设置、商业授权、通知配置、高危操作防护、
 * 备份存储安全、数据安全摘要、强口令策略、首次登录改密、并发与带宽、
 * AI 告警与模型配置、KMS 存储池加密、元数据库、源端资源保护、Webhooks、
 * AccessKey、SNMP、角色与菜单权限。
 */
import { onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  message,
  Tabs,
  TabPane,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import { dbDisplayName } from '#/utils/aidbm';

import { toastError } from '../shared';
import AiCard from './components/AiCard.vue';
import BrandLicense from './components/BrandLicense.vue';
import CryptoMetaCard from './components/CryptoMetaCard.vue';
import FeatureAccessCard from './components/FeatureAccessCard.vue';
import NotifyCard from './components/NotifyCard.vue';
import SecurityBasics from './components/SecurityBasics.vue';
import SourceGuardCard from './components/SourceGuardCard.vue';
import WebhooksAccessSnmpCard from './components/WebhooksAccessSnmpCard.vue';

defineOptions({ name: 'AidbmOpsSettings' });

const activeTab = ref('base');
const schedLoading = ref(false);
const sched = reactive<Record<string, any>>({ running: false, jobs: [] });
const meta = ref<Record<string, any>>({});
const metaLoading = ref(false);

async function loadScheduler(): Promise<void> {
  schedLoading.value = true;
  try {
    const s = await api.getScheduler();
    sched.running = !!s?.running;
    sched.jobs = Array.isArray(s?.jobs) ? s.jobs : [];
  } catch (error) {
    toastError(error, '加载调度器状态失败');
  } finally {
    schedLoading.value = false;
  }
}

async function reloadScheduler(): Promise<void> {
  try {
    await api.reloadScheduler();
    message.success('调度已重新加载');
    await loadScheduler();
  } catch (error) {
    toastError(error, '重载调度失败');
  }
}

async function loadMeta(): Promise<void> {
  metaLoading.value = true;
  try {
    const m = await api.getMeta();
    meta.value = m || {};
  } catch {
    // ignore
  } finally {
    metaLoading.value = false;
  }
}

function dbTypesText(): string {
  const types: string[] = Array.isArray(meta.value?.db_types) ? meta.value.db_types : [];
  const names = meta.value?.display_names || {};
  return types.map((t) => dbDisplayName(t, names)).join('、') || '-';
}

onMounted(async () => {
  await Promise.all([loadScheduler(), loadMeta()]);
});
</script>

<template>
  <PageContainer
    title="系统设置"
    subtitle="调度状态、平台信息、品牌、授权、安全、AI、加密、集成与权限"
  >
    <template #extra>
      <div class="flex flex-wrap gap-2">
        <Button @click="loadScheduler">刷新调度</Button>
        <Button type="primary" :loading="schedLoading" @click="reloadScheduler">重新加载调度</Button>
      </div>
    </template>

    <div class="mb-3 grid grid-cols-1 gap-3 md:grid-cols-2">
      <Card size="small" :loading="schedLoading" title="调度器">
        <div class="text-sm">
          状态：<b :class="sched.running ? 'text-green-600' : 'text-red-600'">
            {{ sched.running ? '运行中' : '已停止' }}
          </b>
          <span class="ml-4">任务数：<b>{{ (sched.jobs || []).length }}</b></span>
        </div>
        <div class="mt-1 max-h-40 space-y-1 overflow-auto">
          <div v-for="j in sched.jobs || []" :key="j.id" class="text-xs text-gray-500">
            {{ j.id }}　下次：{{ j.next_run || '-' }}
          </div>
        </div>
      </Card>
      <Card size="small" :loading="metaLoading" title="平台信息">
        <div class="space-y-1 text-xs">
          <div>演示模式 DEMO_MODE：<b>{{ meta.demo_mode }}</b></div>
          <div>调度启用：<b>{{ meta.scheduler_enabled }}</b></div>
          <div>支持数据库：{{ dbTypesText() }}</div>
        </div>
      </Card>
    </div>

    <Tabs v-model:activeKey="activeTab">
      <TabPane key="base" tab="基础与品牌">
        <div class="space-y-3">
          <BrandLicense />
        </div>
      </TabPane>
      <TabPane key="security" tab="通知与安全">
        <div class="space-y-3">
          <NotifyCard />
          <SecurityBasics />
        </div>
      </TabPane>
      <TabPane key="ai" tab="AI 与加密">
        <div class="space-y-3">
          <AiCard />
          <CryptoMetaCard />
        </div>
      </TabPane>
      <TabPane key="ops" tab="集成与运维">
        <div class="space-y-3">
          <SourceGuardCard />
          <WebhooksAccessSnmpCard />
          <FeatureAccessCard />
        </div>
      </TabPane>
    </Tabs>

    <Alert
      class="mt-3"
      type="info"
      show-icon
      message="部分配置读取/保存要求对应权限（如安全保密管理员）与菜单归属；若返回 403，请向右上角管理员申请相应权限。"
    />
  </PageContainer>
</template>
