import { initPreferences, updatePreferences } from '@vben/preferences';
import { unmountGlobalLoading } from '@vben/utils';

import { overridesPreferences } from './preferences';

/**
 * 应用初始化完成之后再进行页面加载渲染
 */
async function initApplication() {
  // name用于指定项目唯一标识
  // 用于区分不同项目的偏好设置以及存储数据的key前缀以及其他一些需要隔离的数据
  const env = import.meta.env.PROD ? 'prod' : 'dev';
  const appVersion = import.meta.env.VITE_APP_VERSION;
  const namespace = `${import.meta.env.VITE_APP_NAMESPACE}-${appVersion}-${env}`;

  // app偏好设置初始化（AIDBM：无扩展偏好面板）
  await initPreferences({
    namespace,
    overrides: overridesPreferences,
  });

  // 兼容旧版本本地偏好：此前语言开关与页签能力可能已被旧默认值覆盖；
  // 升级后强制开启多语言入口与多页签，避免老用户浏览器继续显示旧布局。
  updatePreferences({
    tabbar: {
      enable: true,
      keepAlive: true,
      persist: true,
      showIcon: true,
      styleType: 'chrome',
    },
    widget: {
      languageToggle: true,
      order: ['languageToggle', 'themeToggle', 'fullscreen'],
    },
  });

  // 启动应用并挂载
  // vue应用主要逻辑及视图
  const { bootstrap } = await import('./bootstrap');
  await bootstrap(namespace);

  // 移除并销毁loading
  unmountGlobalLoading();
}

void initApplication();
