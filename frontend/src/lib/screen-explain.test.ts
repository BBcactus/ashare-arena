/**
 * 空结果放宽建议测试（S11）：per_condition 优先拼中文（值带单位），
 * 拼不出来才退回 `suggested_relaxations` 的字段名替换。英文串不能直接出现在页面上。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { flattenLeaves, relaxationHints } from "./screen-explain.ts";
import type { ScreenExplainFact, ScreenFieldSpec } from "./screen-types.ts";

function spec(overrides: Partial<ScreenFieldSpec>): ScreenFieldSpec {
  return {
    name: "volume_ratio",
    label: "量比",
    category: "quote",
    category_label: "行情",
    type: "ratio",
    unit: "multiple",
    ops: [">="],
    phase: "P0",
    queryable: true,
    sortable: true,
    groupable: false,
    ...overrides,
  };
}

const fields = new Map<string, ScreenFieldSpec>([
  ["volume_ratio", spec({})],
  ["change_pct_1d", spec({ name: "change_pct_1d", label: "当日涨跌幅", unit: "ratio" })],
  ["lhb_inst_net_20", spec({
    name: "lhb_inst_net_20",
    label: "近 20 日龙虎榜机构净买",
    type: "money",
    unit: "yuan",
    phase: "P1",
  })],
]);

function fact(overrides: Partial<ScreenExplainFact>): ScreenExplainFact {
  return {
    trade_date: "2026-12-09",
    universe_count: 5000,
    matched_count: 0,
    empty_reason: "filter.too_strict",
    conditions: [],
    per_condition: [],
    near_miss: [],
    suggested_relaxations: [],
    ...overrides,
  };
}

test("flattenLeaves 展开 and/or/not 且保持顺序", () => {
  assert.deepEqual(
    flattenLeaves({
      and: [
        { field: "volume_ratio", op: ">=", value: 3 },
        { or: [{ field: "change_pct_1d", op: "<", value: 0.02 }] },
      ],
    }).map((leaf) => leaf.field),
    ["volume_ratio", "change_pct_1d"],
  );
  assert.deepEqual(
    flattenLeaves({ not: [{ field: "is_st", op: "=", value: true }] }).map((leaf) => leaf.field),
    ["is_st"],
  );
});

test("per_condition 优先：字段名与值都中文化、带单位", () => {
  const hints = relaxationHints(
    fact({
      per_condition: [
        {
          index: 0,
          text: "volume_ratio >= 3",
          field: "volume_ratio",
          passed: 12,
          missing: 0,
        },
      ],
    }),
    { where: { and: [{ field: "volume_ratio", op: ">=", value: 3 }] } },
    fields,
  );
  assert.deepEqual(hints, ["放宽 量比：当前 量比 ≥ 3 倍 只通过 12/5000"]);
});

test("ratio 值按百分数展示（0.02 → 2%），不是原样 0.02", () => {
  const hints = relaxationHints(
    fact({
      per_condition: [
        {
          index: 0,
          text: "change_pct_1d < 0.02",
          field: "change_pct_1d",
          passed: 40,
          missing: 0,
        },
      ],
    }),
    { where: { and: [{ field: "change_pct_1d", op: "<", value: 0.02 }] } },
    fields,
  );
  assert.deepEqual(hints, ["放宽 当日涨跌幅：当前 当日涨跌幅 < 2% 只通过 40/5000"]);
});

test("不用 per_condition 时退回建议串：英文名换中文，算子换符号", () => {
  const hints = relaxationHints(
    fact({
      suggested_relaxations: [
        "放宽 lhb_inst_net_20：当前 lhb_inst_net_20 > 0 只通过 120/5000",
      ],
    }),
    {},
    fields,
  );
  assert.deepEqual(hints, [
    "放宽 近 20 日龙虎榜机构净买：当前 近 20 日龙虎榜机构净买 > 0 只通过 120/5000",
  ]);
});

test("passed 等于全市场（没卡人）的条件不进建议；最多 5 条", () => {
  const conditions = Array.from({ length: 7 }, (_, index) => ({
    index,
    text: `volume_ratio >= ${index}`,
    field: "volume_ratio",
    passed: index === 0 ? 5000 : 10 + index,
    missing: 0,
  }));
  const hints = relaxationHints(
    fact({ per_condition: conditions }),
    {
      where: {
        and: conditions.map((_, index) => ({ field: "volume_ratio", op: ">=", value: index })),
      },
    },
    fields,
  );
  assert.equal(hints.length, 5);
  assert.ok(!hints.some((hint) => hint.includes("只通过 5000/5000")));
});
