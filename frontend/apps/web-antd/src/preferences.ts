import { defineOverridesPreferences } from '@vben/preferences';

const base = import.meta.env.BASE_URL;

/**
 * AIDBM 项目偏好覆盖。
 * - 中文默认、主色 #0D9488、明暗主题切换（主题按钮在头部）
 * - accessMode=backend：菜单/路由全部来自 /api/rbac/me
 * - 清空所有 Vben 演示内容：远程头像/logo、通知、外部链接、语言切换、偏好设置面板、更新检查
 * - 用户下拉中保留「修改口令」与「退出登录」
 */
export const overridesPreferences = defineOverridesPreferences({
  app: {
    accessMode: 'backend',
    authPageLayout: 'panel-right',
    defaultAvatar: `${base}aidbm-avatar.svg`,
    defaultHomePath: '/dashboard',
    dynamicTitle: true,
    enableCheckUpdates: false,
    enableCopyPreferences: false,
    enablePreferences: false,
    enableRefreshToken: false,
    layout: 'sidebar-nav',
    locale: 'zh-CN',
    loginExpiredMode: 'page',
    name: 'AIDBM',
    watermark: false,
  },
  breadcrumb: {
    enable: true,
    hideOnlyOne: true,
    showHome: false,
    showIcon: true,
    styleType: 'normal',
  },
  copyright: {
    enable: false,
    settingShow: false,
  },
  footer: {
    enable: false,
  },
  header: {
    enable: true,
    mode: 'fixed',
  },
  logo: {
    enable: true,
    fit: 'contain',
    source: `${base}aidbm-logo.svg`,
    sourceDark: `${base}aidbm-logo.svg`,
    showText: true,
    logoMode: 'icon',
  },
  navigation: {
    accordion: true,
    split: true,
    styleType: 'rounded',
  },
  shortcutKeys: {
    enable: true,
    globalEscape: false,
    globalLockScreen: false,
    globalLogout: true,
    globalPreferences: false,
    globalSearch: false,
  },
  sidebar: {
    collapsed: false,
    collapsedButton: true,
    enable: true,
    expandOnHover: true,
    width: 232,
  },
  tabbar: {
    enable: true,
    keepAlive: true,
    persist: true,
    showIcon: true,
    styleType: 'chrome',
  },
  theme: {
    // #0D9488 → hsl(174.67 71.8% 31.57%)
    colorPrimary: 'hsl(174.67 71.8% 31.57%)',
    mode: 'light',
    radius: '0.5',
    fontSize: 14,
  },
  transition: {
    enable: true,
    loading: true,
    name: 'fade-slide',
    progress: true,
  },
  widget: {
    fullscreen: true,
    fullscreenButtonPosition: 'header',
    globalSearch: false,
    globalSearchButtonPosition: 'header',
    languageToggle: true,
    languageToggleButtonPosition: 'header',
    lockScreen: false,
    lockScreenButtonPosition: 'header',
    logoutButtonPosition: 'user-dropdown',
    notification: false,
    notificationButtonPosition: 'header',
    refresh: false,
    refreshButtonPosition: 'header',
    sidebarToggle: true,
    themeToggle: true,
    themeToggleButtonPosition: 'header',
    timezone: false,
    timezoneButtonPosition: 'header',
    order: ['languageToggle', 'themeToggle', 'fullscreen'],
  },
});
