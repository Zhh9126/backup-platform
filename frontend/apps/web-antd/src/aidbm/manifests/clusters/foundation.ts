import type { AidbmManifestEntry } from '../../types';

/**
 * 共享层清单（占位）。
 *
 * 固定 302 别名（/vdb、/remote-pull、/cdc、/rt-timeline、/db-adapters、/restore）
 * 已由 src/aidbm/menus.ts 的 SHARED_REDIRECTS 统一生成，不需要在此重复声明。
 * 各域 builder 请在本目录新增 <domain>.ts（backup/storage/recovery/dr/ops），
 * 默认导出 AidbmManifestEntry[]。
 */
export default [] as AidbmManifestEntry[];
