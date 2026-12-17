/**
 * AIDBM 自研页面文案的多语言层。
 *
 * Vben 自带 vue-i18n 负责框架外壳；AIDBM 的 65 个业务页面仍使用中文源文案。
 * 为避免把数百个页面逐条改成 $t()，这里采用与旧 Flask 前端一致的思路：
 * 复用旧 static/js/i18n.js 抽取出的中文→英文词典，在英文模式下对渲染后的
 * 文本节点、placeholder/title 做匹配翻译，并用 MutationObserver 覆盖动态内容。
 * 切换语言后会整页重载，因此不需要反向恢复中文 DOM。
 */
import legacyRaw from './legacy-en.json?raw';
import extraRaw from './en-extra.json?raw';
import extraPatternsRaw from './en-extra-patterns.json?raw';

interface LegacyDictionary {
  en: Record<string, string>;
  patterns: Array<{ flags: string; replacement: string; source: string }>;
  prefixes: string[];
}

const legacy = JSON.parse(legacyRaw) as LegacyDictionary;
const extra = JSON.parse(extraRaw) as Record<string, string>;

const dictionary: Record<string, string> = {
  ...legacy.en,
  ...extra,
};

const extraPatterns = JSON.parse(extraPatternsRaw) as Array<{
  flags: string;
  replacement: string;
  source: string;
}>;
const patterns = [...(legacy.patterns ?? []), ...extraPatterns].map((item) => ({
  regex: new RegExp(item.source, item.flags),
  replacement: item.replacement,
}));
const prefixes = legacy.prefixes ?? [];

const CJK_RE = /[\u4e00-\u9fff]/;
const SKIP_TAGS = new Set([
  'CODE',
  'NOSCRIPT',
  'PRE',
  'SCRIPT',
  'STYLE',
  'TEMPLATE',
  'TEXTAREA',
]);

function hasOwn(obj: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

function lookup(input: string): null | string {
  if (!input) return null;
  if (hasOwn(dictionary, input)) return dictionary[input] ?? null;

  // Ant Design 会给两字中文按钮自动插空格（如「刷 新」「导 入」），
  // 校验时先去掉汉字之间的空格再查词。
  const compact = input.replace(/(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])/g, '');
  if (compact !== input) {
    if (hasOwn(dictionary, compact)) return dictionary[compact] ?? null;
    const compactNested = lookup(compact);
    if (compactNested !== null && compactNested !== compact) return compactNested;
  }

  // 表单项必填标记：「业务系统 *」→ 查「业务系统」
  const star = /^(.*?)\s*\*+$/.exec(input);
  if (star && star[1] && star[1] !== input) {
    const base = star[1].trim();
    if (hasOwn(dictionary, base)) return `${dictionary[base]} *`;
    const nested = lookup(base);
    if (nested !== null && nested !== base) return `${nested} *`;
  }

  // 「体检 · 调度触发」这类点号拼接标签：只有全部分段能翻译才翻译，避免半中半英
  if (input.includes(' · ')) {
    const parts = input.split(' · ');
    const translated = parts.map((part) => {
      const key = part.trim();
      return hasOwn(dictionary, key) ? dictionary[key] : null;
    });
    if (translated.length > 1 && translated.every((part) => part !== null)) {
      return translated.join(' · ');
    }
  }

  for (const { regex, replacement } of patterns) {
    const match = regex.exec(input);
    if (match) {
      return replacement.replace(/\$(\d)/g, (_, digit: string) => {
        return match[Number(digit)] ?? '';
      });
    }
  }

  for (const prefix of prefixes) {
    if (input.startsWith(prefix)) {
      const rest = input.slice(prefix.length);
      const translatedPrefix = hasOwn(dictionary, prefix)
        ? dictionary[prefix]
        : prefix;
      return `${translatedPrefix}${rest}`;
    }
  }

  return null;
}

/** 供菜单/标题等非 DOM 场景直接调用：无匹配时原样返回。 */
export function translateAidbmText(input: null | string | undefined): string {
  if (input === null || input === undefined) return '';
  const text = String(input);
  return lookup(text) ?? text;
}

/** 英文模式下兼容直接拼在标题后的名称。 */
export function translateAidbmTitle(title: string): string {
  return title
    .split(' - ')
    .map((part) => translateAidbmText(part))
    .join(' - ');
}

export function isAidbmEnglishLocale(locale?: string): boolean {
  return (locale || '').toLowerCase().startsWith('en');
}

function isSkipped(element: Element): boolean {
  if (SKIP_TAGS.has(element.tagName)) return true;
  if (element.closest('.no-i18n, [data-no-i18n]')) return true;
  return false;
}

function replaceFirst(source: string, from: string, to: string): string {
  const index = source.indexOf(from);
  if (index < 0) return source;
  return `${source.slice(0, index)}${to}${source.slice(index + from.length)}`;
}

function translateTextNode(node: Node): void {
  if (node.nodeType !== Node.TEXT_NODE) return;
  const raw = node.nodeValue;
  if (!raw || !CJK_RE.test(raw)) return;
  const parent = node.parentElement;
  if (!parent || isSkipped(parent)) return;
  const text = raw.trim();
  if (!text) return;
  const translated = lookup(text);
  if (translated === null || translated === text) return;
  node.nodeValue = replaceFirst(raw, text, translated);
}

function translateAttributes(element: Element): void {
  if (element.nodeType !== Node.ELEMENT_NODE) return;
  // 只跳过显式标注不翻译的子树；textarea 的正文不翻译，但它的 placeholder 需要翻译。
  if (element.closest('.no-i18n, [data-no-i18n]')) return;
  for (const name of ['aria-label', 'placeholder', 'title']) {
    const value = element.getAttribute(name);
    if (!value || !CJK_RE.test(value)) continue;
    const translated = lookup(value.trim());
    if (translated === null || translated === value.trim()) continue;
    element.setAttribute(name, replaceFirst(value, value.trim(), translated));
  }
}

function walk(root: Node): void {
  if (root.nodeType === Node.TEXT_NODE) {
    translateTextNode(root);
    return;
  }
  if (!(root instanceof Element) && root !== document.documentElement) return;
  if (root instanceof Element && isSkipped(root)) return;

  const walker = document.createTreeWalker(
    root,
    NodeFilter.SHOW_TEXT,
    {
      acceptNode(node) {
        const parent = node.parentElement;
        if (!parent || isSkipped(parent)) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      },
    },
  );
  let node = walker.nextNode();
  while (node) {
    translateTextNode(node);
    node = walker.nextNode();
  }

  if (root instanceof Element) {
    const attributeOwners = [
      root,
      ...root.querySelectorAll('input[placeholder],textarea[placeholder],[title],[aria-label]'),
    ];
    for (const element of attributeOwners) translateAttributes(element);
  }
}

/** 对指定子树执行一次翻译（英文模式）。 */
export function applyAidbmTranslation(root: Node = document.body): void {
  walk(root);
}

let observer: MutationObserver | null = null;
let flushTimer: null | number = null;
let pendingNodes: Node[] = [];
let pendingAttributes: Element[] = [];

function flush(): void {
  flushTimer = null;
  const nodes = pendingNodes;
  const elements = pendingAttributes;
  pendingNodes = [];
  pendingAttributes = [];
  for (const node of elements) translateAttributes(node);
  for (const node of nodes) {
    if (node.nodeType === Node.TEXT_NODE) translateTextNode(node);
    else if (node.nodeType === Node.ELEMENT_NODE) walk(node);
  }
}

function queueNode(node: Node): void {
  pendingNodes.push(node);
  if (flushTimer === null) flushTimer = window.setTimeout(flush, 60);
}

/** 启动英文 DOM 翻译；只在英文模式下调用。重复调用是幂等的。 */
export function startAidbmTranslation(): void {
  if (observer) return;
  applyAidbmTranslation(document.body);
  observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      if (mutation.type === 'characterData') {
        queueNode(mutation.target);
      } else if (mutation.type === 'attributes') {
        pendingAttributes.push(mutation.target as Element);
        if (flushTimer === null) flushTimer = window.setTimeout(flush, 60);
      } else {
        for (const node of mutation.addedNodes) queueNode(node);
        for (const node of mutation.removedNodes) {
          // 无需处理删除；新增节点会在 addedNodes 中出现
          void node;
        }
      }
    }
  });
  observer.observe(document.body, {
    attributes: true,
    attributeFilter: ['aria-label', 'placeholder', 'title'],
    characterData: true,
    childList: true,
    subtree: true,
  });
}

/** 停止翻译（目前仅用于 HMR/测试，正常语言切换走整页重载）。 */
export function stopAidbmTranslation(): void {
  observer?.disconnect();
  observer = null;
  if (flushTimer !== null) {
    window.clearTimeout(flushTimer);
    flushTimer = null;
  }
  pendingNodes = [];
  pendingAttributes = [];
}
