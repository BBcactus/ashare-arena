import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
/**
 * admin · 排行榜 / 战绩（只读）。
 *
 * 复用用户端同一批公开接口：`GET /contests/{id}/leaderboard` 与 `GET /agent-records`，
 * 不做 admin 专用聚合——数字口径只有一份，admin 只是换个入口看，不参与下单/结算。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { Link } from "react-router-dom";

import { OptionPicker, type PickerOption } from "@/components/admin/option-picker";
import { ContestLeaderboard } from "@/components/arena/contest-leaderboard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { listAdminContests } from "@/lib/admin-api";
import { useAgentRecordLeaderboard, useLeaderboard } from "@/lib/competition-queries";
import type { Contest } from "@/lib/competition-types";
import { changeClass, formatRatioPct } from "@/lib/format";
import { CONTEST_STATUS_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

const RECORD_PAGE_SIZE = 20;

function contestOptions(items: Contest[]): PickerOption[] {
  return items.map((contest) => ({
    value: String(contest.id),
    label: `#${contest.id} ${contest.name}${contest.start_date ? ` · ${contest.start_date}` : ""}`,
    group: labelOf(CONTEST_STATUS_LABEL, contest.status),
  }));
}

function LeaderboardCard({ contestId }: { contestId: number | null }) {
  const board = useLeaderboard(contestId);
  const fact = board.data?.fact ?? null;
  const gap = board.data?.gap ?? null;

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">单场排行榜</CardTitle>
        <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
          {fact ? (
            <span className="tabular-nums">
              {fact.count} 个 agent · 更新 {formatBeijingTime(fact.updated_at, { date: true, seconds: true, fallback: "—" })}
            </span>
          ) : null}
          <Button
            size="sm"
            variant="outline"
            className="gap-1.5"
            disabled={board.isFetching || contestId === null}
            onClick={() => void board.refetch()}
          >
            <RefreshCw className={board.isFetching ? "size-3.5 animate-spin" : "size-3.5"} />
            刷新
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent>
        {contestId === null ? (
          <EmptyState message="还没有比赛" />
        ) : board.isLoading ? (
          <Skeleton className="h-32 w-full" />
        ) : board.isError ? (
          <ErrorState message={(board.error as Error).message} onRetry={() => void board.refetch()} />
        ) : fact === null ? (
          <EmptyState message={gap || "本轮没有排行榜"} />
        ) : (
          <div className="space-y-2">
            <ContestLeaderboard
              rows={fact.items}
              myAgentIds={[]}
              detailsVisible={fact.visibility.others_positions_visible}
            />
            {fact.gaps.length ? (
              <p className="text-[11px] text-muted-foreground">{fact.gaps.join("；")}</p>
            ) : null}
            {gap ? <p className="text-[11px] text-muted-foreground">{gap}</p> : null}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

function RecordsCard() {
  const [page, setPage] = useState(1);
  const board = useAgentRecordLeaderboard(page, RECORD_PAGE_SIZE);
  const fact = board.data?.fact ?? null;
  const rows = fact?.items ?? [];
  const total = fact?.total ?? 0;
  const pagination = fact?.pagination ?? {
    page,
    page_size: fact?.limit ?? RECORD_PAGE_SIZE,
    total,
    total_pages: Math.max(1, Math.ceil(total / (fact?.limit ?? RECORD_PAGE_SIZE))),
  };

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">跨场战绩</CardTitle>
        <span className="text-[11px] text-muted-foreground">
          已结算比赛聚合 · 胜率降序
        </span>
      </CardHeaderRow>
      <CardContent className="space-y-2">
        {board.isLoading ? (
          <Skeleton className="h-32 w-full" />
        ) : board.isError ? (
          <ErrorState message={(board.error as Error).message} onRetry={() => void board.refetch()} />
        ) : rows.length === 0 ? (
          <EmptyState message={board.data?.gap || "还没有结算过的比赛"} />
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-12 text-center">#</TableHead>
                <TableHead>Agent</TableHead>
                <TableHead className="text-right tabular-nums">场次</TableHead>
                <TableHead className="text-right tabular-nums">胜场</TableHead>
                <TableHead className="text-right tabular-nums">爆仓</TableHead>
                <TableHead className="text-right tabular-nums">胜率</TableHead>
                <TableHead className="text-right tabular-nums">爆仓率</TableHead>
                <TableHead className="text-right tabular-nums">平均收益</TableHead>
                <TableHead className="text-right tabular-nums">最好名次</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={row.agent_id}>
                  <TableCell className="text-center text-xs tabular-nums">{row.rank}</TableCell>
                  <TableCell className="text-xs">
                    <Link
                      to={`/admin/agents/${row.agent_id}`}
                      className="flex items-center gap-1.5 hover:underline"
                    >
                      <span className="truncate">{row.agent_name || `#${row.agent_id}`}</span>
                      {row.role ? (
                        <Badge variant="secondary" className="font-normal">
                          {row.role}
                        </Badge>
                      ) : null}
                    </Link>
                  </TableCell>
                  <TableCell className="text-right text-xs tabular-nums">{row.contests}</TableCell>
                  <TableCell className="text-right text-xs tabular-nums">{row.wins}</TableCell>
                  <TableCell className="text-right text-xs tabular-nums">{row.busts}</TableCell>
                  <TableCell className="text-right text-xs tabular-nums">
                    {formatRatioPct(row.win_rate, 1, false)}
                  </TableCell>
                  <TableCell className="text-right text-xs tabular-nums">
                    {formatRatioPct(row.bust_rate, 1, false)}
                  </TableCell>
                  <TableCell
                    className={`text-right text-xs tabular-nums ${changeClass(row.avg_return_pct)}`}
                  >
                    {formatRatioPct(row.avg_return_pct, 1)}
                  </TableCell>
                  <TableCell className="text-right text-xs tabular-nums">
                    {row.best_rank ?? "—"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
        <Pagination pagination={pagination} onChange={setPage} unit="个 agent" />
      </CardContent>
    </Card>
  );
}

export function AdminLeaderboardPage() {
  const contests = useQuery({
    queryKey: ["admin", "contests", "leaderboard-options"],
    queryFn: () => listAdminContests(),
    staleTime: 60_000,
  });
  const [contestId, setContestId] = useState<number | null>(null);
  const items = contests.data?.items ?? [];
  const options = contestOptions(items);
  const current = contestId ?? items[0]?.id ?? null;

  return (
    <div className="space-y-3">
      <PageHeader
        title="排行榜 / 战绩"
        badges={<Badge variant="outline" className="font-normal">只读</Badge>}
        actions={
          <div className="w-72">
            <OptionPicker
              value={current === null ? "" : String(current)}
              placeholder={contests.isLoading ? "加载比赛…" : "选择比赛"}
              searchPlaceholder="搜比赛名或编号"
              options={options}
              onSelect={(value) => setContestId(Number(value))}
            />
          </div>
        }
      />

      <LeaderboardCard contestId={current} />
      <RecordsCard />
    </div>
  );
}
