import { useBoardHistory } from "@/lib/queries"
import { CardTitle } from "@/components/ui/card"
import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card"
import { Skeleton } from "@/components/ui/skeleton"
import { changeClass, formatAmount, formatRatioPct } from "@/lib/format"

/** 两融/北向在库里以「亿元」为单位存，这里统一折算成易读的万亿/亿。 */
function yiLabel(raw: string | null | undefined): string {
  if (!raw) return "-"
  const yi = Number(raw)
  if (!Number.isFinite(yi)) return "-"
  return yi >= 10000 ? `${(yi / 10000).toFixed(2)} 万亿` : `${yi.toFixed(0)} 亿`
}

/** 资金面：两融余额 / 北向成交额 / 龙虎榜资金（来自本地库，盘前盘后都稳定）。 */
export function CapitalCard() {
  const { data, isLoading } = useBoardHistory()
  const margin = data?.fact?.margin ?? null
  const lhb = data?.fact?.lhb_market?.[0] ?? null
  const emotion = data?.fact?.emotion ?? []
  const lastEmotion = emotion.length > 0 ? emotion[emotion.length - 1] : null

  if (isLoading) return <Skeleton className="h-36 w-full" />

  const cells = [
    { label: "两融余额", value: yiLabel(margin?.margin_balance) },
    { label: "融资余额", value: yiLabel(margin?.margin_finance) },
    { label: "融券余额", value: yiLabel(margin?.margin_securities) },
    {
      label: "北向成交额",
      value: yiLabel(margin?.north_deal_amount),
    },
  ]

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">资金面</CardTitle>
        <span className="text-[11px] text-muted-foreground">
          {margin?.trade_date ?? "无数据"}
          {lhb?.capital_state ? ` · 龙虎榜 ${lhb.capital_state}` : ""}
        </span>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-3">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          {cells.map((cell) => (
            <div key={cell.label}>
              <div className="text-[11px] text-muted-foreground">{cell.label}</div>
              <div className="num text-sm font-medium">{cell.value}</div>
            </div>
          ))}
        </div>
        {lhb && (
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t pt-2 text-[11px] text-muted-foreground">
            <span>上榜 {lhb.lhb_count ?? "-"} 只</span>
            <span className={changeClass(lhb.net_amt)}>净买入 {formatAmount(lhb.net_amt)}</span>
            <span className={changeClass(lhb.inst_net_amt)}>机构 {formatAmount(lhb.inst_net_amt)}</span>
            <span className={changeClass(lhb.active_net_amt)}>游资 {formatAmount(lhb.active_net_amt)}</span>
            <span>资金分 {lhb.capital_score ?? "-"}</span>
            <span>炸板率 {lastEmotion?.zb_rate ? formatRatioPct(lastEmotion.zb_rate) : "-"}</span>
          </div>
        )}
      </DashboardCardBody>
    </DashboardCard>
  )
}
