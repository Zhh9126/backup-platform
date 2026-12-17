<script lang="ts" setup>
/**
 * AIDBM 页面标题区：标题 + 说明 + 右侧操作区。
 * 用法：<PageHeader title="备份任务" subtitle="..."><template #extra><Button /></template></PageHeader>
 */
defineOptions({ name: 'AidbmPageHeader' });

withDefaults(
  defineProps<{
    /** 说明文字（subtitle 的别名） */
    description?: string;
    /** 标题 */
    title?: string;
    /** 副标题 */
    subtitle?: string;
  }>(),
  { description: '', subtitle: '', title: '' },
);
</script>

<template>
  <div class="aidbm-page-header flex flex-wrap items-start justify-between gap-3">
    <div class="min-w-0">
      <div class="flex flex-wrap items-center gap-2">
        <h2 class="m-0 text-lg font-semibold leading-7 text-foreground">
          {{ title }}
        </h2>
        <slot name="tag"></slot>
      </div>
      <p
        v-if="subtitle || description || $slots.subtitle"
        class="mt-1 mb-0 text-sm text-muted-foreground"
      >
        <slot name="subtitle">{{ subtitle || description }}</slot>
      </p>
    </div>
    <div v-if="$slots.extra" class="flex flex-wrap items-center gap-2">
      <slot name="extra"></slot>
    </div>
  </div>
</template>
