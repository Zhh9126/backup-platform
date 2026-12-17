<script lang="ts" setup>
/**
 * AIDBM 页面容器：统一页面内边距 / 标题区 / 内容卡片。
 *
 * 用法：
 *   <PageContainer title="备份任务" subtitle="...">
 *     <template #extra><Button type="primary">新建</Button></template>
 *     ...页面内容...
 *   </PageContainer>
 *
 * 不需要卡片包裹（如整页表格/大屏）时传 :card="false"。
 */
import { Card } from 'ant-design-vue';

import PageHeader from './PageHeader.vue';

defineOptions({ name: 'AidbmPageContainer' });

withDefaults(
  defineProps<{
    /** 是否用卡片包裹内容，默认 true */
    card?: boolean;
    /** 内容区自定义 class */
    contentClass?: string;
    /** 说明文字（subtitle 的别名） */
    description?: string;
    /** 内容加载中（仅 card 模式生效） */
    loading?: boolean;
    /** 副标题 */
    subtitle?: string;
    /** 标题；不传且无 extra/tag 插槽时不渲染标题区 */
    title?: string;
  }>(),
  {
    card: true,
    contentClass: '',
    description: '',
    loading: false,
    subtitle: '',
    title: '',
  },
);
</script>

<template>
  <div class="aidbm-page flex h-full min-h-0 flex-col gap-3 p-4">
    <PageHeader
      v-if="title || subtitle || description || $slots.extra || $slots.tag || $slots.subtitle"
      :description="description"
      :subtitle="subtitle"
      :title="title"
    >
      <template v-if="$slots.tag" #tag><slot name="tag"></slot></template>
      <template v-if="$slots.subtitle" #subtitle><slot name="subtitle"></slot></template>
      <template v-if="$slots.extra" #extra><slot name="extra"></slot></template>
    </PageHeader>
    <Card
      v-if="card"
      :body-style="{ padding: '16px' }"
      :bordered="false"
      :loading="loading"
      class="aidbm-page__card min-h-0 flex-1 overflow-auto"
    >
      <div :class="contentClass">
        <slot></slot>
      </div>
    </Card>
    <div v-else :class="['min-h-0 flex-1 overflow-auto', contentClass]">
      <slot></slot>
    </div>
  </div>
</template>
