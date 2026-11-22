/**
 * 个股分时图：价格线 + 均价线 + 昨收基准虚线 + 成交量柱。
 *
 * 纯 SVG（不引图表库）。横轴是 A 股分时图的固定刻度：9:30–11:30 + 13:01–15:00
 * 共 241 个 1 分钟槽位，**没有 bar 的槽位留空**（不压缩 x 轴），所以午休不会
 * 被连成一条假的价格线；折线只连有数据的点，5 分钟线的历史数据同样适用。
 */
import { formatPrice, toNumber } from "@/lib/format";
import type { MinuteBarItem } from "@/lib/types";
import { cn } from "@/lib/utils";

import { DOWN_COLOR, MA_COLORS, UP_COLOR } from "./chart-theme";

/** 画布宽度（只影响 viewBox 精度，实际宽度由容器决定）。 */
const W = 1000;
const PRICE_H = 220;
const VOL_H = 56;

/** 09:30–11:30 + 13:01–15:00，共 241 个 1 分钟槽位。 */
const SLOT_MINUTES: number[] = (() => {
  const out: number[] = [];
  for (let m = 9 * 60 + 30; m <= 11 * 60 + 30; m += 1) out.push(m);
  for (let m = 13 * 60 + 1; m <= 15 * 60; m += 1) out.push(m);
  return out;
})();

const SLOT_INDEX = new Map(SLOT_MINUTES.map((minute, index) => [minute, index]));
const LAST_SLOT = SLOT_MINUTES.length - 1;

const TIME_TICKS = [
  { index: 0, label: "09:30" },
  { index: 60, label: "10:30" },
  { index: 120, label: "11:30/13:00" },
  { index: 180, label: "14:00" },
  { index: LAST_SLOT, label: "15:00" },
] as const;

interface Point {
  index: number;
  close: number;
  volume: number;
  amount: number | null;
}

/** "2026-11-23T09:31:00+08:00" → 571（09:31 的分钟数）。 */
function minuteOfDay(barTime: string): number | null {
  const matched = /T(\d{2}):(\d{2})/.exec(barTime);
  return matched ? Number(matched[1]) * 60 + Number(matched[2]) : null;
}

function toPoints(bars: MinuteBarItem[]): Point[] {
  const points: Point[] = [];
  for (const bar of bars) {
    const minute = minuteOfDay(bar.bar_time);
    const index = minute === null ? undefined : SLOT_INDEX.get(minute);
    const close = toNumber(bar.close);
    if (index === undefined || close === null) continue;
    points.push({
      index,
      close,
      volume: bar.volume > 0 ? bar.volume : 0,
      amount: toNumber(bar.amount),
    });
  }
  return points.sort((a, b) => a.index - b.index);
}

interface MinuteChartProps {
  bars: MinuteBarItem[];
  /** 昨收：分时图的基准线。取不到传 null（画不出基准就只在副标题留白，不拿 0 冒充）。 */
  prevClose: string | null;
  className?: string;
}

export function MinuteChart({ bars, prevClose, className }: MinuteChartProps) {
  const points = toPoints(bars);
  if (points.length === 0) return null;

  const prev = toNumber(prevClose);
  const x = (index: number) => (index / LAST_SLOT) * W;

  // 均价 = 累计成交额 / 累计成交量；amount 缺失时用 close × volume 兜底（口径写进 evidence）。
  let cumAmount = 0;
  let cumVolume = 0;
  const avgPoints = points.map((point) => {
    cumAmount += point.amount ?? point.close * point.volume;
    cumVolume += point.volume;
    return {
      index: point.index,
      avg: cumVolume > 0 ? cumAmount / cumVolume : point.close,
    };
  });

  const values = [...points.map((p) => p.close), ...avgPoints.map((p) => p.avg)];
  let lo: number;
  let hi: number;
  if (prev !== null) {
    // 以昨收为中轴上下对称：涨跌幅一眼可读，基准线永远在中间。
    const deviation =
      Math.max(...values.map((value) => Math.abs(value - prev))) ||
      Math.abs(prev) * 0.005 ||
      0.01;
    lo = prev - deviation;
    hi = prev + deviation;
  } else {
    const min = Math.min(...values);
    const max = Math.max(...values);
    const padding = (max - min) * 0.05 || Math.abs(max || 1) * 0.01;
    lo = min - padding;
    hi = max + padding;
  }
  const y = (value: number) => PRICE_H - ((value - lo) / (hi - lo)) * PRICE_H;

  const path = (series: { index: number; value: number }[]) =>
    series
      .map(
        (point, i) =>
          `${i === 0 ? "M" : "L"}${x(point.index).toFixed(2)},${y(point.value).toFixed(2)}`
      )
      .join(" ");

  const pricePath = path(points.map((p) => ({ index: p.index, value: p.close })));
  const avgPath = path(avgPoints.map((p) => ({ index: p.index, value: p.avg })));

  const maxVolume = Math.max(...points.map((p) => p.volume), 1);
  const barWidth = Math.max(1.2, W / SLOT_MINUTES.length - 0.8);
  // 涨红跌绿：与上一根收盘价比（第一根与昨收比），跟 KlineChart 的涨跌色一致。
  let previousClose = prev;
  const volumeBars = points.map((point) => {
    const rising = previousClose === null || point.close >= previousClose;
    previousClose = point.close;
    return { ...point, rising };
  });

  return (
    <div className={cn("space-y-1", className)}>
      <div className="flex gap-1">
        <div className="relative h-[200px] w-full sm:h-[240px]">
          <svg
            viewBox={`0 0 ${W} ${PRICE_H}`}
            preserveAspectRatio="none"
            className="h-full w-full"
            role="img"
            aria-label="分时价格线"
          >
            {[0, 0.25, 0.5, 0.75, 1].map((ratio) => (
              <line
                key={ratio}
                x1={0}
                x2={W}
                y1={ratio * PRICE_H}
                y2={ratio * PRICE_H}
                className="stroke-muted-foreground/15"
                strokeWidth={1}
                vectorEffect="non-scaling-stroke"
              />
            ))}
            {prev !== null ? (
              <line
                x1={0}
                x2={W}
                y1={y(prev)}
                y2={y(prev)}
                className="stroke-muted-foreground/50"
                strokeWidth={1}
                strokeDasharray="4 4"
                vectorEffect="non-scaling-stroke"
              />
            ) : null}
            <path
              d={avgPath}
              fill="none"
              stroke={MA_COLORS.ma5}
              strokeWidth={1}
              vectorEffect="non-scaling-stroke"
            />
            <path
              d={pricePath}
              fill="none"
              stroke={MA_COLORS.ma10}
              strokeWidth={1.5}
              vectorEffect="non-scaling-stroke"
            />
          </svg>
        </div>
        <div className="flex h-[200px] w-11 shrink-0 flex-col justify-between text-right text-[10px] tabular-nums text-muted-foreground sm:h-[240px]">
          <span>{formatPrice(hi)}</span>
          <span>{formatPrice((hi + lo) / 2)}</span>
          <span>{formatPrice(lo)}</span>
        </div>
      </div>

      <div className="ml-0 flex gap-1">
        <div className="h-[56px] w-full sm:h-[60px]">
          <svg
            viewBox={`0 0 ${W} ${VOL_H}`}
            preserveAspectRatio="none"
            className="h-full w-full"
            role="img"
            aria-label="分时成交量"
          >
            {volumeBars.map((point) => {
              const height = Math.max((point.volume / maxVolume) * VOL_H, 0.5);
              return (
                <rect
                  key={point.index}
                  x={x(point.index) - barWidth / 2}
                  y={VOL_H - height}
                  width={barWidth}
                  height={height}
                  fill={point.rising ? UP_COLOR : DOWN_COLOR}
                />
              );
            })}
          </svg>
        </div>
        <div className="w-11 shrink-0" />
      </div>

      <div className="relative h-4 text-[10px] tabular-nums text-muted-foreground">
        {TIME_TICKS.map((tick, i) => (
          <span
            key={tick.label}
            className="absolute top-0 -translate-x-1/2 whitespace-nowrap"
            style={{
              left: `${(tick.index / LAST_SLOT) * 100}%`,
              transform:
                i === 0
                  ? "translateX(0)"
                  : i === TIME_TICKS.length - 1
                    ? "translateX(-100%)"
                    : undefined,
            }}
          >
            {tick.label}
          </span>
        ))}
      </div>
    </div>
  );
}
