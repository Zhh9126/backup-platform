/**
 * AIDBM 运维 / 系统管理域（ops）API 封装。
 *
 * 全部调用现有后端 `/api/...` 端点（requestClient baseURL=/api），
 * 不新增/不改后端；响应保持原始 body，由页面用 #/utils/aidbm 解析。
 */
import { requestClient } from '#/api/request';

// ---------------------------------------------------------------------------
// 通用 / meta
// ---------------------------------------------------------------------------
export function getMeta(): Promise<any> {
  return requestClient.get('/meta');
}

/** 高危操作验证码（verifyGate 失败重试时使用）。 */
export function getVerifyCode(): Promise<any> {
  return requestClient.get('/verify-code');
}

// ---------------------------------------------------------------------------
// 智能助手 /agent
// ---------------------------------------------------------------------------
export function getAgentSessions(): Promise<any> {
  return requestClient.get('/agent/sessions');
}
export function createAgentSession(title = '新对话'): Promise<any> {
  return requestClient.post('/agent/sessions', { title });
}
export function deleteAgentSession(id: string): Promise<any> {
  return requestClient.delete(`/agent/sessions/${encodeURIComponent(id)}`);
}
export function getAgentMessages(id: string): Promise<any> {
  return requestClient.get(`/agent/sessions/${encodeURIComponent(id)}/messages`);
}
export function sendAgentChat(payload: {
  message: string;
  session_id: string;
}): Promise<any> {
  return requestClient.post('/agent/chat', payload);
}
export function confirmAgent(payload: {
  approved: boolean;
  session_id: string;
  tool_call_id: string;
}): Promise<any> {
  return requestClient.post('/agent/confirm', payload);
}
export function autonomousDiagnose(payload: {
  domains: string[];
  use_llm: boolean;
}): Promise<any> {
  return requestClient.post('/agent/autonomous/diagnose', payload);
}
export function autonomousExecute(payload: {
  approved: boolean;
  dry_run: boolean;
  finding_ids: string[];
  run_id: any;
  verify_code?: string;
}): Promise<any> {
  return requestClient.post('/agent/autonomous/execute', payload);
}
export function autonomousVerify(runId: any): Promise<any> {
  return requestClient.post('/agent/autonomous/verify', { run_id: runId });
}

// ---------------------------------------------------------------------------
// 运营分析 /operations
// ---------------------------------------------------------------------------
export function getOverrunStats(): Promise<any> {
  return requestClient.get('/records/overrun-stats');
}
export function getQualityThresholds(): Promise<any> {
  return requestClient.get('/settings/backup-quality-thresholds');
}
export function saveQualityThresholds(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/settings/backup-quality-thresholds', payload);
}

// ---------------------------------------------------------------------------
// 智能告警 /alert（+ 设置页 AI 配置）
// ---------------------------------------------------------------------------
export function getAlertStats(days = 30): Promise<any> {
  return requestClient.get('/alerts/stats', { params: { days } });
}
export function getAlertPredictions(params?: {
  limit?: number;
  metric?: string;
}): Promise<any> {
  return requestClient.get('/alerts/predictions', { params: params ?? {} });
}
export function runAlertAnalysis(): Promise<any> {
  return requestClient.post('/alerts/run', {});
}
export function getAlertConfig(): Promise<any> {
  return requestClient.get('/alerts/config');
}
export function saveAlertConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/alerts/config', payload);
}
export function getAiModelStatus(): Promise<any> {
  return requestClient.get('/alerts/model/status');
}
export function testAiModel(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/alerts/model/test', payload);
}

// ---------------------------------------------------------------------------
// 数据价值挖掘 /datamining
// ---------------------------------------------------------------------------
export function getDmInventory(days: number): Promise<any> {
  return requestClient.get('/datamining/inventory', { params: { days } });
}
export function getDmSensors(): Promise<any> {
  return requestClient.get('/datamining/sensors');
}
export function scanDm(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/datamining/scan', payload, { timeout: 0 });
}
export function getDmScans(): Promise<any> {
  return requestClient.get('/datamining/scans');
}
export function deleteDmScan(id: number | string): Promise<any> {
  return requestClient.delete(`/datamining/scans/${id}`);
}
export function getDmCompliance(days: number): Promise<any> {
  return requestClient.get('/datamining/compliance', { params: { days } });
}
export function getDmRuleTemplates(): Promise<any> {
  return requestClient.get('/datamining/rule-templates');
}
export function getDmSuggest(recordId: number | string): Promise<any> {
  return requestClient.get(`/datamining/records/${recordId}/suggest`);
}
export function previewDmRules(payload: {
  columns: string[];
  mask_rules: Record<string, string>;
}): Promise<any> {
  return requestClient.post('/datamining/preview-rules', payload);
}
export function exportDm(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/datamining/export', payload, { timeout: 0 });
}
export function getDmExports(): Promise<any> {
  return requestClient.get('/datamining/exports');
}
export function deleteDmExport(id: number | string): Promise<any> {
  return requestClient.delete(`/datamining/exports/${id}`);
}
export function getRecords(params?: Record<string, any>): Promise<any> {
  return requestClient.get('/records', { params: params ?? {} });
}

export function dmExportDownloadUrl(id: number | string): string {
  return `/api/datamining/exports/${id}/download`;
}

// ---------------------------------------------------------------------------
// SQL 导出（/sql-export 隐藏页 + datamining 标签页）
// ---------------------------------------------------------------------------
export function getSqlExportList(limit = 30): Promise<any> {
  return requestClient.get('/sql-export/list', { params: { limit } });
}
export function runSqlExport(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/sql-export', payload, { timeout: 0 });
}
export function deleteSqlExport(name: string): Promise<any> {
  return requestClient.delete(`/sql-export/${encodeURIComponent(name)}`);
}
export function getTaskList(params?: Record<string, any>): Promise<any> {
  return requestClient.get('/tasks', { params: params ?? {} });
}
export function getJdbcStatus(): Promise<any> {
  return requestClient.get('/jdbc/status');
}

export function sqlExportDownloadUrl(name: string): string {
  return `/api/sql-export/download/${encodeURIComponent(name)}`;
}

// ---------------------------------------------------------------------------
// 系统设置 /settings
// ---------------------------------------------------------------------------
export function getScheduler(): Promise<any> {
  return requestClient.get('/scheduler');
}
export function reloadScheduler(): Promise<any> {
  return requestClient.post('/scheduler/reload', {});
}

export function getBrand(): Promise<any> {
  return requestClient.get('/brand');
}
export function uploadBrandLogo(kind: 'login' | 'sidebar', file: Blob): Promise<any> {
  const fd = new FormData();
  fd.append('kind', kind);
  fd.append('file', file);
  return requestClient.post('/brand/logo', fd);
}
export function resetBrandLogo(kind: 'login' | 'sidebar'): Promise<any> {
  return requestClient.delete('/brand/logo', { params: { kind } });
}
export function saveBrandText(payload: { name: string; title: string }): Promise<any> {
  return requestClient.post('/brand/text', payload);
}
export function resetBrandText(): Promise<any> {
  return requestClient.delete('/brand/text');
}

export function getLicense(): Promise<any> {
  return requestClient.get('/system/license');
}
export function activateLicense(licenseCode: string): Promise<any> {
  return requestClient.post('/system/license/activate', { license_code: licenseCode });
}
export function deactivateLicense(): Promise<any> {
  return requestClient.post('/system/license/deactivate', {});
}
export function setLicenseEdition(edition: string): Promise<any> {
  return requestClient.post('/system/license/edition', { edition });
}

export function getNotifyConfig(): Promise<any> {
  return requestClient.get('/notify-config');
}
export function saveNotifyConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/notify-config', payload);
}
export function testNotifyConfig(): Promise<any> {
  return requestClient.post('/notify-config/test', {});
}

export function getOpGuard(): Promise<any> {
  return requestClient.get('/op-guard/config');
}
export function saveOpGuard(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/op-guard/config', payload);
}

export function getStorageSafety(): Promise<any> {
  return requestClient.get('/system/storage-safety');
}
export function migrateStorageSafety(payload: {
  move: boolean;
  target_root: string;
}): Promise<any> {
  return requestClient.post('/system/storage-safety/migrate', payload, { timeout: 0 });
}

export function getSourceGuardConfig(): Promise<any> {
  return requestClient.get('/source-guard/config');
}
export function saveSourceGuardConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/source-guard/config', payload);
}
export function sampleSourceGuard(taskId: string | number): Promise<any> {
  return requestClient.post(`/source-guard/sample/${encodeURIComponent(String(taskId))}`, {});
}
export function getSourceGuardWindow(taskId?: string): Promise<any> {
  return requestClient.get('/source-guard/window', {
    params: taskId ? { task_id: taskId } : {},
  });
}
export function applySourceGuardWindow(
  taskId: string,
  payload: Record<string, any>,
): Promise<any> {
  return requestClient.post(
    `/source-guard/window/${encodeURIComponent(taskId)}/apply`,
    payload,
  );
}

export function getPasswordPolicy(): Promise<any> {
  return requestClient.get('/rbac/password-policy');
}
export function savePasswordPolicy(enabled: boolean): Promise<any> {
  return requestClient.post('/rbac/password-policy', { enabled });
}
export function getPasswordChangePolicy(): Promise<any> {
  return requestClient.get('/rbac/password-change-policy');
}
export function savePasswordChangePolicy(enabled: boolean): Promise<any> {
  return requestClient.post('/rbac/password-change-policy', { enabled });
}

export function getConcurrency(): Promise<any> {
  return requestClient.get('/system/concurrency');
}
export function saveConcurrency(payload: Record<string, any>): Promise<any> {
  return requestClient.put('/system/concurrency', payload);
}

export function getPoolCrypto(): Promise<any> {
  return requestClient.get('/pool-crypto');
}
export function savePoolCrypto(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/pool-crypto', payload);
}
export function testPoolCrypto(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/pool-crypto/test', payload);
}

export function getMetaDbStatus(): Promise<any> {
  return requestClient.get('/meta-db/status');
}
export function metaDbTest(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/meta-db/test', payload);
}
export function metaDbPlan(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/meta-db/plan', payload);
}
export function metaDbMigrate(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/meta-db/migrate', payload, { timeout: 0 });
}
export function metaDbRollback(): Promise<any> {
  return requestClient.post('/meta-db/rollback', {}, { timeout: 0 });
}

export function getWebhooks(): Promise<any> {
  return requestClient.get('/webhooks');
}
export function saveWebhooks(payload: {
  secret: string;
  test?: boolean;
  urls: string;
}): Promise<any> {
  return requestClient.post('/webhooks', payload);
}

export function getAccessKeys(): Promise<any> {
  return requestClient.get('/access-keys');
}
export function createAccessKey(name: string): Promise<any> {
  return requestClient.post('/access-keys', { name });
}
export function revokeAccessKey(id: number | string): Promise<any> {
  return requestClient.post(`/access-keys/${id}/revoke`, {});
}

export function getSnmpConfig(): Promise<any> {
  return requestClient.get('/snmp/config');
}
export function saveSnmpConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/snmp/config', payload);
}
export function testSnmp(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/snmp/test', payload);
}

export function getFeatureAccess(): Promise<any> {
  return requestClient.get('/rbac/features');
}
export function saveFeatureAccess(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/rbac/features', payload);
}

// ---------------------------------------------------------------------------
// 数据安全 /ransomware
// ---------------------------------------------------------------------------
export function getRansomwareSummary(): Promise<any> {
  return requestClient.get('/ransomware/summary');
}
export function saveRansomwareConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/ransomware/config', payload);
}
export function scanRansomware(recordId: number | string): Promise<any> {
  return requestClient.post(`/ransomware/scan/${recordId}`, {});
}
export function scanRecentRansomware(limit = 100): Promise<any> {
  return requestClient.post('/ransomware/scan-recent', { limit }, { timeout: 0 });
}
export function releaseRansomware(recordId: number | string, reason: string): Promise<any> {
  return requestClient.post(`/ransomware/release/${recordId}`, { reason });
}

// ---------------------------------------------------------------------------
// 接口对接 /integration（+ silog + 对外 Open API）
// ---------------------------------------------------------------------------
export function getIntegrationSummary(): Promise<any> {
  return requestClient.get('/integration/summary');
}
export function getIntegrationRuns(): Promise<any> {
  return requestClient.get('/integration/runs');
}
export function getIntegrationTask(id: number): Promise<any> {
  return requestClient.get(`/integration-tasks/${id}`);
}
export function createIntegrationTask(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/integration-tasks', payload);
}
export function updateIntegrationTask(
  id: number,
  payload: Record<string, any>,
): Promise<any> {
  return requestClient.put(`/integration-tasks/${id}`, payload);
}
export function deleteIntegrationTask(id: number): Promise<any> {
  return requestClient.delete(`/integration-tasks/${id}`);
}
export function testIntegrationTask(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/integration-tasks/test', payload, { timeout: 120_000 });
}
export function runIntegrationTask(id: number): Promise<any> {
  return requestClient.post(`/integration-tasks/${id}/run`, {}, { timeout: 0 });
}
export function getIntegrationLogs(params: Record<string, any>): Promise<any> {
  return requestClient.get('/integration/logs', { params });
}
export function getIntegrationTaskLogs(id: number, size = 100): Promise<any> {
  return requestClient.get(`/integration-tasks/${id}/logs`, { params: { size } });
}

export function integrationExportUrl(params: Record<string, any>): string {
  const usp = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== '') usp.set(k, String(v));
  });
  return `/api/integration/logs/export.csv?${usp.toString()}`;
}

export function getOpenApiConfig(): Promise<any> {
  return requestClient.get('/open/v1/config');
}
export function saveOpenApiConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/open/v1/config', payload);
}
export function createApiToken(name: string): Promise<any> {
  return requestClient.post('/tokens', { name });
}
export function pingOpenApi(): Promise<any> {
  return requestClient.get('/open/v1/ping');
}

export function getSilogConfig(): Promise<any> {
  return requestClient.get('/silog/config');
}
export function saveSilogConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/silog/config', payload);
}
export function silogProbe(): Promise<any> {
  return requestClient.post('/silog/probe', {});
}
export function silogShip(): Promise<any> {
  return requestClient.post('/silog/ship', {});
}
export function silogBackfill(): Promise<any> {
  return requestClient.post('/silog/backfill', { batches: 20 }, { timeout: 0 });
}
export function getSilogStats(hours = 24): Promise<any> {
  return requestClient.get('/silog/stats', { params: { hours } });
}
export function getSilogPullAudit(limit = 20): Promise<any> {
  return requestClient.get('/silog/pull-audit', { params: { limit } });
}
export function getSilogTasks(): Promise<any> {
  return requestClient.get('/silog/tasks');
}

// ---------------------------------------------------------------------------
// Agent 管理 /agentless
// ---------------------------------------------------------------------------
export function getAgentlessTasks(): Promise<any> {
  return requestClient.get('/agentless/tasks');
}
export function getCapabilities(): Promise<any> {
  return requestClient.get('/capabilities');
}
export function auditTarget(id: number | string, timeout = 60): Promise<any> {
  return requestClient.get(`/targets/${id}/no-agent-audit`, { params: { timeout } });
}
export function getAgents(): Promise<any> {
  return requestClient.get('/agents');
}
export function getAgentPlugins(): Promise<any> {
  return requestClient.get('/agent-plugins');
}
export function getAgentInstallCmd(id: number | string, os: string): Promise<any> {
  return requestClient.get(`/agents/${id}/install-cmd`, { params: { os } });
}
export function getAgentPlatformUrl(): Promise<any> {
  return requestClient.get('/agents/platform-url');
}
export function saveAgentPlatformUrl(platformUrl: string): Promise<any> {
  return requestClient.put('/agents/platform-url', { platform_url: platformUrl });
}
export function getAgentPackages(): Promise<any> {
  return requestClient.get('/agents/packages');
}
export function getAgentCapabilities(id: number | string): Promise<any> {
  return requestClient.get(`/agents/${id}/capabilities`);
}
export function probeAgent(id: number | string): Promise<any> {
  return requestClient.post(`/agents/${id}/probe`, {});
}
export function deleteAgent(id: number | string): Promise<any> {
  return requestClient.delete(`/agents/${id}`);
}
export function remoteInstallAgent(payload: {
  agent_port: number;
  host_id: number;
  phase: string;
}): Promise<any> {
  return requestClient.post('/agents/remote-install', payload, { timeout: 0 });
}
export function getHosts(): Promise<any> {
  return requestClient.get('/hosts');
}

export function agentPackageDownloadUrl(arch: string): string {
  return `/api/agents/package?arch=${encodeURIComponent(arch)}`;
}

export function precheckTask(taskId: number | string): Promise<any> {
  return requestClient.post(`/tasks/${taskId}/precheck`, {}, { timeout: 120_000 });
}

export function getAgentUpgradeConfig(): Promise<any> {
  return requestClient.get('/agents/upgrade/config');
}
export function saveAgentUpgradeConfig(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/agents/upgrade/config', payload);
}
export function getAgentUpgradePlan(): Promise<any> {
  return requestClient.get('/agents/upgrade/plan');
}
export function getAgentUpgradeHistory(limit = 20): Promise<any> {
  return requestClient.get('/agents/upgrade/history', { params: { limit } });
}
export function upgradeAgents(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/agents/upgrade', payload, { timeout: 0 });
}

// ---------------------------------------------------------------------------
// 备份插件 /plugins（+ JDBC）
// ---------------------------------------------------------------------------
export function getPlugins(hostId?: number): Promise<any> {
  return requestClient.get('/plugins', {
    params: hostId ? { host_id: hostId } : {},
  });
}
export function getPluginHosts(): Promise<any> {
  return requestClient.get('/plugins/hosts');
}
export function getPluginRecommend(hostId?: number): Promise<any> {
  return requestClient.get('/plugins/recommend', {
    params: hostId ? { host_id: hostId } : {},
  });
}
export function installPlugin(pid: string, hostId?: number): Promise<any> {
  return requestClient.post(
    `/plugins/${encodeURIComponent(pid)}/install`,
    hostId ? { host_id: hostId } : {},
  );
}
export function uninstallPlugin(pid: string, hostId?: number): Promise<any> {
  return requestClient.post(
    `/plugins/${encodeURIComponent(pid)}/uninstall`,
    hostId ? { host_id: hostId } : {},
  );
}
export function batchInstallPlugins(ids: string[], hostId?: number): Promise<any> {
  return requestClient.post('/plugins/batch-install', {
    ids,
    ...(hostId ? { host_id: hostId } : {}),
  });
}
export function getPluginState(pid: string, hostId?: number): Promise<any> {
  return requestClient.get(`/plugins/${encodeURIComponent(pid)}/state`, {
    params: hostId ? { host_id: hostId } : {},
  });
}
export function getPluginLog(pid: string, hostId?: number): Promise<any> {
  return requestClient.get(`/plugins/${encodeURIComponent(pid)}/log`, {
    params: hostId ? { host_id: hostId } : {},
  });
}
export function getPluginCoverage(): Promise<any> {
  return requestClient.get('/plugins/coverage');
}
export function getPluginVersionMatrix(): Promise<any> {
  return requestClient.get('/plugins/version-matrix');
}
export function buildPluginBundle(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/plugins/bundle/build', payload, { timeout: 0 });
}
export function importPluginBundle(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/plugins/bundle/import', payload, { timeout: 0 });
}
export function previewPluginBundle(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/plugins/bundle', payload);
}

export function getJdbcDrivers(): Promise<any> {
  return requestClient.get('/jdbc/drivers');
}
export function getJdbcRegistry(): Promise<any> {
  return requestClient.get('/jdbc/registry');
}
export function uploadJdbcDriver(file: Blob): Promise<any> {
  const fd = new FormData();
  fd.append('file', file);
  return requestClient.post('/jdbc/drivers/upload', fd, { timeout: 0 });
}
export function registerJdbcDriver(name: string, dbType: string): Promise<any> {
  return requestClient.post(`/jdbc/drivers/${encodeURIComponent(name)}/register`, {
    db_type: dbType,
  });
}
export function unregisterJdbcDriver(dbType: string): Promise<any> {
  return requestClient.delete(`/jdbc/registry/${encodeURIComponent(dbType)}`);
}
export function deleteJdbcDriver(name: string): Promise<any> {
  return requestClient.delete(`/jdbc/drivers/${encodeURIComponent(name)}`);
}
export function testJdbcConnection(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/jdbc/test-connection', payload);
}
export function saveJdbcLegacyTls(enabled: boolean): Promise<any> {
  return requestClient.post('/jdbc/legacy-tls', { enabled });
}

export function jdbcDriverDownloadUrl(name: string): string {
  return `/api/jdbc/drivers/${encodeURIComponent(name)}/download`;
}

// ---------------------------------------------------------------------------
// 用户与角色 /users
// ---------------------------------------------------------------------------
export function getRbacPermissions(): Promise<any> {
  return requestClient.get('/rbac/permissions');
}
export function getUsers(): Promise<any> {
  return requestClient.get('/rbac/users');
}
export function createUser(payload: Record<string, any>): Promise<any> {
  return requestClient.post('/rbac/users', payload);
}
export function updateUser(id: number, payload: Record<string, any>): Promise<any> {
  return requestClient.put(`/rbac/users/${id}`, payload);
}
export function resetUserPassword(id: number, password: string): Promise<any> {
  return requestClient.post(`/rbac/users/${id}/password`, { password });
}
export function deleteUser(id: number): Promise<any> {
  return requestClient.delete(`/rbac/users/${id}`);
}

// ---------------------------------------------------------------------------
// 系统日志 /logs
// ---------------------------------------------------------------------------
export function getLogLocations(): Promise<any> {
  return requestClient.get('/logs/locations');
}
export function getLogs(params: Record<string, any>): Promise<any> {
  return requestClient.get('/logs', { params });
}
export function getOperationLogs(params: Record<string, any>): Promise<any> {
  return requestClient.get('/logs/operations', { params });
}
export function getOperationLogContent(params: {
  day: string;
  name: string;
  tail?: number;
}): Promise<any> {
  return requestClient.get('/logs/operations/content', { params });
}
export function purgeOperationLogs(days?: number): Promise<any> {
  return requestClient.post('/logs/operations/purge', days ? { days } : {});
}
export function getRecordLog(recordId: number | string): Promise<any> {
  return requestClient.get(`/logs/record/${recordId}`);
}
export function getLogFiles(): Promise<any> {
  return requestClient.get('/logs/files');
}
export function getLogFileContent(name: string, tail?: number): Promise<any> {
  return requestClient.get('/logs/file', {
    params: tail ? { name, tail } : { name },
  });
}
export function getLogFileDownloadBlob(name: string): Promise<Blob> {
  return requestClient.get('/logs/file', {
    params: { name },
    responseType: 'json',
  }) as Promise<any>;
}

export const DIAGNOSTICS_EXPORT_URL = '/api/diagnostics/export';
