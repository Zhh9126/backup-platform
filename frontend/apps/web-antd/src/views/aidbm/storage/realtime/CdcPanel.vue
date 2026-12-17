<script lang="ts" setup>
/**
 * CDC 行级变更面板（旧 /realtime 页面下半部分）：捕获流管理 + 事件查看 + 回放/回滚。
 */
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue';

import {
  Alert,
  Button,
  Input,
  message,
  Modal,
  Pagination,
  Select,
  SelectOption,
  Tag,
} from 'ant-design-vue';

import { cdcApi } from '#/api/aidbm/storage';
import {
  getApiErrorText,
  getErrorMessage,
  isApiError,
} from '#/utils/aidbm';

import { confirmAction } from '../shared/utils';

defineOptions({ name: 'AidbmRealtimeCdcPanel' });

const PAGE_SIZE = 10;

const capsText = ref('正在检测平台侧 CDC 客户端能力…');
const capsError = ref(false);
const streams = ref<any[]>([]);
const streamsLoading = ref(false);
const streamsPage = ref(1);
const curStream = ref<null | { id: number | string; name: string }>(null);
const events = ref<any[]>([]);
const eventsLoading = ref(false);
const eventsPage = ref(1);
const filterOp = ref('');
const filterTable = ref('');
const busyStream = ref('');

const replayForm = reactive({
  applyHost: '',
  applyMode: false,
  applyPort: '',
  applyPwd: '',
  applyTdb: '',
  applyTtype: 'mysql',
  applyTuser: '',
  mode: 'undo',
  since: '',
  until: '',
});
const sqlText = ref('');
const sqlShow = ref(false);
const replayBusy = ref(false);

const newOpen = ref(false);
const creating = ref(false);
const probeMsg = ref('');
const probeChecks = ref<Array<{ item: string; message: string; ok: boolean }>>([]);
const newForm = reactive({
  db: '',
  host: '',
  name: '',
  password: '',
  port: '',
  purpose: 'cdp',
  refId: '',
  tables: '',
  type: 'mysql',
  user: '',
});

const pagedStreams = computed(() =>
  streams.value.slice((streamsPage.value - 1) * PAGE_SIZE, streamsPage.value * PAGE_SIZE),
);
const pagedEvents = computed(() =>
  events.value.slice((eventsPage.value - 1) * PAGE_SIZE, eventsPage.value * PAGE_SIZE),
);
const needRef = computed(
  () => newForm.type === 'oracle' || newForm.type === 'dameng',
);

function streamStatus(s: string, alive?: boolean): { color: string; label: string } {
  if (s === 'running' && alive === false) return { color: 'default', label: '已停止(进程丢失)' };
  return {
    color: s === 'running' ? 'processing' : s === 'error' ? 'error' : 'default',
    label: s === 'running' ? '运行中' : s === 'error' ? '异常' : s === 'stopped' ? '已停止' : s || '-',
  };
}

function jsonCell(obj: any): string {
  if (!obj || typeof obj !== 'object' || !Object.keys(obj).length) return '-';
  return Object.keys(obj)
    .map((k) => `${k}=${obj[k] === null ? 'NULL' : String(obj[k])}`)
    .join('；');
}

function opColor(op: string): string {
  if (op === 'INSERT') return 'success';
  if (op === 'UPDATE') return 'processing';
  if (op === 'DELETE') return 'error';
  return 'default';
}

async function loadCaps() {
  try {
    const r: any = await cdcApi.capabilities();
    capsText.value =
      `平台侧客户端：mysqlbinlog ${r?.mysqlbinlog ? '可用' : '缺失'} · pg_recvlogical ${r?.pg_recvlogical ? '可用' : '缺失'} · 支持类型：${(r?.supported || []).join('/')}`;
    capsError.value = false;
  } catch (error) {
    capsText.value = `能力检测失败: ${getErrorMessage(error)}`;
    capsError.value = true;
  }
}

async function loadStreams() {
  streamsLoading.value = true;
  try {
    const r: any = await cdcApi.streams();
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '加载失败'));
      streams.value = [];
    } else {
      streams.value = Array.isArray(r) ? r : Array.isArray(r?.items) ? r.items : [];
    }
    if (!streams.value.length) curStream.value = null;
  } finally {
    streamsLoading.value = false;
  }
}

async function act(id: number | string, op: 'start' | 'stop') {
  busyStream.value = `${id}-${op}`;
  try {
    const r: any = await cdcApi[op](id);
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '操作失败'));
    } else {
      message.success(r?.message || '操作完成');
    }
    await loadStreams();
  } catch {
    /* 请求层已提示 */
  } finally {
    busyStream.value = '';
  }
}

async function removeStream(row: any) {
  const ok = await confirmAction({
    content: '删除后不可恢复。',
    danger: true,
    title: '删除该捕获流及其全部事件？',
  });
  if (!ok) return;
  try {
    await cdcApi.remove(row.id);
    message.success('已删除');
    if (curStream.value && String(curStream.value.id) === String(row.id)) {
      curStream.value = null;
      events.value = [];
    }
    await loadStreams();
  } catch {
    /* 请求层已提示 */
  }
}

async function loadEvents() {
  const cur = curStream.value;
  if (!cur) {
    message.warning('请先选择一个捕获流');
    return;
  }
  eventsLoading.value = true;
  try {
    const qs = `limit=100&op=${encodeURIComponent(filterOp.value)}&table=${encodeURIComponent(filterTable.value)}`;
    const r: any = await cdcApi.events(cur.id, qs);
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '事件加载失败'));
      events.value = [];
    } else {
      events.value = Array.isArray(r?.events) ? r.events : [];
    }
    eventsPage.value = 1;
  } catch {
    /* 请求层已提示 */
  } finally {
    eventsLoading.value = false;
  }
}

function selectStream(row: any) {
  curStream.value = { id: row.id, name: row.name || '' };
  void loadEvents();
}

async function doReplay(apply: boolean) {
  const cur = curStream.value;
  if (!cur) {
    message.warning('请先选择一个捕获流');
    return;
  }
  const body: Record<string, any> = {
    apply,
    mode: replayForm.mode,
    since: replayForm.since,
    until: replayForm.until,
  };
  if (apply) {
    const host = replayForm.applyHost.trim();
    if (!host) {
      message.error('应用前请填写目标主机');
      return;
    }
    body.target = {
      db_name: replayForm.applyTdb.trim(),
      db_type: replayForm.applyTtype,
      host,
      password: replayForm.applyPwd,
      port: Number.parseInt(replayForm.applyPort || '0', 10),
      username: replayForm.applyTuser.trim(),
    };
    body.schema_name = replayForm.applyTdb.trim();
    const ok = await confirmAction({
      content: '该操作会真实写入数据。',
      danger: true,
      title: `确认将 ${replayForm.mode} 变更应用到目标库？`,
    });
    if (!ok) return;
  }
  replayBusy.value = true;
  try {
    const r: any = await cdcApi.replay(cur.id, body);
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '失败'));
      return;
    }
    sqlShow.value = true;
    const sqls: string[] = Array.isArray(r?.sqls) ? r.sqls : [];
    sqlText.value = `${sqls.join(';\n')}${sqls.length ? ';' : ''}`;
    if (apply) {
      if (r?.ok) message.success(`已应用 ${r?.applied ?? 0} 条`);
      else message.error(`应用失败: ${(r?.errors || []).join('; ')}`);
    } else {
      message.success(`已生成 ${r?.sql_count ?? 0} 条 SQL（基于 ${r?.events ?? 0} 个事件）`);
    }
  } catch {
    /* 请求层已提示 */
  } finally {
    replayBusy.value = false;
  }
}

function syncRefField() {
  if (needRef.value && !newForm.port) {
    newForm.port = newForm.type === 'oracle' ? '1521' : '5236';
  }
}

function openNew() {
  newForm.name = '';
  newForm.type = 'mysql';
  newForm.purpose = 'cdp';
  newForm.host = '';
  newForm.port = '';
  newForm.db = '';
  newForm.user = '';
  newForm.password = '';
  newForm.tables = '';
  newForm.refId = '';
  probeMsg.value = '';
  probeChecks.value = [];
  newOpen.value = true;
}

function probe() {
  probeMsg.value = '检查中…';
  probeChecks.value = [];
  cdcApi
    .probe({
      db_name: newForm.db.trim(),
      db_type: newForm.type,
      host: newForm.host.trim(),
      password: newForm.password,
      port: Number.parseInt(newForm.port || '0', 10),
      ref_id: Number.parseInt(newForm.refId || '0', 10) || 0,
      username: newForm.user.trim(),
    })
    .then((r: any) => {
      if (isApiError(r)) {
        probeMsg.value = getApiErrorText(r, '检查失败');
        return;
      }
      probeMsg.value = r?.message || '';
      probeChecks.value = Array.isArray(r?.checks) ? r.checks : [];
    })
    .catch((error) => {
      probeMsg.value = `检查失败: ${getErrorMessage(error)}`;
    });
}

async function createStream() {
  const body = {
    db_name: newForm.db.trim(),
    db_type: newForm.type,
    host: newForm.host.trim(),
    include_tables: newForm.tables.trim(),
    name: newForm.name.trim(),
    password: newForm.password,
    port: Number.parseInt(newForm.port || '0', 10),
    purpose: newForm.purpose,
    ref_id: Number.parseInt(newForm.refId || '0', 10) || 0,
    username: newForm.user.trim(),
  };
  if (!body.name || !body.host) {
    message.error('名称与主机必填');
    return;
  }
  if ((body.db_type === 'oracle' || body.db_type === 'dameng') && !body.ref_id) {
    message.error('Oracle/达梦需填写「实时备份任务 ID」：行级事件来自该任务的 LogMiner 段');
    return;
  }
  creating.value = true;
  try {
    const r: any = await cdcApi.create(body);
    if (isApiError(r)) {
      message.error(getApiErrorText(r, '创建失败'));
      return;
    }
    message.success('创建成功，正在启动…');
    try {
      const started: any = await cdcApi.start(r.id);
      message.success(started?.ok ? '已启动' : `启动失败: ${started?.message || ''}`);
    } catch {
      /* 启动失败已由请求层提示 */
    }
    newOpen.value = false;
    await loadStreams();
  } catch {
    /* 请求层已提示 */
  } finally {
    creating.value = false;
  }
}

let pollTimer: ReturnType<typeof setInterval> | null = null;

onMounted(() => {
  void loadCaps();
  void loadStreams();
  pollTimer = setInterval(() => {
    if (document.hidden) return;
    void loadStreams();
  }, 10_000);
});

onUnmounted(() => {
  if (pollTimer) clearInterval(pollTimer);
});
</script>

<template>
  <div>
    <div class="mb-3 flex flex-wrap items-start justify-between gap-2">
      <div>
        <div class="mb-1 text-base font-medium">变更明细与回滚</div>
        <div class="text-xs text-gray-500">
          这里看到的是与上方同一份日志解析出的行级变更（INSERT/UPDATE/DELETE + 前后镜像 + 位点），
          可按时段生成回滚或重放 SQL。数据库源库零安装，密码不落命令行。
        </div>
      </div>
      <Button @click="openNew">开启行级解析</Button>
    </div>

    <Alert
      :message="capsText"
      :type="capsError ? 'warning' : 'info'"
      class="mb-3"
      show-icon
    />

    <!-- 捕获流 -->
    <div class="mb-4 rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex items-center justify-between">
        <div class="font-medium">捕获流</div>
        <Button :loading="streamsLoading" @click="loadStreams">刷新</Button>
      </div>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-3">名称</th>
              <th class="py-1 pr-3">类型</th>
              <th class="py-1 pr-3">源库</th>
              <th class="py-1 pr-3">库</th>
              <th class="py-1 pr-3">状态</th>
              <th class="py-1 pr-3 text-right">事件数</th>
              <th class="py-1 pr-3">最近事件</th>
              <th class="py-1 pr-3">位点</th>
              <th class="py-1 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="streamsLoading">
              <td class="py-4 text-center text-gray-400" colspan="9">加载中…</td>
            </tr>
            <tr v-else-if="!streams.length">
              <td class="py-4 text-center text-gray-400" colspan="9">暂无捕获流</td>
            </tr>
            <tr v-for="r in pagedStreams" :key="r.id" class="border-t border-gray-100 dark:border-gray-800">
              <td class="py-2 pr-3">
                <b>{{ r.name }}</b>
                <div class="text-xs text-gray-500">{{ r.id }} · {{ r.purpose || 'cdp' }}</div>
              </td>
              <td class="py-2 pr-3">{{ r.db_type }}</td>
              <td class="py-2 pr-3 text-xs">{{ r.host }}:{{ r.port || '' }}</td>
              <td class="py-2 pr-3">{{ r.db_name || '-' }}</td>
              <td class="py-2 pr-3">
                <Tag
                  :color="streamStatus(r.status, r.alive).color"
                  :title="r.last_error || ''"
                >
                  {{ streamStatus(r.status, r.alive).label }}
                </Tag>
                <div v-if="r.last_error" class="max-w-40 truncate text-xs text-red-600" :title="r.last_error">
                  {{ String(r.last_error).slice(0, 40) }}
                </div>
              </td>
              <td class="py-2 pr-3 text-right">{{ r.events_total || 0 }}</td>
              <td class="py-2 pr-3 text-xs">{{ r.last_event_at || '-' }}</td>
              <td class="max-w-40 truncate py-2 pr-3 text-xs text-gray-500">
                {{ JSON.stringify(r.position || {}) }}
              </td>
              <td class="whitespace-nowrap py-2 text-right">
                <Button
                  v-if="r.status === 'running'"
                  :loading="busyStream === `${r.id}-stop`"
                  class="mr-1"
                  size="small"
                  @click="act(r.id, 'stop')"
                >
                  停止
                </Button>
                <Button
                  v-else
                  :loading="busyStream === `${r.id}-start`"
                  class="mr-1"
                  size="small"
                  @click="act(r.id, 'start')"
                >
                  启动
                </Button>
                <Button class="mr-1" size="small" @click="selectStream(r)">事件</Button>
                <Button danger size="small" @click="removeStream(r)">删除</Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="streams.length > PAGE_SIZE" class="mt-2 flex justify-end">
        <Pagination
          v-model:current="streamsPage"
          :page-size="PAGE_SIZE"
          :show-size-changer="false"
          :total="streams.length"
          size="small"
        />
      </div>
    </div>

    <!-- 事件 + 回放 -->
    <div class="rounded-lg border border-gray-200 p-3 dark:border-gray-700">
      <div class="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div class="font-medium">
          变更事件
          <span class="ml-1 text-xs font-normal text-gray-500">
            {{ curStream ? `— ${curStream.name}` : '' }}
          </span>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Select v-model:value="filterOp" class="w-32">
            <SelectOption value="">全部操作</SelectOption>
            <SelectOption value="INSERT">INSERT</SelectOption>
            <SelectOption value="UPDATE">UPDATE</SelectOption>
            <SelectOption value="DELETE">DELETE</SelectOption>
          </Select>
          <Input v-model:value="filterTable" class="w-36" placeholder="表名过滤" />
          <Button :loading="eventsLoading" @click="loadEvents">查询</Button>
        </div>
      </div>
      <div class="overflow-x-auto">
        <table class="w-full text-sm">
          <thead>
            <tr class="text-left text-gray-500">
              <th class="py-1 pr-3">时间</th>
              <th class="py-1 pr-3">操作</th>
              <th class="py-1 pr-3">表</th>
              <th class="py-1 pr-3">主键</th>
              <th class="py-1 pr-3">前镜像</th>
              <th class="py-1 pr-3">后镜像</th>
              <th class="py-1 pr-3">位点</th>
            </tr>
          </thead>
          <tbody>
            <tr v-if="eventsLoading">
              <td class="py-4 text-center text-gray-400" colspan="7">加载中…</td>
            </tr>
            <tr v-else-if="!events.length">
              <td class="py-4 text-center text-gray-400" colspan="7">
                暂无事件（确认流已启动且在源库执行了写操作）
              </td>
            </tr>
            <tr v-for="(e, i) in pagedEvents" :key="i" class="border-t border-gray-100 dark:border-gray-800">
              <td class="whitespace-nowrap py-2 pr-3 text-xs">{{ e.event_time || '' }}</td>
              <td class="py-2 pr-3"><Tag :color="opColor(e.op)">{{ e.op }}</Tag></td>
              <td class="py-2 pr-3 text-xs">{{ e.table_name || '' }}</td>
              <td class="max-w-40 py-2 pr-3 text-xs break-all">{{ jsonCell(e.pk) }}</td>
              <td class="max-w-48 py-2 pr-3 text-xs break-all">
                {{ jsonCell(e.before) }}
                <Tag v-if="e.before_partial" color="warning">部分</Tag>
              </td>
              <td class="max-w-48 py-2 pr-3 text-xs break-all">{{ jsonCell(e.after) }}</td>
              <td class="max-w-32 truncate py-2 pr-3 text-xs text-gray-500">{{ e.position || '' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-if="events.length > PAGE_SIZE" class="mt-2 flex justify-end">
        <Pagination
          v-model:current="eventsPage"
          :page-size="PAGE_SIZE"
          :show-size-changer="false"
          :total="events.length"
          size="small"
        />
      </div>

      <div class="mt-4 border-t pt-3">
        <div class="grid grid-cols-1 gap-3 md:grid-cols-4">
          <div>
            <div class="mb-1 text-xs">模式</div>
            <Select v-model:value="replayForm.mode" class="w-full">
              <SelectOption value="undo">撤销（回滚到选区前）</SelectOption>
              <SelectOption value="redo">重放（重新执行变更）</SelectOption>
            </Select>
          </div>
          <div>
            <div class="mb-1 text-xs">起始时间</div>
            <Input v-model:value="replayForm.since" placeholder="留空=最早" />
          </div>
          <div>
            <div class="mb-1 text-xs">结束时间</div>
            <Input v-model:value="replayForm.until" placeholder="留空=最新" />
          </div>
          <div class="flex flex-wrap items-end gap-2">
            <Button :loading="replayBusy" @click="doReplay(false)">生成 SQL</Button>
            <Button :loading="replayBusy" danger @click="doReplay(true)">
              应用到目标库
            </Button>
          </div>
        </div>
        <div class="mt-2 grid grid-cols-1 gap-3 md:grid-cols-6">
          <div>
            <div class="mb-1 text-xs">目标类型</div>
            <Select v-model:value="replayForm.applyTtype" class="w-full">
              <SelectOption value="mysql">MySQL</SelectOption>
              <SelectOption value="mariadb">MariaDB</SelectOption>
              <SelectOption value="postgresql">PostgreSQL</SelectOption>
            </Select>
          </div>
          <div>
            <div class="mb-1 text-xs">目标主机</div>
            <Input v-model:value="replayForm.applyHost" placeholder="应用时必填" />
          </div>
          <div>
            <div class="mb-1 text-xs">端口</div>
            <Input v-model:value="replayForm.applyPort" placeholder="3306" />
          </div>
          <div>
            <div class="mb-1 text-xs">用户</div>
            <Input v-model:value="replayForm.applyTuser" placeholder="root" />
          </div>
          <div>
            <div class="mb-1 text-xs">密码</div>
            <Input v-model:value="replayForm.applyPwd" type="password" />
          </div>
          <div>
            <div class="mb-1 text-xs">目标库名</div>
            <Input v-model:value="replayForm.applyTdb" placeholder="回放写入的库" />
          </div>
        </div>
        <div class="mt-2 text-xs text-gray-500">
          撤销：按事件逆序生成反向 SQL（误删/误改回滚，直接作用于源库即可）；重放：把变更重做到目标库（需目标库已存在同名表结构）。SQL 生成后可先人工核对再应用。
        </div>
        <pre
          v-if="sqlShow"
          class="mt-2 max-h-64 overflow-auto rounded border border-gray-200 bg-gray-50 p-2 text-xs whitespace-pre-wrap dark:border-gray-700 dark:bg-gray-800"
        >{{ sqlText }}</pre>
      </div>
    </div>

    <!-- 新建流弹窗 -->
    <Modal
      v-model:open="newOpen"
      :confirm-loading="creating"
      ok-text="创建并启动"
      cancel-text="取消"
      title="新建 CDC 捕获流"
      width="760px"
      @ok="createStream"
    >
      <div class="grid grid-cols-1 gap-3 md:grid-cols-3">
        <div class="md:col-span-2">
          <div class="mb-1 text-sm">名称</div>
          <Input v-model:value="newForm.name" placeholder="如：订单库 CDP" />
        </div>
        <div>
          <div class="mb-1 text-sm">数据库类型</div>
          <Select v-model:value="newForm.type" class="w-full" @change="syncRefField">
            <SelectOption value="mysql">MySQL</SelectOption>
            <SelectOption value="mariadb">MariaDB</SelectOption>
            <SelectOption value="postgresql">PostgreSQL</SelectOption>
            <SelectOption value="oracle">Oracle（段消费）</SelectOption>
            <SelectOption value="dameng">达梦（段消费）</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">用途</div>
          <Select v-model:value="newForm.purpose" class="w-full">
            <SelectOption value="cdp">实时备份（CDP）</SelectOption>
            <SelectOption value="migration">增量迁移</SelectOption>
            <SelectOption value="sync">实时同步</SelectOption>
          </Select>
        </div>
        <div>
          <div class="mb-1 text-sm">主机</div>
          <Input v-model:value="newForm.host" placeholder="192.168.x.x 或 127.0.0.1" />
        </div>
        <div>
          <div class="mb-1 text-sm">端口</div>
          <Input v-model:value="newForm.port" placeholder="3306" />
        </div>
        <div>
          <div class="mb-1 text-sm">库名</div>
          <Input v-model:value="newForm.db" />
        </div>
        <div>
          <div class="mb-1 text-sm">用户名</div>
          <Input v-model:value="newForm.user" placeholder="root" />
        </div>
        <div>
          <div class="mb-1 text-sm">密码</div>
          <Input v-model:value="newForm.password" type="password" />
        </div>
        <div>
          <div class="mb-1 text-sm">表过滤（逗号分隔，可空）</div>
          <Input v-model:value="newForm.tables" placeholder="只捕获这些表" />
        </div>
        <div v-if="needRef">
          <div class="mb-1 text-sm">实时备份任务 ID（Oracle/达梦必填）</div>
          <Input v-model:value="newForm.refId" placeholder="如 49" />
          <div class="text-xs text-gray-500">
            这两个库的行级事件直接消费该任务已封存的 LogMiner 段，不另连数据库。
          </div>
        </div>
      </div>
      <div class="mt-3 flex items-center gap-2">
        <Button @click="probe">CDC 能力预检查</Button>
        <span class="text-xs text-gray-500">{{ probeMsg }}</span>
      </div>
      <div class="mt-2 text-xs">
        <div
          v-for="(c, i) in probeChecks"
          :key="i"
          :class="c.ok ? 'text-green-600' : 'text-red-600'"
        >
          {{ c.ok ? '✔' : '✘' }} {{ c.item }}：{{ c.message }}
        </div>
      </div>
    </Modal>
  </div>
</template>
