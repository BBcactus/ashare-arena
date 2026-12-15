import { Link } from "react-router-dom";

import { ErrorState } from "@/components/market/data-state";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import { MarketIndexDetailLink } from "@/components/market/market-index-detail-link";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { useMarketIndexes } from "@/lib/market-index-api";
import { cn } from "@/lib/utils";

export function MarketIndexesOverviewCard() {
  const query = useMarketIndexes();
  if (query.isError) {
    return <ErrorState message={marketLoadErrorMessage("index")} onRetry={() => void query.refetch()} />;
  }
  if (query.isPending) return <Skeleton className="h-40 w-full" />;

  const groups = query.data?.fact?.groups ?? [];
  const cnItems = groups.find((group) => group.group === "cn")?.items.slice(0, 6) ?? [];
  const overseasItems = groups
    .filter((group) => group.group === "hk" || group.group === "global")
    .flatMap((group) => group.items)
    .slice(0, 10);
  if (!cnItems.length && !overseasItems.length) return <Link to="/market/indexes"><Card><CardContent>暂无指数数据</CardContent></Card></Link>;

  return (
    <Card className="relative transition-colors hover:border-primary/50">
      <Link
        to="/market/indexes"
        className="absolute inset-0 z-0 rounded-xl focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        aria-label="查看全部指数"
      />
      <CardHeaderRow className="pointer-events-none relative z-10">
          <CardTitle className="text-sm">大盘 / 外盘</CardTitle>
          <span className="text-[11px] text-muted-foreground">全部指数 ↗</span>
        </CardHeaderRow>
        <CardContent className="pointer-events-none relative z-10">
          <div className="grid min-w-0 gap-4 lg:grid-cols-2">
            <section className="min-w-0" aria-label="A股大盘">
              <h2 className="mb-2 text-xs font-medium text-muted-foreground">A 股大盘</h2>
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                {cnItems.map((item) => (
                  <MarketIndexDetailLink
                    key={item.key}
                    itemKey={item.key}
                    name={item.name}
                    className="pointer-events-auto min-w-0 rounded-lg border bg-muted/20 p-2.5 transition-colors hover:border-primary/50 hover:bg-accent/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
                  >
                    <div className="truncate text-xs text-muted-foreground">{item.name}</div>
                    <div className={cn("mt-1 text-xl font-semibold tabular-nums", item.available ? changeClass(item.change) : "text-muted-foreground")}>
                      {item.available ? formatPrice(item.price) : "—"}
                    </div>
                    <div className={cn("mt-0.5 flex flex-wrap items-baseline gap-x-2 text-xs tabular-nums", item.available ? changeClass(item.change) : "text-muted-foreground")}>
                      <span>{item.available && item.change !== null ? `${item.change > 0 ? "+" : ""}${item.change.toFixed(2)}` : "—"}</span>
                      <span>{item.available ? formatRatioPct(item.change_pct) : "—"}</span>
                    </div>
                  </MarketIndexDetailLink>
                ))}
              </div>
            </section>
            <section className="min-w-0" aria-label="外盘">
              <h2 className="mb-2 text-xs font-medium text-muted-foreground">外盘</h2>
              <div className="grid min-w-0 grid-cols-1 gap-x-4 sm:grid-cols-2">
                {overseasItems.map((item) => (
                  <MarketIndexDetailLink
                    key={item.key}
                    itemKey={item.key}
                    name={item.name}
                    className="pointer-events-auto flex min-w-0 items-baseline justify-between gap-2 border-b py-2 text-sm tabular-nums transition-colors hover:border-primary/50 hover:bg-accent/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 last:border-0"
                  >
                    <span className="truncate text-muted-foreground">{item.name}</span>
                    <span className={cn("shrink-0", item.available ? changeClass(item.change_pct) : "text-muted-foreground")}>
                      {item.available ? formatRatioPct(item.change_pct) : "—"}
                    </span>
                  </MarketIndexDetailLink>
                ))}
              </div>
            </section>
          </div>
        </CardContent>
    </Card>
  );
}
