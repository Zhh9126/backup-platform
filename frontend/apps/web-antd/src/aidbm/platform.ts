/**
 * 平台元信息（版本号等）。优先读取现有 GET /api/meta（不新增后端 API），
 * 失败时回退到当前 AIDBM 版本，保证左上角版本徽章始终可读。
 */
import { ref } from 'vue';

import { requestClient } from '#/api/request';

const FALLBACK_VERSION = '4.2.0';

export const platformVersion = ref(FALLBACK_VERSION);

let loaded = false;
let loading: null | Promise<void> = null;

export async function loadPlatformVersion(): Promise<void> {
  if (loaded) return;
  if (loading) return loading;
  loading = (async () => {
    try {
      const meta = await requestClient.get<any>('/meta');
      const version = meta?.platform?.version;
      if (version) platformVersion.value = String(version);
      loaded = true;
    } catch {
      // 保留 fallback；下次布局挂载可重试
    } finally {
      loading = null;
    }
  })();
  return loading;
}
