<script lang="ts" setup>
import type { VbenFormSchema } from '@vben/common-ui';

import { computed } from 'vue';

import { AuthenticationLogin, z } from '@vben/common-ui';

import { useAuthStore } from '#/store';

defineOptions({ name: 'Login' });

const authStore = useAuthStore();

const formSchema = computed((): VbenFormSchema[] => {
  return [
    {
      component: 'VbenInput',
      componentProps: {
        autocomplete: 'username',
        placeholder: '请输入用户名',
        size: 'large',
      },
      fieldName: 'username',
      label: '用户名',
      rules: z.string().trim().min(1, { message: '请输入用户名' }),
    },
    {
      component: 'VbenInputPassword',
      componentProps: {
        autocomplete: 'current-password',
        placeholder: '请输入密码',
        size: 'large',
      },
      fieldName: 'password',
      label: '密码',
      rules: z.string().min(1, { message: '请输入密码' }),
    },
  ];
});

async function handleSubmit(values: Record<string, any>) {
  try {
    await authStore.authLogin(values);
  } catch {
    // 错误提示已在请求层统一 toast（如「用户名或密码错误」）
  }
}
</script>

<template>
  <AuthenticationLogin
    :form-schema="formSchema"
    :loading="authStore.loginLoading"
    :show-code-login="false"
    :show-forget-password="false"
    :show-qrcode-login="false"
    :show-register="false"
    :show-third-party-login="false"
    sub-title="请使用平台账号登录（管理员默认账号 admin）"
    submit-button-text="登录"
    title="欢迎使用 AIDBM"
    @submit="handleSubmit"
  />
</template>
