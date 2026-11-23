/**
 * 日历「按类型分卡」的归类与长文本折叠：纯函数，不依赖 React。
 *
 * 议程 vs 唤醒只认后端 `entries[].kind`：item 125 起 `calendar_repository._agenda`
 * 用 `scheduled_event_type()` 判 `created_by` 的 `;schedule=` 后缀，自排议程给
 * `kind="agenda"`，节律唤醒给 `kind="wake"`。前端不要再按 `id` 前缀
 * （`agenda:12` / `run:9`）猜——同一个 `agenda:` 前缀下两种 kind 都有。
 */
import type { CalendarEntry } from "@/lib/calendar-api";

/** 卡片粒度：比 `CalendarEntryKind` 多了「来源」这一维（agenda 会吸收自排议程）。 */
export type CalendarCardKey =
  | "owner_agenda"
  | "plan"
  | "note"
  | "agenda"
  | "wake"
  | "memo";

/** 卡片顺序：我留的排最前（要盯它到点做了没），量大的唤醒沉底。 */
export const CALENDAR_CARD_ORDER: readonly CalendarCardKey[] = [
  "owner_agenda",
  "plan",
  "note",
  "agenda",
  "wake",
  "memo",
] as const;

/** 一条条目属于哪张卡；后端已经分好 kind，这里不再按 id 前缀二次猜。 */
export function cardOf(entry: Pick<CalendarEntry, "kind">): CalendarCardKey {
  return entry.kind;
}

export interface CalendarCardGroup {
  key: CalendarCardKey;
  entries: CalendarEntry[];
}

/** 按卡片分组，空组直接丢掉；组内与组间都保持后端给的时间序。 */
export function groupCalendarEntries(
  entries: readonly CalendarEntry[],
): CalendarCardGroup[] {
  const buckets = new Map<CalendarCardKey, CalendarEntry[]>();
  for (const entry of entries) {
    const key = cardOf(entry);
    const bucket = buckets.get(key);
    if (bucket) {
      bucket.push(entry);
    } else {
      buckets.set(key, [entry]);
    }
  }
  return CALENDAR_CARD_ORDER.flatMap((key) => {
    const items = buckets.get(key);
    return items && items.length > 0 ? [{ key, entries: items }] : [];
  });
}

/** 卡片列表里放得下的标题字数；加上摘要最多约 130 字。 */
export const HEADLINE_MAX = 30;
/** 摘要最多显示的字数，超出加省略号，全文进弹窗。 */
export const SUMMARY_MAX = 100;

const BREAK_CHARS = "。！？!?；;，,\n";

function normalize(text: string): string {
  return text.replace(/\s+/g, " ").trim();
}

/** 压平空白后截断；超出才加省略号。 */
export function truncateText(text: string, max: number): string {
  const clean = normalize(text);
  if (max <= 0) return "";
  if (clean.length <= max) return clean;
  return `${clean.slice(0, max).trimEnd()}…`;
}

/** 标题尽量切在标点上：在窗口后半段找最近的一个句读，找不到才硬切。 */
function headlineCut(text: string, max: number): number {
  const windowStart = Math.floor(max / 2);
  for (let index = max; index >= windowStart; index -= 1) {
    if (BREAK_CHARS.includes(text[index - 1])) return index;
  }
  return max;
}

export interface EntryText {
  /** 卡片里的标题（约 30 字，可能切在标点上）。 */
  headline: string;
  /** 标题之后剩下的正文（最多 100 字）；短条目为空。 */
  summary: string;
  /** 摘要仍被截断，需要「查看全文」。 */
  hasMore: boolean;
  /** 未压平空白的原文，只给弹窗用。 */
  full: string;
}

/**
 * 一条长文本 → 卡片要的「标题 + 摘要」。
 *
 * 日历 DTO 只有 `title` 一个正文字段（note.subject / plan.thesis / agenda.question），
 * 所以标题与摘要都从它切：标题取前 30 字，摘要取剩下的 100 字，二者不重复。
 */
export function summarizeEntryText(
  raw: string,
  options: { headlineMax?: number; summaryMax?: number } = {},
): EntryText {
  const full = raw.trim();
  const clean = normalize(raw);
  const headlineMax = options.headlineMax ?? HEADLINE_MAX;
  const summaryMax = options.summaryMax ?? SUMMARY_MAX;

  if (clean.length <= headlineMax) {
    return { headline: clean, summary: "", hasMore: false, full };
  }

  const cut = headlineCut(clean, headlineMax);
  const rest = clean.slice(cut).trimStart();
  return {
    headline: clean.slice(0, cut).trimEnd(),
    summary: truncateText(rest, summaryMax),
    hasMore: rest.length > summaryMax,
    full,
  };
}
