<script lang="ts" setup>
/**
 * AIDBM 基础布局：Vben BasicLayout + 精简后的用户下拉。
 * 已移除：示例通知、远程头像、外部链接（Vben 文档/GitHub）、锁屏、偏好设置面板。
 */
import { computed, onMounted } from 'vue';
import { useRouter } from 'vue-router';

import { BasicLayout, UserDropdown } from '@vben/layouts';
import { preferences } from '@vben/preferences';
import { useUserStore } from '@vben/stores';

import { CHANGE_PASSWORD_PATH } from '#/aidbm/constants';
import { loadPlatformVersion, platformVersion } from '#/aidbm/platform';
import { useAuthStore } from '#/store';

defineOptions({ name: 'BasicLayout' });

const router = useRouter();
const userStore = useUserStore();
const authStore = useAuthStore();

onMounted(() => {
  void loadPlatformVersion();
});

const avatar = computed(() => {
  return userStore.userInfo?.avatar || preferences.app.defaultAvatar;
});

const displayName = computed(() => {
  return userStore.userInfo?.realName || userStore.userInfo?.username || '用户';
});

const description = computed(() => {
  const info = userStore.userInfo as any;
  const role = info?.role ? ` · ${info.role}` : '';
  return `${userStore.userInfo?.username || info?.username || ''}${role}`;
});

const menus = computed(() => [
  {
    handler: () => {
      void router.push({ path: CHANGE_PASSWORD_PATH });
    },
    icon: 'lucide:key-round',
    text: '修改口令',
  },
]);

async function handleLogout() {
  await authStore.logout(false);
}
</script>

<template>
  <BasicLayout
    :avatar="avatar"
    :text="displayName"
    @clear-preferences-and-logout="handleLogout"
    @logout="handleLogout"
  >
    <template #logo-text>
      <div class="flex min-w-0 items-center gap-1.5">
        <div class="flex min-w-0 flex-col leading-[1.15]">
          <span class="truncate text-[15px] font-semibold tracking-tight text-foreground">
            AIDBM
          </span>
          <span class="truncate text-[10px] font-normal text-muted-foreground">
            智能灾备管理平台
          </span>
        </div>
        <span
          class="ml-0.5 shrink-0 rounded-full border border-primary/25 bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-primary"
          :title="`v${platformVersion}`"
        >
          v{{ platformVersion }}
        </span>
      </div>
    </template>
    <template #user-dropdown>
      <UserDropdown
        :avatar="avatar"
        :avatar-dot="false"
        :description="description"
        :menus="menus"
        :text="displayName"
        @clear-preferences-and-logout="handleLogout"
        @logout="handleLogout"
      />
    </template>
  </BasicLayout>
</template>
