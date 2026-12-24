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
  counts: { registered: 2 },
  tools: [
    { name: "market_quote", description: "查看市场行情" },
    { name: "config_update", description: "更新配置" },
  ],
};

test("工具清单逐行展示全部工具与说明，不再有隐藏/锁定分栏", () => {
  const html = render({ data });
  assert.equal((html.match(/<li\b/g) ?? []).length, 2);
  for (const tool of data.tools) {
    const row = html.split("<li ").find((item) => item.includes(tool.name));
    assert.ok(row);
    assert.ok(row.includes(tool.description), tool.description);
  }
  // 工具全放开：没有「隐藏 / 锁定 / 待开通」这类按可见性分栏的文案。
  assert.doesNotMatch(html, /隐藏|锁定|待开通/);
  assert.match(html, /全部 2 个工具可见/);
  assert.match(html, /能不能执行由角色闸门与账户归属判定/);
  assert.doesNotMatch(html, /<button|<input|role="switch"/);
});

test("能不能交易按有效能力算：有 trading.write 或通配才算可交易", () => {
  assert.match(render({ data }), /不可交易/);
  assert.match(
    render({ data: { ...data, capabilities: ["*"] } }),
    /可交易/
  );
  assert.match(
    render({ data: { ...data, capabilities: ["trading.write"] } }),
    /可交易/
  );
  // 角色闸门关着时，哪怕能力集里有 trading.write 也按不可交易（fail closed）。
  assert.match(
    render({ data: { ...data, trading_enabled: false, capabilities: ["*"] } }),
    /不可交易/
  );
});

test("工具面板复用加载、错误重试和空态", () => {
  assert.ok(render({ isLoading: true }).includes("加载中"));
  const error = render({ isError: true, error: new Error("agent.not_owned") });
  assert.ok(error.includes("agent.not_owned"));
  assert.ok(error.includes("重试"));
  assert.ok(render({ data: { ...data, tools: [] } }).includes("暂无已注册工具"));
});

test("本机自建工具单独成卡：只读展示心跳上报清单，不混进 MCP 工具数", () => {
  const html = render({
    data: {
      ...data,
      local_tools: [
        { name: "tools/pull.py", size: 1536, updated_at: "2026-12-24T10:00:00+08:00" },
      ],
      local_tools_reported_at: "2026-12-24T10:00:00+08:00",
    },
  });
  assert.match(html, /本机自建工具 · 只读/);
  assert.match(html, /全部 2 个工具可见/);
  assert.match(html, /tools\/pull\.py/);
  assert.match(html, /1\.5 KB/);
  assert.match(html, /不上传内容、不执行/);
  assert.equal((html.match(/<li\b/g) ?? []).length, 3);
});

test("旧版 listener 未上报本机工具时说明来源，不伪装成空目录", () => {
  const html = render({ data });
  assert.match(html, /listener 尚未上报/);
  assert.match(html, /由 listener 心跳上报/);
  assert.equal((html.match(/<li\b/g) ?? []).length, 2);
});
