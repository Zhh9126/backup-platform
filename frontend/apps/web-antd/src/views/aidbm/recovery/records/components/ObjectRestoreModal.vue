<script lang="ts" setup>
/**
 * 对象级精准恢复（备份记录页）：表清单多选走统一 /api/restores 通道；
 * 未勾选时手填对象名走旧 /api/restores/object 通道。
 */
import { computed, ref, watch } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  CheckboxGroup,
  Input,
  InputNumber,
  Modal,
  Select,
  Spin,
  message,
} from 'ant-design-vue';

import { getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import { runWithVerifyCode } from '../../_shared/verify';

type Row = Record<string, any>;

const props = defineProps<{
  open: boolean;
  record: null | Row;
}>();

const emit = defineEmits<{
  done: [];
  'update:open': [value: boolean];
}>();

const hosts = ref<Row[]>([]);
const tables = ref<Array<{ label: string; value: string }>>([]);
const tablesLoading = ref(false);
const tablesError = ref('');
const picked = ref<string[]>([]);
const objectName = ref('');
const targetHost = ref('');
const directHost = ref('');
const directPort = ref(22);
const directUser = ref('root');
const directPassword = ref('');
const targetDb = ref('');
const tableRenames = ref('');
const busy = ref(false);
const errorText = ref('');

const recordId = computed(() => Number(props.record?.id || 0));

const hostOptions = computed(() =>
  hosts.value
    .filter((h: Row) => h.host_key)
    .map((h: Row) => ({
      label: `${h.name || h.host_key} (${h.hostname}:${h.port || 22})`,
      value: String(h.host_key),
    })),
);

async function fillHosts() {
  try {
    const res = await recoveryApi.getHosts();
    hosts.value = Array.isArray(res) ? res : [];
  } catch {
    hosts.value = [];
  }
}

async function loadTables() {
  tablesLoading.value = true;
  tablesError.value = '';
  try {
    const rows = await recoveryApi.getRecordTables(recordId.value);
    const list = Array.isArray(rows) ? rows : [];
    tables.value = list
      .filter((row: Row) => row.obj_type === 'TABLE')
      .map((row: Row) => {
        const value = row.schema ? `${row.schema}.${row.obj_name}` : row.obj_name;
        return { label: String(value), value: String(value) };
      });
  } catch (error: any) {
    tablesError.value = `表清单加载失败: ${getErrorMessage(error, '未知错误')}`;
    tables.value = [];
  } finally {
    tablesLoading.value = false;
  }
}

function init() {
  picked.value = [];
  objectName.value = '';
  targetHost.value = '';
  directHost.value = '';
  directPort.value = 22;
  directUser.value = 'root';
  directPassword.value = '';
  targetDb.value = '';
  tableRenames.value = '';
  errorText.value = '';
  void fillHosts();
  void loadTables();
}

watch(
  () => props.open,
  (open) => {
    if (open) init();
  },
);

function close() {
  emit('update:open', false);
}

function resolveTarget(): Row | null {
  const direct = directHost.value.trim();
  if (direct) {
    return {
      host: direct,
      mode: 'direct',
      password: directPassword.value,
      port: Number(directPort.value) || 22,
      user: directUser.value.trim() || 'root',
    };
  }
  const selected = targetHost.value.trim();
  if (selected) return { host_key: selected, mode: 'managed' };
  return null;
}

/** 单表直接填新表名；多表用「源=新」逗号分隔。 */
function parseTableRenames(raw: string, selected: string[]): null | Row {
  const s = String(raw || '').trim();
  if (!s) return {};
  if (/[=:]/.test(s)) {
    const out: Row = {};
    s.split(/[,，;；\n]/).forEach((part) => {
      const m = part.trim().split(/[=:]/);
      if (m.length >= 2 && m[0] && m[1]) {
        const key = m[0].trim().split('.').pop();
        if (key) out[key] = m[1].trim();
      }
    });
    if (Object.keys(out).length === 0) {
      message.warning('表改名格式应为「源表=新表」，多表用逗号分隔');
      return null;
    }
    return out;
  }
  if (selected.length === 1) {
    const key = String(selected[0]).split('.').pop();
    return key ? { [key]: s } : {};
  }
  message.warning('多表改名请写成「源表=新表,源表2=新表2」');
  return null;
}

async function submit() {
  if (!recordId.value || busy.value) return;
  const target = resolveTarget();
  if (!target) {
    message.warning('请选择目标主机或直接输入 IP/账号/密码');
    return;
  }
  errorText.value = '';
  busy.value = true;
  try {
    if (picked.value.length > 0) {
      const renames = parseTableRenames(tableRenames.value, picked.value);
      if (renames === null) return;
      const body: Row = {
        record_id: recordId.value,
        table_renames: renames,
        tables: picked.value,
        target_db: targetDb.value.trim(),
      };
      if (target.mode === 'managed') {
        body.target_host_id = Number(target.host_key);
      } else {
        body.target_host = `${target.user}@${target.host}:${target.port}`;
        body.target_host_password = target.password;
        body.target_host_user = target.user;
      }
      const res: any = await runWithVerifyCode((code?: string) =>
        recoveryApi.createRestore(
          code ? { ...body, verify_code: code } : body,
          recoveryApi.LONG_QUIET_CONFIG,
        ),
      );
      const ok = String(res?.status || '') !== 'failed';
      message[ok ? 'success' : 'error'](
        `${ok ? '表级恢复完成' : '表级恢复失败'}：${res?.message || res?.status || ''}`,
      );
      emit('done');
      close();
      return;
    }

    const name = objectName.value.trim();
    if (!name) {
      message.warning('请勾选要恢复的表，或手填对象名');
      return;
    }
    const body = {
      object_name: name,
      record_id: recordId.value,
      target_db: targetDb.value,
      target_host: target,
    };
    const res: any = await recoveryApi.restoreObject(
      body,
      recoveryApi.LONG_QUIET_CONFIG,
    );
    message[res?.ok ? 'success' : 'error'](
      res?.message || (res?.ok ? '对象恢复成功' : '对象恢复失败'),
    );
    emit('done');
    close();
  } catch (error: any) {
    errorText.value = getErrorMessage(error, '对象级恢复失败');
    message.error(errorText.value);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <Modal
    :open="open"
    title="对象级精准恢复"
    :width="720"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <div class="space-y-3">
      <div>
        <label class="mb-1 block text-sm">从备份产物选择表（可多选）</label>
        <div class="rounded border p-2">
          <Spin :spinning="tablesLoading">
            <div v-if="tablesError" class="text-sm text-danger">{{ tablesError }}</div>
            <div
              v-else-if="!tablesLoading && tables.length === 0"
              class="text-sm text-muted-foreground"
            >
              未能识别产物内表清单（可手填对象名走旧通道）
            </div>
            <CheckboxGroup
              v-else
              v-model:value="picked"
              class="flex max-h-44 flex-col gap-1 overflow-auto"
            >
              <Checkbox v-for="t in tables" :key="t.value" :value="t.value">
                {{ t.label }}
              </Checkbox>
            </CheckboxGroup>
          </Spin>
        </div>
        <div class="mt-1 text-xs text-muted-foreground">
          支持全实例 tar / 单库 dump 的表锚点切片，勾选后走统一恢复通道（含预检/审计/高危验证码）；未勾选时可手填下方对象名走旧通道。
        </div>
      </div>

      <div v-if="picked.length === 0">
        <label class="mb-1 block text-sm">对象名（未勾选表时手填）</label>
        <Input
          v-model:value="objectName"
          placeholder="MySQL: 表名; PG: public.users 或 schema"
        />
        <div class="mt-1 text-xs text-muted-foreground">
          仅恢复指定表/schema，其余数据不动
        </div>
      </div>

      <div>
        <label class="mb-1 block text-sm">目标主机 *</label>
        <Select
          v-model:value="targetHost"
          allow-clear
          class="w-full"
          :options="hostOptions"
          placeholder="— 选择已纳管 SSH 主机 —"
        />
        <div class="mt-1 text-xs text-muted-foreground">或直接输入（无纳管主机时）：</div>
        <div class="mt-2 grid grid-cols-2 gap-2 md:grid-cols-4">
          <Input v-model:value="directHost" placeholder="IP / 主机名" />
          <InputNumber
            v-model:value="directPort"
            :max="65535"
            :min="1"
            class="w-full"
            placeholder="端口"
          />
          <Input v-model:value="directUser" placeholder="SSH 用户" />
          <Input
            v-model:value="directPassword"
            autocomplete="off"
            placeholder="SSH 密码"
            type="password"
          />
        </div>
      </div>

      <div>
        <label class="mb-1 block text-sm">目标库（可选，UAT 异名库）</label>
        <Input
          v-model:value="targetDb"
          placeholder="默认沿用备份库名；填新库名即恢复到 UAT 异名库"
        />
        <div class="mt-1 text-xs text-muted-foreground">
          目标库不存在会自动创建，源库不会被改动
        </div>
      </div>

      <div v-if="picked.length > 0">
        <label class="mb-1 block text-sm">新表名 / 表改名（可选）</label>
        <Input
          v-model:value="tableRenames"
          placeholder="单表直接填新表名；多表：t_order=t_order_uat,t_log=t_log_uat"
        />
        <div class="mt-1 text-xs text-muted-foreground">
          只恢复勾选的表并改成新表名。单表可直接填 t_order_uat；多表用 源表=新表 逗号分隔。留空 = 保持原表名。
        </div>
      </div>

      <Alert v-if="errorText" :message="errorText" show-icon type="error" />
    </div>

    <template #footer>
      <Button @click="close">取消</Button>
      <Button :loading="busy" type="primary" @click="submit">开始恢复</Button>
    </template>
  </Modal>
</template>
