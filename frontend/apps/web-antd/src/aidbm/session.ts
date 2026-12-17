/**
 * AIDBM 会话与当前用户：GET /api/rbac/me（cookie session）。
 *
 * 登录流程：
 *   POST /login (JSON) → 写入占位 accessToken → fetchMe() → 设置用户/权限/菜单
 * 菜单与权限都来自 /api/rbac/me，不新增后端接口。
 */
import type { UserInfo } from '@vben/types';

import { requestClient } from '#/api/request';

import type { AidbmMePayload } from './types';

export { AIDBM_PLACEHOLDER_TOKEN, CHANGE_PASSWORD_PATH } from './constants';

let cachedMe: AidbmMePayload | null = null;
let pendingMe: null | Promise<AidbmMePayload> = null;

/** 获取当前用户（带内存缓存；force=true 强制刷新）。 */
export async function fetchMe(options: { force?: boolean } = {}): Promise<AidbmMePayload> {
  if (!options.force) {
    if (cachedMe) return cachedMe;
    if (pendingMe) return pendingMe;
  }
  const request = requestClient
    .get<AidbmMePayload>('/rbac/me')
    .then((me) => {
      cachedMe = me;
      return me;
    })
    .finally(() => {
      pendingMe = null;
    });
  pendingMe = request;
  return request;
}

/** 清除缓存的 /api/rbac/me（登录、退出、改密后调用）。 */
export function clearMeCache(): void {
  cachedMe = null;
  pendingMe = null;
}

/** 仅读取已缓存的 me（不触发请求）；没有缓存返回 null。 */
export function peekMe(): AidbmMePayload | null {
  return cachedMe;
}

/** 把 /api/rbac/me 映射为 Vben UserInfo。 */
export function mapMeToUserInfo(me: AidbmMePayload): UserInfo &
  Record<string, any> {
  const username = String(me?.username || '');
  const realName = String(me?.display_name || me?.username || '用户');
  return {
    avatar: `${import.meta.env.BASE_URL}aidbm-avatar.svg`,
    // 以下为 AIDBM 扩展字段（Vben BasicUserInfo 允许索引签名）
    displayName: realName,
    homePath: '/dashboard',
    menus: Array.isArray(me?.menus) ? me.menus : [],
    mustChangePassword: Boolean(me?.must_change_password),
    passwordChangeRequired: Boolean(me?.password_change_required),
    permissions: Array.isArray(me?.permissions) ? me.permissions : [],
    realName,
    role: me?.role || '',
    roles: me?.role ? [String(me.role)] : [],
    userId: username,
    username,
  } as unknown as UserInfo & Record<string, any>;
}

/** 权限码（后续可用于 v-access 指令）。 */
export function mapMeToAccessCodes(me: AidbmMePayload): string[] {
  return Array.isArray(me?.permissions) ? me.permissions : [];
}
