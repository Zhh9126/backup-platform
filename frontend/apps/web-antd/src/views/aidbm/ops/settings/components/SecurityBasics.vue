<script lang="ts" setup>
/**
 * 系统设置 · 安全与基础：
 * 数据安全摘要 / 高危操作防护 / 备份存储安全 / 强口令策略 /
 * 首次登录强制改密 / 并发与带宽配额。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  InputNumber,
  message,
  Modal,
  Select,
  Switch,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { formatBytes } from '#/utils/aidbm';

import { errorText, failBody } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsSecurity' });

const secBannerOffKey = 'aidbm_storage_banner_off_v1';
const secBannerKey = 'aidbm_storage_banner_acked_v1';

// 数据安全摘要
const rwSummary = ref<Record<string, any>>({});
const rwLoading = ref(false);

// 高危操作防护
const ogGuard = reactive<Record<string, any>>({
  verify_code_enabled: false,
  restore_auto_precheck: true,
});
const ogLoading = ref(false);
const ogSaving = ref(false);
const ogMsg = ref('');

// 备份存储安全
const safety = ref<Record<string, any>>({});
const safetyLoading = ref(false);
const safetyBusy = ref(false);
const safetyTarget = ref<string | undefined>(undefined);
const safetyMove = ref(true);
const safetyResult = ref('');
const safetyBannerState = ref('');

// 强口令
const ppEnabled = ref(false);
const ppLoading = ref(false);
const ppSaving = ref(false);
const ppMsg = ref('');

// 首次登录改密
const pcpEnabled = ref(false);
const pcpLoading = ref(false);
const pcpSaving = ref(false);
const pcpMsg = ref('');

// 并发 / 带宽
const cc = reactive<Record<string, any>>({
  limit: 2,
  bw: 0,
  stats: '',
  envOverride: '',
});
const ccLoading = ref(false);
const ccSaving = ref(false);
const bwSaving = ref(false);
const ccMsg = ref('');
const bwMsg = ref('');

const safetyCandidates = computed<any[]>(() =>
  Array.isArray(safety.value?.candidates) ? safety.value.candidates : [],
);
const safetySeverity = computed(() => String(safety.value?.severity || 'ok'));

async function loadRansom() {
  rwLoading.value = true;
  try {
    rwSummary.value = (await api.getRansomwareSummary()) || {};
  } catch {
    // 摘要失败不打扰
  } finally {
    rwLoading.value = false;
  }
}

async function loadOpGuard() {
  ogLoading.value = true;
  try {
    const r = await api.getOpGuard();
    ogGuard.verify_code_enabled = !!r?.verify_code_enabled;
    ogGuard.restore_auto_precheck = r?.restore_auto_precheck !== false;
  } catch {
    // 保持默认
  } finally {
    ogLoading.value = false;
  }
}

async function saveOpGuard() {
  ogSaving.value = true;
  try {
    const r = await api.saveOpGuard({
      verify_code_enabled: !!ogGuard.verify_code_enabled,
      restore_auto_precheck: !!ogGuard.restore_auto_precheck,
    });
    if (failBody(r, '保存失败')) return;
    ogMsg.value = `已保存（验证码确认${ogGuard.verify_code_enabled ? '开' : '关'}；恢复前自动校验${ogGuard.restore_auto_precheck ? '开' : '关'}）`;
    message.success('安全设置已保存');
  } catch (error) {
    ogMsg.value = `保存失败: ${errorText(error, '保存失败')}`;
  } finally {
    ogSaving.value = false;
  }
}

async function loadSafety() {
  safetyLoading.value = true;
  try {
    const r = await api.getStorageSafety();
    safety.value = r || {};
    if (!safetyTarget.value && safetyCandidates.value.length > 0) {
      safetyTarget.value = String(safetyCandidates.value[0]?.path || '');
    }
  } catch (error) {
    console.warn('加载存储安全失败', error);
  } finally {
    safetyLoading.value = false;
  }
}

function migrateSafety() {
  if (!safetyTarget.value) return;
  Modal.confirm({
    title: '迁移备份目录',
    content: `确认把备份目录迁移到该路径？\n${safetyTarget.value}`,
    okText: '迁移',
    cancelText: '取消',
    async onOk() {
      safetyBusy.value = true;
      try {
        const r = await api.migrateStorageSafety({
          target_root: safetyTarget.value || '',
          move: safetyMove.value,
        });
        if (r?.success === false) {
          safetyResult.value = `迁移失败：${r?.error || ''}`;
          return;
        }
        safetyResult.value = `已迁移到 ${r?.path || ''}（搬移 ${(r?.moved || []).length} / 跳过 ${(r?.failed || []).length}）`;
        message.success('迁移完成');
        await loadSafety();
      } catch (error) {
        safetyResult.value = `迁移失败：${errorText(error, '迁移失败')}`;
      } finally {
        safetyBusy.value = false;
      }
    },
  });
}

function resetBanner() {
  try {
    localStorage.removeItem(secBannerOffKey);
    localStorage.removeItem(secBannerKey);
  } catch {
    // ignore
  }
  safetyBannerState.value = '已重新开启：下次进入仪表盘会再次提示（若仍有风险）';
  message.success('已重新开启仪表盘安全提示');
}

async function loadPp() {
  ppLoading.value = true;
  try {
    const r = await api.getPasswordPolicy();
    ppEnabled.value = !!r?.enabled;
  } catch {
    // 忽略（可能无权限）
  } finally {
    ppLoading.value = false;
  }
}

async function savePp() {
  ppSaving.value = true;
  try {
    const r = await api.savePasswordPolicy(ppEnabled.value);
    if (failBody(r, '保存失败')) return;
    ppMsg.value = `已保存，新密码${ppEnabled.value ? '须 ≥8 位且含大小写字母与数字' : '不再强制复杂度'}`;
  } catch (error) {
    ppMsg.value = `保存失败: ${errorText(error, '保存失败')}`;
  } finally {
    ppSaving.value = false;
  }
}

async function loadPcp() {
  pcpLoading.value = true;
  try {
    const r = await api.getPasswordChangePolicy();
    pcpEnabled.value = !!r?.enabled;
    if (r?.default_password_in_use) {
      pcpMsg.value = '内置超管仍在使用出厂默认口令，建议开启并立即修改';
    }
  } catch {
    // 非超管无权限读取，忽略
  } finally {
    pcpLoading.value = false;
  }
}

async function savePcp() {
  pcpSaving.value = true;
  try {
    const r = await api.savePasswordChangePolicy(pcpEnabled.value);
    if (failBody(r, '保存失败')) return;
    pcpMsg.value = `已保存：${pcpEnabled.value ? '首次登录须先改密' : '恢复默认兼容行为'}`;
  } catch (error) {
    pcpMsg.value = `保存失败: ${errorText(error, '保存失败')}`;
  } finally {
    pcpSaving.value = false;
  }
}

async function loadConcurrency() {
  ccLoading.value = true;
  try {
    const r = await api.getConcurrency();
    cc.limit = r?.max_concurrent_backups || 2;
    cc.bw = r?.global_bandwidth_kbps || 0;
    const st = r?.stats || {};
    cc.stats = `当前上限 ${r?.max_concurrent_backups || 2} · 队列中 ${st.submitted || 0} 个 · 线程池 ${st.executor_workers || 0} 线程${r?.env_override ? ` · 环境变量覆盖为 ${r.env_override}` : ''}`;
    cc.envOverride = r?.env_override || '';
  } catch {
    // 保持默认
  } finally {
    ccLoading.value = false;
  }
}

async function saveConcurrencyLimit() {
  ccSaving.value = true;
  try {
    const r = await api.saveConcurrency({ max_concurrent_backups: Number(cc.limit) || 2 });
    if (r?.error) {
      ccMsg.value = `保存失败: ${r.error}`;
      return;
    }
    ccMsg.value = `已保存，实际生效上限 ${r?.effective ?? '-'}（无需重启）`;
    await loadConcurrency();
  } catch (error) {
    ccMsg.value = `保存失败: ${errorText(error, '保存失败')}`;
  } finally {
    ccSaving.value = false;
  }
}

async function saveBandwidth() {
  bwSaving.value = true;
  try {
    const r = await api.saveConcurrency({
      max_concurrent_backups: Number(cc.limit) || 2,
      global_bandwidth_kbps: Number(cc.bw) || 0,
    });
    if (r?.error) {
      bwMsg.value = `保存失败: ${r.error}`;
      return;
    }
    bwMsg.value = r?.global_bandwidth_kbps
      ? `已启用全局配额 ${r.global_bandwidth_kbps} KB/s，多任务按权重公平分配`
      : '已关闭全局配额，按各任务自身限速执行';
    await loadConcurrency();
  } catch (error) {
    bwMsg.value = `保存失败: ${errorText(error, '保存失败')}`;
  } finally {
    bwSaving.value = false;
  }
}

onMounted(async () => {
  await loadRansom();
  await loadOpGuard();
  await loadSafety();
  await loadPp();
  await loadPcp();
  await loadConcurrency();
});
</script>

<template>
  <div class="space-y-3">
    <Card size="small" :loading="rwLoading" title="数据安全摘要">
      <div class="grid grid-cols-2 gap-3 text-xs md:grid-cols-4">
        <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="text-gray-500">已检测备份</div>
          <div class="text-base font-semibold">{{ rwSummary.coverage?.scanned ?? 0 }}</div>
          <div class="text-gray-500">覆盖 {{ rwSummary.coverage?.coverage_pct ?? 0 }}%（共 {{ rwSummary.coverage?.records ?? 0 }} 条）</div>
        </div>
        <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="text-gray-500">受保护任务</div>
          <div class="text-base font-semibold">{{ rwSummary.coverage?.tasks ?? 0 }}</div>
          <div class="text-gray-500">全部任务自动生效</div>
        </div>
        <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="text-gray-500">可疑 / 隔离</div>
          <div class="text-base font-semibold">{{ rwSummary.suspect ?? 0 }} / {{ rwSummary.quarantined ?? 0 }}</div>
          <div class="text-gray-500">需人工复核</div>
        </div>
        <div class="rounded border border-gray-200 p-2 dark:border-gray-700">
          <div class="text-gray-500">可信恢复点</div>
          <div class="text-base font-semibold">{{ rwSummary.trusted_points ?? 0 }}</div>
          <div class="text-gray-500">每任务至少 1 个</div>
        </div>
      </div>
      <div class="mt-2 text-xs text-gray-500">
        恢复安全门：{{ rwSummary.coverage?.gates?.restore_gate ? '已启用' : '未启用' }}
        · 备份后自动检测：{{ rwSummary.coverage?.gates?.backup_auto_scan ? '已启用' : '未启用' }}
        · 产物不可变：{{ rwSummary.coverage?.gates?.fs_immutable ? '已启用' : '未启用（需 chattr +i 能力）' }}
      </div>
    </Card>

    <Card size="small" :loading="ogLoading" title="高危操作防护">
      <div class="text-xs text-gray-500">
        开启后，恢复执行、备份清理执行、删除任务、删除主机等高危操作需要输入页面展示的 4 位验证码二次确认（5 分钟有效、一次性）。默认关闭，不影响现有自动化与脚本调用。
      </div>
      <div class="mt-2 flex flex-col gap-2">
        <label class="flex items-center gap-2 text-sm">
          <Switch v-model:checked="ogGuard.verify_code_enabled" /> 高危操作需要验证码确认
        </label>
        <label class="flex items-center gap-2 text-sm">
          <Switch v-model:checked="ogGuard.restore_auto_precheck" /> 恢复前自动校验（预检通过才执行恢复）
        </label>
        <div class="text-xs text-gray-500">
          提交恢复时自动检测产物存在与完整性（sha256）、结构嗅探、恢复目标通道、恢复工具就绪、解包空间；检测到阻断项直接拦截本次恢复并弹报告。默认开启。
        </div>
      </div>
      <div class="mt-2 flex items-center gap-2">
        <Button type="primary" :loading="ogSaving" @click="saveOpGuard">保存安全设置</Button>
        <span class="text-xs text-gray-500">{{ ogMsg }}</span>
      </div>
    </Card>

    <Card size="small" :loading="safetyLoading" title="备份存储安全">
      <template #extra>
        <span class="text-xs text-gray-500">容器未挂卷 / 程序目录内 → 容器重建即丢备份</span>
      </template>
      <Alert
        class="mb-2"
        :type="safetySeverity === 'critical' ? 'error' : safetySeverity === 'warning' ? 'warning' : 'success'"
        show-icon
        :message="safety.message || '备份存储位置正常'"
      />
      <div class="grid grid-cols-1 gap-3 text-xs md:grid-cols-2">
        <div><span class="text-gray-500">容器内路径：</span><code>{{ safety.path || '-' }}</code></div>
        <div><span class="text-gray-500">宿主机路径：</span><code>{{ safety.host_path || '—' }}</code></div>
        <div>
          <span class="text-gray-500">现有产物：</span>
          {{ safety.artifacts?.count ?? 0 }} / {{ safety.artifacts?.human || formatBytes(safety.artifacts?.bytes) }}
        </div>
        <div><span class="text-gray-500">推荐启动参数：</span><code>{{ safety.docker_flag || '—' }}</code></div>
      </div>
      <div v-if="safetyCandidates.length" class="mt-3 flex flex-wrap items-end gap-2">
        <div class="min-w-64">
          <div class="mb-1 text-xs text-gray-500">迁移到已挂载目录</div>
          <Select
            v-model:value="safetyTarget"
            :options="safetyCandidates.map((c) => ({ label: `${c.path}（可用 ${c.free_human}）`, value: c.path }))"
            class="w-full"
          />
        </div>
        <label class="flex items-center gap-2 pb-1 text-xs">
          <Switch v-model:checked="safetyMove" size="small" /> 一并搬移现有产物
        </label>
        <Button :loading="safetyBusy" @click="migrateSafety">执行迁移</Button>
      </div>
      <div v-if="safetyResult" class="mt-2 text-xs text-gray-500">{{ safetyResult }}</div>
      <div class="mt-2 flex items-center gap-2">
        <Button @click="resetBanner">重新开启仪表看板安全提示</Button>
        <span class="text-xs text-gray-500">{{ safetyBannerState }}</span>
      </div>
    </Card>

    <div class="grid grid-cols-1 gap-3 xl:grid-cols-2">
      <Card size="small" :loading="ppLoading" title="强口令策略（三员管理配套）">
        <div class="mb-2 text-xs text-gray-500">
          开启后，创建用户 / 重置密码 / 自助改密时强制校验：长度 ≥ 8 位且包含大写字母、小写字母、数字。账号级登录锁定已内置：连续失败 5 次锁定 15 分钟。
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <label class="flex items-center gap-2 text-sm">
            <Switch v-model:checked="ppEnabled" /> 启用强口令策略
          </label>
          <Button :loading="ppSaving" @click="savePp">保存口令策略</Button>
          <span class="text-xs text-gray-500">{{ ppMsg }}</span>
        </div>
      </Card>

      <Card size="small" :loading="pcpLoading" title="首次登录强制修改默认口令">
        <div class="mb-2 text-xs text-gray-500">
          关闭时存量 admin/admin123 登录行为不变；开启后仅影响 must_change_password=1 的账号。开启后首次登录只能访问自助端点。
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <label class="flex items-center gap-2 text-sm">
            <Switch v-model:checked="pcpEnabled" /> 启用后须先改密才能使用平台
          </label>
          <Button :loading="pcpSaving" @click="savePcp">保存策略</Button>
          <span class="text-xs text-gray-500">{{ pcpMsg }}</span>
        </div>
      </Card>
    </div>

    <Card size="small" :loading="ccLoading" title="并发与带宽">
      <div class="grid grid-cols-1 gap-3 md:grid-cols-2">
        <div>
          <div class="mb-1 text-xs text-gray-500">同时执行的备份任务上限（1–64，缺省 2）</div>
          <div class="flex gap-2">
            <InputNumber v-model:value="cc.limit" :min="1" :max="64" class="w-28" />
            <Button :loading="ccSaving" @click="saveConcurrencyLimit">保存</Button>
          </div>
          <div class="mt-1 text-xs text-gray-500">{{ ccMsg }}</div>
        </div>
        <div>
          <div class="mb-1 text-xs text-gray-500">全局出口带宽配额（KB/s，0 = 不限制）</div>
          <div class="flex gap-2">
            <InputNumber v-model:value="cc.bw" :min="0" :max="10485760" class="w-36" />
            <Button :loading="bwSaving" @click="saveBandwidth">保存</Button>
          </div>
          <div class="mt-1 text-xs text-gray-500">{{ bwMsg }}</div>
        </div>
      </div>
      <div class="mt-2 text-xs text-gray-500">{{ cc.stats }}</div>
    </Card>
  </div>
</template>
