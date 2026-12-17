import type { Recordable, UserInfo } from '@vben/types';

import { ref } from 'vue';
import { useRouter } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';
import { resetAllStores, useAccessStore, useUserStore } from '@vben/stores';

import { message } from 'ant-design-vue';
import { defineStore } from 'pinia';

import { loginApi, logoutApi } from '#/api';
import {
  AIDBM_PLACEHOLDER_TOKEN,
  CHANGE_PASSWORD_PATH,
  DASHBOARD_PATH,
} from '#/aidbm/constants';
import {
  clearMeCache,
  fetchMe,
  mapMeToAccessCodes,
  mapMeToUserInfo,
} from '#/aidbm/session';

export const useAuthStore = defineStore('auth', () => {
  const accessStore = useAccessStore();
  const userStore = useUserStore();
  const router = useRouter();

  const loginLoading = ref(false);

  /**
   * 登录：POST /login（cookie session）→ 写占位 token → GET /api/rbac/me。
   * 不新增后端接口、不改密码。
   */
  async function authLogin(
    params: Recordable<any>,
    onSuccess?: () => Promise<void> | void,
  ) {
    let userInfo: null | UserInfo = null;
    try {
      loginLoading.value = true;
      clearMeCache();
      await loginApi({
        password: String(params?.password ?? ''),
        username: String(params?.username ?? '').trim(),
      });

      // 占位 accessToken：仅用于维持 Vben guard（真实会话是 Flask cookie）
      accessStore.setAccessToken(AIDBM_PLACEHOLDER_TOKEN);
      accessStore.setIsAccessChecked(false);

      // 拉取当前用户 / 权限 / 菜单真源
      const me = await fetchMe({ force: true });
      const info = mapMeToUserInfo(me);
      userInfo = info as UserInfo;
      userStore.setUserInfo(userInfo);
      accessStore.setAccessCodes(mapMeToAccessCodes(me));

      if (accessStore.loginExpired) {
        accessStore.setLoginExpired(false);
      }

      // 首次登录强制改密：直接进入改密页（服务端其余 API 均返回 428）
      if (info.passwordChangeRequired) {
        if (router.currentRoute.value.path !== CHANGE_PASSWORD_PATH) {
          await router.push({ path: CHANGE_PASSWORD_PATH });
        }
        return { userInfo };
      }

      // 仅提示、不强制：默认口令仍在使用的账号（超管）
      if (info.mustChangePassword) {
        message.warning('当前账号仍在使用初始口令，请尽快在右上角用户菜单中修改口令');
      }

      // 登录前被拦截的页面（?redirect=/tasks）
      const redirect = router.currentRoute.value.query?.redirect;
      const target =
        typeof redirect === 'string' && redirect
          ? decodeURIComponent(redirect)
          : '';

      if (onSuccess) {
        await onSuccess();
      } else {
        await router.push(target || userInfo.homePath || DASHBOARD_PATH);
      }
    } finally {
      loginLoading.value = false;
    }

    return { userInfo };
  }

  /** 退出：GET /logout 清 cookie → 清空 store → 回 SPA 登录页 /ui/login */
  async function logout(redirect: boolean = true) {
    try {
      await logoutApi();
    } catch {
      // 即使退出接口异常也继续清本地状态
    }
    clearMeCache();
    resetAllStores();
    accessStore.setLoginExpired(false);

    const currentRoute = router.currentRoute.value;
    const alreadyOnLogin = currentRoute.path === LOGIN_PATH;
    await router.replace({
      path: LOGIN_PATH,
      query:
        redirect && !alreadyOnLogin
          ? { redirect: encodeURIComponent(currentRoute.fullPath) }
          : {},
    });
  }

  /** 拉取用户信息（刷新页面/guard 首次进入时调用；带 /api/rbac/me 缓存） */
  async function fetchUserInfo() {
    const me = await fetchMe();
    const userInfo = mapMeToUserInfo(me);
    userStore.setUserInfo(userInfo);
    accessStore.setAccessCodes(mapMeToAccessCodes(me));
    return userInfo;
  }

  function $reset() {
    loginLoading.value = false;
  }

  return {
    $reset,
    authLogin,
    fetchUserInfo,
    loginLoading,
    logout,
  };
});
