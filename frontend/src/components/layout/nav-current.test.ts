import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { resolve } from "node:path";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fileURLToPath, pathToFileURL } from "node:url";
import ts from "typescript";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      const base = resolve(import.meta.dirname, "../..", specifier.slice(2));
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    if (specifier.startsWith(".") && !/\.[a-z]+$/.test(specifier)) {
      const base = fileURLToPath(new URL(specifier, context.parentURL));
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

const { NavLinks } = await import("./app-layout.tsx");
const { PageHeader } = await import("./page-header.tsx");
const { StaticRouter } = await import("react-router-dom/server.js");

function renderIn(location: string, node: ReturnType<typeof createElement>) {
  return renderToStaticMarkup(
    createElement(StaticRouter, { location }, node),
  );
}

test("桌面侧栏给当前栏目加 aria-current，且只有一项", () => {
  const html = renderIn("/market/stocks", createElement(NavLinks, { pathname: "/market/stocks" }));
  assert.equal((html.match(/aria-current="page"/g) ?? []).length, 1);
  assert.match(html, /<a[^>]*aria-current="page"[^>]*href="\/market"/);
  assert.match(html, /<nav aria-label="主导航"/);
});

test("折叠侧栏保留可访问名称，图标不重复播报", () => {
  const html = renderIn(
    "/chat",
    createElement(NavLinks, { pathname: "/chat", collapsed: true }),
  );
  assert.match(html, /<a[^>]*aria-label="对话"[^>]*href="\/chat"/);
  assert.match(html, /aria-hidden="true"/);
  assert.doesNotMatch(html, />对话</);
});

test("页面返回是固定链接而不是依赖历史的按钮", () => {
  const html = renderIn(
    "/market/stock/600519",
    createElement(PageHeader, {
      title: "个股详情",
      back: { to: "/market/stocks", label: "返回个股列表" },
    }),
  );
  assert.match(html, /<a[^>]*aria-label="返回个股列表"[^>]*href="\/market\/stocks"/);
  assert.doesNotMatch(html, /<button[^>]*aria-label="返回个股列表"/);
});
