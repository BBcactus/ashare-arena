/**
 * 选股条件换算/渲染的回归测试（S5 一句话选股）。
 *
 * 纯逻辑，Node 24 直接跑（`npm test`）。重点是单位换算可逆——写错方向会把「涨幅小于 5%」
 * 变成「小于 0.05%」或「量比 2.34 倍」变成「234%」，而这类错误在页面上看不出来。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildScreenQuery,
  conditionIssue,
  conditionText,
  conditionsToWhere,
  currentSort,
  editableNumber,
  emptyReasonText,
  fieldUnavailableReason,
  formatConditionValue,
  localizeRelaxation,
  moveCondition,
  numberFromEditable,
  toggleSort,
} from "./screen-conditions.ts";
import type { ScreenCondition, ScreenFieldSpec } from "./screen-types.ts";

function spec(overrides: Partial<ScreenFieldSpec>): ScreenFieldSpec {
  return {
    name: "volume_ratio",
    label: "量比",
    category: "quote",
    category_label: "行情",
    type: "ratio",
    unit: "multiple",
    ops: ["=", "!=", ">", ">=", "<", "<=", "between"],
    phase: "P0",
    queryable: true,
    sortable: true,
    groupable: false,
    ...overrides,
  };
}

const ratioSpec = spec({ name: "change_pct_1d", label: "当日涨跌幅", unit: "ratio", type: "ratio" });
const moneySpec = spec({ name: "float_cap", label: "流通市值", unit: "yuan", type: "money" });
const boolSpec = spec({ name: "is_st", label: "是否 ST", unit: "none", type: "bool", ops: ["="] });
const boardSpec = spec({
  name: "board",
  label: "交易板块",
  unit: "none",
  type: "enum",
  ops: ["in", "not_in", "=", "!="],
  params: { enum: ["main", "gem", "star", "bj"] },
  sortable: false,
});

test("ratio 换算可逆：0.05 ↔ 输入框 5（百分数）", () => {
  assert.equal(editableNumber("ratio", 0.05), "5");
  assert.equal(numberFromEditable("ratio", "5"), 0.05);
  assert.equal(editableNumber("ratio", 0.0313), "3.13");
});

test("multiple 不乘 100：量比 2.34 显示 2.34 倍", () => {
  assert.equal(editableNumber("multiple", 2.34), "2.34");
  assert.equal(numberFromEditable("multiple", "2.34"), 2.34);
  assert.equal(formatConditionValue(spec({}), 2.34), "2.34 倍");
});

test("金额输入用元（不缩写），条件文本才按万/亿缩写", () => {
  assert.equal(editableNumber("yuan", 5e9), "5000000000");
  assert.equal(numberFromEditable("yuan", "5000000000"), 5e9);
  assert.equal(formatConditionValue(moneySpec, 5e9), "50 亿元");
  assert.equal(formatConditionValue(moneySpec, 2e7), "2000 万元");
  // 股价也是 yuan：9.88 元不能显示成 0.0000001 亿，也不能被输入框除以 1e8。
  const priceSpec = spec({ name: "close", label: "收盘价", unit: "yuan", type: "money" });
  assert.equal(editableNumber("yuan", 9.88), "9.88");
  assert.equal(formatConditionValue(priceSpec, 9.88), "9.88 元");
});

test("空输入/非法输入返回 null（交给 conditionIssue 拦查询）", () => {
  assert.equal(numberFromEditable("ratio", ""), null);
  assert.equal(numberFromEditable("ratio", "  "), null);
  assert.equal(numberFromEditable("ratio", "abc"), null);
});

test("条件文本：板块枚举与布尔值走人读标签", () => {
  assert.equal(
    conditionText(ratioSpec, { field: "change_pct_1d", op: "<", value: 0.05 }),
    "当日涨跌幅 < 5%",
  );
  assert.equal(
    conditionText(boardSpec, { field: "board", op: "=", value: "main" }),
    "交易板块 = 主板",
  );
  assert.equal(
    conditionText(boolSpec, { field: "is_st", op: "=", value: false }),
    "是否 ST = 否",
  );
});

test("字段对字段条件：右值取目录 label，系数与振幅上限进文本", () => {
  const fields = new Map<string, ScreenFieldSpec>([
    ["close", spec({ name: "close", label: "收盘价", unit: "yuan", type: "money" })],
    ["ma5", spec({ name: "ma5", label: "5日均线", unit: "yuan", type: "money", ops: ["=", "!=", ">", ">=", "<", "<="] })],
    ["volume", spec({ name: "volume", label: "成交量", unit: "shares", type: "int" })],
    ["vol_ma5", spec({ name: "vol_ma5", label: "5日均量", unit: "shares", type: "int" })],
    ["box_days_20", spec({ name: "box_days_20", label: "20日箱体天数", unit: "days", type: "int", params: { amp_cap: 0.15 } })],
  ]);
  const closeSpec = fields.get("close");
  assert.equal(
    conditionText(closeSpec, { field: "close", op: ">=", value: 1, expr: "ma5" }, fields),
    "收盘价 ≥ 5日均线",
  );
  assert.equal(
    conditionText(fields.get("volume"), { field: "volume", op: "<=", value: 0.6, expr: "vol_ma5" }, fields),
    "成交量 ≤ 5日均量 × 0.6",
  );
  assert.equal(
    conditionText(fields.get("box_days_20"), { field: "box_days_20", op: ">=", value: 3, amp_cap: 0.12 }),
    "20日箱体天数 ≥ 3 天（振幅上限 12%）",
  );
  assert.deepEqual(
    conditionsToWhere([
      { field: "close", op: ">=", value: 1, expr: "ma5" },
      { field: "box_days_20", op: ">=", value: 3, amp_cap: 0.12 },
    ]),
    {
      and: [
        { field: "close", op: ">=", value: 1, expr: "ma5" },
        { field: "box_days_20", op: ">=", value: 3, amp_cap: 0.12 },
      ],
    },
  );
});

test("字段对字段条件校验：算子、系数、振幅上限", () => {
  const closeSpec = spec({ name: "close", label: "收盘价", unit: "yuan", type: "money" });
  const boxSpec = spec({ name: "box_days_20", label: "20日箱体天数", type: "int", unit: "days", params: { amp_cap: 0.15 } });
  assert.equal(conditionIssue(closeSpec, { field: "close", op: ">=", value: 1, expr: "ma5" }), null);
  assert.match(
    conditionIssue(closeSpec, { field: "close", op: "between", value: [1, 2], expr: "ma5" }) ?? "",
    /只支持/,
  );
  assert.match(
    conditionIssue(closeSpec, { field: "close", op: ">=", value: 0, expr: "ma5" }) ?? "",
    /系数必须大于 0/,
  );
  assert.equal(conditionIssue(boxSpec, { field: "box_days_20", op: ">=", value: 3, amp_cap: 0.12 }), null);
  assert.match(
    conditionIssue(boxSpec, { field: "box_days_20", op: ">=", value: 3, amp_cap: 1.2 }) ?? "",
    /0–100%/,
  );
  assert.match(
    conditionIssue(closeSpec, { field: "close", op: ">=", value: 3, amp_cap: 0.12 }) ?? "",
    /不支持振幅上限/,
  );
});

test("where 重建：只保留 field/op/value，AND 包一层", () => {
  const conditions: ScreenCondition[] = [
    { field: "volume_ratio", op: ">=", value: 2, text: "量比大于2" },
    { field: "change_pct_1d", op: "<", value: 0.05 },
  ];
  assert.deepEqual(conditionsToWhere(conditions), {
    and: [
      { field: "volume_ratio", op: ">=", value: 2 },
      { field: "change_pct_1d", op: "<", value: 0.05 },
    ],
  });
});

test("buildScreenQuery：保留 agent 的 trade_date/order_by，替换 where、limit 默认 50", () => {
  const query = buildScreenQuery(
    { trade_date: "2026-12-09", order_by: [["change_pct_1d", "desc"]], where: { and: [] } },
    [{ field: "volume_ratio", op: ">=", value: 2 }],
  );
  assert.deepEqual(query, {
    trade_date: "2026-12-09",
    order_by: [["change_pct_1d", "desc"]],
    limit: 50,
    where: { and: [{ field: "volume_ratio", op: ">=", value: 2 }] },
  });
});

test("buildScreenQuery：板块字段带上 sector_kind，不选板块字段时不污染查询", () => {
  const conditions = [{ field: "sector_change_pct", op: "<", value: -0.02 }];
  const withKind = buildScreenQuery(null, conditions, "and", "industry");
  assert.equal(withKind.sector_kind, "industry");
  const withoutKind = buildScreenQuery({ sector_kind: "concept" }, conditions);
  assert.equal("sector_kind" in withoutKind, false);
});

test("conditionIssue 拒绝目录外/P2/空值字段，合法条件放行", () => {
  assert.equal(conditionIssue(ratioSpec, { field: "change_pct_1d", op: "<", value: 0.05 }), null);
  assert.equal(conditionIssue(undefined, { field: "macd_dif", op: ">", value: 0 }), "目录里没有字段 macd_dif");
  assert.equal(
    conditionIssue(spec({ phase: "P2" }), { field: "kdj_k", op: ">", value: 80 }),
    "量比 暂不可筛选",
  );
  assert.equal(conditionIssue(ratioSpec, { field: "change_pct_1d", op: "<", value: null }), "当日涨跌幅 缺少参数");
});

test("排序：同列切换升降序，换列从降序起", () => {
  assert.deepEqual(toggleSort({}, "change_pct_1d"), [["change_pct_1d", "desc"]]);
  assert.deepEqual(
    toggleSort({ order_by: [["change_pct_1d", "desc"]] }, "change_pct_1d"),
    [["change_pct_1d", "asc"]],
  );
  assert.deepEqual(
    toggleSort({ order_by: [["change_pct_1d", "desc"]] }, "volume_ratio"),
    [["volume_ratio", "desc"]],
  );
  assert.deepEqual(currentSort({ order_by: [["volume_ratio", "asc"]] }), {
    column: "volume_ratio",
    direction: "asc",
  });
});

test("空结果文案：错误码映射成人话，不出现「0 只」", () => {
  assert.equal(emptyReasonText("filter.too_strict"), "没有股票满足全部条件");
  assert.equal(emptyReasonText("data.not_ready"), "当日行情还没就绪，稍后再查");
  assert.equal(emptyReasonText(null), "没有命中的股票");
  assert.ok(!emptyReasonText("filter.too_strict").includes("0 只"));
});

test("字段可用性：P1/P2 与不可筛选字段被拒，原因可读", () => {
  assert.equal(fieldUnavailableReason(spec({})), null);
  assert.equal(fieldUnavailableReason(spec({ phase: "P2" })), "P2 暂不可用");
  // S8/S9/S10 的 P1 字段已可查询：只有 P2 与不可筛选才置灰。
  assert.equal(fieldUnavailableReason(spec({ phase: "P1" })), null);
  assert.equal(fieldUnavailableReason(spec({ queryable: false })), "不可筛选");
  // P2 优先报阶段，用户先知道「没上线」而不是「不能筛」。
  assert.equal(fieldUnavailableReason(spec({ phase: "P2", queryable: false })), "P2 暂不可用");
});

test("P1 字段可组条件：conditionIssue 放行 phase=P1", () => {
  const p1 = spec({
    name: "lhb_inst_net_20",
    label: "近 20 日龙虎榜机构净买",
    phase: "P1",
    type: "money",
    unit: "yuan",
  });
  assert.equal(
    conditionIssue(p1, { field: "lhb_inst_net_20", op: ">", value: 0 }),
    null,
  );
});

test("多条件 and/or：or 直接换组键，空组仍是 and", () => {
  const conditions = [
    { field: "volume_ratio", op: ">=", value: 2 },
    { field: "change_pct_1d", op: "<", value: 0.05 },
  ];
  assert.deepEqual(conditionsToWhere(conditions, "or"), {
    or: [
      { field: "volume_ratio", op: ">=", value: 2 },
      { field: "change_pct_1d", op: "<", value: 0.05 },
    ],
  });
  assert.deepEqual(conditionsToWhere([], "or"), { or: [] });
  assert.deepEqual(
    buildScreenQuery({ trade_date: "2026-12-09" }, conditions, "or"),
    {
      trade_date: "2026-12-09",
      limit: 50,
      where: {
        or: [
          { field: "volume_ratio", op: ">=", value: 2 },
          { field: "change_pct_1d", op: "<", value: 0.05 },
        ],
      },
    },
  );
});

test("moveCondition 上移/下移；越界返回原数组（不产生空洞）", () => {
  const conditions: ScreenCondition[] = [
    { field: "volume_ratio", op: ">=", value: 2 },
    { field: "change_pct_1d", op: "<", value: 0.05 },
    { field: "turnover_rate", op: ">", value: 0.03 },
  ];
  assert.deepEqual(
    moveCondition(conditions, 1, -1).map((condition) => condition.field),
    ["change_pct_1d", "volume_ratio", "turnover_rate"],
  );
  assert.deepEqual(
    moveCondition(conditions, 0, 1).map((condition) => condition.field),
    ["change_pct_1d", "volume_ratio", "turnover_rate"],
  );
  assert.equal(moveCondition(conditions, 0, -1), conditions);
  assert.equal(moveCondition(conditions, 2, 1), conditions);
});

test("localizeRelaxation：英文字段名换中文 label，算子换符号，边界不误伤", () => {
  const specs = [
    spec({}),
    spec({ name: "volume_ratio_ma", label: "量比均线" }),
  ];
  assert.equal(
    localizeRelaxation("放宽 volume_ratio：当前 volume_ratio >= 3 只通过 12/5931", specs),
    "放宽 量比：当前 量比 ≥ 3 只通过 12/5931",
  );
  assert.equal(
    localizeRelaxation("放宽 volume_ratio：当前 volume_ratio <= 3", specs),
    "放宽 量比：当前 量比 ≤ 3",
  );
  // 长字段名优先 + 词边界：`volume_ratio_ma` 不会被拆成「量比_ma」。
  assert.equal(localizeRelaxation("当前 volume_ratio_ma > 1", specs), "当前 量比均线 > 1");
});
