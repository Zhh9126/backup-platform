<script lang="ts" setup>
/**
 * 系统设置 · Webhooks 事件中心 / AccessKey 免密认证 / SNMP Trap 告警对接。
 */
import { onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  message,
  Modal,
  Switch,
  Table,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { formatDateTime } from '#/utils/aidbm';

import { failBody } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsWebhooksAccessSnmp' });

// ---- Webhooks ----
const wh = reactive<Record<string, any>>({ urls: '', secret: '', has_secret: false });
const whResult = ref('');
const whLoading = ref(false);
const whSaving = ref(false);

// ---- AccessKey ----
const akName = ref('');
const akRows = ref<any[]>([]);
const akLoading = ref(false);
const akError = ref('');
const akCreated = ref<Record<string, any> | null>(null);
const akCreating = ref(false);

// ---- SNMP ----
const snmp = reactive<Record<string, any>>({
  enabled: false,
  target: '',
  port: 162,
  community: 'public',
  enterprise: '1.3.6.1.4.1.60000',
});
const snmpResult = ref('');
const snmpResultOk = ref(true);
const snmpLoading = ref(false);
const snmpSaving = ref(false);
const snmpTesting = ref(false);

const akColumns = [
  { title: '#', dataIndex: 'id', key: 'id', width: 60 },
  { title: '名称', dataIndex: 'name', key: 'name' },
  { title: 'AccessKey', key: 'access_key' },
  { title: '状态', key: 'status', width: 90 },
  { title: '最近使用', key: 'last_used_at', width: 170 },
  { title: '操作', key: 'actions', width: 90 },
];

async function loadWebhooks(): Promise<void> {
  whLoading.value = true;
  try {
    const c = await api.getWebhooks();
    wh.urls = c?.urls || '';
    wh.has_secret = !!c?.has_secret;
    wh.secret = '';
  } catch {
    // ignore
  } finally {
    whLoading.value = false;
  }
}

async function saveWebhooks(test: boolean): Promise<void> {
  whSaving.value = true;
  whResult.value = '';
  try {
    const r = await api.saveWebhooks({
      urls: String(wh.urls || '').trim(),
      secret: String(wh.secret || '').trim(),
      test,
    });
    if (failBody(r, '保存失败')) return;
    whResult.value = test ? `测试事件送达端点数: ${r?.delivered ?? 0}` : '已保存';
    message.success(whResult.value);
    if (!test) await loadWebhooks();
  } catch (error) {
    whResult.value = `失败: ${(error as Error).message}`;
  } finally {
    whSaving.value = false;
  }
}

async function loadAk(): Promise<void> {
  akLoading.value = true;
  akError.value = '';
  try {
    const r = await api.getAccessKeys();
    akRows.value = Array.isArray(r?.data) ? r.data : [];
  } catch {
    akError.value = '加载失败（需安全保密管理权限）';
  } finally {
    akLoading.value = false;
  }
}

async function createAk(): Promise<void> {
  const name = akName.value.trim();
  if (!name) {
    message.warning('请填写名称');
    return;
  }
  akCreating.value = true;
  akCreated.value = null;
  try {
    const r = await api.createAccessKey(name);
    if (r?.success === false) {
      message.error(r?.message || '创建失败');
      return;
    }
    akCreated.value = r?.data || null;
    akName.value = '';
    await loadAk();
  } catch (error) {
    message.error(`创建失败: ${(error as Error).message}`);
  } finally {
    akCreating.value = false;
  }
}

function revokeAk(row: any): void {
  Modal.confirm({
    title: '吊销 AccessKey',
    content: '确认吊销该 AccessKey？使用它的外部系统将立即失去访问能力。',
    okText: '吊销',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.revokeAccessKey(row.id);
        if (failBody(r, '吊销失败')) return;
        message.success('已吊销');
        await loadAk();
      } catch (error) {
        message.error(`吊销失败: ${(error as Error).message}`);
      }
    },
  });
}

async function loadSnmp(): Promise<void> {
  snmpLoading.value = true;
  try {
    const r = await api.getSnmpConfig();
    if (r?.success === false) return;
    const c = r?.data || {};
    snmp.enabled = !!c.enabled;
    snmp.target = c.target || '';
    snmp.port = c.port || 162;
    snmp.community = c.community || 'public';
    snmp.enterprise = c.enterprise || '1.3.6.1.4.1.60000';
  } catch {
    // ignore（可能无权限）
  } finally {
    snmpLoading.value = false;
  }
}

function snmpPayload(): Record<string, any> {
  return {
    enabled: !!snmp.enabled,
    target: String(snmp.target || '').trim(),
    port: Number(snmp.port) || 162,
    community: String(snmp.community || '').trim() || 'public',
    enterprise: String(snmp.enterprise || '').trim() || '1.3.6.1.4.1.60000',
  };
}

function snmpSay(text: string, ok: boolean): void {
  snmpResult.value = text;
  snmpResultOk.value = ok;
}

async function saveSnmp(): Promise<void> {
  snmpSaving.value = true;
  try {
    const r = await api.saveSnmpConfig(snmpPayload());
    if (r?.success) snmpSay('已保存', true);
    else snmpSay(r?.message || '保存失败', false);
  } catch (error) {
    snmpSay(`保存失败: ${(error as Error).message}`, false);
  } finally {
    snmpSaving.value = false;
  }
}

async function testSnmp(): Promise<void> {
  snmpTesting.value = true;
  try {
    const r = await api.testSnmp(snmpPayload());
    if (r?.success) {
      snmpSay(`测试 trap 已发出（${r?.data?.bytes ?? 0} 字节 → ${r?.data?.target || ''}），请在网管侧确认接收`, true);
    } else {
      snmpSay(`发送失败: ${r?.message || r?.data?.detail || '未知'}`, false);
    }
  } catch (error) {
    snmpSay(`发送失败: ${(error as Error).message}`, false);
  } finally {
    snmpTesting.value = false;
  }
}

onMounted(async () => {
  await loadWebhooks();
  await loadAk();
  await loadSnmp();
});
</script>

<template>
  <div class="space-y-3">
    <Card size="small" :loading="whLoading" title="Webhooks 事件中心">
      <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
        <div class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">推送地址（多个用逗号分隔）</div>
          <Input v-model:value="wh.urls" placeholder="http://ops.example.com/hook,http://127.0.0.1:9000/hook" />
          <div class="mt-1 text-xs text-gray-500">
            事件：备份成功/失败、恢复、合成完成、克隆销毁、摆渡导入。POST JSON，含 X-BP-Signature（HMAC-SHA256）。
          </div>
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">签名密钥（可选）</div>
          <Input
            v-model:value="wh.secret"
            type="password"
            :placeholder="wh.has_secret ? '已配置，留空保持不变' : '可选：HMAC 签名密钥'"
          />
        </div>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-2">
        <Button type="primary" :loading="whSaving" @click="saveWebhooks(false)">保存</Button>
        <Button :loading="whSaving" @click="saveWebhooks(true)">发送测试事件</Button>
        <span class="text-xs text-gray-500">{{ whResult }}</span>
      </div>
    </Card>

    <Card size="small" title="AccessKey 免密认证">
      <div class="text-xs text-gray-500">
        密码周期轮换环境的外部系统接入：创建 AK/SK 对后，请求头携带 X-AK-Access-Key / X-AK-Timestamp / X-AK-Signature
        （签名 = hex(HMAC-SHA256(SK, "METHOD\npath\ntimestamp"))，±300 秒防重放）即可调用全部 API，SK 不上网可随时吊销。
      </div>
      <div class="mt-2 flex flex-wrap items-end gap-2">
        <div class="w-72">
          <div class="mb-1 text-xs text-gray-500">名称</div>
          <Input v-model:value="akName" placeholder="名称（如 CI 平台）" />
        </div>
        <Button type="primary" :loading="akCreating" @click="createAk">生成 AK/SK</Button>
      </div>
      <Alert
        v-if="akCreated"
        class="mt-2"
        type="success"
        show-icon
        message="请立即保存（仅此一次展示）"
      >
        <template #description>
          <div class="text-xs">
            AccessKey: <code>{{ akCreated.access_key }}</code>
            <br />
            SecretKey: <code>{{ akCreated.secret_key }}</code>
          </div>
        </template>
      </Alert>
      <Alert v-if="akError" class="mt-2" type="warning" show-icon :message="akError" />
      <Table
        class="mt-2"
        :columns="akColumns"
        :data-source="akRows"
        :loading="akLoading"
        :pagination="{ pageSize: 10, showSizeChanger: false }"
        :scroll="akRows.length ? { x: 800 } : undefined"
        row-key="id"
        size="small"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'access_key'"><code>{{ record.access_key }}</code></template>
          <template v-else-if="column.key === 'status'">
            <Tag :color="record.revoked ? 'default' : 'success'">{{ record.revoked ? '已吊销' : '启用' }}</Tag>
          </template>
          <template v-else-if="column.key === 'last_used_at'">
            {{ formatDateTime(record.last_used_at) }}
          </template>
          <template v-else-if="column.key === 'actions'">
            <Button v-if="!record.revoked" size="small" danger @click="revokeAk(record)">吊销</Button>
          </template>
        </template>
      </Table>
    </Card>

    <Card size="small" :loading="snmpLoading" title="SNMP Trap 告警对接">
      <div class="text-xs text-gray-500">
        启用后所有告警事件（备份失败/恢复完成/链路劣化等）同步发 SNMPv2c trap 到网管平台（Zabbix/NMS）。纯标准库实现零依赖；UDP fire-and-forget 不阻塞告警链路。
      </div>
      <div class="mt-2 grid grid-cols-2 gap-3 md:grid-cols-6">
        <div class="flex items-end pb-1">
          <label class="flex items-center gap-2 text-sm"><Switch v-model:checked="snmp.enabled" /> 启用</label>
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">网管地址</div>
          <Input v-model:value="snmp.target" placeholder="如 10.0.0.8 / nms.corp.local" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">端口</div>
          <InputNumber v-model:value="snmp.port" :min="1" :max="65535" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">Community</div>
          <Input v-model:value="snmp.community" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">企业 OID</div>
          <Input v-model:value="snmp.enterprise" />
        </div>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-2">
        <Button type="primary" :loading="snmpSaving" @click="saveSnmp">保存</Button>
        <Button :loading="snmpTesting" @click="testSnmp">发测试 Trap</Button>
        <span :class="['text-xs', snmpResultOk ? 'text-green-600' : 'text-red-600']">{{ snmpResult }}</span>
      </div>
    </Card>
  </div>
</template>
