import assert from "node:assert/strict";
import { test } from "node:test";

import type { TradeScope } from "@/lib/account-scope";
import { orderSubmitReason } from "./order-submit-reason.ts";

const scope = { accountId: 1, agentId: 2 } as unknown as TradeScope;
const base = { scope, code: "600000", price: "10.00", qty: "100", pending: false };

test("限价与数量齐全时才允许提交", () => {
  assert.equal(orderSubmitReason(base), null);
});

test("空表单给出下一步，而不是只说不能提交", () => {
  assert.equal(orderSubmitReason({ ...base, code: "" }), "请填写 6 位股票代码");
});

test("代码位数不对时说明是 6 位数字", () => {
  assert.equal(orderSubmitReason({ ...base, code: "60000" }), "股票代码需为 6 位数字");
  assert.equal(orderSubmitReason({ ...base, code: "60000a" }), "股票代码需为 6 位数字");
});

test("限价为空、为零或非数字都归为同一条原因", () => {
  for (const price of ["", "0", "0.00", "abc", "-1"]) {
    assert.equal(orderSubmitReason({ ...base, price }), "限价需大于 0", price);
  }
});

test("数量必须为正整数", () => {
  for (const qty of ["", "0", "-100", "1.5", "abc"]) {
    assert.equal(orderSubmitReason({ ...base, qty }), "数量需为大于 0 的整数", qty);
  }
});

test("提交中禁用按钮并说明正在提交", () => {
  assert.equal(orderSubmitReason({ ...base, pending: true }), "正在提交，请稍候");
});

test("账户未绑定 agent 时由作用域说明承载，不重复一条同义原因", () => {
  assert.equal(orderSubmitReason({ ...base, scope: null }), null);
});

test("字段顺序固定：先代码，再限价，最后数量", () => {
  assert.equal(
    orderSubmitReason({ ...base, code: "", price: "", qty: "" }),
    "请填写 6 位股票代码",
  );
  assert.equal(
    orderSubmitReason({ ...base, price: "", qty: "" }),
    "限价需大于 0",
  );
});
