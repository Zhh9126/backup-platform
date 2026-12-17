import type { RouteRecordRaw } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';
import { preferences } from '@vben/preferences';

import { CHANGE_PASSWORD_PATH, FORBIDDEN_PATH } from '#/aidbm/constants';
import { $t } from '#/locales';

const BasicLayout = () => import('#/layouts/basic.vue');
const AuthPageLayout = () => import('#/layouts/auth.vue');

/** 全局 404 页面（未知路由兜底；由后端菜单动态生成的路由之外一律 404） */
const fallbackNotFoundRoute: RouteRecordRaw = {
  component: () => import('#/views/_core/fallback/not-found.vue'),
  meta: {
    hideInBreadcrumb: true,
    hideInMenu: true,
    hideInTab: true,
    title: '404',
  },
  name: 'FallbackNotFound',
  path: '/:path(.*)*',
};

/**
 * 基本路由：不经过动态菜单生成，始终存在。
 * - Root：基础布局容器，所有业务页面（后端菜单生成）都挂在它下面
 * - Authentication/Login：/ui/login（LOGIN_PATH 已改为 /login）
 * - ChangePassword：首次登录强制改密 / 用户主动改密
 * - ForbiddenPage：/ui/403 无权限页
 * - FallbackNotFound：/ui/任意未知路径 → 404
 */
const coreRoutes: RouteRecordRaw[] = [
  {
    component: BasicLayout,
    meta: {
      hideInBreadcrumb: true,
      title: 'Root',
    },
    name: 'Root',
    path: '/',
    redirect: preferences.app.defaultHomePath,
    children: [],
  },
  {
    component: AuthPageLayout,
    meta: {
      hideInTab: true,
      title: 'Authentication',
    },
    name: 'Authentication',
    path: '/auth',
    redirect: LOGIN_PATH,
    children: [
      {
        component: () => import('#/views/_core/authentication/login.vue'),
        meta: {
          hideInTab: true,
          title: $t('page.auth.login'),
        },
        name: 'Login',
        path: '/login',
      },
    ],
  },
  {
    component: () => import('#/views/_core/authentication/change-password.vue'),
    meta: {
      hideInBreadcrumb: true,
      hideInMenu: true,
      hideInTab: true,
      title: '修改口令',
    },
    name: 'ChangePassword',
    path: CHANGE_PASSWORD_PATH,
  },
  {
    component: () => import('#/views/_core/fallback/forbidden.vue'),
    meta: {
      hideInBreadcrumb: true,
      hideInMenu: true,
      hideInTab: true,
      title: '无权限',
    },
    name: 'ForbiddenPage',
    path: FORBIDDEN_PATH,
  },
];

export { coreRoutes, fallbackNotFoundRoute };
