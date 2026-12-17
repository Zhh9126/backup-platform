/**
 * 轮询辅助（自动清理定时器、避免请求重叠）。
 *
 * 用法：
 *   const { data, loading, error, start, stop, refresh } = usePolling(
 *     () => requestClient.get('/tasks'),
 *     { interval: 5000, stopWhen: (rows) => asList(rows).every((t) => t.status !== 'running') },
 *   );
 *   // 组件卸载时自动 stop；手动停止调用 stop()
 */
import type { Ref } from 'vue';

import { onUnmounted, ref, unref } from 'vue';

export interface UsePollingOptions<T = any> {
  /** 是否在挂载后自动开始，默认 true */
  enabled?: boolean | Ref<boolean>;
  /** 首次是否立即请求，默认 true */
  immediate?: boolean;
  /** 轮询间隔（毫秒），默认 5000 */
  interval?: number;
  /** 每次拿到数据后的回调 */
  onData?: (data: T) => void;
  /** 请求异常回调（不影响继续轮询，除非 throwOnError） */
  onError?: (error: unknown) => void;
  /** 返回 true 时自动停止轮询 */
  stopWhen?: (data: T) => boolean;
  /** 请求抛错时是否停止轮询，默认 false */
  stopOnError?: boolean;
}

export function usePolling<T = any>(
  fetcher: () => Promise<T> | T,
  options: UsePollingOptions<T> = {},
) {
  const {
    enabled = true,
    immediate = true,
    interval = 5000,
    onData,
    onError,
    stopWhen,
    stopOnError = false,
  } = options;

  const data = ref<T | undefined>(undefined) as Ref<T | undefined>;
  const loading = ref(false);
  const error = ref<unknown>(null);
  const running = ref(false);

  let timer: ReturnType<typeof setTimeout> | null = null;
  let inFlight = false;
  let stopped = false;
  let started = false;

  function clearTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }

  async function tick() {
    if (stopped || inFlight) return;
    inFlight = true;
    loading.value = true;
    try {
      const result = await fetcher();
      data.value = result;
      error.value = null;
      onData?.(result);
      if (stopWhen?.(result)) {
        stop();
        return;
      }
    } catch (err) {
      error.value = err;
      onError?.(err);
      if (stopOnError) {
        stop();
        return;
      }
    } finally {
      loading.value = false;
      inFlight = false;
    }
    if (!stopped) {
      clearTimer();
      timer = setTimeout(() => {
        void tick();
      }, interval);
    }
  }

  function start() {
    if (started) return;
    started = true;
    stopped = false;
    if (immediate) {
      void tick();
    } else {
      clearTimer();
      timer = setTimeout(() => {
        void tick();
      }, interval);
    }
  }

  function stop() {
    stopped = true;
    started = false;
    clearTimer();
  }

  /** 立即请求一次（不改变轮询的启动/停止状态）。 */
  async function refresh(): Promise<T | undefined> {
    if (inFlight) return undefined;
    inFlight = true;
    loading.value = true;
    try {
      const result = await fetcher();
      data.value = result;
      error.value = null;
      onData?.(result);
      return result;
    } catch (err) {
      error.value = err;
      onError?.(err);
      return undefined;
    } finally {
      loading.value = false;
      inFlight = false;
    }
  }

  if (unref(enabled)) start();
  onUnmounted(() => stop());

  return { data, error, loading, refresh, running, start, stop };
}

/** 简单延时（毫秒），用于重试/退避。 */
export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
