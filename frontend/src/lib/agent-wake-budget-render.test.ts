/**
 * 运行预算面板：按后端值回显、没改不发请求、保存走 `PATCH .../subscription/budget`。
 *
 * 为什么用真 hook + 假 fetch：这个面板的价值全在「发什么请求」上——路径错了是 404，
 * 键名错了后端 422/静默忽略，字段发多了会把别的上限改掉。SSR 里点不动输入框
 * （仓库没有 DOM 测试基建），所以拆成两段钉：面板渲染断言 + 补丁打到线上的契约断言。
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
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fixtureId } from "./test-identity.ts";

// SSR 没有 portal / 交互。只记录「可点的按钮」——禁用的不记，正好能断言默认不发请求。
const clicks = new Map<string, () => void>();
function TestButton({
  children,
  disabled,
  onClick,
}: {
  children: ReactNode;
  disabled?: boolean;
  onClick?: () => void;
}) {
  if (!disabled && onClick) clicks.set(String(children), onClick);
  return createElement("button", { disabled }, children);
}
Object.assign(globalThis, { wakeBudgetTestButton: TestButton });
const buttonModule = "data:text/javascript,export const Button = globalThis.wakeBudgetTestButton";

registerHooks({
  resolve(specifier, context, nextResolve) {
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
const { diffBudget } = await import("./agent-budget.ts");
const { useUpdateSubscriptionBudget } = await import("./user-queries.ts");
const { useAuthStore } = await import("./auth-storage.ts");

useAuthStore.setState({ token: "test-token" }); // 查询 enabled 要求有登录态

const agentId = fixtureId(9);
const SUBSCRIPTION_KEY = ["user", "agent", agentId, "subscription"];

const SUBSCRIPTION = {
  agent_id: agentId,
  has_policy: true,
  on: ["market.limit_up"],
  where: {},
  priority: 2,
  budget: {
    max_wakes_per_day: 100,
    max_tokens_per_day: 2_000_000,
    quiet_hours: [23, 8] as [number, number],
    coalesce_ms: 0,
  },
  available_types: [],
  default_cooldown_seconds: {},
  news_interval_seconds: 1800,
  effective_max_wakes_per_day: 100,
};

function client(seed?: unknown) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (seed) qc.setQueryData(SUBSCRIPTION_KEY, seed);
  return qc;
}

function renderPanel(qc: QueryClient) {
  clicks.clear();
  return renderToStaticMarkup(
    createElement(
      QueryClientProvider,
      { client: qc },
      createElement(AgentWakeBudget, { agentId }),
    ),
  );
}

test("预算四项按后端值回显，且没改之前保存按钮禁用", () => {
  const html = renderPanel(client(SUBSCRIPTION));
  assert.match(html, /运行预算/);
  assert.match(html, /每日唤醒上限/);
  assert.match(html, /每日 token 上限/);
  assert.match(html, /静默时段/);
  assert.match(html, /合并窗口/);

  // 回显服务端值（不是默认值）：静默时段 [23, 8] 两头分别在位
  assert.match(html, /id="budget-wakes"[^>]*value="100"/);
  assert.match(html, /id="budget-tokens"[^>]*value="2000000"/);
  assert.match(html, /id="budget-quiet-start"[^>]*value="23"/);
  assert.match(html, /id="budget-quiet-end"[^>]*value="8"/);

  // 禁用 = 没改动不发请求；clicks 里没有「保存」说明按钮是禁用的
  assert.match(html, /<button disabled="">保存<\/button>/);
  assert.equal(clicks.has("保存"), false);
});

test("没配上限时唤醒框回显实际生效值，token 框留空让后端上默认", () => {
  const html = renderPanel(
    client({
      ...SUBSCRIPTION,
      budget: {},
      effective_max_wakes_per_day: 60,
    }),
  );
  assert.match(html, /id="budget-wakes"[^>]*value="60"/);
  assert.match(html, /id="budget-tokens"[^>]*value=""/);
  assert.match(html, /placeholder="平台默认"/);
});

test("预算还没读回来时不拿 0 充数：走空态并说清没读到", () => {
  // SSR 不发请求，`isLoading` 在服务端恒为 false（v5 口径 `isPending && isFetching`），
  // 所以这里命中的是「无 data」分支——重点是不能渲染出假数字。
  const html = renderPanel(client());
  assert.match(html, /运行预算/);
  assert.match(html, /没读到这个 agent 的运行预算/);
  assert.doesNotMatch(html, /id="budget-wakes"/);
});

test("补丁按 diff 结果打到 PATCH .../subscription/budget，只带改过的键", async (t) => {
  const calls: unknown[] = [];
  t.mock.method(globalThis, "fetch", async (path: string, init: RequestInit) => {
    calls.push([path, init.method, JSON.parse(String(init.body))]);
    return Response.json({ code: 0, data: { ...SUBSCRIPTION, budget: {} } });
  });

  const before = {
    wakes: "100",
    tokens: "2000000",
    quietStart: "23",
    quietEnd: "8",
    coalesceMs: "0",
  };
  // 用户把静默时段清掉、token 上限改成 3M
  const after = { ...before, tokens: "3000000", quietStart: "", quietEnd: "" };
  const { changes, errors } = diffBudget(before, after);
  assert.deepEqual(errors, []);

  const qc = client(SUBSCRIPTION);
  const mutations: Array<(input: typeof changes) => void> = [];
  function SaveHarness() {
    const mutation = useUpdateSubscriptionBudget(agentId);
    mutations.push((input) => mutation.mutate(input));
    return null;
  }
  renderToStaticMarkup(
    createElement(QueryClientProvider, { client: qc }, createElement(SaveHarness)),
  );
  const save = mutations[0];
  assert.ok(save, "面板没挂上保存的 mutation");
  save(changes);
  await new Promise<void>((resolve) => setImmediate(resolve));

  assert.deepEqual(calls, [
    [
      `/api/v1/my/agents/${agentId}/subscription/budget`,
      "PATCH",
      { max_tokens_per_day: 3_000_000, quiet_hours: null },
    ],
  ]);
});
