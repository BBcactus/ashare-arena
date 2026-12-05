/**
 * 「联网」那一行：开关跟着**这个 agent** 的 `allow_web` 走（片 D 下放，可写）。
 *
 * 这里只验渲染与勾选状态；写入路径（PUT `/my/agents/{id}/web-access` + 失效查询）
 * 在 `agent-web-access-write.test.ts`。安全口径的断言也在这里：文案不能暗示
 * 「打开就无限制」——目标级 SSRF 检查与出网审计不随开关放宽。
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
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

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

const { AgentWebAccess } = await import("../components/agents/agent-web-access.tsx");

const render = (allowWeb?: boolean) =>
  renderToStaticMarkup(
    createElement(
      QueryClientProvider,
      { client: new QueryClient() },
      createElement(AgentWebAccess, {
        agentId: "00000000-0000-0000-0000-000000000001",
        allowWeb,
      }),
    ),
  );

test("agent 自己的 allow_web=true 时开关打开", () => {
  const html = render(true);
  assert.match(html, /联网/);
  assert.match(html, /role="switch"/);
  assert.match(html, /aria-checked="true"/);
});

test("allow_web=false 时开关关闭，文案说明只断出网", () => {
  const html = render(false);
  assert.match(html, /role="switch"/);
  assert.match(html, /aria-checked="false"/);
  assert.match(html, /只放行公网地址/);
});

test("字段缺失时按关显示，不猜成开", () => {
  const html = render(undefined);
  assert.match(html, /aria-checked="false"/);
});

test("文案不暗示「打开即无限制」：SSRF 与审计写在界面上", () => {
  const html = render(true);
  assert.match(html, /内网与云元数据由服务端拦截/);
  assert.match(html, /每次出网留审计/);
  assert.doesNotMatch(html, /无限制|任意地址/);
});
