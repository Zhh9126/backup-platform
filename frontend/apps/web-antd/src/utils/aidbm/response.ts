/**
 * AIDBM 旧接口响应形状兼容工具。
 *
 * 后端（/api 兼容路径）历史上存在多种响应形状，requestClient 不做拆包，
 * 页面拿到的是原始 body。常用形状：
 *  - 裸数组：            [ {...}, ... ]
 *  - 旧成功信封：        { success: true, data: [...] }
 *  - 新版统一信封：      { items: [...], total, page, size, has_more }
 *  - 键名变体：          { data: { items: [...] } } / { rows: [...] } / { list: [...] } / { records: [...] }
 *  - 三段式错误：        { success: false, code: 'AIDBM-1004', message: '...', details: {}, error: '...' }
 *  - 旧错误：            { error: '...' }
 *  - 200 + 业务失败：    { error: '...' }（HTTP 200，由页面用 isApiError 判断）
 */
const LIST_KEYS = [
  'items',
  'data',
  'rows',
  'list',
  'records',
  'results',
  'users',
  'tasks',
  'logs',
  'alerts',
  'targets',
  'messages',
] as const;

export type ApiRecord = Record<string, any>;

function isRecord(value: unknown): value is ApiRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * 拆掉 { success, data } / { code, data } 外壳（仅一层，不改变数组等原始数据）。
 * 页面通常不需要调用：直接拿原始 body 即可；本函数用于只需 data 的场景。
 */
export function unwrapData<T = any>(body: any): T {
  if (isRecord(body) && 'data' in body) {
    const hasEnvelope = 'success' in body || 'code' in body || 'ok' in body || 'message' in body;
    if (hasEnvelope) {
      return body.data as T;
    }
  }
  return body as T;
}

/**
 * 从任意旧响应形状中提取列表。
 * 支持：裸数组、{ items }、{ data: [] }、{ success, data: { items: [] } }、{ rows/list/records/... }。
 * 找不到数组时返回空数组。
 */
export function asList<T = any>(body: any, extraKeys: string[] = []): T[] {
  const keys = [...extraKeys, ...LIST_KEYS];
  const walk = (value: any, depth: number): T[] | undefined => {
    if (Array.isArray(value)) return value as T[];
    if (!isRecord(value) || depth > 3) return undefined;
    for (const key of keys) {
      if (!(key in value)) continue;
      const found = walk(value[key], depth + 1);
      if (found) return found;
    }
    return undefined;
  };
  return walk(body, 0) ?? [];
}

/** asList 的别名，语义更贴近「表格行」。 */
export const extractRows = asList;

/** 提取总数：{ total } / { count } / { success, data: { total } }；找不到返回 undefined。 */
export function getTotal(body: any): number | undefined {
  const walk = (value: any, depth: number): number | undefined => {
    if (!isRecord(value) || depth > 3) return undefined;
    for (const key of ['total', 'count', 'total_count', 'totalCount']) {
      if (typeof value[key] === 'number') return value[key];
      if (typeof value[key] === 'string' && value[key] !== '' && !Number.isNaN(Number(value[key]))) {
        return Number(value[key]);
      }
    }
    if (isRecord(value.data)) return walk(value.data, depth + 1);
    return undefined;
  };
  return walk(body, 0);
}

/** 常见对象字段提取：{ items: null, total: 0 } / { data: {...} } → 取对象。 */
export function asObject<T extends ApiRecord = ApiRecord>(body: any): T {
  const data = unwrapData(body);
  return (isRecord(data) ? data : {}) as T;
}

/**
 * HTTP 200 但业务失败（旧端点用 { error } 报错）的判定。
 * 注意：与 success:true 并存时不算失败。
 */
export function isApiError(body: any): boolean {
  if (!isRecord(body)) return false;
  if (body.success === false || body.ok === false) return true;
  if ('error' in body && body.error && !('success' in body) && !('ok' in body)) return true;
  return false;
}

/** 从响应 body 中提取错误文本（三段式 / 旧 error 字段 / 字符串）。 */
export function getApiErrorText(body: any, fallback = '请求失败'): string {
  if (typeof body === 'string' && body.trim()) return body.trim();
  if (!isRecord(body)) return fallback;
  const candidates = [body.error, body.message, body.msg, body.detail, body.details?.message];
  for (const c of candidates) {
    if (typeof c === 'string' && c.trim()) return c.trim();
  }
  return fallback;
}

/** 从 axios 异常中提取可读错误信息。 */
export function getErrorMessage(error: any, fallback = '请求失败'): string {
  const responseData = error?.response?.data;
  if (responseData !== undefined) {
    const text = getApiErrorText(responseData, '');
    if (text) return text;
  }
  const message = String(error?.message ?? '');
  if (message.includes('timeout')) return '请求超时，请稍后重试';
  if (message.includes('Network Error')) return '网络异常，请检查与服务器的连接';
  if (message) return message;
  return fallback;
}

/** 该异常是否为「首次登录需先修改默认口令」（HTTP 428 或 body.password_change_required）。 */
export function isPasswordChangeRequired(error: any): boolean {
  if (error?.response?.status === 428) return true;
  const data = error?.response?.data;
  return isRecord(data) && data.password_change_required === true;
}

/** 该异常是否为未登录/会话过期（HTTP 401）。 */
export function isUnauthorized(error: any): boolean {
  return error?.response?.status === 401;
}
