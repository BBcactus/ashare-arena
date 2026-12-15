import { useNavigate, useSearchParams } from "react-router-dom";

import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import {
  RS_BENCHMARKS,
  RS_WINDOWS,
  formatRelativeStrength,
} from "@/components/market/relative-strength-card";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { DataTable, type DataColumn } from "@/components/ui/data-table";
import { Pagination } from "@/components/ui/pagination";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { changeClass, formatRatioPct } from "@/lib/format";
import { useRelativeStrengthRanking } from "@/lib/queries";
import { marketGapMessage, marketLoadErrorMessage } from "@/lib/market-messages";
import { formatBeijingTime } from "@/lib/time";
import type {
  RelativeStrengthBenchmark,
  RelativeStrengthRankingItem,
} from "@/lib/types";
import { cn } from "@/lib/utils";

const DIRECTIONS = [
  { value: "desc", label: "强→弱" },
  { value: "asc", label: "弱→强" },
] as const;

const COLUMNS: DataColumn<RelativeStrengthRankingItem>[] = [
  {
    key: "rank",
    label: "位次",
    width: 72,
    sortable: false,
    align: "right",
    className: "tabular-nums",
    render: (row) => row.rank ?? "—",
  },
  {
    key: "code",
    label: "代码",
    width: 92,
    sortable: false,
    className: "font-mono text-xs",
    render: (row) => row.code,
  },
  {
    key: "name",
    label: "名称",
    width: 110,
    sortable: false,
    render: (row) => (
      <span className="inline-flex items-center gap-1.5">
        <span className={cn(row.stale && "text-muted-foreground")}>
          {row.name ?? "—"}
        </span>
        {row.stale ? (
          <Badge
            variant="outline"
            className="border-border/70 px-1 py-0 font-normal leading-4 text-muted-foreground"
            title="停牌或缺当日行情，按最后交易日计算，不参与分位/位次"
          >
            停牌
          </Badge>
        ) : null}
      </span>
    ),
  },
  {
    key: "rs",
    label: "相对强度",
    width: 112,
    sortable: false,
    align: "right",
    className: "tabular-nums",
    render: (row) => (
      <span className={cn("font-medium", changeClass(row.rs))}>
        {formatRelativeStrength(row.rs)}
      </span>
    ),
  },
  {
    key: "rs_percentile",
    label: "分位",
    width: 88,
    sortable: false,
    align: "right",
    className: "tabular-nums",
    render: (row) =>
      row.rs_percentile === null
        ? "—"
        : formatRatioPct(row.rs_percentile, 1, false),
  },
  {
    key: "stock_return",
    label: "个股收益",
    width: 100,
    sortable: false,
    align: "right",
    className: "tabular-nums",
    render: (row) => (
      <span className={changeClass(row.stock_return)}>
        {formatRatioPct(row.stock_return)}
      </span>
    ),
  },
  {
    key: "benchmark_return",
    label: "基准收益",
    width: 100,
    sortable: false,
    align: "right",
    className: "tabular-nums",
    render: (row) => (
      <span className={changeClass(row.benchmark_return)}>
        {formatRatioPct(row.benchmark_return)}
      </span>
    ),
  },
  {
    key: "sector_name",
    label: "行业",
    width: 120,
    sortable: false,
    render: (row) => row.sector_name ?? "—",
  },
];

/**
 * 相对强度榜：RS 排名由后端在「全市场一次取数」里算，分页只切本页。
 * 各列不做本地排序，排序方向走 `direction` 参数，避免把一页 50 只当成全市场。
 */
export function RelativeStrengthPage() {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();

  const windowParam = params.get("window") === "60" ? "60" : "20";
  const benchmarkParam = RS_BENCHMARKS.some(
    (item) => item.value === params.get("benchmark")
  )
    ? (params.get("benchmark") as RelativeStrengthBenchmark)
    : "hs300";
  const directionParam = params.get("direction") === "asc" ? "asc" : "desc";
  const pageParam = Math.max(1, Number(params.get("page") ?? 1) || 1);

  const query = useRelativeStrengthRanking(
    Number(windowParam),
    benchmarkParam,
    directionParam,
    pageParam
  );
  const data = query.data;
  const fact = data?.fact ?? null;

  const patch = (next: Record<string, string | number>) => {
    const merged = new URLSearchParams(params);
    for (const [key, value] of Object.entries(next)) {
      merged.set(key, String(value));
    }
    setParams(merged, { replace: true });
  };

  return (
    <div className="space-y-3">
      <PageHeader title="相对强度" back={{ to: "/market" }} />
      <MarketNav />
      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">RS 榜</CardTitle>
          <div className="flex flex-wrap items-center gap-2">
            <SegmentedControl
              options={RS_WINDOWS}
              value={windowParam}
              onValueChange={(value) => patch({ window: value, page: 1 })}
            />
            <SegmentedControl
              options={DIRECTIONS}
              value={directionParam}
              onValueChange={(value) => patch({ direction: value, page: 1 })}
            />
          </div>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <SegmentedControl
              options={RS_BENCHMARKS}
              value={benchmarkParam}
              onValueChange={(value) => patch({ benchmark: value, page: 1 })}
            />
            {fact ? (
              <span className="ml-auto text-xs text-muted-foreground">
                {fact.realtime
                  ? `盘中实时（截至 ${formatBeijingTime(data?.as_of)}）`
                  : `截至 ${fact.trade_date} 收盘`}{" "}
                · 有效 {fact.valid_count}/{fact.universe_count} 只
              </span>
            ) : null}
          </div>

          {query.isPending ? (
            <TableSkeleton rows={10} />
          ) : query.isError ? (
            <ErrorState
              message={marketLoadErrorMessage("relative-strength")}
              onRetry={() => void query.refetch()}
            />
          ) : !fact ? (
            <EmptyState message={marketGapMessage("relative-strength", data?.gap, "暂无相对强度数据")} />
          ) : (
            <>
              <DataTable
                rows={fact.items}
                columns={COLUMNS}
                storageKey="market-relative-strength-table"
                rowKey={(row) => row.code}
                onRowClick={(row) => navigate(`/market/stock/${row.code}`)}
              />
              <Pagination
                pagination={fact.pagination}
                onChange={(page) => patch({ page })}
                unit="只"
              />
            </>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
