<script lang="ts" setup>
/**
 * 存储目标新增/编辑弹窗。
 * 按类型展示字段并提交与后端 api/storage.py 对齐的 payload；
 * 修正旧页 tape 保存取错 endpoint 的问题（使用 st_endpoint_tape + tape extra_options），
 * 并补充后端已支持的 dedup（去重仓库）新建入口。
 */
import { reactive, ref, watch } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  message,
  Modal,
  Select,
  SelectOption,
} from 'ant-design-vue';

import { storageApi } from '#/api/aidbm/storage';
import { getApiErrorText, getErrorMessage, isApiError } from '#/utils/aidbm';

defineOptions({ name: 'StorageTargetModal' });

const props = defineProps<{
  open: boolean;
  presetType?: string;
  targetId: null | number;
}>();

const emit = defineEmits<{
  'update:open': [value: boolean];
  saved: [];
}>();

const saving = ref(false);
const testing = ref(false);
const detailLoading = ref(false);
const testResult = ref('');
const testResultOk = ref(false);

function emptyForm() {
  return {
    accessKey: '',
    bucket: '',
    bucketSftp: '',
    enabled: true,
    endpointDedup: '',
    endpointFtp: '',
    endpointLocal: './backups',
    endpointMount: '',
    endpointS3: '',
    endpointSftp: '',
    endpointTape: '',
    isDefault: false,
    mediumMount: 'nfs',
    name: '',
    passiveFtp: true,
    poolKind: 'local',
    poolLock: 0,
    poolRetention: 0,
    portFtp: 21,
    portSftp: 22,
    prefix: '',
    prefixSftp: '',
    region: '',
    remark: '',
    remoteFtp: '',
    s3Scheme: 'auto',
    secretKey: '',
    storageClass: 'STANDARD_IA',
    tapeBlockKb: 64,
    tapeChanger: '',
    tapeMaxGb: 0,
    tapeStaging: '',
    timeoutFtp: 30,
    tlsFtp: false,
    type: '',
    userFtp: '',
    userSftp: 'root',
  };
}

const form = reactive(emptyForm());

function resetForm() {
  Object.assign(form, emptyForm());
  testResult.value = '';
  testResultOk.value = false;
}

function extraOf(d: any): Record<string, any> {
  const raw = d?.extra_options;
  if (raw && typeof raw === 'object') return raw;
  if (typeof raw === 'string' && raw) {
    try {
      return JSON.parse(raw);
    } catch {
      return {};
    }
  }
  return {};
}

async function init() {
  resetForm();
  if (props.targetId) {
    detailLoading.value = true;
    try {
      const d: any = await storageApi.target(props.targetId);
      if (isApiError(d)) {
        message.error(getApiErrorText(d, '读取存储目标失败'));
        return;
      }
      form.name = d.name || '';
      form.type = d.type || '';
      form.remark = d.remark || '';
      form.enabled = Boolean(d.enabled);
      form.isDefault = Boolean(d.is_default);
      form.poolKind = d.pool_kind || 'local';
      const pol = typeof d.pool_policy === 'object' && d.pool_policy ? d.pool_policy : {};
      form.poolRetention = Number(pol.retention_days) || 0;
      form.poolLock = Number(pol.lock_days) || 0;
      form.secretKey = '';
      const ex = extraOf(d);
      if (d.type === 'local') form.endpointLocal = d.endpoint || './backups';
      else if (d.type === 'dedup') form.endpointDedup = d.endpoint || '';
      else if (d.type === 'tape') {
        form.endpointTape = d.endpoint || '';
        form.tapeMaxGb = Number(ex.max_tape_gb) || 0;
        form.tapeChanger = ex.changer_device || '';
        form.tapeBlockKb = Number(ex.block_kb) || 64;
        form.tapeStaging = ex.staging_dir || '';
      } else if (d.type === 'sftp') {
        form.endpointSftp = d.endpoint || '';
        form.userSftp = d.username || d.access_key || 'root';
        form.bucketSftp = d.bucket || '';
        form.prefixSftp = d.prefix || '';
        form.portSftp = Number(ex.port) || 22;
      } else if (d.type === 'ftp') {
        form.endpointFtp = d.endpoint || '';
        form.portFtp = Number(ex.port) || 21;
        form.userFtp = d.username || d.access_key || 'anonymous';
        form.remoteFtp = ex.remote_path || '';
        form.timeoutFtp = Number(ex.timeout) || 30;
        form.passiveFtp = ex.passive !== false && ex.passive !== 0;
        form.tlsFtp = Boolean(ex.tls);
      } else if (d.type === 'mount') {
        form.endpointMount = d.endpoint || '';
        form.mediumMount = String(ex.medium || 'other');
      } else {
        form.endpointS3 = d.endpoint || '';
        form.region = d.region || '';
        form.accessKey = d.access_key || '';
        form.bucket = d.bucket || '';
        form.prefix = d.prefix || '';
        const ep = String(d.endpoint || '').toLowerCase();
        form.s3Scheme =
          ep.startsWith('http://') || ex.insecure
            ? 'http'
            : ep.startsWith('https://')
              ? 'https'
              : 'auto';
        if (ex.storage_class) form.storageClass = ex.storage_class;
      }
    } catch {
      /* 请求层已提示 */
    } finally {
      detailLoading.value = false;
    }
  } else if (props.presetType) {
    form.type = props.presetType;
    if (props.presetType === 'mount') form.mediumMount = 'nfs';
  }
}

function buildPayload(): { body?: Record<string, any>; error?: string } {
  const name = form.name.trim();
  const type = form.type;
  if (!name || !type) return { error: '名称和类型为必填项' };
  const data: Record<string, any> = {
    enabled: form.enabled ? 1 : 0,
    is_default: form.isDefault ? 1 : 0,
    name,
    pool_kind: form.poolKind || 'local',
    pool_policy: {
      lock_days: Number(form.poolLock) || 0,
      retention_days: Number(form.poolRetention) || 0,
    },
    remark: form.remark.trim(),
    type,
  };
  if (type === 'local') {
    data.endpoint = form.endpointLocal.trim() || './backups';
  } else if (type === 'dedup') {
    data.endpoint = form.endpointDedup.trim();
    if (!data.endpoint) return { error: '请填写去重仓库目录' };
  } else if (type === 'tape') {
    data.endpoint = form.endpointTape.trim();
    if (!data.endpoint) return { error: '请填写磁带设备 / 模拟带库目录' };
    data.extra_options = {
      block_kb: Number(form.tapeBlockKb) || 64,
      changer_device: form.tapeChanger.trim(),
      max_tape_gb: Number(form.tapeMaxGb) || 0,
      staging_dir: form.tapeStaging.trim(),
      verify_after_write: 1,
    };
  } else if (type === 'sftp') {
    data.endpoint = form.endpointSftp.trim();
    if (!data.endpoint) return { error: '请填写 SSH 主机地址' };
    data.username = form.userSftp.trim() || 'root';
    data.bucket = form.bucketSftp.trim();
    data.prefix = form.prefixSftp.trim();
    data.secret_key = form.secretKey;
    data.extra_options = { port: Number(form.portSftp) || 22 };
  } else if (type === 'ftp') {
    data.endpoint = form.endpointFtp.trim();
    if (!data.endpoint) return { error: '请填写 FTP 主机地址' };
    const username = form.userFtp.trim() || 'anonymous';
    data.username = username;
    data.access_key = username;
    data.secret_key = form.secretKey;
    data.extra_options = {
      passive: form.passiveFtp ? 1 : 0,
      port: Number(form.portFtp) || 21,
      remote_path: form.remoteFtp.trim(),
      timeout: Number(form.timeoutFtp) || 30,
      tls: form.tlsFtp ? 1 : 0,
    };
  } else if (type === 'mount') {
    data.endpoint = form.endpointMount.trim();
    if (!data.endpoint) return { error: '请填写挂载路径' };
    data.extra_options = { medium: form.mediumMount || 'other' };
  } else {
    // minio / s3
    let ep = form.endpointS3.trim();
    if (form.s3Scheme === 'http' || form.s3Scheme === 'https') {
      ep = ep.replace(/^https?:\/\//i, '');
      ep = `${form.s3Scheme}://${ep}`;
    }
    data.endpoint = ep;
    data.region = form.region.trim();
    data.access_key = form.accessKey.trim();
    data.bucket = form.bucket.trim();
    data.prefix = form.prefix.trim();
    data.secret_key = form.secretKey;
    const extraOpts: Record<string, any> = {};
    if (type === 's3') extraOpts.storage_class = form.storageClass;
    if (form.s3Scheme === 'http') extraOpts.insecure = true;
    data.extra_options = extraOpts;
  }
  if (!props.targetId && ['minio', 's3', 'sftp'].includes(type) && !data.secret_key) {
    return { error: '新建 MinIO/S3/SFTP 存储需填写密码或 Secret Key' };
  }
  return { body: data };
}

async function save() {
  const built = buildPayload();
  if (built.error || !built.body) {
    message.warning(built.error || '请检查表单');
    return;
  }
  saving.value = true;
  try {
    let res: any;
    if (props.targetId) {
      res = await storageApi.updateTarget(props.targetId, built.body);
      if (isApiError(res)) {
        message.error(getApiErrorText(res, '保存失败'));
        return;
      }
      message.success(`已更新: ${built.body.name}`);
    } else {
      res = await storageApi.createTarget(built.body);
      if (isApiError(res)) {
        message.error(getApiErrorText(res, '创建失败'));
        return;
      }
      message.success(`已创建: ${built.body.name} ${res?.id ?? ''}`);
    }
    emit('update:open', false);
    emit('saved');
  } catch {
    /* 请求层已提示 */
  } finally {
    saving.value = false;
  }
}

async function testConnection() {
  if (!props.targetId) {
    message.warning('请先保存再测试');
    return;
  }
  testing.value = true;
  testResult.value = '';
  try {
    const body = form.secretKey ? { secret_key: form.secretKey } : {};
    const r: any = await storageApi.testTarget(props.targetId, body);
    if (r?.ok) {
      testResultOk.value = true;
      testResult.value = `连接成功${r.message ? `：${r.message}` : ''}${r.ms !== null && r.ms !== undefined ? ` · ${r.ms}ms` : ''}`;
      message.success('连接成功');
    } else {
      testResultOk.value = false;
      testResult.value = `连接失败：${r?.message || ''}`;
      message.error(`连接失败: ${r?.message || ''}`);
    }
  } catch (error) {
    testResultOk.value = false;
    testResult.value = `测试异常：${getErrorMessage(error)}`;
  } finally {
    testing.value = false;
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
    :title="targetId ? `编辑存储目标 - ${form.name}` : '新增存储目标'"
    cancel-text="取消"
    ok-text="保存"
    width="880px"
    @cancel="emit('update:open', false)"
    @ok="save"
  >
    <div v-if="detailLoading" class="py-6 text-center text-gray-400">加载中…</div>
    <template v-else>
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">名称 *</div>
          <Input v-model:value="form.name" placeholder="如 生产MinIO集群" />
        </div>
        <div>
          <div class="mb-1 text-sm">存储类型 *</div>
          <Select v-model:value="form.type" class="w-full">
            <SelectOption value="">— 请选择 —</SelectOption>
            <SelectOption value="minio">MinIO 热存储 (L1)</SelectOption>
            <SelectOption value="s3">S3 冷存储 (L2)</SelectOption>
            <SelectOption value="sftp">SFTP / NAS (L2)</SelectOption>
            <SelectOption value="ftp">FTP / FTPS</SelectOption>
            <SelectOption value="mount">外挂存储 / NFS挂载点</SelectOption>
            <SelectOption value="local">本地存储 (L3)</SelectOption>
            <SelectOption value="tape">磁带库 (D2T 归档)</SelectOption>
            <SelectOption value="dedup">去重仓库 (Dedup)</SelectOption>
          </Select>
        </div>
      </div>

      <!-- 本地存储 -->
      <div v-if="form.type === 'local'" class="mt-3 grid grid-cols-1 gap-3">
        <div>
          <div class="mb-1 text-sm">存储路径</div>
          <Input v-model:value="form.endpointLocal" placeholder="/data/backups 或 C:\backups" />
          <div class="text-xs text-gray-500">备份文件的本地根目录，需确保进程有读写权限。</div>
        </div>
      </div>

      <!-- 去重仓库 -->
      <div v-if="form.type === 'dedup'" class="mt-3 grid grid-cols-1 gap-3">
        <div>
          <div class="mb-1 text-sm">去重仓库目录 *</div>
          <Input v-model:value="form.endpointDedup" placeholder="/data/backups/dedup-store" />
          <div class="text-xs text-gray-500">
            内容寻址去重仓库根目录（CDC 变长块 + SHA-256），跨备份集全局去重。
          </div>
        </div>
      </div>

      <!-- SFTP/NAS -->
      <div v-if="form.type === 'sftp'" class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">SSH 主机地址 *</div>
          <Input v-model:value="form.endpointSftp" placeholder="192.168.1.10 或 nas.example.com" />
        </div>
        <div>
          <div class="mb-1 text-sm">SSH 端口</div>
          <InputNumber v-model:value="form.portSftp" :min="1" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">SSH 用户名 *</div>
          <Input v-model:value="form.userSftp" placeholder="root" />
        </div>
        <div>
          <div class="mb-1 text-sm">SSH 密码</div>
          <Input
            v-model:value="form.secretKey"
            autocomplete="new-password"
            placeholder="新建必填；编辑留空=不修改"
            type="password"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">远端备份根目录 *</div>
          <Input v-model:value="form.bucketSftp" placeholder="/volume1/backup（群晖共享文件夹对应的实际路径）" />
          <div class="text-xs text-gray-500">
            对接群晖 NAS：控制面板 → 终端机和 SNMP → 启用 SSH（DSM 7 默认禁止 root 直连，请使用 admin 等管理员账号）；目录需对该账号可写。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">子路径前缀（可选）</div>
          <Input v-model:value="form.prefixSftp" placeholder="aidbm" />
        </div>
      </div>

      <!-- 磁带库 -->
      <div v-if="form.type === 'tape'" class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div class="md:col-span-4">
          <div class="mb-1 text-sm">磁带设备 / 模拟带库目录 *</div>
          <Input v-model:value="form.endpointTape" placeholder="/dev/nst0（真实磁带）或 /data/tapelibrary（目录模拟）" />
          <div class="text-xs text-gray-500">
            真实磁带：优先填 /dev/tape/by-id/...-nst 持久化非回绕节点（或 /dev/nst0）；容器部署需 --device 透传并自带 mt-st/mtx/lsscsi。目录模拟：每盘带为 tape_NNN.tar（容量满自动开新带）。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">单盘容量上限 (GB)</div>
          <InputNumber v-model:value="form.tapeMaxGb" :min="0" class="w-full" />
          <div class="text-xs text-gray-500">仅目录模拟模式生效；0=不限。</div>
        </div>
        <div>
          <div class="mb-1 text-sm">机械手设备 (mtx)</div>
          <Input v-model:value="form.tapeChanger" placeholder="/dev/sg2 或 /dev/tape/by-id/..." />
        </div>
        <div>
          <div class="mb-1 text-sm">流式块大小 (KB)</div>
          <InputNumber v-model:value="form.tapeBlockKb" :min="1" :max="2048" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">暂存目录</div>
          <Input v-model:value="form.tapeStaging" placeholder="留空=自动" />
        </div>
      </div>

      <!-- MinIO/S3 -->
      <div v-if="form.type === 'minio' || form.type === 's3'" class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-sm">Endpoint *</div>
          <Input v-model:value="form.endpointS3" placeholder="http://192.168.1.10:9000 或 s3.amazonaws.com" />
          <div class="text-xs text-gray-500">
            内网自建 MinIO 多为 HTTP，请写成 http://host:9000；公网 S3 留空协议走 HTTPS。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">Region</div>
          <Input v-model:value="form.region" placeholder="us-east-1 或留空" />
        </div>
        <div>
          <div class="mb-1 text-sm">传输协议</div>
          <Select v-model:value="form.s3Scheme" class="w-full">
            <SelectOption value="auto">自动（按 Endpoint 前缀，未写则 HTTPS）</SelectOption>
            <SelectOption value="https">HTTPS（加密，公网/云对象存储）</SelectOption>
            <SelectOption value="http">HTTP（明文，内网自建 MinIO 常用）</SelectOption>
          </Select>
        </div>
        <div v-if="form.type === 's3'">
          <div class="mb-1 text-sm">存储类</div>
          <Select v-model:value="form.storageClass" class="w-full">
            <SelectOption value="STANDARD">STANDARD（标准）</SelectOption>
            <SelectOption value="STANDARD_IA">STANDARD_IA（低频访问）</SelectOption>
            <SelectOption value="GLACIER">GLACIER（冰川归档）</SelectOption>
            <SelectOption value="DEEP_ARCHIVE">DEEP_ARCHIVE（深度归档）</SelectOption>
            <SelectOption value="INTELLIGENT_TIERING">INTELLIGENT_TIERING（智能分层）</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">Access Key</div>
          <Input v-model:value="form.accessKey" autocomplete="off" placeholder="Access Key ID" />
        </div>
        <div>
          <div class="mb-1 text-sm">Secret Key</div>
          <Input
            v-model:value="form.secretKey"
            autocomplete="new-password"
            placeholder="留空表示不修改"
            type="password"
          />
          <div class="text-xs text-gray-500">新建时必填；编辑时留空保持原值不变。</div>
        </div>
        <div>
          <div class="mb-1 text-sm">Bucket *</div>
          <Input v-model:value="form.bucket" placeholder="my-backup-bucket" />
        </div>
        <div>
          <div class="mb-1 text-sm">前缀路径</div>
          <Input v-model:value="form.prefix" placeholder="prod/db-backups" />
        </div>
      </div>

      <!-- FTP -->
      <div v-if="form.type === 'ftp'" class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-4">
        <div class="md:col-span-3">
          <div class="mb-1 text-sm">FTP 主机地址 *</div>
          <Input v-model:value="form.endpointFtp" placeholder="192.168.1.20 或 ftp.example.com" />
        </div>
        <div>
          <div class="mb-1 text-sm">端口</div>
          <InputNumber v-model:value="form.portFtp" :max="65535" :min="1" class="w-full" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">用户名</div>
          <Input v-model:value="form.userFtp" placeholder="anonymous" />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">密码</div>
          <Input
            v-model:value="form.secretKey"
            autocomplete="new-password"
            placeholder="匿名登录可留空；编辑留空=不修改"
            type="password"
          />
        </div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">远端根目录</div>
          <Input v-model:value="form.remoteFtp" placeholder="/backup" />
        </div>
        <div>
          <div class="mb-1 text-sm">超时(秒)</div>
          <InputNumber v-model:value="form.timeoutFtp" :max="600" :min="5" class="w-full" />
        </div>
        <div class="flex flex-col justify-end gap-1">
          <Checkbox v-model:checked="form.passiveFtp">被动模式（PASV）</Checkbox>
          <Checkbox v-model:checked="form.tlsFtp">FTPS（显式 TLS）</Checkbox>
        </div>
        <Alert
          class="md:col-span-4"
          message="标准库 ftplib 直连：FTP 协议无校验和，回取时只按文件大小核对（平台如实标注，不承诺哈希一致）；明文 FTP 不加密，跨网段请勾选 FTPS；主动模式在 NAT 环境常失败，默认被动模式。FTP 后端默认禁用（需 AIDBM_ENABLE_INSECURE_FTP=true 且 /api/storage/types 显示可用）。"
          show-icon
          type="warning"
        />
      </div>

      <!-- 外挂存储 -->
      <div v-if="form.type === 'mount'" class="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">挂载路径 *</div>
          <Input v-model:value="form.endpointMount" placeholder="/mnt/nas_backup 或 /media/usbdisk" />
          <div class="text-xs text-gray-500">
            必须是已由操作系统挂载好的目录（NFS / CIFS / USB 移动硬盘 / 本地磁盘阵列）；平台不做 mount 特权操作（离线环境安全约束），只校验目录存在、可写、是否真实挂载点——NFS 掉线时目录仍在但为空，测试连接会据此给出结论。
          </div>
        </div>
        <div>
          <div class="mb-1 text-sm">介质类型</div>
          <Select v-model:value="form.mediumMount" class="w-full">
            <SelectOption value="nfs">NFS 共享</SelectOption>
            <SelectOption value="cifs">CIFS / SMB 共享</SelectOption>
            <SelectOption value="usb">USB 移动硬盘</SelectOption>
            <SelectOption value="disk">本地磁盘阵列 / 扩展柜</SelectOption>
            <SelectOption value="other">其它已挂载介质</SelectOption>
          </Select>
        </div>
      </div>

      <!-- 池类型与策略 -->
      <div class="mt-4 grid grid-cols-1 gap-3 border-t pt-3 md:grid-cols-4">
        <div>
          <div class="mb-1 text-sm">池类型</div>
          <Select v-model:value="form.poolKind" class="w-full">
            <SelectOption value="local">标准池</SelectOption>
            <SelectOption value="dedup">重删池</SelectOption>
            <SelectOption value="synthetic">合成池（合成全量/黄金副本）</SelectOption>
            <SelectOption value="archive">归档冷池</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">池默认保留期(天，0=不限制)</div>
          <InputNumber v-model:value="form.poolRetention" :min="0" class="w-full" />
        </div>
        <div>
          <div class="mb-1 text-sm">池默认锁定(天，0=不锁定)</div>
          <InputNumber v-model:value="form.poolLock" :min="0" class="w-full" />
        </div>
        <div></div>
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">备注</div>
          <Input v-model:value="form.remark" placeholder="可选备注信息" />
        </div>
        <div class="flex items-end gap-4 md:col-span-2">
          <Checkbox v-model:checked="form.enabled">启用</Checkbox>
          <Checkbox v-model:checked="form.isDefault">设为默认</Checkbox>
        </div>
      </div>

      <Alert
        v-if="testResult"
        :message="testResult"
        class="mt-3"
        show-icon
        :type="testResultOk ? 'success' : 'error'"
      />

      <div v-if="targetId" class="mt-3">
        <Button :loading="testing" @click="testConnection">测试连接</Button>
        <span class="ml-2 text-xs text-gray-500">编辑时可填写新的 Secret Key 后测试。</span>
      </div>
    </template>
  </Modal>
</template>
