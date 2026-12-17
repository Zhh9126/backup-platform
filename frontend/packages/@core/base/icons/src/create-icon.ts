import { defineComponent, h } from 'vue';

// AIDBM: 使用 @iconify/vue 的离线构建，图标只从本地 addCollection 注册的集合读取，
// 运行时不会向 api.iconify.design 发起请求。
import { Icon } from '@iconify/vue/offline';

function createIconifyIcon(icon: string) {
  return defineComponent({
    name: `Icon-${icon}`,
    setup(props, { attrs }) {
      return () => h(Icon, { icon, ...props, ...attrs });
    },
  });
}

export { createIconifyIcon };
