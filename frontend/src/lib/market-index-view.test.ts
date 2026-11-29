import assert from "node:assert/strict";
import test from "node:test";

import type { MarketIndexGroup, MarketIndexItem, MarketIndexMinuteFact } from "./market-index-api.ts";
import { formatPrice } from "./format.ts";
import { indexQuote, minuteUnavailableMessage, orderedIndexGroups } from "./market-index-view.ts";

const item: MarketIndexItem = {
  key: "sh", name: "上证指数", secid: "1.000001", chart: "minute", available: true,
  price: 3200, change: 20, change_pct: 0.006, stale: false, trade_date: "2026-11-30", as_of: null,
};

test("指数分区按中国、港股、海外、期货汇率顺序渲染并使用标准标题", () => {
  const groups = ["global", "futures_fx", "hk", "cn"].map((group) => ({
    group,
    label: "后端标题",
    items: [item],
  })) as MarketIndexGroup[];
  assert.deepEqual(orderedIndexGroups(groups).map((group) => group.label), ["中国指数", "港股指数", "海外指数", "期货·汇率"]);
});

test("available=false 指数报价展示缺失值而不是零", () => {
  const quote = indexQuote({ ...item, available: false, price: 0, change: 0, change_pct: 0 });
  assert.deepEqual(quote, { price: null, change: null, changePct: null });
  assert.equal(formatPrice(quote.price), "—");
});

test("外盘分时 gap 使用只提供日线提示", () => {
  const fact: MarketIndexMinuteFact = { index: "100.HSI", name: "恒生指数", trade_date: null, bars: [], prev_close: null };
  assert.equal(minuteUnavailableMessage(fact, "外盘只提供日线", "daily"), "该品类只提供日线");
});
