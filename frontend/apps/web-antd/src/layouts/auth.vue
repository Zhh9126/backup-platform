<script lang="ts" setup>
import { computed } from 'vue';

import { AuthPageLayout } from '@vben/layouts';
import { preferences } from '@vben/preferences';

const appName = computed(() => preferences.app.name || 'AIDBM');
const logo = computed(() => preferences.logo.source);
const logoDark = computed(() => preferences.logo.sourceDark || preferences.logo.source);
</script>

<template>
  <AuthPageLayout
    :app-name="appName"
    :logo="logo"
    :logo-dark="logoDark"
    page-description="AI 原生 · 数据库备份 · 数据恢复 · 容灾演练"
    page-title="AIDBM 智能灾备管理平台"
  >
  </AuthPageLayout>
</template>
