/**
 * AIDBM 请求层（同源 cookie session，不加 Bearer）。
 *
 * - requestClient：业务 API，baseURL=/api（如 requestClient.get('/tasks') → GET /api/tasks）
 * - rootRequestClient：根路径接口（登录 /login、退出 /logout、/brand、/static 等），baseURL=''
 *
 * 约定：
 * - 响应拦截器直接返回【原始 body】。旧接口有裸数组 / {success,data} / {items,total} /
 *   {code,message,details} / {error} 多种形状，不在此处拆包；页面用 #/utils/aidbm 的
 *   asList / unwrapData / getTotal / isApiError / getApiErrorText 解析。
 * - HTTP 错误（4xx/5xx）统一 toast + reject；401 清会话回登录；428 跳强制改密页；
 *   403 只提示不跳转。请求可传 `skipErrorMessage: true` 关闭自动 toast。
 * - HTTP 200 的业务失败（{error: '...'} / {success:false}）不会 reject，页面用 isApiError 判断。
 */
import { i18n } from '@vben/locales';
import { preferences } from '@vben/preferences';
import { RequestClient } from '@vben/request';
import { resetAllStores, useAccessStore } from '@vben/stores';

import { message } from 'ant-design-vue';

import { CHANGE_PASSWORD_PATH } from '#/aidbm/constants';
import { getErrorMessage, isPasswordChangeRequired } from '#/utils/aidbm';

const BASE = '/api';
const ROOT = '';

const lastToast = { text: '', time: 0 };

function toast(type: 'error' | 'warning', text: string): void {
  const now = Date.now();
  if (lastToast.text === text && now - lastToast.time < 1500) return;
  lastToast.text = text;
  lastToast.time = now;
  message[type]({ content: text, duration: 3 });
}

function currentSpaPath(): string {
  // window.location.pathname 形如 /ui/tasks；去掉 /ui 前缀供 vue-router 使用
  const pathname = window.location.pathname || '/';
  if (pathname === '/ui' || pathname === '/ui/') return '/dashboard';
  return pathname.startsWith('/ui/') ? pathname.slice(3) : pathname;
}

let redirectingToLogin = false;

/** 401：清空本地会话（cookie 已失效/过期）并回到 SPA 登录页。 */
function handleUnauthorized(): void {
  if (redirectingToLogin) return;
  try {
    resetAllStores();
  } catch {
    // pinia 尚未初始化等场景忽略
  }
  try {
    const accessStore = useAccessStore();
    accessStore.setAccessToken(null);
    accessStore.setLoginExpired(false);
  } catch {
    // ignore
  }
  const onLoginPage = window.location.pathname.startsWith('/ui/login');
  if (onLoginPage) return;
  redirectingToLogin = true;
  const redirect = encodeURIComponent(currentSpaPath());
  window.location.replace(`/ui/login?redirect=${redirect}`);
}

function handleForcedPasswordChange(): void {
  if (window.location.pathname.startsWith(`/ui${CHANGE_PASSWORD_PATH}`)) return;
  window.location.replace(`/ui${CHANGE_PASSWORD_PATH}?forced=1`);
}

function isLoginRequest(url?: string): boolean {
  return /(^|\/)login(?:\?|$)/.test(String(url || ''));
}

function handleError(error: any): Promise<never> {
  // axios 取消请求（无需提示）：CanceledError / ERR_CANCELED
  if (error?.code === 'ERR_CANCELED' || error?.name === 'CanceledError' || error?.name === 'AbortError') {
    return Promise.reject(error);
  }
  const status: number | undefined = error?.response?.status;
  const config = (error?.config ?? {}) as Record<string, any>;
  const silent = Boolean(config.skipErrorMessage || config.silent);
  const text = getErrorMessage(
    error,
    status ? `请求失败（HTTP ${status}）` : '请求失败，请检查网络',
  );

  if (status === 401) {
    if (!isLoginRequest(config.url)) {
      // 会话过期：不重复 toast，直接回登录页
      handleUnauthorized();
      return Promise.reject(error);
    }
    if (!silent) toast('error', text || '用户名或密码错误');
    return Promise.reject(error);
  }

  if (status === 428 || isPasswordChangeRequired(error)) {
    if (!silent) toast('warning', text || '首次登录需先修改默认口令');
    handleForcedPasswordChange();
    return Promise.reject(error);
  }

  if (!silent) {
    if (status === 403) toast('error', text || '没有权限执行该操作');
    else if (status === 429) toast('warning', text || '操作过于频繁，请稍后再试');
    else toast('error', text);
  }
  return Promise.reject(error);
}

function createRequestClient(baseURL: string) {
  const client = new RequestClient({
    baseURL,
    // cookie session 必须携带凭证；同源请求浏览器会自动带上 Cookie
    withCredentials: true,
    // 长耗时接口（备份/恢复/校验）由调用方按需覆盖；默认 60s
    timeout: 60_000,
    // 直接返回原始响应体（不做 code/data 拆包）
    responseReturn: 'raw',
  });

  client.addRequestInterceptor({
    fulfilled: async (config) => {
      // 不使用 Bearer token：认证完全依赖同源 cookie session
      if (config.headers) {
        // 清除可能被默认配置带上的 Authorization
        if (typeof (config.headers as any).delete === 'function') {
          (config.headers as any).delete('Authorization');
        } else {
          delete (config.headers as any).Authorization;
        }
        // FormData 上传交给浏览器生成 multipart boundary
        if (typeof FormData !== 'undefined' && config.data instanceof FormData) {
          if (typeof (config.headers as any).delete === 'function') {
            (config.headers as any).delete('Content-Type');
          } else {
            delete (config.headers as any)['Content-Type'];
          }
        }
      }
      config.withCredentials = true;
      config.headers = config.headers ?? ({} as any);
      (config.headers as any)['Accept-Language'] =
        i18n?.global?.locale?.value || preferences.app.locale || 'zh-CN';
      return config;
    },
  });

  client.addResponseInterceptor({
    fulfilled: (response) => response.data,
    rejected: (error) => handleError(error),
  });

  return client;
}

/** 业务 API 客户端：baseURL=/api，例如 requestClient.get('/rbac/me') → GET /api/rbac/me */
export const requestClient = createRequestClient(BASE);

/** 根路径客户端：baseURL=''，例如 rootRequestClient.post('/login', {...}) → POST /login */
export const rootRequestClient = createRequestClient(ROOT);

/** 兼容旧命名（与 rootRequestClient 等价） */
export const baseRequestClient = rootRequestClient;
