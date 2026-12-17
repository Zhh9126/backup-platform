<script lang="ts" setup>
import { Fallback } from '@vben/common-ui';

import { DASHBOARD_PATH } from '#/aidbm/constants';

defineOptions({ name: 'Fallback403' });
</script>

<template>
  <Fallback
    :home-path="DASHBOARD_PATH"
    description="当前账号未获授权访问该页面/菜单。如需使用，请联系管理员分配对应菜单或功能项。"
    status="403"
  />
</template>
