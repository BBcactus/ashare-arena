/**
 * admin-v2 SSR 测试的 Node ESM 解析/转译钩子（参照 `src/lib/admin-dashboard-states.test.ts`）。
 *
 * **导入本模块即注册钩子**，必须发生在动态 `import()` 被测组件之前：
 * - `@/` → `frontend/src/`（补 `.tsx` / `.ts` / 目录 `index`）
 * - 相对无扩展名 import → 补 `.tsx` / `.ts` / `index`（TSX 源码里的 `../routes`）
 * - `.tsx` → `typescript.transpileModule`（`jsx: react-jsx`、`module: ESNext`）
 * - `@tanstack/react-query` → 假 query 模块（`query-stub.ts`，按 queryKey 读预置结果）
 * - `stubSsrModule()` 注册的模块 → data URL 测试桩（如 `@/lib/admin-api`）
 *
 * 约定：测试文件先静态 import helper（触发注册），再用 `await import("../...")`
 * 动态加载被测模块。静态 import 会被提升到钩子注册之前，`.tsx` / `@/` 会解析失败。
 */
import { registerHooks } from "node:module";
import { existsSync, readFileSync, statSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { dirname, resolve } from "node:path";
import ts from "typescript";
import { FAKE_QUERY_MODULE_URL } from "./query-stub.ts";
import { getSsrState } from "./state.ts";

/** `frontend/src` 绝对路径（本文件位于 `src/admin-v2/__tests__/helpers/`）。 */
const SRC_ROOT = resolve(import.meta.dirname, "../../..");

function toDataUrl(source: string): string {
  return `data:text/javascript;base64,${Buffer.from(source, "utf8").toString("base64")}`;
}

/**
 * 把某个 specifier 换成 data URL 测试桩（模块源码须是纯 JS，可 import 绝对 URL）。
 * 典型用法：`stubSsrModule("@/lib/admin-api", 'export const ... = ...;')`，
 * 防止页面渲染时真的发请求。同名 specifier 后注册覆盖先注册。
 */
export function stubSsrModule(specifier: string, source: string): void {
  getSsrState().modules[specifier] = toDataUrl(source);
}

/** 清空所有 `stubSsrModule()` 注册的模块桩。 */
export function clearSsrModuleStubs(): void {
  getSsrState().modules = {};
}

function isFile(path: string): boolean {
  return existsSync(path) && statSync(path).isFile();
}

function resolveWithExtensions(base: string): string | undefined {
  const candidates = [
    base,
    `${base}.tsx`,
    `${base}.ts`,
    `${base}.jsx`,
    `${base}.js`,
    `${base}/index.tsx`,
    `${base}/index.ts`,
  ];
  return candidates.find(isFile);
}

registerHooks({
  resolve(specifier, context, nextResolve) {
    const stubbed = getSsrState().modules[specifier];
    if (stubbed) return { url: stubbed, shortCircuit: true };
    if (specifier === "@tanstack/react-query") {
      return { url: FAKE_QUERY_MODULE_URL, shortCircuit: true };
    }
    if (specifier.startsWith("@/")) {
      const path = resolveWithExtensions(resolve(SRC_ROOT, specifier.slice(2)));
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    if (
      (specifier.startsWith("./") || specifier.startsWith("../")) &&
      context.parentURL?.startsWith("file:") &&
      !/\.[A-Za-z0-9]+$/.test(specifier)
    ) {
      const base = resolve(dirname(fileURLToPath(context.parentURL)), specifier);
      const path = resolveWithExtensions(base);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) {
      return {
        format: "module",
        shortCircuit: true,
        source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
          compilerOptions: {
            jsx: ts.JsxEmit.ReactJSX,
            module: ts.ModuleKind.ESNext,
            target: ts.ScriptTarget.ES2022,
          },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});
