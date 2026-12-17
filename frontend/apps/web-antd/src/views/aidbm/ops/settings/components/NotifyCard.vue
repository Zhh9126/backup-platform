<script lang="ts" setup>
/**
 * 系统设置 · 通知配置（邮件 SMTP + 短信 HTTP 网关）。
 */
import { onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  message,
  Select,
  Switch,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';

import { failBody, toastError } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsNotify' });

const loading = ref(false);
const saving = ref(false);
const testing = ref(false);
const resultMsg = ref('');
const resultOk = ref(true);
const pwStatus = ref('');

const cfg = reactive<Record<string, any>>({
  enabled: false,
  on_success: false,
  on_failure: true,
});
const email = reactive<Record<string, any>>({
  smtp_host: '',
  smtp_port: 465,
  smtp_user: '',
  smtp_password: '',
  from_addr: '',
  to: '',
  use_tls: true,
});
const sms = reactive<Record<string, any>>({
  gateway_url: '',
  method: 'GET',
  phones: '',
  params: '',
  headers: '',
});

function parseJsonField(value: string, label: string): Record<string, any> {
  const text = (value || '').trim();
  if (!text) return {};
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch (error) {
    throw new Error(`${label} JSON 格式错误: ${(error as Error).message}`);
  }
}

function collect(): Record<string, any> | null {
  try {
    const channels: any[] = [
      {
        type: 'email',
        smtp_host: email.smtp_host || '',
        smtp_port: Number(email.smtp_port) || 25,
        smtp_user: email.smtp_user || '',
        smtp_password: email.smtp_password || '',
        from_addr: email.from_addr || '',
        to: email.to || '',
        use_tls: !!email.use_tls,
      },
    ];
    const smsUrl = String(sms.gateway_url || '').trim();
    if (smsUrl) {
      channels.push({
        type: 'sms',
        gateway_url: smsUrl,
        method: sms.method || 'GET',
        phones: sms.phones || '',
        params: parseJsonField(sms.params, '短信参数'),
        headers: parseJsonField(sms.headers, '短信请求头'),
      });
    }
    return {
      enabled: !!cfg.enabled,
      on_success: !!cfg.on_success,
      on_failure: !!cfg.on_failure,
      channels,
    };
  } catch (error) {
    message.error((error as Error).message);
    return null;
  }
}

async function load(): Promise<void> {
  loading.value = true;
  try {
    const nc = await api.getNotifyConfig();
    if (failBody(nc, '加载通知配置失败')) return;
    cfg.enabled = !!nc?.enabled;
    cfg.on_success = !!nc?.on_success;
    cfg.on_failure = !!nc?.on_failure;
    const channels: any[] = Array.isArray(nc?.channels) ? nc.channels : [];
    const em = channels.find((c) => c.type === 'email') || {};
    email.smtp_host = em.smtp_host || '';
    email.smtp_port = em.smtp_port || 25;
    email.smtp_user = em.smtp_user || '';
    email.from_addr = em.from_addr || '';
    email.to = Array.isArray(em.to) ? em.to.join(', ') : em.to || '';
    email.use_tls = !!em.use_tls;
    email.smtp_password = '';
    pwStatus.value =
      em.smtp_host && em.smtp_user
        ? '已保存（页面不回显明文，留在 DB 加密）'
        : '尚未保存';
    const sm = channels.find((c) => c.type === 'sms') || {};
    sms.gateway_url = sm.gateway_url || '';
    sms.method = (sm.method || 'GET').toUpperCase();
    sms.phones = Array.isArray(sm.phones) ? sm.phones.join(', ') : sm.phones || '';
    sms.params = sm.params ? JSON.stringify(sm.params) : '';
    sms.headers = sm.headers ? JSON.stringify(sm.headers) : '';
  } catch (error) {
    toastError(error, '加载通知配置失败');
  } finally {
    loading.value = false;
  }
}

async function save(): Promise<void> {
  const payload = collect();
  if (!payload) return;
  saving.value = true;
  try {
    const r = await api.saveNotifyConfig(payload);
    if (failBody(r, '保存失败')) return;
    message.success('通知配置已保存');
    resultMsg.value = '';
  } catch (error) {
    toastError(error, '保存失败');
  } finally {
    saving.value = false;
  }
}

async function test(): Promise<void> {
  const host = String(email.smtp_host || '').trim();
  const user = String(email.smtp_user || '').trim();
  const to = String(email.to || '').trim();
  const smsUrl = String(sms.gateway_url || '').trim();
  const hasEmail = !!(host && user && to);
  const hasSms = !!smsUrl;
  if (!hasEmail && !hasSms) {
    message.warning('请先填写邮件（SMTP 主机/用户/收件人）或短信（网关 URL+手机号）配置');
    return;
  }
  if (hasEmail && (!host.includes('.') || /\s/.test(host))) {
    message.warning('SMTP 主机格式不对，应为 smtp.xxx.com 形式（不是邮箱地址）');
    return;
  }
  testing.value = true;
  resultMsg.value = '';
  try {
    const payload = collect();
    if (!payload) return;
    // 先保存当前表单（后端测试读取已保存配置）
    const saved = await api.saveNotifyConfig(payload);
    if (failBody(saved, '保存失败')) return;
    const r = await api.testNotifyConfig();
    if (r?.ok) {
      const per = (r.results || []).map((x: any) => `${x.type}${x.ok ? ' ✓' : ' ✗'}`).join(' / ');
      resultOk.value = true;
      resultMsg.value = `${r.message || '测试通知已发送'}${per ? ` [${per}]` : ''}`;
      message.success(resultMsg.value);
    } else {
      resultOk.value = false;
      resultMsg.value = `发送失败: ${r?.error || r?.message || '未知错误'}`;
      message.error(resultMsg.value);
    }
  } catch (error) {
    resultOk.value = false;
    resultMsg.value = `发送失败: ${(error as Error).message}`;
    toastError(error, '发送失败');
  } finally {
    testing.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <Card size="small" :loading="loading" title="通知配置">
    <template #extra>
      <span class="text-xs text-gray-500">备份/同步失败、巡检异常时，通过以下渠道第一时间告警</span>
    </template>
    <div class="mb-3 flex flex-wrap gap-4">
      <label class="flex items-center gap-2 text-sm"><Switch v-model:checked="cfg.enabled" /> 启用通知</label>
      <label class="flex items-center gap-2 text-sm"><Switch v-model:checked="cfg.on_success" /> 成功时通知</label>
      <label class="flex items-center gap-2 text-sm"><Switch v-model:checked="cfg.on_failure" /> 失败时通知</label>
    </div>
    <div class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
      <div>
        <div class="mb-1 text-xs text-gray-500">SMTP 主机</div>
        <Input v-model:value="email.smtp_host" placeholder="如 smtp.qq.com" />
        <div class="mt-1 text-xs text-gray-500">注意是 SMTP 服务器地址，不是邮箱地址本身</div>
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">端口</div>
        <InputNumber v-model:value="email.smtp_port" :min="1" :max="65535" class="w-full" />
        <div class="mt-1 text-xs text-gray-500">QQ/163/Gmail: 465(SSL) 或 587(STARTTLS)</div>
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">SMTP 用户</div>
        <Input v-model:value="email.smtp_user" placeholder="完整邮箱地址" />
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">SMTP 密码 / 授权码</div>
        <Input v-model:value="email.smtp_password" type="password" placeholder="留空表示不修改" />
        <div class="mt-1 text-xs text-gray-500">
          <span class="text-red-600">QQ/163/Gmail 必须用「授权码」，不是登录密码。</span>
          <span class="block">{{ pwStatus }}</span>
        </div>
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">发件人</div>
        <Input v-model:value="email.from_addr" placeholder="backup@your.com" />
      </div>
      <div class="md:col-span-2">
        <div class="mb-1 text-xs text-gray-500">收件人（逗号分隔）</div>
        <Input v-model:value="email.to" placeholder="ops@your.com, dba@your.com" />
      </div>
      <div class="flex items-end pb-1">
        <label class="flex items-center gap-2 text-sm"><Switch v-model:checked="email.use_tls" /> 使用 TLS/SSL（推荐）</label>
      </div>
    </div>

    <div class="mt-4 border-t pt-3">
      <div class="mb-1 text-xs font-semibold">短信渠道（通用 HTTP 短信网关）</div>
      <div class="mb-2 text-xs text-gray-500">
        适配企业内自建短信网关：URL 与参数模板中用 {phone} {title} {content} 占位符，网关返回 HTTP 2xx 即视为成功。
      </div>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
        <div class="xl:col-span-2">
          <div class="mb-1 text-xs text-gray-500">短信网关 URL</div>
          <Input v-model:value="sms.gateway_url" placeholder="如 http://sms-gw.inner:8080/send" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">请求方式</div>
          <Select
            v-model:value="sms.method"
            :options="[
              { label: 'GET', value: 'GET' },
              { label: 'POST(JSON)', value: 'POST' },
            ]"
            class="w-full"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">手机号（逗号分隔）</div>
          <Input v-model:value="sms.phones" placeholder="13800000001,13800000002" />
        </div>
        <div class="xl:col-span-2">
          <div class="mb-1 text-xs text-gray-500">参数模板（POST 为 JSON body；GET 为查询串）</div>
          <Input v-model:value="sms.params" placeholder='{"mobile":"{phone}","content":"{title} {content}"}' class="font-mono" />
        </div>
        <div class="xl:col-span-2">
          <div class="mb-1 text-xs text-gray-500">自定义请求头 JSON（可选）</div>
          <Input v-model:value="sms.headers" placeholder='{"X-API-Key":"xxxx"}' class="font-mono" />
        </div>
      </div>
    </div>

    <div class="mt-3 flex flex-wrap items-center gap-2">
      <Button type="primary" :loading="saving" @click="save">保存通知配置</Button>
      <Button :loading="testing" @click="test">发送测试通知（邮件+短信）</Button>
      <span class="text-xs text-gray-500">先「保存」再「测试」，失败会有具体错误提示</span>
    </div>
    <Alert
      v-if="resultMsg"
      class="mt-2"
      :type="resultOk ? 'success' : 'error'"
      show-icon
      :message="resultMsg"
    />
  </Card>
</template>
