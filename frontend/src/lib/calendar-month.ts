/**
 * 月视图的日期算术：纯「字符串 ↔ 数字」计算，**不碰时区**。
 *
 * 为什么不用 `new Date("2026-11-01").getDate()`：字符串会被当成 UTC 零点解析，
 * 再按本机时区取分量，跨时区就会偏一天（`docs/standards/time.md` §4.2 的同一类坑）。
 * 这里只把 `YYYY-MM-DD` 拆成整数，用 `Date.UTC` 取「日历分量」和星期，
 * 结果与运行环境时区无关。
 */

export const WEEKDAY_LABELS = ["一", "二", "三", "四", "五", "六", "日"] as const;

interface DayParts {
  year: number;
  month: number;
  date: number;
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

function parts(day: string): DayParts {
  const [year, month, date] = day.split("-").map(Number);
  return { year, month, date };
}

/** 三个数字 → `YYYY-MM-DD`。 */
export function isoDay(year: number, month: number, date: number): string {
  return `${String(year).padStart(4, "0")}-${pad2(month)}-${pad2(date)}`;
}

/** `2026-11-23` → `2026-11`。 */
export function monthOf(day: string): string {
  const { year, month } = parts(day);
  return `${String(year).padStart(4, "0")}-${pad2(month)}`;
}

/** 翻月：`shiftMonth("2026-12", 1)` → `"2027-01"`。 */
export function shiftMonth(month: string, delta: number): string {
  const { year, month: value } = parts(`${month}-01`);
  const zeroBased = year * 12 + (value - 1) + delta;
  return `${String(Math.floor(zeroBased / 12)).padStart(4, "0")}-${pad2(
    (zeroBased % 12) + 1,
  )}`;
}

/** `2026-11` → `2026 年 11 月`（月份数字来自拆分，不切时间串）。 */
export function monthLabel(month: string): string {
  const { year, month: value } = parts(`${month}-01`);
  return `${year} 年 ${value} 月`;
}

function daysInMonth(year: number, month: number): number {
  return new Date(Date.UTC(year, month, 0)).getUTCDate();
}

/** 某月的首末日 `[from, to]`（后端要的就是这一个月区间）。 */
export function monthRange(month: string): { from: string; to: string } {
  const { year, month: value } = parts(`${month}-01`);
  return {
    from: isoDay(year, value, 1),
    to: isoDay(year, value, daysInMonth(year, value)),
  };
}

/** 星期序号，**0 = 周一**（国内月视图的第一列）。 */
export function weekdayIndex(day: string): number {
  const { year, month, date } = parts(day);
  return (new Date(Date.UTC(year, month - 1, date)).getUTCDay() + 6) % 7;
}

/** `2026-11-23` → `周日`。 */
export function weekdayLabel(day: string): string {
  return `周${WEEKDAY_LABELS[weekdayIndex(day)]}`;
}

/** 日期加减天数（只用 UTC 分量，跨月跨年都不用特殊处理）。 */
export function shiftDay(day: string, delta: number): string {
  const { year, month, date } = parts(day);
  const shifted = new Date(Date.UTC(year, month - 1, date + delta));
  return isoDay(
    shifted.getUTCFullYear(),
    shifted.getUTCMonth() + 1,
    shifted.getUTCDate(),
  );
}

export interface MonthCell {
  date: string;
  /** 是否属于当前月（首尾补齐的邻月日期为 false，置灰但仍可点开看） */
  inMonth: boolean;
}

/** 整月网格：周一起始，行数取整到整周（4–6 行）。 */
export function monthCells(month: string): MonthCell[] {
  const { from } = monthRange(month);
  const lead = weekdayIndex(from);
  const { year, month: value } = parts(from);
  const total = daysInMonth(year, value);
  const rows = Math.ceil((lead + total) / 7);
  const cells: MonthCell[] = [];
  for (let index = 0; index < rows * 7; index += 1) {
    const offset = index - lead;
    const inMonth = offset >= 0 && offset < total;
    // 邻月日期交给 shiftDay 推，本月的直接用数字拼，避免多一次 Date 往返
    cells.push({
      date: inMonth ? isoDay(year, value, offset + 1) : shiftDay(from, offset),
      inMonth,
    });
  }
  return cells;
}
