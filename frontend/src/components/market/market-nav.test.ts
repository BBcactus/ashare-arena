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

const { MARKET_NAV_ITEMS, MarketNav, isMarketNavActive } = await import("./market-nav.tsx");
const { StaticRouter } = await import("react-router-dom/server.js");

function renderAt(location: string) {
  return renderToStaticMarkup(
    createElement(StaticRouter, { location }, createElement(MarketNav)),
  );
}

test("行情导航按路由判定当前栏目（含详情页归属与总览精确匹配）", () => {
  const item = (label: string) => {
    const found = MARKET_NAV_ITEMS.find((candidate) => candidate.label === label);
    assert.ok(found, `缺少导航项 ${label}`);
    return found;
  };

  assert.equal(isMarketNavActive("/market", item("行情总览")), true);
  assert.equal(isMarketNavActive("/market/stocks", item("行情总览")), false);
  assert.equal(isMarketNavActive("/market/stocks", item("个股")), true);
  assert.equal(isMarketNavActive("/market/stock/600519", item("个股")), true);
  assert.equal(isMarketNavActive("/market/news", item("个股")), false);
});

test("行情导航只给当前栏目加 aria-current，其余链接不带", () => {
  const html = renderAt("/market/stock/600519");
  assert.equal((html.match(/aria-current="page"/g) ?? []).length, 1);
  assert.match(html, /<a[^>]*aria-current="page"[^>]*href="\/market\/stocks"/);
  assert.match(html, /href="\/market"[^>]*>行情总览</);
  assert.doesNotMatch(html, /href="\/market"[^>]*aria-current/);
});

test("行情总览页高亮总览而不是指数", () => {
  const html = renderAt("/market");
  assert.equal((html.match(/aria-current="page"/g) ?? []).length, 1);
  assert.match(html, /<a[^>]*aria-current="page"[^>]*href="\/market"/);
});

test("行情导航保留二级入口，窄屏靠容器内横滚而不是页面溢出", () => {
  const html = renderAt("/market");
  for (const to of [
    "/market/indexes",
    "/market/stocks",
    "/market/auction",
    "/market/limit-up",
    "/market/sectors",
    "/market/relative-strength",
    "/market/dragon-tiger",
    "/market/news",
  ]) {
    assert.match(html, new RegExp(`href="${to}"`));
  }
  assert.match(html, /<nav aria-label="行情导航" class="[^"]*overflow-x-auto/);
});
