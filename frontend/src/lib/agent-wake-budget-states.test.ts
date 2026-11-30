/**
 * 运行预算的加载态与错误态：骨架 + `ErrorState`（带重试），不放假数据。
 *
 * 用假查询对象顶掉 `useAgentSubscription`：SSR 里真实 hook 永远 `isLoading=false`
 * （服务端不发请求），加载态只能这样验。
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
import { fixtureId } from "./test-identity.ts";

const queriesModule =
  "data:text/javascript," +
  encodeURIComponent(
    [
      "export const useAgentSubscription = () => globalThis.__wakeBudgetQuery;",
      "export const useUpdateSubscriptionBudget = () => globalThis.__wakeBudgetMutation;",
    ].join("\n"),
  );

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/lib/user-queries") return nextResolve(queriesModule, context);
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

const { AgentWakeBudget } = await import("../components/agents/agent-wake-budget.tsx");

function render(query: unknown) {
  Object.assign(globalThis, {
    __wakeBudgetQuery: query,
    __wakeBudgetMutation: { isPending: false, error: null, mutate() {} },
  });
  return renderToStaticMarkup(createElement(AgentWakeBudget, { agentId: fixtureId(3) }));
}

test("加载中给骨架，不先画一排 0", () => {
  const html = render({ isLoading: true, isError: false, data: undefined, refetch() {} });
  assert.match(html, /运行预算/);
  assert.match(html, /aria-label="加载中"/);
  assert.doesNotMatch(html, /id="budget-wakes"/);
});

test("读失败走 ErrorState：显示服务端原话并给重试", () => {
  const html = render({
    isLoading: false,
    isError: true,
    error: new Error("agent.not_owned"),
    data: undefined,
    refetch() {},
  });
  assert.match(html, /agent\.not_owned/);
  assert.match(html, /role="alert"/);
  assert.match(html, /重试/);
  assert.doesNotMatch(html, /id="budget-wakes"/);
});
