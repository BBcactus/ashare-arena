/**
 * 个股分时图：价格线 + 均价线 + 昨收基准虚线 + 成交量柱。
 *
 * 纯 SVG（不引图表库）。横轴是 A 股分时图的固定刻度：9:30–11:30 + 13:01–15:00
 * 共 241 个 1 分钟槽位，**没有 bar 的槽位留空**（不压缩 x 轴），所以午休不会
 * 被连成一条假的价格线；折线只连有数据的点，5 分钟线的历史数据同样适用。
 */
import { useState } from "react";
import { formatPrice, toNumber } from "@/lib/format";
import { formatBeijingDate, formatBeijingMonthDay, formatBeijingTime } from "@/lib/time";
import type { MinuteBarItem } from "@/lib/types";
import { cn } from "@/lib/utils";
import { minuteDaySegments } from "@/lib/minute-chart";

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

const SLOT_INDEX = new Map(
  SLOT_MINUTES.map((minute, index) => [minute, index]),
);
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
  time: string;
  close: number;
  volume: number;
  amount: number | null;
}

/** "2026-11-23T09:31:00+08:00" → 571（09:31 的分钟数）。 */
function minuteOfDay(barTime: string): number | null {
  const matched = /T(\d{2}):(\d{2})/.exec(barTime);
  return matched ? Number(matched[1]) * 60 + Number(matched[2]) : null;
}

function toPoints(bars: MinuteBarItem[], continuous: boolean): Point[] {
  const points: Point[] = [];
  for (const bar of bars) {
    const minute = minuteOfDay(bar.bar_time);
    const index = minute === null ? undefined : SLOT_INDEX.get(minute);
    const close = toNumber(bar.close);
    if (index === undefined || close === null) continue;
    points.push({
      index,
      time: bar.bar_time,
      close,
      volume: bar.volume > 0 ? bar.volume : 0,
      amount: toNumber(bar.amount),
    });
  }
  points.sort((a, b) => a.time.localeCompare(b.time));
  if (continuous && points.length > 1) {
    return points.map((point, index) => ({
      ...point,
      index: (index / (points.length - 1)) * LAST_SLOT,
    }));
  }
  return points.sort((a, b) => a.index - b.index);
}

interface MinuteChartProps {
  bars: MinuteBarItem[];
  /** 昨收：分时图的基准线。取不到传 null（画不出基准就只在副标题留白，不拿 0 冒充）。 */
  prevClose: string | null;
  className?: string;
  /** 多日 5 分钟序列使用等距时间轴，不把不同日期压在同一时刻。 */
  continuous?: boolean;
}

export function MinuteChart({
  bars,
  prevClose,
  className,
  continuous = false,
}: MinuteChartProps) {
  const [hovered, setHovered] = useState<Point | null>(null);
  const points = toPoints(bars, continuous);
  if (points.length === 0) return null;

  const prev = toNumber(prevClose);
  const x = (index: number) => (index / LAST_SLOT) * W;
  const days = continuous ? minuteDaySegments(points) : [];
  const dayBoundaries = days.flatMap((day) => day.boundary === null ? [] : [day.boundary]);

  // 均价 = 累计成交额 / 累计成交量；amount 缺失时用 close × volume 兜底（口径写进 evidence）。
  let cumAmount = 0;
  let cumVolume = 0;
  let averageDay = "";
  const avgPoints = points.map((point) => {
    const day = formatBeijingDate(point.time);
    if (continuous && averageDay !== day) {
      cumAmount = 0;
      cumVolume = 0;
    }
    averageDay = day;
    cumAmount += point.amount ?? point.close * point.volume;
    cumVolume += point.volume;
    return {
      index: point.index,
      avg: cumVolume > 0 ? cumAmount / cumVolume : point.close,
    };
  });

  const prices = points.map((p) => p.close);
  const min = Math.min(
    ...prices,
    ...bars.map((b) => Number(b.low)).filter((v) => v > 0),
  );
  const max = Math.max(
    ...prices,
    ...bars.map((b) => Number(b.high)).filter((v) => v > 0),
  );
  // 指数成交量和成交额不一定同单位；异常均价不能拉大价格轴。
  const validAverages = avgPoints.map((p) => ({
    ...p,
    avg: p.avg >= min && p.avg <= max ? p.avg : null,
  }));
  const padding = Math.max((max - min) * 0.08, max * 0.0002, 0.01);
  const lo = min - padding;
  const hi = max + padding;
  const y = (value: number) => PRICE_H - ((value - lo) / (hi - lo)) * PRICE_H;

  const path = (series: { index: number; value: number }[]) =>
    series
      .map(
        (point, i) =>
          `${i === 0 || dayBoundaries.some((boundary) => series[i - 1].index < boundary && point.index > boundary) ? "M" : "L"}${x(point.index).toFixed(2)},${y(point.value).toFixed(2)}`,
      )
      .join(" ");

  const pricePath = path(
    points.map((p) => ({ index: p.index, value: p.close })),
  );
  const avgPath = path(
    validAverages
      .filter((p) => p.avg !== null)
      .map((p) => ({ index: p.index, value: p.avg! })),
  );

  const maxVolume = Math.max(...points.map((p) => p.volume), 1);
  const barWidth = Math.max(1.2, W / SLOT_MINUTES.length - 0.8);
  // 涨红跌绿：与上一根收盘价比（第一根与昨收比），跟 KlineChart 的涨跌色一致。
  let previousClose = prev;
  const volumeBars = points.map((point) => {
    const rising = previousClose === null || point.close >= previousClose;
    previousClose = point.close;
    return { ...point, rising };
  });
  const timeTicks = continuous
    ? days.map((day) => ({ index: day.center, label: formatBeijingMonthDay(day.time) }))
    : TIME_TICKS;

  return (
    <div className={cn("space-y-1", className)}>
      <div className="flex gap-1">
        <div
          className="relative h-[200px] w-full touch-pan-y sm:h-[240px]"
          onPointerMove={(event) => {
            const bounds = event.currentTarget.getBoundingClientRect();
            const target = Math.max(
              0,
              Math.min(
                LAST_SLOT,
                ((event.clientX - bounds.left) / bounds.width) * LAST_SLOT,
              ),
            );
            const nearest = points.reduce((best, point) =>
              Math.abs(point.index - target) < Math.abs(best.index - target)
                ? point
                : best,
            );
            setHovered(nearest);
          }}
          onPointerLeave={() => setHovered(null)}
        >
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
            {dayBoundaries.map((boundary) => (
              <line key={boundary} x1={x(boundary)} x2={x(boundary)} y1={0} y2={PRICE_H}
                data-day-boundary className="stroke-muted-foreground/40" strokeWidth={1}
                strokeDasharray="4 4" vectorEffect="non-scaling-stroke" />
            ))}
            {prev !== null && prev >= lo && prev <= hi ? (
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
            {hovered ? (
              <>
                <line
                  x1={x(hovered.index)}
                  x2={x(hovered.index)}
                  y1={0}
                  y2={PRICE_H}
                  className="stroke-foreground/50"
                  strokeWidth={1}
                  strokeDasharray="3 3"
                  vectorEffect="non-scaling-stroke"
                />
                <circle
                  cx={x(hovered.index)}
                  cy={y(hovered.close)}
                  r={4}
                  className="fill-background stroke-foreground"
                  strokeWidth={2}
                  vectorEffect="non-scaling-stroke"
                />
              </>
            ) : null}
          </svg>
          {hovered ? (
            <div
              className="pointer-events-none absolute top-1 z-10 rounded-md border bg-popover px-2 py-1 text-[11px] leading-4 text-popover-foreground shadow-sm"
              style={{
                left: `${Math.max(12, Math.min(88, (hovered.index / LAST_SLOT) * 100))}%`,
                transform: "translateX(-50%)",
              }}
            >
              <div>
                {continuous
                  ? `${formatBeijingDate(hovered.time)} ${formatBeijingTime(hovered.time)}`
                  : formatBeijingTime(hovered.time)}
              </div>
              <div>价格 {formatPrice(hovered.close)}</div>
              <div>成交量 {hovered.volume.toLocaleString("zh-CN")}</div>
            </div>
          ) : null}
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
            {dayBoundaries.map((boundary) => (
              <line key={boundary} x1={x(boundary)} x2={x(boundary)} y1={0} y2={VOL_H}
                data-day-boundary className="stroke-muted-foreground/40" strokeWidth={1}
                strokeDasharray="4 4" vectorEffect="non-scaling-stroke" />
            ))}
          </svg>
        </div>
        <div className="w-11 shrink-0" />
      </div>

      <div className="mr-12 relative h-4 text-[10px] tabular-nums text-muted-foreground">
        {timeTicks.map((tick, i) => (
          <span
            key={tick.label}
            className="absolute top-0 -translate-x-1/2 whitespace-nowrap"
            style={{
              left: `${(tick.index / LAST_SLOT) * 100}%`,
              transform:
                continuous ? undefined : i === 0
                  ? "translateX(0)"
                  : i === timeTicks.length - 1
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
