/**
 * AIDBM 通用格式化辅助（时间 / 时长 / 字节 / 百分比）。
 * 页面只读展示统一走这里，避免各页重复实现与格式不一致。
 */

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

/**
 * 把后端时间值格式化为 YYYY-MM-DD HH:mm:ss。
 * 兼容：Unix 秒（10 位）、Unix 毫秒（13 位）、ISO 字符串、'YYYY-MM-DD HH:mm:ss' 字符串。
 * 空值返回 fallback（默认 '-'）。
 */
export function formatDateTime(value: any, fallback = '-'): string {
  if (value === null || value === undefined || value === '') return fallback;
  if (typeof value === 'number' && Number.isFinite(value)) {
    const ms = value < 1e12 ? value * 1000 : value;
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return fallback;
    return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
  }
  const str = String(value).trim();
  if (!str) return fallback;
  // 纯数字字符串（时间戳）
  if (/^\d{10}$/.test(str) || /^\d{13}$/.test(str)) {
    return formatDateTime(Number(str), fallback);
  }
  // ISO 字符串：2026-12-17T15:32:17.123Z / 2026-12-17T15:32:17+08:00
  if (/^\d{4}-\d{2}-\d{2}T/.test(str)) {
    const d = new Date(str);
    if (!Number.isNaN(d.getTime())) {
      return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }
    return str.replace('T', ' ').replace(/\.\d+/, '').replace(/([+-]\d{2}:?\d{2}|Z)$/, '').slice(0, 19);
  }
  // 已是 YYYY-MM-DD HH:mm:ss 或相近格式：裁剪到秒
  return str.replace('T', ' ').slice(0, 19);
}

/** 仅日期 YYYY-MM-DD。 */
export function formatDate(value: any, fallback = '-'): string {
  const full = formatDateTime(value, '');
  return full ? full.slice(0, 10) : fallback;
}

/**
 * 时长（秒）→ 人类可读：'1天2小时3分4秒'。
 * 传入毫秒请自行 /1000；空值/非法值返回 fallback。
 */
export function formatDuration(seconds: any, fallback = '-'): string {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n < 0) return fallback;
  let rest = Math.floor(n);
  if (rest === 0) return '0秒';
  const days = Math.floor(rest / 86400);
  rest %= 86400;
  const hours = Math.floor(rest / 3600);
  rest %= 3600;
  const minutes = Math.floor(rest / 60);
  const secs = rest % 60;
  const parts: string[] = [];
  if (days) parts.push(`${days}天`);
  if (hours) parts.push(`${hours}小时`);
  if (minutes) parts.push(`${minutes}分`);
  if (secs || parts.length === 0) parts.push(`${secs}秒`);
  return parts.join('');
}

/** 字节数 → B/KB/MB/GB/TB/PB。 */
export function formatBytes(bytes: any, digits = 2, fallback = '-'): string {
  const n = Number(bytes);
  if (bytes === null || bytes === undefined || bytes === '' || !Number.isFinite(n)) return fallback;
  if (n === 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  const sign = n < 0 ? '-' : '';
  let value = Math.abs(n);
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  const text = idx === 0 ? String(Math.round(value)) : value.toFixed(digits).replace(/\.?0+$/, '');
  return `${sign}${text} ${units[idx]}`;
}

/** 0~1 或 0~100 的进度值 → 'xx%'。 */
export function formatPercent(value: any, digits = 0, fallback = '-'): string {
  const n = Number(value);
  if (value === null || value === undefined || value === '' || !Number.isFinite(n)) return fallback;
  const pct = n <= 1 ? n * 100 : n;
  return `${pct.toFixed(digits)}%`;
}

/** 转义 HTML（仅用于必须使用 v-html 的场景；一般模板插值已自动转义）。 */
export function escapeHtml(value: any): string {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}
