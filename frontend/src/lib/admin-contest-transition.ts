/**
 * 后台「进入下一状态」按钮的目标（`AdminContestsPage` 用）。
 *
 * 七态只允许顺向；`finished` / `archived` 是**结算后**的终态：后端要求
 * `settled_at` 非空才放行（审计 P2-07），否则归档后结算入口永久 409，奖金和
 * 本金就卡死了。按钮先把入口藏掉，管理员不会点出一个必然 409 的操作。
 */
import type { ContestStatus } from "@/lib/competition-types";

const NEXT_STATUS: Partial<Record<ContestStatus, ContestStatus>> = {
  draft: "published",
  published: "applying",
  applying: "running",
  running: "settling",
  settling: "finished",
  finished: "archived",
};

export function nextTransition(
  status: ContestStatus,
  settledAt: string | null | undefined,
): ContestStatus | null {
  const next = NEXT_STATUS[status];
  if (!next) return null;
  if (!settledAt && (next === "finished" || next === "archived")) return null;
  return next;
}
