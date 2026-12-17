import type { AidbmManifestEntry } from '../../types';

/**
 * 灾备 / 迁移 / 监控域（dr）清单。
 *
 * 覆盖 13 个菜单叶子：migration、file_migrate、sync、clone、dr、dr_link、dr_switch、
 * dr_inspection、drills、runbook、reports、inspection、monitor。
 *
 * 说明：
 * - `/vdb`（→ /clone）、`/remote-pull`（→ /dr-link?tab=remote-pull）等固定 302 别名
 *   由 src/aidbm/menus.ts 的 SHARED_REDIRECTS 统一生成，不在此重复声明。
 * - `/dr-link` 页内第二个 Tab「异地容灾拉取」在页面内实现，直接调用 /api/remote-pull/*。
 * - 路径/菜单 id 以 core/menu_access.py 的 CATALOG 为准；路由路径由共享层归一化。
 */
export default [
  { menuId: 'migration', path: '/migration', component: '/aidbm/dr/migration/index' },
  { menuId: 'file_migrate', path: '/file-migrate', component: '/aidbm/dr/file-migrate/index' },
  { menuId: 'sync', path: '/sync', component: '/aidbm/dr/sync/index' },
  { menuId: 'clone', path: '/clone', component: '/aidbm/dr/clone/index' },
  { menuId: 'dr', path: '/dr', component: '/aidbm/dr/dr/index' },
  { menuId: 'dr_link', path: '/dr-link', component: '/aidbm/dr/dr-link/index' },
  { menuId: 'dr_switch', path: '/dr-switch', component: '/aidbm/dr/dr-switch/index' },
  { menuId: 'dr_inspection', path: '/dr-inspection', component: '/aidbm/dr/dr-inspection/index' },
  { menuId: 'drills', path: '/drills', component: '/aidbm/dr/drills/index' },
  { menuId: 'runbook', path: '/runbook', component: '/aidbm/dr/runbook/index' },
  { menuId: 'reports', path: '/reports', component: '/aidbm/dr/reports/index' },
  { menuId: 'inspection', path: '/inspection', component: '/aidbm/dr/inspection/index' },
  { menuId: 'monitor', path: '/monitor', component: '/aidbm/dr/monitor/index' },
] satisfies AidbmManifestEntry[];
