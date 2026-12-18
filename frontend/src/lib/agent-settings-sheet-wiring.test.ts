/**
 * 齿轮抽屉的「接线」用例：运行预算与 web 访问必须真的挂在抽屉里。
 *
 * 单独测组件挡不住这次的回归——`48ed504`（#123）就是组件没坏、只是被从抽屉里摘掉了。
 * 所以这里把 radix 弹窗与重查询的子卡片换成空壳，直接 SSR 整个 `AgentSettingsSheet`，
 * 断言两块都在。预算/web 的实现细节由 `agent-wake-budget-*.test.ts` /
 * `agent-web-access-render.test.ts` 用真 hook 钉住。
 */
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { MyAgentDetail } from "./user-auth.ts";
import { fixtureId } from "./test-identity.ts";

// radix 的 Sheet 走 portal，SSR 里没有 document：换成纯 div 透传，只关心内容有没有挂上。
function passthrough(tag: string) {
  return function Pass({ children }: { children?: ReactNode }) {
    return createElement(tag, null, children);
  };
}
Object.assign(globalThis, {
  sheetTestParts: {
    Sheet: passthrough("div"),
    SheetContent: passthrough("div"),
    SheetHeader: passthrough("div"),
    SheetDescription: passthrough("p"),
    SheetTitle: passthrough("h2"),
  },
  sheetTestConnectCard: () => null,
  sheetTestStubs: {
    useSetAgentStatus: () => ({ mutate() {}, isPending: false, error: null }),
    useUpdateMyAgent: () => ({
      mutate() {},
      isPending: false,
      isError: false,
      data: undefined,
      error: null,
    }),
    useAcpReuse: () => ({
      data: undefined,
      isLoading: false,
      isError: false,
      error: null,
      refetch() {},
    }),
    useSetAcpReuse: () => ({ mutate() {}, isPending: false, error: null }),
    useSessionPolicy: () => ({
      data: undefined,
      isLoading: false,
      isError: false,
      error: null,
      refetch() {},
    }),
    useSetSessionPolicy: () => ({ mutate() {}, isPending: false, error: null }),
  },
});

const sheetStub =
  "data:text/javascript," +
  encodeURIComponent(
    "const p = globalThis.sheetTestParts; export const Sheet = p.Sheet, SheetContent = p.SheetContent, SheetHeader = p.SheetHeader, SheetDescription = p.SheetDescription, SheetTitle = p.SheetTitle;",
  );

const queriesStub =
  "data:text/javascript," +
  encodeURIComponent(
    [
      "const s = globalThis.sheetTestStubs;",
      "export const useSetAgentStatus = s.useSetAgentStatus;",
      "export const useUpdateMyAgent = s.useUpdateMyAgent;",
      // 惰性读全局：桩模块在 import 时求值，而每个用例渲染前才换数据
      "export const useAgentSubscription = () => globalThis.sheetTestBudgetQuery;",
      "export const useUpdateSubscriptionBudget = () => ({ mutate() {}, isPending: false, error: null });",
      "export const useSetAgentWebAccess = () => ({ mutate() {}, isPending: false, error: null });",
      "export const useSetAgentPermissionMode = () => ({ mutate() {}, isPending: false, error: null });",
    ].join("\n"),
  );

const agentQueriesStub =
  "data:text/javascript," +
  encodeURIComponent(
    "const s = globalThis.sheetTestStubs; export const useAcpReuse = s.useAcpReuse, useSetAcpReuse = s.useSetAcpReuse, useSessionPolicy = s.useSessionPolicy, useSetSessionPolicy = s.useSetSessionPolicy;",
  );

const connectCardStub = "data:text/javascript,export const AgentConnectCard = globalThis.sheetTestConnectCard;";

const stubs: Record<string, string> = {
  "@/components/ui/sheet": sheetStub,
  "@/lib/user-queries": queriesStub,
  "@/lib/agent-queries": agentQueriesStub,
  "@/components/agents/agent-connect-card": connectCardStub,
};

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (stubs[specifier]) return nextResolve(stubs[specifier], context);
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

const { AgentSettingsSheet } = await import("../components/agents/agent-settings-sheet.tsx");

const agent: MyAgentDetail = {
  agent_id: fixtureId(7),
  principal_id: fixtureId(8),
  name: "齿轮测试",
  role: "swing",
  status: "active",
  auto_level: "suggest",
  autoexec_enabled: true,
  owner_user_id: fixtureId(5),
  mandate: {
    max_position_pct: 20,
    max_gross_pct: 80,
    max_daily_loss_pct: 3,
    max_trades_per_day: 10,
  },
  history_summary: { total: 0, latest_at: null },
  allow_web: true,
};

function renderSheet(allowWeb: boolean | undefined, subscription: unknown) {
  Object.assign(globalThis, {
    sheetTestBudgetQuery: subscription,
  });
  return renderToStaticMarkup(
    createElement(AgentSettingsSheet, {
      agent: { ...agent, allow_web: allowWeb },
      open: true,
      onOpenChange() {},
      onEdit() {},
      onBind() {},
      onBindAccounts() {},
      onUnbind() {},
      onDelete() {},
    }),
  );
}

const SUBSCRIPTION = {
  agent_id: agent.agent_id,
  has_policy: true,
  on: ["market.limit_up"],
  where: {},
  priority: 2,
  budget: { max_wakes_per_day: 120, max_tokens_per_day: 3_000_000 },
  available_types: [],
  default_cooldown_seconds: {},
  news_interval_seconds: 1800,
  effective_max_wakes_per_day: 120,
};

test("抽屉里有「运行预算」，且读的是这条订阅的预算", () => {
  const html = renderSheet(true, {
    data: SUBSCRIPTION,
    isLoading: false,
    isError: false,
    error: null,
    refetch() {},
  });
  assert.match(html, /运行预算/);
  assert.match(html, /每日唤醒上限/);
  assert.match(html, /id="budget-wakes"[^>]*value="120"/);
  assert.match(html, /id="budget-tokens"[^>]*value="3000000"/);
});

test("抽屉里有「联网」开关，且状态跟着 agent.allow_web 走", () => {
  const on = renderSheet(true, { data: SUBSCRIPTION, isLoading: false, isError: false, refetch() {} });
  assert.match(on, /联网/);
  assert.match(on, /role="switch"[^>]*aria-checked="true"|aria-checked="true"[^>]*role="switch"/);

  const off = renderSheet(false, { data: SUBSCRIPTION, isLoading: false, isError: false, refetch() {} });
  assert.match(off, /aria-checked="false"/);
});
