import type { Recordable } from '@vben/types';

import { listIcons } from '@vben/icons';

/**
 * AIDBM：图标选择器只使用本地离线注册的图标集合（不再请求 api.iconify.design）。
 * 缓存对象：不刷新页面时无需重复读取本地集合。
 */
export const ICONS_MAP: Recordable<string[]> = {};

const PENDING_REQUESTS: Recordable<Promise<string[]>> = {};

/**
 * 获取图标集数据（仅本地已注册集合）。
 * @param prefix 图标集名称（如 lucide、svg）
 * @returns 图标集中包含的所有图标名称（`prefix:name`）
 */
export async function fetchIconsData(prefix: string): Promise<string[]> {
  if (Reflect.has(ICONS_MAP, prefix) && ICONS_MAP[prefix]) {
    return ICONS_MAP[prefix] as string[];
  }
  if (Reflect.has(PENDING_REQUESTS, prefix) && PENDING_REQUESTS[prefix]) {
    return PENDING_REQUESTS[prefix] as Promise<string[]>;
  }
  PENDING_REQUESTS[prefix] = (async () => {
    try {
      ICONS_MAP[prefix] = listIcons('', prefix);
    } catch {
      ICONS_MAP[prefix] = [];
    }
    return ICONS_MAP[prefix] as string[];
  })();
  return PENDING_REQUESTS[prefix] as Promise<string[]>;
}
