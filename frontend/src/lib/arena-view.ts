import type { Contest, ContestStatus, LeaderboardRow } from "@/lib/competition-types";
import type { AgentId } from "@/lib/identity-ids";

export function contestStatusLabel(status: ContestStatus): string {
  if (["published", "applying"].includes(status)) return "报名中";
  if (["running", "settling"].includes(status)) return "进行中";
  if (["finished", "archived", "cancelled"].includes(status)) return "已结束";
  return "未开放";
}

export function contestRank(rows: LeaderboardRow[], myAgentIds: AgentId[]): number | null {
  const mine = rows.filter((row) => myAgentIds.includes(row.agent_id));
  return mine.length ? Math.min(...mine.map((row) => row.rank)) : null;
}

export function contestEntryAction(status: ContestStatus, entryStatus: string | null): "join" | "pending" | "withdraw" | "result" | "none" {
  if (["finished", "archived", "cancelled"].includes(status)) return "result";
  if ((status === "published" || status === "applying") && ["pending"].includes(entryStatus ?? "")) return "pending";
  if ((status === "published" || status === "applying") && (!entryStatus || ["cancelled", "withdrawn", "rejected"].includes(entryStatus))) return "join";
  if ((status === "running" || status === "settling") && entryStatus === "active") return "withdraw";
  return "none";
}

export function contestById(contests: Contest[], id: number | null): Contest | null {
  return contests.find((contest) => contest.id === id) ?? null;
}
