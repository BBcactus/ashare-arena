/**
 * admin「工具」tab 的渲染断言（工具全放开 · S5）。
 *
 * 这一页只有两个真问题，所以钉两件事：
 *
 * 1. 工具全量列出，没有「可用 / 待开通 / 角色限制」分栏——看得见不等于放得开；
 * 2. 唯一的写入口是「交易开关」，状态按 `can_trade`（角色闸门 + `trading.write`）算，
 *    非交易角色的开关只读，不能点出一个后端根本不会给的权限。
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
import type { AdminAgentTools } from "./admin-api.ts";

// 查询层与写入层都换成同步假实现：`renderToStaticMarkup` 是同步的，
// 真实 useQuery 首帧只会渲染 Skeleton，什么都断不到。
const queryModule = "data:text/javascript," + encodeURIComponent(
  `export const useQuery = () => globalThis.__adminToolsQuery;
   export const useMutation = () => globalThis.__adminToolsMutation;
   export const useQueryClient = () => ({ invalidateQueries() {} });`,
);
const apiModule = "data:text/javascript," + encodeURIComponent(
  `export const getAdminAgentTools = () => { throw new Error("渲染测试不该发请求"); };
   export const updateAdminAgentCapabilities = () => { throw new Error("渲染测试不该发请求"); };`,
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

const { AdminAgentToolsTab } = await import("../pages/admin/AdminAgentToolsTab.tsx");

const AGENT_ID = "00000000-0000-0000-0000-00000000002a";

const DATA: AdminAgentTools = {
  agent_id: AGENT_ID,
  role: "trader",
  trading_enabled: true,
  role_capabilities: ["*"],
  capabilities: ["*"],
  capabilities_source: "role",
  capabilities_override: null,
  counts: { registered: 2 },
  tools: [
    { name: "market_quote", description: "查看市场行情" },
    { name: "order_place", description: "提交委托" },
  ],
};

function render(overrides: Partial<AdminAgentTools> = {}) {
  Object.assign(globalThis, {
    __adminToolsQuery: {
      data: { ...DATA, ...overrides },
      isLoading: false,
      isError: false,
      refetch() {},
    },
    __adminToolsMutation: { mutate() {}, isPending: false, isError: false, error: null },
  });
  return renderToStaticMarkup(createElement(AdminAgentToolsTab, { agentId: AGENT_ID }));
}

/** 页面上唯一的开关（`role="switch"`），用来断 checked / disabled。 */
function tradingSwitch(html: string) {
  const tag = html.match(/<button[^>]*role="switch"[^>]*>/)?.[0];
  assert.ok(tag, "交易开关没渲染");
  return tag;
}

test("工具全量列出，没有「待开通 / 角色限制」分栏", () => {
  const html = render();
  for (const tool of DATA.tools) assert.ok(html.includes(tool.name), tool.name);
  assert.doesNotMatch(html, /待开通|角色限制|隐藏/);
  assert.match(html, /全部 2 个工具可见/);
  assert.match(html, /能不能执行由角色闸门与账户归属判定/);
});

test("交易开关按 can_trade 显示：带通配即可交易，覆盖值优先", () => {
  assert.match(tradingSwitch(render()), /aria-checked="true"/);
  // 覆盖把 trading.write 拿掉 → 不可交易，并标成「独立配置」。
  const withoutTrading = render({
    capabilities: ["market.read", "account.read", "strategy.read"],
    capabilities_source: "agent",
    capabilities_override: ["market.read", "account.read", "strategy.read"],
  });
  assert.match(tradingSwitch(withoutTrading), /aria-checked="false"/);
  assert.match(withoutTrading, /独立配置/);
  assert.match(withoutTrading, /恢复跟随角色/);
});

test("非交易角色的开关只读：角色闸门关着，能力集再全也不能开", () => {
  const tag = tradingSwitch(render({ trading_enabled: false, capabilities: ["*"] }));
  assert.match(tag, /aria-checked="false"/);
  assert.match(tag, /disabled/);
  assert.match(render({ trading_enabled: false }), /非交易角色/);
});
