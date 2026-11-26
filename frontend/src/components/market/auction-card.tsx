import { EmptyState, ErrorState } from "@/components/market/data-state";
import { ArrowUpRight } from "lucide-react";
import { Link, useNavigate } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card";
import { changeClass, formatAmount, formatPrice, formatRatioPct } from "@/lib/format";
import { useAuctionBoard } from "@/lib/queries";
import { cn } from "@/lib/utils";

/** 行情首页的集合竞价迷你卡：竞价额前 12 名，整卡/单行点击进独立竞价页。 */
export function AuctionCard() {
  const navigate = useNavigate();
  const dataQuery = useAuctionBoard(1, 10, "amount", "all");
  const { data, isLoading } = dataQuery;
  if (dataQuery.isError) return <ErrorState message={dataQuery.error?.message} onRetry={() => void dataQuery.refetch()} />;
  const fact = data?.fact;
  const rows = (fact?.rows ?? fact?.items ?? []).slice(0, 10);
  const open = (code?: string) =>
    navigate(code ? `/market/auction?q=${code}` : "/market/auction");

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">集合竞价</CardTitle>
        <div className="flex items-center gap-2">
          <span className="text-[11px] text-muted-foreground">
            {fact?.trade_date ?? "-"} · {fact?.summary?.count ?? 0} 只
          </span>
          <Button variant="link" size="sm" asChild className="h-auto px-0">
            <Link to="/market/auction">
              查看全部 <ArrowUpRight />
            </Link>
          </Button>
        </div>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-1">
        {isLoading && <Skeleton className="h-24 w-full" />}
        {!isLoading && rows.length === 0 && (
          <EmptyState message="暂无竞价数据" />
        )}
        {rows.map((row) => (
          <Button
            key={row.code}
            variant="ghost"
            size="sm"
            onClick={() => open(row.code)}
            className="h-auto w-full justify-between gap-2 px-1 py-0.5 text-xs font-normal"
          >
            <span className="flex min-w-0 items-center gap-1.5">
              <span className="truncate">{row.name ?? row.code}</span>
              {row.is_limit ? (
                <Badge variant="destructive" className="h-4 px-1 text-[10px]">
                  涨停
                </Badge>
              ) : null}
            </span>
            <span className="flex shrink-0 items-center gap-2 tabular-nums">
              <span className={cn("w-14 text-right tabular-nums", changeClass(row.change_pct))}>
                {row.change_pct == null ? "-" : formatRatioPct(row.change_pct)}
              </span>
              <span className="w-14 text-right tabular-nums">{formatPrice(row.auction_price)}</span>
              <span className="w-16 text-right tabular-nums text-muted-foreground">
                {formatAmount(row.auction_amount)}
              </span>
            </span>
          </Button>
        ))}
      </DashboardCardBody>
    </DashboardCard>
  );
}
