import type { RouteRecordRaw } from 'vue-router';

import { traverseTreeValues } from '@vben/utils';

import { coreRoutes, fallbackNotFoundRoute } from './core';

/**
 * AIDBM：accessMode=backend，全部业务路由由 /api/rbac/me 的 menus + menu_catalog
 * 经 src/aidbm/menus.ts 生成，不再使用前端静态路由模块（已移除 demos/dashboard 示例）。
 */
const dynamicRoutes: RouteRecordRaw[] = [];
const staticRoutes: RouteRecordRaw[] = [];
const externalRoutes: RouteRecordRaw[] = [];

/** 路由列表：基本路由 + 404 兜底（无需走权限验证） */
const routes: RouteRecordRaw[] = [
  ...coreRoutes,
  ...externalRoutes,
  fallbackNotFoundRoute,
];

/** 基本路由名称列表（guard 用以判定免权限路由） */
const coreRouteNames = traverseTreeValues(coreRoutes, (route) => route.name);

/** 有权限校验的路由列表（backend 模式下由后端菜单动态生成，此处保留空数组以兼容接口） */
const accessRoutes = [...dynamicRoutes, ...staticRoutes];

export { accessRoutes, coreRouteNames, routes };
