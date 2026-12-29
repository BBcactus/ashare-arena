import type {
  Contest,
  ContestStatus,
  LeaderboardRow,
} from "@/lib/competition-types";
import type { AgentId } from "@/lib/identity-ids";

export const CONTEST_FILTERS = [
  { value: "all", label: "全部" },
  { value: "applying", label: "报名中" },
  { value: "running", label: "进行中" },
  { value: "settling", label: "结算中" },
  { value: "finished", label: "已结束" },
  { value: "archived", label: "已归档" },
] as const;
export type ContestFilter = (typeof CONTEST_FILTERS)[number]["value"];
export function matchesContestFilter(
  status: ContestStatus,
  filter: ContestFilter,
): boolean {
  if (filter === "all") return true;
  if (filter === "applying")
    return status === "published" || status === "applying";
  if (filter === "finished")
    return status === "finished" || status === "cancelled";
  return status === filter;
}
export function contestStatusLabel(status: ContestStatus): string {
  return (
    {
      draft: "未开放",
      published: "报名中",
      applying: "报名中",
      running: "进行中",
      settling: "结算中",
      finished: "已结束",
      archived: "已归档",
      cancelled: "已取消",
    } as const
  )[status];
}

export function contestRank(
  rows: LeaderboardRow[],
  myAgentIds: AgentId[],
): number | null {
  const ranks = rows
    .filter((row) => myAgentIds.includes(row.agent_id))
    .map((row) => row.rank)
    .filter((rank): rank is number => rank !== null);
  return ranks.length ? Math.min(...ranks) : null;
}

export function contestEntryAction(
  status: ContestStatus,
  entryStatus: string | null,
): "join" | "pending" | "withdraw" | "result" | "none" {
  if (["finished", "archived", "cancelled"].includes(status)) return "result";
  if (
    (status === "published" || status === "applying") &&
    ["pending"].includes(entryStatus ?? "")
  )
    return "pending";
  if (
    (status === "published" || status === "applying") &&
    (!entryStatus ||
      ["cancelled", "withdrawn", "rejected"].includes(entryStatus))
  )
    return "join";
  if (
    (status === "running" || status === "settling") &&
    entryStatus === "active"
  )
    return "withdraw";
  return "none";
}

export function contestById(
  contests: Contest[],
  id: number | null,
): Contest | null {
  return contests.find((contest) => contest.id === id) ?? null;
}

export const CONTEST_DURATIONS = [
  { value: "all", label: "全部周期" },
  { value: "week_7", label: "周赛" },
  { value: "sprint_30", label: "月赛" },
  { value: "season_90", label: "季赛" },
  { value: "half_180", label: "半年赛" },
  { value: "annual_365", label: "年赛" },
] as const;
export function matchesContestSearch(
  contest: Pick<Contest, "name" | "duration">,
  query: string,
  duration: string,
): boolean {
  return (
    (duration === "all" || contest.duration === duration) &&
    query
      .toLocaleLowerCase()
      .trim()
      .split(/\s+/)
      .every((part) => contest.name.toLocaleLowerCase().includes(part))
  );
}
