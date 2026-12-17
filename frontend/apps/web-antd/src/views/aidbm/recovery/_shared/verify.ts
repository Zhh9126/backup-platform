/**
 * 高危操作验证码闸 / 文本输入提示（等价旧 app.js 的 verifyGate + prompt）。
 */
import { h } from 'vue';

import { Modal } from 'ant-design-vue';

import { getVerifyCode } from '#/api/aidbm/recovery';

/** 弹出一个单行文本输入框，返回输入值；取消返回 null。 */
export function promptText(options: {
  description?: string;
  placeholder?: string;
  title: string;
}): Promise<null | string> {
  return new Promise((resolve) => {
    let value = '';
    let settled = false;
    const finish = (result: null | string) => {
      if (settled) return;
      settled = true;
      resolve(result);
    };
    Modal.confirm({
      cancelText: '取消',
      content: h('div', [
        options.description
          ? h('p', { class: 'mb-2 text-sm' }, options.description)
          : null,
        h('input', {
          class: 'ant-input',
          onInput: (event: Event) => {
            value = (event.target as HTMLInputElement).value;
          },
          placeholder: options.placeholder || '',
          style: 'width:100%',
        }),
      ]),
      okText: '确认',
      onCancel: () => finish(null),
      onOk: () => {
        finish(value);
      },
      title: options.title,
    });
  });
}

function promptVerifyCode(code: string): Promise<null | string> {
  return new Promise((resolve) => {
    let value = '';
    let settled = false;
    const finish = (result: null | string) => {
      if (settled) return;
      settled = true;
      resolve(result);
    };
    Modal.confirm({
      cancelText: '取消',
      content: h('div', [
        h(
          'p',
          { class: 'mb-2 text-sm text-muted-foreground' },
          '该操作影响备份产物或恢复目标，请输入下方验证码确认执行。验证码 5 分钟内有效。',
        ),
        h(
          'div',
          {
            class: 'mb-3 text-center font-mono text-2xl font-bold tracking-[8px] text-primary',
          },
          code,
        ),
        h('input', {
          class: 'ant-input text-center',
          maxlength: 4,
          onInput: (event: Event) => {
            value = (event.target as HTMLInputElement).value;
          },
          placeholder: '输入 4 位验证码',
          style: 'width:100%',
        }),
      ]),
      okText: '确认执行',
      onCancel: () => finish(null),
      onOk: () => {
        finish(value.trim());
      },
      title: '高危操作确认',
    });
  });
}

/**
 * 执行一个写操作；若服务端返回 403 + verify_code_required，
 * 则 GET /api/verify-code 展示验证码、要求输入后携带 verify_code 重试一次。
 *
 * 调用方传入的 action 应使用 `skipErrorMessage: true` 关闭请求层自动 toast，
 * 由调用方在 catch 中统一提示（也可在 cancel 时得到「已取消操作」错误）。
 */
export async function runWithVerifyCode<T = any>(
  action: (code?: string) => Promise<T>,
): Promise<T> {
  try {
    return await action();
  } catch (error: any) {
    const status = error?.response?.status;
    const data = error?.response?.data;
    if (status === 403 && data?.verify_code_required) {
      const issued = await getVerifyCode();
      const code = await promptVerifyCode(String(issued?.code || ''));
      if (!code) throw new Error('已取消操作（未输入验证码）');
      return await action(code);
    }
    throw error;
  }
}
