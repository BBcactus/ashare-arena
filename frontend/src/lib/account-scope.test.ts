import { fixtureId } from "./test-identity.ts";
/**
 * 账户详情页作用域的回归测试（item 154）。
 *
 * 用 Node 内置 test runner，不新增依赖（这个仓库没有前端测试框架）：
 * Node 24 直接执行 `.ts`，靠类型擦除，所以这里只能写纯逻辑、不能有 TS 装饰器之类。
 * 跑法：`npm test`。
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { accountTradeScope } from "./account-scope.ts";

test("账户绑定了 agent：作用域 = 账户 + 绑定的 agent", () => {
  assert.deepEqual(accountTradeScope({ account_id: fixtureId(9), bound_agent_id: fixtureId(3) }), {
    accountId: fixtureId(9),
    agentId: fixtureId(3),
  });
});

test("账户没绑定 agent：返回 null（查不了），不退化成「不带 agent」去读默认账户", () => {
  assert.equal(accountTradeScope({ account_id: fixtureId(9), bound_agent_id: null }), null);
});

test("账户还没加载出来（undefined / null）：返回 null，查询先不发", () => {
  assert.equal(accountTradeScope(undefined), null);
  assert.equal(accountTradeScope(null), null);
});
