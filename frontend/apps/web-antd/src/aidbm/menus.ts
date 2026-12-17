/**
 * AIDBM 动态菜单 / 路由生成（accessMode=backend）。
 *
 * 输入：GET /api/rbac/me 的 menus（允许的菜单 id）与 menu_catalog（全量菜单真源）。
 * 输出：Vben backend 路由树（RouteRecordStringComponent[]），由 @vben/access 转成
 *       vue-router 路由与侧边栏菜单。
 *
 * 结构：section（一级分组，如「备份管理」）→ parent 分组（如「存储管理」）→ 叶子页面。
 * 组件映射：src/aidbm/manifests/clusters/*.ts 自动收集；缺失映射的菜单使用占位页。
 *
 * 隐藏别名（menuId: null）：
 * - 仅登录用户可路由，且按 HIDDEN_REQUIREMENTS/meta.requiresMenuId 过滤：
 *   所需菜单不在 /api/rbac/me.menus 时，直接渲染 403 页面（等价旧后端 for_page 403）。
 * - 固定 302 别名（/vdb、/remote-pull、/cdc、/rt-timeline、/db-adapters、/restore）
 *   由共享层统一生成。
 */
import type { RouteLocationRaw } from 'vue-router';

import type { RouteRecordStringComponent } from '@vben/types';

import type { AidbmManifestEntry, AidbmMePayload, AidbmMenuItem } from './types';

/** 占位页（清单尚未补齐时的兜底页面，显示「页面迁移中」） */
export const PLACEHOLDER_COMPONENT = '/_core/fallback/placeholder';
/** 无权限页 */
export const FORBIDDEN_COMPONENT = '/_core/fallback/forbidden';

type RedirectQuery = Record<string, any>;

export interface SharedRedirectRule {
  /** 所需菜单（缺失时渲染 403，不再跳转） */
  requiresMenuId?: string;
  title: string;
  /**
   * 动态 redirect（保留/覆盖入参 query，语义对齐旧 Flask 302）：
   * - /remote-pull：强制 tab=remote-pull，保留其余 query（source_id 等）
   * - /rt-timeline：缺省补 tab=rt；入参已有 tab 时保留
   * - /cdc：强制 tab=cdc，保留其余 query（task_id 等）
   * - /db-adapters：强制 tab=dbtypes，保留其余 query
   * - /vdb：旧行为不保留 query
   * - /restore：/restore?cat=x → /restore/x（x 合法且已授权）；否则 /restore/db；无恢复菜单权限 → /403
   */
  redirect: (query: RedirectQuery, allowed: Set<string>) => RouteLocationRaw;
}

const RESTORE_CATEGORIES = ['db', 'file', 'obj', 'vm', 'os', 'ai', 'netdev'];

/** 固定 302 别名（共享层统一生成；语义对齐旧 app.py 的 redirect）。 */
export const SHARED_REDIRECTS: Record<string, SharedRedirectRule> = {
  '/restore': {
    title: '数据恢复',
    redirect: (query, allowed) => {
      const { cat: _cat, ...rest } = query ?? {};
      const hasRest = Object.keys(rest).length > 0;
      const extra = hasRest ? { query: rest } : {};
      const raw = query?.cat;
      const cat = String(Array.isArray(raw) ? raw[0] : (raw ?? '')).toLowerCase();
      if (cat) {
        if (!RESTORE_CATEGORIES.includes(cat)) {
          // 非法 cat：旧后端 for_page 回退 restore_db
          return allowed.has('restore_db')
            ? { path: '/restore/db', ...extra }
            : { path: '/403' };
        }
        // 指定了合法 cat 但无该菜单权限：等价旧 for_page 403
        return allowed.has(`restore_${cat}`)
          ? { path: `/restore/${cat}`, ...extra }
          : { path: '/403' };
      }
      return allowed.has('restore_db')
        ? { path: '/restore/db', ...extra }
        : { path: '/403' };
    },
  },
  '/vdb': {
    requiresMenuId: 'clone',
    title: '克隆服务（兼容入口）',
    // 旧后端 redirect("/clone") 不保留 query
    redirect: () => ({ path: '/clone' }),
  },
  '/remote-pull': {
    requiresMenuId: 'storage',
    title: '异地容灾拉取（兼容入口）',
    redirect: (query) => ({ path: '/dr-link', query: { ...query, tab: 'remote-pull' } }),
  },
  '/cdc': {
    requiresMenuId: 'realtime',
    title: 'CDC（兼容入口）',
    redirect: (query) => ({ path: '/realtime', query: { ...query, tab: 'cdc' } }),
  },
  '/rt-timeline': {
    requiresMenuId: 'realtime',
    title: '实时备份时间轴（兼容入口）',
    // 旧后端：args.setdefault("tab", "rt")，入参已有 tab 时保留
    redirect: (query) => ({ path: '/realtime', query: { tab: 'rt', ...query } }),
  },
  '/db-adapters': {
    requiresMenuId: 'plugins',
    title: '数据库类型（兼容入口）',
    redirect: (query) => ({ path: '/tasks', query: { ...query, tab: 'dbtypes' } }),
  },
};

/**
 * 隐藏页面别名的菜单守卫（等价旧 core/menu_access.for_page 的别名归属）。
 * 清单里也可用 meta.requiresMenuId 覆盖；不在表里且未声明的隐藏页视为登录即可访问。
 */
export const HIDDEN_REQUIREMENTS: Record<string, string> = {
  '/cdc': 'realtime',
  '/db-adapters': 'plugins',
  '/remote-pull': 'storage',
  '/rt-timeline': 'realtime',
  '/screen': 'dashboard',
  '/sql-export': 'datamining',
  '/test-records': 'restore_verify',
  '/vdb': 'clone',
};

const SECTION_ICONS: Record<string, string> = {
  恢复管理: 'lucide:rotate-ccw',
  备份管理: 'lucide:hard-drive',
  记录管理: 'lucide:archive',
  灾备管理: 'lucide:shield-check',
  运维设置: 'lucide:settings',
  系统概览: 'lucide:layout-dashboard',
};

const MENU_ICONS: Record<string, string> = {
  agent: 'lucide:wand-sparkles',
  agentless: 'lucide:users',
  ai_backup: 'lucide:brain',
  alert: 'lucide:bell',
  clone: 'lucide:copy',
  container: 'lucide:boxes',
  dashboard: 'lucide:layout-dashboard',
  data_compare: 'lucide:list-checks',
  datamining: 'lucide:database',
  deploy: 'lucide:upload',
  dr: 'lucide:radar',
  dr_inspection: 'lucide:list-checks',
  dr_link: 'lucide:link',
  dr_switch: 'lucide:zap',
  drills: 'lucide:play',
  file_backup: 'lucide:folder',
  file_migrate: 'lucide:folder-open',
  file_sync: 'lucide:refresh-cw',
  hosts: 'lucide:server',
  inspection: 'lucide:list-checks',
  integration: 'lucide:plug',
  logs: 'lucide:scroll-text',
  migration: 'lucide:git-branch',
  monitor: 'lucide:monitor',
  netdev: 'lucide:router',
  object_storage: 'lucide:cloud',
  operations: 'lucide:chart-column',
  os_backup: 'lucide:monitor',
  plugins: 'lucide:package',
  protection: 'lucide:shield-check',
  rag_backup: 'lucide:book-open',
  ransomware: 'lucide:shield-alert',
  realtime: 'lucide:activity',
  records: 'lucide:archive',
  reports: 'lucide:file-text',
  restore_db: 'lucide:database-backup',
  restore_file: 'lucide:folder-open',
  restore_obj: 'lucide:cloud',
  restore_vm: 'lucide:server',
  restore_os: 'lucide:monitor',
  restore_ai: 'lucide:brain',
  restore_netdev: 'lucide:router',
  restore_records: 'lucide:scroll-text',
  restore_verify: 'lucide:badge-check',
  runbook: 'lucide:scroll-text',
  scan_fs: 'lucide:search',
  settings: 'lucide:settings',
  storage: 'lucide:hard-drive',
  storage_media: 'lucide:disc-3',
  sync: 'lucide:refresh-cw',
  synology: 'lucide:network',
  tape: 'lucide:cassette-tape',
  tasks: 'lucide:database',
  users: 'lucide:users',
  vm: 'lucide:server-cog',
  volume_cdp: 'lucide:layers',
  win_protect: 'lucide:monitor-check',
  // 一级/二级菜单分组图标（原先未登记时回退为圆点，侧栏看起来像“没有图标”）
  storageNavParent: 'lucide:hard-drive',
  rtNavParent: 'lucide:activity',
  rcNavParent: 'lucide:history',
  migNavParent: 'lucide:git-branch',
  drNavParent: 'lucide:radar',
  opsNavParent: 'lucide:monitor',
  sysNavParent: 'lucide:settings',
};

const DEFAULT_ICON = 'lucide:circle';

function iconForMenu(menuId: string): string {
  return MENU_ICONS[menuId] ?? DEFAULT_ICON;
}

/** 菜单路径归一化：/ → /dashboard，/restore?cat=x → /restore/x，其余保持。 */
export function normalizeMenuPath(path?: null | string): null | string {
  if (!path) return null;
  if (path === '/') return '/dashboard';
  const restore = /^\/restore\?cat=([a-z0-9_]+)$/.exec(path);
  if (restore) return `/restore/${restore[1]}`;
  return path;
}

/** 把 '?a=1&b=2' 解析为对象。 */
function parseQuery(query: string): Record<string, string> {
  const out: Record<string, string> = {};
  const params = new URLSearchParams(query);
  params.forEach((value, key) => {
    out[key] = value;
  });
  return out;
}

/** 把 'path?query' 转成 vue-router redirect 值。 */
function buildRedirect(target: string): { path: string; query?: Record<string, string> } {
  const [path, query = ''] = target.split('?');
  const q = parseQuery(query);
  return Object.keys(q).length > 0 ? { path: path || '/', query: q } : { path: path || '/' };
}

function slugify(path: string): string {
  return path.replace(/^\/+/, '').replaceAll(/[^a-zA-Z0-9]+/g, '_') || 'root';
}

/** 收集 src/aidbm/manifests/clusters/*.ts 的默认导出数组。 */
export function collectManifests(): AidbmManifestEntry[] {
  const modules = import.meta.glob<{ default?: AidbmManifestEntry[] }>(
    './manifests/clusters/*.ts',
    { eager: true },
  );
  const entries: AidbmManifestEntry[] = [];
  for (const mod of Object.values(modules)) {
    const list = mod?.default;
    if (Array.isArray(list)) {
      entries.push(...list);
    }
  }
  return entries;
}

/** 查找组件映射：menuId 优先，其次 path（隐藏别名）。 */
export function findManifestEntry(
  manifests: AidbmManifestEntry[],
  menuId: string | null,
  path?: string,
): AidbmManifestEntry | undefined {
  if (menuId) {
    const byId = manifests.find((m) => m.menuId === menuId);
    if (byId) return byId;
  }
  if (path) {
    return manifests.find((m) => m.menuId === null && m.path === path);
  }
  return undefined;
}

function componentFor(entry: AidbmManifestEntry | undefined): string {
  if (entry?.component) return entry.component;
  if (entry?.redirect) return '';
  return PLACEHOLDER_COMPONENT;
}

/**
 * 构建后端路由树。
 * @param me GET /api/rbac/me 的响应
 */
export function buildAidbmMenuRoutes(me: AidbmMePayload): RouteRecordStringComponent[] {
  const manifests = collectManifests();
  const catalog: AidbmMenuItem[] = Array.isArray(me?.menu_catalog) ? me.menu_catalog : [];
  const allowed = new Set<string>(Array.isArray(me?.menus) ? me.menus : []);
  // 仪表看板是登录后默认首页，后端也会强制放行；这里兜底保证 /dashboard 永远可达
  allowed.add('dashboard');

  const byId = new Map(catalog.map((item, index) => [item.id, { ...item, _index: index }]));
  const sectionOrder: string[] = [];
  const sectionItems = new Map<string, Array<AidbmMenuItem & { _index: number }>>();
  for (const item of catalog) {
    if (!item.section) continue;
    if (!sectionItems.has(item.section)) {
      sectionItems.set(item.section, []);
      sectionOrder.push(item.section);
    }
    sectionItems.get(item.section)!.push(byId.get(item.id)!);
  }

  const usedPaths = new Set<string>();

  function makeLeafRoute(item: AidbmMenuItem, index: number): null | RouteRecordStringComponent {
    const path = normalizeMenuPath(item.path);
    if (!path) return null;
    if (usedPaths.has(path)) return null;
    usedPaths.add(path);
    const manifest = findManifestEntry(manifests, item.id, path);
    const meta: Record<string, any> = {
      icon: iconForMenu(item.id),
      order: index,
      title: item.name,
      ...(manifest?.meta ?? {}),
    };
    // 允许清单显式覆盖标题，但默认用菜单真源名称
    if (!manifest?.meta?.title) meta.title = item.name;
    return {
      component: componentFor(manifest),
      meta,
      name: `Aidbm_${item.id}`,
      path,
    } as RouteRecordStringComponent;
  }

  const sectionRoutes: RouteRecordStringComponent[] = [];

  sectionOrder.forEach((section, sectionIdx) => {
    const items = [...(sectionItems.get(section) ?? [])].sort((a, b) => a._index - b._index);
    const children: RouteRecordStringComponent[] = [];

    for (const item of items) {
      const isLeaf = Boolean(item.path);
      if (!isLeaf) {
        // parent 分组（如 storageNavParent）：仅当组内至少一个子菜单被允许时生成
        const groupChildren = catalog
          .filter((child) => child.parent === item.id && child.path && allowed.has(child.id))
          .map((child) => makeLeafRoute(child, byId.get(child.id)!._index))
          .filter((r): r is RouteRecordStringComponent => Boolean(r));
        if (groupChildren.length === 0) continue;
        children.push({
          children: groupChildren,
          component: '',
          meta: {
            icon: iconForMenu(item.id),
            order: byId.get(item.id)!._index,
            title: item.name,
          },
          name: `AidbmGroup_${item.id}`,
          path: `/__group/${item.id}`,
          redirect: groupChildren[0]!.path,
        } as RouteRecordStringComponent);
        continue;
      }
      if (item.parent) {
        // 父级分组（PATH 为空的 parent）已在上方生成；若父级不在本 section，仍作为叶子直接挂载
        const parent = byId.get(item.parent);
        if (parent && !parent.path && parent.section === section) continue;
      }
      if (!allowed.has(item.id)) continue;
      const leaf = makeLeafRoute(item, byId.get(item.id)!._index);
      if (leaf) children.push(leaf);
    }

    if (children.length === 0) return;
    sectionRoutes.push({
      children,
      component: '',
      meta: {
        hideInBreadcrumb: true,
        icon: SECTION_ICONS[section] ?? 'lucide:folder',
        order: sectionIdx,
        title: section,
      },
      name: `AidbmSection_${sectionIdx}`,
      path: `/__section/${sectionIdx}`,
      redirect: children[0]!.path,
    } as RouteRecordStringComponent);
  });

  // ---- 固定 302 别名（共享层统一生成，按菜单权限守卫） ----
  const hiddenRoutes: RouteRecordStringComponent[] = [];
  for (const [path, rule] of Object.entries(SHARED_REDIRECTS)) {
    if (usedPaths.has(path)) continue;
    usedPaths.add(path);
    const permitted = !rule.requiresMenuId || allowed.has(rule.requiresMenuId);
    const meta: Record<string, any> = {
      hideInBreadcrumb: true,
      hideInMenu: true,
      hideInTab: true,
      requiresMenuId: rule.requiresMenuId,
      title: rule.title,
    };
    if (!permitted) {
      hiddenRoutes.push({
        component: FORBIDDEN_COMPONENT,
        meta,
        name: `AidbmAlias_${slugify(path)}`,
        path,
      } as RouteRecordStringComponent);
      continue;
    }
    hiddenRoutes.push({
      component: '',
      meta,
      name: `AidbmAlias_${slugify(path)}`,
      path,
      // 函数式 redirect：保留/覆盖入参 query（/remote-pull、/rt-timeline、/cdc、/db-adapters）
      redirect: (to: any) => rule.redirect(to?.query ?? {}, allowed),
    } as unknown as RouteRecordStringComponent);
  }

  // ---- 清单里的隐藏别名（menuId: null）：页面别名 / 可选重定向 ----
  const seenAliases = new Set<string>();
  for (const entry of manifests) {
    if (entry.menuId !== null) continue;
    const path = entry.path;
    if (!path || !path.startsWith('/') || path.includes('?') || path.includes('#')) continue;
    if (seenAliases.has(path) || usedPaths.has(path)) continue;
    seenAliases.add(path);
    const requiredMenuId =
      (typeof entry.meta?.requiresMenuId === 'string' ? entry.meta.requiresMenuId : undefined) ||
      HIDDEN_REQUIREMENTS[path];
    const permitted = !requiredMenuId || allowed.has(requiredMenuId);
    const meta: Record<string, any> = {
      hideInBreadcrumb: true,
      hideInMenu: true,
      title: entry.meta?.title || path,
      ...(entry.meta ?? {}),
    };
    if (requiredMenuId) meta.requiresMenuId = requiredMenuId;
    usedPaths.add(path);
    if (!permitted) {
      hiddenRoutes.push({
        component: FORBIDDEN_COMPONENT,
        meta,
        name: `AidbmAlias_${slugify(path)}`,
        path,
      } as RouteRecordStringComponent);
      continue;
    }
    if (entry.redirect) {
      hiddenRoutes.push({
        component: '',
        meta,
        name: `AidbmAlias_${slugify(path)}`,
        path,
        redirect: buildRedirect(entry.redirect),
      } as unknown as RouteRecordStringComponent);
      continue;
    }
    if (!entry.component) continue;
    hiddenRoutes.push({
      component: entry.component,
      meta,
      name: `AidbmAlias_${slugify(path)}`,
      path,
    } as RouteRecordStringComponent);
  }

  return [...sectionRoutes, ...hiddenRoutes];
}

/**
 * 契约自检（供 check-spa-manifests.mjs 之外的类型级调用/调试）：
 * 返回允许的菜单叶子 id 与清单 menuId 的差集。
 */
export function findMissingMenuIds(me: AidbmMePayload, manifests: AidbmManifestEntry[]): string[] {
  const catalog = Array.isArray(me?.menu_catalog) ? me.menu_catalog : [];
  const mapped = new Set(manifests.map((m) => m.menuId).filter(Boolean));
  return catalog
    .filter((m) => m.path && !mapped.has(m.id) && m.id !== 'dashboard')
    .map((m) => m.id);
}
