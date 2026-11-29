import { fixtureId } from "./test-identity.ts";
import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { MyAgentTools } from "./user-queries.ts";

// 仅替换查询结果，实际渲染面板和共享 UI，以覆盖只读清单及数据状态。
const queryModule = "data:text/javascript," + encodeURIComponent(
  "export const useMyAgentTools = () => globalThis.__agentToolsQuery;",
);
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/lib/user-queries") return nextResolve(queryModule, context);
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) {
      return { format: "module", shortCircuit: true, source: ts.transpileModule(
        readFileSync(fileURLToPath(url), "utf8"),
        { compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext } },
      ).outputText };
    }
    return nextLoad(url, context);
  },
});
const { AgentToolsPanel } = await import("../components/agents/agent-tools-panel.tsx");

function render(query: { data?: MyAgentTools; isLoading?: boolean; isError?: boolean; error?: Error }) {
  Object.assign(globalThis, { __agentToolsQuery: { refetch() {}, ...query } });
  return renderToStaticMarkup(createElement(AgentToolsPanel, { agentId: fixtureId(42) }));
}

const data: MyAgentTools = {
  agent_id: fixtureId(42), role: "trader", trading_enabled: true,
  capabilities: ["market.read"], capabilities_source: "role",
  strategy_config_granted: false,
  counts: { registered: 2, visible: 1, hidden: 1 },
  tools: [
    { name: "market_quote", description: "查看市场行情", capability: "market.read", visible: true },
    { name: "config_update", description: "更新配置", capability: "strategy.config", visible: false },
  ],
};

test("工具清单逐行展示可见和隐藏工具、说明、能力及服务端汇总，保持只读", () => {
  const html = render({ data });
  assert.equal((html.match(/<li\b/g) ?? []).length, 2);
  for (const tool of data.tools) {
    const row = html.split("<li ").find((item) => item.includes(tool.name));
    assert.ok(row);
    for (const text of [tool.description, tool.capability, tool.visible ? "可见" : "隐藏"]) {
      assert.ok(row.includes(text), text);
    }
  }
  for (const text of ["未授予", "已注册 2", "可见 1", "隐藏 1"]) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /<button|<input|role="switch"/);
  assert.ok(render({ data: { ...data, strategy_config_granted: true } }).includes("已授予"));
});

test("工具面板复用加载、错误重试和空态", () => {
  assert.ok(render({ isLoading: true }).includes("加载中"));
  const error = render({ isError: true, error: new Error("agent.not_owned") });
  assert.ok(error.includes("agent.not_owned"));
  assert.ok(error.includes("重试"));
  assert.ok(render({ data: { ...data, tools: [] } }).includes("暂无已注册工具"));
});
