import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

test("market index detail links target the selected index and expose accessible focus styling", async () => {
  const source = await readFile(new URL("./market-index-detail-link.tsx", import.meta.url), "utf8");
  const cardSource = await readFile(new URL("./market-indexes-overview-card.tsx", import.meta.url), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
  }).outputText
    .replace('"react/jsx-runtime"', JSON.stringify(import.meta.resolve("react/jsx-runtime")))
    .replace('"react-router-dom"', JSON.stringify(import.meta.resolve("react-router-dom")));
  const { MarketIndexDetailLink } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);
  const { StaticRouter } = await import("react-router-dom/server.js");
  const html = renderToStaticMarkup(createElement(StaticRouter, { location: "/" },
    createElement(MarketIndexDetailLink, {
      itemKey: "sh000001",
      name: "上证指数",
      className: "hover:border-primary/50 focus-visible:ring-2",
      children: "上证指数",
    }),
  ));

  assert.match(html, /href="\/market\/indexes\/sh000001"/);
  assert.match(html, /aria-label="上证指数详情"/);
  assert.match(html, /hover:border-primary\/50 focus-visible:ring-2/);
  assert.equal((cardSource.match(/<MarketIndexDetailLink\b/g) ?? []).length, 2);
  assert.equal((cardSource.match(/itemKey=\{item\.key\}/g) ?? []).length, 2);
});
