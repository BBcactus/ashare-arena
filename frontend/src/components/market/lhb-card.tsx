import { Link, useNavigate } from "react-router-dom";

import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card";
import { CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useLhbDetail } from "@/lib/queries";
import { formatAmount } from "@/lib/format";
import { cn } from "@/lib/utils";

const num = (value: string | null | undefined) => {
  const parsed = Number(value ?? 0);
  return Number.isFinite(parsed) ? parsed : 0;
};

/** 首页龙虎榜小卡：当日净买额前 6 + 买一游资，点击进龙虎榜页/个股页。 */
export function LhbCard({ onSelect }: { onSelect: (code: string) => void }) {
  const navigate = useNavigate();
  const detail = useLhbDetail();
  const fact = detail.data?.fact ?? null;
  const rows = [...(fact?.stocks ?? [])]
    .sort((a, b) => num(b.net_buy) - num(a.net_buy))
    .slice(0, 6);

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">龙虎榜</CardTitle>
        <Link
          to="/market/dragon-tiger"
          className="text-[11px] text-muted-foreground hover:text-foreground"
          onClick={(event) => event.stopPropagation()}
        >
          {fact ? `${fact.trade_date.slice(5)} · ${fact.count} 家` : "查看全部"} ↗
        </Link>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-1.5">
        {detail.isLoading && !fact ? <Skeleton className="h-24 w-full" /> : null}
        {!detail.isLoading && rows.length === 0 ? (
          <p className="py-4 text-center text-xs text-muted-foreground">当日榜单未公布</p>
        ) : null}
        {rows.map((row) => (
          <button
            key={`${row.code}-${row.trade_id ?? ""}`}
            type="button"
            onClick={() => onSelect(row.code)}
            className="flex w-full items-center justify-between gap-2 rounded-md px-1 py-0.5 text-left hover:bg-muted/60"
          >
            <span className="min-w-0 flex-1 truncate text-xs">
              {row.name}
              <span className="num ml-1 text-[10px] text-muted-foreground">{row.code}</span>
            </span>
            <span className="min-w-0 max-w-[40%] truncate text-[10px] text-muted-foreground">
              {row.top_buy?.alias ?? row.top_buy?.name ?? "—"}
            </span>
            <span
              className={cn(
                "num w-16 shrink-0 text-right text-xs",
                num(row.net_buy) >= 0 ? "text-up" : "text-down"
              )}
            >
              {formatAmount(row.net_buy)}
            </span>
          </button>
        ))}
        {fact ? (
          <button
            type="button"
            onClick={() => navigate("/market/dragon-tiger")}
            className="w-full pt-1 text-center text-[11px] text-muted-foreground hover:text-foreground"
          >
            席位 · 活跃席位 · 资金画像 →
          </button>
        ) : null}
      </DashboardCardBody>
    </DashboardCard>
  );
}
