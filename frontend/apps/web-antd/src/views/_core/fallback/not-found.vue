<script lang="ts" setup>
import { Fallback } from '@vben/common-ui';

import { DASHBOARD_PATH } from '#/aidbm/constants';

defineOptions({ name: 'Fallback404' });
</script>

<template>
  <Fallback :home-path="DASHBOARD_PATH" status="404" />
</template>
