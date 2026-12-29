/**
 * agent 自设规则的中文读数（审计缺口 #6 的用户端/后台感知面）。
 *
 * 规则参数是 `Record<string, unknown>`，界面不能直接摊 JSON；这里钉住「每条规则读成
 * 什么人话」，尤其是板块——`forbid_board_buy` 按代码判板块，ST 不是板块，不能被读成
 * 「不买 ST 板块」。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  BOARD_LABEL,
  RULE_TYPE_LABEL,
  describeRule,
  describeRuleAccountScope,
} from "./trade-rule-format.ts";
import type { TradeRule } from "./trade-rule-format.ts";

function rule(rule_type: string, params: Record<string, unknown> = {}): TradeRule {
  return {
    id: 1,
    agent_id: "11111111-1111-1111-1111-111111111111",
    rule_type,
    label: RULE_TYPE_LABEL[rule_type] ?? rule_type,
    params,
    enabled: true,
    source: "agent",
    note: "",
    created_at: null,
  };
}

test("九种规则各有自己的读数，不落回 JSON", () => {
  assert.equal(
    describeRule(rule("max_position_pct", { max_pct: 20 })),
    "单票不超过权益 20%",
  );
  assert.equal(describeRule(rule("no_buy_after_limit_up")), "到涨停价不再买入");
  assert.equal(
    describeRule(rule("stop_loss", { pct: 8 })),
    "持仓跌破成本 8% 不再加仓",
  );
  assert.equal(
    describeRule(rule("max_orders_per_day", { max_orders: 3 })),
    "当日最多 3 笔委托（全部账户合计）",
  );
  assert.equal(
    describeRule(rule("require_limit_up_within", { days: 60, min_times: 1, account_ids: [] })),
    "近 60 个已结束交易日收盘涨停 ≥1 次才可买入；资料不足待核实（未指定账户，不生效）",
  );
  assert.equal(
    describeRule(rule("require_limit_up_within", { days: 60, min_times: 1 })),
    "近 60 个已结束交易日收盘涨停 ≥1 次才可买入；资料不足待核实（未指定账户，不生效）",
  );
  assert.equal(
    describeRule(
      rule("require_limit_up_within", {
        days: 30,
        min_times: 2,
        account_ids: ["a", "b"],
      }),
    ),
    "近 30 个已结束交易日收盘涨停 ≥2 次才可买入；资料不足待核实（仅 2 个指定账户）",
  );
  assert.equal(
    describeRule(rule("min_order_amount", { min_amount: 2000 })),
    "单笔买入金额不少于 2000 元",
  );
  assert.equal(
    describeRule(rule("buy_time_window", { start: "09:30", end: "11:30" })),
    "仅北京时间 09:30–11:30 可买入",
  );
  assert.equal(
    describeRule(rule("min_sell_amount", { min_amount: 1000.5 })),
    "单笔卖出金额不少于 1000.5 元",
  );
  assert.equal(RULE_TYPE_LABEL.require_limit_up_within, "近N日收盘涨停必要条件");
  assert.equal(RULE_TYPE_LABEL.min_order_amount, "单笔买入金额下限");
  assert.equal(RULE_TYPE_LABEL.buy_time_window, "买入时间窗");
  assert.equal(RULE_TYPE_LABEL.min_sell_amount, "单笔卖出金额下限");
  assert.equal(RULE_TYPE_LABEL.no_buy_if_limit_up_within, undefined);
});

test("板块禁买把代码翻成中文，多板块按序拼", () => {
  assert.equal(
    describeRule(rule("forbid_board_buy", { boards: ["gem", "star"] })),
    "不买 创业板、科创板",
  );
  // 后端收中文板块名也收代码；展示层两种都要能读
  assert.equal(
    describeRule(rule("forbid_board_buy", { boards: ["创业板"] })),
    "不买 创业板",
  );
  assert.equal(
    describeRule(rule("forbid_board_buy", { boards: [] })),
    "不买指定板块",
  );
});

test("板块词表只有四个板块，ST 是戴帽状态不在这里", () => {
  assert.deepEqual(Object.keys(BOARD_LABEL).sort(), ["bse", "gem", "main", "star"]);
  assert.ok(!Object.values(BOARD_LABEL).includes("ST"));
});

test("作用账户读数区分有效绑定与已解绑历史，不扩大作用范围", () => {
  const base = rule("require_limit_up_within", {
    days: 60,
    min_times: 1,
    account_ids: ["11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"],
  });
  assert.equal(
    describeRuleAccountScope(base, [
      { account_id: "11111111-1111-1111-1111-111111111111", name: "主账户" },
    ]),
    "作用账户：主账户、已解绑账户 22222222（不生效）；当前生效 1 个，已失效 1 个",
  );
  assert.equal(
    describeRuleAccountScope(
      rule("require_limit_up_within", { account_ids: ["22222222-2222-2222-2222-222222222222"] }),
      [{ account_id: "11111111-1111-1111-1111-111111111111", name: "主账户" }],
    ),
    "作用账户：已解绑账户 22222222（不生效）；均已解绑，当前不生效",
  );
  assert.equal(describeRuleAccountScope(rule("stop_loss", { pct: 8 }), []), null);
});
