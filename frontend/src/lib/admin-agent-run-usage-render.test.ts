/**
 * Admin 运行详情「Token 用量」区块的 SSR 合约测试（不连真库、不开浏览器、不发请求）。
 *
 * 钉两件事：
 * 1. 未计量 / ACP 没报 context 的轮次显示「未计量」「未提供」，绝不把未知写成 0；
 * 2. ACP usage_update 实报的 context used/size 与 token 分项按真实数字显示。
 * 字段口径由后端 `admin_agent_runs` 决定，这里只验展示，不代表真实 DSH 运行结果。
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
import type { AdminAgentRun } from "./admin-api.ts";

registerHooks({
  resolve(specifier, context, nextResolve) {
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

const { AdminAgentRunTokenCell, AdminAgentRunUsage } = await import("../components/admin/agent-run-usage.tsx");

const BASE: AdminAgentRun = {
  id: 11805,
  session_id: "wake:59491",
  event_type: null,
  state: "ok",
  outcome: "blocked",
  failure_reason: null,
  last_heartbeat_at: null,
  origin: "human:00000000-0000-0000-0000-00000000002a",
  access: "full",
  token_used: 50000,
  token_measured: false,
  token_input: 0,
  token_output: 0,
  token_cache_read: 0,
  token_cache_write: 0,
  token_billed: 50000,
  usage_source: "raw",
  context_used: null,
  context_size: null,
  context_source: null,
  context_updated_at: null,
  room_id: null,
  started_at: "2026-12-18T12:47:48.059945+00:00",
  ended_at: "2026-12-18T12:47:48.717039+00:00",
};

function render(run: Partial<AdminAgentRun> = {}) {
  return renderToStaticMarkup(createElement(AdminAgentRunUsage, { run: { ...BASE, ...run } }));
}

test("未计量且 ACP 未报 context 时显示未计量 / 未提供，不把未知写成 0", () => {
  const html = render();
  assert.match(html, /未计量（预算按估算入账）/);
  assert.match(html, /raw/);
  assert.match(html, /5\.0万/);
  assert.match(html, /上下文用量[\s\S]*?未提供/);
  assert.match(html, /上下文来源[\s\S]*?未提供/);
  assert.match(html, /上下文时间[\s\S]*?未提供/);
  assert.doesNotMatch(html, /上下文用量[\s\S]{0,300}?\b0 \/ 0\b/);
  assert.doesNotMatch(html, />实测</);
});

test("ACP usage_update 实报值与 token 分项按真实数字展示", () => {
  const html = render({
    state: "ok",
    outcome: "noop",
    token_measured: true,
    usage_source: "acp",
    token_used: 1234,
    token_billed: 1234,
    token_input: 1000,
    token_output: 234,
    token_cache_read: 200,
    token_cache_write: 100,
    context_used: 321,
    context_size: 131072,
    context_source: "acp_usage_update",
    context_updated_at: "2026-12-18T12:00:00+08:00",
  });
  assert.match(html, /计量方式[\s\S]*?实测/);
  assert.match(html, /acp_usage_update/);
  assert.match(html, /321 \/ 131,072/);
  assert.match(html, /2026-12-18 12:00/);
  assert.match(html, /1,234/);
  assert.match(html, /1,000/);
  assert.match(html, /234/);
  assert.match(html, /200/);
  assert.match(html, /100/);
  // 缓存命中率 = 200 / (1000 + 200 + 100) ≈ 15.4%
  assert.match(html, /15\.4%/);
  assert.doesNotMatch(html, /未计量（预算按估算入账）/);
  assert.doesNotMatch(html, /上下文用量[\s\S]*?未提供/);
});

function renderToken(run: Partial<AdminAgentRun> = {}) {
  return renderToStaticMarkup(
    createElement(AdminAgentRunTokenCell, { run: { ...BASE, ...run } as AdminAgentRun }),
  );
}

test("运行账列表耗词列：仅未计量且有估算值时标「估算」，实测不重复加标记", () => {
  const estimated = renderToken();
  assert.match(estimated, /^<span title="未计量：按预算估算入账（非实测）">50000<span[^>]*>估算<\/span><\/span>$/);
  const visible = estimated.replace(/<[^>]+>/g, "");
  assert.equal(visible, "50000估算");
  assert.equal((visible.match(/估算/g) ?? []).length, 1);
  assert.doesNotMatch(visible, /实测|未计量（预算按估算入账）/);

  const measured = renderToken({
    token_measured: true,
    token_used: 1234,
    usage_source: "acp",
  });
  assert.equal(measured, "1234");
  assert.doesNotMatch(measured, /估算|未计量|实测/);

  const missing = renderToken({ token_used: null as unknown as number });
  assert.equal(missing, "—");
  assert.doesNotMatch(missing, /\b0\b|估算/);

  const noEstimate = renderToken({ token_used: 0 });
  assert.equal(noEstimate, "—");
  assert.doesNotMatch(noEstimate, /\b0\b|估算/);
});
