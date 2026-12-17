<script lang="ts" setup>
/**
 * 系统设置 · 源端资源保护与预测调度。
 */
import { onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Input,
  InputNumber,
  Switch,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';

import { failBody, truthy } from '../../shared';

defineOptions({ name: 'AidbmOpsSettingsSourceGuard' });

const loading = ref(false);
const saving = ref(false);
const sampling = ref(false);
const windowLoading = ref(false);
const applying = ref(false);
const cfg = reactive<Record<string, any>>({
  enabled: false,
  block: 70,
  throttle: 50,
  kbps: 51200,
  parallel: 2,
});
const taskId = ref('');
const msg = ref('');
const msgOk = ref(true);
const recommended = ref('');
const windowText = ref('');

function say(text: string, ok = true): void {
  msg.value = text;
  msgOk.value = ok;
}

async function load(): Promise<void> {
  loading.value = true;
  try {
    const c = await api.getSourceGuardConfig();
    cfg.enabled = truthy(c?.source_guard_enabled);
    cfg.block = Number(c?.source_guard_block_pct ?? 70);
    cfg.throttle = Number(c?.source_guard_throttle_pct ?? 50);
    cfg.kbps = Number(c?.source_guard_throttle_kbps ?? 51200);
    cfg.parallel = Number(c?.source_guard_parallel ?? 2);
  } catch (error) {
    say(`配置读取失败: ${(error as Error).message}`, false);
  } finally {
    loading.value = false;
  }
}

async function save(): Promise<void> {
  saving.value = true;
  try {
    const r = await api.saveSourceGuardConfig({
      source_guard_enabled: !!cfg.enabled,
      source_guard_block_pct: Number(cfg.block),
      source_guard_throttle_pct: Number(cfg.throttle),
      source_guard_throttle_kbps: Number(cfg.kbps),
      source_guard_parallel: Number(cfg.parallel),
    });
    if (failBody(r, '保存失败')) {
      say('保存失败', false);
      return;
    }
    say('已保存，后续备份按三层规则执行');
  } catch (error) {
    say(`保存失败: ${(error as Error).message}`, false);
  } finally {
    saving.value = false;
  }
}

async function sample(): Promise<void> {
  const tid = taskId.value.trim();
  if (!tid) {
    say('实时采样需要先填任务 ID', false);
    return;
  }
  sampling.value = true;
  try {
    const d = await api.sampleSourceGuard(tid);
    if (failBody(d, '采样失败')) {
      say('采样失败', false);
      return;
    }
    const s = d?.sample || {};
    const v = d?.verdict || {};
    say(`CPU ${s.cpu_pct ?? '-'}%（来源 ${s.source || '-'}）→ ${v.level || '-'}：${v.message || ''}`, v.level !== 'block');
  } catch (error) {
    say(`采样失败: ${(error as Error).message}`, false);
  } finally {
    sampling.value = false;
  }
}

async function recommendWindow(): Promise<void> {
  windowLoading.value = true;
  recommended.value = '';
  try {
    const d = await api.getSourceGuardWindow(taskId.value.trim() || undefined);
    if (!d?.ok) {
      say(`暂无可用推荐：${d?.reason || '样本不足'}`, false);
      return;
    }
    recommended.value = d.cron || '';
    windowText.value = `推荐窗口 ${String(d.best_hour ?? 0).padStart(2, '0')}:00（平均 CPU ${d.avg_cpu_pct ?? '-'}%，样本 ${d.samples ?? 0} 条，cron: ${d.cron}）`;
    say(windowText.value);
  } catch (error) {
    say(`推荐失败: ${(error as Error).message}`, false);
  } finally {
    windowLoading.value = false;
  }
}

async function applyWindow(): Promise<void> {
  const tid = taskId.value.trim();
  if (!tid) {
    say('应用窗口需要先填任务 ID', false);
    return;
  }
  applying.value = true;
  try {
    const r = await api.applySourceGuardWindow(
      tid,
      recommended.value ? { cron: recommended.value } : {},
    );
    if (failBody(r, '应用失败')) {
      say('应用失败', false);
      return;
    }
    say(`已应用 ${r?.cron_expr ?? ''} 并重载调度`);
  } catch (error) {
    say(`应用失败: ${(error as Error).message}`, false);
  } finally {
    applying.value = false;
  }
}

onMounted(() => {
  void load();
});
</script>

<template>
  <Card size="small" :loading="loading" title="源端资源保护与预测调度">
    <div class="text-xs text-gray-500">
      备份前经 SSH 只读读取 /proc/stat 采集源端 CPU（被管端零安装）。超过拒绝阈值直接拒绝并留失败记录；落在降级区间自动把并行度降到 2 并注入限速；采集失败放行且如实标注。
      按历史负载逐小时统计推荐最佳备份窗口，纯离线统计，不依赖公网 LLM / embedding API。
    </div>
    <div class="mt-2 grid grid-cols-2 gap-3 md:grid-cols-6">
      <div class="flex items-end pb-1">
        <label class="flex items-center gap-2 text-sm">
          <Switch v-model:checked="cfg.enabled" /> 启用源端 CPU 保护
        </label>
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">拒绝阈值 %</div>
        <InputNumber v-model:value="cfg.block" :min="1" :max="100" class="w-full" />
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">降级阈值 %</div>
        <InputNumber v-model:value="cfg.throttle" :min="1" :max="100" class="w-full" />
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">限速 KB/s</div>
        <InputNumber v-model:value="cfg.kbps" :min="0" class="w-full" />
      </div>
      <div>
        <div class="mb-1 text-xs text-gray-500">并行度</div>
        <InputNumber v-model:value="cfg.parallel" :min="1" class="w-full" />
      </div>
      <div class="flex items-end">
        <Button type="primary" :loading="saving" class="w-full" @click="save">保存</Button>
      </div>
    </div>
    <div class="mt-3 border-t pt-2">
      <div class="mb-1 text-xs text-gray-500">
        负载采样与最佳窗口（填任务 ID 可针对单任务；留空按全部主机统计）
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Input v-model:value="taskId" placeholder="任务 ID（可选）" class="w-40" />
        <Button :loading="sampling" @click="sample">实时采样</Button>
        <Button :loading="windowLoading" @click="recommendWindow">推荐窗口</Button>
        <Button :loading="applying" @click="applyWindow">应用到任务调度</Button>
        <span :class="['text-xs', msgOk ? 'text-green-600' : 'text-red-600']">{{ msg || '未采样' }}</span>
      </div>
      <Alert v-if="windowText" class="mt-2" type="info" :message="windowText" />
    </div>
  </Card>
</template>
