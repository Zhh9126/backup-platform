/**
 * 展示名 / 状态色辅助。与 AIDBM 后端既有状态取值对齐，页面无需各自硬编码。
 */
import {
  BACKUP_MODE_DISPLAY_NAMES,
  BACKUP_STATUS_DISPLAY_NAMES,
  BACKUP_TYPE_DISPLAY_NAMES,
  DB_DISPLAY_NAMES,
} from '#/aidbm/constants';

/**
 * 数据库/负载类型显示名。
 * 优先级：/api/meta.display_names（传入时）> 本地 config.DB_DISPLAY_NAMES 对齐表 > 原值。
 */
export function dbDisplayName(
  dbType: any,
  metaDisplayNames?: Record<string, string> | null,
  fallback = '-',
): string {
  const raw = String(dbType ?? '').trim();
  if (!raw) return fallback;
  const key = raw.toLowerCase();
  return metaDisplayNames?.[raw] || metaDisplayNames?.[key] || DB_DISPLAY_NAMES[key] || raw;
}
/** 别名：与旧模板 window.__dbTypeNames 语义一致。 */
export const dbTypeLabel = dbDisplayName;

export function backupTypeLabel(type: any, fallback = '-'): string {
  const raw = String(type ?? '').trim();
  if (!raw) return fallback;
  return BACKUP_TYPE_DISPLAY_NAMES[raw.toLowerCase()] || raw;
}

export function backupModeLabel(mode: any, fallback = '-'): string {
  const raw = String(mode ?? '').trim();
  if (!raw) return fallback;
  return BACKUP_MODE_DISPLAY_NAMES[raw.toLowerCase()] || raw;
}

export function backupStatusLabel(status: any, fallback = '-'): string {
  const raw = String(status ?? '').trim();
  if (!raw) return fallback;
  return BACKUP_STATUS_DISPLAY_NAMES[raw.toLowerCase()] || raw;
}

export type StatusColor =
  | 'default'
  | 'error'
  | 'processing'
  | 'success'
  | 'warning';

/** 状态 → Ant Design Tag 预设色。 */
export function statusColor(status: any): StatusColor {
  const s = String(status ?? '').trim().toLowerCase();
  if (['success', 'successful', 'completed', 'complete', 'done', 'ok', 'passed', 'enabled', 'active', 'online', 'healthy', 'normal', 'available', '全量', '成功', '已完成', '正常', '启用'].includes(s)) {
    return 'success';
  }
  if (['failed', 'fail', 'error', 'errored', 'failure', 'denied', 'disabled', 'offline', 'unhealthy', '异常', '失败', '已停用', '禁用'].includes(s)) {
    return 'error';
  }
  if (['running', 'in_progress', 'processing', 'pending_run', 'backing', 'restoring', 'syncing', 'migrating', 'verifying', 'queued', 'pending', 'waiting', 'created', 'starting', '运行中', '执行中', '进行中', '排队中', '等待中'].includes(s)) {
    return 'processing';
  }
  if (['warning', 'warn', 'partial', 'partial_success', 'degraded', 'expired', 'timeout', 'paused', 'stopped', 'cancelled', 'canceled', 'skipped', 'never', 'simulated', 'warning', '警告', '部分成功', '已暂停', '已停止', '已取消', '未运行', '仿真'].includes(s)) {
    return 'warning';
  }
  return 'default';
}

/** 状态 → 中文标签（未知值原样返回）。 */
export function statusLabel(status: any, fallback = '-'): string {
  const raw = String(status ?? '').trim();
  if (!raw) return fallback;
  const s = raw.toLowerCase();
  const map: Record<string, string> = {
    active: '启用',
    backing: '备份中',
    cancelled: '已取消',
    canceled: '已取消',
    complete: '已完成',
    completed: '已完成',
    created: '已创建',
    degraded: '降级',
    denied: '已拒绝',
    disabled: '已停用',
    done: '已完成',
    enabled: '启用',
    error: '失败',
    expired: '已过期',
    fail: '失败',
    failed: '失败',
    failure: '失败',
    healthy: '正常',
    in_progress: '进行中',
    migrating: '迁移中',
    never: '未运行',
    normal: '正常',
    offline: '离线',
    ok: '正常',
    online: '在线',
    partial: '部分成功',
    partial_success: '部分成功',
    paused: '已暂停',
    pending: '等待中',
    processing: '处理中',
    queued: '排队中',
    restoring: '恢复中',
    running: '运行中',
    simulated: '仿真',
    skipped: '已跳过',
    starting: '启动中',
    stopped: '已停止',
    success: '成功',
    successful: '成功',
    syncing: '同步中',
    timeout: '超时',
    unhealthy: '异常',
    verifying: '校验中',
    waiting: '等待中',
    warning: '警告',
  };
  return map[s] || backupStatusLabel(raw, raw);
}

export {
  BACKUP_MODE_DISPLAY_NAMES,
  BACKUP_STATUS_DISPLAY_NAMES,
  BACKUP_TYPE_DISPLAY_NAMES,
  DB_DISPLAY_NAMES,
};
