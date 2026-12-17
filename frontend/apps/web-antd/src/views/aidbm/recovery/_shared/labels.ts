/**
 * 恢复 / 记录域展示与业务口径辅助（对应旧 restore-center.js / app.js / restore_verify.js）。
 * 仅放在 recovery 域内，避免改动共享层。
 */

export type RestoreCategory = 'ai' | 'db' | 'file' | 'netdev' | 'obj' | 'os' | 'vm';

export const RESTORE_CATEGORIES: RestoreCategory[] = [
  'db',
  'file',
  'obj',
  'vm',
  'os',
  'ai',
  'netdev',
];

export const CATEGORY_LABELS: Record<string, string> = {
  db: '数据库恢复',
  file: '文件/NAS恢复',
  obj: '对象存储恢复',
  vm: '虚拟机恢复',
  os: '操作系统恢复',
  ai: 'AI 大模型恢复',
  netdev: '网络设备恢复',
};

/** 旧 restore-center.js 的「前往备份管理」跳转。 */
export const CATEGORY_BACKUP_ROUTE: Record<string, string> = {
  db: '/tasks',
  file: '/file_backup',
  obj: '/object_storage',
  vm: '/vm',
  os: '/os-backup',
  ai: '/ai_backup',
  netdev: '/netdev',
};

export const RESTORE_MODES: Record<string, string> = {
  physical: '物理备份',
  logical: '逻辑备份',
  custom: '自定义备份',
  hot_copy: '热拷贝',
  full: '全量',
  incremental: '增量',
  differential: '差异',
  snapshot: '快照',
  synthetic_full: '合成全量',
  file: '文件备份',
  object: '对象备份',
  vm: '虚拟机备份',
  nas: 'NAS 备份',
  config: '配置备份',
  group: '组恢复点',
};

export function restoreModeLabel(mode: any, fallback = '—'): string {
  const raw = String(mode ?? '').trim();
  if (!raw) return fallback;
  return RESTORE_MODES[raw] || raw;
}

/** 与 core/recovery_catalog.category_of 保持同一口径（用于 records 恢复跳转）。 */
const FILE_LIKE_TYPES = new Set([
  'file',
  'synology',
  'docker',
  'k8s',
  'container',
  'san',
  'ndmp',
  'nas',
  'hdfs',
  'tape',
]);

export function categoryOfDbType(dbType: any): RestoreCategory {
  const t = String(dbType ?? '')
    .trim()
    .toLowerCase();
  if (FILE_LIKE_TYPES.has(t)) return 'file';
  if (t === 'object_storage') return 'obj';
  if (t === 'vm') return 'vm';
  if (t === 'os') return 'os';
  if (['ai', 'ai_model', 'llm', 'ai_workload'].includes(t)) return 'ai';
  if (['netdev', 'network'].includes(t)) return 'netdev';
  return 'db';
}

/** 与旧 app.js 的 REC_TYPE_GROUPS / recTypeMatch 同一口径。 */
export const REC_TYPE_GROUPS: Record<string, string[]> = {
  file: ['file', 'hdfs'],
  object_storage: ['object_storage'],
  nas: ['synology', 'ndmp'],
  netdev: ['netdev'],
  os: ['os'],
  vm: ['vm'],
  container: ['container', 'docker', 'k8s'],
  ai: ['ai', 'ai_backup'],
  rag: ['rag', 'rag_backup'],
  tape: ['san', 'tape'],
};

export const REC_SPECIAL_TYPES: string[] = [
  'san',
  ...Object.values(REC_TYPE_GROUPS).flat(),
];

export function recTypeMatch(row: any, typeKey: string): boolean {
  if (!typeKey) return true;
  const dt = String(row?.db_type || '').toLowerCase();
  if (typeKey === 'db') return !REC_SPECIAL_TYPES.includes(dt);
  return (REC_TYPE_GROUPS[typeKey] || []).includes(dt);
}

export const RECORD_TYPE_OPTIONS: Array<{ label: string; value: string }> = [
  { label: '全部类型', value: '' },
  { label: '库表数据', value: 'db' },
  { label: '文件目录', value: 'file' },
  { label: '对象存储', value: 'object_storage' },
  { label: '网络存储', value: 'nas' },
  { label: '网络设备', value: 'netdev' },
  { label: '操作系统', value: 'os' },
  { label: '虚机平台', value: 'vm' },
  { label: '容器集群', value: 'container' },
  { label: 'AI 模型', value: 'ai' },
  { label: '知识库', value: 'rag' },
];

export const RESTORE_RECORD_TYPE_OPTIONS = RECORD_TYPE_OPTIONS.filter(
  (o) => o.value !== 'tape',
);

/** 恢复数据量：实测口径优先，缺则回退产物口径（与旧 restoreVolumeText 一致）。 */
export function restoreVolumeText(row: any): string {
  const has = (v: any) => v !== undefined && v !== null && v !== '';
  if (has(row?.restored_tables) || has(row?.restored_rows) || has(row?.restored_size_human)) {
    const parts: string[] = [];
    if (has(row.restored_size_human)) parts.push(String(row.restored_size_human));
    if (has(row.restored_tables)) parts.push(`${row.restored_tables} 表`);
    if (has(row.restored_rows)) parts.push(`${row.restored_rows} 行`);
    return `实测 ${parts.length ? parts.join(' · ') : '-'}`;
  }
  const art =
    row?.restore_size_human && row.restore_size_human !== '-' ? String(row.restore_size_human) : '';
  return art ? `产物 ${art}` : '';
}

export function restoreVolumeTitle(row: any): string {
  const base =
    '恢复数据量：实测=恢复后目标库统计（体积/表数/行数，行数为统计估算值）；产物=备份文件落盘体积（压缩后）';
  return row?.restored_measure_note ? `${base}；${row.restored_measure_note}` : base;
}

/** cron 表达式中文描述（与旧 restore_verify.js 同逻辑）。 */
export function cronZh(expr: any): string {
  const s = String(expr ?? '').trim();
  if (!s) return '—';
  const p = s.split(/\s+/);
  if (p.length !== 5) return s;
  const [minute, hour, dom, month, dow] = p as [string, string, string, string, string];
  const week: Record<string, string> = {
    '0': '日',
    '7': '日',
    '1': '一',
    '2': '二',
    '3': '三',
    '4': '四',
    '5': '五',
    '6': '六',
  };
  const pad2 = (n: string) => String(n).padStart(2, '0');
  const hm = (h: string, m: string) => `${pad2(h)}:${pad2(m)}`;
  if (dom === '*' && month === '*' && dow === '*' && /^\d+$/.test(hour) && /^\d+$/.test(minute)) {
    return `每天 ${hm(hour, minute)} 触发`;
  }
  if (dom === '*' && month === '*' && dow === '*' && hour === '*' && minute.startsWith('/')) {
    return `每 ${minute.slice(1)} 分钟`;
  }
  if (dom === '*' && month === '*' && dow === '*' && hour.startsWith('/') && minute === '0') {
    return `每 ${hour.slice(1)} 小时`;
  }
  if (
    dom === '*' &&
    month === '*' &&
    /^\d+$/.test(dow) &&
    /^\d+$/.test(hour) &&
    /^\d+$/.test(minute)
  ) {
    return `每周${week[dow] || dow} ${hm(hour, minute)} 触发`;
  }
  return `定时：${s}`;
}

export function verifyScheduleLabel(policy: any): string {
  const type = policy?.schedule_type;
  if (type === 'manual') return '手动';
  if (type === 'cron') return cronZh(policy?.cron_expr);
  if (type === 'interval') return `每 ${policy?.interval_minutes || '?'} 分钟`;
  return '—';
}

export function compareScheduleLabel(task: any): string {
  const type = task?.schedule_type;
  if (!type || type === 'manual') return '手动';
  if (type === 'cron') return cronZh(task?.cron_expr);
  if (type === 'interval') return `每 ${task?.interval_minutes || '?'} 分钟`;
  return '—';
}

/** 恢复测试报告的证据结论摘要（旧 RV.evidenceTitle）。 */
export function verifyEvidenceTitle(report: any): string {
  const ev = report?.evidence || {};
  const auto = ev.auto_restore_test || null;
  if (auto && auto.verified) {
    return (
      '自动恢复测试' +
      (auto.cleaned ? '（演练副本已清理）' : '') +
      (auto.waited_sec ? ` · 等待 ${auto.waited_sec}s` : '')
    );
  }
  if (auto && (auto.reason || auto.created)) return '自动恢复测试未通过';
  if (report?.verification_level === 'runtime') return '隔离副本查询';
  if (report?.verification_level === 'artifact') return '备份产物检查（未做实启）';
  return '历史证据待补充';
}

export const TEST_STATUS_LABELS: Record<string, string> = {
  passed: '通过',
  partial: '部分通过',
  failed: '失败',
  skipped: '跳过',
  running: '进行中',
};

export const TEST_STATUS_COLORS: Record<string, string> = {
  passed: 'success',
  partial: 'warning',
  failed: 'error',
  skipped: 'default',
  running: 'processing',
};

export const TEST_LEVEL_LABELS: Record<string, string> = {
  external_real: '外部实机测试',
  platform_real: '平台实机测试',
  contract: '接口 / 模拟契约',
  regression: '自动化回归',
};

export const TEST_CATEGORY_OPTIONS = [
  { label: '全部分类', value: '' },
  { label: '虚拟机', value: 'vm' },
  { label: '数据库', value: 'database' },
  { label: '克隆', value: 'clone' },
  { label: '存储', value: 'storage' },
  { label: 'Agent', value: 'agent' },
  { label: '恢复', value: 'recovery' },
  { label: '系统回归', value: 'system' },
];

export const DIFF_OP_LABELS: Record<string, { color: string; label: string }> = {
  missing_in_target: { color: 'error', label: '目标缺行' },
  extra_in_target: { color: 'warning', label: '目标多行' },
  changed: { color: 'processing', label: '数据不同' },
};

export const COMPARE_LEVEL_LABELS: Record<string, string> = {
  quick: '快检',
  standard: '标准',
  deep: '深度',
};

export const PRECHECK_ITEM_NAMES: Record<string, string> = {
  task_config: '任务配置',
  ssh_channel: 'SSH 通道',
  source_connectivity: '源库连通',
  backup_tools: '备份工具',
  object_readability: '对象可读性',
  physical_note: '物理模式提示',
  rman_dir: 'RMAN 备份目录',
  remote_stage: '远端暂存目录',
  data_dir_hygiene: '数据目录卫生',
  bad_block: '坏块检测',
  disk_space: '存储空间',
  artifact: '备份产物',
  integrity: '完整性校验',
  structure: '结构探测',
  target_channel: '恢复目标',
  restore_tools: '恢复工具',
  target_db: '目标库连通',
  restore_space: '恢复空间',
};

export const PRECHECK_LEVEL_LABELS: Record<string, string> = {
  pass: '通过',
  warn: '警告',
  fail: '阻断',
  skip: '跳过',
  unknown: '未知',
};

export const PRECHECK_LEVEL_COLORS: Record<string, string> = {
  pass: 'success',
  warn: 'warning',
  fail: 'error',
  skip: 'default',
  unknown: 'default',
};

export const PRECHECK_HEAD_LABELS: Record<string, string> = {
  pass: '可以执行',
  warn: '有风险，可尝试执行',
  fail: '存在阻断项，请先修复',
  unknown: '无法判定',
};

/** 后端 JSON 字段可能是字符串或对象：安全解析。 */
export function parseMaybeJson<T = any>(value: any, fallback: T): T {
  if (value === null || value === undefined || value === '') return fallback;
  if (typeof value === 'object') return value as T;
  try {
    return JSON.parse(String(value)) as T;
  } catch {
    return fallback;
  }
}

/** 对象连接/主机选择的 options 生成辅助。 */
export function toOptions(
  rows: any[],
  labelFn: (row: any) => string,
  valueKey = 'id',
): Array<{ label: string; value: any }> {
  return rows.map((row) => ({ label: labelFn(row), value: row?.[valueKey] }));
}
