/**
 * 隔离门禁的纯扫描逻辑（无 node:test、无 fs）：给 `isolation.test.ts` 用，也便于自检。
 *
 * 为什么用 TypeScript AST 而不是正则：正则漏 `import()` / `require()` / `export … from`
 * / `import type`，也分不清字符串里的路径与注释；隔离门禁允许被「绕过去」就失去意义。
 * 路径一律用 frontend 根相对的 posix 路径表示（`src/admin-v2/App.tsx`）。
 */
import { posix } from "node:path";
import ts from "typescript";

export type ImportKind =
  | "import"
  | "export"
  | "dynamic-import"
  | "require"
  | "import-equals"
  | "import-type";

export interface ImportRef {
  readonly specifier: string;
  /** 1-based 行号（从 import 节点起算）。 */
  readonly line: number;
  readonly kind: ImportKind;
}

/**
 * 取出源码里的全部模块引用：静态 import、re-export（`export … from`）、`import x = require()`、
 * 动态 `import("…")`、`require("…")`、`import("…").T` 类型位置。
 * `fileName` 只用于决定 TS/TSX 解析模式（`.tsx` 按 TSX）。
 */
export function collectImportSpecifiers(source: string, fileName: string): ImportRef[] {
  const scriptKind = fileName.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const file = ts.createSourceFile(fileName, source, ts.ScriptTarget.Latest, true, scriptKind);
  const refs: ImportRef[] = [];

  const add = (node: ts.Node, specifier: string, kind: ImportKind): void => {
    refs.push({
      specifier,
      line: file.getLineAndCharacterOfPosition(node.getStart(file)).line + 1,
      kind,
    });
  };

  const visit = (node: ts.Node): void => {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      add(node, node.moduleSpecifier.text, "import");
    } else if (
      ts.isExportDeclaration(node) &&
      node.moduleSpecifier &&
      ts.isStringLiteral(node.moduleSpecifier)
    ) {
      add(node, node.moduleSpecifier.text, "export");
    } else if (
      ts.isImportEqualsDeclaration(node) &&
      ts.isExternalModuleReference(node.moduleReference) &&
      ts.isStringLiteral(node.moduleReference.expression)
    ) {
      add(node, node.moduleReference.expression.text, "import-equals");
    } else if (ts.isCallExpression(node)) {
      const first = node.arguments[0];
      const isDynamicImport = node.expression.kind === ts.SyntaxKind.ImportKeyword;
      const isRequire =
        ts.isIdentifier(node.expression) && node.expression.text === "require";
      if ((isDynamicImport || isRequire) && first && ts.isStringLiteralLike(first)) {
        add(node, first.text, isDynamicImport ? "dynamic-import" : "require");
      }
    } else if (
      ts.isImportTypeNode(node) &&
      ts.isLiteralTypeNode(node.argument) &&
      ts.isStringLiteral(node.argument.literal)
    ) {
      add(node, node.argument.literal.text, "import-type");
    }
    ts.forEachChild(node, visit);
  };

  visit(file);
  return refs;
}

/**
 * 把模块引用解析成 frontend 根相对 posix 路径；裸包名（`react`、`@tanstack/...`）返回 null。
 *
 * - `@/x` → `src/x`
 * - `./x` / `../x` → 相对引用方所在目录
 *
 * 不补扩展名 / index：门禁只关心它落进哪个目录（`src/admin-v2`、`src/components/ui` …），
 * 目录前缀比对不依赖具体文件是否存在。Windows 路径由调用方先转成 posix。
 */
export function resolveImportToFrontendPath(
  specifier: string,
  importerFile: string,
): string | null {
  if (specifier.startsWith("@/")) {
    const rest = specifier.slice(2);
    if (!rest || rest.startsWith("/")) return null;
    return posix.normalize(posix.join("src", rest));
  }
  if (specifier.startsWith("./") || specifier.startsWith("../")) {
    return posix.normalize(posix.join(posix.dirname(importerFile), specifier));
  }
  return null;
}

/**
 * 路径是否等于 `dir` 或位于其下（frontend 根相对 posix 路径）。
 * 按不区分大小写比较：Windows 文件系统大小写不敏感，`@/Admin-V2/x` 同样会落进 `src/admin-v2`。
 */
export function isUnder(path: string, dir: string): boolean {
  const normalizedPath = path.toLowerCase();
  const normalizedDir = dir.toLowerCase();
  return normalizedPath === normalizedDir || normalizedPath.startsWith(`${normalizedDir}/`);
}

/** 旧 admin 侧「禁止出现 admin-v2」的文本扫描：返回命中行（1-based）。 */
export function findAdminV2Mentions(source: string): Array<{ line: number; text: string }> {
  const hits: Array<{ line: number; text: string }> = [];
  source.split(/\r?\n/).forEach((text, index) => {
    if (text.includes("admin-v2")) hits.push({ line: index + 1, text: text.trim() });
  });
  return hits;
}
