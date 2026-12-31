import type { AgentId } from "@/lib/identity-ids";
import type { LeaderboardRow } from "@/lib/competition-types";
import { LeaderboardTable } from "@/components/arena/leaderboard-table";

/** 用户端榜单：收益/净值/持仓等列始终实时展示，不再因盘中可见性闸门退化成简表。 */
export function ContestLeaderboard({ rows, myAgentIds }: { rows: LeaderboardRow[]; myAgentIds: AgentId[] }) {
  return <LeaderboardTable rows={rows} myAgentIds={myAgentIds} />;
}
