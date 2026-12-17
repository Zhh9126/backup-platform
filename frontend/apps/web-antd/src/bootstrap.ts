import { createApp, watch, watchEffect } from 'vue';

import { registerAccessDirective } from '@vben/access';
import { registerLoadingDirective } from '@vben/common-ui/es/loading';
import { preferences } from '@vben/preferences';
import { initStores } from '@vben/stores';
import '@vben/styles';
import '@vben/styles/antd';

import { useTitle } from '@vueuse/core';

import { $t, setupI18n } from '#/locales';

import { setupAidbmIcons } from './aidbm/icons';
import {
  isAidbmEnglishLocale,
  startAidbmTranslation,
  translateAidbmTitle,
} from './aidbm/i18n';
import { initComponentAdapter } from './adapter/component';
import { initSetupVbenForm } from './adapter/form';
import App from './app.vue';
import { router } from './router';
import './styles/aidbm.css';

async function bootstrap(namespace: string) {
  // AIDBM：先注册本地离线图标集合（lucide 子集），避免任何 Iconify 远程请求
  setupAidbmIcons();

  // 初始化组件适配器
  await initComponentAdapter();

  // 初始化表单组件
  await initSetupVbenForm();

  // // 设置弹窗的默认配置
  // setDefaultModalProps({
  //   fullscreenButton: false,
  // });
  // // 设置抽屉的默认配置
  // setDefaultDrawerProps({
  //   zIndex: 1020,
  // });

  const app = createApp(App);

  // 注册v-loading指令
  registerLoadingDirective(app, {
    loading: 'loading', // 在这里可以自定义指令名称，也可以明确提供false表示不注册这个指令
    spinning: 'spinning',
  });

  // 国际化 i18n 配置
  await setupI18n(app);

  // 语言切换：AIDBM 业务页面通过 DOM 词典翻译，切换后整页重载以保证
  // 已经渲染的中文/英文文本、菜单、页签和标题同时更新。
  let initialLocale = preferences.app.locale;
  watch(
    () => preferences.app.locale,
    (locale) => {
      if (locale && locale !== initialLocale) {
        initialLocale = locale;
        window.setTimeout(() => window.location.reload(), 50);
      }
    },
  );

  // 配置 pinia-tore
  await initStores(app, { namespace });

  // 安装权限指令
  registerAccessDirective(app);

  // 初始化 tippy
  const { initTippy } = await import('@vben/common-ui/es/tippy');
  initTippy(app);

  // 配置路由及路由守卫
  app.use(router);

  // 配置Motion插件
  const { MotionPlugin } = await import('@vben/plugins/motion');
  app.use(MotionPlugin);

  // 动态更新标题
  watchEffect(() => {
    if (preferences.app.dynamicTitle) {
      const routeTitle = router.currentRoute.value.meta?.title;
      const rawTitle = routeTitle ? String($t(routeTitle)) : '';
      const titleText = isAidbmEnglishLocale(preferences.app.locale)
        ? translateAidbmTitle(rawTitle)
        : rawTitle;
      const pageTitle =
        (routeTitle ? `${titleText} - ` : '') + preferences.app.name;
      useTitle(pageTitle);
    }
  });

  app.mount('#app');

  // 英文模式下启动 AIDBM 业务文案的 DOM 翻译（按词典匹配，覆盖动态内容）
  if (isAidbmEnglishLocale(preferences.app.locale)) {
    startAidbmTranslation();
  }
}

export { bootstrap };
