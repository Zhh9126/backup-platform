import type { UserInfo } from '@vben/types';

import type { AidbmMePayload } from '#/aidbm/types';

import { requestClient } from '#/api/request';
import { fetchMe, mapMeToUserInfo } from '#/aidbm/session';

/**
 * 获取用户信息（Vben UserInfo 形状）。
 * 数据来自 GET /api/rbac/me；带缓存，登录后 guard 与菜单生成共用一次请求。
 */
export async function getUserInfoApi(): Promise<UserInfo> {
  const me = await fetchMe();
  return mapMeToUserInfo(me) as UserInfo;
}

/** 获取 /api/rbac/me 原始数据（force=true 时绕过缓存重新请求）。 */
export async function getMeApi(force = false): Promise<AidbmMePayload> {
  return fetchMe({ force });
}

/**
 * 修改当前用户口令（POST /api/rbac/me/password，现有端点）。
 * 成功后后端会清除 session 里的首次登录改密闸门。
 */
export async function changeMyPasswordApi(data: {
  new_password: string;
  old_password: string;
}): Promise<{ ok?: boolean; password_change_required?: boolean }> {
  return requestClient.post('/rbac/me/password', data);
}
