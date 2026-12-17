<script lang="ts" setup>
/**
 * 页面占位：菜单已在 /api/rbac/me 中放行、但对应域清单（manifests/clusters/*.ts）
 * 尚未提供组件时的兜底页面。集成阶段 check:manifests:strict 会阻止遗漏上线。
 */
import { useRoute, useRouter } from 'vue-router';

import { Button, Result } from 'ant-design-vue';

import { DASHBOARD_PATH } from '#/aidbm/constants';

defineOptions({ name: 'AidbmPlaceholder' });

const route = useRoute();
const router = useRouter();

function goHome() {
  void router.push(DASHBOARD_PATH);
}

function goOldPage() {
  // 旧页面仍保留在 Flask：/tasks 等（去掉 /ui 前缀定位到旧路由）
  const oldPath = route.path.startsWith('/ui/') ? route.path.slice(3) : route.path;
  window.location.href = oldPath === DASHBOARD_PATH ? '/' : oldPath;
}
</script>

<template>
  <div class="flex size-full min-h-80 items-center justify-center p-6">
    <Result status="info" title="页面建设中" :sub-title="`${route.path} 的页面尚未完成迁移`">
      <template #extra>
        <Button type="primary" @click="goHome">返回仪表看板</Button>
        <Button @click="goOldPage">访问旧版页面</Button>
      </template>
    </Result>
  </div>
</template>
