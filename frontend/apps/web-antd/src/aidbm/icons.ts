/**
 * 本地离线 Iconify 图标集合。
 *
 * @vben-core/icons 已改为使用 @iconify/vue/offline（不发任何网络请求）。
 * 这里注册 AIDBM 实际用到的 Lucide 子集（菜单/章节/通用操作图标）；
 * 新增图标时，把名称加进 src/aidbm/icons/lucide-subset.json 或改用 @lucide/vue 组件。
 */
import { addCollection } from '@vben/icons';

import lucideSubset from './icons/lucide-subset.json';

let installed = false;

export function setupAidbmIcons(): void {
  if (installed) return;
  installed = true;
  addCollection(lucideSubset as any);
}

/** AIDBM 可用图标名（供清单 meta.icon 使用，如 'lucide:database'）。 */
export const AIDBM_ICON_NAMES: string[] = Object.keys(
  (lucideSubset as { icons?: Record<string, unknown> }).icons ?? {},
).map((name) => `lucide:${name}`);
