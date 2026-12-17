<script lang="ts" setup>
/**
 * AIDBM 修改口令页（/ui/change-password）。
 * - 用户下拉「修改口令」进入
 * - 首次登录被强制改密（session.pwd_change_required / 428）时由登录流程或请求层跳转到这里
 * 使用现有端点 POST /api/rbac/me/password（old_password / new_password）。
 */
import { computed, reactive, ref } from 'vue';
import { useRouter } from 'vue-router';

import { preferences } from '@vben/preferences';
import { useAccessStore, useUserStore } from '@vben/stores';

import {
  Alert,
  Button,
  Form as AForm,
  FormItem,
  Input,
  InputPassword,
  message,
} from 'ant-design-vue';

import { changeMyPasswordApi } from '#/api';
import { CHANGE_PASSWORD_PATH, DASHBOARD_PATH } from '#/aidbm/constants';
import {
  clearMeCache,
  fetchMe,
  mapMeToAccessCodes,
  mapMeToUserInfo,
} from '#/aidbm/session';
import { useAuthStore } from '#/store';

defineOptions({ name: 'ChangePassword' });

const router = useRouter();
const userStore = useUserStore();
const accessStore = useAccessStore();
const authStore = useAuthStore();

const form = reactive({
  confirm: '',
  new_password: '',
  old_password: '',
});
const submitting = ref(false);

const forced = computed(() => {
  const query = router.currentRoute.value.query;
  return (
    query.forced === '1' ||
    Boolean((userStore.userInfo as any)?.passwordChangeRequired)
  );
});

const logoSrc = computed(() => preferences.logo.source || `${import.meta.env.BASE_URL}aidbm-logo.svg`);
const appName = computed(() => preferences.app.name || 'AIDBM');

async function handleSubmit() {
  if (submitting.value) return;
  if (!form.old_password || !form.new_password) {
    message.warning('请填写旧口令与新口令');
    return;
  }
  if (form.new_password !== form.confirm) {
    message.warning('两次输入的新口令不一致');
    return;
  }
  if (form.new_password === form.old_password) {
    message.warning('新口令不能与旧口令相同');
    return;
  }
  submitting.value = true;
  try {
    await changeMyPasswordApi({
      new_password: form.new_password,
      old_password: form.old_password,
    });
    message.success('口令修改成功');
    clearMeCache();
    // 刷新当前用户（passwordChangeRequired 已由后端解除）
    const me = await fetchMe({ force: true });
    const info = mapMeToUserInfo(me);
    userStore.setUserInfo(info as any);
    accessStore.setAccessCodes(mapMeToAccessCodes(me));
    accessStore.setAccessToken(accessStore.accessToken || 'aidbm-session');
    accessStore.setIsAccessChecked(false);
    await authStore.fetchUserInfo().catch(() => {});
    // 清除 forced 查询串并进入看板（guard 会重新生成菜单）
    await router.replace(DASHBOARD_PATH);
  } catch {
    // 请求层已 toast（旧口令错误/口令策略不满足等）
  } finally {
    submitting.value = false;
  }
}

async function handleCancel() {
  if (forced.value) {
    // 强制改密时不允许跳过；仅允许退出登录
    await authStore.logout(false);
    return;
  }
  await router.replace(DASHBOARD_PATH);
}
</script>

<template>
  <div class="aidbm-change-password flex min-h-screen items-center justify-center p-4">
    <div class="w-full max-w-md rounded-xl bg-card p-8 shadow-xl">
      <div class="mb-6 flex items-center gap-3">
        <img :alt="appName" :src="logoSrc" class="size-10" />
        <div>
          <div class="text-lg font-semibold text-foreground">{{ appName }}</div>
          <div class="text-sm text-muted-foreground">修改登录口令</div>
        </div>
      </div>

      <Alert
        v-if="forced"
        class="mb-4"
        message="首次登录需先修改默认口令"
        description="为保障平台安全，请先设置新的登录口令；修改成功后会自动进入仪表看板。"
        show-icon
        type="warning"
      />

      <AForm layout="vertical" @submit.prevent="handleSubmit">
        <FormItem label="旧口令" required>
          <InputPassword
            v-model:value="form.old_password"
            autocomplete="current-password"
            placeholder="请输入当前登录口令"
            size="large"
          />
        </FormItem>
        <FormItem label="新口令" required>
          <InputPassword
            v-model:value="form.new_password"
            autocomplete="new-password"
            placeholder="请输入新口令（需满足平台口令策略）"
            size="large"
          />
        </FormItem>
        <FormItem label="确认新口令" required>
          <Input
            v-model:value="form.confirm"
            autocomplete="new-password"
            placeholder="请再次输入新口令"
            size="large"
            type="password"
          />
        </FormItem>
        <div class="mt-6 flex gap-3">
          <Button
            :loading="submitting"
            block
            size="large"
            type="primary"
            @click="handleSubmit"
          >
            确认修改
          </Button>
          <Button :disabled="submitting" size="large" @click="handleCancel">
            {{ forced ? '退出登录' : '返回' }}
          </Button>
        </div>
      </AForm>
      <p class="mt-4 text-center text-xs text-muted-foreground">
        当前路径：{{ CHANGE_PASSWORD_PATH }} · 口令修改后立即生效
      </p>
    </div>
  </div>
</template>

<style scoped>
.aidbm-change-password {
  background:
    radial-gradient(circle at 20% 20%, rgb(13 148 136 / 22%), transparent 45%),
    radial-gradient(circle at 80% 80%, rgb(20 184 166 / 18%), transparent 45%),
    var(--background-deep, #f1f5f9);
}
</style>
