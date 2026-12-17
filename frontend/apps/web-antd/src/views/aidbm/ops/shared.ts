/**
 * ops 域页面内部共用的小工具（仅本域使用）。
 * 共享组件/工具见 #/components/aidbm 与 #/utils/aidbm。
 */
import { message } from 'ant-design-vue';

import {
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

/** 从 axios 异常提取可读错误文本。 */
export function errorText(error: unknown, fallback = '操作失败'): string {
  return getErrorMessage(error as any, fallback);
}

/** 统一错误 toast（请求层已 toast 的 HTTP 错误不重复；仅在 catch 中调用）。 */
export function toastError(error: unknown, fallback = '操作失败'): void {
  message.error({ content: errorText(error, fallback), duration: 4 });
}

/**
 * HTTP 200 业务失败（{error} / {success:false} / {ok:false}）统一判断与提示。
 * 返回 true 表示失败，调用方应立即 return。
 */
export function failBody(
  body: any,
  fallback = '操作失败',
  options?: { silent?: boolean },
): boolean {
  if (isApiError(body)) {
    if (!options?.silent) {
      message.error({ content: getApiErrorText(body, fallback), duration: 4 });
    }
    return true;
  }
  return false;
}

/** 字符串裁剪（表格 tooltip 用）。 */
export function truncate(value: unknown, max = 80): string {
  const text = String(value ?? '');
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/** 布尔值/字符串/数字 → boolean（旧接口开关口径多样）。 */
export function truthy(value: unknown): boolean {
  if (typeof value === 'boolean') return value;
  return ['1', 'true', 'on', 'yes', 'enabled'].includes(String(value ?? '').toLowerCase());
}

/** 可复现的值拷贝/清理（去掉 undefined）。 */
export function compact<T extends Record<string, any>>(obj: T): Record<string, any> {
  const out: Record<string, any> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (v !== undefined) out[k] = v;
  }
  return out;
}
