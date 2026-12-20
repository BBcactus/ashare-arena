/**
 * 通知通道页（T3.1 / parity #17）纯模型。
 *
 * 统计口径以后端 `/admin/notifications/stats` 为准：只接受 `since`/`until`，
 * 返回全站（全部收件人 / 类型 / 级别 / 通道）的计数；页面不按收件人/类型/级别/已读/通道
 * 再筛统计，卡头用 `statsScopeNote()` 把口径写清。
 *
 * 列表的收件人筛选用 UUID：填一半/非法时不发请求、`enabled=false`，也不把坏值放进
 * 缓存 key；时间范围 `since > until` 同理先在客户端拦截，不把 400 当「没有数据」。
 */
import type {
  AdminNotificationChannel,
  AdminNotificationQuery,
  AdminNotificationStats,
  AdminTestNotificationResult,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { identityFilterState } from "@/lib/identity-filter";
import { SEVERITY_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import type { BarListItem } from "../../ui/bar-list";
import type { StatusTone } from "../../ui/status-badge";
import type { QueryFilter } from "../../api/query-keys";

export const NOTIFICATIONS_PAGE_SIZE = 50;
export const NOTIFICATIONS_REFRESH_MS = 30_000;
export const DEFAULT_TEST_SEVERITY = 2;

export const NOTIFICATIONS_FILTER_KEYS = [
  "recipient",
  "kind",
  "severity",
  "read",
  "channel",
  "since",
  "until",
] as const;

export type NotificationsFilterKey = (typeof NOTIFICATIONS_FILTER_KEYS)[number];
export type NotificationsFilterInput = Partial<Record<NotificationsFilterKey, string>>;

export const RECIPIENT_HEADER_ERROR = "请填完整的收件人 UUID，或清空后继续。";
export const RECIPIENT_TEST_ERROR = "请输入完整的收件人 UUID。";

export const INVALID_RECIPIENT_MESSAGE = "筛选条件不合法，已暂停加载";
export const INVALID_RECIPIENT_HINT = "补全或清空收件人 UUID 后会自动继续。";
export const INVALID_TIME_RANGE_MESSAGE = "时间范围不合法，已暂停加载";
export const INVALID_TIME_RANGE_HINT = "起始时间需早于截止时间，调整后会自动继续。";

export const READ_FILTER_ALL = "all";

export interface ReadFilterOption {
  readonly value: string;
  readonly label: string;
}

/** 已读筛选：后端 `read` 是 boolean | None；`all` 表示不筛。 */
export const READ_FILTER_OPTIONS: readonly ReadFilterOption[] = [
  { value: READ_FILTER_ALL, label: "全部" },
  { value: "false", label: "未读" },
  { value: "true", label: "已读" },
];

export const SEVERITY_FILTER_ALL = "all";

/** 级别筛选项来自 `SEVERITY_LABEL`，不在页面里另抄一份级别表。 */
export const SEVERITY_FILTER_OPTIONS: readonly ReadFilterOption[] = [
  { value: SEVERITY_FILTER_ALL, label: "全部" },
  ...Object.entries(SEVERITY_LABEL).map(([value, label]) => ({ value, label })),
];

/** 缓存 key 用的列表明细（`qk.notifications.list()` 的入参）。 */
export interface NotificationsListFilter extends QueryFilter {
  readonly recipient_user_id?: string;
  readonly kind?: string;
  readonly severity?: number;
  readonly read?: boolean;
  readonly channel?: string;
  readonly since?: string;
  readonly until?: string;
  readonly page?: number;
  readonly pageSize?: number;
}

export interface NotificationsStatsFilter extends QueryFilter {
  readonly since?: string;
  readonly until?: string;
}

export interface NotificationsRequest {
  readonly recipientRaw: string;
  readonly recipientInvalid: boolean;
  readonly timeRangeInvalid: boolean;
  /** 非法 UUID 或时间范围倒挂时为 false：不发请求，也不拿坏值当筛选结果。 */
  readonly enabled: boolean;
  /** 统计查询只带时间范围（与后端 `/stats` 参数一致）。 */
  readonly statsFilter: NotificationsStatsFilter;
  readonly listKey: NotificationsListFilter;
  readonly apiQuery: AdminNotificationQuery;
}

/** `datetime-local` 输入 → 后端接受的 ISO 时刻；空值/非法返回 undefined（不筛）。 */
export function toIsoParam(value: string | undefined): string | undefined {
  const raw = (value ?? "").trim();
  if (!raw) return undefined;
  const date = new Date(raw);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export function parseSeverityFilter(raw: string | undefined): number | undefined {
  const value = (raw ?? "").trim();
  return /^[0-2]$/.test(value) ? Number(value) : undefined;
}

export function parseReadFilter(raw: string | undefined): boolean | undefined {
  const value = (raw ?? "").trim();
  if (value === "true") return true;
  if (value === "false") return false;
  return undefined;
}

export function readFilterValue(raw: string | undefined): string {
  return raw === "true" || raw === "false" ? raw : READ_FILTER_ALL;
}

export function severityFilterValue(raw: string | undefined): string {
  const parsed = parseSeverityFilter(raw);
  return parsed === undefined ? SEVERITY_FILTER_ALL : String(parsed);
}

function isTimeRangeInverted(
  sinceIso: string | undefined,
  untilIso: string | undefined,
): boolean {
  if (!sinceIso || !untilIso) return false;
  const sinceMs = Date.parse(sinceIso);
  const untilMs = Date.parse(untilIso);
  return Number.isFinite(sinceMs) && Number.isFinite(untilMs) && sinceMs > untilMs;
}

/**
 * URL 筛选 → 列表/统计请求。
 *
 * - 收件人 UUID 非法：`enabled=false` 且收件人不进入 key/query；
 * - `since > until`：`enabled=false`，统计与列表都暂停；
 * - 统计只带 `since`/`until`（后端口径），列表带全部筛选。
 */
export function buildNotificationsRequest(
  filters: NotificationsFilterInput,
  page: number,
): NotificationsRequest {
  const recipientRaw = filters.recipient ?? "";
  const recipientInvalid = identityFilterState(recipientRaw) === "invalid";
  const recipientUserId =
    identityFilterState(recipientRaw) === "valid" ? recipientRaw.trim() : undefined;
  const kind = filters.kind?.trim() || undefined;
  const severity = parseSeverityFilter(filters.severity);
  const read = parseReadFilter(filters.read);
  const channel = filters.channel?.trim() || undefined;
  const since = toIsoParam(filters.since);
  const until = toIsoParam(filters.until);
  const timeRangeInvalid = isTimeRangeInverted(since, until);

  const statsFilter: NotificationsStatsFilter = { since, until };
  const listKey: NotificationsListFilter = {
    recipient_user_id: recipientUserId,
    kind,
    severity,
    read,
    channel,
    since,
    until,
    page,
    pageSize: NOTIFICATIONS_PAGE_SIZE,
  };
  const apiQuery: AdminNotificationQuery = {
    recipient_user_id: recipientUserId,
    kind,
    severity,
    read,
    channel,
    since,
    until,
    page,
    page_size: NOTIFICATIONS_PAGE_SIZE,
  };

  return {
    recipientRaw,
    recipientInvalid,
    timeRangeInvalid,
    enabled: !recipientInvalid && !timeRangeInvalid,
    statsFilter,
    listKey,
    apiQuery,
  };
}

/** 统计卡头的口径说明（把「全局/按时间范围」写在卡头，不留给用户猜）。 */
export function statsScopeNote(filter: NotificationsStatsFilter): string {
  const hasRange = Boolean(filter.since || filter.until);
  const scope = "全部收件人/类型/级别/通道";
  return hasRange
    ? `统计口径：按所选时间范围（${scope}）`
    : `统计口径：全时段（${scope}）`;
}

/** 非法筛选时的页内说明；合法返回 null。收件人优先于时间范围。 */
export function invalidFilterCopy(
  request: Pick<NotificationsRequest, "recipientInvalid" | "timeRangeInvalid">,
): { readonly message: string; readonly hint: string } | null {
  if (request.recipientInvalid) {
    return { message: INVALID_RECIPIENT_MESSAGE, hint: INVALID_RECIPIENT_HINT };
  }
  if (request.timeRangeInvalid) {
    return { message: INVALID_TIME_RANGE_MESSAGE, hint: INVALID_TIME_RANGE_HINT };
  }
  return null;
}

export function severityTone(severity: number): StatusTone {
  if (severity === 0) return "danger";
  if (severity === 1) return "warning";
  return "neutral";
}

export function severityLabel(severity: number): string {
  return labelOf(SEVERITY_LABEL, String(severity));
}

export function formatNotificationTime(value: string | null | undefined): string {
  if (!value) return "—";
  return formatBeijingTime(value, { date: true, seconds: false });
}

export function kindLabel(
  kindLabels: Readonly<Record<string, string>>,
  kind: string,
): string {
  return kindLabels[kind] ?? kind;
}

/** 按类型 BarList：中文名来自后端 `kind_labels`，缺映射时回退原始 kind。 */
export function kindBarItems(
  byKind: Readonly<Record<string, number>>,
  kindLabels: Readonly<Record<string, string>>,
): BarListItem[] {
  return Object.entries(byKind).map(([kind, value]) => ({
    label: kindLabel(kindLabels, kind),
    value,
  }));
}

/** 按级别 BarList：顺序固定 P0 → P1 → P2（只列后端返回的级别，不补 0）。 */
export function severityBarItems(
  bySeverity: Readonly<Record<string, number>>,
): BarListItem[] {
  return Object.keys(bySeverity)
    .sort((a, b) => Number(a) - Number(b))
    .map((key) => ({
      label: severityLabel(Number(key)),
      value: bySeverity[key] ?? 0,
      tone: severityTone(Number(key)),
    }));
}

export function channelBarItems(
  byChannel: Readonly<Record<string, number>>,
): BarListItem[] {
  return Object.entries(byChannel).map(([channel, value]) => ({
    label: channel,
    value,
  }));
}

/** 通道启用计数（卡头 `启用/总数`）。 */
export function channelSummary(channels: readonly AdminNotificationChannel[]): {
  readonly enabled: number;
  readonly total: number;
} {
  return {
    enabled: channels.filter((channel) => channel.enabled).length,
    total: channels.length,
  };
}

/** 发送测试弹窗的收件人校验：留空合法（发给自己）；填了就必须是完整 UUID。 */
export function testRecipientState(raw: string): {
  readonly raw: string;
  readonly valid: boolean;
  readonly recipientUserId: string | undefined;
} {
  const state = identityFilterState(raw);
  const trimmed = raw.trim();
  return {
    raw,
    valid: state !== "invalid",
    recipientUserId: state === "valid" ? trimmed : undefined,
  };
}

export function sendTestSuccessToast(data: AdminTestNotificationResult): string {
  return `已发送测试通知 #${data.id} 给 ${data.recipient_user_id}`;
}

export function sendTestErrorText(error: unknown): string {
  return `发送失败：${adminErrorMessage(error)}`;
}

export function listEmptyMessage(hasActiveFilters: boolean): string {
  return hasActiveFilters ? "这组条件下没有通知" : "还没有通知";
}

/** 只读预览/测试用：从 stats 里取各分组，避免页面里重复空值判断。 */
export function statsBreakdown(stats: AdminNotificationStats): {
  readonly kinds: BarListItem[];
  readonly severities: BarListItem[];
  readonly channels: BarListItem[];
} {
  return {
    kinds: kindBarItems(stats.by_kind, stats.kind_labels),
    severities: severityBarItems(stats.by_severity),
    channels: channelBarItems(stats.by_channel),
  };
}
