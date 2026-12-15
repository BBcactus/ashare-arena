/**
 * 事件管理：顶部三个互斥视图是真正的 Tabs（tab/tabpanel 语义、当前 tab 可读），
 * 事件行可键盘展开；事件类型下拉的中文关键词能命中，过滤仍按枚举 type。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";

const queryModule = "data:text/javascript," + encodeURIComponent(
  `export const useQuery = (options) => {
     const key = options.queryKey.join(":");
     const hit = Object.entries(globalThis.__eventQueries)
       .find(([prefix]) => key.startsWith(prefix));
     if (!hit) throw new Error("未注入查询：" + key);
     return hit[1];
   };
   export const useMutation = (options) => {
     globalThis.__eventMutations.push(options);
     return { isPending: false, isError: false, error: null, mutate() {}, reset() {} };
   };
   export const useQueryClient = () => ({ invalidateQueries() {} });`,
);

const apiModule = "data:text/javascript," + encodeURIComponent(
  `const fail = () => { throw new Error("渲染测试不该发请求"); };
   export const listAdminEvents = fail;
   export const listAdminDeadLetters = fail;
   export const listAdminEventSubscriptions = fail;
   export const getAdminEventDelivery = fail;
   export const getAdminEventSubscription = fail;
   export const publishAdminEvent = fail;
   export const replayAdminEvent = fail;
   export const requeueAdminDeadLetter = fail;
   export const discardAdminDeadLetter = fail;`,
);

const sonnerModule = "data:text/javascript," + encodeURIComponent(
  `export const toast = { success() {}, error() {} };`,
);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@tanstack/react-query") return nextResolve(queryModule, context);
    if (specifier === "@/lib/admin-api") return nextResolve(apiModule, context);
    if (specifier === "sonner") return nextResolve(sonnerModule, context);
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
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
          compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
        }).outputText,
      };
    }
    return nextLoad(url, context);
  },
});

const { AdminEventsPage } = await import("../pages/admin/AdminEventsPage.tsx");

const ROW = {
  id: 7,
  type: "market.limit_up",
  type_label: "涨停",
  severity: 1,
  subject_type: "stock",
  subject_id: "600000",
  dedupe_key: "market.limit_up:600000:2026-12-15",
  origin: "system",
  trace_id: "trace-1",
  as_of: "2026-12-15T10:00:00+08:00",
  created_at: "2026-12-15T10:00:00+08:00",
  delivery: { pending: 0, delivered: 1, skipped: 0, failed: 0, discarded: 0, unknown: 0, total: 1 },
};

function query<T>(data: T, overrides: Record<string, unknown> = {}) {
  return {
    data,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch() {},
    ...overrides,
  };
}

function render() {
  Object.assign(globalThis, {
    __eventQueries: {
      "admin:events:[object Object]": query({
        items: [ROW],
        total: 1,
        page: 1,
        page_size: 50,
        total_pages: 1,
      }),
    },
    __eventMutations: [],
  });
  return renderToStaticMarkup(
    createElement(MemoryRouter, null, createElement(AdminEventsPage))
  );
}

test("三个互斥视图用 Tabs 语义，并标出当前 tab", () => {
  const html = render();
  assert.equal((html.match(/role="tab"/g) ?? []).length, 3);
  assert.match(html, /role="tabpanel"/);
  assert.match(html, /aria-selected="true"[^>]*>事件</);
  assert.match(html, /aria-selected="false"[^>]*>死信</);
  assert.match(html, /aria-selected="false"[^>]*>订阅</);
});

test("事件行可聚焦并用 aria-expanded 报出展开状态", () => {
  const html = render();
  assert.match(html, /tabindex="0"/);
  assert.match(html, /aria-expanded="false"/);
  assert.match(html, /涨停/);
});

test("事件类型筛选保留枚举过滤入口（中文名只用于检索）", async () => {
  const { EVENT_TYPES, eventTypeSearchKeywords } = await import(
    "./event-catalog.ts"
  );
  const limitUp = EVENT_TYPES.find((item) => item.type === "market.limit_up")!;
  assert.deepEqual(eventTypeSearchKeywords(limitUp), [
    "涨停",
    "标的封上涨停板（涨停池新增）",
    "market.limit_up",
    "行情",
  ]);
});
