import { ErrorState, EmptyState } from "@/components/market/data-state";
import { useBoardHistory } from "@/lib/queries"
import { Badge } from "@/components/ui/badge"
import { CardTitle } from "@/components/ui/card"
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card"
import { Skeleton } from "@/components/ui/skeleton"
import type { ThemeRow } from "@/lib/types"

/** 题材归因：昨日/今日涨停最集中的题材（来自 theme_daily 本地库）。 */
export function ThemeCard() {
  const dataQuery = useBoardHistory();
  const { data, isLoading } = dataQuery
  if (dataQuery.isError) return <ErrorState message={dataQuery.error?.message} onRetry={() => void dataQuery.refetch()} />;
  const themes = data?.fact?.themes ?? []

  if (isLoading) return <Skeleton className="h-36 w-full" />

  const grouped = new Map<string, typeof themes>()
  for (const row of themes as ThemeRow[]) {
    const list = grouped.get(row.trade_date) ?? []
    list.push(row)
    grouped.set(row.trade_date, list)
  }
  const [latestDate, latestRows] = [...grouped.entries()].sort((a, b) =>
    a[0] < b[0] ? 1 : -1,
  )[0] ?? ["", []]

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">题材归因</CardTitle>
        <span className="text-[11px] text-muted-foreground">{latestDate || "无数据"}</span>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-2">
        {latestRows.length === 0 && (
          <EmptyState message="暂无题材数据" />
        )}
        {(latestRows as ThemeRow[]).slice(0, 8).map((row) => (
          <div key={row.theme} className="flex items-center justify-between gap-2 text-xs">
            <span className="truncate">{row.theme}</span>
            <span className="flex shrink-0 items-center gap-1.5">
              <Badge variant="secondary" className="tabular-nums">
                {row.zt_count ?? 0} 家
              </Badge>
              <span className="tabular-nums text-[11px] text-muted-foreground">
                最高 {row.max_board ?? "-"} 板
              </span>
            </span>
          </div>
        ))}
      </DashboardCardBody>
    </DashboardCard>
  )
}
