/**
 * 数字格式化回归测试（前端 S2）。
 *
 * 口径：
 * - 缺失值（null / undefined / "" / NaN）统一显示「—」，不当 0；
 * - 0 是合法数值，要正常显示「0.00」，不能与缺失共用占位符；
 * - 比例入参是 ratio（0.3 = 30%），`formatRatioPct` 默认带符号，无涨跌语义时传 `signed=false`；
 * - 短格式保留「万亿」档位。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  formatAmount,
  formatAmountShort,
  formatLots,
  formatPercent,
  formatPrice,
  formatRatioPct,
  formatSignedAmount,
  formatTradeTime,
} from "./format.ts";

test("六个格式化函数的缺失值统一显示 em dash「—」", () => {
  assert.equal(formatPrice(null), "—");
  assert.equal(formatRatioPct(undefined), "—");
  assert.equal(formatPercent(null), "—");
  assert.equal(formatAmount(undefined), "—");
  assert.equal(formatSignedAmount(null), "—");
  assert.equal(formatLots(undefined), "—");
  // 空字符串与 NaN 也属于缺失
  assert.equal(formatPrice(""), "—");
  assert.equal(formatAmount("abc"), "—");
});

test("formatPrice：两位小数", () => {
  assert.equal(formatPrice("12.3"), "12.30");
  assert.equal(formatPrice(7), "7.00");
});

test("formatRatioPct：ratio → 百分比，默认带符号", () => {
  assert.equal(formatRatioPct(0.3), "+30.00%");
  assert.equal(formatRatioPct(-0.0123), "-1.23%");
  assert.equal(formatRatioPct(0.3, 0), "+30%");
  // 无涨跌语义（换手率、仓位上限、命中率）不加 +
  assert.equal(formatRatioPct(0.3, 0, false), "30%");
  assert.equal(formatRatioPct(0.1234, 1, false), "12.3%");
});

test("formatPercent：百分数原值 → 带符号", () => {
  assert.equal(formatPercent(1.42), "+1.42%");
  assert.equal(formatPercent(-0.5), "-0.50%");
  assert.equal(formatPercent(0), "0.00%");
});

test("formatAmount / formatSignedAmount：0 是合法值，不显示占位符", () => {
  assert.equal(formatAmount(0), "0.00");
  assert.equal(formatSignedAmount(0), "0.00");
  assert.equal(formatSignedAmount("250000000"), "+2.50亿");
  assert.equal(formatSignedAmount(-15000), "-1.50万");
  assert.notEqual(formatSignedAmount(0), formatSignedAmount(null));
});

test("formatLots：股 → 手 / 万手 / 亿手", () => {
  assert.equal(formatLots(12300), "123手");
  assert.equal(formatLots(2_000_000), "2.00万手");
  assert.equal(formatLots(20_000_000_000), "2.00亿手");
});

test("formatAmountShort：万 / 亿 / 万亿档位", () => {
  assert.equal(formatAmountShort(1234), "1,234");
  assert.equal(formatAmountShort(15000), "1.5万");
  assert.equal(formatAmountShort(250_000_000), "2.50亿");
  assert.equal(formatAmountShort(2_500_000_000_000), "2.50万亿");
  assert.equal(formatAmountShort(-15000), "-1.5万");
  assert.equal(formatAmountShort(null), "—");
});


test("交易时间包含北京时间短日期，跨 UTC 日期也正确", () => {
  assert.equal(formatTradeTime("2026-12-02T16:31:00Z"), "26-12-03 00:31");
  assert.equal(formatTradeTime("2026-12-02T13:31:00+08:00"), "26-12-02 13:31");
  assert.equal(formatTradeTime(null), "—");
});
