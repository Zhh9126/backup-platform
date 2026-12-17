<script lang="ts" setup>
/**
 * AIDBM 状态标签：把 running/success/failed/pending/... 统一映射为中文 + 颜色。
 * 可传 label 覆盖显示文本；未知状态原样显示（default 色）。
 *
 * 用法：<StatusTag :status="row.status" />
 */
import { computed } from 'vue';

import { Tag } from 'ant-design-vue';

import { statusColor, statusLabel } from '#/utils/aidbm';

defineOptions({ name: 'AidbmStatusTag' });

const props = withDefaults(
  defineProps<{
    /** 自定义颜色（AntD Tag color；优先级高于 status 自动映射） */
    color?: string;
    /** 自定义显示文本（优先级高于自动映射） */
    label?: string;
    /** 后端状态值 */
    status?: null | number | string;
  }>(),
  { color: '', label: '', status: '' },
);

const displayLabel = computed(() =>
  props.label ? props.label : statusLabel(props.status, '-'),
);
const displayColor = computed(() =>
  props.color ? props.color : statusColor(props.status),
);
</script>

<template>
  <Tag :color="displayColor" class="m-0">{{ displayLabel }}</Tag>
</template>
