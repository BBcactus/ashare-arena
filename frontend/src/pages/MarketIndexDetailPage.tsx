import { useState } from "react";
import { Link, useParams } from "react-router-dom";

import { KlineChart } from "@/components/charts/KlineChart";
import { MinuteChart } from "@/components/charts/MinuteChart";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { PageHeader } from "@/components/layout/page-header";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import {
  useMarketIndexKline,
  useMarketIndexMinute,
  useMarketIndexes,
} from "@/lib/market-index-api";
import { minuteUnavailableMessage } from "@/lib/market-index-view";
import type { KlineBar, MinuteBarItem } from "@/lib/types";

export function MarketIndexDetailPage() {
  const { key = "" } = useParams();
  const [tab, setTab] = useState<"minute" | "daily">("minute");
  const [granularity, setGranularity] = useState<1 | 5>(1);
  const indexes = useMarketIndexes();
  const item = indexes.data?.fact?.groups.flatMap((group) => group.items).find((entry) => entry.key === key);
  const kline = useMarketIndexKline(key);
  const minute = useMarketIndexMinute(key, granularity);
  const supportsMinute = item?.chart === "minute";
  const activeTab = supportsMinute ? tab : "daily";
  const klineBars = (kline.data?.fact?.bars ?? []).map((bar) => ({
    code: key,
    trade_date: bar.trade_date,
    open: String(bar.open),
    high: String(bar.high),
    low: String(bar.low),
    close: String(bar.close),
    volume: bar.volume,
    amount: bar.amount === null ? "" : String(bar.amount),
    as_of: kline.data?.as_of ?? "",
    ingested_at: kline.data?.fact?.synced_at ?? "",
    source: kline.data?.fact?.source ?? "",
  })) as KlineBar[];
  const minuteBars = (minute.data?.fact?.bars ?? []).map((bar) => ({
    bar_time: bar.bar_time,
    open: String(bar.open),
    high: String(bar.high),
    low: String(bar.low),
    close: String(bar.close),
    volume: bar.volume,
    amount: bar.amount === null ? null : String(bar.amount),
  })) as MinuteBarItem[];

  if (indexes.isError && !item) {
    return <div className="space-y-4"><PageHeader title="指数详情" back={{ to: "/market/indexes", label: "返回全部指数" }} /><ErrorState message={indexes.error.message} onRetry={() => void indexes.refetch()} /></div>;
  }
  if (!item && indexes.isPending) {
    return <div className="space-y-4"><PageHeader title="指数详情" back={{ to: "/market/indexes", label: "返回全部指数" }} /><Skeleton className="h-72 w-full" /></div>;
  }
  if (!item) {
    return <div className="space-y-4"><PageHeader title="指数详情" back={{ to: "/market/indexes", label: "返回全部指数" }} /><EmptyState message={`未找到指数：${key}`} action={<Link className="underline" to="/market/indexes">返回全部指数</Link>} /></div>;
  }

  const minuteGap = minuteUnavailableMessage(minute.data?.fact, minute.data?.gap, item.chart);
  return (
    <div className="space-y-4">
      <PageHeader title={item.name} back={{ to: "/market/indexes", label: "返回全部指数" }} description={<span className="text-xs text-muted-foreground">{item.key} · {item.trade_date ?? item.as_of ?? "数据日期未知"}</span>} />
      <Card>
        <CardHeader>
          <CardTitle className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-base">
            <span className="text-2xl tabular-nums">{item.available ? formatPrice(item.price) : "—"}</span>
            <span className={changeClass(item.change)}>{item.available ? `${item.change !== null && item.change > 0 ? "+" : ""}${item.change?.toFixed(2) ?? "—"}` : "—"}</span>
            <span className={changeClass(item.change_pct)}>{item.available ? formatRatioPct(item.change_pct) : "—"}</span>
            {!item.available ? <span className="text-sm font-normal text-muted-foreground">{item.gap ?? "暂无可用行情"}</span> : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          {supportsMinute ? (
            <Tabs value={tab} onValueChange={(value) => setTab(value as "minute" | "daily")}>
              <TabsList>
                <TabsTrigger value="minute">分时</TabsTrigger>
                <TabsTrigger value="daily">日线</TabsTrigger>
              </TabsList>
            </Tabs>
          ) : (
            <p role="status" className="text-sm text-muted-foreground">该品类只提供日线</p>
          )}

          {activeTab === "minute" ? (
            <div className="space-y-3">
              <SegmentedControl
                options={[{ value: "1", label: "1 分钟" }, { value: "5", label: "5 分钟" }]}
                value={String(granularity)}
                onValueChange={(value) => setGranularity(Number(value) as 1 | 5)}
              />
              {minute.isError ? <ErrorState message={minute.error.message} onRetry={() => void minute.refetch()} /> : null}
              {minute.isPending ? <Skeleton className="h-[320px] w-full" /> : null}
              {!minute.isPending && !minute.isError && minuteBars.length ? <MinuteChart bars={minuteBars} prevClose={minute.data?.fact?.prev_close == null ? null : String(minute.data.fact.prev_close)} continuous={granularity === 5} /> : null}
              {!minute.isPending && !minute.isError && !minuteBars.length ? <EmptyState message={minuteGap ?? "暂无该指数分时数据"} /> : null}
            </div>
          ) : (
            <div className="space-y-3">
              {kline.isError ? <ErrorState message={kline.error.message} onRetry={() => void kline.refetch()} /> : null}
              {kline.isPending ? <Skeleton className="h-[360px] w-full" /> : null}
              {!kline.isPending && !kline.isError && klineBars.length ? <KlineChart bars={klineBars} /> : null}
              {!kline.isPending && !kline.isError && !klineBars.length ? <EmptyState message={kline.data?.gap ?? "暂无该指数日线"} /> : null}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
