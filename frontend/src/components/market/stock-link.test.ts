/**
 * I03 回归：选股结果 / 盘中突破的个股入口是独立链接，不靠整行点击。
 *
 * 修复前表格里只有纯文本代码/名称，用户看完命中原因只能回行情页重搜；
 * 而若改成整行跳转，又会和行内「命中原因」展开抢同一次点击。这里钉住：
 * 链接指向个股详情、有可读的读屏名称、有独立焦点环，且不隐藏。
 */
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

const { StockLink } = await import("./stock-link.tsx");
const { StaticRouter } = await import("react-router-dom/server.js");

function renderStockLink(children?: string) {
  return renderToStaticMarkup(
    createElement(
      StaticRouter,
      { location: "/watchlist" },
      createElement(
        StockLink,
        { code: "600519", name: "贵州茅台" },
        children ? createElement("span", null, children) : undefined,
      ),
    ),
  );
}

test("个股入口指向 /market/stock/:code，读屏名称带名称与代码", () => {
  const html = renderStockLink("贵州茅台");
  assert.match(html, /href="\/market\/stock\/600519"/);
  assert.match(html, /aria-label="查看 贵州茅台（600519）个股详情"/);
});

test("入口有独立焦点环，键盘 Tab 能看出落在哪", () => {
  const html = renderStockLink("贵州茅台");
  assert.match(html, /focus-visible:ring-2/);
  assert.match(html, /focus-visible:ring-ring/);
});

test("链接外显箭头且不是隐藏元素，触摸屏也能看出可点", () => {
  const html = renderStockLink("贵州茅台");
  assert.match(html, /<svg[^>]*aria-hidden="true"/);
  assert.doesNotMatch(html, /class="[^"]*\bhidden\b/);
});

test("行内保留原始名称文本，链接不吞掉证据展开按钮的语义", () => {
  const html = renderStockLink("贵州茅台");
  assert.match(html, /<span>贵州茅台<\/span>/);
  // 不接管整行：渲染结果里没有额外的整行 clickable/role="button" 包装。
  assert.doesNotMatch(html, /role="button"/);
});
