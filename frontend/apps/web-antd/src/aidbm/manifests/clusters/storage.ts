import type { AidbmManifestEntry } from '../../types';

/**
 * 存储与实时保护域清单（t9 / builder-storage）。
 *
 * 权威菜单归属（captain 确认）：storage_media、storage、tape、protection、
 * realtime、file_sync、win_protect、volume_cdp、synology、netdev（共 10 个）。
 * `/remote-pull`、`/cdc`、`/rt-timeline` 由共享层 SHARED_REDIRECTS 统一重定向，
 * 不在此重复声明；`/realtime` 页面自行处理 `?tab=rt|cdc` 与 `task_id` 深链。
 */
const storageManifest: AidbmManifestEntry[] = [
  {
    menuId: 'storage_media',
    path: '/storage-media',
    component: '/aidbm/storage/storage-media/index',
  },
  {
    menuId: 'storage',
    path: '/storage',
    component: '/aidbm/storage/storage/index',
  },
  {
    menuId: 'tape',
    path: '/tape',
    component: '/aidbm/storage/tape/index',
  },
  {
    menuId: 'protection',
    path: '/protection',
    component: '/aidbm/storage/protection/index',
  },
  {
    menuId: 'realtime',
    path: '/realtime',
    component: '/aidbm/storage/realtime/index',
  },
  {
    menuId: 'file_sync',
    path: '/file-sync',
    component: '/aidbm/storage/file-sync/index',
  },
  {
    menuId: 'win_protect',
    path: '/win-protect',
    component: '/aidbm/storage/win-protect/index',
  },
  {
    menuId: 'volume_cdp',
    path: '/volume_cdp',
    component: '/aidbm/storage/volume-cdp/index',
  },
  {
    menuId: 'synology',
    path: '/synology',
    component: '/aidbm/storage/synology/index',
  },
  {
    menuId: 'netdev',
    path: '/netdev',
    component: '/aidbm/storage/netdev/index',
  },
];

export default storageManifest;
