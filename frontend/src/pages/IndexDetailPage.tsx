import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Link, useParams } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { KlineChart } from "@/components/charts/KlineChart";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Skeleton } from "@/components/ui/skeleton";
import {
  changeClass,
  formatAmount,
  formatPrice,
  formatRatioPct,
  toNumber,
} from "@/lib/format";
import { DATA_SOURCE_LABEL, labelOf } from "@/lib/labels";
import { marketGapMessage, marketLoadErrorMessage } from "@/lib/market-messages";
import { INDEX_ITEMS, useIndexHistory, useIndexSnapshot } from "@/lib/queries";
import type { IndexKey } from "@/lib/queries";
import { formatBeijingDate, formatBeijingTime } from "@/lib/time";

/** 指数量化区间：区间涨跌幅、最高/最低、成交额合计。 */
function summarize(
  bars: Array<{
    trade_date: string;
    close: string;
    high: string;
    low: string;
    amount?: string | null;
  }>,
) {
  if (bars.length === 0) return null;
  const first = toNumber(bars[0].close);
  const last = toNumber(bars[bars.length - 1].close);
  const highs = bars.map((bar) => toNumber(bar.high) ?? 0);
  const lows = bars.map((bar) => toNumber(bar.low) ?? Number.POSITIVE_INFINITY);
  const amount = bars.reduce(
    (sum, bar) => sum + (toNumber(bar.amount) ?? 0),
    0,
  );
  return {
    start: bars[0].trade_date,
    end: bars[bars.length - 1].trade_date,
    pct: first && last ? last / first - 1 : null,
    high: Math.max(...highs),
    low: Math.min(...lows),
    amount,
  };
}

/** 指数详情：指数卡点击进入，日 K + 区间统计。 */
export function IndexDetailPage() {
  const { key = "" } = useParams();
  const meta = INDEX_ITEMS.find((item) => item.key === key);
  const history = useIndexHistory((meta?.key ?? "sh") as IndexKey, 250, true);
  const snapshot = useIndexSnapshot();
  if (history.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="指数详情" back={{ to: "/market" }} />
        <ErrorState
          message={marketLoadErrorMessage("index")}
          onRetry={() => void history.refetch()}
        />
      </div>
    );
  if (snapshot.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="指数详情" back={{ to: "/market" }} />
        <ErrorState
          message={marketLoadErrorMessage("index")}
          onRetry={() => void snapshot.refetch()}
        />
      </div>
    );
  const bars = history.data?.fact?.bars ?? [];
  const quote = snapshot.data?.fact?.indexes.find((item) => item.key === key);
  const stats = summarize(bars);
  const latest =
    quote?.price ??
    (bars.length ? toNumber(bars[bars.length - 1].close) : null);
  const pct =
    quote?.change_pct !== null && quote?.change_pct !== undefined
      ? quote.change_pct
      : (stats?.pct ?? null);

  if (!meta) {
    return (
      <div className="space-y-4">
        <PageHeader title="指数详情" back={{ to: "/market" }} />
        <Card>
          <CardContent className="space-y-3 text-sm">
            <p>未知指数：{key}</p>
            <Button variant="outline" size="sm" asChild>
              <Link to="/market">
                <ArrowLeft /> 返回行情
              </Link>
            </Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader title="指数详情" back={{ to: "/market" }} />
      <MarketNav />
      <div className="flex flex-wrap items-center gap-2">
        <SegmentedControl
          options={INDEX_ITEMS.map((item) => ({
            value: item.key,
            label: item.label,
            to: `/market/index/${item.key}`,
          }))}
          value={meta.key}
          replace
        />
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="flex flex-wrap items-baseline gap-3 text-base">
            <span>{meta.label}</span>
            <span className="text-xs font-normal text-muted-foreground">
              {meta.key.toUpperCase()}
            </span>
            <span className={"text-2xl tabular-nums " + changeClass(pct)}>
              {formatPrice(latest)}
            </span>
            <span className={"text-xs tabular-nums " + changeClass(pct)}>
              {formatRatioPct(pct, 2)}
            </span>
            <span className="text-[10px] font-normal text-muted-foreground">
              {quote?.as_of
                ? quote.stale
                  ? `截至 ${formatBeijingDate(quote.as_of)}`
                  : `行情${quote.source ? ` ${labelOf(DATA_SOURCE_LABEL, quote.source)}` : ""} · ${formatBeijingTime(quote.as_of)}`
                : ""}
            </span>
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {stats ? (
            <div className="grid grid-cols-2 gap-x-3 gap-y-1.5 sm:grid-cols-5">
              <div>
                <p className="text-[10px] text-muted-foreground">区间</p>
                <p className="text-xs tabular-nums">
                  {stats.start} → {stats.end}
                </p>
              </div>
              <div>
                <p className="text-[10px] text-muted-foreground">区间涨跌</p>
                <p className={"text-xs tabular-nums " + changeClass(stats.pct)}>
                  {formatRatioPct(stats.pct, 2, false)}
                </p>
              </div>
              <div>
                <p className="text-[10px] text-muted-foreground">区间最高</p>
                <p className="text-xs tabular-nums">
                  {formatPrice(stats.high)}
                </p>
              </div>
              <div>
                <p className="text-[10px] text-muted-foreground">区间最低</p>
                <p className="text-xs tabular-nums">{formatPrice(stats.low)}</p>
              </div>
              <div>
                <p className="text-[10px] text-muted-foreground">成交额合计</p>
                <p className="text-xs tabular-nums">
                  {formatAmount(stats.amount)}
                </p>
              </div>
            </div>
          ) : null}
          {history.isPending ? (
            <Skeleton className="h-[360px] w-full" />
          ) : bars.length > 0 ? (
            <KlineChart key={key} bars={bars} fullHistory />
          ) : (
            <EmptyState message={marketGapMessage("index", history.data?.gap, "暂无该指数日线")} />
          )}
        </CardContent>
      </Card>
    </div>
  );
}
