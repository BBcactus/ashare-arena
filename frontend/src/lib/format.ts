/**
 * 数字展示格式化：后端 Decimal 为字符串、比例字段为 ratio（0.2 = 20%）。
 * 缺失值统一显示「—」，不当 0。
 *
 * 时间字段不在这里自己算：一律委托 `lib/time.ts`（Asia/Shanghai），
 * 因为后端既可能给 `+08:00`，也可能给 `Z`/`+00:00`，字符串切片会把 UTC 当北京时间。
 */
import { formatBeijingDate, formatBeijingTime } from "./time.ts";

export function toNumber(
  value: string | number | null | undefined
): number | null {
  if (value === null || value === undefined || value === "") return null;
  const num = typeof value === "number" ? value : Number(value);
  return Number.isFinite(num) ? num : null;
}

/** 价格：两位小数。 */
export function formatPrice(value: string | number | null | undefined): string {
  const num = toNumber(value);
  return num === null ? "—" : num.toFixed(2);
}

/** 比例 → 百分比（0.2 → +20.00%）；signed=false 用于换手率等无涨跌语义的值。 */
export function formatRatioPct(
  value: string | number | null | undefined,
  digits = 2,
  signed = true
): string {
  const num = toNumber(value);
  if (num === null) return "—";
  const pct = num * 100;
  const sign = signed && pct > 0 ? "+" : "";
  return `${sign}${pct.toFixed(digits)}%`;
}

/** 百分数原值 → 带符号百分比（1.42 → +1.42%）。 */
export function formatPercent(
  value: string | number | null | undefined,
  digits = 2
): string {
  const num = toNumber(value);
  if (num === null) return "—";
  const sign = num > 0 ? "+" : "";
  return `${sign}${num.toFixed(digits)}%`;
}

/** 金额（元）→ 万 / 亿。 */
export function formatAmount(value: string | number | null | undefined): string {
  const num = toNumber(value);
  if (num === null) return "—";
  const abs = Math.abs(num);
  const sign = num < 0 ? "-" : "";
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(2)}万`;
  return `${sign}${abs.toFixed(2)}`;
}

/** 金额（元）→ 带符号万 / 亿（净流入、净买入）。 */
export function formatSignedAmount(
  value: string | number | null | undefined
): string {
  const num = toNumber(value);
  if (num === null) return "—";
  if (num === 0) return "0.00";
  const sign = num > 0 ? "+" : "-";
  const abs = Math.abs(num);
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(2)}万`;
  return `${sign}${abs.toFixed(2)}`;
}

/**
 * 大额数字短格式（元 / token 数等）：万亿 / 亿 / 万 / 原值。
 * 保留「万亿」档位；亿两位小数、万一位小数，与各页面原口径一致。
 */
export function formatAmountShort(
  value: string | number | null | undefined
): string {
  const num = toNumber(value);
  if (num === null) return "—";
  const abs = Math.abs(num);
  const sign = num < 0 ? "-" : "";
  if (abs >= 1e12) return `${sign}${(abs / 1e12).toFixed(2)}万亿`;
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(1)}万`;
  return `${sign}${Math.round(abs).toLocaleString("zh-CN")}`;
}

/** 成交量（股）→ 手 / 万手 / 亿手。 */
export function formatLots(shares: number | null | undefined): string {
  if (shares === null || shares === undefined || !Number.isFinite(shares)) {
    return "—";
  }
  const lots = shares / 100;
  if (lots >= 1e8) return `${(lots / 1e8).toFixed(2)}亿手`;
  if (lots >= 1e4) return `${(lots / 1e4).toFixed(2)}万手`;
  return `${Math.round(lots).toLocaleString()}手`;
}

/**
 * 涨跌配色：>0 红（text-up）、<0 绿（text-down）、0 与缺失值都是中性灰
 * （text-muted-foreground）。这是全仓涨跌数字的唯一入口——不要在组件里手写
 * `value > 0 ? "text-up" : "text-down"`，否则 0 会一会儿灰一会儿绿。
 */
export function changeClass(
  value: string | number | null | undefined
): string {
  const num = toNumber(value);
  if (num === null || num === 0) return "text-muted-foreground";
  return num > 0 ? "text-up" : "text-down";
}

/**
 * 买卖方向配色：买入红、卖出绿，其他（含空）不加色。
 * 方向不是数值，不能套 changeClass——这里单独统一。
 */
export function sideClass(side: string | null | undefined): string {
  const normalized = String(side ?? "").toLowerCase();
  if (normalized === "buy") return "text-up";
  if (normalized === "sell") return "text-down";
  return "";
}

/**
 * 已归一化的涨跌语义（"up"/"down"）→ 配色类；未知返回空，
 * 由调用方补中性色（如竞价分桶的 "flat"）。
 */
export function toneClass(tone: string | null | undefined): string {
  if (tone === "up") return "text-up";
  if (tone === "down") return "text-down";
  return "";
}

/** 交易列表时间：YY-MM-DD HH:mm（北京时间）。 */
export function formatTradeTime(iso: string | null | undefined): string {
  return iso ? `${formatDate(iso).slice(2)} ${formatTime(iso)}` : "—";
}

/** ISO 时间 → HH:mm（北京时间）。 */
export function formatTime(iso: string | null | undefined): string {
  return formatBeijingTime(iso);
}

/** ISO 日期时间 → YYYY-MM-DD（北京时间）。 */
export function formatDate(iso: string | null | undefined): string {
  return formatBeijingDate(iso);
}
