import type { AidbmManifestEntry } from '../../types';

/**
 * 恢复 / 记录域清单（13 个菜单 + 1 个隐藏别名）。
 *
 * 权威归属（captain 2026-12-17 修正）：
 * restore_db/file/obj/vm/os/ai/netdev、restore_verify、scan_fs、data_compare、
 * restore_records、records、deploy，加隐藏 /test-records。
 *
 * 不包含 /cdc：其后端 302 → /realtime?tab=cdc，由 storage 域在 /realtime 内实现。
 * /restore 根路径重定向由共享层 SHARED_REDIRECTS 生成。
 */
export default [
  {
    menuId: 'restore_db',
    path: '/restore/db',
    component: '/aidbm/recovery/restore/db/index',
    meta: { title: '库表恢复' },
  },
  {
    menuId: 'restore_file',
    path: '/restore/file',
    component: '/aidbm/recovery/restore/file/index',
    meta: { title: '文件恢复' },
  },
  {
    menuId: 'restore_obj',
    path: '/restore/obj',
    component: '/aidbm/recovery/restore/obj/index',
    meta: { title: '对象恢复' },
  },
  {
    menuId: 'restore_vm',
    path: '/restore/vm',
    component: '/aidbm/recovery/restore/vm/index',
    meta: { title: '虚机恢复' },
  },
  {
    menuId: 'restore_os',
    path: '/restore/os',
    component: '/aidbm/recovery/restore/os/index',
    meta: { title: '主机恢复' },
  },
  {
    menuId: 'restore_ai',
    path: '/restore/ai',
    component: '/aidbm/recovery/restore/ai/index',
    meta: { title: '模型恢复' },
  },
  {
    menuId: 'restore_netdev',
    path: '/restore/netdev',
    component: '/aidbm/recovery/restore/netdev/index',
    meta: { title: '设备恢复' },
  },
  {
    menuId: 'restore_verify',
    path: '/restore-verify',
    component: '/aidbm/recovery/restore-verify/index',
    meta: { title: '恢复校验' },
  },
  {
    menuId: 'scan_fs',
    path: '/scan-fs',
    component: '/aidbm/recovery/scan-fs/index',
    meta: { title: '特殊恢复' },
  },
  {
    menuId: 'data_compare',
    path: '/data-compare',
    component: '/aidbm/recovery/data-compare/index',
    meta: { title: '数据对比' },
  },
  {
    menuId: 'restore_records',
    path: '/restore_records',
    component: '/aidbm/recovery/restore-records/index',
    meta: { title: '恢复记录' },
  },
  {
    menuId: 'records',
    path: '/records',
    component: '/aidbm/recovery/records/index',
    meta: { title: '备份记录' },
  },
  {
    menuId: 'deploy',
    path: '/deploy',
    component: '/aidbm/recovery/deploy/index',
    meta: { title: '数据部署' },
  },
  // 隐藏别名：/test-records 归属 restore_verify 菜单（for_page 别名口径）
  {
    menuId: null,
    path: '/test-records',
    component: '/aidbm/recovery/test-records/index',
    meta: {
      hideInMenu: true,
      requiresMenuId: 'restore_verify',
      title: '测试记录',
    },
  },
] as AidbmManifestEntry[];
