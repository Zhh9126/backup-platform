/**
 * /api/meta 缓存（db 类型显示名 / 默认端口等），替代旧模板注入。
 */
import { ref } from 'vue';

import { getMeta } from '#/api/aidbm/recovery';

const meta = ref<null | Record<string, any>>(null);
let pending: null | Promise<any> = null;

export function useAidbmMeta() {
  if (!meta.value && !pending) {
    pending = getMeta()
      .then((res: any) => {
        meta.value = res && typeof res === 'object' ? res : {};
        return meta.value;
      })
      .catch(() => {
        meta.value = {};
        return meta.value;
      })
      .finally(() => {
        pending = null;
      });
  }
  return meta;
}
