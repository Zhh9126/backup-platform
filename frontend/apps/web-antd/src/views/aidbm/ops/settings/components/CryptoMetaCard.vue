<script lang="ts" setup>
/**
 * 系统设置 · 存储池加密密钥（KMS）+ 元数据库切换。
 */
import { onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  Modal,
  Select,
  Switch,
  Tag,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';

import { failBody } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsCryptoMeta' });

// ---- KMS ----
const kmsLoading = ref(false);
const kmsSaving = ref(false);
const kmsTesting = ref(false);
const kmsActive = ref(false);
const localKeySet = ref(false);
const kmsMsg = ref('');
const kmsTestMsg = ref('');
const kmsError = ref('');
const kms = reactive<Record<string, any>>({
  mode: 'local',
  pool_key: '',
  kms_provider: 'custom',
  kms_endpoint: '',
  kms_key_id: '',
  kms_access_key: '',
  kms_secret: '',
  local_fallback_key: '',
});

// ---- 元数据库 ----
const mdbLoading = ref(false);
const mdbBusy = ref(false);
const mdbBadge = ref('检测中…');
const mdbBadgeColor = ref('default');
const mdbResult = ref('');
const mdbError = ref('');
const mdbPlanOut = ref('');
const mdb = reactive<Record<string, any>>({
  backend: 'postgresql',
  host: '127.0.0.1',
  port: 5432,
  name: '',
  user: '',
  password: '',
  allow_missing: false,
});

const kmsProviders = [
  { value: 'custom', label: '自托管 / 通用' },
  { value: 'aws', label: 'AWS KMS' },
  { value: 'aliyun', label: '阿里云 KMS' },
  { value: 'tencent', label: '腾讯云 KMS' },
  { value: 'vault', label: 'HashiCorp Vault' },
];

async function loadKms(): Promise<void> {
  kmsLoading.value = true;
  try {
    const c = await api.getPoolCrypto();
    kms.mode = c?.mode || 'local';
    kmsActive.value = !!c?.active;
    localKeySet.value = !!c?.local_key_set;
    kms.kms_provider = c?.kms_provider || 'custom';
    kms.kms_endpoint = c?.kms_endpoint || '';
    kms.kms_key_id = c?.kms_key_id || '';
    kms.kms_access_key = c?.kms_access_key || '';
    kms.kms_secret = '';
    kms.local_fallback_key = '';
    kms.pool_key = '';
  } catch {
    // ignore
  } finally {
    kmsLoading.value = false;
  }
}

async function saveKms(): Promise<void> {
  kmsSaving.value = true;
  kmsError.value = '';
  kmsMsg.value = '';
  try {
    const payload: Record<string, any> = { mode: kms.mode };
    if (kms.mode === 'local') {
      payload.pool_key = kms.pool_key;
    } else {
      payload.kms_provider = kms.kms_provider;
      payload.kms_endpoint = kms.kms_endpoint;
      payload.kms_key_id = kms.kms_key_id;
      payload.kms_access_key = kms.kms_access_key;
      payload.kms_secret = kms.kms_secret;
      payload.local_fallback_key = kms.local_fallback_key;
    }
    const r = await api.savePoolCrypto(payload);
    if (failBody(r, '保存失败')) return;
    kmsMsg.value = r?.message || '已保存';
    kmsActive.value = true;
    if (r?.self_test && !r.self_test.ok) {
      kmsError.value = `自检提示: ${r.self_test.error || '未知'}`;
    }
    kms.pool_key = '';
    kms.kms_secret = '';
    kms.local_fallback_key = '';
    await loadKms();
  } catch (error) {
    kmsError.value = (error as Error).message || '保存失败';
  } finally {
    kmsSaving.value = false;
  }
}

async function testKms(): Promise<void> {
  kmsTesting.value = true;
  kmsTestMsg.value = '';
  try {
    const r = await api.testPoolCrypto({
      kms_provider: kms.kms_provider,
      kms_endpoint: kms.kms_endpoint,
      kms_key_id: kms.kms_key_id,
      kms_access_key: kms.kms_access_key,
      kms_secret: kms.kms_secret,
    });
    kmsTestMsg.value = r?.message || 'KMS 连通成功';
  } catch (error) {
    kmsTestMsg.value = (error as Error).message || 'KMS 测试失败';
  } finally {
    kmsTesting.value = false;
  }
}

function mdbCfg(): Record<string, any> {
  return {
    backend: mdb.backend,
    host: String(mdb.host || '').trim(),
    port: String(mdb.port || '').trim(),
    name: String(mdb.name || '').trim(),
    user: String(mdb.user || '').trim(),
    password: mdb.password || '',
  };
}

async function loadMdb(): Promise<void> {
  mdbLoading.value = true;
  try {
    const j = await api.getMetaDbStatus();
    if (j?.success === false) return;
    const kind = j?.backend || 'sqlite';
    mdbBadge.value = kind === 'sqlite' ? '当前：SQLite（本机）' : `当前：${kind} ${j?.host || ''}:${j?.port || ''}/${j?.name || ''}`;
    mdbBadgeColor.value = kind === 'sqlite' ? 'default' : 'success';
    if (j?.backend && j.backend !== 'sqlite') {
      mdb.backend = j.backend === 'postgresql' ? 'postgresql' : 'mysql';
      mdb.port = j.port || mdb.port;
    }
    if (j?.drivers) {
      const miss: string[] = [];
      if (!j.drivers.postgresql) miss.push('PostgreSQL(psycopg2)');
      if (!j.drivers.mysql) miss.push('MySQL(pymysql)');
      if (miss.length) mdbResult.value = `驱动缺失：${miss.join('、')}`;
    }
  } catch {
    // ignore
  } finally {
    mdbLoading.value = false;
  }
}

function onBackendChange(): void {
  mdb.port = mdb.backend === 'postgresql' ? 5432 : 3306;
}

async function mdbAction(action: 'test' | 'plan' | 'migrate' | 'rollback'): Promise<void> {
  mdbError.value = '';
  mdbBusy.value = true;
  mdbResult.value = action === 'test' ? '测试中…' : action === 'plan' ? '预检中…' : action === 'migrate' ? '切换中…' : '回切中…';
  if (action === 'plan') mdbPlanOut.value = '';
  try {
    let j: any;
    if (action === 'test') j = await api.metaDbTest(mdbCfg());
    else if (action === 'plan') j = await api.metaDbPlan(mdbCfg());
    else if (action === 'migrate') j = await api.metaDbMigrate(mdbCfg());
    else j = await api.metaDbRollback();
    if (j?.success === false) {
      mdbResult.value = '';
      mdbError.value = j.error || '操作失败';
      return;
    }
    if (action === 'test') {
      mdbResult.value = j?.message || '';
    } else if (action === 'plan') {
      mdbResult.value = '预检完成';
      const lines = (j?.tables || []).slice(0, 60).map(
        (t: any) => `${t.table}: 源 ${t.source} 行，目标表${t.target_exists ? '已存在' : '将创建'}`,
      );
      mdbPlanOut.value = `共 ${j?.table_count ?? 0} 张表。${lines.join('；')}`;
    } else if (action === 'migrate') {
      mdbResult.value = `切换完成：${j?.from} → ${j?.to}，${(j?.tables || []).length} 张表，共 ${j?.total_rows ?? 0} 行。`;
      mdbBadge.value = `当前：${j?.to}`;
      mdbBadgeColor.value = 'success';
    } else {
      mdbResult.value = `已回切到 SQLite：${(j?.tables || []).length} 张表，共 ${j?.total_rows ?? 0} 行。`;
      mdbBadge.value = '当前：SQLite（本机）';
      mdbBadgeColor.value = 'default';
    }
  } catch (error) {
    mdbError.value = (error as Error).message || '操作失败';
    mdbResult.value = '';
  } finally {
    mdbBusy.value = false;
  }
}

function confirmMigrate(): void {
  Modal.confirm({
    title: '执行元数据库切换',
    content: '将把元数据全量搬移到目标库并热切换（期间平台写入短暂阻塞）。确定继续？',
    okText: '切换',
    cancelText: '取消',
    onOk: () => mdbAction('migrate'),
  });
}

function confirmRollback(): void {
  Modal.confirm({
    title: '回切 SQLite',
    content: '回切前会先把当前后端数据全量搬回 SQLite 并校验。确定回切？',
    okText: '回切',
    cancelText: '取消',
    onOk: () => mdbAction('rollback'),
  });
}

onMounted(async () => {
  await loadKms();
  await loadMdb();
});
</script>

<template>
  <div class="space-y-3">
    <Card size="small" :loading="kmsLoading" title="存储池加密密钥（KMS）">
      <template #extra>
        <Tag>{{ kmsActive ? '已启用' : '未启用' }}</Tag>
      </template>
      <div class="text-xs text-gray-500">
        配置 AES-256-GCM 存储池加密的主密钥来源。备份任务勾选「存储池加密」后，落盘产物以密文存储。支持本地密钥库（平台托管主密钥，存于数据库，页面不回显明文）或外部 KMS。
        环境变量 BACKUP_POOL_KEY 优先级最高，会覆盖本页面配置。
      </div>
      <div class="mt-2 grid grid-cols-1 gap-3 md:grid-cols-3">
        <div>
          <div class="mb-1 text-xs text-gray-500">密钥来源</div>
          <Select
            v-model:value="kms.mode"
            :options="[
              { label: '本地密钥库', value: 'local' },
              { label: '外部 KMS', value: 'kms' },
            ]"
            class="w-full"
          />
        </div>
        <div v-if="kms.mode === 'local'" class="md:col-span-2">
          <div class="mb-1 text-xs text-gray-500">主密钥（明文填写一次，存库不回显）</div>
          <Input v-model:value="kms.pool_key" type="password" placeholder="建议 ≥16 位随机字符串" />
          <div class="mt-1 text-xs text-gray-500">{{ localKeySet ? '已保存主密钥（不回显明文）' : '尚未保存' }}</div>
        </div>
      </div>
      <div v-if="kms.mode === 'kms'" class="mt-2 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-xs text-gray-500">KMS 厂商</div>
          <Select v-model:value="kms.kms_provider" :options="kmsProviders" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">KMS Endpoint</div>
          <Input v-model:value="kms.kms_endpoint" placeholder="https://kms.your-intranet/decrypt" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">Key ID / 密钥句柄</div>
          <Input v-model:value="kms.kms_key_id" placeholder="如 alias/backup-pool-key" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">Access Key</div>
          <Input v-model:value="kms.kms_access_key" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">Secret（留空表示不修改）</div>
          <Input v-model:value="kms.kms_secret" type="password" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">本地回退主密钥</div>
          <Input v-model:value="kms.local_fallback_key" type="password" />
        </div>
        <div class="flex items-end gap-2">
          <Button :loading="kmsTesting" @click="testKms">测试 KMS 连通性</Button>
          <span class="text-xs text-gray-500">{{ kmsTestMsg }}</span>
        </div>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-2">
        <Button type="primary" :loading="kmsSaving" @click="saveKms">保存加密密钥配置</Button>
        <span class="text-xs text-gray-500">{{ kmsMsg }}</span>
      </div>
      <Alert v-if="kmsError" class="mt-2" type="error" show-icon :message="kmsError" />
    </Card>

    <Card size="small" :loading="mdbLoading" title="元数据库">
      <template #extra>
        <Tag :color="mdbBadgeColor">{{ mdbBadge }}</Tag>
      </template>
      <div class="text-xs text-gray-500">
        平台自身元数据默认存于本机 SQLite（零依赖）。数据量大或需要 HA 时，可切换为 PostgreSQL / MySQL：填入账号密码 → 测试连接 → 预检（建表+行数预览）→ 执行切换（全量搬移并逐表校验，切换即热生效）。原 SQLite 文件保留，可随时回切。
      </div>
      <div class="mt-2 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-xs text-gray-500">目标后端</div>
          <Select
            v-model:value="mdb.backend"
            :options="[
              { label: 'PostgreSQL', value: 'postgresql' },
              { label: 'MySQL / MariaDB', value: 'mysql' },
            ]"
            class="w-full"
            @change="onBackendChange"
          />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">主机</div>
          <Input v-model:value="mdb.host" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">端口</div>
          <InputNumber v-model:value="mdb.port" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">数据库名（需已创建）</div>
          <Input v-model:value="mdb.name" placeholder="如 aidbm" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">用户名</div>
          <Input v-model:value="mdb.user" autocomplete="off" />
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">密码</div>
          <Input v-model:value="mdb.password" type="password" autocomplete="new-password" />
        </div>
        <div class="flex items-end pb-1">
          <label class="flex items-center gap-2 text-xs">
            <Switch v-model:checked="mdb.allow_missing" size="small" /> 库不存在时自动创建（PG）
          </label>
        </div>
      </div>
      <div class="mt-2 flex flex-wrap items-center gap-2">
        <Button :disabled="mdbBusy" @click="mdbAction('test')">测试连接</Button>
        <Button :disabled="mdbBusy" @click="mdbAction('plan')">预检（建表+行数预览）</Button>
        <Button type="primary" :disabled="mdbBusy" :loading="mdbBusy" @click="confirmMigrate">执行切换</Button>
        <Button :disabled="mdbBusy" @click="confirmRollback">回切 SQLite</Button>
        <span class="text-xs text-gray-500">{{ mdbResult }}</span>
      </div>
      <Alert v-if="mdbError" class="mt-2" type="error" show-icon :message="mdbError" />
      <div v-if="mdbPlanOut" class="mt-2 rounded bg-gray-50 p-2 text-xs text-gray-600 dark:bg-gray-800 dark:text-gray-300">
        {{ mdbPlanOut }}
      </div>
    </Card>
  </div>
</template>
