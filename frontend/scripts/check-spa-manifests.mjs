#!/usr/bin/env node
/**
 * AIDBM SPA 清单覆盖检查。
 *
 * 对照 backup-platform/core/menu_access.py 的 CATALOG（菜单真源）与 app.py 的页面路由，
 * 检查 apps/web-antd/src/aidbm/manifests/clusters/*.ts 的覆盖情况与组件文件是否存在。
 *
 * 覆盖口径：
 *  - 57 个菜单叶子 → manifest 的 menuId 映射（component 指向 views/aidbm/**）
 *  - 隐藏别名页（/screen、/sql-export、/test-records 等）→ manifest 中 menuId:null 的项
 *  - 固定 302 别名（/vdb、/remote-pull、/cdc、/rt-timeline、/db-adapters、/restore）
 *    由 src/aidbm/menus.ts 的 SHARED_REDIRECTS 内置，无需清单声明（与下方 SHARED_REDIRECTS 对齐）
 *  - / → /dashboard、/restore → /restore/db
 *
 * 用法：
 *   pnpm check:manifests          # 默认：缺少映射仅告警（开发期方便）
 *   pnpm check:manifests:strict   # 严格：任何缺失都导致非 0 退出（集成/验收用）
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import ts from 'typescript';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, '..');
const repoRoot = path.resolve(frontendRoot, '..');
const appRoot = path.join(frontendRoot, 'apps', 'web-antd');
const viewsRoot = path.join(appRoot, 'src', 'views');
const manifestsDir = path.join(appRoot, 'src', 'aidbm', 'manifests', 'clusters');
const catalogFile = path.join(repoRoot, 'core', 'menu_access.py');
const appFile = path.join(repoRoot, 'app.py');
const strict = process.argv.includes('--strict');

/** 与 src/aidbm/menus.ts 的 SHARED_REDIRECTS 保持一致（共享层内置的 302 别名） */
const SHARED_REDIRECTS = {
  '/cdc': '/realtime?tab=cdc',
  '/db-adapters': '/tasks?tab=dbtypes',
  '/remote-pull': '/dr-link?tab=remote-pull',
  '/restore': '/restore/db',
  '/rt-timeline': '/realtime?tab=rt',
  '/vdb': '/clone',
};

/** 各域清单唯一归属（多余/错误的 menuId 直接判错） */
const DOMAIN_OWNERSHIP = {
  backup: {
    aliases: ['/screen'],
    menus: [
      'dashboard', 'hosts', 'tasks', 'file_backup', 'object_storage',
      'os_backup', 'vm', 'container', 'ai_backup', 'rag_backup',
    ],
  },
  dr: {
    aliases: [],
    menus: [
      'migration', 'file_migrate', 'sync', 'clone', 'dr', 'dr_link',
      'dr_switch', 'dr_inspection', 'drills', 'runbook', 'reports',
      'inspection', 'monitor',
    ],
  },
  ops: {
    aliases: ['/sql-export'],
    menus: [
      'agent', 'operations', 'alert', 'datamining', 'settings',
      'ransomware', 'integration', 'agentless', 'plugins', 'users', 'logs',
    ],
  },
  recovery: {
    aliases: ['/test-records'],
    menus: [
      'restore_db', 'restore_file', 'restore_obj', 'restore_vm',
      'restore_os', 'restore_ai', 'restore_netdev', 'restore_verify',
      'scan_fs', 'data_compare', 'restore_records', 'records', 'deploy',
    ],
  },
  storage: {
    aliases: [],
    menus: [
      'storage_media', 'storage', 'tape', 'protection', 'realtime',
      'file_sync', 'win_protect', 'volume_cdp', 'synology', 'netdev',
    ],
  },
};

const errors = [];
const warnings = [];

function readCatalog() {
  if (!fs.existsSync(catalogFile)) {
    warnings.push(`未找到菜单真源 ${catalogFile}，跳过菜单覆盖检查`);
    return [];
  }
  const text = fs.readFileSync(catalogFile, 'utf8');
  const start = text.indexOf('CATALOG = [');
  const end = text.indexOf('\n]', start);
  const block = text.slice(start, end === -1 ? undefined : end);
  const rows = [];
  const re = /\{'id':\s*'([^']+)',\s*'name':\s*'([^']*)',[^}]*?'path':\s*(None|'[^']*')([^}]*)\}/g;
  let m;
  while ((m = re.exec(block))) {
    const rest = m[4];
    const parent = /'parent':\s*'([^']+)'/.exec(rest)?.[1] ?? null;
    const section = /'section':\s*'([^']*)'/.exec(rest)?.[1] ?? '';
    rows.push({
      id: m[1],
      name: m[2],
      path: m[3] === 'None' ? null : m[3].slice(1, -1),
      parent,
      section,
    });
  }
  return rows;
}

/** 旧 Flask 页面路由（从 app.py 的 @app.route 提取；排除鉴权/品牌/SPA 自身）。 */
function readPageRoutes() {
  if (!fs.existsSync(appFile)) return [];
  const text = fs.readFileSync(appFile, 'utf8');
  const paths = new Set();
  const re = /@app\.route\(\s*["']([^"']+)["']/g;
  let m;
  while ((m = re.exec(text))) {
    const p = m[1];
    if (p.startsWith('/ui') || p.startsWith('/api')) continue;
    if (['/login', '/logout', '/health'].includes(p)) continue;
    if (p.startsWith('/brand/')) continue;
    if (p.includes('<')) continue;
    paths.add(p);
  }
  return [...paths];
}

function normalizeMenuPath(p) {
  if (!p) return null;
  if (p === '/') return '/dashboard';
  const restore = /^\/restore\?cat=([a-z0-9_]+)$/.exec(p);
  if (restore) return `/restore/${restore[1]}`;
  return p;
}

/** app.py 页面路径 → SPA 路径（/ → /dashboard、/restore → /restore/db）。 */
function normalizePageRoute(p) {
  if (p === '/') return '/dashboard';
  if (p === '/restore') return '/restore/db';
  return p;
}

function unwrap(node) {
  let n = node;
  while (
    n &&
    (ts.isParenthesizedExpression(n) ||
      ts.isAsExpression(n) ||
      ts.isSatisfiesExpression(n) ||
      ts.isTypeAssertionExpression(n))
  ) {
    n = n.expression;
  }
  return n;
}

function propName(prop) {
  if (!ts.isPropertyAssignment(prop)) return null;
  if (ts.isIdentifier(prop.name) || ts.isStringLiteral(prop.name)) {
    return prop.name.text;
  }
  return null;
}

function literalValue(node) {
  const n = unwrap(node);
  if (!n) return undefined;
  if (n.kind === ts.SyntaxKind.NullKeyword) return null;
  if (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n)) return n.text;
  return undefined;
}

function parseManifest(file) {
  const sourceText = fs.readFileSync(file, 'utf8');
  const sf = ts.createSourceFile(file, sourceText, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  const entries = [];
  let foundDefault = false;
  // 支持 `const xxx: AidbmManifestEntry[] = [...]; export default xxx;`
  const arrayVars = new Map();
  for (const stmt of sf.statements) {
    if (!ts.isVariableStatement(stmt)) continue;
    for (const decl of stmt.declarationList.declarations) {
      if (!ts.isIdentifier(decl.name) || !decl.initializer) continue;
      const init = unwrap(decl.initializer);
      if (init && ts.isArrayLiteralExpression(init)) {
        arrayVars.set(decl.name.text, init);
      }
    }
  }

  function visit(node) {
    if (ts.isExportAssignment(node) && !node.isExportEquals) {
      const expr = unwrap(node.expression);
      const arrayExpr =
        expr && ts.isIdentifier(expr) ? arrayVars.get(expr.text) : expr;
      if (arrayExpr && ts.isArrayLiteralExpression(arrayExpr)) {
        foundDefault = true;
        for (const el of arrayExpr.elements) {
          const obj = unwrap(el);
          if (!obj || !ts.isObjectLiteralExpression(obj)) continue;
          const entry = {
            component: undefined,
            file,
            menuId: undefined,
            path: undefined,
            redirect: undefined,
          };
          for (const prop of obj.properties) {
            const name = propName(prop);
            if (!name) continue;
            if (['menuId', 'path', 'component', 'redirect'].includes(name)) {
              entry[name] = literalValue(prop.initializer);
            }
          }
          entries.push(entry);
        }
      }
    }
    ts.forEachChild(node, visit);
  }
  visit(sf);
  if (!foundDefault) {
    errors.push(`${path.relative(frontendRoot, file)}: 未找到默认导出的数组（export default [...]）`);
  }
  return entries;
}

const catalog = readCatalog();
const leafMenus = catalog.filter((m) => m.path);
const normalizedById = new Map(leafMenus.map((m) => [m.id, normalizeMenuPath(m.path)]));

const allEntries = [];
if (fs.existsSync(manifestsDir)) {
  const files = fs
    .readdirSync(manifestsDir)
    .filter((f) => f.endsWith('.ts') && !f.startsWith('_') && !f.endsWith('.d.ts'))
    .sort();
  for (const f of files) {
    allEntries.push(...parseManifest(path.join(manifestsDir, f)));
  }
}

const byMenuId = new Map();
const hiddenByPath = new Map();
const routePaths = new Map();

for (const entry of allEntries) {
  const where = path.relative(frontendRoot, entry.file);
  const label = entry.menuId ? `menuId=${entry.menuId}` : `alias path=${entry.path}`;
  const domain = path.basename(entry.file, '.ts');
  const ownership = DOMAIN_OWNERSHIP[domain];
  if (ownership) {
    if (typeof entry.menuId === 'string' && !ownership.menus.includes(entry.menuId)) {
    errors.push(`${where}: menuId ${entry.menuId} 不属于 ${domain} 域（按唯一归属校验）`);
    }
    if (entry.menuId === null && !ownership.aliases.includes(entry.path)) {
      errors.push(`${where}: 隐藏别名 ${entry.path} 未登记在 ${domain} 域（允许：${ownership.aliases.join(', ') || '无'}）`);
    }
  }
  const isRedirect = typeof entry.redirect === 'string' && entry.redirect.length > 0;
  const hasComponent = typeof entry.component === 'string' && entry.component.length > 0;

  if (!isRedirect) {
    if (!hasComponent || !entry.component.startsWith('/')) {
      errors.push(`${where} [${label}]: component 必须是以 '/' 开头的视图路径（如 /aidbm/backup/tasks/index），或提供 redirect`);
      continue;
    }
    if (!entry.component.startsWith('/aidbm/') && !entry.component.startsWith('/_core/')) {
      errors.push(`${where} [${label}]: component 必须位于 /aidbm/ 下: ${entry.component}`);
    }
    const viewFile = path.join(viewsRoot, `${entry.component.replace(/^\//, '')}.vue`);
    if (!fs.existsSync(viewFile)) {
      errors.push(`${where} [${label}]: 组件文件不存在: views${entry.component}.vue`);
    }
  }

  if (entry.menuId === null) {
    if (typeof entry.path !== 'string' || !entry.path.startsWith('/') || entry.path.includes('?')) {
      errors.push(`${where} [${label}]: 隐藏别名必须提供不带查询串的绝对 path`);
      continue;
    }
    if (hiddenByPath.has(entry.path)) {
      errors.push(`${where}: 隐藏别名 path 重复: ${entry.path}`);
    }
    if (Object.hasOwn(SHARED_REDIRECTS, entry.path)) {
      errors.push(`${where}: 隐藏别名 ${entry.path} 已由共享层内置（SHARED_REDIRECTS），无需在清单重复声明`);
    }
    hiddenByPath.set(entry.path, entry);
    if (routePaths.has(entry.path)) {
      errors.push(`${where}: 路由 path 与菜单路由冲突: ${entry.path}`);
    }
    routePaths.set(entry.path, label);
    continue;
  }
  if (typeof entry.menuId === 'string') {
    if (byMenuId.has(entry.menuId)) {
      errors.push(`${where}: menuId 重复: ${entry.menuId}（另见 ${path.relative(frontendRoot, byMenuId.get(entry.menuId).file)}）`);
    }
    byMenuId.set(entry.menuId, entry);
    if (!normalizedById.has(entry.menuId)) {
      warnings.push(`${where}: menuId 不在菜单真源中: ${entry.menuId}`);
    } else {
      const expected = normalizedById.get(entry.menuId);
      if (entry.path !== expected) {
        warnings.push(
          `${where} [menuId=${entry.menuId}]: manifest.path=${entry.path} 与菜单真源归一化路径 ${expected} 不一致（路由路径以菜单真源为准）`,
        );
      }
      if (routePaths.has(expected)) {
        errors.push(`${where}: 路由 path 重复: ${expected}`);
      }
      routePaths.set(expected, label);
    }
  } else if (entry.menuId === undefined) {
    errors.push(`${where} [${label}]: 缺少 menuId（隐藏别名请显式写 menuId: null）`);
  }
}

const missingMenus = leafMenus.filter((m) => !byMenuId.has(m.id));

// ---- 旧页面路由覆盖（菜单叶子 + 隐藏别名 + 共享重定向） ----
const coveredPaths = new Set([...routePaths.keys(), ...Object.keys(SHARED_REDIRECTS)]);
const pageRoutes = readPageRoutes();
const missingPages = [];
for (const p of pageRoutes) {
  const expected = normalizePageRoute(p);
  if (!coveredPaths.has(expected)) missingPages.push(`${p} → ${expected}`);
}

const lines = [];
lines.push('=== AIDBM SPA 清单覆盖检查 ===');
lines.push(`菜单真源: core/menu_access.py（菜单叶子 ${leafMenus.length} 个）`);
lines.push(
  `清单文件: ${fs.existsSync(manifestsDir) ? fs.readdirSync(manifestsDir).filter((f) => f.endsWith('.ts')).length : 0} 个，条目 ${allEntries.length} 个（菜单映射 ${byMenuId.size}，隐藏别名 ${hiddenByPath.size}）`,
);
lines.push(`旧页面路由: app.py ${pageRoutes.length} 个（含共享重定向 ${Object.keys(SHARED_REDIRECTS).length} 个）`);
if (missingMenus.length > 0) {
  lines.push('');
  lines.push(`未覆盖的菜单叶子 (${missingMenus.length}):`);
  for (const m of missingMenus) {
    lines.push(`  - ${m.id}  ${m.section} / ${m.name}  -> ${normalizeMenuPath(m.path)}`);
  }
}
if (missingPages.length > 0) {
  lines.push('');
  lines.push(`未覆盖的旧页面路由 (${missingPages.length}):`);
  for (const p of missingPages) lines.push(`  - ${p}`);
}
const unusedManifests = allEntries.filter((e) => typeof e.menuId === 'string' && !normalizedById.has(e.menuId));
if (unusedManifests.length > 0) {
  lines.push('');
  lines.push(`清单中不在菜单真源的 menuId (${unusedManifests.length}):`);
  for (const e of unusedManifests) lines.push(`  - ${e.menuId} (${path.relative(frontendRoot, e.file)})`);
}
if (warnings.length > 0) {
  lines.push('');
  lines.push(`告警 (${warnings.length}):`);
  for (const w of warnings) lines.push(`  ! ${w}`);
}
if (errors.length > 0) {
  lines.push('');
  lines.push(`错误 (${errors.length}):`);
  for (const e of errors) lines.push(`  x ${e}`);
}
lines.push('');
const hasMissing = missingMenus.length > 0 || missingPages.length > 0;
const failed = errors.length > 0 || (strict && hasMissing);
lines.push(
  failed
    ? '结果: 未通过'
    : `结果: 通过${hasMissing ? `（仍有 菜单 ${missingMenus.length} / 页面 ${missingPages.length} 未覆盖，严格模式会失败）` : '（全覆盖）'}`,
);
console.log(lines.join('\n'));
process.exit(failed ? 1 : 0);
