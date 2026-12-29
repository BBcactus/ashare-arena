import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  EMPTY_TRIAL_BUDGET_FORM,
  buildCreateInput,
  buildUpdateInput,
  toDatetimeLocal,
  trialBudgetFormFromBudget,
} from "./trial-budget-form.ts";
import type { TrialBudget } from "./trial-budget-types.ts";

function budget(overrides: Partial<TrialBudget> = {}): TrialBudget {
  return {
    id: 1,
    account_id: "11111111-1111-1111-1111-111111111111",
    agent_id: "22222222-2222-2222-2222-222222222222",
    user_id: null,
    playbook_key: "daban",
    playbook_version: 2,
    name: "首板小仓试错",
    status: "active",
    baseline_equity: 100000,
    baseline_as_of: "2026-12-01T01:30:00+00:00",
    max_loss_per_trade: 300,
    max_daily_loss: 800,
    max_cumulative_loss: null,
    max_drawdown_pct: 0.15,
    max_position_pct: 0.2,
    max_trades_total: 20,
    max_trades_per_day: 2,
    deadline_at: null,
    status_reason: null,
    trigger_evidence: {},
    status_changed_at: null,
    idempotency_key: null,
    created_by_type: "agent",
    created_by_id: "agent:1",
    created_at: "2026-12-01T01:30:00+00:00",
    updated_at: "2026-12-01T01:30:00+00:00",
    is_active: true,
    ...overrides,
  };
}

test("create input: 百分比输入转比率，空串转 null，期限转 ISO", () => {
  const form = {
    ...EMPTY_TRIAL_BUDGET_FORM,
    account_id: "11111111-1111-1111-1111-111111111111",
    playbook_key: "daban",
    name: "  小仓试错 ",
    max_drawdown_pct: "15",
    max_position_pct: "20",
    deadline_at: "2026-12-31T15:00",
  };
  const built = buildCreateInput(form);
  assert.notEqual(typeof built, "string");
  if (typeof built === "string") return;
  assert.equal(built.name, "小仓试错");
  assert.equal(built.max_drawdown_pct, 0.15);
  assert.equal(built.max_position_pct, 0.2);
  assert.equal(built.max_loss_per_trade, null);
  assert.equal(built.deadline_at, new Date("2026-12-31T15:00").toISOString());
});

test("create input: 仅期限也算一条限制，没有任何限制时拦截", () => {
  const base = {
    ...EMPTY_TRIAL_BUDGET_FORM,
    account_id: "11111111-1111-1111-1111-111111111111",
    playbook_key: "daban",
    name: "仅期限",
  };
  const onlyDeadline = buildCreateInput({
    ...base,
    deadline_at: "2026-12-31T15:00",
  });
  assert.notEqual(typeof onlyDeadline, "string");
  const empty = buildCreateInput(base);
  assert.equal(typeof empty, "string");
});

test("update input: 未改字段不提交；清空走 clear_fields；至少留一条限制", () => {
  const current = budget();
  const form = trialBudgetFormFromBudget(current);
  assert.equal(buildUpdateInput(form, current), "未修改任何字段");

  const cleared = buildUpdateInput(
    { ...form, max_cumulative_loss: "" },
    current
  );
  // 空串 vs 初始 null 不算改动
  assert.equal(cleared, "未修改任何字段");

  const clearDaily = buildUpdateInput({ ...form, max_daily_loss: "" }, current);
  assert.notEqual(typeof clearDaily, "string");
  if (typeof clearDaily !== "string") {
    assert.deepEqual(clearDaily.clear_fields, ["max_daily_loss"]);
    assert.equal(clearDaily.max_daily_loss, undefined);
  }

  const changeRatio = buildUpdateInput(
    { ...form, max_drawdown_pct: "12.5" },
    current
  );
  assert.notEqual(typeof changeRatio, "string");
  if (typeof changeRatio !== "string") {
    assert.equal(changeRatio.max_drawdown_pct, 0.125);
  }

  const allCleared = buildUpdateInput(
    {
      ...form,
      max_loss_per_trade: "",
      max_daily_loss: "",
      max_drawdown_pct: "",
      max_position_pct: "",
      max_trades_total: "",
      max_trades_per_day: "",
    },
    current
  );
  assert.equal(typeof allCleared, "string");
});

test("update input: 打法版本不能清空，但可修改；期限可编辑/清空", () => {
  const current = budget();
  const form = trialBudgetFormFromBudget(current);
  const blankVersion = buildUpdateInput(
    { ...form, playbook_version: "" },
    current
  );
  assert.equal(blankVersion, "打法版本不能清空，需为整数");
  const bumped = buildUpdateInput({ ...form, playbook_version: "3" }, current);
  assert.notEqual(typeof bumped, "string");
  if (typeof bumped !== "string") assert.equal(bumped.playbook_version, 3);

  const withDeadline = budget({ deadline_at: "2026-12-31T07:00:00+00:00" });
  const deadlineForm = trialBudgetFormFromBudget(withDeadline);
  assert.notEqual(deadlineForm.deadline_at, "");
  const clearedDeadline = buildUpdateInput(
    { ...deadlineForm, deadline_at: "" },
    withDeadline
  );
  assert.notEqual(typeof clearedDeadline, "string");
  if (typeof clearedDeadline !== "string") {
    assert.deepEqual(clearedDeadline.clear_fields, ["deadline_at"]);
  }
});

test("toDatetimeLocal 往返保持本地墙上时间", () => {
  const local = new Date(2026, 11, 31, 14, 5);
  assert.equal(toDatetimeLocal(local.toISOString()), "2026-12-31T14:05");
  assert.equal(toDatetimeLocal(null), "");
});

test("页面回归：评价原因渲染 message；期望按百分点；暂停/退役需原因且退役二次确认", () => {
  const page = readFileSync(
    new URL("../pages/TrialBudgetsPage.tsx", import.meta.url),
    "utf8"
  );
  assert.match(page, /reason\.message/);
  assert.doesNotMatch(page, /reason\.text/);
  assert.match(page, /formatPercent\(selected\.metrics\.expectancy_pct\)/);
  assert.doesNotMatch(
    page,
    /formatRatioPct\(selected\.metrics\.(expectancy_pct|win_rate)\)/
  );
  assert.match(page, /actionReason\.trim\(\)\.length === 0/);
  assert.match(page, /setConfirmRetire\(true\)/);
  assert.match(page, /退役后该试验预算不可恢复/);
});

test("Me 页与后台计数用接口 total，后台分页用 offset/has_more", () => {
  const me = readFileSync(
    new URL("../pages/MePage.tsx", import.meta.url),
    "utf8"
  );
  assert.match(me, /trialBudgets\.data\?\.fact\?\.total/);
  const admin = readFileSync(
    new URL("../admin-v2/pages/strategy/AdminTrialBudgetTab.tsx", import.meta.url),
    "utf8"
  );
  assert.match(admin, /budgetsQuery\.data\?\.fact\?\.total/);
  assert.match(admin, /offset/);
  assert.match(admin, /has_more/);
});
