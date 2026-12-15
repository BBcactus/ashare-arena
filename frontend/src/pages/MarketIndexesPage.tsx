import { Link } from "react-router-dom";

import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { useMarketIndexes, useMarketSession } from "@/lib/market-index-api";
import { indexQuote, orderedIndexGroups } from "@/lib/market-index-view";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import { cn } from "@/lib/utils";

function sessionText(label?: string | null, isTradingDay?: boolean) {
  if (isTradingDay === false) return "休市 · 非交易日";
  if (isTradingDay === undefined) return "会话状态未知";
  if (label) return label;
  return "交易日";
}

export function MarketIndexesPage() {
  const indexes = useMarketIndexes();
  const session = useMarketSession();
  const groups = orderedIndexGroups(indexes.data?.fact?.groups ?? []);
  const gap = indexes.data?.gap;

  return (
    <div className="space-y-4">
      <PageHeader title="全部指数" back={{ to: "/market", label: "返回行情" }} />
      <MarketNav />
      <div className="flex flex-wrap items-center gap-2 text-sm" aria-live="polite">
        <span className="rounded-full bg-muted px-3 py-1 text-muted-foreground">
          {session.isPending ? "会话状态加载中" : session.isError ? "会话状态暂不可用" : sessionText(session.data?.fact?.session_label ?? session.data?.fact?.session, session.data?.fact?.is_trading_day)}
        </span>
        {session.data?.fact?.is_trading_day ? <span className="text-muted-foreground">交易日</span> : null}
        {session.data?.fact?.holiday ? <span className="text-muted-foreground">{session.data.fact.holiday}</span> : null}
      </div>

      {indexes.isError ? (
        <ErrorState message={marketLoadErrorMessage("index")} onRetry={() => void indexes.refetch()} />
      ) : null}
      {!indexes.isError && gap ? (
        <div role="status" className="rounded-lg border border-border bg-muted/40 px-4 py-3 text-sm text-muted-foreground">
          {gap}
        </div>
      ) : null}
      {indexes.isPending ? <TableSkeleton rows={12} /> : null}
      {!indexes.isPending && !indexes.isError && groups.length === 0 ? (
        <EmptyState message={gap ?? "暂无指数数据"} />
      ) : null}

      <div className="space-y-4">
        {groups.map((group) => (
          <Card key={group.group}>
            <CardHeaderRow>
              <CardTitle className="text-base">{group.label}</CardTitle>
              <span className="text-xs text-muted-foreground">{group.items.length} 个标的</span>
            </CardHeaderRow>
            <CardContent className="space-y-0">
              <div className="grid grid-cols-[minmax(0,1.2fr)_minmax(0,0.9fr)_minmax(0,1fr)_minmax(0,0.9fr)] items-center gap-1.5 border-b pb-2 text-xs text-muted-foreground sm:gap-2">
                <span>指数</span><span className="text-right">最新价</span><span className="text-right">涨跌幅</span><span className="text-right">涨跌额</span>
              </div>
              {group.items.map((item) => {
                const quote = indexQuote(item);
                return (
                  <Link key={item.key} to={`/market/indexes/${encodeURIComponent(item.key)}`} className="grid min-h-12 grid-cols-[minmax(0,1.2fr)_minmax(0,0.9fr)_minmax(0,1fr)_minmax(0,0.9fr)] items-center gap-1.5 border-b py-2 text-sm transition-colors last:border-0 hover:bg-muted/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring sm:gap-2">
                    <span className="min-w-0 truncate font-medium">{item.name}</span>
                    <span className={cn("text-right tabular-nums", item.available ? changeClass(quote.change) : "text-muted-foreground")}>{item.available ? formatPrice(quote.price) : "—"}</span>
                    <span className={cn("text-right tabular-nums", item.available ? changeClass(quote.changePct) : "text-muted-foreground")}>{item.available ? formatRatioPct(quote.changePct) : "—"}</span>
                    <span className={cn("text-right tabular-nums", item.available ? changeClass(quote.change) : "text-muted-foreground")}>{item.available && quote.change !== null ? `${quote.change > 0 ? "+" : ""}${quote.change.toFixed(2)}` : "—"}</span>
                  </Link>
                );
              })}
            </CardContent>
          </Card>
        ))}
      </div>
    </div>
  );
}
