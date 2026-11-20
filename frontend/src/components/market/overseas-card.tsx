import { CardTitle } from "@/components/ui/card"
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card"
import { Skeleton } from "@/components/ui/skeleton"
import { changeClass, formatPercent, formatPrice } from "@/lib/format"
import { useIndexSnapshot } from "@/lib/queries"

/** 外盘 9 个指数（与龙头战法口径一致：缺数据就显示「—」，绝不换标的）。 */
export function OverseasCard() {
  const query = useIndexSnapshot()
  const rows = query.data?.fact?.overseas

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">外盘</CardTitle>
        <span className="text-[11px] text-muted-foreground">上一交易日</span>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-1">
        {!rows && <Skeleton className="h-24 w-full" />}
        {rows?.map((row) => (
          <div
            key={row.name}
            title={row.unavailable ? "这轮上游没给这个指数" : row.us_date ?? undefined}
            className={
              "flex items-center justify-between gap-2 py-0.5 text-xs " +
              (row.unavailable ? "opacity-50" : "")
            }
          >
            <span className="min-w-0 truncate">{row.name}</span>
            <span className="flex shrink-0 items-baseline gap-2 tabular-nums">
              <span>{row.unavailable ? "—" : formatPrice(row.price)}</span>
              <span
                className={
                  "w-14 text-right " +
                  (row.unavailable
                    ? "text-muted-foreground"
                    : changeClass(row.change_pct))
                }
              >
                {row.unavailable ? "—" : formatPercent(row.change_pct)}
              </span>
            </span>
          </div>
        ))}
      </DashboardCardBody>
    </DashboardCard>
  )
}
