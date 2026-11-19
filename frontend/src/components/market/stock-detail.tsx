import { useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";

import { DepthChart } from "@/components/charts/DepthChart";
import { KlineChart } from "@/components/charts/KlineChart";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  changeClass,
  formatAmount,
  formatLots,
  formatPrice,
  formatRatioPct,
} from "@/lib/format";
import { useDepth, useQuote, useStockKline } from "@/lib/queries";
import type { Quote } from "@/lib/types";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState } from "./data-state";

function Field({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-center justify-between gap-2 sm:flex-col sm:items-start sm:gap-0.5">
      <span className="text-xs text-muted-foreground">{label}</span>
      <span className="tabular-nums">{value}</span>
    </div>
  );
}

function QuoteHeader({ quote }: { quote: Quote }) {
  return (
    <div>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span
          className={cn(
            "text-3xl font-semibold tabular-nums",
            changeClass(quote.change_pct)
          )}
        >
          {formatPrice(quote.price)}
        </span>
        <span
          className={cn("text-sm tabular-nums", changeClass(quote.change_pct))}
        >
          {formatRatioPct(quote.change_pct)}
        </span>
      </div>
      <div className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2 text-sm sm:grid-cols-4">
        <Field label="昨收" value={formatPrice(quote.prev_close)} />
        <Field label="涨停" value={formatPrice(quote.limit_up)} />
        <Field label="跌停" value={formatPrice(quote.limit_down)} />
        <Field label="今开" value={formatPrice(quote.open)} />
        <Field label="最高" value={formatPrice(quote.high)} />
        <Field label="最低" value={formatPrice(quote.low)} />
        <Field label="成交量" value={formatLots(quote.volume)} />
        <Field label="成交额" value={formatAmount(quote.amount)} />
      </div>
    </div>
  );
}

/** 个股详情：行情 / 日K / 五档，独立页使用（15:30 后行情与 K 线走后端库读）。 */
export function StockDetailContent({ code }: { code: string }) {
  const queryClient = useQueryClient();

  const quoteQuery = useQuote(code);
  const depthQuery = useDepth(code);
  const klineQuery = useStockKline(code);

  const quote = quoteQuery.data?.fact ?? null;
  const depth = depthQuery.data?.fact ?? null;
  const klineBars = klineQuery.data?.fact?.bars ?? [];

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["market", "quote", code] });
    void queryClient.invalidateQueries({ queryKey: ["market", "depth", code] });
    void queryClient.invalidateQueries({ queryKey: ["market", "kline", code] });
  };

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row items-start justify-between space-y-0">
          <div className="min-w-0">
            <CardTitle className="truncate">
              {quote?.name ?? code}
            </CardTitle>
            <p className="mt-1 text-xs text-muted-foreground">
              {code} · 行情 / 日K / 五档
            </p>
          </div>
          <Button variant="outline" size="sm" onClick={refresh}>
            <RefreshCw />
            刷新
          </Button>
        </CardHeader>
        <CardContent>
          {quoteQuery.isPending ? (
            <div className="space-y-3">
              <Skeleton className="h-9 w-32" />
              <Skeleton className="h-4 w-56" />
              <Skeleton className="h-16 w-full" />
            </div>
          ) : quoteQuery.isError ? (
            <ErrorState
              message={quoteQuery.error.message}
              onRetry={() => void quoteQuery.refetch()}
            />
          ) : quote ? (
            <QuoteHeader quote={quote} />
          ) : (
            <EmptyState message={quoteQuery.data?.gap ?? "行情暂无数据"} />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">日K（前复权）</CardTitle>
        </CardHeader>
        <CardContent>
          {klineQuery.isPending ? (
            <Skeleton className="h-[320px] w-full sm:h-[360px]" />
          ) : klineQuery.isError ? (
            <ErrorState
              message={klineQuery.error.message}
              onRetry={() => void klineQuery.refetch()}
            />
          ) : klineBars.length === 0 ? (
            <EmptyState message={klineQuery.data?.gap ?? "暂无 K 线数据"} />
          ) : (
            <KlineChart bars={klineBars} />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">五档盘口</CardTitle>
        </CardHeader>
        <CardContent>
          {depthQuery.isPending ? (
            <Skeleton className="h-[260px] w-full sm:h-[300px]" />
          ) : depthQuery.isError ? (
            <ErrorState
              message={depthQuery.error.message}
              onRetry={() => void depthQuery.refetch()}
            />
          ) : depth ? (
            <DepthChart depth={depth} />
          ) : (
            <EmptyState message={depthQuery.data?.gap ?? "暂无五档数据"} />
          )}
        </CardContent>
      </Card>
    </div>
  );
}
