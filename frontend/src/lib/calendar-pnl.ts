import type { CalendarPnl } from "./calendar-api.ts";
export type CalendarPnlMode = "amount" | "pct";
/** 剔除出入金，只展示交易收益；缺失快照保留 null。 */
export function calendarPnlValue(
  pnl: CalendarPnl | null | undefined,
  mode: CalendarPnlMode,
): number | null {
  if (!pnl) return null;
  const raw = mode === "amount" ? pnl.amount_ex_flow : pnl.pct_ex_flow;
  if (raw == null || raw === "") return null;
  const value = Number(raw);
  return Number.isFinite(value) ? value : null;
}
