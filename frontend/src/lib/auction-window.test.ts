/**
 * 开盘集合竞价子时段断言（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/auction-window.test.ts`
 * 边界必须与后端 `trading/domain/session.order_window` 一致：09:15 / 09:20 / 09:25 / 09:30。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { auctionPhaseOf } from "./time.ts";

/** UTC ISO → 北京时间 = UTC+8；`01:15Z` 就是北京 09:15。 */
function beijing(hhmmss: string, day = "2026-12-11"): Date {
  return new Date(`${day}T${hhmmss}Z`);
}

test("09:15 前不提示竞价窗口", () => {
  assert.equal(auctionPhaseOf(beijing("01:14:59")), null);
});

test("09:15–09:20 可挂可撤", () => {
  assert.equal(auctionPhaseOf(beijing("01:15:00")), "open");
  assert.equal(auctionPhaseOf(beijing("01:19:59")), "open");
});

test("09:20–09:25 撤单锁", () => {
  assert.equal(auctionPhaseOf(beijing("01:20:00")), "locked");
  assert.equal(auctionPhaseOf(beijing("01:24:59")), "locked");
});

test("09:25–09:30 开盘价已定、平台暂存", () => {
  assert.equal(auctionPhaseOf(beijing("01:25:00")), "settled");
  assert.equal(auctionPhaseOf(beijing("01:29:59")), "settled");
});

test("09:30 起进入连续竞价", () => {
  assert.equal(auctionPhaseOf(beijing("01:30:00")), null);
  assert.equal(auctionPhaseOf(beijing("05:00:00")), null);
});

test("周末同样按墙钟返回（节假日由 /market/session 的 is_trading_day 兜住）", () => {
  assert.equal(auctionPhaseOf(beijing("01:16:00", "2026-12-12")), "open");
});
