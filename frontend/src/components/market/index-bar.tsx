import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { changeClass, formatPrice, formatRatioPct, toNumber } from "@/lib/format";
import { INDEX_ITEMS, useIndexKline, type IndexKey } from "@/lib/queries";
import { cn } from "@/lib/utils";

function IndexCard({ index, label }: { index: IndexKey; label: string }) {
  const query = useIndexKline(index);

  if (query.isPending) {
    return (
      <Card>
        <CardContent className="space-y-2 p-4">
          <Skeleton className="h-3 w-20" />
          <Skeleton className="h-7 w-28" />
          <Skeleton className="h-3 w-24" />
        </CardContent>
      </Card>
    );
  }

  const bars = query.data?.fact?.bars ?? [];
  const latest = bars.length > 0 ? bars[bars.length - 1] : null;
  const previous = bars.length > 1 ? bars[bars.length - 2] : null;
  const close = latest ? toNumber(latest.close) : null;
  const prevClose = previous ? toNumber(previous.close) : null;
  const change =
    close !== null && prevClose !== null ? close - prevClose : null;
  const changePct =
    change !== null && prevClose ? change / prevClose : null;
  const hint =
    query.data?.gap ??
    (query.isError ? "指数数据加载失败" : "暂无指数数据");

  return (
    <Card>
      <CardContent className="p-4" title={close === null ? hint : undefined}>
        <div className="text-xs text-muted-foreground">{label}</div>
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

/** 指数条：上证 / 深成 / 创业板（3s 刷新）。 */
export function IndexBar() {
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
      {INDEX_ITEMS.map((item) => (
        <IndexCard key={item.key} index={item.key} label={item.label} />
      ))}
    </div>
  );
}
