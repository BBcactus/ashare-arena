import assert from "node:assert/strict";
import test from "node:test";
import { calendarPnlValue } from "./calendar-pnl.ts";
import type { CalendarPnl } from "./calendar-api.ts";
const pnl: CalendarPnl = {
  amount_net: "100500",
  pct_net: 1.005,
  amount_ex_flow: "500",
  pct_ex_flow: 0.005,
  source: "account_equity_daily",
  gaps: [],
};
test("日历收益使用剔除出入金的金额和比例", () => {
  assert.equal(calendarPnlValue(pnl, "amount"), 500);
  assert.equal(calendarPnlValue(pnl, "pct"), 0.005);
});
test("真实零收益显示零，快照和分母缺失不冒充零", () => {
  assert.equal(calendarPnlValue({ ...pnl, amount_ex_flow: "0" }, "amount"), 0);
  assert.equal(calendarPnlValue(null, "amount"), null);
  assert.equal(calendarPnlValue({ ...pnl, pct_ex_flow: null }, "pct"), null);
});
