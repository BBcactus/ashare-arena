import type { KlineBar } from "./types.ts";
export type KlinePeriod = "1d" | "1w" | "1m" | "1y";
export const CHART_PERIODS = [
  { value: "min", label: "分时" },
  { value: "5d", label: "5日" },
  { value: "1d", label: "日K" },
  { value: "1w", label: "周K" },
  { value: "1m", label: "月K" },
  { value: "1y", label: "年K" },
] as const;
export type ChartPeriod = (typeof CHART_PERIODS)[number]["value"];
/** 浏览最新区间时跟随新增日线；已拖到历史区间时保留原窗口。 */
export function klineViewport(
  dates: string[],
  previous: { start: string; end: string } | null,
  previousLatest: string | null,
) {
  if (!dates.length) return null;
  const startIndex = previous ? dates.indexOf(previous.start) : -1;
  const endIndex = previous ? dates.indexOf(previous.end) : -1;
  const followsLatest = previous && previous.end === previousLatest && startIndex >= 0 && endIndex >= 0;
  return {
    start: followsLatest
      ? dates[Math.max(0, dates.length - 1 - (endIndex - startIndex))]
      : startIndex >= 0 ? dates[startIndex] : dates[Math.max(0, dates.length - 40)],
    end: followsLatest || endIndex < 0 ? dates[dates.length - 1] : dates[endIndex],
  };
}
/** 日线按自然周/月/年聚合，保留首开、末收、区间高低与累计量额。 */
export function aggregateKline(
  bars: KlineBar[],
  period: KlinePeriod,
): KlineBar[] {
  if (period === "1d") return bars;
  const groups: KlineBar[] = [];
  let previousKey = "";
  for (const bar of bars) {
    const day = bar.trade_date;
    const key =
      period === "1y"
        ? day.slice(0, 4)
        : period === "1m"
          ? day.slice(0, 7)
          : weekKey(day);
    const previous = groups[groups.length - 1];
    if (key !== previousKey) {
      groups.push({ ...bar });
      previousKey = key;
    } else {
      previous.high = String(Math.max(Number(previous.high), Number(bar.high)));
      previous.low = String(Math.min(Number(previous.low), Number(bar.low)));
      previous.close = bar.close;
      previous.trade_date = day;
      previous.is_final = bar.is_final;
      previous.as_of = bar.as_of;
      previous.ingested_at = bar.ingested_at;
      previous.volume += bar.volume;
      previous.amount =
        previous.amount && bar.amount
          ? String(Number(previous.amount) + Number(bar.amount))
          : "";
    }
  }
  return groups;
}
/** ISO 日期到周一序号；只做日期分组，不转换展示时区。 */
function weekKey(day: string): string {
  return String(
    Math.floor((Date.parse(day + "T00:00:00Z") / 86400000 + 3) / 7),
  );
}
export function chartRangeLevels(bars: Pick<KlineBar, "low" | "high">[]) {
  const window = bars.slice(-60);
  if (!window.length) return null;
  return {
    support: Math.min(...window.map((bar) => Number(bar.low))),
    resistance: Math.max(...window.map((bar) => Number(bar.high))),
    count: window.length,
  };
}
const escape = (value: unknown) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (s) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        s
      ]!,
  );
export function chartNumber(value: unknown): string {
  const number = Number(value);
  return value == null ||
    value === "" ||
    value === "-" ||
    !Number.isFinite(number)
    ? "—"
    : number.toFixed(2);
}
interface TooltipPoint {
  axisValue?: string | number;
  seriesName?: string;
  seriesType?: string;
  value?: unknown;
}
export function klineTooltip(points: TooltipPoint[]): string {
  const label = (name: string) =>
    /^MA\d+$/.test(name)
      ? `${name.slice(2)}周期均线`
      : ((
          {
            DIF: "差离值（DIF）",
            DEA: "信号线（DEA）",
            MACD: "柱值（MACD）",
          } as Record<string, string>
        )[name] ?? name);
  const rows = points.flatMap((point) =>
    point.seriesType === "candlestick" && Array.isArray(point.value)
      ? ["开盘", "收盘", "最低", "最高"].map((name, i) => [
          name,
          (point.value as unknown[]).slice(-4)[i],
        ])
      : [[label(point.seriesName ?? ""), point.value]],
  );
  return (
    `<div>${escape(points[0]?.axisValue)}</div>` +
    rows
      .map(
        ([name, value]) =>
          `<div style="display:flex;justify-content:space-between;gap:24px"><span>${escape(name)}</span><b>${chartNumber(value)}</b></div>`,
      )
      .join("")
  );
}
