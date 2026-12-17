/**
 * AIDBM 存储 / 实时保护域 API 封装。
 *
 * 仅封装现有 Flask 端点（/api 兼容路径，requestClient baseURL=/api），
 * 不新增/不修改后端。返回值为请求层原始 body（裸数组 / {items} / {ok,data} 等），
 * 页面用 #/utils/aidbm 的 asList / isApiError 等兼容工具解析。
 */
import { requestClient } from '#/api/request';

// ---------------------------------------------------------------------------
// 存储介质总览
// ---------------------------------------------------------------------------
export const storageMediaApi = {
  overview: () => requestClient.get('/storage/media'),
  probe: (targetId: number | string) =>
    requestClient.post(`/storage/media/${targetId}/probe`),
};

// ---------------------------------------------------------------------------
// 存储设备 / 本地根目录 / 池复制 / 生命周期 / 诊断
// ---------------------------------------------------------------------------
export const storageApi = {
  localRoot: () => requestClient.get('/storage/local-root'),
  updateLocalRoot: (data: Record<string, any>) =>
    requestClient.put('/storage/local-root', data),
  pathInfo: (path: string) =>
    requestClient.get(`/path-info?p=${encodeURIComponent(path)}`),
  usage: () => requestClient.get('/storage/usage'),
  types: () => requestClient.get('/storage/types'),
  targets: () => requestClient.get('/storage/targets'),
  target: (id: number | string) => requestClient.get(`/storage/targets/${id}`),
  createTarget: (data: Record<string, any>) =>
    requestClient.post('/storage/targets', data),
  updateTarget: (id: number | string, data: Record<string, any>) =>
    requestClient.put(`/storage/targets/${id}`, data),
  deleteTarget: (id: number | string) =>
    requestClient.delete(`/storage/targets/${id}`),
  testTarget: (id: number | string, data?: Record<string, any>) =>
    requestClient.post(`/storage/targets/${id}/test`, data ?? {}),
  setDefaultTarget: (id: number | string) =>
    requestClient.post(`/storage/targets/${id}/default`),
  dedupStats: (id: number | string) =>
    requestClient.get(`/storage/targets/${id}/dedup-stats`),
  dedupGc: (id: number | string) =>
    requestClient.post(`/storage/targets/${id}/dedup-gc`, {}),
  dedupVerify: (id: number | string) =>
    requestClient.post(`/storage/targets/${id}/dedup-verify`, { deep: true }),
  dedupReplicate: (id: number | string, data: Record<string, any>) =>
    requestClient.post(`/storage/targets/${id}/dedup-replicate`, data),
  replicationConfig: () => requestClient.get('/storage/replication-config'),
  saveReplicationConfig: (data: Record<string, any>) =>
    requestClient.post('/storage/replication-config', data),

  // 池复制（两地三中心）
  poolChains: () => requestClient.get('/pool/chains'),
  poolChain: (id: number | string) => requestClient.get(`/pool/chains/${id}`),
  createPoolChain: (data: Record<string, any>) =>
    requestClient.post('/pool/chains', data),
  updatePoolChain: (id: number | string, data: Record<string, any>) =>
    requestClient.put(`/pool/chains/${id}`, data),
  deletePoolChain: (id: number | string) =>
    requestClient.delete(`/pool/chains/${id}`),
  runPoolChain: (id: number | string, data: Record<string, any>) =>
    requestClient.post(`/pool/chains/${id}/run`, data),
  importReplica: (data: Record<string, any>) =>
    requestClient.post('/pool/import', data),

  // 冷热分级生命周期
  lifecycle: () => requestClient.get('/lifecycle'),
  saveLifecycle: (data: Record<string, any>) =>
    requestClient.post('/lifecycle/config', data),
  runLifecycle: () => requestClient.post('/lifecycle/run', {}),

  // 只读诊断 / 带宽 / 去重测算
  hostTuning: () => requestClient.get('/host-tuning'),
  bwBroker: () => requestClient.get('/bw-broker'),
  chunkStoreStats: () => requestClient.get('/chunk-store/stats'),
  dedupEstimate: (data: Record<string, any>) =>
    requestClient.post('/dedup/estimate', data),
  tasks: (limit = 200) => requestClient.get(`/tasks?limit=${limit}`),
};

// ---------------------------------------------------------------------------
// 磁带库 / 介质
// ---------------------------------------------------------------------------
export const tapeApi = {
  devices: () =>
    requestClient.get('/tape/devices', { skipErrorMessage: true } as any),
  summary: () =>
    requestClient.get('/tape/summary', { skipErrorMessage: true } as any),
  library: (targetId: number | string) =>
    requestClient.get(`/tape/library/${targetId}`, {
      skipErrorMessage: true,
    } as any),
  changerAction: (
    targetId: number | string,
    data: { drive: number; op: string; slot: number },
  ) =>
    requestClient.post(`/tape/library/${targetId}/load`, data, {
      skipErrorMessage: true,
    } as any),
  media: () =>
    requestClient.get('/tape/media', { skipErrorMessage: true } as any),
  mediaAction: (id: number | string, data: Record<string, any>) =>
    requestClient.post(`/tape/media/${id}/action`, data, {
      skipErrorMessage: true,
    } as any),
  jobs: () => requestClient.get('/tape/jobs', { skipErrorMessage: true } as any),
  verify: (data: Record<string, any>) =>
    requestClient.post('/tape/verify', data, { skipErrorMessage: true } as any),
};

// ---------------------------------------------------------------------------
// 保护策略
// ---------------------------------------------------------------------------
export const policyApi = {
  list: () => requestClient.get('/policy'),
  get: (id: number | string) => requestClient.get(`/policy/${id}`),
  create: (data: Record<string, any>) => requestClient.post('/policy', data),
  update: (id: number | string, data: Record<string, any>) =>
    requestClient.put(`/policy/${id}`, data),
  remove: (id: number | string) => requestClient.delete(`/policy/${id}`),
  preview: (data: Record<string, any>) =>
    requestClient.post('/policy/preview', data),
  bind: (id: number | string, data: { task_ids: number[] }) =>
    requestClient.post(`/policy/${id}/bind`, data),
  unbind: (id: number | string, data: { task_ids: number[] }) =>
    requestClient.delete(`/policy/${id}/bind`, { data } as any),
  tasks: (limit = 1000) => requestClient.get(`/tasks?limit=${limit}`),
};

// ---------------------------------------------------------------------------
// 实时备份（PITR 时间轴）
// ---------------------------------------------------------------------------
export const rtApi = {
  status: () => requestClient.get('/rt/status'),
  health: () => requestClient.get('/rt/health'),
  tasks: () => requestClient.get('/rt/tasks'),
  window: (taskId: number | string) =>
    requestClient.get(`/rt/window?task_id=${taskId}`),
  timeline: (qs: string) => requestClient.get(`/rt/timeline?${qs}`),
  preview: (data: { target_ts: string; task_id: number | string }) =>
    requestClient.post('/rt/preview', data),
  recover: (data: Record<string, any>) =>
    requestClient.post('/rt/recover', data, { timeout: 0 } as any),
  updateConfig: (taskId: number | string, data: Record<string, any>) =>
    requestClient.put(`/rt/tasks/${taskId}/config`, data),
  trigger: (taskId: number | string) =>
    requestClient.post(`/rt/tasks/${taskId}/trigger`, { reason: 'manual' }),
  control: (action: 'reconcile' | 'start' | 'stop') =>
    requestClient.post('/rt/control', { action }),
  orphans: () => requestClient.get('/rt/orphans'),
  purgeOrphans: (data: Record<string, any>) =>
    requestClient.post('/rt/orphans/purge', data),
  deleteTask: (taskId: number | string, data?: Record<string, any>) =>
    requestClient.delete(`/tasks/${taskId}`, data ? ({ data } as any) : undefined),
  tasksForCreate: () => requestClient.get('/tasks'),
};

// ---------------------------------------------------------------------------
// CDC 行级变更（实时备份页下半部分）
// ---------------------------------------------------------------------------
export const cdcApi = {
  capabilities: () => requestClient.get('/cdc/capabilities'),
  streams: () => requestClient.get('/cdc/streams'),
  start: (id: number | string) =>
    requestClient.post(`/cdc/streams/${id}/start`, {}),
  stop: (id: number | string) =>
    requestClient.post(`/cdc/streams/${id}/stop`, {}),
  remove: (id: number | string) => requestClient.delete(`/cdc/streams/${id}`),
  events: (id: number | string, qs: string) =>
    requestClient.get(`/cdc/streams/${id}/events?${qs}`),
  replay: (id: number | string, data: Record<string, any>) =>
    requestClient.post(`/cdc/streams/${id}/replay`, data),
  create: (data: Record<string, any>) =>
    requestClient.post('/cdc/streams', data),
  probe: (data: Record<string, any>) => requestClient.post('/cdc/probe', data),
};

// ---------------------------------------------------------------------------
// Oracle 事务级精准还原
// ---------------------------------------------------------------------------
export const oracleTxnApi = {
  segments: (taskId: number | string) =>
    requestClient.get(`/oracle-txn/segments?task_id=${taskId}`),
  transactions: (taskId: number | string, seg: string) =>
    requestClient.get(
      `/oracle-txn/transactions?task_id=${taskId}&seg=${encodeURIComponent(seg)}`,
    ),
  transaction: (taskId: number | string, seg: string, xid: string) =>
    requestClient.get(
      `/oracle-txn/transaction?task_id=${taskId}&seg=${encodeURIComponent(seg)}&xid=${encodeURIComponent(xid)}`,
    ),
  rollback: (data: Record<string, any>) =>
    requestClient.post('/oracle-txn/rollback', data),
  verifyCode: () => requestClient.get('/verify-code'),
};

// ---------------------------------------------------------------------------
// 文件实时同步
// ---------------------------------------------------------------------------
export const fileSyncApi = {
  hosts: () => requestClient.get('/hosts'),
  list: () => requestClient.get('/file-sync'),
  create: (data: Record<string, any>) => requestClient.post('/file-sync', data),
  update: (id: number | string, data: Record<string, any>) =>
    requestClient.put(`/file-sync/${id}`, data),
  remove: (id: number | string) => requestClient.delete(`/file-sync/${id}`),
  run: (id: number | string) =>
    requestClient.post(`/file-sync/${id}/run`, {}, { timeout: 0 } as any),
  versions: (id: number | string) =>
    requestClient.get(`/file-sync/${id}/versions`),
  eventCapability: (id: number | string) =>
    requestClient.get(`/file-sync/${id}/event-capability`),
};

// ---------------------------------------------------------------------------
// Windows 终端防护
// ---------------------------------------------------------------------------
export const winProtectApi = {
  hosts: () => requestClient.get('/win-protect/hosts'),
  rules: () => requestClient.get('/win-protect/rules'),
  saveRule: (data: Record<string, any>) =>
    requestClient.post('/win-protect/rules', data),
  deleteRule: (id: number | string) =>
    requestClient.delete(`/win-protect/rules/${id}`),
  apply: (data: Record<string, any>) =>
    requestClient.post('/win-protect/apply', data),
  remove: (data: Record<string, any>) =>
    requestClient.post('/win-protect/remove', data),
  check: (data: Record<string, any>) =>
    requestClient.post('/win-protect/check', data),
};

// ---------------------------------------------------------------------------
// 卷级持续保护
// ---------------------------------------------------------------------------
export const volumeCdpApi = {
  list: () => requestClient.get('/volume-cdp'),
  hosts: () => requestClient.get('/hosts'),
  create: (data: Record<string, any>) => requestClient.post('/volume-cdp', data),
  preflight: (data: Record<string, any>) =>
    requestClient.post('/volume-cdp/preflight', data),
  detail: (id: number | string) => requestClient.get(`/volume-cdp/${id}`),
  start: (id: number | string) =>
    requestClient.post(`/volume-cdp/${id}/start`, {}),
  stop: (id: number | string) => requestClient.post(`/volume-cdp/${id}/stop`, {}),
  capture: (id: number | string) =>
    requestClient.post(`/volume-cdp/${id}/capture`, {}),
  log: (id: number | string) => requestClient.get(`/volume-cdp/${id}/log`),
  points: (id: number | string, limit = 200) =>
    requestClient.get(`/volume-cdp/${id}/points?limit=${limit}`),
  restore: (id: number | string, data: Record<string, any>) =>
    requestClient.post(`/volume-cdp/${id}/restore`, data, {
      timeout: 0,
    } as any),
  remove: (id: number | string) => requestClient.delete(`/volume-cdp/${id}`),
};

// ---------------------------------------------------------------------------
// 群晖 NAS 纳管
// ---------------------------------------------------------------------------
export const synologyApi = {
  devices: () => requestClient.get('/synology/devices'),
  createDevice: (data: Record<string, any>) =>
    requestClient.post('/synology/devices', data),
  updateDevice: (id: number | string, data: Record<string, any>) =>
    requestClient.put(`/synology/devices/${id}`, data),
  deleteDevice: (id: number | string, data?: Record<string, any>) =>
    requestClient.delete(`/synology/devices/${id}`, data ? ({ data } as any) : undefined),
  testSaved: (id: number | string) =>
    requestClient.post(`/synology/devices/${id}/test`, {}, {
      skipErrorMessage: true,
    } as any),
  testUnsaved: (data: Record<string, any>) =>
    requestClient.post('/synology/test', data, {
      skipErrorMessage: true,
    } as any),
  shares: (id: number | string) =>
    requestClient.get(`/synology/devices/${id}/shares`),
  assets: (id: number | string, data: Record<string, any>) =>
    requestClient.post(`/synology/devices/${id}/assets`, data, {
      timeout: 0,
    } as any),
  quickTask: (id: number | string, data: Record<string, any>) =>
    requestClient.post(`/synology/devices/${id}/quick-task`, data),
  tasks: () => requestClient.get('/synology/tasks'),
  scenarios: () => requestClient.get('/synology/scenarios'),
  verifyCode: () => requestClient.get('/verify-code'),
};

// ---------------------------------------------------------------------------
// 网络设备配置备份
// ---------------------------------------------------------------------------
export const netdevApi = {
  presets: () => requestClient.get('/netdev/presets'),
  devices: () => requestClient.get('/netdev/devices'),
  createDevice: (data: Record<string, any>) =>
    requestClient.post('/netdev/devices', data),
  updateDevice: (id: number | string, data: Record<string, any>) =>
    requestClient.put(`/netdev/devices/${id}`, data),
  deleteDevice: (id: number | string) =>
    requestClient.delete(`/netdev/devices/${id}`),
  testDevice: (id: number | string) =>
    requestClient.post(`/netdev/devices/${id}/test`, {}, {
      skipErrorMessage: true,
    } as any),
  batchTest: (deviceIds: number[]) =>
    requestClient.post(
      '/netdev/devices/batch-test',
      { device_ids: deviceIds },
      { timeout: 0 } as any,
    ),
  batchBackup: (deviceIds: number[]) =>
    requestClient.post(
      '/netdev/devices/batch-backup',
      { device_ids: deviceIds },
      { timeout: 0 } as any,
    ),
  testSsh: (data: Record<string, any>) =>
    requestClient.post('/netdev/test-ssh', data, {
      skipErrorMessage: true,
    } as any),
  testFtp: (data: Record<string, any>) =>
    requestClient.post('/netdev/test-ftp', data, {
      skipErrorMessage: true,
    } as any),
  tokens: () => requestClient.get('/netdev/tokens'),
  createToken: (data: Record<string, any>) =>
    requestClient.post('/netdev/tokens', data),
  updateToken: (id: number | string, data: Record<string, any>) =>
    requestClient.put(`/netdev/tokens/${id}`, data),
  deleteToken: (id: number | string) =>
    requestClient.delete(`/netdev/tokens/${id}`),
  scheduleConfig: () => requestClient.get('/netdev/schedule/config'),
  saveScheduleConfig: (data: Record<string, any>) =>
    requestClient.post('/netdev/schedule/config', data),
  triggerSchedule: () =>
    requestClient.post('/netdev/schedule/trigger', {}, { timeout: 0 } as any),
  importExcel: (formData: FormData) =>
    requestClient.post('/netdev/import', formData, { timeout: 0 } as any),
  backups: () => requestClient.get('/netdev/backups'),
  backup: (deviceId: number | string) =>
    requestClient.post(`/netdev/devices/${deviceId}/backup`, {}, {
      timeout: 0,
    } as any),
  content: (backupId: number | string) =>
    requestClient.get(`/netdev/backups/${backupId}/content`),
  deleteBackup: (backupId: number | string) =>
    requestClient.delete(`/netdev/backups/${backupId}`),
  diff: (backupId1: number | string, backupId2: number | string) =>
    requestClient.post('/netdev/backups/diff', {
      backup_id1: backupId1,
      backup_id2: backupId2,
    }),
};

// ---------------------------------------------------------------------------
// 共享：获取一次性高危操作验证码（synology 删除设备 / 实时删除任务 / 事务回滚）
// ---------------------------------------------------------------------------
export const verifyApi = {
  code: () => requestClient.get('/verify-code'),
};
