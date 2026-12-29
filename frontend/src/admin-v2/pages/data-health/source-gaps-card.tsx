/**
 * 采集缺口 · 近 7 日：尚未解决的源头采集失败。
 *
 * 数据来自 `/admin/datasources/gaps`，与报告分开查询（旧页也是独立请求），
 * 跟随页面 30s 轮询；打开修复/归档确认框时暂停（设计文档 §5.2）。
 */
import { RefreshCw } from "lucide-react";
import type { AdminSourceGap, AdminSourceGapReport } from "@/lib/admin-api";
import { getAdminDatasourceGaps } from "@/lib/admin-api";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { qk } from "../../api/query-keys";
import { useLiveQuery } from "../../api/use-live-query";
import { AsyncContent } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { TableSkeleton } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  DATA_HEALTH_POLL_INTERVAL_MS,
  gapSourceLabel,
  isAllSourcesFailed,
} from "./model";

const GAP_COLUMNS: readonly DataTableColumn<AdminSourceGap>[] = [
  {
    id: "trade_date",
    header: "交易日",
    cell: (gap) => (
      <span className="whitespace-nowrap text-xs tabular-nums">
        {gap.trade_date}
      </span>
    ),
  },
  {
    id: "data_point",
    header: "数据点",
    cell: (gap) => (
      <span className="flex flex-wrap items-baseline gap-x-1">
        <span className="font-mono text-xs">{gap.data_point}</span>
        <span className="text-xs text-muted-foreground">· {gap.code}</span>
      </span>
    ),
  },
  {
    id: "source",
    header: "来源",
    hideOnMobile: true,
    cell: (gap) => (
      <span className="text-xs text-muted-foreground">
        {gapSourceLabel(gap)}
      </span>
    ),
  },
  {
    id: "error_type",
    header: "错误",
    cell: (gap) => (
      <StatusBadge tone={isAllSourcesFailed(gap) ? "danger" : "neutral"}>
        {gap.error_type}
      </StatusBadge>
    ),
  },
  {
    id: "attempts",
    header: "尝试",
    align: "right",
    cell: (gap) => <span className="tabular-nums">{gap.attempts}</span>,
  },
  {
    id: "last_seen_at",
    header: "最近一次",
    cell: (gap) => (
      <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
        {formatBeijingTime(gap.last_seen_at, {
          date: true,
          seconds: true,
          fallback: "—",
        })}
      </span>
    ),
  },
];

export function SourceGapsCard({
  paused = false,
}: {
  readonly paused?: boolean;
}) {
  const gaps = useLiveQuery<AdminSourceGapReport>({
    queryKey: qk.dataHealth.gaps(),
    queryFn: () => getAdminDatasourceGaps(),
    intervalMs: DATA_HEALTH_POLL_INTERVAL_MS,
    paused,
  });

  return (
    <Card data-slot="datasource-gaps-card">
      <CardHeaderRow>
        <CardTitle>采集缺口 · 近 7 日</CardTitle>
        <div className="flex items-center gap-2">
          {gaps.data ? (
            <span
              data-slot="gaps-count"
              className="text-xs tabular-nums text-muted-foreground"
            >
              {gaps.data.count} 条未解决
            </span>
          ) : null}
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="gap-1.5"
            disabled={gaps.isFetching}
            aria-busy={gaps.isFetching || undefined}
            onClick={() => void gaps.refetch()}
          >
            <RefreshCw
              className={cn("size-3.5", gaps.isFetching && "animate-spin")}
              aria-hidden="true"
            />
            刷新
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent>
        <AsyncContent
          query={gaps}
          skeleton={<TableSkeleton rows={4} />}
          empty={{
            predicate: (data) => data.gaps.length === 0,
            message: "近 7 日没有未解决的采集缺口",
          }}
        >
          {(data) => (
            <DataTable<AdminSourceGap>
              columns={GAP_COLUMNS}
              rows={data.gaps}
              rowKey={(gap, index) =>
                `${gap.trade_date}-${gap.data_point}-${gap.code}-${gap.source}-${index}`
              }
              mobileLayout="cards"
            />
          )}
        </AsyncContent>
      </CardContent>
    </Card>
  );
}
