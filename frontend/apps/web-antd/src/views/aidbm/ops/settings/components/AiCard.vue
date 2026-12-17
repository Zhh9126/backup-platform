<script lang="ts" setup>
/**
 * 系统设置 · AI 预测告警配置 + AI 模型接入配置。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  message,
  Select,
  Switch,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';

import { failBody, toastError } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsAi' });

const loading = ref(false);

// AI 告警
const cfg = reactive<Record<string, any>>({
  enabled: true,
  min_risk_level_to_record: 'medium',
  notify_on: 'critical',
  ai_alert_interval_hours: 6,
});
const cfgSaving = ref(false);
const cfgError = ref('');

// AI 模型
const model = reactive<Record<string, any>>({
  enabled: false,
  provider: 'openai',
  endpoint: '',
  api_key: '',
  model_name: '',
  local_model_path: '',
  request_timeout_sec: 30,
  max_input_chars: 8000,
  prompt_template: '',
  bypass_proxy: true,
});
const apiKeySet = ref(false);
const presets = ref<Record<string, any>>({});
const modelSaving = ref(false);
const modelTesting = ref(false);
const modelError = ref('');
const testResult = ref<Record<string, any> | null>(null);
const testHint = ref('');
const status = ref<Record<string, any>>({});

const providerOptions = [
  { value: 'openai', label: 'OpenAI' },
  { value: 'moma', label: '中国移动 MoMA' },
  { value: 'zhipu', label: '智谱 Zhipu' },
  { value: 'qwen', label: '通义千问 Qwen' },
  { value: 'deepseek', label: 'DeepSeek' },
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'ollama', label: 'Ollama' },
  { value: 'local', label: '本地模型' },
  { value: 'custom', label: '自定义' },
];

const isLocal = computed(() => model.provider === 'local');
const modelExamples = computed<string[]>(() => {
  const ex = presets.value?.[model.provider]?.model_examples;
  return Array.isArray(ex) ? ex : [];
});

const statusBadge = computed(() => {
  const ms = status.value || {};
  if (!ms.configured) return { text: '未配置', color: 'default' };
  if (!ms.enabled) return { text: '已配置(未启用)', color: 'blue' };
  const last = ms.last_test;
  if (last && last.ok) return { text: '已连通', color: 'success' };
  if (last && !last.ok) return { text: '上次测试失败', color: 'error' };
  return { text: '已启用（未验证）', color: 'warning' };
});

function onProviderChange(): void {
  const provider = model.provider;
  if (provider !== 'local' && provider !== 'custom') {
    const preset = presets.value?.[provider];
    if (preset?.endpoint) {
      const cur = String(model.endpoint || '').trim();
      const isOtherPreset = Object.values(presets.value || {}).some(
        (p: any) => p?.endpoint && p.endpoint === cur,
      );
      if (!cur || isOtherPreset) model.endpoint = preset.endpoint;
    }
  }
}

function pickModel(name: string): void {
  model.model_name = name;
}

async function loadConfig(): Promise<void> {
  try {
    const c = await api.getAlertConfig();
    cfg.enabled = !!c?.enabled;
    cfg.min_risk_level_to_record = c?.min_risk_level_to_record || 'medium';
    cfg.notify_on = c?.notify_on || 'critical';
    cfg.ai_alert_interval_hours = c?.ai_alert_interval_hours || 6;
    const m = c?.ai_model || {};
    model.enabled = !!m.enabled;
    model.provider = m.provider || 'openai';
    model.endpoint = m.endpoint || '';
    model.model_name = m.model_name || '';
    model.api_key = '';
    apiKeySet.value = !!m.api_key_set;
    model.local_model_path = m.local_model_path || '';
    model.request_timeout_sec = Math.max(Number(m.request_timeout_sec || 30), 10);
    model.max_input_chars = m.max_input_chars || 8000;
    model.prompt_template = m.prompt_template || '';
    const bp = m.bypass_proxy;
    model.bypass_proxy = !(bp === false || bp === 'false' || bp === 0 || bp === '0');
    onProviderChange();
  } catch (error) {
    toastError(error, '加载 AI 配置失败');
  }
}

async function loadStatus(): Promise<void> {
  try {
    const ms = await api.getAiModelStatus();
    status.value = ms || {};
    if (ms?.provider_presets) presets.value = ms.provider_presets;
    if (ms?.api_key_set !== undefined) apiKeySet.value = !!ms.api_key_set;
  } catch {
    // 忽略
  }
}

async function saveCfg(): Promise<void> {
  cfgSaving.value = true;
  cfgError.value = '';
  try {
    const r = await api.saveAlertConfig({
      enabled: !!cfg.enabled,
      min_risk_level_to_record: cfg.min_risk_level_to_record,
      notify_on: cfg.notify_on,
      ai_alert_interval_hours: Number(cfg.ai_alert_interval_hours) || 6,
    });
    if (failBody(r, '保存失败')) {
      cfgError.value = '保存失败';
      return;
    }
    message.success('AI 告警配置已保存');
  } catch (error) {
    cfgError.value = (error as Error).message || '保存失败';
  } finally {
    cfgSaving.value = false;
  }
}

async function saveModel(): Promise<void> {
  modelSaving.value = true;
  modelError.value = '';
  try {
    const r = await api.saveAlertConfig({
      ai_model: {
        enabled: !!model.enabled,
        provider: model.provider,
        endpoint: model.endpoint,
        api_key: model.api_key,
        model_name: model.model_name,
        local_model_path: model.local_model_path,
        request_timeout_sec: Number(model.request_timeout_sec) || 30,
        max_input_chars: Number(model.max_input_chars) || 8000,
        prompt_template: model.prompt_template,
        bypass_proxy: model.bypass_proxy ? 'auto' : 'false',
      },
    });
    if (failBody(r, '保存失败')) {
      modelError.value = '保存失败';
      return;
    }
    message.success('AI 模型配置已保存');
    model.api_key = '';
    await loadConfig();
    await loadStatus();
  } catch (error) {
    modelError.value = (error as Error).message || '保存失败';
  } finally {
    modelSaving.value = false;
  }
}

async function testModel(): Promise<void> {
  modelTesting.value = true;
  modelError.value = '';
  testResult.value = null;
  testHint.value = '';
  try {
    const override: Record<string, any> = {
      endpoint: model.endpoint,
      model_name: model.model_name,
      provider: model.provider,
      request_timeout_sec: Number(model.request_timeout_sec) || 30,
      max_input_chars: Number(model.max_input_chars) || 8000,
      bypass_proxy: model.bypass_proxy ? 'auto' : 'false',
    };
    if (model.api_key) override.api_key = model.api_key;
    const r = await api.testAiModel(override);
    testResult.value = r || {};
    if (r?.ok) {
      testHint.value = '测试使用页面当前参数；请点击【保存模型配置】使其对 AI 助手与告警推理生效。';
      message.success(`连接成功！延迟 ${r.latency_ms ?? '-'}ms`);
    } else {
      message.error(`连接失败：${r?.error || '未知错误'}`);
    }
    await loadStatus();
  } catch (error) {
    toastError(error, '测试异常');
  } finally {
    modelTesting.value = false;
  }
}

onMounted(async () => {
  loading.value = true;
  await loadStatus();
  await loadConfig();
  loading.value = false;
});
</script>

<template>
  <div class="space-y-3">
    <Card size="small" :loading="loading" title="AI 预测告警配置">
      <div class="text-xs text-gray-500">
        规则 + 轻量统计引擎预测备份失败 / 存储将满 / 链路劣化 / 演练超期 / RPO 突破风险。配置也可在「AI 预测告警」页面修改。
      </div>
      <div class="mt-2 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-xs text-gray-500">启用 AI 预测</div>
          <div class="flex h-8 items-center"><Switch v-model:checked="cfg.enabled" /></div>
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">记录阈值（最低级别）</div>
          <Select
            v-model:value="cfg.min_risk_level_to_record"
            :options="['low', 'medium', 'high'].map((v) => ({ label: v, value: v }))"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">自动通知级别</div>
          <Select
            v-model:value="cfg.notify_on"
            :options="['medium', 'high', 'critical'].map((v) => ({ label: v, value: v }))"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">分析周期（小时）</div>
          <InputNumber v-model:value="cfg.ai_alert_interval_hours" :min="1" class="w-full" />
        </div>
      </div>
      <div class="mt-2 flex items-center gap-2">
        <Button type="primary" :loading="cfgSaving" @click="saveCfg">保存 AI 告警配置</Button>
        <span v-if="cfgError" class="text-xs text-red-600">{{ cfgError }}</span>
      </div>
    </Card>

    <Card size="small" :loading="loading" title="AI 模型接入配置">
      <template #extra>
        <Tag :color="statusBadge.color">{{ statusBadge.text }}</Tag>
      </template>
      <div class="text-xs text-gray-500">
        配置远程大模型 API 或本地模型路径，启用后 AI 预测引擎将调用模型进行深度推理；未启用或模型调用失败时自动降级到规则引擎。
      </div>
      <div class="mt-2 grid grid-cols-1 gap-3 md:grid-cols-3">
        <div>
          <div class="mb-1 text-xs text-gray-500">启用模型推理</div>
          <div class="flex h-8 items-center"><Switch v-model:checked="model.enabled" /></div>
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">厂商</div>
          <Select
            v-model:value="model.provider"
            :options="providerOptions"
            class="w-full"
            @change="onProviderChange"
          />
        </div>
        <div v-if="!isLocal && model.provider !== 'custom'">
          <div class="mb-1 text-xs text-gray-500">端点 URL（可手改）</div>
          <Input v-model:value="model.endpoint" placeholder="如 https://api.openai.com 或 http://localhost:11434" />
        </div>
        <div v-if="!isLocal">
          <div class="mb-1 text-xs text-gray-500">API Key（留空表示不修改已保存的密钥）</div>
          <Input v-model:value="model.api_key" type="password" placeholder="留空表示不修改" />
          <div class="mt-1 text-xs text-gray-500">{{ apiKeySet ? '已设置（不回显明文）' : '未设置' }}</div>
        </div>
        <div v-if="!isLocal">
          <div class="mb-1 text-xs text-gray-500">模型名</div>
          <Input v-model:value="model.model_name" placeholder="如 gpt-4o-mini / deepseek-chat / qwen2.5:7b" />
          <div v-if="modelExamples.length" class="mt-1 flex flex-wrap gap-1 text-xs">
            <span class="text-gray-500">快速选择：</span>
            <Button v-for="m in modelExamples" :key="m" type="link" size="small" @click="pickModel(m)">
              {{ m }}
            </Button>
          </div>
        </div>
        <div v-if="isLocal">
          <div class="mb-1 text-xs text-gray-500">本地模型路径</div>
          <Input v-model:value="model.local_model_path" placeholder="如 /data/models/qwen2.5-7b" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">请求超时（秒）</div>
          <InputNumber v-model:value="model.request_timeout_sec" :min="10" :max="120" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">最大输入字符</div>
          <InputNumber v-model:value="model.max_input_chars" :min="500" :max="50000" class="w-full" />
        </div>
        <div class="md:col-span-3">
          <label class="flex items-center gap-2 text-sm">
            <Switch v-model:checked="model.bypass_proxy" /> 内网端点直连（不走系统代理）——推荐勾选
          </label>
          <div class="mt-1 text-xs text-gray-500">
            系统若配置了 HTTP_PROXY/HTTPS_PROXY，内网大模型端点常被代理拦截；勾选后内网/明文 http 端点一律直连。
          </div>
        </div>
        <div class="md:col-span-3">
          <div class="mb-1 text-xs text-gray-500">自定义提示词模板（可选，留空用默认模板）</div>
          <Input.TextArea
            v-model:value="model.prompt_template"
            :rows="3"
            placeholder="可用占位符：{metric} {predicted_content} {basis_json} {details_json}"
          />
        </div>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-2">
        <Button type="primary" :loading="modelSaving" @click="saveModel">保存模型配置</Button>
        <Button :loading="modelTesting" @click="testModel">测试连接</Button>
        <span v-if="modelError" class="text-xs text-red-600">{{ modelError }}</span>
      </div>
      <Alert
        v-if="testResult"
        class="mt-2"
        :type="testResult.ok ? 'success' : 'error'"
        show-icon
        :message="testResult.ok
          ? `连接成功！延迟: ${testResult.latency_ms ?? '-'}ms，模型返回: ${String(testResult.sample_response || '(无响应内容)').substring(0, 100)}`
          : `连接失败: ${testResult.error || '未知错误'}${testResult.latency_ms ? `，延迟: ${testResult.latency_ms}ms` : ''}`"
      >
        <template v-if="testResult.hint || testHint" #description>
          <span class="text-xs text-gray-500">{{ testResult.hint || testHint }}</span>
        </template>
      </Alert>
    </Card>
  </div>
</template>
