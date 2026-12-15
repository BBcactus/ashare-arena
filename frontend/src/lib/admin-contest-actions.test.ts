/**
 * 赛事「取消 / 结算」确认框的目标绑定与失效判定（审计 I02）行为回归。
 *
 * 用 A/B 两场合成赛事覆盖：默认选择 vs 原选择失效、重排不误换、目标消失 /
 * 状态变化 / 选择变化后提交请求为 0、失效后目标重新出现也不恢复、关闭重选后
 * 可重新确认、无列表、失败后重试、提交中重复点击只发一次、正常路径只发一次且
 * 目标就是确认框里的那场赛事。
 *
 * 页面提交闸门的模拟与 `AdminContestsPage` 保持一致：先按最新列表判定失效，
 * 再经 `canSubmitContestAction` 放行；mutation 的参数是快照的 target。
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  bindContestActionTarget,
  buildContestAdvanceRequest,
  canSubmitContestAction,
  describeContestActionInvalid,
  invalidateContestAction,
  resolveContestSelection,
  type ContestActionState,
  type ContestActionTarget,
} from "./admin-contest-actions.ts";
import type { Contest } from "./competition-types.ts";

function contest(
  id: number,
  name: string,
  overrides: Partial<Contest> = {},
): Contest {
  return {
    id,
    name,
    status: "running",
    stored_status: "running",
    duration: "week_7",
    start_date: "2026-12-01",
    end_date: "2026-12-07",
    entry_fee: "0",
    eligibility: "open",
    initial_capital: "1000000",
    prize_pool: "10000",
    prize_split: [0.5, 0.3, 0.2],
    params: {},
    entries: 2,
    settled_at: null,
    ...overrides,
  };
}

const A = contest(1, "甲杯", { start_date: "2026-12-01", end_date: "2026-12-07" });
const B = contest(2, "乙杯", {
  status: "applying",
  stored_status: "applying",
  start_date: "2026-12-08",
  end_date: "2026-12-14",
});

/**
 * 页面提交闸门的最小复刻：按最新列表判定 → 判 pending → 调用一次 mutation。
 * 返回本次是否真的发出了请求。
 */
function submit(
  state: ContestActionState | null,
  items: readonly Contest[],
  selectedId: number | null,
  pending: boolean,
  call: (target: ContestActionTarget) => void,
): boolean {
  const evaluated = state
    ? invalidateContestAction(state, items, selectedId)
    : null;
  if (!canSubmitContestAction(evaluated, pending)) return false;
  call(evaluated!.target);
  return true;
}

test("选择语义：首次默认第一项，显式选择跟随 id，选择消失不回落第一项", () => {
  assert.deepEqual(resolveContestSelection([A, B], null), {
    contest: A,
    source: "default",
  });
  assert.deepEqual(resolveContestSelection([A, B], B.id), {
    contest: B,
    source: "selected",
  });
  // B 被过滤掉：不能静默变成 A。
  assert.deepEqual(resolveContestSelection([A], B.id), {
    contest: null,
    source: "lost",
  });
  assert.deepEqual(resolveContestSelection([], B.id), {
    contest: null,
    source: "empty",
  });
  // 没有显式选择时，重排后的第一项就是新的默认项。
  assert.deepEqual(resolveContestSelection([B, A], null), {
    contest: B,
    source: "default",
  });
});

test("取消与结算各自绑定 A/B：名称、赛期、当前状态都来自被打开的那场", () => {
  const cancelA = bindContestActionTarget("cancel", A);
  const settleB = bindContestActionTarget("settle", B);
  assert.equal(cancelA.target.kind, "cancel");
  assert.equal(cancelA.target.contestId, A.id);
  assert.equal(cancelA.target.name, "甲杯");
  assert.equal(cancelA.target.startDate, "2026-12-01");
  assert.equal(cancelA.target.endDate, "2026-12-07");
  assert.equal(cancelA.target.status, "running");
  assert.equal(settleB.target.kind, "settle");
  assert.equal(settleB.target.contestId, B.id);
  assert.equal(settleB.target.name, "乙杯");
  assert.equal(settleB.target.startDate, "2026-12-08");
  assert.equal(settleB.target.status, "applying");
  assert.equal(cancelA.invalidReason, null);
});

test("列表重排但同一目标仍有效：不误换、确认仍是 A", () => {
  const state = bindContestActionTarget("cancel", A);
  const evaluated = invalidateContestAction(state, [B, A], A.id);
  assert.equal(evaluated.invalidReason, null);
  assert.equal(evaluated.target.contestId, A.id);

  const calls: ContestActionTarget[] = [];
  assert.equal(submit(state, [B, A], A.id, false, (t) => calls.push(t)), true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].contestId, A.id);
});

test("目标从列表消失：判定 missing，提交请求数为 0", () => {
  const state = bindContestActionTarget("settle", A);
  const evaluated = invalidateContestAction(state, [B], A.id);
  assert.equal(evaluated.invalidReason, "missing");
  assert.match(describeContestActionInvalid("missing"), /重新选择/);

  let requests = 0;
  assert.equal(submit(state, [B], A.id, false, () => (requests += 1)), false);
  assert.equal(requests, 0);
});

test("目标状态变化（展示状态 / 库内状态 / 结算时点）：判定 status_changed，请求数为 0", () => {
  const state = bindContestActionTarget("cancel", A);

  const displayChanged = invalidateContestAction(
    state,
    [contest(A.id, A.name, { status: "finished", settled_at: "2026-12-07T15:10:00+08:00" })],
    A.id,
  );
  assert.equal(displayChanged.invalidReason, "status_changed");

  const storedChanged = invalidateContestAction(
    state,
    [contest(A.id, A.name, { status: "running", stored_status: "settling" })],
    A.id,
  );
  assert.equal(storedChanged.invalidReason, "status_changed");

  const settledChanged = invalidateContestAction(
    state,
    [contest(A.id, A.name, { settled_at: "2026-12-07T15:10:00+08:00" })],
    A.id,
  );
  assert.equal(settledChanged.invalidReason, "status_changed");

  let requests = 0;
  assert.equal(
    submit(state, [contest(A.id, A.name, { status: "finished" })], A.id, false, () => (requests += 1)),
    false,
  );
  assert.equal(requests, 0);
});

test("弹窗打开后管理员改选 B：判定 selection_changed，A 的旧确认请求数为 0", () => {
  const state = bindContestActionTarget("cancel", A);
  const evaluated = invalidateContestAction(state, [A, B], B.id);
  assert.equal(evaluated.invalidReason, "selection_changed");

  let requests = 0;
  assert.equal(submit(state, [A, B], B.id, false, () => (requests += 1)), false);
  assert.equal(requests, 0);
});

test("失效即锁死：目标重新出现也不静默恢复，仍需关闭后重新确认", () => {
  const state = bindContestActionTarget("cancel", A);
  const missing = invalidateContestAction(state, [B], A.id);
  assert.equal(missing.invalidReason, "missing");

  const reappeared = invalidateContestAction(missing, [A, B], A.id);
  assert.equal(reappeared.invalidReason, "missing");
  assert.equal(reappeared, missing);

  let requests = 0;
  assert.equal(submit(missing, [A, B], A.id, false, () => (requests += 1)), false);
  assert.equal(requests, 0);

  // 关闭（丢弃旧 state）→ 重新打开并确认 → 正常提交一次。
  const rebound = bindContestActionTarget("cancel", A);
  assert.equal(submit(rebound, [A, B], A.id, false, () => (requests += 1)), true);
  assert.equal(requests, 1);
});

test("无列表：没有选中项就不能绑定，提交闸门也不放行", () => {
  const selection = resolveContestSelection([], null);
  assert.equal(selection.contest, null);
  assert.equal(selection.source, "empty");

  let requests = 0;
  assert.equal(submit(null, [], null, false, () => (requests += 1)), false);
  assert.equal(requests, 0);
});

test("提交中重复点击只发一次；取消/结算互斥", () => {
  const cancelA = bindContestActionTarget("cancel", A);
  const settleB = bindContestActionTarget("settle", B);
  let pending = false;
  let requests = 0;
  const click = (state: ContestActionState) =>
    submit(state, [A, B], state.target.contestId, pending, (target) => {
      requests += 1;
      pending = true; // 页面里由 mutation.isPending / submitLock 同步置位
      assert.equal(target.contestId, state.target.contestId);
    });

  assert.equal(click(cancelA), true);
  assert.equal(click(cancelA), false);
  assert.equal(requests, 1);

  // 取消在途时，结算弹窗的提交闸门同样关闭。
  assert.equal(canSubmitContestAction(settleB, true), false);
  assert.equal(click(settleB), false);
  assert.equal(requests, 1);
});

test("正常路径只发一次，且提交目标是确认框里的 B——不是重排后的列表首项", () => {
  const state = bindContestActionTarget("cancel", B);
  const calls: ContestActionTarget[] = [];
  assert.equal(submit(state, [B, A], A.id, false, (t) => calls.push(t)), false);
  assert.equal(calls.length, 0); // 选择已改到 A，B 的旧确认失效

  const reselected = bindContestActionTarget("cancel", B);
  assert.equal(submit(reselected, [B, A], B.id, false, (t) => calls.push(t)), true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].contestId, B.id);
  assert.equal(calls[0].name, "乙杯");
});

test("失败后保留同一目标可重试：第一次失败、第二次成功，目标不变", () => {
  let state: ContestActionState | null = bindContestActionTarget("settle", A);
  let requests = 0;
  let failed = false;

  const call = (target: ContestActionTarget) => {
    requests += 1;
    assert.equal(target.contestId, A.id);
    if (!failed) {
      failed = true;
      throw new Error("结算失败：榜单未生成");
    }
  };

  assert.throws(() => submit(state, [A, B], A.id, false, call), /榜单未生成/);
  // 失败不改变确认目标：弹窗保持打开，错误对当前对象可见，可直接重试。
  assert.equal(state!.invalidReason, null);
  assert.equal(canSubmitContestAction(state, false), true);

  assert.equal(submit(state, [A, B], A.id, false, call), true);
  assert.equal(requests, 2);
  assert.equal(failed, true);
});

test("推进目标在点击时快照：A/B 各自带自己的 id，且按库内状态算下一态", () => {
  assert.deepEqual(buildContestAdvanceRequest(A), {
    contestId: A.id,
    status: "settling",
  });
  assert.deepEqual(buildContestAdvanceRequest(B), {
    contestId: B.id,
    status: "running",
  });
  // 到期未推进：展示 running 但库内 applying，目标必须是 running 而不是 settling。
  const overdue = contest(3, "丙杯", {
    status: "running",
    stored_status: "applying",
  });
  assert.deepEqual(buildContestAdvanceRequest(overdue), {
    contestId: 3,
    status: "running",
  });
  // 未结算不给 finished/archived 入口。
  assert.equal(
    buildContestAdvanceRequest(
      contest(4, "丁杯", { status: "finished", stored_status: "finished" }),
    ),
    null,
  );
});
