/**
 * AIDBM 共享类型：/api/rbac/me 返回、菜单清单、域清单契约。
 */

/** 菜单真源条目（core/menu_access.py CATALOG 的结构）。 */
export interface AidbmMenuItem {
  feature?: string;
  id: string;
  name: string;
  parent?: null | string;
  path?: null | string;
  permission?: string;
  section?: string;
}

/** GET /api/rbac/me 的返回（仅列出 SPA 关心的字段，其余透传）。 */
export interface AidbmMePayload {
  default_password_in_use?: boolean;
  display_name?: string;
  feature_catalog?: any[];
  features?: string[];
  force_password_change_enabled?: boolean;
  menu_catalog?: AidbmMenuItem[];
  menus?: string[];
  must_change_password?: boolean | number;
  password_change_required?: boolean;
  permissions?: string[];
  role?: string;
  username?: string;
  [key: string]: any;
}

/** 登录接口（POST /login，JSON）成功返回。 */
export interface AidbmLoginResult {
  must_change_password?: boolean;
  ok?: boolean;
  password_change_required?: boolean;
  user?: Record<string, any>;
  [key: string]: any;
}

/**
 * 域清单条目（src/aidbm/manifests/clusters/<domain>.ts 默认导出数组的元素）。
 *
 * - 菜单页：{ menuId: 'tasks', path: '/tasks', component: '/aidbm/backup/tasks/index' }
 * - 隐藏别名页：{ menuId: null, path: '/screen', component: '/aidbm/backup/dashboard/index', meta: { title: '大屏' } }
 * - 隐藏重定向：{ menuId: null, path: '/some-alias', redirect: '/target?tab=x' }
 *   （固定 5 个 302 别名已由共享层内置，无需在 manifest 重复声明）
 */
export interface AidbmManifestEntry {
  /** 组件在 src/views 下的路径（不含 .vue），如 '/aidbm/backup/tasks/index'；redirect 条目可省略 */
  component?: string;
  /** 菜单 id（隐藏别名/重定向写 null） */
  menuId: null | string;
  /** 附加路由 meta（title/icon/keepAlive 等）；别名必须给 title；可加 requiresMenuId 声明所需菜单 */
  meta?: Record<string, any>;
  /** 清单里的页面路径（menuId 非空时路由路径以 menu_catalog 归一化结果为准） */
  path: string;
  /** 隐藏重定向目标（可带 ?query），与 component 二选一 */
  redirect?: string;
}
