/**
 * 竞价过程图：09:15–09:25 虚拟匹配价折线 + 匹配量柱。
 *
 * 纯 SVG（无 ECharts）：只画一条线、一组柱、几条参考线，ECharts 的实例/主题/尺寸
 * 开销不值得。颜色只从 `chart-theme` 取，和全站涨跌色一致。
 *
 * 口径：
 * - x 轴按真实时间定位，缺帧留白（不插值、不补 0）；
 * - 09:15–09:20 灰底 = 可撤单期，顶部写明「非最终结果」；
 * - 09:20 一条竖向虚线 = 起不可撤单；
 * - 价格纵轴只按本次帧的匹配价取域，昨收只在域内时画虚线。
 */

import { chartTokens, DOWN_COLOR, MA_COLORS, UP_COLOR } from "@/components/charts/chart-theme";
import { auctionXPercent, maxMatchVolume, priceDomain } from "@/lib/auction-process";
import { toNumber } from "@/lib/format";
import type { AuctionProcessFrame } from "@/lib/types";

const W = 360;
const PL = 34;
const PR = 8;
const PT = 26;
const PRICE_H = 118;
const VOL_GAP = 10;
const VOL_H = 32;
const AXIS_H = 18;
const PLOT_W = W - PL - PR;
const PRICE_BOTTOM = PT + PRICE_H;
const VOL_TOP = PRICE_BOTTOM + VOL_GAP;
const VOL_BOTTOM = VOL_TOP + VOL_H;
const H = VOL_BOTTOM + AXIS_H;

function xAt(clock: string | null): number | null {
  const percent = auctionXPercent(clock);
  return percent === null ? null : PL + (percent / 100) * PLOT_W;
}

export interface AuctionProcessChartProps {
  frames: AuctionProcessFrame[];
  expectedFrames: number;
}

export function AuctionProcessChart({ frames, expectedFrames }: AuctionProcessChartProps) {
  const tokens = chartTokens();
  const domain = priceDomain(frames);
  const maxVolume = maxMatchVolume(frames);
  if (!domain) return null;

  const yAt = (price: number) =>
    PT + ((domain.max - price) / (domain.max - domain.min)) * PRICE_H;

  const points: { x: number; y: number }[] = [];
  let prevClose: number | null = null;
  let lastPrice: number | null = null;
  for (const frame of frames) {
    if (prevClose === null) prevClose = toNumber(frame.prev_close);
    const price = toNumber(frame.match_price);
    const x = xAt(frame.t);
    if (price === null || x === null) continue;
    lastPrice = price;
    points.push({ x, y: yAt(price) });
  }
  if (points.length === 0) return null;

  const lineColor =
    prevClose !== null && lastPrice !== null
      ? lastPrice >= prevClose
        ? UP_COLOR
        : DOWN_COLOR
      : MA_COLORS.ma10;
  const path = points
    .map((point, index) => `${index === 0 ? "M" : "L"}${point.x.toFixed(2)} ${point.y.toFixed(2)}`)
    .join(" ");

  const x0920 = xAt("09:20") ?? PL + PLOT_W / 3;
  const barWidth = Math.min(
    7,
    Math.max(
      1.2,
      (PLOT_W / Math.max(frames.length, expectedFrames || frames.length, 1)) * 0.6
    )
  );
  const ticks = [domain.max, (domain.max + domain.min) / 2, domain.min];
  const showDots = points.length <= 60;

  return (
    <svg
      viewBox={`0 0 ${W} ${H}`}
      className="w-full select-none"
      role="img"
      aria-label="09:15 至 09:25 集合竞价过程：虚拟匹配价折线与匹配量"
    >
      <title>09:15–09:25 竞价过程</title>

      {/* 09:15–09:20 可撤单期灰底（用文字色做半透明，浅色/深色主题都看得见） */}
      <rect
        x={PL}
        y={PT - 6}
        width={Math.max(0, x0920 - PL)}
        height={VOL_BOTTOM - PT + 6}
        className="text-muted-foreground"
        fill="currentColor"
        opacity={0.12}
      />
      <text x={PL + 4} y={11} fontSize={8.5} fill={tokens.muted}>
        虚拟撮合 · 可撤单
      </text>
      <text x={PL + 4} y={22} fontSize={8.5} fill={tokens.muted}>
        非最终结果
      </text>

      {/* 价格网格与刻度 */}
      {ticks.map((tick) => (
        <g key={tick}>
          <line
            x1={PL}
            x2={PL + PLOT_W}
            y1={yAt(tick)}
            y2={yAt(tick)}
            stroke={tokens.grid}
            strokeWidth={0.6}
          />
          <text
            x={PL - 4}
            y={yAt(tick) + 2.5}
            textAnchor="end"
            fontSize={7.5}
            fill={tokens.muted}
          >
            {tick.toFixed(2)}
          </text>
        </g>
      ))}

      {/* 09:20 起不可撤单 */}
      <line
        x1={x0920}
        x2={x0920}
        y1={PT - 2}
        y2={VOL_BOTTOM}
        stroke={tokens.muted}
        strokeWidth={0.8}
        strokeDasharray="3 3"
      />
      <text x={x0920 + 3} y={PT + 9} fontSize={7.5} fill={tokens.muted}>
        09:20 起不可撤单
      </text>

      {/* 昨收参考线（只在价格域内画） */}
      {prevClose !== null && prevClose >= domain.min && prevClose <= domain.max ? (
        <g>
          <line
            x1={PL}
            x2={PL + PLOT_W}
            y1={yAt(prevClose)}
            y2={yAt(prevClose)}
            stroke={tokens.muted}
            strokeWidth={0.7}
            strokeDasharray="4 3"
            opacity={0.8}
          />
          <text
            x={PL + PLOT_W}
            y={yAt(prevClose) - 3}
            textAnchor="end"
            fontSize={7.5}
            fill={tokens.muted}
          >
            昨收 {prevClose.toFixed(2)}
          </text>
        </g>
      ) : null}

      {/* 匹配价折线 */}
      <path d={path} fill="none" stroke={lineColor} strokeWidth={1.5} strokeLinejoin="round" />
      {showDots
        ? points.map((point, index) => (
            <circle
              key={`${point.x}-${index}`}
              cx={point.x}
              cy={point.y}
              r={1.5}
              fill={lineColor}
            />
          ))
        : null}

      {/* 匹配量柱 */}
      <line
        x1={PL}
        x2={PL + PLOT_W}
        y1={VOL_BOTTOM}
        y2={VOL_BOTTOM}
        stroke={tokens.grid}
        strokeWidth={0.6}
      />
      <text x={PL - 4} y={VOL_TOP + 4} textAnchor="end" fontSize={7.5} fill={tokens.muted}>
        量
      </text>
      {maxVolume > 0
        ? frames.map((frame, index) => {
            const x = xAt(frame.t);
            const volume = frame.match_volume;
            if (x === null || volume === null || volume <= 0) return null;
            const change = toNumber(frame.change_pct);
            const height = (volume / maxVolume) * VOL_H;
            const fill =
              change === null ? tokens.muted : change >= 0 ? UP_COLOR : DOWN_COLOR;
            return (
              <rect
                key={`${frame.t ?? "t"}-${index}`}
                x={x - barWidth / 2}
                y={VOL_BOTTOM - height}
                width={barWidth}
                height={height}
                fill={fill}
                opacity={0.55}
                rx={0.4}
              />
            );
          })
        : null}

      {/* 时间轴 */}
      <text x={PL} y={H - 4} fontSize={8} fill={tokens.muted}>
        09:15
      </text>
      <text x={x0920} y={H - 4} textAnchor="middle" fontSize={8} fill={tokens.muted}>
        09:20
      </text>
      <text x={PL + PLOT_W} y={H - 4} textAnchor="end" fontSize={8} fill={tokens.muted}>
        09:25
      </text>
    </svg>
  );
}
