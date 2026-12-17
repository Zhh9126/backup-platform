/**
 * 恢复 / 记录域 API 封装（全部为现有后端端点，路径相对 /api）。
 *
 * 约定：requestClient 直接返回原始 body；HTTP 错误自动 toast 并 reject。
 * 需要验证码闸 / 预检报告的调用传 `skipErrorMessage: true` 自行处理错误。
 */
import { requestClient } from '#/api/request';

type Dict = Record<string, any>;

/** 长耗时接口配置：不超时，由调用方决定错误展示方式。 */
export const LONG_QUIET_CONFIG: Dict = { skipErrorMessage: true, timeout: 0 };

// ---------------------------------------------------------------------------
// 恢复工作台
// ---------------------------------------------------------------------------
export function getRecoveryCatalog(params: Dict) {
  return requestClient.get('/recovery/catalog', { params });
}

export function getTasks(config?: Dict) {
  return requestClient.get('/tasks', (config ?? undefined) as any);
}

export function getHosts(config?: Dict) {
  return requestClient.get('/hosts', (config ?? undefined) as any);
}

export function getMeta() {
  return requestClient.get('/meta');
}

export function getRestores(params?: Dict) {
  return requestClient.get('/restores', params ? { params } : undefined);
}

export function createRestore(body: Dict, config?: Dict) {
  return requestClient.post('/restores', body, (config ?? {}) as any);
}

export function restorePitr(body: Dict, config?: Dict) {
  return requestClient.post('/restores/pitr', body, (config ?? {}) as any);
}

export function restoreObject(body: Dict, config?: Dict) {
  return requestClient.post('/restores/object', body, (config ?? {}) as any);
}

export function osRestore(body: Dict, config?: Dict) {
  return requestClient.post('/os-backup/restore', body, (config ?? {}) as any);
}

export function aiGroupRestore(groupId: number | string, body: Dict, config?: Dict) {
  return requestClient.post(`/ai-backup/groups/${groupId}/restore`, body, (config ?? {}) as any);
}

export function netdevRestore(backupId: number | string, body: Dict, config?: Dict) {
  return requestClient.post(`/netdev/backups/${backupId}/restore`, body, (config ?? {}) as any);
}

export function vmClone(rpId: number | string, body: Dict, config?: Dict) {
  return requestClient.post(`/vm/recovery-points/${rpId}/clone`, body, (config ?? {}) as any);
}

export function vmRestore(rpId: number | string, body: Dict, config?: Dict) {
  return requestClient.post(`/vm/recovery-points/${rpId}/restore`, body, (config ?? {}) as any);
}

export function getVmProtected(vmId: number | string) {
  return requestClient.get(`/vm/protected/${vmId}`);
}

export function getVmJobs(params?: Dict) {
  return requestClient.get('/vm/jobs', params ? { params } : undefined);
}

export function getVmJob(jobId: number | string) {
  return requestClient.get(`/vm/jobs/${jobId}`);
}

export function getVerifyCode() {
  return requestClient.get('/verify-code');
}

// ---------------------------------------------------------------------------
// 备份记录
// ---------------------------------------------------------------------------
export function getRecords(params?: Dict) {
  return requestClient.get('/records', params ? { params } : undefined);
}

export function getRecord(recordId: number | string) {
  return requestClient.get(`/records/${recordId}`);
}

export function getRecordSourceCounts() {
  return requestClient.get('/records/source-counts');
}

export function getPolicy(policyId: number | string) {
  return requestClient.get(`/policy/${policyId}`);
}

export function getPathInfo(path: string) {
  return requestClient.get('/path-info', { params: { p: path } });
}

export function getRecordArchiveFiles(recordId: number | string, prefix = '') {
  return requestClient.get(`/records/${recordId}/archive/files`, { params: { prefix } });
}

export function getRecordArchiveFile(recordId: number | string, path: string) {
  return requestClient.get(`/records/${recordId}/archive/file`, { params: { path } });
}

export function verifyRecordArchiveFile(recordId: number | string, path: string) {
  return requestClient.get(`/records/${recordId}/archive/verify`, { params: { path } });
}

export function archiveDownloadUrl(recordId: number | string, path: string) {
  return `/api/records/${recordId}/archive/download?path=${encodeURIComponent(path)}`;
}

export function recordDownloadUrl(recordId: number | string) {
  return `/api/records/${recordId}/download`;
}

export function getRecordRemoteCopies(recordId: number | string) {
  return requestClient.get(`/records/${recordId}/remote-copies`);
}

export function fetchFromStorage(recordId: number | string, targetId: number | string) {
  return requestClient.post(`/records/${recordId}/fetch-from-storage`, { target_id: targetId });
}

export function lockRecord(recordId: number | string, body: Dict) {
  return requestClient.post(`/records/${recordId}/lock`, body);
}

export function unlockRecord(recordId: number | string, body: Dict) {
  return requestClient.post(`/records/${recordId}/unlock`, body);
}

export function verifyRecordIntegrity(recordId: number | string) {
  return requestClient.post(`/records/${recordId}/verify-integrity`, {});
}

export function securityCheckRecord(recordId: number | string) {
  return requestClient.post(`/records/${recordId}/security-check`);
}

export function getRecordTables(recordId: number | string) {
  return requestClient.get(`/records/${recordId}/tables`);
}

export function restorePrecheck(recordId: number | string, body: Dict = {}, config?: Dict) {
  return requestClient.post(`/records/${recordId}/restore-precheck`, body, (config ?? {}) as any);
}

export function getPoolReplicas(recordId: number | string) {
  return requestClient.get('/pool/replicas', { params: { record_id: recordId } });
}

export function fetchPoolBack(body: Dict) {
  return requestClient.post('/pool/fetch', body);
}

export function deleteOsRecord(recordId: number | string) {
  return requestClient.delete(`/os-backup/records/${recordId}`);
}

export function getOsRecordLog(recordId: number | string) {
  return requestClient.get(`/os-backup/records/${recordId}/log`);
}

export function downloadRecordExport(format: string) {
  return `/api/records/export?format=${encodeURIComponent(format || 'csv')}`;
}

// ---------------------------------------------------------------------------
// 恢复记录（复用 getRestores / getOsRecordLog）；导出/日志辅助在上方
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// 恢复校验
// ---------------------------------------------------------------------------
export function getRestoreVerifyStats() {
  return requestClient.get('/restore-verify-stats');
}

export function listRestoreVerifyPolicies() {
  return requestClient.get('/restore-verify-policies');
}

export function getRestoreVerifyPolicy(policyId: number | string) {
  return requestClient.get(`/restore-verify-policies/${policyId}`);
}

export function createRestoreVerifyPolicy(body: Dict) {
  return requestClient.post('/restore-verify-policies', body);
}

export function updateRestoreVerifyPolicy(policyId: number | string, body: Dict) {
  return requestClient.put(`/restore-verify-policies/${policyId}`, body);
}

export function deleteRestoreVerifyPolicy(policyId: number | string) {
  return requestClient.delete(`/restore-verify-policies/${policyId}`);
}

export function testRestoreVerifyPolicy(policyId: number | string, body: Dict = {}) {
  return requestClient.post(`/restore-verify-policies/${policyId}/test`, body);
}

export function listRestoreTestReports(params?: Dict) {
  return requestClient.get('/restore-test-reports', params ? { params } : undefined);
}

export function cleanRestoreTestReport(reportId: number | string) {
  return requestClient.post(`/restore-test-reports/${reportId}/clean`, {});
}

// ---------------------------------------------------------------------------
// 测试记录
// ---------------------------------------------------------------------------
export function listTestRecords(params?: Dict) {
  return requestClient.get('/test-records', params ? { params } : undefined);
}

export function getTestRecord(runId: number | string) {
  return requestClient.get(`/test-records/${runId}`);
}

export function getTestRecordEvidence(runId: number | string, index: number | string) {
  return requestClient.get(`/test-records/${runId}/evidence/${index}`);
}

// ---------------------------------------------------------------------------
// 特殊恢复（scan-fs）
// ---------------------------------------------------------------------------
export function scanFsScan(body: Dict, config?: Dict) {
  return requestClient.post('/scan-fs/scan', body, (config ?? {}) as any);
}

export function scanFsInstances(body: Dict) {
  return requestClient.post('/scan-fs/instances', body);
}

export function scanFsPull(body: Dict, config?: Dict) {
  return requestClient.post('/scan-fs/pull', body, (config ?? {}) as any);
}

export function scanFsPullTree(body: Dict, config?: Dict) {
  return requestClient.post('/scan-fs/pull-tree', body, (config ?? {}) as any);
}

// ---------------------------------------------------------------------------
// 数据对比
// ---------------------------------------------------------------------------
export function getDataCompareStats() {
  return requestClient.get('/data-compare-stats');
}

export function listDataCompareTasks() {
  return requestClient.get('/data-compare-tasks');
}

export function getDataCompareTask(taskId: number | string) {
  return requestClient.get(`/data-compare-tasks/${taskId}`);
}

export function createDataCompareTask(body: Dict) {
  return requestClient.post('/data-compare-tasks', body);
}

export function updateDataCompareTask(taskId: number | string, body: Dict) {
  return requestClient.put(`/data-compare-tasks/${taskId}`, body);
}

export function deleteDataCompareTask(taskId: number | string) {
  return requestClient.delete(`/data-compare-tasks/${taskId}`);
}

export function runDataCompareTask(taskId: number | string) {
  return requestClient.post(`/data-compare-tasks/${taskId}/run`, {});
}

export function listDataCompareTaskReports(taskId: number | string, params?: Dict) {
  return requestClient.get(`/data-compare-tasks/${taskId}/reports`, params ? { params } : undefined);
}

export function listDataCompareReports(params?: Dict) {
  return requestClient.get('/data-compare-reports', params ? { params } : undefined);
}

export function getDataCompareReport(reportId: number | string) {
  return requestClient.get(`/data-compare-reports/${reportId}`);
}

export function repairDataCompareReport(reportId: number | string, body: Dict) {
  return requestClient.post(`/data-compare-reports/${reportId}/repair`, body);
}

export function dataCompareExportUrl(reportId: number | string, format: string) {
  return `/api/data-compare-reports/${reportId}/export?format=${encodeURIComponent(format)}`;
}

// ---------------------------------------------------------------------------
// 数据库部署
// ---------------------------------------------------------------------------
export function listDeployments() {
  return requestClient.get('/deploy');
}

export function createDeployment(body: Dict) {
  return requestClient.post('/deploy', body);
}

export function updateDeployment(depId: number | string, body: Dict) {
  return requestClient.put(`/deploy/${depId}`, body);
}

export function deleteDeployment(depId: number | string) {
  return requestClient.delete(`/deploy/${depId}`);
}

export function runDeployment(depId: number | string) {
  return requestClient.post(`/deploy/${depId}/run`, {});
}

export function getDeploymentLog(depId: number | string) {
  return requestClient.get(`/deploy/${depId}/log`);
}

export function uploadDeploymentFile(formData: FormData, config?: Dict) {
  return requestClient.post('/deploy/upload', formData, (config ?? {}) as any);
}
