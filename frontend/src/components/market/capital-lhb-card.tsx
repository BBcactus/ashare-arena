import { ErrorState, EmptyState } from "@/components/market/data-state";
import { Link, useNavigate } from "react-router-dom";

import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card";
import { CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { changeClass, formatAmount, formatRatioPct } from "@/lib/format";
import { useBoardHistory, useLhbDetail } from "@/lib/queries";
import { cn } from "@/lib/utils";

/** 两融余额在库里以「元」为单位存，这里统一折算成易读的万亿/亿。 */
function yiLabel(raw: string | null | undefined): string {
  if (!raw) return "-";
  const yuan = Number(raw);
  if (!Number.isFinite(yuan)) return "-";
  const yi = yuan / 1e8;
  return yi >= 10000 ? `${(yi / 10000).toFixed(2)} 万亿` : `${yi.toFixed(0)} 亿`;
}

const num = (value: string | null | undefined) => {
  const parsed = Number(value ?? 0);
  return Number.isFinite(parsed) ? parsed : 0;
};

/**
 * 资金面 + 龙虎榜（同一张卡，资金面在上、龙虎榜在下）。
 * 上半：两融/北向 + 龙虎榜资金概览；下半：当日净买额前 6 + 买一游资。
 */
export function CapitalLhbCard({ onSelect }: { onSelect: (code: string) => void }) {
  const navigate = useNavigate();
  const history = useBoardHistory();
  const detail = useLhbDetail();
  if (history.isError) return <ErrorState message={history.error?.message} onRetry={() => void history.refetch()} />;
  if (detail.isError) return <ErrorState message={detail.error?.message} onRetry={() => void detail.refetch()} />;
  const margin = history.data?.fact?.margin ?? null;
  const marketLhb = history.data?.fact?.lhb_market?.[0] ?? null;
  const emotion = history.data?.fact?.emotion ?? [];
  const lastEmotion = emotion.length > 0 ? emotion[emotion.length - 1] : null;

  const lhbFact = detail.data?.fact ?? null;
  const rows = [...(lhbFact?.stocks ?? [])]
    .sort((a, b) => num(b.net_buy) - num(a.net_buy))
    .slice(0, 6);

  const cells = [
    { label: "两融余额", value: yiLabel(margin?.margin_balance) },
    { label: "融资余额", value: yiLabel(margin?.margin_finance) },
    { label: "融券余额", value: yiLabel(margin?.margin_securities) },
  ];

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">资金面 · 龙虎榜</CardTitle>
        <span className="text-[11px] text-muted-foreground">
          {margin?.trade_date ?? lhbFact?.trade_date?.slice(5) ?? "无数据"}
        </span>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-2">
        {history.isLoading ? (
          <Skeleton className="h-14 w-full" />
        ) : (
          <>
            <div className="grid grid-cols-2 gap-x-3 gap-y-2 sm:grid-cols-4">
              {cells.map((cell) => (
                <div key={cell.label}>
                  <div className="text-[10px] text-muted-foreground">{cell.label}</div>
                  <div className="num text-xs font-medium">{cell.value}</div>
                </div>
              ))}
            </div>
            {marketLhb ? (
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10px] text-muted-foreground">
                <span>上榜 {marketLhb.lhb_count ?? "-"} 只</span>
                <span className={changeClass(marketLhb.net_amt)}>
                  净买入 {formatAmount(marketLhb.net_amt)}
                </span>
                <span className={changeClass(marketLhb.inst_net_amt)}>
                  机构 {formatAmount(marketLhb.inst_net_amt)}
                </span>
                <span className={changeClass(marketLhb.active_net_amt)}>
                  游资 {formatAmount(marketLhb.active_net_amt)}
                </span>
                <span>资金分 {marketLhb.capital_score ?? "-"}</span>
                <span>炸板率 {lastEmotion?.zb_rate ? formatRatioPct(lastEmotion.zb_rate) : "-"}</span>
              </div>
            ) : null}
          </>
        )}

        <div className="flex items-center justify-between border-t pt-1.5">
          <span className="text-[11px] font-medium">龙虎榜净买入</span>
          <Link
            to="/market/dragon-tiger"
            className="text-[11px] text-muted-foreground hover:text-foreground"
          >
            {lhbFact ? `${lhbFact.count} 家 · 全部` : "查看全部"} ↗
          </Link>
        </div>

        {detail.isLoading && !lhbFact ? <Skeleton className="h-20 w-full" /> : null}
        {!detail.isLoading && rows.length === 0 ? (
          <EmptyState message="当日榜单未公布" />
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
            <span className="min-w-0 max-w-[38%] truncate text-[10px] text-muted-foreground">
              {row.top_buy?.alias ?? row.top_buy?.name ?? "—"}
            </span>
            <span
              className={cn(
                "num w-16 shrink-0 text-right text-xs",
                num(row.net_buy) >= 0 ? "text-up" : "text-down",
              )}
            >
              {formatAmount(row.net_buy)}
            </span>
          </button>
        ))}
        {lhbFact ? (
          <button
            type="button"
            onClick={() => navigate("/market/dragon-tiger")}
            className="w-full text-center text-[10px] text-muted-foreground hover:text-foreground"
          >
            席位 · 活跃席位 · 资金画像 →
          </button>
        ) : null}
      </DashboardCardBody>
    </DashboardCard>
  );
}
