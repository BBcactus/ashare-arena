import { EmptyState, ErrorState } from "@/components/market/data-state";
import { marketGapMessage, marketLoadErrorMessage, marketPartialMessage } from "@/lib/market-messages";
import { Link } from "react-router-dom";

import { chipSmClass } from "@/components/ui/badge";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { useIndexSnapshot } from "@/lib/queries";
import { formatBeijingMonthDay } from "@/lib/time";
import type { IndexSnapshotItem } from "@/lib/types";
import { cn } from "@/lib/utils";

/** 数据日与「今天」不一致时给出「截至 MM-DD」，避免把旧点位当成最新价。 */
function AsOfBadge({ item }: { item: IndexSnapshotItem }) {
  if (!item.stale || !item.as_of) return null;
  return (
    <span
      className={cn("rounded bg-muted font-normal text-muted-foreground", chipSmClass)}
      title={`最新数据日 ${item.as_of}`}
    >
      截至 {formatBeijingMonthDay(item.as_of)}
    </span>
  );
}

function IndexCard({ item, hint }: { item: IndexSnapshotItem; hint?: string }) {
  const close = item.price;
  const change = item.change;
  const changePct = item.change_pct;

  return (
    <Card className="transition-colors hover:border-primary/50">
      <CardContent title={close === null ? hint : undefined}>
        <div className="flex items-center justify-between text-xs text-muted-foreground">
          <span className="flex items-center gap-1.5">
            {item.name}
            <AsOfBadge item={item} />
          </span>
          <span className="text-[10px] opacity-0 transition-opacity group-hover:opacity-100">详情 ↗</span>
        </div>
        <div
          className={cn(
            "mt-1 text-xl font-semibold tabular-nums",
            changeClass(change)
          )}
        >
          {formatPrice(close)}
        </div>
        <div
          className={cn(
            "mt-0.5 flex items-baseline gap-2 text-xs tabular-nums",
            changeClass(change)
          )}
        >
          <span>
            {change === null
              ? "-"
              : `${change > 0 ? "+" : ""}${change.toFixed(2)}`}
          </span>
          <span>{formatRatioPct(changePct)}</span>
        </div>
      </CardContent>
    </Card>
  );
}

/** 指数条：6 个 A 股指数（与顶栏共用一次请求，10s 刷新）。 */
export function IndexBar() {
  const query = useIndexSnapshot();
  const indexes = query.data?.fact?.indexes;

  if (query.isError) return <ErrorState message={marketLoadErrorMessage("index")} onRetry={() => void query.refetch()} />;
  if (!query.isLoading && !indexes?.length) return <EmptyState message={marketGapMessage("index", query.data?.gap)} />;
  if (!indexes) {
    return (
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3 xl:grid-cols-6">
        {Array.from({ length: 6 }).map((_, i) => (
          <Card key={i}>
            <CardContent className="space-y-2">
              <Skeleton className="h-3 w-16" />
              <Skeleton className="h-7 w-24" />
              <Skeleton className="h-3 w-20" />
            </CardContent>
          </Card>
        ))}
      </div>
    );
  }

  const hint = query.data?.gap
    ? marketPartialMessage("index")
    : "暂无指数数据";

  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-3 xl:grid-cols-6">
      {indexes.map((item) => (
        <Link key={item.key} to={`/market/index/${item.key}`} className="group block">
          <IndexCard item={item} hint={hint} />
        </Link>
      ))}
    </div>
  );
}
