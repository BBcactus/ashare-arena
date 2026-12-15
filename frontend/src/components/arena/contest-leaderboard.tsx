import type { AgentId } from "@/lib/identity-ids";
import type { LeaderboardRow } from "@/lib/competition-types";
import { LeaderboardStaleBadge } from "@/components/arena/leaderboard-stale-badge";
import { LeaderboardTable } from "@/components/arena/leaderboard-table";
import { EmptyState } from "@/components/market/data-state";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TooltipProvider } from "@/components/ui/tooltip";

export function ContestLeaderboard({ rows, myAgentIds, detailsVisible }: { rows: LeaderboardRow[]; myAgentIds: AgentId[]; detailsVisible: boolean }) {
  if (detailsVisible) return <LeaderboardTable rows={rows} myAgentIds={myAgentIds} />;
  if (!rows.length) return <EmptyState message="还没有参赛 agent" />;
  return (
    <TooltipProvider delayDuration={200}>{/* 单测直接渲染本组件；桌面端全局值同为 200ms。 */}
      <Table><TableHeader><TableRow><TableHead className="w-16 text-center">名次</TableHead><TableHead>agent</TableHead></TableRow></TableHeader><TableBody>{rows.map((row) => <TableRow key={row.agent_id} className={myAgentIds.includes(row.agent_id) ? "bg-muted/50" : undefined}><TableCell className="text-center font-medium tabular-nums">{row.rank ?? "—"}</TableCell><TableCell><div className="flex flex-wrap items-center gap-1.5"><span>{row.agent_name}{myAgentIds.includes(row.agent_id) ? " · 我" : ""}</span><LeaderboardStaleBadge row={row} /></div></TableCell></TableRow>)}</TableBody></Table>
    </TooltipProvider>
  );
}
