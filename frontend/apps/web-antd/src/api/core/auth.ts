/**
 * AIDBM 认证接口（复用现有后端端点，不新增 API）。
 *  - 登录：POST /login（JSON：{username, password}），后端写入 Flask session cookie
 *  - 退出：GET /logout（清 session，302 到旧登录页；fetch 不跟随跳转）
 *  - 当前用户/权限/菜单：GET /api/rbac/me
 */
import type { AidbmLoginResult } from '#/aidbm/types';

import { rootRequestClient } from '#/api/request';
import { clearMeCache, fetchMe, mapMeToAccessCodes } from '#/aidbm/session';

export namespace AuthApi {
  /** 登录接口参数 */
  export interface LoginParams {
    password: string;
    username: string;
  }

  /** 登录接口返回值 */
  export type LoginResult = AidbmLoginResult;
}

/** 登录（同源 cookie session；成功返回 { ok, user, must_change_password, password_change_required }） */
export async function loginApi(data: AuthApi.LoginParams): Promise<AuthApi.LoginResult> {
  return rootRequestClient.post<AuthApi.LoginResult>('/login', {
    password: data.password ?? '',
    username: String(data.username ?? '').trim(),
  });
}

/**
 * 退出登录：GET /logout（后端 session.clear() 并 302）。
 * 使用 redirect:'manual' 避免 fetch 跟随到旧 /login HTML；302 响应里的
 * Set-Cookie 仍会被浏览器处理，从而清掉会话 cookie。
 */
export async function logoutApi(): Promise<void> {
  clearMeCache();
  try {
    await fetch('/logout', {
      cache: 'no-store',
      credentials: 'include',
      method: 'GET',
      redirect: 'manual',
    });
  } catch {
    // 网络异常也继续清本地状态，避免用户卡在已登录界面
  }
}

/** 获取用户权限码（来自 /api/rbac/me.permissions）。 */
export async function getAccessCodesApi(): Promise<string[]> {
  const me = await fetchMe();
  return mapMeToAccessCodes(me);
}
