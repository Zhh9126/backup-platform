/** AIDBM 固定路径与占位令牌（避免 api/request 与 session 循环依赖）。 */
export const DASHBOARD_PATH = '/dashboard';
export const CHANGE_PASSWORD_PATH = '/change-password';
export const FORBIDDEN_PATH = '/403';
export const LOGIN_ROUTE_PATH = '/login';

/** 登录成功后写入 Vben accessStore 的占位 token（仅用于 guard；真实会话是 cookie） */
export const AIDBM_PLACEHOLDER_TOKEN = 'aidbm-session';
