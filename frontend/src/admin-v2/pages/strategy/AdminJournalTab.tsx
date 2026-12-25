/**
 * 管理后台 v2 · 策略管理「交易日志」只读 tab（item 634）。
 *
 * 只读展示 owner 们的交易日志（当时记录）、统计归因摘要与复盘（事后视角
 * post_hoc）；不提供代写/代删/改打法版本（写入口只在 agent 的 MCP/REST）。
 * 六态：首载骨架、首载错误、有旧数据刷新失败保留旧行标「非最新」、刷新中
 * `UpdatingNotice`、gap 不当空、空态 `EmptyState`。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { JournalDetailView } from "@/components/journal/journal-detail-view";
import {
  getAdminJournal,
  getAdminJournalStats,
  listAdminJournals,
} from "@/lib/admin-api";
import { formatTradeTime } from "@/lib/format";
import {
  JOURNAL_DECISION_LABEL,
  journalPlaybookLabel,
  journalReviewSummaryText,
} from "@/lib/journal-model";
import type { JournalListItem } from "@/lib/journal-types";
import { qk } from "../../api/query-keys";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { PageTabs } from "../../ui/page-tabs";
import { StatusBadge } from "../../ui/status-badge";
import { EmptyState, ErrorState, UpdatingNotice } from "../../ui/states";
import { STRATEGY_TABS, strategyRefreshFailureMessage } from "./strategy-model";

const journalColumns: readonly DataTableColumn<JournalListItem>[] = [
  {
    id: "decision_at",
    header: "时间",
    cell: (item) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
        {formatTradeTime(item.decision_at)}
      </span>
    ),
  },
  {
    id: "decision",
    header: "决策",
    cell: (item) => (
      <Badge variant="outline" className="font-normal">
        {JOURNAL_DECISION_LABEL[item.decision] ?? item.decision}
      </Badge>
    ),
  },
  {
    id: "code",
    header: "标的",
    cell: (item) => (
      <span className="font-mono text-xs">
        {item.code ?? "—"}
        {item.name ? (
          <span className="ml-1 font-sans text-muted-foreground">
            {item.name}
          </span>
        ) : null}
      </span>
    ),
  },
  {
    id: "playbook",
    header: "打法版本",
    hideOnMobile: true,
    cell: (item) => (
      <span className="text-xs text-muted-foreground">
        {journalPlaybookLabel(item)}
      </span>
    ),
  },
  {
    id: "reason",
    header: "当时理由",
    hideOnMobile: true,
    cell: (item) => (
      <span className="line-clamp-2 text-xs">{item.reason}</span>
    ),
  },
  {
    id: "review",
    header: "复盘",
    cell: (item) => (
      <span className="text-xs text-muted-foreground">
        {journalReviewSummaryText(item.review_summary)}
      </span>
    ),
  },
];

export function AdminJournalTab() {
  const journalsQuery = useQuery({
    queryKey: qk.strategy.journal(),
    queryFn: () => listAdminJournals({ limit: 100 }),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const journalStatsQuery = useQuery({
    queryKey: qk.strategy.journalStats(),
    queryFn: () => getAdminJournalStats({ by: "setup", min_sample: 5 }),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const [journalTargetId, setJournalTargetId] = React.useState<number | null>(
    null
  );

  const journalRows = journalsQuery.data?.fact?.items ?? [];
  const journalStatsFact = journalStatsQuery.data?.fact ?? null;
  const journalsHasData = journalsQuery.data !== undefined;
  const journalsFirstLoading = journalsQuery.isLoading && !journalsHasData;
  const journalsUpdating = journalsQuery.isFetching && journalsHasData;
  const journalsStaleError =
    journalsHasData && journalsQuery.error ? journalsQuery.error : null;
  const journalsGapMessage =
    journalsHasData && journalsQuery.data?.fact === null
      ? journalsQuery.data.gap?.trim() || "交易日志暂不可用"
      : null;

  const refreshJournals = React.useCallback(() => {
    void journalsQuery.refetch();
    void journalStatsQuery.refetch();
  }, [journalsQuery, journalStatsQuery]);

  return (
    <div className="space-y-6" data-slot="admin-journal-tab">
      <PageHeader
        title="策略管理"
        purpose="角色约束风控（mandate）并限定允许打法，打法定义可复用的交易模板。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={journalsQuery.dataUpdatedAt ?? 0}
            isFetching={journalsQuery.isFetching}
            onRefresh={refreshJournals}
          />
        }
        tabs={<PageTabs tabs={STRATEGY_TABS} defaultValue="roles" />}
      />
      <Card>
        <CardHeaderRow>
          <CardTitle as="h2" className="text-sm">
            交易日志
            {journalsHasData ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {journalRows.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          {journalsStaleError ? (
            <div className="flex flex-wrap items-center gap-2">
              <ErrorState
                inline
                message={strategyRefreshFailureMessage(journalsStaleError)}
                requestId={asyncErrorRequestId(journalsStaleError)}
                onRetry={refreshJournals}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </div>
          ) : null}
          {journalsUpdating ? <UpdatingNotice /> : null}
          {journalStatsFact ? (
            <div
              className="space-y-1 rounded-md border p-3"
              data-slot="admin-journal-stats"
            >
              <p className="text-xs text-muted-foreground">
                统计归因 · 按 {journalStatsFact.by} · 最少样本{" "}
                {journalStatsFact.min_sample} 笔
              </p>
              <ul className="space-y-0.5 text-xs">
                {journalStatsFact.summary.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </div>
          ) : null}
          <DataTable<JournalListItem>
            columns={journalColumns}
            rows={journalRows}
            rowKey={(item) => String(item.id)}
            isLoading={journalsFirstLoading}
            error={
              journalsHasData ? undefined : (journalsQuery.error ?? undefined)
            }
            isEmpty={journalRows.length === 0}
            empty={{ message: journalsGapMessage ?? "还没有交易日志" }}
            onRetry={refreshJournals}
            actionsHeader="操作"
            mobileLayout="cards"
            rowActions={(item) => (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-label={`查看交易日志「#${item.id}」`}
                onClick={() => setJournalTargetId(item.id)}
              >
                查看
              </Button>
            )}
          />
        </CardContent>
      </Card>
      {journalTargetId !== null ? (
        <JournalDetailDialog
          journalId={journalTargetId}
          onClose={() => setJournalTargetId(null)}
        />
      ) : null}
    </div>
  );
}

function JournalDetailDialog({
  journalId,
  onClose,
}: {
  readonly journalId: number;
  readonly onClose: () => void;
}) {
  const detailQuery = useQuery({
    queryKey: qk.strategy.journalDetail(journalId),
    queryFn: () => getAdminJournal(journalId),
    retry: false,
    staleTime: 30_000,
  });
  return (
    <Dialog
      open
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
    >
      <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>交易日志 #{journalId}</DialogTitle>
          <DialogDescription>当时记录 · 实际事实 · 事后复盘</DialogDescription>
        </DialogHeader>
        {detailQuery.isPending ? (
          <div className="space-y-2">
            <Skeleton className="h-24 w-full" />
            <Skeleton className="h-24 w-full" />
            <Skeleton className="h-24 w-full" />
          </div>
        ) : detailQuery.isError ? (
          <ErrorState
            message={detailQuery.error.message}
            onRetry={() => void detailQuery.refetch()}
          />
        ) : detailQuery.data?.fact ? (
          <JournalDetailView detail={detailQuery.data.fact} />
        ) : (
          <EmptyState message={detailQuery.data?.gap ?? "这条日志不可见"} />
        )}
        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
