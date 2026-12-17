<script lang="ts" setup>
/**
 * 高危操作验证码门（等价旧 verifyGate）：
 *   const res = await gateRef.value?.run((code) => api(..., { verify_code: code }))
 * 第一次不带验证码执行；后端返回 verify_code_required 后取码、弹窗、带码重试。
 * 失败统一在这里 message.error，调用方以 undefined 判断未完成。
 */
import { ref } from 'vue';

import { Input, Modal, message } from 'ant-design-vue';

import { backupApi } from '#/api/aidbm/backup';
import { getErrorMessage } from '#/utils/aidbm';

defineOptions({ name: 'BackupVerifyGate' });

const open = ref(false);
const displayCode = ref('');
const inputCode = ref('');
const loading = ref(false);

let pendingAction: ((code?: string) => Promise<any>) | null = null;
let resolver: ((value: any) => void) | null = null;

async function run<T>(
  action: (code?: string) => Promise<T>,
): Promise<T | undefined> {
  try {
    return await action();
  } catch (error: any) {
    const data = error?.response?.data;
    if (!data?.verify_code_required) {
      message.error(getErrorMessage(error));
      return undefined;
    }
  }
  try {
    const vc: any = await backupApi.verifyCode();
    displayCode.value = String(vc?.code || '');
  } catch (error) {
    message.error(`获取操作验证码失败：${getErrorMessage(error)}`);
    return undefined;
  }
  inputCode.value = '';
  pendingAction = action as (code?: string) => Promise<any>;
  open.value = true;
  return await new Promise<T | undefined>((resolve) => {
    resolver = resolve as (value: any) => void;
  });
}

async function confirm() {
  const code = inputCode.value.trim();
  if (!code) {
    message.warning('请输入验证码');
    return;
  }
  const action = pendingAction;
  const resolve = resolver;
  pendingAction = null;
  resolver = null;
  loading.value = true;
  try {
    const result = await action?.(code);
    open.value = false;
    resolve?.(result);
  } catch (error) {
    message.error(getErrorMessage(error));
    open.value = false;
    resolve?.(undefined);
  } finally {
    loading.value = false;
  }
}

function cancel() {
  open.value = false;
  const resolve = resolver;
  resolver = null;
  pendingAction = null;
  resolve?.(undefined);
}

defineExpose({ run });
</script>

<template>
  <Modal
    v-model:open="open"
    :confirm-loading="loading"
    cancel-text="取消"
    ok-text="确认执行"
    title="高危操作确认"
    @cancel="cancel"
    @ok="confirm"
  >
    <p class="mb-2 text-sm text-gray-500">
      该操作影响备份产物或恢复目标，请输入下方验证码确认执行。验证码 5 分钟内有效。
    </p>
    <div class="text-center text-2xl font-bold tracking-widest">
      {{ displayCode }}
    </div>
    <Input
      v-model:value="inputCode"
      :maxlength="4"
      class="mt-3 text-center"
      placeholder="输入 4 位验证码"
      @press-enter="confirm"
    />
  </Modal>
</template>
