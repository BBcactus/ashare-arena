import { ErrorState } from "@/components/market/data-state";
import { CardTitle } from "@/components/ui/card";
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card";
import { changeClass, formatAmount, formatPrice, formatRatioPct } from "@/lib/format";
import { useRanking } from "@/lib/queries";
import { cn } from "@/lib/utils";

/** 领涨 / 领跌：涨幅榜前 6 只，点代码进详情。 */
export function LeadersCard({ onSelect }: { onSelect: (code: string) => void }) {
  const gainers = useRanking("change_pct");
  const amount = useRanking("amount");

  if (gainers.isError) return <ErrorState message={gainers.error?.message} onRetry={() => void gainers.refetch()} />;
  if (amount.isError) return <ErrorState message={amount.error?.message} onRetry={() => void amount.refetch()} />;
  const top = (gainers.data?.fact?.items ?? []).slice(0, 6);
  const heavy = (amount.data?.fact?.items ?? []).slice(0, 4);

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader>
        <CardTitle className="text-sm">领涨与活跃</CardTitle>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-3">
        {top.length === 0 && (
          <p className="text-xs text-muted-foreground">涨幅榜暂无数据</p>
        )}
        {top.map((item) => (
          <button
            key={item.code}
            type="button"
            className="flex w-full items-center justify-between gap-2 rounded-md px-1 py-0.5 text-left hover:bg-muted/60"
            onClick={() => onSelect(item.code)}
          >
            <span className="min-w-0">
              <span className="block truncate text-sm">{item.name}</span>
              <span className="block text-xs text-muted-foreground">{item.code}</span>
            </span>
            <span className="shrink-0 text-right tabular-nums">
              <span className={cn("block text-sm font-medium tabular-nums", changeClass(item.change_pct))}>
                {formatRatioPct(item.change_pct, 2)}
              </span>
              <span className="block text-xs text-muted-foreground tabular-nums">
                {formatPrice(item.price)}
              </span>
            </span>
          </button>
        ))}
        {heavy.length > 0 && (
          <div className="border-t pt-2">
            <div className="mb-1 text-xs text-muted-foreground">成交额前列</div>
            <div className="space-y-1">
              {heavy.map((item) => (
                <button
                  key={item.code}
                  type="button"
                  className="flex w-full items-center justify-between text-xs hover:text-foreground"
                  onClick={() => onSelect(item.code)}
                >
                  <span className="truncate">{item.name}</span>
                  <span className="tabular-nums text-muted-foreground">
                    {formatAmount(item.amount)}
                  </span>
                </button>
              ))}
            </div>
          </div>
        )}
      </DashboardCardBody>
    </DashboardCard>
  );
}
