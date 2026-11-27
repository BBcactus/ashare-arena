import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

test("index ticker renders quotes and a non-focusable loop copy without crashing", async () => {
  // Native node:test strips TS but not JSX. Transpile this presentation component only.
  const source = await readFile(new URL("./index-ticker-content.tsx", import.meta.url), "utf8");
  const compiled = ts.transpileModule(source, {
    compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
  }).outputText
    .replace('"react/jsx-runtime"', JSON.stringify(import.meta.resolve("react/jsx-runtime")))
    .replace('"../../lib/format.ts"', JSON.stringify(new URL("../../lib/format.ts", import.meta.url).href));
  const { IndexTickerContent } = await import(`data:text/javascript;base64,${Buffer.from(compiled).toString("base64")}`);
  const html = renderToStaticMarkup(createElement(IndexTickerContent, {
    indexes: [{ key: "sh", name: "上证指数", price: "3200", change_pct: "0.01" }],
    onNavigate() {},
  }));
  assert.equal((html.match(/上证指数<\/span>/g) ?? []).length, 2);
  assert.match(html, /3200\.00/);
  assert.match(html, /\+1\.00%/);
  assert.match(html, /aria-hidden="true"/);
  assert.match(html, /tabindex="-1"/);
  assert.doesNotThrow(() => renderToStaticMarkup(createElement(IndexTickerContent, { indexes: [], onNavigate() {} })));
});
