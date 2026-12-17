/**
 * /api/meta 缓存（每个页面共享一次请求）。
 * 旧模板通过 window.__BKP_META__ 首屏注入 db_types/display_names/default_ports，
 * SPA 用既有端点 /api/meta 等价获取。
 */
import { reactive } from 'vue';

import { backupApi } from '#/api/aidbm/backup';

export interface BackupMetaState {
  dbTypes: string[];
  defaultPorts: Record<string, number>;
  displayNames: Record<string, string>;
  loaded: boolean;
}

const state = reactive<BackupMetaState>({
  dbTypes: [],
  defaultPorts: {},
  displayNames: {},
  loaded: false,
});

let pending: null | Promise<void> = null;

export function useMeta(): BackupMetaState {
  if (!state.loaded && !pending) {
    pending = backupApi
      .meta()
      .then((m: any) => {
        state.dbTypes = Array.isArray(m?.db_types) ? m.db_types : [];
        state.displayNames =
          m?.display_names && typeof m.display_names === 'object'
            ? m.display_names
            : {};
        state.defaultPorts =
          m?.default_ports && typeof m.default_ports === 'object'
            ? m.default_ports
            : {};
        state.loaded = true;
      })
      .catch(() => {
        // 旧模板的兜底选项（仅当元信息不可用时）
        if (state.dbTypes.length === 0) {
          state.dbTypes = ['mysql', 'postgresql', 'oracle'];
        }
      })
      .finally(() => {
        pending = null;
      });
  }
  return state;
}

/** 等待 /api/meta 首次加载完成（失败也会 resolve，使用兜底值）。 */
export async function ensureMeta(): Promise<BackupMetaState> {
  useMeta();
  if (pending) {
    try {
      await pending;
    } catch {
      /* 兜底值 */
    }
  }
  return state;
}

/** 任务页“数据库类型”实际生效候选项：/api/meta.db_types 排除独立入口类型（见审计 §1.2）。 */
export const TASK_TYPE_EXCLUDES = ['file', 'vm', 'object_storage', 'synology'];

export function taskTypeList(meta: BackupMetaState): string[] {
  return meta.dbTypes.filter((t) => !TASK_TYPE_EXCLUDES.includes(t));
}
