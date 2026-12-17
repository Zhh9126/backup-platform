/**
 * AIDBM 展示名常量（与 backup-platform/config.py 对齐）。
 *
 * 背景：旧模板 base.html 注入 window.__dbTypeNames = config.DB_DISPLAY_NAMES，
 * 但 /api/meta.display_names 来自引擎注册表，缺 os/ai/container/netdev/synology 等键。
 * SPA 侧保留同一份映射作为兜底，页面按「本地映射 > /api/meta.display_names > 原值」取值。
 */
export const DB_DISPLAY_NAMES: Record<string, string> = {
  ai: 'AI 模型',
  container: '容器/K8s',
  dameng: 'DM 达梦',
  docker: 'Docker 容器',
  elasticsearch: 'Elasticsearch',
  file: '文件',
  highgo: 'HighGo（瀚高）',
  k8s: 'Kubernetes',
  kingbase: 'KingBase',
  mariadb: 'MariaDB',
  mongodb: 'MongoDB',
  mysql: 'MySQL',
  ndmp: 'NAS（NDMP 带外备份）',
  neo4j: 'Neo4j',
  netdev: '网络设备',
  object_storage: '对象存储',
  oceanbase: 'OceanBase',
  opengauss: 'openGauss',
  opensearch: 'OpenSearch',
  oracle: 'Oracle',
  os: '操作系统',
  panwei: 'PanWeiDB（磐维）',
  postgresql: 'PostgreSQL',
  redis: 'Redis',
  san: 'LAN-Free 磁带（SAN 直连）',
  sqlserver: 'SQL Server',
  synology: 'NAS 存储（群晖 DSM）',
  tidb: 'TiDB',
  uxdb: 'UXDB（优炫）',
  vm: '虚拟机',
};

export const BACKUP_TYPE_DISPLAY_NAMES: Record<string, string> = {
  differential: '差异',
  full: '全量',
  incremental: '增量',
  mixed: '组合',
};

export const BACKUP_MODE_DISPLAY_NAMES: Record<string, string> = {
  custom: '自定义脚本',
  docker: '容器备份（Docker）',
  file: '文件备份',
  hot_copy: '应急热备（非归档）',
  k8s: '容器备份（Kubernetes）',
  logical: '逻辑备份',
  nas: 'NAS 快照',
  object: '对象存储',
  physical: '物理备份',
  vm: '虚拟机备份',
};

export const BACKUP_STATUS_DISPLAY_NAMES: Record<string, string> = {
  failed: '失败',
  never: '未运行',
  running: '运行中',
  simulated: '仿真',
  success: '成功',
};
