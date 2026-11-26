import { ErrorState, EmptyState } from "@/components/market/data-state";
import { useBoardHistory } from "@/lib/queries"
import { CardTitle } from "@/components/ui/card"
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card"
import { Skeleton } from "@/components/ui/skeleton"
import { formatRatioPct } from "@/lib/format"
import type { EmotionPoint } from "@/lib/types"

/** 情绪趋势：涨停/炸板/跌停三条线的迷你走势（纯 SVG，避免为一张小图引入图表实例）。 */
export function EmotionTrend() {
  const dataQuery = useBoardHistory();
  const { data, isLoading } = dataQuery
  if (dataQuery.isError) return <ErrorState message={dataQuery.error?.message} onRetry={() => void dataQuery.refetch()} />;
  const points = data?.fact?.emotion ?? []

  if (isLoading) return <Skeleton className="h-40 w-full" />
  if (points.length === 0) {
    return (
      <DashboardCard size="sm">
        <DashboardCardHeader>
          <CardTitle className="text-sm">情绪趋势</CardTitle>
        </DashboardCardHeader>
        <DashboardCardBody className="text-xs text-muted-foreground">
          <EmptyState message="暂无情绪历史" />
        </DashboardCardBody>
      </DashboardCard>
    )
  }

  const width = 320
  const height = 96
  const series: { key: "zt_count" | "zb_count" | "dt_count"; color: string; label: string }[] = [
    { key: "zt_count", color: "#e64545", label: "涨停" },
    { key: "zb_count", color: "#ff9f0a", label: "炸板" },
    { key: "dt_count", color: "#0aa869", label: "跌停" },
  ]
  const max = Math.max(
    1,
    ...points.flatMap((point: EmotionPoint) => series.map((item) => Number(point[item.key] ?? 0))),
  )
  const step = points.length > 1 ? width / (points.length - 1) : width
  const path = (key: "zt_count" | "zb_count" | "dt_count") =>
    points
      .map((point: EmotionPoint, index: number) => {
        const value = Number(point[key] ?? 0)
        const x = index * step
        const y = height - (value / max) * (height - 8) - 4
        return `${index === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`
      })
      .join(" ")

  const last = points[points.length - 1]
  const first = points[0]

  return (
    <DashboardCard size="sm">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">情绪趋势</CardTitle>
        <div className="flex items-center gap-3 text-[11px] text-muted-foreground">
          {series.map((item) => (
            <span key={item.key} className="flex items-center gap-1">
              <span className="inline-block h-1.5 w-3 rounded-sm" style={{ background: item.color }} />
              {item.label}
            </span>
          ))}
        </div>
      </DashboardCardHeader>
      <DashboardCardBody className="space-y-2">
        <svg viewBox={`0 0 ${width} ${height}`} className="h-24 w-full" preserveAspectRatio="none">
          <line x1="0" y1={height - 4} x2={width} y2={height - 4} stroke="#e5e5ea" strokeWidth="1" />
          {series.map((item) => (
            <path key={item.key} d={path(item.key)} fill="none" stroke={item.color} strokeWidth="1.5" />
          ))}
        </svg>
        <div className="flex items-center justify-between text-[11px] text-muted-foreground">
          <span>{first.trade_date.slice(5)}</span>
          <span>
            最新 {last.trade_date.slice(5)} · 涨停 {last.zt_count ?? "-"} / 炸板{" "}
            {last.zb_count ?? "-"} / 跌停 {last.dt_count ?? "-"} · 炸板率{" "}
            {last.zb_rate == null ? "-" : formatRatioPct(last.zb_rate)}
          </span>
        </div>
      </DashboardCardBody>
    </DashboardCard>
  )
}
