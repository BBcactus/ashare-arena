import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fixtureId } from "./test-identity.ts";

// SSR 没有 portal 容器。透传对话框内容并记录按钮回调，查询和变更走真实 hook。
const clicks = new Map<string, () => void>();
function TestButton({ children, disabled, onClick }: { children: ReactNode; disabled?: boolean; onClick?: () => void }) {
  if (!disabled && onClick) clicks.set(String(children), onClick);
  return createElement("button", { disabled }, children);
}
Object.assign(globalThis, { accountBindTestButton: TestButton });
const buttonModule = "data:text/javascript,export const Button = globalThis.accountBindTestButton";
const dialogModule = "data:text/javascript," + encodeURIComponent(
  ["Dialog", "DialogContent", "DialogDescription", "DialogFooter", "DialogHeader", "DialogTitle"]
    .map((name) => `export const ${name} = ({ children }) => children;`).join("\n"),
);
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/components/ui/dialog") return nextResolve(dialogModule, context);
    if (specifier === "@/components/ui/button") return nextResolve(buttonModule, context);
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

const { AccountBindDialog } = await import("../components/agents/agent-dialogs.tsx");
const agent = { agent_id: fixtureId(1), name: "测试 agent" };
const free = { account_id: fixtureId(2), name: "可用账户", available_cash: 500, currency: "CNY", bound_agent_id: null };
const current = { ...free, account_id: fixtureId(3), name: "当前账户", bound_agent_id: agent.agent_id, is_default: true };
const occupied = { ...free, account_id: fixtureId(4), name: "占用账户", bound_agent_id: fixtureId(5) };

function render(hasBinding: boolean) {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  const items = hasBinding ? [current] : [];
  client.setQueryData(["accounts", "agent", agent.agent_id], { items, count: items.length });
  client.setQueryData(["accounts", "list", false], { items: [free, occupied, ...items] });
  clicks.clear();
  return renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(AccountBindDialog, { agent, open: true, onOpenChange() {} })));
}

test("已绑定账户显示默认徽标，被其他 agent 占用的账户禁用绑定", () => {
  const html = render(true);
  const [bound, candidates] = html.split("可绑定账户");
  assert.match(bound, /已绑定账户.*当前账户.*默认/s);
  assert.match(candidates, /可用账户.*占用账户.*<button disabled="">已绑其他 agent/s);
  assert.doesNotMatch(candidates, /当前账户/);
});

test("绑定按钮仅在当前绑定列表为空时提交默认标记", async (t) => {
  const posts: unknown[] = [];
  t.mock.method(globalThis, "fetch", async (path: string, init: RequestInit) => {
    posts.push([path, init.method, JSON.parse(String(init.body))]);
    return Response.json({ code: 0, data: {} });
  });
  for (const hasBinding of [false, true]) {
    render(hasBinding);
    const click = clicks.get("绑定");
    assert.ok(click);
    click();
    await new Promise<void>((resolve) => setImmediate(resolve));
    assert.deepEqual(posts.shift(), [
      `/api/v1/my/agents/${agent.agent_id}/accounts`, "POST",
      { account_id: free.account_id, is_default: !hasBinding },
    ]);
  }
});
