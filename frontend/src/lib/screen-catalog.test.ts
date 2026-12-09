/**
 * 字段目录浏览器纯逻辑测试（S11）：搜索 / 阶段筛选 / 分组 / 类型标签。
 * 目录来自后端，这里只锁「怎么摆给人看」的规则。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  fieldMatches,
  fieldMetaLabel,
  fieldTypeLabel,
  filterCatalogFields,
  groupCatalogFields,
  phaseLabel,
} from "./screen-catalog.ts";
import type { ScreenFieldSpec } from "./screen-types.ts";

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

const ratioSpec = spec({ name: "change_pct_1d", label: "当日涨跌幅", unit: "ratio" });
const moneySpec = spec({
  name: "float_cap",
  label: "流通市值",
  unit: "yuan",
  type: "money",
  category: "valuation",
  category_label: "估值",
});
const lhbSpec = spec({
  name: "lhb_inst_net_20",
  label: "近 20 日龙虎榜机构净买",
  category: "lhb",
  category_label: "龙虎榜",
  phase: "P1",
  type: "money",
  unit: "yuan",
  params: { window: 20 },
  description: "机构专用席位净买入合计",
});

test("类型标签：比例带 %、倍数不带 %、金额说金额", () => {
  assert.equal(fieldTypeLabel(ratioSpec), "比例 %");
  assert.equal(fieldTypeLabel(spec({})), "倍数");
  assert.equal(fieldTypeLabel(moneySpec), "金额");
});

test("元信息：P1 数字窗口显示「近 20 日 · 金额」", () => {
  assert.equal(fieldMetaLabel(lhbSpec), "近 20 日 · 金额");
  assert.equal(
    fieldMetaLabel(spec({ params: { window: { default: 5, max: 60 } } })),
    "近 5 日 · 倍数",
  );
});

test("搜索：字段名 / 中文标签 / 分类 / 描述都能命中，忽略大小写", () => {
  assert.equal(fieldMatches(lhbSpec, "lhb"), true);
  assert.equal(fieldMatches(lhbSpec, "龙虎榜"), true);
  assert.equal(fieldMatches(lhbSpec, "机构专用"), true);
  assert.equal(fieldMatches(lhbSpec, "MACD"), false);
  assert.equal(fieldMatches(lhbSpec, "  "), true);
});

test("阶段筛选：全部/P0/P1 各取各的，搜索与阶段叠加", () => {
  const fields = [spec({}), ratioSpec, lhbSpec];
  assert.equal(filterCatalogFields(fields, "", "all").length, 3);
  assert.deepEqual(
    filterCatalogFields(fields, "", "P1").map((item) => item.name),
    ["lhb_inst_net_20"],
  );
  assert.deepEqual(
    filterCatalogFields(fields, "龙虎", "P0"),
    [],
  );
});

test("分组：按 category_label 聚合且保持目录顺序", () => {
  const groups = groupCatalogFields([spec({}), ratioSpec, moneySpec, lhbSpec]);
  assert.deepEqual(
    groups.map((group) => [group.label, group.fields.length]),
    [
      ["行情", 2],
      ["估值", 1],
      ["龙虎榜", 1],
    ],
  );
});

test("阶段角标：基础/扩展/规划", () => {
  assert.equal(phaseLabel("P0"), "基础");
  assert.equal(phaseLabel("P1"), "扩展");
  assert.equal(phaseLabel("P2"), "规划");
});
