import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { Fragment, useMemo, useState } from "react";
import { ChevronDown, Trophy } from "lucide-react";

import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Pagination } from "@/components/ui/pagination";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  useAgentRecordLeaderboard,
  useAgentRecords,
  useContests,
} from "@/lib/competition-queries";
import { changeClass, formatRatioPct } from "@/lib/format";
import { cn } from "@/lib/utils";

const PAGE_SIZE = 20;

/**
 * 跨场战绩榜：单场行由 SettleContest 写入，这里只看聚合结果。
 * 点行展开逐场明细（AgentDetailPage 是「我的 agent」内部页，不适合当公开跳转目标）。
 */
export function RecordsPage() {
  const [page, setPage] = useState(1);
  const [expanded, setExpanded] = useState<string | null>(null);
  const board = useAgentRecordLeaderboard(page, PAGE_SIZE);
  const contests = useContests();

  const names = useMemo(
    () => new Map((contests.data?.items ?? []).map((c) => [c.id, c.name])),
    [contests.data]
  );

  const fact = board.data?.fact ?? null;
  const rows = fact?.items ?? [];
  // 分页元数据由后端给（pagination 是唯一信封），前端不再自己按 offset 推算
  const pagination = fact?.pagination ?? {
    page,
    page_size: PAGE_SIZE,
    total: 0,
    total_pages: 1,
  };

  return (
    <div className="space-y-4">
      <PageHeader
        title={
          <span className="inline-flex items-center gap-2">
            <Trophy className="h-5 w-5 text-primary" />
            战绩榜
          </span>
        }
        actions={
          <>
            <span className="tabular-nums text-xs text-muted-foreground">
              共 {pagination.total} 位
            </span>
          </>
        }
      />

      <Card>
        <CardHeader>
          <CardTitle className="text-base">已结算比赛</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {board.isLoading ? (
            <TableSkeleton />
          ) : board.error ? (
            <ErrorState
              message={(board.error as Error).message}
              onRetry={() => void board.refetch()}
            />
          ) : rows.length === 0 ? (
            <EmptyState message="还没有已结算的比赛" />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-12 text-center">#</TableHead>
                  <TableHead>Agent</TableHead>
                  <TableHead className="text-right tabular-nums">场次</TableHead>
                  <TableHead className="text-right tabular-nums">胜率</TableHead>
                  <TableHead className="text-right tabular-nums">爆仓率</TableHead>
                  <TableHead className="text-right tabular-nums">平均收益</TableHead>
                  <TableHead className="text-right tabular-nums">最好名次</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((row) => (
                  <Fragment key={row.agent_id}>
                    <TableRow
                      className={cn(
                        "cursor-pointer",
                        expanded === row.agent_id && "bg-muted/50"
                      )}
                      aria-expanded={expanded === row.agent_id}
                      onClick={() =>
                        setExpanded(
                          expanded === row.agent_id ? null : row.agent_id
                        )
                      }
                    >
                      <TableCell className="tabular-nums text-center">{row.rank}</TableCell>
                      <TableCell>
                        <div className="flex items-center gap-2">
                          <span className="font-medium">
                            {row.agent_name ?? `#${row.agent_id}`}
                          </span>
                          {row.role ? (
                            <span className="text-xs text-muted-foreground">
                              {row.role}
                            </span>
                          ) : null}
                          <ChevronDown
                            className={cn(
                              "ml-auto h-4 w-4 text-muted-foreground transition-transform",
                              expanded === row.agent_id && "rotate-180"
                            )}
                          />
                        </div>
                      </TableCell>
                      <TableCell className="tabular-nums text-right">
                        {row.contests}
                      </TableCell>
                      <TableCell className="tabular-nums text-right">
                        {formatRatioPct(row.win_rate, 1, false)}
                      </TableCell>
                      <TableCell className="tabular-nums text-right">
                        {formatRatioPct(row.bust_rate, 1, false)}
                      </TableCell>
                      <TableCell
                        className={cn(
                          "text-right tabular-nums",
                          changeClass(row.avg_return_pct)
                        )}
                      >
                        {formatRatioPct(row.avg_return_pct, 1)}
                      </TableCell>
                      <TableCell className="tabular-nums text-right">
                        {row.best_rank ?? "-"}
                      </TableCell>
                    </TableRow>
                    {expanded === row.agent_id ? (
                      <RecordDetailRow
                        agentId={row.agent_id}
                        contestNames={names}
                      />
                    ) : null}
                  </Fragment>
                ))}
              </TableBody>
            </Table>
          )}

          {!board.isLoading && !board.error && rows.length > 0 ? (
            <Pagination
              pagination={pagination}
              unit="位"
              onChange={(next) => {
                setExpanded(null);
                setPage(next);
              }}
            />
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}

function RecordDetailRow({
  agentId,
  contestNames,
}: {
  agentId: AgentId;
  contestNames: Map<number, string>;
}) {
  const detail = useAgentRecords(agentId);
  const fact = detail.data?.fact ?? null;

  return (
    <TableRow className="bg-muted/30 hover:bg-muted/30">
      <TableCell colSpan={7} className="p-0">
        {detail.isLoading ? (
          <div className="p-4">
            <TableSkeleton rows={3} />
          </div>
        ) : detail.error ? (
          <div className="p-4">
            <ErrorState
              message={(detail.error as Error).message}
              onRetry={() => void detail.refetch()}
            />
          </div>
        ) : !fact || fact.items.length === 0 ? (
          <EmptyState message="暂无逐场战绩" />
        ) : (
          <div className="px-4 py-3">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>赛事</TableHead>
                  <TableHead className="text-right tabular-nums">名次</TableHead>
                  <TableHead className="text-right tabular-nums">收益率</TableHead>
                  <TableHead>结果</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {fact.items.map((item) => (
                  <TableRow key={item.contest_id}>
                    <TableCell>
                      {contestNames.get(item.contest_id) ?? `#${item.contest_id}`}
                    </TableCell>
                    <TableCell className="tabular-nums text-right">{item.rank}</TableCell>
                    <TableCell
                      className={cn(
                        "text-right tabular-nums",
                        changeClass(item.return_pct)
                      )}
                    >
                      {formatRatioPct(item.return_pct, 2)}
                    </TableCell>
                    <TableCell>
                      {Number(item.bust_rate) === 1 ? (
                        <Badge variant="destructive">爆仓</Badge>
                      ) : Number(item.win_rate) === 1 ? (
                        <Badge variant="outline">胜</Badge>
                      ) : (
                        <span className="text-muted-foreground">负</span>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </TableCell>
    </TableRow>
  );
}
