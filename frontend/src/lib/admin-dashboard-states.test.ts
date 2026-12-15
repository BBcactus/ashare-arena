/**
 * 运行总览的失败态：查询失败不能把业务数字画成 0，要给局部重试；
 * 有旧数据时保留旧数字，但明确写「不是最新」。
 *
 * 用假查询对象顶掉 `useQuery`（SSR 不发请求），按 queryKey 分卡片注入状态。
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
  `export const useQuery = (options) =>
     globalThis.__dashboardQueries[options.queryKey.join(":")];
   export const useMutation = () => ({ isPending: false, isError: false, error: null, mutate() {} });
   export const useQueryClient = () => ({ invalidateQueries() {} });`,
);

const apiModule = "data:text/javascript," + encodeURIComponent(
  `const fail = () => { throw new Error("渲染测试不该发请求"); };
   export const fetchHealth = fail;
   export const listAdminAgentPage = fail;
   export const listAdminCostOverview = fail;
   export const listAdminDeadLetters = fail;
   export const listAdminEvents = fail;
   export const listAdminTasks = fail;`,
);

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@tanstack/react-query") return nextResolve(queryModule, context);
    if (specifier === "@/lib/admin-api") return nextResolve(apiModule, context);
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

const { AdminDashboardPage } = await import("../pages/admin/AdminDashboardPage.tsx");

function query<T>(data: T, overrides: Record<string, unknown> = {}) {
  return {
    data,
    isLoading: false,
    isError: false,
    error: null,
    refetch() {},
    ...overrides,
  };
}

const AGENTS = {
  items: [
    { id: "a1", name: "alpha", liveness: "online", status: "active", pending_events: 2, dead_events: 0 },
  ],
  pagination: { page: 1, page_size: 200, total: 1, total_pages: 1 },
};
const COSTS = {
  day: "2026-12-15",
  items: [
    { agent_id: "a1", agent_name: "alpha", total_tokens: 1234, measured_tokens: 1000, unmeasured_runs: 1 },
  ],
  count: 1,
  pagination: { page: 1, page_size: 50, total: 1, total_pages: 1 },
};
const DEAD_LETTERS = { items: [], total: 0, page: 1, page_size: 10, total_pages: 0 };
const EVENTS = { items: [], total: 0, page: 1, page_size: 8, total_pages: 0 };
const TASKS = { items: [], server_time: "2026-12-15T10:00:00+08:00" };

function render(overrides: Record<string, ReturnType<typeof query>> = {}) {
  const queries: Record<string, unknown> = {
    "admin:health": query({ ok: true, app: "arena", env: "dev", time: "2026-12-15T10:00:00+08:00" }),
    "admin:dashboard:agents": query(AGENTS),
    "admin:dashboard:cost": query(COSTS),
    "admin:dashboard:dead-letters": query(DEAD_LETTERS),
    "admin:dashboard:events": query(EVENTS),
    "admin:dashboard:tasks": query(TASKS),
    ...overrides,
  };
  Object.assign(globalThis, { __dashboardQueries: queries });
  return renderToStaticMarkup(
    createElement(MemoryRouter, null, createElement(AdminDashboardPage))
  );
}

test("健康检查 500 走整页可重试错误，不画假数据", () => {
  const html = render({
    "admin:health": query(undefined, {
      data: undefined,
      isError: true,
      error: new Error("请求失败：HTTP 500"),
    }),
  });
  assert.match(html, /服务暂时不可用/);
  assert.match(html, /重试/);
  assert.doesNotMatch(html, /服务正常/);
});

test("成本查询 500：显示「暂不可用」而不是 Token 0，并提供局部重试", () => {
  const html = render({
    "admin:dashboard:cost": query(undefined, {
      data: undefined,
      isError: true,
      error: new Error("请求失败：HTTP 500"),
    }),
  });
  assert.match(html, /暂不可用/);
  assert.match(html, /成本数据加载失败/);
  assert.doesNotMatch(html, /今日 Token 记账[\s\S]{0,400}?未计量估算 0 次/);
  assert.match(html, /重试/);
  // 其它卡片照常显示，不因一个查询失败整页打空。
  assert.match(html, /alpha/);
});

test("成本刷新失败但有旧数据：保留旧数字并标注不是最新", () => {
  const html = render({
    "admin:dashboard:cost": query(COSTS, {
      isError: true,
      error: new Error("请求失败：HTTP 503"),
    }),
  });
  assert.match(html, /刷新失败，下面仍是上次的结果/);
  assert.match(html, /更新失败，数字可能不是最新/);
  assert.doesNotMatch(html, /暂不可用/);
});

test("死信失败只影响这张卡，不再整页 ErrorState", () => {
  const html = render({
    "admin:dashboard:dead-letters": query(undefined, {
      data: undefined,
      isError: true,
      error: new Error("请求失败：HTTP 500"),
    }),
  });
  assert.match(html, /死信列表加载失败，暂时无法统计/);
  assert.match(html, /最近事件/);
  assert.doesNotMatch(html, /role="alert"[^>]*>[\s\S]*请求失败：HTTP 500/);
});
