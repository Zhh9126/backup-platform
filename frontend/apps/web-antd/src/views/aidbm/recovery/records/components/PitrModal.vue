<script lang="ts" setup>
/**
 * PITR 任意时间点恢复（备份记录页）：MySQL / MariaDB / PostgreSQL / Oracle。
 * 行为对齐旧 app.js 的 openPitrModal + pitrSubmitBtn。
 */
import { computed, ref, watch } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  InputNumber,
  Modal,
  Select,
  message,
} from 'ant-design-vue';

import { getErrorMessage } from '#/utils/aidbm';

import * as recoveryApi from '#/api/aidbm/recovery';

import { LONG_QUIET_CONFIG } from '#/api/aidbm/recovery';
import { runWithVerifyCode } from '../../_shared/verify';

type Row = Record<string, any>;

const props = defineProps<{
  dbType: string;
  open: boolean;
  record: null | Row;
}>();

const emit = defineEmits<{
  done: [];
  'update:open': [value: boolean];
}>();

const hosts = ref<Row[]>([]);
const targetTime = ref('');
const untilScn = ref('');
const dryRun = ref(true);
const destructiveConfirm = ref(false);
const targetHost = ref('');
const directHost = ref('');
const directPort = ref(22);
const directUser = ref('root');
const directPassword = ref('');
const targetDb = ref('');
const busy = ref(false);

const isOracle = computed(() => props.dbType === 'oracle');
const recordId = computed(() => Number(props.record?.id || 0));

const hostOptions = computed(() =>
  hosts.value
    .filter((h: Row) => h.host_key)
    .map((h: Row) => ({
      label: `${h.name || h.host_key} (${h.hostname}:${h.port || 22})`,
      value: String(h.host_key),
    })),
);

function defaultLocalTime(): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}T${pad(now.getHours())}:${pad(now.getMinutes())}`;
}

async function fillHosts() {
  try {
    const res = await recoveryApi.getHosts();
    hosts.value = Array.isArray(res) ? res : [];
  } catch {
    hosts.value = [];
  }
}

function init() {
  targetTime.value = defaultLocalTime();
  untilScn.value = '';
  dryRun.value = true;
  destructiveConfirm.value = false;
  targetHost.value = '';
  directHost.value = '';
  directPort.value = 22;
  directUser.value = 'root';
  directPassword.value = '';
  targetDb.value = '';
  void fillHosts();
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
  if (targetHost.value) return { host_key: targetHost.value, mode: 'managed' };
  return null;
}

async function submit() {
  if (!recordId.value || busy.value) return;
  busy.value = true;
  try {
    if (isOracle.value) {
      const scn = untilScn.value.trim();
      if (!scn && !targetTime.value) {
        message.warning('Oracle PITR 需要「目标时间」或「SCN」至少一个');
        return;
      }
      if (!dryRun.value && !destructiveConfirm.value) {
        message.warning('破坏性回退必须勾选「我确认执行破坏性回退」');
        return;
      }
      const body: Row = {
        confirm: !dryRun.value,
        dry_run: dryRun.value,
        record_id: recordId.value,
      };
      if (scn) body.until_scn = Number(scn);
      else body.target_time = targetTime.value;
      const res: any = await runWithVerifyCode((code?: string) =>
        recoveryApi.restorePitr(
          code ? { ...body, verify_code: code } : body,
          LONG_QUIET_CONFIG,
        ),
      );
      const ok = res?.success;
      message[ok ? 'success' : 'error'](res?.message || (ok ? 'PITR 完成' : 'PITR 失败'));
      emit('done');
      close();
      return;
    }

    if (!targetTime.value) {
      message.warning('请选择目标时间');
      return;
    }
    const target = resolveTarget();
    if (!target) {
      message.warning('请选择目标主机或直接输入 IP/账号/密码');
      return;
    }
    const res: any = await recoveryApi.restorePitr(
      {
        record_id: recordId.value,
        target_db: targetDb.value,
        target_host: target,
        target_time: targetTime.value,
      },
      LONG_QUIET_CONFIG,
    );
    const ok = res?.ok;
    if (res?.needs_manual_step || res?.skipped_replay) {
      message.warning(res?.message || 'PITR 需要人工后续步骤，请查看详情');
    } else {
      message[ok ? 'success' : 'error'](res?.message || (ok ? 'PITR 成功' : 'PITR 失败'));
    }
    emit('done');
    close();
  } catch (error: any) {
    message.error(getErrorMessage(error, 'PITR 失败'));
  } finally {
    busy.value = false;
  }
}

</script>

<template>
  <Modal
    :open="open"
    title="任意时间点恢复 (PITR)"
    :width="700"
    @cancel="close"
    @update:open="(v: boolean) => emit('update:open', v)"
  >
    <div class="space-y-3">
      <div>
        <label class="mb-1 block text-sm">目标恢复时间 *</label>
        <input
          v-model="targetTime"
          class="ant-input"
          type="datetime-local"
        />
        <div class="mt-1 text-xs text-muted-foreground">
          格式：YYYY-MM-DDTHH:MM:SS，将恢复到该时刻之前的数据状态
        </div>
      </div>

      <template v-if="isOracle">
        <div>
          <label class="mb-1 block text-sm">或按 SCN 恢复（Oracle）</label>
          <Input
            v-model:value="untilScn"
            placeholder="例如 1234567（与时间点二选一，SCN 优先）"
            type="number"
          />
          <div class="mt-1 text-xs text-muted-foreground">
            对应 SET UNTIL SCN n，适合已知精确 SCN 的误操作回滚
          </div>
        </div>
        <div class="space-y-2 rounded border p-2">
          <Checkbox v-model:checked="dryRun">
            仅做可恢复性校验（RESTORE DATABASE VALIDATE，不停库、不改库）
          </Checkbox>
          <Checkbox v-model:checked="destructiveConfirm">
            我确认执行破坏性回退（整库回退到该时点并 OPEN RESETLOGS）
          </Checkbox>
        </div>
      </template>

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
        <label class="mb-1 block text-sm">目标库（可选）</label>
        <Input v-model:value="targetDb" placeholder="默认沿用备份库名" />
      </div>

      <Alert
        :message="
          isOracle
            ? 'Oracle PITR：RMAN RESTORE/RECOVER 到指定时间点或 SCN。默认勾选「仅校验」= 只执行 RESTORE DATABASE VALIDATE（不停库）；取消勾选才会真正回退整库。'
            : 'PITR 流程：全量恢复 + 调用 mysqlbinlog / WAL 归档 replay 到目标时间。'
        "
        show-icon
        type="info"
      />
    </div>

    <template #footer>
      <Button @click="close">取消</Button>
      <Button :loading="busy" type="primary" @click="submit">开始恢复</Button>
    </template>
  </Modal>
</template>
