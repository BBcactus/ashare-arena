import { aggregateKline, CHART_PERIODS, type ChartPeriod } from "@/lib/kline-tools";
import { useState } from "react";
import { Link } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronLeft, ChevronRight, RefreshCw } from "lucide-react";

import { DepthChart } from "@/components/charts/DepthChart";
import { KlineChart } from "@/components/charts/KlineChart";
import { MinuteChart } from "@/components/charts/MinuteChart";
import { LhbSeatProfileInline } from "@/components/market/lhb-seat-profile";
import { RelativeStrengthCard } from "@/components/market/relative-strength-card";
import { StockConcepts } from "@/components/market/stock-concepts";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardTitle,
  CardHeaderRow,
  CardHeader,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import {
  changeClass,
  formatAmount,
  formatDate,
  formatLots,
  formatPrice,
  formatRatioPct,
  formatSignedAmount,
  formatTime,
  toNumber,
} from "@/lib/format";
import {
  marketGapMessage,
  marketLoadErrorMessage,
  marketPartialMessage,
} from "@/lib/market-messages";
import {
  useDepth,
  useLimitUpDates,
  useStockKline,
  useStockMinute,
  useStockFiveDayMinute,
  useStockProfile,
} from "@/lib/queries";
import { DATA_SOURCE_LABEL, labelOf } from "@/lib/labels";
import { beijingToday, formatBeijingTime, formatBeijingDate } from "@/lib/time";
import type {
  LhbDetailRow,
  Quote,
  StockExtras,
  StockProfileConcept,
  ZtReasonRow,
  ZtStock,
} from "@/lib/types";
import { cn } from "@/lib/utils";

import { EmptyState, ErrorState } from "./data-state";

const BOARD_LABEL: Record<string, string> = {
  main: "主板",
  gem: "创业板",
  star: "科创板",
  bse: "北交所",
};

const PERIODS = CHART_PERIODS;
type Period = ChartPeriod;

/** 分时回看窗口：最近 20 个交易日（与选择器范围一致）。 */
const MINUTE_DAYS = 20;

/**
 * 封板时间：`analysis` 的 `first_seal` 是纯 `HH:MM:SS`，涨停池的 `first_limit_time`
 * 可能带日期（ISO）；后者按北京时间渲染，前者原样输出。
 */
function sealTime(value: string | null | undefined): string {
  if (!value) return "-";
  return value.includes("T") ? formatBeijingTime(value) : value;
}

function Field({
  label,
  value,
  className,
}: {
  label: string;
  value: string;
  className?: string;
}) {
  return (
    <div className="flex items-baseline justify-between gap-2 sm:block">
      <span className="text-xs text-muted-foreground">{label}</span>
      <span className={cn("text-sm tabular-nums", className)}>{value}</span>
    </div>
  );
}

function changeAmount(quote: Quote): number | null {
  const price = toNumber(quote.price);
  const prev = toNumber(quote.prev_close);
  if (price === null || prev === null) return null;
  return price - prev;
}

function amplitude(quote: Quote): number | null {
  const high = toNumber(quote.high);
  const low = toNumber(quote.low);
  const prev = toNumber(quote.prev_close);
  if (high === null || low === null || !prev) return null;
  return (high - low) / prev;
}

function HeaderCard({
  quote,
  extras,
  board,
  isSt,
}: {
  quote: Quote;
  extras: StockExtras | null;
  board?: string;
  isSt?: boolean;
}) {
  const delta = changeAmount(quote);
  const amp = amplitude(quote);
  return (
    <Card>
      <CardContent>
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-xl font-semibold">{quote.name}</h1>
              <span className="text-sm text-muted-foreground">
                {quote.code}
              </span>
              {board ? (
                <Badge variant="secondary">{BOARD_LABEL[board] ?? board}</Badge>
              ) : null}
              {isSt ? <Badge variant="destructive">ST</Badge> : null}
              {extras?.industry ? (
                <Badge variant="outline">{extras.industry}</Badge>
              ) : null}
            </div>
            <div className="mt-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
              <span
                className={cn(
                  "text-3xl font-semibold tabular-nums",
                  changeClass(quote.change_pct),
                )}
              >
                {formatPrice(quote.price)}
              </span>
              <span
                className={cn(
                  "text-sm tabular-nums",
                  changeClass(quote.change_pct),
                )}
              >
                {delta === null
                  ? "-"
                  : `${delta > 0 ? "+" : ""}${delta.toFixed(2)}`}
              </span>
              <span
                className={cn(
                  "text-sm tabular-nums",
                  changeClass(quote.change_pct),
                )}
              >
                {formatRatioPct(quote.change_pct)}
              </span>
            </div>
          </div>
          <div className="grid grid-cols-3 gap-x-6 gap-y-1.5 text-xs text-muted-foreground sm:grid-cols-4">
            <Field label="今开" value={formatPrice(quote.open)} />
            <Field label="最高" value={formatPrice(quote.high)} />
            <Field label="最低" value={formatPrice(quote.low)} />
            <Field label="昨收" value={formatPrice(quote.prev_close)} />
            {quote.limit_up == null || quote.limit_down == null ? (
              <Field label="涨跌停" value="无涨跌幅" />
            ) : (
              <>
                <Field
                  label="涨停"
                  value={formatPrice(quote.limit_up)}
                  className="text-up"
                />
                <Field
                  label="跌停"
                  value={formatPrice(quote.limit_down)}
                  className="text-down"
                />
              </>
            )}
            <Field label="振幅" value={formatRatioPct(amp, 2, false)} />
            <Field label="成交量" value={formatLots(quote.volume)} />
            <Field label="成交额" value={formatAmount(quote.amount)} />
            <Field
              label="换手率"
              value={formatRatioPct(extras?.turnover_rate, 2, false)}
            />
            <Field
              label="量比"
              value={
                extras?.volume_ratio === null ||
                extras?.volume_ratio === undefined
                  ? "-"
                  : Number(extras.volume_ratio).toFixed(2)
              }
            />
            <Field
              label="市盈率"
              value={
                extras?.pe_ttm === null || extras?.pe_ttm === undefined
                  ? "-"
                  : Number(extras.pe_ttm).toFixed(2)
              }
            />
            <Field
              label="市净率"
              value={
                extras?.pb === null || extras?.pb === undefined
                  ? "-"
                  : Number(extras.pb).toFixed(2)
              }
            />
            <Field label="流通市值" value={formatAmount(extras?.float_cap)} />
            <Field label="总市值" value={formatAmount(extras?.total_cap)} />
          </div>
        </div>
      </CardContent>
    </Card>
  );
}

function LimitUpCard({ stock }: { stock: ZtStock & { trade_date?: string } }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center justify-between text-base">
          <span>涨停</span>
          <Badge>{stock.zt_stat ?? `${stock.board_count}连板`}</Badge>
        </CardTitle>
      </CardHeader>
      <CardContent className="grid grid-cols-2 gap-y-2">
        <Field label="连板数" value={`${stock.board_count} 板`} />
        <Field label="开板次数" value={`${stock.break_count} 次`} />
        <Field label="首次封板" value={sealTime(stock.first_limit_time)} />
        <Field label="最后封板" value={sealTime(stock.last_limit_time)} />
        <Field label="封单金额" value={formatAmount(stock.seal_amount)} />
        <Field
          label="封单/流通"
          value={formatRatioPct(stock.seal_ratio, 2, false)}
        />
        <Field label="成交额" value={formatAmount(stock.amount)} />
        <Field
          label="换手率"
          value={formatRatioPct(stock.turnover_pct, 2, false)}
        />
        <Field label="所属板块" value={stock.sector ?? "-"} />
        <Field label="数据日" value={formatDate(stock.trade_date)} />
      </CardContent>
    </Card>
  );
}

function SeatList({
  title,
  seats,
}: {
  title: string;
  seats: LhbDetailRow["seats_buy"];
}) {
  if (seats.length === 0) return null;
  return (
    <div>
      <div className="mb-1 text-xs text-muted-foreground">{title}</div>
      <ul className="space-y-1">
        {seats.slice(0, 5).map((seat, index) => (
          <li
            key={`${seat.name}-${index}`}
            className="flex items-center justify-between gap-2 text-xs"
          >
            <span className="flex min-w-0 items-center gap-1.5">
              <span className="w-3 shrink-0 text-muted-foreground">
                {index + 1}
              </span>
              <LhbSeatProfileInline seat={seat} className="min-w-0" />
              {seat.seat_type !== "normal" ? (
                <Badge variant="outline" className="shrink-0">
                  {seat.seat_type === "inst" ? "机构" : "北向"}
                </Badge>
              ) : null}
            </span>
            <span className={cn("tabular-nums", changeClass(seat.net))}>
              {formatSignedAmount(seat.net)}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function LhbCard({ lhb }: { lhb: LhbDetailRow & { trade_date?: string } }) {
  // 两侧都为空时席位区块整体不可见（P14 分类行过滤后可能出现）；只留原因与金额会
  // 读成「没有席位数据」，这里明说。单侧为空仍只隐藏该侧。
  const noSeats = lhb.seats_buy.length === 0 && lhb.seats_sell.length === 0;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center justify-between text-base">
          <span>龙虎榜</span>
          <Badge variant="secondary">{formatDate(lhb.trade_date)}</Badge>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="text-xs text-muted-foreground">{lhb.reason || "-"}</p>
        <div className="grid grid-cols-3 gap-y-2">
          <Field
            label="净买入"
            value={formatSignedAmount(lhb.net_buy)}
            className={changeClass(lhb.net_buy)}
          />
          <Field label="机构买" value={formatAmount(lhb.buy_inst)} />
          <Field label="机构卖" value={formatAmount(lhb.sell_inst)} />
        </div>
        {noSeats ? (
          <EmptyState message="暂无可展示席位" />
        ) : (
          <>
            <SeatList title="买入席位" seats={lhb.seats_buy} />
            <SeatList title="卖出席位" seats={lhb.seats_sell} />
          </>
        )}
      </CardContent>
    </Card>
  );
}

function ReasonCard({ row }: { row: ZtReasonRow & { trade_date?: string } }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center justify-between text-base">
          <span>涨停原因</span>
          <span className="flex gap-1">
            {row.limit_up_type ? (
              <Badge variant="secondary">{row.limit_up_type}</Badge>
            ) : null}
            {row.high_days ? (
              <Badge variant="outline">{row.high_days}</Badge>
            ) : null}
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <p className="text-sm">{row.reason ?? "上游未给出原因"}</p>
        <div className="flex flex-wrap gap-1">
          {row.tags.map((tag) => (
            <Badge key={tag} variant="outline">
              {tag}
            </Badge>
          ))}
        </div>
        <Field label="首次封板" value={sealTime(row.first_seal)} />
        <Field label="数据日" value={formatDate(row.trade_date)} />
      </CardContent>
    </Card>
  );
}

function MoneyCard({
  extras,
  sector,
  concepts,
  conceptCount,
}: {
  extras: StockExtras | null;
  sector: string | null;
  concepts?: StockProfileConcept[] | null;
  conceptCount?: number | null;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">资金 / 板块</CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <Field
          label="主力净流入"
          value={formatSignedAmount(extras?.main_net)}
          className={changeClass(extras?.main_net)}
        />
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span className="text-muted-foreground">行业板块</span>
          {sector ? (
            <Link
              to={`/market/sectors?kind=industry&q=${encodeURIComponent(sector)}`}
              className="rounded-md border px-2 py-1 hover:bg-accent"
            >
              {sector}
            </Link>
          ) : (
            <span>暂无行业数据</span>
          )}
        </div>
        <StockConcepts concepts={concepts} conceptCount={conceptCount} />
        <Button variant="outline" size="sm" className="w-full" asChild>
          <Link to="/market/sectors">查看板块资金流</Link>
        </Button>
      </CardContent>
    </Card>
  );
}

/** 个股详情：东财/同花顺式排版（价格区 + 指标网格 + 周期K + 五档 + 涨停/龙虎榜/资金）。 */
export function StockDetailContent({ code }: { code: string }) {
  const queryClient = useQueryClient();
  const [period, setPeriod] = useState<Period>("1d");
  // 分时回看的交易日：null = 今日（走实时 1 分钟线），有值 = 读库。
  const [minuteDate, setMinuteDate] = useState<string | null>(null);

  const isMinute = period === "min" || period === "5d";
  const profileQuery = useStockProfile(code);
  const depthQuery = useDepth(code);
  // `min` 不传给 K 线接口（那个只认 1d/1w/1m），分时走 useStockMinute。
  const klineQuery = useStockKline(code, "1d", 250, true);
  const dayMinuteQuery = useStockMinute(isMinute ? code : null, minuteDate);
  const latestMinute = dayMinuteQuery.data?.fact?.bars;
  const minuteTarget = minuteDate ?? (latestMinute?.length ? formatBeijingDate(latestMinute[latestMinute.length - 1].bar_time) : undefined);
  const historyDates = (klineQuery.data?.fact?.bars ?? []).map((bar) => bar.trade_date);
  if (minuteTarget && dayMinuteQuery.data?.fact?.bars.length) historyDates.push(minuteTarget);
  const fiveDates = [...new Set(historyDates)].sort().filter((date) => !minuteTarget || date <= minuteTarget).slice(-5);
  const fiveDayQuery = useStockFiveDayMinute(period === "5d" ? code : null, fiveDates);
  const minuteQuery = period === "5d" ? fiveDayQuery : dayMinuteQuery;
  // 分时回看的可选项复用现成的交易日列表（emotion_daily 里最近 20 个交易日）。
  const minuteDatesQuery = useLimitUpDates(MINUTE_DAYS);

  const fact = profileQuery.data?.fact ?? null;
  const quote = fact?.quote ?? null;
  const extras = fact?.extras ?? null;
  const concepts = fact?.concepts;
  const conceptCount = fact?.concept_count;
  const depth = depthQuery.data?.fact ?? null;
  const dailyBars = klineQuery.data?.fact?.bars ?? [];
  const bars = aggregateKline(dailyBars, isMinute ? "1d" : period as "1d" | "1w" | "1m" | "1y");
  const minuteBars = minuteQuery.data?.fact?.bars ?? [];

  const today = beijingToday();
  const tradingDays = minuteDatesQuery.data?.fact?.dates ?? [];
  const earliest = tradingDays[tradingDays.length - 1] ?? "";
  const activeDate = minuteDate ?? today;
  const activeIndex = tradingDays.indexOf(activeDate);
  const prevDate =
    activeIndex >= 0
      ? (tradingDays[activeIndex + 1] ?? "")
      : (tradingDays[0] ?? "");
  const nextDate = activeIndex > 0 ? tradingDays[activeIndex - 1] : "";
  const selectDate = (value: string) =>
    setMinuteDate(value === today ? null : value);

  const refresh = () => {
    void queryClient.invalidateQueries({
      queryKey: ["market", "profile", code],
    });
    void queryClient.invalidateQueries({ queryKey: ["market", "depth", code] });
    void queryClient.invalidateQueries({ queryKey: ["market", "kline", code] });
    void queryClient.invalidateQueries({
      queryKey: ["market", "minute", code],
    });
  };

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <div className="text-xs text-muted-foreground">
          {quote?.source
            ? `行情源 ${labelOf(DATA_SOURCE_LABEL, quote.source)}`
            : "行情加载中"}
          {quote?.as_of ? ` · ${formatTime(quote.as_of)}` : ""}
        </div>
        <Button variant="outline" size="sm" onClick={refresh}>
          <RefreshCw />
          刷新
        </Button>
      </div>

      {profileQuery.isPending ? (
        <Skeleton className="h-40 w-full" />
      ) : profileQuery.isError ? (
        <ErrorState
          message={marketLoadErrorMessage("profile")}
          onRetry={() => void profileQuery.refetch()}
        />
      ) : quote ? (
        <HeaderCard
          quote={quote}
          extras={extras}
          board={fact?.traits.board}
          isSt={fact?.traits.is_st}
        />
      ) : (
        <EmptyState message={marketGapMessage("quote", profileQuery.data?.gap, "行情暂无数据")} />
      )}

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeaderRow>
            <CardTitle className="text-base">
              {isMinute ? "分时" : "K 线（前复权）"}
            </CardTitle>
            <div className="flex flex-wrap items-center gap-1">
              {isMinute ? (
                <>
                  <Button
                    variant="outline"
                    size="icon"
                    className="size-7"
                    aria-label="前一交易日"
                    disabled={!prevDate}
                    onClick={() => selectDate(prevDate)}
                  >
                    <ChevronLeft className="size-4" />
                  </Button>
                  <Input
                    type="date"
                    className="h-7 w-32 text-xs"
                    aria-label="交易日"
                    value={activeDate}
                    min={earliest || undefined}
                    max={today}
                    onChange={(event) => {
                      if (event.target.value) selectDate(event.target.value);
                    }}
                  />
                  <Button
                    variant="outline"
                    size="icon"
                    className="size-7"
                    aria-label="后一交易日"
                    disabled={!nextDate}
                    onClick={() => selectDate(nextDate)}
                  >
                    <ChevronRight className="size-4" />
                  </Button>
                  {minuteDate ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => setMinuteDate(null)}
                    >
                      今日
                    </Button>
                  ) : null}
                </>
              ) : null}
              <div className="flex gap-1">
                {PERIODS.map((item) => (
                  <Button
                    key={item.value}
                    size="sm"
                    variant={period === item.value ? "default" : "outline"}
                    onClick={() => setPeriod(item.value)}
                  >
                    {item.label}
                  </Button>
                ))}
              </div>
            </div>
          </CardHeaderRow>
          <CardContent>
            {isMinute ? (
              minuteQuery.isPending ? (
                <Skeleton className="h-[320px] w-full sm:h-[360px]" />
              ) : minuteQuery.isError ? (
                <ErrorState
                  message={marketLoadErrorMessage("minute")}
                  onRetry={() => void minuteQuery.refetch()}
                />
              ) : minuteBars.length === 0 ? (
                <EmptyState message={marketGapMessage("minute", minuteQuery.data?.gap)} />
              ) : (
                <div className="space-y-2">{minuteQuery.data?.gap ? <p className="text-xs text-muted-foreground">{marketPartialMessage("minute")}</p> : null}<MinuteChart
                  bars={minuteBars}
                  continuous={period === "5d"}
                  prevClose={minuteQuery.data?.fact?.prev_close ?? null}
                /></div>
              )
            ) : klineQuery.isPending ? (
              <Skeleton className="h-[320px] w-full sm:h-[360px]" />
            ) : klineQuery.isError ? (
              <ErrorState
                message={marketLoadErrorMessage("kline")}
                onRetry={() => void klineQuery.refetch()}
              />
            ) : bars.length === 0 ? (
              <EmptyState message={marketGapMessage("kline", klineQuery.data?.gap)} />
            ) : (
              <div className="space-y-2">
                {klineQuery.data?.gap ? <p className="text-xs text-muted-foreground">{marketPartialMessage("kline")}</p> : null}
                <KlineChart key={`${code}-${period}`} bars={bars} fullHistory candleLabel={PERIODS.find((item) => item.value === period)?.label} />
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeaderRow>
            <CardTitle className="text-base">五档盘口</CardTitle>
            <span className="text-[10px] text-muted-foreground">
              5 秒自动刷新{depth?.ts ? ` · ${formatTime(depth.ts)}` : ""}
            </span>
          </CardHeaderRow>
          <CardContent>
            {depthQuery.isPending ? (
              <Skeleton className="h-[260px] w-full" />
            ) : depthQuery.isError ? (
              <ErrorState
                message={marketLoadErrorMessage("depth")}
                onRetry={() => void depthQuery.refetch()}
              />
            ) : depth ? (
              <DepthChart depth={depth} />
            ) : (
              <EmptyState message={marketGapMessage("depth", depthQuery.data?.gap)} />
            )}
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        <MoneyCard
          extras={extras}
          sector={extras?.industry ?? null}
          concepts={concepts}
          conceptCount={conceptCount}
        />
        <RelativeStrengthCard code={code} />
        {fact?.limit_up ? <LimitUpCard stock={fact.limit_up} /> : null}
        {fact?.zt_reason ? <ReasonCard row={fact.zt_reason} /> : null}
        {fact?.lhb ? <LhbCard lhb={fact.lhb} /> : null}
      </div>

      {fact?.notes?.length ? (
        <p className="text-xs text-muted-foreground">{marketPartialMessage("profile")}</p>
      ) : null}
    </div>
  );
}
