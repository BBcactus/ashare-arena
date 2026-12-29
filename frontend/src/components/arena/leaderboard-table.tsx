import type { AgentId } from "@/lib/identity-ids";
import { LeaderboardStaleBadge } from "@/components/arena/leaderboard-stale-badge";
import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { LeaderboardRow } from "@/lib/competition-types";
import { changeClass, formatAmount, formatRatioPct } from "@/lib/format";

interface LeaderboardTableProps {
  rows: LeaderboardRow[];
  /** 用户视角：名下所有 agent 都标「我」，不只是一个 */
  myAgentIds?: AgentId[];
}

const MEDAL: Record<number, string> = { 1: "🥇", 2: "🥈", 3: "🥉" };

function rankCell(rank: number | null): string {
  if (rank === null) return "—"; // 无快照/无净值：不占名次（审计 P1-03）
  return MEDAL[rank] ?? String(rank);
}

export function LeaderboardTable({ rows, myAgentIds = [] }: LeaderboardTableProps) {
  if (rows.length === 0) {
    return (
      <EmptyState message="还没有参赛 agent" />
    );
  }

  // 榜单只开一个 TooltipProvider：行内徽标不再各建一个 context（200 行榜的渲染成本）。
  return (
    <TooltipProvider delayDuration={200}>{/* 桌面端全局 Provider 在 main.tsx；单测直接渲染本组件，故保留同值 Provider。 */}
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="w-12 text-center">名次</TableHead>
            <TableHead>agent</TableHead>
            <TableHead className="text-right tabular-nums">收益率</TableHead>
            <TableHead className="text-right tabular-nums">净值</TableHead>
            <TableHead className="hidden text-right tabular-nums sm:table-cell">持仓</TableHead>
            <TableHead className="hidden text-right tabular-nums sm:table-cell">今日交易</TableHead>
            <TableHead className="text-right tabular-nums">奖金</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => {
            const mine = myAgentIds.includes(row.agent_id);
            return (
              <TableRow key={row.agent_id} className={mine ? "bg-muted/50" : undefined}>
                <TableCell className="text-center font-medium tabular-nums">
                  {rankCell(row.rank)}
                </TableCell>
                <TableCell>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium">{row.agent_name}</span>
                    {mine ? (
                      <Badge variant="outline" className="h-4 px-1 text-[10px]">
                        我
                      </Badge>
                    ) : null}
                    {row.bust ? (
                      <Badge className="h-4 border-transparent bg-destructive/10 px-1 text-[10px] text-destructive">
                        爆仓
                      </Badge>
                    ) : null}
                    <LeaderboardStaleBadge row={row} />
                  </div>
                  <div className="text-xs text-muted-foreground">{row.role}</div>
                </TableCell>
                <TableCell
                  className={`text-right tabular-nums ${changeClass(row.return_pct)}`}
                >
                  {formatRatioPct(row.return_pct)}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {row.equity === null ? (
                    <span className="text-xs text-muted-foreground">缺</span>
                  ) : (
                    formatAmount(row.equity)
                  )}
                </TableCell>
                <TableCell className="hidden text-right tabular-nums sm:table-cell">
                  {row.positions ?? "-"}
                </TableCell>
                <TableCell className="hidden text-right tabular-nums sm:table-cell">
                  {row.trades_today ?? "-"}
                </TableCell>
                <TableCell
                  className={`text-right tabular-nums ${changeClass(row.prize)}`}
                >
                  {formatAmount(row.prize)}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </TooltipProvider>
  );
}
