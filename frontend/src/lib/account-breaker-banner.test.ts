import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";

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

const toastMessages: string[] = [];
Object.assign(globalThis, {
  __breakerTestButton: TestButton,
  __breakerMutation: undefined,
  __breakerToast: {
    success(message: string) { toastMessages.push(`success:${message}`); },
    error(message: string) { toastMessages.push(`error:${message}`); },
  },
});

const buttonModule =
  "data:text/javascript,export const Button = globalThis.__breakerTestButton";
const queryModule =
  "data:text/javascript,export const useClearAccountBreaker = () => globalThis.__breakerMutation";
const toastModule =
  "data:text/javascript,export const toast = globalThis.__breakerToast";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "@/components/ui/button") return nextResolve(buttonModule, context);
    if (specifier === "@/lib/account-queries") return nextResolve(queryModule, context);
    if (specifier === "sonner") return nextResolve(toastModule, context);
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

const { AccountBreakerBanner } = await import(
  "../components/portfolio/account-breaker-banner.tsx"
);
const { ApiError } = await import("./api-error.ts");
const accountId = "10000000-0000-4000-8000-000000000001";
const breaker = {
  id: 7,
  kind: "daily_loss",
  status: "active",
  day: "2026-12-02",
  account_id: accountId,
  principal_id: null,
  agent_id: null,
  loss_pct: "1.000000",
  limit_pct: "0.200000",
  equity: "0.00",
  day_start_equity: "99000.00",
  triggered_at: "2026-12-02T09:31:00+08:00",
  cleared_at: null,
  cleared_by: null,
  note: "",
} as const;

function render(accountName?: string) {
  clicks.clear();
  toastMessages.length = 0;
  return renderToStaticMarkup(createElement(AccountBreakerBanner, {
    accountId,
    accountName,
    breaker,
  }));
}

test("解除成功：按钮调用解除 mutation、显示成功 toast，亏损为负号且文案说明当日可继续开仓", async () => {
  let calls = 0;
  Object.assign(globalThis, {
    __breakerMutation: {
      isPending: false,
      error: null,
      async mutateAsync() { calls += 1; return { gate_open: true }; },
    },
  });
  const html = render("比赛账户 #17");

  assert.match(html, /账户「比赛账户 #17」已触发日亏损熔断/);
  assert.match(html, /当日亏损 -100\.00%，阈值 20\.00%/);
  assert.doesNotMatch(html, /\+100\.00%/);
  assert.match(html, /解除后当日可继续开仓/);
  clicks.get("解除")?.();
  await new Promise<void>((done) => setImmediate(done));

  assert.equal(calls, 1);
  assert.deepEqual(toastMessages, ["success:账户「比赛账户 #17」的日亏损熔断已解除"]);
});

test("409 risk.breaker.not_active：用中文 ErrorState 展示，并给出可重试入口", async () => {
  const error = new ApiError("conflict", 409, { code: "risk.breaker.not_active" });
  Object.assign(globalThis, {
    __breakerMutation: {
      isPending: false,
      error,
      async mutateAsync() { throw error; },
    },
  });
  const html = render("实盘账户");

  assert.match(html, /role="alert"/);
  assert.match(html, /该账户当日没有生效中的日亏损熔断，可能已被解除，请刷新后重试。/);
  assert.match(html, /重试/);
  clicks.get("解除")?.();
  await new Promise<void>((done) => setImmediate(done));
  assert.deepEqual(toastMessages, [
    "error:该账户当日没有生效中的日亏损熔断，可能已被解除，请刷新后重试。",
  ]);
});

test("无账户名时退化为旧版通用熔断文案，不报错", () => {
  Object.assign(globalThis, {
    __breakerMutation: { isPending: false, error: null, async mutateAsync() {} },
  });
  const html = render();

  assert.match(html, />已触发日亏损熔断</);
  assert.doesNotMatch(html, /账户「/);
  assert.match(html, />解除</);
});
