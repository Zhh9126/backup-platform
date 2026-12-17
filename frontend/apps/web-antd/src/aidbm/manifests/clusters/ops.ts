import type { AidbmManifestEntry } from '../../types';

/**
 * 运维 / 系统管理域（ops）清单。
 *
 * 11 个菜单页面 + 隐藏别名 /sql-export。
 * /rt-timeline（→ /realtime?tab=rt）与 /db-adapters（→ /tasks?tab=dbtypes）
 * 是共享层内置的重定向（见 src/aidbm/menus.ts SHARED_REDIRECTS），不在本清单重复声明。
 */
export default [
  {
    menuId: 'agent',
    path: '/agent',
    component: '/aidbm/ops/agent/index',
    meta: { title: '智能助手', keepAlive: true },
  },
  {
    menuId: 'operations',
    path: '/operations',
    component: '/aidbm/ops/operations/index',
    meta: { title: '运营分析', keepAlive: true },
  },
  {
    menuId: 'alert',
    path: '/alert',
    component: '/aidbm/ops/alert/index',
    meta: { title: '智能告警', keepAlive: true },
  },
  {
    menuId: 'datamining',
    path: '/datamining',
    component: '/aidbm/ops/datamining/index',
    meta: { title: '数据挖掘', keepAlive: true },
  },
  {
    menuId: 'settings',
    path: '/settings',
    component: '/aidbm/ops/settings/index',
    meta: { title: '系统参数', keepAlive: true },
  },
  {
    menuId: 'ransomware',
    path: '/ransomware',
    component: '/aidbm/ops/ransomware/index',
    meta: { title: '数据安全', keepAlive: true },
  },
  {
    menuId: 'integration',
    path: '/integration',
    component: '/aidbm/ops/integration/index',
    meta: { title: '接口对接', keepAlive: true },
  },
  {
    menuId: 'agentless',
    path: '/agentless',
    component: '/aidbm/ops/agentless/index',
    meta: { title: 'Agent 管理', keepAlive: true },
  },
  {
    menuId: 'plugins',
    path: '/plugins',
    component: '/aidbm/ops/plugins/index',
    meta: { title: '备份插件', keepAlive: true },
  },
  {
    menuId: 'users',
    path: '/users',
    component: '/aidbm/ops/users/index',
    meta: { title: '用户管理', keepAlive: true },
  },
  {
    menuId: 'logs',
    path: '/logs',
    component: '/aidbm/ops/logs/index',
    meta: { title: '系统日志', keepAlive: true },
  },
  {
    menuId: null,
    path: '/sql-export',
    component: '/aidbm/ops/sql-export/index',
    meta: {
      hideInMenu: true,
      keepAlive: true,
      requiresMenuId: 'datamining',
      title: 'SQL 导出（兼容入口）',
    },
  },
] as AidbmManifestEntry[];
