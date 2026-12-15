import { formatBeijingDate } from "@/lib/time";
import {
  aggregateKline,
  CHART_PERIODS,
  type ChartPeriod,
} from "@/lib/kline-tools";
import { Button } from "@/components/ui/button";
import { formatAmount } from "@/lib/format";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";

import { KlineChart } from "@/components/charts/KlineChart";
import { MinuteChart } from "@/components/charts/MinuteChart";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import {
  useMarketIndexKline,
  useMarketIndexMinute,
  useMarketIndexes,
} from "@/lib/market-index-api";
import { minuteUnavailableMessage } from "@/lib/market-index-view";
import { marketGapMessage, marketLoadErrorMessage, marketPartialMessage } from "@/lib/market-messages";
import type { KlineBar, MinuteBarItem } from "@/lib/types";

export function MarketIndexDetailPage() {
  const { key = "" } = useParams();
  const [period, setPeriod] = useState<ChartPeriod>("min");
  const granularity = period === "5d" ? 5 : 1;
  const indexes = useMarketIndexes();
  const item = indexes.data?.fact?.groups
    .flatMap((group) => group.items)
    .find((entry) => entry.key === key);
  const kline = useMarketIndexKline(key, 250, true);
  const minute = useMarketIndexMinute(key, granularity);
  const supportsMinute = item?.chart === "minute";
  const activePeriod =
    !supportsMinute && (period === "min" || period === "5d") ? "1d" : period;
  const activeTab =
    activePeriod === "min" || activePeriod === "5d" ? "minute" : "daily";
  const dailyBars = (kline.data?.fact?.bars ?? []).map((bar) => ({
    code: key,
    trade_date: bar.trade_date,
    open: String(bar.open),
    high: String(bar.high),
    low: String(bar.low),
    close: String(bar.close),
    volume: bar.volume,
    amount: bar.amount === null ? "" : String(bar.amount),
    as_of: bar.as_of ?? kline.data?.as_of ?? "",
    ingested_at: bar.ingested_at ?? kline.data?.fact?.synced_at ?? "",
    source: bar.source ?? kline.data?.fact?.source ?? "",
    is_final: bar.is_final,
  })) as KlineBar[];
  const klineBars = aggregateKline(
    dailyBars,
    activeTab === "minute" ? "1d" : (activePeriod as "1d" | "1w" | "1m" | "1y"),
  );
  const allMinuteBars = minute.data?.fact?.bars ?? [];
  const fiveDates = [
    ...new Set(allMinuteBars.map((b) => formatBeijingDate(b.bar_time))),
  ]
    .sort()
    .slice(-5);
  const minuteBars = allMinuteBars
    .filter(
      (b) => granularity === 1 || fiveDates.includes(formatBeijingDate(b.bar_time)),
    )
    .map((bar) => ({
      bar_time: bar.bar_time,
      open: String(bar.open),
      high: String(bar.high),
      low: String(bar.low),
      close: String(bar.close),
      volume: bar.volume,
      amount: bar.amount === null ? null : String(bar.amount),
    })) as MinuteBarItem[];

  if (indexes.isError && !item) {
    return (
      <div className="space-y-4">
        <PageHeader
          title="指数详情"
          back={{ to: "/market/indexes", label: "返回全部指数" }}
        />
        <ErrorState
          message={marketLoadErrorMessage("index")}
          onRetry={() => void indexes.refetch()}
        />
      </div>
    );
  }
  if (!item && indexes.isPending) {
    return (
      <div className="space-y-4">
        <PageHeader
          title="指数详情"
          back={{ to: "/market/indexes", label: "返回全部指数" }}
        />
        <Skeleton className="h-72 w-full" />
      </div>
    );
  }
  if (!item) {
    return (
      <div className="space-y-4">
        <PageHeader
          title="指数详情"
          back={{ to: "/market/indexes", label: "返回全部指数" }}
        />
        <EmptyState
          message={`未找到指数：${key}`}
          action={
            <Link className="underline" to="/market/indexes">
              返回全部指数
            </Link>
          }
        />
      </div>
    );
  }

  const latest = dailyBars[dailyBars.length - 1];
  const prior = dailyBars[dailyBars.length - 2];
  const metrics = [
    ["今开", latest ? formatPrice(latest.open) : "—"],
    ["最高", latest ? formatPrice(latest.high) : "—"],
    ["最低", latest ? formatPrice(latest.low) : "—"],
    ["昨收", prior ? formatPrice(prior.close) : "—"],
    ["成交量（股）", latest ? formatAmount(latest.volume) : "—"],
    ["成交额", latest?.amount ? formatAmount(latest.amount) : "—"],
    [
      "历史最高",
      dailyBars.length
        ? formatPrice(Math.max(...dailyBars.map((b) => Number(b.high))))
        : "—",
    ],
    [
      "历史最低",
      dailyBars.length
        ? formatPrice(Math.min(...dailyBars.map((b) => Number(b.low))))
        : "—",
    ],
  ];
  const minuteGap = minuteUnavailableMessage(
    minute.data?.fact,
    minute.data?.gap,
    item.chart,
  );
  return (
    <div className="space-y-4">
      <PageHeader
        title={item.name}
        back={{ to: "/market/indexes", label: "返回全部指数" }}
        description={
          <span className="text-xs text-muted-foreground">
            {item.key} · {item.trade_date ?? item.as_of ?? "数据日期未知"}
          </span>
        }
      />
      <MarketNav />
      <Card>
        <CardHeader>
          <CardTitle className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-base">
            <span className="text-2xl tabular-nums">
              {item.available ? formatPrice(item.price) : "—"}
            </span>
            <span className={changeClass(item.change)}>
              {item.available
                ? `${item.change !== null && item.change > 0 ? "+" : ""}${item.change?.toFixed(2) ?? "—"}`
                : "—"}
            </span>
            <span className={changeClass(item.change_pct)}>
              {item.available ? formatRatioPct(item.change_pct) : "—"}
            </span>
            {!item.available ? (
              <span className="text-sm font-normal text-muted-foreground">
                {marketGapMessage("index", item.gap, "暂无可用行情")}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
            {metrics.map(([label, value]) => (
              <div key={label}>
                <div className="text-muted-foreground">{label}</div>
                <div className="mt-1 font-medium tabular-nums">{value}</div>
              </div>
            ))}
          </div>
          <div className="flex flex-wrap justify-end gap-1">
            {CHART_PERIODS.filter(
              (item) =>
                supportsMinute || (item.value !== "min" && item.value !== "5d"),
            ).map((item) => (
              <Button
                key={item.value}
                size="sm"
                variant={activePeriod === item.value ? "default" : "outline"}
                onClick={() => setPeriod(item.value)}
              >
                {item.label}
              </Button>
            ))}
          </div>
          {activeTab === "minute" ? (
            <div className="space-y-3">
              {minute.isError ? (
                <ErrorState
                  message={marketLoadErrorMessage("minute")}
                  onRetry={() => void minute.refetch()}
                />
              ) : null}
              {minute.isPending ? (
                <Skeleton className="h-[320px] w-full" />
              ) : null}
              {!minute.isPending && !minute.isError && minuteBars.length ? (
                <MinuteChart
                  bars={minuteBars}
                  prevClose={
                    minute.data?.fact?.prev_close == null
                      ? null
                      : String(minute.data.fact.prev_close)
                  }
                  continuous={granularity === 5}
                />
              ) : null}
              {!minute.isPending && !minute.isError && !minuteBars.length ? (
                <EmptyState message={minuteGap ?? "暂无该指数分时数据"} />
              ) : null}
            </div>
          ) : (
            <div className="space-y-3">
              {kline.data?.gap ? <p className="text-xs text-muted-foreground">{marketPartialMessage("kline")}</p> : null}
              {kline.isError ? (
                <ErrorState
                  message={marketLoadErrorMessage("kline")}
                  onRetry={() => void kline.refetch()}
                />
              ) : null}
              {kline.isPending ? (
                <Skeleton className="h-[360px] w-full" />
              ) : null}
              {!kline.isPending && !kline.isError && klineBars.length ? (
                <KlineChart
                  key={`${key}-${activePeriod}`}
                  bars={klineBars}
                  fullHistory
                  candleLabel={
                    CHART_PERIODS.find((item) => item.value === activePeriod)
                      ?.label
                  }
                />
              ) : null}
              {!kline.isPending && !kline.isError && !klineBars.length ? (
                <EmptyState message={marketGapMessage("kline", kline.data?.gap, "暂无该指数日线")} />
              ) : null}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
