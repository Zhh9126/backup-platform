/**
 * AIDBM 灾备 / 迁移 / 监控域 API 封装（t11）。
 *
 * 端点与旧页面完全一致，仅做薄封装：
 * - 统一走 requestClient（baseURL=/api，同源 Cookie 会话，返回原始 body）
 * - 不改变后端返回形状；页面用 asList / asObject / isApiError 解析
 */
import { requestClient } from '#/api/request';

// ---------------------------------------------------------------------------
// 公共只读选项
// ---------------------------------------------------------------------------
export function getMeta() {
  return requestClient.get<any>('/meta');
}
export function listTasks() {
  return requestClient.get<any>('/tasks');
}
export function listHosts() {
  return requestClient.get<any>('/hosts');
}
export function listRecords(limit?: number) {
  return requestClient.get<any>('/records', {
    params: limit ? { limit } : undefined,
  });
}
export function getVerifyCode() {
  return requestClient.get<any>('/verify-code');
}

// ---------------------------------------------------------------------------
// 数据库迁移（/migration）—— 迁移全流程保护 + 一站式迁移计划
// ---------------------------------------------------------------------------
export function listMigrationPlans() {
  return requestClient.get<any>('/migration');
}
export function createMigrationPlan(body: Record<string, any>) {
  return requestClient.post<any>('/migration', body);
}
export function verifyMigrationPlan(id: number) {
  return requestClient.post<any>(`/migration/${id}/verify`, {});
}
export function listDbMigrations() {
  return requestClient.get<any>('/db-migrate');
}
export function getDbMigration(id: number) {
  return requestClient.get<any>(`/db-migrate/${id}`);
}
export function createDbMigration(body: Record<string, any>) {
  return requestClient.post<any>('/db-migrate', body);
}
export function rerunDbMigration(id: number) {
  return requestClient.post<any>(`/db-migrate/${id}/run`, {});
}
export function deleteDbMigration(id: number) {
  return requestClient.delete<any>(`/db-migrate/${id}`);
}

// ---------------------------------------------------------------------------
// 文件迁移（/file-migrate）
// ---------------------------------------------------------------------------
export function listFmHosts() {
  return requestClient.get<any>('/file-migrate/hosts');
}
export function listFmJobs() {
  return requestClient.get<any>('/file-migrate/jobs');
}
export function createFmJob(body: Record<string, any>) {
  return requestClient.post<any>('/file-migrate/jobs', body);
}
export function updateFmJob(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/file-migrate/jobs/${id}`, body);
}
export function deleteFmJob(id: number) {
  return requestClient.delete<any>(`/file-migrate/jobs/${id}`);
}
export function runFmJob(id: number) {
  return requestClient.post<any>(`/file-migrate/jobs/${id}/run`);
}
export function listFmRecords(jobId?: number) {
  return requestClient.get<any>('/file-migrate/records', {
    params: jobId ? { job_id: jobId } : undefined,
  });
}

// ---------------------------------------------------------------------------
// 数据同步（/sync → /api/sync-tasks/*）
// ---------------------------------------------------------------------------
export function listSyncTasks() {
  return requestClient.get<any>('/sync-tasks');
}
export function getSyncTask(id: number) {
  return requestClient.get<any>(`/sync-tasks/${id}`);
}
export function createSyncTask(body: Record<string, any>) {
  return requestClient.post<any>('/sync-tasks', body);
}
export function updateSyncTask(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/sync-tasks/${id}`, body);
}
export function deleteSyncTask(id: number) {
  return requestClient.delete<any>(`/sync-tasks/${id}`);
}
export function runSyncTask(id: number) {
  return requestClient.post<any>(`/sync-tasks/${id}/run`, {});
}
export function stopSyncTask(id: number) {
  return requestClient.post<any>(`/sync-tasks/${id}/stop`, {});
}
export function precheckSyncTask(id: number) {
  return requestClient.post<any>(`/sync-tasks/${id}/precheck`, {});
}
export function validateSyncTask(id: number) {
  return requestClient.post<any>(`/sync-tasks/${id}/validate`, {});
}
export function verifySyncTask(id: number) {
  return requestClient.post<any>(`/sync-tasks/${id}/verify`, {});
}
export function testSyncConn(id: number, side: 'source' | 'target') {
  return requestClient.post<any>(`/sync-tasks/${id}/test/${side}`, {});
}
export function loadSyncColumns(id: number, table: string) {
  return requestClient.get<any>(`/sync-tasks/${id}/columns`, {
    params: { table },
  });
}
export function getSyncTaskRecords(id: number, limit = 50) {
  return requestClient.get<any>(`/sync-tasks/${id}/records`, {
    params: { limit },
  });
}
export function getSyncFlinkConfig(id: number) {
  return requestClient.get<any>(`/sync-tasks/${id}/flink-config`);
}

// ---------------------------------------------------------------------------
// 克隆服务（/clone）+ VDB 列表/快照（/api/vdb/*）
// ---------------------------------------------------------------------------
export function getCloneCapabilities() {
  return requestClient.get<any>('/clone/capabilities');
}
export function listClones() {
  return requestClient.get<any>('/clone');
}
export function getClone(id: number) {
  return requestClient.get<any>(`/clone/${id}`);
}
export function createClone(body: Record<string, any>) {
  return requestClient.post<any>('/clone', body);
}
export function preflightClone(body: Record<string, any>) {
  return requestClient.post<any>('/clone/preflight', body);
}
export function getCloneLog(id: number) {
  return requestClient.get<any>(`/clone/${id}/log`);
}
export function getCloneDiagnose(id: number) {
  return requestClient.get<any>(`/clone/${id}/diagnose`);
}
export function retryClone(id: number) {
  return requestClient.post<any>(`/clone/${id}/approve`, {});
}
export function verifyClone(id: number) {
  return requestClient.post<any>(`/clone/${id}/verify`, {});
}
export function measureClone(id: number) {
  return requestClient.post<any>(`/clone/${id}/measure`, {});
}
export function takeoverCheckClone(id: number) {
  return requestClient.post<any>(`/clone/${id}/takeover-check`, {});
}
export function destroyClone(id: number) {
  return requestClient.post<any>(`/clone/${id}/destroy`, {});
}
export function restoreCloneToHost(id: number, body: Record<string, any>) {
  return requestClient.post<any>(`/clone/${id}/restore-to-host`, body);
}
export function listCloneSnapshots(id: number) {
  return requestClient.get<any>(`/clone/${id}/snapshots`);
}
export function createCloneSnapshot(id: number, body: Record<string, any>) {
  return requestClient.post<any>(`/clone/${id}/snapshots`, body);
}
export function purgeCloneSnapshots(id: number) {
  return requestClient.post<any>(`/clone/${id}/snapshots/purge`, {});
}
export function rollbackCloneSnapshot(
  cloneId: number,
  snapId: number,
  body: Record<string, any> = {},
) {
  return requestClient.post<any>(
    `/clone/${cloneId}/snapshots/${snapId}/rollback`,
    body,
  );
}
export function recloneCloneSnapshot(cloneId: number, snapId: number) {
  return requestClient.post<any>(
    `/clone/${cloneId}/snapshots/${snapId}/reclone`,
    {},
  );
}
export function deleteCloneSnapshot(cloneId: number, snapId: number) {
  return requestClient.delete<any>(`/clone/${cloneId}/snapshots/${snapId}`);
}
export function listVdbs() {
  return requestClient.get<any>('/vdb');
}
export function deleteVdb(id: number) {
  return requestClient.delete<any>(`/vdb/${id}`);
}
export function listVdbSnapshots(id: number) {
  return requestClient.get<any>(`/vdb/${id}/snapshots`);
}
export function createVdbSnapshot(id: number, body: Record<string, any>) {
  return requestClient.post<any>(`/vdb/${id}/snapshots`, body);
}
export function rollbackVdbSnapshot(
  vdbId: number,
  snapId: number,
  body: Record<string, any> = {},
) {
  return requestClient.post<any>(
    `/vdb/${vdbId}/snapshots/${snapId}/rollback`,
    body,
  );
}
export function purgeVdbSnapshot(vdbId: number, snapId: number) {
  return requestClient.post<any>(
    `/vdb/${vdbId}/snapshots/${snapId}/purge`,
    {},
  );
}

// ---------------------------------------------------------------------------
// 容灾总览（/dr）
// ---------------------------------------------------------------------------
export function getDrOverview(light = false) {
  return requestClient.get<any>('/dr/overview', {
    params: light ? { light: 1 } : undefined,
  });
}
export function getDrCompliance(days = 30) {
  return requestClient.get<any>('/dr/compliance', { params: { days } });
}
export function getDrTimeline(params: { days?: number; kinds?: string }) {
  return requestClient.get<any>('/dr/timeline', { params });
}

// ---------------------------------------------------------------------------
// 容灾链路 + 切换（/dr-link、/dr-switch、/dr-link 内切换向导）
// ---------------------------------------------------------------------------
export function listDisasterLinks() {
  return requestClient.get<any>('/disaster-links');
}
export function getDisasterLink(id: number) {
  return requestClient.get<any>(`/disaster-links/${id}`);
}
export function createDisasterLink(body: Record<string, any>) {
  return requestClient.post<any>('/disaster-links', body);
}
export function updateDisasterLink(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/disaster-links/${id}`, body);
}
export function deleteDisasterLink(id: number) {
  return requestClient.delete<any>(`/disaster-links/${id}`);
}
export function listLinkSources() {
  return requestClient.get<any>('/disaster-links/sources');
}
/** 降级聚合用：旧同步任务/实时任务入口（/api/disaster-links/sources 不可用时）。 */
export function listLegacySyncTasks() {
  return requestClient.get<any>('/sync/tasks');
}
export function listRtTasks() {
  return requestClient.get<any>('/rt/tasks');
}
export function getLinkMonitorStates() {
  return requestClient.get<any>('/disaster-links/auto-monitor');
}
export function getFailoverConfig(id: number) {
  return requestClient.get<any>(`/disaster-links/${id}/failover-config`);
}
export function saveFailoverConfig(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/disaster-links/${id}/failover-config`, body);
}
export function getAutoPolicy(id: number) {
  return requestClient.get<any>(`/disaster-links/${id}/auto-policy`);
}
export function saveAutoPolicy(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/disaster-links/${id}/auto-policy`, body);
}
export function getLinkHealth(id: number) {
  return requestClient.get<any>(`/disaster-links/${id}/health`);
}
export function linkFailover(id: number, body: Record<string, any>) {
  return requestClient.post<any>(`/disaster-links/${id}/failover`, body);
}
export function linkFailback(id: number) {
  return requestClient.post<any>(`/disaster-links/${id}/failback`, {});
}
export function selectLinkRoute(id: number) {
  return requestClient.post<any>(`/disaster-links/${id}/select-route`, {});
}
export function fillLinkGap(id: number) {
  return requestClient.post<any>(`/disaster-links/${id}/fill-gap`, {});
}
export function checkLinkConsistency(id: number) {
  return requestClient.post<any>(
    `/disaster-links/${id}/check-consistency`,
    {},
  );
}
export function listLinkCandidates(id: number) {
  return requestClient.get<any>(`/dr/links/${id}/candidates`);
}
export function createLinkCandidate(id: number, body: Record<string, any>) {
  return requestClient.post<any>(`/dr/links/${id}/candidates`, body);
}
export function deleteLinkCandidate(cid: number) {
  return requestClient.delete<any>(`/dr/candidates/${cid}`);
}
export function probeLinkCandidate(cid: number) {
  return requestClient.post<any>(`/dr/candidates/${cid}/probe`, {
    check_replica: true,
  });
}
export function getLinkTargets(id: number) {
  return requestClient.get<any>(`/dr/links/${id}/targets`);
}
export function saveLinkTargets(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/dr/links/${id}/targets`, body);
}
export function listDrSites() {
  return requestClient.get<any>('/dr/sites');
}
export function createDrSite(body: Record<string, any>) {
  return requestClient.post<any>('/dr/sites', body);
}
export function listDrDnsRecords() {
  return requestClient.get<any>('/dr-dns/records');
}
export function saveDrDnsRecord(body: { domain: string; ip: string }) {
  return requestClient.post<any>('/dr-dns/records', body);
}
export function deleteDrDnsRecord(domain: string) {
  return requestClient.delete<any>(
    `/dr-dns/records/${encodeURIComponent(domain)}`,
  );
}

// ---- 切换（/dr-switch） ----
export function listDrSwitchLinks() {
  return requestClient.get<any>('/dr/links');
}
export function getSwitchContext(linkId: number) {
  return requestClient.get<any>(`/dr/switch-context/${linkId}`);
}
export function precheckSwitch(linkId: number, body: Record<string, any>) {
  return requestClient.post<any>(
    `/disaster-links/${linkId}/switch/precheck`,
    body,
  );
}
export function executeSwitch(linkId: number, body: Record<string, any>) {
  return requestClient.post<any>(`/disaster-links/${linkId}/switch`, body);
}
export function getSwitchRun(runId: number) {
  return requestClient.get<any>(`/dr/switch-runs/${runId}`);
}
export function cancelSwitchRun(runId: number) {
  return requestClient.post<any>(`/dr/switch-runs/${runId}/cancel`, {});
}
export function getSwitchStats(days: number) {
  return requestClient.get<any>('/dr/switch-runs/stats', { params: { days } });
}
export function listSwitchRuns(limit = 30) {
  return requestClient.get<any>('/dr/switch-runs', { params: { limit } });
}
export function getSwitchCompensation(runId: number) {
  return requestClient.get<any>(`/dr/switch-runs/${runId}/compensation`);
}
export function createCompensationRunbook(runId: number) {
  return requestClient.post<any>(
    `/dr/switch-runs/${runId}/compensation/runbook`,
    {},
  );
}
export function switchRunsExportUrl(format: 'csv' | 'xlsx', days = 30) {
  return `/api/dr/switch-runs/export?format=${format}&days=${days}`;
}

// ---------------------------------------------------------------------------
// 容灾巡检（/dr-inspection）
// ---------------------------------------------------------------------------
export function getDrInspectionConfig() {
  return requestClient.get<any>('/dr-inspections/config');
}
export function saveDrInspectionConfig(body: {
  cron: string;
  enabled: boolean;
}) {
  return requestClient.post<any>('/dr-inspections/config', body);
}
export function runDrInspection() {
  return requestClient.post<any>('/dr-inspections/run', {});
}
export function listDrInspections(limit = 100) {
  return requestClient.get<any>('/dr-inspections', { params: { limit } });
}
export function getDrInspection(id: number) {
  return requestClient.get<any>(`/dr-inspections/${id}`);
}
export function deleteDrInspection(id: number) {
  return requestClient.delete<any>(`/dr-inspections/${id}`);
}
export function drInspectionExportUrl(
  id: number,
  format: 'csv' | 'xlsx' = 'csv',
) {
  return `/api/dr-inspections/${id}/export?format=${format}`;
}

// ---------------------------------------------------------------------------
// 切换演练（/drills）
// ---------------------------------------------------------------------------
export function listDrills() {
  return requestClient.get<any>('/drills');
}
export function createDrill(body: Record<string, any>) {
  return requestClient.post<any>('/drills', body);
}
export function getDrill(id: number) {
  return requestClient.get<any>(`/drills/${id}`);
}
export function runDrill(id: number) {
  return requestClient.post<any>(`/drills/${id}/run`);
}
export function deleteDrill(id: number) {
  return requestClient.delete<any>(`/drills/${id}`);
}
export function getDrillTrend(params: { days?: number; task_id?: number }) {
  return requestClient.get<any>('/drills/trend', { params });
}
export function getDrillBaseline(taskId: number) {
  return requestClient.get<any>('/drills/baseline', {
    params: { task_id: taskId },
  });
}
export function getDrillSchedule() {
  return requestClient.get<any>('/drills/schedule');
}
export function saveDrillSchedule(body: Record<string, any>) {
  return requestClient.post<any>('/drills/schedule', body);
}
export function runDrillSchedule() {
  return requestClient.post<any>('/drills/schedule/run', {});
}
export function getSandboxCapability() {
  return requestClient.get<any>('/sandbox/capability');
}

// ---------------------------------------------------------------------------
// 恢复剧本（/runbook）
// ---------------------------------------------------------------------------
export function listRunbooks() {
  return requestClient.get<any>('/runbooks');
}
export function createRunbook(body: Record<string, any>) {
  return requestClient.post<any>('/runbooks', body);
}
export function updateRunbook(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/runbooks/${id}`, body);
}
export function deleteRunbook(id: number) {
  return requestClient.delete<any>(`/runbooks/${id}`);
}
export function runRunbook(id: number) {
  return requestClient.post<any>(`/runbooks/${id}/run`, {});
}
export function listRunbookRuns(limit = 100) {
  return requestClient.get<any>('/runbook-runs', { params: { limit } });
}
export function getRunbookRun(id: number) {
  return requestClient.get<any>(`/runbook-runs/${id}`);
}
export function approveRunbookRun(id: number, seq: number) {
  return requestClient.post<any>(`/runbook-runs/${id}/approve`, { seq });
}
export function stopRunbookRun(id: number) {
  return requestClient.post<any>(`/runbook-runs/${id}/stop`, {});
}

// ---------------------------------------------------------------------------
// 报表中心（/reports）与任务巡检（/inspection）、任务监控（/monitor）
// ---------------------------------------------------------------------------
export function getReportSummary(days: number) {
  return requestClient.get<any>('/report-center/summary', {
    params: { days },
  });
}
export function reportExportUrl(
  format: 'csv' | 'xlsx' | 'docx' | 'pdf',
  days: number,
) {
  return `/api/report-center/export?fmt=${format}&days=${days}`;
}
export function listInspectionRecords() {
  return requestClient.get<any>('/inspection/records');
}
export function runInspection() {
  return requestClient.post<any>('/inspection/run', {
    triggered_by: 'manual',
  });
}
export function getInspectionSchedule() {
  return requestClient.get<any>('/inspection/schedule');
}
export function saveInspectionSchedule(body: {
  cron: string;
  enabled: boolean;
}) {
  return requestClient.post<any>('/inspection/schedule', body);
}
export function inspectionExportUrl(
  format: 'csv' | 'docx' | 'pdf' | 'xlsx',
) {
  return `/api/inspection/records/export?format=${format}`;
}
export function getJobMonitorSummary(limit?: number) {
  return requestClient.get<any>('/job-monitor/summary', {
    params: limit ? { limit } : undefined,
  });
}
export function runTaskNow(taskId: number) {
  return requestClient.post<any>(`/tasks/${taskId}/run`, {});
}

// ---------------------------------------------------------------------------
// 异地容灾拉取（/dr-link 第二 Tab，/api/remote-pull/*）
// ---------------------------------------------------------------------------
export function listRemotePullSources() {
  return requestClient.get<any>('/remote-pull/sources');
}
export function createRemotePullSource(body: Record<string, any>) {
  return requestClient.post<any>('/remote-pull/sources', body);
}
export function updateRemotePullSource(id: number, body: Record<string, any>) {
  return requestClient.put<any>(`/remote-pull/sources/${id}`, body);
}
export function deleteRemotePullSource(id: number) {
  return requestClient.delete<any>(`/remote-pull/sources/${id}`);
}
export function testRemotePullSource(id: number) {
  return requestClient.post<any>(`/remote-pull/sources/${id}/test`, {});
}
export function testRemotePullUnsaved(body: Record<string, any>) {
  return requestClient.post<any>('/remote-pull/test', body);
}
export function previewRemotePullSource(id: number, limit = 50) {
  return requestClient.get<any>(`/remote-pull/sources/${id}/preview`, {
    params: { limit },
  });
}
export function pullRemotePullSource(id: number, limit = 50) {
  return requestClient.post<any>(`/remote-pull/sources/${id}/pull`, { limit });
}
export function pushRemotePullRecord(id: number, recordId: number) {
  return requestClient.post<any>(
    `/remote-pull/sources/${id}/push/${recordId}`,
    {},
  );
}
export function listRemotePullLogs(limit = 200) {
  return requestClient.get<any>('/remote-pull/logs', { params: { limit } });
}
export function getRemotePullScenarios() {
  return requestClient.get<any>('/remote-pull/scenarios');
}
