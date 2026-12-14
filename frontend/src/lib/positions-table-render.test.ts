import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath, pathToFileURL } from "node:url";
import { resolve } from "node:path";
import ts from "typescript";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import type { PositionItem } from "./types.ts";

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

const { PositionsTable } = await import("../components/portfolio/positions-table.tsx");
const row: PositionItem = {
  code: "600601", name: "方正科技", qty_total: 100, qty_available: 0, sellable_qty: 0,
  frozen_qty: 0, cost_price: "10.5001", last_price: "10.35", market_value: "1035.00",
  pnl: "-15.01", pnl_pct: "-0.0142951", quote_as_of: "2026-12-03T10:03:00+08:00",
  daily_pnl: "-15.01", daily_pnl_pct: "-0.0142951", daily_pnl_date: "2026-12-03",
  daily_pnl_gap: null, position_pct: "0.0104", holding_days: 1, opened_on: "2026-12-03",
  break_even_pct: "0.0145024", protection: [],
  opened_at: "2026-12-03T09:56:00+08:00",
};
function render(position: PositionItem) {
  return renderToStaticMarkup(createElement(MemoryRouter, {},
    createElement(PositionsTable, {positions: [position], onSell() {}})));
}

test("部分卖出后成本显示摊薄口径、盈亏显示累计口径", () => {
  const html = render({...row, cost_price: "7.3073", diluted_cost: "6.8189",
    pnl: "9.81", total_pnl: "156.32", total_pnl_pct: "0.071317", realized_pnl: "146.51"});
  for (const text of ["156.32", "7.13%", "6.82", "摊薄成本", "持仓成本"]) assert.ok(html.includes(text), text);
});

test("持仓表显示两行指标、股票链接、T+1限制及真实保护价格", () => {
  const html = render({...row, protection: [{trigger_id: 1, kind: "oco_stop", status: "armed", qty: 100,
    reserved_qty: 100, stop_price: "9.50", take_profit_price: null},
    {trigger_id: 2, kind: "oco_profit", status: "armed", qty: 100,
      reserved_qty: 100, stop_price: null, take_profit_price: "11.50"}]});
  for (const text of ["市值", "盈亏", "持仓/可用", "成本/现价", "当日盈亏", "个股仓位", "止盈/止损",
    "证券代码", "持股天数", "回本涨幅", "买入时间", "26-12-03 09:56", "方正科技", "1035.00", "-15.01", "-1.43%", "1.04%", "1 天", "1.45%", "9.50", "11.50"])
    assert.ok(html.includes(text), text);
  assert.ok(html.includes('href="/market/stock/600601"'));
  assert.match(html, /disabled=""[^>]*>卖出/);
  const headings = [...html.matchAll(/<th\b[^>]*>(.*?)<\/th>/g)].map((match) => match[1]);
  assert.ok(headings[headings.length - 1].includes("买入时间"));
});

test("行情缺失时不把旧快照展示成实时盈亏，未设置保护不填假价格", () => {
  const html = render({...row, quote_as_of: null});
  assert.ok(!html.includes("-15.01"));
  assert.ok(!html.includes("1035.00"));
  assert.ok(html.includes("无实时行情"));
  assert.ok(html.includes("未设置"));
  assert.ok(!html.includes("9.50"));
});
