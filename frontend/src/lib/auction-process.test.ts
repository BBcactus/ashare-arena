/**
 * 竞价过程展示模型（item 492）。
 *
 * 口径：
 * - 帧时间按真实 09:15–09:25 定位，窗口外夹紧，缺帧留白；
 * - 缺失（null / 空帧 / 无 gap）不当 0，统一走格式化函数给「—」或 gap 原文；
 * - summary 指标卡与逐帧行都从后端 fact 现算，不在这里补造数据。
 */

import assert from "node:assert/strict";
import test from "node:test";

import {
  AUCTION_CALL_END_MINUTES,
  AUCTION_END_MINUTES,
  AUCTION_START_MINUTES,
  auctionEmptyMessage,
  auctionGapLines,
  auctionProcessMetrics,
  auctionProcessRows,
  auctionXPercent,
  clockMinutes,
  maxMatchVolume,
  priceDomain,
} from "./auction-process.ts";
import type { AuctionProcessFact, AuctionProcessFrame } from "./types.ts";

function frame(overrides: Partial<AuctionProcessFrame> = {}): AuctionProcessFrame {
  return {
    t: "09:15:20",
    match_price: "9.80",
    match_volume: 1200,
    match_amount: "1176000",
    unmatched_volume: 0,
    unmatched_side: "bid",
    bid1: ["9.80", 1200],
    ask1: ["9.81", 800],
    prev_close: "9.60",
    change_pct: "0.020833",
    ...overrides,
  };
}

function fact(overrides: Partial<AuctionProcessFact> = {}): AuctionProcessFact {
  const frames = overrides.frames ?? [
    frame({ t: "09:15:20", match_price: "9.80", match_volume: 1200, change_pct: "0.020833" }),
    frame({ t: "09:20:00", match_price: "9.90", match_volume: 2400, change_pct: "0.031250" }),
    frame({ t: "09:25:00", match_price: "10.00", match_volume: 3600, change_pct: "0.041667" }),
  ];
  return {
    code: "600000",
    name: "浦发银行",
    trade_date: "2026-12-11",
    frame_count: frames.length,
    expected_frames: 30,
    frames,
    summary: {
      first_price: "9.80",
      last_price: "10.00",
      high: "10.00",
      low: "9.80",
      jump_at_0920: { before: "9.80", after: "10.00", delta_pct: "0.020000" },
      peak_volume: 3600,
      touched_limit_up: false,
    },
    ...overrides,
  };
}

test("clockMinutes 解析 HH:MM(:SS)，越界与脏值返回 null", () => {
  assert.equal(clockMinutes("09:15:00"), AUCTION_START_MINUTES);
  assert.equal(clockMinutes("09:20"), AUCTION_CALL_END_MINUTES);
  assert.equal(clockMinutes("09:25:00"), AUCTION_END_MINUTES);
  assert.equal(clockMinutes(null), null);
  assert.equal(clockMinutes(""), null);
  assert.equal(clockMinutes("abc"), null);
  assert.equal(clockMinutes("25:00"), null);
  assert.equal(clockMinutes("09:61"), null);
});

test("auctionXPercent 按 09:15–09:25 定位并夹紧窗口外时间", () => {
  assert.equal(auctionXPercent("09:15:00"), 0);
  assert.equal(auctionXPercent("09:18:00"), 30);
  assert.equal(auctionXPercent("09:20:00"), 50);
  assert.equal(auctionXPercent("09:25:00"), 100);
  assert.equal(auctionXPercent("09:05:00"), 0);
  assert.equal(auctionXPercent("09:35:00"), 100);
  assert.equal(auctionXPercent("--"), null);
});

test("priceDomain 只取匹配价并留出上下边距，无价返回 null", () => {
  const domain = priceDomain([
    frame({ match_price: "9.80" }),
    frame({ match_price: "10.00" }),
  ]);
  assert.ok(domain);
  assert.ok(domain.min < 9.8 && domain.min > 9.7);
  assert.ok(domain.max > 10 && domain.max < 10.1);

  assert.equal(priceDomain([frame({ match_price: null })]), null);

  const single = priceDomain([frame({ match_price: "9.80" })]);
  assert.ok(single);
  assert.ok(single.min < 9.8 && single.max > 9.8);
});

test("maxMatchVolume 忽略缺失帧", () => {
  assert.equal(
    maxMatchVolume([
      frame({ match_volume: 1200 }),
      frame({ match_volume: null }),
      frame({ match_volume: 5000 }),
    ]),
    5000
  );
  assert.equal(maxMatchVolume([frame({ match_volume: null })]), 0);
});

test("auctionProcessMetrics 输出首末帧、09:20 跳变与帧数缺口", () => {
  const metrics = auctionProcessMetrics(fact());
  const byLabel = Object.fromEntries(metrics.map((metric) => [metric.label, metric]));

  assert.equal(byLabel["首帧"].value, "9.80");
  assert.equal(byLabel["末帧"].value, "10.00");
  assert.equal(byLabel["最高"].value, "10.00");
  assert.equal(byLabel["最低"].value, "9.80");
  assert.equal(byLabel["09:20 跳变"].value, "9.80 → 10.00 · +2.00%");
  assert.equal(byLabel["09:20 跳变"].tone, "up");
  assert.equal(byLabel["帧数"].value, "3/30");
  assert.equal(byLabel["帧数"].tone, "muted");
  assert.equal(byLabel["峰值匹配量"].value, "36手");
});

test("auctionProcessMetrics 对缺失跳变与未触及涨停不猜值", () => {
  const base = fact();
  const metrics = auctionProcessMetrics(
    fact({
      frame_count: 30,
      summary: {
        ...base.summary,
        jump_at_0920: { before: null, after: null, delta_pct: null },
        touched_limit_up: null,
      },
    })
  );
  const byLabel = Object.fromEntries(metrics.map((metric) => [metric.label, metric]));

  assert.equal(byLabel["09:20 跳变"].value, "—");
  assert.equal(byLabel["09:20 跳变"].tone, "muted");
  assert.equal(byLabel["帧数"].value, "30/30");
  assert.equal(byLabel["帧数"].tone, undefined);
  assert.equal(byLabel["触及涨停"], undefined);
});

test("auctionProcessRows 跳过无时间帧，金额/数量按项目格式", () => {
  const rows = auctionProcessRows([frame(), frame({ t: null })]);
  assert.equal(rows.length, 1);
  assert.deepEqual(rows[0], {
    t: "09:15:20",
    price: "9.80",
    change: "+2.08%",
    changeTone: "up",
    volume: "12手",
    amount: "117.60万",
    unmatched: "0手 买",
  });
});

test("auctionGapLines 去掉机器前缀并按分号拆行", () => {
  assert.deepEqual(
    auctionGapLines(
      "auction_process.empty:600000；2026-12-11 09:15–09:25 没有竞价过程帧（未采集/已过保留期/源端未返回，不是 0）"
    ),
    ["2026-12-11 09:15–09:25 没有竞价过程帧（未采集/已过保留期/源端未返回，不是 0）"]
  );
  assert.deepEqual(
    auctionGapLines("缺 1 帧（09:15–09:25 应有 30 帧，实际 29）；未匹配量源端不可得（29/29 帧）"),
    [
      "缺 1 帧（09:15–09:25 应有 30 帧，实际 29）",
      "未匹配量源端不可得（29/29 帧）",
    ]
  );
  assert.deepEqual(auctionGapLines(null), []);
});

test("auctionEmptyMessage 用 gap 原文，没有 gap 时给中性兜底", () => {
  assert.equal(
    auctionEmptyMessage("auction_process.empty:600000；该日不是交易日"),
    "该日不是交易日"
  );
  assert.equal(auctionEmptyMessage(null), "该票当日没有竞价过程帧");
});
