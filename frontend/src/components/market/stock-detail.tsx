import { useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";

import { DepthChart } from "@/components/charts/DepthChart";
import { KlineChart } from "@/components/charts/KlineChart";
import { Button } from "@/components/ui/button";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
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
import { useMediaQuery } from "@/lib/use-media-query";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState } from "./data-state";

interface StockDetailProps {
  code: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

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
          className={cn(
            "text-sm tabular-nums",
            changeClass(quote.change_pct)
          )}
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

/**
 * 个股详情抽屉：QuoteHeader + 日K + 五档。
 * 打开时并行拉 quote / depth / kline，不自动刷新（手动刷新按钮）。
 * <lg 底部弹出，≥lg 侧边弹出。
 */
export function StockDetail({ code, open, onOpenChange }: StockDetailProps) {
  const isDesktop = useMediaQuery("(min-width: 1024px)");
  const queryClient = useQueryClient();

  const activeCode = open ? code : null;
  const quoteQuery = useQuote(activeCode);
  const depthQuery = useDepth(activeCode);
  const klineQuery = useStockKline(activeCode);

  const quote = quoteQuery.data?.fact ?? null;
  const depth = depthQuery.data?.fact ?? null;
  const klineBars = klineQuery.data?.fact?.bars ?? [];

  const refresh = () => {
    if (!code) return;
    void queryClient.invalidateQueries({ queryKey: ["market", "quote", code] });
    void queryClient.invalidateQueries({ queryKey: ["market", "depth", code] });
    void queryClient.invalidateQueries({ queryKey: ["market", "kline", code] });
  };

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        side={isDesktop ? "right" : "bottom"}
        className={cn(
          "flex w-full flex-col gap-0 overflow-hidden p-0",
          isDesktop
            ? "sm:max-w-[560px]"
            : "max-h-[85vh] rounded-t-xl border-t"
        )}
      >
        <SheetHeader className="shrink-0 space-y-0 border-b px-6 py-4 text-left">
          <div className="flex items-start justify-between gap-3 pr-8">
            <div className="min-w-0">
              <SheetTitle className="truncate">
                {quote?.name ?? code ?? "个股详情"}
              </SheetTitle>
              <SheetDescription>
                {code ?? ""} · 行情 / 日K / 五档
              </SheetDescription>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={refresh}
              disabled={!code}
            >
              <RefreshCw />
              刷新
            </Button>
          </div>
        </SheetHeader>

        <div className="flex-1 space-y-6 overflow-y-auto px-6 py-4">
          <section>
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
              <EmptyState
                message={quoteQuery.data?.gap ?? "行情暂无数据"}
              />
            )}
          </section>

          <section>
            <h3 className="mb-2 text-sm font-medium">日K（前复权）</h3>
            {klineQuery.isPending ? (
              <Skeleton className="h-[320px] w-full sm:h-[360px]" />
            ) : klineQuery.isError ? (
              <ErrorState
                message={klineQuery.error.message}
                onRetry={() => void klineQuery.refetch()}
              />
            ) : klineBars.length === 0 ? (
              <EmptyState
                message={klineQuery.data?.gap ?? "暂无 K 线数据"}
              />
            ) : (
              <KlineChart bars={klineBars} />
            )}
          </section>

          <section>
            <h3 className="mb-2 text-sm font-medium">五档盘口</h3>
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
              <EmptyState
                message={depthQuery.data?.gap ?? "暂无五档数据"}
              />
            )}
          </section>
        </div>
      </SheetContent>
    </Sheet>
  );
}
