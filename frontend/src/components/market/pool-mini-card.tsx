import { Link } from "react-router-dom";
import { CardTitle, Card, CardContent, CardHeaderRow } from "@/components/ui/card";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { changeClass, formatRatioPct } from "@/lib/format"
import { marketLoadErrorMessage } from "@/lib/market-messages"
import type { PoolFact, ToolResult } from "@/lib/types"

interface PoolMiniCardProps {
  title: string
  data?: ToolResult<PoolFact>
  error?: Error | null
  onRetry?: () => void
  isLoading: boolean
  onSelect: (code: string) => void
  /** 右侧小字，例如「炸板 3 次」「连跌 2 天」。 */
  hint?: (row: PoolFact["stocks"][number]) => string | null
}

/** 行情首页右栏的池子小卡（炸板股 / 跌停股），点击进个股详情。 */
export function PoolMiniCard({ title, data, isLoading, onSelect, hint, error, onRetry }: PoolMiniCardProps) {
  if (error) return <ErrorState message={marketLoadErrorMessage("stock-list")} onRetry={onRetry} />;
  const fact = data?.fact
  const rows = fact?.stocks ?? []

  return (
    <Card size="auto" className="relative">
      <CardHeaderRow>
        <CardTitle className="text-sm"><Link className="after:absolute after:inset-0 after:rounded-xl" to={`/market/limit-up?pool=${title.includes("炸") ? "zb" : "dt"}${fact?.trade_date ? `&date=${fact.trade_date}` : ""}`}>{title}</Link></CardTitle>
        <span className="text-[11px] text-muted-foreground">
          {fact?.trade_date ?? "-"} · {fact?.count ?? 0} 只
        </span>
      </CardHeaderRow>
      <CardContent scroll={false} className="space-y-1.5">
        {isLoading && <Skeleton className="h-16 w-full" />}
        {!isLoading && rows.length === 0 && (
          <EmptyState message="暂无数据" />
        )}
        {rows.slice(0, 6).map((row) => (
          <Button
            key={row.code}
            variant="ghost"
            size="sm"
            onClick={() => onSelect(row.code)}
            className="relative z-10 h-auto w-full justify-between gap-2 px-1 py-1 text-xs font-normal"
          >
            <span className="min-w-0 truncate">
              {row.name} <span className="tabular-nums text-muted-foreground">{row.code}</span>
            </span>
            <span className="flex min-w-0 shrink items-center gap-2">
              {hint?.(row) ? (
                <span className="min-w-0 truncate text-[11px] text-muted-foreground">{hint(row)}</span>
              ) : null}
              <span className={`shrink-0 tabular-nums ${changeClass(row.change_pct)}`}>
                {row.change_pct == null ? "-" : formatRatioPct(row.change_pct)}
              </span>
            </span>
          </Button>
        ))}
      </CardContent>
    </Card>
  )
}
