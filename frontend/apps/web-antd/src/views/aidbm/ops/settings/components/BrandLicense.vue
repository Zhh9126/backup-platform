<script lang="ts" setup>
/**
 * 系统设置 · 品牌设置 + 商业授权与纳管配额。
 */
import { computed, onMounted, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  message,
  Modal,
  Select,
  Table,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { copyText } from '#/utils/aidbm';

import { toastError } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsBrandLicense' });

// ---- 品牌 ----
const brand = ref<Record<string, any>>({});
const brandMsg = ref('');
const brandOk = ref(true);
const brandName = ref('');
const brandTitle = ref('');
const savingText = ref(false);

// ---- 授权 ----
const license = ref<Record<string, any>>({});
const quotas = ref<any[]>([]);
const serverView = ref<Record<string, any>>({});
const licenseMsg = ref('');
const licenseMsgOk = ref(true);
const code = ref('');
const activating = ref(false);
const edition = ref('community');
const editionSaving = ref(false);
const licenseLoading = ref(false);

const quotaIcons: Record<string, string> = {
  netdev: '网络设备', database: '数据库', file: '文件',
  object_storage: '对象存储', vm: '虚拟机', ai_plan: 'AI 模型',
};

const editionOptions = [
  { label: '社区版（每类受控功能受上限限制）', value: 'community' },
  { label: '专业版（解除限额 · 未授权体验）', value: 'professional' },
];

const quotaList = computed(() => {
  const q = license.value?.quotas;
  if (!q || typeof q !== 'object') return quotas.value;
  return Object.keys(q).map((key) => ({ key, ...q[key] }));
});

const isLicensed = computed(() => !!license.value?.is_licensed);
const isProTrial = computed(() => license.value?.edition === 'professional_trial');

const serverColumns = [
  { title: '#', key: 'idx', width: 50 },
  { title: '主机', dataIndex: 'host', key: 'host' },
  { title: '来源', key: 'sources', width: 200 },
  { title: '备份任务数', dataIndex: 'task_count', key: 'task_count', width: 100 },
  { title: '库型', key: 'db_types', width: 150 },
  { title: '计入授权', key: 'billable', width: 130 },
];

const srcNames: Record<string, string> = {
  backup_task: '备份任务', ssh_host: 'SSH 主机', synology_device: '群晖设备',
  vm_hypervisor: '虚拟化平台', netdev_device: '网络设备',
};

function brandSay(text: string, ok: boolean): void {
  brandMsg.value = text;
  brandOk.value = ok;
}

function applyBrand(b: any): void {
  if (!b) return;
  brand.value = b;
  const d = b.defaults || {};
  brandName.value = b.name && b.name !== d.name ? b.name : '';
  brandTitle.value = b.title && b.title !== d.title ? b.title : '';
}

async function loadBrand(): Promise<void> {
  try {
    const r = await api.getBrand();
    if (r?.success === false) {
      brandSay(r.message || '品牌设置读取失败', false);
      return;
    }
    applyBrand(r?.data);
  } catch (error) {
    brandSay((error as Error).message || '品牌设置读取失败', false);
  }
}

async function onPickLogo(kind: 'login' | 'sidebar', event: Event): Promise<void> {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  if (file.size > 2 * 1024 * 1024) {
    brandSay(`图片超过 2MB 上限（当前 ${(file.size / 1024 / 1024).toFixed(2)} MB）`, false);
    return;
  }
  if (!/^image\/(png|jpeg|webp)$/i.test(file.type || '')) {
    brandSay('仅支持 PNG / JPG / WEBP 格式', false);
    return;
  }
  brandSay('上传中…', true);
  try {
    const r = await api.uploadBrandLogo(kind, file);
    if (r?.success === false) {
      brandSay(r.message || '上传失败', false);
      return;
    }
    applyBrand(r?.data?.brand);
    brandSay(`${r?.message || '已上传'}（刷新页面后生效）`, true);
  } catch (error) {
    toastError(error, '上传失败');
  } finally {
    input.value = '';
  }
}

function resetLogo(kind: 'login' | 'sidebar'): void {
  Modal.confirm({
    title: '恢复默认 Logo',
    content: '确定恢复为内置默认 Logo？',
    okText: '恢复',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.resetBrandLogo(kind);
        if (r?.success === false) {
          brandSay(r.message || '恢复失败', false);
          return;
        }
        applyBrand(r?.data?.brand);
        brandSay(`${r?.message || '已恢复默认'}（刷新页面后生效）`, true);
      } catch (error) {
        toastError(error, '恢复失败');
      }
    },
  });
}

async function saveText(): Promise<void> {
  savingText.value = true;
  try {
    const r = await api.saveBrandText({ name: brandName.value, title: brandTitle.value });
    if (r?.success === false) {
      brandSay(r.message || '保存失败', false);
      return;
    }
    applyBrand(r?.data?.brand);
    brandSay(`${r?.message || '已保存'}（刷新页面后生效）`, true);
  } catch (error) {
    toastError(error, '保存失败');
  } finally {
    savingText.value = false;
  }
}

function resetText(): void {
  Modal.confirm({
    title: '恢复默认品牌文字',
    content: '确定恢复默认品牌文字？',
    okText: '恢复',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.resetBrandText();
        if (r?.success === false) {
          brandSay(r.message || '恢复失败', false);
          return;
        }
        applyBrand(r?.data?.brand);
        brandSay(r.message || '已恢复默认', true);
      } catch (error) {
        toastError(error, '恢复失败');
      }
    },
  });
}

async function loadLicense(): Promise<void> {
  licenseLoading.value = true;
  try {
    const res = await api.getLicense();
    if (res?.code !== 0) {
      licenseSay(res?.error || res?.message || '加载授权失败', false);
      return;
    }
    license.value = res.data?.license || {};
    const q = res.data?.quotas;
    quotas.value = q && typeof q === 'object'
      ? Object.keys(q).map((k) => ({ key: k, ...q[k] }))
      : [];
    serverView.value = res.data?.server_view || {};
    edition.value = isProTrial.value ? 'professional' : 'community';
  } catch (error) {
    toastError(error, '加载授权失败');
  } finally {
    licenseLoading.value = false;
  }
}

function licenseSay(text: string, ok: boolean): void {
  licenseMsg.value = text;
  licenseMsgOk.value = ok;
}

async function copyMac(): Promise<void> {
  const mac = license.value?.primary_mac || '';
  if (!mac) return;
  const ok = await copyText(mac);
  if (ok) message.success(`物理 MAC 地址已复制：${mac}`);
  else message.warning('复制失败，请手动复制');
}

async function activate(): Promise<void> {
  const c = code.value.trim();
  if (!c) {
    licenseSay('请输入授权码后再执行激活', false);
    return;
  }
  activating.value = true;
  try {
    const res = await api.activateLicense(c);
    if (res?.code === 0) {
      licenseSay(`✓ ${res.msg || '激活成功'}`, true);
      message.success('永久企业版授权激活成功！');
      code.value = '';
      await loadLicense();
    } else {
      licenseSay(`激活失败: ${res?.error || res?.message || '未知错误'}`, false);
    }
  } catch (error) {
    toastError(error, '激活失败');
  } finally {
    activating.value = false;
  }
}

function deactivate(): void {
  Modal.confirm({
    title: '注销商业授权',
    content: `确定注销当前商业授权？注销后系统将回退为社区免费版，各模块每类重新受限最多纳管 ${license.value?.quota_limit ?? 100} 个设备/任务。`,
    okText: '注销',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const res = await api.deactivateLicense();
        if (res?.code === 0) {
          message.success('已注销商业授权，系统恢复为社区免费版。');
          await loadLicense();
        } else {
          message.error(`注销失败: ${res?.error || '未知异常'}`);
        }
      } catch (error) {
        toastError(error, '注销失败');
      }
    },
  });
}

async function saveEdition(): Promise<void> {
  editionSaving.value = true;
  try {
    const res = await api.setLicenseEdition(edition.value);
    message.success(res?.note || '版本已保存');
    await loadLicense();
  } catch (error) {
    toastError(error, '切换版本失败');
  } finally {
    editionSaving.value = false;
  }
}

onMounted(async () => {
  await loadBrand();
  await loadLicense();
});
</script>

<template>
  <div class="space-y-3">
    <Card size="small" title="品牌设置">
      <template #extra>
        <span class="text-xs text-gray-500">登录页与平台侧栏的 Logo、名称按此处展示（保存后刷新页面生效）</span>
      </template>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div class="rounded border border-gray-200 p-3 dark:border-gray-700">
          <div class="mb-2 text-sm font-semibold">登录页 Logo</div>
          <div class="flex h-28 items-center justify-center overflow-hidden rounded border border-dashed border-gray-300 dark:border-gray-600">
            <img v-if="brand.login_logo" :src="brand.login_logo" alt="登录页 Logo 预览" class="max-h-24 max-w-full object-contain" />
            <span v-else class="text-xs text-gray-400">当前使用内置默认图标</span>
          </div>
          <div class="mt-1 text-xs text-gray-500">支持 PNG / JPG / WEBP，单张不超过 2MB；建议宽度 ≤ 320px。</div>
          <div class="mt-2 flex flex-wrap gap-2">
            <label class="inline-flex h-8 cursor-pointer items-center rounded border border-gray-300 px-3 text-sm dark:border-gray-600">
              上传 Logo
              <input type="file" accept="image/png,image/jpeg,image/webp" class="hidden" @change="onPickLogo('login', $event)" />
            </label>
            <Button :disabled="!brand.login_logo" @click="resetLogo('login')">恢复默认</Button>
          </div>
        </div>
        <div class="rounded border border-gray-200 p-3 dark:border-gray-700">
          <div class="mb-2 text-sm font-semibold">页面左上角 Logo</div>
          <div class="flex h-28 items-center justify-center overflow-hidden rounded border border-dashed border-gray-300 dark:border-gray-600">
            <img v-if="brand.sidebar_logo" :src="brand.sidebar_logo" alt="侧栏 Logo 预览" class="max-h-24 max-w-full object-contain" />
            <span v-else class="text-xs text-gray-400">当前使用内置默认图标</span>
          </div>
          <div class="mt-1 text-xs text-gray-500">支持 PNG / JPG / WEBP，单张不超过 2MB；建议正方形 1:1。</div>
          <div class="mt-2 flex flex-wrap gap-2">
            <label class="inline-flex h-8 cursor-pointer items-center rounded border border-gray-300 px-3 text-sm dark:border-gray-600">
              上传 Logo
              <input type="file" accept="image/png,image/jpeg,image/webp" class="hidden" @change="onPickLogo('sidebar', $event)" />
            </label>
            <Button :disabled="!brand.sidebar_logo" @click="resetLogo('sidebar')">恢复默认</Button>
          </div>
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">侧栏品牌名称（≤32 字）</div>
          <Input v-model:value="brandName" :maxlength="32" :placeholder="`默认 ${brand.defaults?.name || 'AIDBM'}`" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">首页大标题（≤32 字）</div>
          <Input v-model:value="brandTitle" :maxlength="32" :placeholder="`默认 ${brand.defaults?.title || '仪表看板'}`" />
        </div>
      </div>
      <div class="mt-3 flex flex-wrap items-center gap-2">
        <Button type="primary" :loading="savingText" @click="saveText">保存文字</Button>
        <Button @click="resetText">恢复默认文字</Button>
        <span :class="['text-xs', brandOk ? 'text-green-600' : 'text-red-600']">{{ brandMsg }}</span>
      </div>
    </Card>

    <Card size="small" :loading="licenseLoading" title="系统商业授权与纳管配额">
      <template #extra>
        <Tag :color="isLicensed ? 'gold' : 'default'">
          {{ isLicensed ? '企业永久版' : isProTrial ? '专业版（未授权体验）' : '社区免费版' }}
        </Tag>
      </template>
      <Alert
        v-if="!isLicensed"
        class="mb-3"
        type="info"
        show-icon
        :message="isProTrial
          ? '未授权体验：限额已解除但徽标会标明未授权；正式对外请在下方录入商业授权码。'
          : `未激活商业授权 · 各项备份任务与网络设备每类上限为 ${license.quota_limit ?? 100} 个`"
      />
      <div class="mb-2 flex flex-wrap items-center gap-2 text-xs">
        <span class="text-gray-500">本机物理 MAC：</span>
        <code class="text-sm font-semibold">{{ license.primary_mac || '未检测到物理网卡' }}</code>
        <Button :disabled="!license.primary_mac" @click="copyMac">复制 MAC</Button>
        <template v-if="isLicensed">
          <span class="ml-2">授权客户: <b>{{ license.customer || '-' }}</b></span>
          <span>绑定 MAC: <code>{{ license.license_mac }}</code></span>
          <span>激活时间: {{ (license.activated_at || '').substring(0, 19) }}</span>
        </template>
      </div>

      <div v-if="!isLicensed" class="mb-3 flex flex-wrap items-end gap-2 rounded border border-gray-200 p-3 dark:border-gray-700">
        <div class="min-w-64 flex-1">
          <div class="mb-1 text-xs text-gray-500">录入永久企业授权码（格式 AIDBM-LIC1-...）</div>
          <Input v-model:value="code" placeholder="在此粘贴从授权发号平台生成的完整授权码..." class="font-mono" />
        </div>
        <Button type="primary" :loading="activating" @click="activate">验证并激活永久授权</Button>
        <div class="w-full">
          <div class="mb-1 text-xs text-gray-500">版本切换</div>
          <div class="flex gap-2">
            <Select v-model:value="edition" :options="editionOptions" class="w-80" />
            <Button :loading="editionSaving" @click="saveEdition">保存版本</Button>
          </div>
          <div class="mt-1 text-xs text-gray-500">
            已录入商业授权码时版本恒为企业永久版，此开关不生效。专业版为「未授权体验」：解除限额但徽标会标明未授权。
          </div>
        </div>
      </div>
      <div v-else class="mb-3">
        <Button danger @click="deactivate">注销当前授权</Button>
      </div>
      <div v-if="licenseMsg" :class="['mb-2 text-xs', licenseMsgOk ? 'text-green-600' : 'text-red-600']">
        {{ licenseMsg }}
      </div>

      <div class="mb-1 text-sm font-semibold">受控备份与纳管功能配额状态</div>
      <div class="mb-3 grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
        <div v-for="q in quotaList" :key="q.key" class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="flex items-center justify-between text-xs">
            <span class="font-semibold">{{ quotaIcons[q.key] || q.label || q.key }}</span>
            <Tag :color="isLicensed ? 'success' : q.used >= q.limit ? 'error' : 'default'">
              {{ q.used ?? 0 }} / {{ isLicensed ? '无限制' : (q.limit ?? '-') }}
            </Tag>
          </div>
          <div class="mt-1 h-1.5 overflow-hidden rounded bg-gray-200">
            <div
              class="h-full"
              :class="isLicensed ? 'bg-blue-500' : q.used >= q.limit ? 'bg-red-500' : 'bg-green-500'"
              :style="{ width: `${isLicensed ? 15 : Math.min(100, Math.round(((q.used || 0) * 100) / Math.max(1, q.limit || 100)))}%` }"
            ></div>
          </div>
          <div class="mt-1 text-xs text-gray-500">
            {{ isLicensed ? '终身不限' : q.used >= q.limit ? '已达上限' : `剩余: ${(q.limit || 0) - (q.used || 0)}` }}
          </div>
        </div>
      </div>

      <div class="mb-1 text-sm font-semibold">服务器计量（去重主机）</div>
      <div v-if="serverView && serverView.billable_count !== undefined" class="mb-2 grid grid-cols-1 gap-3 text-xs md:grid-cols-3">
        <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="text-gray-500">已保护服务器（去重）</div>
          <div class="text-lg font-semibold">{{ serverView.billable_count }} 台</div>
        </div>
        <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="text-gray-500">计量上限</div>
          <div class="font-semibold">
            {{ serverView.is_unlimited ? '企业授权 · 无限制' : `上限 ${serverView.limit} 台 · 剩余 ${serverView.remaining} 台` }}
          </div>
          <div class="text-gray-500">
            {{ serverView.metering_enabled ? '已启用按主机强校验' : '当前仅展示，未启用强校验' }}
          </div>
        </div>
        <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="text-gray-500">计量口径</div>
          <div>{{ serverView.note || '-' }}</div>
        </div>
      </div>
      <Table
        v-if="(serverView.servers || []).length"
        :columns="serverColumns"
        :data-source="serverView.servers || []"
        :pagination="{ pageSize: 10, showSizeChanger: false }"
        :scroll="(serverView.servers || []).length ? { x: 800 } : undefined"
        row-key="host"
        size="small"
      >
        <template #bodyCell="{ column, record, index }">
          <template v-if="column.key === 'idx'">{{ index + 1 }}</template>
          <template v-else-if="column.key === 'host'"><code>{{ record.host }}</code></template>
          <template v-else-if="column.key === 'sources'">
            {{ (record.sources || []).map((s: any) => srcNames[s] || s).join('、') }}
          </template>
          <template v-else-if="column.key === 'db_types'">
            {{ (record.db_types || []).join('、') || '-' }}
          </template>
          <template v-else-if="column.key === 'billable'">
            <Tag>{{ record.is_platform_self ? '平台自身 · 不计' : '计入' }}</Tag>
          </template>
        </template>
      </Table>
    </Card>
  </div>
</template>
