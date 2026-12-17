import type { RouteRecordStringComponent } from '@vben/types';

import { buildAidbmMenuRoutes } from '#/aidbm/menus';
import { fetchMe } from '#/aidbm/session';

/**
 * 获取用户所有菜单（Vben backend 路由树）。
 *
 * 菜单来源：GET /api/rbac/me 的 menus（允许的菜单 id）+ menu_catalog（全量真源）。
 * 组件来源：src/aidbm/manifests/clusters/*.ts 自动收集（menuId → component）。
 * 返回结构：section（系统概览/备份管理/…）→ parent 分组 → 叶子页面 + 隐藏别名/重定向。
 */
export async function getAllMenusApi(): Promise<RouteRecordStringComponent[]> {
  const me = await fetchMe();
  return buildAidbmMenuRoutes(me);
}
