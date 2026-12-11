/**
 * 时间展示：后端统一返回带时区的 UTC ISO（Postgres `timestamptz`），
 * 后台管理页面一律按北京时间（Asia/Shanghai，UTC+8）展示。
 *
 * 禁止 `iso.slice(11, 16)` 这类字符串截取——那取到的是 UTC 墙上时间，
 * 会比北京时间少 8 小时；也禁止手写 `+8` 拼接，夏令时/历史时区交给 `Intl`。
 *
 * **本文件是时间出口本身，豁免 `scripts/lint-time-usage.mjs` 的两条禁令**
 * （禁 `toLocale*`、禁时间串切片）：这里内部就要格式化/比较时间分量，
 * 但输出全部经 `Intl.DateTimeFormat` 按 Asia/Shanghai 换算，不接受系统时区。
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

const CLOCK_MS_FORMATTER = new Intl.DateTimeFormat("zh-CN", {
  timeZone: BEIJING_TIME_ZONE,
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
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

/**
 * 已运行时长：`90` → 「1 分 30 秒」。`null` = 没上报，给 `—` 不当 0 秒。
 * 超过 1 小时给「2 小时 5 分」——长任务里秒已经不重要。
 */
export function formatDurationSeconds(
  seconds: number | null | undefined
): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const total = Math.round(seconds);
  if (total < 60) return `${total} 秒`;
  if (total < 3600) {
    const minutes = Math.floor(total / 60);
    return `${minutes} 分 ${total % 60} 秒`;
  }
  const hours = Math.floor(total / 3600);
  return `${hours} 小时 ${Math.floor((total % 3600) / 60)} 分`;
}

/** ISO 起点到当前时刻的整秒数；解析与缺省口径集中在时间工具里。 */
export function elapsedSecondsSince(
  startedAt: string | null | undefined,
  nowMs: number = Date.now()
): number | null {
  if (!startedAt) return null;
  const startedMs = Date.parse(startedAt);
  if (!Number.isFinite(startedMs)) return null;
  return Math.max(0, Math.floor((nowMs - startedMs) / 1000));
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

/**
 * 北京时间「今天」`YYYY-MM-DD`（表单默认日期用）。
 *
 * **不要写 `new Date().toISOString().slice(0, 10)`**：那是 UTC 日期，
 * 北京时间 00:00–08:00 之间会取到昨天——2026-11 管理端建比赛就踩过。
 */
export function beijingToday(now: Date = new Date()): string {
  return formatBeijingDate(now.toISOString());
}

/** ISO 时间 → 北京时间 `MM-DD`（顶栏、通知这类紧凑位置用，避免再对日期字符串切片）。 */export function formatBeijingMonthDay(
  iso: string | null | undefined,
  fallback = "-"
): string {
  const parts = beijingParts(iso);
  if (!parts) return fallback;
  return `${parts.month}-${parts.day}`;
}

/** ISO 时间 → 北京时间的小时 `HH`（按小时分组用）。 */
export function formatBeijingHour(
  iso: string | null | undefined,
  fallback = "-"
): string {
  return beijingParts(iso)?.hour ?? fallback;
}

/**
 * ISO 时间 → 北京时间 `HH:mm:ss.SSS`（trace 时间线用：同一秒内的先后靠毫秒区分）。
 *
 * 单独一个 formatter，而不是在 `formatBeijingTime` 里加选项：没有毫秒需求的地方
 * 不该被这个更长的格式污染。
 */
export function formatBeijingClockMs(
  iso: string | null | undefined,
  fallback = "-"
): string {
  if (!iso) return fallback;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return fallback;
  const parts: Record<string, string> = {};
  for (const part of CLOCK_MS_FORMATTER.formatToParts(date)) {
    if (part.type !== "literal") parts[part.type] = part.value;
  }
  // 毫秒与时区无关，直接取 Date 的分量；时分秒才需要 Intl 换算
  const millis = String(date.getMilliseconds()).padStart(3, "0");
  return `${parts.hour}:${parts.minute}:${parts.second}.${millis}`;
}

/** 集合竞价开始（09:15）到收盘集合竞价结束（15:05）：北京时间。 */
const MARKET_LIVE_START_MINUTES = 9 * 60 + 15;
const MARKET_LIVE_END_MINUTES = 15 * 60 + 5;

/**
 * 行情是否在「活」的时段：交易日（周一至周五）09:15–15:05（北京时间）。
 *
 * 用途是控制轮询：盘后池子/日线/资金流当天就不再变，再 3 秒拉一次只是白打上游
 * （item 117 的起因）。只按星期判断，**不认节假日**——节假日会多轮询几个小时，
 * 但不影响正确性（后端读库，节假日返回的也是最近交易日终值）。
 */
export function isMarketLive(now: Date = new Date()): boolean {
  const parts = beijingParts(now.toISOString());
  if (!parts) return false;
  const weekday = new Date(
    Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day))
  ).getUTCDay(); // 0 = 周日，6 = 周六
  if (weekday === 0 || weekday === 6) return false;
  const minutes = Number(parts.hour) * 60 + Number(parts.minute);
  return minutes >= MARKET_LIVE_START_MINUTES && minutes < MARKET_LIVE_END_MINUTES;
}

/** 开盘集合竞价的三个子时段，边界与后端 `trading/domain/session.order_window` 逐字对齐。 */
export type AuctionPhase = "open" | "locked" | "settled";

/**
 * 北京时间此刻处于开盘集合竞价的哪个子时段（09:15–09:30），否则 `null`。
 *
 * - `open` 09:15–09:20：可挂可撤；
 * - `locked` 09:20–09:25：可挂不可撤（交易所撤单锁）；
 * - `settled` 09:25–09:30：开盘价已定，可挂可撤、09:30 起才参与连续竞价。
 *
 * 只看墙钟不看交易日历，与后端同口径；节假日是否开市由调用方用
 * `GET /market/session` 的 `is_trading_day` 兜住。
 */
export function auctionPhaseOf(now: Date = new Date()): AuctionPhase | null {
  const parts = beijingParts(now.toISOString());
  if (!parts) return null;
  const minutes = Number(parts.hour) * 60 + Number(parts.minute);
  if (minutes < 9 * 60 + 15) return null;
  if (minutes < 9 * 60 + 20) return "open";
  if (minutes < 9 * 60 + 25) return "locked";
  if (minutes < 9 * 60 + 30) return "settled";
  return null;
}
