#!/usr/bin/env node
/**
 * AIDBM SPA 产物落盘脚本。
 *
 * 用法：pnpm build:spa  （= pnpm build:antd + node ./scripts/copy-spa.mjs）
 * 作用：清理 backup-platform/static/spa，然后把 apps/web-antd/dist 完整拷贝过去。
 * 只处理构建产物目录，不触碰 static 下任何旧前端资源。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, '..');
const source = path.join(frontendRoot, 'apps', 'web-antd', 'dist');
const target = path.resolve(frontendRoot, '..', 'static', 'spa');

if (!fs.existsSync(path.join(source, 'index.html'))) {
  console.error(`[copy-spa] 未找到构建产物: ${source}/index.html，请先执行 pnpm build:antd`);
  process.exit(1);
}

// 安全护栏：只允许写入 backup-platform/static/spa
const expectedTarget = path.resolve(frontendRoot, '..', 'static', 'spa');
if (target !== expectedTarget) {
  console.error(`[copy-spa] 目标目录异常: ${target}`);
  process.exit(1);
}

fs.rmSync(target, { recursive: true, force: true });
fs.mkdirSync(target, { recursive: true });
fs.cpSync(source, target, { recursive: true });

function summarize(dir) {
  let files = 0;
  let bytes = 0;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      const sub = summarize(full);
      files += sub.files;
      bytes += sub.bytes;
    } else {
      files += 1;
      bytes += fs.statSync(full).size;
    }
  }
  return { files, bytes };
}

const { files, bytes } = summarize(target);
console.log(`[copy-spa] 已拷贝 ${files} 个文件 (${(bytes / 1024 / 1024).toFixed(2)} MB) -> ${target}`);
console.log('[copy-spa] 访问入口: http://127.0.0.1:8090/ui/ （Flask 自动托管 static/spa）');
