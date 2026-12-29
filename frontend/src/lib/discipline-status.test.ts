/**
 * 纪律/习惯状态口径：建议不等于生效约束，停用/缺失规则不算限制委托。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  disciplineStanding,
  formatDisciplineSummary,
  summarizeDisciplines,
} from "./discipline-status.ts";
import type { DisciplineStatusItem } from "./discipline-status.ts";

function item(overrides: Partial<DisciplineStatusItem> = {}): DisciplineStatusItem {
  return {
    kind: "core_reminder",
    status: "active",
    effective: true,
    expired: false,
    source: "owner",
    confirmed_by: "owner-1",
    rule: null,
    rule_missing: false,
    ...overrides,
  };
}

test("未确认复盘建议是待确认建议，不是生效也不是约束", () => {
  const standing = disciplineStanding(
    item({
      kind: "review_suggestion",
      source: "review",
      confirmed_by: null,
      effective: true,
    }),
  );
  assert.equal(standing.key, "pending_suggestion");
  assert.equal(standing.label, "待确认建议");
  assert.equal(standing.pending, true);
  assert.equal(standing.restrictsOrders, false);
});

test("核心提醒与已确认建议都仅作提醒", () => {
  for (const candidate of [
    item({ kind: "core_reminder" }),
    item({ kind: "review_suggestion", source: "review", confirmed_by: "owner-1" }),
  ]) {
    const standing = disciplineStanding(candidate);
    assert.equal(standing.key, "reminder");
    assert.equal(standing.label, "仅作提醒");
    assert.equal(standing.restrictsOrders, false);
  }
});

test("检查习惯标自动检查，未确认时注明待确认", () => {
  const ok = disciplineStanding(item({ kind: "check_habit" }));
  assert.equal(ok.key, "auto_check");
  assert.equal(ok.label, "自动检查");
  assert.equal(ok.pending, false);
  assert.equal(ok.restrictsOrders, false);

  const pending = disciplineStanding(
    item({ kind: "check_habit", source: "review", confirmed_by: null }),
  );
  assert.equal(pending.label, "自动检查 · 待确认");
  assert.equal(pending.pending, true);
});

test("只有引用启用中规则的已确认约束才限制委托", () => {
  const active = disciplineStanding(
    item({
      kind: "active_constraint",
      rule: { enabled: true },
    }),
  );
  assert.equal(active.key, "constraint");
  assert.equal(active.label, "已确认约束");
  assert.equal(active.restrictsOrders, true);
  assert.equal(active.inactive, false);

  const disabled = disciplineStanding(
    item({ kind: "active_constraint", rule: { enabled: false } }),
  );
  assert.equal(disabled.key, "constraint_rule_disabled");
  assert.equal(disabled.label, "规则已停用");
  assert.equal(disabled.restrictsOrders, false);
  assert.equal(disabled.inactive, true);

  const missing = disciplineStanding(
    item({ kind: "active_constraint", rule: null, rule_missing: true }),
  );
  assert.equal(missing.key, "constraint_rule_missing");
  assert.equal(missing.label, "规则缺失");
  assert.equal(missing.restrictsOrders, false);
  assert.equal(missing.inactive, true);
});

test("撤销 / 过期 / 已替代一律失效", () => {
  assert.equal(disciplineStanding(item({ status: "withdrawn" })).label, "已撤销");
  assert.equal(disciplineStanding(item({ expired: true })).label, "已过期");
  assert.equal(disciplineStanding(item({ effective: false })).label, "已替代");
  for (const candidate of [
    item({ status: "withdrawn" }),
    item({ expired: true }),
    item({ effective: false }),
  ]) {
    const standing = disciplineStanding(candidate);
    assert.equal(standing.inactive, true);
    assert.equal(standing.restrictsOrders, false);
  }
});

test("后台汇总不把待确认建议计入已确认约束或生效", () => {
  const items = [
    item({ kind: "review_suggestion", source: "review", confirmed_by: null }),
    item({ kind: "review_suggestion", source: "review", confirmed_by: null }),
    item({ kind: "check_habit", source: "review", confirmed_by: null }),
    item({ kind: "active_constraint", rule: { enabled: true } }),
  ];
  assert.deepEqual(summarizeDisciplines(items), {
    constraints: 1,
    autoChecks: 0,
    reminders: 0,
    pending: 3,
    inactive: 0,
  });
  assert.equal(
    formatDisciplineSummary(items),
    "已确认约束 1 · 待确认 3",
  );
});

test("打回 / 反例暂停 / 未确认候选都不算生效", () => {
  const rejected = disciplineStanding(item({ status: "rejected" }));
  assert.equal(rejected.key, "rejected");
  assert.equal(rejected.label, "已打回");
  assert.equal(rejected.inactive, true);

  const suspended = disciplineStanding(
    item({ kind: "check_habit", status: "active", suspended: true }),
  );
  assert.equal(suspended.key, "suspended");
  assert.equal(suspended.label, "反例暂停");
  assert.equal(suspended.inactive, true);
  assert.equal(suspended.restrictsOrders, false);

  const candidate = disciplineStanding(
    item({ kind: "check_habit", source: "review", confirmed_by: null, pending: true }),
  );
  assert.equal(candidate.key, "pending_constraint");
  assert.equal(candidate.pending, true);
});

test("确认级别优先于 source：user_explicit 可直接生效，agent_inferred 仍是候选", () => {
  const explicit = disciplineStanding(
    item({ kind: "core_reminder", source: "owner", confirmation_level: "user_explicit" }),
  );
  assert.equal(explicit.key, "reminder");
  assert.equal(explicit.pending, false);

  const inferred = disciplineStanding(
    item({
      kind: "active_constraint",
      source: "review",
      confirmed_by: null,
      confirmation_level: "agent_inferred",
      rule: { enabled: true },
    }),
  );
  assert.equal(inferred.key, "pending_constraint");
  assert.equal(inferred.restrictsOrders, false);
});
