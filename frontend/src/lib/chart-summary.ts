/**
 * 图表可访问摘要：ECharts 画布对读屏不可见，用一句可朗读的事实描述图形内容。
 * 只描述数据本身，不代替视觉；口径走 lib/format，不在这里另造格式化。
 */
import { formatLots, formatPrice, toNumber } from "./format.ts";
import type { Depth, KlineBar } from "./types.ts";

/** 日K/周K 摘要：区间、最新收盘、区间高低、区间涨跌。 */
export function klineSummary(bars: KlineBar[], candleLabel = "日K"): string {
  if (bars.length === 0) return `${candleLabel}：暂无数据`;
  const first = bars[0];
  const last = bars[bars.length - 1];
  const closes = bars
    .map((bar) => toNumber(bar.close))
    .filter((value): value is number => value !== null);
  if (closes.length === 0) {
    return `${candleLabel}：${last.trade_date} 收盘价缺失`;
  }
  const lastClose = closes[closes.length - 1];
  if (bars.length === 1) {
    return `${candleLabel}：${last.trade_date} 收盘 ${formatPrice(lastClose)} 元`;
  }

  let high = -Infinity;
  let low = Infinity;
  for (const bar of bars) {
    const h = toNumber(bar.high);
    const l = toNumber(bar.low);
    if (h !== null && h > high) high = h;
    if (l !== null && l < low) low = l;
  }
  const firstClose = closes[0];
  const changePct =
    firstClose === 0 ? null : ((lastClose - firstClose) / firstClose) * 100;
  const changeText =
    changePct === null
      ? ""
      : changePct === 0
        ? "，区间持平"
        : `，区间${changePct > 0 ? "上涨" : "下跌"} ${Math.abs(changePct).toFixed(2)}%`;

  return [
    `${candleLabel}（${first.trade_date} 至 ${last.trade_date}，共 ${bars.length} 根）`,
    `收盘 ${formatPrice(lastClose)} 元`,
    Number.isFinite(high) ? `区间最高 ${formatPrice(high)} 元` : null,
    Number.isFinite(low) ? `最低 ${formatPrice(low)} 元` : null,
  ]
    .filter(Boolean)
    .join("，")
    .concat(changeText);
}

/** 五档盘口摘要：买一/卖一价量 + 买卖两侧挂单合计（单位：手）。 */
export function depthSummary(depth: Depth): string {
  const bids = depth.bids ?? [];
  const asks = depth.asks ?? [];
  if (bids.length === 0 && asks.length === 0) return "五档盘口：暂无数据";
  const total = (levels: Depth["bids"]) =>
    levels.reduce(
      (sum, level) => sum + (Number.isFinite(level.qty) ? level.qty : 0),
      0,
    );
  const best = [
    bids[0] ? `买一 ${formatPrice(bids[0].price)} 元 ${formatLots(bids[0].qty)}` : null,
    asks[0] ? `卖一 ${formatPrice(asks[0].price)} 元 ${formatLots(asks[0].qty)}` : null,
  ].filter(Boolean);
  return `五档盘口：${best.join("，")}；买盘合计 ${formatLots(total(bids))}，卖盘合计 ${formatLots(total(asks))}`;
}
