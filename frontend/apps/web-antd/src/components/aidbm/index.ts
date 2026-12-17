/**
 * AIDBM 共享组件（builder 可直接从 '#/components/aidbm' 引入）。
 *
 *  - PageContainer：页面容器（标题 + 说明 + 操作区 + 卡片内容）
 *  - PageHeader：仅标题区
 *  - StatusTag：状态标签（状态值 → 中文 + 颜色）
 *  - TimeText：时间展示（统一格式化）
 */
export { default as PageContainer } from './PageContainer.vue';
export { default as PageHeader } from './PageHeader.vue';
export { default as StatusTag } from './StatusTag.vue';
export { default as TimeText } from './TimeText.vue';
