/**
 * admin-v2 SSR 渲染测试入口：预置假查询结果 +（默认）`MemoryRouter` 包裹后静态渲染。
 *
 * 用法：
 * ```ts
 * import { createElement } from "react";
 * import { query, renderSsr } from "./helpers/index.ts";
 *
 * const { AdminSidebar } = await import("../shell/AdminSidebar.tsx");
 * const html = renderSsr(createElement(AdminSidebar, { principal, routes }), {
 *   initialEntries: ["/admin-v2/contests"],
 *   queries: [[["admin", "me"], query(principal)]],
 * });
 * ```
 *
 * 静态 import 本文件 / `index.ts` 会先注册解析钩子（`ssr-hooks.ts`）；被测组件必须
 * 用动态 `import()` 加载，否则 `@/` 与 `.tsx` 在钩子注册前就被解析。
 */
import "./ssr-hooks.ts";
import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router";
import { clearSsrQueries, setSsrQuery } from "./query-stub.ts";

export interface RenderSsrOptions {
  /** `MemoryRouter` 初始路径，默认 `["/admin-v2"]`；`router: false` 时忽略。 */
  readonly initialEntries?: readonly string[];
  /** 本次渲染前预置的查询结果（`[queryKey, query(...)]`）。 */
  readonly queries?: ReadonlyArray<readonly [unknown, unknown]>;
  /** true 时保留之前 `setSsrQuery()` 预置的结果，不先清空（默认每次清空）。 */
  readonly keepQueries?: boolean;
  /** false 时不包 `MemoryRouter`（组件不依赖路由时用）；默认 true。 */
  readonly router?: boolean;
}

export function renderSsr(element: ReactNode, options: RenderSsrOptions = {}): string {
  const {
    initialEntries = ["/admin-v2"],
    queries = [],
    keepQueries = false,
    router = true,
  } = options;
  if (!keepQueries) clearSsrQueries();
  for (const [queryKey, result] of queries) setSsrQuery(queryKey, result);
  const tree = router
    ? createElement(MemoryRouter, { initialEntries: [...initialEntries] }, element)
    : element;
  return renderToStaticMarkup(tree);
}
