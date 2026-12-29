import assert from "node:assert/strict";
import test from "node:test";

import { depthSummary, klineSummary } from "./chart-summary.ts";
import type { Depth, KlineBar } from "./types.ts";

function bar(
  trade_date: string,
  open: string,
  high: string,
  low: string,
  close: string,
): KlineBar {
  return {
    code: "300750",
    trade_date,
    open,
    high,
    low,
    close,
    volume: 1000,
    amount: "1000000",
    as_of: `${trade_date}T00:00:00+08:00`,
    ingested_at: `${trade_date}T08:00:00+08:00`,
    source: "mock",
  };
}

test("K线摘要包含区间、最新收盘、高低与涨跌幅", () => {
  const summary = klineSummary([
    bar("2026-12-11", "10.00", "10.20", "9.80", "10.00"),
    bar("2026-12-12", "10.00", "11.00", "9.90", "10.50"),
    bar("2026-12-15", "10.50", "10.80", "10.40", "10.76"),
  ]);
  assert.match(summary, /日K/);
  assert.match(summary, /2026-12-11 至 2026-12-15，共 3 根/);
  assert.match(summary, /收盘 10\.76 元/);
  assert.match(summary, /区间最高 11\.00 元/);
  assert.match(summary, /最低 9\.80 元/);
  assert.match(summary, /区间上涨 7\.60%/);
  assert.doesNotMatch(summary, /：，/);
});

test("K线摘要区分下跌与单根/空数据", () => {
  const down = klineSummary(
    [
      bar("2026-12-12", "10.00", "10.00", "9.00", "10.00"),
      bar("2026-12-15", "9.00", "9.10", "8.50", "9.50"),
    ],
    "周K",
  );
  assert.match(down, /周K/);
  assert.match(down, /区间下跌 5\.00%/);

  const single = klineSummary([bar("2026-12-15", "9.00", "9.10", "8.50", "9.50")]);
  assert.equal(single, "日K：2026-12-15 收盘 9.50 元");
  assert.equal(klineSummary([]), "日K：暂无数据");
});

test("盘口摘要给出买卖一价量与两侧合计（股转手）", () => {
  const depth: Depth = {
    code: "300750",
    bids: [
      { price: "274.09", qty: 12800 },
      { price: "274.08", qty: 8600 },
    ],
    asks: [
      { price: "274.10", qty: 9600 },
      { price: "274.11", qty: 18200 },
    ],
    ts: "2026-12-15T14:32:00+08:00",
    ingested_at: "2026-12-15T14:32:01+08:00",
    source: "mock",
  };
  const summary = depthSummary(depth);
  assert.match(summary, /买一 274\.09 元 128手/);
  assert.match(summary, /卖一 274\.10 元 96手/);
  assert.match(summary, /买盘合计 214手/);
  assert.match(summary, /卖盘合计 278手/);
  assert.equal(
    depthSummary({ ...depth, bids: [], asks: [] }),
    "五档盘口：暂无数据",
  );
});
