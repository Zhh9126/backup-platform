<script lang="ts" setup>
/**
 * AIDBM 时间展示：统一格式化为 YYYY-MM-DD HH:mm:ss，空值显示 fallback。
 * 用法：<TimeText :value="row.created_at" />
 */
import { computed } from 'vue';

import { formatDateTime } from '#/utils/aidbm';

defineOptions({ name: 'AidbmTimeText' });

const props = withDefaults(
  defineProps<{
    fallback?: string;
    value?: null | number | string;
  }>(),
  { fallback: '-', value: '' },
);

const text = computed(() => formatDateTime(props.value, props.fallback));
</script>

<template>
  <span class="whitespace-nowrap">{{ text }}</span>
</template>
