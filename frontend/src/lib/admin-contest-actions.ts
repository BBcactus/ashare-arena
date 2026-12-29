/**
 * 管理台赛事「取消 / 结算」确认框的目标绑定与失效判定（审计 I02）。
 *
 * 列表 30s 轮询、多管理员并发操作时，确认框里的动作必须始终指向**打开弹窗时**
 * 的那场赛事，而不是「当前选中」或「列表第一项」。本模块把目标快照与失效判定
 * 抽成纯函数，页面只负责渲染与提交：
 *
 * - 打开弹窗时用 `bindContestActionTarget` 快照 id / 名称 / 赛期 / 状态；
 * - 列表变化时用 `invalidateContestAction` 判定目标是否仍然有效；
 * - 失效一旦发生就**锁死**（`invalidReason` 非空后不再回到 null），即使目标重新
 *   出现在列表里也不会静默恢复，必须由管理员关闭弹窗、重新选择并重新确认；
 * - 列表重排不改变 id，因此同一目标仍然有效，不会误换到别的赛事。
 */
import { nextTransition } from "./admin-contest-transition.ts";
import type { Contest, ContestStatus } from "@/lib/competition-types";

export const EMPTY_CONTESTS: readonly Contest[] = [];

export type ContestSelectionSource = "empty" | "default" | "selected" | "lost";

export interface ContestSelection {
  contest: Contest | null;
  source: ContestSelectionSource;
}

/**
 * 区分「首次默认选中第一项」与「用户选中的赛事已不在列表中」。
 *
 * - 列表为空：`empty`；
 * - 还没有显式选择（selectedId 为 null）：`default`，回落第一项；
 * - 找到显式选择：`selected`；
 * - 显式选择消失：`lost`，**不**回落第一项，页面据此提示重新选择。
 */
export function resolveContestSelection(
  items: readonly Contest[],
  selectedId: number | null,
): ContestSelection {
  if (items.length === 0) return { contest: null, source: "empty" };
  if (selectedId === null) return { contest: items[0], source: "default" };
  const found = items.find((contest) => contest.id === selectedId);
  return found
    ? { contest: found, source: "selected" }
    : { contest: null, source: "lost" };
}

export type ContestActionKind = "cancel" | "settle";

export type ContestActionInvalidReason =
  | "missing"
  | "status_changed"
  | "selection_changed";

/** 打开确认框时的赛事快照；展示与提交都以它为准。 */
export interface ContestActionTarget {
  kind: ContestActionKind;
  contestId: number;
  name: string;
  startDate: string;
  endDate: string;
  status: ContestStatus;
  /** 库内状态（展示 status 是日期推导的相位，两者都要盯）。 */
  storedStatus: ContestStatus;
  settledAt: string | null;
}

export interface ContestActionState {
  target: ContestActionTarget;
  /** 非 null 表示本次确认已失效且不可恢复，只能关闭后重新发起。 */
  invalidReason: ContestActionInvalidReason | null;
}

export function bindContestActionTarget(
  kind: ContestActionKind,
  contest: Contest,
): ContestActionState {
  return {
    target: {
      kind,
      contestId: contest.id,
      name: contest.name,
      startDate: contest.start_date,
      endDate: contest.end_date,
      status: contest.status,
      storedStatus: contest.stored_status ?? contest.status,
      settledAt: contest.settled_at ?? null,
    },
    invalidReason: null,
  };
}

/** 目标失效的说明；页面直接展示，测试断言 reason code 而非文案。 */
export function describeContestActionInvalid(
  reason: ContestActionInvalidReason,
): string {
  switch (reason) {
    case "missing":
      return "该赛事已不在当前列表中，本次操作已停止，不会提交。请关闭后重新选择赛事。";
    case "status_changed":
      return "赛事状态已在别处更新，本次操作已停止，不会提交。请关闭后核对状态，重新发起并确认。";
    case "selection_changed":
      return "当前选中的赛事已改变，本次操作已停止，不会提交。请关闭后重新选择并确认。";
  }
}

/**
 * 依据最新列表与选择判定确认框是否仍然有效。
 *
 * 已经失效的状态原样返回（锁死）：目标之后重新出现也不会恢复旧确认。
 */
export function invalidateContestAction(
  state: ContestActionState,
  items: readonly Contest[],
  selectedId: number | null,
): ContestActionState {
  if (state.invalidReason !== null) return state;
  const target = state.target;
  const current = items.find((contest) => contest.id === target.contestId);
  if (!current) return { ...state, invalidReason: "missing" };
  if (
    current.status !== target.status ||
    (current.stored_status ?? current.status) !== target.storedStatus ||
    (current.settled_at ?? null) !== target.settledAt
  ) {
    return { ...state, invalidReason: "status_changed" };
  }
  const selection = resolveContestSelection(items, selectedId);
  if (selection.contest?.id !== target.contestId) {
    return { ...state, invalidReason: "selection_changed" };
  }
  return state;
}

/** 提交闸门：目标有效、未失效、且没有任何同类操作在途。 */
export function canSubmitContestAction(
  state: ContestActionState | null,
  pending: boolean,
): boolean {
  return state !== null && state.invalidReason === null && !pending;
}

export interface ContestAdvanceRequest {
  contestId: number;
  status: ContestStatus;
}

/**
 * 「进入下一状态」的目标在点击时快照：id 来自被点的赛事，而不是提交回调里
 * 重新读一次 `selected`（列表刷新后它可能已经指向别的赛事或第一项）。
 */
export function buildContestAdvanceRequest(
  contest: Contest,
): ContestAdvanceRequest | null {
  const status = nextTransition(
    contest.status,
    contest.settled_at,
    contest.stored_status,
  );
  return status === null ? null : { contestId: contest.id, status };
}
