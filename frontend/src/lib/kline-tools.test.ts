import assert from "node:assert/strict";
import test from "node:test";
import {
  aggregateKline,
  chartRangeLevels,
  klineTooltip,
  chartNumber,
  klineViewport,
} from "./kline-tools.ts";
import type { KlineBar } from "./types.ts";
const bar = (
  day: string,
  open: string,
  close: string,
  high: string,
  low: string,
) =>
  ({
    code: "sh",
    trade_date: day,
    open,
    close,
    high,
    low,
    volume: 100,
    amount: "200",
    as_of: "",
    ingested_at: "",
    source: "db",
  }) as KlineBar;
test("最新K线自动跟随，历史浏览窗口不跳回今天", () => {
  const dates = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"];
  assert.deepEqual(klineViewport(dates, {start: "2026-11-30", end: "2026-12-02"}, "2026-12-02"),
    {start: "2026-12-01", end: "2026-12-03"});
  assert.deepEqual(klineViewport(dates, {start: "2026-11-30", end: "2026-12-01"}, "2026-12-02"),
    {start: "2026-11-30", end: "2026-12-01"});
  assert.equal(klineViewport([], null, null), null);
});
test("周和年聚合保留真实首开末收、极值与累计成交量", () => {
  const daily = [
    bar("2025-12-31", "10", "11", "12", "9"),
    bar("2026-01-01", "11", "13", "14", "10"),
    bar("2026-01-05", "13", "15", "16", "12"),
  ];
  const weekly = aggregateKline(daily, "1w");
  assert.equal(weekly.length, 2);
  assert.equal(weekly[0].open, "10");
  assert.equal(weekly[0].close, "13");
  assert.equal(weekly[0].high, "14");
  assert.equal(weekly[0].low, "9");
  assert.equal(weekly[0].volume, 200);
  assert.equal(weekly[0].amount, "400");
  const yearly = aggregateKline(daily, "1y");
  assert.equal(yearly.length, 2);
  assert.equal(yearly[1].open, "11");
  assert.equal(yearly[1].close, "15");
  assert.equal(daily[0].close, "11");
});
test("周月年聚合跟随当天K线的更新时间与未收盘状态", () => {
  const previous = { ...bar("2026-12-02", "9", "10", "11", "8"), is_final: true };
  const current = { ...bar("2026-12-03", "10", "10.14", "10.6", "9.98"), is_final: false,
    as_of: "2026-12-03T10:30:00+08:00" };
  for (const period of ["1w", "1m", "1y"] as const) {
    const result = aggregateKline([previous, current], period);
    assert.equal(result.length, 1);
    assert.equal(result[0].is_final, false);
    assert.equal(result[0].as_of, current.as_of);
    assert.equal(result[0].trade_date, "2026-12-03");
  }
});
test("K线浮层中文两位小数，且转义外部字符串", () => {
  const html = klineTooltip([
    {
      axisValue: "2026-12-02",
      seriesType: "candlestick",
      value: [0, 113.74, 113.82, 112.77, 114.89],
    },
    { seriesName: "MA20", value: 109.48799999999999 },
    { seriesName: "<img>", value: 1 },
  ]);
  for (const label of [
    "开盘",
    "收盘",
    "最低",
    "最高",
    "20周期均线",
    "109.49",
    "1.00",
  ])
    assert.ok(html.includes(label));
  assert.ok(!html.includes("<img>"));
  assert.ok(!html.includes("lowest"));
  assert.equal(chartNumber(null), "—");
  assert.equal(chartNumber(0), "0.00");
});
test("支撑压力取当前窗口最近60根，不引用更早极值", () => {
  const data = Array.from({ length: 61 }, (_, i) => ({
    low: i === 0 ? "1" : "10",
    high: i === 0 ? "1000" : "20",
  }));
  assert.deepEqual(chartRangeLevels(data), {
    support: 10,
    resistance: 20,
    count: 60,
  });
  assert.equal(chartRangeLevels([]), null);
});
