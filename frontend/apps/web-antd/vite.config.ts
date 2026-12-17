import { defineConfig } from '@vben/vite-config';

// AIDBM：开发服务器端口 5666、base=/ui/；后端 Flask 运行在 http://127.0.0.1:8090。
// 代理保留 Host（changeOrigin:false），Flask 的 CSRF Origin/Referer 同源校验才能通过。
const BACKEND = 'http://127.0.0.1:8090';

const backendProxy = {
  changeOrigin: false,
  target: BACKEND,
  ws: false,
};

export default defineConfig(async () => {
  return {
    application: {},
    vite: {
      resolve: {
        dedupe: ['vue-router'],
      },
      server: {
        port: 5666,
        proxy: {
          '/api': { ...backendProxy },
          '/brand': { ...backendProxy },
          '/login': { ...backendProxy },
          '/logout': { ...backendProxy },
          '/static': { ...backendProxy },
        },
      },
    },
  };
});
