/**
 * 交易日志（/me/journal，用户侧只读入口）。
 *
 * 只做三件事：看当前用户名下的日志列表、看一条的三块详情（当时记录 / 实际事实 /
 * 事后复盘·反事实）、看统计归因摘要。写入口在 agent 侧（MCP journal_add/journal_review），
 * 这里不提供表单，也不展示任何手填覆盖事实的入口。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { JournalDetailView } from "@/components/journal/journal-detail-view";
import { JournalStatsSummary } from "@/components/journal/journal-stats-summary";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatTradeTime } from "@/lib/format";
import { getJournal, getJournalStats, listJournals } from "@/lib/journal-api";
import {
  JOURNAL_DECISION_LABEL,
  journalPlaybookLabel,
  journalReviewSummaryText,
} from "@/lib/journal-model";

const JOURNAL_KEY = ["strategy", "journal"] as const;
const JOURNAL_STATS_KEY = ["strategy", "journal", "stats"] as const;

export function JournalPage() {
  const [selectedId, setSelectedId] = useState<number | null>(null);

  const journals = useQuery({
    queryKey: JOURNAL_KEY,
    queryFn: () => listJournals({ limit: 100 }),
    staleTime: 30_000,
  });
  const stats = useQuery({
    queryKey: JOURNAL_STATS_KEY,
    queryFn: () => getJournalStats({ by: "setup", min_sample: 5 }),
    staleTime: 60_000,
  });
  const detail = useQuery({
    queryKey: ["strategy", "journal", "detail", selectedId],
    queryFn: () => getJournal(selectedId as number),
    enabled: selectedId !== null,
    staleTime: 30_000,
  });

  const items = journals.data?.fact?.items ?? [];
  const statsFact = stats.data?.fact ?? null;

  return (
    <div className="space-y-4">
      <PageHeader title="交易日志" />

      {stats.isPending ? (
        <Card>
          <CardContent className="space-y-2 p-4">
            <Skeleton className="h-5 w-40" />
            <Skeleton className="h-8 w-full" />
          </CardContent>
        </Card>
      ) : stats.isError ? (
        <Card>
          <CardContent className="p-4">
            <ErrorState
              message={stats.error.message}
              onRetry={() => void stats.refetch()}
            />
          </CardContent>
        </Card>
      ) : statsFact ? (
        <JournalStatsSummary stats={statsFact} />
      ) : null}

      <Card>
        <CardContent>
          <div className="-mx-4 -mb-4">
            {journals.isPending ? (
              <div className="space-y-2 p-4">
                <Skeleton className="h-8 w-full" />
                <Skeleton className="h-8 w-full" />
                <Skeleton className="h-8 w-2/3" />
              </div>
            ) : journals.isError ? (
              <div className="p-4">
                <ErrorState
                  message={journals.error.message}
                  onRetry={() => void journals.refetch()}
                />
              </div>
            ) : items.length === 0 ? (
              <div className="p-4">
                <EmptyState
                  message={journals.data?.gap ?? "还没有交易日志"}
                />
              </div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>时间</TableHead>
                    <TableHead>决策</TableHead>
                    <TableHead>标的</TableHead>
                    <TableHead>打法版本</TableHead>
                    <TableHead>当时理由</TableHead>
                    <TableHead>复盘</TableHead>
                    <TableHead className="text-right tabular-nums">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {items.map((item) => (
                    <TableRow key={item.id}>
                      <TableCell className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
                        {formatTradeTime(item.decision_at)}
                      </TableCell>
                      <TableCell>
                        <Badge variant="outline" className="text-[10px] font-normal">
                          {JOURNAL_DECISION_LABEL[item.decision] ?? item.decision}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-xs">
                        {item.code ? (
                          <span className="font-mono">{item.code}</span>
                        ) : (
                          <span className="text-muted-foreground">—</span>
                        )}
                        {item.name ? (
                          <div className="text-muted-foreground">{item.name}</div>
                        ) : null}
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {journalPlaybookLabel(item)}
                      </TableCell>
                      <TableCell className="max-w-64 text-xs">
                        <span className="line-clamp-2">{item.reason}</span>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {journalReviewSummaryText(item.review_summary)}
                      </TableCell>
                      <TableCell className="text-right">
                        <Button
                          size="sm"
                          variant="ghost"
                          aria-label={`查看交易日志 #${item.id}`}
                          onClick={() => setSelectedId(item.id)}
                        >
                          查看
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>
        </CardContent>
      </Card>

      <Dialog
        open={selectedId !== null}
        onOpenChange={(open) => {
          if (!open) setSelectedId(null);
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>交易日志 #{selectedId}</DialogTitle>
            <DialogDescription>
              当时记录 · 实际事实 · 事后复盘
            </DialogDescription>
          </DialogHeader>
          {detail.isPending ? (
            <div className="space-y-2">
              <Skeleton className="h-24 w-full" />
              <Skeleton className="h-24 w-full" />
              <Skeleton className="h-24 w-full" />
            </div>
          ) : detail.isError ? (
            <ErrorState
              message={detail.error.message}
              onRetry={() => void detail.refetch()}
            />
          ) : detail.data?.fact ? (
            <JournalDetailView detail={detail.data.fact} />
          ) : (
            <EmptyState message={detail.data?.gap ?? "这条日志不可见或已删除"} />
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setSelectedId(null)}>
              关闭
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

export default JournalPage;
