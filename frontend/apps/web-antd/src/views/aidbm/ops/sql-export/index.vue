<script lang="ts" setup>
/**
 * SQL 导出（旧 /sql-export，隐藏别名页）。
 * 旧页提示「功能已并入 数据价值挖掘 → SQL 导出 标签页」，此处保留兼容书签/直链。
 * 菜单归属 datamining（隐藏路由守卫），功能项归属 logs。
 */
import { Alert } from 'ant-design-vue';

import { PageContainer } from '#/components/aidbm';

import SqlExportPanel from './SqlExportPanel.vue';

defineOptions({ name: 'AidbmOpsSqlExport' });
</script>

<template>
  <PageContainer
    title="SQL 导出"
    subtitle="平台侧直连导出：服务端游标分批取数，内存只与批大小有关，可导出远超内存的结果集（只读，单条 SELECT/WITH）"
  >
    <Alert
      class="mb-3"
      type="info"
      show-icon
      message="本页功能已并入「数据价值挖掘 → SQL 导出」标签页，此处保留仅为兼容旧书签/直链。"
    />
    <SqlExportPanel />
  </PageContainer>
</template>
