/**
 * 备份域 API 封装（t8）。
 *
 * 只调用既有后端端点；请求层 baseURL=/api，响应为原始 body。
 * 形如 `/api/v1/object-storage/...`、`/api/os-backup/...` 的 v1 段保持旧前端原路径。
 */
import { requestClient } from '#/api/request';

export type AnyRow = Record<string, any>;

/** 关闭请求层自动 toast（由调用方统一提示，避免重复）。 */
const silent = { skipErrorMessage: true } as any;

export interface TaskQuery {
  db_type?: string;
  db_type_exclude?: string;
  limit?: number;
  tag?: string;
  [key: string]: any;
}

export const backupApi = {
  meta: () => requestClient.get<AnyRow>('/meta'),
  dashboard: (fresh = false) =>
    requestClient.get<AnyRow>(fresh ? '/dashboard?fresh=1' : '/dashboard'),
  storageSafety: () =>
    requestClient.get<AnyRow>('/system/storage-safety', silent),
  verifyCode: () => requestClient.get<AnyRow>('/verify-code'),
  agents: () => requestClient.get<any[]>('/agents'),
  agentsV1: () => requestClient.get<any[]>('/v1/agents', silent),
  hosts: () => requestClient.get<any[]>('/hosts'),
  host: (id: number | string) => requestClient.get<AnyRow>(`/hosts/${id}`),
  createHost: (body: AnyRow) => requestClient.post<AnyRow>('/hosts', body),
  updateHost: (id: number | string, body: AnyRow) =>
    requestClient.put<AnyRow>(`/hosts/${id}`, body),
  deleteHost: (id: number | string, code?: string) =>
    requestClient.delete<AnyRow>(`/hosts/${id}`, {
      ...silent,
      data: code ? { verify_code: code } : undefined,
    }),
  testHost: (id: number | string) =>
    requestClient.post<AnyRow>(`/hosts/${id}/test`, {}),
  protectHost: (id: number | string) =>
    requestClient.post<AnyRow>(`/hosts/${id}/protect`, {}),
  listShares: (id: number | string) =>
    requestClient.post<AnyRow>(`/hosts/${id}/list-shares`, {}),
  storageTargets: () => requestClient.get<AnyRow>('/storage/targets', silent),
};

export const tasksApi = {
  list: (params?: TaskQuery) =>
    requestClient.get<any[]>('/tasks', { params }),
  get: (id: number | string) => requestClient.get<AnyRow>(`/tasks/${id}`),
  create: (body: AnyRow) => requestClient.post<AnyRow>('/tasks', body),
  update: (id: number | string, body: AnyRow) =>
    requestClient.put<AnyRow>(`/tasks/${id}`, body),
  remove: (id: number | string, code?: string, opts?: { silent?: boolean }) =>
    requestClient.delete<AnyRow>(`/tasks/${id}`, {
      ...(opts?.silent ? silent : {}),
      data: code ? { verify_code: code } : undefined,
    }),
  run: (id: number | string, body?: AnyRow) =>
    requestClient.post<AnyRow>(`/tasks/${id}/run`, body ?? { async: true }),
  retry: (id: number | string) =>
    requestClient.post<AnyRow>(`/tasks/${id}/retry`, {}),
  stop: (id: number | string) =>
    requestClient.post<AnyRow>(`/tasks/${id}/stop`, {}),
  clone: (id: number | string) =>
    requestClient.post<AnyRow>(`/tasks/${id}/clone`, {}),
  liveLog: (id: number | string, opts?: { silent?: boolean }) =>
    requestClient.get<AnyRow>(
      `/tasks/${id}/live-log`,
      opts?.silent ? silent : undefined,
    ),
  precheck: (id: number | string) =>
    requestClient.post<AnyRow>(`/tasks/${id}/precheck`, undefined, {
      timeout: 90_000,
    }),
  quickBackup: (taskIds?: Array<number | string>) =>
    requestClient.post<AnyRow>(
      '/tasks/quick-backup',
      taskIds && taskIds.length > 0 ? { task_ids: taskIds } : {},
    ),
  testConnection: (body: AnyRow) =>
    requestClient.post<AnyRow>('/tasks/test-connection', body),
  listDatabases: (body: AnyRow) =>
    requestClient.post<AnyRow>('/tasks/list-databases', body),
  listTables: (body: AnyRow) =>
    requestClient.post<AnyRow>('/tasks/list-tables', body),
  jdbcTest: (body: AnyRow) =>
    requestClient.post<AnyRow>('/jdbc/test-connection', body),
  customScriptTemplate: (dbType: string, scope: string) =>
    requestClient.get<AnyRow>('/custom-script/template', {
      params: { db_type: dbType, scope },
    }),
  importTasks: (file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    return requestClient.post<AnyRow>('/tasks/import', fd);
  },
  templateUrl: (type: 'db' | 'file') => `/api/tasks/template?type=${type}`,
};

export const cleanupApi = {
  get: () => requestClient.get<AnyRow>('/backup-cleanup'),
  preview: (body: AnyRow) =>
    requestClient.post<AnyRow>('/backup-cleanup/preview', body),
  run: (body: AnyRow) =>
    requestClient.post<AnyRow>('/backup-cleanup/run', body, silent),
  saveConfig: (body: AnyRow) =>
    requestClient.post<AnyRow>('/backup-cleanup/config', body),
  retentionAudit: () =>
    requestClient.get<AnyRow>('/backup-cleanup/retention-audit'),
  retentionApply: (body: AnyRow) =>
    requestClient.post<AnyRow>('/backup-cleanup/retention-apply', body),
};

export const dbAdaptersApi = {
  list: () => requestClient.get<AnyRow>('/db-adapters'),
  create: (body: AnyRow) => requestClient.post<AnyRow>('/db-adapters', body),
  update: (id: number | string, body: AnyRow) =>
    requestClient.put<AnyRow>(`/db-adapters/${id}`, body),
  toggle: (id: number | string, enabled: boolean) =>
    requestClient.post<AnyRow>(`/db-adapters/${id}/toggle`, { enabled }),
  remove: (id: number | string) =>
    requestClient.delete<AnyRow>(`/db-adapters/${id}`),
  test: (id: number | string, hostId: number | null) =>
    requestClient.post<AnyRow>(`/db-adapters/${id}/test`, { host_id: hostId }),
  templates: () => requestClient.get<AnyRow>('/db-adapters/templates'),
  importTemplates: (keys: string[]) =>
    requestClient.post<AnyRow>('/db-adapters/import', { keys }),
  preview: (body: AnyRow) =>
    requestClient.post<AnyRow>('/db-adapters/preview', body),
};

export const osApi = {
  records: () => requestClient.get<AnyRow>('/os-backup/records'),
  backup: (body: AnyRow) =>
    requestClient.post<AnyRow>('/os-backup/backup', body),
  detect: (body: AnyRow) =>
    requestClient.post<AnyRow>('/os-backup/detect', body),
  supportMatrix: () => requestClient.get<AnyRow>('/os-backup/support-matrix'),
  restore: (body: AnyRow) =>
    requestClient.post<AnyRow>('/os-backup/restore', body),
  restorePlan: (archivePath: string) =>
    requestClient.get<AnyRow>('/os-backup/restore-plan', {
      params: { archive_path: archivePath },
    }),
  recordLog: (id: number | string) =>
    requestClient.get<AnyRow>(`/os-backup/records/${id}/log`),
  deleteRecord: (
    id: number | string,
    opts?: { purge?: boolean; force?: boolean },
  ) =>
    requestClient.delete<AnyRow>(`/os-backup/records/${id}`, {
      params: {
        ...(opts?.purge ? { purge: 1 } : {}),
        ...(opts?.force ? { force: 1 } : {}),
      },
    }),
  blockJobs: (scope = 'os', limit = 30) =>
    requestClient.get<AnyRow>('/block/jobs', { params: { scope, limit } }),
  blockLog: (id: number | string) =>
    requestClient.get<AnyRow>(`/block/jobs/${id}/log`),
  deleteBlockJob: (id: number | string, force?: boolean) =>
    requestClient.delete<AnyRow>(`/block/jobs/${id}`, {
      params: force ? { force: 1 } : undefined,
    }),
  blockRestore: (jobId: number | string, targetRoot: string) =>
    requestClient.post<AnyRow>('/block/restore', {
      job_id: jobId,
      target_root: targetRoot,
    }),
};

export const vmApi = {
  providers: () => requestClient.get<any[]>('/vm/providers'),
  capabilities: () => requestClient.get<AnyRow>('/vm/capabilities'),
  hypervisors: () => requestClient.get<any[]>('/vm/hypervisors'),
  createHypervisor: (body: AnyRow) =>
    requestClient.post<AnyRow>('/vm/hypervisors', body),
  updateHypervisor: (id: number | string, body: AnyRow) =>
    requestClient.put<AnyRow>(`/vm/hypervisors/${id}`, body),
  deleteHypervisor: (id: number | string) =>
    requestClient.delete<AnyRow>(`/vm/hypervisors/${id}`),
  testHypervisor: (body: AnyRow) =>
    requestClient.post<AnyRow>('/vm/hypervisors/test', body),
  hypervisorVms: (id: number | string) =>
    requestClient.get<any[]>(`/vm/hypervisors/${id}/vms`),
  protect: (body: AnyRow) => requestClient.post<AnyRow>('/vm/protect', body),
  protectedVms: () => requestClient.get<any[]>('/vm/protected'),
  backupVm: (id: number | string, backupType: 'full' | 'incremental') =>
    requestClient.post<AnyRow>(`/vm/protected/${id}/backup`, {
      backup_type: backupType,
    }),
  unprotectVm: (id: number | string) =>
    requestClient.delete<AnyRow>(`/vm/protected/${id}`),
  jobs: () => requestClient.get<any[]>('/vm/jobs'),
  destroyJob: (id: number | string) =>
    requestClient.post<AnyRow>(`/vm/jobs/${id}/destroy`, {}),
  reapJobs: () => requestClient.post<AnyRow>('/vm/jobs/reap', {}),
};

export const testRecordsApi = {
  list: (params: AnyRow) =>
    requestClient.get<AnyRow>('/test-records', { params }),
  detail: (id: number | string) =>
    requestClient.get<AnyRow>(`/test-records/${id}`),
  evidence: (id: number | string, index: number | string) =>
    requestClient.get<AnyRow>(`/test-records/${id}/evidence/${index}`),
};

export const containerApi = {
  manifest: (recordId: number | string) =>
    requestClient.get<AnyRow>(`/container/records/${recordId}/manifest`),
};

export const aiApi = {
  plans: () => requestClient.get<AnyRow>('/ai-plans'),
  plan: (id: number | string) =>
    requestClient.get<AnyRow>(`/ai-plans/${id}`),
  create: (body: AnyRow) => requestClient.post<AnyRow>('/ai-plans', body),
  update: (id: number | string, body: AnyRow) =>
    requestClient.put<AnyRow>(`/ai-plans/${id}`, body),
  remove: (id: number | string) =>
    requestClient.delete<AnyRow>(`/ai-plans/${id}`),
  run: (id: number | string) =>
    requestClient.post<AnyRow>(`/ai-plans/${id}/run`, {}),
};

export const ragApi = {
  kbs: () => requestClient.get<AnyRow>('/rag-kb'),
  kb: (id: number | string) => requestClient.get<AnyRow>(`/rag-kb/${id}`),
  engines: () => requestClient.get<AnyRow>('/rag-kb/engines'),
  create: (body: AnyRow) => requestClient.post<AnyRow>('/rag-kb', body),
  update: (id: number | string, body: AnyRow) =>
    requestClient.put<AnyRow>(`/rag-kb/${id}`, body),
  remove: (id: number | string) =>
    requestClient.delete<AnyRow>(`/rag-kb/${id}`),
  probe: (id: number | string) =>
    requestClient.post<AnyRow>(`/rag-kb/${id}/probe`, {}),
  targetProbe: (id: number | string) =>
    requestClient.post<AnyRow>(`/rag-kb/${id}/target-probe`, {}),
  baseline: (id: number | string) =>
    requestClient.post<AnyRow>(`/rag-kb/${id}/baseline`, {}),
  precheck: (id: number | string) =>
    requestClient.post<AnyRow>(`/rag-kb/${id}/precheck`, {}, silent),
  verify: (id: number | string) =>
    requestClient.post<AnyRow>(`/rag-kb/${id}/verify`, {}),
};

export const objectStorageApi = {
  providers: () => requestClient.get<AnyRow>('/v1/object-storage/providers'),
  testConnection: (body: AnyRow) =>
    requestClient.post<AnyRow>('/v1/object-storage/test-connection', body),
  buckets: (body: AnyRow) =>
    requestClient.post<AnyRow>('/v1/object-storage/buckets', body),
  preview: (body: AnyRow) =>
    requestClient.post<AnyRow>('/v1/object-storage/preview', body),
  resumeStatus: (taskId: number | string) =>
    requestClient.get<AnyRow>(
      `/v1/object-storage/tasks/${taskId}/resume-status`,
    ),
  clearResume: (taskId: number | string) =>
    requestClient.delete<AnyRow>(
      `/v1/object-storage/tasks/${taskId}/resume`,
    ),
  objects: (recordId: number | string, page: number, size = 50) =>
    requestClient.get<AnyRow>(
      `/v1/object-storage/records/${recordId}/objects`,
      { params: { page, size } },
    ),
  restore: (body: AnyRow) =>
    requestClient.post<AnyRow>('/v1/object-storage/restores', body),
};

export const recordsApi = {
  list: (params: AnyRow) =>
    requestClient.get<AnyRow>('/records', { params }),
};

export const screenApi = {
  dashboardFresh: () => requestClient.get<AnyRow>('/dashboard?fresh=1', silent),
  board: () => requestClient.get<AnyRow>('/screen/board', silent),
  drOverviewLight: () => requestClient.get<AnyRow>('/dr/overview?light=1', silent),
};
