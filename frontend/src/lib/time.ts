/**
 * 时间展示：后端统一返回带时区的 UTC ISO（Postgres `timestamptz`），
 * 后台管理页面一律按北京时间（Asia/Shanghai，UTC+8）展示。
 *
 * 禁止 `iso.slice(11, 16)` 这类字符串截取——那取到的是 UTC 墙上时间，
 * 会比北京时间少 8 小时；也禁止手写 `+8` 拼接，夏令时/历史时区交给 `Intl`。
 */

const BEIJING_TIME_ZONE = "Asia/Shanghai";

const DATE_TIME_FORMATTER = new Intl.DateTimeFormat("zh-CN", {
  timeZone: BEIJING_TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  // h23 避免部分环境把 00 点格式化成 24 点
  hourCycle: "h23",
});

interface BeijingParts {
  year: string;
  month: string;
  day: string;
  hour: string;
  minute: string;
  second: string;
}

function beijingParts(iso: string | null | undefined): BeijingParts | null {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  const parts: Record<string, string> = {};
  for (const part of DATE_TIME_FORMATTER.formatToParts(date)) {
    if (part.type !== "literal") parts[part.type] = part.value;
  }
  return parts as unknown as BeijingParts;
}

export interface BeijingTimeOptions {
  /** 是否输出日期部分，默认只输出 `HH:mm`。 */
  date?: boolean;
  /** 是否输出秒，默认不输出。 */
  seconds?: boolean;
  /** 缺失/非法值的占位，默认 `-`。 */
  fallback?: string;
}

/**
 * ISO 时间 → 北京时间。
 *
 * - `formatBeijingTime(iso)` → `18:19`
 * - `formatBeijingTime(iso, { date: true })` → `2026-11-22 18:19`
 * - `formatBeijingTime(iso, { date: true, seconds: true })` → `2026-11-22 18:19:05`
 */
export function formatBeijingTime(
  iso: string | null | undefined,
  options: BeijingTimeOptions = {}
): string {
  const fallback = options.fallback ?? "-";
  const parts = beijingParts(iso);
  if (!parts) return fallback;
  const clock = options.seconds
    ? `${parts.hour}:${parts.minute}:${parts.second}`
    : `${parts.hour}:${parts.minute}`;
  return options.date ? `${parts.year}-${parts.month}-${parts.day} ${clock}` : clock;
}

/** ISO 时间 → 北京时间日期 `YYYY-MM-DD`。 */
export function formatBeijingDate(
  iso: string | null | undefined,
  fallback = "-"
): string {
  const parts = beijingParts(iso);
  if (!parts) return fallback;
  return `${parts.year}-${parts.month}-${parts.day}`;
}
