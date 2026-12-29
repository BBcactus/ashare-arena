import assert from "node:assert/strict";
import test from "node:test";

import {
  accountArchiveBlockReason,
  accountDailyPnlTotal,
  accountErrorMessage,
  adminContestAccountLocked,
  getAccountStatus,
  isContestAccount,
} from "./account-status.ts";

test("账户状态只使用服务端字段派生", () => {
  assert.equal(
    getAccountStatus({ archived: false, source: "personal" }).label,
    "个人",
  );
  assert.equal(
    getAccountStatus({ archived: false, source: "contest" }).label,
    "比赛（赛期内锁定）",
  );
  assert.equal(
    getAccountStatus({
      archived: false,
      source: "contest",
      contest_name: "春季赛",
    }).label,
    "比赛（春季赛，赛期内锁定）",
  );
  assert.equal(
    getAccountStatus({ archived: true, source: "personal" }).label,
    "已归档",
  );
});

test("账户操作错误码映射为可操作中文提示", () => {
  assert.match(accountErrorMessage("account.has_open_exposure"), /平仓并撤单/);
  assert.match(accountErrorMessage("account.has_records"), /流水记录/);
  assert.match(accountErrorMessage("account.has_balance"), /余额/);
  assert.match(accountErrorMessage("account.contest_rules"), /赛制指定/);
  assert.match(accountErrorMessage("unknown", "服务异常"), /服务异常/);
});

test("管理端归档/恢复/改规则对比赛账户禁用", () => {
  assert.equal(adminContestAccountLocked({ contest_id: 12 }), true);
  assert.equal(adminContestAccountLocked({ contest_id: null }), false);
  assert.equal(adminContestAccountLocked({ contest_id: null, is_contest: true }), true);
  // 评审 P3-v：legacy 行 source='contest' 但没有 contest_id，也要判为比赛户、禁用按钮。
  assert.equal(adminContestAccountLocked({ contest_id: null, source: "contest" }), true);
  assert.equal(adminContestAccountLocked({ source: "personal" }), false);
});

test("比赛账户判据统一：contest_id 或 source='contest'（列表分类/筛选同用）", () => {
  assert.equal(isContestAccount({ contest_id: 7 }), true);
  assert.equal(isContestAccount({ contest_id: null, source: "contest" }), true);
  assert.equal(isContestAccount({ contest_id: null, source: "personal" }), false);
  assert.equal(isContestAccount({ contest_id: null }), false);
});

test("归档入口：持仓全部卖出前禁用，比赛户始终由系统归档", () => {
  assert.match(
    accountArchiveBlockReason({ source: "personal", position_count: 1 })!,
    /全部卖出/,
  );
  assert.equal(
    accountArchiveBlockReason({ source: "personal", position_count: 0 }),
    null,
  );
  assert.match(
    accountArchiveBlockReason({ source: "contest", position_count: 0 })!,
    /系统/,
  );
  assert.match(
    accountArchiveBlockReason({ source: "personal", is_contest: true })!,
    /比赛/,
  );
});
test("无持仓缺省为零，真实已实现盈亏不因空仓被抹掉", () => {
  assert.equal(accountDailyPnlTotal([]), 0);
  assert.equal(accountDailyPnlTotal([{ position_count: 0 }]), 0);
  assert.equal(
    accountDailyPnlTotal([{ position_count: 0, today_pnl: -123.45 }]),
    -123.45,
  );
  assert.equal(accountDailyPnlTotal([{ position_count: 1 }]), null);
  assert.equal(
    accountDailyPnlTotal([
      { position_count: 0 },
      { position_count: 2, today_pnl: 100 },
    ]),
    100,
  );
});
