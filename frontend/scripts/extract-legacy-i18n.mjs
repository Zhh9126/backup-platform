/**
 * 从旧 Flask 前端 static/js/i18n.js 抽取中文→英文词典，生成新 SPA 的离线词典。
 *
 * 旧实现把词条写在若干 `var EN = {...}` / `Object.assign(EN, {...})` 里，
 * 且运行时通过 TreeWalker 对整页文本节点做匹配翻译。新 SPA 复用这份词条，
 * 以在英文模式下尽量覆盖旧页面文案；新增文案可写入 en-extra.json 覆盖/补充。
 *
 * 用法（在 backup-platform/frontend 下）：
 *   node ./scripts/extract-legacy-i18n.mjs
 */
import fs from 'node:fs';
import path from 'node:path';

const here = path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1'));
const frontendRoot = path.resolve(here, '..');
const projectRoot = path.resolve(frontendRoot, '..');
const legacyFile = path.join(projectRoot, 'static', 'js', 'i18n.js');
const outputDir = path.join(frontendRoot, 'apps', 'web-antd', 'src', 'aidbm', 'i18n');
const outputFile = path.join(outputDir, 'legacy-en.json');

const source = fs.readFileSync(legacyFile, 'utf8');

function scanBalanced(text, start, open, close) {
  let depth = 0;
  let quote = null;
  let escaped = false;
  let inLineComment = false;
  let inBlockComment = false;
  for (let i = start; i < text.length; i += 1) {
    const ch = text[i];
    const next = text[i + 1];
    if (inLineComment) {
      if (ch === '\n') inLineComment = false;
      continue;
    }
    if (inBlockComment) {
      if (ch === '*' && next === '/') {
        inBlockComment = false;
        i += 1;
      }
      continue;
    }
    if (quote) {
      if (escaped) {
        escaped = false;
      } else if (ch === '\\') {
        escaped = true;
      } else if (ch === quote) {
        quote = null;
      }
      continue;
    }
    if (ch === '/' && next === '/') {
      inLineComment = true;
      i += 1;
      continue;
    }
    if (ch === '/' && next === '*') {
      inBlockComment = true;
      i += 1;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === '`') {
      quote = ch;
      continue;
    }
    if (ch === open) depth += 1;
    else if (ch === close) {
      depth -= 1;
      if (depth === 0) return text.slice(start, i + 1);
    }
  }
  throw new Error(`无法配对 ${open}${close}（起始偏移 ${start}）`);
}

function evalLiteral(literal) {
  // 只执行静态对象/数组字面量（来自仓库内 i18n.js），不包含函数或外部调用。
  return Function(`"use strict"; return (${literal});`)();
}

const en = {};
let dictionaryBlocks = 0;
const blockRe = /(?:var\s+EN\s*=\s*|Object\.assign\(\s*EN\s*,\s*)\{/g;
let match;
while ((match = blockRe.exec(source))) {
  const braceStart = match.index + match[0].lastIndexOf('{');
  const literal = scanBalanced(source, braceStart, '{', '}');
  const dictionary = evalLiteral(literal);
  Object.assign(en, dictionary);
  dictionaryBlocks += 1;
}

function extractArray(name) {
  const re = new RegExp(`var\\s+${name}\\s*=\\s*\\[`);
  const found = re.exec(source);
  if (!found) return [];
  const start = found.index + found[0].lastIndexOf('[');
  const literal = scanBalanced(source, start, '[', ']');
  return evalLiteral(literal);
}

const patterns = extractArray('PATTERNS').map(([regex, replacement]) => {
  if (!(regex instanceof RegExp)) {
    throw new TypeError(`PATTERNS 条目不是 RegExp: ${String(regex)}`);
  }
  return { source: regex.source, flags: regex.flags, replacement: String(replacement) };
});
const prefixes = extractArray('PREFIXES').map((item) => String(item));

const payload = {
  generated_at: new Date().toISOString(),
  source: 'static/js/i18n.js',
  dictionary_blocks: dictionaryBlocks,
  count: Object.keys(en).length,
  en,
  patterns,
  prefixes,
};

fs.mkdirSync(outputDir, { recursive: true });
fs.writeFileSync(outputFile, `${JSON.stringify(payload)}\n`, 'utf8');
console.log(
  `已生成 ${path.relative(frontendRoot, outputFile)}：${payload.count} 条，` +
    `${patterns.length} 个模式，${prefixes.length} 个前缀；来自 ${dictionaryBlocks} 个字典块。`,
);
