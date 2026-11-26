import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useSectorWater } from "@/lib/queries"
import { Badge } from "@/components/ui/badge"
import { CardTitle } from "@/components/ui/card"
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card"
import { Skeleton } from "@/components/ui/skeleton"
import { formatAmount, formatRatioPct } from "@/lib/format"

/** 板块水位：成交额占比前 N 名 + 相对 5 日均值的 crowd（>1 放量、<1 缩量）。 */
export function SectorWaterCard() {
  const dataQuery = useSectorWater();
  const { data, isLoading } = dataQuery
  if (dataQuery.isError) return <ErrorState message={dataQuery.error?.message} onRetry={() => void dataQuery.refetch()} />;
  const fact = data?.fact
  const boards = fact?.boards ?? []

  if (isLoading) return <Skeleton className="h-36 w-full" />

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">板块水位</CardTitle>
        <span className="text-[11px] text-muted-foreground">{fact?.trade_date ?? "无数据"}</span>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-1.5">
        {boards.length === 0 && <EmptyState message="暂无板块数据" />}
        {boards.map((row) => (
          <div key={row.board_code} className="flex items-center justify-between gap-2 text-xs">
            <span className="min-w-0 truncate">
              <span className="tabular-nums mr-1 text-muted-foreground">{row.rank}</span>
              {row.board_name}
            </span>
            <span className="flex shrink-0 items-center gap-2">
              <span className="tabular-nums text-[11px] text-muted-foreground">
                {formatAmount(row.amount)}
              </span>
              <Badge variant={row.crowd && row.crowd > 1.1 ? "default" : "secondary"} className="tabular-nums">
                {formatRatioPct(row.share, 1, false)}
              </Badge>
            </span>
          </div>
        ))}
      </DashboardCardBody>
    </DashboardCard>
  )
}
