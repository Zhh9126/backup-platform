<script lang="ts" setup>
/**
 * 智能助手（旧 /agent，AI 智能助手，可选交付）。
 * 覆盖：会话 CRUD、对话（含危险操作确认）、自治诊断（7 Agent）/预演修复/执行/回验。
 */
import { computed, onMounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Card,
  Checkbox,
  Input,
  message,
  Modal,
  Select,
  Spin,
  Switch,
  Table,
  Tag,
  Textarea,
} from 'ant-design-vue';

import * as api from '#/api/aidbm/ops';
import { PageContainer } from '#/components/aidbm';
import { formatDateTime } from '#/utils/aidbm';

import { errorText, failBody, toastError } from '../shared';

defineOptions({ name: 'AidbmOpsAgent' });

const DOMAINS = [
  { value: '', label: '全部 7 个领域' },
  { value: 'backup_job', label: '备份作业健康' },
  { value: 'record_integrity', label: '备份产物完整性' },
  { value: 'storage_capacity', label: '存储容量' },
  { value: 'realtime_link', label: '实时备份链路' },
  { value: 'restore_readiness', label: '恢复就绪' },
  { value: 'disaster_readiness', label: '容灾就绪' },
  { value: 'security_anomaly', label: '备份安全' },
];

const available = ref(true);
const sessionError = ref('');
const sessions = ref<any[]>([]);
const sessionsLoading = ref(false);
const currentId = ref('');
const messages = ref<any[]>([]);
const messagesLoading = ref(false);
const input = ref('');
const sending = ref(false);
const sendingError = ref('');

const confirmOpen = ref(false);
const confirmBusy = ref(false);
const pendingConfirm = ref<Record<string, any> | null>(null);

const autoDomain = ref('');
const autoUseLlm = ref(false);
const autoBusy = ref(false);
const autoRun = ref<Record<string, any> | null>(null);
const autoStatus = ref('未运行');
const autoResults = ref<any[]>([]);
const selectedMap = reactive<Record<string, boolean>>({});

const verifyOpen = ref(false);
const verifyInput = ref('');
const verifyDisplay = ref('');
const verifyBusy = ref(false);
const pendingExec = reactive<Record<string, any>>({
  run_id: null,
  finding_ids: [] as string[],
});

const findingColumns = [
  { title: '选', key: 'check', width: 50 },
  { title: '级别', key: 'severity', width: 80 },
  { title: '发现', key: 'finding' },
  { title: '处置', key: 'action', width: 180 },
];
const resultColumns = [
  { title: '发现', dataIndex: 'finding_id', key: 'finding_id', width: 120 },
  { title: '动作', dataIndex: 'action', key: 'action', width: 140 },
  { title: '状态', dataIndex: 'status', key: 'status', width: 130 },
  { title: '回验', key: 'recheck', width: 100 },
  { title: '说明', key: 'message' },
];

const autoAgents = computed<any[]>(() =>
  Array.isArray(autoRun.value?.agents) ? autoRun.value!.agents : [],
);

const findList = (): any[] =>
  Array.isArray(autoRun.value?.findings) ? autoRun.value!.findings : [];

function onEnter(e: KeyboardEvent): void {
  if (e.shiftKey) return;
  e.preventDefault();
  void send();
}

const autoSummary = (): Record<string, any> => autoRun.value?.summary || {};

const severityColor: Record<string, string> = {
  high: 'error',
  medium: 'warning',
  low: 'blue',
  info: 'default',
};

function sessionLabel(s: any): string {
  return s.title || '新对话';
}

async function loadSessions(): Promise<void> {
  sessionsLoading.value = true;
  try {
    const r = await api.getAgentSessions();
    if (r?.ok === false) {
      available.value = false;
      sessionError.value = r.error || 'AI 助手模块未随本包交付';
      sessions.value = [];
      return;
    }
    available.value = true;
    sessions.value = Array.isArray(r?.sessions) ? r.sessions : [];
    if (currentId.value && !sessions.value.some((s) => s.id === currentId.value)) {
      currentId.value = '';
    }
  } catch (error) {
    // 404 等表示模块未交付
    sessionError.value = errorText(error, '加载会话失败');
    available.value = false;
  } finally {
    sessionsLoading.value = false;
  }
}

function toolNames(m: any): string[] {
  const arr = Array.isArray(m.tool_calls) ? m.tool_calls : [];
  return arr.map((tc: any) => tc.name || 'tool');
}

async function loadMessages(sessionId: string): Promise<void> {
  messagesLoading.value = true;
  try {
    const r = await api.getAgentMessages(sessionId);
    if (r?.ok === false) {
      messages.value = [];
      message.warning(r.error || '加载消息失败');
      return;
    }
    const msgs = Array.isArray(r?.messages) ? r.messages : [];
    const out: any[] = [];
    // 历史中 tool 结果为独立消息：回填到上一条 assistant 的 tool_calls 上（顺序对应）
    for (const m of msgs) {
      const role = m.role || 'assistant';
      if (role === 'tool') continue;
      if (role !== 'user' && role !== 'assistant') continue;
      const content = String(m.content || '');
      const tools = toolNames(m);
      if (!content.trim() && tools.length === 0) continue;
      out.push({
        role,
        content,
        tools,
        time: m.created_at ? formatDateTime(m.created_at) : '',
      });
    }
    messages.value = out;
  } catch (error) {
    toastError(error, '加载消息失败');
    messages.value = [];
  } finally {
    messagesLoading.value = false;
  }
}

async function selectSession(id: string): Promise<void> {
  if (!id || sending.value) return;
  currentId.value = id;
  pendingConfirm.value = null;
  await loadMessages(id);
}

async function newSession(): Promise<void> {
  if (sending.value) return;
  try {
    const r = await api.createAgentSession('新对话');
    if (r?.ok === false || !r?.session) {
      message.error(r?.error || '创建会话失败');
      return;
    }
    await loadSessions();
    await selectSession(r.session.id);
  } catch (error) {
    toastError(error, '创建会话失败');
  }
}

function removeSession(s: any): void {
  Modal.confirm({
    title: '删除会话',
    content: `确定删除会话「${sessionLabel(s)}」及其全部消息吗？此操作不可撤销。`,
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        const r = await api.deleteAgentSession(String(s.id));
        if (r?.ok === false) {
          message.error(r.error || '删除失败');
          return;
        }
        message.success('会话已删除');
        const wasCurrent = currentId.value === s.id;
        if (wasCurrent) {
          currentId.value = '';
          messages.value = [];
        }
        await loadSessions();
      } catch (error) {
        toastError(error, '删除失败');
      }
    },
  });
}

function appendMessage(role: string, content: string, kind = 'normal', tools: string[] = []): void {
  messages.value.push({
    role,
    content,
    kind,
    tools,
    time: formatDateTime(new Date().toISOString()),
  });
}

function handleResponse(resp: any): void {
  if (!resp) {
    appendMessage('assistant', '服务无响应，请稍后重试。', 'error');
    return;
  }
  const type = resp.type || (resp.ok === false ? 'error' : 'answer');
  const trace = Array.isArray(resp.tool_trace)
    ? resp.tool_trace.map((t: any) => t.name || 'tool')
    : [];
  if (type === 'error' || resp.ok === false) {
    appendMessage('assistant', resp.content || resp.error || '请求失败', 'error', trace);
    return;
  }
  if (type === 'confirm_required') {
    appendMessage('assistant', resp.content || '该操作需要你的确认。', 'confirm', trace);
    pendingConfirm.value = resp.pending_confirm || null;
    confirmOpen.value = !!pendingConfirm.value;
    return;
  }
  if (type === 'rejected') {
    appendMessage('assistant', resp.content || '已取消该操作。', 'system', trace);
    return;
  }
  appendMessage('assistant', resp.content || '（空回复）', 'normal', trace);
}

async function send(): Promise<void> {
  if (sending.value) return;
  const text = input.value.trim();
  if (!text) return;
  if (!currentId.value) {
    await newSession();
    if (!currentId.value) return;
  }
  input.value = '';
  appendMessage('user', text);
  sending.value = true;
  sendingError.value = '';
  try {
    const resp = await api.sendAgentChat({ session_id: currentId.value, message: text });
    handleResponse(resp);
  } catch (error) {
    appendMessage('assistant', `网络错误：${errorText(error, '请求失败')}`, 'error');
  } finally {
    sending.value = false;
    await loadSessions();
  }
}

async function submitConfirm(approved: boolean): Promise<void> {
  const pending = pendingConfirm.value;
  pendingConfirm.value = null;
  confirmOpen.value = false;
  if (!pending || !currentId.value) return;
  confirmBusy.value = true;
  sending.value = true;
  try {
    const resp = await api.confirmAgent({
      session_id: currentId.value,
      tool_call_id: pending.tool_call_id || '',
      approved,
    });
    handleResponse(resp);
  } catch (error) {
    appendMessage('assistant', `网络错误：${errorText(error, '请求失败')}`, 'error');
  } finally {
    confirmBusy.value = false;
    sending.value = false;
    await loadSessions();
  }
}

// ---------------------------------------------------------------------------
// 自治诊断
// ---------------------------------------------------------------------------
async function diagnose(): Promise<void> {
  if (autoBusy.value) return;
  autoBusy.value = true;
  autoStatus.value = '7 个自治 Agent 并行只读诊断中…';
  autoResults.value = [];
  try {
    const r = await api.autonomousDiagnose({
      domains: autoDomain.value ? [autoDomain.value] : [],
      use_llm: autoUseLlm.value,
    });
    if (failBody(r, '诊断失败')) {
      autoStatus.value = '诊断失败';
      return;
    }
    autoRun.value = r?.run || null;
    autoStatus.value = `诊断完成：发现 ${autoSummary().findings_total ?? 0} 项`;
  } catch (error) {
    autoStatus.value = `诊断失败：${errorText(error, '诊断失败')}`;
  } finally {
    autoBusy.value = false;
  }
}

async function execute(dry: boolean, code = ''): Promise<void> {
  if (!autoRun.value || autoBusy.value) return;
  const ids = Object.keys(selectedMap).filter((k) => selectedMap[k]);
  if (ids.length === 0) {
    message.warning('请先勾选要处理的发现');
    return;
  }
  const doIt = async (): Promise<void> => {
    autoBusy.value = true;
    autoStatus.value = dry ? '预演中（不产生副作用）…' : '执行并回验中…';
    try {
      const r = await api.autonomousExecute({
        run_id: autoRun.value!.id,
        finding_ids: ids,
        dry_run: dry,
        approved: !dry,
        verify_code: code,
      });
      const items = Array.isArray(r?.results) ? r.results : [];
      autoResults.value = items;
      if (!dry && items.some((x: any) => x.status === 'verify_code_required')) {
        pendingExec.run_id = autoRun.value!.id;
        pendingExec.finding_ids = ids;
        try {
          const vc = await api.getVerifyCode();
          verifyDisplay.value = vc?.code || '';
        } catch {
          verifyDisplay.value = '';
        }
        verifyInput.value = '';
        verifyOpen.value = true;
        autoStatus.value = '该动作需要高危操作验证码';
        return;
      }
      autoStatus.value = dry ? '预演完成（未执行）' : '执行完成，见回验结果';
    } catch (error) {
      autoStatus.value = `执行失败：${errorText(error, '执行失败')}`;
    } finally {
      autoBusy.value = false;
    }
  };
  if (dry) {
    await doIt();
    return;
  }
  Modal.confirm({
    title: '确认执行修复',
    content: '确认真实执行这些白名单修复动作？执行后会自动回验。平台不自动删除备份、不自动切换主备。',
    okText: '执行',
    cancelText: '取消',
    onOk: doIt,
  });
}

async function submitVerify(): Promise<void> {
  if (verifyBusy.value) return;
  verifyBusy.value = true;
  try {
    const r = await api.autonomousExecute({
      run_id: pendingExec.run_id,
      finding_ids: pendingExec.finding_ids,
      dry_run: false,
      approved: true,
      verify_code: verifyInput.value.trim(),
    });
    autoResults.value = Array.isArray(r?.results) ? r.results : autoResults.value;
    verifyOpen.value = false;
    autoStatus.value = '执行完成，见回验结果';
  } catch (error) {
    toastError(error, '执行失败');
  } finally {
    verifyBusy.value = false;
  }
}

async function runVerify(): Promise<void> {
  if (!autoRun.value || autoBusy.value) return;
  autoBusy.value = true;
  autoStatus.value = '重新诊断并对比上一批次…';
  try {
    const r = await api.autonomousVerify(autoRun.value.id);
    if (failBody(r, '回验失败')) return;
    message.success(
      `回验：已解决 ${(r?.resolved || []).length} 项，仍存在 ${(r?.persist || []).length} 项，新增 ${(r?.new || []).length} 项`,
    );
    autoStatus.value = '回验完成';
  } catch (error) {
    autoStatus.value = `回验失败：${errorText(error, '回验失败')}`;
  } finally {
    autoBusy.value = false;
  }
}

function onFindCheck(id: string, event: any): void {
  selectedMap[id] = !!event?.target?.checked;
}

function resultStatusColor(s: string): string {
  const map: Record<string, string> = {
    executed: 'success',
    dry_run: 'blue',
    failed: 'error',
    needs_confirm: 'warning',
    verify_code_required: 'warning',
    rejected: 'error',
    no_session: 'error',
  };
  return map[s] || 'default';
}

onMounted(async () => {
  await loadSessions();
  if (sessions.value.length > 0) {
    await selectSession(String(sessions.value[0]!.id));
  }
});
</script>

<template>
  <PageContainer
    title="智能助手"
    subtitle="用自然语言直接下达指令：执行备份、查询信息、全量巡检等高风险操作会先请你确认"
  >
    <Alert
      v-if="!available"
      type="warning"
      show-icon
      :message="`AI 助手模块未随本包交付或不可用：${sessionError || '接口 404'}`"
    />
    <template v-else>
      <div class="grid grid-cols-1 gap-3 xl:grid-cols-12">
        <!-- 会话栏 -->
        <Card size="small" class="self-start xl:col-span-3" title="会话">
          <template #extra>
            <div class="flex gap-2">
              <Button :loading="sessionsLoading" @click="loadSessions">刷新</Button>
              <Button type="primary" @click="newSession">新建</Button>
            </div>
          </template>
          <div v-if="sessions.length === 0" class="py-4 text-center text-xs text-gray-500">
            暂无会话，点击「新建」开始
          </div>
          <div v-else class="space-y-1">
            <div
              v-for="s in sessions"
              :key="s.id"
              :class="[
                'flex cursor-pointer items-center justify-between rounded border px-2 py-1 text-xs',
                currentId === s.id
                  ? 'border-primary bg-blue-50 dark:bg-blue-950'
                  : 'border-gray-200 dark:border-gray-700',
              ]"
              @click="selectSession(String(s.id))"
            >
              <div class="min-w-0">
                <div class="truncate font-semibold">{{ sessionLabel(s) }}</div>
                <div class="text-gray-500">
                  {{ formatDateTime(s.created_at) }} · {{ s.message_count ?? 0 }} 条
                </div>
              </div>
              <Button size="small" danger type="link" @click.stop="removeSession(s)">删除</Button>
            </div>
          </div>
          <div class="mt-2 text-xs text-gray-500">共 {{ sessions.length }} 个会话</div>
        </Card>

        <!-- 对话区 -->
        <div class="xl:col-span-9">
          <Card size="small" class="mb-3" title="自治诊断（7 Agent）">
            <template #extra>
              <span class="text-xs text-gray-500">{{ autoStatus }}</span>
            </template>
            <div class="flex flex-wrap items-center gap-2">
              <Select v-model:value="autoDomain" :options="DOMAINS" class="w-48" />
              <label class="flex items-center gap-2 text-xs">
                <Switch v-model:checked="autoUseLlm" size="small" /> 用已配置大模型解释结论
              </label>
              <Button type="primary" :loading="autoBusy" @click="diagnose">开始诊断</Button>
            </div>

            <template v-if="autoRun">
              <div class="mt-3 flex flex-wrap items-center gap-2 text-xs">
                <b>诊断批次 {{ autoRun.id }}</b>
                <span class="text-gray-500">{{ formatDateTime(autoRun.created_at) }}</span>
                <Tag>发现 {{ autoSummary().findings_total ?? 0 }}</Tag>
                <Tag color="error">高危 {{ autoSummary().high ?? 0 }}</Tag>
                <Tag color="warning">中危 {{ autoSummary().medium ?? 0 }}</Tag>
                <Tag color="success">可处理 {{ autoSummary().auto_fixable ?? 0 }}</Tag>
              </div>
              <div class="mt-2 flex flex-wrap gap-1">
                <Tag
                  v-for="a in autoAgents"
                  :key="a.agent"
                  :color="a.status === 'ok' ? 'success' : 'default'"
                  :title="a.error || '诊断完成'"
                >
                  {{ a.agent }}{{ a.status === 'ok' ? ' ✓' : ' 跳过' }}
                </Tag>
              </div>
              <Alert
                class="mt-2"
                type="info"
                :message="`结论（${autoRun.explanation_source === 'llm' ? '已配置大模型解释' : autoRun.explanation_source === 'llm_degraded' ? '模型降级 · 本地规则结论' : '本地规则结论'}）`"
                :description="`${autoRun.explanation || ''}${autoRun.llm_note ? `\n${autoRun.llm_note}` : ''}`"
              />
              <Table
                class="mt-2"
                :columns="findingColumns"
                :data-source="findList()"
                :pagination="false"
                :scroll="findList().length ? { x: 800 } : undefined"
                row-key="id"
                size="small"
              >
                <template #bodyCell="{ column, record }">
                  <template v-if="column.key === 'check'">
                    <Checkbox
                      v-if="record.action"
                      :checked="!!selectedMap[record.id]"
                      @change="onFindCheck(String(record.id), $event)"
                    />
                  </template>
                  <template v-else-if="column.key === 'severity'">
                    <Tag :color="severityColor[record.severity] || 'default'">{{ record.severity }}</Tag>
                  </template>
                  <template v-else-if="column.key === 'finding'">
                    <div class="font-semibold">{{ record.title }}</div>
                    <div class="text-xs text-gray-500">{{ record.detail }}</div>
                  </template>
                  <template v-else-if="column.key === 'action'">
                    <span class="text-xs">
                      {{ record.action ? `可处理：${record.auto_fixable ? '低危自动' : '需确认'}` : `建议：${record.suggestion || '人工复核'}` }}
                    </span>
                  </template>
                </template>
              </Table>
              <div class="mt-2 flex flex-wrap items-center gap-2">
                <Button :loading="autoBusy" @click="execute(true)">预演修复（无副作用）</Button>
                <Button danger :loading="autoBusy" @click="execute(false)">确认执行修复</Button>
                <Button :loading="autoBusy" @click="runVerify">回验（重新诊断对比）</Button>
                <span class="text-xs text-gray-500">
                  默认只预演；高危动作另需操作验证码。平台不自动删除备份、不自动切换主备。
                </span>
              </div>
              <Table
                v-if="autoResults.length"
                class="mt-2"
                :columns="resultColumns"
                :data-source="autoResults"
                :pagination="false"
                :scroll="autoResults.length ? { x: 800 } : undefined"
                row-key="finding_id"
                size="small"
              >
                <template #bodyCell="{ column, record }">
                  <template v-if="column.key === 'status'">
                    <Tag :color="resultStatusColor(record.status)">{{ record.status }}</Tag>
                  </template>
                  <template v-else-if="column.key === 'recheck'">
                    {{ record.recheck?.status || '-' }}
                  </template>
                  <template v-else-if="column.key === 'message'">
                    <span class="text-xs">{{ record.message || record.recheck?.note || record.error || '-' }}</span>
                  </template>
                </template>
              </Table>
            </template>
          </Card>

          <Card size="small" title="对话">
            <template #extra>
              <span class="text-xs text-gray-500">
                {{ currentId ? `会话 ${currentId}` : '未选择会话' }}
              </span>
            </template>
            <div class="max-h-[46vh] min-h-48 space-y-3 overflow-auto rounded border border-gray-200 p-3 dark:border-gray-700">
              <div v-if="messagesLoading" class="py-6 text-center text-xs text-gray-500">
                <Spin size="small" /> 正在加载消息…
              </div>
              <div v-else-if="messages.length === 0" class="py-8 text-center text-sm text-gray-500">
                <div class="mb-1 text-base font-semibold">AI 智能助手</div>
                <div>用自然语言直接下达指令：说「帮我执行 XX 库的备份」即可立即备份并回报真实结果；查询类信息随时可问，全量巡检等高风险操作会先请你确认。</div>
                <div class="mt-2 flex flex-wrap justify-center gap-1 text-xs">
                  <Tag
                    v-for="tip in ['列出所有备份任务', '最近备份有没有失败？', '查询存储用量', '自动诊断一下（7 Agent）']"
                    :key="tip"
                    class="cursor-pointer"
                    @click="input = tip; send()"
                  >
                    {{ tip }}
                  </Tag>
                </div>
              </div>
              <div v-else>
                <div
                  v-for="(m, i) in messages"
                  :key="i"
                  :class="[
                    'mb-3 rounded p-2 text-sm',
                    m.role === 'user'
                      ? 'bg-blue-50 dark:bg-blue-950'
                      : m.kind === 'error'
                        ? 'bg-red-50 dark:bg-red-950'
                        : m.kind === 'confirm'
                          ? 'bg-amber-50 dark:bg-amber-950'
                          : 'bg-gray-50 dark:bg-gray-800',
                  ]"
                >
                  <div class="mb-1 text-xs text-gray-500">
                    {{ m.role === 'user' ? '我' : '助手' }} · {{ m.time }}
                  </div>
                  <div class="whitespace-pre-wrap break-words">{{ m.content }}</div>
                  <div v-if="(m.tools || []).length" class="mt-1 flex flex-wrap gap-1">
                    <Tag v-for="t in m.tools" :key="t">{{ t }}</Tag>
                  </div>
                </div>
                <div v-if="sending" class="text-xs text-gray-500">AI 正在思考…</div>
              </div>
            </div>
            <div class="mt-2 flex items-end gap-2">
              <Textarea
                v-model:value="input"
                :rows="2"
                :disabled="sending"
                placeholder="用自然语言下达指令，例如：帮我执行 bpm1 库的备份 / 最近备份有没有失败（Enter 发送，Shift+Enter 换行）"
                @press-enter="onEnter"
              />
              <Button type="primary" :loading="sending" @click="send">发送</Button>
            </div>
            <div class="mt-1 flex flex-wrap gap-1 text-xs">
              <Tag
                v-for="tip in ['列出所有备份任务', '最近备份有没有失败？', '查询存储用量', '帮我执行 bpm1 库的备份', '帮我跑一次快速巡检']"
                :key="tip"
                class="cursor-pointer"
                @click="input = tip; send()"
              >
                {{ tip }}
              </Tag>
            </div>
          </Card>
        </div>
      </div>

      <Modal
        v-model:open="confirmOpen"
        :confirm-loading="confirmBusy"
        title="确认执行危险操作"
        ok-text="确认执行"
        cancel-text="取消"
        @ok="submitConfirm(true)"
        @cancel="submitConfirm(false)"
      >
        <div class="space-y-2 text-sm">
          <div><span class="text-gray-500">工具：</span>{{ pendingConfirm?.tool_name || '-' }}</div>
          <div>
            <div class="text-gray-500">参数：</div>
            <pre class="mt-1 overflow-auto rounded bg-gray-100 p-2 text-xs dark:bg-gray-800">{{ JSON.stringify(pendingConfirm?.args || {}, null, 2) }}</pre>
          </div>
          <div><span class="text-gray-500">原因：</span>{{ pendingConfirm?.reason || '该操作可能影响生产环境，请确认后继续。' }}</div>
        </div>
      </Modal>

      <Modal
        v-model:open="verifyOpen"
        :confirm-loading="verifyBusy"
        title="高危操作确认"
        ok-text="确认执行"
        cancel-text="取消"
        @ok="submitVerify"
      >
        <p class="mb-2 text-sm text-gray-500">
          该动作需要高危操作验证码（5 分钟内有效）。请输入下方验证码确认执行。
        </p>
        <div class="mb-2 text-center text-2xl font-bold tracking-widest">{{ verifyDisplay || '----' }}</div>
        <Input v-model:value="verifyInput" :maxlength="4" placeholder="输入 4 位验证码" />
      </Modal>
    </template>
  </PageContainer>
</template>
