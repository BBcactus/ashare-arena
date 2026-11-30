/**
 * 「主动 web 访问」那一行：显示当前开/关，并且**必须只读**。
 *
 * 出网是全局配置（`agent.allow_web`，`backend/app/agent/domain/web_gate.py`），
 * 用户端没有写接口。这个用例就是防止哪天有人在本页补一个假开关——点了不生效
 * 比没有更糟。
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
  renderToStaticMarkup(createElement(AgentWebAccess, { allowWeb }));

test("出网开着就显示「开」并说明联网可用", () => {
  const html = render(true);
  assert.match(html, /主动 web 访问/);
  assert.match(html, />开</);
  assert.match(html, /已允许联网（WebSearch \/ WebFetch）/);
  assert.doesNotMatch(html, />关</);
});

test("出网关着就显示「关」并说明调不通", () => {
  const html = render(false);
  assert.match(html, />关</);
  assert.match(html, /联网已关闭/);
  assert.doesNotMatch(html, />开</);
});

test("后端没给这个字段时不猜「开」，显示未知", () => {
  const html = render(undefined);
  assert.match(html, /未知/);
  assert.doesNotMatch(html, />开</);
});

test("整行只读：没有任何写入口（开关 / 按钮 / 输入框）", () => {
  for (const value of [true, false, undefined]) {
    const html = render(value);
    assert.doesNotMatch(html, /<button|<input|role="switch"/, String(value));
    assert.match(html, /由管理员在配置中心统一调整/);
  }
});
