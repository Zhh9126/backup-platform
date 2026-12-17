/**
 * dr 域页面共享辅助（仅本域使用）。
 *
 * 共享层（#/utils/aidbm）已提供响应解析 / 时间 / 字节 / DB 显示名等；
 * 这里只放 dr 域页面共用的少量 UI 辅助。
 */
import { onMounted, onUnmounted, ref } from 'vue';

import { requestClient } from '#/api/request';
import { dbDisplayName } from '#/utils/aidbm';

/** 拉取 /api/meta 并向 dbDisplayName 提供 display_names（与本地 DB_DISPLAY_NAMES 兜底配合）。 */
export function useMetaDisplay() {
  const meta = ref<Record<string, any> | null>(null);
  let loaded = false;

  async function loadMeta() {
    if (loaded) return;
    loaded = true;
    try {
      const m = await requestClient.get<Record<string, any>>('/meta');
      meta.value = m || null;
    } catch {
      // meta 失败不阻断页面：dbDisplayName 会回退本地映射
    }
  }

  function typeLabel(type: any, fallback = '-'): string {
    return dbDisplayName(type, meta.value?.display_names ?? null, fallback);
  }

  return { loadMeta, meta, typeLabel };
}

/** 旧页 common 的 fmtDurShort：秒 → 1.5d / 2.3h / 4.5m / 12.0s。 */
export function shortDuration(sec: any): string {
  if (sec === null || sec === undefined || sec === '') return '-';
  const n = Number(sec);
  if (!Number.isFinite(n)) return '-';
  if (n >= 86_400) return `${(n / 86_400).toFixed(1)}d`;
  if (n >= 3600) return `${(n / 3600).toFixed(1)}h`;
  if (n >= 60) return `${(n / 60).toFixed(1)}m`;
  return `${n.toFixed(1)}s`;
}

/** 旧页 common 的 fmtTime：保留 ISO 去 T 截 19 位（用于不想做时区换算的展示）。 */
export function rawTime(value: any): string {
  if (!value) return '-';
  return String(value).replace('T', ' ').slice(0, 19);
}

/** 表格分页默认配置（关闭每页条数切换，与旧 Pager 行为一致）。 */
export function tablePagination(pageSize: number) {
  return {
    pageSize,
    showQuickJumper: false,
    showSizeChanger: false,
    showTotal: (total: number) => `共 ${total} 条`,
  };
}

/** 简单定时刷新（卸载自动清理；页面隐藏时跳过；enabled 为可选开关）。 */
export function useAutoRefresh(
  fetcher: () => any,
  intervalMs: number,
  enabled?: () => boolean,
) {
  let timer: ReturnType<typeof setInterval> | null = null;
  function tick() {
    if (document.hidden) return;
    if (enabled && !enabled()) return;
    try {
      void fetcher();
    } catch {
      // 单次刷新失败不终止定时器
    }
  }
  onMounted(() => {
    timer = setInterval(tick, intervalMs);
  });
  onUnmounted(() => {
    if (timer) clearInterval(timer);
  });
  return { tick };
}

/** 把表单里的可选数字输入统一转为 number | null。 */
export function toNumberOrNull(v: any): number | null {
  if (v === null || v === undefined || v === '') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}
