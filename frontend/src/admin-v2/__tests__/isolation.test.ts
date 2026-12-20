/**
 * §0.3「旧 admin 不受污染」可执行隔离门禁（S0 建立，CI 每个 PR 跑）。
 *
 * 四个方向：
 * 1. `admin-v2/**` 不得 import 旧 admin / market / layout（`@/pages/admin`、
 *    `@/components/admin`、`@/components/market`、`@/components/layout`）。
 * 2. 反向：S5 切换前，旧 admin 上下文（`pages/admin/**`、`components/admin/**`、
 *    `pages/AgentMemoryTopicPage.tsx`）不得出现 `admin-v2`（文本 + 解析后路径双查）。
 * 3. §0.3 允许清单：`src/` 下除 `src/admin-v2/**` 外，只有 `src/App.tsx` 与
 *    `src/lib/admin-api.ts` 允许引用 `src/admin-v2`；`App.tsx` 必须仍是挂载点。
 *    （`docs/**` 不在 src 内，不参与 import 扫描。）
 * 4. 扫描器自检：静态/动态/require/export/import type 与相对路径都能命中，
 *    字符串里的假 import 不误报——防止扫描器「失效后门禁永远绿」。
 *
 * 不改旧测试、不动 `scripts/lint-*`；新增只在 `admin-v2/**` 内。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative, resolve, sep } from "node:path";
import {
  collectImportSpecifiers,
  findAdminV2Mentions,
  isUnder,
  resolveImportToFrontendPath,
  type ImportRef,
} from "./helpers/isolation-scan.ts";

/** `frontend/src`：本文件位于 `src/admin-v2/__tests__/`。 */
const SRC_ROOT = resolve(import.meta.dirname, "../..");
/** `frontend`：路径统一换成相对它（`src/…`）。 */
const FRONTEND_ROOT = resolve(import.meta.dirname, "../../..");

/** admin-v2 禁止依赖的旧目录（frontend 根相对）。 */
const FORBIDDEN_FROM_ADMIN_V2 = [
  "src/pages/admin",
  "src/components/admin",
  "src/components/market",
  "src/components/layout",
] as const;

/** 反向扫描的旧 admin 上下文（相对 src）。 */
const OLD_ADMIN_TARGETS = [
  "pages/admin",
  "components/admin",
  "pages/AgentMemoryTopicPage.tsx",
] as const;

/** §0.3 允许引用 `src/admin-v2` 的共享文件（`docs/**` 不参与 src import 扫描）。 */
const ADMIN_V2_IMPORT_ALLOWLIST = new Set(["src/App.tsx", "src/lib/admin-api.ts"]);

function isSourceFile(path: string): boolean {
  return path.endsWith(".ts") || path.endsWith(".tsx");
}

/** 递归列出文件（目标可为文件或目录；排序保证报错稳定）。 */
function listFiles(root: string, predicate: (path: string) => boolean): string[] {
  if (!existsSync(root)) return [];
  if (statSync(root).isFile()) return predicate(root) ? [root] : [];
  const out: string[] = [];
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    const full = join(root, entry.name);
    if (entry.isDirectory()) out.push(...listFiles(full, predicate));
    else if (entry.isFile() && predicate(full)) out.push(full);
  }
  return out.sort();
}

function toFrontendPath(absPath: string): string {
  return relative(FRONTEND_ROOT, absPath).split(sep).join("/");
}

interface ScannedImport extends ImportRef {
  /** 引用方（frontend 根相对 posix）。 */
  readonly file: string;
  /** 解析后的目标（frontend 根相对 posix；裸包名为 null）。 */
  readonly resolved: string | null;
}

function scanImports(absPath: string): ScannedImport[] {
  const file = toFrontendPath(absPath);
  const source = readFileSync(absPath, "utf8");
  return collectImportSpecifiers(source, file).map((ref) => ({
    ...ref,
    file,
    resolved: resolveImportToFrontendPath(ref.specifier, file),
  }));
}

function formatRef(ref: ScannedImport): string {
  return `${ref.file}:${ref.line} ${ref.kind} "${ref.specifier}"${
    ref.resolved ? ` → ${ref.resolved}` : ""
  }`;
}

test("admin-v2/** 不 import 旧 admin / market / layout", () => {
  const files = listFiles(join(SRC_ROOT, "admin-v2"), isSourceFile);
  assert.ok(files.length > 0, "未找到 admin-v2 源文件，检查扫描根路径");

  const violations: string[] = [];
  let importCount = 0;
  for (const abs of files) {
    for (const ref of scanImports(abs)) {
      importCount += 1;
      if (ref.resolved && FORBIDDEN_FROM_ADMIN_V2.some((dir) => isUnder(ref.resolved!, dir))) {
        violations.push(formatRef(ref));
      }
    }
  }
  // 防止 AST 解析失效：扫描器至少读到 admin-v2 自身的相对/@/ 引用。
  assert.ok(importCount > 0, "扫描器没读到任何 import，检查 TS 解析或路径转换");
  assert.deepEqual(
    violations,
    [],
    `admin-v2 不得反向依赖旧 admin（§7.1）：\n${violations.join("\n")}`,
  );
});

test("旧 admin 上下文与 AgentMemoryTopicPage 在 S5 切换前不得出现 admin-v2", () => {
  const files = OLD_ADMIN_TARGETS.flatMap((target) =>
    listFiles(join(SRC_ROOT, target), isSourceFile),
  );
  assert.ok(files.length > 0, "未找到旧 admin 源文件，检查扫描根路径");
  const memoryPage = toFrontendPath(join(SRC_ROOT, "pages/AgentMemoryTopicPage.tsx"));
  assert.ok(files.includes(join(SRC_ROOT, "pages/AgentMemoryTopicPage.tsx")), "AgentMemoryTopicPage.tsx 缺失");

  const violations: string[] = [];
  for (const abs of files) {
    const file = toFrontendPath(abs);
    const source = readFileSync(abs, "utf8");
    for (const mention of findAdminV2Mentions(source)) {
      violations.push(`${file}:${mention.line} 出现 admin-v2：${mention.text}`);
    }
    for (const ref of collectImportSpecifiers(source, file)) {
      const resolved = resolveImportToFrontendPath(ref.specifier, file);
      if (resolved && isUnder(resolved, "src/admin-v2")) {
        violations.push(
          formatRef({ ...ref, file, resolved }),
        );
      }
    }
  }
  assert.deepEqual(
    violations,
    [],
    `旧 admin 在 S5 前不得引用 admin-v2（${memoryPage} 共用页除外也要等切换 PR）：\n${violations.join("\n")}`,
  );
});

test("§0.3 允许清单：admin-v2 之外仅 App.tsx / lib/admin-api.ts 可引用它", () => {
  const files = listFiles(SRC_ROOT, isSourceFile).filter(
    (abs) => !isUnder(toFrontendPath(abs), "src/admin-v2"),
  );
  assert.ok(files.length > 0, "未找到 admin-v2 之外的源文件");

  const importers = new Map<string, ScannedImport[]>();
  for (const abs of files) {
    for (const ref of scanImports(abs)) {
      if (ref.resolved && isUnder(ref.resolved, "src/admin-v2")) {
        const list = importers.get(ref.file) ?? [];
        list.push(ref);
        importers.set(ref.file, list);
      }
    }
  }

  const disallowed = [...importers.keys()].filter(
    (file) => !ADMIN_V2_IMPORT_ALLOWLIST.has(file),
  );
  assert.deepEqual(
    disallowed,
    [],
    `以下文件不在 §0.3 允许清单内却引用了 admin-v2：\n${disallowed
      .map((file) => (importers.get(file) ?? []).map(formatRef).join("\n"))
      .join("\n")}`,
  );

  const appRefs = importers.get("src/App.tsx") ?? [];
  assert.ok(appRefs.length > 0, "App.tsx 应保留 /admin-v2/* 懒加载挂载点");
  assert.ok(
    appRefs.some((ref) => ref.resolved === "src/admin-v2/App"),
    `App.tsx 应引用 src/admin-v2/App，实际：${appRefs.map(formatRef).join("; ")}`,
  );
});

test("隔离扫描器自检：静态/动态/require/export/type 与相对路径命中，字符串不误报", () => {
  const source = [
    'import { a } from "@/pages/admin/AdminAccountsPage";',
    'import "@/components/admin/legacy";',
    'export { b } from "../../components/market/QuoteTable";',
    'const c = await import("@/components/layout/AdminFrame");',
    'const d = require("../../pages/admin/legacy-util");',
    'import type { X } from "@/components/admin/types";',
    'import { Button } from "@/components/ui/button";',
    'import { adminPaths } from "@/admin-v2/paths";',
    'type Y = import("@/components/layout/Types").Page;',
    'const decoy = "import(@/pages/admin/not-an-import)";',
  ].join("\n");
  const importer = "src/admin-v2/shell/AdminShell.tsx";
  const refs = collectImportSpecifiers(source, importer);
  assert.deepEqual(
    refs.map((ref) => [ref.line, ref.kind, ref.specifier]),
    [
      [1, "import", "@/pages/admin/AdminAccountsPage"],
      [2, "import", "@/components/admin/legacy"],
      [3, "export", "../../components/market/QuoteTable"],
      [4, "dynamic-import", "@/components/layout/AdminFrame"],
      [5, "require", "../../pages/admin/legacy-util"],
      [6, "import", "@/components/admin/types"],
      [7, "import", "@/components/ui/button"],
      [8, "import", "@/admin-v2/paths"],
      [9, "import-type", "@/components/layout/Types"],
    ],
  );

  const resolved = refs.map((ref) => resolveImportToFrontendPath(ref.specifier, importer));
  assert.deepEqual(resolved, [
    "src/pages/admin/AdminAccountsPage",
    "src/components/admin/legacy",
    "src/components/market/QuoteTable",
    "src/components/layout/AdminFrame",
    "src/pages/admin/legacy-util",
    "src/components/admin/types",
    "src/components/ui/button",
    "src/admin-v2/paths",
    "src/components/layout/Types",
  ]);
  const forbiddenHits = resolved.filter(
    (path) => path && FORBIDDEN_FROM_ADMIN_V2.some((dir) => isUnder(path, dir)),
  );
  assert.equal(forbiddenHits.length, 7, "应恰好命中 7 条禁止路径，其余 2 条允许");

  assert.equal(
    resolveImportToFrontendPath("../../admin-v2/App", "src/pages/admin/AdminLegacyPage.tsx"),
    "src/admin-v2/App",
  );
  assert.equal(resolveImportToFrontendPath("react", importer), null);
  assert.equal(isUnder("src/Admin-V2/App", "src/admin-v2"), true);

  assert.deepEqual(findAdminV2Mentions('const a = 1;\nconst x = "admin-v2";\n// ok'), [
    { line: 2, text: 'const x = "admin-v2";' },
  ]);
});
