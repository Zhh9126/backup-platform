import type { AidbmManifestEntry } from '../../types';

/**
 * 备份域清单（t8）：10 个菜单 + 隐藏别名 /screen。
 * 菜单归属以 captain 权威口径为准：不包含 netdev / synology / protection / records。
 */
export default [
  {
    menuId: 'dashboard',
    path: '/dashboard',
    component: '/aidbm/backup/dashboard/index',
    meta: { affixTab: true, title: '仪表看板' },
  },
  {
    menuId: null,
    path: '/screen',
    component: '/aidbm/backup/screen/index',
    meta: {
      title: '运维大屏',
      hideInMenu: true,
      requiresMenuId: 'dashboard',
    },
  },
  {
    menuId: 'hosts',
    path: '/hosts',
    component: '/aidbm/backup/hosts/index',
  },
  {
    menuId: 'tasks',
    path: '/tasks',
    component: '/aidbm/backup/tasks/index',
  },
  {
    menuId: 'file_backup',
    path: '/file_backup',
    component: '/aidbm/backup/file_backup/index',
  },
  {
    menuId: 'object_storage',
    path: '/object_storage',
    component: '/aidbm/backup/object_storage/index',
  },
  {
    menuId: 'os_backup',
    path: '/os-backup',
    component: '/aidbm/backup/os_backup/index',
  },
  {
    menuId: 'vm',
    path: '/vm',
    component: '/aidbm/backup/vm/index',
  },
  {
    menuId: 'container',
    path: '/container',
    component: '/aidbm/backup/container/index',
  },
  {
    menuId: 'ai_backup',
    path: '/ai_backup',
    component: '/aidbm/backup/ai_backup/index',
  },
  {
    menuId: 'rag_backup',
    path: '/rag_backup',
    component: '/aidbm/backup/rag_backup/index',
  },
] as AidbmManifestEntry[];
