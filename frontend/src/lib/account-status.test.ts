import assert from "node:assert/strict";
import test from "node:test";

import { accountErrorMessage, getAccountStatus } from "./account-status.ts";

test("账户状态只使用服务端字段派生", () => {
  assert.equal(getAccountStatus({ archived: false, source: "personal" }).label, "个人");
  assert.equal(getAccountStatus({ archived: false, source: "contest" }).label, "比赛（赛期内锁定）");
  assert.equal(
    getAccountStatus({ archived: false, source: "contest", contest_name: "春季赛" }).label,
    "比赛（春季赛，赛期内锁定）",
  );
  assert.equal(getAccountStatus({ archived: true, source: "personal" }).label, "已归档");
});

test("账户操作错误码映射为可操作中文提示", () => {
  assert.match(accountErrorMessage("account.has_open_exposure"), /平仓并撤单/);
  assert.match(accountErrorMessage("account.has_records"), /流水记录/);
  assert.match(accountErrorMessage("account.has_balance"), /余额/);
  assert.match(accountErrorMessage("unknown", "服务异常"), /服务异常/);
});
