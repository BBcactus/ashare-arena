import assert from "node:assert/strict";
import test from "node:test";

import {
  MAX_IDLE_MINUTES,
  sameSessionPolicy,
  validateSessionPolicy,
} from "./session-policy.ts";

test("空闲模式没有窗口时拒绝提交，不能静默变成持续复用", () => {
  assert.match(
    validateSessionPolicy({ mode: "idle", idle_minutes: 0 }) ?? "",
    /大于 0/,
  );
  assert.match(
    validateSessionPolicy({ mode: "idle", idle_minutes: -30 }) ?? "",
    /大于 0/,
  );
  assert.match(
    validateSessionPolicy({ mode: "idle", idle_minutes: 1.5 }) ?? "",
    /整数/,
  );
  assert.match(
    validateSessionPolicy({ mode: "idle", idle_minutes: MAX_IDLE_MINUTES + 1 }) ?? "",
    /7 天/,
  );
});

test("合法空闲窗口与另外两档放行", () => {
  assert.equal(validateSessionPolicy({ mode: "idle", idle_minutes: 30 }), null);
  assert.equal(validateSessionPolicy({ mode: "continuous", idle_minutes: 0 }), null);
  assert.equal(validateSessionPolicy({ mode: "daily", idle_minutes: 0 }), null);
});

test("比较只看服务端策略字段，不因 effective 的额外字段误判 dirty", () => {
  const base = { mode: "daily" as const, idle_minutes: 0, rotate_tokens: 1, handoff_turns: 2 };
  assert.equal(sameSessionPolicy(base, { ...base }), true);
  assert.equal(sameSessionPolicy(base, { ...base, idle_minutes: 30 }), false);
});
