import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router";
import type { ClosedPositionItem } from "./types.ts";

registerHooks({
  resolve(specifier, context, nextResolve) {
    const base = specifier.startsWith("@/")
      ? resolve(import.meta.dirname, "..", specifier.slice(2))
      : specifier.startsWith(".") && context.parentURL?.includes("/frontend/src/")
        ? fileURLToPath(new URL(specifier, context.parentURL)) : null;
    if (base) {
      const path = [base, `${base}.tsx`, `${base}.ts`].find(existsSync);
      if (path) return nextResolve(pathToFileURL(path).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.endsWith(".tsx")) return { format: "module", shortCircuit: true,
      source: ts.transpileModule(readFileSync(fileURLToPath(url), "utf8"), {
        compilerOptions: { jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.ESNext },
      }).outputText };
    return nextLoad(url, context);
  },
});

const { ClosedPositionsTable } = await import("../components/portfolio/closed-positions-table.tsx");

const row: ClosedPositionItem = {
  code: "002104", name: "恒宝股份", qty_total: 0, qty_available: 0, sellable_qty: 0,
  frozen_qty: 0, cost_price: "0.0000", last_price: "10.21", market_value: "0.00",
  pnl: "0.00", quote_as_of: "2026-12-14T15:06:00+08:00",
  realized_pnl: "184.20", total_pnl: "184.20",
  daily_pnl: "184.20", daily_pnl_pct: "0.018",
  daily_pnl_date: "2026-12-14", daily_pnl_gap: null,
  closed_qty: 1000, closed_net_amount: "10204.20", closed_avg_price: "10.2042",
  closed_at: "2026-12-14T09:46:25+08:00", protection: [],
};

function render(positions: ClosedPositionItem[]) {
  return renderToStaticMarkup(createElement(MemoryRouter, {},
    createElement(ClosedPositionsTable, { positions })));
}

test("当日清仓单独成表：默认展开，含股数/均价/已实现/当日盈亏与合计", () => {
  const html = render([row]);
  for (const text of ["今日清仓", "清仓股数", "卖出均价", "现价", "卖出后涨幅", "卖出净额", "已实现盈亏", "当日盈亏",
    "清仓时间", "恒宝股份", "1000", "10.20", "10.21", "+0.06%", "10204.20", "184.20", "26-12-14 09:46"])
    assert.ok(html.includes(text), text);
  assert.ok(html.includes('href="/market/stock/002104"'));
});

test("没有当日清仓时整块不渲染", () => {
  assert.equal(render([]), "");
});


test("无实时行情时现价显示占位符", () => {
  const html = render([{ ...row, quote_as_of: null, last_price: "0.00" }]);
  assert.ok(html.includes("现价"));
  assert.ok(html.includes(">—<"));
});