export * from './create-icon';

export * from './lucide';

// AIDBM: 离线图标构建（不包含远程 Iconify API 加载逻辑）
export type { IconifyIcon as IconifyIconStructure } from '@iconify/vue/offline';
export { Icon as IconifyIcon } from '@iconify/vue/offline';

import {
  addCollection as addCollectionOffline,
  addIcon as addIconOffline,
} from '@iconify/vue/offline';

/**
 * AIDBM: 离线图标存储之外维护一份本地注册表，供 `listIcons`（图标选择器）使用。
 * @iconify/vue/offline 不导出 listIcons，这里按名称前缀记录已注册的图标名。
 */
const localIcons = new Map<string, Set<string>>();

function addCollection(data: any, prefix?: boolean | string): void {
  try {
    const key = String(prefix || data?.prefix || '');
    const set = localIcons.get(key) ?? new Set<string>();
    for (const name of Object.keys(data?.icons ?? {})) {
      set.add(`${key}:${name}`);
    }
    for (const name of Object.keys(data?.aliases ?? {})) {
      set.add(`${key}:${name}`);
    }
    localIcons.set(key, set);
  } catch {
    // 忽略统计失败
  }
  addCollectionOffline(data, prefix as any);
}

function addIcon(name: string, data: any): void {
  try {
    const idx = name.indexOf(':');
    const key = idx === -1 ? '' : name.slice(0, idx);
    const set = localIcons.get(key) ?? new Set<string>();
    set.add(name);
    localIcons.set(key, set);
  } catch {
    // ignore
  }
  addIconOffline(name, data);
}

/** 列出本地已注册图标（prefix 为空时返回全部）。 */
function listIcons(_provider = '', prefix?: string): string[] {
  if (prefix) {
    return [...(localIcons.get(prefix) ?? [])];
  }
  return [...localIcons.values()].flatMap((set) => [...set]);
}

export { addCollection, addIcon, listIcons };
