/**
 * I20 回归：行情 gap / 请求错误翻译成人话。
 *
 * 修复前页面直接渲染后端 gap（含「读取失败：…」「数据源未返回」「未接线」等
 * 实现细节）和 `error.message`。这里钉住三件事：不泄露原文、区分无数据与
 * 暂时不可用、有旧数据时只说「部分未更新」。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  classifyMarketGap,
  marketGapMessage,
  marketLoadErrorMessage,
  marketPartialMessage,
} from "./market-messages.ts";

const RAW_DIAGNOSTICS = [
  "本地库读取指数列表失败：connection reset by peer",
  "kline_history 未接线",
  "get_quote: 3 只没有实时价（停牌/未开盘/数据源异常）：600519",
  "东财接口超时",
];

test("gap 分类：停牌/未开盘算无数据，读取失败/超时/未接线算暂时不可用", () => {
  assert.equal(classifyMarketGap("五档为空（停牌 / 集合竞价前）"), "no-data");
  assert.equal(classifyMarketGap("今天日线尚未生成"), "no-data");
  assert.equal(classifyMarketGap(RAW_DIAGNOSTICS[0]), "unavailable");
  assert.equal(classifyMarketGap(RAW_DIAGNOSTICS[1]), "unavailable");
  assert.equal(classifyMarketGap(null), "empty");
});

test("空态：原始 gap 一个字都不出现在页面上", () => {
  for (const raw of RAW_DIAGNOSTICS) {
    const message = marketGapMessage("kline", raw);
    assert.ok(!message.includes(raw), `泄露了原始 gap：${message}`);
    assert.doesNotMatch(message, /get_quote|kline_history|东财|connection/i);
  }
});

test("空态：无数据仍说暂无，暂时取不到说稍后重试，不把失败说成没数据", () => {
  assert.equal(
    marketGapMessage("depth", "五档为空（停牌 / 集合竞价前）"),
    "暂无五档盘口（可能停牌或未开盘）",
  );
  assert.equal(
    marketGapMessage("depth", "东财接口超时"),
    "五档暂时不可用，请稍后重试",
  );
});

test("搜索无匹配用调用方口径，不被通用空态盖掉", () => {
  assert.equal(
    marketGapMessage("stock-list", null, "没有匹配的个股"),
    "没有匹配的个股",
  );
});

test("请求失败只给「加载失败，请稍后重试」，不携带内部接口名或错误堆栈", () => {
  for (const kind of ["quote", "kline", "index", "news", "screen-live", "watchlist"] as const) {
    const message = marketLoadErrorMessage(kind);
    assert.match(message, /加载失败，请稍后重试$/);
    assert.doesNotMatch(message, /\/api\/|Error:|timeout|fetch/i);
  }
});

test("有旧数据时只说部分未更新，不解释缺了哪几行", () => {
  assert.equal(marketPartialMessage("kline"), "部分 K 线暂未更新");
  assert.equal(marketPartialMessage("stock-list"), "部分个股行情暂未更新");
});
