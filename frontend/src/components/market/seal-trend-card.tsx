import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useSealSnapshot } from "@/lib/queries"
import { CardTitle } from "@/components/ui/card"
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card"
import { Skeleton } from "@/components/ui/skeleton"
import { formatAmount, formatRatioPct } from "@/lib/format"

/** 封单走势：当日 4 个时点的封单总额与平均封单比（本地库 seal_snapshot）。 */
export function SealTrendCard() {
  const dataQuery = useSealSnapshot();
  const { data, isLoading } = dataQuery
  if (dataQuery.isError) return <ErrorState message={dataQuery.error?.message} onRetry={() => void dataQuery.refetch()} />;
  const fact = data?.fact
  const slots = fact?.slots ?? []

  if (isLoading) return <Skeleton className="h-32 w-full" />

  const max = Math.max(1, ...slots.map((slot) => slot.seal_amount))

  return (
    <DashboardCard size="sm">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">封单走势</CardTitle>
        <span className="text-[11px] text-muted-foreground">{fact?.trade_date ?? "无数据"}</span>
      </DashboardCardHeader>
      <DashboardCardBody className="space-y-2">
        {slots.length === 0 && <EmptyState message="暂无封单快照" />}
        {slots.map((slot) => (
          <div key={slot.slot} className="flex items-center gap-2 text-[11px]">
            <span className="w-10 shrink-0 text-muted-foreground">{slot.slot}</span>
            <div className="h-2 flex-1 overflow-hidden rounded-full bg-muted">
              <div
                className="h-full rounded-full bg-[#ff9f0a]"
                style={{ width: `${Math.round((slot.seal_amount / max) * 100)}%` }}
              />
            </div>
            <span className="tabular-nums w-16 shrink-0 text-right">{formatAmount(String(slot.seal_amount))}</span>
            <span className="tabular-nums w-14 shrink-0 text-right text-muted-foreground">
              {formatRatioPct(String(slot.avg_seal_ratio))}
            </span>
          </div>
        ))}
        {fact?.top?.length ? (
          <div className="flex flex-wrap gap-x-3 gap-y-1 border-t pt-2 text-[11px] text-muted-foreground">
            {fact.top.slice(0, 3).map((row) => (
              <span key={row.code} className="tabular-nums">
                {row.name} {formatAmount(row.seal_amount)}
              </span>
            ))}
          </div>
        ) : null}
      </DashboardCardBody>
    </DashboardCard>
  )
}
