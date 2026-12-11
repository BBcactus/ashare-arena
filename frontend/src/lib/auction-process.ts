/**
 * 集合竞价过程帧（09:15–09:25）的展示模型。
 *
 * 后端契约见 `GET /api/v1/market/auction/process`（`backend/app/marketdata/application/get_auction_process.py`）：
 * - 帧时间 `t` 是北京时间 `HH:MM:SS`，可能缺帧（不补点、不当 0）；
 * - 价格/金额是 Decimal 字符串，数量是股；
 * - `gap` 是给人看的缺口说明，不是空态。
 *
 * 这里只做纯计算，图表与面板组件负责绘制，单测直接覆盖这些函数。
 */

import {
  formatAmount,
  formatLots,
  formatPrice,
  formatRatioPct,
  toNumber,
} from "./format.ts";
import type {
  AuctionProcessFact,
  AuctionProcessFrame,
} from "./types.ts";

/** 竞价窗口起点 09:15。 */
export const AUCTION_START_MINUTES = 9 * 60 + 15;
/** 09:20 起不可撤单，也是 summary 跳变的比较边界。 */
export const AUCTION_CALL_END_MINUTES = 9 * 60 + 20;
/** 竞价窗口终点 09:25（开盘价定盘）。 */
export const AUCTION_END_MINUTES = 9 * 60 + 25;

/** `HH:MM:SS` / `HH:MM` → 当日分钟数；格式不对返回 null，不猜。 */
export function clockMinutes(clock: string | null | undefined): number | null {
  if (!clock) return null;
  const parts = clock.trim().split(":");
  if (parts.length < 2) return null;
  const hour = Number(parts[0]);
  const minute = Number(parts[1]);
  const second = parts.length > 2 ? Number(parts[2]) : 0;
  if (![hour, minute, second].every(Number.isFinite)) return null;
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59 || second < 0 || second > 59) {
    return null;
  }
  return hour * 60 + minute + second / 60;
}

/** 帧时间在 09:15–09:25 窗口里的百分比位置；窗口外夹到 0/100。 */
export function auctionXPercent(clock: string | null | undefined): number | null {
  const minutes = clockMinutes(clock);
  if (minutes === null) return null;
  const span = AUCTION_END_MINUTES - AUCTION_START_MINUTES;
  const ratio = (minutes - AUCTION_START_MINUTES) / span;
  return Math.min(100, Math.max(0, ratio * 100));
}

export interface PriceDomain {
  min: number;
  max: number;
}

/**
 * 价格纵轴范围：只取有匹配价的帧。
 * 不掺昨收——跳空时（例如昨收 9.00、竞价全程 9.80）把昨收算进来会把过程压成一条平线。
 */
export function priceDomain(frames: AuctionProcessFrame[]): PriceDomain | null {
  const prices = frames
    .map((frame) => toNumber(frame.match_price))
    .filter((price): price is number => price !== null);
  if (prices.length === 0) return null;
  const min = Math.min(...prices);
  const max = Math.max(...prices);
  if (max - min < 1e-9) {
    const pad = Math.max(max * 0.002, 0.01);
    return { min: min - pad, max: max + pad };
  }
  const pad = (max - min) * 0.08;
  return { min: min - pad, max: max + pad };
}

/** 量柱的归一化基准；没有量时返回 0（调用方据此不画柱）。 */
export function maxMatchVolume(frames: AuctionProcessFrame[]): number {
  let max = 0;
  for (const frame of frames) {
    const volume = frame.match_volume;
    if (volume !== null && volume > max) max = volume;
  }
  return max;
}

export type AuctionTone = "up" | "down" | "muted";

export interface AuctionProcessMetric {
  label: string;
  value: string;
  tone?: AuctionTone;
}

/** summary → 指标卡：首/末帧、高/低、09:20 跳变、实际/应有帧数、峰值量、是否触及涨停。 */
export function auctionProcessMetrics(fact: AuctionProcessFact): AuctionProcessMetric[] {
  const summary = fact.summary;
  const jump = summary.jump_at_0920;
  const delta = toNumber(jump.delta_pct);
  const missing = fact.frame_count < fact.expected_frames;
  const jumpText =
    jump.before === null && jump.after === null
      ? "—"
      : `${formatPrice(jump.before)} → ${formatPrice(jump.after)}`;
  const jumpValue =
    jump.delta_pct === null
      ? jumpText
      : `${jumpText} · ${formatRatioPct(jump.delta_pct)}`;

  return [
    { label: "首帧", value: formatPrice(summary.first_price) },
    { label: "末帧", value: formatPrice(summary.last_price) },
    { label: "最高", value: formatPrice(summary.high), tone: "up" },
    { label: "最低", value: formatPrice(summary.low), tone: "down" },
    {
      label: "09:20 跳变",
      value: jumpValue,
      tone: delta === null ? "muted" : delta > 0 ? "up" : delta < 0 ? "down" : "muted",
    },
    {
      label: "帧数",
      value: `${fact.frame_count}/${fact.expected_frames}`,
      tone: missing ? "muted" : undefined,
    },
    { label: "峰值匹配量", value: formatLots(summary.peak_volume) },
  ];
}

export interface AuctionProcessRow {
  t: string;
  price: string;
  change: string;
  changeTone: AuctionTone;
  volume: string;
  amount: string;
  unmatched: string;
}

/** 逐帧表格行；没有 `t` 的脏帧直接跳过（时间轴无法定位）。 */
export function auctionProcessRows(frames: AuctionProcessFrame[]): AuctionProcessRow[] {
  const rows: AuctionProcessRow[] = [];
  for (const frame of frames) {
    if (!frame.t) continue;
    const change = toNumber(frame.change_pct);
    const unmatched =
      frame.unmatched_volume === null
        ? "—"
        : `${formatLots(frame.unmatched_volume)}${
            frame.unmatched_side === "bid"
              ? " 买"
              : frame.unmatched_side === "ask"
                ? " 卖"
                : ""
          }`;
    rows.push({
      t: frame.t,
      price: formatPrice(frame.match_price),
      change: formatRatioPct(frame.change_pct),
      changeTone: change === null || change === 0 ? "muted" : change > 0 ? "up" : "down",
      volume: formatLots(frame.match_volume),
      amount: formatAmount(frame.match_amount),
      unmatched,
    });
  }
  return rows;
}

/**
 * 后端 gap 去掉 `auction_process.empty:<code>；` 这类机器前缀后按中文分号拆行。
 * 返回空数组时由调用方给兜底文案——不把「有缺口」当成「没有数据」。
 */
export function auctionGapLines(gap: string | null | undefined): string[] {
  return String(gap ?? "")
    .replace(/^auction_process\.empty:[^；;]*[；;]\s*/, "")
    .split(/[；;]/)
    .map((line) => line.trim())
    .filter(Boolean);
}

/** 空态文案：gap 原文（去机器前缀）；没有 gap 时给一句中性兜底。 */
export function auctionEmptyMessage(gap: string | null | undefined): string {
  const lines = auctionGapLines(gap);
  return lines.length > 0 ? lines.join("；") : "该票当日没有竞价过程帧";
}
