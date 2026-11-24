/**
 * 计划状态时间线的展示口径（Node 原生 `node:test` + type stripping）。
 *
 * 跑法：`cd frontend && node --test src/lib/plan-history.test.ts`
 * 后端按时间升序给历史；这里钉住「创建没有 from」「谁触发的」「24 小时内算刚变过」。
 */
import assert from "node:assert/strict";
import test from "node:test";

import { planHistoryRows, planRecentlyChanged } from "./plan-history.ts";
import type { AgentPlanHistoryEntry } from "./user-auth.ts";

const NOW = Date.parse("2026-11-24T12:00:00+08:00");

function entry(overrides: Partial<AgentPlanHistoryEntry>): AgentPlanHistoryEntry {
  return {
    from: null,
    to: "draft",
    at: "2026-11-24T09:36:00+08:00",
    reason: null,
    actor_type: "agent",
    actor_id: "3",
    session_id: null,
    run: null,
    ...overrides,
  };
}

test("历史保持后端升序，创建条目的 from 为空", () => {
  const rows = planHistoryRows(
    [
      entry({}),
      entry({
        from: "active",
        to: "invalidated",
        at: "2026-11-24T10:12:00+08:00",
        reason: "板块联动力度不足",
      }),
    ],
    NOW
  );

  assert.equal(rows.length, 2);
  assert.equal(rows[0].from, null);
  assert.equal(rows[1].from, "active");
  assert.equal(rows[1].to, "invalidated");
  assert.equal(rows[1].reason, "板块联动力度不足");
  assert.equal(rows[0].recent, true);
});

test("触发者：到期任务 / 唤醒轮次 / agent 主动改", () => {
  const rows = planHistoryRows(
    [
      entry({ actor_type: "system", actor_id: "plan-expiry", to: "expired" }),
      entry({
        from: "draft",
        to: "active",
        session_id: "wake:9",
        run: {
          session_id: "wake:9",
          state: "closed",
          outcome: "acted",
          origin: "event",
          access: "held",
          started_at: "2026-11-24T09:30:00+08:00",
          ended_at: "2026-11-24T09:40:00+08:00",
        },
      }),
      entry({ from: "active", to: "invalidated" }),
    ],
    NOW
  );

  assert.deepEqual(
    rows.map((row) => row.source),
    ["到期任务", "唤醒轮次", "agent"]
  );
});

test("24 小时内变过才算「刚变过」", () => {
  const recent = [entry({ at: "2026-11-24T11:30:00+08:00" })];
  const stale = [entry({ at: "2026-11-22T11:30:00+08:00" })];

  assert.equal(planRecentlyChanged(recent, NOW), true);
  assert.equal(planRecentlyChanged(stale, NOW), false);
  assert.equal(planRecentlyChanged([], NOW), false);
  // 只看最后一次变更
  assert.equal(
    planRecentlyChanged(
      [entry({ at: "2026-11-20T10:00:00+08:00" }), ...stale],
      NOW
    ),
    false
  );
});
