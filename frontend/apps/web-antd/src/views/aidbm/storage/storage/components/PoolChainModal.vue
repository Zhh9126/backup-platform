<script lang="ts" setup>
/** 新建/编辑池复制作业链（旧 openPoolModal 动态弹窗）。 */
import { reactive, ref, watch } from 'vue';

import {
  Button,
  Input,
  InputNumber,
  message,
  Modal,
  Select,
  SelectOption,
} from 'ant-design-vue';

import { storageApi } from '#/api/aidbm/storage';
import { getApiErrorText, isApiError } from '#/utils/aidbm';

defineOptions({ name: 'StoragePoolChainModal' });

interface SiteRow {
  name: string;
  siteRole: string;
  targetId: string;
}

const props = defineProps<{ chainId: null | number; open: boolean }>();
const emit = defineEmits<{ 'update:open': [value: boolean]; saved: [] }>();

const saving = ref(false);
const targets = ref<any[]>([]);
const sites = ref<SiteRow[]>([]);
const form = reactive({
  enabled: true,
  mode: 'serial',
  name: '',
  retries: 3,
  retryInterval: 30,
});

function addSite() {
  sites.value = [...sites.value, { name: '', siteRole: 'production', targetId: '' }];
}

function removeSite(index: number) {
  sites.value = sites.value.filter((_, i) => i !== index);
}

async function init() {
  form.name = '';
  form.mode = 'serial';
  form.retries = 3;
  form.retryInterval = 30;
  form.enabled = true;
  sites.value = [{ name: '', siteRole: 'production', targetId: '' }];
  targets.value = [];
  try {
    const res: any = await storageApi.targets();
    targets.value = Array.isArray(res?.targets) ? res.targets : [];
  } catch {
    /* 请求层已提示 */
  }
  if (props.chainId) {
    try {
      const res: any = await storageApi.poolChain(props.chainId);
      if (isApiError(res)) {
        message.error(getApiErrorText(res, '读取链失败'));
        return;
      }
      const chain = res?.chain || {};
      form.name = chain.name || '';
      form.mode = chain.mode || 'serial';
      form.enabled = chain.enabled !== false && chain.enabled !== 0;
      form.retries = Number(chain.policy?.max_retries) || 3;
      form.retryInterval = Number(chain.policy?.retry_interval) || 30;
      const list = Array.isArray(chain.sites) ? chain.sites : [];
      sites.value = list.length
        ? list.map((s: any) => ({
            name: s.name || '',
            siteRole: s.site_role || 'production',
            targetId: s.target_id ? String(s.target_id) : '',
          }))
        : [{ name: '', siteRole: 'production', targetId: '' }];
    } catch {
      /* 请求层已提示 */
    }
  }
}

async function save() {
  const sitePayload = sites.value
    .map((s) => ({
      name: s.name.trim(),
      site_role: s.siteRole,
      target_id: Number(s.targetId || 0),
    }))
    .filter((s) => s.target_id > 0);
  const body = {
    enabled: form.enabled,
    mode: form.mode,
    name: form.name.trim(),
    policy: {
      max_retries: Number(form.retries) || 3,
      retry_interval: Number(form.retryInterval) || 30,
    },
    sites: sitePayload,
  };
  if (!body.name) {
    message.warning('请填写链名称');
    return;
  }
  saving.value = true;
  try {
    const res: any = props.chainId
      ? await storageApi.updatePoolChain(props.chainId, body)
      : await storageApi.createPoolChain(body);
    if (isApiError(res)) {
      message.error(getApiErrorText(res, '保存失败'));
      return;
    }
    message.success('已保存');
    emit('update:open', false);
    emit('saved');
  } catch {
    /* 请求层已提示 */
  } finally {
    saving.value = false;
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) void init();
  },
);
</script>

<template>
  <Modal
    :open="open"
    :confirm-loading="saving"
    :title="chainId ? '编辑池复制作业链' : '新建池复制作业链'"
    cancel-text="取消"
    ok-text="保存"
    width="760px"
    @cancel="emit('update:open', false)"
    @ok="save"
  >
    <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
      <div class="md:col-span-2">
        <div class="mb-1 text-sm">链名称 *</div>
        <Input v-model:value="form.name" placeholder="如 北京-上海-两地三中心" />
      </div>
      <div>
        <div class="mb-1 text-sm">复制模式</div>
        <Select v-model:value="form.mode" class="w-full">
          <SelectOption value="serial">逐级级联（serial）</SelectOption>
          <SelectOption value="parallel">扇出并行（parallel）</SelectOption>
        </Select>
      </div>
      <div>
        <div class="mb-1 text-sm">重试（次 / 间隔秒）</div>
        <div class="flex gap-2">
          <InputNumber v-model:value="form.retries" :min="1" class="w-20" />
          <InputNumber v-model:value="form.retryInterval" :min="1" class="w-20" />
        </div>
      </div>
    </div>

    <div class="mt-4">
      <div class="mb-1 text-sm">站点点位（按序构成 A → B → C 拓扑）</div>
      <div
        v-for="(site, index) in sites"
        :key="index"
        class="mb-2 flex flex-wrap items-center gap-2"
      >
        <span class="w-8 text-xs text-gray-500">S{{ index + 1 }}</span>
        <Select v-model:value="site.targetId" class="w-56">
          <SelectOption value="">— 选择存储目标 —</SelectOption>
          <SelectOption v-for="t in targets" :key="t.id" :value="String(t.id)">
            {{ t.name }}（{{ t.type }}）
          </SelectOption>
        </Select>
        <Select v-model:value="site.siteRole" class="w-36">
          <SelectOption value="production">生产中心</SelectOption>
          <SelectOption value="same_city">同城灾备</SelectOption>
          <SelectOption value="remote">异地灾备</SelectOption>
        </Select>
        <Input v-model:value="site.name" class="w-44" placeholder="站点名称（留空用目标名）" />
        <Button danger @click="removeSite(index)">×</Button>
      </div>
      <Button @click="addSite">+ 添加站点</Button>
    </div>
  </Modal>
</template>
