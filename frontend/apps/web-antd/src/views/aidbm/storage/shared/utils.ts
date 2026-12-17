/**
 * storage 域页面共享的小工具：确认框 / 输入框 / 业务错误 / 验证码闸门。
 * 仅依赖本地 Ant Design Vue 与基础工具，不引入远程资源。
 */
import { h, ref } from 'vue';

import { Input, message, Modal } from 'ant-design-vue';

import { verifyApi } from '#/api/aidbm/storage';
import { getApiErrorText, isApiError } from '#/utils/aidbm';

/** 确认对话框（替代旧页 confirm()）。 */
export function confirmAction(options: {
  content?: string;
  danger?: boolean;
  okText?: string;
  title: string;
}): Promise<boolean> {
  return new Promise((resolve) => {
    let settled = false;
    const settle = (value: boolean) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    Modal.confirm({
      cancelText: '取消',
      content: options.content,
      okButtonProps: options.danger ? { danger: true } : undefined,
      okText: options.okText ?? '确定',
      onCancel: () => settle(false),
      onOk: () => settle(true),
      title: options.title,
    });
  });
}

/** 文本输入对话框（替代旧页 prompt()）。返回 null 表示取消。 */
export function promptAction(options: {
  content?: string;
  initialValue?: string;
  placeholder?: string;
  required?: boolean;
  title: string;
}): Promise<null | string> {
  return new Promise((resolve) => {
    const value = ref(options.initialValue ?? '');
    let settled = false;
    const settle = (v: null | string) => {
      if (settled) return;
      settled = true;
      resolve(v);
    };
    Modal.confirm({
      cancelText: '取消',
      content: () =>
        h('div', [
          options.content
            ? h('div', { class: 'mb-2 text-sm text-gray-500' }, options.content)
            : null,
          h(Input, {
            'onUpdate:value': (v: any) => {
              value.value = String(v ?? '');
            },
            placeholder: options.placeholder,
            value: value.value,
          }),
        ]),
      okText: '确定',
      onCancel: () => settle(null),
      onOk: () => {
        const text = value.value.trim();
        if (options.required && !text) {
          message.warning('请填写内容');
          return Promise.reject(new Error('required'));
        }
        settle(text);
        return undefined;
      },
      title: options.title,
    });
  });
}

/** 处理 HTTP 200 的业务失败 body（旧端点 {error}/{success:false}）；返回 true 表示失败。 */
export function handleBusinessError(body: any, fallback = '操作失败'): boolean {
  if (isApiError(body)) {
    message.error(getApiErrorText(body, fallback));
    return true;
  }
  return false;
}

/**
 * 高危操作验证码闸门（等价旧 app.js verifyGate）：
 * 操作先不带验证码执行；若后端返回 403 + verify_code_required，
 * 取 /api/verify-code 展示给用户输入，再带 verify_code 重试。
 */
export async function withVerifyCode<T>(
  action: (code?: string) => Promise<T>,
): Promise<T> {
  try {
    return await action();
  } catch (error: any) {
    const data = error?.response?.data;
    if (!(data && data.verify_code_required)) throw error;
  }
  let code = '';
  try {
    const vc: any = await verifyApi.code();
    code = vc?.code ?? '';
  } catch (error: any) {
    throw new Error(`获取操作验证码失败：${error?.message ?? '请求失败'}`);
  }
  const entered = await promptAction({
    content: `该操作影响备份产物或恢复目标，请输入下方验证码确认执行（5 分钟内有效）。验证码：${code}`,
    placeholder: '输入 4 位验证码',
    required: true,
    title: '高危操作确认',
  });
  if (!entered) throw new Error('已取消操作（未输入验证码）');
  return action(entered);
}

/** 仅保留数组（兼容响应 helper 的兜底）。 */
export function toArray<T = any>(value: any): T[] {
  return Array.isArray(value) ? (value as T[]) : [];
}

/** CSV 逗号 / 换行文本解析。 */
export function splitByLines(value: string): string[] {
  return String(value ?? '')
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function splitByComma(value: string): string[] {
  return String(value ?? '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}
